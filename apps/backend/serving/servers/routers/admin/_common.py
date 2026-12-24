"""Shared helpers for admin sub-routers.

A helper belongs here only if it is used by two or more sub-routers.
Single-domain helpers live in their owner file. Adding a helper here
that has only one caller is a smell — move it.
"""

from __future__ import annotations

import contextlib
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from routing.endpoints import endpoint_id_for_adapter
from serving.schemas_admin import AdminHistogramBucket

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    import asyncpg

    from serving.config.runtime_settings import RuntimeSettings
    from serving.storage.base import OperationalStore


# Nimbus and RouteWise use the same lookback windows and bucket widths, in seconds.
DECISIONS_RANGE_SECONDS: dict[str, tuple[int, int]] = {
    "24h": (86_400, 3_600),
    "7d": (604_800, 21_600),
    "30d": (2_592_000, 86_400),
}


#: The most rows one page of a list may have.
MAX_PAGE_ROWS = 1000
#: The largest ``OFFSET`` PostgreSQL reads, a ``bigint``.
_MAX_OFFSET = 2**63 - 1


def clamp_page(limit: int, offset: int) -> tuple[int, int]:
    """*limit* and *offset* within what one page may ask of the database.

    Clamped rather than refused, so that no caller of an endpoint that took
    any number gets a new error.
    """
    return min(max(limit, 0), MAX_PAGE_ROWS), min(max(offset, 0), _MAX_OFFSET)


def require_db_pool(pool: asyncpg.Pool | None) -> asyncpg.Pool:
    """Enforce the admin analytics routes' existing missing-database response."""
    if pool is None:
        raise HTTPException(500, "Database not configured")
    return pool


def require_audited_pool(
    pool: asyncpg.Pool | None, op_store: OperationalStore | None
) -> asyncpg.Pool:
    """Require the audit writer before an analytics route accesses the data."""
    if op_store is None:
        raise HTTPException(500, "Database not configured")
    return require_db_pool(pool)


def require_runtime_settings(rt: RuntimeSettings | None) -> RuntimeSettings:
    """Return the singleton or raise 503 if the app hasn't initialized it yet."""
    if rt is None:
        raise HTTPException(status_code=503, detail="Runtime settings not initialized")
    return rt


def _to_json_safe(value: Any) -> Any:
    """Convert values to JSON-serializable primitives."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _to_json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_to_json_safe(item) for item in value]
    return value


def _serialize_for_audit(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize data dict to JSON-safe primitives for audit logging."""
    return {key: _to_json_safe(value) for key, value in data.items()}


def _build_histogram(
    edges: tuple[float, ...],
    counts_by_bucket: dict[int, int],
) -> list[AdminHistogramBucket]:
    """Map width_bucket() index -> AdminHistogramBucket list with edge bounds.

    width_bucket(x, ARRAY[edges]) returns:
      0  -> x < edges[0]    (underflow; ignored, metrics are non-negative)
      k  -> edges[k-1] <= x < edges[k]   for 1 <= k <= len(edges)-1
      N  -> x >= edges[-1]  (overflow; open-ended upper bound)
    where N = len(edges).

    We always emit one bucket per (edge[k-1], edge[k]) pair plus a final
    open-ended bucket, even if the count is zero, so the UI can render a
    consistent bar chart.
    """
    n_edges = len(edges)
    buckets: list[AdminHistogramBucket] = []
    # Buckets 1..N-1 are bounded.
    for k in range(1, n_edges):
        buckets.append(
            AdminHistogramBucket(
                lower_bound=float(edges[k - 1]),
                upper_bound=float(edges[k]),
                count=int(counts_by_bucket.get(k, 0)),
            )
        )
    # Final overflow bucket (index N): [edges[-1], +inf).
    buckets.append(
        AdminHistogramBucket(
            lower_bound=float(edges[-1]),
            upper_bound=None,
            count=int(counts_by_bucket.get(n_edges, 0)),
        )
    )
    return buckets


def _escape_ilike_substring_term(term: str) -> str:
    """Escape LIKE wildcards so ``ILIKE`` performs literal substring matching."""
    return term.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")


# The accounts a typed search names, by any identifier the console shows (the first-run
# administrator has a login name and no email).
_NAMED_ACCOUNTS_SQL = "SELECT id FROM users WHERE " + " OR ".join(
    f"{column} ILIKE '%' || $1 || '%' ESCAPE '\\'"
    for column in ("id", "user_name", "email", "login_name")
)


async def accounts_named(pool: asyncpg.Pool, typed: str | None) -> tuple[str, ...] | None:
    """The ids to look for in ``api_logs`` for a typed user search; None without one.

    The accounts whose id, name, email or login name contains *typed*, and *typed*
    itself, for the requests of an id that has no account. Looked up first, on
    their own: as one condition over ``api_logs`` and the joined ``users`` the
    search could use no index, so every request of the period was read and joined,
    and a search that matched little took longest. Bind the ids as a parameter. The
    planner cannot tell how many a subquery returns.
    """
    if not typed:
        return None
    async with pool.acquire() as conn:
        rows = await conn.fetch(_NAMED_ACCOUNTS_SQL, _escape_ilike_substring_term(typed))
    return tuple(sorted({*(row["id"] for row in rows), typed}))


@contextlib.asynccontextmanager
async def planned_reads(pool: asyncpg.Pool) -> AsyncIterator[asyncpg.Connection]:
    """A connection whose reads of ``api_logs`` are each planned for their own values.

    A connection keeps its statements prepared, and after five runs PostgreSQL may
    plan one once, for any accounts and times. Such a plan read every request of the
    period for an account that had one, and all requests that were left for each page
    of an export. The setting ends with the read-only transaction the reads are in.
    """
    async with pool.acquire() as conn, conn.transaction(readonly=True):
        await conn.execute("SET LOCAL plan_cache_mode = force_custom_plan")
        yield conn


def _round_or_none(value: Any, digits: int = 2) -> float | None:
    """Coerce a numeric DB value to float and round, or return None."""
    if value is None:
        return None
    return round(float(value), digits)


def _truncate_hour(dt: datetime) -> datetime:
    """Floor a datetime to the start of its hour (preserving tzinfo)."""
    return dt.replace(minute=0, second=0, microsecond=0)


def _require_aware_utc(dt: datetime, name: str) -> datetime:
    """Reject timezone-naive datetimes; convert tz-aware values to UTC.

    Naive datetimes silently compare to TIMESTAMPTZ using the server/session
    timezone, which produces surprising windows for callers in other zones.
    """
    if dt.tzinfo is None:
        raise HTTPException(
            status_code=400,
            detail=f"`{name}` must be timezone-aware (e.g. ...Z or ...+00:00)",
        )
    return dt.astimezone(UTC)


# --- Recent Requests outcome classes -----------------------------------------
#
# A caller that hangs up mid-stream is logged by
# ``completions_stream._finalize_cancelled`` as status 499 — nginx's "client
# closed request" convention — precisely so the abort is not counted as a
# service fault. The row still carries a non-null ``error``
# ("Client disconnected before the stream completed"), so the historical
# "errors only" predicate sweeps it up alongside real failures and a burst of
# benign disconnects buries the handful of 5xx rows that matter.
#
# The status alone does NOT identify that path. Both failure handlers log
# whatever status they can pull off the upstream exception
# (``routing_info._status_code_from_exception``), so an OpenAI-compatible
# provider that answers 499 — anything behind nginx, including another gateway
# running this software — is logged as an ordinary failure at status 499.
# Classifying every 499 as a local disconnect would take that genuine upstream
# failure out of the error counts and hide it from error triage, which is the
# expensive direction to be wrong in.
#
# So a disconnect is the conjunction: status 499 AND the ``terminal_state`` the
# cancellation path stamps into metadata. The status is kept in the predicate
# even though the terminal state implies it — it narrows on an indexed column
# before the JSONB extraction on a high-volume table.
#
# Rows written before ``terminal_state`` existed (2026-08-27) carry no such key
# and so count as errors, exactly as they did before this split. That is the
# safe fallback: a disconnect left among the errors is the status quo, while a
# real failure moved out of them is a regression.
#
# Note that ``serving.admin.failed_request_alerter.FAILURE_PREDICATE_SQL``
# excludes 499 as a whole class. That is deliberately looser — it decides what
# pages Slack, not what an admin reads — and is left alone here.
CLIENT_DISCONNECT_STATUS_CODE = 499
CLIENT_DISCONNECT_TERMINAL_STATE = "client_disconnect"


def client_disconnect_sql(column_prefix: str = "l.") -> str:
    """Return the SQL predicate matching a gateway-recorded client disconnect.

    ``column_prefix`` is the table alias (with its dot) the caller's query uses,
    or ``""`` for an unaliased one. Only the module's own constants are
    interpolated — nothing here takes caller input.
    """
    return (
        f"({column_prefix}status_code = {CLIENT_DISCONNECT_STATUS_CODE} "
        f"AND {column_prefix}metadata->>'terminal_state' "
        f"= '{CLIENT_DISCONNECT_TERMINAL_STATE}')"
    )


# ``error`` set, or a status outside 2xx/3xx: every row that did not succeed,
# client disconnects and "model queued" answers included.
_OUTCOME_NOT_SUCCEEDED_SQL = (
    "(l.error IS NOT NULL OR l.status_code IS NULL OR l.status_code < 200 OR l.status_code >= 400)"
)

#: Errors less client disconnects, "model queued" answers still in. The request
#: volume cards count errors with it: they leave the queued rows out of every
#: count already, and their stored hours are keyed on this text, so it stays as
#: it was written (see ``request_volume.DEFINITION``).
NOT_SUCCEEDED_EXCLUDING_DISCONNECTS_SQL = (
    f"({_OUTCOME_NOT_SUCCEEDED_SQL} AND {client_disconnect_sql()} IS NOT TRUE)"
)

# An on-demand upstream's "model queued" 503: the model's deployment is waiting
# for capacity (a cluster job queued for a node) and nothing ran. The batch
# worker puts its item back without spending the attempt, the failed-request
# alerter and the request volume cards leave the row out, and so do the error
# outcomes here: a model queued for an hour would otherwise fill the error list
# with a batch's waits. ``format_exception_for_db`` prefixes the class name, so
# the anchored match is exactly ``serving.exceptions.UpstreamModelQueued``; any
# other 503 is still an error. ``IS NOT TRUE`` because the match is NULL on a
# row with no ``error``.
MODEL_QUEUED_ERROR_PREFIX = "UpstreamModelQueued:"
_OUTCOME_MODEL_QUEUED_SQL = f"(l.error LIKE '{MODEL_QUEUED_ERROR_PREFIX}%')"
_OUTCOME_ANY_ERROR_SQL = (
    f"({_OUTCOME_NOT_SUCCEEDED_SQL} AND {_OUTCOME_MODEL_QUEUED_SQL} IS NOT TRUE)"
)

# Outcome filters for the Recent Requests list and its JSONL export. Predicates
# are constant (no bind parameters), so a caller can append them to its WHERE
# clauses without disturbing its own placeholder numbering.
#
# ``IS NOT TRUE``, not ``NOT``: the disconnect predicate evaluates to NULL on a
# row with no status or no metadata, and plain ``NOT NULL`` is NULL, which would
# silently drop those rows from ``errors_excluding_disconnects``. A request that
# never got a status back is a failure and must stay in that list.
REQUEST_OUTCOME_FILTERS: dict[str, str] = {
    # No predicate — every row in the window.
    "all": "",
    "errors": _OUTCOME_ANY_ERROR_SQL,
    "errors_excluding_disconnects": (
        f"({NOT_SUCCEEDED_EXCLUDING_DISCONNECTS_SQL} AND {_OUTCOME_MODEL_QUEUED_SQL} IS NOT TRUE)"
    ),
    "client_disconnect": client_disconnect_sql(),
    "model_queued": _OUTCOME_MODEL_QUEUED_SQL,
}


def resolve_request_outcome_filter(outcome: str | None) -> str:
    """Return the SQL predicate for a Recent Requests ``outcome`` filter.

    Returns an empty string when no outcome predicate applies.

    Unlike the ``request_type`` filter, an unrecognized value is rejected rather
    than ignored. Silently dropping a mistyped outcome would answer "show me the
    client disconnects" with the unfiltered stream, and an admin reading that
    page has no way to tell it apart from a window with no disconnects in it.
    """
    if outcome is None or outcome == "":
        return ""
    try:
        return REQUEST_OUTCOME_FILTERS[outcome]
    except KeyError:
        raise HTTPException(
            status_code=422,
            detail=(f"`outcome` must be one of: {', '.join(sorted(REQUEST_OUTCOME_FILTERS))}"),
        ) from None


# Where a logged request came from. The batch worker stamps every request it
# runs with its batch (``api_logs.batch_job_id``, see serving/batch/dispatch.py),
# and no other path sets that column, so ``interactive`` is everything else: API,
# console and Playground traffic. The admin Recent Requests tab lists only that;
# the Batches tab lists the batch requests on their own. Constant predicates, like
# the outcome filters, so a caller appends them without renumbering placeholders.
# ``idx_api_logs_source`` (timestamp, batch_job_id), built in the background by
# ``serving.storage.perf_metrics_index``, keeps a window's count under either
# predicate an index-only scan, as the unfiltered count is.
REQUEST_SOURCE_FILTERS: dict[str, str] = {
    # No predicate: every row in the window.
    "all": "",
    "interactive": "l.batch_job_id IS NULL",
    "batch": "l.batch_job_id IS NOT NULL",
}


def resolve_request_source_filter(source: str | None) -> str:
    """Return the SQL predicate for a Recent Requests ``source`` filter.

    Empty when no predicate applies: no ``source`` at all, or ``"all"``. As for
    ``outcome``, an unrecognized value is a 422 rather than ignored: answering
    "the batch requests" with every request would pass for a window that held
    nothing but batch traffic.
    """
    if source is None or source == "":
        return ""
    try:
        return REQUEST_SOURCE_FILTERS[source]
    except KeyError:
        raise HTTPException(
            status_code=422,
            detail=f"`source` must be one of: {', '.join(sorted(REQUEST_SOURCE_FILTERS))}",
        ) from None


def request_source_is_batch(source: str | None) -> bool | None:
    """Say which rows a ``source`` filter keeps, for a store that takes no SQL.

    None for every row, False for the requests the batch worker did not run,
    True for those it did. Validated as :func:`resolve_request_source_filter`.
    """
    predicate = resolve_request_source_filter(source)
    if not predicate:
        return None
    return predicate == REQUEST_SOURCE_FILTERS["batch"]


def raw_route_entries(route: Any) -> list[tuple[Any, float, str]]:
    """Return ``(adapter, weight, endpoint_id)`` tuples for *route* before runtime filters."""
    raw_adapters = getattr(route, "raw_adapters", None)
    if raw_adapters:
        return list(raw_adapters)
    return [
        (adapter, float(weight), endpoint_id_for_adapter(adapter))
        for adapter, weight in route.adapters
    ]


def is_canonical_model(model_id: str, route: Any) -> bool:
    """Whether *model_id* is the model's own published name, not an alias of it."""
    return (
        getattr(route, "published", True)
        and bool(route.adapters)
        and route.adapters[0][0].config.id == model_id
    )


def nimbus_engine(adapter: Any) -> dict | None:
    """Return the runtime binding for an adapter owned by the Nimbus model editor."""
    metadata = getattr(adapter.config, "route_metadata", None) or {}
    engine = metadata.get("nimbus_engine")
    return engine if isinstance(engine, dict) else None


def release_test_slot(
    not_before: dict[str, float], admin_id: str, previous_deadline: float
) -> None:
    """Give back a reservation for a test that was never sent.

    *not_before* is the earliest next test per administrator, on the monotonic
    clock; each kind of test keeps its own. Restores the administrator's
    previous deadline rather than clearing it, so a request rejected for a bad
    URL cannot reset a window that was already running. A deadline in the past
    is dropped, which also keeps the map from growing with every administrator
    who ever pressed the button.
    """
    if previous_deadline > time.monotonic():
        not_before[admin_id] = previous_deadline
    else:
        not_before.pop(admin_id, None)


def security_action(verb: str, keys: list[str]) -> str:
    """Name what a password confirms: "Changing SMTP_HOST", "Changing A, B and 3 more"."""
    shown = keys[:3]
    named = ", ".join(shown)
    if len(keys) > len(shown):
        named = f"{named} and {len(keys) - len(shown)} more"
    return f"{verb} {named}"
