"""PostgreSQL integration tests for PR 2 unified per-model atomic routing publication.

Verifies real PostgreSQL ``REPEATABLE READ`` snapshot reads, ``check_stamp_fresh``
optimistic re-verification under concurrent writes, cold-start reconciliation,
Admin post-commit reconciliation, two-worker ``RoutingSynchronizer`` convergence,
and backup restore epoch rotation via ``revisions.reset_epoch``.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from routing.dependencies import RouterBuildDependencies
from routing.endpoint_health import EndpointHealthRegistry
from routing.model_router_registry import ModelRouterRegistry
from routing.offload import OffloadPolicy
from routing.routers import FixedRouter
from serving.adapters import ModelConfig, OpenAICompatAdapter, dynamic_keys, provider_registry
from serving.config import app_config, live, nimbus_routes, revisions
from serving.config.app_config_store import AppConfigStore, ConfigRow
from serving.config.offload_routes import (
    OffloadRouteResolver,
    encode_offload_policy,
    offload_route_setting_key,
)
from serving.config.routewise_model_settings import RouteWiseSettingsResolver
from serving.config.routing_sync import RoutingSynchronizer
from serving.routing_runtime import provider_specs as runtime_provider_specs
from serving.routing_runtime.bundle import LiveRoutingTable
from serving.routing_runtime.errors import EpochChangedError, RoutingConflictError
from serving.routing_runtime.fence import RoutingSecurityGate
from serving.servers.deps import AppServices
from serving.servers.routewise_compat import routewise_router_for
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import migrations as mig, postgres

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

PROVIDER = "pg-gpu-box"
MODEL_A = "pg-unified-a"
MODEL_B = "pg-unified-b"


@pytest.fixture
def clean_registries(monkeypatch: pytest.MonkeyPatch):
    dynamic_keys.reset()
    monkeypatch.setattr(runtime_provider_specs, "configured_provider_specs", dict)
    monkeypatch.setattr(live.COORDINATOR, "reporter", None)
    yield
    dynamic_keys.reset()
    for row in provider_registry.list_provider_definitions():
        provider_registry.unregister_provider_definition(row.provider)


def _make_worker(store: PostgresOperationalStore) -> AppServices:
    health = EndpointHealthRegistry()
    gate = RoutingSecurityGate()
    live_table = LiveRoutingTable(security_gate=gate)
    router = FixedRouter(health_registry=health, dispatch_gate=gate)
    deps = RouterBuildDependencies(health_registry=health, dispatch_gate=gate)
    registry = ModelRouterRegistry(
        models_config={},
        shared_fixed_router=router,
        dependencies=deps,
    )
    return AppServices(
        router=router,
        operational_store=store,
        model_router_registry=registry,
        live_routing_table=live_table,
    )


async def _seed_model(
    store: PostgresOperationalStore,
    *,
    model_id: str,
    route_id: str,
    port: int,
    role: str = "free",
) -> None:
    await store.set_setting(f"model_router_strategy:{model_id}", "fixed", "str", None)
    await store.set_setting(f"model_required_role:{model_id}", role, "str", None)
    await store.upsert_provider_route_candidate(
        model_id,
        route_id,
        "on_demand",
        PROVIDER,
        None,
        f"http://127.0.0.1:{port}/v1",
        None,
        model_id,
        None,
        None,
        1.0,
        {"prompt": "0", "completion": "0"},
        None,
        None,
    )


async def _seed_provider(store: PostgresOperationalStore) -> None:
    await store.upsert_provider_definition(
        provider=PROVIDER,
        display_name="PG GPU Box",
        adapter_kind="openai_compat",
        default_base_url="http://127.0.0.1:9001/v1",
        created_by=None,
        serves_without_key=False,
    )
    await store.add_provider_key(
        provider=PROVIDER,
        api_key="test-pg-unified-key-aaa",
        label="primary",
        created_by=None,
    )


async def test_cold_start_admin_commit_and_two_worker_sync_converge(
    clean_registries,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with mig.migrated_database() as database:
        pool = await postgres.create_pool(database=database, min_size=1, max_size=6)
        store = PostgresOperationalStore(pool, fence_secret=postgres.FENCE_SECRET)
        cfg_store = AppConfigStore(pool)
        monkeypatch.setattr(app_config, "attached_store", lambda: cfg_store)
        worker_a = _make_worker(store)
        worker_b = _make_worker(store)
        try:
            await _seed_provider(store)
            await _seed_model(store, model_id=MODEL_A, route_id=f"{MODEL_A}:r1", port=9001)

            # Cold start on both workers through the unified reconciler.
            await provider_registry.apply_provider_definitions_at_boot(store)
            assert not await worker_a.routing_reconciler.reconcile_all(
                config_store=cfg_store, op_store=store, is_cold_start=True
            )
            assert not await worker_b.routing_reconciler.reconcile_all(
                config_store=cfg_store, op_store=store, is_cold_start=True
            )
            sync_a = RoutingSynchronizer(worker_a, pool)
            sync_b = RoutingSynchronizer(worker_b, pool)
            assert await sync_a.refresh() is True
            assert await sync_b.refresh() is True

            bundle_a1 = worker_a.live_routing_table.resolve(MODEL_A)
            bundle_b1 = worker_b.live_routing_table.resolve(MODEL_A)
            assert bundle_a1 is not None and bundle_b1 is not None
            assert bundle_a1.stamp == bundle_b1.stamp
            async with cfg_store.connection() as conn:
                stored, _contracts = await revisions.read_version(conn, source="routing")
            assert stored is not None and bundle_a1.stamp.epoch == stored.epoch
            assert {ep.spec.route_id for ep in bundle_a1.endpoints} == {f"{MODEL_A}:r1"}

            # Admin commits a second candidate and tightens role on Worker A.
            await store.upsert_provider_route_candidate(
                MODEL_A,
                f"{MODEL_A}:r2",
                "on_demand",
                PROVIDER,
                None,
                "http://127.0.0.1:9002/v1",
                None,
                MODEL_A,
                None,
                None,
                2.0,
                {"prompt": "0", "completion": "0"},
                None,
                None,
            )
            await store.set_model_visibility_override(MODEL_A, "admin", "admin-1")

            bundle_a2 = await worker_a.routing_reconciler.reconcile_model(
                MODEL_A, config_store=cfg_store, op_store=store
            )
            assert bundle_a2 is not None
            assert bundle_a2.required_role == "admin"
            assert {ep.spec.route_id for ep in bundle_a2.endpoints} == {
                f"{MODEL_A}:r1",
                f"{MODEL_A}:r2",
            }

            # Worker B catches up on its next 10s RoutingSynchronizer refresh tick.
            assert await sync_b.refresh() is True
            bundle_b2 = worker_b.live_routing_table.resolve(MODEL_A)
            assert bundle_b2 is not None
            assert bundle_b2.stamp == bundle_a2.stamp
            assert bundle_b2.required_role == "admin"
            assert {ep.spec.route_id for ep in bundle_b2.endpoints} == {
                f"{MODEL_A}:r1",
                f"{MODEL_A}:r2",
            }
            policy_b = worker_b.live_routing_table.security_gate.policy_for(MODEL_A)
            assert policy_b is not None and policy_b.required_role == "admin"
        finally:
            for worker in (worker_a, worker_b):
                for managed in list(worker.managed_routers):
                    await managed.stop()
            await pool.close()


async def test_backup_restore_epoch_rotation_rejects_inflight_and_retires_removed_models(
    clean_registries,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with mig.migrated_database() as database:
        pool = await postgres.create_pool(database=database, min_size=1, max_size=6)
        store = PostgresOperationalStore(pool, fence_secret=postgres.FENCE_SECRET)
        cfg_store = AppConfigStore(pool)
        monkeypatch.setattr(app_config, "attached_store", lambda: cfg_store)
        worker_a = _make_worker(store)
        worker_b = _make_worker(store)
        try:
            await _seed_provider(store)
            await _seed_model(store, model_id=MODEL_A, route_id=f"{MODEL_A}:r1", port=9001)
            await _seed_model(store, model_id=MODEL_B, route_id=f"{MODEL_B}:r1", port=9002)
            await provider_registry.apply_provider_definitions_at_boot(store)
            await worker_a.routing_reconciler.reconcile_all(
                config_store=cfg_store, op_store=store, is_cold_start=True
            )
            await worker_b.routing_reconciler.reconcile_all(
                config_store=cfg_store, op_store=store, is_cold_start=True
            )
            sync_b = RoutingSynchronizer(worker_b, pool)
            assert await sync_b.refresh() is True
            before_a = worker_a.live_routing_table.resolve(MODEL_A)
            assert before_a is not None
            old_epoch = before_a.stamp.epoch

            # Pause Worker A's build mid-flight right before check_stamp_fresh.
            entered, resume = asyncio.Event(), asyncio.Event()
            orig_check = worker_a.routing_reconciler.check_stamp_fresh

            async def paused_check(*args: Any, **kwargs: Any) -> tuple[bool, bool]:
                entered.set()
                await asyncio.wait_for(resume.wait(), 5)
                return await orig_check(*args, **kwargs)

            monkeypatch.setattr(worker_a.routing_reconciler, "check_stamp_fresh", paused_check)
            inflight_build = asyncio.create_task(
                worker_a.routing_reconciler.reconcile_model(
                    MODEL_A, config_store=cfg_store, op_store=store
                )
            )
            await asyncio.wait_for(entered.wait(), 3)

            # Simulate backup restore: remove MODEL_B, tighten MODEL_A, and rotate routing epoch.
            async with pool.acquire() as conn, conn.transaction():
                bound = store.on_connection(conn)
                await bound.delete_runtime_model_state(
                    MODEL_B,
                    (f"model_router_strategy:{MODEL_B}", f"model_required_role:{MODEL_B}"),
                )
                await bound.set_model_visibility_override(MODEL_A, "admin", "restore")
                new_version = await revisions.reset_epoch(conn, expected=None, source="routing")
            assert new_version.epoch != old_epoch

            resume.set()
            with pytest.raises(EpochChangedError):
                await asyncio.wait_for(inflight_build, 5)
            # Pre-restore build did not publish.
            assert worker_a.live_routing_table.resolve(MODEL_A) is before_a

            # Restore completes: Worker A runs reconcile_all and Worker B runs sync refresh.
            monkeypatch.setattr(worker_a.routing_reconciler, "check_stamp_fresh", orig_check)
            assert not await worker_a.routing_reconciler.reconcile_all(
                config_store=cfg_store, op_store=store
            )
            assert await sync_b.refresh() is True

            for worker in (worker_a, worker_b):
                restored_a = worker.live_routing_table.resolve(MODEL_A)
                assert restored_a is not None
                assert restored_a.stamp.epoch == new_version.epoch
                assert restored_a.required_role == "admin"
                assert worker.live_routing_table.resolve(MODEL_B) is None
                assert MODEL_B not in worker.router.routes
                assert worker.live_routing_table.security_gate.is_model_retired(MODEL_B) is True
        finally:
            for worker in (worker_a, worker_b):
                for managed in list(worker.managed_routers):
                    await managed.stop()
            await pool.close()


async def test_repeatable_read_check_stamp_fresh_rejects_stale_build_on_concurrent_write(
    clean_registries,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with mig.migrated_database() as database:
        pool = await postgres.create_pool(database=database, min_size=1, max_size=6)
        store = PostgresOperationalStore(pool, fence_secret=postgres.FENCE_SECRET)
        cfg_store = AppConfigStore(pool)
        monkeypatch.setattr(app_config, "attached_store", lambda: cfg_store)
        worker = _make_worker(store)
        try:
            await _seed_provider(store)
            await _seed_model(store, model_id=MODEL_A, route_id=f"{MODEL_A}:r1", port=9001)
            await provider_registry.apply_provider_definitions_at_boot(store)
            initial = await worker.routing_reconciler.reconcile_model(
                MODEL_A, config_store=cfg_store, op_store=store
            )
            assert initial is not None
            rev1 = initial.stamp.model_revision

            # Pause right after snapshot read / inside candidate compile before check_stamp_fresh.
            entered, resume = asyncio.Event(), asyncio.Event()
            orig_compile = worker.routing_reconciler._compile_candidate_bundle_with_creds

            async def paused_compile(*args: Any, **kwargs: Any) -> Any:
                result = await orig_compile(*args, **kwargs)
                entered.set()
                await asyncio.wait_for(resume.wait(), 5)
                return result

            monkeypatch.setattr(
                worker.routing_reconciler,
                "_compile_candidate_bundle_with_creds",
                paused_compile,
            )
            stale_task = asyncio.create_task(
                worker.routing_reconciler.reconcile_model(
                    MODEL_A,
                    config_store=cfg_store,
                    op_store=store,
                    max_retries=1,
                )
            )
            await asyncio.wait_for(entered.wait(), 3)

            # Concurrent writer commits a weight override, advancing routing_config_revisions via trigger.
            await store.upsert_weight_override(MODEL_A, f"{MODEL_A}:r1", 5.0, "admin-race")

            resume.set()
            with pytest.raises(RoutingConflictError):
                await asyncio.wait_for(stale_task, 5)
            # Live bundle remains at rev1; stale candidate was discarded.
            current = worker.live_routing_table.resolve(MODEL_A)
            assert current is initial
            assert current.stamp.model_revision == rev1

            # Next reconcile succeeds at the bumped revision with weight 5.0.
            monkeypatch.setattr(
                worker.routing_reconciler,
                "_compile_candidate_bundle_with_creds",
                orig_compile,
            )
            updated = await worker.routing_reconciler.reconcile_model(
                MODEL_A, config_store=cfg_store, op_store=store
            )
            assert updated is not None
            assert updated.stamp.model_revision > rev1
            overrides = updated.route_table.weight_override_resolver.get_snapshot_for_model(MODEL_A)
            assert overrides[f"{MODEL_A}:r1"] == 5.0
        finally:
            for managed in list(worker.managed_routers):
                await managed.stop()
            await pool.close()


async def test_nimbus_routewise_slo_inheritance_converges_across_two_workers(
    clean_registries,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PostgreSQL triggers + unified reconciler keep Nimbus+RouteWise SLO consistent across workers."""
    async with mig.migrated_database() as database:
        pool = await postgres.create_pool(database=database, min_size=1, max_size=6)
        store = PostgresOperationalStore(pool, fence_secret=postgres.FENCE_SECRET)
        cfg_store = AppConfigStore(pool)
        monkeypatch.setattr(app_config, "attached_store", lambda: cfg_store)
        worker_a = _make_worker(store)
        worker_a.routewise_settings_resolver = RouteWiseSettingsResolver(
            store, None, worker_a.model_router_registry
        )
        worker_b: AppServices | None = None
        try:
            await _seed_provider(store)
            await store.set_setting(f"model_router_strategy:{MODEL_A}", "fixed", "str", None)
            await store.set_setting(f"model_required_role:{MODEL_A}", "free", "str", None)
            await store.upsert_provider_route_candidate(
                MODEL_A,
                f"{MODEL_A}:r1",
                "on_demand",
                PROVIDER,
                None,
                "http://127.0.0.1:9001/v1",
                None,
                MODEL_A,
                None,
                None,
                1.0,
                {"prompt": "0", "completion": "0"},
                None,
                None,
                deployment_type="provider_api",
            )
            nimbus_doc = {
                MODEL_A: {
                    "active": True,
                    "cloud_ttft": {"fixed_ms": 100, "per_input_token_ms": 0.04},
                    "cloud_max_input_tokens": 4096,
                    "remote_strategy": "routewise",
                    "engines": [
                        {
                            "route_id": "nimbus-0000000000000001",
                            "instance_id": None,
                            "base_url": "http://127.0.0.1:30001/v1",
                            "provider_model_id": MODEL_A,
                            "api_key_id": None,
                            "admission_lease_socket": "/tmp/nimbus-pg-slo.sock",
                            "weight": 1.0,
                            "disabled": False,
                        }
                    ],
                }
            }
            await store.set_setting("routewise_latency_slo_sec", "2.5", "float", None)
            await store.set_setting(nimbus_routes.SETTING_KEY, json.dumps(nimbus_doc), "json", None)
            await provider_registry.apply_provider_definitions_at_boot(store)

            sync_a = RoutingSynchronizer(worker_a, pool)
            assert await sync_a.refresh() is True
            b_a = worker_a.live_routing_table.resolve(MODEL_A)
            assert b_a is not None and b_a.strategy == "nimbus"
            rw_a = routewise_router_for(b_a.router)
            assert rw_a is not None and rw_a.config.latency_slo_sec == 2.5

            # Global SLO 4.5s -> triggers @routewise_defaults revision.
            await store.set_setting("routewise_latency_slo_sec", "4.5", "float", None)
            assert await sync_a.refresh() is True
            b_a = worker_a.live_routing_table.resolve(MODEL_A)
            assert b_a is not None
            rw_a = routewise_router_for(b_a.router)
            assert rw_a is not None and rw_a.config.latency_slo_sec == 4.5

            # Per-model override 6.5s -> triggers MODEL_A revision.
            override_key = f"model_routewise_setting:routewise_latency_slo_sec:{MODEL_A}"
            await store.set_setting(override_key, "6.5", "float", None)
            assert await sync_a.refresh() is True
            b_a = worker_a.live_routing_table.resolve(MODEL_A)
            assert b_a is not None
            rw_a = routewise_router_for(b_a.router)
            assert rw_a is not None and rw_a.config.latency_slo_sec == 6.5

            # Delete per-model override -> must fall back to global 4.5s.
            await store.delete_setting(override_key)
            assert await sync_a.refresh() is True
            b_a = worker_a.live_routing_table.resolve(MODEL_A)
            assert b_a is not None
            rw_a = routewise_router_for(b_a.router)
            assert rw_a is not None and rw_a.config.latency_slo_sec == 4.5

            await worker_a.routewise_settings_resolver.load_all()
            resolved_a = await worker_a.routewise_settings_resolver.resolve_model(MODEL_A)
            assert resolved_a["routewise_latency_slo_sec"].value == 4.5
            assert resolved_a["routewise_latency_slo_sec"].source == "global_default"

            # Fresh Worker B starts against the exact same DB state and converges identically.
            worker_b = _make_worker(store)
            sync_b = RoutingSynchronizer(worker_b, pool)
            assert await sync_b.refresh() is True
            assert sync_a.state == "applied" and sync_b.state == "applied"
            b_b = worker_b.live_routing_table.resolve(MODEL_A)
            assert b_b is not None
            rw_b = routewise_router_for(b_b.router)
            assert rw_b is not None and rw_b.config.latency_slo_sec == 4.5
            assert b_a.stamp == b_b.stamp
        finally:
            for worker in (worker_a, worker_b):
                if worker is not None:
                    for managed in list(worker.managed_routers):
                        await managed.stop()
            await pool.close()


async def test_per_model_route_state_reads_and_catalog_routewise_stale_offload_in_postgres(
    clean_registries,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Postgres per-model state queries isolate bundle state and Catalog RouteWise tolerates stale offload."""
    async with mig.migrated_database() as database:
        pool = await postgres.create_pool(database=database, min_size=1, max_size=6)
        store = PostgresOperationalStore(pool, fence_secret=postgres.FENCE_SECRET)
        cfg_store = AppConfigStore(pool)
        monkeypatch.setattr(app_config, "attached_store", lambda: cfg_store)
        worker = _make_worker(store)
        worker.offload_route_resolver = OffloadRouteResolver(store)
        try:
            await _seed_provider(store)
            await _seed_model(store, model_id=MODEL_A, route_id=f"{MODEL_A}:r1", port=9001)
            await _seed_model(store, model_id=MODEL_A, route_id=f"{MODEL_A}:r2", port=9002)
            await _seed_model(store, model_id=MODEL_B, route_id=f"{MODEL_B}:r1", port=9003)
            await _seed_model(store, model_id=MODEL_B, route_id=f"{MODEL_B}:r2", port=9004)
            await store.set_provider_route_state(
                MODEL_A, f"{MODEL_A}:r2", disabled=True, removed=False, updated_by="admin"
            )
            await store.set_provider_route_state(
                MODEL_B, f"{MODEL_B}:r2", disabled=True, removed=False, updated_by="admin"
            )

            rows_a = await store.list_provider_route_states_for_model(MODEL_A)
            rows_b = await store.list_provider_route_states_for_model(MODEL_B)
            assert [(r["model_id"], r["route_id"], r["disabled"]) for r in rows_a] == [
                (MODEL_A, f"{MODEL_A}:r2", True)
            ]
            assert [(r["model_id"], r["route_id"], r["disabled"]) for r in rows_b] == [
                (MODEL_B, f"{MODEL_B}:r2", True)
            ]

            # Seed a Catalog RouteWise model with a leftover DB offload policy.
            cat_model = "pg-cat-routewise"
            worker.model_router_registry._configs[cat_model] = {"router": "routewise"}
            cat_adapter = OpenAICompatAdapter(
                ModelConfig(
                    name=cat_model,
                    id=cat_model,
                    endpoint_id=f"{cat_model}:ep1",
                    provider=PROVIDER,
                    base_url="http://127.0.0.1:9005/v1",
                    api_key="test-pg-unified-key-aaa",
                    deployment_type="provider_api",
                    pricing={"prompt": "0", "completion": "0"},
                )
            )
            worker.router.register_route(cat_model, [(cat_adapter, 1.0)])
            worker.routing_reconciler.seed_from_services()
            await store.set_setting(
                offload_route_setting_key(cat_model),
                encode_offload_policy(OffloadPolicy(route_id=f"{cat_model}:ep1", wait_seconds=2.0)),
                "json",
                "admin",
            )

            await provider_registry.apply_provider_definitions_at_boot(store)
            failures = await worker.routing_reconciler.reconcile_all(
                config_store=cfg_store, op_store=store, start_managed=False, is_cold_start=True
            )
            assert not failures

            bundle_a = worker.live_routing_table.resolve(MODEL_A)
            bundle_b = worker.live_routing_table.resolve(MODEL_B)
            bundle_cat = worker.live_routing_table.resolve(cat_model)
            assert bundle_a is not None and bundle_b is not None and bundle_cat is not None
            assert set(bundle_a.route_table.route_state_resolver._states.keys()) == {
                (MODEL_A, f"{MODEL_A}:r2")
            }
            assert set(bundle_b.route_table.route_state_resolver._states.keys()) == {
                (MODEL_B, f"{MODEL_B}:r2")
            }
            assert bundle_cat.strategy == "routewise"
            assert bundle_cat.route_table.offload_policy_resolver is None
            assert worker.live_routing_table.security_gate.transition_block_for(cat_model) is None
        finally:
            for managed in list(worker.managed_routers):
                await managed.stop()
            await pool.close()


def _make_admin_client(worker: AppServices):
    """Build an authenticated ASGI admin test client mounted on *worker*."""
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from serving.audit import AuditActor
    from serving.servers.deps import (
        get_admin_audit_actor,
        get_admin_user_id,
        get_operational_store,
        get_services,
        verify_admin_access,
    )
    from serving.servers.routers.admin import provider_routes

    app = FastAPI()
    app.include_router(provider_routes.router)
    app.state.services = worker
    app.dependency_overrides[verify_admin_access] = lambda: "admin-1"
    app.dependency_overrides[get_admin_user_id] = lambda: "admin-1"
    app.dependency_overrides[get_admin_audit_actor] = lambda: AuditActor(type="admin", id="admin-1")
    app.dependency_overrides[get_services] = lambda: worker
    app.dependency_overrides[get_operational_store] = lambda: worker.operational_store
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _attach_resolvers(worker: AppServices, store: PostgresOperationalStore) -> None:
    from serving.config.route_states import RouteStateResolver
    from serving.config.weight_overrides import WeightOverrideResolver

    worker.route_state_resolver = RouteStateResolver(store)
    worker.router.route_state_resolver = worker.route_state_resolver
    worker.weight_override_resolver = WeightOverrideResolver(store)
    worker.router.weight_override_resolver = worker.weight_override_resolver


async def test_pr3_uncalibrated_routewise_rejects_disable_remove_delete_before_db_write(
    clean_registries,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR 3 P1 regression: disable, catalog remove, and runtime delete preflight uncalibrated RouteWise."""
    from serving.servers.routers.admin import provider_routes

    async with mig.migrated_database() as database:
        pool = await postgres.create_pool(database=database, min_size=1, max_size=6)
        store = PostgresOperationalStore(pool, fence_secret=postgres.FENCE_SECRET)
        cfg_store = AppConfigStore(pool)
        monkeypatch.setattr(app_config, "attached_store", lambda: cfg_store)
        monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "1")
        monkeypatch.setattr(provider_routes, "private_upstreams_allowed", lambda: True)
        worker = _make_worker(store)
        _attach_resolvers(worker, store)
        try:
            await _seed_provider(store)
            await provider_registry.apply_provider_definitions_at_boot(store)

            # Case 1 & 2: Catalog RouteWise model with 1 quota route + 1 catalog concurrency route.
            cat_model = "pg-rw-uncal-cat"
            quota_rid = f"{cat_model}:quota-1"
            conc_rid = f"{cat_model}:conc-1"
            worker.model_router_registry._configs[cat_model] = {"router": "routewise"}
            q_adapter = OpenAICompatAdapter(
                ModelConfig(
                    name=cat_model,
                    id=cat_model,
                    endpoint_id=quota_rid,
                    provider=PROVIDER,
                    provider_type="quota",
                    quota={"limit": 1000},
                    quota_source={
                        "provider": PROVIDER,
                        "usage_label": "daily",
                        "unit": "requests",
                    },
                    base_url="http://127.0.0.1:9101/v1",
                    api_key="test-pg-unified-key-aaa",
                    deployment_type="provider_api",
                    pricing={"prompt": "0.001", "completion": "0.002"},
                )
            )
            c_adapter = OpenAICompatAdapter(
                ModelConfig(
                    name=cat_model,
                    id=cat_model,
                    endpoint_id=conc_rid,
                    provider=PROVIDER,
                    provider_type="concurrency",
                    concurrency={"limit": 4},
                    base_url="http://127.0.0.1:9102/v1",
                    api_key="test-pg-unified-key-aaa",
                    deployment_type="provider_api",
                    pricing={"prompt": "0.001", "completion": "0.002"},
                )
            )
            worker.router.register_route(cat_model, [(q_adapter, 1.0), (c_adapter, 1.0)])
            worker.routing_reconciler.seed_from_services()

            # Case 3: Runtime RouteWise model with 1 quota candidate + 1 runtime concurrency candidate.
            rt_model = "pg-rw-uncal-rt"
            rt_quota = f"{rt_model}:quota-1"
            rt_conc = f"{rt_model}:conc-1"
            await store.set_setting(
                f"model_router_strategy:{rt_model}", "routewise", "string", None
            )
            await store.set_setting(f"model_required_role:{rt_model}", "free", "string", None)
            await store.upsert_provider_route_candidate(
                rt_model,
                rt_quota,
                "quota",
                PROVIDER,
                None,
                "http://127.0.0.1:9103/v1",
                None,
                rt_model,
                1000,
                None,
                1.0,
                {"prompt": "0.001", "completion": "0.002"},
                None,
                None,
                deployment_type="provider_api",
            )
            await store.upsert_provider_route_candidate(
                rt_model,
                rt_conc,
                "concurrency",
                PROVIDER,
                None,
                "http://127.0.0.1:9104/v1",
                None,
                rt_model,
                None,
                4,
                1.0,
                {"prompt": "0.001", "completion": "0.002"},
                None,
                None,
                deployment_type="provider_api",
            )

            await worker.route_state_resolver.load_all()
            await worker.weight_override_resolver.load_all()
            sync = RoutingSynchronizer(worker, pool)
            assert await sync.refresh() is True

            async with _make_admin_client(worker) as client:
                # 1. Disable last concurrency route -> 409, zero DB write, sync stays applied.
                r_disable = await client.patch(
                    f"/admin/routing/provider-route-states/{cat_model}/{conc_rid}",
                    json={"disabled": True},
                )
                assert r_disable.status_code == 409, r_disable.text
                assert await store.list_provider_route_states_for_model(cat_model) == []
                assert await sync.refresh() is True
                assert await sync.refresh() is True
                assert sync.state == "applied"

                # 2. Remove catalog concurrency route -> 409, zero DB write, sync stays applied.
                r_remove = await client.post(
                    f"/admin/routing/provider-route-removals/{cat_model}/{conc_rid}"
                )
                assert r_remove.status_code == 409, r_remove.text
                assert await store.list_provider_route_states_for_model(cat_model) == []
                assert await sync.refresh() is True
                assert await sync.refresh() is True
                assert sync.state == "applied"

                # 3. Delete runtime concurrency candidate -> 409, zero DB write, sync stays applied.
                r_delete = await client.delete(
                    f"/admin/routing/provider-route-candidates/{rt_model}/{rt_conc}"
                )
                assert r_delete.status_code == 409, r_delete.text
                cands = await store.list_provider_route_candidates_for_model(rt_model)
                assert {c["route_id"] for c in cands} == {rt_quota, rt_conc}
                assert await sync.refresh() is True
                assert await sync.refresh() is True
                assert sync.state == "applied"
        finally:
            for managed in list(worker.managed_routers):
                await managed.stop()
            await pool.close()


async def test_pr3_concurrent_model_and_candidate_create_fenced_with_409(
    clean_registries,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR 3 P1 regression: concurrent creates from 2 workers never clobber via UPSERT."""
    from unittest.mock import AsyncMock

    from serving.servers.routers.admin import provider_routes

    async with mig.migrated_database() as database:
        pool = await postgres.create_pool(database=database, min_size=1, max_size=6)
        store = PostgresOperationalStore(pool, fence_secret=postgres.FENCE_SECRET)
        cfg_store = AppConfigStore(pool)
        monkeypatch.setattr(app_config, "attached_store", lambda: cfg_store)
        monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "1")
        monkeypatch.setattr(provider_routes, "private_upstreams_allowed", lambda: True)
        monkeypatch.setattr(provider_routes, "_verify_for_save", AsyncMock())
        worker_a = _make_worker(store)
        worker_b = _make_worker(store)
        _attach_resolvers(worker_a, store)
        _attach_resolvers(worker_b, store)
        try:
            await _seed_provider(store)
            await _seed_model(store, model_id=MODEL_A, route_id=f"{MODEL_A}:r1", port=9001)
            await provider_registry.apply_provider_definitions_at_boot(store)
            for w in (worker_a, worker_b):
                await w.route_state_resolver.load_all()
                await w.weight_override_resolver.load_all()
                assert await RoutingSynchronizer(w, pool).refresh() is True

            # 1. Concurrent model create across Worker A and Worker B.
            model_new = "pg-concurrent-model"
            a_preflight_done = asyncio.Event()
            release_a = asyncio.Event()
            orig_preflight_a = worker_a.routing_reconciler.preflight_proposed_snapshot

            async def pause_worker_a_after_preflight(*args: Any, **kwargs: Any) -> None:
                await orig_preflight_a(*args, **kwargs)
                a_preflight_done.set()
                await asyncio.wait_for(release_a.wait(), 5)

            monkeypatch.setattr(
                worker_a.routing_reconciler,
                "preflight_proposed_snapshot",
                pause_worker_a_after_preflight,
            )

            def model_payload(weight: float) -> dict[str, Any]:
                return {
                    "model_id": model_new,
                    "strategy": "fixed",
                    "route_type": "on_demand",
                    "upstream_provider": PROVIDER,
                    "base_url": "http://127.0.0.1:9201/v1",
                    "provider_model_id": model_new,
                    "weight": weight,
                    "pricing": {"prompt": "0.001", "completion": "0.002"},
                    "capabilities": {
                        "context_length": 4096,
                        "max_output_length": 1024,
                        "input_modalities": ["text"],
                        "supports_tools": True,
                    },
                }

            async with (
                _make_admin_client(worker_a) as client_a,
                _make_admin_client(worker_b) as client_b,
            ):
                task_a = asyncio.create_task(
                    client_a.post("/admin/routing/provider-route-models", json=model_payload(1.25))
                )
                await asyncio.wait_for(a_preflight_done.wait(), 5)
                resp_b = await client_b.post(
                    "/admin/routing/provider-route-models", json=model_payload(9.0)
                )
                assert resp_b.status_code == 200, resp_b.text
                release_a.set()
                resp_a = await asyncio.wait_for(task_a, 5)
                assert resp_a.status_code == 409, resp_a.text
                rows = await store.list_provider_route_candidates_for_model(model_new)
                assert len(rows) == 1
                assert float(rows[0]["weight"]) == 9.0

                # 2. Concurrent same-ID candidate add across Worker A and Worker B.
                a_preflight_done.clear()
                release_a.clear()

                def cand_payload(weight: float) -> dict[str, Any]:
                    return {
                        "route_type": "on_demand",
                        "upstream_provider": PROVIDER,
                        "base_url": "http://127.0.0.1:9202/v1",
                        "provider_model_id": MODEL_A,
                        "weight": weight,
                        "capabilities": {
                            "context_length": 4096,
                            "max_output_length": 1024,
                            "input_modalities": ["text"],
                            "supports_tools": True,
                        },
                    }

                task_a2 = asyncio.create_task(
                    client_a.post(
                        f"/admin/routing/provider-route-candidates/{MODEL_A}",
                        json=cand_payload(1.25),
                    )
                )
                await asyncio.wait_for(a_preflight_done.wait(), 5)
                resp_b2 = await client_b.post(
                    f"/admin/routing/provider-route-candidates/{MODEL_A}",
                    json=cand_payload(9.0),
                )
                assert resp_b2.status_code == 200, resp_b2.text
                release_a.set()
                resp_a2 = await asyncio.wait_for(task_a2, 5)
                assert resp_a2.status_code == 409, resp_a2.text
                cands = {
                    row["route_id"]: row
                    for row in await store.list_provider_route_candidates_for_model(MODEL_A)
                }
                created_rid = resp_b2.json()["route_id"]
                assert float(cands[created_rid]["weight"]) == 9.0
        finally:
            for worker in (worker_a, worker_b):
                for managed in list(worker.managed_routers):
                    await managed.stop()
            await pool.close()


async def test_pr3_reenable_preserves_other_worker_canary_weight_sequential_and_concurrent(
    clean_registries,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR 3 P1 regression: re-enabling a route never deletes another worker's canary weight."""
    async with mig.migrated_database() as database:
        pool = await postgres.create_pool(database=database, min_size=1, max_size=6)
        store = PostgresOperationalStore(pool, fence_secret=postgres.FENCE_SECRET)
        cfg_store = AppConfigStore(pool)
        monkeypatch.setattr(app_config, "attached_store", lambda: cfg_store)
        worker_a = _make_worker(store)
        worker_b = _make_worker(store)
        _attach_resolvers(worker_a, store)
        _attach_resolvers(worker_b, store)
        try:
            await _seed_provider(store)
            r1 = f"{MODEL_A}:r1"
            r2 = f"{MODEL_A}:r2"
            await _seed_model(store, model_id=MODEL_A, route_id=r1, port=9001)
            await _seed_model(store, model_id=MODEL_A, route_id=r2, port=9002)
            await provider_registry.apply_provider_definitions_at_boot(store)
            sync_a = RoutingSynchronizer(worker_a, pool)
            sync_b = RoutingSynchronizer(worker_b, pool)
            for w, s in ((worker_a, sync_a), (worker_b, sync_b)):
                await w.route_state_resolver.load_all()
                await w.weight_override_resolver.load_all()
                assert await s.refresh() is True

            # Step 1: Worker B sets r2 weight=0 and disables r2.
            await store.upsert_weight_override(MODEL_A, r2, 0.0, "admin-b")
            assert await sync_b.refresh() is True
            assert await sync_a.refresh() is True

            async with _make_admin_client(worker_b) as client_b:
                dis = await client_b.patch(
                    f"/admin/routing/provider-route-states/{MODEL_A}/{r2}",
                    json={"disabled": True},
                )
                assert dis.status_code == 200, dis.text
                assert await sync_a.refresh() is True

                # Step 2 (Sequential): Worker A sets r2 canary weight=0.01; unsynced Worker B
                # (still caching weight=0.0 in memory) re-enables r2 -> weight must stay 0.01!
                await store.upsert_weight_override(MODEL_A, r2, 0.01, "admin-a")
                assert (
                    worker_b.weight_override_resolver.get_snapshot_for_model(MODEL_A).get(r2) == 0.0
                )
                en = await client_b.patch(
                    f"/admin/routing/provider-route-states/{MODEL_A}/{r2}",
                    json={"disabled": False},
                )
                assert en.status_code == 200, en.text
                assert await sync_a.refresh() is True
                assert await sync_b.refresh() is True

                db_weights = {
                    row["endpoint_id"]: float(row["weight"])
                    for row in await store.list_weight_overrides_for_model(MODEL_A)
                }
                assert db_weights[r2] == pytest.approx(0.01)
                for w in (worker_a, worker_b):
                    eff = {
                        a.config.endpoint_id: weight
                        for a, weight in w.router.eligible_adapters(MODEL_A)
                    }
                    assert eff[r2] == pytest.approx(0.01)
                    assert eff[r1] == pytest.approx(1.0)

                # Step 3 (Concurrent): Set weight=0 + disable again; Worker B reads snapshot
                # with weight=0, pauses before TX, Worker A sets weight=0.01 -> B gets 409!
                await store.upsert_weight_override(MODEL_A, r2, 0.0, "admin-b")
                assert await sync_b.refresh() is True
                dis2 = await client_b.patch(
                    f"/admin/routing/provider-route-states/{MODEL_A}/{r2}",
                    json={"disabled": True},
                )
                assert dis2.status_code == 200, dis2.text

                b_preflight_done = asyncio.Event()
                release_b = asyncio.Event()
                orig_preflight_b = worker_b.routing_reconciler.preflight_proposed_snapshot

                async def pause_b(*args: Any, **kwargs: Any) -> None:
                    await orig_preflight_b(*args, **kwargs)
                    b_preflight_done.set()
                    await asyncio.wait_for(release_b.wait(), 5)

                monkeypatch.setattr(
                    worker_b.routing_reconciler, "preflight_proposed_snapshot", pause_b
                )
                task_en2 = asyncio.create_task(
                    client_b.patch(
                        f"/admin/routing/provider-route-states/{MODEL_A}/{r2}",
                        json={"disabled": False},
                    )
                )
                await asyncio.wait_for(b_preflight_done.wait(), 5)
                await store.upsert_weight_override(MODEL_A, r2, 0.01, "admin-a")
                release_b.set()
                resp_en2 = await asyncio.wait_for(task_en2, 5)
                assert resp_en2.status_code == 409, resp_en2.text
                db_weights_after = {
                    row["endpoint_id"]: float(row["weight"])
                    for row in await store.list_weight_overrides_for_model(MODEL_A)
                }
                assert db_weights_after[r2] == pytest.approx(0.01)
        finally:
            for worker in (worker_a, worker_b):
                for managed in list(worker.managed_routers):
                    await managed.stop()
            await pool.close()


async def test_pr3_candidate_create_rolls_back_capability_override_cleanup_in_same_tx(
    clean_registries,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR 3 P2 regression: capability override cleanup rolls back atomically on candidate DB error."""
    from unittest.mock import AsyncMock

    from serving.servers.routers.admin import provider_routes

    async with mig.migrated_database() as database:
        pool = await postgres.create_pool(database=database, min_size=1, max_size=6)
        store = PostgresOperationalStore(pool, fence_secret=postgres.FENCE_SECRET)
        cfg_store = AppConfigStore(pool)
        monkeypatch.setattr(app_config, "attached_store", lambda: cfg_store)
        monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "1")
        monkeypatch.setattr(provider_routes, "private_upstreams_allowed", lambda: True)
        monkeypatch.setattr(provider_routes, "_verify_for_save", AsyncMock())
        worker = _make_worker(store)
        _attach_resolvers(worker, store)
        try:
            await _seed_provider(store)
            await _seed_model(store, model_id=MODEL_A, route_id=f"{MODEL_A}:r1", port=9001)
            await provider_registry.apply_provider_definitions_at_boot(store)
            await worker.route_state_resolver.load_all()
            await worker.weight_override_resolver.load_all()
            assert await RoutingSynchronizer(worker, pool).refresh() is True

            # Pre-seed an existing capability override under the candidate's target route_id.
            target_url = "http://127.0.0.1:9205/v1"
            from serving.servers.registry import _make_provider_id

            target_rid = _make_provider_id(MODEL_A, "openai_compat", target_url)
            await store.upsert_route_capability_override(
                MODEL_A,
                target_rid,
                {
                    "context_length": 8192,
                    "max_output_length": 2048,
                    "input_modalities": ["text"],
                    "supports_tools": True,
                },
                "admin-seed",
            )
            assert len(await store.list_route_capability_overrides_for_model(MODEL_A)) == 1

            orig_on_conn = store.on_connection

            def failing_on_connection(conn: Any) -> Any:
                bound = orig_on_conn(conn)

                async def fail_upsert(*_args: Any, **_kwargs: Any) -> None:
                    raise RuntimeError("simulated candidate insert failure")

                bound.upsert_provider_route_candidate = fail_upsert  # type: ignore[method-assign]
                return bound

            monkeypatch.setattr(store, "on_connection", failing_on_connection)

            async with _make_admin_client(worker) as client:
                with pytest.raises(RuntimeError, match="simulated candidate insert failure"):
                    await client.post(
                        f"/admin/routing/provider-route-candidates/{MODEL_A}",
                        json={
                            "route_type": "on_demand",
                            "upstream_provider": PROVIDER,
                            "base_url": target_url,
                            "provider_model_id": MODEL_A,
                            "weight": 1.0,
                            "capabilities": {
                                "context_length": 4096,
                                "max_output_length": 1024,
                                "input_modalities": ["text"],
                                "supports_tools": True,
                            },
                        },
                    )

            # Both candidate insert and capability override cleanup rolled back together.
            remaining_caps = await store.list_route_capability_overrides_for_model(MODEL_A)
            assert len(remaining_caps) == 1
            assert remaining_caps[0]["route_id"] == target_rid
        finally:
            for managed in list(worker.managed_routers):
                await managed.stop()
            await pool.close()


async def test_pr3_post_commit_refresh_failure_records_audit_and_returns_503_until_sync_converges(
    clean_registries,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR 3 P2 regression: durable DB commit after refresh failure is audited and returns explicit 503."""
    from unittest.mock import AsyncMock

    from serving.servers.routers.admin import provider_routes

    async with mig.migrated_database() as database:
        pool = await postgres.create_pool(database=database, min_size=1, max_size=6)
        store = PostgresOperationalStore(pool, fence_secret=postgres.FENCE_SECRET)
        cfg_store = AppConfigStore(pool)
        monkeypatch.setattr(app_config, "attached_store", lambda: cfg_store)
        monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "1")
        monkeypatch.setattr(provider_routes, "private_upstreams_allowed", lambda: True)
        monkeypatch.setattr(provider_routes, "_verify_for_save", AsyncMock())
        worker_a = _make_worker(store)
        worker_b = _make_worker(store)
        _attach_resolvers(worker_a, store)
        _attach_resolvers(worker_b, store)
        try:
            await _seed_provider(store)
            await _seed_model(store, model_id=MODEL_A, route_id=f"{MODEL_A}:r1", port=9001)
            await provider_registry.apply_provider_definitions_at_boot(store)
            sync_a = RoutingSynchronizer(worker_a, pool)
            sync_b = RoutingSynchronizer(worker_b, pool)
            for w, s in ((worker_a, sync_a), (worker_b, sync_b)):
                await w.route_state_resolver.load_all()
                await w.weight_override_resolver.load_all()
                assert await s.refresh() is True

            # Inject a one-shot refresh failure AFTER DB commit.
            orig_reconcile = worker_a.routing_reconciler.reconcile_model_locked
            failed_once = False

            async def fail_first_publish(*args: Any, **kwargs: Any) -> Any:
                nonlocal failed_once
                if not failed_once:
                    failed_once = True
                    raise RuntimeError("injected publish failure")
                return await orig_reconcile(*args, **kwargs)

            monkeypatch.setattr(
                worker_a.routing_reconciler, "reconcile_model_locked", fail_first_publish
            )

            payload = {
                "route_type": "on_demand",
                "upstream_provider": PROVIDER,
                "base_url": "http://127.0.0.1:9206/v1",
                "provider_model_id": MODEL_A,
                "weight": 1.0,
                "capabilities": {
                    "context_length": 4096,
                    "max_output_length": 1024,
                    "input_modalities": ["text"],
                    "supports_tools": True,
                },
            }
            async with _make_admin_client(worker_a) as client_a:
                resp = await client_a.post(
                    f"/admin/routing/provider-route-candidates/{MODEL_A}",
                    json=payload,
                )
                assert resp.status_code == 503, resp.text
                assert "Configuration was saved" in resp.json()["detail"]
                assert "queued for retry" in resp.json()["detail"]

                # Real PostgreSQL admin_audit_log recorded the durable create with refresh_pending.
                async with pool.acquire() as conn:
                    audit_rows = await conn.fetch(
                        "SELECT action, details FROM admin_audit_log ORDER BY id"
                    )
                actions = [r["action"] for r in audit_rows]
                assert "routing.provider_routes.candidate.create" in actions
                create_row = next(
                    r
                    for r in audit_rows
                    if r["action"] == "routing.provider_routes.candidate.create"
                )
                details = (
                    json.loads(create_row["details"])
                    if isinstance(create_row["details"], str)
                    else dict(create_row["details"])
                )
                assert details["refresh_pending"] is True

                # Both Worker A and Worker B converge cleanly on background sync.
                assert MODEL_A in worker_a.routing_retry_models
                assert await sync_a.refresh() is True
                assert await sync_b.refresh() is True
                assert len(worker_a.live_routing_table.resolve(MODEL_A).endpoints) == 2
                assert len(worker_b.live_routing_table.resolve(MODEL_A).endpoints) == 2

                # Re-submitting the same route now cleanly returns 409.
                dup = await client_a.post(
                    f"/admin/routing/provider-route-candidates/{MODEL_A}",
                    json=payload,
                )
                assert dup.status_code == 409, dup.text
        finally:
            for worker in (worker_a, worker_b):
                for managed in list(worker.managed_routers):
                    await managed.stop()
            await pool.close()


async def test_pr3_lagged_worker_unserved_candidate_delete_preflights_calibration(
    clean_registries,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR 3 P1 regression: a lagged worker deleting an unsynced route runs full preflight."""
    from unittest.mock import AsyncMock

    from serving.servers.routers.admin import provider_routes

    async with mig.migrated_database() as database:
        pool = await postgres.create_pool(database=database, min_size=1, max_size=6)
        store = PostgresOperationalStore(pool, fence_secret=postgres.FENCE_SECRET)
        cfg_store = AppConfigStore(pool)
        monkeypatch.setattr(app_config, "attached_store", lambda: cfg_store)
        monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "1")
        monkeypatch.setattr(provider_routes, "private_upstreams_allowed", lambda: True)
        monkeypatch.setattr(provider_routes, "_verify_for_save", AsyncMock())
        worker_a = _make_worker(store)
        worker_b = _make_worker(store)
        _attach_resolvers(worker_a, store)
        _attach_resolvers(worker_b, store)
        try:
            await _seed_provider(store)
            await provider_registry.apply_provider_definitions_at_boot(store)

            cat_model = "pg-rw-lagged-cat"
            quota_rid = f"{cat_model}:quota-1"
            conc_rid = f"{cat_model}:conc-1"
            # The candidate write checks catalog membership on the database connection.
            catalog = {"models": [{"id": cat_model, "provider": PROVIDER, "router": "routewise"}]}
            await cfg_store.write([ConfigRow("MODEL_CATALOG", json.dumps(catalog))])
            for worker in (worker_a, worker_b):
                worker.model_router_registry._configs[cat_model] = {"router": "routewise"}
                q_adapter = OpenAICompatAdapter(
                    ModelConfig(
                        name=cat_model,
                        id=cat_model,
                        endpoint_id=quota_rid,
                        provider=PROVIDER,
                        provider_type="quota",
                        quota={"limit": 1000},
                        quota_source={
                            "provider": PROVIDER,
                            "usage_label": "daily",
                            "unit": "requests",
                        },
                        base_url="http://127.0.0.1:9301/v1",
                        api_key="test-pg-unified-key-aaa",
                        deployment_type="provider_api",
                        pricing={"prompt": "0.001", "completion": "0.002"},
                        route_metadata={"adapter_kind": "openai_compat"},
                    )
                )
                c_adapter = OpenAICompatAdapter(
                    ModelConfig(
                        name=cat_model,
                        id=cat_model,
                        endpoint_id=conc_rid,
                        provider=PROVIDER,
                        provider_type="concurrency",
                        concurrency={"limit": 4},
                        base_url="http://127.0.0.1:9302/v1",
                        api_key="test-pg-unified-key-aaa",
                        deployment_type="provider_api",
                        pricing={"prompt": "0.001", "completion": "0.002"},
                        route_metadata={"adapter_kind": "openai_compat"},
                    )
                )
                worker.router.register_route(cat_model, [(q_adapter, 1.0), (c_adapter, 1.0)])
                worker.routing_reconciler.seed_from_services()
                await worker.route_state_resolver.load_all()
                await worker.weight_override_resolver.load_all()

            sync_a = RoutingSynchronizer(worker_a, pool)
            sync_b = RoutingSynchronizer(worker_b, pool)
            assert await sync_a.refresh() is True
            assert await sync_b.refresh() is True

            async with (
                _make_admin_client(worker_a) as client_a,
                _make_admin_client(worker_b) as client_b,
            ):
                # Worker A adds a cloud on_demand route and disables the concurrency route.
                add_resp = await client_a.post(
                    f"/admin/routing/provider-route-candidates/{cat_model}",
                    json={
                        "route_type": "on_demand",
                        "upstream_provider": PROVIDER,
                        "base_url": "http://127.0.0.1:9303/v1",
                        "provider_model_id": cat_model,
                        "weight": 1.0,
                        "capabilities": {
                            "context_length": 4096,
                            "max_output_length": 1024,
                            "input_modalities": ["text"],
                            "supports_tools": True,
                        },
                    },
                )
                assert add_resp.status_code == 200, add_resp.text
                cloud_rid = add_resp.json()["route_id"]

                dis_resp = await client_a.patch(
                    f"/admin/routing/provider-route-states/{cat_model}/{conc_rid}",
                    json={"disabled": True},
                )
                assert dis_resp.status_code == 200, dis_resp.text

                # Worker B has NOT synced cloud_rid yet -> hits _delete_unserved_candidate.
                b_live_ids = {
                    ep_id for _a, _w, ep_id in worker_b.router.routes[cat_model].raw_adapters
                }
                assert cloud_rid not in b_live_ids

                del_b = await client_b.delete(
                    f"/admin/routing/provider-route-candidates/{cat_model}/{cloud_rid}"
                )
                assert del_b.status_code == 409, del_b.text

                # Cloud route remains persisted and both workers stay applied across syncs.
                cands = await store.list_provider_route_candidates_for_model(cat_model)
                assert {c["route_id"] for c in cands} == {cloud_rid}
                for _ in range(2):
                    assert await sync_a.refresh() is True
                    assert await sync_b.refresh() is True
                assert sync_a.state == "applied"
                assert sync_b.state == "applied"

                # A genuinely unbuildable candidate (deleted pinned key) can still be deleted.
                dead_key = await store.add_provider_key(
                    provider=PROVIDER,
                    api_key="test-pg-dead-pinned-key-999",
                    label="dead-pin",
                    created_by="test",
                )
                dead_rid = f"{cat_model}:dead-pin"
                await store.upsert_provider_route_candidate(
                    cat_model,
                    dead_rid,
                    "on_demand",
                    PROVIDER,
                    None,
                    "http://127.0.0.1:9304/v1",
                    dead_key,
                    cat_model,
                    None,
                    None,
                    1.0,
                    None,
                    None,
                    None,
                    deployment_type="provider_api",
                )
                await store.delete_provider_key(dead_key)
                del_dead = await client_b.delete(
                    f"/admin/routing/provider-route-candidates/{cat_model}/{dead_rid}"
                )
                assert del_dead.status_code == 200, del_dead.text
                cands_after = await store.list_provider_route_candidates_for_model(cat_model)
                assert {c["route_id"] for c in cands_after} == {cloud_rid}
        finally:
            for worker in (worker_a, worker_b):
                for managed in list(worker.managed_routers):
                    await managed.stop()
            await pool.close()


async def test_pr3_catalog_model_removal_fenced_against_concurrent_route_add(
    clean_registries,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR 3 P1 regression: catalog model removal refuses 409 if another worker adds a route."""
    from unittest.mock import AsyncMock

    from serving.config.documents import encode, parse
    from serving.servers.routers.admin import provider_routes

    async with mig.migrated_database() as database:
        pool = await postgres.create_pool(database=database, min_size=1, max_size=6)
        store = PostgresOperationalStore(pool, fence_secret=postgres.FENCE_SECRET)
        cfg_store = AppConfigStore(pool)
        await app_config.load(cfg_store)
        app_config.attach(cfg_store)
        monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "1")
        monkeypatch.setattr(provider_routes, "private_upstreams_allowed", lambda: True)
        monkeypatch.setattr(provider_routes, "_verify_for_save", AsyncMock())
        worker_a = _make_worker(store)
        worker_b = _make_worker(store)
        _attach_resolvers(worker_a, store)
        _attach_resolvers(worker_b, store)
        try:
            await _seed_provider(store)
            await provider_registry.apply_provider_definitions_at_boot(store)

            cat_model = "pg-cat-race-model"
            cat_rid = f"{cat_model}:cat-1"
            catalog_doc = {
                "auto": {"enabled": False},
                "models": [
                    {
                        "id": cat_model,
                        "provider": "openai_compat",
                        "base_url": "http://127.0.0.1:9311/v1",
                    },
                    {
                        "id": "keep-other-model",
                        "provider": "openai_compat",
                        "base_url": "http://127.0.0.1:9312/v1",
                    },
                ],
            }
            await app_config.update({"MODEL_CATALOG": encode(catalog_doc)}, updated_by="seed")

            for worker in (worker_a, worker_b):
                adapter = OpenAICompatAdapter(
                    ModelConfig(
                        name=cat_model,
                        id=cat_model,
                        endpoint_id=cat_rid,
                        provider=PROVIDER,
                        base_url="http://127.0.0.1:9311/v1",
                        api_key="test-pg-unified-key-aaa",
                        deployment_type="provider_api",
                        pricing={"prompt": "0.001", "completion": "0.002"},
                        route_metadata={"adapter_kind": "openai_compat"},
                    )
                )
                worker.router.register_route(cat_model, [(adapter, 1.0)])
                worker.routing_reconciler.seed_from_services()
                await worker.route_state_resolver.load_all()
                await worker.weight_override_resolver.load_all()

            sync_a = RoutingSynchronizer(worker_a, pool)
            sync_b = RoutingSynchronizer(worker_b, pool)
            assert await sync_a.refresh() is True
            assert await sync_b.refresh() is True

            async with (
                _make_admin_client(worker_a) as client_a,
                _make_admin_client(worker_b) as client_b,
            ):
                added_rid: list[str] = []

                async def confirm_while_worker_a_adds_route(*_args: Any, **_kwargs: Any) -> None:
                    # Simulate Worker A adding a runtime candidate during B's confirmation step.
                    resp_a = await client_a.post(
                        f"/admin/routing/provider-route-candidates/{cat_model}",
                        json={
                            "route_type": "on_demand",
                            "upstream_provider": PROVIDER,
                            "base_url": "http://127.0.0.1:9313/v1",
                            "provider_model_id": cat_model,
                            "weight": 1.0,
                            "capabilities": {
                                "context_length": 4096,
                                "max_output_length": 1024,
                                "input_modalities": ["text"],
                                "supports_tools": True,
                            },
                        },
                    )
                    assert resp_a.status_code == 200, resp_a.text
                    added_rid.append(resp_a.json()["route_id"])

                monkeypatch.setattr(
                    provider_routes,
                    "ask_then_confirm_administrator",
                    confirm_while_worker_a_adds_route,
                )

                resp_b = await client_b.post(
                    f"/admin/routing/provider-route-removals/{cat_model}/{cat_rid}",
                    json={"password": "confirmed"},
                )
                assert resp_b.status_code == 409, resp_b.text
                assert len(added_rid) == 1

                # Both the newly added runtime route AND the catalog entry survive intact.
                cands = await store.list_provider_route_candidates_for_model(cat_model)
                assert [c["route_id"] for c in cands] == added_rid
                stored_rows = await cfg_store.fetch_all()
                stored_ids = [m["id"] for m in parse(stored_rows["MODEL_CATALOG"].value)["models"]]
                assert cat_model in stored_ids
                assert await sync_a.refresh() is True
                assert await sync_b.refresh() is True
                assert len(worker_a.live_routing_table.resolve(cat_model).endpoints) == 2
                assert len(worker_b.live_routing_table.resolve(cat_model).endpoints) == 2
        finally:
            app_config.reset_state()
            for worker in (worker_a, worker_b):
                for managed in list(worker.managed_routers):
                    await managed.stop()
            await pool.close()


async def test_pr3_offload_delete_protection_reads_db_snapshot_on_unsynced_worker(
    clean_registries,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR 3 P2 regression: an unsynced worker refuses deleting another worker's offload route."""
    from routing.offload import OffloadPolicy
    from serving.config.offload_routes import encode_offload_policy, offload_route_setting_key

    async with mig.migrated_database() as database:
        pool = await postgres.create_pool(database=database, min_size=1, max_size=6)
        store = PostgresOperationalStore(pool, fence_secret=postgres.FENCE_SECRET)
        cfg_store = AppConfigStore(pool)
        monkeypatch.setattr(app_config, "attached_store", lambda: cfg_store)
        worker_a = _make_worker(store)
        worker_b = _make_worker(store)
        _attach_resolvers(worker_a, store)
        _attach_resolvers(worker_b, store)
        try:
            await _seed_provider(store)
            r1 = f"{MODEL_A}:r1"
            r2 = f"{MODEL_A}:r2"
            await _seed_model(store, model_id=MODEL_A, route_id=r1, port=9321)
            await _seed_model(store, model_id=MODEL_A, route_id=r2, port=9322)
            await provider_registry.apply_provider_definitions_at_boot(store)
            for w in (worker_a, worker_b):
                await w.route_state_resolver.load_all()
                await w.weight_override_resolver.load_all()
                assert await RoutingSynchronizer(w, pool).refresh() is True

            # Worker A sets r2 as the model's offload route in PostgreSQL.
            await store.set_setting(
                offload_route_setting_key(MODEL_A),
                encode_offload_policy(OffloadPolicy(route_id=r2, wait_seconds=2.0)),
                "json",
                "admin-a",
            )
            # Worker B has NOT synced the offload policy into process memory.
            assert getattr(worker_b, "offload_route_resolver", None) is None

            async with _make_admin_client(worker_b) as client_b:
                resp = await client_b.delete(
                    f"/admin/routing/provider-route-candidates/{MODEL_A}/{r2}"
                )
                assert resp.status_code == 409, resp.text
                assert "offload route" in resp.json()["detail"]

            cands = await store.list_provider_route_candidates_for_model(MODEL_A)
            assert {c["route_id"] for c in cands} == {r1, r2}
        finally:
            for worker in (worker_a, worker_b):
                for managed in list(worker.managed_routers):
                    await managed.stop()
            await pool.close()


async def test_pr3_unsynced_capability_edit_preserves_db_reasoning_effort_map(
    clean_registries,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR 3 P2 regression: editing capabilities on an unsynced worker preserves DB effort map."""
    async with mig.migrated_database() as database:
        pool = await postgres.create_pool(database=database, min_size=1, max_size=6)
        store = PostgresOperationalStore(pool, fence_secret=postgres.FENCE_SECRET)
        cfg_store = AppConfigStore(pool)
        monkeypatch.setattr(app_config, "attached_store", lambda: cfg_store)
        worker_a = _make_worker(store)
        worker_b = _make_worker(store)
        _attach_resolvers(worker_a, store)
        _attach_resolvers(worker_b, store)
        try:
            await _seed_provider(store)
            r1 = f"{MODEL_A}:r1"
            await _seed_model(store, model_id=MODEL_A, route_id=r1, port=9331)
            await provider_registry.apply_provider_definitions_at_boot(store)
            sync_a = RoutingSynchronizer(worker_a, pool)
            sync_b = RoutingSynchronizer(worker_b, pool)
            for w, s in ((worker_a, sync_a), (worker_b, sync_b)):
                await w.route_state_resolver.load_all()
                await w.weight_override_resolver.load_all()
                assert await s.refresh() is True

            async with (
                _make_admin_client(worker_a) as client_a,
                _make_admin_client(worker_b) as client_b,
            ):
                # Worker A saves a multi-entry reasoning_effort_map override.
                resp_a = await client_a.put(
                    f"/admin/routing/provider-route-capabilities/{MODEL_A}/{r1}",
                    json={
                        "context_length": 8192,
                        "max_output_length": 4096,
                        "input_modalities": ["text"],
                        "supports_tools": True,
                        "reasoning_effort_map": {"low": "low", "high": "high", "none": "none"},
                        "reasoning_off_mode": "thinking_disabled",
                    },
                )
                assert resp_a.status_code == 200, resp_a.text
                assert resp_a.json()["capabilities"]["reasoning_effort_map"] == {
                    "low": "low",
                    "high": "high",
                    "none": "none",
                }
                assert resp_a.json()["capabilities"]["reasoning_off_mode"] == "thinking_disabled"

                # Worker B has NOT synced yet, and edits only max_output_length (no effort field).
                resp_b = await client_b.put(
                    f"/admin/routing/provider-route-capabilities/{MODEL_A}/{r1}",
                    json={
                        "context_length": 8192,
                        "max_output_length": 2048,
                        "input_modalities": ["text"],
                        "supports_tools": True,
                    },
                )
                assert resp_b.status_code == 200, resp_b.text
                assert resp_b.json()["capabilities"]["max_output_length"] == 2048
                assert resp_b.json()["capabilities"]["reasoning_effort_map"] == {
                    "low": "low",
                    "high": "high",
                    "none": "none",
                }
                assert resp_b.json()["capabilities"]["reasoning_off_mode"] == "thinking_disabled"

                # DB row and both synced workers preserve the effort map alongside the new cap.
                from serving.adapters.reasoning_effort import read_effort_map

                cap_rows = await store.list_route_capability_overrides_for_model(MODEL_A)
                assert len(cap_rows) == 1
                stored_caps = (
                    json.loads(cap_rows[0]["capabilities"])
                    if isinstance(cap_rows[0]["capabilities"], str)
                    else dict(cap_rows[0]["capabilities"])
                )
                assert stored_caps["max_output_length"] == 2048
                assert read_effort_map(stored_caps["reasoning_effort_map"]) == {
                    "low": "low",
                    "high": "high",
                    "none": "none",
                }
                assert stored_caps["reasoning_off_mode"] == "thinking_disabled"
                assert await sync_a.refresh() is True
                assert await sync_b.refresh() is True
                for w in (worker_a, worker_b):
                    ep_cfg = w.live_routing_table.resolve(MODEL_A).endpoints[0].adapter.config
                    assert ep_cfg.max_output_length == 2048
                    assert list(ep_cfg.reasoning_effort_map.items()) == [
                        ("low", "low"),
                        ("high", "high"),
                        ("none", "none"),
                    ]
                    assert ep_cfg.reasoning_off_mode == "thinking_disabled"
        finally:
            for worker in (worker_a, worker_b):
                for managed in list(worker.managed_routers):
                    await managed.stop()
            await pool.close()


async def test_pr3_post_commit_refresh_conflict_returns_503_not_409(
    clean_registries,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR 3 P2 regression: a version conflict during post-commit refresh returns 503, not 409."""
    from unittest.mock import AsyncMock

    from serving.routing_runtime.errors import RoutingConflictError
    from serving.servers.routers.admin import provider_routes

    async with mig.migrated_database() as database:
        pool = await postgres.create_pool(database=database, min_size=1, max_size=6)
        store = PostgresOperationalStore(pool, fence_secret=postgres.FENCE_SECRET)
        cfg_store = AppConfigStore(pool)
        monkeypatch.setattr(app_config, "attached_store", lambda: cfg_store)
        monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "1")
        monkeypatch.setattr(provider_routes, "private_upstreams_allowed", lambda: True)
        monkeypatch.setattr(provider_routes, "_verify_for_save", AsyncMock())
        worker_a = _make_worker(store)
        worker_b = _make_worker(store)
        _attach_resolvers(worker_a, store)
        _attach_resolvers(worker_b, store)
        try:
            await _seed_provider(store)
            await _seed_model(store, model_id=MODEL_A, route_id=f"{MODEL_A}:r1", port=9341)
            await provider_registry.apply_provider_definitions_at_boot(store)
            sync_a = RoutingSynchronizer(worker_a, pool)
            sync_b = RoutingSynchronizer(worker_b, pool)
            for w, s in ((worker_a, sync_a), (worker_b, sync_b)):
                await w.route_state_resolver.load_all()
                await w.weight_override_resolver.load_all()
                assert await s.refresh() is True

            orig_reconcile = worker_a.routing_reconciler.reconcile_model_locked
            conflict_once = False

            async def conflict_after_commit(*args: Any, **kwargs: Any) -> Any:
                nonlocal conflict_once
                if not conflict_once:
                    conflict_once = True
                    raise RoutingConflictError("revision changed during post-commit publish")
                return await orig_reconcile(*args, **kwargs)

            monkeypatch.setattr(
                worker_a.routing_reconciler, "reconcile_model_locked", conflict_after_commit
            )

            async with _make_admin_client(worker_a) as client_a:
                resp = await client_a.post(
                    f"/admin/routing/provider-route-candidates/{MODEL_A}",
                    json={
                        "route_type": "on_demand",
                        "upstream_provider": PROVIDER,
                        "base_url": "http://127.0.0.1:9342/v1",
                        "provider_model_id": MODEL_A,
                        "weight": 1.0,
                        "capabilities": {
                            "context_length": 4096,
                            "max_output_length": 1024,
                            "input_modalities": ["text"],
                            "supports_tools": True,
                        },
                    },
                )
                assert resp.status_code == 503, resp.text
                assert "Configuration was saved" in resp.json()["detail"]
                assert "queued for retry" in resp.json()["detail"]

            async with pool.acquire() as conn:
                audit_rows = await conn.fetch(
                    "SELECT action, details FROM admin_audit_log "
                    "WHERE action = 'routing.provider_routes.candidate.create'"
                )
            assert len(audit_rows) == 1
            details = (
                json.loads(audit_rows[0]["details"])
                if isinstance(audit_rows[0]["details"], str)
                else dict(audit_rows[0]["details"])
            )
            assert details["refresh_pending"] is True
            assert MODEL_A in worker_a.routing_retry_models
            assert await sync_a.refresh() is True
            assert await sync_b.refresh() is True
            assert len(worker_a.live_routing_table.resolve(MODEL_A).endpoints) == 2
            assert len(worker_b.live_routing_table.resolve(MODEL_A).endpoints) == 2
        finally:
            for worker in (worker_a, worker_b):
                for managed in list(worker.managed_routers):
                    await managed.stop()
            await pool.close()


async def test_pr3_lagged_worker_cannot_add_orphan_route_after_model_delete(
    clean_registries,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR 3 P1 regression: a lagged worker cannot insert an orphan route after model deletion."""
    from unittest.mock import AsyncMock

    from serving.config.documents import encode
    from serving.servers.routers.admin import provider_routes

    async with mig.migrated_database() as database:
        pool = await postgres.create_pool(database=database, min_size=1, max_size=6)
        store = PostgresOperationalStore(pool, fence_secret=postgres.FENCE_SECRET)
        cfg_store = AppConfigStore(pool)
        await app_config.load(cfg_store)
        app_config.attach(cfg_store)
        monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "1")
        monkeypatch.setattr(provider_routes, "private_upstreams_allowed", lambda: True)
        monkeypatch.setattr(provider_routes, "_verify_for_save", AsyncMock())
        monkeypatch.setattr(provider_routes, "ask_then_confirm_administrator", AsyncMock())
        worker_a = _make_worker(store)
        worker_b = _make_worker(store)
        _attach_resolvers(worker_a, store)
        _attach_resolvers(worker_b, store)
        try:
            await _seed_provider(store)
            await provider_registry.apply_provider_definitions_at_boot(store)

            # Seed both a Runtime model and a Catalog model across both workers.
            rt_model = "pg-orphan-rt-model"
            rt_r1 = f"{rt_model}:r1"
            await _seed_model(store, model_id=rt_model, route_id=rt_r1, port=9351)

            cat_model = "pg-orphan-cat-model"
            cat_r1 = f"{cat_model}:cat-1"
            catalog_doc = {
                "auto": {"enabled": False},
                "models": [
                    {
                        "id": cat_model,
                        "provider": "openai_compat",
                        "base_url": "http://127.0.0.1:9352/v1",
                    },
                    {
                        "id": "keep-other-orphan-test",
                        "provider": "openai_compat",
                        "base_url": "http://127.0.0.1:9353/v1",
                    },
                ],
            }
            await app_config.update({"MODEL_CATALOG": encode(catalog_doc)}, updated_by="seed")

            for worker in (worker_a, worker_b):
                cat_adapter = OpenAICompatAdapter(
                    ModelConfig(
                        name=cat_model,
                        id=cat_model,
                        endpoint_id=cat_r1,
                        provider=PROVIDER,
                        base_url="http://127.0.0.1:9352/v1",
                        api_key="test-pg-unified-key-aaa",
                        deployment_type="provider_api",
                        pricing={"prompt": "0.001", "completion": "0.002"},
                        route_metadata={"adapter_kind": "openai_compat"},
                    )
                )
                worker.router.register_route(cat_model, [(cat_adapter, 1.0)])
                worker.routing_reconciler.seed_from_services()
                await worker.route_state_resolver.load_all()
                await worker.weight_override_resolver.load_all()

            sync_a = RoutingSynchronizer(worker_a, pool)
            sync_b = RoutingSynchronizer(worker_b, pool)
            assert await sync_a.refresh() is True
            assert await sync_b.refresh() is True

            async with (
                _make_admin_client(worker_a) as client_a,
                _make_admin_client(worker_b) as client_b,
            ):
                # 1. Runtime model deleted by Worker B -> lagged Worker A tries to add route -> 409.
                del_rt = await client_b.delete(
                    f"/admin/routing/provider-route-candidates/{rt_model}/{rt_r1}"
                )
                assert del_rt.status_code == 200, del_rt.text
                assert rt_model in worker_a.router.routes  # A has not synced yet.

                add_rt_orphan = await client_a.post(
                    f"/admin/routing/provider-route-candidates/{rt_model}",
                    json={
                        "route_type": "on_demand",
                        "upstream_provider": PROVIDER,
                        "base_url": "http://127.0.0.1:9354/v1",
                        "provider_model_id": rt_model,
                        "weight": 1.0,
                        "capabilities": {
                            "context_length": 4096,
                            "max_output_length": 1024,
                            "input_modalities": ["text"],
                            "supports_tools": True,
                        },
                    },
                )
                assert add_rt_orphan.status_code == 409, add_rt_orphan.text
                assert await store.list_provider_route_candidates_for_model(rt_model) == []
                assert await sync_a.refresh() is True
                assert await sync_b.refresh() is True
                assert worker_a.live_routing_table.resolve(rt_model) is None
                assert worker_b.live_routing_table.resolve(rt_model) is None

                # Re-creating the same Runtime model name now succeeds cleanly (200).
                recreate_rt = await client_b.post(
                    "/admin/routing/provider-route-models",
                    json={
                        "model_id": rt_model,
                        "strategy": "fixed",
                        "route_type": "on_demand",
                        "upstream_provider": PROVIDER,
                        "base_url": "http://127.0.0.1:9355/v1",
                        "provider_model_id": rt_model,
                        "weight": 1.0,
                        "pricing": {"prompt": "0.001", "completion": "0.002"},
                        "capabilities": {
                            "context_length": 4096,
                            "max_output_length": 1024,
                            "input_modalities": ["text"],
                            "supports_tools": True,
                        },
                    },
                )
                assert recreate_rt.status_code == 200, recreate_rt.text

                # 2. Catalog model deleted by Worker B -> lagged Worker A tries to add route -> 409.
                del_cat = await client_b.post(
                    f"/admin/routing/provider-route-removals/{cat_model}/{cat_r1}",
                    json={"password": "confirmed"},
                )
                assert del_cat.status_code == 200, del_cat.text
                assert cat_model in worker_a.router.routes  # A has not synced/retired yet.

                add_cat_orphan = await client_a.post(
                    f"/admin/routing/provider-route-candidates/{cat_model}",
                    json={
                        "route_type": "on_demand",
                        "upstream_provider": PROVIDER,
                        "base_url": "http://127.0.0.1:9356/v1",
                        "provider_model_id": cat_model,
                        "weight": 1.0,
                        "capabilities": {
                            "context_length": 4096,
                            "max_output_length": 1024,
                            "input_modalities": ["text"],
                            "supports_tools": True,
                        },
                    },
                )
                assert add_cat_orphan.status_code == 409, add_cat_orphan.text
                assert await store.list_provider_route_candidates_for_model(cat_model) == []
                await provider_routes.retire_models_removed_from_catalog(worker_a)
                assert await sync_a.refresh() is True
                assert await sync_b.refresh() is True
                assert worker_a.live_routing_table.resolve(cat_model) is None
                assert worker_b.live_routing_table.resolve(cat_model) is None

                # Re-creating the same model name after catalog removal succeeds cleanly (200).
                recreate_cat = await client_b.post(
                    "/admin/routing/provider-route-models",
                    json={
                        "model_id": cat_model,
                        "strategy": "fixed",
                        "route_type": "on_demand",
                        "upstream_provider": PROVIDER,
                        "base_url": "http://127.0.0.1:9357/v1",
                        "provider_model_id": cat_model,
                        "weight": 1.0,
                        "pricing": {"prompt": "0.001", "completion": "0.002"},
                        "capabilities": {
                            "context_length": 4096,
                            "max_output_length": 1024,
                            "input_modalities": ["text"],
                            "supports_tools": True,
                        },
                    },
                )
                assert recreate_cat.status_code == 200, recreate_cat.text
        finally:
            app_config.reset_state()
            for worker in (worker_a, worker_b):
                for managed in list(worker.managed_routers):
                    await managed.stop()
            await pool.close()


async def test_pr3_catalog_model_delete_post_commit_reload_timeout_retires_and_audits(
    clean_registries,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR 3 P2 regression: post-commit reload timeout on catalog delete still retires, audits, and returns 503."""
    from unittest.mock import AsyncMock

    from serving.config.documents import encode, parse
    from serving.servers.routers.admin import provider_routes

    async with mig.migrated_database() as database:
        pool = await postgres.create_pool(database=database, min_size=1, max_size=6)
        store = PostgresOperationalStore(pool, fence_secret=postgres.FENCE_SECRET)
        cfg_store = AppConfigStore(pool)
        await app_config.load(cfg_store)
        app_config.attach(cfg_store)
        monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "1")
        monkeypatch.setattr(provider_routes, "private_upstreams_allowed", lambda: True)
        monkeypatch.setattr(provider_routes, "ask_then_confirm_administrator", AsyncMock())
        worker = _make_worker(store)
        _attach_resolvers(worker, store)
        try:
            await _seed_provider(store)
            await provider_registry.apply_provider_definitions_at_boot(store)

            cat_model = "pg-cat-reload-timeout"
            cat_rid = f"{cat_model}:cat-1"
            catalog_doc = {
                "auto": {"enabled": False},
                "models": [
                    {
                        "id": cat_model,
                        "provider": "openai_compat",
                        "base_url": "http://127.0.0.1:9361/v1",
                    },
                    {
                        "id": "keep-reload-timeout-model",
                        "provider": "openai_compat",
                        "base_url": "http://127.0.0.1:9362/v1",
                    },
                ],
            }
            await app_config.update({"MODEL_CATALOG": encode(catalog_doc)}, updated_by="seed")
            await store.upsert_weight_override(cat_model, cat_rid, 2.5, "admin-seed")

            adapter = OpenAICompatAdapter(
                ModelConfig(
                    name=cat_model,
                    id=cat_model,
                    endpoint_id=cat_rid,
                    provider=PROVIDER,
                    base_url="http://127.0.0.1:9361/v1",
                    api_key="test-pg-unified-key-aaa",
                    deployment_type="provider_api",
                    pricing={"prompt": "0.001", "completion": "0.002"},
                )
            )
            worker.router.register_route(cat_model, [(adapter, 1.0)])
            worker.routing_reconciler.seed_from_services()
            await worker.route_state_resolver.load_all()
            await worker.weight_override_resolver.load_all()
            sync = RoutingSynchronizer(worker, pool)
            assert await sync.refresh() is True

            # Inject a one-shot timeout on the post-commit app_config._reload() read.
            orig_fetch_snapshot = cfg_store.fetch_snapshot
            timed_out_once = False

            async def timeout_first_reload() -> Any:
                nonlocal timed_out_once
                if not timed_out_once:
                    timed_out_once = True
                    raise TimeoutError("simulated post-commit read timeout")
                return await orig_fetch_snapshot()

            monkeypatch.setattr(cfg_store, "fetch_snapshot", timeout_first_reload)

            async with _make_admin_client(worker) as client:
                resp = await client.post(
                    f"/admin/routing/provider-route-removals/{cat_model}/{cat_rid}",
                    json={"password": "confirmed"},
                )
                assert resp.status_code == 503, resp.text
                assert "Configuration was saved" in resp.json()["detail"]
                assert "queued for retry" in resp.json()["detail"]

            # Catalog removal and associated weight cleanup both committed in PostgreSQL.
            stored_rows = await cfg_store.fetch_all()
            stored_ids = [m["id"] for m in parse(stored_rows["MODEL_CATALOG"].value)["models"]]
            assert cat_model not in stored_ids
            assert await store.list_weight_overrides_for_model(cat_model) == []

            # Current worker immediately retired the deleted model and queued retry.
            assert cat_model not in worker.router.routes
            assert worker.live_routing_table.resolve(cat_model) is None
            assert cat_model in worker.routing_retry_models

            # Durable delete audit row was recorded with refresh_pending=True.
            async with pool.acquire() as conn:
                audit_rows = await conn.fetch(
                    "SELECT action, success, details FROM admin_audit_log "
                    "WHERE action = 'routing.provider_routes.model.delete'"
                )
            assert len(audit_rows) == 1
            assert audit_rows[0]["success"] is True
            details = (
                json.loads(audit_rows[0]["details"])
                if isinstance(audit_rows[0]["details"], str)
                else dict(audit_rows[0]["details"])
            )
            assert details["refresh_pending"] is True
            assert "simulated post-commit read timeout" in details["refresh_error"]

            # Background refresh converges cleanly.
            await app_config.refresh()
            assert await sync.refresh() is True
            assert worker.live_routing_table.resolve(cat_model) is None
        finally:
            app_config.reset_state()
            for managed in list(worker.managed_routers):
                await managed.stop()
            await pool.close()


@pytest.mark.parametrize(
    ("stale_edit", "catalog_change"),
    [
        ("strategy_fixed", "delete_model"),
        ("strategy_routewise", "delete_model"),
        ("route_override", "delete_model"),
        ("capabilities", "delete_model"),
        ("strategy_fixed", "empty_object"),
        ("route_override", "null_models"),
        ("capabilities", "empty_list"),
        ("strategy_routewise", "reset"),
        ("strategy_fixed", "reset_to_env"),
    ],
)
async def test_pr3_lagged_worker_cannot_edit_deleted_catalog_model(
    clean_registries,
    monkeypatch: pytest.MonkeyPatch,
    stale_edit: str,
    catalog_change: str,
) -> None:
    """An edit on a lagged worker must respect the catalog resolved inside the transaction."""
    from unittest.mock import AsyncMock

    from serving.config.documents import encode
    from serving.servers.routers.admin import provider_routes

    monkeypatch.delenv("MODEL_CATALOG", raising=False)
    async with mig.migrated_database() as database:
        pool = await postgres.create_pool(database=database, min_size=1, max_size=6)
        store = PostgresOperationalStore(pool, fence_secret=postgres.FENCE_SECRET)
        cfg_store = AppConfigStore(pool)
        await app_config.load(cfg_store)
        app_config.attach(cfg_store)
        monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "1")
        monkeypatch.setattr(provider_routes, "private_upstreams_allowed", lambda: True)
        monkeypatch.setattr(provider_routes, "_verify_for_save", AsyncMock())
        monkeypatch.setattr(provider_routes, "ask_then_confirm_administrator", AsyncMock())
        worker_a = _make_worker(store)
        worker_b = _make_worker(store)
        _attach_resolvers(worker_a, store)
        _attach_resolvers(worker_b, store)
        try:
            await _seed_provider(store)
            await provider_registry.apply_provider_definitions_at_boot(store)

            cat_model = f"pg-stale-cat-{stale_edit}"
            cat_r1 = f"{cat_model}:cat-1"
            catalog_doc = {
                "auto": {"enabled": False},
                "models": [
                    {
                        "id": cat_model,
                        "provider": "openai_compat",
                        "base_url": "http://127.0.0.1:9371/v1",
                    },
                    {
                        "id": "keep-other-stale-edit",
                        "provider": "openai_compat",
                        "base_url": "http://127.0.0.1:9372/v1",
                    },
                ],
            }
            await app_config.update({"MODEL_CATALOG": encode(catalog_doc)}, updated_by="seed")

            for worker in (worker_a, worker_b):
                cat_adapter = OpenAICompatAdapter(
                    ModelConfig(
                        name=cat_model,
                        id=cat_model,
                        endpoint_id=cat_r1,
                        provider=PROVIDER,
                        base_url="http://127.0.0.1:9371/v1",
                        api_key="test-pg-unified-key-aaa",
                        deployment_type="provider_api",
                        pricing={"prompt": "0.001", "completion": "0.002"},
                        route_metadata={"adapter_kind": "openai_compat"},
                    )
                )
                worker.router.register_route(cat_model, [(cat_adapter, 1.0)])
                worker.routing_reconciler.seed_from_services()
                await worker.route_state_resolver.load_all()
                await worker.weight_override_resolver.load_all()

            sync_a = RoutingSynchronizer(worker_a, pool)
            sync_b = RoutingSynchronizer(worker_b, pool)
            assert await sync_a.refresh() is True
            assert await sync_b.refresh() is True

            async with (
                _make_admin_client(worker_a) as client_a,
                _make_admin_client(worker_b) as client_b,
            ):
                # Worker A still has its original catalog seed when the next edit arrives.
                if catalog_change == "delete_model":
                    del_cat = await client_b.post(
                        f"/admin/routing/provider-route-removals/{cat_model}/{cat_r1}",
                        json={"password": "confirmed"},
                    )
                    assert del_cat.status_code == 200, del_cat.text
                else:
                    if catalog_change in ("reset", "reset_to_env"):
                        if catalog_change == "reset_to_env":
                            monkeypatch.setenv("MODEL_CATALOG", encode(catalog_doc))
                        await app_config.delete("MODEL_CATALOG", updated_by="admin")
                    else:
                        empty = {
                            "empty_object": {},
                            "null_models": {"models": None},
                            "empty_list": {"models": []},
                        }
                        await app_config.update(
                            {"MODEL_CATALOG": encode(empty[catalog_change])}, updated_by="admin"
                        )
                    await provider_routes.retire_models_removed_from_catalog(worker_b)
                    assert (cat_model in worker_b.router.routes) == (
                        catalog_change == "reset_to_env"
                    )
                assert cat_model in worker_a.router.routes

                if stale_edit == "strategy_fixed":
                    resp = await client_a.patch(
                        f"/admin/routing/provider-route-strategies/{cat_model}",
                        json={"strategy": "fixed"},
                    )
                elif stale_edit == "strategy_routewise":
                    resp = await client_a.patch(
                        f"/admin/routing/provider-route-strategies/{cat_model}",
                        json={"strategy": "routewise"},
                    )
                elif stale_edit == "route_override":
                    resp = await client_a.put(
                        f"/admin/routing/provider-routes/{cat_model}/{cat_r1}",
                        json={
                            "upstream_provider": PROVIDER,
                            "base_url": "http://127.0.0.1:9373/v1",
                            "provider_model_id": cat_model,
                        },
                    )
                else:
                    resp = await client_a.put(
                        f"/admin/routing/provider-route-capabilities/{cat_model}/{cat_r1}",
                        json={
                            "context_length": 16384,
                            "max_output_length": 2048,
                            "input_modalities": ["text"],
                            "supports_tools": True,
                        },
                    )
                if catalog_change == "reset_to_env":
                    assert resp.status_code == 200, resp.text
                    assert await store.get_setting(f"model_router_strategy:{cat_model}") is not None
                    return
                assert resp.status_code == 409, resp.text

                # Zero leftover rows left behind in PostgreSQL.
                assert await store.get_setting(f"model_router_strategy:{cat_model}") is None
                assert await store.list_provider_route_configs_for_model(cat_model) == []
                assert await store.list_route_capability_overrides_for_model(cat_model) == []
                assert await store.list_provider_route_candidates_for_model(cat_model) == []

                # Both workers sync cleanly and recreating the same model name succeeds (200).
                await provider_routes.retire_models_removed_from_catalog(worker_a)
                assert await sync_a.refresh() is True
                assert await sync_b.refresh() is True
                assert worker_a.live_routing_table.resolve(cat_model) is None
                assert worker_b.live_routing_table.resolve(cat_model) is None

                recreate = await client_b.post(
                    "/admin/routing/provider-route-models",
                    json={
                        "model_id": cat_model,
                        "strategy": "fixed",
                        "route_type": "on_demand",
                        "upstream_provider": PROVIDER,
                        "base_url": "http://127.0.0.1:9374/v1",
                        "provider_model_id": cat_model,
                        "weight": 1.0,
                        "pricing": {"prompt": "0.001", "completion": "0.002"},
                        "capabilities": {
                            "context_length": 4096,
                            "max_output_length": 1024,
                            "input_modalities": ["text"],
                            "supports_tools": True,
                        },
                    },
                )
                assert recreate.status_code == 200, recreate.text
        finally:
            app_config.reset_state()
            for worker in (worker_a, worker_b):
                for managed in list(worker.managed_routers):
                    await managed.stop()
            await pool.close()
