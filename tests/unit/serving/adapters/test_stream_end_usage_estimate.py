"""The usage estimate an adapter makes when the upstream reports none is bounded.

At the end of every stream whose upstream sent no usage -- and on Gemini's
non-streaming path too -- the adapters tokenized the whole prompt on the event
loop: about 211 ms per 700 KB, and the prompt is the caller's size. They now use
the bounded estimator, which counts a prompt within the inline bound exactly
and samples a longer one.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from serving.adapters.anthropic import AnthropicAdapter
from serving.adapters.base import ModelConfig
from serving.adapters.claude import ClaudeAdapter
from serving.adapters.gemini import GeminiAdapter
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.http import AsyncHTTPClient
from serving.utils import tokens
from serving.utils.tokens import (
    INLINE_ESTIMATE_MAX_CHARS,
    estimate_prompt_tokens,
    estimate_prompt_tokens_bounded,
    estimate_text_tokens,
    tool_and_reasoning_texts,
)

pytestmark = pytest.mark.unit

SMALL = [{"role": "system", "content": "be brief"}, {"role": "user", "content": "hello there"}]
LARGE = [{"role": "user", "content": "lorem ipsum dolor sit amet " * 80_000}]  # ~2 MB


@pytest.fixture
def tokenized(monkeypatch) -> list[int]:
    """The length of every text the tokenizer is asked to count."""
    seen: list[int] = []
    real = tokens._count_with_tiktoken

    def spy(text: str) -> int:
        seen.append(len(text))
        return real(text)

    monkeypatch.setattr(tokens, "_count_with_tiktoken", spy)
    return seen


class _StreamHTTP:
    """An upstream stream that reports no usage."""

    async def stream_post(self, url: str, **_kw: Any):
        chunk = {"choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]}
        yield f"data: {json.dumps(chunk)}"
        yield "data: [DONE]"


async def _openai_stream_usage(messages: list[dict[str, Any]]) -> dict[str, Any]:
    adapter = OpenAICompatAdapter(
        ModelConfig(id="m", name="m", provider="p", base_url="https://api.example/v1", api_key="k")
    )
    adapter.http = _StreamHTTP()
    frames = [frame async for frame in adapter.stream_chat_completion(messages)]
    assert isinstance(frames[-2], dict)
    return frames[-2]["usage"]


@pytest.mark.asyncio
async def test_a_short_prompt_is_still_counted_exactly():
    usage = await _openai_stream_usage(SMALL)

    assert usage["prompt_tokens"] == estimate_prompt_tokens(SMALL)


@pytest.mark.asyncio
async def test_a_long_prompt_is_not_tokenized_whole_at_stream_end(tokenized):
    usage = await _openai_stream_usage(LARGE)

    assert usage["prompt_tokens"] > 0
    # The sample, and the two-character answer: not the 2 MB prompt.
    assert sum(tokenized) <= INLINE_ESTIMATE_MAX_CHARS + 4096


def _gemini(reply: dict[str, Any]) -> GeminiAdapter:
    adapter = GeminiAdapter(
        ModelConfig(id="g", name="g", provider="gemini", base_url="https://mock", api_key="k")
    )
    adapter.http = MagicMock()
    adapter.http.json_post = AsyncMock(return_value=reply)
    return adapter


_NO_USAGE = {"candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}]}


@pytest.mark.asyncio
async def test_gemini_counts_a_short_prompt_exactly_without_usage_metadata():
    response = await _gemini(_NO_USAGE).chat_completion(SMALL)

    assert response["usage"]["prompt_tokens"] == estimate_prompt_tokens(SMALL)


@pytest.mark.asyncio
async def test_gemini_does_not_tokenize_a_long_prompt_whole(tokenized):
    response = await _gemini(_NO_USAGE).chat_completion(LARGE)

    assert response["usage"]["prompt_tokens"] > 0
    assert sum(tokenized) <= INLINE_ESTIMATE_MAX_CHARS + 4096


@pytest.mark.asyncio
async def test_gemini_does_not_tokenize_a_long_prompt_whole_at_stream_end(tokenized):
    adapter = _gemini({})

    async def stream_post(url: str, **_kw: Any):
        yield f"data: {json.dumps(_NO_USAGE)}"

    adapter.http.stream_post = stream_post
    frames = [frame async for frame in adapter.stream_chat_completion(LARGE)]

    assert isinstance(frames[-2], dict)
    usage = frames[-2]["usage"]
    assert usage["prompt_tokens"] > 0
    assert sum(tokenized) <= INLINE_ESTIMATE_MAX_CHARS + 4096


TOOLS = [{"type": "function", "function": {"name": "read", "parameters": {"type": "object"}}}]
AGENT = [
    {"role": "user", "content": "go"},
    {
        "role": "assistant",
        "content": None,
        "reasoning_content": "I should read the file first",
        "tool_calls": [
            {
                "id": "c1",
                "type": "function",
                "function": {"name": "read", "arguments": '{"path": "a long path to a file"}'},
            }
        ],
    },
    {"role": "tool", "tool_call_id": "c1", "content": "the file"},
]
_GEMINI_CALL = {"functionCall": {"name": "read", "args": {"path": "another file"}}}
_GEMINI_CALL_TEXT = 'read{"path": "another file"}'


async def _final_usage(adapter: Any, **params: Any) -> dict[str, Any]:
    frames = [frame async for frame in adapter.stream_chat_completion(AGENT, **params)]
    return next(f["usage"] for f in reversed(frames) if isinstance(f, dict) and f.get("usage"))


def _all_prompt_text(tools: Any) -> int:
    return estimate_prompt_tokens_bounded(
        AGENT, extra_texts=(json.dumps(tools), *tool_and_reasoning_texts(AGENT))
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False], ids=["stream", "chat"])
async def test_an_openai_estimate_counts_calls_reasoning_and_tool_definitions(stream):
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="m",
            name="m",
            provider="p",
            base_url="https://api.example/v1",
            api_key="k",
            supports_tools=True,
        )
    )
    adapter.http = _StreamHTTP()
    adapter.http.json_post = AsyncMock(
        return_value={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}
    )

    if stream:
        usage = await _final_usage(adapter, tools=TOOLS)
    else:
        usage = (await adapter.chat_completion(AGENT, tools=TOOLS))["usage"]

    assert usage["prompt_tokens"] == _all_prompt_text(TOOLS)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False], ids=["stream", "chat"])
async def test_a_gemini_estimate_counts_calls_reasoning_and_tool_definitions(stream):
    reply = {"candidates": [{"content": {"parts": [_GEMINI_CALL]}, "finishReason": "STOP"}]}
    adapter = _gemini(reply)

    async def stream_post(url: str, **_kw: Any):
        yield f"data: {json.dumps(reply)}"

    adapter.http.stream_post = stream_post

    if stream:
        usage = await _final_usage(adapter, tools=TOOLS)
    else:
        usage = (await adapter.chat_completion(AGENT, tools=TOOLS))["usage"]

    assert usage["prompt_tokens"] == _all_prompt_text(TOOLS)
    assert usage["completion_tokens"] == estimate_text_tokens(_GEMINI_CALL_TEXT)


@pytest.mark.asyncio
async def test_a_claude_message_without_usage_counts_calls_and_tool_definitions():
    adapter = ClaudeAdapter(
        ModelConfig(
            id="c",
            name="c",
            provider="claude",
            base_url="https://mock",
            api_key="k",
            supports_tools=True,
        )
    )
    adapter.http = MagicMock()
    sent: dict[str, Any] = {}

    async def stream_post(url: str, **kw: Any):
        sent.update(kw["json"])
        call = {"type": "tool_use", "id": "t", "name": "read", "input": {"path": "another file"}}
        yield json.dumps({"type": "message", "content": [call], "stop_reason": "tool_use"})

    adapter.http.stream_post = stream_post

    usage = await _final_usage(adapter, tools=TOOLS)

    assert usage["prompt_tokens"] == _all_prompt_text(sent["tools"])
    assert usage["completion_tokens"] == estimate_text_tokens(_GEMINI_CALL_TEXT)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["gemini", "vertex"])
@pytest.mark.parametrize(("prompt", "output"), [(12, 0), (0, None), (None, 0)])
async def test_a_streamed_tool_call_estimates_only_missing_counts(provider, prompt, output):
    if provider == "gemini":
        adapter = _gemini({})
        counts = {"promptTokenCount": prompt, "candidatesTokenCount": output}
        reply = {
            "candidates": [{"content": {"parts": [_GEMINI_CALL]}, "finishReason": "STOP"}],
            "usageMetadata": {k: v for k, v in counts.items() if v is not None},
        }
    else:
        adapter = ClaudeAdapter(
            ModelConfig(id="c", name="c", provider="claude", base_url="https://mock", api_key="k")
        )
        adapter.http = MagicMock()
        counts = {"input_tokens": prompt, "output_tokens": output}
        reply = {
            "type": "message",
            "content": [_CLAUDE_BLOCKS[-1]],
            "stop_reason": "tool_use",
            "usage": {k: v for k, v in counts.items() if v is not None},
        }

    async def stream_post(url: str, **_kw: Any):
        yield json.dumps(reply)

    adapter.http.stream_post = stream_post
    usage = await _final_usage(adapter)

    if prompt is None:
        prompt = estimate_prompt_tokens_bounded(AGENT, extra_texts=tool_and_reasoning_texts(AGENT))
    if output is None:
        output = estimate_text_tokens(_GEMINI_CALL_TEXT)
    assert usage == {
        "prompt_tokens": prompt,
        "completion_tokens": output,
        "total_tokens": prompt + output,
    }


_CLAUDE_BLOCKS = [
    {"type": "thinking", "thinking": "I need another file"},
    {"type": "text", "text": "Reading it"},
    {"type": "tool_use", "id": "t", "name": "read", "input": {"path": "another file"}},
]
_CLAUDE_OUTPUT = "I need another fileReading it" + _GEMINI_CALL_TEXT


def _claude_events(usage: dict[str, Any]) -> list[dict[str, Any]]:
    """The stream that ``_CLAUDE_BLOCKS`` is the whole of; *usage* goes into each count event."""
    thinking, text, call = _CLAUDE_BLOCKS
    parts = [
        ({"type": "thinking"}, {"type": "thinking_delta", "thinking": thinking["thinking"]}),
        ({"type": "text"}, {"type": "text_delta", "text": text["text"]}),
        (
            {"type": "tool_use", "id": "t", "name": "read"},
            {"type": "input_json_delta", "partial_json": json.dumps(call["input"])},
        ),
    ]
    events: list[dict[str, Any]] = [{"type": "message_start", "message": {**usage}}]
    for index, (block, delta) in enumerate(parts):
        events += [
            {"type": "content_block_start", "index": index, "content_block": block},
            {"type": "content_block_delta", "index": index, "delta": delta},
            {"type": "content_block_stop", "index": index},
        ]
    return [
        *events,
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, **usage},
        {"type": "message_stop"},
    ]


@pytest.fixture(params=[ClaudeAdapter, AnthropicAdapter])
async def claude_usage(request, monkeypatch):
    """Serve *usage* with a Claude answer, and return what the adapter bills and sent."""
    client = AsyncHTTPClient()
    monkeypatch.setattr(AsyncHTTPClient, "_shared", client)
    sent: dict[str, Any] = {}
    reported: dict[str, Any] = {}

    async def handle(http_request: web.Request) -> web.StreamResponse:
        sent.update(await http_request.json())
        if not (sent.get("stream") or http_request.path.endswith("streamRawPredict")):
            return web.json_response(
                {"content": _CLAUDE_BLOCKS, "stop_reason": "tool_use", **reported}
            )
        body = "".join(f"data: {json.dumps(e)}\n\n" for e in _claude_events(reported))
        return web.Response(text=body, content_type="text/event-stream")

    app = web.Application()
    app.router.add_route("POST", "/{tail:.*}", handle)
    server = TestServer(app)
    await server.start_server()
    adapter = request.param(
        ModelConfig(
            id="c",
            name="c",
            provider="claude",
            base_url=str(server.make_url("")).rstrip("/"),
            api_key="k",
            supports_tools=True,
        )
    )
    adapter.http = client

    async def ask(usage: dict[str, Any], *, stream: bool) -> tuple[dict[str, Any], dict[str, Any]]:
        reported.update(usage)
        if stream:
            return await _final_usage(adapter, tools=TOOLS), sent
        return (await adapter.chat_completion(AGENT, tools=TOOLS))["usage"], sent

    yield ask
    await client.close()
    await server.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False], ids=["stream", "chat"])
@pytest.mark.parametrize("usage", [{}, {"usage": None}, {"usage": {}}])
async def test_a_claude_answer_without_usage_is_estimated(claude_usage, usage, stream):
    billed, sent = await claude_usage(usage, stream=stream)

    completion = estimate_text_tokens(_CLAUDE_OUTPUT)
    prompt = _all_prompt_text(sent["tools"])
    assert billed == {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False], ids=["stream", "chat"])
async def test_a_claude_answer_that_reports_zero_is_billed_zero(claude_usage, stream):
    zero = {"usage": {"input_tokens": 0, "output_tokens": 0}}

    billed, _ = await claude_usage(zero, stream=stream)

    assert billed["total_tokens"] == 0
