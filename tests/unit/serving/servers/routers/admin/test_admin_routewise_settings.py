"""Tests for dedicated admin Routewise settings endpoints."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.model_router_registry import ModelRouterRegistry
from routing.routers import FixedRouter
from routing.routewise.config import RouteWiseConfig
from routing.routewise.router import RouteWiseProbeResult, RouteWiseRouter
from serving.audit import AuditTarget
from serving.config import app_config
from serving.config.routewise_model_settings import (
    ROUTEWISE_SETTING_KEYS,
    RouteWiseSettingsResolver,
    model_routewise_setting_key,
)
from serving.config.runtime_settings import RuntimeSettings
from serving.servers.deps import AppServices
from serving.servers.routers import admin as admin_router
from serving.servers.routers.admin import routewise as routewise_admin
from tests.fixtures.admin_routes import _compat_adapter
from tests.fixtures.app_config_store import RoutingConfigStore


async def _install_model_settings_registry(
    client,
    op_store,
    *,
    models_config,
    alias_to_model=None,
):
    rows: dict[str, dict[str, str]] = {}

    async def get_setting(key):
        return rows.get(key)

    async def set_setting(key, value, value_type, modified_by):
        rows[key] = {
            "value": value,
            "value_type": value_type,
            "modified_by": modified_by,
        }

    async def delete_setting(key):
        return rows.pop(key, None) is not None

    async def list_settings():
        return [{"key": key, **row} for key, row in rows.items()]

    op_store.get_setting = AsyncMock(side_effect=get_setting)
    op_store.set_setting = AsyncMock(side_effect=set_setting)
    op_store.delete_setting = AsyncMock(side_effect=delete_setting)
    op_store.list_settings = AsyncMock(side_effect=list_settings)

    services = client._transport.app.state.services
    shared_router = FixedRouter()
    aliases_by_model: dict[str, list[str]] = {}
    for alias, target in (alias_to_model or {}).items():
        aliases_by_model.setdefault(target, []).append(alias)
    for mid in models_config:
        adapter = _compat_adapter(
            model_id=mid,
            provider="openrouter",
            endpoint_id=f"{mid}:openrouter-api",
            base_url="https://openrouter.ai/api/v1",
            provider_model_id=mid,
        )
        shared_router.register_route(mid, [(adapter, 1.0)], aliases=aliases_by_model.get(mid))
    registry = ModelRouterRegistry(
        models_config=models_config,
        alias_to_model=alias_to_model,
        shared_fixed_router=shared_router,
    )
    services.router = shared_router
    services.model_router_registry = registry
    services.routing_reconciler._catalog_seeds.clear()
    services.routing_reconciler._seeded = False
    resolver = RouteWiseSettingsResolver(op_store, services.runtime_settings, registry)
    await resolver.load_all()
    services.routewise_settings_resolver = resolver
    return registry, resolver, rows


@pytest.fixture
def mock_stores():
    op_store = MagicMock()
    op_store.on_connection = MagicMock(return_value=op_store)
    op_store.get_setting = AsyncMock(return_value=None)
    op_store.set_setting = AsyncMock()
    op_store.delete_setting = AsyncMock(return_value=False)
    op_store.list_settings = AsyncMock(return_value=[])
    op_store.log_admin_action = AsyncMock()
    op_store.list_signup_allowed_domains = AsyncMock(return_value=[])
    op_store.list_provider_route_candidates_for_model = AsyncMock(return_value=[])
    op_store.list_provider_route_configs_for_model = AsyncMock(return_value=[])
    op_store.list_all_provider_route_candidates = AsyncMock(return_value=[])
    op_store.list_all_provider_route_configs = AsyncMock(return_value=[])
    op_store.list_route_capability_overrides_for_model = AsyncMock(return_value=[])
    op_store.list_weight_overrides_for_model = AsyncMock(return_value=[])
    op_store.list_provider_route_states_for_model = AsyncMock(return_value=[])
    op_store.list_disabled_providers = AsyncMock(return_value=[])
    op_store.list_provider_definitions = AsyncMock(return_value=[])
    op_store.get_model_visibility_override = AsyncMock(return_value=None)
    op_store.list_provider_keys_full = AsyncMock(return_value=[])
    op_store.list_disabled_provider_env_key_hashes = AsyncMock(return_value=set())
    op_store.list_removed_provider_env_key_hashes = AsyncMock(return_value=set())
    op_store.list_provider_env_key_min_roles = AsyncMock(return_value={})
    op_store.list_provider_key_min_roles = AsyncMock(return_value={})
    op_store.get_provider_definition = AsyncMock(return_value=None)
    return op_store


@pytest.fixture
async def admin_client(monkeypatch, mock_stores):
    op_store = mock_stores
    app_config.attach(RoutingConfigStore(op_store))
    app = FastAPI(title="Admin Routewise Settings Test")

    fixed_router = FixedRouter()
    services = AppServices(
        router=fixed_router,
        db_pools=MagicMock(),
        operational_store=op_store,
        log_store=MagicMock(),
        runtime_settings=RuntimeSettings(op_store),
        model_router_registry=ModelRouterRegistry(
            models_config={},
            shared_fixed_router=fixed_router,
        ),
    )
    app.state.services = services
    app.include_router(admin_router.router)

    transport = ASGITransport(app=app)
    client = AsyncClient(transport=transport, base_url="http://test")

    mock_log_action = AsyncMock()
    monkeypatch.setattr("serving.servers.routers.admin.routewise.log_admin_action", mock_log_action)
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    monkeypatch.setenv("API_KEY_SECRET", "unit-test-secret")

    try:
        yield client, op_store, mock_log_action
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_list_routewise_settings_returns_curated_runtime_keys(admin_client):
    client, op_store, _ = admin_client
    op_store.list_settings = AsyncMock(
        return_value=[
            {"key": "routewise_budget_alpha", "value": "0.6", "value_type": "float"},
            {"key": "routewise_latency_slo_sec", "value": "1.5", "value_type": "float"},
            {"key": "routewise_probe_enabled", "value": "false", "value_type": "bool"},
            {"key": "routewise_probe_interval_sec", "value": "300.0", "value_type": "float"},
        ]
    )

    response = await client.get(
        "/admin/routewise/settings",
        headers={"Authorization": "Bearer test-admin"},
    )

    assert response.status_code == 200
    items = response.json()["settings"]
    keys = [item["key"] for item in items]
    assert keys == [
        "routewise_budget_alpha",
        "routewise_latency_slo_sec",
        "routewise_probe_enabled",
        "routewise_probe_interval_sec",
    ]
    alpha = next(item for item in items if item["key"] == "routewise_budget_alpha")
    assert alpha["value"] == 0.6
    slo = next(item for item in items if item["key"] == "routewise_latency_slo_sec")
    assert slo["value"] == 1.5
    probe_enabled = next(item for item in items if item["key"] == "routewise_probe_enabled")
    assert probe_enabled["value"] is False


@pytest.mark.asyncio
async def test_model_settings_patch_isolates_models_and_persists_canonical_key(admin_client):
    client, op_store, audit = admin_client
    registry, _resolver, rows = await _install_model_settings_registry(
        client,
        op_store,
        models_config={
            "model-a": {
                "router": "routewise",
                "router_params": {"budget_alpha": 0.2},
            },
            "model-b": {
                "router": "routewise",
                "router_params": {"budget_alpha": 0.8},
            },
        },
        alias_to_model={"model/a": "model-a"},
    )
    router_a = registry.get_router("model-a")
    router_b = registry.get_router("model-b")

    response = await client.patch(
        "/admin/routewise/model-settings/routewise_budget_alpha",
        params={"model_id": "model/a"},
        json={"value": 0.4},
        headers={"Authorization": "Bearer test-admin"},
    )

    assert response.status_code == 200
    assert response.json()["value"] == 0.4
    assert response.json()["default_value"] == 0.2
    assert response.json()["source"] == "runtime_override"
    assert response.json()["overridden"] is True
    services = client._transport.app.state.services
    bundle_a = services.live_routing_table.resolve("model-a")
    bundle_b = services.live_routing_table.resolve("model-b")
    assert bundle_a is not None and bundle_b is not None
    router_a = bundle_a.router
    router_b = bundle_b.router
    assert isinstance(router_a, RouteWiseRouter)
    assert isinstance(router_b, RouteWiseRouter)
    assert router_a.config.budget_alpha == 0.4
    assert router_b.config.budget_alpha == 0.8
    scoped_key = model_routewise_setting_key("routewise_budget_alpha", "model-a")
    assert rows[scoped_key]["value"] == "0.4"
    assert model_routewise_setting_key("routewise_budget_alpha", "model/a") not in rows
    audit_kwargs = audit.await_args.kwargs
    assert audit_kwargs["details"]["admin_id"]
    # The canonical model is the typed target. Legacy rows of this action put
    # the model id in target_user_id; a model id is never an affected user.
    assert audit_kwargs["target"] == AuditTarget.model("model-a")
    assert audit_kwargs.get("target_user_id") is None
    assert audit_kwargs["actor"].type == "admin_token"


@pytest.mark.asyncio
async def test_model_settings_reset_is_idempotent_and_restores_yaml(admin_client):
    client, op_store, _ = admin_client
    _registry, _resolver, rows = await _install_model_settings_registry(
        client,
        op_store,
        models_config={
            "model-a": {
                "router": "routewise",
                "router_params": {"budget_alpha": 0.25},
            }
        },
    )
    headers = {"Authorization": "Bearer test-admin"}
    await client.patch(
        "/admin/routewise/model-settings/routewise_budget_alpha",
        params={"model_id": "model-a"},
        json={"value": 0.4},
        headers=headers,
    )

    first = await client.delete(
        "/admin/routewise/model-settings/routewise_budget_alpha",
        params={"model_id": "model-a"},
        headers=headers,
    )
    second = await client.delete(
        "/admin/routewise/model-settings/routewise_budget_alpha",
        params={"model_id": "model-a"},
        headers=headers,
    )

    for response in (first, second):
        assert response.status_code == 200
        assert response.json()["value"] == 0.25
        assert response.json()["default_value"] == 0.25
        assert response.json()["source"] == "model_config"
        assert response.json()["overridden"] is False
    assert model_routewise_setting_key("routewise_budget_alpha", "model-a") not in rows


@pytest.mark.asyncio
async def test_model_settings_patch_keeps_durable_value_when_live_apply_fails(
    admin_client, monkeypatch
):
    client, op_store, _ = admin_client
    registry, resolver, rows = await _install_model_settings_registry(
        client,
        op_store,
        models_config={
            "model-a": {
                "router": "routewise",
                "router_params": {"budget_alpha": 0.2},
            }
        },
    )
    router = registry.get_router("model-a")
    assert isinstance(router, RouteWiseRouter)
    monkeypatch.setattr(
        RouteWiseRouter,
        "refresh_probe_task",
        AsyncMock(side_effect=RuntimeError("probe refresh failed")),
    )

    response = await client.patch(
        "/admin/routewise/model-settings/routewise_budget_alpha",
        params={"model_id": "model-a"},
        json={"value": 0.4},
        headers={"Authorization": "Bearer test-admin"},
    )

    assert response.status_code == 200
    assert response.json()["value"] == 0.4
    scoped_key = model_routewise_setting_key("routewise_budget_alpha", "model-a")
    assert rows[scoped_key]["value"] == "0.4"
    resolved = await resolver.get_resolved("model-a", "routewise_budget_alpha")
    assert resolved.value == 0.4
    assert resolved.source == "runtime_override"
    services = client._transport.app.state.services
    bundle_a = services.live_routing_table.resolve("model-a")
    assert bundle_a is not None
    live_router = bundle_a.router
    assert isinstance(live_router, RouteWiseRouter)
    assert live_router.config.budget_alpha == 0.4


@pytest.mark.asyncio
async def test_model_settings_reset_keeps_durable_delete_when_live_apply_fails(
    admin_client, monkeypatch
):
    client, op_store, _ = admin_client
    registry, resolver, rows = await _install_model_settings_registry(
        client,
        op_store,
        models_config={
            "model-a": {
                "router": "routewise",
                "router_params": {"budget_alpha": 0.2},
            }
        },
    )
    router = registry.get_router("model-a")
    assert isinstance(router, RouteWiseRouter)
    headers = {"Authorization": "Bearer test-admin"}
    response = await client.patch(
        "/admin/routewise/model-settings/routewise_budget_alpha",
        params={"model_id": "model-a"},
        json={"value": 0.4},
        headers=headers,
    )
    assert response.status_code == 200
    monkeypatch.setattr(
        RouteWiseRouter,
        "refresh_probe_task",
        AsyncMock(side_effect=RuntimeError("probe refresh failed")),
    )

    reset = await client.delete(
        "/admin/routewise/model-settings/routewise_budget_alpha",
        params={"model_id": "model-a"},
        headers=headers,
    )

    assert reset.status_code == 200
    assert reset.json()["value"] == 0.2
    scoped_key = model_routewise_setting_key("routewise_budget_alpha", "model-a")
    assert scoped_key not in rows
    resolved = await resolver.get_resolved("model-a", "routewise_budget_alpha")
    assert resolved.value == 0.2
    assert resolved.source == "model_config"
    live_router = registry.get_router("model-a")
    assert isinstance(live_router, RouteWiseRouter)
    assert live_router.config.budget_alpha == 0.2


@pytest.mark.asyncio
async def test_model_settings_audit_failure_does_not_reject_committed_update(admin_client):
    client, op_store, audit = admin_client
    _registry, _resolver, rows = await _install_model_settings_registry(
        client,
        op_store,
        models_config={"model-a": {"router": "routewise"}},
    )
    audit.side_effect = RuntimeError("audit unavailable")

    response = await client.patch(
        "/admin/routewise/model-settings/routewise_budget_alpha",
        params={"model_id": "model-a"},
        json={"value": 0.4},
        headers={"Authorization": "Bearer test-admin"},
    )

    assert response.status_code == 200
    assert response.json()["value"] == 0.4
    assert rows[model_routewise_setting_key("routewise_budget_alpha", "model-a")]["value"] == "0.4"


@pytest.mark.asyncio
async def test_model_settings_accept_known_fixed_model_without_building_router(admin_client):
    client, op_store, _ = admin_client
    registry, _resolver, rows = await _install_model_settings_registry(
        client,
        op_store,
        models_config={"fixed-model": {"router": "fixed"}},
    )

    response = await client.patch(
        "/admin/routewise/model-settings/routewise_budget_alpha",
        params={"model_id": "fixed-model"},
        json={"value": 0.35},
        headers={"Authorization": "Bearer test-admin"},
    )

    assert response.status_code == 200
    assert registry.registered_models() == {}
    assert (
        rows[model_routewise_setting_key("routewise_budget_alpha", "fixed-model")]["value"]
        == "0.35"
    )


@pytest.mark.asyncio
async def test_unknown_model_settings_request_does_not_build_ghost_router(admin_client):
    client, op_store, _ = admin_client
    registry, _resolver, rows = await _install_model_settings_registry(
        client,
        op_store,
        models_config={"known-model": {"router": "fixed"}},
    )

    response = await client.patch(
        "/admin/routewise/model-settings/routewise_budget_alpha",
        params={"model_id": "ghost/model"},
        json={"value": 0.35},
        headers={"Authorization": "Bearer test-admin"},
    )

    assert response.status_code == 404
    assert registry.registered_models() == {}
    assert rows == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
async def test_model_setting_write_returns_404_if_runtime_model_is_deleted_while_waiting(
    admin_client,
    monkeypatch,
    method,
):
    client, op_store, _ = admin_client
    registry, _resolver, _rows = await _install_model_settings_registry(
        client,
        op_store,
        models_config={"runtime-model": {"router": "fixed"}},
    )
    services = client._transport.app.state.services
    transition_lock = services.model_router_transition_locks.setdefault(
        "runtime-model",
        asyncio.Lock(),
    )
    await transition_lock.acquire()

    first_validation = asyncio.Event()
    validation_calls = 0
    original_validate = routewise_admin._canonical_model_id_or_404

    def track_validation(resolver, model_id):
        nonlocal validation_calls
        try:
            result = original_validate(resolver, model_id)
        finally:
            validation_calls += 1
        if validation_calls == 1:
            first_validation.set()
        return result

    monkeypatch.setattr(routewise_admin, "_canonical_model_id_or_404", track_validation)
    kwargs = {
        "params": {"model_id": "runtime-model"},
        "headers": {"Authorization": "Bearer test-admin"},
    }
    if method == "PATCH":
        kwargs["json"] = {"value": 0.4}
    request = asyncio.create_task(
        client.request(
            method,
            "/admin/routewise/model-settings/routewise_budget_alpha",
            **kwargs,
        )
    )
    await first_validation.wait()

    # Model teardown owns the same lock and removes registry existence before
    # releasing it to the queued settings request.
    registry._configs.pop("runtime-model")
    services.router.routes.pop("runtime-model", None)
    transition_lock.release()
    response = await request

    assert response.status_code == 404
    assert response.json()["detail"] == "unknown model: runtime-model"
    assert validation_calls == 2
    op_store.set_setting.assert_not_awaited()
    op_store.delete_setting.assert_not_awaited()


@pytest.mark.asyncio
async def test_global_patch_is_successful_when_immediate_live_apply_fails(
    admin_client,
    monkeypatch,
):
    client, op_store, _ = admin_client
    refresh = AsyncMock(side_effect=RuntimeError("transient apply failure"))
    monkeypatch.setattr(routewise_admin, "_refresh_live_routewise_routers", refresh)

    response = await client.patch(
        "/admin/routewise/settings/routewise_budget_alpha",
        json={"value": 0.4},
        headers={"Authorization": "Bearer test-admin"},
    )

    assert response.status_code == 200
    op_store.set_setting.assert_awaited_once_with(
        "routewise_budget_alpha",
        "0.4",
        "float",
        "admin-token",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", ["routewise", "nimbus"])
async def test_patch_routewise_setting_refreshes_live_routewise_router(admin_client, strategy):
    client, op_store, _ = admin_client
    op_store.get_setting = AsyncMock(
        side_effect=lambda key: {
            "routewise_budget_alpha": {"value": "0.25", "value_type": "float"},
            "routewise_latency_slo_sec": {"value": "1.5", "value_type": "float"},
        }.get(key)
    )
    op_store.set_setting = AsyncMock()
    op_store.list_settings = AsyncMock(
        return_value=[
            {
                "key": "routewise_budget_alpha",
                "value": "0.25",
                "value_type": "float",
            },
            {
                "key": "routewise_latency_slo_sec",
                "value": "1.5",
                "value_type": "float",
            },
        ]
    )

    runtime_settings = client._transport.app.state.services.runtime_settings
    cached_at = time.monotonic()
    runtime_settings._cache.update(
        {
            "routewise_budget_alpha": (cached_at, 0.75),
            "routewise_latency_slo_sec": (cached_at, 1.5),
        }
    )

    services = client._transport.app.state.services
    shared_router = FixedRouter()
    cloud = _compat_adapter(
        model_id="test-model",
        provider="openrouter",
        endpoint_id="test-model:openrouter-api",
        base_url="https://openrouter.ai/api/v1",
        provider_model_id="test-model",
    )
    if strategy == "nimbus":
        engine = _compat_adapter(
            model_id="test-model",
            provider="chutes",
            endpoint_id="test-model:engine",
            base_url="https://engine.example/v1",
            provider_model_id="test-model",
        )
        engine.config.admission = "nimbus"
        engine.config.admission_lease_socket = "/run/nimbus/leases.sock"
        engine.config.deployment_type = "self_hosted"
        shared_router.register_route("test-model", [(engine, 1.0), (cloud, 1.0)])
        params = {
            "cloud_ttft": {"fixed_ms": 100, "per_input_token_ms": 0.1},
            "routewise": {},
        }
    else:
        shared_router.register_route("test-model", [(cloud, 1.0)])
        params = {}
    registry = ModelRouterRegistry(
        models_config={"test-model": {"router": strategy, "router_params": params}},
        shared_fixed_router=shared_router,
    )
    services.router = shared_router
    services.model_router_registry = registry
    services.routing_reconciler._catalog_seeds.clear()
    services.routing_reconciler._seeded = False
    services.routing_reconciler.seed_from_services()
    registry.get_router("test-model")

    response = await client.patch(
        "/admin/routewise/settings/routewise_latency_slo_sec",
        json={"value": 1.5},
        headers={"Authorization": "Bearer test-admin"},
    )

    assert response.status_code == 200
    bundle = services.live_routing_table.resolve("test-model")
    assert bundle is not None
    owner = bundle.router
    live_rw = owner.cloud_routewise_router if strategy == "nimbus" else owner
    assert isinstance(live_rw, RouteWiseRouter)
    assert live_rw.config.budget_alpha == 0.25
    assert live_rw.config.latency_slo_sec == 1.5
    services.live_routing_table.retire_idle_routers_for_shutdown(
        extra_routers=services.managed_routers
    )
    await services.live_routing_table.await_drain_tasks()


@pytest.mark.asyncio
async def test_global_patch_does_not_build_or_override_uncached_yaml_model(admin_client):
    client, op_store, _ = admin_client
    op_store.get_setting = AsyncMock(
        side_effect=lambda key: {
            "routewise_budget_alpha": {"value": "0.25", "value_type": "float"},
            "routewise_latency_slo_sec": {"value": "1.5", "value_type": "float"},
        }.get(key)
    )
    op_store.set_setting = AsyncMock()
    op_store.list_settings = AsyncMock(
        return_value=[
            {
                "key": "routewise_budget_alpha",
                "value": "0.25",
                "value_type": "float",
            },
            {
                "key": "routewise_latency_slo_sec",
                "value": "1.5",
                "value_type": "float",
            },
        ]
    )

    runtime_settings = client._transport.app.state.services.runtime_settings
    runtime_settings._cache.update(
        {
            "routewise_budget_alpha": (time.monotonic(), 0.9),
            "routewise_latency_slo_sec": (time.monotonic(), 9.9),
        }
    )

    registry = ModelRouterRegistry(
        models_config={
            "uncached-model": {
                "router": "routewise",
                "router_params": {"budget_alpha": 0.5},
            }
        },
        shared_fixed_router=FixedRouter(),
    )
    client._transport.app.state.services.model_router_registry = registry

    response = await client.patch(
        "/admin/routewise/settings/routewise_budget_alpha",
        json={"value": 0.25},
        headers={"Authorization": "Bearer test-admin"},
    )

    assert response.status_code == 200
    assert registry.registered_models() == {}
    uncached_router = registry.get_router("uncached-model")
    assert isinstance(uncached_router, RouteWiseRouter)
    assert uncached_router.config.budget_alpha == 0.5
    assert uncached_router.config.latency_slo_sec == 3.0


@pytest.mark.asyncio
async def test_routewise_patch_refreshes_canonical_and_alias_cache_once(admin_client):
    client, op_store, _ = admin_client
    op_store.get_setting = AsyncMock(
        side_effect=lambda key: {
            "routewise_budget_alpha": {"value": "0.25", "value_type": "float"},
            "routewise_latency_slo_sec": {"value": "1.5", "value_type": "float"},
        }.get(key)
    )
    op_store.set_setting = AsyncMock()
    op_store.list_settings = AsyncMock(
        return_value=[
            {
                "key": "routewise_budget_alpha",
                "value": "0.25",
                "value_type": "float",
            },
            {
                "key": "routewise_latency_slo_sec",
                "value": "1.5",
                "value_type": "float",
            },
        ]
    )

    runtime_settings = client._transport.app.state.services.runtime_settings
    runtime_settings._cache.update(
        {
            "routewise_budget_alpha": (time.monotonic(), 0.9),
            "routewise_latency_slo_sec": (time.monotonic(), 9.9),
        }
    )

    services = client._transport.app.state.services
    shared_router = FixedRouter()
    cloud = _compat_adapter(
        model_id="test-model",
        provider="openrouter",
        endpoint_id="test-model:openrouter-api",
        base_url="https://openrouter.ai/api/v1",
        provider_model_id="test-model",
    )
    shared_router.register_route("test-model", [(cloud, 1.0)], aliases=["test-alias"])
    registry = ModelRouterRegistry(
        models_config={"test-model": {"router": "routewise"}},
        alias_to_model={"test-alias": "test-model"},
        shared_fixed_router=shared_router,
    )
    services.router = shared_router
    services.model_router_registry = registry
    services.routing_reconciler._catalog_seeds.clear()
    services.routing_reconciler._seeded = False
    services.routing_reconciler.seed_from_services()
    registry.get_router("test-model")
    registry.get_router("test-alias")
    reconcile_spy = AsyncMock(wraps=services.routing_reconciler.reconcile_after_committed_write)
    services.routing_reconciler.reconcile_after_committed_write = reconcile_spy

    response = await client.patch(
        "/admin/routewise/settings/routewise_latency_slo_sec",
        json={"value": 1.5},
        headers={"Authorization": "Bearer test-admin"},
    )

    assert response.status_code == 200
    bundle = services.live_routing_table.resolve("test-model")
    assert bundle is not None
    assert services.live_routing_table.resolve("test-alias") is bundle
    live_router = bundle.router
    assert isinstance(live_router, RouteWiseRouter)
    assert live_router.config.budget_alpha == 0.25
    assert live_router.config.latency_slo_sec == 1.5
    reconcile_spy.assert_awaited_once()
    services.live_routing_table.retire_idle_routers_for_shutdown(
        extra_routers=services.managed_routers
    )
    await services.live_routing_table.await_drain_tasks()


def test_routewise_router_collection_rejects_invalid_runtime_override():
    """Runtime-created models must satisfy the same concrete type invariant."""
    same_named_router = type("RouteWiseRouter", (), {})()
    registry = ModelRouterRegistry(models_config={})
    registry._router_overrides["runtime-model"] = "routewise"
    registry._cache["runtime-model"] = same_named_router
    services = AppServices(router=MagicMock(), model_router_registry=registry)

    with pytest.raises(
        TypeError,
        match="routewise strategy returned RouteWiseRouter for model 'runtime-model'",
    ):
        routewise_admin._routewise_routers(services, None)


@pytest.mark.asyncio
async def test_the_removed_latency_min_samples_is_no_routewise_setting(admin_client):
    # Provider selection never read it, so it is gone; a models.yaml that still
    # names it keeps loading, and the key is dropped.
    client, op_store, _ = admin_client
    registry, _resolver, rows = await _install_model_settings_registry(
        client,
        op_store,
        models_config={
            "model-a": {"router": "routewise", "router_params": {"latency_min_samples": 4}}
        },
    )
    headers = {"Authorization": "Bearer test-admin"}
    key = "routewise_latency_min_samples"

    assert isinstance(registry.get_router("model-a"), RouteWiseRouter)
    listed = await client.get(
        "/admin/routewise/model-settings", params={"model_id": "model-a"}, headers=headers
    )
    assert listed.status_code == 200
    assert key not in {item["key"] for item in listed.json()["settings"]}
    responses = [
        await client.patch(f"/admin/routewise/settings/{key}", json={"value": 12}, headers=headers),
        await client.patch(
            f"/admin/routewise/model-settings/{key}",
            params={"model_id": "model-a"},
            json={"value": 12},
            headers=headers,
        ),
        await client.delete(
            f"/admin/routewise/model-settings/{key}",
            params={"model_id": "model-a"},
            headers=headers,
        ),
    ]
    assert [response.status_code for response in responses] == [404, 404, 404]
    assert rows == {}


@pytest.mark.asyncio
async def test_list_routewise_probe_samples(admin_client):
    client, op_store, _ = admin_client
    op_store.list_routewise_probe_samples = AsyncMock(
        return_value=[
            {
                "model_id": "test-model",
                "endpoint_id": "test-model:api",
                "ttft_ms": 123.4,
                "ok": True,
                "error": None,
                "checked_at": "2026-06-22T00:00:00Z",
            }
        ]
    )

    response = await client.get(
        "/admin/routewise/probes?model_id=test-model",
        headers={"Authorization": "Bearer test-admin"},
    )

    assert response.status_code == 200
    assert response.json()["samples"][0]["endpoint_id"] == "test-model:api"
    op_store.list_routewise_probe_samples.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", ["routewise", "nimbus"])
async def test_run_routewise_probe_calls_live_router(admin_client, strategy):
    client, op_store, audit = admin_client
    route_table = MagicMock()
    route_table.iter_effective_routes.return_value = ()
    route_table.canonical_id.side_effect = lambda model_id: {"test-alias": "test-model"}.get(
        model_id, model_id
    )
    router = RouteWiseRouter(route_table=route_table, config=RouteWiseConfig())
    router.attach_operational_store = MagicMock(wraps=router.attach_operational_store)
    router.canonical_model_id = MagicMock(wraps=router.canonical_model_id)
    router.run_probe_once = AsyncMock(
        return_value=[
            RouteWiseProbeResult(
                model_id="test-model",
                endpoint_id="test-model:api",
                ok=True,
                ttft_ms=42.0,
            )
        ]
    )
    params = {"routewise": {}} if strategy == "nimbus" else {}
    registry = ModelRouterRegistry(
        models_config={"test-model": {"router": strategy, "router_params": params}},
        alias_to_model={"test-alias": "test-model"},
    )
    registry._cache["test-model"] = (
        SimpleNamespace(cloud_routewise_router=router) if strategy == "nimbus" else router
    )
    client._transport.app.state.services.model_router_registry = registry

    response = await client.post(
        "/admin/routewise/probes/run",
        json={"model_id": "test-alias", "endpoint_id": "test-model:api", "idle_only": False},
        headers={"Authorization": "Bearer test-admin"},
    )

    assert response.status_code == 200
    assert response.json()["results"][0]["ttft_ms"] == 42.0
    router.attach_operational_store.assert_called_once_with(op_store)
    router.canonical_model_id.assert_called_once_with("test-alias")
    router.run_probe_once.assert_awaited_once_with(
        model_id="test-model",
        endpoint_id="test-model:api",
        idle_only=False,
    )
    audit.assert_awaited_once()
    recorded = audit.await_args.kwargs
    assert recorded["target"] == AuditTarget.model("test-model")
    assert recorded.get("target_user_id") is None
    assert recorded["details"]["model_id"] == "test-alias"


@pytest.mark.asyncio
async def test_routewise_probes_skip_nimbus_with_fixed_remote(admin_client):
    client, _, audit = admin_client
    table = FixedRouter()
    engine, cloud = [
        _compat_adapter(
            model_id="m",
            provider=name,
            endpoint_id=name,
            base_url=f"https://{name}.example/v1",
            provider_model_id="m",
        )
        for name in ("engine", "cloud")
    ]
    engine.config.admission = "nimbus"
    engine.config.admission_lease_socket = "/run/nimbus/leases.sock"
    engine.config.deployment_type = "self_hosted"
    table.register_route("m", [(engine, 1.0), (cloud, 1.0)])
    registry = ModelRouterRegistry(
        models_config={
            "m": {
                "router": "nimbus",
                "router_params": {"cloud_ttft": {"fixed_ms": 100, "per_input_token_ms": 0}},
            },
            "other": {"router": "routewise"},
        },
        shared_fixed_router=table,
    )
    client._transport.app.state.services.model_router_registry = registry
    other = registry.get_router("other")
    other.run_probe_once = AsyncMock(return_value=[])
    url = "/admin/routewise/probes/run"
    headers = {"Authorization": "Bearer test-admin"}

    scoped = await client.post(url, json={"model_id": "m"}, headers=headers)
    assert scoped.status_code == 404
    assert scoped.json()["detail"] == "No RouteWise router found"
    assert registry.get_router("m").cloud_routewise_router is None
    other.run_probe_once.assert_not_awaited()
    audit.assert_not_awaited()

    all_models = await client.post(url, json={}, headers=headers)
    assert all_models.status_code == 200
    other.run_probe_once.assert_awaited_once()
    audit.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_routewise_probe_does_not_silently_skip_required_public_method(admin_client):
    client, _op_store, _ = admin_client
    router = RouteWiseRouter(config=RouteWiseConfig())
    router.attach_operational_store = None
    router.run_probe_once = AsyncMock(return_value=[])
    registry = ModelRouterRegistry(models_config={"test-model": {"router": "routewise"}})
    registry._cache["test-model"] = router
    client._transport.app.state.services.model_router_registry = registry

    with pytest.raises(TypeError, match="not callable"):
        await client.post(
            "/admin/routewise/probes/run",
            json={"model_id": "test-model", "idle_only": False},
            headers={"Authorization": "Bearer test-admin"},
        )

    router.run_probe_once.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "value", "status", "detail"),
    [
        # Quota limits are route-level config now, not an admin runtime setting.
        pytest.param(
            "routewise_daily_quota", 5000, 404, "Unknown setting", id="retired-daily-quota"
        ),
        pytest.param(
            "routewise_latency_slo_sec", 0.05, 400, "below min", id="latency-slo-below-min"
        ),
        pytest.param("routewise_budget_alpha", 1.5, 400, "above max", id="budget-alpha-above-max"),
        pytest.param(
            "routewise_latency_slo_sec",
            True,
            400,
            "expects a numeric value",
            id="boolean-for-float",
        ),
    ],
)
async def test_patch_routewise_setting_refuses_a_bad_key_or_value(
    admin_client, key, value, status, detail
):
    client, op_store, _ = admin_client
    op_store.get_setting = AsyncMock(return_value=None)

    response = await client.patch(
        f"/admin/routewise/settings/{key}",
        json={"value": value},
        headers={"Authorization": "Bearer test-admin"},
    )

    assert response.status_code == status
    assert detail in response.json()["detail"]


@pytest.mark.asyncio
async def test_patch_routewise_setting_rejects_non_finite_float_before_persisting(
    admin_client,
):
    client, op_store, _ = admin_client

    response = await client.patch(
        "/admin/routewise/settings/routewise_latency_slo_sec",
        content='{"value": NaN}',
        headers={
            "Authorization": "Bearer test-admin",
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 400
    assert "finite numeric value" in response.json()["detail"]
    op_store.set_setting.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ROUTEWISE_SETTING_KEYS)
async def test_generic_admin_settings_rejects_routewise_keys(admin_client, key):
    client, _, _ = admin_client

    response = await client.patch(
        f"/admin/settings/{key}",
        json={"value": 0.5},
        headers={"Authorization": "Bearer test-admin"},
    )

    assert response.status_code == 404
