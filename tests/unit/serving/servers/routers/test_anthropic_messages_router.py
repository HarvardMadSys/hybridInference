"""End-to-end tests for the Anthropic Messages router (non-streaming)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import aiohttp
import pytest

from serving.servers.routers import anthropic_messages
from serving.surfaces.messages import (
    settlement as messages_settlement,
    streaming as messages_streaming,
)
from tests.fixtures.upstream_errors import answer_with_a_web_page

NATIVE_MODEL = "claude-opus-4.7"
OPENAI_MODEL = "glm-4.7"


def _auth():
    from tests.fixtures.server_app import ANTHROPIC_TEST_API_KEY

    return {"x-api-key": ANTHROPIC_TEST_API_KEY}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        pytest.param("/v1/messages", id="v1-messages"),
        # The alias reaches the same handler.
        pytest.param("/anthropic/v1/messages", id="anthropic-v1-messages-alias"),
    ],
)
async def test_v1_messages_native_identity_passthrough(anthropic_test_client, monkeypatch, path):
    upstream_resp = {
        "id": "msg_native",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-4-7",
        "content": [{"type": "text", "text": "Hi"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 5, "output_tokens": 1},
    }

    async def fake_post(self, url, json=None, headers=None, timeout=None):
        return upstream_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post", fake_post)

    body = {
        "model": NATIVE_MODEL,
        "max_tokens": 50,
        "messages": [{"role": "user", "content": "hi"}],
    }
    r = await anthropic_test_client.post(path, json=body, headers=_auth())
    assert r.status_code == 200
    assert r.json() == upstream_resp


@pytest.mark.asyncio
async def test_v1_messages_native_streaming_passthrough(anthropic_test_client, monkeypatch):
    upstream_sse = (
        b"event: message_start\n"
        b'data: {"type":"message_start","message":{"id":"msg_s","model":"claude-opus-4-7",'
        b'"role":"assistant","content":[],"usage":{"input_tokens":4,"output_tokens":0}}}\n\n'
        b"event: content_block_delta\n"
        b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hello"}}\n\n'
        b"event: message_delta\n"
        b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}\n\n'
        b"event: message_stop\n"
        b'data: {"type":"message_stop"}\n\n'
    )

    class _FakeContent:
        async def iter_any(self):
            yield upstream_sse

    class _FakeResp:
        status = 200
        content = _FakeContent()

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

    class _FakeSession:
        def post(self, url, json=None, headers=None, timeout=None):
            return _FakeResp()

    async def fake_ensure_session(self):
        return _FakeSession()

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", fake_ensure_session)

    body = {
        "model": NATIVE_MODEL,
        "max_tokens": 50,
        "stream": True,
        "messages": [{"role": "user", "content": "hi"}],
    }
    async with anthropic_test_client.stream(
        "POST", "/v1/messages", json=body, headers=_auth()
    ) as r:
        assert r.status_code == 200
        collected = b""
        async for chunk in r.aiter_bytes():
            collected += chunk
    assert collected == upstream_sse


@pytest.mark.asyncio
async def test_cache_control_dropped_for_openai_backend(anthropic_test_client, monkeypatch, caplog):
    openai_resp = {
        "id": "x",
        "object": "chat.completion",
        "model": OPENAI_MODEL,
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
    }

    async def fake_post(self, url, json=None, headers=None, timeout=None):
        return openai_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post", fake_post)

    body = {
        "model": OPENAI_MODEL,
        "max_tokens": 50,
        "messages": [
            {
                "role": "user",
                "content": [{"type": "text", "text": "hi", "cache_control": {"type": "ephemeral"}}],
            }
        ],
        "thinking": {"type": "enabled", "budget_tokens": 1024},
    }
    caplog.set_level("DEBUG", logger="serving.servers.routers.anthropic_messages")
    r = await anthropic_test_client.post("/v1/messages", json=body, headers=_auth())
    assert r.status_code == 200
    # One line, at DEBUG (the expected translation), names both dropped fields.
    [line] = [
        rec.getMessage()
        for rec in caplog.records
        if "Dropped Anthropic-only fields" in rec.getMessage()
    ]
    assert "cache_control" in line
    assert "thinking" in line


@pytest.mark.asyncio
async def test_openai_backend_repairs_non_object_tool_input(
    anthropic_test_client, monkeypatch, caplog
):
    captured = {}
    openai_resp = {
        "id": "x",
        "object": "chat.completion",
        "model": OPENAI_MODEL,
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
    }

    async def fake_post(self, url, json=None, headers=None, timeout=None):
        captured["payload"] = json
        return openai_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post", fake_post)

    body = {
        "model": OPENAI_MODEL,
        "max_tokens": 50,
        "messages": [
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_01",
                        "name": "ChromeRelayReadDom",
                        "input": '{}""',
                    }
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_01",
                        "content": "done",
                    }
                ],
            },
        ],
    }
    caplog.set_level("WARNING", logger="serving.servers.routers.anthropic_messages")
    response = await anthropic_test_client.post("/v1/messages", json=body, headers=_auth())

    assert response.status_code == 200
    arguments = captured["payload"]["messages"][0]["tool_calls"][0]["function"]["arguments"]
    assert json.loads(arguments) == {}
    assert any(
        "Normalizing 1 non-object Anthropic tool_use.input" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_missing_auth_returns_anthropic_format(anthropic_test_client):
    r = await anthropic_test_client.post(
        "/v1/messages",
        json={
            "model": NATIVE_MODEL,
            "max_tokens": 10,
            "messages": [{"role": "user", "content": "hi"}],
        },
    )
    assert r.status_code == 401
    err = r.json()
    assert err["type"] == "error"
    assert err["error"]["type"] == "authentication_error"


@pytest.mark.asyncio
async def test_invalid_auth_returns_anthropic_format(anthropic_test_client):
    r = await anthropic_test_client.post(
        "/v1/messages",
        headers={"x-api-key": "hyi-not-a-real-key"},
        json={
            "model": NATIVE_MODEL,
            "max_tokens": 10,
            "messages": [{"role": "user", "content": "hi"}],
        },
    )
    assert r.status_code == 401
    assert r.json()["error"]["type"] == "authentication_error"


@pytest.mark.asyncio
async def test_cache_control_preserved_for_native_backend(anthropic_test_client, monkeypatch):
    """Native (kind: anthropic) backend gets cache_control passed through unchanged."""
    upstream_resp = {
        "id": "msg_z",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-4-7",
        "content": [{"type": "text", "text": "ok"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
    captured: dict = {}

    async def fake_post(self, url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return upstream_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post", fake_post)

    body = {
        "model": NATIVE_MODEL,
        "max_tokens": 50,
        "messages": [
            {
                "role": "user",
                "content": [{"type": "text", "text": "hi", "cache_control": {"type": "ephemeral"}}],
            }
        ],
    }
    r = await anthropic_test_client.post("/v1/messages", json=body, headers=_auth())
    assert r.status_code == 200
    # cache_control must reach upstream verbatim on the native path.
    assert captured["json"]["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}


@pytest.mark.asyncio
async def test_anthropic_beta_header_forwarded_on_native_passthrough(
    anthropic_test_client, monkeypatch
):
    """anthropic-beta header from inbound request must be forwarded to upstream on native path."""
    upstream_resp = {
        "id": "msg_beta",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-4-7",
        "content": [{"type": "text", "text": "ok"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
    captured: dict = {}

    async def fake_post(self, url, json=None, headers=None, timeout=None):
        captured["headers"] = headers
        return upstream_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post", fake_post)

    body = {
        "model": NATIVE_MODEL,
        "max_tokens": 50,
        "messages": [{"role": "user", "content": "hi"}],
    }
    req_headers = {**_auth(), "anthropic-beta": "prompt-caching-2024-07-31"}
    r = await anthropic_test_client.post("/v1/messages", json=body, headers=req_headers)
    assert r.status_code == 200
    # anthropic-beta must reach the upstream Anthropic API.
    assert captured["headers"].get("anthropic-beta") == "prompt-caching-2024-07-31"
    # Auth headers must be our controlled values, not forwarded from client.
    assert captured["headers"].get("x-api-key") == "sk-ant-test"


@pytest.mark.asyncio
async def test_sanitize_openai_backend_drops_top_k_container_extra_metadata(
    anthropic_test_client, monkeypatch, caplog
):
    """top_k, container, and extra metadata keys are dropped and warned for OpenAI backends."""
    openai_resp = {
        "id": "x",
        "object": "chat.completion",
        "model": OPENAI_MODEL,
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
    }

    async def fake_post(self, url, json=None, headers=None, timeout=None):
        return openai_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post", fake_post)

    body = {
        "model": OPENAI_MODEL,
        "max_tokens": 50,
        "messages": [{"role": "user", "content": "hi"}],
        "top_k": 40,
        "container": "my-container",
        "metadata": {"user_id": "u1", "tenant": "acme", "session_id": "s99"},
    }
    caplog.set_level("DEBUG", logger="serving.servers.routers.anthropic_messages")
    r = await anthropic_test_client.post("/v1/messages", json=body, headers=_auth())
    assert r.status_code == 200
    # The dropped-fields line (DEBUG) must mention the dropped fields.
    [line] = [
        rec.getMessage()
        for rec in caplog.records
        if "Dropped Anthropic-only fields" in rec.getMessage()
    ]
    assert "top_k" in line
    assert "container" in line
    assert "metadata.tenant" in line
    # ``session_id`` is the caller's session declaration, which the gateway
    # consumes before the sanitizer runs -- not an unsupported field it drops on
    # the way to a backend, so it must not be reported as one.
    assert "session_id" not in line


# ---------------------------------------------------------------------------
# DB-logging payload: prompt/response threading + cache-inclusive token math
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_streaming_logs_prompt_and_cache_separate_tokens(anthropic_test_client, monkeypatch):
    """Streaming path must persist the request prompt and accumulated response.
    ``prompt_tokens`` follows OpenAI semantics — it includes the cached subset
    (input + cache_read + cache_write). The cached subset is *also* stored
    separately in cache_read_tokens / cache_write_tokens; calculate_cost
    subtracts those before applying prompt_price so cache is not
    double-billed."""
    upstream_sse = (
        b"event: message_start\n"
        b'data: {"type":"message_start","message":{"id":"msg_s","model":"claude-opus-4-7",'
        b'"role":"assistant","content":[],"usage":{"input_tokens":4,"output_tokens":0,'
        b'"cache_read_input_tokens":20,"cache_creation_input_tokens":10}}}\n\n'
        b"event: content_block_start\n"
        b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
        b"event: content_block_delta\n"
        b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}\n\n'
        b"event: message_delta\n"
        b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}\n\n'
        b"event: message_stop\n"
        b'data: {"type":"message_stop"}\n\n'
    )

    class _FakeContent:
        async def iter_any(self):
            yield upstream_sse

    class _FakeResp:
        status = 200
        content = _FakeContent()

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

    class _FakeSession:
        def post(self, url, json=None, headers=None, timeout=None):
            return _FakeResp()

    async def fake_ensure_session(self):
        return _FakeSession()

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", fake_ensure_session)

    captured: dict = {}
    captured_event = __import__("asyncio").Event()

    async def fake_log_request(**kwargs):
        captured.update(kwargs)
        captured_event.set()

    services = anthropic_test_client._transport.app.state.services
    services.log_store.log_request = fake_log_request

    messages = [{"role": "user", "content": "say hi"}]
    body = {"model": NATIVE_MODEL, "max_tokens": 50, "stream": True, "messages": messages}
    async with anthropic_test_client.stream(
        "POST", "/v1/messages", json=body, headers=_auth()
    ) as r:
        assert r.status_code == 200
        async for _ in r.aiter_bytes():
            pass

    await __import__("asyncio").wait_for(captured_event.wait(), timeout=2.0)

    assert captured["prompt"] == messages
    resp = captured["response"]
    assert resp is not None
    assert resp["id"] == "msg_s"
    assert resp["role"] == "assistant"
    assert resp["stop_reason"] == "end_turn"
    assert resp["content"] == [{"type": "text", "text": "hi"}]
    usage = captured["usage"]
    # prompt_tokens = input_tokens + cache_read + cache_write (OpenAI semantic)
    assert usage["prompt_tokens"] == 4 + 20 + 10
    assert usage["completion_tokens"] == 2
    assert usage["total_tokens"] == 4 + 20 + 10 + 2
    assert usage["cache_read_tokens"] == 20
    assert usage["cache_write_tokens"] == 10


# ---------------------------------------------------------------------------
# Error logging: upstream status preservation and error= population
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "status", "error_type"),
    [
        pytest.param(
            aiohttp.ClientResponseError(
                request_info=None,
                history=None,
                status=429,
                message="rate limit exceeded",
            ),
            429,
            "rate_limit_error",
            id="client-response-error-429-logs-real-status",
        ),
        pytest.param(
            ConnectionError("network gone"), 502, "api_error", id="generic-exception-logs-502"
        ),
    ],
)
async def test_non_streaming_upstream_error_logs_the_status_returned(
    anthropic_test_client, monkeypatch, error, status, error_type
):
    """Non-streaming adapter.messages() raising must log the status the client gets."""

    async def fake_post(self, url, json=None, headers=None, timeout=None):
        raise error

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post", fake_post)

    captured: dict = {}

    def fake_schedule(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(messages_settlement, "_schedule_log_store_task", fake_schedule)

    body = {
        "model": NATIVE_MODEL,
        "max_tokens": 50,
        "messages": [{"role": "user", "content": "hi"}],
    }
    r = await anthropic_test_client.post("/v1/messages", json=body, headers=_auth())
    assert r.status_code == status
    assert r.json()["error"]["type"] == error_type

    assert captured.get("status_code") == status
    assert captured.get("error") is not None
    assert len(captured["error"]) > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [NATIVE_MODEL, OPENAI_MODEL])
async def test_an_upstream_answering_with_a_web_page_is_a_502(
    anthropic_test_client, monkeypatch, model
):
    """A 200 that is not JSON is an upstream fault, not a 200 with an error body."""
    answer_with_a_web_page(monkeypatch)
    logged: dict = {}
    monkeypatch.setattr(
        messages_settlement, "_schedule_log_store_task", lambda **kwargs: logged.update(kwargs)
    )

    r = await anthropic_test_client.post(
        "/v1/messages",
        json={"model": model, "max_tokens": 50, "messages": [{"role": "user", "content": "hi"}]},
        headers=_auth(),
    )

    assert r.status_code == 502
    assert r.json()["error"]["type"] == "api_error"
    assert logged["status_code"] == 502


# ---------------------------------------------------------------------------
# Streaming usage recovery (client disconnect before usage_sink flush)
# ---------------------------------------------------------------------------


def test_resolve_stream_usage_preserves_unknown_cache_counts():
    """Missing cache fields stay absent through a normal stream and recovery."""
    from serving.servers.routers import anthropic_messages as amod

    request_usage = {"input_tokens": 12, "output_tokens": 5}
    usage, estimated = amod._resolve_stream_usage(request_usage, None, None)
    assert usage == {"input_tokens": 12, "output_tokens": 5}
    assert estimated is False

    recovered, estimated = amod._resolve_stream_usage(
        {"input_tokens": 0, "output_tokens": 0},
        {"usage": {"input_tokens": 12, "cache_read_input_tokens": 0}},
        None,
    )
    assert recovered["cache_read_input_tokens"] == 0
    assert "cache_creation_input_tokens" not in recovered
    assert estimated is False


def test_resolve_stream_usage_placeholder_output_does_not_suppress_estimate():
    """Regression: a long native partial response must not log output_tokens=1.

    Anthropic's message_start reports a placeholder output_tokens (e.g. 1); the
    terminal message_delta with the real count never arrives on a disconnect.
    """
    from serving.servers.routers import anthropic_messages as amod

    empty = {
        "input_tokens": 0,
        "output_tokens": 0,
    }
    acc = {
        "usage": {"input_tokens": 50, "output_tokens": 1},
        "content": [{"type": "text", "text": "word " * 500}],
    }
    usage, estimated = amod._resolve_stream_usage(empty, acc, None)
    assert usage["input_tokens"] == 50
    assert usage["output_tokens"] > 100  # ~500 words estimated, not the placeholder 1
    assert estimated is True


def test_bounded_text_tokens_uses_heuristic_above_cap():
    """Oversized text skips tiktoken and uses the cheap char heuristic."""
    from serving.servers.routers import anthropic_messages as amod

    big = "x" * (amod._ESTIMATE_CHAR_CAP + 8)
    assert amod._bounded_text_tokens(big) == max(1, len(big) // 4)
    assert amod._bounded_text_tokens("hello world") > 0


def test_resolve_stream_usage_estimates_input_on_pure_hang():
    """Disconnect before any byte: nothing in response_acc, estimate input from request."""
    from serving.servers.routers import anthropic_messages as amod

    empty = {
        "input_tokens": 0,
        "output_tokens": 0,
    }
    payload = {
        "system": "You are a helpful coding assistant.",
        "messages": [{"role": "user", "content": "Write a function to sort a list."}],
    }
    usage, estimated = amod._resolve_stream_usage(empty, None, payload)
    assert usage["input_tokens"] > 0  # estimated from system + messages
    assert usage["output_tokens"] == 0  # nothing was produced
    assert estimated is True


def test_resolve_stream_usage_zero_when_nothing_available():
    """No usage, no response, no payload -> stays zero, not flagged estimated."""
    from serving.servers.routers import anthropic_messages as amod

    empty = {
        "input_tokens": 0,
        "output_tokens": 0,
    }
    usage, estimated = amod._resolve_stream_usage(empty, None, None)
    assert usage["input_tokens"] == 0
    assert usage["output_tokens"] == 0
    assert estimated is False


# A coding agent's turn: a short exchange and a large tool catalogue.
_CATALOGUE = [
    {
        "name": f"tool_{i}",
        "description": "Reads, edits and searches files in the workspace. " * 40,
        "input_schema": {
            "type": "object",
            "properties": {
                f"arg{j}": {"type": "string", "description": "a path or a pattern " * 5}
                for j in range(6)
            },
        },
    }
    for i in range(20)
]


@pytest.fixture
def one_sample_phase(monkeypatch):
    """Sample a long prompt's windows at one phase, so two estimates of it agree."""
    from serving.utils import tokens

    monkeypatch.setattr(tokens, "_SAMPLE_PHASE", SimpleNamespace(random=lambda: 0.5))


@pytest.mark.asyncio
async def test_a_translated_stream_cut_after_message_start_bills_the_tool_definitions(
    anthropic_test_client, monkeypatch, one_sample_phase
):
    """The translator's message_start seed is a guess; the cut stream bills the request.

    An OpenAI-backed upstream sends content, then the connection is cut before
    it reports usage. The tool catalogue is input like the messages are, so it
    is billed whether the cut came before message_start or after it.
    """
    openai_sse = (
        b'data: {"id":"x","object":"chat.completion.chunk","model":"glm-4.7",'
        b'"choices":[{"index":0,"delta":{"content":"Sure, refactoring the parser now"}}]}\n\n'
    )

    class _Content:
        async def iter_any(self):
            yield openai_sse
            raise asyncio.CancelledError()

        async def iter_chunked(self, n):
            yield openai_sse
            raise asyncio.CancelledError()

    class _Response:
        status = 200
        content = _Content()
        headers: dict = {"Content-Type": "text/event-stream"}  # noqa: RUF012

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

    class _Session:
        def post(self, url, json=None, headers=None, timeout=None):
            return _Response()

    async def fake_ensure_session(self):
        return _Session()

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", fake_ensure_session)
    captured: dict = {}

    def fake_schedule(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(messages_settlement, "_schedule_log_store_task", fake_schedule)

    body = {
        "model": OPENAI_MODEL,
        "max_tokens": 50,
        "stream": True,
        "system": "You are a coding agent.",
        "messages": [{"role": "user", "content": "Refactor the parser and run the tests."}],
        "tools": _CATALOGUE,
    }
    seen = b""
    try:
        async with anthropic_test_client.stream(
            "POST", "/v1/messages", json=body, headers=_auth()
        ) as r:
            async for chunk in r.aiter_bytes():
                seen += chunk
    except Exception:
        pass

    assert b"event: message_start" in seen
    assert captured, "_schedule_log_store_task should still run via the finally"
    usage = captured["usage"]
    tool_tokens = anthropic_messages.estimate_text_tokens(json.dumps(_CATALOGUE))
    assert usage["input_tokens"] == anthropic_messages._estimate_request_input_tokens(body)
    assert usage["input_tokens"] > tool_tokens
    assert captured["metadata"].get("usage_estimated") is True


def test_a_count_the_upstream_reported_before_message_start_is_not_a_seed(one_sample_phase):
    """A translated stream whose first chunk carried usage shows a real count."""
    from serving.adapters.anthropic_translator import INPUT_SEED_SINK_KEY

    seeded = {"input_tokens": 0, "output_tokens": 0, INPUT_SEED_SINK_KEY: 30}
    payload = {"messages": [{"role": "user", "content": "hi"}], "tools": _CATALOGUE}

    reported, _ = anthropic_messages._resolve_stream_usage(
        dict(seeded), {"usage": {"input_tokens": 512, "output_tokens": 0}}, payload
    )
    assert reported["input_tokens"] == 512

    guessed, estimated = anthropic_messages._resolve_stream_usage(
        dict(seeded), {"usage": {"input_tokens": 30, "output_tokens": 0}}, payload
    )
    assert guessed["input_tokens"] == anthropic_messages._estimate_request_input_tokens(payload)
    assert estimated is True


def test_a_prompt_read_whole_from_the_cache_is_not_estimated_too():
    """Its count has 0 input tokens, which used to read as a count still missing."""
    counted = {"input_tokens": 0, "cache_read_input_tokens": 9000, "output_tokens": 1}
    payload = {"messages": [{"role": "user", "content": "alpha beta gamma " * 3000}]}

    usage, _ = anthropic_messages._resolve_stream_usage({}, {"usage": counted}, payload)

    assert usage == counted


def test_a_request_cut_off_is_billed_for_its_tool_results():
    """A tool result is input as a message's text is, and most of a coding agent's prompt."""
    output = "def parse(line):\n    return line.split()\n" * 200
    result = {"type": "tool_result", "tool_use_id": "t1", "content": output}
    payload = {"messages": [{"role": "user", "content": [result]}]}

    usage, estimated = anthropic_messages._resolve_stream_usage({}, None, payload)

    assert estimated is True
    assert usage["input_tokens"] >= anthropic_messages.estimate_text_tokens(output)


@pytest.mark.asyncio
async def test_referer_header_captured_in_logged_metadata(anthropic_test_client, monkeypatch):
    """The inbound Referer header is persisted into the request metadata so it is
    queryable as metadata->>'referer', mirroring user_agent."""
    upstream_resp = {
        "id": "msg_ref",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-4-7",
        "content": [{"type": "text", "text": "Hi"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 5, "output_tokens": 1},
    }

    async def fake_post(self, url, json=None, headers=None, timeout=None):
        return upstream_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post", fake_post)

    captured: dict = {}

    def fake_schedule(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(messages_settlement, "_schedule_log_store_task", fake_schedule)

    body = {
        "model": NATIVE_MODEL,
        "max_tokens": 50,
        "messages": [{"role": "user", "content": "hi"}],
    }
    headers = {**_auth(), "Referer": "https://example.com/playground"}
    r = await anthropic_test_client.post("/v1/messages", json=body, headers=headers)
    assert r.status_code == 200

    assert captured, "_schedule_log_store_task should run on the success path"
    assert captured["metadata"]["referer"] == "https://example.com/playground"


# ---------------------------------------------------------------------------
# Streaming keepalive heartbeat + max-idle abort (slow-backend disconnect fix)
# ---------------------------------------------------------------------------


def _fake_session_from_iter(iter_factory):
    """Build a monkeypatch target: AsyncHTTPClient._ensure_session returning a
    session whose POST yields an SSE body driven by ``iter_factory``."""

    class _FakeContent:
        def iter_any(self):
            return iter_factory()

        async def iter_chunked(self, n):
            # OpenAI-compatible streaming reads through iter_chunked;
            # native Anthropic passthrough reads through iter_any.
            async for chunk in iter_factory():
                yield chunk

    class _FakeResp:
        status = 200
        content = _FakeContent()
        headers: dict = {"Content-Type": "text/event-stream"}  # noqa: RUF012

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

    class _FakeSession:
        def post(self, url, json=None, headers=None, timeout=None):
            return _FakeResp()

    async def fake_ensure_session(self):
        return _FakeSession()

    return fake_ensure_session


def test_mid_stream_ceiling_is_desynchronised_from_the_proxy_read_timeout():
    """300s was also the deployment proxy's read timeout, so both clocks expired
    together and this surface never got an early warning."""
    assert messages_streaming._MAX_STREAM_IDLE < 300
    assert messages_streaming._MAX_FIRST_FRAME_IDLE >= messages_streaming._MAX_STREAM_IDLE


@pytest.mark.asyncio
async def test_slow_first_frame_is_not_cut_by_the_mid_stream_ceiling(
    anthropic_test_client, monkeypatch
):
    """Prefill is not decode. A long wait for the *first* frame is what a 1M-token
    prompt legitimately looks like (138s measured on the local replicas), so the
    tight mid-stream ceiling must not apply to it."""
    import asyncio

    monkeypatch.setattr(messages_streaming, "_KEEPALIVE_INTERVAL", 0.02)
    monkeypatch.setattr(messages_streaming, "_MAX_STREAM_IDLE", 0.08)
    monkeypatch.setattr(messages_streaming, "_MAX_FIRST_FRAME_IDLE", 30)

    full_sse = (
        b"event: message_start\n"
        b'data: {"type":"message_start","message":{"id":"msg_p","model":"claude-opus-4-7",'
        b'"role":"assistant","content":[],"usage":{"input_tokens":5,"output_tokens":1}}}\n\n'
        b"event: content_block_delta\n"
        b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}\n\n'
        b"event: message_stop\n"
        b'data: {"type":"message_stop"}\n\n'
    )

    async def _iter():
        await asyncio.sleep(0.25)  # several mid-stream ceilings' worth of prefill
        yield full_sse

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    captured: dict = {}
    monkeypatch.setattr(
        messages_settlement, "_schedule_log_store_task", lambda **kw: captured.update(kw)
    )

    body = {
        "model": NATIVE_MODEL,
        "max_tokens": 50,
        "stream": True,
        "messages": [{"role": "user", "content": "hi"}],
    }
    collected = b""
    async with anthropic_test_client.stream(
        "POST", "/v1/messages", json=body, headers=_auth()
    ) as r:
        assert r.status_code == 200
        async for raw in r.aiter_bytes():
            collected += raw

    assert b": keepalive" in collected  # heartbeats carried it through prefill
    assert b"event: error" not in collected  # and it was never aborted
    assert b"message_stop" in collected
    assert captured.get("status_code") == 200


@pytest.mark.asyncio
async def test_translated_stream_after_complete_tool_keeps_idle_watchdog_fed(
    anthropic_test_client, monkeypatch
):
    """Text after complete tool args must stream, not sit behind finalize.

    The full route is exercised: OpenAI tool call -> translator -> Anthropic
    SSE -> router queue. With the old per-type buffers every post-tool text
    delta was withheld, so a 100ms frame-level idle ceiling killed a healthy
    300ms generation and logged a 504.
    """
    import asyncio

    monkeypatch.setattr(messages_streaming, "_KEEPALIVE_INTERVAL", 0.1)
    monkeypatch.setattr(messages_streaming, "_MAX_STREAM_IDLE", 0.1)

    def _chunk(delta, finish_reason=None):
        payload = {
            "id": "x",
            "object": "chat.completion.chunk",
            "model": OPENAI_MODEL,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }
        return f"data: {json.dumps(payload)}\n\n".encode()

    async def _iter():
        yield _chunk(
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "lookup", "arguments": '{"x":1}'},
                    }
                ]
            }
        )
        for i in range(30):
            await asyncio.sleep(0.01)
            yield _chunk({"content": f"fragment-{i} "})
        yield _chunk({}, finish_reason="stop")

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    captured: dict = {}
    monkeypatch.setattr(
        messages_settlement, "_schedule_log_store_task", lambda **kw: captured.update(kw)
    )

    body = {
        "model": OPENAI_MODEL,
        "max_tokens": 50,
        "stream": True,
        "messages": [{"role": "user", "content": "hi"}],
    }
    collected = b""
    async with anthropic_test_client.stream(
        "POST", "/v1/messages", json=body, headers=_auth()
    ) as r:
        assert r.status_code == 200
        async for raw in r.aiter_bytes():
            collected += raw

    assert b"event: error" not in collected, collected[-2000:]
    assert b"event: message_stop" in collected
    for i in range(30):
        assert f"fragment-{i} ".encode() in collected
    assert captured.get("status_code") == 200
    assert captured.get("error") is None


@pytest.mark.asyncio
async def test_translated_stream_null_tool_index_is_an_error_not_a_200(
    anthropic_test_client, monkeypatch
):
    """An explicit null tool-call index fails the stream through the error path.

    Normalizing it to call 0 (or giving it its own state) would end with a
    logged 200 and a message_stop around a call the client cannot attribute.
    The blocks already on the wire must still be closed exactly once.
    """

    def _chunk(delta, finish_reason=None):
        payload = {
            "id": "x",
            "object": "chat.completion.chunk",
            "model": OPENAI_MODEL,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }
        return f"data: {json.dumps(payload)}\n\n".encode()

    def _tool(index, call_id, arguments):
        return {
            "index": index,
            "id": call_id,
            "type": "function",
            "function": {"name": "lookup", "arguments": arguments},
        }

    async def _iter():
        yield _chunk({"tool_calls": [_tool(0, "call_0", '{"a":')]})
        yield _chunk({"content": "queued-before-error"})
        yield _chunk({"tool_calls": [_tool(None, "call_null", '{"b":1}')]})
        yield _chunk({"content": "after-error"})
        # A well-formed ending: without the index check this stream would be
        # a successful, logged 200.
        yield _chunk({}, finish_reason="tool_calls")
        yield b"data: [DONE]\n\n"

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    captured: dict = {}
    monkeypatch.setattr(
        messages_settlement, "_schedule_log_store_task", lambda **kw: captured.update(kw)
    )

    body = {
        "model": OPENAI_MODEL,
        "max_tokens": 50,
        "stream": True,
        "messages": [{"role": "user", "content": "hi"}],
    }
    collected = b""
    async with anthropic_test_client.stream(
        "POST", "/v1/messages", json=body, headers=_auth()
    ) as r:
        assert r.status_code == 200
        async for raw in r.aiter_bytes():
            collected += raw

    events = []
    event_type = None
    for line in collected.decode().splitlines():
        if line.startswith("event: "):
            event_type = line[len("event: ") :]
        elif line.startswith("data: "):
            events.append((event_type, json.loads(line[len("data: ") :])))

    names = [name for name, _ in events]
    assert names[-1] == "error"
    assert "message_stop" not in names
    assert "message_delta" not in names
    assert b"call_null" not in collected
    assert b"after-error" not in collected
    assert b"queued-before-error" in collected

    open_blocks: set[int] = set()
    started: list[tuple] = []
    for name, data in events:
        if name == "content_block_start":
            assert not open_blocks, (open_blocks, data)
            open_blocks.add(data["index"])
            block = data["content_block"]
            started.append((block["type"], block.get("id")))
        elif name == "content_block_delta":
            assert data["index"] in open_blocks, data
        elif name == "content_block_stop":
            assert data["index"] in open_blocks, data
            open_blocks.discard(data["index"])
    assert not open_blocks
    assert started == [("tool_use", "call_0"), ("text", None)]

    assert captured.get("status_code") == 502
    assert captured.get("error")
    # The client sees a scrubbed message; the operator record names the cause.
    assert "tool call index must be an integer" in (captured.get("operator_error") or "")


# ---------------------------------------------------------------------------
# Error-mapping + count_tokens correctness fixes
# ---------------------------------------------------------------------------


def _client_response_error(status: int, message: str = "err"):
    from types import SimpleNamespace

    import aiohttp
    from yarl import URL

    return aiohttp.ClientResponseError(
        request_info=SimpleNamespace(real_url=URL("http://upstream.test")),
        history=(),
        status=status,
        message=message,
    )


@pytest.mark.asyncio
async def test_upstream_401_remapped_to_502_not_401(anthropic_test_client, monkeypatch):
    """C6: an upstream 401 (operator key bad) must not become a client 401."""

    async def fake_post(self, url, json=None, headers=None, timeout=None):
        raise _client_response_error(401, "Incorrect API key provided")

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post", fake_post)

    body = {
        "model": OPENAI_MODEL,
        "max_tokens": 50,
        "messages": [{"role": "user", "content": "hi"}],
    }
    r = await anthropic_test_client.post("/v1/messages", json=body, headers=_auth())
    assert r.status_code == 502
    err = r.json()
    assert err["error"]["type"] == "api_error"
    # The provider's own auth message must not leak to the user.
    assert "Incorrect API key" not in err["error"]["message"]


@pytest.mark.asyncio
async def test_key_pool_exhausted_returns_429_rate_limit(anthropic_test_client, monkeypatch):
    """C7: all keys muted -> 429 rate_limit_error, not a generic 502."""
    from serving.adapters.key_pool import KeyPool, KeyPoolExhausted

    async def fake_post(self, url, json=None, headers=None, timeout=None):
        raise KeyPoolExhausted("No active API keys")

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post", fake_post)

    body = {
        "model": OPENAI_MODEL,
        "max_tokens": 50,
        "messages": [{"role": "user", "content": "hi"}],
    }
    r = await anthropic_test_client.post("/v1/messages", json=body, headers=_auth())
    assert r.status_code == 429
    err = r.json()
    assert err["error"]["type"] == "rate_limit_error"
    # retry-after tracks the key-pool mute window (asserted against the constant,
    # not a literal, so shortening the window updates the header with it) — a
    # client that waits it out finds the pool usable again.
    assert r.headers.get("retry-after") == str(int(KeyPool.MUTE_SECONDS))


def _empty_the_openai_route_pool(router) -> None:
    """Delete the provider's last key from the ``glm-4.7`` route, as Admin leaves it.

    The route is a real ``OpenAICompatAdapter``; any request it sent would reach
    the patched HTTP client, which refuses.
    """
    adapter = router.routes[OPENAI_MODEL].adapters[0][0]
    pool = adapter.ensure_key_pool()
    assert pool is not None
    pool.remove_key("zai-test")


def _refuse_every_send(monkeypatch) -> list[str]:
    """Patch every way the HTTP client sends, recording any call; return the record."""
    from serving.http import AsyncHTTPClient

    sent: list[str] = []

    async def refuse_post(self, url, *args, **kwargs):
        sent.append(url)
        raise AssertionError("nothing may be sent without a key")

    def refuse_stream(self, url, *args, **kwargs):
        sent.append(url)
        raise AssertionError("nothing may be sent without a key")

    monkeypatch.setattr(AsyncHTTPClient, "json_post", refuse_post)
    monkeypatch.setattr(AsyncHTTPClient, "json_post", refuse_post)
    monkeypatch.setattr(AsyncHTTPClient, "stream_post", refuse_stream)
    return sent


@pytest.mark.asyncio
async def test_a_route_with_no_key_left_returns_503_not_429(
    anthropic_test_client, anthropic_compat_router, monkeypatch
):
    """No key configured at all is unavailability, not a rate limit.

    503 overloaded_error, with no Retry-After: no wait brings a key back the way
    the mute window brings back a muted one. The message names no provider.
    """
    _empty_the_openai_route_pool(anthropic_compat_router)
    sent = _refuse_every_send(monkeypatch)
    captured: dict = {}
    monkeypatch.setattr(
        messages_settlement, "_schedule_log_store_task", lambda **kw: captured.update(kw)
    )

    body = {
        "model": OPENAI_MODEL,
        "max_tokens": 50,
        "messages": [{"role": "user", "content": "hi"}],
    }
    r = await anthropic_test_client.post("/v1/messages", json=body, headers=_auth())

    assert r.status_code == 503
    err = r.json()
    assert err["error"]["type"] == "overloaded_error"
    assert "retry-after" not in r.headers
    assert "zai" not in err["error"]["message"].lower()
    assert sent == []
    assert captured["status_code"] == 503
    assert "No API key is left for this route (provider 'zai')" in captured["operator_error"]


@pytest.mark.asyncio
async def test_a_stream_on_a_route_with_no_key_left_ends_in_overloaded_error(
    anthropic_test_client, anthropic_compat_router, monkeypatch
):
    """The streamed answer's error event says the same as the plain one: 503, not 429."""
    _empty_the_openai_route_pool(anthropic_compat_router)
    sent = _refuse_every_send(monkeypatch)
    captured: dict = {}
    monkeypatch.setattr(
        messages_settlement, "_schedule_log_store_task", lambda **kw: captured.update(kw)
    )

    body = {
        "model": OPENAI_MODEL,
        "max_tokens": 50,
        "stream": True,
        "messages": [{"role": "user", "content": "hi"}],
    }
    collected = b""
    async with anthropic_test_client.stream(
        "POST", "/v1/messages", json=body, headers=_auth()
    ) as r:
        assert r.status_code == 200
        async for raw in r.aiter_bytes():
            collected += raw

    events = [
        json.loads(line.removeprefix(b"data: "))
        for line in collected.splitlines()
        if line.startswith(b"data: ")
    ]
    (error,) = [event["error"] for event in events if event.get("type") == "error"]
    assert error["type"] == "overloaded_error"
    assert "zai" not in error["message"].lower()
    assert sent == []
    assert captured["status_code"] == 503
    assert "No API key is left for this route (provider 'zai')" in captured["operator_error"]


@pytest.mark.asyncio
async def test_count_tokens_requires_model(anthropic_test_client):
    """C3: missing model -> Anthropic-shaped 400, not a bare 404."""
    r = await anthropic_test_client.post(
        "/v1/messages/count_tokens",
        json={"messages": [{"role": "user", "content": "hi"}]},
        headers=_auth(),
    )
    assert r.status_code == 400
    assert r.json()["type"] == "error"


@pytest.mark.asyncio
async def test_user_balance_returns_remaining_quota(anthropic_test_client):
    """GET /anthropic/user/balance reports the daily quota as a balance."""
    r = await anthropic_test_client.get("/anthropic/user/balance", headers=_auth())
    assert r.status_code == 200
    body = r.json()
    assert body["is_available"] is True
    assert body["currency"] == "USD"
    assert body["daily_limit_usd"] == 100.0
    assert body["spent_today_usd"] == 0.0
    assert body["balance_usd"] == 100.0
    assert body["reset_at"] is not None


@pytest.mark.asyncio
async def test_user_balance_on_a_usd_ledger_keeps_its_shape_and_rounding(
    anthropic_test_client,
):
    """A USD ledger answers as it always has: no native fields, availability as displayed."""
    from serving.servers.auth import verify_api_key_for_balance

    app = anthropic_test_client._transport.app
    app.dependency_overrides[verify_api_key_for_balance] = lambda: {
        "authenticated": True,
        "user_id": "test-user",
        "quota_daily_cost_usd": 10.0,
        "spent_today_usd": 9.99999,
    }

    r = await anthropic_test_client.get("/anthropic/user/balance", headers=_auth())
    assert r.status_code == 200
    body = r.json()
    assert body["balance_usd"] == 0.0
    assert body["is_available"] is False
    assert body["currency"] == "USD"
    assert not {"balance", "daily_limit", "spent_today"} & set(body)


@pytest.mark.asyncio
async def test_user_balance_invalid_key_returns_anthropic_format_401(anthropic_test_client):
    r = await anthropic_test_client.get(
        "/anthropic/user/balance", headers={"x-api-key": "hyi-wrong"}
    )
    assert r.status_code == 401
    body = r.json()
    assert body["type"] == "error"
    assert body["error"]["type"] == "authentication_error"


# --- Daily quota counter increments ----------------------------------------
#
# Regression: the /v1/messages surface logged api_logs.cost_usd but never
# incremented the per-user user_daily_cost counter that verify_api_key reads,
# so Anthropic-surface traffic (e.g. Claude Code) bypassed the daily cost cap
# entirely. Successful requests must now bump the counter; errors must not.


@pytest.mark.asyncio
async def test_failed_request_does_not_increment_quota_counter(
    anthropic_test_client, mock_operational_store, monkeypatch
):
    """A failed (non-200) request is logged but never billed against quota."""

    async def fake_post(self, url, json=None, headers=None, timeout=None):
        raise RuntimeError("upstream boom")

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post", fake_post)

    body = {
        "model": OPENAI_MODEL,
        "max_tokens": 50,
        "messages": [{"role": "user", "content": "hi"}],
    }
    r = await anthropic_test_client.post("/v1/messages", json=body, headers=_auth())
    assert r.status_code != 200

    await asyncio.sleep(0.05)
    mock_operational_store.increment_user_costs.assert_not_awaited()


# --- adapter selection under tier-reserved keys -----------------------------
#
# This surface commits to one adapter up front rather than walking the router's
# fallback chain, so an adapter whose keys are all reserved above the caller
# would otherwise turn a routable request into a hard 429.


def _reserved_adapter(keys_min_roles: dict[str, str]):
    from serving.adapters.base import ModelConfig
    from serving.adapters.openai_compat import OpenAICompatAdapter

    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="tiered-model",
            name="tiered-model",
            provider="zai",
            base_url="https://api.example.com",
            api_keys=list(keys_min_roles),
            provider_model_id="tiered-model",
        )
    )
    for key, role in keys_min_roles.items():
        adapter._key_pool.set_key_min_role(key, role)
    return adapter


def test_pick_adapter_falls_back_to_the_first_when_none_can_serve():
    """No serviceable adapter → keep adapters[0] so the error is the usual 429."""
    reserved = _reserved_adapter({"pro-only-key": "pro"})
    other = _reserved_adapter({"internal-only-key": "internal"})
    candidates = [(reserved, 1.0), (other, 1.0)]

    assert anthropic_messages._pick_adapter_for_role(candidates, "free")[0] is reserved


# ---------------------------------------------------------------------------
# SSE accumulator: an upstream-supplied index is not a safe list position


def _start_event(idx, block=None):
    return {"index": idx, "content_block": block or {"type": "text"}}


def test_sse_accumulator_drops_a_negative_block_index():
    """A negative index skipped the grow loop and wrote through the end.

    ``content[-1] = block`` silently replaced an already-accumulated block
    rather than being rejected.
    """
    acc = {"content": []}
    anthropic_messages._apply_sse_payload(acc, "content_block_start", _start_event(0))
    acc["content"][0]["text"] = "real content"

    anthropic_messages._apply_sse_payload(acc, "content_block_start", _start_event(-1))

    assert len(acc["content"]) == 1
    assert acc["content"][0]["text"] == "real content"


# --- session identity --------------------------------------------------------


async def _capture_log_for_body(
    anthropic_test_client,
    monkeypatch,
    body: dict,
    headers: dict | None = None,
) -> dict:
    """POST *body* to /v1/messages against a stub upstream, return log kwargs."""
    upstream_resp = {
        "id": "msg_session",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-4-7",
        "content": [{"type": "text", "text": "Hi"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 5, "output_tokens": 1},
    }

    async def fake_post(self, url, json=None, headers=None, timeout=None):
        return upstream_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post", fake_post)

    captured: dict = {}
    captured_event = asyncio.Event()

    async def fake_log_request(**kwargs):
        captured.update(kwargs)
        captured_event.set()

    services = anthropic_test_client._transport.app.state.services
    services.log_store.log_request = fake_log_request

    r = await anthropic_test_client.post(
        "/v1/messages", json=body, headers={**_auth(), **(headers or {})}
    )
    assert r.status_code == 200
    await asyncio.wait_for(captured_event.wait(), timeout=2.0)
    return captured


def _claude_code_body(user_id: str) -> dict:
    return {
        "model": NATIVE_MODEL,
        "max_tokens": 50,
        "messages": [{"role": "user", "content": "hi"}],
        "metadata": {"user_id": user_id},
    }


@pytest.mark.asyncio
async def test_plain_user_id_is_not_read_as_a_session(anthropic_test_client, monkeypatch):
    """Another client's ordinary ``metadata.user_id`` must not become a session."""
    captured = await _capture_log_for_body(
        anthropic_test_client, monkeypatch, _claude_code_body("customer-4711")
    )
    assert "session_id" not in captured["metadata"]
    assert "session_id_source" not in captured["metadata"]


@pytest.mark.asyncio
async def test_declared_session_is_not_forwarded_to_a_native_upstream(
    anthropic_test_client, monkeypatch
):
    """``metadata.session_id`` is consumed by the gateway, never sent upstream.

    The native path forwards this body verbatim and Anthropic's Messages
    metadata admits ``user_id`` alone, so leaving the key in would turn a
    labelled request into an upstream 400. The log copy still carries it.
    """
    upstream_resp = {
        "id": "msg_session_native",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-4-7",
        "content": [{"type": "text", "text": "Hi"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 5, "output_tokens": 1},
    }
    captured_upstream: dict = {}

    async def fake_post(self, url, json=None, headers=None, timeout=None):
        captured_upstream.update(json or {})
        return upstream_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post", fake_post)

    captured: dict = {}
    captured_event = asyncio.Event()

    async def fake_log_request(**kwargs):
        captured.update(kwargs)
        captured_event.set()

    services = anthropic_test_client._transport.app.state.services
    services.log_store.log_request = fake_log_request

    r = await anthropic_test_client.post(
        "/v1/messages",
        json={
            "model": NATIVE_MODEL,
            "max_tokens": 50,
            "messages": [{"role": "user", "content": "hi"}],
            "metadata": {"user_id": "u1", "session_id": "declared-1"},
        },
        headers=_auth(),
    )
    assert r.status_code == 200
    await asyncio.wait_for(captured_event.wait(), timeout=2.0)

    # Consumed: the upstream sees the metadata it accepts, and nothing else.
    assert captured_upstream["metadata"] == {"user_id": "u1"}
    # Recorded: the row is labelled, and the stored payload is still the
    # client's own request.
    assert captured["metadata"]["session_id"] == "declared-1"
    assert captured["metadata"]["session_id_source"] == "metadata.session_id"
    assert captured["request_payload"]["metadata"]["session_id"] == "declared-1"


@pytest.mark.asyncio
async def test_client_metadata_container_is_not_forwarded_to_a_native_upstream(
    anthropic_test_client, monkeypatch
):
    """A container the declaration emptied goes with it.

    ``client_metadata`` is not a field Anthropic's Messages API defines, so
    forwarding an emptied ``{}`` fails the request exactly as the key would
    have.
    """
    upstream_resp = {
        "id": "msg_session_cm",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-4-7",
        "content": [{"type": "text", "text": "Hi"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 5, "output_tokens": 1},
    }
    captured_upstream: dict = {}

    async def fake_post(self, url, json=None, headers=None, timeout=None):
        captured_upstream.update(json or {})
        return upstream_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post", fake_post)

    captured: dict = {}
    captured_event = asyncio.Event()

    async def fake_log_request(**kwargs):
        captured.update(kwargs)
        captured_event.set()

    services = anthropic_test_client._transport.app.state.services
    services.log_store.log_request = fake_log_request

    r = await anthropic_test_client.post(
        "/v1/messages",
        json={
            "model": NATIVE_MODEL,
            "max_tokens": 50,
            "messages": [{"role": "user", "content": "hi"}],
            "client_metadata": {"session_id": "declared-2"},
        },
        headers=_auth(),
    )
    assert r.status_code == 200
    await asyncio.wait_for(captured_event.wait(), timeout=2.0)

    assert "client_metadata" not in captured_upstream
    assert captured["metadata"]["session_id"] == "declared-2"
    assert captured["metadata"]["session_id_source"] == "client_metadata.session_id"
    assert captured["request_payload"]["client_metadata"]["session_id"] == "declared-2"


# --- a stream left while the request still waits in the gateway --------------


async def _stream_then_leave(app, body: dict, cue: asyncio.Event) -> None:
    """POST a streaming /v1/messages over raw ASGI; disconnect once *cue* is set.

    Raw ASGI because the httpx test client buffers the response and so can
    never leave mid-stream; ASGI spec 2.1 makes Starlette cancel the stream on
    ``http.disconnect``, as it does under uvicorn.
    """
    from tests.fixtures.server_app import ANTHROPIC_TEST_API_KEY

    payload = json.dumps(body).encode()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.1"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/messages",
        "raw_path": b"/v1/messages",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"test"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload)).encode()),
            (b"x-api-key", ANTHROPIC_TEST_API_KEY.encode()),
        ],
        "client": ("127.0.0.1", 45678),
        "server": ("test", 80),
    }
    body_sent = False

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await cue.wait()
        await asyncio.sleep(0.05)
        return {"type": "http.disconnect"}

    async def send(message):
        return None

    await asyncio.wait_for(app(scope, receive, send), timeout=10)


@pytest.fixture
def zai_with_one_slot(monkeypatch):
    """One outbound slot for the zai route, and events for when a dispatch queues or goes."""
    from serving.adapters import dispatch_watch, upstream_limiter

    upstream_limiter.reset_upstream_limiter(
        upstream_limiter.UpstreamConcurrencyLimiter(
            initial_limit=1, max_limit=1, acquire_timeout=30.0
        )
    )
    queued, sent = asyncio.Event(), asyncio.Event()

    def report_queued():
        dispatch_watch.report_queued()
        queued.set()

    def report_sent():
        dispatch_watch.report_sent()
        sent.set()

    monkeypatch.setattr(upstream_limiter, "report_queued", report_queued)
    monkeypatch.setattr(upstream_limiter, "report_sent", report_sent)
    yield SimpleNamespace(queued=queued, sent=sent)
    upstream_limiter.reset_upstream_limiter(None)


def _prefill_forever_session():
    """An upstream that accepts the request and is still reading the prompt."""

    class _Content:
        async def iter_any(self):
            await asyncio.sleep(30)
            yield b""

        def iter_chunked(self, n):
            return self.iter_any()

    class _Response:
        status = 200
        content = _Content()
        headers: dict = {"Content-Type": "text/event-stream"}  # noqa: RUF012

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

    class _Session:
        def post(self, url, json=None, headers=None, timeout=None):
            return _Response()

    async def fake_ensure_session(self):
        return _Session()

    return fake_ensure_session


_LONG_PROMPT = {
    "model": OPENAI_MODEL,
    "max_tokens": 50,
    "stream": True,
    "messages": [{"role": "user", "content": "Summarize this. " * 400}],
}


@pytest.mark.asyncio
async def test_a_stream_left_while_waiting_for_an_outbound_slot_bills_nothing(
    anthropic_test_app, zai_with_one_slot, monkeypatch
):
    from serving.adapters.upstream_limiter import acquire_upstream_slot
    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _prefill_forever_session())
    captured: dict = {}
    monkeypatch.setattr(
        messages_settlement, "_schedule_log_store_task", lambda **kw: captured.update(kw)
    )
    # Another request holds the route's one slot.
    busy = await acquire_upstream_slot("zai", "zai-test", base_url="https://example-zai.test")
    zai_with_one_slot.sent.clear()
    try:
        await _stream_then_leave(anthropic_test_app, _LONG_PROMPT, zai_with_one_slot.queued)
    finally:
        busy.release()

    assert not zai_with_one_slot.sent.is_set()
    assert captured["usage"]["input_tokens"] == 0
    assert captured["usage"]["output_tokens"] == 0
    assert "usage_estimated" not in captured["metadata"]


@pytest.mark.asyncio
async def test_a_stream_left_during_prefill_bills_the_prompt(
    anthropic_test_app, zai_with_one_slot, monkeypatch
):
    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _prefill_forever_session())
    captured: dict = {}
    monkeypatch.setattr(
        messages_settlement, "_schedule_log_store_task", lambda **kw: captured.update(kw)
    )

    await _stream_then_leave(anthropic_test_app, _LONG_PROMPT, zai_with_one_slot.sent)

    expected = anthropic_messages._estimate_request_input_tokens(_LONG_PROMPT)
    assert captured["usage"]["input_tokens"] == expected
    assert captured["metadata"].get("usage_estimated") is True
    # Charged whatever status the row is logged with: the client left, the
    # upstream did not fail.
    assert captured["charge"] is True


@pytest.mark.parametrize(
    ("status_code", "charge", "charged"),
    [
        (200, None, True),
        (499, None, False),
        (502, None, False),
        (499, True, True),
        (200, False, False),
    ],
)
def test_a_logged_row_is_charged_by_its_status_unless_told_otherwise(
    monkeypatch, status_code, charge, charged
):
    """A cut-off stream is billed whatever status it is logged with (499, 504)."""
    increments: list[dict] = []
    monkeypatch.setattr(
        anthropic_messages.spend_ledger,
        "charge",
        lambda op_store, user_id, usage, pricing, **kw: increments.append(usage),
    )
    anthropic_messages._schedule_log_store_task(
        request_id="r",
        model_id="m",
        provider="p",
        usage={"input_tokens": 10, "output_tokens": 2},
        latency_ms=1,
        status_code=status_code,
        pricing={"prompt": "1", "completion": "1"},
        metadata={},
        params={},
        op_store=object(),
        user_id="u",
        completions_logger=SimpleNamespace(schedule_log=lambda request_id, payload: None),
        charge=charge,
    )
    assert bool(increments) is charged


@pytest.mark.asyncio
async def test_requests_of_the_same_microsecond_get_different_ids(
    anthropic_test_client, monkeypatch
):
    """The id is the log row's key: two processes sharing one lost a row."""
    from serving.surfaces.messages import execution as messages_execution

    monkeypatch.setattr(messages_execution, "time", SimpleNamespace(time=lambda: 1_700_000_000.0))
    ids = []
    monkeypatch.setattr(messages_execution, "note_request_id", ids.append)

    for _ in range(2):
        await anthropic_test_client.post("/v1/messages", json={}, headers=_auth())

    assert len(ids) == len(set(ids)) == 2
