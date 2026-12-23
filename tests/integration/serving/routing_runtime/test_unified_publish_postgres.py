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
from serving.config.app_config_store import AppConfigStore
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
        api_key="sk-pg-unified-1234567890",
        label="primary",
        created_by=None,
    )


async def test_cold_start_admin_commit_and_two_worker_sync_converge(
    clean_registries,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with mig.scratch_database() as database:
        await mig.upgrade(database)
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
            assert bundle_a1.stamp.epoch != "in-memory"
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
    async with mig.scratch_database() as database:
        await mig.upgrade(database)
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
    async with mig.scratch_database() as database:
        await mig.upgrade(database)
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
    async with mig.scratch_database() as database:
        await mig.upgrade(database)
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
    async with mig.scratch_database() as database:
        await mig.upgrade(database)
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
                    api_key="sk-pg-unified-1234567890",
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
