"""Tests for the concurrency cap reported by GET /v1/key."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.servers.auth import verify_api_key_for_balance
from serving.servers.deps import AppServices
from serving.servers.routers import models


class _RuntimeSettings:
    def __init__(self, cap: int) -> None:
        self.cap = cap

    async def get_int(self, key: str) -> int:
        return self.cap


def _app(user_ctx: dict, *, limiter: object | None, cap: int = 3) -> FastAPI:
    app = FastAPI()
    app.state.services = AppServices(
        router=FixedRouter(),
        user_concurrency_limiter=limiter,
        runtime_settings=_RuntimeSettings(cap),
    )
    app.dependency_overrides[verify_api_key_for_balance] = lambda: user_ctx
    app.include_router(models.router)
    return app


async def _get(app: FastAPI, headers: dict[str, str] | None = None) -> dict:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/v1/key", headers=headers)
    assert response.status_code == 200
    return response.json()


def _project(cap: int) -> dict:
    return {"project_id": "proj-1", "project_max_concurrent_requests": cap}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("account", "cap", "max_in_flight"),
    [
        pytest.param({"role": "free"}, 3, 3, id="the-role-cap"),
        pytest.param(
            {"role": "free", "max_concurrent_requests": 8}, 3, 8, id="an-account-override"
        ),
        pytest.param({"role": "admin"}, 0, None, id="unlimited-is-reported-as-null"),
        pytest.param({"role": "free", **_project(2)}, 3, 2, id="the-tighter-project-shared-cap"),
        pytest.param(
            {"role": "free", **_project(5)}, 3, 3, id="the-user-cap-when-the-project-cap-is-higher"
        ),
        pytest.param(
            {"role": "admin", **_project(2)}, 0, 2, id="a-project-cap-bounds-an-unlimited-user"
        ),
        pytest.param(
            {"role": "free", **_project(0)}, 3, 3, id="an-unlimited-project-cap-is-ignored"
        ),
    ],
)
async def test_reports_the_effective_cap(account, cap, max_in_flight):
    app = _app({"user_id": "u1", "authenticated": True, **account}, limiter=object(), cap=cap)

    body = await _get(app)

    assert body["concurrency"] == {"max_in_flight": max_in_flight}


@pytest.mark.asyncio
async def test_no_limiter_means_inference_is_unguarded():
    app = _app({"user_id": "u1", "role": "free", "authenticated": True}, limiter=None)

    body = await _get(app)

    assert body["concurrency"] == {"max_in_flight": None}


@pytest.mark.asyncio
async def test_on_behalf_of_reports_the_target_cap(monkeypatch):
    target = {"user_id": "u2", "role": "pro", "max_concurrent_requests": 5}
    resolve = AsyncMock(return_value=target)
    monkeypatch.setattr(models, "_resolve_effective_identity", resolve)
    app = _app(
        {"user_id": "service", "role": "free", "authenticated": True, "auth_key_hash": "h"},
        limiter=object(),
    )

    body = await _get(app, headers={"X-On-Behalf-Of": "u2"})

    assert body["concurrency"] == {"max_in_flight": 5}
    resolve.assert_awaited_once()


@pytest.mark.asyncio
async def test_on_behalf_of_drops_the_callers_project_cap(monkeypatch):
    target = {"user_id": "u2", "role": "pro", "max_concurrent_requests": 5}
    resolve = AsyncMock(return_value=target)
    monkeypatch.setattr(models, "_resolve_effective_identity", resolve)
    app = _app(
        {
            "user_id": "service",
            "role": "free",
            "authenticated": True,
            "auth_key_hash": "h",
            "project_id": "proj-1",
            "project_max_concurrent_requests": 1,
        },
        limiter=object(),
    )

    body = await _get(app, headers={"X-On-Behalf-Of": "u2"})

    assert body["concurrency"] == {"max_in_flight": 5}
