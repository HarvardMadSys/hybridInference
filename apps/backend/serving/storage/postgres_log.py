"""PostgreSQL implementation of LogStore (api_logs)."""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import json
import time
from typing import TYPE_CHECKING, Any

from serving.accounting import get_accounting_policy
from serving.analytics.automation_score import score_users_from_logs
from serving.analytics.duplicate_accounts import (
    SCAN_BUDGET_SEC,
    ScannedWindow,
    gather_duplicate_scan,
)
from serving.experiments import isolation
from serving.storage import (
    account_rows,
    admin_view_results,
    alert_history_store,
    daily_activity_rollup,
    experiment_store,
    user_active_hours,
    user_activity,
    user_usage_rollup,
)
from serving.storage.base import LogStore, Row
from serving.storage.bounded_log import bound_payload_leftovers
from serving.storage.erasure_fence import (
    api_logs_fence_keys,
    check_erasure_fence,
    establish_erasure_fence,
    fence_account_digest,
    insert_api_logs_row,
    insert_api_logs_rows,
    validate_or_init_fingerprint,
)
from serving.storage.payload_dedup import strip_duplicated_payload_keys
from serving.storage.pools import history_read_connection
from serving.storage.response_flags import output_metadata
from serving.storage.utils import (
    agent_name_from_prompt,
    calculate_cost,
    clamp_int32,
    command_tag_count,
    conversation_shape,
    float_or_none,
    json_safe,
    strip_null_bytes,
    user_message_stats,
)
from serving.utils.logging import get_logger
from serving.utils.single_flight import SingleFlightCache
from serving.utils.token_utils import normalize_usage

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence

    import asyncpg

logger = get_logger(__name__)


def _metadata_dict(value: object) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value:
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return decoded if isinstance(decoded, dict) else {}
    return {}


def _string_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


# The window predicate shared by the two grant queries. ``agent_job_id`` is
# the indexed access path (``idx_api_logs_agent_job``); the grant recorded
# in metadata is the exact predicate, so two grants minted for one external
# job (a retained thread re-minting across generations) stay apart. The
# insert timestamp is a safe lower pre-filter because it is never earlier
# than the request's start, and deliberately not an upper bound: a request
# that started inside the window but was logged after it closed belongs to
# the window.
_GRANT_WINDOW_WHERE = """
    agent_job_id = $1
    AND metadata->>'agent_grant_id' = $2
    AND timestamp >= $3
    AND (metadata->>'request_started_at')::timestamptz >= $3
    AND (metadata->>'request_started_at')::timestamptz < $4
"""

_GRANT_METRIC_COLUMNS = {
    "tokens_in": "prompt_tokens",
    "tokens_out": "completion_tokens",
    "cache_read": "cache_read_tokens",
    "cache_write": "cache_write_tokens",
    "reasoning": "reasoning_tokens",
    "spent_usd": "cost_usd",
    "spent_amount": "COALESCE(cost_amount, cost_usd)",
}

#: How long a user's dashboard usage (``get_user_usage_detail``) is answered from
#: memory. The figures move with every request the user makes, and the
#: dashboard shows them as they stood a moment ago; half a minute bounds what a
#: user refreshing it, or a script polling it, costs the database to one read
#: per window set.
USER_USAGE_CACHE_TTL_SEC = 30.0
#: Users whose usage is kept at once; the least recently computed goes first.
USER_USAGE_CACHE_ENTRIES = 4096

#: How long a user's dashboard activity (``get_user_activity``) is answered from
#: memory. Its figures are by the day, and its breakdown reads up to
#: ``user_activity.BREAKDOWN_WINDOW`` request rows: a minute bounds what a user
#: refreshing the dashboard, or a script polling it, costs the database to one
#: read per period. An answer whose breakdown or previous totals were stopped at
#: their timeout is kept as well, rather than read again at once.
USER_ACTIVITY_CACHE_TTL_SEC = 60.0

#: How long a user's active hours (``get_user_active_hours``) are answered from
#: memory, per user, period and time zone: as long as the activity above.
USER_ACTIVE_HOURS_CACHE_TTL_SEC = 60.0

#: How long a duplicate-account scan's result is reused for the same window and
#: bounds: repeated clicks and a second administrator cost one scan, not two.
DUPLICATE_SCAN_CACHE_TTL_SEC = 30.0

#: How many of an account's newest requests of the last 30 days the admin user
#: detail names the models of (``models_used``): the user Requests page's
#: window. No index holds a request's model beside its account, so each request
#: counted is a row read from the table: the whole 30 days of a busy batch
#: account, about a million rows, took 7 to 14 seconds, where this many take a
#: few tens of milliseconds, and a few seconds at most when they are not cached.
USER_DETAIL_MODELS_WINDOW = 10_000


def _user_detail_models_sql() -> str:
    """``models`` and ``capped``: the account's (``$1``) models, as ``models_used`` names them.

    The models of its newest :data:`USER_DETAIL_MODELS_WINDOW` requests of the
    last 30 days, and whether it made more than that in them. Both read the
    account's own rows newest first (:mod:`serving.storage.account_rows`), under
    its read settings; ``capped`` reads only the index, which holds every column
    it needs.
    """
    newest = (
        "FROM api_logs WHERE user_id = $1 AND timestamp >= NOW() - INTERVAL '30 days' "
        f"ORDER BY {account_rows.newest_first()}"
    )
    return (
        "SELECT ARRAY(SELECT DISTINCT model_id FROM "
        f"(SELECT model_id {newest} LIMIT {USER_DETAIL_MODELS_WINDOW}) AS newest) AS models, "
        f"EXISTS (SELECT 1 {newest} OFFSET {USER_DETAIL_MODELS_WINDOW}) AS capped"
    )


# What :meth:`PostgresLogStore.log_request` writes to ``api_logs``: the columns,
# and their values over the statement's parameters, in the same order.
_LOG_COLUMNS = """
    request_id, model_id, provider,
    temperature, top_p, max_tokens, seed, stream,
    ttft_ms, latency_ms,
    prompt_tokens, completion_tokens, reasoning_tokens, total_tokens,
    cache_read_tokens, cache_write_tokens, cost_usd,
    prompt, response, request_payload,
    status_code, error, user_id, session_id, metadata,
    tools, upstream_cost_usd,
    num_turns, num_user_turns, num_tool_calls,
    last_user_msg_chars, last_user_msg_entropy, last_user_msg_hash,
    served_model_id, served_endpoint_id, agent_job_id, batch_job_id, key_id, project_id,
    cost_amount, accounting_currency
"""
_LOG_VALUES = """
    $1, $2, $3,
    $4, $5, $6, $7, $8,
    $9, $10,
    $11, $12, $13, $14,
    $15, $16, $17,
    $18, $19, $20::jsonb,
    $21, $22, $23, $24, $25::jsonb,
    $26::jsonb, $27,
    $28, $29, $30,
    $31, $32, $33,
    $34, $35, $36, $37, $38, $39,
    $40, $41
"""
_LOG_UNNEST_TYPES = (
    "text",
    "text",
    "text",
    "float8",
    "float8",
    "int4",
    "int4",
    "bool",
    "int4",
    "int4",
    "int4",
    "int4",
    "int4",
    "int4",
    "int4",
    "int4",
    "numeric",
    "text",
    "text",
    "text",
    "int4",
    "text",
    "text",
    "text",
    "text",
    "text",
    "numeric",
    "int4",
    "int4",
    "int4",
    "int4",
    "float4",
    "int8",
    "text",
    "text",
    "text",
    "text",
    "int8",
    "text",
    "numeric",
    "text",
)
_LOG_JSONB_COLUMNS = frozenset({"request_payload", "metadata", "tools"})
#: How much text the rows of one write hold before the next row starts another.
#: Preparing and sending rows holds the event loop in proportion to their text,
#: so large conversations are written one at a time; small rows share a write.
#: The newest user message counts on its own too: it is read in full for its
#: figures, also where conversations are not stored.
_LOG_WRITE_MAX_CHARS = 1 << 20
_NEWEST_MESSAGE_CHARS = [col.strip() for col in _LOG_COLUMNS.split(",")].index(
    "last_user_msg_chars"
)
if len([col.strip() for col in _LOG_COLUMNS.split(",") if col.strip()]) != len(_LOG_UNNEST_TYPES):
    raise RuntimeError("_LOG_COLUMNS and _LOG_UNNEST_TYPES must stay aligned")


async def _read_account_usage(conn: asyncpg.Connection, user_id: str) -> dict[str, Any]:
    """*user_id*'s usage as the admin user and key details show it.

    ``today`` and ``month``: the request count, ``cost_usd`` and ``cost_amount``
    of each, and the rest of the dashboard's figures, through the daily rollup
    (:func:`user_usage_rollup.fetch_usage_windows`); ``models_used``, sorted,
    and ``models_used_capped`` (:data:`USER_DETAIL_MODELS_WINDOW`); and
    ``last_request_at``, the account's newest request's time or None.
    """
    windows = await user_usage_rollup.fetch_usage_windows(conn, user_id, ("today", "month"))
    async with conn.transaction(readonly=True):
        await conn.execute(account_rows.NEWEST_FIRST_READ_SETTINGS)
        models = await conn.fetchrow(_user_detail_models_sql(), user_id)
    last_request_at = await conn.fetchval(
        "SELECT MAX(timestamp) FROM api_logs WHERE user_id = $1", user_id
    )
    return {
        "today": windows["today"],
        "month": windows["month"],
        "models_used": sorted(models["models"]),
        "models_used_capped": bool(models["capped"]),
        "last_request_at": last_request_at,
    }


def _window_usage(window: dict[str, Any]) -> dict[str, Any]:
    """The key detail's figures of a window of :func:`_read_account_usage`."""
    return {
        "cost_usd": window["cost_usd"],
        "cost_amount": window["cost_amount"],
        "requests": window["requests"],
    }


#: Log rows one statement of a hard delete removes. A row keeps up to about 8 MB
#: of conversation (:mod:`serving.storage.bounded_log`), so that even a slice of
#: the largest is deleted well within the pool's statement timeout.
_ERASE_SLICE_ROWS = 200

# One slice of the rows naming an account ($1), and the UTC days they were on. A
# row is locked as it is picked, so one that another delete takes meanwhile is
# passed over, not counted: fewer than $2 means that none is left.
_ERASE_SLICE_SQL = """
WITH deleted AS (
    DELETE FROM api_logs
    WHERE id = ANY(ARRAY(SELECT id FROM api_logs WHERE {picked} LIMIT $2 FOR UPDATE))
    RETURNING timestamp
)
SELECT COUNT(*) AS n,
       COALESCE(
           array_agg(DISTINCT (timestamp AT TIME ZONE 'UTC')::date)
               FILTER (WHERE timestamp IS NOT NULL),
           '{{}}'
       ) AS days
FROM deleted
"""

# One statement for each of the two columns that name an account, read through that
# column's own index. For a caller's rows that takes the order (see
# :mod:`serving.storage.account_rows`): left to its estimates, the planner reads the
# table itself for a heavy account, and all of it to find that no row is left.
_ERASE_SLICES_SQL = tuple(
    _ERASE_SLICE_SQL.format(picked=picked)
    for picked in (
        f"user_id = $1 ORDER BY {account_rows.newest_first()}",
        "metadata->>'credential_owner_id' = $1",
    )
)


class PostgresLogStore(LogStore):
    """LogStore backed by an asyncpg connection pool."""

    #: Advertise :meth:`log_requests` batch writes explicitly so test mocks do
    #: not accidentally opt in via ``MagicMock`` attribute synthesis.
    batch_log_requests = True

    def __init__(
        self,
        pool: asyncpg.Pool,
        *,
        store_full_prompts: bool = True,
        fence_secret: str | None = None,
    ) -> None:
        """Initialize with an existing asyncpg pool.

        Args:
            pool: Shared asyncpg connection pool.
            store_full_prompts: If False, prompt and response fields will be NULL.
            fence_secret: Server secret used to derive non-reversible
                erasure-fence digests. Resolved at startup by
                :func:`serving.storage.erasure_fence.resolve_fence_secret`,
                which fails closed if no stable secret is configured.
        """
        self.pool = pool
        self.store_full_prompts = store_full_prompts
        self.fence_secret = fence_secret
        self._user_usage: SingleFlightCache[dict[str, Any]] = SingleFlightCache(
            USER_USAGE_CACHE_TTL_SEC, max_entries=USER_USAGE_CACHE_ENTRIES
        )
        self._user_activity: SingleFlightCache[dict[str, Any]] = SingleFlightCache(
            USER_ACTIVITY_CACHE_TTL_SEC, max_entries=USER_USAGE_CACHE_ENTRIES
        )
        self._user_active_hours: SingleFlightCache[dict[str, Any]] = SingleFlightCache(
            USER_ACTIVE_HOURS_CACHE_TTL_SEC, max_entries=USER_USAGE_CACHE_ENTRIES
        )
        # A window's scan, by its ``days``: a report's other bounds only
        # filter it. Few are kept, since each holds the whole scan.
        self._duplicate_scans: SingleFlightCache[ScannedWindow] = SingleFlightCache(
            DUPLICATE_SCAN_CACHE_TTL_SEC, max_entries=4
        )
        # One duplicate-account scan at a time in this process, whatever its
        # bounds, so scans never hold more than one general-pool connection.
        self._duplicate_scan_lock = asyncio.Lock()

    # -- lifecycle -----------------------------------------------------------

    async def initialize(self) -> None:
        """Validate the erasure-fence secret fingerprint (issue #1421).

        Refuses to start if the configured secret no longer matches the pinned
        fingerprint, which would silently orphan existing tombstones. The tables
        come from the schema migrations.
        """
        if not self.fence_secret:
            return
        async with self.pool.acquire() as conn:
            await validate_or_init_fingerprint(conn, secret=self.fence_secret)

    async def cleanup(self) -> None:
        """No-op — pool lifecycle is managed externally."""

    async def health_check(self) -> bool:
        """Run ``SELECT 1`` to verify connectivity."""
        try:
            async with self.pool.acquire() as conn:
                await conn.fetchval("SELECT 1")
            return True
        except Exception:
            return False

    async def query_provider_hourly_spend(self, hour_iso: str) -> dict[str, float]:
        """Return per-provider total cost (USD) for the given UTC hour bucket.

        ``hour_iso`` is an ISO-8601 timestamp truncated to the hour (e.g.
        ``2026-05-03T12:00:00+00:00``). Used by ``ProviderHourlySpendJob``.
        """
        # A range rather than truncating the column to the hour: truncation
        # happens in the session's time zone (a half-hour zone never matches a
        # UTC hour), and a range can use the timestamp index.
        sql = """
            SELECT provider, COALESCE(SUM(cost_usd), 0) AS total
            FROM api_logs
            WHERE timestamp >= $1 AND timestamp < $1 + interval '1 hour'
            GROUP BY provider
        """
        hour_dt = dt.datetime.fromisoformat(hour_iso)
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(sql, hour_dt)
        return {r["provider"]: float(r["total"]) for r in rows if r["provider"]}

    # -- request logging -----------------------------------------------------

    async def _prepare_log_row(
        self,
        *,
        request_id: str,
        model_id: str,
        provider: str,
        prompt: list[dict[str, Any]] | str,
        response: dict[str, Any] | str | None,
        usage: dict[str, Any] | None,
        latency_ms: int,
        status_code: int,
        error: str | None = None,
        params: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        ttft_ms: int | None = None,
        pricing: dict[str, str] | None = None,
        upstream_cost_usd: float | None = None,
        request_payload: dict[str, Any] | None = None,
        served_model_id: str | None = None,
        unfiltered_response: dict[str, Any] | None = None,
    ) -> tuple[str, tuple[Any, ...], list[str]] | None:
        """Sanitize and shape one request log payload into SQL args and fence keys."""
        if isolation.breach(isolation.API_LOG):
            return None
        normalized_usage = normalize_usage(usage)
        usage = normalized_usage if normalized_usage is not None else usage

        sanitized_error = strip_null_bytes(error)
        # The model a client named is its text too, kept even on a request
        # refused for naming no model the gateway serves.
        model_id = strip_null_bytes(model_id)
        served_model_id = strip_null_bytes(served_model_id)
        # Keep only the response identity even when full-content logging is
        # disabled. This joins a native agent message to its measured request;
        # a caller-supplied metadata value must never impersonate that identity.
        metadata = dict(metadata or {})
        metadata.pop("response_id", None)
        response_id = response.get("id") if isinstance(response, dict) else None
        if (
            isinstance(response_id, str)
            and 1 <= len(response_id) <= 256
            and all(char.isascii() and (char.isalnum() or char in "_.:-") for char in response_id)
        ):
            metadata["response_id"] = response_id
        sanitized_metadata = strip_null_bytes(metadata)
        sanitized_tools = strip_null_bytes((params or {}).get("tools"))
        if self.store_full_prompts:
            sanitized_prompt = strip_null_bytes(prompt)
            sanitized_response = strip_null_bytes(response)
            # Drop from the stored body whatever this same row already writes to
            # the dedicated ``prompt``/``tools`` columns — the duplication that
            # grew request_payload to roughly half of api_logs on disk. The
            # sanitized column values are passed in so the dedup is verified
            # rather than assumed: anything the columns did not capture (a
            # client's per-message cache_control, or tools on an early-error row
            # whose params carried none) is kept. Strip *after* strip_null_bytes
            # so a key obfuscated with null bytes ("mess\x00ages") is caught too,
            # and so both sides of the comparison are sanitized alike.
            sanitized_request_payload = strip_duplicated_payload_keys(
                strip_null_bytes(request_payload),
                stored_messages=sanitized_prompt,
                stored_tools=sanitized_tools,
            )
            # What the body still repeats of the prompt column, or holds of
            # each message besides it (fields the gateway ignored), is held to
            # a small bound: the conversation itself is in the prompt column.
            sanitized_request_payload, leftovers_cut = bound_payload_leftovers(
                sanitized_request_payload,
                prompt_stored=isinstance(sanitized_prompt, list) and bool(sanitized_prompt),
            )
            if leftovers_cut:
                sanitized_metadata = {**(sanitized_metadata or {}), "payload_truncated": True}
            prompt_str = (
                json.dumps(sanitized_prompt)
                if isinstance(sanitized_prompt, list)
                else str(sanitized_prompt)
            )
            response_str = (
                json.dumps(json_safe(sanitized_response))
                if isinstance(sanitized_response, dict)
                else str(sanitized_response)
                if sanitized_response is not None
                else None
            )
            request_payload_str = (
                json.dumps(json_safe(sanitized_request_payload))
                if sanitized_request_payload is not None
                else None
            )
        else:
            prompt_str = None
            response_str = None
            request_payload_str = None

        calculated_cost = calculate_cost(usage, pricing)
        # A client may send any integer, and a provider report one: a value the
        # INTEGER columns cannot hold would lose the row of a request that was
        # served and billed. A seed cut to fit would name another seed, so it
        # is left out; a limit or a count is held to the column's most.
        seed = (params or {}).get("seed")
        if clamp_int32(seed) != seed:
            seed = None
        # The Messages surface streams on any truthy value: the row holds what
        # was served, not a value its BOOLEAN column refuses.
        stream = (params or {}).get("stream")
        if stream is not None:
            stream = bool(stream)
        policy = get_accounting_policy()
        # On a USD ledger the float itself, as before; natively, both exactly.
        cost_usd, cost_amount = policy.usd_and_native(calculated_cost)
        # Conversation shape is derived metadata (like token counts), so it is
        # always recorded — independent of full-content storage — letting the
        # admin list query read cheap integer columns instead of the payload.
        num_turns, num_user_turns, num_tool_calls = conversation_shape(prompt)
        # Size / entropy / repetition fingerprint of the newest user message,
        # derived from the inbound prompt like conversation shape so it is
        # recorded independent of full-content storage and lets the automation
        # score read cheap columns instead of de-TOASTing the payload per row.
        last_user_msg_chars, last_user_msg_entropy, last_user_msg_hash = await user_message_stats(
            prompt
        )
        # Agent identity declared in the system prompt (e.g. "You are Claude
        # Code, ..."). Stored in metadata so the admin list query can label the
        # client by its declared name, falling back to User-Agent parsing when
        # absent. Derived from the original inbound prompt, like conversation
        # shape, so it is recorded independent of full-content storage. The
        # Anthropic /v1/messages surface carries the system prompt as a
        # top-level ``system`` field (outside ``messages``), preserved in
        # request_payload — pass it so that surface is covered too.
        system_field = request_payload.get("system") if isinstance(request_payload, dict) else None
        agent = agent_name_from_prompt(prompt, system=system_field)
        if agent is not None:
            sanitized_metadata = {**(sanitized_metadata or {}), "agent": agent}
        # What is wrong with a response that came back as a success (a loop, no
        # output, a missing tool call): derived here, so every surface has it,
        # and recorded independent of full-content storage. The Anthropic
        # surface keeps ``tool_choice`` in its body, the others in ``params``.
        tool_choice = (params or {}).get("tool_choice")
        if tool_choice is None and isinstance(request_payload, dict):
            tool_choice = request_payload.get("tool_choice")
        output_md = output_metadata(
            response if unfiltered_response is None else unfiltered_response,
            status_code=status_code,
            tool_choice=tool_choice,
        )
        if output_md:
            sanitized_metadata = {**(sanitized_metadata or {}), **output_md}

        # Promote the served model/endpoint into queryable columns. The surfaces
        # pass served_model, the model behind an alias, once a request has a
        # route; a row without it names model_id. served_endpoint is recovered
        # from the routing metadata using the same fallback chain as the admin
        # routing view (endpoint_id -> routewise primary -> base_url -> provider).
        served_model = served_model_id or model_id
        _served_md = _metadata_dict(sanitized_metadata)
        _routewise_md = _served_md.get("routewise")
        served_endpoint = (
            _string_or_none(_served_md.get("endpoint_id"))
            or (
                _string_or_none(_routewise_md.get("primary_provider"))
                if isinstance(_routewise_md, dict)
                else None
            )
            or _string_or_none(_served_md.get("base_url"))
            or _string_or_none(provider)
        )

        _row_user_id = (sanitized_metadata or {}).get("user_id")
        _row_credential_owner = (sanitized_metadata or {}).get("credential_owner_id")
        # Erasure fence (issue #1421): if any account this row would identify
        # has been hard-deleted, do not create an identifying row.
        fence_keys = api_logs_fence_keys(
            fence_secret=self.fence_secret,
            user_id=_row_user_id,
            credential_owner_id=_row_credential_owner,
        )
        args = (
            request_id,
            model_id,
            provider,
            float_or_none((params or {}).get("temperature")),
            float_or_none((params or {}).get("top_p")),
            clamp_int32((params or {}).get("max_tokens")),
            seed,
            stream,
            ttft_ms,
            latency_ms,
            clamp_int32((usage or {}).get("prompt_tokens")),
            clamp_int32((usage or {}).get("completion_tokens")),
            clamp_int32((usage or {}).get("reasoning_tokens")),
            clamp_int32((usage or {}).get("total_tokens")),
            clamp_int32((usage or {}).get("cache_read_tokens")),
            clamp_int32((usage or {}).get("cache_write_tokens")),
            cost_usd,
            prompt_str,
            response_str,
            request_payload_str,
            status_code,
            sanitized_error,
            (sanitized_metadata or {}).get("user_id"),
            (sanitized_metadata or {}).get("session_id"),
            json.dumps(json_safe(sanitized_metadata)) if sanitized_metadata else None,
            json.dumps(json_safe(sanitized_tools)) if sanitized_tools else None,
            upstream_cost_usd,
            num_turns,
            num_user_turns,
            num_tool_calls,
            last_user_msg_chars,
            last_user_msg_entropy,
            last_user_msg_hash,
            served_model,
            served_endpoint,
            (sanitized_metadata or {}).get("agent_job_id"),
            (sanitized_metadata or {}).get("batch_job_id"),
            (sanitized_metadata or {}).get("api_key_id"),
            (sanitized_metadata or {}).get("project_id"),
            # Native accounting amount + currency (USD compatibility above)
            cost_amount,
            policy.currency,
        )
        return request_id, args, fence_keys

    async def _write_single_prepared(
        self, request_id: str, args: tuple[Any, ...], fence_keys: list[str]
    ) -> None:
        async with self.pool.acquire() as conn:
            fenced = await insert_api_logs_row(
                conn,
                columns=_LOG_COLUMNS,
                values=_LOG_VALUES,
                fence_keys=fence_keys,
                args=args,
            )
        if fenced:
            logger.info("log_request suppressed: erasure fence hit for request %s", request_id)

    async def log_request(
        self,
        *,
        request_id: str,
        model_id: str,
        provider: str,
        prompt: list[dict[str, Any]] | str,
        response: dict[str, Any] | str | None,
        usage: dict[str, Any] | None,
        latency_ms: int,
        status_code: int,
        error: str | None = None,
        params: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        ttft_ms: int | None = None,
        pricing: dict[str, str] | None = None,
        upstream_cost_usd: float | None = None,
        request_payload: dict[str, Any] | None = None,
        served_model_id: str | None = None,
        unfiltered_response: dict[str, Any] | None = None,
    ) -> None:
        """Insert a single request log row.

        upstream_cost_usd: OpenRouter-reported per-request upstream cost (USD),
        or None for non-OpenRouter routes.

        served_model_id: the model that actually served the request, when it
        diverges from the client-requested ``model_id`` (aliasing / rerouting).
        Defaults to ``model_id``. The served endpoint is recovered from the
        routing ``metadata`` and stored alongside it.

        unfiltered_response: the response before reasoning the client asked not
        to get was removed, when ``response`` is without it. Only its flags are
        kept (``response_flags``): a reply cut off while reasoning isn't empty.

        Nothing is written under an experiment's shadow, which keeps its row
        (:mod:`serving.experiments.isolation`).
        """
        prepared = await self._prepare_log_row(
            request_id=request_id,
            model_id=model_id,
            provider=provider,
            prompt=prompt,
            response=response,
            usage=usage,
            latency_ms=latency_ms,
            status_code=status_code,
            error=error,
            params=params,
            metadata=metadata,
            ttft_ms=ttft_ms,
            pricing=pricing,
            upstream_cost_usd=upstream_cost_usd,
            request_payload=request_payload,
            served_model_id=served_model_id,
            unfiltered_response=unfiltered_response,
        )
        if prepared is None:
            return
        await self._write_single_prepared(*prepared)

    async def log_requests(self, rows: Sequence[Mapping[str, Any]]) -> None:
        """Insert a batch of request log rows, many to a pool checkout and transaction.

        Applies the exact same per-row sanitization, pricing, derived metadata
        and erasure-fence semantics as :meth:`log_request`, amortizing pool
        acquisition, advisory shared locks and WAL commit across the rows of a
        write. A batch with more text than ``_LOG_WRITE_MAX_CHARS`` takes
        several writes: when one fails, the rows of those before it are stored.
        """
        if not rows or isolation.breach(isolation.API_LOG):
            return
        prepared: list[tuple[str, tuple[Any, ...], list[str]]] = []
        chars = 0
        for row in rows:
            shaped = await self._prepare_log_row(**row)
            if shaped is None:
                continue
            prepared.append(shaped)
            chars += sum(len(value) for value in shaped[1] if isinstance(value, str))
            chars += shaped[1][_NEWEST_MESSAGE_CHARS] or 0
            if chars >= _LOG_WRITE_MAX_CHARS:
                await self._write_prepared(prepared)
                prepared, chars = [], 0
        await self._write_prepared(prepared)

    async def _write_prepared(self, prepared: list[tuple[str, tuple[Any, ...], list[str]]]) -> None:
        """Insert the rows of :meth:`_prepare_log_row` in one pool checkout and transaction."""
        if not prepared:
            return
        if len(prepared) == 1:
            await self._write_single_prepared(*prepared[0])
            return
        column_args = [list(col) for col in zip(*(item[1] for item in prepared), strict=True)]
        row_fence_keys = [item[2] for item in prepared]
        async with self.pool.acquire() as conn:
            fenced_count = await insert_api_logs_rows(
                conn,
                columns=_LOG_COLUMNS,
                unnest_types=_LOG_UNNEST_TYPES,
                jsonb_columns=_LOG_JSONB_COLUMNS,
                column_args=column_args,
                row_fence_keys=row_fence_keys,
            )
        if fenced_count:
            logger.info("log_requests suppressed %d row(s): erasure fence hit", fenced_count)

    # -- usage / cost queries ------------------------------------------------

    async def get_agent_job_cost(self, agent_job_id: str) -> float:
        """Return total cost_usd charged to one agent job.

        This is the authority for a job's budget: it sums the same ledger that
        bills everything else, so a job's spend never depends on what the
        agent inside the sandbox reports about itself.
        """
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT COALESCE(SUM(cost_usd), 0) AS spent FROM api_logs WHERE agent_job_id = $1",
                agent_job_id,
            )
        return float(row["spent"]) if row and row["spent"] is not None else 0.0

    async def get_agent_job_usage(self, agent_job_id: str) -> dict[str, float]:
        """Return token and call totals charged to one agent job.

        Same ledger, same reason as :meth:`get_agent_job_cost`: what a job
        consumed is read from what the gateway billed, never from the usage an
        agent reports about itself. A run that lies about its own token counts
        cannot change these numbers.
        """
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT COALESCE(SUM(prompt_tokens), 0) AS tokens_in,
                       COALESCE(SUM(completion_tokens), 0) AS tokens_out,
                       COUNT(*) AS calls
                FROM api_logs WHERE agent_job_id = $1
                """,
                agent_job_id,
            )
        if row is None:
            return {"tokens_in": 0.0, "tokens_out": 0.0, "calls": 0.0}
        return {
            "tokens_in": float(row["tokens_in"] or 0),
            "tokens_out": float(row["tokens_out"] or 0),
            "calls": float(row["calls"] or 0),
        }

    async def get_agent_grant_usage(
        self,
        *,
        agent_job_id: str,
        grant_id: str,
        since: dt.datetime,
        until: dt.datetime,
    ) -> dict[str, Any]:
        """Sum one grant's rows whose request started in ``[since, until)``.

        Read from what the gateway billed, like :meth:`get_agent_job_usage`;
        a run cannot change these numbers by reporting different ones about
        itself. A metric is summed over the rows that carry it and the rows
        that do not are counted, never coalesced into a zero that would read
        as "this call was free".
        """
        sums = ",\n".join(
            f"SUM({column}) AS {name}, COUNT({column}) AS {name}_known"
            for name, column in _GRANT_METRIC_COLUMNS.items()
        )
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                f"""
                SELECT COUNT(DISTINCT request_id) AS calls,
                       COUNT(*) AS rows,
                       COUNT(*) FILTER (WHERE metadata->>'usage_estimated' = 'true')
                           AS estimated_calls,
                       {sums}
                FROM api_logs
                WHERE {_GRANT_WINDOW_WHERE}
                """,
                agent_job_id,
                grant_id,
                since,
                until,
            )
        rows = int(row["rows"] or 0) if row is not None else 0
        metrics: dict[str, dict[str, Any]] = {}
        for name in _GRANT_METRIC_COLUMNS:
            known = int(row[f"{name}_known"] or 0) if row is not None else 0
            metrics[name] = {
                "value": row[name] if row is not None and known else None,
                "known_rows": known,
                "unknown_rows": rows - known,
            }
        return {
            "calls": int(row["calls"] or 0) if row is not None else 0,
            "rows": rows,
            "estimated_calls": int(row["estimated_calls"] or 0) if row is not None else 0,
            "metrics": metrics,
        }

    async def list_agent_grant_requests(
        self,
        *,
        agent_job_id: str,
        grant_id: str,
        since: dt.datetime,
        until: dt.datetime,
        limit: int,
        after: tuple[dt.datetime, str] | None = None,
        response_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Page through one grant's window, ordered by start time then id.

        A request for an auto model reports the auto model it asked for as both
        its model and its served model: the owner is not told which model served
        it (serving/auto_mode.py). Its cost is still the served model's.
        """
        after_started_at = after[0] if after is not None else None
        after_request_id = after[1] if after is not None else None
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT request_id, metadata->>'response_id' AS response_id,
                       (metadata->>'request_started_at')::timestamptz AS request_started_at,
                       timestamp AS logged_at,
                       COALESCE(metadata->'auto'->>'requested', model_id) AS model_id,
                       COALESCE(metadata->'auto'->>'requested', served_model_id)
                           AS served_model_id,
                       prompt_tokens,
                       completion_tokens,
                       cache_read_tokens,
                       cache_write_tokens,
                       reasoning_tokens,
                       cost_usd, cost_amount, accounting_currency,
                       ttft_ms,
                       latency_ms,
                       status_code,
                       COALESCE(metadata->>'usage_estimated' = 'true', FALSE) AS usage_estimated
                FROM api_logs
                WHERE {_GRANT_WINDOW_WHERE}
                  AND ($8::text IS NULL OR metadata->>'response_id' = $8)
                  AND (
                      $5::timestamptz IS NULL
                      OR ((metadata->>'request_started_at')::timestamptz, request_id)
                         > ($5::timestamptz, $6::text)
                  )
                ORDER BY (metadata->>'request_started_at')::timestamptz, request_id
                LIMIT $7
                """,
                agent_job_id,
                grant_id,
                since,
                until,
                after_started_at,
                after_request_id,
                limit,
                response_id,
            )
        return [dict(r) for r in rows]

    async def get_user_usage_detail(
        self, user_id: str, windows: Iterable[str] | None = None
    ) -> dict[str, Any]:
        """Return detailed usage stats for the user dashboard.

        Read through the daily rollup (:func:`user_usage_rollup.fetch_usage_windows`):
        the completed days it has stored plus the rest counted live, only for
        the *windows* asked for (every one of ``today``, ``week``, ``month`` and
        ``alltime`` when None), with the same figures summing the user's
        ``api_logs`` rows directly gives. The answer is kept for
        :data:`USER_USAGE_CACHE_TTL_SEC` per user and window set, and concurrent
        calls for the same share one read.
        """
        asked = set(user_usage_rollup.USAGE_WINDOWS if windows is None else windows)
        wanted = tuple(w for w in user_usage_rollup.USAGE_WINDOWS if w in asked)
        if asked - set(wanted) or not wanted:
            raise ValueError(f"unknown or no usage windows: {sorted(asked)}")
        detail = await self._user_usage.get(
            (user_id, wanted), lambda: self._read_user_usage(user_id, wanted)
        )
        # Callers get their own copy: the cached one answers the next caller.
        return {window: dict(stats) for window, stats in detail.items()}

    async def _read_user_usage(self, user_id: str, windows: tuple[str, ...]) -> dict[str, Any]:
        # A history read: a bounded share of the general pool and a bounded wait
        # for it (serving.storage.pools), so it neither hangs behind slow work
        # nor, many at once, takes the pool from the log writers.
        async with history_read_connection(self.pool) as conn:
            return await user_usage_rollup.fetch_usage_windows(conn, user_id, windows)

    async def get_user_activity(self, user_id: str, days: int) -> dict[str, Any]:
        """Return the user's days and breakdown for the dashboard (:mod:`.user_activity`).

        The answer is kept for :data:`USER_ACTIVITY_CACHE_TTL_SEC` per user and
        period, and concurrent calls for the same share one read.
        """
        activity = await self._user_activity.get(
            (user_id, days), lambda: self._read_user_activity(user_id, days)
        )
        # Callers get their own copy: the cached one answers the next caller.
        return copy.deepcopy(activity)

    async def _read_user_activity(self, user_id: str, days: int) -> dict[str, Any]:
        # A history read, as the usage above.
        async with history_read_connection(self.pool) as conn:
            return await user_activity.fetch_activity(conn, user_id, days)

    async def get_user_active_hours(
        self, user_id: str, days: int, timezone: str = "UTC"
    ) -> dict[str, Any]:
        """Return the user's requests by weekday and hour (:mod:`.user_active_hours`).

        The answer is kept for :data:`USER_ACTIVE_HOURS_CACHE_TTL_SEC` per user,
        period and time zone, and concurrent calls for the same share one read.
        """
        # The zone counted in: UTC whatever a non-zone's spelling, and a link as
        # its zone, so each zone has one cache entry, not one per name.
        timezone = user_active_hours.resolve_timezone(timezone)
        hours = await self._user_active_hours.get(
            (user_id, days, timezone),
            lambda: self._read_user_active_hours(user_id, days, timezone),
        )
        # Callers get their own copy: the cached one answers the next caller.
        return copy.deepcopy(hours)

    async def _read_user_active_hours(
        self, user_id: str, days: int, timezone: str
    ) -> dict[str, Any]:
        # A history read, as the usage above.
        async with history_read_connection(self.pool) as conn:
            return await user_active_hours.fetch_active_hours(conn, user_id, days, timezone)

    async def get_user_detail_usage(
        self, user_id: str, *, include_activity_stats: bool = False
    ) -> dict[str, Any]:
        """Return usage detail for admin user-detail view.

        Spend and requests today and this month are read through the daily
        rollup (:func:`user_usage_rollup.fetch_usage_windows`), as the user's
        own dashboard reads them: the same figures as summing the account's
        ``api_logs`` rows, without reading a busy account's month of rows.
        ``models_used`` names the models of the account's newest
        :data:`USER_DETAIL_MODELS_WINDOW` requests of the last 30 days, and
        ``models_used_capped`` says it made more than that in them, older ones
        unread.

        The all-time turn averages (``avg_turns``, ``avg_user_turns``) and
        ``ask_question_fraction`` (measured over just the early-conversation
        requests, see ``user_usage_rollup.ASK_QUESTION_TURN_CAP``) are read
        through the daily rollup in :mod:`serving.storage.user_usage_rollup`.
        They are computed only when ``include_activity_stats`` is set; otherwise
        those keys are ``None`` and the admin UI loads them on demand behind a
        button. The remaining fields are bounded reads (or an indexed ``MAX``)
        and are always computed.
        """
        avg_turns: float | None = None
        avg_user_turns: float | None = None
        ask_question_fraction: float | None = None
        async with self.pool.acquire() as conn:
            usage = await _read_account_usage(conn, user_id)
            if include_activity_stats:
                # All-time, read through the daily rollup (see user_usage_rollup).
                metrics = (await user_usage_rollup.fetch_metrics(conn, [user_id])).get(user_id)
                if metrics:
                    averages = user_usage_rollup.turn_averages(metrics)
                    avg_turns = averages["avg_turns"]
                    avg_user_turns = averages["avg_user_turns"]
                    ask_question_fraction = user_usage_rollup.ask_question_share(metrics)[
                        "ask_question_fraction"
                    ]

        today, month = usage["today"], usage["month"]
        return {
            "usage_today_usd": today["cost_usd"],
            "usage_today_amount": today["cost_amount"],
            "usage_today_requests": today["requests"],
            "usage_month_usd": month["cost_usd"],
            "usage_month_amount": month["cost_amount"],
            "usage_month_requests": month["requests"],
            "models_used": usage["models_used"],
            "models_used_capped": usage["models_used_capped"],
            "last_request_at": usage["last_request_at"],
            "avg_turns": avg_turns,
            "avg_user_turns": avg_user_turns,
            "ask_question_fraction": ask_question_fraction,
        }

    async def get_bulk_user_turn_averages(
        self, user_ids: list[str]
    ) -> dict[str, dict[str, float | None]]:
        """Return per-user all-time average turn counts for many users.

        Maps ``user_id`` → ``{"avg_turns": float|None, "avg_user_turns": float|None}``
        for users with chat-style requests; users with no chat logs are omitted
        (the caller fills a default). AVG ignores the NULL turn counts of
        non-chat requests. Read through the daily rollup in
        :mod:`serving.storage.user_usage_rollup`.
        """
        if not user_ids:
            return {}
        async with self.pool.acquire() as conn:
            metrics = await user_usage_rollup.fetch_metrics(
                conn, user_ids, user_usage_rollup.TURN_METRICS
            )
        return {uid: user_usage_rollup.turn_averages(m) for uid, m in metrics.items()}

    async def get_bulk_user_ask_question_fractions(
        self, user_ids: list[str]
    ) -> dict[str, dict[str, float | int | None]]:
        """Return per-user share of early-conversation requests offering an ask tool.

        Maps ``user_id`` → ``{"ask_question_fraction", "n_requests",
        "n_ask_requests"}`` over the user's early-conversation ``api_logs`` rows
        (``num_turns <= user_usage_rollup.ASK_QUESTION_TURN_CAP``). A request
        counts toward ``n_ask_requests`` when its ``tools`` list offers a tool
        from :data:`user_usage_rollup.ASK_QUESTION_TOOL_NAMES` (matched
        case-insensitively across the OpenAI and Anthropic tool shapes);
        ``ask_question_fraction`` is ``n_ask_requests / n_requests``. Capping to
        opening turns keeps a long agentic conversation (which re-sends the same
        manifest every turn) from dominating the count. Users with no
        early-conversation requests are omitted (the caller fills a default).
        Read through the daily rollup in :mod:`serving.storage.user_usage_rollup`.
        """
        if not user_ids:
            return {}
        async with self.pool.acquire() as conn:
            metrics = await user_usage_rollup.fetch_metrics(
                conn, user_ids, user_usage_rollup.ASK_QUESTION_METRICS
            )
        return {
            uid: user_usage_rollup.ask_question_share(m)
            for uid, m in metrics.items()
            if m["early_requests"]
        }

    async def get_user_automation_score(
        self, user_id: str, *, days: int = 30
    ) -> dict[str, Any] | None:
        """Return the automation score for one user, or ``None`` with no traffic.

        See :mod:`serving.analytics.automation_score`: HIGH (→1) means the user's
        ``api_logs`` over the trailing ``days`` look script/batch/cron-driven, LOW
        (→0) interactive-human (incl. human-driven coding agents).
        """
        async with self.pool.acquire() as conn:
            records = await score_users_from_logs(conn, days=days, user_ids=[user_id])
        return records[0] if records else None

    async def get_bulk_user_automation_scores(
        self, user_ids: list[str], *, days: int = 30
    ) -> dict[str, dict[str, Any]]:
        """Return ``{user_id: automation-score record}`` for many users.

        One round-trip scores every requested user over the trailing ``days``
        window. Users with no traffic in the window are omitted (the caller
        renders a placeholder). See :mod:`serving.analytics.automation_score`.
        """
        if not user_ids:
            return {}
        async with self.pool.acquire() as conn:
            records = await score_users_from_logs(conn, days=days, user_ids=user_ids)
        return {r["user_id"]: r for r in records}

    async def scan_duplicate_accounts(
        self, *, days: int, min_score: int, limit: int
    ) -> dict[str, Any]:
        """Return the groups of accounts that may belong to one person.

        See :mod:`serving.analytics.duplicate_accounts`. Besides ``api_logs`` it
        reads the account tables of the same database (``users``,
        ``admin_audit_log``, ``login_events`` and ``browser_session_accounts``),
        on one general-pool connection and within one time budget for the
        whole scan. A process runs one scan at a time. A window scanned in the
        last half minute is reported again from that scan, at any *min_score*
        and *limit*.

        Raises:
            TimeoutError: The budget ran out, waiting for another scan to
                finish or between statements.
            asyncpg.QueryCanceledError: The database cancelled a statement
                that ran past the budget.
        """
        window = await self._duplicate_scans.get(days, lambda: self._scan_window(days))
        return window.report(min_score=min_score, limit=limit)

    async def _scan_window(self, days: int) -> ScannedWindow:
        # The wait for another scan spends this one's budget, so a request
        # queued behind it gives up within the budget rather than start late.
        deadline = time.monotonic() + SCAN_BUDGET_SEC
        async with asyncio.timeout(SCAN_BUDGET_SEC):
            await self._duplicate_scan_lock.acquire()
        try:
            async with self.pool.acquire() as conn:
                return await gather_duplicate_scan(
                    conn, days=days, budget_sec=deadline - time.monotonic()
                )
        finally:
            self._duplicate_scan_lock.release()

    async def get_key_detail_usage(self, user_id: str) -> dict[str, Any]:
        """Return usage detail for admin key-detail view.

        The account's usage as the user detail reads it
        (:meth:`get_user_detail_usage`): today and this month through the daily
        rollup, and the models of its newest requests of the last 30 days.
        """
        async with self.pool.acquire() as conn:
            usage = await _read_account_usage(conn, user_id)
        return {
            "today": _window_usage(usage["today"]),
            "this_month": _window_usage(usage["month"]),
            "models_used": usage["models_used"],
            "models_used_capped": usage["models_used_capped"],
            "last_request_at": usage["last_request_at"],
        }

    # -- analytics -----------------------------------------------------------

    async def get_model_activity(self, window_minutes: int = 10) -> dict[str, Any]:
        """Aggregate recent real-user traffic per (model_id, provider).

        Synthetic probe rows (``metadata.synthetic_probe``, persisted when
        ``log_synthetic_probes`` is on) are excluded so probe traffic can't be
        mistaken for real activity — which feeds ``/health/model-activity`` and
        would otherwise let a probe suppress subsequent probes.
        """
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT model_id, provider,
                       COUNT(*)                                           AS request_count,
                       COUNT(*) FILTER (WHERE status_code < 400)          AS success_count,
                       MAX(timestamp)                                     AS last_request_at,
                       AVG(latency_ms) FILTER (WHERE status_code < 400)   AS avg_latency_ms,
                       COUNT(*) FILTER (WHERE stream = TRUE)              AS stream_count,
                       COUNT(*) FILTER (WHERE stream IS NOT TRUE)         AS non_stream_count,
                       COUNT(*) FILTER (WHERE stream = TRUE AND status_code < 400)
                           AS stream_success_count,
                       COUNT(*) FILTER (WHERE stream IS NOT TRUE AND status_code < 400)
                           AS non_stream_success_count,
                       MAX(timestamp) FILTER (WHERE stream = TRUE AND status_code < 400)
                           AS stream_last_success_at,
                       MAX(timestamp) FILTER (WHERE stream IS NOT TRUE AND status_code < 400)
                           AS non_stream_last_success_at,
                       AVG(ttft_ms) FILTER (WHERE stream = TRUE AND status_code < 400 AND ttft_ms IS NOT NULL)
                           AS stream_avg_ttft_ms,
                       AVG(completion_tokens) FILTER (WHERE status_code < 400 AND completion_tokens IS NOT NULL)
                           AS avg_completion_tokens,
                       AVG(completion_tokens) FILTER (WHERE stream = TRUE AND status_code < 400 AND completion_tokens IS NOT NULL)
                           AS stream_avg_completion_tokens,
                       AVG(completion_tokens) FILTER (WHERE stream IS NOT TRUE AND status_code < 400 AND completion_tokens IS NOT NULL)
                           AS non_stream_avg_completion_tokens
                FROM api_logs
                WHERE timestamp >= NOW() - ($1 || ' minutes')::interval
                  AND user_id IS NOT NULL
                  AND (metadata->>'synthetic_probe') IS DISTINCT FROM 'true'
                  AND provider NOT IN ('', 'router')
                GROUP BY model_id, provider
                """,
                str(window_minutes),
            )

        def _iso(ts: object) -> str | None:
            if ts is None:
                return None
            return ts.isoformat().replace("+00:00", "Z")  # type: ignore[union-attr]

        def _round_or_none(val: object) -> float | None:
            if val is None:
                return None
            return round(float(val), 1)

        result: dict[str, Any] = {}
        for row in rows:
            provider = row["provider"]
            if provider in ("", "router"):
                continue
            key = f"{row['model_id']}::{row['provider']}"
            result[key] = {
                "request_count": row["request_count"],
                "success_count": row["success_count"],
                "last_request_at": _iso(row["last_request_at"]),
                "avg_latency_ms": _round_or_none(row["avg_latency_ms"]),
                "stream_count": row["stream_count"],
                "non_stream_count": row["non_stream_count"],
                "stream_success_count": row["stream_success_count"],
                "non_stream_success_count": row["non_stream_success_count"],
                "stream_last_success_at": _iso(row["stream_last_success_at"]),
                "non_stream_last_success_at": _iso(row["non_stream_last_success_at"]),
                "stream_avg_ttft_ms": _round_or_none(row["stream_avg_ttft_ms"]),
                "avg_completion_tokens": _round_or_none(row["avg_completion_tokens"]),
                "stream_avg_completion_tokens": _round_or_none(row["stream_avg_completion_tokens"]),
                "non_stream_avg_completion_tokens": _round_or_none(
                    row["non_stream_avg_completion_tokens"]
                ),
            }
        return result

    async def get_routewise_bootstrap_rows(
        self,
        *,
        model_ids: list[str],
        since: dt.datetime,
        limit: int | None = None,
        include_metadata: bool = True,
    ) -> list[Row]:
        """Fetch recent api_logs rows for RouteWise startup bootstrap.

        Synthetic probe rows (``metadata.synthetic_probe``) are excluded so that
        probe traffic logged via ``log_synthetic_probes`` does not skew the
        replayed latency profiles or cost envelope, matching the live path which
        never records routing observations for probes.

        ``include_metadata=False`` selects only the columns the envelope replay
        reads. The ``metadata`` JSONB is the widest column on the table and is
        decoded per row, so the envelope pass -- which wants token counts and
        nothing else -- should not pay for it.
        """
        if not model_ids or (limit is not None and limit <= 0):
            return []
        columns = (
            """timestamp, model_id, provider, ttft_ms, latency_ms,
                   status_code, error, prompt_tokens, completion_tokens,
                   metadata"""
            if include_metadata
            else "timestamp, model_id, prompt_tokens, completion_tokens"
        )
        async with self.pool.acquire() as conn:
            if limit is None:
                rows = await conn.fetch(
                    f"""
                    SELECT {columns}
                    FROM api_logs
                    WHERE timestamp >= $1
                      AND model_id = ANY($2::text[])
                      AND (metadata->>'synthetic_probe') IS DISTINCT FROM 'true'
                    ORDER BY timestamp ASC
                    """,
                    since,
                    model_ids,
                )
            else:
                rows = await conn.fetch(
                    f"""
                    SELECT *
                    FROM (
                        SELECT {columns}
                        FROM api_logs
                        WHERE timestamp >= $1
                          AND model_id = ANY($2::text[])
                          AND (metadata->>'synthetic_probe') IS DISTINCT FROM 'true'
                        ORDER BY timestamp DESC
                        LIMIT $3
                    ) recent
                    ORDER BY timestamp ASC
                    """,
                    since,
                    model_ids,
                    int(limit),
                )

        normalized: list[Row] = []
        for raw_row in rows:
            row = dict(raw_row)
            if include_metadata:
                metadata = _metadata_dict(row.get("metadata"))
                routewise = metadata.get("routewise")
                endpoint_id = (
                    _string_or_none(metadata.get("endpoint_id"))
                    or (
                        _string_or_none(routewise.get("primary_provider"))
                        if isinstance(routewise, dict)
                        else None
                    )
                    or _string_or_none(metadata.get("base_url"))
                    or _string_or_none(row.get("provider"))
                )
                failed_attempts = metadata.get("failed_attempts")
                # The attempt's own time to first content, as RouteWise measured
                # it (``routing.routewise.router``); the ttft_ms column runs from
                # request entry, through a hedge's delay.
                attempt_ttft_ms = (
                    routewise.get("attempt_ttft_ms") if isinstance(routewise, dict) else None
                )
            else:
                endpoint_id = None
                failed_attempts = None
                attempt_ttft_ms = None
            normalized.append(
                {
                    "timestamp": row.get("timestamp"),
                    "model_id": row.get("model_id"),
                    "provider": row.get("provider"),
                    "endpoint_id": endpoint_id,
                    "ttft_ms": row.get("ttft_ms"),
                    "attempt_ttft_ms": attempt_ttft_ms,
                    "latency_ms": row.get("latency_ms"),
                    "status_code": row.get("status_code"),
                    "error": row.get("error"),
                    "prompt_tokens": row.get("prompt_tokens"),
                    "completion_tokens": row.get("completion_tokens"),
                    "failed_attempts": tuple(
                        item for item in failed_attempts if isinstance(item, dict)
                    )
                    if isinstance(failed_attempts, list)
                    else (),
                }
            )
        return normalized

    # -- admin: bulk delete --------------------------------------------------

    async def delete_recent_error_requests(
        self,
        *,
        hours: int = 1,
        on_deleted: Callable[[Any, list[dt.datetime]], Awaitable[None]] | None = None,
        batch: bool | None = None,
    ) -> int:
        """Hard-delete error requests from ``api_logs`` in the last *hours*.

        The error predicate mirrors the admin Recent Requests ``outcome=errors``
        filter (``admin_list_recent_requests``) so this clears exactly the rows
        that filter surfaces — client disconnects (status 499) included, since
        that outcome class carries them, and "model queued" answers left out,
        as it leaves them (``_common.MODEL_QUEUED_ERROR_PREFIX``). *batch*
        narrows it as the list's ``source`` filter does (see
        :meth:`LogStore.delete_recent_error_requests`).
        Returns the deleted row count.

        The days of ``user_usage_daily`` and ``daily_activity`` the deleted rows
        were counted in are dropped in the same transaction (``invalidate_days``):
        if that fails, the delete rolls back with it and the admin can retry,
        rather than the stored days keeping the deleted rows for good.
        *on_deleted* gets the same guarantee for the hours the rows were in
        (see :meth:`LogStore.delete_recent_error_requests`).
        """
        hours = max(1, hours)
        # Constant, chosen from a bool: nothing the caller sends reaches the SQL.
        source_sql = {
            None: "",
            False: "AND batch_job_id IS NULL",
            True: "AND batch_job_id IS NOT NULL",
        }[None if batch is None else bool(batch)]
        async with self.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                f"""
                WITH deleted AS (
                    DELETE FROM api_logs
                    WHERE timestamp >= NOW() - make_interval(hours => $1::int)
                      AND (error IS NOT NULL OR status_code IS NULL
                           OR status_code < 200 OR status_code >= 400)
                      AND (error IS NULL OR error NOT LIKE 'UpstreamModelQueued:%')
                      {source_sql}
                    RETURNING timestamp
                )
                SELECT COUNT(*) AS n,
                       COALESCE(
                           array_agg(DISTINCT (timestamp AT TIME ZONE 'UTC')::date),
                           '{{}}'
                       ) AS days,
                       COALESCE(
                           array_agg(DISTINCT to_timestamp(
                               floor(extract(epoch FROM timestamp) / 3600) * 3600
                           )),
                           '{{}}'
                       ) AS hours
                FROM deleted
                """,
                hours,
            )
            deleted, days = int(row["n"]), list(row["days"])
            if deleted:
                # User usage first, as in the hard delete: one lock order.
                await user_usage_rollup.invalidate_days(conn, days)
                await daily_activity_rollup.invalidate_days(conn, days)
                if on_deleted is not None:
                    await on_deleted(conn, list(row["hours"]))
        return deleted

    # -- admin: hard-delete user-owned rows ---------------------------------

    async def hard_delete_user_data(self, user_id: str) -> dict[str, int]:
        """Wipe ``api_logs``, ``user_usage_daily`` and ``email_broadcast_recipients`` for *user_id*.

        The erasure fence commits first; then ``api_logs`` goes a slice at a
        time (:meth:`_erase_account_logs`), and everything else in one
        transaction.  What a failed run deleted stays deleted, and the next run
        goes on from there.  Returns the row counts.  Retained public-stats
        language and client rows for the account are removed too.
        ``user_usage_daily`` is the daily rollup of
        the user's ``api_logs`` rows, so it names the user too; it is purged
        under the rollup's lock so that no fill can write back what it read
        before the purge (see :func:`user_usage_rollup.purge_user`).  The
        growth series' ``daily_activity`` lists the user on the days they were
        active, so those days are dropped too, to be counted again without them
        (:func:`daily_activity_rollup.invalidate_days`); a day whose rows were
        deleted before, all or in part, keeps its totals and loses the name
        (:func:`daily_activity_rollup.purge_user`).  The admin views' stored
        results, computed over every row, are dropped
        (:func:`admin_view_results.clear`).  Experiment results naming the
        account as caller or credential owner are deleted too
        (:func:`experiment_store.purge_user`).

        ``api_logs`` names an account two ways, and a purge that missed either
        would leave the deleted id readable in the admin request view.
        ``user_id`` is the caller the gateway authenticated;
        ``metadata->>'credential_owner_id'`` is the account behind a key
        presented on a rejection path that identified the caller without
        authenticating them (``observability/rejection_log``), and those rows
        carry a null ``user_id`` on purpose. ``idx_api_logs_credential_owner``
        keeps the second predicate an index lookup rather than turning this
        into a scan of the largest table in the deployment.

        Erasure fence (issue #1421): before the purge, establish a durable
        tombstone in ``erasure_fence`` so any fire-and-forget log write that
        started before this method — or starts while it runs — cannot commit
        an identifying row after the purge. The fence is committed *before*
        the first DELETE, so from then on the invariant holds: no
        already-running, queued, delayed, or subsequently scheduled log write
        may create an ``api_logs`` row identifying the deleted account.

        The fence digest is a non-reversible HMAC of the user_id, so the
        fence row does not itself store the identity being erased.

        The OperationalStore claims the deleted user before this method is
        called. This LogStore deliberately never queries ``users`` because
        the stores may use different databases. The durable claim prevents
        resume while this method runs.
        """
        from serving.analytics.public_stats import purge_retained_account

        _fence_key = fence_account_digest(user_id, self.fence_secret)
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                # Acquire the EXCLUSIVE advisory lock. This blocks until all
                # in-flight shared-lock holders (concurrent log writers and any
                # resume) commit, then prevents new shared lockers from
                # crossing the fence.
                first_run = await establish_erasure_fence(conn, fence_key=_fence_key)
                # The first tombstone is the point at which the derivation secret
                # becomes durable. If an existing pinned fingerprint disagrees,
                # abort the transaction and preserve the fail-closed invariant.
                await validate_or_init_fingerprint(conn, secret=self.fence_secret)
            # Committed: no row naming the account is written from here on.
            logs_count = await self._erase_account_logs(conn, user_id)
            async with conn.transaction():
                usage_count = await user_usage_rollup.purge_user(conn, user_id)
                # The growth series' stored days list the user. The days of the rows
                # just deleted are gone already, to be counted again without them;
                # this takes the user off the days whose rows were pruned before, all
                # or in part. After user usage, the order Clear errors takes the two
                # rollups' locks in too: the reverse deadlocks with it.
                await daily_activity_rollup.purge_user(conn, user_id)
                # The admin views' stored results were computed over the account's
                # rows too (the scatter keeps single requests): drop them, to be
                # computed again on next view. Once, after the last of the rows: each
                # drop supersedes a computation that is running, which gives up after
                # three. A run that finds no rows may go on from one that deleted them.
                if logs_count or not first_run:
                    await admin_view_results.clear(conn)
                # Alert history names the account only through its fence digest;
                # the rows about it go in this transaction, after the fence, so a
                # history write still buffered anywhere finds the tombstone.
                history_count = await alert_history_store.purge_subject(conn, _fence_key)
                # Experiment results name the account as the caller or the
                # credential's owner, as api_logs rows do; their writes check the
                # tombstone under its lock (experiment_store), so one still in
                # flight committed before the fence and goes here, or writes nothing.
                experiment_count = await experiment_store.purge_user(conn, user_id)
                # Language and client checkpoints name the account only by digest.
                retained_count = await purge_retained_account(conn, user_id)
                recipients_status = await conn.execute(
                    "DELETE FROM email_broadcast_recipients WHERE user_id = $1", user_id
                )

        counts = {
            "api_logs": logs_count,
            "user_usage_daily": usage_count,
            "alert_history_events": history_count,
            "experiment_results": experiment_count,
            "email_broadcast_recipients": command_tag_count(recipients_status),
        }
        if retained_count:
            counts["api_log_retained"] = retained_count
        return counts

    async def _erase_account_logs(self, conn: asyncpg.Connection, user_id: str) -> int:
        """Delete the account's ``api_logs`` rows, a slice at a time; return how many.

        Each slice is a transaction of its own, with the growth series' days
        its rows were on (:func:`daily_activity_rollup.invalidate_days`). An
        account can hold more than one statement deletes within the statement
        timeout, and a statement that times out undoes everything it did: what
        a failed run deleted stays deleted, and the next one goes on from there.
        """
        # The day the log begins on stays stored: where older rows were pruned, it
        # can no longer be counted in full. Looked up once, not with every slice: the
        # look-up reads each pruned row that is not vacuumed yet.
        first_day = await conn.fetchval(
            "SELECT (MIN(timestamp) AT TIME ZONE 'UTC')::date FROM api_logs"
        )
        deleted = 0
        for sql in _ERASE_SLICES_SQL:
            count = _ERASE_SLICE_ROWS
            while count == _ERASE_SLICE_ROWS:
                async with conn.transaction():
                    await conn.execute(account_rows.NEWEST_FIRST_READ_SETTINGS)
                    row = await conn.fetchrow(sql, user_id, _ERASE_SLICE_ROWS)
                    count = int(row["n"])
                    days = [day for day in row["days"] if day > first_day]
                    await daily_activity_rollup.invalidate_days(conn, days)
                deleted += count
        return deleted

    async def account_has_erasure_fence(self, user_id: str) -> bool:
        """Return True after synchronizing with in-flight fence writers."""
        if not self.fence_secret:
            return False
        _fence_key = fence_account_digest(user_id, self.fence_secret)
        async with self.pool.acquire() as conn, conn.transaction():
            return await check_erasure_fence(conn, fence_keys=[_fence_key])
