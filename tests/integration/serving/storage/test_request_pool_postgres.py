"""A connection the server ended while it was out gives its place in the pool back.

The request pool is small (four connections), and the shared spend admission
has the server end a session that idles in its transaction. A connection so
ended and used once more, at the moment asyncpg has read the server's goodbye
and not yet seen the socket close, was aborted by the driver without being
cleaned up: its place in the pool was never free again. Four of those and no
request got a connection until the process restarted.
"""

from __future__ import annotations

import asyncio
import contextlib
from decimal import Decimal

import asyncpg
import pytest

from serving.shared_spend.ledger import SharedSpendLedger, SpendAdmissionUnavailable
from serving.storage.pools import (
    _RequestPoolConnection,
    history_read_connection,
    request_connection,
)
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import postgres, shared_spend_postgres as ss

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]


async def _close(pool) -> None:
    try:
        await asyncio.wait_for(pool.close(), 5)
    except TimeoutError:
        pool.terminate()


async def _wait_backend_gone(watch, pid: int, *, timeout: float = 10.0) -> None:
    async with asyncio.timeout(timeout):
        while await watch.fetchval("SELECT count(*) FROM pg_stat_activity WHERE pid = $1", pid):
            await asyncio.sleep(0.005)


async def _assert_all_slots_healthy(pool, size: int) -> None:
    async with asyncio.timeout(5):
        conns = []
        try:
            for _ in range(size):
                cm = request_connection(pool, timeout=2)
                conn = await cm.__aenter__()
                conns.append((cm, conn))
                assert await conn.fetchval("SELECT 1") == 1
        finally:
            for cm, _ in reversed(conns):
                await cm.__aexit__(None, None, None)


async def _used_after_the_server_ended_it(pool, watch, *, turns: int) -> str:
    """Use a request connection once more after the server ended its session; what that got.

    The session ends by its idle-in-transaction timeout while the client is
    not reading its socket. Reading resumes *turns* turns of the event loop
    before the next statement: with none the statement goes out before the
    goodbye is read, with two or three the goodbye has been read and the
    closed socket not yet seen, later the connection is known to be closed.
    """
    try:
        async with request_connection(pool, timeout=5) as conn:
            await conn.execute("BEGIN; SET LOCAL idle_in_transaction_session_timeout = '40ms'")
            pid = await conn.fetchval("SELECT pg_backend_pid()")
            transport = conn._transport
            transport.pause_reading()
            async with asyncio.timeout(10):
                while await watch.fetchval(
                    "SELECT count(*) FROM pg_stat_activity WHERE pid = $1", pid
                ):
                    await asyncio.sleep(0.01)
            transport.resume_reading()
            for _ in range(turns):
                await asyncio.sleep(0)
            await conn.fetchval("SELECT 2")
    except Exception as exc:
        return type(exc).__name__
    return "no error"


async def test_a_connection_the_server_ended_gives_its_place_back_whenever_it_is_next_used():
    pool = await postgres.create_pool(min_size=1, max_size=2)
    watch = await postgres.create_pool(min_size=1, max_size=1)
    try:
        seen = [
            await _used_after_the_server_ended_it(pool, watch, turns=turns) for turns in range(5)
        ]
        assert "no error" not in seen
        # The moment this is about was among them. If it no longer is (another
        # driver or event loop), this test has stopped covering free_if_closed.
        assert "InternalClientError" in seen, seen
        # Every place is there to be had, at once.
        await _assert_all_slots_healthy(pool, 2)
    finally:
        await _close(pool)
        await _close(watch)


async def test_cancel_during_idle_in_transaction_close_reclaims_pool_without_attribute_error():
    """Exact reproduction of the shared-spend overload asyncpg release race.

    When a task is cancelled while ``BEGIN; SET LOCAL idle_in_transaction_session_timeout``
    is in flight and the server's ``ReadyForQuery`` plus ``FATAL``/EOF arrive together,
    raw asyncpg ``PoolConnectionHolder.release()`` fails with
    ``AttributeError: 'NoneType' object has no attribute 'reset'``. With
    ``request_connection`` terminating the cancelling connection before release, every
    cancellation stays a clean ``CancelledError``, concurrent waiters succeed, and every
    pool slot is immediately reclaimed.
    """
    pool = await postgres.create_pool(min_size=1, max_size=2, command_timeout=5)
    watch = await postgres.create_pool(min_size=1, max_size=1)
    try:

        async def worker(ready: asyncio.Event, info: dict[str, object]) -> None:
            async with request_connection(pool, timeout=5) as conn:
                pid = await conn.fetchval("SELECT pg_backend_pid()")
                transport = conn._transport
                info["pid"] = pid
                info["transport"] = transport
                transport.pause_reading()
                ready.set()
                await conn.execute(
                    "BEGIN ISOLATION LEVEL READ COMMITTED; "
                    "SET LOCAL lock_timeout = '10ms'; "
                    "SET LOCAL statement_timeout = '10ms'; "
                    "SET LOCAL idle_in_transaction_session_timeout = '10ms'"
                )

        for _ in range(10):
            ready = asyncio.Event()
            info: dict[str, object] = {}
            task = asyncio.create_task(worker(ready, info))
            await ready.wait()
            await _wait_backend_gone(watch, int(info["pid"]))
            # Queue a concurrent waiter while cancelling the first caller.
            waiter = asyncio.create_task(_assert_all_slots_healthy(pool, 1))
            task.cancel()
            await asyncio.sleep(0)
            info["transport"].resume_reading()  # type: ignore[union-attr]
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=2.0)
            await asyncio.wait_for(waiter, timeout=2.0)

        await _assert_all_slots_healthy(pool, 2)
    finally:
        await _close(pool)
        await _close(watch)


@pytest.mark.parametrize("use_history", [False, True])
async def test_cancel_with_eof_before_ready_for_query_does_not_hang_or_leak_pool(
    use_history: bool,
):
    """EOF before ReadyForQuery during cancel must not hang release() or leak a slot."""
    pool = await postgres.create_pool(min_size=1, max_size=1, command_timeout=5)
    watch = await postgres.create_pool(min_size=1, max_size=1)
    acquire_cm = history_read_connection if use_history else request_connection
    try:

        async def worker(ready: asyncio.Event, info: dict[str, object]) -> None:
            async with acquire_cm(pool, timeout=5) as conn:
                await conn.execute("BEGIN; SET LOCAL idle_in_transaction_session_timeout = '10ms'")
                pid = await conn.fetchval("SELECT pg_backend_pid()")
                transport = conn._transport
                transport.pause_reading()
                await _wait_backend_gone(watch, pid)
                info["transport"] = transport
                ready.set()
                await conn.execute("SELECT 1")

        for _ in range(3):
            ready = asyncio.Event()
            info: dict[str, object] = {}
            task = asyncio.create_task(worker(ready, info))
            await ready.wait()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            info["transport"].resume_reading()  # type: ignore[union-attr]
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=2.0)

        await _assert_all_slots_healthy(pool, 1)
    finally:
        await _close(pool)
        await _close(watch)


async def test_inner_timeout_and_command_timeout_reclaim_all_request_pool_slots():
    """Both inner asyncio.timeout and asyncpg command_timeout reclaim every slot cleanly."""
    pool = await postgres.create_pool(min_size=1, max_size=2, command_timeout=0.05)
    watch = await postgres.create_pool(min_size=1, max_size=1)
    try:
        # 1. Pool command_timeout fires (raises TimeoutError while protocol is cancelling).
        for _ in range(4):
            with pytest.raises(TimeoutError):
                async with request_connection(pool, timeout=2) as conn:
                    await conn.execute("SELECT pg_sleep(1.0)")

        # 2. Inner asyncio.timeout fires inside request_connection (converts cancel -> TimeoutError).
        for _ in range(4):
            with pytest.raises(TimeoutError):
                async with request_connection(pool, timeout=2) as conn:
                    async with asyncio.timeout(0.02):
                        await conn.execute("SELECT pg_sleep(1.0)")

        # 3. Inner asyncio.timeout (not CancelledError at request_connection's boundary) racing
        #    with ReadyForQuery + FATAL/EOF exercises the _is_cancelling(conn) guard directly.
        loop = asyncio.get_running_loop()
        for _ in range(4):
            with pytest.raises(TimeoutError):
                async with request_connection(pool, timeout=2) as conn:
                    pid = await conn.fetchval("SELECT pg_backend_pid()")
                    transport = conn._transport
                    transport.pause_reading()
                    watcher = loop.create_task(_wait_backend_gone(watch, pid))
                    try:
                        async with asyncio.timeout(0.08):
                            await conn.execute(
                                "BEGIN; SET LOCAL idle_in_transaction_session_timeout = '10ms'"
                            )
                    finally:
                        await asyncio.wait_for(watcher, timeout=5.0)
                        loop.call_soon(transport.resume_reading)

        await _assert_all_slots_healthy(pool, 2)
    finally:
        await _close(pool)
        await _close(watch)


async def test_shared_spend_admission_cancel_and_timeout_preserve_pool_and_billing_consistency(
    monkeypatch,
):
    """Under shared-spend overload cancellation/timeout, no AttributeError escapes,
    all request-pool slots recover, and billing/reservations stay exact."""
    general_pool = await postgres.create_pool(min_size=1, max_size=4, command_timeout=5)
    request_pool = await postgres.create_pool(min_size=1, max_size=2, command_timeout=5)
    watch = await postgres.create_pool(min_size=1, max_size=1)
    user = ss.PREFIX + "cancel-release-race"
    ledger = None
    try:
        await ss._wipe(general_pool)
        store = PostgresOperationalStore(
            general_pool, request_pool=request_pool, fence_secret=postgres.FENCE_SECRET
        )
        backend = store.shared_spend_backend()
        ledger = SharedSpendLedger(backend, instance_id="inst-cancel-race")

        # 1. Trigger the exact ReadyForQuery + FATAL/EOF cancel race inside real admit_on().
        orig_admit_on = backend.admit_on
        backend_gone = asyncio.Event()

        async def racing_admit_on(conn, request, decide, *, budget_ms, on_xid, pause=None):
            pid = await conn.fetchval("SELECT pg_backend_pid()")
            transport = conn._transport
            transport.pause_reading()
            loop = asyncio.get_running_loop()

            async def mark_gone() -> None:
                await _wait_backend_gone(watch, pid)
                backend_gone.set()

            watcher = loop.create_task(mark_gone())
            try:
                return await orig_admit_on(
                    conn, request, decide, budget_ms=10, on_xid=on_xid, pause=pause
                )
            except asyncio.CancelledError:
                # Deliver the buffered ReadyForQuery + FATAL/EOF right as pool release runs.
                loop.call_soon(transport.resume_reading)
                raise
            finally:
                if not watcher.done():
                    watcher.cancel()

        monkeypatch.setattr(backend, "admit_on", racing_admit_on)
        monkeypatch.setattr("serving.shared_spend.ledger.ADMISSION_BUDGET_SECONDS", 0.08)

        admit_race = asyncio.create_task(ledger.admit(ss.check(ledger, user, daily=1.0), 0.25))
        await asyncio.wait_for(backend_gone.wait(), timeout=5.0)
        with pytest.raises(SpendAdmissionUnavailable):
            await asyncio.wait_for(admit_race, timeout=5.0)

        monkeypatch.setattr(backend, "admit_on", orig_admit_on)
        monkeypatch.setattr("serving.shared_spend.ledger.ADMISSION_BUDGET_SECONDS", 3.0)
        await _assert_all_slots_healthy(request_pool, 2)

        # 2. Cancel an admission right AFTER COMMIT (ambiguous xid): must abandon/retire cleanly
        #    without leaking either a pool slot or a spend_reservation.
        gate_committed = ss.Gate("committed")
        ledger.pause = gate_committed
        admit_task = asyncio.create_task(ledger.admit(ss.check(ledger, user, daily=1.0), 0.30))
        await asyncio.wait_for(gate_committed.reached.wait(), timeout=5.0)
        admit_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(admit_task, timeout=2.0)
        ledger.pause = None

        await _assert_all_slots_healthy(request_pool, 2)
        await ss._until(lambda: asyncio.sleep(0, result=not ledger._abandoned))
        assert await ledger.flush(5.0)
        assert await ss._rows(general_pool, user) == []
        assert await ss._account(general_pool, user) == Decimal("0")

        # 3. Cancel an admission mid-transaction BEFORE COMMIT (Gate("inserted")): must roll back
        #    cleanly, reclaim the pool slot, and leave zero reservations or charges.
        gate_inserted = ss.Gate("inserted")
        ledger.pause = gate_inserted
        admit_task_2 = asyncio.create_task(ledger.admit(ss.check(ledger, user, daily=1.0), 0.30))
        await asyncio.wait_for(gate_inserted.reached.wait(), timeout=5.0)
        admit_task_2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(admit_task_2, timeout=2.0)
        ledger.pause = None

        await _assert_all_slots_healthy(request_pool, 2)
        await ss._until(lambda: asyncio.sleep(0, result=not ledger._abandoned))
        assert await ledger.flush(5.0)
        assert await ss._rows(general_pool, user) == []
        assert await ss._account(general_pool, user) == Decimal("0")

        # 4. A subsequent real admission + charge + release settles the exact billed cost.
        reservation, refusal = await ledger.admit(ss.check(ledger, user, daily=1.0), 0.25)
        assert refusal is None and reservation is not None
        ss._charge(ledger, reservation, 0.123456)
        reservation.release()
        assert await ledger.flush(5.0)
        assert await ss._rows(general_pool, user) == []
        assert await ss._account(general_pool, user) == Decimal("0.123456")
        await _assert_all_slots_healthy(request_pool, 2)
    finally:
        if ledger is not None:
            if ledger._writer is not None:
                ledger._writer.cancel()
                with contextlib.suppress(BaseException):
                    await ledger._writer
            for timer in (ledger._retry, ledger._mark_retry):
                if timer is not None:
                    timer.cancel()
        await ss._wipe(general_pool)
        await _close(watch)
        await _close(request_pool)
        await _close(general_pool)


async def test_request_pool_connection_skips_reset_all_but_still_rolls_back_transactions():
    """_RequestPoolConnection skips RESET ALL on clean release yet still rolls back."""
    pool = await postgres.create_pool(
        min_size=1,
        max_size=1,
        command_timeout=5,
        connection_class=_RequestPoolConnection,
    )
    watch = await postgres.create_pool(min_size=1, max_size=1)
    logged: list[str] = []
    try:
        # 1. Clean release runs zero RESET ALL / pg_advisory_unlock_all queries.
        async with request_connection(pool, timeout=2) as conn:
            assert conn.get_reset_query() == ""
            conn.add_query_logger(lambda rec: logged.append(rec.query))
            default_lock_timeout = await conn.fetchval("SHOW lock_timeout")
            assert await conn.fetchval("SELECT 1") == 1
        assert not any("RESET ALL" in q or "pg_advisory_unlock_all" in q for q in logged), logged

        # 2. An open transaction with SET LOCAL and a transaction-scoped advisory lock
        #    is still rolled back on release by asyncpg Connection._reset().
        lock_key = 999123456
        async with request_connection(pool, timeout=2) as conn:
            await conn.execute("BEGIN")
            await conn.execute("SET LOCAL lock_timeout = '123ms'")
            await conn.execute("SELECT pg_advisory_xact_lock($1)", lock_key)
            assert conn.is_in_transaction()
            assert await conn.fetchval("SHOW lock_timeout") == "123ms"

        async with request_connection(pool, timeout=2) as conn:
            assert not conn.is_in_transaction()
            assert await conn.fetchval("SHOW lock_timeout") == default_lock_timeout
        async with watch.acquire() as wconn, wconn.transaction():
            assert await wconn.fetchval("SELECT pg_try_advisory_xact_lock($1)", lock_key) is True

        # 3. An aborted transaction is also rolled back cleanly before reuse.
        async with request_connection(pool, timeout=2) as conn:
            await conn.execute("BEGIN")
            with pytest.raises(asyncpg.DivisionByZeroError):
                await conn.fetchval("SELECT 1 / 0")
            assert conn.is_in_transaction()

        async with request_connection(pool, timeout=2) as conn:
            assert not conn.is_in_transaction()
            assert await conn.fetchval("SELECT 42") == 42
    finally:
        await _close(pool)
        await _close(watch)


async def test_request_pool_connection_zero_leaked_state_across_failures_and_xact_locks():
    """Immediately subsequent checkout sees zero leaked state after cancel, timeout, txn error, and xact locks."""
    pool = await postgres.create_pool(
        min_size=1,
        max_size=1,
        command_timeout=5,
        connection_class=_RequestPoolConnection,
    )
    watch = await postgres.create_pool(min_size=1, max_size=1)
    try:
        async with request_connection(pool, timeout=2) as conn:
            default_lock_timeout = await conn.fetchval("SHOW lock_timeout")
            default_stmt_timeout = await conn.fetchval("SHOW statement_timeout")

        # (a) Mid-query Task.cancel() inside a transaction with SET LOCAL.
        started = asyncio.Event()

        async def _cancelled_query() -> None:
            async with request_connection(pool, timeout=2) as conn:
                await conn.execute("BEGIN")
                await conn.execute("SET LOCAL lock_timeout = '77ms'")
                started.set()
                await conn.fetchval("SELECT pg_sleep(10)")

        task = asyncio.create_task(_cancelled_query())
        await asyncio.wait_for(started.wait(), timeout=2)
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        async with request_connection(pool, timeout=2) as conn:
            assert not conn.is_in_transaction()
            assert await conn.fetchval("SHOW lock_timeout") == default_lock_timeout
            assert await conn.fetchval("SELECT 1") == 1

        # (b) Statement QueryCanceledError / timeout inside a transaction with SET LOCAL.
        with pytest.raises((asyncpg.QueryCanceledError, TimeoutError)):
            async with request_connection(pool, timeout=2) as conn:
                await conn.execute("BEGIN")
                await conn.execute("SET LOCAL statement_timeout = '50ms'")
                await conn.fetchval("SELECT pg_sleep(5)")

        async with request_connection(pool, timeout=2) as conn:
            assert not conn.is_in_transaction()
            assert await conn.fetchval("SHOW statement_timeout") == default_stmt_timeout
            assert await conn.fetchval("SELECT 2") == 2

        # (c) Raised SQL error inside conn.transaction() (aborted txn rollback).
        with pytest.raises(asyncpg.DivisionByZeroError):
            async with request_connection(pool, timeout=2) as conn, conn.transaction():
                await conn.execute("SET LOCAL lock_timeout = '88ms'")
                await conn.fetchval("SELECT 1 / 0")

        async with request_connection(pool, timeout=2) as conn:
            assert not conn.is_in_transaction()
            assert await conn.fetchval("SHOW lock_timeout") == default_lock_timeout
            assert await conn.fetchval("SELECT 3") == 3

        # (d) SET LOCAL + pg_advisory_xact_lock_shared inside a transaction (commit & rollback).
        shared_key = 888444222
        async with request_connection(pool, timeout=2) as conn, conn.transaction():
            await conn.execute("SET LOCAL lock_timeout = '99ms'")
            await conn.execute("SELECT pg_advisory_xact_lock_shared($1)", shared_key)
            # While inside the transaction, an exclusive lock from another session must not succeed.
            async with watch.acquire() as wconn, wconn.transaction():
                assert (
                    await wconn.fetchval("SELECT pg_try_advisory_xact_lock($1)", shared_key)
                    is False
                )

        # Immediately after commit, the shared xact lock and SET LOCAL GUC are both gone.
        async with watch.acquire() as wconn, wconn.transaction():
            assert await wconn.fetchval("SELECT pg_try_advisory_xact_lock($1)", shared_key) is True
        async with request_connection(pool, timeout=2) as conn:
            assert not conn.is_in_transaction()
            assert await conn.fetchval("SHOW lock_timeout") == default_lock_timeout

        # Same guarantee on rollback inside conn.transaction().
        with pytest.raises(RuntimeError, match="abort-shared-lock"):
            async with request_connection(pool, timeout=2) as conn, conn.transaction():
                await conn.execute("SET LOCAL lock_timeout = '111ms'")
                await conn.execute("SELECT pg_advisory_xact_lock_shared($1)", shared_key)
                raise RuntimeError("abort-shared-lock")

        async with watch.acquire() as wconn, wconn.transaction():
            assert await wconn.fetchval("SELECT pg_try_advisory_xact_lock($1)", shared_key) is True
        async with request_connection(pool, timeout=2) as conn:
            assert not conn.is_in_transaction()
            assert await conn.fetchval("SHOW lock_timeout") == default_lock_timeout
            assert await conn.fetchval("SELECT 4") == 4
    finally:
        await _close(pool)
        await _close(watch)
