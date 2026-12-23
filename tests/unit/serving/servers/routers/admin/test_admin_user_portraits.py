"""Admin API for the daily user portraits: who may call it, and its guards.

The scan's own logic is tested in ``tests/unit/serving/admin/test_user_portraits.py``
and against PostgreSQL in ``tests/integration/serving/admin/``.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from serving.admin import user_portraits as up
from serving.servers.deps import AppServices, get_admin_audit_actor, verify_admin_access
from serving.servers.routers import admin as admin_router
from tests.fixtures.audit import ADMIN_ACTOR


def _fetchval(*, lock_free: bool = True, swept: date | None = None):
    """Answer the sweep lock, and the day of an unfinished run."""

    async def _answer(sql, *args):
        return lock_free if "pg_try_advisory_lock" in sql else swept

    return _answer


@pytest.fixture
def admin_app(mock_db_pools):
    conn = mock_db_pools.pool.acquire.return_value.__aenter__.return_value
    conn.fetch = AsyncMock(return_value=[])
    conn.fetchval = AsyncMock(side_effect=_fetchval())
    conn.execute = AsyncMock()
    app = FastAPI()
    services = AppServices(router=MagicMock(), db_pools=mock_db_pools, routing_manager=None)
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
async def test_the_api_requires_an_administrator(mock_db_pools):
    app = FastAPI()
    app.state.services = AppServices(  # type: ignore[attr-defined]
        router=MagicMock(), db_pools=mock_db_pools, routing_manager=None
    )
    app.include_router(admin_router.router)
    for method, path in (
        ("GET", "/admin/user-portraits"),
        ("GET", "/admin/user-portraits/settings"),
        ("POST", "/admin/user-portraits/run"),
        ("GET", "/admin/user-portraits/users/u-1/month"),
        ("POST", "/admin/user-portraits/users/u-1/month"),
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
    app, conn, store = admin_app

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
    store.log_admin_action.assert_awaited_once()
    assert store.log_admin_action.await_args.kwargs["action"] == "user_portraits_run"


@pytest.mark.asyncio
async def test_a_second_run_is_refused_while_one_runs(admin_app):
    app, conn, _store = admin_app

    async def _fetch(sql, *args):
        if "site_settings" in sql:
            return [{"key": "usage_insights_api_key", "value": "sk-x"}]
        return []

    conn.fetch = AsyncMock(side_effect=_fetch)
    conn.fetchval = AsyncMock(side_effect=_fetchval(lock_free=False, swept=date(2026, 12, 1)))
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
        "/admin/user-portraits/users/u-1/month",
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


def _month_conn(conn, *, rows, api_key=None, summary=None):
    """Answer the month routes' queries by the table they read."""

    async def _fetch(sql, *args):
        if "site_settings" in sql:
            return [{"key": "usage_insights_api_key", "value": api_key}] if api_key else []
        return rows

    async def _fetchrow(sql, *args):
        if "user_daily_cost" in sql:
            return {"active_days": 4, "cost_usd": 12.5, "requests": 900}
        if "user_portrait_summaries" in sql:
            return summary
        raise AssertionError(sql)

    conn.fetch = AsyncMock(side_effect=_fetch)
    conn.fetchrow = AsyncMock(side_effect=_fetchrow)


def _portrait_row(day: date, status: str = "ok") -> dict:
    return {
        "day": day,
        "status": status,
        "stats": {"requests": 10, "cost_usd": 1.5},
        "portrait": "A student.",
        "summary": "- a",
        "topics": ["rust"],
        "labels": ["student"],
        "risk": "low" if status == "ok" else None,
        "concerns": None,
        "generated_at": datetime(day.year, day.month, day.day, 1, tzinfo=UTC),
    }


@pytest.mark.asyncio
async def test_an_account_s_month_has_its_numbers_and_no_summary_yet(admin_app):
    app, conn, _store = admin_app
    today = datetime.now(UTC).date()
    _month_conn(conn, rows=[_portrait_row(today)])
    resp = await _call(app, "GET", "/admin/user-portraits/users/u-1/month")
    assert resp.status_code == 200
    body = resp.json()
    assert date.fromisoformat(body["period_end"]) - date.fromisoformat(
        body["period_start"]
    ) == timedelta(days=29)
    assert body["summary"] is None
    assert body["newer_days"] == 0
    assert body["stats"] == {
        "active_days": 4,
        "cost_usd": 12.5,
        "requests": 900,
        "portrayed_days": 1,
        "risk_days": {"none": 0, "low": 1, "medium": 0, "high": 0},
        "topics": [{"topic": "rust", "days": 1}],
        "models": [],
    }


@pytest.mark.asyncio
async def test_a_month_summary_needs_the_key_and_a_portrait_with_content(admin_app):
    app, conn, store = admin_app
    today = datetime.now(UTC).date()
    _month_conn(conn, rows=[_portrait_row(today)])
    resp = await _call(app, "POST", "/admin/user-portraits/users/u-1/month")
    assert resp.status_code == 400
    assert "Usage Insights" in resp.json()["detail"]

    _month_conn(conn, rows=[_portrait_row(today, "no_content")], api_key="sk-x")
    resp = await _call(app, "POST", "/admin/user-portraits/users/u-1/month")
    assert resp.status_code == 400
    assert "No portrait with content" in resp.json()["detail"]
    # Nothing was sent, so nothing is audited.
    store.log_admin_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_month_summary_is_written_audited_and_returned(admin_app, monkeypatch):
    from serving.servers.routers.admin import usage_insights

    app, conn, store = admin_app
    today = datetime.now(UTC).date()
    written = {
        "period_start": today - timedelta(days=29),
        "period_end": today,
        "days": 1,
        "overview": "A student building a Rust CLI.",
        "summary": "- parser work",
        "risk": "low",
        "concerns": None,
        "model": "glm-5.1",
        "generated_by": "admin-1",
        "generated_at": datetime.now(UTC),
    }
    _month_conn(conn, rows=[_portrait_row(today)], api_key="sk-x", summary=written)

    async def _fake(api_key, model, content, **kwargs):
        store.log_admin_action.assert_awaited_once()
        assert "A student." in content
        return json.dumps(
            {
                "overview": "A student building a Rust CLI.",
                "summary": "- parser work",
                "risk": "low",
            }
        )

    monkeypatch.setattr(usage_insights, "_call_analysis_model", _fake)
    resp = await _call(app, "POST", "/admin/user-portraits/users/u-1/month")
    assert resp.status_code == 200
    body = resp.json()
    assert body["summary"]["overview"] == "A student building a Rust CLI."
    assert body["summary"]["generated_by"] == "admin-1"
    stored = [c for c in conn.execute.await_args_list if "user_portrait_summaries" in c.args[0]]
    assert len(stored) == 1
    assert stored[0].args[1] == "u-1"
    assert stored[0].args[10] == "admin-1"
    store.log_admin_action.assert_awaited_once()
    assert store.log_admin_action.await_args.kwargs["action"] == "user_portraits_month_summary"


@pytest.mark.asyncio
async def test_an_unusable_month_summary_is_a_bad_gateway_and_keeps_the_old_one(
    admin_app, monkeypatch
):
    from serving.servers.routers.admin import usage_insights

    app, conn, _store = admin_app
    _month_conn(conn, rows=[_portrait_row(datetime.now(UTC).date())], api_key="sk-x")

    async def _fake(*args, **kwargs):
        return "Sorry, no."

    monkeypatch.setattr(usage_insights, "_call_analysis_model", _fake)
    resp = await _call(app, "POST", "/admin/user-portraits/users/u-1/month")
    assert resp.status_code == 502
    assert "could not be written" in resp.json()["detail"]
    assert not [c for c in conn.execute.await_args_list if "user_portrait_summaries" in c.args[0]]


@pytest.mark.asyncio
async def test_the_settings_name_the_agent_that_writes_the_portraits(
    admin_app, monkeypatch, tmp_path
):
    from serving.admin import usage_insights_engine as engines

    app, conn, _store = admin_app
    stored = {
        engines.SETTING_ENGINE: "agent",
        engines.SETTING_AGENT: "agy",
        engines.SETTING_AGENT_MODEL: "gemini-4-neon-low",
        up.SETTING_MODEL: "kimi-k2",
    }

    async def _fetch(sql, *args):
        if "site_settings" in sql:
            return [{"key": k, "value": stored[k]} for k in args[0] if k in stored]
        return []

    conn.fetch = AsyncMock(side_effect=_fetch)
    monkeypatch.setenv(engines.ENV_AGENTS_DIR, str(tmp_path))
    monkeypatch.delenv(engines.ENV_AGENTS_URL, raising=False)
    monkeypatch.delenv(engines.ENV_AGENTS_TOKEN, raising=False)
    body = (await _call(app, "GET", "/admin/user-portraits/settings")).json()
    # Without the bridge the agent cannot run, and the run says why.
    assert (body["engine"], body["effective_model"], body["api_key_configured"]) == (
        "agent",
        "agy:gemini-4-neon-low",
        False,
    )
    assert engines.DEFAULT_AGENTS_DIR in body["engine_problem"]
    run = await _call(app, "POST", "/admin/user-portraits/run", json={})
    assert (run.status_code, engines.DEFAULT_AGENTS_DIR in run.json()["detail"]) == (400, True)

    # The bridge copies its address and token in: found without any setting.
    (tmp_path / "url").write_text("http://host.docker.internal:8791")
    (tmp_path / "token").write_text("t")
    body = (await _call(app, "GET", "/admin/user-portraits/settings")).json()
    # The portraits' own model is the gateway's: it does not replace the agent's.
    assert (body["effective_model"], body["api_key_configured"], body["engine_problem"]) == (
        "agy:gemini-4-neon-low",
        True,
        None,
    )
