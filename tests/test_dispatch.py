"""The races that matter: two riders for one order, and too many orders for one rider."""
import asyncio

from app import db

from .conftest import accept, auth, make_actors, move, offers, ping, ready_order, until


async def load_of(rider) -> int:
    return await db.pool().fetchval("SELECT load FROM users WHERE id = $1", rider["id"])


async def test_nearest_rider_is_asked(client):
    actors = await make_actors(client, riders=3)
    far, near, out_of_range = actors["riders"]
    await ping(client, actors, far, 2000)
    await ping(client, actors, near, 300)
    await ping(client, actors, out_of_range, 9000)
    order = await ready_order(client, actors)
    offer = (await until(lambda: offers(client, near)))[0]
    assert offer["order_id"] == order["id"]
    assert not await offers(client, far) and not await offers(client, out_of_range)


async def test_timeout_moves_to_next_rider_and_a_late_accept_fails(client):
    actors = await make_actors(client, riders=2)
    first, second = actors["riders"]
    await ping(client, actors, first, 100)
    await ping(client, actors, second, 1000)
    order = await ready_order(client, actors)
    old = (await until(lambda: offers(client, first)))[0]

    async def second_is_asked():
        await ping(client, actors, second, 1000)
        return await offers(client, second)

    new = (await until(second_is_asked))[0]
    late = await accept(client, first, old)
    assert late.status_code == 409 and late.json()["error"]["code"] == "offer_expired"
    assert (await accept(client, second, new)).status_code == 200
    assert (await accept(client, second, new)).status_code == 200  # a retry is harmless
    r = await client.get(f"/api/orders/{order['id']}", headers=auth(second))
    assert r.json()["rider_id"] == second["id"]
    assert await load_of(first) == 0 and await load_of(second) == 1


async def test_a_silent_rider_goes_offline(client):
    actors = await make_actors(client)
    rider = actors["riders"][0]
    await ping(client, actors, rider)
    url = f"/api/riders/{rider['id']}"
    assert (await client.get(url, headers=auth(rider))).json()["online"] is True
    await asyncio.sleep(3.2)
    assert (await client.get(url, headers=auth(rider))).json()["online"] is False
    await ready_order(client, actors)
    await asyncio.sleep(0.5)
    assert await offers(client, rider) == []
    await ping(client, actors, rider)  # back online: the waiting order finds them
    assert await until(lambda: offers(client, rider), 2)


async def test_capacity_holds_when_many_orders_arrive_together(client):
    actors = await make_actors(client, riders=1, capacity=2)
    rider = actors["riders"][0]
    await ping(client, actors, rider)
    orders = await asyncio.gather(*(ready_order(client, actors) for _ in range(8)))

    async def two_offers():
        found = await offers(client, rider)
        return found if len(found) == 2 else None

    found = await until(two_offers)
    await asyncio.sleep(0.5)
    assert len(await offers(client, rider)) == 2
    for offer in found:
        assert (await accept(client, rider, offer)).status_code == 200
    await ping(client, actors, rider)
    await asyncio.sleep(0.5)
    assert await offers(client, rider) == []  # full

    # Delivering one frees one seat, and a waiting order takes it.
    mine = next(o for o in orders if o["id"] == found[0]["order_id"])
    assert (await move(client, mine, rider, "PICKED_UP")).status_code == 200
    assert (await move(client, mine, rider, "DELIVERED")).status_code == 200
    await ping(client, actors, rider)
    assert len(await until(lambda: offers(client, rider))) == 1


async def test_parallel_accepts_assign_once(client):
    actors = await make_actors(client, riders=5)
    for n, rider in enumerate(actors["riders"]):
        await ping(client, actors, rider, 100 * n)
    order = await ready_order(client, actors)
    offer = (await until(lambda: offers(client, actors["riders"][0])))[0]
    results = await asyncio.gather(
        *(accept(client, r, offer) for r in actors["riders"] for _ in range(4)))
    assert sorted(r.status_code for r in results) == [200] * 4 + [404] * 16
    accepted = await db.pool().fetchval(
        "SELECT count(*) FROM offers WHERE order_id = $1 AND status = 'ACCEPTED'", order["id"])
    assert accepted == 1 and await load_of(actors["riders"][0]) == 1


async def test_accept_racing_a_cancel_leaves_no_seat_taken(client):
    for _ in range(10):
        actors = await make_actors(client)
        rider = actors["riders"][0]
        await ping(client, actors, rider)
        order = await ready_order(client, actors)
        offer = (await until(lambda: offers(client, rider)))[0]
        accepted, cancelled = await asyncio.gather(
            accept(client, rider, offer), move(client, order, actors["restaurants"][0], "CANCELLED"))
        assert cancelled.status_code == 200 and accepted.status_code in (200, 409)
        assert await load_of(rider) == 0


async def test_second_order_on_the_same_route_goes_to_the_same_rider(client):
    actors = await make_actors(client, riders=2)
    carrying, closer = actors["riders"]
    await ping(client, actors, carrying, 500)
    await ready_order(client, actors)
    assert (await accept(client, carrying, (await until(lambda: offers(client, carrying)))[0])).is_success
    await ping(client, actors, closer, 50)
    await ping(client, actors, carrying, 500)
    await ready_order(client, actors)
    assert await until(lambda: offers(client, carrying))
    assert not await offers(client, closer)


async def test_riders_cannot_act_for_each_other(client):
    actors = await make_actors(client, riders=2)
    a, b = actors["riders"]
    url = f"/api/riders/{a['id']}"
    assert (await client.get(f"{url}/offers", headers=auth(b))).status_code == 403
    r = await client.post(f"{url}/location", json={"lat": 1, "lng": 1}, headers=auth(b))
    assert r.status_code == 403
