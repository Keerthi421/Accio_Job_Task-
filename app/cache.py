"""Redis: live rider positions, live event fan-out, and rate limits.

Nothing here is the source of truth. If Redis is wiped, riders reappear with their next
ping and everything else is read again from Postgres.
"""
import asyncio
import json
import logging
import time
from collections import defaultdict
from uuid import UUID

import redis.asyncio as aioredis
from fastapi import Depends, Request
from redis.exceptions import RedisError

from . import db
from .config import get_settings
from .errors import ApiError
from .security import User, current_user

log = logging.getLogger("tomato.cache")
_redis: aioredis.Redis | None = None

GEO = "riders:geo"    # GEO set: rider id -> position
SEEN = "riders:seen"  # sorted set: rider id -> time of last ping


def _orders_key(rider_id) -> str:
    return f"rider:{rider_id}:orders"


async def connect(url: str) -> None:
    global _redis
    _redis = aioredis.from_url(url, decode_responses=True)
    await _redis.ping()
    # Remember who is carrying what, in case Redis restarted empty.
    rows = await db.pool().fetch(
        "SELECT id, rider_id FROM orders WHERE rider_id IS NOT NULL AND status IN ('READY','PICKED_UP')"
    )
    for r in rows:
        await _redis.sadd(_orders_key(r["rider_id"]), str(r["id"]))


async def disconnect() -> None:
    if _redis:
        await _redis.aclose()


def client() -> aioredis.Redis:
    if _redis is None:
        raise RuntimeError("redis is not connected")
    return _redis


# --- Rider positions -----------------------------------------------------------------

async def save_ping(rider_id: UUID, lat: float, lng: float) -> tuple[bool, list[str]]:
    """Store a position. Returns (rider just came online, ids of orders they carry)."""
    pipe = client().pipeline(transaction=True)
    pipe.geoadd(GEO, (lng, lat, str(rider_id)))
    pipe.zadd(SEEN, {str(rider_id): time.time()})
    pipe.smembers(_orders_key(rider_id))
    _, added, order_ids = await pipe.execute()
    return bool(added), list(order_ids)


# One atomic step: drop riders who went quiet, then search the ones who are left.
_NEARBY = """
local stale = redis.call('ZRANGEBYSCORE', KEYS[2], '-inf', ARGV[1])
for _, id in ipairs(stale) do
  redis.call('ZREM', KEYS[1], id)
  redis.call('ZREM', KEYS[2], id)
end
return redis.call('GEOSEARCH', KEYS[1], 'FROMLONLAT', ARGV[2], ARGV[3],
                  'BYRADIUS', ARGV[4], 'm', 'ASC', 'COUNT', ARGV[5])
"""


async def nearby_riders(lat: float, lng: float, radius_m: int, limit: int = 200) -> list[UUID]:
    """Online riders in the radius, nearest first."""
    cutoff = time.time() - get_settings().rider_offline_seconds
    ids = await client().eval(_NEARBY, 2, GEO, SEEN, cutoff, lng, lat, radius_m, limit)
    return [UUID(i) for i in ids]


async def rider_position(rider_id: UUID) -> tuple[float, float] | None:
    """The (lat, lng) of a rider, or None if they are offline."""
    pipe = client().pipeline(transaction=False)
    pipe.zscore(SEEN, str(rider_id))
    pipe.geopos(GEO, str(rider_id))
    seen, position = await pipe.execute()
    if seen is None or seen < time.time() - get_settings().rider_offline_seconds:
        return None
    if not position or position[0] is None:
        return None
    lng, lat = position[0]
    return lat, lng


async def set_carrying(rider_id: UUID, order_id: UUID, carrying: bool) -> None:
    try:
        change = client().sadd if carrying else client().srem
        await change(_orders_key(rider_id), str(order_id))
    except RedisError:
        log.exception("could not update the orders carried by rider %s", rider_id)


# --- Live events ---------------------------------------------------------------------

async def publish(order_id, event: dict) -> None:
    """Tell everyone tracking this order. A lost event is repaired by their next resync."""
    try:
        await client().publish(f"order:{order_id}", json.dumps(event))
    except RedisError:
        log.exception("could not publish an event for order %s", order_id)


class Hub:
    """One Redis subscription per process, shared by every open tracking stream."""

    def __init__(self) -> None:
        self._queues: dict[str, set[asyncio.Queue]] = defaultdict(set)

    def subscribe(self, order_id) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=100)
        self._queues[str(order_id)].add(queue)
        return queue

    def unsubscribe(self, order_id, queue: asyncio.Queue) -> None:
        queues = self._queues.get(str(order_id))
        if queues:
            queues.discard(queue)
            if not queues:
                del self._queues[str(order_id)]

    def _deliver(self, order_id: str, event: dict) -> None:
        for queue in self._queues.get(order_id, ()):
            if queue.full():
                queue.get_nowait()  # a slow client loses the oldest event, not the newest
            queue.put_nowait(event)

    async def run(self) -> None:
        while True:
            try:
                async with client().pubsub() as pubsub:
                    await pubsub.psubscribe("order:*")
                    async for message in pubsub.listen():
                        if message["type"] == "pmessage":
                            order_id = message["channel"].removeprefix("order:")
                            self._deliver(order_id, json.loads(message["data"]))
            except RedisError:
                log.exception("lost the event subscription, reconnecting")
                await asyncio.sleep(1)


hub = Hub()


# --- Rate limits ---------------------------------------------------------------------

async def hit(key: str, limit: int) -> None:
    """Allow `limit` calls per minute per key (fixed window)."""
    if not get_settings().rate_limits_enabled:
        return
    name = f"rate:{key}:{int(time.time() // 60)}"
    try:
        pipe = client().pipeline(transaction=True)
        pipe.incr(name)
        pipe.expire(name, 60)
        count, _ = await pipe.execute()
    except RedisError:
        return  # taking orders matters more than counting them
    if count > limit:
        raise ApiError(429, "rate_limited", "Too many requests. Try again in a minute.",
                       {"limit_per_minute": limit})


def per_user(name: str, limit: int):
    async def check(user: User = Depends(current_user)) -> None:
        await hit(f"{name}:{user.id}", limit)

    return Depends(check)


def overall(name: str, limit: int):
    async def check(_: Request) -> None:
        await hit(name, limit)

    return Depends(check)
