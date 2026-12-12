"""Unit tests for new user-summary / cost-history store methods.

These tests mock the asyncpg pool/connection — no real DB calls.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.storage import user_usage_rollup
from serving.storage.postgres_operational import PostgresOperationalStore


def _metrics_row(user_id: str, **values: int) -> dict:
    """A row of user_usage_rollup.metrics_sql: every metric, zero unless given."""
    return {"user_id": user_id, **{c: 0 for c, _ in user_usage_rollup.METRICS}, **values}


def _token_sums_row(user_id: str, **values: int) -> dict:
    """A row of user_usage_rollup.token_sums_sql, zero unless given."""
    return {"user_id": user_id, **dict.fromkeys(user_usage_rollup.TOKEN_SUMS, 0), **values}


@pytest.fixture
def pg_conn() -> MagicMock:
    """Mock asyncpg connection with fetch/fetchrow/execute coroutines."""
    conn = MagicMock()
    conn.fetch = AsyncMock(return_value=[])
    conn.fetchrow = AsyncMock(return_value=None)
    conn.fetchval = AsyncMock(return_value=None)
    conn.execute = AsyncMock(return_value="UPDATE 0")
    return conn


@pytest.fixture
def pg_pool(pg_conn: MagicMock) -> MagicMock:
    """Mock asyncpg pool whose acquire() returns the mock connection."""
    pool = MagicMock()

    @asynccontextmanager
    async def _acquire():
        yield pg_conn

    pool.acquire = _acquire
    return pool


@pytest.fixture
def store(pg_pool: MagicMock) -> PostgresOperationalStore:
    return PostgresOperationalStore(pg_pool)


# ------------------------------------------------------------------
# get_user_cost_history
# ------------------------------------------------------------------


class TestGetUserCostHistory:
    """Tests for get_user_cost_history (single user)."""

    async def test_returns_daily_buckets_ordered_ascending(self, store, pg_conn):
        # ``user_daily_cost.day`` is TEXT (YYYY-MM-DD) in this schema.
        pg_conn.fetch.return_value = [
            {"day": "2025-06-13", "cost_usd": Decimal("1.00"), "requests": 1},
            {"day": "2025-06-14", "cost_usd": Decimal("2.00"), "requests": 2},
            {"day": "2025-06-15", "cost_usd": Decimal("3.00"), "requests": 3},
        ]

        points = await store.get_user_cost_history("u1", days=7)

        assert len(points) == 3
        days = [p["day"] for p in points]
        assert days == sorted(days)
        assert sum(Decimal(str(p["cost_usd"])) for p in points) == Decimal("6.00")
        # day field is ISO string YYYY-MM-DD
        assert points[0]["day"] == "2025-06-13"

    async def test_passes_user_id_and_days_to_query(self, store, pg_conn):
        await store.get_user_cost_history("u-abc", days=30)

        sql = pg_conn.fetch.call_args[0][0]
        assert "user_daily_cost" in sql
        assert "ORDER BY day ASC" in sql
        # Args: user_id, cutoff date string (YYYY-MM-DD)
        assert pg_conn.fetch.call_args[0][1] == "u-abc"
        cutoff = pg_conn.fetch.call_args[0][2]
        assert isinstance(cutoff, str)
        # Should be a valid YYYY-MM-DD date string
        assert len(cutoff) == 10 and cutoff[4] == "-" and cutoff[7] == "-"

    async def test_empty_for_unknown_user(self, store, pg_conn):
        pg_conn.fetch.return_value = []
        points = await store.get_user_cost_history("nope", days=7)
        assert points == []

    @pytest.mark.parametrize(
        "days", [pytest.param(0, id="zero-days"), pytest.param(-3, id="negative-days")]
    )
    async def test_no_days_returns_empty_without_query(self, store, pg_conn, days):
        points = await store.get_user_cost_history("u1", days=days)
        assert points == []
        pg_conn.fetch.assert_not_awaited()


# ------------------------------------------------------------------
# get_bulk_user_cost_history
# ------------------------------------------------------------------


class TestGetBulkUserCostHistory:
    """Tests for get_bulk_user_cost_history (many users in one round-trip)."""

    async def test_groups_by_user(self, store, pg_conn):
        pg_conn.fetch.return_value = [
            {
                "user_id": "u1",
                "day": "2025-06-15",
                "cost_usd": Decimal("1"),
                "requests": 1,
            },
            {
                "user_id": "u2",
                "day": "2025-06-15",
                "cost_usd": Decimal("2"),
                "requests": 2,
            },
        ]

        out = await store.get_bulk_user_cost_history(["u1", "u2", "u3"], days=7)

        assert set(out.keys()) == {"u1", "u2", "u3"}
        assert len(out["u1"]) == 1
        assert len(out["u2"]) == 1
        assert out["u3"] == []
        assert out["u1"][0]["day"] == "2025-06-15"

    async def test_empty_user_ids_skips_query(self, store, pg_conn):
        out = await store.get_bulk_user_cost_history([], days=7)
        assert out == {}
        pg_conn.fetch.assert_not_awaited()

    async def test_zero_days_skips_query(self, store, pg_conn):
        out = await store.get_bulk_user_cost_history(["u1"], days=0)
        assert out == {}
        pg_conn.fetch.assert_not_awaited()

    async def test_uses_array_param(self, store, pg_conn):
        await store.get_bulk_user_cost_history(["u1", "u2"], days=7)
        sql = pg_conn.fetch.call_args[0][0]
        assert "ANY($1::text[])" in sql
        assert pg_conn.fetch.call_args[0][1] == ["u1", "u2"]
        cutoff = pg_conn.fetch.call_args[0][2]
        assert isinstance(cutoff, str) and len(cutoff) == 10


# ------------------------------------------------------------------
# get_users_summary (Task 3)
# ------------------------------------------------------------------


class TestGetUsersSummary:
    """Tests for get_users_summary."""

    async def test_anomaly_threshold_filters_correctly(self, store, pg_conn):
        # pending count + top
        pg_conn.fetchrow.return_value = {"c": 0}
        pg_conn.fetch.side_effect = [
            [],  # pending users
            # usage rows: user_a is anomalous (10x avg of 1, days >= 3),
            # user_b is below the $1 floor, user_c has < 3 days history.
            [
                {
                    "id": "user_a",
                    "email": "a@x.com",
                    "user_name": None,
                    "role": "free",
                    "today_cost": Decimal("10.00"),
                    "prior_7d_total": Decimal("7.00"),
                    "days_with_history": 7,
                    "quota_daily_cost_usd": None,
                },
                {
                    "id": "user_b",
                    "email": "b@x.com",
                    "user_name": None,
                    "role": "free",
                    "today_cost": Decimal("0.50"),
                    "prior_7d_total": Decimal("0.07"),
                    "days_with_history": 7,
                    "quota_daily_cost_usd": None,
                },
                {
                    "id": "user_c",
                    "email": "c@x.com",
                    "user_name": None,
                    "role": "free",
                    "today_cost": Decimal("10.00"),
                    "prior_7d_total": Decimal("0.10"),
                    "days_with_history": 1,
                    "quota_daily_cost_usd": None,
                },
            ],
        ]

        summary = await store.get_users_summary()

        anomaly_ids = {u["id"] for u in summary["anomalies"]["top"]}
        assert "user_a" in anomaly_ids
        assert "user_b" not in anomaly_ids  # below $1 floor
        assert "user_c" not in anomaly_ids  # < 3 days history
        assert summary["anomalies"]["count"] >= 1

    async def test_pending_count_and_top_returned(self, store, pg_conn):
        pg_conn.fetchrow.return_value = {"c": 3}
        pg_conn.fetch.side_effect = [
            [
                {
                    "id": "p1",
                    "email": "p1@x.com",
                    "user_name": None,
                    "role": "free",
                    "created_at": None,
                },
                {
                    "id": "p2",
                    "email": "p2@x.com",
                    "user_name": None,
                    "role": "free",
                    "created_at": None,
                },
            ],
            [],  # usage rows
        ]

        summary = await store.get_users_summary()

        assert summary["pending"]["count"] == 3
        ids = {u["id"] for u in summary["pending"]["top"]}
        assert ids == {"p1", "p2"}

    async def test_top_spenders_sorted_desc(self, store, pg_conn):
        pg_conn.fetchrow.return_value = {"c": 0}
        pg_conn.fetch.side_effect = [
            [],
            [
                {
                    "id": "small",
                    "email": "s@x.com",
                    "user_name": None,
                    "role": "free",
                    "today_cost": Decimal("1.00"),
                    "prior_7d_total": Decimal("0"),
                    "days_with_history": 0,
                    "quota_daily_cost_usd": None,
                },
                {
                    "id": "big",
                    "email": "b@x.com",
                    "user_name": None,
                    "role": "free",
                    "today_cost": Decimal("100.00"),
                    "prior_7d_total": Decimal("0"),
                    "days_with_history": 0,
                    "quota_daily_cost_usd": None,
                },
            ],
        ]

        summary = await store.get_users_summary()

        top_ids = [u["id"] for u in summary["top_spenders_today"]["top"]]
        assert top_ids[0] == "big"
        assert summary["top_spenders_today"]["count"] == 2

    async def test_near_quota_threshold(self, store, pg_conn):
        pg_conn.fetchrow.return_value = {"c": 0}
        pg_conn.fetch.side_effect = [
            [],
            [
                {
                    "id": "near_q",
                    "email": "n@x.com",
                    "user_name": None,
                    "role": "free",
                    # 80% of $10 quota -> just at near threshold
                    "today_cost": Decimal("8.00"),
                    "prior_7d_total": Decimal("0"),
                    "days_with_history": 0,
                    "quota_daily_cost_usd": Decimal("10.00"),
                },
                {
                    "id": "far_q",
                    "email": "f@x.com",
                    "user_name": None,
                    "role": "free",
                    "today_cost": Decimal("1.00"),
                    "prior_7d_total": Decimal("0"),
                    "days_with_history": 0,
                    "quota_daily_cost_usd": Decimal("10.00"),
                },
            ],
        ]

        summary = await store.get_users_summary()

        ids = {u["id"] for u in summary["near_quota"]["top"]}
        assert "near_q" in ids
        assert "far_q" not in ids


# ------------------------------------------------------------------
# list_users new filters (Task 4)
# ------------------------------------------------------------------


class TestListUsersNewFilters:
    """Tests for the new keyword-only filters on list_users."""

    async def test_accepts_min_cost_today_kwarg(self, store, pg_conn):
        # count + status counts + main rows
        pg_conn.fetchrow.return_value = {"total": 0}
        pg_conn.fetch.side_effect = [[], []]

        # Should not raise
        _total, rows, _ = await store.list_users(min_cost_today=Decimal("10"))
        assert rows == []

    async def test_accepts_quota_state_kwarg(self, store, pg_conn):
        pg_conn.fetchrow.return_value = {"total": 0}
        pg_conn.fetch.side_effect = [[], []]

        _total, rows, _ = await store.list_users(quota_state="custom")
        assert rows == []

    async def test_accepts_provider_kwarg(self, store, pg_conn):
        pg_conn.fetchrow.return_value = {"total": 0}
        pg_conn.fetch.side_effect = [[], []]

        _total, rows, _ = await store.list_users(provider="anthropic")
        assert rows == []

    async def test_accepts_active_within_hours_kwarg(self, store, pg_conn):
        pg_conn.fetchrow.return_value = {"total": 0}
        pg_conn.fetch.side_effect = [[], []]

        _total, rows, _ = await store.list_users(active_within_hours=24)
        assert rows == []

    async def test_search_now_includes_id_and_key_prefix(self, store, pg_conn):
        pg_conn.fetchrow.return_value = {"total": 0}
        pg_conn.fetch.side_effect = [[], []]

        await store.list_users(search="sk-test-1")

        # Find the count query and verify it contains key_prefix and id::text
        all_sqls = [c.args[0] for c in pg_conn.fetch.call_args_list] + [
            c.args[0] for c in pg_conn.fetchrow.call_args_list
        ]
        joined = " ".join(all_sqls)
        assert "key_prefix" in joined
        assert "u.id::text" in joined

    async def test_min_cost_today_filtered_in_sql(self, store, pg_conn):
        # With min_cost_today applied in SQL via a correlated subquery on
        # api_logs, the row query already returns only matching rows. We
        # verify the SQL contains the cost filter and that ``total`` reflects
        # the filtered count.
        pg_conn.fetchrow.return_value = {"total": 1}
        pg_conn.fetchval.return_value = 0  # no completed day waits to be stored
        pg_conn.fetch.side_effect = [
            [{"status": "active", "cnt": 2}],  # status counts
            [
                {
                    "id": "expensive",
                    "email": "e@x.com",
                    "user_name": None,
                    "role": "free",
                    "status": "active",
                    "email_verified": True,
                    "approval_note": None,
                    "reviewed_at": None,
                    "reviewed_by": None,
                    "created_at": None,
                    "last_login_at": None,
                    "key_prefix": "hyi-e",
                    "key_status": "active",
                    "usage_today": Decimal("100.00"),
                },
            ],
            # today's and month's spend lookup (post-fetch enrichment)
            [],
            # alltime costs lookup (post-fetch enrichment)
            [],
            # all-time requests and tokens lookup (post-fetch enrichment)
            [],
            # all-time token sums lookup (post-fetch enrichment)
            [],
        ]

        total, rows, _ = await store.list_users(min_cost_today=Decimal("10"))

        ids = {r["id"] for r in rows}
        assert ids == {"expensive"}
        assert total == 1
        # Verify the SQL includes the today cost threshold check.
        all_sqls = [c.args[0] for c in pg_conn.fetch.call_args_list] + [
            c.args[0] for c in pg_conn.fetchrow.call_args_list
        ]
        joined = " ".join(all_sqls)
        assert "date_trunc('day'" in joined
        assert "SUM(cost_usd)" in joined

    async def test_alltime_usage_enriched_from_daily_cost_without_cost_sort(self, store, pg_conn):
        # Regression: default sorting does not include the all-time CTE, but
        # the admin dashboard still needs historical usage from daily counters.
        pg_conn.fetchrow.return_value = {"total": 1}
        pg_conn.fetchval.return_value = 0  # no completed day waits to be stored
        pg_conn.fetch.side_effect = [
            [{"status": "active", "cnt": 1}],  # status counts
            [
                {
                    "id": "historical",
                    "email": "h@x.com",
                    "user_name": None,
                    "role": "free",
                    "status": "active",
                    "email_verified": True,
                    "approval_note": None,
                    "reviewed_at": None,
                    "reviewed_by": None,
                    "created_at": None,
                    "last_login_at": None,
                    "key_prefix": None,
                    "key_status": None,
                },
            ],
            [],  # today's and month's spend lookup
            [{"user_id": "historical", "cost": Decimal("12.34")}],
            [],  # combined all-time requests/tokens lookup
            [],  # all-time token sums lookup
        ]

        _total, rows, _ = await store.list_users()

        assert rows[0]["usage_alltime"] == Decimal("12.34")
        # The all-time cost enrichment reads the user_daily_cost rollup. It is no
        # longer the final fetch (requests/tokens enrichment follow), so match by
        # content rather than position.
        all_sqls = [c.args[0] for c in pg_conn.fetch.call_args_list]
        assert any("FROM user_daily_cost" in sql and "SUM(cost_usd)" in sql for sql in all_sqls)

    async def test_requests_and_tokens_enriched_by_default(self, store, pg_conn):
        # All-time request count and token total are enriched for the visible
        # page even when neither is the sort key, in one statement over the
        # daily rollup and the api_logs rows it has not stored; the token sums
        # in a second one.
        pg_conn.fetchrow.return_value = {"total": 1}
        pg_conn.fetchval.return_value = 0  # no completed day waits to be stored
        pg_conn.fetch.side_effect = [
            [{"status": "active", "cnt": 1}],  # status counts
            [
                {
                    "id": "u1",
                    "email": "u@x.com",
                    "user_name": None,
                    "role": "free",
                    "status": "active",
                    "email_verified": True,
                    "approval_note": None,
                    "reviewed_at": None,
                    "reviewed_by": None,
                    "created_at": None,
                    "last_login_at": None,
                    "key_prefix": None,
                    "key_status": None,
                },
            ],
            [],  # today's and month's spend lookup
            [],  # alltime costs lookup
            [_metrics_row("u1", request_count=42, total_tokens=123456)],
            [
                _token_sums_row(
                    "u1", prompt_tokens=100000, completion_tokens=23456, cache_read_tokens=60000
                )
            ],
        ]

        _total, rows, _ = await store.list_users()

        assert rows[0]["usage_alltime_requests"] == 42
        assert rows[0]["usage_alltime_tokens"] == 123456
        assert rows[0]["usage_alltime_prompt_tokens"] == 100000
        assert rows[0]["usage_alltime_completion_tokens"] == 23456
        assert rows[0]["usage_alltime_cache_read_tokens"] == 60000
        all_sqls = [c.args[0] for c in pg_conn.fetch.call_args_list]
        # Requests count every logged row (the rollup's request_count plus a
        # live COUNT), NOT the billable-only user_daily_cost.requests rollup,
        # so free/zero-cost requests are included.
        totals_sql, sums_sql = [
            sql
            for sql in all_sqls
            if "FROM user_usage_daily d" in sql and "today_cost" not in sql  # not the spend
        ]
        assert "COUNT(*)" in totals_sql and "SUM(l.total_tokens)" in totals_sql
        assert "FROM api_logs l" in totals_sql
        assert "user_daily_cost" not in totals_sql
        # Requests and tokens never wait on the dashboard's fingerprint.
        assert "usage_definition" not in totals_sql
        assert "SUM(l.prompt_tokens)" in sums_sql and "SUM(l.cache_read_tokens)" in sums_sql

    async def test_sort_by_requests_orders_by_request_count(self, store, pg_conn):
        # sort_by=requests joins the rollup-backed totals CTE over the whole
        # filtered set and orders by it; the per-page enrichment is skipped.
        pg_conn.fetchrow.return_value = {"total": 0}
        pg_conn.fetch.side_effect = [[], []]

        await store.list_users(sort_by="requests")

        main_sql = pg_conn.fetch.call_args_list[-1].args[0]
        assert "usage_totals AS" in main_sql
        assert "d.user_id IN (SELECT id FROM filtered_users)" in main_sql
        assert "FROM user_usage_daily d" in main_sql
        assert "ORDER BY COALESCE(ux.request_count, 0) DESC" in main_sql

    async def test_sort_by_tokens_orders_by_token_total(self, store, pg_conn):
        # sort_by=tokens joins the same totals CTE and orders by its tokens.
        pg_conn.fetchrow.return_value = {"total": 0}
        pg_conn.fetch.side_effect = [[], []]

        await store.list_users(sort_by="tokens")

        main_sql = pg_conn.fetch.call_args_list[-1].args[0]
        assert "usage_totals AS" in main_sql
        assert "ORDER BY COALESCE(ux.total_tokens, 0) DESC" in main_sql


class TestSpendThroughTheRollup:
    """Spend today, this month and all time reads the daily rollup, once per list."""

    @pytest.mark.parametrize("window", ["today", "month", "alltime"])
    async def test_a_cost_sort_brings_the_pages_spend(self, store, pg_conn, window):
        # The sort sums every filtered user's spend in its window, and today's
        # and this month's beside it in the same statement: the page's spend
        # is not read again, nor today's rows counted live twice.
        spend = {"today": Decimal("1.5"), "month": Decimal("7"), "alltime": Decimal("40")}
        pg_conn.fetchrow.return_value = {"total": 1}
        pg_conn.fetch.side_effect = [
            [{"status": "active", "cnt": 1}],
            [
                {
                    "id": "u1",
                    **{
                        f"usage_{w}{suffix}": value
                        for w, value in spend.items()
                        if w != "alltime" or window == "alltime"
                        for suffix in ("", "_amount")
                    },
                }
            ],
            [{"user_id": "u1", "cost": Decimal("39"), "cost_amount": Decimal("39")}],
        ]

        _, rows, _ = await store.list_users(sort_by=f"cost_{window}", include_usage_totals=False)

        sqls = [call.args[0] for call in pg_conn.fetch.call_args_list]
        main_sql = sqls[1]
        assert "usage_costs AS (" in main_sql and "FROM user_usage_daily d" in main_sql
        assert f"ORDER BY COALESCE(uc.{window}_cost_amount, 0) DESC" in main_sql
        for w in ("today", "month", "alltime"):
            assert (f"AS {w}_cost_amount" in main_sql) is (w != "alltime" or window == "alltime")
        # No other statement reads spend from the rollup; sorted by all-time
        # spend, the user_daily_cost counter is not read either.
        assert not any("user_usage_daily" in sql for sql in sqls[2:])
        assert len(sqls) == (2 if window == "alltime" else 3)
        row = rows[0]
        for w in ("today", "month"):
            assert row[f"usage_{w}"] == row[f"usage_{w}_amount"] == spend[w]
        alltime = spend["alltime"] if window == "alltime" else Decimal("39")
        assert row["usage_alltime"] == row["usage_alltime_amount"] == alltime

    async def test_the_default_page_reads_its_spend_once(self, store, pg_conn):
        pg_conn.fetchrow.return_value = {"total": 2}
        pg_conn.fetch.side_effect = [
            [{"status": "active", "cnt": 2}],
            [{"id": "u1"}, {"id": "idle"}],
            [
                {
                    "user_id": "u1",
                    "today_cost": None,  # no row today
                    "today_cost_amount": None,
                    "month_cost": Decimal("2.25"),
                    "month_cost_amount": Decimal("15.1155"),
                }
            ],
            [],  # all-time spend from user_daily_cost
        ]

        _, rows, _ = await store.list_users(include_usage_totals=False)

        sqls = [call.args[0] for call in pg_conn.fetch.call_args_list]
        main_sql, spend_sql = sqls[1], sqls[2]
        assert "user_usage_daily" not in main_sql and "api_logs" not in main_sql
        assert "AS today_cost" in spend_sql and "AS month_cost" in spend_sql
        assert "alltime_cost" not in spend_sql
        assert pg_conn.fetch.call_args_list[2].args[1] == ["u1", "idle"]
        by_id = {row["id"]: row for row in rows}
        assert by_id["u1"]["usage_today"] == by_id["u1"]["usage_today_amount"] == 0
        assert by_id["u1"]["usage_month"] == Decimal("2.25")
        assert by_id["u1"]["usage_month_amount"] == Decimal("15.1155")
        # A user without a row this month shows nothing spent.
        assert all(
            by_id["idle"][f"usage_{w}{suffix}"] == 0
            for w in ("today", "month")
            for suffix in ("", "_amount")
        )


class TestDeferredUsageTotals:
    async def test_lightweight_list_does_not_wait_for_lifetime_log_scans(self, store, pg_conn):
        pg_conn.fetchrow.return_value = {"total": 1}
        pg_conn.fetch.side_effect = [
            [{"status": "active", "cnt": 1}],
            [{"id": "u1"}],
            [],  # today's and month's spend
            [],  # all-time spend
        ]
        total, rows, _ = await store.list_users(include_usage_totals=False)
        assert total == 1
        assert rows[0]["usage_alltime_requests"] is None
        assert rows[0]["usage_alltime_tokens"] is None
        assert rows[0]["usage_alltime_prompt_tokens"] is None
        assert rows[0]["usage_alltime_completion_tokens"] is None
        assert rows[0]["usage_alltime_cache_read_tokens"] is None
        sqls = [call.args[0] for call in pg_conn.fetch.call_args_list]
        assert len(sqls) == 4
        # No lifetime request, token or token-sum read; the page's spend reads
        # the rollup only from the month's first day on.
        assert not any("request_count" in sql or "prompt_tokens" in sql for sql in sqls)
        (spend_sql,) = [sql for sql in sqls if "user_usage_daily" in sql]
        assert "MIN(timestamp)" not in spend_sql and "timestamp IS NULL" not in spend_sql

    async def test_bulk_totals_keeps_zero_cost_requests_and_fills_empty_users(self, store, pg_conn):
        pg_conn.fetchval.return_value = 0  # no completed day waits to be stored
        pg_conn.fetch.side_effect = [
            [_metrics_row("u1", request_count=3, total_tokens=7)],
            [_token_sums_row("u1", prompt_tokens=5, completion_tokens=2, cache_read_tokens=4)],
        ]
        result = await store.get_bulk_user_usage_totals(["u1", "empty"])
        assert result == {
            "u1": {
                "requests": 3,
                "tokens": 7,
                "prompt_tokens": 5,
                "completion_tokens": 2,
                "cache_read_tokens": 4,
            },
            "empty": {
                "requests": 0,
                "tokens": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "cache_read_tokens": 0,
            },
        }
        totals_sql, sums_sql = (call.args[0] for call in pg_conn.fetch.call_args_list)
        for sql in (totals_sql, sums_sql):
            assert "FROM user_usage_daily d" in sql and "d.user_id = ANY($1::text[])" in sql
            assert "cost_usd" not in sql
        assert "COUNT(*)" in totals_sql and "SUM(l.total_tokens)" in totals_sql
        # Only the two totals: no turn counts, and no look into tool lists.
        assert "num_turns" not in totals_sql and "jsonb_array_elements" not in totals_sql
        # Requests and tokens never wait on the dashboard's fingerprint.
        assert "usage_definition" not in totals_sql
        assert "SUM(l.prompt_tokens)" in sums_sql and "SUM(l.completion_tokens)" in sums_sql
        assert "SUM(l.cache_read_tokens)" in sums_sql
        # How many completed days the sums would count live, under both fingerprints.
        assert "usage_definition" in pg_conn.fetchval.call_args.args[0]

    @pytest.mark.parametrize(
        ("live_days", "read"),
        [
            (user_usage_rollup.TOKEN_SUMS_MAX_LIVE_DAYS, True),
            (user_usage_rollup.TOKEN_SUMS_MAX_LIVE_DAYS + 1, False),
        ],
    )
    async def test_token_sums_wait_while_many_days_are_not_stored(
        self, store, pg_conn, live_days, read
    ):
        # A change to the dashboard's sums retires every stored day for the
        # token sums at once. Rather than count a page's whole history live,
        # they are not available until the fill has caught up; requests and
        # tokens are read as always.
        pg_conn.fetchval.return_value = live_days
        pg_conn.fetch.side_effect = [
            [_metrics_row("u1", request_count=3, total_tokens=7)],
            [_token_sums_row("u1", prompt_tokens=5, completion_tokens=2, cache_read_tokens=4)],
        ]
        result = await store.get_bulk_user_usage_totals(["u1"])
        sums = (5, 2, 4) if read else (None, None, None)
        assert result == {
            "u1": {
                "requests": 3,
                "tokens": 7,
                **dict(zip(user_usage_rollup.TOKEN_SUMS, sums, strict=True)),
            }
        }
        assert pg_conn.fetch.await_count == (2 if read else 1)

    @pytest.mark.parametrize("sort_by", ["requests", "tokens"])
    async def test_usage_sort_returns_both_metrics_without_enrichment(
        self, store, pg_conn, sort_by
    ):
        # Either usage sort computes both totals in its CTE, so neither needs
        # the per-page enrichment. Only the token sums are left, read per page
        # when the caller asked for the usage totals.
        pg_conn.fetchrow.return_value = {"total": 1}
        pg_conn.fetchval.return_value = 0  # no completed day waits to be stored
        for include in (False, True):
            pg_conn.fetch.side_effect = [
                [{"status": "active", "cnt": 1}],
                [{"id": "u1", "usage_alltime_requests": 4, "usage_alltime_tokens": 8}],
                [],  # today's and month's spend
                [],  # all-time spend
                [_token_sums_row("u1", prompt_tokens=6, completion_tokens=2, cache_read_tokens=3)],
            ]
            pg_conn.fetch.reset_mock()
            _, rows, _ = await store.list_users(sort_by=sort_by, include_usage_totals=include)
            assert rows[0]["usage_alltime_requests"] == 4
            assert rows[0]["usage_alltime_tokens"] == 8
            sums = (
                rows[0]["usage_alltime_prompt_tokens"],
                rows[0]["usage_alltime_completion_tokens"],
                rows[0]["usage_alltime_cache_read_tokens"],
            )
            if include:
                assert sums == (6, 2, 3)
                assert pg_conn.fetch.await_count == 5
                sums_sql = pg_conn.fetch.call_args.args[0]
                # Neither total is read again, only the sums.
                assert "SUM(l.prompt_tokens)" in sums_sql and "COUNT(*)" not in sums_sql
                assert "d.user_id = ANY($1::text[])" in sums_sql
            else:
                assert sums == (None, None, None)
                assert pg_conn.fetch.await_count == 4

    async def test_empty_bulk_does_not_query_logs(self, store, pg_conn):
        assert await store.get_bulk_user_usage_totals([]) == {}
        pg_conn.fetch.assert_not_awaited()
