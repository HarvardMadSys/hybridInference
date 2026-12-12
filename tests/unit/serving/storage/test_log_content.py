"""The content ring's stored form, without a database.

What a row's content becomes before it reaches ``api_log_content``,
``api_log_messages`` and ``api_log_tool_sets``: each message as ``json.dumps`` of
itself under the first 16 bytes of its SHA-256, the order in the content row,
the tool list once under a key its field order does not change, and the account
it is shared within. The rebuild these tests do by hand is the one
``api_logs_full`` does in SQL; ``tests/integration/serving/storage/test_log_content_postgres.py``
checks the view itself.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import math

import pytest

from serving.storage.log_content import (
    HASH_BYTES,
    RING_PARAM_COUNT,
    RING_SLOTS,
    LogContent,
    Prompt,
    content_hash,
    ring_ctes,
    ring_user_key,
    tool_set,
)
from tests.fixtures.api_log_capture import _log, _store_with_capture, in_ring, logged_content

#: Prompts of the shapes the gateway logs, each one a list of messages.
MESSAGE_LISTS = [
    [],
    [{"role": "user", "content": "hi"}],
    [
        {"role": "system", "content": "Réponds en français. 你好 ✓ 😀"},
        {"role": "user", "content": 'line\nbreak "quoted" \\ back\tslash \u2028'},
    ],
    [
        {"role": "user", "content": [{"type": "text", "text": "look", "cache_control": None}]},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "read", "arguments": '{"path": "a.py", "n": [1, 2.5]}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": [{"type": "text", "text": "x"}]},
        {"role": "user", "content": "again", "n": 1e100, "f": 0.1, "b": True, "z": None},
    ],
    [{"role": "user", "content": "same"}, {"role": "user", "content": "same"}],
]


def rebuilt(params: tuple) -> str | None:
    """The prompt as ``api_logs_full`` puts it back from :meth:`LogContent.ring_params`."""
    _user, hashes, bodies, prompt_hashes, prompt_text = params[:5]
    if prompt_hashes is None:
        return prompt_text
    by_hash = dict(zip(hashes, bodies, strict=True))
    return "[" + ", ".join(by_hash[h] for h in prompt_hashes) + "]"


def content_of(prompt: object, **overrides) -> LogContent:
    fields = {
        "user_id": "u1",
        "credential_owner_id": None,
        "prompt": Prompt.of(prompt),
        "response": None,
        "request_payload": None,
        "tools": None,
    }
    fields.update(overrides)
    return LogContent.build(**fields)


def test_the_service_knows_the_slots_the_migration_made():
    """The hard delete walks every slot; a ring of another size is a new revision."""
    ring = importlib.import_module("migrations.versions.0044_api_log_content_ring")

    assert RING_SLOTS == ring.SLOTS == 16


def test_the_key_is_the_first_sixteen_bytes_of_sha256():
    assert HASH_BYTES == 16
    assert content_hash("héllo") == hashlib.sha256("héllo".encode()).digest()[:16]
    assert len(content_hash("")) == 16


@pytest.mark.parametrize("messages", MESSAGE_LISTS, ids=range(len(MESSAGE_LISTS)))
def test_a_message_list_is_stored_message_by_message_and_rebuilt_byte_for_byte(messages):
    prompt = Prompt.of(messages)

    assert prompt.text is None
    assert prompt.messages == tuple(json.dumps(m) for m in messages)
    # What api_logs.prompt held, and what the view gives back.
    assert prompt.column == json.dumps(messages)
    assert rebuilt(content_of(messages).ring_params()) == json.dumps(messages)


@pytest.mark.parametrize(
    "prompt",
    ["plain text", "", [{"role": "user", "content": "x"}, "not a message"], [1, 2], None],
)
def test_any_other_prompt_is_stored_as_the_column_held_it(prompt):
    stored = Prompt.of(prompt)

    expected = json.dumps(prompt) if isinstance(prompt, list) else str(prompt)
    assert stored.messages is None
    assert stored.text == expected == stored.column
    params = content_of(prompt).ring_params()
    assert params[3] is None  # no message hashes
    assert params[1] == params[2] == []
    assert rebuilt(params) == expected


def test_a_message_repeated_in_one_prompt_is_stored_once_and_kept_in_place():
    messages = [{"role": "user", "content": "go"}, {"role": "assistant", "content": "ok"}] * 3

    _user, hashes, bodies, prompt_hashes, *_ = content_of(messages).ring_params()

    assert len(hashes) == len(bodies) == 2
    # Inserted in the order of their hashes, as every writer inserts them.
    assert hashes == sorted(hashes)
    assert dict(zip(hashes, bodies, strict=True)) == {
        content_hash(json.dumps(m)): json.dumps(m) for m in messages[:2]
    }
    assert len(prompt_hashes) == 6
    assert prompt_hashes[0] == prompt_hashes[2] == prompt_hashes[4] != prompt_hashes[1]
    assert all(len(h) == HASH_BYTES for h in prompt_hashes)


def test_the_parameters_follow_the_statement():
    content = content_of(
        [{"role": "user", "content": "q"}],
        response="answer",
        request_payload='{"model": "m"}',
        tools=[{"name": "Bash"}],
    )

    params = content.ring_params()

    assert len(params) == RING_PARAM_COUNT
    user_key, _hashes, _bodies, _order, prompt_text, tool_hash, tools, response, payload = params
    assert (user_key, prompt_text, response, payload) == ("u1", None, "answer", '{"model": "m"}')
    assert (tools, tool_hash) == tool_set([{"name": "Bash"}])
    sql = ring_ctes(42)
    assert "$42::text" in sql and "$50::jsonb" in sql and "$51" not in sql


def test_a_tool_list_is_keyed_whatever_the_order_of_its_fields():
    first = tool_set([{"type": "function", "function": {"name": "f", "parameters": {"a": 1}}}])
    second = tool_set([{"function": {"parameters": {"a": 1}, "name": "f"}, "type": "function"}])
    other = tool_set([{"type": "function", "function": {"name": "g", "parameters": {"a": 1}}}])

    assert first[1] == second[1] != other[1]
    # Stored as sent: the field order is jsonb's business.
    assert json.loads(first[0]) == json.loads(second[0])
    assert tool_set(None) is None and tool_set([]) is None


def test_a_tool_list_is_stored_as_the_column_held_it():
    tools = [{"name": "t", "limit": math.inf, "nested": ({"x": math.nan},)}]

    text, _key = tool_set(tools)

    assert text == '[{"name": "t", "limit": null, "nested": [{"x": null}]}]'


@pytest.mark.parametrize(
    ("user_id", "owner", "key"),
    [
        ("u1", None, "u1"),
        ("u1", "u1", "u1"),
        (None, "owner", "owner"),
        ("", "owner", "owner"),
        (None, None, ""),
        ("", "", ""),
        ("u1", "owner", None),
    ],
)
def test_the_account_content_is_shared_within(user_id, owner, key):
    assert ring_user_key(user_id, owner) == key


def test_content_goes_to_the_ring_and_leaves_the_row_empty():
    content = content_of([{"role": "user", "content": "q"}], response="a", tools=[{"name": "t"}])

    assert content.in_ring
    assert content.row_columns() == (None, None, None, None)


def test_a_row_naming_two_accounts_keeps_its_content_in_its_columns():
    """Erasing either account deletes the row, and so the content with it."""
    messages = [{"role": "user", "content": "q"}]
    content = content_of(
        messages,
        credential_owner_id="owner",
        response="a",
        request_payload='{"model": "m"}',
        tools=[{"name": "t"}],
    )

    assert content.user_key is None
    assert not content.in_ring
    assert content.row_columns() == (
        json.dumps(messages),
        "a",
        '{"model": "m"}',
        '[{"name": "t"}]',
    )


def test_a_row_with_nothing_to_store_does_not_reach_the_ring():
    content = LogContent.build(
        user_id="u1",
        credential_owner_id=None,
        prompt=None,
        response=None,
        request_payload=None,
        tools=None,
    )

    assert content.empty and not content.in_ring
    assert content.row_columns() == (None, None, None, None)


async def test_the_store_writes_content_to_the_ring_in_the_insert_statement():
    store, conn = _store_with_capture()
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}]

    await _log(
        store,
        prompt=messages,
        params={"tools": [{"name": "Bash"}]},
        metadata={"user_id": "u1"},
        request_payload={"model": "glm-5.1", "messages": messages, "top_k": 3},
    )

    args = conn.execute.await_args.args
    assert in_ring(args)
    assert conn.execute.await_count == 1
    assert "RETURNING id, timestamp AS logged_at" in args[0]
    content = logged_content(args)
    assert content["prompt"] == json.dumps(messages)
    assert json.loads(content["response"]) == {"message": {"content": "ok"}}
    assert json.loads(content["request_payload"]) == {"model": "glm-5.1", "top_k": 3}
    assert json.loads(content["tools"]) == [{"name": "Bash"}]
    assert args[-RING_PARAM_COUNT] == "u1"


async def test_with_full_content_off_only_the_tool_list_is_stored_as_before():
    store, conn = _store_with_capture()

    await _log(
        store,
        store_full_content=False,
        params={"tools": [{"name": "Bash"}]},
        metadata={"user_id": "u1"},
        request_payload={"model": "glm-5.1"},
    )

    content = logged_content(conn.execute.await_args.args)
    assert content == {
        "prompt": None,
        "response": None,
        "request_payload": None,
        "tools": '[{"name": "Bash"}]',
    }
