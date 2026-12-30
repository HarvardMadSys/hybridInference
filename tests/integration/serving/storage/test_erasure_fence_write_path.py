"""The statements an ``api_logs`` write sends under the erasure fence (issue #1421).

A write that names an account takes the shared locks in one statement and reads
the fence in the next -- the same statement as its INSERT -- then commits: four
round trips, where the lock per key and a separate fence SELECT took five or
six. A write that names no account is one INSERT. The fence must be read in a
statement started after the locks were granted: one that waited for the lock
still sees the fence as it was before the hard delete committed.

``test_erasure_fence_races.py`` holds the protocol's other orderings.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any

import pytest
import pytest_asyncio

from serving.storage.erasure_fence import (
    establish_erasure_fence,
    fence_account_advisory_key,
    fence_account_digest,
    lock_fence_keys_shared,
)
from serving.storage.postgres_log import PostgresLogStore
from tests.fixtures import postgres

pytestmark = [pytest.mark.dbtest]

_SECRET = postgres.FENCE_SECRET
_DELETED = "u-fwp-deleted"
_OTHER = "u-fwp-other"


@pytest_asyncio.fixture
async def pool():
    """A pool on the test database, with no tombstones and none of this file's rows."""
    pool = await postgres.create_pool(min_size=2, max_size=6)
    store = PostgresLogStore(pool, fence_secret=_SECRET)
    await store.initialize()

    async def _wipe() -> None:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM api_logs WHERE request_id LIKE 'req-fwp-%'")
            await conn.execute("DELETE FROM erasure_fence")

    await _wipe()
    try:
        yield pool
    finally:
        await _wipe()
        await pool.close()


class _OneConnection:
    """A pool of one connection that sends nothing on release.

    So every statement logged on the connection was sent by the write itself.
    """

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def acquire(self) -> Any:
        @contextlib.asynccontextmanager
        async def _acquired() -> Any:
            yield self._conn

        return _acquired()


#: What each statement a write sends is, by how it starts.
_KINDS = (
    ("BEGIN", "BEGIN"),
    ("COMMIT", "COMMIT"),
    ("SELECT pg_advisory_xact_lock_shared", "locks"),
    ("SELECT 1 FROM erasure_fence", "fence check"),
    ("WITH fence AS", "fence check and insert"),
    ("WITH batch AS", "fence check and insert"),
    ("INSERT INTO api_logs", "insert"),
)


def _kind(query: str) -> str:
    text = " ".join(query.split())
    return next((kind for start, kind in _KINDS if text.startswith(start)), text)


async def _statements_of(conn: Any, write: Any) -> list[str]:
    """What each statement *conn* sends while *write* runs is, in order."""
    sent: list[str] = []

    def _record(query: Any) -> None:
        sent.append(_kind(query.query))

    conn.add_query_logger(_record)
    try:
        await write
        # Query loggers are called soon after, not during, each statement.
        await asyncio.sleep(0)
    finally:
        conn.remove_query_logger(_record)
    return sent


def _log(store: Any, request_id: str, metadata: dict[str, Any]) -> Any:
    return store.log_request(
        request_id=request_id,
        model_id="m",
        provider="p",
        prompt="hello",
        response={"text": "hi"},
        usage={"prompt_tokens": 1, "completion_tokens": 1},
        latency_ms=10,
        status_code=200,
        metadata=metadata,
    )


async def _logged(pool: Any, request_id: str) -> bool:
    async with pool.acquire() as conn:
        return bool(
            await conn.fetchval("SELECT count(*) FROM api_logs WHERE request_id = $1", request_id)
        )


@pytest.mark.parametrize(
    "metadata",
    [
        {"user_id": _OTHER},
        {"credential_owner_id": _OTHER},
        {"user_id": _OTHER, "credential_owner_id": "u-fwp-owner"},
    ],
    ids=["user", "credential-owner", "both"],
)
async def test_a_write_naming_accounts_is_begin_locks_insert_commit(pool, metadata):
    async with pool.acquire() as conn:
        log = PostgresLogStore(_OneConnection(conn), fence_secret=_SECRET)
        # The first write of each statement also prepares it; count a later one.
        await _log(log, "req-fwp-warm", metadata)

        sent = await _statements_of(conn, _log(log, "req-fwp-counted", metadata))

    assert sent == ["BEGIN", "locks", "fence check and insert", "COMMIT"]
    assert await _logged(pool, "req-fwp-counted")


async def test_a_write_naming_no_account_is_one_insert(pool):
    async with pool.acquire() as conn:
        log = PostgresLogStore(_OneConnection(conn), fence_secret=_SECRET)
        await _log(log, "req-fwp-anon-warm", {"route": "/v1/chat/completions"})

        sent = await _statements_of(
            conn, _log(log, "req-fwp-anon", {"route": "/v1/chat/completions"})
        )

    assert sent == ["insert"]
    assert await _logged(pool, "req-fwp-anon")


async def test_a_logged_request_id_is_not_written_twice(pool):
    store = PostgresLogStore(pool, fence_secret=_SECRET)
    for metadata in ({"user_id": _OTHER}, {"route": "/v1/chat/completions"}):
        await _log(store, "req-fwp-twice", metadata)
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT user_id FROM api_logs WHERE request_id = 'req-fwp-twice'")
    assert [r["user_id"] for r in rows] == [_OTHER]


async def _until_waiting(pool: Any, key: str) -> None:
    """Return once some session waits for the advisory lock of fence *key*."""
    advisory = fence_account_advisory_key(key)
    async with pool.acquire() as conn:
        for _ in range(400):
            if await conn.fetchval(
                "SELECT count(*) FROM pg_locks "
                "WHERE locktype = 'advisory' AND NOT granted AND objsubid = 1 "
                "AND database = (SELECT oid FROM pg_database WHERE datname = current_database()) "
                "AND classid::bigint = $1 AND objid::bigint = $2",
                (advisory >> 32) & 0xFFFFFFFF,
                advisory & 0xFFFFFFFF,
            ):
                return
            await asyncio.sleep(0.025)
    raise AssertionError("nothing waited for the lock")


@contextlib.asynccontextmanager
async def _hard_delete_in_progress(pool: Any, account: str) -> Any:
    """A hard delete that has taken its exclusive lock and written the tombstone, uncommitted.

    Yields a function that commits it.
    """
    conn = await pool.acquire()
    transaction = conn.transaction()
    await transaction.start()
    committed = False

    async def _commit() -> None:
        nonlocal committed
        await transaction.commit()
        committed = True

    try:
        await establish_erasure_fence(conn, fence_key=fence_account_digest(account, _SECRET))
        await conn.execute(
            "DELETE FROM api_logs WHERE user_id = $1 OR metadata->>'credential_owner_id' = $1",
            account,
        )
        yield _commit
    finally:
        if not committed:
            await transaction.rollback()
        await pool.release(conn)


async def test_a_write_that_waited_for_a_hard_delete_reads_its_tombstone(pool):
    """The write blocks on the hard delete's lock, which commits the tombstone and lets go.

    The fenced INSERT starts after the lock was granted, so it reads the
    tombstone committed while the write waited, and writes nothing.
    """
    log = PostgresLogStore(pool, fence_secret=_SECRET)
    async with _hard_delete_in_progress(pool, _DELETED) as commit:
        write = asyncio.ensure_future(_log(log, "req-fwp-waited", {"user_id": _DELETED}))
        await _until_waiting(pool, fence_account_digest(_DELETED, _SECRET))
        await commit()
    await asyncio.wait_for(write, 10)

    assert not await _logged(pool, "req-fwp-waited")


async def test_the_locking_statement_takes_the_keys_in_the_order_given(pool):
    """The second key's lock is waited for while the first is already held."""
    first, second = sorted(
        fence_account_digest(account, _SECRET) for account in ("u-fwp-a", "u-fwp-b")
    )
    holder = await pool.acquire()
    holding = holder.transaction()
    await holding.start()
    locker = await pool.acquire()
    locking = None
    try:
        await holder.execute("SELECT pg_advisory_xact_lock($1)", fence_account_advisory_key(second))

        async def _lock_both() -> None:
            async with locker.transaction():
                await lock_fence_keys_shared(locker, [first, second])

        locking = asyncio.ensure_future(_lock_both())
        await _until_waiting(pool, second)
        async with pool.acquire() as conn:
            held = await conn.fetch(
                "SELECT classid::bigint AS high, objid::bigint AS low, granted "
                "FROM pg_locks WHERE locktype = 'advisory' AND pid = $1",
                locker.get_server_pid(),
            )
    finally:
        await holding.rollback()
        await pool.release(holder)
        if locking is not None:
            await asyncio.wait_for(locking, 10)
        await pool.release(locker)

    def _key(row: Any) -> int:
        value = (row["high"] << 32) | row["low"]
        return value - (1 << 64) if value >= 1 << 63 else value

    by_key = {_key(row): row["granted"] for row in held}
    assert by_key == {
        fence_account_advisory_key(first): True,
        fence_account_advisory_key(second): False,
    }


def _row_payload(
    request_id: str,
    metadata: dict[str, Any],
    **overrides: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "request_id": request_id,
        "model_id": "m",
        "provider": "p",
        "prompt": [{"role": "user", "content": "hello"}],
        "response": {"id": f"resp-{request_id}", "choices": [{"message": {"content": "hi"}}]},
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        "latency_ms": 12,
        "status_code": 200,
        "metadata": metadata,
    }
    payload.update(overrides)
    return payload


async def test_a_batch_write_is_begin_locks_insert_commit_and_preserves_columns(pool):
    async with pool.acquire() as conn:
        log = PostgresLogStore(_OneConnection(conn), fence_secret=_SECRET, store_full_prompts=True)
        # Warm prepared statements first.
        await log.log_requests(
            [
                _row_payload("req-fwp-bwarm-1", {"user_id": _OTHER}),
                _row_payload("req-fwp-bwarm-2", {"user_id": _OTHER}),
            ]
        )

        rich_row = _row_payload(
            "req-fwp-batch-1",
            {
                "user_id": _OTHER,
                "credential_owner_id": "u-fwp-owner",
                "api_key_id": 42,
                "project_id": "proj-fwp",
            },
            params={
                "temperature": 0,
                "top_p": 1,
                "max_tokens": 64,
                "seed": 7,
                "stream": False,
                "tools": [{"type": "function", "function": {"name": "ping"}}],
            },
            pricing={"prompt": "1.0", "completion": "2.0"},
            upstream_cost_usd=0.0005,
            request_payload={"model": "m", "messages": [{"role": "user", "content": "hello"}]},
            ttft_ms=3,
        )
        minimal_row = _row_payload("req-fwp-batch-2", {"user_id": _OTHER})
        duplicate_row = _row_payload("req-fwp-batch-1", {"user_id": "u-fwp-duplicate"})

        sent = await _statements_of(conn, log.log_requests([rich_row, minimal_row, duplicate_row]))

    assert sent == ["BEGIN", "locks", "fence check and insert", "COMMIT"]
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT request_id, user_id, temperature, top_p, max_tokens, seed, stream, ttft_ms, "
            "cost_usd, upstream_cost_usd, key_id, project_id, metadata, tools, request_payload "
            "FROM api_logs WHERE request_id IN ('req-fwp-batch-1', 'req-fwp-batch-2') "
            "ORDER BY request_id"
        )
    assert [r["request_id"] for r in rows] == ["req-fwp-batch-1", "req-fwp-batch-2"]
    first = rows[0]
    assert first["user_id"] == _OTHER
    assert first["temperature"] == 0.0
    assert first["top_p"] == 1.0
    assert first["max_tokens"] == 64
    assert first["seed"] == 7
    assert first["stream"] is False
    assert first["ttft_ms"] == 3
    assert float(first["cost_usd"]) == pytest.approx(0.00002)
    assert float(first["upstream_cost_usd"]) == pytest.approx(0.0005)
    assert first["key_id"] == 42
    assert first["project_id"] == "proj-fwp"
    assert json.loads(first["metadata"])["project_id"] == "proj-fwp"
    assert json.loads(first["tools"])[0]["function"]["name"] == "ping"
    assert first["request_payload"] is not None


async def test_a_batch_write_with_no_accounts_is_one_insert(pool):
    async with pool.acquire() as conn:
        log = PostgresLogStore(_OneConnection(conn), fence_secret=_SECRET)
        await log.log_requests(
            [
                _row_payload("req-fwp-banon-warm-1", {"route": "/v1/chat/completions"}),
                _row_payload("req-fwp-banon-warm-2", {"route": "/v1/chat/completions"}),
            ]
        )
        sent = await _statements_of(
            conn,
            log.log_requests(
                [
                    _row_payload("req-fwp-banon-1", {"route": "/v1/chat/completions"}),
                    _row_payload("req-fwp-banon-2", {"route": "/v1/chat/completions"}),
                ]
            ),
        )

    assert sent == ["insert"]
    assert await _logged(pool, "req-fwp-banon-1")
    assert await _logged(pool, "req-fwp-banon-2")


async def test_a_batch_write_suppresses_erased_account_and_keeps_other_rows(pool):
    """A mixed batch waits for a concurrent hard delete, suppresses its rows, and keeps others."""
    log = PostgresLogStore(pool, fence_secret=_SECRET)
    rows = [
        _row_payload("req-fwp-bmix-del-user", {"user_id": _DELETED}),
        _row_payload("req-fwp-bmix-keep", {"user_id": _OTHER}),
        _row_payload(
            "req-fwp-bmix-del-owner",
            {"user_id": _OTHER, "credential_owner_id": _DELETED},
        ),
    ]
    async with _hard_delete_in_progress(pool, _DELETED) as commit:
        write = asyncio.ensure_future(log.log_requests(rows))
        await _until_waiting(pool, fence_account_digest(_DELETED, _SECRET))
        await commit()
    await asyncio.wait_for(write, 10)

    assert not await _logged(pool, "req-fwp-bmix-del-user")
    assert not await _logged(pool, "req-fwp-bmix-del-owner")
    assert await _logged(pool, "req-fwp-bmix-keep")

    # A subsequent batch against the now-committed tombstone also suppresses
    # only the erased account's rows.
    await log.log_requests(
        [
            _row_payload("req-fwp-bafter-del", {"user_id": _DELETED}),
            _row_payload("req-fwp-bafter-keep", {"user_id": _OTHER}),
        ]
    )
    assert not await _logged(pool, "req-fwp-bafter-del")
    assert await _logged(pool, "req-fwp-bafter-keep")
