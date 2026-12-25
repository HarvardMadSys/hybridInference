"""The purge of ended sessions' rows against PostgreSQL, in a schema of its own."""

from __future__ import annotations

import logging
import uuid

import pytest
import pytest_asyncio
from starlette.requests import Request

from serving.auth.browser_sessions import hash_refresh_token, resolve_browser_session
from serving.auth.cookies import session_cookie_name
from serving.storage import session_retention
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import postgres

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def pool():
    """A pool whose session tables are copies of the real tables' shapes, and empty."""
    schema = "session_retention_" + uuid.uuid4().hex
    admin = await postgres.connect()
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    pool = await postgres.create_pool(
        min_size=1, max_size=2, server_settings={"search_path": schema}
    )
    try:
        async with pool.acquire() as conn:
            for table in ("auth_sessions", "browser_sessions", "browser_session_accounts", "users"):
                await conn.execute(f"CREATE TABLE {table} (LIKE public.{table} INCLUDING ALL)")
        yield pool
    finally:
        await pool.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


# (id, expires in, revoked, last used, created): intervals relative to NOW().
_SESSIONS = [
    ("live", "30 days", False, "-1 hour", "-3 days"),
    ("live-null-revoked", "30 days", None, None, "-3 days"),
    ("expired-long-ago", "-2 days", False, "-9 days", "-10 days"),
    ("expired-just-now", "-1 hour", False, "-2 hours", "-10 days"),
    ("revoked-long-ago", "20 days", True, "-2 days", "-3 days"),
    ("revoked-just-now", "20 days", True, "-1 hour", "-3 days"),
    ("revoked-never-used", "20 days", True, None, "-2 days"),
    ("revoked-new", "20 days", True, None, "-1 hour"),
]
# The same cases for browsers, whose ``revoked`` is never NULL.
_BROWSERS = [session for session in _SESSIONS if session[2] is not None]


async def _seed(pool) -> None:
    async with pool.acquire() as conn:
        for sid, expires, revoked, used, created in _SESSIONS:
            await conn.execute(
                "INSERT INTO auth_sessions "
                "(id, user_id, refresh_token_hash, sid, expires_at, revoked, last_used_at, "
                "created_at) VALUES ($1, 'u-ret', 'hash-' || $1, $1, NOW() + $2::text::interval, "
                "$3, NOW() + $4::text::interval, NOW() + $5::text::interval)",
                sid,
                expires,
                revoked,
                used,
                created,
            )


async def _seed_browsers(pool) -> None:
    """One browser per case, its id also its cookie's value, with two accounts signed in."""
    async with pool.acquire() as conn:
        for bid, expires, revoked, used, created in _BROWSERS:
            await conn.execute(
                "INSERT INTO browser_sessions "
                "(id, secret_hash, expires_at, revoked, last_used_at, created_at) "
                "VALUES ($1, $2, NOW() + $3::text::interval, $4, NOW() + $5::text::interval, "
                "NOW() + $6::text::interval)",
                bid,
                hash_refresh_token(bid),
                expires,
                revoked,
                used,
                created,
            )
            await conn.executemany(
                "INSERT INTO browser_session_accounts "
                "(browser_session_id, user_id, auth_session_id) VALUES ($1, $2, $3)",
                [(bid, user, f"{bid}-{user}") for user in ("u-ret", "u-two")],
            )


async def _left(pool, table: str = "auth_sessions") -> set[str]:
    async with pool.acquire() as conn:
        return {r["id"] for r in await conn.fetch(f"SELECT id FROM {table}")}


async def test_only_sessions_that_ended_over_a_day_ago_go(pool):
    await _seed(pool)

    assert await session_retention.purge_ended(pool) == 3

    assert await _left(pool) == {
        "live",
        "live-null-revoked",
        "expired-just-now",
        "revoked-just-now",
        "revoked-new",
    }


async def test_a_backlog_goes_in_bounded_statements_over_runs(pool):
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO auth_sessions (id, user_id, refresh_token_hash, sid, expires_at) "
            "SELECT 'old-' || g, 'u-ret', 'hash-old-' || g, 's-' || g, "
            "NOW() - INTERVAL '3 days' FROM generate_series(1, 25) AS g"
        )

    assert await session_retention.purge_ended(pool, batch=10, max_batches=2) == 20
    assert len(await _left(pool)) == 5
    assert await session_retention.purge_ended(pool, batch=10, max_batches=2) == 5
    assert await _left(pool) == set()


async def test_a_purged_session_reads_as_ended(pool):
    """What the purge removes was already not live: the answer does not change."""
    await _seed(pool)
    store = PostgresOperationalStore(pool)
    before = {sid: await store.session_is_live("u-ret", sid) for sid, *_ in _SESSIONS}

    await session_retention.purge_ended(pool)

    after = {sid: await store.session_is_live("u-ret", sid) for sid, *_ in _SESSIONS}
    assert after == before
    assert {sid for sid, live in after.items() if live} == {"live", "live-null-revoked"}


async def test_ended_browsers_go_with_the_accounts_they_list(pool):
    await _seed_browsers(pool)

    assert await session_retention.purge_ended_browsers(pool) == 3

    left = {"live", "expired-just-now", "revoked-just-now", "revoked-new"}
    assert await _left(pool, "browser_sessions") == left
    async with pool.acquire() as conn:
        accounts = await conn.fetch(
            "SELECT browser_session_id, user_id FROM browser_session_accounts"
        )
    assert {tuple(row) for row in accounts} == {
        (browser, user) for browser in left for user in ("u-ret", "u-two")
    }


async def test_a_backlog_of_browsers_goes_in_bounded_statements_too(pool):
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO browser_sessions (id, secret_hash, expires_at) "
            "SELECT 'old-' || g, 'hash-old-' || g, NOW() - INTERVAL '3 days' "
            "FROM generate_series(1, 25) AS g"
        )

    assert await session_retention.purge_ended_browsers(pool, batch=10, max_batches=2) == 20
    assert len(await _left(pool, "browser_sessions")) == 5
    assert await session_retention.purge_ended_browsers(pool, batch=10, max_batches=2) == 5
    assert await _left(pool, "browser_sessions") == set()


async def test_a_purged_browser_reads_as_signed_out(pool):
    """The cookies the purge forgets named no session already: the answer does not change."""
    await _seed_browsers(pool)
    store = PostgresOperationalStore(pool)

    async def signed_in() -> set[str]:
        found = set()
        for bid, *_ in _BROWSERS:
            cookie = f"{session_cookie_name()}={bid}".encode()
            request = Request({"type": "http", "headers": [(b"cookie", cookie)]})
            if await resolve_browser_session(store, request) is not None:
                found.add(bid)
        return found

    before = await signed_in()

    await session_retention.purge_ended_browsers(pool)

    assert await signed_in() == before == {"live"}


async def test_the_hourly_job_purges_sessions_and_browsers(pool, caplog):
    await _seed(pool)
    await _seed_browsers(pool)

    with caplog.at_level(logging.INFO):
        await session_retention.retention_job(pool)

    ended = {"expired-long-ago", "revoked-long-ago", "revoked-never-used"}
    assert await _left(pool) == {sid for sid, *_ in _SESSIONS} - ended
    assert await _left(pool, "browser_sessions") == {bid for bid, *_ in _BROWSERS} - ended
    assert "purged=3 browsers=3" in caplog.text
