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
- Invariant A: strict pre-reservation validation (unbilled work, unsupported effort,
  invalid output_config.format, unreadable PDF, missing pricing) before RouteWise quota
  consumption (0 quota consumed on every refusal)
- Invariant B: MESSAGES_MIXED_POOL_SELECTION ("preserve_order" default vs "routewise" opt-in)
  separating capacity/quota enforcement from candidate selection distribution
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from typing import Any
from unittest.mock import AsyncMock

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
from serving.surfaces.messages import (
    settlement as messages_settlement,
    streaming as messages_streaming,
)
from serving.utils.request_ip import ClientIpInfo
from tests.fixtures.cost_increments import written_costs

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
        limited: bool = False,
        quota: bool = False,
        prompt_price: str = "10",
        completion_price: str = "20",
        fail_status: int | None = None,
        allowed_roles: set[str] | None = None,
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
                **extra_cfg,
            )
        )
        self.label = label
        self.calls = 0
        self.active = 0
        self.peak = 0
        self.block = False
        self.first = asyncio.Event()
        self.release = asyncio.Event()
        self.fail_status = fail_status
        self._allowed_roles = allowed_roles
        self.captured_bodies: list[dict[str, Any]] = []
        self.captured_headers: list[dict[str, str] | None] = []

    def has_capacity_for_role(self, role: str) -> bool:
        if self._allowed_roles is None:
            return True
        return role in self._allowed_roles

    async def _visit(self) -> None:
        self.calls += 1
        self.active += 1
        self.peak = max(self.active, self.peak)
        self.first.set()
        try:
            if self.block:
                await asyncio.wait_for(self.release.wait(), 5)
            else:
                await asyncio.sleep(0)
            if self.fail_status is not None:
                raise aiohttp.ClientResponseError(
                    request_info=None,  # type: ignore[arg-type]
                    history=(),
                    status=self.fail_status,
                    message=f"forced upstream {self.fail_status}",
                )
        finally:
            self.active -= 1

    async def messages(
        self,
        body: dict[str, Any],
        *,
        request_id: str,
        usage_sink: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        del request_id
        self.captured_bodies.append(json.loads(json.dumps(body)))
        self.captured_headers.append(dict(extra_headers) if extra_headers else None)
        await self._visit()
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
        self.captured_bodies.append(json.loads(json.dumps(body)))
        self.captured_headers.append(dict(extra_headers) if extra_headers else None)
        await self._visit()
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
        from serving.surfaces.messages import preparation as messages_preparation

        source = _CloudStub("reasoning")
        source.config.id = "reasoning-source"
        source.config.supported_params = ["thinking", "max_tokens"]
        source.config.endpoint_id = "reasoning-source:paid"
        table.register_route("reasoning-source", [(source, 1.0)])
        monkeypatch.setattr(messages_preparation, "_SMALL_MAXTOK_REROUTE_TARGET", MODEL)
        monkeypatch.setattr(messages_preparation, "_SMALL_MAXTOK_THRESHOLD", 64)
        monkeypatch.setattr(messages_preparation, "_reroute_enabled", AsyncMock(return_value=True))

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
                (written,) = written_costs(op_store)
                assert (written.user_id, written.api_key_id, written.requests) == (
                    "test-user",
                    None,
                    1,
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
    if fail_quota:
        # Policy-based fallback across mixed-protocol candidates is opt-in ("routewise").
        monkeypatch.setenv("MESSAGES_MIXED_POOL_SELECTION", "routewise")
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
        assert "cannot read a document from a PDF" in body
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
# 6. Auto concealment on spill failure + capability gate unit checks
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

    # Historical signed thinking / redacted_thinking is a Tier-2 soft hint:
    # ProtocolCapabilityGate records it in soft_hints and NEVER strips OpenAI
    # fallbacks from endpoint_scope (mixed-pool native preference is enforced
    # as a soft ordering / 2-stage fallback at dispatch time).
    for signed_block in (
        {"type": "thinking", "thinking": "hmm", "signature": "EqoBCk..."},
        {"type": "redacted_thinking", "data": "opaque-blob"},
    ):
        signed_body = {
            "model": MODEL,
            "messages": [
                {"role": "assistant", "content": [signed_block]},
                {"role": "user", "content": "next"},
            ],
        }
        d_oai_only = gate.evaluate(
            signed_body,
            model_id=MODEL,
            enabled_adapters=[oai],
            eligible_adapters=[oai],
        )
        assert d_oai_only.refusal is None
        assert not d_oai_only.requirements.requires_native
        assert "thinking_signature" in d_oai_only.requirements.soft_hints
        assert d_oai_only.endpoint_scope is None

        d_mixed = gate.evaluate(
            signed_body,
            model_id=MODEL,
            enabled_adapters=[oai, native],
            eligible_adapters=[oai, native],
        )
        assert d_mixed.refusal is None
        assert "thinking_signature" in d_mixed.requirements.soft_hints
        assert d_mixed.endpoint_scope is None

        d_mixed_native_open = gate.evaluate(
            signed_body,
            model_id=MODEL,
            enabled_adapters=[oai, native],
            eligible_adapters=[oai],
        )
        assert d_mixed_native_open.refusal is None
        assert d_mixed_native_open.endpoint_scope is None

        d_stripped = gate.evaluate(
            signed_body,
            model_id=MODEL,
            enabled_adapters=[oai, native],
            eligible_adapters=[oai, native],
            foreign_thinking_stripped=True,
        )
        assert d_stripped.refusal is None
        assert "thinking_signature" not in d_stripped.requirements.soft_hints
        assert d_stripped.endpoint_scope is None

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


# ---------------------------------------------------------------------------
# 7. Audit regression checks: native SSE framing/errors, heterogeneous effort,
#    structured-output translation, top-level reasoning_effort, and alias_input
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pool", "scope", "error_code", "message"),
    [
        (("vision", "native"), {"native"}, None, None),
        (("vision",), set(), "invalid_request", "cannot read a document from a PDF"),
        (("text",), set(), "unsupported_modality", "no enabled route that accepts image input"),
    ],
    ids=["native-sibling", "translated-only", "text-only"],
)
def test_protocol_capability_gate_sends_an_image_from_a_file_to_native_routes_only(
    pool, scope, error_code, message
) -> None:
    stubs = {
        "vision": _CloudStub("vision"),
        "text": _CloudStub("text"),
        "native": _NativeAnthropicStub("native"),
    }
    for name in ("vision", "native"):
        stubs[name].config.input_modalities = ["text", "image"]
    adapters = [stubs[name] for name in pool]
    image = {"type": "image", "source": {"type": "file", "file_id": "file_abc"}}

    decision = ProtocolCapabilityGate().evaluate(
        {"model": MODEL, "messages": [{"role": "user", "content": [image]}]},
        model_id=MODEL,
        enabled_adapters=adapters,
        eligible_adapters=adapters,
    )

    assert decision.endpoint_scope == {endpoint_id_for_adapter(stubs[name]) for name in scope}
    if message is None:
        assert decision.refusal is None
    else:
        assert decision.refusal.status == 400
        assert decision.refusal.error_code == error_code
        assert message in decision.refusal.message


@pytest.mark.parametrize(
    "native_only",
    [
        {"citations": {"enabled": True}},
        {"tools": [{"type": "web_search_20250305", "name": "web_search"}]},
    ],
    ids=["citations", "server-tool"],
)
def test_protocol_capability_gate_names_the_image_first_on_a_text_only_pool(native_only) -> None:
    """Without the native-only feature the image would still be refused."""
    text = _CloudStub("text")
    source = {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}
    image = {"type": "image", "source": source}

    decision = ProtocolCapabilityGate().evaluate(
        {"model": MODEL, "messages": [{"role": "user", "content": [image]}], **native_only},
        model_id=MODEL,
        enabled_adapters=[text],
        eligible_adapters=[text],
    )

    assert decision.requirements.requires_native
    assert decision.refusal.status == 400
    assert decision.refusal.error_code == "unsupported_modality"
    assert "no enabled route that accepts image input" in decision.refusal.message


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
    assert (
        has_non_empty_content(
            b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"[DONE]"}}\n\n'
        )
        is True
    )
    assert (
        has_non_empty_content(
            b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"data: [DONE]\\n\\n"}}\n\n'
        )
        is True
    )
    assert has_non_empty_content(b"data: [DONE]\n\n") is False
    assert has_non_empty_content(b"data:[DONE]\n\n") is False
    assert has_non_empty_content(b"[DONE]") is False
    assert has_non_empty_content(b'data: {"choices":[{"delta":{"content":"[DONE]"}}]}\n\n') is True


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
@pytest.mark.parametrize("native_first", [False, True])
async def test_mixed_pool_output_config_format_translates_to_openai_response_format(
    monkeypatch, stream: bool, native_first: bool
) -> None:
    """output_config.format JSON schema translates into OpenAI response_format on supports_structured_output route."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    oai_so = _CloudStub(
        "oai-so", prompt_price="0.5", completion_price="1.0", supports_structured_output=True
    )
    native_ant = _NativeAnthropicStub("ant-native", prompt_price="10", completion_price="20")

    table = FixedRouter()
    pool = [(oai_so, 1.0), (native_ant, 1.0)]
    table.register_route(MODEL, pool[::-1] if native_first else pool)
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
            # Preflight the entire pool even when the representative is native.
            status, _, raw = await _send_messages(
                client,
                stream=stream,
                extra={
                    "output_config": {
                        "format": {"type": "json_schema", "schema": {"$ref": "#/missing"}}
                    }
                },
            )
            assert status == 400 and "$ref" in raw
            assert oai_so.calls == native_ant.calls == 0
            if native_first:
                return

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

    # The stub replies with plain text. Re-asks must stay in the translated scope.
    assert oai_so.calls == (1 if stream else 3)
    if not stream:
        assert "JSON Schema" in oai_so.captured_chat_calls[1][0][-1]["content"]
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
    from serving.surfaces.messages import preparation as messages_preparation

    monkeypatch.setattr(
        messages_preparation,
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


# ---------------------------------------------------------------------------
# 8. Invariant A: Strict Pre-Reservation Validation BEFORE RouteWise Quota
#    Consumption (0 quota burned on every 400 / missing-pricing refusal)
# ---------------------------------------------------------------------------


async def _seed_quota_pool(rw: Any, *, used: float = 10.0, limit: float = 100.0) -> Any:
    """Warm RouteWise envelope and install a ready provider-backed quota snapshot."""
    for _ in range(5):
        rw.envelope.observe(MODEL, 0.00001)
        rw.envelope.observe(MODEL, 0.01)

    async def _fetch() -> list[ProviderQuotaResult]:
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
                        used=used,
                        limit=limit,
                        unit="requests",
                        reset_at=None,
                    )
                ],
            )
        ]

    rw.quota_snapshots = ProviderQuotaSnapshotStore(fetchers={"chutes": _fetch})
    rw._build_resource_pools()
    await rw.refresh_quota_snapshots_once()
    (quota_pool_id,) = rw.quota_pools.keys()
    return rw.quota_pools[quota_pool_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("case", "extra", "expected_status", "include_native"),
    [
        pytest.param(
            "unbilled_work_refusal",
            {"tools": [{"type": "web_search_20260209", "name": "web_search"}]},
            400,
            True,
            id="unbilled-work",
        ),
        pytest.param(
            "unsupported_reasoning_effort_top_level",
            {"reasoning_effort": "medium"},
            400,
            False,
            id="unsupported-reasoning-effort",
        ),
        pytest.param(
            "unsupported_output_config_effort",
            {"output_config": {"effort": "medium"}},
            400,
            False,
            id="unsupported-output-config-effort",
        ),
        pytest.param(
            "invalid_output_config_format_non_dict",
            {"output_config": {"format": "not-a-schema"}},
            400,
            True,
            id="invalid-output-config-format-str",
        ),
        pytest.param(
            "invalid_output_config_format_bad_schema",
            {"output_config": {"format": {"type": "json_schema", "schema": "not-an-object"}}},
            400,
            True,
            id="invalid-output-config-format-schema",
        ),
        pytest.param(
            "unreadable_pdf_openai_only",
            {
                "messages": [
                    {"role": "user", "content": [_PDF_BLOCK, {"type": "text", "text": "read"}]}
                ]
            },
            400,
            False,
            id="unreadable-pdf-openai-only",
        ),
        pytest.param(
            "missing_source_pricing",
            {},
            503,
            False,
            id="missing-source-pricing",
        ),
        pytest.param(
            "missing_reference_pricing",
            {},
            503,
            False,
            id="missing-reference-pricing",
        ),
    ],
)
async def test_invariant_a_pre_reservation_refusals_never_consume_routewise_quota(
    monkeypatch,
    stream: bool,
    case: str,
    extra: dict[str, Any],
    expected_status: int,
    include_native: bool,
) -> None:
    """Every pre-reservation refusal leaves quota_pool.remaining 100% untouched (0 consumed)."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    quota_oai = _CloudStub(
        "quota-oai",
        quota=True,
        prompt_price="0.5",
        completion_price="1.0",
    )
    quota_oai.config.supported_params = ["max_tokens", "stream", "reasoning_effort"]
    quota_oai.config.reasoning_effort_map = {"low": "low", "high": "high"}
    ref_oai = _CloudStub("ref-oai", prompt_price="5.0", completion_price="10.0")
    ref_oai.config.supported_params = ["max_tokens", "stream", "reasoning_effort"]
    ref_oai.config.reasoning_effort_map = {"low": "low", "high": "high"}

    adapters: list[tuple[Any, float]] = [(quota_oai, 1.0), (ref_oai, 1.0)]
    native_ant: _NativeAnthropicStub | None = None
    if include_native:
        native_ant = _NativeAnthropicStub("ant-native", prompt_price="10", completion_price="20")
        adapters.append((native_ant, 1.0))

    table = FixedRouter()
    table.register_route(MODEL, adapters)
    registry = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table,
    )
    rw = registry.get_router(MODEL)
    qpool = await _seed_quota_pool(rw, used=10.0, limit=100.0)
    assert qpool.remaining == 90

    if case == "missing_source_pricing":
        quota_oai.config.pricing_source = {"provider": "missing"}
    elif case == "missing_reference_pricing":
        ref_oai.config.pricing_source = {"provider": "missing"}

    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    await rw.start()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            status, _body, raw = await _send_messages(client, stream=stream, extra=extra)
            assert status == expected_status, raw
            # ZERO quota consumed on refusal!
            assert qpool.remaining == 90
            assert quota_oai.calls == 0
            assert ref_oai.calls == 0
            if native_ant is not None:
                assert native_ant.calls == 0

            # Clear pricing fault and verify a valid request still reserves & succeeds cleanly.
            quota_oai.config.pricing_source = None
            ref_oai.config.pricing_source = None
            ok_status, ok_body, ok_raw = await _send_messages(client, stream=stream)
            assert ok_status == 200, ok_raw
            assert "quota-oai" in ok_body
            assert qpool.remaining == 89
    finally:
        await logger.stop()
        await rw.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_invariant_a_mapped_effort_exclusion_protects_refusing_quota_sibling(
    monkeypatch, stream: bool
) -> None:
    """A mapped quota sibling refusing requested effort is excluded from scope before RouteWise."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    monkeypatch.setenv("MESSAGES_MIXED_POOL_SELECTION", "routewise")

    refusing_quota = _CloudStub(
        "quota-low-only", quota=True, prompt_price="0.1", completion_price="0.2"
    )
    refusing_quota.config.supported_params = ["max_tokens", "stream", "reasoning_effort"]
    refusing_quota.config.reasoning_effort_map = {"low": "low"}

    accepting_backup = _CloudStub("accepts-high", prompt_price="5.0", completion_price="10.0")
    accepting_backup.config.supported_params = ["max_tokens", "stream", "reasoning_effort"]
    accepting_backup.config.reasoning_effort_map = {"low": "low", "high": "high"}

    table = FixedRouter()
    table.register_route(MODEL, [(refusing_quota, 1.0), (accepting_backup, 1.0)])
    registry = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table,
    )
    rw = registry.get_router(MODEL)
    qpool = await _seed_quota_pool(rw, used=10.0, limit=100.0)
    assert qpool.remaining == 90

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
            assert "accepts-high" in body
    finally:
        await logger.stop()
        await rw.stop()

    assert refusing_quota.calls == 0
    assert accepting_backup.calls == 1
    assert qpool.remaining == 90


# ---------------------------------------------------------------------------
# 9. Invariant B: Side-by-Side Mixed-Pool Selection Comparison
#    ("preserve_order" [DEFAULT] vs "routewise" [opt-in])
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_invariant_b_preserve_order_default_vs_routewise_opt_in_side_by_side(
    monkeypatch, stream: bool
) -> None:
    """Compare default preserve_order vs opt-in routewise on [expensive_native, cheap_oai]."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")

    # (a) Pure cost-selection comparison on [expensive_native(20/40), cheap_oai(0.1/0.2)]:
    #     - Default (unset -> preserve_order): keeps traffic on expensive preferred native.
    #     - Opt-in ("routewise", budget_alpha=0.0): LP solver picks cheap_oai; Tier-3 PDF still
    #       routes to native passthrough verbatim.
    for mode, expected_label in [(None, "pref-native"), ("routewise", "cheap-oai")]:
        if mode is None:
            monkeypatch.delenv("MESSAGES_MIXED_POOL_SELECTION", raising=False)
        else:
            monkeypatch.setenv("MESSAGES_MIXED_POOL_SELECTION", mode)

        expensive_native = _NativeAnthropicStub(
            "pref-native", prompt_price="20.0", completion_price="40.0"
        )
        cheap_oai = _CloudStub("cheap-oai", prompt_price="0.1", completion_price="0.2")
        table = FixedRouter()
        table.register_route(MODEL, [(expensive_native, 1.0), (cheap_oai, 1.0)])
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
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                s1, b1, raw1 = await _send_messages(client, stream=stream)
                assert s1 == 200, raw1
                assert expected_label in b1
                if mode == "routewise":
                    assert cheap_oai.calls == 1 and expensive_native.calls == 0
                    # Native passthrough preserved when native is required (Tier-3 PDF).
                    s_pdf, b_pdf, raw_pdf = await _send_messages(
                        client,
                        stream=stream,
                        extra={
                            "messages": [
                                {
                                    "role": "user",
                                    "content": [_PDF_BLOCK, {"type": "text", "text": "r"}],
                                }
                            ]
                        },
                    )
                    assert s_pdf == 200, raw_pdf
                    assert "pref-native" in b_pdf
                    assert expensive_native.calls == 1
                else:
                    assert expensive_native.calls == 1 and cheap_oai.calls == 0
        finally:
            await logger.stop()
            await rw.stop()

    # (b) Concurrency cap enforcement under contention:
    #     - Default preserve_order on [expensive_native(c=1), cheap_oai]: enforces peak==1,
    #       held==1, end==0, spills overflow to cheap_oai without recording health failures.
    #     - Opt-in routewise on [expensive_native(on_demand), cheap_oai(c=1)]: LP picks cheap_oai,
    #       enforces peak==1, held==1, end==0, spills overflow to native passthrough.
    for mode in (None, "routewise"):
        if mode is None:
            monkeypatch.delenv("MESSAGES_MIXED_POOL_SELECTION", raising=False)
            expensive_native = _NativeAnthropicStub(
                "pref-native", limited=True, prompt_price="20.0", completion_price="40.0"
            )
            cheap_oai = _CloudStub("cheap-oai", prompt_price="0.1", completion_price="0.2")
            primary: Any = expensive_native
            backup_label = "cheap-oai"
            primary_label = "pref-native"
        else:
            monkeypatch.setenv("MESSAGES_MIXED_POOL_SELECTION", mode)
            expensive_native = _NativeAnthropicStub(
                "pref-native", prompt_price="20.0", completion_price="40.0"
            )
            cheap_oai = _CloudStub(
                "cheap-oai", limited=True, prompt_price="0.1", completion_price="0.2"
            )
            primary = cheap_oai
            backup_label = "pref-native"
            primary_label = "cheap-oai"

        table = FixedRouter()
        table.register_route(MODEL, [(expensive_native, 1.0), (cheap_oai, 1.0)])
        registry = ModelRouterRegistry(
            {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
            shared_fixed_router=table,
        )
        rw = registry.get_router(MODEL)
        (pool_id,) = rw.concurrency_pools.keys()
        pool = rw._resolve_concurrency_pool(pool_id)
        assert pool is not None and pool.limit == 1
        primary_ep = endpoint_id_for_adapter(primary)

        app, logger, _tracker = _build_messages_app(
            table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
        )
        app.state.services.routing_reconciler.seed_from_services()
        await rw.start()

        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                primary.block = True
                t1 = asyncio.create_task(_send_messages(client, stream=stream))
                try:
                    await asyncio.wait_for(primary.first.wait(), 3)
                    held = pool.active
                    s_overflow, b_overflow, raw_overflow = await asyncio.wait_for(
                        _send_messages(client, stream=stream), 3
                    )
                    assert s_overflow == 200, raw_overflow
                finally:
                    primary.release.set()
                    s_held, b_held, raw_held = await t1
                    assert s_held == 200, raw_held

                assert held == 1
                assert primary.peak == 1
                assert pool.active == 0
                assert primary_label in b_held
                assert backup_label in b_overflow
                # Pre-I/O concurrency cap spill must NEVER charge endpoint health.
                snap = rw._health_registry.snapshot().get(primary_ep) or {}
                assert snap.get("consecutive_failures", 0) == 0
        finally:
            await logger.stop()
            await rw.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_invariant_b_preserve_order_enforces_quota_spills_and_stops_on_upstream_error(
    monkeypatch, stream: bool
) -> None:
    """preserve_order enforces quota exhaustion spill, role tier preference, and stops on 500."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    monkeypatch.delenv("MESSAGES_MIXED_POOL_SELECTION", raising=False)

    # Part 1: Quota exhaustion (1 remaining) -> 1st hits preferred native, 2nd spills to backup.
    quota_native = _NativeAnthropicStub(
        "quota-native", quota=True, prompt_price="20.0", completion_price="40.0"
    )
    cheap_backup = _CloudStub("cheap-backup", prompt_price="0.1", completion_price="0.2")
    table = FixedRouter()
    table.register_route(MODEL, [(quota_native, 1.0), (cheap_backup, 1.0)])
    registry = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table,
    )
    rw = registry.get_router(MODEL)
    qpool = await _seed_quota_pool(rw, used=99.0, limit=100.0)
    assert qpool.remaining == 1

    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    await rw.start()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            s1, b1, raw1 = await _send_messages(client, stream=stream)
            assert s1 == 200, raw1
            assert "quota-native" in b1
            assert qpool.remaining == 0

            # Second call: quota exhausted -> TargetUnavailableError -> advances to cheap_backup!
            s2, b2, raw2 = await _send_messages(client, stream=stream)
            assert s2 == 200, raw2
            assert "cheap-backup" in b2
            assert qpool.remaining == 0
    finally:
        await logger.stop()
        await rw.stop()

    assert quota_native.calls == 1
    assert cheap_backup.calls == 1

    # Part 2: Upstream attempt failure (500) on preferred native STOPS (no fallback to backup).
    failing_native = _NativeAnthropicStub(
        "fail-native", prompt_price="20.0", completion_price="40.0", fail_status=500
    )
    untouched_backup = _CloudStub("untouched-backup", prompt_price="0.1", completion_price="0.2")
    table2 = FixedRouter()
    table2.register_route(MODEL, [(failing_native, 1.0), (untouched_backup, 1.0)])
    registry2 = ModelRouterRegistry(
        {
            MODEL: {
                "router": "routewise",
                "router_params": {"budget_alpha": 0.0, "fallback_mode": "policy"},
            }
        },
        shared_fixed_router=table2,
    )
    rw2 = registry2.get_router(MODEL)
    app2, logger2, _tracker2 = _build_messages_app(
        table=table2, registry=registry2, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app2.state.services.routing_reconciler.seed_from_services()
    await rw2.start()

    try:
        async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as client:
            s_err, body_err, _raw_err = await _send_messages(client, stream=stream)
            if stream:
                assert "api_error" in body_err
            else:
                assert s_err == 500
    finally:
        await logger2.stop()
        await rw2.stop()

    assert failing_native.calls == 1
    assert untouched_backup.calls == 0

    # Part 3: _pick_adapter_for_role key-tier preference reorders ahead of declaration order.
    admin_only_native = _NativeAnthropicStub(
        "admin-only-native",
        prompt_price="20.0",
        completion_price="40.0",
        allowed_roles={"admin"},
    )
    internal_native = _NativeAnthropicStub(
        "internal-native",
        prompt_price="15.0",
        completion_price="30.0",
        allowed_roles={"internal", "admin"},
    )
    table3 = FixedRouter()
    table3.register_route(MODEL, [(admin_only_native, 1.0), (internal_native, 1.0)])
    registry3 = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table3,
    )
    rw3 = registry3.get_router(MODEL)
    app3, logger3, _tracker3 = _build_messages_app(
        table=table3, registry=registry3, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app3.state.services.routing_reconciler.seed_from_services()
    await rw3.start()

    try:
        async with AsyncClient(transport=ASGITransport(app=app3), base_url="http://test") as client:
            # Test auth role is "internal": internal_native must be preferred over admin_only_native.
            s_tier, b_tier, raw_tier = await _send_messages(client, stream=stream)
            assert s_tier == 200, raw_tier
            assert "internal-native" in b_tier
    finally:
        await logger3.stop()
        await rw3.stop()

    assert admin_only_native.calls == 0
    assert internal_native.calls == 1


# ---------------------------------------------------------------------------
# 10. PR #2595 review regressions: Nimbus structured-output admission,
#     historical signed thinking compatibility, circuit-invariant effort domain,
#     unary failed-attempt sink merge, and sanitized prefill warm-path sizing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("fits", [False, True])
async def test_nimbus_rechecks_enlarged_schema_retry(monkeypatch, fits: bool) -> None:
    """Re-ask only if the larger prompt fits, with fresh admission terms."""
    from serving.utils import context as req_ctx

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    local = _ObservedLocal()
    local.config.supports_structured_output = True
    local.config.admission_json_formats = True
    local.config.context_length = 8192 if fits else 2048
    local.config.max_input_length = 8192 if fits else 2048
    local.config.max_output_length = 128
    terms = []

    async def respond(messages, **params):
        terms.append(req_ctx.get()[req_ctx.UPSTREAM_ADMISSION])
        return local.format_response(
            content="wrong" if len(terms) == 1 else "{}",
            model=MODEL,
            usage=UsageInfo(prompt_tokens=20, completion_tokens=1, total_tokens=21),
        )

    monkeypatch.setattr(local, "chat_completion", respond)
    cloud = _CloudStub("cloud-so", supports_structured_output=True)
    table = FixedRouter()
    table.register_route(MODEL, [(local, 1.0), (cloud, 1.0)])
    registry = ModelRouterRegistry(
        {
            MODEL: {
                "router": "nimbus",
                "router_params": {
                    "cloud_ttft": {"fixed_ms": 400, "per_input_token_ms": 0.1},
                },
            }
        },
        shared_fixed_router=table,
    )
    nimbus = registry.get_router(MODEL)
    app, logger, _ = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    await nimbus.start()
    fmt = {"type": "json_schema", "schema": {"type": "object", "description": "abc " * 1400}}
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            status, body, raw = await _send_messages(
                client, stream=False, extra={"output_config": {"format": fmt}}
            )
            assert status == 200, raw
            assert body == ("{}" if fits else "wrong")
    finally:
        await logger.stop()
        await nimbus.stop()
    assert cloud.calls == 0
    assert len(terms) == (2 if fits else 1)
    if fits:
        assert terms[1].prompt_tokens > terms[0].prompt_tokens
        assert terms[1].remote_ttft_ms > terms[0].remote_ttft_ms


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["format_unsupported", "oversize_schema", "local_prefill"])
@pytest.mark.parametrize("stream", [False, True])
async def test_nimbus_structured_output_admission_checks_json_formats_and_schema_budget(
    monkeypatch, case: str, stream: bool
) -> None:
    """Nimbus surface_plan must see translated response_format and schema token count."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    local = _ObservedLocal()
    local.config.supports_structured_output = True
    local.config.admission_json_formats = case != "format_unsupported"
    if case == "oversize_schema":
        local.config.context_length = 2048
        local.config.max_input_length = 1024
    cloud = _CloudStub("cloud-so", supports_structured_output=True)

    table = FixedRouter()
    table.register_route(MODEL, [(local, 1.0), (cloud, 1.0)])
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

    from routing.prefill_load import PrefillLoadTracker

    prefill = []
    acquire = PrefillLoadTracker.acquire

    def track_load(tracker, endpoint_id, tokens, **kwargs):
        if endpoint_id == local.config.endpoint_id:
            prefill.append(tokens)
        return acquire(tracker, endpoint_id, tokens, **kwargs)

    monkeypatch.setattr(PrefillLoadTracker, "acquire", track_load)
    schema = {
        "type": "object",
        "properties": {
            "ok": {
                "type": "boolean",
                "description": "example " * (4000 if case == "oversize_schema" else 1),
            }
        },
    }
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            status, body, raw = await _send_messages(
                client,
                stream=stream,
                extra={"output_config": {"format": {"type": "json_schema", "schema": schema}}},
            )
            assert status == 200, raw
            assert "cloud-so" in body
    finally:
        await logger.stop()
        await nimbus.stop()

    if case == "local_prefill":
        # The local test engine declines at cutoff, after reserving prefill.
        assert local.calls == 1
        assert prefill == [
            anthropic_messages.estimate_prefill_tokens(
                [{"role": "user", "content": "hello"}],
                response_format=cloud.captured_chat_calls[0][1]["response_format"],
            )
        ]
    else:
        assert local.calls == 0
        assert not prefill
    assert cloud.calls == (1 if stream else 3)
    assert cloud.captured_chat_calls[0][1].get("response_format", {}).get("type") == "json_schema"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["nimbus", "routewise"])
@pytest.mark.parametrize("stream", [False, True])
async def test_pure_openai_signed_thinking_succeeds_and_mixed_pool_prefers_native(
    monkeypatch, mode: str, stream: bool
) -> None:
    """Historical signed thinking returns 200 on pure-OpenAI pools and prefers native in mixed pools."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    signed_extra = {
        "messages": [
            {"role": "user", "content": "hello"},
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "prior", "signature": "synthetic-signature"},
                    {"type": "text", "text": "hi"},
                ],
            },
            {"role": "user", "content": "next"},
        ]
    }

    # Part 1: Pure-OpenAI pool succeeds (200 OK) without pre-dispatch 400.
    cloud = _CloudStub("oai-cloud", prompt_price="0.5", completion_price="1.0")
    members: list[tuple[Any, float]] = [(cloud, 1.0)]
    routing_params: dict[str, Any] = {"budget_alpha": 0.0}
    local: _ObservedLocal | None = None
    if mode == "nimbus":
        local = _ObservedLocal()
        members.insert(0, (local, 1.0))
        routing_params = {
            "cloud_ttft": {"fixed_ms": 400, "per_input_token_ms": 0.1},
            "routewise": routing_params,
        }
    table = FixedRouter()
    table.register_route(MODEL, members)
    registry = ModelRouterRegistry(
        {MODEL: {"router": mode, "router_params": routing_params}},
        shared_fixed_router=table,
    )
    router = registry.get_router(MODEL)
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    await router.start()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            status, _body, raw = await _send_messages(client, stream=stream, extra=signed_extra)
            assert status == 200, raw
    finally:
        await logger.stop()
        await router.stop()

    if local is not None:
        assert local.calls == 1
        assert cloud.calls == 1
    else:
        assert cloud.calls == 1

    # Part 2: Mixed pool prefers native Anthropic route when eligible.
    oai = _CloudStub("oai-first", prompt_price="0.1", completion_price="0.2")
    native = _NativeAnthropicStub("ant-second", prompt_price="10.0", completion_price="20.0")
    table_mixed = FixedRouter()
    table_mixed.register_route(MODEL, [(oai, 1.0), (native, 1.0)])
    registry_mixed = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table_mixed,
    )
    rw_mixed = registry_mixed.get_router(MODEL)
    app_m, logger_m, _tracker_m = _build_messages_app(
        table=table_mixed, registry=registry_mixed, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app_m.state.services.routing_reconciler.seed_from_services()
    await rw_mixed.start()
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app_m), base_url="http://test"
        ) as client:
            status_m, body_m, raw_m = await _send_messages(
                client, stream=stream, extra=signed_extra
            )
            assert status_m == 200, raw_m
            assert "ant-second" in body_m
    finally:
        await logger_m.stop()
        await rw_mixed.stop()

    assert oai.calls == 0
    assert native.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["legacy_pair", "mapped_plus_legacy"])
@pytest.mark.parametrize("other_open", [False, True])
@pytest.mark.parametrize("stream", [False, True])
async def test_routewise_reasoning_effort_domain_is_circuit_invariant(
    monkeypatch, variant: str, other_open: bool, stream: bool
) -> None:
    """Tripping a sibling route's circuit must not alter the declared OpenAI effort domain."""
    from serving.adapters.openai_compat import OpenAICompatAdapter

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")

    class _StrictEffortStub(_CloudStub):
        def __init__(self, label: str, **kwargs: Any) -> None:
            super().__init__(label, **kwargs)
            self.seen_effort: Any = "never attempted"

        async def chat_completion(self, messages: Any, **params: Any) -> dict[str, Any]:
            self.seen_effort = params.get("reasoning_effort")
            OpenAICompatAdapter._resolve_effort(self, params)
            return await super().chat_completion(messages, **params)

        async def stream_chat_completion(self, messages: Any, **params: Any):
            self.seen_effort = params.get("reasoning_effort")
            OpenAICompatAdapter._resolve_effort(self, params)
            async for item in super().stream_chat_completion(messages, **params):
                yield item

    first = _StrictEffortStub("cheap-high", prompt_price="0.1", completion_price="0.2")
    other = _CloudStub("legacy-low", prompt_price="10", completion_price="20")
    if variant == "legacy_pair":
        first.config.reasoning_efforts = ["high"]
        other.config.reasoning_efforts = ["low"]
    else:
        first.config.reasoning_effort_map = {"low": "low"}
        other.config.reasoning_efforts = ["high"]
    for cand in (first, other):
        cand.forwards_reasoning_effort = OpenAICompatAdapter.forwards_reasoning_effort
        cand.config.supported_params = ["max_tokens", "stream", "reasoning_effort"]

    table = FixedRouter()
    table.register_route(MODEL, [(first, 1.0), (other, 1.0)])
    if other_open:
        other_ep = endpoint_id_for_adapter(other)
        table.endpoint_health_registry.ensure(other_ep)
        for _ in range(10):
            table.endpoint_health_registry.record_failure(other_ep, reason="test_trip")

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
            status, _body, raw = await _send_messages(
                client, stream=stream, extra={"output_config": {"effort": "xhigh"}}
            )
            assert status == 200, raw
    finally:
        await logger.stop()
        await rw.stop()

    assert first.calls == 1
    assert other.calls == 0
    assert first.seen_effort is None


@pytest.mark.asyncio
async def test_routed_messages_unary_error_merges_attempt_sink_and_sanitizes_prefill(
    monkeypatch,
) -> None:
    """Unary errors merge per-attempt sink metadata and dispatcher prefill uses sanitized body."""
    from serving.adapters.anthropic_translator import (
        ATTEMPT_START_SINK_KEY,
        INPUT_SEED_SINK_KEY,
        ROUTING_SINK_KEY,
    )

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")

    # Part 1: Unary failed-attempt merges attempt_sink before applying exc._routing.
    failing_native = _NativeAnthropicStub("err-sink-native", prompt_price="1", completion_price="2")
    failing_ep = endpoint_id_for_adapter(failing_native)

    async def _fail_after_sink(body, *, request_id, usage_sink=None, extra_headers=None):
        del body, request_id, extra_headers
        if usage_sink is not None:
            usage_sink[ATTEMPT_START_SINK_KEY] = 1234.5
            usage_sink[INPUT_SEED_SINK_KEY] = 42
            usage_sink[ROUTING_SINK_KEY] = {
                "endpoint_id": failing_ep,
                "provider": failing_native.config.provider,
            }
        raise RuntimeError("upstream boom")

    monkeypatch.setattr(failing_native, "messages", _fail_after_sink)

    table = FixedRouter()
    table.register_route(MODEL, [(failing_native, 1.0)])
    registry = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table,
    )
    rw = registry.get_router(MODEL)
    await rw.start()
    try:
        dispatcher = anthropic_messages._RoutedMessagesDispatcher(
            router=rw,
            canonical=MODEL,
            representative_adapter=failing_native,
            modalities=frozenset(),
        )
        sink: dict[str, Any] = {}
        with pytest.raises(RuntimeError, match="upstream boom"):
            await dispatcher.messages(
                {"model": MODEL, "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]},
                request_id="req-unary-sink",
                usage_sink=sink,
            )
    finally:
        await rw.stop()

    assert sink.get(ATTEMPT_START_SINK_KEY) == 1234.5
    assert sink.get(INPUT_SEED_SINK_KEY) == 42
    assert sink.get(ROUTING_SINK_KEY, {}).get("endpoint_id") == failing_ep

    # Part 2: Priority-scheduled OpenAI RouteWise route sizes sanitized prefill inputs
    # (cache_control stripped) so warm-path prefix cache anchors match subsequent turns.
    prio_oai = _CloudStub("prio-oai", prompt_price="0.5", completion_price="1.0")
    prio_oai.config.priority_scheduling = True
    table2 = FixedRouter()
    table2.register_route(MODEL, [(prio_oai, 1.0)])
    registry2 = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table2,
    )
    rw2 = registry2.get_router(MODEL)
    from serving.surfaces.messages import preparation as messages_preparation

    captured_prefill: list[Any] = []
    orig_prefill_inputs = messages_preparation.prefill_inputs

    def _spy_prefill_inputs(b: dict[str, Any]):
        msgs, tools = orig_prefill_inputs(b)
        captured_prefill.append((msgs, tools))
        return msgs, tools

    monkeypatch.setattr(messages_preparation, "prefill_inputs", _spy_prefill_inputs)

    app2, logger2, _tracker2 = _build_messages_app(
        table=table2, registry=registry2, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app2.state.services.routing_reconciler.seed_from_services()
    await rw2.start()
    try:
        async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as client:
            status, _body, raw = await _send_messages(
                client,
                stream=False,
                extra={
                    "system": [
                        {"type": "text", "text": "sys", "cache_control": {"type": "ephemeral"}}
                    ],
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "text",
                                    "text": "hello",
                                    "cache_control": {"type": "ephemeral"},
                                }
                            ],
                        }
                    ],
                },
            )
            assert status == 200, raw
    finally:
        await logger2.stop()
        await rw2.stop()

    assert captured_prefill, "expected prefill_inputs to be called for RouteWise OpenAI route"
    last_msgs, _last_tools = captured_prefill[-1]
    user_msgs = [m for m in last_msgs if m.get("role") != "system"]
    assert user_msgs and "cache_control" not in json.dumps(user_msgs)


# ---------------------------------------------------------------------------
# 11. PR #2595 Round-2 regressions: mixed-pool signed thinking quota spillover,
#     native cloud context_length window in Nimbus surface_plan, and top-level
#     non-standard response_format admission/window checks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("selection_mode", ["preserve_order", "routewise"])
@pytest.mark.parametrize("stream", [False, True])
async def test_mixed_pool_signed_thinking_spills_to_openai_when_native_quota_exhausted(
    monkeypatch, selection_mode: str, stream: bool
) -> None:
    """Signed thinking prefers native first, then spills to OpenAI when native quota is spent."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    monkeypatch.setenv("MESSAGES_MIXED_POOL_SELECTION", selection_mode)

    def _history(signed: bool) -> dict[str, Any]:
        block: dict[str, Any] = {"type": "thinking", "thinking": "prior"}
        if signed:
            block["signature"] = "synthetic-signature"
        return {
            "messages": [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": [block, {"type": "text", "text": "answer"}]},
                {"role": "user", "content": "next"},
            ]
        }

    native = _NativeAnthropicStub(
        "quota-native", quota=True, prompt_price="20.0", completion_price="40.0"
    )
    oai = _CloudStub("cheap-backup", prompt_price="0.1", completion_price="0.2")
    table = FixedRouter()
    # Register OpenAI BEFORE native too? Test native-first (matching mixed.py)
    # where native has quota=1: req 1 uses native, req 2 spills to cheap-backup!
    table.register_route(MODEL, [(native, 1.0), (oai, 1.0)])
    registry = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table,
    )
    rw = registry.get_router(MODEL)
    q_pool = await _seed_quota_pool(rw, used=99.0, limit=100.0)
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    await rw.start()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1st signed request: prefers native and consumes its last quota slot.
            s1, b1, r1 = await _send_messages(client, stream=stream, extra=_history(True))
            assert s1 == 200 and "quota-native" in b1, r1
            assert native.calls == 1 and oai.calls == 0
            assert q_pool.remaining == 0.0

            # 2nd signed request: native quota exhausted -> spills to OpenAI backup (no 503/error).
            s2, b2, r2 = await _send_messages(client, stream=stream, extra=_history(True))
            assert s2 == 200 and "cheap-backup" in b2 and "error" not in r2, r2
            assert native.calls == 1 and oai.calls == 1

            # 3rd unsigned request: also succeeds on OpenAI backup.
            s3, b3, r3 = await _send_messages(client, stream=stream, extra=_history(False))
            assert s3 == 200 and "cheap-backup" in b3 and "error" not in r3, r3
            assert native.calls == 1 and oai.calls == 2
    finally:
        await logger.stop()
        await rw.stop()

    # Upstream HTTP failure on native must NEVER retry OpenAI backup in either mode.
    failing_native = _NativeAnthropicStub(
        "err-native", prompt_price="20.0", completion_price="40.0", fail_status=500
    )
    untouched_oai = _CloudStub("untouched-oai", prompt_price="0.1", completion_price="0.2")
    table2 = FixedRouter()
    table2.register_route(MODEL, [(untouched_oai, 1.0), (failing_native, 1.0)])
    registry2 = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table2,
    )
    rw2 = registry2.get_router(MODEL)
    app2, logger2, _tracker2 = _build_messages_app(
        table=table2, registry=registry2, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app2.state.services.routing_reconciler.seed_from_services()
    await rw2.start()
    try:
        async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as client:
            s_err, b_err, _r_err = await _send_messages(client, stream=stream, extra=_history(True))
            if stream:
                assert "api_error" in b_err
            else:
                assert s_err == 500
    finally:
        await logger2.stop()
        await rw2.stop()

    assert failing_native.calls == 1
    assert untouched_oai.calls == 0


@pytest.mark.asyncio
async def test_nimbus_surface_plan_honors_native_cloud_context_length_window(
    monkeypatch,
) -> None:
    """When native_tokens <= context_length < translated_openai_tokens, native cloud still serves 200."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    native = _NativeAnthropicStub("native-only")
    native.config.context_length = 2048
    native.config.max_output_length = 256
    local = _ObservedLocal()

    table = FixedRouter()
    table.register_route(MODEL, [(local, 1.0), (native, 1.0)])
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

    target_extra: dict[str, Any] | None = None
    for n in range(990, 1020):
        fmt = {
            "type": "json_schema",
            "schema": {
                "type": "object",
                "properties": {"ok": {"type": "boolean", "description": "example " * n}},
            },
        }
        cand_extra = {"output_config": {"format": fmt}}
        oai_fmt = anthropic_messages._openai_response_format_from_output_config(cand_extra)
        msgs = [{"role": "user", "content": "hello"}]
        ns = anthropic_messages.estimate_prefill_tokens(msgs, response_format=fmt)
        os_tok = anthropic_messages.estimate_prefill_tokens(msgs, response_format=oai_fmt)
        if ns <= 2048 < os_tok:
            target_extra = cand_extra
            break
    assert target_extra is not None, "expected schema size between native and OpenAI estimates"

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for expected_calls, stream in ((1, False), (2, True)):
                status, body, raw = await _send_messages(client, stream=stream, extra=target_extra)
                assert status == 200, raw
                assert "native-only" in body
                assert native.calls == expected_calls
                assert local.calls == 0
    finally:
        await logger.stop()
        await nimbus.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["format_unsupported", "oversize_schema"])
@pytest.mark.parametrize("stream", [False, True])
async def test_nimbus_respects_top_level_response_format_for_admission_and_window(
    monkeypatch, case: str, stream: bool
) -> None:
    """Top-level response_format must be counted and gated by Nimbus surface_plan."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    local = _ObservedLocal()
    local.config.supports_structured_output = True
    local.config.admission_json_formats = case == "oversize_schema"
    if case == "oversize_schema":
        local.config.context_length = 2048
        local.config.max_input_length = 1024
    cloud = _CloudStub("cloud-top-rf", supports_structured_output=True)

    table = FixedRouter()
    table.register_route(MODEL, [(local, 1.0), (cloud, 1.0)])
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

    schema = {
        "type": "object",
        "properties": {
            "ok": {
                "type": "boolean",
                "description": "example " * (4000 if case == "oversize_schema" else 1),
            }
        },
    }
    top_rf = {
        "type": "json_schema",
        "json_schema": {"name": "response", "strict": True, "schema": schema},
    }
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            status, body, raw = await _send_messages(
                client, stream=stream, extra={"response_format": top_rf}
            )
            assert status == 200, raw
            assert "cloud-top-rf" in body
    finally:
        await logger.stop()
        await nimbus.stop()

    assert local.calls == 0
    assert cloud.calls == 1
    assert cloud.captured_chat_calls[0][1].get("response_format") == top_rf


# ---------------------------------------------------------------------------
# 12. PR #2595 Round-3 regressions: CanonicalEndpointIds collision safety,
#     native SSE error / premature-EOF health feedback (Fixed/RouteWise/Nimbus/
#     Hedged/Committed/Empty-Text-OK), and Auto SSE error model concealment
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("selection_mode", ["preserve_order", "routewise"])
@pytest.mark.parametrize("stream", [False, True])
async def test_colliding_custom_endpoint_id_never_expands_to_provider_label(
    monkeypatch, selection_mode: str, stream: bool
) -> None:
    """A custom endpoint_id equal to an OpenAI provider label must stay CanonicalEndpointIds."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    monkeypatch.setenv("MESSAGES_MIXED_POOL_SELECTION", selection_mode)

    # Part 1: PDF & signed thinking with colliding endpoint_id == "chutes" must
    # route strictly to native without burning the OpenAI sibling's quota.
    native = _NativeAnthropicStub("native", prompt_price="20.0", completion_price="40.0")
    native.config.endpoint_id = "chutes"
    oai = _CloudStub("chutes", quota=True, prompt_price="0.1", completion_price="0.2")

    table = FixedRouter()
    table.register_route(MODEL, [(native, 1.0), (oai, 1.0)])
    registry = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table,
    )
    rw = registry.get_router(MODEL)
    q_pool = await _seed_quota_pool(rw, used=10.0, limit=100.0)
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    await rw.start()

    pdf_extra = {
        "messages": [{"role": "user", "content": [_PDF_BLOCK, {"type": "text", "text": "read"}]}]
    }
    signed_extra = {
        "messages": [
            {"role": "user", "content": "hello"},
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "hello", "signature": "synthetic"},
                    {"type": "text", "text": "answer"},
                ],
            },
            {"role": "user", "content": "next"},
        ]
    }
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for extra in (pdf_extra, signed_extra):
                pre_native = native.calls
                pre_quota = q_pool.remaining
                status, _body, raw = await _send_messages(client, stream=stream, extra=extra)
                assert status == 200, raw
                assert native.calls == pre_native + 1
                assert oai.calls == 0
                assert q_pool.remaining == pre_quota
    finally:
        await logger.stop()
        await rw.stop()

    # Part 2: Nimbus with colliding endpoint_id == "cheap" where only native fits schema window.
    local = _ObservedLocal()
    native_n = _NativeAnthropicStub("native", prompt_price="20.0", completion_price="40.0")
    native_n.config.endpoint_id = "cheap"
    oai_n = _CloudStub(
        "cheap", prompt_price="0.1", completion_price="0.2", supports_structured_output=True
    )
    oai_n.config.context_length = 2048
    table_n = FixedRouter()
    table_n.register_route(MODEL, [(local, 1.0), (native_n, 1.0), (oai_n, 1.0)])
    registry_n = ModelRouterRegistry(
        {
            MODEL: {
                "router": "nimbus",
                "router_params": {
                    "cloud_ttft": {"fixed_ms": 400, "per_input_token_ms": 0.1},
                    "routewise": {"budget_alpha": 0.0},
                },
            }
        },
        shared_fixed_router=table_n,
    )
    nimbus = registry_n.get_router(MODEL)
    app_n, logger_n, _tracker_n = _build_messages_app(
        table=table_n, registry=registry_n, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app_n.state.services.routing_reconciler.seed_from_services()
    await nimbus.start()

    big_schema = {
        "type": "json_schema",
        "schema": {
            "type": "object",
            "properties": {"ok": {"type": "boolean", "description": "example " * 4000}},
        },
    }
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app_n), base_url="http://test"
        ) as client:
            status, _body, raw = await _send_messages(
                client, stream=stream, extra={"output_config": {"format": big_schema}}
            )
            assert status == 200, raw
            assert native_n.calls == 1
            assert oai_n.calls == 0
            assert local.calls == 0
    finally:
        await logger_n.stop()
        await nimbus.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "router_params"),
    [
        ("fixed", {}),
        ("routewise", {"budget_alpha": 0.0}),
        ("routewise", {"budget_alpha": 0.0, "latency_hedge_mode": "probability_target"}),
        (
            "nimbus",
            {"cloud_ttft": {"fixed_ms": 400, "per_input_token_ms": 0.1}},
        ),
        (
            "nimbus",
            {
                "cloud_ttft": {"fixed_ms": 400, "per_input_token_ms": 0.1},
                "routewise": {"budget_alpha": 0.0},
            },
        ),
        (
            "nimbus",
            {
                "cloud_ttft": {"fixed_ms": 400, "per_input_token_ms": 0.1},
                "routewise": {"budget_alpha": 0.0, "latency_hedge_mode": "probability_target"},
            },
        ),
    ],
)
@pytest.mark.parametrize("case", ["event", "eof", "raise", "empty_ok"])
async def test_native_sse_error_and_incomplete_eof_record_health_failures(
    monkeypatch, mode: str, router_params: dict[str, Any], case: str
) -> None:
    """Native SSE error/EOF/raise must record 1 failure & 0 successes; empty-text completion succeeds."""
    from unittest.mock import patch

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    ant = _NativeAnthropicStub("ant")

    async def _native(body, **kw):
        del body, kw
        yield (
            b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_1","type":"message","role":"assistant","model":"glm-5.3-flash","content":[],"usage":{"input_tokens":4,"output_tokens":0}}}\n\n'
        )
        if case == "event":
            yield (
                b'event: error\ndata: {"type":"error","error":{"type":"api_error","message":"internal error"}}\n\n'
            )
        elif case == "raise":
            raise RuntimeError("upstream failure")
        elif case == "empty_ok":
            yield (
                b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":0}}\n\n'
                b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
            )

    ant.stream_messages = _native
    table = FixedRouter()
    members: list[tuple[Any, float]] = [(ant, 1.0)]
    if mode == "nimbus":
        members.insert(0, (_ObservedLocal(), 1.0))
    table.register_route(MODEL, members)
    registry = ModelRouterRegistry(
        {MODEL: {"router": mode, "router_params": router_params}},
        shared_fixed_router=table,
    )
    router = registry.get_router(MODEL)
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    if mode != "fixed":
        await router.start()
    health = table.endpoint_health_registry
    ep = endpoint_id_for_adapter(ant)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch.object(
                    type(health),
                    "record_failure",
                    autospec=True,
                    side_effect=type(health).record_failure,
                ) as fail_spy,
                patch.object(
                    type(health),
                    "record_success",
                    autospec=True,
                    side_effect=type(health).record_success,
                ) as ok_spy,
                patch.object(messages_settlement, "_schedule_log_store_task") as log_spy,
            ):
                status, _body, raw = await _send_messages(client, stream=True)
                assert status == 200
                failures = sum(c.args[1] == ep for c in fail_spy.call_args_list)
                successes = sum(c.args[1] == ep for c in ok_spy.call_args_list)
                log_status = log_spy.call_args.kwargs.get("status_code")
                charge = log_spy.call_args.kwargs.get("charge")
                if case == "empty_ok":
                    assert raw.count("event: error") == 0
                    assert failures == 0
                    assert log_status == 200
                    assert charge is True
                else:
                    assert raw.count("event: error") == 1
                    assert failures == 1
                    assert successes == 0
                    assert log_status in (500, 502)
                    assert charge is False
    finally:
        await logger.stop()
        if mode != "fixed":
            await router.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["routewise", "nimbus"])
@pytest.mark.parametrize("case", ["event", "eof", "raise", "ok"])
async def test_native_committed_stream_never_splices_and_records_post_content_failure(
    monkeypatch, mode: str, case: str
) -> None:
    """After visible content commits, errors/EOF record 1 failure, 1 error event, and no splice."""
    from unittest.mock import patch

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    ant = _NativeAnthropicStub("ant")

    async def _native(body, **kw):
        del body, kw
        yield (
            b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_1","type":"message","role":"assistant","model":"glm-5.3-flash","content":[],"usage":{"input_tokens":4,"output_tokens":0}}}\n\n'
        )
        yield (
            b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
        )
        yield (
            b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"confirmed-visible"}}\n\n'
        )
        if case == "ok":
            yield (
                b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
                b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":1}}\n\n'
                b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
            )
        elif case == "event":
            yield (
                b'event: error\ndata: {"type":"error","error":{"type":"api_error","message":"internal error"}}\n\n'
            )
        elif case == "raise":
            raise RuntimeError("upstream failure")

    ant.stream_messages = _native
    table = FixedRouter()
    members: list[tuple[Any, float]] = [(ant, 1.0)]
    cfg: dict[str, Any] = {"budget_alpha": 0.0, "latency_hedge_mode": "probability_target"}
    if mode == "nimbus":
        members.insert(0, (_ObservedLocal(), 1.0))
        cfg = {"cloud_ttft": {"fixed_ms": 400, "per_input_token_ms": 0.1}, "routewise": cfg}
    table.register_route(MODEL, members)
    registry = ModelRouterRegistry(
        {MODEL: {"router": mode, "router_params": cfg}},
        shared_fixed_router=table,
    )
    router = registry.get_router(MODEL)
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    await router.start()
    health = table.endpoint_health_registry
    ep = endpoint_id_for_adapter(ant)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch.object(
                    type(health),
                    "record_failure",
                    autospec=True,
                    side_effect=type(health).record_failure,
                ) as fail_spy,
                patch.object(messages_settlement, "_schedule_log_store_task") as log_spy,
            ):
                status, _body, raw = await _send_messages(client, stream=True)
                assert status == 200
                assert raw.count("confirmed-visible") == 1
                failures = sum(c.args[1] == ep for c in fail_spy.call_args_list)
                log_status = log_spy.call_args.kwargs.get("status_code")
                charge = log_spy.call_args.kwargs.get("charge")
                if case == "ok":
                    assert raw.count("event: error") == 0
                    assert failures == 0
                    assert log_status == 200
                    assert charge is True
                else:
                    assert raw.count("event: error") == 1
                    assert failures == 1
                    assert log_status in (500, 502)
                    assert charge is False
    finally:
        await logger.stop()
        await router.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fixed", "routewise", "nimbus"])
async def test_auto_mode_conceals_served_model_in_native_sse_errors_not_content(
    monkeypatch, mode: str
) -> None:
    """Auto mode hides served model names in message_start and SSE errors without touching deltas."""
    from unittest.mock import patch

    from serving.auto_mode import AnthropicStreamModelRenamer

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")

    # Unit check: renamer conceals message_start & error, leaves content_block_delta untouched.
    renamer = AnthropicStreamModelRenamer("auto-intelligence", served_names=(MODEL,))
    delta_bytes = (
        b"event: content_block_delta\n"
        b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"I am glm-5.3-flash"}}\n\n'
    )
    assert renamer.feed(delta_bytes) == delta_bytes
    err_bytes = (
        b"event: error\n"
        b'data: {"type":"error","error":{"type":"api_error","message":"Model glm-5.3-flash is overloaded"}}\n\n'
    )
    renamed_err = renamer.feed(err_bytes)
    assert b"glm-5.3-flash" not in renamed_err
    assert b"Model auto-intelligence is overloaded" in renamed_err

    # End-to-end across fixed, routewise, and nimbus cloud spill.
    ant = _NativeAnthropicStub("native")

    async def _native(body, **kw):
        del body, kw
        ant.calls += 1
        yield (
            b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_1","type":"message","role":"assistant","model":"glm-5.3-flash","content":[],"usage":{"input_tokens":4,"output_tokens":0}}}\n\n'
        )
        yield (
            b'event: error\ndata: {"type":"error","error":{"type":"api_error","message":"Model glm-5.3-flash is not available"}}\n\n'
        )

    ant.stream_messages = _native
    table = FixedRouter()
    members: list[tuple[Any, float]] = [(ant, 1.0)]
    cfg: dict[str, Any] = {}
    if mode == "nimbus":
        members.insert(0, (_ObservedLocal(), 1.0))
        cfg = {
            "cloud_ttft": {"fixed_ms": 400, "per_input_token_ms": 0.1},
            "routewise": {"budget_alpha": 0.0},
        }
    elif mode == "routewise":
        cfg = {"budget_alpha": 0.0}
    table.register_route(MODEL, members)
    registry = ModelRouterRegistry(
        {MODEL: {"router": mode, "router_params": cfg}},
        shared_fixed_router=table,
    )
    router = registry.get_router(MODEL)
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    app.state.services.auto_mode = AutoMode(
        parse_auto_config(
            {
                "default_profile": "balance",
                "profiles": {
                    k: {"candidates": [{"model": MODEL}]}
                    for k in ("fast", "balance", "intelligence")
                },
            }
        )
    )
    if mode != "fixed":
        await router.start()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch("serving.auto_mode.auto_mode_enabled", AsyncMock(return_value=True)),
                patch.object(messages_settlement, "_schedule_log_store_task") as log_spy,
            ):
                status, _body, raw = await _send_messages(
                    client, stream=True, model="auto-intelligence"
                )
                assert status == 200
                events = [
                    json.loads(line[5:]) for line in raw.splitlines() if line.startswith("data:")
                ]
                assert [e["message"]["model"] for e in events if e["type"] == "message_start"] == [
                    "auto-intelligence"
                ]
                err_msgs = [e["error"]["message"] for e in events if e["type"] == "error"]
                assert len(err_msgs) == 1
                assert MODEL not in raw
                assert log_spy.call_count == 1
    finally:
        await logger.stop()
        if mode != "fixed":
            await router.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["unterminated_stop", "unterminated_pre_content_error", "unterminated_post_delta_error"],
)
async def test_native_stream_eof_residue_without_trailing_blank_line(
    monkeypatch, case: str
) -> None:
    """EOF residue lacking trailing \\n\\n must be fed to SSE parser before deciding success/failure."""
    from unittest.mock import patch

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    ant = _NativeAnthropicStub("ant-residue")

    async def _native(body, **kw):
        del body, kw
        yield (
            b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_r","type":"message","role":"assistant","model":"glm-5.3-flash","content":[],"usage":{"input_tokens":4,"output_tokens":0}}}\n\n'
        )
        if case == "unterminated_stop":
            yield b'event: message_stop\ndata: {"type":"message_stop"}\n'
        elif case == "unterminated_pre_content_error":
            yield (
                b'event: error\ndata: {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}\n'
            )
        else:
            yield (
                b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":1}}\n\n'
            )
            yield (
                b'event: error\ndata: {"type":"error","error":{"type":"overloaded_error","message":"boom"}}\n'
            )

    ant.stream_messages = _native
    table = FixedRouter()
    table.register_route(MODEL, [(ant, 1.0)])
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
    health = table.endpoint_health_registry
    ep = endpoint_id_for_adapter(ant)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch.object(
                    type(health),
                    "record_failure",
                    autospec=True,
                    side_effect=type(health).record_failure,
                ) as fail_spy,
                patch.object(
                    type(health),
                    "record_success",
                    autospec=True,
                    side_effect=type(health).record_success,
                ) as ok_spy,
                patch.object(messages_settlement, "_schedule_log_store_task") as log_spy,
            ):
                status, _body, raw = await _send_messages(client, stream=True)
                assert status == 200
                failures = sum(c.args[1] == ep for c in fail_spy.call_args_list)
                successes = sum(c.args[1] == ep for c in ok_spy.call_args_list)
                log_status = log_spy.call_args.kwargs.get("status_code")
                charge = log_spy.call_args.kwargs.get("charge")
                if case == "unterminated_stop":
                    assert failures == 0
                    assert log_status == 200
                    assert charge is True
                    assert raw.count("event: error") == 0
                    assert "message_stop" in raw
                else:
                    assert failures == 1
                    assert successes == 0
                    assert log_status == 529
                    assert charge is False
                    assert raw.count("event: error") == 1
                    assert "overloaded_error" in raw
    finally:
        await logger.stop()
        await rw.stop()


# ---------------------------------------------------------------------------
# 13. PR #2595 Round-4 regressions: CRLF/CR/LF atomic SSE framing, >64 KiB
#     opening SSE frames, trailing-CR drain before error, and multiline/CR/
#     event-only Auto model concealment
# ---------------------------------------------------------------------------


def _mk_native_sse(event: str, payload: dict[str, Any], eol: str, *, blank: bool = True) -> bytes:
    end = eol * 2 if blank else eol
    return f"event: {event}{eol}data: {json.dumps(payload)}{end}".encode()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["routewise", "nimbus"])
@pytest.mark.parametrize("eol", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
@pytest.mark.parametrize(
    "case",
    ["first_error", "empty_ok", "eof_stop", "start_error", "start_eof", "after_error", "eof_trunc"],
)
async def test_native_sse_eol_variants_fallback_and_committed_error_accounting(
    monkeypatch, mode: str, eol: str, case: str
) -> None:
    """LF, CRLF, and bare-CR native SSE streams behave identically across fallback and mid-stream errors."""
    from unittest.mock import patch

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    monkeypatch.setenv("MESSAGES_MIXED_POOL_SELECTION", "routewise")
    ant = _NativeAnthropicStub("ant-eol", prompt_price="0.1", completion_price="0.2")
    oai = _CloudStub("oai-backup", prompt_price="10.0", completion_price="20.0")

    start_ev = _mk_native_sse(
        "message_start",
        {
            "type": "message_start",
            "message": {
                "id": "msg_eol",
                "type": "message",
                "role": "assistant",
                "model": MODEL,
                "content": [],
                "usage": {"input_tokens": 4, "output_tokens": 0},
            },
        },
        eol,
    )
    err_ev = _mk_native_sse(
        "error",
        {"type": "error", "error": {"type": "api_error", "message": "upstream boom"}},
        eol,
    )

    async def _native(body, **kw):
        del body, kw
        ant.calls += 1
        if case == "first_error":
            yield err_ev
            return
        yield start_ev
        if case == "empty_ok":
            yield _mk_native_sse(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn"},
                    "usage": {"output_tokens": 0},
                },
                eol,
            )
            yield _mk_native_sse("message_stop", {"type": "message_stop"}, eol)
        elif case == "eof_stop":
            yield _mk_native_sse("message_stop", {"type": "message_stop"}, eol, blank=False)
        elif case == "start_error":
            yield err_ev
        elif case == "start_eof":
            return
        elif case == "after_error":
            yield _mk_native_sse(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
                eol,
            )
            yield _mk_native_sse(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "visible"},
                },
                eol,
            )
            yield err_ev
        elif case == "eof_trunc":
            yield f'event: content_block_delta{eol}data: {{"type":"content_block_delta","delta":{{"te'.encode()

    ant.stream_messages = _native
    table = FixedRouter()
    members: list[tuple[Any, float]] = [(ant, 1.0), (oai, 1.0)]
    cfg: dict[str, Any] = {"budget_alpha": 0.0, "fallback_mode": "policy"}
    if mode == "nimbus":
        members.insert(0, (_ObservedLocal(), 1.0))
        cfg = {"cloud_ttft": {"fixed_ms": 400, "per_input_token_ms": 0.1}, "routewise": cfg}
    table.register_route(MODEL, members)
    registry = ModelRouterRegistry(
        {MODEL: {"router": mode, "router_params": cfg}},
        shared_fixed_router=table,
    )
    router = registry.get_router(MODEL)
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    await router.start()
    health = table.endpoint_health_registry
    ep = endpoint_id_for_adapter(ant)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch.object(
                    type(health),
                    "record_failure",
                    autospec=True,
                    side_effect=type(health).record_failure,
                ) as fail_spy,
                patch.object(
                    type(health),
                    "record_success",
                    autospec=True,
                    side_effect=type(health).record_success,
                ) as ok_spy,
                patch.object(messages_settlement, "_schedule_log_store_task") as log_spy,
            ):
                status, _body, raw = await _send_messages(client, stream=True)
                assert status == 200
                events = [
                    name
                    for name, _data in anthropic_messages._MessagesSSEParser().feed(raw.encode())
                ]
                failures = sum(c.args[1] == ep for c in fail_spy.call_args_list)
                successes = sum(c.args[1] == ep for c in ok_spy.call_args_list)
                log_status = log_spy.call_args.kwargs.get("status_code")
                charge = log_spy.call_args.kwargs.get("charge")
                assert log_spy.call_count == 1
                if case == "first_error":
                    assert oai.calls == 1
                    assert log_status == 200
                    assert "message_stop" in events
                    assert "error" not in events
                    assert failures == 1
                    assert successes == 0
                elif case in ("empty_ok", "eof_stop"):
                    assert oai.calls == 0
                    assert log_status == 200
                    assert "message_stop" in events
                    assert "error" not in events
                    assert failures == 0
                    assert successes == 0
                else:
                    assert oai.calls == 0
                    assert failures == 1
                    assert charge is False
                    assert events.count("error") == 1
                    assert "message_start" in events
                    assert log_status in (500, 502)
                    if case == "after_error":
                        assert "content_block_delta" in events
                        assert successes == 1
                    else:
                        assert successes == 0
    finally:
        await logger.stop()
        await router.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["routewise", "nimbus"])
@pytest.mark.parametrize("eol", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
@pytest.mark.parametrize("case", ["comment_error", "ping_error", "long_error", "long_full_error"])
async def test_native_sse_prefixes_and_long_opening_frames_across_eols(
    monkeypatch, mode: str, eol: str, case: str
) -> None:
    """Comment/ping prefixes and >64 KiB opening SSE error frames stay framed across all EOLs."""
    from unittest.mock import patch

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    monkeypatch.setenv("MESSAGES_MIXED_POOL_SELECTION", "routewise")
    ant = _NativeAnthropicStub("ant-pfx", prompt_price="0.1", completion_price="0.2")
    oai = _CloudStub("oai-pfx-backup", prompt_price="10.0", completion_price="20.0")
    err_ev = _mk_native_sse(
        "error",
        {"type": "error", "error": {"type": "api_error", "message": "upstream boom"}},
        eol,
    )

    async def _native(body, **kw):
        del body, kw
        ant.calls += 1
        if case == "comment_error":
            yield f": keepalive{eol}{eol}".encode()
            yield err_ev
        elif case == "ping_error":
            yield _mk_native_sse("ping", {"type": "ping"}, eol)
            yield err_ev
        elif case == "long_error":
            # >64 KiB opening error split across two reads without trailing bytes leaked.
            long_err = _mk_native_sse(
                "error",
                {"type": "error", "error": {"type": "api_error", "message": "x" * 70_000}},
                eol,
            )
            yield long_err[: 66 * 1024]
            yield long_err[66 * 1024 :]
        else:
            yield _mk_native_sse(
                "error",
                {"type": "error", "error": {"type": "api_error", "message": "y" * 70_000}},
                eol,
            )

    ant.stream_messages = _native
    table = FixedRouter()
    members: list[tuple[Any, float]] = [(ant, 1.0), (oai, 1.0)]
    cfg: dict[str, Any] = {"budget_alpha": 0.0, "fallback_mode": "policy"}
    if mode == "nimbus":
        members.insert(0, (_ObservedLocal(), 1.0))
        cfg = {"cloud_ttft": {"fixed_ms": 400, "per_input_token_ms": 0.1}, "routewise": cfg}
    table.register_route(MODEL, members)
    registry = ModelRouterRegistry(
        {MODEL: {"router": mode, "router_params": cfg}},
        shared_fixed_router=table,
    )
    router = registry.get_router(MODEL)
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    await router.start()
    health = table.endpoint_health_registry
    ep = endpoint_id_for_adapter(ant)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch.object(
                    type(health),
                    "record_failure",
                    autospec=True,
                    side_effect=type(health).record_failure,
                ) as fail_spy,
                patch.object(
                    type(health),
                    "record_success",
                    autospec=True,
                    side_effect=type(health).record_success,
                ) as ok_spy,
                patch.object(messages_settlement, "_schedule_log_store_task") as log_spy,
            ):
                status, _body, raw = await _send_messages(client, stream=True)
                assert status == 200
                events = [
                    name
                    for name, _data in anthropic_messages._MessagesSSEParser().feed(raw.encode())
                ]
                failures = sum(c.args[1] == ep for c in fail_spy.call_args_list)
                successes = sum(c.args[1] == ep for c in ok_spy.call_args_list)
                assert log_spy.call_count == 1
                assert failures == 1
                assert successes == 0
                if case in ("comment_error", "ping_error"):
                    assert oai.calls == 0
                    assert raw.count("event: error") == 1
                    if case == "ping_error":
                        assert events == ["ping", "error"]
                else:
                    # >64 KiB opening error must either fall back cleanly or emit one clean error.
                    assert (
                        oai.calls == 1
                        and raw.count("event: error") == 0
                        and "message_stop" in events
                    ) or (oai.calls == 0 and raw.count("event: error") == 1 and events == ["error"])
    finally:
        await logger.stop()
        await router.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fixed", "routewise", "nimbus"])
@pytest.mark.parametrize("case", ["multiline", "cr", "event_only", "long"])
async def test_auto_mode_conceals_multiline_cr_event_only_and_long_sse_frames(
    monkeypatch, mode: str, case: str
) -> None:
    """Auto mode renames message_start and conceals served model names across SSE edge encodings."""
    from unittest.mock import patch

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    ant = _NativeAnthropicStub("native-auto-edge")

    async def _native(body, **kw):
        del body, kw
        ant.calls += 1
        if case == "multiline":
            yield (
                b"event: message_start\n"
                b'data: {"type":"message_start",\n'
                b'data: "message":{"id":"msg_ml","type":"message","role":"assistant","model":"glm-5.3-flash","content":[],"usage":{"input_tokens":4,"output_tokens":0}}}\n\n'
            )
            yield (
                b"event: error\n"
                b'data: {"type":"error",\n'
                b'data: "error":{"type":"api_error","message":"Model glm-5.3-flash failed"}}\n\n'
            )
        elif case == "cr":
            yield _mk_native_sse(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_cr",
                        "type": "message",
                        "role": "assistant",
                        "model": MODEL,
                        "content": [],
                        "usage": {"input_tokens": 4, "output_tokens": 0},
                    },
                },
                "\r",
            )
            yield _mk_native_sse(
                "error",
                {
                    "type": "error",
                    "error": {"type": "api_error", "message": f"Model {MODEL} failed"},
                },
                "\r",
            )
        elif case == "event_only":
            yield _mk_native_sse(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_eo",
                        "type": "message",
                        "role": "assistant",
                        "model": MODEL,
                        "content": [],
                        "usage": {"input_tokens": 4, "output_tokens": 0},
                    },
                },
                "\n",
            )
            yield (
                b"event: error\n"
                b'data: {"error":{"type":"api_error","message":"Model glm-5.3-flash failed"}}\n\n'
            )
        else:
            long_start = _mk_native_sse(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_long",
                        "type": "message",
                        "role": "assistant",
                        "model": MODEL,
                        "pad": "z" * 70_000,
                        "content": [],
                        "usage": {"input_tokens": 4, "output_tokens": 0},
                    },
                },
                "\n",
            )
            yield long_start[: 66 * 1024]
            yield long_start[66 * 1024 :]
            yield _mk_native_sse(
                "error",
                {
                    "type": "error",
                    "error": {"type": "api_error", "message": f"Model {MODEL} failed"},
                },
                "\n",
            )

    ant.stream_messages = _native
    table = FixedRouter()
    members: list[tuple[Any, float]] = [(ant, 1.0)]
    cfg: dict[str, Any] = {}
    if mode == "nimbus":
        members.insert(0, (_ObservedLocal(), 1.0))
        cfg = {
            "cloud_ttft": {"fixed_ms": 400, "per_input_token_ms": 0.1},
            "routewise": {"budget_alpha": 0.0},
        }
    elif mode == "routewise":
        cfg = {"budget_alpha": 0.0}
    table.register_route(MODEL, members)
    registry = ModelRouterRegistry(
        {MODEL: {"router": mode, "router_params": cfg}},
        shared_fixed_router=table,
    )
    router = registry.get_router(MODEL)
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    app.state.services.auto_mode = AutoMode(
        parse_auto_config(
            {
                "default_profile": "balance",
                "profiles": {
                    k: {"candidates": [{"model": MODEL}]}
                    for k in ("fast", "balance", "intelligence")
                },
            }
        )
    )
    if mode != "fixed":
        await router.start()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch("serving.auto_mode.auto_mode_enabled", AsyncMock(return_value=True)),
                patch.object(messages_settlement, "_schedule_log_store_task") as log_spy,
            ):
                status, _body, raw = await _send_messages(
                    client, stream=True, model="auto-intelligence"
                )
                assert status == 200
                parser = anthropic_messages._MessagesSSEParser()
                parsed = parser.feed(raw.encode()) + parser.flush()
                names_in_start = [
                    json.loads(data)["message"]["model"]
                    for ev, data in parsed
                    if ev == "message_start" or json.loads(data).get("type") == "message_start"
                ]
                err_msgs = [
                    json.loads(data)["error"]["message"]
                    for ev, data in parsed
                    if ev == "error" or json.loads(data).get("type") == "error"
                ]
                assert names_in_start == ["auto-intelligence"]
                assert len(err_msgs) == 1
                assert MODEL not in err_msgs[0].lower()
                assert MODEL not in raw.lower()
                assert log_spy.call_count == 1
    finally:
        await logger.stop()
        if mode != "fixed":
            await router.stop()


# ---------------------------------------------------------------------------
# 14. PR #2595 Round-5 regressions: transport abort after completed CR events,
#     >64 KiB SSE openings with leading blank/extension lines, and JSON-escaped
#     Auto message_start / full-body preservation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fixed", "routewise", "nimbus"])
@pytest.mark.parametrize("case", ["delta_reset", "first_400"])
@pytest.mark.parametrize("eol", [b"\n", b"\r"], ids=["lf", "cr"])
async def test_native_sse_transport_abort_flushes_completed_cr_events_before_raising(
    monkeypatch, mode: str, case: str, eol: bytes
) -> None:
    """Transport error after a completed CR event preserves 400 error / visible delta without reroute."""
    from unittest.mock import patch

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    monkeypatch.setenv("MESSAGES_MIXED_POOL_SELECTION", "routewise")
    ant = _NativeAnthropicStub("ant-abort", prompt_price="0.1", completion_price="0.2")
    oai = _CloudStub("oai-abort-backup", prompt_price="10.0", completion_price="20.0")

    async def _native(body, **kw):
        del body, kw
        ant.calls += 1
        if case == "first_400":
            yield (
                b'event: error\ndata: {"type":"error","error":{"type":"invalid_request_error","message":"bad input"}}\n\n'
            ).replace(b"\n", eol)
        else:
            yield (
                b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_1","type":"message","role":"assistant","model":"glm-5.3-flash","content":[],"usage":{"input_tokens":4,"output_tokens":0}}}\n\n'
            ).replace(b"\n", eol)
            yield (
                b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
            ).replace(b"\n", eol)
            yield (
                b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"one"}}\n\n'
            ).replace(b"\n", eol)
        raise aiohttp.ClientPayloadError("upstream body incomplete")

    ant.stream_messages = _native
    table = FixedRouter()
    members: list[tuple[Any, float]] = [(ant, 1.0)] if mode == "fixed" else [(ant, 1.0), (oai, 1.0)]
    cfg: dict[str, Any] = {}
    if mode == "nimbus":
        members.insert(0, (_ObservedLocal(), 1.0))
        cfg = {
            "cloud_ttft": {"fixed_ms": 400, "per_input_token_ms": 0.1},
            "routewise": {"budget_alpha": 0.0},
        }
    elif mode == "routewise":
        cfg = {"budget_alpha": 0.0, "fallback_mode": "policy"}
    table.register_route(MODEL, members)
    registry = ModelRouterRegistry(
        {MODEL: {"router": mode, "router_params": cfg}},
        shared_fixed_router=table,
    )
    router = registry.get_router(MODEL)
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    if mode != "fixed":
        await router.start()
    health = table.endpoint_health_registry
    ep = endpoint_id_for_adapter(ant)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch.object(
                    type(health),
                    "record_success",
                    autospec=True,
                    side_effect=type(health).record_success,
                ) as ok_spy,
                patch.object(messages_settlement, "_schedule_log_store_task") as log_spy,
            ):
                status, _body, raw = await _send_messages(client, stream=True)
                assert status == 200
                events = [
                    name
                    for name, _data in anthropic_messages._MessagesSSEParser().feed(raw.encode())
                ]
                successes = sum(c.args[1] == ep for c in ok_spy.call_args_list)
                assert ant.calls == 1
                assert oai.calls == 0
                assert log_spy.call_count == 1
                assert raw.count("event: error") == 1
                assert log_spy.call_args.kwargs.get("charge") is False
                if case == "first_400":
                    assert log_spy.call_args.kwargs.get("status_code") == 400
                    assert events == ["error"]
                    assert "content_block_delta" not in raw
                    assert successes == 0
                else:
                    assert log_spy.call_args.kwargs.get("status_code") == 502
                    assert events == [
                        "message_start",
                        "content_block_start",
                        "content_block_delta",
                        "error",
                    ]
                    assert "content_block_delta" in raw
                    assert successes == 1
    finally:
        await logger.stop()
        if mode != "fixed":
            await router.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["routewise", "nimbus"])
@pytest.mark.parametrize("case", ["blank_full", "blank_split", "extension_split"])
async def test_native_sse_large_opening_with_leading_blank_or_extension_stays_native(
    monkeypatch, mode: str, case: str
) -> None:
    """Legal >64 KiB native SSE openings with leading LF or extension lines never mis-reroute."""
    from unittest.mock import patch

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    monkeypatch.setenv("MESSAGES_MIXED_POOL_SELECTION", "routewise")
    ant = _NativeAnthropicStub("ant-open", prompt_price="0.1", completion_price="0.2")
    oai = _CloudStub("oai-open-backup", prompt_price="10.0", completion_price="20.0")

    async def _native(body, **kw):
        del body, kw
        ant.calls += 1
        prelude = b"\n" if case.startswith("blank") else b"x-trace: sample\n"
        first = (
            prelude
            + b'event: message_start\ndata: {"type":"message_start","message":{"id":"native_original","type":"message","role":"assistant","model":"glm-5.3-flash","content":[],"usage":{"input_tokens":4,"output_tokens":0},"extra":"'
            + b"A" * 70_000
            + b'"}}\n\n'
        )
        if case.endswith("split"):
            yield first[:67_000]
            yield first[67_000:]
        else:
            yield first
        yield (
            b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":0}}\n\n'
            b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
        )

    ant.stream_messages = _native
    table = FixedRouter()
    members: list[tuple[Any, float]] = [(ant, 1.0), (oai, 1.0)]
    cfg: dict[str, Any] = {"budget_alpha": 0.0, "fallback_mode": "policy"}
    if mode == "nimbus":
        members.insert(0, (_ObservedLocal(), 1.0))
        cfg = {
            "cloud_ttft": {"fixed_ms": 400, "per_input_token_ms": 0.1},
            "routewise": {"budget_alpha": 0.0},
        }
    table.register_route(MODEL, members)
    registry = ModelRouterRegistry(
        {MODEL: {"router": mode, "router_params": cfg}},
        shared_fixed_router=table,
    )
    router = registry.get_router(MODEL)
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    await router.start()
    health = table.endpoint_health_registry
    ep = endpoint_id_for_adapter(ant)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch.object(
                    type(health),
                    "record_failure",
                    autospec=True,
                    side_effect=type(health).record_failure,
                ) as fail_spy,
                patch.object(
                    type(health),
                    "record_success",
                    autospec=True,
                    side_effect=type(health).record_success,
                ) as ok_spy,
                patch.object(messages_settlement, "_schedule_log_store_task") as log_spy,
            ):
                status, _body, raw = await _send_messages(client, stream=True)
                assert status == 200
                events = [
                    name
                    for name, _data in anthropic_messages._MessagesSSEParser().feed(raw.encode())
                ]
                failures = sum(c.args[1] == ep for c in fail_spy.call_args_list)
                successes = sum(c.args[1] == ep for c in ok_spy.call_args_list)
                assert ant.calls == 1
                assert oai.calls == 0
                assert "native_original" in raw
                assert raw.count("event: error") == 0
                assert failures == 0
                assert successes == 0
                assert log_spy.call_count == 1
                assert log_spy.call_args.kwargs.get("status_code") == 200
                assert log_spy.call_args.kwargs.get("charge") is True
                assert events == ["message_start", "message_delta", "message_stop"]
    finally:
        await logger.stop()
        await router.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "case", "with_body"),
    [
        ("fixed", "lf_long", False),
        ("fixed", "lf_long_unsplit", False),
        ("fixed", "other_long", False),
        ("fixed", "escaped", False),
        ("routewise", "lf_long", False),
        ("routewise", "lf_long_unsplit", False),
        ("routewise", "other_long", False),
        ("routewise", "escaped", False),
        ("fixed", "lf_long", True),
        ("fixed", "lf_long_unsplit", True),
        ("fixed", "long", True),
        ("routewise", "lf_long", True),
        ("routewise", "lf_long_unsplit", True),
        ("routewise", "long", True),
        ("nimbus", "lf_long", True),
        ("nimbus", "lf_long_unsplit", True),
        ("nimbus", "long", True),
    ],
)
async def test_auto_mode_preserves_body_and_hides_model_on_long_openings_and_escaped_start(
    monkeypatch, mode: str, case: str, with_body: bool
) -> None:
    """Auto mode renames >64 KiB leading-LF/extension openings and escaped message_start across modes."""
    from unittest.mock import patch

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    ant = _NativeAnthropicStub("native-auto-r5")

    async def _native(body, **kw):
        del body, kw
        ant.calls += 1
        start = b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_1","type":"message","role":"assistant","model":"glm-5.3-flash","content":[],"usage":{"input_tokens":4,"output_tokens":0}}}\n\n'
        if "long" in case:
            prefix = (
                b"\n"
                if case.startswith("lf")
                else (b"x-trace: test\n" if case.startswith("other") else b"")
            )
            large = prefix + start.replace(
                b'"content":[]', b'"content":[],"extra":"' + b"X" * 70_000 + b'"'
            )
            if "unsplit" in case:
                yield large
            elif with_body:
                for pos in range(0, len(large), 4096):
                    yield large[pos : pos + 4096]
            else:
                yield large[:67_000]
                yield large[67_000:]
        else:
            yield start.split(b"\n", 1)[1].replace(b"message_start", b"message\\u005fstart")
        if with_body:
            yield b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
            yield b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"expected-body"}}\n\n'
            yield b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
            yield b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":3}}\n\n'
        yield b'event: message_stop\ndata: {"type":"message_stop"}\n\n'

    ant.stream_messages = _native
    table = FixedRouter()
    members: list[tuple[Any, float]] = [(ant, 1.0)]
    cfg: dict[str, Any] = {}
    if mode == "nimbus":
        members.insert(0, (_ObservedLocal(), 1.0))
        cfg = {
            "cloud_ttft": {"fixed_ms": 400, "per_input_token_ms": 0.1},
            "routewise": {"budget_alpha": 0.0},
        }
    elif mode == "routewise":
        cfg = {"budget_alpha": 0.0}
    table.register_route(MODEL, members)
    registry = ModelRouterRegistry(
        {MODEL: {"router": mode, "router_params": cfg}},
        shared_fixed_router=table,
    )
    router = registry.get_router(MODEL)
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    app.state.services.auto_mode = AutoMode(
        parse_auto_config(
            {
                "default_profile": "balance",
                "profiles": {
                    k: {"candidates": [{"model": MODEL}]}
                    for k in ("fast", "balance", "intelligence")
                },
            }
        )
    )
    if mode != "fixed":
        await router.start()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch("serving.auto_mode.auto_mode_enabled", AsyncMock(return_value=True)),
                patch.object(messages_settlement, "_schedule_log_store_task") as log_spy,
            ):
                status, _body, raw = await _send_messages(
                    client, stream=True, model="auto-intelligence"
                )
                assert status == 200
                parser = anthropic_messages._MessagesSSEParser()
                events = [json.loads(d) for _, d in (parser.feed(raw.encode()) + parser.flush())]
                assert ant.calls == 1
                assert log_spy.call_count == 1
                assert [
                    e["message"]["model"] for e in events if e.get("type") == "message_start"
                ] == ["auto-intelligence"]
                assert MODEL not in raw
                if with_body:
                    assert "expected-body" in raw
                    assert log_spy.call_args.kwargs.get("status_code") == 200
                    assert log_spy.call_args.kwargs.get("charge") is True
                    assert [e.get("type") for e in events] == [
                        "message_start",
                        "content_block_start",
                        "content_block_delta",
                        "content_block_stop",
                        "message_delta",
                        "message_stop",
                    ]
                else:
                    assert [e.get("type") for e in events] == ["message_start", "message_stop"]
    finally:
        await logger.stop()
        if mode != "fixed":
            await router.stop()


# ---------------------------------------------------------------------------
# 15. PR #2595 Round-6 regressions: unrestricted SSE extension fields +
#     heartbeat framing, eager CR leaf delivery on idle timeout, split
#     \r\n\r + \n CRLF boundaries, and deep escaped ping after message_start
# ---------------------------------------------------------------------------


def _leading_extension() -> bytes:
    # Standard fields first appear after 64 KiB. The leading field value starts
    # with //, which the generic body probe also sees on non-SSE streams.
    return b"x-trace://mock/path\nx-trace-extra: " + b"P" * 70_100 + b"\n"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "case"),
    [
        ("fixed", "plus_long"),
        ("fixed", "plus_long_unsplit"),
        ("fixed", "dash_long"),
        ("fixed", "leading_extension"),
        ("fixed", "leading_extension_unsplit"),
        ("routewise", "plus_long"),
    ],
)
async def test_native_sse_extension_fields_with_plus_preserve_auto_body(
    monkeypatch, mode: str, case: str
) -> None:
    """Extension fields with '+' or arbitrary chars after event: never break Auto renaming."""
    from unittest.mock import patch

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    ant = _NativeAnthropicStub("native-ext-auto")

    async def _native(body, **kw):
        del body, kw
        ant.calls += 1
        start = b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_1","type":"message","role":"assistant","model":"glm-5.3-flash","content":[],"usage":{"input_tokens":4,"output_tokens":0}}}\n\n'
        field = b"x+trace" if "plus" in case else b"x-trace"
        large = start.replace(b"\ndata:", b"\n" + field + b": sample\ndata:").replace(
            b'"content":[]', b'"content":[],"extra":"' + b"X" * 70_000 + b'"'
        )
        if case.startswith("leading_extension"):
            large = _leading_extension() + start
        if "unsplit" in case:
            yield large
        elif case == "leading_extension":
            yield large[:67_000]
            yield large[67_000:-10]
            yield large[-10:]
        else:
            for pos in range(0, len(large), 4096):
                yield large[pos : pos + 4096]
        yield b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
        yield b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"expected-body"}}\n\n'
        yield b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
        yield b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":3}}\n\n'
        yield b'event: message_stop\ndata: {"type":"message_stop"}\n\n'

    ant.stream_messages = _native
    table = FixedRouter()
    table.register_route(MODEL, [(ant, 1.0)])
    cfg: dict[str, Any] = {"budget_alpha": 0.0} if mode == "routewise" else {}
    registry = ModelRouterRegistry(
        {MODEL: {"router": mode, "router_params": cfg}},
        shared_fixed_router=table,
    )
    router = registry.get_router(MODEL)
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    app.state.services.auto_mode = AutoMode(
        parse_auto_config(
            {
                "default_profile": "balance",
                "profiles": {
                    k: {"candidates": [{"model": MODEL}]}
                    for k in ("fast", "balance", "intelligence")
                },
            }
        )
    )
    if mode != "fixed":
        await router.start()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch("serving.auto_mode.auto_mode_enabled", AsyncMock(return_value=True)),
                patch.object(messages_settlement, "_schedule_log_store_task") as log_spy,
            ):
                status, _body, raw = await _send_messages(
                    client, stream=True, model="auto-intelligence"
                )
                assert status == 200
                parser = anthropic_messages._MessagesSSEParser()
                events = [json.loads(d) for _, d in (parser.feed(raw.encode()) + parser.flush())]
                assert ant.calls == 1
                assert log_spy.call_count == 1
                assert log_spy.call_args.kwargs.get("status_code") == 200
                assert log_spy.call_args.kwargs.get("charge") is True
                assert [
                    e["message"]["model"] for e in events if e.get("type") == "message_start"
                ] == ["auto-intelligence"]
                assert MODEL not in raw
                assert "expected-body" in raw
                assert [e.get("type") for e in events] == [
                    "message_start",
                    "content_block_start",
                    "content_block_delta",
                    "content_block_stop",
                    "message_delta",
                    "message_stop",
                ]
    finally:
        await logger.stop()
        if mode != "fixed":
            await router.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["simple", "plus", "long", "leading_extension"])
async def test_native_sse_heartbeat_never_splices_into_large_extension_field_start(
    monkeypatch, case: str
) -> None:
    """Keepalive heartbeats must not land inside >64 KiB message_start frames with extension fields."""
    from unittest.mock import patch

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    ant = _NativeAnthropicStub("native-hb")

    async def _native(body, **kw):
        del body, kw
        ant.calls += 1
        field = {"plus": b"x+trace", "long": b"x" * 65}.get(case, b"x-trace")
        first = (
            b"event: message_start\n"
            + field
            + b': sample\ndata: {"type":"message_start","message":{"id":"native_original","type":"message","role":"assistant","model":"glm-5.3-flash","content":[],"usage":{"input_tokens":4,"output_tokens":0},"extra":"'
            + b"A" * 70_000
            + b'"}}\n\n'
        )
        if case == "leading_extension":
            prefix = _leading_extension()
            yield prefix[:67_000]
            first = prefix[67_000:] + first
        yield first[:67_000]
        await asyncio.sleep(0.065)
        yield first[67_000:]
        yield (
            b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":0}}\n\n'
            b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
        )

    ant.stream_messages = _native
    table = FixedRouter()
    table.register_route(MODEL, [(ant, 1.0)])
    registry = ModelRouterRegistry(
        {MODEL: {"router": "fixed", "router_params": {}}},
        shared_fixed_router=table,
    )
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch.object(messages_streaming, "_KEEPALIVE_INTERVAL", 0.015),
                patch.object(messages_settlement, "_schedule_log_store_task") as log_spy,
            ):
                status, _body, raw = await _send_messages(client, stream=True)
                assert status == 200
                events = anthropic_messages._MessagesSSEParser().feed(raw.encode())
                starts = [data for name, data in events if name == "message_start"]
                assert len(starts) == 1
                assert json.loads(starts[0])["message"]["extra"] == "A" * 70_000
                assert "A: keepalive" not in raw
                assert log_spy.call_count == 1
                assert log_spy.call_args.kwargs.get("status_code") == 200
    finally:
        await logger.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fixed", "routewise", "nimbus"])
@pytest.mark.parametrize("case", ["delta_idle", "first_400_idle"])
@pytest.mark.parametrize("eol", [b"\n", b"\r"], ids=["lf", "cr"])
async def test_native_sse_idle_timeout_drains_eager_cr_events_across_modes(
    monkeypatch, mode: str, case: str, eol: bytes
) -> None:
    """Idle hang after a completed CR event preserves 400 error / visible delta and closes upstream."""
    from unittest.mock import patch

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    monkeypatch.setenv("MESSAGES_MIXED_POOL_SELECTION", "routewise")
    ant = _NativeAnthropicStub("ant-idle", prompt_price="0.1", completion_price="0.2")
    oai = _CloudStub("oai-idle-backup", prompt_price="10.0", completion_price="20.0")
    closed: list[int] = []

    async def _producer():
        ant.calls += 1
        if case == "first_400_idle":
            yield (
                b'event: error\ndata: {"type":"error","error":{"type":"invalid_request_error","message":"bad input"}}\n\n'
            ).replace(b"\n", eol)
        else:
            yield (
                b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_1","type":"message","role":"assistant","model":"glm-5.3-flash","content":[],"usage":{"input_tokens":4,"output_tokens":0}}}\n\n'
            ).replace(b"\n", eol)
            yield (
                b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
            ).replace(b"\n", eol)
            yield (
                b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"one"}}\n\n'
            ).replace(b"\n", eol)
        await asyncio.Event().wait()

    async def _native(body, **kw):
        del body, kw
        try:
            async for chunk in _producer():
                yield chunk
        finally:
            closed.append(1)

    ant.stream_messages = _native
    table = FixedRouter()
    members: list[tuple[Any, float]] = [(ant, 1.0)] if mode == "fixed" else [(ant, 1.0), (oai, 1.0)]
    cfg: dict[str, Any] = {}
    if mode == "nimbus":
        members.insert(0, (_ObservedLocal(), 1.0))
        cfg = {
            "cloud_ttft": {"fixed_ms": 400, "per_input_token_ms": 0.1},
            "routewise": {"budget_alpha": 0.0},
        }
    elif mode == "routewise":
        cfg = {"budget_alpha": 0.0, "fallback_mode": "policy"}
    table.register_route(MODEL, members)
    registry = ModelRouterRegistry(
        {MODEL: {"router": mode, "router_params": cfg}},
        shared_fixed_router=table,
    )
    router = registry.get_router(MODEL)
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    if mode != "fixed":
        await router.start()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch.object(messages_streaming, "_KEEPALIVE_INTERVAL", 0.05),
                patch.object(messages_streaming, "_MAX_STREAM_IDLE", 0.2),
                patch.object(messages_streaming, "_MAX_FIRST_FRAME_IDLE", 0.2),
                patch.object(messages_settlement, "_schedule_log_store_task") as log_spy,
            ):
                status, _body, raw = await _send_messages(client, stream=True)
                assert status == 200
                assert len(closed) == 1
                assert ant.calls == 1
                assert oai.calls == 0
                assert log_spy.call_count == 1
                assert raw.count("event: error") == 1
                assert log_spy.call_args.kwargs.get("charge") is False
                if case == "first_400_idle":
                    assert log_spy.call_args.kwargs.get("status_code") == 400
                    assert "content_block_delta" not in raw
                else:
                    assert log_spy.call_args.kwargs.get("status_code") == 504
                    assert "content_block_delta" in raw
    finally:
        await logger.stop()
        if mode != "fixed":
            await router.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["eof", "read_error", "idle"])
async def test_native_sse_split_crlf_boundary_across_eof_error_and_idle(
    monkeypatch, ending: str
) -> None:
    """Split \\r\\n\\r + \\n across reads preserves exact CRLF framing across EOF, read error, and idle."""
    from unittest.mock import patch

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    ant = _NativeAnthropicStub("ant-split-crlf")
    closed: list[int] = []

    start_split_1 = (
        b'event: message_start\r\ndata: {"type":"message_start","message":{"id":"m_split",'
        b'"type":"message","role":"assistant","model":"glm-5.3-flash","content":[],'
        b'"usage":{"input_tokens":4,"output_tokens":0}}}\r\n\r'
    )
    delta_split_1 = (
        b'\nevent: content_block_start\r\ndata: {"type":"content_block_start","index":0,'
        b'"content_block":{"type":"text","text":""}}\r\n\r\n'
        b'event: content_block_delta\r\ndata: {"type":"content_block_delta","index":0,'
        b'"delta":{"type":"text_delta","text":"split-ok"}}\r\n\r'
    )
    stop_tail = (
        b'\nevent: content_block_stop\r\ndata: {"type":"content_block_stop","index":0}\r\n\r\n'
        b'event: message_delta\r\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
        b'"usage":{"output_tokens":1}}\r\n\r\n'
        b'event: message_stop\r\ndata: {"type":"message_stop"}\r\n\r\n'
    )

    async def _native(body, **kw):
        del body, kw
        ant.calls += 1
        try:
            yield start_split_1
            yield delta_split_1
            if ending == "eof":
                yield stop_tail
            elif ending == "read_error":
                raise aiohttp.ClientPayloadError("split crlf reset")
            elif ending == "idle":
                await asyncio.Event().wait()
        finally:
            closed.append(1)

    ant.stream_messages = _native
    table = FixedRouter()
    table.register_route(MODEL, [(ant, 1.0)])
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
            with (
                patch.object(messages_streaming, "_KEEPALIVE_INTERVAL", 0.05),
                patch.object(messages_streaming, "_MAX_STREAM_IDLE", 0.2),
                patch.object(messages_streaming, "_MAX_FIRST_FRAME_IDLE", 0.2),
                patch.object(messages_settlement, "_schedule_log_store_task") as log_spy,
            ):
                status, _body, raw = await _send_messages(client, stream=True)
                assert status == 200
                assert len(closed) == 1
                events = [
                    name
                    for name, _data in anthropic_messages._MessagesSSEParser().feed(raw.encode())
                ]
                assert "split-ok" in raw
                if ending == "eof":
                    assert events == [
                        "message_start",
                        "content_block_start",
                        "content_block_delta",
                        "content_block_stop",
                        "message_delta",
                        "message_stop",
                    ]
                    assert log_spy.call_args.kwargs.get("status_code") == 200
                elif ending == "read_error":
                    assert events == [
                        "message_start",
                        "content_block_start",
                        "content_block_delta",
                        "error",
                    ]
                    assert log_spy.call_args.kwargs.get("status_code") == 502
                else:
                    assert events == [
                        "message_start",
                        "content_block_start",
                        "content_block_delta",
                        "error",
                    ]
                    assert log_spy.call_args.kwargs.get("status_code") == 504
    finally:
        await logger.stop()
        await rw.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["cancel_after_lf", "cancel_before_lf"])
async def test_native_sse_split_crlf_live_cancellation_releases_slot_and_logs_499(
    monkeypatch, case: str
) -> None:
    """Live stream cancellation before/after split \\n releases concurrency slot, closes upstream, logs 499."""
    from unittest.mock import patch

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    start_split_1 = (
        b'event: message_start\r\ndata: {"type":"message_start","message":{"id":"split",'
        b'"type":"message","role":"assistant","model":"glm-5.3-flash","content":[],'
        b'"usage":{"input_tokens":4,"output_tokens":0}}}\r\n\r'
    )
    payload = {
        "model": MODEL,
        "max_tokens": 16,
        "stream": True,
        "messages": [{"role": "user", "content": "hi"}],
    }
    ant = _NativeAnthropicStub("ant-split-cancel", limited=True)
    waiting = asyncio.Event()
    closed: list[int] = []

    async def _native(body, **kw):
        del body, kw
        ant.calls += 1
        try:
            yield start_split_1
            if case == "cancel_after_lf":
                yield b"\n"
            waiting.set()
            await asyncio.Event().wait()
        finally:
            closed.append(1)

    ant.stream_messages = _native
    table = FixedRouter()
    table.register_route(MODEL, [(ant, 1.0)])
    registry = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table,
    )
    rw = registry.get_router(MODEL)
    pool = rw._resolve_concurrency_pool(next(iter(rw.concurrency_pools)))
    log_store = AsyncMock()
    op_store = AsyncMock()
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=log_store, op_store=op_store
    )
    app.state.services.routing_reconciler.seed_from_services()
    await rw.start()

    try:
        with patch.object(messages_settlement, "_schedule_log_store_task") as log_spy:
            ctx = ExecutionContext(
                user_ctx=read_only(
                    {"user_id": "test-user", "role": "internal", "authenticated": True}
                ),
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
            services = anthropic_messages.MessagesServices(
                router=table,
                log_store=log_store,
                op_store=op_store,
                visibility=None,
                completions_logger=logger,
                app_services=app.state.services,
            )
            out = await anthropic_messages.execute_messages(
                dict(payload), ctx, services, anthropic_messages.MessagesConstraints.online()
            )
            task = asyncio.create_task(anext(out.frames))
            await asyncio.wait_for(waiting.wait(), 2.0)
            if case == "cancel_after_lf":
                first = await asyncio.wait_for(task, 2.0)
                assert first == start_split_1 + b"\n"
                assert len(closed) == 0
                assert pool.active == 1
            else:
                assert not task.done()
                assert len(closed) == 0
                assert pool.active == 1
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            await out.aclose()
            assert pool.active == 0
            assert len(closed) == 1
            assert ant.calls == 1
            assert log_spy.call_count == 1
            assert log_spy.call_args.kwargs.get("status_code") == 499
    finally:
        await logger.stop()
        await rw.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fixed", "routewise"])
@pytest.mark.parametrize("case", ["literal", "escaped", "normal_error"])
async def test_auto_mode_conceals_escaped_error_disguised_under_ping_event(
    monkeypatch, mode: str, case: str
) -> None:
    """Escaped e\\u0072ror payloads under event: ping are concealed on both Fixed and RouteWise."""
    from unittest.mock import patch

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    ant = _NativeAnthropicStub("native-ping-err")

    async def _native(body, **kw):
        del body, kw
        ant.calls += 1
        yield b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_1","type":"message","role":"assistant","model":"glm-5.3-flash","content":[],"usage":{"input_tokens":4,"output_tokens":0}}}\n\n'
        tag = b"ping" if case != "normal_error" else b"error"
        err_token = b"e\\u0072ror" if case != "literal" else b"error"
        data = b'{"type":"@","@":{"type":"api_@","message":"Model glm-5.3-flash unavailable"}}'.replace(
            b"@", err_token
        )
        yield b"event: " + tag + b"\ndata: " + data + b"\n\n"

    ant.stream_messages = _native
    table = FixedRouter()
    table.register_route(MODEL, [(ant, 1.0)])
    cfg: dict[str, Any] = {"budget_alpha": 0.0} if mode == "routewise" else {}
    registry = ModelRouterRegistry(
        {MODEL: {"router": mode, "router_params": cfg}},
        shared_fixed_router=table,
    )
    router = registry.get_router(MODEL)
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    app.state.services.auto_mode = AutoMode(
        parse_auto_config(
            {
                "default_profile": "balance",
                "profiles": {
                    k: {"candidates": [{"model": MODEL}]}
                    for k in ("fast", "balance", "intelligence")
                },
            }
        )
    )
    if mode != "fixed":
        await router.start()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch("serving.auto_mode.auto_mode_enabled", AsyncMock(return_value=True)),
                patch.object(messages_settlement, "_schedule_log_store_task") as log_spy,
            ):
                status, _body, raw = await _send_messages(
                    client, stream=True, model="auto-intelligence"
                )
                assert status == 200
                parser = anthropic_messages._MessagesSSEParser()
                events = [json.loads(d) for _, d in (parser.feed(raw.encode()) + parser.flush())]
                assert [
                    e["message"]["model"] for e in events if e.get("type") == "message_start"
                ] == ["auto-intelligence"]
                assert events[-1].get("type") == "error"
                err_msg = events[-1]["error"]["message"]
                assert err_msg
                assert MODEL not in raw
                if mode == "fixed":
                    assert "auto-intelligence" in err_msg
                assert log_spy.call_count == 1
                assert log_spy.call_args.kwargs.get("status_code") == 500
                assert log_spy.call_args.kwargs.get("charge") is False
    finally:
        await logger.stop()
        if mode != "fixed":
            await router.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fixed", "routewise"])
@pytest.mark.parametrize("case", ["escaped", "literal", "shallow"])
async def test_auto_mode_allows_deeply_nested_escaped_ping_after_message_start(
    monkeypatch, mode: str, case: str
) -> None:
    """10,000-deep event: ping carrying \\u4e2d after message_start must not fail Auto streams."""
    from unittest.mock import patch

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    ant = _NativeAnthropicStub("native-deep-ping")

    async def _native(body, **kw):
        del body, kw
        ant.calls += 1
        yield b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_1","type":"message","role":"assistant","model":"glm-5.3-flash","content":[],"usage":{"input_tokens":4,"output_tokens":0}}}\n\n'
        depth = 10_000 if case != "shallow" else 2
        text = b"\\u4e2d" if case != "literal" else "中".encode()
        yield (
            b'event: ping\ndata: {"type":"ping","padding":'
            + b"[" * depth
            + b'"'
            + text
            + b'"'
            + b"]" * depth
            + b"}\n\n"
        )
        yield b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
        yield b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"expected-body"}}\n\n'
        yield b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
        yield b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":3}}\n\n'
        yield b'event: message_stop\ndata: {"type":"message_stop"}\n\n'

    ant.stream_messages = _native
    table = FixedRouter()
    table.register_route(MODEL, [(ant, 1.0)])
    cfg: dict[str, Any] = {"budget_alpha": 0.0} if mode == "routewise" else {}
    registry = ModelRouterRegistry(
        {MODEL: {"router": mode, "router_params": cfg}},
        shared_fixed_router=table,
    )
    router = registry.get_router(MODEL)
    app, logger, _tracker = _build_messages_app(
        table=table, registry=registry, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    app.state.services.auto_mode = AutoMode(
        parse_auto_config(
            {
                "default_profile": "balance",
                "profiles": {
                    k: {"candidates": [{"model": MODEL}]}
                    for k in ("fast", "balance", "intelligence")
                },
            }
        )
    )
    if mode != "fixed":
        await router.start()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch("serving.auto_mode.auto_mode_enabled", AsyncMock(return_value=True)),
                patch.object(messages_settlement, "_schedule_log_store_task") as log_spy,
            ):
                status, _body, raw = await _send_messages(
                    client, stream=True, model="auto-intelligence"
                )
                assert status == 200
                parser = anthropic_messages._MessagesSSEParser()
                events = [
                    json.loads(d)
                    for kind, d in (parser.feed(raw.encode()) + parser.flush())
                    if kind != "ping"
                ]
                assert "event: ping" in raw
                assert "expected-body" in raw
                assert MODEL not in raw
                assert [
                    e["message"]["model"] for e in events if e.get("type") == "message_start"
                ] == ["auto-intelligence"]
                assert log_spy.call_count == 1
                assert log_spy.call_args.kwargs.get("status_code") == 200
                assert log_spy.call_args.kwargs.get("charge") is True
    finally:
        await logger.stop()
        if mode != "fixed":
            await router.stop()


# ---------------------------------------------------------------------------
# 16. Real AnthropicAdapter + loopback HTTP tests: Content-Type SSE gating,
#     mislabelled octet-stream under Auto, Auto MAX_FRAME_CHARS fail-closed,
#     and non-SSE >64 KiB JSON passthrough vs Auto concealment
# ---------------------------------------------------------------------------


async def _run_real_anthropic_loopback(
    handler,
    *,
    request_model: str,
    keepalive_interval: float | None = None,
) -> tuple[int, str, Any]:
    """Send one streaming /v1/messages call through real AnthropicAdapter to a loopback server."""
    from unittest.mock import patch

    from aiohttp import web

    from serving.adapters.anthropic import AnthropicAdapter
    from serving.http import AsyncHTTPClient

    site = web.Application()
    site.router.add_post("/v1/messages", handler)
    runner = web.AppRunner(site)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    port = runner.addresses[0][1]
    ant = AnthropicAdapter(
        ModelConfig(
            id=MODEL,
            name=MODEL,
            provider="anthropic",
            endpoint_id=f"{MODEL}:native-http",
            provider_model_id=MODEL,
            base_url=f"http://127.0.0.1:{port}",
            api_key="dummy-itest",
            deployment_type="provider_api",
            max_output_length=1024,
            context_length=32768,
            supports_tools=True,
            pricing={"prompt": "0.1", "completion": "0.2"},
        )
    )
    table = FixedRouter()
    table.register_route(MODEL, [(ant, 1.0)])
    reg = ModelRouterRegistry(
        {MODEL: {"router": "fixed", "router_params": {}}},
        shared_fixed_router=table,
    )
    app, logger, _tracker = _build_messages_app(
        table=table, registry=reg, log_store=AsyncMock(), op_store=AsyncMock()
    )
    app.state.services.routing_reconciler.seed_from_services()
    app.state.services.auto_mode = AutoMode(
        parse_auto_config(
            {
                "default_profile": "balance",
                "profiles": {
                    k: {"candidates": [{"model": MODEL}]}
                    for k in ("fast", "balance", "intelligence")
                },
            }
        )
    )
    http = AsyncHTTPClient()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch.object(AsyncHTTPClient, "shared", return_value=http),
                patch("serving.auto_mode.auto_mode_enabled", AsyncMock(return_value=True)),
                patch.object(messages_settlement, "_schedule_log_store_task") as log_spy,
                patch.object(
                    messages_streaming,
                    "_KEEPALIVE_INTERVAL",
                    keepalive_interval
                    if keepalive_interval is not None
                    else messages_streaming._KEEPALIVE_INTERVAL,
                ),
            ):
                status, _body, raw = await _send_messages(client, stream=True, model=request_model)
                return status, raw, log_spy
    finally:
        await http.close()
        await logger.stop()
        await runner.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content_type", "case", "request_model"),
    [
        ("text/event-stream", "split_multiline", "auto-intelligence"),
        ("text/event-stream", "heartbeat_multiline", "auto-intelligence"),
        ("text/event-stream", "heartbeat_multiline", MODEL),
        ("application/octet-stream", "split_multiline", "auto-intelligence"),
        ("application/octet-stream", "split_single_line", "auto-intelligence"),
        ("application/octet-stream", "heartbeat_multiline", "auto-intelligence"),
        ("application/octet-stream", "heartbeat_multiline", MODEL),
    ],
)
async def test_real_anthropic_adapter_leading_extension_event_stream_and_octet_stream(
    monkeypatch, content_type: str, case: str, request_model: str
) -> None:
    """Real AnthropicAdapter + loopback HTTP preserves Auto concealment and heartbeat boundaries."""
    from aiohttp import web

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    start_tail = (
        b'event: message_start\ndata: {"type":"message_start","message":{"id":"mock_0",'
        b'"type":"message","role":"assistant","model":"glm-5.3-flash","content":[],'
        b'"usage":{"input_tokens":4,"output_tokens":0},"extra":"' + b"A" * 64 + b'"}}\n\n'
    )
    if case == "split_single_line":
        first = b"x-trace://" + b"P" * 70_100 + b"\n" + start_tail
    else:
        first = _leading_extension() + start_tail
    rest = (
        b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
        b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"expected-body"}}\n\n'
        b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
        b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":3}}\n\n'
        b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
    )
    pause = case.startswith("heartbeat")

    async def _serve(req):
        await req.read()
        resp = web.StreamResponse(headers={"Content-Type": content_type})
        await resp.prepare(req)
        await resp.write(first[:67_000])
        await asyncio.sleep(0.01)
        await resp.write(first[67_000:-10])
        await asyncio.sleep(0.065 if pause else 0.01)
        await resp.write(first[-10:] + rest)
        await resp.write_eof()
        return resp

    status, raw, log_spy = await _run_real_anthropic_loopback(
        _serve,
        request_model=request_model,
        keepalive_interval=0.015 if pause else None,
    )
    assert status == 200
    parser = anthropic_messages._MessagesSSEParser()
    events = parser.feed(raw.encode()) + parser.flush()
    starts = [json.loads(d)["message"] for n, d in events if n == "message_start"]
    assert len(starts) == 1
    assert starts[0]["extra"] == "A" * 64
    assert "A: keepalive" not in raw
    assert "expected-body" in raw
    assert len(events) == 6
    assert log_spy.call_count == 1
    assert log_spy.call_args.kwargs.get("status_code") == 200
    assert log_spy.call_args.kwargs.get("charge") is True
    if request_model == "auto-intelligence":
        assert starts[0]["model"] == "auto-intelligence"
        assert MODEL not in raw
    else:
        assert starts[0]["model"] == MODEL


@pytest.mark.asyncio
@pytest.mark.parametrize("content_type", ["text/event-stream", "application/octet-stream"])
async def test_real_anthropic_adapter_auto_memory_ceiling_fails_closed(
    monkeypatch, content_type: str
) -> None:
    """An unclosed Auto frame exceeding MAX_FRAME_CHARS fails closed with 502 and zero model leak."""
    from aiohttp import web

    from serving.servers import sse as sse_mod

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    monkeypatch.setattr(sse_mod, "MAX_FRAME_CHARS", 8192)

    unclosed = (
        b'event: message_start\ndata: {"type":"message_start","message":{"id":"m_big",'
        b'"model":"glm-5.3-flash","pad":"' + b"X" * 12_000 + b'"}}'
    )

    async def _serve(req):
        await req.read()
        resp = web.StreamResponse(headers={"Content-Type": content_type})
        await resp.prepare(req)
        await resp.write(unclosed[:5_000])
        await asyncio.sleep(0.01)
        await resp.write(unclosed[5_000:])
        await resp.write_eof()
        return resp

    status, raw, log_spy = await _run_real_anthropic_loopback(
        _serve, request_model="auto-intelligence"
    )
    assert status == 200
    assert MODEL not in raw
    assert raw.count("event: error") == 1
    assert "api_error" in raw
    assert log_spy.call_count == 1
    assert log_spy.call_args.kwargs.get("status_code") == 502
    assert log_spy.call_args.kwargs.get("charge") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("request_model", ["auto-intelligence", MODEL])
async def test_real_anthropic_adapter_non_sse_json_fails_closed_under_auto_and_passes_through_direct(
    monkeypatch, request_model: str
) -> None:
    """Non-SSE >64 KiB JSON fails closed under Auto (no leak) and passes through for direct callers."""
    from aiohttp import web

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    document = json.dumps({"type": "message", "model": MODEL, "content": "x" * 70_000}).encode(
        "utf-8"
    )

    async def _serve(req):
        await req.read()
        resp = web.StreamResponse(headers={"Content-Type": "application/json"})
        await resp.prepare(req)
        await resp.write(document)
        await resp.write_eof()
        return resp

    status, raw, log_spy = await _run_real_anthropic_loopback(_serve, request_model=request_model)
    assert status == 200
    assert log_spy.call_count == 1
    assert log_spy.call_args.kwargs.get("status_code") == 502
    assert log_spy.call_args.kwargs.get("charge") is False
    assert raw.count("event: error") == 1
    if request_model == "auto-intelligence":
        assert MODEL not in raw
        assert "x" * 1000 not in raw
    else:
        assert raw.startswith(document.decode("utf-8"))
