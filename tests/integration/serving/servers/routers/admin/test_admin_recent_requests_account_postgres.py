"""Admin Recent Requests for one account (``account_id``) against PostgreSQL.

``tests/unit/serving/servers/routers/admin/test_admin_recent_requests_account.py``
pins the query text against a mocked connection; these run it over seeded
``api_logs`` rows. The account's id is matched exactly (unlike the substring
search, which also lists an account whose id merely contains it), its requests
come newest first with ties by cost, and the page is read through the account's
own rows of ``idx_api_logs_user_cost``: the plan the page's settings hold it to,
read from the statement the endpoint ran. The search finds an account by any of
its identifiers and reads only the rows of the accounts it names, and so does
the export of a search, once each.

Connection: the PostgreSQL test database from ``tests/fixtures/postgres.py``.
Rows are the test's own accounts', deleted after it.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request

from routing.routers import FixedRouter
from serving.servers.deps import AppServices, verify_admin_access
from serving.servers.routers import admin
from serving.servers.routers.admin import export, metrics as admin_metrics
from serving.storage import account_rows
from tests.fixtures import postgres
from tests.fixtures.audit import ADMIN_ACTOR

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator

    import asyncpg

pytestmark = [pytest.mark.integration, pytest.mark.dbtest, pytest.mark.asyncio]


class _RecordingConnection:
    """A pool connection that keeps each ``fetch`` statement and its arguments."""

    def __init__(self, conn: asyncpg.Connection, fetched: list[tuple[str, tuple[Any, ...]]]):
        self._conn = conn
        self._fetched = fetched

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    async def fetch(self, query: str, *args: Any) -> list[Any]:
        self._fetched.append((query, args))
        return await self._conn.fetch(query, *args)


class _RecordingPool:
    """The test pool, as the endpoint uses it, keeping the pages it reads."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool
        self.fetched: list[tuple[str, tuple[Any, ...]]] = []

    @contextlib.asynccontextmanager
    async def acquire(self) -> AsyncIterator[_RecordingConnection]:
        async with self._pool.acquire() as conn:
            yield _RecordingConnection(conn, self.fetched)


@pytest_asyncio.fixture
async def db() -> AsyncGenerator[tuple[asyncpg.Pool, list[str]], None]:
    pool = await postgres.create_pool(min_size=1, max_size=4)
    users: list[str] = []
    admin_metrics._RECENT_REQUESTS_COUNT_CACHE.clear()
    try:
        yield pool, users
    finally:
        admin_metrics._RECENT_REQUESTS_COUNT_CACHE.clear()
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM api_logs WHERE user_id = ANY($1::text[])", users)
            await conn.execute("DELETE FROM users WHERE id = ANY($1::text[])", users)
        await pool.close()


def _client(pool: Any) -> AsyncClient:
    app = FastAPI(title="Admin recent requests of one account (PostgreSQL)")
    app.state.services = AppServices(  # type: ignore[attr-defined]
        router=FixedRouter(), db_pools=SimpleNamespace(pool=pool)
    )
    app.dependency_overrides[verify_admin_access] = lambda: "admin-1"
    app.include_router(admin.router)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _requests(
    pool: asyncpg.Pool, user: str, made: list[tuple[str, timedelta, float]], *, status: int = 200
) -> None:
    """*made* requests of *user*: each its id suffix, how long ago, and its cost."""
    now = datetime.now(UTC)
    async with pool.acquire() as conn:
        await conn.executemany(
            "INSERT INTO api_logs (request_id, model_id, provider, user_id, timestamp, "
            "cost_usd, status_code) VALUES ($1, 'm', 'p', $2, $3, $4, $5)",
            [(f"{user}-{suffix}", user, now - ago, cost, status) for suffix, ago, cost in made],
        )


async def _account(pool: asyncpg.Pool, user: str, **columns: str) -> None:
    names = ["id", *columns]
    async with pool.acquire() as conn:
        await conn.execute(
            f"INSERT INTO users ({', '.join(names)}) "
            f"VALUES ({', '.join(f'${i}' for i in range(1, len(names) + 1))})",
            user,
            *columns.values(),
        )


async def _listed(pool: Any, query: str) -> dict[str, Any]:
    async with _client(pool) as http:
        resp = await http.get(f"/admin/recent-requests?{query}")
    assert resp.status_code == 200, resp.text
    return resp.json()


def _log_scans(node: dict[str, Any]) -> list[dict[str, Any]]:
    """The scans of ``api_logs`` in a plan."""
    own = [node] if node.get("Relation Name") == "api_logs" else []
    return own + [scan for child in node.get("Plans", ()) for scan in _log_scans(child)]


def _rows_read(scan: dict[str, Any]) -> int:
    """The rows a scan read: those it returned and those its filter dropped."""
    return scan["Actual Loops"] * (scan["Actual Rows"] + scan.get("Rows Removed by Filter", 0))


async def _log_rows_read(pool: asyncpg.Pool) -> int:
    """The rows of ``api_logs`` read so far, on a pool of one connection."""
    async with pool.acquire() as conn:
        await conn.execute("SELECT pg_stat_force_next_flush()")
        return await conn.fetchval(
            "SELECT seq_tup_read + idx_tup_fetch FROM pg_stat_user_tables "
            "WHERE relname = 'api_logs'"
        )


async def test_an_account_lists_its_own_requests_newest_first(db):
    pool, users = db
    account = f"u-acct-{uuid.uuid4().hex[:10]}"
    # Another account whose id contains the first's: the search lists both.
    longer = f"{account}0"
    users += [account, longer]
    await _account(pool, account)
    await _account(pool, longer)
    # "cheap" and "dear" share one timestamp (one ``now``), so the cost decides.
    await _requests(
        pool,
        account,
        [
            ("older", timedelta(minutes=9), 0.5),
            ("cheap", timedelta(minutes=2), 0.1),
            ("dear", timedelta(minutes=2), 0.3),
            ("newest", timedelta(minutes=1), 0.0),
        ],
    )
    await _requests(pool, longer, [("other", timedelta(seconds=30), 1.0)])

    body = await _listed(pool, f"account_id={account}")

    assert [r["request_id"] for r in body["requests"]] == [
        f"{account}-{suffix}" for suffix in ("newest", "dear", "cheap", "older")
    ]
    assert (body["total"], body["total_exact"], body["has_more"]) == (4, True, False)

    searched = await _listed(pool, f"user_id={account}")
    assert {r["user_id"] for r in searched["requests"]} == {account, longer}


async def test_a_search_finds_an_account_by_any_identifier_it_shows(db):
    pool, users = db
    tag = uuid.uuid4().hex[:10]
    named, other, gone = f"u-named-{tag}", f"u-other-{tag}", f"u-gone-{tag}"
    users += [named, other, gone]
    await _account(
        pool,
        named,
        user_name=f"Ada_{tag}",
        email=f"ada-{tag}@example.com",
        login_name=f"root-{tag}",
    )
    await _account(pool, other, user_name=f"AdaX{tag}")
    # An id in the log that has no account: the whole id finds its requests.
    for user in (named, other, gone):
        await _requests(pool, user, [("r", timedelta(minutes=1), 0.1)])

    async def found(term: str) -> tuple[set[str], int]:
        body = await _listed(pool, f"user_id={term}")
        return {r["user_id"] for r in body["requests"]}, body["total"]

    # An underscore is a character of the name, not a wildcard; case is ignored.
    for term in (f"named-{tag}", f"ADA_{tag}", f"ada-{tag}@", f"root-{tag}"):
        assert await found(term) == ({named}, 1), term
    assert await found(tag) == ({named, other}, 2)
    assert await found(gone) == ({gone}, 1)
    assert await found(f"nobody-{tag}") == (set(), 0)


async def test_a_search_reads_only_the_requests_of_the_accounts_it_names(db):
    """However many requests the others made: by the index on the account's rows."""
    pool, users = db
    tag = uuid.uuid4().hex[:10]
    quiet, busy = f"u-quiet-{tag}", f"u-busy-{tag}"
    users += [quiet, busy]
    await _account(pool, quiet, email=f"quiet-{tag}@example.com")
    await _account(pool, busy)
    await _requests(pool, quiet, [("only", timedelta(minutes=3), 0.1)])
    await _requests(pool, busy, [(f"r{i}", timedelta(seconds=i), 0.1) for i in range(5000)])
    async with pool.acquire() as conn:
        await conn.execute("ANALYZE api_logs")
    recording = _RecordingPool(pool)

    body = await _listed(recording, f"user_id=quiet-{tag}@")
    assert [r["request_id"] for r in body["requests"]] == [f"{quiet}-only"]

    page_sql, args = recording.fetched[-1]
    async with pool.acquire() as conn:
        plan = await conn.fetchval(f"EXPLAIN (ANALYZE, FORMAT JSON) {page_sql}", *args)
    assert sum(_rows_read(scan) for scan in _log_scans(json.loads(plan)[0]["Plan"])) <= 2


async def test_wider_searches_before_it_do_not_change_what_a_search_reads(db):
    """After five runs on a connection, PostgreSQL may plan a statement for any
    accounts. Where each has many requests, as here, that plan reads them all."""
    _, users = db
    tag = uuid.uuid4().hex[:10]
    quiet, others = f"u-quiet-{tag}", [f"u-other-{tag}-{i}" for i in range(20)]
    users += [quiet, *others]
    pool = await postgres.create_pool(min_size=1, max_size=1)
    narrowed = {"days": 7, "session_id": None, "model_id": None, "request_type": None}
    views = {
        "list": lambda term: _listed(pool, f"user_id={term}&refresh=true"),
        "performance": lambda term: admin_metrics._load_request_perf_breakdown(
            pool, user_id=term, **narrowed
        ),
        "trend": lambda term: admin_metrics._load_request_perf_trend(
            pool, user_id=term, **narrowed
        ),
        "offloads": lambda term: admin_metrics._load_request_offloads(
            pool, user_id=term, **narrowed
        ),
    }
    read = {}
    try:
        for user in (quiet, *others):
            await _account(pool, user)
        await _requests(pool, quiet, [("only", timedelta(minutes=3), 0.1)])
        async with pool.acquire() as conn:
            # In the order they were made, as a log holds them.
            await conn.execute(
                "INSERT INTO api_logs (request_id, model_id, provider, user_id, timestamp) "
                "SELECT account || '-' || i, 'm', 'p', account, NOW() - i * interval '1 minute' "
                "FROM unnest($1::text[]) AS account, generate_series(1, 500) AS i ORDER BY i DESC",
                others,
            )
            await conn.execute("ANALYZE api_logs")

        for name, view in views.items():
            for _ in range(5):
                await view(tag)
            before = await _log_rows_read(pool)
            await view(quiet)
            read[name] = await _log_rows_read(pool) - before
    finally:
        await pool.close()

    # Its one request, for the page and for the count, and a row the planner may look up.
    assert max(read.values()) < 10, read


async def test_an_export_reads_the_requests_of_a_search_once_however_many_pages(db):
    """One statement reads every page. Planned for any ids, as PostgreSQL would do
    after a few pages, it expects an account to have few requests, as most here do,
    and each further page read all requests that were left."""
    _, users = db
    tag = uuid.uuid4().hex[:10]
    busy, others = f"u-busy-{tag}", [f"u-other-{tag}-{i}" for i in range(2000)]
    users += [busy, *others]
    pool = await postgres.create_pool(min_size=1, max_size=1)
    now = datetime.now(UTC)
    try:
        async with pool.acquire() as conn:
            await conn.executemany(
                "INSERT INTO api_logs (request_id, model_id, provider, user_id, timestamp) "
                "VALUES ($1 || '-' || $2::int, 'm', 'p', $1, $3)",
                [(busy, i, now - timedelta(seconds=i)) for i in range(8000)]
                + [(other, i, now - timedelta(seconds=i)) for i, other in enumerate(others)],
            )
            await conn.execute("ANALYZE api_logs")
        before = await _log_rows_read(pool)

        response = await export._export_response(
            Request({"type": "http", "method": "GET", "path": "/admin/export/requests"}),
            export.ExportFilters(start_time=now - timedelta(days=1), end_time=now, user_id=busy),
            actor=ADMIN_ACTOR,
            pool=pool,
            op_store=AsyncMock(),
            via="direct",
        )
        body = "".join([chunk async for chunk in response.body_iterator])

        exported = [json.loads(line)["request_id"] for line in body.splitlines()]
        assert exported == [f"{busy}-{i}" for i in range(8000)]
        assert await _log_rows_read(pool) - before < 2 * len(exported)
    finally:
        await pool.close()


async def test_a_filter_beside_the_account_lists_its_matching_requests(db):
    """Left to the planner (no forced order), and still only the account's rows."""
    pool, users = db
    account = f"u-acct-{uuid.uuid4().hex[:10]}"
    longer = f"{account}0"
    users += [account, longer]
    await _requests(pool, account, [("ok", timedelta(minutes=1), 0.1)])
    await _requests(
        pool,
        account,
        [("failed-new", timedelta(minutes=2), 0.0), ("failed-old", timedelta(minutes=5), 0.0)],
        status=502,
    )
    await _requests(pool, longer, [("other", timedelta(minutes=3), 0.0)], status=502)

    body = await _listed(pool, f"account_id={account}&outcome=errors")

    assert [r["request_id"] for r in body["requests"]] == [
        f"{account}-failed-new",
        f"{account}-failed-old",
    ]
    assert (body["total"], body["total_exact"]) == (2, True)


async def test_the_page_is_read_through_the_accounts_own_rows(db):
    """Whatever the planner estimates for the account: here it has no statistics."""
    pool, users = db
    account = f"u-acct-{uuid.uuid4().hex[:10]}"
    users.append(account)
    await _requests(pool, account, [(f"r{i}", timedelta(minutes=i), 0.1) for i in range(1, 31)])
    recording = _RecordingPool(pool)

    body = await _listed(recording, f"account_id={account}&limit=10")
    assert len(body["requests"]) == 10

    ((page_sql, args),) = recording.fetched
    async with pool.acquire() as conn, conn.transaction(readonly=True):
        await conn.execute(account_rows.NEWEST_FIRST_READ_SETTINGS)
        plan = await conn.fetchval(f"EXPLAIN (ANALYZE, FORMAT JSON) {page_sql}", *args)

    (scan,) = _log_scans(json.loads(plan)[0]["Plan"])
    assert scan.get("Index Name") == "idx_api_logs_user_cost"
    # The page and the row past it that says whether another page exists.
    assert scan["Actual Rows"] <= 11
