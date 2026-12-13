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

import pytest

from serving.adapters import anthropic as anthropic_mod
from serving.adapters.anthropic import AnthropicAdapter
from serving.adapters.base import ModelConfig
from serving.http import AsyncHTTPClient, UpstreamPayloadTooLarge
from serving.servers.sse import SSEParser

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
