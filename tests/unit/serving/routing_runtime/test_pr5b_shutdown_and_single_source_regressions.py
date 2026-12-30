"""Deterministic regressions for PR5b shutdown draining, baseline ownership, and single-source reads."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import json
import time
import weakref
from collections.abc import AsyncIterator, Mapping
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from llm_routewise.core import CheckpointBackupDispatch

from routing.endpoint_health import EndpointHealthRegistry
from routing.routers import FixedRouter, ManagedRouter, RouteConfig
from routing.routewise.hedging import HedgedAdapter
from serving import spend_ledger
from serving.adapters import dispatch_watch, dynamic_keys
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.config.provider_labels import DISPLAY_NAME_METADATA_KEY, provider_display_names
from serving.config.routing_sync import RoutingSynchronizer
from serving.routing_runtime.bundle import (
    LiveRoutingTable,
    PublishedModelBundle,
    wrap_stream_with_bundle_lease,
)
from serving.routing_runtime.checkout import checkout_model
from serving.routing_runtime.reconciler import RoutingReconciler
from serving.routing_runtime.seeding import capture_catalog_inputs, spec_from_existing_adapter
from serving.routing_runtime.snapshot import SnapshotStamp
from serving.routing_runtime.specs import CompiledEndpoint
from serving.servers import bootstrap
from serving.servers.auth import verify_api_key
from serving.servers.deps import AppServices, get_db_pool, get_services, verify_admin_access
from serving.servers.routers import anthropic_messages, completions
from serving.servers.routers.admin import providers as admin_providers
from serving.servers.routers.completions import ChatStream
from serving.servers.routers.completions_cost import CostTracker, PricingLookup
from serving.servers.routers.completions_logging import CompletionsLogger
from serving.servers.routers.completions_stream import StreamSession
from serving.servers.routers.routing_info import RoutingInfo
from serving.servers.streaming_response import await_cancelled_reader
from serving.stream import StreamQueue, pump_stream
from serving.utils import context as req_ctx
from tests.fixtures.routing_runtime import (
    CHAT_PATH,
    KEY,
    MESSAGES_PATH,
    MODEL_ID,
    ControlledAdapter,
    FakeConfigStore,
    FakeOperationalStore,
    FakeSyncPool,
    InMemoryVersionedRoutingDB,
    bind_versioned_reconciler,
    chat_request,
    make_default_world,
    seed_cloud_candidate,
)

pytestmark = pytest.mark.unit


class _ForbiddenMirrorMapping(Mapping[str, Any]):
    """Read/write-forbidden stand-in proving production readers ignore legacy mirror maps."""

    def __init__(self, label: str) -> None:
        self._label = label

    def _boom(self, op: str) -> Any:
        raise AssertionError(f"Legacy mirror {self._label!r} must not be accessed ({op})")

    def __getitem__(self, key: str) -> Any:
        return self._boom(f"__getitem__({key!r})")

    def __setitem__(self, key: str, value: Any) -> None:
        self._boom(f"__setitem__({key!r})")

    def __iter__(self) -> Any:
        return self._boom("__iter__")

    def __len__(self) -> int:
        return self._boom("__len__")

    def get(self, key: str, default: Any = None) -> Any:
        return self._boom(f"get({key!r})")

    def items(self) -> Any:
        return self._boom("items")

    def values(self) -> Any:
        return self._boom("values")

    def keys(self) -> Any:
        return self._boom("keys")


def _make_adapter(
    model_id: str,
    route_id: str,
    port: int,
    *,
    provider: str = "openai_compat",
    display_name: str | None = None,
) -> ControlledAdapter:
    meta: dict[str, Any] = {
        "route_id": route_id,
        "upstream_provider": provider,
        "route_provider": provider,
        "key_provider": provider,
        "adapter_kind": "openai_compat",
    }
    if display_name is not None:
        meta[DISPLAY_NAME_METADATA_KEY] = display_name
    cfg = ModelConfig(
        id=model_id,
        name=model_id,
        provider=provider,
        base_url=f"http://127.0.0.1:{port}/v1",
        api_key=KEY,
        model_type="chat",
        endpoint_id=f"{model_id}:{route_id}",
        deployment_type="provider_api",
        pricing={"prompt": "1.0", "completion": "2.0"},
        context_length=8192,
        max_output_length=1024,
        supports_tools=True,
        route_metadata=meta,
    )
    return ControlledAdapter(cfg)


class _TrackingManagedRouter(FixedRouter, ManagedRouter):
    """Minimal ManagedRouter tracking maintenance pause and stop order."""

    def __init__(self, events: list[str], label: str) -> None:
        super().__init__()
        self._events = events
        self._label = label
        self.pause_calls = 0
        self.stop_calls = 0
        self.observations: list[Any] = []

    def record_observation(self, obs: Any) -> None:
        self.observations.append(obs)
        self._events.append(f"{self._label}.record_observation")

    async def start(self) -> bool:
        return True

    async def pause_maintenance(self) -> None:
        self.pause_calls += 1
        self._events.append(f"{self._label}.pause_maintenance")

    async def stop(self) -> None:
        self.stop_calls += 1
        self._events.append(f"{self._label}.stop")


def _build_bundle(
    model_id: str,
    adapter: ControlledAdapter,
    *,
    router: FixedRouter | None = None,
    revision: int = 1,
    origin: str = "runtime",
) -> PublishedModelBundle:
    route_id = (adapter.config.route_metadata or {}).get("route_id", "r1")
    route = RouteConfig(
        adapters=[(adapter, 1.0)],
        canonical_model_id=model_id,
        required_role="free",
    )
    table = router if router is not None else FixedRouter()
    table.register_route(model_id, [(adapter, 1.0)], required_role="free")
    ep_spec = spec_from_existing_adapter(
        model_id=model_id,
        model_type="chat",
        route_id=route_id,
        endpoint_id=adapter.config.endpoint_id,
        weight=1.0,
        adapter=adapter,
        origin="catalog" if origin == "catalog" else "runtime_candidate",
    )
    compiled = CompiledEndpoint(
        spec=ep_spec,
        fingerprint=ep_spec.adapter_fingerprint(),
        adapter=adapter,
        reused=False,
    )
    return PublishedModelBundle(
        model_id=model_id,
        model_type="chat",
        origin="catalog" if origin == "catalog" else "runtime",
        aliases=(),
        required_role="free",
        strategy="fixed",
        stamp=SnapshotStamp(
            epoch="boot" if origin == "catalog" else "0123456789abcdef",
            model_revision=revision,
            provider_revision=1,
            routewise_defaults_revision=0,
        ),
        endpoints=(compiled,),
        route=route,
        route_table=table,
        router=table,
    )


@pytest.mark.asyncio
async def test_shutdown_drain_timeout_aborts_inflight_stream_and_preserves_final_log_and_spend_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When Phase 1 lease drain times out, shutdown aborts remaining in-flight leased streams
    and lets them run final logging and spend recording BEFORE stopping CompletionsLogger,
    flushing SpendLedger, stopping routers/adapters, or closing stores and HTTP clients.
    """
    events: list[str] = []
    written_logs: list[dict[str, Any]] = []
    flushed_costs: list[float] = []

    class _RecordingLogStore:
        def __init__(self) -> None:
            self.closed = False

        async def log_request(self, **kwargs: Any) -> None:
            assert not self.closed, "log_store.cleanup() ran before final log row persisted"
            written_logs.append(dict(kwargs))
            events.append("log_store.log_request")

        async def cleanup(self) -> None:
            self.closed = True
            events.append("log_store.cleanup")

    class _RecordingOpStore:
        atomic_cost_increments = True

        def __init__(self) -> None:
            self.closed = False

        async def increment_user_costs(self, increments: Any) -> None:
            assert not self.closed, "operational_store.cleanup() ran before spend flush"
            for inc in increments:
                flushed_costs.append(
                    float(inc.cost_amount if inc.cost_amount is not None else inc.cost_usd)
                )
            events.append("op_store.increment_user_costs")

        async def cleanup(self) -> None:
            self.closed = True
            events.append("op_store.cleanup")

    log_store = _RecordingLogStore()
    op_store = _RecordingOpStore()
    completions_logger = CompletionsLogger(log_store=log_store)
    orig_logger_stop = completions_logger.stop

    async def _traced_logger_stop(*args: Any, **kwargs: Any) -> Any:
        events.append("completions_logger.stop.begin")
        try:
            return await orig_logger_stop(*args, **kwargs)
        finally:
            events.append("completions_logger.stop.end")

    monkeypatch.setattr(completions_logger, "stop", _traced_logger_stop)
    monkeypatch.setattr(bootstrap, "_LIVE_CONFIG_STOP_SECONDS", 0.05)
    monkeypatch.setattr(bootstrap.live_config.COORDINATOR, "stop", AsyncMock())
    monkeypatch.setattr(bootstrap.email_scheduler, "stop_scheduler", lambda: None)
    monkeypatch.setattr(bootstrap, "flush_settling", AsyncMock())
    monkeypatch.setattr(bootstrap.alert_history_runtime, "stop_runtime", AsyncMock())
    monkeypatch.setattr(bootstrap, "close_nimbus_lease_clients", AsyncMock())

    async def _traced_http_close() -> None:
        events.append("http_client.close")

    monkeypatch.setattr(bootstrap.AsyncHTTPClient.shared(), "close", _traced_http_close)

    live_table = LiveRoutingTable()
    adapter = _make_adapter("stream-shutdown-model", "r1", 15101)
    orig_aclose = adapter.aclose

    async def _traced_aclose() -> None:
        events.append("adapter.aclose")
        await orig_aclose()

    adapter.aclose = _traced_aclose  # type: ignore[method-assign]
    managed_router = _TrackingManagedRouter(events, "managed_router")
    bundle = _build_bundle("stream-shutdown-model", adapter, router=managed_router, revision=1)
    live_table.publish(bundle)

    services = AppServices(
        router=FixedRouter(),
        live_routing_table=live_table,
        completions_logger=completions_logger,
        log_store=log_store,
        operational_store=op_store,
        managed_routers=[managed_router],
    )

    stream_started = asyncio.Event()
    never_unblocks = asyncio.Event()

    async def _stalled_upstream() -> AsyncIterator[str]:
        yield "chunk-1"
        await never_unblocks.wait()
        yield "chunk-2"

    async def _inflight_stream_request() -> None:
        execution = checkout_model(
            "stream-shutdown-model", router_exec=services.router, app_services=services
        )
        assert execution._lease is not None
        wrapped = wrap_stream_with_bundle_lease(_stalled_upstream(), execution._lease)
        try:
            first = await wrapped.__anext__()
            assert first == "chunk-1"
            stream_started.set()
            with contextlib.suppress(StopAsyncIteration):
                await wrapped.__anext__()
        finally:
            with contextlib.suppress(Exception):
                await wrapped.aclose()
            # Record final stream completion/cancellation row and spend before releasing lease.
            events.append("stream.finally.record")
            spend_ledger.ledger_for(op_store).record("u-shutdown", 0.042, api_key_id=7)
            completions_logger.schedule_log(
                "req-shutdown-final",
                {
                    "request_id": "req-shutdown-final",
                    "model_id": "stream-shutdown-model",
                    "provider": "openai_compat",
                    "status_code": 200,
                    "user_id": "u-shutdown",
                },
            )
            execution.release()

    stream_task = asyncio.create_task(_inflight_stream_request())
    await asyncio.wait_for(stream_started.wait(), timeout=2.0)
    assert bundle.active_leases == 1

    await asyncio.wait_for(bootstrap.shutdown(services), timeout=3.0)
    try:
        assert stream_task.done(), (
            "shutdown must abort/finish stalled leased stream before teardown"
        )
        with contextlib.suppress(asyncio.CancelledError):
            await stream_task
    finally:
        if not stream_task.done():
            stream_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stream_task

    # Final log row and spend survived shutdown; lease drained cleanly; adapter/router closed once.
    assert any(row.get("request_id") == "req-shutdown-final" for row in written_logs)
    assert flushed_costs == [pytest.approx(0.042)]
    assert bundle.active_leases == 0
    assert bundle.drained is True
    assert adapter.aclose_calls == 1
    assert managed_router.stop_calls == 1

    # Strict teardown ordering: stream finally -> logger stop -> spend flush -> router/adapter -> stores -> http.
    idx_stream_finally = events.index("stream.finally.record")
    idx_log_stop = events.index("completions_logger.stop.begin")
    idx_log_write = events.index("log_store.log_request")
    idx_cost_flush = events.index("op_store.increment_user_costs")
    idx_router_stop = events.index("managed_router.stop")
    idx_adapter_close = events.index("adapter.aclose")
    idx_log_cleanup = events.index("log_store.cleanup")
    idx_op_cleanup = events.index("op_store.cleanup")
    idx_http_close = events.index("http_client.close")
    assert idx_stream_finally < idx_log_stop
    assert idx_log_write < idx_log_cleanup
    assert idx_cost_flush < idx_op_cleanup
    assert idx_router_stop < idx_log_cleanup
    assert idx_adapter_close < idx_log_cleanup
    assert idx_op_cleanup < idx_http_close


@pytest.mark.asyncio
async def test_boot_seeded_baseline_adapter_unregisters_and_closes_once_on_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unchanged boot-seeded baseline adapter must close once, unregister from dynamic_keys,
    and drop all global strong references on shutdown.
    """
    provider = "boot_baseline_unchanged_prov"
    monkeypatch.setattr(bootstrap.live_config.COORDINATOR, "stop", AsyncMock())
    monkeypatch.setattr(bootstrap.email_scheduler, "stop_scheduler", lambda: None)
    monkeypatch.setattr(bootstrap, "flush_settling", AsyncMock())
    monkeypatch.setattr(bootstrap.alert_history_runtime, "stop_runtime", AsyncMock())
    monkeypatch.setattr(bootstrap, "close_nimbus_lease_clients", AsyncMock())
    monkeypatch.setattr(bootstrap.AsyncHTTPClient.shared(), "close", AsyncMock())

    services, db, _op_store, _ = make_default_world()
    adapter = _make_adapter("boot-unchanged", "r-boot", 15111, provider=provider)
    adapter_ref = weakref.ref(adapter)
    dynamic_keys.register_adapter_for_provider(provider, adapter)
    services.router.register_route("boot-unchanged", [(adapter, 1.0)], required_role="free")
    inputs = capture_catalog_inputs(
        services.router, model_router_registry=services.model_router_registry
    )
    bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
        catalog_inputs=inputs,
        seed=True,
    )
    assert adapter in dynamic_keys._adapters_by_provider.get(provider, [])

    await bootstrap.shutdown(services)

    assert adapter.aclose_calls == 1
    assert adapter not in dynamic_keys._adapters_by_provider.get(provider, [])
    del adapter, inputs, services
    gc.collect()
    assert adapter_ref() is None


@pytest.mark.asyncio
async def test_replaced_boot_baseline_adapter_stays_open_during_uptime_and_closes_once_on_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replacing a boot-seeded model with V2 keeps the baseline adapter open during uptime
    for rollback, then closes and unregisters BOTH V2 and the detached baseline once at shutdown.
    """
    provider = "boot_baseline_replaced_prov"
    monkeypatch.setattr(bootstrap.live_config.COORDINATOR, "stop", AsyncMock())
    monkeypatch.setattr(bootstrap.email_scheduler, "stop_scheduler", lambda: None)
    monkeypatch.setattr(bootstrap, "flush_settling", AsyncMock())
    monkeypatch.setattr(bootstrap.alert_history_runtime, "stop_runtime", AsyncMock())
    monkeypatch.setattr(bootstrap, "close_nimbus_lease_clients", AsyncMock())
    monkeypatch.setattr(bootstrap.AsyncHTTPClient.shared(), "close", AsyncMock())

    services, db, _, _ = make_default_world()
    boot_adapter = _make_adapter("boot-replaced", "r-boot", 15112, provider=provider)
    dynamic_keys.register_adapter_for_provider(provider, boot_adapter)
    services.router.register_route("boot-replaced", [(boot_adapter, 1.0)], required_role="free")
    inputs = capture_catalog_inputs(
        services.router, model_router_registry=services.model_router_registry
    )
    reconciler = bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
        catalog_inputs=inputs,
        seed=True,
    )

    # Replace boot bundle with a V2 bundle that uses a new adapter.
    v2_adapter = _make_adapter("boot-replaced", "r-v2", 15113, provider=provider)
    dynamic_keys.register_adapter_for_provider(provider, v2_adapter)
    v2_bundle = _build_bundle("boot-replaced", v2_adapter, revision=2)
    services.live_routing_table.publish(v2_bundle)
    await services.live_routing_table.await_drain_tasks()

    # During normal uptime, the catalog baseline stays alive for rollback.
    assert boot_adapter.aclose_calls == 0
    assert v2_adapter.aclose_calls == 0
    assert reconciler.live_table.resolve("boot-replaced") is v2_bundle

    # On shutdown, BOTH the live V2 adapter and the detached boot baseline close once & unregister.
    await bootstrap.shutdown(services)
    assert v2_adapter.aclose_calls == 1
    assert boot_adapter.aclose_calls == 1
    assert v2_adapter not in dynamic_keys._adapters_by_provider.get(provider, [])
    assert boot_adapter not in dynamic_keys._adapters_by_provider.get(provider, [])


@pytest.mark.asyncio
async def test_shutdown_with_active_boot_lease_defers_baseline_adapter_close_until_release() -> (
    None
):
    """When a boot-seeded bundle still holds a lease during shutdown retirement, its baseline
    adapter stays open until that last lease releases, then closes and unregisters exactly once.
    """
    provider = "boot_baseline_leased_prov"
    services, db, _op_store, _ = make_default_world()
    boot_adapter = _make_adapter("boot-leased", "r-boot", 15114, provider=provider)
    dynamic_keys.register_adapter_for_provider(provider, boot_adapter)
    services.router.register_route("boot-leased", [(boot_adapter, 1.0)], required_role="free")
    inputs = capture_catalog_inputs(
        services.router, model_router_registry=services.model_router_registry
    )
    reconciler = bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
        catalog_inputs=inputs,
        seed=True,
    )

    execution = checkout_model("boot-leased", router_exec=services.router, app_services=services)
    assert execution.bundle is not None and execution.bundle.active_leases == 1

    reconciler.release_catalog_seeds_for_shutdown()
    services.live_routing_table.retire_idle_routers_for_shutdown()
    await services.live_routing_table.await_drain_tasks()
    # Still leased -> must NOT close or unregister yet.
    assert boot_adapter.aclose_calls == 0
    assert boot_adapter in dynamic_keys._adapters_by_provider.get(provider, [])

    execution.release()
    await services.live_routing_table.await_drain_tasks()
    assert boot_adapter.aclose_calls == 1
    assert boot_adapter not in dynamic_keys._adapters_by_provider.get(provider, [])


@pytest.mark.asyncio
async def test_in_process_restart_purges_prior_boot_baseline_adapters_without_affecting_new_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An in-process boot -> shutdown -> boot cycle closes and unregisters gen-1 baseline
    adapters while keeping gen-2 baseline adapters active and registered.
    """
    provider = "boot_baseline_restart_prov"
    monkeypatch.setattr(bootstrap.live_config.COORDINATOR, "stop", AsyncMock())
    monkeypatch.setattr(bootstrap.email_scheduler, "stop_scheduler", lambda: None)
    monkeypatch.setattr(bootstrap, "flush_settling", AsyncMock())
    monkeypatch.setattr(bootstrap.alert_history_runtime, "stop_runtime", AsyncMock())
    monkeypatch.setattr(bootstrap, "close_nimbus_lease_clients", AsyncMock())
    monkeypatch.setattr(bootstrap.AsyncHTTPClient.shared(), "close", AsyncMock())

    # Generation 1 boot + shutdown
    services1, db1, _op1, _ = make_default_world()
    gen1_adapter = _make_adapter("restart-model", "r-g1", 15115, provider=provider)
    dynamic_keys.register_adapter_for_provider(provider, gen1_adapter)
    services1.router.register_route("restart-model", [(gen1_adapter, 1.0)], required_role="free")
    inputs1 = capture_catalog_inputs(
        services1.router, model_router_registry=services1.model_router_registry
    )
    bind_versioned_reconciler(
        services1,
        db1,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
        catalog_inputs=inputs1,
        seed=True,
    )
    await bootstrap.shutdown(services1)
    assert gen1_adapter.aclose_calls == 1
    assert gen1_adapter not in dynamic_keys._adapters_by_provider.get(provider, [])

    # Generation 2 boot in the same process
    services2, db2, _op2, _ = make_default_world()
    gen2_adapter = _make_adapter("restart-model", "r-g2", 15116, provider=provider)
    dynamic_keys.register_adapter_for_provider(provider, gen2_adapter)
    services2.router.register_route("restart-model", [(gen2_adapter, 1.0)], required_role="free")
    inputs2 = capture_catalog_inputs(
        services2.router, model_router_registry=services2.model_router_registry
    )
    bind_versioned_reconciler(
        services2,
        db2,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
        catalog_inputs=inputs2,
        seed=True,
    )
    assert gen2_adapter.aclose_calls == 0
    assert gen2_adapter in dynamic_keys._adapters_by_provider.get(provider, [])
    assert services2.live_routing_table.resolve("restart-model") is not None

    # Clean up gen-2 registration so global dynamic_keys stays clean for other tests.
    await bootstrap.shutdown(services2)
    assert gen2_adapter.aclose_calls == 1
    assert gen2_adapter not in dynamic_keys._adapters_by_provider.get(provider, [])


@pytest.mark.asyncio
async def test_provider_display_names_and_admin_views_use_live_table_ignoring_mirrors() -> None:
    """Admin provider stats, observability, and token usage endpoints (and provider_display_names)
    resolve Primary catalog display names from LiveRoutingTable by default, ignoring empty,
    poisoned, or forbidden mirrors, dropping retired models, and preserving standalone router fallback.
    """
    provider_label = "primary_vendor_pr5b"
    live_table = LiveRoutingTable()
    live_adapter = _make_adapter(
        "display-model",
        "r-primary",
        15121,
        provider=provider_label,
        display_name="Primary Live Label",
    )
    live_bundle = _build_bundle("display-model", live_adapter, revision=1)
    live_table.publish(live_bundle)

    op_store = MagicMock()
    op_store.list_settings = AsyncMock(return_value=[])
    shared_router = FixedRouter()
    services = AppServices(
        router=shared_router,
        live_routing_table=live_table,
        operational_store=op_store,
    )

    # 1. Empty mirror: must still resolve "Primary Live Label" from LiveRoutingTable.
    assert (await provider_display_names(services)).get(provider_label) == "Primary Live Label"

    # 2. Poisoned mirror: must ignore wrong display name in services.router.routes.
    poison_adapter = _make_adapter(
        "display-model",
        "r-poison",
        15122,
        provider=provider_label,
        display_name="Poisoned Stale Label",
    )
    shared_router.register_route("display-model", [(poison_adapter, 1.0)], required_role="free")
    assert (await provider_display_names(services)).get(provider_label) == "Primary Live Label"

    # 3. ForbiddenMirrorMapping: all 3 Admin endpoints succeed and report "Primary Live Label".
    shared_router.routes = _ForbiddenMirrorMapping("router.routes")  # type: ignore[assignment]

    class _FakePool:
        @contextlib.asynccontextmanager
        async def acquire(self) -> AsyncIterator[Any]:
            yield self

        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            if "SELECT DISTINCT provider, model_id" in sql:
                return [{"provider": provider_label, "model_id": "display-model"}]
            if "SELECT DISTINCT provider FROM provider_hourly_stats" in sql:
                return [{"provider": provider_label}]
            if "GROUP BY provider, model_id" in sql:
                return [
                    {
                        "provider": provider_label,
                        "model_id": "display-model",
                        "input_tokens": 100,
                        "output_tokens": 50,
                        "cached_tokens": 0,
                        "reasoning_tokens": 0,
                        "cost_usd": 0.01,
                        "cost_amount": 0.01,
                        "request_count": 2,
                    }
                ]
            return []

        async def fetchrow(self, _sql: str, *args: Any) -> dict[str, Any]:
            return {
                "request_count": 2,
                "error_count": 0,
                "rate_limited_count": 0,
                "timeout_count": 0,
                "server_error_count": 0,
                "cache_eligible_count": 0,
                "cache_hit_count": 0,
                "input_tokens": 100,
                "cache_eligible_input_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
            }

    app = FastAPI()
    app.state.services = services
    app.include_router(admin_providers.router)
    app.dependency_overrides[get_services] = lambda: services
    app.dependency_overrides[get_db_pool] = lambda: _FakePool()
    app.dependency_overrides[verify_admin_access] = lambda: "admin-1"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        stats_resp = await client.get(
            "/admin/api/provider-stats",
            params={"provider": provider_label, "model_id": "__all__"},
        )
        assert stats_resp.status_code == 200, stats_resp.text
        assert stats_resp.json()["provider_display_names"][provider_label] == "Primary Live Label"

        obs_resp = await client.get(
            "/admin/api/provider-observability", params={"provider": provider_label}
        )
        assert obs_resp.status_code == 200, obs_resp.text
        assert obs_resp.json()["provider_display_name"] == "Primary Live Label"

        usage_resp = await client.get("/admin/api/provider-token-usage", params={"range": "24h"})
        assert usage_resp.status_code == 200, usage_resp.text
        assert usage_resp.json()["rows"][0]["provider_display_name"] == "Primary Live Label"

    # 4. After retiring the model, its route-level display name disappears.
    live_table.retire("display-model")
    await live_table.await_drain_tasks()
    assert provider_label not in (await provider_display_names(services))

    # 5. Standalone injected router with no active LiveRoutingTable preserves fallback behavior.
    standalone_router = FixedRouter()
    standalone_router.register_route(
        "standalone-m",
        [
            (
                _make_adapter(
                    "standalone-m",
                    "r-s",
                    15123,
                    provider="standalone_prov",
                    display_name="Standalone Router Name",
                ),
                1.0,
            )
        ],
        required_role="free",
    )
    standalone_services = AppServices(
        router=standalone_router,
        live_routing_table=LiveRoutingTable(),
        operational_store=op_store,
    )
    assert (await provider_display_names(standalone_services)).get(
        "standalone_prov"
    ) == "Standalone Router Name"


@pytest.mark.asyncio
async def test_routing_sync_epoch_change_ignores_real_dict_router_routes_when_live_table_active() -> (
    None
):
    """On a database epoch change while LiveRoutingTable is active, RoutingSync._scope() must
    reconcile only known canonical models and DB scopes, never reading services.router.routes
    even when it is a genuine dict populated with stale model keys.
    """
    db = InMemoryVersionedRoutingDB(epoch="epoch-1111")
    db.keys["k-cloud"] = ("chutes", KEY, "active", "free")
    seed_cloud_candidate(db, model_id="active-sync-m", route_id="r1", port=15131)
    db.settings["model_router_strategy:active-sync-m"] = "fixed"
    db.settings["model_required_role:active-sync-m"] = "free"
    db.bump("active-sync-m")

    shared_router = FixedRouter()
    live_table = LiveRoutingTable()
    op_store = FakeOperationalStore(db)
    config_store = FakeConfigStore(db)
    services = AppServices(
        router=shared_router,
        live_routing_table=live_table,
        operational_store=op_store,
    )
    reconciler = RoutingReconciler(
        services,
        live_table=live_table,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
        catalog_inputs=(),
        seed=True,
    )
    services.routing_reconciler = reconciler

    # Attach a real dict subclass containing a stale ghost model key onto services.router.routes.
    class _PoisonedRoutesDict(dict):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.accessed = False

        def __iter__(self) -> Any:
            self.accessed = True
            return super().__iter__()

        def keys(self) -> Any:
            self.accessed = True
            return super().keys()

    ghost_adapter = _make_adapter("ghost-stale-model", "r-ghost", 15132)
    poisoned_routes = _PoisonedRoutesDict(
        {
            "ghost-stale-model": RouteConfig(
                adapters=[(ghost_adapter, 1.0)],
                canonical_model_id="ghost-stale-model",
                required_role="free",
            )
        }
    )
    assert isinstance(poisoned_routes, dict)
    shared_router.routes = poisoned_routes

    sync = RoutingSynchronizer(services, FakeSyncPool(db))
    # Attach config store so RoutingReconciler reads from our in-memory DB.
    from serving.config import app_config

    prev_store = app_config.attached_store()
    app_config.attach(config_store)
    try:
        assert await sync.refresh() is True
        assert live_table.resolve("active-sync-m") is not None
        assert live_table.resolve("ghost-stale-model") is None
        assert poisoned_routes.accessed is False

        # Rotate DB epoch so RoutingSync takes the epoch-changed branch in _scope().
        db.rotate_epoch("epoch-2222")
        observed_before = {"active-sync-m": db.revisions.get("active-sync-m", 0)}
        sync.checked = type(sync.version)(epoch="epoch-2222", revision=db.revision)  # type: ignore[arg-type]
        scope = sync._scope(observed_before)
        assert "ghost-stale-model" not in scope
        assert poisoned_routes.accessed is False

        # Full refresh across epoch change also never touches ghost-stale-model or router.routes.
        assert await sync.refresh() is True
        assert live_table.resolve("ghost-stale-model") is None
        assert "ghost-stale-model" not in reconciler.known_canonical_models()
        assert poisoned_routes.accessed is False
    finally:
        app_config.attach(prev_store)


@pytest.mark.asyncio
async def test_shutdown_real_sse_delayed_upstream_aclose_past_abort_grace_preserves_log_and_spend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a real SSE ChatStream + pump_stream upstream aclose() takes longer than the initial
    abort grace period, shutdown keeps CompletionsLogger and SpendLedger open long enough for
    aclose() to finish and StreamSession._finalize_cancelled() to persist the 499 log and spend.
    """
    events: list[str] = []
    written_logs: list[dict[str, Any]] = []
    flushed_costs: list[float] = []

    class _RecordingLogStore:
        def __init__(self) -> None:
            self.closed = False

        async def log_request(self, **kwargs: Any) -> None:
            assert not self.closed, "log_store.cleanup() ran before delayed SSE log row persisted"
            written_logs.append(dict(kwargs))
            events.append("log_store.log_request")

        async def cleanup(self) -> None:
            self.closed = True
            events.append("log_store.cleanup")

    class _RecordingOpStore:
        atomic_cost_increments = True

        def __init__(self) -> None:
            self.closed = False

        async def increment_user_costs(self, increments: Any) -> None:
            assert not self.closed, "operational_store.cleanup() ran before spend flush"
            for inc in increments:
                flushed_costs.append(
                    float(inc.cost_amount if inc.cost_amount is not None else inc.cost_usd)
                )
            events.append("op_store.increment_user_costs")

        async def cleanup(self) -> None:
            self.closed = True
            events.append("op_store.cleanup")

    log_store = _RecordingLogStore()
    op_store = _RecordingOpStore()
    completions_logger = CompletionsLogger(log_store=log_store)
    orig_logger_stop = completions_logger.stop

    async def _traced_logger_stop(*args: Any, **kwargs: Any) -> Any:
        events.append("completions_logger.stop.begin")
        try:
            return await orig_logger_stop(*args, **kwargs)
        finally:
            events.append("completions_logger.stop.end")

    monkeypatch.setattr(completions_logger, "stop", _traced_logger_stop)
    monkeypatch.setattr(bootstrap, "_LIVE_CONFIG_STOP_SECONDS", 0.05)
    monkeypatch.setattr(bootstrap.live_config.COORDINATOR, "stop", AsyncMock())
    monkeypatch.setattr(bootstrap.email_scheduler, "stop_scheduler", lambda: None)
    monkeypatch.setattr(bootstrap, "flush_settling", AsyncMock())
    monkeypatch.setattr(bootstrap.alert_history_runtime, "stop_runtime", AsyncMock())
    monkeypatch.setattr(bootstrap, "close_nimbus_lease_clients", AsyncMock())
    monkeypatch.setattr(bootstrap.AsyncHTTPClient.shared(), "close", AsyncMock())

    live_table = LiveRoutingTable()
    adapter = _make_adapter("sse-delayed-close-m", "r1", 15141)
    managed_router = _TrackingManagedRouter(events, "managed_router")
    bundle = _build_bundle("sse-delayed-close-m", adapter, router=managed_router, revision=1)
    live_table.publish(bundle)

    services = AppServices(
        router=FixedRouter(),
        live_routing_table=live_table,
        completions_logger=completions_logger,
        log_store=log_store,
        operational_store=op_store,
        managed_routers=[managed_router],
    )
    pricing_lookup = PricingLookup(router=services.router, live_table=live_table)
    cost_tracker = CostTracker(op_store=op_store, pricing=pricing_lookup)

    first_frame_seen = asyncio.Event()
    never_unblocks = asyncio.Event()
    upstream_aclose_completed = False

    async def _delayed_close_upstream() -> AsyncIterator[dict[str, Any]]:
        nonlocal upstream_aclose_completed
        dispatch_watch.report_sent()
        try:
            yield {
                "choices": [],
                "_routing": {
                    "provider": "openai_compat",
                    "endpoint_id": adapter.config.endpoint_id,
                    "base_url": adapter.config.base_url,
                    "pricing": {"prompt": "1.0", "completion": "2.0"},
                },
            }
            yield {
                "id": "chatcmpl-delayed-close",
                "object": "chat.completion.chunk",
                "choices": [
                    {"index": 0, "delta": {"content": "hello world"}, "finish_reason": None}
                ],
            }
            await never_unblocks.wait()
        finally:
            # Exceeds the 0.05s initial abort grace window (Wait #2) before reader_task exits.
            await asyncio.sleep(0.18)
            upstream_aclose_completed = True
            events.append("upstream.aclose.done")

    async def _sse_request_task() -> None:
        execution = checkout_model(
            "sse-delayed-close-m", router_exec=services.router, app_services=services
        )
        adapter_chunks = execution.wrap_stream(_delayed_close_upstream())
        session = StreamSession(
            routing=RoutingInfo(request_id="req-sse-delayed-close", model="sse-delayed-close-m"),
            model="sse-delayed-close-m",
            messages=[{"role": "user", "content": "Say hello"}],
            params={"stream": True},
            request_id="req-sse-delayed-close",
            start_time=time.time(),
            request_headers={},
            metadata={},
            user_id="u-sse-delayed",
            is_synthetic_probe=False,
            suppress_synthetic_logging=False,
            log_store=log_store,
            active_router=managed_router,
            cost_tracker=cost_tracker,
            completions_logger=completions_logger,
            pricing_lookup=pricing_lookup,
            get_adapter_config_for_provider=lambda _p, _u: adapter.config,
        )
        chat_stream = ChatStream(
            session=session,
            adapter_chunks=adapter_chunks,
            buffered=False,
            request_id="req-sse-delayed-close",
            model="sse-delayed-close-m",
            request_headers={},
            provider_header=None,
        )
        execution.handoff(chat_stream)
        await chat_stream.prime()
        async for frame in chat_stream.frames():
            if "hello world" in str(frame):
                first_frame_seen.set()

    stream_task = asyncio.create_task(_sse_request_task())
    await asyncio.wait_for(first_frame_seen.wait(), timeout=2.0)
    assert bundle.active_leases == 1

    await asyncio.wait_for(bootstrap.shutdown(services), timeout=3.0)
    with contextlib.suppress(asyncio.CancelledError):
        await stream_task

    assert upstream_aclose_completed is True
    matching = [row for row in written_logs if row.get("request_id") == "req-sse-delayed-close"]
    assert len(matching) == 1, f"expected persisted 499 SSE log row, got {written_logs!r}"
    assert matching[0]["status_code"] == 499
    assert flushed_costs and sum(flushed_costs) > 0.0
    assert bundle.active_leases == 0
    assert bundle.drained is True
    assert adapter.aclose_calls == 1
    assert managed_router.stop_calls == 1
    assert events.index("upstream.aclose.done") < events.index("completions_logger.stop.begin")
    assert events.index("log_store.log_request") < events.index("log_store.cleanup")
    assert events.index("op_store.increment_user_costs") < events.index("op_store.cleanup")


@pytest.mark.asyncio
async def test_shutdown_real_sse_wedged_upstream_aclose_stays_bounded_and_preserves_log_and_spend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a real SSE upstream aclose() ignores cancellation and hangs indefinitely, shutdown
    remains bounded, interrupts the hung close after the close budget expires, still runs
    StreamSession._finalize_cancelled() before stopping loggers/ledgers, and drains the lease.
    """
    events: list[str] = []
    written_logs: list[dict[str, Any]] = []
    flushed_costs: list[float] = []

    class _RecordingLogStore:
        def __init__(self) -> None:
            self.closed = False

        async def log_request(self, **kwargs: Any) -> None:
            assert not self.closed, "log_store.cleanup() ran before wedged SSE log row persisted"
            written_logs.append(dict(kwargs))
            events.append("log_store.log_request")

        async def cleanup(self) -> None:
            self.closed = True
            events.append("log_store.cleanup")

    class _RecordingOpStore:
        atomic_cost_increments = True

        def __init__(self) -> None:
            self.closed = False

        async def increment_user_costs(self, increments: Any) -> None:
            assert not self.closed, "operational_store.cleanup() ran before spend flush"
            for inc in increments:
                flushed_costs.append(
                    float(inc.cost_amount if inc.cost_amount is not None else inc.cost_usd)
                )
            events.append("op_store.increment_user_costs")

        async def cleanup(self) -> None:
            self.closed = True
            events.append("op_store.cleanup")

    log_store = _RecordingLogStore()
    op_store = _RecordingOpStore()
    completions_logger = CompletionsLogger(log_store=log_store)
    monkeypatch.setattr(bootstrap, "_LIVE_CONFIG_STOP_SECONDS", 0.05)
    monkeypatch.setattr(bootstrap.live_config.COORDINATOR, "stop", AsyncMock())
    monkeypatch.setattr(bootstrap.email_scheduler, "stop_scheduler", lambda: None)
    monkeypatch.setattr(bootstrap, "flush_settling", AsyncMock())
    monkeypatch.setattr(bootstrap.alert_history_runtime, "stop_runtime", AsyncMock())
    monkeypatch.setattr(bootstrap, "close_nimbus_lease_clients", AsyncMock())
    monkeypatch.setattr(bootstrap.AsyncHTTPClient.shared(), "close", AsyncMock())

    live_table = LiveRoutingTable()
    adapter = _make_adapter("sse-wedged-close-m", "r1", 15142)
    managed_router = _TrackingManagedRouter(events, "managed_router")
    bundle = _build_bundle("sse-wedged-close-m", adapter, router=managed_router, revision=1)
    live_table.publish(bundle)

    services = AppServices(
        router=FixedRouter(),
        live_routing_table=live_table,
        completions_logger=completions_logger,
        log_store=log_store,
        operational_store=op_store,
        managed_routers=[managed_router],
    )
    pricing_lookup = PricingLookup(router=services.router, live_table=live_table)
    cost_tracker = CostTracker(op_store=op_store, pricing=pricing_lookup)

    first_frame_seen = asyncio.Event()
    never_unblocks = asyncio.Event()
    aclose_entered = asyncio.Event()
    wedge_release = asyncio.Event()

    class _WedgedAcloseStream:
        """Async iterator whose __anext__ cancels cleanly while aclose() wedges indefinitely."""

        def __init__(self) -> None:
            self._step = 0

        def __aiter__(self) -> _WedgedAcloseStream:
            return self

        async def __anext__(self) -> dict[str, Any]:
            if self._step == 0:
                self._step = 1
                dispatch_watch.report_sent()
                return {
                    "choices": [],
                    "_routing": {
                        "provider": "openai_compat",
                        "endpoint_id": adapter.config.endpoint_id,
                        "base_url": adapter.config.base_url,
                        "pricing": {"prompt": "1.0", "completion": "2.0"},
                    },
                }
            if self._step == 1:
                self._step = 2
                return {
                    "id": "chatcmpl-wedged-close",
                    "object": "chat.completion.chunk",
                    "choices": [
                        {"index": 0, "delta": {"content": "partial"}, "finish_reason": None}
                    ],
                }
            await never_unblocks.wait()
            raise StopAsyncIteration

        async def aclose(self) -> None:
            aclose_entered.set()
            while not wedge_release.is_set():
                with contextlib.suppress(asyncio.CancelledError):
                    await wedge_release.wait()

    async def _sse_request_task() -> None:
        execution = checkout_model(
            "sse-wedged-close-m", router_exec=services.router, app_services=services
        )
        adapter_chunks = execution.wrap_stream(_WedgedAcloseStream())
        session = StreamSession(
            routing=RoutingInfo(request_id="req-sse-wedged-close", model="sse-wedged-close-m"),
            model="sse-wedged-close-m",
            messages=[{"role": "user", "content": "Say partial"}],
            params={"stream": True},
            request_id="req-sse-wedged-close",
            start_time=time.time(),
            request_headers={},
            metadata={},
            user_id="u-sse-wedged",
            is_synthetic_probe=False,
            suppress_synthetic_logging=False,
            log_store=log_store,
            active_router=managed_router,
            cost_tracker=cost_tracker,
            completions_logger=completions_logger,
            pricing_lookup=pricing_lookup,
            get_adapter_config_for_provider=lambda _p, _u: adapter.config,
        )
        chat_stream = ChatStream(
            session=session,
            adapter_chunks=adapter_chunks,
            buffered=False,
            request_id="req-sse-wedged-close",
            model="sse-wedged-close-m",
            request_headers={},
            provider_header=None,
        )
        execution.handoff(chat_stream)
        await chat_stream.prime()
        async for frame in chat_stream.frames():
            if "partial" in str(frame):
                first_frame_seen.set()

    stream_task = asyncio.create_task(_sse_request_task())
    try:
        await asyncio.wait_for(first_frame_seen.wait(), timeout=2.0)
        assert bundle.active_leases == 1

        t0 = time.monotonic()
        await asyncio.wait_for(bootstrap.shutdown(services), timeout=2.5)
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0
        assert aclose_entered.is_set()

        done, _ = await asyncio.wait({stream_task}, timeout=1.0)
        assert stream_task in done

        matching = [row for row in written_logs if row.get("request_id") == "req-sse-wedged-close"]
        assert len(matching) == 1, f"expected persisted 499 SSE log row, got {written_logs!r}"
        assert matching[0]["status_code"] == 499
        assert flushed_costs and sum(flushed_costs) > 0.0
        assert bundle.active_leases == 0
        assert bundle.drained is True
    finally:
        never_unblocks.set()
        wedge_release.set()
        if not stream_task.done():
            stream_task.cancel()
        await asyncio.wait({stream_task}, timeout=1.0)
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_shutdown_cancels_routewise_hedged_loser_cleanup_task_after_parent_stream_exits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When RouteWise HedgedAdapter forks a bundle lease before spawning a loser cleanup task
    (both losing primary and losing backup), shutdown must locate and cancel the spawned cleanup
    task even after the parent winning stream task has already finished, while preserving V1
    cost, log, and RoutingObservation ordering across a hot reload to V2.
    """
    events: list[str] = []
    written_logs: list[dict[str, Any]] = []
    flushed_costs: list[float] = []

    class _RecordingLogStore:
        def __init__(self) -> None:
            self.closed = False

        async def log_request(self, **kwargs: Any) -> None:
            assert not self.closed
            written_logs.append(dict(kwargs))
            events.append("log_store.log_request")

        async def cleanup(self) -> None:
            self.closed = True
            events.append("log_store.cleanup")

    class _RecordingOpStore:
        atomic_cost_increments = True

        def __init__(self) -> None:
            self.closed = False

        async def increment_user_costs(self, increments: Any) -> None:
            assert not self.closed
            for inc in increments:
                flushed_costs.append(
                    float(inc.cost_amount if inc.cost_amount is not None else inc.cost_usd)
                )
            events.append("op_store.increment_user_costs")

        async def cleanup(self) -> None:
            self.closed = True
            events.append("op_store.cleanup")

    class _StreamFuncAdapter(BaseAdapter):
        def __init__(self, config: ModelConfig, fn: Any) -> None:
            super().__init__(config)
            self._fn = fn

        async def chat_completion(self, messages: list[dict[str, Any]], **params: Any) -> Any:
            raise NotImplementedError

        async def stream_chat_completion(
            self, messages: list[dict[str, Any]], **params: Any
        ) -> AsyncIterator[Any]:
            async for item in self._fn():
                yield item

    log_store = _RecordingLogStore()
    op_store = _RecordingOpStore()
    completions_logger = CompletionsLogger(log_store=log_store)
    orig_logger_stop = completions_logger.stop

    async def _traced_logger_stop(*args: Any, **kwargs: Any) -> Any:
        events.append("completions_logger.stop.begin")
        try:
            return await orig_logger_stop(*args, **kwargs)
        finally:
            events.append("completions_logger.stop.end")

    monkeypatch.setattr(completions_logger, "stop", _traced_logger_stop)
    monkeypatch.setattr(bootstrap, "_LIVE_CONFIG_STOP_SECONDS", 0.05)
    monkeypatch.setattr(bootstrap.live_config.COORDINATOR, "stop", AsyncMock())
    monkeypatch.setattr(bootstrap.email_scheduler, "stop_scheduler", lambda: None)
    monkeypatch.setattr(bootstrap, "flush_settling", AsyncMock())
    monkeypatch.setattr(bootstrap.alert_history_runtime, "stop_runtime", AsyncMock())
    monkeypatch.setattr(bootstrap, "close_nimbus_lease_clients", AsyncMock())
    monkeypatch.setattr(bootstrap.AsyncHTTPClient.shared(), "close", AsyncMock())

    live_table = LiveRoutingTable()
    v1_adapter = _make_adapter("hedge-shutdown-m", "r-v1", 15143)
    v2_adapter = _make_adapter("hedge-shutdown-m", "r-v2", 15144)
    v1_router = _TrackingManagedRouter(events, "v1_router")
    v2_router = _TrackingManagedRouter(events, "v2_router")
    v1_bundle = _build_bundle("hedge-shutdown-m", v1_adapter, router=v1_router, revision=1)
    v2_bundle = _build_bundle("hedge-shutdown-m", v2_adapter, router=v2_router, revision=2)
    live_table.publish(v1_bundle)

    services = AppServices(
        router=FixedRouter(),
        live_routing_table=live_table,
        completions_logger=completions_logger,
        log_store=log_store,
        operational_store=op_store,
        managed_routers=[v1_router],
    )

    health = EndpointHealthRegistry()
    stalled_primary_never = asyncio.Event()
    stalled_backup_never = asyncio.Event()
    primary_res_released = 0
    backup_res_released = 0
    primary_cleanup_task: asyncio.Task[Any] | None = None
    backup_cleanup_task: asyncio.Task[Any] | None = None

    def _release_primary_res() -> None:
        nonlocal primary_res_released
        primary_res_released += 1
        events.append("hedge.primary_res.released")

    def _release_backup_res() -> None:
        nonlocal backup_res_released
        backup_res_released += 1
        events.append("hedge.backup_res.released")

    async def _stalled_loser_stream(ev: asyncio.Event) -> AsyncIterator[dict[str, Any]]:
        try:
            await ev.wait()
            yield {"choices": [{"delta": {"content": "never"}}]}
        finally:
            await ev.wait()

    async def _fast_winner_stream(text: str) -> AsyncIterator[dict[str, Any]]:
        yield {
            "id": "chatcmpl-hedge-win",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": "stop"}],
        }

    # Case 1: Backup wins -> _schedule_stream_primary_cleanup forks V1 lease and spawns cleanup task.
    async def _parent_backup_wins() -> None:
        nonlocal primary_cleanup_task
        execution = checkout_model(
            "hedge-shutdown-m", router_exec=services.router, app_services=services
        )
        assert execution._lease is not None
        primary_ad = _StreamFuncAdapter(
            v1_adapter.config, lambda: _stalled_loser_stream(stalled_primary_never)
        )
        backup_cfg = _make_adapter("hedge-shutdown-m", "r-v1-bak", 15145).config
        backup_ad = _StreamFuncAdapter(backup_cfg, lambda: _fast_winner_stream("backup-win"))
        hedged = HedgedAdapter(
            primary=primary_ad,
            event_sink=health,
            hedge_checkpoints_sec=(0.01,),
            checkpoint_backup_selector=lambda _elapsed, _ts: CheckpointBackupDispatch(
                backup=backup_ad,
                elapsed_sec=float(_elapsed),
                release=lambda: None,
            ),
            primary_release_handoff=lambda: _release_primary_res,
            fork_bundle_lease=execution._lease.fork,
        )
        chunks = []
        async for chunk in hedged.stream_chat_completion([{"role": "user", "content": "hi"}]):
            chunks.append(chunk)
        assert any("backup-win" in str(c) for c in chunks)
        primary_cleanup_task = hedged._stream_primary_cleanup_task
        # Hot-publish V2 while V1 request records its V1 cost, log, and observation.
        live_table.publish(v2_bundle)
        spend_ledger.ledger_for(op_store).record("u-hedge", 0.025, api_key_id=1)
        completions_logger.schedule_log(
            "req-hedge-v1-primary-loser",
            {
                "request_id": "req-hedge-v1-primary-loser",
                "model_id": "hedge-shutdown-m",
                "provider": "openai_compat",
                "status_code": 200,
                "user_id": "u-hedge",
            },
        )
        completions_logger.record_routing_observation(
            execution.active_router(),
            "hedge-shutdown-m",
            RoutingInfo(
                request_id="req-hedge-v1-primary-loser",
                model="hedge-shutdown-m",
                provider="openai_compat",
            ),
            request_id="req-hedge-v1-primary-loser",
            ttft_ms=10.0,
            total_latency_ms=20.0,
            prompt_tokens=10,
            completion_tokens=5,
            success=True,
        )
        execution.release()

    # Case 2: Primary wins after backup launched -> _schedule_stream_backup_cleanup forks V1 lease.
    async def _parent_primary_wins() -> None:
        nonlocal backup_cleanup_task
        # Fork directly from v1_bundle while V1 is retiring so both cleanup paths hold V1 leases.
        v1_lease = v1_bundle.try_fork_inflight_lease()
        assert v1_lease is not None
        backup_launched = asyncio.Event()

        async def _primary_waits_for_backup_then_wins() -> AsyncIterator[dict[str, Any]]:
            await asyncio.wait_for(backup_launched.wait(), timeout=2.0)
            yield {
                "id": "chatcmpl-hedge-primary-win",
                "object": "chat.completion.chunk",
                "choices": [
                    {"index": 0, "delta": {"content": "primary-win"}, "finish_reason": "stop"}
                ],
            }

        async def _stalled_backup_stream() -> AsyncIterator[dict[str, Any]]:
            backup_launched.set()
            try:
                await stalled_backup_never.wait()
                yield {"choices": [{"delta": {"content": "never"}}]}
            finally:
                await stalled_backup_never.wait()

        primary_ad = _StreamFuncAdapter(v1_adapter.config, _primary_waits_for_backup_then_wins)
        backup_cfg = _make_adapter("hedge-shutdown-m", "r-v1-bak2", 15146).config
        backup_ad = _StreamFuncAdapter(backup_cfg, _stalled_backup_stream)
        hedged = HedgedAdapter(
            primary=primary_ad,
            event_sink=health,
            hedge_checkpoints_sec=(0.01,),
            checkpoint_backup_selector=lambda _elapsed, _ts: CheckpointBackupDispatch(
                backup=backup_ad,
                elapsed_sec=float(_elapsed),
                release=_release_backup_res,
            ),
            fork_bundle_lease=v1_lease.fork,
        )
        chunks = []
        async for chunk in hedged.stream_chat_completion([{"role": "user", "content": "hi"}]):
            chunks.append(chunk)
        assert any("primary-win" in str(c) for c in chunks)
        backup_cleanup_task = hedged._stream_backup_cleanup_task
        v1_lease.release()

    parent1 = asyncio.create_task(_parent_backup_wins())
    await asyncio.wait_for(parent1, timeout=2.0)
    assert parent1.done()
    assert primary_cleanup_task is not None and not primary_cleanup_task.done()

    parent2 = asyncio.create_task(_parent_primary_wins())
    await asyncio.wait_for(parent2, timeout=2.0)
    assert parent2.done()
    assert backup_cleanup_task is not None and not backup_cleanup_task.done()

    # Both parent tasks have completely exited; only the 2 derived hedge cleanup tasks hold V1!
    assert v1_bundle.retired is True
    assert v1_bundle.active_leases == 2
    assert v1_router.stop_calls == 0

    try:
        await asyncio.wait_for(bootstrap.shutdown(services), timeout=2.5)
    finally:
        stalled_primary_never.set()
        stalled_backup_never.set()
        await asyncio.sleep(0.02)

    assert primary_cleanup_task.done()
    assert backup_cleanup_task.done()
    assert primary_res_released == 1
    assert backup_res_released == 1
    assert v1_bundle.active_leases == 0
    assert v1_bundle.drained is True
    assert v1_router.stop_calls == 1
    assert v2_router.stop_calls == 1
    assert v1_adapter.aclose_calls == 1
    assert len(v1_router.observations) == 1
    assert len(v2_router.observations) == 0
    assert any(row.get("request_id") == "req-hedge-v1-primary-loser" for row in written_logs)
    assert flushed_costs == [pytest.approx(0.025)]
    assert events.index("v1_router.record_observation") < events.index("v1_router.stop")
    assert events.index("hedge.primary_res.released") < events.index("v1_router.stop")
    assert events.index("hedge.backup_res.released") < events.index("v1_router.stop")
    assert events.index("v1_router.stop") < events.index("log_store.cleanup")
    assert events.index("log_store.log_request") < events.index("log_store.cleanup")
    assert events.index("op_store.increment_user_costs") < events.index("op_store.cleanup")
    assert events.index("completions_logger.stop.begin") < events.index("v2_router.stop")
    assert events.index("v2_router.stop") < events.index("log_store.cleanup")


@pytest.mark.asyncio
async def test_routing_sync_epoch_change_empty_catalog_after_seed_ignores_real_dict_router_routes() -> (
    None
):
    """After booting with an empty catalog and completing seed_from_services() against an empty
    DB (has_published_history=False, has_any_bundle=False), an epoch change must treat
    LiveRoutingTable as active and never read ghost models from a real dict on router.routes.
    """
    db = InMemoryVersionedRoutingDB(epoch="epoch-empty-1111")
    shared_router = FixedRouter()
    live_table = LiveRoutingTable()
    op_store = FakeOperationalStore(db)
    config_store = FakeConfigStore(db)
    services = AppServices(
        router=shared_router,
        live_routing_table=live_table,
        operational_store=op_store,
    )
    reconciler = RoutingReconciler(
        services,
        live_table=live_table,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
        catalog_inputs=(),
        seed=True,
    )
    services.routing_reconciler = reconciler

    assert reconciler._initial_seed_completed is True
    assert live_table.has_published_history is False
    assert live_table.has_any_bundle() is False

    class _PoisonedRoutesDict(dict):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.accessed = False

        def __iter__(self) -> Any:
            self.accessed = True
            return super().__iter__()

        def keys(self) -> Any:
            self.accessed = True
            return super().keys()

    ghost_adapter = _make_adapter("ghost-empty-boot-model", "r-ghost", 15147)
    poisoned_routes = _PoisonedRoutesDict(
        {
            "ghost-empty-boot-model": RouteConfig(
                adapters=[(ghost_adapter, 1.0)],
                canonical_model_id="ghost-empty-boot-model",
                required_role="free",
            )
        }
    )
    assert isinstance(poisoned_routes, dict)
    shared_router.routes = poisoned_routes

    sync = RoutingSynchronizer(services, FakeSyncPool(db))
    from serving.config import app_config

    prev_store = app_config.attached_store()
    app_config.attach(config_store)
    try:
        assert await sync.refresh() is True
        assert live_table.has_published_history is False
        assert live_table.has_any_bundle() is False
        assert poisoned_routes.accessed is False

        db.rotate_epoch("epoch-empty-2222")
        sync.checked = type(sync.version)(epoch="epoch-empty-2222", revision=db.revision)  # type: ignore[arg-type]
        scope = sync._scope({})
        assert "ghost-empty-boot-model" not in scope
        assert poisoned_routes.accessed is False

        assert await sync.refresh() is True
        assert live_table.resolve("ghost-empty-boot-model") is None
        assert poisoned_routes.accessed is False
    finally:
        app_config.attach(prev_store)


@pytest.mark.asyncio
async def test_fixed_leased_stream_close_after_routing_chunk_preserves_context_without_stream_exception() -> (
    None
):
    """Closing a real FixedRouter leased stream right after the initial synthetic _routing chunk
    must execute aclose() in the same ContextVar context, never raising ValueError or recording
    a false stream_exception / fallback attempt.
    """
    recorded_failures: list[tuple[str, str, Any]] = []
    primary_stream_calls = 0
    fallback_stream_calls = 0

    class _CountingStreamAdapter(BaseAdapter):
        def __init__(self, config: ModelConfig, *, is_fallback: bool = False) -> None:
            super().__init__(config)
            self._is_fallback = is_fallback

        async def chat_completion(self, messages: list[dict[str, Any]], **params: Any) -> Any:
            raise NotImplementedError

        async def stream_chat_completion(
            self, messages: list[dict[str, Any]], **params: Any
        ) -> AsyncIterator[dict[str, Any]]:
            nonlocal primary_stream_calls, fallback_stream_calls
            if self._is_fallback:
                fallback_stream_calls += 1
            else:
                primary_stream_calls += 1
            yield {"choices": [{"delta": {"content": "hello"}}]}

    primary_ad = _CountingStreamAdapter(_make_adapter("fixed-ctx-close-m", "r1", 15151).config)
    fallback_ad = _CountingStreamAdapter(
        _make_adapter("fixed-ctx-close-m", "r2", 15152).config, is_fallback=True
    )
    fixed_router = FixedRouter()
    fixed_router.register_route(
        "fixed-ctx-close-m",
        [(primary_ad, 100.0), (fallback_ad, 1.0)],
        required_role="free",
    )
    orig_on_failure = fixed_router._on_failure

    def _spy_on_failure(
        endpoint_id: str, *, reason: str, detail: str = "", exc: Any = None
    ) -> None:
        recorded_failures.append((endpoint_id, reason, exc))
        orig_on_failure(endpoint_id, reason=reason, detail=detail, exc=exc)

    fixed_router._on_failure = _spy_on_failure  # type: ignore[method-assign]

    bundle = PublishedModelBundle(
        model_id="fixed-ctx-close-m",
        model_type="chat",
        origin="runtime",
        aliases=(),
        required_role="free",
        strategy="fixed",
        stamp=SnapshotStamp(
            epoch="0123456789abcdef",
            model_revision=1,
            provider_revision=1,
            routewise_defaults_revision=0,
        ),
        endpoints=(),
        route=fixed_router.routes["fixed-ctx-close-m"],
        route_table=fixed_router,
        router=fixed_router,
    )
    live_table = LiveRoutingTable()
    live_table.publish(bundle)
    services = AppServices(router=FixedRouter(), live_routing_table=live_table)

    with req_ctx.push(model="outer-model", provider="outer-provider"):
        before_ctx = dict(req_ctx.get() or {})
        execution = checkout_model(
            "fixed-ctx-close-m", router_exec=services.router, app_services=services
        )
        try:
            with execution.push_lease_context():
                raw_stream = execution.active_router().stream_chat_completion(
                    "fixed-ctx-close-m",
                    [{"role": "user", "content": "hi"}],
                    stream=True,
                )
            wrapped = execution.wrap_stream(raw_stream)
            first = await wrapped.__anext__()
            assert isinstance(first, dict) and "_routing" in first
            await wrapped.aclose()
        finally:
            execution.release()
        after_ctx = dict(req_ctx.get() or {})

    assert after_ctx == before_ctx
    assert recorded_failures == []
    assert primary_stream_calls == 0
    assert fallback_stream_calls == 0
    assert bundle.active_leases == 0


@pytest.mark.asyncio
async def test_fixed_leased_stream_backpressure_pump_cancel_preserves_context_without_stream_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling pump_stream while blocked on a full StreamQueue(maxsize=1) must close the real
    FixedRouter leased stream in the same task context, never raising different-Context ValueError
    or recording a false stream_exception / fallback attempt.
    """
    recorded_failures: list[tuple[str, str, Any]] = []
    fallback_stream_calls = 0
    second_chunk_yielded = asyncio.Event()

    class _MultiChunkAdapter(BaseAdapter):
        def __init__(self, config: ModelConfig, *, is_fallback: bool = False) -> None:
            super().__init__(config)
            self._is_fallback = is_fallback

        async def chat_completion(self, messages: list[dict[str, Any]], **params: Any) -> Any:
            raise NotImplementedError

        async def stream_chat_completion(
            self, messages: list[dict[str, Any]], **params: Any
        ) -> AsyncIterator[dict[str, Any]]:
            nonlocal fallback_stream_calls
            if self._is_fallback:
                fallback_stream_calls += 1
            yield {"choices": [{"delta": {"content": "chunk-1"}}]}
            second_chunk_yielded.set()
            yield {"choices": [{"delta": {"content": "chunk-2"}}]}

    primary_ad = _MultiChunkAdapter(_make_adapter("fixed-bp-m", "r1", 15153).config)
    fallback_ad = _MultiChunkAdapter(
        _make_adapter("fixed-bp-m", "r2", 15154).config, is_fallback=True
    )
    fixed_router = FixedRouter()
    fixed_router.register_route(
        "fixed-bp-m",
        [(primary_ad, 100.0), (fallback_ad, 1.0)],
        required_role="free",
    )
    orig_on_failure = fixed_router._on_failure

    def _spy_on_failure(
        endpoint_id: str, *, reason: str, detail: str = "", exc: Any = None
    ) -> None:
        recorded_failures.append((endpoint_id, reason, exc))
        orig_on_failure(endpoint_id, reason=reason, detail=detail, exc=exc)

    fixed_router._on_failure = _spy_on_failure  # type: ignore[method-assign]

    bundle = PublishedModelBundle(
        model_id="fixed-bp-m",
        model_type="chat",
        origin="runtime",
        aliases=(),
        required_role="free",
        strategy="fixed",
        stamp=SnapshotStamp(
            epoch="0123456789abcdef",
            model_revision=1,
            provider_revision=1,
            routewise_defaults_revision=0,
        ),
        endpoints=(),
        route=fixed_router.routes["fixed-bp-m"],
        route_table=fixed_router,
        router=fixed_router,
    )
    live_table = LiveRoutingTable()
    live_table.publish(bundle)
    services = AppServices(router=FixedRouter(), live_routing_table=live_table)

    # The weighted draw picks the first route; by weight alone one run in 101 picked the second.
    monkeypatch.setattr("routing.routers.random.random", lambda: 0.0)
    execution = checkout_model("fixed-bp-m", router_exec=services.router, app_services=services)
    queue: StreamQueue = StreamQueue(max_items=1)
    sentinel = object()
    reader_ctx_after: dict[str, Any] = {}

    async def _run_pump_and_record_ctx() -> None:
        with req_ctx.push(model="pump-outer", provider="pump-outer-provider"):
            try:
                await pump_stream(wrapped, queue, end=sentinel)
            finally:
                reader_ctx_after.update(req_ctx.get() or {})

    try:
        with execution.push_lease_context():
            raw_stream = execution.active_router().stream_chat_completion(
                "fixed-bp-m",
                [{"role": "user", "content": "hi"}],
                stream=True,
            )
        wrapped = execution.wrap_stream(raw_stream)
        reader_task = asyncio.create_task(_run_pump_and_record_ctx())
        # First item (_routing) fills the 1-item queue; pull it so chunk-1 fills it
        # and chunk-2 blocks inside pump_stream's await queue.put(item) under backpressure.
        first = await asyncio.wait_for(queue.get(), timeout=2.0)
        assert isinstance(first, dict) and "_routing" in first
        await asyncio.wait_for(second_chunk_yielded.wait(), timeout=2.0)
        await asyncio.sleep(0.01)
        assert not reader_task.done()

        reader_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(reader_task, timeout=2.0)
    finally:
        execution.release()

    assert reader_ctx_after.get("model") == "pump-outer"
    assert reader_ctx_after.get("provider") == "pump-outer-provider"
    assert recorded_failures == []
    assert fallback_stream_calls == 0
    assert bundle.active_leases == 0


@pytest.mark.asyncio
async def test_routewise_hedge_cleanup_cancelled_before_first_step_holds_lease_until_upstream_closes() -> (
    None
):
    """If a derived RouteWise hedge cleanup task (primary or backup loser) is cancelled before
    its first coroutine step, capacity and the forked bundle lease must stay held while the
    fallback cleanup actually closes the losing upstream generator, releasing only afterward.
    """
    live_table = LiveRoutingTable()
    v1_adapter = _make_adapter("hedge-prestep-m", "r-v1", 15155)
    v1_bundle = _build_bundle("hedge-prestep-m", v1_adapter, revision=1)
    live_table.publish(v1_bundle)
    health = EndpointHealthRegistry()

    class _GatedCloseStream:
        def __init__(self, entered: asyncio.Event, gate: asyncio.Event) -> None:
            self._entered = entered
            self._gate = gate
            self.closed = False

        def __aiter__(self) -> _GatedCloseStream:
            return self

        async def __anext__(self) -> dict[str, Any]:
            await self._gate.wait()
            raise StopAsyncIteration

        async def aclose(self) -> None:
            self._entered.set()
            await self._gate.wait()
            self.closed = True

    # Case 1: primary loser cleanup task cancelled synchronously before its first step.
    p_entered = asyncio.Event()
    p_gate = asyncio.Event()
    p_stream = _GatedCloseStream(p_entered, p_gate)
    p_res_released = 0

    def _p_release() -> None:
        nonlocal p_res_released
        p_res_released += 1

    parent_lease = v1_bundle.acquire_lease()
    hedged_p = HedgedAdapter(
        primary=v1_adapter,
        event_sink=health,
        hedge_checkpoints_sec=(0.01,),
        checkpoint_backup_selector=lambda _e, _t: None,
        primary_release_handoff=lambda: _p_release,
        fork_bundle_lease=parent_lease.fork,
    )
    p_next = asyncio.create_task(p_stream.__anext__())
    hedged_p._schedule_stream_primary_cleanup(p_stream, p_next)  # type: ignore[arg-type]
    parent_lease.release()
    assert v1_bundle.active_leases == 1
    assert hedged_p._stream_primary_cleanup_task is not None
    # Cancel BEFORE yielding to the event loop (prior to the coroutine's first step).
    hedged_p._stream_primary_cleanup_task.cancel()

    await asyncio.wait_for(p_entered.wait(), timeout=2.0)
    # Upstream aclose() is actively running; neither capacity nor V1 bundle lease released yet!
    assert p_res_released == 0
    assert v1_bundle.active_leases == 1
    assert p_stream.closed is False

    p_gate.set()
    assert hedged_p._stream_primary_cleanup_task is not None
    await asyncio.wait_for(hedged_p._stream_primary_cleanup_task, timeout=2.0)
    assert p_stream.closed is True
    assert p_res_released == 1
    assert v1_bundle.active_leases == 0

    # Case 2: backup loser cleanup task cancelled synchronously before its first step.
    b_entered = asyncio.Event()
    b_gate = asyncio.Event()
    b_stream = _GatedCloseStream(b_entered, b_gate)
    b_res_released = 0

    def _b_release() -> None:
        nonlocal b_res_released
        b_res_released += 1

    parent_lease2 = v1_bundle.acquire_lease()
    hedged_b = HedgedAdapter(
        primary=v1_adapter,
        event_sink=health,
        hedge_checkpoints_sec=(0.01,),
        checkpoint_backup_selector=lambda _e, _t: None,
        fork_bundle_lease=parent_lease2.fork,
    )
    hedged_b._stream_backup_dispatch = CheckpointBackupDispatch(
        backup=v1_adapter,
        elapsed_sec=0.01,
        release=_b_release,
    )
    hedged_b._stream_backup_gen = b_stream  # type: ignore[assignment]
    b_next = asyncio.create_task(b_stream.__anext__())
    hedged_b._schedule_stream_backup_cleanup(next_task=b_next, close_generator=True)
    parent_lease2.release()
    assert v1_bundle.active_leases == 1
    assert hedged_b._stream_backup_cleanup_task is not None
    hedged_b._stream_backup_cleanup_task.cancel()

    await asyncio.wait_for(b_entered.wait(), timeout=2.0)
    assert b_res_released == 0
    assert v1_bundle.active_leases == 1
    assert b_stream.closed is False

    b_gate.set()
    assert hedged_b._stream_backup_cleanup_task is not None
    await asyncio.wait_for(hedged_b._stream_backup_cleanup_task, timeout=2.0)
    assert b_stream.closed is True
    assert b_res_released == 1
    assert v1_bundle.active_leases == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("loser", ["primary", "backup"])
async def test_routewise_hedge_prestep_cancel_does_not_double_cancel_anext_async_finally(
    loser: str,
) -> None:
    """Cancelling a queued hedge cleanup task before its first loop turn must cancel the loser's
    anext() task at most once, keeping capacity and the forked V1 bundle lease held across a live
    V2 hot reload until the upstream generator's async finally completes.
    """
    svc, db, op, rec = make_default_world()
    for route_id, port in (("main", 15161), ("spare", 15162)):
        seed_cloud_candidate(db, route_id=route_id, port=port)
    db.bump(MODEL_ID)
    one = await rec.reconcile_model(MODEL_ID, op_store=op, start_managed=False)
    assert one is not None
    a, b = (ep.adapter for ep in one.endpoints)
    lease = one.acquire_lease()

    events: list[str] = []

    def release() -> None:
        events.append("capacity-released")

    hedged = HedgedAdapter(
        primary=a,
        backup=b,
        hedge_threshold_sec=0.02,
        event_sink=EndpointHealthRegistry(),
        primary_release_handoff=lambda: release,
        fork_bundle_lease=lease.fork,
    )

    reading, closing, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def source() -> AsyncIterator[str]:
        try:
            reading.set()
            await asyncio.Event().wait()
            yield "never"
        finally:
            events.append("closing")
            closing.set()
            try:
                async with asyncio.timeout(3):
                    await finish.wait()
            except asyncio.CancelledError:
                events.append("second-cancel")
                raise
            events.append("closed")

    stream = source()
    reader = asyncio.create_task(anext(stream))
    await asyncio.wait_for(reading.wait(), timeout=1.0)
    if loser == "primary":
        hedged._schedule_stream_primary_cleanup(stream, reader)  # type: ignore[arg-type]
        child = hedged._stream_primary_cleanup_task
    else:
        hedged._stream_backup_dispatch = CheckpointBackupDispatch(
            backup=b, elapsed_sec=0.02, release=release
        )
        hedged._stream_backup_gen = stream  # type: ignore[assignment]
        hedged._schedule_stream_backup_cleanup(next_task=reader, close_generator=True)
        child = hedged._stream_backup_cleanup_task

    assert child is not None and not child.done()
    assert one.active_leases == 2
    events.append("cancel-before-first-turn")
    child.cancel()
    lease.release()
    assert one.active_leases == 1

    try:
        await asyncio.wait_for(closing.wait(), timeout=1.0)
        for route_id, port in (("main", 15171), ("spare", 15172)):
            seed_cloud_candidate(db, route_id=route_id, port=port)
        db.bump(MODEL_ID)
        two = await rec.reconcile_model(MODEL_ID, op_store=op, start_managed=False)
        assert two is not None and two is not one
        assert svc.live_routing_table.resolve(MODEL_ID) is two
        await asyncio.sleep(0.02)

        while_closing = {
            "leases": one.active_leases,
            "reader_done": reader.done(),
            "reader_closing": closing.is_set(),
            "capacity": events.count("capacity-released"),
            "adapter_closes": [a.aclose_calls, b.aclose_calls],
            "drained": one.drained,
        }
    finally:
        finish.set()

    active_cleanup = (
        hedged._stream_primary_cleanup_task
        if loser == "primary"
        else hedged._stream_backup_cleanup_task
    )
    wait_targets = {t for t in (reader, child, active_cleanup) if t is not None}
    await asyncio.wait(wait_targets, timeout=2.0)
    await asyncio.gather(*wait_targets, return_exceptions=True)
    await svc.live_routing_table.await_drain_tasks()

    assert while_closing == {
        "leases": 1,
        "reader_done": False,
        "reader_closing": True,
        "capacity": 0,
        "adapter_closes": [0, 0],
        "drained": False,
    }
    assert events == ["cancel-before-first-turn", "closing", "closed", "capacity-released"]
    assert [a.aclose_calls, b.aclose_calls] == [1, 1]
    assert one.drained is True
    assert one.active_leases == 0
    assert two.active_leases == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["before", "after"])
async def test_chat_asgi23_disconnect_across_hot_reload_waits_for_upstream_close_without_second_cancel(
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ASGI 2.3 http.disconnect on /v1/chat/completions (before or after first content) across a
    V1->V2 hot route swap must shield reader_task teardown from AnyIO cancel scopes so upstream
    finally completes cleanly before 499 logging, V1 billing, lease release, and adapter close.
    """
    monkeypatch.setattr(bootstrap, "_LIVE_CONFIG_STOP_SECONDS", 0.05)
    monkeypatch.setattr(bootstrap.live_config.COORDINATOR, "stop", AsyncMock())
    monkeypatch.setattr(bootstrap.email_scheduler, "stop_scheduler", lambda: None)
    monkeypatch.setattr(bootstrap, "flush_settling", AsyncMock())
    monkeypatch.setattr(bootstrap.alert_history_runtime, "stop_runtime", AsyncMock())
    monkeypatch.setattr(bootstrap, "close_nimbus_lease_clients", AsyncMock())
    monkeypatch.setattr(bootstrap.AsyncHTTPClient.shared(), "close", AsyncMock())

    events: list[str] = []
    rows: list[dict[str, Any]] = []
    costs: list[float] = []
    late: list[str] = []
    got, disconnect, closing, finished = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )

    class _LogStore:
        closed = False

        async def log_request(self, **kw: Any) -> None:
            events.append("persist")
            if self.closed:
                late.append("row")
            rows.append(
                {
                    "status": kw["status_code"],
                    "usage": kw.get("usage"),
                    "pricing": kw.get("pricing"),
                }
            )

        async def cleanup(self) -> None:
            events.append("log-close")
            self.closed = True

    async def serve(adapter: Any, messages: Any, params: Any) -> AsyncIterator[dict[str, Any]]:
        del adapter, messages, params
        dispatch_watch.report_sent()
        events.append("upstream")
        if mode == "before":
            got.set()
        try:
            if mode == "after":
                yield {
                    "id": "chatcmpl-asgi23-disc",
                    "object": "chat.completion.chunk",
                    "created": 1700000000,
                    "model": MODEL_ID,
                    "choices": [
                        {"index": 0, "delta": {"content": "served"}, "finish_reason": None}
                    ],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 1, "total_tokens": 13},
                }
            await asyncio.Event().wait()
        finally:
            events.append("upstream-closing")
            closing.set()
            try:
                async with asyncio.timeout(1):
                    await finished.wait()
            except asyncio.CancelledError:
                events.append("second-cancel")
                raise
            events.append("upstream-closed")

    svc, db, op, rec = make_default_world(
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg, on_stream=serve)
    )
    seed_cloud_candidate(db, route_id="route1", port=15181)
    db.candidates[(MODEL_ID, "route1")]["pricing"] = {"prompt": "1", "completion": "2"}
    db.bump(MODEL_ID)
    bundle = await rec.reconcile_model(MODEL_ID, op_store=op, start_managed=False)
    assert bundle is not None
    adapter = bundle.endpoints[0].adapter

    class _RecorderLogger(CompletionsLogger):
        def schedule_log(self, rid: str, kw: dict[str, Any]) -> Any:
            events.append(f"schedule-lease-{bundle.active_leases}")
            return super().schedule_log(rid, kw)

    async def increments(data: Any) -> None:
        if op.closed:
            late.append("increment")
        for inc in data:
            events.append("apply-cost")
            costs.append(float(inc.cost_amount if inc.cost_amount is not None else inc.cost_usd))

    async def close_op() -> None:
        events.append("op-close")
        op.closed = True

    op.closed = False  # type: ignore[attr-defined]
    op.atomic_cost_increments = True  # type: ignore[attr-defined]
    op.increment_user_costs = increments  # type: ignore[attr-defined]
    op.cleanup = close_op  # type: ignore[attr-defined]
    svc.log_store = _LogStore()
    svc.completions_logger = _RecorderLogger(log_store=svc.log_store)
    svc.cost_tracker = CostTracker(op_store=op, pricing=svc.pricing_lookup)

    app = FastAPI()
    app.include_router(completions.router)
    app.state.services = svc

    async def auth() -> dict[str, Any]:
        return {"user_id": "u-asgi23-chat", "role": "pro", "is_admin": False}

    app.dependency_overrides[verify_api_key] = auth

    payload = json.dumps(chat_request(MODEL_ID, stream=True)).encode()
    received = False
    status_codes: list[int] = []

    async def receive() -> dict[str, Any]:
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await disconnect.wait()
        events.append("http-disconnect")
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            status_codes.append(message["status"])
        elif b"served" in message.get("body", b""):
            events.append("client-first-content")
            got.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": CHAT_PATH,
        "raw_path": CHAT_PATH.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 20111),
        "server": ("127.0.0.1", 30111),
    }

    req = asyncio.create_task(app(scope, receive, send))
    wait_got = asyncio.create_task(got.wait())
    await asyncio.wait({wait_got, req}, timeout=4.0, return_when=asyncio.FIRST_COMPLETED)
    if not wait_got.done():
        wait_got.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await wait_got
    if req.done():
        await req
    assert got.is_set() and bundle.active_leases == 1
    assert status_codes == ([] if mode == "before" else [200])

    seed_cloud_candidate(db, route_id="route1", port=15182)
    db.candidates[(MODEL_ID, "route1")]["pricing"] = {"prompt": "4", "completion": "8"}
    db.bump(MODEL_ID)
    two = await rec.reconcile_model(MODEL_ID, op_store=op, start_managed=False)
    assert two is not None and two is not bundle
    assert svc.live_routing_table.resolve(MODEL_ID) is two
    assert two.endpoints[0].adapter is not adapter
    events.append("v2-published")

    disconnect.set()
    try:
        await asyncio.wait_for(closing.wait(), timeout=3.0)
        await asyncio.sleep(0.04)
        while_closing = {
            "leases": bundle.active_leases,
            "done": req.done(),
            "closed": adapter.aclose_calls,
            "scheduled": any(ev.startswith("schedule-lease-") for ev in events),
            "drained": bundle.drained,
        }
    finally:
        finished.set()

    await asyncio.wait_for(req, timeout=2.0)
    await asyncio.sleep(0.02)
    await asyncio.wait_for(bootstrap.shutdown(svc), timeout=4.0)

    assert while_closing == {
        "leases": 1,
        "done": False,
        "closed": 0,
        "scheduled": False,
        "drained": False,
    }
    assert "second-cancel" not in events
    assert events.index("upstream-closed") < events.index("schedule-lease-1")
    assert len(rows) == 1 and rows[0]["status"] == 499 and not late
    assert rows[0]["pricing"] == {"prompt": "1", "completion": "2"}
    assert len(costs) == 1 and costs[0] > 0.0
    assert two.endpoints[0].adapter.stream_calls == 0
    assert adapter.stream_calls == 1 and adapter.aclose_calls == 1
    assert bundle.active_leases == 0 and bundle.drained is True
    assert status_codes == ([499] if mode == "before" else [200])


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["before", "after"])
async def test_messages_asgi23_disconnect_across_hot_reload_waits_for_upstream_close_without_second_cancel(
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ASGI 2.3 http.disconnect on /v1/messages (before or after first content delta) across a
    V1->V2 hot route swap must shield reader_task teardown from AnyIO cancel scopes so upstream
    finally completes cleanly before 499 logging, V1 billing, lease release, and adapter close.
    """
    monkeypatch.setattr(bootstrap, "_LIVE_CONFIG_STOP_SECONDS", 0.05)
    monkeypatch.setattr(bootstrap.live_config.COORDINATOR, "stop", AsyncMock())
    monkeypatch.setattr(bootstrap.email_scheduler, "stop_scheduler", lambda: None)
    monkeypatch.setattr(bootstrap, "flush_settling", AsyncMock())
    monkeypatch.setattr(bootstrap.alert_history_runtime, "stop_runtime", AsyncMock())
    monkeypatch.setattr(bootstrap, "close_nimbus_lease_clients", AsyncMock())
    monkeypatch.setattr(bootstrap.AsyncHTTPClient.shared(), "close", AsyncMock())

    events: list[str] = []
    rows: list[dict[str, Any]] = []
    costs: list[float] = []
    late: list[str] = []
    got, disconnect, closing, finished = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )

    class _LogStore:
        closed = False

        async def log_request(self, **kw: Any) -> None:
            events.append("persist")
            if self.closed:
                late.append("row")
            rows.append(
                {
                    "status": kw["status_code"],
                    "usage": kw.get("usage"),
                    "pricing": kw.get("pricing"),
                }
            )

        async def cleanup(self) -> None:
            events.append("log-close")
            self.closed = True

    async def serve(adapter: Any, messages: Any, params: Any) -> AsyncIterator[dict[str, Any]]:
        del adapter, messages, params
        dispatch_watch.report_sent()
        events.append("upstream")
        if mode == "before":
            got.set()
        try:
            if mode == "after":
                yield {
                    "id": "chatcmpl-asgi23-msg-disc",
                    "object": "chat.completion.chunk",
                    "created": 1700000000,
                    "model": MODEL_ID,
                    "choices": [
                        {"index": 0, "delta": {"content": "served"}, "finish_reason": None}
                    ],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 1, "total_tokens": 13},
                }
            await asyncio.Event().wait()
        finally:
            events.append("upstream-closing")
            closing.set()
            try:
                async with asyncio.timeout(1):
                    await finished.wait()
            except asyncio.CancelledError:
                events.append("second-cancel")
                raise
            events.append("upstream-closed")

    svc, db, op, rec = make_default_world(
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg, on_stream=serve)
    )
    seed_cloud_candidate(db, route_id="route1", port=15191)
    db.candidates[(MODEL_ID, "route1")]["pricing"] = {"prompt": "1", "completion": "2"}
    db.bump(MODEL_ID)
    bundle = await rec.reconcile_model(MODEL_ID, op_store=op, start_managed=False)
    assert bundle is not None
    adapter = bundle.endpoints[0].adapter

    class _RecorderLogger(CompletionsLogger):
        def schedule_log(self, rid: str, kw: dict[str, Any]) -> Any:
            events.append(f"schedule-lease-{bundle.active_leases}")
            return super().schedule_log(rid, kw)

    async def increments(data: Any) -> None:
        if op.closed:
            late.append("increment")
        for inc in data:
            events.append("apply-cost")
            costs.append(float(inc.cost_amount if inc.cost_amount is not None else inc.cost_usd))

    async def close_op() -> None:
        events.append("op-close")
        op.closed = True

    op.closed = False  # type: ignore[attr-defined]
    op.atomic_cost_increments = True  # type: ignore[attr-defined]
    op.increment_user_costs = increments  # type: ignore[attr-defined]
    op.cleanup = close_op  # type: ignore[attr-defined]
    svc.log_store = _LogStore()
    svc.completions_logger = _RecorderLogger(log_store=svc.log_store)
    svc.cost_tracker = CostTracker(op_store=op, pricing=svc.pricing_lookup)

    app = FastAPI()
    app.include_router(anthropic_messages.router)
    app.state.services = svc

    async def auth() -> dict[str, Any]:
        return {"user_id": "u-asgi23-msg", "role": "pro", "is_admin": False}

    app.dependency_overrides[verify_api_key] = auth

    payload = json.dumps(
        {
            "model": MODEL_ID,
            "max_tokens": 64,
            "stream": True,
            "messages": [{"role": "user", "content": "hello"}],
        }
    ).encode()
    received = False
    status_codes: list[int] = []

    async def receive() -> dict[str, Any]:
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await disconnect.wait()
        events.append("http-disconnect")
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            status_codes.append(message["status"])
        elif b"served" in message.get("body", b""):
            events.append("client-first-content")
            got.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": MESSAGES_PATH,
        "raw_path": MESSAGES_PATH.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 20112),
        "server": ("127.0.0.1", 30112),
    }

    req = asyncio.create_task(app(scope, receive, send))
    wait_got = asyncio.create_task(got.wait())
    await asyncio.wait({wait_got, req}, timeout=4.0, return_when=asyncio.FIRST_COMPLETED)
    if not wait_got.done():
        wait_got.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await wait_got
    if req.done():
        await req
    assert got.is_set() and bundle.active_leases == 1
    assert status_codes == [200]

    seed_cloud_candidate(db, route_id="route1", port=15192)
    db.candidates[(MODEL_ID, "route1")]["pricing"] = {"prompt": "4", "completion": "8"}
    db.bump(MODEL_ID)
    two = await rec.reconcile_model(MODEL_ID, op_store=op, start_managed=False)
    assert two is not None and two is not bundle
    assert svc.live_routing_table.resolve(MODEL_ID) is two
    assert two.endpoints[0].adapter is not adapter
    events.append("v2-published")

    disconnect.set()
    try:
        await asyncio.wait_for(closing.wait(), timeout=3.0)
        await asyncio.sleep(0.04)
        while_closing = {
            "leases": bundle.active_leases,
            "done": req.done(),
            "closed": adapter.aclose_calls,
            "scheduled": any(ev.startswith("schedule-lease-") for ev in events),
            "drained": bundle.drained,
        }
    finally:
        finished.set()

    await asyncio.wait_for(req, timeout=2.0)
    await asyncio.sleep(0.02)
    await asyncio.wait_for(bootstrap.shutdown(svc), timeout=4.0)

    assert while_closing == {
        "leases": 1,
        "done": False,
        "closed": 0,
        "scheduled": False,
        "drained": False,
    }
    assert "second-cancel" not in events
    assert events.index("upstream-closed") < events.index("schedule-lease-1")
    assert len(rows) == 1 and rows[0]["status"] == 499 and not late
    assert rows[0]["pricing"] == {"prompt": "1", "completion": "2"}
    assert len(costs) == 1 and costs[0] > 0.0
    assert two.endpoints[0].adapter.stream_calls == 0
    assert adapter.stream_calls == 1 and adapter.aclose_calls == 1
    assert bundle.active_leases == 0 and bundle.drained is True
    assert status_codes == [200]


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["chat", "messages"])
@pytest.mark.parametrize("mode", ["before", "after"])
@pytest.mark.parametrize("order", ["disconnect_then_shutdown", "shutdown_then_late_disconnect"])
async def test_asgi23_disconnect_overlapping_shutdown_holds_v1_lease_and_stores_until_upstream_closes(
    surface: str,
    mode: str,
    order: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When bootstrap.shutdown overlaps an ASGI 2.3 http.disconnect while the upstream stream is
    still running its async finally cleanup (either disconnect first or shutdown first with a late
    disconnect right before initial drain timeout), Stage 1 must not cut short await_cancelled_reader
    or close stores/V1 adapters before the upstream finishes closing.
    """
    monkeypatch.setattr(bootstrap.live_config.COORDINATOR, "stop", AsyncMock())
    monkeypatch.setattr(bootstrap.email_scheduler, "stop_scheduler", lambda: None)
    monkeypatch.setattr(bootstrap, "flush_settling", AsyncMock())
    monkeypatch.setattr(bootstrap.alert_history_runtime, "stop_runtime", AsyncMock())
    monkeypatch.setattr(bootstrap, "close_nimbus_lease_clients", AsyncMock())
    monkeypatch.setattr(bootstrap.AsyncHTTPClient.shared(), "close", AsyncMock())

    events: list[str] = []
    rows: list[dict[str, Any]] = []
    costs: list[float] = []
    late: list[str] = []
    got, disconnect, closing, finished = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )

    class _LogStore:
        closed = False

        async def log_request(self, **kw: Any) -> None:
            events.append("persist")
            if self.closed:
                late.append("row")
            rows.append(
                {
                    "status": kw["status_code"],
                    "usage": kw.get("usage"),
                    "pricing": kw.get("pricing"),
                }
            )

        async def cleanup(self) -> None:
            events.append("log-close")
            self.closed = True

    async def serve(adapter: Any, messages: Any, params: Any) -> AsyncIterator[dict[str, Any]]:
        del adapter, messages, params
        dispatch_watch.report_sent()
        events.append("upstream")
        if mode == "before":
            got.set()
        try:
            if mode == "after":
                yield {
                    "id": f"chatcmpl-overlap-{surface}-{mode}",
                    "object": "chat.completion.chunk",
                    "created": 1700000000,
                    "model": MODEL_ID,
                    "choices": [
                        {"index": 0, "delta": {"content": "served"}, "finish_reason": None}
                    ],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 1, "total_tokens": 13},
                }
            await asyncio.Event().wait()
        finally:
            events.append("upstream-closing")
            closing.set()
            try:
                async with asyncio.timeout(2):
                    await finished.wait()
            except asyncio.CancelledError:
                events.append("second-cancel")
                raise
            events.append("upstream-closed")

    svc, db, op, rec = make_default_world(
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg, on_stream=serve)
    )
    seed_cloud_candidate(db, route_id="route1", port=15201)
    db.candidates[(MODEL_ID, "route1")]["pricing"] = {"prompt": "1", "completion": "2"}
    db.bump(MODEL_ID)
    bundle = await rec.reconcile_model(MODEL_ID, op_store=op, start_managed=False)
    assert bundle is not None
    adapter = bundle.endpoints[0].adapter

    class _RecorderLogger(CompletionsLogger):
        def schedule_log(self, rid: str, kw: dict[str, Any]) -> Any:
            events.append(f"schedule-lease-{bundle.active_leases}")
            return super().schedule_log(rid, kw)

    async def increments(data: Any) -> None:
        if op.closed:
            late.append("increment")
        for inc in data:
            events.append("apply-cost")
            costs.append(float(inc.cost_amount if inc.cost_amount is not None else inc.cost_usd))

    async def close_op() -> None:
        events.append("op-close")
        op.closed = True

    op.closed = False  # type: ignore[attr-defined]
    op.atomic_cost_increments = True  # type: ignore[attr-defined]
    op.increment_user_costs = increments  # type: ignore[attr-defined]
    op.cleanup = close_op  # type: ignore[attr-defined]
    svc.log_store = _LogStore()
    svc.completions_logger = _RecorderLogger(log_store=svc.log_store)
    svc.cost_tracker = CostTracker(op_store=op, pricing=svc.pricing_lookup)

    app = FastAPI()
    app.include_router(completions.router if surface == "chat" else anthropic_messages.router)
    app.state.services = svc

    async def auth() -> dict[str, Any]:
        return {"user_id": f"u-overlap-{surface}", "role": "pro", "is_admin": False}

    app.dependency_overrides[verify_api_key] = auth

    path = CHAT_PATH if surface == "chat" else MESSAGES_PATH
    payload = json.dumps(
        chat_request(MODEL_ID, stream=True)
        if surface == "chat"
        else {
            "model": MODEL_ID,
            "max_tokens": 64,
            "stream": True,
            "messages": [{"role": "user", "content": "hello"}],
        }
    ).encode()
    received = False
    status_codes: list[int] = []

    async def receive() -> dict[str, Any]:
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await disconnect.wait()
        events.append("http-disconnect")
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            status_codes.append(message["status"])
        elif b"served" in message.get("body", b""):
            events.append("client-first-content")
            got.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 20211),
        "server": ("127.0.0.1", 30211),
    }

    req = asyncio.create_task(app(scope, receive, send))
    wait_got = asyncio.create_task(got.wait())
    await asyncio.wait({wait_got, req}, timeout=4.0, return_when=asyncio.FIRST_COMPLETED)
    if not wait_got.done():
        wait_got.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await wait_got
    if req.done():
        await req
    assert got.is_set() and bundle.active_leases == 1

    seed_cloud_candidate(db, route_id="route1", port=15202)
    db.candidates[(MODEL_ID, "route1")]["pricing"] = {"prompt": "4", "completion": "8"}
    db.bump(MODEL_ID)
    two = await rec.reconcile_model(MODEL_ID, op_store=op, start_managed=False)
    assert two is not None and two is not bundle
    assert svc.live_routing_table.resolve(MODEL_ID) is two
    assert two.endpoints[0].adapter is not adapter
    events.append("v2-published")

    stop: asyncio.Task[None] | None = None
    try:
        if order == "disconnect_then_shutdown":
            monkeypatch.setattr(bootstrap, "_LIVE_CONFIG_STOP_SECONDS", 0.08)
            disconnect.set()
            await asyncio.wait_for(closing.wait(), timeout=3.0)
            events.append("shutdown")
            stop = asyncio.create_task(bootstrap.shutdown(svc))
            await asyncio.sleep(0.18)
        else:
            monkeypatch.setattr(bootstrap, "_LIVE_CONFIG_STOP_SECONDS", 0.12)
            events.append("shutdown")
            stop = asyncio.create_task(bootstrap.shutdown(svc))
            await asyncio.sleep(0.09)
            disconnect.set()
            await asyncio.wait_for(closing.wait(), timeout=3.0)
            await asyncio.sleep(0.12)

        while_closing = {
            "leases": bundle.active_leases,
            "done": req.done(),
            "closed": adapter.aclose_calls,
            "scheduled": any(ev.startswith("schedule-lease-") for ev in events),
            "drained": bundle.drained,
            "stop_done": stop.done(),
            "log_closed": svc.log_store.closed,
            "op_closed": op.closed,
        }
    finally:
        finished.set()

    await asyncio.wait_for(req, timeout=2.0)
    assert stop is not None
    await asyncio.wait_for(stop, timeout=4.0)
    await asyncio.sleep(0.02)

    assert while_closing == {
        "leases": 1,
        "done": False,
        "closed": 0,
        "scheduled": False,
        "drained": False,
        "stop_done": False,
        "log_closed": False,
        "op_closed": False,
    }
    assert "second-cancel" not in events
    assert events.index("upstream-closed") < events.index("schedule-lease-1")
    assert events.index("upstream-closed") < events.index("log-close")
    assert events.index("apply-cost") < events.index("op-close")
    assert len(rows) == 1 and rows[0]["status"] == 499 and not late
    assert rows[0]["pricing"] == {"prompt": "1", "completion": "2"}
    assert len(costs) == 1 and costs[0] > 0.0
    assert two.endpoints[0].adapter.stream_calls == 0
    assert adapter.stream_calls == 1 and adapter.aclose_calls == 1
    assert bundle.active_leases == 0 and bundle.drained is True
    if surface == "chat" and mode == "before":
        assert status_codes in ([], [499])
    else:
        assert status_codes == [200]


@pytest.mark.asyncio
async def test_await_cancelled_reader_direct_task_cancel_waits_for_close_and_propagates_cancellation() -> (
    None
):
    """A direct Task.cancel() delivered while awaiting await_cancelled_reader must not cut short
    the cancelled reader's cleanup and must still propagate CancelledError once the reader ends.
    """
    closing = asyncio.Event()
    allow_finish = asyncio.Event()
    reader_closed = False
    second_cancel = False

    async def _reader() -> None:
        nonlocal reader_closed, second_cancel
        try:
            await asyncio.Event().wait()
        finally:
            closing.set()
            try:
                await allow_finish.wait()
            except asyncio.CancelledError:
                second_cancel = True
                raise
            reader_closed = True

    reader_task = asyncio.create_task(_reader())
    await asyncio.sleep(0)

    async def _parent() -> None:
        reader_task.cancel()
        await await_cancelled_reader(reader_task)

    parent_task = asyncio.create_task(_parent())
    await asyncio.wait_for(closing.wait(), timeout=1.0)
    parent_task.cancel()
    await asyncio.sleep(0.04)

    assert not parent_task.done()
    assert not reader_task.done()
    assert reader_closed is False

    allow_finish.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(parent_task, timeout=1.0)

    assert reader_closed is True
    assert second_cancel is False
    assert reader_task.done()
