"""Works out what an order is waiting for, and whether it is late. Rules, not AI."""
from uuid import UUID

from fastapi import APIRouter, Depends

from . import cache, db
from .security import require

router = APIRouter(prefix="/api/ops", tags=["ops"])

# Seconds each stage may take before the order counts as late.
LIMITS = {
    "AWAITING_PAYMENT": 5 * 60,
    "RESTAURANT_NOT_ACCEPTED": 5 * 60,
    "KITCHEN_PREPARING": 20 * 60,
    "NO_RIDER_AVAILABLE": 3 * 60,
    "RIDERS_NOT_RESPONDING": 3 * 60,
    "OFFERED_TO_RIDER": 3 * 60,
    "RIDER_GOING_TO_RESTAURANT": 15 * 60,
    "ON_THE_WAY": 30 * 60,
    "RIDER_OFFLINE": 0,
}
EXPLANATIONS = {
    "AWAITING_PAYMENT": "The payment has not been confirmed yet.",
    "RESTAURANT_NOT_ACCEPTED": "The restaurant has not accepted the order yet.",
    "KITCHEN_PREPARING": "The restaurant is preparing the food.",
    "NO_RIDER_AVAILABLE": "The food is ready and we are looking for a free rider nearby.",
    "RIDERS_NOT_RESPONDING": "The food is ready, but riders we asked did not answer in time.",
    "OFFERED_TO_RIDER": "The food is ready and a rider has been asked to collect it.",
    "RIDER_GOING_TO_RESTAURANT": "A rider is on the way to the restaurant.",
    "ON_THE_WAY": "The rider has the food and is on the way.",
    "RIDER_OFFLINE": "We have lost contact with the rider's phone.",
    "FINISHED": "The order is finished.",
}


def classify(*, status: str, paid: bool, has_rider: bool, rider_online: bool,
             offer_open: bool, offers_expired: int, seconds_in_status: float) -> dict:
    """Pure function, so every rule can be tested without a database."""
    if status in ("DELIVERED", "CANCELLED"):
        reason = "FINISHED"
    elif status == "PLACED":
        reason = "RESTAURANT_NOT_ACCEPTED" if paid else "AWAITING_PAYMENT"
    elif status == "ACCEPTED":
        reason = "KITCHEN_PREPARING"
    elif has_rider and not rider_online:
        reason = "RIDER_OFFLINE"
    elif status == "PICKED_UP":
        reason = "ON_THE_WAY"
    elif has_rider:
        reason = "RIDER_GOING_TO_RESTAURANT"
    elif offers_expired:
        reason = "RIDERS_NOT_RESPONDING"
    else:
        reason = "OFFERED_TO_RIDER" if offer_open else "NO_RIDER_AVAILABLE"
    return {
        "late": reason in LIMITS and seconds_in_status > LIMITS[reason],
        "reason": reason,
        "explanation": EXPLANATIONS[reason],
        "seconds_in_status": round(seconds_in_status),
    }


_FACTS = """
    SELECT o.id, o.status, o.payment_status, o.rider_id,
           extract(epoch FROM now() - o.updated_at)::float8 AS seconds_in_status,
           EXISTS (SELECT 1 FROM offers f
                    WHERE f.order_id = o.id AND f.status = 'PENDING') AS offer_open,
           (SELECT count(*) FROM offers f
             WHERE f.order_id = o.id AND f.status = 'EXPIRED') AS offers_expired
    FROM orders o
"""


async def _classify_row(row) -> dict:
    online = bool(row["rider_id"]) and await cache.rider_position(row["rider_id"]) is not None
    return classify(
        status=row["status"], paid=row["payment_status"] == "PAID",
        has_rider=row["rider_id"] is not None, rider_online=online,
        offer_open=row["offer_open"], offers_expired=row["offers_expired"],
        seconds_in_status=row["seconds_in_status"],
    )


async def for_order(order_id: UUID) -> dict:
    return await _classify_row(await db.pool().fetchrow(_FACTS + " WHERE o.id = $1", order_id))


@router.get("/delays", dependencies=[Depends(require("admin"))])
async def delays(late_only: bool = False):
    """The 200 oldest open orders, each with the reason it is waiting, plus a count per reason."""
    rows = await db.pool().fetch(
        _FACTS + " WHERE o.status NOT IN ('DELIVERED', 'CANCELLED') ORDER BY o.created_at LIMIT 200"
    )
    orders, counts = [], {}
    for row in rows:
        result = await _classify_row(row)
        if late_only and not result["late"]:
            continue
        orders.append({"order_id": row["id"], "status": row["status"], **result})
        counts[result["reason"]] = counts.get(result["reason"], 0) + 1
    return {"counts": counts, "orders": orders}
