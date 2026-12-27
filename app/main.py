"""Builds the app: connects Postgres and Redis, starts the workers, plugs in the modules."""
import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI

from . import (
    auth, cache, db, delays, dispatch, errors, eval_hooks, orders, payments, riders, support,
    tracking,
)
from .config import get_settings


@asynccontextmanager
async def lifespan(_: FastAPI):
    settings = get_settings()
    await db.connect(settings.database_url)
    tasks: list[asyncio.Task] = []
    try:
        await cache.connect(settings.redis_url)
        if settings.demo_password:
            await auth.seed_demo_users(settings.demo_password)
        tasks = [asyncio.create_task(cache.hub.run()), asyncio.create_task(dispatch.run())]
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await cache.disconnect()
        await db.disconnect()


def create_app() -> FastAPI:
    app = FastAPI(
        title="Tomato Live", version="1.0.0", lifespan=lifespan,
        description="Order dispatch and live tracking. Log in, then press Authorize.",
    )
    errors.install(app)
    for module in (auth, orders, tracking, payments, riders, support, delays):
        app.include_router(module.router)
    if get_settings().eval_hooks_enabled:
        app.include_router(eval_hooks.router)

    @app.get("/", include_in_schema=False)
    async def index():
        return {"name": "Tomato Live", "docs": "/docs", "health": "/health"}

    @app.get("/health", tags=["health"])
    async def health():
        """Is the process up? Does not touch the database, so uptime checks cost nothing."""
        return {"status": "ok"}

    @app.get("/ready", tags=["health"])
    async def ready():
        """Can we reach Postgres and Redis?"""
        await db.pool().fetchval("SELECT 1")
        await cache.client().ping()
        return {"status": "ok"}

    return app


app = create_app()
