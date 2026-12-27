"""Test hook from the brief: creates ready-to-use actors. Off unless EVAL_HOOKS_ENABLED=true."""
import random
from uuid import uuid4

from fastapi import APIRouter
from pydantic import BaseModel, Field

from . import cache, db
from .geo import Location
from .security import make_token

router = APIRouter(prefix="/api/eval", tags=["eval"])


class ActorsRequest(BaseModel):
    riders: int = Field(0, ge=0, le=500)
    restaurants: int = Field(0, ge=0, le=500)
    customers: int = Field(0, ge=0, le=500)
    near: Location = Location(lat=12.9716, lng=77.5946)
    rider_capacity: int = Field(2, ge=1, le=20)


@router.post("/actors", dependencies=[cache.overall("eval", 60)])
async def create_actors(body: ActorsRequest):
    """Restaurants stand exactly at `near`; customers live 1 to 2 km away.

    Riders have no position until their first ping: a rider who never pings is offline.
    """
    result: dict[str, list[dict]] = {"riders": [], "restaurants": [], "customers": []}
    rows = []
    for key, role, count in (
        ("riders", "rider", body.riders),
        ("restaurants", "restaurant", body.restaurants),
        ("customers", "customer", body.customers),
    ):
        for n in range(count):
            user_id = uuid4()
            lat, lng = body.near.lat, body.near.lng
            if role == "customer":
                # Step towards the equator, so the result is always a valid latitude.
                lat += random.uniform(0.009, 0.018) * (-1 if lat > 0 else 1)
            if role == "rider":
                lat = lng = None
            rows.append((user_id, role, f"Eval {role} {n + 1}", lat, lng, body.rider_capacity))
            actor = {"id": user_id, "token": make_token(user_id, role)}
            if role == "rider":
                actor["capacity"] = body.rider_capacity
            result[key].append(actor)
    await db.pool().executemany(
        "INSERT INTO users (id, role, name, lat, lng, capacity) VALUES ($1, $2, $3, $4, $5, $6)",
        rows,
    )
    return result
