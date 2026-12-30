"""Persistence for experiments: each sampled request's two outcomes, side by side.

An experiment (:mod:`serving.config.experiments`) runs a sampled request a
second time, in shadow, with its variant applied, and throws the shadow's
answer away. Each sample leaves one row in ``experiment_results``: the outcome
the user got (the *primary* arm) beside the shadow's (the *shadow* arm), or,
for a sample the gateway declined to run, the reason it declined. A row is
keyed by the shadow's request id, minted when the sample is taken, and records
the experiment version and variant kind it ran under. The rows are never in
``api_logs``, so nothing that reads requests, bills or rolls them up counts a
shadow.

Writes
    :meth:`ExperimentStore.record` writes one arm or both. The two arms of a
    row may arrive in two writes (a long stream finishes after its shadow has
    been recorded): a later write fills in only what an earlier one left empty,
    so their order does not matter and a repeated write changes nothing. A
    write that names an account follows the erasure fence protocol
    (:mod:`serving.storage.erasure_fence`): the account's shared lock in one
    statement, the tombstone check with the insert in the next, so nothing is
    written back for an account after its hard delete. A write never raises:
    the rows are measurements, and a lost one costs a sample, not a request.

Text
    The prompt and both answers are stored only when the experiment asked for
    text and the deployment stores full content (``DB_STORE_FULL_CONTENT``),
    bounded as ``api_logs`` bounds content, and not for a declined sample,
    which has one answer and nothing to compare it with. Otherwise each answer keeps only
    its length and a keyed 64-bit hash of it, enough to count identical answers
    without keeping either.

Outcomes
    The primary arm succeeded when its status is below 400 and it reported no
    error, failed on any other status but 499, and was aborted by its client on
    499. The shadow arm succeeded on ``ok``, failed on ``error`` or
    ``timeout``, and any other status (``cancelled``, ``no_capacity``) is an
    abort that says nothing about the variant. Success rates and the paired
    comparisons use only samples whose two arms each succeeded or failed.

Pages
    A page of samples runs newest first, in one of two orders.
    :meth:`ExperimentStore.list_samples` follows each sample's exact time and
    row id, as Admin shows them. :meth:`ExperimentStore.list_samples_by_minute`
    follows the minute alone, and within a minute a rank its caller derives
    from the row id, so that the order of the samples of one minute tells
    neither when each was taken nor which row came first. The research API
    pages that way. It orders each minute a page needs whole, so it refuses a
    page that needs a minute holding more than :data:`MAX_MINUTE_SAMPLES`
    samples (:class:`MinuteSampleLimitReached`).

Deletion
    An account's hard delete removes the rows naming it once its tombstone is
    committed (:func:`purge_user`). An hourly job deletes the rows older than
    the configured retention and those of deleted experiments
    (:func:`register_retention_job`).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

from serving.storage.bounded_log import LOGGED_CONTENT_MAX_CHARS, elide_middle
from serving.storage.erasure_fence import api_logs_fence_keys, lock_fence_keys_shared
from serving.storage.pools import GENERAL_ACQUIRE_TIMEOUT_SEC, request_connection
from serving.storage.user_activity import DECODE_MIN_TOKENS, DECODE_MIN_WINDOW_MS
from serving.storage.utils import clamp_int32, command_tag_count, strip_null_bytes
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence

logger = get_logger(__name__)

TABLE = "experiment_results"

#: Days a result is kept when the deployment sets nothing else.
RETENTION_DAYS = 30

#: Rows deleted per statement by the purges.
PURGE_BATCH = 1000

#: How long the rows of a deleted experiment are left before the retention job
#: removes them: shadows still running when the experiment was deleted record theirs
#: after it, and an experiment listed just before the job ran is not an orphan.
ORPHAN_GRACE = timedelta(hours=1)

#: Minute past the hour the retention job runs, clear of the other purges and
#: rollups (5, 7, 10, 15, 20, 25, 40, 45).
_PURGE_MINUTE = 50

#: Characters an arm's error message keeps.
ERROR_MAX_CHARS = 2000
#: The characters of an answer, from its start, that its hash covers: a shadow
#: collects its answer only this far.
ANSWER_COMPARED_CHARS = LOGGED_CONTENT_MAX_CHARS
#: The longest finish reason, model id, endpoint id or error class kept.
LABEL_MAX_CHARS = 256

#: The statuses of a shadow arm that count as the target's success or failure.
SHADOW_OK_STATUS = "ok"
SHADOW_FAILED_STATUSES = ("error", "timeout")

#: The primary status a client's disconnect is logged with.
CLIENT_CLOSED_STATUS = 499

#: Rows a page of samples holds at most.
MAX_PAGE_SIZE = 200

#: What :meth:`ExperimentStore.list_samples_by_minute` orders samples by first.
_MINUTE = timedelta(minutes=1)

#: The samples that match a page's filters which one minute may hold for
#: :meth:`ExperimentStore.list_samples_by_minute` to order it. A page reads and
#: ranks each minute it needs whole, so this bounds what one page reads.
MAX_MINUTE_SAMPLES = 5_000

#: Groups a breakdown lists at most, the largest first.
BREAKDOWN_LIMIT = 20

#: Versions a summary lists at most, the newest first.
VERSIONS_LIMIT = 50

_MAX_COST = Decimal("9999.99999999")
_COST_QUANTUM = Decimal("0.00000001")
_HASH_CONTEXT = b"experiment-response-hash"

# The table's written columns, in order, with the type each parameter is cast
# to: an INSERT ... SELECT does not infer a parameter's type from its column.
_COLUMN_TYPES: tuple[tuple[str, str], ...] = (
    ("experiment_id", "text"),
    ("experiment_version", "bigint"),
    ("variant_kind", "text"),
    ("shadow_request_id", "text"),
    ("primary_request_id", "text"),
    ("source_model", "text"),
    ("surface", "text"),
    ("stream", "boolean"),
    ("request_source", "text"),
    ("user_id", "text"),
    ("credential_owner_id", "text"),
    ("role", "text"),
    ("prompt_chars", "integer"),
    ("decline_reason", "text"),
    ("primary_status_code", "integer"),
    ("primary_endpoint_id", "text"),
    ("primary_served_model_id", "text"),
    ("primary_latency_ms", "integer"),
    ("primary_ttft_ms", "integer"),
    ("primary_prompt_tokens", "integer"),
    ("primary_completion_tokens", "integer"),
    ("primary_reasoning_tokens", "integer"),
    ("primary_cache_read_tokens", "integer"),
    ("primary_cost_usd", "numeric"),
    ("primary_finish_reason", "text"),
    ("primary_error", "text"),
    ("primary_response_chars", "integer"),
    ("primary_response_hash", "bigint"),
    ("target_mode", "text"),
    ("target_model", "text"),
    ("target_route_id", "text"),
    ("shadow_endpoint_id", "text"),
    ("shadow_served_model_id", "text"),
    ("shadow_status", "text"),
    ("shadow_status_code", "integer"),
    ("shadow_error_class", "text"),
    ("shadow_error", "text"),
    ("shadow_started_after_ms", "integer"),
    ("shadow_latency_ms", "integer"),
    ("shadow_ttft_ms", "integer"),
    ("shadow_prompt_tokens", "integer"),
    ("shadow_completion_tokens", "integer"),
    ("shadow_reasoning_tokens", "integer"),
    ("shadow_cache_read_tokens", "integer"),
    ("shadow_cost_usd", "numeric"),
    ("shadow_finish_reason", "text"),
    ("shadow_response_chars", "integer"),
    ("shadow_response_hash", "bigint"),
    ("prompt", "text"),
    ("primary_response", "text"),
    ("shadow_response", "text"),
    ("metadata", "jsonb"),
)

COLUMNS: tuple[str, ...] = tuple(name for name, _ in _COLUMN_TYPES)

# The columns every write of a sample carries alike: the row keeps its first.
_IDENTITY_COLUMNS = frozenset(
    {
        "experiment_id",
        "experiment_version",
        "variant_kind",
        "shadow_request_id",
        "source_model",
        "surface",
        "stream",
        "target_mode",
        "target_model",
    }
)

_INSERT_COLUMNS = ", ".join(COLUMNS)
_INSERT_VALUES = ", ".join(f"${i}::{kind}" for i, (_, kind) in enumerate(_COLUMN_TYPES, 1))
_MERGE = ", ".join(
    [
        f"{name} = COALESCE({TABLE}.{name}, EXCLUDED.{name})"
        for name in COLUMNS
        if name not in _IDENTITY_COLUMNS and name != "metadata"
    ]
    + [f"metadata = {TABLE}.metadata || EXCLUDED.metadata"]
)
_CONFLICT = f"ON CONFLICT (experiment_id, shadow_request_id) DO UPDATE SET {_MERGE}"

# A write also sets the row's time, after the columns: the sample's own (when
# the request was sampled) or, without one, the time of the write. A later write
# leaves it as the first set it, as it does the identity columns.
_CREATED_AT_PARAM = len(COLUMNS) + 1
_WRITE_COLUMNS = f"{_INSERT_COLUMNS}, created_at"
_WRITE_VALUES = f"{_INSERT_VALUES}, COALESCE(${_CREATED_AT_PARAM}::timestamptz, now())"

_UPSERT_SQL = f"INSERT INTO {TABLE} ({_WRITE_COLUMNS}) VALUES ({_WRITE_VALUES}) {_CONFLICT}"

# The write and its erasure-fence check in one statement, as an api_logs row is
# written (serving.storage.erasure_fence): the row goes in, or is completed,
# only when no tombstone covers the accounts it names (the last parameter), and
# the statement answers whether one did. Run after the statement that took the
# accounts' shared fence locks.
_FENCED_UPSERT_SQL = f"""
WITH fence AS (
    SELECT EXISTS (
        SELECT 1 FROM erasure_fence WHERE account_digest = ANY(${_CREATED_AT_PARAM + 1}::text[])
    ) AS hit
),
saved AS (
    INSERT INTO {TABLE} ({_WRITE_COLUMNS})
    SELECT {_WRITE_VALUES} FROM fence WHERE NOT fence.hit
    {_CONFLICT}
)
SELECT hit FROM fence
"""

# How each arm of a row ended, as SQL conditions over the row's columns.
_PRIMARY_OK = "(primary_status_code < 400 AND primary_error IS NULL)"
_PRIMARY_FAILED = (
    f"(primary_status_code <> {CLIENT_CLOSED_STATUS} AND (primary_status_code >= 400 "
    "OR (primary_status_code IS NOT NULL AND primary_error IS NOT NULL)))"
)
_PRIMARY_ABORTED = f"(primary_status_code = {CLIENT_CLOSED_STATUS})"
_SHADOW_OK = f"(shadow_status = '{SHADOW_OK_STATUS}')"
_SHADOW_FAILED = "(shadow_status IN ({}))".format(
    ", ".join(f"'{status}'" for status in SHADOW_FAILED_STATUSES)
)
_SHADOW_ABORTED = f"(shadow_status IS NOT NULL AND NOT {_SHADOW_OK} AND NOT {_SHADOW_FAILED})"
_COMPARABLE = f"(({_PRIMARY_OK} OR {_PRIMARY_FAILED}) AND ({_SHADOW_OK} OR {_SHADOW_FAILED}))"
_BOTH_OK = f"({_PRIMARY_OK} AND {_SHADOW_OK})"

#: What a page of samples can be narrowed to.
OUTCOME_FILTERS: Mapping[str, str] = {
    "all": "TRUE",
    "both_ok": _BOTH_OK,
    "shadow_failed": _SHADOW_FAILED,
    "primary_failed": _PRIMARY_FAILED,
    "both_failed": f"({_PRIMARY_FAILED} AND {_SHADOW_FAILED})",
    "declined": "(decline_reason IS NOT NULL)",
    "aborted": f"({_PRIMARY_ABORTED} OR {_SHADOW_ABORTED})",
    "incomplete": "(primary_status_code IS NULL OR "
    "(decline_reason IS NULL AND shadow_status IS NULL))",
    "answers_differ": f"({_BOTH_OK} AND primary_response_hash <> shadow_response_hash)",
}

#: The measurements compared arm against arm, over the samples both arms served.
METRICS: tuple[str, ...] = (
    "latency_ms",
    "ttft_ms",
    "decode_tps",
    "completion_tokens",
    "response_chars",
    "cost_usd",
)

_PERCENTILES = (0.5, 0.9, 0.99)

#: The rows a summary reads: one experiment's, in [$2, $3), of version $4 or of
#: every version when $4 is NULL. Each statement of a summary takes these four.
_WINDOW = (
    "experiment_id = $1 AND created_at >= $2 AND created_at < $3 "
    "AND ($4::bigint IS NULL OR experiment_version = $4::bigint)"
)


def _decode_window_ms(arm: str) -> str:
    """Time after the first token. On fallback only TTFT restarts, not latency."""
    return (
        f"({arm}_latency_ms - "
        f"COALESCE((metadata ->> '{arm}_ttft_from_entry_ms')::integer, {arm}_ttft_ms))"
    )


def _decodes(arm: str) -> str:
    """Whether *arm*'s stream ran long enough for its output speed to mean anything."""
    return (
        f"{arm}_ttft_ms > 0 AND {_decode_window_ms(arm)} >= {DECODE_MIN_WINDOW_MS} "
        f"AND {arm}_completion_tokens >= {DECODE_MIN_TOKENS}"
    )


def _decode_tps(arm: str) -> str:
    """*arm*'s output speed in tokens a second: those after the first, over the time after it.

    NULL unless the sample is a stream whose speed is measurable in both arms.
    Judged arm by arm, a faster arm would lose more of its quick answers to the
    minimum decode time than the other, and the two would describe different
    requests.
    """
    return (
        f"(CASE WHEN stream AND {_decodes('primary')} AND {_decodes('shadow')} "
        f"THEN ({arm}_completion_tokens - 1)::float8 * 1000.0 "
        f"/ {_decode_window_ms(arm)} END)"
    )


#: The measurements worked out from a row's columns rather than read from one.
_DERIVED = {"decode_tps": _decode_tps}


def _arm_value(arm: str, metric: str) -> str:
    """The SQL of *metric* for one arm of a row."""
    derive = _DERIVED.get(metric)
    return derive(arm) if derive is not None else f"{arm}_{metric}"


def _metric_selects(metric: str) -> str:
    primary, shadow = _arm_value("primary", metric), _arm_value("shadow", metric)
    delta = f"({shadow} - {primary})"
    fractions = ", ".join(str(p) for p in _PERCENTILES)
    parts = []
    for arm, column in (("p", primary), ("sh", shadow)):
        parts += [
            f"count({column}) FILTER (WHERE {_BOTH_OK}) AS {arm}_{metric}_n",
            f"avg({column}) FILTER (WHERE {_BOTH_OK}) AS {arm}_{metric}_mean",
            f"percentile_cont(ARRAY[{fractions}]) WITHIN GROUP (ORDER BY {column}::float8) "
            f"FILTER (WHERE {_BOTH_OK}) AS {arm}_{metric}_pct",
        ]
    parts += [
        f"count({delta}) FILTER (WHERE {_BOTH_OK}) AS d_{metric}_n",
        f"avg({delta}) FILTER (WHERE {_BOTH_OK}) AS d_{metric}_mean",
        f"stddev_samp({delta}) FILTER (WHERE {_BOTH_OK}) AS d_{metric}_sd",
        f"percentile_cont(0.5) WITHIN GROUP (ORDER BY {delta}::float8) "
        f"FILTER (WHERE {_BOTH_OK}) AS d_{metric}_median",
    ]
    return ",\n    ".join(parts)


_SUCCESS_DELTA = f"(({_SHADOW_OK})::int - ({_PRIMARY_OK})::int)"

_METRIC_SELECTS = ",\n    ".join(_metric_selects(metric) for metric in METRICS)

_SUMMARY_SQL = f"""
SELECT
    count(*) AS sampled,
    count(*) FILTER (WHERE decline_reason IS NOT NULL) AS declined,
    count(*) FILTER (WHERE shadow_status IS NOT NULL) AS copied,
    count(*) FILTER (WHERE primary_status_code IS NULL) AS primary_missing,
    count(*) FILTER (WHERE decline_reason IS NULL AND shadow_status IS NULL) AS shadow_missing,
    count(*) FILTER (WHERE {_BOTH_OK}) AS both_ok,
    count(*) FILTER (WHERE {_PRIMARY_OK} AND {_SHADOW_FAILED}) AS primary_ok_shadow_failed,
    count(*) FILTER (WHERE {_PRIMARY_FAILED} AND {_SHADOW_OK}) AS primary_failed_shadow_ok,
    count(*) FILTER (WHERE {_PRIMARY_FAILED} AND {_SHADOW_FAILED}) AS both_failed,
    count(*) FILTER (WHERE {_PRIMARY_ABORTED} OR {_SHADOW_ABORTED}) AS aborted,
    count(*) FILTER (WHERE {_COMPARABLE}) AS s_n,
    avg(({_PRIMARY_OK})::int) FILTER (WHERE {_COMPARABLE}) AS s_primary_rate,
    avg(({_SHADOW_OK})::int) FILTER (WHERE {_COMPARABLE}) AS s_shadow_rate,
    avg({_SUCCESS_DELTA}) FILTER (WHERE {_COMPARABLE}) AS s_mean,
    stddev_samp({_SUCCESS_DELTA}) FILTER (WHERE {_COMPARABLE}) AS s_sd,
    count(*) FILTER (
        WHERE {_BOTH_OK}
          AND primary_response_hash IS NOT NULL AND shadow_response_hash IS NOT NULL
    ) AS answers_compared,
    count(*) FILTER (
        WHERE {_BOTH_OK} AND primary_response_hash = shadow_response_hash
    ) AS answers_identical,
    count(*) FILTER (
        WHERE {_BOTH_OK} AND primary_finish_reason IS DISTINCT FROM shadow_finish_reason
    ) AS finish_reasons_differ,
    coalesce(sum(shadow_cost_usd), 0)::float8 AS shadow_cost_usd,
    coalesce(sum(primary_cost_usd) FILTER (WHERE shadow_status IS NOT NULL), 0)::float8
        AS primary_cost_usd,
    {_METRIC_SELECTS}
FROM {TABLE}
WHERE {_WINDOW}
"""

_DECLINES_SQL = f"""
SELECT decline_reason AS reason, count(*) AS count
FROM {TABLE}
WHERE {_WINDOW} AND decline_reason IS NOT NULL
GROUP BY decline_reason
ORDER BY count DESC, reason
LIMIT {BREAKDOWN_LIMIT}
"""

_STATUSES_SQL = f"""
SELECT shadow_status AS status, shadow_error_class AS error_class, count(*) AS count
FROM {TABLE}
WHERE {_WINDOW} AND shadow_status IS NOT NULL
GROUP BY shadow_status, shadow_error_class
ORDER BY count DESC, status, error_class NULLS FIRST
LIMIT {BREAKDOWN_LIMIT}
"""

#: The dimensions a summary is broken down by, and the SQL of each one's key.
BREAKDOWNS: Mapping[str, str] = {
    "surface": "surface",
    "stream": "CASE WHEN stream THEN 'stream' ELSE 'non_stream' END",
    "primary_endpoint": "primary_endpoint_id",
    "shadow_endpoint": "shadow_endpoint_id",
}


def _breakdown_sql(key: str) -> str:
    return f"""
SELECT {key} AS key,
    count(*) AS samples,
    count(*) FILTER (WHERE {_BOTH_OK}) AS both_ok,
    count(*) FILTER (WHERE {_PRIMARY_FAILED}) AS primary_failed,
    count(*) FILTER (WHERE {_SHADOW_FAILED}) AS shadow_failed,
    count(*) FILTER (WHERE decline_reason IS NOT NULL) AS declined,
    avg(shadow_latency_ms - primary_latency_ms) FILTER (WHERE {_BOTH_OK})
        AS latency_delta_ms,
    avg(shadow_ttft_ms - primary_ttft_ms) FILTER (WHERE {_BOTH_OK}) AS ttft_delta_ms,
    avg({_decode_tps("shadow")} - {_decode_tps("primary")}) FILTER (WHERE {_BOTH_OK})
        AS decode_tps_delta
FROM {TABLE}
WHERE {_WINDOW}
GROUP BY 1
ORDER BY samples DESC, key NULLS LAST
LIMIT {BREAKDOWN_LIMIT}
"""


_BREAKDOWN_SQL = {name: _breakdown_sql(key) for name, key in BREAKDOWNS.items()}

_BUCKETS_SQL = f"""
SELECT to_timestamp(floor(extract(epoch FROM created_at)::float8 / $5::integer) * $5::integer)
        AS start,
    count(*) AS samples,
    count(*) FILTER (WHERE decline_reason IS NOT NULL) AS declined,
    count(*) FILTER (WHERE {_SHADOW_OK}) AS shadow_ok,
    count(*) FILTER (WHERE {_SHADOW_FAILED}) AS shadow_failed,
    count(*) FILTER (WHERE {_PRIMARY_FAILED}) AS primary_failed,
    count(*) FILTER (WHERE {_BOTH_OK}) AS both_ok,
    percentile_cont(0.5) WITHIN GROUP (ORDER BY primary_latency_ms::float8)
        FILTER (WHERE {_BOTH_OK}) AS primary_latency_p50,
    percentile_cont(0.5) WITHIN GROUP (ORDER BY shadow_latency_ms::float8)
        FILTER (WHERE {_BOTH_OK}) AS shadow_latency_p50,
    percentile_cont(0.5) WITHIN GROUP (ORDER BY primary_ttft_ms::float8)
        FILTER (WHERE {_BOTH_OK}) AS primary_ttft_p50,
    percentile_cont(0.5) WITHIN GROUP (ORDER BY shadow_ttft_ms::float8)
        FILTER (WHERE {_BOTH_OK}) AS shadow_ttft_p50,
    percentile_cont(0.5) WITHIN GROUP (ORDER BY {_decode_tps("primary")})
        FILTER (WHERE {_BOTH_OK}) AS primary_decode_tps_p50,
    percentile_cont(0.5) WITHIN GROUP (ORDER BY {_decode_tps("shadow")})
        FILTER (WHERE {_BOTH_OK}) AS shadow_decode_tps_p50
FROM {TABLE}
WHERE {_WINDOW}
GROUP BY 1
ORDER BY 1
"""

#: The versions of the experiment a summary's window holds results of, newest
#: first. Reads the window whatever version the summary is narrowed to.
_VERSIONS_SQL = f"""
SELECT experiment_version AS version, count(*) AS samples,
    min(created_at) AS first_at, max(created_at) AS last_at
FROM {TABLE}
WHERE experiment_id = $1 AND created_at >= $2 AND created_at < $3
GROUP BY experiment_version
ORDER BY experiment_version DESC
LIMIT {VERSIONS_LIMIT}
"""

#: The columns a page of samples shows; the text is read one sample at a time.
_LIST_COLUMNS = ", ".join(
    ["id", "created_at"]
    + [name for name in COLUMNS if name not in {"prompt", "primary_response", "shadow_response"}]
    + [
        "(prompt IS NOT NULL OR primary_response IS NOT NULL OR shadow_response IS NOT NULL)"
        " AS has_text"
    ]
)

_SAMPLE_SQL = f"""
SELECT id, created_at, {_INSERT_COLUMNS}
FROM {TABLE}
WHERE experiment_id = $1 AND shadow_request_id = $2 AND created_at >= $3
"""

_SPEND_SQL = f"""
SELECT r.experiment_id,
    coalesce(sum(r.shadow_cost_usd), 0) AS cost_usd,
    count(*) FILTER (WHERE r.shadow_status IS NOT NULL) AS copied
FROM unnest($1::text[], $2::timestamptz[]) AS t(experiment_id, since)
JOIN {TABLE} AS r
  ON r.experiment_id = t.experiment_id AND r.created_at >= GREATEST(t.since, $3::timestamptz)
GROUP BY r.experiment_id
"""

# Every experiment id with results, one index probe each (a loose index scan of
# idx_experiment_results_experiment_time) rather than a read of the whole table.
_EXPERIMENT_IDS_SQL = f"""
WITH RECURSIVE experiments AS (
    (SELECT experiment_id FROM {TABLE} ORDER BY experiment_id LIMIT 1)
    UNION ALL
    SELECT (
        SELECT r.experiment_id FROM {TABLE} AS r
        WHERE r.experiment_id > experiments.experiment_id
        ORDER BY r.experiment_id
        LIMIT 1
    )
    FROM experiments
    WHERE experiments.experiment_id IS NOT NULL
)
SELECT experiment_id FROM experiments WHERE experiment_id IS NOT NULL
"""

_PURGE_EXPIRED_SQL = f"""
DELETE FROM {TABLE}
WHERE id = ANY(ARRAY(
    SELECT id FROM {TABLE}
    WHERE created_at < now() - make_interval(days => $1)
    ORDER BY created_at
    LIMIT $2
))
"""

_PURGE_EXPERIMENT_SQL = f"""
DELETE FROM {TABLE}
WHERE id = ANY(ARRAY(
    SELECT id FROM {TABLE}
    WHERE experiment_id = $1 AND created_at < $2
    ORDER BY created_at
    LIMIT $3
))
"""

_PURGE_USER_SQL = f"DELETE FROM {TABLE} WHERE user_id = $1 OR credential_owner_id = $1"

#: Longest a summary's statements may each run.
SUMMARY_STATEMENT_TIMEOUT = "15s"


@dataclass(frozen=True, slots=True)
class ArmOutcome:
    """What one arm of a sample produced; anything not known is None."""

    status_code: int | None = None
    endpoint_id: str | None = None
    served_model_id: str | None = None
    latency_ms: int | None = None
    ttft_ms: int | None = None
    #: First token from request entry when it differs from the serving attempt's TTFT.
    ttft_from_entry_ms: int | None = field(default=None, kw_only=True)
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    reasoning_tokens: int | None = None
    cache_read_tokens: int | None = None
    cost_usd: Decimal | float | None = None
    finish_reason: str | None = None
    error: str | None = None
    #: The answer's text. Its length and keyed hash are always kept; the text
    #: itself only when the experiment and the deployment allow it.
    response_text: str | None = None
    #: The answer's length and keyed hash, from :meth:`ExperimentStore.digest`,
    #: when the text itself is not kept: they take the place of the text's own.
    response_chars: int | None = None
    response_hash: int | None = None


@dataclass(frozen=True, slots=True)
class ShadowOutcome(ArmOutcome):
    """What the shadow produced, with how it ended and when it started."""

    #: ``ok``, ``error``, ``timeout``, ``cancelled``, ``no_capacity``, ...
    status: str | None = None
    #: A short machine-readable class of the failure, such as ``http_429``.
    error_class: str | None = None
    #: Milliseconds from the primary's arrival to the shadow's start.
    started_after_ms: int | None = None


@dataclass(frozen=True, slots=True)
class ExperimentResult:
    """One sampled request of an experiment, with what is known of it so far.

    Either arm may be missing: a later write of the same sample fills in what
    this one leaves empty.
    """

    experiment_id: str
    #: The experiment's version when the sample was taken.
    experiment_version: int
    #: The kind of the variant the shadow ran with (``engine``).
    variant_kind: str
    #: The shadow's request id, minted when the sample is taken: the row's key.
    shadow_request_id: str
    source_model: str
    #: The API the request came in through (``chat``, ``completions``, ``responses``).
    surface: str
    stream: bool = False
    #: The primary's request id, the id of its ``api_logs`` row, once known.
    primary_request_id: str | None = None
    #: An engine variant's target: ``route`` or ``router``, the model, the route.
    target_mode: str | None = None
    target_model: str | None = None
    target_route_id: str | None = None
    #: ``interactive`` or ``batch``.
    request_source: str | None = None
    user_id: str | None = None
    credential_owner_id: str | None = None
    role: str | None = None
    prompt_chars: int | None = None
    #: Why no shadow ran, for a declined sample.
    decline_reason: str | None = None
    primary: ArmOutcome | None = None
    shadow: ShadowOutcome | None = None
    #: The prompt, kept under the same conditions as the answers.
    prompt_text: str | None = None
    #: Whether the experiment asked for the text to be kept.
    store_text: bool = False
    metadata: Mapping[str, Any] = field(default_factory=dict)
    #: When the request was sampled, which every write of it carries alike so
    #: the row is dated by its request, not by whichever arm finished first.
    #: None dates it by its first write.
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class DailySpend:
    """What an experiment's shadows have cost since the start of the UTC day, and how many ran."""

    cost_usd: Decimal
    copied: int


_NO_ARM = ShadowOutcome()


def response_hash_key(secret: str | None) -> bytes:
    """The key answers are hashed with: derived from *secret*, or random without one.

    Both arms of a sample are hashed by the process that served it, so a
    random key still tells identical answers apart; a derived one also lets
    rows from different processes be compared.
    """
    if not secret:
        return os.urandom(32)
    return hmac.new(secret.encode("utf-8"), _HASH_CONTEXT, hashlib.sha256).digest()


def answer_hash(text: str, key: bytes) -> int:
    """A keyed 64-bit hash of *text* without its outer whitespace, as a signed BIGINT.

    Only the first :data:`ANSWER_COMPARED_CHARS` characters count, so an answer
    kept only that far hashes as the whole of it does.
    """
    digest = hashlib.blake2b(
        text[:ANSWER_COMPARED_CHARS].strip().encode("utf-8", "surrogatepass"),
        key=key,
        digest_size=8,
    ).digest()
    return int.from_bytes(digest, "big", signed=True)


def _clean_text(text: str) -> str:
    """*text* as PostgreSQL TEXT takes it: no null bytes, no lone surrogates."""
    text = text.replace("\x00", "")
    if text.isascii():
        return text
    return text.encode("utf-8", "replace").decode("utf-8")


def _bounded(text: str | None, max_chars: int) -> str | None:
    if text is None:
        return None
    return elide_middle(_clean_text(str(text)), max_chars)


def _label(text: str | None) -> str | None:
    """A short value an upstream or an adapter reports, as PostgreSQL TEXT takes it.

    A finish reason or a served model id comes from the provider's reply: a null
    byte in it would fail the whole write, and its length is the provider's.
    """
    return _bounded(text, LABEL_MAX_CHARS)


def _cost(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    if not amount.is_finite() or amount < 0:
        return None
    return min(amount, _MAX_COST).quantize(_COST_QUANTUM, rounding=ROUND_HALF_UP)


def _float(value: Any) -> float | None:
    if value is None:
        return None
    number = float(value)
    return number if math.isfinite(number) else None


#: Two-sided 95% critical values of Student's t, by degrees of freedom; past
#: the last, the normal distribution's. A df between two entries takes the
#: smaller df's value, which errs wide.
_T_95: tuple[tuple[int, float], ...] = (
    (1, 12.706),
    (2, 4.303),
    (3, 3.182),
    (4, 2.776),
    (5, 2.571),
    (6, 2.447),
    (7, 2.365),
    (8, 2.306),
    (9, 2.262),
    (10, 2.228),
    (12, 2.179),
    (15, 2.131),
    (20, 2.086),
    (25, 2.060),
    (30, 2.042),
    (40, 2.021),
    (60, 2.000),
    (120, 1.980),
)
_Z_95 = 1.960


def t_critical_95(df: int) -> float:
    """The two-sided 95% critical value of Student's t for *df* degrees of freedom."""
    if df < 1:
        raise ValueError("degrees of freedom must be at least 1")
    if df > _T_95[-1][0]:
        return _Z_95
    chosen = _T_95[0][1]
    for bound, value in _T_95:
        if bound > df:
            break
        chosen = value
    return chosen


def mean_interval(mean: float | None, sd: float | None, n: int) -> tuple[float, float] | None:
    """The 95% confidence interval of a mean from *n* samples, or None below two."""
    if mean is None or sd is None or n < 2:
        return None
    half = t_critical_95(n - 1) * sd / math.sqrt(n)
    return (mean - half, mean + half)


class MinuteSampleLimitReached(Exception):
    """A minute a page of samples needs holds more than :data:`MAX_MINUTE_SAMPLES` that match.

    Raised by :meth:`ExperimentStore.list_samples_by_minute`, which orders each
    minute a page needs whole and so reads no further.
    """

    def __init__(self, minute: datetime, most: int) -> None:
        """Record the minute and the limit it passes."""
        super().__init__(f"more than {most} samples fall in the minute {minute.isoformat()}")
        self.minute = minute
        self.most = most


def _within_minute_limit(rows: list[Any]) -> None:
    """Raise :class:`MinuteSampleLimitReached` for the newest minute *rows* hold too many of."""
    held = Counter(_minute_of(row["created_at"]) for row in rows)
    over = [minute for minute, count in held.items() if count > MAX_MINUTE_SAMPLES]
    if over:
        raise MinuteSampleLimitReached(max(over), MAX_MINUTE_SAMPLES)


class ExperimentStore:
    """Postgres-backed store of experiment results."""

    def __init__(
        self,
        pool: Any,
        *,
        persist_text: bool = False,
        fence_secret: str | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Wrap an asyncpg pool.

        ``persist_text`` is the deployment's full-content switch
        (``DB_STORE_FULL_CONTENT``): without it no text is stored, whatever an
        experiment asks. With ``fence_secret`` (the erasure fence's), a write
        that names an account checks its tombstone first. ``clock`` paces the
        logging of failed writes.
        """
        self._pool = pool
        self.persist_text = persist_text
        self._fence_secret = fence_secret
        self._hash_key = response_hash_key(fence_secret)
        self._clock = clock
        self._failure_logged_at = -math.inf
        self._failures_unlogged = 0

    def _connection(self) -> Any:
        """A connection from the general pool, waited for a bounded time."""
        return request_connection(self._pool, timeout=GENERAL_ACQUIRE_TIMEOUT_SEC)

    # -- writes ---------------------------------------------------------------

    def keeps_text(self, sample: ExperimentResult) -> bool:
        """Whether a write of *sample* stores its prompt and answers.

        A declined sample has no second answer to read against the user's. Its
        text is in the request log, if the request was logged.
        """
        return self.persist_text and sample.store_text and sample.decline_reason is None

    def digest(self, text: str | None) -> tuple[int | None, int | None]:
        """An answer's length and keyed hash, as a write of its text would store them."""
        if text is None:
            return None, None
        return len(text), answer_hash(text, self._hash_key)

    def row_values(self, sample: ExperimentResult) -> dict[str, Any]:
        """The column values a write of *sample* carries, bounded and cleaned."""
        keep_text = self.keeps_text(sample)
        values: dict[str, Any] = {
            "experiment_id": sample.experiment_id,
            "experiment_version": sample.experiment_version,
            "variant_kind": sample.variant_kind,
            "shadow_request_id": sample.shadow_request_id,
            "primary_request_id": sample.primary_request_id,
            "source_model": sample.source_model,
            "surface": sample.surface,
            "stream": bool(sample.stream),
            "request_source": sample.request_source,
            "user_id": sample.user_id,
            "credential_owner_id": sample.credential_owner_id,
            "role": sample.role,
            "prompt_chars": clamp_int32(sample.prompt_chars),
            "decline_reason": sample.decline_reason,
            "target_mode": sample.target_mode,
            "target_model": sample.target_model,
            "target_route_id": sample.target_route_id,
            "prompt": (
                _bounded(sample.prompt_text, LOGGED_CONTENT_MAX_CHARS) if keep_text else None
            ),
        }
        metadata = dict(sample.metadata)
        for arm, outcome in (("primary", sample.primary), ("shadow", sample.shadow)):
            outcome = outcome or _NO_ARM
            # Separate keys so a later write of one arm leaves the other's clock alone.
            if (entry_ms := clamp_int32(outcome.ttft_from_entry_ms)) is not None:
                metadata[f"{arm}_ttft_from_entry_ms"] = entry_ms
            text = outcome.response_text
            values.update(
                {
                    f"{arm}_endpoint_id": _label(outcome.endpoint_id),
                    f"{arm}_served_model_id": _label(outcome.served_model_id),
                    f"{arm}_latency_ms": clamp_int32(outcome.latency_ms),
                    f"{arm}_ttft_ms": clamp_int32(outcome.ttft_ms),
                    f"{arm}_prompt_tokens": clamp_int32(outcome.prompt_tokens),
                    f"{arm}_completion_tokens": clamp_int32(outcome.completion_tokens),
                    f"{arm}_reasoning_tokens": clamp_int32(outcome.reasoning_tokens),
                    f"{arm}_cache_read_tokens": clamp_int32(outcome.cache_read_tokens),
                    f"{arm}_cost_usd": _cost(outcome.cost_usd),
                    f"{arm}_finish_reason": _label(outcome.finish_reason),
                    f"{arm}_error": _bounded(outcome.error, ERROR_MAX_CHARS),
                    f"{arm}_response_chars": clamp_int32(
                        outcome.response_chars
                        if outcome.response_chars is not None or text is None
                        else len(text)
                    ),
                    f"{arm}_response_hash": (
                        outcome.response_hash
                        if outcome.response_hash is not None or text is None
                        else answer_hash(text, self._hash_key)
                    ),
                    f"{arm}_response": (
                        _bounded(text, LOGGED_CONTENT_MAX_CHARS) if keep_text else None
                    ),
                }
            )
            if arm == "primary":
                values["primary_status_code"] = clamp_int32(outcome.status_code)
        shadow = sample.shadow or _NO_ARM
        values.update(
            {
                "shadow_status": shadow.status,
                "shadow_status_code": clamp_int32(shadow.status_code),
                "shadow_error_class": _label(shadow.error_class),
                "shadow_started_after_ms": clamp_int32(shadow.started_after_ms),
                "metadata": json.dumps(
                    strip_null_bytes(metadata), default=str, separators=(",", ":")
                ),
            }
        )
        return values

    async def record(self, sample: ExperimentResult) -> bool:
        """Write *sample*, or complete the row an earlier write of it began.

        Returns whether the row was written: False when its account was
        erased, or when the write failed. Never raises.
        """
        try:
            values = self.row_values(sample)
            args = (*(values[name] for name in COLUMNS), sample.created_at)
            fence_keys = api_logs_fence_keys(
                fence_secret=self._fence_secret,
                user_id=sample.user_id,
                credential_owner_id=sample.credential_owner_id,
            )
            async with self._connection() as conn:
                if not fence_keys:
                    await conn.execute(_UPSERT_SQL, *args)
                    return True
                async with conn.transaction():
                    await lock_fence_keys_shared(conn, fence_keys)
                    fenced = await conn.fetchval(_FENCED_UPSERT_SQL, *args, fence_keys)
        except Exception as exc:
            self._log_failure(sample, exc)
            return False
        if fenced:
            logger.info(
                "experiment sample %s of experiment %s not recorded: its account was erased",
                sample.shadow_request_id,
                sample.experiment_id,
            )
            return False
        return True

    def _log_failure(self, sample: ExperimentResult, exc: BaseException) -> None:
        """Log a failed write, at most once a minute, with how many went unlogged."""
        now = self._clock()
        if now - self._failure_logged_at < 60:
            self._failures_unlogged += 1
            return
        logger.warning(
            "experiment sample %s of experiment %s not recorded (%d earlier failures unlogged): %r",
            sample.shadow_request_id,
            sample.experiment_id,
            self._failures_unlogged,
            exc,
        )
        self._failure_logged_at = now
        self._failures_unlogged = 0

    # -- reads ----------------------------------------------------------------

    async def summary(
        self,
        experiment_id: str,
        *,
        since: datetime,
        until: datetime,
        bucket_seconds: int,
        version: int | None = None,
    ) -> dict[str, Any]:
        """The comparison of the experiment's two arms over [*since*, *until*).

        Only the samples taken under *version* count when it is given; the
        versions the window holds are listed whatever it is. Read in one
        read-only snapshot, each statement bounded by
        :data:`SUMMARY_STATEMENT_TIMEOUT`.
        """
        window = (experiment_id, since, until, version)
        async with (
            self._connection() as conn,
            conn.transaction(isolation="repeatable_read", readonly=True),
        ):
            await conn.execute(f"SET LOCAL statement_timeout = '{SUMMARY_STATEMENT_TIMEOUT}'")
            totals = await conn.fetchrow(_SUMMARY_SQL, *window)
            declines = await conn.fetch(_DECLINES_SQL, *window)
            statuses = await conn.fetch(_STATUSES_SQL, *window)
            breakdowns = {
                name: await conn.fetch(sql, *window) for name, sql in _BREAKDOWN_SQL.items()
            }
            buckets = await conn.fetch(_BUCKETS_SQL, *window, bucket_seconds)
            versions = await conn.fetch(_VERSIONS_SQL, experiment_id, since, until)
        return _summary(
            totals,
            declines=declines,
            statuses=statuses,
            breakdowns=breakdowns,
            buckets=buckets,
            versions=versions,
            since=since,
            until=until,
            bucket_seconds=bucket_seconds,
            version=version,
        )

    async def list_samples(
        self,
        experiment_id: str,
        *,
        since: datetime,
        outcome: str = "all",
        limit: int = 50,
        before: tuple[datetime, int] | None = None,
        version: int | None = None,
    ) -> tuple[list[dict[str, Any]], tuple[datetime, int] | None]:
        """A page of the experiment's samples since *since*, newest first, without their text.

        *before* is the cursor a previous page returned; *version* keeps the
        samples taken under that version only. Returns the page and the cursor
        of the next one, or None when this is the last.
        """
        condition = OUTCOME_FILTERS.get(outcome)
        if condition is None:
            raise ValueError(f"unknown outcome filter {outcome!r}")
        limit = max(1, min(int(limit), MAX_PAGE_SIZE))
        args: list[Any] = [experiment_id, since]
        narrowing = ""
        if version is not None:
            args.append(version)
            narrowing += f"AND experiment_version = ${len(args)} "
        if before is not None:
            args += [before[0], before[1]]
            narrowing += f"AND (created_at, id) < (${len(args) - 1}, ${len(args)}) "
        args.append(limit + 1)
        sql = (
            f"SELECT {_LIST_COLUMNS} FROM {TABLE} "
            f"WHERE experiment_id = $1 AND created_at >= $2 {narrowing}AND {condition} "
            f"ORDER BY created_at DESC, id DESC LIMIT ${len(args)}"
        )
        async with self._connection() as conn:
            rows = await conn.fetch(sql, *args)
        page = [_sample_dict(row) for row in rows[:limit]]
        cursor = None
        if len(rows) > limit:
            last = rows[limit - 1]
            cursor = (last["created_at"], last["id"])
        return page, cursor

    async def list_samples_by_minute(
        self,
        experiment_id: str,
        *,
        rank: Callable[[int], bytes],
        since: datetime,
        outcome: str = "all",
        limit: int = 50,
        before: tuple[datetime, int] | None = None,
        version: int | None = None,
    ) -> tuple[list[dict[str, Any]], tuple[datetime, int] | None]:
        """A page of the experiment's samples since *since*, newest minute first, without their text.

        Within a minute the samples run by ``rank(row id)``, highest first, and
        by row id where two ranks are equal: never by their time, which
        :meth:`list_samples` pages by. *before* is the cursor a previous page
        returned: the minute of its last sample and that sample's row id.
        *version* keeps the samples taken under that version only. Returns the
        page and the cursor of the next one, or None when this is the last.

        Each minute is read whole, through
        ``idx_experiment_results_experiment_time``: the minute *before* is in,
        then the newest rows older than it until the page is full, and the rest
        of the oldest minute the page needs. So beyond the rows it returns, a
        page reads the rest of its first and last minutes and one row to tell
        that more follow, all in one read-only snapshot, and orders no minute
        holding more than :data:`MAX_MINUTE_SAMPLES` rows.

        A pass through the pages returns every sample written before its first
        page exactly once. One written during the pass comes on a later page
        when its minute is older than the cursor's, or is the cursor's and its
        rank is below the cursor's; otherwise the pass misses it. Most samples
        are written into the newest minute, so a pass may miss some of them, as
        :meth:`list_samples` misses those newer than its cursor.

        Raises:
            ValueError: *outcome* names no filter.
            MinuteSampleLimitReached: A minute the page needs holds more than
                :data:`MAX_MINUTE_SAMPLES` samples that match.
        """
        condition = OUTCOME_FILTERS.get(outcome)
        if condition is None:
            raise ValueError(f"unknown outcome filter {outcome!r}")
        limit = max(1, min(int(limit), MAX_PAGE_SIZE))
        args: list[Any] = [experiment_id]
        narrowing = ""
        if version is not None:
            args.append(version)
            narrowing = f"AND experiment_version = ${len(args)} "
        select = (
            f"SELECT {_LIST_COLUMNS} FROM {TABLE} "
            f"WHERE experiment_id = $1 {narrowing}AND {condition} "
        )

        def order(row: Any) -> tuple[datetime, bytes, int]:
            return _minute_of(row["created_at"]), rank(row["id"]), row["id"]

        async def fetch(
            conn: Any, lower: datetime, upper: tuple[datetime, int] | None, newest: int | None
        ) -> list[Any]:
            """The rows from *lower* on and before *upper*: only the *newest* when given."""
            params = [*args, lower]
            sql = f"{select}AND created_at >= ${len(params)} "
            if upper is not None:
                params += [upper[0], upper[1]]
                sql += f"AND (created_at, id) < (${len(params) - 1}, ${len(params)}) "
            if newest is not None:
                params.append(newest)
                sql += f"ORDER BY created_at DESC, id DESC LIMIT ${len(params)}"
            return list(await conn.fetch(sql, *params))

        ranked: list[tuple[tuple[datetime, bytes, int], Any]] = []
        async with (
            self._connection() as conn,
            conn.transaction(isolation="repeatable_read", readonly=True),
        ):
            older_than: tuple[datetime, int] | None = None
            if before is not None:
                # The cursor's minute, every row of it ranked: those after the
                # cursor start the page. No row id is 0, so (minute, 0) is
                # before every row of a minute.
                minute = _minute_of(before[0])
                position = (minute, rank(before[1]), before[1])
                rows = await fetch(
                    conn, max(since, minute), (minute + _MINUTE, 0), MAX_MINUTE_SAMPLES + 1
                )
                _within_minute_limit(rows)
                keyed = [(order(row), row) for row in rows]
                ranked += [item for item in keyed if item[0] < position]
                older_than = (minute, 0)
            wanted = limit + 1 - len(ranked)
            if wanted > 0:
                rows = await fetch(conn, since, older_than, wanted)
                last = rows[-1] if len(rows) == wanted else None
                if (
                    last is not None
                    and wanted > 1
                    and _minute_of(rows[-2]["created_at"]) == _minute_of(last["created_at"])
                ):
                    # The rest of the oldest minute the page needs, up to one
                    # row past the limit. Were the last row the first read of
                    # its minute, the page would need none of it: sorting after
                    # every other, the row only tells that more follow.
                    minute = _minute_of(last["created_at"])
                    held = sum(_minute_of(row["created_at"]) == minute for row in rows)
                    rows += await fetch(
                        conn,
                        max(since, minute),
                        (last["created_at"], last["id"]),
                        max(1, MAX_MINUTE_SAMPLES + 1 - held),
                    )
                _within_minute_limit(rows)
                ranked += [(order(row), row) for row in rows]
        ranked.sort(key=lambda item: item[0], reverse=True)
        page = ranked[:limit]
        cursor = None
        if len(ranked) > limit:
            minute, _rank, row_id = page[-1][0]
            cursor = (minute, row_id)
        return [_sample_dict(row) for _, row in page], cursor

    async def get_sample(
        self, experiment_id: str, shadow_request_id: str, *, since: datetime
    ) -> dict[str, Any] | None:
        """One sample of the experiment, by its shadow's request id, with any text stored."""
        async with self._connection() as conn:
            row = await conn.fetchrow(_SAMPLE_SQL, experiment_id, shadow_request_id, since)
        return None if row is None else _sample_dict(row)

    async def spend_today(
        self, epochs: Mapping[str, datetime], *, now: datetime | None = None
    ) -> dict[str, DailySpend]:
        """Each experiment's shadows since the start of the current UTC day.

        *epochs* maps each experiment to when it was created: a row older than
        that belongs to an earlier experiment of the same id. An experiment with
        no rows today is absent from the result.
        """
        if not epochs:
            return {}
        now = now or datetime.now(UTC)
        day_start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        ids = list(epochs)
        async with self._connection() as conn:
            rows = await conn.fetch(_SPEND_SQL, ids, [epochs[i] for i in ids], day_start)
        return {
            row["experiment_id"]: DailySpend(
                cost_usd=Decimal(row["cost_usd"]), copied=int(row["copied"])
            )
            for row in rows
        }

    async def delete_experiment_results(
        self, experiment_id: str, *, max_seconds: float = 10.0
    ) -> bool:
        """Delete the experiment's results for up to *max_seconds*; return whether all are gone.

        What is left, the retention job removes once the experiment is gone
        from the settings.
        """
        _, done = await purge_experiment(
            self._pool,
            experiment_id,
            created_before=datetime.now(UTC) + timedelta(minutes=1),
            max_seconds=max_seconds,
        )
        return done


# -- summary assembly ---------------------------------------------------------


def _count(row: Any, key: str) -> int:
    value = row[key]
    return int(value) if value is not None else 0


def _percentiles(values: Any) -> dict[str, float | None]:
    values = list(values or [None] * len(_PERCENTILES))
    return {
        f"p{round(fraction * 100)}": _float(value)
        for fraction, value in zip(_PERCENTILES, values, strict=True)
    }


def _metric(row: Any, metric: str) -> dict[str, Any]:
    arms = {}
    for arm, prefix in (("primary", "p"), ("shadow", "sh")):
        arms[arm] = {
            "n": _count(row, f"{prefix}_{metric}_n"),
            "mean": _float(row[f"{prefix}_{metric}_mean"]),
            **_percentiles(row[f"{prefix}_{metric}_pct"]),
        }
    n = _count(row, f"d_{metric}_n")
    mean = _float(row[f"d_{metric}_mean"])
    interval = mean_interval(mean, _float(row[f"d_{metric}_sd"]), n)
    arms["delta"] = {
        "n": n,
        "mean": mean,
        "median": _float(row[f"d_{metric}_median"]),
        "ci95_low": interval[0] if interval else None,
        "ci95_high": interval[1] if interval else None,
    }
    return arms


def _summary(
    totals: Any,
    *,
    declines: list[Any],
    statuses: list[Any],
    breakdowns: Mapping[str, list[Any]],
    buckets: list[Any],
    since: datetime,
    until: datetime,
    bucket_seconds: int,
    versions: Sequence[Any] = (),
    version: int | None = None,
) -> dict[str, Any]:
    comparable = _count(totals, "s_n")
    success_mean = _float(totals["s_mean"])
    success_interval = mean_interval(success_mean, _float(totals["s_sd"]), comparable)
    return {
        "since": since,
        "until": until,
        "bucket_seconds": bucket_seconds,
        "version": version,
        "versions": [
            {
                "version": int(r["version"]),
                "samples": int(r["samples"]),
                "first_at": r["first_at"],
                "last_at": r["last_at"],
            }
            for r in versions
        ],
        "counts": {
            key: _count(totals, key)
            for key in ("sampled", "declined", "copied", "primary_missing", "shadow_missing")
        },
        "outcomes": {
            key: _count(totals, key)
            for key in (
                "both_ok",
                "primary_ok_shadow_failed",
                "primary_failed_shadow_ok",
                "both_failed",
                "aborted",
            )
        },
        "success": {
            "n": comparable,
            "primary_rate": _float(totals["s_primary_rate"]),
            "shadow_rate": _float(totals["s_shadow_rate"]),
            "delta": success_mean,
            "ci95_low": success_interval[0] if success_interval else None,
            "ci95_high": success_interval[1] if success_interval else None,
        },
        "metrics": {metric: _metric(totals, metric) for metric in METRICS},
        "answers": {
            "compared": _count(totals, "answers_compared"),
            "identical": _count(totals, "answers_identical"),
            "finish_reasons_differ": _count(totals, "finish_reasons_differ"),
        },
        "cost": {
            "shadow_usd": _float(totals["shadow_cost_usd"]) or 0.0,
            "primary_usd": _float(totals["primary_cost_usd"]) or 0.0,
        },
        "declines": [{"reason": r["reason"], "count": int(r["count"])} for r in declines],
        "shadow_statuses": [
            {"status": r["status"], "error_class": r["error_class"], "count": int(r["count"])}
            for r in statuses
        ],
        "breakdowns": {
            name: [
                {
                    "key": r["key"],
                    "samples": int(r["samples"]),
                    "both_ok": int(r["both_ok"]),
                    "primary_failed": int(r["primary_failed"]),
                    "shadow_failed": int(r["shadow_failed"]),
                    "declined": int(r["declined"]),
                    "latency_delta_ms": _float(r["latency_delta_ms"]),
                    "ttft_delta_ms": _float(r["ttft_delta_ms"]),
                    "decode_tps_delta": _float(r["decode_tps_delta"]),
                }
                for r in rows
            ]
            for name, rows in breakdowns.items()
        },
        "buckets": [
            {
                "start": r["start"],
                **{
                    key: int(r[key])
                    for key in (
                        "samples",
                        "declined",
                        "shadow_ok",
                        "shadow_failed",
                        "primary_failed",
                        "both_ok",
                    )
                },
                **{
                    key: _float(r[key])
                    for key in (
                        "primary_latency_p50",
                        "shadow_latency_p50",
                        "primary_ttft_p50",
                        "shadow_ttft_p50",
                        "primary_decode_tps_p50",
                        "shadow_decode_tps_p50",
                    )
                },
            }
            for r in buckets
        ],
    }


def _sample_dict(row: Any) -> dict[str, Any]:
    sample = dict(row)
    metadata = sample.get("metadata")
    if isinstance(metadata, str):
        try:
            sample["metadata"] = json.loads(metadata)
        except ValueError:
            sample["metadata"] = {}
    for key in ("primary_cost_usd", "shadow_cost_usd"):
        if sample.get(key) is not None:
            sample[key] = float(sample[key])
    return sample


def _minute_of(moment: datetime) -> datetime:
    """The UTC minute *moment* falls in, as its start: its seconds cut."""
    return moment.astimezone(UTC).replace(second=0, microsecond=0)


# -- deletion -----------------------------------------------------------------


async def purge_user(conn: Any, user_id: str) -> int:
    """Delete the rows naming *user_id*, on *conn*; return how many.

    Called by the account hard delete once the account's tombstone is
    committed (``PostgresLogStore.hard_delete_user_data``), so a write still
    in flight either committed before and is deleted here, or finds the
    tombstone and writes nothing.
    """
    return command_tag_count(await conn.execute(_PURGE_USER_SQL, user_id))


async def result_experiment_ids(pool: Any) -> set[str]:
    """The ids of every experiment that has results."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(_EXPERIMENT_IDS_SQL)
    return {row["experiment_id"] for row in rows}


async def purge_expired(
    pool: Any, *, retention_days: int = RETENTION_DAYS, batch: int = PURGE_BATCH
) -> int:
    """Delete the rows created more than *retention_days* ago; return how many.

    In statements of at most *batch* rows, until one finds fewer, so none holds
    many locks or runs long; each takes a pooled connection only for itself.
    """
    retention_days = max(1, int(retention_days))
    purged = 0
    while True:
        async with pool.acquire() as conn:
            deleted = command_tag_count(
                await conn.execute(_PURGE_EXPIRED_SQL, retention_days, batch)
            )
        purged += deleted
        if deleted < batch:
            return purged


async def purge_experiment(
    pool: Any,
    experiment_id: str,
    *,
    created_before: datetime,
    batch: int = PURGE_BATCH,
    max_seconds: float | None = None,
) -> tuple[int, bool]:
    """Delete the experiment's rows created before *created_before*, in batches.

    Stops after *max_seconds* when given. Returns how many rows went and
    whether none is left.
    """
    deadline = None if max_seconds is None else time.monotonic() + max_seconds
    purged = 0
    while True:
        async with pool.acquire() as conn:
            deleted = command_tag_count(
                await conn.execute(_PURGE_EXPERIMENT_SQL, experiment_id, created_before, batch)
            )
        purged += deleted
        if deleted < batch:
            return purged, True
        if deadline is not None and time.monotonic() >= deadline:
            return purged, False


async def retention_job(
    pool: Any,
    retention_days: Callable[[], int | None],
    live_experiment_ids: Callable[[], Awaitable[Collection[str] | None]],
) -> None:
    """The hourly purge, for the scheduler: never raises.

    Deletes the rows older than ``retention_days()``, then the rows of experiments no
    longer configured, once they are :data:`ORPHAN_GRACE` old. When
    ``retention_days()`` is None (the setting has not loaded), nothing is
    deleted by age; when ``live_experiment_ids()`` cannot say which experiments exist
    (None), no experiment's rows are taken for orphans.
    """
    started_at = time.monotonic()
    expired = orphaned = 0
    outcome = "error"
    try:
        days = retention_days()
        if days is None:
            logger.warning(
                "experiment_retention: the retention setting has not loaded; "
                "deleting nothing by age this time"
            )
        else:
            expired = await purge_expired(pool, retention_days=days)
        live = await live_experiment_ids()
        if live is not None:
            cutoff = datetime.now(UTC) - ORPHAN_GRACE
            for experiment_id in sorted(await result_experiment_ids(pool) - set(live)):
                deleted, _ = await purge_experiment(pool, experiment_id, created_before=cutoff)
                orphaned += deleted
        outcome = "ok"
    except Exception:
        logger.exception("experiment_retention failed")
    finally:
        logger.info(
            "experiment_retention: expired=%d orphaned=%d duration_ms=%d outcome=%s",
            expired,
            orphaned,
            int((time.monotonic() - started_at) * 1000),
            outcome,
        )


def register_retention_job(
    scheduler: Any,
    pool: Any,
    *,
    retention_days: Callable[[], int | None],
    live_experiment_ids: Callable[[], Awaitable[Collection[str] | None]],
) -> None:
    """Register the hourly purge of experiment results on the existing AsyncIOScheduler."""
    from apscheduler.triggers.cron import CronTrigger

    scheduler.add_job(
        retention_job,
        trigger=CronTrigger(minute=_PURGE_MINUTE, timezone=UTC),
        args=[pool, retention_days, live_experiment_ids],
        id="experiment_retention",
        replace_existing=True,
        misfire_grace_time=600,
        coalesce=True,
        max_instances=1,
    )
    logger.info("experiment_retention: registered on scheduler (cron minute=%d)", _PURGE_MINUTE)
