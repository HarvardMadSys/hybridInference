"""The content ring against PostgreSQL: what the writer stores, what ``api_logs_full`` gives back.

Each request's content goes to ``api_log_content``, its messages and tool list
once per account and day to ``api_log_messages`` and ``api_log_tool_sets``
(:mod:`serving.storage.log_content`). These tests write through
``PostgresLogStore``, read through the view, expire days with
``api_log_content_expire`` and erase an account. They empty the three tables
around each test: nothing else relies on what another test file left there.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from typing import Any

import asyncpg
import pytest
import pytest_asyncio

from serving.admin import user_portraits
from serving.schemas_admin import UsageInsightsRequest
from serving.servers.routers.admin import usage_insights
from serving.storage import user_usage_rollup
from serving.storage.erasure_fence import establish_erasure_fence, fence_account_digest
from serving.storage.log_content import content_hash
from serving.storage.postgres_log import PostgresLogStore
from tests.fixtures import postgres

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

_SECRET = postgres.FENCE_SECRET
_RING = ("api_log_content", "api_log_messages", "api_log_tool_sets")
_EPOCH = dt.date(1970, 1, 1)

TOOLS = [
    {"type": "function", "function": {"name": "Read", "parameters": {"type": "object"}}},
    {"type": "function", "function": {"name": "AskUserQuestion", "parameters": {}}},
]
RESPONSE = {"id": "resp-1", "choices": [{"message": {"role": "assistant", "content": "done ✓"}}]}

#: Prompts of every shape the writers take.
SHAPES = {
    "unicode": [
        {"role": "system", "content": "Réponds brièvement. 你好 😀"},
        {"role": "user", "content": 'tab\there "quotes" \\ and \u2028'},
    ],
    "tool calls": [
        {"role": "user", "content": [{"type": "text", "text": "read a.py"}]},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "Read", "arguments": '{"path": "a.py", "n": [1, 2.5]}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "print('x')"},
        {"role": "user", "content": "now fix it", "cache_control": {"type": "ephemeral"}},
    ],
    "empty": [],
    "repeated": [{"role": "user", "content": "go on"}] * 3,
    "text": "a plain prompt",
    "mixed list": [{"role": "user", "content": "x"}, "a bare string"],
}


def _slot(day: dt.date) -> int:
    return (day - _EPOCH).days % 16


@pytest_asyncio.fixture
async def pool():
    """A pool on the test database, with an empty ring and none of this file's rows."""
    pool = await postgres.create_pool(min_size=1, max_size=4)
    await PostgresLogStore(pool, fence_secret=_SECRET).initialize()

    async def _wipe() -> None:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM api_logs WHERE request_id LIKE 'req-ring-%'")
            await conn.execute(f"TRUNCATE {', '.join(_RING)}")
            await conn.execute("DELETE FROM erasure_fence")
            await conn.execute("DELETE FROM user_usage_daily WHERE user_id LIKE 'u-ring-%'")

    await _wipe()
    try:
        yield pool
    finally:
        await _wipe()
        await pool.close()


def _writer(pool: Any, kind: str = "store") -> PostgresLogStore:
    assert kind == "store"
    return PostgresLogStore(pool, store_full_prompts=True, fence_secret=_SECRET)


async def _write(
    writer: Any,
    request_id: str,
    prompt: Any,
    metadata: dict[str, Any],
    *,
    tools: list[dict[str, Any]] | None = TOOLS,
    status_code: int = 200,
) -> None:
    await writer.log_request(
        request_id=f"req-ring-{request_id}",
        model_id="m",
        provider="p",
        prompt=prompt,
        response=RESPONSE,
        usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        latency_ms=7,
        status_code=status_code,
        error=None if status_code < 400 else "upstream failed",
        params={"tools": tools, "temperature": 0.2} if tools else None,
        metadata=metadata,
        request_payload={"model": "m", "messages": prompt, "top_k": 4},
    )


_CONTENT = ("prompt", "response", "request_payload", "tools")


async def _full(pool: Any, request_id: str) -> dict[str, Any] | None:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT prompt, response, request_payload, tools FROM api_logs_full "
            "WHERE request_id = $1",
            f"req-ring-{request_id}",
        )
    return dict(row) if row is not None else None


async def _counts(pool: Any, user_key: str) -> dict[str, int]:
    async with pool.acquire() as conn:
        return {
            table: await conn.fetchval(
                f"SELECT count(*) FROM {table} WHERE user_key = $1", user_key
            )
            for table in _RING
        }


@pytest.mark.parametrize("shape", list(SHAPES))
async def test_the_view_gives_back_what_the_row_itself_held(pool, shape):
    """The same request read back from the ring and from a row that kept its content."""
    writer = _writer(pool)
    prompt = SHAPES[shape]
    await _write(writer, "ring", prompt, {"user_id": "u-ring-a"})
    # A row naming two accounts keeps its content in its columns, as every row once did.
    await _write(writer, "row", prompt, {"user_id": "u-ring-a", "credential_owner_id": "u-ring-b"})

    from_ring, from_row = await _full(pool, "ring"), await _full(pool, "row")
    async with pool.acquire() as conn:
        columns = {
            row["request_id"]: tuple(row)[1:]
            for row in await conn.fetch(
                "SELECT request_id, prompt, response, request_payload, tools FROM api_logs "
                "WHERE request_id LIKE 'req-ring-%'"
            )
        }

    assert from_ring == from_row
    assert from_ring["prompt"] == (json.dumps(prompt) if isinstance(prompt, list) else prompt)
    assert json.loads(from_ring["response"]) == RESPONSE
    assert json.loads(from_ring["tools"]) == TOOLS
    assert json.loads(from_ring["request_payload"])["top_k"] == 4
    assert columns["req-ring-ring"] == (None, None, None, None)
    assert columns["req-ring-row"] == tuple(from_row[c] for c in _CONTENT)


async def test_each_message_and_tool_list_is_stored_once_per_account_and_day(pool):
    store = _writer(pool, "store")
    system = {"role": "system", "content": "You are a coding agent."}
    turns = [{"role": "user", "content": f"step {n}"} for n in range(3)]
    answers = [{"role": "assistant", "content": f"done {n}"} for n in range(3)]
    history: list[dict[str, Any]] = [system]
    for n in range(3):
        history = [*history, turns[n]]
        await _write(store, f"a-{n}", history, {"user_id": "u-ring-a"})
        history = [*history, answers[n]]
    # Another account sending the same conversation keeps its own copy.
    await _write(store, "b", history[:-1], {"user_id": "u-ring-b"})
    # A request no account made, and a key's owner identified without authenticating.
    await _write(store, "anon", [system], {"route": "/v1/chat/completions"})
    await _write(store, "owner", [system], {"credential_owner_id": "u-ring-c"})

    assert await _counts(pool, "u-ring-a") == {
        "api_log_content": 3,
        "api_log_messages": 6,  # the system prompt, three questions, two answers
        "api_log_tool_sets": 1,
    }
    assert await _counts(pool, "u-ring-b") == {
        "api_log_content": 1,
        "api_log_messages": 6,
        "api_log_tool_sets": 1,
    }
    assert (await _counts(pool, ""))["api_log_messages"] == 1
    assert (await _counts(pool, "u-ring-c"))["api_log_content"] == 1
    for name, sent in (("a-2", history[:-1]), ("b", history[:-1]), ("anon", [system])):
        assert (await _full(pool, name))["prompt"] == json.dumps(sent)
    async with pool.acquire() as conn:
        today = await conn.fetchval("SELECT (now() AT TIME ZONE 'UTC')::date")
        placed = await conn.fetch("SELECT DISTINCT slot, day FROM api_log_messages")
    assert [tuple(r) for r in placed] == [(_slot(today), today)]


async def test_a_retried_request_keeps_its_first_content(pool):
    store = _writer(pool, "store")
    await _write(store, "twice", [{"role": "user", "content": "first"}], {"user_id": "u-ring-a"})
    await _write(store, "twice", [{"role": "user", "content": "second"}], {"user_id": "u-ring-a"})

    assert (await _full(pool, "twice"))["prompt"] == '[{"role": "user", "content": "first"}]'
    assert await _counts(pool, "u-ring-a") == {
        "api_log_content": 1,
        "api_log_messages": 1,
        "api_log_tool_sets": 1,
    }


async def test_a_write_the_erasure_fence_stops_stores_no_content(pool):
    async with pool.acquire() as conn, conn.transaction():
        await establish_erasure_fence(conn, fence_key=fence_account_digest("u-ring-gone", _SECRET))

    await _write(
        _writer(pool, "store"),
        "fenced",
        [{"role": "user", "content": "x"}],
        {"user_id": "u-ring-gone"},
    )

    assert await _full(pool, "fenced") is None
    assert await _counts(pool, "u-ring-gone") == dict.fromkeys(_RING, 0)


async def test_with_full_content_off_only_the_tool_list_is_kept(pool):
    store = PostgresLogStore(pool, store_full_prompts=False, fence_secret=_SECRET)
    await _write(store, "private", [{"role": "user", "content": "secret"}], {"user_id": "u-ring-a"})

    assert await _full(pool, "private") == {
        "prompt": None,
        "response": None,
        "request_payload": None,
        "tools": json.dumps(TOOLS),
    }
    assert (await _counts(pool, "u-ring-a"))["api_log_messages"] == 0


async def test_a_prompt_missing_a_message_reads_as_no_prompt(pool):
    """Never as a shorter conversation."""
    messages = [{"role": "user", "content": "one"}, {"role": "user", "content": "two"}]
    await _write(_writer(pool, "store"), "torn", messages, {"user_id": "u-ring-a"})
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM api_log_messages WHERE hash = $1",
            content_hash(json.dumps(messages[1])),
        )

    row = await _full(pool, "torn")
    assert row["prompt"] is None
    assert json.loads(row["response"]) == RESPONSE


def _executed_partitions(plan: Any) -> dict[str, set[str]]:
    """The partitions of each ring table an ``EXPLAIN (ANALYZE, FORMAT JSON)`` plan read."""
    found: dict[str, set[str]] = {}
    stack = [plan]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
            continue
        if not isinstance(node, dict):
            continue
        relation = node.get("Relation Name", "")
        if relation.startswith("api_log_") and node.get("Actual Loops", 0) > 0:
            found.setdefault(relation.rsplit("_s", 1)[0], set()).add(relation)
        stack.extend(node.get("Plans", []))
        if "Plan" in node:
            stack.append(node["Plan"])
    return found


async def test_one_row_reads_one_partition_of_each_table(pool):
    await _write(_writer(pool, "store"), "one", SHAPES["tool calls"], {"user_id": "u-ring-a"})

    async with pool.acquire() as conn:
        plan = await conn.fetchval(
            "EXPLAIN (ANALYZE, FORMAT JSON) SELECT prompt, response, request_payload, tools "
            "FROM api_logs_full WHERE request_id = 'req-ring-one'"
        )
        metadata_only = await conn.fetchval(
            "EXPLAIN (FORMAT JSON) SELECT id, model_id, timestamp FROM api_logs_full "
            "WHERE request_id = 'req-ring-one'"
        )

    read = _executed_partitions(json.loads(plan))
    assert {table: len(parts) for table, parts in read.items()} == dict.fromkeys(_RING, 1)
    # A reader of the other columns reads api_logs alone.
    assert "api_log_" not in metadata_only


# -- expiry ------------------------------------------------------------------


async def _place(conn: Any, day: dt.date, log_id: int, user_key: str = "u-ring-x") -> None:
    """One request's content on *day*, as the writers place it."""
    slot, body = _slot(day), json.dumps({"role": "user", "content": f"on {day}"})
    await conn.execute(
        "INSERT INTO api_log_content (slot, day, log_id, user_key, prompt_hashes, tool_set_hash) "
        "VALUES ($1, $2, $3, $4, ARRAY[$5::bytea], $6)",
        slot,
        day,
        log_id,
        user_key,
        content_hash(body),
        content_hash("[]"),
    )
    await conn.execute(
        "INSERT INTO api_log_messages (slot, day, user_key, hash, body) VALUES ($1, $2, $3, $4, $5) "
        "ON CONFLICT DO NOTHING",
        slot,
        day,
        user_key,
        content_hash(body),
        body,
    )
    await conn.execute(
        "INSERT INTO api_log_tool_sets (slot, day, user_key, hash, tools) "
        "VALUES ($1, $2, $3, $4, '[]') ON CONFLICT DO NOTHING",
        slot,
        day,
        user_key,
        content_hash("[]"),
    )


async def _today(conn: Any) -> dt.date:
    return await conn.fetchval("SELECT (now() AT TIME ZONE 'UTC')::date")


async def _days(conn: Any, table: str) -> list[dt.date]:
    return [r["day"] for r in await conn.fetch(f"SELECT day FROM {table} ORDER BY day, slot")]


async def _filenodes(conn: Any, slot: int) -> list[int]:
    return [
        await conn.fetchval("SELECT pg_relation_filenode($1)", f"{table}_s{slot:02d}")
        for table in _RING
    ]


async def test_expire_truncates_the_slots_that_hold_only_older_days(pool):
    async with pool.acquire() as conn:
        today = await _today(conn)
        old, older = today - dt.timedelta(days=9), today - dt.timedelta(days=10)
        for log_id, day in ((-1, older), (-2, older), (-3, old), (-4, today)):
            await _place(conn, day, log_id)
        before = {_slot(d): await _filenodes(conn, _slot(d)) for d in (older, old, today)}

        expired = await conn.fetch(
            "SELECT * FROM api_log_content_expire($1) ORDER BY slot", today - dt.timedelta(days=8)
        )

        after = {_slot(d): await _filenodes(conn, _slot(d)) for d in (older, old, today)}
        left = {table: await _days(conn, table) for table in _RING}

    assert sorted(tuple(r) for r in expired) == sorted(
        [(_slot(older), "truncate", 2), (_slot(old), "truncate", 1)]
    )
    assert left == {table: [today] for table in _RING}
    # Emptied whole, not row by row; today's slot untouched.
    for day in (older, old):
        assert all(a != b for a, b in zip(after[_slot(day)], before[_slot(day)], strict=True))
    assert after[_slot(today)] == before[_slot(today)]


async def test_expire_deletes_only_the_older_day_of_a_slot_that_wrapped(pool):
    """A prune that stalled for sixteen days: the slot holds today too, which stays."""
    async with pool.acquire() as conn:
        today = await _today(conn)
        stale = today - dt.timedelta(days=16)
        await _place(conn, stale, -1)
        await _place(conn, stale, -2)
        await _place(conn, today, -3)
        before = await _filenodes(conn, _slot(today))

        expired = await conn.fetch(
            "SELECT * FROM api_log_content_expire($1)", today - dt.timedelta(days=8)
        )

        left = {table: await _days(conn, table) for table in _RING}
        after = await _filenodes(conn, _slot(today))

    assert [tuple(r) for r in expired] == [(_slot(today), "delete", 2)]
    assert left == {table: [today] for table in _RING}
    assert after == before


@pytest.mark.parametrize("ahead", [0, 1], ids=["today", "tomorrow"])
async def test_expire_never_truncates_the_slot_writers_fill(pool, ahead):
    """Today's slot, or tomorrow's at midnight: a lock there would hold up every log write."""
    async with pool.acquire() as conn:
        today = await _today(conn)
        # Sixteen days before: the same slot, left by a prune that stalled.
        stale = today + dt.timedelta(days=ahead - 16)
        await _place(conn, stale, -1)
        before = await _filenodes(conn, _slot(stale))

        expired = await conn.fetch(
            "SELECT * FROM api_log_content_expire($1)", today - dt.timedelta(days=8)
        )

        after = await _filenodes(conn, _slot(stale))
        left = {table: await _days(conn, table) for table in _RING}

    assert [tuple(r) for r in expired] == [(_slot(stale), "delete", 1)]
    assert left == {table: [] for table in _RING}
    assert after == before


async def test_expire_keeps_the_cutoff_day_and_later(pool):
    async with pool.acquire() as conn:
        today = await _today(conn)
        cutoff = today - dt.timedelta(days=3)
        await _place(conn, cutoff, -1)

        expired = await conn.fetch("SELECT * FROM api_log_content_expire($1)", cutoff)
        left = await _days(conn, "api_log_content")

    assert expired == []
    assert left == [cutoff]


async def test_expire_deletes_when_a_reader_holds_the_slot(pool):
    """Expire uses NOWAIT so it never queues behind an active reader."""
    async with pool.acquire() as conn, pool.acquire() as reader:
        today = await _today(conn)
        old = today - dt.timedelta(days=10)
        await _place(conn, old, -1)
        transaction = reader.transaction()
        await transaction.start()
        try:
            await reader.fetchval(f"SELECT count(*) FROM api_log_messages_s{_slot(old):02d}")
            expired = await asyncio.wait_for(
                conn.fetch("SELECT * FROM api_log_content_expire($1)", today), timeout=30
            )
        finally:
            await transaction.rollback()
        left = {table: await _days(conn, table) for table in _RING}

    assert [tuple(r) for r in expired] == [(_slot(old), "delete", 1)]
    assert left == {table: [] for table in _RING}


async def test_expire_rejects_cutoff_after_today_utc(pool):
    """An off-by-one or local-timezone cutoff ahead of UTC cannot truncate live days."""
    async with pool.acquire() as conn:
        today = await _today(conn)
        yesterday = today - dt.timedelta(days=1)
        await _place(conn, yesterday, -1)

        with pytest.raises(Exception, match="cannot be after today UTC"):
            await conn.fetch(
                "SELECT * FROM api_log_content_expire($1)", today + dt.timedelta(days=1)
            )
        left = await _days(conn, "api_log_content")

    assert left == [yesterday]


async def test_expire_warns_on_live_and_wrapped_slots_without_holding_exclusive_lock(pool):
    """Wrapped/live fallbacks emit WARNING and never leave ACCESS EXCLUSIVE held."""
    warnings: list[str] = []

    def _on_log(_conn: Any, msg: Any) -> None:
        warnings.append(str(msg))

    async with pool.acquire() as conn:
        conn.add_log_listener(_on_log)
        try:
            today = await _today(conn)
            wrapped_old = today - dt.timedelta(days=18)
            wrapped_keep = today - dt.timedelta(days=2)
            stale_tomorrow = today - dt.timedelta(days=15)
            await _place(conn, wrapped_old, -1)
            await _place(conn, wrapped_keep, -2)
            await _place(conn, stale_tomorrow, -3)

            async with conn.transaction():
                expired = await conn.fetch(
                    "SELECT * FROM api_log_content_expire($1) ORDER BY slot",
                    today - dt.timedelta(days=8),
                )
                exclusive_locks = await conn.fetch(
                    "SELECT c.relname FROM pg_locks l "
                    "JOIN pg_class c ON c.oid = l.relation "
                    "WHERE l.pid = pg_backend_pid() "
                    "  AND l.mode = 'AccessExclusiveLock' "
                    "  AND c.relname LIKE 'api_log_%'"
                )
        finally:
            conn.remove_log_listener(_on_log)

    assert sorted(tuple(r) for r in expired) == sorted(
        [(_slot(wrapped_old), "delete", 1), (_slot(stale_tomorrow), "delete", 1)]
    )
    assert exclusive_locks == []
    assert any("ring wrapped" in w for w in warnings)
    assert any("today or tomorrow UTC" in w for w in warnings)


@pytest.mark.parametrize("tz", ["America/New_York", "Asia/Shanghai"])
async def test_expire_protects_utc_tomorrow_regardless_of_session_timezone(pool, tz):
    """Session time zone and DST rules never shift which UTC slot is tomorrow's."""
    async with pool.acquire() as conn:
        await conn.execute(f"SET TIME ZONE '{tz}'")
        try:
            today = await _today(conn)
            stale_tomorrow = today + dt.timedelta(days=1 - 16)
            await _place(conn, stale_tomorrow, -1)
            before = await _filenodes(conn, _slot(stale_tomorrow))

            expired = await conn.fetch(
                "SELECT * FROM api_log_content_expire($1)", today - dt.timedelta(days=8)
            )
            after = await _filenodes(conn, _slot(stale_tomorrow))
        finally:
            await conn.execute("RESET TIME ZONE")

    assert [tuple(r) for r in expired] == [(_slot(stale_tomorrow), "delete", 1)]
    assert after == before


async def test_expire_lock_interaction_with_api_logs_full_view_reader(pool):
    """View readers lock every ring partition during planning, so expire runs best in a short tx."""
    await _write(
        _writer(pool, "store"),
        "view-today",
        [{"role": "user", "content": "hi"}],
        {"user_id": "u-ring-a"},
    )
    async with pool.acquire() as exp_conn, pool.acquire() as reader_conn:
        today = await _today(exp_conn)
        old = today - dt.timedelta(days=10)
        await _place(exp_conn, old, -1)

        # Direction 1: an open transaction that queried content through
        # api_logs_full (even for today's row) holds AccessShareLock on every
        # ring partition, so expire falls back to delete instead of queueing.
        r_tx = reader_conn.transaction()
        await r_tx.start()
        try:
            assert (
                await reader_conn.fetchval(
                    "SELECT prompt FROM api_logs_full WHERE request_id = 'req-ring-view-today'"
                )
                is not None
            )
            expired = await asyncio.wait_for(
                exp_conn.fetch("SELECT * FROM api_log_content_expire($1)", today), timeout=30
            )
        finally:
            await r_tx.rollback()
        assert [tuple(r) for r in expired] == [(_slot(old), "delete", 1)]

        # Direction 2: while an uncommitted expire holds ACCESS EXCLUSIVE on
        # one truncated old slot, a content read through api_logs_full waits
        # until expire commits, while a metadata-only read of the view does not.
        await _place(exp_conn, old, -2)
        e_tx = exp_conn.transaction()
        await e_tx.start()
        try:
            expired2 = await exp_conn.fetch("SELECT * FROM api_log_content_expire($1)", today)
            assert [tuple(r) for r in expired2] == [(_slot(old), "truncate", 1)]
            # Metadata-only read of api_logs_full touches only api_logs.
            async with reader_conn.transaction():
                await reader_conn.execute("SET LOCAL lock_timeout = '150ms'")
                model = await reader_conn.fetchval(
                    "SELECT model_id FROM api_logs_full WHERE request_id = 'req-ring-view-today'"
                )
            assert model == "m"
            # Content read through api_logs_full needs AccessShareLock on every
            # partition at plan time, so it waits until expire commits.
            with pytest.raises(asyncpg.LockNotAvailableError):
                async with reader_conn.transaction():
                    await reader_conn.execute("SET LOCAL lock_timeout = '150ms'")
                    await reader_conn.fetchval(
                        "SELECT prompt FROM api_logs_full WHERE request_id = 'req-ring-view-today'"
                    )
            await e_tx.commit()
        except BaseException:
            await e_tx.rollback()
            raise

        # Once expire commits, the view reader succeeds immediately.
        prompt = await reader_conn.fetchval(
            "SELECT prompt FROM api_logs_full WHERE request_id = 'req-ring-view-today'"
        )
        assert prompt == '[{"role": "user", "content": "hi"}]'


async def test_multi_slot_expire_does_not_hold_exclusive_locks_across_reader_waits(pool):
    """While slot B waits 3 s on a reader and falls back to DELETE, slot A's lock is not held yet."""
    await _write(
        _writer(pool), "multi-today", [{"role": "user", "content": "fast"}], {"user_id": "u-ring-a"}
    )
    async with (
        pool.acquire() as holder_conn,
        pool.acquire() as expire_conn,
        pool.acquire() as today_reader_conn,
    ):
        today = await _today(expire_conn)
        # Ensure slot_a < slot_b in 0..15 iteration order so slot_a is visited first.
        d1, d2 = today - dt.timedelta(days=10), today - dt.timedelta(days=9)
        day_a, day_b = (d1, d2) if _slot(d1) < _slot(d2) else (d2, d1)
        await _place(expire_conn, day_a, -11)
        await _place(expire_conn, day_b, -12)

        h_tx = holder_conn.transaction()
        await h_tx.start()
        try:
            # Connection 1 holds a read lock on the later slot_b, forcing expire into its 3 s wait.
            await holder_conn.fetchval(f"SELECT count(*) FROM api_log_messages_s{_slot(day_b):02d}")

            expire_task = asyncio.create_task(
                expire_conn.fetch(
                    "SELECT * FROM api_log_content_expire($1) ORDER BY slot",
                    today - dt.timedelta(days=8),
                )
            )
            # Let expire enter Phase 2's 3 s wait loop after classifying slot_a.
            await asyncio.sleep(0.3)
            assert not expire_task.done()

            # Connection 3 reads today's content through api_logs_full: must not stall 3 s!
            loop = asyncio.get_running_loop()
            t0 = loop.time()
            today_prompt = await today_reader_conn.fetchval(
                "SELECT prompt FROM api_logs_full WHERE request_id = 'req-ring-multi-today'"
            )
            elapsed = loop.time() - t0
            assert today_prompt == '[{"role": "user", "content": "fast"}]'
            assert elapsed < 0.5, (
                f"today's view read stalled {elapsed:.3f}s behind multi-slot expire"
            )

            expired = await asyncio.wait_for(expire_task, timeout=15)
        finally:
            await h_tx.rollback()

    assert sorted(tuple(r) for r in expired) == sorted(
        [(_slot(day_a), "truncate", 1), (_slot(day_b), "delete", 1)]
    )


@pytest.mark.parametrize("errcode", ["P0001", "55P03"])
async def test_expire_propagates_truncate_errors_and_never_misreports_rolled_back_slots(
    pool, errcode
):
    """A failure during TRUNCATE propagates and rolls back earlier slots instead of reporting success."""
    async with pool.acquire() as conn:
        today = await _today(conn)
        d1, d2 = today - dt.timedelta(days=10), today - dt.timedelta(days=9)
        day_a, day_b = (d1, d2) if _slot(d1) < _slot(d2) else (d2, d1)
        slot_a, slot_b = _slot(day_a), _slot(day_b)
        await _place(conn, day_a, -21)
        await _place(conn, day_b, -22)

        part_b = f"api_log_content_s{slot_b:02d}"
        fn_name = f"test_inject_truncate_err_{errcode.lower()}"
        trig_name = f"trg_{fn_name}"
        await conn.execute(
            f"""
            CREATE OR REPLACE FUNCTION {fn_name}() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'injected truncate error' USING ERRCODE = '{errcode}';
            END
            $$
            """
        )
        await conn.execute(
            f"CREATE TRIGGER {trig_name} BEFORE TRUNCATE ON {part_b} "
            f"FOR EACH STATEMENT EXECUTE FUNCTION {fn_name}()"
        )
        try:
            with pytest.raises(asyncpg.PostgresError, match="injected truncate error"):
                await conn.fetch(
                    "SELECT * FROM api_log_content_expire($1)",
                    today - dt.timedelta(days=8),
                )
            # Slot A's earlier TRUNCATE rolled back with the statement; no data is lost or misreported.
            for table in _RING:
                assert await _days(conn, table) == sorted([day_a, day_b])
        finally:
            await conn.execute(f"DROP TRIGGER IF EXISTS {trig_name} ON {part_b}")
            await conn.execute(f"DROP FUNCTION IF EXISTS {fn_name}()")

        # Once the failure condition is gone, a normal retry truncates both slots cleanly.
        expired = await conn.fetch(
            "SELECT * FROM api_log_content_expire($1) ORDER BY slot",
            today - dt.timedelta(days=8),
        )
        assert sorted(tuple(r) for r in expired) == sorted(
            [(slot_a, "truncate", 1), (slot_b, "truncate", 1)]
        )
        for table in _RING:
            assert await _days(conn, table) == []


async def test_expire_phase3_wrapped_race_rolls_back_locks_and_truncates_clean_slot(pool):
    """A retained day appearing before Phase 3 locks falls back via HY001 without breaking other slots."""
    warnings: list[str] = []

    def _on_log(_conn: Any, msg: Any) -> None:
        warnings.append(str(msg))

    async with (
        pool.acquire() as holder_conn,
        pool.acquire() as writer_conn,
        pool.acquire() as expire_conn,
    ):
        expire_conn.add_log_listener(_on_log)
        try:
            today = await _today(expire_conn)
            day_wrap = today - dt.timedelta(days=18)
            day_keep = today - dt.timedelta(days=2)
            day_clean = today - dt.timedelta(days=10)
            assert _slot(day_wrap) == _slot(day_keep)
            assert _slot(day_clean) != _slot(day_wrap)

            await _place(expire_conn, day_wrap, -31)
            await _place(expire_conn, day_clean, -32)

            expire_pid = await expire_conn.fetchval("SELECT pg_backend_pid()")
            wrap_content_part = f"api_log_content_s{_slot(day_wrap):02d}"
            h_tx = holder_conn.transaction()
            await h_tx.start()
            try:
                # Hold a brief read lock on the wrap slot so expire pauses in Phase 2.
                await holder_conn.fetchval(
                    f"SELECT count(*) FROM api_log_messages_s{_slot(day_wrap):02d}"
                )
                expire_task = asyncio.create_task(
                    expire_conn.fetch(
                        "SELECT * FROM api_log_content_expire($1) ORDER BY slot",
                        today - dt.timedelta(days=8),
                    )
                )
                # Synchronize deterministically on Postgres state: wait until
                # expire has finished Phase 1 (holds AccessShareLock on the wrap
                # partition, with no DELETE/TRUNCATE lock taken yet) and is
                # actively sleeping in Phase 2's wait loop (PgSleep).
                loop = asyncio.get_running_loop()
                wait_deadline = loop.time() + 10.0
                in_phase2 = False
                while loop.time() < wait_deadline:
                    in_phase2 = bool(
                        await writer_conn.fetchval(
                            """
                            SELECT EXISTS (
                                SELECT 1 FROM pg_stat_activity
                                WHERE pid = $1
                                  AND state = 'active'
                                  AND wait_event = 'PgSleep'
                            )
                            AND EXISTS (
                                SELECT 1 FROM pg_locks
                                WHERE pid = $1
                                  AND relation = $2::regclass
                                  AND mode = 'AccessShareLock'
                                  AND granted
                            )
                            AND NOT EXISTS (
                                SELECT 1 FROM pg_locks
                                WHERE pid = $1
                                  AND relation = $2::regclass
                                  AND mode IN ('RowExclusiveLock', 'AccessExclusiveLock')
                            )
                            """,
                            expire_pid,
                            wrap_content_part,
                        )
                    )
                    if in_phase2:
                        break
                    assert not expire_task.done(), "expire finished before entering Phase 2 wait"
                    await asyncio.sleep(0.01)
                assert in_phase2, "timed out waiting for expire to enter Phase 2 wait loop"
                # Insert a retained day into the same slot while expire waits lock-free in Phase 2.
                await _place(writer_conn, day_keep, -33)
            finally:
                await h_tx.rollback()

            expired = await asyncio.wait_for(expire_task, timeout=15)
            remaining = {table: await _days(expire_conn, table) for table in _RING}
        finally:
            expire_conn.remove_log_listener(_on_log)

    assert sorted(tuple(r) for r in expired) == sorted(
        [(_slot(day_clean), "truncate", 1), (_slot(day_wrap), "delete", 1)]
    )
    assert remaining == {table: [day_keep] for table in _RING}
    assert any("ring wrapped" in w for w in warnings)


async def test_concurrent_writers_with_overlapping_messages_do_not_deadlock(pool):
    """Two writers inserting overlapping new messages in opposite orders never deadlock."""
    store = _writer(pool, "store")

    async def _run(barrier: asyncio.Barrier, req_name: str, prompt: list[dict[str, Any]]) -> None:
        await barrier.wait()
        await _write(store, req_name, prompt, {"user_id": "u-ring-conc"})

    for round_idx in range(5):
        shared = [{"role": "system", "content": f"round-{round_idx}-msg-{k}"} for k in range(8)]
        prompt_a = [*shared, {"role": "user", "content": f"a-{round_idx}"}]
        prompt_b = [*reversed(shared), {"role": "user", "content": f"b-{round_idx}"}]
        barrier = asyncio.Barrier(2)

        await asyncio.gather(
            _run(barrier, f"conc-a-{round_idx}", prompt_a),
            _run(barrier, f"conc-b-{round_idx}", prompt_b),
        )
        assert (await _full(pool, f"conc-a-{round_idx}"))["prompt"] == json.dumps(prompt_a)
        assert (await _full(pool, f"conc-b-{round_idx}"))["prompt"] == json.dumps(prompt_b)
        assert json.loads((await _full(pool, f"conc-a-{round_idx}"))["tools"]) == TOOLS
        assert json.loads((await _full(pool, f"conc-b-{round_idx}"))["tools"]) == TOOLS


async def test_a_row_whose_day_expired_reads_with_no_content(pool):
    async with pool.acquire() as conn:
        today = await _today(conn)
        old = today - dt.timedelta(days=10)
        log_id = await conn.fetchval(
            "INSERT INTO api_logs (request_id, model_id, provider, user_id, timestamp) "
            "VALUES ('req-ring-old', 'm', 'p', 'u-ring-x', $1) RETURNING id",
            dt.datetime.combine(old, dt.time(12), dt.UTC),
        )
        await _place(conn, old, log_id)
        before = await _full(pool, "old")

        await conn.fetch("SELECT * FROM api_log_content_expire($1)", today)

    assert before["prompt"] == json.dumps([{"role": "user", "content": f"on {old}"}])
    assert before["tools"] == "[]"
    assert await _full(pool, "old") == dict.fromkeys(_CONTENT)


# -- deletes -----------------------------------------------------------------


async def test_clearing_errors_takes_their_content(pool):
    store = _writer(pool, "store")
    await _write(store, "ok", [{"role": "user", "content": "fine"}], {"user_id": "u-ring-a"})
    await _write(
        store,
        "failed",
        [{"role": "user", "content": "broken"}],
        {"user_id": "u-ring-a"},
        status_code=502,
    )

    deleted = await store.delete_recent_error_requests(hours=1)

    assert deleted >= 1
    assert await _full(pool, "failed") is None
    assert (await _full(pool, "ok"))["prompt"] == '[{"role": "user", "content": "fine"}]'
    async with pool.acquire() as conn:
        log_ids = await conn.fetchval("SELECT array_agg(log_id) FROM api_log_content")
        ok_id = await conn.fetchval("SELECT id FROM api_logs WHERE request_id = 'req-ring-ok'")
    assert log_ids == [ok_id]


async def test_erasure_leaves_nothing_of_the_account_in_the_ring(pool):
    store = _writer(pool, "store")
    shared = [{"role": "system", "content": "same system prompt"}]
    await _write(
        store, "gone-1", [*shared, {"role": "user", "content": "mine"}], {"user_id": "u-ring-gone"}
    )
    await _write(
        store,
        "gone-2",
        [*shared, {"role": "user", "content": "mine too"}],
        {"user_id": "u-ring-gone"},
    )
    # Identified by a revoked key, never authenticated: its owner is the account.
    await _write(store, "gone-owner", shared, {"credential_owner_id": "u-ring-gone"})
    await _write(
        store,
        "gone-failed",
        [{"role": "user", "content": "lost"}],
        {"user_id": "u-ring-gone"},
        status_code=500,
    )
    await _write(
        store, "kept", [*shared, {"role": "user", "content": "theirs"}], {"user_id": "u-ring-kept"}
    )
    async with pool.acquire() as conn:
        gone_ids = [
            r["id"]
            for r in await conn.fetch(
                "SELECT id FROM api_logs WHERE request_id LIKE 'req-ring-gone-%'"
            )
        ]
        # A prune deleted this row before expiring its day: its content stays a while.
        await conn.execute("DELETE FROM api_logs WHERE request_id = 'req-ring-gone-2'")
        # A message from sixteen days ago, in the same slot as today's.
        await _place(conn, await _today(conn) - dt.timedelta(days=16), -1, "u-ring-gone")
    # Clearing errors leaves the failed request's messages for its day to expire.
    await store.delete_recent_error_requests(hours=1)

    counts = await store.hard_delete_user_data("u-ring-gone")

    assert await _counts(pool, "u-ring-gone") == dict.fromkeys(_RING, 0)
    async with pool.acquire() as conn:
        left_for_rows = await conn.fetchval(
            "SELECT count(*) FROM api_log_content WHERE log_id = ANY($1::bigint[])", gone_ids
        )
        bodies = [r["body"] for r in await conn.fetch("SELECT body FROM api_log_messages")]
    assert left_for_rows == 0
    assert not [body for body in bodies if "mine" in body or "lost" in body]
    assert len(gone_ids) == 4
    assert counts["api_logs"] == 2
    # Two by their rows; the pruned row's and the older day's by the account.
    assert counts["api_log_content"] == 4
    assert counts["api_log_messages"] == 5  # four of today's, one sixteen days old
    assert counts["api_log_tool_sets"] == 2
    # The other account keeps everything, the shared system prompt included.
    assert (await _full(pool, "kept"))["prompt"] == json.dumps(
        [*shared, {"role": "user", "content": "theirs"}]
    )


# -- readers -----------------------------------------------------------------


async def test_the_ask_question_count_reads_the_tool_list_from_the_ring(pool):
    """The Users table's early ask-question share, counted live from today's rows."""
    await _write(
        _writer(pool, "store"), "ask", [{"role": "user", "content": "q"}], {"user_id": "u-ring-a"}
    )

    async with pool.acquire() as conn:
        metrics = await user_usage_rollup.fetch_metrics(conn, ["u-ring-a"])

    assert metrics["u-ring-a"]["early_requests"] == 1
    assert metrics["u-ring-a"]["early_ask_requests"] == 1


async def test_rollup_fill_prunes_to_one_slot_and_repairs_rollback_days(pool):
    """Completed ring days prune to one slot in _FILL_DAY_SQL and self-heal after rollback."""
    async with pool.acquire() as conn:
        settled = await conn.fetchval(f"SELECT {user_usage_rollup.SETTLED_DAY_SQL}")
        completed_day = settled - dt.timedelta(days=2)
        at = dt.datetime.combine(completed_day, dt.time(12), dt.UTC)
        slot = _slot(completed_day)

        # Insert two ring-backed rows on a completed day: one with AskUserQuestion, one without.
        ask_id = await conn.fetchval(
            "INSERT INTO api_logs (request_id, model_id, provider, user_id, timestamp, "
            "total_tokens, num_turns, num_user_turns) "
            "VALUES ('req-ring-rollup-ask', 'm', 'p', 'u-ring-r', $1, 10, 1, 1) RETURNING id",
            at,
        )
        plain_id = await conn.fetchval(
            "INSERT INTO api_logs (request_id, model_id, provider, user_id, timestamp, "
            "total_tokens, num_turns, num_user_turns) "
            "VALUES ('req-ring-rollup-plain', 'm', 'p', 'u-ring-r', $1, 10, 1, 1) RETURNING id",
            at,
        )
        ask_tools = json.dumps(TOOLS)
        plain_tools = json.dumps([{"type": "function", "function": {"name": "Read"}}])
        for log_id, tools_json in ((ask_id, ask_tools), (plain_id, plain_tools)):
            th = content_hash(tools_json)
            await conn.execute(
                "INSERT INTO api_log_tool_sets (slot, day, user_key, hash, tools) "
                "VALUES ($1, $2, 'u-ring-r', $3, $4::jsonb) ON CONFLICT DO NOTHING",
                slot,
                completed_day,
                th,
                tools_json,
            )
            await conn.execute(
                "INSERT INTO api_log_content (slot, day, log_id, user_key, tool_set_hash) "
                "VALUES ($1, $2, $3, 'u-ring-r', $4)",
                slot,
                completed_day,
                log_id,
                th,
            )

        # Simulate an older release filling the day during a rollback: it read
        # api_logs (tools IS NULL), stored early_ask_requests = 0, and omitted
        # content_ring_aware (default FALSE) while keeping the same DEFINITION.
        # Put a distinct total_tokens value (999) to prove incremental repair
        # updates early_ask_requests in place without overwriting other columns.
        await conn.execute(
            "INSERT INTO user_usage_daily "
            "(user_id, day, request_count, total_tokens, turns_sum, turns_count, "
            "user_turns_sum, user_turns_count, early_requests, early_ask_requests) "
            "VALUES ('u-ring-r', $1, 2, 999, 2, 2, 2, 2, 2, 0)",
            completed_day,
        )
        await conn.execute(
            "INSERT INTO user_usage_daily_coverage (day, definition, usage_definition) "
            "VALUES ($1, $2, $3) "
            "ON CONFLICT (day) DO UPDATE SET "
            "definition = EXCLUDED.definition, usage_definition = EXCLUDED.usage_definition, "
            "content_ring_aware = FALSE",
            completed_day,
            user_usage_rollup.DEFINITION,
            user_usage_rollup.USAGE_DEFINITION,
        )

        try:
            # Live ask-question reads immediately spot the stale coverage and count from the ring.
            before_fill = await user_usage_rollup.fetch_metrics(
                conn, ["u-ring-r"], user_usage_rollup.ASK_QUESTION_METRICS
            )
            assert before_fill["u-ring-r"] == {"early_requests": 2, "early_ask_requests": 1}

            # Verify _FILL_DAY_SQL touches only the one day's content + tool_sets partitions
            # and zero message partitions.
            plan_sql = user_usage_rollup._FILL_DAY_SQL.replace(
                "$1::date", f"DATE '{completed_day.isoformat()}'"
            )
            async with conn.transaction():
                await conn.execute("DELETE FROM user_usage_daily WHERE day = $1", completed_day)
                plan = await conn.fetchval(f"EXPLAIN (ANALYZE, FORMAT JSON) {plan_sql}")
                await conn.execute("DELETE FROM user_usage_daily WHERE day = $1", completed_day)
                await conn.execute(
                    "INSERT INTO user_usage_daily "
                    "(user_id, day, request_count, total_tokens, turns_sum, turns_count, "
                    "user_turns_sum, user_turns_count, early_requests, early_ask_requests) "
                    "VALUES ('u-ring-r', $1, 2, 999, 2, 2, 2, 2, 2, 0)",
                    completed_day,
                )
            read = _executed_partitions(json.loads(plan))
            assert len(read.get("api_log_content", set())) <= 1
            assert len(read.get("api_log_tool_sets", set())) <= 1
            assert "api_log_messages" not in read

            # fill_days repairs early_ask_requests incrementally without touching total_tokens.
            assert await user_usage_rollup.fill_days(conn, [completed_day]) == 1
            repaired = await conn.fetchrow(
                "SELECT d.request_count, d.total_tokens, d.early_requests, "
                "d.early_ask_requests, c.content_ring_aware "
                "FROM user_usage_daily d JOIN user_usage_daily_coverage c ON c.day = d.day "
                "WHERE d.user_id = 'u-ring-r' AND d.day = $1",
                completed_day,
            )
            assert dict(repaired) == {
                "request_count": 2,
                "total_tokens": 999,
                "early_requests": 2,
                "early_ask_requests": 1,
                "content_ring_aware": True,
            }
            # Once marked content_ring_aware = TRUE, it is no longer due.
            assert await user_usage_rollup.fill_days(conn, [completed_day]) == 0
        finally:
            await conn.execute(
                "DELETE FROM user_usage_daily_coverage WHERE day = $1", completed_day
            )


async def test_rollup_protects_partially_pruned_rollback_day_from_data_loss(pool):
    """If timestamp-based pruning removed half a day's api_logs rows, repair preserves stored totals."""
    async with pool.acquire() as conn:
        settled = await conn.fetchval(f"SELECT {user_usage_rollup.SETTLED_DAY_SQL}")
        partial_day = settled - dt.timedelta(days=3)
        slot = _slot(partial_day)
        morning = dt.datetime.combine(partial_day, dt.time(8), dt.UTC)
        evening = dt.datetime.combine(partial_day, dt.time(18), dt.UTC)

        # Morning row was already deleted from api_logs by a timestamp prune,
        # while evening row remains in api_logs and BOTH remain in the ring.
        evening_id = await conn.fetchval(
            "INSERT INTO api_logs (request_id, model_id, provider, user_id, timestamp, "
            "total_tokens, num_turns, num_user_turns) "
            "VALUES ('req-ring-partial-eve', 'm', 'p', 'u-ring-p', $1, 500, 1, 1) RETURNING id",
            evening,
        )
        ask_tools = json.dumps(TOOLS)
        th = content_hash(ask_tools)
        await conn.execute(
            "INSERT INTO api_log_tool_sets (slot, day, user_key, hash, tools) "
            "VALUES ($1, $2, 'u-ring-p', $3, $4::jsonb) ON CONFLICT DO NOTHING",
            slot,
            partial_day,
            th,
            ask_tools,
        )
        for log_id, logged_at in ((-999, morning), (evening_id, evening)):
            await conn.execute(
                "INSERT INTO api_log_content (slot, day, log_id, logged_at, user_key, tool_set_hash) "
                "VALUES ($1, $2, $3, $4, 'u-ring-p', $5)",
                slot,
                partial_day,
                log_id,
                logged_at,
                th,
            )

        # Stored rollup captured the full day before pruning (2 requests, 1000 tokens).
        await conn.execute(
            "INSERT INTO user_usage_daily "
            "(user_id, day, request_count, total_tokens, turns_sum, turns_count, "
            "user_turns_sum, user_turns_count, early_requests, early_ask_requests) "
            "VALUES ('u-ring-p', $1, 2, 1000, 2, 2, 2, 2, 2, 0)",
            partial_day,
        )
        await conn.execute(
            "INSERT INTO user_usage_daily_coverage "
            "(day, definition, usage_definition, content_ring_aware) "
            "VALUES ($1, $2, $3, FALSE) "
            "ON CONFLICT (day) DO UPDATE SET "
            "definition = EXCLUDED.definition, usage_definition = EXCLUDED.usage_definition, "
            "content_ring_aware = FALSE",
            partial_day,
            user_usage_rollup.DEFINITION,
            user_usage_rollup.USAGE_DEFINITION,
        )

        try:
            # Repair refuses to overwrite the incomplete day and leaves content_ring_aware FALSE.
            assert await user_usage_rollup.fill_days(conn, [partial_day]) == 0
            stored = await conn.fetchrow(
                "SELECT d.request_count, d.total_tokens, d.early_requests, "
                "d.early_ask_requests, c.content_ring_aware "
                "FROM user_usage_daily d JOIN user_usage_daily_coverage c ON c.day = d.day "
                "WHERE d.user_id = 'u-ring-p' AND d.day = $1",
                partial_day,
            )
            assert dict(stored) == {
                "request_count": 2,
                "total_tokens": 1000,
                "early_requests": 2,
                "early_ask_requests": 0,
                "content_ring_aware": False,
            }
            # Live metrics also keep the stored full-day totals intact.
            live = await user_usage_rollup.fetch_metrics(conn, ["u-ring-p"])
            assert live["u-ring-p"]["request_count"] == 2
            assert live["u-ring-p"]["total_tokens"] == 1000
            assert live["u-ring-p"]["early_requests"] == 2
        finally:
            await conn.execute("DELETE FROM user_usage_daily_coverage WHERE day = $1", partial_day)


async def test_rollup_repair_and_completeness_check_share_one_snapshot_under_concurrent_prune(pool):
    """A prune racing between _DAY_DUE_SQL and repair can never produce torn early_ask_requests."""
    ask_tools = json.dumps(TOOLS)
    th = content_hash(ask_tools)

    async def _seed_day(conn: Any, day: dt.date, user_id: str, prefix: str) -> int:
        slot = _slot(day)
        morning = dt.datetime.combine(day, dt.time(8), dt.UTC)
        evening = dt.datetime.combine(day, dt.time(18), dt.UTC)
        morning_id = await conn.fetchval(
            "INSERT INTO api_logs (request_id, model_id, provider, user_id, timestamp, "
            "total_tokens, num_turns, num_user_turns) "
            "VALUES ($1, 'm', 'p', $2, $3, 500, 1, 1) RETURNING id",
            f"req-ring-{prefix}-morn",
            user_id,
            morning,
        )
        evening_id = await conn.fetchval(
            "INSERT INTO api_logs (request_id, model_id, provider, user_id, timestamp, "
            "total_tokens, num_turns, num_user_turns) "
            "VALUES ($1, 'm', 'p', $2, $3, 500, 1, 1) RETURNING id",
            f"req-ring-{prefix}-eve",
            user_id,
            evening,
        )
        await conn.execute(
            "INSERT INTO api_log_tool_sets (slot, day, user_key, hash, tools) "
            "VALUES ($1, $2, $3, $4, $5::jsonb) ON CONFLICT DO NOTHING",
            slot,
            day,
            user_id,
            th,
            ask_tools,
        )
        for log_id, logged_at in ((morning_id, morning), (evening_id, evening)):
            await conn.execute(
                "INSERT INTO api_log_content (slot, day, log_id, logged_at, user_key, tool_set_hash) "
                "VALUES ($1, $2, $3, $4, $5, $6)",
                slot,
                day,
                log_id,
                logged_at,
                user_id,
                th,
            )
        await conn.execute(
            "INSERT INTO user_usage_daily "
            "(user_id, day, request_count, total_tokens, turns_sum, turns_count, "
            "user_turns_sum, user_turns_count, early_requests, early_ask_requests) "
            "VALUES ($1, $2, 2, 1000, 2, 2, 2, 2, 2, 0)",
            user_id,
            day,
        )
        await conn.execute(
            "INSERT INTO user_usage_daily_coverage "
            "(day, definition, usage_definition, content_ring_aware) "
            "VALUES ($1, $2, $3, FALSE) "
            "ON CONFLICT (day) DO UPDATE SET "
            "definition = EXCLUDED.definition, usage_definition = EXCLUDED.usage_definition, "
            "content_ring_aware = FALSE",
            day,
            user_usage_rollup.DEFINITION,
            user_usage_rollup.USAGE_DEFINITION,
        )
        return morning_id

    async with pool.acquire() as conn, pool.acquire() as pruner:
        settled = await conn.fetchval(f"SELECT {user_usage_rollup.SETTLED_DAY_SQL}")
        race_day = settled - dt.timedelta(days=4)
        morning_id = await _seed_day(conn, race_day, "u-ring-race", "race")

        # 1) Deterministic inter-statement interleaving: prune commits right
        # after _DAY_DUE_SQL returns True and right before _REPAIR_RING_ASK_SQL.
        class _PruneBeforeRepair:
            def __init__(self, inner: Any) -> None:
                self._inner = inner
                self._pruned = False

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

            async def fetchval(self, sql: str, *args: Any, **kwargs: Any) -> Any:
                if sql is user_usage_rollup._REPAIR_RING_ASK_SQL and not self._pruned:
                    self._pruned = True
                    await pruner.execute("DELETE FROM api_logs WHERE id = $1", morning_id)
                return await self._inner.fetchval(sql, *args, **kwargs)

        try:
            written = await user_usage_rollup.fill_days(_PruneBeforeRepair(conn), [race_day])
            row = await conn.fetchrow(
                "SELECT d.request_count, d.total_tokens, d.early_ask_requests, c.content_ring_aware "
                "FROM user_usage_daily d JOIN user_usage_daily_coverage c ON c.day = d.day "
                "WHERE d.user_id = 'u-ring-race' AND d.day = $1",
                race_day,
            )
            assert written == 0
            assert dict(row) == {
                "request_count": 2,
                "total_tokens": 1000,
                "early_ask_requests": 0,
                "content_ring_aware": False,
            }
        finally:
            await conn.execute("DELETE FROM user_usage_daily_coverage WHERE day = $1", race_day)

        # 2) True two-connection concurrent race: outcome must be all-or-nothing
        # (either complete repair early_ask_requests=2 & True, or clean skip 0 & False).
        for i in range(4):
            conc_day = settled - dt.timedelta(days=5 + i)
            uid = f"u-ring-crace-{i}"
            morn_id = await _seed_day(conn, conc_day, uid, f"crace-{i}")
            barrier = asyncio.Barrier(2)

            async def _run_repair(day: dt.date = conc_day, b: asyncio.Barrier = barrier) -> int:
                await b.wait()
                return await user_usage_rollup.fill_days(conn, [day])

            async def _run_prune(row_id: int = morn_id, b: asyncio.Barrier = barrier) -> None:
                await b.wait()
                await pruner.execute("DELETE FROM api_logs WHERE id = $1", row_id)

            try:
                written, _ = await asyncio.gather(_run_repair(), _run_prune())
                row = await conn.fetchrow(
                    "SELECT d.request_count, d.total_tokens, d.early_ask_requests, "
                    "c.content_ring_aware "
                    "FROM user_usage_daily d JOIN user_usage_daily_coverage c ON c.day = d.day "
                    "WHERE d.user_id = $1 AND d.day = $2",
                    uid,
                    conc_day,
                )
                state = dict(row)
                assert state in (
                    {
                        "request_count": 2,
                        "total_tokens": 1000,
                        "early_ask_requests": 2,
                        "content_ring_aware": True,
                    },
                    {
                        "request_count": 2,
                        "total_tokens": 1000,
                        "early_ask_requests": 0,
                        "content_ring_aware": False,
                    },
                ), f"torn repair state observed: {state} (written={written})"
                assert written == (1 if state["content_ring_aware"] else 0)
            finally:
                await conn.execute("DELETE FROM user_usage_daily_coverage WHERE day = $1", conc_day)


async def test_usage_insights_and_portraits_sample_ring_and_inline_rows(pool):
    """Set-oriented candidate queries find ring and inline payloads and skip privacy rows."""
    store = _writer(pool, "store")
    private_store = PostgresLogStore(pool, store_full_prompts=False, fence_secret=_SECRET)
    await _write(
        store,
        "sample-ring",
        [{"role": "user", "content": "from ring"}],
        {"user_id": "u-ring-s"},
    )
    # Dual-account row keeps its payload inline in api_logs.
    await _write(
        store,
        "sample-inline",
        [{"role": "user", "content": "from inline"}],
        {"user_id": "u-ring-s", "credential_owner_id": "u-ring-other"},
    )
    # Privacy-mode row has tools in ring but request_payload IS NULL: must not be sampled.
    await _write(
        private_store,
        "sample-private",
        [{"role": "user", "content": "secret"}],
        {"user_id": "u-ring-s"},
    )
    # Embedding row must be excluded too.
    await _write(
        store,
        "sample-embed",
        [{"role": "user", "content": "embed text"}],
        {"user_id": "u-ring-s", "request_type": "embedding"},
    )

    async with pool.acquire() as conn:
        today = await _today(conn)
        user_samples = await usage_insights._fetch_samples(
            conn, "u-ring-s", UsageInsightsRequest(limit=10)
        )
        global_samples = await usage_insights._fetch_samples(
            conn, None, UsageInsightsRequest(limit=10)
        )
        portrait_samples = await user_portraits.day_samples(conn, "u-ring-s", today)
        # User with only privacy-mode rows gets an empty sample cleanly.
        await _write(
            private_store,
            "sample-priv-only",
            [{"role": "user", "content": "hidden"}],
            {"user_id": "u-ring-priv-only"},
        )
        empty_user = await usage_insights._fetch_samples(
            conn, "u-ring-priv-only", UsageInsightsRequest(limit=10)
        )
        empty_portrait = await user_portraits.day_samples(conn, "u-ring-priv-only", today)

    assert sorted(m for s in user_samples for m in s["user_messages"]) == [
        "from inline",
        "from ring",
    ]
    assert {"from inline", "from ring"} <= {m for s in global_samples for m in s["user_messages"]}
    assert sorted(m for s in portrait_samples for m in s["user_messages"]) == [
        "from inline",
        "from ring",
    ]
    assert empty_user == []
    assert empty_portrait == []


async def test_sampling_orders_by_timestamp_and_uses_inline_partial_index(pool, monkeypatch):
    """Out-of-order id vs timestamp still draws the newest timestamp, with zero inline Seq Scan."""
    store = _writer(pool)
    await _write(
        store,
        "older-id-newer-ts",
        [{"role": "user", "content": "newest"}],
        {"user_id": "u-ring-ts"},
    )
    await _write(
        store, "newer-id-older-ts", [{"role": "user", "content": "older"}], {"user_id": "u-ring-ts"}
    )

    async with pool.acquire() as conn:
        today = await _today(conn)
        first_id = await conn.fetchval(
            "SELECT id FROM api_logs WHERE request_id = 'req-ring-older-id-newer-ts'"
        )
        second_id = await conn.fetchval(
            "SELECT id FROM api_logs WHERE request_id = 'req-ring-newer-id-older-ts'"
        )
        assert first_id < second_id
        # Give the smaller id a newer timestamp than the larger id on the same UTC day.
        t_new = dt.datetime.combine(today, dt.time(12, 5), dt.UTC)
        t_old = dt.datetime.combine(today, dt.time(11, 55), dt.UTC)
        for row_id, ts in ((first_id, t_new), (second_id, t_old)):
            await conn.execute("UPDATE api_logs SET timestamp = $1 WHERE id = $2", ts, row_id)
            await conn.execute(
                "UPDATE api_log_content SET logged_at = $1, day = $2 WHERE log_id = $3",
                ts,
                today,
                row_id,
            )

        # Cap _SAMPLE_POOL to 1 so only the single newest candidate enters the pool.
        monkeypatch.setattr(usage_insights, "_SAMPLE_POOL", 1)
        global_draw = await usage_insights._fetch_samples(conn, None, UsageInsightsRequest(limit=1))
        user_draw = await usage_insights._fetch_samples(
            conn, "u-ring-ts", UsageInsightsRequest(limit=1)
        )

        # Insert enough ring-only rows on api_logs so table size exceeds single-page
        # seqscan threshold, analyze, and verify default planner uses the partial
        # inline index with 0 rows scanned (no enable_seqscan=off override).
        await conn.execute(
            "INSERT INTO api_logs (request_id, model_id, provider, user_id, timestamp, metadata) "
            "SELECT 'req-ring-bulk-' || g, 'm', 'p', 'u-ring-ts', $1, "
            "       jsonb_build_object('pad', repeat('x', 200)) "
            "FROM generate_series(1, 500) AS g",
            t_old,
        )
        await conn.execute("ANALYZE api_logs")
        inline_plan_raw = await conn.fetchval(
            "EXPLAIN (ANALYZE, FORMAT JSON) "
            "SELECT l.id, l.timestamp FROM api_logs l "
            "WHERE l.user_id IS NOT NULL AND l.request_payload IS NOT NULL "
            "ORDER BY l.timestamp DESC LIMIT 5000"
        )

    assert [m for s in global_draw for m in s["user_messages"]] == ["newest"]
    assert [m for s in user_draw for m in s["user_messages"]] == ["newest"]
    inline_plan = json.loads(inline_plan_raw)[0]["Plan"]
    plan_text = json.dumps(inline_plan)
    assert "idx_api_logs_inline_payload_ts" in plan_text
    assert "Seq Scan" not in plan_text
