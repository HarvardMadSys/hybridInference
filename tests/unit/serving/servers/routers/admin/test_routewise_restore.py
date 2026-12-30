"""A config restore leaves every RouteWise model on a started, tracked router.

Restoring one model preserves its warm router until the replacement is
ready. An unchanged owner keeps its quota refresh loop and learned state.
"""

from __future__ import annotations

import time

import pytest

from routing.model_router_registry import ModelRouterRegistry
from routing.routers import FixedRouter
from routing.routewise.router import RouteWiseRouter
from serving.servers.deps import AppServices
from serving.servers.routers.admin.provider_routes import (
    reconcile_live_routes_from_store,
)
from tests.fixtures.admin_routes import _register_on_demand_only_route


def _services(op_store, models_config) -> tuple[AppServices, ModelRouterRegistry, FixedRouter]:
    route_executor = FixedRouter()
    registry = ModelRouterRegistry(
        models_config=models_config,
        shared_fixed_router=route_executor,
    )
    services = AppServices(
        router=route_executor,
        model_router_registry=registry,
        operational_store=op_store,
    )
    return services, registry, route_executor


def _assert_serving(router, services, op_store, model_id: str) -> None:
    assert isinstance(router, RouteWiseRouter)
    assert router._lifecycle_started is True
    assert router._operational_store is op_store
    bundle = services.live_routing_table.resolve(model_id)
    assert bundle is not None and bundle.router is router


@pytest.mark.asyncio
async def test_a_routewise_model_keeps_its_warm_router(admin_client):
    _client, op_store, _fixture_router, _fake, _verify = admin_client
    services, registry, route_executor = _services(op_store, {"rw-model": {"router": "routewise"}})
    _register_on_demand_only_route(route_executor, model_id="rw-model")
    booted = registry.get_router("rw-model")
    booted.attach_operational_store(op_store)
    await booted.start()
    booted._latency_profiles["rw-model:openrouter-api"].record(time.time(), 250.0)

    await reconcile_live_routes_from_store(services, op_store)

    bundle = services.live_routing_table.resolve("rw-model")
    assert bundle is not None
    live = bundle.router
    assert live is booted
    _assert_serving(live, services, op_store, "rw-model")
    # What it learned is still there.
    assert live._latency_profiles["rw-model:openrouter-api"].sample_count(time.time()) == 1
    await live.stop()


@pytest.mark.asyncio
async def test_restore_reads_the_complete_override_before_replacing_a_live_router(admin_client):
    _client, op_store, _fixture_router, _fake, _verify = admin_client
    model = "restored"
    services, _registry, route_executor = _services(op_store, {model: {"router": "fixed"}})
    _register_on_demand_only_route(route_executor, model_id=model)
    op_store.list_settings.return_value = [
        {"key": f"model_router_strategy:{model}", "value": "routewise"}
    ]
    await reconcile_live_routes_from_store(services, op_store)
    bundle = services.live_routing_table.resolve(model)
    assert bundle is not None
    owner = bundle.router
    try:
        _assert_serving(owner, services, op_store, model)
        op_store.list_settings.side_effect = RuntimeError("settings unavailable")
        with pytest.raises(RuntimeError, match="settings unavailable"):
            await reconcile_live_routes_from_store(services, op_store)
        bundle = services.live_routing_table.resolve(model)
        assert bundle is not None and bundle.router is owner
        _assert_serving(owner, services, op_store, model)

        op_store.list_settings.side_effect = None
        op_store.list_settings.return_value = []
        await reconcile_live_routes_from_store(services, op_store)
        after = services.live_routing_table.resolve(model)
        assert after is not None
        assert after.strategy == "fixed"
        assert isinstance(after.router, FixedRouter)
        assert services.live_routing_table.is_router_retired(owner)
    finally:
        await owner.stop()
