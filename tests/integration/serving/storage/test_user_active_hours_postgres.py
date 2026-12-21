"""Active hours against PostgreSQL: rows counted by the local clock hour they fall in.

``user_active_hours.fetch_active_hours`` groups an account's ``api_logs`` rows
by the clock hour of a time zone; these place rows at known instants and hold
the weekday cells, the active hours and the active days to what those instants
are on the named clock: across a day boundary that UTC and the zone disagree
on, across the end of summer time (a local hour that happens twice), at the
window's edges (local midnight), and beside another account's rows. An account
active every day never shows more active days than the window has dates, nor
more active hours than ``window_hours``, also in a zone with a part-hour offset.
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

#: The window ends here: Tuesday 1 December 2026, 12:00 UTC, 07:00 in New York.
#: A 30-day window starts on Monday 2 November at midnight: 00:00 UTC in UTC,
#: 05:00 UTC in New York.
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
        # Before the window, in UTC and in New York.
        _utc(2026, 11, 1, 23, 59),
        # Monday 2 November, 00:00 UTC: the UTC window's first instant, and
        # Sunday 19:00 in New York, before that window.
        _utc(2026, 11, 2, 0, 0),
        # Monday 2 November, 05:00 UTC: midnight in New York, its window's first instant.
        _utc(2026, 11, 2, 5, 0),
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

    assert (hours["start"], hours["end"], hours["timezone"]) == (_utc(2026, 11, 2), NOW, "UTC")
    assert hours["window_hours"] == 29 * 24 + 12
    assert hours["requests"] == 5
    assert hours["active_hours"] == 4
    assert hours["active_days"] == 2
    assert hours["cells"] == [
        {"weekday": 0, "hour": 0, "requests": 1, "active_hours": 1},
        {"weekday": 0, "hour": 5, "requests": 1, "active_hours": 1},
        {"weekday": 2, "hour": 3, "requests": 2, "active_hours": 1},
        {"weekday": 2, "hour": 14, "requests": 1, "active_hours": 1},
    ]


async def test_the_hours_follow_the_named_clock(db):
    await _seed(db)

    async with db.acquire() as conn:
        hours = await user_active_hours.fetch_active_hours(
            conn, "u1", 30, "America/New_York", now=NOW
        )

    assert hours["timezone"] == "America/New_York"
    # Midnight in New York, standard time by then.
    assert hours["start"] == _utc(2026, 11, 2, 5)
    assert hours["window_hours"] == 29 * 24 + 7
    assert hours["requests"] == 4
    assert hours["active_hours"] == 3
    # Monday 2 November (00:00 EST), Tuesday 24 November (22:00 EST) and
    # Wednesday 25 November (09:00 EST).
    assert hours["active_days"] == 3
    assert hours["cells"] == [
        {"weekday": 0, "hour": 0, "requests": 1, "active_hours": 1},
        {"weekday": 1, "hour": 22, "requests": 2, "active_hours": 1},
        {"weekday": 2, "hour": 9, "requests": 1, "active_hours": 1},
    ]


@pytest.mark.parametrize("timezone", ["UTC", "America/New_York", "Asia/Kolkata", "Australia/Eucla"])
@pytest.mark.parametrize("days", sorted(user_active_hours.PERIOD_DAYS.values()))
async def test_an_account_active_every_hour_fills_the_window_and_no_more(db, days, timezone):
    """Never more active days than dates, nor more active hours than ``window_hours``."""
    # A request every ten minutes for longer than the window, ending just
    # before a "now" in the middle of an hour: every clock hour of the window
    # has one, in a zone with a part-hour offset (Kolkata +5:30, Eucla +8:45)
    # too.
    now = _utc(2026, 12, 1, 12, 47)
    first = now - timedelta(days=days + 2)
    await _log(
        db,
        "busy",
        *(first + timedelta(minutes=10 * n) for n in range((days + 2) * 144)),
    )

    async with db.acquire() as conn:
        hours = await user_active_hours.fetch_active_hours(conn, "busy", days, timezone, now=now)

    assert hours["timezone"] == timezone
    assert hours["active_days"] == days
    # Where summer time ended in the window (New York on 1 November, inside the
    # 90 days), the repeated local hour counts once: one fewer than the hours
    # that passed.
    summer_time_ended = timezone == "America/New_York" and hours["start"] < _utc(2026, 11, 1, 6)
    assert hours["active_hours"] == hours["window_hours"] - summer_time_ended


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


@pytest.mark.parametrize("timezone", ["GMT", "utc"])
async def test_single_word_zones_are_used(db, timezone):
    await _seed(db)

    async with db.acquire() as conn:
        hours = await user_active_hours.fetch_active_hours(conn, "u1", 30, timezone, now=NOW)

    assert hours["timezone"] == timezone
    assert hours["requests"] > 0


@pytest.mark.parametrize(
    "timezone, zone",
    [
        ("Asia/Calcutta", "Asia/Kolkata"),
        ("Asia/Saigon", "Asia/Ho_Chi_Minh"),
        ("Europe/Kiev", "Europe/Kyiv"),
        ("US/Eastern", "America/New_York"),
    ],
)
async def test_a_link_browsers_report_is_counted_in_its_zone(db, timezone, zone):
    """Names ICU still reports, which time zone files without the links refuse (#2106)."""
    await _seed(db)

    async with db.acquire() as conn:
        hours = await user_active_hours.fetch_active_hours(conn, "u1", 30, timezone, now=NOW)
        in_zone = await user_active_hours.fetch_active_hours(conn, "u1", 30, zone, now=NOW)

    assert hours["timezone"] == zone
    assert hours == in_zone


@pytest.mark.parametrize("user_id, requests", [("u1", 5), ("nobody", 0)])
async def test_a_zone_the_database_does_not_know_is_counted_in_utc(db, user_id, requests):
    """Also for an account without rows, whose read would never convert a time."""
    await _seed(db)

    async with db.acquire() as conn:
        hours = await user_active_hours.fetch_active_hours(
            conn, user_id, 30, "Mars/Olympus", now=NOW
        )
        assert await conn.fetchval("SELECT 1") == 1

    assert hours["timezone"] == "UTC"
    assert hours["start"] == _utc(2026, 11, 2)
    assert hours["requests"] == requests


@pytest.mark.parametrize("timezone", ["EST5EDT", "+5", "UTC+3"])
async def test_posix_strings_are_counted_in_utc(db, timezone):
    await _seed(db)

    async with db.acquire() as conn:
        hours = await user_active_hours.fetch_active_hours(conn, "u1", 30, timezone, now=NOW)

    assert hours["timezone"] == "UTC"
    assert hours["requests"] == 5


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
    assert (hours["start"], hours["window_hours"]) == (_utc(2026, 11, 2), 29 * 24 + 12)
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
    # ... a zone it cannot use is answered from UTC's entry ...
    assert await store.get_user_active_hours(
        "u1", 7, "EST5EDT"
    ) == await store.get_user_active_hours("u1", 7, "UTC")
    # ... and a caller's change to its answer is its own.
    first["cells"].clear()
    assert (await store.get_user_active_hours("u1", 7, "Europe/Paris"))["cells"]
