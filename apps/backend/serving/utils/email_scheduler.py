"""APScheduler-backed broadcast email scheduler."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger

from serving.utils.email import deliver_email
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import asyncpg

logger = get_logger(__name__)

_scheduler: AsyncIOScheduler | None = None
_db_pool: asyncpg.Pool | None = None
_background_tasks: set[asyncio.Task] = set()
#: Whether :func:`pause_jobs` paused the scheduler.
_paused = False

BATCH_SIZE = 50
BATCH_DELAY_SECONDS = 1.0
#: Waits before each new try of a sending broadcast's database work. Its mail
#: is already out, so a dropped connection should not end the send.
DB_RETRY_DELAYS_SECONDS = (1.0, 5.0)


def _spawn_background(coro) -> None:
    """Create an asyncio task and hold a reference until done."""
    from serving.observability.detached_tasks import track

    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    track(task, name="broadcast")


def start_scheduler(db_pool: asyncpg.Pool) -> None:
    """Start APScheduler and store the DB pool for use by scheduled jobs."""
    global _scheduler, _db_pool
    _db_pool = db_pool
    # All scheduled_at timestamps are stored as TIMESTAMPTZ and rehydrated
    # with tz=UTC; pin the scheduler to UTC so DateTrigger interprets them
    # consistently regardless of the host's local timezone.
    _scheduler = AsyncIOScheduler(timezone=UTC)
    _scheduler.start()
    logger.info("Broadcast email scheduler started")


def stop_scheduler() -> None:
    """Shut down APScheduler gracefully."""
    global _scheduler, _paused
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
        logger.info("Broadcast email scheduler stopped")
    _scheduler = None
    _paused = False


def pause_jobs() -> None:
    """Run no scheduled job in this process until :func:`resume_jobs`.

    The jobs on this scheduler alert on and roll up the whole deployment, so
    while another process runs them (a release handoff), this one must not
    send the same alerts. A job already running goes on to its end
    (:func:`running_jobs` counts it).
    """
    global _paused
    if _scheduler is not None and _scheduler.running and not _paused:
        _scheduler.pause()
        _paused = True
        logger.info("Scheduled jobs paused in this process")


def resume_jobs() -> None:
    """Run scheduled jobs again after :func:`pause_jobs`.

    Another process may have taken broadcasts meanwhile, so the scheduled ones
    are looked up again, and a due one is sent now (its claim makes sure only
    one process sends it).
    """
    global _paused
    if _scheduler is None or not _paused:
        return
    _paused = False
    _scheduler.resume()
    logger.info("Scheduled jobs resumed in this process")
    if _db_pool is not None:
        _spawn_background(rehydrate_scheduled_broadcasts())


def running_jobs() -> int:
    """Scheduled jobs and broadcasts running in this process now."""
    count = sum(1 for task in _background_tasks if not task.done())
    scheduler = _scheduler
    if scheduler is not None:
        for executor in (getattr(scheduler, "_executors", None) or {}).values():
            pending = getattr(executor, "_pending_futures", None) or ()
            count += sum(1 for future in pending if not future.done())
    return count


def get_scheduler() -> AsyncIOScheduler | None:
    """Return the live AsyncIOScheduler, or None if not started.

    Allows other modules (e.g., provider-stats rollup) to register additional
    jobs on the same scheduler.
    """
    return _scheduler


async def rehydrate_scheduled_broadcasts() -> None:
    """Re-register scheduled broadcasts into APScheduler on startup (restart recovery)."""
    if not _db_pool:
        return
    now = datetime.now(UTC)
    async with _db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, scheduled_at FROM email_broadcasts WHERE status = 'scheduled'"
        )
    for row in rows:
        broadcast_id = row["id"]
        run_at = row["scheduled_at"]
        if run_at is None or run_at <= now:
            logger.info(f"Rehydrating missed broadcast {broadcast_id} — firing immediately")
            _spawn_background(execute_broadcast(broadcast_id))
        else:
            _add_scheduler_job(broadcast_id, run_at)
            logger.info(f"Rehydrated scheduled broadcast {broadcast_id} for {run_at}")


def schedule_broadcast(broadcast_id: str, run_at: datetime | None) -> None:
    """Schedule a broadcast. If run_at is None, fire immediately as a background task."""
    if run_at is None:
        _spawn_background(execute_broadcast(broadcast_id))
    else:
        _add_scheduler_job(broadcast_id, run_at)


def cancel_broadcast_job(broadcast_id: str) -> None:
    """Remove a scheduled APScheduler job, no-op if the job is unknown.

    The job may not exist locally because a different replica owns it, or
    because it has already fired.
    """
    if not _scheduler:
        return
    try:
        _scheduler.remove_job(broadcast_id)
    except JobLookupError:
        logger.debug(f"cancel_broadcast_job: no APScheduler job for {broadcast_id}")


def _add_scheduler_job(broadcast_id: str, run_at: datetime) -> None:
    if not _scheduler:
        raise RuntimeError("Scheduler not started")
    _scheduler.add_job(
        _run_broadcast,
        trigger=DateTrigger(run_date=run_at),
        id=broadcast_id,
        args=[broadcast_id],
        replace_existing=True,
        # A late broadcast is still sent, however late: by default APScheduler
        # drops a job one second overdue, which a time just passed or a busy
        # event loop reaches, and nothing would send it until a restart.
        misfire_grace_time=None,
    )


async def _run_broadcast(broadcast_id: str) -> None:
    """Coroutine job run by AsyncIOExecutor ON the event loop.

    Must be a coroutine: AsyncIOExecutor runs plain (non-coroutine) job funcs in
    a thread-pool worker thread, where asyncio.create_task would raise
    RuntimeError (no running loop). An async job runs as its own task on the
    loop, and execute_broadcast already claims atomically and offloads SMTP.
    """
    await execute_broadcast(broadcast_id)


async def _with_retries(operation: Callable[[asyncpg.Connection], Awaitable[Any]]) -> Any:
    """Run *operation* on a pooled connection, trying again after a database error.

    For work that is safe to repeat: every caller sets rows to fixed values or
    only reads.
    """
    assert _db_pool is not None
    for delay in DB_RETRY_DELAYS_SECONDS:
        try:
            async with _db_pool.acquire() as conn:
                return await operation(conn)
        except Exception as exc:
            logger.warning(f"Broadcast database work failed, trying again in {delay}s: {exc}")
            await asyncio.sleep(delay)
    async with _db_pool.acquire() as conn:
        return await operation(conn)


async def _finish(broadcast_id: str, status: str) -> None:
    """End a sending broadcast as *status*; one cancelled meanwhile stays cancelled."""
    await _with_retries(
        lambda conn: conn.execute(
            "UPDATE email_broadcasts SET status = $1, sent_at = NOW() "
            "WHERE id = $2 AND status = 'sending'",
            status,
            broadcast_id,
        )
    )


async def execute_broadcast(broadcast_id: str) -> None:
    """Send emails for a broadcast using a pre-snapshotted recipient list.

    Atomically claims the broadcast via UPDATE...RETURNING so concurrent replicas
    cannot double-send. SMTP I/O is dispatched to a thread pool so it doesn't
    block the event loop.

    The status is read again before each batch, and a broadcast cancelled while
    it sends stops there. One that an error interrupts ends as ``failed``, its
    unsent recipients still ``pending``. A process killed while sending leaves
    ``sending``, which nothing resumes: another process may be the sender, and
    the interrupted batch may be out already. An administrator cancels it.
    """
    if not _db_pool:
        logger.error(f"Cannot execute broadcast {broadcast_id}: no DB pool")
        return

    # Atomically claim — only one replica wins, even on rehydration races.
    async with _db_pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE email_broadcasts
            SET status = 'sending'
            WHERE id = $1 AND status = 'scheduled'
            RETURNING id, subject, body_html, body_text
            """,
            broadcast_id,
        )

    if not row:
        logger.info(
            f"Broadcast {broadcast_id} not in 'scheduled' state — already claimed or not found"
        )
        return

    try:
        await _send_claimed(broadcast_id, row["subject"], row["body_html"], row["body_text"])
    except Exception:
        logger.exception(
            f"Broadcast {broadcast_id} stopped by an error; its pending recipients were not "
            "recorded as sent"
        )
        await _finish(broadcast_id, "failed")


async def _send_claimed(broadcast_id: str, subject: str, body_html: str, body_text: str) -> None:
    """Send a broadcast this process has claimed, batch by batch, and record its end."""
    # Recipients were snapshotted at create time.
    recipients = await _with_retries(
        lambda conn: conn.fetch(
            """
            SELECT user_id, email FROM email_broadcast_recipients
            WHERE broadcast_id = $1 AND status = 'pending'
            ORDER BY id
            """,
            broadcast_id,
        )
    )

    sent_count = 0
    failed_count = 0

    for i in range(0, len(recipients), BATCH_SIZE):
        status = await _with_retries(
            lambda conn: conn.fetchval(
                "SELECT status FROM email_broadcasts WHERE id = $1", broadcast_id
            )
        )
        if status != "sending":
            logger.info(
                f"Broadcast {broadcast_id} is {status}: stopped after {sent_count} sent, "
                f"{failed_count} failed"
            )
            return
        batch = recipients[i : i + BATCH_SIZE]

        # Delivery is sync; offload to a thread so it doesn't block the event loop.
        sent_user_ids: list[str] = []
        # (user_id, error_message) pairs so we can persist real diagnostics.
        failed_results: list[tuple[str, str]] = []
        for recipient in batch:
            user_id = recipient["user_id"]
            email = recipient["email"]
            error_msg: str | None = None
            try:
                delivery = await asyncio.to_thread(
                    deliver_email, email, subject, body_html, body_text
                )
                ok = delivery.sent
                if not ok:
                    error_msg = (delivery.reason or "The message was not sent.")[:500]
            except Exception as exc:
                ok = False
                error_msg = f"{type(exc).__name__}: {exc}"[:500]
                logger.warning(f"deliver_email raised for {email}: {exc}")
            if ok:
                sent_user_ids.append(user_id)
            else:
                failed_results.append((user_id, error_msg or "unknown error"))

        await _record_batch(broadcast_id, sent_user_ids, failed_results)
        sent_count += len(sent_user_ids)
        failed_count += len(failed_results)

        if i + BATCH_SIZE < len(recipients):
            await asyncio.sleep(BATCH_DELAY_SECONDS)

    final_status = "failed" if sent_count == 0 and failed_count > 0 else "sent"
    await _finish(broadcast_id, final_status)

    logger.info(
        f"Broadcast {broadcast_id} complete: {sent_count} sent, {failed_count} failed, "
        f"status={final_status}"
    )


async def _record_batch(
    broadcast_id: str, sent_user_ids: list[str], failed_results: list[tuple[str, str]]
) -> None:
    """Record what became of one batch, on one connection."""

    async def record(conn: asyncpg.Connection) -> None:
        if sent_user_ids:
            await conn.execute(
                """
                UPDATE email_broadcast_recipients
                SET status = 'sent', sent_at = NOW()
                WHERE broadcast_id = $1 AND user_id = ANY($2::text[])
                """,
                broadcast_id,
                sent_user_ids,
            )
        if failed_results:
            # Single-statement bulk update with per-user error messages, joined
            # via UNNEST so we don't N round-trip the DB per failed recipient.
            await conn.execute(
                """
                UPDATE email_broadcast_recipients AS r
                SET status = 'failed', error = u.err
                FROM UNNEST($2::text[], $3::text[]) AS u(uid, err)
                WHERE r.broadcast_id = $1 AND r.user_id = u.uid
                """,
                broadcast_id,
                [uid for uid, _ in failed_results],
                [err for _, err in failed_results],
            )

    await _with_retries(record)
