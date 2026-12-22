"""The direct-Anthropic adapter frames its SSE with the shared, capped parser.

Both of its stream loops appended every read to one byte buffer and searched all
of it for the blank line that ends a frame: quadratic in a frame's length, and
unbounded for an upstream that never ends one. They now use ``SSEParser``, as
the shared HTTP client does: linear, failing a frame past its limit, and
framing CRLF streams too.

The time bounds are generous -- the parser needs milliseconds -- and the old
loops overshoot them several times over.
"""

from __future__ import annotations

import json

import pytest

from serving.adapters import anthropic as anthropic_mod
from serving.adapters.anthropic import AnthropicAdapter
from serving.adapters.base import ModelConfig
from serving.http import AsyncHTTPClient, UpstreamPayloadTooLarge
from serving.servers.sse import SSEMessage, SSEParser

pytestmark = pytest.mark.unit

READ = 1024


def _cfg() -> ModelConfig:
    return ModelConfig(
        id="claude-x",
        name="Claude X",
        provider="anthropic",
        base_url="https://api.anthropic.com",
        provider_model_id="claude-x",
        api_keys=["sk-ant-test"],
    )


def _serve(monkeypatch, body: bytes, read: int = READ) -> None:
    class _FakeContent:
        async def iter_any(self):
            for start in range(0, len(body), read):
                yield body[start : start + read]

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


async def _translated(adapter: AnthropicAdapter) -> list[str]:
    return [
        chunk if isinstance(chunk, str) else chunk.decode()
        async for chunk in adapter.stream_chat_completion([{"role": "user", "content": "hi"}])
    ]


async def _passthrough(adapter: AnthropicAdapter, usage: dict) -> bytes:
    chunks = [
        chunk
        async for chunk in adapter.stream_messages(
            {"model": "claude-x", "messages": [{"role": "user", "content": "hi"}]},
            request_id="r",
            usage_sink=usage,
        )
    ]
    return b"".join(chunks)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["translated", "passthrough"])
async def test_a_frame_that_never_ends_fails_the_stream(monkeypatch, path):
    """Past the parser's limit the stream fails, as on the shared client, instead of growing."""
    monkeypatch.setattr(anthropic_mod, "SSEParser", lambda: SSEParser(max_frame_chars=64 * 1024))
    _serve(monkeypatch, b"data: " + b"z" * (256 * 1024))
    adapter = AnthropicAdapter(_cfg())

    with pytest.raises(UpstreamPayloadTooLarge):
        if path == "translated":
            await _translated(adapter)
        else:
            await _passthrough(adapter, {})


@pytest.mark.asyncio
async def test_passthrough_usage_extraction_skips_json_decode_on_content_deltas(monkeypatch):
    """Usage counting on passthrough must skip non-usage events instead of decoding every delta."""
    delta_count = 1024
    body = (
        b"event: message_start\n"
        b'data: {"type":"message_start","message":{"id":"msg_1","model":"claude-x",'
        b'"role":"assistant","content":[],"usage":{"input_tokens":42,'
        b'"cache_creation_input_tokens":3,"cache_read_input_tokens":7}}}\n\n'
        b"event: content_block_start\n"
        b'data: {"type":"content_block_start","index":0,'
        b'"content_block":{"type":"text","text":""}}\n\n'
        b": keepalive\n\n"
        + (
            b"event: content_block_delta\n"
            b'data: {"type":"content_block_delta","index":0,'
            b'"delta":{"type":"text_delta","text":"a"}}\n\n'
        )
        * delta_count
        + b"event: content_block_stop\n"
        b'data: {"type":"content_block_stop","index":0}\n\n'
        b"event: message_delta\n"
        b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
        b'"usage":{"output_tokens":99}}\n\n'
        b"event: message_stop\n"
        b'data: {"type":"message_stop"}\n\n'
    )
    _serve(monkeypatch, body, read=4096)

    decode_calls = 0
    real_loads = json.loads

    def _counting_loads(s, *args, **kwargs):
        nonlocal decode_calls
        decode_calls += 1
        return real_loads(s, *args, **kwargs)

    monkeypatch.setattr(anthropic_mod.json, "loads", _counting_loads)

    usage: dict[str, int] = {}
    relayed = await _passthrough(AnthropicAdapter(_cfg()), usage)

    assert relayed == body
    assert usage == {
        "input_tokens": 42,
        "output_tokens": 99,
        "cache_creation_input_tokens": 3,
        "cache_read_input_tokens": 7,
    }
    # At most message_start + content_block_start + first delta (first-token check) + message_delta.
    assert decode_calls <= 6


def test_count_usage_handles_unlabeled_and_malformed_events(monkeypatch):
    """Events without ``event:`` labels still extract usage; malformed payloads never raise."""
    usage = {"input_tokens": 0, "output_tokens": 0}

    # Unlabeled message_start and message_delta still populate usage.
    anthropic_mod._count_usage(
        SSEMessage(
            event=None,
            data='{"type":"message_start","message":{"usage":{"input_tokens":15,"cache_read_input_tokens":4}}}',
        ),
        usage,
    )
    anthropic_mod._count_usage(
        SSEMessage(
            event=None,
            data='{"type":"message_delta","usage":{"output_tokens":23,"cache_creation_input_tokens":2}}',
        ),
        usage,
    )
    assert usage == {
        "input_tokens": 15,
        "output_tokens": 23,
        "cache_read_input_tokens": 4,
        "cache_creation_input_tokens": 2,
    }

    # Unlabeled content_block_delta skips json.loads entirely.
    decode_calls = 0
    real_loads = json.loads

    def _counting_loads(s, *args, **kwargs):
        nonlocal decode_calls
        decode_calls += 1
        return real_loads(s, *args, **kwargs)

    monkeypatch.setattr(anthropic_mod.json, "loads", _counting_loads)
    anthropic_mod._count_usage(
        SSEMessage(
            event=None,
            data='{"type":"content_block_delta","delta":{"type":"text_delta","text":"hi"}}',
        ),
        usage,
    )
    assert decode_calls == 0

    # Malformed payloads never raise or corrupt previously captured counts.
    anthropic_mod._count_usage(SSEMessage(event="message_delta", data="{bad json"), usage)
    anthropic_mod._count_usage(
        SSEMessage(
            event="message_delta", data='{"type":"message_delta","usage":{"output_tokens":"nan"}}'
        ),
        usage,
    )
    anthropic_mod._count_usage(
        SSEMessage(event="message_start", data='{"type":"message_start","message":"not-a-dict"}'),
        usage,
    )
    # OverflowError (1e309), ValueError (5,000-digit int), and RecursionError must stay isolated.
    anthropic_mod._count_usage(
        SSEMessage(
            event="message_delta", data='{"type":"message_delta","usage":{"output_tokens":1e309}}'
        ),
        usage,
    )
    anthropic_mod._count_usage(
        SSEMessage(
            event="message_delta",
            data='{"type":"message_delta","usage":{"output_tokens":' + ("9" * 5000) + "}}",
        ),
        usage,
    )
    anthropic_mod._count_usage(
        SSEMessage(event="message_delta", data=("[" * 15000) + ("]" * 15000)),
        usage,
    )
    assert usage == {
        "input_tokens": 15,
        "output_tokens": 23,
        "cache_read_input_tokens": 4,
        "cache_creation_input_tokens": 2,
    }


@pytest.mark.asyncio
async def test_count_usage_handles_custom_default_unicode_escape_and_multiline_json(
    monkeypatch,
):
    """Custom ``event:`` labels, default ``message``, unicode escapes, and multiline JSON work."""
    body = (
        b"event: message\n"
        b'data: {"type":"message_start","message":{"usage":{"input_tokens":11}}}\n\n'
        b"event: completion\n"
        b'data: {"type":"message_delta","usage":{"output_tokens":7}}\n\n'
        b'data: {"type":"message\\u005fdelta","usage":{"output_tokens":13}}\n\n'
        b"event: message_delta\n"
        b'data: {"type":"message_delta",\n'
        b'data: "usage":{"output_tokens":19,"cache_read_input_tokens":5}}\n\n'
    )
    _serve(monkeypatch, body, read=4096)
    usage: dict[str, int] = {}
    relayed = await _passthrough(AnthropicAdapter(_cfg()), usage)

    assert relayed == body
    assert usage == {"input_tokens": 11, "output_tokens": 19, "cache_read_input_tokens": 5}

    # Custom event labels on message_delta alone (without later message_delta) still bill output.
    custom_only = (
        b"event: message_start\n"
        b'data: {"type":"message_start","message":{"usage":{"input_tokens":4}}}\n\n'
        b"event: completion\n"
        b'data: {"type":"message_delta","usage":{"output_tokens":7}}\n\n'
    )
    _serve(monkeypatch, custom_only, read=4096)
    usage_custom: dict[str, int] = {}
    await _passthrough(AnthropicAdapter(_cfg()), usage_custom)
    assert usage_custom == {"input_tokens": 4, "output_tokens": 7}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_usage_json",
    [
        b'{"type":"message_delta","usage":{"output_tokens":1e309}}',
        b'{"type":"message_delta","usage":{"output_tokens":' + (b"9" * 5000) + b"}}",
    ],
    ids=["overflow-float", "oversized-int"],
)
async def test_passthrough_isolates_malformed_usage_numbers(monkeypatch, bad_usage_json):
    """Malformed usage values (OverflowError / int-str-limit ValueError) must not abort a stream."""
    body = (
        b"event: message_start\n"
        b'data: {"type":"message_start","message":{"usage":{"input_tokens":8}}}\n\n'
        b"event: message_delta\ndata: " + bad_usage_json + b"\n\n"
    )
    _serve(monkeypatch, body, read=4096)
    usage: dict[str, int] = {}
    relayed = await _passthrough(AnthropicAdapter(_cfg()), usage)

    assert relayed == body
    assert usage["input_tokens"] == 8
