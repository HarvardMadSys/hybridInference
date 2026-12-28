"""Cancelling a broadcast against its send, on real PostgreSQL."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from serving.audit import AuditActor
from serving.servers.routers.admin import broadcast
from serving.utils import email_scheduler
from serving.utils.delivery import EmailDelivery
from tests.fixtures import migrations as mig, postgres

pytestmark = [pytest.mark.integration, pytest.mark.dbtest, pytest.mark.asyncio]


@pytest.fixture
async def pool():
    async with mig.migrated_database() as database:
        pool = await postgres.create_pool(database=database, min_size=1, max_size=4)
        try:
            yield pool
        finally:
            await pool.close()


async def _scheduled(pool, broadcast_id: str, recipients: int = 1) -> None:
    await pool.execute(
        "INSERT INTO email_broadcasts "
        "(id, subject, body_html, body_text, template_key, template_vars, status, created_by) "
        "VALUES ($1, 'subject', '<p>body</p>', 'body', 'custom', '{}', 'scheduled', 'admin')",
        broadcast_id,
    )
    await pool.execute(
        "INSERT INTO email_broadcast_recipients (broadcast_id, user_id, email, status) "
        "SELECT $1, 'u-' || n, 'u' || n || '@example.test', 'pending' "
        "FROM generate_series(1, $2::int) AS n",
        broadcast_id,
        recipients,
    )


async def _status(pool, broadcast_id: str) -> str:
    return await pool.fetchval("SELECT status FROM email_broadcasts WHERE id = $1", broadcast_id)


async def _recipients(pool, broadcast_id: str) -> dict[str, int]:
    rows = await pool.fetch(
        "SELECT status, count(*) AS n FROM email_broadcast_recipients "
        "WHERE broadcast_id = $1 GROUP BY status",
        broadcast_id,
    )
    return {row["status"]: row["n"] for row in rows}


@pytest.fixture
def delivered(pool, monkeypatch) -> list[str]:
    """The addresses mailed, in batches of two with no wait between or after an error."""
    sent: list[str] = []
    monkeypatch.setattr(email_scheduler, "_db_pool", pool)
    monkeypatch.setattr(email_scheduler, "BATCH_SIZE", 2)
    monkeypatch.setattr(email_scheduler, "BATCH_DELAY_SECONDS", 0)
    monkeypatch.setattr(email_scheduler, "DB_RETRY_DELAYS_SECONDS", (0, 0))
    monkeypatch.setattr(
        email_scheduler,
        "deliver_email",
        lambda to, *_message: sent.append(to) or EmailDelivery(sent=True),
    )
    return sent


class _SendEndsFirst:
    """A pool whose send ends the broadcast once the request has read it."""

    def __init__(self, pool, end) -> None:
        self._pool, self._end = pool, end

    def acquire(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc) -> None:
        return None

    async def fetchrow(self, sql: str, *args):
        if sql.startswith("UPDATE"):
            await self._end()
            return await self._pool.fetchrow(sql, *args)
        row = await self._pool.fetchrow(sql, *args)
        await self._end()
        return row

    async def fetchval(self, sql: str, *args):
        return await self._pool.fetchval(sql, *args)

    def transaction(self):
        return self


async def test_a_broadcast_that_ended_first_is_not_cancelled(pool):
    await _scheduled(pool, "b-1")
    store = AsyncMock()

    async def end() -> None:
        await pool.execute("UPDATE email_broadcasts SET status = 'sent' WHERE id = 'b-1'")

    with pytest.raises(HTTPException) as refused:
        await broadcast.cancel_broadcast(
            "b-1",
            actor=AuditActor.anonymous("192.0.2.1"),
            pool=_SendEndsFirst(pool, end),
            op_store=store,
        )

    assert refused.value.status_code == 409
    assert await _status(pool, "b-1") == "sent"
    store.log_admin_action.assert_not_awaited()


async def _cancel(pool, broadcast_id: str) -> None:
    await broadcast.cancel_broadcast(
        broadcast_id, actor=AuditActor.anonymous("192.0.2.1"), pool=pool, op_store=AsyncMock()
    )


async def test_a_cancelled_broadcast_is_not_sent(pool, delivered):
    await _scheduled(pool, "b-2")

    await _cancel(pool, "b-2")
    await email_scheduler.execute_broadcast("b-2")

    assert delivered == []
    assert await _status(pool, "b-2") == "cancelled"


async def test_a_broadcast_left_sending_can_be_cancelled(pool):
    """What a process killed while sending leaves; nothing else ends it."""
    await _scheduled(pool, "b-3")
    await pool.execute("UPDATE email_broadcasts SET status = 'sending' WHERE id = 'b-3'")

    await _cancel(pool, "b-3")

    assert await _status(pool, "b-3") == "cancelled"


@pytest.mark.parametrize(
    ("recipients", "outcome"),
    [(5, {"sent": 2, "pending": 3}), (2, {"sent": 2})],
    ids=["before-the-next-batch", "during-the-last-batch"],
)
async def test_cancelling_a_sending_broadcast_stops_it_after_its_batch(
    pool, delivered, monkeypatch, recipients, outcome
):
    await _scheduled(pool, "b-4", recipients=recipients)
    loop = asyncio.get_running_loop()
    deliver = email_scheduler.deliver_email

    def cancelled_meanwhile(*message) -> EmailDelivery:
        if not delivered:
            asyncio.run_coroutine_threadsafe(_cancel(pool, "b-4"), loop).result(timeout=10)
        return deliver(*message)

    monkeypatch.setattr(email_scheduler, "deliver_email", cancelled_meanwhile)
    await email_scheduler.execute_broadcast("b-4")

    assert len(delivered) == 2
    assert await _recipients(pool, "b-4") == outcome
    assert await _status(pool, "b-4") == "cancelled"


class _FailingPool:
    """A pool whose connections fail the first *failures* times a batch is recorded."""

    def __init__(self, pool, failures: int) -> None:
        self._pool, self._failures = pool, failures

    @asynccontextmanager
    async def acquire(self):
        async with self._pool.acquire() as conn:
            yield _FailingConnection(conn, self)

    def fail(self) -> None:
        if self._failures:
            self._failures -= 1
            raise ConnectionResetError("connection lost")


class _FailingConnection:
    def __init__(self, conn, pool: _FailingPool) -> None:
        self._conn, self._pool = conn, pool

    def __getattr__(self, name: str):
        return getattr(self._conn, name)

    async def execute(self, sql: str, *args):
        if "email_broadcast_recipients" in sql:
            self._pool.fail()
        return await self._conn.execute(sql, *args)


@pytest.mark.parametrize(
    ("failures", "status", "outcome"),
    [(2, "sent", {"sent": 3}), (3, "failed", {"pending": 3})],
    ids=["a-lost-connection-is-retried", "a-lasting-error-ends-it"],
)
async def test_a_database_error_does_not_leave_a_broadcast_sending(
    pool, delivered, monkeypatch, failures, status, outcome
):
    await _scheduled(pool, "b-5", recipients=3)
    monkeypatch.setattr(email_scheduler, "_db_pool", _FailingPool(pool, failures))

    await email_scheduler.execute_broadcast("b-5")

    assert await _status(pool, "b-5") == status
    assert await _recipients(pool, "b-5") == outcome
    # Nobody is mailed twice, whatever was retried.
    assert len(delivered) == len(set(delivered))
