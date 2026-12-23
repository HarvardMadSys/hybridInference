"""The admin Users list's spend, read through the rollup, equals the sums it replaced.

``list_users`` summed each user's ``api_logs`` costs straight off the table:
today's and this month's for every page, and over every filtered user to sort
by spend today, this month or all time, or to filter by this month's. ``cost_amount`` is in no index, so each
row summed was read from the table: every row of the month for each page, and
the whole log for an all-time sort. The spend now comes from the days the daily
rollup stored plus the rest counted live
(``serving.storage.user_usage_rollup.cost_windows_sql``). These run the real
SQL and hold it to the queries it replaced -- kept here verbatim as the oracle
-- over rows placed on every seam: UTC day and month boundaries, the settled
day, rows without a timestamp or a cost, native amounts unlike the USD ones and
ones the currency migration predates, and days the rollup has not stored, has
dropped, stored under another fingerprint, or stored before the sums existed.
The figures must agree to the digit, scale included: the list shows them as
they come.

Each comparison runs the oracle and the new read in one transaction, so both
see the same ``NOW()`` and the same rows.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import combinations

import pytest
import pytest_asyncio

from serving.storage import user_usage_rollup
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import migrations as mig, postgres

pytestmark = [pytest.mark.integration, pytest.mark.dbtest, pytest.mark.asyncio]

# ---------------------------------------------------------------------------
# The oracle: the lookups list_users ran before, verbatim but for the users
# matched (the ones it sorted by matched every filtered user).
# ---------------------------------------------------------------------------

_ORACLE_WINDOWS = {
    "today": "  AND timestamp >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC') ",
    "month": (
        "  AND timestamp >= (date_trunc('month', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC') "
    ),
    "alltime": "",
}

_ORACLE_SQL = (
    "SELECT user_id, COALESCE(SUM(cost_usd), 0) AS cost, "
    "COALESCE(SUM(COALESCE(cost_amount, cost_usd)), 0) AS cost_amount "
    "FROM api_logs "
    "WHERE user_id = ANY($1::text[]) "
    "{window}"
    "GROUP BY user_id"
)


async def _oracle(conn, windows) -> dict[str, dict[str, Decimal]]:
    """Each user's spend in each of *windows* it has a row in, as the old lookups gave it."""
    spend: dict[str, dict[str, Decimal]] = {}
    for window in windows:
        for row in await conn.fetch(_ORACLE_SQL.format(window=_ORACLE_WINDOWS[window]), _USERS):
            spend.setdefault(row["user_id"], {}).update(
                {f"{window}_cost": row["cost"], f"{window}_cost_amount": row["cost_amount"]}
            )
    return spend


def _shown(spend: dict, user_id: str, key: str) -> str:
    """*key* of *user_id* in *spend* as the list shows it: 0 without a row in the window."""
    return str(spend.get(user_id, {}).get(key, 0))


# ---------------------------------------------------------------------------
# Fixture data
# ---------------------------------------------------------------------------

# In the order they signed up: the newest is listed first, and wins a tie.
_USERS = ["heavy", "light", "undated", "free", "absent"]
_WINDOW_SETS = [
    set(c)
    for n in range(1, len(user_usage_rollup.COST_WINDOWS) + 1)
    for c in combinations(user_usage_rollup.COST_WINDOWS, n)
]


@pytest_asyncio.fixture
async def db():
    """An isolated schema with the users and the log and rollup tables, as migrated."""
    schema = "user_spend_" + uuid.uuid4().hex
    admin = await postgres.connect()
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    pool = await postgres.create_pool(
        min_size=1, max_size=4, server_settings={"search_path": schema}
    )
    try:
        async with pool.acquire() as conn:
            for table in ("users", "api_keys", "user_daily_cost", "orgs", "org_memberships"):
                await conn.execute(f"CREATE TABLE {table} (LIKE public.{table} INCLUDING ALL)")
            await mig.ensure_api_logs_tables(conn)
            for i, user_id in enumerate(_USERS):
                await conn.execute(
                    "INSERT INTO users (id, email, password_hash, status, created_at) "
                    "VALUES ($1, $1 || '@example.test', 'fixture', 'active', $2)",
                    user_id,
                    datetime(2026, 1, 1 + i),
                )
        yield pool
    finally:
        await pool.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


async def _log(conn, user_id, at, cost, *, native: bool = True) -> None:
    """One row; a native amount unlike its USD value, or none without *native*.

    The native sum is checked on its own that way, and a row without one, as
    the offline currency migration left none, counts its USD value.
    """
    amount = cost * Decimal("6.7180") if cost is not None and native else None
    await conn.execute(
        "INSERT INTO api_logs (request_id, model_id, provider, user_id, timestamp, cost_usd, "
        "cost_amount, total_tokens, status_code) VALUES ($1, 'm', 'p', $2, $3, $4, $5, 0, 200)",
        uuid.uuid4().hex,
        user_id,
        at,
        cost,
        amount,
    )


async def _seed(pool) -> dict:
    """Rows on every seam, placed relative to the database's own clock."""
    async with pool.acquire() as conn:
        clock = await conn.fetchrow(
            "SELECT NOW() AS now, "
            "date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' AS today, "
            "date_trunc('month', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' AS month, "
            f"({user_usage_rollup.SETTLED_DAY_SQL}::timestamp AT TIME ZONE 'UTC') AS settled"
        )
        now, today, month, settled = clock["now"], clock["today"], clock["month"], clock["settled"]
        us = timedelta(microseconds=1)
        seams = [
            today - timedelta(days=400),  # more than a year back
            month - timedelta(days=31) + timedelta(hours=5),  # last month, mid-day
            month - us,  # the month's last instant before this one
            month,  # this month's first instant
            month + timedelta(hours=1),
            settled - timedelta(days=2) - us,  # a day's last instant
            settled - timedelta(days=2),  # the next day's first
            settled - us,  # the last stored instant
            settled,  # the first live one
            today - us,
            today,
            now - timedelta(seconds=1),
        ]
        # A cost with every decimal place, one without its native amount, no
        # cost at all, a large one, and one priced at zero.
        values = [
            (Decimal("0.12345678"), True),
            (Decimal("1.5"), False),
            (None, True),
            (Decimal("2500.00000001"), True),
            (Decimal("0"), True),
        ]
        for i, at in enumerate(seams):
            for j in range(1 + i % 3):
                cost, native = values[(i + j) % len(values)]
                await _log(conn, "heavy", at, cost, native=native)
        await _log(conn, "heavy", None, Decimal("0.5"))  # no timestamp
        await _log(conn, "light", month + timedelta(days=1), Decimal("3.25"), native=False)
        await _log(conn, "light", today - timedelta(days=90), Decimal("7"))
        await _log(conn, "undated", None, Decimal("11.00000001"))
        # Zero and unpriced spend, today and long ago: listed, summing to 0.
        for at in (today - timedelta(days=40), now - timedelta(minutes=5)):
            await _log(conn, "free", at, Decimal("0"))
            await _log(conn, "free", at, None)
        # A row with no user is in no one's spend.
        await _log(conn, None, today, Decimal("99"))
    return {"now": now, "month": month, "settled": settled}


async def _compare(pool, windows: set[str]) -> None:
    """The oracle and the rollup read agree for every user, in one snapshot."""
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read"):
        oracle = await _oracle(conn, windows)
        got = await user_usage_rollup.fetch_costs(conn, _USERS, windows)
    # A user is there with a row in any window asked for, and absent without.
    assert got.keys() == oracle.keys(), sorted(windows)
    for user_id in _USERS:
        for window in windows:
            for key in (f"{window}_cost", f"{window}_cost_amount"):
                assert _shown(got, user_id, key) == _shown(oracle, user_id, key), (
                    user_id,
                    key,
                    sorted(windows),
                )
    assert all(type(value) is Decimal for spend in got.values() for value in spend.values())


async def _compare_every_window_set(pool) -> None:
    for windows in _WINDOW_SETS:
        await _compare(pool, windows)


async def _stored_days(pool) -> int:
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT count(*) FROM user_usage_daily_coverage "
            "WHERE definition = $1 AND usage_definition = $2",
            user_usage_rollup.DEFINITION,
            user_usage_rollup.USAGE_DEFINITION,
        )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


async def test_every_window_matches_with_nothing_stored(db):
    await _seed(db)
    assert await _stored_days(db) == 0

    await _compare_every_window_set(db)


async def test_every_window_matches_once_the_days_are_stored(db):
    await _seed(db)
    assert await user_usage_rollup.backfill_missing(db) > 300
    assert await _stored_days(db) > 300

    await _compare_every_window_set(db)


async def test_dropped_days_are_counted_live_not_added(db):
    clock = await _seed(db)
    await user_usage_rollup.backfill_missing(db)
    settled_day = clock["settled"].date()
    # Adjacent days read as one run, and the last of the month before alone.
    dropped = [settled_day - timedelta(days=d) for d in (1, 2)]
    dropped.append(clock["month"].date() - timedelta(days=1))
    async with db.acquire() as conn:
        await conn.execute(
            "DELETE FROM user_usage_daily_coverage WHERE day = ANY($1::date[])", dropped
        )
        # A stored row without coverage must be neither read nor added.
        await conn.execute(
            "UPDATE user_usage_daily SET cost_usd = 999, cost_amount = 999 "
            "WHERE day = ANY($1::date[])",
            dropped,
        )

    await _compare_every_window_set(db)


async def test_days_stored_before_the_sums_existed_are_counted_live(db):
    """Days the release before the sums filled carry no usage fingerprint and zero sums."""
    await _seed(db)
    await user_usage_rollup.backfill_missing(db)
    async with db.acquire() as conn:
        await conn.execute(
            "UPDATE user_usage_daily_coverage SET usage_definition = '' "
            "WHERE day IN (SELECT day FROM user_usage_daily_coverage ORDER BY day DESC LIMIT 20)"
        )
        await conn.execute(
            "UPDATE user_usage_daily SET cost_usd = 0, cost_amount = 0 "
            "WHERE day IN (SELECT day FROM user_usage_daily_coverage WHERE usage_definition = '')"
        )

    await _compare_every_window_set(db)
    # And the next backfill stores them again, under both fingerprints.
    assert await user_usage_rollup.backfill_missing(db) == 20
    await _compare_every_window_set(db)


async def test_days_under_another_admin_definition_are_counted_live(db):
    await _seed(db)
    await user_usage_rollup.backfill_missing(db)
    async with db.acquire() as conn:
        await conn.execute(
            "UPDATE user_usage_daily_coverage SET definition = 'retired' "
            "WHERE day IN (SELECT day FROM user_usage_daily_coverage ORDER BY day LIMIT 50)"
        )
        await conn.execute(
            "UPDATE user_usage_daily SET cost_usd = cost_usd + 1, cost_amount = cost_amount + 1 "
            "WHERE day IN (SELECT day FROM user_usage_daily_coverage "
            "WHERE definition = 'retired')"
        )

    await _compare_every_window_set(db)


@pytest.mark.parametrize("stored", [False, True], ids=["nothing-stored", "stored"])
async def test_the_list_shows_and_sorts_by_the_spend_it_replaced(db, stored):
    await _seed(db)
    if stored:
        await user_usage_rollup.backfill_missing(db)
    async with db.acquire() as conn, conn.transaction(isolation="repeatable_read"):
        oracle = await _oracle(conn, user_usage_rollup.COST_WINDOWS)
    store = PostgresOperationalStore(db)

    for sort_by in ("created", "cost_today", "cost_month", "cost_alltime"):
        _, rows, _ = await store.list_users(sort_by=sort_by, include_usage_totals=False)
        # Spend today and this month is the same however the list is sorted.
        for row in rows:
            for window in ("today", "month"):
                for suffix in ("", "_amount"):
                    assert str(row[f"usage_{window}{suffix}"]) == _shown(
                        oracle, row["id"], f"{window}_cost{suffix}"
                    ), (sort_by, row["id"], window, suffix)
        if sort_by == "created":
            assert [row["id"] for row in rows] == _USERS[::-1]
            continue
        # Most spent in the window's native amount first, then the newest.
        window = sort_by.removeprefix("cost_")
        rank = {
            uid: (-Decimal(_shown(oracle, uid, f"{window}_cost_amount")), -_USERS.index(uid))
            for uid in _USERS
        }
        assert [row["id"] for row in rows] == sorted(_USERS, key=rank.__getitem__), sort_by

    # Sorted by all-time spend, the list shows the sums it sorted by.
    for row in rows:
        assert str(row["usage_alltime"]) == _shown(oracle, row["id"], "alltime_cost")
        assert str(row["usage_alltime_amount"]) == _shown(oracle, row["id"], "alltime_cost_amount")


async def _state_nothing(pool) -> None:
    """No day is stored: every one is counted live."""


async def _state_every_day(pool) -> None:
    await user_usage_rollup.backfill_missing(pool)


async def _state_every_other_day(pool) -> None:
    await user_usage_rollup.backfill_missing(pool)
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM user_usage_daily_coverage WHERE extract(doy FROM day)::int % 2 = 0"
        )


@pytest.mark.parametrize("store_days", [_state_nothing, _state_every_other_day, _state_every_day])
async def test_the_month_filter_keeps_whom_the_sums_it_replaced_kept(db, store_days):
    await _seed(db)
    await store_days(db)
    async with db.acquire() as conn, conn.transaction(isolation="repeatable_read"):
        oracle = await _oracle(conn, ("month",))
    spent = {uid: Decimal(_shown(oracle, uid, "month_cost_amount")) for uid in _USERS}
    assert len(set(spent.values())) >= 3  # heavy, light and those who spent nothing
    store = PostgresOperationalStore(db)

    # At each account's own spend, and just above it. 0 keeps every account,
    # those without a row this month or at all included.
    step = Decimal("0.00000001")
    for threshold in {Decimal(0), *spent.values(), *(value + step for value in spent.values())}:
        kept = [uid for uid in _USERS[::-1] if spent[uid] >= threshold]
        for sort_by in ("created", "cost_today", "cost_month", "cost_alltime", "requests"):
            total, rows, _ = await store.list_users(
                sort_by=sort_by, min_cost_month=threshold, include_usage_totals=False
            )
            assert (total, {row["id"] for row in rows}) == (len(kept), set(kept)), (
                threshold,
                sort_by,
            )
            if sort_by == "created":
                assert [row["id"] for row in rows] == kept
            if sort_by == "cost_month":
                assert [spent[row["id"]] for row in rows] == sorted(
                    (spent[uid] for uid in kept), reverse=True
                )
            # The spend beside each account is the one it was filtered by.
            for row in rows:
                assert row["usage_month_amount"] == spent[row["id"]]


async def test_the_month_filter_applies_with_the_others_and_before_the_page(db):
    await _seed(db)
    await user_usage_rollup.backfill_missing(db)
    async with db.acquire() as conn:
        await conn.execute("UPDATE users SET status = 'suspended' WHERE id = 'light'")
        await _log(conn, "absent", datetime.now(UTC), Decimal("8"), native=False)
    store = PostgresOperationalStore(db)
    filters = {"status": "active", "search": "@example.test", "min_cost_month": Decimal("1")}

    for sort_by, expected in (
        ("created", ["absent", "heavy"]),
        ("cost_month", ["heavy", "absent"]),
    ):
        pages = [
            await store.list_users(sort_by=sort_by, limit=1, offset=offset, **filters)
            for offset in range(3)
        ]
        assert [total for total, _, _ in pages] == [2, 2, 2]
        assert [row["id"] for _, rows, _ in pages for row in rows] == expected

    # With the filter on today's spend, which still sums the rows themselves.
    total, rows, _ = await store.list_users(min_cost_today=Decimal("8"), **filters)
    assert total == len(rows) and "absent" in {row["id"] for row in rows}


async def test_the_month_filter_reads_the_stored_days(db):
    """The rows of a stored day are not read again: only its stored sum decides."""
    await _seed(db)
    await user_usage_rollup.backfill_missing(db)
    async with db.acquire() as conn:
        first_day = await conn.fetchval(
            "SELECT date_trunc('month', NOW() AT TIME ZONE 'UTC')::date"
        )
        settled = await conn.fetchval(f"SELECT {user_usage_rollup.SETTLED_DAY_SQL}")
        if first_day >= settled:
            pytest.skip("no day of this month is settled yet")
        await conn.execute(
            "INSERT INTO user_usage_daily (user_id, day, request_count, total_tokens, cost_usd, "
            "cost_amount) VALUES ('absent', $1, 1, 0, 70000, 70000)",
            first_day,
        )
    store = PostgresOperationalStore(db)

    total, rows, _ = await store.list_users(min_cost_month=Decimal("70000"))

    assert (total, [row["id"] for row in rows]) == (1, ["absent"])
