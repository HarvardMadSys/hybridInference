"""Publish a runtime model to two independent routing synchronizers through PostgreSQL."""

import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient, Response

from migrations import COMPAT_TABLE, VERSION_TABLE
from routing.model_router_registry import ModelRouterRegistry
from routing.routers import AllCircuitsOpenError, FixedRouter
from serving.adapters import dynamic_keys, provider_registry
from serving.config import app_config, live, nimbus_routes, revisions
from serving.config.app_config_store import AppConfigStore, ConfigRow
from serving.config.disabled_providers import DisabledProviderResolver
from serving.config.offload_routes import OffloadRouteResolver, offload_route_setting_key
from serving.config.routing_sync import RoutingSynchronizer
from serving.config.settings import get_settings
from serving.config.weight_overrides import WeightOverrideResolver
from serving.routing_runtime import (
    compiler as runtime_compiler,
    provider_specs as runtime_provider_specs,
    specs as runtime_specs,
)
from serving.routing_runtime.errors import BaseUrlNotResolvedError
from serving.routing_runtime.refresh import _reload_effective_route_state
from serving.servers import bootstrap
from serving.servers.deps import AppServices
from serving.servers.routers.admin import (
    nimbus,
    offload_routes,
    provider_definitions,
    provider_keys,
    provider_routes,
    providers,
    routing_weights,
)
from serving.servers.routers.admin.strategy_snapshot import StrategySnapshot
from serving.servers.routewise_compat import routewise_router_for
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import migrations as mig, postgres
from tests.fixtures.admin_routes import _compat_adapter
from tests.fixtures.nimbus import NIMBUS_PROFILE_JSON

pytestmark = [
    pytest.mark.integration,
    pytest.mark.dbtest,
    pytest.mark.asyncio(loop_scope="module"),
]
MODEL = "qwen3-8b"
CLOUD = "http://127.0.0.1:9001/v1"
ENGINE = "http://127.0.0.1:30000/v1"
PROVIDER = "gpu-box"


async def _seed(store):
    await store.upsert_provider_definition(
        provider=PROVIDER,
        display_name="Cloud",
        adapter_kind="openai_compat",
        default_base_url=CLOUD,
        created_by=None,
        serves_without_key=True,
    )
    await store.set_setting(f"model_router_strategy:{MODEL}", "fixed", "str", None)
    await store.set_setting(f"model_required_role:{MODEL}", "admin", "str", None)
    await store.upsert_provider_route_candidate(
        MODEL,
        f"{MODEL}:local-9001",
        "on_demand",
        PROVIDER,
        None,
        CLOUD,
        None,
        MODEL,
        None,
        None,
        1.0,
        {"prompt": "0", "completion": "0"},
        None,
        None,
        deployment_type="provider_api",
    )
    await provider_registry.apply_provider_definitions_at_boot(store)


async def _worker(pool, store, *, expect_applied: bool = True):
    router = FixedRouter()
    weight_resolver = WeightOverrideResolver(store)
    await weight_resolver.load_all()
    router.weight_override_resolver = weight_resolver
    services = AppServices(
        router=router,
        model_router_registry=ModelRouterRegistry(models_config={}, shared_fixed_router=router),
        operational_store=store,
        weight_override_resolver=weight_resolver,
    )
    await services.routing_reconciler.reconcile_all(op_store=store, is_cold_start=True)
    disabled = DisabledProviderResolver(store)
    await disabled.load_all()
    services.disabled_provider_resolver = router.disabled_provider_resolver = disabled
    services.routing_sync = RoutingSynchronizer(services, pool)
    await services.routing_sync.refresh()
    if expect_applied:
        assert services.routing_sync.state == "applied"
    assert services.live_routing_table.resolve(MODEL) is not None
    return services


_PRESERVED_TABLES = frozenset(
    {
        "alembic_version",
        VERSION_TABLE,
        COMPAT_TABLE,
        "admin_view_state",
        "spend_accounting",
    }
)


def _live_bundle(worker: AppServices, model_id: str = MODEL):
    return worker.live_routing_table.resolve(model_id)


def _live_strategy(worker: AppServices, model_id: str = MODEL) -> str | None:
    bundle = _live_bundle(worker, model_id)
    return bundle.strategy if bundle is not None else None


def _live_router(worker: AppServices, model_id: str = MODEL):
    bundle = _live_bundle(worker, model_id)
    return bundle.router if bundle is not None else None


def _live_route(worker: AppServices, model_id: str = MODEL):
    bundle = _live_bundle(worker, model_id)
    assert bundle is not None and bundle.route is not None
    return bundle.route


def _live_eligible(worker: AppServices, model_id: str = MODEL, **kwargs):
    bundle = _live_bundle(worker, model_id)
    if bundle is None or bundle.route_table is None:
        return []
    return bundle.route_table.eligible_adapters(model_id, **kwargs)


async def _stop_worker(worker: AppServices) -> None:
    worker.live_routing_table.retire_idle_routers_for_shutdown(
        extra_routers=worker.managed_routers,
    )
    await worker.live_routing_table.await_drain_tasks()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def _nimbus_database():
    """Create one migrated database per module; per-test isolation uses TRUNCATE."""
    async with mig.migrated_database() as db:
        pool = await postgres.create_pool(database=db, min_size=1, max_size=6)
        try:
            async with pool.acquire() as conn:
                rows = await conn.fetch(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                )
            tables = sorted(
                row["tablename"] for row in rows if row["tablename"] not in _PRESERVED_TABLES
            )
            truncate_sql = (
                "TRUNCATE TABLE "
                + ", ".join(f'"{name}"' for name in tables)
                + " RESTART IDENTITY CASCADE"
            )
            yield pool, truncate_sql
        finally:
            await pool.close()


async def _reset_database(pool, truncate_sql: str) -> None:
    """Restore the shared module database to the exact post-migration empty state."""
    async with pool.acquire() as conn:
        await conn.execute(truncate_sql)
        # app_config's BEFORE TRUNCATE trigger bumps config_source_revisions;
        # reset and re-seed the two baseline counter rows cleanly afterwards.
        await conn.execute("DELETE FROM config_source_revisions")
        await conn.execute(
            "INSERT INTO config_source_revisions (source, epoch, revision, contracts) VALUES "
            "('app_config', substr(md5(random()::text || clock_timestamp()::text), 1, 16), 0, '{}'::jsonb), "
            "('routing', substr(md5(random()::text || clock_timestamp()::text), 1, 16), 0, '{}'::jsonb)"
        )


@pytest_asyncio.fixture(loop_scope="module")
async def workers(_nimbus_database, monkeypatch, tmp_path):
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    monkeypatch.setenv("JWT_SECRET_KEY", "test-nimbus-worker-jwt-secret" * 2)
    monkeypatch.setenv("NIMBUS_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(nimbus, "ask_then_confirm_administrator", AsyncMock())
    monkeypatch.setattr(runtime_provider_specs, "configured_provider_specs", dict)
    monkeypatch.setattr(live.COORDINATOR, "reporter", None)
    get_settings.cache_clear()
    dynamic_keys.reset()
    pool, truncate_sql = _nimbus_database
    await _reset_database(pool, truncate_sql)
    monkeypatch.setattr(app_config, "attached_store", lambda: AppConfigStore(pool))
    store = PostgresOperationalStore(pool, fence_secret=postgres.FENCE_SECRET)
    processes = []
    try:
        await _seed(store)
        for _ in range(2):
            processes.append(await _worker(pool, store))
        yield processes, store, pool
    finally:
        for worker in processes:
            await _stop_worker(worker)
        dynamic_keys.reset()
        provider_registry.unregister_provider_definition(PROVIDER)
        get_settings.cache_clear()


async def test_only_new_workers_mount_lease_routes_and_refresh_the_effective_params(workers):
    processes, store, pool = workers
    writer, reader = processes
    app = FastAPI()
    app.include_router(nimbus.router)
    app.state.services = writer
    body = {
        "strategy": "nimbus",
        "remote_strategy": "fixed",
        "cloud_ttft": {"fixed_ms": 100, "per_input_token_ms": 0.04},
        "engines": [
            {
                "base_url": ENGINE,
                "provider_model_id": "org/model",
                "spec": {"engine_url": ENGINE, "base_profile_json": NIMBUS_PROFILE_JSON},
            }
        ],
    }
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer test-admin"},
    ) as client:

        async def save():
            current = await client.get("/admin/nimbus/instances", params={"model_id": MODEL})
            assert current.status_code == 200, current.text
            data = current.json()
            response = await client.put(
                "/admin/nimbus/model",
                params={"model_id": MODEL},
                json=body
                | {
                    "expected_epoch": data["epoch"],
                    "expected_revision": data["revision"],
                    "expected_strategy": data["strategy"],
                },
            )
            assert response.status_code == 200, response.text

        # Concurrent strategy change by another administrator must not be silently overwritten.
        stale = (await client.get("/admin/nimbus/instances", params={"model_id": MODEL})).json()
        assert stale["strategy"] == "fixed"
        await store.set_setting(f"model_router_strategy:{MODEL}", "routewise", "str", None)
        missing_expected = await client.put(
            "/admin/nimbus/model",
            params={"model_id": MODEL},
            json={
                **body,
                "strategy": "fixed",
                "cloud_ttft": None,
                "expected_epoch": stale["epoch"],
                "expected_revision": stale["revision"],
            },
        )
        assert missing_expected.status_code == 422
        conflict = await client.put(
            "/admin/nimbus/model",
            params={"model_id": MODEL},
            json={
                **body,
                "strategy": "fixed",
                "cloud_ttft": None,
                "expected_epoch": stale["epoch"],
                "expected_revision": stale["revision"],
                "expected_strategy": stale["strategy"],
            },
        )
        assert conflict.status_code == 409
        assert (await store.get_setting(f"model_router_strategy:{MODEL}"))["value"] == "routewise"

        # A lagging worker still running RouteWise in memory must sync before validating
        # Nimbus + RouteWise after another worker switched the model to Fixed with 99:1 weights.
        await nimbus_routes.bump(pool, {MODEL})
        await writer.routing_sync.refresh()
        await reader.routing_sync.refresh()
        assert _live_strategy(writer) == "routewise"
        assert _live_strategy(reader) == "routewise"
        canary_route = f"{MODEL}:canary-9002"
        await store.upsert_provider_route_candidate(
            MODEL,
            canary_route,
            "on_demand",
            PROVIDER,
            None,
            "http://127.0.0.1:9002/v1",
            None,
            MODEL,
            None,
            None,
            0.01,
            {"prompt": "0", "completion": "0"},
            None,
            None,
            deployment_type="provider_api",
        )
        await store.set_setting(f"model_router_strategy:{MODEL}", "fixed", "str", None)
        await nimbus_routes.bump(pool, {MODEL})
        await reader.routing_sync.refresh()
        assert _live_strategy(reader) == "fixed"
        # writer has NOT refreshed yet and still holds RouteWise in memory.
        assert _live_strategy(writer) == "routewise"
        lagging_attempt = await client.put(
            "/admin/nimbus/model",
            params={"model_id": MODEL},
            json={
                **body,
                "remote_strategy": "routewise",
                "expected_epoch": stale["epoch"],
                "expected_revision": stale["revision"],
                "expected_strategy": "fixed",
            },
        )
        assert lagging_attempt.status_code == 422, lagging_attempt.text
        assert "routewise does not split traffic by route weight" in lagging_attempt.text
        assert await nimbus_routes.load(store) == {}
        await store.delete_provider_route_candidate(MODEL, canary_route)
        await nimbus_routes.bump(pool, {MODEL})
        await writer.routing_sync.refresh()
        await reader.routing_sync.refresh()

        await save()
        assert _live_strategy(writer) == "nimbus"
        assert _live_strategy(reader) == "fixed"
        # Verify the complete view an older process sees during boot and live restore.
        assert (await store.get_setting(f"model_router_strategy:{MODEL}"))["value"] == "fixed"
        assert (await store.get_setting(f"model_required_role:{MODEL}"))["value"] == "admin"
        assert [row["base_url"] for row in await store.list_all_provider_route_candidates()] == [
            CLOUD
        ]
        assert await store.list_all_provider_route_configs() == []
        processes.append(await _worker(pool, store))
        await reader.routing_sync.refresh()
        for worker in processes:
            assert _live_strategy(worker) == "nimbus"
            cloud, local = [a for a, _ in _live_route(worker).adapters]
            assert cloud.config.base_url == CLOUD
            assert local.config.base_url == ENGINE and local.config.admission == "nimbus"
            assert local.config.admission_lease_socket.endswith("/lease.sock")
        body["engines"] = (await nimbus_routes.load(store))[MODEL]["engines"]
        owner = _live_router(reader)
        revision = reader.routing_sync.applied[MODEL]
        body["cloud_max_input_tokens"] = 512
        await save()
        await reader.routing_sync.refresh()
        assert reader.routing_sync.applied[MODEL] > revision
        assert _live_router(reader) is not owner
        assert _live_router(reader).params.cloud_max_input_tokens == 512
        key = await store.add_provider_key(
            provider="sglang", api_key="nimbus-local-fixture-key", label=None, created_by=None
        )
        body["engines"][0]["api_key_id"] = key
        body["remote_strategy"] = "routewise"
        await save()
        await reader.routing_sync.refresh()
        assert _live_router(reader).uses_cloud_routewise
        assert (await store.get_setting(f"model_router_strategy:{MODEL}"))["value"] == "routewise"
        assert _live_route(reader).adapters[1][0]._key_pool.snapshot_keys() == [
            "nimbus-local-fixture-key"
        ]
        body["strategy"] = "fixed"
        await save()
        await reader.routing_sync.refresh()
        for worker in (writer, reader):
            assert _live_strategy(worker) == "fixed"
            assert [a.config.base_url for a, _ in _live_route(worker).adapters] == [CLOUD]
        assert (await nimbus_routes.load(store))[MODEL]["engines"] == body["engines"]
        saves = [
            json.loads(row["details"])
            for row in await pool.fetch(
                "SELECT details FROM admin_audit_log WHERE action = 'nimbus.model.update' "
                "ORDER BY id"
            )
        ]
        # A new engine and a new key are new targets; a limit and a strategy are not.
        assert [save["target_changed"] for save in saves] == [True, False, True, False]
        assert [save["engines"][0]["base_url"] for save in saves] == [ENGINE] * 4
        assert [save["engines"][0]["api_key_id"] for save in saves] == [None, None, key, key]
        assert key in await dynamic_keys._list_route_bound_db_key_ids(store)
        with pytest.raises(nimbus_routes.NimbusRouteConflict):
            await store.delete_provider_key(key)


async def test_multi_worker_zeroed_weight_rebuild_and_dead_dns_exit(workers, monkeypatch):
    processes, store, pool = workers
    worker_a, worker_b = processes
    primary_ep = f"{MODEL}:local-9001"
    peer_route = f"{MODEL}:peer-9002"
    await store.upsert_provider_route_candidate(
        MODEL,
        peer_route,
        "on_demand",
        PROVIDER,
        None,
        "http://127.0.0.1:9002/v1",
        None,
        MODEL,
        None,
        None,
        1.0,
        {"prompt": "0", "completion": "0"},
        None,
        None,
        deployment_type="provider_api",
    )
    await store.set_setting(f"model_router_strategy:{MODEL}", "routewise", "str", None)
    await nimbus_routes.bump(pool, {MODEL})
    for w in (worker_a, worker_b):
        await w.routing_sync.refresh()

    rw_a = routewise_router_for(_live_router(worker_a))
    assert rw_a is not None
    both_eps = frozenset({primary_ep, peer_route})
    assert rw_a.feasible_endpoints(MODEL, both_eps, prompt_tokens=16) == both_eps

    app = FastAPI()
    app.include_router(nimbus.router)
    app.state.services = worker_a
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer test-admin"},
    ) as client:
        # 1a. Worker B zeroes peer_route; a FAILING Nimbus edit on Worker A must still
        # rebuild RouteWise so subsequent periodic ticks never leave peer_route selectable.
        await store.upsert_weight_override(MODEL, peer_route, 0.0, None)
        snap = (await client.get("/admin/nimbus/instances", params={"model_id": MODEL})).json()
        failed_save = await client.put(
            "/admin/nimbus/model",
            params={"model_id": MODEL},
            json={
                "expected_epoch": snap["epoch"],
                "expected_revision": snap["revision"],
                "expected_strategy": "routewise",
                "strategy": "nimbus",
                "remote_strategy": "routewise",
                "cloud_ttft": None,
                "engines": [],
            },
        )
        assert failed_save.status_code == 422
        assert await worker_a.routing_sync.refresh()
        rw_a = routewise_router_for(_live_router(worker_a))
        assert rw_a.feasible_endpoints(MODEL, both_eps, prompt_tokens=16) == frozenset({primary_ep})

        # 1b. Restore peer_route=1.0, then zero primary_ep on Worker B and run a SUCCEEDING
        # Nimbus edit on Worker A; primary_ep must likewise be excluded from RouteWise.
        await store.delete_weight_override(MODEL, peer_route)
        assert await worker_a.routing_sync.refresh()
        await store.upsert_weight_override(MODEL, primary_ep, 0.0, None)
        snap = (await client.get("/admin/nimbus/instances", params={"model_id": MODEL})).json()
        ok_save = await client.put(
            "/admin/nimbus/model",
            params={"model_id": MODEL},
            json={
                "expected_epoch": snap["epoch"],
                "expected_revision": snap["revision"],
                "expected_strategy": "routewise",
                "strategy": "routewise",
                "remote_strategy": "routewise",
                "cloud_ttft": None,
                "engines": [],
            },
        )
        assert ok_save.status_code == 200, ok_save.text
        assert await worker_a.routing_sync.refresh()
        rw_a = routewise_router_for(_live_router(worker_a))
        assert rw_a.feasible_endpoints(MODEL, both_eps, prompt_tokens=16) == frozenset({peer_route})
        await store.delete_weight_override(MODEL, primary_ep)
        assert await worker_a.routing_sync.refresh()

        # 2. Save an active Nimbus model whose local host later breaks DNS; an uncached
        # worker must still allow Nimbus -> Fixed (200) and Nimbus -> RouteWise (200 when
        # equal weights, 422 when 99:1 canary weights).
        dead_url = "http://dead-gpu.internal:30000/v1"
        real_validate = provider_routes._validate_base_url
        real_runtime_validate = runtime_compiler.validate_base_url
        dns_broken = False

        async def fake_validate(url: str, **kwargs) -> str:
            if "dead-gpu.internal" in url:
                if dns_broken:
                    raise provider_routes._BaseUrlNotResolved(
                        status_code=422, detail="base_url host could not be resolved"
                    )
                return url.rstrip("/")
            return await real_validate(url, **kwargs)

        async def fake_runtime_validate(url: str, **kwargs) -> str:
            if "dead-gpu.internal" in url:
                if dns_broken:
                    raise BaseUrlNotResolvedError("base_url host could not be resolved")
                return url.rstrip("/")
            return await real_runtime_validate(url, **kwargs)

        monkeypatch.setattr(provider_routes, "_validate_base_url", fake_validate)
        monkeypatch.setattr(nimbus, "_validate_base_url", fake_validate)
        monkeypatch.setattr(runtime_compiler, "validate_base_url", fake_runtime_validate)

        snap = (await client.get("/admin/nimbus/instances", params={"model_id": MODEL})).json()
        enter = await client.put(
            "/admin/nimbus/model",
            params={"model_id": MODEL},
            json={
                "expected_epoch": snap["epoch"],
                "expected_revision": snap["revision"],
                "expected_strategy": snap["strategy"],
                "strategy": "nimbus",
                "remote_strategy": "fixed",
                "cloud_ttft": {"fixed_ms": 100, "per_input_token_ms": 0.04},
                "engines": [
                    {
                        "base_url": dead_url,
                        "provider_model_id": "org/model",
                        "admission_lease_socket": "/tmp/external-dead-dns.sock",
                    }
                ],
            },
        )
        assert enter.status_code == 200, enter.text
        saved_engines = (await nimbus_routes.load(store))[MODEL]["engines"]

        # Break DNS and set 99:1 cloud weights, then spawn an uncached worker_c.
        dns_broken = True
        await store.upsert_weight_override(MODEL, peer_route, 0.01, None)
        worker_c = await _worker(pool, store, expect_applied=False)
        processes.append(worker_c)
        assert MODEL in worker_c.routing_sync.unresolved
        app.state.services = worker_c

        snap = (await client.get("/admin/nimbus/instances", params={"model_id": MODEL})).json()
        assert snap["strategy"] == "nimbus"
        blocked_rw = await client.put(
            "/admin/nimbus/model",
            params={"model_id": MODEL},
            json={
                "expected_epoch": snap["epoch"],
                "expected_revision": snap["revision"],
                "expected_strategy": "nimbus",
                "strategy": "routewise",
                "remote_strategy": "fixed",
                "cloud_ttft": {"fixed_ms": 100, "per_input_token_ms": 0.04},
                "engines": saved_engines,
            },
        )
        assert blocked_rw.status_code == 422
        assert "routewise does not split traffic by route weight" in blocked_rw.text

        exit_fixed = await client.put(
            "/admin/nimbus/model",
            params={"model_id": MODEL},
            json={
                "expected_epoch": snap["epoch"],
                "expected_revision": snap["revision"],
                "expected_strategy": "nimbus",
                "strategy": "fixed",
                "remote_strategy": "fixed",
                "cloud_ttft": {"fixed_ms": 100, "per_input_token_ms": 0.04},
                "engines": saved_engines,
            },
        )
        assert exit_fixed.status_code == 200, exit_fixed.text
        assert _live_strategy(worker_c) == "fixed"

        # Equalize cloud weights, re-enter Nimbus while DNS works, then break DNS again
        # and verify Nimbus -> RouteWise succeeds (200) on a fresh uncached worker_d.
        await store.delete_weight_override(MODEL, peer_route)
        dns_broken = False
        app.state.services = worker_a
        snap = (await client.get("/admin/nimbus/instances", params={"model_id": MODEL})).json()
        reenter = await client.put(
            "/admin/nimbus/model",
            params={"model_id": MODEL},
            json={
                "expected_epoch": snap["epoch"],
                "expected_revision": snap["revision"],
                "expected_strategy": "fixed",
                "strategy": "nimbus",
                "remote_strategy": "fixed",
                "cloud_ttft": {"fixed_ms": 100, "per_input_token_ms": 0.04},
                "engines": saved_engines,
            },
        )
        assert reenter.status_code == 200, reenter.text

        dns_broken = True
        worker_d = await _worker(pool, store, expect_applied=False)
        processes.append(worker_d)
        assert MODEL in worker_d.routing_sync.unresolved
        app.state.services = worker_d
        snap = (await client.get("/admin/nimbus/instances", params={"model_id": MODEL})).json()
        exit_rw = await client.put(
            "/admin/nimbus/model",
            params={"model_id": MODEL},
            json={
                "expected_epoch": snap["epoch"],
                "expected_revision": snap["revision"],
                "expected_strategy": "nimbus",
                "strategy": "routewise",
                "remote_strategy": "fixed",
                "cloud_ttft": {"fixed_ms": 100, "per_input_token_ms": 0.04},
                "engines": saved_engines,
            },
        )
        assert exit_rw.status_code == 200, exit_rw.text
        assert _live_strategy(worker_d) == "routewise"


@pytest.fixture
def missing_hosts(monkeypatch):
    """DNS failures for one worker at a time, without network calls or retry delays."""
    missing = set()

    async def resolve(host, port, *, rebuilt):
        if host in missing:
            raise provider_routes._BaseUrlNotResolved(422, "DNS unavailable")
        return ["127.0.0.1"]

    async def resolve_runtime(host, port, *, rebuilt, **_kwargs):
        if host in missing:
            raise BaseUrlNotResolvedError("base_url host could not be resolved")
        return ["127.0.0.1"]

    monkeypatch.setattr(provider_routes, "_resolve_base_url_host", resolve)
    monkeypatch.setattr(runtime_specs, "resolve_base_url_host", resolve_runtime)
    return missing


def _client(worker, *routers):
    app = FastAPI()
    for router in (nimbus.router, *routers):
        app.include_router(router)
    app.state.services = worker
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer test-admin"},
    )


async def _snapshot(client):
    response = await client.get("/admin/nimbus/instances", params={"model_id": MODEL})
    assert response.status_code == 200, response.text
    data = response.json()
    return {key: data[key] for key in ("epoch", "revision", "strategy", "model")}


async def _save(client, *, remote="fixed", strategy="nimbus", host=None, cap=None, engines=None):
    snapshot = await _snapshot(client)
    given = engines is not None
    if not given:
        engines = snapshot["model"]["engines"]
    if not given and (not engines or host):
        engines = [
            {
                "base_url": f"http://{host}:30000/v1" if host else ENGINE,
                "provider_model_id": MODEL,
                "admission_lease_socket": f"/tmp/{host or 'initial'}.sock",
            }
        ]
    return await client.put(
        "/admin/nimbus/model",
        params={"model_id": MODEL},
        json={
            "expected_epoch": snapshot["epoch"],
            "expected_revision": snapshot["revision"],
            "expected_strategy": snapshot["strategy"],
            "strategy": strategy,
            "remote_strategy": remote,
            "cloud_max_input_tokens": cap,
            "cloud_ttft": {"fixed_ms": 10, "per_input_token_ms": 0.01},
            "engines": engines,
        },
    )


CANARY = f"{MODEL}:canary"
OFFLOAD = '{"route_id":"qwen3-8b:canary","wait_seconds":1}'


async def _add_canary(store, weight=1 / 99, api_key_id=None, model_id=MODEL):
    await store.upsert_provider_route_candidate(
        model_id,
        f"{model_id}:canary",
        "on_demand",
        PROVIDER,
        None,
        "https://canary.example/v1",
        api_key_id,
        model_id,
        None,
        None,
        weight,
        {"prompt": "0", "completion": "0"},
        None,
        None,
        deployment_type="provider_api",
    )


async def _assert_cloud_cap(worker, monkeypatch, *, blocked=False):
    owner = _live_router(worker)
    if not blocked:
        assert owner.params.cloud_max_input_tokens == 1
    completion = AsyncMock()
    with monkeypatch.context() as patch:
        for adapter, _ in _live_route(worker).adapters:
            patch.setattr(adapter, "chat_completion", completion)
        reason = "Nimbus policy" if blocked else "cloud_max_input_tokens"
        with pytest.raises(AllCircuitsOpenError, match=reason):
            await owner.chat_completion(
                MODEL,
                [{"role": "user", "content": "Long input. " * 100}],
                tools=[{"type": "function", "function": {"name": "f"}}],
                parallel_tool_calls=False,
            )
    completion.assert_not_awaited()


@pytest.mark.parametrize("remote", ["fixed", "routewise"])
@pytest.mark.parametrize("cold", [False, True])
async def test_disabled_sglang_keeps_committed_cloud_policy(workers, monkeypatch, remote, cold):
    processes, store, pool = workers
    writer, reader = processes
    path = "/admin/providers/sglang/disabled"
    async with _client(writer, providers.router) as client:
        assert (await _save(client, remote=remote, cap=1)).status_code == 200
        assert (await client.patch(path, json={"disabled": True})).status_code == 200
        if cold:
            reader = await _worker(pool, store)
            processes.append(reader)
        assert await reader.routing_sync.refresh()
        owner = _live_router(reader)
        assert owner.uses_cloud_routewise == (remote == "routewise")
        plan = owner.surface_plan(MODEL, 1)
        # The declared local endpoint stays in the topology. The shared router
        # must exclude it from dispatch for as long as SGLang is disabled.
        assert plan.cloud and plan.local
        assert not _live_eligible(reader, endpoint_scope=plan.local)
        await _assert_cloud_cap(reader, monkeypatch)
        assert (await client.patch(path, json={"disabled": False})).status_code == 200
        assert await reader.routing_sync.refresh()
        assert _live_eligible(reader, endpoint_scope=plan.local)


@pytest.mark.parametrize("sync", [True, False])
async def test_backup_restore_never_publishes_intermediate_cloud_router(workers, monkeypatch, sync):
    (worker, _), store, _pool = workers
    async with _client(worker) as client:
        assert (await _save(client, cap=1)).status_code == 200
    if not sync:
        worker.routing_sync = None
    read = worker.routing_reconciler.read_snapshot
    started, resume = asyncio.Event(), asyncio.Event()

    async def pause(*args, **kwargs):
        started.set()
        await resume.wait()
        return await read(*args, **kwargs)

    monkeypatch.setattr(worker.routing_reconciler, "read_snapshot", pause)
    task = asyncio.create_task(provider_routes.reconcile_live_routes_from_store(worker, store))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        await _assert_cloud_cap(worker, monkeypatch)
    finally:
        resume.set()
        await asyncio.wait_for(task, timeout=5)
    await _assert_cloud_cap(worker, monkeypatch)


@pytest.mark.parametrize("previous", ["fixed", "routewise"])
async def test_failed_nimbus_build_blocks_stale_cloud_dispatch_until_retry(
    workers, monkeypatch, previous
):
    (writer, reader), _, _pool = workers
    async with _client(writer, provider_routes.router) as client:
        if previous == "routewise":
            assert (await _switch_to_routewise(client, previous)).status_code == 200
            assert await reader.routing_sync.refresh()
        assert _live_strategy(reader) == previous
        assert (await _save(client, cap=1)).status_code == 200
    with monkeypatch.context() as patch:
        patch.setattr(
            runtime_compiler,
            "_build_strategy_router_offline",
            MagicMock(side_effect=RuntimeError("nimbus build failed")),
        )
        assert not await reader.routing_sync.refresh()
        assert MODEL in reader.routing_sync.failed
        assert not _live_eligible(reader)
        await _assert_cloud_cap(reader, monkeypatch, blocked=True)
    assert await reader.routing_sync.refresh()
    await _assert_cloud_cap(reader, monkeypatch)
    assert _live_eligible(reader)


@pytest.mark.parametrize("disable_first", [True, False])
@pytest.mark.parametrize("concurrent", [True, False])
async def test_cannot_disable_and_zero_last_nimbus_cloud_routes(
    workers, missing_hosts, monkeypatch, disable_first, concurrent
):
    processes, store, _ = workers
    await _add_canary(store, weight=1)
    for worker in processes:
        worker.route_state_resolver = await bootstrap._attach_route_states(worker.router, store)
        assert await worker.routing_sync.refresh()
    writer, reader = processes
    routers = provider_routes.router, routing_weights.router
    async with _client(writer, *routers) as a, _client(reader, *routers) as b:
        assert (await _save(a, cap=1)).status_code == 200
        assert await reader.routing_sync.refresh()

        async def disable(client):
            return await client.patch(
                f"/admin/routing/provider-route-states/{MODEL}/{CANARY}", json={"disabled": True}
            )

        async def zero(client):
            return await client.put(
                f"/admin/routing/weights/{MODEL}/{MODEL}:local-9001", json={"weight": 0}
            )

        first, second = (disable, zero) if disable_first else (zero, disable)
        if concurrent:
            transaction = AppConfigStore.transaction

            @asynccontextmanager
            async def interleave(self, **kwargs):
                monkeypatch.setattr(AppConfigStore, "transaction", transaction)
                assert (await first(a)).status_code == 200
                async with transaction(self, **kwargs) as tx:
                    yield tx

            monkeypatch.setattr(AppConfigStore, "transaction", interleave)
        else:
            assert (await first(a)).status_code == 200
        response = await second(b)
        assert response.status_code == (409 if concurrent or not disable_first else 400), (
            response.text
        )

    for worker in processes:
        assert await worker.routing_sync.refresh()
        owner = _live_router(worker)
        expected = f"{MODEL}:local-9001" if disable_first else CANARY
        assert set(owner.surface_plan(MODEL, 1).cloud) == {expected}


async def _switch_to_routewise(client, target):
    if target == "nimbus":
        return await _save(client, remote="routewise")
    return await client.patch(
        f"/admin/routing/provider-route-strategies/{MODEL}", json={"strategy": "routewise"}
    )


def _assert_only_primary(worker):
    rw = routewise_router_for(_live_router(worker))
    primary = f"{MODEL}:local-9001"
    assert rw is not None
    assert rw.feasible_endpoints(MODEL, frozenset({primary, CANARY}), prompt_tokens=16) == {primary}


@pytest.mark.parametrize("target", ["fixed", "routewise"])
async def test_exit_with_dead_engine_before_worker_installs_model(workers, missing_hosts, target):
    (reader, writer), store, _ = workers
    reader.routing_reconciler.tombstone_model_fail_closed(MODEL)
    async with _client(reader) as a, _client(writer) as b:
        assert (await _save(b, host="gpu.example")).status_code == 200
        missing_hosts.add("gpu.example")
        await _add_canary(store)
        assert (await _save(a, strategy="routewise")).status_code == 422
        assert _live_bundle(reader) is None
        await store.delete_provider_route_candidate(MODEL, CANARY)
        res = await _save(a, strategy=target)
        assert res.status_code == 200, res.text
        assert _live_strategy(reader) == target
        assert [a.config.base_url for a, _ in _live_route(reader).adapters] == [CLOUD]


@pytest.mark.parametrize("target", ["nimbus", "routewise", "concurrent-nimbus"])
async def test_offload_cannot_overwrite_a_strategy_switch(
    workers, missing_hosts, monkeypatch, target
):
    (reader, writer), store, _ = workers
    await _add_canary(store, weight=1.0)
    reader.offload_route_resolver = OffloadRouteResolver(store)
    assert await reader.routing_sync.refresh()
    async with (
        _client(reader, offload_routes.router) as a,
        _client(writer, provider_routes.router) as b,
    ):
        if target == "concurrent-nimbus":
            transaction = AppConfigStore.transaction

            @asynccontextmanager
            async def interleave(self, **kwargs):
                monkeypatch.setattr(AppConfigStore, "transaction", transaction)
                # B activates Nimbus after A validated Fixed, before A takes the write lock.
                assert (await _save(b, cap=1)).status_code == 200
                async with transaction(self, **kwargs) as tx:
                    yield tx

            monkeypatch.setattr(AppConfigStore, "transaction", interleave)
        elif target == "routewise":
            assert (await _switch_to_routewise(b, target)).status_code == 200
        else:
            # The ordinary strategy key stays Fixed while Nimbus owns the model.
            assert (await _save(b, cap=1)).status_code == 200
        assert _live_strategy(reader) == "fixed"
        res = await a.put(
            f"/admin/routing/offload-routes/{MODEL}", json={"route_id": CANARY, "wait_seconds": 1}
        )
        assert res.status_code == (409 if target == "concurrent-nimbus" else 422), res.text
    assert await store.get_setting(offload_route_setting_key(MODEL)) is None
    assert reader.offload_route_resolver.get_offload_policy(MODEL) is None
    assert await reader.routing_sync.refresh()
    if target == "routewise":
        assert _live_strategy(reader) == "routewise"
    else:
        for worker in (reader, writer):
            await _assert_cloud_cap(worker, monkeypatch)


async def test_offload_checks_committed_routes_and_allows_inactive_nimbus(
    workers, missing_hosts, monkeypatch
):
    (reader, writer), store, _ = workers
    await _add_canary(store, weight=1.0)
    reader.offload_route_resolver = OffloadRouteResolver(store)
    assert await reader.routing_sync.refresh()
    path = f"/admin/routing/offload-routes/{MODEL}"
    policy = {"route_id": CANARY, "wait_seconds": 1}
    async with _client(reader, offload_routes.router) as a, _client(writer) as b:
        assert (await _save(b, strategy="fixed")).status_code == 200
        assert (await a.put(path, json=policy)).status_code == 200
        assert (await a.delete(path)).status_code == 200
        assert await store.delete_provider_route_candidate(MODEL, CANARY)
        # The disconnected worker still lists the deleted route.
        assert len(_live_route(reader).adapters) == 2
        assert (await a.put(path, json=policy)).status_code == 400
        monkeypatch.setattr(app_config, "attached_store", lambda: None)
        assert (await a.put(path, json=policy)).status_code == 503
    assert await store.get_setting(offload_route_setting_key(MODEL)) is None


@pytest.mark.parametrize("overlap", ["poll", "local-write"])
async def test_offload_reload_cannot_acknowledge_a_skipped_strategy(
    workers, missing_hosts, monkeypatch, overlap
):
    processes, store, pool = workers
    await _add_canary(store, weight=1.0)
    processes.append(await _worker(pool, store))
    admin, writer, observer = processes
    admin.offload_route_resolver = OffloadRouteResolver(store)
    observer.offload_route_resolver = resolver = OffloadRouteResolver(store)
    assert await admin.routing_sync.refresh()
    path = f"/admin/routing/offload-routes/{MODEL}"
    async with (
        _client(admin, offload_routes.router) as a,
        _client(writer, provider_routes.router) as b,
    ):
        res = await a.put(path, json={"route_id": CANARY, "wait_seconds": 1})
        assert res.status_code == 200, res.text
        assert await observer.routing_sync.refresh()
        assert (await a.delete(path)).status_code == 200
        assert (await _switch_to_routewise(b, "routewise")).status_code == 200
    assert resolver.get_offload_policy(MODEL) is not None
    original = store.list_settings
    started, done = asyncio.Event(), asyncio.Event()
    poll = None

    async def reload():
        started.set()
        await resolver.load_all()

    async def load():
        nonlocal poll
        rows = await original()
        if asyncio.current_task() is poll:
            # Hold the periodic result until the synchronizer reports its status.
            await done.wait()
        elif not started.is_set():
            if overlap == "poll":
                poll = asyncio.create_task(reload())
                await asyncio.wait_for(started.wait(), timeout=5)
            else:
                # An unrelated write can fence the in-flight reload, even with a poll lock.
                resolver.clear_model("other")
                started.set()
        return rows

    monkeypatch.setattr(store, "list_settings", load)
    try:
        applied = await observer.routing_sync.refresh()
    finally:
        done.set()
        if poll is not None:
            await poll
    assert started.is_set()
    # Unified per-model snapshot publication reads MODEL's offload policy inside the
    # REPEATABLE READ snapshot transaction, so neither an overlapping periodic poll nor an
    # unrelated local write on another model stalls applying the committed strategy switch.
    assert applied
    assert _live_strategy(observer) == "routewise"
    assert resolver.get_offload_policy(MODEL) is None
    assert await observer.routing_sync.refresh()
    assert _live_strategy(observer) == "routewise"
    assert resolver.get_offload_policy(MODEL) is None


async def test_strategy_refresh_observes_cleared_offload(workers, missing_hosts):
    (reader, writer), store, _ = workers
    await _add_canary(store, weight=1.0)
    await store.set_setting(offload_route_setting_key(MODEL), OFFLOAD, "json", None)
    reader.offload_route_resolver = OffloadRouteResolver(store)
    await reader.offload_route_resolver.load_all()
    async with _client(writer, provider_routes.router) as client:
        assert (await _switch_to_routewise(client, "routewise")).status_code == 422
        await store.delete_setting(offload_route_setting_key(MODEL))
        assert (await _switch_to_routewise(client, "routewise")).status_code == 200
    assert reader.offload_route_resolver.get_offload_policy(MODEL) is not None
    assert await reader.routing_sync.refresh()
    assert _live_strategy(reader) == "routewise"


async def test_failed_publish_does_not_undo_a_newer_strategy_write(workers, monkeypatch):
    (reader, _), store, _ = workers
    key = f"model_router_strategy:{MODEL}"

    async def fail_after_commit(_services):
        await store.set_setting(key, "routewise", "string", "another-admin")
        raise HTTPException(503, "publish failed")

    monkeypatch.setattr(provider_routes, "_reload_committed_exclusions", fail_after_commit)
    async with _client(reader, provider_routes.router) as client:
        assert (await _switch_to_routewise(client, "routewise")).status_code == 503
    assert (await store.get_setting(key))["updated_by"] == "another-admin"
    assert await reader.routing_sync.refresh()
    assert _live_strategy(reader) == "routewise"


async def test_the_first_resource_route_of_a_nimbus_model_with_routewise_can_be_edited(
    workers, missing_hosts, monkeypatch
):
    """The route a runtime model is built from follows its remote pool, as its other routes do."""
    (worker, _), store, _ = workers
    monkeypatch.setattr(provider_routes, "_verify_provider_route", AsyncMock())
    await store.add_provider_key(
        provider="featherless", api_key="featherless-fixture-key", label=None, created_by=None
    )
    first = f"{MODEL}:first"
    base_url = provider_routes._target_for_provider("featherless").default_base_url
    await store.upsert_provider_route_candidate(
        MODEL,
        first,
        "concurrency",
        "featherless",
        None,
        base_url,
        None,
        MODEL,
        None,
        4,
        1.0,
        {"prompt": "0", "completion": "0"},
        None,
        None,
        deployment_type="provider_api",
    )
    await store.delete_provider_route_candidate_with_config(MODEL, f"{MODEL}:local-9001")
    await store.set_setting(f"model_router_strategy:{MODEL}", "routewise", "str", None)
    await dynamic_keys.reconcile_db_keys(store)
    assert await worker.routing_sync.refresh()
    async with _client(worker, provider_routes.router) as client:
        saved = await _save(client, remote="routewise")
        assert saved.status_code == 200, saved.text
        assert _live_strategy(worker) == "nimbus"
        assert _live_route(worker).raw_adapters[0][2] == first

        edited = await client.patch(
            f"/admin/routing/provider-route-candidates/{MODEL}/{first}",
            json={
                "upstream_provider": "featherless",
                "base_url": base_url,
                "provider_model_id": "renamed-upstream",
            },
        )

    assert edited.status_code == 200, edited.text
    assert edited.json()["provider_model_id"] == "renamed-upstream"


async def test_strategy_patch_drops_deleted_canary_from_live_router(workers, missing_hosts):
    (reader, writer), store, _ = workers
    await _add_canary(store, weight=1.0)
    assert await reader.routing_sync.refresh()
    assert await writer.operational_store.delete_provider_route_candidate(MODEL, CANARY)
    assert len(_live_route(reader).adapters) == 2
    async with _client(reader, provider_routes.router) as client:
        res = await _switch_to_routewise(client, "routewise")
        assert res.status_code == 200, res.text
    _assert_only_primary(reader)


@pytest.mark.parametrize("target", ["routewise", "nimbus"])
async def test_switch_excludes_canary_disabled_by_another_worker(workers, missing_hosts, target):
    processes, store, pool = workers
    processes.append(await _worker(pool, store))
    reader, writer, observer = processes
    await _add_canary(store)
    for worker in processes:
        worker.route_state_resolver = await bootstrap._attach_route_states(worker.router, store)
        assert await worker.routing_sync.refresh()
    async with (
        _client(reader, provider_routes.router) as a,
        _client(writer, provider_routes.router) as b,
    ):
        disabled = await b.patch(
            f"/admin/routing/provider-route-states/{MODEL}/{CANARY}", json={"disabled": True}
        )
        assert disabled.status_code == 200, disabled.text
        assert not reader.route_state_resolver.is_excluded(MODEL, CANARY)
        res = await _switch_to_routewise(a, target)
        assert res.status_code == 200, res.text
        _assert_only_primary(reader)

    # The strategy can reach a third worker before its separate exclusion poll.
    assert not observer.route_state_resolver.is_excluded(MODEL, CANARY)
    assert await observer.routing_sync.refresh()
    _assert_only_primary(observer)


async def test_first_override_cannot_commit_while_strategy_holds_revision(workers):
    _, store, pool = workers
    await _add_canary(store, weight=1.0)
    snapshot = await StrategySnapshot.read(AppConfigStore(pool), store, MODEL)
    async with pool.acquire() as conn, conn.transaction():
        await snapshot.lock_for_write(conn)
        # No override row exists yet. The routing revision must fence its insertion.
        with pytest.raises(asyncpg.exceptions.LockNotAvailableError):
            async with pool.acquire() as writer, writer.transaction():
                await writer.execute("SET LOCAL lock_timeout = '150ms'")
                await store.on_connection(writer).upsert_weight_override(
                    MODEL, CANARY, 1 / 99, None
                )
    assert not await store.list_weight_overrides_for_model(MODEL)
    await store.upsert_weight_override(MODEL, CANARY, 1 / 99, None)
    assert await store.list_weight_overrides_for_model(MODEL)


@pytest.mark.parametrize("target", ["routewise", "nimbus"])
@pytest.mark.parametrize(
    ("edit", "expected"),
    [
        ("stale-weight", 422),
        ("weight", 409),
        ("provider", 409),
        ("offload", 409),
        ("other-model", 200),
    ],
)
async def test_routewise_switch_guards_runtime_edits(
    workers, missing_hosts, monkeypatch, target, edit, expected
):
    (reader, writer), store, _ = workers
    await _add_canary(store, weight=1.0)
    for worker in (reader, writer):
        assert await worker.routing_sync.refresh()
    async with (
        _client(reader, provider_routes.router) as a,
        _client(writer, routing_weights.router) as b,
    ):
        before = await _snapshot(b)

        async def set_canary():
            res = await b.put(f"/admin/routing/weights/{MODEL}/{CANARY}", json={"weight": 1 / 99})
            assert res.status_code == 200, res.text

        if edit == "stale-weight":
            await set_canary()
        else:
            # Let B commit after A validates the equal weights but before A takes the write lock.
            transaction = AppConfigStore.transaction

            @asynccontextmanager
            async def interleave(self, **kwargs):
                monkeypatch.setattr(AppConfigStore, "transaction", transaction)
                if edit == "provider":
                    await store.set_provider_disabled(PROVIDER, None)
                elif edit == "offload":
                    await store.set_setting(offload_route_setting_key(MODEL), OFFLOAD, "json", None)
                elif edit == "other-model":
                    await store.upsert_weight_override("other", "other:canary", 1 / 99, None)
                else:
                    await set_canary()
                async with transaction(self, **kwargs) as tx:
                    yield tx

            monkeypatch.setattr(AppConfigStore, "transaction", interleave)

        res = await _switch_to_routewise(a, target)
        assert res.status_code == expected, res.text
        if edit == "other-model":
            assert await store.list_weight_overrides_for_model("other")
            assert _live_strategy(reader) == target
            return
        assert await _snapshot(b) == before
        assert _live_strategy(reader) == "fixed"
        if edit == "stale-weight":
            assert "weight" in res.text
        if edit == "provider":
            assert await store.list_disabled_providers()
        elif edit == "offload":
            assert await store.get_setting(offload_route_setting_key(MODEL))
        else:
            overrides = await store.list_weight_overrides_for_model(MODEL)
            assert [(row["endpoint_id"], row["weight"]) for row in overrides] == [(CANARY, 1 / 99)]


@pytest.mark.parametrize("target", ["routewise", "nimbus"])
@pytest.mark.parametrize("also_local", [False, True])
async def test_partial_cloud_pool_cannot_authorize_routewise(
    workers, missing_hosts, target, also_local
):
    (reader, writer), store, _ = workers
    async with _client(reader) as a, _client(writer) as b:
        assert (await _save(b, host="gpu.example")).status_code == 200
        await _add_canary(store)
        await writer.routing_sync.refresh()
        before = await _snapshot(b)
        control = await _save(b, strategy=target, remote="routewise")
        assert control.status_code == 422 and "weight" in control.text

        missing_hosts.add("canary.example")
        if also_local:
            missing_hosts.add("gpu.example")
        res = await _save(a, strategy=target, remote="routewise")
        assert res.status_code == 503
        assert MODEL not in reader.routing_sync.failed
        assert not await reader.routing_sync.refresh(model_id=MODEL)
        assert MODEL in reader.routing_sync.failed
        assert MODEL not in reader.routing_sync.unresolved
        assert await _snapshot(a) == before
        await writer.routing_sync.refresh()
        assert routewise_router_for(_live_router(writer)) is None
        missing_hosts.clear()
        assert (await _save(a, strategy=target, remote="routewise")).status_code == 422


@pytest.mark.parametrize("remote", ["fixed", "routewise"])
@pytest.mark.parametrize("cold", [False, True])
async def test_pending_local_dns_keeps_nimbus_policy_until_recovery(
    workers, missing_hosts, monkeypatch, remote, cold
):
    (reader, writer), _, _ = workers
    async with _client(writer) as b:
        if cold:
            # This worker has not yet seen the runtime model at all.
            reader.routing_reconciler.tombstone_model_fail_closed(MODEL)
        else:
            assert (await _save(b, remote=remote, cap=64)).status_code == 200
            assert await reader.routing_sync.refresh()
        assert (await _save(b, remote=remote, host="new-gpu.example", cap=64)).status_code == 200

    missing_hosts.add("new-gpu.example")
    assert not await reader.routing_sync.refresh(model_id=MODEL)
    assert MODEL in reader.routing_sync.unresolved
    assert _live_strategy(reader) == "nimbus"
    owner = _live_router(reader)
    assert not owner.route_problems()
    assert owner.uses_cloud_routewise == (remote == "routewise")
    plan = owner.surface_plan(MODEL, 16)
    assert not plan.local and plan.cloud
    cloud = _live_route(reader).adapters[0][0]
    completion = AsyncMock(return_value=cloud.format_response(content="cloud", model=MODEL))
    monkeypatch.setattr(cloud, "chat_completion", completion)
    with pytest.raises(AllCircuitsOpenError, match="cloud_max_input_tokens"):
        await owner.chat_completion(MODEL, [{"role": "user", "content": "Long input. " * 100}])
    completion.assert_not_awaited()

    missing_hosts.clear()
    assert await reader.routing_sync.refresh(model_id=MODEL)
    recovered = _live_router(reader)
    assert type(recovered) is type(owner)
    assert recovered.uses_cloud_routewise == (remote == "routewise")
    assert recovered.surface_plan(MODEL, 16).local
    assert not _live_route(reader).nimbus_local_pending


async def test_validation_weights_follow_inflight_poll(workers, monkeypatch, missing_hosts):
    (reader, writer), store, _ = workers
    await _add_canary(store, weight=1.0)
    await store.upsert_weight_override(MODEL, CANARY, 1.0, None)
    assert await reader.routing_sync.refresh()
    resolver = reader.weight_override_resolver
    await _reload_effective_route_state(resolver, reader.model_router_registry)
    ready, release = asyncio.Event(), asyncio.Event()
    original = store.list_all_weight_overrides

    async def load():
        rows = await original()
        if not ready.is_set():
            ready.set()
            await release.wait()
        return rows

    monkeypatch.setattr(store, "list_all_weight_overrides", load)
    async with _client(reader) as a, _client(writer) as b:
        before = await _snapshot(a)
        poll = asyncio.create_task(
            _reload_effective_route_state(resolver, reader.model_router_registry)
        )
        try:
            await asyncio.wait_for(ready.wait(), timeout=5)
            await store.upsert_weight_override(MODEL, CANARY, 1 / 99, None)
            # Validation reads the committed weight without waiting on or publishing over the poll.
            res = await asyncio.wait_for(_save(a, remote="routewise"), timeout=5)
            assert res.status_code == 422 and "weight" in res.text
            assert resolver.get_snapshot_for_model(MODEL)[CANARY] == 1.0
        finally:
            release.set()
            await poll
        assert await _snapshot(b) == before
        await _reload_effective_route_state(resolver, reader.model_router_registry)
        assert resolver.get_snapshot_for_model(MODEL)[CANARY] == pytest.approx(1 / 99)


@pytest.mark.parametrize("failure", ["version", "weights"])
async def test_failed_refresh_cannot_reuse_old_routing_snapshot(
    workers, monkeypatch, missing_hosts, failure
):
    (reader, writer), store, _ = workers
    await _add_canary(store)
    assert await writer.routing_sync.refresh()
    async with _client(reader) as a, _client(writer) as b:
        before = await _snapshot(a)
        assert (await _save(b, remote="routewise")).status_code == 422
        target, method = (
            (revisions, "read_version")
            if failure == "version"
            else (PostgresOperationalStore, "list_weight_overrides_for_model")
        )
        with monkeypatch.context() as m:
            m.setattr(target, method, AsyncMock(side_effect=TimeoutError()))
            res = await _save(a, remote="routewise")
        assert res.status_code == 503
        assert await _snapshot(b) == before
        assert (await _save(a, remote="routewise")).status_code == 422


async def test_a_stored_route_that_cannot_be_built_does_not_lock_its_model(workers, missing_hosts):
    (first, _), store, pool = workers
    primary = f"{MODEL}:local-9001"
    # A second key, so that deleting the pinned one leaves its provider one.
    pinned, _other = [
        await store.add_provider_key(
            provider=PROVIDER, api_key=f"example-{n}-1234567890", label=None, created_by=None
        )
        for n in ("pinned", "other")
    ]
    await _add_canary(store, api_key_id=pinned)
    async with _client(first, provider_keys.router) as client:
        assert (await client.delete(f"/admin/provider-keys/{pinned}")).status_code == 200
    dynamic_keys.reset()
    worker = await _worker(pool, store, expect_applied=False)
    worker.route_state_resolver = await bootstrap._attach_route_states(worker.router, store)
    assert [entry[2] for entry in _live_route(worker).raw_adapters] == [primary]
    state_path = f"/admin/routing/provider-route-states/{MODEL}/{primary}"
    weight_path = f"/admin/routing/weights/{MODEL}/{primary}"

    async with _client(worker, provider_routes.router, routing_weights.router) as client:
        assert (await client.put(weight_path, json={"weight": 2})).status_code == 200
        assert (await client.delete(weight_path)).status_code == 200
        # The dead route is no route: it cannot stand in for the last live one.
        assert (await client.patch(state_path, json={"disabled": True})).status_code == 409
        assert (await client.put(weight_path, json={"weight": 0})).status_code == 400

        # A strategy change still needs every route, and says which one it lacks.
        switch = await _switch_to_routewise(client, "routewise")
        assert switch.status_code == 503
        assert CANARY in switch.json()["detail"]
        assert "Retry" not in switch.json()["detail"]

        await store.upsert_weight_override(MODEL, CANARY, 0.5, None)
        candidate_path = f"/admin/routing/provider-route-candidates/{MODEL}/{CANARY}"
        deleted = await client.delete(candidate_path)
        assert deleted.status_code == 200, deleted.text
        assert (await client.delete(candidate_path)).status_code == 400
        assert await store.list_weight_overrides_for_model(MODEL) == []
        assert (await _switch_to_routewise(client, "routewise")).status_code == 200
    await _stop_worker(worker)


async def test_a_provider_whose_key_an_engine_uses_cannot_be_deleted(workers, monkeypatch):
    (worker, _), store, _ = workers
    key = await store.add_provider_key(
        provider="sglang", api_key="nimbus-local-fixture-key", label=None, created_by=None
    )
    async with _client(worker, provider_definitions.router) as client:
        assert (await _save(client)).status_code == 200
        snapshot = await _snapshot(client)
        engine = snapshot["model"]["engines"][0] | {"api_key_id": key}
        bound = await _save(client, engines=[engine])
        assert bound.status_code == 200, bound.text

        # A catalog route of kind sglang makes it a built-in provider.
        spec = provider_definitions.ConfigProviderSpec(
            provider="sglang",
            adapter_kind="sglang",
            default_base_url="",
            model_ids=frozenset(["catalog-model"]),
        )
        monkeypatch.setattr(
            provider_definitions, "_configured_provider_specs", lambda: {"sglang": spec}
        )
        monkeypatch.setattr(provider_definitions, "_confirm_recording_refusal", AsyncMock())
        remove = AsyncMock(return_value=(1, 1, []))
        monkeypatch.setattr(
            provider_definitions, "_remove_provider_from_catalog_with_models", remove
        )
        refused = await client.delete("/admin/provider-definitions/sglang")
        assert refused.status_code == 409, refused.text
        remove.assert_not_awaited()
        assert await store.list_disabled_providers() == []

        # An engine bound after that check still keeps its key.
        with pytest.raises(nimbus_routes.NimbusRouteConflict):
            await store.delete_provider_keys_for_provider("sglang")
        assert await store.get_provider_key_full(key) is not None
        assert await store.delete_provider_keys_for_provider("other") == 0

        assert (await _save(client, strategy="fixed", engines=[])).status_code == 200
        gone = await client.delete("/admin/provider-definitions/sglang")
        assert gone.status_code == 200, gone.text
        assert gone.json()["deleted_keys"] == 1


async def test_deleting_a_built_in_provider_takes_its_models_stored_state_with_it(
    workers, monkeypatch
):
    (worker, _), store, pool = workers
    monkeypatch.setattr(provider_definitions, "_confirm_recording_refusal", AsyncMock())
    model_id = "catalog-model"
    spec = provider_definitions.ConfigProviderSpec(
        provider="chutes",
        adapter_kind="chutes",
        default_base_url="",
        model_ids=frozenset([model_id]),
    )
    monkeypatch.setattr(
        provider_definitions, "_configured_provider_specs", lambda: {"chutes": spec}
    )
    catalog = json.dumps(
        {"models": [{"id": model_id, "provider": "chutes", "base_url": "https://one.example/v1"}]}
    )
    config = AppConfigStore(pool)
    await config.write([ConfigRow("MODEL_CATALOG", catalog)])
    await app_config.load(config, bootstrap=False)
    app_config.attach(config)
    strategy_key = f"model_router_strategy:{model_id}"
    await store.set_setting(strategy_key, "fixed", "str", None)
    await _add_canary(store, model_id=model_id)
    path = "/admin/provider-definitions/chutes"

    async with _client(worker, provider_definitions.router) as client:
        refused = await client.delete(path)
        assert refused.status_code == 409, refused.text
        assert model_id in refused.json()["detail"]
        assert (await config.fetch_all())["MODEL_CATALOG"].value == catalog
        assert await store.list_disabled_providers() == []

        await store.delete_provider_route_candidate_with_config(model_id, f"{model_id}:canary")
        deleted = await client.delete(path)

    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["removed_models"] == 1
    assert model_id not in (await config.fetch_all())["MODEL_CATALOG"].value
    assert await store.get_setting(strategy_key) is None


@pytest.mark.parametrize("meanwhile", ["delete", "rename", "route"])
async def test_a_provider_edit_does_not_undo_what_happened_during_its_probe(
    workers, monkeypatch, meanwhile
):
    (worker, _), store, _ = workers
    await store.upsert_provider_definition(
        provider="acme",
        display_name="Acme",
        adapter_kind="openai_compat",
        default_base_url="https://acme.example/v1",
        created_by=None,
    )
    path = "/admin/provider-definitions/acme"
    monkeypatch.setattr(
        provider_definitions, "_validate_server_base_url", AsyncMock(side_effect=lambda url: url)
    )
    monkeypatch.setattr(provider_definitions, "ask_then_confirm_administrator", AsyncMock())
    try:
        async with _client(worker, provider_definitions.router) as client:

            async def probe(**_kwargs):
                if meanwhile == "delete":
                    assert (await client.delete(path)).status_code == 200
                elif meanwhile == "rename":
                    renamed = await client.patch(path, json={"display_name": "Renamed"})
                    assert renamed.status_code == 200, renamed.text
                else:
                    monkeypatch.setattr(
                        provider_definitions,
                        "_models_by_provider",
                        lambda _services: {"acme": {MODEL}},
                    )

            monkeypatch.setattr(provider_definitions, "_probe_openai_compat", probe)
            edited = await client.patch(
                path,
                json={"default_base_url": "https://new.example/v1", "probe_model_id": "example"},
            )
        assert edited.status_code == (404 if meanwhile == "delete" else 409), edited.text
        row = await store.get_provider_definition("acme")
        if meanwhile == "delete":
            assert row is None
        else:
            assert row.default_base_url == "https://acme.example/v1"
            assert row.display_name == ("Renamed" if meanwhile == "rename" else "Acme")
    finally:
        provider_registry.unregister_provider_definition("acme")


def _between_check_and_write(monkeypatch, edit):
    """Run *edit*, another process's, after the next edit's check and before its write."""
    transaction = AppConfigStore.transaction

    @asynccontextmanager
    async def interleave(self, **kwargs):
        monkeypatch.setattr(AppConfigStore, "transaction", transaction)
        assert (await edit()).status_code == 200
        async with transaction(self, **kwargs) as tx:
            yield tx

    monkeypatch.setattr(AppConfigStore, "transaction", interleave)


@pytest.mark.parametrize("concurrent", [False, True])
@pytest.mark.parametrize("other", ["disable", "delete"])
async def test_two_workers_cannot_delete_a_models_last_routes(
    workers, missing_hosts, monkeypatch, other, concurrent
):
    processes, store, _ = workers
    await _add_canary(store, weight=1)
    for worker in processes:
        worker.route_state_resolver = await bootstrap._attach_route_states(worker.router, store)
        assert await worker.routing_sync.refresh()
    primary = f"{MODEL}:local-9001"
    candidates = f"/admin/routing/provider-route-candidates/{MODEL}"
    writer, reader = processes
    async with (
        _client(writer, provider_routes.router) as a,
        _client(reader, provider_routes.router) as b,
    ):

        async def take_out_primary():
            if other == "delete":
                return await a.delete(f"{candidates}/{primary}")
            return await a.patch(
                f"/admin/routing/provider-route-states/{MODEL}/{primary}", json={"disabled": True}
            )

        if concurrent:
            _between_check_and_write(monkeypatch, take_out_primary)
        else:
            assert (await take_out_primary()).status_code == 200
        refused = await b.delete(f"{candidates}/{CANARY}")
        assert refused.status_code == 409, refused.text
    rows = await store.list_provider_route_candidates_for_model(MODEL)
    assert CANARY in {row["route_id"] for row in rows}
    assert len(rows) == (1 if other == "delete" else 2)
    for worker in processes:
        assert await worker.routing_sync.refresh()
        eligible = _live_eligible(worker)
        assert [adapter.config.endpoint_id for adapter, _ in eligible] == [CANARY]


@pytest.mark.parametrize("concurrent", [False, True])
async def test_a_model_is_not_removed_with_a_route_another_worker_joined(
    workers, missing_hosts, monkeypatch, concurrent
):
    (_, reader), store, _ = workers

    async def join():
        await _add_canary(store, weight=1)
        return Response(200)

    async with _client(reader, provider_routes.router) as client:
        if concurrent:
            _between_check_and_write(monkeypatch, join)
        else:
            await join()
        path = f"/admin/routing/provider-route-candidates/{MODEL}/{MODEL}:local-9001"
        refused = await client.delete(path)
    assert refused.status_code == 409, refused.text
    assert _live_bundle(reader) is not None
    assert len(await store.list_provider_route_candidates_for_model(MODEL)) == 2


async def test_a_model_is_not_removed_with_a_stored_route_this_process_could_not_build(
    workers, missing_hosts
):
    """The route left out for its unresolved host is only seen in the write's own read."""
    (_, reader), store, _ = workers
    missing_hosts.add("canary.example")
    await _add_canary(store, weight=1)
    await reader.routing_sync.refresh()
    entries = _live_route(reader).adapters
    assert [adapter.config.endpoint_id for adapter, _ in entries] == [f"{MODEL}:local-9001"]
    async with _client(reader, provider_routes.router) as client:
        path = f"/admin/routing/provider-route-candidates/{MODEL}/{MODEL}:local-9001"
        refused = await client.delete(path)
    assert refused.status_code == 409, refused.text
    assert len(await store.list_provider_route_candidates_for_model(MODEL)) == 2


async def test_a_catalog_model_stays_with_a_stored_route_this_process_could_not_build(
    workers, missing_hosts, monkeypatch
):
    """The catalog is edited in the same transaction, so the refusal keeps the model there too."""
    (_, reader), store, pool = workers
    monkeypatch.setattr(provider_routes, "ask_then_confirm_administrator", AsyncMock())
    model_id, endpoint_id = "catalog-model", "catalog-model:one"
    base_url = "https://one.example/v1"
    catalog = json.dumps(
        {
            "models": [
                {"id": listed, "provider": "openai_compat", "base_url": base_url}
                for listed in (model_id, "another-model")
            ]
        }
    )
    config = AppConfigStore(pool)
    await config.write([ConfigRow("MODEL_CATALOG", catalog)])
    await app_config.load(config, bootstrap=False)
    app_config.attach(config)
    adapter = _compat_adapter(
        model_id=model_id,
        provider="chutes",
        endpoint_id=endpoint_id,
        base_url=base_url,
        provider_model_id="example",
    )
    reader.router.register_route(model_id, [(adapter, 1.0)])
    reader.routing_reconciler.seed_from_services()
    reader.route_state_resolver = await bootstrap._attach_route_states(reader.router, store)
    missing_hosts.add("canary.example")
    await _add_canary(store, model_id=model_id)
    async with _client(reader, provider_routes.router) as client:
        path = f"/admin/routing/provider-route-removals/{model_id}/{endpoint_id}"
        refused = await client.post(path)
    assert refused.status_code == 409, refused.text
    assert "another persisted route" in refused.text
    assert model_id in reader.router.routes
    assert (await config.fetch_all())["MODEL_CATALOG"].value == catalog


@pytest.mark.parametrize("concurrent", [False, True])
async def test_two_workers_cannot_remove_a_catalog_models_last_routes(
    workers, monkeypatch, concurrent
):
    processes, store, _ = workers
    model_id = "catalog-model"
    for worker in processes:
        entries = [
            (
                _compat_adapter(
                    model_id=model_id,
                    provider="chutes",
                    endpoint_id=f"{model_id}:{name}",
                    base_url=f"https://{name}.example/v1",
                    provider_model_id="example",
                ),
                1.0,
            )
            for name in ("one", "two")
        ]
        worker.router.register_route(model_id, entries)
        worker.routing_reconciler.seed_from_services()
        worker.route_state_resolver = await bootstrap._attach_route_states(worker.router, store)
    writer, reader = processes
    path = f"/admin/routing/provider-route-removals/{model_id}/{model_id}"
    async with (
        _client(writer, provider_routes.router) as a,
        _client(reader, provider_routes.router) as b,
    ):

        async def remove_first():
            return await a.post(f"{path}:one")

        if concurrent:
            _between_check_and_write(monkeypatch, remove_first)
        else:
            assert (await remove_first()).status_code == 200
        refused = await b.post(f"{path}:two")
        assert refused.status_code == 409, refused.text
    states = await bootstrap._attach_route_states(FixedRouter(), store)
    assert states.removed_routes() == [(model_id, f"{model_id}:one")]
