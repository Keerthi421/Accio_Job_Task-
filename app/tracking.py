"""Live order tracking over Server-Sent Events (SSE)."""
import asyncio
import json
from uuid import UUID

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse

from . import cache, db
from .geo import eta_seconds
from .orders import load_order
from .security import User, current_user

router = APIRouter(prefix="/api/orders", tags=["tracking"])
RESYNC_SECONDS = 15


class Tracker:
    """Everything a customer sees about one order, and how it changes."""

    def __init__(self, order_id: UUID):
        self.order_id = order_id

    async def reload(self) -> None:
        """Read the truth from Postgres, and the rider's position from Redis."""
        row = await db.pool().fetchrow(
            """SELECT o.status, o.rider_id, o.drop_lat, o.drop_lng, r.lat, r.lng,
                      extract(epoch FROM now() - o.updated_at)::float8 AS seconds_in_status
               FROM orders o JOIN users r ON r.id = o.restaurant_id WHERE o.id = $1""",
            self.order_id,
        )
        self.status = row["status"]
        self.rider_id = row["rider_id"]
        self.restaurant = (row["lat"], row["lng"])
        self.drop = (row["drop_lat"], row["drop_lng"]) if row["drop_lat"] is not None else None
        self.seconds_in_status = row["seconds_in_status"]
        self.position = None
        if self.rider_id and not self.finished:
            self.position = await cache.rider_position(self.rider_id)

    @property
    def finished(self) -> bool:
        return self.status in ("DELIVERED", "CANCELLED")

    def view(self) -> dict:
        rider = None
        if self.rider_id:
            lat, lng = self.position or (None, None)
            rider = {"id": str(self.rider_id), "lat": lat, "lng": lng,
                     "online": self.position is not None}
        return {
            "order_id": str(self.order_id),
            "status": self.status,
            "rider": rider,
            "eta_seconds": eta_seconds(
                self.status, self.restaurant, self.drop, self.position, self.seconds_in_status
            ),
        }


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps({'type': event, **data})}\n\n"


async def _stream(order_id: UUID):
    # Subscribe first and read second, so nothing that happens in between is missed.
    queue = cache.hub.subscribe(order_id)
    try:
        tracker = Tracker(order_id)
        await tracker.reload()
        yield _sse("status", tracker.view())
        while not tracker.finished:
            try:
                event = await asyncio.wait_for(queue.get(), RESYNC_SECONDS)
            except TimeoutError:
                # Quiet for a while: resend the full picture. This keeps proxies from closing
                # the connection and repairs anything Redis pub/sub may have dropped.
                await tracker.reload()
                yield _sse("status", tracker.view())
                continue
            if event["type"] == "location":
                tracker.position = (event["lat"], event["lng"])
                yield _sse("location", tracker.view())
            else:
                await tracker.reload()
                yield _sse("status", tracker.view())
    finally:
        cache.hub.unsubscribe(order_id, queue)


@router.get("/{order_id}/track")
async def track(order_id: UUID, user: User = Depends(current_user)):
    """Events are `status` and `location`. The stream ends when the order is finished."""
    await load_order(order_id, user)  # 404 or 403 before the stream starts
    return StreamingResponse(
        _stream(order_id), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
