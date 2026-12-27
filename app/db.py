"""Postgres connection pool. Queries are plain SQL so the locking is visible."""
import json
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import asyncpg

SCHEMA = Path(__file__).with_name("schema.sql")
_pool: asyncpg.Pool | None = None


async def _init_connection(conn: asyncpg.Connection) -> None:
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


def clean_url(url: str) -> str:
    """Neon adds channel_binding to its URLs; some asyncpg versions reject that option."""
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k != "channel_binding"]
    return urlunsplit(parts._replace(query=urlencode(query)))


async def connect(database_url: str) -> None:
    global _pool
    _pool = await asyncpg.create_pool(
        clean_url(database_url),
        min_size=1,
        max_size=15,
        init=_init_connection,
        # Hosted Postgres often sits behind PgBouncer, which breaks cached statements.
        statement_cache_size=0,
    )
    async with _pool.acquire() as conn, conn.transaction():
        # Only one instance applies the schema at a time.
        await conn.execute("SELECT pg_advisory_xact_lock(727001)")
        await conn.execute(SCHEMA.read_text(encoding="utf-8"))


async def disconnect() -> None:
    global _pool
    if _pool:
        await _pool.close()
        _pool = None


def pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError("database is not connected")
    return _pool
