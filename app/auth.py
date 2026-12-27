"""Sign-up and login."""
import asyncio
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter
from pydantic import BaseModel, Field, StringConstraints, model_validator

from . import cache, db
from .errors import ApiError
from .geo import Location
from .security import hash_password, make_token, verify_password

router = APIRouter(prefix="/api/auth", tags=["auth"])

Email = Annotated[
    str,
    StringConstraints(strip_whitespace=True, to_lower=True, max_length=254,
                      pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$"),
]


class Register(BaseModel):
    email: Email
    password: str = Field(min_length=8, max_length=128)
    name: str = Field(min_length=1, max_length=100)
    # "admin" is missing on purpose: nobody can sign themselves up as one.
    role: Literal["customer", "restaurant", "rider"]
    location: Location | None = None

    @model_validator(mode="after")
    def restaurant_needs_a_location(self):
        if self.role == "restaurant" and self.location is None:
            raise ValueError("a restaurant needs a location, so riders can be sent there")
        return self


class Login(BaseModel):
    email: Email
    password: str = Field(max_length=128)


async def create_user(email, password, name, role, location: Location | None = None):
    # Hashing is slow by design, so it runs in a thread and does not block other requests.
    password_hash = await asyncio.to_thread(hash_password, password)
    return await db.pool().fetchval(
        """INSERT INTO users (id, role, name, email, password_hash, lat, lng)
           VALUES ($1, $2, $3, $4, $5, $6, $7)
           ON CONFLICT (email) DO NOTHING RETURNING id""",
        uuid4(), role, name, email, password_hash,
        location.lat if location else None, location.lng if location else None,
    )


@router.post("/register", status_code=201, dependencies=[cache.overall("register", 120)])
async def register(body: Register):
    user_id = await create_user(body.email, body.password, body.name, body.role, body.location)
    if user_id is None:
        raise ApiError(409, "email_taken", "An account with this email already exists.")
    return {"id": user_id, "role": body.role, "token": make_token(user_id, body.role)}


@router.post("/login")
async def login(body: Login):
    # Counted per account, so guessing one person's password is slow.
    await cache.hit(f"login:{body.email}", 20)
    row = await db.pool().fetchrow(
        "SELECT id, role, password_hash FROM users WHERE email = $1", body.email
    )
    ok = row is not None and await asyncio.to_thread(
        verify_password, body.password, row["password_hash"]
    )
    if not ok:
        raise ApiError(401, "bad_credentials", "The email or password is wrong.")
    return {"id": row["id"], "role": row["role"], "token": make_token(row["id"], row["role"])}


async def seed_demo_users(password: str) -> None:
    """One login per role, so reviewers can try the API. Existing users are left alone."""
    centre = Location(lat=12.9716, lng=77.5946)
    for role in ("customer", "restaurant", "rider", "admin"):
        await create_user(f"{role}@tomato.test", password, f"Demo {role}", role, centre)
