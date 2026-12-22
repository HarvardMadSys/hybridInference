"""Publish a runtime model to two independent routing synchronizers through PostgreSQL."""

from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.model_router_registry import ModelRouterRegistry
from routing.routers import FixedRouter
from serving.adapters import dynamic_keys, provider_registry
from serving.config import app_config, live, nimbus_routes
from serving.config.app_config_store import AppConfigStore
from serving.config.routing_sync import RoutingSynchronizer
from serving.config.settings import get_settings
from serving.config.weight_overrides import WeightOverrideResolver
from serving.servers.bootstrap import _reload_effective_route_state
from serving.servers.deps import AppServices
from serving.servers.routers.admin import nimbus, provider_definitions, provider_routes
from serving.servers.routewise_compat import routewise_router_for
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import migrations as mig, postgres
from tests.fixtures.nimbus import NIMBUS_PROFILE_JSON

pytestmark = [pytest.mark.integration, pytest.mark.dbtest, pytest.mark.asyncio]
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
    await provider_routes.apply_persisted_model_router_strategy_overrides(services, store)
    await provider_routes.apply_persisted_provider_route_candidates(services, store)
    services.routing_sync = RoutingSynchronizer(services, pool)
    await services.routing_sync.refresh()
    if expect_applied:
        assert services.routing_sync.state == "applied"
    assert MODEL in router.routes
    return services


@pytest.fixture
async def workers(monkeypatch, tmp_path):
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    monkeypatch.setenv("JWT_SECRET_KEY", "test-nimbus-worker-jwt-secret" * 2)
    monkeypatch.setenv("NIMBUS_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(nimbus, "ask_then_confirm_administrator", AsyncMock())
    monkeypatch.setattr(provider_definitions, "_configured_provider_specs", dict)
    monkeypatch.setattr(live.COORDINATOR, "reporter", None)
    get_settings.cache_clear()
    dynamic_keys.reset()
    async with mig.scratch_database() as db:
        await mig.upgrade(db)
        pool = await postgres.create_pool(database=db, min_size=1, max_size=6)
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
                for owner in list(worker.managed_routers):
                    await owner.stop()
            dynamic_keys.reset()
            provider_registry.unregister_provider_definition(PROVIDER)
            get_settings.cache_clear()
            await pool.close()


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
        assert writer.model_router_registry.get_router_name(MODEL) == "routewise"
        assert reader.model_router_registry.get_router_name(MODEL) == "routewise"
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
        assert reader.model_router_registry.get_router_name(MODEL) == "fixed"
        # writer has NOT refreshed yet and still holds RouteWise in memory.
        assert writer.model_router_registry.get_router_name(MODEL) == "routewise"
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
        assert writer.model_router_registry.get_router_name(MODEL) == "nimbus"
        assert reader.model_router_registry.get_router_name(MODEL) == "fixed"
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
            assert worker.model_router_registry.get_router_name(MODEL) == "nimbus"
            cloud, local = [a for a, _ in worker.router.routes[MODEL].adapters]
            assert cloud.config.base_url == CLOUD
            assert local.config.base_url == ENGINE and local.config.admission == "nimbus"
            assert local.config.admission_lease_socket.endswith("/lease.sock")
        body["engines"] = (await nimbus_routes.load(store))[MODEL]["engines"]
        owner = reader.model_router_registry.get_router(MODEL)
        revision = reader.routing_sync.applied[MODEL]
        body["cloud_max_input_tokens"] = 512
        await save()
        await reader.routing_sync.refresh()
        assert reader.routing_sync.applied[MODEL] > revision
        assert reader.model_router_registry.get_router(MODEL) is not owner
        assert reader.model_router_registry.get_router(MODEL).params.cloud_max_input_tokens == 512
        key = await store.add_provider_key(
            provider="sglang", api_key="nimbus-local-fixture-key", label=None, created_by=None
        )
        body["engines"][0]["api_key_id"] = key
        body["remote_strategy"] = "routewise"
        await save()
        await reader.routing_sync.refresh()
        assert reader.model_router_registry.nimbus_uses_routewise(MODEL)
        assert (await store.get_setting(f"model_router_strategy:{MODEL}"))["value"] == "routewise"
        assert reader.router.routes[MODEL].adapters[1][0]._key_pool.snapshot_keys() == [
            "nimbus-local-fixture-key"
        ]
        body["strategy"] = "fixed"
        await save()
        await reader.routing_sync.refresh()
        for worker in (writer, reader):
            assert worker.model_router_registry.get_router_name(MODEL) == "fixed"
            assert [a.config.base_url for a, _ in worker.router.routes[MODEL].adapters] == [CLOUD]
        assert (await nimbus_routes.load(store))[MODEL]["engines"] == body["engines"]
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

    rw_a = routewise_router_for(worker_a.model_router_registry.get_router(MODEL))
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
        await _reload_effective_route_state(
            worker_a.weight_override_resolver, worker_a.model_router_registry
        )
        rw_a = routewise_router_for(worker_a.model_router_registry.get_router(MODEL))
        assert rw_a.feasible_endpoints(MODEL, both_eps, prompt_tokens=16) == frozenset({primary_ep})

        # 1b. Restore peer_route=1.0, then zero primary_ep on Worker B and run a SUCCEEDING
        # Nimbus edit on Worker A; primary_ep must likewise be excluded from RouteWise.
        await store.delete_weight_override(MODEL, peer_route)
        await _reload_effective_route_state(
            worker_a.weight_override_resolver, worker_a.model_router_registry
        )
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
        await _reload_effective_route_state(
            worker_a.weight_override_resolver, worker_a.model_router_registry
        )
        rw_a = routewise_router_for(worker_a.model_router_registry.get_router(MODEL))
        assert rw_a.feasible_endpoints(MODEL, both_eps, prompt_tokens=16) == frozenset({peer_route})
        await store.delete_weight_override(MODEL, primary_ep)
        await _reload_effective_route_state(
            worker_a.weight_override_resolver, worker_a.model_router_registry
        )

        # 2. Save an active Nimbus model whose local host later breaks DNS; an uncached
        # worker must still allow Nimbus -> Fixed (200) and Nimbus -> RouteWise (200 when
        # equal weights, 422 when 99:1 canary weights).
        dead_url = "http://dead-gpu.internal:30000/v1"
        real_validate = provider_routes._validate_base_url
        dns_broken = False

        async def fake_validate(url: str, **kwargs) -> str:
            if "dead-gpu.internal" in url:
                if dns_broken:
                    raise provider_routes._BaseUrlNotResolved(
                        status_code=422, detail="base_url host could not be resolved"
                    )
                return url.rstrip("/")
            return await real_validate(url, **kwargs)

        monkeypatch.setattr(provider_routes, "_validate_base_url", fake_validate)
        monkeypatch.setattr(nimbus, "_validate_base_url", fake_validate)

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
        assert worker_c.model_router_registry.get_router_name(MODEL) == "fixed"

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
        assert worker_d.model_router_registry.get_router_name(MODEL) == "routewise"
