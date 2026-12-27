"""Nimbus runtime tables and the compatibility view for older workers."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient

from routing.model_router_registry import ModelRouterRegistry
from routing.routers import FixedRouter
from serving.adapters import dynamic_keys
from serving.config import app_config, nimbus_routes
from serving.servers.deps import AppServices
from serving.servers.routers.admin import provider_routes as routes
from tests.fixtures.admin_routes import _compat_adapter
from tests.fixtures.app_config_store import RoutingConfigStore
from tests.fixtures.nimbus import nimbus_backup_setting
from tests.fixtures.provider_stats import app as admin_app


@pytest.fixture
async def worker():
    dynamic_keys.reset()
    router = FixedRouter()
    cloud = _compat_adapter(
        model_id="chat",
        provider="chutes",
        endpoint_id="cloud",
        base_url="https://cloud.example/v1",
        provider_model_id="cloud-model",
    )
    router.register_route("chat", [(cloud, 1.0)])
    registry = ModelRouterRegistry(
        models_config={"chat": {"router": "fixed"}}, shared_fixed_router=router
    )
    op_store = AsyncMock()
    op_store.on_connection = MagicMock(return_value=op_store)
    op_store.list_provider_route_candidates_for_model.return_value = []
    op_store.list_provider_route_configs_for_model.return_value = []
    op_store.list_all_provider_route_candidates.return_value = []
    op_store.list_all_provider_route_configs.return_value = []
    op_store.list_route_capability_overrides_for_model.return_value = []
    op_store.list_all_route_capability_overrides.return_value = []
    op_store.list_weight_overrides_for_model.return_value = []
    op_store.list_provider_route_states_for_model.return_value = []
    op_store.list_disabled_providers.return_value = []
    op_store.list_provider_definitions.return_value = []
    op_store.list_provider_keys_full.return_value = []
    op_store.list_disabled_provider_env_key_hashes.return_value = set()
    op_store.list_removed_provider_env_key_hashes.return_value = set()
    op_store.list_provider_env_key_min_roles.return_value = {}
    op_store.list_provider_key_min_roles.return_value = {}
    op_store.get_provider_definition.return_value = None
    op_store.get_model_visibility_override.return_value = None
    op_store.get_setting.return_value = None
    op_store.list_settings.return_value = []
    app_config.attach(RoutingConfigStore(op_store, catalog_models=["chat"]))
    services = AppServices(
        router=router, model_router_registry=registry, operational_store=op_store
    )
    try:
        yield services
    finally:
        services.live_routing_table.retire_idle_routers_for_shutdown(
            extra_routers=services.managed_routers
        )
        await services.live_routing_table.await_drain_tasks()
        dynamic_keys.reset()


def _live_bundle(worker, model_id: str = "chat"):
    bundle = worker.live_routing_table.resolve(model_id)
    assert bundle is not None
    return bundle


def _live_uses_routewise(worker, model_id: str = "chat") -> bool:
    bundle = _live_bundle(worker, model_id)
    return bool(
        bundle.strategy == "nimbus"
        and bundle.nimbus_params is not None
        and bundle.nimbus_params.get("routewise") is not None
    )


def _model():
    return nimbus_routes.decode(nimbus_backup_setting()["value"])["chat"]


async def _apply(worker, model, strategy="fixed"):
    store = worker.operational_store
    store.list_all_provider_route_candidates.return_value = []
    store.list_all_provider_route_configs.return_value = []
    store.list_all_route_capability_overrides.return_value = []
    store.list_settings.return_value = [
        {"key": "model_router_strategy:chat", "value": strategy},
        {"key": nimbus_routes.SETTING_KEY, "value": json.dumps({"chat": model})},
    ]
    await routes.refresh_nimbus_model(worker, store, "chat")


@pytest.mark.parametrize("catalog_nimbus", [False, True])
async def test_instances_without_stored_entry_uses_catalog_defaults(worker, catalog_nimbus):
    ttft = {"fixed_ms": 120.0, "per_input_token_ms": 0.02}
    if catalog_nimbus:
        worker.model_router_registry._configs["chat"] = {
            "router": "nimbus",
            "router_params": {"cloud_ttft": ttft, "cloud_max_input_tokens": 8192, "routewise": {}},
        }
    worker.operational_store.list_settings.return_value = [
        {"key": "model_router_strategy:chat", "value": "fixed"}
    ]
    await worker.routing_reconciler.reconcile_model("chat", op_store=worker.operational_store)
    assert _live_bundle(worker).strategy == "fixed"
    assert _live_bundle(worker).nimbus_params is None
    app = admin_app()
    app.state.services = worker
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/admin/nimbus/instances", params={"model_id": "chat"})
    assert response.status_code == 200
    assert response.json()["model"] == {
        "active": False,
        "cloud_ttft": ttft if catalog_nimbus else None,
        "cloud_max_input_tokens": 8192 if catalog_nimbus else None,
        "remote_strategy": "routewise" if catalog_nimbus else "fixed",
        "engines": [],
    }


@pytest.mark.parametrize("remote", ["fixed", "routewise"])
async def test_live_nimbus_switch_preserves_cloud_and_excludes_warm_engines(worker, remote):
    model = _model()
    model["remote_strategy"] = remote
    table = worker.router.routes["chat"]
    cloud = table.adapters[0][0]
    assert routes.nimbus_model_defaults(worker, "chat")["cloud_ttft"] is None
    await routes.validate_nimbus_model(worker, worker.operational_store, "chat", model, "nimbus")
    assert table.adapters == [(cloud, 1.0)]
    await _apply(worker, model, remote)
    bundle = _live_bundle(worker)
    owner = bundle.router
    table = bundle.route
    assert bundle.strategy == "nimbus"
    assert _live_uses_routewise(worker) == (remote == "routewise")
    local = table.adapters[1][0]
    assert local.config.admission == "nimbus"
    assert local.config.admission_lease_socket == "/tmp/external.sock"
    assert local.config.provider_model_id == "org/model"
    assert not local.config.api_keys and not local.config.api_key
    assert local._key_pool is None
    assert not dynamic_keys.get_pools_for_provider("sglang")
    assert not owner.route_problems()
    await _apply(worker, model, remote)
    assert _live_bundle(worker).router is owner
    model["cloud_ttft"]["fixed_ms"] = 333
    await _apply(worker, model, remote)
    bundle = _live_bundle(worker)
    assert bundle.router is not owner
    assert bundle.router.params.cloud_ttft.fixed_ms == 333
    table = bundle.route
    assert table.adapters[1][0] is local
    with pytest.raises(HTTPException, match="Nimbus settings"):
        routes._split_model_route_path(worker, "chat/" + model["engines"][0]["route_id"])
    with pytest.raises(HTTPException, match="cloud route"):
        routes._ensure_not_last_usable_route(worker, "chat", table, "cloud", "disable")
    model["active"] = False
    await _apply(worker, model, remote)
    bundle = _live_bundle(worker)
    table = bundle.route
    assert bundle.strategy == remote
    assert table.adapters == [(cloud, 1.0)]
    assert [a for a, _, _ in table.raw_adapters] == [cloud]
    model["active"] = True
    await _apply(worker, model, remote)
    bundle = _live_bundle(worker)
    table = bundle.route
    assert len(table.adapters) == 2
    assert not bundle.router.route_problems()


async def test_no_engine_or_invalid_ttft_never_changes_live_view(worker):
    model = _model()
    table = worker.router.routes["chat"]
    original = table.adapters
    model["engines"][0]["disabled"] = True
    with pytest.raises(HTTPException, match="at least one Nimbus"):
        await routes.validate_nimbus_model(
            worker, worker.operational_store, "chat", model, "nimbus"
        )
    assert table.adapters is original
    model["engines"][0]["disabled"] = False
    model["cloud_ttft"] = None
    with pytest.raises(HTTPException):
        await routes.validate_nimbus_model(
            worker, worker.operational_store, "chat", model, "nimbus"
        )
    assert table.adapters is original
    assert worker.model_router_registry.get_router_name("chat") == "fixed"


async def test_failed_exit_never_publishes_fixed_with_a_live_local_engine(worker, monkeypatch):
    model = _model()
    await _apply(worker, model)
    before = _live_bundle(worker)
    owner = before.router
    previous = before.route.adapters

    def fail(*args, **kwargs):
        raise RuntimeError("table failed")

    monkeypatch.setattr(worker.live_routing_table, "publish", fail)
    model["active"] = False
    with pytest.raises(HTTPException) as exc:
        await _apply(worker, model)
    assert exc.value.status_code == 503
    after = _live_bundle(worker)
    assert after.router is owner
    assert after.route.adapters == previous


async def test_disable_and_weight_zero_exclude_engine_from_ordinary_admin_edits(worker):
    from serving.servers.routers.admin import routing_weights

    model = _model()
    engine = model["engines"][0]
    await _apply(worker, model)
    table = _live_bundle(worker).route
    assert len(table.adapters) == 2
    assert len(routing_weights._raw_route_entries(table)) == 1
    with pytest.raises(HTTPException):
        routing_weights._entry_for_endpoint(table, engine["route_id"])
    model["active"] = False
    engine["disabled"] = True
    await _apply(worker, model)
    assert len(_live_bundle(worker).route.adapters) == 1
    engine.update(disabled=False, weight=0)
    await _apply(worker, model)
    assert len(_live_bundle(worker).route.adapters) == 1
    model["active"] = True
    engine["weight"] = 3.0
    await _apply(worker, model)
    table = _live_bundle(worker).route
    assert len(table.adapters) == 2
    assert table.adapters[-1][1] == pytest.approx(0.75)


async def test_swapping_remote_strategy_only_rebuilds_the_owner(worker):
    model = _model()
    await _apply(worker, model)
    before = _live_bundle(worker)
    owner = before.router
    local = before.route.adapters[1][0]
    model["remote_strategy"] = "routewise"
    await _apply(worker, model, "routewise")
    after_rw = _live_bundle(worker)
    assert after_rw.router is not owner
    assert _live_uses_routewise(worker)
    assert after_rw.route.adapters[1][0] is local
    model["remote_strategy"] = "fixed"
    await _apply(worker, model)
    assert not _live_uses_routewise(worker)


async def test_clearing_runtime_override_restores_catalog_nimbus_params(worker):
    cloud = worker.router.routes["chat"].adapters[0][0]
    static_local = _compat_adapter(
        model_id="chat",
        provider="sglang",
        endpoint_id="static-local",
        base_url="http://127.0.0.1:30099/v1",
        provider_model_id="local-model",
    )
    static_local.config.deployment_type = "self_hosted"
    static_local.config.admission = "nimbus"
    static_local.config.admission_lease_socket = "/tmp/static.sock"
    worker.router.register_route("chat", [(cloud, 1.0), (static_local, 1.0)])
    worker.model_router_registry._configs["chat"] = {
        "router": "nimbus",
        "router_params": {"cloud_ttft": {"fixed_ms": 120.0, "per_input_token_ms": 0.02}},
    }
    model = _model()
    model["cloud_ttft"] = {"fixed_ms": 500.0, "per_input_token_ms": 0.08}
    await _apply(worker, model)
    assert _live_bundle(worker).nimbus_params["cloud_ttft"]["fixed_ms"] == 500.0
    worker.operational_store.list_settings.return_value = []
    await routes.refresh_nimbus_model(worker, worker.operational_store, "chat")
    assert _live_bundle(worker).nimbus_params["cloud_ttft"]["fixed_ms"] == 120.0


async def test_reenabling_catalog_nimbus_routewise_from_fixed_enforces_canary_weight_guard(worker):
    prod = worker.router.routes["chat"].adapters[0][0]
    staging = _compat_adapter(
        model_id="chat",
        provider="openrouter",
        endpoint_id="staging-canary",
        base_url="https://staging.example/v1",
        provider_model_id="cloud-model",
    )
    static_local = _compat_adapter(
        model_id="chat",
        provider="sglang",
        endpoint_id="static-local",
        base_url="http://127.0.0.1:30099/v1",
        provider_model_id="local-model",
    )
    static_local.config.deployment_type = "self_hosted"
    static_local.config.admission = "nimbus"
    static_local.config.admission_lease_socket = "/tmp/static.sock"
    worker.router.register_route("chat", [(prod, 99.0), (staging, 1.0), (static_local, 1.0)])
    worker.model_router_registry._configs["chat"] = {
        "router": "nimbus",
        "router_params": {
            "cloud_ttft": {"fixed_ms": 120.0, "per_input_token_ms": 0.02},
            "routewise": {},
        },
    }
    worker.operational_store.list_all_provider_route_candidates.return_value = []
    worker.operational_store.list_all_provider_route_configs.return_value = []
    worker.operational_store.list_all_route_capability_overrides.return_value = []
    worker.operational_store.list_settings.return_value = [
        {"key": "model_router_strategy:chat", "value": "fixed"}
    ]
    await worker.routing_reconciler.reconcile_model("chat", op_store=worker.operational_store)
    assert _live_bundle(worker).strategy == "fixed"

    reenable = {
        "active": True,
        "remote_strategy": "routewise",
        "cloud_ttft": {"fixed_ms": 120.0, "per_input_token_ms": 0.02},
        "cloud_max_input_tokens": None,
        "engines": [],
    }
    with pytest.raises(HTTPException, match="staging-canary") as exc_info:
        await routes.validate_nimbus_model(
            worker, worker.operational_store, "chat", reenable, "nimbus"
        )
    assert exc_info.value.status_code == 422

    # Equal cloud weights pass even if the local Nimbus route carries a different YAML weight.
    worker.router.register_route("chat", [(prod, 10.0), (staging, 10.0), (static_local, 1.0)])
    worker.routing_reconciler._catalog_seeds.clear()
    worker.routing_reconciler._initial_seed_completed = False
    worker.live_routing_table._bundles.clear()
    worker.routing_reconciler.seed_from_services()
    await worker.routing_reconciler.reconcile_model("chat", op_store=worker.operational_store)
    await routes.validate_nimbus_model(worker, worker.operational_store, "chat", reenable, "nimbus")


async def test_exit_to_fixed_skips_dns_on_uncached_worker_with_dead_local_engine(
    worker, monkeypatch
):
    async def fail_dns(url: str) -> None:
        raise HTTPException(422, f"base_url host could not be resolved: {url}")

    monkeypatch.setattr(routes, "_validate_base_url", fail_dns)
    dead = _model()
    dead["engines"][0]["base_url"] = "http://dead-gpu.internal:30000/v1"
    inactive = dead | {"active": False}

    # New inactive engine still validates DNS so typos are caught on Add engine.
    with pytest.raises(HTTPException, match="could not be resolved"):
        await routes.validate_nimbus_model(
            worker, worker.operational_store, "chat", inactive, "fixed", previous_engines=()
        )

    # Exiting Nimbus with an already-saved dead engine skips DNS even on an uncached worker.
    await routes.validate_nimbus_model(
        worker,
        worker.operational_store,
        "chat",
        inactive,
        "fixed",
        previous_engines=dead["engines"],
    )
