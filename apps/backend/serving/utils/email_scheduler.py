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

#: Whether a retry of broadcast ``b`` may mail recipient ``r``: the account
#: still exists with an address, other than one the provider reported as
#: undeliverable, and is active or in a status the broadcast was addressed to.
#: One deleted or suspended since is not mailed.
RETRY_ACCOUNT_SQL = """EXISTS (
    SELECT 1 FROM users AS u
    WHERE u.id = r.user_id AND btrim(COALESCE(u.email, '')) <> ''
      AND (u.status = 'active' OR u.status = ANY(b.target_statuses))
      AND NOT (r.address_invalid AND u.email = r.email)
)"""
#: Why a recipient a retry was scheduled for is not mailed after all.
RETRY_SKIPPED = "Not retried: the account has been deleted or suspended, or has no address."


def _state_column(attempt: int) -> str:
    """Where a send is ``scheduled``, then ``sending``: the status, or a retry's own state.

    During a retry the status stays the one the broadcast ended in. A release
    that knows of no retries would send a ``scheduled`` broadcast to everyone
    still ``pending``, and go on with a ``sending`` one.
    """
    return "retry_state" if attempt else "status"


def _job_id(broadcast_id: str, attempt: int) -> str:
    return f"{broadcast_id}:{attempt}" if attempt else broadcast_id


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
            "SELECT id, scheduled_at, attempt FROM email_broadcasts "
            "WHERE status = 'scheduled' OR retry_state = 'scheduled'"
        )
    for row in rows:
        broadcast_id = row["id"]
        run_at = row["scheduled_at"]
        attempt = row["attempt"]
        if run_at is None or run_at <= now:
            logger.info(f"Rehydrating missed broadcast {broadcast_id} — firing immediately")
            _spawn_background(execute_broadcast(broadcast_id, attempt))
        else:
            _add_scheduler_job(broadcast_id, run_at, attempt)
            logger.info(f"Rehydrated scheduled broadcast {broadcast_id} for {run_at}")


def schedule_broadcast(broadcast_id: str, run_at: datetime | None, attempt: int = 0) -> None:
    """Schedule a broadcast. If run_at is None, fire immediately as a background task.

    *attempt* is the send this is for: 0 the first, then one more per retry.
    """
    if run_at is None:
        _spawn_background(execute_broadcast(broadcast_id, attempt))
    else:
        _add_scheduler_job(broadcast_id, run_at, attempt)


def cancel_broadcast_job(broadcast_id: str, attempt: int = 0) -> None:
    """Remove a scheduled APScheduler job, no-op if the job is unknown.

    The job may not exist locally because a different replica owns it, or
    because it has already fired.
    """
    if not _scheduler:
        return
    try:
        _scheduler.remove_job(_job_id(broadcast_id, attempt))
    except JobLookupError:
        logger.debug(f"cancel_broadcast_job: no APScheduler job for {broadcast_id}")


def _add_scheduler_job(broadcast_id: str, run_at: datetime, attempt: int = 0) -> None:
    if not _scheduler:
        raise RuntimeError("Scheduler not started")
    _scheduler.add_job(
        _run_broadcast,
        trigger=DateTrigger(run_date=run_at),
        id=_job_id(broadcast_id, attempt),
        args=[broadcast_id, attempt],
        replace_existing=True,
        # A late broadcast is still sent, however late: by default APScheduler
        # drops a job one second overdue, which a time just passed or a busy
        # event loop reaches, and nothing would send it until a restart.
        misfire_grace_time=None,
    )


async def _run_broadcast(broadcast_id: str, attempt: int = 0) -> None:
    """Coroutine job run by AsyncIOExecutor ON the event loop.

    Must be a coroutine: AsyncIOExecutor runs plain (non-coroutine) job funcs in
    a thread-pool worker thread, where asyncio.create_task would raise
    RuntimeError (no running loop). An async job runs as its own task on the
    loop, and execute_broadcast already claims atomically and offloads SMTP.
    """
    await execute_broadcast(broadcast_id, attempt)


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


async def _finish(broadcast_id: str, attempt: int, status: str) -> None:
    """End a sending broadcast as *status*; one cancelled meanwhile stays cancelled.

    A retry ends in the status the broadcast had, unless that was ``failed``
    and someone has got it now.
    """
    if attempt:
        await _with_retries(
            lambda conn: conn.execute(
                """
                UPDATE email_broadcasts AS b
                SET retry_state = NULL, sent_at = NOW(),
                    status = CASE WHEN b.status = 'failed' AND EXISTS (
                        SELECT 1 FROM email_broadcast_recipients AS r
                        WHERE r.broadcast_id = b.id AND r.status = 'sent'
                    ) THEN 'sent' ELSE b.status END
                WHERE b.id = $1 AND b.attempt = $2 AND b.retry_state = 'sending'
                """,
                broadcast_id,
                attempt,
            )
        )
        return
    await _with_retries(
        lambda conn: conn.execute(
            "UPDATE email_broadcasts SET status = $1, sent_at = NOW() "
            "WHERE id = $2 AND status = 'sending'",
            status,
            broadcast_id,
        )
    )


async def execute_broadcast(broadcast_id: str, attempt: int = 0) -> None:
    """Send emails for a broadcast using a pre-snapshotted recipient list.

    Atomically claims the broadcast via UPDATE...RETURNING so concurrent replicas
    cannot double-send. SMTP I/O is dispatched to a thread pool so it doesn't
    block the event loop.

    The status is read again before each batch, and a broadcast cancelled while
    it sends stops there. One that an error interrupts ends as ``failed``, its
    unsent recipients still ``pending``. A process killed while sending leaves
    ``sending``, which nothing resumes: another process may be the sender, and
    the interrupted batch may be out already. An administrator cancels it.

    A retry is the same send under the next *attempt* number, to the recipients
    carrying that number. Every read and write here names the attempt, so a job
    left over from an earlier one claims nothing, and a sender still finishing
    its last batch neither goes on with, nor ends, the attempt that followed.
    """
    if not _db_pool:
        logger.error(f"Cannot execute broadcast {broadcast_id}: no DB pool")
        return

    state = _state_column(attempt)
    # Atomically claim — only one replica wins, even on rehydration races.
    async with _db_pool.acquire() as conn:
        row = await conn.fetchrow(
            f"""
            UPDATE email_broadcasts
            SET {state} = 'sending'
            WHERE id = $1 AND attempt = $2 AND {state} = 'scheduled'
            RETURNING id, subject, body_html, body_text
            """,
            broadcast_id,
            attempt,
        )

    if not row:
        logger.info(
            f"Broadcast {broadcast_id} not in 'scheduled' state — already claimed or not found"
        )
        return

    try:
        await _send_claimed(
            broadcast_id, attempt, row["subject"], row["body_html"], row["body_text"]
        )
    except Exception:
        logger.exception(
            f"Broadcast {broadcast_id} stopped by an error; its pending recipients were not "
            "recorded as sent"
        )
        await _finish(broadcast_id, attempt, "failed")


async def _check_retried_accounts(broadcast_id: str, attempt: int) -> None:
    """Bring a retry's recipients up to date with their accounts.

    The list is as old as the broadcast, and a retry may be scheduled well
    after: an account deleted or suspended since goes back to ``failed``, and
    one whose address changed is mailed at the new one.
    """

    async def check(conn: asyncpg.Connection) -> None:
        await conn.execute(
            f"""
            UPDATE email_broadcast_recipients AS r
            SET status = 'failed', error = $3
            FROM email_broadcasts AS b
            WHERE b.id = r.broadcast_id AND r.broadcast_id = $1 AND r.attempt = $2
              AND r.status = 'pending' AND NOT {RETRY_ACCOUNT_SQL}
            """,
            broadcast_id,
            attempt,
            RETRY_SKIPPED,
        )
        await conn.execute(
            """
            UPDATE email_broadcast_recipients AS r
            SET email = u.email
            FROM users AS u
            WHERE u.id = r.user_id AND r.broadcast_id = $1 AND r.attempt = $2
              AND r.status = 'pending' AND r.email <> u.email
            """,
            broadcast_id,
            attempt,
        )

    await _with_retries(check)


async def _send_claimed(
    broadcast_id: str, attempt: int, subject: str, body_html: str, body_text: str
) -> None:
    """Send a broadcast this process has claimed, batch by batch, and record its end."""
    if attempt:
        await _check_retried_accounts(broadcast_id, attempt)
    # Recipients were snapshotted at create time.
    recipients = await _with_retries(
        lambda conn: conn.fetch(
            """
            SELECT user_id, email FROM email_broadcast_recipients
            WHERE broadcast_id = $1 AND attempt = $2 AND status = 'pending'
            ORDER BY id
            """,
            broadcast_id,
            attempt,
        )
    )

    sent_count = 0
    failed_count = 0

    for i in range(0, len(recipients), BATCH_SIZE):
        status = await _with_retries(
            lambda conn: conn.fetchval(
                f"SELECT {_state_column(attempt)} FROM email_broadcasts "
                "WHERE id = $1 AND attempt = $2",
                broadcast_id,
                attempt,
            )
        )
        if status != "sending":
            logger.info(
                f"Broadcast {broadcast_id} is {status or 'cancelled'}: stopped after "
                f"{sent_count} sent, {failed_count} failed"
            )
            if attempt:
                # Every batch so far is recorded, so nobody still pending was
                # mailed: they are failed again, for a later retry.
                await _with_retries(
                    lambda conn: conn.execute(
                        "UPDATE email_broadcast_recipients SET status = 'failed' "
                        "WHERE broadcast_id = $1 AND attempt = $2 AND status = 'pending'",
                        broadcast_id,
                        attempt,
                    )
                )
            return
        batch = recipients[i : i + BATCH_SIZE]

        # Delivery is sync; offload to a thread so it doesn't block the event loop.
        sent_user_ids: list[str] = []
        # (user_id, error_message, address_invalid), so we can persist real diagnostics.
        failed_results: list[tuple[str, str, bool]] = []
        for recipient in batch:
            user_id = recipient["user_id"]
            email = recipient["email"]
            error_msg: str | None = None
            address_invalid = False
            try:
                delivery = await asyncio.to_thread(
                    deliver_email, email, subject, body_html, body_text
                )
                ok = delivery.sent
                if not ok:
                    error_msg = (delivery.reason or "The message was not sent.")[:500]
                    address_invalid = delivery.address_invalid
            except Exception as exc:
                ok = False
                error_msg = f"{type(exc).__name__}: {exc}"[:500]
                logger.warning(f"deliver_email raised for {email}: {exc}")
            if ok:
                sent_user_ids.append(user_id)
            else:
                failed_results.append((user_id, error_msg or "unknown error", address_invalid))

        await _record_batch(broadcast_id, attempt, sent_user_ids, failed_results)
        sent_count += len(sent_user_ids)
        failed_count += len(failed_results)

        if i + BATCH_SIZE < len(recipients):
            await asyncio.sleep(BATCH_DELAY_SECONDS)

    final_status = "failed" if sent_count == 0 and failed_count > 0 else "sent"
    await _finish(broadcast_id, attempt, final_status)

    logger.info(
        f"Broadcast {broadcast_id} complete: {sent_count} sent, {failed_count} failed, "
        f"status={final_status}"
    )


async def _record_batch(
    broadcast_id: str,
    attempt: int,
    sent_user_ids: list[str],
    failed_results: list[tuple[str, str, bool]],
) -> None:
    """Record what became of one batch, on one connection."""

    async def record(conn: asyncpg.Connection) -> None:
        if sent_user_ids:
            await conn.execute(
                """
                UPDATE email_broadcast_recipients
                SET status = 'sent', sent_at = NOW(), error = NULL
                WHERE broadcast_id = $1 AND attempt = $2 AND user_id = ANY($3::text[])
                """,
                broadcast_id,
                attempt,
                sent_user_ids,
            )
        if failed_results:
            # Single-statement bulk update with per-user error messages, joined
            # via UNNEST so we don't N round-trip the DB per failed recipient.
            await conn.execute(
                """
                UPDATE email_broadcast_recipients AS r
                SET status = 'failed', error = u.err, address_invalid = u.invalid
                FROM UNNEST($3::text[], $4::text[], $5::bool[]) AS u(uid, err, invalid)
                WHERE r.broadcast_id = $1 AND r.attempt = $2 AND r.user_id = u.uid
                """,
                broadcast_id,
                attempt,
                *(list(column) for column in zip(*failed_results, strict=True)),
            )

    await _with_retries(record)
