"""PostgreSQL integration tests for the daily per-user usage rollup.

The admin Users table's all-time request and token totals, turn averages and
ask-question share used to be computed straight off ``api_logs``. They now read
completed days from ``user_usage_daily`` and count the rest live (see
``serving/storage/user_usage_rollup.py``). These run the real SQL and hold every
read to the queries they replaced -- kept here verbatim as oracles -- over rows
placed on each seam: day boundaries, the settled day, rows without a timestamp,
user, token or turn count, tool lists in each shape, and days the rollup has not
stored, has dropped, or counted under an earlier definition.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal

import asyncpg
import pytest
import pytest_asyncio

from serving.storage import user_usage_rollup
from serving.storage.postgres_log import PostgresLogStore
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import migrations as mig, postgres

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

# What the Users table ran before the rollup, verbatim.
_ORACLE_SQL = (
    "SELECT user_id, COUNT(*) AS requests, "
    "COALESCE(SUM(total_tokens), 0) AS tokens FROM api_logs "
    "WHERE user_id = ANY($1::text[]) GROUP BY user_id"
)

# The input, output and cache-read sums shown beside them: what summing the
# user's rows gives, a count a row lacks adding nothing.
_SUMS_ORACLE_SQL = (
    "SELECT user_id, COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens, "
    "COALESCE(SUM(completion_tokens), 0) AS completion_tokens, "
    "COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens FROM api_logs "
    "WHERE user_id = ANY($1::text[]) GROUP BY user_id"
)

# Each total by its name in the bulk totals, and the field a listed user has it in.
_LISTED = {
    "requests": "usage_alltime_requests",
    "tokens": "usage_alltime_tokens",
    "prompt_tokens": "usage_alltime_prompt_tokens",
    "completion_tokens": "usage_alltime_completion_tokens",
    "cache_read_tokens": "usage_alltime_cache_read_tokens",
}

# What get_bulk_user_turn_averages ran before, verbatim.
_TURNS_ORACLE_SQL = """
                SELECT user_id,
                       AVG(num_turns) AS avg_turns,
                       AVG(num_user_turns) AS avg_user_turns
                FROM api_logs
                WHERE user_id = ANY($1)
                GROUP BY user_id
                """

# What get_bulk_user_ask_question_fractions ran before, verbatim; $2 the tool
# names, $3 the turn cap.
_ASK_ORACLE_SQL = """
                SELECT user_id,
                       COUNT(*) AS n_requests,
                       COUNT(*) FILTER (
                           WHERE jsonb_typeof(tools) = 'array' AND EXISTS (
                               SELECT 1 FROM jsonb_array_elements(tools) AS t
                               WHERE lower(
                                       COALESCE(t->'function'->>'name', t->>'name')
                                     ) = ANY($2)
                           )
                       ) AS n_ask_requests
                FROM api_logs
                WHERE user_id = ANY($1)
                  AND num_turns <= $3
                GROUP BY user_id
                """

_USERS = ["heavy", "light", "quiet", "erased"]

_OPENAI_ASK = json.dumps([{"type": "function", "function": {"name": "AskUserQuestion"}}])
_ANTHROPIC_ASK = json.dumps([{"name": "read_file"}, {"name": "Ask_Followup_Question"}])
_NO_ASK = json.dumps([{"name": "read_file"}, {"type": "function", "function": {"name": "edit"}}])
_NOT_A_LIST = json.dumps({"name": "question"})
_BARE_NAMES = json.dumps(["question"])
_FENCE_SECRET = postgres.FENCE_SECRET


@pytest_asyncio.fixture
async def db():
    """An isolated schema with the log tables, users, and both stores over it."""
    schema = "usage_rollup_" + uuid.uuid4().hex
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
            await mig.copy_hard_delete_tables(conn)
            for i, uid in enumerate(_USERS):
                await conn.execute(
                    "INSERT INTO users (id, email, password_hash, status, created_at) "
                    "VALUES ($1, $1 || '@example.test', 'fixture', 'active', $2)",
                    uid,
                    datetime(2026, 1, 1 + i),
                )
            settled = await conn.fetchval(f"SELECT {user_usage_rollup.SETTLED_DAY_SQL}")
        log_store = PostgresLogStore(pool, fence_secret=_FENCE_SECRET)
        yield pool, PostgresOperationalStore(pool), log_store, settled
    finally:
        await pool.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


def _midnight(day) -> datetime:
    """UTC midnight starting *day*, as a naive timestamp for ``AT TIME ZONE``."""
    return datetime(day.year, day.month, day.day)


async def _log(
    conn,
    user_id,
    at,
    tokens,
    *,
    status=200,
    error=None,
    turns=None,
    user_turns=None,
    tools=None,
    sums=(None, None, None),
) -> None:
    """Insert one row; *at* is a naive UTC timestamp, or None for no timestamp.

    *sums* are its input, output and cache-read token counts.
    """
    await conn.execute(
        "INSERT INTO api_logs (request_id, model_id, provider, user_id, timestamp, "
        "total_tokens, cost_usd, status_code, error, num_turns, num_user_turns, tools, "
        "prompt_tokens, completion_tokens, cache_read_tokens) "
        "VALUES ($1, 'm', 'p', $2, $3::timestamp AT TIME ZONE 'UTC', $4, 0, $5, $6, "
        "$7, $8, $9::jsonb, $10, $11, $12)",
        uuid.uuid4().hex,
        user_id,
        at,
        tokens,
        status,
        error,
        turns,
        user_turns,
        tools,
        *sums,
    )


async def _seed(pool, settled) -> None:
    """Rows on every seam, relative to the first day still counted live."""
    s = _midnight(settled)
    us = timedelta(microseconds=1)
    async with pool.acquire() as conn:
        # (user, when, total tokens, (input, output, cache reads)). A NULL
        # cache read is a count the upstream did not report; 0 is a miss.
        rows = [
            ("heavy", s - timedelta(days=40) + timedelta(hours=3), 100, (80, 20, 60)),
            ("heavy", s - timedelta(days=3) - us, 7, (5, 2, None)),  # last instant of a day
            ("heavy", s - timedelta(days=3), 11, (8, 3, 0)),  # first instant of the next
            ("heavy", s - timedelta(days=1) + timedelta(hours=23), None, (None,) * 3),
            ("heavy", s - us, 5, (4, 1, 4)),  # last instant before the settled day
            ("heavy", s, 13, (10, 3, 6)),  # first live instant
            ("heavy", s + timedelta(minutes=5), 17, (12, 5, None)),
            ("heavy", None, 19, (15, 4, 10)),  # no timestamp
            ("light", s - timedelta(days=12), 0, (0, 0, 0)),  # free, zero tokens
            ("light", s - timedelta(days=2) + timedelta(hours=6), 3, (2, 1, 1)),
            ("erased", s - timedelta(days=5), 1000, (900, 100, 450)),
            ("erased", s + timedelta(minutes=1), 1, (1, 0, None)),
            # No user: never counted.
            (None, s - timedelta(days=3), 50_000, (40_000, 10_000, 30_000)),
        ]
        for user_id, at, tokens, sums in rows:
            await _log(conn, user_id, at, tokens, sums=sums)
        cap = user_usage_rollup.ASK_QUESTION_TURN_CAP
        # Chat rows: (user, when, turns, user turns, tools).
        chat = [
            ("heavy", s - timedelta(days=40), 1, 1, _OPENAI_ASK),
            ("heavy", s - timedelta(days=3) - us, cap, 2, _ANTHROPIC_ASK),  # at the cap
            ("heavy", s - timedelta(days=3), cap + 1, 3, _OPENAI_ASK),  # past the cap
            ("heavy", s - timedelta(days=1), 2, None, _NO_ASK),  # no user-turn count
            ("heavy", s + timedelta(minutes=2), 3, 1, _NOT_A_LIST),
            ("heavy", None, 4, 2, _BARE_NAMES),  # no timestamp
            ("heavy", s - timedelta(days=2), None, None, _OPENAI_ASK),  # not a chat request
            ("light", s - timedelta(days=12), 7, 3, None),
            ("light", s - timedelta(days=2), 1, 1, None),
            ("erased", s - timedelta(days=5), 2, 1, _OPENAI_ASK),
            (None, s - timedelta(days=3), 1, 1, _OPENAI_ASK),  # no user: never counted
        ]
        for user_id, at, turns, user_turns, tools in chat:
            await _log(conn, user_id, at, 1, turns=turns, user_turns=user_turns, tools=tools)


async def _assert_behaviour_matches_oracle(pool) -> None:
    """Turn averages and the ask-question share, bulk and per user."""
    log_store = PostgresLogStore(pool, fence_secret=_FENCE_SECRET)
    async with pool.acquire() as conn:
        turns = {
            r["user_id"]: {
                "avg_turns": None if r["avg_turns"] is None else float(r["avg_turns"]),
                "avg_user_turns": (
                    None if r["avg_user_turns"] is None else float(r["avg_user_turns"])
                ),
            }
            for r in await conn.fetch(_TURNS_ORACLE_SQL, _USERS)
        }
        ask = {}
        for r in await conn.fetch(
            _ASK_ORACLE_SQL,
            _USERS,
            list(user_usage_rollup.ASK_QUESTION_TOOL_NAMES),
            user_usage_rollup.ASK_QUESTION_TURN_CAP,
        ):
            n, n_ask = int(r["n_requests"]), int(r["n_ask_requests"])
            ask[r["user_id"]] = {
                "ask_question_fraction": (n_ask / n) if n else None,
                "n_requests": n,
                "n_ask_requests": n_ask,
            }
    for got, want in (
        (await log_store.get_bulk_user_turn_averages(_USERS), turns),
        (await log_store.get_bulk_user_ask_question_fractions(_USERS), ask),
    ):
        assert got.keys() == want.keys()
        for uid in want:
            assert got[uid] == pytest.approx(want[uid])
    for uid in _USERS:
        detail = await log_store.get_user_detail_usage(uid, include_activity_stats=True)
        expected = turns.get(uid, {"avg_turns": None, "avg_user_turns": None})
        assert detail["avg_turns"] == pytest.approx(expected["avg_turns"])
        assert detail["avg_user_turns"] == pytest.approx(expected["avg_user_turns"])
        assert detail["ask_question_fraction"] == pytest.approx(
            ask.get(uid, {}).get("ask_question_fraction")
        )


async def _oracle_totals(pool) -> dict[str, dict[str, int]]:
    """Every user's totals as the full scans give them, zeros included."""
    oracle = {uid: dict.fromkeys(_LISTED, 0) for uid in _USERS}
    async with pool.acquire() as conn:
        for row in await conn.fetch(_ORACLE_SQL, _USERS):
            oracle[row["user_id"]].update(requests=row["requests"], tokens=row["tokens"])
        for row in await conn.fetch(_SUMS_ORACLE_SQL, _USERS):
            oracle[row["user_id"]].update({c: row[c] for c in user_usage_rollup.TOKEN_SUMS})
    return oracle


def _listed(row) -> dict:
    """A listed user's totals, by their names in the bulk totals."""
    return {name: row[field] for name, field in _LISTED.items()}


async def _assert_matches_oracle(pool, op_store, *, token_sums: bool = True) -> None:
    """Every read of the totals matches the full scans.

    Without *token_sums*, more days wait to be stored again than the token sums
    count live: they read None, and the request and token totals are unaffected.
    """
    oracle = await _oracle_totals(pool)
    if not token_sums:
        unread = dict.fromkeys(user_usage_rollup.TOKEN_SUMS)
        oracle = {uid: {**totals, **unread} for uid, totals in oracle.items()}
    assert await op_store.get_bulk_user_usage_totals(_USERS) == oracle
    await _assert_behaviour_matches_oracle(pool)

    _, rows, _ = await op_store.list_users()
    assert {r["id"]: _listed(r) for r in rows} == oracle
    not_asked = dict.fromkeys(user_usage_rollup.TOKEN_SUMS)
    for sort_by in ("requests", "tokens"):
        # Ties fall back to the newest account first; later _USERS are newer.
        expected = sorted(_USERS, key=lambda uid: (-oracle[uid][sort_by], -_USERS.index(uid)))
        for include in (False, True):
            _, rows, _ = await op_store.list_users(sort_by=sort_by, include_usage_totals=include)
            assert [r["id"] for r in rows] == expected
            # The sort brings both totals; the token sums only when asked for.
            for r in rows:
                want = oracle[r["id"]] if include else {**oracle[r["id"]], **not_asked}
                assert _listed(r) == want


async def _covered(pool) -> list:
    async with pool.acquire() as conn:
        return [r["day"] for r in await conn.fetch("SELECT day FROM user_usage_daily_coverage")]


async def test_totals_match_the_full_scan_before_and_after_the_backfill(db):
    pool, op_store, _, settled = db
    await _seed(pool, settled)

    # Nothing stored yet: every day is a gap and counted live, except for the
    # token sums, which wait for the stored days rather than scan 40 of them.
    assert await _covered(pool) == []
    await _assert_matches_oracle(pool, op_store, token_sums=False)

    written = await user_usage_rollup.backfill_missing(pool)
    covered = await _covered(pool)
    # Every day from the first logged one up to, not including, the settled day.
    assert written == len(covered) == 40
    assert min(covered) == settled - timedelta(days=40)
    assert max(covered) == settled - timedelta(days=1)
    await _assert_matches_oracle(pool, op_store)

    # A second run finds nothing to do.
    assert await user_usage_rollup.backfill_missing(pool) == 0

    async with pool.acquire() as conn:
        stored = {
            (r["user_id"], r["day"]): tuple(r[c] for c, _ in user_usage_rollup.METRICS)
            for r in await conn.fetch("SELECT * FROM user_usage_daily")
        }
    # Boundary rows land on their own UTC day; a row without tokens adds none.
    # Columns: requests, tokens, turns sum/count, user turns sum/count, early
    # requests, early requests offering an ask tool.
    assert stored[("heavy", settled - timedelta(days=4))] == (2, 8, 5, 1, 2, 1, 1, 1)
    # Past the turn cap: counted in the averages, not in the ask share.
    assert stored[("heavy", settled - timedelta(days=3))] == (2, 12, 6, 1, 3, 1, 0, 0)
    # A chat row without a user-turn count leaves that average alone.
    assert stored[("heavy", settled - timedelta(days=1))] == (3, 6, 2, 1, 0, 0, 1, 0)
    assert all(user_id is not None for user_id, _ in stored)


async def test_dropped_days_are_counted_live_until_they_are_filled_again(db):
    pool, op_store, _, settled = db
    await _seed(pool, settled)
    await user_usage_rollup.backfill_missing(pool)

    # Two adjacent days, read as one run, and one apart from them.
    dropped = [settled - timedelta(days=d) for d in (3, 4, 12)]
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM user_usage_daily_coverage WHERE day = ANY($1::date[])", dropped
        )
        # A row without coverage is ignored, not added on top of the live count.
        await conn.execute(
            "UPDATE user_usage_daily SET request_count = 999 WHERE day = ANY($1::date[])",
            dropped,
        )
    await _assert_matches_oracle(pool, op_store)

    assert await user_usage_rollup.backfill_missing(pool) == 3
    await _assert_matches_oracle(pool, op_store)


async def test_days_counted_under_another_definition_are_counted_again(db):
    """A change to what a day stores retires the days stored before it."""
    pool, op_store, _, settled = db
    await _seed(pool, settled)
    await user_usage_rollup.backfill_missing(pool)

    stale = [settled - timedelta(days=3), settled - timedelta(days=40)]
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE user_usage_daily_coverage SET definition = 'retired' "
            "WHERE day = ANY($1::date[])",
            stale,
        )
        # Wrong under the current definition; must be neither read nor added.
        await conn.execute(
            "UPDATE user_usage_daily SET turns_sum = 999, early_ask_requests = 999 "
            "WHERE day = ANY($1::date[])",
            stale,
        )
    await _assert_matches_oracle(pool, op_store)

    assert await user_usage_rollup.backfill_missing(pool) == 2
    async with pool.acquire() as conn:
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM user_usage_daily_coverage WHERE definition <> $1",
                user_usage_rollup.DEFINITION,
            )
            == 0
        )
    await _assert_matches_oracle(pool, op_store)


@pytest.mark.parametrize(
    "kept", [timedelta(days=8), timedelta(hours=12)], ids=["whole days", "a day cut in the middle"]
)
async def test_days_whose_logs_were_pruned_are_read_under_any_definition(db, kept):
    """Nothing can count them again, so what they were stored as is all that is left of them."""
    pool, _, _, settled = db
    await _seed(pool, settled)
    await user_usage_rollup.backfill_missing(pool)

    async def usage(user_id: str) -> tuple:
        async with pool.acquire() as conn:
            window = (await user_usage_rollup.fetch_usage_windows(conn, user_id, ("alltime",)))[
                "alltime"
            ]
            totals = await user_usage_rollup.fetch_totals(conn, [user_id])
            days = await conn.fetch(
                user_usage_rollup.request_counts_sql("= $3"),
                settled - timedelta(days=60),
                settled,
                user_id,
            )
        return window["requests"], window["prompt_tokens"], totals, sorted(map(tuple, days))

    before = {user: await usage(user) for user in ("heavy", "light")}
    async with pool.acquire() as conn:
        pruned = await conn.execute(
            "DELETE FROM api_logs WHERE timestamp < $1::timestamp AT TIME ZONE 'UTC'",
            _midnight(settled) - kept,
        )
        # What a release that changes both definitions finds.
        await conn.execute(
            "UPDATE user_usage_daily_coverage SET definition = 'retired', usage_definition = 'retired'"
        )
    assert pruned != "DELETE 0"

    assert {user: await usage(user) for user in before} == before
    await user_usage_rollup.backfill_missing(pool)
    assert {user: await usage(user) for user in before} == before


async def test_a_pruned_day_from_before_the_ledger_amount_counts_its_dollars(db):
    """The column was added with a default of 0: such a day has its USD sum alone."""
    pool, _, _, settled = db
    pruned = settled - timedelta(days=20)
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_usage_daily (user_id, day, request_count, total_tokens, cost_usd) "
            "VALUES ('heavy', $1, 1, 10, 2.5)",
            pruned,
        )
        await conn.execute(
            "INSERT INTO user_usage_daily_coverage (day, definition, usage_definition) "
            "VALUES ($1, 'retired', 'retired')",
            pruned,
        )
        windows = await user_usage_rollup.fetch_usage_windows(conn, "heavy", ("alltime",))
        days = await user_usage_rollup.fetch_usage_days(conn, "heavy", pruned, pruned)
        costs = await user_usage_rollup.fetch_costs(conn, ["heavy"], ("alltime",))

    assert windows["alltime"]["cost_amount"] == Decimal("2.5")
    assert days[0]["cost_amount"] == Decimal("2.5")
    # What the Users list sorts and filters by, beside the USD it shows.
    assert costs["heavy"]["alltime_cost_amount"] == costs["heavy"]["alltime_cost"] == Decimal("2.5")


async def test_token_sums_are_read_under_both_fingerprints(db):
    """The token sums are dashboard sums, stored under the usage fingerprint too.

    A day stored under another one is counted live for them, while the request
    and token totals still read it from the table; a day stored under both is
    read from the table, not counted again.
    """
    pool, op_store, _, settled = db
    await _seed(pool, settled)
    await user_usage_rollup.backfill_missing(pool)

    stale = [settled - timedelta(days=3), settled - timedelta(days=40)]
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE user_usage_daily_coverage SET usage_definition = 'retired' "
            "WHERE day = ANY($1::date[])",
            stale,
        )
        # Wrong under the current usage definition; must be neither read nor added.
        await conn.execute(
            "UPDATE user_usage_daily "
            "SET prompt_tokens = 999, completion_tokens = 999, cache_read_tokens = 999 "
            "WHERE day = ANY($1::date[])",
            stale,
        )
    await _assert_matches_oracle(pool, op_store)

    # A stored day's sums are what is read for it: a change to them shows.
    oracle = await _oracle_totals(pool)
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE user_usage_daily SET cache_read_tokens = cache_read_tokens + 1000 "
            "WHERE user_id = 'heavy' AND day = $1",
            settled - timedelta(days=1),
        )
    totals = await op_store.get_bulk_user_usage_totals(["heavy"])
    assert totals["heavy"]["cache_read_tokens"] == oracle["heavy"]["cache_read_tokens"] + 1000
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE user_usage_daily SET cache_read_tokens = cache_read_tokens - 1000 "
            "WHERE user_id = 'heavy' AND day = $1",
            settled - timedelta(days=1),
        )

    assert await user_usage_rollup.backfill_missing(pool) == 2
    await _assert_matches_oracle(pool, op_store)


async def test_token_sums_wait_for_the_fill_rather_than_count_many_days_live(db):
    """A change to the dashboard's sums retires every stored day for the token sums.

    Counting all of them live for a page of users is the scan the rollup
    replaced. Up to TOKEN_SUMS_MAX_LIVE_DAYS such days are counted live; past
    that the sums read None until the fill has stored the days again, and the
    request and token totals, under their own fingerprint, never wait.
    """
    pool, op_store, _, settled = db
    await _seed(pool, settled)
    await user_usage_rollup.backfill_missing(pool)
    cap = user_usage_rollup.TOKEN_SUMS_MAX_LIVE_DAYS

    async def retire_newest(count: int) -> None:
        # What a new USAGE_DEFINITION does to the days stored before it.
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE user_usage_daily_coverage SET usage_definition = 'retired' "
                "WHERE day IN (SELECT day FROM user_usage_daily_coverage "
                "              ORDER BY day DESC LIMIT $1)",
                count,
            )

    await retire_newest(cap)
    await _assert_matches_oracle(pool, op_store)

    await retire_newest(cap + 1)
    await _assert_matches_oracle(pool, op_store, token_sums=False)

    assert await user_usage_rollup.backfill_missing(pool) == cap + 1
    await _assert_matches_oracle(pool, op_store)


async def _seed_stored_error(pool, settled) -> date:
    """A failed request on the last stored day, which a 48-hour clear reaches."""
    at = _midnight(settled) - timedelta(hours=1)
    async with pool.acquire() as conn:
        await _log(conn, "light", at, 123, status=500, error="boom")
    return at.date()


async def test_clear_errors_drops_exactly_the_days_it_deleted_from(db):
    pool, op_store, log_store, settled = db
    await _seed(pool, settled)
    error_day = await _seed_stored_error(pool, settled)
    await user_usage_rollup.backfill_missing(pool)
    stored = set(await _covered(pool))
    assert error_day in stored

    assert await log_store.delete_recent_error_requests(hours=48) == 1
    assert set(await _covered(pool)) == stored - {error_day}
    await _assert_matches_oracle(pool, op_store)

    assert await user_usage_rollup.backfill_missing(pool) == 1
    await _assert_matches_oracle(pool, op_store)


async def test_a_failed_invalidation_rolls_the_clear_back(db, monkeypatch):
    """The delete and the invalidation commit together or not at all.

    Were they separate, the delete could commit and the invalidation fail: the
    day would stay marked counted with the deleted request in it, no backfill
    would count it again, and a second clear would delete nothing and so
    invalidate nothing.
    """
    pool, op_store, log_store, settled = db
    await _seed(pool, settled)
    error_day = await _seed_stored_error(pool, settled)
    await user_usage_rollup.backfill_missing(pool)

    async def fail(conn, days):
        raise asyncpg.QueryCanceledError("canceling statement due to statement timeout")

    monkeypatch.setattr(user_usage_rollup, "invalidate_days", fail)
    with pytest.raises(asyncpg.QueryCanceledError):
        await log_store.delete_recent_error_requests(hours=48)
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM api_logs WHERE error = 'boom'") == 1
    assert error_day in await _covered(pool)
    await _assert_matches_oracle(pool, op_store)

    # The admin retries once the cause is gone, and the clear goes through.
    monkeypatch.undo()
    assert await log_store.delete_recent_error_requests(hours=48) == 1
    assert error_day not in await _covered(pool)
    await _assert_matches_oracle(pool, op_store)


async def test_hard_delete_purges_the_users_stored_days(db):
    pool, op_store, log_store, settled = db
    await _seed(pool, settled)
    await user_usage_rollup.backfill_missing(pool)
    async with pool.acquire() as conn:
        assert (
            await conn.fetchval("SELECT count(*) FROM user_usage_daily WHERE user_id = 'erased'")
            == 1
        )

    counts = await log_store.hard_delete_user_data("erased")

    assert counts["api_logs"] == 3
    assert counts["user_usage_daily"] == 1
    async with pool.acquire() as conn:
        assert (
            await conn.fetchval("SELECT count(*) FROM user_usage_daily WHERE user_id = 'erased'")
            == 0
        )
        # Other users' days and the coverage stay.
        assert (
            await conn.fetchval("SELECT count(*) FROM user_usage_daily WHERE user_id = 'heavy'") > 0
        )
    assert len(await _covered(pool)) == 40
    await _assert_matches_oracle(pool, op_store)


async def test_a_fill_waits_for_a_hard_delete_holding_the_lock(db):
    """A fill that starts while a purge holds the lock reads the purged rows."""
    pool, _, _, settled = db
    await _seed(pool, settled)
    day = settled - timedelta(days=5)  # the erased user's stored day

    purge = await pool.acquire()
    filler = await pool.acquire()
    try:
        tx = purge.transaction()
        await tx.start()
        await purge.execute("DELETE FROM api_logs WHERE user_id = 'erased'")
        await user_usage_rollup.purge_user(purge, "erased")

        fill = asyncio.create_task(user_usage_rollup.fill_days(filler, [day]))
        await asyncio.sleep(0.3)
        assert not fill.done()  # blocked on the lock the purge holds
        await tx.commit()
        assert await fill == 1
    finally:
        await pool.release(purge)
        await pool.release(filler)

    async with pool.acquire() as conn:
        assert (
            await conn.fetchval("SELECT count(*) FROM user_usage_daily WHERE user_id = 'erased'")
            == 0
        )


async def test_a_day_that_fails_is_counted_live_and_the_older_days_are_still_filled(
    db, monkeypatch
):
    """One day past its statement timeout used to stop every fill at that day, each hour.

    The fill runs newest first, so the days older than a day it could not
    count were never reached and stayed counted live. Now the day is rolled back
    and left live, the connection goes on to the next day, and the totals match
    either way.
    """
    pool, op_store, _, settled = db
    await _seed(pool, settled)
    slow = settled - timedelta(days=3)
    fill_day = user_usage_rollup._fill_day

    async def times_out_on_one_day(conn, day):
        if day != slow:
            return await fill_day(conn, day)
        async with conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock($1)", user_usage_rollup.ADVISORY_LOCK_KEY
            )
            # A statement that outlives its timeout: asyncpg cancels it.
            await conn.execute("SELECT pg_sleep(5)", timeout=0.1)

    monkeypatch.setattr(user_usage_rollup, "_fill_day", times_out_on_one_day)
    monkeypatch.setattr(user_usage_rollup, "_failed_days", {})

    written = await user_usage_rollup.backfill_missing(pool)

    covered = await _covered(pool)
    assert written == len(covered) == 39
    assert slow not in covered
    assert min(covered) == settled - timedelta(days=40)  # reached past the slow day
    await _assert_matches_oracle(pool, op_store)

    # Backed off: the next run leaves it alone; once due, it is filled.
    assert await user_usage_rollup.backfill_missing(pool) == 0
    monkeypatch.setattr(user_usage_rollup, "_fill_day", fill_day)
    user_usage_rollup._failed_days[slow] = (1, 0.0)
    assert await user_usage_rollup.backfill_missing(pool) == 1
    assert user_usage_rollup._failed_days == {}
    await _assert_matches_oracle(pool, op_store)
