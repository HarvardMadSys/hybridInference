"""``STREAM_IDLE_TIMEOUT_SECONDS`` on the adapters that translate another API's stream.

``test_openai_compat_stream_idle.py`` covers the clock itself. Here a local
server goes silent with the socket open, as a wedged upstream does, and the
Anthropic, Claude and Gemini chat streams must notice.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from aiohttp import web

from serving.adapters.anthropic import AnthropicAdapter
from serving.adapters.base import ModelConfig
from serving.adapters.claude import ClaudeAdapter
from serving.adapters.gemini import GeminiAdapter
from serving.adapters.upstream_limiter import UpstreamSlot
from serving.exceptions import UpstreamStreamIdleError
from serving.http import AsyncHTTPClient

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_PING = {"type": "ping"}
_CLAUDE_OPEN = [
    {"type": "message_start", "message": {"usage": {"input_tokens": 3}}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hel"}},
]
_CLAUDE_REST = [
    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "lo"}},
    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}},
    {"type": "message_stop"},
]


def _gemini(text: str, **extra: Any) -> dict[str, Any]:
    return {"candidates": [{"content": {"parts": [{"text": text}]}, **extra}]}


ADAPTERS = [
    pytest.param(AnthropicAdapter, _CLAUDE_OPEN, _CLAUDE_REST, id="anthropic"),
    pytest.param(ClaudeAdapter, _CLAUDE_OPEN, _CLAUDE_REST, id="claude"),
    pytest.param(
        GeminiAdapter, [_gemini("Hel")], [_gemini("lo", finishReason="STOP")], id="gemini"
    ),
]


class _Upstream:
    """Streams ``opening``, then ``rest`` once ``resume`` is set."""

    def __init__(self) -> None:
        self.url = ""
        self.prefill_s = 0.0
        self.opening: list[dict[str, Any]] = []
        self.rest: list[dict[str, Any]] = []
        self.resume = asyncio.Event()

    async def handle(self, request: web.Request) -> web.StreamResponse:
        await request.read()
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        await asyncio.sleep(self.prefill_s)
        for events in (self.opening, self.rest):
            await resp.write(b"".join(f"data: {json.dumps(e)}\n\n".encode() for e in events))
            await self.resume.wait()
        return resp


@pytest.fixture
async def upstream(monkeypatch):
    server = _Upstream()
    app = web.Application()
    app.router.add_post("/{path:.*}", server.handle)
    runner = web.AppRunner(app, shutdown_timeout=0.1)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    server.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    client = AsyncHTTPClient()
    monkeypatch.setattr(AsyncHTTPClient, "shared", classmethod(lambda _cls: client))
    yield server
    server.resume.set()
    await client.close()
    await runner.cleanup()


async def _stream(cls: Any, upstream: _Upstream, seen: list[str]) -> None:
    """Append the stream's text to *seen*; bounded, so an unnoticed stall fails the test."""
    config = ModelConfig(
        id="m", name="m", provider="p", base_url=upstream.url, api_key="k", max_output_length=100
    )
    async with asyncio.timeout(10):
        async for chunk in cls(config).stream_chat_completion([{"role": "user", "content": "hi"}]):
            if chunk.strip() == "data: [DONE]":
                continue
            text = json.loads(chunk[6:])["choices"][0]["delta"].get("content")
            if text:
                seen.append(text)
                if upstream.rest:
                    upstream.resume.set()


@pytest.mark.parametrize(("cls", "opening", "rest"), ADAPTERS)
async def test_a_stalled_stream_fails_and_gives_its_slot_back(
    upstream, monkeypatch, cls, opening, rest
):
    monkeypatch.setenv("STREAM_IDLE_TIMEOUT_SECONDS", "0.2")
    released: list[int | None] = []
    release = UpstreamSlot.release

    def _record(self, *, status_code=None):
        released.append(status_code)
        release(self, status_code=status_code)

    monkeypatch.setattr(UpstreamSlot, "release", _record)
    upstream.opening = opening
    seen: list[str] = []

    with pytest.raises(UpstreamStreamIdleError) as caught:
        await _stream(cls, upstream, seen)

    assert seen == ["Hel"]
    assert caught.value.frames == len(opening)
    # What openai_compat reports for a stall: a failure without an HTTP
    # status. Only a slot's first release counts.
    assert released[0] == 0


@pytest.mark.parametrize("cls", [AnthropicAdapter, ClaudeAdapter])
async def test_a_ping_restarts_the_clock(upstream, monkeypatch, cls):
    """Counted as frames, so an upstream that is thinking but alive is not cut off."""
    monkeypatch.setenv("STREAM_IDLE_TIMEOUT_SECONDS", "0.2")
    upstream.opening = [*_CLAUDE_OPEN, _PING, _PING]

    with pytest.raises(UpstreamStreamIdleError) as caught:
        await _stream(cls, upstream, [])

    assert caught.value.frames == len(upstream.opening)


@pytest.mark.parametrize(("cls", "opening", "rest"), ADAPTERS)
async def test_prefill_is_not_timed(upstream, monkeypatch, cls, opening, rest):
    monkeypatch.setenv("STREAM_IDLE_TIMEOUT_SECONDS", "0.2")
    upstream.prefill_s = 0.6
    upstream.opening = [*opening, *rest]
    upstream.resume.set()
    seen: list[str] = []

    await _stream(cls, upstream, seen)

    assert seen == ["Hel", "lo"]


@pytest.mark.parametrize(("cls", "opening", "rest"), ADAPTERS)
async def test_zero_turns_the_clock_off(upstream, monkeypatch, cls, opening, rest):
    monkeypatch.setenv("STREAM_IDLE_TIMEOUT_SECONDS", "0")
    upstream.opening, upstream.rest = opening, rest
    seen: list[str] = []

    await _stream(cls, upstream, seen)

    assert seen == ["Hel", "lo"]
