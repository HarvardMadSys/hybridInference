"""An account's past month of portraits: its numbers, and a model-written summary.

The daily portraits (:mod:`serving.admin.user_portraits`) are read one day at
a time. This module gives an administrator the past :data:`PERIOD_DAYS` UTC
days of one account at once:

- :func:`month_view`: the period's numbers. The days the account was active,
  its spend and its requests come from ``user_daily_cost``, so they cover
  every day, including those under the portrait line. The portraits of the
  period give how many days were portrayed, the days at each risk level, the
  topics by the number of days they came up, and the models by requests. The
  view also carries the account's stored summary, and how many of the
  period's portraits were written after it.
- :func:`prepare_summary` and :func:`write_summary`: on an administrator's
  request, hand the period's daily portraits to the analysis model and store
  its answer: an ``overview`` of the period, a Markdown ``summary``, an
  overall ``risk`` level and its ``concerns``. An account has one row in
  ``user_portrait_summaries``; a new summary replaces the earlier one.

The model reads only what the daily portraits already hold (the model's own
words about each day, and the measured stats), never the account's requests.
It is called the way the daily portraits call it: through this gateway's own
API, with the Usage Insights key, as a synthetic probe. An administrator waits
for the answer, so the call gets the interactive analysis's timeout.

**Administrators only**, like the daily portraits: only the admin routes in
:mod:`serving.servers.routers.admin.user_portraits` read these rows.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from serving.admin import user_portraits as up

#: The period a summary covers: the latest this many UTC days, today included.
PERIOD_DAYS = 30
#: Each day's summary as the model reads it; longer ones are cut.
MAX_DAY_SUMMARY_CHARS = 1_500
#: The whole input; past it, the oldest days' summaries are left out first.
MAX_CONTENT_CHARS = 60_000
MAX_OUTPUT_TOKENS = 2_048
#: Topics and models the numbers list, most frequent first.
TOP_TOPICS = 8
TOP_MODELS = 3

SYSTEM_PROMPT = (
    "You are an analyst for an LLM inference gateway. For ONE account you are "
    f"given its activity over the past {PERIOD_DAYS} days and the daily "
    "portraits an analysis model wrote on the days its spend crossed a line: "
    "each day's measured activity, summary, topics, risk and concerns, and the "
    "latest portrait of who the account appears to be. Days under the line have "
    "no portrait.\n\n"
    "Answer with ONE JSON object and nothing else, with these keys:\n"
    '- "overview": 2-4 sentences on the period: who the account appears to '
    "be, what it mainly used the gateway for, and how that changed over the "
    "period (started, stopped, grew, shifted).\n"
    '- "summary": Markdown, 3-8 short bullets: its main projects or themes '
    "with the days they span, notable changes, spikes or quiet stretches, and "
    "anything an administrator should look at. Ground every bullet in the daily "
    "portraits or the numbers, and name days as YYYY-MM-DD.\n"
    '- "risk": one of "none", "low", "medium", "high" for the period as a '
    "whole: weigh how often and how consistently the daily portraits raised "
    "concerns, and whether they grew. One low day is not a pattern.\n"
    '- "concerns": one or two sentences explaining a risk above "none", or '
    "null.\n\n"
    "Do not invent facts: you know only the portrayed days. Never reproduce "
    "secrets, keys, passwords or personal data (names, emails, phone numbers)."
)


class NothingToSummarize(RuntimeError):
    """The account has no portrait with content in the period."""


@dataclass(frozen=True)
class SummaryRequest:
    """What :func:`write_summary` sends to the model, and for which account."""

    user_id: str
    period_start: date
    period_end: date
    #: The daily portraits the model reads.
    days: int
    content: str
    api_key: str
    model: str


def period(today: date) -> tuple[date, date]:
    """The period ending *today*: ``[start, end]``, both UTC days, inclusive."""
    return today - timedelta(days=PERIOD_DAYS - 1), today


_PORTRAITS_SQL = """
    SELECT day, status, stats, portrait, summary, topics, labels, risk, concerns,
           generated_at
    FROM user_portraits
    WHERE user_id = $1 AND day BETWEEN $2 AND $3
    ORDER BY day
"""

# user_daily_cost.day is the UTC day as ISO text, which sorts as the day does.
_SPEND_SQL = """
    SELECT COUNT(*) FILTER (WHERE requests > 0 OR cost_usd > 0) AS active_days,
           COALESCE(SUM(cost_usd), 0)::float8 AS cost_usd,
           COALESCE(SUM(requests), 0)::bigint AS requests
    FROM user_daily_cost
    WHERE user_id = $1 AND day BETWEEN $2 AND $3
"""

_SUMMARY_SQL = """
    SELECT period_start, period_end, days, overview, summary, risk, concerns, model,
           generated_by, generated_at
    FROM user_portrait_summaries WHERE user_id = $1
"""

_UPSERT_SQL = """
    INSERT INTO user_portrait_summaries
        (user_id, period_start, period_end, days, overview, summary, risk, concerns,
         model, generated_by, generated_at)
    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, NOW())
    ON CONFLICT (user_id) DO UPDATE SET
        period_start = EXCLUDED.period_start, period_end = EXCLUDED.period_end,
        days = EXCLUDED.days, overview = EXCLUDED.overview,
        summary = EXCLUDED.summary, risk = EXCLUDED.risk,
        concerns = EXCLUDED.concerns, model = EXCLUDED.model,
        generated_by = EXCLUDED.generated_by, generated_at = NOW()
"""


def _stats_of(row: Any) -> dict[str, Any]:
    """A portrait row's ``stats`` as a dict, whether the driver gave JSON text or not."""
    stats = row["stats"]
    if isinstance(stats, str):
        try:
            stats = json.loads(stats)
        except json.JSONDecodeError:
            return {}
    return stats if isinstance(stats, dict) else {}


def _number(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def period_stats(rows: list[Any], spend: Any) -> dict[str, Any]:
    """The period's numbers: every day's activity, and what its portraits show."""
    spend = dict(spend) if spend else {}
    risk_days = dict.fromkeys(up.RISK_LEVELS, 0)
    topic_days: Counter[str] = Counter()
    model_requests: Counter[str] = Counter()
    for row in rows:
        if row["status"] == "ok" and row["risk"] in risk_days:
            risk_days[row["risk"]] += 1
        topic_days.update(set(row["topics"] or []))
        for entry in _stats_of(row).get("models") or []:
            if isinstance(entry, dict) and entry.get("model"):
                model_requests[str(entry["model"])] += int(_number(entry.get("requests")))

    def _top(counter: Counter[str], limit: int) -> list[tuple[str, int]]:
        return sorted(counter.items(), key=lambda item: (-item[1], item[0]))[:limit]

    return {
        "active_days": int(spend.get("active_days") or 0),
        "cost_usd": round(_number(spend.get("cost_usd")), 6),
        "requests": int(spend.get("requests") or 0),
        "portrayed_days": len(rows),
        "risk_days": risk_days,
        "topics": [{"topic": t, "days": n} for t, n in _top(topic_days, TOP_TOPICS)],
        "models": [{"model": m, "requests": n} for m, n in _top(model_requests, TOP_MODELS)],
    }


async def _read_period(conn: Any, user_id: str, start: date, end: date) -> tuple[list[Any], Any]:
    rows = await conn.fetch(_PORTRAITS_SQL, user_id, start, end)
    spend = await conn.fetchrow(_SPEND_SQL, user_id, start.isoformat(), end.isoformat())
    return list(rows), spend


async def month_view(conn: Any, user_id: str, today: date) -> dict[str, Any]:
    """The past month of *user_id* as the admin route returns it."""
    start, end = period(today)
    rows, spend = await _read_period(conn, user_id, start, end)
    stored = await conn.fetchrow(_SUMMARY_SQL, user_id)
    summary = dict(stored) if stored else None
    newer = 0
    if summary is not None:
        newer = sum(
            1
            for row in rows
            if row["generated_at"] is not None and row["generated_at"] > summary["generated_at"]
        )
    return {
        "period_start": start,
        "period_end": end,
        "stats": period_stats(rows, spend),
        "summary": summary,
        "newer_days": newer,
    }


def _day_header(row: Any) -> str:
    stats = _stats_of(row)
    parts = [f"### {row['day'].isoformat()}"]
    if row["status"] == "ok":
        parts.append(f"risk: {row['risk'] or 'none'}")
    elif row["status"] == "no_content":
        parts.append("stats only (no stored prompts)")
    else:
        parts.append("analysis failed (stats only)")
    parts.append(f"{int(_number(stats.get('requests')))} requests")
    parts.append(f"${_number(stats.get('cost_usd')):.2f}")
    tokens = int(_number(stats.get("prompt_tokens")) + _number(stats.get("completion_tokens")))
    if tokens:
        parts.append(f"{tokens} tokens")
    if stats.get("active_hours"):
        parts.append(f"{int(_number(stats['active_hours']))}h active")
    return " · ".join(parts)


def _day_details(row: Any) -> list[str]:
    lines = []
    if row["topics"]:
        lines.append("Topics: " + ", ".join(row["topics"]))
    if row["concerns"]:
        lines.append(f"Concerns: {row['concerns']}")
    return lines


def build_content(start: date, end: date, stats: dict[str, Any], rows: list[Any]) -> str:
    """The user message for the analysis model: the period's numbers and daily portraits."""
    latest = next((r for r in reversed(rows) if r["status"] == "ok" and r["portrait"]), None)
    activity = {k: stats[k] for k in ("active_days", "cost_usd", "requests")}
    head = [
        f"Period (UTC): {start.isoformat()} to {end.isoformat()} ({PERIOD_DAYS} days)",
        f"Activity on every day of the period (JSON): {json.dumps(activity)}",
        f"Days with a portrait: {len(rows)}",
        f"Latest portrait ({latest['day'].isoformat()}): {latest['portrait']}"
        if latest
        else "Latest portrait: none",
        "Current labels: "
        + (", ".join(latest["labels"]) if latest and latest["labels"] else "none"),
        "",
        "Daily portraits, oldest first:",
    ]
    blocks = []
    for row in rows:
        summary = (row["summary"] or "").strip()
        if len(summary) > MAX_DAY_SUMMARY_CHARS:
            summary = summary[:MAX_DAY_SUMMARY_CHARS].rstrip() + " …"
        blocks.append([_day_header(row), *_day_details(row), summary])

    def _text() -> str:
        body = ["\n".join(line for line in block if line) for block in blocks]
        return "\n".join(head) + "\n\n" + "\n\n".join(body)

    # Too long: leave out the oldest days' summaries first; their headers stay.
    for block in blocks:
        if len(_text()) <= MAX_CONTENT_CHARS:
            break
        if block[-1]:
            block[-1] = "(summary left out for length)"
    return _text()[:MAX_CONTENT_CHARS]


def parse_summary(text: str) -> dict[str, Any]:
    """The model's JSON answer, validated and bounded; ValueError when unusable."""
    data = up.json_object(text)
    overview = data.get("overview")
    if not isinstance(overview, str) or not overview.strip():
        raise ValueError("the analysis model's answer has no overview")
    summary = data.get("summary")
    if isinstance(summary, list):
        summary = "\n".join(f"- {item}" for item in summary if isinstance(item, str))
    risk = str(data.get("risk") or "none").strip().lower()
    concerns = data.get("concerns")
    return {
        "overview": overview.strip()[:2_000],
        "summary": summary.strip()[:6_000]
        if isinstance(summary, str) and summary.strip()
        else None,
        "risk": risk if risk in up.RISK_LEVELS else "none",
        "concerns": concerns.strip()[:1_000]
        if isinstance(concerns, str) and concerns.strip()
        else None,
    }


async def prepare_summary(conn: Any, user_id: str, today: date) -> SummaryRequest:
    """Read what a summary of the month ending *today* needs.

    Raises :class:`~serving.admin.user_portraits.PortraitsUnavailable` without
    an analysis API key, and :class:`NothingToSummarize` when no portrait of
    the period has content. Neither sends anything to the model.
    """
    config = await up.load_config(conn)
    api_key, model = await up._analysis_provider(conn, config)
    if not api_key:
        raise up.PortraitsUnavailable(
            "No analysis API key: set one in Admin → Settings → Usage Insights."
        )
    start, end = period(today)
    rows, spend = await _read_period(conn, user_id, start, end)
    if not any(row["status"] == "ok" for row in rows):
        raise NothingToSummarize(
            f"No portrait with content in the past {PERIOD_DAYS} days to summarize."
        )
    content = build_content(start, end, period_stats(rows, spend), rows)
    return SummaryRequest(
        user_id=user_id,
        period_start=start,
        period_end=end,
        days=len(rows),
        content=content,
        api_key=api_key,
        model=model,
    )


async def write_summary(pool: Any, request: SummaryRequest, *, generated_by: str) -> None:
    """Ask the analysis model for the summary and store it as the account's.

    A failed call raises the analysis call's ``HTTPException``, and an
    unusable answer ``ValueError``; the earlier summary is then kept.
    """
    from serving.servers.routers.admin.usage_insights import (
        _ANALYSIS_TIMEOUT_SEC,
        _call_analysis_model,
    )

    text = await _call_analysis_model(
        request.api_key,
        request.model,
        request.content,
        system_prompt=SYSTEM_PROMPT,
        max_tokens=MAX_OUTPUT_TOKENS,
        timeout_sec=_ANALYSIS_TIMEOUT_SEC,
        user_agent="hybridinference-user-portraits/1.0",
    )
    result = parse_summary(text)
    async with pool.acquire() as conn:
        await conn.execute(
            _UPSERT_SQL,
            request.user_id,
            request.period_start,
            request.period_end,
            request.days,
            result["overview"],
            result["summary"],
            result["risk"],
            result["concerns"],
            request.model,
            generated_by,
        )
