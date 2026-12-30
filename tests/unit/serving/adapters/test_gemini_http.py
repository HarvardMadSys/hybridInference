"""The Gemini adapter against a real local server: tool schemas, replies and streams.

Gemini rejects a tool schema it does not understand (an array without
``items`` is a 400), reports STOP for a finished tool call, and returns every
parallel function call complete in one part. The adapter has to normalize the
schema, give each call its own id (and, streaming, its own index), say
``tool_calls`` without hiding a truncation, and survive frames that carry no
candidate. None of the reply handling had a test; each one here goes over HTTP
to a local stand-in.
"""

from __future__ import annotations

import json
from typing import Any

import aiohttp
import pytest
from aiohttp import web

from serving.adapters.base import ModelConfig
from serving.adapters.gemini import GeminiAdapter
from serving.adapters.openai_compat import UpstreamStreamError
from serving.adapters.upstream_limiter import UpstreamConcurrencyLimiter, reset_upstream_limiter
from serving.http import AsyncHTTPClient

pytestmark = pytest.mark.asyncio

USER = [{"role": "user", "content": "hi"}]


class Upstream:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.reply: Any = {}
        self.status = 200
        self.lines: list[str] | None = None
        self.stream_type = "text/event-stream"

    async def handle(self, request: web.Request) -> web.Response:
        self.requests.append(
            {
                "path": request.path,
                "query": dict(request.query),
                "headers": dict(request.headers),
                "json": await request.json(),
            }
        )
        if self.status >= 400:
            return web.Response(status=self.status, text=json.dumps(self.reply))
        if self.lines is not None:
            separator = "\n\n" if self.stream_type == "text/event-stream" else "\n"
            return web.Response(
                text="".join(f"{line}{separator}" for line in self.lines),
                content_type=self.stream_type,
            )
        return web.json_response(self.reply)

    @property
    def sent(self) -> dict[str, Any]:
        [request] = self.requests
        return request["json"]


@pytest.fixture
async def upstream(monkeypatch):
    client = AsyncHTTPClient()  # one session per test, on this test's loop
    monkeypatch.setattr(AsyncHTTPClient, "_shared", client)
    server = Upstream()
    app = web.Application()
    app.router.add_route("POST", "/{tail:.*}", server.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    server.base_url = f"http://127.0.0.1:{port}/v1beta"
    try:
        yield server
    finally:
        await client.close()
        await runner.cleanup()


def _adapter(upstream: Upstream, **overrides: Any) -> GeminiAdapter:
    fields: dict[str, Any] = {
        "id": "gemini-test",
        "name": "Gemini Test",
        "provider": "gemini",
        "base_url": upstream.base_url,
        "api_key": "test-upstream-credential",
        "supports_tools": True,
    }
    fields.update(overrides)
    return GeminiAdapter(ModelConfig(**fields))


def _candidate(parts: list[dict[str, Any]], finish: str = "STOP") -> dict[str, Any]:
    return {"content": {"role": "model", "parts": parts}, "finishReason": finish}


def _call(name: str, **args: Any) -> dict[str, Any]:
    return {"functionCall": {"name": name, "args": args}}


# --- tool schemas ------------------------------------------------------------------------


def _declared(adapter: GeminiAdapter, parameters: Any) -> dict[str, Any]:
    tools = adapter._convert_tools(
        [{"type": "function", "function": {"name": "f", "parameters": parameters}}]
    )
    return tools[0]["functionDeclarations"][0]["parameters"]


async def test_an_array_schema_always_gets_items(upstream):
    """Gemini answers 400 INVALID_ARGUMENT to an array without ``items``."""
    schema = _declared(
        _adapter(upstream),
        {
            "type": "object",
            "properties": {
                "tags": {"type": "array"},
                "matrix": {"type": "array", "items": {"type": "array"}, "maxItems": 3},
            },
        },
    )

    assert schema["properties"]["tags"] == {"type": "array", "items": {"type": "string"}}
    assert schema["properties"]["matrix"] == {
        "type": "array",
        "items": {"type": "array", "items": {"type": "string"}},
        "maxItems": 3,
    }


async def test_a_schema_keeps_what_gemini_accepts_and_drops_the_rest(upstream):
    schema = _declared(
        _adapter(upstream),
        {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "type": "object",
            "additionalProperties": False,
            "required": ["unit"],
            "properties": {
                "unit": {
                    "type": "string",
                    "enum": ["C", "F"],
                    "default": "C",
                    "description": "scale",
                },
                "days": {"type": ["null", "integer"], "minimum": 1, "maximum": 14},
                "when": {"type": "string", "pattern": "^\\d{4}$", "format": "date"},
                "anything": {},
                "odd": "not a schema",
                "nested": {"type": "object", "properties": {"x": {"type": "number"}}},
            },
        },
    )

    assert schema == {
        "type": "object",
        "required": ["unit"],
        "properties": {
            "unit": {"type": "string", "enum": ["C", "F"], "default": "C", "description": "scale"},
            "days": {"type": "integer", "minimum": 1, "maximum": 14},  # null dropped from union
            "when": {"type": "string", "pattern": "^\\d{4}$"},
            "anything": {"type": "string"},
            "odd": {"type": "string"},
            "nested": {"type": "object", "properties": {"x": {"type": "number"}}},
        },
    }


@pytest.mark.parametrize(
    ("content", "text"),
    [
        (["a", {"type": "text", "text": "b"}, {"type": "image_url", "image_url": {}}], "a\nb"),
        ({"text": "only"}, "only"),
        ({"rows": 2}, '{"rows": 2}'),
        (42, "42"),
    ],
    ids=["blocks", "text-object", "other-object", "number"],
)
async def test_message_content_is_flattened_to_text(upstream, content, text):
    body = _adapter(upstream)._convert_messages_to_gemini([{"role": "user", "content": content}])

    assert body["contents"] == [{"role": "user", "parts": [{"text": text}]}]


# --- the request ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "method"), [("chat", "generateContent"), ("stream", "streamGenerateContent")]
)
async def test_the_request_names_the_model_and_carries_config_and_tools(upstream, mode, method):
    adapter = _adapter(upstream, provider_model_id="gemini-2.5-pro-001")
    params = {
        "max_tokens": 64,
        "temperature": 0.2,
        "top_k": 0,  # out of range: left out
        "stop": "END",
        "response_format": {"type": "json_object"},
        "tools": [{"type": "function", "function": {"name": "f"}}],
    }
    if mode == "chat":
        upstream.reply = {"candidates": [_candidate([{"text": "{}"}])]}
        await adapter.chat_completion(USER, **params)
    else:
        upstream.lines = [f"data: {json.dumps({'candidates': [_candidate([{'text': '{}'}])]})}"]
        [c async for c in adapter.stream_chat_completion(USER, **params)]

    [request] = upstream.requests
    assert request["path"] == f"/v1beta/models/gemini-2.5-pro-001:{method}"
    # In a header, not the URL: aiohttp renders the URL into every error it raises.
    assert "key" not in request["query"]
    assert request["headers"]["x-goog-api-key"] == "test-upstream-credential"
    assert (request["query"].get("alt") == "sse") is (mode == "stream")
    sent = request["json"]
    assert sent["generationConfig"] == {
        "maxOutputTokens": 64,
        "temperature": 0.2,
        "stopSequences": ["END"],
        "responseMimeType": "application/json",
    }
    assert sent["tools"] == [{"functionDeclarations": [{"name": "f", "description": ""}]}]


# --- the non-streaming reply ----------------------------------------------------------------


async def test_parallel_function_calls_get_distinct_ids_and_say_tool_calls(upstream):
    upstream.reply = {
        "candidates": [
            _candidate([{"text": "Checking."}, _call("weather", city="Paris"), _call("weather")])
        ],
        "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 4, "totalTokenCount": 11},
    }

    out = await _adapter(upstream).chat_completion(USER)

    choice = out["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"]["content"] == "Checking."
    calls = choice["message"]["tool_calls"]
    assert [json.loads(c["function"]["arguments"]) for c in calls] == [{"city": "Paris"}, {}]
    assert len({c["id"] for c in calls}) == 2  # a tool result must find its own call


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        ({"candidates": []}, "Unexpected Gemini response structure"),
        ({"candidates": [{"index": 0}]}, "No content in candidate"),
    ],
    ids=["no-candidates", "unfinished-candidate"],
)
async def test_a_reply_without_an_answer_raises(upstream, reply, message):
    upstream.reply = reply

    with pytest.raises(ValueError, match=message):
        await _adapter(upstream).chat_completion(USER)


@pytest.mark.parametrize(
    ("reply", "finish_reason"),
    [
        ({"promptFeedback": {"blockReason": "SAFETY"}}, "content_filter"),
        ({"candidates": [{"finishReason": "MAX_TOKENS"}]}, "length"),
    ],
    ids=["blocked-prompt", "spent-thinking"],
)
@pytest.mark.parametrize("mode", ["chat", "stream"])
async def test_an_answer_gemini_ended_without_content_is_empty_and_billed(
    upstream, mode, reply, finish_reason
):
    """Neither is an upstream fault: falling back would pay for the thinking twice."""
    usage = {"promptTokenCount": 5, "thoughtsTokenCount": 100, "totalTokenCount": 105}
    reply = {**reply, "usageMetadata": usage}
    if mode == "chat":
        upstream.reply = reply
        out = await _adapter(upstream).chat_completion(USER)
        assert out["choices"][0]["message"]["content"] == ""
    else:
        out = (await _stream(upstream, [_frame(reply)]))[-1]

    assert out["choices"][0]["finish_reason"] == finish_reason
    assert out["usage"]["prompt_tokens"] == 5
    assert out["usage"]["completion_tokens"] == 0
    assert out["usage"]["reasoning_tokens"] == 100


@pytest.mark.parametrize(
    ("mode", "reason"),
    [
        ("chat", "SAFETY"),
        ("chat", "RECITATION"),
        ("chat", "BLOCKLIST"),
        ("chat", "PROHIBITED_CONTENT"),
        ("chat", "SPII"),
        ("stream", "SAFETY"),
    ],
)
async def test_a_filtered_answer_says_so(upstream, mode, reason):
    reply = {"candidates": [_candidate([], finish=reason)]}
    if mode == "chat":
        upstream.reply = reply
        out = await _adapter(upstream).chat_completion(USER)
    else:
        out = (await _stream(upstream, [_frame(reply)]))[-1]

    assert out["choices"][0]["finish_reason"] == "content_filter"


async def test_a_reply_with_no_parts_is_an_empty_answer(upstream):
    """The model spent its budget thinking: empty text, not an error."""
    upstream.reply = {
        "candidates": [{"content": {"role": "model"}, "finishReason": "MAX_TOKENS"}],
        "usageMetadata": {"promptTokenCount": 5, "totalTokenCount": 5},
    }

    out = await _adapter(upstream).chat_completion(USER)

    assert out["choices"][0]["message"]["content"] == ""
    assert out["choices"][0]["finish_reason"] == "length"
    assert out["usage"]["completion_tokens"] == 0


# --- the stream --------------------------------------------------------------------------------


def _frame(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload)}"


async def _stream(upstream: Upstream, lines: list[str], **params: Any) -> list[dict[str, Any]]:
    upstream.lines = lines
    chunks = [c async for c in _adapter(upstream).stream_chat_completion(USER, **params)]
    assert chunks[-1] == "data: [DONE]\n\n"
    payloads = [c for c in chunks[:-1] if isinstance(c, dict)]
    assert len(payloads) == len(chunks) - 1
    return payloads


async def test_streamed_parallel_calls_get_increasing_indices_and_distinct_ids(upstream):
    """Clients merge streamed tool calls by index: a shared index corrupts both."""
    chunks = await _stream(
        upstream,
        [
            _frame({"candidates": [_candidate([_call("a", n=1), _call("b")], finish="")]}),
            _frame(
                {
                    "candidates": [_candidate([_call("c")])],
                    "usageMetadata": {
                        "promptTokenCount": 9,
                        "candidatesTokenCount": 3,
                        "totalTokenCount": 20,
                        "thoughtsTokenCount": 8,
                    },
                }
            ),
        ],
    )

    calls = [tc for c in chunks for tc in c["choices"][0]["delta"].get("tool_calls", [])]
    assert [(tc["index"], tc["function"]["name"]) for tc in calls] == [(0, "a"), (1, "b"), (2, "c")]
    assert json.loads(calls[0]["function"]["arguments"]) == {"n": 1}
    assert len({tc["id"] for tc in calls}) == 3
    final = chunks[-1]
    assert final["choices"][0]["finish_reason"] == "tool_calls"
    assert final["usage"] == {
        "prompt_tokens": 9,
        "completion_tokens": 3,
        "total_tokens": 20,
        "reasoning_tokens": 8,
    }


async def test_the_stream_survives_odd_frames_and_stops_at_done(upstream):
    chunks = await _stream(
        upstream,
        [
            _frame({"candidates": [_candidate([{"text": "Hel"}], finish="")]}),
            "data: {not json",
            _frame({"deltaText": "lo"}),  # text at the top level, outside any candidate
            _frame({"candidates": [{"finishReason": "STOP"}]}),  # finish without content
            "data: [DONE]",
            _frame({"candidates": [_candidate([{"text": "after done"}])]}),
        ],
    )

    text = "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks)
    assert text == "Hello"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"


async def test_an_error_frame_mid_stream_raises_with_its_status(upstream):
    """Gemini reports a failure after some output as a frame of its own, then closes."""
    upstream.lines = [
        _frame({"candidates": [_candidate([{"text": "Hel"}], finish="")]}),
        _frame(
            {"error": {"code": 503, "message": "The model is overloaded.", "status": "UNAVAILABLE"}}
        ),
    ]

    with pytest.raises(UpstreamStreamError) as caught:
        [c async for c in _adapter(upstream).stream_chat_completion(USER)]

    assert caught.value.status == 503
    assert "overloaded" in str(caught.value)


@pytest.mark.parametrize(
    ("message", "limit"),
    [("Too many concurrent requests", 1), ("This key may not use the model", 2)],
)
async def test_a_concurrency_403_frame_shrinks_the_outbound_limit(upstream, message, limit):
    limiter = UpstreamConcurrencyLimiter(initial_limit=2)
    reset_upstream_limiter(limiter)
    upstream.lines = [_frame({"error": {"code": 403, "message": message}})]
    # Declared, because the limiter exempts a loopback address left to "auto".
    adapter = _adapter(upstream, deployment_type="provider_api")
    try:
        with pytest.raises(UpstreamStreamError) as caught:
            [c async for c in adapter.stream_chat_completion(USER)]
    finally:
        reset_upstream_limiter()

    assert caught.value.status == 403
    [state] = limiter.snapshot().values()
    assert (state["limit"], state["in_flight"]) == (limit, 0)


async def test_a_body_that_ends_without_a_finish_reason_is_a_truncation(upstream):
    """A clean close is not a finished generation; it must not end as ``stop``."""
    upstream.lines = [_frame({"candidates": [_candidate([{"text": "Hel"}], finish="")]})]

    with pytest.raises(aiohttp.ClientError):
        [c async for c in _adapter(upstream).stream_chat_completion(USER)]


async def test_a_blocked_prompt_still_ends_the_stream_normally(upstream):
    """A refused prompt has no candidate and no finish reason, and is no upstream fault."""
    chunks = await _stream(upstream, [_frame({"promptFeedback": {"blockReason": "SAFETY"}})])

    assert chunks[-1]["choices"][0]["finish_reason"] == "content_filter"


@pytest.mark.parametrize("mode", ["chat", "stream"])
async def test_an_upstream_error_does_not_carry_the_credential(upstream, mode):
    # Its text reaches logs and the request log's metadata (``str(exc)``).
    upstream.status = 429
    upstream.reply = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}}
    adapter = _adapter(upstream)

    with pytest.raises(Exception) as caught:
        if mode == "chat":
            await adapter.chat_completion(USER)
        else:
            [c async for c in adapter.stream_chat_completion(USER)]

    assert "test-upstream-credential" not in str(caught.value)


@pytest.mark.parametrize(
    ("mode", "answer"),
    [
        ("chat", {"error": {"code": 403, "message": "KEY may not use this model"}}),
        ("chat", {"candidates": [{"index": 0, "note": "KEY may not use this model"}]}),
        ("stream", {"error": {"code": 403, "message": "KEY may not use this model"}}),
    ],
    ids=["reply", "unfinished-candidate", "stream"],
)
async def test_an_error_inside_an_answer_does_not_repeat_the_credential(upstream, mode, answer):
    text = json.dumps(answer).replace("KEY", "test-upstream-credential")
    adapter = _adapter(upstream)

    with pytest.raises(Exception, match=r"\*\*\* may not use this model") as caught:
        if mode == "chat":
            upstream.reply = json.loads(text)
            await adapter.chat_completion(USER)
        else:
            upstream.lines = [f"data: {text}"]
            [c async for c in adapter.stream_chat_completion(USER)]

    assert "test-upstream-credential" not in str(caught.value)


# --- reasoning usage -------------------------------------------------------------------

_THINKING_USAGE = {
    "promptTokenCount": 9,
    "candidatesTokenCount": 3,
    "totalTokenCount": 20,
    "thoughtsTokenCount": 8,
}


async def test_messages_count_thoughts_in_output_and_bill_them_like_chat(upstream):
    """Gemini's candidatesTokenCount excludes thoughts; Anthropic output includes them."""
    from serving.adapters.anthropic_translator import OPENAI_USAGE_SINK_KEY
    from serving.storage.utils import calculate_cost
    from serving.utils.token_utils import normalize_usage

    upstream.reply = {
        "candidates": [_candidate([{"text": "ok"}])],
        "usageMetadata": _THINKING_USAGE,
    }
    adapter = _adapter(upstream)
    sink: dict[str, Any] = {}

    resp = await adapter.messages(
        {"model": "gemini-test", "max_tokens": 64, "messages": USER},
        request_id="r",
        usage_sink=sink,
    )

    assert resp["usage"] == {"input_tokens": 9, "output_tokens": 3 + 8}
    record = sink[OPENAI_USAGE_SINK_KEY]
    assert record["completion_tokens"] == 3
    assert record["reasoning_tokens"] == 8
    assert record["total_tokens"] == 20
    pricing = {"prompt": "1", "completion": "10"}
    chat = await adapter.chat_completion(USER)
    assert calculate_cost(record, pricing) == pytest.approx(
        calculate_cost(normalize_usage(chat["usage"]), pricing)
    )
    assert calculate_cost(record, pricing) == pytest.approx((9 * 1 + 11 * 10) / 1_000_000)


async def test_streamed_messages_count_thoughts_in_output(upstream):
    from serving.adapters.anthropic_translator import OPENAI_USAGE_SINK_KEY

    upstream.lines = [
        _frame({"candidates": [_candidate([{"text": "ok"}])], "usageMetadata": _THINKING_USAGE})
    ]
    sink: dict[str, Any] = {}
    wire = b"".join(
        [
            frame
            async for frame in _adapter(upstream).stream_messages(
                {"model": "gemini-test", "max_tokens": 64, "messages": USER},
                request_id="r",
                usage_sink=sink,
            )
        ]
    )

    parsed_events = [
        json.loads(line[6:])
        for line in wire.decode("utf-8").splitlines()
        if line.startswith("data: ")
    ]
    assert any(
        ev.get("type") == "message_delta" and ev.get("usage", {}).get("output_tokens") == 11
        for ev in parsed_events
    )
    assert b"reasoning_tokens" not in wire
    assert sink["output_tokens"] == 11
    assert sink[OPENAI_USAGE_SINK_KEY]["reasoning_tokens"] == 8
    assert sink[OPENAI_USAGE_SINK_KEY]["completion_tokens"] == 3
