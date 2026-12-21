"""Tests for the admin /admin/api/provider-stats route."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient

from tests.fixtures import provider_stats

pytestmark = pytest.mark.dbtest

pool = provider_stats.pool


class _FakeAcquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, exc_type, exc, tb):
        return None


class _FakePool:
    def __init__(self, responses):
        self.conn = _FakeConnection(responses)

    def acquire(self):
        return _FakeAcquire(self.conn)


class _FakeConnection:
    def __init__(self, responses):
        self.responses = list(responses)

    async def fetch(self, *_args, **_kwargs):
        return self.responses.pop(0)


# ---------------------------------------------------------------------
# Auth + range-cap tests
# ---------------------------------------------------------------------


class TestProviderStatsAuth:
    @pytest.mark.asyncio
    async def test_route_requires_admin_auth(self):
        app = provider_stats.app(authenticated=False)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get(
                "/admin/api/provider-stats",
                params={"provider": "openrouter", "model_id": "qwen/qwen3-coder"},
            )
        assert resp.status_code == 401


class TestProviderStatsRangeCap:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("window", "detail"),
        [
            pytest.param(
                {"from": "2024-01-01T00:00:00Z", "to": "2026-01-01T00:00:00Z"},
                "90 days",
                id="over-90-days",
            ),
            pytest.param(
                {"from": "2026-01-02T00:00:00Z", "to": "2026-01-01T00:00:00Z"},
                "must be after",
                id="to-before-from",
            ),
            pytest.param({"from": "2026-01-01T00:00:00"}, "timezone-aware", id="naive-datetime"),
        ],
    )
    async def test_bad_window_rejected(self, window, detail):
        app = provider_stats.app(object())

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get(
                "/admin/api/provider-stats",
                params={"provider": "openrouter", "model_id": "qwen/qwen3-coder", **window},
            )
        assert resp.status_code == 400
        assert detail in resp.json()["detail"]

    @pytest.mark.asyncio
    async def test_no_db_returns_503(self):
        app = provider_stats.app()

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get(
                "/admin/api/provider-stats",
                params={"provider": "openrouter", "model_id": "qwen/qwen3-coder"},
            )
        assert resp.status_code == 503


@pytest.mark.asyncio
async def test_router_provider_is_hidden_from_provider_performance():
    """Synthetic failure rows are not reportable upstream provider stats."""
    bucket = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    router_row = {
        "hour_bucket": bucket,
        "provider": "router",
        "model_id": "missing-model",
        "request_count": 8,
        "error_count": 8,
        "stream_count": 0,
        "total_completion_tokens": 0,
    }
    empty_provider_row = {**router_row, "provider": "", "model_id": "rejected-model"}
    pool = _FakePool(
        [
            [router_row, empty_provider_row],
            [
                {"provider": "openrouter", "model_id": "qwen/qwen3-coder"},
                {"provider": "router", "model_id": "missing-model"},
                {"provider": "", "model_id": "rejected-model"},
            ],
            [{"provider": "openrouter"}, {"provider": "router"}, {"provider": ""}],
        ]
    )

    app = provider_stats.app(pool)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get(
            "/admin/api/provider-stats",
            params={"provider": "router", "model_id": "__all__"},
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["rows"] == []
    assert body["providers"] == ["openrouter"]
    assert body["models"] == ["qwen/qwen3-coder"]
    assert body["pairs"] == [{"provider": "openrouter", "model_id": "qwen/qwen3-coder"}]
    assert body["window_providers"] == ["openrouter"]


# ---------------------------------------------------------------------
# Happy-path test against a real Postgres (dbtest; see tests/fixtures/postgres.py)
# ---------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.asyncio
async def test_provider_stats_happy_path(pool):
    """Insert a row in provider_hourly_stats and verify the route returns it."""

    # Pick an hour bucket inside the default 7-day window
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    bucket = now - timedelta(hours=2)
    other_bucket = now - timedelta(hours=3)
    # A bucket OUTSIDE the default 7-day window — its provider/model must still
    # surface in the dropdown lists (regression: lists are not window-bound).
    stale_bucket = now - timedelta(days=20)

    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO provider_hourly_stats (
                hour_bucket, provider, model_id,
                request_count, error_count, stream_count,
                ttft_p50_ms, ttft_p95_ms, ttft_p99_ms,
                latency_p50_ms, latency_p95_ms, latency_p99_ms,
                throughput_avg_tps, throughput_p50_tps, throughput_p95_tps,
                prompt_tokens_avg, completion_tokens_avg, total_completion_tokens
            )
            VALUES ($1, 'openrouter', 'qwen/qwen3-coder',
                    5, 1, 3,
                    800, 1100, 1200,
                    7600, 12000, 12200,
                    36.1, 40.0, 44.4,
                    100.0, 245.0, 980)
            """,
            bucket,
        )
        # A row for a different provider/model in the same window — should
        # appear in `providers`/`models` but not in `rows`.
        await conn.execute(
            """
            INSERT INTO provider_hourly_stats (
                hour_bucket, provider, model_id,
                request_count, error_count, stream_count,
                total_completion_tokens
            )
            VALUES ($1, 'chutes', 'meta/llama-3.3-70b', 2, 0, 2, 400)
            """,
            other_bucket,
        )
        # A row well OUTSIDE the 7-day window — must NOT appear in `rows` but
        # MUST appear in the `providers`/`models` dropdown lists.
        await conn.execute(
            """
            INSERT INTO provider_hourly_stats (
                hour_bucket, provider, model_id,
                request_count, error_count, stream_count,
                total_completion_tokens
            )
            VALUES ($1, 'deepseek', 'deepseek/deepseek-chat', 1, 0, 1, 200)
            """,
            stale_bucket,
        )

    app = provider_stats.app(pool)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get(
            "/admin/api/provider-stats",
            params={
                "provider": "openrouter",
                "model_id": "qwen/qwen3-coder",
            },
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert isinstance(body["rows"], list)
    assert len(body["rows"]) == 1
    row = body["rows"][0]
    assert row["provider"] == "openrouter"
    assert row["model_id"] == "qwen/qwen3-coder"
    assert row["request_count"] == 5
    assert row["error_count"] == 1
    assert row["stream_count"] == 3
    assert row["ttft_p50_ms"] == 800
    assert row["latency_p50_ms"] == 7600
    assert row["total_completion_tokens"] == 980

    # The windowed `rows` must exclude the stale out-of-window deepseek row.
    assert all(r["provider"] != "deepseek" for r in body["rows"])

    # Distinct provider/model lists span the full table, including the stale
    # out-of-window row — proving the dropdowns are not bound to the range.
    assert set(body["providers"]) == {"openrouter", "chutes", "deepseek"}
    assert set(body["models"]) == {
        "qwen/qwen3-coder",
        "meta/llama-3.3-70b",
        "deepseek/deepseek-chat",
    }

    # window_providers is range-scoped: the in-window providers only, used by
    # the UI to pick a default that has data. The stale deepseek row is excluded.
    assert set(body["window_providers"]) == {"openrouter", "chutes"}
