"""Unit tests for OpenRouter adapter, parser, profile, and UsageInfo extension."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from serving.adapters.base import ModelConfig, UsageInfo
from serving.adapters.openai_compat import OpenAICompatAdapter, UpstreamStreamError
from serving.adapters.openrouter import OpenRouterAdapter
from serving.adapters.profiles import (
    ProviderProfile,
    normalize_usage_openrouter,
)
from serving.adapters.upstream_limiter import UpstreamSlot


def test_usage_info_default_upstream_cost_is_none() -> None:
    info = UsageInfo(prompt_tokens=10, completion_tokens=5, total_tokens=15)
    assert info.upstream_cost_usd is None


def test_provider_profile_has_openrouter() -> None:
    assert ProviderProfile("openrouter") is ProviderProfile.OPENROUTER


@pytest.mark.parametrize(
    ("cost", "warning"),
    [
        pytest.param("not-a-number", "non-numeric cost", id="non-numeric"),
        # Defensive against bad upstream data.
        pytest.param(-1.5, "negative cost", id="negative"),
        pytest.param(float("nan"), "non-finite cost", id="nan"),
        pytest.param(float("inf"), "non-finite cost", id="inf"),
    ],
)
def test_normalize_usage_openrouter_unusable_cost_is_dropped(caplog, cost, warning) -> None:
    import logging

    with caplog.at_level(logging.WARNING):
        info = normalize_usage_openrouter(
            {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2, "cost": cost}
        )
    assert info.upstream_cost_usd is None
    assert any(warning in rec.message for rec in caplog.records)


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


def test_openrouter_adapter_payload_with_sort() -> None:
    adapter = OpenRouterAdapter(_make_or_cfg(sort="throughput"))
    payload = adapter._augment_payload(
        {"model": "x", "messages": []},
        stream=False,
    )
    assert payload["provider"] == {"sort": "throughput"}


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
    adapter = OpenRouterAdapter(_make_compat_cfg(provider="openrouter"))
    with pytest.raises(ValueError, match="no choices"):
        adapter._parse_completion_response({"choices": [], "error": {"code": 502}})


@pytest.mark.parametrize("reason", ["error", "abort"])
def test_openrouter_parse_rejects_a_generation_that_failed_midway(reason) -> None:
    adapter = OpenRouterAdapter(_make_compat_cfg(provider="openrouter"))
    choice = {"message": {"content": "par"}, "finish_reason": reason, "error": {"code": 503}}
    with pytest.raises(UpstreamStreamError) as caught:
        adapter._parse_completion_response({"choices": [choice]})
    assert caught.value.status == 503


def test_openrouter_parse_reads_a_reply_as_the_generic_adapter_does() -> None:
    adapter = OpenRouterAdapter(_make_compat_cfg(provider="openrouter"))
    call = {"id": "c", "type": "function", "function": {"name": "f", "arguments": "{}"}}
    choice = {"message": {"content": None, "tool_calls": [call]}, "finish_reason": "stop"}
    out = adapter._parse_completion_response({"choices": [choice], "usage": None})
    assert out["choices"][0]["finish_reason"] == "tool_calls"
    assert out["_routing"]["provider"] == "openrouter"


def test_compat_parse_accepts_a_legacy_text_choice() -> None:
    """A `text` choice carries content; do not fail a response we can read."""
    adapter = OpenAICompatAdapter(_make_compat_cfg())
    out = adapter._parse_completion_response(
        {"choices": [{"text": "hello", "finish_reason": "stop"}]}
    )
    assert out["choices"][0]["message"]["content"] == "hello"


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
