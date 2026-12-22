"""Shared fixtures for the provider statistics and token usage routes."""

from unittest.mock import MagicMock

import pytest_asyncio
from fastapi import FastAPI

from serving.servers.deps import AppServices, get_db_pool, verify_admin_access
from serving.servers.routers import admin
from tests.fixtures import postgres


def app(pool=None, *, authenticated: bool = True) -> FastAPI:
    """Serve the admin routes with the supplied pool and an optional admin identity."""
    application = FastAPI()
    application.state.services = AppServices(router=MagicMock())
    application.include_router(admin.router)
    application.dependency_overrides[get_db_pool] = lambda: pool
    if authenticated:
        application.dependency_overrides[verify_admin_access] = lambda: "admin@test"
    return application


@pytest_asyncio.fixture
async def pool():
    """Give each test a clean hourly statistics table on its worker's database."""
    pool = await postgres.create_pool(min_size=1, max_size=3)
    try:
        await pool.execute("TRUNCATE TABLE provider_hourly_stats")
        yield pool
    finally:
        try:
            await pool.execute("TRUNCATE TABLE provider_hourly_stats")
        finally:
            await pool.close()
