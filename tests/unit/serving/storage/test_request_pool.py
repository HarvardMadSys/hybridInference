"""The request path has connections of its own, and never waits long for one.

One pool of ten served everything, with no bound on the wait for a connection:
slow reports, exports and rollups holding all ten made every request's auth
lookup queue behind them. The lookups a request makes before it is served now
use a small pool nothing else touches, and give up with a clear 503 after a
short wait instead of hanging.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import re
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest

from serving.storage import pools
from serving.storage.pools import (
    DatabaseBusyError,
    DatabasePools,
    history_read_connection,
    request_connection,
)
from serving.storage.postgres_operational import REQUEST_PATH_READS, PostgresOperationalStore
from tests.fixtures import postgres

pytestmark = pytest.mark.asyncio


class _Pool:
    """A pool of *size* fake connections that records who took one."""

    def __init__(self, name: str, size: int = 2) -> None:
        self.name = name
        self._free = asyncio.Semaphore(size)
        self.acquired = 0
        self.held = 0
        self.conn = MagicMock(name=f"{name}-conn")
        self.conn.fetchrow = AsyncMock(return_value=None)
        self.conn.fetchval = AsyncMock(return_value=0)
        self.conn.fetch = AsyncMock(return_value=[])
        self.conn.execute = AsyncMock(return_value="UPDATE 1")

    @contextlib.asynccontextmanager
    async def _hold(self):
        async with self._free:
            self.acquired += 1
            self.held += 1
            try:
                yield self.conn
            finally:
                self.held -= 1

    def acquire(self) -> Any:
        return self._hold()


def _call_args(name: str) -> tuple[list[Any], dict[str, Any]]:
    return {
        "get_user_cost_period": (["u1", "month"], {}),
        "session_is_live": (["u1", "sid"], {}),
        "get_key_spend": ([1], {}),
    }.get(name, (["x"], {}))


# ---------------------------------------------------------------------------
# request_connection
# ---------------------------------------------------------------------------


class _Conn:
    """A connection that says whether it is closed and counts its clean-ups."""

    def __init__(self, *, closed: bool) -> None:
        self.closed = closed
        self.terminated = 0

    def is_closed(self) -> bool:
        return self.closed

    def terminate(self) -> None:
        self.terminated += 1


async def test_a_connection_closed_while_it_was_out_is_cleaned_up_before_it_is_released():
    # asyncpg frees a pooled connection's place when the connection is cleaned
    # up, and on release takes a closed one to have been. Where it was not
    # (see pools.free_if_closed), the place was never free again.
    pool = _Pool("request", size=1)
    pool.conn = closed = _Conn(closed=True)
    with pytest.raises(RuntimeError, match="the statement failed"):
        async with request_connection(pool):
            raise RuntimeError("the statement failed")
    assert closed.terminated == 1 and pool.held == 0

    # A connection still open is given back as it is.
    pool.conn = still_open = _Conn(closed=False)
    async with request_connection(pool):
        pass
    assert still_open.terminated == 0 and pool.held == 0


async def test_cleaning_up_never_fails_the_caller():
    class Released:
        """A pool's proxy whose connection has already been given back: every use raises."""

        def is_closed(self) -> bool:
            raise AttributeError("released back to the pool")

    class CannotTerminate(_Conn):
        def terminate(self) -> None:
            raise OSError("already gone")

    pool = _Pool("request", size=1)
    for conn in (Released(), CannotTerminate(closed=True)):
        pool.conn = conn
        async with request_connection(pool) as handed:
            assert handed is conn
        assert pool.held == 0


async def test_a_cancelled_or_cancelling_connection_is_terminated_before_release():
    class _CancellingProto:
        def __init__(self, cancelling: bool) -> None:
            self._cancelling = cancelling

        def _is_cancelling(self) -> bool:
            return self._cancelling

    class _ProtoConn(_Conn):
        def __init__(self, *, closed: bool = False, cancelling: bool = False) -> None:
            super().__init__(closed=closed)
            self._protocol = _CancellingProto(cancelling)

    # Task cancellation while holding a pooled connection terminates it before release.
    pool = _Pool("request", size=1)
    pool.conn = on_cancel = _ProtoConn(closed=False, cancelling=False)
    with pytest.raises(asyncio.CancelledError):
        async with request_connection(pool):
            raise asyncio.CancelledError
    assert on_cancel.terminated == 1 and pool.held == 0

    # A non-CancelledError exit (e.g. inner TimeoutError or command_timeout) with an
    # in-flight cancellation on the protocol also terminates before release.
    pool.conn = cancelling_conn = _ProtoConn(closed=False, cancelling=True)
    with pytest.raises(TimeoutError):
        async with request_connection(pool):
            raise TimeoutError("command timeout")
    assert cancelling_conn.terminated == 1 and pool.held == 0

    # Normal exit or non-cancel error with a healthy protocol reuses the connection.
    pool.conn = healthy = _ProtoConn(closed=False, cancelling=False)
    with pytest.raises(RuntimeError, match="boom"):
        async with request_connection(pool):
            raise RuntimeError("boom")
    assert healthy.terminated == 0 and pool.held == 0

    # history_read_connection applies the same closed/cancelled cleanup.
    general = _Pool("general", size=1)
    general.conn = hist_cancel = _ProtoConn(closed=False, cancelling=False)
    with pytest.raises(asyncio.CancelledError):
        async with history_read_connection(general):
            raise asyncio.CancelledError
    assert hist_cancel.terminated == 1 and general.held == 0

    general.conn = hist_closed = _ProtoConn(closed=True, cancelling=False)
    async with history_read_connection(general):
        pass
    assert hist_closed.terminated == 1 and general.held == 0

    # SingleConnectionPool borrows an externally owned connection and must not terminate it
    # on cancellation when still open.
    borrowed = _ProtoConn(closed=False, cancelling=True)
    single = pools.SingleConnectionPool(borrowed)
    with pytest.raises(asyncio.CancelledError):
        async with request_connection(single):
            raise asyncio.CancelledError
    assert borrowed.terminated == 0

    # Cleanup failures never mask the original cancellation.
    class BrokenOnTerminate(_ProtoConn):
        def terminate(self) -> None:
            raise OSError("already closed")

    pool.conn = BrokenOnTerminate(closed=False, cancelling=True)
    with pytest.raises(asyncio.CancelledError):
        async with request_connection(pool):
            raise asyncio.CancelledError
    assert pool.held == 0


async def test_a_slow_statement_is_not_reported_as_a_busy_pool():
    """Only the wait for a connection is bounded here; a statement timeout stays itself."""
    pool = _Pool("request", size=1)

    with pytest.raises(TimeoutError) as raised:
        async with request_connection(pool, timeout=0.05):
            raise TimeoutError("statement timeout")
    assert not isinstance(raised.value, DatabaseBusyError)
    assert pool.held == 0


# ---------------------------------------------------------------------------
# history_read_connection
# ---------------------------------------------------------------------------


async def test_history_reads_hold_at_most_their_share_of_the_general_pool():
    """However many users read their history at once, the rest of the pool stays free."""
    general = _Pool("general", size=pools.GENERAL_POOL_MAX_SIZE)
    started = asyncio.Event()
    finish = asyncio.Event()
    peak = 0

    async def read() -> None:
        nonlocal peak
        async with history_read_connection(general, timeout=5):
            peak = max(peak, general.held)
            if general.held == pools.HISTORY_READS_MAX:
                started.set()
            await finish.wait()

    readers = [asyncio.ensure_future(read()) for _ in range(3 * pools.HISTORY_READS_MAX)]
    await asyncio.wait_for(started.wait(), 1)
    await asyncio.sleep(0.05)
    assert general.held == pools.HISTORY_READS_MAX
    finish.set()
    await asyncio.gather(*readers)

    assert peak == pools.HISTORY_READS_MAX
    assert general.held == 0
    assert general.acquired == 3 * pools.HISTORY_READS_MAX


async def test_a_history_read_that_cannot_start_in_time_is_busy_and_takes_nothing():
    general = _Pool("general", size=pools.GENERAL_POOL_MAX_SIZE)
    holders = [history_read_connection(general) for _ in range(pools.HISTORY_READS_MAX)]
    for holder in holders:
        await holder.__aenter__()

    with pytest.raises(DatabaseBusyError):
        async with history_read_connection(general, timeout=0.05):
            pass

    for holder in holders:
        await holder.__aexit__(None, None, None)
    # Its turn was not kept: every slot is free again.
    async with contextlib.AsyncExitStack() as stack:
        for _ in range(pools.HISTORY_READS_MAX):
            await stack.enter_async_context(history_read_connection(general, timeout=0.05))
        assert general.held == pools.HISTORY_READS_MAX


def test_the_wait_is_seconds_not_minutes():
    assert 1 <= pools.REQUEST_ACQUIRE_TIMEOUT_SEC <= 5
    # A request-pool statement gone slow gives its connection back in seconds:
    # four of them held for the general pool's minute would refuse every request.
    assert 1 <= pools.REQUEST_COMMAND_TIMEOUT_SEC <= 10
    assert pools.REQUEST_COMMAND_TIMEOUT_SEC < pools.COMMAND_TIMEOUT_SEC
    # History reads leave most of the general pool to the log writers.
    assert 1 <= pools.HISTORY_READS_MAX <= pools.GENERAL_POOL_MAX_SIZE // 2
    # With the OpenInfra histories beside them, four connections are still left.
    assert pools.OPENINFRA_HISTORIES_MAX >= 1
    assert (
        pools.GENERAL_POOL_MAX_SIZE - pools.HISTORY_READS_MAX - pools.OPENINFRA_HISTORIES_MAX >= 4
    )
    assert 1 <= pools.HISTORY_READ_WAIT_SEC <= 10
    assert pools.REQUEST_POOL_MAX_SIZE < pools.GENERAL_POOL_MAX_SIZE
    # Both pools together stay far below PostgreSQL's default of 100.
    assert pools.REQUEST_POOL_MAX_SIZE + pools.GENERAL_POOL_MAX_SIZE <= 20


# ---------------------------------------------------------------------------
# Which pool each lookup uses
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", REQUEST_PATH_READS)
async def test_request_path_lookups_use_the_request_pool(name):
    general, request = _Pool("general"), _Pool("request")
    store = PostgresOperationalStore(general, request_pool=request)
    args, kwargs = _call_args(name)

    with contextlib.suppress(Exception):  # the fake rows are not real rows
        await getattr(store, name)(*args, **kwargs)

    assert (request.acquired, general.acquired) == (1, 0)


@pytest.mark.parametrize("name", REQUEST_PATH_READS)
async def test_request_path_lookups_do_not_wait_behind_the_general_pool(name):
    """Every general connection held by slow work: a request is still served."""
    general, request = _Pool("general", size=1), _Pool("request")
    store = PostgresOperationalStore(general, request_pool=request)
    args, kwargs = _call_args(name)

    async with general.acquire():
        with contextlib.suppress(Exception):
            await asyncio.wait_for(getattr(store, name)(*args, **kwargs), timeout=1.0)

    assert request.acquired == 1


async def test_background_and_fire_and_forget_work_stays_on_the_general_pool():
    general, request = _Pool("general"), _Pool("request")
    store = PostgresOperationalStore(general, request_pool=request)

    await store.update_key_last_used(1)
    await store.health_check()
    await store.get_key_owner_for_audit("h")

    assert (request.acquired, general.acquired) == (0, 3)


async def test_without_a_request_pool_the_lookups_use_the_one_pool_with_the_bound(monkeypatch):
    monkeypatch.setattr(pools, "REQUEST_ACQUIRE_TIMEOUT_SEC", 0.05)
    only = _Pool("only", size=1)
    store = PostgresOperationalStore(only)

    await store.session_is_live("u1", "sid")
    assert only.acquired == 1
    async with only.acquire():
        with pytest.raises(DatabaseBusyError):
            await store.session_is_live("u1", "sid")


async def test_an_exhausted_request_pool_refuses_quickly(monkeypatch):
    monkeypatch.setattr(pools, "REQUEST_ACQUIRE_TIMEOUT_SEC", 0.05)
    general, request = _Pool("general"), _Pool("request", size=1)
    store = PostgresOperationalStore(general, request_pool=request)

    async with request.acquire():
        with pytest.raises(DatabaseBusyError):
            await store.get_auth_context_with_spend("hash")


# ---------------------------------------------------------------------------
# DatabasePools opens and closes both
# ---------------------------------------------------------------------------


@pytest.fixture
def created(monkeypatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def fake_create_pool(**kwargs):
        pool = MagicMock(name=f"pool-{len(calls)}")
        pool.close = AsyncMock()
        calls.append({**kwargs, "pool": pool})
        return pool

    monkeypatch.setattr(asyncpg, "create_pool", fake_create_pool)
    return calls


async def test_the_gateway_opens_a_general_and_a_request_pool(created):
    owner = DatabasePools({"host": "db"})

    await owner.initialize()

    sizes = [(c["min_size"], c["max_size"], c["command_timeout"]) for c in created]
    assert sizes == [
        (pools.GENERAL_POOL_MIN_SIZE, pools.GENERAL_POOL_MAX_SIZE, pools.COMMAND_TIMEOUT_SEC),
        (
            pools.REQUEST_POOL_MIN_SIZE,
            pools.REQUEST_POOL_MAX_SIZE,
            pools.REQUEST_COMMAND_TIMEOUT_SEC,
        ),
    ]
    assert (owner.pool, owner.request_pool) == (created[0]["pool"], created[1]["pool"])

    await owner.cleanup()
    created[0]["pool"].close.assert_awaited_once()
    created[1]["pool"].close.assert_awaited_once()
    assert (owner.pool, owner.request_pool) == (None, None)


async def test_closing_does_not_wait_for_a_connection_that_stays_in_use(created, monkeypatch):
    """The rest of the shutdown waits behind the close."""
    monkeypatch.setattr(pools, "CLOSE_TIMEOUT_SEC", 0.01, raising=False)
    owner = DatabasePools({"host": "db"})
    await owner.initialize()
    general, request = (c["pool"] for c in created)
    general.close = AsyncMock(side_effect=asyncio.Event().wait)

    await asyncio.wait_for(owner.cleanup(), timeout=5)

    general.terminate.assert_called_once_with()
    request.close.assert_awaited_once()
    request.terminate.assert_not_called()


async def test_a_failed_start_leaves_no_pool_open(created, monkeypatch):
    """Bootstrap retries a failed start with a fresh call; the first one's pools must close."""

    async def refuse(conn, *, secret):
        raise ConnectionError("database went away")

    monkeypatch.setattr(pools, "validate_or_init_fingerprint", refuse)
    for c in created:
        c["pool"].acquire = MagicMock()
    owner = DatabasePools({"host": "db"}, fence_secret=postgres.FENCE_SECRET)

    with pytest.raises(ConnectionError):
        await owner.initialize()

    assert [c["pool"].close.await_count for c in created] == [1, 1]
    assert (owner.pool, owner.request_pool) == (None, None)


async def test_request_pool_uses_zero_reset_connection_class_only_on_request_pool(created):
    owner = DatabasePools({"host": "db"})

    await owner.initialize()

    assert "connection_class" not in created[0]
    assert created[1]["connection_class"] is pools._RequestPoolConnection
    assert pools._RequestPoolConnection.get_reset_query(object()) == ""
    await owner.cleanup()


_SESSION_STATE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # Statement-level SET without LOCAL (allows SET LOCAL and DML UPDATE ... SET / DO UPDATE SET).
    ("session_SET", re.compile(r"(?:^|;)\s*SET\s+(?!LOCAL\b)", re.IGNORECASE)),
    # Session-scoped advisory locks/unlocks (allows pg_advisory_xact_lock*).
    (
        "session_advisory_lock",
        re.compile(r"\bpg_(?:try_)?advisory_(?:lock|unlock)(?:_shared|_all)?\b", re.IGNORECASE),
    ),
    ("LISTEN_UNLISTEN", re.compile(r"(?:^|;)\s*(?:UN)?LISTEN\b", re.IGNORECASE)),
    ("PREPARE_DEALLOCATE", re.compile(r"(?:^|;)\s*(?:PREPARE|DEALLOCATE)\b", re.IGNORECASE)),
    ("CREATE_TEMP", re.compile(r"\bCREATE\s+(?:TEMP|TEMPORARY)\b", re.IGNORECASE)),
    ("WITH_HOLD_CURSOR", re.compile(r"\bWITH\s+HOLD\b", re.IGNORECASE)),
    ("DISCARD_RESET", re.compile(r"(?:^|;)\s*(?:DISCARD|RESET)\b", re.IGNORECASE)),
)


def _find_session_state_mutations(sql: str) -> list[str]:
    """Return labels of any PostgreSQL session-state mutations found in *sql*."""
    # Strip SQL line comments so prose never causes false positives or hides statements.
    cleaned = re.sub(r"--[^\n]*", " ", sql)
    hits: list[str] = []
    for label, pattern in _SESSION_STATE_PATTERNS:
        if pattern.search(cleaned):
            hits.append(label)
    return hits


def _extract_sql_strings(node: ast.AST, module_constants: dict[str, str]) -> list[str]:
    """Extract literal, f-string, and referenced module-constant SQL strings from *node*."""
    found: list[str] = []

    def _eval_expr(expr: ast.AST) -> str | None:
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return expr.value
        if isinstance(expr, ast.Name) and expr.id in module_constants:
            return module_constants[expr.id]
        if isinstance(expr, ast.JoinedStr):
            parts: list[str] = []
            for val in expr.values:
                if isinstance(val, ast.Constant) and isinstance(val.value, str):
                    parts.append(val.value)
                elif isinstance(val, ast.FormattedValue):
                    resolved = _eval_expr(val.value)
                    parts.append(resolved if resolved is not None else " <expr> ")
            return "".join(parts)
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
            left = _eval_expr(expr.left)
            right = _eval_expr(expr.right)
            if left is not None or right is not None:
                return (left or "") + (right or "")
        return None

    for sub in ast.walk(node):
        if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
            if sub.func.attr in (
                "execute",
                "executemany",
                "fetch",
                "fetchrow",
                "fetchval",
                "prepare",
            ):
                if sub.func.attr == "prepare":
                    found.append("PREPARE <asyncpg.Connection.prepare>")
                if sub.args:
                    sql = _eval_expr(sub.args[0])
                    if sql is not None:
                        found.append(sql)
                    else:
                        # Also capture any nested string constants inside helper call arguments.
                        for inner in ast.walk(sub.args[0]):
                            if isinstance(inner, ast.Constant) and isinstance(inner.value, str):
                                found.append(inner.value)
        elif isinstance(sub, ast.Return) and sub.value is not None:
            sql = _eval_expr(sub.value)
            if sql is not None:
                found.append(sql)
    return found


def _collect_module_string_constants(tree: ast.Module) -> dict[str, str]:
    """Resolve top-level string/f-string/concatenated SQL constants in *tree*."""
    constants: dict[str, str] = {}

    def _resolve(expr: ast.AST) -> str | None:
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return expr.value
        if isinstance(expr, ast.Name) and expr.id in constants:
            return constants[expr.id]
        if isinstance(expr, ast.JoinedStr):
            parts: list[str] = []
            for val in expr.values:
                if isinstance(val, ast.Constant) and isinstance(val.value, str):
                    parts.append(val.value)
                elif isinstance(val, ast.FormattedValue):
                    parts.append(_resolve(val.value) or " <expr> ")
            return "".join(parts)
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
            left = _resolve(expr.left)
            right = _resolve(expr.right)
            if left is not None or right is not None:
                return (left or "") + (right or "")
        return None

    for stmt in tree.body:
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
        ):
            val = _resolve(stmt.value)
            if val is not None:
                constants[stmt.targets[0].id] = val
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.value is not None
        ):
            val = _resolve(stmt.value)
            if val is not None:
                constants[stmt.target.id] = val
    return constants


def _uses_request_pool(context_expr: ast.AST) -> bool:
    """True when an ``async with`` context expression checks out a ``request_pool`` connection."""
    if not isinstance(context_expr, ast.Call):
        return False
    func = context_expr.func
    if isinstance(func, ast.Attribute) and func.attr == "_request_connection":
        return True
    if isinstance(func, ast.Name) and func.id == "request_connection":
        # Ignore callers passing ``self._pool`` (general pool); inspect only ``request_pool``.
        for arg in [*context_expr.args, *(kw.value for kw in context_expr.keywords)]:
            if isinstance(arg, ast.Attribute) and arg.attr in ("request_pool", "_request_pool"):
                return True
            if isinstance(arg, ast.Name) and arg.id in ("request_pool", "_request_pool"):
                return True
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "acquire"
        and isinstance(func.value, ast.Attribute)
        and func.value.attr in ("request_pool", "_request_pool")
    )


def test_session_state_mutation_detector_catches_forbidden_and_allows_safe_sql():
    """Verify the SQL anti-contamination scanner catches every forbidden mutation and allows safe SQL."""
    forbidden_samples = [
        ("SET lock_timeout = '50ms'", "session_SET"),
        ("SET SESSION search_path = public", "session_SET"),
        ("SET TIME ZONE 'UTC'", "session_SET"),
        ("SET ROLE other_role", "session_SET"),
        ("BEGIN; SET statement_timeout = '1s'", "session_SET"),
        ("SELECT pg_advisory_lock(123)", "session_advisory_lock"),
        ("SELECT pg_advisory_lock_shared(123)", "session_advisory_lock"),
        ("SELECT pg_try_advisory_lock(123)", "session_advisory_lock"),
        ("SELECT pg_advisory_unlock_all()", "session_advisory_lock"),
        ("LISTEN channel_a", "LISTEN_UNLISTEN"),
        ("UNLISTEN *", "LISTEN_UNLISTEN"),
        ("PREPARE my_plan AS SELECT 1", "PREPARE_DEALLOCATE"),
        ("DEALLOCATE my_plan", "PREPARE_DEALLOCATE"),
        ("CREATE TEMP TABLE scratch (id int)", "CREATE_TEMP"),
        ("CREATE TEMPORARY TABLE scratch (id int)", "CREATE_TEMP"),
        ("DECLARE c CURSOR WITH HOLD FOR SELECT 1", "WITH_HOLD_CURSOR"),
        ("DISCARD ALL", "DISCARD_RESET"),
        ("RESET lock_timeout", "DISCARD_RESET"),
    ]
    for sql, expected in forbidden_samples:
        hits = _find_session_state_mutations(sql)
        assert expected in hits, f"Expected {expected} for {sql!r}, got {hits}"

    safe_samples = [
        "SELECT id FROM users WHERE id = $1",
        (
            "BEGIN ISOLATION LEVEL READ COMMITTED; "
            "SET LOCAL lock_timeout = '500ms'; "
            "SET LOCAL statement_timeout = '500ms'; "
            "SET LOCAL idle_in_transaction_session_timeout = '500ms'"
        ),
        "SELECT pg_advisory_xact_lock($1, $2)",
        "SELECT pg_advisory_xact_lock_shared($1)",
        "UPDATE users SET status = 'active' WHERE id = $1",
        "INSERT INTO t (k, v) VALUES ($1, $2) ON CONFLICT (k) DO UPDATE SET v = EXCLUDED.v",
        "SELECT * FROM t LIMIT 10 OFFSET 20",
    ]
    for sql in safe_samples:
        assert _find_session_state_mutations(sql) == [], f"Unexpected hit on safe SQL: {sql!r}"


def test_request_pool_callers_never_mutate_session_state():
    """Static guard: no ``request_pool`` checkout in ``apps/backend/`` may mutate session state.

    ``_RequestPoolConnection.get_reset_query()`` returns ``""`` to eliminate the
    per-checkout ``RESET ALL`` round-trip. This test scans every ``request_pool``
    / ``_request_connection`` call site across ``apps/backend/`` (including
    transitive ``shared_spend`` and ``erasure_fence`` helpers) so any future
    session-level ``SET``, session advisory lock, ``LISTEN``, ``PREPARE``,
    temp table, or ``WITH HOLD`` cursor fails CI immediately.
    """
    backend_root = Path(__file__).resolve().parents[4] / "apps" / "backend"
    assert backend_root.is_dir(), backend_root

    # Audited helpers invoked with a ``request_pool`` connection inside a checkout block.
    audited_helpers: dict[str, tuple[str, tuple[str, ...]]] = {
        "admit_on": (
            "serving/shared_spend/store.py",
            ("admit_on", "_timeouts_sql"),
        ),
        "lock_fence_keys_shared": (
            "serving/storage/erasure_fence.py",
            ("lock_fence_keys_shared",),
        ),
    }

    discovered_sites: list[str] = []
    violations: list[str] = []

    def _scan_function_in_file(rel_file: str, func_names: tuple[str, ...]) -> None:
        src_path = backend_root / rel_file
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
        consts = _collect_module_string_constants(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name in func_names:
                for sql in _extract_sql_strings(node, consts):
                    hits = _find_session_state_mutations(sql)
                    if hits:
                        violations.append(
                            f"{rel_file}:{node.lineno} ({node.name}): {hits} in {sql!r}"
                        )

    for py_file in sorted(backend_root.rglob("*.py")):
        rel = py_file.relative_to(backend_root).as_posix()
        src = py_file.read_text(encoding="utf-8")
        if "request_pool" not in src and "_request_connection" not in src:
            continue
        tree = ast.parse(src, filename=str(py_file))
        consts = _collect_module_string_constants(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.AsyncWith):
                continue
            for item in node.items:
                if not _uses_request_pool(item.context_expr):
                    continue
                discovered_sites.append(f"{rel}:{node.lineno}")
                conn_name = (
                    item.optional_vars.id if isinstance(item.optional_vars, ast.Name) else None
                )
                for sql in _extract_sql_strings(node, consts):
                    hits = _find_session_state_mutations(sql)
                    if hits:
                        violations.append(f"{rel}:{node.lineno}: {hits} in {sql!r}")
                # Check any helper function/method called with ``conn`` inside the block.
                if conn_name is not None:
                    for sub in ast.walk(node):
                        if not isinstance(sub, ast.Call):
                            continue
                        passes_conn = any(
                            isinstance(arg, ast.Name) and arg.id == conn_name
                            for arg in [*sub.args, *(kw.value for kw in sub.keywords)]
                        )
                        if not passes_conn:
                            continue
                        callee = (
                            sub.func.attr
                            if isinstance(sub.func, ast.Attribute)
                            else sub.func.id
                            if isinstance(sub.func, ast.Name)
                            else "<dynamic>"
                        )
                        if callee in audited_helpers:
                            helper_file, helper_funcs = audited_helpers[callee]
                            _scan_function_in_file(helper_file, helper_funcs)
                        else:
                            violations.append(
                                f"{rel}:{sub.lineno}: unaudited helper {callee!r} receives request_pool conn; "
                                "audit for session-state safety and add to audited_helpers"
                            )

    # Also scan lock_fence_keys_shared directly (called from admit_on).
    _scan_function_in_file("serving/storage/erasure_fence.py", ("lock_fence_keys_shared",))

    assert len(discovered_sites) >= 18, (
        f"Expected >= 18 request_pool checkout sites across apps/backend/, found {discovered_sites}"
    )
    assert any("serving/shared_spend/ledger.py:" in s for s in discovered_sites)
    assert any("serving/storage/postgres_operational.py:" in s for s in discovered_sites)
    assert any("serving/storage/organizations.py:" in s for s in discovered_sites)
    assert any("serving/storage/two_factor.py:" in s for s in discovered_sites)
    assert violations == [], "Session-state mutation risk on request_pool:\n" + "\n".join(
        violations
    )
