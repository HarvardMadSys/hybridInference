"""The OpenAI-compatible adapter against a real local server.

This adapter serves local vLLM/SGLang/Ollama and most remote providers, and
several of its request and stream paths had no test: the URL a configured
``chat_path`` / ``extra_query`` produces, providers that authenticate with a
custom header, tools and structured output on the wire, a provider still
streaming the legacy ``function_call`` delta, a key whose outbound slot is
full, and a stream that times out or never sends anything. Each one here goes
over HTTP to a local stand-in.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import aiohttp
import pytest
from aiohttp import web

from serving.adapters.base import ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.adapters.upstream_limiter import UpstreamSaturated
from serving.exceptions import UpstreamStreamIdleError
from serving.http import AsyncHTTPClient
from serving.utils.tokens import estimate_text_tokens

pytestmark = pytest.mark.asyncio

USER = [{"role": "user", "content": "hi"}]
TOOLS = [
    {
        "type": "function",
        "function": {"name": "weather", "parameters": {"type": "object", "properties": {}}},
    }
]


class Upstream:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.frames: list[dict[str, Any] | str] | None = None
        self.first_byte_delay = 0.0
        self.gap_after_first = 0.0
        self.reply: dict[str, Any] = {
            "id": "c1",
            "object": "chat.completion",
            "created": 1,
            "model": "upstream-model",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
        }

    async def handle(self, request: web.Request) -> web.StreamResponse:
        self.requests.append(
            {
                "path": request.path,
                "query": dict(request.query),
                "headers": {k.lower(): v for k, v in request.headers.items()},
                "json": await request.json(),
            }
        )
        if self.frames is None:
            return web.json_response(self.reply)
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        if self.first_byte_delay:
            await asyncio.sleep(self.first_byte_delay)
        for i, frame in enumerate(self.frames):
            if i == 1 and self.gap_after_first:
                await asyncio.sleep(self.gap_after_first)
            data = frame if isinstance(frame, str) else json.dumps(frame)
            await response.write(f"data: {data}\n\n".encode())
        await response.write_eof()
        return response

    @property
    def sent(self) -> dict[str, Any]:
        return self.requests[-1]["json"]


@pytest.fixture
async def upstream(monkeypatch):
    client = AsyncHTTPClient()  # one session per test, on this test's loop
    monkeypatch.setattr(AsyncHTTPClient, "_shared", client)
    server = Upstream()
    app = web.Application()
    app.router.add_route("POST", "/{tail:.*}", server.handle)
    runner = web.AppRunner(app, handler_cancellation=True)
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


def _adapter(upstream: Upstream, **overrides: Any) -> OpenAICompatAdapter:
    fields: dict[str, Any] = {
        "id": "local-model",
        "name": "Local Model",
        "provider": "vllm",
        "base_url": f"{upstream.base_url}/v1",
        "provider_model_id": "upstream-model",
        "api_key": "test-upstream-credential",
        "supports_tools": True,
        "supports_structured_output": True,
        "supported_params": ["temperature", "max_tokens"],
    }
    fields.update(overrides)
    return OpenAICompatAdapter(ModelConfig(**fields))


def _chunk(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
    return {
        "id": "c1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "upstream-model",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


async def _stream(adapter: OpenAICompatAdapter, **params: Any) -> list[dict[str, Any] | str]:
    return [c async for c in adapter.stream_chat_completion(USER, **params)]


# --- where the request goes, and how it authenticates --------------------------------


@pytest.mark.parametrize(
    ("base", "chat_path", "extra_query", "path", "query"),
    [
        ("/v1", None, None, "/v1/chat/completions", {}),
        ("", None, None, "/v1/chat/completions", {}),
        ("/openai", "chat", None, "/openai/chat", {}),  # a path without its slash
        (
            "/v1",
            None,
            {"api-version": "2024-10-21"},
            "/v1/chat/completions",
            {"api-version": "2024-10-21"},
        ),
    ],
    ids=["v1-base", "bare-host", "chat-path-no-slash", "extra-query"],
)
async def test_the_request_url(upstream, base, chat_path, extra_query, path, query):
    adapter = _adapter(
        upstream,
        base_url=f"{upstream.base_url}{base}",
        chat_path=chat_path,
        extra_query=extra_query,
    )

    await adapter.chat_completion(USER)

    [request] = upstream.requests
    assert request["path"] == path
    assert request["query"] == query


async def test_the_log_names_a_route_without_its_login(upstream, caplog):
    host = upstream.base_url.removeprefix("http://")
    caplog.set_level(logging.DEBUG, logger="serving")
    adapter = _adapter(upstream, base_url=f"http://gateway:made-up@{host}/v1", api_key="")

    await adapter.chat_completion(USER)
    upstream.reply = {"data": [], "model": "upstream-model", "usage": {"prompt_tokens": 1}}
    await adapter.embeddings("hi")
    upstream.frames = [_chunk({"content": "ok"}, "stop"), "[DONE]"]
    await _stream(adapter)

    assert all("authorization" in request["headers"] for request in upstream.requests)
    for line in (
        f"Initialized for local-model at http://{host}/v1",
        f"POST http://{host}/v1/chat/completions ",
        f"POST http://{host}/v1/embeddings ",
        f"Connected to http://{host}/v1/chat/completions,",
    ):
        assert line in caplog.text
    assert "made-up" not in caplog.text


async def test_a_custom_auth_header_and_extra_headers(upstream):
    adapter = _adapter(
        upstream,
        use_bearer_auth=False,
        auth_header_name="api-key",
        auth_format="{api_key}",
        extra_headers={"X-Org": "acme"},
    )

    await adapter.chat_completion(USER)

    headers = upstream.requests[0]["headers"]
    assert headers["api-key"] == "test-upstream-credential"
    assert "authorization" not in headers
    assert headers["x-org"] == "acme"


# --- what the request carries ---------------------------------------------------------


@pytest.mark.parametrize("mode", ["chat", "stream"])
async def test_parallel_tool_calls_reaches_the_upstream_only_when_supported(upstream, mode):
    # The Anthropic surface's tool_choice.disable_parallel_tool_use arrives
    # here as the top-level OpenAI switch (issue #876 P3). It is a
    # declared-capability param like reasoning_effort: forwarded when the
    # model's supported_params name it, dropped when they do not — a
    # provider that rejects the field must not start seeing it.
    adapter = _adapter(
        upstream,
        supported_params=["temperature", "max_tokens", "parallel_tool_calls"],
    )
    params = {"tools": TOOLS, "tool_choice": "auto", "parallel_tool_calls": False}
    if mode == "chat":
        await adapter.chat_completion(USER, **params)
    else:
        upstream.frames = [_chunk({"content": "ok"}, "stop"), "[DONE]"]
        await _stream(adapter, **params)
    assert upstream.sent["parallel_tool_calls"] is False

    undeclared = _adapter(upstream)  # supported_params without the switch
    if mode == "chat":
        await undeclared.chat_completion(USER, **params)
    else:
        upstream.frames = [_chunk({"content": "ok"}, "stop"), "[DONE]"]
        await _stream(undeclared, **params)
    assert "parallel_tool_calls" not in upstream.sent


@pytest.mark.parametrize("mode", ["chat", "stream"])
async def test_parallel_tool_calls_is_omitted_without_tools(upstream, mode):
    adapter = _adapter(
        upstream,
        supported_params=["temperature", "max_tokens", "parallel_tool_calls"],
    )
    if mode == "chat":
        await adapter.chat_completion(USER, parallel_tool_calls=False)
    else:
        upstream.frames = [_chunk({"content": "ok"}, "stop"), "[DONE]"]
        await _stream(adapter, parallel_tool_calls=False)

    assert "tools" not in upstream.sent
    assert "parallel_tool_calls" not in upstream.sent


SCHEMA = {"type": "object", "properties": {"x": {"type": "integer"}}}
JSON_SCHEMA_FORMAT = {
    "type": "json_schema",
    "json_schema": {"name": "x", "schema": SCHEMA},
    "schema": SCHEMA,
}


@pytest.mark.parametrize(
    ("profile", "response_format", "sent_format", "guided"),
    [
        (None, JSON_SCHEMA_FORMAT, JSON_SCHEMA_FORMAT, True),
        ("deepseek", {"type": "json_object"}, {"type": "json_object"}, False),
        ("deepseek", JSON_SCHEMA_FORMAT, None, False),  # DeepSeek takes json_object only
        ("kimi", JSON_SCHEMA_FORMAT, JSON_SCHEMA_FORMAT, False),  # schema yes, guided_json no
    ],
    ids=["vllm-schema", "deepseek-object", "deepseek-schema", "kimi-schema"],
)
async def test_a_streamed_structured_output_request(
    upstream, profile, response_format, sent_format, guided
):
    """vLLM also takes ``guided_json``; DeepSeek's API would reject the field."""
    adapter = _adapter(upstream, provider_profile=profile)
    upstream.frames = [_chunk({"content": "{}"}, "stop"), "[DONE]"]

    await _stream(adapter, response_format=response_format)

    assert upstream.sent.get("response_format") == sent_format
    assert ("guided_json" in upstream.sent) is guided
    if guided:
        assert upstream.sent["guided_json"] == SCHEMA


async def test_structured_output_is_not_sent_to_a_model_without_it(upstream):
    adapter = _adapter(upstream, supports_structured_output=False)
    upstream.frames = [_chunk({"content": "{}"}, "stop"), "[DONE]"]

    await _stream(adapter, response_format=JSON_SCHEMA_FORMAT)

    assert "response_format" not in upstream.sent
    assert "guided_json" not in upstream.sent
    # Not forwarded, so the model is told the shape in the prompt instead.
    assert json.dumps(SCHEMA, separators=(",", ":")) in upstream.sent["messages"][-1]["content"]


@pytest.mark.parametrize("mode", ["chat", "stream"])
@pytest.mark.parametrize(
    ("response_format", "structured_outputs"),
    [
        (JSON_SCHEMA_FORMAT, {"json": SCHEMA, "disable_any_whitespace": True}),
        ({"type": "json_object"}, {"json_object": True, "disable_any_whitespace": True}),
    ],
    ids=["schema", "object"],
)
async def test_a_vllm_route_is_sent_structured_outputs_without_free_whitespace(
    upstream, mode, response_format, structured_outputs
):
    """vLLM's JSON grammar otherwise lets a model loop on whitespace until max_tokens."""
    adapter = _adapter(upstream, vllm_structured_outputs=True)
    if mode == "stream":
        upstream.frames = [_chunk({"content": "{}"}, "stop"), "[DONE]"]
        await _stream(adapter, response_format=response_format)
    else:
        await adapter.chat_completion(USER, response_format=response_format)

    assert upstream.sent["response_format"] == response_format
    assert upstream.sent["structured_outputs"] == structured_outputs
    assert "guided_json" not in upstream.sent
    assert upstream.sent["messages"] == USER  # enforced upstream: the prompt is left alone


async def test_an_aborted_reply_is_an_upstream_error(upstream):
    """vLLM answers a request it aborted with a 200 and ``finish_reason: "abort"``."""
    upstream.reply["choices"][0]["finish_reason"] = "abort"
    upstream.reply["choices"][0]["message"]["content"] = None

    with pytest.raises(aiohttp.ClientError, match="aborted") as caught:
        await _adapter(upstream).chat_completion(USER)

    assert caught.value.status == 502


async def test_a_reply_that_failed_midway_is_an_upstream_error(upstream):
    """OpenRouter answers 200 with the partial text and ``finish_reason: "error"``."""
    upstream.reply["choices"][0] |= {
        "finish_reason": "error",
        "error": {"code": 503, "message": "Provider died"},
    }

    with pytest.raises(aiohttp.ClientError, match="Provider died") as caught:
        await _adapter(upstream).chat_completion(USER)

    assert caught.value.status == 503


async def test_a_reply_with_null_usage_is_still_an_answer(upstream):
    upstream.reply["usage"] = None

    out = await _adapter(upstream).chat_completion(USER)

    assert out["choices"][0]["message"]["content"] == "ok"


@pytest.mark.parametrize(
    ("reported", "finish_reason"),
    [("stop", "tool_calls"), (None, "tool_calls"), ("length", "length")],
)
async def test_a_reply_with_tool_calls_says_so(upstream, reported, finish_reason):
    call = {"id": "c", "type": "function", "function": {"name": "weather", "arguments": "{}"}}
    upstream.reply["choices"][0]["finish_reason"] = reported
    upstream.reply["choices"][0]["message"]["tool_calls"] = [call]

    out = await _adapter(upstream).chat_completion(USER, tools=TOOLS)

    assert out["choices"][0]["finish_reason"] == finish_reason


async def test_a_frame_with_a_tool_call_and_the_finish_ends_the_stream_once(upstream):
    call = {"index": 0, "id": "c", "function": {"name": "weather", "arguments": "{}"}}
    usage = {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4, "cost": 0.5}
    upstream.frames = [{**_chunk({"tool_calls": [call]}, "stop"), "usage": usage}, "[DONE]"]

    chunks = await _stream(_adapter(upstream))

    data = [c for c in chunks if isinstance(c, dict)]
    assert [c["choices"][0]["finish_reason"] for c in data] == [None, "tool_calls"]
    assert "usage" not in data[0]
    assert data[-1]["usage"]["completion_tokens"] == 1
    assert "cost" not in data[-1]["usage"]


async def test_an_aborted_stream_is_an_upstream_error(upstream):
    upstream.frames = [_chunk({"content": "{"}), _chunk({}, "abort"), "[DONE]"]

    with pytest.raises(aiohttp.ClientError, match="aborted") as caught:
        await _stream(_adapter(upstream))

    assert caught.value.status == 502


@pytest.mark.parametrize("pooled", [False, True], ids=["one-key", "second-of-a-pool"])
async def test_an_error_frame_does_not_repeat_the_key(upstream, caplog, pooled):
    """A provider may repeat the key it was sent. A frame that is not JSON is logged as well."""
    adapter = _adapter(upstream, api_key="test-key-two")
    if pooled:
        adapter = _adapter(upstream, api_key=None, api_keys=["test-key-one", "test-key-two"])
        adapter._key_pool.remove_key("test-key-one")
    refusal = "test-key-two may not use this model"
    upstream.frames = [
        _chunk({"content": "ok"}),
        f'{{"error": {{"message": "{refusal}',
        {"error": {"message": refusal, "code": 403}},
    ]

    with pytest.raises(aiohttp.ClientError) as caught:
        await _stream(adapter)

    assert upstream.requests[-1]["headers"]["authorization"] == "Bearer test-key-two"
    assert (caught.value.status, str(caught.value)) == (403, "*** may not use this model")
    assert "Failed to parse chunk: " in caplog.text
    assert "test-key-two" not in caplog.text


# --- what comes back ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("timer", "idle_env", "socket_env", "fired_after"),
    [
        # Only the per-frame detector is armed; the socket would wait forever.
        ("per-frame", "0.3", None, 0.3),
        # The detector is off; the socket's own read timeout must be converted.
        ("socket", "0", "0.2", 0.2),
    ],
    ids=["per-frame-detector", "socket-read-timeout"],
)
async def test_a_stream_that_stalls_after_its_first_frame_is_an_error(
    upstream, monkeypatch, timer, idle_env, socket_env, fired_after
):
    """A stall mid-stream must not end as a normal [DONE] on a truncated answer.

    Each case arms exactly one timer, and ``idle_seconds`` says which one fired.
    """
    monkeypatch.setenv("STREAM_IDLE_TIMEOUT_SECONDS", idle_env)
    if socket_env is None:
        monkeypatch.delenv("STREAM_FIRST_BYTE_TIMEOUT_SECONDS", raising=False)
    else:
        monkeypatch.setenv("STREAM_FIRST_BYTE_TIMEOUT_SECONDS", socket_env)
    upstream.gap_after_first = 1.5
    upstream.frames = [
        _chunk({"content": "partial"}),
        _chunk({"content": " rest"}, "stop"),
        "[DONE]",
    ]
    seen: list[dict[str, Any] | str] = []

    with pytest.raises(UpstreamStreamIdleError) as caught:
        async for chunk in _adapter(upstream).stream_chat_completion(USER):
            seen.append(chunk)

    assert caught.value.idle_seconds == pytest.approx(fired_after)
    assert any(
        isinstance(c, dict)
        and any(
            "partial" in ((choice.get("delta") or {}).get("content") or "")
            for choice in c.get("choices") or ()
        )
        for c in seen
    )
    assert not any(isinstance(c, str) and "[DONE]" in c for c in seen)


async def test_a_stream_that_never_sends_its_first_byte_in_time_fails_before_any_output(
    upstream, monkeypatch
):
    """Before the first byte the error escapes unchanged, so the router can still fall back."""
    monkeypatch.setenv("STREAM_FIRST_BYTE_TIMEOUT_SECONDS", "0.2")
    upstream.first_byte_delay = 1.0
    upstream.frames = [_chunk({"content": "late"}, "stop"), "[DONE]"]
    seen: list[dict[str, Any] | str] = []

    with pytest.raises(asyncio.TimeoutError):
        async for chunk in _adapter(upstream).stream_chat_completion(USER):
            seen.append(chunk)

    assert seen == []


async def test_an_empty_stream_is_an_error_not_an_empty_answer(upstream):
    upstream.frames = []

    with pytest.raises(aiohttp.ClientError, match="without a terminal finish_reason"):
        await _stream(_adapter(upstream))


# --- key pool rotation past a full outbound slot ---------------------------------------------


@pytest.mark.parametrize("mode", ["chat", "stream"])
async def test_a_key_whose_slot_is_full_is_skipped_not_muted(upstream, monkeypatch, mode):
    adapter = _adapter(upstream, api_key=None, api_keys=["sk-test-first-key", "sk-test-second-key"])
    real_acquire = adapter._acquire_upstream_slot

    async def acquire(api_key):
        if api_key == "sk-test-first-key":
            raise UpstreamSaturated("first key's allowance is full")
        return await real_acquire(api_key)

    monkeypatch.setattr(adapter, "_acquire_upstream_slot", acquire)

    if mode == "chat":
        await adapter.chat_completion(USER)
    else:
        upstream.frames = [_chunk({"content": "ok"}, "stop"), "[DONE]"]
        await _stream(adapter)

    [request] = upstream.requests  # the first key never reached the upstream
    assert request["headers"]["authorization"] == "Bearer sk-test-second-key"
    first = next(s for s in adapter._key_pool._keys if s.key == "sk-test-first-key")
    assert first.cooldown_until == 0.0  # nothing was sent with it, so it is not muted


@pytest.mark.parametrize("mode", ["chat", "stream"])
async def test_when_every_key_is_full_the_saturation_propagates(upstream, monkeypatch, mode):
    adapter = _adapter(upstream, api_key=None, api_keys=["sk-test-first-key", "sk-test-second-key"])

    async def full(api_key):
        raise UpstreamSaturated("no allowance left")

    monkeypatch.setattr(adapter, "_acquire_upstream_slot", full)

    with pytest.raises(UpstreamSaturated):
        if mode == "chat":
            await adapter.chat_completion(USER)
        else:
            upstream.frames = [_chunk({"content": "ok"}, "stop"), "[DONE]"]
            await _stream(adapter)

    assert upstream.requests == []


# --- the stop string a local engine matched (issue #876 P6) --------------------------


# vLLM names it ``stop_reason`` on the choice, SGLang ``matched_stop``.
MATCH_FIELDS = pytest.mark.parametrize("field", ["stop_reason", "matched_stop"])
MESSAGES_BODY = {
    "model": "local-model",
    "max_tokens": 16,
    "stop_sequences": ["END", "STOP"],
    "messages": [{"role": "user", "content": "hi"}],
}


async def _anthropic_stop(upstream: Upstream, *, stream: bool, **choice: Any) -> tuple[Any, Any]:
    """The stop fields ``/v1/messages`` reports for an upstream choice carrying *choice*."""
    adapter = _adapter(upstream)
    if not stream:
        upstream.reply["choices"][0].update(choice)
        out = await adapter.messages(MESSAGES_BODY, request_id="r1")
    else:
        final = _chunk({}, "stop")
        final["choices"][0].update(choice)
        upstream.frames = [_chunk({"content": "ok"}), final, "[DONE]"]
        body = {**MESSAGES_BODY, "stream": True}
        raw = b"".join([c async for c in adapter.stream_messages(body, request_id="r1")])
        events = [
            json.loads(line[len(b"data: ") :])
            for line in raw.split(b"\n")
            if line.startswith(b"data: ")
        ]
        [out] = [event["delta"] for event in events if event["type"] == "message_delta"]
    assert upstream.sent["stop"] == ["END", "STOP"]
    return out["stop_reason"], out["stop_sequence"]


@MATCH_FIELDS
@pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])
async def test_messages_reports_the_stop_sequence_an_engine_matched(upstream, field, stream):
    stop = await _anthropic_stop(upstream, stream=stream, **{field: "END"})

    assert stop == ("stop_sequence", "END")


@pytest.mark.parametrize("matched", [151645, "</s>"], ids=["token-id", "not-asked"])
@pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])
async def test_messages_keeps_an_ordinary_end_of_turn(upstream, matched, stream):
    """A stop token's id, or a string the caller never sent, is no stop-sequence hit."""
    stop = await _anthropic_stop(upstream, stream=stream, stop_reason=matched)

    assert stop == ("end_turn", None)


async def test_a_buffered_stream_keeps_the_matched_stop(upstream):
    """A Nimbus route answers a whole reply from its own stream."""
    final = _chunk({}, "stop")
    final["choices"][0]["matched_stop"] = "END"
    upstream.frames = [_chunk({"content": "ok"}), final, "[DONE]"]

    reply = await _adapter(upstream)._chat_completion_from_stream(USER, {"stop": ["END"]})

    assert reply["_matched_stop"] == "END"


@pytest.mark.parametrize("usage", ["missing", None, {}])
async def test_a_reply_without_usage_is_estimated_as_its_stream_is(upstream, usage):
    call = {"id": "c", "type": "function", "function": {"name": "weather", "arguments": "{}"}}
    message = {"role": "assistant", "content": "a full answer", "reasoning_content": "thoughts"}
    upstream.reply["choices"][0]["message"] = {**message, "tool_calls": [call]}
    if usage == "missing":
        del upstream.reply["usage"]
    else:
        upstream.reply["usage"] = usage

    out = await _adapter(upstream).chat_completion(USER, tools=TOOLS)

    upstream.frames = [
        _chunk({"reasoning_content": "thoughts"}),
        _chunk({"content": "a full answer"}),
        _chunk({"tool_calls": [{"index": 0, **call}]}, "tool_calls"),
        "[DONE]",
    ]
    streamed = [c for c in await _stream(_adapter(upstream), tools=TOOLS) if isinstance(c, dict)]
    assert out["usage"]["prompt_tokens"] == streamed[-1]["usage"]["prompt_tokens"] > 0
    assert out["usage"]["completion_tokens"] > 0
    assert out["usage"]["total_tokens"] == sum(
        out["usage"][name] for name in ("prompt_tokens", "completion_tokens")
    )


@pytest.mark.parametrize("stream", [False, True], ids=["chat", "stream"])
async def test_an_estimated_reply_counts_custom_tool_output(upstream, stream):
    tools = [{"type": "custom", "custom": {"name": "edit"}}]
    call = {"id": "c", "type": "custom", "custom": {"name": "edit", "input": "replace line 5"}}
    adapter = _adapter(upstream)
    if stream:
        upstream.frames = [
            _chunk({"tool_calls": [{"index": 0, **call}]}, "tool_calls"),
            "[DONE]",
        ]
        reply = (await _stream(adapter, tools=tools))[-2]
    else:
        del upstream.reply["usage"]
        upstream.reply["choices"][0]["message"] = {"content": None, "tool_calls": [call]}
        reply = await adapter.chat_completion(USER, tools=tools)

    assert reply["usage"]["completion_tokens"] == estimate_text_tokens("editreplace line 5")


async def test_an_estimated_reply_counts_the_thinking_its_processor_removes(upstream):
    del upstream.reply["usage"]
    completion = []
    for content in ("ok", "<think>a long train of thought</think>ok"):
        upstream.reply["choices"][0]["message"] = {"role": "assistant", "content": content}
        out = await _adapter(upstream, processor="think_block").chat_completion(USER)
        assert out["choices"][0]["message"]["content"] == "ok"
        completion.append(out["usage"]["completion_tokens"])

    assert completion[1] > completion[0]


@pytest.mark.parametrize(
    ("error", "status"),
    [
        ({"code": 400, "message": "prompt is too long"}, 400),
        ({"code": 429, "message": "prompt is too long"}, 429),
        ({"message": "prompt is too long"}, 502),
    ],
)
async def test_an_error_body_in_a_200_keeps_its_status(upstream, error, status):
    upstream.reply = {"error": error}

    with pytest.raises(aiohttp.ClientError, match="prompt is too long") as caught:
        await _adapter(upstream).chat_completion(USER)

    assert caught.value.status == status


@pytest.mark.parametrize("processor", ["default", "glm", "qwen_coder", "think_block"])
@pytest.mark.parametrize("finish", [None, "stop"])
async def test_a_frame_with_a_null_delta_does_not_end_the_stream(upstream, processor, finish):
    upstream.frames = [
        _chunk({"content": "answer "}),
        {**_chunk({}), "choices": [{"index": 0, "delta": None, "finish_reason": finish}]},
        _chunk({"content": "goes on"}, "stop"),
        "[DONE]",
    ]

    chunks = [
        c for c in await _stream(_adapter(upstream, processor=processor)) if isinstance(c, dict)
    ]

    text = "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks)
    assert text == "answer goes on"


async def test_the_reasoning_processor_takes_a_null_delta(upstream):
    upstream.frames = [
        _chunk({"content": "answer"}),
        {**_chunk({}), "choices": [{"index": 0, "delta": None, "finish_reason": "length"}]},
        "[DONE]",
    ]

    chunks = await _stream(_adapter(upstream, processor="reasoning_extract"))

    assert chunks[-2]["choices"][0]["finish_reason"] == "length"
