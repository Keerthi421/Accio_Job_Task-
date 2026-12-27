"""Load simulator: moving riders and a burst of orders, checked from the outside.

    python scripts/simulate.py --url http://127.0.0.1:8000 --riders 100 --orders 200

It uses only the public API, so it also works against the live deployment (which must have
EVAL_HOOKS_ENABLED=true). It exits with an error if any safety rule is broken.
"""
import argparse
import asyncio
import hashlib
import hmac
import json
import os
import random
import sys
import time
from collections import Counter
from uuid import uuid4

import httpx

SECRET = os.environ.get("PAYMENT_WEBHOOK_SECRET", "whsec_aiopen_r2_test")


def auth(actor):
    return {"Authorization": f"Bearer {actor['token']}"}


class Simulation:
    def __init__(self, http: httpx.AsyncClient, args):
        self.http, self.args = http, args
        self.ready_at: dict[str, float] = {}
        self.accepted_by: dict[str, set[str]] = {}
        self.assign_seconds: list[float] = []
        self.carrying: Counter = Counter()
        self.max_load = 0
        self.delivered = 0
        self.problems: list[str] = []
        self.errors: Counter = Counter()

    async def call(self, method, path, actor=None, **kwargs):
        headers = {**(auth(actor) if actor else {}), **kwargs.pop("headers", {})}
        for attempt in range(3):
            try:
                r = await self.http.request(method, path, headers=headers, **kwargs)
            except httpx.TransportError as e:
                self.errors[type(e).__name__] += 1
                await asyncio.sleep(0.5 * (attempt + 1))
                continue
            if r.status_code >= 500 or r.status_code == 429:
                self.errors[f"HTTP {r.status_code}"] += 1
            return r
        raise RuntimeError(f"{method} {path} failed three times")

    async def order(self, actors, delay: float):
        await asyncio.sleep(delay)
        customer = random.choice(actors["customers"])
        restaurant = random.choice(actors["restaurants"])
        body = {"restaurant_id": restaurant["id"], "items": [{"name": "Dosa", "price": 120}]}
        r = await self.call("POST", "/api/orders", customer, json=body,
                            headers={"Idempotency-Key": uuid4().hex})
        r.raise_for_status()
        order = r.json()
        raw = json.dumps({"id": uuid4().hex, "type": "payment.succeeded",
                          "data": {"order_id": order["id"], "amount": order["total"]}}).encode()
        now = int(time.time())
        signature = hmac.new(SECRET.encode(), f"{now}.".encode() + raw, hashlib.sha256).hexdigest()
        r = await self.call("POST", "/api/payments/webhook", content=raw,
                            headers={"X-Signature": f"t={now},v1={signature}"})
        r.raise_for_status()
        path = f"/api/orders/{order['id']}/status"
        (await self.call("POST", path, restaurant, json={"status": "ACCEPTED"})).raise_for_status()
        self.ready_at[order["id"]] = time.monotonic()
        (await self.call("POST", path, restaurant, json={"status": "READY"})).raise_for_status()

    async def pings(self, rider, near):
        lat = near["lat"] + random.uniform(-0.02, 0.02)
        lng = near["lng"] + random.uniform(-0.02, 0.02)
        await asyncio.sleep(random.uniform(0, 2))
        while True:
            lat += random.uniform(-0.0004, 0.0004)
            lng += random.uniform(-0.0004, 0.0004)
            await self.call("POST", f"/api/riders/{rider['id']}/location", rider,
                            json={"lat": lat, "lng": lng})
            await asyncio.sleep(5)

    async def works(self, rider):
        trips = set()
        while True:
            r = await self.call("GET", f"/api/riders/{rider['id']}/offers", rider)
            for offer in r.json().get("offers", []):
                # Send the accept twice at once: a flaky phone must not cause trouble.
                path = f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept"
                replies = await asyncio.gather(
                    self.call("POST", path, rider), self.call("POST", path, rider))
                if any(x.status_code == 200 for x in replies):
                    order_id = offer["order_id"]
                    riders = self.accepted_by.setdefault(order_id, set())
                    riders.add(rider["id"])
                    if len(riders) > 1:
                        self.problems.append(f"order {order_id} has {len(riders)} riders")
                    self.assign_seconds.append(time.monotonic() - self.ready_at[order_id])
                    self.carrying[rider["id"]] += 1
                    self.max_load = max(self.max_load, self.carrying[rider["id"]])
                    if self.carrying[rider["id"]] > rider["capacity"]:
                        self.problems.append(f"rider {rider['id']} is over capacity")
                    task = asyncio.create_task(self.deliver(rider, order_id))
                    trips.add(task)
                    task.add_done_callback(trips.discard)
            await asyncio.sleep(1)

    async def deliver(self, rider, order_id):
        await asyncio.sleep(random.uniform(2, 6))
        path = f"/api/orders/{order_id}/status"
        (await self.call("POST", path, rider, json={"status": "PICKED_UP"})).raise_for_status()
        await asyncio.sleep(random.uniform(3, 10))
        # Counted before the call: the server may hand out the freed seat before we hear back.
        self.carrying[rider["id"]] -= 1
        (await self.call("POST", path, rider, json={"status": "DELIVERED"})).raise_for_status()
        self.delivered += 1

    async def run(self) -> bool:
        a = self.args
        near = {"lat": random.uniform(-60, 60), "lng": random.uniform(-170, 170)}
        r = await self.call("POST", "/api/eval/actors", json={
            "riders": a.riders, "restaurants": 10, "customers": 50, "near": near,
            "rider_capacity": 2})
        r.raise_for_status()
        actors = r.json()
        background = [asyncio.create_task(work) for rider in actors["riders"]
                      for work in (self.pings(rider, near), self.works(rider))]
        started = time.monotonic()
        orders = [self.order(actors, random.uniform(0, a.seconds)) for _ in range(a.orders)]
        results = await asyncio.gather(*orders, return_exceptions=True)
        for failure in (x for x in results if isinstance(x, BaseException)):
            self.problems.append(f"an order failed: {failure!r}")
        while self.delivered < a.orders and time.monotonic() - started < a.seconds + a.grace:
            await asyncio.sleep(0.5)
        for task in background:
            if task.done() and task.exception():
                self.problems.append(f"a rider stopped: {task.exception()!r}")
            task.cancel()
        await asyncio.gather(*background, return_exceptions=True)
        if self.delivered < a.orders:
            self.problems.append(f"only {self.delivered} of {a.orders} orders were delivered")

        waits = sorted(self.assign_seconds) or [0.0]
        print(f"orders {a.orders}, riders {a.riders}, took {time.monotonic() - started:.0f}s")
        print(f"assigned {len(self.accepted_by)}, delivered {self.delivered}, "
              f"most orders on one rider {self.max_load}")
        print(f"READY to accepted: median {waits[len(waits) // 2]:.2f}s, "
              f"95% under {waits[int(len(waits) * 0.95) - 1]:.2f}s, worst {waits[-1]:.2f}s")
        print(f"errors: {dict(self.errors) or 'none'}")
        for problem in self.problems[:10]:
            print("PROBLEM:", problem)
        print("FAILED" if self.problems else "PASSED: no double assignment, no overloaded rider")
        return not self.problems


async def main():
    p = argparse.ArgumentParser()
    p.add_argument("--url", default="http://127.0.0.1:8000")
    p.add_argument("--riders", type=int, default=100)
    p.add_argument("--orders", type=int, default=200)
    p.add_argument("--seconds", type=float, default=60, help="spread the orders over this long")
    p.add_argument("--grace", type=float, default=60, help="extra time to finish deliveries")
    args = p.parse_args()
    limits = httpx.Limits(max_connections=100, max_keepalive_connections=100)
    async with httpx.AsyncClient(base_url=args.url, timeout=30, limits=limits) as http:
        return await Simulation(http, args).run()


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
