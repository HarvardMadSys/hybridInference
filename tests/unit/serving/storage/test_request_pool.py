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
        "get_key_spend_amount": ([1], {}),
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

_SET_CONFIG_CALL_RE = re.compile(r"\bset_config\s*\(", re.IGNORECASE)
_LITERAL_SQL_TRUE = frozenset({"true", "'t'", "'true'", "1", "'1'"})
_SQL_CONN_METHODS = frozenset(
    {"execute", "executemany", "fetch", "fetchrow", "fetchval", "prepare"}
)


def _split_top_level_sql_args(arg_str: str) -> list[str]:
    """Split SQL function arguments at top-level commas, respecting quotes and nested parens."""
    args: list[str] = []
    cur: list[str] = []
    depth = 0
    in_single_quote = False
    i = 0
    n = len(arg_str)
    while i < n:
        ch = arg_str[i]
        if in_single_quote:
            cur.append(ch)
            if ch == "'":
                if i + 1 < n and arg_str[i + 1] == "'":
                    cur.append("'")
                    i += 1
                else:
                    in_single_quote = False
        elif ch == "'":
            in_single_quote = True
            cur.append(ch)
        elif ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            depth -= 1
            cur.append(ch)
        elif ch == "," and depth == 0:
            args.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail or args:
        args.append(tail)
    return args


def _has_non_local_set_config(cleaned_sql: str) -> bool:
    """Return True if *cleaned_sql* calls ``set_config(...)`` without a literal true 3rd arg."""
    for match in _SET_CONFIG_CALL_RE.finditer(cleaned_sql):
        start = match.end()
        depth = 1
        in_single_quote = False
        i = start
        n = len(cleaned_sql)
        while i < n and depth > 0:
            ch = cleaned_sql[i]
            if in_single_quote:
                if ch == "'":
                    if i + 1 < n and cleaned_sql[i + 1] == "'":
                        i += 1
                    else:
                        in_single_quote = False
            elif ch == "'":
                in_single_quote = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            i += 1
        if depth != 0:
            return True
        inner = cleaned_sql[start : i - 1]
        args = _split_top_level_sql_args(inner)
        if len(args) != 3:
            return True
        if args[2].strip().lower() not in _LITERAL_SQL_TRUE:
            return True
    return False


def _find_session_state_mutations(sql: str) -> list[str]:
    """Return labels of any PostgreSQL session-state mutations found in *sql*."""
    # Strip SQL line and block comments so prose never causes false positives or hides statements.
    cleaned = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    cleaned = re.sub(r"--[^\n]*", " ", cleaned)
    hits: list[str] = []
    for label, pattern in _SESSION_STATE_PATTERNS:
        if pattern.search(cleaned):
            hits.append(label)
    if _has_non_local_set_config(cleaned):
        hits.append("session_set_config")
    return hits


def _eval_sql_expr(
    expr: ast.AST,
    local_bindings: dict[str, tuple[list[str], bool]],
    module_constants: dict[str, str],
) -> tuple[list[str], bool]:
    """Evaluate a SQL AST expression into ``(candidate_sql_strings, is_unresolved)``."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return [expr.value], False
    if isinstance(expr, ast.Name):
        if expr.id in local_bindings:
            vals, unresolved = local_bindings[expr.id]
            return list(vals), unresolved
        if expr.id in module_constants:
            return [module_constants[expr.id]], False
        return [], True
    if isinstance(expr, ast.JoinedStr):
        combinations: list[str] = [""]
        any_unresolved = False
        for val in expr.values:
            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                combinations = [prefix + val.value for prefix in combinations]
            elif isinstance(val, ast.FormattedValue):
                sub_vals, sub_unres = _eval_sql_expr(val.value, local_bindings, module_constants)
                if sub_unres or not sub_vals:
                    any_unresolved = True
                choices = sub_vals if sub_vals else [" <expr> "]
                combinations = [prefix + choice for prefix in combinations for choice in choices]
        return combinations, any_unresolved
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        left_vals, left_unres = _eval_sql_expr(expr.left, local_bindings, module_constants)
        right_vals, right_unres = _eval_sql_expr(expr.right, local_bindings, module_constants)
        if left_vals and right_vals:
            return [lv + rv for lv in left_vals for rv in right_vals], (left_unres or right_unres)
        if left_vals:
            return [lv + " <expr> " for lv in left_vals], True
        if right_vals:
            return [" <expr> " + rv for rv in right_vals], True
        return [], True
    if isinstance(expr, ast.IfExp):
        body_vals, body_unres = _eval_sql_expr(expr.body, local_bindings, module_constants)
        else_vals, else_unres = _eval_sql_expr(expr.orelse, local_bindings, module_constants)
        return [*body_vals, *else_vals], (body_unres or else_unres)
    return [], True


def _collect_local_string_bindings(
    node: ast.AST,
    module_constants: dict[str, str],
) -> dict[str, tuple[list[str], bool]]:
    """Collect local variable string assignments inside *node* (multi-step + branches)."""
    bindings: dict[str, tuple[list[str], bool]] = {}

    def _record(name: str, vals: list[str], unresolved: bool) -> None:
        prev_vals, prev_unres = bindings.get(name, ([], False))
        merged = list(prev_vals)
        for v in vals:
            if v not in merged:
                merged.append(v)
        bindings[name] = (merged, prev_unres or unresolved)

    # Fixed-point over local assignments so multi-step bindings (a = ...; b = a + ...) resolve.
    for _ in range(4):
        before = {k: (list(v[0]), v[1]) for k, v in bindings.items()}
        for sub in ast.walk(node):
            if isinstance(sub, ast.Assign):
                vals, unres = _eval_sql_expr(sub.value, bindings, module_constants)
                for target in sub.targets:
                    if isinstance(target, ast.Name):
                        _record(target.id, vals, unres)
            elif (
                isinstance(sub, ast.AnnAssign)
                and isinstance(sub.target, ast.Name)
                and sub.value is not None
            ):
                vals, unres = _eval_sql_expr(sub.value, bindings, module_constants)
                _record(sub.target.id, vals, unres)
            elif (
                isinstance(sub, ast.AugAssign)
                and isinstance(sub.target, ast.Name)
                and isinstance(sub.op, ast.Add)
            ):
                prev_vals, prev_unres = bindings.get(sub.target.id, ([], True))
                add_vals, add_unres = _eval_sql_expr(sub.value, bindings, module_constants)
                if prev_vals and add_vals:
                    _record(
                        sub.target.id,
                        [pv + av for pv in prev_vals for av in add_vals],
                        prev_unres or add_unres,
                    )
                else:
                    _record(sub.target.id, add_vals, True)
        if bindings == before:
            break
    return bindings


def _extract_sql_calls(
    node: ast.AST,
    module_constants: dict[str, str],
    *,
    local_bindings: dict[str, tuple[list[str], bool]] | None = None,
) -> tuple[list[str], list[tuple[int, str]]]:
    """Return ``(resolved_sql_strings, unresolved_calls)`` for SQL calls inside *node*.

    Resolves string literals, f-strings, string concatenations, module-level
    constants, and function-local variable bindings. Any SQL argument passed to
    ``conn.execute`` / ``fetch*`` / ``executemany`` that cannot be resolved
    statically is reported in ``unresolved_calls`` as ``(lineno, ast.unparse(arg))``.
    """
    bindings = (
        local_bindings
        if local_bindings is not None
        else _collect_local_string_bindings(node, module_constants)
    )
    found: list[str] = []
    unresolved_calls: list[tuple[int, str]] = []

    for sub in ast.walk(node):
        if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
            if sub.func.attr in _SQL_CONN_METHODS:
                if sub.func.attr == "prepare":
                    found.append("PREPARE <asyncpg.Connection.prepare>")
                query_expr: ast.AST | None = sub.args[0] if sub.args else None
                if query_expr is None:
                    for kw in sub.keywords:
                        if kw.arg == "query":
                            query_expr = kw.value
                            break
                if query_expr is not None:
                    vals, unresolved = _eval_sql_expr(query_expr, bindings, module_constants)
                    found.extend(vals)
                    if unresolved:
                        unresolved_calls.append((sub.lineno, ast.unparse(query_expr)))
                        # Still capture any nested literal SQL fragments inside dynamic expressions.
                        for inner in ast.walk(query_expr):
                            if isinstance(inner, ast.Constant) and isinstance(inner.value, str):
                                found.append(inner.value)
                elif any(kw.arg is None for kw in sub.keywords):
                    unresolved_calls.append((sub.lineno, ast.unparse(sub)))
        elif isinstance(sub, ast.Return) and sub.value is not None:
            vals, _ = _eval_sql_expr(sub.value, bindings, module_constants)
            found.extend(vals)
    return found, unresolved_calls


def _extract_sql_strings(node: ast.AST, module_constants: dict[str, str]) -> list[str]:
    """Extract literal, f-string, local-variable, and module-constant SQL strings from *node*."""
    found, _ = _extract_sql_calls(node, module_constants)
    return found


def _collect_module_string_constants(
    tree: ast.Module,
    *,
    known_constants: dict[str, str] | None = None,
    audited_builders: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Resolve top-level string/f-string/concatenated SQL constants in *tree*.

    Fails closed: if any operand of ``+`` or any interpolated expression in an
    f-string cannot be statically resolved (or invokes an unaudited helper),
    the assignment is NOT registered as a resolved constant so downstream SQL
    calls referencing it are flagged as unresolvable dynamic SQL.
    """
    constants: dict[str, str] = dict(known_constants or {})
    builders = audited_builders or {}

    def _resolve_arg(expr: ast.AST) -> Any:
        val = _resolve(expr)
        if val is not None:
            return val
        if isinstance(expr, ast.Tuple):
            items = [_resolve_arg(elt) for elt in expr.elts]
            if all(item is not None for item in items):
                return tuple(items)
        return None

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
                    resolved = _resolve(val.value)
                    if resolved is None:
                        return None
                    parts.append(resolved)
                else:
                    return None
            return "".join(parts)
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
            left = _resolve(expr.left)
            right = _resolve(expr.right)
            if left is not None and right is not None:
                return left + right
            return None
        if isinstance(expr, ast.Call):
            if (
                isinstance(expr.func, ast.Attribute)
                and expr.func.attr == "replace"
                and len(expr.args) == 2
                and not expr.keywords
            ):
                base_str = _resolve(expr.func.value)
                old_str = _resolve(expr.args[0])
                new_str = _resolve(expr.args[1])
                if base_str is not None and old_str is not None and new_str is not None:
                    return base_str.replace(old_str, new_str)
            elif isinstance(expr.func, ast.Attribute) and expr.func.attr == "format":
                base_str = _resolve(expr.func.value)
                if base_str is not None and not expr.args and all(kw.arg for kw in expr.keywords):
                    kw_vals = {kw.arg: _resolve(kw.value) for kw in expr.keywords if kw.arg}
                    if all(v is not None for v in kw_vals.values()):
                        return base_str.format(**kw_vals)
            elif isinstance(expr.func, ast.Name) and expr.func.id in builders:
                pos_args = [_resolve_arg(arg) for arg in expr.args]
                kw_args = {kw.arg: _resolve_arg(kw.value) for kw in expr.keywords if kw.arg}
                if (
                    all(a is not None for a in pos_args)
                    and len(kw_args) == len(expr.keywords)
                    and all(v is not None for v in kw_args.values())
                ):
                    result = builders[expr.func.id](*pos_args, **kw_args)
                    if isinstance(result, str):
                        return result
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


def _iter_enclosing_functions(
    tree: ast.AST,
) -> list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    """Return ``(qualname, func_node)`` pairs for all functions/methods in *tree*."""
    out: list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]] = []

    def _visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                _visit(child, f"{prefix}{child.name}.")
            elif isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                qual = f"{prefix}{child.name}"
                out.append((qual, child))
                _visit(child, f"{qual}.")

    _visit(tree, "")
    return out


def test_session_state_mutation_detector_catches_forbidden_and_allows_safe_sql():
    """Verify the SQL anti-contamination scanner catches every forbidden mutation and allows safe SQL."""
    forbidden_samples = [
        ("SET lock_timeout = '50ms'", "session_SET"),
        ("SET SESSION search_path = public", "session_SET"),
        ("SET TIME ZONE 'UTC'", "session_SET"),
        ("SET ROLE other_role", "session_SET"),
        ("BEGIN; SET statement_timeout = '1s'", "session_SET"),
        ("SELECT set_config('TimeZone', 'UTC', false)", "session_set_config"),
        ("SELECT set_config('statement_timeout', '50ms', 'f')", "session_set_config"),
        ("SELECT set_config('statement_timeout', '50ms', 'false')", "session_set_config"),
        ("SELECT set_config('statement_timeout', '50ms', 0)", "session_set_config"),
        ("SELECT set_config('statement_timeout', '50ms', $3)", "session_set_config"),
        ("SELECT set_config('statement_timeout', '50ms')", "session_set_config"),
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
        "SELECT set_config('statement_timeout', '50ms', true)",
        "SELECT set_config('lock_timeout', '500ms', 'true')",
        "SELECT set_config('lock_timeout', '500ms', 't')",
        "SELECT set_config('lock_timeout', '500ms', 1)",
        "SELECT pg_advisory_xact_lock($1, $2)",
        "SELECT pg_advisory_xact_lock_shared($1)",
        "UPDATE users SET status = 'active' WHERE id = $1",
        "INSERT INTO t (k, v) VALUES ($1, $2) ON CONFLICT (k) DO UPDATE SET v = EXCLUDED.v",
        "SELECT * FROM t LIMIT 10 OFFSET 20",
    ]
    for sql in safe_samples:
        assert _find_session_state_mutations(sql) == [], f"Unexpected hit on safe SQL: {sql!r}"


def test_ast_guard_resolves_local_variables_and_flags_unresolvable_dynamic_sql():
    """Guard resolves local SQL bindings (including multi-step/branch) and flags dynamic SQL."""
    # 1. Direct literal SET TIME ZONE
    s1 = _extract_sql_strings(ast.parse("await conn.execute(\"SET TIME ZONE 'UTC'\")"), {})
    assert any("session_SET" in _find_session_state_mutations(x) for x in s1)

    # 2. Direct set_config(..., false)
    s2 = _extract_sql_strings(
        ast.parse("await conn.fetchval(\"SELECT set_config('TimeZone', 'UTC', false)\")"), {}
    )
    assert any("session_set_config" in _find_session_state_mutations(x) for x in s2)

    # 3. Local variable binding + multi-step concatenation
    src_local = """
async def f(conn):
    prefix = "SET TIME "
    sql = prefix + "ZONE 'UTC'"
    await conn.execute(sql)
"""
    resolved_local, unresolved_local = _extract_sql_calls(ast.parse(src_local), {})
    assert unresolved_local == []
    assert any("session_SET" in _find_session_state_mutations(x) for x in resolved_local)

    # 4. Single-step local variable (top-level snippet, as used by static probes)
    s_top = _extract_sql_strings(
        ast.parse("sql = \"SET TIME ZONE 'UTC'\"\nawait conn.execute(sql)"), {}
    )
    assert any("session_SET" in _find_session_state_mutations(x) for x in s_top)

    # 5. Unresolvable dynamic SQL (parameter or arbitrary helper call) must be flagged
    src_dynamic = """
async def g(conn, dynamic_query):
    await conn.execute(dynamic_query)
    await conn.fetchval(build_unknown_sql())
"""
    _, unresolved_dyn = _extract_sql_calls(ast.parse(src_dynamic), {})
    assert [expr for _, expr in unresolved_dyn] == ["dynamic_query", "build_unknown_sql()"]

    # 6. Keyword query=... and dynamic f-strings (direct and via local variable) must be flagged
    for dynamic_src in (
        "await conn.fetch(query=build_query())",
        'await conn.fetch(f"SELECT {columns} FROM users")',
        'sql = f"{build_query()}"\nawait conn.fetch(sql)',
        "await conn.fetch(build_query())",
    ):
        _, unresolved_case = _extract_sql_calls(ast.parse(dynamic_src), {})
        assert unresolved_case, f"Expected unresolved dynamic SQL for {dynamic_src!r}"

    # 7. Keyword query=... with forbidden literal SQL must also be caught
    kw_sql, kw_unres = _extract_sql_calls(
        ast.parse("await conn.execute(query=\"SET TIME ZONE 'UTC'\")"), {}
    )
    assert kw_unres == []
    assert any("session_SET" in _find_session_state_mutations(x) for x in kw_sql)


def test_request_pool_callers_never_mutate_session_state():
    """Static guard: no ``request_pool`` checkout in ``apps/backend/`` may mutate session state.

    ``_RequestPoolConnection.get_reset_query()`` returns ``""`` to eliminate the
    per-checkout ``RESET ALL`` round-trip. This test scans every ``request_pool``
    / ``_request_connection`` call site across ``apps/backend/`` (including
    transitive ``shared_spend`` and ``erasure_fence`` helpers), resolves module
    constants and function-local SQL variables, and fails on any forbidden
    session mutation OR any unresolvable dynamic SQL not pinned in the audited
    callsite allowlist.
    """
    backend_root = Path(__file__).resolve().parents[4] / "apps" / "backend"
    assert backend_root.is_dir(), backend_root

    from serving.storage.erasure_fence import ERASURE_FENCE_TABLE
    from serving.storage.organizations import member_quota_join, suspended_for
    from serving.storage.postgres_operational import _preferences_subset
    from serving.storage.user_tags import user_tags_join

    known_module_constants: dict[str, str] = {
        "ERASURE_FENCE_TABLE": ERASURE_FENCE_TABLE,
    }
    audited_sql_builders: dict[str, Any] = {
        "user_tags_join": user_tags_join,
        "member_quota_join": member_quota_join,
        "suspended_for": suspended_for,
        "_preferences_subset": _preferences_subset,
    }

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

    # Expression-pinned allowlist for audited dynamic SQL sites whose interpolated SQL
    # fragment helpers/constants are themselves statically scanned below (keyed strictly
    # by (relpath, qualname, expr_src) with zero wildcard or function-wide exemptions).
    audited_dynamic_sql: dict[tuple[str, str, str], str] = {
        (
            "serving/shared_spend/store.py",
            "SharedSpendStore.admit_on",
            "_timeouts_sql(budget_ms)",
        ): "Calls _timeouts_sql(budget_ms) (BEGIN + SET LOCAL timeouts only; scanned statically).",
        (
            "serving/storage/organizations.py",
            "PostgresOrganizationsMixin.get_suspended_organization",
            'f"SELECT o.id AS organization_id, o.name AS organization_name '
            "FROM org_memberships om JOIN orgs o ON o.id = om.organization_id "
            "JOIN users u ON u.id = om.user_id "
            "WHERE om.user_id = $1 AND {suspended_for('o', 'u')}\"",
        ): "Pure SELECT interpolating suspended_for('o', 'u') predicate (scanned statically).",
        (
            "serving/storage/organizations.py",
            "PostgresOrganizationsMixin.get_organization_spend_scope",
            'f"SELECT o.id AS organization_id, o.name AS organization_name, '
            "o.monthly_limit_usd AS organization_limit_usd, "
            "o.monthly_limit_amount AS organization_limit_amount, "
            "mq.usd AS quota_monthly_cost_usd, mq.amount AS quota_monthly_cost_amount, "
            "COALESCE(oc.cost_usd, 0) AS organization_spent_month_usd, "
            "COALESCE(oc.cost_amount, 0) AS organization_spent_month_amount, "
            "{suspended_for('o', 'u')} AS organization_suspended "
            "FROM org_memberships om JOIN orgs o ON o.id = om.organization_id "
            "JOIN users u ON u.id = om.user_id "
            "{_own_quota_join('om.user_id')}{_MEMBER_QUOTA_JOIN}"
            "LEFT JOIN spend_counters oc ON oc.scope_id = 'o:' || o.id  "
            "AND oc.period = 'm:' || to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM') "
            'WHERE om.user_id = $1"',
        ): "Pure SELECT interpolating suspended_for and _own_quota_join (both scanned statically).",
        (
            "serving/storage/postgres_operational.py",
            "PostgresOperationalStore.get_user_by_id",
            "f'SELECT {_USER_SELECT}, ut.tag_policies FROM users {_USER_TAGS_JOIN} WHERE id = $1'",
        ): "Pure SELECT interpolating _USER_SELECT and audited _USER_TAGS_JOIN constant (scanned statically).",
    }
    # As this Python writes them: patch releases of 3.12 quote an f-string differently.
    audited_dynamic_sql = {
        (rel_file, qualname, ast.unparse(ast.parse(expr_src, mode="eval"))): reason
        for (rel_file, qualname, expr_src), reason in audited_dynamic_sql.items()
    }

    discovered_sites: list[str] = []
    violations: list[str] = []

    def _scan_function_in_file(rel_file: str, func_names: tuple[str, ...]) -> None:
        src_path = backend_root / rel_file
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
        consts = _collect_module_string_constants(
            tree,
            known_constants=known_module_constants,
            audited_builders=audited_sql_builders,
        )
        for qualname, fn in _iter_enclosing_functions(tree):
            if fn.name not in func_names:
                continue
            sqls, unresolved = _extract_sql_calls(fn, consts)
            for sql in sqls:
                hits = _find_session_state_mutations(sql)
                if hits:
                    violations.append(f"{rel_file}:{fn.lineno} ({qualname}): {hits} in {sql!r}")
            for lineno, expr_src in unresolved:
                if (rel_file, qualname, expr_src) not in audited_dynamic_sql:
                    violations.append(
                        f"{rel_file}:{lineno} ({qualname}): unresolvable dynamic SQL {expr_src!r} "
                        "on request_pool connection"
                    )

    for py_file in sorted(backend_root.rglob("*.py")):
        rel = py_file.relative_to(backend_root).as_posix()
        src = py_file.read_text(encoding="utf-8")
        if "request_pool" not in src and "_request_connection" not in src:
            continue
        tree = ast.parse(src, filename=str(py_file))
        consts = _collect_module_string_constants(
            tree,
            known_constants=known_module_constants,
            audited_builders=audited_sql_builders,
        )
        for qualname, fn in _iter_enclosing_functions(tree):
            fn_locals = _collect_local_string_bindings(fn, consts)
            for node in ast.walk(fn):
                if not isinstance(node, ast.AsyncWith):
                    continue
                for item in node.items:
                    if not _uses_request_pool(item.context_expr):
                        continue
                    discovered_sites.append(f"{rel}:{node.lineno}")
                    conn_name = (
                        item.optional_vars.id if isinstance(item.optional_vars, ast.Name) else None
                    )
                    sqls, unresolved = _extract_sql_calls(node, consts, local_bindings=fn_locals)
                    for sql in sqls:
                        hits = _find_session_state_mutations(sql)
                        if hits:
                            violations.append(
                                f"{rel}:{node.lineno} ({qualname}): {hits} in {sql!r}"
                            )
                    for lineno, expr_src in unresolved:
                        if (rel, qualname, expr_src) not in audited_dynamic_sql:
                            violations.append(
                                f"{rel}:{lineno} ({qualname}): unresolvable dynamic SQL "
                                f"{expr_src!r} on request_pool connection"
                            )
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
                                    f"{rel}:{sub.lineno} ({qualname}): unaudited helper {callee!r} "
                                    "receives request_pool conn; audit for session-state safety "
                                    "and add to audited_helpers"
                                )

    # Also scan transitive/interpolated SQL helpers and imported SQL constants directly.
    _scan_function_in_file("serving/storage/erasure_fence.py", ("lock_fence_keys_shared",))
    _scan_function_in_file(
        "serving/storage/organizations.py",
        ("_own_quota_join", "member_quota_join", "suspended_for"),
    )
    _scan_function_in_file("serving/storage/postgres_operational.py", ("_preferences_subset",))
    _scan_function_in_file("serving/storage/user_tags.py", ("user_tags_join",))
    user_tags_tree = ast.parse(
        (backend_root / "serving/storage/user_tags.py").read_text(encoding="utf-8"),
        filename="serving/storage/user_tags.py",
    )
    for const_name, const_sql in _collect_module_string_constants(user_tags_tree).items():
        hits = _find_session_state_mutations(const_sql)
        if hits:
            violations.append(
                f"serving/storage/user_tags.py ({const_name}): {hits} in {const_sql!r}"
            )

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


def test_request_pool_static_guard_rejects_injected_dynamic_sql_and_constants(monkeypatch):
    """Negative self-test: dynamic SQL inside audited helpers or module constants is rejected."""
    backend_serving = Path(__file__).resolve().parents[4] / "apps" / "backend" / "serving"
    orig_read_text = Path.read_text

    def _assert_rejected(rel_file: str, before: str, after: str) -> None:
        target = backend_serving / rel_file
        assert orig_read_text(target, encoding="utf-8").count(before) == 1

        def _injected(self: Path, *args: Any, **kwargs: Any) -> str:
            text = orig_read_text(self, *args, **kwargs)
            return text.replace(before, after) if self == target else text

        monkeypatch.setattr(Path, "read_text", _injected)
        try:
            with pytest.raises(AssertionError, match="unresolvable dynamic SQL"):
                test_request_pool_callers_never_mutate_session_state()
        finally:
            monkeypatch.setattr(Path, "read_text", orig_read_text)

    # 1. Control: unknown dynamic SQL in a standard request-path lookup.
    orig_call = "row = await conn.fetchrow(_AUTH_CONTEXT_WITH_SPEND_SQL, key_hash, rate)"
    injected_call = "await conn.fetchval(build_unknown_sql())"
    _assert_rejected(
        "storage/postgres_operational.py",
        orig_call,
        f"{orig_call}\n            {injected_call}",
    )

    # 2. Audited helper: extra dynamic SQL inside SharedSpendStore.admit_on must NOT ride
    #    on _timeouts_sql(budget_ms)'s expression-pinned exemption.
    _assert_rejected(
        "shared_spend/store.py",
        "await conn.execute(_timeouts_sql(budget_ms))",
        f"await conn.execute(_timeouts_sql(budget_ms))\n        {injected_call}",
    )

    # 3. Dynamic concatenation in a module SQL constant must fail closed (BinOp Add).
    _assert_rejected(
        "storage/postgres_operational.py",
        "_AUTH_CONTEXT_WITH_SPEND_SQL = (",
        "_AUTH_CONTEXT_WITH_SPEND_SQL = build_unknown_sql() + (",
    )

    # 4. Dynamic f-string interpolation in a module SQL constant must fail closed (JoinedStr).
    _assert_rejected(
        "storage/postgres_operational.py",
        '"LEFT JOIN user_daily_cost s "',
        'f"LEFT JOIN user_daily_cost s {build_unknown_sql()} "',
    )
