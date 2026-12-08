"""Unit tests for OpenRouter adapter, parser, profile, and UsageInfo extension."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from serving.adapters.base import ModelConfig, UsageInfo
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.adapters.openrouter import OpenRouterAdapter
from serving.adapters.profiles import (
    ProviderProfile,
    get_usage_normalizer,
    normalize_usage_openrouter,
)
from serving.adapters.upstream_limiter import UpstreamSlot


def test_usage_info_default_upstream_cost_is_none() -> None:
    info = UsageInfo(prompt_tokens=10, completion_tokens=5, total_tokens=15)
    assert info.upstream_cost_usd is None


def test_usage_info_to_dict_omits_upstream_cost() -> None:
    info = UsageInfo(
        prompt_tokens=10,
        completion_tokens=5,
        total_tokens=15,
        upstream_cost_usd=0.00342,
    )
    d = info.to_dict()
    assert "upstream_cost_usd" not in d
    assert d == {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}


def test_model_config_default_openrouter_pinned_provider_is_none() -> None:
    cfg = ModelConfig(id="m", name="M", provider="openrouter", base_url="https://x")
    assert cfg.openrouter_pinned_provider is None


def test_model_config_accepts_openrouter_pinned_provider() -> None:
    cfg = ModelConfig(
        id="m",
        name="M",
        provider="openrouter",
        base_url="https://x",
        openrouter_pinned_provider="deepinfra",
    )
    assert cfg.openrouter_pinned_provider == "deepinfra"


def test_provider_profile_has_openrouter() -> None:
    assert ProviderProfile("openrouter") is ProviderProfile.OPENROUTER


def test_normalize_usage_openrouter_with_cost_and_cached_tokens() -> None:
    info = normalize_usage_openrouter(
        {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "total_tokens": 150,
            "cost": 0.00342,
            "prompt_tokens_details": {"cached_tokens": 30},
        }
    )
    assert info.prompt_tokens == 100
    assert info.completion_tokens == 50
    assert info.total_tokens == 150
    assert info.cache_read_tokens == 30
    assert info.upstream_cost_usd == 0.00342


def test_normalize_usage_openrouter_without_cost() -> None:
    info = normalize_usage_openrouter(
        {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
    )
    assert info.upstream_cost_usd is None
    assert info.cache_read_tokens == 0


def test_normalize_usage_openrouter_handles_flat_cache_field() -> None:
    """When OpenRouter (or its upstream) returns cache_read_tokens flat, use it."""
    info = normalize_usage_openrouter(
        {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "total_tokens": 150,
            "cache_read_tokens": 25,
        }
    )
    assert info.cache_read_tokens == 25


def test_get_usage_normalizer_returns_openrouter_normalizer() -> None:
    normalizer = get_usage_normalizer(ProviderProfile.OPENROUTER)
    info = normalizer({"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2, "cost": 0.5})
    assert info.upstream_cost_usd == 0.5


def test_normalize_usage_openrouter_string_cost_is_parsed() -> None:
    """A string-encoded numeric cost (rare but possible from proxies) is parsed."""
    info = normalize_usage_openrouter(
        {
            "prompt_tokens": 1,
            "completion_tokens": 1,
            "total_tokens": 2,
            "cost": "0.00342",
        }
    )
    assert info.upstream_cost_usd == 0.00342


def test_normalize_usage_openrouter_non_numeric_cost_is_dropped(caplog) -> None:
    """A non-numeric cost (e.g. dict, garbage string) is dropped with a warning."""
    import logging

    with caplog.at_level(logging.WARNING):
        info = normalize_usage_openrouter(
            {
                "prompt_tokens": 1,
                "completion_tokens": 1,
                "total_tokens": 2,
                "cost": "not-a-number",
            }
        )
    assert info.upstream_cost_usd is None
    assert any("non-numeric cost" in rec.message for rec in caplog.records)


def test_normalize_usage_openrouter_negative_cost_is_dropped(caplog) -> None:
    """A negative cost is dropped with a warning (defensive against bad upstream data)."""
    import logging

    with caplog.at_level(logging.WARNING):
        info = normalize_usage_openrouter(
            {
                "prompt_tokens": 1,
                "completion_tokens": 1,
                "total_tokens": 2,
                "cost": -1.5,
            }
        )
    assert info.upstream_cost_usd is None
    assert any("negative cost" in rec.message for rec in caplog.records)


def test_normalize_usage_openrouter_rejects_nan_cost(caplog) -> None:
    import logging

    with caplog.at_level(logging.WARNING):
        info = normalize_usage_openrouter(
            {
                "prompt_tokens": 1,
                "completion_tokens": 1,
                "total_tokens": 2,
                "cost": float("nan"),
            }
        )
    assert info.upstream_cost_usd is None
    assert any("non-finite cost" in rec.message for rec in caplog.records)


def test_normalize_usage_openrouter_rejects_inf_cost(caplog) -> None:
    import logging

    with caplog.at_level(logging.WARNING):
        info = normalize_usage_openrouter(
            {
                "prompt_tokens": 1,
                "completion_tokens": 1,
                "total_tokens": 2,
                "cost": float("inf"),
            }
        )
    assert info.upstream_cost_usd is None
    assert any("non-finite cost" in rec.message for rec in caplog.records)


def _make_compat_cfg(**overrides: Any) -> ModelConfig:
    base: dict[str, Any] = {
        "id": "dummy-model",
        "name": "Dummy",
        "provider": "openai_compat",
        "base_url": "https://example.test/v1",
        "api_key": "sk-test",
        "provider_model_id": "dummy-upstream",
        "supports_tools": False,
        "supports_structured_output": False,
        "supported_params": ["temperature", "top_p", "max_tokens"],
    }
    base.update(overrides)
    return ModelConfig(**base)


def test_augment_payload_default_is_noop() -> None:
    cfg = _make_compat_cfg()
    adapter = OpenAICompatAdapter(cfg)
    payload = {"model": "x", "messages": []}
    out = adapter._augment_payload(dict(payload), stream=False)
    assert out == payload


def test_build_final_chunk_omits_upstream_cost_when_usage_info_none() -> None:
    """When usage_info is None (the default), no upstream_cost_usd in _routing."""
    cfg = _make_compat_cfg()
    adapter = OpenAICompatAdapter(cfg)
    chunk_str = adapter._build_final_chunk(
        usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        finish_reason="stop",
    )
    # SSE chunk format: "data: {...}\n\n" — strip prefix and parse JSON
    assert chunk_str.startswith("data: ")
    payload = json.loads(chunk_str[len("data: ") :].strip())
    routing = payload["_routing"]
    assert "provider" in routing
    assert "base_url" in routing
    assert "endpoint_id" in routing
    assert "upstream_cost_usd" not in routing


def test_build_final_chunk_omits_upstream_cost_when_cost_field_none() -> None:
    """When usage_info has cost=None, key is omitted."""
    cfg = _make_compat_cfg()
    adapter = OpenAICompatAdapter(cfg)
    info = UsageInfo(prompt_tokens=10, completion_tokens=5, total_tokens=15)
    chunk_str = adapter._build_final_chunk(
        usage=info.to_dict(),
        finish_reason="stop",
        usage_info=info,
    )
    payload = json.loads(chunk_str[len("data: ") :].strip())
    assert "upstream_cost_usd" not in payload["_routing"]


def test_build_final_chunk_includes_upstream_cost_when_set() -> None:
    """When usage_info carries a positive cost, _routing includes it."""
    cfg = _make_compat_cfg()
    adapter = OpenAICompatAdapter(cfg)
    info = UsageInfo(
        prompt_tokens=100,
        completion_tokens=50,
        total_tokens=150,
        upstream_cost_usd=0.00342,
    )
    chunk_str = adapter._build_final_chunk(
        usage=info.to_dict(),
        finish_reason="stop",
        usage_info=info,
    )
    payload = json.loads(chunk_str[len("data: ") :].strip())
    assert payload["_routing"]["upstream_cost_usd"] == 0.00342
    # And the existing keys are still present
    assert payload["_routing"]["provider"] == cfg.provider
    assert payload["_routing"]["base_url"] == cfg.base_url


def _make_or_cfg(
    *,
    pinned: str | None = None,
    sort: str | None = None,
) -> ModelConfig:
    return ModelConfig(
        id="or-model",
        name="OR Model",
        provider="openrouter",
        base_url="https://openrouter.ai/api/v1",
        api_key="sk-or-test",
        provider_model_id="meta-llama/llama-3.3-70b-instruct",
        supports_tools=False,
        supports_structured_output=False,
        supported_params=["temperature", "top_p", "max_tokens"],
        provider_profile="openrouter",
        openrouter_pinned_provider=pinned,
        openrouter_sort=sort,
    )


def test_openrouter_adapter_attribution_headers() -> None:
    adapter = OpenRouterAdapter(_make_or_cfg())
    headers = adapter._build_headers()
    # Attribution follows the site identity: unconfigured, it is the product
    # name with no borrowed URL — a third-party deployment must never appear
    # under another operator's OpenRouter attribution. With no public URL
    # declared, the referer header is omitted rather than sent empty.
    assert "HTTP-Referer" not in headers
    assert headers["X-Title"] == "HybridInference"
    assert headers["Authorization"] == "Bearer sk-or-test"


def test_openrouter_adapter_payload_no_pin() -> None:
    adapter = OpenRouterAdapter(_make_or_cfg(pinned=None))
    payload = adapter._augment_payload(
        {"model": "x", "messages": [{"role": "user", "content": "hi"}]},
        stream=False,
    )
    assert payload["usage"] == {"include": True}
    assert "provider" not in payload
    assert "stream_options" not in payload


def test_openrouter_adapter_payload_with_pin() -> None:
    adapter = OpenRouterAdapter(_make_or_cfg(pinned="deepinfra"))
    payload = adapter._augment_payload(
        {"model": "x", "messages": []},
        stream=False,
    )
    assert payload["provider"] == {"order": ["deepinfra"], "allow_fallbacks": False}


def test_openrouter_adapter_payload_with_sort() -> None:
    adapter = OpenRouterAdapter(_make_or_cfg(sort="throughput"))
    payload = adapter._augment_payload(
        {"model": "x", "messages": []},
        stream=False,
    )
    assert payload["provider"] == {"sort": "throughput"}


def test_openrouter_adapter_streaming_payload_includes_stream_options() -> None:
    adapter = OpenRouterAdapter(_make_or_cfg())
    payload = adapter._augment_payload(
        {"model": "x", "messages": [], "stream": True},
        stream=True,
    )
    assert payload["stream_options"] == {"include_usage": True}
    assert payload["usage"] == {"include": True}


def test_openrouter_adapter_does_not_overwrite_existing_stream_options() -> None:
    adapter = OpenRouterAdapter(_make_or_cfg())
    payload = adapter._augment_payload(
        {"messages": [], "stream": True, "stream_options": {"foo": "bar"}},
        stream=True,
    )
    assert payload["stream_options"] == {"foo": "bar", "include_usage": True}


@pytest.mark.asyncio
async def test_openrouter_adapter_chat_completion_threads_upstream_cost() -> None:
    """Non-stream response carries upstream_cost_usd in the _routing block."""
    adapter = OpenRouterAdapter(_make_or_cfg(pinned="deepinfra"))
    upstream_response = {
        "id": "x",
        "choices": [
            {
                "message": {"role": "assistant", "content": "hi"},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "total_tokens": 150,
            "cost": 0.00342,
        },
    }
    with patch.object(
        adapter, "_post_with_pool", AsyncMock(return_value=upstream_response)
    ) as mock_post:
        result = await adapter.chat_completion([{"role": "user", "content": "hi"}])
    # _routing carries the cost
    assert result["_routing"]["upstream_cost_usd"] == 0.00342
    assert result["_routing"]["provider"] == "openrouter"
    assert result["_routing"]["base_url"] == "https://openrouter.ai/api/v1"
    # Outbound payload had OpenRouter-specific fields
    sent_payload = (
        mock_post.call_args[0][1]
        if mock_post.call_args.args
        else mock_post.call_args.kwargs.get("payload") or mock_post.call_args.kwargs["json"]
    )
    assert sent_payload["usage"] == {"include": True}
    assert sent_payload["provider"] == {"order": ["deepinfra"], "allow_fallbacks": False}


@pytest.mark.asyncio
async def test_openrouter_adapter_chat_completion_omits_cost_when_absent() -> None:
    """When OpenRouter doesn't return cost, _routing has no upstream_cost_usd key."""
    adapter = OpenRouterAdapter(_make_or_cfg())
    upstream_response = {
        "id": "x",
        "choices": [
            {
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }
    with patch.object(adapter, "_post_with_pool", AsyncMock(return_value=upstream_response)):
        result = await adapter.chat_completion([{"role": "user", "content": "hi"}])
    assert "upstream_cost_usd" not in result["_routing"]


def test_openrouter_adapter_endpoint_id_distinct_per_pin() -> None:
    """Distinct pinned providers must produce distinct endpoint_ids.

    Verifies the property by going through the registry's _make_provider_id
    with the raw bracketed kind string.
    """
    from serving.servers.registry import _make_provider_id

    base = "https://openrouter.ai/api/v1"
    id_bare = _make_provider_id("llama-3.3-70b", "openrouter", base)
    id_di = _make_provider_id("llama-3.3-70b", "openrouter[deepinfra]", base)
    id_fw = _make_provider_id("llama-3.3-70b", "openrouter[fireworks]", base)
    assert id_bare != id_di
    assert id_di != id_fw
    assert id_bare != id_fw


@pytest.mark.asyncio
async def test_non_or_adapter_response_has_no_routing_block() -> None:
    """Non-OpenRouter OAI-compat adapters must NOT attach a _routing block to non-stream responses."""
    cfg = _make_compat_cfg()
    adapter = OpenAICompatAdapter(cfg)
    upstream_response = {
        "id": "x",
        "choices": [
            {
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }
    with patch.object(adapter, "_post_with_pool", AsyncMock(return_value=upstream_response)):
        result = await adapter.chat_completion([{"role": "user", "content": "hi"}])
    assert "_routing" not in result


@pytest.mark.asyncio
async def test_openrouter_adapter_stream_threads_upstream_cost() -> None:
    """End-to-end mocked stream: final _routing chunk carries upstream_cost_usd."""
    import json as _json

    adapter = OpenRouterAdapter(_make_or_cfg(pinned="deepinfra"))

    async def fake_stream():
        # Content delta
        yield 'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":null}]}\n\n'
        # Final chunk with usage including OpenRouter cost
        yield 'data: {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":5,"completion_tokens":2,"total_tokens":7,"cost":0.000123}}\n\n'
        yield "data: [DONE]\n\n"

    async def fake_open_stream(url, payload, timeout=None):
        # Drive the parent's _open_stream_with_pool contract:
        # yields exactly one (stream_iter, lease, first_chunk, slot).
        gen = fake_stream()
        first = await gen.__anext__()
        yield gen, None, first, UpstreamSlot(None)

    with patch.object(adapter, "_open_stream_with_pool", fake_open_stream):
        chunks: list[str] = []
        async for chunk in adapter.stream_chat_completion(
            [{"role": "user", "content": "hi"}],
            max_tokens=8,
        ):
            chunks.append(chunk)

    # Locate the final SSE chunk that carries _routing
    routing_chunks = [c for c in chunks if '"_routing"' in c]
    assert routing_chunks, f"No chunk with _routing found in: {chunks}"
    final = routing_chunks[-1]
    # SSE format: "data: {...}\n\n"
    assert final.startswith("data: ")
    payload = _json.loads(final[len("data: ") :].strip())
    assert payload["_routing"]["upstream_cost_usd"] == 0.000123
    assert payload["_routing"]["provider"] == "openrouter"
    assert payload["_routing"]["base_url"] == "https://openrouter.ai/api/v1"


def test_normalize_usage_openrouter_emits_one_warning_per_bad_cost(caplog) -> None:
    """OpenRouter adapter should call the normalizer exactly once per response,
    so a malformed cost only logs one warning, not two."""
    import logging

    adapter = OpenRouterAdapter(_make_or_cfg())
    upstream_response = {
        "id": "x",
        "choices": [
            {
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 1,
            "completion_tokens": 1,
            "total_tokens": 2,
            "cost": "garbage",
        },
    }
    with caplog.at_level(logging.WARNING):
        # Use the underlying parser directly — chat_completion would call HTTP.
        adapter._parse_completion_response(upstream_response)
    bad_cost_warnings = [r for r in caplog.records if "non-numeric cost" in r.message]
    assert len(bad_cost_warnings) == 1, (
        f"Expected 1 warning, got {len(bad_cost_warnings)}: {bad_cost_warnings}"
    )


@pytest.mark.parametrize(
    "routing_info,expected",
    [
        (None, None),
        ({}, None),
        ({"provider": "openrouter"}, None),
        ({"provider": "openrouter", "upstream_cost_usd": 0.005}, 0.005),
        ({"upstream_cost_usd": 0.0}, 0.0),  # zero is valid, should not be coerced to None
    ],
)
def test_completions_upstream_cost_extraction_invariant(routing_info, expected) -> None:
    """Lock in the expression used in completions.py:751 and :943 that pulls
    upstream_cost_usd off routing_info safely for both None and missing-key cases."""
    actual = (routing_info or {}).get("upstream_cost_usd")
    assert actual == expected


# ---------------------------------------------------------------------------
# A 200 is not a completion


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"choices": []}, "no choices"),
        ({}, "no choices"),
        ({"choices": None}, "no choices"),
        ({"error": {"message": "upstream exploded"}}, "upstream exploded"),
        ({"choices": ["not-an-object"]}, "non-object choice"),
        ({"choices": [{"finish_reason": "stop"}]}, "no message object"),
    ],
)
def test_compat_parse_rejects_a_200_that_carries_no_completion(body, expected) -> None:
    """Azure-style filters and proxied upstream errors answer 200 without choices.

    Indexing straight into choices[0]["message"] turned those into a bare
    "list index out of range" with no provider, status or upstream text.
    """
    adapter = OpenAICompatAdapter(_make_compat_cfg())
    with pytest.raises(ValueError, match=expected):
        adapter._parse_completion_response(body)


def test_openrouter_parse_rejects_a_200_that_carries_no_completion() -> None:
    """The OpenRouter override repeats the base parser and needs the same guard."""
    adapter = OpenRouterAdapter(_make_compat_cfg(provider="openrouter"))
    with pytest.raises(ValueError, match="no choices"):
        adapter._parse_completion_response({"choices": [], "error": {"code": 502}})


def test_compat_parse_accepts_a_legacy_text_choice() -> None:
    """A `text` choice carries content; do not fail a response we can read."""
    adapter = OpenAICompatAdapter(_make_compat_cfg())
    out = adapter._parse_completion_response(
        {"choices": [{"text": "hello", "finish_reason": "stop"}]}
    )
    assert out["choices"][0]["message"]["content"] == "hello"


@pytest.mark.asyncio
async def test_openrouter_adapter_chat_completion_threads_openrouter_provider() -> None:
    """Non-stream OpenRouter response records the actual served sub-provider in _routing."""
    adapter = OpenRouterAdapter(_make_or_cfg())
    upstream_response = {
        "id": "gen-or-1",
        "provider": "DeepInfra",
        "choices": [
            {
                "message": {"role": "assistant", "content": "hi"},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "total_tokens": 150,
            "cost": 0.00342,
        },
    }
    with patch.object(adapter, "_post_with_pool", AsyncMock(return_value=upstream_response)):
        result = await adapter.chat_completion([{"role": "user", "content": "hi"}])
    assert result["_routing"]["upstream_cost_usd"] == 0.00342
    assert result["_routing"]["openrouter_provider"] == "DeepInfra"


@pytest.mark.asyncio
async def test_openrouter_adapter_stream_threads_openrouter_provider() -> None:
    """Streamed OpenRouter frames record the actual served sub-provider in the final _routing."""
    adapter = OpenRouterAdapter(_make_or_cfg())

    async def fake_stream():
        yield (
            'data: {"provider":"Together","choices":['
            '{"delta":{"content":"hi"},"finish_reason":null}]}\n\n'
        )
        yield (
            'data: {"provider":"Together","choices":[{"delta":{},"finish_reason":"stop"}],'
            '"usage":{"prompt_tokens":5,"completion_tokens":2,"total_tokens":7,"cost":0.000123}}\n\n'
        )
        yield "data: [DONE]\n\n"

    async def fake_open_stream(url, payload, timeout=None):
        gen = fake_stream()
        first = await gen.__anext__()
        yield gen, None, first, UpstreamSlot(None)

    with patch.object(adapter, "_open_stream_with_pool", fake_open_stream):
        chunks = [
            chunk
            async for chunk in adapter.stream_chat_completion(
                [{"role": "user", "content": "hi"}],
                max_tokens=8,
            )
        ]

    routing_chunks = [c for c in chunks if '"_routing"' in c]
    assert routing_chunks
    payload = json.loads(routing_chunks[-1][len("data: ") :].strip())
    assert payload["_routing"]["upstream_cost_usd"] == 0.000123
    assert payload["_routing"]["openrouter_provider"] == "Together"


def test_non_openrouter_build_final_chunk_ignores_upstream_provider() -> None:
    """Plain OpenAICompatAdapter must not stamp openrouter_provider even if upstream sends provider."""
    adapter = OpenAICompatAdapter(_make_compat_cfg())
    chunk_str = adapter._build_final_chunk(
        usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        finish_reason="stop",
        upstream_provider="SomeProxy",
    )
    payload = json.loads(chunk_str[len("data: ") :].strip())
    assert "openrouter_provider" not in payload["_routing"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("strategy", ["fixed", "routewise"])
async def test_completions_preserves_openrouter_upstream_cost_and_provider_under_billing(
    monkeypatch, stream: bool, strategy: str
) -> None:
    """CostTracker billing must not overwrite OpenRouter's usage.cost in api_logs."""
    import asyncio
    from unittest.mock import ANY

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from routing.model_router_registry import ModelRouterRegistry
    from routing.routers import FixedRouter
    from serving.servers.auth import verify_api_key
    from serving.servers.deps import AppServices
    from serving.servers.routers import completions
    from serving.servers.routers.completions_cost import CostTracker, PricingLookup

    mock_log_store = AsyncMock()

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    cfg = ModelConfig(
        id="glm-5.3-flash",
        name="GLM 5.3 Flash",
        provider="openrouter",
        endpoint_id="glm-5.3-flash:openrouter:deepinfra",
        base_url="https://openrouter.ai/api/v1",
        api_key="sk-or-test",
        provider_model_id="z-ai/glm-5.3-flash",
        provider_profile="openrouter",
        openrouter_pinned_provider="deepinfra" if strategy == "routewise" else None,
        pricing={"prompt": "2.0", "completion": "4.0"},
        route_metadata={"upstream_provider": "openrouter"},
    )
    adapter = OpenRouterAdapter(cfg)

    upstream_json = {
        "id": "gen-or-e2e",
        "provider": "DeepInfra",
        "choices": [
            {
                "message": {"role": "assistant", "content": "hello"},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "total_tokens": 150,
            "cost": 0.000087,
        },
    }

    async def fake_stream():
        yield (
            'data: {"provider":"DeepInfra","choices":['
            '{"delta":{"content":"hello"},"finish_reason":null}]}\n\n'
        )
        yield (
            'data: {"provider":"DeepInfra","choices":[{"delta":{},"finish_reason":"stop"}],'
            '"usage":{"prompt_tokens":100,"completion_tokens":50,"total_tokens":150,"cost":0.000087}}\n\n'
        )
        yield "data: [DONE]\n\n"

    async def fake_open_stream(url, payload, timeout=None):
        gen = fake_stream()
        first = await gen.__anext__()
        yield gen, None, first, UpstreamSlot(None)

    table = FixedRouter()
    table.register_route("glm-5.3-flash", [(adapter, 1.0)])
    registry = ModelRouterRegistry(
        {"glm-5.3-flash": {"router": strategy}},
        shared_fixed_router=table,
    )
    pricing = PricingLookup(router=table)
    store = AsyncMock()
    tracker = CostTracker(op_store=store, pricing=pricing)
    logged = asyncio.Event()
    mock_log_store.log_request.side_effect = lambda *a, **kw: logged.set()

    app = FastAPI()
    app.include_router(completions.router)
    app.state.services = AppServices(
        router=table,
        model_router_registry=registry,
        log_store=mock_log_store,
        pricing_lookup=pricing,
        cost_tracker=tracker,
    )
    app.dependency_overrides[verify_api_key] = lambda: {
        "user_id": "test-user",
        "role": "internal",
        "authenticated": True,
    }

    with (
        patch.object(adapter, "_post_with_pool", AsyncMock(return_value=upstream_json)),
        patch.object(adapter, "_open_stream_with_pool", fake_open_stream),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "glm-5.3-flash",
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": stream,
                },
            )
            assert resp.status_code == 200, resp.text
            await asyncio.wait_for(logged.wait(), 3)
            if tracker._background_tasks:
                await asyncio.gather(*tracker._background_tasks)

    # Caller charge is 100 * $2/M + 50 * $4/M = $0.0004, while upstream_cost_usd stays $0.000087.
    store.increment_user_cost.assert_awaited_once_with(
        "test-user", pytest.approx(0.0004), day=ANY, api_key_id=None, requests=1
    )
    log = mock_log_store.log_request.call_args.kwargs
    assert log["upstream_cost_usd"] == pytest.approx(0.000087)
    assert log["pricing"] == {"prompt": "2.0", "completion": "4.0"}
    assert log["metadata"]["openrouter_provider"] == "DeepInfra"
    assert "upstream_cost_usd" not in log["metadata"]


@pytest.mark.parametrize("adapter_cls", [OpenRouterAdapter, OpenAICompatAdapter])
@pytest.mark.parametrize("field", ["reasoning_content", "reasoning", "thinking"])
def test_non_streaming_parse_preserves_reasoning_field_aliases(
    adapter_cls: type[OpenAICompatAdapter], field: str
) -> None:
    """Non-streaming responses normalize reasoning_content / reasoning / thinking."""
    cfg = _make_or_cfg() if adapter_cls is OpenRouterAdapter else _make_compat_cfg()
    adapter = adapter_cls(cfg)
    upstream = {
        "id": "gen-reason",
        "choices": [
            {
                "message": {"role": "assistant", "content": "42", field: "let me think"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 5, "completion_tokens": 10, "total_tokens": 15},
    }
    parsed = adapter._parse_completion_response(upstream)
    assert parsed["choices"][0]["message"]["reasoning_content"] == "let me think"
    assert parsed["choices"][0]["message"]["content"] == "42"


def test_non_streaming_parse_skips_non_string_and_empty_reasoning_aliases() -> None:
    """Empty or non-string higher-priority keys fall through to the first non-empty string."""
    adapter = OpenRouterAdapter(_make_or_cfg())
    upstream = {
        "id": "gen-reason-fallback",
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "reasoning_content": None,
                    "reasoning": [{"type": "summary"}],
                    "thinking": "fallback thought",
                },
                "finish_reason": "length",
            }
        ],
        "usage": {"prompt_tokens": 5, "completion_tokens": 10, "total_tokens": 15},
    }
    parsed = adapter._parse_completion_response(upstream)
    assert parsed["choices"][0]["message"]["reasoning_content"] == "fallback thought"


@pytest.mark.asyncio
async def test_chat_completion_from_stream_collects_thinking_delta() -> None:
    """Stream-assembled completions preserve delta['thinking'] alongside reasoning aliases."""
    adapter = OpenRouterAdapter(_make_or_cfg())

    async def fake_stream(messages: list[dict[str, Any]], **params: Any):
        yield 'data: {"choices":[{"delta":{"thinking":"step 1 "},"finish_reason":null}]}\n\n'
        yield 'data: {"choices":[{"delta":{"reasoning":"step 2"},"finish_reason":null}]}\n\n'
        yield 'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
        yield "data: [DONE]\n\n"

    with patch.object(adapter, "stream_chat_completion", fake_stream):
        result = await adapter._chat_completion_from_stream([{"role": "user", "content": "hi"}], {})
    assert result["choices"][0]["message"]["reasoning_content"] == "step 1 step 2"
    assert result["choices"][0]["message"]["content"] == "ok"
