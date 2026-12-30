"""What the Claude (Vertex) and Anthropic adapters send, and what they make of the reply.

Both adapters build a Messages-API request from OpenAI-shaped parameters on
four paths (chat and stream for each). Only the bare minimum of that had a
test: nothing showed that ``stop`` becomes ``stop_sequences``, that a system
parameter wins over system messages, that ``top_k`` is passed only to a model
that declares it, or that tools are withheld from a model without tool
support. Each path here talks to a real local HTTP server, so the request is
the one that actually goes over the wire.
"""

from __future__ import annotations

import json
from typing import Any

import aiohttp
import pytest
from aiohttp import web

from serving.adapters.anthropic import AnthropicAdapter
from serving.adapters.base import ModelConfig
from serving.adapters.claude import ClaudeAdapter
from serving.adapters.dispatch_watch import DispatchRecord
from serving.http import AsyncHTTPClient
from serving.utils import context as req_ctx
from serving.utils.tokens import (
    INLINE_ESTIMATE_MAX_CHARS,
    estimate_prompt_tokens_bounded,
    estimate_text_tokens,
)

pytestmark = pytest.mark.asyncio


class Upstream:
    """A local Messages-API stand-in that records every request it gets."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.reply: Any = {}
        self.status = 200
        self.sse: list[dict[str, Any] | str] | None = None

    async def handle(self, request: web.Request) -> web.StreamResponse:
        self.requests.append(
            {"path": request.path, "headers": dict(request.headers), "json": await request.json()}
        )
        if self.status >= 400:
            return web.Response(status=self.status, text=json.dumps(self.reply))
        if self.sse is not None:
            body = "".join(
                f"data: {event}\n\n"
                if isinstance(event, str)
                else f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"
                for event in self.sse
            )
            return web.Response(text=body, content_type="text/event-stream")
        return web.json_response(self.reply)

    @property
    def sent(self) -> dict[str, Any]:
        [request] = self.requests
        return request["json"]


@pytest.fixture
async def upstream(monkeypatch):
    # The shared client keeps one session for the process; give each test its
    # own, bound to this test's event loop.
    client = AsyncHTTPClient()
    monkeypatch.setattr(AsyncHTTPClient, "_shared", client)
    server = Upstream()
    app = web.Application()
    app.router.add_route("POST", "/{tail:.*}", server.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    server.base_url = f"http://127.0.0.1:{port}"
    try:
        yield server
    finally:
        await client.close()
        await runner.cleanup()


def _config(kind: str, base_url: str, **overrides: Any) -> ModelConfig:
    fields: dict[str, Any] = {
        "id": "claude-test",
        "name": "Claude Test",
        "provider": kind,
        "base_url": base_url,
        "api_key": "test-upstream-credential",
        "max_output_length": 1024,
        "supports_tools": True,
        "supported_params": ["temperature", "top_p", "top_k", "stop", "tools", "tool_choice"],
    }
    if kind == "anthropic":
        fields["provider_model_id"] = "claude-test-20990101"
    fields.update(overrides)
    return ModelConfig(**fields)


def _adapter(kind: str, upstream: Upstream, **overrides: Any):
    cls = ClaudeAdapter if kind == "claude" else AnthropicAdapter
    return cls(_config(kind, upstream.base_url, **overrides))


def _message_reply(**overrides: Any) -> dict[str, Any]:
    reply = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "content": [{"type": "text", "text": "ok"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 3, "output_tokens": 1},
    }
    reply.update(overrides)
    return reply


def _text_events(text: str = "ok") -> list[dict[str, Any]]:
    return [
        {"type": "message_start", "message": {"usage": {"input_tokens": 3, "output_tokens": 0}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 1},
        },
        {"type": "message_stop"},
    ]


async def _send(kind: str, mode: str, upstream: Upstream, messages, adapter=None, **params):
    """Run one request on ``mode`` ("chat" or "stream") and return what came back."""
    adapter = adapter or _adapter(kind, upstream)
    if mode == "chat":
        upstream.reply = _message_reply()
        return await adapter.chat_completion(messages, **params)
    upstream.sse = _text_events()
    return [chunk async for chunk in adapter.stream_chat_completion(messages, **params)]


PATHS = [
    pytest.param("claude", "chat", id="claude-chat"),
    pytest.param("claude", "stream", id="claude-stream"),
    pytest.param("anthropic", "chat", id="anthropic-chat"),
    pytest.param("anthropic", "stream", id="anthropic-stream"),
]

USER = [{"role": "user", "content": "hi"}]
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "weather",
            "description": "look it up",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
        },
    }
]


# --- the request ---------------------------------------------------------------------


@pytest.mark.parametrize(("kind", "mode"), PATHS)
async def test_sampling_parameters_reach_the_upstream_clamped(upstream, kind, mode):
    await _send(
        kind, mode, upstream, USER, max_tokens=99_999, temperature=3.5, top_p=1.5, stop=["END"]
    )

    sent = upstream.sent
    assert sent["max_tokens"] == 1024  # the model's output limit
    assert sent["temperature"] == 2.0
    assert sent["top_p"] == 1.0
    assert sent["stop_sequences"] == ["END"]  # Claude's name for ``stop``
    assert "stop" not in sent


@pytest.mark.parametrize(("kind", "mode"), PATHS)
async def test_a_bare_stop_string_is_sent_as_a_list(upstream, kind, mode):
    """OpenAI's ``stop`` may be a string; Anthropic refuses a ``stop_sequences`` that is one."""
    await _send(kind, mode, upstream, USER, stop="END")

    assert upstream.sent["stop_sequences"] == ["END"]


@pytest.mark.parametrize(("kind", "mode"), PATHS)
async def test_system_messages_become_the_system_prompt(upstream, kind, mode):
    await _send(
        kind,
        mode,
        upstream,
        [
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": "hi"},
            {"role": "system", "content": "no emoji"},
        ],
    )

    assert upstream.sent["system"] == "be brief\n\nno emoji"
    assert [m["role"] for m in upstream.sent["messages"]] == ["user"]


@pytest.mark.parametrize(("kind", "mode"), PATHS)
async def test_a_system_parameter_wins_over_system_messages(upstream, kind, mode):
    await _send(
        kind,
        mode,
        upstream,
        [{"role": "system", "content": "from messages"}, {"role": "user", "content": "hi"}],
        system="from the parameter",
    )

    assert upstream.sent["system"] == "from the parameter"


@pytest.mark.parametrize(("kind", "mode"), PATHS)
async def test_top_k_is_passed_only_to_a_model_that_declares_it(upstream, kind, mode):
    await _send(kind, mode, upstream, USER, top_k=40)
    declared = upstream.requests.pop()["json"]

    undeclared_adapter = _adapter(kind, upstream, supported_params=["temperature"])
    await _send(kind, mode, upstream, USER, adapter=undeclared_adapter, top_k=40)

    assert declared["top_k"] == 40
    assert "top_k" not in upstream.sent


@pytest.mark.parametrize(("kind", "mode"), PATHS)
async def test_tools_and_tool_choice_are_converted(upstream, kind, mode):
    await _send(
        kind,
        mode,
        upstream,
        USER,
        tools=TOOLS,
        tool_choice={"type": "function", "function": {"name": "weather"}},
    )

    sent = upstream.sent
    assert sent["tools"] == [
        {
            "name": "weather",
            "description": "look it up",
            "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}},
        }
    ]
    assert sent["tool_choice"] == {"type": "tool", "name": "weather"}


@pytest.mark.parametrize("mode", ["chat", "stream"])
async def test_vertex_none_with_tool_history_preserves_tools_and_history(upstream, mode):
    messages = [
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "weather", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call-1", "content": "sunny"},
        {"role": "user", "content": "Now answer."},
    ]

    await _send("claude", mode, upstream, messages, tools=TOOLS, tool_choice="none")

    sent = upstream.sent
    assert sent["tool_choice"] == {"type": "none"}
    assert sent["tools"][0]["name"] == "weather"
    assert sent["messages"][0]["content"][0]["type"] == "tool_use"
    assert sent["messages"][1]["content"][0]["type"] == "tool_result"


@pytest.mark.parametrize(
    ("choice", "sent"),
    [
        pytest.param(None, {"type": "auto", "disable_parallel_tool_use": True}, id="omitted"),
        pytest.param("required", {"type": "any", "disable_parallel_tool_use": True}, id="required"),
        pytest.param(
            {"type": "function", "function": {"name": "weather"}},
            {"type": "tool", "name": "weather", "disable_parallel_tool_use": True},
            id="function",
        ),
        # Anthropic's "none" has no such field.
        pytest.param("none", {"type": "none"}, id="none"),
    ],
)
@pytest.mark.parametrize(("kind", "mode"), PATHS)
async def test_parallel_tool_calls_false_disables_parallel_tool_use(
    upstream, kind, mode, choice, sent
):
    await _send(
        kind, mode, upstream, USER, tools=TOOLS, tool_choice=choice, parallel_tool_calls=False
    )

    assert upstream.sent["tool_choice"] == sent


@pytest.mark.parametrize(
    ("mode", "path"), [("chat", "/v1:rawPredict"), ("stream", "/v1:streamRawPredict")]
)
async def test_claude_vertex_endpoint_and_credentials(upstream, mode, path):
    await _send("claude", mode, upstream, USER)

    [request] = upstream.requests
    assert request["path"] == path
    assert request["headers"]["api-key"] == "test-upstream-credential"
    sent = request["json"]
    assert sent["anthropic_version"] == ClaudeAdapter.ANTHROPIC_VERSION
    assert "model" not in sent  # Vertex names the model in the URL


@pytest.mark.parametrize("mode", ["chat", "stream"])
async def test_anthropic_endpoint_model_and_credentials(upstream, mode):
    await _send("anthropic", mode, upstream, USER)

    [request] = upstream.requests
    assert request["path"] == "/v1/messages"
    headers = {k.lower(): v for k, v in request["headers"].items()}
    assert headers["x-api-key"] == "test-upstream-credential"
    assert headers["anthropic-version"] == AnthropicAdapter.ANTHROPIC_VERSION
    assert request["json"]["model"] == "claude-test-20990101"  # the provider's own id
    assert request["json"].get("stream", False) is (mode == "stream")


# --- usage --------------------------------------------------------------------------------


def _late_usage_events() -> list[dict[str, Any]]:
    """A stream whose prompt counts are known only when it ends."""
    events = _text_events()
    events[0]["message"]["usage"] = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_input_tokens": None,
    }
    events[-2]["usage"] = {"input_tokens": 1200, "output_tokens": 7, "cache_read_input_tokens": 300}
    return events


@pytest.mark.parametrize("kind", ["claude", "anthropic"])
async def test_a_chat_stream_counts_input_reported_at_its_end(upstream, kind):
    upstream.sse = _late_usage_events()

    chunks = [c async for c in _adapter(kind, upstream).stream_chat_completion(USER)]

    assert _data_chunks(chunks)[-1]["usage"] == {
        "prompt_tokens": 1500,
        "completion_tokens": 7,
        "total_tokens": 1507,
        "cache_read_tokens": 300,
    }


async def _reported(kind: str, upstream: Upstream) -> list[dict[str, Any] | None]:
    """What a chat stream has reported at its first text and at its end, and the usage it sends."""
    record = DispatchRecord()
    with req_ctx.push(**{req_ctx.UPSTREAM_DISPATCH_RECORD: record}):
        stream = _adapter(kind, upstream).stream_chat_completion(USER)
        await anext(stream)
        at_first = record.reported_usage
        rest = [chunk async for chunk in stream]
    return [at_first, record.reported_usage, _data_chunks(rest)[-1]["usage"]]


@pytest.mark.parametrize("kind", ["claude", "anthropic"])
async def test_a_chat_stream_reports_its_counts_as_it_reads_them(upstream, kind):
    """For billing one that is cut off: its prompt from the start, its output from the end."""
    events = _text_events()
    events[0]["message"]["usage"] = {
        "input_tokens": 1200,
        "cache_read_input_tokens": 30_000,
        "cache_creation_input_tokens": 5_000,
        "output_tokens": 1,  # a placeholder
    }
    events[-2]["usage"] = {"output_tokens": 7}
    upstream.sse = events

    prompt = {"prompt_tokens": 36_200, "cache_read_tokens": 30_000, "cache_write_tokens": 5_000}
    whole = {**prompt, "completion_tokens": 7, "total_tokens": 36_207}
    assert await _reported(kind, upstream) == [prompt, whole, whole]


@pytest.mark.parametrize("kind", ["claude", "anthropic"])
@pytest.mark.parametrize("placeholder", [None, 0, 1])
async def test_a_prompt_only_stream_counts_thinking_and_tool_output(upstream, kind, placeholder):
    thinking = "I should check the forecast."
    args = '{"city":"Rome"}'
    start, *tool, end, stop = _tool_events("tool_use", args)
    usage = {"input_tokens": 10, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 20}
    if placeholder is not None:
        usage["output_tokens"] = placeholder
    start["message"]["usage"] = usage
    del end["usage"]
    upstream.sse = [
        start,
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking"}},
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": thinking},
        },
        {"type": "content_block_stop", "index": 0},
        *({**event, "index": 1} for event in tool),
        end,
        stop,
    ]

    first, last, sent = await _reported(kind, upstream)

    prompt = {"prompt_tokens": 130, "cache_read_tokens": 100, "cache_write_tokens": 20}
    assert first == last == prompt  # No estimate passed off as an upstream measurement.
    output = estimate_text_tokens(thinking + "weather" + args)
    assert sent == {**prompt, "completion_tokens": output, "total_tokens": 130 + output}


@pytest.mark.parametrize("kind", ["claude", "anthropic"])
@pytest.mark.parametrize("output", [0, 7])
async def test_an_output_only_stream_estimates_the_prompt_with_tools(upstream, kind, output):
    events = _text_events()
    del events[0]["message"]["usage"]
    events[-2]["usage"] = {"output_tokens": output}
    upstream.sse = events

    chunks = [c async for c in _adapter(kind, upstream).stream_chat_completion(USER, tools=TOOLS)]

    prompt = estimate_prompt_tokens_bounded(USER, extra_texts=(json.dumps(upstream.sent["tools"]),))
    assert _data_chunks(chunks)[-1]["usage"] == {
        "prompt_tokens": prompt,
        "completion_tokens": output,
        "total_tokens": prompt + output,
    }


@pytest.mark.parametrize("kind", ["claude", "anthropic"])
async def test_a_final_zero_replaces_the_opening_output_placeholder(upstream, kind):
    events = _text_events()
    events[0]["message"]["usage"]["output_tokens"] = 1
    events[-2]["usage"] = {"output_tokens": 0}
    upstream.sse = events

    first, last, sent = await _reported(kind, upstream)

    assert first == {"prompt_tokens": 3}
    assert last == sent == {"prompt_tokens": 3, "completion_tokens": 0, "total_tokens": 3}


@pytest.mark.parametrize("reported", [None, 7])
async def test_a_long_stream_counts_in_bounded_pieces_until_usage_arrives(
    upstream, monkeypatch, reported
):
    sizes = []

    def count(text):
        sizes.append(len(text))
        return len(text)

    monkeypatch.setattr("serving.adapters.claude_format.estimate_text_tokens", count)
    text = "x" * (INLINE_ESTIMATE_MAX_CHARS + 123)
    events = _text_events(text)
    events[-2]["usage"] = {} if reported is None else {"output_tokens": reported}
    upstream.sse = events
    stream = _adapter("anthropic", upstream).stream_chat_completion(USER)
    await anext(stream)
    counted_before_end = sum(sizes)
    rest = [chunk async for chunk in stream]

    assert counted_before_end >= len(text) - INLINE_ESTIMATE_MAX_CHARS
    assert max(sizes) <= INLINE_ESTIMATE_MAX_CHARS
    expected = len(text) if reported is None else reported
    assert _data_chunks(rest)[-1]["usage"]["completion_tokens"] == expected


@pytest.mark.parametrize("kind", ["claude", "anthropic"])
async def test_a_chat_stream_reports_no_prompt_its_start_did_not_count(upstream, kind):
    upstream.sse = _late_usage_events()

    at_first, at_the_end, sent = await _reported(kind, upstream)

    assert at_first is None
    assert at_the_end == sent


async def test_a_whole_message_sent_as_the_stream_reports_all_its_counts(upstream):
    """As Vertex answers a stream request at times."""
    upstream.reply = _message_reply()

    whole = {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}
    assert (await _reported("claude", upstream))[:2] == [whole, whole]


@pytest.mark.parametrize("late", [True, False], ids=["reported-at-end", "zero-at-end"])
async def test_a_messages_stream_counts_input_reported_at_its_end(upstream, late):
    events = _late_usage_events()
    if not late:
        events[0]["message"]["usage"] = {"input_tokens": 1200, "cache_read_input_tokens": 300}
        events[-2]["usage"] = {
            "input_tokens": 0,
            "output_tokens": 7,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": None,
        }
    upstream.sse = events
    sink: dict[str, Any] = {}

    stream = _adapter("anthropic", upstream).stream_messages(
        {"messages": USER, "max_tokens": 5}, request_id="r", usage_sink=sink
    )
    async for _ in stream:
        pass

    assert sink == {"input_tokens": 1200, "output_tokens": 7, "cache_read_input_tokens": 300}


@pytest.mark.parametrize("kind", ["claude", "anthropic"])
async def test_a_reply_with_null_usage_is_still_an_answer(upstream, kind):
    upstream.reply = _message_reply(usage=None)

    out = await _adapter(kind, upstream).chat_completion(USER)

    assert out["choices"][0]["message"]["content"] == "ok"


@pytest.mark.parametrize("tool", [True, False], ids=["tool", "text"])
async def test_a_whole_vertex_message_finishes_once_and_counts_a_cached_prompt(upstream, tool):
    """Vertex may answer a stream with one whole message; its prompt may be all cached."""
    content = [{"type": "text", "text": "ok"}]
    if tool:
        content.append({"type": "tool_use", "id": "t1", "name": "weather", "input": {}})
    upstream.sse = [
        _message_reply(
            content=content,
            usage={"input_tokens": 0, "output_tokens": 2, "cache_read_input_tokens": 5000},
        )
    ]

    chunks = [c async for c in _adapter("claude", upstream).stream_chat_completion(USER)]

    data = _data_chunks(chunks)
    finishes = [reason for c in data if (reason := c["choices"][0]["finish_reason"])]
    assert finishes == ["tool_calls" if tool else "stop"]
    assert data[-1]["usage"]["prompt_tokens"] == 5000


# --- the reply ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["claude", "anthropic"])
async def test_a_tool_use_reply_becomes_openai_tool_calls(upstream, kind):
    upstream.reply = _message_reply(
        content=[
            {"type": "text", "text": "Checking."},
            {"type": "tool_use", "id": "toolu_1", "name": "weather", "input": {"city": "Rome"}},
        ],
        stop_reason="tool_use",
        usage={
            "input_tokens": 10,
            "output_tokens": 5,
            "cache_read_input_tokens": 100,
            "cache_creation_input_tokens": 20,
        },
    )

    out = await _adapter(kind, upstream).chat_completion(USER)

    choice = out["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"]["content"] == "Checking."
    [call] = choice["message"]["tool_calls"]
    assert (call["id"], call["function"]["name"]) == ("toolu_1", "weather")
    assert json.loads(call["function"]["arguments"]) == {"city": "Rome"}
    usage = out["usage"]
    assert usage["completion_tokens"] == 5
    assert usage["prompt_tokens_details"]["cached_tokens"] == 100


async def test_an_error_event_mid_stream_fails_the_stream(upstream):
    """Anthropic reports a failure inside the stream it already answered 200 for.

    The ``error`` event was skipped as one the handler did not know, and the
    stream ended with ``finish_reason: "stop"``: a cut-off answer passed off as
    complete, nothing for the router to fall back from, and no output billed.
    """
    from serving.adapters.openai_compat import UpstreamStreamError

    start, block, delta = _text_events("Partial ans")[:3]
    upstream.sse = [
        start,
        block,
        delta,
        {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
    ]
    chunks: list[dict[str, Any] | str] = []

    with pytest.raises(UpstreamStreamError, match="Overloaded") as raised:
        async for chunk in _adapter("anthropic", upstream).stream_chat_completion(USER):
            chunks.append(chunk)

    assert raised.value.status == 529
    data = _data_chunks(chunks)
    assert any(
        "Partial ans" in ((c["choices"][0].get("delta") or {}).get("content") or "")
        for c in data
        if c.get("choices")
    )
    assert all(c["choices"][0].get("finish_reason") is None for c in data if c.get("choices"))


async def test_a_vertex_error_body_is_raised_not_returned_as_text(upstream):
    upstream.reply = {"Code": 429, "Error": "quota exhausted"}

    with pytest.raises(RuntimeError, match="quota exhausted"):
        await _adapter("claude", upstream).chat_completion(USER)


async def test_an_anthropic_stream_refused_upfront_raises_with_the_status(upstream):
    upstream.status = 429
    upstream.reply = {"type": "error", "error": {"type": "rate_limit_error", "message": "slow"}}

    with pytest.raises(aiohttp.ClientResponseError) as caught:
        async for _ in _adapter("anthropic", upstream).stream_chat_completion(USER):
            pass

    assert caught.value.status == 429
    assert "rate_limit_error" in caught.value.error_body


@pytest.mark.parametrize("surface", ["chat", "messages"])
async def test_an_anthropic_stream_refused_upfront_is_classified_like_a_reply(upstream, surface):
    """Undecodable media is the caller's fault, whatever status the engine gave it."""
    upstream.status = 500
    upstream.reply = {"error": {"message": "x" * 600 + " cannot identify image file"}}
    adapter = _adapter("anthropic", upstream)
    if surface == "chat":
        stream = adapter.stream_chat_completion(USER)
    else:
        stream = adapter.stream_messages({"messages": USER, "max_tokens": 5}, request_id="r")

    with pytest.raises(aiohttp.ClientResponseError) as caught:
        async for _ in stream:
            pass

    assert caught.value.status == 400
    assert "cannot identify image file" in caught.value.error_body


def _data_chunks(chunks: list[dict[str, Any] | str]) -> list[dict[str, Any]]:
    return [chunk for chunk in chunks if isinstance(chunk, dict)]


async def test_an_anthropic_tool_stream_ends_with_tool_calls_and_cache_usage(upstream):
    upstream.sse = [
        {
            "type": "message_start",
            "message": {
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 0,
                    "cache_read_input_tokens": 100,
                    "cache_creation_input_tokens": 20,
                }
            },
        },
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "tool_use", "id": "toolu_1", "name": "weather", "input": {}},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "input_json_delta", "partial_json": '{"city": "Ro'},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "input_json_delta", "partial_json": 'me"}'},
        },
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "tool_use"},
            "usage": {"output_tokens": 7},
        },
        {"type": "message_stop"},
    ]

    chunks = [c async for c in _adapter("anthropic", upstream).stream_chat_completion(USER)]

    data = _data_chunks(chunks)
    calls = [
        call
        for chunk in data
        for call in (chunk["choices"][0]["delta"].get("tool_calls") or [])
        if chunk.get("choices")
    ]
    assert [(c["id"], c["function"]["name"]) for c in calls] == [("toolu_1", "weather")]
    assert json.loads(calls[0]["function"]["arguments"]) == {"city": "Rome"}
    final = data[-1]
    assert final["choices"][0]["finish_reason"] == "tool_calls"
    # Prompt tokens include the cached ones; the split travels alongside.
    assert final["usage"] == {
        "prompt_tokens": 130,
        "completion_tokens": 7,
        "total_tokens": 137,
        "cache_read_tokens": 100,
        "cache_write_tokens": 20,
    }
    assert isinstance(chunks[-1], str) and chunks[-1].strip() == "data: [DONE]"


def _tool_events(stop_reason: str | None, partial_json: str = "{}") -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 3, "output_tokens": 0}}},
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "tool_use", "id": "toolu_1", "name": "weather", "input": {}},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "input_json_delta", "partial_json": partial_json},
        },
        {"type": "content_block_stop", "index": 0},
    ]
    if stop_reason is not None:
        events.append(
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason},
                "usage": {"output_tokens": 2},
            }
        )
        events.append({"type": "message_stop"})
    return events


@pytest.mark.parametrize(
    ("stop_reason", "finish_reason"),
    [
        ("end_turn", "tool_calls"),
        ("max_tokens", "length"),  # a truncated call must not look complete
    ],
    ids=["end-turn", "max-tokens"],
)
async def test_an_anthropic_stream_with_a_tool_call_says_so(upstream, stop_reason, finish_reason):
    upstream.sse = _tool_events(stop_reason)

    chunks = [c async for c in _adapter("anthropic", upstream).stream_chat_completion(USER)]

    assert _data_chunks(chunks)[-1]["choices"][0]["finish_reason"] == finish_reason


@pytest.mark.parametrize(
    ("stop_reason", "arguments"),
    [("tool_use", "{}"), ("max_tokens", "")],
    ids=["tool-use", "max-tokens"],
)
async def test_a_streamed_call_without_arguments_carries_an_empty_object(
    upstream, stop_reason, arguments
):
    """Such a call streams one empty fragment; ``""`` is not JSON a client can parse."""
    upstream.sse = _tool_events(stop_reason, partial_json="")

    chunks = [c async for c in _adapter("anthropic", upstream).stream_chat_completion(USER)]

    [call] = [
        call
        for chunk in _data_chunks(chunks)
        for call in chunk["choices"][0]["delta"].get("tool_calls") or []
    ]
    assert call["function"] == {"name": "weather", "arguments": arguments}


@pytest.mark.parametrize("kind", ["claude", "anthropic"])
@pytest.mark.parametrize(
    ("events", "relayed"),
    [
        (_text_events()[:1], []),
        (_text_events("Partial ans")[:3], ["Partial ans"]),
        (_tool_events(None), []),
    ],
    ids=["no-output", "text", "tool-call"],
)
async def test_a_stream_that_closes_before_its_answer_ended_fails(upstream, kind, events, relayed):
    """The router falls back from an error, and the client is not told ``stop``."""
    upstream.sse = events
    chunks = []

    with pytest.raises(aiohttp.ClientError, match="without a terminal finish_reason"):
        async for chunk in _adapter(kind, upstream).stream_chat_completion(USER):
            chunks.append(chunk)

    assert [chunk["choices"][0]["delta"].get("content") for chunk in chunks] == relayed


@pytest.mark.parametrize("kind", ["claude", "anthropic"])
@pytest.mark.parametrize(
    "end",
    [
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
        {"type": "message_stop"},
        "[DONE]",
    ],
    ids=["stop-reason", "message-stop", "done"],
)
async def test_any_one_sign_of_the_end_completes_a_stream(upstream, kind, end):
    """A compatible server may send only one of them."""
    upstream.sse = [*_text_events("Whole answer")[:4], end]

    chunks = [c async for c in _adapter(kind, upstream).stream_chat_completion(USER)]

    assert _data_chunks(chunks)[-1]["choices"][0]["finish_reason"] == "stop"
    assert isinstance(chunks[-1], str) and chunks[-1].strip() == "data: [DONE]"


@pytest.mark.parametrize("mode", ["chat", "stream"])
@pytest.mark.parametrize(
    ("stop_reason", "finish_reason"),
    [("refusal", "content_filter"), ("model_context_window_exceeded", "length")],
)
async def test_an_unfinished_answer_does_not_end_with_stop(
    upstream, mode, stop_reason, finish_reason
):
    adapter = _adapter("anthropic", upstream)
    if mode == "chat":
        upstream.reply = _message_reply(stop_reason=stop_reason)
        final = await adapter.chat_completion(USER)
    else:
        upstream.sse = _text_events()
        upstream.sse[-2]["delta"]["stop_reason"] = stop_reason
        final = _data_chunks([c async for c in adapter.stream_chat_completion(USER)])[-1]

    assert final["choices"][0]["finish_reason"] == finish_reason
