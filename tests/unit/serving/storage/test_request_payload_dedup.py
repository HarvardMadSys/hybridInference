"""Tests for dropping already-columned content from ``api_logs.request_payload``.

``messages`` and ``tools`` are written to the dedicated ``prompt`` and ``tools``
columns of the same row, so storing them again inside the raw body was pure
duplication — the reason ``request_payload`` grew to roughly half of a 517 GB
table.

The contract these tests pin is that the dedup is *verified*, never assumed: a
key is dropped only when this row demonstrably stores the same value elsewhere.
Two real cases would otherwise lose data outright:

* the ``prompt`` column on the OpenAI-compat surface is a pydantic
  re-serialization (``ChatMessage`` is ``extra="ignore"``), so per-message
  extras a client sent — ``cache_control``, ``prefix`` — exist only in the body;
* early-error rows log ``early_params``, which carries no ``tools``, so the
  ``tools`` column is NULL and the body holds the only copy.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.storage.bounded_log import LOGGED_FIELDS_MAX_CHARS
from serving.storage.database import DatabaseLogger
from serving.storage.payload_dedup import MESSAGE_RESIDUAL_KEY, strip_duplicated_payload_keys
from tests.fixtures.api_log_capture import _log, _store_with_capture, logged_content

# conn.execute is called as (sql, $1, $2, ...), so placeholder $N maps to args[N].
# The content itself may be in the content ring's parameters instead of its
# columns: logged_content reads it from wherever the insert put it.
METADATA_ARG = 25

SAMPLE_MESSAGES = [{"role": "user", "content": "hi"}]
SAMPLE_TOOLS = [{"name": "Bash"}]


def _db_logger_with_capture() -> tuple[DatabaseLogger, MagicMock]:
    """Return a DatabaseLogger wired to a mock pool, plus the captured conn."""
    conn = MagicMock()
    conn.execute = AsyncMock(return_value="INSERT 0 1")
    acquire_cm = MagicMock()
    acquire_cm.__aenter__ = AsyncMock(return_value=conn)
    acquire_cm.__aexit__ = AsyncMock(return_value=None)
    pool = MagicMock()
    pool.acquire.return_value = acquire_cm
    db = DatabaseLogger({}, store_full_prompts=True)
    db.pool = pool
    return db, conn


def _sample_body() -> dict:
    return {
        "model": "glm-5.1",
        "messages": [dict(m) for m in SAMPLE_MESSAGES],
        "tools": [dict(t) for t in SAMPLE_TOOLS],
        "system": "You are Claude Code, an agent.",
        "stream": True,
        "temperature": 0.4,
        "max_tokens": 256,
        "tool_choice": "auto",
        "response_format": {"type": "json_object"},
        "thinking": {"type": "disabled"},
    }


def _stripped(payload, **kwargs):
    """Strip against the sample columns unless a test overrides them."""
    kwargs.setdefault("stored_messages", SAMPLE_MESSAGES)
    kwargs.setdefault("stored_tools", SAMPLE_TOOLS)
    return strip_duplicated_payload_keys(payload, **kwargs)


# -- helper: what gets dropped ------------------------------------------------


def test_does_not_mutate_the_caller_dict() -> None:
    """Callers keep reading the body after logging — it must survive intact."""
    body = _sample_body()
    _stripped(body)
    assert body["messages"] == SAMPLE_MESSAGES
    assert body["tools"] == SAMPLE_TOOLS


def test_passes_through_shapes_with_nothing_to_strip() -> None:
    assert _stripped(None) is None
    payload = {"model": "glm-5.1", "input": "embed me"}
    assert _stripped(payload) is payload
    assert _stripped("not json at all") == "not json at all"
    assert _stripped("[1, 2, 3]") == "[1, 2, 3]"
    assert _stripped(123) == 123


# -- helper: what is deliberately KEPT ----------------------------------------


def test_keeps_messages_when_they_cannot_be_aligned() -> None:
    """Different length or non-dict entries: cannot verify, so keep everything."""
    body = _sample_body()
    assert _stripped(body, stored_messages=[])["messages"] == SAMPLE_MESSAGES
    assert _stripped(body, stored_messages=None)["messages"] == SAMPLE_MESSAGES
    assert _stripped(body, stored_messages="not a list")["messages"] == SAMPLE_MESSAGES


def test_never_overwrites_a_clients_own_messages_extra_field() -> None:
    """A vendor field of that name must survive; residuals defer to it."""
    body = _sample_body()
    body["messages"] = [{"role": "user", "content": "hi", "cache_control": {"type": "ephemeral"}}]
    body[MESSAGE_RESIDUAL_KEY] = {"vendor": "do not clobber"}
    stored = [{"role": "user", "content": "hi"}]

    stripped = _stripped(body, stored_messages=stored)

    assert stripped[MESSAGE_RESIDUAL_KEY] == {"vendor": "do not clobber"}
    # Dedup is skipped for this row rather than losing the field.
    assert stripped["messages"] == body["messages"]


def test_keeps_messages_whose_content_the_column_did_not_store() -> None:
    """A truncated/redacted prompt column must not license dropping the body."""
    body = _sample_body()
    stored = [{"role": "user", "content": "[redacted]"}]
    stripped = _stripped(body, stored_messages=stored)
    assert stripped[MESSAGE_RESIDUAL_KEY] == [{"content": "hi"}]


# -- PostgresLogStore write path ---------------------------------------------


@pytest.mark.asyncio
async def test_postgres_store_strips_duplicated_keys_but_keeps_the_rest() -> None:
    store, conn = _store_with_capture()
    body = _sample_body()
    await _log(store, params={"tools": body["tools"]}, request_payload=body)

    args = conn.execute.await_args.args
    stored = json.loads(logged_content(args)["request_payload"])
    assert "messages" not in stored
    assert "tools" not in stored
    # Everything unique to the body survives, ``system`` above all: it is the
    # only stored copy of the Anthropic-surface system prompt.
    assert stored["model"] == "glm-5.1"
    assert stored["system"] == "You are Claude Code, an agent."
    assert stored["stream"] is True
    assert stored["temperature"] == 0.4
    assert stored["response_format"] == {"type": "json_object"}

    # The stripped content is not lost: it is stored as the row's prompt and tools.
    assert json.loads(logged_content(args)["prompt"])[0]["content"] == "hi"
    assert json.loads(logged_content(args)["tools"])[0]["name"] == "Bash"


@pytest.mark.asyncio
async def test_postgres_store_bounds_fields_the_gateway_ignored_on_each_message() -> None:
    """``ChatMessage`` drops a field it does not declare; the body kept every one."""
    store, conn = _store_with_capture()
    sent = [{"role": "user", "content": "hi", "pad": "p" * 2_000_000}]
    await _log(
        store,
        prompt=[{"role": "user", "content": "hi"}],
        request_payload={"model": "glm-5.1", "messages": sent},
        metadata={"user_id": "u1"},
    )

    args = conn.execute.await_args.args
    stored = json.loads(logged_content(args)["request_payload"])
    assert "messages" not in stored
    assert len(logged_content(args)["request_payload"]) < 1.1 * LOGGED_FIELDS_MAX_CHARS
    assert stored["messages_extra"][0]["pad"].startswith("ppp")
    assert json.loads(args[METADATA_ARG])["payload_truncated"] is True
    assert json.loads(logged_content(args)["prompt"]) == [{"role": "user", "content": "hi"}]


@pytest.mark.asyncio
async def test_postgres_store_does_not_mutate_the_caller_payload() -> None:
    store, _conn = _store_with_capture()
    body = _sample_body()
    await _log(store, params={"tools": body["tools"]}, request_payload=body)
    assert body == _sample_body()


@pytest.mark.asyncio
async def test_postgres_store_privacy_mode_still_stores_no_payload() -> None:
    store, conn = _store_with_capture()
    await _log(store, store_full_content=False, request_payload=_sample_body())
    assert logged_content(conn.execute.await_args.args)["request_payload"] is None


# -- DatabaseLogger write path -----------------------------------------------


@pytest.mark.asyncio
async def test_database_logger_strips_duplicated_keys_but_keeps_the_rest() -> None:
    db, conn = _db_logger_with_capture()
    body = _sample_body()
    await db.log_request(
        request_id="req-1",
        model_id="glm-5.1",
        provider="zhipu",
        prompt=body["messages"],
        response={"message": {"content": "ok"}},
        usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        latency_ms=10,
        status_code=200,
        params={"tools": body["tools"]},
        request_payload=body,
    )

    args = conn.execute.await_args.args
    stored = json.loads(logged_content(args)["request_payload"])
    assert "messages" not in stored
    assert "tools" not in stored
    assert stored["model"] == "glm-5.1"
    assert stored["system"] == "You are Claude Code, an agent."
    assert json.loads(logged_content(args)["prompt"])[0]["content"] == "hi"
    assert json.loads(logged_content(args)["tools"])[0]["name"] == "Bash"
    # The caller's body is untouched.
    assert body == _sample_body()


@pytest.mark.asyncio
async def test_database_logger_keeps_tools_on_an_early_error_row() -> None:
    db, conn = _db_logger_with_capture()
    body = _sample_body()
    await db.log_request(
        request_id="req-1",
        model_id="glm-5.1",
        provider="zhipu",
        prompt=body["messages"],
        response=None,
        usage=None,
        latency_ms=3,
        status_code=404,
        params={"stream": False},
        request_payload=body,
    )

    args = conn.execute.await_args.args
    assert logged_content(args)["tools"] is None
    assert json.loads(logged_content(args)["request_payload"])["tools"] == SAMPLE_TOOLS


@pytest.mark.asyncio
async def test_database_logger_handles_json_string_and_none_payloads() -> None:
    db, conn = _db_logger_with_capture()
    base = {
        "request_id": "req-1",
        "model_id": "glm-5.1",
        "provider": "zhipu",
        "prompt": [{"role": "user", "content": "hi"}],
        "response": {"message": {"content": "ok"}},
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        "latency_ms": 10,
        "status_code": 200,
    }
    await db.log_request(**base, request_payload=json.dumps(_sample_body()))
    inner = json.loads(logged_content(conn.execute.await_args.args)["request_payload"])
    assert isinstance(inner, str)
    assert "messages" not in json.loads(inner)

    db2, conn2 = _db_logger_with_capture()
    await db2.log_request(**base, request_payload=None)
    assert logged_content(conn2.execute.await_args.args)["request_payload"] is None


@pytest.mark.asyncio
async def test_response_identity_survives_privacy_mode_without_content_or_metadata_spoofing():
    store, conn = _store_with_capture()
    metadata = {"agent_job_id": "thread:1", "response_id": "spoofed"}
    await _log(
        store,
        store_full_content=False,
        metadata=metadata,
        response={"id": "msg_123", "content": "private response"},
    )
    args = conn.execute.await_args.args
    assert logged_content(args)["prompt"] is None
    assert logged_content(args)["response"] is None
    assert logged_content(args)["request_payload"] is None
    assert json.loads(args[METADATA_ARG])["response_id"] == "msg_123"
    assert "private response" not in args[METADATA_ARG]
    assert metadata["response_id"] == "spoofed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response_id", [None, "", "a" * 257, "id\x00suffix", {"secret": "value"}, "with space"]
)
async def test_invalid_response_identity_is_never_reconstructed_or_truncated(response_id):
    store, conn = _store_with_capture()
    await _log(
        store,
        store_full_content=False,
        metadata={"response_id": "spoofed"},
        response={"id": response_id},
    )
    assert "response_id" not in json.loads(conn.execute.await_args.args[METADATA_ARG] or "{}")
