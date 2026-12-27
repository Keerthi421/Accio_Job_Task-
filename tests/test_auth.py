from uuid import uuid4

import jwt

from app import cache
from app.config import get_settings
from app.db import clean_url

from .conftest import auth, place


def signup(**changes):
    return {"email": f"{uuid4().hex}@x.com", "password": "long-enough", "name": "A",
            "role": "customer", **changes}


async def test_register_login_and_duplicate_email(client):
    body = signup()
    assert (await client.post("/api/auth/register", json=body)).status_code == 201
    assert (await client.post("/api/auth/register", json=body)).status_code == 409
    login = {"email": body["email"].upper(), "password": body["password"]}
    assert (await client.post("/api/auth/login", json=login)).json()["role"] == "customer"
    wrong = await client.post("/api/auth/login", json={**login, "password": "nope"})
    assert wrong.status_code == 401
    assert wrong.json()["error"]["code"] == "bad_credentials"


async def test_register_rules(client):
    for changes in ({"role": "admin"}, {"role": "restaurant"}, {"password": "short"}, {"email": "x"}):
        assert (await client.post("/api/auth/register", json=signup(**changes))).status_code == 422


async def test_demo_admin_can_log_in(client):
    r = await client.post("/api/auth/login",
                          json={"email": "admin@tomato.test", "password": "test-only-password"})
    assert r.json()["role"] == "admin"


async def test_bad_tokens_are_rejected(client, actors):
    order = (await place(client, actors)).json()
    url = f"/api/orders/{order['id']}"
    claims = {"sub": str(uuid4()), "role": "admin", "exp": 9999999999}
    assert (await client.get(url)).status_code == 401
    for token in (jwt.encode(claims, "x" * 40), jwt.encode(claims, None, "none"), "junk"):
        assert (await client.get(url, headers=auth({"token": token}))).status_code == 401


async def test_every_error_has_the_same_shape(client, actors):
    me = auth(actors["customers"][0])
    responses = [
        await client.get("/nope"),
        await client.get("/api/auth/login"),
        await client.post("/api/auth/login", content=b"{bad"),
        await client.get("/api/orders/not-a-uuid", headers=me),
        await client.get(f"/api/orders/{uuid4()}", headers=me),
        await client.post("/api/auth/register", json=signup(name="a\x00b")),
    ]
    assert [r.status_code for r in responses] == [404, 405, 422, 422, 404, 422]
    for r in responses:
        assert set(r.json()["error"]) == {"code", "message", "details"}


async def test_docs_and_health(client):
    for path in ("/docs", "/openapi.json", "/health", "/ready"):
        assert (await client.get(path)).status_code == 200


async def test_rate_limit(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "rate_limits_enabled", True)
    monkeypatch.setattr(cache.time, "time", lambda: 1_000_000_000.0)  # stay in one window
    await cache.client().delete("rate:login:busy@x.com:16666666")
    body = {"email": "busy@x.com", "password": "wrong"}
    codes = [(await client.post("/api/auth/login", json=body)).status_code for _ in range(21)]
    assert codes == [401] * 20 + [429]


def test_neon_url_is_cleaned():
    url = "postgresql://u:p%40ss@host/db?sslmode=require&channel_binding=require"
    assert clean_url(url) == "postgresql://u:p%40ss@host/db?sslmode=require"
