"""The daily alert report: one card a day about what the alerting did.

Once a day, at ``daily_report.hour_utc``, one replica reads alert history
(:mod:`serving.observability.alert_history`) for the time since the last
report and sends one card (alert type ``daily_alert_report``) to the
configured Slack or WeCom channel:

* **Held for this report**, per category (``client_error``, ``concurrency``,
  ``credential``; see :mod:`serving.observability.report_only`): each alert
  key that was held instead of paged, with its incidents, how many firings
  were held, and when it was first and last seen.
* **Other alerts**: every other alert type that fired, with its incidents,
  how many firings were paged, and how many a mute, a snooze or a policy held
  back (cooldown repeats are not counted).

The card goes out even when nothing happened, so a quiet day reads as quiet
rather than as a broken report.

**Each window is reported once.** A run holds an advisory lock, so replicas
take turns, and starts where the last delivered report ended: a
``daily_alert_report.sent`` audit row (actor ``system``) records the window it
covered. A run that finds a report sent less than :data:`MIN_INTERVAL` ago
does nothing. A card the channel did not take is not recorded, so the next
day's report covers both days; a muted ``daily_alert_report`` type is recorded
as handled, without a card. Nothing older than :data:`MAX_CATCH_UP` is read.

Alert history is best effort, and so is this report: a record lost to a crash
or a full buffer is missing from it. It reads only this deployment's history
for this process's target environment, and nothing while history is off or no
alert channel is configured.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from serving.audit import AuditActor, AuditTarget, audit_columns
from serving.observability.alert_config import DailyReport
from serving.observability.alerts import AlertSeverity, alert_on_transition, configured_sink
from serving.observability.report_only import DECISION_REASONS
from serving.storage.audit_schema import insert_audit_row
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    import asyncpg

logger = get_logger(__name__)

#: The alert type, registered in :mod:`serving.observability.alert_types`.
ALERT_TYPE = "daily_alert_report"
TITLE = "Daily alert report"
SENT_ACTION = "daily_alert_report.sent"

#: The minute past ``hour_utc`` the report runs, clear of the hourly jobs
#: (the rollups on multiples of five, the admin-activity monitor at 7).
RUN_MINUTE = 23
#: What a run covers when no report was ever sent.
FIRST_WINDOW = timedelta(days=1)
#: A run this soon after the last report does nothing: another replica, or a
#: restart, already sent today's.
MIN_INTERVAL = timedelta(hours=20)
#: The furthest back a run reads, matching the history read API's longest query.
MAX_CATCH_UP = timedelta(days=7)
#: Lines listed per section; the rest are counted.
MAX_LISTED = 10

#: Decisions that are repeats of a firing already counted, not something held
#: back: a cooldown or a send already in flight for the same key.
_REPEAT_REASONS = ("cooldown", "in_flight")

_LOCK_KEY = "hashtextextended('hybridinference:daily-alert-report', 0)"
_LOCK_SQL = f"SELECT pg_try_advisory_lock({_LOCK_KEY})"
_UNLOCK_SQL = f"SELECT pg_advisory_unlock({_LOCK_KEY})"

_WATERMARK_SQL = """
    SELECT max((details->>'through')::timestamptz)
    FROM admin_audit_log
    WHERE action = 'daily_alert_report.sent'
      AND target_type = 'alert_type'
      AND target_id = 'daily_alert_report'
"""

#: Firings held for the report, per reason and key. A held firing is either
#: its episode's first decision for that reason (one ``notification_decision``)
#: or part of a 30-second ``suppression_summary`` bucket carrying a count.
_HELD_SQL = """
    SELECT decision_reason AS reason, alert_type, alert_key,
           SUM(COALESCE(count, 1))::bigint AS held,
           COUNT(DISTINCT episode_id) AS incidents,
           MIN(COALESCE(bucket_start, occurred_at)) AS first_at,
           MAX(occurred_at) AS last_at
    FROM alert_history_events
    WHERE deployment_id = $1 AND target_environment = $2
      AND occurred_at > $3 AND occurred_at <= $4
      AND kind IN ('notification_decision', 'suppression_summary')
      AND decision_reason = ANY($5::text[])
    GROUP BY decision_reason, alert_type, alert_key
    ORDER BY held DESC, alert_key
"""

#: Every other alert type: incidents opened (not counting those whose firings
#: were held for the report: they are listed above), firings paged, firings a
#: delivery failed for, and firings held back by anything but a repeat or the
#: report.
_OTHERS_SQL = """
    WITH held AS (
        SELECT COALESCE(array_agg(DISTINCT episode_id), '{}') AS episodes
        FROM alert_history_events
        WHERE deployment_id = $1 AND target_environment = $2
          AND occurred_at > $3 AND occurred_at <= $4
          AND decision_reason = ANY($6::text[]) AND episode_id IS NOT NULL
    )
    SELECT e.alert_type,
           COUNT(DISTINCT e.episode_id) FILTER (
               WHERE e.kind = 'condition_triggered' AND NOT e.episode_id = ANY(held.episodes)
           ) AS incidents,
           COUNT(*) FILTER (
               WHERE e.kind = 'delivery_result' AND e.outcome = 'accepted'
                 AND e.facts->>'notification' = 'firing'
           ) AS paged,
           COUNT(*) FILTER (
               WHERE e.kind = 'delivery_result' AND e.outcome <> 'accepted'
                 AND e.facts->>'notification' = 'firing'
           ) AS failed,
           COALESCE(SUM(COALESCE(e.count, 1)) FILTER (
               WHERE e.kind IN ('notification_decision', 'suppression_summary')
                 AND (e.kind = 'suppression_summary' OR e.facts->>'notification' = 'firing')
                 AND e.decision_reason <> ALL($5::text[])
           ), 0)::bigint AS held_back
    FROM alert_history_events e CROSS JOIN held
    WHERE e.deployment_id = $1 AND e.target_environment = $2
      AND e.occurred_at > $3 AND e.occurred_at <= $4
      AND e.origin <> 'test'
      AND e.alert_type IS NOT NULL AND e.alert_type <> 'daily_alert_report'
    GROUP BY e.alert_type
"""


# --- the card ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class HeldLine:
    """One alert key held for the report."""

    category: str
    alert_type: str
    alert_key: str
    held: int
    incidents: int
    first_at: datetime | None
    last_at: datetime | None


@dataclass(frozen=True, slots=True)
class OtherLine:
    """One other alert type's activity."""

    alert_type: str
    incidents: int
    paged: int
    failed: int
    held_back: int


def _moment(at: datetime | None) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC") if at is not None else "?"


def _plural(count: int, one: str, many: str | None = None) -> str:
    return f"{count} {one if count == 1 else (many or one + 's')}"


def _held_text(line: HeldLine) -> str:
    counts = _plural(line.held, "firing")
    if line.incidents:
        counts = f"{_plural(line.incidents, 'incident')}, {counts}"
    text = f"{line.alert_key}: {counts}"
    if line.first_at is not None and line.last_at is not None:
        first, last = _moment(line.first_at), _moment(line.last_at)
        text += f", at {first}" if first == last else f", {first} to {last}"
    return text


def _other_text(line: OtherLine) -> str:
    counts = [_plural(line.incidents, "incident"), f"{line.paged} paged"]
    if line.failed:
        counts.append(f"{line.failed} not delivered")
    if line.held_back:
        counts.append(f"{line.held_back} not paged (muted, snoozed or held back)")
    return f"{line.alert_type}: {', '.join(counts)}"


def held_lines(rows: Iterable[Mapping[str, Any]]) -> list[HeldLine]:
    """The held rows as lines, with each reason mapped back to its category."""
    by_reason = {reason: category for category, reason in DECISION_REASONS.items()}
    lines = []
    for row in rows:
        category = by_reason.get(row["reason"])
        if category is None:
            continue
        lines.append(
            HeldLine(
                category=category,
                alert_type=str(row["alert_type"] or "unknown"),
                alert_key=str(row["alert_key"] or row["alert_type"] or "unknown"),
                held=int(row["held"] or 0),
                incidents=int(row["incidents"] or 0),
                first_at=row["first_at"],
                last_at=row["last_at"],
            )
        )
    return lines


def other_lines(rows: Iterable[Mapping[str, Any]]) -> list[OtherLine]:
    """The other alert types that did anything, the most paged first."""
    lines = [
        OtherLine(
            alert_type=str(row["alert_type"]),
            incidents=int(row["incidents"] or 0),
            paged=int(row["paged"] or 0),
            failed=int(row["failed"] or 0),
            held_back=int(row["held_back"] or 0),
        )
        for row in rows
    ]
    lines = [
        line for line in lines if line.incidents or line.paged or line.failed or line.held_back
    ]
    return sorted(lines, key=lambda line: (-line.paged, -line.incidents, line.alert_type))


def card(
    held: list[HeldLine],
    others: list[OtherLine],
    *,
    since: datetime,
    until: datetime,
    categories: Iterable[str],
) -> dict[str, str]:
    """The alert context: the window, each held category, then the other alert types."""
    context = {"window": f"{_moment(since)} to {_moment(until)}"}
    for category in sorted(set(categories) | {line.category for line in held}):
        lines = [line for line in held if line.category == category]
        total = sum(line.held for line in lines)
        context[f"{category} (held)"] = (
            f"{_plural(total, 'firing')} held across {_plural(len(lines), 'alert')}"
            if lines
            else "nothing held"
        )
        for index, line in enumerate(lines[:MAX_LISTED], 1):
            context[f"{category} {index}"] = _held_text(line)
        if len(lines) > MAX_LISTED:
            context[f"{category} more"] = (
                f"{len(lines) - MAX_LISTED} more: see /admin/alert-history/events"
            )
    context["other alerts"] = (
        f"{_plural(len(others), 'type')}, {sum(line.paged for line in others)} paged"
        if others
        else "none"
    )
    for index, line in enumerate(others[:MAX_LISTED], 1):
        context[f"other {index}"] = _other_text(line)
    if len(others) > MAX_LISTED:
        context["other more"] = f"{len(others) - MAX_LISTED} more: see /admin/alert-history/events"
    context["note"] = "from alert history, which is best effort: a lost record is missing here"
    return context


# --- the run -------------------------------------------------------------------


async def _type_muted() -> bool:
    """Whether an administrator muted the report; fails open, like the sink's own check."""
    try:
        from serving.observability.alert_mutes import is_alert_type_muted

        return await is_alert_type_muted(ALERT_TYPE)
    except Exception:
        logger.debug("daily_alert_report: mute check failed; sending", exc_info=True)
        return False


async def _send(stamp: str, context: dict[str, str]) -> bool:
    """Post the card, then close its incident without a word: a report never recovers."""
    sent = False
    for breached in (True, False):
        result = await alert_on_transition(
            key=f"daily_alert_report:{stamp}",
            breached=breached,
            severity=AlertSeverity.INFO,
            title=TITLE,
            context=lambda: context,
            cooldown_sec=0,
            kind="state",
            announce_resolution=False,
        )
        if breached:
            sent = result
    return sent


async def _record(
    conn: asyncpg.Connection,
    *,
    since: datetime,
    until: datetime,
    held: int,
    others: int,
    delivered: bool,
) -> None:
    """Write the audit row that says a report covered through ``until``."""
    details: dict[str, Any] = {
        "alert_type": ALERT_TYPE,
        "since": since.isoformat(),
        "through": until.isoformat(),
        "held": held,
        "other_types": others,
        "delivered": delivered,
    }
    if not delivered:
        details["reason"] = "muted"
    await insert_audit_row(
        conn,
        columns=audit_columns(
            actor=AuditActor.system(),
            target=AuditTarget("alert_type", ALERT_TYPE),
        ),
        action=SENT_ACTION,
        details=details,
        success=True,
    )


def _history_scope() -> tuple[str, str] | None:
    """This process's history deployment and target environment, or None when history is off."""
    from serving.observability.alert_history import runtime as history_runtime

    runtime = history_runtime.get_runtime()
    if runtime is None or not runtime.enabled:
        return None
    return runtime.identity.deployment_id, runtime.identity.target_environment


async def run_report(
    pool: Any, config: DailyReport | None = None, *, now: datetime | None = None
) -> dict[str, int] | None:
    """Send the report for the time since the last one; return what it counted.

    ``None`` when another replica holds the lock or a report went out less than
    :data:`MIN_INTERVAL` ago; ``{}`` when the report is off, no alert channel
    is configured or alert history is off. Raises what the database raises;
    :func:`report_job` is the scheduler's wrapper that never does.
    """
    config = config or DailyReport()
    if not config.enabled or configured_sink() is None:
        return {}
    scope = _history_scope()
    if scope is None:
        return {}
    deployment_id, environment = scope
    async with pool.acquire() as conn:
        if not await conn.fetchval(_LOCK_SQL):
            return None
        try:
            until = now or await conn.fetchval("SELECT now()")
            last = await conn.fetchval(_WATERMARK_SQL)
            if last is not None and until - last < MIN_INTERVAL:
                return None
            since = max(last or until - FIRST_WINDOW, until - MAX_CATCH_UP)
            reasons = list(DECISION_REASONS.values())
            held = held_lines(
                await conn.fetch(_HELD_SQL, deployment_id, environment, since, until, reasons)
            )
            others = other_lines(
                await conn.fetch(
                    _OTHERS_SQL,
                    deployment_id,
                    environment,
                    since,
                    until,
                    [*reasons, *_REPEAT_REASONS],
                    reasons,
                )
            )
            counts = {"held": sum(line.held for line in held), "other_types": len(others)}
            if await _type_muted():
                await _record(
                    conn,
                    since=since,
                    until=until,
                    held=counts["held"],
                    others=len(others),
                    delivered=False,
                )
                return counts
            context = card(held, others, since=since, until=until, categories=config.report_only)
            if not await _send(until.isoformat(), context):
                logger.warning(
                    "daily_alert_report: card not delivered; the next report covers this window"
                )
                return {}
            await _record(
                conn,
                since=since,
                until=until,
                held=counts["held"],
                others=len(others),
                delivered=True,
            )
            return counts
        finally:
            # The connection goes back to the pool: the lock must not go with it.
            await conn.execute(_UNLOCK_SQL)


async def report_job(pool: Any, config: DailyReport | None = None) -> None:
    """The scheduled run, for the scheduler: never raises."""
    started_at = time.monotonic()
    outcome = "error"
    counts: dict[str, int] | None = None
    try:
        counts = await run_report(pool, config)
        outcome = "skipped" if counts is None else "ok"
    except Exception:
        logger.exception("daily_alert_report failed")
    finally:
        logger.info(
            "daily_alert_report: outcome=%s counts=%s duration_ms=%d",
            outcome,
            counts or {},
            int((time.monotonic() - started_at) * 1000),
            extra={"event": "daily_alert_report", "outcome": outcome},
        )


def load_config() -> DailyReport:
    """The ``daily_report`` section of the alert rules in force; defaults when unreadable."""
    try:
        from serving.config.documents import get as get_document
        from serving.observability.alert_config import alert_config_from_data

        return alert_config_from_data(get_document("alerts")).daily_report
    except Exception:
        logger.warning("daily_alert_report: alert rules unreadable; using defaults", exc_info=True)
        return DailyReport()


def register_report_job(scheduler: Any, pool: Any, config: DailyReport | None = None) -> None:
    """Register the report on the running AsyncIOScheduler, daily at ``hour_utc``."""
    from apscheduler.triggers.cron import CronTrigger

    config = config or load_config()
    if not config.enabled:
        logger.info("daily_alert_report: off (alert rules set daily_report.enabled: false)")
        return
    scheduler.add_job(
        report_job,
        trigger=CronTrigger(hour=config.hour_utc, minute=RUN_MINUTE, timezone=UTC),
        args=[pool, config],
        id="daily_alert_report",
        replace_existing=True,
        # A running process that reaches the hour late (its event loop held up)
        # still sends the day's report; MIN_INTERVAL keeps it to one. The jobs are
        # kept in memory, so a process that was down at the hour sends none
        # and the next day's report covers both days.
        misfire_grace_time=6 * 3600,
        coalesce=True,
        max_instances=1,
    )
