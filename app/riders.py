"""What the rider app calls: location pings, offers, accept."""
from uuid import UUID

from fastapi import APIRouter, Depends

from . import cache, db, dispatch
from .errors import ApiError
from .geo import Location
from .security import User, require

router = APIRouter(prefix="/api/riders", tags=["riders"])


async def this_rider(id: UUID, user: User = Depends(require("rider", "admin"))) -> UUID:
    """Riders act only as themselves."""
    if user.role == "rider" and user.id != id:
        raise ApiError(403, "forbidden", "You can only act as yourself.")
    return id


@router.post("/{id}/location", dependencies=[cache.per_user("ping", 300)])
async def ping(body: Location, rider_id: UUID = Depends(this_rider)):
    """Called every 5 seconds. Writes only to Redis, never to Postgres."""
    came_online, order_ids = await cache.save_ping(rider_id, body.lat, body.lng)
    for order_id in order_ids:
        await cache.publish(order_id, {"type": "location", "lat": body.lat, "lng": body.lng})
    if came_online:
        await dispatch.retry_waiting()
    return {"ok": True}


@router.get("/{id}")
async def get_rider(rider_id: UUID = Depends(this_rider)):
    row = await db.pool().fetchrow(
        "SELECT id, name, capacity, load FROM users WHERE id = $1 AND role = 'rider'", rider_id
    )
    if row is None:
        raise ApiError(404, "rider_not_found", "There is no rider with this id.")
    position = await cache.rider_position(rider_id)
    return {
        **dict(row),
        "online": position is not None,
        "location": {"lat": position[0], "lng": position[1]} if position else None,
    }


@router.get("/{id}/offers")
async def offers(rider_id: UUID = Depends(this_rider)):
    rows = await db.pool().fetch(
        """SELECT id AS offer_id, order_id, expires_at FROM offers
           WHERE rider_id = $1 AND status = 'PENDING' AND expires_at > now()
           ORDER BY created_at""",
        rider_id,
    )
    return {"offers": [dict(r) for r in rows]}


@router.post("/{id}/offers/{offer_id}/accept")
async def accept(offer_id: UUID, rider_id: UUID = Depends(this_rider)):
    order_id = await dispatch.accept(rider_id, offer_id)
    return {"offer_id": offer_id, "order_id": order_id, "rider_id": rider_id, "status": "ACCEPTED"}
