"""Unit tests for claude_format streaming helpers and ClaudeAdapter (Vertex) streaming.

Tests cover:
- handle_stream_event cache token extraction (Step 1 enhancement)
- ClaudeAdapter normal streaming (text, tool calls, usage)
- ClaudeAdapter Vertex "message" type one-shot response
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock

import pytest
from aiohttp import web

from serving.adapters.base import ModelConfig
from serving.adapters.claude import ClaudeAdapter
from serving.http import AsyncHTTPClient

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_vertex_config(**overrides) -> ModelConfig:
    defaults = {
        "id": "claude-sonnet-4-6",
        "name": "Claude Sonnet 4.6",
        "provider": "claude",
        "base_url": "https://vertex.example.com",
        "api_key": "test-api-key",
        "context_length": 200000,
        "max_output_length": 4096,
        "supports_tools": True,
    }
    defaults.update(overrides)
    return ModelConfig(**defaults)


def _make_vertex_adapter() -> ClaudeAdapter:
    """Create a ClaudeAdapter with mocked HTTP client."""
    config = _make_vertex_config()
    adapter = ClaudeAdapter(config)
    adapter.http = MagicMock()
    return adapter


def _vertex_stream_events(
    text: str = "Hello world",
    stop_reason: str = "end_turn",
    input_tokens: int = 100,
    output_tokens: int = 20,
    cache_read: int = 0,
    cache_write: int = 0,
) -> list[str]:
    """Build Vertex streaming events (raw JSON lines, no 'data: ' prefix).

    Vertex uses mode="auto" which yields raw JSON, not SSE.
    """
    message_start_usage: dict[str, Any] = {
        "input_tokens": input_tokens,
        "output_tokens": 0,
    }
    if cache_read:
        message_start_usage["cache_read_input_tokens"] = cache_read
    if cache_write:
        message_start_usage["cache_creation_input_tokens"] = cache_write

    events = [
        json.dumps(
            {
                "type": "message_start",
                "message": {
                    "id": "msg_vertex_1",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6-20250514",
                    "usage": message_start_usage,
                },
            }
        ),
        json.dumps(
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            }
        ),
    ]
    # Split text into word-level deltas
    for word in text.split():
        events.append(
            json.dumps(
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": word + " "},
                }
            )
        )
    events.extend(
        [
            json.dumps({"type": "content_block_stop", "index": 0}),
            json.dumps(
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": stop_reason},
                    "usage": {"output_tokens": output_tokens},
                }
            ),
            json.dumps({"type": "message_stop"}),
        ]
    )
    return events


def _vertex_message_response(
    text: str = "Complete response",
    input_tokens: int = 100,
    output_tokens: int = 50,
    cache_read: int = 0,
    cache_write: int = 0,
    thinking_tokens: int = 0,
    tool_use: list[dict] | None = None,
    stop_reason: str = "end_turn",
) -> str:
    """Build a Vertex one-shot 'message' type response (raw JSON line)."""
    content: list[dict[str, Any]] = []
    if text:
        content.append({"type": "text", "text": text})
    if tool_use:
        content.extend(tool_use)

    usage: dict[str, Any] = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
    }
    if cache_read:
        usage["cache_read_input_tokens"] = cache_read
    if cache_write:
        usage["cache_creation_input_tokens"] = cache_write
    if thinking_tokens:
        usage["thinking_tokens"] = thinking_tokens

    return json.dumps(
        {
            "id": "msg_vertex_complete",
            "type": "message",
            "role": "assistant",
            "content": content,
            "stop_reason": stop_reason,
            "usage": usage,
        }
    )


# ===========================================================================
# Tests for handle_stream_event cache token enhancement
# ===========================================================================


# ===========================================================================
# Tests for ClaudeAdapter (Vertex) streaming
# ===========================================================================


class TestClaudeAdapterStream:
    """Test ClaudeAdapter.stream_chat_completion with normal streaming events."""

    @pytest.mark.asyncio
    async def test_stream_with_cache_tokens(self):
        """Verify cache tokens are included in final usage (bug fix validation)."""
        adapter = _make_vertex_adapter()

        events = _vertex_stream_events(
            text="Cached response",
            input_tokens=500,
            output_tokens=30,
            cache_read=200,
            cache_write=50,
        )

        async def mock_stream(*args, **kwargs):
            for line in events:
                yield line

        adapter.http.stream_post = mock_stream

        chunks = []
        async for chunk in adapter.stream_chat_completion([{"role": "user", "content": "test"}]):
            chunks.append(chunk)

        final = chunks[-2]
        assert isinstance(final, dict)
        usage = final["usage"]
        # Cache-inclusive prompt_tokens: 500 + 200 + 50
        assert usage["prompt_tokens"] == 750
        assert usage["completion_tokens"] == 30
        assert usage["cache_read_tokens"] == 200
        assert usage["cache_write_tokens"] == 50


# ===========================================================================
# Tests for Vertex "message" type one-shot response
# ===========================================================================


class TestClaudeAdapterVertexMessage:
    """Test ClaudeAdapter handling of Vertex's one-shot 'message' type response."""

    @pytest.mark.asyncio
    async def test_message_type_with_cache_and_thinking(self):
        adapter = _make_vertex_adapter()

        msg = _vertex_message_response(
            text="Thoughtful response",
            input_tokens=1000,
            output_tokens=200,
            cache_read=500,
            cache_write=100,
            thinking_tokens=50,
        )

        async def mock_stream(*args, **kwargs):
            yield msg

        adapter.http.stream_post = mock_stream

        chunks = []
        async for chunk in adapter.stream_chat_completion([{"role": "user", "content": "test"}]):
            chunks.append(chunk)

        # Final usage chunk (before [DONE])
        final = chunks[-2]
        assert isinstance(final, dict)
        usage = final["usage"]
        # Cache-inclusive prompt_tokens: 1000 + 500 + 100
        assert usage["prompt_tokens"] == 1600
        assert usage["completion_tokens"] == 200
        assert usage["cache_read_tokens"] == 500
        assert usage["cache_write_tokens"] == 100
        assert usage["reasoning_tokens"] == 50

    @pytest.mark.asyncio
    async def test_message_type_with_tools(self):
        adapter = _make_vertex_adapter()

        tool_use = [
            {
                "type": "tool_use",
                "id": "toolu_msg_1",
                "name": "search",
                "input": {"query": "test"},
            }
        ]
        msg = _vertex_message_response(
            text="Let me search.",
            tool_use=tool_use,
            stop_reason="tool_use",
            input_tokens=100,
            output_tokens=40,
        )

        async def mock_stream(*args, **kwargs):
            yield msg

        adapter.http.stream_post = mock_stream

        chunks = []
        async for chunk in adapter.stream_chat_completion(
            [{"role": "user", "content": "search something"}]
        ):
            chunks.append(chunk)

        # Should have tool calls
        tool_found = False
        for c in chunks:
            if isinstance(c, dict):
                tc = c.get("choices", [{}])[0].get("delta", {}).get("tool_calls")
                if tc:
                    tool_found = True
                    assert tc[0]["function"]["name"] == "search"
                    assert tc[0]["id"] == "toolu_msg_1"
        assert tool_found

        # Final chunk has finish_reason=tool_calls
        final = chunks[-2]
        assert isinstance(final, dict)
        assert final["choices"][0]["finish_reason"] == "tool_calls"

    @pytest.mark.asyncio
    async def test_upstream_error_raises(self):
        """Vertex upstream API error (Code+Error fields) should raise."""
        adapter = _make_vertex_adapter()

        error_response = json.dumps({"Code": "500", "Error": "Internal server error"})

        async def mock_stream(*args, **kwargs):
            yield error_response

        adapter.http.stream_post = mock_stream

        with pytest.raises(RuntimeError, match="Upstream API error"):
            async for _ in adapter.stream_chat_completion([{"role": "user", "content": "test"}]):
                pass


# ===========================================================================
# Edge case tests
# ===========================================================================


class TestClaudeAdapterEdgeCases:
    """Edge cases that could break the refactored streaming logic."""

    @pytest.mark.asyncio
    async def test_json_decode_error_mid_stream(self):
        """A corrupted JSON line mid-stream should be skipped, not crash."""
        adapter = _make_vertex_adapter()

        events = [
            json.dumps(
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_1",
                        "role": "assistant",
                        "model": "claude-sonnet-4-6-20250514",
                        "usage": {"input_tokens": 10, "output_tokens": 0},
                    },
                }
            ),
            json.dumps(
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                }
            ),
            "this is not valid json {{{",  # corrupted line
            json.dumps(
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "Hello"},
                }
            ),
            json.dumps({"type": "content_block_stop", "index": 0}),
            json.dumps(
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn"},
                    "usage": {"output_tokens": 5},
                }
            ),
            json.dumps({"type": "message_stop"}),
        ]

        async def mock_stream(*args, **kwargs):
            for line in events:
                yield line

        adapter.http.stream_post = mock_stream

        chunks = []
        async for chunk in adapter.stream_chat_completion([{"role": "user", "content": "test"}]):
            chunks.append(chunk)

        # Should complete successfully with the text that came after the bad line
        assert isinstance(chunks[-1], str) and chunks[-1].strip() == "data: [DONE]"
        text_content = ""
        for c in chunks:
            if isinstance(c, dict):
                delta = c.get("choices", [{}])[0].get("delta", {})
                text_content += delta.get("content", "")
        assert "Hello" in text_content

    @pytest.mark.asyncio
    async def test_blank_lines_skipped(self):
        """Empty/whitespace-only lines from stream_post should be skipped."""
        adapter = _make_vertex_adapter()

        events = [
            "",
            "   ",
            json.dumps(
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_1",
                        "role": "assistant",
                        "model": "claude-sonnet-4-6-20250514",
                        "usage": {"input_tokens": 10, "output_tokens": 0},
                    },
                }
            ),
            "",
            json.dumps(
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                }
            ),
            json.dumps(
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "OK"},
                }
            ),
            json.dumps({"type": "content_block_stop", "index": 0}),
            json.dumps(
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn"},
                    "usage": {"output_tokens": 1},
                }
            ),
            json.dumps({"type": "message_stop"}),
        ]

        async def mock_stream(*args, **kwargs):
            for line in events:
                yield line

        adapter.http.stream_post = mock_stream

        chunks = []
        async for chunk in adapter.stream_chat_completion([{"role": "user", "content": "test"}]):
            chunks.append(chunk)

        assert isinstance(chunks[-1], str) and chunks[-1].strip() == "data: [DONE]"
        text_content = ""
        for c in chunks:
            if isinstance(c, dict):
                delta = c.get("choices", [{}])[0].get("delta", {})
                text_content += delta.get("content", "")
        assert "OK" in text_content


@pytest.mark.asyncio
async def test_an_error_event_mid_stream_fails_the_vertex_stream():
    """An ``error`` event ended the stream as though complete, with ``finish_reason: "stop"``."""
    from serving.adapters.openai_compat import UpstreamStreamError

    adapter = _make_vertex_adapter()
    events = [
        *_vertex_stream_events(text="Partial")[:3],
        json.dumps({"type": "error", "error": {"type": "overloaded_error", "message": "Busy"}}),
    ]

    async def mock_stream(*args, **kwargs):
        for line in events:
            yield line

    adapter.http.stream_post = mock_stream
    chunks = []

    with pytest.raises(UpstreamStreamError, match="Busy") as raised:
        async for chunk in adapter.stream_chat_completion([{"role": "user", "content": "Hi"}]):
            chunks.append(chunk)

    assert raised.value.status == 529
    assert any(
        isinstance(c, dict)
        and "Partial" in ((c.get("choices", [{}])[0].get("delta") or {}).get("content") or "")
        for c in chunks
    )
    assert all(not (isinstance(c, str) and "[DONE]" in c) for c in chunks)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        {"Code": 403, "Error": "test-api-key may not use this model"},
        {"type": "error", "error": {"message": "test-api-key may not use this model"}},
    ],
    ids=["code", "event"],
)
async def test_an_error_in_the_vertex_stream_does_not_repeat_the_key(error, caplog):
    """A provider may repeat the key it was sent. A line that is not JSON is logged as well."""
    adapter = _make_vertex_adapter()

    async def mock_stream(*args, **kwargs):
        yield json.dumps(error)[:-2]
        yield json.dumps(error)

    adapter.http.stream_post = mock_stream

    with pytest.raises(Exception, match=r"\*\*\* may not use this model") as raised:
        async for _ in adapter.stream_chat_completion([{"role": "user", "content": "Hi"}]):
            pass

    assert "test-api-key" not in str(raised.value)
    assert "Failed to parse JSON: " in caplog.text
    assert "test-api-key" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("terminator", ["", "data: [DONE]\n\n"])
async def test_an_event_stream_answer_is_read_like_json_lines(terminator, caplog):
    """The shared client hands over SSE events as ``data: {...}`` lines; each was dropped."""

    async def handle(_request: web.Request) -> web.Response:
        events = _vertex_stream_events(text="Hello world", input_tokens=7, output_tokens=3)
        frames = "".join(
            f"event: {json.loads(event)['type']}\ndata: {event}\n\n" for event in events[:-1]
        )
        return web.Response(text=frames + terminator, content_type="text/event-stream")

    app = web.Application()
    app.router.add_post("/v1:streamRawPredict", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    adapter = ClaudeAdapter(_make_vertex_config(base_url=f"http://127.0.0.1:{port}"))
    adapter.http = AsyncHTTPClient()
    try:
        chunks = [
            chunk
            async for chunk in adapter.stream_chat_completion([{"role": "user", "content": "Hi"}])
        ]
    finally:
        await adapter.http.close()
        await runner.cleanup()

    assert isinstance(chunks[-1], str) and chunks[-1].strip() == "data: [DONE]"
    payloads = [chunk for chunk in chunks[:-1] if isinstance(chunk, dict)]
    assert len(payloads) == len(chunks) - 1
    text = "".join(p["choices"][0]["delta"].get("content", "") for p in payloads)
    assert text == "Hello world "
    assert payloads[-1]["usage"]["prompt_tokens"] == 7
    assert payloads[-1]["usage"]["completion_tokens"] == 3
    assert "Failed to parse JSON" not in caplog.text


@pytest.mark.asyncio
async def test_vertex_stream_shares_completion_id_across_text_tool_and_final_chunks():
    """Real ClaudeAdapter streams share one completion id across text, tool, and final chunks."""
    adapter = _make_vertex_adapter()
    events = [
        json.dumps(
            {
                "type": "message_start",
                "message": {"usage": {"input_tokens": 12, "cache_read_input_tokens": 3}},
            }
        ),
        json.dumps(
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "Checking..."},
            }
        ),
        json.dumps(
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "tool_use", "id": "toolu_v1", "name": "lookup"},
            }
        ),
        json.dumps(
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "input_json_delta", "partial_json": '{"q": "hi"}'},
            }
        ),
        json.dumps({"type": "content_block_stop", "index": 1}),
        json.dumps(
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use"},
                "usage": {"output_tokens": 9},
            }
        ),
        json.dumps({"type": "message_stop"}),
    ]

    async def mock_stream(*args, **kwargs):
        for line in events:
            yield line

    adapter.http.stream_post = mock_stream
    chunks = [c async for c in adapter.stream_chat_completion([{"role": "user", "content": "Hi"}])]

    assert chunks[-1] == "data: [DONE]\n\n"
    payloads = [c for c in chunks[:-1] if isinstance(c, dict)]
    assert len(payloads) == 3
    text_chunk, tool_chunk, final_chunk = payloads
    assert text_chunk["id"].startswith("chatcmpl-")
    assert {c["id"] for c in payloads} == {text_chunk["id"]}
    assert tool_chunk["choices"][0]["delta"]["tool_calls"][0]["function"] == {
        "name": "lookup",
        "arguments": '{"q": "hi"}',
    }
    assert final_chunk["choices"][0]["finish_reason"] == "tool_calls"
    assert final_chunk["usage"] == {
        "prompt_tokens": 15,
        "completion_tokens": 9,
        "total_tokens": 24,
        "cache_read_tokens": 3,
    }
    assert final_chunk["_routing"]["provider"] == "claude"


@pytest.mark.asyncio
async def test_vertex_oneshot_message_shares_completion_id_across_text_tool_and_final_chunks():
    """Vertex one-shot message fallback also shares one completion id across every chunk."""
    adapter = _make_vertex_adapter()
    payload = json.dumps(
        {
            "type": "message",
            "content": [
                {"type": "text", "text": "Checking..."},
                {"type": "tool_use", "id": "toolu_v2", "name": "lookup", "input": {"q": "x"}},
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 12, "output_tokens": 8},
        }
    )

    async def mock_stream(*args, **kwargs):
        yield payload

    adapter.http.stream_post = mock_stream
    chunks = [c async for c in adapter.stream_chat_completion([{"role": "user", "content": "Hi"}])]

    assert chunks[-1] == "data: [DONE]\n\n"
    payloads = [c for c in chunks[:-1] if isinstance(c, dict)]
    assert len(payloads) == 3
    text_chunk, _tool_chunk, final_chunk = payloads
    assert text_chunk["id"].startswith("chatcmpl-")
    assert {c["id"] for c in payloads} == {text_chunk["id"]}
    assert final_chunk["choices"][0]["finish_reason"] == "tool_calls"
    assert final_chunk["_routing"]["provider"] == "claude"
