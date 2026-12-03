"""The daily user portraits: a model-written picture of each active account.

Once a day, at ``user_portraits_hour_utc`` (minute :data:`RUN_MINUTE`), one
replica scans the previous UTC day. For each account that sent requests that
day -- the busiest ``user_portraits_max_users`` of them -- it

1. measures the day from ``api_logs`` (requests, errors, tokens, cost, active
   hours, sessions, tool calls, models, clients);
2. draws a random sample of that day's stored user turns, rendered exactly as
   the on-demand Usage Insights analysis renders them
   (:mod:`serving.servers.routers.admin.usage_insights`);
3. asks the analysis model -- a model this gateway serves, called through its
   own API with the Usage Insights key and marked as a synthetic probe so the
   call is neither logged nor re-sampled -- for a JSON answer: the account's
   ``portrait`` (who it appears to be, refined from the previous portrait),
   a ``summary`` of the day, ``topics``, and a ``risk`` level with
   ``concerns``;
4. stores one ``user_portraits`` row for the account and day.

An account with no stored prompts that day (full-content logging off, or only
embeddings) gets its stats only, as ``no_content``, without a model call. A
failed model call is stored as ``error`` and is tried again by the next run
of that day (an administrator's *Run now*); the schedule runs each day once.

**Off until an administrator turns it on.** It sends account content to a
model every day, so ``user_portraits_enabled`` defaults to false, and it needs
the Usage Insights API key. ``user_portraits_model`` overrides the Usage
Insights model for the scan only.

**One run at a time.** A run holds a session advisory lock for its whole
length; a replica that cannot take it skips its turn. ``user_portrait_runs``
records each day's run, so the hourly check does nothing once the day is done.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from serving.utils.logging import get_logger

logger = get_logger(__name__)

# site_settings keys. The API key (and default model) are Usage Insights'.
SETTING_ENABLED = "user_portraits_enabled"
SETTING_HOUR = "user_portraits_hour_utc"
SETTING_MAX_USERS = "user_portraits_max_users"
SETTING_MODEL = "user_portraits_model"

DEFAULT_HOUR_UTC = 2
DEFAULT_MAX_USERS = 50
#: The most accounts one day's run may cover.
MAX_USERS_LIMIT = 500

#: Minute past each hour the schedule checks whether the day is due; clear of
#: the rollups (multiples of five) and the other hourly jobs (7, 23).
RUN_MINUTE = 41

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

_LOCK_KEY = "hashtextextended('hybridinference:user-portraits', 0)"
_LOCK_SQL = f"SELECT pg_try_advisory_lock({_LOCK_KEY})"
_UNLOCK_SQL = f"SELECT pg_advisory_unlock({_LOCK_KEY})"

#: Rows that are real traffic: not this or any monitor's synthetic probes.
_REAL = "(metadata->>'synthetic_probe') IS DISTINCT FROM 'true'"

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
    f'- "topics": up to {MAX_TOPICS} short lowercase topic tags (e.g. "python", '
    '"web scraping", "translation").\n'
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
    hour_utc: int = DEFAULT_HOUR_UTC
    max_users: int = DEFAULT_MAX_USERS
    model_override: str | None = None


@dataclass
class RunResult:
    """What one run of one day did."""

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


async def load_config(conn: Any) -> PortraitConfig:
    """Read the scan's settings; an unset or malformed one takes its default."""
    rows = await conn.fetch(
        "SELECT key, value FROM site_settings WHERE key = ANY($1::text[])",
        [SETTING_ENABLED, SETTING_HOUR, SETTING_MAX_USERS, SETTING_MODEL],
    )
    values = {row["key"]: row["value"] for row in rows}
    model = (values.get(SETTING_MODEL) or "").strip() or None
    return PortraitConfig(
        enabled=str(values.get(SETTING_ENABLED, "")).strip().lower() == "true",
        hour_utc=_bounded_int(values.get(SETTING_HOUR), DEFAULT_HOUR_UTC, 0, 23),
        max_users=_bounded_int(
            values.get(SETTING_MAX_USERS), DEFAULT_MAX_USERS, 1, MAX_USERS_LIMIT
        ),
        model_override=model,
    )


async def _analysis_provider(conn: Any, config: PortraitConfig) -> tuple[str | None, str]:
    """The Usage Insights API key, and the model the scan uses."""
    from serving.servers.routers.admin import usage_insights

    rows = await conn.fetch(
        "SELECT key, value FROM site_settings WHERE key = ANY($1::text[])",
        [usage_insights._SETTING_API_KEY, usage_insights._SETTING_MODEL],
    )
    values = {row["key"]: row["value"] for row in rows if row["value"]}
    api_key = values.get(usage_insights._SETTING_API_KEY)
    model = (
        config.model_override
        or values.get(usage_insights._SETTING_MODEL)
        or usage_insights._DEFAULT_MODEL
    )
    return api_key, model


def day_window(day: date) -> tuple[datetime, datetime]:
    """The UTC day's half-open ``[start, end)``."""
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    return start, start + timedelta(days=1)


async def active_users(conn: Any, day: date, limit: int) -> list[dict[str, Any]]:
    """The accounts that sent requests on *day*, busiest first, at most *limit*."""
    start, end = day_window(day)
    rows = await conn.fetch(
        """
        SELECT l.user_id, COUNT(*) AS requests
        FROM api_logs l
        JOIN users u ON u.id = l.user_id
        WHERE l.timestamp >= $1 AND l.timestamp < $2
          AND (l.metadata->>'synthetic_probe') IS DISTINCT FROM 'true'
        GROUP BY l.user_id
        ORDER BY requests DESC, l.user_id
        LIMIT $3
        """,
        start,
        end,
        limit,
    )
    return [{"user_id": row["user_id"], "requests": int(row["requests"])} for row in rows]


async def day_stats(conn: Any, user_id: str, day: date) -> dict[str, Any]:
    """The account's measured activity on *day*, JSON-ready."""
    start, end = day_window(day)
    totals = await conn.fetchrow(
        f"""
        SELECT COUNT(*) AS requests,
               COUNT(*) FILTER (WHERE status_code >= 400 OR error IS NOT NULL) AS errors,
               COALESCE(SUM(prompt_tokens), 0)::bigint AS prompt_tokens,
               COALESCE(SUM(completion_tokens), 0)::bigint AS completion_tokens,
               COALESCE(SUM(cost_usd), 0)::float8 AS cost_usd,
               COALESCE(SUM(num_tool_calls), 0)::bigint AS tool_calls,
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
        "tool_calls": int(t.get("tool_calls") or 0),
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
    rows = await conn.fetch(
        f"""
        SELECT timestamp, model_id, provider, metadata, request_payload, prompt
        FROM (
            SELECT timestamp, model_id, provider, metadata, request_payload, prompt
            FROM api_logs
            WHERE user_id = $1 AND timestamp >= $2 AND timestamp < $3
              AND request_payload IS NOT NULL
              AND (metadata->>'request_type') IS DISTINCT FROM 'embedding'
              AND {_REAL}
            ORDER BY timestamp DESC
            LIMIT $4
        ) pool
        ORDER BY random()
        LIMIT $5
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


async def previous_portrait(conn: Any, user_id: str, day: date) -> str | None:
    """The account's most recent portrait written for a day before *day*."""
    return await conn.fetchval(
        "SELECT portrait FROM user_portraits "
        "WHERE user_id = $1 AND day < $2 AND status = 'ok' AND portrait IS NOT NULL "
        "ORDER BY day DESC LIMIT 1",
        user_id,
        day,
    )


def build_content(
    day: date, stats: dict[str, Any], rendered: str, used: int, previous: str | None
) -> str:
    """The user message handed to the analysis model for one account and day."""
    parts = [
        f"Day (UTC): {day.isoformat()}",
        "Measured activity (JSON):",
        json.dumps(stats, ensure_ascii=False),
        "",
        f"Earlier portrait: {previous}" if previous else "Earlier portrait: none (first day seen)",
        "",
        f"Random sample of {used} of this day's requests:",
        "",
        rendered,
    ]
    return "\n".join(parts)


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def parse_result(text: str) -> dict[str, Any]:
    """The model's JSON answer, validated and bounded; ValueError when unusable."""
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
    portrait = data.get("portrait")
    if not isinstance(portrait, str) or not portrait.strip():
        raise ValueError("the analysis model's answer has no portrait")
    summary = data.get("summary")
    if isinstance(summary, list):
        summary = "\n".join(f"- {item}" for item in summary if isinstance(item, str))
    topics_raw = data.get("topics") if isinstance(data.get("topics"), list) else []
    topics: list[str] = []
    for topic in topics_raw:
        if isinstance(topic, str) and topic.strip() and topic.strip().lower() not in topics:
            topics.append(topic.strip().lower()[:40])
        if len(topics) == MAX_TOPICS:
            break
    risk = str(data.get("risk") or "none").strip().lower()
    concerns = data.get("concerns")
    return {
        "portrait": portrait.strip()[:2_000],
        "summary": summary.strip()[:6_000] if isinstance(summary, str) else None,
        "topics": topics,
        "risk": risk if risk in RISK_LEVELS else "none",
        "concerns": concerns.strip()[:1_000]
        if isinstance(concerns, str) and concerns.strip()
        else None,
    }


_UPSERT_SQL = """
    INSERT INTO user_portraits
        (user_id, day, status, stats, portrait, summary, topics, risk, concerns,
         model, sampled_requests, error, generated_at)
    VALUES ($1, $2, $3, $4::jsonb, $5, $6, $7::text[], $8, $9, $10, $11, $12, NOW())
    ON CONFLICT (user_id, day) DO UPDATE SET
        status = EXCLUDED.status, stats = EXCLUDED.stats,
        portrait = EXCLUDED.portrait, summary = EXCLUDED.summary,
        topics = EXCLUDED.topics, risk = EXCLUDED.risk, concerns = EXCLUDED.concerns,
        model = EXCLUDED.model, sampled_requests = EXCLUDED.sampled_requests,
        error = EXCLUDED.error, generated_at = NOW()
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
    )


async def portray_user(pool: Any, user_id: str, day: date, *, api_key: str, model: str) -> str:
    """Write one account's portrait for *day*; return the stored status."""
    from fastapi import HTTPException

    from serving.servers.routers.admin.usage_insights import _call_analysis_model, _render_samples

    async with pool.acquire() as conn:
        stats = await day_stats(conn, user_id, day)
        samples = await day_samples(conn, user_id, day)
        previous = await previous_portrait(conn, user_id, day)
    if not samples:
        async with pool.acquire() as conn:
            await _store(conn, user_id, day, status="no_content", stats=stats, model=None)
        return "no_content"

    rendered, used = _render_samples(samples)
    content = build_content(day, stats, rendered, used, previous)
    status, result, error = "ok", None, None
    try:
        text = await _call_analysis_model(
            api_key,
            model,
            content,
            system_prompt=SYSTEM_PROMPT,
            max_tokens=MAX_OUTPUT_TOKENS,
            timeout_sec=MODEL_TIMEOUT_SEC,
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
            model=model,
            sampled=used,
            result=result,
            error=error,
        )
    return status


async def run_day(
    pool: Any, day: date, *, triggered_by: str = "schedule", force: bool = False
) -> RunResult | None:
    """Portray every account active on *day* that has no portrait for it yet.

    With *force*, accounts already portrayed are written again. None when
    another run holds the lock. Raises :class:`PortraitsUnavailable` when no
    API key is configured.
    """
    async with pool.acquire() as lock_conn:
        if not await lock_conn.fetchval(_LOCK_SQL):
            return None
        try:
            config = await load_config(lock_conn)
            api_key, model = await _analysis_provider(lock_conn, config)
            if not api_key:
                raise PortraitsUnavailable(
                    "No analysis API key: set one in Admin → Settings → Usage Insights."
                )
            await lock_conn.execute(
                "INSERT INTO user_portrait_runs (day, started_at, triggered_by) "
                "VALUES ($1, NOW(), $2) "
                "ON CONFLICT (day) DO UPDATE SET started_at = NOW(), finished_at = NULL, "
                "triggered_by = EXCLUDED.triggered_by, users_total = 0, users_done = 0, "
                "users_failed = 0, error = NULL",
                day,
                triggered_by,
            )
            result = RunResult(day=day)
            try:
                users = await active_users(lock_conn, day, config.max_users)
                result.users_total = len(users)
                done: set[str] = set()
                if not force:
                    done = {
                        row["user_id"]
                        for row in await lock_conn.fetch(
                            "SELECT user_id FROM user_portraits "
                            "WHERE day = $1 AND status IN ('ok', 'no_content')",
                            day,
                        )
                    }
                todo = [u["user_id"] for u in users if u["user_id"] not in done]
                result.users_skipped = len(users) - len(todo)
                result.users_done = result.users_skipped
                await lock_conn.execute(
                    "UPDATE user_portrait_runs SET users_total = $2, users_done = $3 "
                    "WHERE day = $1",
                    day,
                    result.users_total,
                    result.users_done,
                )
                semaphore = asyncio.Semaphore(CONCURRENCY)

                async def _one(user_id: str) -> None:
                    async with semaphore:
                        try:
                            status = await portray_user(
                                pool, user_id, day, api_key=api_key, model=model
                            )
                        except Exception:
                            logger.exception("user_portraits: account %s failed", user_id)
                            status = "error"
                    if status == "error":
                        result.users_failed += 1
                    else:
                        result.users_done += 1
                    # Progress for the dashboard while the run goes on.
                    async with pool.acquire() as conn:
                        await conn.execute(
                            "UPDATE user_portrait_runs SET users_done = $2, users_failed = $3 "
                            "WHERE day = $1",
                            day,
                            result.users_done,
                            result.users_failed,
                        )

                await asyncio.gather(*(_one(user_id) for user_id in todo))
            except Exception as exc:
                await lock_conn.execute(
                    "UPDATE user_portrait_runs SET finished_at = NOW(), error = $2 WHERE day = $1",
                    day,
                    str(exc)[:1_000],
                )
                raise
            await lock_conn.execute(
                "UPDATE user_portrait_runs SET finished_at = NOW(), users_total = $2, "
                "users_done = $3, users_failed = $4 WHERE day = $1",
                day,
                result.users_total,
                result.users_done,
                result.users_failed,
            )
            return result
        finally:
            await lock_conn.execute(_UNLOCK_SQL)


def due_day(config: PortraitConfig, now: datetime) -> date | None:
    """The day the schedule should scan at *now*: yesterday, once its hour came."""
    if not config.enabled or now.hour < config.hour_utc:
        return None
    return (now - timedelta(days=1)).date()


async def scheduled_job(pool: Any, now: datetime | None = None) -> None:
    """The hourly check, for the scheduler: scans yesterday once it is due. Never raises."""
    started_at = time.monotonic()
    outcome = "idle"
    result: RunResult | None = None
    day: date | None = None
    try:
        async with pool.acquire() as conn:
            config = await load_config(conn)
            day = due_day(config, now or datetime.now(UTC))
            finished = (
                await conn.fetchval(
                    "SELECT finished_at IS NOT NULL FROM user_portrait_runs WHERE day = $1", day
                )
                if day
                else None
            )
        if day is None or finished:
            return
        result = await run_day(pool, day)
        outcome = "skipped" if result is None else "ok"
    except PortraitsUnavailable as exc:
        outcome = "unconfigured"
        logger.warning("user_portraits: %s", exc)
    except Exception:
        outcome = "error"
        logger.exception("user_portraits failed")
    finally:
        if outcome != "idle":
            logger.info(
                "user_portraits: outcome=%s day=%s total=%s failed=%s duration_ms=%d",
                outcome,
                day,
                result.users_total if result else None,
                result.users_failed if result else None,
                int((time.monotonic() - started_at) * 1000),
                extra={"event": "user_portraits", "outcome": outcome, "day": str(day)},
            )


def register_portraits_job(scheduler: Any, pool: Any) -> None:
    """Register the hourly check on the running AsyncIOScheduler."""
    from apscheduler.triggers.cron import CronTrigger

    scheduler.add_job(
        scheduled_job,
        trigger=CronTrigger(minute=RUN_MINUTE, timezone=UTC),
        args=[pool],
        id="user_portraits",
        replace_existing=True,
        misfire_grace_time=1800,
        coalesce=True,
        max_instances=1,
    )
    logger.info("user_portraits: registered on scheduler (hourly check at :%02d)", RUN_MINUTE)
