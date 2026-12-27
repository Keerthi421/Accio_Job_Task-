# Tomato Live

Backend for food delivery: orders, payments, rider dispatch, live tracking and support answers.
Built for India AI Open, Round 2 (Software Engineer, Backend, Build level).

- **Live API:** TODO_LIVE_URL
- **API docs:** TODO_LIVE_URL/docs
- **Design:** [ARCHITECTURE.md](ARCHITECTURE.md)

Python 3.12, FastAPI, Postgres, Redis. One deployable process.

## Test logins

`POST /api/auth/login` with one of these emails and the password `TODO_DEMO_PASSWORD`:

| Role | Email |
|---|---|
| Customer | `customer@tomato.test` |
| Restaurant | `restaurant@tomato.test` |
| Rider | `rider@tomato.test` |
| Admin | `admin@tomato.test` |

The reply contains a `token`. Send it as `Authorization: Bearer <token>`. In `/docs`, press
**Authorize** and paste it.

## Run it locally

```bash
docker compose up -d                 # Postgres and Redis
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env                 # then fill in JWT_SECRET and DEMO_PASSWORD
uvicorn app.main:app --port 8000
```

Open <http://localhost:8000/docs>. Tables are created at startup.

```bash
pytest                               # needs the Postgres and Redis from docker compose
python scripts/simulate.py --riders 100 --orders 200
```

## The life of an order

| Step | Call | Who |
|---|---|---|
| 1. Place | `POST /api/orders` with an `Idempotency-Key` header | customer |
| 2. Pay | `POST /api/orders/:id/pay`; the mock provider then calls the webhook | customer |
| 3. Accept | `POST /api/orders/:id/status` `{"status": "ACCEPTED"}` | restaurant |
| 4. Ready | the same, with `READY`; dispatch starts | restaurant |
| 5. Get offers | `GET /api/riders/:id/offers` | rider |
| 6. Take one | `POST /api/riders/:id/offers/:offerId/accept` | rider |
| 7. Deliver | status `PICKED_UP`, then `DELIVERED` | rider |

Order body: `{"restaurant_id": "...", "items": [{"name": "Dosa", "quantity": 2, "price": 80}],
"drop": {"lat": 12.98, "lng": 77.60}}`. `drop` is optional and defaults to the customer's saved
location. There is no menu service, so the item price comes from the request; an item without a
price costs `DEFAULT_ITEM_PRICE`. The total is always calculated on the server.

**Cancelling:** customers until the food is READY; restaurants until pickup; nobody after that.
Cancelling a paid order sets `payment_status` to `REFUND_DUE`.

### Live tracking

`GET /api/orders/:id/track` is a Server-Sent Events stream (send the token in the header):

```
event: location
data: {"type": "location", "order_id": "...", "status": "PICKED_UP",
       "rider": {"id": "...", "lat": 12.97, "lng": 77.59, "online": true}, "eta_seconds": 312}
```

Events are `status` and `location`. The first arrives immediately and the stream closes after
`DELIVERED` or `CANCELLED`.

### Other endpoints

- `POST /api/riders/:id/location` `{"lat", "lng"}`, every 5 seconds
- `POST /api/payments/webhook`, signed with `X-Signature: t=<unix>,v1=<hmac>`
- `POST /api/support/ask` `{"question": "Why is it late?", "order_id": "..."}`
- `GET /api/ops/delays` (admin): what every open order is waiting for
- `POST /api/eval/actors`: test hook, only when `EVAL_HOOKS_ENABLED=true`

Every error has the shape `{"error": {"code", "message", "details"}}`.

## Feature status

| Item | Status |
|---|---|
| M1 Auth, roles, validation, one error format | Done |
| M2 Order states, idempotent creation | Done |
| M3 Rider locations, offline after 60 s | Done, Redis GEO |
| M4 Dispatch, 30 s offers, safe in parallel | Done |
| M5 Live tracking with ETA | Done, SSE. ETA is distance at 20 km/h, not real traffic |
| M6 Signed, idempotent payment webhook | Done |
| M7 AI support and delay reasons | Done. Uses Claude when `ANTHROPIC_API_KEY` is set, otherwise templates over the same data |
| G1 Tests for dispatch races | Done, `tests/test_dispatch.py` |
| G2 Simulator | Done, `scripts/simulate.py` |
| Bonus: batching two orders on one route | Done |
| Bonus: rate limiting | Done, per user and per minute |
| Bonus: surge-aware assignment | Not built |

**Measured** on a laptop with local Postgres and Redis: 100 riders and 300 orders in 60 seconds
(twice the rate in the brief). All 300 were delivered with no double assignment and no rider over
capacity. Over four runs, the median time from READY to accepted was 0.7 to 1.1 seconds and the worst
was 13.9 seconds. The server used roughly 0.4 to 0.7 of a CPU core.

## Known limits

- Refunds are only marked `REFUND_DUE`; nothing sends the money back.
- A rider who accepts and then disappears keeps the order. Support and ops see `RIDER_OFFLINE`,
  but reassigning it is manual.
- A login token stays valid until it expires (24 hours); there is no logout.

## Deploy

1. Create a Postgres database on Neon and copy the **direct** (not pooled) connection string.
2. On Render choose **New > Blueprint** and pick this repo. `render.yaml` creates the web service
   and Redis, and asks for `DATABASE_URL`, `DEMO_PASSWORD` and `ANTHROPIC_API_KEY` (optional).
3. Check `/ready`, then run the simulator with `--url` set to the live address.

## AI usage log

| What | Tool | How it was used |
|---|---|---|
| Plan and architecture | Claude Code (Opus 5.6) | Proposed the plan and build order from the brief. I chose Python |
| Application code, tests, simulator | Claude Code (Opus 5.6) | Generated |
| Debugging | Claude Code (Opus 5.6) | Ran the tests and simulator, and fixed what they found |
| README and ARCHITECTURE | Claude Code (Opus 5.6) | Generated |

Found by testing: the check that rejects wrong AI answers also rejected "has not been delivered".
Tried and dropped: a change meant to lower CPU use, because repeated runs showed no clear gain.
