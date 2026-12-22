"""Daily per-user rollup behind the admin Users table's usage columns.

The Users table shows each user's all-time request count, token total, average
turns, average user turns and ask-question share, and can sort by the first two.
It also shows input, output and cache-read token sums (see below).
All used to be computed straight off ``api_logs`` -- every row a user ever
logged, on every page load. On staging that was about 8.4 million rows for 30
users: the list took 8 to 38 seconds and sometimes hit the proxy's 30-second
limit. Yet only the newest day's rows can still change.

So completed UTC days are counted once into ``user_usage_daily`` (one row per
user with traffic that day) and ``user_usage_daily_coverage`` (one row per
counted day, quiet days included), both created with ``api_logs`` by the
schema migrations. A total is the stored days plus what is still
counted from ``api_logs`` on each read:

- the days from :data:`SETTLED_DAY_SQL` on, normally just today;
- rows with no timestamp;
- any earlier day with no coverage row: not yet filled, or invalidated by a
  delete. Such a day is counted live rather than left out, so a total never
  depends on whether the job has run.

All three parts are read in one statement, so they come from one snapshot: a
day a fill or an invalidation moves between the stored and live parts mid-read
is never counted twice or missed.

What a day stores is :data:`METRICS`, one SQL definition shared by the fill and
the live parts. Each is a count or a sum, so days add up: an average is stored
as its sum and count, a share as its two counts. They match the queries they
replace: every logged row with a ``user_id``, free and failed requests
included, missing token counts as zero, and averages over the rows that
recorded a turn count. ``user_daily_cost.requests`` is not a substitute: it
only counts billable requests.

A coverage row records the :data:`DEFINITION` it was counted under. A day
counted under any other -- before a metric was added, or before the ask-question
tool list changed -- is not stored as far as reads are concerned: it is counted
live and filled again.

The user dashboard's sums (``/user/usage``: cost and token sums for today, the
rolling week, this month and all time) are stored in the same rows,
:data:`USAGE_METRICS`, under a fingerprint of their own,
:data:`USAGE_DEFINITION`, kept in the coverage row's ``usage_definition``. The
dashboard reads a day from the table only when both fingerprints are current
(:func:`fetch_usage_windows`, and :func:`fetch_usage_days` for its activity,
``/user/usage/activity``, the same sums day by day, so that a span's days add up
to the windows' totals); the admin reads above need only theirs, so the
sums could be added without retiring the days already stored for them. A fill
always writes every column and both fingerprints. The Users table's input,
output and cache-read token sums, :data:`TOKEN_SUMS`, are three of these, read
like the dashboard's (:func:`token_sums_sql`) in a statement of their own: its
request and token totals never depend on the usage fingerprint, and while many
days wait to be stored again the sums read as not available rather than being
counted live for a whole page (:func:`fetch_token_sums`).

The Users table's spend today, this month and all time is two more of them,
``cost_usd`` and ``cost_amount``, read like the dashboard's for many users at
once (:func:`cost_windows_sql`): beside each listed user, and over every
filtered user to sort by one of the three. Summed off ``api_logs``, each row
was read from the table, as ``cost_amount`` is in no index: every row of the
month for each page, and the whole log for the all-time sort.

Days reach the table through :func:`fill_days`, called by the hourly job and a
backfill at startup. Every fill, invalidation and purge holds one
transaction-scoped advisory lock, and a fill re-reads whether its day is still
missing once it holds it.

Deletes are the one way a completed day changes. "Clear errors" invalidates the
days it deleted rows from, in the delete's own transaction
(:func:`invalidate_days`): were the two separate, a failed invalidation would
leave a day marked counted with the deleted rows in it, and nothing would ever
count it again. Unlike the anonymous request volume
rollup, these rows name a user, so a hard delete removes them in the same
transaction that purges the user's ``api_logs`` rows (:func:`purge_user`).
"""

from __future__ import annotations

import hashlib
import time
from datetime import UTC, date, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    import asyncpg

logger = get_logger(__name__)

# Held by every write to the two tables (see the module docstring). A constant
# 64-bit key, so writers on every replica serialize on the same lock.
ADVISORY_LOCK_KEY = 0x757372757367  # ascii "usrusg" packed

# The first day still counted live. A row's timestamp is taken when its log
# write starts, and the write can commit a little later, so a day is stored only
# once it has been over for an hour.
SETTLED_DAY_SQL = "(date_trunc('day', (NOW() - interval '1 hour') AT TIME ZONE 'UTC'))::date"

#: How long each statement of one day's fill may take, in seconds, instead of
#: the general pool's minute: counting a busy day reads all of its rows, and
#: waiting for the advisory lock may mean waiting out another writer's day.
#: Generous, not unbounded, so a wedged fill is still abandoned.
FILL_DAY_TIMEOUT_SEC = 600.0

#: A day whose fill failed is not tried again for this long, doubling with each
#: failure in a row up to :data:`FILL_RETRY_MAX_SEC`: a day that cannot be
#: filled costs a try an hour at first and a try a day at most, rather than
#: :data:`FILL_DAY_TIMEOUT_SEC` of the database every hour. Per process; a
#: restart tries every day again.
FILL_RETRY_FIRST_SEC = 3600.0
FILL_RETRY_MAX_SEC = 86400.0

# Day -> (failures in a row, monotonic time before which it is not tried again).
_failed_days: dict[date, tuple[int, float]] = {}


# Ask-question adoption is measured over each user's *early-conversation*
# requests only -- those with ``num_turns <= ASK_QUESTION_TURN_CAP``. Agentic
# clients re-send the same tool manifest on every turn, so a single long
# conversation would otherwise dominate the per-request count; capping to the
# opening turns approximates one observation per conversation. The manifest is
# fixed within a conversation (an ask tool present at turn 1 is present
# throughout), so the opening turns are representative of the whole trajectory.
ASK_QUESTION_TURN_CAP = 5

# Tool names (lower-cased) that count as an ask-the-user clarifying tool, matched
# against both the OpenAI (``function.name``) and Anthropic (``name``) tool
# shape. Deliberately broad -- it spans the coding-agent clients we serve
# (e.g. Claude Code's ``AskUserQuestion``, plus ``question`` /
# ``ask_followup_question`` / ``vscode_askquestions`` and the ``ask_user_*``
# variants).
ASK_QUESTION_TOOL_NAMES: tuple[str, ...] = (
    "question",
    "askuserquestion",
    "ask_user_question",
    "ask_user_questions",
    "ask_followup_question",
    "vscode_askquestions",
)


def _text_array(values: tuple[str, ...]) -> str:
    quoted = ", ".join("'" + value.replace("'", "''") + "'" for value in values)
    return f"ARRAY[{quoted}]::text[]"


# What a day stores per user: ``(column, aggregate over api_logs rows as l)``.
# The fill and every live part of a read use these same expressions. The fill,
# and a read that counts ``early_ask_requests``, read ``l`` from
# ``api_logs_full`` (:data:`METRICS_SOURCE`): that count needs the tool list,
# which the content ring holds for rows the gateway wrote since it moved there.
# Changing an expression's text changes the fingerprint below and has every
# stored day counted again, so the source changes instead.
METRICS: tuple[tuple[str, str], ...] = (
    ("request_count", "COUNT(*)"),
    ("total_tokens", "COALESCE(SUM(l.total_tokens), 0)"),
    # AVG(num_turns) as a sum and a count: non-chat rows record no turn count.
    ("turns_sum", "COALESCE(SUM(l.num_turns), 0)"),
    ("turns_count", "COUNT(l.num_turns)"),
    ("user_turns_sum", "COALESCE(SUM(l.num_user_turns), 0)"),
    ("user_turns_count", "COUNT(l.num_user_turns)"),
    ("early_requests", f"COUNT(*) FILTER (WHERE l.num_turns <= {ASK_QUESTION_TURN_CAP})"),
    (
        "early_ask_requests",
        f"""COUNT(*) FILTER (
            WHERE l.num_turns <= {ASK_QUESTION_TURN_CAP}
              AND jsonb_typeof(l.tools) = 'array'
              AND EXISTS (
                  SELECT 1 FROM jsonb_array_elements(l.tools) AS t
                  WHERE lower(COALESCE(t->'function'->>'name', t->>'name'))
                        = ANY({_text_array(ASK_QUESTION_TOOL_NAMES)})
              )
        )""",
    ),
)
_COLUMNS = [column for column, _ in METRICS]
_AGGREGATES = ", ".join(expression for _, expression in METRICS)

#: Where :data:`METRICS` read their rows. The view costs nothing beyond
#: ``api_logs`` for the columns other than the tool list.
METRICS_SOURCE = "api_logs_full"

# Fingerprint of :data:`METRICS`, recorded with each counted day. Any change to
# what a day stores changes it, and the days counted before are filled again.
DEFINITION = hashlib.sha256(repr(METRICS).encode()).hexdigest()[:16]
_CURRENT = f"'{DEFINITION}'"

# The user dashboard's sums, stored beside :data:`METRICS` in the same rows: what
# its windows add up besides the request count (``request_count`` above). The
# sums of a day are exactly what summing its rows gives: SUM skips NULLs, so a
# token count a row lacks adds nothing. Cache tokens are a subset of
# ``prompt_tokens``; whether ``reasoning_tokens`` is inside ``completion_tokens``
# depends on the provider. A NULL ``reasoning_tokens`` means the upstream
# reported no count (a native Anthropic upstream never does; thinking is inside
# its output), so the rows that report one are counted too: a day where none
# does stores 0 with ``reasoning_tokens_known`` 0, and a window where every day
# says so reads "unknown", not 0, while a partial sum can be labelled as such.
USAGE_METRICS: tuple[tuple[str, str], ...] = (
    ("cost_usd", "COALESCE(SUM(l.cost_usd), 0)"),
    ("prompt_tokens", "COALESCE(SUM(l.prompt_tokens), 0)"),
    ("completion_tokens", "COALESCE(SUM(l.completion_tokens), 0)"),
    ("cache_read_tokens", "COALESCE(SUM(l.cache_read_tokens), 0)"),
    ("cache_write_tokens", "COALESCE(SUM(l.cache_write_tokens), 0)"),
    ("reasoning_tokens", "COALESCE(SUM(l.reasoning_tokens), 0)"),
    ("reasoning_tokens_known", "COUNT(l.reasoning_tokens)"),
    # The native ledger amount of ``cost_usd`` (``0022_ledger_currency``):
    # what the dashboard reports on a non-USD ledger, exact. A row the
    # offline currency migration predates carries its USD value.
    ("cost_amount", "COALESCE(SUM(COALESCE(l.cost_amount, l.cost_usd)), 0)"),
)

# Fingerprint of :data:`USAGE_METRICS`, recorded with each counted day in the
# coverage row's ``usage_definition``. Its own, so adding a sum retires only the
# dashboard's reading of the stored days, not the admin columns'. The Users
# table's token sums (:data:`TOKEN_SUMS`) are dashboard sums: after a change
# here they read as not available until the fill has stored the days again
# (:func:`fetch_token_sums`), while its request and token totals are unaffected.
USAGE_DEFINITION = hashlib.sha256(repr(USAGE_METRICS).encode()).hexdigest()[:16]
_CURRENT_USAGE = f"'{USAGE_DEFINITION}'"

# Everything a fill writes: both groups.
_FILL_COLUMNS = [column for column, _ in METRICS + USAGE_METRICS]
_FILL_AGGREGATES = ", ".join(expression for _, expression in METRICS + USAGE_METRICS)

# A coverage row (alias c) under which a day's stored sums may be read.
_USAGE_COVERED = f"c.definition = {_CURRENT} AND c.usage_definition = {_CURRENT_USAGE}"


def _day_start(day_sql: str) -> str:
    """The UTC midnight starting *day_sql* (a ``date`` expression), as timestamptz."""
    return f"(({day_sql})::timestamp AT TIME ZONE 'UTC')"


# A day recorded with ``content_ring_aware = FALSE`` (by an older release during
# a rollback) is repairable for ``early_ask_requests`` only when the content
# ring still holds tool sets for that day *and* ``api_logs`` still holds every
# counted row of that day. Timestamp-based archive/prune jobs can delete part of
# a UTC day from ``api_logs`` while the day's ring slot has not expired yet;
# checking per-user row counts against ``user_usage_daily.request_count`` keeps
# partially pruned days intact instead of recounting over incomplete logs.
def _day_raw_complete_sql(day_sql: str) -> str:
    start, end = _day_start(day_sql), _day_start(f"({day_sql} + 1)")
    return (
        f"NOT EXISTS ("
        f"SELECT 1 "
        f"FROM (SELECT user_id, request_count FROM user_usage_daily WHERE day = {day_sql}) stored "
        f"FULL OUTER JOIN ("
        f"SELECT raw.user_id, COUNT(*) AS n "
        f"FROM api_logs raw "
        f"WHERE raw.timestamp >= {start} AND raw.timestamp < {end} "
        f"AND raw.user_id IS NOT NULL "
        f"GROUP BY raw.user_id"
        f") live USING (user_id) "
        f"WHERE COALESCE(stored.request_count, 0) <> COALESCE(live.n, 0)"
        f")"
    )


def _ring_stale_sql(coverage_alias: str, day_sql: str) -> str:
    return (
        f"(NOT {coverage_alias}.content_ring_aware "
        f"AND EXISTS ("
        f"SELECT 1 FROM api_log_content r "
        f"WHERE r.slot = api_log_content_slot({_day_start(day_sql)}) "
        f"AND r.day = {day_sql} "
        f"AND r.tool_set_hash IS NOT NULL"
        f") "
        f"AND {_day_raw_complete_sql(day_sql)})"
    )


_ASK_COVERED = f"c.definition = {_CURRENT} AND NOT {_ring_stale_sql('c', 'c.day')}"
_FILL_COVERED = f"{_USAGE_COVERED} AND NOT {_ring_stale_sql('c', 'c.day')}"


def _gap_days_sql(covered: str) -> str:
    return f"""
SELECT g.day::date AS day
FROM generate_series(
    (SELECT (MIN(timestamp) AT TIME ZONE 'UTC')::date FROM api_logs)::timestamp,
    ({SETTLED_DAY_SQL} - 1)::timestamp,
    interval '1 day'
) AS g(day)
WHERE NOT EXISTS (
    SELECT 1 FROM user_usage_daily_coverage c
    WHERE c.day = g.day::date AND {covered}
)
"""


def _gap_runs_from_days_sql(gap_days_sql: str) -> str:
    return f"""
SELECT MIN(day) AS first_day, MAX(day) + 1 AS end_day
FROM (
    SELECT day, day - (ROW_NUMBER() OVER (ORDER BY day))::int AS run
    FROM ({gap_days_sql}) gap_days
) ranked
GROUP BY run
"""


# Days before the settled one that have no coverage row, from the first logged
# day on. ``MIN(timestamp)`` is one probe of ``idx_api_logs_timestamp``.
_GAP_DAYS_SQL = _gap_days_sql(f"c.definition = {_CURRENT}")

# The gap days as runs of consecutive days, ``[first_day, end_day)``: a day
# minus its rank is the same for every day of one run. Before the first backfill
# every day is a gap, and one range per user reads far faster than a range per
# day.
_GAP_RUNS_SQL = _gap_runs_from_days_sql(_GAP_DAYS_SQL)

# For ``early_ask_requests``, days an older release filled during a rollback
# while ring-stored tool sets exist are counted live until refilled.
_ASK_GAP_RUNS_SQL = _gap_runs_from_days_sql(_gap_days_sql(_ASK_COVERED))


#: The :data:`METRICS` behind each figure of the Users table: its all-time
#: request and token totals, its average turns and its ask-question share.
TOTALS_METRICS: tuple[str, ...] = ("request_count", "total_tokens")
TURN_METRICS: tuple[str, ...] = ("turns_sum", "turns_count", "user_turns_sum", "user_turns_count")
ASK_QUESTION_METRICS: tuple[str, ...] = ("early_requests", "early_ask_requests")


def _metric_columns(columns: Iterable[str] | None) -> list[str]:
    """The :data:`METRICS` columns *columns* names, in their order; every one for None."""
    if columns is None:
        return list(_COLUMNS)
    asked = set(columns)
    unknown = asked - set(_COLUMNS)
    if unknown or not asked:
        raise ValueError(f"unknown or no metrics: {sorted(unknown) or 'none'}")
    return [column for column in _COLUMNS if column in asked]


def metrics_sql(user_match: str, columns: Iterable[str] | None = None) -> str:
    """SQL for ``user_id`` and each of *columns* of :data:`METRICS`, per matching user.

    Every column when *columns* is None. Only those asked for are counted: the
    ask-question count looks into the tool list of each early request counted
    live, which no other figure needs.

    *user_match* completes ``<column> {user_match}`` for the users wanted, e.g.
    ``"= ANY($1::text[])"`` or ``"IN (SELECT id FROM filtered_users)"``. Users
    with no logged rows are absent from the result. Each live part is a range on
    ``(user_id, timestamp)``, which ``idx_api_logs_user_cost`` serves. The gap
    runs are joined ``LATERAL``, one bounded range scan per run: the planner
    cannot size the gap list (it guessed 500 days where there were none) and,
    joined plainly, answered with a scan of the whole table.

    Raises:
        ValueError: *columns* is empty or names a column not in :data:`METRICS`.
    """
    wanted = _metric_columns(columns)
    aggregates = ", ".join(dict(METRICS)[column] for column in wanted)
    # Only the ask-question count reads the tool list, which api_logs_full puts
    # back from the content ring; every other figure reads api_logs itself.
    needs_tools = "early_ask_requests" in wanted
    source = METRICS_SOURCE if needs_tools else "api_logs"
    covered = _ASK_COVERED if needs_tools else f"c.definition = {_CURRENT}"
    gap_runs = _ASK_GAP_RUNS_SQL if needs_tools else _GAP_RUNS_SQL
    return _summed_sql(user_match, wanted, aggregates, covered, gap_runs, source=source)


def _summed_sql(
    user_match: str,
    columns: Iterable[str],
    aggregates: str,
    covered: str,
    gap_runs: str,
    *,
    source: str = "api_logs",
) -> str:
    """All-time sums of *columns* per matching user, as :func:`metrics_sql` describes.

    The stored days are those whose coverage row (alias ``c``) meets *covered*,
    summed per user before they meet the other parts: grouped with them, every
    stored day of every user was sorted, which spilled to disk when the whole
    list was summed for a sort. Counted live with *aggregates*, one expression
    per column, over *source* rows: the days from the settled one on, the rows
    without a timestamp, and the runs of *gap_runs*, which must be exactly the
    earlier days *covered* leaves out.
    """
    columns = list(columns)
    stored_columns = ", ".join(f"SUM(d.{column}) AS {column}" for column in columns)
    summed = ", ".join(f"SUM({column})::bigint AS {column}" for column in columns)
    return f"""
SELECT user_id, {summed}
FROM (
    SELECT d.user_id, {stored_columns}
    FROM user_usage_daily d
    JOIN user_usage_daily_coverage c ON c.day = d.day AND {covered}
    WHERE d.user_id {user_match} AND d.day < {SETTLED_DAY_SQL}
    GROUP BY d.user_id
    UNION ALL
    SELECT l.user_id, {aggregates}
    FROM {source} l
    WHERE l.user_id {user_match} AND l.timestamp >= {_day_start(SETTLED_DAY_SQL)}
    GROUP BY l.user_id
    UNION ALL
    SELECT l.user_id, {aggregates}
    FROM {source} l
    WHERE l.user_id {user_match} AND l.timestamp IS NULL
    GROUP BY l.user_id
    UNION ALL
    SELECT counted.*
    FROM ({gap_runs}) gap
    CROSS JOIN LATERAL (
        SELECT l.user_id, {aggregates}
        FROM {source} l
        WHERE l.user_id {user_match}
          AND l.timestamp >= {_day_start("gap.first_day")}
          AND l.timestamp < {_day_start("gap.end_day")}
        GROUP BY l.user_id
    ) counted
) parts
GROUP BY user_id
"""


_METRICS_FOR_IDS_SQL = metrics_sql("= ANY($1::text[])")


def request_counts_sql(user_match: str) -> str:
    """SQL for ``user_id``, ``day`` and ``request_count`` in a span of UTC days.

    One row for each matching user and each UTC ``day`` (``date``) with a
    logged request, so that a caller can drop the days it does not count.
    ``$1`` and ``$2`` are the first and the last day of the span (``date``).
    The three parts of :func:`metrics_sql` that have a day, each held to the
    span: the stored days, the days from the settled one on, and the days with
    no coverage row. A row with no timestamp is in no day and is not counted.
    """
    first, end = _day_start("$1::date"), _day_start("$2::date + 1")
    day = "(l.timestamp AT TIME ZONE 'UTC')::date"
    return f"""
SELECT user_id, day, SUM(request_count)::bigint AS request_count
FROM (
    SELECT d.user_id, d.day, d.request_count
    FROM user_usage_daily d
    JOIN user_usage_daily_coverage c ON c.day = d.day AND c.definition = {_CURRENT}
    WHERE d.user_id {user_match}
      AND d.day >= $1::date AND d.day <= $2::date AND d.day < {SETTLED_DAY_SQL}
    UNION ALL
    SELECT l.user_id, {day}, COUNT(*)
    FROM api_logs l
    WHERE l.user_id {user_match}
      AND l.timestamp >= GREATEST({_day_start(SETTLED_DAY_SQL)}, {first})
      AND l.timestamp < {end}
    GROUP BY 1, 2
    UNION ALL
    SELECT counted.*
    FROM ({_GAP_RUNS_SQL}) gap
    CROSS JOIN LATERAL (
        SELECT l.user_id, {day}, COUNT(*)
        FROM api_logs l
        WHERE l.user_id {user_match}
          AND l.timestamp >= GREATEST({_day_start("gap.first_day")}, {first})
          AND l.timestamp < LEAST({_day_start("gap.end_day")}, {end})
        GROUP BY 1, 2
    ) counted
    WHERE gap.end_day > $1::date AND gap.first_day <= $2::date
) parts
GROUP BY user_id, day
"""


# Run inside the transaction of any statement using :func:`metrics_sql`,
# :func:`request_counts_sql` or a
# fill. The planner's guess at the gap days, or at a day's rows, puts the cost
# far above what is read, enough to trigger JIT compilation -- seconds spent
# compiling scans that take milliseconds.
NO_JIT_SQL = "SET LOCAL jit = off"

# Filling one completed UTC day reads ``api_logs`` directly and joins that
# single day's slot of ``api_log_content`` and ``api_log_tool_sets``. Passing
# the day's slot as a non-correlated expression lets PostgreSQL prune both
# tables to one partition at plan time (avoiding locks on all 48 ring
# partitions) and evaluates the ask-question tool predicate once per distinct
# tool set rather than twice per request row through ``api_logs_full``.
_ASK_TOOLS_ARRAY = _text_array(ASK_QUESTION_TOOL_NAMES)
_FILL_DAY_AGGREGATES = ", ".join(
    (
        f"""COUNT(*) FILTER (
            WHERE l.num_turns <= {ASK_QUESTION_TURN_CAP}
              AND (
                  (l.tools IS NOT NULL
                   AND jsonb_typeof(l.tools) = 'array'
                   AND EXISTS (
                       SELECT 1 FROM jsonb_array_elements(l.tools) AS t
                       WHERE lower(COALESCE(t->'function'->>'name', t->>'name'))
                             = ANY({_ASK_TOOLS_ARRAY})
                   ))
                  OR (l.tools IS NULL AND COALESCE(dt.is_ask, FALSE))
              )
        )"""
        if column == "early_ask_requests"
        else expression
    )
    for column, expression in METRICS + USAGE_METRICS
)

_FILL_DAY_SQL = f"""
WITH day_tools AS (
    SELECT t.user_key,
           t.hash,
           (jsonb_typeof(t.tools) = 'array'
            AND EXISTS (
                SELECT 1 FROM jsonb_array_elements(t.tools) AS e
                WHERE lower(COALESCE(e->'function'->>'name', e->>'name'))
                      = ANY({_ASK_TOOLS_ARRAY})
            )) AS is_ask
    FROM api_log_tool_sets t
    WHERE t.slot = api_log_content_slot({_day_start("$1::date")})
      AND t.day = $1::date
)
INSERT INTO user_usage_daily (user_id, day, {", ".join(_FILL_COLUMNS)})
SELECT l.user_id, $1::date, {_FILL_DAY_AGGREGATES}
FROM api_logs l
LEFT JOIN api_log_content c
  ON c.slot = api_log_content_slot({_day_start("$1::date")})
 AND c.log_id = l.id
 AND l.tools IS NULL
 AND l.num_turns <= {ASK_QUESTION_TURN_CAP}
LEFT JOIN day_tools dt
  ON dt.user_key = c.user_key
 AND dt.hash = c.tool_set_hash
WHERE l.timestamp >= {_day_start("$1::date")}
  AND l.timestamp < {_day_start("$1::date + 1")}
  AND l.user_id IS NOT NULL
GROUP BY l.user_id
"""

_MARK_FILLED_SQL = f"""
INSERT INTO user_usage_daily_coverage (day, definition, usage_definition, content_ring_aware)
VALUES ($1, {_CURRENT}, {_CURRENT_USAGE}, TRUE)
ON CONFLICT (day) DO UPDATE SET
    definition = EXCLUDED.definition,
    usage_definition = EXCLUDED.usage_definition,
    content_ring_aware = TRUE,
    completed_at = NOW()
"""

# True when *day* lacks current (definition, usage_definition) coverage and must
# be filled from scratch; False when it is already covered and only needs an
# incremental repair of ``early_ask_requests`` from the content ring.
_DAY_NEEDS_FULL_FILL_SQL = f"""
SELECT NOT EXISTS (
    SELECT 1 FROM user_usage_daily_coverage c
    WHERE c.day = $1::date AND {_USAGE_COVERED}
)
"""

# Incremental repair for a day an older release filled during a rollback:
# verifies raw ``api_logs`` completeness, computes the ring-stored ask-question
# delta (rows where ``api_logs.tools IS NULL``), updates ``early_ask_requests``
# in place, and marks ``content_ring_aware = TRUE`` all within ONE statement so
# every step reads the exact same MVCC snapshot. A concurrent timestamp-based
# prune either commits before the snapshot (completeness fails -> no rows
# updated, ``content_ring_aware`` stays FALSE) or after it (both the check and
# the delta see the complete day). Never deletes or overwrites
# ``request_count``, ``total_tokens``, ``cost_usd`` or any other column.
_REPAIR_RING_ASK_SQL = f"""
WITH raw_complete AS (
    SELECT EXISTS (
               SELECT 1 FROM api_log_content r
               WHERE r.slot = api_log_content_slot({_day_start("$1::date")})
                 AND r.day = $1::date
                 AND r.tool_set_hash IS NOT NULL
           )
           AND {_day_raw_complete_sql("$1::date")} AS ok
),
day_tools AS (
    SELECT t.user_key,
           t.hash,
           (jsonb_typeof(t.tools) = 'array'
            AND EXISTS (
                SELECT 1 FROM jsonb_array_elements(t.tools) AS e
                WHERE lower(COALESCE(e->'function'->>'name', e->>'name'))
                      = ANY({_ASK_TOOLS_ARRAY})
            )) AS is_ask
    FROM api_log_tool_sets t
    WHERE (SELECT ok FROM raw_complete)
      AND t.slot = api_log_content_slot({_day_start("$1::date")})
      AND t.day = $1::date
),
ring_deltas AS (
    SELECT l.user_id,
           COUNT(*)::bigint AS ring_ask_requests
    FROM api_logs l
    JOIN api_log_content c
      ON c.slot = api_log_content_slot({_day_start("$1::date")})
     AND c.log_id = l.id
    JOIN day_tools dt
      ON dt.user_key = c.user_key
     AND dt.hash = c.tool_set_hash
    WHERE (SELECT ok FROM raw_complete)
      AND l.timestamp >= {_day_start("$1::date")}
      AND l.timestamp < {_day_start("$1::date + 1")}
      AND l.user_id IS NOT NULL
      AND l.tools IS NULL
      AND l.num_turns <= {ASK_QUESTION_TURN_CAP}
      AND dt.is_ask
    GROUP BY l.user_id
),
updated_daily AS (
    UPDATE user_usage_daily d
    SET early_ask_requests = LEAST(
            d.early_requests,
            d.early_ask_requests + ring_deltas.ring_ask_requests
        )
    FROM ring_deltas
    WHERE (SELECT ok FROM raw_complete)
      AND d.day = $1::date
      AND d.user_id = ring_deltas.user_id
    RETURNING d.user_id
),
marked AS (
    UPDATE user_usage_daily_coverage
    SET content_ring_aware = TRUE,
        completed_at = NOW()
    WHERE (SELECT ok FROM raw_complete)
      AND day = $1::date
      AND definition = {_CURRENT}
      AND usage_definition = {_CURRENT_USAGE}
      AND NOT content_ring_aware
    RETURNING day
)
SELECT EXISTS (SELECT 1 FROM marked) AND (SELECT COUNT(*) FROM updated_daily) >= 0 AS repaired
"""

# Whether *day* still needs filling, decided under the lock: not counted, under
# both current fingerprints (and ring-aware when the ring holds tools for a
# complete day), by another writer meanwhile, and still before the settled day.
_DAY_DUE_SQL = f"""
SELECT $1::date < {SETTLED_DAY_SQL}
   AND NOT EXISTS (
       SELECT 1 FROM user_usage_daily_coverage c
       WHERE c.day = $1::date AND {_FILL_COVERED}
   )
"""

# The days a backfill fills: before the settled day, from the first logged day
# on, without a current ring-aware coverage row.
_FILL_GAP_DAYS_SQL = _gap_days_sql(_FILL_COVERED)

# Days the token sums (which never read tool lists) would count live.
_USAGE_GAP_DAYS_SQL = _gap_days_sql(_USAGE_COVERED)


async def fetch_metrics(
    conn: asyncpg.Connection, user_ids: list[str], columns: Iterable[str] | None = None
) -> dict[str, dict[str, int]]:
    """All-time *columns* of :data:`METRICS` for each of *user_ids* with any logged row.

    Every column when *columns* is None; see :func:`metrics_sql`.
    """
    if not user_ids:
        return {}
    wanted = _metric_columns(columns)
    sql = _METRICS_FOR_IDS_SQL if columns is None else metrics_sql("= ANY($1::text[])", wanted)
    async with conn.transaction():
        await conn.execute(NO_JIT_SQL)
        rows = await conn.fetch(sql, user_ids)
    return {row["user_id"]: {column: int(row[column]) for column in wanted} for row in rows}


def turn_averages(metrics: dict[str, int]) -> dict[str, float | None]:
    """``avg_turns`` / ``avg_user_turns`` from one user's :data:`METRICS`."""
    return {
        "avg_turns": (
            metrics["turns_sum"] / metrics["turns_count"] if metrics["turns_count"] else None
        ),
        "avg_user_turns": (
            metrics["user_turns_sum"] / metrics["user_turns_count"]
            if metrics["user_turns_count"]
            else None
        ),
    }


def ask_question_share(metrics: dict[str, int]) -> dict[str, float | int | None]:
    """The ask-question share from one user's :data:`METRICS`."""
    n_requests, n_ask = metrics["early_requests"], metrics["early_ask_requests"]
    return {
        "ask_question_fraction": (n_ask / n_requests) if n_requests else None,
        "n_requests": n_requests,
        "n_ask_requests": n_ask,
    }


# -- the user dashboard's windows ---------------------------------------------

#: The dashboard's windows (``/user/usage``). ``today`` and ``month`` start at
#: 00:00 UTC, when the daily quota resets; ``week`` is the last 7 days, rolling;
#: ``alltime`` is every row, those without a timestamp included.
USAGE_WINDOWS: tuple[str, ...] = ("today", "week", "month", "alltime")

# What a window reports: its request count, then the sums; and, for the parts
# counted live, the same aggregates a fill stores.
_USAGE_COLUMNS = ("request_count", *(column for column, _ in USAGE_METRICS))
_USAGE_AGGREGATES = ", ".join(
    f"{dict(METRICS + USAGE_METRICS)[column]} AS {column}" for column in _USAGE_COLUMNS
)

# Where each window starts: the instants the full-history query compared
# ``api_logs.timestamp`` against, verbatim. Today and the month start at a UTC
# midnight, so a row is inside them exactly when its UTC day is on or after
# theirs. The week starts at an arbitrary instant: its first day is only partly
# inside it, and is counted live from that instant to its end (the "head").
_TODAY_START = "(date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')"
_MONTH_START = "(date_trunc('month', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')"
_WEEK_START = "(NOW() - INTERVAL '7 days')"


def _utc_day(instant_sql: str) -> str:
    """The UTC day of a timestamptz expression."""
    return f"(({instant_sql}) AT TIME ZONE 'UTC')::date"


_TODAY = _utc_day(_TODAY_START)
_MONTH = _utc_day(_MONTH_START)
_WEEK_FIRST_DAY = f"({_utc_day(_WEEK_START)} + 1)"
# The first whole UTC day each window counts. The settled day is never earlier
# than the week's: it is an hour ago, the week's is six days later than seven
# days ago, so the stored and live parts below always cover it.
_FIRST_DAY = {"today": _TODAY, "week": _WEEK_FIRST_DAY, "month": _MONTH}

# Which rows of the parts (alias p) count towards each window. A part's ``day``
# is a UTC day, NULL for the rows without a timestamp and for the week's head.
_WINDOW_FILTER = {
    "today": f"NOT p.head AND p.day >= {_TODAY}",
    "week": f"p.head OR p.day >= {_WEEK_FIRST_DAY}",
    "month": f"NOT p.head AND p.day >= {_MONTH}",
    "alltime": "NOT p.head",
}

# The day a live row is on.
_ROW_DAY = "(l.timestamp AT TIME ZONE 'UTC')::date"

# The user's first logged day: where all-time's days not stored can start.
_USER_FIRST_DAY = (
    "SELECT (MIN(timestamp) AT TIME ZONE 'UTC')::date FROM api_logs WHERE user_id = $1"
)


def _usage_gap_runs_sql(first_day: str) -> str:
    """The days from *first_day* to the settled day not stored under both fingerprints.

    As runs ``[first_day, end_day)`` of consecutive days, one range scan each.
    """
    return f"""
SELECT MIN(day) AS first_day, MAX(day) + 1 AS end_day
FROM (
    SELECT day, day - (ROW_NUMBER() OVER (ORDER BY day))::int AS run
    FROM (
        SELECT g.day::date AS day
        FROM generate_series(
            ({first_day})::timestamp, ({SETTLED_DAY_SQL} - 1)::timestamp, interval '1 day'
        ) AS g(day)
        WHERE NOT EXISTS (
            SELECT 1 FROM user_usage_daily_coverage c
            WHERE c.day = g.day::date AND {_USAGE_COVERED}
        )
    ) gap_days
) ranked
GROUP BY run
"""


def usage_windows_sql(windows: Iterable[str]) -> str:
    """One statement summing ``$1``'s usage over each of *windows*.

    Columns ``<window>__<column>`` for each window and each of the request
    count and :data:`USAGE_METRICS`; NULL where a window has no row. Every part
    is per UTC day, so a day is counted once whichever windows include it:

    - the stored days before the settled one, from the earliest first day a
      window asks for (every stored day for ``alltime``);
    - the days from the settled one on, counted live;
    - earlier days not stored under both fingerprints, counted live in runs,
      one range scan of the user's rows each;
    - for ``alltime``, the rows without a timestamp;
    - for ``week``, its partial first day, live, from the window's start.

    Only what the windows asked for is read: without ``alltime`` nothing before
    the earliest window's first day is touched. Each live part is a range on
    ``(user_id, timestamp)``, which ``idx_api_logs_user_cost`` serves.

    Raises:
        ValueError: *windows* is empty or names a window not in
            :data:`USAGE_WINDOWS`.
    """
    asked = set(windows)
    wanted = [w for w in USAGE_WINDOWS if w in asked]
    unknown = asked - set(USAGE_WINDOWS)
    if unknown or not wanted:
        raise ValueError(f"unknown or no usage windows: {sorted(unknown) or 'none'}")
    if "alltime" in wanted:
        lower, gap_first = "", _USER_FIRST_DAY
        live_from = _day_start(SETTLED_DAY_SQL)
    else:
        firsts = [_FIRST_DAY[w] for w in wanted]
        first = firsts[0] if len(firsts) == 1 else f"LEAST({', '.join(firsts)})"
        lower, gap_first = f" AND d.day >= {first}", first
        live_from = _day_start(f"GREATEST({SETTLED_DAY_SQL}, {first})")

    stored = ", ".join(f"d.{column}" for column in _USAGE_COLUMNS)
    parts = [
        f"""
SELECT d.day, FALSE AS head, {stored}
FROM user_usage_daily d
JOIN user_usage_daily_coverage c ON c.day = d.day AND {_USAGE_COVERED}
WHERE d.user_id = $1 AND d.day < {SETTLED_DAY_SQL}{lower}""",
        f"""
SELECT {_ROW_DAY} AS day, FALSE AS head, {_USAGE_AGGREGATES}
FROM api_logs l
WHERE l.user_id = $1 AND l.timestamp >= {live_from}
GROUP BY 1""",
        f"""
SELECT counted.*
FROM ({_usage_gap_runs_sql(gap_first)}) gap
CROSS JOIN LATERAL (
    SELECT {_ROW_DAY} AS day, FALSE AS head, {_USAGE_AGGREGATES}
    FROM api_logs l
    WHERE l.user_id = $1
      AND l.timestamp >= {_day_start("gap.first_day")}
      AND l.timestamp < {_day_start("gap.end_day")}
    GROUP BY 1
) counted""",
    ]
    if "alltime" in wanted:
        parts.append(f"""
SELECT NULL::date AS day, FALSE AS head, {_USAGE_AGGREGATES}
FROM api_logs l
WHERE l.user_id = $1 AND l.timestamp IS NULL""")
    if "week" in wanted:
        parts.append(f"""
SELECT NULL::date AS day, TRUE AS head, {_USAGE_AGGREGATES}
FROM api_logs l
WHERE l.user_id = $1
  AND l.timestamp >= {_WEEK_START}
  AND l.timestamp < {_day_start(_WEEK_FIRST_DAY)}""")
    selected = ",\n       ".join(
        f"SUM(p.{column}) FILTER (WHERE {_WINDOW_FILTER[window]}) AS {window}__{column}"
        for window in wanted
        for column in _USAGE_COLUMNS
    )
    return f"SELECT {selected}\nFROM ({' UNION ALL '.join(parts)}\n) p"


def _usage_window(row: Any, window: str) -> dict[str, Any]:
    """One window's figures, shaped as the dashboard has always read them."""
    return _usage_figures(lambda column: row[f"{window}__{column}"] if row is not None else None)


def _usage_figures(value: Callable[[str], Any]) -> dict[str, Any]:
    """The dashboard's figures, *value* reading each column (None when there is none).

    ``reasoning_tokens`` is the sum over the rows that report one and None when
    none does; ``reasoning_tokens_known_requests`` counts those rows.
    """
    stats: dict[str, Any] = {"requests": int(value("request_count") or 0)}
    stats["cost_usd"] = float(value("cost_usd") or 0)
    # The native ledger amount, exact; ``cost_usd`` stays its USD equivalent.
    stats["cost_amount"] = Decimal(value("cost_amount") or 0)
    for column in ("prompt_tokens", "completion_tokens", "cache_read_tokens", "cache_write_tokens"):
        stats[column] = int(value(column) or 0)
    known = int(value("reasoning_tokens_known") or 0)
    stats["reasoning_tokens"] = int(value("reasoning_tokens") or 0) if known else None
    stats["reasoning_tokens_known_requests"] = known
    return stats


async def fetch_usage_windows(
    conn: asyncpg.Connection, user_id: str, windows: Iterable[str]
) -> dict[str, dict[str, Any]]:
    """*user_id*'s requests, cost and token sums over each of *windows*, from one snapshot.

    Each window holds ``requests``, ``cost_usd``, ``cost_amount``, ``prompt_tokens``,
    ``completion_tokens``, ``cache_read_tokens``, ``cache_write_tokens``,
    ``reasoning_tokens`` and ``reasoning_tokens_known_requests``, equal to what
    summing the user's ``api_logs`` rows in the window gives.
    """
    asked = set(windows)
    sql = usage_windows_sql(asked)
    async with conn.transaction():
        await conn.execute(NO_JIT_SQL)
        row = await conn.fetchrow(sql, user_id)
    return {window: _usage_window(row, window) for window in USAGE_WINDOWS if window in asked}


# -- the user dashboard's days ------------------------------------------------

# The instant the span's last day ends, the read's upper bound.
_SPAN_END = _day_start("$3::date + 1")

#: One statement for ``$1``'s figures on each UTC day from ``$2`` to ``$3``
#: (``date``): ``day`` and the columns :func:`usage_windows_sql` sums, one row
#: for each day with a logged request. Its parts are a window's, held to the
#: span, so a day counts the same rows in both:
#:
#: - the stored days before the settled one;
#: - the days from the settled one on (or from ``$2``, when later), counted live;
#: - earlier days of the span not stored under both fingerprints, counted live
#:   in runs, one range scan of the user's rows each.
#:
#: Nothing outside the span is read. A row with no timestamp is on no day and
#: is not counted.
USAGE_DAYS_SQL = f"""
SELECT p.day, {", ".join(f"SUM(p.{column}) AS {column}" for column in _USAGE_COLUMNS)}
FROM (
    SELECT d.day, {", ".join(f"d.{column}" for column in _USAGE_COLUMNS)}
    FROM user_usage_daily d
    JOIN user_usage_daily_coverage c ON c.day = d.day AND {_USAGE_COVERED}
    WHERE d.user_id = $1
      AND d.day >= $2::date AND d.day <= $3::date AND d.day < {SETTLED_DAY_SQL}
    UNION ALL
    SELECT {_ROW_DAY} AS day, {_USAGE_AGGREGATES}
    FROM api_logs l
    WHERE l.user_id = $1
      AND l.timestamp >= {_day_start(f"GREATEST({SETTLED_DAY_SQL}, $2::date)")}
      AND l.timestamp < {_SPAN_END}
    GROUP BY 1
    UNION ALL
    SELECT counted.*
    FROM ({_usage_gap_runs_sql("$2::date")}) gap
    CROSS JOIN LATERAL (
        SELECT {_ROW_DAY} AS day, {_USAGE_AGGREGATES}
        FROM api_logs l
        WHERE l.user_id = $1
          AND l.timestamp >= {_day_start("gap.first_day")}
          AND l.timestamp < LEAST({_day_start("gap.end_day")}, {_SPAN_END})
        GROUP BY 1
    ) counted
    WHERE gap.first_day <= $3::date
) p
GROUP BY p.day
"""


async def fetch_usage_days(
    conn: asyncpg.Connection, user_id: str, first_day: date, last_day: date
) -> list[dict[str, Any]]:
    """*user_id*'s figures on each UTC day from *first_day* to *last_day*, in order.

    Every day of the span has an entry, a quiet one with zeros: ``day`` and the
    figures of a window of :func:`fetch_usage_windows`, each equal to what
    summing the user's ``api_logs`` rows of that day gives. The days come from
    one snapshot.
    """
    async with conn.transaction():
        await conn.execute(NO_JIT_SQL)
        rows = await conn.fetch(USAGE_DAYS_SQL, user_id, first_day, last_day)
    by_day = {row["day"]: row for row in rows}
    days = (first_day + timedelta(days=n) for n in range((last_day - first_day).days + 1))
    return [{"day": day, **_day_figures(by_day.get(day))} for day in days]


def _day_figures(row: Any) -> dict[str, Any]:
    """The figures of one day's row of :data:`USAGE_DAYS_SQL`; zeros for no row."""
    return _usage_figures(lambda column: row[column] if row is not None else None)


# -- the admin Users table's totals -------------------------------------------

#: The input, output and prompt-cache token sums the admin Users table shows
#: beside each user's requests and tokens: three of :data:`USAGE_METRICS`, so
#: a day is read from the table only when both fingerprints are current. Cache
#: reads are a subset of ``prompt_tokens``, so their ratio is the share of the
#: input served from a prompt cache. It is approximate: a request whose upstream
#: reports no cache count adds its input and no reads, so it reads low.
TOKEN_SUMS: tuple[str, ...] = ("prompt_tokens", "completion_tokens", "cache_read_tokens")

#: The most completed days the token sums count live for want of a stored day.
#: Normally none is missing, or only a day a delete invalidated within the hour.
#: A change to :data:`USAGE_METRICS` retires every stored day for them at once,
#: and counting a page of users' whole history live is the scan the rollup
#: replaced, so past this many :func:`fetch_token_sums` reads nothing until the
#: fill has caught up.
TOKEN_SUMS_MAX_LIVE_DAYS = 7

# The first logged day, where the days not stored under both fingerprints start.
_FIRST_LOGGED_DAY = "SELECT (MIN(timestamp) AT TIME ZONE 'UTC')::date FROM api_logs"

# How many completed days the token sums would count live: those lacking
# current usage coverage (independent of tool-list ring coverage).
_TOKEN_SUMS_LIVE_DAYS_SQL = f"SELECT count(*) FROM ({_USAGE_GAP_DAYS_SQL}) gap_days"


def token_sums_sql(user_match: str) -> str:
    """SQL for ``user_id`` and each :data:`TOKEN_SUMS` column, per matching user.

    *user_match* as for :func:`metrics_sql`, and read the same way, from the
    days stored under both fingerprints and the rest counted live.
    """
    usage = dict(USAGE_METRICS)
    return _summed_sql(
        user_match,
        TOKEN_SUMS,
        ", ".join(usage[column] for column in TOKEN_SUMS),
        _USAGE_COVERED,
        _usage_gap_runs_sql(_FIRST_LOGGED_DAY),
    )


_TOKEN_SUMS_FOR_IDS_SQL = token_sums_sql("= ANY($1::text[])")


async def fetch_totals(
    conn: asyncpg.Connection, user_ids: list[str]
) -> dict[str, dict[str, int | None]]:
    """All-time totals for each of *user_ids*, zeros included.

    ``requests`` and ``tokens``, every logged row's, read under the admin
    fingerprint alone as they always were, and each of :data:`TOKEN_SUMS` from
    :func:`fetch_token_sums`, in a statement of its own: a sum can be None.
    """
    metrics = await fetch_metrics(conn, user_ids, TOTALS_METRICS)
    sums = await fetch_token_sums(conn, user_ids)
    return {
        uid: {
            "requests": metrics.get(uid, {}).get("request_count", 0),
            "tokens": metrics.get(uid, {}).get("total_tokens", 0),
            **sums[uid],
        }
        for uid in user_ids
    }


async def fetch_token_sums(
    conn: asyncpg.Connection, user_ids: list[str]
) -> dict[str, dict[str, int | None]]:
    """All-time :data:`TOKEN_SUMS` for each of *user_ids*, zeros included.

    Each is None, not available, while more than
    :data:`TOKEN_SUMS_MAX_LIVE_DAYS` completed days are not stored under both
    fingerprints, rather than counting them all live.
    """
    if not user_ids:
        return {}
    async with conn.transaction():
        await conn.execute(NO_JIT_SQL)
        if await conn.fetchval(_TOKEN_SUMS_LIVE_DAYS_SQL) > TOKEN_SUMS_MAX_LIVE_DAYS:
            return {uid: dict.fromkeys(TOKEN_SUMS) for uid in user_ids}
        rows = {row["user_id"]: row for row in await conn.fetch(_TOKEN_SUMS_FOR_IDS_SQL, user_ids)}
    return {
        uid: {column: int(rows[uid][column]) if uid in rows else 0 for column in TOKEN_SUMS}
        for uid in user_ids
    }


# -- the admin Users list's spend ---------------------------------------------

#: The spend windows of the admin Users list (``list_users``): today's and this
#: month's beside every account, and each of the three as a sort. ``today`` and
#: ``month`` start at 00:00 UTC, when the daily quota resets; ``alltime`` is
#: every row, those without a timestamp included.
COST_WINDOWS: tuple[str, ...] = ("today", "month", "alltime")

# The two spend sums :data:`USAGE_METRICS` stores, with the suffix each has in
# the result: the USD sum and the ledger's native one.
_COST_COLUMNS = {"cost_usd": "cost", "cost_amount": "cost_amount"}
_COST_AGGREGATES = ", ".join(
    f"{dict(USAGE_METRICS)[column]} AS {column}" for column in _COST_COLUMNS
)

# Which parts (alias p) count towards each window. A part's ``day`` is a UTC
# day, NULL for the rows without a timestamp.
_COST_WINDOW_FILTER = {
    "today": f"p.day >= {_TODAY}",
    "month": f"p.day >= {_MONTH}",
    "alltime": "TRUE",
}


def cost_windows_sql(user_match: str, windows: Iterable[str]) -> str:
    """SQL for ``user_id`` and each window's ``<window>_cost`` and ``<window>_cost_amount``.

    Per matching user, what ``SUM(cost_usd)`` and ``SUM(COALESCE(cost_amount,
    cost_usd))`` over its ``api_logs`` rows in each of *windows* give, read as
    :func:`usage_windows_sql` reads one user's: the days stored under both
    fingerprints, the days from the settled one on counted live, the earlier
    days not stored counted live in runs and, for ``alltime``, the rows without
    a timestamp. Without ``alltime`` nothing before the earliest window's first
    day is read. *user_match* as for :func:`metrics_sql`. A user with no row in
    any part is absent; a window it has no row in is NULL.

    The list summed the rows themselves before. ``cost_amount`` is in no index,
    so every row of the month was read from the table, for each page of users:
    seconds for a page with a busy account. Sorting read every user's month,
    and sorting by all-time spend the whole log.

    Raises:
        ValueError: *windows* is empty or names a window not in
            :data:`COST_WINDOWS`.
    """
    asked = set(windows)
    wanted = [w for w in COST_WINDOWS if w in asked]
    unknown = asked - set(COST_WINDOWS)
    if unknown or not wanted:
        raise ValueError(f"unknown or no cost windows: {sorted(unknown) or 'none'}")
    if "alltime" in wanted:
        lower, gap_first = "", _FIRST_LOGGED_DAY
        live_from = _day_start(SETTLED_DAY_SQL)
    else:
        first = _MONTH if "month" in wanted else _TODAY
        lower, gap_first = f" AND d.day >= {first}", first
        live_from = _day_start(f"GREATEST({SETTLED_DAY_SQL}, {first})")
    # The stored days, summed per user on either side of the month's first
    # day, each sum under the first of its days: no window starts at another
    # stored day, as today is never stored. Summing the days in the outer
    # query instead sorted every stored day of every user.
    stored = ", ".join(f"SUM(d.{column}) AS {column}" for column in _COST_COLUMNS)
    parts = [
        f"""
SELECT d.user_id, MIN(d.day) AS day, {stored}
FROM user_usage_daily d
JOIN user_usage_daily_coverage c ON c.day = d.day AND {_USAGE_COVERED}
WHERE d.user_id {user_match} AND d.day < {SETTLED_DAY_SQL}{lower}
GROUP BY d.user_id, d.day >= {_MONTH}""",
        f"""
SELECT l.user_id, {_ROW_DAY} AS day, {_COST_AGGREGATES}
FROM api_logs l
WHERE l.user_id {user_match} AND l.timestamp >= {live_from}
GROUP BY 1, 2""",
        f"""
SELECT counted.*
FROM ({_usage_gap_runs_sql(gap_first)}) gap
CROSS JOIN LATERAL (
    SELECT l.user_id, {_ROW_DAY} AS day, {_COST_AGGREGATES}
    FROM api_logs l
    WHERE l.user_id {user_match}
      AND l.timestamp >= {_day_start("gap.first_day")}
      AND l.timestamp < {_day_start("gap.end_day")}
    GROUP BY 1, 2
) counted""",
    ]
    if "alltime" in wanted:
        parts.append(f"""
SELECT l.user_id, NULL::date AS day, {_COST_AGGREGATES}
FROM api_logs l
WHERE l.user_id {user_match} AND l.timestamp IS NULL
GROUP BY 1""")
    selected = ",\n       ".join(
        f"SUM(p.{column}) FILTER (WHERE {_COST_WINDOW_FILTER[window]}) AS {window}_{suffix}"
        for window in wanted
        for column, suffix in _COST_COLUMNS.items()
    )
    return (
        f"SELECT p.user_id,\n       {selected}\n"
        f"FROM ({' UNION ALL '.join(parts)}\n) p\nGROUP BY p.user_id"
    )


async def fetch_costs(
    conn: asyncpg.Connection, user_ids: list[str], windows: Iterable[str]
) -> dict[str, dict[str, Decimal]]:
    """Each of *user_ids*' spend over each of *windows*, from one snapshot.

    ``<window>_cost`` (USD) and ``<window>_cost_amount`` (the ledger's
    currency) per window, as :func:`cost_windows_sql` sums them: 0 in a window
    without a row, and a user without a row in any window is absent.
    """
    if not user_ids:
        return {}
    sql = cost_windows_sql("= ANY($1::text[])", windows)
    async with conn.transaction():
        await conn.execute(NO_JIT_SQL)
        rows = await conn.fetch(sql, user_ids)
    return {
        row["user_id"]: {
            key: Decimal(0) if value is None else value
            for key, value in row.items()
            if key != "user_id"
        }
        for row in rows
    }


async def fill_days(conn: asyncpg.Connection, days: Iterable[date]) -> int:
    """Count *days* into the table, skipping any another writer stored meanwhile.

    Each day is its own transaction under the advisory lock, so the lock is never
    held across more than one day's rows, and each of its statements may take
    :data:`FILL_DAY_TIMEOUT_SEC`. A day that fails -- one too busy to count in
    that time, say -- is rolled back, logged and left to be counted live, and
    the days after it are still filled: one slow day used to stop every fill
    from reaching the days older than it. It is tried again after a back-off
    (:data:`FILL_RETRY_FIRST_SEC`). A connection that is gone ends the call.
    Returns how many days this call wrote.
    """
    written = 0
    for day in days:
        failure = _failed_days.get(day)
        if failure is not None and time.monotonic() < failure[1]:
            continue
        try:
            filled = await _fill_day(conn, day)
        except Exception as exc:
            if conn.is_closed():
                raise
            failures = (failure[0] if failure is not None else 0) + 1
            retry_in = min(FILL_RETRY_MAX_SEC, FILL_RETRY_FIRST_SEC * 2 ** (failures - 1))
            _failed_days[day] = (failures, time.monotonic() + retry_in)
            logger.warning(
                "rollup_user_usage: day %s not filled (%s, %d in a row); counted live, "
                "tried again in %ds",
                day,
                type(exc).__name__,
                failures,
                int(retry_in),
            )
            continue
        _failed_days.pop(day, None)
        written += filled
    return written


async def _fill_day(conn: asyncpg.Connection, day: date) -> int:
    """Fill or ring-repair one day, in a transaction of its own; 1 if it wrote it, 0 if not due."""
    timeout = FILL_DAY_TIMEOUT_SEC
    async with conn.transaction():
        await conn.execute(NO_JIT_SQL)
        await conn.execute("SELECT pg_advisory_xact_lock($1)", ADVISORY_LOCK_KEY, timeout=timeout)
        if not await conn.fetchval(_DAY_DUE_SQL, day):
            return 0
        if await conn.fetchval(_DAY_NEEDS_FULL_FILL_SQL, day):
            # Rows without a current coverage row are left over from an
            # invalidation or were counted under an earlier definition. One
            # probe of idx_user_usage_daily_day (0010_storage_indexes), not a
            # read of the whole table for each day refilled.
            await conn.execute("DELETE FROM user_usage_daily WHERE day = $1", day, timeout=timeout)
            await conn.execute(_FILL_DAY_SQL, day, timeout=timeout)
            await conn.execute(_MARK_FILLED_SQL, day)
        else:
            # Already covered under current definitions during a rollback:
            # verify completeness, update early_ask_requests in place, and mark
            # content_ring_aware in one statement (one MVCC snapshot).
            repaired = await conn.fetchval(_REPAIR_RING_ASK_SQL, day, timeout=timeout)
            return 1 if repaired else 0
    return 1


async def backfill_missing(pool: asyncpg.Pool) -> int:
    """Store every completed day the table lacks, newest first.

    On the first start with the table that is the whole history, as it is on
    the first start after a fingerprint changed; afterwards it is the day that
    just completed and any day a delete invalidated. Returns how many days it
    wrote.
    """
    async with pool.acquire() as conn:
        days = [row["day"] for row in await conn.fetch(_FILL_GAP_DAYS_SQL + " ORDER BY day DESC")]
        if not days:
            return 0
        return await fill_days(conn, days)


async def invalidate_days(conn: asyncpg.Connection, days: list[date]) -> None:
    """Drop the stored *days*, in the caller's transaction.

    For a delete of ``api_logs`` rows, in the delete's transaction, so the two
    commit or fail together. Under the advisory lock, a fill either committed
    before this -- and whatever it read from before the delete is dropped here --
    or starts after the delete commits and reads the rows as they are then. The
    dropped days are counted live until the next fill.
    """
    if not days:
        return
    await conn.execute("SELECT pg_advisory_xact_lock($1)", ADVISORY_LOCK_KEY)
    await conn.execute("DELETE FROM user_usage_daily_coverage WHERE day = ANY($1::date[])", days)
    await conn.execute("DELETE FROM user_usage_daily WHERE day = ANY($1::date[])", days)


async def purge_user(conn: asyncpg.Connection, user_id: str) -> int:
    """Delete *user_id*'s stored days, in the caller's transaction.

    For the hard delete, which purges the user's ``api_logs`` rows in the same
    transaction. The lock orders this against a fill: one that read those rows
    before the purge committed its days first, and they are deleted here; one
    that starts after waits for the purge to commit and finds no rows. Coverage
    stays, as the days' counts no longer include the user. Returns the row count.
    """
    await conn.execute("SELECT pg_advisory_xact_lock($1)", ADVISORY_LOCK_KEY)
    status = await conn.execute("DELETE FROM user_usage_daily WHERE user_id = $1", user_id)
    try:
        return int(status.rsplit(" ", 1)[-1])
    except (ValueError, IndexError):
        return 0


async def hourly_job(pool: asyncpg.Pool) -> None:
    """Store the days that completed since the last run, and refill invalidated ones."""
    started_at = time.monotonic()
    written = 0
    outcome = "error"
    try:
        written = await backfill_missing(pool)
        outcome = "ok"
    except Exception as exc:
        logger.exception(f"rollup_user_usage failed: {exc}")
    finally:
        logger.info(
            "rollup_user_usage: days=%d duration_ms=%d outcome=%s",
            written,
            int((time.monotonic() - started_at) * 1000),
            outcome,
        )


def register_rollup_job(scheduler: Any, pool: asyncpg.Pool) -> None:
    """Register the hourly job on the existing AsyncIOScheduler.

    Hourly rather than daily, so a day an admin's "Clear errors" invalidated is
    stored again within the hour. A run with nothing to do is one gap query.
    Minute 20 stays clear of the provider (5), geo (10) and request volume (15)
    rollups.
    """
    from apscheduler.triggers.cron import CronTrigger

    scheduler.add_job(
        hourly_job,
        trigger=CronTrigger(minute=20, timezone=UTC),
        args=[pool],
        id="rollup_user_usage",
        replace_existing=True,
        misfire_grace_time=600,
        coalesce=True,
        max_instances=1,
    )
    logger.info("rollup_user_usage: registered on scheduler (cron minute=20)")
