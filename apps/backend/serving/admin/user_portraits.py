"""User portraits: a model-written picture of each account that spends enough.

Every :data:`SWEEP_INTERVAL_MINUTES` minutes, one replica sweeps the current
UTC day (and the previous one, so an account that crossed the line just before
midnight is not missed). Each account whose spend that day has reached
``user_portraits_min_daily_cost`` (USD, from ``user_daily_cost``) and has no
portrait for the day yet is portrayed once. Accounts cross the line at
different times, so the model calls spread out over the day instead of
arriving in one batch. For each account it

1. measures the day so far from ``api_logs`` (requests, errors, tokens, cost,
   active hours, sessions, tool calls, models, clients);
2. draws a random sample of that day's stored user turns, rendered exactly as
   the on-demand Usage Insights analysis renders them
   (:mod:`serving.servers.routers.admin.usage_insights`);
3. asks the Usage Insights engine (:mod:`serving.admin.usage_insights_engine`)
   -- by default a model this gateway serves, called through its own API with
   the Usage Insights key and marked as a synthetic probe so the call is
   neither logged nor re-sampled; or an external agent on the host, when an
   administrator picks one -- for a JSON answer: the account's
   ``portrait`` (who it appears to be, refined from the previous portrait),
   ``labels`` for the account itself (refined from the previous labels), a
   ``summary`` of the day, the day's ``topics``, and a ``risk`` level with
   ``concerns``;
4. stores one ``user_portraits`` row for the account and day.

An account with no stored prompts that day (full-content logging off, or only
embeddings) gets its stats only, as ``no_content``, without a model call. A
failed model call is stored as ``error``; a sweep tries it again after
:data:`RETRY_AFTER`, at most :data:`MAX_ATTEMPTS` times in all. At most
``user_portraits_max_users`` accounts are portrayed per day.

**Administrators only.** Portraits are read only by the admin endpoints
(:mod:`serving.servers.routers.admin.user_portraits`); no user-facing route
or export reads ``user_portraits``, and the account itself never sees one.

**Off until an administrator turns it on.** It sends account content to a
model, so ``user_portraits_enabled`` defaults to false, and it needs a Usage
Insights engine that can run (the API key, or an agent through the bridge).
``user_portraits_model`` overrides the Usage Insights model for the portraits
only, when they run through this gateway.

**One sweep at a time.** A sweep holds a session advisory lock for its whole
length; a replica that cannot take it skips its turn. ``user_portrait_runs``
records the latest sweep of each day.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from serving.admin import usage_insights_engine as engines
from serving.exceptions import not_model_queued_log_sql
from serving.utils.logging import get_logger

logger = get_logger(__name__)

# site_settings keys. The API key (and default model) are Usage Insights'.
SETTING_ENABLED = "user_portraits_enabled"
SETTING_MIN_COST = "user_portraits_min_daily_cost"
SETTING_MAX_USERS = "user_portraits_max_users"
SETTING_MODEL = "user_portraits_model"

#: An account is portrayed once its spend for the UTC day reaches this (USD).
DEFAULT_MIN_DAILY_COST = 1.0
MIN_DAILY_COST_LIMIT = (0.01, 10_000.0)
#: The most accounts portrayed per day.
DEFAULT_MAX_USERS = 100
MAX_USERS_LIMIT = 1_000

#: How often the sweep runs; offset from the rollups (multiples of five) and
#: the user-tag detector (2, 12, ...).
SWEEP_INTERVAL_MINUTES = 10
SWEEP_MINUTE_OFFSET = 4
#: A failed account is tried again after this, at most MAX_ATTEMPTS times.
RETRY_AFTER = timedelta(minutes=30)
MAX_ATTEMPTS = 3
#: Accounts one sweep portrays at most; the rest wait for the next sweep.
MAX_PER_SWEEP = 20

#: User turns sampled per account and day, each message cut to MAX_CHARS.
SAMPLES_PER_USER = 25
MAX_CHARS = 600
#: The day's most recent requests the sample is drawn from (bounds the sort).
SAMPLE_POOL = 2_000
#: Accounts analysed at once.
CONCURRENCY = 3
#: Off the request path, so a slow model may take longer than the 55 s the
#: interactive analysis allows.
MODEL_TIMEOUT_SEC = 180
MAX_OUTPUT_TOKENS = 2_048

RISK_LEVELS = ("none", "low", "medium", "high")
MAX_TOPICS = 8
#: Labels describe the account, not one day: who it is, how it uses the
#: gateway, its field. An account's current labels are its latest portrait's.
#: They are the model's, and separate from user tags (which carry limits).
MAX_LABELS = 6
MAX_LABEL_CHARS = 32

_LOCK_KEY = "hashtextextended('hybridinference:user-portraits', 0)"
_LOCK_SQL = f"SELECT pg_try_advisory_lock({_LOCK_KEY})"
_UNLOCK_SQL = f"SELECT pg_advisory_unlock({_LOCK_KEY})"

#: Rows that are real traffic: not this or any monitor's synthetic probes.
_REAL = "(metadata->>'synthetic_probe') IS DISTINCT FROM 'true'"
# A "model queued" 503 waited for capacity and nothing ran: not an error.
_NOT_MODEL_QUEUED = not_model_queued_log_sql()

SYSTEM_PROMPT = (
    "You are an analyst for an LLM inference gateway. For ONE account you are "
    "given a day of measured activity, a random sample of the user turns it "
    "sent that day (with the calling client and the opening of the system "
    "prompt, which usually names the coding agent or harness), and, when one "
    "exists, the portrait written on an earlier day.\n\n"
    "Answer with ONE JSON object and nothing else, with these keys:\n"
    '- "portrait": 2-4 sentences on who this account appears to be: likely '
    "role, field or project, skill level, the tools and harnesses it uses, and "
    "how it uses the gateway (interactive, agentic, scripted, batch). Refine the "
    "earlier portrait with today's evidence instead of starting over; keep what "
    "still holds.\n"
    '- "summary": Markdown, 3-6 short bullets on what the account did THIS day: '
    "tasks, projects, notable requests. Ground every bullet in the sample or "
    "the stats.\n"
    f'- "labels": up to {MAX_LABELS} short lowercase labels (1-3 words each) for '
    'the ACCOUNT itself, not this one day: who it is (e.g. "student", '
    '"researcher", "startup", "hobbyist"), how it uses the gateway (e.g. '
    '"agentic coding", "interactive chat", "batch pipeline", "unattended '
    'agent"), and its main field (e.g. "rust", "web development", "data '
    'science"). Keep the earlier labels that still hold, so they stay stable '
    "from day to day; change one only when today's evidence contradicts it.\n"
    f'- "topics": up to {MAX_TOPICS} short lowercase topic tags for THIS day '
    '(e.g. "python", "web scraping", "translation").\n'
    '- "risk": one of "none", "low", "medium", "high": signs of abuse, policy '
    "violations, credential sharing, reselling, automated scraping of the "
    "gateway, or attempts to extract secrets.\n"
    '- "concerns": one or two sentences explaining a risk above "none", or '
    "null.\n\n"
    "Do not invent facts. If the sample is small, say so in the portrait. Never "
    "reproduce secrets, keys, passwords or personal data (names, emails, phone "
    "numbers) from the requests."
)


class PortraitsUnavailable(RuntimeError):
    """A run cannot start: the feature is not configured (the message says how)."""


@dataclass(frozen=True)
class PortraitConfig:
    """The scan's settings, read from ``site_settings`` at each run."""

    enabled: bool = False
    min_daily_cost: float = DEFAULT_MIN_DAILY_COST
    max_users: int = DEFAULT_MAX_USERS
    model_override: str | None = None


@dataclass
class RunResult:
    """What one sweep of one day did.

    ``users_total`` counts the accounts over the line that day (within the
    daily cap), ``users_done`` those with a portrait (or stats only), and
    ``users_failed`` those whose latest attempt failed.
    """

    day: date
    users_total: int = 0
    users_done: int = 0
    users_failed: int = 0
    users_skipped: int = 0


def _bounded_int(value: str | None, default: int, low: int, high: int) -> int:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return number if low <= number <= high else default


def _bounded_float(value: str | None, default: float, low: float, high: float) -> float:
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return default
    return number if low <= number <= high else default


async def load_config(conn: Any) -> PortraitConfig:
    """Read the scan's settings; an unset or malformed one takes its default."""
    rows = await conn.fetch(
        "SELECT key, value FROM site_settings WHERE key = ANY($1::text[])",
        [SETTING_ENABLED, SETTING_MIN_COST, SETTING_MAX_USERS, SETTING_MODEL],
    )
    values = {row["key"]: row["value"] for row in rows}
    model = (values.get(SETTING_MODEL) or "").strip() or None
    return PortraitConfig(
        enabled=str(values.get(SETTING_ENABLED, "")).strip().lower() == "true",
        min_daily_cost=_bounded_float(
            values.get(SETTING_MIN_COST), DEFAULT_MIN_DAILY_COST, *MIN_DAILY_COST_LIMIT
        ),
        max_users=_bounded_int(
            values.get(SETTING_MAX_USERS), DEFAULT_MAX_USERS, 1, MAX_USERS_LIMIT
        ),
        model_override=model,
    )


async def analysis_engine(conn: Any, config: PortraitConfig) -> engines.AnalysisEngine:
    """The Usage Insights engine the portraits run on.

    The portraits' own model (``user_portraits_model``) replaces the gateway
    model; it does not apply when an external agent writes them.
    """
    return await engines.from_conn(conn, model_override=config.model_override)


def day_window(day: date) -> tuple[datetime, datetime]:
    """The UTC day's half-open ``[start, end)``."""
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    return start, start + timedelta(days=1)


async def qualifying_users(
    conn: Any, day: date, min_cost: float, limit: int
) -> list[dict[str, Any]]:
    """The accounts whose spend on *day* reached *min_cost*, biggest first, at most *limit*.

    ``user_daily_cost`` is the running per-account counter the quota checks
    keep, so this reads one small row per account instead of the request log.
    """
    rows = await conn.fetch(
        """
        SELECT d.user_id, d.cost_usd::float8 AS cost_usd
        FROM user_daily_cost d
        JOIN users u ON u.id = d.user_id
        WHERE d.day = $1 AND d.cost_usd >= $2
        ORDER BY d.cost_usd DESC, d.user_id
        LIMIT $3
        """,
        day.isoformat(),
        min_cost,
        limit,
    )
    return [{"user_id": row["user_id"], "cost_usd": float(row["cost_usd"])} for row in rows]


async def day_stats(conn: Any, user_id: str, day: date) -> dict[str, Any]:
    """The account's measured activity on *day*, JSON-ready."""
    start, end = day_window(day)
    totals = await conn.fetchrow(
        f"""
        SELECT COUNT(*) AS requests,
               COUNT(*) FILTER (
                   WHERE (status_code >= 400 OR error IS NOT NULL) AND {_NOT_MODEL_QUEUED}
               ) AS errors,
               COALESCE(SUM(prompt_tokens), 0)::bigint AS prompt_tokens,
               COALESCE(SUM(completion_tokens), 0)::bigint AS completion_tokens,
               COALESCE(SUM(cost_usd), 0)::float8 AS cost_usd,
               -- num_tool_calls counts the calls in a request's whole
               -- conversation, which every later turn sends again: summing it
               -- counts one call once per turn. Count the requests that carry
               -- tool calls, and the most any one conversation holds.
               COUNT(*) FILTER (WHERE num_tool_calls > 0) AS tool_requests,
               COALESCE(MAX(num_tool_calls), 0) AS max_conversation_tool_calls,
               COUNT(DISTINCT session_id) AS sessions,
               COUNT(DISTINCT date_trunc('hour', timestamp AT TIME ZONE 'UTC')) AS active_hours,
               MIN(timestamp) AS first_at,
               MAX(timestamp) AS last_at
        FROM api_logs
        WHERE user_id = $1 AND timestamp >= $2 AND timestamp < $3 AND {_REAL}
        """,
        user_id,
        start,
        end,
    )
    models = await conn.fetch(
        f"""
        SELECT model_id, COUNT(*) AS n FROM api_logs
        WHERE user_id = $1 AND timestamp >= $2 AND timestamp < $3 AND {_REAL}
        GROUP BY model_id ORDER BY n DESC, model_id LIMIT 5
        """,
        user_id,
        start,
        end,
    )
    clients = await conn.fetch(
        f"""
        SELECT metadata->>'user_agent' AS client, COUNT(*) AS n FROM api_logs
        WHERE user_id = $1 AND timestamp >= $2 AND timestamp < $3 AND {_REAL}
          AND metadata->>'user_agent' IS NOT NULL
        GROUP BY 1 ORDER BY n DESC, 1 LIMIT 3
        """,
        user_id,
        start,
        end,
    )
    t = dict(totals) if totals else {}
    return {
        "requests": int(t.get("requests") or 0),
        "errors": int(t.get("errors") or 0),
        "prompt_tokens": int(t.get("prompt_tokens") or 0),
        "completion_tokens": int(t.get("completion_tokens") or 0),
        "cost_usd": round(float(t.get("cost_usd") or 0.0), 6),
        "tool_requests": int(t.get("tool_requests") or 0),
        "max_conversation_tool_calls": int(t.get("max_conversation_tool_calls") or 0),
        "sessions": int(t.get("sessions") or 0),
        "active_hours": int(t.get("active_hours") or 0),
        "first_at": t["first_at"].isoformat() if t.get("first_at") else None,
        "last_at": t["last_at"].isoformat() if t.get("last_at") else None,
        "models": [{"model": r["model_id"], "requests": int(r["n"])} for r in models],
        "clients": [
            {"client": (r["client"] or "")[:200], "requests": int(r["n"])} for r in clients
        ],
    }


async def day_samples(conn: Any, user_id: str, day: date) -> list[dict[str, Any]]:
    """A random sample of the account's stored requests on *day*, as Usage Insights reads them."""
    from serving.servers.routers.admin.usage_insights import _sample_of

    start, end = day_window(day)
    # Candidate selection is set-oriented against the single UTC slot for *day*
    # (via ``idx_api_log_content_payload_user``) plus any inline pre-ring rows,
    # avoiding correlated ring lookups before LIMIT; full content is rebuilt
    # through ``api_logs_full`` only for the drawn sample.
    rows = await conn.fetch(
        """
        WITH ring_pool AS (
            SELECT l.id, l.timestamp
            FROM api_log_content c
            JOIN api_logs l ON l.id = c.log_id
            WHERE c.slot = api_log_content_slot($2)
              AND c.day = ($2 AT TIME ZONE 'UTC')::date
              AND c.user_key = $1
              AND c.request_payload IS NOT NULL
              AND l.user_id = $1 AND l.timestamp >= $2 AND l.timestamp < $3
              AND (l.metadata->>'request_type') IS DISTINCT FROM 'embedding'
              AND (l.metadata->>'synthetic_probe') IS DISTINCT FROM 'true'
            ORDER BY l.timestamp DESC
            LIMIT $4
        ),
        ring_floor AS (
            SELECT CASE WHEN count(*) >= $4 THEN min(timestamp) END AS min_ts
            FROM ring_pool
        ),
        inline_pool AS (
            SELECT l.id, l.timestamp
            FROM api_logs l
            CROSS JOIN ring_floor rf
            WHERE l.user_id = $1 AND l.timestamp >= $2 AND l.timestamp < $3
              AND l.request_payload IS NOT NULL
              AND (rf.min_ts IS NULL OR l.timestamp > rf.min_ts)
              AND (l.metadata->>'request_type') IS DISTINCT FROM 'embedding'
              AND (l.metadata->>'synthetic_probe') IS DISTINCT FROM 'true'
            ORDER BY l.timestamp DESC
            LIMIT $4
        ),
        pool AS (
            SELECT id, timestamp FROM (
                SELECT id, timestamp FROM ring_pool
                UNION
                SELECT id, timestamp FROM inline_pool
            ) combined
            ORDER BY timestamp DESC
            LIMIT $4
        ),
        drawn AS (
            SELECT id FROM pool ORDER BY random() LIMIT $5
        )
        SELECT f.timestamp, f.model_id, f.provider, f.metadata, f.request_payload, f.prompt
        FROM drawn
        JOIN api_logs_full f ON f.id = drawn.id
        """,
        user_id,
        start,
        end,
        SAMPLE_POOL,
        SAMPLES_PER_USER,
    )
    rows = sorted(rows, key=lambda r: r["timestamp"] or start)
    samples = []
    for row in rows:
        samples.append(_sample_of(row, MAX_CHARS))
        await asyncio.sleep(0)
    # A request whose turns were not captured tells the model nothing.
    return [s for s in samples if s["user_messages"] or s["system_opener"]]


async def previous_portrait(conn: Any, user_id: str, day: date) -> tuple[str | None, list[str]]:
    """The account's most recent portrait and labels written for a day before *day*."""
    row = await conn.fetchrow(
        "SELECT portrait, labels FROM user_portraits "
        "WHERE user_id = $1 AND day < $2 AND status = 'ok' AND portrait IS NOT NULL "
        "ORDER BY day DESC LIMIT 1",
        user_id,
        day,
    )
    if row is None:
        return None, []
    return row["portrait"], list(row["labels"] or [])


def build_content(
    day: date,
    stats: dict[str, Any],
    rendered: str,
    used: int,
    previous: str | None,
    previous_labels: list[str] | None = None,
) -> str:
    """The user message handed to the analysis model for one account and day."""
    parts = [
        f"Day (UTC): {day.isoformat()}",
        "Measured activity (JSON):",
        json.dumps(stats, ensure_ascii=False),
        "",
        f"Earlier portrait: {previous}" if previous else "Earlier portrait: none (first day seen)",
        f"Earlier labels: {', '.join(previous_labels)}"
        if previous_labels
        else "Earlier labels: none",
        "",
        f"Random sample of {used} of this day's requests:",
        "",
        rendered,
    ]
    return "\n".join(parts)


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def json_object(text: str) -> dict[str, Any]:
    """The JSON object in the model's answer (fences and text around it ignored).

    ValueError when there is none or it does not parse.
    """
    cleaned = _FENCE.sub("", text.strip())
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("the analysis model did not answer with a JSON object")
    try:
        data = json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError as exc:
        raise ValueError(f"the analysis model's JSON did not parse: {exc.msg}") from exc
    if not isinstance(data, dict):
        raise ValueError("the analysis model did not answer with a JSON object")
    return data


def parse_result(text: str) -> dict[str, Any]:
    """The model's JSON answer, validated and bounded; ValueError when unusable."""
    data = json_object(text)
    portrait = data.get("portrait")
    if not isinstance(portrait, str) or not portrait.strip():
        raise ValueError("the analysis model's answer has no portrait")
    summary = data.get("summary")
    if isinstance(summary, list):
        summary = "\n".join(f"- {item}" for item in summary if isinstance(item, str))
    topics = _short_list(data.get("topics"), MAX_TOPICS, 40)
    labels = _short_list(data.get("labels"), MAX_LABELS, MAX_LABEL_CHARS)
    risk = str(data.get("risk") or "none").strip().lower()
    concerns = data.get("concerns")
    return {
        "portrait": portrait.strip()[:2_000],
        "summary": summary.strip()[:6_000] if isinstance(summary, str) else None,
        "topics": topics,
        "labels": labels,
        "risk": risk if risk in RISK_LEVELS else "none",
        "concerns": concerns.strip()[:1_000]
        if isinstance(concerns, str) and concerns.strip()
        else None,
    }


def _short_list(value: Any, limit: int, max_chars: int) -> list[str]:
    """Lowercased, trimmed, de-duplicated strings from *value*, at most *limit*."""
    items: list[str] = []
    for item in value if isinstance(value, list) else []:
        if not isinstance(item, str):
            continue
        text = " ".join(item.split()).lower()[:max_chars]
        if text and text not in items:
            items.append(text)
        if len(items) == limit:
            break
    return items


_UPSERT_SQL = """
    INSERT INTO user_portraits
        (user_id, day, status, stats, portrait, summary, topics, risk, concerns,
         model, sampled_requests, error, labels, generated_at)
    VALUES ($1, $2, $3, $4::jsonb, $5, $6, $7::text[], $8, $9, $10, $11, $12, $13::text[], NOW())
    ON CONFLICT (user_id, day) DO UPDATE SET
        status = EXCLUDED.status, stats = EXCLUDED.stats,
        portrait = EXCLUDED.portrait, summary = EXCLUDED.summary,
        topics = EXCLUDED.topics, labels = EXCLUDED.labels,
        risk = EXCLUDED.risk, concerns = EXCLUDED.concerns,
        model = EXCLUDED.model, sampled_requests = EXCLUDED.sampled_requests,
        error = EXCLUDED.error, generated_at = NOW(),
        attempts = user_portraits.attempts + 1
"""


async def _store(
    conn: Any,
    user_id: str,
    day: date,
    *,
    status: str,
    stats: dict[str, Any],
    model: str | None,
    sampled: int = 0,
    result: dict[str, Any] | None = None,
    error: str | None = None,
) -> None:
    result = result or {}
    await conn.execute(
        _UPSERT_SQL,
        user_id,
        day,
        status,
        json.dumps(stats),
        result.get("portrait"),
        result.get("summary"),
        result.get("topics") or [],
        result.get("risk"),
        result.get("concerns"),
        model,
        sampled,
        error,
        result.get("labels") or [],
    )


async def portray_user(
    pool: Any, user_id: str, day: date, *, engine: engines.AnalysisEngine
) -> str:
    """Write one account's portrait for *day*; return the stored status."""
    from fastapi import HTTPException

    from serving.servers.routers.admin.usage_insights import _render_samples

    async with pool.acquire() as conn:
        stats = await day_stats(conn, user_id, day)
        samples = await day_samples(conn, user_id, day)
        previous, previous_labels = await previous_portrait(conn, user_id, day)
    if not samples:
        async with pool.acquire() as conn:
            await _store(conn, user_id, day, status="no_content", stats=stats, model=None)
        return "no_content"

    rendered, used = _render_samples(samples)
    content = build_content(day, stats, rendered, used, previous, previous_labels)
    status, result, error = "ok", None, None
    try:
        text = await engines.call(
            engine,
            content,
            system_prompt=SYSTEM_PROMPT,
            max_tokens=MAX_OUTPUT_TOKENS,
            timeout_sec=MODEL_TIMEOUT_SEC,
            interactive=False,
            user_agent="hybridinference-user-portraits/1.0",
        )
        result = parse_result(text)
    except HTTPException as exc:
        status, error = "error", str(exc.detail)[:1_000]
    except ValueError as exc:
        status, error = "error", str(exc)[:1_000]
    async with pool.acquire() as conn:
        await _store(
            conn,
            user_id,
            day,
            status=status,
            stats=stats,
            model=engine.label,
            sampled=used,
            result=result,
            error=error,
        )
    return status


#: The accounts of a day a sweep leaves alone: portrayed, or failed too
#: recently or too often. A forced sweep leaves none alone.
_SETTLED_SQL = """
    SELECT user_id FROM user_portraits
    WHERE day = $1 AND (
        status IN ('ok', 'no_content')
        OR attempts >= $2
        OR generated_at > NOW() - $3::interval
    )
"""

_COUNTS_SQL = """
    SELECT COUNT(*) FILTER (WHERE status IN ('ok', 'no_content')) AS done,
           COUNT(*) FILTER (WHERE status = 'error') AS failed
    FROM user_portraits WHERE day = $1 AND user_id = ANY($2::text[])
"""


async def run_day(
    pool: Any, day: date, *, triggered_by: str = "schedule", force: bool = False
) -> RunResult | None:
    """Portray the accounts over the spend line on *day* that are not portrayed yet.

    An administrator's run (*triggered_by* not ``schedule``) also retries
    accounts that failed too often, and with *force* writes every account over
    the line again. None when another sweep holds the lock. Raises
    :class:`PortraitsUnavailable` when the Usage Insights engine cannot run
    (no API key, or no agent bridge or agent).
    """
    async with pool.acquire() as lock_conn:
        if not await lock_conn.fetchval(_LOCK_SQL):
            return None
        try:
            config = await load_config(lock_conn)
            engine = await analysis_engine(lock_conn, config)
            if engine.problem:
                raise PortraitsUnavailable(engine.problem)
            manual = triggered_by != "schedule"
            users = await qualifying_users(lock_conn, day, config.min_daily_cost, config.max_users)
            ids = [u["user_id"] for u in users]
            settled: set[str] = set()
            if not force:
                settled = {
                    row["user_id"]
                    for row in await lock_conn.fetch(
                        _SETTLED_SQL,
                        day,
                        10**6 if manual else MAX_ATTEMPTS,
                        timedelta(0) if manual else RETRY_AFTER,
                    )
                }
            todo = [user_id for user_id in ids if user_id not in settled]
            if not manual:
                todo = todo[:MAX_PER_SWEEP]
            result = RunResult(day=day, users_total=len(ids), users_skipped=len(ids) - len(todo))
            if todo or manual:
                await lock_conn.execute(
                    "INSERT INTO user_portrait_runs (day, started_at, triggered_by, users_total) "
                    "VALUES ($1, NOW(), $2, $3) "
                    "ON CONFLICT (day) DO UPDATE SET started_at = NOW(), finished_at = NULL, "
                    "triggered_by = EXCLUDED.triggered_by, users_total = EXCLUDED.users_total, "
                    "error = NULL",
                    day,
                    triggered_by,
                    len(ids),
                )
            semaphore = asyncio.Semaphore(CONCURRENCY)

            async def _one(user_id: str) -> None:
                async with semaphore:
                    try:
                        await portray_user(pool, user_id, day, engine=engine)
                    except Exception:
                        logger.exception("user_portraits: account %s failed", user_id)
                    await _record_counts(pool, day, ids, result)

            try:
                await asyncio.gather(*(_one(user_id) for user_id in todo))
            except Exception as exc:
                await lock_conn.execute(
                    "UPDATE user_portrait_runs SET finished_at = NOW(), error = $2 WHERE day = $1",
                    day,
                    str(exc)[:1_000],
                )
                raise
            await _record_counts(pool, day, ids, result)
            if todo or manual:
                await lock_conn.execute(
                    "UPDATE user_portrait_runs SET finished_at = NOW() WHERE day = $1", day
                )
            return result
        finally:
            await lock_conn.execute(_UNLOCK_SQL)


async def _record_counts(pool: Any, day: date, ids: list[str], result: RunResult) -> None:
    """Count the day's portrayed and failed accounts into *result* and its run row."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(_COUNTS_SQL, day, ids)
        result.users_done, result.users_failed = int(row["done"]), int(row["failed"])
        await conn.execute(
            "UPDATE user_portrait_runs SET users_done = $2, users_failed = $3 WHERE day = $1",
            day,
            result.users_done,
            result.users_failed,
        )


def sweep_days(now: datetime) -> list[date]:
    """The days a sweep at *now* covers: today, and yesterday for late crossings."""
    today = now.astimezone(UTC).date()
    return [today, today - timedelta(days=1)]


async def scheduled_job(pool: Any, now: datetime | None = None) -> None:
    """The sweep, for the scheduler: portrays whoever crossed the line. Never raises."""
    started_at = time.monotonic()
    portrayed = 0
    outcome = "idle"
    try:
        async with pool.acquire() as conn:
            config = await load_config(conn)
        if not config.enabled:
            return
        for day in sweep_days(now or datetime.now(UTC)):
            result = await run_day(pool, day)
            if result is None:
                outcome = "skipped"
                return
            portrayed += result.users_total - result.users_skipped
        outcome = "ok" if portrayed else "idle"
    except PortraitsUnavailable as exc:
        outcome = "unconfigured"
        logger.warning("user_portraits: %s", exc)
    except Exception:
        outcome = "error"
        logger.exception("user_portraits failed")
    finally:
        if outcome != "idle":
            logger.info(
                "user_portraits: outcome=%s attempted=%d duration_ms=%d",
                outcome,
                portrayed,
                int((time.monotonic() - started_at) * 1000),
                extra={"event": "user_portraits", "outcome": outcome, "attempted": portrayed},
            )


def register_portraits_job(scheduler: Any, pool: Any) -> None:
    """Register the sweep on the running AsyncIOScheduler, every few minutes."""
    from apscheduler.triggers.cron import CronTrigger

    scheduler.add_job(
        scheduled_job,
        trigger=CronTrigger(
            minute=f"{SWEEP_MINUTE_OFFSET}-59/{SWEEP_INTERVAL_MINUTES}", timezone=UTC
        ),
        args=[pool],
        id="user_portraits",
        replace_existing=True,
        misfire_grace_time=300,
        coalesce=True,
        max_instances=1,
    )
    logger.info(
        "user_portraits: registered on scheduler (every %d minutes)", SWEEP_INTERVAL_MINUTES
    )
