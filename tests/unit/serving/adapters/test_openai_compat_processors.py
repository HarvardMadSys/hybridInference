"""Tests for OpenAICompatAdapter processor selection and stream handling."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from serving.adapters.base import ModelConfig
from serving.adapters.key_pool import KeyPoolEmpty, KeyPoolExhausted, KeyPoolRoleRestricted
from serving.adapters.openai_compat import OpenAICompatAdapter, _key_pool_provider_label
from serving.adapters.processors import (
    DefaultProcessor,
    GLMProcessor,
    QwenCoderProcessor,
    ReasoningExtractProcessor,
    ThinkBlockProcessor,
    get_processor,
)
from serving.utils.tokens import estimate_text_tokens


def _make_chunk(
    *,
    delta: dict,
    finish_reason: str | None = None,
    usage: dict | None = None,
) -> str:
    payload = {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "created": 1234567890,
        "model": "glm-4.7-flash",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    if usage is not None:
        payload["usage"] = usage
    return f"data: {json.dumps(payload)}"


def _make_adapter(
    *,
    processor: str | None,
    provider_profile: str | None = None,
    chat_path: str | None = None,
    supported_params: list[str] | None = None,
    extra_body: dict | None = None,
    api_keys: list[str] | None = None,
    include_usage_in_stream: bool = False,
) -> OpenAICompatAdapter:
    config = ModelConfig(
        id="glm-4.7-flash",
        name="GLM-4.7-Flash",
        provider="openai_compat",
        base_url="http://mock.local/v1",
        provider_model_id="glm-4.7-flash",
        processor=processor,
        provider_profile=provider_profile,
        chat_path=chat_path,
        supported_params=supported_params or ["temperature", "top_p", "max_tokens"],
        extra_body=extra_body or {},
        api_keys=api_keys,
        include_usage_in_stream=include_usage_in_stream,
    )
    adapter = OpenAICompatAdapter(config)
    adapter.http = MagicMock()
    return adapter


def test_key_pool_provider_label_falls_back_to_route_metadata_and_base_url():
    metadata_config = ModelConfig(
        id="minimax-fast",
        name="MiniMax Fast",
        provider="",
        base_url="https://openrouter.ai/api/v1",
        provider_model_id="minimax/minimax-m2.5",
        route_metadata={"key_provider": "openrouter"},
    )
    assert _key_pool_provider_label(metadata_config) == "openrouter"

    host_config = ModelConfig(
        id="minimax-fast",
        name="MiniMax Fast",
        provider="",
        base_url="https://api.featherless.ai/v1",
        provider_model_id="MiniMaxAI/MiniMax-M2.5",
    )
    assert _key_pool_provider_label(host_config) == "featherless"

    malformed_config = ModelConfig(
        id="minimax-fast",
        name="MiniMax Fast",
        provider="",
        base_url="http://[broken",
        provider_model_id="MiniMaxAI/MiniMax-M2.5",
        endpoint_id="minimax-fast:broken-api",
    )
    assert _key_pool_provider_label(malformed_config) == "minimax-fast:broken-api"


#: What an emptied pool says, for the operator who has to give the route a key.
_NO_KEY = (
    r"No API key is left for this route \(provider 'openai_compat'\): "
    r"add or re-enable one in Admin"
)


async def _send_through_pool(adapter: OpenAICompatAdapter, *, stream: bool) -> None:
    """Send one request through the adapter's pooled path, as chat or as a stream."""
    url = "http://mock.local/v1/chat/completions"
    payload = {"model": "glm-4.7-flash"}
    if stream:
        async for _ in adapter._open_stream_with_pool(url, payload):
            pass
    else:
        await adapter._post_with_pool(url, payload)


@pytest.mark.asyncio
async def test_post_with_pool_raises_clear_error_when_pool_empty():
    adapter = _make_adapter(processor="default", api_keys=["sk-one"])
    assert adapter._key_pool is not None
    adapter._key_pool.remove_key("sk-one")

    with pytest.raises(KeyPoolEmpty, match=_NO_KEY):
        await _send_through_pool(adapter, stream=False)
    adapter.http.json_post.assert_not_called()


@pytest.mark.asyncio
async def test_stream_with_pool_raises_clear_error_when_pool_empty():
    adapter = _make_adapter(processor="default", api_keys=["sk-one"])
    assert adapter._key_pool is not None
    adapter._key_pool.remove_key("sk-one")

    with pytest.raises(KeyPoolEmpty, match=_NO_KEY):
        await _send_through_pool(adapter, stream=True)
    adapter.http.stream_post.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["post", "stream"])
async def test_pre_flight_says_empty_only_once_no_key_is_left(stream):
    """The pre-flight check types its refusal as ``KeyPool.acquire`` does.

    A free caller with no key of its own while a pro-reserved key is healthy is
    tier-restricted; with that key muted too, the pool is exhausted (429, issue
    #1440). Neither is ``KeyPoolEmpty``: the pool still holds a key. Only once
    the last one is removed is it.
    """
    from serving.utils import context as req_ctx

    adapter = _make_adapter(processor="default", api_keys=["sk-shared", "sk-reserved"])
    pool = adapter._key_pool
    assert pool is not None
    pool.set_key_min_role("sk-reserved", "pro")
    pool.remove_key("sk-shared")

    with req_ctx.push(**{req_ctx.USER_ROLE: "free"}):
        with pytest.raises(KeyPoolRoleRestricted) as restricted:
            await _send_through_pool(adapter, stream=stream)
        assert not isinstance(restricted.value, KeyPoolEmpty)

        pool._keys[1].cooldown_until = float("inf")
        with pytest.raises(KeyPoolExhausted) as muted:
            await _send_through_pool(adapter, stream=stream)
        assert type(muted.value) is KeyPoolExhausted

        pool.remove_key("sk-reserved")
        with pytest.raises(KeyPoolEmpty, match=_NO_KEY):
            await _send_through_pool(adapter, stream=stream)
    adapter.http.json_post.assert_not_called()
    adapter.http.stream_post.assert_not_called()


@pytest.mark.asyncio
async def test_a_route_pinned_to_a_revoked_key_is_told_what_brings_it_back():
    """A route pinned to one key takes no other, and its refusal says so.

    Disabling or deleting the key a route pins empties that route's pool while
    its provider keeps other keys, and a key added for the provider never
    reaches it (``dynamic_keys.add_key_to_provider``). The operator's text must
    not send them to add a key: it names what does bring the route back,
    re-enabling that key or setting another on the route.
    """
    from serving.adapters import dynamic_keys

    provider = "openai_compat"
    shared = _make_adapter(processor="default", api_keys=["sk-shared"])
    pinned = _make_adapter(processor="default", api_keys=["sk-pinned"])
    dynamic_keys.register_adapter_for_provider(provider, shared)
    dynamic_keys.register_adapter_for_provider(
        provider, pinned, allow_db_key_injection=False, api_key_id="key-row-1"
    )
    # An administrator disables the key the route pins, then adds another.
    assert dynamic_keys.remove_key_from_pools(provider, "sk-pinned") == 1
    assert dynamic_keys.add_key_to_provider(provider, "sk-added") == 1
    assert pinned._key_pool is not None
    assert pinned._key_pool.size() == 0

    with pytest.raises(KeyPoolEmpty) as refused:
        await _send_through_pool(pinned, stream=False)
    assert "A route pinned to one key takes only that key: re-enable it" in str(refused.value)
    assert "set another key on the route in Admin → Routing → Routes" in str(refused.value)
    pinned.http.json_post.assert_not_called()

    # What the text names does bring it back.
    dynamic_keys.add_key_to_provider(provider, "sk-pinned")
    assert pinned._key_pool.acquire(None)[0] == "sk-pinned"


@pytest.mark.asyncio
async def test_streaming_default_processor_preserves_content_after_reasoning_only_chunks():
    """A route-level default override should avoid GLM XML buffering on vLLM streams."""

    async def fake_stream_post(*args, **kwargs):
        yield _make_chunk(delta={"role": "assistant", "content": "", "reasoning_content": None})
        yield _make_chunk(delta={"reasoning_content": "Let me think step by step..."})
        yield _make_chunk(delta={"content": "hi"})
        yield _make_chunk(delta={}, finish_reason="stop")
        yield "data: [DONE]"

    adapter = _make_adapter(processor="default")
    adapter.http.stream_post = fake_stream_post

    chunks = [
        chunk async for chunk in adapter.stream_chat_completion([{"role": "user", "content": "hi"}])
    ]

    assert chunks[-1] == "data: [DONE]\n\n"

    payloads = [json.loads(chunk[6:]) for chunk in chunks[:-1]]
    content = "".join(
        payload["choices"][0]["delta"].get("content", "")
        for payload in payloads
        if payload.get("choices")
    )

    assert content == "hi"
    assert any(
        payload["choices"][0].get("delta", {}).get("reasoning_content")
        for payload in payloads
        if payload.get("choices")
    )
    assert payloads[-1]["choices"][0]["finish_reason"] == "stop"
    assert payloads[-1]["usage"]["completion_tokens"] > 0


@pytest.mark.asyncio
async def test_streaming_clean_eof_without_terminal_signal_is_incomplete():
    """A partial upstream response must not be disguised as a complete answer."""

    async def fake_stream_post(*args, **kwargs):
        yield _make_chunk(delta={"role": "assistant"})
        yield _make_chunk(delta={"content": "partial"})
        # Clean EOF: no finish_reason and no [DONE].

    adapter = _make_adapter(processor="default", api_keys=["sk-one", "sk-two"])
    adapter.http.stream_post = fake_stream_post

    chunks: list[str] = []
    with pytest.raises(aiohttp.ClientError, match=r"ended without.*finish_reason.*\[DONE\]"):
        async for chunk in adapter.stream_chat_completion([{"role": "user", "content": "hi"}]):
            chunks.append(chunk)

    assert chunks
    assert all(chunk.strip() != "data: [DONE]" for chunk in chunks)
    payloads = [json.loads(chunk[6:]) for chunk in chunks]
    assert not any(payload.get("usage") for payload in payloads)
    assert not any(
        choice.get("finish_reason")
        for payload in payloads
        for choice in payload.get("choices") or []
    )
    assert adapter._key_pool is not None
    next_key, lease = adapter._key_pool.acquire("next-request")
    assert next_key == "sk-two"
    adapter._key_pool.release(lease, status_code=200)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "upstream",
    [
        # A finish_reason is sufficient proof of a complete upstream stream: some
        # compatible upstreams omit [DONE] after the terminal chunk.
        pytest.param(
            [
                _make_chunk(delta={"content": "complete"}),
                _make_chunk(delta={}, finish_reason="stop"),
            ],
            id="terminal-finish-reason-without-done",
        ),
        # The upstream [DONE] sentinel remains a sufficient terminal signal.
        pytest.param(
            [_make_chunk(delta={"content": "complete"}), "data: [DONE]"],
            id="done-without-finish-reason",
        ),
    ],
)
async def test_streaming_terminal_signal_remains_compatible(upstream):
    async def fake_stream_post(*args, **kwargs):
        for line in upstream:
            yield line

    adapter = _make_adapter(processor="default")
    adapter.http.stream_post = fake_stream_post

    chunks = [
        chunk async for chunk in adapter.stream_chat_completion([{"role": "user", "content": "hi"}])
    ]

    assert chunks[-1] == "data: [DONE]\n\n"
    final = json.loads(chunks[-2][6:])
    assert final["choices"][0]["finish_reason"] == "stop"


@pytest.mark.asyncio
async def test_streaming_empty_eof_counts_as_key_pool_failure():
    """An empty 2xx body is an incomplete stream and rotates off that key."""

    async def fake_stream_post(*args, **kwargs):
        if False:
            yield ""  # pragma: no cover - make this an empty async generator

    adapter = _make_adapter(processor="default", api_keys=["sk-one", "sk-two"])
    adapter.http.stream_post = fake_stream_post

    with pytest.raises(aiohttp.ClientError, match=r"ended without.*finish_reason.*\[DONE\]"):
        async for _ in adapter.stream_chat_completion([{"role": "user", "content": "hi"}]):
            pass

    assert adapter._key_pool is not None
    next_key, lease = adapter._key_pool.acquire("next-request")
    assert next_key == "sk-two"
    adapter._key_pool.release(lease, status_code=200)


@pytest.mark.asyncio
async def test_streaming_default_processor_preserves_openrouter_reasoning_delta():
    """OpenRouter MiniMax streams reasoning in delta.reasoning before content."""

    async def fake_stream_post(*args, **kwargs):
        yield _make_chunk(delta={"role": "assistant", "content": ""})
        yield _make_chunk(delta={"reasoning": "Thinking..."})
        yield _make_chunk(delta={}, finish_reason="stop")
        yield "data: [DONE]"

    adapter = _make_adapter(processor="default")
    adapter.http.stream_post = fake_stream_post

    chunks = [
        chunk async for chunk in adapter.stream_chat_completion([{"role": "user", "content": "hi"}])
    ]

    payloads = [json.loads(chunk[6:]) for chunk in chunks[:-1]]
    assert any(
        payload["choices"][0].get("delta", {}).get("reasoning") == "Thinking..."
        for payload in payloads
        if payload.get("choices")
    )


@pytest.mark.asyncio
async def test_streaming_think_block_processor_preserves_openrouter_reasoning_delta():
    """MiniMax auto processor must not drop native OpenRouter reasoning fields."""

    async def fake_stream_post(*args, **kwargs):
        yield _make_chunk(delta={"role": "assistant", "content": ""})
        yield _make_chunk(delta={"reasoning": "Thinking..."})
        yield _make_chunk(delta={"thinking": "Still thinking..."})
        yield _make_chunk(delta={}, finish_reason="stop")
        yield "data: [DONE]"

    adapter = _make_adapter(processor="think_block")
    adapter.http.stream_post = fake_stream_post

    chunks = [
        chunk async for chunk in adapter.stream_chat_completion([{"role": "user", "content": "hi"}])
    ]

    payloads = [json.loads(chunk[6:]) for chunk in chunks[:-1]]
    deltas = [
        payload["choices"][0].get("delta", {}) for payload in payloads if payload.get("choices")
    ]
    assert any(delta.get("reasoning") == "Thinking..." for delta in deltas)
    assert any(delta.get("thinking") == "Still thinking..." for delta in deltas)


# --- include_usage_in_stream capability gate tests ---


@pytest.mark.asyncio
async def test_default_profile_streaming_omits_stream_options_by_default():
    """Regression: DEFAULT profile must NOT inject stream_options unless route opts in.

    Some upstreams (Ollama, Chutes, Featherless, openai_compat) strictly validate
    the request body and reject unknown fields. The capability is opt-in per route.
    """

    async def fake_stream_post(*args, **kwargs):
        yield _make_chunk(delta={"content": "hi"})
        yield _make_chunk(delta={}, finish_reason="stop")
        yield "data: [DONE]"

    adapter = _make_adapter(processor=None, provider_profile=None)
    adapter.http.stream_post = MagicMock(side_effect=fake_stream_post)

    _ = [c async for c in adapter.stream_chat_completion([{"role": "user", "content": "hi"}])]

    stream_payload = adapter.http.stream_post.call_args.kwargs["json"]
    assert "stream_options" not in stream_payload


@pytest.mark.asyncio
async def test_default_profile_streaming_includes_stream_options_when_opted_in():
    """When include_usage_in_stream=True, DEFAULT profile sends stream_options."""

    async def fake_stream_post(*args, **kwargs):
        yield _make_chunk(delta={"content": "hi"})
        yield _make_chunk(delta={}, finish_reason="stop")
        yield "data: [DONE]"

    adapter = _make_adapter(processor=None, provider_profile=None, include_usage_in_stream=True)
    adapter.http.stream_post = MagicMock(side_effect=fake_stream_post)

    _ = [c async for c in adapter.stream_chat_completion([{"role": "user", "content": "hi"}])]

    stream_payload = adapter.http.stream_post.call_args.kwargs["json"]
    assert stream_payload["stream_options"] == {"include_usage": True}


# --- fallback usage for tool-call-only streams (no upstream usage chunk) ---


def _final_usage_from_chunks(chunks: list[str]) -> dict:
    """Extract the usage dict from the streamed final chunk."""
    payloads = [
        json.loads(c[6:]) for c in chunks if c.startswith("data: ") and c.strip() != "data: [DONE]"
    ]
    usage_chunks = [p for p in payloads if p.get("usage")]
    assert usage_chunks, "expected a final chunk carrying usage"
    return usage_chunks[-1]["usage"]


@pytest.mark.asyncio
async def test_streaming_native_tool_calls_only_reports_nonzero_completion_tokens():
    """A tool-call-only stream with NO upstream usage must estimate tool tokens.

    Regression: tool-call deltas were never accumulated, so the fallback
    estimate saw an empty string and reported completion_tokens=0.
    """

    async def fake_stream_post(*args, **kwargs):
        yield _make_chunk(
            delta={
                "role": "assistant",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "get_weather", "arguments": ""},
                    }
                ],
            }
        )
        yield _make_chunk(
            delta={
                "tool_calls": [
                    {
                        "index": 0,
                        "function": {"arguments": '{"city": "Paris", "unit": "celsius"}'},
                    }
                ],
            }
        )
        yield _make_chunk(delta={}, finish_reason="tool_calls")
        yield "data: [DONE]"

    # No include_usage_in_stream => provider sends no usage chunk => fallback path.
    adapter = _make_adapter(processor="default", provider_profile=None)
    adapter.http.stream_post = fake_stream_post

    chunks = [
        c async for c in adapter.stream_chat_completion([{"role": "user", "content": "weather?"}])
    ]

    usage = _final_usage_from_chunks(chunks)
    # Exact equality catches double-counting regressions: the accumulated tool
    # text is the concatenated function name + argument deltas, nothing more.
    assert usage["completion_tokens"] == estimate_text_tokens(
        'get_weather{"city": "Paris", "unit": "celsius"}'
    )
    assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"]


@pytest.mark.asyncio
async def test_streaming_glm_xml_flushed_tool_call_reports_nonzero_completion_tokens():
    """GLM XML tool calls surfaced by processor.flush() reach the fallback estimate.

    The GLMProcessor buffers `<tool_call>` XML and only emits the converted
    tool_calls chunk from flush() at end of stream; that chunk must still be
    accumulated for the fallback usage estimate when upstream sends no usage.
    """

    async def fake_stream_post(*args, **kwargs):
        yield _make_chunk(delta={"role": "assistant", "content": "<tool_call>get_weather\n"})
        yield _make_chunk(
            delta={"content": "<arg_key>city</arg_key>\n<arg_value>Paris</arg_value>\n"}
        )
        yield _make_chunk(delta={"content": "</tool_call>"})
        yield _make_chunk(delta={}, finish_reason="stop")
        yield "data: [DONE]"

    adapter = _make_adapter(processor="glm", provider_profile=None)
    adapter.http.stream_post = fake_stream_post

    chunks = [
        c async for c in adapter.stream_chat_completion([{"role": "user", "content": "weather?"}])
    ]

    usage = _final_usage_from_chunks(chunks)
    assert usage["completion_tokens"] > 0
    assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"]


def test_build_fallback_usage_counts_tool_text():
    """`_build_fallback_usage` adds tool-text tokens to the content estimate."""
    adapter = _make_adapter(processor="default", provider_profile=None)

    messages = [{"role": "user", "content": "hi"}]
    content_only = adapter._build_fallback_usage(
        messages=messages,
        total_content="",
        prompt_tokens_override=None,
    )
    tool_text = 'get_weather{"city": "Paris", "unit": "celsius"}'
    with_tools = adapter._build_fallback_usage(
        messages=messages,
        total_content="",
        prompt_tokens_override=None,
        tool_text=tool_text,
    )

    assert content_only["completion_tokens"] == 0
    # Exact equality catches double-counting regressions.
    assert with_tools["completion_tokens"] == estimate_text_tokens(tool_text)
    assert with_tools["total_tokens"] == (
        with_tools["prompt_tokens"] + with_tools["completion_tokens"]
    )


# --- DeepSeek profile usage normalization tests ---


@pytest.mark.asyncio
async def test_deepseek_profile_non_streaming_usage_normalizes_cache_fields():
    """DeepSeek profile converts prompt_cache_hit/miss_tokens to cache_read_tokens and prompt_tokens."""
    response = {
        "choices": [
            {
                "message": {"role": "assistant", "content": "hi"},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 200,
            "completion_tokens": 10,
            "total_tokens": 210,
            "prompt_cache_hit_tokens": 150,
            "prompt_cache_miss_tokens": 50,
        },
    }
    config = ModelConfig(
        id="deepseek-chat",
        name="DeepSeek Chat",
        provider="deepseek",
        base_url="https://api.deepseek.com/v1",
        provider_model_id="deepseek-chat",
        provider_profile="deepseek",
    )
    adapter = OpenAICompatAdapter(config)
    adapter.http = MagicMock()
    adapter.http.json_post_with_retry = AsyncMock(return_value=response)

    result = await adapter.chat_completion([{"role": "user", "content": "hi"}])

    usage = result["usage"]
    # Cache-inclusive: keep upstream prompt_tokens (200 = 150 cache_hit + 50 cache_miss)
    assert usage["prompt_tokens"] == 200
    assert usage["cache_read_tokens"] == 150
    assert usage["completion_tokens"] == 10
    assert usage["total_tokens"] == 210


@pytest.mark.asyncio
async def test_deepseek_profile_streaming_usage_normalizes_cache_fields():
    """Streaming final chunk uses normalized DeepSeek usage, not raw prompt_cache_* fields."""

    async def fake_stream_post(*args, **kwargs):
        yield _make_chunk(delta={"content": "hi"})
        yield _make_chunk(
            delta={},
            finish_reason="stop",
            usage={
                "prompt_tokens": 200,
                "completion_tokens": 2,
                "total_tokens": 202,
                "prompt_cache_hit_tokens": 180,
                "prompt_cache_miss_tokens": 20,
            },
        )
        yield "data: [DONE]"

    config = ModelConfig(
        id="deepseek-chat",
        name="DeepSeek Chat",
        provider="deepseek",
        base_url="https://api.deepseek.com/v1",
        provider_model_id="deepseek-chat",
        provider_profile="deepseek",
    )
    adapter = OpenAICompatAdapter(config)
    adapter.http = MagicMock()
    adapter.http.stream_post = fake_stream_post

    chunks = [c async for c in adapter.stream_chat_completion([{"role": "user", "content": "hi"}])]

    final_payloads = [
        json.loads(c[6:]) for c in chunks[:-1] if c.startswith("data: ") and c != "data: [DONE]\n\n"
    ]
    usage_chunks = [p for p in final_payloads if "usage" in p]
    assert len(usage_chunks) >= 1
    usage = usage_chunks[-1]["usage"]
    # Cache-inclusive: keep upstream prompt_tokens (200 = 180 cache_hit + 20 cache_miss)
    assert usage["prompt_tokens"] == 200
    assert usage["cache_read_tokens"] == 180
    assert "prompt_cache_hit_tokens" not in usage
    assert "prompt_cache_miss_tokens" not in usage


@pytest.mark.asyncio
async def test_minimax_streaming_usage_survives_think_block_processor():
    """MiniMax final usage chunk must survive think-block stripping.

    Regression: MiniMax streams can end with an empty-delta chunk that carries
    usage only. If the ThinkBlockProcessor drops that chunk, the adapter falls
    back to estimated usage and recent requests lose cached token accounting.
    """

    async def fake_stream_post(*args, **kwargs):
        yield _make_chunk(delta={"content": "visible answer"})
        yield _make_chunk(
            delta={},
            finish_reason="stop",
            usage={
                "prompt_tokens": 200,
                "completion_tokens": 12,
                "total_tokens": 212,
                "input_tokens_details": {"cached_tokens": 80},
            },
        )
        yield "data: [DONE]"

    config = ModelConfig(
        id="minimax-m2.7",
        name="MiniMax M2.7",
        provider="minimax",
        base_url="https://api.minimax.io/v1",
        provider_model_id="minimax-m2.7",
        provider_profile="minimax",
        include_usage_in_stream=True,
    )
    adapter = OpenAICompatAdapter(config)
    adapter.http = MagicMock()
    adapter.http.stream_post = fake_stream_post

    chunks = [c async for c in adapter.stream_chat_completion([{"role": "user", "content": "hi"}])]

    payloads = [
        json.loads(c[6:]) for c in chunks[:-1] if c.startswith("data: ") and c != "data: [DONE]\n\n"
    ]
    usage_chunks = [p for p in payloads if "usage" in p]
    assert len(usage_chunks) >= 1

    usage = usage_chunks[-1]["usage"]
    assert usage["prompt_tokens"] == 200
    assert usage["completion_tokens"] == 12
    assert usage["cache_read_tokens"] == 80
    assert "input_tokens_details" not in usage


@pytest.mark.asyncio
async def test_default_profile_preserves_standard_usage():
    """Default profile passes through standard OpenAI usage unchanged."""
    response = {
        "choices": [
            {
                "message": {"role": "assistant", "content": "hi"},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 5,
            "total_tokens": 105,
        },
    }
    adapter = _make_adapter(processor=None, provider_profile=None)
    adapter.http.json_post_with_retry = AsyncMock(return_value=response)

    result = await adapter.chat_completion([{"role": "user", "content": "hi"}])

    usage = result["usage"]
    assert usage["prompt_tokens"] == 100
    assert usage["completion_tokens"] == 5
    assert usage["total_tokens"] == 105


@pytest.mark.asyncio
async def test_deepseek_profile_response_format_only_json_object_no_guided_json():
    """DeepSeek profile forwards only {type: json_object}, never schema/guided_json."""
    response = {
        "choices": [
            {
                "message": {"role": "assistant", "content": "{}"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
    }
    config = ModelConfig(
        id="deepseek-chat",
        name="DeepSeek Chat",
        provider="deepseek",
        base_url="https://api.deepseek.com/v1",
        provider_model_id="deepseek-chat",
        provider_profile="deepseek",
        supports_structured_output=True,
    )
    adapter = OpenAICompatAdapter(config)
    mock_post = AsyncMock(return_value=response)
    adapter.http = MagicMock()
    adapter.http.json_post_with_retry = mock_post

    await adapter.chat_completion(
        [{"role": "user", "content": "hi"}],
        response_format={
            "type": "json_object",
            "schema": {"type": "object", "properties": {"x": {}}},
        },
    )

    call_kwargs = mock_post.call_args.kwargs
    payload = call_kwargs["json"]
    assert payload["response_format"] == {"type": "json_object"}
    assert "guided_json" not in payload
    assert "schema" not in payload.get("response_format", {})


@pytest.mark.asyncio
async def test_deepseek_profile_omits_non_json_object_response_format():
    """DeepSeek profile omits response_format when type is not json_object."""
    response = {
        "choices": [
            {
                "message": {"role": "assistant", "content": "hi"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
    }
    config = ModelConfig(
        id="deepseek-chat",
        name="DeepSeek Chat",
        provider="deepseek",
        base_url="https://api.deepseek.com/v1",
        provider_model_id="deepseek-chat",
        provider_profile="deepseek",
        supports_structured_output=True,
    )
    adapter = OpenAICompatAdapter(config)
    mock_post = AsyncMock(return_value=response)
    adapter.http = MagicMock()
    adapter.http.json_post_with_retry = mock_post

    await adapter.chat_completion(
        [{"role": "user", "content": "hi"}],
        response_format={"type": "json_schema", "schema": {"type": "object"}},
    )

    payload = mock_post.call_args.kwargs["json"]
    assert "response_format" not in payload


@pytest.mark.asyncio
async def test_zai_profile_uses_chat_path_and_forwards_supported_extra_params():
    """ZAI-compatible routes can override the chat path and pass through GLM params."""
    response = {
        "choices": [
            {
                "message": {"role": "assistant", "content": "hi"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
    }
    config = ModelConfig(
        id="glm-5",
        name="GLM-5",
        provider="zai",
        base_url="https://api.z.ai/api/paas/v4",
        provider_model_id="glm-5",
        provider_profile="zai",
        chat_path="/chat/completions",
        supported_params=[
            "temperature",
            "top_p",
            "max_tokens",
            "thinking",
            "tool_stream",
        ],
    )
    adapter = OpenAICompatAdapter(config)
    mock_post = AsyncMock(return_value=response)
    adapter.http = MagicMock()
    adapter.http.json_post_with_retry = mock_post

    await adapter.chat_completion(
        [{"role": "user", "content": "hi"}],
        thinking={"type": "enabled"},
        tool_stream=True,
    )

    call_kwargs = mock_post.call_args.kwargs
    assert call_kwargs["url"] == "https://api.z.ai/api/paas/v4/chat/completions"
    assert call_kwargs["json"]["thinking"] == {"type": "enabled"}
    assert call_kwargs["json"]["tool_stream"] is True


@pytest.mark.asyncio
async def test_reasoning_effort_forwarded_when_supported():
    response = {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 1234567890,
        "model": "gpt-5.5",
        "choices": [
            {
                "message": {"role": "assistant", "content": "hi"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
    }
    config = ModelConfig(
        id="gpt-5.5",
        name="GPT-5.5",
        provider="cliproxy",
        base_url="http://cliproxy.local/v1",
        provider_model_id="gpt-5.5",
        supported_params=["max_tokens", "reasoning_effort"],
    )
    adapter = OpenAICompatAdapter(config)
    mock_post = AsyncMock(return_value=response)
    adapter.http = MagicMock()
    adapter.http.json_post_with_retry = mock_post

    await adapter.chat_completion(
        [{"role": "user", "content": "hi"}],
        reasoning_effort="high",
    )

    call_kwargs = mock_post.call_args.kwargs
    assert call_kwargs["url"] == "http://cliproxy.local/v1/chat/completions"
    assert call_kwargs["json"]["reasoning_effort"] == "high"


@pytest.mark.asyncio
async def test_extra_body_defaults_are_forwarded_to_non_streaming_requests():
    response = {
        "choices": [
            {
                "message": {"role": "assistant", "content": "42"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11},
    }
    adapter = _make_adapter(
        processor="default",
        extra_body={"chat_template_kwargs": {"enable_thinking": False}},
    )
    mock_post = AsyncMock(return_value=response)
    adapter._post_with_pool = mock_post

    await adapter.chat_completion(
        [{"role": "user", "content": "What is 17 + 25?"}],
        temperature=0,
    )

    payload = mock_post.call_args.args[1]
    assert payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert payload["temperature"] == 0


@pytest.mark.asyncio
async def test_kimi_profile_drops_top_p_from_non_streaming_payload():
    """Kimi's coding endpoint 400s any top_p != 0.95; the gateway omits it."""
    response = {
        "choices": [{"message": {"role": "assistant", "content": "42"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11},
    }
    adapter = _make_adapter(processor="default", provider_profile="kimi")
    mock_post = AsyncMock(return_value=response)
    adapter._post_with_pool = mock_post

    await adapter.chat_completion(
        [{"role": "user", "content": "hi"}],
        temperature=0.7,
        top_p=1.0,
    )

    payload = mock_post.call_args.args[1]
    assert "top_p" not in payload
    assert payload["temperature"] == 0.7


@pytest.mark.asyncio
async def test_kimi_profile_drops_top_p_from_streaming_payload():
    sent_payloads = []

    async def fake_stream_post(*args, **kwargs):
        sent_payloads.append(kwargs["json"])
        yield _make_chunk(delta={"content": "hi"}, finish_reason="stop")
        yield "data: [DONE]"

    adapter = _make_adapter(processor="default", provider_profile="kimi")
    adapter.http.stream_post = fake_stream_post

    _ = [
        c
        async for c in adapter.stream_chat_completion(
            [{"role": "user", "content": "hi"}], temperature=0.7, top_p=1.0
        )
    ]

    assert "top_p" not in sent_payloads[0]
    assert sent_payloads[0]["temperature"] == 0.7


@pytest.mark.asyncio
async def test_extra_body_defaults_are_forwarded_to_streaming_requests():
    captured_payload: dict = {}

    async def fake_stream_post(*, url, json, headers, timeout):
        captured_payload.update(json)
        yield _make_chunk(delta={"role": "assistant", "content": "42"})
        yield _make_chunk(delta={}, finish_reason="stop")
        yield "data: [DONE]"

    adapter = _make_adapter(
        processor="default",
        extra_body={"chat_template_kwargs": {"enable_thinking": False}},
    )
    adapter.http.stream_post = fake_stream_post

    chunks = [
        chunk
        async for chunk in adapter.stream_chat_completion(
            [{"role": "user", "content": "What is 17 + 25?"}],
            temperature=0,
        )
    ]

    assert chunks[-1] == "data: [DONE]\n\n"
    assert captured_payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert captured_payload["stream"] is True
    assert captured_payload["temperature"] == 0


# --- get_processor factory tests ---


class TestGetProcessorAutoDetect:
    """GLM models should no longer auto-select GLMProcessor."""

    @pytest.mark.parametrize(
        ("model_id", "processor_cls"),
        [
            pytest.param("glm-4.7-flash", DefaultProcessor, id="glm-model-returns-default"),
            pytest.param(
                "qwen3-coder-30b", QwenCoderProcessor, id="qwen-coder-still-auto-detected"
            ),
            pytest.param("minimax-m2.7", ThinkBlockProcessor, id="minimax-still-auto-detected"),
            pytest.param("some-random-model", DefaultProcessor, id="unknown-model-returns-default"),
        ],
    )
    def test_auto_detects_processor(self, model_id, processor_cls):
        assert isinstance(get_processor(model_id), processor_cls)


class TestGetProcessorOverride:
    """Explicit override bypasses auto-detection."""

    @pytest.mark.parametrize(
        ("model_id", "override", "processor_cls"),
        [
            pytest.param("glm-4.7-flash", "default", DefaultProcessor, id="default"),
            pytest.param("some-model", "glm", GLMProcessor, id="glm"),
            pytest.param(None, "qwen_coder", QwenCoderProcessor, id="qwen-coder"),
            pytest.param(None, "think_block", ThinkBlockProcessor, id="think-block"),
            pytest.param(
                None, "reasoning_extract", ReasoningExtractProcessor, id="reasoning-extract"
            ),
        ],
    )
    def test_override_selects_processor(self, model_id, override, processor_cls):
        assert isinstance(get_processor(model_id, override=override), processor_cls)

    def test_invalid_override_raises(self):
        with pytest.raises(ValueError, match="Unknown processor override"):
            get_processor("glm-4.7-flash", override="nonexistent")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "finish_reason", "expected"),
    [
        # C13: saw_tool_calls must not overwrite a 'length' finish_reason as 'tool_calls'.
        pytest.param('{"a":', "length", "length", id="truncated-at-max-tokens-keeps-length"),
        # C13: the known 'provider streams tool_calls but reports stop' quirk still normalizes.
        pytest.param("{}", "stop", "tool_calls", id="stop-finish-normalized-to-tool-calls"),
    ],
)
async def test_streaming_tool_call_finish_reason(arguments, finish_reason, expected):
    async def fake_stream_post(*args, **kwargs):
        yield _make_chunk(
            delta={
                "role": "assistant",
                "tool_calls": [
                    {"index": 0, "id": "c1", "function": {"name": "write", "arguments": arguments}}
                ],
            }
        )
        yield _make_chunk(delta={}, finish_reason=finish_reason)
        yield "data: [DONE]"

    adapter = _make_adapter(processor="default")
    adapter.http.stream_post = fake_stream_post

    chunks = [
        chunk async for chunk in adapter.stream_chat_completion([{"role": "user", "content": "hi"}])
    ]
    payloads = [json.loads(chunk[6:]) for chunk in chunks if chunk.strip() != "data: [DONE]"]
    final = payloads[-1]
    assert final["choices"][0]["finish_reason"] == expected


@pytest.mark.asyncio
async def test_single_key_completion_does_not_retry():
    """P2: the no-pool completion POST uses retries=1 (one attempt), never re-sending a generation."""
    from unittest.mock import AsyncMock

    adapter = _make_adapter(processor="default")  # no api_keys -> single-key path
    response = {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "model": "glm-4.7-flash",
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
    }
    mock = AsyncMock(return_value=response)
    adapter.http.json_post_with_retry = mock
    await adapter.chat_completion([{"role": "user", "content": "hi"}])
    assert mock.await_count == 1
    assert mock.call_args.kwargs["retries"] == 1


@pytest.mark.asyncio
async def test_streaming_reasoning_extract_lifts_mm_think_into_reasoning_channel():
    """MiniMax-M3 streams <mm:think> tags in content.

    The reasoning_extract processor must lift the tagged text into
    delta.reasoning_content and leave content as the clean answer, with no tag
    text leaking into either channel.
    """

    async def fake_stream_post(*args, **kwargs):
        yield _make_chunk(delta={"role": "assistant", "content": ""})
        yield _make_chunk(delta={"content": "<mm:think>"})
        yield _make_chunk(delta={"content": "add 17 and 25 "})
        yield _make_chunk(delta={"content": "= 42"})
        yield _make_chunk(delta={"content": "</mm:think>"})
        yield _make_chunk(delta={"content": "The answer is 42."})
        yield _make_chunk(delta={}, finish_reason="stop")
        yield "data: [DONE]"

    adapter = _make_adapter(processor="reasoning_extract")
    adapter.http.stream_post = fake_stream_post

    chunks = [
        chunk async for chunk in adapter.stream_chat_completion([{"role": "user", "content": "hi"}])
    ]

    payloads = [
        json.loads(c[6:]) for c in chunks if c.startswith("data: ") and c.strip() != "data: [DONE]"
    ]
    deltas = [p["choices"][0].get("delta", {}) for p in payloads if p.get("choices")]
    reasoning = "".join(d.get("reasoning_content", "") or "" for d in deltas)
    content = "".join(d.get("content", "") or "" for d in deltas)

    assert reasoning == "add 17 and 25 = 42"
    assert content == "The answer is 42."
    assert "<mm:think>" not in content and "</mm:think>" not in content
    assert "<mm:think>" not in reasoning and "</mm:think>" not in reasoning


# ---------------------------------------------------------------------------
# GLM tool XML: keys and values must not desynchronize


def _glm_args(xml: str) -> dict:
    from serving.adapters.processors import GLMProcessor

    calls = GLMProcessor()._parse_glm_tool_xml(xml)
    assert calls, f"no tool calls parsed from {xml!r}"
    return json.loads(calls[0]["function"]["arguments"])


def test_glm_tool_xml_parses_ordinary_arguments():
    args = _glm_args(
        "<tool_call>get_weather\n"
        "<arg_key>city</arg_key><arg_value>Paris</arg_value>"
        "<arg_key>unit</arg_key><arg_value>celsius</arg_value>"
        "</tool_call>"
    )
    assert args == {"city": "Paris", "unit": "celsius"}


def test_glm_tool_xml_survives_a_marker_inside_a_value():
    """A value may legitimately contain the marker text.

    Keys and values were harvested by two independent re.findall scans and
    zipped with strict=False. The key scan picked up the nested marker while
    the value scan did not, so the lists came out different lengths and every
    later pair shifted -- binding argument names to the wrong values, and
    dropping the last argument entirely, with no error anywhere.
    """
    args = _glm_args(
        "<tool_call>run\n"
        '<arg_key>cmd</arg_key><arg_value>echo "<arg_key>x</arg_key>"</arg_value>'
        "<arg_key>dir</arg_key><arg_value>/tmp</arg_value>"
        "</tool_call>"
    )
    assert args["dir"] == "/tmp"
    assert args["cmd"] == 'echo "<arg_key>x</arg_key>"'
    assert "x" not in args


def test_glm_tool_xml_still_json_decodes_structured_values():
    args = _glm_args(
        "<tool_call>run\n"
        '<arg_key>argv</arg_key><arg_value>["bash", "-lc", "ls"]</arg_value>'
        "</tool_call>"
    )
    assert args == {"argv": ["bash", "-lc", "ls"]}
