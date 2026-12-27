"""Tests use a real server, Postgres and Redis: the locking is what needs testing.

The database and Redis named here are for tests only. Nothing in them is kept safe.
"""
import asyncio
import json
import os
import random
import time
from uuid import uuid4

PORT = int(os.environ.get("TEST_PORT", "8123"))
os.environ.update(
    DATABASE_URL=os.environ.get(
        "TEST_DATABASE_URL", "postgresql://tomato:tomato@127.0.0.1:5432/tomato_test"),
    REDIS_URL=os.environ.get("TEST_REDIS_URL", "redis://127.0.0.1:6379/9"),
    JWT_SECRET="test-only-secret-test-only-secret-1234",
    PAYMENT_WEBHOOK_SECRET="whsec_test_only",
    EVAL_HOOKS_ENABLED="true",
    DEMO_PASSWORD="test-only-password",
    RATE_LIMITS_ENABLED="false",
    ANTHROPIC_API_KEY="",
    # Short timers, so timeouts can be tested in seconds.
    OFFER_SECONDS="2",
    RIDER_OFFLINE_SECONDS="3",
    PORT=str(PORT),
)

import httpx
import pytest
import uvicorn

from app.main import app
from app.payments import sign


@pytest.fixture(scope="session")
async def client():
    server = uvicorn.Server(uvicorn.Config(app, port=PORT, log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        if task.done():
            task.result()
            pytest.exit("the test server did not start")
        await asyncio.sleep(0.05)
    limits = httpx.Limits(max_connections=200)
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{PORT}", timeout=30, limits=limits
    ) as c:
        yield c
    server.should_exit = True
    await task


def auth(actor: dict) -> dict:
    return {"Authorization": f"Bearer {actor['token']}"}


async def make_actors(client, riders=1, restaurants=1, customers=1, capacity=2) -> dict:
    # A random place per call, so riders from other tests are always out of range.
    near = {"lat": random.uniform(-60, 60), "lng": random.uniform(-170, 170)}
    r = await client.post("/api/eval/actors", json={
        "riders": riders, "restaurants": restaurants, "customers": customers,
        "near": near, "rider_capacity": capacity})
    assert r.status_code == 200, r.text
    return {**r.json(), "near": near}


@pytest.fixture
async def actors(client):
    return await make_actors(client, riders=1, restaurants=2, customers=2)


async def place(client, actors, key=None, **changes):
    body = {"restaurant_id": actors["restaurants"][0]["id"],
            "items": [{"name": "Dosa", "quantity": 2, "price": 80.5}], **changes}
    return await client.post(
        "/api/orders", json=body,
        headers={**auth(actors["customers"][0]), "Idempotency-Key": key or uuid4().hex},
    )


async def send_payment(client, order, *, event_id=None, amount=None, at=None,
                       secret="whsec_test_only", tamper=False, type="payment.succeeded"):
    raw = json.dumps({
        "id": event_id or uuid4().hex, "type": type,
        "data": {"order_id": order["id"], "amount": order["total"] if amount is None else amount},
    }).encode()
    at = int(time.time()) if at is None else at
    return await client.post(
        "/api/payments/webhook", content=raw + b" " if tamper else raw,
        headers={"X-Signature": f"t={at},v1={sign(secret, at, raw)}",
                 "Content-Type": "application/json"},
    )


async def move(client, order, actor, status):
    return await client.post(
        f"/api/orders/{order['id']}/status", json={"status": status}, headers=auth(actor))


async def ready_order(client, actors) -> dict:
    order = (await place(client, actors)).json()
    assert (await send_payment(client, order)).status_code == 200
    for status in ("ACCEPTED", "READY"):
        r = await move(client, order, actors["restaurants"][0], status)
        assert r.status_code == 200, r.text
    return r.json()


async def ping(client, actors, rider, metres_north=0):
    near = actors["near"]
    r = await client.post(
        f"/api/riders/{rider['id']}/location", headers=auth(rider),
        json={"lat": near["lat"] + metres_north / 111_000, "lng": near["lng"]})
    assert r.status_code == 200, r.text


async def offers(client, rider) -> list[dict]:
    r = await client.get(f"/api/riders/{rider['id']}/offers", headers=auth(rider))
    return r.json()["offers"]


async def accept(client, rider, offer):
    return await client.post(
        f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept", headers=auth(rider))


async def until(check, seconds=5.0):
    """Wait for background work: returns the first truthy result of check()."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if result := await check():
            return result
        await asyncio.sleep(0.05)
    raise AssertionError("it did not happen in time")
