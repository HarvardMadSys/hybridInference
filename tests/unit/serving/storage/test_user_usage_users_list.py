"""The admin Users list reads from the usage rollup only what it shows.

Its spend today, this month and all time (``cost_windows_sql``) and its lifetime
figures (``metrics_sql``) equal the full scans they replaced: the PostgreSQL
tests hold them to those, ``tests/integration/serving/storage/
test_user_spend_windows_postgres.py`` and ``test_user_usage_rollup_postgres.py``.
These pin what each statement reads.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.storage import user_usage_rollup
from serving.storage.postgres_log import PostgresLogStore

_IDS = "= ANY($1::text[])"
_ALL = "IN (SELECT id FROM filtered_users)"


# ---------------------------------------------------------------------------
# Spend
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("windows", [{"today"}, {"month"}, {"today", "month"}])
def test_without_alltime_nothing_before_the_earliest_window_is_read(windows):
    sql = user_usage_rollup.cost_windows_sql(_IDS, windows)

    # No unbounded part: no rows without a timestamp, no history from the first
    # logged day, and the stored days start at a window's first day.
    assert "timestamp IS NULL" not in sql
    assert "MIN(timestamp)" not in sql
    assert " AND d.day >= " in sql
    # Every window asked for is summed, in both currencies, and no other.
    for window in user_usage_rollup.COST_WINDOWS:
        assert (f"AS {window}_cost," in sql) is (window in windows)
        assert (f"AS {window}_cost_amount" in sql) is (window in windows)


def test_alltime_reads_the_whole_history_once():
    sql = user_usage_rollup.cost_windows_sql(_IDS, {"alltime", "today"})

    assert sql.count("timestamp IS NULL") == 1
    # The days not stored are counted from the first logged day on.
    assert sql.count("MIN(timestamp)") == 1
    assert " AND d.day >= " not in sql


@pytest.mark.parametrize("windows", [set(), {"week"}, {"today", "decade"}])
def test_unknown_or_no_windows_are_refused(windows):
    with pytest.raises(ValueError):
        user_usage_rollup.cost_windows_sql(_IDS, windows)


def test_spend_reads_days_stored_under_both_fingerprints():
    """The sums are the dashboard's: a day stored before them must be counted live."""
    sql = user_usage_rollup.cost_windows_sql(_IDS, {"month"})

    assert f"c.usage_definition = '{user_usage_rollup.USAGE_DEFINITION}'" in sql
    assert f"c.definition = '{user_usage_rollup.DEFINITION}'" in sql


def _stored_part(sql: str) -> str:
    """The part of *sql* that reads the stored days, up to the next part."""
    return sql.split("FROM user_usage_daily d", 1)[1].split("UNION ALL", 1)[0]


@pytest.mark.parametrize(
    "sql",
    [
        user_usage_rollup.cost_windows_sql(_ALL, {"today", "month", "alltime"}),
        user_usage_rollup.metrics_sql(_ALL),
        user_usage_rollup.metrics_sql(_ALL, user_usage_rollup.TOTALS_METRICS),
        user_usage_rollup.token_sums_sql(_ALL),
    ],
    ids=["spend", "metrics", "totals", "token-sums"],
)
def test_the_stored_days_are_summed_per_user_before_the_rest(sql):
    # Grouped with the rows counted live instead, every stored day of every
    # user was sorted, and the sort spilled to disk under a sort of the list.
    assert "GROUP BY d.user_id" in _stored_part(sql)


# ---------------------------------------------------------------------------
# Lifetime figures
# ---------------------------------------------------------------------------


def test_each_figure_reads_only_its_own_metrics():
    every = user_usage_rollup.metrics_sql(_IDS)
    for column, _ in user_usage_rollup.METRICS:
        assert f"SUM({column})::bigint AS {column}" in every

    for columns in (
        user_usage_rollup.TOTALS_METRICS,
        user_usage_rollup.TURN_METRICS,
        user_usage_rollup.ASK_QUESTION_METRICS,
    ):
        sql = user_usage_rollup.metrics_sql(_IDS, columns)
        for column, _ in user_usage_rollup.METRICS:
            assert (f"AS {column}" in sql) is (column in columns), (columns, column)

    # Only the ask-question share looks into each live request's tool list.
    for columns in (user_usage_rollup.TOTALS_METRICS, user_usage_rollup.TURN_METRICS):
        assert "jsonb_array_elements" not in user_usage_rollup.metrics_sql(_IDS, columns)
    ask = user_usage_rollup.metrics_sql(_IDS, user_usage_rollup.ASK_QUESTION_METRICS)
    assert "jsonb_array_elements" in ask
    # And only it reads api_logs_full, for the tool lists the content ring holds.
    for columns in (user_usage_rollup.TOTALS_METRICS, user_usage_rollup.TURN_METRICS):
        sql = user_usage_rollup.metrics_sql(_IDS, columns)
        assert "FROM api_logs l" in sql and "api_logs_full" not in sql
    assert "FROM api_logs_full l" in ask and "FROM api_logs l" not in ask


@pytest.mark.parametrize("columns", [(), ("cost_usd",), ("request_count", "decade")])
def test_unknown_or_no_metrics_are_refused(columns):
    with pytest.raises(ValueError):
        user_usage_rollup.metrics_sql(_IDS, columns)


def test_the_figures_need_no_metric_they_do_not_read():
    averages = user_usage_rollup.turn_averages(
        dict(zip(user_usage_rollup.TURN_METRICS, (6, 3, 2, 2), strict=True))
    )
    share = user_usage_rollup.ask_question_share(
        dict(zip(user_usage_rollup.ASK_QUESTION_METRICS, (4, 1), strict=True))
    )

    assert averages == {"avg_turns": 2.0, "avg_user_turns": 1.0}
    assert share == {"ask_question_fraction": 0.25, "n_requests": 4, "n_ask_requests": 1}


def _pool(conn: MagicMock) -> MagicMock:
    acquire = MagicMock()
    acquire.__aenter__ = AsyncMock(return_value=conn)
    acquire.__aexit__ = AsyncMock(return_value=None)
    pool = MagicMock()
    pool.acquire = MagicMock(return_value=acquire)
    return pool


@pytest.mark.parametrize(
    ("read", "columns", "row", "expected"),
    [
        (
            "get_bulk_user_turn_averages",
            user_usage_rollup.TURN_METRICS,
            {"turns_sum": 9, "turns_count": 3, "user_turns_sum": 0, "user_turns_count": 0},
            {"avg_turns": 3.0, "avg_user_turns": None},
        ),
        (
            "get_bulk_user_ask_question_fractions",
            user_usage_rollup.ASK_QUESTION_METRICS,
            {"early_requests": 2, "early_ask_requests": 1},
            {"ask_question_fraction": 0.5, "n_requests": 2, "n_ask_requests": 1},
        ),
    ],
)
async def test_the_bulk_reads_ask_for_their_own_metrics(read, columns, row, expected):
    conn = MagicMock()
    conn.execute = AsyncMock()
    conn.fetch = AsyncMock(return_value=[{"user_id": "u1", **row}])
    store = PostgresLogStore(_pool(conn))

    result = await getattr(store, read)(["u1"])

    assert result == {"u1": expected}
    (sql, ids), _ = conn.fetch.call_args
    assert sql == user_usage_rollup.metrics_sql(_IDS, columns)
    assert ids == ["u1"]
