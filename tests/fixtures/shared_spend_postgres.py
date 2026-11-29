"""Shared spend accounting against real PostgreSQL: the database, accounts, charges, the
rows and members to read back, pool checks, a gate that pauses a step, and a backend
whose counters refuse costs.

They lived in ``tests/integration/serving/storage/test_shared_spend_postgres.py``, which
other test modules imported. Imported from a test module, the helpers loaded a second
copy of it; from here there is one.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from decimal import Decimal
from types import SimpleNamespace

import asyncpg
import pytest_asyncio

from serving.shared_spend.ledger import (
    SharedSpendLedger,
)
from serving.spend_ledger import SpendCheck, utc_day
from serving.storage.postgres_operational import PostgresOperationalStore
from serving.utils import context as req_ctx
from tests.fixtures import postgres

PREFIX = "u-ss-"


async def _wipe(pool) -> None:
    async with pool.acquire() as conn:
        for table in (
            "spend_reservations",
            "spend_settlements",
            "spend_settlement_members",
            "spend_unidentified_writes",
            "spend_instance_closures",
            "spend_reconciliations",
        ):
            await conn.execute(f"DELETE FROM {table}")
        # Request-log rows and registrations the reconciliation tests make.
        await conn.execute("DELETE FROM api_logs WHERE user_id LIKE 'u-ss-%'")
        await conn.execute("DELETE FROM config_instances WHERE instance_id LIKE 'inst-%'")
        await conn.execute("DELETE FROM user_daily_cost WHERE user_id LIKE 'u-ss-%'")
        await conn.execute("DELETE FROM api_key_daily_cost WHERE user_id LIKE 'u-ss-%'")
        await conn.execute("DELETE FROM spend_counters WHERE scope_id LIKE 'p-ss-%'")
        await conn.execute("UPDATE spend_accounting SET mode = 'local' WHERE id")


@pytest_asyncio.fixture
async def db():
    pool_a = await postgres.create_pool(min_size=1, max_size=6)
    pool_b = await postgres.create_pool(min_size=1, max_size=6)
    store_a = PostgresOperationalStore(pool_a, fence_secret=postgres.FENCE_SECRET)
    store_b = PostgresOperationalStore(pool_b, fence_secret=postgres.FENCE_SECRET)
    await _wipe(pool_a)
    erased: list[str] = []
    ns = SimpleNamespace(
        pool=pool_a,
        a=SharedSpendLedger(store_a.shared_spend_backend(), instance_id="inst-a"),
        b=SharedSpendLedger(store_b.shared_spend_backend(), instance_id="inst-b"),
        store=store_a,
        erased=erased,
    )
    try:
        yield ns
    finally:
        # Bounded, and the pools ended whatever happens: a test that failed
        # with a connection out, or a transaction open, fails here and does
        # not hang the run (a pool's close() waits for every connection).
        try:
            async with asyncio.timeout(30):
                for ledger in (ns.a, ns.b):
                    if ledger._writer is not None:
                        ledger._writer.cancel()
                        with contextlib.suppress(BaseException):
                            await ledger._writer
                    for timer in (ledger._retry, ledger._mark_retry):
                        if timer is not None:
                            timer.cancel()
                async with pool_a.acquire() as conn:
                    for digest in erased:
                        await conn.execute(
                            "DELETE FROM erasure_fence WHERE account_digest = $1", digest
                        )
                await _wipe(pool_a)
        finally:
            await close_pool(pool_a)
            await close_pool(pool_b)


async def close_pool(pool) -> None:
    """Close *pool*; end it where a connection is still out after a few seconds."""
    try:
        await asyncio.wait_for(pool.close(), 5)
    except TimeoutError:
        pool.terminate()


async def every_place_is_free(pool) -> None:
    """Take every connection *pool* can hold at once: none of its places has been lost."""
    async with asyncio.timeout(5), contextlib.AsyncExitStack() as stack:
        for _ in range(pool.get_max_size()):
            await stack.enter_async_context(pool.acquire())


def check(
    ledger,
    user: str,
    *,
    daily: float = 1.0,
    monthly: float | None = None,
    key_id: int | None = None,
    key_daily: float | None = None,
    project_id: str | None = None,
    project_daily: float | None = None,
) -> SpendCheck:
    return SpendCheck(
        ledger=ledger,
        user_id=user,
        key_id=key_id,
        read_at=time.monotonic(),
        account_quota_usd=daily,
        account_spent_usd=0.0,
        account_quota_monthly_usd=monthly,
        key_budget_daily_usd=key_daily,
        project_id=project_id,
        project_budget_daily_usd=project_daily,
    )


class Gate:
    """A test pause that holds the first time *step* is reached, until released."""

    def __init__(self, step: str) -> None:
        self.step = step
        self.reached = asyncio.Event()
        self.go = asyncio.Event()

    async def __call__(self, step: str) -> None:
        if step == self.step and not self.go.is_set():
            self.reached.set()
            await self.go.wait()


async def _until(predicate, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not await predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.01)


async def _advisory_waiters(pool) -> int:
    """Count the sessions waiting for an advisory lock in this test's database.

    ``pg_locks`` covers the whole server, and the other xdist workers' databases
    are on it: a waiter in a test running there must not count here.
    """
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
            "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
        )


async def _account(pool, user: str, day: str | None = None) -> Decimal:
    async with pool.acquire() as conn:
        value = await conn.fetchval(
            "SELECT cost_amount FROM user_daily_cost WHERE user_id = $1 AND day = $2",
            user,
            day or utc_day(),
        )
    return Decimal(value or 0)


async def _rows(pool, user: str | None = None) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM spend_reservations WHERE $1::text IS NULL OR user_id = $1 "
            "ORDER BY created_at",
            user,
        )
    return [dict(row) for row in rows]


async def _members(pool) -> dict[str, str]:
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT reservation_id, outcome FROM spend_settlement_members")
    return {row["reservation_id"]: row["outcome"] for row in rows}


def _charge(ledger, reservation, cost: float, *, project: str | None = None, key=None):
    with req_ctx.push(**{req_ctx.SPEND_RESERVATION: reservation, req_ctx.PROJECT_ID: project}):
        ledger.record(reservation.user_id, cost, api_key_id=key)


class RefusesCosts:
    """The real backend, whose counters refuse any batch that carries a cost (as an overflow does)."""

    def __init__(self, backend) -> None:
        self._backend = backend

    def __getattr__(self, name):
        return getattr(self._backend, name)

    async def settle(self, batch, **kwargs):
        if batch.all_costs():
            raise asyncpg.exceptions.NumericValueOutOfRangeError("numeric field overflow")
        return await self._backend.settle(batch, **kwargs)


async def end_quarantined(ledger, reservation, cost: float, *, project=None, key=None) -> None:
    """End *reservation* with *cost* the counters refuse: quarantined, its cost in no counter."""
    _charge(ledger, reservation, cost, project=project, key=key)
    real, ledger._backend = ledger._backend, RefusesCosts(ledger._backend)
    try:
        reservation.release()
        assert await ledger.flush(5)
    finally:
        ledger._backend = real
    assert reservation.state == "quarantined"
