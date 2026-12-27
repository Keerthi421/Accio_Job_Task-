import asyncio
import json
from types import SimpleNamespace as NS

import anthropic

from app.config import get_settings
from app.delays import classify
from app.geo import eta_seconds
from app.support import contradicts

from .conftest import (
    accept, auth, make_actors, move, offers, ping, place, ready_order, send_payment, until,
)


async def test_customer_sees_the_rider_move_until_delivery(client):
    actors = await make_actors(client)
    rider, customer = actors["riders"][0], actors["customers"][0]
    await ping(client, actors, rider, 1000)
    order = await ready_order(client, actors)
    events: list[dict] = []

    async def follow():
        async with client.stream(
            "GET", f"/api/orders/{order['id']}/track", headers=auth(customer)
        ) as r:
            assert r.headers["content-type"].startswith("text/event-stream")
            async for line in r.aiter_lines():
                if line.startswith("data: "):
                    events.append(json.loads(line[6:]))

    async def seen(n):
        async def check():
            return len(events) >= n
        await until(check)

    task = asyncio.create_task(follow())
    await seen(1)
    assert events[0]["status"] == "READY" and events[0]["rider"] is None
    await accept(client, rider, (await until(lambda: offers(client, rider)))[0])
    await seen(2)
    assert events[1]["rider"]["id"] == rider["id"]
    await ping(client, actors, rider, 500)
    await seen(3)
    assert events[2]["type"] == "location"
    assert events[2]["eta_seconds"] < events[1]["eta_seconds"]  # the rider got closer
    await move(client, order, rider, "PICKED_UP")
    await move(client, order, rider, "DELIVERED")
    await asyncio.wait_for(task, 5)  # the server closes the stream by itself
    assert events[-1]["status"] == "DELIVERED" and events[-1]["eta_seconds"] == 0


def test_eta_falls_through_the_stages():
    shop, home = (12.97, 77.59), (12.98, 77.60)
    placed = eta_seconds("PLACED", shop, home, None, 0)
    ready = eta_seconds("READY", shop, home, None, 0)
    carried = eta_seconds("PICKED_UP", shop, home, shop, 0)
    assert placed > ready > carried > 0
    assert eta_seconds("PICKED_UP", shop, home, home, 0) == 0
    assert eta_seconds("PICKED_UP", shop, home, None, 0) is None
    assert eta_seconds("CANCELLED", shop, home, None, 0) is None


def test_delay_reasons():
    base = dict(status="READY", paid=True, has_rider=False, rider_online=False,
                offer_open=False, offers_expired=0, seconds_in_status=10)
    cases = [
        ({"status": "PLACED", "paid": False}, "AWAITING_PAYMENT", False),
        ({"status": "PLACED", "seconds_in_status": 999}, "RESTAURANT_NOT_ACCEPTED", True),
        ({"status": "ACCEPTED", "seconds_in_status": 9999}, "KITCHEN_PREPARING", True),
        ({}, "NO_RIDER_AVAILABLE", False),
        ({"offer_open": True}, "OFFERED_TO_RIDER", False),
        ({"offers_expired": 2}, "RIDERS_NOT_RESPONDING", False),
        ({"has_rider": True, "rider_online": True}, "RIDER_GOING_TO_RESTAURANT", False),
        ({"has_rider": True}, "RIDER_OFFLINE", True),
        ({"status": "PICKED_UP", "has_rider": True, "rider_online": True}, "ON_THE_WAY", False),
        ({"status": "DELIVERED", "seconds_in_status": 9999}, "FINISHED", False),
    ]
    for changes, reason, late in cases:
        result = classify(**{**base, **changes})
        assert (result["reason"], result["late"]) == (reason, late)


async def ask(client, actor, **body):
    return await client.post("/api/support/ask", json=body, headers=auth(actor))


async def test_support_without_a_model(client, actors):
    customer = actors["customers"][0]
    assert (await ask(client, customer, question="Where is my order?")).status_code == 404
    order = (await place(client, actors)).json()
    r = (await ask(client, customer, question="Where is my order?")).json()
    assert r["order_id"] == order["id"] and r["status"] == "PLACED" and r["source"] == "template"
    r = (await ask(client, customer, question="Why is it late?", order_id=order["id"])).json()
    assert "not running late" in r["answer"] and r["delay"]["reason"] == "AWAITING_PAYMENT"
    other = await ask(client, actors["customers"][1], question="?", order_id=order["id"])
    assert other.status_code == 403


class FakeClaude:
    """Plays back scripted replies in place of the Anthropic client."""
    replies: list = []
    requests: list = []

    def __init__(self, **_):
        self.beta = NS(messages=NS(create=self.create))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def create(self, **request):
        self.requests.append({**request, "messages": list(request["messages"])})
        return self.replies[len(self.requests) - 1]


def says(text):
    return NS(stop_reason="end_turn", content=[NS(type="text", text=text)])


def calls(name):
    return NS(stop_reason="tool_use", content=[NS(type="tool_use", id="t1", name=name)])


async def test_support_with_a_model(client, actors, monkeypatch):
    monkeypatch.setattr(get_settings(), "anthropic_api_key", "fake")
    monkeypatch.setattr(anthropic, "AsyncAnthropic", FakeClaude)
    order = (await place(client, actors)).json()
    await send_payment(client, order)

    async def answer(*replies):
        FakeClaude.replies, FakeClaude.requests = list(replies), []
        r = await ask(client, actors["customers"][0], question="Where is it?")
        return r.json()

    good = await answer(calls("get_order_status"), says("It has been placed."))
    assert good["source"] == "claude" and good["tools_used"] == ["get_order_status"]
    result = FakeClaude.requests[1]["messages"][-1]["content"][0]
    assert json.loads(result["content"])["status"] == "PLACED"  # real data reached the model

    no_tool = await answer(says("It is probably nearby!"))
    assert no_tool["source"] == "template" and "nearby" not in no_tool["answer"]
    wrong = await answer(calls("get_order_status"), says("It has been delivered."))
    assert wrong["source"] == "template" and wrong["status"] == "PLACED"


def test_contradictions():
    assert contradicts("Your order was delivered at 5.", "READY")
    assert not contradicts("It has not been delivered yet.", "READY")
    assert not contradicts("Your rider has picked up the food; it was delivered.", "DELIVERED")


async def test_ops_delays_is_for_admins(client, actors):
    await place(client, actors)
    assert (await client.get("/api/ops/delays", headers=auth(actors["customers"][0]))).status_code == 403
    login = await client.post("/api/auth/login", json={
        "email": "admin@tomato.test", "password": "test-only-password"})
    r = await client.get("/api/ops/delays", headers=auth(login.json()))
    assert r.status_code == 200 and r.json()["counts"]
