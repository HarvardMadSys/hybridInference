"""The routing refresh against PostgreSQL: what another process deletes is forgotten here.

One backend process restores its routes from the store and refreshes, while the
writes of another process go through the operational store, whose triggers
advance the routing counters as they do in production.
"""

from __future__ import annotations

import pytest

from routing.model_router_registry import ModelRouterRegistry
from routing.routers import FixedRouter
from serving.adapters import dynamic_keys, provider_registry
from serving.config import live
from serving.config.routing_sync import RoutingSynchronizer
from serving.routing_runtime import provider_specs as runtime_provider_specs
from serving.servers.deps import AppServices
from serving.servers.routers.admin import provider_routes
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import migrations as mig, postgres

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

GPU_BOX = "gpu-box"
MODEL = "qwen3-8b"
SETTINGS = (f"model_router_strategy:{MODEL}", f"model_required_role:{MODEL}")


@pytest.fixture
def registries(monkeypatch):
    """This process's key and provider registries, empty, with no model catalog."""
    dynamic_keys.reset()
    monkeypatch.setattr(runtime_provider_specs, "configured_provider_specs", dict)
    monkeypatch.setattr(live.COORDINATOR, "reporter", None)
    yield
    dynamic_keys.reset()
    for row in provider_registry.list_provider_definitions():
        provider_registry.unregister_provider_definition(row.provider)


@pytest.mark.parametrize("keyed", [True, False], ids=["with-key", "without-key"])
async def test_a_provider_deleted_with_its_last_route_is_forgotten_by_one_refresh(
    registries, keyed
):
    async with mig.scratch_database() as database:
        await mig.upgrade(database)
        pool = await postgres.create_pool(database=database, min_size=1, max_size=4)
        router = FixedRouter()
        services = AppServices(
            router=router,
            model_router_registry=ModelRouterRegistry(models_config={}, shared_fixed_router=router),
        )
        try:
            store = PostgresOperationalStore(pool, fence_secret=postgres.FENCE_SECRET)
            services.operational_store = store
            # Another process connects a GPU server and serves a model from it.
            await store.upsert_provider_definition(
                provider=GPU_BOX,
                display_name="GPU box",
                adapter_kind="openai_compat",
                default_base_url="http://127.0.0.1:9001/v1",
                created_by=None,
                serves_without_key=not keyed,
            )
            if keyed:
                await store.add_provider_key(
                    provider=GPU_BOX,
                    api_key="gpu-box-db-key-1234567890",
                    label=None,
                    created_by=None,
                )
            await store.set_setting(SETTINGS[0], "fixed", "str", None)
            await store.set_setting(SETTINGS[1], "admin", "str", None)
            await store.upsert_provider_route_candidate(
                MODEL,
                f"{MODEL}:local-9001",
                "on_demand",
                GPU_BOX,
                None,
                "http://127.0.0.1:9001/v1",
                None,
                MODEL,
                None,
                None,
                1.0,
                {"prompt": "0", "completion": "0"},
                None,
                None,
            )
            # This process starts as bootstrap starts it: definitions, then routes.
            await provider_registry.apply_provider_definitions_at_boot(store)
            await provider_routes.apply_persisted_model_router_strategy_overrides(services, store)
            await provider_routes.apply_persisted_provider_route_candidates(services, store)
            sync = RoutingSynchronizer(
                services,
                pool,
                reconcile_model=provider_routes.reconcile_model_from_store,
            )
            await sync.refresh()
            assert sync.state == "applied"
            assert MODEL in router.routes
            assert GPU_BOX in dynamic_keys.get_known_providers()

            # The other process deletes the model, and its route with it, then
            # the provider, before this process refreshes again.
            await store.delete_runtime_model_state(MODEL, SETTINGS)
            await store.delete_provider_keys_for_provider(GPU_BOX)
            await store.delete_provider_definition(GPU_BOX)
            await sync.refresh()

            assert sync.state == "applied"
            assert MODEL not in router.routes
            assert GPU_BOX not in dynamic_keys.get_known_providers()
        finally:
            for managed in list(services.managed_routers):
                await managed.stop()
            await pool.close()
