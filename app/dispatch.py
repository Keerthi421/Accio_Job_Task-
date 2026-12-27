"""Finds a rider for every READY order. Runs in the background, never inside a request.

The queue is the dispatch_jobs table. Each step runs in one transaction that locks, always
in this order: the job, then the order, then at most one rider. A fixed order means two
transactions can never wait for each other in a circle (a deadlock).

A rider's `load` counts carried orders AND unanswered offers. Taking the seat when the offer
is made, not when it is accepted, means an accept can never exceed the rider's capacity.
"""
import asyncio
import logging
from uuid import UUID, uuid4

from . import cache, db
from .config import get_settings
from .errors import ApiError

log = logging.getLogger("tomato.dispatch")
WORKERS = 4
_wake = asyncio.Event()


def wake() -> None:
    """There is new work: do not wait for the timer."""
    _wake.set()


async def enqueue(conn, order_id: UUID) -> None:
    await conn.execute("INSERT INTO dispatch_jobs (order_id) VALUES ($1)", order_id)


async def release_rider(conn, order) -> None:
    """Free the seat held by a finished order. The caller has locked the order."""
    rider_id = order["rider_id"]
    if rider_id is None:
        # Not assigned yet, but an offer may be holding a seat.
        rider_id = await conn.fetchval(
            """UPDATE offers SET status = 'CANCELLED'
               WHERE order_id = $1 AND status = 'PENDING' RETURNING rider_id""",
            order["id"],
        )
    if rider_id:
        await conn.execute("UPDATE users SET load = load - 1 WHERE id = $1", rider_id)


async def retry_waiting() -> None:
    """A rider became available, so orders that found nobody should look again now."""
    updated = await db.pool().execute(
        """UPDATE dispatch_jobs SET run_at = now() WHERE order_id IN (
               SELECT order_id FROM dispatch_jobs WHERE waiting AND run_at > now()
               FOR UPDATE SKIP LOCKED)"""
    )
    if updated != "UPDATE 0":
        wake()


async def _choose_rider(conn, order) -> UUID | None:
    """Reserve a seat with the best available rider and return their id."""
    nearby = await cache.nearby_riders(
        order["pickup_lat"], order["pickup_lng"], get_settings().dispatch_radius_m
    )
    if not nearby:
        return None
    rows = await conn.fetch(
        """SELECT u.id,
                  (SELECT count(*) FROM offers f
                    WHERE f.order_id = $2 AND f.rider_id = u.id) AS times_asked,
                  -- Batching: already collecting here, for a drop within about 2 km.
                  EXISTS (SELECT 1 FROM orders b
                           WHERE b.rider_id = u.id AND b.status = 'READY'
                             AND b.restaurant_id = $3
                             AND abs(b.drop_lat - $4) < 0.018
                             AND abs(b.drop_lng - $5) < 0.018) AS same_route
           FROM users u WHERE u.id = ANY($1::uuid[]) AND u.load < u.capacity""",
        nearby, order["id"], order["restaurant_id"], order["drop_lat"], order["drop_lng"],
    )
    rank = {rider_id: position for position, rider_id in enumerate(nearby)}
    # People who have not been asked yet come first, then shared routes, then distance.
    rows.sort(key=lambda r: (r["times_asked"], not r["same_route"], rank[r["id"]]))
    for r in rows:
        # The check and the change are one statement. If another worker took the last seat
        # a moment ago, this updates nothing and we try the next rider.
        reserved = await conn.fetchval(
            "UPDATE users SET load = load + 1 WHERE id = $1 AND load < capacity RETURNING id",
            r["id"],
        )
        if reserved:
            return reserved
    return None


async def _process(conn, order_id: UUID) -> None:
    """Move one order a step forward. Runs inside the transaction that holds its job."""
    order = await conn.fetchrow(
        """SELECT o.*, r.lat AS pickup_lat, r.lng AS pickup_lng,
                  extract(epoch FROM now() - o.updated_at)::float8 AS waited
           FROM orders o JOIN users r ON r.id = o.restaurant_id
           WHERE o.id = $1 FOR UPDATE OF o""",
        order_id,
    )
    if order["status"] != "READY" or order["rider_id"]:
        await conn.execute("DELETE FROM dispatch_jobs WHERE order_id = $1", order_id)
        return

    # clock_timestamp() is the real time; now() would be the start of the transaction.
    offer = await conn.fetchrow(
        """SELECT id, rider_id, expires_at, expires_at <= clock_timestamp() AS expired
           FROM offers WHERE order_id = $1 AND status = 'PENDING'""",
        order_id,
    )
    if offer and not offer["expired"]:
        await conn.execute(
            "UPDATE dispatch_jobs SET run_at = $2, waiting = false WHERE order_id = $1",
            order_id, offer["expires_at"],
        )
        return
    if offer:
        # Give the seat back and stop here. The job is still due, so the next step looks
        # for another rider without this transaction ever holding two rider locks.
        await conn.execute("UPDATE offers SET status = 'EXPIRED' WHERE id = $1", offer["id"])
        await conn.execute("UPDATE users SET load = load - 1 WHERE id = $1", offer["rider_id"])
        return

    rider_id = await _choose_rider(conn, order)
    if rider_id is None:
        # Look again soon, but less and less often the longer nobody turns up.
        delay = min(300.0, max(1.0, order["waited"] / 10))
        await conn.execute(
            """UPDATE dispatch_jobs SET waiting = true,
                   run_at = clock_timestamp() + make_interval(secs => $2) WHERE order_id = $1""",
            order_id, delay,
        )
        return
    expires_at = await conn.fetchval(
        """INSERT INTO offers (id, order_id, rider_id, expires_at)
           VALUES ($1, $2, $3, clock_timestamp() + make_interval(secs => $4))
           RETURNING expires_at""",
        uuid4(), order_id, rider_id, get_settings().offer_seconds,
    )
    await conn.execute(
        "UPDATE dispatch_jobs SET run_at = $2, waiting = false WHERE order_id = $1",
        order_id, expires_at,
    )


async def process_next() -> bool:
    """Handle one due job. Returns False when there is nothing to do."""
    order_id = None
    try:
        async with db.pool().acquire() as conn, conn.transaction():
            # SKIP LOCKED: workers (or other servers) never pick up the same job.
            order_id = await conn.fetchval(
                """SELECT order_id FROM dispatch_jobs WHERE run_at <= now()
                   ORDER BY run_at LIMIT 1 FOR UPDATE SKIP LOCKED"""
            )
            if order_id is None:
                return False
            await _process(conn, order_id)
    except Exception:
        if order_id is None:
            raise
        # One bad order must not block the rest: put it at the back of the queue.
        log.exception("dispatch failed for order %s", order_id)
        await db.pool().execute(
            "UPDATE dispatch_jobs SET run_at = now() + interval '5 seconds' WHERE order_id = $1",
            order_id,
        )
    return True


async def _drain() -> None:
    while await process_next():
        pass


async def run() -> None:
    """Work until the queue is empty, then sleep until the next job is due."""
    while True:
        try:
            _wake.clear()
            await asyncio.gather(*(_drain() for _ in range(WORKERS)))
            # No constant polling: an idle server leaves a free-tier database asleep.
            wait = await db.pool().fetchval(
                "SELECT extract(epoch FROM min(run_at) - clock_timestamp())::float8 FROM dispatch_jobs"
            )
            wait = 600.0 if wait is None else min(600.0, max(0.02, wait))
            try:
                await asyncio.wait_for(_wake.wait(), wait)
            except TimeoutError:
                pass
        except Exception:
            log.exception("dispatch loop failed, retrying")
            await asyncio.sleep(1)


async def accept(rider_id: UUID, offer_id: UUID) -> UUID:
    """Turn an offer into an assignment. Returns the order id."""
    async with db.pool().acquire() as conn, conn.transaction():
        order_id = await conn.fetchval(
            "SELECT order_id FROM offers WHERE id = $1 AND rider_id = $2", offer_id, rider_id
        )
        if order_id is None:
            raise ApiError(404, "offer_not_found", "There is no such offer for this rider.")
        # The worker and cancellations take this same lock, so an accept and a timeout can
        # never both win. Everything below reads the state left by whoever came first.
        await conn.execute("SELECT 1 FROM orders WHERE id = $1 FOR UPDATE", order_id)
        offer = await conn.fetchrow(
            "SELECT status, expires_at <= clock_timestamp() AS expired FROM offers WHERE id = $1",
            offer_id,
        )
        if offer["status"] == "ACCEPTED":
            return order_id  # the app retried after a lost reply
        if offer["status"] != "PENDING" or offer["expired"]:
            raise ApiError(409, "offer_expired", "This offer is no longer open.")
        await conn.execute("UPDATE offers SET status = 'ACCEPTED' WHERE id = $1", offer_id)
        await conn.execute(
            "UPDATE orders SET rider_id = $2, updated_at = now() WHERE id = $1", order_id, rider_id
        )
    await cache.set_carrying(rider_id, order_id, True)
    await cache.publish(order_id, {"type": "status"})
    return order_id
