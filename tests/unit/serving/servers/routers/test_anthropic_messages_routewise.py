"""RouteWise, Nimbus cloud offload, and OpenRouter billing telemetry on /v1/messages."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.model_router_registry import ModelRouterRegistry
from routing.routers import AllCircuitsOpenError, FixedRouter, UnsupportedInputModalityError
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.adapters.dispatch_watch import report_sent
from serving.adapters.openrouter import OpenRouterAdapter
from serving.adapters.upstream_limiter import (
    EngineDeclined,
    UpstreamConcurrencyLimiter,
    UpstreamSlot,
    reset_upstream_limiter,
)
from serving.servers.auth import verify_api_key
from serving.servers.deps import (
    AppServices,
    get_completions_logger,
    get_log_store,
    get_model_visibility_resolver,
    get_operational_store,
    get_router,
)
from serving.servers.middleware.timeout import TimeoutMiddleware
from serving.servers.routers import anthropic_messages, completions
from serving.servers.routers.completions_cost import CostTracker, PricingLookup
from serving.servers.routers.completions_logging import CompletionsLogger
from serving.spend_ledger import ledger_for
from tests.fixtures.cost_increments import written_costs

MODEL = "glm-5.3-flash"


@pytest.fixture(autouse=True)
def _reset_limiter():
    reset_upstream_limiter(
        UpstreamConcurrencyLimiter(initial_limit=16, max_limit=16, acquire_timeout=5.0)
    )
    yield
    reset_upstream_limiter()


def _make_or_adapter(
    *,
    endpoint_id: str,
    pin: str | None,
    prompt_price: str,
    completion_price: str,
    served_subprovider: str,
    upstream_cost: float,
    reply_text: str,
    fail_status: int | None = None,
) -> tuple[OpenRouterAdapter, dict[str, int]]:
    cfg = ModelConfig(
        id=MODEL,
        name="GLM 5.3 Flash",
        provider="openrouter",
        endpoint_id=endpoint_id,
        base_url="https://openrouter.ai/api/v1",
        api_key="sk-or-test",
        provider_model_id="z-ai/glm-5.3-flash",
        provider_profile="openrouter",
        openrouter_pinned_provider=pin,
        pricing={"prompt": prompt_price, "completion": completion_price},
        max_output_length=1024,
        context_length=32768,
        supports_tools=True,
        supported_params=["temperature", "top_p", "max_tokens", "stream"],
        route_metadata={"upstream_provider": "openrouter"},
    )
    adapter = OpenRouterAdapter(cfg)
    calls = {"count": 0}

    def _maybe_fail() -> None:
        calls["count"] += 1
        if fail_status is not None:
            raise aiohttp.ClientResponseError(
                request_info=aiohttp.RequestInfo(
                    url=aiohttp.client.URL("https://openrouter.ai/api/v1/chat/completions"),
                    method="POST",
                    headers={},  # type: ignore[arg-type]
                    real_url=aiohttp.client.URL("https://openrouter.ai/api/v1/chat/completions"),
                ),
                history=(),
                status=fail_status,
                message="Service Unavailable",
            )

    async def fake_post(url: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        del url, payload, kwargs
        _maybe_fail()
        return {
            "id": f"gen-{endpoint_id}",
            "provider": served_subprovider,
            "choices": [
                {
                    "message": {"role": "assistant", "content": reply_text},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 50,
                "total_tokens": 150,
                "cost": upstream_cost,
            },
        }

    async def fake_stream():
        yield (
            f'data: {{"provider":{json.dumps(served_subprovider)},"choices":['
            f'{{"delta":{{"content":{json.dumps(reply_text)}}},"finish_reason":null}}]}}\n\n'
        )
        yield (
            f'data: {{"provider":{json.dumps(served_subprovider)},"choices":['
            f'{{"delta":{{}},"finish_reason":"stop"}}],'
            f'"usage":{{"prompt_tokens":100,"completion_tokens":50,"total_tokens":150,'
            f'"cost":{upstream_cost}}}}}\n\n'
        )
        yield "data: [DONE]\n\n"

    async def fake_open_stream(url: str, payload: dict[str, Any], timeout: Any = None):
        del url, payload, timeout
        _maybe_fail()
        gen = fake_stream()
        first = await gen.__anext__()
        yield gen, None, first, UpstreamSlot(None)

    adapter._post_with_pool = fake_post  # type: ignore[method-assign]
    adapter._open_stream_with_pool = fake_open_stream  # type: ignore[method-assign]
    return adapter, calls


class _LocalNimbusDecliningAdapter(BaseAdapter):
    """Self-hosted Nimbus route that declines with EngineDeclined."""

    def __init__(self) -> None:
        super().__init__(
            ModelConfig(
                id=MODEL,
                name=MODEL,
                provider="sglang",
                endpoint_id=f"{MODEL}:local-sglang",
                base_url="http://localhost:18000/v1",
                api_key="local",
                admission="nimbus",
                admission_lease_socket="/run/nimbus/test.sock",
                deployment_type="self_hosted",
                max_output_length=1024,
                context_length=32768,
                supports_tools=True,
                supported_params=["temperature", "top_p", "max_tokens", "stream"],
                pricing={"prompt": "0.1", "completion": "0.2"},
            )
        )
        self.calls = 0

    async def chat_completion(self, messages: list[dict[str, Any]], **params: Any) -> Any:
        del messages, params
        self.calls += 1
        raise EngineDeclined("declined_at_cutoff", ttft_left_ms=250.0)

    async def stream_chat_completion(self, messages: list[dict[str, Any]], **params: Any) -> Any:
        del messages, params
        self.calls += 1
        raise EngineDeclined("declined_at_cutoff", ttft_left_ms=250.0)
        yield ""  # pragma: no cover


def _build_messages_app(
    *,
    table: FixedRouter,
    registry: ModelRouterRegistry,
    log_store: AsyncMock,
    op_store: AsyncMock,
) -> tuple[FastAPI, CompletionsLogger, CostTracker]:
    comp_logger = CompletionsLogger(log_store=log_store)
    pricing = PricingLookup(router=table)
    tracker = CostTracker(op_store=op_store, pricing=pricing)
    services = AppServices(
        router=table,
        model_router_registry=registry,
        log_store=log_store,
        operational_store=op_store,
        completions_logger=comp_logger,
        pricing_lookup=pricing,
        cost_tracker=tracker,
    )
    app = FastAPI()
    app.include_router(anthropic_messages.router)
    app.include_router(completions.router)
    app.state.services = services
    app.dependency_overrides[verify_api_key] = lambda: {
        "user_id": "test-user",
        "role": "internal",
        "authenticated": True,
    }
    app.dependency_overrides[get_router] = lambda: table
    app.dependency_overrides[get_log_store] = lambda: log_store
    app.dependency_overrides[get_operational_store] = lambda: op_store
    app.dependency_overrides[get_model_visibility_resolver] = lambda: None
    app.dependency_overrides[get_completions_logger] = lambda: comp_logger
    return app, comp_logger, tracker


async def _send_messages(
    client: AsyncClient, *, stream: bool, surface: str = "messages", model: str = MODEL
) -> tuple[int, str, str]:
    payload = {
        "model": model,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "hello"}],
        "stream": stream,
    }
    path = f"/v1/{surface}"
    if not stream:
        resp = await client.post(path, json=payload)
        data = resp.json()
        if resp.status_code != 200:
            return resp.status_code, json.dumps(data), resp.text
        text = (
            data["content"][0]["text"]
            if surface == "messages"
            else data["choices"][0]["message"]["content"]
        )
        return resp.status_code, text, resp.text
    async with client.stream("POST", path, json=payload) as resp:
        raw = (await resp.aread()).decode("utf-8")
        return resp.status_code, raw, raw


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_messages_routewise_selects_lower_cost_openrouter_pin_and_records_observation(
    monkeypatch, stream: bool
) -> None:
    """/v1/messages under router: routewise uses LP selection, logs upstream cost, and records observations."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    expensive, exp_calls = _make_or_adapter(
        endpoint_id=f"{MODEL}:openrouter:expensive",
        pin="expensive-sub",
        prompt_price="10.0",
        completion_price="20.0",
        served_subprovider="ExpensiveCloud",
        upstream_cost=0.0019,
        reply_text="from-expensive",
    )
    cheap, cheap_calls = _make_or_adapter(
        endpoint_id=f"{MODEL}:openrouter:cheap",
        pin="deepinfra",
        prompt_price="0.5",
        completion_price="1.0",
        served_subprovider="DeepInfra",
        upstream_cost=0.000081,
        reply_text="from-cheap",
    )
    # Register expensive FIRST so naive FixedRouter route-order would pick expensive,
    # whereas RouteWise's cost-budgeted LP with equal cold-start TTFT picks cheap.
    table = FixedRouter()
    table.register_route(MODEL, [(expensive, 1.0), (cheap, 1.0)])
    registry = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table,
    )
    rw_router = registry.get_router(MODEL)
    logged = asyncio.Event()
    log_store = AsyncMock()
    log_store.log_request.side_effect = lambda *a, **kw: logged.set()
    op_store = AsyncMock()
    app, comp_logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=log_store, op_store=op_store
    )

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            status, body_or_text, raw = await _send_messages(client, stream=stream)
            assert status == 200, raw
            assert "from-cheap" in body_or_text
            await asyncio.wait_for(logged.wait(), 3)
            await ledger_for(op_store).flush()
    finally:
        await comp_logger.stop()

    assert exp_calls["count"] == 0
    assert cheap_calls["count"] == 1
    row = log_store.log_request.call_args.kwargs
    assert row["provider"] == "openrouter"
    assert row["pricing"] == {"prompt": "0.5", "completion": "1.0"}
    assert row["upstream_cost_usd"] == pytest.approx(0.000081)
    assert row["metadata"]["openrouter_provider"] == "DeepInfra"
    assert row["metadata"]["endpoint_id"] == f"{MODEL}:openrouter:cheap"
    assert row["metadata"]["routewise"]["final_endpoint"] == f"{MODEL}:openrouter:cheap"
    assert "upstream_cost_usd" not in row["metadata"]
    # Caller billed at cheap route's pricing: 100 * 0.5/1e6 + 50 * 1.0/1e6 = 0.0001.
    [cost] = written_costs(op_store)
    assert (cost.user_id, cost.cost_usd, cost.api_key_id, cost.requests) == (
        "test-user",
        pytest.approx(0.0001),
        None,
        1,
    )
    # Online learning profile received the /v1/messages observation:
    # timed TTFT sample for streaming, untimed success for non-streaming.
    profile = rw_router._latency_profiles[f"{MODEL}:openrouter:cheap"]
    now = time.time()
    if stream:
        assert profile.total_count(now) == 1
    else:
        assert profile.untimed_success_count(now) == 1


def _structured_messages_body():
    return {
        "model": MODEL,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "hello"}],
        "output_config": {"format": {"type": "json_schema", "schema": {"type": "object"}}},
    }


@pytest.mark.asyncio
async def test_messages_retry_bills_both_answers_but_routewise_learns_only_the_last(monkeypatch):
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    adapter, calls = _make_or_adapter(
        endpoint_id=f"{MODEL}:openrouter:cheap",
        pin="deepinfra",
        prompt_price="0.5",
        completion_price="1.0",
        served_subprovider="DeepInfra",
        upstream_cost=0.000081,
        reply_text="wrong",
    )
    adapter.config.supports_structured_output = True
    post = adapter._post_with_pool

    async def answer(*args, **kwargs):
        result = await post(*args, **kwargs)
        if calls["count"] == 1:
            result["usage"].update(prompt_tokens=80, completion_tokens=30, total_tokens=110)
        else:
            result["choices"][0]["message"]["content"] = "{}"
        return result

    monkeypatch.setattr(adapter, "_post_with_pool", answer)
    table = FixedRouter()
    table.register_route(MODEL, [(adapter, 1.0)])
    registry = ModelRouterRegistry({MODEL: {"router": "routewise"}}, shared_fixed_router=table)
    log_store, op_store = AsyncMock(), AsyncMock()
    app, logger, _ = _build_messages_app(
        table=table, registry=registry, log_store=log_store, op_store=op_store
    )

    observation = MagicMock(wraps=logger.record_routing_observation)
    monkeypatch.setattr(logger, "record_routing_observation", observation)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/v1/messages", json=_structured_messages_body())
            assert response.status_code == 200, response.text
            assert response.json()["content"][0]["text"] == "{}"
            await ledger_for(op_store).flush()
    finally:
        await logger.stop()

    assert calls["count"] == 2
    [cost] = written_costs(op_store)
    assert (cost.user_id, cost.cost_usd, cost.api_key_id, cost.requests) == (
        "test-user",
        pytest.approx(0.00017),
        None,
        1,
    )
    row = log_store.log_request.await_args.kwargs
    assert row["usage"]["prompt_tokens"] == 180
    assert row["usage"]["completion_tokens"] == 80
    assert row["metadata"]["surface"] == "anthropic_messages"
    assert row["metadata"]["structured_output"]["returned_usage"] == {
        "prompt_tokens": 100,
        "completion_tokens": 50,
    }
    observation.assert_called_once()
    assert observation.call_args.kwargs["prompt_tokens"] == 100
    assert observation.call_args.kwargs["completion_tokens"] == 50


@pytest.mark.asyncio
@pytest.mark.parametrize("embedded_price", [False, True])
@pytest.mark.parametrize("sent", [False, True])
async def test_messages_cancelled_retry_keeps_the_last_reply_price(
    monkeypatch, embedded_price, sent
):
    """Match chat cancellation billing even when the retry names a different endpoint."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    table = FixedRouter()
    adapters = []
    for name, price in (("pending", "10"), ("completed", "1")):
        adapter, _ = _make_or_adapter(
            endpoint_id=f"{MODEL}:openrouter:{name}",
            pin=name,
            prompt_price=price,
            completion_price=price,
            served_subprovider=name,
            upstream_cost=0.0,
            reply_text="unused",
        )
        adapter.config.supports_structured_output = True
        adapters.append(adapter)
    pending, completed = adapters
    table.register_route(MODEL, [(pending, 1.0), (completed, 1.0)])
    registry = ModelRouterRegistry({MODEL: {"router": "routewise"}}, shared_fixed_router=table)
    log_store, op_store = AsyncMock(), AsyncMock()
    app, logger, _ = _build_messages_app(
        table=table, registry=registry, log_store=log_store, op_store=op_store
    )
    first = {"provider": "openrouter", "endpoint_id": completed.config.endpoint_id}
    if embedded_price:
        first["pricing"] = {"prompt": "2", "completion": "2"}
    cancel = asyncio.CancelledError()
    cancel._routing = {  # type: ignore[attr-defined]
        "provider": "openrouter",
        "endpoint_id": pending.config.endpoint_id,
        "pricing": pending.config.pricing,
    }
    reply = {
        "choices": [
            {"message": {"role": "assistant", "content": "wrong"}, "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110},
        "_routing": first,
    }

    async def attempt(*args, **kwargs):
        if send.await_count == 1:
            return reply
        if sent:
            report_sent()
        raise cancel

    send = AsyncMock(side_effect=attempt)
    monkeypatch.setattr(registry.get_router(MODEL), "chat_completion", send)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            with pytest.raises(asyncio.CancelledError):
                await client.post("/v1/messages", json=_structured_messages_body())
            await ledger_for(op_store).flush()
    finally:
        await logger.stop()
    assert send.await_count == 2
    price = 2 if embedded_price else 1
    row = log_store.log_request.await_args.kwargs
    assert row["status_code"] == 499
    assert row["metadata"]["endpoint_id"] == completed.config.endpoint_id
    assert row["pricing"]["prompt"] == str(price)
    assert row["metadata"]["structured_output"]["cancelled_retry"] is True
    assert row["usage"]["completion_tokens"] == 10
    if sent:
        assert row["usage"]["prompt_tokens"] > 100
        assert row["metadata"]["usage_estimated"] is True
    else:
        assert row["usage"]["prompt_tokens"] == 100
        assert "usage_estimated" not in row["metadata"]
    tokens = row["usage"]["prompt_tokens"] + 10
    [cost] = written_costs(op_store)
    assert (cost.user_id, cost.cost_usd, cost.api_key_id, cost.requests) == (
        "test-user",
        pytest.approx(tokens * price / 1_000_000),
        None,
        1,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_messages_routewise_retries_pre_first_token_failure_without_duplicate_message_start(
    monkeypatch, stream: bool
) -> None:
    """Pre-first-token 503 inside RouteWise falls back cleanly on /v1/messages."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    primary, primary_calls = _make_or_adapter(
        endpoint_id=f"{MODEL}:openrouter:primary",
        pin="primary-sub",
        prompt_price="0.4",
        completion_price="0.8",
        served_subprovider="PrimaryCloud",
        upstream_cost=0.00005,
        reply_text="never",
        fail_status=503,
    )
    backup, backup_calls = _make_or_adapter(
        endpoint_id=f"{MODEL}:openrouter:backup",
        pin="together",
        prompt_price="0.8",
        completion_price="1.6",
        served_subprovider="Together",
        upstream_cost=0.000112,
        reply_text="from-backup",
    )
    table = FixedRouter()
    table.register_route(MODEL, [(primary, 1.0), (backup, 1.0)])
    registry = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table,
    )
    logged = asyncio.Event()
    log_store = AsyncMock()
    log_store.log_request.side_effect = lambda *a, **kw: logged.set()
    op_store = AsyncMock()
    app, comp_logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=log_store, op_store=op_store
    )

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            status, body_or_text, raw = await _send_messages(client, stream=stream)
            assert status == 200, raw
            assert "from-backup" in body_or_text
            if stream:
                assert raw.count("event: message_start") == 1
                assert raw.count("event: message_stop") == 1
            await asyncio.wait_for(logged.wait(), 3)
            await ledger_for(op_store).flush()
    finally:
        await comp_logger.stop()

    assert primary_calls["count"] == 1
    assert backup_calls["count"] == 1
    row = log_store.log_request.call_args.kwargs
    assert row["upstream_cost_usd"] == pytest.approx(0.000112)
    assert row["metadata"]["fallback"] is True
    assert row["metadata"]["openrouter_provider"] == "Together"
    assert row["metadata"]["endpoint_id"] == f"{MODEL}:openrouter:backup"
    assert len(row["metadata"]["failed_attempts"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_messages_fixed_openrouter_baseline_logs_upstream_cost_and_provider(
    monkeypatch, stream: bool
) -> None:
    """Run 2 baseline (router: fixed, bare openrouter) logs upstream_cost_usd and openrouter_provider on /v1/messages."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    bare_or, calls = _make_or_adapter(
        endpoint_id=f"{MODEL}:openrouter",
        pin=None,
        prompt_price="1.0",
        completion_price="2.0",
        served_subprovider="Z.AI",
        upstream_cost=0.000095,
        reply_text="baseline-ok",
    )
    table = FixedRouter()
    table.register_route(MODEL, [(bare_or, 1.0)])
    registry = ModelRouterRegistry({MODEL: {"router": "fixed"}}, shared_fixed_router=table)
    logged = asyncio.Event()
    log_store = AsyncMock()
    log_store.log_request.side_effect = lambda *a, **kw: logged.set()
    op_store = AsyncMock()
    app, comp_logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=log_store, op_store=op_store
    )

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            status, body_or_text, raw = await _send_messages(client, stream=stream)
            assert status == 200, raw
            assert "baseline-ok" in body_or_text
            await asyncio.wait_for(logged.wait(), 3)
            await ledger_for(op_store).flush()
    finally:
        await comp_logger.stop()

    assert calls["count"] == 1
    row = log_store.log_request.call_args.kwargs
    assert row["upstream_cost_usd"] == pytest.approx(0.000095)
    assert row["metadata"]["openrouter_provider"] == "Z.AI"
    assert "upstream_cost_usd" not in row["metadata"]
    [cost] = written_costs(op_store)
    assert (cost.user_id, cost.cost_usd, cost.api_key_id, cost.requests) == (
        "test-user",
        pytest.approx(0.0002),
        None,
        1,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["messages", "chat/completions"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("strategy", ["routewise", "fixed", "fixed_fallback"])
async def test_nimbus_offload_dispatches_through_cloud_pool(
    monkeypatch, surface: str, stream: bool, strategy: str
) -> None:
    """Both APIs log the cloud winner once, including after a pre-token fallback."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    local = _LocalNimbusDecliningAdapter()
    expensive, exp_calls = _make_or_adapter(
        endpoint_id=f"{MODEL}:openrouter:expensive",
        pin="expensive-sub",
        prompt_price="10.0",
        completion_price="20.0",
        served_subprovider="ExpensiveCloud",
        upstream_cost=0.002,
        reply_text="cloud-expensive",
        fail_status=503 if strategy == "fixed_fallback" else None,
    )
    cheap, cheap_calls = _make_or_adapter(
        endpoint_id=f"{MODEL}:openrouter:cheap",
        pin="deepinfra",
        prompt_price="0.5",
        completion_price="1.0",
        served_subprovider="DeepInfra",
        upstream_cost=0.000073,
        reply_text="cloud-cheap",
    )
    table = FixedRouter()
    # A deterministic draw selects the heavier route in either ordering of weights.
    if strategy != "routewise":
        monkeypatch.setattr("routing.routers.random.random", lambda: 0.5)
    weights = {"routewise": (1, 1), "fixed": (1, 99), "fixed_fallback": (99, 1)}[strategy]
    # Alternate registry aliases with the canonical name on both surfaces.
    requested = "glm-alias" if strategy == "fixed_fallback" else MODEL
    table.register_route(
        MODEL, [(local, 1.0), (expensive, weights[0]), (cheap, weights[1])], aliases=["glm-alias"]
    )
    registry = ModelRouterRegistry(
        {
            MODEL: {
                "router": "nimbus",
                "router_params": {
                    "cloud_ttft": {"fixed_ms": 400, "per_input_token_ms": 0.1},
                    **({"routewise": {"budget_alpha": 0.0}} if strategy == "routewise" else {}),
                },
            }
        },
        shared_fixed_router=table,
    )
    nimbus_router = registry.get_router(MODEL)
    await nimbus_router.start()
    logged = asyncio.Event()
    log_store = AsyncMock()
    log_store.log_request.side_effect = lambda *a, **kw: logged.set()
    op_store = AsyncMock()
    app, comp_logger, tracker = _build_messages_app(
        table=table, registry=registry, log_store=log_store, op_store=op_store
    )

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            status, body_or_text, raw = await _send_messages(
                client, stream=stream, surface=surface, model=requested
            )
            assert status == 200, raw
            assert "cloud-cheap" in body_or_text
            assert '"nimbus"' not in raw
            await asyncio.wait_for(logged.wait(), 3)
            await ledger_for(op_store).flush()
            if tracker._background_tasks:
                await asyncio.gather(*tracker._background_tasks)
    finally:
        await comp_logger.stop()
        await nimbus_router.stop()

    assert local.calls == 1
    assert exp_calls["count"] == int(strategy == "fixed_fallback")
    assert cheap_calls["count"] == 1
    log_store.log_request.assert_awaited_once()
    row = log_store.log_request.call_args.kwargs
    assert row["metadata"]["offload"] == "declined_at_cutoff"
    assert row["model_id"] == requested
    decision = {"destination": "remote"}
    if requested != MODEL:
        decision["model_id"] = MODEL
    assert row["metadata"]["nimbus"] == decision
    assert row["metadata"]["openrouter_provider"] == "DeepInfra"
    assert row["upstream_cost_usd"] == pytest.approx(0.000073)
    if strategy != "routewise":
        assert nimbus_router.cloud_routewise_router is None
        assert "routewise" not in row["metadata"]
        return
    assert row["metadata"]["routewise"]["final_endpoint"] == f"{MODEL}:openrouter:cheap"
    cloud_rw = nimbus_router.cloud_routewise_router
    assert cloud_rw is not None
    cloud_profile = cloud_rw._latency_profiles[f"{MODEL}:openrouter:cheap"]
    now = time.time()
    # Chat buffers a streamed answer for non-streaming admission requests.
    if stream or surface == "chat/completions":
        assert cloud_profile.total_count(now) == 1
    else:
        assert cloud_profile.untimed_success_count(now) == 1


@pytest.mark.asyncio
async def test_completions_stream_routewise_fallback_preserves_openrouter_provider_and_ttft(
    monkeypatch,
) -> None:
    """Trailing RouteWise decision chunk (fallback=True without target keys) must not wipe metadata or TTFT."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    primary, _p = _make_or_adapter(
        endpoint_id=f"{MODEL}:openrouter:primary",
        pin="primary-sub",
        prompt_price="0.4",
        completion_price="0.8",
        served_subprovider="PrimaryCloud",
        upstream_cost=0.00005,
        reply_text="never",
        fail_status=503,
    )
    backup, _b = _make_or_adapter(
        endpoint_id=f"{MODEL}:openrouter:backup",
        pin="deepinfra",
        prompt_price="0.8",
        completion_price="1.6",
        served_subprovider="DeepInfra",
        upstream_cost=0.000099,
        reply_text="fallback-ok",
    )
    table = FixedRouter()
    table.register_route(MODEL, [(primary, 1.0), (backup, 1.0)])
    registry = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table,
    )
    logged = asyncio.Event()
    log_store = AsyncMock()
    log_store.log_request.side_effect = lambda *a, **kw: logged.set()
    op_store = AsyncMock()
    app, comp_logger, tracker = _build_messages_app(
        table=table, registry=registry, log_store=log_store, op_store=op_store
    )

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/v1/chat/completions",
                json={
                    "model": MODEL,
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": True,
                },
            )
            assert resp.status_code == 200, resp.text
            await asyncio.wait_for(logged.wait(), 3)
            if tracker._background_tasks:
                await asyncio.gather(*tracker._background_tasks)
    finally:
        await comp_logger.stop()

    row = log_store.log_request.call_args.kwargs
    assert row["upstream_cost_usd"] == pytest.approx(0.000099)
    assert row["metadata"]["openrouter_provider"] == "DeepInfra"
    assert row["metadata"]["endpoint_id"] == f"{MODEL}:openrouter:backup"
    assert row["metadata"]["fallback"] is True
    assert row["ttft_ms"] is not None


def test_merge_stream_routing_chunk_drops_primary_pricing_when_hedge_backup_wins() -> None:
    """When a hedge backup chunk changes endpoint_id without pricing, stale primary pricing is dropped."""
    from serving.adapters.anthropic_translator import merge_stream_routing_chunk

    primary_chunk = {
        "provider": "openrouter",
        "endpoint_id": f"{MODEL}:openrouter:primary",
        "pricing": {"prompt": "0.5", "completion": "1.0"},
    }
    backup_chunk = {
        "provider": "openrouter",
        "endpoint_id": f"{MODEL}:openrouter:backup",
        "upstream_cost_usd": 0.00031,
        "openrouter_provider": "Together",
    }
    merged, opened = merge_stream_routing_chunk(primary_chunk, backup_chunk)
    assert opened is False
    assert merged["endpoint_id"] == f"{MODEL}:openrouter:backup"
    assert "pricing" not in merged
    assert merged["upstream_cost_usd"] == pytest.approx(0.00031)
    assert merged["openrouter_provider"] == "Together"


@pytest.mark.asyncio
async def test_messages_routewise_rejects_unsupported_modality_with_400_and_no_failure_observation(
    monkeypatch,
) -> None:
    """Image request to a text-only RouteWise model on /v1/messages returns 400 (never 502) and records no failure."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    text_only, calls = _make_or_adapter(
        endpoint_id=f"{MODEL}:openrouter:text",
        pin="deepinfra",
        prompt_price="0.5",
        completion_price="1.0",
        served_subprovider="DeepInfra",
        upstream_cost=0.00005,
        reply_text="should-not-run",
    )
    text_only.config.input_modalities = ["text"]
    table = FixedRouter()
    table.register_route(MODEL, [(text_only, 1.0)])
    registry = ModelRouterRegistry(
        {MODEL: {"router": "routewise"}},
        shared_fixed_router=table,
    )
    rw_router = registry.get_router(MODEL)
    log_store = AsyncMock()
    op_store = AsyncMock()
    app, comp_logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=log_store, op_store=op_store
    )

    image_payload = {
        "model": MODEL,
        "max_tokens": 64,
        "stream": True,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": "iVBORw0KGgo=",
                        },
                    },
                    {"type": "text", "text": "describe this"},
                ],
            }
        ],
    }

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post("/v1/messages", json=image_payload)
    finally:
        await comp_logger.stop()

    assert resp.status_code == 400, resp.text
    assert "image" in resp.text
    assert calls["count"] == 0
    profile = rw_router._latency_profiles[f"{MODEL}:openrouter:text"]
    assert profile.total_count(time.time()) == 0


_IMAGE_MESSAGES = [
    {
        "role": "user",
        "content": [
            {
                "type": "image",
                "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="},
            },
            {"type": "text", "text": "describe this"},
        ],
    }
]


def _text_and_muted_image_routes() -> tuple[FixedRouter, ModelRouterRegistry, list[dict[str, int]]]:
    """The issue's repro (#2061): a text-only route at weight 1, the only image route at 0."""
    text_only, text_calls = _make_or_adapter(
        endpoint_id=f"{MODEL}:openrouter:text",
        pin="deepinfra",
        prompt_price="0.5",
        completion_price="1.0",
        served_subprovider="DeepInfra",
        upstream_cost=0.00005,
        reply_text="text-route",
    )
    text_only.config.input_modalities = ["text"]
    vision, vision_calls = _make_or_adapter(
        endpoint_id=f"{MODEL}:openrouter:vision",
        pin="together",
        prompt_price="0.5",
        completion_price="1.0",
        served_subprovider="Together",
        upstream_cost=0.00005,
        reply_text="vision-route",
    )
    vision.config.input_modalities = ["text", "image"]
    table = FixedRouter()
    table.register_route(MODEL, [(text_only, 1.0), (vision, 0.0)])
    registry = ModelRouterRegistry({MODEL: {"router": "routewise"}}, shared_fixed_router=table)
    return table, registry, [text_calls, vision_calls]


@pytest.mark.asyncio
async def test_messages_routewise_image_route_at_weight_0_is_a_400_not_a_503(
    monkeypatch,
) -> None:
    """Only a muted route takes the image: the request's to change, never a 503 to retry."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    table, registry, calls = _text_and_muted_image_routes()
    rw_router = registry.get_router(MODEL)
    log_store = AsyncMock()
    app, comp_logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=log_store, op_store=AsyncMock()
    )

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/v1/messages",
                json={
                    "model": MODEL,
                    "max_tokens": 64,
                    "stream": True,
                    "messages": _IMAGE_MESSAGES,
                },
            )
    finally:
        await comp_logger.stop()

    assert resp.status_code == 400, resp.text
    error = resp.json()["error"]
    assert error["type"] == "invalid_request_error"
    assert error["message"] == f"Model '{MODEL}' has no enabled route that accepts image input"
    assert "openrouter:" not in resp.text
    assert [count["count"] for count in calls] == [0, 0]
    profile = rw_router._latency_profiles[f"{MODEL}:openrouter:text"]
    assert profile.total_count(time.time()) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("refusal", ["media", "no_route"])
async def test_messages_routewise_refusal_at_dispatch_names_no_endpoint(
    monkeypatch, stream: bool, refusal: str
) -> None:
    """A refusal RouteWise raises itself, after the surface's own checks passed.

    A route edit can land between the two. The media refusal is a 400 and never
    a 502 charged to an endpoint; a no-route one says so, with ``retry-after``,
    instead of "Internal server error". Neither is a failure RouteWise learns
    from, and neither names an endpoint.
    """
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    table, registry, calls = _text_and_muted_image_routes()
    rw_router = registry.get_router(MODEL)
    exc: Exception = (
        UnsupportedInputModalityError(
            f"No route for model {MODEL} accepts input modalities ['image']: "
            f"filtered out {MODEL}:openrouter:text",
            model_id=MODEL,
            modalities={"image"},
        )
        if refusal == "media"
        else AllCircuitsOpenError(
            f"No admissible route for model {MODEL}: {MODEL}:openrouter:text=circuit_open"
        )
    )

    def _refusing_stream(*args: Any, **kwargs: Any) -> Any:
        async def _frames() -> Any:
            raise exc
            yield  # pragma: no cover

        return _frames()

    monkeypatch.setattr(rw_router, "chat_completion", AsyncMock(side_effect=exc))
    monkeypatch.setattr(rw_router, "stream_chat_completion", _refusing_stream)
    app, comp_logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/v1/messages",
                json={
                    "model": MODEL,
                    "max_tokens": 64,
                    "stream": stream,
                    "messages": [{"role": "user", "content": "hello"}],
                },
            )
    finally:
        await comp_logger.stop()

    expected_type, expected_message = (
        ("invalid_request_error", f"Model '{MODEL}' has no enabled route that accepts image input")
        if refusal == "media"
        else ("overloaded_error", f"No provider is currently available for model '{MODEL}'")
    )
    if stream:
        # Headers are sent before RouteWise runs: the refusal is the stream's error event.
        assert resp.status_code == 200, resp.text
        (event,) = [
            json.loads(line.removeprefix("data: "))
            for line in resp.text.splitlines()
            if line.startswith("data: ") and '"type": "error"' in line
        ]
        error = event["error"]
    else:
        assert resp.status_code == (400 if refusal == "media" else 503), resp.text
        error = resp.json()["error"]
        if refusal == "no_route":
            assert resp.headers["retry-after"] == "5"
    assert error["type"] == expected_type
    assert error["message"].startswith(f"{expected_message} (request_id: ")
    assert "openrouter:" not in resp.text
    assert "circuit_open" not in resp.text
    assert [count["count"] for count in calls] == [0, 0]
    profile = rw_router._latency_profiles[f"{MODEL}:openrouter:text"]
    assert profile.total_count(time.time()) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "finish_reason", "expected_stop", "expected_blocks"),
    [
        (
            "",
            "length",
            "max_tokens",
            [{"type": "thinking", "thinking": "deep thought", "signature": ""}],
        ),
        (
            "final answer",
            "stop",
            "end_turn",
            [
                {"type": "thinking", "thinking": "deep thought", "signature": ""},
                {"type": "text", "text": "final answer"},
            ],
        ),
    ],
)
async def test_messages_non_stream_openrouter_reasoning_emits_thinking_block(
    monkeypatch,
    content: str,
    finish_reason: str,
    expected_stop: str,
    expected_blocks: list[dict[str, str]],
) -> None:
    """Non-streaming /v1/messages preserves OpenRouter message['reasoning'] as a thinking block."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    adapter, _calls = _make_or_adapter(
        endpoint_id=f"{MODEL}:openrouter:deepinfra",
        pin="deepinfra",
        prompt_price="0.5",
        completion_price="1.0",
        served_subprovider="DeepInfra",
        upstream_cost=0.00005,
        reply_text=content,
    )
    upstream_json = {
        "id": "gen-or-reasoning",
        "provider": "DeepInfra",
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": content,
                    "reasoning": "deep thought",
                },
                "finish_reason": finish_reason,
            }
        ],
        "usage": {
            "prompt_tokens": 12,
            "completion_tokens": 20,
            "total_tokens": 32,
            "cost": 0.00005,
        },
    }
    adapter._post_with_pool = AsyncMock(return_value=upstream_json)

    table = FixedRouter()
    table.register_route(MODEL, [(adapter, 1.0)])
    registry = ModelRouterRegistry(
        {MODEL: {"router": "routewise"}},
        shared_fixed_router=table,
    )
    log_store = AsyncMock()
    op_store = AsyncMock()
    app, comp_logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=log_store, op_store=op_store
    )

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/v1/messages",
                json={
                    "model": MODEL,
                    "max_tokens": 20,
                    "stream": False,
                    "messages": [{"role": "user", "content": "reason about 2+2"}],
                },
            )
    finally:
        await comp_logger.stop()

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["stop_reason"] == expected_stop
    assert body["content"] == expected_blocks


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sent,fallback,timeout", [(False, False, False), (True, False, False), (True, True, True)]
)
async def test_messages_nimbus_fixed_cancel(monkeypatch, sent, fallback, timeout):
    """Charge only the sent attempt and never count cancellation as an endpoint fault."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    monkeypatch.setattr("routing.routers.random.random", lambda: 0.5)
    local = _LocalNimbusDecliningAdapter()

    def cloud(name, price, fail=None):
        return _make_or_adapter(
            endpoint_id=f"{MODEL}:{name}",
            pin=name,
            prompt_price=price,
            completion_price="20",
            served_subprovider=name,
            upstream_cost=0.01,
            reply_text="unused",
            fail_status=fail,
        )

    first, calls = cloud("first", "10", 503)
    target, _ = cloud("target", "2")
    ready = asyncio.Event()

    async def pending(*args, **kwargs):
        if sent:
            report_sent()
        ready.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(target, "_post_with_pool", pending)
    table = FixedRouter()
    routes = [(local, 1.0), (target, 1.0)]
    if fallback:
        routes.insert(1, (first, 99.0))
    table.register_route(MODEL, routes)
    registry = ModelRouterRegistry(
        {
            MODEL: {
                "router": "nimbus",
                "router_params": {"cloud_ttft": {"fixed_ms": 400, "per_input_token_ms": 0.1}},
            }
        },
        shared_fixed_router=table,
    )
    router = registry.get_router(MODEL)
    await router.start()
    logged = asyncio.Event()
    log, op = AsyncMock(), AsyncMock()
    log.log_request.side_effect = lambda *a, **kw: logged.set()
    app, logger, _ = _build_messages_app(table=table, registry=registry, log_store=log, op_store=op)
    if timeout:
        app.add_middleware(TimeoutMiddleware, timeout_s=0.5, stream_timeout_s=60)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            task = asyncio.create_task(_send_messages(client, stream=False))
            await asyncio.wait_for(ready.wait(), 3)
            if timeout:
                assert (await asyncio.wait_for(task, 3))[0] == 504
            else:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            await asyncio.wait_for(logged.wait(), 3)
            await ledger_for(op).flush()
    finally:
        await logger.stop()
        await router.stop()
    assert calls["count"] == int(fallback)
    log.log_request.assert_awaited_once()
    row = log.log_request.await_args.kwargs
    assert row["status_code"] == (504 if timeout else 499)
    assert table.endpoint_health_registry.snapshot()[target.config.endpoint_id]["availability"] == 1
    if not sent:
        op.increment_user_costs.assert_not_awaited()
        return
    assert row["provider"] == "openrouter"
    assert row["metadata"]["endpoint_id"] == target.config.endpoint_id
    assert row["pricing"]["prompt"] == "2"
    if fallback:
        assert row["metadata"]["failed_attempts"][0]["endpoint_id"] == first.config.endpoint_id
    op.increment_user_costs.assert_awaited_once()
    assert written_costs(op)[-1].cost_usd == pytest.approx(
        row["usage"]["prompt_tokens"] * 2 / 1_000_000
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_routed_dispatcher_reports_a_stop_sequence_hit(stream: bool) -> None:
    """The routed path hands the translator the caller's stop sequences (issue #876 P6)."""
    representative, _calls = _make_or_adapter(
        endpoint_id=f"{MODEL}:openrouter:one",
        pin=None,
        prompt_price="0",
        completion_price="0",
        served_subprovider="One",
        upstream_cost=0.0,
        reply_text="unused",
    )

    class _Router:
        async def chat_completion(self, model: str, messages: Any, **params: Any) -> dict:
            assert params["stop"] == ["END"]
            message = {"role": "assistant", "content": "hi"}
            return {
                "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
                "_matched_stop": "END",
            }

        async def stream_chat_completion(self, model: str, messages: Any, **params: Any) -> Any:
            assert params["stop"] == ["END"]
            final = {
                "choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": "stop"}],
                "_matched_stop": "END",
            }
            yield final

    dispatcher = anthropic_messages._RoutedMessagesDispatcher(
        router=_Router(),  # type: ignore[arg-type]
        canonical=MODEL,
        representative_adapter=representative,
        modalities=frozenset(),
    )
    body = {
        "model": MODEL,
        "max_tokens": 16,
        "stop_sequences": ["END"],
        "messages": [{"role": "user", "content": "hi"}],
    }

    if stream:
        raw = b"".join([c async for c in dispatcher.stream_messages(body, request_id="r1")])
        events = [
            json.loads(line[len(b"data: ") :])
            for line in raw.split(b"\n")
            if line.startswith(b"data: ")
        ]
        [out] = [event["delta"] for event in events if event["type"] == "message_delta"]
    else:
        out = await dispatcher.messages(body, request_id="r1")

    assert (out["stop_reason"], out["stop_sequence"]) == ("stop_sequence", "END")


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("other_route", "sent"),
    [
        pytest.param({"reasoning_efforts": ["high", "max"]}, "high", id="declares-high"),
        # Its adapter would answer 400 to a request that runs without a level.
        pytest.param({"reasoning_effort_map": {"low": "low"}}, None, id="map-without-high"),
        pytest.param({"reasoning_efforts": ["low"]}, None, id="lacks-high"),
        pytest.param({"reasoning_efforts": None}, None, id="declares-nothing"),
    ],
)
async def test_messages_routewise_lowers_xhigh_only_where_every_route_takes_high(
    monkeypatch, stream: bool, other_route: dict[str, Any], sent: str | None
) -> None:
    """RouteWise may pick either route, so ``xhigh`` becomes ``high`` only if both deliver it."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    first, _ = _make_or_adapter(
        endpoint_id=f"{MODEL}:openrouter:first",
        pin="first-sub",
        prompt_price="10.0",
        completion_price="20.0",
        served_subprovider="First",
        upstream_cost=0.0019,
        reply_text="from-first",
    )
    other, _ = _make_or_adapter(
        endpoint_id=f"{MODEL}:openrouter:other",
        pin="other-sub",
        prompt_price="0.5",
        completion_price="1.0",
        served_subprovider="Other",
        upstream_cost=0.000081,
        reply_text="from-other",
    )
    first.config.reasoning_efforts = ["low", "high", "max"]
    for adapter in (first, other):
        adapter.config.supported_params.append("reasoning_effort")
    for field, value in other_route.items():
        setattr(other.config, field, value)
    table = FixedRouter()
    table.register_route(MODEL, [(first, 1.0), (other, 1.0)])
    registry = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table,
    )
    dispatched: list[dict[str, Any]] = []
    prepare = anthropic_messages._RoutedMessagesDispatcher._prepare_openai_call

    def capture(self, body, **kwargs):
        messages, params = prepare(self, body, **kwargs)
        dispatched.append(params)
        return messages, params

    monkeypatch.setattr(
        anthropic_messages._RoutedMessagesDispatcher, "_prepare_openai_call", capture
    )
    app, comp_logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/v1/messages",
                json={
                    "model": MODEL,
                    "max_tokens": 64,
                    "stream": stream,
                    "messages": [{"role": "user", "content": "hello"}],
                    "output_config": {"effort": "xhigh"},
                },
            )
    finally:
        await comp_logger.stop()

    assert resp.status_code == 200, resp.text
    assert "from-other" in resp.text
    [params] = dispatched
    assert params.get("reasoning_effort") == sent


@pytest.mark.parametrize(
    ("limit", "reserved", "backup", "status"),
    [
        (-1, False, False, 400),
        (0, False, False, 400),
        (True, False, False, 400),
        (1.5, False, False, 400),
        (64, True, False, 429),
        (64, True, False, 503),
        (64, True, True, 200),
        (64, False, False, 200),
    ],
)
@pytest.mark.asyncio
async def test_messages_quota_requires_a_valid_budget_and_a_usable_key(
    monkeypatch, limit, reserved, backup, status
):
    from serving.adapters import OpenAICompatAdapter
    from serving.http import AsyncHTTPClient
    from serving.utils import context as req_ctx
    from tests.fixtures.routewise import _quota_pool, _seed_quota_snapshots, _warm_envelope

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    route = OpenAICompatAdapter(
        ModelConfig(
            id=MODEL,
            name=MODEL,
            endpoint_id=f"{MODEL}:quota",
            provider="chutes",
            base_url="https://quota.test/v1",
            api_keys=["only"],
            provider_type="quota",
            quota={"limit": 100},
            quota_source={
                "provider": "chutes",
                "usage_label": "Daily requests",
                "unit": "requests",
            },
            pricing={"prompt": "0.5", "completion": "1"},
            max_output_length=1024,
        )
    )
    if status == 503:
        route.ensure_key_pool().remove_key("only")
    elif reserved:
        route.ensure_key_pool().set_key_min_role("only", "admin")
    calls = AsyncMock(
        return_value={
            "id": "c",
            "choices": [
                {"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 9, "completion_tokens": 2},
        }
    )
    monkeypatch.setattr(AsyncHTTPClient, "json_post", calls)
    routes = [(route, 1.0)]
    if backup:
        other, backup_calls = _make_or_adapter(
            endpoint_id=f"{MODEL}:backup",
            pin=None,
            prompt_price="3",
            completion_price="5",
            served_subprovider="backup",
            upstream_cost=0.001,
            reply_text="backup",
        )
        routes.append((other, 1.0))
    table = FixedRouter()
    table.register_route(MODEL, routes)
    registry = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table,
    )
    router = registry.get_router(MODEL)
    _warm_envelope(router, model_id=MODEL, lower=0.0000001, upper=0.001)
    _seed_quota_snapshots(router, used=10)
    pool = _quota_pool(router)
    app, log, _ = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    try:
        with req_ctx.push(**{req_ctx.USER_ROLE: "internal"}):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.post(
                    "/v1/messages",
                    json={
                        "model": MODEL,
                        "max_tokens": limit,
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                )
        charged = status == 200 and not backup
        assert pool.remaining == (89 if charged else 90)
        assert response.status_code == status
        assert calls.await_count == int(charged)
        if backup:
            assert backup_calls["count"] == 1
    finally:
        await log.stop()
