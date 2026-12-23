"""Cancelling a broadcast against its send, on real PostgreSQL."""

from __future__ import annotations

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
    async with mig.scratch_database() as database:
        await mig.upgrade(database)
        pool = await postgres.create_pool(database=database, min_size=1, max_size=4)
        try:
            yield pool
        finally:
            await pool.close()


async def _scheduled(pool, broadcast_id: str) -> None:
    await pool.execute(
        "INSERT INTO email_broadcasts "
        "(id, subject, body_html, body_text, template_key, template_vars, status, created_by) "
        "VALUES ($1, 'subject', '<p>body</p>', 'body', 'custom', '{}', 'scheduled', 'admin')",
        broadcast_id,
    )
    await pool.execute(
        "INSERT INTO email_broadcast_recipients (broadcast_id, user_id, email, status) "
        "VALUES ($1, 'u-1', 'one@example.test', 'pending')",
        broadcast_id,
    )


async def _status(pool, broadcast_id: str) -> str:
    return await pool.fetchval("SELECT status FROM email_broadcasts WHERE id = $1", broadcast_id)


class _SendClaimsFirst:
    """A pool whose send claims the broadcast once the request has read it."""

    def __init__(self, pool, claim) -> None:
        self._pool, self._claim = pool, claim

    def acquire(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc) -> None:
        return None

    async def fetchrow(self, sql: str, *args):
        if sql.startswith("UPDATE"):
            await self._claim()
            return await self._pool.fetchrow(sql, *args)
        row = await self._pool.fetchrow(sql, *args)
        await self._claim()
        return row

    async def execute(self, sql: str, *args):
        return await self._pool.execute(sql, *args)


async def test_a_broadcast_the_send_has_claimed_is_not_cancelled(pool):
    await _scheduled(pool, "b-1")
    store = AsyncMock()

    async def claim() -> None:
        await pool.execute(
            "UPDATE email_broadcasts SET status = 'sending' "
            "WHERE id = 'b-1' AND status = 'scheduled'"
        )

    with pytest.raises(HTTPException) as refused:
        await broadcast.cancel_broadcast(
            "b-1",
            actor=AuditActor.anonymous("192.0.2.1"),
            pool=_SendClaimsFirst(pool, claim),
            op_store=store,
        )

    assert refused.value.status_code == 409
    assert await _status(pool, "b-1") == "sending"
    store.log_admin_action.assert_not_awaited()


async def test_a_cancelled_broadcast_is_not_sent(pool, monkeypatch):
    await _scheduled(pool, "b-2")
    delivered = []
    monkeypatch.setattr(email_scheduler, "_db_pool", pool)
    monkeypatch.setattr(
        email_scheduler,
        "deliver_email",
        lambda *message: delivered.append(message) or EmailDelivery(sent=True),
    )

    await broadcast.cancel_broadcast(
        "b-2", actor=AuditActor.anonymous("192.0.2.1"), pool=pool, op_store=AsyncMock()
    )
    await email_scheduler.execute_broadcast("b-2")

    assert delivered == []
    assert await _status(pool, "b-2") == "cancelled"
