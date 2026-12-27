"""Password hashing, JWTs, and the role checks used by the routes."""
import hashlib
import hmac
import os
import time
from dataclasses import dataclass
from uuid import UUID

import jwt
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .config import get_settings
from .errors import ApiError

SCRYPT = {"n": 2**14, "r": 8, "p": 1}


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    return f"{salt.hex()}${hashlib.scrypt(password.encode(), salt=salt, **SCRYPT).hex()}"


def verify_password(password: str, stored: str) -> bool:
    salt, digest = stored.split("$")
    actual = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), **SCRYPT)
    return hmac.compare_digest(actual, bytes.fromhex(digest))


@dataclass(frozen=True)
class User:
    id: UUID
    role: str


def make_token(user_id: UUID, role: str) -> str:
    s = get_settings()
    now = int(time.time())
    claims = {"sub": str(user_id), "role": role, "iat": now, "exp": now + s.jwt_ttl_hours * 3600}
    return jwt.encode(claims, s.jwt_secret, algorithm="HS256")


_bearer = HTTPBearer(auto_error=False)


async def current_user(creds: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> User:
    if creds is None:
        raise ApiError(401, "unauthenticated", "Send a token as 'Authorization: Bearer <token>'.")
    try:
        # Naming the algorithm stops a token from choosing its own (e.g. "none").
        claims = jwt.decode(
            creds.credentials, get_settings().jwt_secret, algorithms=["HS256"],
            options={"require": ["exp", "sub"]},
        )
        return User(UUID(claims["sub"]), claims["role"])
    except (jwt.InvalidTokenError, KeyError, ValueError):
        raise ApiError(401, "unauthenticated", "The token is invalid or has expired.") from None


def require(*roles: str):
    async def check(user: User = Depends(current_user)) -> User:
        if user.role not in roles:
            raise ApiError(403, "forbidden", f"This needs one of these roles: {', '.join(roles)}.")
        return user

    return check
