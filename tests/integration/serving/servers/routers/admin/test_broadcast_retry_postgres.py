"""Retrying a broadcast's failed deliveries, on real PostgreSQL."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from serving.audit import AuditActor
from serving.schemas_admin import RetryBroadcastRequest
from serving.servers.routers.admin import broadcast
from serving.utils import email_scheduler
from serving.utils.delivery import EmailDelivery
from tests.fixtures import migrations as mig, postgres

pytestmark = [pytest.mark.integration, pytest.mark.dbtest, pytest.mark.asyncio]

ACTOR = AuditActor.anonymous("192.0.2.1")
LIMIT = "The daily limit is reached."


@pytest.fixture
async def pool():
    async with mig.migrated_database() as database:
        pool = await postgres.create_pool(database=database, min_size=1, max_size=6)
        try:
            yield pool
        finally:
            await pool.close()


class Mail:
    """The transport: who was mailed, and what it answers for whom."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.refuse: dict[str, EmailDelivery] = {}
        self.before = lambda _to: None

    def deliver(self, to: str, *_message) -> EmailDelivery:
        self.before(to)
        if to in self.refuse:
            return self.refuse[to]
        self.sent.append(to)
        return EmailDelivery(sent=True)


@pytest.fixture
def mail(pool, monkeypatch) -> Mail:
    """Batches of two, with no wait between them or after an error."""
    mail = Mail()
    monkeypatch.setattr(email_scheduler, "_db_pool", pool)
    monkeypatch.setattr(email_scheduler, "BATCH_SIZE", 2)
    monkeypatch.setattr(email_scheduler, "BATCH_DELAY_SECONDS", 0)
    monkeypatch.setattr(email_scheduler, "DB_RETRY_DELAYS_SECONDS", (0, 0))
    monkeypatch.setattr(email_scheduler, "deliver_email", mail.deliver)
    return mail


@pytest.fixture
def scheduled(monkeypatch) -> list[tuple]:
    """What the retry route hands the scheduler, which runs nothing by itself."""
    jobs: list[tuple] = []
    monkeypatch.setattr(broadcast, "schedule_broadcast", lambda *job: jobs.append(job))
    monkeypatch.setattr(broadcast, "cancel_broadcast_job", lambda *_job: None)
    return jobs


async def _broadcast(pool, recipients: dict[str, str], *, status: str = "sent") -> None:
    """Broadcast ``b`` to active accounts, named by their recipient's status."""
    await pool.execute(
        "INSERT INTO email_broadcasts "
        "(id, subject, body_html, body_text, target_statuses, status, created_by) "
        "VALUES ('b', 'subject', '<p>body</p>', 'body', '{active}', $1, 'admin')",
        status,
    )
    for name, state in recipients.items():
        await pool.execute(
            "INSERT INTO users (id, email, password_hash, role, status) "
            "VALUES ($1, $1 || '@example.test', 'x', 'free', 'active')",
            name,
        )
        await pool.execute(
            "INSERT INTO email_broadcast_recipients (broadcast_id, user_id, email, status, error) "
            "VALUES ('b', $1, $1 || '@example.test', $2, $3)",
            name,
            state,
            LIMIT if state == "failed" else None,
        )


async def _retry(pool, *, at: datetime | None = None, store: AsyncMock | None = None):
    return await broadcast.retry_failed_deliveries(
        "b",
        RetryBroadcastRequest(scheduled_at=at),
        actor=ACTOR,
        pool=pool,
        op_store=store or AsyncMock(),
    )


async def _cancel(pool) -> None:
    await broadcast.cancel_broadcast("b", actor=ACTOR, pool=pool, op_store=AsyncMock())


async def _state(pool) -> tuple[str, dict[str, str]]:
    status = await pool.fetchval(
        "SELECT COALESCE('retry ' || retry_state, status) FROM email_broadcasts"
    )
    rows = await pool.fetch(
        "SELECT user_id, status FROM email_broadcast_recipients ORDER BY user_id"
    )
    return status, {row["user_id"]: row["status"] for row in rows}


async def test_only_the_failed_recipients_are_mailed(pool, mail, scheduled):
    """Not one who got it, nor one a cancelled or interrupted send left pending."""
    await _broadcast(pool, {"got": "sent", "left": "pending", "a": "failed", "b": "failed"})
    store = AsyncMock()

    answer = await _retry(pool, store=store)
    assert (answer.status, answer.recipient_count) == ("retry_scheduled", 2)
    assert scheduled == [("b", None, 1)]
    entry = store.log_admin_action.await_args.kwargs
    assert entry["action"] == "broadcast_email_retry"

    await email_scheduler.execute_broadcast("b", 1)

    assert sorted(mail.sent) == ["a@example.test", "b@example.test"]
    assert await _state(pool) == (
        "sent",
        {"got": "sent", "left": "pending", "a": "sent", "b": "sent"},
    )
    errors = await pool.fetch("SELECT error FROM email_broadcast_recipients WHERE error <> ''")
    assert errors == []


@pytest.mark.parametrize("status", ["scheduled", "sending"])
async def test_a_broadcast_that_has_not_ended_is_refused(pool, scheduled, status):
    await _broadcast(pool, {"a": "failed"}, status=status)

    with pytest.raises(HTTPException) as refused:
        await _retry(pool)

    assert refused.value.status_code == 409
    assert scheduled == []
    assert await _state(pool) == (status, {"a": "failed"})


async def test_two_clicks_start_one_retry(pool, mail, scheduled):
    await _broadcast(pool, {"a": "failed"})

    answers = await asyncio.gather(_retry(pool), _retry(pool), return_exceptions=True)

    [refused] = [answer for answer in answers if isinstance(answer, HTTPException)]
    assert refused.status_code == 409
    assert len(scheduled) == 1
    # And of two processes that pick the retry up, one sends it.
    await asyncio.gather(*(email_scheduler.execute_broadcast("b", 1) for _ in range(2)))
    assert mail.sent == ["a@example.test"]


async def test_an_account_gone_before_the_click_is_not_offered(pool, scheduled):
    await _broadcast(pool, dict.fromkeys(("deleted", "suspended", "purged", "invalid"), "failed"))
    await pool.execute("UPDATE users SET status = id WHERE id IN ('deleted', 'suspended')")
    await pool.execute("DELETE FROM users WHERE id = 'purged'")
    await pool.execute(
        "UPDATE email_broadcast_recipients SET address_invalid = TRUE WHERE user_id = 'invalid'"
    )

    with pytest.raises(HTTPException) as refused:
        await _retry(pool)

    assert refused.value.status_code == 409
    assert scheduled == []
    assert (await _state(pool))[0] == "sent"


async def test_an_undeliverable_address_that_was_corrected_is_retried(pool, mail, scheduled):
    await _broadcast(pool, {"a": "failed"})
    await pool.execute("UPDATE email_broadcast_recipients SET address_invalid = TRUE")
    await pool.execute("UPDATE users SET email = 'new@example.test'")

    await _retry(pool)
    await email_scheduler.execute_broadcast("b", 1)

    assert mail.sent == ["new@example.test"]


async def test_an_account_that_changes_before_a_scheduled_retry(pool, mail, scheduled):
    """Deleted or suspended meanwhile: skipped. A new address: mailed there."""
    await _broadcast(pool, dict.fromkeys(("deleted", "suspended", "moved"), "failed"))
    at = datetime.now(UTC) + timedelta(days=1)
    await _retry(pool, at=at)
    assert scheduled == [("b", at, 1)]
    await pool.execute("UPDATE users SET status = id WHERE id IN ('deleted', 'suspended')")
    await pool.execute("UPDATE users SET email = 'new@example.test' WHERE id = 'moved'")

    await email_scheduler.execute_broadcast("b", 1)

    assert mail.sent == ["new@example.test"]
    status, recipients = await _state(pool)
    assert (status, recipients) == (
        "sent",
        {"deleted": "failed", "moved": "sent", "suspended": "failed"},
    )
    skipped = await pool.fetchval(
        "SELECT error FROM email_broadcast_recipients WHERE user_id = 'deleted'"
    )
    assert skipped == email_scheduler.RETRY_SKIPPED


async def test_a_status_the_broadcast_was_addressed_to_is_still_mailed(pool, mail, scheduled):
    """A notice to suspended accounts reaches the ones it failed to."""
    await _broadcast(pool, {"a": "failed"})
    await pool.execute("UPDATE email_broadcasts SET target_statuses = '{suspended}'")
    await pool.execute("UPDATE users SET status = 'suspended'")

    await _retry(pool)
    await email_scheduler.execute_broadcast("b", 1)

    assert mail.sent == ["a@example.test"]


async def test_a_retry_that_fails_again_can_be_retried_except_an_invalid_address(
    pool, mail, scheduled
):
    await _broadcast(pool, {"got": "sent", "limited": "failed", "bounced": "failed"})
    mail.refuse = {
        "limited@example.test": EmailDelivery(False, LIMIT, "transport"),
        "bounced@example.test": EmailDelivery(False, "bounced", "recipient", address_invalid=True),
    }
    await _retry(pool)
    await email_scheduler.execute_broadcast("b", 1)

    # It reached nobody, but the broadcast itself reached someone.
    assert (await _state(pool))[0] == "sent"
    detail = await broadcast.get_broadcast_detail("b", admin="admin", pool=pool, status="failed")
    assert detail.total_recipients == 2
    assert {r.user_id for r in detail.recipients} == {"limited", "bounced"}
    assert detail.retryable_count == 1
    assert {(r.error, r.count) for r in detail.failure_reasons} == {(LIMIT, 1), ("bounced", 1)}

    mail.refuse = {}
    assert (await _retry(pool)).recipient_count == 1
    await email_scheduler.execute_broadcast("b", 2)
    assert mail.sent == ["limited@example.test"]
    [listed] = (await broadcast.list_broadcasts(admin="admin", pool=pool)).broadcasts
    assert (listed.sent_count, listed.failed_count, listed.pending_count) == (2, 1, 0)


async def test_a_cancelled_retry_can_be_retried_and_its_old_job_sends_nothing(
    pool, mail, scheduled
):
    """Another replica may still hold the cancelled retry's job."""
    await _broadcast(pool, {"a": "failed"})
    await _retry(pool, at=datetime.now(UTC) + timedelta(hours=1))
    await _cancel(pool)
    assert await _state(pool) == ("sent", {"a": "failed"})

    await _retry(pool, at=datetime.now(UTC) + timedelta(days=1))
    await email_scheduler.execute_broadcast("b", 1)
    assert mail.sent == []

    await email_scheduler.execute_broadcast("b", 2)
    assert mail.sent == ["a@example.test"]


async def test_cancelling_a_retry_while_it_sends_keeps_the_rest_failed(pool, mail, scheduled):
    await _broadcast(pool, dict.fromkeys("abcd", "failed"))
    await _retry(pool)
    loop = asyncio.get_running_loop()

    def cancel_meanwhile(_to: str) -> None:
        if not mail.sent:
            asyncio.run_coroutine_threadsafe(_cancel(pool), loop).result(timeout=10)

    mail.before = cancel_meanwhile
    await email_scheduler.execute_broadcast("b", 1)

    assert await _state(pool) == (
        "sent",
        {"a": "sent", "b": "sent", "c": "failed", "d": "failed"},
    )


async def test_a_retry_during_a_cancelled_sends_last_batch_mails_nobody_twice(
    pool, mail, scheduled
):
    """The old send must not take the retry for its own."""
    await _broadcast(pool, {"a": "failed", **dict.fromkeys("bcde", "pending")}, status="scheduled")
    loop = asyncio.get_running_loop()

    async def cancel_and_retry() -> None:
        await _cancel(pool)
        await _retry(pool)
        # Claimed by its own sender, which has not ended it yet.
        await pool.execute("UPDATE email_broadcasts SET retry_state = 'sending'")

    def meanwhile(to: str) -> None:
        if to == "b@example.test":
            asyncio.run_coroutine_threadsafe(cancel_and_retry(), loop).result(timeout=10)

    mail.before = meanwhile
    await email_scheduler.execute_broadcast("b", 0)

    # Its batch goes out, and the old send stops there without ending the retry.
    assert sorted(mail.sent) == ["b@example.test", "c@example.test"]
    assert await _state(pool) == (
        "retry sending",
        {"a": "pending", "b": "sent", "c": "sent", "d": "pending", "e": "pending"},
    )

    await pool.execute("UPDATE email_broadcasts SET retry_state = 'scheduled'")
    await email_scheduler.execute_broadcast("b", 1)
    assert sorted(mail.sent) == ["a@example.test", "b@example.test", "c@example.test"]


async def test_a_cancel_that_waited_for_a_retry_fails_its_recipients_again(pool, scheduled):
    """It sees the recipients the next retry took, not those from before its wait."""
    await _broadcast(pool, {"a": "failed"})
    await _retry(pool)
    async with pool.acquire() as other, other.transaction():
        # Another request cancels that retry and starts the next one.
        await other.execute("UPDATE email_broadcasts SET attempt = 2")
        await other.execute("UPDATE email_broadcast_recipients SET attempt = 2")
        cancel = asyncio.create_task(_cancel(pool))
        await asyncio.sleep(0.2)
        assert not cancel.done()
    await cancel
    assert await _state(pool) == ("sent", {"a": "failed"})


@pytest.mark.parametrize(
    ("ended", "after"), [("sent", "sent"), ("failed", "sent"), ("cancelled", "cancelled")]
)
async def test_the_status_a_retry_ends_in(pool, mail, scheduled, ended, after):
    """A cancelled broadcast stays so: a retry does not send what the cancel stopped."""
    await _broadcast(pool, {"a": "failed", "stopped": "pending"}, status=ended)
    await _retry(pool)
    [listed] = (await broadcast.list_broadcasts(admin="admin", pool=pool)).broadcasts
    assert listed.status == "retry_scheduled"

    await email_scheduler.execute_broadcast("b", 1)

    assert await _state(pool) == (after, {"a": "sent", "stopped": "pending"})


async def test_the_previous_release_leaves_a_retry_alone(pool, scheduled):
    """Beside this release or after a rollback, it acts on these two statuses only."""
    await _broadcast(pool, {"left": "pending", "a": "failed"})
    await _retry(pool)

    for status in ("scheduled", "sending"):
        assert not await pool.fetchval(
            "SELECT EXISTS (SELECT 1 FROM email_broadcasts WHERE status = $1)", status
        )


async def test_a_restart_before_the_retry_starts_sends_it_once(pool, mail, scheduled):
    await _broadcast(pool, {"got": "sent", "a": "failed"})
    await _retry(pool)

    await email_scheduler.rehydrate_scheduled_broadcasts()
    await asyncio.gather(*email_scheduler._background_tasks)

    assert mail.sent == ["a@example.test"]


async def test_a_retry_the_scheduler_refuses_leaves_the_broadcast_as_it_was(pool, monkeypatch):
    await _broadcast(pool, {"got": "sent", "a": "failed"})

    def refuse(*_job) -> None:
        raise RuntimeError("Scheduler not started")

    monkeypatch.setattr(broadcast, "schedule_broadcast", refuse)
    with pytest.raises(HTTPException) as refused:
        await _retry(pool, at=datetime.now(UTC) + timedelta(hours=1))

    assert refused.value.status_code == 503
    assert await _state(pool) == ("sent", {"got": "sent", "a": "failed"})
