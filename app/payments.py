"""Signed payment webhook, plus the mock provider that calls it."""
import hashlib
import hmac
import json
import logging
import re
import time
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, Request
from pydantic import BaseModel, Field, ValidationError

from . import db
from .config import get_settings
from .errors import ApiError
from .orders import load_order
from .security import User, require

router = APIRouter(tags=["payments"])
log = logging.getLogger("tomato.payments")

SIGNATURE = re.compile(r"t=([0-9]{1,12}),\s*v1=([0-9a-fA-F]{64})")


class PaymentData(BaseModel):
    order_id: UUID
    amount: Decimal = Field(ge=0, allow_inf_nan=False)


class PaymentEvent(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    type: str
    data: dict


def sign(secret: str, timestamp: int, raw_body: bytes) -> str:
    message = str(timestamp).encode() + b"." + raw_body
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def verify_signature(header: str | None, raw_body: bytes) -> None:
    s = get_settings()
    match = SIGNATURE.fullmatch((header or "").strip())
    if not match:
        raise ApiError(401, "invalid_signature", "X-Signature is missing or badly formed.")
    timestamp, given = int(match[1]), match[2].lower()
    expected = sign(s.payment_webhook_secret, timestamp, raw_body)
    # compare_digest takes the same time wherever the strings differ, so it leaks nothing.
    if not hmac.compare_digest(expected, given):
        raise ApiError(401, "invalid_signature", "The signature does not match the body.")
    # The time is part of the signed text, so an old capture cannot be given a new time.
    if abs(time.time() - timestamp) > s.webhook_tolerance_seconds:
        raise ApiError(401, "stale_signature", "The signature is too old.")


def _parse(model, data):
    try:
        return model.model_validate(data)
    except ValidationError as e:
        details = [
            {"field": ".".join(map(str, x["loc"])), "message": x["msg"]} for x in e.errors()
        ]
        raise ApiError(422, "validation_error", "The event is not valid.", details) from None


@router.post("/api/payments/webhook")
async def webhook(request: Request):
    # Check the exact bytes received: re-encoding the JSON could change them.
    raw = await request.body()
    verify_signature(request.headers.get("x-signature"), raw)
    try:
        payload = json.loads(raw)
    except ValueError:
        raise ApiError(422, "validation_error", "The body is not valid JSON.") from None
    event = _parse(PaymentEvent, payload)
    if event.type != "payment.succeeded":
        return {"received": True, "ignored": True}
    data = _parse(PaymentData, event.data)

    async with db.pool().acquire() as conn, conn.transaction():
        order = await conn.fetchrow("SELECT * FROM orders WHERE id = $1 FOR UPDATE", data.order_id)
        if order is None:
            raise ApiError(404, "order_not_found", "There is no order with this id.")
        if data.amount != order["total"]:
            raise ApiError(422, "amount_mismatch", "The amount does not match the order total.")
        # The event and its effect are saved together: both happen or neither does.
        inserted = await conn.fetchval(
            """INSERT INTO payment_events (id, order_id, amount) VALUES ($1, $2, $3)
               ON CONFLICT (id) DO NOTHING RETURNING id""",
            event.id, data.order_id, data.amount,
        )
        if inserted is None:
            return {"received": True, "duplicate": True}
        if order["payment_status"] == "PENDING":
            # Money that arrives after a cancellation has to go back.
            new = "REFUND_DUE" if order["status"] == "CANCELLED" else "PAID"
            await conn.execute(
                "UPDATE orders SET payment_status = $2, updated_at = now() WHERE id = $1",
                order["id"], new,
            )
    return {"received": True, "duplicate": False}


async def _mock_provider_send(order_id: UUID, amount: Decimal) -> None:
    """Stands in for a real payment company: calls our webhook over HTTP, signed."""
    s = get_settings()
    raw = json.dumps({
        "id": f"evt_{uuid4().hex}",
        "type": "payment.succeeded",
        "data": {"order_id": str(order_id), "amount": float(amount)},
    }).encode()
    now = int(time.time())
    headers = {
        "Content-Type": "application/json",
        "X-Signature": f"t={now},v1={sign(s.payment_webhook_secret, now, raw)}",
    }
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            url = f"http://127.0.0.1:{s.port}/api/payments/webhook"
            (await client.post(url, content=raw, headers=headers)).raise_for_status()
    except httpx.HTTPError:
        log.exception("mock payment for order %s failed", order_id)


@router.post("/api/orders/{order_id}/pay", status_code=202)
async def pay(order_id: UUID, tasks: BackgroundTasks, user: User = Depends(require("customer"))):
    """Ask the mock provider to take payment. The result arrives through the webhook."""
    order = await load_order(order_id, user)
    if order["status"] == "CANCELLED" or order["payment_status"] != "PENDING":
        raise ApiError(409, "not_payable", "This order does not need a payment.")
    tasks.add_task(_mock_provider_send, order_id, order["total"])
    return {"order_id": order_id, "payment": "processing"}
