"""Parity and correctness tests for Messages + Nimbus + RouteWise unification.

Covers:
- All 14 Nimbus / RouteWise / Auto / small-call reroute parity cases (unary & stream)
- Mixed-protocol pools (OpenAI-compatible + native Anthropic) with concurrency & quota
  reservations, non-refunding quota on provider errors, and RoutingObservation recording
- Three-tier ProtocolCapabilityGate (Tier 1 cache_control soft hints, Tier 2 modalities &
  output_config.format, Tier 3 native-only PDF/citations/server-tools/thinking.signature,
  plus up-front unbilled_work_refusal before route claim)
- Mid-stream client disconnect (aclose) releasing RouteWise concurrency slots
- Auto model name concealment across unary, stream, and error responses
- Pure-Python StreamFrameCodec contract (Chat & OpenAI-to-Anthropic) and env toggle
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from typing import Any
from unittest.mock import ANY, AsyncMock

import aiohttp
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.endpoints import endpoint_id_for_adapter
from routing.model_router_registry import ModelRouterRegistry
from routing.model_selection import parse_auto_config
from routing.routers import FixedRouter
from routing.routewise.candidates import QuotaSource
from routing.routewise.quota import ProviderQuotaSnapshotStore
from serving.adapters.anthropic import AnthropicAdapter
from serving.adapters.base import BaseAdapter, ModelConfig, UsageInfo
from serving.adapters.engine_admission import admission_lease_fields
from serving.adapters.upstream_limiter import (
    EngineDeclined,
    UpstreamConcurrencyLimiter,
    reset_upstream_limiter,
)
from serving.auto_mode import AutoMode
from serving.protocols.capabilities import ProtocolCapabilityGate
from serving.protocols.stream_codec import (
    PythonChatStreamCodec,
    PythonOpenAIToAnthropicStreamCodec,
    StreamFrameCodec,
    create_chat_stream_codec,
    create_openai_to_anthropic_stream_codec,
    is_rust_stream_codec_enabled,
    load_native_stream_codec_module,
)
from serving.schemas_admin import ProviderQuotaResult, ProviderQuotaUsage
from serving.servers.auth import verify_api_key
from serving.servers.deps import (
    AppServices,
    get_completions_logger,
    get_log_store,
    get_model_visibility_resolver,
    get_operational_store,
    get_router,
)
from serving.servers.routers import anthropic_messages, completions
from serving.servers.routers.completions_cost import CostTracker, PricingLookup
from serving.servers.routers.completions_logging import CompletionsLogger
from serving.spend_ledger import ledger_for
from serving.surfaces.context import ClientOrigin, ExecutionContext, admission_from, read_only
from serving.utils.request_ip import ClientIpInfo

MODEL = "glm-5.3-flash"

_PDF_BLOCK = {
    "type": "document",
    "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0="},
}


@pytest.fixture(autouse=True)
def _reset_limiter():
    reset_upstream_limiter(
        UpstreamConcurrencyLimiter(initial_limit=16, max_limit=16, acquire_timeout=5.0)
    )
    yield
    reset_upstream_limiter()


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


class _ObservedLocal(_LocalNimbusDecliningAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.remote: list[Any] = []

    def report(self) -> None:
        self.remote.append(admission_lease_fields().get("remote_ttft_ms"))

    async def chat_completion(self, messages: list[dict[str, Any]], **params: Any) -> Any:
        self.report()
        return await super().chat_completion(messages, **params)

    async def stream_chat_completion(self, messages: list[dict[str, Any]], **params: Any) -> Any:
        self.report()
        async for c in super().stream_chat_completion(messages, **params):
            yield c


class _CloudStub(BaseAdapter):
    """Configurable OpenAI-compatible cloud stub supporting concurrency blocking and error injection."""

    def __init__(
        self,
        label: str,
        *,
        kind: str = "openai",
        limited: bool = False,
        quota: bool = False,
        prompt_price: str | None = None,
        completion_price: str | None = None,
        fail_status: int | None = None,
        supports_structured_output: bool = False,
    ) -> None:
        extra_cfg: dict[str, Any] = {}
        if limited:
            extra_cfg.update({"provider_type": "concurrency", "concurrency": {"limit": 1}})
        elif quota:
            extra_cfg.update(
                {
                    "provider_type": "quota",
                    "quota": {"limit": 100},
                    "quota_source": {
                        "provider": "chutes",
                        "usage_label": "Daily requests",
                        "unit": "requests",
                    },
                }
            )
        p_price = (
            prompt_price if prompt_price is not None else ("0.5" if limited or quota else "10")
        )
        c_price = (
            completion_price
            if completion_price is not None
            else ("1" if limited or quota else "20")
        )
        super().__init__(
            ModelConfig(
                id=MODEL,
                name=MODEL,
                provider=label,
                endpoint_id=f"{MODEL}:{label}",
                provider_model_id=MODEL,
                base_url=f"https://{label}.invalid/v1",
                api_key="test",
                deployment_type="provider_api",
                max_output_length=1024,
                context_length=32768,
                supports_tools=True,
                supports_structured_output=supports_structured_output,
                pricing={"prompt": p_price, "completion": c_price},
                **extra_cfg,
            )
        )
        self.native_format = kind
        self.label = label
        self.fail_status = fail_status
        self.block = False
        self.hold_mid_stream = False
        self.first = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0
        self.active = 0
        self.peak = 0
        self.captured_chat_calls: list[tuple[list[dict[str, Any]], dict[str, Any]]] = []
        self.captured_messages_bodies: list[dict[str, Any]] = []

    def _maybe_fail(self) -> None:
        if self.fail_status is not None:
            raise aiohttp.ClientResponseError(
                request_info=aiohttp.RequestInfo(
                    url=aiohttp.client.URL(f"https://{self.label}.invalid/v1/chat/completions"),
                    method="POST",
                    headers={},  # type: ignore[arg-type]
                    real_url=aiohttp.client.URL(
                        f"https://{self.label}.invalid/v1/chat/completions"
                    ),
                ),
                history=(),
                status=self.fail_status,
                message="Upstream Error",
            )

    async def visit(self) -> None:
        """Hold one provider call open so a concurrent call collides with capacity."""
        self.active += 1
        self.peak = max(self.active, self.peak)
        self.calls += 1
        self.first.set()
        try:
            self._maybe_fail()
            if self.block and self.calls == 1:
                await asyncio.wait_for(self.release.wait(), 8)
        finally:
            self.active -= 1

    async def chat_completion(self, messages: list[dict[str, Any]], **params: Any) -> Any:
        self.captured_chat_calls.append((messages, dict(params)))
        await self.visit()
        return self.format_response(
            content=self.label,
            model=MODEL,
            usage=UsageInfo(prompt_tokens=3, completion_tokens=1, total_tokens=4),
        )

    async def stream_chat_completion(self, messages: list[dict[str, Any]], **params: Any) -> Any:
        self.captured_chat_calls.append((messages, dict(params)))
        if self.hold_mid_stream:
            self.calls += 1
            self.active += 1
            self.peak = max(self.active, self.peak)
            try:
                yield {
                    "choices": [
                        {"index": 0, "delta": {"content": self.label}, "finish_reason": None}
                    ]
                }
                self.first.set()
                await asyncio.wait_for(self.release.wait(), 8)
                yield {
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
                }
            finally:
                self.active -= 1
            return
        await self.visit()
        yield {"choices": [{"index": 0, "delta": {"content": self.label}, "finish_reason": None}]}
        yield {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
        }


class _NativeAnthropicStub(AnthropicAdapter):
    """Native AnthropicAdapter stub recording raw Messages bodies and returning native replies."""

    def __init__(
        self,
        label: str = "anthropic-native",
        *,
        prompt_price: str = "10",
        completion_price: str = "20",
    ) -> None:
        super().__init__(
            ModelConfig(
                id=MODEL,
                name=MODEL,
                provider="anthropic",
                endpoint_id=f"{MODEL}:{label}",
                provider_model_id=MODEL,
                base_url=f"https://{label}.invalid",
                api_key="test-ant-key",
                deployment_type="provider_api",
                max_output_length=1024,
                context_length=32768,
                supports_tools=True,
                pricing={"prompt": prompt_price, "completion": completion_price},
            )
        )
        self.label = label
        self.calls = 0
        self.captured_bodies: list[dict[str, Any]] = []
        self.captured_headers: list[dict[str, str] | None] = []

    async def messages(
        self,
        body: dict[str, Any],
        *,
        request_id: str,
        usage_sink: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        del request_id
        self.calls += 1
        self.captured_bodies.append(json.loads(json.dumps(body)))
        self.captured_headers.append(dict(extra_headers) if extra_headers else None)
        if usage_sink is not None:
            usage_sink.update({"input_tokens": 10, "output_tokens": 5})
        return {
            "id": "msg_native_1",
            "type": "message",
            "role": "assistant",
            "model": body.get("model", MODEL),
            "content": [{"type": "text", "text": self.label}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }

    async def stream_messages(
        self,
        body: dict[str, Any],
        *,
        request_id: str,
        usage_sink: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> Any:
        del request_id
        self.calls += 1
        self.captured_bodies.append(json.loads(json.dumps(body)))
        self.captured_headers.append(dict(extra_headers) if extra_headers else None)
        events = [
            (
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_native_stream_1",
                        "type": "message",
                        "role": "assistant",
                        "model": body.get("model", MODEL),
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {"input_tokens": 10, "output_tokens": 0},
                    },
                },
            ),
            (
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
            ),
            (
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": self.label},
                },
            ),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            (
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                },
            ),
            ("message_stop", {"type": "message_stop"}),
        ]
        for etype, payload in events:
            yield f"event: {etype}\ndata: {json.dumps(payload)}\n\n".encode()
        if usage_sink is not None:
            usage_sink.update({"input_tokens": 10, "output_tokens": 5})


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
    client: AsyncClient,
    *,
    stream: bool,
    surface: str = "messages",
    model: str = MODEL,
    extra: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    payload: dict[str, Any] = {
        "model": model,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "hello"}],
        "stream": stream,
    }
    if extra:
        payload.update(extra)
    path = f"/v1/{surface}"
    if not stream:
        resp = await client.post(path, json=payload, headers=headers)
        data = resp.json()
        if resp.status_code != 200:
            return resp.status_code, json.dumps(data), resp.text
        text = (
            data["content"][0]["text"]
            if surface == "messages"
            else data["choices"][0]["message"]["content"]
        )
        return resp.status_code, text, resp.text
    async with client.stream("POST", path, json=payload, headers=headers) as resp:
        raw = (await resp.aread()).decode("utf-8")
        return resp.status_code, raw, raw


# ---------------------------------------------------------------------------
# 1. All 14 ported Nimbus / RouteWise / Auto / Reroute parity cases
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "case", ["plain", "mixed", "disabled_native", "auto", "reroute", "mixed_chat", "auto_chat"]
)
async def test_nimbus_messages_parity_matrix(monkeypatch, case: str, stream: bool) -> None:
    """Ported 14-case parity matrix: mixed pools, disabled native, Auto, and small-call reroute."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    local = _ObservedLocal()
    limited = _CloudStub("slots", limited=True)
    backup = _CloudStub("paid")
    backup_dispatch: BaseAdapter = backup
    if case.startswith("mixed"):
        backup.config.provider = "anthropic"
        backup_dispatch = AnthropicAdapter(backup.config)
        for method in ("messages", "stream_messages", "chat_completion", "stream_chat_completion"):
            monkeypatch.setattr(backup_dispatch, method, getattr(backup, method))

    table = FixedRouter()
    adapters: list[tuple[BaseAdapter, float]] = [
        (local, 1.0),
        (limited, 1.0),
        (backup_dispatch, 1.0),
    ]
    if case == "disabled_native":
        inactive = _CloudStub("inactive")
        inactive.config.provider = "anthropic"
        inactive_native = AnthropicAdapter(inactive.config)
        for method in ("messages", "stream_messages", "chat_completion", "stream_chat_completion"):
            monkeypatch.setattr(inactive_native, method, getattr(inactive, method))
        adapters.append((inactive_native, 0.0))
    table.register_route(MODEL, adapters)

    if case == "reroute":
        source = _CloudStub("reasoning")
        source.config.id = "reasoning-source"
        source.config.supported_params = ["thinking", "max_tokens"]
        source.config.endpoint_id = "reasoning-source:paid"
        table.register_route("reasoning-source", [(source, 1.0)])
        monkeypatch.setattr(anthropic_messages, "_SMALL_MAXTOK_REROUTE_TARGET", MODEL)
        monkeypatch.setattr(anthropic_messages, "_SMALL_MAXTOK_THRESHOLD", 64)
        monkeypatch.setattr(anthropic_messages, "_reroute_enabled", AsyncMock(return_value=True))

    registry = ModelRouterRegistry(
        {
            MODEL: {
                "router": "nimbus",
                "router_params": {
                    "cloud_ttft": {"fixed_ms": 400, "per_input_token_ms": 0.1},
                    "routewise": {"budget_alpha": 0.0},
                },
            }
        },
        shared_fixed_router=table,
    )
    nimbus = registry.get_router(MODEL)
    store, op_store = AsyncMock(), AsyncMock()
    app, logger, tracker = _build_messages_app(
        table=table, registry=registry, log_store=store, op_store=op_store
    )
    app.state.services.routing_reconciler.seed_from_services()
    assert app.state.services.live_routing_table.resolve(MODEL).router is nimbus
    await nimbus.start()
    rw = nimbus.cloud_routewise_router
    assert rw is not None
    (pool_id,) = rw.concurrency_pools.keys()
    pool = rw._resolve_concurrency_pool(pool_id)
    assert pool is not None and pool.limit == 1

    app.state.services.auto_mode = AutoMode(
        parse_auto_config(
            {
                "default_profile": "balance",
                "profiles": {
                    p: {"candidates": [{"model": MODEL}]}
                    for p in ("fast", "balance", "intelligence")
                },
            }
        )
    )
    monkeypatch.setattr("serving.auto_mode.auto_mode_enabled", AsyncMock(return_value=True))
    raw_bodies: list[str] = []

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

            async def call(model: str) -> list[Any]:
                status, body, raw = await _send_messages(
                    client,
                    stream=stream,
                    model=model,
                    surface="chat/completions" if case.endswith("_chat") else "messages",
                )
                raw_bodies.append(raw)
                result = next(
                    (
                        x
                        for x in ["slots", "paid", "overloaded_error", "invalid_request_error"]
                        if x in body
                    ),
                    body[:150],
                )
                return [status, result]

            if case.startswith("auto") or case == "reroute":
                replies = [
                    await call("reasoning-source" if case == "reroute" else "auto-intelligence")
                ]
                held = None
            else:
                limited.block = True
                t = asyncio.create_task(call(MODEL))
                try:
                    await asyncio.wait_for(limited.first.wait(), 2)
                    assert pool is rw._resolve_concurrency_pool(pool_id)
                    held = pool.active
                    other = await asyncio.wait_for(call(MODEL), 3)
                finally:
                    limited.release.set()
                    primary = await t
                replies = [primary, other]

            await ledger_for(op_store).flush()
            if tracker._background_tasks:
                await asyncio.gather(*tracker._background_tasks)

            assert pool.active == 0
            assert local.calls == len(replies)
            # Local Nimbus admission MUST receive real finite cloud_ttft_ms (never None or inf).
            assert len(local.remote) == len(replies)
            for observed_ttft in local.remote:
                assert isinstance(observed_ttft, (int, float))
                assert math.isfinite(observed_ttft) and observed_ttft >= 400.0

            if case.startswith("auto") or case == "reroute":
                assert limited.calls + backup.calls == 1
                assert replies == [[200, "slots"]]
                # Single billing and single log row on spill.
                op_store.increment_user_cost.assert_awaited_once_with(
                    "test-user", ANY, day=ANY, api_key_id=None, requests=1
                )
                if case == "auto":
                    assert '"auto-intelligence"' in raw_bodies[0]
                    assert MODEL not in raw_bodies[0]
            else:
                assert limited.peak <= pool.limit
                assert held == 1
                assert backup.calls == 1
                assert replies == [[200, "slots"], [200, "paid"]]
    finally:
        await logger.stop()
        await nimbus.stop()


# ---------------------------------------------------------------------------
# 2. Mixed-pool provider_type="quota" reservation + non-refund + RoutingObservation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("fail_quota", [False, True], ids=["quota-ok", "quota-error-no-refund"])
async def test_mixed_pool_quota_decrements_without_refund_and_records_observation(
    monkeypatch, stream: bool, fail_quota: bool
) -> None:
    """Mixed pool (OpenAI quota + native Anthropic backup) consumes quota without refund on error."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    quota_oai = _CloudStub(
        "quota-oai",
        quota=True,
        prompt_price="0.5",
        completion_price="1.0",
        fail_status=503 if fail_quota else None,
    )
    native_ant = _NativeAnthropicStub("ant-backup", prompt_price="10", completion_price="20")

    table = FixedRouter()
    table.register_route(MODEL, [(quota_oai, 1.0), (native_ant, 1.0)])
    registry = ModelRouterRegistry(
        {
            MODEL: {
                "router": "routewise",
                "router_params": {"budget_alpha": 0.0, "fallback_mode": "policy"},
            }
        },
        shared_fixed_router=table,
    )
    rw = registry.get_router(MODEL)
    # Warm the envelope and seed a real provider-backed quota snapshot (90 remaining of 100).
    for _ in range(5):
        rw.envelope.observe(MODEL, 0.00001)
        rw.envelope.observe(MODEL, 0.01)

    async def fake_fetch_chutes() -> list[ProviderQuotaResult]:
        return [
            ProviderQuotaResult(
                name="chutes",
                display_name="Chutes",
                key_configured=True,
                key_masked="***",
                fetched_at=None,
                ok=True,
                error=None,
                usages=[
                    ProviderQuotaUsage(
                        label="Daily requests",
                        used=10.0,
                        limit=100.0,
                        unit="requests",
                        reset_at=None,
                    )
                ],
            )
        ]

    rw.quota_snapshots = ProviderQuotaSnapshotStore(fetchers={"chutes": fake_fetch_chutes})
    rw._build_resource_pools()
    await rw.refresh_quota_snapshots_once()
    qsource = QuotaSource(provider="chutes", usage_label="Daily requests", unit="requests")
    (quota_pool_id,) = rw.quota_pools.keys()
    qpool = rw.quota_pools[quota_pool_id]
    initial_remaining = qpool.remaining
    assert initial_remaining == 90

    logged = asyncio.Event()
    log_store, op_store = AsyncMock(), AsyncMock()
    log_store.log_request.side_effect = lambda *a, **kw: logged.set()
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=log_store, op_store=op_store
    )
    app.state.services.routing_reconciler.seed_from_services()
    await rw.start()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            status, body, raw = await _send_messages(client, stream=stream)
            assert status == 200, raw
            expected_label = "ant-backup" if fail_quota else "quota-oai"
            assert expected_label in body
            await asyncio.wait_for(logged.wait(), 3)
            await ledger_for(op_store).flush()
    finally:
        await logger.stop()
        await rw.stop()

    assert quota_oai.calls == 1
    assert native_ant.calls == (1 if fail_quota else 0)
    # Quota MUST have decremented by 1 and MUST NOT be refunded on upstream 503 error.
    assert qpool.remaining == initial_remaining - 1
    snap = rw.quota_snapshots.get(qsource)
    assert snap is not None and snap.remaining == initial_remaining - 1
    # RoutingObservation MUST be recorded on RouteWiseRouter for the serving endpoint.
    served_ep = endpoint_id_for_adapter(native_ant if fail_quota else quota_oai)
    profile = rw._latency_profiles[served_ep]
    now = time.time()
    if stream:
        assert profile.total_count(now) >= 1
    else:
        assert profile.untimed_success_count(now) >= 1


# ---------------------------------------------------------------------------
# 3. Tier 1 Soft Hints (Claude Code cache_control) on OpenAI & native Anthropic
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_claude_code_cache_control_hits_openai_and_preserves_on_native(
    monkeypatch, stream: bool
) -> None:
    """Tier 1 cache_control NEVER excludes OpenAI/SGLang and stays intact on native Anthropic."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    cheap_oai = _CloudStub("sglang-oai", limited=True, prompt_price="0.5", completion_price="1.0")
    native_ant = _NativeAnthropicStub("ant-native", prompt_price="10", completion_price="20")

    table = FixedRouter()
    table.register_route(MODEL, [(cheap_oai, 1.0), (native_ant, 1.0)])
    registry = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table,
    )
    rw = registry.get_router(MODEL)
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    await rw.start()

    cache_control_extra = {
        "system": [
            {"type": "text", "text": "You are Claude Code.", "cache_control": {"type": "ephemeral"}}
        ],
        "messages": [
            {
                "role": "user",
                "content": [{"type": "text", "text": "hi", "cache_control": {"type": "ephemeral"}}],
            }
        ],
        "tools": [
            {
                "name": "read_file",
                "description": "Read a file",
                "input_schema": {"type": "object"},
                "cache_control": {"type": "ephemeral"},
            }
        ],
    }

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # First call: OpenAI route is cheaper -> MUST serve it (not excluded by cache_control)
            # Hold slot so second concurrent call overflows to native Anthropic.
            cheap_oai.block = True
            t1 = asyncio.create_task(
                _send_messages(client, stream=stream, extra=cache_control_extra)
            )
            try:
                await asyncio.wait_for(cheap_oai.first.wait(), 2)
                s2, b2, raw2 = await asyncio.wait_for(
                    _send_messages(client, stream=stream, extra=cache_control_extra), 3
                )
            finally:
                cheap_oai.release.set()
                s1, b1, raw1 = await t1
    finally:
        await logger.stop()
        await rw.stop()

    assert s1 == 200, raw1
    assert "sglang-oai" in b1
    assert s2 == 200, raw2
    assert "ant-native" in b2
    assert cheap_oai.calls == 1
    assert native_ant.calls == 1
    # Native Anthropic MUST receive cache_control verbatim (never stripped by OpenAI path).
    sent_native = native_ant.captured_bodies[0]
    assert sent_native["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert sent_native["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert sent_native["tools"][0]["cache_control"] == {"type": "ephemeral"}


# ---------------------------------------------------------------------------
# 4. Tier 3 Native-Only Hard Gate (PDF, citations, server tools, signed thinking)
#    + Tier 2 output_config.format + up-front unbilled_work_refusal
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_native_only_pdf_routes_exclusively_to_native_in_mixed_pool(
    monkeypatch, stream: bool
) -> None:
    """PDF document in mixed Nimbus pool bypasses local & OpenAI cloud and hits native Anthropic."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    local = _ObservedLocal()
    cheap_oai = _CloudStub("cheap-oai", prompt_price="0.1", completion_price="0.2")
    native_ant = _NativeAnthropicStub("ant-pdf", prompt_price="10", completion_price="20")

    table = FixedRouter()
    table.register_route(MODEL, [(local, 1.0), (cheap_oai, 1.0), (native_ant, 1.0)])
    registry = ModelRouterRegistry(
        {
            MODEL: {
                "router": "nimbus",
                "router_params": {
                    "cloud_ttft": {"fixed_ms": 400, "per_input_token_ms": 0.1},
                    "routewise": {"budget_alpha": 0.0},
                },
            }
        },
        shared_fixed_router=table,
    )
    nimbus = registry.get_router(MODEL)
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    await nimbus.start()

    pdf_extra = {
        "messages": [{"role": "user", "content": [_PDF_BLOCK, {"type": "text", "text": "read"}]}]
    }
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            status, body, raw = await _send_messages(client, stream=stream, extra=pdf_extra)
            assert status == 200, raw
            assert "ant-pdf" in body
    finally:
        await logger.stop()
        await nimbus.stop()

    assert local.calls == 0
    assert cheap_oai.calls == 0
    assert native_ant.calls == 1
    assert native_ant.captured_bodies[0]["messages"][0]["content"][0] == _PDF_BLOCK


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("native_state", ["openai_only", "disabled_native", "circuit_open"])
async def test_native_only_pdf_returns_400_when_no_enabled_native_and_503_when_circuit_open(
    monkeypatch, stream: bool, native_state: str
) -> None:
    """Tier 3 PDF returns 400 when zero enabled native routes exist, 503 when native circuit open."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    cheap_oai = _CloudStub("cheap-oai", prompt_price="0.1", completion_price="0.2")
    native_ant = _NativeAnthropicStub("ant-pdf", prompt_price="10", completion_price="20")

    table = FixedRouter()
    if native_state == "openai_only":
        table.register_route(MODEL, [(cheap_oai, 1.0)])
    elif native_state == "disabled_native":
        table.register_route(MODEL, [(cheap_oai, 1.0), (native_ant, 0.0)])
    else:
        table.register_route(MODEL, [(cheap_oai, 1.0), (native_ant, 1.0)])
        ep = endpoint_id_for_adapter(native_ant)
        table.endpoint_health_registry.ensure(ep)
        for _ in range(10):
            table.endpoint_health_registry.record_failure(ep, reason="test_trip")

    registry = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table,
    )
    rw = registry.get_router(MODEL)
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    await rw.start()

    pdf_extra = {
        "messages": [{"role": "user", "content": [_PDF_BLOCK, {"type": "text", "text": "read"}]}]
    }
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            status, body, raw = await _send_messages(client, stream=stream, extra=pdf_extra)
    finally:
        await logger.stop()
        await rw.stop()

    if native_state == "circuit_open":
        assert status == 503, raw
        assert "overloaded_error" in body
    else:
        assert status == 400, raw
        assert "invalid_request_error" in body
        assert "reads documents as text only" in body
    assert cheap_oai.calls == 0
    assert native_ant.calls == 0


@pytest.mark.asyncio
async def test_unbilled_work_refused_up_front_before_route_claim_in_mixed_pool(monkeypatch) -> None:
    """Paid server tool in mixed pool returns 400 before claiming any concurrency or quota slot."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    limited_oai = _CloudStub("slots", limited=True)
    native_ant = _NativeAnthropicStub("ant-native")

    table = FixedRouter()
    table.register_route(MODEL, [(limited_oai, 1.0), (native_ant, 1.0)])
    registry = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table,
    )
    rw = registry.get_router(MODEL)
    (pool_id,) = rw.concurrency_pools.keys()
    pool = rw._resolve_concurrency_pool(pool_id)
    assert pool is not None

    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    await rw.start()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for stream in (False, True):
                status, body, raw = await _send_messages(
                    client,
                    stream=stream,
                    extra={"tools": [{"type": "web_search_20260209", "name": "web_search"}]},
                )
                assert status == 400, raw
                assert "web_search_20260209" in body
    finally:
        await logger.stop()
        await rw.stop()

    assert limited_oai.calls == 0
    assert native_ant.calls == 0
    assert pool.active == 0


# ---------------------------------------------------------------------------
# 5. Mid-stream client disconnect (aclose) releases RouteWise concurrency slot
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mid_stream_client_disconnect_releases_routewise_concurrency_slot(
    monkeypatch,
) -> None:
    """Closing a streaming /v1/messages response mid-stream MUST release RouteWise pool.active."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    limited_oai = _CloudStub("slots", limited=True)
    limited_oai.hold_mid_stream = True
    native_ant = _NativeAnthropicStub("ant-backup")

    table = FixedRouter()
    table.register_route(MODEL, [(limited_oai, 1.0), (native_ant, 1.0)])
    registry = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table,
    )
    rw = registry.get_router(MODEL)
    (pool_id,) = rw.concurrency_pools.keys()
    pool = rw._resolve_concurrency_pool(pool_id)
    assert pool is not None and pool.limit == 1

    log_store, op_store = AsyncMock(), AsyncMock()
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=log_store, op_store=op_store
    )
    app.state.services.routing_reconciler.seed_from_services()
    await rw.start()

    ctx = ExecutionContext(
        user_ctx=read_only({"user_id": "test-user", "role": "internal", "authenticated": True}),
        origin=ClientOrigin.for_batch(
            path="/v1/messages",
            ip=ClientIpInfo(
                client_ip="127.0.0.1",
                peer_ip="127.0.0.1",
                source="peer",
                trusted_proxy_headers=False,
                resolved=True,
            ),
            user_agent="pytest",
        ),
        admission=admission_from(None),
        batch=None,
        timeout_probe=None,
    )
    msg_services = anthropic_messages.MessagesServices(
        router=table,
        log_store=log_store,
        op_store=op_store,
        visibility=None,
        completions_logger=logger,
        app_services=app.state.services,
    )

    try:
        outcome = await anthropic_messages.execute_messages(
            {
                "model": MODEL,
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "hello"}],
                "stream": True,
            },
            ctx,
            msg_services,
            anthropic_messages.MessagesConstraints.online(),
        )
        assert isinstance(outcome, anthropic_messages.MessagesStream)
        first_frame = await asyncio.wait_for(anext(outcome.frames), 3)
        assert first_frame
        await asyncio.wait_for(limited_oai.first.wait(), 3)
        assert pool.active == 1

        # Simulate mid-stream client disconnect via aclose().
        await outcome.aclose()
        assert pool.active == 0, f"Concurrency slot leaked after aclose: active={pool.active}"

        # Subsequent request reuses the released slot cleanly.
        limited_oai.hold_mid_stream = False
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            status, body, raw = await _send_messages(client, stream=True)
            assert status == 200, raw
            assert "slots" in body
            assert pool.active == 0
    finally:
        limited_oai.release.set()
        await logger.stop()
        await rw.stop()


@pytest.mark.asyncio
async def test_fixed_router_messages_declaration_order_unchanged(monkeypatch) -> None:
    """FixedRouter Messages selection order remains declaration-order (first eligible route wins)."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    expensive_first = _CloudStub("expensive-first", prompt_price="20", completion_price="40")
    cheap_second = _CloudStub("cheap-second", prompt_price="0.1", completion_price="0.2")

    table = FixedRouter()
    table.register_route(MODEL, [(expensive_first, 1.0), (cheap_second, 1.0)])
    registry = ModelRouterRegistry({MODEL: {"router": "fixed"}}, shared_fixed_router=table)
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for stream in (False, True):
                status, body, raw = await _send_messages(client, stream=stream)
                assert status == 200, raw
                assert "expensive-first" in body
    finally:
        await logger.stop()
    assert expensive_first.calls == 2
    assert cheap_second.calls == 0


# ---------------------------------------------------------------------------
# 6. Auto concealment on spill failure + capability gate & stream_codec unit checks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auto_model_name_stays_concealed_when_nimbus_cloud_spill_fails(monkeypatch) -> None:
    """When Auto spills from Nimbus local and cloud has no available route, auto-* stays concealed."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    local = _ObservedLocal()
    cloud = _CloudStub("cloud-down")
    table = FixedRouter()
    table.register_route(MODEL, [(local, 1.0), (cloud, 1.0)])
    # Trip cloud circuit so spill fails with 503.
    cloud_ep = endpoint_id_for_adapter(cloud)
    table.endpoint_health_registry.ensure(cloud_ep)
    for _ in range(10):
        table.endpoint_health_registry.record_failure(cloud_ep, reason="trip")

    registry = ModelRouterRegistry(
        {
            MODEL: {
                "router": "nimbus",
                "router_params": {
                    "cloud_ttft": {"fixed_ms": 400, "per_input_token_ms": 0.1},
                    "routewise": {"budget_alpha": 0.0},
                },
            }
        },
        shared_fixed_router=table,
    )
    nimbus = registry.get_router(MODEL)
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    app.state.services.auto_mode = AutoMode(
        parse_auto_config(
            {
                "default_profile": "balance",
                "profiles": {
                    p: {"candidates": [{"model": MODEL}]}
                    for p in ("fast", "balance", "intelligence")
                },
            }
        )
    )
    monkeypatch.setattr("serving.auto_mode.auto_mode_enabled", AsyncMock(return_value=True))
    await nimbus.start()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            status, body, raw = await _send_messages(
                client, stream=False, model="auto-intelligence"
            )
            assert status == 503, raw
            assert "auto-intelligence" in body
            assert MODEL not in body
    finally:
        await logger.stop()
        await nimbus.stop()


def test_protocol_capability_gate_three_tiers() -> None:
    """Unit checks for Tier 1 soft hints, Tier 2 translatables, and Tier 3 native-only hard gates."""
    gate = ProtocolCapabilityGate()
    oai = _CloudStub("oai", supports_structured_output=False)
    oai_so = _CloudStub("oai-so", supports_structured_output=True)
    native = _NativeAnthropicStub("ant")

    # Tier 1: cache_control never restricts OpenAI routes.
    d1 = gate.evaluate(
        {
            "model": MODEL,
            "system": [{"type": "text", "text": "sys", "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": "hi"}],
        },
        model_id=MODEL,
        enabled_adapters=[oai, native],
        eligible_adapters=[oai, native],
    )
    assert d1.refusal is None
    assert d1.endpoint_scope is None
    assert "cache_control" in d1.requirements.soft_hints

    # Tier 2: output_config.format requires native or supports_structured_output.
    d2 = gate.evaluate(
        {
            "model": MODEL,
            "messages": [{"role": "user", "content": "hi"}],
            "output_config": {"format": {"type": "json_schema", "schema": {"type": "object"}}},
        },
        model_id=MODEL,
        enabled_adapters=[oai, oai_so, native],
        eligible_adapters=[oai, oai_so, native],
    )
    assert d2.refusal is None
    assert d2.endpoint_scope == frozenset(
        {endpoint_id_for_adapter(oai_so), endpoint_id_for_adapter(native)}
    )

    # Tier 3: citations, built-in server tools, verifiable thinking.signature -> native only.
    for body_case, expected_reason in [
        (
            {
                "model": MODEL,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "doc", "citations": {"enabled": True}}
                        ],
                    }
                ],
            },
            "citations",
        ),
        (
            {
                "model": MODEL,
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [{"type": "bash_20250124", "name": "bash"}],
            },
            "server_tools",
        ),
        (
            {
                "model": MODEL,
                "messages": [
                    {
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": "hmm", "signature": "EqoBCk..."}
                        ],
                    },
                    {"role": "user", "content": "next"},
                ],
            },
            "thinking_signature",
        ),
    ]:
        d3 = gate.evaluate(
            body_case,
            model_id=MODEL,
            enabled_adapters=[oai, native],
            eligible_adapters=[oai, native],
        )
        assert d3.refusal is None
        assert expected_reason in d3.requirements.native_only_reasons
        assert d3.endpoint_scope == frozenset({endpoint_id_for_adapter(native)})

        d3_oai_only = gate.evaluate(
            body_case,
            model_id=MODEL,
            enabled_adapters=[oai],
            eligible_adapters=[oai],
        )
        assert d3_oai_only.refusal is not None and d3_oai_only.refusal.status == 400

    # Empty thinking signature (translator-emitted) must NOT block OpenAI routes.
    d_empty_sig = gate.evaluate(
        {
            "model": MODEL,
            "messages": [
                {
                    "role": "assistant",
                    "content": [{"type": "thinking", "thinking": "hmm", "signature": ""}],
                },
                {"role": "user", "content": "next"},
            ],
        },
        model_id=MODEL,
        enabled_adapters=[oai],
        eligible_adapters=[oai],
    )
    assert d_empty_sig.refusal is None
    assert not d_empty_sig.requirements.requires_native


def test_stream_frame_codec_contract_and_env_toggle(monkeypatch) -> None:
    """Verify Day-0 StreamFrameCodec contract, pure-Python codecs, and HI_RUST_STREAM_CODEC=0."""
    monkeypatch.setenv("HI_RUST_STREAM_CODEC", "0")
    assert is_rust_stream_codec_enabled() is False
    assert load_native_stream_codec_module() is None

    chat_codec = create_chat_stream_codec(
        model=MODEL,
        completion_id="chatcmpl-test-1",
        serializer_mode="strict_openai",
        reasoning_asked=True,
    )
    assert isinstance(chat_codec, PythonChatStreamCodec)
    assert isinstance(chat_codec, StreamFrameCodec)

    raw_stream = (
        b'data: {"choices":[],"_routing":{"provider":"sglang","endpoint_id":"m:local"}}\r\n\r\n'
        b'data: {"id":"orig","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"reasoning_content":"plan"},"finish_reason":null}]}\r\n\r\n'
        b'data: {"id":"orig","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"hel"},"finish_reason":null}]}\r\n\r\n'
        b'data: {"id":"orig","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"lo"},"finish_reason":"stop"}],"usage":{"prompt_tokens":4,"completion_tokens":2}}\r\n\r\n'
        b"data: [DONE]\r\n\r\n"
    )
    step = chat_codec.feed_chunk(raw_stream)
    assert step.terminal == "done"
    assert step.saw_first_token is True
    assert step.saw_hidden_reasoning is False
    assert step.reasoning_delta == "plan"
    assert step.content_delta == "hello"
    assert step.routing_meta == {"provider": "sglang", "endpoint_id": "m:local"}
    assert step.usage_snapshot == {"prompt_tokens": 4, "completion_tokens": 2}
    assert b"_routing" not in step.downstream_bytes
    assert b"reasoning_content" not in step.downstream_bytes
    assert b"chatcmpl-test-1" in step.downstream_bytes
    assert step.downstream_bytes.endswith(b"data: [DONE]\n\n")
    final_chat = chat_codec.final_message()
    assert final_chat["choices"][0]["message"]["content"] == "hello"
    assert final_chat["choices"][0]["message"]["reasoning_content"] == "plan"

    # Anthropic translation codec + truncated EOF handling.
    ant_codec = create_openai_to_anthropic_stream_codec(model=MODEL, message_id="msg_test_1")
    assert isinstance(ant_codec, PythonOpenAIToAnthropicStreamCodec)
    assert isinstance(ant_codec, StreamFrameCodec)
    s1 = ant_codec.feed_chunk(
        b'data: {"choices":[{"index":0,"delta":{"content":"hi"},"finish_reason":null}]}\n\n'
    )
    assert s1.saw_first_token is True
    assert b"event: message_start" in s1.downstream_bytes
    assert b"event: content_block_delta" in s1.downstream_bytes
    eof_step = ant_codec.flush_eof()
    assert eof_step.terminal == "incomplete"
    assert b"event: message_stop" not in eof_step.downstream_bytes


# ---------------------------------------------------------------------------
# 7. Audit regression checks: native SSE framing/errors, heterogeneous effort,
#    structured-output translation, top-level reasoning_effort, and alias_input
# ---------------------------------------------------------------------------


def test_has_non_empty_content_anthropic_sse_edge_cases() -> None:
    """event: error, empty deltas, and framing events must NOT count as generated content."""
    from routing.streaming import has_non_empty_content

    assert (
        has_non_empty_content(
            b'event: error\ndata: {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}\n\n'
        )
        is False
    )
    assert (
        has_non_empty_content(
            b'event:error\ndata: {"type":"error","error":{"type":"api_error","message":"boom"}}\n\n'
        )
        is False
    )
    assert (
        has_non_empty_content(
            b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":""}}\n\n'
        )
        is False
    )
    assert (
        has_non_empty_content(
            b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":""}}\n\n'
        )
        is False
    )
    assert (
        has_non_empty_content(
            b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":""}}\n\n'
        )
        is False
    )
    assert (
        has_non_empty_content(
            b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
        )
        is False
    )
    assert (
        has_non_empty_content(
            b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"t1","name":"bash","input":{}}}\n\n'
        )
        is True
    )
    assert (
        has_non_empty_content(
            b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}\n\n'
        )
        is True
    )


@pytest.mark.asyncio
async def test_native_stream_error_event_does_not_record_routewise_success(monkeypatch) -> None:
    """Streaming message_start followed by event: error must NOT invoke _on_success."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    err_ant = _NativeAnthropicStub("err-ant", prompt_price="1", completion_price="2")

    async def _err_stream(body, *, request_id, usage_sink=None, extra_headers=None):
        del body, request_id, usage_sink, extra_headers
        yield (
            b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_e","type":"message","role":"assistant","model":"glm-5.3-flash","content":[],"usage":{"input_tokens":4,"output_tokens":0}}}\n\n'
        )
        yield (
            b'event: error\ndata: {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}\n\n'
        )

    monkeypatch.setattr(err_ant, "stream_messages", _err_stream)

    table = FixedRouter()
    table.register_route(MODEL, [(err_ant, 1.0)])
    registry = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table,
    )
    rw = registry.get_router(MODEL)
    success_calls: list[str] = []
    orig_on_success = rw._on_success

    def _spy_success(ep: str, **kw: Any) -> None:
        success_calls.append(ep)
        orig_on_success(ep, **kw)

    monkeypatch.setattr(rw, "_on_success", _spy_success)
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    await rw.start()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            status, body, _raw = await _send_messages(client, stream=True)
            assert status == 200
            assert "overloaded_error" in body
    finally:
        await logger.stop()
        await rw.stop()

    assert success_calls == []


@pytest.mark.asyncio
async def test_native_stream_fragmented_message_start_records_real_ttft(monkeypatch) -> None:
    """Fragmented message_start chunks must be framed via WholeEvents so TTFT measures first token."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    slow_ant = _NativeAnthropicStub("slow-ant", prompt_price="1", completion_price="2")
    delay_s = 0.2

    async def _fragmented_stream(body, *, request_id, usage_sink=None, extra_headers=None):
        del body, request_id, extra_headers
        # Split message_start across two raw reads (like aiohttp iter_any).
        yield b'event: message_start\ndata: {"type":"message_'
        yield b'start","message":{"id":"msg_frag","type":"message","role":"assistant","model":"glm-5.3-flash","content":[],"usage":{"input_tokens":4,"output_tokens":0}}}\n\n'
        await asyncio.sleep(delay_s)
        yield b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
        yield b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}\n\n'
        yield b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
        yield b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},"usage":{"input_tokens":4,"output_tokens":1}}\n\n'
        yield b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
        if usage_sink is not None:
            usage_sink.update({"input_tokens": 4, "output_tokens": 1})

    monkeypatch.setattr(slow_ant, "stream_messages", _fragmented_stream)

    table = FixedRouter()
    table.register_route(MODEL, [(slow_ant, 1.0)])
    registry = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table,
    )
    rw = registry.get_router(MODEL)
    logged = asyncio.Event()
    log_store = AsyncMock()
    log_store.log_request.side_effect = lambda *a, **kw: logged.set()
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=log_store, op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    await rw.start()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            status, body, raw = await _send_messages(client, stream=True)
            assert status == 200, raw
            assert '"hi"' in body
            await asyncio.wait_for(logged.wait(), 3)
    finally:
        await logger.stop()
        await rw.stop()

    row = log_store.log_request.call_args.kwargs
    attempt_ttft = row["metadata"]["routewise"]["attempt_ttft_ms"]
    assert attempt_ttft is not None and attempt_ttft >= 150.0


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("first_efforts", "second_efforts", "expected_sent"),
    [
        pytest.param(None, ["low", "high", "max"], "high", id="second-supports-first-lacks"),
        pytest.param(["low", "high", "max"], ["low"], None, id="first-supports-second-lacks"),
    ],
)
async def test_heterogeneous_openai_pool_applies_selected_adapter_reasoning_effort(
    monkeypatch,
    stream: bool,
    first_efforts: list[str] | None,
    second_efforts: list[str] | None,
    expected_sent: str | None,
) -> None:
    """_MessagesLeafExecutor must evaluate reasoning_effort against the selected adapter."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    first = _CloudStub("first-expensive", prompt_price="10", completion_price="20")
    second = _CloudStub("second-cheap", prompt_price="0.5", completion_price="1.0")
    if first_efforts is not None:
        first.config.supported_params = ["max_tokens", "stream", "reasoning_effort"]
        first.config.reasoning_efforts = first_efforts
    else:
        first.config.supported_params = ["max_tokens", "stream"]
    if second_efforts is not None:
        second.config.supported_params = ["max_tokens", "stream", "reasoning_effort"]
        second.config.reasoning_efforts = second_efforts

    table = FixedRouter()
    table.register_route(MODEL, [(first, 1.0), (second, 1.0)])
    registry = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table,
    )
    rw = registry.get_router(MODEL)
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    await rw.start()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            status, body, raw = await _send_messages(
                client, stream=stream, extra={"output_config": {"effort": "high"}}
            )
            assert status == 200, raw
            assert "second-cheap" in body
    finally:
        await logger.stop()
        await rw.stop()

    assert first.calls == 0
    assert second.calls == 1
    _msgs, sent_params = second.captured_chat_calls[0]
    assert sent_params.get("reasoning_effort") == expected_sent


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_mixed_pool_output_config_format_translates_to_openai_response_format(
    monkeypatch, stream: bool
) -> None:
    """output_config.format JSON schema translates into OpenAI response_format on supports_structured_output route."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    oai_so = _CloudStub(
        "oai-so", prompt_price="0.5", completion_price="1.0", supports_structured_output=True
    )
    native_ant = _NativeAnthropicStub("ant-native", prompt_price="10", completion_price="20")

    table = FixedRouter()
    table.register_route(MODEL, [(oai_so, 1.0), (native_ant, 1.0)])
    registry = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table,
    )
    rw = registry.get_router(MODEL)
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    await rw.start()

    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            status, body, raw = await _send_messages(
                client,
                stream=stream,
                extra={"output_config": {"format": {"type": "json_schema", "schema": schema}}},
            )
            assert status == 200, raw
            assert "oai-so" in body
    finally:
        await logger.stop()
        await rw.stop()

    assert oai_so.calls == 1
    assert native_ant.calls == 0
    _msgs, sent_params = oai_so.captured_chat_calls[0]
    assert sent_params["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "response", "strict": True, "schema": schema},
    }


@pytest.mark.asyncio
async def test_mixed_pool_top_level_reasoning_effort_routes_to_openai_while_unbilled_still_400(
    monkeypatch,
) -> None:
    """Top-level reasoning_effort routes to OpenAI in mixed pools; genuine unbilled work still 400s."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    oai = _CloudStub("oai-eff", prompt_price="0.5", completion_price="1.0")
    oai.config.supported_params = ["max_tokens", "stream", "reasoning_effort"]
    oai.config.reasoning_efforts = ["low", "high"]
    native_ant = _NativeAnthropicStub("ant-native", prompt_price="10", completion_price="20")

    table = FixedRouter()
    table.register_route(MODEL, [(oai, 1.0), (native_ant, 1.0)])
    registry = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table,
    )
    rw = registry.get_router(MODEL)
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    await rw.start()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for stream in (False, True):
                status, body, raw = await _send_messages(
                    client, stream=stream, extra={"reasoning_effort": "high"}
                )
                assert status == 200, raw
                assert "oai-eff" in body

            # Genuine unbilled work still refused 400 up front.
            s_speed, b_speed, _ = await _send_messages(
                client, stream=False, extra={"speed": "fast"}
            )
            assert s_speed == 400 and "speed" in b_speed

            s_beta, b_beta, _ = await _send_messages(
                client,
                stream=False,
                headers={"anthropic-beta": "context-1m-2025-08-07"},
            )
            assert s_beta == 400 and "context-1m-2025-08-07" in b_beta
    finally:
        await logger.stop()
        await rw.stop()

    assert oai.calls == 2
    assert native_ant.calls == 0
    assert all(p.get("reasoning_effort") == "high" for _, p in oai.captured_chat_calls)


@pytest.mark.asyncio
async def test_plain_alias_preserves_alias_input_across_nimbus_cloud_spill(monkeypatch) -> None:
    """A plain Anthropic alias keeps metadata.alias_input intact after Nimbus local decline."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    local = _ObservedLocal()
    cloud = _CloudStub("cloud-alias", prompt_price="0.5", completion_price="1.0")
    table = FixedRouter()
    table.register_route(MODEL, [(local, 1.0), (cloud, 1.0)])
    monkeypatch.setattr(
        anthropic_messages,
        "resolve_anthropic_alias",
        lambda name: MODEL if name == "glm-anthropic-alias" else name,
    )

    registry = ModelRouterRegistry(
        {
            MODEL: {
                "router": "nimbus",
                "router_params": {
                    "cloud_ttft": {"fixed_ms": 400, "per_input_token_ms": 0.1},
                    "routewise": {"budget_alpha": 0.0},
                },
            }
        },
        shared_fixed_router=table,
    )
    nimbus = registry.get_router(MODEL)
    logged = asyncio.Event()
    log_store = AsyncMock()
    log_store.log_request.side_effect = lambda *a, **kw: logged.set()
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=log_store, op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    await nimbus.start()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            status, body, raw = await _send_messages(
                client, stream=False, model="glm-anthropic-alias"
            )
            assert status == 200, raw
            assert "cloud-alias" in body
            await asyncio.wait_for(logged.wait(), 3)
    finally:
        await logger.stop()
        await nimbus.stop()

    row = log_store.log_request.call_args.kwargs
    assert row["metadata"]["alias_input"] == "glm-anthropic-alias"
    assert row["metadata"]["offload"] == "declined_at_cutoff"


def test_apply_reasoning_effort_drops_top_level_effort_on_mapped_route_in_heterogeneous_pool() -> (
    None
):
    """Top-level ``reasoning_effort`` and ``output_config.effort`` behave identically on mapped siblings."""
    unmapped = _CloudStub("unmapped", prompt_price="10", completion_price="20")
    unmapped.config.supported_params = ["max_tokens", "stream", "reasoning_effort"]
    unmapped.config.reasoning_efforts = ["low", "high"]

    mapped = _CloudStub("mapped", prompt_price="0.5", completion_price="1.0")
    mapped.config.supported_params = ["max_tokens", "stream", "reasoning_effort"]
    mapped.config.reasoning_effort_map = {"low": "low"}

    b_output_cfg: dict[str, Any] = {"output_config": {"effort": "high"}}
    anthropic_messages._apply_reasoning_effort(
        b_output_cfg, mapped, "r1", routes=[unmapped, mapped]
    )
    assert b_output_cfg.get("reasoning_effort") is None

    b_top_level: dict[str, Any] = {"reasoning_effort": "high"}
    anthropic_messages._apply_reasoning_effort(b_top_level, mapped, "r2", routes=[unmapped, mapped])
    assert b_top_level.get("reasoning_effort") is None

    # A declared level on the mapped route is still forwarded for both spellings.
    b_low: dict[str, Any] = {"reasoning_effort": "low"}
    anthropic_messages._apply_reasoning_effort(b_low, mapped, "r3", routes=[unmapped, mapped])
    assert b_low.get("reasoning_effort") == "low"
