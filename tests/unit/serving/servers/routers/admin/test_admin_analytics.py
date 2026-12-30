"""Tests for the GET /admin/analytics endpoints."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from serving.analytics.growth import summarize
from serving.servers.deps import AppServices, verify_admin_access
from serving.servers.routers import admin as admin_router


def _summary_row(**columns: Any) -> dict[str, Any]:
    """The row of the summary query over an empty window, with *columns* replaced."""
    lists = ("top_users", "by_model", "by_provider", "by_model_top_users")
    return {
        "active_users": 0,
        "avg_turns": None,
        "avg_user_turns": None,
        **dict.fromkeys(lists, "[]"),
        **columns,
    }


class TestAdminAnalyticsRoute:
    @pytest.fixture
    def admin_app(self, mock_db_pools):
        """Build a minimal FastAPI app with the admin router mounted.

        Wires the shared ``mock_db_pools`` fixture from conftest so the
        endpoint sees a usable mock connection pool. Tests that need
        specific row data attach AsyncMocks to the underlying mock conn.
        """
        # Configure the mock connection's fetchrow / fetch as awaitables so
        # the production code (which uses one connection sequentially) works.
        # Everything but the sparkline is a single fetchrow.
        mock_conn = mock_db_pools.pool.acquire.return_value.__aenter__.return_value
        mock_conn.fetchrow = AsyncMock(
            return_value=_summary_row(active_users=7, avg_turns=12.5, avg_user_turns=6.0)
        )
        mock_conn.fetch = AsyncMock(return_value=[])

        app = FastAPI(title="Admin Analytics Test")
        services = AppServices(
            router=MagicMock(),
            db_pools=mock_db_pools,
            routing_manager=None,
        )
        app.state.services = services  # type: ignore[attr-defined]
        app.include_router(admin_router.router)
        return app

    @pytest.mark.asyncio
    async def test_route_requires_admin_auth(self, admin_app):
        transport = ASGITransport(app=admin_app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/admin/analytics")
        assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_route_builds_by_model_top_users(self, admin_app, mock_db_pools):
        """Flat per-(model, user) rows are grouped into models with nested users."""
        mock_conn = mock_db_pools.pool.acquire.return_value.__aenter__.return_value
        by_model_top_users_rows = [
            {
                "model_id": "claude-sonnet-4-6",
                "user_id": "u1",
                "email": "alice@example.com",
                "req_count": 120,
                "token_count": 90000,
                "prompt_token_count": 70000,
                "cache_read_token_count": 30000,
                "completion_token_count": 20000,
                "model_req_count": 200,
                "model_token_count": 150000,
                "model_prompt_token_count": 115000,
                "model_cache_read_token_count": 35000,
                "model_completion_token_count": 35000,
            },
            {
                "model_id": "claude-sonnet-4-6",
                "user_id": "u2",
                "email": "bob@example.com",
                "req_count": 80,
                "token_count": 60000,
                "prompt_token_count": 45000,
                "cache_read_token_count": 5000,
                "completion_token_count": 15000,
                "model_req_count": 200,
                "model_token_count": 150000,
                "model_prompt_token_count": 115000,
                "model_cache_read_token_count": 35000,
                "model_completion_token_count": 35000,
            },
            {
                "model_id": "gpt-4o",
                "user_id": "u1",
                "email": "alice@example.com",
                "req_count": 50,
                "token_count": 30000,
                "prompt_token_count": 25000,
                "cache_read_token_count": 0,
                "completion_token_count": 5000,
                "model_req_count": 50,
                "model_token_count": 30000,
                "model_prompt_token_count": 25000,
                "model_cache_read_token_count": 0,
                "model_completion_token_count": 5000,
            },
        ]
        mock_conn.fetchrow = AsyncMock(
            return_value=_summary_row(by_model_top_users=json.dumps(by_model_top_users_rows))
        )

        async def _fake_admin() -> str:
            return "admin@test"

        admin_app.dependency_overrides[verify_admin_access] = _fake_admin

        transport = ASGITransport(app=admin_app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/admin/analytics?period=day")
        admin_app.dependency_overrides.clear()

        assert resp.status_code == 200
        by_model_top_users = resp.json()["by_model_top_users"]
        # Models preserve the DESC-by-request ranking from the query.
        assert [m["model"] for m in by_model_top_users] == ["claude-sonnet-4-6", "gpt-4o"]

        sonnet = by_model_top_users[0]
        assert sonnet["requests"] == 200
        assert sonnet["tokens"] == 150000
        assert sonnet["prompt_tokens"] == 115000
        assert sonnet["cache_read_tokens"] == 35000
        assert sonnet["completion_tokens"] == 35000
        assert [u["email"] for u in sonnet["users"]] == ["alice@example.com", "bob@example.com"]
        assert sonnet["users"][0]["requests"] == 120
        assert sonnet["users"][0]["tokens"] == 90000
        assert sonnet["users"][0]["prompt_tokens"] == 70000
        assert sonnet["users"][0]["cache_read_tokens"] == 30000
        assert sonnet["users"][0]["completion_tokens"] == 20000

        gpt = by_model_top_users[1]
        assert gpt["model"] == "gpt-4o"
        assert len(gpt["users"]) == 1


class TestAdminAnalyticsCache:
    """Two api_logs range scans per view, run once per period, window and generation."""

    @pytest.fixture
    def cached_app(self, mock_db_pools):
        from serving.servers.routers.admin import analytics

        analytics._ANALYTICS_CACHE.clear()
        conn = mock_db_pools.pool.acquire.return_value.__aenter__.return_value
        conn.fetchrow = AsyncMock(return_value=_summary_row(active_users=7))
        conn.fetch = AsyncMock(return_value=[])
        # The erasure generation a hard delete advances.
        self.generation = 3
        conn.fetchval = AsyncMock(side_effect=lambda *_a, **_k: self.generation)
        app = FastAPI(title="Admin Analytics Cache Test")
        app.state.services = AppServices(  # type: ignore[attr-defined]
            router=MagicMock(), db_pools=mock_db_pools, routing_manager=None
        )
        app.include_router(admin_router.router)

        async def _fake_admin() -> str:
            return "admin@test"

        app.dependency_overrides[verify_admin_access] = _fake_admin
        yield app, conn
        analytics._ANALYTICS_CACHE.clear()

    @pytest.mark.asyncio
    async def test_a_view_is_computed_once_and_shared(self, cached_app):
        import asyncio

        app, conn = cached_app
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            first, second = await asyncio.gather(
                client.get("/admin/analytics?period=day"),
                client.get("/admin/analytics?period=day"),
            )
            third = await client.get("/admin/analytics?period=day")

        assert first.status_code == second.status_code == third.status_code == 200
        assert first.json() == second.json() == third.json()
        # One summary query: three requests, one computation.
        assert conn.fetchrow.await_count == 1
        # Beside it only the sparkline reads the window.
        assert conn.fetch.await_count == 1

    @pytest.mark.asyncio
    async def test_each_period_and_each_erasure_has_its_own_summary(self, cached_app):
        app, conn = cached_app
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.get("/admin/analytics?period=day")
            await client.get("/admin/analytics?period=week")
            assert conn.fetchrow.await_count == 2

            # A user's hard delete advances the generation: nothing computed
            # before it, which may name that user, is served after it.
            self.generation = 4
            await client.get("/admin/analytics?period=day")
            assert conn.fetchrow.await_count == 3


class TestAdminGrowthRoute:
    """GET /admin/analytics/growth — the daily DAU / token series and its slope."""

    @staticmethod
    def _today_utc() -> datetime:
        """The UTC midnight the endpoint treats as the still-filling day."""
        return datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)

    @pytest.fixture
    def growth_app(self, mock_db_pools):
        app = FastAPI(title="Admin Growth Test")
        services = AppServices(
            router=MagicMock(),
            db_pools=mock_db_pools,
            routing_manager=None,
        )
        app.state.services = services  # type: ignore[attr-defined]
        app.include_router(admin_router.router)
        return app

    @staticmethod
    def _as_admin(app):
        async def _fake_admin() -> str:
            return "admin@test"

        app.dependency_overrides[verify_admin_access] = _fake_admin

    @pytest.mark.asyncio
    async def test_route_requires_admin_auth(self, growth_app):
        transport = ASGITransport(app=growth_app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/admin/analytics/growth")
        assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_todays_partial_day_is_returned_but_not_fitted(self, growth_app, mock_db_pools):
        """The still-filling day is charted, yet kept out of every trend number.

        The 29 complete days climb by a clean +10 DAU/day. Today has only one
        user so far; folding it into the fit would bend the slope down and
        report a healthy month as slowing.
        """
        today = self._today_utc().date()
        # Rows as daily_activity_rollup reads them: one per day with its
        # signed-in users; DAU is their count.
        rows = [
            {
                "day": today - timedelta(days=29 - i),
                "user_ids": [f"user-{i}-{k}" for k in range(10 * (i + 1))],
                "tokens": 10 * (i + 1) * 1000,
                "requests": 10 * (i + 1) * 3,
            }
            for i in range(29)
        ]
        rows.append({"day": today, "user_ids": ["user-0-0"], "tokens": 1000, "requests": 3})
        mock_conn = mock_db_pools.pool.acquire.return_value.__aenter__.return_value
        mock_conn.execute = AsyncMock()
        mock_conn.fetch = AsyncMock(return_value=rows)

        self._as_admin(growth_app)
        transport = ASGITransport(app=growth_app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/admin/analytics/growth?days=30")
        growth_app.dependency_overrides.clear()

        assert resp.status_code == 200
        body = resp.json()
        assert body["days"] == 30
        assert len(body["points"]) == 30
        assert [p["partial"] for p in body["points"]] == [False] * 29 + [True]
        assert [p["active_users"] for p in body["points"]] == [10 * (i + 1) for i in range(29)] + [
            1
        ]
        # Every user is new on their one day, except today's, seen on day one.
        assert body["points"][0]["new_users"] == 10
        assert body["points"][-1]["new_users"] == 0

        assert body["users_trend"]["slope_per_day"] == pytest.approx(10.0)
        assert body["tokens_trend"]["slope_per_day"] == pytest.approx(10000.0)
        complete = summarize([10.0 * (i + 1) for i in range(29)])
        assert body["users_trend"]["previous_avg"] == pytest.approx(complete.previous_avg)
        assert body["users_trend"]["recent_avg"] == pytest.approx(complete.recent_avg)
        assert body["users_trend"]["compare_days"] == complete.compare_days
