"""End-to-end tests for the Anthropic Messages router (non-streaming)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import aiohttp
import pytest
from fastapi import HTTPException

from serving.servers.routers import anthropic_messages

NATIVE_MODEL = "claude-opus-4.7"
OPENAI_MODEL = "glm-4.7"
ANTHROPIC_UPSTREAM = "https://api.anthropic.com/v1/messages"
ZAI_UPSTREAM = "https://example-zai.test/chat/completions"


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

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        return upstream_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)

    body = {
        "model": NATIVE_MODEL,
        "max_tokens": 50,
        "messages": [{"role": "user", "content": "hi"}],
    }
    r = await anthropic_test_client.post(path, json=body, headers=_auth())
    assert r.status_code == 200
    assert r.json() == upstream_resp


@pytest.mark.asyncio
async def test_openai_backend_translated(anthropic_test_client, monkeypatch):
    """Anthropic-format -> glm-4.7 (zai) -> translation."""
    openai_resp = {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "model": OPENAI_MODEL,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "Translated reply"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12},
    }

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        return openai_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)

    body = {
        "model": OPENAI_MODEL,
        "max_tokens": 50,
        "messages": [{"role": "user", "content": "hi"}],
    }
    r = await anthropic_test_client.post("/v1/messages", json=body, headers=_auth())
    assert r.status_code == 200
    out = r.json()
    assert out["type"] == "message"
    assert out["content"][0]["text"] == "Translated reply"
    assert out["usage"]["input_tokens"] == 9


@pytest.mark.asyncio
async def test_alias_model_id_resolves(anthropic_test_client, monkeypatch):
    upstream_resp = {
        "id": "msg_a",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-4-7",
        "content": [{"type": "text", "text": "ok"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        return upstream_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)

    body = {
        "model": "claude-3-opus-latest",
        "max_tokens": 50,
        "messages": [{"role": "user", "content": "hi"}],
    }
    r = await anthropic_test_client.post("/v1/messages", json=body, headers=_auth())
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_upstream_timeout_returns_504_not_502(anthropic_test_client, monkeypatch):
    """A slow upstream (timeout) surfaces as 504, not a generic 502 api_error."""

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        raise TimeoutError

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)

    body = {
        "model": OPENAI_MODEL,
        "max_tokens": 50,
        "messages": [{"role": "user", "content": "hi"}],
    }
    r = await anthropic_test_client.post("/v1/messages", json=body, headers=_auth())
    assert r.status_code == 504
    err = r.json()
    assert err["type"] == "error"
    # 504 has no dedicated Anthropic error type; api_error is the retryable default.
    assert err["error"]["type"] == "api_error"


@pytest.mark.asyncio
async def test_unknown_model_returns_anthropic_format_404(anthropic_test_client):
    body = {
        "model": "no-such-model",
        "max_tokens": 50,
        "messages": [{"role": "user", "content": "hi"}],
    }
    r = await anthropic_test_client.post("/v1/messages", json=body, headers=_auth())
    assert r.status_code == 404
    err = r.json()
    assert err["type"] == "error"
    assert err["error"]["type"] == "not_found_error"


@pytest.mark.asyncio
async def test_resolve_rejects_unpublished_route(anthropic_test_client):
    app = anthropic_test_client._transport.app
    router_exec = app.state.services.router
    route = router_exec.routes[OPENAI_MODEL]
    route.published = False

    with pytest.raises(HTTPException) as exc_info:
        await anthropic_messages._resolve(OPENAI_MODEL, router_exec, None)

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == f"Model '{OPENAI_MODEL}' not found"


@pytest.mark.asyncio
async def test_disabled_model_returns_anthropic_format_404(anthropic_test_client, monkeypatch):
    from serving.servers.auth import verify_api_key

    app = anthropic_test_client._transport.app
    app.dependency_overrides[verify_api_key] = lambda: {
        "user_id": "u1",
        "role": "free",
        "authenticated": True,
        "is_admin": False,
        "disabled_models": [OPENAI_MODEL],
    }

    body = {
        "model": OPENAI_MODEL,
        "max_tokens": 50,
        "messages": [{"role": "user", "content": "hi"}],
    }
    r = await anthropic_test_client.post("/v1/messages", json=body, headers=_auth())
    assert r.status_code == 404
    err = r.json()
    assert err["type"] == "error"
    assert err["error"]["type"] == "not_found_error"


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
async def test_v1_messages_translated_streaming(anthropic_test_client, monkeypatch):
    """Anthropic-format stream request -> glm-4.7 -> translated SSE."""
    openai_sse = (
        b'data: {"id":"x","object":"chat.completion.chunk","model":"glm-4.7",'
        b'"choices":[{"index":0,"delta":{"role":"assistant"}}]}\n\n'
        b'data: {"id":"x","object":"chat.completion.chunk","model":"glm-4.7",'
        b'"choices":[{"index":0,"delta":{"content":"Hi"}}]}\n\n'
        b'data: {"id":"x","object":"chat.completion.chunk","model":"glm-4.7",'
        b'"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],'
        b'"usage":{"prompt_tokens":3,"completion_tokens":1,"total_tokens":4}}\n\n'
    )

    class _FakeContent:
        async def iter_any(self):
            yield openai_sse

        async def iter_chunked(self, n):
            yield openai_sse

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

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", fake_ensure_session)

    body = {
        "model": OPENAI_MODEL,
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
    assert b"event: message_start" in collected
    assert b"event: message_stop" in collected
    # The translator emits text deltas; assert text "Hi" appears.
    assert b'"Hi"' in collected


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

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        return openai_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)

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

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        captured["payload"] = json
        return openai_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)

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

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        captured["json"] = json
        return upstream_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)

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

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        captured["headers"] = headers
        return upstream_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)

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

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        return openai_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)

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


_TTFT_MESSAGE_START = (
    b"event: message_start\n"
    b'data: {"type":"message_start","message":{"id":"msg_t","model":"claude-opus-4-7",'
    b'"role":"assistant","content":[],"usage":{"input_tokens":4,"output_tokens":0}}}\n\n'
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chunks",
    [
        pytest.param(
            [
                _TTFT_MESSAGE_START
                + (
                    b"event: content_block_start\n"
                    b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
                    b"event: content_block_delta\n"
                    b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}\n\n'
                    b"event: message_stop\n"
                    b'data: {"type":"message_stop"}\n\n'
                )
            ],
            id="one-chunk",
        ),
        # Detection must survive `content_block_delta` split across two raw chunks.
        pytest.param(
            [
                _TTFT_MESSAGE_START + b"event: content_block_d",
                (
                    b"elta\n"
                    b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}\n\n'
                    b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
                ),
            ],
            id="split-event-name",
        ),
    ],
)
async def test_streaming_records_ttft_ms_on_first_content_block_delta(
    anthropic_test_client, monkeypatch, chunks
):
    """Streaming /v1/messages must capture ttft_ms on the first content_block_delta."""

    class _FakeContent:
        async def iter_any(self):
            for chunk in chunks:
                yield chunk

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

    from serving.servers.routers import anthropic_messages as amod

    def fake_schedule(log_store, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(amod, "_schedule_log_store_task", fake_schedule)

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
        async for _ in r.aiter_bytes():
            pass

    assert "ttft_ms" in captured
    assert isinstance(captured["ttft_ms"], int)
    assert captured["ttft_ms"] >= 0
    assert captured["params"].get("stream") is True


@pytest.mark.asyncio
async def test_streaming_ttft_ms_none_when_no_content_delta(anthropic_test_client, monkeypatch):
    """If the stream never emits content_block_delta, ttft_ms must remain None."""
    upstream_sse = (
        b"event: message_start\n"
        b'data: {"type":"message_start","message":{"id":"msg_n","model":"claude-opus-4-7",'
        b'"role":"assistant","content":[],"usage":{"input_tokens":4,"output_tokens":0}}}\n\n'
        b"event: content_block_start\n"
        b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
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

    from serving.servers.routers import anthropic_messages as amod

    def fake_schedule(log_store, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(amod, "_schedule_log_store_task", fake_schedule)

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
        async for _ in r.aiter_bytes():
            pass

    assert captured.get("ttft_ms") is None


# ---------------------------------------------------------------------------
# DB-logging payload: prompt/response threading + cache-inclusive token math
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_non_streaming_logs_prompt_response_and_cache_inclusive_tokens(
    anthropic_test_client, monkeypatch
):
    """Non-streaming path must persist the request prompt + upstream response
    into the DB. ``prompt_tokens`` follows OpenAI semantics: it is the total
    input including the cached subset. Cache tokens are *also* stored in the
    dedicated cache_read_tokens / cache_write_tokens columns; calculate_cost
    subtracts them from prompt_tokens before applying prompt_price."""
    upstream_resp = {
        "id": "msg_log",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-4-7",
        "content": [{"type": "text", "text": "Hello"}],
        "stop_reason": "end_turn",
        "usage": {
            "input_tokens": 7,
            "output_tokens": 3,
            "cache_read_input_tokens": 100,
            "cache_creation_input_tokens": 50,
        },
    }

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        return upstream_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)

    captured: dict = {}
    captured_event = __import__("asyncio").Event()

    async def fake_log_request(**kwargs):
        captured.update(kwargs)
        captured_event.set()

    services = anthropic_test_client._transport.app.state.services
    services.log_store.log_request = fake_log_request

    messages = [{"role": "user", "content": "hello there"}]
    tools = [
        {
            "name": "lookup",
            "description": "Lookup a thing",
            "input_schema": {"type": "object", "properties": {"q": {"type": "string"}}},
        }
    ]
    body = {
        "model": NATIVE_MODEL,
        "max_tokens": 50,
        "system": "Be concise.",
        "messages": messages,
        "tools": tools,
        "tool_choice": {"type": "auto"},
    }
    r = await anthropic_test_client.post("/v1/messages", json=body, headers=_auth())
    assert r.status_code == 200

    await __import__("asyncio").wait_for(captured_event.wait(), timeout=2.0)

    assert captured["prompt"] == messages
    assert captured["request_payload"] == body
    assert captured["params"]["tools"] == tools
    assert captured["params"]["tool_count"] == 1
    assert captured["response"] == upstream_resp
    usage = captured["usage"]
    # prompt_tokens = input_tokens + cache_read + cache_write (OpenAI semantic)
    assert usage["prompt_tokens"] == 7 + 100 + 50
    assert usage["completion_tokens"] == 3
    assert usage["total_tokens"] == 7 + 100 + 50 + 3
    assert usage["cache_read_tokens"] == 100
    assert usage["cache_write_tokens"] == 50


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reported_cache", "expected_cache"),
    [({}, None), ({"cache_read_input_tokens": 0}, 0), ({"cache_read_input_tokens": True}, None)],
)
async def test_non_streaming_preserves_valid_cache_measurement_state(
    anthropic_test_client, monkeypatch, reported_cache, expected_cache
):
    upstream_resp = {
        "id": "msg_cache_state",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-4-7",
        "content": [{"type": "text", "text": "Hello"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 7, "output_tokens": 3, **reported_cache},
    }

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        return upstream_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)

    import asyncio

    captured: dict = {}
    captured_event = asyncio.Event()

    async def fake_log_request(**kwargs):
        captured.update(kwargs)
        captured_event.set()

    services = anthropic_test_client._transport.app.state.services
    services.log_store.log_request = fake_log_request

    response = await anthropic_test_client.post(
        "/v1/messages",
        json={
            "model": NATIVE_MODEL,
            "max_tokens": 50,
            "messages": [{"role": "user", "content": "hi"}],
        },
        headers=_auth(),
    )
    assert response.status_code == 200
    await asyncio.wait_for(captured_event.wait(), timeout=2)

    usage = captured["usage"]
    assert usage.get("cache_read_tokens") == expected_cache
    assert usage["prompt_tokens"] == 7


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


@pytest.mark.asyncio
async def test_streaming_empty_completion_flagged_in_logged_metadata(
    anthropic_test_client, monkeypatch
):
    """A well-formed 200 stream with no content blocks is flagged, not logged
    identically to a normal completion.

    Seen in prod on zai/minimax at meaningful volume: the stream completes
    cleanly (message_start -> message_delta -> message_stop) but never emits
    a single content_block, so the client gets nothing back even though the
    request "succeeded".
    """
    upstream_sse = (
        b"event: message_start\n"
        b'data: {"type":"message_start","message":{"id":"msg_empty","model":"claude-opus-4-7",'
        b'"role":"assistant","content":[],"usage":{"input_tokens":50,"output_tokens":0}}}\n\n'
        b"event: message_delta\n"
        b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":0}}\n\n'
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

    assert captured["status_code"] == 200
    assert captured["error"] is None
    assert captured["metadata"]["empty_completion"] is True


@pytest.mark.asyncio
async def test_streaming_logged_response_reassembles_split_sse_frames(
    anthropic_test_client, monkeypatch
):
    """SSE events split across raw chunk boundaries must still aggregate into the logged response."""
    full_sse = (
        b"event: message_start\n"
        b'data: {"type":"message_start","message":{"id":"msg_split","model":"claude-opus-4-7",'
        b'"role":"assistant","content":[],"usage":{"input_tokens":3,"output_tokens":0}}}\n\n'
        b"event: content_block_start\n"
        b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
        b"event: content_block_delta\n"
        b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hello"}}\n\n'
        b"event: content_block_delta\n"
        b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":" world"}}\n\n'
        b"event: content_block_stop\n"
        b'data: {"type":"content_block_stop","index":0}\n\n'
        b"event: message_delta\n"
        b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}\n\n'
        b"event: message_stop\n"
        b'data: {"type":"message_stop"}\n\n'
    )
    # Split mid-JSON inside the second content_block_delta event so the chunk
    # boundary lands inside an SSE frame's `data:` line.
    split_at = full_sse.index(b'"text":" world"') + 5
    chunks = [full_sse[:split_at], full_sse[split_at:]]

    class _FakeContent:
        async def iter_any(self):
            for c in chunks:
                yield c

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
        async for _ in r.aiter_bytes():
            pass

    await __import__("asyncio").wait_for(captured_event.wait(), timeout=2.0)

    resp = captured["response"]
    assert resp is not None
    assert resp["id"] == "msg_split"
    assert resp["stop_reason"] == "end_turn"
    assert resp["content"] == [{"type": "text", "text": "hello world"}]


# ---------------------------------------------------------------------------
# Error logging: upstream status preservation and error= population
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_streaming_error_logs_non_empty_error_and_502(anthropic_test_client, monkeypatch):
    """Streaming generator that raises a generic Exception must log error= and status_code=502."""

    class _BrokenContent:
        async def iter_any(self):
            raise RuntimeError("upstream exploded")
            yield b""  # make this an async generator

    class _FakeResp:
        status = 200
        content = _BrokenContent()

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

    from serving.servers.routers import anthropic_messages as amod

    def fake_schedule(log_store, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(amod, "_schedule_log_store_task", fake_schedule)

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
        async for _ in r.aiter_bytes():
            pass

    assert captured.get("status_code") == 502
    assert captured.get("error") is not None
    assert len(captured["error"]) > 0
    # The operator-facing cause is captured separately and preserves the real
    # error text, while the user-facing `error` is the scrubbed generic message.
    assert captured.get("operator_error") and "upstream exploded" in captured["operator_error"]
    assert "upstream exploded" not in captured["error"]


@pytest.mark.asyncio
async def test_schedule_log_store_merges_operator_error_into_metadata():
    """operator_error lands in metadata.operator_error (operator-only), leaving the
    user-facing `error` untouched and the original metadata preserved."""
    import asyncio

    from serving.servers.routers import anthropic_messages as amod

    captured: dict = {}

    class _FakeStore:
        async def log_request(self, **kw):
            captured.update(kw)

    amod._schedule_log_store_task(
        _FakeStore(),
        request_id="amsg_x",
        model_id="glm-5.1",
        provider="zai",
        usage={},
        latency_ms=1,
        status_code=502,
        pricing={},
        metadata={"surface": "anthropic_messages"},
        params={},
        error="Internal server error (request_id: amsg_x)",
        operator_error="zai upstream 500: model overloaded",
    )
    for _ in range(20):
        await asyncio.sleep(0)
        if captured:
            break

    assert captured["error"] == "Internal server error (request_id: amsg_x)"
    assert captured["metadata"]["operator_error"] == "zai upstream 500: model overloaded"
    assert captured["metadata"]["surface"] == "anthropic_messages"  # original preserved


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

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        raise error

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)

    captured: dict = {}

    from serving.servers.routers import anthropic_messages as amod

    def fake_schedule(log_store, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(amod, "_schedule_log_store_task", fake_schedule)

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
async def test_streaming_client_response_error_logs_upstream_status(
    anthropic_test_client, monkeypatch
):
    """Streaming generator raising ClientResponseError must log the real upstream status_code."""
    import aiohttp

    class _BrokenContent:
        async def iter_any(self):
            raise aiohttp.ClientResponseError(
                request_info=None,
                history=None,
                status=503,
                message="service overloaded",
            )
            yield b""  # make this an async generator

    class _FakeResp:
        status = 200
        content = _BrokenContent()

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

    from serving.servers.routers import anthropic_messages as amod

    def fake_schedule(log_store, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(amod, "_schedule_log_store_task", fake_schedule)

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
        async for _ in r.aiter_bytes():
            pass

    assert captured.get("status_code") == 503
    assert captured.get("error") is not None
    assert len(captured["error"]) > 0


# ---------------------------------------------------------------------------
# Streaming usage recovery (client disconnect before usage_sink flush)
# ---------------------------------------------------------------------------


def test_resolve_stream_usage_trusts_real_usage():
    """A completed stream (adapter flushed usage_sink) is used verbatim."""
    from serving.servers.routers import anthropic_messages as amod

    req = {
        "input_tokens": 12,
        "output_tokens": 5,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }
    usage, estimated = amod._resolve_stream_usage(req, {"usage": {"input_tokens": 999}}, None)
    assert usage["input_tokens"] == 12
    assert usage["output_tokens"] == 5
    assert usage["cache_read_input_tokens"] == 0
    assert usage["cache_creation_input_tokens"] == 0
    assert estimated is False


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


def test_resolve_stream_usage_recovers_partial_from_response_acc():
    """Disconnect after message_start: real input_tokens recovered, output estimated.

    The message_start usage carries output_tokens=1 (the real Anthropic
    placeholder); the accumulated-content estimate must win over it.
    """
    from serving.servers.routers import anthropic_messages as amod

    empty = {
        "input_tokens": 0,
        "output_tokens": 0,
    }
    acc = {
        "usage": {"input_tokens": 37, "output_tokens": 1, "cache_read_input_tokens": 4},
        "content": [{"type": "text", "text": "partial answer here " * 10}],
    }
    payload = {"messages": [{"role": "user", "content": "hello"}]}
    usage, estimated = amod._resolve_stream_usage(empty, acc, payload)
    assert usage["input_tokens"] == 37  # real, from message_start
    assert usage["cache_read_input_tokens"] == 4
    assert usage["output_tokens"] > 1  # estimate beats the message_start placeholder
    assert estimated is True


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


def test_resolve_stream_usage_keeps_real_observed_output_over_estimate():
    """When a real (large) output count was observed, don't downgrade to an estimate."""
    from serving.servers.routers import anthropic_messages as amod

    empty = {
        "input_tokens": 0,
        "output_tokens": 0,
    }
    acc = {
        "usage": {"input_tokens": 20, "output_tokens": 999},  # real, e.g. late message_delta
        "content": [{"type": "text", "text": "short"}],
    }
    usage, _ = amod._resolve_stream_usage(empty, acc, None)
    assert usage["output_tokens"] == 999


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


def test_estimate_request_input_tokens_folds_system_and_tools():
    """system prompt and tool schemas both contribute to the input estimate."""
    from serving.servers.routers import anthropic_messages as amod

    base = amod._estimate_request_input_tokens({"messages": [{"role": "user", "content": "hi"}]})
    with_system = amod._estimate_request_input_tokens(
        {
            "system": "a much longer system prompt " * 20,
            "messages": [{"role": "user", "content": "hi"}],
        }
    )
    with_tools = amod._estimate_request_input_tokens(
        {
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [{"name": "do_thing", "description": "x" * 200, "input_schema": {}}],
        }
    )
    assert with_system > base
    assert with_tools > base


@pytest.mark.asyncio
async def test_streaming_recovers_usage_on_client_disconnect(anthropic_test_client, monkeypatch):
    """A mid-stream abort (no end-of-stream usage flush) must not log 0/0.

    Simulates the production symptom: the upstream yields message_start (real
    input_tokens) then the connection is cut before the adapter flushes
    usage_sink. The router's finally must recover input_tokens from the
    forwarded stream and flag the row as estimated.
    """
    import asyncio

    # message_start carries the real Anthropic placeholder output_tokens=1; the
    # forwarded content must drive the output estimate, not the placeholder.
    upstream_sse = (
        b"event: message_start\n"
        b'data: {"type":"message_start","message":{"id":"msg_d","model":"claude-opus-4-7",'
        b'"role":"assistant","content":[],"usage":{"input_tokens":41,"output_tokens":1}}}\n\n'
        b"event: content_block_start\n"
        b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
        b"event: content_block_delta\n"
        b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hello there '
        b'this is a fairly long partial assistant response that was cut off mid-stream"}}\n\n'
    )

    class _FakeContent:
        async def iter_any(self):
            yield upstream_sse
            # Client/upstream disconnect before message_delta + message_stop:
            # the adapter never reaches its usage_sink.update().
            raise asyncio.CancelledError()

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

    from serving.servers.routers import anthropic_messages as amod

    def fake_schedule(log_store, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(amod, "_schedule_log_store_task", fake_schedule)

    body = {
        "model": NATIVE_MODEL,
        "max_tokens": 50,
        "stream": True,
        "messages": [{"role": "user", "content": "hi"}],
    }
    try:
        async with anthropic_test_client.stream(
            "POST", "/v1/messages", json=body, headers=_auth()
        ) as r:
            async for _ in r.aiter_bytes():
                pass
    except Exception:
        # Client may observe the truncated stream as a transport error; the
        # server-side finally (and its log) is what we assert on.
        pass

    assert captured, "_schedule_log_store_task should still run via the finally"
    usage = captured["usage"]
    assert usage["input_tokens"] == 41  # recovered from message_start, not 0
    assert usage["output_tokens"] > 1  # estimated from forwarded content, not the placeholder
    assert "cache_read_tokens" not in usage
    assert captured["metadata"].get("usage_estimated") is True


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

    def fake_schedule(log_store, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(anthropic_messages, "_schedule_log_store_task", fake_schedule)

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

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        return upstream_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)

    captured: dict = {}

    from serving.servers.routers import anthropic_messages as amod

    def fake_schedule(log_store, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(amod, "_schedule_log_store_task", fake_schedule)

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


@pytest.mark.asyncio
async def test_streaming_emits_keepalive_during_idle_gap(anthropic_test_client, monkeypatch):
    """A slow upstream (no first token for a while) gets keepalive heartbeats,
    and the real content still streams through once it arrives."""
    import asyncio

    from serving.servers.routers import anthropic_messages as amod

    monkeypatch.setattr(amod, "_KEEPALIVE_INTERVAL", 0.02)
    monkeypatch.setattr(amod, "_MAX_STREAM_IDLE", 100)

    full_sse = (
        b"event: message_start\n"
        b'data: {"type":"message_start","message":{"id":"msg_k","model":"claude-opus-4-7",'
        b'"role":"assistant","content":[],"usage":{"input_tokens":5,"output_tokens":1}}}\n\n'
        b"event: content_block_start\n"
        b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
        b"event: content_block_delta\n"
        b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}\n\n'
        b"event: message_delta\n"
        b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":3}}\n\n'
        b"event: message_stop\n"
        b'data: {"type":"message_stop"}\n\n'
    )

    async def _iter():
        await asyncio.sleep(0.08)  # several keepalive intervals before first byte
        yield full_sse

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    captured: dict = {}
    monkeypatch.setattr(
        amod, "_schedule_log_store_task", lambda log_store, **kw: captured.update(kw)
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

    assert b": keepalive" in collected  # heartbeat emitted during the idle gap
    assert b"message_start" in collected  # real content still delivered
    assert b"message_stop" in collected
    assert captured.get("status_code") == 200
    assert captured.get("error") is None


@pytest.mark.asyncio
async def test_streaming_aborts_after_max_idle(anthropic_test_client, monkeypatch):
    """If the upstream never sends data, keepalives stop at the pre-first-frame
    ceiling and the stream aborts with a 504 error event (usage stays zero --
    not billed)."""
    import asyncio

    from serving.servers.routers import anthropic_messages as amod

    monkeypatch.setattr(amod, "_KEEPALIVE_INTERVAL", 0.02)
    monkeypatch.setattr(amod, "_MAX_STREAM_IDLE", 0.08)
    monkeypatch.setattr(amod, "_MAX_FIRST_FRAME_IDLE", 0.08)

    async def _iter():
        await asyncio.sleep(5)  # effectively never within the test window
        yield b""

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    captured: dict = {}
    monkeypatch.setattr(
        amod, "_schedule_log_store_task", lambda log_store, **kw: captured.update(kw)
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

    assert b": keepalive" in collected  # heartbeats before giving up
    assert b"event: error" in collected  # abort surfaced to the client
    assert captured.get("status_code") == 504
    assert captured.get("error") is not None
    assert captured["usage"]["input_tokens"] == 0  # failed stream -> not billed
    assert captured["usage"]["output_tokens"] == 0


def test_mid_stream_ceiling_is_desynchronised_from_the_proxy_read_timeout():
    """300s was also the deployment proxy's read timeout, so both clocks expired
    together and this surface never got an early warning."""
    from serving.servers.routers import anthropic_messages as amod

    assert amod._MAX_STREAM_IDLE < 300
    assert amod._MAX_FIRST_FRAME_IDLE >= amod._MAX_STREAM_IDLE


@pytest.mark.asyncio
async def test_slow_first_frame_is_not_cut_by_the_mid_stream_ceiling(
    anthropic_test_client, monkeypatch
):
    """Prefill is not decode. A long wait for the *first* frame is what a 1M-token
    prompt legitimately looks like (138s measured on the local replicas), so the
    tight mid-stream ceiling must not apply to it."""
    import asyncio

    from serving.servers.routers import anthropic_messages as amod

    monkeypatch.setattr(amod, "_KEEPALIVE_INTERVAL", 0.02)
    monkeypatch.setattr(amod, "_MAX_STREAM_IDLE", 0.08)
    monkeypatch.setattr(amod, "_MAX_FIRST_FRAME_IDLE", 30)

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
        amod, "_schedule_log_store_task", lambda log_store, **kw: captured.update(kw)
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
async def test_silence_after_the_first_frame_aborts_at_the_mid_stream_ceiling(
    anthropic_test_client, monkeypatch
):
    """Once a frame has landed, prefill is over and the tight ceiling takes over --
    even with a generous first-frame budget still configured."""
    import asyncio

    from serving.servers.routers import anthropic_messages as amod

    monkeypatch.setattr(amod, "_KEEPALIVE_INTERVAL", 0.02)
    monkeypatch.setattr(amod, "_MAX_STREAM_IDLE", 0.08)
    monkeypatch.setattr(amod, "_MAX_FIRST_FRAME_IDLE", 30)

    async def _iter():
        yield (
            b"event: message_start\n"
            b'data: {"type":"message_start","message":{"id":"msg_w","model":"claude-opus-4-7",'
            b'"role":"assistant","content":[],"usage":{"input_tokens":5,"output_tokens":1}}}\n\n'
        )
        await asyncio.sleep(30)  # the wedge: decoding stops, connection stays open
        yield b""

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    captured: dict = {}
    monkeypatch.setattr(
        amod, "_schedule_log_store_task", lambda log_store, **kw: captured.update(kw)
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

    assert b"event: error" in collected
    assert captured.get("status_code") == 504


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

    from serving.servers.routers import anthropic_messages as amod

    monkeypatch.setattr(amod, "_KEEPALIVE_INTERVAL", 0.1)
    monkeypatch.setattr(amod, "_MAX_STREAM_IDLE", 0.1)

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
        amod, "_schedule_log_store_task", lambda log_store, **kw: captured.update(kw)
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
async def test_translated_stream_incomplete_tool_then_silence_still_hits_idle_ceiling(
    anthropic_test_client, monkeypatch
):
    """Activity comments are emitted only for received data, not on a timer.

    A provider that sends an incomplete tool call plus one interleaved text
    fragment and then wedges must still be aborted; the translator's
    comment frame must not keep a genuinely stalled upstream alive.
    """
    import asyncio

    from serving.servers.routers import anthropic_messages as amod

    monkeypatch.setattr(amod, "_KEEPALIVE_INTERVAL", 0.1)
    monkeypatch.setattr(amod, "_MAX_STREAM_IDLE", 0.1)
    monkeypatch.setattr(amod, "_MAX_FIRST_FRAME_IDLE", 30)

    def _chunk(delta):
        payload = {
            "id": "x",
            "object": "chat.completion.chunk",
            "model": OPENAI_MODEL,
            "choices": [{"index": 0, "delta": delta}],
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
                        "function": {"name": "lookup", "arguments": '{"a":'},
                    }
                ]
            }
        )
        yield _chunk({"content": "buffered-but-stalled"})
        await asyncio.sleep(30)

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    captured: dict = {}
    monkeypatch.setattr(
        amod, "_schedule_log_store_task", lambda log_store, **kw: captured.update(kw)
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

    assert b"event: error" in collected
    assert b"event: message_stop" not in collected
    assert captured.get("status_code") == 504


@pytest.mark.asyncio
async def test_translated_stream_null_tool_index_is_an_error_not_a_200(
    anthropic_test_client, monkeypatch
):
    """An explicit null tool-call index fails the stream through the error path.

    Normalizing it to call 0 (or giving it its own state) would end with a
    logged 200 and a message_stop around a call the client cannot attribute.
    The blocks already on the wire must still be closed exactly once.
    """
    from serving.servers.routers import anthropic_messages as amod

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
        amod, "_schedule_log_store_task", lambda log_store, **kw: captured.update(kw)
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


@pytest.mark.parametrize(
    ("upstream_status", "mapped"),
    [
        # C4/C6: upstream 401/403 -> 502 api_error; 429/503 keep their Anthropic type.
        pytest.param(401, (502, "api_error"), id="401-remapped"),
        pytest.param(403, (502, "api_error"), id="403-remapped"),
        # 402 (upstream out of credit) must not surface as the client's payment failure.
        pytest.param(402, (502, "api_error"), id="402-billing-remapped"),
        pytest.param(429, (429, "rate_limit_error"), id="429-preserved"),
        pytest.param(503, (503, "overloaded_error"), id="503-preserved"),
        pytest.param(500, (500, "api_error"), id="500-preserved"),
    ],
)
def test_map_upstream_status(upstream_status: int, mapped: tuple[int, str]):
    from serving.servers.routers.anthropic_messages import _map_upstream_status

    assert _map_upstream_status(upstream_status) == mapped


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

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        raise _client_response_error(401, "Incorrect API key provided")

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)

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

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        raise KeyPoolExhausted("No active API keys")

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)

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
    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", refuse_post)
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
        anthropic_messages, "_schedule_log_store_task", lambda log_store, **kw: captured.update(kw)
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
        anthropic_messages, "_schedule_log_store_task", lambda log_store, **kw: captured.update(kw)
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
async def test_dict_detail_error_wrapped_in_anthropic_envelope():
    """C8: a pre-shaped dict error on the Anthropic surface gets the Anthropic envelope."""
    from types import SimpleNamespace

    from fastapi import HTTPException

    from serving.servers.routers.anthropic_messages import (
        anthropic_aware_http_exception_handler,
    )

    request = SimpleNamespace(url=SimpleNamespace(path="/v1/messages"), method="POST")
    exc = HTTPException(
        status_code=429,
        detail={"error": {"code": "concurrency_limit_exceeded", "message": "Too many", "limit": 5}},
    )
    resp = await anthropic_aware_http_exception_handler(request, exc)
    import json as _json

    payload = _json.loads(bytes(resp.body))
    assert payload["type"] == "error"
    assert payload["error"]["type"] == "rate_limit_error"
    assert payload["error"]["message"] == "Too many"


@pytest.mark.asyncio
async def test_count_tokens_returns_input_tokens(anthropic_test_client):
    """C3: POST /v1/messages/count_tokens is implemented and Anthropic-shaped."""
    body = {
        "model": OPENAI_MODEL,
        "system": [{"type": "text", "text": "You are helpful."}],
        "messages": [{"role": "user", "content": "Count the tokens in this sentence please."}],
    }
    r = await anthropic_test_client.post("/v1/messages/count_tokens", json=body, headers=_auth())
    assert r.status_code == 200
    out = r.json()
    assert isinstance(out["input_tokens"], int)
    assert out["input_tokens"] > 0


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
async def test_count_tokens_unknown_model_returns_404(anthropic_test_client):
    """count_tokens enforces model visibility, like /v1/messages (no probing hidden models)."""
    r = await anthropic_test_client.post(
        "/v1/messages/count_tokens",
        json={"model": "no-such-model", "messages": [{"role": "user", "content": "hi"}]},
        headers=_auth(),
    )
    assert r.status_code == 404
    err = r.json()
    assert err["type"] == "error"
    assert err["error"]["type"] == "not_found_error"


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
async def test_user_balance_reflects_spend(anthropic_test_client):
    """Balance drops with reported spend, and never goes negative."""
    from serving.servers.auth import verify_api_key_for_balance

    app = anthropic_test_client._transport.app
    app.dependency_overrides[verify_api_key_for_balance] = lambda: {
        "authenticated": True,
        "user_id": "test-user",
        "quota_daily_cost_usd": 10.0,
        "spent_today_usd": 12.5,
    }

    r = await anthropic_test_client.get("/anthropic/user/balance", headers=_auth())
    assert r.status_code == 200
    body = r.json()
    assert body["is_available"] is False
    assert body["balance_usd"] == 0.0
    assert body["spent_today_usd"] == 12.5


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
async def test_user_balance_exhausted_quota_does_not_401_or_429(anthropic_test_client):
    """Checking balance must keep working exactly when quota is exhausted."""
    from serving.servers.auth import verify_api_key_for_balance

    app = anthropic_test_client._transport.app
    app.dependency_overrides[verify_api_key_for_balance] = lambda: {
        "authenticated": True,
        "user_id": "test-user",
        "quota_daily_cost_usd": 5.0,
        "spent_today_usd": 5.0,
    }

    r = await anthropic_test_client.get("/anthropic/user/balance", headers=_auth())
    assert r.status_code == 200
    assert r.json()["is_available"] is False


@pytest.mark.asyncio
async def test_user_balance_invalid_key_returns_anthropic_format_401(anthropic_test_client):
    r = await anthropic_test_client.get(
        "/anthropic/user/balance", headers={"x-api-key": "hyi-wrong"}
    )
    assert r.status_code == 401
    body = r.json()
    assert body["type"] == "error"
    assert body["error"]["type"] == "authentication_error"


@pytest.mark.asyncio
async def test_unimplemented_v1_messages_path_returns_anthropic_shaped_404():
    """P9: a router 404 (Starlette-raised) under /v1/messages gets the Anthropic envelope."""
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from starlette.exceptions import HTTPException as StarletteHTTPException

    from serving.servers.routers import anthropic_messages

    app = FastAPI()
    # Mirror app.py: register the Anthropic-aware handler on the Starlette base
    # class so router-raised 404/405 are matched (fastapi.HTTPException would not).
    app.add_exception_handler(
        StarletteHTTPException, anthropic_messages.anthropic_aware_http_exception_handler
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        r = await ac.post("/v1/messages/batches", json={})
    assert r.status_code == 404
    body = r.json()
    assert body["type"] == "error"
    assert body["error"]["type"] == "not_found_error"


# --- Daily quota counter increments ----------------------------------------
#
# Regression: the /v1/messages surface logged api_logs.cost_usd but never
# incremented the per-user user_daily_cost counter that verify_api_key reads,
# so Anthropic-surface traffic (e.g. Claude Code) bypassed the daily cost cap
# entirely. Successful requests must now bump the counter; errors must not.


@pytest.mark.asyncio
async def test_successful_request_increments_quota_counter(
    anthropic_test_client, mock_operational_store, monkeypatch
):
    """A billed non-streaming request advances the daily quota counter."""
    openai_resp = {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "model": OPENAI_MODEL,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12},
    }

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        return openai_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)

    body = {
        "model": OPENAI_MODEL,
        "max_tokens": 50,
        "messages": [{"role": "user", "content": "hi"}],
    }
    r = await anthropic_test_client.post("/v1/messages", json=body, headers=_auth())
    assert r.status_code == 200

    # The increment is fire-and-forget; let the background task run.
    await asyncio.sleep(0.05)

    mock_operational_store.increment_user_cost.assert_awaited_once()
    call = mock_operational_store.increment_user_cost.await_args
    assert call.args[0] == "test-user"
    # glm-4.7 pricing: (9 prompt * $0.6 + 3 completion * $2.2) / 1e6 = $1.2e-5.
    assert call.args[1] == pytest.approx(1.2e-5)
    # Charged to the key the request was made with as well.
    assert call.kwargs["api_key_id"] == 5


@pytest.mark.asyncio
async def test_streaming_request_increments_quota_counter(
    anthropic_test_client, mock_operational_store, monkeypatch
):
    """A billed streaming request advances the daily quota counter at stream end."""
    openai_sse = (
        b'data: {"id":"x","object":"chat.completion.chunk","model":"glm-4.7",'
        b'"choices":[{"index":0,"delta":{"role":"assistant"}}]}\n\n'
        b'data: {"id":"x","object":"chat.completion.chunk","model":"glm-4.7",'
        b'"choices":[{"index":0,"delta":{"content":"Hi"}}]}\n\n'
        b'data: {"id":"x","object":"chat.completion.chunk","model":"glm-4.7",'
        b'"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],'
        b'"usage":{"prompt_tokens":3,"completion_tokens":1,"total_tokens":4}}\n\n'
    )

    class _FakeContent:
        async def iter_any(self):
            yield openai_sse

        async def iter_chunked(self, n):
            yield openai_sse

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

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", fake_ensure_session)

    body = {
        "model": OPENAI_MODEL,
        "max_tokens": 50,
        "stream": True,
        "messages": [{"role": "user", "content": "hi"}],
    }
    async with anthropic_test_client.stream(
        "POST", "/v1/messages", json=body, headers=_auth()
    ) as r:
        assert r.status_code == 200
        async for _ in r.aiter_bytes():
            pass

    await asyncio.sleep(0.05)

    mock_operational_store.increment_user_cost.assert_awaited_once()
    call = mock_operational_store.increment_user_cost.await_args
    assert call.args[0] == "test-user"
    # glm-4.7 pricing: (3 prompt * $0.6 + 1 completion * $2.2) / 1e6 = $4.0e-6.
    assert call.args[1] == pytest.approx(4.0e-6)


@pytest.mark.asyncio
async def test_failed_request_does_not_increment_quota_counter(
    anthropic_test_client, mock_operational_store, monkeypatch
):
    """A failed (non-200) request is logged but never billed against quota."""

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        raise RuntimeError("upstream boom")

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)

    body = {
        "model": OPENAI_MODEL,
        "max_tokens": 50,
        "messages": [{"role": "user", "content": "hi"}],
    }
    r = await anthropic_test_client.post("/v1/messages", json=body, headers=_auth())
    assert r.status_code != 200

    await asyncio.sleep(0.05)
    mock_operational_store.increment_user_cost.assert_not_awaited()


@pytest.mark.asyncio
async def test_inline_system_is_normalized_before_native_passthrough(
    anthropic_test_client, monkeypatch
):
    """The native route forwards the body unchanged, so it must arrive clean.

    Claude Code 2.1.220 sends its agent-type listing as a `role: "system"`
    message inside `messages`. A native Anthropic upstream rejects that role
    outright, so normalizing only inside the OpenAI translator would leave
    exactly these clients broken on Anthropic-backed models.
    """
    captured: dict = {}

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        captured.update(json or {})
        return {
            "id": "msg_native",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-4-7",
            "content": [{"type": "text", "text": "Hi"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 5, "output_tokens": 1},
        }

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)

    body = {
        "model": NATIVE_MODEL,
        "max_tokens": 50,
        "system": [{"type": "text", "text": "You are Claude Code."}],
        "messages": [
            {"role": "user", "content": "hi"},
            {"role": "system", "content": [{"type": "text", "text": "Available agent types…"}]},
        ],
    }
    r = await anthropic_test_client.post("/v1/messages", json=body, headers=_auth())

    assert r.status_code == 200
    roles = [m["role"] for m in captured["messages"]]
    assert "system" not in roles, f"a system role reached the native upstream: {roles}"
    # And the instruction is not lost — it rides in the user turn it followed,
    # leaving the system prompt as the client sent it.
    assert captured["system"] == [{"type": "text", "text": "You are Claude Code."}]
    turn_text = " ".join(b.get("text", "") for b in captured["messages"][-1]["content"])
    assert "<system-reminder>\nAvailable agent types…\n</system-reminder>" in turn_text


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


def test_pick_adapter_skips_one_with_no_key_for_the_role():
    reserved = _reserved_adapter({"pro-only-key": "pro"})
    shared = _reserved_adapter({"shared-key": "free"})
    candidates = [(reserved, 1.0), (shared, 1.0)]

    assert anthropic_messages._pick_adapter_for_role(candidates, "free")[0] is shared
    # An entitled caller still gets the first (reserved) adapter.
    assert anthropic_messages._pick_adapter_for_role(candidates, "pro")[0] is reserved


def test_pick_adapter_falls_back_to_the_first_when_none_can_serve():
    """No serviceable adapter → keep adapters[0] so the error is the usual 429."""
    reserved = _reserved_adapter({"pro-only-key": "pro"})
    other = _reserved_adapter({"internal-only-key": "internal"})
    candidates = [(reserved, 1.0), (other, 1.0)]

    assert anthropic_messages._pick_adapter_for_role(candidates, "free")[0] is reserved


def test_pick_adapter_treats_a_pool_less_adapter_as_eligible():
    """A single-``api_key`` adapter carries no reservation, so it always qualifies."""
    legacy = SimpleNamespace()  # no has_capacity_for_role at all
    candidates = [(legacy, 1.0)]

    assert anthropic_messages._pick_adapter_for_role(candidates, "free")[0] is legacy


def test_pick_adapter_skips_one_whose_eligible_key_is_muted(monkeypatch):
    """A muted key must not win the preselection just because it exists.

    This surface has no rotation loop, so choosing the muted adapter turns into the
    terminal 429 the fallback was supposed to avoid — reachable for a free caller
    whose shared key is cooling down while a reserved key stays healthy.
    """
    muted = _reserved_adapter({"shared-key": "free"})
    healthy = _reserved_adapter({"other-key": "free"})
    fake_now = [1000.0]
    monkeypatch.setattr("serving.adapters.key_pool.time.monotonic", lambda: fake_now[0])
    muted._key_pool._keys[0].cooldown_until = fake_now[0] + 60.0

    candidates = [(muted, 1.0), (healthy, 1.0)]
    assert anthropic_messages._pick_adapter_for_role(candidates, "free")[0] is healthy

    # Once the mute expires it is eligible again, and order is restored.
    fake_now[0] += 61.0
    assert anthropic_messages._pick_adapter_for_role(candidates, "free")[0] is muted


# ---------------------------------------------------------------------------
# SSE accumulator: an upstream-supplied index is not a safe list position


def _start_event(idx, block=None):
    return {"index": idx, "content_block": block or {"type": "text"}}


def test_sse_accumulator_drops_an_absurd_block_index():
    """The list grows to whatever index arrives, so it needs a ceiling.

    index=100_000_000 would append 100M ``None``s -- hundreds of megabytes --
    before any of the surrounding validation could matter.
    """
    acc = {"content": []}
    out = anthropic_messages._apply_sse_payload(
        acc, "content_block_start", _start_event(100_000_000)
    )
    assert out is acc
    assert acc["content"] == []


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


def test_sse_accumulator_still_accepts_ordinary_indices():
    acc = {"content": []}
    anthropic_messages._apply_sse_payload(acc, "content_block_start", _start_event(0))
    anthropic_messages._apply_sse_payload(acc, "content_block_start", _start_event(2))
    assert len(acc["content"]) == 3
    assert acc["content"][1] is None
    assert acc["content"][2]["type"] == "text"


# --- session identity --------------------------------------------------------

# Claude Code packs the user, the account and the run into one metadata field.
_CLAUDE_CODE_USER_ID = (
    "user_9f1c2d3e4a5b6c7d8e9f0a1b2c3d4e5f"
    "_account_2f1a0b3c-4d5e-6f70-8192-a3b4c5d6e7f8"
    "_session_7c6b5a49-3827-1605-f4e3-d2c1b0a99887"
)
_CLAUDE_CODE_SESSION = "7c6b5a49-3827-1605-f4e3-d2c1b0a99887"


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

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        return upstream_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)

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
async def test_claude_code_session_recorded_from_metadata_user_id(
    anthropic_test_client, monkeypatch
):
    """Claude Code declares its run in ``metadata.user_id``; api_logs gets it.

    This is the surface Claude Code uses, and it sends no ``X-Session-ID``, so
    before this every request of a session logged ``session_id = NULL``.
    """
    captured = await _capture_log_for_body(
        anthropic_test_client, monkeypatch, _claude_code_body(_CLAUDE_CODE_USER_ID)
    )
    assert captured["metadata"]["session_id"] == _CLAUDE_CODE_SESSION
    # The source is recorded because this one was read out of a composite id
    # rather than declared under the gateway's own header.
    assert captured["metadata"]["session_id_source"] == "metadata.user_id"


@pytest.mark.asyncio
async def test_canonical_header_overrides_the_composite_user_id(anthropic_test_client, monkeypatch):
    captured = await _capture_log_for_body(
        anthropic_test_client,
        monkeypatch,
        _claude_code_body(_CLAUDE_CODE_USER_ID),
        headers={"X-Session-ID": "operator-supplied"},
    )
    assert captured["metadata"]["session_id"] == "operator-supplied"
    assert captured["metadata"]["session_id_source"] == "x-session-id"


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

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        captured_upstream.update(json or {})
        return upstream_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)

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

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        captured_upstream.update(json or {})
        return upstream_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)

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
        anthropic_messages, "_schedule_log_store_task", lambda store, **kw: captured.update(kw)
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
        anthropic_messages, "_schedule_log_store_task", lambda store, **kw: captured.update(kw)
    )

    await _stream_then_leave(anthropic_test_app, _LONG_PROMPT, zai_with_one_slot.sent)

    expected = anthropic_messages._estimate_request_input_tokens(_LONG_PROMPT)
    assert captured["usage"]["input_tokens"] == expected
    assert captured["metadata"].get("usage_estimated") is True
    # Charged whatever status the row is logged with: the client left, the
    # upstream did not fail.
    assert captured["charge"] is True


@pytest.mark.asyncio
async def test_a_client_that_stops_reading_holds_the_upstream_back_and_tears_down(
    anthropic_test_app, monkeypatch
):
    """A bounded queue between the upstream and the client, and no wedge on leaving.

    The queue used to be unbounded, so a client that read nothing let the gateway
    drain the whole generation into memory. Bounding it is safe only if teardown
    cannot block on a full queue: the reader is stopped without putting anything
    more, and closes the upstream wherever it was waiting.
    """
    from serving.http import AsyncHTTPClient
    from serving.stream import STREAM_QUEUE_MAX_ITEMS
    from tests.fixtures.server_app import ANTHROPIC_TEST_API_KEY

    produced = 0
    closed = asyncio.Event()
    event = (
        b'data: {"id":"x","object":"chat.completion.chunk","model":"glm-4.7",'
        b'"choices":[{"index":0,"delta":{"content":"token"}}]}\n\n'
    )

    async def events():
        nonlocal produced
        try:
            for _ in range(5_000):
                produced += 1
                yield event
                await asyncio.sleep(0)
        finally:
            closed.set()

    class _Content:
        def iter_any(self):
            return events()

        def iter_chunked(self, n):
            return events()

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

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", fake_ensure_session)
    monkeypatch.setattr(anthropic_messages, "_schedule_log_store_task", lambda store, **kw: None)

    payload = json.dumps({**_LONG_PROMPT, "messages": [{"role": "user", "content": "hi"}]}).encode()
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
    stalled, disconnected = asyncio.Event(), asyncio.Event()
    body_sent = False

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        # As uvicorn's: a client that stops reading fills the connection's write
        # buffer, so a send waits -- until the connection is lost, after which
        # sends return at once and are dropped.
        if message["type"] == "http.response.body" and b"content_block_delta" in message.get(
            "body", b""
        ):
            stalled.set()
            await disconnected.wait()

    app_task = asyncio.create_task(anthropic_test_app(scope, receive, send))
    await asyncio.wait_for(stalled.wait(), timeout=5)
    for _ in range(500):
        await asyncio.sleep(0)
    assert produced <= STREAM_QUEUE_MAX_ITEMS + 8

    disconnected.set()
    await asyncio.wait_for(app_task, timeout=5)
    # Torn down with the request, upstream included: no put waited on the
    # full queue, and the generation was not read to its end.
    await asyncio.wait_for(closed.wait(), timeout=5)
    assert produced < 5_000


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
        anthropic_messages,
        "_schedule_messages_cost_increment",
        lambda op_store, user_id, usage, pricing, **kw: increments.append(usage),
    )
    anthropic_messages._schedule_log_store_task(
        None,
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
