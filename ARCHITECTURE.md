# Architecture

One Python process with clear modules. Postgres holds the truth. Redis holds what is fast, live and
replaceable.

```mermaid
flowchart LR
  C[Customer] -->|orders, support| API
  R[Restaurant] -->|status| API
  D[Rider] -->|offers, accept| API
  P[Mock payment provider] -->|signed webhook| API
  D -->|ping every 5 s| LOC[Location ingestion]
  API[Order API] -->|order + dispatch job,<br/>one transaction| PG[(Postgres)]
  W[Dispatch worker] <-->|claim job, make offer| PG
  W -->|nearest online riders| RD[(Redis)]
  LOC -->|GEOADD| RD
  LOC -->|publish| RD
  API -->|publish| RD
  RD -->|subscribe| GW[Tracking gateway]
  GW -->|SSE: status, location, ETA| C
```

| File | Job |
|---|---|
| `orders.py`, `state_machine.py` | Create and move orders. The rules are a table |
| `payments.py` | Verify and apply payment webhooks |
| `dispatch.py` | The queue, the worker, offers and accepts |
| `riders.py`, `cache.py` | Pings, nearest-rider search, pub/sub, rate limits |
| `tracking.py`, `geo.py` | SSE stream, distance and ETA |
| `support.py`, `delays.py` | Support answers, and why an order is waiting |

## Data model

| Table | Holds | Rule the database enforces |
|---|---|---|
| `users` | All four roles. For riders, `capacity` and `load` | `0 <= load <= capacity` |
| `orders` | Status, payment, total, rider | `UNIQUE (customer_id, idempotency_key)` |
| `order_events` | Every status change | |
| `payment_events` | Webhook events already applied | Event id is the primary key |
| `offers` | Who was asked, and what happened | One `PENDING` or `ACCEPTED` offer per order |
| `dispatch_jobs` | The queue: orders that need a rider | One job per order |

Redis: `riders:geo` (positions), `riders:seen` (last ping), `rider:<id>:orders` (whom to notify),
`order:<id>` channels, and rate-limit counters.

## How double assignment is prevented

1. **One offer at a time.** A unique index allows one live or accepted offer per order.
2. **One worker per order.** A worker claims a job with `FOR UPDATE SKIP LOCKED`, so others pass
   over it.
3. **Seats are reserved when the offer is made.** `UPDATE users SET load = load + 1 WHERE id = ?
   AND load < capacity` checks and changes in one statement. Two workers cannot both take the last
   seat, and an accept can never push a rider over capacity.
4. **Everyone locks the order first.** Accept, timeout and cancel all lock the order row, so they
   happen one after the other and each sees the result of the last.

Locks are always taken in the same sequence: the job, then the order, then one rider. Transactions therefore cannot wait for
each other in a circle, which is what a deadlock is.

## When a rider accepts after the timeout

They get `409 offer_expired`. Accept checks the clock itself, after it has the lock, so it is right
even if the worker has not processed the timeout yet. The worker then marks the offer `EXPIRED`,
frees the seat and asks the next rider. Riders not yet asked come first; if everyone has been asked,
it starts again with the nearest. Accepting the same offer twice is safe: the second call returns the
same success.

## How location writes scale

A ping writes only to Redis: one `GEOADD`, one `ZADD`, one lookup, in a single round trip. Postgres
is not touched, except once when a rider comes back online. Each ping overwrites the last, so memory
depends on the number of riders, not the number of pings.

10,000 riders pinging every 5 seconds is 2,000 pings a second. Redis can take that; this single
Python process cannot. The first step would be to run several copies of the API, which already works
because shared state is in Postgres and Redis. The next would be to split Redis keys by city.

A rider is offline when their last ping is over 60 seconds old. The nearest-rider search is a small
Lua script that removes silent riders and searches in one atomic step.

## The queue

The queue is a Postgres table, not Redis or RabbitMQ. The job is saved in the same transaction as
the `READY` status, so an order can never be READY without a job, even if the server crashes at that
moment. The same row's `run_at` is the timer for offer timeouts and retries.

The worker sleeps until the next job is due, or until it is woken. When nobody is free, retries slow
down from 1 second to 5 minutes, and a rider coming online or finishing a delivery triggers one
immediately.

## Live tracking

SSE, because tracking only goes one way and SSE is plain HTTP. Each process has one Redis
subscription shared by all its streams. The stream subscribes before it reads the current state, so
nothing falls in between. Redis pub/sub can lose messages, so after 15 quiet seconds the stream
reads the full state again.

ETA = distance x 1.3 (roads are not straight) at 20 km/h, plus cooking and pickup allowances for the
earlier stages.

## Payments

The signature is checked over the exact bytes received, using a constant-time comparison. A time more
than 5 minutes off is rejected, and changing the time breaks the signature. A repeated event id
returns `duplicate: true` and changes nothing. The event and the `PAID` status are saved together.
The amount must match the order total.

## AI support

Claude gets two read-only tools, tied in code to one order the user may already see. It cannot name
another order, whatever the question says. A reply is discarded, and a template used instead, if the
model called no tool or if its wording contradicts the real status. The `status` and `eta_seconds`
fields never come from the model. The wording check covers claims of delivered, cancelled and picked
up; it is a safety net, not proof that every sentence is right.

Delay reasons for ops are plain rules, not AI: they must be predictable and testable.

## Trade-offs

| Choice | Gain | Cost |
|---|---|---|
| One process for API, worker and gateway | Simple and cheap to deploy | They share one CPU |
| Postgres as the queue | No lost jobs, one thing fewer to run | A dedicated queue handles far more jobs per second |
| Reserve the seat at offer time | Capacity is never exceeded | An ignored offer holds a seat for 30 seconds |
| One offer at a time | Simple and fair | Slower than asking several riders at once |
| Plain SQL, no ORM | Locks are visible | More typing |
| Roles read from the token | No database read per request | A role change waits for a new token |

## With more time

Automatic reassignment when a rider vanishes, real refunds, road-based ETAs, surge-aware assignment,
and separate processes for the worker and the gateway.
