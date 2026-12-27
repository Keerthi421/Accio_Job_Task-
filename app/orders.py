"""Create, read and move orders."""
import hashlib
import json
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID, uuid4

import asyncpg
from fastapi import APIRouter, Depends, Header, Response
from pydantic import AliasChoices, BaseModel, BeforeValidator, Field

from . import cache, db, dispatch
from .config import get_settings
from .errors import ApiError
from .geo import Location
from .security import User, current_user, require
from .state_machine import check_transition

router = APIRouter(prefix="/api/orders", tags=["orders"])


class Item(BaseModel):
    # The brief does not fix the item fields, so common spellings are accepted.
    name: str = Field(
        "Item", min_length=1, max_length=200,
        validation_alias=AliasChoices("name", "item", "item_name", "title"),
    )
    quantity: int = Field(1, ge=1, le=100, validation_alias=AliasChoices("quantity", "qty"))
    price: Decimal | None = Field(
        None, ge=0, le=100_000, max_digits=8, decimal_places=2, allow_inf_nan=False,
        validation_alias=AliasChoices("price", "unit_price"),
    )


class CreateOrder(BaseModel):
    restaurant_id: UUID
    items: list[Item] = Field(min_length=1, max_length=50)
    drop: Location | None = Field(
        None,
        validation_alias=AliasChoices(
            "drop", "dropoff", "drop_location", "delivery_location", "location"
        ),
    )


Status = Annotated[
    Literal["PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"],
    BeforeValidator(lambda v: v.upper() if isinstance(v, str) else v),
]


class ChangeStatus(BaseModel):
    status: Status


def order_json(row: asyncpg.Record) -> dict:
    return {
        "id": row["id"],
        "status": row["status"],
        "total": float(row["total"]),
        "payment_status": row["payment_status"],
        "items": row["items"],
        "customer_id": row["customer_id"],
        "restaurant_id": row["restaurant_id"],
        "rider_id": row["rider_id"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def check_access(user: User, order: asyncpg.Record) -> None:
    """Only the people on an order, and admins, may see or change it."""
    if user.role != "admin" and order[f"{user.role}_id"] != user.id:
        raise ApiError(403, "forbidden", "This order belongs to someone else.")


async def load_order(order_id: UUID, user: User) -> asyncpg.Record:
    row = await db.pool().fetchrow("SELECT * FROM orders WHERE id = $1", order_id)
    if row is None:
        raise ApiError(404, "order_not_found", "There is no order with this id.")
    check_access(user, row)
    return row


async def add_event(conn, order_id: UUID, status: str, actor_id: UUID | None) -> None:
    await conn.execute(
        "INSERT INTO order_events (order_id, status, actor_id) VALUES ($1, $2, $3)",
        order_id, status, actor_id,
    )


@router.post("", status_code=201, dependencies=[cache.per_user("orders", 600)])
async def create_order(
    body: CreateOrder,
    response: Response,
    idempotency_key: str = Header(min_length=1, max_length=200),
    user: User = Depends(require("customer")),
):
    default_price = Decimal(get_settings().default_item_price)
    items = [
        {"name": i.name, "quantity": i.quantity,
         "price": float(default_price if i.price is None else i.price)}
        for i in body.items
    ]
    # The total is always worked out here and never taken from the client.
    total = sum((default_price if i.price is None else i.price) * i.quantity for i in body.items)
    request_hash = hashlib.sha256(
        json.dumps(body.model_dump(mode="json"), sort_keys=True).encode()
    ).hexdigest()

    async with db.pool().acquire() as conn, conn.transaction():
        restaurant = await conn.fetchval(
            "SELECT 1 FROM users WHERE id = $1 AND role = 'restaurant'", body.restaurant_id
        )
        if not restaurant:
            raise ApiError(404, "restaurant_not_found", "There is no restaurant with this id.")
        # Two identical requests can arrive together. The UNIQUE constraint lets one insert
        # win; the other waits for it, inserts nothing, and returns the winner's order.
        # Without a drop point, deliver to the customer's saved location.
        row = await conn.fetchrow(
            """INSERT INTO orders (id, customer_id, restaurant_id, items, total,
                                   drop_lat, drop_lng, idempotency_key, request_hash)
               SELECT $1, $2, $3, $4, $5, COALESCE($6, c.lat), COALESCE($7, c.lng), $8, $9
               FROM users c WHERE c.id = $2
               ON CONFLICT (customer_id, idempotency_key) DO NOTHING
               RETURNING *""",
            uuid4(), user.id, body.restaurant_id, items, total,
            body.drop.lat if body.drop else None, body.drop.lng if body.drop else None,
            idempotency_key, request_hash,
        )
        if row:
            await add_event(conn, row["id"], "PLACED", user.id)
            return order_json(row)
        row = await conn.fetchrow(
            "SELECT * FROM orders WHERE customer_id = $1 AND idempotency_key = $2",
            user.id, idempotency_key,
        )
    if row is None:  # a valid token for a user this database does not have
        raise ApiError(401, "unauthenticated", "This account no longer exists.")
    if row["request_hash"] != request_hash:
        raise ApiError(
            409, "idempotency_conflict", "This Idempotency-Key was used for a different order."
        )
    response.status_code = 200
    response.headers["Idempotent-Replayed"] = "true"
    return order_json(row)


@router.get("/{order_id}")
async def get_order(order_id: UUID, user: User = Depends(current_user)):
    return order_json(await load_order(order_id, user))


@router.post("/{order_id}/status")
async def change_status(order_id: UUID, body: ChangeStatus, user: User = Depends(current_user)):
    new = body.status
    async with db.pool().acquire() as conn, conn.transaction():
        # FOR UPDATE makes simultaneous changes queue up, so each one checks fresh data.
        order = await conn.fetchrow("SELECT * FROM orders WHERE id = $1 FOR UPDATE", order_id)
        if order is None:
            raise ApiError(404, "order_not_found", "There is no order with this id.")
        check_access(user, order)
        check_transition(
            order["status"], new, user.role,
            paid=order["payment_status"] == "PAID", has_rider=order["rider_id"] is not None,
        )
        row = await conn.fetchrow(
            """UPDATE orders SET status = $2, updated_at = now(),
                   payment_status = CASE WHEN $2 = 'CANCELLED' AND payment_status = 'PAID'
                                         THEN 'REFUND_DUE' ELSE payment_status END
               WHERE id = $1 RETURNING *""",
            order_id, new,
        )
        await add_event(conn, order_id, new, user.id)
        if new == "READY":
            # Saved in the same transaction: a READY order always has a dispatch job.
            await dispatch.enqueue(conn, order_id)
        elif new in ("DELIVERED", "CANCELLED"):
            await dispatch.release_rider(conn, order)

    if new == "READY":
        dispatch.wake()
    elif new in ("DELIVERED", "CANCELLED"):
        if order["rider_id"]:
            await cache.set_carrying(order["rider_id"], order_id, False)
        await dispatch.retry_waiting()  # someone may have just become free
    await cache.publish(order_id, {"type": "status"})
    return order_json(row)
