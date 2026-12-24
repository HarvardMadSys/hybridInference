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


def _assert_serving(router, services, op_store) -> None:
    assert isinstance(router, RouteWiseRouter)
    assert router._lifecycle_started is True
    assert router._operational_store is op_store
    assert router in services.managed_routers


@pytest.mark.asyncio
async def test_a_routewise_model_keeps_its_warm_router(admin_client):
    _client, op_store, _fixture_router, _fake, _verify = admin_client
    services, registry, route_executor = _services(op_store, {"rw-model": {"router": "routewise"}})
    _register_on_demand_only_route(route_executor, model_id="rw-model")
    booted = registry.get_router("rw-model")
    booted.attach_operational_store(op_store)
    await booted.start()
    services.managed_routers.append(booted)
    booted._latency_profiles["rw-model:openrouter-api"].record(time.time(), 250.0)

    await reconcile_live_routes_from_store(services, op_store)

    live = registry.get_router("rw-model")
    assert live is booted
    _assert_serving(live, services, op_store)
    # What it learned is still there.
    assert live._latency_profiles["rw-model:openrouter-api"].sample_count(time.time()) == 1
    await live.stop()


@pytest.mark.asyncio
async def test_restore_reads_the_complete_override_before_replacing_a_live_router(admin_client):
    _client, op_store, _fixture_router, _fake, _verify = admin_client
    model = "restored"
    services, registry, route_executor = _services(op_store, {model: {"router": "fixed"}})
    _register_on_demand_only_route(route_executor, model_id=model)
    op_store.list_settings.return_value = [
        {"key": f"model_router_strategy:{model}", "value": "routewise"}
    ]
    await reconcile_live_routes_from_store(services, op_store)
    owner = registry.get_router(model)
    try:
        _assert_serving(owner, services, op_store)
        op_store.list_settings.side_effect = RuntimeError("settings unavailable")
        with pytest.raises(RuntimeError, match="settings unavailable"):
            await reconcile_live_routes_from_store(services, op_store)
        assert registry.get_router(model) is owner
        _assert_serving(owner, services, op_store)

        op_store.list_settings.side_effect = None
        op_store.list_settings.return_value = []
        await reconcile_live_routes_from_store(services, op_store)
        assert registry.get_router(model) is route_executor
        assert owner not in services.managed_routers
    finally:
        await owner.stop()
