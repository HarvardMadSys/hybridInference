"""PostgreSQL integration tests for the admin per-endpoint performance summary.

The rest of the coverage for ``/admin/recent-requests/performance`` asserts the
SQL *text* against a mocked connection. That catches a deleted predicate but not
a wrong one: changing the decode-throughput denominator, computing the TTFT
percentiles over the throughput column, or undercounting ``request_count`` all
leave those assertions passing. These tests execute the real query against
Postgres and assert the numbers, cross-checked against the row-level helper that
produces the table's own Decode column — the reconciliation the endpoint's
docstring promises.

Connection: the PostgreSQL test database from ``tests/fixtures/postgres.py``.
Skipped when it is not reachable (a failure under ``TEST_DB_REQUIRED``).
"""

from __future__ import annotations

import hashlib
import itertools
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from migrations.baseline.api_logs import ensure_api_logs_schema
from routing.routers import FixedRouter
from serving.servers.deps import AppServices, verify_admin_access
from serving.servers.routers import admin
from serving.servers.routers.admin.metrics import (
    _PERF_BREAKDOWN_CACHE,
    _PERF_TREND_CACHE,
    _decode_throughput_tps,
    _load_request_perf_breakdown,
    _load_request_perf_trend,
)
from tests.fixtures import postgres
from tests.fixtures.accounting_schema import add_native_columns

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    import asyncpg

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]


@pytest.fixture(scope="session")
def pg_dsn() -> str:
    """This worker's test database (tests/fixtures/postgres.py), reachable or skipped."""
    return postgres.worker_dsn()


@pytest_asyncio.fixture
async def db_logger(pg_dsn: str, request: pytest.FixtureRequest) -> AsyncGenerator[Any, None]:
    """A pool scoped to a private schema holding a fresh ``api_logs``.

    Schema-per-test rather than TRUNCATE: CI runs several test files against one
    database concurrently, so truncating the shared ``public.api_logs`` would
    delete rows out from under whatever else is running. ``search_path`` is set
    on every pooled connection, so the unqualified names in the schema builder
    and in the endpoint's SQL resolve here.
    """
    # Named from a stable digest of the test id, not hash(): str hashing is
    # salted per process, so hash() would give the same test a different schema
    # every run and a schema left behind by a crash could not be traced back to
    # the test that made it.
    worker = os.getenv("PYTEST_XDIST_WORKER", "master")
    test_digest = hashlib.sha1(request.node.name.encode()).hexdigest()[:10]
    schema = f"perf_breakdown_{worker}_{test_digest}"

    admin_conn = await postgres.connect()
    try:
        await admin_conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await admin_conn.execute(f'CREATE SCHEMA "{schema}"')
    finally:
        await admin_conn.close()

    pool = await postgres.create_pool(
        min_size=1, max_size=3, server_settings={"search_path": schema}
    )
    assert pool is not None
    async with pool.acquire() as conn:
        await ensure_api_logs_schema(conn)
        # The gateway's log writers name the native accounting columns.
        await add_native_columns(conn, ("api_logs",))
        # The list endpoint LEFT JOINs users unconditionally; only the columns it
        # reads are needed here.
        await conn.execute(
            """
            CREATE TABLE users (
                id TEXT PRIMARY KEY,
                email TEXT UNIQUE,
                user_name TEXT,
                login_name TEXT
            )
            """
        )
        await conn.execute(
            "INSERT INTO users (id, email, user_name) VALUES "
            "('user-1', 'ada@example.com', 'Ada'), ('user-2', 'bob@example.com', 'Bob')"
        )

    _PERF_BREAKDOWN_CACHE.clear()
    _PERF_TREND_CACHE.clear()
    try:
        yield SimpleNamespace(pool=pool)
    finally:
        _PERF_BREAKDOWN_CACHE.clear()
        _PERF_TREND_CACHE.clear()
        await pool.close()
        admin_conn = await postgres.connect()
        try:
            await admin_conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        finally:
            await admin_conn.close()


# One seeded request. ttft/latency/completion are chosen so the expected
# throughput is computable by hand as well as by the helper.
def _row(
    request_id: str,
    *,
    model: str = "glm-4.6",
    provider: str = "zai",
    served_model: str | None = "glm-4.6",
    served_endpoint: str | None = "glm-4.6:local-12003",
    stream: bool = True,
    status: int = 200,
    ttft: int | None = 500,
    latency: int | None = 4500,
    completion: int | None = 41,
    prompt: int | None = 100,
    cache_read: int | None = None,
    user_id: str = "user-1",
    request_type: str | None = None,
    age_days: int = 1,
    at: datetime | None = None,
) -> dict[str, Any]:
    return {
        "request_id": request_id,
        "model_id": model,
        "provider": provider,
        "served_model_id": served_model,
        "served_endpoint_id": served_endpoint,
        "stream": stream,
        "status_code": status,
        "ttft_ms": ttft,
        "latency_ms": latency,
        "completion_tokens": completion,
        "prompt_tokens": prompt,
        "cache_read_tokens": cache_read,
        "user_id": user_id,
        "request_type": request_type,
        "age_days": age_days,
        # An explicit timestamp wins over the age. Trend buckets are floored to
        # absolute clock hours, so "N hours ago" lands in a different bucket
        # depending on the minute the suite happens to run at.
        "at": at,
    }


async def _seed(pool: asyncpg.Pool, rows: list[dict[str, Any]]) -> None:
    now = datetime.now(UTC)
    async with pool.acquire() as conn:
        await conn.executemany(
            """
            INSERT INTO api_logs (
                request_id, model_id, provider, served_model_id, served_endpoint_id,
                stream, status_code, ttft_ms, latency_ms, prompt_tokens,
                completion_tokens, user_id, metadata, timestamp, cache_read_tokens
            ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$14,$10,$11,$12::jsonb,$13,$15)
            """,
            [
                (
                    r["request_id"],
                    r["model_id"],
                    r["provider"],
                    r["served_model_id"],
                    r["served_endpoint_id"],
                    r["stream"],
                    r["status_code"],
                    r["ttft_ms"],
                    r["latency_ms"],
                    r["completion_tokens"],
                    r["user_id"],
                    '{{"request_type": "{}"}}'.format(r["request_type"])
                    if r["request_type"]
                    else "{}",
                    r.get("at") or now - timedelta(days=r["age_days"]),
                    r["prompt_tokens"],
                    r["cache_read_tokens"],
                )
                for r in rows
            ],
        )


def _percentile_cont(values: list[float], q: float) -> float:
    """Postgres ``percentile_cont``: linear interpolation at ``(n - 1) * q``."""
    ordered = sorted(values)
    pos = (len(ordered) - 1) * q
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


def _expected(rows: list[dict[str, Any]], key: tuple[str, str]) -> dict[str, Any]:
    """Compute one group's expected summary from the seeded rows, in Python.

    Deliberately independent of the SQL: TTFT comes from the seeded column and
    throughput from ``_decode_throughput_tps`` — the same helper that fills the
    Recent Requests table's Decode column — so a divergence between the two is a
    test failure rather than a silently different dashboard.
    """
    model, endpoint = key
    group = [
        r
        for r in rows
        if (r["served_model_id"] or r["model_id"]) == model
        and (r["served_endpoint_id"] or r["provider"]) == endpoint
        and r["stream"] is True
        and r["status_code"] is not None
        and 200 <= r["status_code"] <= 399
        and r["age_days"] <= 7
    ]
    ttfts = [float(r["ttft_ms"]) for r in group if r["ttft_ms"] and r["ttft_ms"] > 0]
    throughputs = [
        tps
        for tps in (
            _decode_throughput_tps(
                r["stream"], r["latency_ms"], r["ttft_ms"], r["completion_tokens"]
            )
            for r in group
        )
        if tps is not None
    ]

    def summary(values: list[float]) -> dict[str, Any]:
        if not values:
            return {"count": 0, "mean": None, "p10": None, "p50": None, "p90": None}
        return {
            "count": len(values),
            "mean": round(sum(values) / len(values), 2),
            "p10": round(_percentile_cont(values, 0.1), 2),
            "p50": round(_percentile_cont(values, 0.5), 2),
            "p90": round(_percentile_cont(values, 0.9), 2),
        }

    return {
        "request_count": len(group),
        "ttft_ms": summary(ttfts),
        "decode_throughput_tps": summary(throughputs),
    }


def _mixed_rows() -> list[dict[str, Any]]:
    """A local endpoint, a remote endpoint, a legacy row, and rows that must not count."""
    rows = [
        # Local endpoint: TTFT 100..500 ms, 41 tokens over a 4 s decode window.
        *[
            _row(f"local-{i}", ttft=ttft, latency=ttft + 4000, completion=41)
            for i, ttft in enumerate([100, 200, 300, 400, 500])
        ],
        # Remote endpoint: slower first token, 21 tokens over the same window.
        *[
            _row(
                f"remote-{i}",
                served_endpoint="glm-4.6:zai-api",
                ttft=ttft,
                latency=ttft + 4000,
                completion=21,
            )
            for i, ttft in enumerate([1000, 2000, 3000])
        ],
        # Counted for TTFT, but the decode window / token count is below the
        # floor the row-level helper enforces, so throughput must stay undefined.
        _row("short-window", ttft=700, latency=1200, completion=50),
        _row("few-tokens", ttft=800, latency=6000, completion=4),
        # Streamed and successful, but no first-token timestamp was recorded, so
        # the route's traffic count and its TTFT sample count must diverge.
        _row("no-ttft", ttft=None, latency=4000),
        _row("zero-ttft", ttft=0, latency=4000),
        # Must not appear at all.
        _row("not-streamed", stream=False, ttft=9000),
        _row("failed", status=500, ttft=9000),
        _row("out-of-window", ttft=9000, age_days=40),
        # Logged before served_* existed: groups under model_id / provider.
        _row(
            "legacy",
            model="legacy-model",
            provider="openai",
            served_model=None,
            served_endpoint=None,
            ttft=250,
            latency=4250,
        ),
    ]
    return rows


@pytest.mark.asyncio
async def test_group_metrics_match_row_level_computation(db_logger):
    """Every number the panel shows equals the same statistic computed in Python."""
    rows = _mixed_rows()
    await _seed(db_logger.pool, rows)

    response = await _load_request_perf_breakdown(
        db_logger, days=7, user_id=None, session_id=None, model_id=None, request_type=None
    )
    by_key = {(g.model_id, g.endpoint_id): g for g in response.groups}

    assert set(by_key) == {
        ("glm-4.6", "glm-4.6:local-12003"),
        ("glm-4.6", "glm-4.6:zai-api"),
        ("legacy-model", "openai"),
    }

    for key, group in by_key.items():
        expected = _expected(rows, key)
        assert group.request_count == expected["request_count"], key
        for metric in ("ttft_ms", "decode_throughput_tps"):
            actual = getattr(group, metric)
            assert {
                "count": actual.count,
                "mean": actual.mean,
                "p10": actual.p10,
                "p50": actual.p50,
                "p90": actual.p90,
            } == expected[metric], (key, metric)

    # Spot-check the hand-computable values, so a bug in _expected cannot make
    # this test vacuous: 41 tokens over 4 s is 10 tok/s, 21 tokens is 5 tok/s.
    local = by_key[("glm-4.6", "glm-4.6:local-12003")]
    assert local.decode_throughput_tps.p50 == 10.0
    assert local.ttft_ms.p50 == 400.0
    assert by_key[("glm-4.6", "glm-4.6:zai-api")].decode_throughput_tps.p50 == 5.0


@pytest.mark.asyncio
async def test_unmeasurable_rows_count_as_traffic_but_not_as_samples(db_logger):
    """A short decode window still counts as a request; it is not a throughput sample."""
    await _seed(db_logger.pool, _mixed_rows())

    response = await _load_request_perf_breakdown(
        db_logger, days=7, user_id=None, session_id=None, model_id=None, request_type=None
    )
    local = next(g for g in response.groups if g.endpoint_id == "glm-4.6:local-12003")

    # 5 clean rows + short-window + few-tokens + no-ttft + zero-ttft; the
    # non-streamed, failed and out-of-window rows are gone. The three counts are
    # deliberately all different: traffic is not the same as a measured first
    # token, which is not the same as a measurable decode window.
    assert local.request_count == 9
    assert local.ttft_ms.count == 7
    assert local.decode_throughput_tps.count == 5


def _summary(dist: Any) -> dict[str, Any]:
    return {
        "count": dist.count,
        "mean": dist.mean,
        "p10": dist.p10,
        "p50": dist.p50,
        "p90": dist.p90,
    }


@pytest.mark.asyncio
async def test_request_shape_is_summarized_over_the_same_rows(db_logger):
    """Input, cached and output tokens per request, each over the rows that report it."""
    rows = [
        # Five requests that report all three: inputs 1k..5k, half of each read
        # from cache, outputs 100..500.
        *[
            _row(f"full-{i}", prompt=1000 * i, cache_read=500 * i, completion=100 * i)
            for i in range(1, 6)
        ],
        # Usage reported, but not how much was cached: an input and an output
        # sample, no cache sample. A zero output is a real output.
        _row("no-cache-figure", prompt=6000, cache_read=None, completion=0),
        # A reported zero is a cache miss, which is a sample.
        _row("cache-miss", prompt=7000, cache_read=0, completion=700),
        # No usage at all: traffic, but a sample of nothing. Its zero output and
        # cache figures would otherwise drag every low percentile to zero.
        _row("no-usage", prompt=0, cache_read=0, completion=0),
        _row("null-usage", prompt=None, cache_read=None, completion=None),
        # Out of scope for the whole view, so for its shape too.
        _row("failed", status=500, prompt=90_000, cache_read=90_000, completion=90_000),
        _row("not-streamed", stream=False, prompt=90_000, cache_read=90_000, completion=90_000),
        # Another endpoint keeps its own shape.
        _row("remote", served_endpoint="glm-4.6:zai-api", prompt=40, cache_read=10, completion=4),
    ]
    await _seed(db_logger.pool, rows)

    response = await _load_request_perf_breakdown(
        db_logger, days=7, user_id=None, session_id=None, model_id=None, request_type=None
    )
    by_endpoint = {g.endpoint_id: g for g in response.groups}
    local = by_endpoint["glm-4.6:local-12003"]

    def expected(values: list[float]) -> dict[str, Any]:
        return {
            "count": len(values),
            "mean": round(sum(values) / len(values), 2),
            "p10": round(_percentile_cont(values, 0.1), 2),
            "p50": round(_percentile_cont(values, 0.5), 2),
            "p90": round(_percentile_cont(values, 0.9), 2),
        }

    assert local.request_count == 9
    assert _summary(local.prompt_tokens) == expected([1000, 2000, 3000, 4000, 5000, 6000, 7000])
    assert _summary(local.cache_read_tokens) == expected([500, 1000, 1500, 2000, 2500, 0])
    assert _summary(local.completion_tokens) == expected([100, 200, 300, 400, 500, 0, 700])
    # By hand, so a slip in `expected` cannot hide one in the query.
    assert local.prompt_tokens.p50 == 4000.0
    assert local.cache_read_tokens.count == 6
    assert local.completion_tokens.mean == round(2200 / 7, 2)

    remote = by_endpoint["glm-4.6:zai-api"]
    assert (remote.prompt_tokens.p50, remote.cache_read_tokens.p50) == (40.0, 10.0)
    assert remote.completion_tokens.p50 == 4.0


@pytest.mark.asyncio
async def test_request_shape_is_undefined_when_no_request_reports_usage(db_logger):
    """A route whose requests report no usage shows no shape, not zeros."""
    await _seed(db_logger.pool, [_row("a", prompt=0), _row("b", prompt=None)])

    response = await _load_request_perf_breakdown(
        db_logger, days=7, user_id=None, session_id=None, model_id=None, request_type=None
    )
    (group,) = response.groups

    empty = {"count": 0, "mean": None, "p10": None, "p50": None, "p90": None}
    assert group.request_count == 2
    assert _summary(group.prompt_tokens) == empty
    assert _summary(group.cache_read_tokens) == empty
    assert _summary(group.completion_tokens) == empty


@pytest.mark.asyncio
async def test_group_cap_reports_truncation(db_logger, monkeypatch):
    """The cap keeps the busiest routes and says the tail was dropped."""
    from serving.servers.routers.admin import metrics as admin_metrics

    monkeypatch.setattr(admin_metrics, "_PERF_BREAKDOWN_MAX_GROUPS", 2)
    rows = [
        *[_row(f"busy-{i}", served_endpoint="ep-busy") for i in range(4)],
        *[_row(f"mid-{i}", served_endpoint="ep-mid") for i in range(2)],
        _row("quiet-0", served_endpoint="ep-quiet"),
    ]
    await _seed(db_logger.pool, rows)

    response = await _load_request_perf_breakdown(
        db_logger, days=7, user_id=None, session_id=None, model_id=None, request_type=None
    )

    assert response.truncated is True
    assert [g.endpoint_id for g in response.groups] == ["ep-busy", "ep-mid"]
    assert [g.request_count for g in response.groups] == [4, 2]


@pytest.mark.asyncio
async def test_summary_reconciles_with_the_list_views_decode_column(db_logger):
    """The panel's numbers and the table's per-row Decode column agree.

    Both surfaces are driven through HTTP here, so the handler's clamping, the
    per-filter cache and the response models are all in the path.
    """
    rows = _mixed_rows()
    await _seed(db_logger.pool, rows)

    app = FastAPI()
    app.state.services = AppServices(router=FixedRouter(), db_logger=db_logger)
    app.dependency_overrides[verify_admin_access] = lambda: "admin-1"
    app.include_router(admin.router)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        summary = await client.get("/admin/recent-requests/performance?days=7")
        listing = await client.get("/admin/recent-requests?days=7&limit=200")
    assert summary.status_code == 200, summary.text
    assert listing.status_code == 200, listing.text

    # Group the list view's own Decode values by served route and compare the
    # mean with the summary's.
    per_route: dict[str, list[float]] = {}
    for item in listing.json()["requests"]:
        row = next(r for r in rows if r["request_id"] == item["request_id"])
        if item["decode_throughput_tps"] is None:
            continue
        endpoint = row["served_endpoint_id"] or row["provider"]
        per_route.setdefault(endpoint, []).append(item["decode_throughput_tps"])

    assert per_route, "the list view reported no measurable decode throughput"
    groups = {g["endpoint_id"]: g for g in summary.json()["groups"]}
    for endpoint, values in per_route.items():
        group = groups[endpoint]
        assert group["decode_throughput_tps"]["count"] == len(values), endpoint
        assert group["decode_throughput_tps"]["mean"] == round(sum(values) / len(values), 2), (
            endpoint
        )


@pytest.mark.asyncio
async def test_filters_narrow_the_same_rows_as_the_list_view(db_logger):
    """The shared filter builder is applied to the aggregate, not just the list."""
    await _seed(db_logger.pool, [*_mixed_rows(), _row("other-user", user_id="user-2")])

    only_bob = await _load_request_perf_breakdown(
        db_logger, days=7, user_id="bob@example", session_id=None, model_id=None, request_type=None
    )
    assert [g.request_count for g in only_bob.groups] == [1]

    only_legacy = await _load_request_perf_breakdown(
        db_logger, days=7, user_id=None, session_id=None, model_id="LEGACY", request_type=None
    )
    assert {g.model_id for g in only_legacy.groups} == {"legacy-model"}

    wide = await _load_request_perf_breakdown(
        db_logger, days=90, user_id=None, session_id=None, model_id=None, request_type=None
    )
    local_wide = next(g for g in wide.groups if g.endpoint_id == "glm-4.6:local-12003")
    # The 40-day-old row is in range now.
    assert local_wide.request_count == 11


# ---------------------------------------------------------------------------
# /admin/recent-requests/performance/trend — bucketed over time
# ---------------------------------------------------------------------------


def _inside_hour_bucket(hours_back: int) -> datetime:
    """A timestamp in the middle of the hourly bucket *hours_back* hours ago.

    Buckets are floored to absolute epoch hours, so placing a row "5.5 hours
    ago" would straddle a boundary or not depending on the wall-clock minute the
    suite ran at. Anchoring to the boundary makes placement exact.
    """
    now = datetime.now(UTC)
    floor_hour = datetime.fromtimestamp(int(now.timestamp()) // 3600 * 3600, tz=UTC)
    return floor_hour - timedelta(hours=hours_back) + timedelta(minutes=30)


@pytest.mark.asyncio
async def test_trend_locates_a_regression_in_the_hour_it_happened(db_logger):
    """A slowdown confined to one hour shows up in that hour's bucket alone."""
    rows = []
    # Two healthy hours: TTFT 200/400 ms, 41 tokens over a 4 s decode window.
    for hours_back in (5, 4):
        rows += [
            _row(
                f"ok-{hours_back}-{i}",
                ttft=ttft,
                latency=ttft + 4000,
                completion=41,
                at=_inside_hour_bucket(hours_back),
            )
            for i, ttft in enumerate((200, 400))
        ]
    # Then one bad hour: first token an order of magnitude later, and half the
    # decode rate (21 tokens across the same 4 s).
    rows += [
        _row(
            f"bad-{i}",
            ttft=ttft,
            latency=ttft + 4000,
            completion=21,
            at=_inside_hour_bucket(2),
        )
        for i, ttft in enumerate((4000, 6000))
    ]
    await _seed(db_logger.pool, rows)

    response = await _load_request_perf_trend(
        db_logger, days=1, user_id=None, session_id=None, model_id=None, request_type=None
    )

    assert response.bucket_minutes == 60
    assert response.days == 1
    assert len(response.series) == 1
    series = response.series[0]
    assert (series.model_id, series.endpoint_id) == ("glm-4.6", "glm-4.6:local-12003")
    assert series.request_count == 6

    # The grid covers the whole window, evenly spaced and oldest first, so the
    # client can plot it without aligning anything itself.
    starts = [b.start_time for b in series.buckets]
    assert len(starts) == 25
    assert starts == sorted(starts)
    assert {(b - a).total_seconds() for a, b in itertools.pairwise(starts)} == {3600.0}

    populated = [b for b in series.buckets if b.request_count > 0]
    assert [b.request_count for b in populated] == [2, 2, 2]
    healthy_first, healthy_second, bad = populated
    for healthy in (healthy_first, healthy_second):
        assert healthy.ttft_ms_p50 == 300.0, healthy
        assert healthy.ttft_ms_p90 == 380.0, healthy
        assert healthy.decode_throughput_tps_p50 == 10.0, healthy
    # The regression stays in its own bucket instead of being averaged away.
    assert bad.ttft_ms_p50 == 5000.0
    assert bad.ttft_ms_p90 == 5800.0
    assert bad.decode_throughput_tps_p50 == 5.0


@pytest.mark.asyncio
async def test_trend_quiet_buckets_are_present_and_empty(db_logger):
    """A gap in traffic stays a gap rather than a line drawn across it."""
    await _seed(
        db_logger.pool,
        [_row("only-one", ttft=300, latency=4300, completion=41, at=_inside_hour_bucket(3))],
    )

    response = await _load_request_perf_trend(
        db_logger, days=1, user_id=None, session_id=None, model_id=None, request_type=None
    )
    buckets = response.series[0].buckets

    quiet = [b for b in buckets if b.request_count == 0]
    assert len(quiet) == len(buckets) - 1
    for bucket in quiet:
        assert bucket.ttft_ms_mean is None
        assert bucket.ttft_ms_p50 is None
        assert bucket.decode_throughput_tps_p50 is None


@pytest.mark.asyncio
async def test_trend_keeps_endpoints_apart_on_one_shared_axis(db_logger):
    """Two endpoints of a model stay separate series, busiest first."""
    rows = [
        *[
            _row(f"local-{i}", ttft=200, latency=4200, completion=41, at=_inside_hour_bucket(2))
            for i in range(3)
        ],
        *[
            _row(
                f"remote-{i}",
                served_endpoint="glm-4.6:zai-api",
                ttft=2000,
                latency=6000,
                completion=21,
                at=_inside_hour_bucket(2),
            )
            for i in range(2)
        ],
    ]
    await _seed(db_logger.pool, rows)

    response = await _load_request_perf_trend(
        db_logger, days=1, user_id=None, session_id=None, model_id=None, request_type=None
    )

    assert [(s.endpoint_id, s.request_count) for s in response.series] == [
        ("glm-4.6:local-12003", 3),
        ("glm-4.6:zai-api", 2),
    ]
    assert [b.start_time for b in response.series[0].buckets] == [
        b.start_time for b in response.series[1].buckets
    ]
    local_busy = next(b for b in response.series[0].buckets if b.request_count)
    remote_busy = next(b for b in response.series[1].buckets if b.request_count)
    assert local_busy.ttft_ms_p50 == 200.0
    assert remote_busy.ttft_ms_p50 == 2000.0
    assert remote_busy.decode_throughput_tps_p50 == 5.0


@pytest.mark.asyncio
async def test_trend_series_cap_reports_truncation(db_logger, monkeypatch):
    """Past the cap the busiest routes are kept and the drop is reported."""
    from serving.servers.routers.admin import metrics as admin_metrics

    monkeypatch.setattr(admin_metrics, "_PERF_TREND_MAX_SERIES", 2)
    rows = [
        *[
            _row(f"busy-{i}", served_endpoint="ep-busy", at=_inside_hour_bucket(2))
            for i in range(3)
        ],
        *[_row(f"mid-{i}", served_endpoint="ep-mid", at=_inside_hour_bucket(2)) for i in range(2)],
        _row("quiet-0", served_endpoint="ep-quiet", at=_inside_hour_bucket(2)),
    ]
    await _seed(db_logger.pool, rows)

    response = await _load_request_perf_trend(
        db_logger, days=1, user_id=None, session_id=None, model_id=None, request_type=None
    )

    assert response.truncated is True
    assert [s.endpoint_id for s in response.series] == ["ep-busy", "ep-mid"]


@pytest.mark.asyncio
async def test_trend_coarsens_the_bucket_for_a_longer_window(db_logger):
    """A week comes back as 6-hour buckets, not 168 hourly points."""
    await _seed(db_logger.pool, [_row("one", ttft=300, latency=4300, completion=41, age_days=2)])

    week = await _load_request_perf_trend(
        db_logger, days=7, user_id=None, session_id=None, model_id=None, request_type=None
    )

    assert week.bucket_minutes == 360
    assert len(week.series[0].buckets) == 29
    assert sum(b.request_count for b in week.series[0].buckets) == 1


@pytest.mark.asyncio
async def test_hours_window_drops_older_rows_and_buckets_finer(db_logger):
    """An hour's summary and trend count only that hour, in 5-minute buckets."""
    now = datetime.now(UTC)
    await _seed(
        db_logger.pool,
        [
            _row("recent", ttft=300, latency=4300, completion=41, at=now - timedelta(minutes=20)),
            _row("earlier", ttft=900, latency=4900, completion=41, at=now - timedelta(hours=3)),
        ],
    )
    filters = {"user_id": None, "session_id": None, "model_id": None, "request_type": None}

    hour = await _load_request_perf_breakdown(db_logger, days=1, hours=1, **filters)
    six = await _load_request_perf_breakdown(db_logger, days=1, hours=6, **filters)
    trend = await _load_request_perf_trend(db_logger, days=1, hours=1, **filters)

    assert hour.hours == 1
    assert [g.request_count for g in hour.groups] == [1]
    assert hour.groups[0].ttft_ms.p50 == 300
    assert [g.request_count for g in six.groups] == [2]
    assert trend.bucket_minutes == 5
    assert len(trend.series[0].buckets) == 13
    assert sum(b.request_count for b in trend.series[0].buckets) == 1


@pytest.mark.asyncio
async def test_trend_totals_reconcile_with_the_flat_summary(db_logger):
    """The trend and the summary above it describe the same rows."""
    await _seed(db_logger.pool, _mixed_rows())

    trend = await _load_request_perf_trend(
        db_logger, days=7, user_id=None, session_id=None, model_id=None, request_type=None
    )
    flat = await _load_request_perf_breakdown(
        db_logger, days=7, user_id=None, session_id=None, model_id=None, request_type=None
    )

    assert {(s.model_id, s.endpoint_id): s.request_count for s in trend.series} == {
        (g.model_id, g.endpoint_id): g.request_count for g in flat.groups
    }
    for series in trend.series:
        assert sum(b.request_count for b in series.buckets) == series.request_count, series


@pytest.mark.asyncio
async def test_trend_returns_a_named_route_even_below_the_cap(db_logger, monkeypatch):
    """Asking for one route returns it whether or not it is among the busiest.

    The summary lists far more routes than the trend caps at, and every one of
    them is selectable, so a quiet route must still be chartable.
    """
    from serving.servers.routers.admin import metrics as admin_metrics

    monkeypatch.setattr(admin_metrics, "_PERF_TREND_MAX_SERIES", 1)
    rows = [
        *[
            _row(f"busy-{i}", served_endpoint="ep-busy", at=_inside_hour_bucket(2))
            for i in range(5)
        ],
        _row("quiet-0", served_endpoint="ep-quiet", ttft=900, at=_inside_hour_bucket(2)),
    ]
    await _seed(db_logger.pool, rows)

    # Unselected: the cap keeps only the busiest, and says so.
    capped = await _load_request_perf_trend(
        db_logger, days=1, user_id=None, session_id=None, model_id=None, request_type=None
    )
    assert [s.endpoint_id for s in capped.series] == ["ep-busy"]
    assert capped.truncated is True

    # Selected: the quiet route comes back on its own.
    selected = await _load_request_perf_trend(
        db_logger,
        days=1,
        user_id=None,
        session_id=None,
        model_id=None,
        request_type=None,
        served_model="glm-4.6",
        served_endpoint="ep-quiet",
    )
    assert [s.endpoint_id for s in selected.series] == ["ep-quiet"]
    assert selected.series[0].request_count == 1
    busy_bucket = next(b for b in selected.series[0].buckets if b.request_count)
    assert busy_bucket.ttft_ms_p50 == 900.0


@pytest.mark.asyncio
async def test_trend_route_selection_distinguishes_models_sharing_an_endpoint(db_logger):
    """Two models can share an endpoint id; selecting one must not return both.

    Rows logged before ``served_endpoint_id`` existed fall back to the provider
    label, so ``openai`` can be the endpoint id of several models at once.
    """
    rows = [
        _row(
            "legacy-a",
            model="model-a",
            provider="openai",
            served_model=None,
            served_endpoint=None,
            ttft=300,
            latency=4300,
            at=_inside_hour_bucket(2),
        ),
        _row(
            "legacy-b",
            model="model-b",
            provider="openai",
            served_model=None,
            served_endpoint=None,
            ttft=1500,
            latency=5500,
            at=_inside_hour_bucket(2),
        ),
    ]
    await _seed(db_logger.pool, rows)

    selected = await _load_request_perf_trend(
        db_logger,
        days=1,
        user_id=None,
        session_id=None,
        model_id=None,
        request_type=None,
        served_model="model-b",
        served_endpoint="openai",
    )

    assert [(s.model_id, s.endpoint_id) for s in selected.series] == [("model-b", "openai")]
    busy = next(b for b in selected.series[0].buckets if b.request_count)
    # model-a's 300 ms would be the giveaway if the selector ignored the model.
    assert busy.ttft_ms_p50 == 1500.0
