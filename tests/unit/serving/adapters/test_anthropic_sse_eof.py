"""Anthropic SSE bodies whose last event is not followed by a blank line.

Both of the adapter's frame loops accumulate bytes and only parse a frame on the
``\\n\\n`` delimiter, so an upstream that closes the body straight after its last
event left that event unparsed. That last event is ``message_delta`` /
``message_stop`` -- where the output-token count and the stop reason live -- so
the loss was silent and showed up as under-reported usage (and cost) rather than
an error.
"""

from __future__ import annotations

import pytest

from serving.adapters.anthropic import AnthropicAdapter
from serving.adapters.base import ModelConfig
from serving.http import AsyncHTTPClient

_HEAD = (
    b"event: message_start\n"
    b'data: {"type":"message_start","message":{"id":"msg_z","model":"claude-opus-4-7",'
    b'"role":"assistant","content":[],"usage":{"input_tokens":11,"output_tokens":0}}}\n\n'
    b"event: content_block_delta\n"
    b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}\n\n'
)
# The final event, deliberately missing SSE's terminating blank line.
_UNTERMINATED_TAIL = (
    b"event: message_delta\n"
    b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
    b'"usage":{"output_tokens":9}}\n'
)


def _cfg() -> ModelConfig:
    return ModelConfig(
        id="claude-opus-4.7",
        name="Claude Opus 4.7",
        provider="anthropic",
        base_url="https://api.anthropic.com",
        provider_model_id="claude-opus-4-7",
        api_keys=["sk-ant-test"],
    )


def _serve(monkeypatch, body: bytes) -> None:
    class _FakeContent:
        async def iter_any(self):
            yield body

    class _FakeResp:
        status = 200
        content = _FakeContent()

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

    class _FakeSession:
        def post(self, *_a, **_k):
            return _FakeResp()

    async def fake_ensure_session(self):
        return _FakeSession()

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", fake_ensure_session)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_openai_translation_counts_an_unterminated_final_event(monkeypatch):
    """``message_delta``'s output tokens and stop reason survive the body end."""
    _serve(monkeypatch, _HEAD + _UNTERMINATED_TAIL)

    chunks = [
        c
        async for c in AnthropicAdapter(_cfg()).stream_chat_completion(
            messages=[{"role": "user", "content": "hi"}], max_tokens=64, stream=True
        )
    ]

    payloads = [c for c in chunks if isinstance(c, dict)]
    final = payloads[-1]
    assert final["usage"]["completion_tokens"] == 9
    assert final["choices"][0]["finish_reason"] == "stop"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_identity_passthrough_counts_an_unterminated_final_event(monkeypatch):
    """Usage is sniffed from the trailing event, and the wire is untouched."""
    body = _HEAD + _UNTERMINATED_TAIL
    _serve(monkeypatch, body)

    adapter = AnthropicAdapter(_cfg())
    out = b""
    usage: dict[str, int] = {}
    async for chunk in adapter.stream_messages(
        {
            "model": "claude-opus-4.7",
            "max_tokens": 100,
            "stream": True,
            "messages": [{"role": "user", "content": "hi"}],
        },
        request_id="req_eof",
        usage_sink=usage,
    ):
        out += chunk

    # The client gets exactly what the upstream sent -- completing the frame is
    # our accounting's business, not something we synthesize onto the wire.
    assert out == body
    assert usage["output_tokens"] == 9
    assert usage["input_tokens"] == 11


@pytest.mark.unit
@pytest.mark.asyncio
async def test_stream_chat_completion_shares_completion_id_across_text_tool_and_final_chunks(
    monkeypatch,
):
    """Real AnthropicAdapter streams share one completion id across text, tool, and final chunks."""
    body = (
        _HEAD + b"event: content_block_start\n"
        b'data: {"type":"content_block_start","index":1,"content_block":'
        b'{"type":"tool_use","id":"toolu_1","name":"lookup"}}\n\n'
        b"event: content_block_delta\n"
        b'data: {"type":"content_block_delta","index":1,"delta":'
        b'{"type":"input_json_delta","partial_json":"{\\"q\\":\\"hi\\"}"}}\n\n'
        b"event: content_block_stop\n"
        b'data: {"type":"content_block_stop","index":1}\n\n'
        b"event: message_delta\n"
        b'data: {"type":"message_delta","delta":{"stop_reason":"tool_use"},'
        b'"usage":{"output_tokens":14}}\n\n'
        b"event: message_stop\n"
        b'data: {"type":"message_stop"}\n\n'
    )
    _serve(monkeypatch, body)

    chunks = [
        c
        async for c in AnthropicAdapter(_cfg()).stream_chat_completion(
            messages=[{"role": "user", "content": "hi"}], max_tokens=64, stream=True
        )
    ]

    assert chunks[-1] == "data: [DONE]\n\n"
    payloads = [c for c in chunks[:-1] if isinstance(c, dict)]
    assert len(payloads) == 3
    text_chunk, tool_chunk, final_chunk = payloads
    assert text_chunk["id"].startswith("chatcmpl-")
    assert {c["id"] for c in payloads} == {text_chunk["id"]}
    assert text_chunk["choices"][0]["delta"]["content"] == "hi"
    assert tool_chunk["choices"][0]["delta"]["tool_calls"][0]["function"] == {
        "name": "lookup",
        "arguments": '{"q":"hi"}',
    }
    assert final_chunk["choices"][0]["finish_reason"] == "tool_calls"
    assert final_chunk["usage"] == {
        "prompt_tokens": 11,
        "completion_tokens": 14,
        "total_tokens": 25,
    }
    assert "_routing" not in final_chunk
