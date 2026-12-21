"""Admin Recent Requests for one account (``account_id``) against PostgreSQL.

``tests/unit/serving/servers/routers/admin/test_admin_recent_requests_account.py``
pins the query text against a mocked connection; these run it over seeded
``api_logs`` rows. The account's id is matched exactly (unlike the substring
search, which also lists an account whose id merely contains it), its requests
come newest first with ties by cost, and the page is read through the account's
own rows of ``idx_api_logs_user_cost``: the plan the page's settings hold it to,
read from the statement the endpoint ran.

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

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.servers.deps import AppServices, verify_admin_access
from serving.servers.routers import admin
from serving.servers.routers.admin import metrics as admin_metrics
from serving.storage import account_rows
from tests.fixtures import postgres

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
        await pool.close()


def _client(pool: Any) -> AsyncClient:
    app = FastAPI(title="Admin recent requests of one account (PostgreSQL)")
    app.state.services = AppServices(  # type: ignore[attr-defined]
        router=FixedRouter(), db_logger=SimpleNamespace(pool=pool)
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


async def _listed(pool: Any, query: str) -> dict[str, Any]:
    async with _client(pool) as http:
        resp = await http.get(f"/admin/recent-requests?{query}")
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_an_account_lists_its_own_requests_newest_first(db):
    pool, users = db
    account = f"u-acct-{uuid.uuid4().hex[:10]}"
    # Another account whose id contains the first's: the search lists both.
    longer = f"{account}0"
    users += [account, longer]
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

    def scans(node: dict[str, Any]):
        if node.get("Relation Name") == "api_logs":
            yield node
        for child in node.get("Plans", ()):
            yield from scans(child)

    (scan,) = scans(json.loads(plan)[0]["Plan"])
    assert scan.get("Index Name") == "idx_api_logs_user_cost"
    # The page and the row past it that says whether another page exists.
    assert scan["Actual Rows"] <= 11
