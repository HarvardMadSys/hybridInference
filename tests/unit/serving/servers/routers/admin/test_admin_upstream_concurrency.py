"""Unit tests for ``GET /admin/upstream-concurrency``.

The endpoint is a window onto live in-process state, so the tests drive the real
limiter rather than a stub: a bucket only exists once traffic has created one,
and the numbers the view reports have to be the ones the AIMD controller is
actually enforcing.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from serving.adapters.upstream_limiter import (
    UpstreamConcurrencyLimiter,
    key_fingerprint,
    reset_upstream_limiter,
)
from serving.servers.deps import AppServices, verify_admin_access
from serving.servers.routers.admin.upstream_concurrency import router

PROVIDER = "zai"
KEY_A = "sk-aaa-secret-value"
KEY_B = "sk-bbb-secret-value"
REMOTE = "https://api.z.ai/v4"
LOCAL = "http://localhost:12003/v1"


@pytest.fixture
def limiter():
    """Install a limiter with small, explicit tunables as the process singleton."""
    instance = UpstreamConcurrencyLimiter(
        initial_limit=2,
        max_limit=4,
        probe_success_interval=3,
        acquire_timeout=0.05,
    )
    reset_upstream_limiter(instance)
    yield instance
    reset_upstream_limiter()


@pytest.fixture
def app():
    application = FastAPI()
    # ``verify_admin_access`` resolves the operational store off app state, so
    # the container has to exist even for the unauthenticated case.
    application.state.services = AppServices(router=MagicMock())
    application.include_router(router)
    return application


async def _get(app, *, as_admin: bool = True):
    if as_admin:
        app.dependency_overrides[verify_admin_access] = lambda: "admin-id"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.get("/admin/upstream-concurrency")


# ----------------------------------------------------------------------- auth


@pytest.mark.asyncio
async def test_requires_admin(app, limiter) -> None:
    response = await _get(app, as_admin=False)
    assert response.status_code == 401


# ----------------------------------------------------------------------- shape


# ------------------------------------------------------------------ liveness


@pytest.mark.asyncio
async def test_local_endpoints_never_appear(app, limiter) -> None:
    """Local inference servers are exempt from the limiter, so they have no bucket."""
    await limiter.acquire(PROVIDER, KEY_A, base_url=LOCAL)

    assert (await _get(app)).json()["buckets"] == []


# ------------------------------------------------------------------- secrecy


@pytest.mark.asyncio
async def test_the_raw_key_never_leaves_the_process(app, limiter) -> None:
    await limiter.acquire(PROVIDER, KEY_A, base_url=REMOTE)
    await limiter.acquire(PROVIDER, KEY_B, base_url=REMOTE)

    response = await _get(app)

    body = response.text
    for key in (KEY_A, KEY_B):
        assert key not in body
        # Not even a prefix an attacker could pivot from.
        assert key[:8] not in body
    assert key_fingerprint(KEY_A) in body
