"""Active hours against PostgreSQL: rows counted by the local clock hour they fall in.

``user_active_hours.fetch_active_hours`` groups an account's ``api_logs`` rows
by the clock hour of a time zone; these place rows at known instants and hold
the weekday cells, the active hours and the active days to what those instants
are on the named clock: across a day boundary that UTC and the zone disagree
on, across the end of summer time (a local hour that happens twice), at the
window's edges, and beside another account's rows.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio

from serving.storage import user_active_hours
from serving.storage.postgres_log import PostgresLogStore
from tests.fixtures import migrations as mig, postgres

pytestmark = [pytest.mark.integration, pytest.mark.dbtest, pytest.mark.asyncio]

#: The window ends here; a 30-day window starts on 1 November 2026, 12:00 UTC.
NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)


@pytest_asyncio.fixture
async def db():
    """An isolated schema with the log tables, as the migrations leave them."""
    schema = "user_active_hours_" + uuid.uuid4().hex
    admin = await postgres.connect()
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    pool = await postgres.create_pool(
        min_size=1, max_size=4, server_settings={"search_path": schema}
    )
    try:
        async with pool.acquire() as conn:
            for table in ("users", "api_keys"):
                await conn.execute(f"CREATE TABLE {table} (LIKE public.{table} INCLUDING ALL)")
            await mig.ensure_api_logs_tables(conn)
        yield pool
    finally:
        await pool.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


async def _log(pool, user_id: str, *instants: datetime) -> None:
    async with pool.acquire() as conn:
        await conn.executemany(
            "INSERT INTO api_logs (request_id, model_id, provider, user_id, timestamp) "
            "VALUES ($1, 'm', 'p', $2, $3)",
            [(uuid.uuid4().hex, user_id, at) for at in instants],
        )


def _utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


async def _seed(pool) -> None:
    await _log(
        pool,
        "u1",
        # Before the window: not counted.
        _utc(2026, 11, 1, 11, 59),
        _utc(2026, 11, 1, 12, 0),  # Sun 12:00 UTC, 07:00 EST: the window's first instant.
        # Wednesday 25 November, 03:30 and 03:45 UTC: Tuesday 22:30 and 22:45 in New York.
        _utc(2026, 11, 25, 3, 30),
        _utc(2026, 11, 25, 3, 45),
        # Wednesday 25 November, 14:05 UTC: 09:05 in New York.
        _utc(2026, 11, 25, 14, 5),
        # The window's end: not counted.
        NOW,
    )
    await _log(pool, "someone-else", _utc(2026, 11, 25, 14, 10))


async def test_the_hours_are_those_of_utc_by_default(db):
    await _seed(db)

    async with db.acquire() as conn:
        hours = await user_active_hours.fetch_active_hours(conn, "u1", 30, now=NOW)

    assert (hours["start"], hours["end"], hours["timezone"]) == (
        NOW - timedelta(days=30),
        NOW,
        "UTC",
    )
    assert hours["requests"] == 4
    assert hours["active_hours"] == 3
    assert hours["active_days"] == 2
    assert hours["cells"] == [
        {"weekday": 2, "hour": 3, "requests": 2, "active_hours": 1},
        {"weekday": 2, "hour": 14, "requests": 1, "active_hours": 1},
        {"weekday": 6, "hour": 12, "requests": 1, "active_hours": 1},
    ]


async def test_the_hours_follow_the_named_clock(db):
    await _seed(db)

    async with db.acquire() as conn:
        hours = await user_active_hours.fetch_active_hours(
            conn, "u1", 30, "America/New_York", now=NOW
        )

    assert hours["timezone"] == "America/New_York"
    assert hours["requests"] == 4
    assert hours["active_hours"] == 3
    # Sunday 1 November (07:00 EST), Tuesday 24 November (22:00 EST) and
    # Wednesday 25 November (09:00 EST): three local dates where UTC has two.
    assert hours["active_days"] == 3
    assert hours["cells"] == [
        {"weekday": 1, "hour": 22, "requests": 2, "active_hours": 1},
        {"weekday": 2, "hour": 9, "requests": 1, "active_hours": 1},
        {"weekday": 6, "hour": 7, "requests": 1, "active_hours": 1},
    ]


async def test_the_repeated_hour_at_the_end_of_summer_time_counts_once(db):
    # On 1 November 2026 New York's clocks go back from 02:00 EDT (06:00 UTC)
    # to 01:00 EST: 05:20 UTC is 01:20 EDT and 06:20 UTC is 01:20 EST.
    await _log(db, "u1", _utc(2026, 11, 1, 5, 20), _utc(2026, 11, 1, 6, 20))

    async with db.acquire() as conn:
        hours = await user_active_hours.fetch_active_hours(
            conn, "u1", 7, "America/New_York", now=_utc(2026, 11, 2)
        )

    assert hours["cells"] == [{"weekday": 6, "hour": 1, "requests": 2, "active_hours": 1}]
    assert hours["active_hours"] == 1


async def test_a_zone_the_database_does_not_know_is_counted_in_utc(db):
    await _seed(db)

    async with db.acquire() as conn:
        hours = await user_active_hours.fetch_active_hours(conn, "u1", 30, "Mars/Olympus", now=NOW)
        assert await conn.fetchval("SELECT 1") == 1

    assert hours["timezone"] == "UTC"
    assert hours["requests"] == 4


async def test_an_account_without_requests_has_zeros(db):
    await _seed(db)

    async with db.acquire() as conn:
        hours = await user_active_hours.fetch_active_hours(conn, "nobody", 30, now=NOW)

    assert (hours["requests"], hours["active_hours"], hours["active_days"]) == (0, 0, 0)
    assert hours["cells"] == []


async def test_a_read_stopped_at_its_timeout_answers_without_figures(db, monkeypatch):
    monkeypatch.setattr(user_active_hours, "_READ_SETTINGS", "SET LOCAL statement_timeout = '50ms'")
    monkeypatch.setattr(
        user_active_hours,
        "ACTIVE_HOURS_SQL",
        "SELECT now() AS hour, 1 AS requests "
        "FROM (SELECT $1::text, $2::timestamptz, $3::timestamptz, $4::text, pg_sleep(5)) p",
    )

    async with db.acquire() as conn:
        hours = await user_active_hours.fetch_active_hours(conn, "u1", 30, now=NOW)
        assert await conn.fetchval("SELECT 1") == 1

    assert hours["timezone"] == "UTC"
    assert hours["cells"] is None
    assert hours["active_hours"] is None


async def test_the_store_reads_the_hours_and_keeps_them_a_minute(db):
    await _log(db, "u1", datetime.now(UTC) - timedelta(hours=2))
    store = PostgresLogStore(db, fence_secret=postgres.FENCE_SECRET)

    first = await store.get_user_active_hours("u1", 7, "Europe/Paris")
    assert first["requests"] == 1

    await _log(db, "u1", datetime.now(UTC) - timedelta(hours=1))
    # Within the TTL, the same answer ...
    assert (await store.get_user_active_hours("u1", 7, "Europe/Paris"))["requests"] == 1
    # ... another time zone or period is read afresh ...
    assert (await store.get_user_active_hours("u1", 7, "UTC"))["requests"] == 2
    assert (await store.get_user_active_hours("u1", 30, "Europe/Paris"))["requests"] == 2
    # ... and a caller's change to its answer is its own.
    first["cells"].clear()
    assert (await store.get_user_active_hours("u1", 7, "Europe/Paris"))["cells"]
