"""Deterministic review reproduction regressions for PR 2 unified atomic routing publication.

Ports all 9 review reproduction cases against the unified per-model atomic publication
runtime (``RoutingReconciler``, ``LiveRoutingTable``, ``RoutingSecurityGate``, and
``RoutingSynchronizer``) with an in-memory versioned store and mocked upstreams.
"""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import math
import threading
import weakref
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from routing.dependencies import RouterBuildDependencies
from routing.endpoint_health import EndpointHealthRegistry
from routing.model_router_registry import ModelRouterRegistry
from routing.offload import OffloadPolicy
from routing.routers import FixedRouter
from routing.routewise.hedging import CheckpointBackupDispatch
from routing.routewise.router import HedgePlan
from serving.adapters import (
    ModelConfig,
    OpenAICompatAdapter,
    dispatch_watch,
    dynamic_keys,
    nimbus_lease,
    provider_registry,
)
from serving.config import app_config, live, nimbus_routes
from serving.config.offload_routes import (
    AppliedOffloadPolicies,
    OffloadRouteResolver,
    encode_offload_policy,
    offload_route_setting_key,
)
from serving.config.routewise_model_settings import RouteWiseSettingsResolver
from serving.config.routing_sync import RoutingSynchronizer
from serving.config.settings import get_settings
from serving.config.weight_overrides import WeightOverrideResolver
from serving.http import AsyncHTTPClient
from serving.routing_runtime.bundle import LiveRoutingTable
from serving.routing_runtime.errors import RoutingConflictError
from serving.routing_runtime.fence import RoutingSecurityGate
from serving.routing_runtime.reconciler import RoutingReconciler
from serving.routing_runtime.snapshot import PROVIDERS_SCOPE, ROUTEWISE_DEFAULTS_SCOPE
from serving.servers.deps import AppServices
from serving.servers.routewise_compat import routewise_router_for
from tests.fixtures.routing_runtime import (
    ALIAS,
    CHAT_PATH,
    KEY,
    MESSAGES_PATH,
    MODEL_ID,
    ControlledAdapter,
    FakeConfigStore,
    FakeOperationalStore,
    FakeSyncPool,
    InMemoryVersionedRoutingDB,
    activate_nimbus,
    bind_versioned_reconciler,
    chat_request,
    completions_client,
    intercept_http,
    make_catalog_endpoint,
    make_default_world,
    pause_auth,
    seed_cloud_candidate,
)


@pytest.fixture(autouse=True)
def _clean_registries(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    monkeypatch.delenv("API_KEY", raising=False)
    get_settings.cache_clear()
    monkeypatch.setattr("serving.servers.auth.is_user_auth_enabled", lambda: False)
    dynamic_keys.reset()
    for row in provider_registry.list_provider_definitions():
        provider_registry.unregister_provider_definition(row.provider)
    monkeypatch.setattr(app_config, "attached_store", lambda: None)
    yield
    dynamic_keys.reset()
    for row in provider_registry.list_provider_definitions():
        provider_registry.unregister_provider_definition(row.provider)
    get_settings.cache_clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [MODEL_ID, ALIAS])
async def test_cap_after_auth(monkeypatch: pytest.MonkeyPatch, model: str) -> None:
    services, db, _, rec = make_default_world()
    cloud = make_catalog_endpoint("cloud", 9101)
    services.router.register_route(MODEL_ID, [(cloud, 1.0)], aliases=[ALIAS])
    rec.seed_from_services()
    bound = await rec.reconcile_model(MODEL_ID)
    assert bound is not None
    entered, resume = pause_auth(monkeypatch)
    async with completions_client(services) as client:
        task = asyncio.create_task(client.post(CHAT_PATH, json=chat_request(model)))
        await asyncio.wait_for(entered.wait(), 3)
        assert bound.active_leases == 1
        await activate_nimbus(db, rec)
        resume.set()
        response = await task
    assert (response.status_code, cloud.chat_calls) == (503, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [CHAT_PATH, MESSAGES_PATH])
async def test_cap_after_upstream_queue(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    services, db, _, rec = make_default_world()
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:cloud-9101", port=9101)
    bound = await rec.reconcile_model(MODEL_ID)
    assert bound is not None
    cloud = bound.endpoints[0].adapter
    sent = intercept_http(monkeypatch, cloud)
    entered, resume = asyncio.Event(), asyncio.Event()

    async def wait_for_slot(*_args: Any, **_kwargs: Any) -> Any:
        entered.set()
        await asyncio.wait_for(resume.wait(), 5)
        return Mock()

    monkeypatch.setattr(cloud, "_try_upstream_slot", lambda _key: None)
    monkeypatch.setattr(cloud, "_acquire_upstream_slot", wait_for_slot)
    async with completions_client(services, include_messages=True) as client:
        body = {**chat_request(), "max_tokens": 8}
        task = asyncio.create_task(client.post(path, json=body))
        await asyncio.wait_for(entered.wait(), 3)
        await activate_nimbus(db, rec)
        resume.set()
        response = await task
    assert (response.status_code, sent) == (503, [])


@pytest.mark.asyncio
async def test_return_to_fixed() -> None:
    services, db, _, rec = make_default_world()
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:cloud-9101", port=9101)
    await rec.reconcile_model(MODEL_ID)
    await activate_nimbus(db, rec)
    db.settings.pop(nimbus_routes.SETTING_KEY)
    db.bump(MODEL_ID)
    latest = await rec.reconcile_model(MODEL_ID)
    assert latest is not None and latest.strategy == "fixed"
    async with completions_client(services) as client:
        response = await client.post(CHAT_PATH, json=chat_request())
    assert response.status_code == 200, rec.security_gate.policy_for(MODEL_ID)


@pytest.mark.asyncio
@pytest.mark.parametrize("boot", ["seed", "startup", "normal"])
async def test_request_keeps_original_weights(monkeypatch: pytest.MonkeyPatch, boot: str) -> None:
    services, db, store, rec = make_default_world()
    a, b = make_catalog_endpoint("first", 9101), make_catalog_endpoint("second", 9102)
    services.router.weight_override_resolver = services.weight_override_resolver = (
        WeightOverrideResolver(store)
    )
    services.router.register_route(MODEL_ID, [(a, 1.0), (b, 0.0)])
    rec.seed_from_services()
    # Keep the original endpoint's new weight positive to avoid the zero-weight gate.
    monkeypatch.setattr("routing.routers.random.random", lambda: 0.5)
    if boot == "startup":
        assert not await rec.reconcile_all(op_store=store, start_managed=False, is_cold_start=True)
    if boot == "normal":
        await rec.reconcile_model(MODEL_ID)
    bound = rec.live_table.resolve(MODEL_ID)
    assert bound is not None
    entered, resume = pause_auth(monkeypatch)
    async with completions_client(services) as client:
        task = asyncio.create_task(client.post(CHAT_PATH, json=chat_request()))
        await asyncio.wait_for(entered.wait(), 3)
        leased = bound.active_leases
        db.weights[(MODEL_ID, "first")] = 0.01
        db.weights[(MODEL_ID, "second")] = 1.0
        db.bump(MODEL_ID)
        await rec.reconcile_model(MODEL_ID)
        resume.set()
        response = await task
    assert (response.status_code, a.chat_calls, b.chat_calls, leased) == (200, 1, 0, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["_compile_candidate_bundle_with_creds", "check_stamp_fresh"])
async def test_revocation_before_publication(monkeypatch: pytest.MonkeyPatch, phase: str) -> None:
    """Once the worker observes the provider change, don't keep sending on the old pool."""
    services, db, store, rec = make_default_world()
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:cloud-9101", port=9101, api_key_id=None)
    initial = await rec.reconcile_model(MODEL_ID)
    assert initial is not None
    cloud = initial.endpoints[0].adapter
    await dynamic_keys.reconcile_db_keys(store)
    assert cloud._key_pool.size("free") == 1

    sync = RoutingSynchronizer(services, FakeSyncPool(db))
    assert await sync.refresh() is True

    live_bundle = rec.live_table.resolve(MODEL_ID)
    assert live_bundle is not None
    cloud = live_bundle.endpoints[0].adapter
    assert cloud._key_pool.size("free") == 1
    db.keys["k-cloud"] = ("chutes", KEY, "disabled", "free")
    db.bump(PROVIDERS_SCOPE)
    entered, resume = asyncio.Event(), asyncio.Event()
    orig = getattr(rec, phase)

    async def paused(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        await asyncio.wait_for(resume.wait(), 5)
        return await orig(*args, **kwargs)

    monkeypatch.setattr(rec, phase, paused)
    refresh = asyncio.create_task(sync.refresh())
    await asyncio.wait_for(entered.wait(), 3)
    sent = intercept_http(monkeypatch, cloud)
    async with completions_client(services) as client:
        response = await client.post(CHAT_PATH, json=chat_request())
    resume.set()
    assert await asyncio.wait_for(refresh, 5)
    assert cloud._key_pool.size("free") == 0
    assert not sent, (response.status_code, sent)


@pytest.mark.asyncio
async def test_nimbus_routewise_slo_inheritance_and_two_worker_consistency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Global & per-model RouteWise SLO changes under Nimbus propagate and match a fresh worker."""
    monkeypatch.setattr(live.COORDINATOR, "reporter", None)

    def _build_worker(db: Any, *, models_config: dict[str, dict[str, Any]] | None = None):
        op_store = FakeOperationalStore(db)
        health = EndpointHealthRegistry()
        gate = RoutingSecurityGate()
        live_table = LiveRoutingTable(security_gate=gate)
        router = FixedRouter(health_registry=health, dispatch_gate=gate)
        deps = RouterBuildDependencies(health_registry=health, dispatch_gate=gate)
        registry = ModelRouterRegistry(
            models_config=dict(models_config or {}),
            shared_fixed_router=router,
            dependencies=deps,
        )
        rw_resolver = RouteWiseSettingsResolver(op_store, None, registry)
        services = AppServices(
            router=router,
            operational_store=op_store,
            model_router_registry=registry,
            routewise_settings_resolver=rw_resolver,
            live_routing_table=live_table,
        )
        rec = bind_versioned_reconciler(
            services,
            db,
            adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
        )
        return services, op_store, rec, rw_resolver

    services_1, db, _store_1, rec_1 = make_default_world()
    rw_resolver_1 = RouteWiseSettingsResolver(
        services_1.operational_store,
        None,
        services_1.model_router_registry,
        live_table=services_1.live_routing_table,
    )
    services_1.routewise_settings_resolver = rw_resolver_1
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:cloud-9101", port=9101)
    db.bump(MODEL_ID)

    # Also register a catalog model with explicit budget_alpha to confirm catalog fields survive.
    cat_model = "cat-nimbus-rw"
    cat_config = {
        cat_model: {
            "router": "routewise",
            "router_params": {"budget_alpha": 0.4},
        }
    }
    services_1.model_router_registry._configs[cat_model] = dict(cat_config[cat_model])
    cat_cloud = make_catalog_endpoint(f"{cat_model}:cloud-9201", 9201, model_id=cat_model)
    services_1.router.register_route(cat_model, [(cat_cloud, 1.0)])
    rec_1.seed_from_services()

    nimbus_doc = {
        MODEL_ID: {
            "active": True,
            "cloud_ttft": {"fixed_ms": 100, "per_input_token_ms": 0.04},
            "cloud_max_input_tokens": 4096,
            "remote_strategy": "routewise",
            "engines": [
                {
                    "route_id": "nimbus-0000000000000001",
                    "instance_id": None,
                    "base_url": "http://127.0.0.1:30001/v1",
                    "provider_model_id": "local/qwen3",
                    "api_key_id": None,
                    "admission_lease_socket": "/tmp/nimbus-slo-1.sock",
                    "weight": 1.0,
                    "disabled": False,
                }
            ],
        },
        cat_model: {
            "active": True,
            "cloud_ttft": {"fixed_ms": 100, "per_input_token_ms": 0.04},
            "cloud_max_input_tokens": 4096,
            "remote_strategy": "routewise",
            "engines": [
                {
                    "route_id": "nimbus-0000000000000002",
                    "instance_id": None,
                    "base_url": "http://127.0.0.1:30002/v1",
                    "provider_model_id": "local/cat",
                    "api_key_id": None,
                    "admission_lease_socket": "/tmp/nimbus-slo-2.sock",
                    "weight": 1.0,
                    "disabled": False,
                }
            ],
        },
    }
    db.settings["routewise_latency_slo_sec"] = "2.5"
    db.bump(ROUTEWISE_DEFAULTS_SCOPE)
    db.settings[nimbus_routes.SETTING_KEY] = json.dumps(nimbus_doc)
    db.bump(MODEL_ID)
    db.bump(cat_model)

    sync_1 = RoutingSynchronizer(services_1, FakeSyncPool(db))
    try:
        # 1. Enable Nimbus + RouteWise with global SLO=2.5s -> active SLO 2.5s.
        assert await sync_1.refresh() is True
        assert sync_1.state == "applied"
        b1 = rec_1.live_table.resolve(MODEL_ID)
        assert b1 is not None and b1.strategy == "nimbus"
        rw_1 = routewise_router_for(b1.router)
        assert rw_1 is not None and rw_1.config.latency_slo_sec == 2.5

        # 2. Update global SLO to 4.5s -> Worker 1 must pick up 4.5s.
        db.settings["routewise_latency_slo_sec"] = "4.5"
        db.bump(ROUTEWISE_DEFAULTS_SCOPE)
        assert await sync_1.refresh() is True
        assert sync_1.state == "applied"
        b1 = rec_1.live_table.resolve(MODEL_ID)
        assert b1 is not None
        rw_1 = routewise_router_for(b1.router)
        assert rw_1 is not None and rw_1.config.latency_slo_sec == 4.5

        # Catalog model keeps explicit catalog budget_alpha=0.4 while inheriting global SLO=4.5s.
        cat_b1 = rec_1.live_table.resolve(cat_model)
        assert cat_b1 is not None
        cat_rw_1 = routewise_router_for(cat_b1.router)
        assert cat_rw_1 is not None
        assert cat_rw_1.config.budget_alpha == 0.4
        assert cat_rw_1.config.latency_slo_sec == 4.5

        # 3. Set per-model override to 6.5s -> Worker 1 must pick up 6.5s.
        override_key = f"model_routewise_setting:routewise_latency_slo_sec:{MODEL_ID}"
        db.settings[override_key] = "6.5"
        db.bump(MODEL_ID)
        assert await sync_1.refresh() is True
        b1 = rec_1.live_table.resolve(MODEL_ID)
        assert b1 is not None
        rw_1 = routewise_router_for(b1.router)
        assert rw_1 is not None and rw_1.config.latency_slo_sec == 6.5

        # 4. Delete per-model override -> Worker 1 must return to global 4.5s (not stuck at 6.5s).
        db.settings.pop(override_key)
        db.bump(MODEL_ID)
        assert await sync_1.refresh() is True
        b1 = rec_1.live_table.resolve(MODEL_ID)
        assert b1 is not None
        rw_1 = routewise_router_for(b1.router)
        assert rw_1 is not None and rw_1.config.latency_slo_sec == 4.5

        # RouteWiseSettingsResolver must report global_default (not stale model_config).
        await rw_resolver_1.load_all()
        resolved_1 = await rw_resolver_1.resolve_model(MODEL_ID)
        assert resolved_1["routewise_latency_slo_sec"].value == 4.5
        assert resolved_1["routewise_latency_slo_sec"].source == "global_default"

        # 5. Subsequent sync stays at 4.5s.
        assert await sync_1.refresh() is True
        b1_after = rec_1.live_table.resolve(MODEL_ID)
        assert b1_after is not None
        rw_1_after = routewise_router_for(b1_after.router)
        assert rw_1_after is not None and rw_1_after.config.latency_slo_sec == 4.5

        # 6. Brand-new Worker 2 booting from the exact same DB matches Worker 1 identically.
        services_2, _store_2, rec_2, _rw_res_2 = _build_worker(db, models_config=cat_config)
        cat_cloud_2 = make_catalog_endpoint(f"{cat_model}:cloud-9201", 9201, model_id=cat_model)
        services_2.router.register_route(cat_model, [(cat_cloud_2, 1.0)])
        rec_2.seed_from_services()
        sync_2 = RoutingSynchronizer(services_2, FakeSyncPool(db))
        try:
            assert await sync_2.refresh() is True
            assert sync_1.state == "applied"
            assert sync_2.state == "applied"
            b2 = rec_2.live_table.resolve(MODEL_ID)
            assert b2 is not None
            rw_2 = routewise_router_for(b2.router)
            assert rw_2 is not None
            assert rw_2.config.latency_slo_sec == 4.5
            assert b1_after.stamp == b2.stamp
        finally:
            for managed in list(services_2.managed_routers):
                await managed.stop()
    finally:
        for managed in list(services_1.managed_routers):
            await managed.stop()


@pytest.mark.asyncio
async def test_refresh_avoids_quadratic_full_table_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """50-model refreshes must keep full-table route config/candidate reads O(1), not O(N^2)."""
    monkeypatch.setattr(live.COORDINATOR, "reporter", None)

    class CountingOperationalStore(FakeOperationalStore):
        def __init__(self, db: InMemoryVersionedRoutingDB) -> None:
            super().__init__(db)
            self.all_configs_calls = 0
            self.all_candidates_calls = 0
            self.all_states_calls = 0
            self.all_states_rows = 0
            self.model_states_calls = 0
            self.model_states_rows = 0

        def reset_counts(self) -> None:
            self.all_configs_calls = 0
            self.all_candidates_calls = 0
            self.all_states_calls = 0
            self.all_states_rows = 0
            self.model_states_calls = 0
            self.model_states_rows = 0

        async def list_all_provider_route_configs(self) -> list[dict[str, Any]]:
            self.all_configs_calls += 1
            return await super().list_all_provider_route_configs()

        async def list_all_provider_route_candidates(self) -> list[dict[str, Any]]:
            self.all_candidates_calls += 1
            return await super().list_all_provider_route_candidates()

        async def list_all_provider_route_states(self) -> list[dict[str, Any]]:
            self.all_states_calls += 1
            rows = await super().list_all_provider_route_states()
            self.all_states_rows += len(rows)
            return rows

        async def list_provider_route_states_for_model(self, model_id: str) -> list[dict[str, Any]]:
            self.model_states_calls += 1
            rows = await super().list_provider_route_states_for_model(model_id)
            self.model_states_rows += len(rows)
            return rows

    db = InMemoryVersionedRoutingDB()
    shared_key = "sk-shared-pool-1234567890"
    pin_key = "sk-pinned-only-0987654321"
    db.keys["k-shared"] = ("chutes", shared_key, "active", "free")
    db.keys["k-pin"] = ("chutes", pin_key, "active", "free")
    db.bump(PROVIDERS_SCOPE)

    model_count = 50
    for i in range(model_count):
        mid = f"scale-model-{i:02d}"
        db.settings[f"model_router_strategy:{mid}"] = "fixed"
        db.settings[f"model_required_role:{mid}"] = "free"
        seed_cloud_candidate(
            db,
            model_id=mid,
            route_id=f"{mid}:cloud-{9100 + i}",
            port=9100 + i,
            api_key_id=None,
        )
        disabled_rid = f"{mid}:disabled-{9200 + i}"
        seed_cloud_candidate(
            db,
            model_id=mid,
            route_id=disabled_rid,
            port=9200 + i,
            api_key_id=None,
        )
        db.route_states[(mid, disabled_rid)] = (True, False)
        db.bump(mid)

    def _assert_per_model_bundle_states() -> None:
        retained_total = 0
        for mid, bundle in live_table.all_bundles().items():
            resolver = bundle.route_table.route_state_resolver
            assert resolver is not None
            states = getattr(resolver, "_states", {})
            assert set(states.keys()) == {(mid, f"{mid}:disabled-{9200 + int(mid[-2:])}")}
            retained_total += len(states)
        assert retained_total == model_count

    store = CountingOperationalStore(db)
    cfg_store = FakeConfigStore(db)
    monkeypatch.setattr(app_config, "attached_store", lambda: cfg_store)

    health = EndpointHealthRegistry()
    gate = RoutingSecurityGate()
    live_table = LiveRoutingTable(security_gate=gate)
    router = FixedRouter(health_registry=health, dispatch_gate=gate)
    deps = RouterBuildDependencies(health_registry=health, dispatch_gate=gate)
    registry = ModelRouterRegistry(models_config={}, shared_fixed_router=router, dependencies=deps)
    services = AppServices(
        router=router,
        operational_store=store,
        model_router_registry=registry,
        live_routing_table=live_table,
    )
    # Use the real, unpatched RoutingReconciler.read_snapshot and check_stamp_fresh.
    reconciler = RoutingReconciler(
        services,
        live_table=live_table,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
    )
    services.routing_reconciler = reconciler
    sync = RoutingSynchronizer(services, FakeSyncPool(db))

    # 1. Cold start across 50 models: O(1) full-table reads and O(N) per-model state reads.
    assert await sync.refresh() is True
    assert sync.state == "applied"
    assert len(live_table.all_bundles()) == model_count
    assert store.all_configs_calls <= 2
    assert store.all_candidates_calls <= 2
    assert store.all_states_calls == 0
    assert store.model_states_calls == model_count
    assert store.model_states_rows == model_count
    _assert_per_model_bundle_states()

    # All 50 models initially share both active DB keys.
    b_other = live_table.resolve("scale-model-01")
    assert b_other is not None
    assert set(b_other.endpoints[0].adapter._key_pool.snapshot_keys()) == {shared_key, pin_key}

    # 2. Global @providers refresh across all 50 models: 1 config + 1 candidate full scan,
    #    0 full-table state reads, and 50 per-model state rows read (not 2,500).
    store.reset_counts()
    db.bump(PROVIDERS_SCOPE)
    assert await sync.refresh() is True
    assert store.all_configs_calls == 1
    assert store.all_candidates_calls == 1
    assert store.all_states_calls == 0
    assert store.model_states_calls == model_count
    assert store.model_states_rows == model_count
    _assert_per_model_bundle_states()

    # 3. @routewise_defaults refresh across all 50 models: 0 full-table reads inside model snapshots
    # and stamp checks (only the single post-refresh reconcile_db_keys pass runs).
    store.reset_counts()
    orig_read = reconciler.read_snapshot
    orig_check = reconciler.check_stamp_fresh
    per_model_full_scans = 0

    async def tracked_read(*args: Any, **kwargs: Any) -> Any:
        nonlocal per_model_full_scans
        before = store.all_configs_calls + store.all_candidates_calls + store.all_states_calls
        res = await orig_read(*args, **kwargs)
        per_model_full_scans += (
            store.all_configs_calls + store.all_candidates_calls + store.all_states_calls
        ) - before
        return res

    async def tracked_check(*args: Any, **kwargs: Any) -> tuple[bool, bool]:
        nonlocal per_model_full_scans
        before = store.all_configs_calls + store.all_candidates_calls + store.all_states_calls
        res = await orig_check(*args, **kwargs)
        per_model_full_scans += (
            store.all_configs_calls + store.all_candidates_calls + store.all_states_calls
        ) - before
        return res

    monkeypatch.setattr(reconciler, "read_snapshot", tracked_read)
    monkeypatch.setattr(reconciler, "check_stamp_fresh", tracked_check)
    db.settings["routewise_latency_slo_sec"] = "4.0"
    db.bump(ROUTEWISE_DEFAULTS_SCOPE)
    assert await sync.refresh() is True
    assert per_model_full_scans == 0
    assert store.all_configs_calls <= 1
    assert store.all_candidates_calls <= 1
    assert store.all_states_calls == 0
    assert store.model_states_calls == model_count
    assert store.model_states_rows == model_count
    _assert_per_model_bundle_states()

    # 4. Pinning k-pin to scale-model-00 bumps both model + @providers (matching 0046 triggers),
    # immediately excludes pin_key from all 49 other models' shared pools, and stays O(1).
    store.reset_counts()
    per_model_full_scans = 0
    db.candidates[("scale-model-00", "scale-model-00:cloud-9100")]["api_key_id"] = "k-pin"
    db.bump("scale-model-00")
    db.bump(PROVIDERS_SCOPE)
    assert await sync.refresh() is True
    assert per_model_full_scans == 0
    assert store.all_configs_calls == 1
    assert store.all_candidates_calls == 1
    assert store.all_states_calls == 0
    assert store.model_states_calls == model_count
    assert store.model_states_rows == model_count
    _assert_per_model_bundle_states()

    b_pinned = live_table.resolve("scale-model-00")
    b_other_after = live_table.resolve("scale-model-01")
    assert b_pinned is not None and b_other_after is not None
    assert set(b_pinned.endpoints[0].adapter._key_pool.snapshot_keys()) == {pin_key}
    assert set(b_other_after.endpoints[0].adapter._key_pool.snapshot_keys()) == {shared_key}


@pytest.mark.asyncio
async def test_catalog_routewise_with_stale_offload_serves_200_and_treats_offload_inactive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Catalog RouteWise model with a leftover DB offload policy stays 200 (offload inactive)."""
    monkeypatch.setattr(live.COORDINATOR, "reporter", None)
    services, db, store, rec = make_default_world()
    offload_resolver = OffloadRouteResolver(store)
    services.offload_route_resolver = offload_resolver
    services.router.offload_policy_resolver = AppliedOffloadPolicies(
        offload_resolver, services.model_router_registry, services.router
    )

    cat_model = "cat-routewise-stale-offload"
    services.model_router_registry._configs[cat_model] = {"router": "routewise"}
    primary = make_catalog_endpoint(f"{cat_model}:primary", 9301, model_id=cat_model)
    offload = make_catalog_endpoint(f"{cat_model}:offload", 9302, model_id=cat_model)
    services.router.register_route(cat_model, [(primary, 1.0), (offload, 1.0)])
    # Also register MODEL_ID as a Fixed runtime model with one route for the negative guardrail test.
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:fixed-1", port=9303)
    rec.seed_from_services()

    # Leave a historical offload policy in DB after Catalog changed default strategy to routewise.
    db.settings[offload_route_setting_key(cat_model)] = encode_offload_policy(
        OffloadPolicy(route_id=f"{cat_model}:offload", wait_seconds=2.0)
    )
    db.bump(cat_model)

    sync = RoutingSynchronizer(services, FakeSyncPool(db))
    try:
        # Cold start + two subsequent sync refreshes must all succeed without fencing the model.
        failures = await rec.reconcile_all(op_store=store, start_managed=False, is_cold_start=True)
        assert not failures
        assert rec.security_gate.transition_block_for(cat_model) is None

        bundle = rec.live_table.resolve(cat_model)
        assert bundle is not None
        assert bundle.strategy == "routewise"
        assert bundle.route_table.offload_policy_resolver is None
        # Stored record remains visible to Admin (so Admin can inspect/clear it as inactive),
        # while AppliedOffloadPolicies treats it as inactive for non-fixed models.
        assert offload_resolver.get_offload_policy(cat_model) is not None
        assert services.router.offload_policy_resolver.get_offload_policy(cat_model) is None

        async with completions_client(services) as client:
            assert (await client.post(CHAT_PATH, json=chat_request(cat_model))).status_code == 200
            for _ in range(2):
                db.bump(cat_model)
                assert await sync.refresh() is True
                assert sync.state == "applied"
                assert (
                    await client.post(CHAT_PATH, json=chat_request(cat_model))
                ).status_code == 200

            # Clearing the leftover offload policy keeps serving 200 cleanly.
            db.settings.pop(offload_route_setting_key(cat_model))
            db.bump(cat_model)
            assert await sync.refresh() is True
            assert offload_resolver.get_offload_policy(cat_model) is None
            assert (await client.post(CHAT_PATH, json=chat_request(cat_model))).status_code == 200

        # Guardrail preserved: an explicit DB strategy override to routewise on a Fixed model
        # while an offload policy is still stored continues to raise RoutingConflictError.
        db.settings[offload_route_setting_key(MODEL_ID)] = encode_offload_policy(
            OffloadPolicy(route_id=f"{MODEL_ID}:fixed-1", wait_seconds=2.0)
        )
        db.settings[f"model_router_strategy:{MODEL_ID}"] = "routewise"
        db.bump(MODEL_ID)
        with pytest.raises(RoutingConflictError):
            await rec.reconcile_model(MODEL_ID, start_managed=False)
    finally:
        for managed in list(services.managed_routers):
            await managed.stop()


@pytest.mark.asyncio
async def test_consecutive_publish_a_b_c_keeps_draining_hedge_primary_adapter_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Consecutive publishes A -> B (reusing router) -> C (deleting primary) must not close
    a losing hedge primary adapter before its async cleanup task completes."""
    primary_started = asyncio.Event()
    primary_closing = asyncio.Event()
    primary_allow_close = asyncio.Event()
    backup_allow_win = asyncio.Event()

    primary_rid = f"{MODEL_ID}:primary"
    backup_rid = f"{MODEL_ID}:backup"

    async def slow_primary_stream(_adapter: ControlledAdapter, _messages: Any, _params: Any):
        primary_started.set()
        try:
            await asyncio.sleep(60)
            yield "data: [DONE]\n\n"
        finally:
            primary_closing.set()
            await asyncio.wait_for(primary_allow_close.wait(), 5)

    async def winning_backup_stream(_adapter: ControlledAdapter, _messages: Any, _params: Any):
        await asyncio.wait_for(backup_allow_win.wait(), 5)
        chunk = {
            "id": "chatcmpl-backup-abc",
            "object": "chat.completion.chunk",
            "created": 1700000000,
            "model": MODEL_ID,
            "choices": [{"index": 0, "delta": {"content": "backup-won"}, "finish_reason": None}],
        }
        yield chunk
        yield "data: [DONE]\n\n"

    def _adapter_factory(_kind: str, cfg: Any) -> ControlledAdapter:
        endpoint_id = cfg.endpoint_id if hasattr(cfg, "endpoint_id") else cfg.get("endpoint_id")
        if endpoint_id == primary_rid:
            return ControlledAdapter(cfg, on_stream=slow_primary_stream)
        if endpoint_id == backup_rid:
            return ControlledAdapter(cfg, on_stream=winning_backup_stream)
        return ControlledAdapter(cfg)

    services, db, _store, rec = make_default_world(adapter_factory=_adapter_factory)
    db.settings[f"model_router_strategy:{MODEL_ID}"] = "routewise"
    seed_cloud_candidate(db, route_id=primary_rid, port=9401, weight=1.0)
    seed_cloud_candidate(db, route_id=backup_rid, port=9402, weight=1.0)
    # Give primary lower cost so RouteWise deterministically selects primary first.
    db.candidates[(MODEL_ID, primary_rid)]["pricing"] = {"prompt": "0.0001", "completion": "0.0001"}
    db.candidates[(MODEL_ID, backup_rid)]["pricing"] = {"prompt": "0.01", "completion": "0.01"}
    db.bump(MODEL_ID)

    try:
        # 1. Publish version A with RouteWise primary + backup.
        bundle_a = await rec.reconcile_model(MODEL_ID)
        assert bundle_a is not None and bundle_a.strategy == "routewise"
        ep_by_id = {ep.spec.route_id: ep.adapter for ep in bundle_a.endpoints}
        primary_adapter = ep_by_id[primary_rid]
        backup_adapter = ep_by_id[backup_rid]
        router_a = bundle_a.router

        router_a_stop_calls: list[bool] = []
        router_a_stopped = asyncio.Event()
        orig_router_a_stop = router_a.stop

        async def _tracked_router_a_stop() -> None:
            router_a_stop_calls.append(bool(getattr(router_a, "_lifecycle_started", False)))
            await orig_router_a_stop()
            router_a_stopped.set()

        monkeypatch.setattr(router_a, "stop", _tracked_router_a_stop)

        # Force deterministic stream hedging at 0.01s onto backup_adapter on the real RouteWiseRouter.
        monkeypatch.setattr(
            router_a,
            "_select_hedge_plan",
            lambda **_kw: HedgePlan(checkpoints_sec=(0.01,), latency_slo_sec=1.0),
        )
        monkeypatch.setattr(
            router_a,
            "_select_checkpoint_backup",
            lambda **_kw: CheckpointBackupDispatch(
                backup=router_a._leaf_for_adapter(backup_adapter, MODEL_ID),
                elapsed_sec=0.01,
                release=lambda: None,
            ),
        )

        # 2. Start a streaming request under version A; wait until primary leg is active.
        async with completions_client(services) as client:
            req_task = asyncio.create_task(
                client.post(CHAT_PATH, json=chat_request(MODEL_ID, stream=True))
            )
            await asyncio.wait_for(primary_started.wait(), 5)
            assert bundle_a.active_leases == 1

            # 3. Publish equivalent version B reusing router_a (rebinds router-level fork source to B).
            db.bump(MODEL_ID)
            bundle_b = await rec.reconcile_model(MODEL_ID)
            assert bundle_b is not None and bundle_b is not bundle_a
            assert bundle_b.router is router_a
            assert bundle_a.retired is True and bundle_a.drained is False
            assert bundle_b.active_leases == 0

            # 4. Publish version C removing primary route -> idle bundle_b drains immediately.
            del db.candidates[(MODEL_ID, primary_rid)]
            db.bump(MODEL_ID)
            bundle_c = await rec.reconcile_model(MODEL_ID)
            assert bundle_c is not None and bundle_c is not bundle_b
            assert bundle_c.router is not router_a
            assert bundle_b.drained is True
            assert primary_adapter.aclose_calls == 0
            assert len(router_a_stop_calls) == 0

            # 5. Let backup win and complete the HTTP stream while primary is still closing asynchronously.
            backup_allow_win.set()
            response = await asyncio.wait_for(req_task, 5)
            assert response.status_code == 200
            assert "backup-won" in response.text

            await asyncio.wait_for(primary_closing.wait(), 5)
            # Drain any already-scheduled tasks (must be none for router_a or primary_adapter).
            await services.live_routing_table.await_drain_tasks()

            # Primary cleanup must hold a forked lease on bundle_a, keeping primary_adapter and router_a alive.
            assert primary_adapter.aclose_calls == 0
            assert len(router_a_stop_calls) == 0
            assert bundle_a.active_leases == 1
            assert bundle_a.drained is False

            # 6. Finish primary cleanup -> forked lease releases, bundle_a drains, adapter & router close once.
            primary_allow_close.set()
            await asyncio.wait_for(router_a_stopped.wait(), 5)
            await services.live_routing_table.await_drain_tasks()
            assert bundle_a.active_leases == 0
            assert bundle_a.drained is True
            assert primary_adapter.aclose_calls == 1
            assert router_a_stop_calls == [True]

            # 7. Version C's router continues serving new requests normally.
            post_resp = await client.post(CHAT_PATH, json=chat_request(MODEL_ID, stream=False))
            assert post_resp.status_code == 200
            assert f"served-by:{backup_rid}" in post_resp.text
    finally:
        primary_allow_close.set()
        backup_allow_win.set()
        for managed in list(services.managed_routers):
            await managed.stop()
        await services.live_routing_table.await_drain_tasks()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
async def test_nimbus_streaming_preserves_admission_terms_through_bundle_lease_wrapper(
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    """Bundle lease wrapping must not clobber Nimbus UPSTREAM_ADMISSION across stream yields."""
    acquired: list[dict[str, Any]] = []

    class _FakeLease:
        def __init__(self) -> None:
            self.engine_fields: dict[str, Any] = {}

        async def __aenter__(self) -> _FakeLease:
            return self

        async def __aexit__(self, *_args: object) -> bool:
            return False

        def sent(self) -> None:
            return None

        def observe(self, produced: int) -> int:
            return produced

        def complete(self, *_args: Any) -> None:
            return None

    class _FakeLeaseClient:
        is_open = True

        async def acquire(self, **kwargs: Any) -> _FakeLease:
            acquired.append(dict(kwargs))
            return _FakeLease()

    async def _fake_stream_post(**_kwargs: Any):
        chunk = {
            "id": "chatcmpl-nimbus-local",
            "object": "chat.completion.chunk",
            "created": 1700000000,
            "model": MODEL_ID,
            "choices": [{"index": 0, "delta": {"content": "from-local"}, "finish_reason": None}],
        }
        done = {
            "id": "chatcmpl-nimbus-local",
            "object": "chat.completion.chunk",
            "created": 1700000000,
            "model": MODEL_ID,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 2, "total_tokens": 14},
        }
        yield f"data: {json.dumps(chunk)}\n\n"
        yield f"data: {json.dumps(done)}\n\n"
        yield "data: [DONE]\n\n"

    def _adapter_factory(_kind: str, cfg: Any) -> Any:
        admission = (
            cfg.get("admission") if isinstance(cfg, dict) else getattr(cfg, "admission", None)
        )
        if admission == "nimbus":
            adapter = OpenAICompatAdapter(
                cfg if isinstance(cfg, ModelConfig) else ModelConfig(**cfg)
            )
            adapter.http = SimpleNamespace(stream_post=_fake_stream_post)
            return adapter
        return ControlledAdapter(cfg)

    async def _fake_client(_path: str) -> _FakeLeaseClient:
        return _FakeLeaseClient()

    monkeypatch.setattr(nimbus_lease, "_client", _fake_client)

    services, db, _store, rec = make_default_world(adapter_factory=_adapter_factory)
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:cloud-9101", port=9101)
    try:
        await activate_nimbus(db, rec, cloud_max_input_tokens=4096)
        async with completions_client(services) as client:
            response = await client.post(
                CHAT_PATH,
                json=chat_request(MODEL_ID, stream=stream),
                headers={"X-Session-Id": "abc"},
            )
        assert response.status_code == 200
        if stream:
            assert "from-local" in response.text
            assert '"error"' not in response.text
        else:
            assert response.json()["choices"][0]["message"]["content"] == "from-local"
        assert len(acquired) == 1
        call = acquired[0]
        assert math.isfinite(call["remote_ttft_ms"])
        assert call["remote_ttft_ms"] > 100.0
        assert call["remote_ttft_fixed_ms"] == 100.0
        assert call["remote_ttft_per_token_ms"] == 0.04
        assert call["session_id"] == "abc"
    finally:
        for managed in list(services.managed_routers):
            await managed.stop()


@pytest.mark.asyncio
async def test_fixed_streaming_preserves_first_token_watch_through_bundle_lease_wrapper() -> None:
    """Bundle lease wrapping must not erase UPSTREAM_DISPATCH_WATCH and falsely trigger offload."""
    primary_rid = f"{MODEL_ID}:primary"
    offload_rid = f"{MODEL_ID}:offload"

    async def _buffered_primary_stream(_adapter: ControlledAdapter, _messages: Any, _params: Any):
        # Engine delivers its first token before the offload deadline, then buffers output
        # beyond wait_seconds before emitting the first visible SSE chunk.
        dispatch_watch.report_first_token()
        await asyncio.sleep(0.14)
        chunk = {
            "id": "chatcmpl-primary",
            "object": "chat.completion.chunk",
            "created": 1700000000,
            "model": MODEL_ID,
            "choices": [
                {"index": 0, "delta": {"content": "served-by-primary"}, "finish_reason": None}
            ],
        }
        yield chunk
        yield "data: [DONE]\n\n"

    async def _offload_stream(_adapter: ControlledAdapter, _messages: Any, _params: Any):
        chunk = {
            "id": "chatcmpl-offload",
            "object": "chat.completion.chunk",
            "created": 1700000000,
            "model": MODEL_ID,
            "choices": [
                {"index": 0, "delta": {"content": "served-by-offload"}, "finish_reason": None}
            ],
        }
        yield chunk
        yield "data: [DONE]\n\n"

    def _adapter_factory(_kind: str, cfg: Any) -> ControlledAdapter:
        endpoint_id = cfg.endpoint_id if hasattr(cfg, "endpoint_id") else cfg.get("endpoint_id")
        if endpoint_id == primary_rid:
            return ControlledAdapter(cfg, on_stream=_buffered_primary_stream)
        if endpoint_id == offload_rid:
            return ControlledAdapter(cfg, on_stream=_offload_stream)
        return ControlledAdapter(cfg)

    services, db, _store, rec = make_default_world(adapter_factory=_adapter_factory)
    seed_cloud_candidate(db, route_id=primary_rid, port=9501, weight=1.0)
    seed_cloud_candidate(db, route_id=offload_rid, port=9502, weight=1.0)
    db.settings[offload_route_setting_key(MODEL_ID)] = encode_offload_policy(
        OffloadPolicy(route_id=offload_rid, wait_seconds=0.06)
    )
    db.bump(MODEL_ID)

    bundle = await rec.reconcile_model(MODEL_ID)
    assert bundle is not None and bundle.strategy == "fixed"
    by_rid = {ep.spec.route_id: ep.adapter for ep in bundle.endpoints}
    primary_adapter = by_rid[primary_rid]
    offload_adapter = by_rid[offload_rid]

    async with completions_client(services) as client:
        response = await client.post(CHAT_PATH, json=chat_request(MODEL_ID, stream=True))
    assert response.status_code == 200
    assert "served-by-primary" in response.text
    assert "served-by-offload" not in response.text
    assert primary_adapter.stream_calls == 1
    assert offload_adapter.stream_calls == 0


def test_intercept_http_does_not_pollute_shared_http_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """intercept_http must replace adapter.http per-instance, never mutate AsyncHTTPClient.shared()."""
    shared = AsyncHTTPClient.shared()
    assert "json_post" not in shared.__dict__
    adapter = make_catalog_endpoint("isolated-http", 9510)
    with monkeypatch.context() as mp:
        intercept_http(mp, adapter)
        assert adapter.http is not shared
        assert "json_post" not in shared.__dict__
    assert "json_post" not in shared.__dict__


@pytest.mark.asyncio
@pytest.mark.parametrize("release_order", ["a_first", "b_first"])
@pytest.mark.parametrize("transition", ["replace_c", "delete_model"])
async def test_shared_router_with_concurrent_a_and_b_leases_stops_once_after_both_drain(
    monkeypatch: pytest.MonkeyPatch,
    release_order: str,
    transition: str,
) -> None:
    """When A and B share R1 and both hold active leases, R1 stops once only after both drain."""
    services, db, _store, rec = make_default_world()
    db.settings[f"model_router_strategy:{MODEL_ID}"] = "routewise"
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:ep1", port=9601)
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:ep2", port=9602)
    db.bump(MODEL_ID)

    try:
        bundle_a = await rec.reconcile_model(MODEL_ID)
        assert bundle_a is not None
        router_r1 = bundle_a.router
        stop_calls = 0
        stopped_event = asyncio.Event()
        orig_stop = router_r1.stop

        async def _tracked_stop() -> None:
            nonlocal stop_calls
            stop_calls += 1
            await orig_stop()
            stopped_event.set()

        monkeypatch.setattr(router_r1, "stop", _tracked_stop)

        lease_a = bundle_a.acquire_lease()

        # Publish equivalent B reusing R1, and acquire a lease on B too.
        db.bump(MODEL_ID)
        bundle_b = await rec.reconcile_model(MODEL_ID)
        assert bundle_b is not None and bundle_b is not bundle_a
        assert bundle_b.router is router_r1
        lease_b = bundle_b.acquire_lease()

        if transition == "replace_c":
            del db.candidates[(MODEL_ID, f"{MODEL_ID}:ep1")]
            db.bump(MODEL_ID)
            bundle_c = await rec.reconcile_model(MODEL_ID)
            assert bundle_c is not None and bundle_c.router is not router_r1
        else:
            db.candidates.clear()
            db.bump(MODEL_ID)
            deleted = await rec.reconcile_model(MODEL_ID)
            assert deleted is None

        await services.live_routing_table.await_drain_tasks()
        assert stop_calls == 0

        first_lease, second_lease = (
            (lease_a, lease_b) if release_order == "a_first" else (lease_b, lease_a)
        )
        first_lease.release()
        await services.live_routing_table.await_drain_tasks()
        assert stop_calls == 0

        second_lease.release()
        await asyncio.wait_for(stopped_event.wait(), 5)
        await services.live_routing_table.await_drain_tasks()
        assert stop_calls == 1
        assert bundle_a.drained is True
        assert bundle_b.drained is True
    finally:
        for managed in list(services.managed_routers):
            await managed.stop()
        await services.live_routing_table.await_drain_tasks()


@pytest.mark.asyncio
@pytest.mark.parametrize("transition", ["replace_c", "delete_model"])
async def test_idle_router_immediate_drain_stops_exactly_once(
    monkeypatch: pytest.MonkeyPatch,
    transition: str,
) -> None:
    """Replacing or deleting an idle RouteWise bundle must call stop() exactly once (never twice)."""
    services, db, _store, rec = make_default_world()
    db.settings[f"model_router_strategy:{MODEL_ID}"] = "routewise"
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:ep1", port=9603)
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:ep2", port=9604)
    db.bump(MODEL_ID)

    try:
        bundle_a = await rec.reconcile_model(MODEL_ID)
        assert bundle_a is not None
        router_r1 = bundle_a.router
        stop_calls = 0
        orig_stop = router_r1.stop

        async def _tracked_stop() -> None:
            nonlocal stop_calls
            stop_calls += 1
            await orig_stop()

        monkeypatch.setattr(router_r1, "stop", _tracked_stop)

        if transition == "replace_c":
            del db.candidates[(MODEL_ID, f"{MODEL_ID}:ep1")]
            db.bump(MODEL_ID)
            bundle_c = await rec.reconcile_model(MODEL_ID)
            assert bundle_c is not None and bundle_c.router is not router_r1
        else:
            db.candidates.clear()
            db.bump(MODEL_ID)
            assert await rec.reconcile_model(MODEL_ID) is None

        await services.live_routing_table.await_drain_tasks()
        assert bundle_a.drained is True
        assert stop_calls == 1
    finally:
        for managed in list(services.managed_routers):
            await managed.stop()
        await services.live_routing_table.await_drain_tasks()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transition",
    ["abc_nimbus", "idle_replace_nimbus", "switch_to_fixed", "delete_model"],
)
async def test_nimbus_nested_cloud_routewise_stops_once_after_inflight_drain(
    monkeypatch: pytest.MonkeyPatch,
    transition: str,
) -> None:
    """Replacing or retiring Nimbus (with nested cloud RouteWise) stops outer & inner once after drain."""
    services, db, _store, rec = make_default_world()
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:cloud-1", port=9601)
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:cloud-2", port=9602)

    def _set_nimbus(engine_port: int) -> None:
        db.settings[nimbus_routes.SETTING_KEY] = json.dumps(
            {
                MODEL_ID: {
                    "active": True,
                    "cloud_ttft": {"fixed_ms": 100, "per_input_token_ms": 0.04},
                    "cloud_max_input_tokens": 4096,
                    "remote_strategy": "routewise",
                    "engines": [
                        {
                            "route_id": "nimbus-0000000000000001",
                            "instance_id": None,
                            "base_url": f"http://127.0.0.1:{engine_port}/v1",
                            "provider_model_id": "local/qwen3",
                            "api_key_id": None,
                            "admission_lease_socket": "/tmp/nimbus-nested.sock",
                            "weight": 1.0,
                            "disabled": False,
                        }
                    ],
                }
            }
        )
        db.bump(MODEL_ID)

    try:
        _set_nimbus(30101)
        bundle_a = await rec.reconcile_model(MODEL_ID)
        assert bundle_a is not None and bundle_a.strategy == "nimbus"
        nimbus_a = bundle_a.router
        inner_rw_a = routewise_router_for(nimbus_a)
        assert inner_rw_a is not None

        nimbus_stops = 0
        inner_rw_stops = 0
        nimbus_stopped = asyncio.Event()
        orig_nimbus_stop = nimbus_a.stop
        orig_inner_rw_stop = inner_rw_a.stop

        async def _tracked_nimbus_stop() -> bool:
            nonlocal nimbus_stops
            nimbus_stops += 1
            result = await orig_nimbus_stop()
            nimbus_stopped.set()
            return result

        async def _tracked_inner_rw_stop() -> None:
            nonlocal inner_rw_stops
            inner_rw_stops += 1
            await orig_inner_rw_stop()

        monkeypatch.setattr(nimbus_a, "stop", _tracked_nimbus_stop)
        monkeypatch.setattr(inner_rw_a, "stop", _tracked_inner_rw_stop)

        if transition == "idle_replace_nimbus":
            _set_nimbus(30102)
            bundle_c = await rec.reconcile_model(MODEL_ID)
            assert bundle_c is not None and bundle_c.router is not nimbus_a
            await asyncio.wait_for(nimbus_stopped.wait(), 5)
            await services.live_routing_table.await_drain_tasks()
            assert nimbus_stops == 1
            assert inner_rw_stops == 1
            return

        lease_a = bundle_a.acquire_lease()

        if transition == "abc_nimbus":
            db.bump(MODEL_ID)
            bundle_b = await rec.reconcile_model(MODEL_ID)
            assert bundle_b is not None and bundle_b.router is nimbus_a
            _set_nimbus(30102)
            bundle_c = await rec.reconcile_model(MODEL_ID)
            assert bundle_c is not None and bundle_c.router is not nimbus_a
        elif transition == "switch_to_fixed":
            db.settings.pop(nimbus_routes.SETTING_KEY, None)
            db.settings[f"model_router_strategy:{MODEL_ID}"] = "fixed"
            db.bump(MODEL_ID)
            bundle_c = await rec.reconcile_model(MODEL_ID)
            assert bundle_c is not None and bundle_c.strategy == "fixed"
        else:
            db.settings.pop(nimbus_routes.SETTING_KEY, None)
            db.candidates.clear()
            db.bump(MODEL_ID)
            assert await rec.reconcile_model(MODEL_ID) is None

        await services.live_routing_table.await_drain_tasks()
        assert nimbus_stops == 0
        assert inner_rw_stops == 0

        lease_a.release()
        await asyncio.wait_for(nimbus_stopped.wait(), 5)
        await services.live_routing_table.await_drain_tasks()
        assert nimbus_stops == 1
        assert inner_rw_stops == 1
    finally:
        for managed in list(services.managed_routers):
            await managed.stop()
        await services.live_routing_table.await_drain_tasks()


@pytest.mark.asyncio
async def test_router_stop_runs_outside_locks_prevents_reuse_and_releases_gc_probe_claims(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Router stop executes outside publish/credential locks, blocks reuse, logs errors, and lets GC reclaim."""
    from routing.routewise import router as rw_module

    services, db, _store, rec = make_default_world()
    db.settings[f"model_router_strategy:{MODEL_ID}"] = "routewise"
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:ep1", port=9605)
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:ep2", port=9606)
    db.bump(MODEL_ID)

    def _locks_free_from_other_thread() -> tuple[bool, bool]:
        result: list[tuple[bool, bool]] = []

        def _probe() -> None:
            lt_free = services.live_routing_table._lock.acquire(blocking=False)
            if lt_free:
                services.live_routing_table._lock.release()
            dk_free = dynamic_keys._lock.acquire(blocking=False)
            if dk_free:
                dynamic_keys._lock.release()
            result.append((lt_free, dk_free))

        t = threading.Thread(target=_probe)
        t.start()
        t.join(timeout=5)
        return result[0]

    try:
        lock_observations: list[tuple[bool, bool]] = []

        async def _exercise_and_retire_r1() -> tuple[weakref.ref[Any], Any]:
            bundle_a = await rec.reconcile_model(MODEL_ID)
            assert bundle_a is not None
            r1 = bundle_a.router
            r1_ref = weakref.ref(r1)
            assert r1 in rw_module._PROBE_LIMIT_CLAIMS

            orig_stop = r1.stop

            async def _lock_checking_stop() -> None:
                lock_observations.append(_locks_free_from_other_thread())
                await orig_stop()

            with monkeypatch.context() as mp:
                mp.setattr(r1, "stop", _lock_checking_stop)
                del db.candidates[(MODEL_ID, f"{MODEL_ID}:ep1")]
                db.bump(MODEL_ID)
                bundle_c = await rec.reconcile_model(MODEL_ID)
                assert bundle_c is not None and bundle_c.router is not r1
                await services.live_routing_table.await_drain_tasks()

            assert lock_observations == [(True, True)]
            assert services.live_routing_table.is_router_retired(r1) is True

            # Publishing any bundle that tries to reuse a retired router must fail closed with RoutingConflictError.
            with pytest.raises(RoutingConflictError):
                services.live_routing_table.publish(bundle_a)

            return r1_ref, bundle_c

        r1_ref, bundle_c = await _exercise_and_retire_r1()

        # Once _exercise_and_retire_r1 returns, the retired router has no strong references
        # left in LiveRoutingTable, is garbage-collected, and drops from _PROBE_LIMIT_CLAIMS.
        gc.collect()
        assert r1_ref() is None
        assert bundle_c.router in rw_module._PROBE_LIMIT_CLAIMS

        # A failing stop() task logs model, stamp, and traceback without crashing await_drain_tasks().
        r2 = bundle_c.router
        orig_r2_stop = r2.stop

        async def _failing_stop() -> None:
            await orig_r2_stop()
            raise RuntimeError("boom-on-stop")

        monkeypatch.setattr(r2, "stop", _failing_stop)
        db.candidates.clear()
        db.bump(MODEL_ID)
        with caplog.at_level(logging.ERROR, logger="serving.routing_runtime.bundle"):
            assert await rec.reconcile_model(MODEL_ID) is None
        await services.live_routing_table.await_drain_tasks()
        assert any(
            MODEL_ID in record.getMessage()
            and str(bundle_c.stamp) in record.getMessage()
            and record.exc_info is not None
            and record.exc_info[1] is not None
            and "boom-on-stop" in str(record.exc_info[1])
            for record in caplog.records
        )
    finally:
        for managed in list(services.managed_routers):
            await managed.stop()
        await services.live_routing_table.await_drain_tasks()


@pytest.mark.asyncio
async def test_concurrent_tombstone_during_reconcile_rebuilds_instead_of_reusing_retired_router(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If tombstone_model_fail_closed retires a reused router mid-reconcile, reconciler retries with a new router."""
    services, db, _store, rec = make_default_world()
    db.settings[f"model_router_strategy:{MODEL_ID}"] = "routewise"
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:ep1", port=9607)
    db.bump(MODEL_ID)

    try:
        bundle_a = await rec.reconcile_model(MODEL_ID)
        assert bundle_a is not None
        r1 = bundle_a.router
        r1_stops = 0
        orig_stop = r1.stop

        async def _tracked_stop() -> None:
            nonlocal r1_stops
            r1_stops += 1
            await orig_stop()

        monkeypatch.setattr(r1, "stop", _tracked_stop)

        # On first check_stamp_fresh during equivalent B build, tombstone_model_fail_closed retires A/R1.
        fired = False
        orig_fresh = rec.check_stamp_fresh

        async def _tombstone_once(*args: Any, **kwargs: Any) -> tuple[bool, bool]:
            nonlocal fired
            res = await orig_fresh(*args, **kwargs)
            if not fired:
                fired = True
                rec.tombstone_model_fail_closed(MODEL_ID)
            return res

        monkeypatch.setattr(rec, "check_stamp_fresh", _tombstone_once)

        db.bump(MODEL_ID)
        bundle_b = await rec.reconcile_model(MODEL_ID)
        assert bundle_b is not None
        assert bundle_b.router is not r1
        assert services.live_routing_table.is_router_retired(r1) is True
        assert services.live_routing_table.is_router_retired(bundle_b.router) is False
        await services.live_routing_table.await_drain_tasks()
        assert r1_stops == 1
    finally:
        for managed in list(services.managed_routers):
            await managed.stop()
        await services.live_routing_table.await_drain_tasks()


@pytest.mark.asyncio
async def test_failed_candidate_build_stops_only_unpublished_candidate_router(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A newly-started candidate that hits credential contention stops once without stopping the active router."""
    services, db, _store, rec = make_default_world()
    db.settings[f"model_router_strategy:{MODEL_ID}"] = "routewise"
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:ep1", port=9608)
    db.bump(MODEL_ID)

    try:
        bundle_a = await rec.reconcile_model(MODEL_ID)
        assert bundle_a is not None
        r1 = bundle_a.router
        r1_stops = 0
        orig_r1_stop = r1.stop

        async def _tracked_r1_stop() -> None:
            nonlocal r1_stops
            r1_stops += 1
            await orig_r1_stop()

        monkeypatch.setattr(r1, "stop", _tracked_r1_stop)

        candidate_stops: list[Any] = []
        orig_compile = rec._compile_candidate_bundle_with_creds

        async def _spy_compile(*args: Any, **kwargs: Any):
            result = await orig_compile(*args, **kwargs)
            cand_bundle = result[0]
            if cand_bundle is not None and cand_bundle.router is not r1:
                cand_router = cand_bundle.router
                orig_cand_stop = cand_router.stop

                async def _tracked_cand_stop() -> None:
                    candidate_stops.append(cand_router)
                    await orig_cand_stop()

                monkeypatch.setattr(cand_router, "stop", _tracked_cand_stop)
            return result

        monkeypatch.setattr(rec, "_compile_candidate_bundle_with_creds", _spy_compile)
        monkeypatch.setattr(
            dynamic_keys,
            "can_commit_staged_bundle_credentials",
            lambda **_kw: False,
        )

        seed_cloud_candidate(db, route_id=f"{MODEL_ID}:ep2", port=9609)
        db.bump(MODEL_ID)
        with pytest.raises(RoutingConflictError):
            await rec.reconcile_model(MODEL_ID, max_retries=1)

        await services.live_routing_table.await_drain_tasks()
        assert len(candidate_stops) == 1
        assert r1_stops == 0
        assert services.live_routing_table.resolve(MODEL_ID) is bundle_a
        assert services.live_routing_table.is_router_retired(r1) is False
    finally:
        for managed in list(services.managed_routers):
            await managed.stop()
        await services.live_routing_table.await_drain_tasks()


@pytest.mark.asyncio
async def test_messages_unreadable_document_400_releases_bundle_lease() -> None:
    """Refusing an unreadable document on /v1/messages must release the acquired bundle lease."""
    services, db, _store, rec = make_default_world()
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:v1", port=9611)
    bundle_v1 = await rec.reconcile_model(MODEL_ID)
    assert bundle_v1 is not None
    v1_adapter = bundle_v1.endpoints[0].adapter

    async with completions_client(services, include_messages=True) as client:
        response = await client.post(
            MESSAGES_PATH,
            json={
                "model": MODEL_ID,
                "max_tokens": 32,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "document",
                                "source": {
                                    "type": "base64",
                                    "media_type": "application/pdf",
                                    "data": "JVBERi0=",
                                },
                            }
                        ],
                    }
                ],
            },
        )

    assert response.status_code == 400
    assert bundle_v1.active_leases == 0
    del db.candidates[(MODEL_ID, f"{MODEL_ID}:v1")]
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:v2", port=9612)
    db.bump(MODEL_ID)
    bundle_v2 = await rec.reconcile_model(MODEL_ID)
    assert bundle_v2 is not None and bundle_v2 is not bundle_v1
    await services.live_routing_table.await_drain_tasks()
    assert bundle_v1.drained is True
    assert v1_adapter.aclose_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["routewise_add_endpoint_idle", "routewise_equivalent_with_lease", "fixed_idle"],
)
async def test_concurrent_delete_and_tombstone_after_stamp_check_does_not_republish_stale_or_closed_adapter(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """Deleting a model and calling tombstone_model_fail_closed after check_stamp_fresh must not republish."""
    services, db, _store, rec = make_default_world()
    strategy = "fixed" if case == "fixed_idle" else "routewise"
    db.settings[f"model_router_strategy:{MODEL_ID}"] = strategy
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:ep1", port=9621)
    db.bump(MODEL_ID)

    lease_a = None
    try:
        bundle_a = await rec.reconcile_model(MODEL_ID)
        assert bundle_a is not None
        ep1_adapter = bundle_a.endpoints[0].adapter
        r1 = bundle_a.router
        r1_stops = 0
        if strategy == "routewise":
            orig_stop = r1.stop

            async def _tracked_stop() -> None:
                nonlocal r1_stops
                r1_stops += 1
                await orig_stop()

            monkeypatch.setattr(r1, "stop", _tracked_stop)

        if case == "routewise_equivalent_with_lease":
            lease_a = bundle_a.acquire_lease()
        if case == "routewise_add_endpoint_idle":
            seed_cloud_candidate(db, route_id=f"{MODEL_ID}:ep2", port=9622)
        db.bump(MODEL_ID)

        fired = False
        orig_fresh = rec.check_stamp_fresh

        async def _delete_and_tombstone_before_return(
            *args: Any, **kwargs: Any
        ) -> tuple[bool, bool]:
            nonlocal fired
            res = await orig_fresh(*args, **kwargs)
            if not fired:
                fired = True
                db.candidates.clear()
                db.bump(MODEL_ID)
                rec.tombstone_model_fail_closed(MODEL_ID)
            return res

        monkeypatch.setattr(rec, "check_stamp_fresh", _delete_and_tombstone_before_return)

        published = await rec.reconcile_model(MODEL_ID)
        assert published is None
        assert services.live_routing_table.resolve(MODEL_ID) is None
        if lease_a is not None:
            await services.live_routing_table.await_drain_tasks()
            assert r1_stops == 0
            lease_a.release()
            lease_a = None

        await services.live_routing_table.await_drain_tasks()
        assert ep1_adapter.aclose_calls == 1
        if strategy == "routewise":
            assert r1_stops == 1
    finally:
        if lease_a is not None:
            lease_a.release()
        for managed in list(services.managed_routers):
            await managed.stop()
        await services.live_routing_table.await_drain_tasks()


@pytest.mark.asyncio
async def test_inflight_lease_plus_tombstone_and_cred_conflict_does_not_stop_shared_router_early_or_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent tombstone + credential conflict while an old lease is held must not stop shared R1 early."""
    services, db, _store, rec = make_default_world()
    db.settings[f"model_router_strategy:{MODEL_ID}"] = "routewise"
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:ep1", port=9623)
    db.bump(MODEL_ID)

    lease_a = None
    try:
        bundle_a = await rec.reconcile_model(MODEL_ID)
        assert bundle_a is not None
        r1 = bundle_a.router
        r1_stops = 0
        orig_stop = r1.stop

        async def _tracked_stop() -> None:
            nonlocal r1_stops
            r1_stops += 1
            await orig_stop()

        monkeypatch.setattr(r1, "stop", _tracked_stop)
        lease_a = bundle_a.acquire_lease()

        # Case 1: tombstone during check_stamp_fresh + credential commit conflict on max_retries=1.
        fired = False
        orig_fresh = rec.check_stamp_fresh

        async def _tombstone_once(*args: Any, **kwargs: Any) -> tuple[bool, bool]:
            nonlocal fired
            res = await orig_fresh(*args, **kwargs)
            if not fired:
                fired = True
                rec.tombstone_model_fail_closed(MODEL_ID)
            return res

        monkeypatch.setattr(rec, "check_stamp_fresh", _tombstone_once)
        monkeypatch.setattr(
            dynamic_keys,
            "can_commit_staged_bundle_credentials",
            lambda **_kw: False,
        )

        db.bump(MODEL_ID)
        with pytest.raises(RoutingConflictError):
            await rec.reconcile_model(MODEL_ID, max_retries=1)

        await services.live_routing_table.await_drain_tasks()
        assert r1_stops == 0

        # Case 2: even if a compiler returns an already-running router when previous_bundle is None
        # and hits credential contention, start() returning False must not claim stop() ownership.
        orig_compile = rec._compile_candidate_bundle_with_creds

        async def _compile_returning_running_r1(*args: Any, **kwargs: Any):
            b, unresolved, created, creds, empty = await orig_compile(*args, **kwargs)
            assert b is not None
            b.router = r1
            return b, unresolved, created, creds, empty

        monkeypatch.setattr(rec, "check_stamp_fresh", orig_fresh)
        monkeypatch.setattr(
            rec, "_compile_candidate_bundle_with_creds", _compile_returning_running_r1
        )
        db.bump(MODEL_ID)
        with pytest.raises(RoutingConflictError):
            await rec.reconcile_model(MODEL_ID, max_retries=1)

        await services.live_routing_table.await_drain_tasks()
        assert r1_stops == 0

        lease_a.release()
        lease_a = None
        await services.live_routing_table.await_drain_tasks()
        assert r1_stops == 1
    finally:
        if lease_a is not None:
            lease_a.release()
        for managed in list(services.managed_routers):
            await managed.stop()
        await services.live_routing_table.await_drain_tasks()


@pytest.mark.asyncio
async def test_cancelled_stop_task_before_first_step_cleans_up_without_spinning_and_runs_unexecuted_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling a router stop task before its first step must clean _active_stop_records and still stop R1."""
    services, db, _store, rec = make_default_world()
    db.settings[f"model_router_strategy:{MODEL_ID}"] = "routewise"
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:ep1", port=9624)
    db.bump(MODEL_ID)

    try:
        r1_stops = 0

        async def _retire_and_cancel_before_step() -> weakref.ref[Any]:
            bundle_a = await rec.reconcile_model(MODEL_ID)
            assert bundle_a is not None
            r1 = bundle_a.router
            r1_ref = weakref.ref(r1)
            orig_stop = r1.stop

            async def _tracked_stop() -> None:
                nonlocal r1_stops
                r1_stops += 1
                await orig_stop()

            with monkeypatch.context() as mp:
                mp.setattr(r1, "stop", _tracked_stop)
                services.live_routing_table.retire(MODEL_ID, services=services)
                record = services.live_routing_table._active_stop_records.get(id(r1))
                assert record is not None and record.task is not None
                # Cancel before the coroutine has stepped even once.
                record.task.cancel()
                await asyncio.wait_for(
                    services.live_routing_table.await_drain_tasks(),
                    timeout=2.0,
                )
            assert not services.live_routing_table._active_stop_records
            assert r1_stops == 1
            return r1_ref

        r1_ref = await _retire_and_cancel_before_step()
        # On CPython 3.13.0 the current wakeup can still hold CancelledError's
        # traceback, including the helper's local router. Let that callback return.
        await asyncio.sleep(0)
        gc.collect()
        assert r1_ref() is None
    finally:
        for managed in list(services.managed_routers):
            await managed.stop()
        await services.live_routing_table.await_drain_tasks()


@pytest.mark.asyncio
async def test_discard_unused_adapters_and_detached_seed_close_are_tracked_by_await_drain_tasks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discarded candidate adapters and detached catalog seed adapters must be awaited by await_drain_tasks()."""
    blocking_entries: list[tuple[str, asyncio.Event, asyncio.Event, ControlledAdapter]] = []

    class _BlockingCloseAdapter(ControlledAdapter):
        def __init__(self, cfg: Any, tag: str) -> None:
            super().__init__(cfg)
            self.entered = asyncio.Event()
            self.allow_finish = asyncio.Event()
            blocking_entries.append((tag, self.entered, self.allow_finish, self))

        async def aclose(self) -> None:
            self.entered.set()
            await asyncio.wait_for(self.allow_finish.wait(), 5)
            await super().aclose()

    def _adapter_factory(_kind: str, cfg: Any) -> ControlledAdapter:
        ep_id = cfg.endpoint_id if hasattr(cfg, "endpoint_id") else cfg.get("endpoint_id")
        if ep_id == f"{MODEL_ID}:ep-discard":
            return _BlockingCloseAdapter(cfg, "discard")
        return ControlledAdapter(cfg)

    services, db, _store, rec = make_default_world(adapter_factory=_adapter_factory)
    seed_adapter = _BlockingCloseAdapter(
        ModelConfig(
            name=MODEL_ID,
            id=MODEL_ID,
            endpoint_id=f"{MODEL_ID}:catalog-seed",
            provider="chutes",
            base_url="http://127.0.0.1:9625/v1",
            api_key=KEY,
            deployment_type="provider_api",
            pricing={"prompt": "0", "completion": "0"},
        ),
        "seed",
    )
    services.router.register_route(MODEL_ID, [(seed_adapter, 1.0)])
    rec.seed_from_services()

    try:
        # 1. Build conflict discards newly created adapter -> await_drain_tasks() waits for its aclose().
        seed_cloud_candidate(db, route_id=f"{MODEL_ID}:ep-discard", port=9626)
        db.bump(MODEL_ID)
        with monkeypatch.context() as mp:
            mp.setattr(
                dynamic_keys,
                "can_commit_staged_bundle_credentials",
                lambda **_kw: False,
            )
            with pytest.raises(RoutingConflictError):
                await rec.reconcile_model(MODEL_ID, max_retries=1)

        discard_entry = next(e for e in blocking_entries if e[0] == "discard")
        _, discard_entered, discard_allow, discard_adapter = discard_entry
        await asyncio.wait_for(discard_entered.wait(), 5)

        drain_task_1 = asyncio.create_task(services.live_routing_table.await_drain_tasks())
        await asyncio.sleep(0.02)
        assert not drain_task_1.done()

        discard_allow.set()
        await asyncio.wait_for(drain_task_1, 5)
        assert discard_adapter.aclose_calls == 1

        # 2. Override catalog route so seed_adapter is detached from active bundle, then drop_catalog_seed=True.
        db.candidates.clear()
        seed_cloud_candidate(db, route_id=f"{MODEL_ID}:runtime-live", port=9627)
        db.route_states[(MODEL_ID, f"{MODEL_ID}:catalog-seed")] = (True, True)
        db.bump(MODEL_ID)
        bundle_live = await rec.reconcile_model(MODEL_ID)
        assert bundle_live is not None
        assert seed_adapter.aclose_calls == 0

        rec.tombstone_model_fail_closed(MODEL_ID, drop_catalog_seed=True)
        await asyncio.wait_for(seed_adapter.entered.wait(), 5)

        drain_task_2 = asyncio.create_task(services.live_routing_table.await_drain_tasks())
        await asyncio.sleep(0.02)
        assert not drain_task_2.done()

        seed_adapter.allow_finish.set()
        await asyncio.wait_for(drain_task_2, 5)
        assert seed_adapter.aclose_calls == 1
    finally:
        for _, _, allow, _ in blocking_entries:
            allow.set()
        for managed in list(services.managed_routers):
            await managed.stop()
        await services.live_routing_table.await_drain_tasks()
