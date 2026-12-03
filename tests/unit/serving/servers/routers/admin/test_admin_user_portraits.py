"""Admin API for the daily user portraits: who may call it, and its guards.

The scan's own logic is tested in ``tests/unit/serving/admin/test_user_portraits.py``
and against PostgreSQL in ``tests/integration/serving/admin/``.
"""

from __future__ import annotations

from datetime import date
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from serving.admin import user_portraits as up
from serving.servers.deps import AppServices, get_admin_audit_actor, verify_admin_access
from serving.servers.routers import admin as admin_router
from tests.fixtures.audit import ADMIN_ACTOR


@pytest.fixture
def admin_app(mock_db_logger):
    conn = mock_db_logger.pool.acquire.return_value.__aenter__.return_value
    conn.fetch = AsyncMock(return_value=[])
    conn.fetchval = AsyncMock(return_value=None)
    conn.execute = AsyncMock()
    app = FastAPI()
    services = AppServices(router=MagicMock(), db_logger=mock_db_logger, routing_manager=None)
    store = MagicMock()
    store.set_settings = AsyncMock()
    store.delete_setting = AsyncMock()
    store.log_admin_action = AsyncMock()
    services.operational_store = store
    app.state.services = services  # type: ignore[attr-defined]
    app.include_router(admin_router.router)
    app.dependency_overrides[verify_admin_access] = lambda: "admin-1"
    app.dependency_overrides[get_admin_audit_actor] = lambda: ADMIN_ACTOR
    return app, conn, store


async def _call(app, method, path, **kwargs):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.request(method, path, **kwargs)


@pytest.mark.asyncio
async def test_the_api_requires_an_administrator(mock_db_logger):
    app = FastAPI()
    app.state.services = AppServices(  # type: ignore[attr-defined]
        router=MagicMock(), db_logger=mock_db_logger, routing_manager=None
    )
    app.include_router(admin_router.router)
    for method, path in (
        ("GET", "/admin/user-portraits"),
        ("GET", "/admin/user-portraits/settings"),
        ("POST", "/admin/user-portraits/run"),
    ):
        assert (await _call(app, method, path, json={})).status_code == 401


@pytest.mark.asyncio
async def test_a_run_needs_the_analysis_key(admin_app):
    app, _conn, _store = admin_app
    resp = await _call(app, "POST", "/admin/user-portraits/run", json={})
    assert resp.status_code == 400
    assert "Usage Insights" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_a_run_is_refused_for_a_future_or_too_old_day(admin_app):
    app, _conn, _store = admin_app
    assert (
        await _call(app, "POST", "/admin/user-portraits/run", json={"day": "2999-01-01"})
    ).status_code == 400
    assert (
        await _call(app, "POST", "/admin/user-portraits/run", json={"day": "2001-01-01"})
    ).status_code == 400


@pytest.mark.asyncio
async def test_a_run_starts_in_the_background_and_is_audited(admin_app, monkeypatch):
    app, conn, _store = admin_app

    async def _fetch(sql, *args):
        if "site_settings" in sql:
            return [{"key": "usage_insights_api_key", "value": "sk-x"}]
        return []

    conn.fetch = AsyncMock(side_effect=_fetch)
    started = []

    async def _fake_run(pool, day, *, triggered_by, force):
        started.append((day, triggered_by, force))

    monkeypatch.setattr(up, "run_day", _fake_run)
    resp = await _call(
        app, "POST", "/admin/user-portraits/run", json={"day": "2026-12-02", "force": True}
    )
    assert resp.status_code == 202
    assert resp.json() == {"day": "2026-12-02", "started": True}
    from serving.servers.routers.admin import user_portraits as router_module

    for task in list(router_module._RUN_TASKS):
        await task
    assert started == [(date(2026, 12, 2), "admin-1", True)]
    audited = [c for c in conn.execute.await_args_list if "user_portraits_run" in repr(c)]
    assert len(audited) == 1


@pytest.mark.asyncio
async def test_a_second_run_is_refused_while_one_runs(admin_app):
    app, conn, _store = admin_app

    async def _fetch(sql, *args):
        if "site_settings" in sql:
            return [{"key": "usage_insights_api_key", "value": "sk-x"}]
        return []

    conn.fetch = AsyncMock(side_effect=_fetch)
    conn.fetchval = AsyncMock(return_value=date(2026, 12, 1))
    resp = await _call(app, "POST", "/admin/user-portraits/run", json={})
    assert resp.status_code == 409
    assert "2026-12-01" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_settings_are_validated_and_saved(admin_app):
    app, _conn, store = admin_app
    bad = await _call(app, "PUT", "/admin/user-portraits/settings", json={"hour_utc": 24})
    assert bad.status_code == 422

    resp = await _call(
        app,
        "PUT",
        "/admin/user-portraits/settings",
        json={"enabled": True, "hour_utc": 4, "max_users": 20, "model_override": ""},
    )
    assert resp.status_code == 200
    store.set_settings.assert_awaited_once_with(
        [
            (up.SETTING_ENABLED, "true", "bool"),
            (up.SETTING_HOUR, "4", "int"),
            (up.SETTING_MAX_USERS, "20", "int"),
        ],
        "admin-1",
    )
    # An empty model clears the override.
    store.delete_setting.assert_awaited_once_with(up.SETTING_MODEL)
