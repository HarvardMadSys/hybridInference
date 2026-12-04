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
    bad = await _call(app, "PUT", "/admin/user-portraits/settings", json={"min_daily_cost": 0})
    assert bad.status_code == 422

    resp = await _call(
        app,
        "PUT",
        "/admin/user-portraits/settings",
        json={"enabled": True, "min_daily_cost": 2.5, "max_users": 20, "model_override": ""},
    )
    assert resp.status_code == 200
    store.set_settings.assert_awaited_once_with(
        [
            (up.SETTING_ENABLED, "true", "bool"),
            (up.SETTING_MIN_COST, "2.5", "float"),
            (up.SETTING_MAX_USERS, "20", "int"),
        ],
        "admin-1",
    )
    # An empty model clears the override.
    store.delete_setting.assert_awaited_once_with(up.SETTING_MODEL)


@pytest.mark.asyncio
async def test_an_account_that_is_not_an_administrator_cannot_read_portraits(admin_app):
    """An account never sees a portrait, its own included."""
    from fastapi import HTTPException

    app, _conn, _store = admin_app

    def _not_admin():
        raise HTTPException(403, "Admin access required")

    app.dependency_overrides[verify_admin_access] = _not_admin
    for path in (
        "/admin/user-portraits",
        "/admin/user-portraits/runs",
        "/admin/user-portraits/settings",
        "/admin/user-portraits/users/u-1",
        "/admin/user-portraits/users/u-1/days",
        "/admin/user-portraits/labels?user_ids=u-1",
    ):
        assert (await _call(app, "GET", path)).status_code == 403


@pytest.mark.asyncio
async def test_labels_are_asked_for_at_most_200_accounts(admin_app):
    app, conn, _store = admin_app
    conn.fetch = AsyncMock(
        return_value=[{"user_id": "u-1", "labels": ["rust"], "day": date(2026, 12, 2)}]
    )
    ok = await _call(app, "GET", "/admin/user-portraits/labels?user_ids=u-1&user_ids=u-1")
    assert ok.status_code == 200
    assert ok.json() == {"labels": {"u-1": {"labels": ["rust"], "day": "2026-12-02"}}}
    # Repeated ids are asked for once.
    assert conn.fetch.await_args.args[1] == ["u-1"]

    many = "&".join(f"user_ids=u-{i}" for i in range(201))
    assert (await _call(app, "GET", f"/admin/user-portraits/labels?{many}")).status_code == 400


@pytest.mark.asyncio
async def test_an_account_s_days_are_listed_in_brief(admin_app):
    app, conn, _store = admin_app
    conn.fetch = AsyncMock(
        return_value=[
            {
                "day": date(2026, 12, 2),
                "status": "ok",
                "risk": "low",
                "topics": ["rust", "ci"],
                "requests": 412,
                "cost_usd": 3.5,
            },
            {
                "day": date(2026, 11, 20),
                "status": "no_content",
                "risk": None,
                "topics": None,
                "requests": 9,
                "cost_usd": 1.25,
            },
        ]
    )
    resp = await _call(app, "GET", "/admin/user-portraits/users/u-1/days")
    assert resp.status_code == 200
    assert resp.json() == [
        {
            "day": "2026-12-02",
            "status": "ok",
            "risk": "low",
            "topics": ["rust", "ci"],
            "requests": 412,
            "cost_usd": 3.5,
        },
        {
            "day": "2026-11-20",
            "status": "no_content",
            "risk": None,
            "topics": [],
            "requests": 9,
            "cost_usd": 1.25,
        },
    ]
    # Only that account's rows, and no portrait texts.
    sql, user_id, _limit = conn.fetch.await_args.args
    assert user_id == "u-1"
    assert "summary" not in sql and "portrait," not in sql
