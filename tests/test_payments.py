import asyncio
import time

from app import db

from .conftest import auth, move, place, send_payment, until


async def payment_status(client, actors, order):
    r = await client.get(f"/api/orders/{order['id']}", headers=auth(actors["customers"][0]))
    return r.json()["payment_status"]


async def test_forged_and_stale_webhooks_change_nothing(client, actors):
    order = (await place(client, actors)).json()
    now = int(time.time())
    for bad in ({"secret": "wrong-secret"}, {"tamper": True}, {"at": now - 310}, {"at": now + 310}):
        assert (await send_payment(client, order, **bad)).status_code == 401
    for header in ({}, {"X-Signature": "junk"}, {"X-Signature": b"t=1,v1=\xff"}):
        r = await client.post("/api/payments/webhook", content=b"{}", headers=header)
        assert r.status_code == 401
    assert await payment_status(client, actors, order) == "PENDING"


async def test_repeated_event_is_applied_once(client, actors):
    order = (await place(client, actors)).json()
    results = await asyncio.gather(
        *(send_payment(client, order, event_id=f"evt-{order['id']}") for _ in range(10)))
    assert all(r.status_code == 200 for r in results)
    assert sorted(r.json()["duplicate"] for r in results) == [False] + [True] * 9
    count = await db.pool().fetchval(
        "SELECT count(*) FROM payment_events WHERE order_id = $1", order["id"])
    assert count == 1
    assert await payment_status(client, actors, order) == "PAID"


async def test_wrong_amount_or_other_event_type_does_not_pay(client, actors):
    order = (await place(client, actors)).json()
    assert (await send_payment(client, order, amount=1)).status_code == 422
    assert (await send_payment(client, order, type="payment.failed")).json()["ignored"]
    assert await payment_status(client, actors, order) == "PENDING"


async def test_payment_after_cancellation_is_refunded(client, actors):
    order = (await place(client, actors)).json()
    await move(client, order, actors["customers"][0], "CANCELLED")
    assert (await send_payment(client, order)).status_code == 200
    assert await payment_status(client, actors, order) == "REFUND_DUE"


async def test_mock_provider_pays_through_the_webhook(client, actors):
    order = (await place(client, actors)).json()
    r = await client.post(f"/api/orders/{order['id']}/pay", headers=auth(actors["customers"][0]))
    assert r.status_code == 202

    async def paid():
        return await payment_status(client, actors, order) == "PAID"

    await until(paid)
