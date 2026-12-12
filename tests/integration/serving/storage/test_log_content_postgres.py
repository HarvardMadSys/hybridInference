"""The content ring against PostgreSQL: what the writers store, what ``api_logs_full`` gives back.

Each request's content goes to ``api_log_content``, its messages and tool list
once per account and day to ``api_log_messages`` and ``api_log_tool_sets``
(:mod:`serving.storage.log_content`). These tests write through both writers,
read through the view, expire days with ``api_log_content_expire`` and erase an
account. They empty the three tables around each test: nothing else relies on
what another test file left there.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from typing import Any

import pytest
import pytest_asyncio

from serving.storage import user_usage_rollup
from serving.storage.database import DatabaseLogger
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

    await _wipe()
    try:
        yield pool
    finally:
        await _wipe()
        await pool.close()


def _writer(pool: Any, kind: str) -> Any:
    if kind == "store":
        return PostgresLogStore(pool, store_full_prompts=True, fence_secret=_SECRET)
    logger = DatabaseLogger({}, store_full_prompts=True, fence_secret=_SECRET)
    logger.pool = pool
    return logger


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


@pytest.mark.parametrize("kind", ["store", "logger"])
@pytest.mark.parametrize("shape", list(SHAPES))
async def test_the_view_gives_back_what_the_row_itself_held(pool, kind, shape):
    """The same request read back from the ring and from a row that kept its content."""
    writer = _writer(pool, kind)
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
    """It never waits in line for its lock, so readers never wait behind it."""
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
