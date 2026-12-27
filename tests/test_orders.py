import asyncio

import pytest

from app.errors import ApiError
from app.state_machine import TRANSITIONS, check_transition

from .conftest import auth, move, place, send_payment


async def test_create_and_read(client, actors):
    r = await place(client, actors)
    assert r.status_code == 201
    order = r.json()
    assert order["status"] == "PLACED" and order["total"] == 161.0
    got = await client.get(f"/api/orders/{order['id']}", headers=auth(actors["customers"][0]))
    assert got.json() == order


async def test_same_key_returns_same_order_even_in_parallel(client, actors):
    results = await asyncio.gather(*(place(client, actors, key="k") for _ in range(20)))
    assert len({r.json()["id"] for r in results}) == 1
    assert sorted(r.status_code for r in results) == [200] * 19 + [201]


async def test_same_key_with_a_different_order_is_refused(client, actors):
    await place(client, actors, key="k")
    r = await place(client, actors, key="k", items=[{"name": "Tea"}])
    assert r.json()["error"]["code"] == "idempotency_conflict"


async def test_invalid_orders(client, actors):
    for changes in ({"items": []}, {"items": [{"quantity": 0}]}, {"items": [{"price": -1}]},
                    {"restaurant_id": "x"}, {"drop": {"lat": 91, "lng": 0}}):
        assert (await place(client, actors, **changes)).status_code == 422
    assert (await place(client, actors, restaurant_id=actors["riders"][0]["id"])).status_code == 404
    no_key = await client.post(
        "/api/orders", headers=auth(actors["customers"][0]),
        json={"restaurant_id": actors["restaurants"][0]["id"], "items": [{"name": "Tea"}]})
    assert no_key.status_code == 422


async def test_only_people_on_the_order_can_touch_it(client, actors):
    order = (await place(client, actors)).json()
    for other in (actors["customers"][1], actors["restaurants"][1], actors["riders"][0]):
        for path in ("", "/track"):
            r = await client.get(f"/api/orders/{order['id']}{path}", headers=auth(other))
            assert r.status_code == 403
        assert (await move(client, order, other, "CANCELLED")).status_code == 403


async def test_payment_then_accept_then_ready(client, actors):
    order = (await place(client, actors)).json()
    customer, restaurant = actors["customers"][0], actors["restaurants"][0]
    unpaid = await move(client, order, restaurant, "ACCEPTED")
    assert unpaid.json()["error"]["code"] == "payment_required"
    assert (await send_payment(client, order)).status_code == 200
    assert (await move(client, order, customer, "ACCEPTED")).status_code == 403
    assert (await move(client, order, restaurant, "READY")).status_code == 409
    assert (await move(client, order, restaurant, "ACCEPTED")).json()["status"] == "ACCEPTED"
    assert (await move(client, order, restaurant, "READY")).json()["status"] == "READY"
    assert (await move(client, order, customer, "CANCELLED")).status_code == 403


async def test_parallel_accepts_apply_once(client, actors):
    order = (await place(client, actors)).json()
    await send_payment(client, order)
    results = await asyncio.gather(
        *(move(client, order, actors["restaurants"][0], "ACCEPTED") for _ in range(10)))
    assert sorted(r.status_code for r in results) == [200] + [409] * 9


async def test_cancelling_a_paid_order_marks_a_refund(client, actors):
    order = (await place(client, actors)).json()
    await send_payment(client, order)
    r = await move(client, order, actors["customers"][0], "CANCELLED")
    assert r.json()["payment_status"] == "REFUND_DUE"


def test_every_move_not_in_the_table_is_illegal():
    for current, allowed in TRANSITIONS.items():
        for new in TRANSITIONS:
            if new in allowed:
                check_transition(current, new, "admin", paid=True, has_rider=True)
            else:
                with pytest.raises(ApiError) as e:
                    check_transition(current, new, "admin", paid=True, has_rider=True)
                assert e.value.status == 409


def test_pickup_needs_a_rider():
    with pytest.raises(ApiError) as e:
        check_transition("READY", "PICKED_UP", "admin", paid=True, has_rider=False)
    assert e.value.code == "no_rider"
