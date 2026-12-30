"""The Responses API store against Postgres.

The router tests use an in-memory stand-in, so this is where the SQL runs. It
carries two promises the router relies on: a delete scoped to an owner removes
nothing of anyone else's, and a hard delete purges every stored conversation of
that user and no other. Privacy mode stops writes but must leave reads and both
deletes working, or stored rows could no longer be erased.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from types import SimpleNamespace

import pytest
import pytest_asyncio

from serving.storage import responses_store
from serving.storage.responses_store import ResponseStore
from tests.fixtures import postgres

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def pool():
    pool = await postgres.create_pool(min_size=1, max_size=3)
    try:
        yield pool
    finally:
        await pool.close()


@pytest.fixture
def users(pool):
    """Two user ids unique to this test; their rows are removed afterwards."""
    tag = uuid.uuid4().hex[:8]
    return f"rs-alice-{tag}", f"rs-bob-{tag}"


@pytest_asyncio.fixture
async def store(pool, users):
    store = ResponseStore(pool)
    try:
        yield store
    finally:
        for user in users:
            await store.delete_user_responses(user)


def _rid() -> str:
    return f"resp_{uuid.uuid4().hex}"


async def _save(store: ResponseStore, user: str, rid: str | None = None, **overrides) -> str:
    rid = rid or _rid()
    fields = {
        "response_id": rid,
        "user_id": user,
        "response": {"id": rid, "status": "completed", "output": [{"text": "héllo ✓"}]},
        "messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "héllo ✓", "reasoning_content": "thought"},
        ],
        "previous_response_id": None,
        "model": "glm-4.7",
    }
    fields.update(overrides)
    await store.save(**fields)
    return rid


async def test_an_id_text_cannot_hold_names_no_response(store, users):
    alice, _ = users
    for rid in ("resp_\x00", "resp_\ud800"):
        assert await store.get_response(rid, user_id=alice) is None
        assert await store.get_conversation(rid, user_id=alice) is None
        assert await store.conversation_size(rid, user_id=alice) is None
        assert await store.delete(rid, user_id=alice) is False


async def _row(store: ResponseStore, rid: str) -> dict | None:
    """The stored row, whoever owns it, its JSON decoded."""
    async with store._pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, user_id, response, messages, previous_response_id, model "
            "FROM openai_responses WHERE id = $1",
            rid,
        )
    if row is None:
        return None
    return {
        **row,
        "response": json.loads(row["response"]),
        "messages": json.loads(row["messages"]),
    }


async def test_a_saved_response_is_stored_as_saved(store, users):
    alice, _ = users
    first = await _save(store, alice)
    second = await _save(store, alice, previous_response_id=first, model="other-model")

    row = await _row(store, second)
    assert row == {
        "id": second,
        "user_id": alice,
        "response": {"id": second, "status": "completed", "output": [{"text": "héllo ✓"}]},
        "messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "héllo ✓", "reasoning_content": "thought"},
        ],
        "previous_response_id": first,
        "model": "other-model",
    }
    assert await _row(store, _rid()) is None


async def test_saving_an_id_again_replaces_the_turn_but_never_the_owner(store, users):
    """An aborted stream is saved, then re-saved; the row must stay its owner's."""
    alice, bob = users
    rid = await _save(store, alice, response={"status": "incomplete"})

    await _save(store, bob, rid, response={"status": "completed"}, messages=[], model="m2")

    row = await _row(store, rid)
    assert row["user_id"] == alice
    assert row["response"] == {"status": "completed"}
    assert row["messages"] == []
    assert row["model"] == "m2"


async def test_a_delete_scoped_to_another_user_removes_nothing(store, users):
    alice, bob = users
    rid = await _save(store, alice)

    assert await store.delete(rid, user_id=bob) is False
    assert await _row(store, rid) is not None

    assert await store.delete(rid, user_id=alice) is True
    assert await _row(store, rid) is None
    assert await store.delete(rid, user_id=alice) is False


async def test_a_hard_delete_purges_every_response_of_that_user_only(store, users):
    alice, bob = users
    alice_rows = [await _save(store, alice) for _ in range(3)]
    bob_row = await _save(store, bob)

    assert await store.delete_user_responses(alice) == 3

    for rid in alice_rows:
        assert await _row(store, rid) is None
    assert (await _row(store, bob_row))["user_id"] == bob
    assert await store.delete_user_responses(alice) == 0


async def test_a_hard_delete_stopped_part_way_goes_on_from_there(pool, store, users, monkeypatch):
    monkeypatch.setattr(responses_store, "_ERASE_SLICE_ROWS", 2, raising=False)
    alice, _ = users
    for _ in range(5):
        await _save(store, alice)
    statements = 0

    @contextlib.asynccontextmanager
    async def acquire():
        async with pool.acquire() as conn:

            async def execute(sql, *args):
                nonlocal statements
                statements += 1
                if statements == 2:
                    raise TimeoutError
                return await conn.execute(sql, *args)

            yield SimpleNamespace(execute=execute)

    with pytest.raises(TimeoutError):
        await ResponseStore(SimpleNamespace(acquire=acquire)).delete_user_responses(alice)

    assert await store.delete_user_responses(alice) == 3


async def test_a_hard_delete_reads_the_owners_rows_not_the_table(pool, users):
    """Even an owner of half the rows, for whom the planner would read the table."""
    alice, _ = users
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(
            "INSERT INTO openai_responses (id, user_id, response, messages, created_at) "
            "SELECT $1 || '-' || g, CASE WHEN g % 2 = 0 THEN $1 ELSE $1 || '-' || g END, '{}', "
            "'[]', now() - make_interval(mins => g) FROM generate_series(1, 4000) AS g",
            alice,
        )
        await conn.execute("ANALYZE openai_responses")
        plan = "\n".join(
            r[0]
            for r in await conn.fetch("EXPLAIN " + responses_store._ERASE_SLICE_SQL, alice, 200)
        )
        await conn.execute("DELETE FROM openai_responses WHERE id LIKE $1 || '-%'", alice)

    assert "Seq Scan on openai_responses" not in plan, plan
    assert "idx_openai_responses_user" in plan


async def test_privacy_mode_stops_writes_but_not_reads_or_erasure(pool, store, users):
    alice, _ = users
    kept = await _save(store, alice)
    erased = await _save(store, alice)
    private = ResponseStore(pool, persist_enabled=False)

    refused = await _save(private, alice)
    await _save(private, alice, kept, response={"status": "overwritten"})

    assert await _row(store, refused) is None
    assert json.loads(await private.get_response(kept, user_id=alice))["status"] == "completed"
    assert await private.delete(erased, user_id=alice) is True
    assert await private.delete_user_responses(alice) == 1


async def test_a_corrupt_json_column_reads_as_none_not_an_exception():
    assert responses_store._load_json('{"ok": true}') == {"ok": True}
    assert responses_store._load_json(b"[1]") == [1]
    assert responses_store._load_json("{not json") is None
    assert responses_store._load_json({"already": "decoded"}) == {"already": "decoded"}


async def _age(pool, rid: str, days: float) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE openai_responses SET created_at = now() - make_interval(secs => $2) "
            "WHERE id = $1",
            rid,
            days * 86400,
        )


async def _exists(store: ResponseStore, rid: str) -> bool:
    return await _row(store, rid) is not None


async def test_the_retention_purge_removes_responses_older_than_30_days_only(pool, store, users):
    alice, bob = users
    expired = [await _save(store, alice) for _ in range(3)] + [await _save(store, bob)]
    kept = [await _save(store, alice), await _save(store, bob)]
    for rid in expired:
        await _age(pool, rid, 30.01)
    await _age(pool, kept[0], 29.99)

    # Two at a time: the purge keeps going until a statement finds fewer.
    assert await responses_store.purge_expired(pool, batch=2) >= len(expired)

    assert [await _exists(store, rid) for rid in expired] == [False] * len(expired)
    assert [await _exists(store, rid) for rid in kept] == [True, True]
    assert await responses_store.purge_expired(pool) == 0


async def test_a_chain_older_than_the_retention_continues_from_its_newest_turn(pool, store, users):
    """Each turn carries the whole conversation, so purging the old turns loses nothing of it."""
    alice, _ = users
    first = await _save(store, alice, messages=[{"role": "user", "content": "turn 1"}])
    conversation = [
        {"role": "user", "content": "turn 1"},
        {"role": "assistant", "content": "reply 1"},
        {"role": "user", "content": "turn 2"},
    ]
    latest = await _save(store, alice, previous_response_id=first, messages=conversation)
    await _age(pool, first, 31)

    await responses_store.purge_expired(pool)

    assert not await _exists(store, first)
    assert (await _row(store, latest))["messages"] == conversation


async def test_the_retention_purge_reads_the_owner_index_not_the_table(pool, users):
    """Many owners and rows: the plan walks idx_openai_responses_user and the primary key."""
    tag = users[0]
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO openai_responses (id, user_id, response, messages, created_at) "
            "SELECT $1 || '-' || g, $1 || '-' || (g % 40), '{}', "
            "jsonb_build_array(jsonb_build_object('content', repeat('x', 500))), "
            "now() - make_interval(days => g % 60) "
            "FROM generate_series(1, 4000) AS g",
            tag,
        )
        try:
            await conn.execute("ANALYZE openai_responses")
            plan = "\n".join(
                r[0] for r in await conn.fetch("EXPLAIN " + responses_store._PURGE_SQL, 30, 1000)
            )
        finally:
            await conn.execute("DELETE FROM openai_responses WHERE user_id LIKE $1 || '-%'", tag)

    assert "Seq Scan on openai_responses" not in plan, plan
    assert "idx_openai_responses_user" in plan
    assert "openai_responses_pkey" in plan


async def test_a_get_reads_the_owners_response_alone(store, users):
    """What GET serves: the owner's Responses object, matched in SQL, without the conversation."""
    alice, bob = users
    rid = await _save(store, alice)

    body = await store.get_response(rid, user_id=alice)

    assert json.loads(body) == {"id": rid, "status": "completed", "output": [{"text": "héllo ✓"}]}
    assert await store.get_response(rid, user_id=bob) is None
    assert await store.get_response(_rid(), user_id=alice) is None


async def test_a_follow_up_reads_the_owners_conversation_and_its_stored_size(store, users):
    alice, bob = users
    rid = await _save(store, alice)

    stored, size = await store.get_conversation(rid, user_id=alice)

    assert responses_store.decode_conversation(stored) == [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "héllo ✓", "reasoning_content": "thought"},
    ]
    async with store._pool.acquire() as conn:
        assert size == await conn.fetchval(
            "SELECT octet_length(messages::text) FROM openai_responses WHERE id = $1", rid
        )
    # Measured as the bytes of the text asyncpg hands back, non-ASCII included.
    assert size == len(stored.encode())
    assert await store.conversation_size(rid, user_id=alice) == size
    assert await store.get_conversation(rid, user_id=bob) is None
    assert await store.conversation_size(rid, user_id=bob) is None


@pytest.mark.parametrize("refused", ["\x00", "\ud83d"], ids=["nul", "surrogate"])
async def test_text_postgres_refuses_does_not_lose_the_turn(store, users, refused):
    """A NUL or an unpaired surrogate becomes U+FFFD; the rest of the turn is as it was sent."""
    alice, _ = users
    nested: list = []
    for _ in range(100):
        nested = [nested]
    rid = await _save(
        store,
        alice,
        response={"output": [{"text": f"a{refused}b \U0001f600"}]},
        messages=[{"role": "tool", f"k{refused}": f"a{refused}b", "nested": nested}],
    )

    body = await store.get_response(rid, user_id=alice)
    stored, _ = await store.get_conversation(rid, user_id=alice)

    assert json.loads(body) == {"output": [{"text": "a\ufffdb \U0001f600"}]}
    assert responses_store.decode_conversation(stored) == [
        {"role": "tool", "k\ufffd": "a\ufffdb", "nested": nested}
    ]
