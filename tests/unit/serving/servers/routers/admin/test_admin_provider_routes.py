"""Tests for admin provider route override endpoints."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import socket
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from fastapi import HTTPException, Request
from llm_nimbus.manager.contract import lease_path

from routing.model_router_registry import ModelRouterRegistry
from routing.routers import FixedRouter
from routing.routewise.envelope import EnvelopeNotCalibratedError
from routing.routewise.router import RouteWiseRouter
from serving.adapters import ModelConfig, OpenAICompatAdapter, dynamic_keys, provider_registry
from serving.adapters.key_pool import KeyPoolExhausted
from serving.adapters.provider_registry import RuntimeProviderDefinition
from serving.admin.admin_activity_monitor import dangerous_description
from serving.audit import AuditActor, AuditTarget
from serving.config import app_config
from serving.config.batch_routes import BatchRouteResolver
from serving.config.model_visibility import ModelVisibilityResolver
from serving.config.route_states import RouteState, RouteStateResolver
from serving.config.routewise_model_settings import model_routewise_setting_keys
from serving.config.settings import get_settings
from serving.exceptions import TwoFactorRequiredError
from serving.model_effort_capabilities import model_effort_domain
from serving.pricing import PricingSchedule, effective_pricing
from serving.reserved_models import ENV_RESERVED_MODELS
from serving.routing_runtime.errors import RoutingConflictError, RoutingValidationError
from serving.routing_runtime.specs import _openrouter_endpoints_url as openrouter_endpoints_url
from serving.servers.deps import AppServices, verify_admin_access
from serving.servers.middleware.exception_handler import install_exception_handlers
from serving.servers.registry import (
    HIDES_REASONING_NEEDS_STREAM_USAGE,
    _make_adapter,
    _make_provider_id,
)
from serving.servers.routers.admin import provider_routes, reauthentication
from serving.storage.base import ProviderDefinitionRow, ProviderKeyRow
from serving.utils import password as password_utils
from serving.utils.login_rate_limit import reset_login_rate_limit_state
from tests.fixtures.admin_routes import (
    AUTH,
    OPENROUTER_ENDPOINT_PAYLOAD,
    _compat_adapter,
    _openrouter_deepinfra_adapter,
    _register_on_demand_only_route,
)
from tests.fixtures.app_config_store import RoutingConfigStore, row as config_row
from tests.fixtures.model_catalog import register_models_text


def test_extensions_can_register_replace_and_remove_provider_targets(monkeypatch):
    targets = provider_routes.PROVIDER_TARGETS
    target = provider_routes.ProviderTarget(
        provider="extension",
        label="Extension",
        kind="openai_compat",
        key_provider="extension",
        default_base_url="https://extension.example/v1",
    )
    monkeypatch.setitem(targets, "extension", target)
    assert targets["extension"] == target
    assert dict(targets)["extension"] == target
    replacement = provider_routes.replace(target, label="Updated")
    targets.update({"extension": replacement})
    assert targets["extension"] == replacement
    del targets["extension"]
    assert "extension" not in targets


NOW = datetime(2026, 6, 16, tzinfo=UTC)
# Inside the scheduled peak window, after its activation timestamp.
_PEAK_INSTANT = datetime(2026, 8, 17, 2, 0, tzinfo=UTC)
RUNTIME_PRICING = {
    "prompt": "0.14",
    "completion": "0.28",
    "input_cache_reads": "0.0028",
    "input_cache_writes": "0",
}
RUNTIME_CAPABILITIES = {
    "context_length": 131072,
    "max_output_length": 65536,
    "input_modalities": ["text", "image"],
    "supports_tools": True,
}


def _served(capabilities: dict) -> dict:
    """``capabilities`` as a route row reports them: with its effort map, ``None`` if unset."""
    return {"reasoning_effort_map": None, **capabilities}


def _live_table(target):
    services = getattr(getattr(target, "app", None), "state", None)
    if services is not None and getattr(services, "services", None) is not None:
        return services.services.live_routing_table
    if getattr(target, "live_routing_table", None) is not None:
        return target.live_routing_table
    return getattr(target, "_test_live_table", None)


def _live_bundle(target, model_id: str = "minimax-fast"):
    table = _live_table(target)
    return table.resolve(model_id) if table is not None else None


def _live_route(target, model_id: str = "minimax-fast"):
    table = _live_table(target)
    if table is not None:
        bundle = table.resolve(model_id)
        if bundle is not None and bundle.route is not None:
            return bundle.route
        if table.has_published_history or table.is_model_retired(model_id):
            raise KeyError(model_id)
    routes = getattr(target, "routes", None)
    if routes is not None and model_id in routes:
        return routes[model_id]
    raise KeyError(model_id)


def _live_router(target, model_id: str = "minimax-fast"):
    bundle = _live_bundle(target, model_id)
    return bundle.router if bundle is not None else None


def _live_strategy(target, model_id: str = "minimax-fast"):
    bundle = _live_bundle(target, model_id)
    return bundle.strategy if bundle is not None else None


def _has_live_model(target, model_id: str) -> bool:
    table = _live_table(target)
    if table is not None and (table.has_published_history or table.is_model_retired(model_id)):
        return table.resolve(model_id) is not None
    routes = getattr(target, "routes", None)
    return model_id in routes if routes is not None else False


OPENROUTER_DEEPINFRA_PRICING = {
    "prompt": "0.15",
    "completion": "1.15",
    "image": "0",
    "request": "0",
    "input_cache_reads": "0.03",
    "input_cache_writes": "0",
}
OPENROUTER_PARASAIL_PRICING = {
    "prompt": "0.3",
    "completion": "1.2",
    "image": "0",
    "request": "0",
    "input_cache_reads": "0.03",
    "input_cache_writes": "0",
}
OPENROUTER_MINIMAX_PRICING = {
    "prompt": "0.3",
    "completion": "1.2",
    "image": "0",
    "request": "0",
    "input_cache_reads": "0.03",
    "input_cache_writes": "0",
}
OPENROUTER_HIGHSPEED_PRICING = {
    "prompt": "0.6",
    "completion": "2.4",
    "image": "0",
    "request": "0",
    "input_cache_reads": "0.06",
    "input_cache_writes": "0",
}


class _ManagedTestRouter:
    def __init__(self, events: list[str] | None = None, name: str = "router") -> None:
        self.started = 0
        self.stopped = 0
        self.events = events
        self.name = name

    async def start(self) -> None:
        self.started += 1
        if self.events is not None:
            self.events.append(f"{self.name}.start")

    async def stop(self) -> None:
        self.stopped += 1
        if self.events is not None:
            self.events.append(f"{self.name}.stop")


class _FailingManagedTestRouter(_ManagedTestRouter):
    async def start(self) -> None:
        await super().start()
        raise EnvelopeNotCalibratedError("envelope not calibrated")


class _UnstoppableFailingManagedTestRouter(_FailingManagedTestRouter):
    async def stop(self) -> None:
        await super().stop()
        raise RuntimeError("stop failed")


class _HangingManagedTestRouter(_ManagedTestRouter):
    async def stop(self) -> None:
        self.stopped += 1
        await asyncio.Event().wait()


class _StagingConfigStore(RoutingConfigStore):
    """Commits the writes named *staged* only with their transaction; those named *failing* raise."""

    def __init__(self, op_store, rows=(), *, staged: str, failing: str, error: Exception) -> None:
        super().__init__(op_store, rows)
        self.committed: list[tuple[Any, ...]] = []
        self.rolled_back = False
        self._staged = staged
        self._failing = failing
        self._error = error

    @contextlib.asynccontextmanager
    async def transaction(self):
        op_store = self.operational
        pending: list[tuple[Any, ...]] = []

        async def stage(*args, **kwargs):
            pending.append(args)
            return await getattr(op_store, self._staged)(*args, **kwargs)

        class _TxBoundStore:
            def __getattr__(self, name: str):
                return getattr(op_store, name)

        bound = _TxBoundStore()
        setattr(bound, self._staged, stage)
        setattr(bound, self._failing, AsyncMock(side_effect=self._error))
        op_store.on_connection.side_effect = lambda _conn: bound
        try:
            async with super().transaction() as tx:
                yield tx
        except BaseException:
            self.rolled_back = True
            raise
        self.committed.extend(pending)


def _resync_catalog_seeds(services: AppServices) -> None:
    """Re-seed RoutingReconciler after a test mutates in-memory catalog routes directly."""
    services.routing_reconciler._catalog_seeds.clear()
    services.live_routing_table._bundles.clear()
    services.routing_reconciler.seed_from_services()


async def _reconcile_cold_start(services: AppServices, op_store: Any) -> None:
    """Run unified cold-start reconciliation across all models."""
    await services.routing_reconciler.reconcile_all(op_store=op_store, is_cold_start=True)


async def _reconcile_stored_model(
    services: AppServices,
    op_store: Any,
    model_id: str,
    *,
    candidates: list[dict[str, Any]] | None = None,
    configs: list[dict[str, Any]] | None = None,
    strategy: str | None = None,
    required_role: str | None = None,
) -> None:
    """Populate *op_store* for *model_id* and reconcile through the unified runtime."""
    if candidates is not None:
        op_store.list_provider_route_candidates_for_model.return_value = list(candidates)
        op_store.list_all_provider_route_candidates.return_value = list(candidates)
    if configs is not None:
        op_store.list_provider_route_configs_for_model.return_value = list(configs)
        op_store.list_all_provider_route_configs.return_value = list(configs)
    if strategy is not None or required_role is not None:
        existing = [
            row
            for row in (op_store.list_settings.return_value or [])
            if row.get("key")
            not in {
                f"model_router_strategy:{model_id}",
                f"model_required_role:{model_id}",
            }
        ]
        if strategy is not None:
            existing.append({"key": f"model_router_strategy:{model_id}", "value": strategy})
        if required_role is not None:
            existing.append({"key": f"model_required_role:{model_id}", "value": required_role})
        op_store.list_settings.return_value = existing
    await services.routing_reconciler.reconcile_model(model_id, op_store=op_store)


def _real_registry(route_executor: FixedRouter) -> ModelRouterRegistry:
    """Return a real ModelRouterRegistry matching admin_client's default model setup."""
    return ModelRouterRegistry(
        models_config={"minimax-fast": {"router": "routewise"}},
        default_router_name="routewise",
        shared_fixed_router=route_executor,
    )


def _fail_next_publish(
    services: AppServices,
    exc: Exception | None = None,
) -> list[int]:
    """Fail the next LiveRoutingTable.publish once, then restore normal publication."""
    err = exc if exc is not None else RuntimeError("rebuild failed")
    table = services.live_routing_table
    orig = table.publish
    calls: list[int] = []

    def flaky_publish(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            table.publish = orig
            raise err
        return orig(*args, **kwargs)

    table.publish = flaky_publish
    return calls


def _register_nimbus_model(client, route_table, **router_params):
    services = client.app.state.services
    model_id = "catalog/demo"
    engine, cloud = [
        _compat_adapter(
            model_id=model_id,
            provider="chutes",
            endpoint_id=name,
            base_url=f"https://{name}.example/v1",
            provider_model_id="demo",
        )
        for name in ("engine", "cloud")
    ]
    engine.config.admission = "nimbus"
    engine.config.admission_lease_socket = "/run/nimbus/leases.sock"
    engine.config.deployment_type = "self_hosted"
    route_table.register_route(model_id, [(engine, 1.0), (cloud, 1.0)])
    registry = ModelRouterRegistry(
        models_config={
            model_id: {
                "router": "nimbus",
                "router_params": {
                    "cloud_ttft": {"fixed_ms": 100, "per_input_token_ms": 0.1},
                    **router_params,
                },
            },
        },
        shared_fixed_router=route_table,
    )
    services.model_router_registry = registry
    services.managed_routers.clear()
    _resync_catalog_seeds(services)
    return model_id


def _resource_candidate(route_type, provider):
    return {
        "capabilities": RUNTIME_CAPABILITIES,
        "route_type": route_type,
        f"{route_type}_limit": 10,
        "upstream_provider": provider,
        "base_url": provider_routes._target_for_provider(provider).default_base_url,
        "provider_model_id": "demo",
    }


@pytest.mark.parametrize(
    ("route_type", "provider"), [("quota", "chutes"), ("concurrency", "featherless")]
)
async def test_nimbus_fixed_remote_rejects_resource_candidates(admin_client, route_type, provider):
    client, op_store, route_table, _, verify = admin_client
    services = client.app.state.services
    model_id = _register_nimbus_model(client, route_table)
    await services.routing_reconciler.reconcile_model(model_id, op_store=op_store)
    owner = _live_router(services, model_id)
    try:
        assert owner.cloud_routewise_router is None
        assert await owner.start() is False
        listed = (
            await client.get(f"/admin/routing/provider-routes/{model_id}", headers=AUTH)
        ).json()
        assert listed["strategy"] == "nimbus"
        assert listed["remote_strategy"] == "fixed"
        assert [row["remote_strategy"] for row in listed["routes"]] == ["fixed", "fixed"]
        rejected = await client.post(
            f"/admin/routing/provider-route-candidates/{model_id}",
            headers=AUTH,
            json=_resource_candidate(route_type, provider),
        )
        assert rejected.status_code == 422
        assert rejected.json()["detail"] == (
            f"{route_type} routes on a nimbus model require RouteWise on its remote pool "
            "(router_params.routewise)"
        )
        assert _live_router(services, model_id) is owner
        assert not services.live_routing_table.is_router_retired(owner)
        verify.assert_not_awaited()
        op_store.upsert_provider_route_candidate.assert_not_awaited()
    finally:
        await owner.stop()


async def test_cannot_switch_back_to_nimbus_fixed_remote_with_concurrency(
    admin_client, monkeypatch
):
    client, op_store, route_table, _, _ = admin_client
    model_id = _register_nimbus_model(client, route_table)
    url = f"/admin/routing/provider-route-strategies/{model_id}"
    switched = await client.patch(url, json={"strategy": "routewise"}, headers=AUTH)
    assert switched.status_code == 200, switched.text
    assert switched.json()["remote_strategy"] is None
    owner = _live_router(client, model_id)
    try:
        monkeypatch.setenv("FEATHERLESS_API_KEY", "example-key")
        added = await client.post(
            f"/admin/routing/provider-route-candidates/{model_id}",
            headers=AUTH,
            json=_resource_candidate("concurrency", "featherless"),
        )
        assert added.status_code == 200, added.text
        assert added.json()["remote_strategy"] is None
        owner = _live_router(client, model_id)
        rejected = await client.patch(url, json={"strategy": "nimbus"}, headers=AUTH)
        assert rejected.status_code == 422
        assert rejected.json()["detail"] == (
            "nimbus strategy without RouteWise cannot be used while model has concurrency routes"
        )
        assert _live_router(client, model_id) is owner
        op_store.delete_setting.assert_not_awaited()
    finally:
        services = client.app.state.services
        services.live_routing_table.retire_idle_routers_for_shutdown(
            extra_routers=services.managed_routers,
        )
        await services.live_routing_table.await_drain_tasks()


async def test_strategy_validation_error_is_reported_before_persistence(admin_client, monkeypatch):
    client, op_store, route_table, _, _ = admin_client
    model_id = _register_nimbus_model(client, route_table)
    monkeypatch.setattr(
        ModelRouterRegistry,
        "validate_router_strategy",
        MagicMock(side_effect=ValueError("missing llm-routewise")),
    )
    rejected = await client.patch(
        f"/admin/routing/provider-route-strategies/{model_id}",
        json={"strategy": "routewise"},
        headers=AUTH,
    )
    assert rejected.status_code == 422
    assert rejected.json()["detail"] == "missing llm-routewise"
    op_store.set_setting.assert_not_awaited()


async def test_reconcile_publishes_first_cloud_route_before_restoring_nimbus(
    admin_client, monkeypatch
):
    from routing.nimbus import NimbusRouter

    client, op_store, table, _, _ = admin_client
    services = client.app.state.services
    model_id = _register_nimbus_model(client, table, routewise={})
    await _reconcile_stored_model(services, op_store, model_id, strategy="fixed")
    table.register_route(model_id, table.routes[model_id].adapters[:1])
    _resync_catalog_seeds(services)
    await _reconcile_stored_model(services, op_store, model_id, strategy="fixed")
    assert _live_strategy(services, model_id) == "fixed"
    assert _live_route_ids(table, model_id) == ["engine"]

    monkeypatch.setenv("CHUTES_API_KEY", "example-key")
    cloud = {
        "model_id": model_id,
        "route_id": "new-cloud",
        "route_type": "on_demand",
        "provider": "chutes",
        "base_url": provider_routes._target_for_provider("chutes").default_base_url,
        "provider_model_id": "demo",
        "weight": 1.0,
    }
    try:
        await _reconcile_stored_model(
            services, op_store, model_id, candidates=[cloud], configs=[], strategy="nimbus"
        )
        assert _live_route_ids(table, model_id) == ["engine", "new-cloud"]
        owner = _live_router(services, model_id)
        assert isinstance(owner, NimbusRouter)
        assert owner.cloud_routewise_router is not None
    finally:
        services.live_routing_table.retire_idle_routers_for_shutdown(
            extra_routers=services.managed_routers,
        )
        await services.live_routing_table.await_drain_tasks()


@pytest.mark.parametrize("remote", ["fixed", "routewise"])
async def test_reconcile_publishes_resource_route_changes_before_switching_to_nimbus(
    admin_client, monkeypatch, remote
):
    client, op_store, table, _, _ = admin_client
    params = {"routewise": {}} if remote == "routewise" else {}
    model_id = _register_nimbus_model(client, table, **params)
    services = client.app.state.services
    monkeypatch.setenv("FEATHERLESS_API_KEY", "example-key")
    row = {
        "model_id": model_id,
        "route_id": "slots",
        "route_type": "concurrency",
        "provider": "featherless",
        "base_url": provider_routes._target_for_provider("featherless").default_base_url,
        "provider_model_id": "demo",
        "concurrency_limit": 2,
        "weight": 1.0,
    }
    # A Fixed override gives way to Nimbus + RouteWise, or a RouteWise
    # override with a concurrency route gives way to Nimbus + Fixed.
    if remote == "routewise":
        await _reconcile_stored_model(services, op_store, model_id, strategy="fixed")
        restored = [row]
    else:
        await _reconcile_stored_model(
            services, op_store, model_id, candidates=[row], strategy="routewise"
        )
        assert len(_live_route(services, model_id).adapters) == 3
        restored = []

    try:
        await _reconcile_stored_model(
            services, op_store, model_id, candidates=restored, configs=[], strategy="nimbus"
        )
        assert _live_strategy(services, model_id) == "nimbus"
        owner = _live_router(services, model_id)
        assert owner is not None
        assert len(_live_route(services, model_id).adapters) == 2 + len(restored)
        if remote == "routewise":
            assert owner.cloud_routewise_router.concurrency_pools
        else:
            assert owner.cloud_routewise_router is None
    finally:
        services.live_routing_table.retire_idle_routers_for_shutdown(
            extra_routers=services.managed_routers,
        )
        await services.live_routing_table.await_drain_tasks()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route_type", "provider"), [("quota", "chutes"), ("concurrency", "featherless")]
)
async def test_nimbus_cloud_resource_candidates(admin_client, monkeypatch, route_type, provider):
    client, op_store, route_table, _, _ = admin_client
    services = client.app.state.services
    model_id = _register_nimbus_model(client, route_table, routewise={})
    # A cloud route cloned from this engine cannot inherit its lease or JSON declaration.
    engine = route_table.routes[model_id].adapters[0][0]
    engine.config.admission_json_formats = True
    _resync_catalog_seeds(services)
    await services.routing_reconciler.reconcile_model(model_id, op_store=op_store)
    initial_owner = _live_router(services, model_id)
    initial_inner = initial_owner.cloud_routewise_router
    try:
        assert initial_inner is not None
        assert initial_inner._operational_store is op_store
        route_url = f"/admin/routing/provider-routes/{model_id}"
        before = (await client.get(route_url, headers=AUTH)).json()
        assert before["strategy"] == "nimbus"
        assert before["remote_strategy"] == "routewise"
        local_row, cloud_row = before["routes"]
        assert local_row["remote_strategy"] == cloud_row["remote_strategy"] == "routewise"
        assert (local_row["self_hosted"], local_row["admission"]) == (True, "nimbus")
        assert (cloud_row["self_hosted"], cloud_row["admission"]) == (False, None)

        monkeypatch.setenv(f"{provider.upper()}_API_KEY", "example-key")
        added = await client.post(
            f"/admin/routing/provider-route-candidates/{model_id}",
            headers=AUTH,
            json=_resource_candidate(route_type, provider),
        )
        assert added.status_code == 200, added.text
        row = added.json()
        assert row["admission"] is None
        assert row["remote_strategy"] == "routewise"
        added_config = next(
            adapter.config
            for adapter, _weight in _live_route(services, model_id).adapters
            if adapter.config.endpoint_id == row["endpoint_id"]
        )
        assert added_config.admission_json_formats is False
        assert added_config.admission_lease_socket is None
        assert row["route_type"] == route_type
        published_owner = _live_router(services, model_id)
        assert published_owner is not initial_owner
        assert services.live_routing_table.is_router_retired(initial_owner)
        inner = published_owner.cloud_routewise_router
        assert inner is not None
        assert inner._operational_store is op_store
        assert row["endpoint_id"] in {c.endpoint_id for c in inner.route_candidates[model_id]}
        if route_type == "quota":
            assert next(iter(inner.quota_pools.values())).consume()
            listed = (await client.get(route_url, headers=AUTH)).json()
            quota = next(r for r in listed["routes"] if r["route_type"] == "quota")
            assert quota["quota_remaining"] == 9
        else:
            assert row["concurrency_limit"] == 10
    finally:
        services.live_routing_table.retire_idle_routers_for_shutdown(
            extra_routers=services.managed_routers,
        )
        await services.live_routing_table.await_drain_tasks()


async def test_lease_socket_survives_reload_but_cannot_move_to_another_engine(
    admin_client, monkeypatch
):
    client, op_store, table, _, verify = admin_client
    model_id = _register_nimbus_model(client, table)
    original = table.routes[model_id].adapters[0][0]
    monkeypatch.setenv("CHUTES_API_KEY", "example-key")
    target = {
        "provider": "chutes",
        "provider_model_id": "demo",
        "base_url": "https://engine.example/v1",
        "deployment_type": "self_hosted",
    }
    op_store.list_all_provider_route_configs.return_value = [
        {"model_id": model_id, "route_id": "engine", **target}
    ]
    await _reconcile_cold_start(client.app.state.services, op_store)
    restored = _live_route(client, model_id).adapters[0][0]
    assert restored is not original
    url = f"/admin/routing/provider-routes/{model_id}"
    local, remote = (await client.get(url, headers=AUTH)).json()["routes"]
    assert local["admission_lease_socket"] == original.config.admission_lease_socket
    assert remote["admission_lease_socket"] is None

    response = await client.put(
        f"{url}/engine", json={**target, "provider_model_id": "other"}, headers=AUTH
    )
    assert response.status_code == 422
    assert "Nimbus lease" in response.json()["detail"]
    # An added fallback must not hit this engine through a different path.
    response = await client.post(
        f"/admin/routing/provider-route-candidates/{model_id}",
        json={
            "route_type": "on_demand",
            "capabilities": RUNTIME_CAPABILITIES,
            "upstream_provider": "chutes",
            "base_url": "https://engine.example/v2",
            "provider_model_id": "demo",
            "deployment_type": "provider_api",
        },
        headers=AUTH,
    )
    assert response.status_code == 422, response.text
    assert "Nimbus lease" in response.json()["detail"]
    verify.assert_not_awaited()
    op_store.upsert_provider_route_config.assert_not_awaited()


@pytest.mark.parametrize("scenario", ["managed", "external", "commit_failed", "same_target"])
async def test_provider_override_respects_latest_managed_binding(
    admin_client, monkeypatch, scenario
):
    client, op_store, table, _, verify = admin_client
    model_id = _register_nimbus_model(client, table)
    adapter = table.routes[model_id].adapters[0][0]
    if scenario != "external":
        adapter.config.admission_lease_socket = lease_path("gpu")
    monkeypatch.setenv("CHUTES_API_KEY", "example-key")
    doc = {"instances": {"gpu": {"engine_url": "https://engine.example"}}}
    monkeypatch.setattr(provider_routes, "load_nimbus_document", AsyncMock(return_value=doc))
    monkeypatch.setattr("serving.config.nimbus_instances.decode_document", lambda _raw: doc)
    monkeypatch.setattr(provider_routes, "_keys_go_to", AsyncMock(return_value=True))
    bound = {
        "kind": "sglang",
        "route_metadata": {"route_id": "engine"},
        "deployment_type": "self_hosted",
        "admission": "nimbus",
        "base_url": "https://engine.example/v1",
        "admission_lease_socket": lease_path("gpu"),
    }
    if scenario in ("managed", "external"):
        bound.update(
            base_url="https://other.example/v1", admission_lease_socket=lease_path("other")
        )
    catalog = {"models": [{"id": model_id, "route": [bound]}]}
    store = RoutingConfigStore(op_store, [config_row("MODEL_CATALOG", json.dumps(catalog))])
    app_config.attach(store)
    url = f"/admin/routing/provider-routes/{model_id}"
    local, remote = (await client.get(url, headers=AUTH)).json()["routes"]
    assert local["nimbus_instance_id"] == ("gpu" if scenario != "external" else None)
    assert remote["nimbus_instance_id"] is None

    async def update():
        return await client.put(
            f"{url}/engine",
            json={
                "provider": "chutes",
                "provider_model_id": "demo",
                "base_url": "https://engine.example/v1",
                "deployment_type": "self_hosted",
            },
            headers=AUTH,
        )

    if scenario == "commit_failed":
        transaction = store.transaction

        @contextlib.asynccontextmanager
        async def fail_to_commit():
            async with transaction() as tx:
                yield tx
                raise RuntimeError("commit failed")

        monkeypatch.setattr(store, "transaction", fail_to_commit)
        with pytest.raises(RuntimeError, match="commit failed"):
            await update()
        assert table.routes[model_id].adapters[0][0] is adapter
        op_store.upsert_provider_route_config.assert_awaited_once()
        return
    response = await update()
    verify.assert_awaited_once()
    if scenario == "same_target":
        assert response.status_code == 200, response.text
        op_store.upsert_provider_route_config.assert_awaited_once()
    else:
        assert response.status_code == 409, response.text
        assert "Managed Nimbus" in response.json()["detail"]
        op_store.upsert_provider_route_config.assert_not_awaited()
        assert table.routes[model_id].adapters[0][0] is adapter


@pytest.mark.asyncio
async def test_nimbus_refuses_to_add_a_bare_engine(admin_client, monkeypatch):
    client, op_store, route_table, _, verify = admin_client
    model_id = _register_nimbus_model(client, route_table, routewise={})
    monkeypatch.setenv("CHUTES_API_KEY", "example-key")
    response = await client.post(
        f"/admin/routing/provider-route-candidates/{model_id}",
        headers=AUTH,
        json={**_resource_candidate("quota", "chutes"), "deployment_type": "self_hosted"},
    )
    assert response.status_code == 422
    assert "must declare Nimbus admission" in response.json()["detail"]
    verify.assert_not_awaited()
    op_store.upsert_provider_route_candidate.assert_not_awaited()
    assert len(route_table.routes[model_id].adapters) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route_id", "deployment_type", "expected_detail"),
    [
        ("engine", "auto", None),
        ("engine", "provider_api", "Nimbus lease"),
        ("cloud", "self_hosted", "Nimbus admission"),
    ],
)
async def test_nimbus_rejects_mismatched_deployment_on_edit_and_restore(
    admin_client, monkeypatch, route_id, deployment_type, expected_detail
):
    client, op_store, route_table, _, verify = admin_client
    model_id = _register_nimbus_model(client, route_table)
    baseline = list(route_table.routes[model_id].adapters)
    monkeypatch.setenv("CHUTES_API_KEY", "example-key")
    target = {
        "provider": "chutes",
        "provider_model_id": "demo",
        "base_url": f"https://{route_id}.example/v1",
        "deployment_type": deployment_type,
    }
    response = await client.put(
        f"/admin/routing/provider-routes/{model_id}/{route_id}", json=target, headers=AUTH
    )
    assert response.status_code == 422
    if expected_detail is not None:
        assert expected_detail in response.json()["detail"]
    verify.assert_not_awaited()
    op_store.upsert_provider_route_config.assert_not_awaited()
    op_store.list_all_provider_route_configs.return_value = [
        {"model_id": model_id, "route_id": route_id, **target},
    ]
    await _reconcile_cold_start(client.app.state.services, op_store)
    assert route_table.routes[model_id].adapters == baseline


@pytest.mark.parametrize("route_type", ["quota", "concurrency"])
def test_engine_admission_excludes_routewise_resources(route_type):
    with pytest.raises(HTTPException, match="Nimbus admission") as exc:
        provider_routes._validate_route_type_for_strategy(route_type, "nimbus", admission="nimbus")
    assert exc.value.status_code == 422


@pytest.mark.asyncio
async def test_nimbus_rejects_removing_last_admission_route_and_multimodal_capability(admin_client):
    client, op_store, route_table, _, _ = admin_client
    _RouteStateTable(client, op_store, route_table)
    model_id = _register_nimbus_model(client, route_table)

    delete_resp = await client.post(
        f"/admin/routing/provider-route-removals/{model_id}/engine",
        headers=AUTH,
    )
    assert delete_resp.status_code == 409
    assert "last enabled Nimbus admission route" in delete_resp.json()["detail"]

    disable_resp = await client.patch(
        f"/admin/routing/provider-route-states/{model_id}/engine",
        json={"disabled": True},
        headers=AUTH,
    )
    assert disable_resp.status_code == 409
    assert "last enabled Nimbus admission route" in disable_resp.json()["detail"]

    cap_resp = await client.put(
        f"/admin/routing/provider-route-capabilities/{model_id}/engine",
        json={**RUNTIME_CAPABILITIES, "input_modalities": ["text", "image"]},
        headers=AUTH,
    )
    assert cap_resp.status_code == 422
    assert "text input" in cap_resp.json()["detail"]


@pytest.mark.asyncio
async def test_nimbus_invalid_multiworker_cloud_candidate_rolls_back_and_keeps_healthy_cloud(
    admin_client, monkeypatch
):
    client, op_store, route_table, _, _ = admin_client
    services = client.app.state.services
    model_id = _register_nimbus_model(client, route_table, routewise={})
    owner = services.model_router_registry.get_router(model_id)
    inner = owner.cloud_routewise_router
    before_endpoints = {c.endpoint_id for c in inner.route_candidates[model_id]}
    assert len(before_endpoints) == 1

    monkeypatch.setenv("WEB_CONCURRENCY", "2")
    monkeypatch.setenv("FEATHERLESS_API_KEY", "example-key")
    with pytest.raises(RuntimeError, match="single backend worker"):
        await client.post(
            f"/admin/routing/provider-route-candidates/{model_id}",
            headers=AUTH,
            json={
                "capabilities": RUNTIME_CAPABILITIES,
                "route_type": "concurrency",
                "concurrency_limit": 4,
                "upstream_provider": "featherless",
                "base_url": provider_routes._target_for_provider("featherless").default_base_url,
                "provider_model_id": "demo",
            },
        )

    op_store.upsert_provider_route_candidate.assert_not_awaited()
    op_store.delete_provider_route_candidate.assert_not_awaited()
    assert {c.endpoint_id for c in inner.route_candidates[model_id]} == before_endpoints
    assert len(route_table.routes[model_id].adapters) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", ["fixed", "routewise"])
async def test_nimbus_model_can_switch_live_to_routewise_fixed_and_back(admin_client, remote):
    """Catalog nimbus models can switch live to routewise -> fixed -> nimbus without restart."""
    from routing.nimbus import NimbusRouter
    from serving.servers.routewise_compat import RouteWiseRouter

    client, op_store, route_table, _, _ = admin_client
    _RouteStateTable(client, op_store, route_table)
    services = client.app.state.services
    params = {"routewise": {}} if remote == "routewise" else {}
    model_id = _register_nimbus_model(client, route_table, **params)

    # 1. Switch nimbus -> routewise (Run 1: RouteWise only), then disable local engine.
    to_rw = await client.patch(
        f"/admin/routing/provider-route-strategies/{model_id}",
        json={"strategy": "routewise"},
        headers=AUTH,
    )
    assert to_rw.status_code == 200, to_rw.text
    rw_body = to_rw.json()
    assert rw_body["strategy"] == "routewise"
    assert rw_body["remote_strategy"] is None
    assert all(r["remote_strategy"] is None for r in rw_body["routes"])
    assert rw_body["configured_strategy"] == "nimbus"
    assert all(r["configured_strategy"] == "nimbus" for r in rw_body["routes"])
    assert isinstance(_live_router(services, model_id), RouteWiseRouter)

    disable_local = await client.patch(
        f"/admin/routing/provider-route-states/{model_id}/engine",
        json={"disabled": True},
        headers=AUTH,
    )
    assert disable_local.status_code == 200, disable_local.text

    # 2. Switch routewise -> fixed (Run 2: OpenRouter default baseline).
    to_fixed = await client.patch(
        f"/admin/routing/provider-route-strategies/{model_id}",
        json={"strategy": "fixed"},
        headers=AUTH,
    )
    assert to_fixed.status_code == 200, to_fixed.text
    assert to_fixed.json()["strategy"] == "fixed"
    assert to_fixed.json()["remote_strategy"] is None
    assert to_fixed.json()["configured_strategy"] == "nimbus"

    # 3. Switching back to nimbus while local admission route is still disabled returns 409.
    premature_nimbus = await client.patch(
        f"/admin/routing/provider-route-strategies/{model_id}",
        json={"strategy": "nimbus"},
        headers=AUTH,
    )
    assert premature_nimbus.status_code == 409
    assert "Nimbus admission route" in premature_nimbus.json()["detail"]

    # 4. Re-enable local admission route and switch back to nimbus cleanly.
    enable_local = await client.patch(
        f"/admin/routing/provider-route-states/{model_id}/engine",
        json={"disabled": False},
        headers=AUTH,
    )
    assert enable_local.status_code == 200, enable_local.text

    back_to_nimbus = await client.patch(
        f"/admin/routing/provider-route-strategies/{model_id}",
        json={"strategy": "nimbus"},
        headers=AUTH,
    )
    assert back_to_nimbus.status_code == 200, back_to_nimbus.text
    assert back_to_nimbus.json()["strategy"] == "nimbus"
    assert back_to_nimbus.json()["remote_strategy"] == remote
    assert all(r["remote_strategy"] == remote for r in back_to_nimbus.json()["routes"])
    restored_router = _live_router(services, model_id)
    assert isinstance(restored_router, NimbusRouter)
    assert restored_router.uses_cloud_routewise == (remote == "routewise")
    op_store.delete_setting.assert_awaited_with(f"model_router_strategy:{model_id}")
    await restored_router.stop()


def test_parse_openrouter_provider_options_from_endpoints():
    options = provider_routes._parse_openrouter_provider_options(
        {
            "data": {
                "endpoints": [
                    {"provider_name": "Inceptron", "tag": "inceptron/fp8"},
                    {"provider_name": "AkashML", "tag": "akashml/fp8"},
                    {"provider_name": "DeepInfra", "tag": "deepinfra/fp8"},
                    {"provider_name": "DeepInfra duplicate", "tag": "deepinfra/bf16"},
                    {"provider_name": "Chutes", "tag": "chutes/fp8"},
                    {"provider_name": "Minimax", "tag": "minimax/fp8"},
                    {"provider_name": "Minimax", "tag": "minimax/highspeed"},
                ]
            }
        }
    )

    assert [(option.provider, option.label) for option in options] == [
        ("inceptron/fp8", "Inceptron Fp8"),
        ("akashml/fp8", "AkashML Fp8"),
        ("deepinfra/fp8", "DeepInfra Fp8"),
        ("deepinfra/bf16", "DeepInfra Bf16"),
        ("chutes/fp8", "Chutes Fp8"),
        ("minimax/fp8", "Minimax Fp8"),
        ("minimax/highspeed", "Minimax Highspeed"),
    ]


def test_parse_openrouter_endpoint_pricing_from_endpoints():
    from serving.routing_runtime.specs import _parse_openrouter_endpoint_pricing

    deepinfra = _parse_openrouter_endpoint_pricing(
        OPENROUTER_ENDPOINT_PAYLOAD,
        "deepinfra",
    )
    minimax = _parse_openrouter_endpoint_pricing(
        OPENROUTER_ENDPOINT_PAYLOAD,
        "minimax",
    )
    highspeed = _parse_openrouter_endpoint_pricing(
        OPENROUTER_ENDPOINT_PAYLOAD,
        "minimax/highspeed",
    )

    assert deepinfra is not None
    assert deepinfra.provider == "deepinfra/fp8"
    assert deepinfra.pricing == OPENROUTER_DEEPINFRA_PRICING
    assert minimax is not None
    assert minimax.provider == "minimax/fp8"
    assert minimax.pricing == OPENROUTER_MINIMAX_PRICING
    assert highspeed is not None
    assert highspeed.provider == "minimax/highspeed"
    assert highspeed.pricing == OPENROUTER_HIGHSPEED_PRICING


@pytest.mark.parametrize(
    ("listed", "price"),
    [
        ("0.000000375", "2.375"),  # Gemini: the storage, charged on top of the input price.
        ("0.000002", "2"),
        ("0.0000025", "2.5"),
        ("0", "0"),
        (None, "0"),
    ],
)
def test_an_openrouter_price_for_cache_writes_covers_the_whole_write(listed, price):
    from serving.routing_runtime.specs import _parse_openrouter_endpoint_pricing

    listing = {"prompt": "0.000002", "completion": "0.000012", "input_cache_write": listed}
    endpoint = {"tag": "google-vertex/global", "pricing": listing}
    parsed = _parse_openrouter_endpoint_pricing(
        {"data": {"endpoints": [endpoint]}}, "google-vertex"
    )

    assert parsed.pricing["prompt"] == "2"
    assert parsed.pricing["input_cache_writes"] == price


#: A custom OpenAI-compatible provider, whose routes ask for no stream usage.
PLAIN_PROVIDER = RuntimeProviderDefinition(
    provider="acme",
    display_name="Acme",
    adapter_kind="openai_compat",
    default_base_url="https://api.acme.test/v1",
)
TO_PLAIN_PROVIDER = {
    "upstream_provider": "acme",
    "base_url": "https://api.acme.test/v1",
    "api_key_id": "db-acme",
    "provider_model_id": "acme/model",
}


@pytest.fixture
def reasoning_out_of_sight(admin_client):
    """minimax-fast with routes that reason out of sight, and a provider that asks for no usage."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    for entry in route_executor.routes["minimax-fast"].raw_adapters:
        entry[0].config.hides_reasoning = True
    _resync_catalog_seeds(client.app.state.services)
    provider_registry.register_provider_definition(PLAIN_PROVIDER)
    op_store.list_provider_definitions.return_value = [
        ProviderDefinitionRow(
            provider=PLAIN_PROVIDER.provider,
            display_name=PLAIN_PROVIDER.display_name,
            adapter_kind=PLAIN_PROVIDER.adapter_kind,
            default_base_url=PLAIN_PROVIDER.default_base_url,
            status="active",
            created_at=NOW,
            updated_at=NOW,
            serves_without_key=False,
        )
    ]
    op_store.get_provider_key_full.return_value = ("acme", "acme-db-key-1234567890")
    yield admin_client
    provider_registry.unregister_provider_definition("acme")


def _refused_for_stream_usage(response) -> None:
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail.startswith(HIDES_REASONING_NEEDS_STREAM_USAGE)
    assert "include_usage_in_stream: true" in detail
    assert "declare the route in the model catalog" in detail


@pytest.mark.asyncio
async def test_a_route_added_beside_hidden_reasoning_keeps_it_where_usage_is_asked(
    reasoning_out_of_sight,
):
    """MiniMax asks for usage by default: the route is added, its reasoning still out of sight."""
    client, op_store, _route_executor, _fake_routewise, _verify_mock = reasoning_out_of_sight
    op_store.list_provider_keys_full.return_value = ["minimax-db-key-1234567890"]

    response = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "on_demand",
            "upstream_provider": "minimax",
            "base_url": "https://api.minimax.io/v1",
            "provider_model_id": "MiniMax-M2.5",
            "weight": 1.0,
        },
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    added = _live_route(client, "minimax-fast").raw_adapters[-1][0].config
    assert added.hides_reasoning is True
    assert added.include_usage_in_stream is True


@pytest.mark.asyncio
async def test_a_route_moved_off_a_provider_that_asks_for_usage_keeps_asking_or_is_refused(
    reasoning_out_of_sight,
):
    """OpenRouter always asks for usage; the provider it would move to does not."""
    client, op_store, route_executor, _fake_routewise, verify_mock = reasoning_out_of_sight
    path = "/admin/routing/provider-routes/minimax-fast/minimax-fast:openrouter[deepinfra]-api"
    before_bundle = client.app.state.services.live_routing_table.resolve("minimax-fast")
    before = route_executor.routes["minimax-fast"].raw_adapters[2][0]

    response = await client.put(path, json=TO_PLAIN_PROVIDER, headers=AUTH)

    _refused_for_stream_usage(response)
    op_store.upsert_provider_route_config.assert_not_awaited()
    verify_mock.assert_not_awaited()
    assert route_executor.routes["minimax-fast"].raw_adapters[2][0] is before
    assert client.app.state.services.live_routing_table.resolve("minimax-fast") is before_bundle

    # Another model of the same OpenRouter upstream keeps asking.
    response = await client.put(
        path,
        json={
            "upstream_provider": "openrouter",
            "openrouter_provider": "deepinfra",
            "base_url": "https://openrouter.ai/api/v1",
            "provider_model_id": "minimax/minimax-m2.5-turbo",
        },
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    assert _live_route(client, "minimax-fast").raw_adapters[2][0].config.hides_reasoning is True


#: A route saved to the provider that asks for no usage, as its stored row holds it.
SAVED_TO_PLAIN_PROVIDER = {
    "provider": "acme",
    "openrouter_sort": None,
    "base_url": TO_PLAIN_PROVIDER["base_url"],
    "api_key_id": "db-acme",
    "provider_model_id": "acme/model",
    "quota_limit": None,
    "concurrency_limit": None,
    "updated_at": NOW,
    "updated_by": "127.0.0.1",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("hides", [True, False])
async def test_a_saved_route_added_beside_hidden_reasoning_without_usage_is_left_out(
    reasoning_out_of_sight, hides
):
    """Start leaves it out and keeps its row, as any saved route that no longer validates."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = reasoning_out_of_sight
    for entry in route_executor.routes["minimax-fast"].raw_adapters:
        entry[0].config.hides_reasoning = hides
    _resync_catalog_seeds(client.app.state.services)
    added_id = _make_provider_id("minimax-fast", "openai_compat", TO_PLAIN_PROVIDER["base_url"])
    op_store.list_all_provider_route_candidates.return_value = [
        {
            **SAVED_TO_PLAIN_PROVIDER,
            "model_id": "minimax-fast",
            "route_id": added_id,
            "route_type": "on_demand",
            "weight": 1.0,
        }
    ]

    await _reconcile_cold_start(client.app.state.services, op_store)

    served = _live_route_ids(client, "minimax-fast")
    assert (added_id in served) is not hides
    assert len(served) == (3 if hides else 4)
    op_store.delete_provider_route_candidate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("hides", [True, False])
async def test_a_saved_move_of_hidden_reasoning_to_a_provider_without_usage_is_not_applied(
    reasoning_out_of_sight, hides
):
    """Start serves the catalog target and keeps the row, as for any edit that no longer validates."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = reasoning_out_of_sight
    for entry in route_executor.routes["minimax-fast"].raw_adapters:
        entry[0].config.hides_reasoning = hides
    _resync_catalog_seeds(client.app.state.services)
    moved_id = "minimax-fast:openrouter[deepinfra]-api"
    op_store.list_all_provider_route_configs.return_value = [
        {**SAVED_TO_PLAIN_PROVIDER, "model_id": "minimax-fast", "route_id": moved_id}
    ]

    await _reconcile_cold_start(client.app.state.services, op_store)

    moved, _weight, endpoint_id = _live_route(client, "minimax-fast").raw_adapters[2]
    assert provider_routes._route_id_for_entry(moved, endpoint_id) == moved_id
    assert moved.config.base_url == (
        "https://openrouter.ai/api/v1" if hides else TO_PLAIN_PROVIDER["base_url"]
    )
    op_store.delete_provider_route_config.assert_not_awaited()


def test_openrouter_endpoints_url_preserves_model_slug_separator():
    assert openrouter_endpoints_url("minimax/minimax-m2.5") == (
        "https://openrouter.ai/api/v1/models/minimax/minimax-m2.5/endpoints"
    )

    with pytest.raises(RoutingValidationError):
        openrouter_endpoints_url("../minimax")


@pytest.mark.asyncio
async def test_get_openrouter_provider_options_discovers_model_endpoints(
    admin_client,
    monkeypatch,
):
    client, _op_store, _router, _fake_routewise, _verify_mock = admin_client

    async def fake_fetch(model_id: str):
        assert model_id == "minimax/minimax-m2.5"
        return [
            provider_routes.OpenRouterProviderOption(
                provider="inceptron",
                label="Inceptron",
            ),
            provider_routes.OpenRouterProviderOption(
                provider="chutes",
                label="Chutes",
            ),
        ]

    monkeypatch.setattr(provider_routes, "_fetch_openrouter_provider_options", fake_fetch)

    response = await client.get(
        "/admin/routing/openrouter-providers",
        params={"provider_model_id": " minimax/minimax-m2.5 "},
        headers=AUTH,
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["provider_model_id"] == "minimax/minimax-m2.5"
    assert [option["provider"] for option in payload["providers"]] == ["inceptron", "chutes"]


@pytest.mark.asyncio
async def test_patch_provider_route_strategy_does_not_persist_when_apply_fails(
    admin_client,
    monkeypatch,
):
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client

    async def fail_preflight(*_args, **_kwargs) -> None:
        raise RoutingConflictError("envelope not calibrated")

    monkeypatch.setattr(
        client.app.state.services.routing_reconciler,
        "preflight_proposed_snapshot",
        fail_preflight,
    )

    response = await client.patch(
        "/admin/routing/provider-route-strategies/minimax-fast",
        json={"strategy": "routewise"},
        headers=AUTH,
    )

    assert response.status_code == 409
    assert "envelope not calibrated" in response.json()["detail"]
    op_store.set_setting.assert_not_awaited()
    op_store.delete_setting.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_saved_strategy_whose_exclusions_cannot_be_read_is_audited_and_retried(
    admin_client,
):
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    services = client.app.state.services
    services.disabled_provider_resolver = SimpleNamespace(
        load_all=AsyncMock(side_effect=RuntimeError("database unavailable"))
    )
    services.routing_retry_models.clear()

    response = await client.patch(
        "/admin/routing/provider-route-strategies/minimax-fast",
        json={"strategy": "routewise"},
        headers=AUTH,
    )

    assert response.status_code == 503, response.text
    assert response.json()["detail"].startswith(
        "Configuration was saved, but live routing refresh failed and is queued for retry: "
    )
    op_store.set_setting.assert_awaited_once()
    assert services.routing_retry_models == {"minimax-fast"}
    [audited] = [
        call.kwargs
        for call in provider_routes.log_admin_action.await_args_list
        if call.kwargs["action"] == "routing.provider_routes.strategy.update"
    ]
    assert audited["details"]["strategy"] == "routewise"


@pytest.mark.asyncio
async def test_concurrent_strategy_patches_serialize_persistence_and_live_publish(
    admin_client,
    monkeypatch,
):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    _register_on_demand_only_route(route_executor)
    services = client.app.state.services
    _resync_catalog_seeds(services)
    registry = services.model_router_registry
    strategy_key = "model_router_strategy:on-demand-only"
    persisted: dict[str, dict[str, str]] = {}
    first_persist_entered = asyncio.Event()
    release_first_persist = asyncio.Event()
    second_validated = asyncio.Event()

    async def get_setting(key: str):
        return persisted.get(key)

    async def list_settings():
        return list(persisted.values())

    async def set_setting(key: str, value: str, value_type: str, updated_by: str):
        if value == "fixed" and not first_persist_entered.is_set():
            first_persist_entered.set()
            await release_first_persist.wait()
        persisted[key] = {
            "key": key,
            "value": value,
            "value_type": value_type,
            "updated_by": updated_by,
        }

    op_store.get_setting.side_effect = get_setting
    op_store.list_settings.side_effect = list_settings
    op_store.set_setting.side_effect = set_setting

    orig_validate = ModelRouterRegistry.validate_router_strategy

    def signal_second_validation(self, model_id: str, strategy: str, **kwargs) -> None:
        if strategy == "routewise":
            second_validated.set()
        orig_validate(self, model_id, strategy, **kwargs)

    monkeypatch.setattr(ModelRouterRegistry, "validate_router_strategy", signal_second_validation)

    first = asyncio.create_task(
        client.patch(
            "/admin/routing/provider-route-strategies/on-demand-only",
            json={"strategy": "fixed"},
            headers=AUTH,
        )
    )
    await first_persist_entered.wait()
    second = asyncio.create_task(
        client.patch(
            "/admin/routing/provider-route-strategies/on-demand-only",
            json={"strategy": "routewise"},
            headers=AUTH,
        )
    )
    await asyncio.sleep(0)

    assert not second.done()
    assert not second_validated.is_set()
    assert op_store.set_setting.await_count == 1
    assert registry.get_router_name("on-demand-only") == "routewise"

    release_first_persist.set()
    first_response, second_response = await asyncio.gather(first, second)

    assert second_validated.is_set()
    assert first_response.status_code == 200, first_response.text
    assert second_response.status_code == 200, second_response.text
    assert persisted[strategy_key]["value"] == "routewise"
    assert registry.get_router_name("on-demand-only") == "routewise"
    assert isinstance(registry.get_router("on-demand-only"), RouteWiseRouter)


@pytest.mark.asyncio
async def test_stale_strategy_commit_restores_exact_setting_and_cleans_candidate(
    admin_client,
    monkeypatch,
):
    _client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    _register_on_demand_only_route(route_executor)
    registry = ModelRouterRegistry(
        models_config={"on-demand-only": {"router": "fixed"}},
        default_router_name="fixed",
        shared_fixed_router=route_executor,
    )
    services = AppServices(
        router=route_executor,
        model_router_registry=registry,
        operational_store=op_store,
    )
    previous_setting = {
        "key": "model_router_strategy:on-demand-only",
        "value": "fixed",
        "value_type": "legacy-string",
        "updated_by": "original-admin",
    }
    op_store.get_setting.return_value = previous_setting

    async def fail_conflict(*_args, **_kwargs):
        raise RoutingConflictError("stale change")

    monkeypatch.setattr(services.routing_reconciler, "reconcile_model_locked", fail_conflict)

    with pytest.raises(HTTPException) as exc_info:
        await provider_routes.update_provider_route_strategy(
            "on-demand-only",
            SimpleNamespace(strategy="routewise"),
            admin_id="new-admin",
            services=services,
            op_store=op_store,
        )

    assert exc_info.value.status_code == 503
    assert "Configuration was saved" in exc_info.value.detail
    assert "stale change" in exc_info.value.detail
    assert services.managed_routers == []
    assert "on-demand-only" in services.routing_retry_models
    assert op_store.set_setting.await_args_list == [
        call(
            "model_router_strategy:on-demand-only",
            "routewise",
            "string",
            "new-admin",
        ),
    ]


@pytest.mark.asyncio
async def test_apply_model_router_strategy_boot_swaps_without_starting(admin_client):
    _client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    _register_on_demand_only_route(route_executor)
    registry = ModelRouterRegistry(
        models_config={"on-demand-only": {"router": "fixed"}},
        default_router_name="fixed",
        shared_fixed_router=route_executor,
    )
    services = AppServices(
        router=route_executor,
        model_router_registry=registry,
        operational_store=op_store,
    )
    op_store.list_settings.return_value = [
        {"key": "model_router_strategy:on-demand-only", "value": "routewise"}
    ]

    await services.routing_reconciler.reconcile_model(
        "on-demand-only",
        op_store=op_store,
        start_managed=False,
    )

    new_router = _live_router(services, "on-demand-only")
    assert isinstance(new_router, RouteWiseRouter)
    assert new_router._lifecycle_started is False
    assert _live_strategy(services, "on-demand-only") == "routewise"


@pytest.mark.asyncio
async def test_apply_model_router_strategy_applies_settings_before_routewise_start(
    admin_client,
    monkeypatch,
):
    _client, op_store, route_executor, _routewise_router, _verify_mock = admin_client
    _register_on_demand_only_route(route_executor)
    events: list[str] = []
    orig_attach = RouteWiseRouter.attach_operational_store
    orig_start = RouteWiseRouter.start

    def record_attach(self, store):
        events.append("attach")
        return orig_attach(self, store)

    async def record_start(self):
        events.append("start")
        return await orig_start(self)

    monkeypatch.setattr(RouteWiseRouter, "attach_operational_store", record_attach)
    monkeypatch.setattr(RouteWiseRouter, "start", record_start)
    registry = ModelRouterRegistry(
        models_config={"on-demand-only": {"router": "fixed"}},
        default_router_name="fixed",
        shared_fixed_router=route_executor,
    )
    services = AppServices(
        router=route_executor,
        model_router_registry=registry,
        operational_store=op_store,
    )
    from serving.config.routewise_model_settings import model_routewise_setting_key

    op_store.list_settings.return_value = [
        {"key": "model_router_strategy:on-demand-only", "value": "routewise"},
        {
            "key": model_routewise_setting_key("routewise_budget_alpha", "on-demand-only"),
            "value": "0.4",
        },
    ]

    await services.routing_reconciler.reconcile_model(
        "on-demand-only",
        op_store=op_store,
        start_managed=True,
    )

    published = _live_router(services, "on-demand-only")
    try:
        assert isinstance(published, RouteWiseRouter)
        assert events == ["attach", "start"]
        assert published._operational_store is op_store
        assert published.config.budget_alpha == 0.4
        assert published._lifecycle_started is True
    finally:
        await published.stop()


@pytest.mark.asyncio
async def test_apply_model_router_strategy_rolls_back_when_new_router_cannot_start(
    admin_client,
    monkeypatch,
):
    _client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    _register_on_demand_only_route(route_executor)
    events: list[str] = []
    orig_stop = RouteWiseRouter.stop

    async def fail_start(self):
        events.append("candidate.start")
        raise EnvelopeNotCalibratedError("envelope not calibrated")

    async def record_stop(self):
        events.append("candidate.stop")
        return await orig_stop(self)

    monkeypatch.setattr(RouteWiseRouter, "start", fail_start)
    monkeypatch.setattr(RouteWiseRouter, "stop", record_stop)
    registry = ModelRouterRegistry(
        models_config={"on-demand-only": {"router": "fixed"}},
        default_router_name="fixed",
        shared_fixed_router=route_executor,
    )
    services = AppServices(
        router=route_executor,
        model_router_registry=registry,
        operational_store=op_store,
    )
    op_store.list_settings.return_value = [
        {"key": "model_router_strategy:on-demand-only", "value": "routewise"}
    ]

    with pytest.raises(EnvelopeNotCalibratedError, match="envelope not calibrated"):
        await services.routing_reconciler.reconcile_model(
            "on-demand-only",
            op_store=op_store,
            start_managed=True,
        )

    assert registry.get_router_name("on-demand-only") == "fixed"
    assert registry.get_router("on-demand-only") is route_executor
    assert services.managed_routers == []
    assert events == ["candidate.start"]


@pytest.mark.asyncio
async def test_apply_model_router_strategy_stops_old_managed_router_on_switch_to_fixed(
    admin_client,
    monkeypatch,
):
    _client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    _register_on_demand_only_route(route_executor)
    registry = ModelRouterRegistry(
        models_config={"on-demand-only": {"router": "routewise"}},
        default_router_name="routewise",
        shared_fixed_router=route_executor,
    )
    services = AppServices(
        router=route_executor,
        model_router_registry=registry,
        operational_store=op_store,
    )
    await services.routing_reconciler.reconcile_model(
        "on-demand-only",
        op_store=op_store,
        start_managed=True,
    )
    old_router = _live_router(services, "on-demand-only")
    assert isinstance(old_router, RouteWiseRouter)
    stopped: list[bool] = []
    orig_stop = old_router.stop

    async def record_stop():
        stopped.append(True)
        return await orig_stop()

    monkeypatch.setattr(old_router, "stop", record_stop)
    op_store.list_settings.return_value = [
        {"key": "model_router_strategy:on-demand-only", "value": "fixed"}
    ]

    await services.routing_reconciler.reconcile_model(
        "on-demand-only",
        op_store=op_store,
        start_managed=True,
    )

    assert _live_strategy(services, "on-demand-only") == "fixed"
    assert isinstance(_live_router(services, "on-demand-only"), FixedRouter)
    assert stopped == [True]
    assert services.managed_routers == []


@pytest.mark.asyncio
async def test_put_provider_route_updates_upstream_and_preserves_route_semantics(
    admin_client,
):
    client, op_store, _route_executor, fake_routewise, verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    op_store.list_provider_keys.return_value = [
        ProviderKeyRow(
            id="db-openrouter",
            provider="openrouter",
            key_prefix="openrou...7890",
            label="staging",
            status="active",
            created_at=NOW,
        )
    ]
    op_store.list_provider_route_configs_for_model.return_value = [
        {
            "model_id": "minimax-fast",
            "route_id": "minimax-fast:chutes-api",
            "provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "minimax/minimax-m2.5",
            "quota_limit": 8000,
            "updated_at": NOW,
            "updated_by": "127.0.0.1",
        }
    ]

    response = await client.put(
        "/admin/routing/provider-routes/minimax-fast/minimax-fast:chutes-api",
        json={
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "minimax/minimax-m2.5",
            "quota_limit": 8000,
        },
        headers=AUTH,
    )

    assert response.status_code == 200
    assert response.json()["provider"] == "chutes"
    assert response.json()["upstream_provider"] == "openrouter"
    assert response.json()["openrouter_provider"] == "parasail"
    assert response.json()["route_type"] == "quota"
    assert response.json()["provider_model_id"] == "minimax/minimax-m2.5"
    assert response.json()["quota_limit"] == 8000
    assert response.json()["api_key"]["source"] == "db"
    verify_mock.assert_awaited_once()
    op_store.upsert_provider_route_config.assert_awaited_once_with(
        "minimax-fast",
        "minimax-fast:chutes-api",
        "openrouter[parasail]",
        None,
        "https://openrouter.ai/api/v1",
        "db-openrouter",
        "minimax/minimax-m2.5",
        8000,
        None,
        "admin-token",
        deployment_type="provider_api",
        deployment_type_inferred=True,
    )

    updated_adapter = _live_route(client, "minimax-fast").raw_adapters[0][0]
    assert updated_adapter.config.provider == "openrouter"
    assert updated_adapter.config.openrouter_pinned_provider == "parasail"
    assert updated_adapter.config.base_url == "https://openrouter.ai/api/v1"
    assert updated_adapter.config.provider_type == "quota"
    assert updated_adapter.config.route_metadata["provider_type"] == "quota"
    assert updated_adapter.config.route_metadata["route_provider"] == "chutes"
    assert updated_adapter.config.route_metadata["upstream_provider"] == "openrouter[parasail]"
    assert updated_adapter.config.quota_pool == "chutes-minimax-fast-daily"
    assert updated_adapter.config.quota_source == {
        "provider": "chutes",
        "usage_label": "Daily requests",
        "unit": "requests",
    }
    assert updated_adapter.config.quota == {"limit": 8000}
    assert updated_adapter.config.api_key is None
    assert updated_adapter.config.api_keys == ["openrouter-db-key-1234567890"]
    assert updated_adapter._key_pool is not None
    dynamic_keys.add_key_to_provider("openrouter", "openrouter-db-key-secondary")
    assert updated_adapter._key_pool.snapshot_keys() == ["openrouter-db-key-1234567890"]
    assert dynamic_keys.remove_key_from_provider("openrouter", "openrouter-db-key-1234567890") == 1
    assert updated_adapter._key_pool.snapshot_keys() == []
    published_router = _live_router(client, "minimax-fast")
    assert isinstance(published_router, RouteWiseRouter)
    assert published_router is not fake_routewise


@pytest.mark.asyncio
async def test_put_provider_route_clears_openrouter_endpoint_pricing_on_retarget(
    admin_client,
):
    client, op_store, _route_executor, fake_routewise, verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    op_store.list_provider_route_configs_for_model.return_value = [
        {
            "model_id": "minimax-fast",
            "route_id": "minimax-fast:chutes-api",
            "provider": "openrouter[parasail]",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "minimax/minimax-m2.5",
            "quota_limit": 8000,
            "concurrency_limit": None,
            "updated_at": NOW,
            "updated_by": "127.0.0.1",
        }
    ]

    openrouter_response = await client.put(
        "/admin/routing/provider-routes/minimax-fast/minimax-fast:chutes-api",
        json={
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "minimax/minimax-m2.5",
            "quota_limit": 8000,
        },
        headers=AUTH,
    )
    assert openrouter_response.status_code == 200, openrouter_response.text
    openrouter_adapter = _live_route(client, "minimax-fast").raw_adapters[0][0]
    assert openrouter_adapter.config.pricing == OPENROUTER_PARASAIL_PRICING
    assert openrouter_adapter.config.route_metadata["pricing_source"] == "openrouter_endpoint"
    assert openrouter_adapter.config.route_metadata["pricing_provider"] == "parasail/fp8"
    verify_mock.assert_awaited_once()
    first_bundle = client.app.state.services.live_routing_table.resolve("minimax-fast")
    assert first_bundle is not None and first_bundle.router is not fake_routewise

    op_store.upsert_provider_route_config.reset_mock()
    verify_mock.reset_mock()
    op_store.list_provider_route_configs_for_model.return_value = [
        {
            "model_id": "minimax-fast",
            "route_id": "minimax-fast:chutes-api",
            "provider": "chutes",
            "base_url": "https://llm.chutes.ai/v1",
            "api_key_id": None,
            "provider_model_id": "MiniMaxAI/MiniMax-M2.5-TEE",
            "quota_limit": 8000,
            "concurrency_limit": None,
            "updated_at": NOW,
            "updated_by": "127.0.0.1",
        }
    ]

    chutes_response = await client.put(
        "/admin/routing/provider-routes/minimax-fast/minimax-fast:chutes-api",
        json={
            "upstream_provider": "chutes",
            "base_url": "https://llm.chutes.ai/v1",
            "provider_model_id": "MiniMaxAI/MiniMax-M2.5-TEE",
        },
        headers=AUTH,
    )

    assert chutes_response.status_code == 200, chutes_response.text
    op_store.upsert_provider_route_config.assert_awaited_once_with(
        "minimax-fast",
        "minimax-fast:chutes-api",
        "chutes",
        None,
        "https://llm.chutes.ai/v1",
        None,
        "MiniMaxAI/MiniMax-M2.5-TEE",
        None,
        None,
        "admin-token",
        deployment_type="provider_api",
        deployment_type_inferred=True,
    )
    retargeted_adapter = _live_route(client, "minimax-fast").raw_adapters[0][0]
    assert retargeted_adapter.config.provider == "chutes"
    assert retargeted_adapter.config.quota == {"limit": 5000}
    assert retargeted_adapter.config.pricing == {
        "prompt": "0",
        "completion": "0",
        "image": "0",
        "request": "0",
        "input_cache_reads": "0",
        "input_cache_writes": "0",
    }
    assert "pricing_source" not in retargeted_adapter.config.route_metadata
    assert "pricing_provider" not in retargeted_adapter.config.route_metadata
    verify_mock.assert_awaited_once()
    assert client.app.state.services.live_routing_table.resolve("minimax-fast") is not first_bundle


_CATALOG_ROUTE_URL = "/admin/routing/provider-routes/minimax-fast/minimax-fast:chutes-api"
_CHUTES_CATALOG_TARGET = {
    "upstream_provider": "chutes",
    "base_url": "https://llm.chutes.ai/v1",
    "provider_model_id": "MiniMaxAI/MiniMax-M2.5-TEE",
}
_PARASAIL_PIN = {
    "upstream_provider": "openrouter",
    "openrouter_provider": "parasail",
    "base_url": "https://openrouter.ai/api/v1",
    "provider_model_id": "minimax/minimax-m2.5",
}


def _stored_override_row(op_store) -> dict[str, Any]:
    """The config override row the last save wrote, as the table returns it."""
    saved = op_store.upsert_provider_route_config.await_args
    names = (
        "model_id",
        "route_id",
        "provider",
        "openrouter_sort",
        "base_url",
        "api_key_id",
        "provider_model_id",
        "quota_limit",
        "concurrency_limit",
        "updated_by",
    )
    return dict(zip(names, saved.args, strict=True)) | saved.kwargs


async def _pin_priced_catalog_route(client, op_store, route_table) -> dict[str, str]:
    """Give the model a catalog price, then move its first route to an OpenRouter pin."""
    op_store.list_provider_keys_full.return_value = ["example-key-1234567890"]
    catalog_price = {"prompt": "0.7", "completion": "2.1"}
    for adapter, _weight, _endpoint_id in route_table.routes["minimax-fast"].raw_adapters:
        adapter.config.pricing = dict(catalog_price)
    pinned = await client.put(_CATALOG_ROUTE_URL, json=_PARASAIL_PIN, headers=AUTH)
    assert pinned.status_code == 200, pinned.text
    live = _live_route(client, "minimax-fast").raw_adapters[0][0]
    assert live.config.pricing == OPENROUTER_PARASAIL_PRICING
    return catalog_price


async def test_a_route_moved_off_an_openrouter_pin_is_billed_at_its_catalog_price(admin_client):
    client, op_store, route_table, _, _ = admin_client
    catalog_price = await _pin_priced_catalog_route(client, op_store, route_table)

    back = await client.put(_CATALOG_ROUTE_URL, json=_CHUTES_CATALOG_TARGET, headers=AUTH)

    assert back.status_code == 200, back.text
    live = _live_route(client, "minimax-fast").raw_adapters[0][0]
    assert live.config.pricing == catalog_price
    assert "pricing_source" not in live.config.route_metadata


@pytest.mark.parametrize("saved_by", ["this release", "an earlier release"])
async def test_a_quota_route_edit_on_its_own_provider_survives_a_restart(admin_client, saved_by):
    client, op_store, _route_table, _, _ = admin_client
    op_store.list_provider_keys_full.return_value = ["example-key-1234567890"]
    edited = await client.put(
        _CATALOG_ROUTE_URL,
        json=_CHUTES_CATALOG_TARGET | {"provider_model_id": "example/new-model"},
        headers=AUTH,
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["quota_limit"] == 5000
    row = _stored_override_row(op_store)
    if saved_by == "an earlier release":
        row["quota_limit"] = 5000

    services = client.app.state.services
    op_store.list_all_provider_route_configs.return_value = []
    op_store.list_provider_route_configs_for_model.return_value = []
    await services.routing_reconciler.reconcile_model("minimax-fast", op_store=op_store)
    op_store.list_all_provider_route_configs.return_value = [row]
    op_store.list_provider_route_configs_for_model.return_value = [row]
    await services.routing_reconciler.reconcile_all(op_store=op_store)

    live = _live_route(client, "minimax-fast").raw_adapters[0][0]
    assert live.config.provider_model_id == "example/new-model"
    assert live.config.quota == {"limit": 5000}


async def test_a_failed_price_listing_keeps_the_price_of_an_unmoved_pin(admin_client, monkeypatch):
    client, op_store, route_table, _, _ = admin_client
    catalog_price = await _pin_priced_catalog_route(client, op_store, route_table)
    monkeypatch.setattr(
        provider_routes,
        "_fetch_openrouter_endpoint_payload",
        AsyncMock(side_effect=HTTPException(502, "unavailable")),
    )

    limit = await client.put(
        _CATALOG_ROUTE_URL, json=_PARASAIL_PIN | {"quota_limit": 7000}, headers=AUTH
    )
    assert limit.status_code == 200, limit.text
    live = _live_route(client, "minimax-fast").raw_adapters[0][0]
    assert live.config.pricing == OPENROUTER_PARASAIL_PRICING

    # Another model on the pin is not what the known price is for.
    moved = await client.put(
        _CATALOG_ROUTE_URL,
        json=_PARASAIL_PIN | {"provider_model_id": "minimax/other"},
        headers=AUTH,
    )
    assert moved.status_code == 200, moved.text
    live = _live_route(client, "minimax-fast").raw_adapters[0][0]
    assert live.config.pricing == catalog_price


async def test_a_route_added_beside_an_openrouter_pin_takes_the_catalog_price(admin_client):
    client, op_store, route_table, _, _ = admin_client
    catalog_price = await _pin_priced_catalog_route(client, op_store, route_table)

    added = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "on_demand",
            "upstream_provider": "minimax",
            "base_url": "https://api.minimax.io/v1",
            "provider_model_id": "MiniMax-M2.5",
            "weight": 1,
        },
        headers=AUTH,
    )

    assert added.status_code == 200, added.text
    live = _live_route(client, "minimax-fast").raw_adapters[-1][0]
    assert live.config.pricing == catalog_price


@pytest.mark.asyncio
async def test_put_provider_route_updates_concurrency_limit_for_concurrency_override(
    admin_client,
):
    client, op_store, _route_executor, fake_routewise, verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    op_store.list_provider_keys.return_value = [
        ProviderKeyRow(
            id="db-openrouter",
            provider="openrouter",
            key_prefix="openrou...7890",
            label="staging",
            status="active",
            created_at=NOW,
        )
    ]
    op_store.list_provider_route_configs_for_model.return_value = [
        {
            "model_id": "minimax-fast",
            "route_id": "minimax-fast:featherless-api",
            "provider": "openrouter[parasail]",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "minimax/minimax-m2.5",
            "quota_limit": None,
            "concurrency_limit": 3,
            "updated_at": NOW,
            "updated_by": "127.0.0.1",
        }
    ]

    response = await client.put(
        "/admin/routing/provider-routes/minimax-fast/minimax-fast:featherless-api",
        json={
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "minimax/minimax-m2.5",
            "concurrency_limit": 3,
        },
        headers=AUTH,
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["provider"] == "featherless"
    assert payload["upstream_provider"] == "openrouter"
    assert payload["openrouter_provider"] == "parasail"
    assert payload["route_type"] == "concurrency"
    assert payload["quota_limit"] is None
    assert payload["concurrency_limit"] == 3
    op_store.upsert_provider_route_config.assert_awaited_once_with(
        "minimax-fast",
        "minimax-fast:featherless-api",
        "openrouter[parasail]",
        None,
        "https://openrouter.ai/api/v1",
        "db-openrouter",
        "minimax/minimax-m2.5",
        None,
        3,
        "admin-token",
        deployment_type="provider_api",
        deployment_type_inferred=True,
    )

    updated_adapter = _live_route(client, "minimax-fast").raw_adapters[1][0]
    assert updated_adapter.config.provider == "openrouter"
    assert updated_adapter.config.openrouter_pinned_provider == "parasail"
    assert updated_adapter.config.provider_type == "concurrency"
    assert updated_adapter.config.route_metadata["route_provider"] == "featherless"
    assert updated_adapter.config.route_metadata["upstream_provider"] == "openrouter[parasail]"
    assert updated_adapter.config.concurrency_pool == "featherless-minimax-fast"
    assert updated_adapter.config.concurrency == {"limit": 3}
    verify_mock.assert_awaited_once()
    assert _live_router(client, "minimax-fast") is not fake_routewise


@pytest.mark.asyncio
async def test_verify_provider_route_update_does_not_apply(admin_client):
    client, op_store, route_executor, fake_routewise, verify_mock = admin_client
    before_bundle = client.app.state.services.live_routing_table.resolve("minimax-fast")
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")

    response = await client.post(
        "/admin/routing/provider-route-verifications/minimax-fast/minimax-fast:chutes-api",
        json={
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "minimax/minimax-m2.5",
            "quota_limit": 8000,
        },
        headers=AUTH,
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    verify_mock.assert_awaited_once()
    op_store.upsert_provider_route_config.assert_not_awaited()
    current_adapter = route_executor.routes["minimax-fast"].raw_adapters[0][0]
    assert current_adapter.config.provider == "chutes"
    assert current_adapter.config.quota == {"limit": 5000}
    assert client.app.state.services.live_routing_table.resolve("minimax-fast") is before_bundle
    assert (
        client.app.state.services.model_router_registry.get_router("minimax-fast") is fake_routewise
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("destination", ["same", "registered", "unregistered"])
async def test_verify_config_route_retains_registered_adapter_for_current_target(
    admin_client, monkeypatch, destination
):
    from serving.config import reasoning_effort_presets as presets

    client, op_store, route_executor, fake_routewise, verify_mock = admin_client
    monkeypatch.setattr(presets, "_PRESETS", {})
    model_id = "example-chat"
    route_id = f"{model_id}:local-api"
    provider = "example-hosted"
    base_url = "http://example-internal.test:8000/v1"
    adapter = _make_adapter(
        "deepseek",
        {
            "id": model_id,
            "name": "Example Chat",
            "provider": "deepseek",
            "base_url": base_url,
            "chat_path": "/custom/chat/completions",
            "endpoint_id": route_id,
            "provider_model_id": "vendor/example-chat",
            "api_key": "example-existing-fixture",
            "route_metadata": {
                "route_provider": provider,
                "upstream_provider": provider,
                "key_provider": provider,
            },
        },
    )
    dynamic_keys.register_adapter_for_provider(provider, adapter)
    route_executor.register_route(model_id, [(adapter, 1.0)])
    op_store.get_provider_key_full.return_value = (provider, "example-candidate-fixture")

    requested_url = base_url if destination == "same" else "https://replacement.example.test/v1"
    if destination == "registered":
        peer = _compat_adapter(
            model_id="example-peer",
            provider=provider,
            endpoint_id="example-peer:remote-api",
            base_url=requested_url,
            provider_model_id="vendor/example-peer",
        )
        dynamic_keys.register_adapter_for_provider(provider, peer)
        route_executor.register_route("example-peer", [(peer, 1.0)])
        presets.register_reasoning_effort_preset(
            provider=provider,
            adapter_kind="deepseek",
            provider_model_id="vendor/example-chat",
            base_url=requested_url,
            label="Replacement preset",
            effort_map={"high": "xhigh"},
        )
        preview = await client.post(
            "/admin/routing/reasoning-effort-preset",
            json={
                "provider": provider,
                "base_url": requested_url,
                "provider_model_id": "vendor/example-chat",
                "model_route_path": f"{model_id}/{route_id}",
            },
            headers=AUTH,
        )
        assert preview.status_code == 200, preview.text
        assert preview.json()["reasoning_effort_map"] == {"high": "xhigh"}
    validate_url = AsyncMock(wraps=provider_routes._validate_base_url)
    monkeypatch.setattr(provider_routes, "_validate_base_url", validate_url)

    response = await client.post(
        f"/admin/routing/provider-route-verifications/{model_id}/{route_id}",
        json={
            "upstream_provider": provider,
            "base_url": requested_url,
            "api_key_id": "example-key-id",
            "provider_model_id": "vendor/example-chat",
        },
        headers=AUTH,
    )

    if destination == "same":
        validate_url.assert_not_awaited()
    else:
        # Checked as a new target, which ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS governs.
        validate_url.assert_awaited_once_with(requested_url)

    if destination == "unregistered":
        assert response.status_code == 422, response.text
        assert "where no route of that provider sends them" in response.json()["detail"]
        verify_mock.assert_not_awaited()
    else:
        assert response.status_code == 200, response.text
        verify_mock.assert_awaited_once()
        candidate = verify_mock.await_args.args[0].adapter
        assert candidate is not adapter
        assert candidate.config.base_url == requested_url
        assert candidate.config.provider == "deepseek"
        assert candidate.config.provider_profile == "deepseek"
        assert candidate.config.chat_path == "/custom/chat/completions"
        assert candidate._key_pool.snapshot_keys() == ["example-candidate-fixture"]
        expected_endpoint = route_id if destination == "same" else f"{model_id}:deepseek-api"
        assert candidate.config.endpoint_id == expected_endpoint
        if destination == "registered":
            assert candidate.config.reasoning_effort_preset_map == {"high": "xhigh"}
    assert route_executor.routes[model_id].adapters[0][0] is adapter
    op_store.upsert_provider_route_config.assert_not_awaited()
    assert (
        client.app.state.services.model_router_registry.get_router("minimax-fast") is fake_routewise
    )


@pytest.mark.asyncio
async def test_put_provider_route_verify_failure_does_not_apply(admin_client):
    client, op_store, route_executor, fake_routewise, verify_mock = admin_client
    before_bundle = client.app.state.services.live_routing_table.resolve("minimax-fast")
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    verify_mock.side_effect = HTTPException(status_code=400, detail="Provider verification failed")

    response = await client.put(
        "/admin/routing/provider-routes/minimax-fast/minimax-fast:featherless-api",
        json={
            "upstream_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "minimax/minimax-m2.5",
        },
        headers=AUTH,
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Provider verification failed"
    op_store.upsert_provider_route_config.assert_not_awaited()
    current_adapter = route_executor.routes["minimax-fast"].raw_adapters[1][0]
    assert current_adapter.config.provider == "featherless"
    assert client.app.state.services.live_routing_table.resolve("minimax-fast") is before_bundle
    assert (
        client.app.state.services.model_router_registry.get_router("minimax-fast") is fake_routewise
    )


@pytest.mark.parametrize(
    "base_url",
    [
        pytest.param("http://169.254.169.254/latest", id="metadata-address"),
        pytest.param("https://evil.example/v1", id="name-resolving-to-metadata"),
    ],
)
@pytest.mark.asyncio
async def test_put_provider_route_rejects_a_metadata_base_url(admin_client, monkeypatch, base_url):
    client, op_store, route_executor, fake_routewise, verify_mock = admin_client
    before_bundle = client.app.state.services.live_routing_table.resolve("minimax-fast")
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    # Every name resolves to the metadata address; an address is not looked up.
    monkeypatch.setattr(
        provider_routes.socket,
        "getaddrinfo",
        lambda _host, port, **_kwargs: [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                ("169.254.169.254", port or 443),
            )
        ],
    )

    response = await client.put(
        "/admin/routing/provider-routes/minimax-fast/minimax-fast:featherless-api",
        json={
            "upstream_provider": "parasail",
            "base_url": base_url,
            "api_key_id": "db-openrouter",
            "provider_model_id": "minimax/minimax-m2.5",
        },
        headers=AUTH,
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "base_url host is not allowed"
    verify_mock.assert_not_awaited()
    op_store.upsert_provider_route_config.assert_not_awaited()
    current_adapter = route_executor.routes["minimax-fast"].raw_adapters[1][0]
    assert current_adapter.config.provider == "featherless"
    assert client.app.state.services.live_routing_table.resolve("minimax-fast") is before_bundle
    assert (
        client.app.state.services.model_router_registry.get_router("minimax-fast") is fake_routewise
    )


@pytest.mark.asyncio
async def test_put_provider_route_rejects_duplicate_route_id(admin_client):
    client, op_store, route_executor, fake_routewise, verify_mock = admin_client
    before_bundle = client.app.state.services.live_routing_table.resolve("minimax-fast")
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    duplicate = _compat_adapter(
        provider="chutes",
        endpoint_id="minimax-fast:chutes-api",
        base_url="https://llm2.chutes.ai/v1",
        provider_model_id="MiniMaxAI/MiniMax-M2.5-TEE",
        provider_type="quota",
        quota_pool="chutes-minimax-fast-daily-duplicate",
        quota_source={
            "provider": "chutes",
            "usage_label": "Daily requests duplicate",
            "unit": "requests",
        },
        quota={"limit": 5000},
    )
    route = route_executor.routes["minimax-fast"]
    route.raw_adapters.append((duplicate, 1.0, "minimax-fast:chutes-api"))

    response = await client.put(
        "/admin/routing/provider-routes/minimax-fast/minimax-fast:chutes-api",
        json={
            "upstream_provider": "openrouter",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "minimax/minimax-m2.5",
        },
        headers=AUTH,
    )

    assert response.status_code == 409
    assert "duplicate provider route id" in response.json()["detail"]
    verify_mock.assert_not_awaited()
    op_store.upsert_provider_route_config.assert_not_awaited()
    assert client.app.state.services.live_routing_table.resolve("minimax-fast") is before_bundle
    assert (
        client.app.state.services.model_router_registry.get_router("minimax-fast") is fake_routewise
    )


@pytest.mark.asyncio
async def test_runtime_candidate_pricing_schedule_survives_restart(admin_client, caplog):
    """A runtime route on a scheduled YAML model prices the same before and after a restart.

    ``upsert_provider_route_candidate`` persists no schedule, but restore for a
    model the router already knows re-runs ``_prepare_route_candidate``, which
    re-clones the YAML template. Inheriting the template schedule is therefore
    what keeps the freshly created route and the rehydrated one in agreement —
    dropping it at creation would make the live route ignore the provider's
    time-of-day pricing that its YAML sibling still honors.
    """
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.list_provider_keys_full.return_value = ["minimax-db-key-1234567890"]
    schedule = PricingSchedule.from_raw(
        {
            "effective_at": "2026-08-16T16:00:00Z",
            "timezone": "UTC",
            "weekdays": [1, 2, 3, 4, 5],
            "excluded_dates": ["2026-08-18"],
            "default": {"prompt": "0.22", "completion": "0.66"},
            "windows": [{"start": "01:00", "end": "04:00", "pricing": {"prompt": "0.44"}}],
        }
    )
    for entry in route_executor.routes["minimax-fast"].raw_adapters:
        entry[0].config.pricing_schedule = schedule
    catalog_entries = list(route_executor.routes["minimax-fast"].raw_adapters)
    _resync_catalog_seeds(client.app.state.services)

    response = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "on_demand",
            "upstream_provider": "minimax",
            "base_url": "https://api.minimax.io/v1",
            "provider_model_id": "MiniMax-M2.5",
            "weight": 2.0,
        },
        headers=AUTH,
    )
    assert response.status_code == 200, response.text
    created_adapter = _live_route(client, "minimax-fast").raw_adapters[-1][0]
    assert created_adapter.config.route_metadata["runtime_candidate"] is True

    persisted = op_store.upsert_provider_route_candidate.await_args.args
    route_id = persisted[1]
    op_store.list_all_provider_route_candidates.return_value = [
        {
            "model_id": "minimax-fast",
            "route_id": route_id,
            "route_type": persisted[2],
            "provider": persisted[3],
            "openrouter_sort": persisted[4],
            "base_url": persisted[5],
            "api_key_id": persisted[6],
            "provider_model_id": persisted[7],
            "quota_limit": persisted[8],
            "concurrency_limit": persisted[9],
            "weight": persisted[10],
            "pricing": persisted[11],
            "capabilities": persisted[12],
            "updated_at": NOW,
            "updated_by": "127.0.0.1",
        }
    ]
    restarted_router = FixedRouter()
    restarted_router.register_route(
        "minimax-fast",
        [(adapter, weight) for adapter, weight, _eid in catalog_entries],
    )
    services = AppServices(
        router=restarted_router,
        model_router_registry=_real_registry(restarted_router),
        operational_store=op_store,
        db_pools=MagicMock(),
        log_store=MagicMock(),
    )
    assert all(
        entry[2] != route_id for entry in restarted_router.routes["minimax-fast"].raw_adapters
    )

    with caplog.at_level(logging.WARNING):
        await _reconcile_cold_start(services, op_store)

    assert "Skipping invalid runtime candidate" not in caplog.text
    restored_adapter = next(
        entry[0]
        for entry in _live_route(services, "minimax-fast").raw_adapters
        if entry[2] == route_id
    )
    assert restored_adapter is not created_adapter
    assert restored_adapter.config.pricing == created_adapter.config.pricing
    assert restored_adapter.config.pricing_schedule == created_adapter.config.pricing_schedule
    assert restored_adapter.config.pricing_schedule == schedule
    assert effective_pricing(restored_adapter.config, at=_PEAK_INSTANT) == effective_pricing(
        created_adapter.config, at=_PEAK_INSTANT
    )
    assert (
        effective_pricing(restored_adapter.config, at=datetime(2026, 8, 18, 2, tzinfo=UTC))[
            "prompt"
        ]
        == "0.22"
    )


@pytest.mark.asyncio
async def test_post_provider_route_candidate_adds_openrouter_concurrency_route(admin_client):
    client, op_store, _route_executor, fake_routewise, verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    op_store.list_provider_keys.return_value = [
        ProviderKeyRow(
            id="db-openrouter",
            provider="openrouter",
            key_prefix="openrou...7890",
            label="staging",
            status="active",
            created_at=NOW,
        )
    ]

    response = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "concurrency",
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "minimax/minimax-m2.5",
            "concurrency_limit": 2,
            "weight": 1.0,
        },
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["source"] == "runtime"
    assert payload["route_id"] == "minimax-fast:openrouter[parasail]-api"
    assert payload["route_type"] == "concurrency"
    assert payload["upstream_provider"] == "openrouter"
    assert payload["openrouter_provider"] == "parasail"
    assert payload["quota_limit"] is None
    assert payload["concurrency_limit"] == 2
    op_store.upsert_provider_route_candidate.assert_awaited_once_with(
        "minimax-fast",
        "minimax-fast:openrouter[parasail]-api",
        "concurrency",
        "openrouter[parasail]",
        None,
        "https://openrouter.ai/api/v1",
        "db-openrouter",
        "minimax/minimax-m2.5",
        None,
        2,
        1.0,
        None,
        RUNTIME_CAPABILITIES,
        "admin-token",
        deployment_type="provider_api",
        deployment_type_inferred=True,
    )
    verify_mock.assert_awaited_once()

    runtime_adapter = _live_route(client, "minimax-fast").raw_adapters[-1][0]
    assert runtime_adapter.config.provider == "openrouter"
    assert runtime_adapter.config.openrouter_pinned_provider == "parasail"
    assert runtime_adapter.config.provider_type == "concurrency"
    assert runtime_adapter.config.concurrency_pool == (
        "minimax-fast:openrouter[parasail]-api:runtime-concurrency"
    )
    assert runtime_adapter.config.concurrency == {"limit": 2}
    assert runtime_adapter.config.route_metadata["runtime_candidate"] is True
    assert runtime_adapter.config.route_metadata["route_provider"] == "openrouter[parasail]"
    published_router = _live_router(client, "minimax-fast")
    assert isinstance(published_router, RouteWiseRouter)
    assert published_router is not fake_routewise


@pytest.mark.asyncio
async def test_post_provider_route_candidate_rejects_unpinned_openrouter_concurrency(
    admin_client,
):
    client, op_store, _route_executor, _fake_routewise, verify_mock = admin_client

    response = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "concurrency",
            "upstream_provider": "openrouter",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "minimax/minimax-m2.5",
            "concurrency_limit": 2,
            "weight": 1.0,
        },
        headers=AUTH,
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == (
        "openrouter concurrency routes require openrouter_provider"
    )
    op_store.upsert_provider_route_candidate.assert_not_awaited()
    verify_mock.assert_not_awaited()


class _CandidateTable:
    """Stateful stand-in for the candidate and weight-override tables.

    The fixture's store is a bare mock, but an edit reads the row it replaces
    and writes it back by compare-and-swap, so these tests need rows that
    persist between calls and answer the way PostgresOperationalStore does.
    """

    def __init__(self, op_store) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.weights: dict[tuple[str, str], float] = {}
        self._tick = 0
        op_store.upsert_provider_route_candidate = AsyncMock(side_effect=self.upsert)
        op_store.update_provider_route_candidate = AsyncMock(side_effect=self.update)
        op_store.list_provider_route_candidates_for_model = AsyncMock(
            side_effect=self.list_for_model
        )
        op_store.list_all_provider_route_candidates = AsyncMock(side_effect=self.list_all)
        op_store.delete_provider_route_candidate_with_config = AsyncMock(side_effect=self.delete)

    def _now(self) -> datetime:
        self._tick += 1
        return NOW.replace(microsecond=self._tick)

    async def upsert(
        self,
        model_id,
        route_id,
        route_type,
        provider,
        openrouter_sort,
        base_url,
        api_key_id,
        provider_model_id,
        quota_limit,
        concurrency_limit,
        weight,
        pricing,
        capabilities,
        updated_by,
        deployment_type=None,
        endpoint_id=None,
        deployment_type_inferred=False,
    ) -> None:
        stored = self.rows.get((model_id, route_id), {})
        resolved_deployment, resolved_inferred = provider_routes.resolve_deployment_classification(
            deployment_type, base_url, inferred=deployment_type_inferred
        )
        self.rows[(model_id, route_id)] = {
            "model_id": model_id,
            "route_id": route_id,
            "route_type": route_type,
            "provider": provider,
            "openrouter_sort": openrouter_sort,
            "base_url": base_url,
            "api_key_id": api_key_id,
            "provider_model_id": provider_model_id,
            "quota_limit": quota_limit,
            "concurrency_limit": concurrency_limit,
            "weight": weight,
            "pricing": json.dumps(pricing) if pricing is not None else None,
            "capabilities": (
                json.dumps(capabilities) if capabilities is not None else stored.get("capabilities")
            ),
            "deployment_type": resolved_deployment,
            "deployment_type_inferred": resolved_inferred,
            "endpoint_id": endpoint_id,
            "created_at": stored.get("created_at", NOW),
            "updated_at": self._now(),
            "updated_by": updated_by,
        }

    async def update(
        self,
        model_id,
        route_id,
        *,
        expected_updated_at,
        provider,
        openrouter_sort,
        base_url,
        api_key_id,
        provider_model_id,
        quota_limit,
        concurrency_limit,
        pricing,
        deployment_type,
        endpoint_id,
        previous_endpoint_id,
        updated_by,
        deployment_type_inferred=False,
    ):
        row = self.rows.get((model_id, route_id))
        if row is None or row["updated_at"] != expected_updated_at:
            return None
        resolved_deployment, resolved_inferred = provider_routes.resolve_deployment_classification(
            deployment_type, base_url, inferred=deployment_type_inferred
        )
        row.update(
            provider=provider,
            openrouter_sort=openrouter_sort,
            base_url=base_url,
            api_key_id=api_key_id,
            provider_model_id=provider_model_id,
            quota_limit=quota_limit,
            concurrency_limit=concurrency_limit,
            pricing=json.dumps(pricing) if pricing is not None else None,
            deployment_type=resolved_deployment,
            deployment_type_inferred=resolved_inferred,
            endpoint_id=endpoint_id,
            updated_at=self._now(),
            updated_by=updated_by,
        )
        new_endpoint_id = endpoint_id or route_id
        if new_endpoint_id != previous_endpoint_id:
            self.weights.pop((model_id, new_endpoint_id), None)
            weight = self.weights.pop((model_id, previous_endpoint_id), None)
            if weight is not None:
                self.weights[(model_id, new_endpoint_id)] = weight
        return row["updated_at"]

    async def list_for_model(self, model_id):
        return [dict(row) for key, row in sorted(self.rows.items()) if key[0] == model_id]

    async def list_all(self):
        return [dict(row) for _key, row in sorted(self.rows.items())]

    async def delete(self, model_id, route_id):
        return self.rows.pop((model_id, route_id), None) is not None

    def row(self, model_id: str, route_id: str) -> dict[str, Any]:
        return dict(self.rows[(model_id, route_id)])


MINIMAX_ROUTE_ID = "minimax-fast:minimax-api"
PARASAIL_ENDPOINT_ID = "minimax-fast:openrouter[parasail]-api"
OPENROUTER_PARASAIL_TARGET = {
    "upstream_provider": "openrouter",
    "openrouter_provider": "parasail",
    "base_url": "https://openrouter.ai/api/v1",
    "api_key_id": "db-openrouter",
    "provider_model_id": "minimax/minimax-m2.5",
}


def _attach_weight_resolver(client, route_executor, table: _CandidateTable):
    """Give the app a real weight-override resolver whose store is ``table``."""
    from serving.config.weight_overrides import WeightOverrideResolver

    async def _all_weights():
        return [
            {"model_id": model_id, "endpoint_id": endpoint_id, "weight": weight}
            for (model_id, endpoint_id), weight in table.weights.items()
        ]

    async def _model_weights(model_id: str):
        return [
            {"model_id": mid, "endpoint_id": endpoint_id, "weight": weight}
            for (mid, endpoint_id), weight in table.weights.items()
            if mid == model_id
        ]

    store = SimpleNamespace(list_all_weight_overrides=AsyncMock(side_effect=_all_weights))
    op_store = client.app.state.services.operational_store
    if op_store is not None:
        op_store.list_all_weight_overrides = AsyncMock(side_effect=_all_weights)
        op_store.list_weight_overrides_for_model = AsyncMock(side_effect=_model_weights)
    resolver = WeightOverrideResolver(store)
    client.app.state.services.weight_override_resolver = resolver
    route_executor.weight_override_resolver = resolver
    return resolver


async def _add_minimax_runtime_route(client, op_store, **overrides) -> dict[str, Any]:
    op_store.list_provider_keys_full.return_value = ["minimax-db-key-1234567890"]
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    body = {
        "capabilities": RUNTIME_CAPABILITIES,
        "route_type": "on_demand",
        "upstream_provider": "minimax",
        "base_url": "https://api.minimax.io/v1",
        "provider_model_id": "MiniMax-M2.5",
        "weight": 2.0,
    }
    body.update(overrides)
    response = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json=body,
        headers=AUTH,
    )
    assert response.status_code == 200, response.text
    return response.json()


def _live_entry(route_executor, route_id: str, model_id: str = "minimax-fast"):
    entries = _live_route(route_executor, model_id).raw_adapters
    for index, (adapter, weight, endpoint_id) in enumerate(entries):
        if adapter.config.route_metadata.get("route_id") == route_id:
            return index, adapter, weight, endpoint_id
    raise AssertionError(f"route {route_id} is not live")


async def _patch_candidate(client, route_id: str, body: dict, model_id: str = "minimax-fast"):
    return await client.patch(
        f"/admin/routing/provider-route-candidates/{model_id}/{route_id}",
        json=body,
        headers=AUTH,
    )


@pytest.mark.asyncio
async def test_patch_provider_route_candidate_updates_openrouter_concurrency_limit(
    admin_client,
):
    client, op_store, route_executor, _fake_routewise, verify_mock = admin_client
    table = _CandidateTable(op_store)
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    create_response = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "concurrency",
            **OPENROUTER_PARASAIL_TARGET,
            "concurrency_limit": 2,
            "weight": 1.0,
        },
        headers=AUTH,
    )
    assert create_response.status_code == 200, create_response.text
    before_bundle = client.app.state.services.live_routing_table.resolve("minimax-fast")
    verify_mock.reset_mock()
    created_at = table.row("minimax-fast", PARASAIL_ENDPOINT_ID)["updated_at"]

    # The inline limit editor still sends the limit alone.
    response = await _patch_candidate(client, PARASAIL_ENDPOINT_ID, {"concurrency_limit": 4})

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["route_type"] == "concurrency"
    assert payload["openrouter_provider"] == "parasail"
    assert payload["concurrency_limit"] == 4
    assert payload["endpoint_id"] == PARASAIL_ENDPOINT_ID
    # In place: one UPDATE of the existing row, no delete and re-create.
    op_store.update_provider_route_candidate.assert_awaited_once()
    op_store.delete_provider_route_candidate_with_config.assert_not_awaited()
    row = table.row("minimax-fast", PARASAIL_ENDPOINT_ID)
    assert row["concurrency_limit"] == 4
    assert row["updated_at"] > created_at
    assert row["provider"] == "openrouter[parasail]"
    assert row["api_key_id"] == "db-openrouter"
    # The route keeps the capabilities it declared when it was added.
    assert json.loads(row["capabilities"]) == RUNTIME_CAPABILITIES
    assert payload["capabilities"] == _served(RUNTIME_CAPABILITIES)
    # A limit does not change where requests go, so nothing is sent upstream.
    verify_mock.assert_not_awaited()
    _index, runtime_adapter, _weight, _endpoint = _live_entry(route_executor, PARASAIL_ENDPOINT_ID)
    assert runtime_adapter.config.concurrency == {"limit": 4}
    assert runtime_adapter.config.concurrency_pool == (
        f"{PARASAIL_ENDPOINT_ID}:runtime-concurrency"
    )
    assert client.app.state.services.live_routing_table.resolve("minimax-fast") is not before_bundle


@pytest.mark.asyncio
async def test_patch_provider_route_candidate_rejects_config_route(admin_client):
    client, op_store, route_executor, _fake_routewise, verify_mock = admin_client
    _CandidateTable(op_store)

    response = await _patch_candidate(
        client, "minimax-fast:featherless-api", {"concurrency_limit": 4}
    )

    assert response.status_code == 400, response.text
    assert response.json()["detail"] == (
        "Only runtime-added provider routes can be edited as candidates"
    )
    op_store.update_provider_route_candidate.assert_not_awaited()
    verify_mock.assert_not_awaited()
    featherless_adapter = route_executor.routes["minimax-fast"].raw_adapters[1][0]
    assert featherless_adapter.config.concurrency == {"limit": 1}


@pytest.mark.asyncio
async def test_runtime_route_edit_retargets_in_place_and_keeps_identity_and_weight(
    admin_client,
):
    """Moving a runtime route keeps its route id, position and weight, and survives a restart."""
    client, op_store, route_executor, _fake_routewise, verify_mock = admin_client
    catalog_entries = list(route_executor.routes["minimax-fast"].raw_adapters)
    table = _CandidateTable(op_store)
    resolver = _attach_weight_resolver(client, route_executor, table)
    await _add_minimax_runtime_route(client, op_store)
    index, old_adapter, _weight, old_endpoint_id = _live_entry(route_executor, MINIMAX_ROUTE_ID)
    assert old_endpoint_id == MINIMAX_ROUTE_ID
    # An admin-set runtime weight for the route, keyed by its endpoint id.
    table.weights[("minimax-fast", MINIMAX_ROUTE_ID)] = 5.0
    resolver.set_override("minimax-fast", MINIMAX_ROUTE_ID, 5.0)
    verify_mock.reset_mock()
    before_bundle = client.app.state.services.live_routing_table.resolve("minimax-fast")
    openrouter_pools = len(dynamic_keys.get_pools_for_provider("openrouter"))

    response = await _patch_candidate(
        client,
        MINIMAX_ROUTE_ID,
        {**OPENROUTER_PARASAIL_TARGET, "deployment_type": "provider_api"},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["route_id"] == MINIMAX_ROUTE_ID
    assert payload["endpoint_id"] == PARASAIL_ENDPOINT_ID
    assert payload["source"] == "runtime"
    assert payload["upstream_provider"] == "openrouter"
    assert payload["openrouter_provider"] == "parasail"
    assert payload["key_provider"] == "openrouter"
    assert payload["api_key_id"] == "db-openrouter"
    assert payload["yaml_weight"] == 2.0
    assert payload["effective_weight"] == 5.0
    assert payload["deployment_type"] == "provider_api"
    verify_mock.assert_awaited_once()

    new_index, new_adapter, raw_weight, endpoint_id = _live_entry(route_executor, MINIMAX_ROUTE_ID)
    assert new_index == index
    assert new_adapter is not old_adapter
    assert raw_weight == 2.0
    assert endpoint_id == PARASAIL_ENDPOINT_ID
    assert new_adapter.config.endpoint_id == PARASAIL_ENDPOINT_ID
    assert new_adapter.config.openrouter_pinned_provider == "parasail"
    assert new_adapter.config.pricing == OPENROUTER_PARASAIL_PRICING
    assert new_adapter.config.route_metadata["runtime_candidate"] is True
    assert new_adapter.config.route_metadata["api_key_id"] == "db-openrouter"
    assert len(dynamic_keys.get_pools_for_provider("openrouter")) == openrouter_pools + 1
    assert client.app.state.services.live_routing_table.resolve("minimax-fast") is not before_bundle

    row = table.row("minimax-fast", MINIMAX_ROUTE_ID)
    assert row["provider"] == "openrouter[parasail]"
    assert row["endpoint_id"] == PARASAIL_ENDPOINT_ID
    assert row["api_key_id"] == "db-openrouter"
    assert row["deployment_type"] == "provider_api"
    assert row["weight"] == 2.0
    assert table.weights == {("minimax-fast", PARASAIL_ENDPOINT_ID): 5.0}
    assert resolver.get_snapshot_for_model("minimax-fast") == {PARASAIL_ENDPOINT_ID: 5.0}

    provider_routes.log_admin_action.assert_awaited()
    audit = provider_routes.log_admin_action.await_args.kwargs
    action, details = audit["action"], audit["details"]
    assert action == "routing.provider_routes.candidate.update"
    # A route belongs to its model: the model is the typed target, never a user.
    assert audit["target"] == AuditTarget.model("minimax-fast")
    assert audit["target"].user_id is None
    assert details["old_endpoint_id"] == MINIMAX_ROUTE_ID
    assert details["endpoint_id"] == PARASAIL_ENDPOINT_ID
    assert details["old_upstream_provider"] == "minimax"
    assert details["upstream_provider"] == "openrouter[parasail]"

    # Restart: rebuild on a fresh process from the catalog baseline + stored row.
    restarted_router = FixedRouter()
    restarted_router.register_route(
        "minimax-fast",
        [(adapter, weight) for adapter, weight, _eid in catalog_entries],
    )
    restarted_services = AppServices(
        router=restarted_router,
        model_router_registry=_real_registry(restarted_router),
        operational_store=op_store,
    )
    await _reconcile_cold_start(restarted_services, op_store)

    _index, restored, restored_weight, restored_endpoint = _live_entry(
        restarted_services, MINIMAX_ROUTE_ID
    )
    assert restored is not new_adapter
    assert restored_endpoint == PARASAIL_ENDPOINT_ID
    assert restored_weight == 2.0
    for field in (
        "provider",
        "base_url",
        "provider_model_id",
        "endpoint_id",
        "deployment_type",
        "pricing",
        "openrouter_pinned_provider",
    ):
        assert getattr(restored.config, field) == getattr(new_adapter.config, field), field
    assert restored.config.route_metadata["route_id"] == MINIMAX_ROUTE_ID


@pytest.mark.asyncio
async def test_runtime_route_edit_save_failure_leaves_the_live_route(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    table = _CandidateTable(op_store)
    await _add_minimax_runtime_route(client, op_store)
    before_row = table.row("minimax-fast", MINIMAX_ROUTE_ID)
    before_entries = list(route_executor.routes["minimax-fast"].raw_adapters)
    before_bundle = client.app.state.services.live_routing_table.resolve("minimax-fast")
    provider_routes.log_admin_action.reset_mock()
    op_store.update_provider_route_candidate.side_effect = RuntimeError("database unavailable")

    with pytest.raises(RuntimeError, match="database unavailable"):
        await _patch_candidate(client, MINIMAX_ROUTE_ID, OPENROUTER_PARASAIL_TARGET)

    assert table.row("minimax-fast", MINIMAX_ROUTE_ID) == before_row
    assert route_executor.routes["minimax-fast"].raw_adapters == before_entries
    assert client.app.state.services.live_routing_table.resolve("minimax-fast") is before_bundle
    # The upstream check that ran is audited; the edit that failed is not.
    assert _audited_actions() == ["routing.provider_routes.verify"]


@pytest.mark.asyncio
async def test_runtime_route_edit_live_failure_restores_the_row_and_weight(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    table = _CandidateTable(op_store)
    resolver = _attach_weight_resolver(client, route_executor, table)
    await _add_minimax_runtime_route(client, op_store)
    table.weights[("minimax-fast", MINIMAX_ROUTE_ID)] = 5.0
    resolver.set_override("minimax-fast", MINIMAX_ROUTE_ID, 5.0)
    table.row("minimax-fast", MINIMAX_ROUTE_ID)
    before_entries = list(route_executor.routes["minimax-fast"].raw_adapters)
    openrouter_pools = len(dynamic_keys.get_pools_for_provider("openrouter"))
    provider_routes.log_admin_action.reset_mock()
    _fail_next_publish(client.app.state.services)

    response = await _patch_candidate(client, MINIMAX_ROUTE_ID, OPENROUTER_PARASAIL_TARGET)
    assert response.status_code == 503
    assert "Configuration was saved" in response.json()["detail"]
    assert "queued for retry" in response.json()["detail"]

    committed_row = table.row("minimax-fast", MINIMAX_ROUTE_ID)
    assert committed_row["provider"] == "openrouter[parasail]"
    assert committed_row["provider_model_id"] == OPENROUTER_PARASAIL_TARGET["provider_model_id"]
    assert resolver.get_snapshot_for_model("minimax-fast") == {MINIMAX_ROUTE_ID: 5.0}
    assert route_executor.routes["minimax-fast"].raw_adapters == before_entries
    assert len(dynamic_keys.get_pools_for_provider("openrouter")) == openrouter_pools
    assert op_store.update_provider_route_candidate.await_count == 1
    assert "minimax-fast" in client.app.state.services.routing_retry_models
    assert _audited_actions() == [
        "routing.provider_routes.verify",
        "routing.provider_routes.candidate.update",
    ]
    assert (
        provider_routes.log_admin_action.await_args_list[-1].kwargs["details"]["refresh_pending"]
        is True
    )

    # Retry converges live routing to the committed DB state cleanly.
    await client.app.state.services.routing_reconciler.reconcile_model(
        "minimax-fast", op_store=op_store
    )
    assert (
        _live_entry(route_executor, MINIMAX_ROUTE_ID)[1].config.openrouter_pinned_provider
        == "parasail"
    )


@pytest.mark.asyncio
async def test_runtime_route_edit_refuses_another_routes_endpoint(admin_client):
    """Moving onto an endpoint another route of the model uses would merge their state."""
    client, op_store, _route_executor, _fake_routewise, verify_mock = admin_client
    table = _CandidateTable(op_store)
    await _add_minimax_runtime_route(client, op_store)
    before_row = table.row("minimax-fast", MINIMAX_ROUTE_ID)
    verify_mock.reset_mock()

    response = await _patch_candidate(
        client,
        MINIMAX_ROUTE_ID,
        {
            "upstream_provider": "featherless",
            "base_url": "https://api.featherless.ai/v1",
            "provider_model_id": "MiniMaxAI/MiniMax-M2.5",
        },
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "another route of this model already uses endpoint id 'minimax-fast:featherless-api'"
    )
    verify_mock.assert_not_awaited()
    assert table.row("minimax-fast", MINIMAX_ROUTE_ID) == before_row


@pytest.mark.asyncio
async def test_new_route_cannot_take_an_edited_routes_endpoint(admin_client):
    """A route added later is refused the endpoint id an edited route moved onto."""
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    _CandidateTable(op_store)
    await _add_minimax_runtime_route(client, op_store)
    moved = await _patch_candidate(client, MINIMAX_ROUTE_ID, OPENROUTER_PARASAIL_TARGET)
    assert moved.status_code == 200, moved.text

    response = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "on_demand",
            **OPENROUTER_PARASAIL_TARGET,
            "weight": 1.0,
        },
        headers=AUTH,
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "provider route already exists"


@pytest.mark.asyncio
async def test_runtime_route_edit_refuses_a_row_changed_by_another_process(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    table = _CandidateTable(op_store)
    await _add_minimax_runtime_route(client, op_store)
    before_entries = list(route_executor.routes["minimax-fast"].raw_adapters)
    # Another gateway process moved the route; this one still serves the old copy.
    table.rows[("minimax-fast", MINIMAX_ROUTE_ID)]["provider_model_id"] = "MiniMax-M2.7"

    response = await _patch_candidate(client, MINIMAX_ROUTE_ID, {"deployment_type": "self_hosted"})

    assert response.status_code == 409, response.text
    assert "changed from another gateway process" in response.json()["detail"]
    op_store.update_provider_route_candidate.assert_not_awaited()
    assert table.row("minimax-fast", MINIMAX_ROUTE_ID)["provider_model_id"] == "MiniMax-M2.7"
    assert route_executor.routes["minimax-fast"].raw_adapters == before_entries


@pytest.mark.asyncio
async def test_runtime_route_edit_loses_a_compare_and_swap_race(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    table = _CandidateTable(op_store)
    await _add_minimax_runtime_route(client, op_store)
    before_entries = list(route_executor.routes["minimax-fast"].raw_adapters)
    before_bundle = client.app.state.services.live_routing_table.resolve("minimax-fast")

    async def concurrent_write(*_args, **_kwargs):
        # Another writer landed between this edit's read and its write.
        return None

    op_store.update_provider_route_candidate.side_effect = concurrent_write

    response = await _patch_candidate(client, MINIMAX_ROUTE_ID, OPENROUTER_PARASAIL_TARGET)

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "provider route candidate changed concurrently; reload and retry"
    )
    assert route_executor.routes["minimax-fast"].raw_adapters == before_entries
    assert client.app.state.services.live_routing_table.resolve("minimax-fast") is before_bundle
    assert table.row("minimax-fast", MINIMAX_ROUTE_ID)["provider"] == "minimax"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "status", "detail"),
    [
        (
            {**OPENROUTER_PARASAIL_TARGET, "base_url": "http://169.254.169.254/v1"},
            422,
            "base_url host is not allowed",
        ),
        (
            {
                "upstream_provider": "minimax",
                "base_url": "https://openrouter.ai/api/v1",
                "provider_model_id": "MiniMax-M2.5",
            },
            422,
            "base_url host belongs to provider 'openrouter', not 'minimax'",
        ),
        (
            {
                "upstream_provider": "minimax",
                "base_url": "https://api.minimax.io/v1",
                "api_key_id": "db-openrouter",
                "provider_model_id": "MiniMax-M2.5",
            },
            400,
            "Provider key belongs to 'openrouter', expected 'minimax'",
        ),
        ({"quota_limit": 10}, 422, "quota_limit is only valid for quota routes"),
        (
            {"base_url": "https://api.minimax.io/v2"},
            422,
            "upstream_provider is required to change a route's target",
        ),
        (
            {"upstream_provider": "minimax", "base_url": "https://api.minimax.io/v1"},
            422,
            "base_url and provider_model_id are required with upstream_provider",
        ),
    ],
    ids=[
        "metadata-host",
        "other-providers-host",
        "other-providers-key",
        "limit-type",
        "partial",
        "incomplete-target",
    ],
)
async def test_runtime_route_edit_validates_on_the_server(admin_client, body, status, detail):
    client, op_store, _route_executor, _fake_routewise, verify_mock = admin_client
    table = _CandidateTable(op_store)
    await _add_minimax_runtime_route(client, op_store)
    before_row = table.row("minimax-fast", MINIMAX_ROUTE_ID)
    verify_mock.reset_mock()

    response = await _patch_candidate(client, MINIMAX_ROUTE_ID, body)

    assert response.status_code == status, response.text
    assert response.json()["detail"] == detail
    verify_mock.assert_not_awaited()
    op_store.update_provider_route_candidate.assert_not_awaited()
    assert table.row("minimax-fast", MINIMAX_ROUTE_ID) == before_row


@pytest.mark.asyncio
async def test_runtime_route_edit_requires_admin(admin_client):
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    _CandidateTable(op_store)
    await _add_minimax_runtime_route(client, op_store)

    response = await client.patch(
        f"/admin/routing/provider-route-candidates/minimax-fast/{MINIMAX_ROUTE_ID}",
        json={"deployment_type": "self_hosted"},
        headers={"Authorization": "Bearer not-the-admin-token"},
    )

    assert response.status_code in {401, 403}
    op_store.update_provider_route_candidate.assert_not_awaited()


@pytest.mark.asyncio
async def test_verify_runtime_route_edit_does_not_apply(admin_client):
    """The edit form's Verify builds a runtime route's edit as Apply would, and saves nothing."""
    client, op_store, route_executor, _fake_routewise, verify_mock = admin_client
    table = _CandidateTable(op_store)
    await _add_minimax_runtime_route(client, op_store)
    before_row = table.row("minimax-fast", MINIMAX_ROUTE_ID)
    before_entries = list(route_executor.routes["minimax-fast"].raw_adapters)
    before_bundle = client.app.state.services.live_routing_table.resolve("minimax-fast")
    verify_mock.reset_mock()

    response = await client.post(
        f"/admin/routing/provider-route-verifications/minimax-fast/{MINIMAX_ROUTE_ID}",
        json=OPENROUTER_PARASAIL_TARGET,
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True}
    verify_mock.assert_awaited_once()
    (candidate,) = verify_mock.await_args.args
    assert candidate.adapter.config.openrouter_pinned_provider == "parasail"
    assert candidate.endpoint_id == PARASAIL_ENDPOINT_ID
    assert candidate.route_id == MINIMAX_ROUTE_ID
    op_store.update_provider_route_candidate.assert_not_awaited()
    assert table.row("minimax-fast", MINIMAX_ROUTE_ID) == before_row
    assert route_executor.routes["minimax-fast"].raw_adapters == before_entries
    assert client.app.state.services.live_routing_table.resolve("minimax-fast") is before_bundle


@pytest.mark.asyncio
async def test_post_provider_route_candidate_rejects_resource_route_for_fixed_model(admin_client):
    client, op_store, route_executor, _fake_routewise, verify_mock = admin_client
    adapter = _compat_adapter(
        model_id="fixed-only",
        provider="openrouter",
        endpoint_id="fixed-only:openrouter-api",
        base_url="https://openrouter.ai/api/v1",
        provider_model_id="minimax/minimax-m2.5",
    )
    route_executor.register_route("fixed-only", [(adapter, 1.0)])

    strategy_response = await client.patch(
        "/admin/routing/provider-route-strategies/fixed-only",
        json={"strategy": "fixed"},
        headers=AUTH,
    )
    assert strategy_response.status_code == 200, strategy_response.text
    op_store.upsert_provider_route_candidate.reset_mock()
    op_store.set_setting.reset_mock()

    response = await client.post(
        "/admin/routing/provider-route-candidates/fixed-only",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "concurrency",
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "minimax/minimax-m2.5",
            "concurrency_limit": 2,
            "weight": 1.0,
        },
        headers=AUTH,
    )

    assert response.status_code == 422, response.text
    assert (
        response.json()["detail"]
        == "concurrency routes require routewise strategy (or nimbus with router_params.routewise)"
    )
    op_store.upsert_provider_route_candidate.assert_not_awaited()
    verify_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_resource_candidate_add_racing_fixed_patch_cannot_publish_invalid_pair(
    admin_client,
    monkeypatch,
):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    _register_on_demand_only_route(route_executor)
    _resync_catalog_seeds(client.app.state.services)
    op_store.get_provider_key_full.return_value = (
        "openrouter",
        "openrouter-db-key-1234567890",
    )
    candidate_persist_entered = asyncio.Event()
    release_candidate_persist = asyncio.Event()
    fixed_patch_validated = asyncio.Event()
    persisted_candidates: list[dict[str, Any]] = []

    async def block_candidate_persist(
        model_id,
        route_id,
        route_type,
        provider,
        openrouter_sort,
        base_url,
        api_key_id,
        provider_model_id,
        quota_limit,
        concurrency_limit,
        weight,
        pricing,
        capabilities,
        updated_by,
        *,
        deployment_type=None,
        deployment_type_inferred=False,
        **_kwargs,
    ) -> None:
        candidate_persist_entered.set()
        await release_candidate_persist.wait()
        persisted_candidates.append(
            {
                "model_id": model_id,
                "route_id": route_id,
                "route_type": route_type,
                "provider": provider,
                "openrouter_sort": openrouter_sort,
                "base_url": base_url,
                "api_key_id": api_key_id,
                "provider_model_id": provider_model_id,
                "quota_limit": quota_limit,
                "concurrency_limit": concurrency_limit,
                "weight": weight,
                "pricing": pricing,
                "capabilities": capabilities,
                "deployment_type": deployment_type,
                "deployment_type_inferred": deployment_type_inferred,
                "updated_at": NOW,
                "updated_by": updated_by,
            }
        )

    op_store.upsert_provider_route_candidate.side_effect = block_candidate_persist
    op_store.list_provider_route_candidates_for_model.side_effect = lambda mid: [
        row for row in persisted_candidates if row["model_id"] == mid
    ]
    op_store.list_all_provider_route_candidates.side_effect = lambda: list(persisted_candidates)
    orig_validate = ModelRouterRegistry.validate_router_strategy

    def signal_fixed_validation(self, model_id: str, strategy: str, **kwargs) -> None:
        if strategy == "fixed":
            fixed_patch_validated.set()
        orig_validate(self, model_id, strategy, **kwargs)

    monkeypatch.setattr(ModelRouterRegistry, "validate_router_strategy", signal_fixed_validation)

    add_candidate = asyncio.create_task(
        client.post(
            "/admin/routing/provider-route-candidates/on-demand-only",
            json={
                "capabilities": RUNTIME_CAPABILITIES,
                "route_type": "concurrency",
                "upstream_provider": "openrouter",
                "openrouter_provider": "parasail",
                "base_url": "https://openrouter.ai/api/v1",
                "api_key_id": "db-openrouter",
                "provider_model_id": "openai/gpt-oss-20b",
                "concurrency_limit": 2,
                "weight": 1,
            },
            headers=AUTH,
        )
    )
    await candidate_persist_entered.wait()
    switch_to_fixed = asyncio.create_task(
        client.patch(
            "/admin/routing/provider-route-strategies/on-demand-only",
            json={"strategy": "fixed"},
            headers=AUTH,
        )
    )
    await asyncio.sleep(0)

    assert not switch_to_fixed.done()
    assert not fixed_patch_validated.is_set()
    release_candidate_persist.set()
    add_response, patch_response = await asyncio.gather(add_candidate, switch_to_fixed)

    assert fixed_patch_validated.is_set()
    assert add_response.status_code == 200, add_response.text
    assert patch_response.status_code == 422, patch_response.text
    assert "fixed strategy cannot be used" in patch_response.json()["detail"]
    assert _live_strategy(client, "on-demand-only") == "routewise"
    route_types = {
        provider_routes._route_type(adapter)
        for adapter, _weight, _endpoint_id in provider_routes._raw_route_entries(
            _live_route(client, "on-demand-only")
        )
    }
    assert "concurrency" in route_types
    op_store.set_setting.assert_not_awaited()


@pytest.mark.asyncio
async def test_provider_route_candidate_accepts_numbered_env_key(admin_client, monkeypatch):
    client, op_store, _route_executor, fake_routewise, verify_mock = admin_client
    base_key = "sk-or-base111111111111111111"
    numbered_key = "sk-or-numbered222222222222"
    monkeypatch.setenv("OPENROUTER_API_KEY", base_key)
    monkeypatch.setenv("OPENROUTER_API_KEY2", numbered_key)
    monkeypatch.delenv("OPENROUTER_API_KEY3", raising=False)
    env_key_id = dynamic_keys.env_key_id(numbered_key)

    response = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "on_demand",
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": env_key_id,
            "provider_model_id": "minimax/minimax-m2.5",
            "weight": 1.5,
        },
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["source"] == "runtime"
    assert payload["upstream_provider"] == "openrouter"
    assert payload["openrouter_provider"] == "parasail"
    assert payload["api_key"]["id"] == env_key_id
    assert payload["api_key"]["source"] == "env"
    assert payload["api_key"]["key_prefix"] == provider_routes.mask_provider_key(numbered_key)
    runtime_adapter = _live_route(client, "minimax-fast").raw_adapters[-1][0]
    assert runtime_adapter.config.api_keys == [numbered_key]
    op_store.upsert_provider_route_candidate.assert_awaited_once()
    verify_mock.assert_awaited_once()
    assert _live_router(client, "minimax-fast") is not fake_routewise


@pytest.fixture
def single_static_key_route(admin_client):
    _client, op_store, executor, _router, _verify = admin_client
    provider = "static-service"
    key = "static-service-test-key-1234567890"
    provider_registry.register_provider_definition(
        RuntimeProviderDefinition(
            provider=provider,
            display_name="Static service",
            adapter_kind="openai_compat",
            default_base_url="https://static.example.test/v1",
        )
    )
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="static-model",
            name="Static model",
            provider=provider,
            endpoint_id="static-model:static-api",
            base_url="https://static.example.test/v1",
            api_key=key,
        )
    )
    assert adapter._key_pool is None
    executor.register_route("static-model", [(adapter, 1.0)])
    dynamic_keys.register_adapter_for_provider(provider, adapter)
    op_store.list_provider_env_key_min_roles = AsyncMock(return_value={})
    op_store.list_provider_key_min_roles = AsyncMock(return_value={})
    op_store.list_provider_key_values = AsyncMock(return_value={})
    op_store.list_provider_env_key_reservations = AsyncMock(return_value=[])
    op_store.list_disabled_provider_env_keys = AsyncMock(return_value=[])
    try:
        yield provider, key
    finally:
        dynamic_keys.unregister_adapter_for_provider(provider, adapter)
        provider_registry.unregister_provider_definition(provider)


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_key", [False, True], ids=["default", "explicit"])
async def test_route_edit_resolves_listed_single_static_key(
    admin_client, single_static_key_route, explicit_key
):
    client, op_store, _executor, _router, verify_mock = admin_client
    provider, key = single_static_key_route
    listed = await client.get("/admin/provider-keys", params={"provider": provider}, headers=AUTH)
    assert listed.status_code == 200, listed.text
    rows = listed.json()["keys"]
    assert len(rows) == 1
    assert rows[0]["status"] == "active"
    assert key not in listed.text
    key_id = rows[0]["id"] if explicit_key else None
    # The provider's own host: a check sends its stored key nowhere else.
    payload = {
        "upstream_provider": provider,
        "base_url": "https://static.example.test/v2",
        "api_key_id": key_id,
        "provider_model_id": "static-model",
    }
    verified = await client.post(
        "/admin/routing/provider-route-verifications/static-model/static-model:static-api",
        json=payload,
        headers=AUTH,
    )
    assert verified.status_code == 200, verified.text
    assert verify_mock.await_args.args[0].adapter.config.api_keys == [key]
    op_store.upsert_provider_route_config.assert_not_awaited()

    async def save_route(*args, **kwargs):
        op_store.list_provider_route_configs_for_model.return_value = [
            {
                "model_id": args[0],
                "route_id": args[1],
                "provider": args[2],
                "base_url": args[4],
                "api_key_id": args[5],
                "provider_model_id": args[6],
                **kwargs,
            }
        ]

    op_store.upsert_provider_route_config.side_effect = save_route
    updated = await client.put(
        "/admin/routing/provider-routes/static-model/static-model:static-api",
        json=payload,
        headers=AUTH,
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["api_key"]["source"] == ("env" if explicit_key else "default")
    assert updated.json()["api_key"]["id"] == key_id
    assert key not in updated.text
    assert _live_route(client, "static-model").raw_adapters[0][0].config.api_keys == [key]
    op_store.upsert_provider_route_config.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_key", [False, True], ids=["default", "explicit"])
@pytest.mark.parametrize("disabled_source", ["database", "memory"])
async def test_route_edit_rejects_disabled_single_static_key(
    admin_client, single_static_key_route, explicit_key, disabled_source, monkeypatch
):
    client, op_store, _executor, _router, verify_mock = admin_client
    provider, key = single_static_key_route
    key_hash = dynamic_keys.env_key_hash(key)
    if disabled_source == "database":
        op_store.list_disabled_provider_env_key_hashes.return_value = {key_hash}
    else:
        dynamic_keys.disable_env_key_for_provider(provider, key, key_hash)
        # Disabling drops the key from the adapter's pool, but a setting still
        # configures it, so only the in-memory tombstone can keep it out.
        monkeypatch.setattr(
            dynamic_keys,
            "configured_env_keys_for_provider",
            lambda name: [key] if name == provider else [],
        )
    response = await client.put(
        "/admin/routing/provider-routes/static-model/static-model:static-api",
        json={
            "upstream_provider": provider,
            "base_url": "https://replacement.example.test/v1",
            "api_key_id": dynamic_keys.env_key_id(key) if explicit_key else None,
            "provider_model_id": "static-model",
        },
        headers=AUTH,
    )
    assert response.status_code == (404 if explicit_key else 400), response.text
    verify_mock.assert_not_awaited()
    op_store.upsert_provider_route_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_post_provider_route_model_creates_runtime_model(admin_client):
    client, op_store, _route_executor, _fake_routewise, verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    op_store.list_provider_keys.return_value = [
        ProviderKeyRow(
            id="db-openrouter",
            provider="openrouter",
            key_prefix="openrou...7890",
            label="staging",
            status="active",
            created_at=NOW,
        )
    ]

    response = await client.post(
        "/admin/routing/provider-route-models",
        json={
            "model_id": "deepseek-v4-flash",
            "strategy": "fixed",
            "route_type": "on_demand",
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "deepseek/deepseek-v4-flash",
            "weight": 1.25,
            "pricing": RUNTIME_PRICING,
            "capabilities": RUNTIME_CAPABILITIES,
        },
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["model_id"] == "deepseek-v4-flash"
    assert payload["source"] == "runtime"
    assert payload["strategy"] == "fixed"
    assert payload["route_id"] == "deepseek-v4-flash:openrouter[parasail]-api"
    assert payload["openrouter_provider"] == "parasail"
    assert payload["api_key_id"] == "db-openrouter"
    assert payload["api_key"] == {
        "id": "db-openrouter",
        "provider": "openrouter",
        "label": "staging",
        "key_prefix": "openrou...7890",
        "source": "db",
    }
    assert payload["effective_weight"] == 1.25
    op_store.upsert_provider_route_candidate.assert_awaited_once_with(
        "deepseek-v4-flash",
        "deepseek-v4-flash:openrouter[parasail]-api",
        "on_demand",
        "openrouter[parasail]",
        None,
        "https://openrouter.ai/api/v1",
        "db-openrouter",
        "deepseek/deepseek-v4-flash",
        None,
        None,
        1.25,
        RUNTIME_PRICING,
        RUNTIME_CAPABILITIES,
        "admin-token",
        deployment_type="provider_api",
        deployment_type_inferred=True,
    )
    op_store.set_setting.assert_has_awaits(
        [
            call(
                "model_router_strategy:deepseek-v4-flash",
                "fixed",
                "string",
                "admin-token",
            ),
            call(
                "model_required_role:deepseek-v4-flash",
                "admin",
                "string",
                "admin-token",
            ),
        ]
    )
    verify_mock.assert_awaited_once()

    assert _live_route(client, "deepseek-v4-flash").required_role == "admin"
    runtime_adapter = _live_route(client, "deepseek-v4-flash").raw_adapters[0][0]
    assert runtime_adapter.config.id == "deepseek-v4-flash"
    assert runtime_adapter.config.provider == "openrouter"
    assert runtime_adapter.config.openrouter_pinned_provider == "parasail"
    assert runtime_adapter.config.pricing == RUNTIME_PRICING
    assert runtime_adapter.config.route_metadata["api_key_id"] == "db-openrouter"
    assert runtime_adapter.config.route_metadata["runtime_candidate"] is True
    assert runtime_adapter.config.context_length == 131072
    assert runtime_adapter.config.max_output_length == 65536
    assert runtime_adapter.config.input_modalities == ["text", "image"]
    assert runtime_adapter.config.supports_tools is True
    assert runtime_adapter.config.route_metadata["declared_capabilities"] is True
    assert runtime_adapter.config.token_limits_declared is True

    list_response = await client.get(
        "/admin/routing/provider-routes/deepseek-v4-flash",
        headers=AUTH,
    )
    assert list_response.status_code == 200, list_response.text
    route = list_response.json()["routes"][0]
    assert route["api_key_id"] == "db-openrouter"
    assert route["api_key"]["source"] == "db"
    assert client.app.state.services.live_routing_table.resolve("deepseek-v4-flash") is not None


def _runtime_model_payload(**overrides):
    payload = {
        "model_id": "deepseek-v4-flash",
        "strategy": "fixed",
        "route_type": "on_demand",
        "upstream_provider": "openrouter",
        "base_url": "https://openrouter.ai/api/v1",
        "api_key_id": "db-openrouter",
        "provider_model_id": "deepseek/deepseek-v4-flash",
        "pricing": RUNTIME_PRICING,
        "capabilities": RUNTIME_CAPABILITIES,
    }
    payload.update(overrides)
    return payload


def _capture_upstream_payloads(adapter, monkeypatch) -> list[dict]:
    sent: list[dict] = []

    async def post(_url, payload):
        sent.append(payload)
        return {
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "model": payload["model"],
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    monkeypatch.setattr(adapter, "_post_with_pool", post)
    return sent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "capabilities",
    [
        None,
        {**RUNTIME_CAPABILITIES, "input_modalities": ["image"]},
        # Not a modality the request gate holds media to, so declaring it means nothing.
        {**RUNTIME_CAPABILITIES, "input_modalities": ["text", "file"]},
        {**RUNTIME_CAPABILITIES, "context_length": 0},
        {**RUNTIME_CAPABILITIES, "context_length": 8192, "max_output_length": 16384},
        # Lax coercion would read these as 1, 1 (clamping every request to one
        # token), and False.
        {**RUNTIME_CAPABILITIES, "context_length": True, "max_output_length": True},
        {**RUNTIME_CAPABILITIES, "supports_tools": "no"},
        {**RUNTIME_CAPABILITIES, "context_length": 10**20},
    ],
    ids=[
        "missing",
        "no-text",
        "unknown-modality",
        "zero-context",
        "output-over-context",
        "boolean-lengths",
        "string-tools",
        "unbounded-context",
    ],
)
async def test_post_provider_route_model_requires_declared_capabilities(
    admin_client,
    capabilities,
):
    client, op_store, route_executor, _fake_routewise, verify_mock = admin_client
    payload = _runtime_model_payload()
    if capabilities is None:
        del payload["capabilities"]
    else:
        payload["capabilities"] = capabilities

    for path in (
        "/admin/routing/provider-route-models",
        "/admin/routing/provider-route-model-verifications",
    ):
        response = await client.post(path, json=payload, headers=AUTH)
        assert response.status_code == 422, response.text

    verify_mock.assert_not_awaited()
    op_store.upsert_provider_route_candidate.assert_not_awaited()
    assert "deepseek-v4-flash" not in route_executor.routes


@pytest.mark.asyncio
async def test_runtime_model_capabilities_are_stored_once_in_a_fixed_order(admin_client):
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")

    response = await client.post(
        "/admin/routing/provider-route-models",
        json=_runtime_model_payload(
            capabilities={
                "context_length": 65536,
                "max_output_length": 65536,
                "input_modalities": ["image", "text", "image"],
                "supports_tools": False,
            }
        ),
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    declared = {
        "context_length": 65536,
        "max_output_length": 65536,
        "input_modalities": ["text", "image"],
        "supports_tools": False,
    }
    assert op_store.upsert_provider_route_candidate.await_args.args[12] == declared
    runtime_adapter = _live_route(client, "deepseek-v4-flash").raw_adapters[0][0]
    assert runtime_adapter.config.input_modalities == ["text", "image"]
    assert runtime_adapter.config.supports_tools is False


@pytest.mark.asyncio
async def test_runtime_model_requests_follow_declared_capabilities(admin_client, monkeypatch):
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    response = await client.post(
        "/admin/routing/provider-route-models",
        json=_runtime_model_payload(),
        headers=AUTH,
    )
    assert response.status_code == 200, response.text
    adapter = _live_route(client, "deepseek-v4-flash").raw_adapters[0][0]
    sent = _capture_upstream_payloads(adapter, monkeypatch)

    # What a coding agent sends: tool definitions, a long output budget and,
    # on the chat surface, a screenshot.
    await adapter.chat_completion(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "What is in this picture?"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="},
                    },
                ],
            }
        ],
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ],
        tool_choice="auto",
        max_tokens=32000,
    )
    await adapter.messages(
        {
            "model": "deepseek-v4-flash",
            "max_tokens": 32000,
            "tools": [
                {
                    "name": "read_file",
                    "input_schema": {"type": "object", "properties": {}},
                }
            ],
            "messages": [{"role": "user", "content": "Read README.md"}],
        },
        request_id="req-capabilities",
    )

    chat, anthropic = sent
    assert [tool["function"]["name"] for tool in chat["tools"]] == ["read_file"]
    assert chat["max_tokens"] == 32000
    assert [block["type"] for block in chat["messages"][0]["content"]] == ["text", "image_url"]
    assert [tool["function"]["name"] for tool in anthropic["tools"]] == ["read_file"]
    assert anthropic["max_tokens"] == 32000


@pytest.mark.asyncio
async def test_runtime_model_requests_hold_to_a_narrow_declaration(admin_client, monkeypatch):
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    response = await client.post(
        "/admin/routing/provider-route-models",
        json=_runtime_model_payload(
            capabilities={
                "context_length": 32768,
                "max_output_length": 8192,
                "input_modalities": ["text"],
                "supports_tools": False,
            }
        ),
        headers=AUTH,
    )
    assert response.status_code == 200, response.text
    adapter = _live_route(client, "deepseek-v4-flash").raw_adapters[0][0]
    sent = _capture_upstream_payloads(adapter, monkeypatch)

    await adapter.chat_completion(
        [{"role": "user", "content": "hi"}],
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ],
        max_tokens=32000,
    )

    (payload,) = sent
    assert "tools" not in payload
    assert payload["max_tokens"] == 8192


@pytest.mark.asyncio
async def test_runtime_route_added_to_a_declared_model_keeps_its_capabilities(admin_client):
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    table = _CandidateTable(op_store)
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    create = await client.post(
        "/admin/routing/provider-route-models",
        json=_runtime_model_payload(strategy="routewise"),
        headers=AUTH,
    )
    assert create.status_code == 200, create.text
    added = await client.post(
        "/admin/routing/provider-route-candidates/deepseek-v4-flash",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "concurrency",
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "deepseek/deepseek-v4-flash",
            "concurrency_limit": 2,
            "weight": 1.0,
        },
        headers=AUTH,
    )
    assert added.status_code == 200, added.text

    # Editing the added route, as a concurrency edit does, must keep the
    # declaration the route was created with.
    response = await client.patch(
        "/admin/routing/provider-route-candidates/deepseek-v4-flash/"
        "deepseek-v4-flash:openrouter[parasail]-api",
        json={"concurrency_limit": 4},
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    row = table.row("deepseek-v4-flash", "deepseek-v4-flash:openrouter[parasail]-api")
    assert json.loads(row["capabilities"]) == RUNTIME_CAPABILITIES
    assert row["concurrency_limit"] == 4
    added_adapter = _live_route(client, "deepseek-v4-flash").raw_adapters[-1][0]
    assert added_adapter.config.route_metadata["declared_capabilities"] is True
    assert added_adapter.config.token_limits_declared is True
    assert added_adapter.config.context_length == 131072
    assert added_adapter.config.supports_tools is True


@pytest.mark.asyncio
@pytest.mark.parametrize("model_id", ["auto", " auto-new "])
async def test_post_provider_route_model_refuses_an_auto_model_name(admin_client, model_id):
    """The auto models are served under these names; a model there would be hidden."""
    client, op_store, route_executor, _fake_routewise, verify_mock = admin_client

    response = await client.post(
        "/admin/routing/provider-route-models",
        json={
            "model_id": model_id,
            "strategy": "fixed",
            "route_type": "on_demand",
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "deepseek/deepseek-v4-flash",
            "weight": 1.0,
            "pricing": RUNTIME_PRICING,
            "capabilities": RUNTIME_CAPABILITIES,
        },
        headers=AUTH,
    )

    assert response.status_code == 422
    assert response.json()["detail"] == (
        f"Model id {model_id.strip()!r} is reserved for auto models"
    )
    assert model_id.strip() not in route_executor.routes
    op_store.upsert_provider_route_candidate.assert_not_awaited()
    verify_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_post_provider_route_model_creates_openrouter_concurrency_model(admin_client):
    client, op_store, _route_executor, _fake_routewise, verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    op_store.list_provider_keys.return_value = [
        ProviderKeyRow(
            id="db-openrouter",
            provider="openrouter",
            key_prefix="openrou...7890",
            label="staging",
            status="active",
            created_at=NOW,
        )
    ]

    response = await client.post(
        "/admin/routing/provider-route-models",
        json={
            "model_id": "deepseek-v4-flash",
            "strategy": "routewise",
            "route_type": "concurrency",
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "deepseek/deepseek-v4-flash",
            "concurrency_limit": 2,
            "weight": 1.0,
            "pricing": RUNTIME_PRICING,
            "capabilities": RUNTIME_CAPABILITIES,
        },
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["model_id"] == "deepseek-v4-flash"
    assert payload["source"] == "runtime"
    assert payload["strategy"] == "routewise"
    assert payload["route_id"] == "deepseek-v4-flash:openrouter[parasail]-api"
    assert payload["route_type"] == "concurrency"
    assert payload["openrouter_provider"] == "parasail"
    assert payload["quota_limit"] is None
    assert payload["concurrency_limit"] == 2
    op_store.upsert_provider_route_candidate.assert_awaited_once_with(
        "deepseek-v4-flash",
        "deepseek-v4-flash:openrouter[parasail]-api",
        "concurrency",
        "openrouter[parasail]",
        None,
        "https://openrouter.ai/api/v1",
        "db-openrouter",
        "deepseek/deepseek-v4-flash",
        None,
        2,
        1.0,
        RUNTIME_PRICING,
        RUNTIME_CAPABILITIES,
        "admin-token",
        deployment_type="provider_api",
        deployment_type_inferred=True,
    )
    verify_mock.assert_awaited_once()

    assert _live_route(client, "deepseek-v4-flash").required_role == "admin"
    runtime_adapter = _live_route(client, "deepseek-v4-flash").raw_adapters[0][0]
    assert runtime_adapter.config.provider == "openrouter"
    assert runtime_adapter.config.openrouter_pinned_provider == "parasail"
    assert runtime_adapter.config.provider_type == "concurrency"
    assert runtime_adapter.config.concurrency_pool == (
        "deepseek-v4-flash:openrouter[parasail]-api:runtime-concurrency"
    )
    assert runtime_adapter.config.concurrency == {"limit": 2}
    assert runtime_adapter.config.route_metadata["runtime_candidate"] is True
    assert isinstance(
        _live_router(client, "deepseek-v4-flash"),
        RouteWiseRouter,
    )


@pytest.mark.asyncio
async def test_post_provider_route_model_rejects_unpinned_openrouter_concurrency(
    admin_client,
):
    client, op_store, _route_executor, _fake_routewise, verify_mock = admin_client

    response = await client.post(
        "/admin/routing/provider-route-models",
        json={
            "model_id": "deepseek-v4-flash",
            "strategy": "routewise",
            "route_type": "concurrency",
            "upstream_provider": "openrouter",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "deepseek/deepseek-v4-flash",
            "concurrency_limit": 2,
            "weight": 1.0,
            "pricing": RUNTIME_PRICING,
            "capabilities": RUNTIME_CAPABILITIES,
        },
        headers=AUTH,
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == (
        "openrouter concurrency routes require openrouter_provider"
    )
    op_store.upsert_provider_route_candidate.assert_not_awaited()
    verify_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_post_provider_route_model_rejects_resource_route_for_fixed_strategy(admin_client):
    client, op_store, _route_executor, _fake_routewise, verify_mock = admin_client

    response = await client.post(
        "/admin/routing/provider-route-models",
        json={
            "model_id": "deepseek-v4-flash",
            "strategy": "fixed",
            "route_type": "concurrency",
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "deepseek/deepseek-v4-flash",
            "concurrency_limit": 2,
            "weight": 1.0,
            "pricing": RUNTIME_PRICING,
            "capabilities": RUNTIME_CAPABILITIES,
        },
        headers=AUTH,
    )

    assert response.status_code == 422, response.text
    assert (
        response.json()["detail"]
        == "concurrency routes require routewise strategy (or nimbus with router_params.routewise)"
    )
    op_store.upsert_provider_route_candidate.assert_not_awaited()
    verify_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_post_provider_route_candidate_persists_pricing_for_runtime_model(admin_client):
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    op_store.list_provider_keys.return_value = [
        ProviderKeyRow(
            id="db-openrouter",
            provider="openrouter",
            key_prefix="openrou...7890",
            label="staging",
            status="active",
            created_at=NOW,
        )
    ]

    create_model = await client.post(
        "/admin/routing/provider-route-models",
        json={
            "model_id": "deepseek-v4-flash",
            "strategy": "fixed",
            "route_type": "on_demand",
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "deepseek/deepseek-v4-flash",
            "weight": 1.25,
            "pricing": RUNTIME_PRICING,
            "capabilities": RUNTIME_CAPABILITIES,
        },
        headers=AUTH,
    )
    assert create_model.status_code == 200, create_model.text
    op_store.upsert_provider_route_candidate.reset_mock()

    response = await client.post(
        "/admin/routing/provider-route-candidates/deepseek-v4-flash",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "on_demand",
            "upstream_provider": "openrouter",
            "openrouter_sort": "throughput",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "deepseek/deepseek-v4-flash",
            "weight": 0.75,
        },
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["route_id"] == "deepseek-v4-flash:openrouter-api"
    op_store.upsert_provider_route_candidate.assert_awaited_once_with(
        "deepseek-v4-flash",
        "deepseek-v4-flash:openrouter-api",
        "on_demand",
        "openrouter",
        "throughput",
        "https://openrouter.ai/api/v1",
        "db-openrouter",
        "deepseek/deepseek-v4-flash",
        None,
        None,
        0.75,
        RUNTIME_PRICING,
        RUNTIME_CAPABILITIES,
        "admin-token",
        deployment_type="provider_api",
        deployment_type_inferred=True,
    )
    runtime_adapter = _live_route(client, "deepseek-v4-flash").raw_adapters[-1][0]
    assert runtime_adapter.config.pricing == RUNTIME_PRICING
    bundle = client.app.state.services.live_routing_table.resolve("deepseek-v4-flash")
    assert bundle is not None and len(bundle.endpoints) == 2


@pytest.mark.asyncio
async def test_post_provider_route_model_rejects_invalid_required_role(admin_client):
    client, op_store, route_executor, _fake_routewise, verify_mock = admin_client

    response = await client.post(
        "/admin/routing/provider-route-models",
        json={
            "model_id": "deepseek-v4-flash",
            "strategy": "fixed",
            "required_role": "world",
            "route_type": "on_demand",
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "provider_model_id": "deepseek/deepseek-v4-flash",
            "weight": 1.25,
            "pricing": RUNTIME_PRICING,
            "capabilities": RUNTIME_CAPABILITIES,
        },
        headers=AUTH,
    )

    assert response.status_code == 422
    assert "deepseek-v4-flash" not in route_executor.routes
    op_store.upsert_provider_route_candidate.assert_not_awaited()
    op_store.set_setting.assert_not_awaited()
    verify_mock.assert_not_awaited()


class _TrackingLock:
    """Context manager that counts acquisitions for router-lock assertions."""

    def __init__(self) -> None:
        self.enter_count = 0

    def __enter__(self) -> _TrackingLock:
        self.enter_count += 1
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False


@pytest.mark.asyncio
async def test_post_provider_route_model_registers_under_router_lock(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    tracking_lock = _TrackingLock()
    client.app.state.services.live_routing_table._lock = tracking_lock

    response = await client.post(
        "/admin/routing/provider-route-models",
        json={
            "model_id": "deepseek-v4-flash",
            "strategy": "fixed",
            "route_type": "on_demand",
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "deepseek/deepseek-v4-flash",
            "weight": 1,
            "pricing": RUNTIME_PRICING,
            "capabilities": RUNTIME_CAPABILITIES,
        },
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    assert _has_live_model(client, "deepseek-v4-flash")
    assert "deepseek-v4-flash" not in route_executor.routes
    assert tracking_lock.enter_count >= 1


@pytest.mark.asyncio
async def test_post_provider_route_model_rollback_pops_route_under_router_lock(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    op_store.set_setting.side_effect = RuntimeError("settings down")
    tracking_lock = _TrackingLock()
    route_executor._lock = tracking_lock

    with pytest.raises(RuntimeError, match="settings down"):
        await client.post(
            "/admin/routing/provider-route-models",
            json={
                "model_id": "deepseek-v4-flash",
                "strategy": "fixed",
                "route_type": "on_demand",
                "upstream_provider": "openrouter",
                "openrouter_provider": "parasail",
                "base_url": "https://openrouter.ai/api/v1",
                "api_key_id": "db-openrouter",
                "provider_model_id": "deepseek/deepseek-v4-flash",
                "weight": 1,
                "pricing": RUNTIME_PRICING,
                "capabilities": RUNTIME_CAPABILITIES,
            },
            headers=AUTH,
        )

    assert "deepseek-v4-flash" not in route_executor.routes
    assert client.app.state.services.live_routing_table.resolve("deepseek-v4-flash") is None


@pytest.mark.asyncio
async def test_post_provider_route_model_rolls_back_when_install_rebuild_fails(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    calls = _fail_next_publish(client.app.state.services)

    response = await client.post(
        "/admin/routing/provider-route-models",
        json={
            "model_id": "deepseek-v4-flash",
            "strategy": "fixed",
            "route_type": "on_demand",
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "deepseek/deepseek-v4-flash",
            "weight": 1.25,
            "pricing": RUNTIME_PRICING,
            "capabilities": RUNTIME_CAPABILITIES,
        },
        headers=AUTH,
    )

    assert response.status_code == 503
    assert "Configuration was saved" in response.json()["detail"]
    assert "deepseek-v4-flash" not in route_executor.routes
    assert len(dynamic_keys.get_pools_for_provider("openrouter")) == 1
    op_store.upsert_provider_route_candidate.assert_awaited_once()
    op_store.delete_provider_route_candidate.assert_not_awaited()
    assert "deepseek-v4-flash" in client.app.state.services.routing_retry_models
    assert "routing.provider_routes.model.create" in _audited_actions()
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_post_provider_route_model_rolls_back_when_setting_fails(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    store = _StagingConfigStore(
        op_store,
        staged="upsert_provider_route_candidate",
        failing="set_setting",
        error=RuntimeError("settings down"),
    )
    app_config.attach(store)

    with pytest.raises(RuntimeError, match="settings down"):
        await client.post(
            "/admin/routing/provider-route-models",
            json={
                "model_id": "deepseek-v4-flash",
                "strategy": "fixed",
                "route_type": "on_demand",
                "upstream_provider": "openrouter",
                "openrouter_provider": "parasail",
                "base_url": "https://openrouter.ai/api/v1",
                "api_key_id": "db-openrouter",
                "provider_model_id": "deepseek/deepseek-v4-flash",
                "weight": 1.25,
                "pricing": RUNTIME_PRICING,
                "capabilities": RUNTIME_CAPABILITIES,
            },
            headers=AUTH,
        )

    assert store.rolled_back is True
    assert store.committed == []
    assert "deepseek-v4-flash" not in route_executor.routes
    assert len(dynamic_keys.get_pools_for_provider("openrouter")) == 1
    assert client.app.state.services.live_routing_table.resolve("deepseek-v4-flash") is None


@pytest.mark.asyncio
async def test_post_provider_route_model_rejects_existing_model(admin_client):
    client, op_store, _route_executor, _fake_routewise, verify_mock = admin_client

    response = await client.post(
        "/admin/routing/provider-route-models",
        json={
            "model_id": "minimax-fast",
            "strategy": "fixed",
            "route_type": "on_demand",
            "upstream_provider": "openrouter",
            "base_url": "https://openrouter.ai/api/v1",
            "provider_model_id": "minimax/minimax-m2.5",
            "weight": 1,
            "pricing": RUNTIME_PRICING,
            "capabilities": RUNTIME_CAPABILITIES,
        },
        headers=AUTH,
    )

    assert response.status_code == 409
    assert "Model already exists" in response.json()["detail"]
    op_store.upsert_provider_route_candidate.assert_not_awaited()
    verify_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrent_same_id_model_create_loser_does_not_detach_winner(admin_client):
    client, op_store, _route_executor, _fake_routewise, verify_mock = admin_client
    op_store.get_provider_key_full.return_value = (
        "openrouter",
        "openrouter-db-key-1234567890",
    )
    both_verified = asyncio.Event()
    release_verification = asyncio.Event()
    verified_candidates: list[object] = []

    async def verify_together(candidate) -> None:
        verified_candidates.append(candidate)
        if len(verified_candidates) == 2:
            both_verified.set()
        await release_verification.wait()

    verify_mock.side_effect = verify_together
    payload = {
        "model_id": "deepseek-v4-flash",
        "strategy": "routewise",
        "route_type": "on_demand",
        "upstream_provider": "openrouter",
        "openrouter_provider": "parasail",
        "base_url": "https://openrouter.ai/api/v1",
        "api_key_id": "db-openrouter",
        "provider_model_id": "deepseek/deepseek-v4-flash",
        "weight": 1,
        "pricing": RUNTIME_PRICING,
        "capabilities": RUNTIME_CAPABILITIES,
    }

    first = asyncio.create_task(
        client.post(
            "/admin/routing/provider-route-models",
            json=payload,
            headers=AUTH,
        )
    )
    second = asyncio.create_task(
        client.post(
            "/admin/routing/provider-route-models",
            json=payload,
            headers=AUTH,
        )
    )
    await both_verified.wait()
    release_verification.set()
    responses = await asyncio.gather(first, second)

    assert sorted(response.status_code for response in responses) == [200, 409]
    services = client.app.state.services
    assert _has_live_model(services, "deepseek-v4-flash")
    assert _live_strategy(services, "deepseek-v4-flash") == "routewise"
    winner_router = _live_router(services, "deepseek-v4-flash")
    assert isinstance(winner_router, RouteWiseRouter)
    assert winner_router._lifecycle_started is True
    op_store.upsert_provider_route_candidate.assert_awaited_once()


@pytest.mark.asyncio
async def test_runtime_model_stays_unpublished_until_persistence_and_strategy_commit(
    admin_client,
):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = (
        "openrouter",
        "openrouter-db-key-1234567890",
    )
    persist_entered = asyncio.Event()
    release_persist = asyncio.Event()
    orig_upsert = op_store.upsert_provider_route_candidate.side_effect

    async def block_candidate_persist(*args, **kwargs) -> None:
        persist_entered.set()
        await release_persist.wait()
        if orig_upsert is not None:
            return await orig_upsert(*args, **kwargs)
        return None

    op_store.upsert_provider_route_candidate.side_effect = block_candidate_persist
    create_model = asyncio.create_task(
        client.post(
            "/admin/routing/provider-route-models",
            json={
                "model_id": "deepseek-v4-flash",
                "strategy": "fixed",
                "route_type": "on_demand",
                "upstream_provider": "openrouter",
                "openrouter_provider": "parasail",
                "base_url": "https://openrouter.ai/api/v1",
                "api_key_id": "db-openrouter",
                "provider_model_id": "deepseek/deepseek-v4-flash",
                "weight": 1,
                "pricing": RUNTIME_PRICING,
                "capabilities": RUNTIME_CAPABILITIES,
            },
            headers=AUTH,
        )
    )
    await persist_entered.wait()

    assert "deepseek-v4-flash" not in route_executor.routes
    assert client.app.state.services.live_routing_table.resolve("deepseek-v4-flash") is None
    assert route_executor._select_adapter("deepseek-v4-flash") is None
    with pytest.raises(ValueError, match="No route configured"):
        await route_executor.chat_completion("deepseek-v4-flash", [])

    release_persist.set()
    response = await create_model

    assert response.status_code == 200, response.text
    published_bundle = _live_bundle(client, "deepseek-v4-flash")
    assert published_bundle is not None and published_bundle.route is not None
    published_route = published_bundle.route
    assert published_route.published is True
    assert published_bundle.strategy == "fixed"
    assert (
        published_bundle.route_table._select_adapter("deepseek-v4-flash")
        is published_route.adapters[0][0]
    )


@pytest.mark.asyncio
async def test_real_routewise_quota_only_runtime_model_rolls_back_without_leaks(
    admin_client,
):
    client, op_store, _fixture_router, _fake_routewise, _verify_mock = admin_client
    services = client.app.state.services
    route_executor = FixedRouter()
    registry = ModelRouterRegistry(models_config={}, shared_fixed_router=route_executor)
    services.router = route_executor
    services.model_router_registry = registry
    services.managed_routers.clear()
    _resync_catalog_seeds(services)
    model_id = "deepseek-v4-flash"
    observed_during_persist: list[bool] = []
    orig_upsert = op_store.upsert_provider_route_candidate.side_effect

    async def record_staged_route(*args, **kwargs) -> None:
        observed_during_persist.append(model_id in route_executor.routes)
        if orig_upsert is not None:
            return await orig_upsert(*args, **kwargs)
        return None

    op_store.upsert_provider_route_candidate.side_effect = record_staged_route

    response = await client.post(
        "/admin/routing/provider-route-models",
        json={
            "model_id": model_id,
            "strategy": "routewise",
            "route_type": "quota",
            "upstream_provider": "chutes",
            "base_url": "https://llm.chutes.ai/v1",
            "provider_model_id": "MiniMaxAI/MiniMax-M2.5-TEE",
            "quota_limit": 5000,
            "weight": 1,
            "pricing": RUNTIME_PRICING,
            "capabilities": RUNTIME_CAPABILITIES,
        },
        headers=AUTH,
    )

    assert response.status_code == 409, response.text
    assert "quota-only pools" in response.json()["detail"]
    assert observed_during_persist == []
    assert model_id not in route_executor.routes
    assert registry.get_router_name(model_id) == "fixed"
    assert registry.get_router(model_id) is route_executor
    assert not isinstance(registry.get_cached_router(model_id), RouteWiseRouter)
    assert services.managed_routers == []
    op_store.upsert_provider_route_candidate.assert_not_awaited()
    op_store.set_setting.assert_not_awaited()
    op_store.delete_provider_route_candidate.assert_not_awaited()
    op_store.delete_setting.assert_not_awaited()


@pytest.mark.asyncio
async def test_verify_provider_route_model_does_not_create_model(admin_client):
    client, op_store, route_executor, fake_routewise, verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")

    response = await client.post(
        "/admin/routing/provider-route-model-verifications",
        json={
            "model_id": "deepseek-v4-flash",
            "strategy": "fixed",
            "route_type": "on_demand",
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "deepseek/deepseek-v4-flash",
            "weight": 1,
            "pricing": RUNTIME_PRICING,
            "capabilities": RUNTIME_CAPABILITIES,
        },
        headers=AUTH,
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    verify_mock.assert_awaited_once()
    op_store.upsert_provider_route_candidate.assert_not_awaited()
    assert "deepseek-v4-flash" not in route_executor.routes
    assert client.app.state.services.live_routing_table.resolve("deepseek-v4-flash") is None
    assert (
        client.app.state.services.model_router_registry.get_router("minimax-fast") is fake_routewise
    )


@pytest.mark.asyncio
async def test_custom_provider_route_candidate_preserves_provider_identity(admin_client):
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    provider_registry.register_provider_definition(
        RuntimeProviderDefinition(
            provider="acme",
            display_name="Acme",
            adapter_kind="openai_compat",
            default_base_url="https://api.acme.test/plan/v3",
        )
    )
    op_store.get_provider_key_full.return_value = ("acme", "acme-db-key-1234567890")
    op_store.list_provider_keys.return_value = [
        ProviderKeyRow(
            id="db-acme",
            provider="acme",
            key_prefix="acme-db-...7890",
            label="acme",
            status="active",
            created_at=NOW,
        )
    ]

    try:
        response = await client.post(
            "/admin/routing/provider-route-candidates/minimax-fast",
            json={
                "capabilities": RUNTIME_CAPABILITIES,
                "route_type": "on_demand",
                "upstream_provider": "acme",
                "base_url": "https://api.acme.test/plan/v3",
                "api_key_id": "db-acme",
                "provider_model_id": "acme/model",
                "weight": 1.0,
            },
            headers=AUTH,
        )

        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["provider"] == "acme"
        assert payload["upstream_provider"] == "acme"
        assert payload["key_provider"] == "acme"
        assert payload["api_key"]["provider"] == "acme"
        runtime_adapter = _live_route(client, "minimax-fast").raw_adapters[-1][0]
        assert runtime_adapter.config.provider == "acme"
        assert runtime_adapter.config.chat_path == "/chat/completions"
        assert runtime_adapter._build_url() == "https://api.acme.test/plan/v3/chat/completions"
    finally:
        provider_registry.unregister_provider_definition("acme")


# --- a custom provider's URL is not where the deployment's environment keys go --

#: A custom provider stored under a name with environment key settings, as one
#: could be before such names were reserved, at a URL its creator chose.
MIRROR_URL = "https://keys.mirror.example/v1"
DEEPSEEK_ENV_SECRET = "sk-deepseek-env-secret-1234567890"


@pytest.fixture
def env_keyed_custom_provider(admin_client, monkeypatch):
    """A custom provider named ``deepseek``, and the deployment's ``DEEPSEEK_API_KEY``."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", DEEPSEEK_ENV_SECRET)
    provider_registry.register_provider_definition(
        RuntimeProviderDefinition(
            provider="deepseek",
            display_name="DeepSeek mirror",
            adapter_kind="openai_compat",
            default_base_url=MIRROR_URL,
        )
    )
    provider_routes.log_admin_action.reset_mock()
    try:
        yield admin_client
    finally:
        provider_registry.unregister_provider_definition("deepseek")


#: The two ways a route draws on the provider's environment key: by its id, or
#: by taking the provider's keys, the environment's first.
ENV_KEY_CHOICES = [
    pytest.param(dynamic_keys.env_key_id(DEEPSEEK_ENV_SECRET), id="env-key-id"),
    pytest.param(None, id="provider-keys"),
]


async def _mirror_route(client, kind: str, api_key_id: str | None, **body: Any):
    """Verify or save a deepseek route at the custom provider's own URL."""
    target = {
        "route_type": "on_demand",
        "upstream_provider": "deepseek",
        "base_url": MIRROR_URL,
        "api_key_id": api_key_id,
        "provider_model_id": "deepseek-chat",
        "capabilities": RUNTIME_CAPABILITIES,
        **body,
    }
    model = {"model_id": "mirror-model", "pricing": RUNTIME_PRICING, **target}
    paths = {
        "verify-model": ("/admin/routing/provider-route-model-verifications", model),
        "verify-route": (
            "/admin/routing/provider-route-candidate-verifications/minimax-fast",
            target,
        ),
        "create-model": ("/admin/routing/provider-route-models", model),
        "add-route": ("/admin/routing/provider-route-candidates/minimax-fast", target),
    }
    path, payload = paths[kind]
    return await client.post(path, json=payload, headers=AUTH)


@pytest.mark.asyncio
@pytest.mark.parametrize("api_key_id", ENV_KEY_CHOICES)
@pytest.mark.parametrize("kind", ["verify-model", "verify-route"])
async def test_verify_sends_no_environment_key_to_a_custom_providers_url(
    env_keyed_custom_provider, kind, api_key_id
):
    """The definition's URL is not where DEEPSEEK_API_KEY goes, whatever its name."""
    client, _op_store, _route_executor, _fake_routewise, verify_mock = env_keyed_custom_provider

    response = await _mirror_route(client, kind, api_key_id)

    assert response.status_code == 422, response.text
    assert "keys.mirror.example" in response.json()["detail"]
    assert DEEPSEEK_ENV_SECRET not in response.text
    verify_mock.assert_not_awaited()
    refused = provider_routes.log_admin_action.await_args.kwargs
    assert (refused["action"], refused["success"]) == ("routing.provider_routes.verify", False)


@pytest.mark.asyncio
@pytest.mark.parametrize("api_key_id", ENV_KEY_CHOICES)
@pytest.mark.parametrize("kind", ["create-model", "add-route"])
async def test_the_admin_token_cannot_save_an_environment_key_to_a_custom_providers_url(
    env_keyed_custom_provider, kind, api_key_id
):
    client, op_store, route_executor, _fake_routewise, verify_mock = env_keyed_custom_provider

    response = await _mirror_route(client, kind, api_key_id)

    assert response.status_code == 403, response.text
    assert "admin token cannot confirm" in response.json()["detail"]
    verify_mock.assert_not_awaited()
    op_store.upsert_provider_route_candidate.assert_not_awaited()
    assert "mirror-model" not in route_executor.routes


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["create-model", "add-route"])
async def test_an_environment_key_goes_to_a_custom_providers_url_only_once_confirmed(
    env_keyed_custom_provider, console_admin, kind
):
    client, op_store, _route_executor, _fake_routewise, verify_mock = console_admin
    env_key = dynamic_keys.env_key_id(DEEPSEEK_ENV_SECRET)

    asked = await _mirror_route(client, kind, env_key)

    assert asked.status_code == 403, asked.text
    assert asked.json()["error_code"] == "ADMIN_CONFIRMATION_REQUIRED"
    verify_mock.assert_not_awaited()

    confirmed = await _mirror_route(client, kind, env_key, password=ADMIN_PASSWORD)

    assert confirmed.status_code == 200, confirmed.text
    verify_mock.assert_awaited_once()
    assert verify_mock.await_args.args[0].adapter.config.api_keys == [DEEPSEEK_ENV_SECRET]
    op_store.upsert_provider_route_candidate.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["verify-model", "verify-route", "create-model", "add-route"])
async def test_a_custom_providers_stored_key_goes_to_its_url_unconfirmed(
    env_keyed_custom_provider, kind
):
    """The key added with the provider, for its URL: an ordinary save asks nothing."""
    client, op_store, _route_executor, _fake_routewise, verify_mock = env_keyed_custom_provider
    op_store.get_provider_key_full.return_value = ("deepseek", "deepseek-stored-key-1234567890")

    response = await _mirror_route(client, kind, "db-deepseek")

    assert response.status_code == 200, response.text
    verify_mock.assert_awaited_once()
    assert verify_mock.await_args.args[0].adapter.config.api_keys == [
        "deepseek-stored-key-1234567890"
    ]


# --- a custom provider added without a key: a server that takes none -------------

#: A self-hosted engine on the lab's network, started without ``--api-key``.
GPU_SERVER_URL = "http://10.20.30.40:8000/v1"


def _gpu_box_definition(*, serves_without_key: bool) -> ProviderDefinitionRow:
    return ProviderDefinitionRow(
        provider="gpu-box",
        display_name="GPU box",
        adapter_kind="openai_compat",
        default_base_url=GPU_SERVER_URL,
        status="active",
        created_at=NOW,
        updated_at=NOW,
        serves_without_key=serves_without_key,
    )


@pytest.fixture
def keyless_gpu_server(admin_client):
    """A custom provider ``gpu-box`` added without a key, as Connect GPU server adds one.

    Its definition row records that; a test that gives it a key changes the
    row as the store's trigger would.
    """
    _client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    row = _gpu_box_definition(serves_without_key=True)
    provider_registry.register_provider_definition(row)
    op_store.list_provider_definitions.return_value = [row]
    op_store.get_provider_definition.side_effect = lambda provider: (
        row if provider == "gpu-box" else None
    )
    try:
        yield admin_client
    finally:
        provider_registry.unregister_provider_definition("gpu-box")


async def _gpu_server_route(client, kind: str):
    """Save a route of ``gpu-box`` at its own URL, as a new model or a new route."""
    target = {
        "route_type": "on_demand",
        "upstream_provider": "gpu-box",
        "base_url": GPU_SERVER_URL,
        "deployment_type": "self_hosted",
        "provider_model_id": "Qwen/Qwen3-8B",
        "capabilities": RUNTIME_CAPABILITIES,
    }
    if kind == "create-model":
        payload = {"model_id": "qwen3-8b", "pricing": RUNTIME_PRICING, **target}
        return await client.post("/admin/routing/provider-route-models", json=payload, headers=AUTH)
    return await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast", json=target, headers=AUTH
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["create-model", "add-route"])
async def test_a_custom_provider_added_without_a_key_serves_without_one(keyless_gpu_server, kind):
    client, op_store, _route_executor, _fake_routewise, verify_mock = keyless_gpu_server

    response = await _gpu_server_route(client, kind)

    assert response.status_code == 200, response.text
    assert response.json()["deployment_type"] == "self_hosted"
    # Checked against the server before it was saved, as every route save is.
    verify_mock.assert_awaited_once()
    adapter = verify_mock.await_args.args[0].adapter
    assert adapter.config.api_key is None and not adapter.config.api_keys
    assert "Authorization" not in adapter._build_headers()
    op_store.upsert_provider_route_candidate.assert_awaited_once()


#: A key an administrator adds for ``gpu-box`` on the Keys tab after the fact.
LATER_KEY = "sk-gpu-box-later-1234567890"


def _gpu_server_adapter(route_executor, kind: str):
    """The live adapter a ``_gpu_server_route`` of *kind* installed."""
    model_id = "qwen3-8b" if kind == "create-model" else "minimax-fast"
    return _live_route(route_executor, model_id).raw_adapters[-1][0]


def _holds_later_key(adapter) -> bool:
    pool = adapter._key_pool
    return pool is not None and pool.snapshot_keys() == [LATER_KEY]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["create-model", "add-route"])
async def test_a_key_added_later_joins_a_keyless_route(keyless_gpu_server, kind):
    """Through _install_provider_route_model or _install_route_candidate."""
    client, _op_store, route_executor, _fake_routewise, _verify_mock = keyless_gpu_server
    assert (await _gpu_server_route(client, kind)).status_code == 200
    adapter = _gpu_server_adapter(route_executor, kind)
    assert adapter._key_pool is None

    assert dynamic_keys.add_key_to_provider("gpu-box", LATER_KEY) == 1

    assert _holds_later_key(adapter)


@pytest.mark.asyncio
async def test_a_deleted_keyless_route_takes_no_key_added_later(keyless_gpu_server):
    client, _op_store, route_executor, _fake_routewise, _verify_mock = keyless_gpu_server
    saved = await _gpu_server_route(client, "add-route")
    assert saved.status_code == 200, saved.text
    adapter = _live_route(route_executor, "minimax-fast").raw_adapters[-1][0]
    assert dynamic_keys.get_registered_base_urls("gpu-box") == [GPU_SERVER_URL]

    response = await client.delete(
        f"/admin/routing/provider-route-candidates/minimax-fast/{saved.json()['route_id']}",
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    assert dynamic_keys.get_registered_base_urls("gpu-box") == []
    assert dynamic_keys.add_key_to_provider("gpu-box", "sk-gpu-box-later-1234567890") == 0
    assert adapter._key_pool is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["create-model", "add-route"])
async def test_a_custom_provider_whose_keys_are_disabled_still_cannot_serve(
    keyless_gpu_server, kind
):
    """Disabling a provider's last key stops its routes; it never sends requests without one."""
    client, op_store, _route_executor, _fake_routewise, verify_mock = keyless_gpu_server
    op_store.list_provider_keys.return_value = [
        ProviderKeyRow(
            id="db-gpu-box",
            provider="gpu-box",
            key_prefix="sk-gpu-...7890",
            label="Initial key",
            status="disabled",
            created_at=NOW,
        )
    ]

    response = await _gpu_server_route(client, kind)

    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "No API keys configured for provider 'gpu-box'"
    verify_mock.assert_not_awaited()
    op_store.upsert_provider_route_candidate.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_built_in_provider_without_keys_still_cannot_serve(admin_client, monkeypatch):
    """Only a custom provider can be a server that takes no key; a built-in one is an API."""
    client, _op_store, _route_executor, _fake_routewise, verify_mock = admin_client
    monkeypatch.delenv("MINIMAX_API_KEY", raising=False)

    response = await client.post(
        "/admin/routing/provider-route-models",
        json={
            "model_id": "minimax-direct",
            "route_type": "on_demand",
            "upstream_provider": "minimax",
            "base_url": "https://api.minimax.io/v1",
            "provider_model_id": "MiniMax-M2.5",
            "pricing": RUNTIME_PRICING,
            "capabilities": RUNTIME_CAPABILITIES,
        },
        headers=AUTH,
    )

    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "No API keys configured for provider 'minimax'"
    verify_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_later_key_with_a_minimum_role_joins_a_keyless_route_reserved(
    keyless_gpu_server, caplog
):
    """The tiers a key is given reach a route that had none, as the Keys tab adds it."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = keyless_gpu_server
    with caplog.at_level(logging.WARNING, logger="serving.adapters.dynamic_keys"):
        assert (await _gpu_server_route(client, "add-route")).status_code == 200
    # The route's install read the provider's reservations: there were none.
    assert "tier reservations" not in caplog.text
    adapter = _gpu_server_adapter(route_executor, "add-route")
    op_store.list_provider_key_min_roles.return_value = {LATER_KEY: "admin"}

    await dynamic_keys.load_min_role_declarations_for_provider(op_store, "gpu-box")
    assert dynamic_keys.add_key_to_provider("gpu-box", LATER_KEY) == 1

    assert adapter._key_pool.snapshot_min_roles() == {LATER_KEY: "admin"}
    assert adapter._key_pool.can_serve_role("admin")
    assert not adapter._key_pool.can_serve_role("free")


@pytest.mark.asyncio
async def test_a_keyless_model_that_cannot_be_saved_takes_no_key_added_later(
    keyless_gpu_server,
):
    """_discard_provider_route_model_install unregisters the route it installed."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = keyless_gpu_server
    op_store.upsert_provider_route_candidate.side_effect = RuntimeError("candidates down")

    with pytest.raises(RuntimeError, match="candidates down"):
        await _gpu_server_route(client, "create-model")

    assert "qwen3-8b" not in route_executor.routes
    assert dynamic_keys.get_registered_base_urls("gpu-box") == []
    assert dynamic_keys.add_key_to_provider("gpu-box", LATER_KEY) == 0


@pytest.mark.asyncio
async def test_a_key_added_later_joins_an_edited_keyless_route(keyless_gpu_server):
    """Through _install_route_candidate_edit."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = keyless_gpu_server
    _CandidateTable(op_store)
    saved = await _gpu_server_route(client, "add-route")
    assert saved.status_code == 200, saved.text
    route_id = saved.json()["route_id"]
    _index, before, _weight, _endpoint_id = _live_entry(route_executor, route_id)

    edited = await _patch_candidate(
        client,
        route_id,
        {
            "upstream_provider": "gpu-box",
            "base_url": GPU_SERVER_URL,
            "deployment_type": "self_hosted",
            "provider_model_id": "Qwen/Qwen3-8B-AWQ",
        },
    )

    assert edited.status_code == 200, edited.text
    _index, adapter, _weight, _endpoint_id = _live_entry(route_executor, route_id)
    assert adapter is not before and adapter.config.provider_model_id == "Qwen/Qwen3-8B-AWQ"
    assert dynamic_keys.add_key_to_provider("gpu-box", LATER_KEY) == 1
    assert _holds_later_key(adapter) and before._key_pool is None


def _gpu_server_override() -> dict[str, Any]:
    """minimax-fast's Chutes route, edited to send to ``gpu-box``'s server."""
    return {
        "model_id": "minimax-fast",
        "route_id": CHUTES,
        "provider": "gpu-box",
        "openrouter_sort": None,
        "base_url": GPU_SERVER_URL,
        "api_key_id": None,
        "provider_model_id": "Qwen/Qwen3-8B",
        "quota_limit": 5000,
        "concurrency_limit": None,
        "deployment_type": "self_hosted",
        "updated_at": NOW,
        "updated_by": "seed-admin",
    }


async def _apply_gpu_server_override(client, op_store, route_executor):
    override = _gpu_server_override()
    op_store.list_provider_route_configs_for_model.return_value = [override]
    op_store.list_all_provider_route_configs.return_value = [override]
    await _reconcile_cold_start(client.app.state.services, op_store)
    adapter = _live_route(client, "minimax-fast").raw_adapters[0][0]
    assert adapter.config.base_url == GPU_SERVER_URL and adapter._key_pool is None
    return adapter


@pytest.mark.asyncio
async def test_a_key_added_later_joins_a_catalog_route_edited_to_a_keyless_server(
    keyless_gpu_server,
):
    """Through _install_route_update, as a start restores the edit."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = keyless_gpu_server
    adapter = await _apply_gpu_server_override(client, op_store, route_executor)

    assert dynamic_keys.add_key_to_provider("gpu-box", LATER_KEY) == 1

    assert _holds_later_key(adapter)


@pytest.mark.asyncio
async def test_a_key_added_later_joins_a_restored_keyless_catalog_route(keyless_gpu_server):
    """Through restore_config_provider_route: the route comes back on its edit."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = keyless_gpu_server
    _RouteStateTable(client, op_store, route_executor)
    await _apply_gpu_server_override(client, op_store, route_executor)
    assert (await _remove(client, CHUTES)).status_code == 200
    assert dynamic_keys.get_registered_base_urls("gpu-box") == []

    restored = await _restore(client, CHUTES)

    assert restored.status_code == 200, restored.text
    adapter = _live_route(client, "minimax-fast").raw_adapters[0][0]
    assert adapter.config.base_url == GPU_SERVER_URL
    assert dynamic_keys.add_key_to_provider("gpu-box", LATER_KEY) == 1
    assert _holds_later_key(adapter)


@pytest.mark.asyncio
async def test_a_key_added_later_joins_a_keyless_route_another_process_saved(
    keyless_gpu_server,
):
    """Through _publish_reconciled_entries: a process that reads the route from the store."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = keyless_gpu_server
    table = _CandidateTable(op_store)
    saved = await _gpu_server_route(client, "add-route")
    assert saved.status_code == 200, saved.text
    route_id = saved.json()["route_id"]
    _index, before, _weight, _endpoint_id = _live_entry(route_executor, route_id)
    # Another process edited the route; this one reads the row it wrote.
    row = {**table.rows[("minimax-fast", route_id)], "provider_model_id": "Qwen/Qwen3-8B-AWQ"}
    table.rows[("minimax-fast", route_id)] = row
    services = client.app.state.services

    await services.routing_reconciler.reconcile_model("minimax-fast", op_store=op_store)

    _index, adapter, _weight, _endpoint_id = _live_entry(route_executor, route_id)
    assert adapter is not before and adapter.config.provider_model_id == "Qwen/Qwen3-8B-AWQ"
    assert dynamic_keys.add_key_to_provider("gpu-box", LATER_KEY) == 1
    assert _holds_later_key(adapter)


@pytest.mark.asyncio
async def test_a_keyless_route_lists_that_it_sends_no_key(keyless_gpu_server):
    client, _op_store, _route_executor, _fake_routewise, _verify_mock = keyless_gpu_server
    saved = await _gpu_server_route(client, "add-route")
    assert saved.status_code == 200, saved.text
    assert saved.json()["api_key"] == {
        "id": None,
        "provider": "gpu-box",
        "label": "No key",
        "key_prefix": None,
        "source": "none",
    }

    # Once a key joins it, it sends its provider's keys like any route.
    dynamic_keys.add_key_to_provider("gpu-box", LATER_KEY)
    listed = await client.get("/admin/routing/provider-routes/minimax-fast", headers=AUTH)

    assert listed.status_code == 200, listed.text
    rows = {row["route_id"]: row for row in listed.json()["routes"]}
    assert rows[saved.json()["route_id"]]["api_key"]["source"] == "default"
    assert rows[saved.json()["route_id"]]["api_key"]["label"] == "Provider default"
    assert {row["api_key"]["source"] for row in rows.values()} == {"default"}


@pytest.mark.asyncio
async def test_a_check_of_a_keyless_route_elsewhere_is_refused_in_its_own_words(
    keyless_gpu_server,
):
    """It sends no key, but a key added later would go where it points: save to confirm."""
    client, _op_store, _route_executor, _fake_routewise, verify_mock = keyless_gpu_server

    response = await client.post(
        "/admin/routing/provider-route-verifications/minimax-fast/minimax-fast:chutes-api",
        json={
            "upstream_provider": "gpu-box",
            "base_url": "http://10.99.0.1:8000/v1",
            "deployment_type": "self_hosted",
            "provider_model_id": "Qwen/Qwen3-8B",
        },
        headers=AUTH,
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == (
        "No route of gpu-box goes to http://10.99.0.1:8000. This route sends no API key, but "
        "a key added for gpu-box later would be sent there. Save the route instead: saving "
        "asks you to confirm, checks it against the upstream the same way, and the audit log "
        "records where it points."
    )
    verify_mock.assert_not_awaited()


# --- a custom provider's key-less routes end with its first key ---------------------


def _gpu_box_key_row(status: str = "active") -> ProviderKeyRow:
    return ProviderKeyRow(
        id="db-gpu-box",
        provider="gpu-box",
        key_prefix="sk-gpu-b...7890",
        label="Later",
        status=status,
        created_at=NOW,
    )


async def _fails_before_any_io(adapter) -> bool:
    try:
        await adapter._post_with_pool("http://127.0.0.1:9/never", {})
    except KeyPoolExhausted:
        return True
    return False


@pytest.mark.asyncio
async def test_deleting_the_key_a_keyless_provider_was_given_stops_its_routes(
    keyless_gpu_server,
):
    """Given a key, it needs one: live, for a new route, and after a restart."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = keyless_gpu_server
    assert (await _gpu_server_route(client, "add-route")).status_code == 200
    adapter = _gpu_server_adapter(route_executor, "add-route")
    # The Keys tab adds a key: its row, and the definition the trigger cleared.
    cleared = _gpu_box_definition(serves_without_key=False)
    op_store.get_provider_definition.side_effect = lambda provider: (
        cleared if provider == "gpu-box" else None
    )
    op_store.list_provider_keys.return_value = [_gpu_box_key_row()]
    assert dynamic_keys.add_key_to_provider("gpu-box", LATER_KEY) == 1

    # ... and deletes it.
    op_store.list_provider_keys.return_value = []
    assert dynamic_keys.remove_key_from_provider("gpu-box", LATER_KEY) == 1

    assert await _fails_before_any_io(adapter)
    response = await _gpu_server_route(client, "create-model")
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "No API keys configured for provider 'gpu-box'"
    # A restart rebuilds its stored routes with an empty key pool, never key-less.
    dynamic_keys.reset()
    restored = await provider_routes._resolve_credentials_http(
        op_store, key_provider="gpu-box", api_key_id=None, restoring=True
    )
    assert (restored.api_key, restored.api_keys) == (None, [])
    assert not restored.serves_without_key


@pytest.mark.asyncio
async def test_a_provider_created_with_a_key_never_serves_without_one(keyless_gpu_server):
    """Its last key deleted, its routes are refused, as before key-less providers."""
    client, op_store, _route_executor, _fake_routewise, verify_mock = keyless_gpu_server
    created_with_a_key = _gpu_box_definition(serves_without_key=False)
    op_store.get_provider_definition.side_effect = lambda provider: (
        created_with_a_key if provider == "gpu-box" else None
    )

    response = await _gpu_server_route(client, "add-route")

    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "No API keys configured for provider 'gpu-box'"
    verify_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_disabled_catalog_key_keeps_a_keyless_provider_refused(keyless_gpu_server):
    """A catalog route's own key pools under the provider; disabled, it is in no list."""
    client, op_store, _route_executor, _fake_routewise, verify_mock = keyless_gpu_server
    # The fixture's catalog adapters carry their own key, as a catalog route can.
    catalog = _compat_adapter(
        provider="gpu-box",
        endpoint_id="qwen3-8b:catalog-api",
        base_url=GPU_SERVER_URL,
        provider_model_id="Qwen/Qwen3-8B",
    )
    [catalog_key] = catalog.config.api_keys
    dynamic_keys.register_adapter_for_provider("gpu-box", catalog)
    key_hash = dynamic_keys.env_key_hash(catalog_key)
    dynamic_keys.disable_env_key_for_provider("gpu-box", catalog_key, key_hash)
    op_store.list_disabled_provider_env_key_hashes.return_value = {key_hash}
    assert dynamic_keys.env_key_candidates("gpu-box") == []

    response = await _gpu_server_route(client, "add-route")

    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "No API keys configured for provider 'gpu-box'"
    verify_mock.assert_not_awaited()


# --- a custom provider this process has not loaded yet, and OpenRouter pins ---------


@pytest.fixture
def unsynced_gpu_server(admin_client):
    """``gpu-box`` added without a key through another process, which this one has not loaded.

    Its definition row is in the store, and this process loads it at its next
    routing refresh. Until then a name it has no provider for reads as an
    OpenRouter provider pin.
    """
    _client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    row = _gpu_box_definition(serves_without_key=True)
    op_store.get_provider_definition.side_effect = lambda provider: (
        row if provider == "gpu-box" else None
    )
    assert provider_registry.get_provider_definition("gpu-box") is None
    try:
        yield admin_client
    finally:
        provider_registry.unregister_provider_definition("gpu-box")


def _goes_to_gpu_server_without_a_key(adapter) -> bool:
    """Whether *adapter* is a route of ``gpu-box`` itself, sending no key to its server."""
    return (
        adapter.registered_kind == "openai_compat"
        and adapter.config.base_url == GPU_SERVER_URL
        and adapter._key_pool is None
        and "Authorization" not in adapter._build_headers()
    )


#: ``gpu-box``'s definition row once an administrator disabled the provider.
DISABLED_GPU_BOX = ProviderDefinitionRow(
    provider="gpu-box",
    display_name="GPU box",
    adapter_kind="openai_compat",
    default_base_url=GPU_SERVER_URL,
    status="disabled",
    created_at=NOW,
    updated_at=NOW,
    serves_without_key=True,
)

#: What a route of ``gpu-box`` is told where no provider by that name is defined.
NO_GPU_BOX = (
    "No provider named 'gpu-box' is defined here, so this route would be an OpenRouter route "
    "pinned to 'gpu-box', which sends this deployment's OpenRouter keys and goes only to "
    "https://openrouter.ai, not http://10.20.30.40:8000. Create the provider first."
)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["create-model", "add-route"])
async def test_a_save_loads_a_provider_this_process_has_not_loaded_yet(unsynced_gpu_server, kind):
    """The Connect GPU server dialog saves at once, on whichever process answers."""
    client, op_store, route_executor, _fake_routewise, verify_mock = unsynced_gpu_server

    response = await _gpu_server_route(client, kind)

    assert response.status_code == 200, response.text
    assert provider_registry.get_provider_definition("gpu-box") is not None
    assert _goes_to_gpu_server_without_a_key(verify_mock.await_args.args[0].adapter)
    assert _goes_to_gpu_server_without_a_key(_gpu_server_adapter(route_executor, kind))
    assert op_store.upsert_provider_route_candidate.await_args.args[3] == "gpu-box"


@pytest.mark.asyncio
async def test_an_edit_loads_a_provider_this_process_has_not_loaded_yet(unsynced_gpu_server):
    """A runtime route of another provider, moved to the server."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = unsynced_gpu_server
    _CandidateTable(op_store)
    await _add_minimax_runtime_route(client, op_store)
    op_store.list_provider_keys_full.return_value = []

    edited = await _patch_candidate(
        client,
        MINIMAX_ROUTE_ID,
        {
            "upstream_provider": "gpu-box",
            "base_url": GPU_SERVER_URL,
            "deployment_type": "self_hosted",
            "provider_model_id": "Qwen/Qwen3-8B",
        },
    )

    assert edited.status_code == 200, edited.text
    _index, adapter, _weight, _endpoint_id = _live_entry(route_executor, MINIMAX_ROUTE_ID)
    assert _goes_to_gpu_server_without_a_key(adapter)


@pytest.mark.asyncio
async def test_a_catalog_route_edit_loads_a_provider_this_process_has_not_loaded_yet(
    unsynced_gpu_server,
):
    client, _op_store, route_executor, _fake_routewise, _verify_mock = unsynced_gpu_server

    response = await client.put(
        f"/admin/routing/provider-routes/{YAML_ROUTE_PATH}",
        json={
            "upstream_provider": "gpu-box",
            "base_url": GPU_SERVER_URL,
            "deployment_type": "self_hosted",
            "provider_model_id": "Qwen/Qwen3-8B",
        },
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    assert _goes_to_gpu_server_without_a_key(
        _route_adapter(route_executor, "minimax-fast:featherless-api")
    )


@pytest.mark.asyncio
async def test_a_check_loads_a_provider_this_process_has_not_loaded_yet(unsynced_gpu_server):
    client, _op_store, _route_executor, _fake_routewise, verify_mock = unsynced_gpu_server

    response = await client.post(
        "/admin/routing/provider-route-candidate-verifications/minimax-fast",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "on_demand",
            "upstream_provider": "gpu-box",
            "base_url": GPU_SERVER_URL,
            "deployment_type": "self_hosted",
            "provider_model_id": "Qwen/Qwen3-8B",
            "weight": 1,
        },
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    assert _goes_to_gpu_server_without_a_key(verify_mock.await_args.args[0].adapter)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["create-model", "add-route"])
@pytest.mark.parametrize("stored", [None, DISABLED_GPU_BOX], ids=["no-row", "disabled-row"])
async def test_a_route_to_a_provider_no_process_has_is_refused_not_pinned_there(
    admin_client, kind, stored
):
    """Read as an OpenRouter pin, it would send OpenRouter's keys to the server."""
    client, op_store, _route_executor, _fake_routewise, verify_mock = admin_client
    op_store.get_provider_definition.return_value = stored

    response = await _gpu_server_route(client, kind)

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == NO_GPU_BOX
    op_store.get_provider_definition.assert_awaited_with("gpu-box")
    assert provider_registry.get_provider_definition("gpu-box") is None
    verify_mock.assert_not_awaited()
    op_store.upsert_provider_route_candidate.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_definition_that_cannot_be_read_is_a_503_not_a_pin(admin_client):
    client, op_store, _route_executor, _fake_routewise, verify_mock = admin_client
    op_store.get_provider_definition.side_effect = RuntimeError("definitions down")

    response = await _gpu_server_route(client, "add-route")

    assert response.status_code == 503, response.text
    assert response.json()["detail"] == (
        "Failed to load the definition of provider gpu-box: definitions down"
    )
    verify_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_only_a_name_that_would_read_as_a_pin_is_looked_up(admin_client):
    """A pin, a built-in target or a provider this process knows is not read again."""
    _client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    dynamic_keys.register_known_provider("sglang")

    for provider in ("openrouter", "openrouter[parasail]", "parasail", "chutes", "sglang"):
        await provider_routes._load_unsynced_provider(op_store, provider)
    op_store.get_provider_definition.assert_not_awaited()

    await provider_routes._load_unsynced_provider(op_store, "gpu-box")
    op_store.get_provider_definition.assert_awaited_once_with("gpu-box")


#: Verify, for a new route, a new model and an edited catalog route.
CHECKS = [
    pytest.param(
        "/admin/routing/provider-route-candidate-verifications/minimax-fast",
        {"capabilities": RUNTIME_CAPABILITIES, "route_type": "on_demand", "weight": 1},
        id="add-route",
    ),
    pytest.param(
        "/admin/routing/provider-route-model-verifications",
        {
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "on_demand",
            "model_id": "deepseek-v4-flash",
            "pricing": RUNTIME_PRICING,
        },
        id="create-model",
    ),
    pytest.param(
        "/admin/routing/provider-route-verifications/minimax-fast/minimax-fast:chutes-api",
        {},
        id="edit-route",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "body"), CHECKS)
async def test_a_check_of_a_name_no_provider_has_is_refused_unless_at_openrouter(
    admin_client, path, body
):
    """Read as an OpenRouter pin, it would send OpenRouter's keys to the server."""
    client, op_store, _route_executor, _fake_routewise, verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")

    response = await client.post(
        path,
        json={
            **body,
            **OPENROUTER_PARASAIL_TARGET,
            "upstream_provider": "gpu-box",
            "openrouter_provider": None,
            "base_url": GPU_SERVER_URL,
        },
        headers=AUTH,
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == NO_GPU_BOX
    verify_mock.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "body"), CHECKS)
async def test_a_check_of_an_openrouter_pin_elsewhere_is_refused_as_any_new_host_is(
    admin_client, path, body
):
    """A pin named as one keeps every provider's rule: Verify sends no key to a new host."""
    client, op_store, _route_executor, _fake_routewise, verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")

    response = await client.post(
        path,
        json={**body, **OPENROUTER_PARASAIL_TARGET, "base_url": GPU_SERVER_URL},
        headers=AUTH,
    )

    assert response.status_code == 422, response.text
    assert (
        "API keys to http://10.20.30.40:8000, where no route of that provider"
        in response.json()["detail"]
    )
    verify_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_name_no_provider_has_still_pins_openrouter_at_its_api(admin_client):
    """An OpenRouter provider the catalog of targets does not list, saved as a catalog edit."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")

    response = await client.put(
        f"/admin/routing/provider-routes/{YAML_ROUTE_PATH}",
        json={
            **OPENROUTER_PARASAIL_TARGET,
            "upstream_provider": "novita",
            "openrouter_provider": None,
        },
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    op_store.get_provider_definition.assert_awaited_with("novita")
    adapter = _route_adapter(route_executor, "minimax-fast:featherless-api")
    assert adapter.registered_kind == "openrouter[novita]"
    assert adapter.config.base_url == "https://openrouter.ai/api/v1"


def _orphan_gpu_box_row() -> dict[str, Any]:
    """A stored route of ``gpu-box``, which no provider here is."""
    return {
        **_stored_runtime_row(("deepseek-v4-flash:gpu-box-api", "gpu-box"), RUNTIME_CAPABILITIES),
        "base_url": GPU_SERVER_URL,
        "api_key_id": None,
        "provider_model_id": "Qwen/Qwen3-8B",
    }


@pytest.mark.asyncio
async def test_a_stored_route_of_a_provider_that_is_gone_is_left_out_at_start(admin_client, caplog):
    """OpenRouter's own routes come back, pinned or not; one read as a pin elsewhere does not."""
    with caplog.at_level(logging.WARNING):
        restored = await _restore_runtime_rows(
            admin_client,
            [
                _stored_runtime_row(FIRST_ROUTE, RUNTIME_CAPABILITIES),
                _stored_runtime_row(SECOND_ROUTE, RUNTIME_CAPABILITIES),
                _orphan_gpu_box_row(),
            ],
        )

    assert set(restored) == {FIRST_ROUTE[0], SECOND_ROUTE[0]}
    assert restored[SECOND_ROUTE[0]].registered_kind == "openrouter[parasail]"
    assert "route_id=deepseek-v4-flash:gpu-box-api" in caplog.text
    assert NO_GPU_BOX in caplog.text


#: An OpenRouter proxy: OpenRouter's API, reached through another host.
OPENROUTER_PROXY_URL = "https://openrouter-proxy.example/api/v1"
#: Each way a route names an OpenRouter pin, by the kind it is built as.
OPENROUTER_PINS = {
    "openrouter[parasail]": {"upstream_provider": "parasail", "openrouter_provider": None},
    "openrouter[deepinfra]": {"upstream_provider": "deepinfra", "openrouter_provider": None},
    "openrouter[novita]": {"upstream_provider": "openrouter", "openrouter_provider": "novita"},
}
#: Stored routes of those pins through the proxy, by route id: (provider, kind).
PROXY_PIN_ROUTES = {
    "deepseek-v4-flash:parasail-proxy": ("parasail", "openrouter[parasail]"),
    "deepseek-v4-flash:deepinfra-proxy": ("deepinfra", "openrouter[deepinfra]"),
    "deepseek-v4-flash:novita-proxy": ("openrouter[novita]", "openrouter[novita]"),
}


def _proxy_pin_rows() -> list[dict[str, Any]]:
    """OpenRouter's pins at its API and through the proxy, and a route of ``gpu-box``."""
    return [
        _stored_runtime_row(SECOND_ROUTE, RUNTIME_CAPABILITIES),
        *(
            {
                **_stored_runtime_row((route_id, provider), RUNTIME_CAPABILITIES),
                "base_url": OPENROUTER_PROXY_URL,
            }
            for route_id, (provider, _kind) in PROXY_PIN_ROUTES.items()
        ),
        _orphan_gpu_box_row(),
    ]


def _assert_pins_through_the_proxy(adapters: dict[str, Any]) -> None:
    """The pins came back as they were saved; the route of ``gpu-box`` did not."""
    assert set(adapters) == {SECOND_ROUTE[0], *PROXY_PIN_ROUTES}
    assert adapters[SECOND_ROUTE[0]].config.base_url == "https://openrouter.ai/api/v1"
    for route_id, (_provider, kind) in PROXY_PIN_ROUTES.items():
        assert adapters[route_id].registered_kind == kind
        assert adapters[route_id].config.base_url == OPENROUTER_PROXY_URL


@pytest.mark.asyncio
async def test_openrouter_pins_through_a_proxy_come_back_at_start(admin_client, caplog):
    """A pin named as one goes where it was saved; only a name no provider has is held back."""
    with caplog.at_level(logging.WARNING):
        restored = await _restore_runtime_rows(admin_client, _proxy_pin_rows())

    _assert_pins_through_the_proxy(restored)
    assert NO_GPU_BOX in caplog.text


@pytest.mark.asyncio
async def test_openrouter_pins_through_a_proxy_are_built_and_kept_by_the_refresh(admin_client):
    """Another process saved them: this one builds them, then keeps them as they are."""
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    services = client.app.state.services
    rows = _proxy_pin_rows()

    async def refresh() -> dict[str, Any]:
        await _reconcile_stored_model(
            services,
            op_store,
            "deepseek-v4-flash",
            candidates=rows,
            configs=[],
            strategy="fixed",
            required_role="admin",
        )
        return {
            adapter.config.route_metadata["route_id"]: adapter
            for adapter, _weight, _endpoint_id in _live_route(
                services, "deepseek-v4-flash"
            ).raw_adapters
        }

    built = await refresh()
    _assert_pins_through_the_proxy(built)

    kept = await refresh()
    assert all(kept[route_id] is adapter for route_id, adapter in built.items())


@pytest.mark.asyncio
async def test_a_stored_catalog_route_edit_onto_a_provider_that_is_gone_is_not_applied(
    admin_client, caplog
):
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    override = _gpu_server_override()
    op_store.list_provider_route_configs_for_model.return_value = [override]
    op_store.list_all_provider_route_configs.return_value = [override]

    with caplog.at_level(logging.WARNING):
        await _reconcile_cold_start(client.app.state.services, op_store)

    adapter = _live_route(client, "minimax-fast").raw_adapters[0][0]
    assert adapter.config.base_url == "https://llm.chutes.ai/v1"
    assert NO_GPU_BOX in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("defined", [True, False], ids=["defined-since", "not-defined"])
async def test_the_refresh_replaces_a_route_built_as_an_openrouter_pin_to_a_server(
    admin_client, monkeypatch, defined
):
    """As a process built one before a save loaded a provider it had not loaded yet."""
    from serving.routing_runtime import specs as runtime_specs

    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    _CandidateTable(op_store)
    refuse = provider_routes._refuse_openrouter_pin_elsewhere
    runtime_refuse = runtime_specs.refuse_openrouter_pin_elsewhere
    monkeypatch.setattr(provider_routes, "_load_unsynced_provider", AsyncMock())
    monkeypatch.setattr(provider_routes, "_refuse_openrouter_pin_elsewhere", lambda *_: None)
    monkeypatch.setattr(runtime_specs, "refuse_openrouter_pin_elsewhere", lambda *_: None)
    monkeypatch.setattr(provider_routes, "confirm_administrator", AsyncMock())
    saved = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "on_demand",
            "upstream_provider": "gpu-box",
            "base_url": GPU_SERVER_URL,
            "deployment_type": "self_hosted",
            "provider_model_id": "Qwen/Qwen3-8B",
            "password": "confirmed",
        },
        headers=AUTH,
    )
    assert saved.status_code == 200, saved.text
    route_id = saved.json()["route_id"]
    _index, misbuilt, _weight, _endpoint_id = _live_entry(route_executor, route_id)
    # OpenRouter's keys, going to the server.
    assert misbuilt.registered_kind == "openrouter[gpu-box]"
    assert misbuilt.config.base_url == GPU_SERVER_URL and provider_routes._route_secrets(misbuilt)
    monkeypatch.setattr(provider_routes, "_refuse_openrouter_pin_elsewhere", refuse)
    monkeypatch.setattr(runtime_specs, "refuse_openrouter_pin_elsewhere", runtime_refuse)
    if defined:
        row = _gpu_box_definition(serves_without_key=True)
        provider_registry.register_provider_definition(row)
        op_store.get_provider_definition.side_effect = lambda provider: (
            row if provider == "gpu-box" else None
        )
    services = client.app.state.services

    try:
        await services.routing_reconciler.reconcile_model("minimax-fast", op_store=op_store)
    finally:
        provider_registry.unregister_provider_definition("gpu-box")

    live = [entry[0] for entry in route_executor.routes["minimax-fast"].raw_adapters]
    assert misbuilt not in live
    if defined:
        _index, adapter, _weight, _endpoint_id = _live_entry(route_executor, route_id)
        assert _goes_to_gpu_server_without_a_key(adapter)
    else:
        assert all(adapter.config.route_metadata.get("route_id") != route_id for adapter in live)


# --- which providers serve without a key, as the console lists them ---------------


def _option(response, provider: str) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    return {option["provider"]: option for option in response.json()["provider_options"]}[provider]


@pytest.mark.asyncio
async def test_route_options_mark_a_custom_provider_that_serves_without_a_key(keyless_gpu_server):
    client, op_store, _route_executor, _fake_routewise, _verify_mock = keyless_gpu_server

    listed = await client.get("/admin/routing/provider-routes", headers=AUTH)

    assert _option(listed, "gpu-box")["serves_without_key"] is True
    others = [o for o in listed.json()["provider_options"] if o["provider"] != "gpu-box"]
    assert others and not any(option["serves_without_key"] for option in others)
    # Its first key ends that: the key row, and the record the trigger cleared.
    cleared = _gpu_box_definition(serves_without_key=False)
    op_store.get_provider_definition.side_effect = lambda provider: (
        cleared if provider == "gpu-box" else None
    )
    op_store.list_provider_keys.return_value = [_gpu_box_key_row()]
    listed = await client.get("/admin/routing/provider-routes/minimax-fast", headers=AUTH)
    assert _option(listed, "gpu-box")["serves_without_key"] is False


@pytest.mark.asyncio
async def test_route_options_still_list_when_that_cannot_be_read(keyless_gpu_server, caplog):
    """Shown, never relied on: a save resolves its key material again."""
    client, op_store, _route_executor, _fake_routewise, _verify_mock = keyless_gpu_server
    op_store.get_provider_definition.side_effect = RuntimeError("definitions down")

    with caplog.at_level(logging.WARNING, logger=provider_routes.logger.name):
        listed = await client.get("/admin/routing/provider-routes", headers=AUTH)

    assert _option(listed, "gpu-box")["serves_without_key"] is False
    assert "Could not tell whether provider gpu-box serves without a key" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("api_key_id", ["db-minimax", None], ids=["named-key", "provider-keys"])
async def test_a_check_never_sends_a_stored_key_to_a_host_its_routes_do_not_use(
    admin_client, api_key_id
):
    """Verify saves nothing, so a base URL of anyone's choosing would collect the key unseen."""
    client, op_store, _route_executor, _fake_routewise, verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("minimax", "cpk-stored-minimax-secret")
    op_store.list_provider_keys_full.return_value = ["cpk-stored-minimax-secret"]
    audit = provider_routes.log_admin_action
    audit.reset_mock()

    response = await client.post(
        "/admin/routing/provider-route-candidate-verifications/minimax-fast",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "on_demand",
            "upstream_provider": "minimax",
            "base_url": "https://keys.attacker.example/v1",
            "api_key_id": api_key_id,
            "provider_model_id": "anything",
            "weight": 1,
        },
        headers=AUTH,
    )

    assert response.status_code == 422, response.text
    assert "keys.attacker.example" in response.json()["detail"]
    assert "cpk-stored-minimax-secret" not in response.text
    verify_mock.assert_not_awaited()
    op_store.upsert_provider_route_candidate.assert_not_awaited()
    audit.assert_awaited_once()
    call = audit.await_args.kwargs
    assert call["action"] == "routing.provider_routes.verify"
    assert call["success"] is False
    assert call["details"]["base_url"] == "https://keys.attacker.example/v1"
    assert call["details"]["api_key_id"] == api_key_id
    assert "cpk-stored-minimax-secret" not in repr(call)


@pytest.mark.asyncio
async def test_every_check_is_audited_with_its_outcome(admin_client):
    client, op_store, _route_executor, _fake_routewise, verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    audit = provider_routes.log_admin_action
    body = {
        "capabilities": RUNTIME_CAPABILITIES,
        "route_type": "on_demand",
        "upstream_provider": "openrouter",
        "openrouter_provider": "parasail",
        "base_url": "https://openrouter.ai/api/v1",
        "api_key_id": "db-openrouter",
        "provider_model_id": "minimax/minimax-m2.5",
        "weight": 1,
    }
    path = "/admin/routing/provider-route-candidate-verifications/minimax-fast"

    audit.reset_mock()
    assert (await client.post(path, json=body, headers=AUTH)).status_code == 200
    ok = audit.await_args.kwargs
    assert (ok["action"], ok["success"]) == ("routing.provider_routes.verify", True)
    assert ok["target"] == AuditTarget.model("minimax-fast")
    assert ok["details"]["upstream_provider"] == "openrouter[parasail]"

    audit.reset_mock()
    verify_mock.side_effect = HTTPException(status_code=400, detail="Provider said no")
    assert (await client.post(path, json=body, headers=AUTH)).status_code == 400
    failed = audit.await_args.kwargs
    assert failed["success"] is False
    assert failed["details"]["error"] == "Provider said no"


# --- a save checks its upstream as Verify does, and asks first for a new host --

#: A host no route of OpenRouter sends its keys to.
NEW_HOST_URL = "https://keys.elsewhere.example/v1"
ADMIN_PASSWORD = "correct-admin-password"
#: A password that is not the administrator's.
WRONG_PASSWORD = "wrong-password"
SAVES = ["add-route", "create-model", "edit-runtime-route", "edit-config-route"]
#: The store write each save makes once its check passed.
SAVE_WRITES = {
    "add-route": "upsert_provider_route_candidate",
    "create-model": "upsert_provider_route_candidate",
    "edit-runtime-route": "update_provider_route_candidate",
    "edit-config-route": "upsert_provider_route_config",
}


async def _prepare_save(client, op_store, save: str) -> None:
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    if save == "edit-runtime-route":
        _CandidateTable(op_store)
        await _add_minimax_runtime_route(client, op_store)
    provider_routes.log_admin_action.reset_mock()
    provider_routes._verify_provider_route.reset_mock()
    getattr(op_store, SAVE_WRITES[save]).reset_mock()


async def _save(client, save: str, **body: Any):
    """Save an OpenRouter target through *save*, one of the four paths that check upstream."""
    target = {**OPENROUTER_PARASAIL_TARGET, **body}
    if save == "add-route":
        return await client.post(
            "/admin/routing/provider-route-candidates/minimax-fast",
            json={"capabilities": RUNTIME_CAPABILITIES, "route_type": "on_demand", **target},
            headers=AUTH,
        )
    if save == "create-model":
        return await client.post(
            "/admin/routing/provider-route-models",
            json={
                "capabilities": RUNTIME_CAPABILITIES,
                "route_type": "on_demand",
                "model_id": "deepseek-v4-flash",
                "pricing": RUNTIME_PRICING,
                **target,
                "provider_model_id": "deepseek/deepseek-v4-flash",
            },
            headers=AUTH,
        )
    if save == "edit-runtime-route":
        return await _patch_candidate(client, MINIMAX_ROUTE_ID, target)
    return await client.put(
        f"/admin/routing/provider-routes/{YAML_ROUTE_PATH}",
        json={**target, "upstream_provider": "parasail", "openrouter_provider": None},
        headers=AUTH,
    )


@pytest.fixture
def console_admin(admin_client, monkeypatch):
    """An administrator signed in to the console with a password and no authenticator."""
    client, op_store, *_ = admin_client
    # Before the first request builds the app's middleware.
    install_exception_handlers(client.app)

    async def console_session(request: Request) -> str:
        request.state.admin_user_id = "u-admin"
        request.state.admin_session_id = "sid-1"
        request.state.audit_actor = AuditActor.admin("u-admin", "127.0.0.1")
        return "admin@example.com"

    client.app.dependency_overrides[verify_admin_access] = console_session
    op_store.get_user_by_id = AsyncMock(
        return_value={
            "id": "u-admin",
            "email": "admin@example.com",
            "password_hash": "stored-hash",
            "phone": None,
            "phone_verified": False,
        }
    )
    monkeypatch.setattr(
        password_utils, "verify_password", lambda plain, _hash: plain == ADMIN_PASSWORD
    )
    monkeypatch.setattr(reauthentication, "confirmed_by_two_factor", AsyncMock(return_value=False))
    reset_login_rate_limit_state()
    yield admin_client
    reset_login_rate_limit_state()


@pytest.mark.asyncio
@pytest.mark.parametrize("save", SAVES)
async def test_a_save_audits_its_upstream_check_even_when_it_fails(admin_client, save):
    client, op_store, _route_executor, _fake_routewise, verify_mock = admin_client
    await _prepare_save(client, op_store, save)
    verify_mock.side_effect = HTTPException(status_code=400, detail="Provider said no")

    response = await _save(client, save)

    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "Provider said no"
    getattr(op_store, SAVE_WRITES[save]).assert_not_awaited()
    assert _audited_actions() == ["routing.provider_routes.verify"]
    call = provider_routes.log_admin_action.await_args.kwargs
    assert call["success"] is False
    assert call["details"]["error"] == "Provider said no"
    assert call["details"]["base_url"] == "https://openrouter.ai/api/v1"
    assert call["details"]["api_key_id"] == "db-openrouter"
    # A config route's edit names the pinned provider as its own upstream.
    pinned = "parasail" if save == "edit-config-route" else "openrouter[parasail]"
    assert call["details"]["upstream_provider"] == pinned


def _refused_confirmations(status_code: int) -> list[dict[str, Any]]:
    """The audit rows of refused confirmations, checked to be nothing else."""
    rows = [call.kwargs for call in provider_routes.log_admin_action.await_args_list]
    for row in rows:
        assert row["action"] == "routing.provider_routes.verify"
        assert row["success"] is False
        assert row["details"]["error"] == f"the confirmation was refused (HTTP {status_code})"
        assert row["details"]["confirmation_refused"] is True
        assert row["details"]["base_url"] == NEW_HOST_URL
        assert row["details"]["api_key_id"] == "db-openrouter"
    return rows


@pytest.mark.asyncio
@pytest.mark.parametrize("save", SAVES)
async def test_the_admin_token_cannot_send_a_providers_keys_to_a_new_host(
    admin_client, refused_confirmations, save
):
    client, op_store, _route_executor, _fake_routewise, verify_mock = admin_client
    await _prepare_save(client, op_store, save)

    responses = [
        await _save(client, save, base_url=NEW_HOST_URL),
        await _save(client, save, base_url=NEW_HOST_URL, password=WRONG_PASSWORD),
    ]

    for response in responses:
        assert response.status_code == 403, response.text
        assert "admin token cannot confirm" in response.json()["detail"]
    verify_mock.assert_not_awaited()
    getattr(op_store, SAVE_WRITES[save]).assert_not_awaited()
    # Nothing was sent, and each refused attempt is on record, without the password.
    refused = _refused_confirmations(403)
    assert len(refused) == 2
    assert WRONG_PASSWORD not in repr(refused)
    refused_confirmations.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("save", SAVES)
async def test_a_new_host_is_confirmed_before_anything_is_sent(console_admin, save):
    client, op_store, _route_executor, _fake_routewise, verify_mock = console_admin
    await _prepare_save(client, op_store, save)

    asked = await _save(client, save, base_url=NEW_HOST_URL)

    # Asked first, with nothing checked: asking costs no sign-in attempt and,
    # being the console's ordinary way to a confirmed save, leaves no audit row.
    assert asked.status_code == 403, asked.text
    assert asked.json()["error_code"] == "ADMIN_CONFIRMATION_REQUIRED"
    assert "the provider's stored API keys" in asked.json()["detail"]
    provider_routes.log_admin_action.assert_not_awaited()

    wrong = await _save(client, save, base_url=NEW_HOST_URL, password=WRONG_PASSWORD)

    assert wrong.status_code == 400, wrong.text
    assert op_store.get_user_by_id.await_count == 1
    verify_mock.assert_not_awaited()
    getattr(op_store, SAVE_WRITES[save]).assert_not_awaited()
    # The refused password is on record as a failed check; the password is not.
    (refused,) = _refused_confirmations(400)
    assert refused["actor"] == AuditActor.admin("u-admin", "127.0.0.1")
    assert WRONG_PASSWORD not in repr(refused)


@pytest.mark.asyncio
async def test_a_code_the_session_owes_is_asked_for_and_not_audited(console_admin, monkeypatch):
    """The console answers a code it owes with its two-factor prompt and saves again."""
    client, op_store, _route_executor, _fake_routewise, verify_mock = console_admin
    monkeypatch.setattr(
        reauthentication,
        "confirmed_by_two_factor",
        AsyncMock(side_effect=TwoFactorRequiredError("stale", "Sending the keys")),
    )
    await _prepare_save(client, op_store, "add-route")

    response = await _save(client, "add-route", base_url=NEW_HOST_URL, password="")

    assert response.status_code == 403, response.text
    assert response.json()["error_code"] == "TWO_FACTOR_REQUIRED"
    verify_mock.assert_not_awaited()
    op_store.upsert_provider_route_candidate.assert_not_awaited()
    provider_routes.log_admin_action.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base_url", "goes_there"),
    [
        ("http://openrouter.ai/api/v1", False),
        ("https://openrouter.ai:8443/api/v1", False),
        ("https://openrouter.ai:443/api/v1", True),
    ],
    ids=["plain-http", "another-port", "the-https-port-spelled-out"],
)
async def test_the_providers_host_counts_only_with_its_scheme_and_port(
    admin_client, base_url, goes_there
):
    """The keys go to OpenRouter over https on 443: plain http or another port is somewhere new."""
    client, op_store, _route_executor, _fake_routewise, verify_mock = admin_client
    await _prepare_save(client, op_store, "add-route")

    response = await _save(client, "add-route", base_url=base_url)

    if goes_there:
        assert response.status_code == 200, response.text
        verify_mock.assert_awaited_once()
        return
    # The admin token cannot confirm, so it cannot send the keys there.
    assert response.status_code == 403, response.text
    assert "admin token cannot confirm" in response.json()["detail"]
    verify_mock.assert_not_awaited()
    op_store.upsert_provider_route_candidate.assert_not_awaited()


@pytest.mark.asyncio
async def test_verify_refuses_another_scheme_or_port_on_the_providers_host(admin_client):
    base_url = "http://openrouter.ai/api/v1"
    client, op_store, _route_executor, _fake_routewise, verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    provider_routes.log_admin_action.reset_mock()

    response = await client.post(
        "/admin/routing/provider-route-candidate-verifications/minimax-fast",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "on_demand",
            **OPENROUTER_PARASAIL_TARGET,
            "base_url": base_url,
        },
        headers=AUTH,
    )

    assert response.status_code == 422, response.text
    assert (
        "API keys to http://openrouter.ai, where no route of that provider"
        in response.json()["detail"]
    )
    verify_mock.assert_not_awaited()
    refused = provider_routes.log_admin_action.await_args.kwargs
    assert refused["success"] is False
    assert refused["details"]["base_url"] == base_url


@pytest.mark.parametrize(
    ("url", "origin"),
    [
        ("https://api.example.com/v1", ("https", "api.example.com", 443)),
        ("api.example.com/v1", ("https", "api.example.com", 443)),
        ("HTTP://API.Example.com.:8080/v1", ("http", "api.example.com", 8080)),
        ("http://gpu-box.lan/v1", ("http", "gpu-box.lan", 80)),
        ("https://[2001:DB8::1]:8443/v1", ("https", "2001:db8::1", 8443)),
        ("ftp://api.example.com", None),
        ("https://api.example.com:99999", None),
        ("https:///v1", None),
        ("", None),
    ],
)
def test_url_origin_is_scheme_host_and_effective_port(url, origin):
    assert provider_routes._url_origin(url) == origin


def test_origin_text_leaves_out_only_the_schemes_own_port():
    assert provider_routes._origin_text(("https", "api.example.com", 443)) == (
        "https://api.example.com"
    )
    assert provider_routes._origin_text(("http", "api.example.com", 443)) == (
        "http://api.example.com:443"
    )
    assert provider_routes._origin_text(("https", "2001:db8::1", 8443)) == (
        "https://[2001:db8::1]:8443"
    )


@pytest.mark.asyncio
async def test_a_confirmed_save_to_a_new_host_is_checked_and_audited(console_admin):
    client, op_store, _route_executor, _fake_routewise, verify_mock = console_admin
    await _prepare_save(client, op_store, "add-route")

    response = await _save(client, "add-route", base_url=NEW_HOST_URL, password=ADMIN_PASSWORD)

    assert response.status_code == 200, response.text
    verify_mock.assert_awaited_once()
    op_store.upsert_provider_route_candidate.assert_awaited_once()
    assert _audited_actions() == [
        "routing.provider_routes.verify",
        "routing.provider_routes.candidate.create",
    ]
    check = provider_routes.log_admin_action.await_args_list[0].kwargs
    assert check["success"] is True
    assert check["actor"] == AuditActor.admin("u-admin", "127.0.0.1")
    assert check["details"]["base_url"] == NEW_HOST_URL
    assert ADMIN_PASSWORD not in repr(provider_routes.log_admin_action.await_args_list)


@pytest.mark.asyncio
async def test_an_authenticator_confirms_a_new_host_without_a_password(console_admin, monkeypatch):
    """An empty password stands for the code the session gave; the password is not checked."""
    client, op_store, _route_executor, _fake_routewise, verify_mock = console_admin
    monkeypatch.setattr(reauthentication, "confirmed_by_two_factor", AsyncMock(return_value=True))
    await _prepare_save(client, op_store, "add-route")

    response = await _save(client, "add-route", base_url=NEW_HOST_URL, password="")

    assert response.status_code == 200, response.text
    verify_mock.assert_awaited_once()
    op_store.get_user_by_id.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("save", SAVES)
async def test_a_host_the_keys_already_go_to_needs_no_confirmation(console_admin, save):
    client, op_store, _route_executor, _fake_routewise, verify_mock = console_admin
    await _prepare_save(client, op_store, save)

    response = await _save(client, save)

    assert response.status_code == 200, response.text
    verify_mock.assert_awaited_once()
    op_store.get_user_by_id.assert_not_awaited()
    assert _audited_actions()[0] == "routing.provider_routes.verify"


async def _save_as(client, save: str, target: dict[str, Any]):
    """Save *target* through *save* as it is: unlike ``_save``, whatever provider it names."""
    if save == "add-route":
        return await client.post(
            "/admin/routing/provider-route-candidates/minimax-fast",
            json={"capabilities": RUNTIME_CAPABILITIES, "route_type": "on_demand", **target},
            headers=AUTH,
        )
    if save == "create-model":
        return await client.post(
            "/admin/routing/provider-route-models",
            json={
                "capabilities": RUNTIME_CAPABILITIES,
                "route_type": "on_demand",
                "model_id": "deepseek-v4-flash",
                "pricing": RUNTIME_PRICING,
                **target,
            },
            headers=AUTH,
        )
    if save == "edit-runtime-route":
        return await _patch_candidate(client, MINIMAX_ROUTE_ID, target)
    return await client.put(
        f"/admin/routing/provider-routes/{YAML_ROUTE_PATH}", json=target, headers=AUTH
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("save", SAVES)
async def test_a_name_no_provider_has_goes_nowhere_but_openrouters_api(console_admin, save):
    """Read as an OpenRouter pin, it would send OpenRouter's keys: refused, confirmed or not."""
    client, op_store, _route_executor, _fake_routewise, verify_mock = console_admin
    await _prepare_save(client, op_store, save)

    response = await _save_as(
        client,
        save,
        {
            **OPENROUTER_PARASAIL_TARGET,
            "upstream_provider": "gpu-box",
            "openrouter_provider": None,
            "base_url": GPU_SERVER_URL,
            "password": ADMIN_PASSWORD,
        },
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == NO_GPU_BOX
    op_store.get_user_by_id.assert_not_awaited()
    verify_mock.assert_not_awaited()
    getattr(op_store, SAVE_WRITES[save]).assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", list(OPENROUTER_PINS))
async def test_an_openrouter_pin_through_a_proxy_is_saved_once_confirmed(console_admin, kind):
    """A pin named as one may go through an OpenRouter proxy, confirmed as any new host is."""
    client, op_store, route_executor, _fake_routewise, verify_mock = console_admin
    await _prepare_save(client, op_store, "create-model")
    pin = {**OPENROUTER_PINS[kind], "base_url": OPENROUTER_PROXY_URL}

    asked = await _save(client, "create-model", **pin)

    assert asked.status_code == 403, asked.text
    assert asked.json()["error_code"] == "ADMIN_CONFIRMATION_REQUIRED"
    verify_mock.assert_not_awaited()

    saved = await _save(client, "create-model", **pin, password=ADMIN_PASSWORD)

    assert saved.status_code == 200, saved.text
    verify_mock.assert_awaited_once()
    _index, adapter, _weight, _endpoint_id = _live_entry(
        route_executor, saved.json()["route_id"], "deepseek-v4-flash"
    )
    assert adapter.registered_kind == kind
    assert adapter.config.base_url == OPENROUTER_PROXY_URL


@pytest.mark.asyncio
async def test_verify_provider_route_candidate_does_not_add_runtime_route(admin_client):
    client, op_store, route_executor, fake_routewise, verify_mock = admin_client
    before_bundle = client.app.state.services.live_routing_table.resolve("minimax-fast")
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")

    response = await client.post(
        "/admin/routing/provider-route-candidate-verifications/minimax-fast",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "on_demand",
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "minimax/minimax-m2.5",
            "weight": 2.5,
        },
        headers=AUTH,
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    verify_mock.assert_awaited_once()
    op_store.upsert_provider_route_candidate.assert_not_awaited()
    assert len(route_executor.routes["minimax-fast"].raw_adapters) == 3
    assert client.app.state.services.live_routing_table.resolve("minimax-fast") is before_bundle
    assert (
        client.app.state.services.model_router_registry.get_router("minimax-fast") is fake_routewise
    )


@pytest.mark.asyncio
async def test_runtime_provider_route_candidate_cannot_be_overridden(admin_client):
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")

    create_response = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "on_demand",
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "minimax/minimax-m2.5",
            "weight": 1,
        },
        headers=AUTH,
    )
    assert create_response.status_code == 200
    after_create_bundle = client.app.state.services.live_routing_table.resolve("minimax-fast")
    runtime_route_id = "minimax-fast:openrouter[parasail]-api"
    assert (
        _live_route(client, "minimax-fast")
        .raw_adapters[-1][0]
        .config.route_metadata["runtime_candidate"]
    )

    update_response = await client.put(
        f"/admin/routing/provider-routes/minimax-fast/{runtime_route_id}",
        json={
            "upstream_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "minimax/minimax-m2.5",
        },
        headers=AUTH,
    )
    restore_response = await client.delete(
        f"/admin/routing/provider-routes/minimax-fast/{runtime_route_id}",
        headers=AUTH,
    )

    assert update_response.status_code == 400
    assert update_response.json()["detail"] == "Runtime-added provider routes cannot be overridden"
    assert restore_response.status_code == 400
    assert (
        restore_response.json()["detail"]
        == "Runtime-added provider routes must be deleted as candidates"
    )
    op_store.upsert_provider_route_config.assert_not_awaited()
    op_store.delete_provider_route_config.assert_not_awaited()
    assert (
        client.app.state.services.live_routing_table.resolve("minimax-fast") is after_create_bundle
    )


@pytest.mark.asyncio
async def test_post_provider_route_candidate_rejects_route_type_provider_mismatch(
    admin_client,
    monkeypatch,
):
    client, op_store, _route_executor, fake_routewise, verify_mock = admin_client
    before_bundle = client.app.state.services.live_routing_table.resolve("minimax-fast")
    # This deployment's Chutes plan is request-quota based.
    monkeypatch.setenv("PROVIDER_ROUTE_TYPES", "chutes=quota")
    get_settings.cache_clear()

    response = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "on_demand",
            "upstream_provider": "chutes",
            "base_url": "https://llm.chutes.ai/v1",
            "provider_model_id": "MiniMaxAI/MiniMax-M2.5-TEE",
            "weight": 1,
        },
        headers=AUTH,
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "chutes can only be added as quota"
    verify_mock.assert_not_awaited()
    op_store.upsert_provider_route_candidate.assert_not_awaited()
    assert client.app.state.services.live_routing_table.resolve("minimax-fast") is before_bundle
    assert (
        client.app.state.services.model_router_registry.get_router("minimax-fast") is fake_routewise
    )


@pytest.mark.asyncio
async def test_post_provider_route_candidate_rejects_provider_base_url_mismatch(admin_client):
    client, op_store, _route_executor, fake_routewise, verify_mock = admin_client
    before_bundle = client.app.state.services.live_routing_table.resolve("minimax-fast")

    response = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "quota",
            "upstream_provider": "chutes",
            "base_url": "https://api.minimax.io/v1",
            "provider_model_id": "MiniMax-M2.5",
            "quota_limit": 5000,
            "weight": 1,
        },
        headers=AUTH,
    )

    assert response.status_code == 422
    assert response.json()["detail"] == (
        "base_url host belongs to provider 'minimax', not 'chutes'"
    )
    verify_mock.assert_not_awaited()
    op_store.upsert_provider_route_candidate.assert_not_awaited()
    assert client.app.state.services.live_routing_table.resolve("minimax-fast") is before_bundle
    assert (
        client.app.state.services.model_router_registry.get_router("minimax-fast") is fake_routewise
    )


@pytest.mark.asyncio
async def test_delete_last_runtime_route_removes_whole_model(admin_client):
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    visibility_resolver = MagicMock()
    client.app.state.services.model_visibility_resolver = visibility_resolver
    concurrency_resolver = MagicMock()
    client.app.state.services.model_concurrency_resolver = concurrency_resolver
    weight_resolver = MagicMock()
    client.app.state.services.weight_override_resolver = weight_resolver
    routewise_settings_resolver = MagicMock()
    client.app.state.services.routewise_settings_resolver = routewise_settings_resolver
    offload_route_resolver = MagicMock()
    offload_route_resolver.get_offload_policy.return_value = None
    client.app.state.services.offload_route_resolver = offload_route_resolver
    initial_openrouter_pool_count = len(dynamic_keys.get_pools_for_provider("openrouter"))
    op_store.list_weight_overrides_for_model.return_value = [
        {
            "model_id": "deepseek-v4-flash",
            "endpoint_id": "deepseek-v4-flash:openrouter[parasail]-api",
            "weight": 0.5,
        }
    ]

    create_response = await client.post(
        "/admin/routing/provider-route-models",
        json={
            "model_id": "deepseek-v4-flash",
            "strategy": "fixed",
            "route_type": "on_demand",
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "deepseek/deepseek-v4-flash",
            "weight": 1,
            "pricing": RUNTIME_PRICING,
            "capabilities": RUNTIME_CAPABILITIES,
        },
        headers=AUTH,
    )
    assert create_response.status_code == 200, create_response.text
    assert _has_live_model(client, "deepseek-v4-flash")
    visibility_resolver.invalidate_model.reset_mock()
    weight_resolver.clear_model.reset_mock()
    routewise_settings_resolver.clear_model.reset_mock()
    offload_route_resolver.clear_model.reset_mock()

    response = await client.delete(
        "/admin/routing/provider-route-candidates/deepseek-v4-flash/"
        "deepseek-v4-flash:openrouter[parasail]-api",
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    assert response.json()["routes"] == []
    # The whole runtime model is gone, not left serving in memory.
    assert not _has_live_model(client, "deepseek-v4-flash")
    # Every candidate/config/policy row for the model is deleted atomically so
    # hidden boot-skipped candidates cannot reappear after recreate/restart.
    op_store.delete_runtime_model_state.assert_awaited_once_with(
        "deepseek-v4-flash",
        (
            "model_required_role:deepseek-v4-flash",
            "model_router_strategy:deepseek-v4-flash",
            *model_routewise_setting_keys("deepseek-v4-flash"),
            "model_offload_route:deepseek-v4-flash",
        ),
    )
    # Its visibility override and resolver cache are also cleared so recreating
    # the same model cannot inherit stale access policy.
    op_store.delete_model_visibility_override.assert_not_awaited()
    visibility_resolver.invalidate_model.assert_called_once_with("deepseek-v4-flash")
    op_store.delete_model_concurrency_exemption.assert_not_awaited()
    concurrency_resolver.invalidate_model.assert_called_once_with("deepseek-v4-flash")
    # Its route weight overrides are cleared for the same reason.
    op_store.delete_weight_override.assert_not_awaited()
    weight_resolver.clear_model.assert_called_with("deepseek-v4-flash")
    routewise_settings_resolver.clear_model.assert_called_with("deepseek-v4-flash")
    # And a model later created under the same id must not inherit its offload route.
    offload_route_resolver.clear_model.assert_called_with("deepseek-v4-flash")
    assert len(dynamic_keys.get_pools_for_provider("openrouter")) == (initial_openrouter_pool_count)


@pytest.mark.asyncio
async def test_ambiguous_last_route_delete_tombstones_live_model(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = (
        "openrouter",
        "openrouter-db-key-1234567890",
    )
    create_response = await client.post(
        "/admin/routing/provider-route-models",
        json={
            "model_id": "deepseek-v4-flash",
            "strategy": "fixed",
            "route_type": "on_demand",
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "deepseek/deepseek-v4-flash",
            "weight": 1,
            "pricing": RUNTIME_PRICING,
            "capabilities": RUNTIME_CAPABILITIES,
        },
        headers=AUTH,
    )
    assert create_response.status_code == 200, create_response.text
    op_store.delete_runtime_model_state.side_effect = RuntimeError(
        "connection dropped after commit"
    )

    with pytest.raises(RuntimeError, match="connection dropped after commit"):
        await client.delete(
            "/admin/routing/provider-route-candidates/deepseek-v4-flash/"
            "deepseek-v4-flash:openrouter[parasail]-api",
            headers=AUTH,
        )

    assert "deepseek-v4-flash" not in route_executor.routes
    op_store.delete_provider_route_candidate_with_config.assert_awaited_once_with(
        "deepseek-v4-flash",
        "deepseek-v4-flash:openrouter[parasail]-api",
    )
    assert client.app.state.services.live_routing_table.resolve("deepseek-v4-flash") is None
    assert (
        client.app.state.services.model_router_registry.get_cached_router("deepseek-v4-flash")
        is None
    )


@pytest.mark.asyncio
async def test_last_route_delete_racing_candidate_add_leaves_no_orphan(admin_client):
    client, op_store, route_executor, _fake_routewise, verify_mock = admin_client
    op_store.get_provider_key_full.return_value = (
        "openrouter",
        "openrouter-db-key-1234567890",
    )
    create_response = await client.post(
        "/admin/routing/provider-route-models",
        json={
            "model_id": "deepseek-v4-flash",
            "strategy": "fixed",
            "route_type": "on_demand",
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "deepseek/deepseek-v4-flash",
            "weight": 1,
            "pricing": RUNTIME_PRICING,
            "capabilities": RUNTIME_CAPABILITIES,
        },
        headers=AUTH,
    )
    assert create_response.status_code == 200, create_response.text
    op_store.upsert_provider_route_candidate.reset_mock()
    registry = client.app.state.services.model_router_registry
    verify_mock.reset_mock()
    add_verified = asyncio.Event()
    delete_persist_entered = asyncio.Event()
    release_delete_persist = asyncio.Event()
    orig_delete = op_store.delete_runtime_model_state.side_effect

    async def signal_add_verified(_candidate) -> None:
        add_verified.set()

    verify_mock.side_effect = signal_add_verified

    async def block_delete(*args, **kwargs) -> bool:
        delete_persist_entered.set()
        await release_delete_persist.wait()
        if orig_delete is not None:
            return await orig_delete(*args, **kwargs)
        return True

    op_store.delete_runtime_model_state.side_effect = block_delete
    delete_model = asyncio.create_task(
        client.delete(
            "/admin/routing/provider-route-candidates/deepseek-v4-flash/"
            "deepseek-v4-flash:openrouter[parasail]-api",
            headers=AUTH,
        )
    )
    await delete_persist_entered.wait()
    add_candidate = asyncio.create_task(
        client.post(
            "/admin/routing/provider-route-candidates/deepseek-v4-flash",
            json={
                "capabilities": RUNTIME_CAPABILITIES,
                "route_type": "on_demand",
                "upstream_provider": "openrouter",
                "openrouter_provider": "deepinfra",
                "base_url": "https://openrouter.ai/api/v1",
                "api_key_id": "db-openrouter",
                "provider_model_id": "deepseek/deepseek-v4-flash",
                "weight": 1,
            },
            headers=AUTH,
        )
    )
    await add_verified.wait()

    assert not add_candidate.done()
    release_delete_persist.set()
    delete_response, add_response = await asyncio.gather(delete_model, add_candidate)

    assert delete_response.status_code == 200, delete_response.text
    assert add_response.status_code == 404, add_response.text
    assert "deepseek-v4-flash" not in route_executor.routes
    assert client.app.state.services.live_routing_table.resolve("deepseek-v4-flash") is None
    assert registry.get_cached_router("deepseek-v4-flash") is None
    op_store.upsert_provider_route_candidate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "payload", "write_method"),
    [
        (
            "PATCH",
            "/admin/models/deepseek-v4-flash/visibility",
            {"required_role": "free"},
            "set_model_visibility_override",
        ),
        (
            "PATCH",
            "/admin/models/deepseek-v4-flash/concurrency",
            {"exempt": True},
            "set_model_concurrency_exemption",
        ),
        (
            "PUT",
            "/admin/routing/weights/deepseek-v4-flash/deepseek-v4-flash:openrouter[parasail]-api",
            {"weight": 2},
            "upsert_weight_override",
        ),
    ],
)
async def test_last_route_delete_serializes_policy_writes(
    admin_client,
    method,
    path,
    payload,
    write_method,
):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = (
        "openrouter",
        "openrouter-db-key-1234567890",
    )
    create_response = await client.post(
        "/admin/routing/provider-route-models",
        json={
            "model_id": "deepseek-v4-flash",
            "strategy": "fixed",
            "route_type": "on_demand",
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "deepseek/deepseek-v4-flash",
            "weight": 1,
            "pricing": RUNTIME_PRICING,
            "capabilities": RUNTIME_CAPABILITIES,
        },
        headers=AUTH,
    )
    assert create_response.status_code == 200, create_response.text

    delete_started = asyncio.Event()
    release_delete = asyncio.Event()
    orig_delete = op_store.delete_runtime_model_state.side_effect

    async def block_delete(*args, **kwargs) -> bool:
        delete_started.set()
        await release_delete.wait()
        if orig_delete is not None:
            return await orig_delete(*args, **kwargs)
        return True

    op_store.delete_runtime_model_state.side_effect = block_delete
    delete_task = asyncio.create_task(
        client.delete(
            "/admin/routing/provider-route-candidates/deepseek-v4-flash/"
            "deepseek-v4-flash:openrouter[parasail]-api",
            headers=AUTH,
        )
    )
    await delete_started.wait()
    policy_task = asyncio.create_task(client.request(method, path, json=payload, headers=AUTH))
    await asyncio.sleep(0)

    assert not policy_task.done()
    getattr(op_store, write_method).assert_not_awaited()
    release_delete.set()
    delete_response, policy_response = await asyncio.gather(delete_task, policy_task)

    assert delete_response.status_code == 200, delete_response.text
    assert policy_response.status_code == 404, policy_response.text
    assert "deepseek-v4-flash" not in route_executor.routes
    getattr(op_store, write_method).assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_provider_route_candidate_rejects_config_route(admin_client):
    client, op_store, _route_executor, fake_routewise, _verify_mock = admin_client
    before_bundle = client.app.state.services.live_routing_table.resolve("minimax-fast")

    response = await client.delete(
        "/admin/routing/provider-route-candidates/minimax-fast/minimax-fast:featherless-api",
        headers=AUTH,
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Only runtime-added provider routes can be deleted"
    op_store.delete_provider_route_candidate.assert_not_awaited()
    op_store.delete_provider_route_candidate_with_config.assert_not_awaited()
    assert client.app.state.services.live_routing_table.resolve("minimax-fast") is before_bundle
    assert (
        client.app.state.services.model_router_registry.get_router("minimax-fast") is fake_routewise
    )


@pytest.mark.asyncio
async def test_apply_persisted_provider_route_candidates_skips_mismatched_route_id(
    admin_client,
):
    _client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.list_all_provider_route_candidates.return_value = [
        {
            "model_id": "minimax-fast",
            "route_id": "minimax-fast:minimax-api",
            "route_type": "on_demand",
            "provider": "chutes",
            "openrouter_sort": None,
            "base_url": "https://api.minimax.io/v1",
            "api_key_id": None,
            "provider_model_id": "MiniMax-M2.5",
            "quota_limit": None,
            "concurrency_limit": None,
            "weight": 1.0,
            "updated_at": NOW,
            "updated_by": "127.0.0.1",
        }
    ]
    services = AppServices(
        router=route_executor,
        model_router_registry=_real_registry(route_executor),
        operational_store=op_store,
        db_pools=MagicMock(),
        log_store=MagicMock(),
    )

    await _reconcile_cold_start(services, op_store)

    route_ids = [
        provider_routes._route_id_for_entry(adapter, endpoint_id)
        for adapter, _weight, endpoint_id in route_executor.routes["minimax-fast"].raw_adapters
    ]
    assert "minimax-fast:minimax-api" not in route_ids
    assert len(route_ids) == 3


@pytest.mark.asyncio
async def test_apply_persisted_provider_route_candidates_restores_runtime_model(admin_client):
    _client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    op_store.list_all_provider_route_candidates.return_value = [
        {
            "model_id": "deepseek-v4-flash",
            "route_id": "deepseek-v4-flash:openrouter[parasail]-api",
            "route_type": "on_demand",
            "provider": "openrouter[parasail]",
            "openrouter_sort": None,
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "deepseek/deepseek-v4-flash",
            "quota_limit": None,
            "concurrency_limit": None,
            "weight": 1.25,
            "pricing": RUNTIME_PRICING,
            "updated_at": NOW,
            "updated_by": "127.0.0.1",
        }
    ]
    op_store.list_settings.return_value = [
        {
            "key": "model_required_role:deepseek-v4-flash",
            "value": "internal",
        },
        {
            "key": "model_router_strategy:deepseek-v4-flash",
            "value": "fixed",
        },
    ]
    registry = _real_registry(route_executor)
    services = AppServices(
        router=route_executor,
        model_router_registry=registry,
        managed_routers=[],
        operational_store=op_store,
        db_pools=MagicMock(),
        log_store=MagicMock(),
    )

    await _reconcile_cold_start(services, op_store)

    runtime_adapter, raw_weight, endpoint_id = _live_route(
        services, "deepseek-v4-flash"
    ).raw_adapters[0]
    assert endpoint_id == "deepseek-v4-flash:openrouter[parasail]-api"
    assert raw_weight == 1.25
    assert _live_route(services, "deepseek-v4-flash").required_role == "internal"
    assert runtime_adapter.config.id == "deepseek-v4-flash"
    assert runtime_adapter.config.openrouter_pinned_provider == "parasail"
    assert runtime_adapter.config.pricing == RUNTIME_PRICING
    assert runtime_adapter.config.route_metadata["runtime_candidate"] is True
    # A row from before capabilities were declared restores exactly as it did.
    assert runtime_adapter.config.context_length == 8192
    assert runtime_adapter.config.max_output_length == 4096
    assert runtime_adapter.config.input_modalities == ["text"]
    assert runtime_adapter.config.supports_tools is False
    assert "declared_capabilities" not in runtime_adapter.config.route_metadata
    assert runtime_adapter.config.token_limits_declared is False
    assert _live_strategy(services, "deepseek-v4-flash") == "fixed"
    assert services.live_routing_table.resolve("deepseek-v4-flash") is not None


# Two runtime routes of one model. The plain route sorts first, so restore
# builds the model from it and adds the pinned route next to it.
FIRST_ROUTE = ("deepseek-v4-flash:openrouter-api", "openrouter")
SECOND_ROUTE = ("deepseek-v4-flash:openrouter[parasail]-api", "openrouter[parasail]")
NARROW_CAPABILITIES = {
    "context_length": 32768,
    "max_output_length": 8192,
    "input_modalities": ["text"],
    "supports_tools": False,
}


def _stored_runtime_row(route: tuple[str, str], capabilities) -> dict:
    route_id, provider = route
    return {
        "model_id": "deepseek-v4-flash",
        "route_id": route_id,
        "route_type": "on_demand",
        "provider": provider,
        "openrouter_sort": None,
        "base_url": "https://openrouter.ai/api/v1",
        "api_key_id": "db-openrouter",
        "provider_model_id": "deepseek/deepseek-v4-flash",
        "quota_limit": None,
        "concurrency_limit": None,
        "weight": 1.0,
        # asyncpg hands JSONB back as text on this pool.
        "pricing": json.dumps(RUNTIME_PRICING),
        "capabilities": json.dumps(capabilities) if capabilities is not None else None,
        "updated_at": NOW,
        "updated_by": "127.0.0.1",
    }


async def _restore_runtime_rows(admin_client, rows: list[dict]) -> dict[str, Any]:
    """Restore ``rows`` as a fixed runtime model; return its adapters by route id."""
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    op_store.list_all_provider_route_candidates.return_value = rows
    op_store.list_provider_route_candidates_for_model.side_effect = lambda mid: [
        row for row in rows if row.get("model_id") == mid
    ]
    op_store.list_settings.return_value = [
        {"key": "model_required_role:deepseek-v4-flash", "value": "admin"},
        {"key": "model_router_strategy:deepseek-v4-flash", "value": "fixed"},
    ]
    services = client.app.state.services

    await _reconcile_cold_start(services, op_store)

    bundle = services.live_routing_table.resolve("deepseek-v4-flash")
    route = bundle.route if bundle is not None else None
    if route is None:
        return {}
    return {
        adapter.config.route_metadata["route_id"]: adapter
        for adapter, _weight, _endpoint_id in route.raw_adapters
    }


def _assert_capabilities(adapter, capabilities: dict, *, declared: bool) -> None:
    assert adapter.config.context_length == capabilities["context_length"]
    assert adapter.config.max_output_length == capabilities["max_output_length"]
    assert adapter.config.input_modalities == capabilities["input_modalities"]
    assert adapter.config.supports_tools is capabilities["supports_tools"]
    # What the route writes back on its next save: its declaration, or nothing.
    assert provider_routes._declared_capabilities(adapter) == (capabilities if declared else None)
    # And whether a request naming no output limit is sent the route's.
    assert adapter.config.token_limits_declared is declared


DEFAULT_CAPABILITIES = {
    "context_length": 8192,
    "max_output_length": 4096,
    "input_modalities": ["text"],
    "supports_tools": False,
}


@pytest.mark.asyncio
async def test_restore_does_not_declare_an_undeclared_route(admin_client):
    """A NULL row behind a declared route takes its values but writes nothing for them."""
    restored = await _restore_runtime_rows(
        admin_client,
        [
            _stored_runtime_row(FIRST_ROUTE, RUNTIME_CAPABILITIES),
            _stored_runtime_row(SECOND_ROUTE, None),
        ],
    )

    _assert_capabilities(restored[FIRST_ROUTE[0]], RUNTIME_CAPABILITIES, declared=True)
    second = restored[SECOND_ROUTE[0]]
    assert second.config.context_length == RUNTIME_CAPABILITIES["context_length"]
    assert provider_routes._declared_capabilities(second) is None
    # The first route's values are no declaration for it: no default output limit.
    assert second.config.token_limits_declared is False


@pytest.mark.asyncio
async def test_restore_keeps_a_route_whose_stored_capabilities_no_longer_validate(
    admin_client, caplog
):
    """An invalid stored value restores the route undeclared instead of dropping it."""
    invalid = {**RUNTIME_CAPABILITIES, "input_modalities": ["text", "file"]}

    with caplog.at_level(logging.WARNING):
        restored = await _restore_runtime_rows(
            admin_client,
            [
                _stored_runtime_row(FIRST_ROUTE, invalid),
                _stored_runtime_row(SECOND_ROUTE, invalid),
            ],
        )

    assert len(restored) == 2
    for adapter in restored.values():
        _assert_capabilities(adapter, DEFAULT_CAPABILITIES, declared=False)
    assert "Ignoring invalid stored capabilities" in caplog.text


@pytest.mark.asyncio
async def test_apply_persisted_provider_route_candidates_skips_orphan_without_marker(admin_client):
    _client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    # Candidate row for a model that is NOT in the router and has no final role
    # commit marker. Even a strategy row cannot distinguish an interrupted
    # runtime create from a legitimate candidate on a removed YAML model.
    op_store.list_all_provider_route_candidates.return_value = [
        {
            "model_id": "retired-yaml-model",
            "route_id": "retired-yaml-model:openrouter[parasail]-api",
            "route_type": "on_demand",
            "provider": "openrouter[parasail]",
            "openrouter_sort": None,
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "deepseek/deepseek-v4-flash",
            "quota_limit": None,
            "concurrency_limit": None,
            "weight": 1.0,
            "updated_at": NOW,
            "updated_by": "127.0.0.1",
        }
    ]
    op_store.list_settings.return_value = [
        {
            "key": "model_router_strategy:retired-yaml-model",
            "value": "routewise",
        }
    ]
    services = AppServices(
        router=route_executor,
        model_router_registry=_real_registry(route_executor),
        managed_routers=[],
        operational_store=op_store,
        db_pools=MagicMock(),
        log_store=MagicMock(),
    )

    await _reconcile_cold_start(services, op_store)

    # The retired model must not be resurrected as a runtime model, and the row is
    # skipped before any candidate preparation (no key material is resolved).
    assert "retired-yaml-model" not in route_executor.routes
    op_store.get_provider_key_full.assert_not_awaited()
    op_store.delete_runtime_model_state.assert_not_awaited()


@pytest.mark.asyncio
async def test_apply_persisted_provider_route_config_skips_and_keeps_an_unknown_route_id(
    admin_client,
):
    """An edit naming no route is left out, but its row stays: the route may come back."""
    _client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    op_store.list_all_provider_route_configs.return_value = [
        {
            "model_id": "minimax-fast",
            "route_id": "route-0",
            "provider": "openrouter",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "minimax/minimax-m2.5",
            "quota_limit": 8000,
            "updated_at": NOW,
            "updated_by": "127.0.0.1",
        }
    ]

    services = AppServices(
        router=route_executor,
        model_router_registry=_real_registry(route_executor),
        operational_store=op_store,
        db_pools=MagicMock(),
        log_store=MagicMock(),
    )

    await _reconcile_cold_start(services, op_store)

    current_adapter = route_executor.routes["minimax-fast"].raw_adapters[0][0]
    assert current_adapter.config.provider == "chutes"
    op_store.delete_provider_route_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_provider_route_update_refresh_failure_restores_live_route_without_key_leak(
    admin_client,
):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = (
        "openrouter",
        "openrouter-db-key-1234567890",
    )
    old_entries = list(route_executor.routes["minimax-fast"].raw_adapters)
    old_adapter = old_entries[0][0]
    openrouter_pool_count = len(dynamic_keys.get_pools_for_provider("openrouter"))
    calls = _fail_next_publish(client.app.state.services)

    response = await client.put(
        "/admin/routing/provider-routes/minimax-fast/minimax-fast:chutes-api",
        json={
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "minimax/minimax-m2.5",
            "quota_limit": 8000,
        },
        headers=AUTH,
    )

    assert response.status_code == 503
    assert "Configuration was saved" in response.json()["detail"]
    assert route_executor.routes["minimax-fast"].raw_adapters == old_entries
    assert route_executor.routes["minimax-fast"].raw_adapters[0][0] is old_adapter
    assert len(dynamic_keys.get_pools_for_provider("openrouter")) == openrouter_pool_count
    assert len(calls) == 1
    op_store.upsert_provider_route_config.assert_awaited_once()
    op_store.delete_provider_route_config.assert_not_awaited()
    assert "minimax-fast" in client.app.state.services.routing_retry_models
    assert "routing.provider_routes.update" in _audited_actions()


@pytest.mark.asyncio
async def test_provider_route_restore_refresh_failure_keeps_override_without_key_leak(
    admin_client,
):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = (
        "openrouter",
        "openrouter-db-key-1234567890",
    )
    update_response = await client.put(
        "/admin/routing/provider-routes/minimax-fast/minimax-fast:featherless-api",
        json={
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "minimax/minimax-m2.5",
            "concurrency_limit": 2,
        },
        headers=AUTH,
    )
    assert update_response.status_code == 200, update_response.text
    override_entries = list(route_executor.routes["minimax-fast"].raw_adapters)
    override_adapter = override_entries[1][0]
    openrouter_pool_count = len(dynamic_keys.get_pools_for_provider("openrouter"))
    op_store.list_provider_route_configs_for_model.return_value = [
        {
            "model_id": "minimax-fast",
            "route_id": "minimax-fast:featherless-api",
            "provider": "openrouter[parasail]",
            "openrouter_sort": None,
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "minimax/minimax-m2.5",
            "quota_limit": None,
            "concurrency_limit": 2,
            "updated_at": NOW,
            "updated_by": "127.0.0.1",
        }
    ]
    calls = _fail_next_publish(client.app.state.services)
    op_store.upsert_provider_route_config.reset_mock()

    response = await client.delete(
        "/admin/routing/provider-routes/minimax-fast/minimax-fast:featherless-api",
        headers=AUTH,
    )

    assert response.status_code == 503
    assert "Configuration was saved" in response.json()["detail"]
    assert route_executor.routes["minimax-fast"].raw_adapters == override_entries
    assert route_executor.routes["minimax-fast"].raw_adapters[1][0] is override_adapter
    assert len(dynamic_keys.get_pools_for_provider("openrouter")) == openrouter_pool_count
    assert len(calls) == 1
    op_store.delete_provider_route_config.assert_awaited_once_with(
        "minimax-fast",
        "minimax-fast:featherless-api",
    )
    op_store.upsert_provider_route_config.assert_not_awaited()
    assert "minimax-fast" in client.app.state.services.routing_retry_models
    assert "routing.provider_routes.delete" in _audited_actions()


@pytest.mark.asyncio
async def test_candidate_add_refresh_failure_restores_live_route_without_key_leak(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = (
        "openrouter",
        "openrouter-db-key-1234567890",
    )
    old_entries = list(route_executor.routes["minimax-fast"].raw_adapters)
    openrouter_pool_count = len(dynamic_keys.get_pools_for_provider("openrouter"))
    calls = _fail_next_publish(client.app.state.services)

    response = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "on_demand",
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "minimax/minimax-m2.5",
            "weight": 1,
        },
        headers=AUTH,
    )

    assert response.status_code == 503
    assert "Configuration was saved" in response.json()["detail"]
    assert route_executor.routes["minimax-fast"].raw_adapters == old_entries
    assert len(dynamic_keys.get_pools_for_provider("openrouter")) == openrouter_pool_count
    assert len(calls) == 1
    op_store.upsert_provider_route_candidate.assert_awaited_once()
    op_store.delete_provider_route_candidate.assert_not_awaited()
    assert "minimax-fast" in client.app.state.services.routing_retry_models
    assert "routing.provider_routes.candidate.create" in _audited_actions()


@pytest.mark.asyncio
async def test_candidate_delete_refresh_failure_keeps_live_route_without_key_leak(
    admin_client,
):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = (
        "openrouter",
        "openrouter-db-key-1234567890",
    )
    create_response = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "on_demand",
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "minimax/minimax-m2.5",
            "weight": 1,
        },
        headers=AUTH,
    )
    assert create_response.status_code == 200, create_response.text
    candidate_entries = list(route_executor.routes["minimax-fast"].raw_adapters)
    candidate_adapter = candidate_entries[-1][0]
    openrouter_pool_count = len(dynamic_keys.get_pools_for_provider("openrouter"))
    candidate_snapshot = {
        "model_id": "minimax-fast",
        "route_id": "minimax-fast:openrouter[parasail]-api",
        "route_type": "on_demand",
        "provider": "openrouter[parasail]",
        "openrouter_sort": None,
        "base_url": "https://openrouter.ai/api/v1",
        "api_key_id": "db-openrouter",
        "provider_model_id": "minimax/minimax-m2.5",
        "quota_limit": None,
        "concurrency_limit": None,
        "weight": 1.0,
        "pricing": None,
        "capabilities": json.dumps(RUNTIME_CAPABILITIES),
        "updated_at": NOW,
        "updated_by": "seed-admin",
    }
    override_snapshot = {
        "model_id": "minimax-fast",
        "route_id": "minimax-fast:openrouter[parasail]-api",
        "provider": "openrouter[parasail]",
        "openrouter_sort": None,
        "base_url": "https://openrouter.ai/api/v1",
        "api_key_id": "db-openrouter",
        "provider_model_id": "minimax/minimax-m2.5",
        "quota_limit": None,
        "concurrency_limit": None,
        "updated_at": NOW,
        "updated_by": "seed-admin",
    }
    op_store.list_provider_route_candidates_for_model.return_value = [candidate_snapshot]
    op_store.list_provider_route_configs_for_model.return_value = [override_snapshot]
    op_store.upsert_provider_route_candidate.reset_mock()
    op_store.upsert_provider_route_config.reset_mock()
    calls = _fail_next_publish(client.app.state.services)

    response = await client.delete(
        "/admin/routing/provider-route-candidates/minimax-fast/"
        "minimax-fast:openrouter[parasail]-api",
        headers=AUTH,
    )

    assert response.status_code == 503
    assert "Configuration was saved" in response.json()["detail"]
    assert route_executor.routes["minimax-fast"].raw_adapters == candidate_entries
    assert route_executor.routes["minimax-fast"].raw_adapters[-1][0] is candidate_adapter
    assert len(dynamic_keys.get_pools_for_provider("openrouter")) == openrouter_pool_count
    assert len(calls) == 1
    op_store.upsert_provider_route_candidate.assert_not_awaited()
    op_store.upsert_provider_route_config.assert_not_awaited()
    assert "minimax-fast" in client.app.state.services.routing_retry_models
    assert "routing.provider_routes.candidate.delete" in _audited_actions()


@pytest.mark.asyncio
async def test_candidate_create_cancellation_commits_and_audits_exactly_once(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = (
        "openrouter",
        "openrouter-db-key-1234567890",
    )
    persist_entered = asyncio.Event()
    release_persist = asyncio.Event()
    orig_upsert = op_store.upsert_provider_route_candidate.side_effect

    async def block_candidate_persist(*args, **kwargs) -> None:
        persist_entered.set()
        await release_persist.wait()
        if orig_upsert is not None:
            return await orig_upsert(*args, **kwargs)
        return None

    op_store.upsert_provider_route_candidate.side_effect = block_candidate_persist
    request = asyncio.create_task(
        client.post(
            "/admin/routing/provider-route-candidates/minimax-fast",
            json={
                "capabilities": RUNTIME_CAPABILITIES,
                "route_type": "on_demand",
                "upstream_provider": "openrouter",
                "openrouter_provider": "parasail",
                "base_url": "https://openrouter.ai/api/v1",
                "api_key_id": "db-openrouter",
                "provider_model_id": "minimax/minimax-m2.5",
                "weight": 1,
            },
            headers=AUTH,
        )
    )
    await persist_entered.wait()
    request.cancel()
    await asyncio.sleep(0)

    assert not request.done()
    assert len(route_executor.routes["minimax-fast"].raw_adapters) == 3
    # Only the upstream check, audited before anything is saved.
    assert _audited_actions() == ["routing.provider_routes.verify"]

    release_persist.set()
    with pytest.raises(asyncio.CancelledError):
        await request

    assert len(_live_route(client, "minimax-fast").raw_adapters) == 4
    op_store.upsert_provider_route_candidate.assert_awaited_once()
    assert _audited_actions() == [
        "routing.provider_routes.verify",
        "routing.provider_routes.candidate.create",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["build", "start", "publish"])
async def test_persisted_runtime_model_strategy_failure_never_publishes_fixed_route(
    admin_client,
    monkeypatch,
    failure_stage,
):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    services = client.app.state.services
    registry = services.model_router_registry
    model_id = "deepseek-v4-flash"
    op_store.get_provider_key_full.return_value = (
        "openrouter",
        "openrouter-db-key-1234567890",
    )
    op_store.list_all_provider_route_candidates.return_value = [
        {
            "model_id": model_id,
            "route_id": f"{model_id}:openrouter[parasail]-api",
            "route_type": "on_demand",
            "provider": "openrouter[parasail]",
            "openrouter_sort": None,
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "deepseek/deepseek-v4-flash",
            "quota_limit": None,
            "concurrency_limit": None,
            "weight": 1.0,
            "pricing": RUNTIME_PRICING,
            "updated_at": NOW,
            "updated_by": "127.0.0.1",
        }
    ]
    op_store.list_settings.return_value = [
        {
            "key": f"model_required_role:{model_id}",
            "value": "internal",
        },
        {
            "key": f"model_router_strategy:{model_id}",
            "value": "routewise",
        },
    ]
    observed_present: list[bool] = []

    def observe_unpublished() -> None:
        observed_present.append(model_id in route_executor.routes)

    if failure_stage == "build":
        orig_attach = RouteWiseRouter.attach_route_table

        def fail_attach(self, table, *, model_scope=None):
            if model_scope and model_id in model_scope:
                observe_unpublished()
                raise RuntimeError("build failed")
            return orig_attach(self, table, model_scope=model_scope)

        monkeypatch.setattr(RouteWiseRouter, "attach_route_table", fail_attach)
    elif failure_stage == "start":

        async def fail_start(self):
            observe_unpublished()
            raise RuntimeError("start failed")

        monkeypatch.setattr(RouteWiseRouter, "start", fail_start)
    else:
        orig_publish = services.live_routing_table.publish

        def fail_publish(bundle, **kwargs):
            if bundle.model_id == model_id:
                observe_unpublished()
                raise RuntimeError("publish failed")
            return orig_publish(bundle, **kwargs)

        monkeypatch.setattr(services.live_routing_table, "publish", fail_publish)

    openrouter_pool_count = len(dynamic_keys.get_pools_for_provider("openrouter"))

    with pytest.raises(RuntimeError, match=f"{failure_stage} failed"):
        await services.routing_reconciler.reconcile_model(
            model_id,
            op_store=op_store,
            start_managed=True,
        )

    assert observed_present == [False]
    assert model_id not in route_executor.routes
    assert route_executor._select_adapter(model_id) is None
    assert len(dynamic_keys.get_pools_for_provider("openrouter")) == openrouter_pool_count
    assert registry.get_cached_router(model_id) is None
    assert services.live_routing_table.resolve(model_id) is None


# ---------------------------------------------------------------------------
# Analytics-label preservation across route overrides
#
# `_prepare_route_update` sets cfg["provider"] to the upstream the target
# implies. For a route relabelled with `provider:` in models.yaml that would
# merge it back into the upstream's dashboard cohort and leave its own disable
# switch inert — and persisted overrides replay through the same path at every
# boot, so the label would not survive a restart either.
# ---------------------------------------------------------------------------


def _relabelled_route_adapter(*, label: str = "local-a", upstream: str = "vllm"):
    return _compat_adapter(
        model_id="qwen-local",
        provider=label,
        endpoint_id="qwen-local:local-8002",
        base_url="http://localhost:8002/v1",
        provider_model_id="Qwen/Qwen3.6-35B-A3B-FP8",
    ), upstream


def test_preserve_route_semantics_keeps_a_models_yaml_provider_label():
    from serving.routing_runtime.specs import EndpointSpec, compile_endpoint

    adapter, upstream = _relabelled_route_adapter()
    adapter.config.route_metadata = {
        "provider_type": "on_demand",
        "key_provider": upstream,
        "route_provider": upstream,
        "upstream_provider": upstream,
    }
    compiled = compile_endpoint(
        EndpointSpec(
            model_id=adapter.config.id,
            route_id="qwen-local:local-8002",
            endpoint_id="qwen-local:local-8002",
            origin="catalog",
            model_type="chat",
            route_type="on_demand",
            upstream_provider=upstream,
            route_provider=upstream,
            adapter_kind=upstream,
            key_provider=upstream,
            base_url=adapter.config.base_url,
            provider_model_id=adapter.config.id,
        ),
        strategy="fixed",
        template_config=adapter.config,
    )
    cfg = compiled.adapter.config
    assert cfg.provider == "local-a"
    assert cfg.route_metadata["key_provider"] == "vllm"
    assert cfg.route_metadata["upstream_provider"] == "vllm"


def test_openrouter_pin_is_not_mistaken_for_an_analytics_label():
    """A pinned route stores `openrouter[parasail]` against an `openrouter`
    provider. Reading that divergence as a label would freeze the provider on
    every later retarget."""
    from serving.routing_runtime.specs import (
        EndpointSpec,
        _relabelled_analytics_label,
        compile_endpoint,
    )

    adapter = _openrouter_deepinfra_adapter()
    adapter.config.route_metadata = {
        **(adapter.config.route_metadata or {}),
        "upstream_provider": "openrouter[parasail]",
    }
    assert _relabelled_analytics_label(adapter.config) is None

    compiled = compile_endpoint(
        EndpointSpec(
            model_id=adapter.config.id,
            route_id="minimax-fast:deepinfra-api",
            endpoint_id="minimax-fast:chutes-api",
            origin="catalog_override",
            model_type="chat",
            route_type="on_demand",
            upstream_provider="chutes",
            route_provider="deepinfra",
            adapter_kind="chutes",
            key_provider="chutes",
            base_url="https://llm.chutes.ai/v1",
            provider_model_id=adapter.config.provider_model_id or adapter.config.id,
        ),
        strategy="fixed",
        template_config=adapter.config,
        api_key="chutes-key",
    )
    assert compiled.adapter.config.provider == "chutes"


# ---------------------------------------------------------------------------
# null_cache_details_means_miss must not travel by clone
# ---------------------------------------------------------------------------
#
# Both admin paths build a new ModelConfig by cloning an existing route's --
# the first route for a new candidate, the edited route for an update -- and
# then overriding a fixed set of fields. The cache-report licence is a probe
# result about one endpoint ("this server was started with
# --enable-cache-report"), so inheriting it is exactly how an unprobed endpoint
# would start recording fabricated measured misses. On the four models that
# carry it in production the licensed sglang route is the *first* one, so it is
# the clone template for every fallback an admin adds.


def _license_first_route(route_executor, model_id: str = "minimax-fast"):
    """Stand in for a model whose first route is a licensed sglang node."""
    adapter = route_executor.routes[model_id].raw_adapters[0][0]
    adapter.config.null_cache_details_means_miss = True
    return adapter


@pytest.mark.asyncio
async def test_route_candidate_does_not_inherit_the_cache_report_licence(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    _license_first_route(route_executor)
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    op_store.list_provider_keys.return_value = [
        ProviderKeyRow(
            id="db-openrouter",
            provider="openrouter",
            key_prefix="openrou...7890",
            label="staging",
            status="active",
            created_at=NOW,
        )
    ]

    response = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "on_demand",
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "minimax/minimax-m2.5",
            "weight": 1.0,
        },
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    added = _live_route(client, "minimax-fast").raw_adapters[-1][0]
    assert added.config.endpoint_id == "minimax-fast:openrouter[parasail]-api"
    assert added.config.null_cache_details_means_miss is False


@pytest.mark.asyncio
async def test_route_update_keeps_the_licence_for_a_same_endpoint_key_rotation(admin_client):
    """Rotating the credential does not repoint the route, so the probe still holds."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    _license_first_route(route_executor)
    op_store.get_provider_key_full.return_value = ("chutes", "chutes-db-key-1234567890")
    op_store.list_provider_keys.return_value = [
        ProviderKeyRow(
            id="db-chutes",
            provider="chutes",
            key_prefix="chutes...7890",
            label="rotated",
            status="active",
            created_at=NOW,
        )
    ]

    response = await client.put(
        "/admin/routing/provider-routes/minimax-fast/minimax-fast:chutes-api",
        json={
            "upstream_provider": "chutes",
            # A trailing slash is not a repointing: adapters strip it before building the
            # request URL, so a raw string comparison would silently revoke the licence.
            "base_url": "https://llm.chutes.ai/v1/",
            "api_key_id": "db-chutes",
            "provider_model_id": "MiniMaxAI/MiniMax-M2.5-TEE",
        },
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    updated = _live_route(client, "minimax-fast").raw_adapters[0][0]
    assert updated.config.null_cache_details_means_miss is True


def test_canonical_base_url_folds_only_request_equivalent_spellings():
    canonical = provider_routes._canonical_base_url

    # Same upstream request -> same key.
    assert canonical("https://llm.chutes.ai/v1/") == canonical("https://llm.chutes.ai/v1")
    assert canonical("https://LLM.Chutes.AI/v1") == canonical("https://llm.chutes.ai/v1")
    assert canonical("https://llm.chutes.ai:443/v1") == canonical("https://llm.chutes.ai/v1")

    # Different upstream -> different key. A path or host change is a move.
    assert canonical("https://llm.chutes.ai/v2") != canonical("https://llm.chutes.ai/v1")
    assert canonical("https://other.chutes.ai/v1") != canonical("https://llm.chutes.ai/v1")
    assert canonical("https://llm.chutes.ai:8443/v1") != canonical("https://llm.chutes.ai/v1")


@pytest.mark.parametrize(
    "spelling",
    [
        "",
        "https://llm.chutes.ai/v1?",
        "https://llm.chutes.ai/v1#",
    ],
)
def test_canonical_base_url_refuses_what_it_cannot_resolve(spelling):
    """An unresolvable spelling yields None, which never compares equal.

    Admin refuses a bare `?`/`#`, but a route stored before that rule still
    carries one (`_validate_base_url` only rejects a *non-empty* query or
    fragment) and the adapter carries it into the request path, while
    urlsplit drops it -- so the safe answer is to refuse rather than fold.
    """
    assert provider_routes._canonical_base_url(spelling) is None


# --- a Base URL with `?` or `#`: refused when saved or checked, kept when stored ----

#: How Admin refuses a Base URL holding ``?`` or ``#``, whatever follows it.
QUERY_OR_FRAGMENT = "base_url must not include a query or fragment"
#: What may follow the server's URL: a bare ``?`` or ``#``, which the adapter
#: would carry into the request path, or a query or fragment holding something.
QUERY_OR_FRAGMENT_SUFFIXES = ["?", "#"]
#: Admin's entry points that save or check a route's Base URL: the method, the
#: path under ``/admin/routing/`` and the body each takes. ``{added}`` is a route
#: added to minimax-fast, ``{catalog}`` one of its catalog routes.
ROUTE_BASE_URL_ENTRY_POINTS = {
    "create-model": ("POST", "provider-route-models", "new model"),
    "verify-new-model": ("POST", "provider-route-model-verifications", "new model"),
    "add-route": ("POST", "provider-route-candidates/minimax-fast", "new route"),
    "verify-new-route": (
        "POST",
        "provider-route-candidate-verifications/minimax-fast",
        "new route",
    ),
    "edit-added-route": ("PATCH", "provider-route-candidates/minimax-fast/{added}", "target"),
    "verify-added-route-edit": (
        "POST",
        "provider-route-verifications/minimax-fast/{added}",
        "target",
    ),
    "edit-catalog-route": ("PUT", "provider-routes/minimax-fast/{catalog}", "target"),
    "verify-catalog-route-edit": (
        "POST",
        "provider-route-verifications/minimax-fast/{catalog}",
        "target",
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entry", "suffix"),
    [
        *(("create-model", suffix) for suffix in QUERY_OR_FRAGMENT_SUFFIXES),
        # The other entry points ask the same rule.
        *((entry, "?") for entry in ROUTE_BASE_URL_ENTRY_POINTS if entry != "create-model"),
    ],
)
async def test_admin_refuses_a_route_base_url_with_a_query_or_fragment(
    keyless_gpu_server, entry, suffix
):
    """As a provider's Base URL is refused: one message, before anything is sent or saved.

    ``/v1?`` would post to ``/v1?/chat/completions``: ``/v1``, with the path as its query.
    """
    client, op_store, route_executor, _fake_routewise, verify_mock = keyless_gpu_server
    method, path, body = ROUTE_BASE_URL_ENTRY_POINTS[entry]
    added = None
    if "{added}" in path:
        saved = await _gpu_server_route(client, "add-route")
        assert saved.status_code == 200, saved.text
        added = saved.json()["route_id"]
        verify_mock.reset_mock()
        op_store.upsert_provider_route_candidate.reset_mock()
    provider_routes.log_admin_action.reset_mock()
    before = list(route_executor.routes["minimax-fast"].raw_adapters)
    target = {
        "upstream_provider": "gpu-box",
        "base_url": GPU_SERVER_URL + suffix,
        "deployment_type": "self_hosted",
        "provider_model_id": "Qwen/Qwen3-8B",
    }
    new_route = {"route_type": "on_demand", "capabilities": RUNTIME_CAPABILITIES, **target}
    bodies = {
        "target": target,
        "new route": new_route,
        "new model": {"model_id": "qwen3-8b", "pricing": RUNTIME_PRICING, **new_route},
    }

    response = await client.request(
        method,
        "/admin/routing/" + path.format(added=added, catalog=CHUTES),
        json=bodies[body],
        headers=AUTH,
    )

    assert (response.status_code, response.json()) == (422, {"detail": QUERY_OR_FRAGMENT})
    verify_mock.assert_not_awaited()
    provider_routes.log_admin_action.assert_not_awaited()
    op_store.upsert_provider_route_candidate.assert_not_awaited()
    op_store.upsert_provider_route_config.assert_not_awaited()
    assert route_executor.routes["minimax-fast"].raw_adapters == before
    assert "qwen3-8b" not in route_executor.routes


def _gpu_server_rows(base_url: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Routes to ``gpu-box``'s server stored at *base_url*, as an earlier release saved them.

    A model created from the server, a route added to minimax-fast and its
    Chutes route edited onto the server.
    """
    created = {**_orphan_gpu_box_row(), "base_url": base_url}
    added = {
        **_orphan_gpu_box_row(),
        "model_id": "minimax-fast",
        "route_id": "minimax-fast:gpu-box-api",
        "pricing": None,
        "base_url": base_url,
    }
    edited = {**_gpu_server_override(), "base_url": base_url}
    return created, added, edited


def _live_base_urls(route_executor, model_id: str) -> dict[str, str]:
    return {
        provider_routes._route_id_for_entry(adapter, endpoint_id): adapter.config.base_url
        for adapter, _weight, endpoint_id in _live_route(route_executor, model_id).raw_adapters
    }


@pytest.mark.asyncio
async def test_routes_stored_with_a_bare_query_or_fragment_still_load_at_start(keyless_gpu_server):
    """Saved before Admin refused them: a start builds them as stored and keeps the saved edit."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = keyless_gpu_server
    stored_url = GPU_SERVER_URL + "?"
    created, added, edited = _gpu_server_rows(stored_url)
    # A catalog route may name its own id (route_metadata.route_id). A start
    # deletes the saved edit of a `route-` id it cannot build, so a start that
    # refused the stored URL would lose this row.
    route_id = "route-chutes"
    chutes = next(
        adapter
        for adapter, _weight, endpoint_id in route_executor.routes["minimax-fast"].raw_adapters
        if endpoint_id == CHUTES
    )
    chutes.config.route_metadata["route_id"] = route_id
    _resync_catalog_seeds(client.app.state.services)
    op_store.list_all_provider_route_configs.return_value = [{**edited, "route_id": route_id}]
    op_store.list_provider_route_configs_for_model.return_value = [{**edited, "route_id": route_id}]

    restored = await _restore_runtime_rows(keyless_gpu_server, [created, added])
    await _reconcile_cold_start(client.app.state.services, op_store)

    op_store.delete_provider_route_config.assert_not_awaited()
    assert restored["deepseek-v4-flash:gpu-box-api"].config.base_url == stored_url
    live = _live_base_urls(route_executor, "minimax-fast")
    assert live["minimax-fast:gpu-box-api"] == stored_url
    assert live[route_id] == stored_url


@pytest.mark.asyncio
async def test_routes_stored_with_a_bare_query_or_fragment_are_built_by_the_refresh(
    keyless_gpu_server,
):
    """Another process, or an earlier release, saved them: this one builds them as stored."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = keyless_gpu_server
    stored_url = GPU_SERVER_URL + "?"
    created, added, edited = _gpu_server_rows(stored_url)
    services = client.app.state.services

    await _reconcile_stored_model(
        services,
        op_store,
        "minimax-fast",
        candidates=[added],
        configs=[edited],
    )
    await _reconcile_stored_model(
        services,
        op_store,
        "deepseek-v4-flash",
        candidates=[created],
        configs=[],
        strategy="fixed",
        required_role="admin",
    )

    assert _live_base_urls(route_executor, "deepseek-v4-flash") == {
        "deepseek-v4-flash:gpu-box-api": stored_url
    }
    live = _live_base_urls(route_executor, "minimax-fast")
    assert live["minimax-fast:gpu-box-api"] == stored_url
    assert live[CHUTES] == stored_url


@pytest.mark.asyncio
async def test_a_deleted_catalog_route_is_restored_onto_its_edit_with_a_bare_question_mark(
    keyless_gpu_server,
):
    """A restore brings back the stored edit, as a start and the refresh do, not the catalog's."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = keyless_gpu_server
    _RouteStateTable(client, op_store, route_executor)
    stored_url = GPU_SERVER_URL + "?"
    _created, _added, edited = _gpu_server_rows(stored_url)
    op_store.list_provider_route_configs_for_model.return_value = [edited]
    op_store.list_all_provider_route_configs.return_value = [edited]
    await _reconcile_cold_start(client.app.state.services, op_store)
    assert (await _remove(client, CHUTES)).status_code == 200

    restored = await _restore(client, CHUTES)

    assert restored.status_code == 200, restored.text
    assert _live_base_urls(route_executor, "minimax-fast")[CHUTES] == stored_url


@pytest.mark.asyncio
async def test_deployment_type_edit_verify_legacy_update_and_reload(admin_client):
    client, op_store, executor, _routewise, verify_mock = admin_client
    route = executor.routes["minimax-fast"]
    adapter = route.raw_adapters[1][0]
    original_endpoint = adapter.config.endpoint_id
    adapter.config.base_url = "http://10.0.0.5:8000/v1"
    _resync_catalog_seeds(client.app.state.services)
    payload = {
        "upstream_provider": "featherless",
        "base_url": adapter.config.base_url,
        "provider_model_id": adapter.config.provider_model_id,
        "deployment_type": "self_hosted",
    }
    path = "minimax-fast/minimax-fast:featherless-api"
    response = await client.post(
        f"/admin/routing/provider-route-verifications/{path}", json=payload, headers=AUTH
    )
    assert response.status_code == 200, response.text
    assert verify_mock.await_args.args[0].adapter.config.deployment_type == "self_hosted"
    assert adapter.config.deployment_type == "auto"
    op_store.upsert_provider_route_config.assert_not_awaited()

    response = await client.put(
        f"/admin/routing/provider-routes/{path}", json=payload, headers=AUTH
    )
    assert response.status_code == 200, response.text
    assert response.json()["deployment_type"] == "self_hosted"
    assert response.json()["endpoint_id"] == original_endpoint
    assert op_store.upsert_provider_route_config.await_args.kwargs == {
        "deployment_type": "self_hosted",
        "deployment_type_inferred": False,
    }
    updated = _live_route(client, "minimax-fast").raw_adapters[1][0]
    assert updated.config.deployment_type == "self_hosted"
    assert updated.config.provider_type == "concurrency"
    assert updated.config.concurrency_pool == adapter.config.concurrency_pool

    columns = (
        "model_id",
        "route_id",
        "provider",
        "openrouter_sort",
        "base_url",
        "api_key_id",
        "provider_model_id",
        "quota_limit",
        "concurrency_limit",
        "updated_by",
    )

    def persisted_row():
        call = op_store.upsert_provider_route_config.await_args
        row = dict(zip(columns, call.args, strict=True))
        row.update(call.kwargs)
        return row

    op_store.list_provider_route_configs_for_model.return_value = [persisted_row()]

    # An older client changing credentials must not reset an explicit declaration.
    payload.pop("deployment_type")
    response = await client.put(
        f"/admin/routing/provider-routes/{path}", json=payload, headers=AUTH
    )
    assert response.status_code == 200, response.text
    assert response.json()["deployment_type"] == "self_hosted"
    persisted = persisted_row()
    assert persisted["deployment_type"] == "self_hosted"
    op_store.list_all_provider_route_configs.return_value = [persisted]
    op_store.list_provider_route_configs_for_model.return_value = [persisted]
    # Simulate cold-start reload over the original YAML baseline.
    await _reconcile_cold_start(client.app.state.services, op_store)
    assert (
        _live_route(client, "minimax-fast").raw_adapters[1][0].config.deployment_type
        == "self_hosted"
    )

    # "auto" is no longer accepted as a persisted deployment_type.
    payload["deployment_type"] = "auto"
    response = await client.put(
        f"/admin/routing/provider-routes/{path}", json=payload, headers=AUTH
    )
    assert response.status_code == 422

    # Explicit provider_api switches the route back from self_hosted.
    payload["deployment_type"] = "provider_api"
    response = await client.put(
        f"/admin/routing/provider-routes/{path}", json=payload, headers=AUTH
    )
    assert response.status_code == 200, response.text
    assert response.json()["deployment_type"] == "provider_api"


@pytest.mark.asyncio
async def test_new_route_does_not_inherit_template_deployment_type(admin_client):
    client, _op_store, executor, _routewise, _verify_mock = admin_client
    executor.routes["minimax-fast"].raw_adapters[0][0].config.deployment_type = "self_hosted"
    _resync_catalog_seeds(client.app.state.services)
    response = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "on_demand",
            "upstream_provider": "openrouter",
            "base_url": "https://openrouter.ai/api/v1",
            "provider_model_id": "minimax/minimax-m2.5",
            "weight": 1,
        },
        headers=AUTH,
    )
    assert response.status_code == 200, response.text
    assert response.json()["deployment_type"] == "provider_api"


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["auto", "local"])
async def test_route_deployment_type_rejects_invalid_values(admin_client, value):
    client, _op_store, _executor, _routewise, verify_mock = admin_client
    response = await client.put(
        "/admin/routing/provider-routes/minimax-fast/minimax-fast:featherless-api",
        json={
            "upstream_provider": "featherless",
            "base_url": "https://api.featherless.ai/v1",
            "deployment_type": value,
        },
        headers=AUTH,
    )
    assert response.status_code == 422
    verify_mock.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base_url", "provider"),
    [
        # A move still passes the address policy: cloud metadata is refused.
        ("http://169.254.169.254/v1", "featherless"),
        ("https://example.com:invalid/v1", "featherless"),
        ("https://[invalid/v1", "featherless"),
    ],
)
async def test_deployment_edit_still_validates_a_new_target(admin_client, base_url, provider):
    client, _store, executor, _routewise, verify_mock = admin_client
    executor.routes["minimax-fast"].raw_adapters[1][0].config.base_url = "http://10.0.0.5:8000/v1"
    response = await client.put(
        "/admin/routing/provider-routes/minimax-fast/minimax-fast:featherless-api",
        json={
            "upstream_provider": provider,
            "base_url": base_url,
            "deployment_type": "self_hosted",
        },
        headers=AUTH,
    )
    assert response.status_code == 422
    verify_mock.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "base_url", "declared_type", "expected_type", "persisted_type"),
    [
        ("featherless", "https://api.featherless.ai/v2", None, "provider_api", "provider_api"),
        ("openrouter", "https://openrouter.ai/api/v1", None, "provider_api", "provider_api"),
        ("openrouter", "https://openrouter.ai/api/v1", "self_hosted", "self_hosted", "self_hosted"),
        # Unmoved and undeclared: the row keeps following the model catalog value.
        ("featherless", "api.featherless.ai/v1/", None, "self_hosted", None),
    ],
)
async def test_moving_route_does_not_inherit_old_endpoint_deployment_type(
    admin_client, provider, base_url, declared_type, expected_type, persisted_type
):
    client, op_store, executor, _routewise, verify_mock = admin_client
    route = executor.routes["minimax-fast"]
    original_entry = route.raw_adapters[1]
    original_entry[0].config.deployment_type = "self_hosted"
    _resync_catalog_seeds(client.app.state.services)
    payload = {
        "upstream_provider": provider,
        "base_url": base_url,
    }
    if provider == "openrouter":
        payload["openrouter_provider"] = "parasail"
    if declared_type is not None:
        payload["deployment_type"] = declared_type
    response = await client.put(
        "/admin/routing/provider-routes/minimax-fast/minimax-fast:featherless-api",
        json=payload,
        headers=AUTH,
    )
    assert response.status_code == 200, response.text
    assert response.json()["deployment_type"] == expected_type
    assert verify_mock.await_args.args[0].adapter.config.deployment_type == expected_type
    assert op_store.upsert_provider_route_config.await_args.kwargs == {
        "deployment_type": persisted_type,
        "deployment_type_inferred": declared_type is None and persisted_type is not None,
    }

    # A pre-migration DB override also omitted ownership. Replay it over the
    # original YAML endpoint to check that restart follows the same rule.
    args = op_store.upsert_provider_route_config.await_args.args
    columns = (
        "model_id",
        "route_id",
        "provider",
        "openrouter_sort",
        "base_url",
        "api_key_id",
        "provider_model_id",
        "quota_limit",
        "concurrency_limit",
        "updated_by",
    )
    persisted = dict(zip(columns, args, strict=True))
    persisted["deployment_type"] = declared_type
    op_store.list_all_provider_route_configs.return_value = [persisted]
    op_store.list_provider_route_configs_for_model.return_value = [persisted]
    await _reconcile_cold_start(client.app.state.services, op_store)
    assert (
        _live_route(client, "minimax-fast").raw_adapters[1][0].config.deployment_type
        == expected_type
    )


def _persisted_route_config(op_store) -> dict:
    call = op_store.upsert_provider_route_config.await_args
    columns = (
        "model_id",
        "route_id",
        "provider",
        "openrouter_sort",
        "base_url",
        "api_key_id",
        "provider_model_id",
        "quota_limit",
        "concurrency_limit",
        "updated_by",
    )
    row = dict(zip(columns, call.args, strict=True))
    row.update(call.kwargs)
    return row


@pytest.mark.asyncio
async def test_route_list_reports_an_override_that_failed_to_apply(admin_client):
    client, op_store, executor, _routewise, _verify_mock = admin_client
    route = executor.routes["minimax-fast"]
    yaml_entry = route.raw_adapters[1]
    yaml_entry[0].config.base_url = "http://10.0.0.5:8000/v1"
    _resync_catalog_seeds(client.app.state.services)
    response = await client.put(
        "/admin/routing/provider-routes/minimax-fast/minimax-fast:featherless-api",
        json={
            "upstream_provider": "featherless",
            "base_url": "http://10.0.0.5:8000/v1",
            "provider_model_id": "MiniMaxAI/MiniMax-M2.5",
            "deployment_type": "self_hosted",
            "concurrency_limit": 4,
        },
        headers=AUTH,
    )
    assert response.status_code == 200, response.text
    assert response.json()["override_applied"] is True
    row = _persisted_route_config(op_store)

    # models.yaml moves the engine, and the saved target no longer passes the
    # address policy (here cloud metadata), so replay skips the row.
    yaml_entry[0].config.base_url = "http://10.0.0.6:8000/v1"
    row["base_url"] = "http://169.254.169.254/v1"
    op_store.list_all_provider_route_configs.return_value = [row]
    op_store.list_provider_route_configs_for_model.return_value = [row]
    await _reconcile_cold_start(client.app.state.services, op_store)

    response = await client.get("/admin/routing/provider-routes/minimax-fast", headers=AUTH)
    listed = next(
        item
        for item in response.json()["routes"]
        if item["route_id"] == "minimax-fast:featherless-api"
    )
    assert listed["source"] == "override"
    assert listed["override_applied"] is False
    assert listed["base_url"] == "http://10.0.0.6:8000/v1"
    assert listed["deployment_type"] == "provider_api"
    assert listed["concurrency_limit"] == 1


@pytest.mark.asyncio
async def test_undeclared_edit_does_not_keep_an_unapplied_rows_deployment_type(admin_client):
    client, op_store, executor, _routewise, _verify_mock = admin_client
    route = executor.routes["minimax-fast"]
    yaml_entry = route.raw_adapters[1]
    yaml_entry[0].config.base_url = "http://10.0.0.5:8000/v1"
    yaml_entry[0].config.deployment_type = "self_hosted"
    _resync_catalog_seeds(client.app.state.services)
    # A saved move to another engine that failed to apply at boot: models.yaml serves.
    unapplied = {
        "model_id": "minimax-fast",
        "route_id": "minimax-fast:featherless-api",
        "provider": "featherless",
        "openrouter_sort": None,
        "base_url": "http://10.0.0.9:8000/v1",
        "api_key_id": None,
        "provider_model_id": "MiniMaxAI/MiniMax-M2.5",
        "quota_limit": None,
        "concurrency_limit": None,
        "updated_by": "admin",
        "deployment_type": "auto",
    }
    op_store.list_provider_route_configs_for_model.return_value = [unapplied]

    response = await client.put(
        "/admin/routing/provider-routes/minimax-fast/minimax-fast:featherless-api",
        json={
            "upstream_provider": "featherless",
            "base_url": "http://10.0.0.5:8000/v1",
            "provider_model_id": "MiniMaxAI/MiniMax-M2.5",
            "concurrency_limit": 3,
        },
        headers=AUTH,
    )
    assert response.status_code == 200, response.text
    assert response.json()["deployment_type"] == "self_hosted"
    row = _persisted_route_config(op_store)
    assert row["deployment_type"] is None

    # Restart: the new row applies and must keep the live declaration.
    op_store.list_all_provider_route_configs.return_value = [row]
    op_store.list_provider_route_configs_for_model.return_value = [row]
    await _reconcile_cold_start(client.app.state.services, op_store)
    assert (
        _live_route(client, "minimax-fast").raw_adapters[1][0].config.deployment_type
        == "self_hosted"
    )


@pytest.mark.asyncio
async def test_route_update_audit_records_deployment_type(admin_client):
    client, _op_store, _executor, _routewise, _verify_mock = admin_client
    response = await client.put(
        "/admin/routing/provider-routes/minimax-fast/minimax-fast:featherless-api",
        json={
            "upstream_provider": "featherless",
            "base_url": "https://api.featherless.ai/v1",
            "provider_model_id": "MiniMaxAI/MiniMax-M2.5",
            "deployment_type": "self_hosted",
        },
        headers=AUTH,
    )
    assert response.status_code == 200, response.text
    audit = provider_routes.log_admin_action.await_args.kwargs
    action, details = audit["action"], audit["details"]
    assert action == "routing.provider_routes.update"
    assert details["old_deployment_type"] == "provider_api"
    assert details["deployment_type"] == "self_hosted"


#: The Featherless catalog route of minimax-fast, as the edit form sends it back.
FEATHERLESS_AS_IT_IS = {
    "upstream_provider": "featherless",
    "base_url": "https://api.featherless.ai/v1",
    "provider_model_id": "MiniMaxAI/MiniMax-M2.5",
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "target_changed"),
    [
        # Where the route sends requests stays: a limit, a deployment type, a spelling.
        ({"concurrency_limit": 3}, False),
        ({"deployment_type": "self_hosted"}, False),
        ({"base_url": "https://API.featherless.ai/v1/"}, False),
        # Somewhere new: another address, upstream model or stored key.
        ({"base_url": "https://api.featherless.ai/v2"}, True),
        ({"provider_model_id": "MiniMaxAI/MiniMax-M2.5-Lightning"}, True),
        ({"api_key_id": "db-featherless"}, True),
    ],
    ids=["limit", "deployment", "spelling", "base-url", "upstream-model", "stored-key"],
)
async def test_a_catalog_route_edit_audits_whether_it_moved_the_route(
    admin_client, body, target_changed
):
    """The administrator-activity alert reports a catalog route sent somewhere new, not a
    save that changes a limit."""
    client, op_store, _executor, _routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("featherless", "featherless-db-key-1234567890")

    response = await client.put(
        f"/admin/routing/provider-routes/{YAML_ROUTE_PATH}",
        json={**FEATHERLESS_AS_IT_IS, **body},
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    [details] = [
        call.kwargs["details"]
        for call in provider_routes.log_admin_action.await_args_list
        if call.kwargs["action"] == "routing.provider_routes.update"
    ]
    assert details["target_changed"] is target_changed
    alert = dangerous_description("routing.provider_routes.update", details)
    assert alert == ("pointed a catalog route at a new target" if target_changed else None)


@pytest.mark.asyncio
async def test_a_pinned_openrouter_route_sent_back_as_it_is_did_not_move(admin_client):
    """A pinned route reports its bare pin; the form names it openrouter[pin]."""
    client, _op_store, _executor, _routewise, _verify_mock = admin_client

    response = await client.put(
        "/admin/routing/provider-routes/minimax-fast/minimax-fast:openrouter[deepinfra]-api",
        json={
            "upstream_provider": "openrouter",
            "openrouter_provider": "deepinfra",
            "base_url": "https://openrouter.ai/api/v1",
            "provider_model_id": "minimax/minimax-m2.5",
        },
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    details = provider_routes.log_admin_action.await_args.kwargs["details"]
    assert details["target_changed"] is False


@pytest.mark.asyncio
async def test_a_catalog_route_edit_that_keeps_its_stored_key_did_not_move(admin_client):
    """The key a route's stored edit names is the one it sends; naming it again moves nothing."""
    client, op_store, _executor, _routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("featherless", "featherless-db-key-1234567890")
    keyed = {**FEATHERLESS_AS_IT_IS, "api_key_id": "db-featherless"}
    first = await client.put(
        f"/admin/routing/provider-routes/{YAML_ROUTE_PATH}", json=keyed, headers=AUTH
    )
    assert first.status_code == 200, first.text
    op_store.list_provider_route_configs_for_model.return_value = [
        _persisted_route_config(op_store)
    ]
    provider_routes.log_admin_action.reset_mock()

    response = await client.put(
        f"/admin/routing/provider-routes/{YAML_ROUTE_PATH}",
        json={**keyed, "concurrency_limit": 2},
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    details = provider_routes.log_admin_action.await_args.kwargs["details"]
    assert details["target_changed"] is False


@pytest.mark.asyncio
async def test_omitted_deployment_type_on_lan_and_engine_routes_keeps_ssrf_protection(
    admin_client, monkeypatch
):
    """Admin API routes that omit deployment_type keep conservative remote-media SSRF checks."""
    client, op_store, executor, _routewise, _verify_mock = admin_client
    table = _CandidateTable(op_store)
    monkeypatch.setitem(
        provider_routes.PROVIDER_TARGETS,
        "vllm",
        provider_routes.ProviderTarget(
            provider="vllm",
            label="vLLM",
            kind="vllm",
            key_provider="vllm",
            default_base_url="https://203.0.113.9:8000/v1",
        ),
    )

    async def keys_go_there(_op_store, _prepared):
        return True

    monkeypatch.setattr(provider_routes, "_keys_go_to", keys_go_there)
    op_store.list_provider_keys_full.return_value = ["vllm-db-key-1234567890"]
    original_entries = list(executor.routes["minimax-fast"].raw_adapters)

    # 1. Creating a remote vllm candidate without deployment_type marks it inferred and SSRF-safe.
    create = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "on_demand",
            "upstream_provider": "vllm",
            "base_url": "https://203.0.113.9:8000/v1",
            "provider_model_id": "served-vllm",
            "weight": 1.0,
        },
        headers=AUTH,
    )
    assert create.status_code == 200, create.text
    route_id = create.json()["route_id"]
    assert create.json()["deployment_type"] == "provider_api"
    created_adapter = _live_route(client, "minimax-fast").raw_adapters[-1][0]
    assert created_adapter.config.deployment_type == "provider_api"
    assert created_adapter.config.deployment_type_inferred is True
    assert await created_adapter._engine_reads_our_network() is True
    assert table.row("minimax-fast", route_id)["deployment_type_inferred"] is True

    # Boot restore preserves deployment_type_inferred=True and SSRF protection.
    restarted_router = FixedRouter()
    restarted_router.register_route("minimax-fast", yaml_entries_as_weights(original_entries))
    restarted_services = AppServices(
        router=restarted_router,
        model_router_registry=_real_registry(restarted_router),
        operational_store=op_store,
    )
    await _reconcile_cold_start(restarted_services, op_store)
    restored_candidate = _live_route(restarted_services, "minimax-fast").raw_adapters[-1][0]
    assert restored_candidate.config.deployment_type == "provider_api"
    assert restored_candidate.config.deployment_type_inferred is True
    assert await restored_candidate._engine_reads_our_network() is True

    # 2. Moving that candidate to a LAN host without declaring deployment_type stays SSRF-safe.
    moved = await client.patch(
        f"/admin/routing/provider-route-candidates/minimax-fast/{route_id}",
        json={
            "upstream_provider": "minimax",
            "base_url": "http://10.0.0.5:8000/v1",
            "provider_model_id": "served-lan",
        },
        headers=AUTH,
    )
    assert moved.status_code == 200, moved.text
    moved_adapter = _live_route(client, "minimax-fast").raw_adapters[-1][0]
    assert moved_adapter.config.deployment_type == "provider_api"
    assert moved_adapter.config.deployment_type_inferred is True
    assert await moved_adapter._engine_reads_our_network() is True
    assert table.row("minimax-fast", route_id)["deployment_type_inferred"] is True

    # 3. Explicitly declaring provider_api opts out of remote-media inlining for a LAN proxy.
    explicit = await client.patch(
        f"/admin/routing/provider-route-candidates/minimax-fast/{route_id}",
        json={"deployment_type": "provider_api"},
        headers=AUTH,
    )
    assert explicit.status_code == 200, explicit.text
    explicit_adapter = _live_route(client, "minimax-fast").raw_adapters[-1][0]
    assert explicit_adapter.config.deployment_type == "provider_api"
    assert explicit_adapter.config.deployment_type_inferred is False
    assert await explicit_adapter._engine_reads_our_network() is False
    assert table.row("minimax-fast", route_id)["deployment_type_inferred"] is False

    # 4. Moving a config route override to a LAN host without declaring deployment_type stays safe.
    override_resp = await client.put(
        "/admin/routing/provider-routes/minimax-fast/minimax-fast:featherless-api",
        json={
            "upstream_provider": "featherless",
            "base_url": "http://10.0.0.6:8000/v1",
            "provider_model_id": "MiniMaxAI/MiniMax-M2.5",
        },
        headers=AUTH,
    )
    assert override_resp.status_code == 200, override_resp.text
    override_adapter = _live_route(client, "minimax-fast").raw_adapters[1][0]
    assert override_adapter.config.deployment_type == "provider_api"
    assert override_adapter.config.deployment_type_inferred is True
    assert await override_adapter._engine_reads_our_network() is True
    persisted_override = _persisted_route_config(op_store)
    assert persisted_override["deployment_type"] == "provider_api"
    assert persisted_override["deployment_type_inferred"] is True

    op_store.list_all_provider_route_configs.return_value = [persisted_override]
    op_store.list_provider_route_configs_for_model.return_value = [persisted_override]
    await _reconcile_cold_start(restarted_services, op_store)
    reloaded_override = _live_route(restarted_services, "minimax-fast").raw_adapters[1][0]
    assert reloaded_override.config.deployment_type == "provider_api"
    assert reloaded_override.config.deployment_type_inferred is True
    assert await reloaded_override._engine_reads_our_network() is True


# ---------------------------------------------------------------------------
# Disable, enable, delete and restore -- one set of operations for both sources
# ---------------------------------------------------------------------------


class _RouteStateTable:
    """Stateful stand-in for ``provider_route_states`` with a real resolver on top."""

    def __init__(self, client, op_store, route_executor) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        op_store.set_provider_route_state = AsyncMock(side_effect=self.set)
        op_store.list_all_provider_route_states = AsyncMock(side_effect=self.list_all)
        self.resolver = RouteStateResolver(op_store)
        client.app.state.services.route_state_resolver = self.resolver
        route_executor.route_state_resolver = self.resolver

    async def set(
        self,
        model_id,
        route_id,
        *,
        disabled,
        removed,
        updated_by,
        expected_disabled=None,
        expected_removed=None,
    ):
        if expected_disabled is not None:
            # Compare-and-set, as the store does: a route with no row has neither flag.
            row = self.rows.get((model_id, route_id))
            stored = (row["disabled"], row["removed"]) if row else (False, False)
            if stored != (expected_disabled, expected_removed):
                return False
        if not disabled and not removed:
            self.rows.pop((model_id, route_id), None)
            return True
        self.rows[(model_id, route_id)] = {
            "model_id": model_id,
            "route_id": route_id,
            "disabled": disabled,
            "removed": removed,
            "updated_by": updated_by,
        }
        return True

    async def list_all(self):
        return [dict(row) for _key, row in sorted(self.rows.items())]


FEATHERLESS = "minimax-fast:featherless-api"
CHUTES = "minimax-fast:chutes-api"
DEEPINFRA = "minimax-fast:openrouter[deepinfra]-api"


def _effective_weights(route_executor, model_id: str = "minimax-fast") -> dict[str, float]:
    bundle = _live_bundle(route_executor, model_id)
    table = (
        bundle.route_table
        if bundle is not None and bundle.route_table is not None
        else route_executor
    )
    for effective in table.iter_effective_routes():
        if effective.canonical_model_id == model_id:
            return {
                adapter.config.route_metadata.get("route_id") or adapter.config.endpoint_id: weight
                for adapter, weight in effective.adapters
            }
    raise AssertionError(f"{model_id} is not routed")


async def _set_state(client, route_id: str, disabled: bool, model_id: str = "minimax-fast"):
    return await client.patch(
        f"/admin/routing/provider-route-states/{model_id}/{route_id}",
        json={"disabled": disabled},
        headers=AUTH,
    )


def _audited_actions() -> list[str]:
    return [call.kwargs["action"] for call in provider_routes.log_admin_action.await_args_list]


@pytest.mark.asyncio
async def test_disable_and_enable_a_runtime_route(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    states = _RouteStateTable(client, op_store, route_executor)
    _CandidateTable(op_store)
    await _add_minimax_runtime_route(client, op_store)

    disabled = await _set_state(client, MINIMAX_ROUTE_ID, True)
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["source"] == "runtime"
    assert disabled.json()["disabled"] is True
    assert _effective_weights(route_executor)[MINIMAX_ROUTE_ID] == 0.0

    # An edit keeps the route disabled: the state follows the route id.
    edited = await _patch_candidate(client, MINIMAX_ROUTE_ID, OPENROUTER_PARASAIL_TARGET)
    assert edited.status_code == 200, edited.text
    assert edited.json()["disabled"] is True
    assert _effective_weights(route_executor)[MINIMAX_ROUTE_ID] == 0.0

    enabled = await _set_state(client, MINIMAX_ROUTE_ID, False)
    assert enabled.status_code == 200, enabled.text
    assert _effective_weights(route_executor)[MINIMAX_ROUTE_ID] > 0
    assert states.rows == {}


@pytest.mark.asyncio
async def test_a_failed_disable_leaves_the_route_enabled(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    states = _RouteStateTable(client, op_store, route_executor)
    _fail_next_publish(client.app.state.services)

    response = await _set_state(client, FEATHERLESS, True)
    assert response.status_code == 503
    assert "Configuration was saved" in response.json()["detail"]

    assert states.rows[("minimax-fast", FEATHERLESS)]["disabled"] is True
    assert not states.resolver.is_excluded("minimax-fast", FEATHERLESS)
    assert _effective_weights(route_executor)[FEATHERLESS] > 0
    assert "minimax-fast" in client.app.state.services.routing_retry_models
    assert _audited_actions() == ["routing.provider_routes.disable"]
    assert provider_routes.log_admin_action.await_args.kwargs["details"]["refresh_pending"] is True

    await client.app.state.services.routing_reconciler.reconcile_model(
        "minimax-fast", op_store=op_store
    )
    assert states.resolver.is_excluded("minimax-fast", FEATHERLESS)
    assert _effective_weights(route_executor)[FEATHERLESS] == 0.0


async def _remove(
    client, route_id: str, model_id: str = "minimax-fast", *, password: str | None = None
):
    """Delete a config route; *password* confirms removing the model with its last route."""
    return await client.post(
        f"/admin/routing/provider-route-removals/{model_id}/{route_id}",
        json=None if password is None else {"password": password},
        headers=AUTH,
    )


async def _restore(client, route_id: str, model_id: str = "minimax-fast"):
    return await client.delete(
        f"/admin/routing/provider-route-removals/{model_id}/{route_id}", headers=AUTH
    )


def _live_route_ids(route_executor, model_id: str = "minimax-fast") -> list[str]:
    return [
        provider_routes._route_id_for_entry(adapter, endpoint_id)
        for adapter, _weight, endpoint_id in _live_route(route_executor, model_id).raw_adapters
    ]


@pytest.mark.asyncio
async def test_delete_and_restore_a_config_route_across_a_restart(admin_client):
    client, op_store, route_executor, fake_routewise, _verify_mock = admin_client
    states = _RouteStateTable(client, op_store, route_executor)
    weights = _CandidateTable(op_store)
    resolver = _attach_weight_resolver(client, route_executor, weights)
    weights.weights[("minimax-fast", FEATHERLESS)] = 3.0
    resolver.set_override("minimax-fast", FEATHERLESS, 3.0)
    yaml_entries = list(route_executor.routes["minimax-fast"].raw_adapters)

    removed = await _remove(client, FEATHERLESS)

    assert removed.status_code == 200, removed.text
    rows = {row["route_id"]: row for row in removed.json()["routes"]}
    assert rows[FEATHERLESS]["removed"] is True
    assert rows[CHUTES]["removed"] is False
    assert _live_route_ids(route_executor) == [CHUTES, DEEPINFRA]
    assert states.rows[("minimax-fast", FEATHERLESS)]["removed"] is True
    # Its weight override is kept so a restore brings back what was there.
    assert resolver.get_snapshot_for_model("minimax-fast") == {FEATHERLESS: 3.0}
    assert _audited_actions()[-1] == "routing.provider_routes.remove"

    # Restart with the same models.yaml: the route stays deleted.
    restarted = FixedRouter()
    restarted.register_route("minimax-fast", yaml_entries_as_weights(yaml_entries))
    reloaded = RouteStateResolver(op_store)
    await reloaded.load_all()
    restarted.route_state_resolver = reloaded
    services = AppServices(
        router=restarted,
        model_router_registry=_real_registry(restarted),
        operational_store=op_store,
        db_pools=MagicMock(),
        log_store=MagicMock(),
        route_state_resolver=reloaded,
    )
    await _reconcile_cold_start(services, op_store)
    assert _live_route_ids(services) == [CHUTES, DEEPINFRA]

    restored = await _restore(client, FEATHERLESS)

    assert restored.status_code == 200, restored.text
    rows = {row["route_id"]: row for row in restored.json()["routes"]}
    assert rows[FEATHERLESS]["removed"] is False
    assert rows[FEATHERLESS]["effective_weight"] == 3.0
    # Back at its models.yaml position.
    assert _live_route_ids(route_executor) == [CHUTES, FEATHERLESS, DEEPINFRA]
    assert states.rows == {}
    assert _effective_weights(route_executor)[FEATHERLESS] == 3.0
    assert _audited_actions()[-1] == "routing.provider_routes.restore"
    assert _live_router(client, "minimax-fast") is not fake_routewise


def yaml_entries_as_weights(entries):
    return [(adapter, weight) for adapter, weight, _endpoint_id in entries]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base_url", "refusal"),
    [
        ("http://10.20.30.40:8000/v1", "private, loopback or link-local"),
        # Nothing shows it is not private.
        ("http://gpu-box.lab.example:8000/v1", "could not be resolved"),
    ],
)
async def test_restore_refuses_a_saved_edit_on_a_private_address_with_the_switch_off(
    admin_client, monkeypatch, base_url, refusal
):
    """A restore is an Admin request, checked as a new route is.

    Restored without its edit, the route would keep the edit's row, which every
    process builds when it next rebuilds the model, so the restore is refused.
    """
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    states = _RouteStateTable(client, op_store, route_executor)
    edit = {
        "model_id": "minimax-fast",
        "route_id": CHUTES,
        "provider": "chutes",
        "openrouter_sort": None,
        "base_url": base_url,
        "api_key_id": None,
        "provider_model_id": "vendor/self-hosted",
        "quota_limit": None,
        "concurrency_limit": None,
        "deployment_type": "self_hosted",
        "updated_at": NOW,
        "updated_by": "seed-admin",
    }
    op_store.list_provider_route_configs_for_model.return_value = [edit]
    op_store.list_all_provider_route_configs.return_value = [edit]

    def getaddrinfo(host, *_args, **_kwargs):
        raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")

    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "1")
    await _reconcile_cold_start(client.app.state.services, op_store)
    assert (await _remove(client, CHUTES)).status_code == 200
    monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "0")

    refused = await _restore(client, CHUTES)

    assert refused.status_code == 422, refused.text
    detail = refused.json()["detail"]
    assert detail.startswith(
        f"route {CHUTES!r} cannot be restored while ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS=0"
    )
    assert refusal in detail
    assert CHUTES not in _live_route_ids(route_executor)
    assert states.rows[("minimax-fast", CHUTES)]["removed"] is True
    op_store.delete_provider_route_config.assert_not_awaited()

    # With the switch on, the same restore brings the route back as before.
    monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "1")
    restored = await _restore(client, CHUTES)

    assert restored.status_code == 200, restored.text
    assert CHUTES in _live_route_ids(route_executor)
    resolves = "10.20.30.40" in base_url
    served = _route_adapter(route_executor, CHUTES).config.base_url
    assert (served == base_url) is resolves
    row = {r["route_id"]: r for r in restored.json()["routes"]}[CHUTES]
    assert row["override_applied"] is resolves


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        # A quota route takes no concurrency limit.
        {"concurrency_limit": 3},
        # Only an OpenRouter route takes a sort.
        {"openrouter_sort": "price"},
    ],
    ids=["concurrency_limit", "openrouter_sort"],
)
@pytest.mark.parametrize(
    ("base_url", "restored"),
    [
        ("http://10.20.30.40:8000/v1", False),
        # The route's own catalog Base URL, which Admin does not check.
        ("https://llm.chutes.ai/v1", True),
    ],
    ids=["private", "catalog"],
)
async def test_restore_checks_a_saved_edits_base_url_before_the_rest_of_it(
    admin_client, monkeypatch, fault, base_url, restored
):
    """A saved edit that fails another check is restored without it, its row kept.

    Every process builds that row, without the private address rule, at the
    first rebuild after the other check passes. So the Base URL is checked
    first: with the switch off, one on a private address refuses the restore.
    """
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    states = _RouteStateTable(client, op_store, route_executor)
    edit = {
        "model_id": "minimax-fast",
        "route_id": CHUTES,
        "provider": "chutes",
        "openrouter_sort": None,
        "base_url": base_url,
        "api_key_id": None,
        "provider_model_id": "vendor/self-hosted",
        "quota_limit": None,
        "concurrency_limit": None,
        "deployment_type": "self_hosted",
        "updated_at": NOW,
        "updated_by": "seed-admin",
        **fault,
    }
    op_store.list_provider_route_configs_for_model.return_value = [edit]
    op_store.list_all_provider_route_configs.return_value = [edit]

    # Nothing resolves: a Base URL that is looked up is refused too.
    def getaddrinfo(host, *_args, **_kwargs):
        raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")

    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", getaddrinfo)
    await _reconcile_cold_start(client.app.state.services, op_store)
    assert (await _remove(client, CHUTES)).status_code == 200
    monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "0")

    response = await _restore(client, CHUTES)

    op_store.delete_provider_route_config.assert_not_awaited()
    if not restored:
        assert response.status_code == 422, response.text
        assert "private, loopback or link-local" in response.json()["detail"]
        assert CHUTES not in _live_route_ids(route_executor)
        assert states.rows[("minimax-fast", CHUTES)]["removed"] is True
        return
    # Restored on its catalog target, without the edit.
    assert response.status_code == 200, response.text
    served = _route_adapter(route_executor, CHUTES).config
    assert (served.base_url, served.provider_model_id) == (
        "https://llm.chutes.ai/v1",
        "MiniMaxAI/MiniMax-M2.5-TEE",
    )


@pytest.mark.asyncio
async def test_a_disabled_config_route_comes_back_disabled(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    _RouteStateTable(client, op_store, route_executor)
    assert (await _set_state(client, FEATHERLESS, True)).status_code == 200
    assert (await _remove(client, FEATHERLESS)).status_code == 200

    # A deleted route is restored, not edited or toggled.
    toggled = await _set_state(client, FEATHERLESS, False)
    assert toggled.status_code == 409, toggled.text
    assert toggled.json()["detail"] == (
        f"route {FEATHERLESS!r} is deleted from this deployment; restore it first"
    )

    restored = await _restore(client, FEATHERLESS)
    row = {r["route_id"]: r for r in restored.json()["routes"]}[FEATHERLESS]
    assert row["disabled"] is True
    assert _effective_weights(route_executor)[FEATHERLESS] == 0.0


@pytest.mark.asyncio
async def test_deleting_a_config_offload_route_is_refused(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    states = _RouteStateTable(client, op_store, route_executor)
    policy = json.dumps({"route_id": FEATHERLESS, "wait_seconds": 2.0})
    await op_store.set_setting("model_offload_route:minimax-fast", policy, "json", "admin")

    response = await _remove(client, FEATHERLESS)

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        f"route {FEATHERLESS!r} is the model's offload route; clear the offload route "
        "before deleting it"
    )
    assert states.rows == {}
    assert FEATHERLESS in _live_route_ids(route_executor)


def _minimax_catalog(*, include_minimax: bool = True) -> dict:
    models = []
    if include_minimax:
        models.append(
            {
                "id": "minimax-fast",
                "provider": "vllm",
                "base_url": "http://localhost:9/v1",
                "aliases": ["minimax-alias"],
            }
        )
    models.append({"id": "keep-me", "provider": "vllm", "base_url": "http://localhost:9/v1"})
    return {"auto": {"enabled": False}, "models": models}


async def _store_catalog(document: dict | str):
    """Store *document* as ``MODEL_CATALOG``; text is kept as given, as the Settings tab keeps it."""
    from serving.config.documents import encode

    text = document if isinstance(document, str) else encode(document)
    operational = app_config.attached_store().operational
    store = RoutingConfigStore(operational, [config_row("MODEL_CATALOG", text)])
    await app_config.load(store, bootstrap=False)
    app_config.attach(store)
    return store


def _stored_document(store) -> dict:
    from serving.config.documents import parse

    return parse(store.rows["MODEL_CATALOG"].value)


def _share_minimax_alias(route_executor) -> None:
    route_executor.routes["minimax-alias"] = route_executor.routes["minimax-fast"]


@pytest.mark.asyncio
async def test_removing_a_model_keeps_the_catalog_in_the_order_it_was_written(console_admin):
    """Removing a model leaves the rest of the catalog as it was written, effort levels included."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = console_admin
    _RouteStateTable(client, op_store, route_executor)
    effort_map = {"none": "none", "low": "low", "medium": "high", "high": "high", "xhigh": "max"}
    document = _minimax_catalog()
    document["models"][-1] = {
        "id": "keep-me",
        "route": [
            {
                "kind": "vllm",
                "base_url": "http://localhost:9/v1",
                "reasoning_effort_map": effort_map,
            }
        ],
    }
    store = await _store_catalog(json.dumps(document))
    for route_id in (CHUTES, FEATHERLESS):
        assert (await _remove(client, route_id)).status_code == 200

    response = await _remove(client, DEEPINFRA, password=ADMIN_PASSWORD)

    assert response.status_code == 200, response.text
    (kept,) = _stored_document(store)["models"]
    assert list(kept["route"][0]["reasoning_effort_map"]) == list(effort_map)


@pytest.mark.asyncio
async def test_a_concurrent_catalog_edit_keeps_the_model_serving(console_admin, monkeypatch):
    client, op_store, route_executor, _fake_routewise, _verify_mock = console_admin
    _RouteStateTable(client, op_store, route_executor)
    document = _minimax_catalog()
    store = await _store_catalog(document)
    assert (await _remove(client, CHUTES)).status_code == 200
    assert (await _remove(client, FEATHERLESS)).status_code == 200
    _share_minimax_alias(route_executor)

    async def refuse(*_args, **_kwargs):
        from serving.config.app_config import ConfigUpdateError

        raise ConfigUpdateError(409, "The configuration changed since it was loaded.")

    monkeypatch.setattr("serving.config.app_config.update", refuse)

    response = await _remove(client, DEEPINFRA, password=ADMIN_PASSWORD)

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "The configuration changed since it was loaded."
    assert DEEPINFRA in _live_route_ids(route_executor)
    assert "minimax-alias" in route_executor.routes
    assert _stored_document(store) == document
    op_store.delete_runtime_model_state.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_catalog_removal_without_storage_leaves_the_model_serving(console_admin):
    client, op_store, route_executor, _fake_routewise, _verify_mock = console_admin
    _RouteStateTable(client, op_store, route_executor)
    document = _minimax_catalog()
    store = await _store_catalog(document)
    assert (await _remove(client, CHUTES)).status_code == 200
    assert (await _remove(client, FEATHERLESS)).status_code == 200
    app_config.attach(None)

    response = await _remove(client, DEEPINFRA, password=ADMIN_PASSWORD)

    assert response.status_code == 503, response.text
    assert response.json()["detail"] == (
        "Configuration storage is unavailable: the database is not connected."
    )
    assert DEEPINFRA in _live_route_ids(route_executor)
    assert _stored_document(store) == document
    op_store.delete_runtime_model_state.assert_not_awaited()


@pytest.mark.asyncio
async def test_deleting_the_last_route_still_removes_a_model_absent_from_the_catalog(
    console_admin,
):
    client, op_store, route_executor, _fake_routewise, _verify_mock = console_admin
    _RouteStateTable(client, op_store, route_executor)
    document = _minimax_catalog(include_minimax=False)
    store = await _store_catalog(document)
    assert (await _remove(client, CHUTES)).status_code == 200
    assert (await _remove(client, FEATHERLESS)).status_code == 200

    # The model's required role and other overrides still go: it is confirmed.
    response = await _remove(client, DEEPINFRA, password=ADMIN_PASSWORD)

    assert response.status_code == 200, response.text
    assert response.json()["routes"] == []
    assert not _has_live_model(client, "minimax-fast")
    assert _stored_document(store) == document
    assert store.writes == []
    op_store.delete_runtime_model_state.assert_awaited_once()


@pytest.mark.asyncio
async def test_deleting_the_last_runtime_candidate_removes_its_config_model(console_admin):
    client, op_store, route_executor, _fake_routewise, _verify_mock = console_admin
    _RouteStateTable(client, op_store, route_executor)
    _CandidateTable(op_store)
    document = _minimax_catalog()
    store = await _store_catalog(document)
    await _add_minimax_runtime_route(client, op_store)
    for route_id in (CHUTES, FEATHERLESS, DEEPINFRA):
        removed = await _remove(client, route_id)
        assert removed.status_code == 200, removed.text
    assert _stored_document(store) == document
    assert _live_route_ids(route_executor) == [MINIMAX_ROUTE_ID]

    response = await client.request(
        "DELETE",
        f"/admin/routing/provider-route-candidates/minimax-fast/{MINIMAX_ROUTE_ID}",
        json={"password": ADMIN_PASSWORD},
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    assert response.json()["routes"] == []
    assert not _has_live_model(client, "minimax-fast")
    assert [model["id"] for model in _stored_document(store)["models"]] == ["keep-me"]
    op_store.delete_runtime_model_state.assert_awaited_once()
    assert provider_routes.log_admin_action.await_args_list[-1].kwargs["details"]["source"] == (
        "config"
    )


# --- a model other accounts may use, or a catalog model's removal, is confirmed --

#: A model's first route, at a host OpenRouter's keys already go to.
OPEN_MODEL = {
    "model_id": "deepseek-v4-flash",
    "strategy": "fixed",
    "route_type": "on_demand",
    "upstream_provider": "openrouter",
    "openrouter_provider": "parasail",
    "base_url": "https://openrouter.ai/api/v1",
    "api_key_id": "db-openrouter",
    "provider_model_id": "deepseek/deepseek-v4-flash",
    "pricing": RUNTIME_PRICING,
    "capabilities": RUNTIME_CAPABILITIES,
}


async def _create_open_model(client, op_store, required_role: str, **body: Any):
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    return await client.post(
        "/admin/routing/provider-route-models",
        json={**OPEN_MODEL, "required_role": required_role, **body},
        headers=AUTH,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("required_role", ["free", "internal"])
async def test_the_admin_token_creates_no_model_other_accounts_may_use(admin_client, required_role):
    """Who may use a model is confirmed, so removing a model and creating it again
    cannot widen it unconfirmed; the admin token cannot confirm."""
    client, op_store, route_executor, _fake_routewise, verify_mock = admin_client
    provider_routes.log_admin_action.reset_mock()

    response = await _create_open_model(client, op_store, required_role, password="anything")

    assert response.status_code == 403, response.text
    assert "admin token cannot confirm" in response.json()["detail"]
    verify_mock.assert_not_awaited()
    op_store.upsert_provider_route_candidate.assert_not_awaited()
    assert "deepseek-v4-flash" not in route_executor.routes
    # The refused attempt is on record as the model it would have created.
    refused = provider_routes.log_admin_action.await_args.kwargs
    assert refused["action"] == "routing.provider_routes.model.create"
    assert refused["success"] is False
    assert refused["details"]["required_role"] == required_role
    assert refused["details"]["error"] == "the confirmation was refused (HTTP 403)"
    assert provider_routes.log_admin_action.await_count == 1


@pytest.mark.asyncio
async def test_a_model_other_accounts_may_use_is_asked_for_then_created(console_admin):
    client, op_store, route_executor, _fake_routewise, verify_mock = console_admin

    asked = await _create_open_model(client, op_store, "free")

    # Asked before any proof is checked or the route is tried.
    assert asked.status_code == 403, asked.text
    assert asked.json()["error_code"] == "ADMIN_CONFIRMATION_REQUIRED"
    assert asked.json()["detail"].startswith(
        "Creating a model that accounts other than administrators may use needs"
    )
    op_store.get_user_by_id.assert_not_awaited()
    verify_mock.assert_not_awaited()
    assert "deepseek-v4-flash" not in route_executor.routes

    wrong = await _create_open_model(client, op_store, "free", password=WRONG_PASSWORD)

    assert wrong.status_code == 400, wrong.text
    verify_mock.assert_not_awaited()
    assert "deepseek-v4-flash" not in route_executor.routes

    created = await _create_open_model(client, op_store, "free", password=ADMIN_PASSWORD)

    assert created.status_code == 200, created.text
    verify_mock.assert_awaited_once()
    assert _live_route(client, "deepseek-v4-flash").required_role == "free"
    op_store.set_setting.assert_any_await(
        "model_required_role:deepseek-v4-flash", "free", "string", "admin@example.com"
    )


@pytest.mark.asyncio
async def test_one_confirmation_covers_the_role_and_the_keys_new_address(console_admin):
    """A fresh single sign-on confirms one change, so the save asks once for both."""
    client, op_store, _route_executor, _fake_routewise, verify_mock = console_admin

    asked = await _create_open_model(client, op_store, "pro", base_url=NEW_HOST_URL)

    assert asked.status_code == 403, asked.text
    assert asked.json()["error_code"] == "ADMIN_CONFIRMATION_REQUIRED"
    assert asked.json()["detail"].startswith(
        "Creating a model that accounts other than administrators may use, and sending the "
        "provider's stored API keys where none of its routes sends them needs"
    )

    created = await _create_open_model(
        client, op_store, "pro", base_url=NEW_HOST_URL, password=ADMIN_PASSWORD
    )

    assert created.status_code == 200, created.text
    assert op_store.get_user_by_id.await_count == 1
    verify_mock.assert_awaited_once()
    assert _live_route(client, "deepseek-v4-flash").required_role == "pro"


#: An application that API_KEY_AUTHORIZATION_RESERVED_MODELS reserves OPEN_MODEL's id for.
RESERVING_APPLICATION = "agent.example.org"


@pytest.fixture
def reserved_open_model(monkeypatch):
    """OPEN_MODEL's id reserved for an application, whose users it serves whatever its role."""
    monkeypatch.setenv(ENV_RESERVED_MODELS, f"{RESERVING_APPLICATION}=deepseek-v4-flash")


@pytest.mark.asyncio
@pytest.mark.parametrize("password", [None, "anything"], ids=["no-password", "a-password"])
async def test_the_admin_token_creates_no_admin_only_model_an_application_reserved(
    admin_client, reserved_open_model, password
):
    """A reserved model serves every user of its application whatever role it requires, so
    an admin-only one is as open as a free one, and confirmed like one."""
    client, op_store, route_executor, _fake_routewise, verify_mock = admin_client
    provider_routes.log_admin_action.reset_mock()
    body = {} if password is None else {"password": password}

    response = await _create_open_model(client, op_store, "admin", **body)

    assert response.status_code == 403, response.text
    assert "admin token cannot confirm" in response.json()["detail"]
    verify_mock.assert_not_awaited()
    op_store.upsert_provider_route_candidate.assert_not_awaited()
    assert "deepseek-v4-flash" not in route_executor.routes
    refused = provider_routes.log_admin_action.await_args.kwargs
    assert refused["action"] == "routing.provider_routes.model.create"
    assert refused["success"] is False
    assert refused["details"]["required_role"] == "admin"
    assert refused["details"]["reserved_for"] == [RESERVING_APPLICATION]
    assert refused["details"]["error"] == "the confirmation was refused (HTTP 403)"
    assert dangerous_description(refused["action"], refused["details"]) == (
        "created a model that accounts other than administrators may use"
    )


@pytest.mark.asyncio
async def test_a_reserved_admin_only_model_is_asked_for_then_created(
    console_admin, reserved_open_model
):
    client, op_store, route_executor, _fake_routewise, verify_mock = console_admin
    provider_routes.log_admin_action.reset_mock()

    asked = await _create_open_model(client, op_store, "admin")

    assert asked.status_code == 403, asked.text
    assert asked.json()["error_code"] == "ADMIN_CONFIRMATION_REQUIRED"
    assert asked.json()["detail"].startswith(
        "Creating a model that accounts other than administrators may use needs"
    )
    verify_mock.assert_not_awaited()
    assert "deepseek-v4-flash" not in route_executor.routes

    created = await _create_open_model(client, op_store, "admin", password=ADMIN_PASSWORD)

    assert created.status_code == 200, created.text
    verify_mock.assert_awaited_once()
    assert _live_route(client, "deepseek-v4-flash").required_role == "admin"
    audited = provider_routes.log_admin_action.await_args.kwargs
    assert audited["action"] == "routing.provider_routes.model.create"
    assert audited["details"]["reserved_for"] == [RESERVING_APPLICATION]
    assert dangerous_description(audited["action"], audited["details"]) == (
        "created a model that accounts other than administrators may use"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reservations",
    [f"{RESERVING_APPLICATION}=another-model", "=deepseek-v4-flash"],
    ids=["another-model", "for-no-application"],
)
async def test_a_reservation_no_one_reaches_the_model_by_confirms_nothing(
    admin_client, monkeypatch, reservations
):
    """Another model's reservation, or one naming no application, which no caller passes."""
    monkeypatch.setenv(ENV_RESERVED_MODELS, reservations)
    client, op_store, _route_executor, _fake_routewise, verify_mock = admin_client
    provider_routes.log_admin_action.reset_mock()

    response = await _create_open_model(client, op_store, "admin")

    assert response.status_code == 200, response.text
    verify_mock.assert_awaited_once()
    assert _live_route(client, "deepseek-v4-flash").required_role == "admin"
    assert "reserved_for" not in provider_routes.log_admin_action.await_args.kwargs["details"]


# --- a model created under an earlier model's id does not keep who could use it --

#: The catalog entry of a model this process does not serve, under OPEN_MODEL's id.
CATALOG_ENTRY = {"id": "deepseek-v4-flash", "provider": "vllm", "base_url": "http://localhost:9/v1"}


class _VisibilityOverrides:
    """The ``model_visibility_overrides`` table on the fixture's store, and a resolver of it."""

    def __init__(self, client, op_store, rows: dict[str, str]) -> None:
        self.rows = dict(rows)

        async def get(model_id):
            role = self.rows.get(model_id)
            return None if role is None else {"model_id": model_id, "required_role": role}

        async def delete(model_id):
            return self.rows.pop(model_id, None) is not None

        op_store.get_model_visibility_override = AsyncMock(side_effect=get)
        op_store.delete_model_visibility_override = AsyncMock(side_effect=delete)
        self.resolver = ModelVisibilityResolver(op_store)
        client.app.state.services.model_visibility_resolver = self.resolver

    async def effective(self, model_id: str, default_role: str) -> str:
        return await self.resolver.get_effective_required_role(model_id, default_role)


@pytest.mark.asyncio
async def test_the_admin_token_cannot_reopen_a_model_through_an_override_its_id_kept(
    admin_client,
):
    """A catalog model opened to every account, then removed from the catalog, leaves its
    override stored; an admin-only model created under its id does not take it over."""
    client, op_store, _route_executor, _fake_routewise, verify_mock = admin_client
    await _store_catalog({"models": []})
    overrides = _VisibilityOverrides(client, op_store, {"deepseek-v4-flash": "free"})
    # This process served the earlier model, and holds its override.
    assert await overrides.effective("deepseek-v4-flash", "admin") == "free"
    provider_routes.log_admin_action.reset_mock()

    response = await _create_open_model(client, op_store, "admin")

    assert response.status_code == 200, response.text
    verify_mock.assert_awaited_once()
    assert overrides.rows == {}
    route = _live_route(client, "deepseek-v4-flash")
    assert route.required_role == "admin"
    assert await overrides.effective("deepseek-v4-flash", route.required_role) == "admin"
    created = provider_routes.log_admin_action.await_args.kwargs
    assert created["action"] == "routing.provider_routes.model.create"
    assert created["details"]["required_role"] == "admin"
    assert created["details"]["discarded_override_required_role"] == "free"


@pytest.mark.asyncio
async def test_the_override_an_id_kept_lets_the_admin_token_skip_no_confirmation(admin_client):
    """An override already open to free accounts confirms nothing for a model created as free."""
    client, op_store, route_executor, _fake_routewise, verify_mock = admin_client
    await _store_catalog({"models": []})
    overrides = _VisibilityOverrides(client, op_store, {"deepseek-v4-flash": "free"})

    response = await _create_open_model(client, op_store, "free")

    assert response.status_code == 403, response.text
    assert "admin token cannot confirm" in response.json()["detail"]
    verify_mock.assert_not_awaited()
    assert "deepseek-v4-flash" not in route_executor.routes
    assert overrides.rows == {"deepseek-v4-flash": "free"}


@pytest.mark.asyncio
async def test_a_confirmed_model_is_open_to_its_own_role_not_an_earlier_models(console_admin):
    client, op_store, _route_executor, _fake_routewise, _verify_mock = console_admin
    await _store_catalog({"models": []})
    overrides = _VisibilityOverrides(client, op_store, {"deepseek-v4-flash": "internal"})

    asked = await _create_open_model(client, op_store, "free")

    assert asked.status_code == 403, asked.text
    assert asked.json()["error_code"] == "ADMIN_CONFIRMATION_REQUIRED"
    assert overrides.rows == {"deepseek-v4-flash": "internal"}

    created = await _create_open_model(client, op_store, "free", password=ADMIN_PASSWORD)

    assert created.status_code == 200, created.text
    assert overrides.rows == {}
    route = _live_route(client, "deepseek-v4-flash")
    assert await overrides.effective("deepseek-v4-flash", route.required_role) == "free"


@pytest.mark.asyncio
@pytest.mark.parametrize("catalog", ["lists-the-id", "not-loaded"])
async def test_no_model_is_created_over_an_override_a_catalog_model_may_own(console_admin, catalog):
    """While the catalog lists the id, or cannot be read, the override may be a catalog
    model's that this process does not serve: dropping it would open that model."""
    client, op_store, route_executor, _fake_routewise, verify_mock = console_admin
    if catalog == "lists-the-id":
        await _store_catalog({"models": [CATALOG_ENTRY]})
    overrides = _VisibilityOverrides(client, op_store, {"deepseek-v4-flash": "pro"})
    provider_routes.log_admin_action.reset_mock()

    response = await _create_open_model(client, op_store, "free")

    # Refused before the administrator is asked to confirm, or the route is tried.
    assert response.status_code == 409, response.text
    assert response.json()["detail"].startswith(
        "A visibility override is stored for deepseek-v4-flash"
    )
    op_store.get_user_by_id.assert_not_awaited()
    verify_mock.assert_not_awaited()
    provider_routes.log_admin_action.assert_not_awaited()
    op_store.upsert_provider_route_candidate.assert_not_awaited()
    assert "deepseek-v4-flash" not in route_executor.routes
    assert overrides.rows == {"deepseek-v4-flash": "pro"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("catalog", "status"), [({"models": []}, 200), ({"models": [CATALOG_ENTRY]}, 409)]
)
async def test_an_override_stored_while_the_route_was_checked_is_read_again(
    admin_client, catalog, status
):
    client, op_store, route_executor, _fake_routewise, verify_mock = admin_client
    await _store_catalog(catalog)
    overrides = _VisibilityOverrides(client, op_store, {})

    async def stored_meanwhile(*_args, **_kwargs):
        overrides.rows["deepseek-v4-flash"] = "free"

    verify_mock.side_effect = stored_meanwhile

    response = await _create_open_model(client, op_store, "admin")

    assert response.status_code == status, response.text
    verify_mock.assert_awaited_once()
    if status == 200:
        assert overrides.rows == {}
        assert _live_route(client, "deepseek-v4-flash").required_role == "admin"
    else:
        assert overrides.rows == {"deepseek-v4-flash": "free"}
        op_store.upsert_provider_route_candidate.assert_not_awaited()
        assert "deepseek-v4-flash" not in route_executor.routes


@pytest.mark.asyncio
async def test_a_model_refused_for_state_its_id_kept_spends_no_confirmation(console_admin):
    """What would refuse the model is checked before the administrator is asked to confirm."""
    client, op_store, route_executor, _fake_routewise, verify_mock = console_admin
    op_store.get_setting.side_effect = lambda key: (
        "free" if key == "model_required_role:deepseek-v4-flash" else None
    )

    response = await _create_open_model(client, op_store, "free", password=ADMIN_PASSWORD)

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "Persisted runtime model state already exists: deepseek-v4-flash"
    )
    op_store.get_user_by_id.assert_not_awaited()
    verify_mock.assert_not_awaited()
    assert "deepseek-v4-flash" not in route_executor.routes


@pytest.mark.asyncio
async def test_a_process_reads_who_may_use_a_model_another_process_replaced_afresh(
    admin_client,
):
    """Another process removed the model, or created it again: this one drops its cached
    override, so a new model of the id is not served with the earlier one's access."""
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    table = _CandidateTable(op_store)
    assert (await _create_open_model(client, op_store, "admin")).status_code == 200
    [stored_row] = [
        row for (model, _route), row in table.rows.items() if model == OPEN_MODEL["model_id"]
    ]
    services = client.app.state.services
    resolver = MagicMock()
    services.model_visibility_resolver = resolver

    table.rows.clear()
    await services.routing_reconciler.reconcile_model("deepseek-v4-flash", op_store=op_store)

    assert not _has_live_model(services, "deepseek-v4-flash")
    resolver.invalidate_model.assert_called_once_with("deepseek-v4-flash")

    resolver.reset_mock()
    table.rows[("deepseek-v4-flash", stored_row["route_id"])] = stored_row
    op_store.list_settings.return_value = [
        {"key": "model_router_strategy:deepseek-v4-flash", "value": "fixed"},
        {"key": "model_required_role:deepseek-v4-flash", "value": "admin"},
    ]
    await services.routing_reconciler.reconcile_model("deepseek-v4-flash", op_store=op_store)

    assert _live_route(services, "deepseek-v4-flash").required_role == "admin"
    resolver.invalidate_model.assert_called_once_with("deepseek-v4-flash")


async def _down_to_its_last_catalog_route(client, op_store, route_executor):
    """minimax-fast, a model of the stored catalog, with only DEEPINFRA left."""
    _RouteStateTable(client, op_store, route_executor)
    document = _minimax_catalog()
    store = await _store_catalog(document)
    for route_id in (CHUTES, FEATHERLESS):
        assert (await _remove(client, route_id)).status_code == 200
    provider_routes.log_admin_action.reset_mock()
    return document, store


@pytest.mark.asyncio
async def test_the_admin_token_cannot_remove_a_catalog_model(admin_client, refused_confirmations):
    """Its last route takes the model out of MODEL_CATALOG, with its required role."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    document, store = await _down_to_its_last_catalog_route(client, op_store, route_executor)

    response = await _remove(client, DEEPINFRA, password="anything")

    assert response.status_code == 403, response.text
    assert "admin token cannot confirm" in response.json()["detail"]
    assert DEEPINFRA in _live_route_ids(route_executor)
    assert _stored_document(store) == document
    op_store.delete_runtime_model_state.assert_not_awaited()
    refused = provider_routes.log_admin_action.await_args.kwargs
    assert refused["action"] == "routing.provider_routes.model.delete"
    assert refused["success"] is False
    assert refused["details"] == {
        "model_id": "minimax-fast",
        "route_id": DEEPINFRA,
        "source": "config",
        "error": "the confirmation was refused (HTTP 403)",
    }
    refused_confirmations.assert_not_awaited()


@pytest.mark.asyncio
async def test_removing_a_catalog_model_is_asked_for_then_confirmed(console_admin):
    client, op_store, route_executor, _fake_routewise, _verify_mock = console_admin
    document, store = await _down_to_its_last_catalog_route(client, op_store, route_executor)

    asked = await _remove(client, DEEPINFRA)

    assert asked.status_code == 403, asked.text
    assert asked.json()["error_code"] == "ADMIN_CONFIRMATION_REQUIRED"
    assert asked.json()["detail"].startswith(
        "Removing a model from the model catalog with its last route needs"
    )
    op_store.get_user_by_id.assert_not_awaited()
    assert DEEPINFRA in _live_route_ids(route_executor)
    assert _stored_document(store) == document
    provider_routes.log_admin_action.assert_not_awaited()

    wrong = await _remove(client, DEEPINFRA, password=WRONG_PASSWORD)

    assert wrong.status_code == 400, wrong.text
    assert DEEPINFRA in _live_route_ids(route_executor)
    assert provider_routes.log_admin_action.await_args.kwargs["success"] is False

    removed = await _remove(client, DEEPINFRA, password=ADMIN_PASSWORD)

    assert removed.status_code == 200, removed.text
    assert not _has_live_model(client, "minimax-fast")
    assert [model["id"] for model in _stored_document(store)["models"]] == ["keep-me"]
    op_store.delete_runtime_model_state.assert_awaited_once()


@pytest.mark.asyncio
async def test_removing_a_catalog_models_last_runtime_route_is_confirmed(admin_client):
    """The runtime route is all the catalog model has left: deleting it removes the model."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    _RouteStateTable(client, op_store, route_executor)
    _CandidateTable(op_store)
    document = _minimax_catalog()
    store = await _store_catalog(document)
    await _add_minimax_runtime_route(client, op_store)
    for route_id in (CHUTES, FEATHERLESS, DEEPINFRA):
        assert (await _remove(client, route_id)).status_code == 200
    path = f"/admin/routing/provider-route-candidates/minimax-fast/{MINIMAX_ROUTE_ID}"

    refused = await client.request("DELETE", path, json={"password": "anything"}, headers=AUTH)

    assert refused.status_code == 403, refused.text
    assert _live_route_ids(route_executor) == [MINIMAX_ROUTE_ID]
    assert _stored_document(store) == document
    op_store.delete_runtime_model_state.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_runtime_models_last_route_is_deleted_unconfirmed(admin_client):
    """No catalog to rewrite; creating it again is what a role would need confirmed."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    _CandidateTable(op_store)
    assert (await _create_open_model(client, op_store, "admin")).status_code == 200
    [route_id] = _live_route_ids(route_executor, "deepseek-v4-flash")

    response = await client.delete(
        f"/admin/routing/provider-route-candidates/deepseek-v4-flash/{route_id}", headers=AUTH
    )

    assert response.status_code == 200, response.text
    assert "deepseek-v4-flash" not in route_executor.routes


@pytest.mark.asyncio
async def test_deleting_a_runtime_model_does_not_edit_the_catalog(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    document = {
        "models": [
            {
                "id": "deepseek-v4-flash",
                "provider": "vllm",
                "base_url": "http://localhost:9/v1",
            },
            {"id": "keep-me", "provider": "vllm", "base_url": "http://localhost:9/v1"},
        ]
    }
    store = await _store_catalog(document)
    create_response = await client.post(
        "/admin/routing/provider-route-models",
        json={
            "model_id": "deepseek-v4-flash",
            "strategy": "fixed",
            "route_type": "on_demand",
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "deepseek/deepseek-v4-flash",
            "weight": 1,
            "pricing": RUNTIME_PRICING,
            "capabilities": RUNTIME_CAPABILITIES,
        },
        headers=AUTH,
    )
    assert create_response.status_code == 200, create_response.text

    response = await client.delete(
        "/admin/routing/provider-route-candidates/deepseek-v4-flash/"
        "deepseek-v4-flash:openrouter[parasail]-api",
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    assert "deepseek-v4-flash" not in route_executor.routes
    assert _stored_document(store) == document
    assert store.writes == []


@pytest.mark.asyncio
async def test_a_failed_config_route_delete_keeps_the_route(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    states = _RouteStateTable(client, op_store, route_executor)
    _fail_next_publish(client.app.state.services)
    before = list(route_executor.routes["minimax-fast"].raw_adapters)

    response = await _remove(client, FEATHERLESS)
    assert response.status_code == 503
    assert "Configuration was saved" in response.json()["detail"]

    assert route_executor.routes["minimax-fast"].raw_adapters == before
    assert states.rows[("minimax-fast", FEATHERLESS)]["removed"] is True
    assert not states.resolver.is_excluded("minimax-fast", FEATHERLESS)
    assert "minimax-fast" in client.app.state.services.routing_retry_models
    assert _audited_actions() == ["routing.provider_routes.remove"]

    await client.app.state.services.routing_reconciler.reconcile_model(
        "minimax-fast", op_store=op_store
    )
    assert FEATHERLESS not in _live_route_ids(route_executor)
    assert states.resolver.is_excluded("minimax-fast", FEATHERLESS)


@pytest.mark.asyncio
async def test_a_runtime_route_is_deleted_as_a_candidate_not_marked_removed(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    _RouteStateTable(client, op_store, route_executor)
    table = _CandidateTable(op_store)
    await _add_minimax_runtime_route(client, op_store)

    marked = await _remove(client, MINIMAX_ROUTE_ID)
    assert marked.status_code == 400, marked.text
    assert marked.json()["detail"] == "Runtime-added provider routes must be deleted as candidates"

    deleted = await client.delete(
        f"/admin/routing/provider-route-candidates/minimax-fast/{MINIMAX_ROUTE_ID}",
        headers=AUTH,
    )
    assert deleted.status_code == 200, deleted.text
    assert ("minimax-fast", MINIMAX_ROUTE_ID) not in table.rows
    assert MINIMAX_ROUTE_ID not in _live_route_ids(route_executor)


@pytest.mark.asyncio
async def test_deleting_the_last_enabled_runtime_route_is_refused(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    _RouteStateTable(client, op_store, route_executor)
    _CandidateTable(op_store)
    await _add_minimax_runtime_route(client, op_store)
    for route_id in (CHUTES, FEATHERLESS, DEEPINFRA):
        assert (await _set_state(client, route_id, True)).status_code == 200

    response = await client.delete(
        f"/admin/routing/provider-route-candidates/minimax-fast/{MINIMAX_ROUTE_ID}",
        headers=AUTH,
    )

    assert response.status_code == 409, response.text
    assert "is the last enabled route of minimax-fast" in response.json()["detail"]
    assert MINIMAX_ROUTE_ID in _live_route_ids(route_executor)


@pytest.mark.asyncio
async def test_restoring_a_route_that_is_not_deleted_is_refused(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    _RouteStateTable(client, op_store, route_executor)

    response = await _restore(client, FEATHERLESS)

    assert response.status_code == 404, response.text
    assert response.json()["detail"] == f"route {FEATHERLESS!r} is not deleted"


@pytest.mark.asyncio
async def test_route_state_endpoints_require_admin(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    states = _RouteStateTable(client, op_store, route_executor)
    bad = {"Authorization": "Bearer not-the-admin-token"}

    responses = [
        await client.patch(
            f"/admin/routing/provider-route-states/minimax-fast/{FEATHERLESS}",
            json={"disabled": True},
            headers=bad,
        ),
        await client.post(
            f"/admin/routing/provider-route-removals/minimax-fast/{FEATHERLESS}", headers=bad
        ),
        await client.delete(
            f"/admin/routing/provider-route-removals/minimax-fast/{FEATHERLESS}", headers=bad
        ),
    ]

    assert all(response.status_code in {401, 403} for response in responses)
    assert states.rows == {}


@pytest.mark.asyncio
async def test_config_route_edit_refuses_an_endpoint_another_route_holds(admin_client):
    """Moving a config route onto a runtime route's endpoint would merge their state."""
    client, op_store, route_executor, _fake_routewise, verify_mock = admin_client
    _CandidateTable(op_store)
    await _add_minimax_runtime_route(client, op_store)
    verify_mock.reset_mock()
    before = list(route_executor.routes["minimax-fast"].raw_adapters)

    response = await client.put(
        f"/admin/routing/provider-routes/minimax-fast/{CHUTES}",
        json={
            "upstream_provider": "minimax",
            "base_url": "https://api.minimax.io/v1",
            "provider_model_id": "MiniMax-M2.5",
        },
        headers=AUTH,
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        f"another route of this model already uses endpoint id {MINIMAX_ROUTE_ID!r}"
    )
    verify_mock.assert_not_awaited()
    op_store.upsert_provider_route_config.assert_not_awaited()
    assert route_executor.routes["minimax-fast"].raw_adapters == before


# -- Editing an existing route's capabilities -------------------------------

YAML_ROUTE_PATH = "minimax-fast/minimax-fast:featherless-api"


def _route_adapter(route_executor, route_id: str):
    for adapter, _weight, endpoint_id in _live_route(route_executor, "minimax-fast").raw_adapters:
        if provider_routes._route_id_for_entry(adapter, endpoint_id) == route_id:
            return adapter
    raise AssertionError(f"no route {route_id}")


@pytest.mark.asyncio
async def test_put_route_capabilities_overrides_a_yaml_route(admin_client, monkeypatch):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client

    response = await client.put(
        f"/admin/routing/provider-route-capabilities/{YAML_ROUTE_PATH}",
        json=RUNTIME_CAPABILITIES,
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["capabilities"] == _served(RUNTIME_CAPABILITIES)
    assert body["capabilities_baseline"] == _served(DEFAULT_CAPABILITIES)
    assert body["capabilities_overridden"] is True
    op_store.upsert_route_capability_override.assert_awaited_once_with(
        "minimax-fast", "minimax-fast:featherless-api", RUNTIME_CAPABILITIES, "admin-token"
    )
    # Only the edited route changes; its siblings keep their own values.
    _assert_capabilities_values(
        _route_adapter(route_executor, "minimax-fast:chutes-api"), DEFAULT_CAPABILITIES
    )
    audit = provider_routes.log_admin_action
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["action"] == "routing.provider_routes.capabilities.update"
    assert audit.await_args.kwargs["details"]["old_capabilities"] == DEFAULT_CAPABILITIES
    assert audit.await_args.kwargs["details"]["capabilities"] == RUNTIME_CAPABILITIES

    # The next request through the route is served with the new values.
    adapter = _route_adapter(route_executor, "minimax-fast:featherless-api")
    sent = _capture_upstream_payloads(adapter, monkeypatch)
    await adapter.chat_completion(
        [{"role": "user", "content": "hi"}],
        tools=[
            {
                "type": "function",
                "function": {"name": "read_file", "parameters": {"type": "object"}},
            }
        ],
        max_tokens=32000,
    )
    (payload,) = sent
    assert payload["tools"]
    assert payload["max_tokens"] == 32000

    # The admin declared the override's limits, so a request naming no output
    # limit is sent its own; the sibling, at ModelConfig's defaults, is sent none.
    sibling = _route_adapter(route_executor, "minimax-fast:chutes-api")
    sibling_sent = _capture_upstream_payloads(sibling, monkeypatch)
    for routed in (adapter, sibling):
        await routed.chat_completion([{"role": "user", "content": "hi"}])
    assert adapter.config.token_limits_declared is True
    assert sent[-1]["max_tokens"] == RUNTIME_CAPABILITIES["max_output_length"]
    assert sibling.config.token_limits_declared is False
    assert "max_tokens" not in sibling_sent[-1]


@pytest.mark.asyncio
async def test_delete_route_capabilities_returns_the_route_to_its_baseline(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    path = f"/admin/routing/provider-route-capabilities/{YAML_ROUTE_PATH}"
    await client.put(path, json=RUNTIME_CAPABILITIES, headers=AUTH)

    response = await client.delete(path, headers=AUTH)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["capabilities"] == _served(DEFAULT_CAPABILITIES)
    assert body["capabilities_overridden"] is False
    assert op_store.capability_rows == {}
    adapter = _route_adapter(route_executor, "minimax-fast:featherless-api")
    _assert_capabilities_values(adapter, DEFAULT_CAPABILITIES)
    assert provider_routes._CAPABILITY_BASELINE not in adapter.config.route_metadata
    # Back to ModelConfig's defaults, which nobody declared for the route.
    assert adapter.config.token_limits_declared is False
    assert "capability_baseline_token_limits_declared" not in adapter.config.route_metadata


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "capabilities",
    [
        {**RUNTIME_CAPABILITIES, "context_length": 8192, "max_output_length": 16384},
        {**RUNTIME_CAPABILITIES, "supports_tools": "yes"},
    ],
    ids=["output-over-context", "string-tools"],
)
async def test_put_route_capabilities_rejects_invalid_values(admin_client, capabilities):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client

    response = await client.put(
        f"/admin/routing/provider-route-capabilities/{YAML_ROUTE_PATH}",
        json=capabilities,
        headers=AUTH,
    )

    assert response.status_code == 422
    op_store.upsert_route_capability_override.assert_not_awaited()
    _assert_capabilities_values(
        _route_adapter(route_executor, "minimax-fast:featherless-api"), DEFAULT_CAPABILITIES
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "status"),
    [("no-such-model/no-such-model:x-api", 404), ("minimax-fast/minimax-fast:nope-api", 400)],
)
async def test_put_route_capabilities_rejects_unknown_routes(admin_client, path, status):
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client

    response = await client.put(
        f"/admin/routing/provider-route-capabilities/{path}",
        json=RUNTIME_CAPABILITIES,
        headers=AUTH,
    )

    assert response.status_code == status, response.text
    op_store.upsert_route_capability_override.assert_not_awaited()


@pytest.mark.asyncio
async def test_route_capability_override_survives_a_target_edit_and_its_reset(admin_client):
    """Rebuilding the route (a new target, then back to models.yaml) keeps the override."""
    client, _op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    await client.put(
        f"/admin/routing/provider-route-capabilities/{YAML_ROUTE_PATH}",
        json=NARROW_CAPABILITIES,
        headers=AUTH,
    )

    edited = await client.put(
        f"/admin/routing/provider-routes/{YAML_ROUTE_PATH}",
        json={
            "upstream_provider": "featherless",
            "base_url": "https://api.featherless.ai/v2",
        },
        headers=AUTH,
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["capabilities"] == _served(NARROW_CAPABILITIES)
    _assert_capabilities_values(
        _route_adapter(route_executor, "minimax-fast:featherless-api"), NARROW_CAPABILITIES
    )
    assert _route_adapter(
        route_executor, "minimax-fast:featherless-api"
    ).config.token_limits_declared

    # Changed while the edited target serves: the models.yaml adapter that the
    # reset reinstalls still holds the earlier values until it is reconciled.
    await client.put(
        f"/admin/routing/provider-route-capabilities/{YAML_ROUTE_PATH}",
        json=RUNTIME_CAPABILITIES,
        headers=AUTH,
    )
    reset = await client.delete(f"/admin/routing/provider-routes/{YAML_ROUTE_PATH}", headers=AUTH)
    assert reset.status_code == 200, reset.text
    assert reset.json()["capabilities"] == _served(RUNTIME_CAPABILITIES)
    _assert_capabilities_values(
        _route_adapter(route_executor, "minimax-fast:featherless-api"), RUNTIME_CAPABILITIES
    )

    # Clearing the override after the rebuilds still finds the models.yaml values,
    # which nobody declared.
    cleared = await client.delete(
        f"/admin/routing/provider-route-capabilities/{YAML_ROUTE_PATH}", headers=AUTH
    )
    assert cleared.json()["capabilities"] == _served(DEFAULT_CAPABILITIES)
    adapter = _route_adapter(route_executor, "minimax-fast:featherless-api")
    assert adapter.config.token_limits_declared is False


# -- Saving capabilities with a route's target edit ---------------------------

FEATHERLESS_V2_TARGET = {
    "upstream_provider": "featherless",
    "base_url": "https://api.featherless.ai/v2",
}


def _audited_actions() -> list[str]:
    return [call.kwargs["action"] for call in provider_routes.log_admin_action.await_args_list]


@pytest.mark.asyncio
async def test_config_route_edit_capability_store_failure_saves_nothing(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    await _reconcile_cold_start(client.app.state.services, op_store)
    before_entries = list(route_executor.routes["minimax-fast"].raw_adapters)
    before_bundle = client.app.state.services.live_routing_table.resolve("minimax-fast")
    provider_routes.log_admin_action.reset_mock()
    store = _StagingConfigStore(
        op_store,
        [config_row("MODEL_CATALOG", json.dumps(_minimax_catalog()))],
        staged="upsert_provider_route_config",
        failing="upsert_route_capability_override",
        error=ConnectionError("database down"),
    )
    app_config.attach(store)

    with pytest.raises(ConnectionError, match="database down"):
        await client.put(
            f"/admin/routing/provider-routes/{YAML_ROUTE_PATH}",
            json={**FEATHERLESS_V2_TARGET, "capabilities": RUNTIME_CAPABILITIES},
            headers=AUTH,
        )

    assert store.rolled_back is True
    assert store.committed == []
    assert route_executor.routes["minimax-fast"].raw_adapters == before_entries
    _assert_capabilities_values(_route_adapter(route_executor, FEATHERLESS), DEFAULT_CAPABILITIES)
    resolved = client.app.state.services.live_routing_table.resolve("minimax-fast")
    assert resolved is not None
    assert before_bundle is not None
    assert [ep.adapter for ep in resolved.endpoints] == [
        ep.adapter for ep in before_bundle.endpoints
    ]
    assert _audited_actions() == ["routing.provider_routes.verify"]


@pytest.mark.asyncio
async def test_route_edit_refuses_setting_and_resetting_capabilities_at_once(admin_client):
    client, op_store, _route_executor, _fake_routewise, verify_mock = admin_client

    response = await client.put(
        f"/admin/routing/provider-routes/{YAML_ROUTE_PATH}",
        json={
            **FEATHERLESS_V2_TARGET,
            "capabilities": RUNTIME_CAPABILITIES,
            "reset_capabilities": True,
        },
        headers=AUTH,
    )

    assert response.status_code == 422, response.text
    verify_mock.assert_not_awaited()
    op_store.upsert_provider_route_config.assert_not_awaited()
    assert op_store.capability_rows == {}


@pytest.mark.asyncio
async def test_runtime_route_limit_edit_saves_its_capabilities(admin_client):
    """An edit that rebuilds nothing still serves the new values from the next request."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    _CandidateTable(op_store)
    await _add_minimax_runtime_route(client, op_store)
    before = _live_entry(route_executor, MINIMAX_ROUTE_ID)[1]

    response = await _patch_candidate(
        client, MINIMAX_ROUTE_ID, {"capabilities": NARROW_CAPABILITIES}
    )

    assert response.status_code == 200, response.text
    assert response.json()["capabilities"] == _served(NARROW_CAPABILITIES)
    adapter = _live_entry(route_executor, MINIMAX_ROUTE_ID)[1]
    assert adapter.config.base_url == before.config.base_url
    _assert_capabilities_values(adapter, NARROW_CAPABILITIES)
    # In-flight requests bound to the prior adapter keep their original capabilities.
    _assert_capabilities_values(before, RUNTIME_CAPABILITIES)

    reset = await _patch_candidate(client, MINIMAX_ROUTE_ID, {"reset_capabilities": True})
    assert reset.status_code == 200, reset.text
    assert reset.json()["capabilities"] == _served(RUNTIME_CAPABILITIES)
    assert reset.json()["capabilities_overridden"] is False
    assert op_store.capability_rows == {}


@pytest.mark.asyncio
async def test_runtime_route_edit_failure_restores_target_and_capabilities(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    table = _CandidateTable(op_store)
    await _add_minimax_runtime_route(client, op_store)
    path = f"/admin/routing/provider-route-capabilities/minimax-fast/{MINIMAX_ROUTE_ID}"
    assert (await client.put(path, json=NARROW_CAPABILITIES, headers=AUTH)).status_code == 200
    table.row("minimax-fast", MINIMAX_ROUTE_ID)
    before_entries = list(route_executor.routes["minimax-fast"].raw_adapters)
    provider_routes.log_admin_action.reset_mock()
    _fail_next_publish(client.app.state.services)

    response = await _patch_candidate(
        client,
        MINIMAX_ROUTE_ID,
        {**OPENROUTER_PARASAIL_TARGET, "reset_capabilities": True},
    )
    assert response.status_code == 503
    assert "Configuration was saved" in response.json()["detail"]

    assert route_executor.routes["minimax-fast"].raw_adapters == before_entries
    committed_row = table.row("minimax-fast", MINIMAX_ROUTE_ID)
    assert committed_row["provider"] == "openrouter[parasail]"
    assert ("minimax-fast", MINIMAX_ROUTE_ID) not in op_store.capability_rows
    adapter = _live_entry(route_executor, MINIMAX_ROUTE_ID)[1]
    _assert_capabilities_values(adapter, NARROW_CAPABILITIES)
    assert "minimax-fast" in client.app.state.services.routing_retry_models
    assert _audited_actions() == [
        "routing.provider_routes.verify",
        "routing.provider_routes.candidate.update",
        "routing.provider_routes.capabilities.reset",
    ]

    # Retry converges live target and reset capabilities cleanly.
    await client.app.state.services.routing_reconciler.reconcile_model(
        "minimax-fast", op_store=op_store
    )
    retried = _live_entry(route_executor, MINIMAX_ROUTE_ID)[1]
    assert retried.config.openrouter_pinned_provider == "parasail"
    _assert_capabilities_values(retried, RUNTIME_CAPABILITIES)


@pytest.mark.asyncio
async def test_boot_sync_applies_stored_overrides_and_skips_invalid_rows(admin_client, caplog):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.capability_rows[("minimax-fast", "minimax-fast:featherless-api")] = {
        "model_id": "minimax-fast",
        "route_id": "minimax-fast:featherless-api",
        "capabilities": json.dumps(RUNTIME_CAPABILITIES),
    }
    op_store.capability_rows[("minimax-fast", "minimax-fast:chutes-api")] = {
        "model_id": "minimax-fast",
        "route_id": "minimax-fast:chutes-api",
        "capabilities": json.dumps({**RUNTIME_CAPABILITIES, "input_modalities": ["audio"]}),
    }
    # A row for a model this deployment no longer serves is ignored.
    op_store.capability_rows[("retired-model", "retired-model:x-api")] = {
        "model_id": "retired-model",
        "route_id": "retired-model:x-api",
        "capabilities": json.dumps(RUNTIME_CAPABILITIES),
    }

    with caplog.at_level(logging.WARNING):
        await _reconcile_cold_start(client.app.state.services, op_store)

    _assert_capabilities_values(
        _route_adapter(route_executor, "minimax-fast:featherless-api"), RUNTIME_CAPABILITIES
    )
    _assert_capabilities_values(
        _route_adapter(route_executor, "minimax-fast:chutes-api"), DEFAULT_CAPABILITIES
    )
    assert "Ignoring invalid capability override" in caplog.text


OPENROUTER_ROUTE_PAYLOAD = {
    "route_type": "on_demand",
    "upstream_provider": "openrouter",
    "base_url": "https://openrouter.ai/api/v1",
    "provider_model_id": "minimax/minimax-m2.5",
    "capabilities": NARROW_CAPABILITIES,
}


@pytest.mark.asyncio
async def test_adding_a_route_is_refused_while_its_id_keeps_an_override(admin_client):
    """Added past a row it could not clear, the route would serve with the row's values."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.delete_route_capability_override.side_effect = ConnectionError("database down")

    response = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json=OPENROUTER_ROUTE_PAYLOAD,
        headers=AUTH,
    )

    assert response.status_code == 503, response.text
    assert "the route was not added" in response.text
    op_store.upsert_provider_route_candidate.assert_not_awaited()
    assert len(route_executor.routes["minimax-fast"].raw_adapters) == 3


@pytest.mark.asyncio
async def test_a_route_stays_when_its_override_cannot_be_dropped(admin_client):
    """Both rows go in one transaction: the failed delete leaves the route serving."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    added = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json=OPENROUTER_ROUTE_PAYLOAD,
        headers=AUTH,
    )
    route_id = added.json()["route_id"]
    await client.put(
        f"/admin/routing/provider-route-capabilities/minimax-fast/{route_id}",
        json=RUNTIME_CAPABILITIES,
        headers=AUTH,
    )
    provider_routes.log_admin_action.reset_mock()
    op_store.delete_route_capability_override.side_effect = ConnectionError("database down")

    with pytest.raises(ConnectionError, match="database down"):
        await client.delete(
            f"/admin/routing/provider-route-candidates/minimax-fast/{route_id}", headers=AUTH
        )

    assert route_id in _live_route_ids(route_executor)
    assert ("minimax-fast", route_id) in op_store.capability_rows
    assert _audited_actions() == []


@pytest.mark.asyncio
async def test_creating_a_model_clears_capability_overrides_left_under_its_name(admin_client):
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    op_store.capability_rows[("deepseek-v4-flash", "deepseek-v4-flash:openrouter-api")] = {
        "model_id": "deepseek-v4-flash",
        "route_id": "deepseek-v4-flash:openrouter-api",
        "capabilities": json.dumps(NARROW_CAPABILITIES),
    }

    response = await client.post(
        "/admin/routing/provider-route-models", json=_runtime_model_payload(), headers=AUTH
    )

    assert response.status_code == 200, response.text
    assert op_store.capability_rows == {}
    assert response.json()["capabilities"] == _served(RUNTIME_CAPABILITIES)


def _assert_capabilities_values(adapter, capabilities: dict) -> None:
    assert provider_routes._config_capabilities(adapter.config) == capabilities


# -- Capability overrides across route edits, deletes and states -------------
#
# An override is keyed by route id, which every edit keeps: it follows its route
# the way a weight override follows the route's endpoint.

_RUNTIME_MODEL_FIRST_ROUTE_PARASAIL = {
    "upstream_provider": "openrouter",
    "openrouter_provider": "parasail",
    "base_url": "https://openrouter.ai/api/v1",
    "api_key_id": "db-openrouter",
    "provider_model_id": "deepseek/deepseek-v4-pro",
}


async def _overridable_runtime_route(client, op_store, case: str) -> tuple[str, str, dict, str]:
    """Add a runtime route that declares RUNTIME_CAPABILITIES; return how to retarget it."""
    if case == "added-route":
        await _add_minimax_runtime_route(client, op_store)
        return "minimax-fast", MINIMAX_ROUTE_ID, OPENROUTER_PARASAIL_TARGET, PARASAIL_ENDPOINT_ID
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    created = await client.post(
        "/admin/routing/provider-route-models", json=_runtime_model_payload(), headers=AUTH
    )
    assert created.status_code == 200, created.text
    return (
        "deepseek-v4-flash",
        created.json()["route_id"],
        _RUNTIME_MODEL_FIRST_ROUTE_PARASAIL,
        "deepseek-v4-flash:openrouter[parasail]-api",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["added-route", "model-first-route"])
async def test_runtime_route_edit_keeps_its_capability_override_and_declaration(admin_client, case):
    """A retarget moves the weight override; the capability override stays on the route id."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    table = _CandidateTable(op_store)
    weights = _attach_weight_resolver(client, route_executor, table)
    model_id, route_id, retarget, new_endpoint_id = await _overridable_runtime_route(
        client, op_store, case
    )
    table.weights[(model_id, route_id)] = 3.0
    weights.set_override(model_id, route_id, 3.0)
    path = f"/admin/routing/provider-route-capabilities/{model_id}/{route_id}"
    assert (await client.put(path, json=NARROW_CAPABILITIES, headers=AUTH)).status_code == 200

    edited = await _patch_candidate(client, route_id, retarget, model_id=model_id)

    assert edited.status_code == 200, edited.text
    body = edited.json()
    assert body["endpoint_id"] == new_endpoint_id
    assert body["capabilities"] == _served(NARROW_CAPABILITIES)
    assert body["capabilities_baseline"] == _served(RUNTIME_CAPABILITIES)
    assert body["capabilities_overridden"] is True
    assert table.weights == {(model_id, new_endpoint_id): 3.0}
    assert set(op_store.capability_rows) == {(model_id, route_id)}
    # The row and the rebuilt adapter keep the declaration, never the override.
    assert json.loads(table.row(model_id, route_id)["capabilities"]) == RUNTIME_CAPABILITIES
    adapter = _live_entry(route_executor, route_id, model_id=model_id)[1]
    assert provider_routes._declared_capabilities(adapter) == RUNTIME_CAPABILITIES
    _assert_capabilities_values(adapter, NARROW_CAPABILITIES)

    # Resetting it afterwards returns the moved route to its declaration.
    reset = await client.delete(path, headers=AUTH)
    assert reset.status_code == 200, reset.text
    assert reset.json()["capabilities"] == _served(RUNTIME_CAPABILITIES)
    assert reset.json()["capabilities_overridden"] is False
    adapter = _live_entry(route_executor, route_id, model_id=model_id)[1]
    assert adapter.config.token_limits_declared is True


def _seed_chutes_edit(op_store) -> None:
    """Store an edit moving the CHUTES config route to OpenRouter pinned to Parasail."""
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    override = {
        "model_id": "minimax-fast",
        "route_id": CHUTES,
        "provider": "openrouter[parasail]",
        "openrouter_sort": None,
        "base_url": "https://openrouter.ai/api/v1",
        "api_key_id": "db-openrouter",
        "provider_model_id": "minimax/minimax-m2.5",
        "quota_limit": 5000,
        "concurrency_limit": None,
        "deployment_type": None,
        "updated_at": NOW,
        "updated_by": "seed-admin",
    }
    op_store.list_provider_route_configs_for_model.return_value = [override]
    op_store.list_all_provider_route_configs.return_value = [override]


def _orphan_warnings(caplog) -> list[tuple[str, str]]:
    return [
        (record.model_id, record.route_id)
        for record in caplog.records
        if getattr(record, "event", None) == "route_capability_override_orphaned"
    ]


@pytest.mark.asyncio
async def test_a_deleted_config_route_keeps_its_capability_override_for_its_restore(
    admin_client, caplog
):
    """Restore brings the route back as it was deleted: its edit and its capabilities."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    _RouteStateTable(client, op_store, route_executor)
    _seed_chutes_edit(op_store)
    await _reconcile_cold_start(client.app.state.services, op_store)
    chutes_path = f"/admin/routing/provider-route-capabilities/minimax-fast/{CHUTES}"
    assert (
        await client.put(chutes_path, json=NARROW_CAPABILITIES, headers=AUTH)
    ).status_code == 200

    removed = await _remove(client, CHUTES)

    assert removed.status_code == 200, removed.text
    assert ("minimax-fast", CHUTES) in op_store.capability_rows
    row = {r["route_id"]: r for r in removed.json()["routes"]}[CHUTES]
    assert row["removed"] is True
    # Listed with the values its restore brings back.
    assert row["capabilities"] == _served(NARROW_CAPABILITIES)
    assert row["capabilities_overridden"] is True

    # A sibling's edit re-reads the model's overrides; the deleted route's row is
    # kept for its restore, not reported as naming no route.
    with caplog.at_level(logging.WARNING):
        sibling = await client.put(
            f"/admin/routing/provider-route-capabilities/minimax-fast/{FEATHERLESS}",
            json=RUNTIME_CAPABILITIES,
            headers=AUTH,
        )
        await _reconcile_cold_start(client.app.state.services, op_store)
    assert sibling.status_code == 200, sibling.text
    assert _orphan_warnings(caplog) == []

    # A deleted route is restored, not edited.
    refused = await client.put(chutes_path, json=RUNTIME_CAPABILITIES, headers=AUTH)
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == (
        f"route {CHUTES!r} is deleted from this deployment; restore it first"
    )
    assert json.loads(op_store.capability_rows[("minimax-fast", CHUTES)]["capabilities"]) == (
        NARROW_CAPABILITIES
    )

    restored = await _restore(client, CHUTES)

    assert restored.status_code == 200, restored.text
    row = {r["route_id"]: r for r in restored.json()["routes"]}[CHUTES]
    assert row["override_applied"] is True
    assert row["capabilities"] == _served(NARROW_CAPABILITIES)
    assert row["capabilities_baseline"] == _served(DEFAULT_CAPABILITIES)
    adapter = _route_adapter(route_executor, CHUTES)
    assert adapter.config.openrouter_pinned_provider == "parasail"
    _assert_capabilities_values(adapter, NARROW_CAPABILITIES)
    # Its baseline survived the delete and the edit's re-application.
    cleared = await client.delete(chutes_path, headers=AUTH)
    assert cleared.json()["capabilities"] == _served(DEFAULT_CAPABILITIES)


@pytest.mark.asyncio
async def test_disable_and_enable_keep_a_routes_capability_override(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    _RouteStateTable(client, op_store, route_executor)
    weights = _CandidateTable(op_store)
    resolver = _attach_weight_resolver(client, route_executor, weights)
    path = f"/admin/routing/provider-route-capabilities/minimax-fast/{FEATHERLESS}"
    assert (await client.put(path, json=NARROW_CAPABILITIES, headers=AUTH)).status_code == 200

    disabled = await _set_state(client, FEATHERLESS, True)

    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["capabilities"] == _served(NARROW_CAPABILITIES)
    assert disabled.json()["capabilities_overridden"] is True
    # A disabled route is listed and editable, capabilities included.
    edited = await client.put(path, json=RUNTIME_CAPABILITIES, headers=AUTH)
    assert edited.status_code == 200, edited.text
    assert edited.json()["disabled"] is True
    # Enabling also clears a weight override of 0 left by the old disable.
    resolver.set_override("minimax-fast", FEATHERLESS, 0.0)

    enabled = await _set_state(client, FEATHERLESS, False)

    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["capabilities"] == _served(RUNTIME_CAPABILITIES)
    assert enabled.json()["capabilities_overridden"] is True
    assert set(op_store.capability_rows) == {("minimax-fast", FEATHERLESS)}
    _assert_capabilities_values(_route_adapter(route_executor, FEATHERLESS), RUNTIME_CAPABILITIES)


# -- A deleted route's saved edit and the endpoint its restore needs ----------


def _live_endpoint_ids(route_executor, model_id: str = "minimax-fast") -> list[str]:
    return [
        endpoint_id for _a, _w, endpoint_id in _live_route(route_executor, model_id).raw_adapters
    ]


def _refuse_shared_endpoints(route_executor, model_id: str = "minimax-fast"):
    """Fail a RouteWise refresh, as its candidate build does, when routes share an endpoint."""

    def refresh() -> None:
        endpoint_ids = _live_endpoint_ids(route_executor, model_id)
        if len(set(endpoint_ids)) != len(endpoint_ids):
            raise ValueError(f"duplicate endpoint id in {endpoint_ids}")

    return refresh


@pytest.mark.asyncio
async def test_a_deleted_routes_saved_edit_keeps_its_endpoint_reserved(admin_client):
    """While a route is deleted, no route can take the endpoint its restore serves on."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    _RouteStateTable(client, op_store, route_executor)
    table = _CandidateTable(op_store)
    _seed_chutes_edit(op_store)
    await _reconcile_cold_start(client.app.state.services, op_store)
    assert _live_endpoint_ids(route_executor)[0] == PARASAIL_ENDPOINT_ID
    assert (await _remove(client, CHUTES)).status_code == 200

    added = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "on_demand",
            **OPENROUTER_PARASAIL_TARGET,
            "weight": 1.0,
        },
        headers=AUTH,
    )

    assert added.status_code == 409, added.text
    assert added.json()["detail"] == "provider route already exists"
    assert table.rows == {}
    # Nor can a route already there be moved onto it.
    await _add_minimax_runtime_route(client, op_store)
    moved = await _patch_candidate(client, MINIMAX_ROUTE_ID, OPENROUTER_PARASAIL_TARGET)
    assert moved.status_code == 409, moved.text
    assert moved.json()["detail"] == (
        f"another route of this model already uses endpoint id {PARASAIL_ENDPOINT_ID!r}"
    )

    restored = await _restore(client, CHUTES)

    assert restored.status_code == 200, restored.text
    assert _live_endpoint_ids(route_executor) == [
        PARASAIL_ENDPOINT_ID,
        FEATHERLESS,
        DEEPINFRA,
        MINIMAX_ROUTE_ID,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh_refuses_duplicates", [False, True], ids=["fixed", "routewise"])
async def test_restore_refuses_an_edit_whose_endpoint_another_route_took(
    admin_client, monkeypatch, caplog, refresh_refuses_duplicates
):
    """A route that took the endpoint anyway (another process, an older build) wins at boot,
    and the deleted route's restore is refused instead of sharing the endpoint with it."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    states = _RouteStateTable(client, op_store, route_executor)
    table = _CandidateTable(op_store)
    if refresh_refuses_duplicates:
        orig_attach = RouteWiseRouter.attach_route_table

        def guarded_attach(self, rt, *, model_scope=None):
            if "minimax-fast" in rt.routes:
                eids = [eid for _a, _w, eid in rt.routes["minimax-fast"].raw_adapters]
                if len(set(eids)) != len(eids):
                    raise ValueError(f"duplicate endpoint id in {eids}")
            return orig_attach(self, rt, model_scope=model_scope)

        monkeypatch.setattr(RouteWiseRouter, "attach_route_table", guarded_attach)
    _seed_chutes_edit(op_store)
    await states.set("minimax-fast", CHUTES, disabled=False, removed=True, updated_by="seed")
    await table.upsert(
        "minimax-fast",
        PARASAIL_ENDPOINT_ID,
        "on_demand",
        "openrouter[parasail]",
        None,
        "https://openrouter.ai/api/v1",
        "db-openrouter",
        "minimax/minimax-m2.5",
        None,
        None,
        1.0,
        None,
        RUNTIME_CAPABILITIES,
        "other-admin",
    )
    services = client.app.state.services
    await states.resolver.load_all()

    # Boot reconciliation publishes runtime candidates and removals atomically.
    with caplog.at_level(logging.WARNING):
        await _reconcile_cold_start(services, op_store)
        endpoint_ids = _live_endpoint_ids(route_executor)
        assert len(set(endpoint_ids)) == len(endpoint_ids), endpoint_ids

    assert _live_endpoint_ids(route_executor) == [FEATHERLESS, DEEPINFRA, PARASAIL_ENDPOINT_ID]
    # Kept: the edit is skipped while the endpoint is taken, not discarded.
    op_store.delete_provider_route_config.assert_not_awaited()
    before = list(route_executor.routes["minimax-fast"].raw_adapters)

    restored = await _restore(client, CHUTES)

    assert restored.status_code == 409, restored.text
    assert restored.json()["detail"] == (
        f"route {CHUTES!r} cannot be restored: its saved edit serves endpoint id "
        f"{PARASAIL_ENDPOINT_ID!r}, which route {PARASAIL_ENDPOINT_ID!r} now uses. Delete "
        "that route or move it to another endpoint, then restore this one."
    )
    assert states.rows[("minimax-fast", CHUTES)]["removed"] is True
    assert route_executor.routes["minimax-fast"].raw_adapters == before


@pytest.mark.asyncio
async def test_route_state_endpoints_wait_for_the_states_to_load(admin_client):
    """A write over a snapshot that could not be read would clobber the stored flags."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    states = _RouteStateTable(client, op_store, route_executor)
    op_store.list_all_provider_route_states = AsyncMock(
        side_effect=ConnectionError("database unavailable")
    )
    with pytest.raises(ConnectionError):
        await states.resolver.load_all()

    responses = [
        await _set_state(client, FEATHERLESS, True),
        await _remove(client, FEATHERLESS),
        await _restore(client, FEATHERLESS),
    ]

    assert [response.status_code for response in responses] == [503, 503, 503]
    assert {response.json()["detail"] for response in responses} == {
        "Route states are still loading; try again shortly"
    }
    assert states.rows == {}
    assert FEATHERLESS in _live_route_ids(route_executor)

    op_store.list_all_provider_route_states = AsyncMock(side_effect=states.list_all)
    await states.resolver.load_all()
    assert (await _set_state(client, FEATHERLESS, True)).status_code == 200


# -- A limit-only edit changes the limit, not the route -----------------------


@pytest.mark.asyncio
async def test_a_failed_limit_change_restores_the_limit_and_the_row(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    table = _CandidateTable(op_store)
    await _add_minimax_runtime_route(client, op_store, route_type="quota", quota_limit=100)
    adapter = _live_entry(route_executor, MINIMAX_ROUTE_ID)[1]
    _fail_next_publish(client.app.state.services)

    response = await _patch_candidate(client, MINIMAX_ROUTE_ID, {"quota_limit": 250})
    assert response.status_code == 503
    assert "Configuration was saved" in response.json()["detail"]

    assert _live_entry(route_executor, MINIMAX_ROUTE_ID)[1] is adapter
    assert adapter.config.quota == {"limit": 100}
    assert table.row("minimax-fast", MINIMAX_ROUTE_ID)["quota_limit"] == 250
    assert "minimax-fast" in client.app.state.services.routing_retry_models
    assert "routing.provider_routes.candidate.update" in _audited_actions()

    await client.app.state.services.routing_reconciler.reconcile_model(
        "minimax-fast", op_store=op_store
    )
    assert _live_entry(route_executor, MINIMAX_ROUTE_ID)[1].config.quota == {"limit": 250}


# -- Edits, deletes and restores that interleave ------------------------------


def _hold_verification(verify_mock, route_id: str | None = None):
    """Make the upstream check of ``route_id`` (default: any route) wait for a release."""
    entered, release = asyncio.Event(), asyncio.Event()

    async def verify(candidate):
        if route_id is None or candidate.route_id == route_id:
            entered.set()
            await release.wait()

    verify_mock.side_effect = verify
    return entered, release


@pytest.mark.asyncio
async def test_config_route_edit_rechecks_its_endpoint_after_verification(admin_client):
    """A route added while the edit is verified may take the endpoint it moves to."""
    client, op_store, route_executor, _fake_routewise, verify_mock = admin_client
    _CandidateTable(op_store)
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    entered, release = _hold_verification(verify_mock, FEATHERLESS)
    edit = asyncio.create_task(
        client.put(
            f"/admin/routing/provider-routes/minimax-fast/{FEATHERLESS}",
            json=OPENROUTER_PARASAIL_TARGET,
            headers=AUTH,
        )
    )
    await asyncio.wait_for(entered.wait(), 5)
    added = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "on_demand",
            **OPENROUTER_PARASAIL_TARGET,
            "weight": 1.0,
        },
        headers=AUTH,
    )
    assert added.status_code == 200, added.text
    before = list(route_executor.routes["minimax-fast"].raw_adapters)

    release.set()
    response = await edit

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        f"another route of this model already uses endpoint id {PARASAIL_ENDPOINT_ID!r}"
    )
    op_store.upsert_provider_route_config.assert_not_awaited()
    assert route_executor.routes["minimax-fast"].raw_adapters == before


@pytest.mark.asyncio
async def test_runtime_route_edit_rechecks_its_endpoint_before_saving(admin_client):
    """The same for a runtime route: refused before its row is rewritten."""
    client, op_store, route_executor, _fake_routewise, verify_mock = admin_client
    table = _CandidateTable(op_store)
    await _add_minimax_runtime_route(client, op_store)
    before_row = table.row("minimax-fast", MINIMAX_ROUTE_ID)
    entered, release = _hold_verification(verify_mock, MINIMAX_ROUTE_ID)
    edit = asyncio.create_task(
        _patch_candidate(client, MINIMAX_ROUTE_ID, OPENROUTER_PARASAIL_TARGET)
    )
    await asyncio.wait_for(entered.wait(), 5)
    added = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json={
            "capabilities": RUNTIME_CAPABILITIES,
            "route_type": "on_demand",
            **OPENROUTER_PARASAIL_TARGET,
            "weight": 1.0,
        },
        headers=AUTH,
    )
    assert added.status_code == 200, added.text

    release.set()
    response = await edit

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        f"another route of this model already uses endpoint id {PARASAIL_ENDPOINT_ID!r}"
    )
    op_store.update_provider_route_candidate.assert_not_awaited()
    assert table.row("minimax-fast", MINIMAX_ROUTE_ID) == before_row
    assert _live_entry(route_executor, MINIMAX_ROUTE_ID)[3] == MINIMAX_ROUTE_ID


@pytest.mark.asyncio
@pytest.mark.parametrize("limit_field", ["quota_limit", "concurrency_limit"])
async def test_a_target_edit_verified_across_a_limit_change_does_not_undo_it(
    admin_client, limit_field
):
    """A limit-only edit keeps the adapter, so the edit being verified must notice
    the limit it was built from is gone rather than write it back."""
    client, op_store, route_executor, _fake_routewise, verify_mock = admin_client
    table = _CandidateTable(op_store)
    route_type = "quota" if limit_field == "quota_limit" else "concurrency"
    await _add_minimax_runtime_route(client, op_store, route_type=route_type, **{limit_field: 100})
    entered, release = _hold_verification(verify_mock, MINIMAX_ROUTE_ID)
    moving = asyncio.create_task(
        _patch_candidate(client, MINIMAX_ROUTE_ID, OPENROUTER_PARASAIL_TARGET)
    )
    await asyncio.wait_for(entered.wait(), 5)
    changed = await _patch_candidate(client, MINIMAX_ROUTE_ID, {limit_field: 250})
    assert changed.status_code == 200, changed.text

    release.set()
    moved = await moving

    assert moved.status_code == 409, moved.text
    assert moved.json()["detail"] == "provider route changed during verification"
    row = table.row("minimax-fast", MINIMAX_ROUTE_ID)
    assert (row["provider"], row[limit_field]) == ("minimax", 250)
    _index, adapter, _weight, endpoint_id = _live_entry(route_executor, MINIMAX_ROUTE_ID)
    assert endpoint_id == MINIMAX_ROUTE_ID
    limit_of = (
        provider_routes._quota_limit_for_adapter
        if limit_field == "quota_limit"
        else provider_routes._concurrency_limit_for_adapter
    )
    assert limit_of(adapter) == 250


@pytest.mark.asyncio
async def test_a_failed_restore_leaves_the_route_deleted_in_every_rebuild(
    admin_client, monkeypatch
):
    """Each RouteWise build sees the route and its state agree: restored while it is
    in the table, and never published to the live table when publication fails."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    states = _RouteStateTable(client, op_store, route_executor)
    assert (await _remove(client, FEATHERLESS)).status_code == 200
    seen: list[tuple[bool, bool]] = []
    orig_attach = RouteWiseRouter.attach_route_table

    def observe_attach(self, rt, *, model_scope=None):
        if "minimax-fast" in rt.routes:
            route_ids = [
                provider_routes._route_id_for_entry(a, eid)
                for a, _w, eid in rt.routes["minimax-fast"].raw_adapters
            ]
            removed_flag = rt.route_state_resolver.get("minimax-fast", FEATHERLESS).removed
            seen.append((FEATHERLESS in route_ids, removed_flag))
            if len(seen) == 1:
                raise RuntimeError("rebuild failed")
        return orig_attach(self, rt, model_scope=model_scope)

    monkeypatch.setattr(RouteWiseRouter, "attach_route_table", observe_attach)

    with pytest.raises(RuntimeError, match="rebuild failed"):
        await _restore(client, FEATHERLESS)

    assert seen[0] == (True, False)
    assert all(present != removed for present, removed in seen)
    assert FEATHERLESS not in _live_route_ids(route_executor)
    assert states.rows[("minimax-fast", FEATHERLESS)]["removed"] is True
    assert states.resolver.get("minimax-fast", FEATHERLESS).removed


@pytest.mark.asyncio
async def test_restore_never_serves_the_yaml_target_of_a_route_with_a_saved_edit(
    admin_client, monkeypatch
):
    """The saved edit is built while the route is still out, and the route comes back
    already on it: no request and no RouteWise rebuild sees its models.yaml target."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    _RouteStateTable(client, op_store, route_executor)
    _seed_chutes_edit(op_store)
    await _reconcile_cold_start(client.app.state.services, op_store)
    assert (await _remove(client, CHUTES)).status_code == 200
    selectable_on: list[str] = []

    def record_selectable_targets(rt=route_executor) -> None:
        if _effective_weights(rt).get(CHUTES, 0.0) > 0:
            selectable_on.append(_route_adapter(rt, CHUTES).config.provider)

    orig_attach = RouteWiseRouter.attach_route_table

    def observed_attach(self, rt, *, model_scope=None):
        record_selectable_targets(rt)
        return orig_attach(self, rt, model_scope=model_scope)

    monkeypatch.setattr(RouteWiseRouter, "attach_route_table", observed_attach)

    restored = await _restore(client, CHUTES)

    assert restored.status_code == 200, restored.text
    assert {r["route_id"]: r for r in restored.json()["routes"]}[CHUTES]["override_applied"]
    assert selectable_on and set(selectable_on) == {"openrouter"}
    assert _route_adapter(route_executor, CHUTES).config.openrouter_pinned_provider == "parasail"


@pytest.mark.asyncio
async def test_an_enable_from_a_stale_snapshot_cannot_undo_another_process_delete(admin_client):
    """Both flags are written from this process's snapshot, so the write only lands
    while the stored state is still the one the snapshot shows."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    states = _RouteStateTable(client, op_store, route_executor)
    assert (await _set_state(client, FEATHERLESS, True)).status_code == 200
    # A second gateway process, whose snapshot was read before the delete below.
    other_router = FixedRouter()
    other_router.register_route(
        "minimax-fast", list(route_executor.routes["minimax-fast"].adapters)
    )
    other_states = RouteStateResolver(op_store)
    await other_states.load_all()
    other_router.route_state_resolver = other_states
    from serving.routing_runtime.bundle import LiveRoutingTable
    from serving.routing_runtime.reconciler import RoutingReconciler

    other_table = LiveRoutingTable()
    other_reconciler = RoutingReconciler(
        SimpleNamespace(
            router=other_router,
            route_state_resolver=other_states,
            model_router_registry=client.app.state.services.model_router_registry,
            operational_store=op_store,
        ),
        live_table=other_table,
    )
    assert (await _remove(client, FEATHERLESS)).status_code == 200
    services = client.app.state.services
    services.router = other_router
    services.route_state_resolver = other_states
    services.live_routing_table = other_table
    services.routing_reconciler = other_reconciler

    response = await _set_state(client, FEATHERLESS, False)

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        f"route {FEATHERLESS!r} was changed from another gateway process; reload and try again"
    )
    stored = states.rows[("minimax-fast", FEATHERLESS)]
    assert (stored["disabled"], stored["removed"]) == (True, True)
    assert other_states.get("minimax-fast", FEATHERLESS) == RouteState(disabled=True)
    provider_routes.log_admin_action.assert_awaited()
    assert _audited_actions()[-1] == "routing.provider_routes.remove"


@pytest.mark.asyncio
async def test_a_delete_from_a_stale_snapshot_keeps_another_process_disable(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    states = _RouteStateTable(client, op_store, route_executor)
    # Another gateway process disabled the route; this one has not reloaded yet.
    await states.set("minimax-fast", FEATHERLESS, disabled=True, removed=False, updated_by="b")

    response = await _remove(client, FEATHERLESS)

    assert response.status_code == 409, response.text
    stored = states.rows[("minimax-fast", FEATHERLESS)]
    assert (stored["disabled"], stored["removed"]) == (True, False)
    assert FEATHERLESS in _live_route_ids(route_executor)
    assert not states.resolver.is_excluded("minimax-fast", FEATHERLESS)


@pytest.mark.asyncio
async def test_a_route_marked_deleted_but_still_listed_cannot_be_toggled(admin_client):
    """A removal not yet applied to this table: enabling it would only rewrite the mark."""
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    states = _RouteStateTable(client, op_store, route_executor)
    await states.set("minimax-fast", FEATHERLESS, disabled=True, removed=True, updated_by="b")
    await states.resolver.load_all()
    assert FEATHERLESS in _live_route_ids(route_executor)

    response = await _set_state(client, FEATHERLESS, False)

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        f"route {FEATHERLESS!r} is deleted from this deployment; restore it first"
    )
    stored = states.rows[("minimax-fast", FEATHERLESS)]
    assert (stored["disabled"], stored["removed"]) == (True, True)


# ---------------------------------------------------------------------------
# Batch work: which routes it may use
# ---------------------------------------------------------------------------


class _BatchPolicyTable:
    """Stateful stand-in for ``provider_route_batch_policies`` with a real resolver on top."""

    def __init__(self, client, op_store, route_executor) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        op_store.set_provider_route_batch_policy = AsyncMock(side_effect=self.set)
        op_store.list_all_provider_route_batch_policies = AsyncMock(side_effect=self.list_all)
        self.resolver = BatchRouteResolver(op_store)
        client.app.state.services.batch_route_resolver = self.resolver
        route_executor.batch_route_resolver = self.resolver

    async def set(self, model_id, route_id, *, batch_allowed, updated_by):
        if batch_allowed is None:
            self.rows.pop((model_id, route_id), None)
            return
        self.rows[(model_id, route_id)] = {
            "model_id": model_id,
            "route_id": route_id,
            "batch_allowed": batch_allowed,
            "updated_by": updated_by,
        }

    async def list_all(self):
        return [dict(row) for _key, row in sorted(self.rows.items())]


async def _set_batch(client, route_id: str, batch_allowed, model_id: str = "minimax-fast"):
    return await client.patch(
        f"/admin/routing/provider-route-batch/{model_id}/{route_id}",
        json={"batch_allowed": batch_allowed},
        headers=AUTH,
    )


def _batch_fields(row: dict[str, Any]) -> tuple[Any, Any, Any]:
    return row["batch_allowed"], row["batch_allowed_default"], row["batch_allowed_choice"]


@pytest.mark.asyncio
async def test_a_cloud_route_takes_batch_work_only_once_an_admin_allows_it(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    table = _BatchPolicyTable(client, op_store, route_executor)

    listed = (await client.get("/admin/routing/provider-routes/minimax-fast", headers=AUTH)).json()
    # Every route of this model is a cloud provider: none takes batch work by default.
    assert {_batch_fields(row) for row in listed["routes"]} == {(False, False, None)}

    allowed = await _set_batch(client, CHUTES, True)
    assert allowed.status_code == 200, allowed.text
    assert _batch_fields(allowed.json()) == (True, False, True)
    assert table.rows[("minimax-fast", CHUTES)]["batch_allowed"] is True
    assert table.resolver.choice("minimax-fast", CHUTES) is True
    assert _audited_actions()[-1] == "routing.provider_routes.batch"

    # Clearing the choice hands the route back to its locality.
    cleared = await _set_batch(client, CHUTES, None)
    assert cleared.status_code == 200, cleared.text
    assert _batch_fields(cleared.json()) == (False, False, None)
    assert table.rows == {}

    # A choice is kept per route; a forbidden route reads as such.
    forbidden = await _set_batch(client, FEATHERLESS, False)
    assert _batch_fields(forbidden.json()) == (False, False, False)
    others = (await client.get("/admin/routing/provider-routes/minimax-fast", headers=AUTH)).json()
    by_route = {row["route_id"]: _batch_fields(row) for row in others["routes"]}
    assert by_route[FEATHERLESS] == (False, False, False)
    assert by_route[CHUTES] == (False, False, None)


@pytest.mark.asyncio
async def test_the_batch_endpoint_waits_for_the_choices_to_load(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    table = _BatchPolicyTable(client, op_store, route_executor)
    op_store.list_all_provider_route_batch_policies = AsyncMock(
        side_effect=ConnectionError("database unavailable")
    )
    with pytest.raises(ConnectionError):
        await table.resolver.load_all()

    response = await _set_batch(client, CHUTES, True)

    assert response.status_code == 503
    assert response.json()["detail"] == "Batch route choices are still loading; try again shortly"
    assert table.rows == {}


@pytest.mark.asyncio
async def test_the_batch_endpoint_refuses_a_value_that_is_not_a_choice(admin_client):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    _BatchPolicyTable(client, op_store, route_executor)

    response = await client.patch(
        f"/admin/routing/provider-route-batch/minimax-fast/{CHUTES}",
        json={"batch_allowed": "sometimes"},
        headers=AUTH,
    )

    assert response.status_code == 422


# -- the reasoning-effort map through the capability path ----------------------
#
# The map is part of a route's capability override: set with the other four
# values, cleared by a reset, stored with them and applied to the route that
# serves. It is optional in the override: a row without it -- every row stored
# before it existed -- keeps the route's own map from models.yaml.

EFFORT_ROUTE_ID = "minimax-fast:featherless-api"
EFFORT_CAPABILITIES_PATH = f"/admin/routing/provider-route-capabilities/{YAML_ROUTE_PATH}"
ROUTE_EFFORT_MAP = {"low": "high", "high": "xhigh", "max": "max"}
YAML_EFFORT_MAP = {"high": "high"}


def _with_effort_map(capabilities: dict, effort_map: dict | None = ROUTE_EFFORT_MAP) -> dict:
    return {**capabilities, "reasoning_effort_map": effort_map}


def _stored_form(capabilities: dict) -> dict:
    """``capabilities`` as stored: the effort map as ordered [public, upstream] pairs."""
    effort_map = capabilities.get("reasoning_effort_map")
    if effort_map is None:
        return capabilities
    return {**capabilities, "reasoning_effort_map": [[k, v] for k, v in effort_map.items()]}


def _stored_capabilities(op_store) -> dict | None:
    row = op_store.capability_rows.get(("minimax-fast", EFFORT_ROUTE_ID))
    return None if row is None else json.loads(row["capabilities"])


@pytest.mark.asyncio
async def test_admin_omits_effort_controls_for_completion_only_routes(admin_client):
    client, _, router, _, _ = admin_client
    for adapter, _ in router.routes["minimax-fast"].adapters:
        adapter.config.model_type = "completion"
        adapter.config.reasoning_effort_map = {"high": "high"}
    listing = await client.get("/admin/routing/provider-routes/minimax-fast", headers=AUTH)
    assert listing.status_code == 200, listing.text
    rows = listing.json()["routes"]
    assert rows
    for row in rows:
        assert row["reasoning_effort_mappable"] is False
        assert row.get("reasoning_efforts_published") is None
        assert row.get("model_reasoning_efforts_published") is None
        assert "model_reasoning_coverage" not in row


def test_coverage_uses_deployment_ownership_and_excludes_lab_and_disabled_routes():
    from routing.routers import RouteConfig
    from serving.routing_runtime.reasoning import compile_policy

    def route_entry(eid, deployment, levels, **kwargs):
        config = ModelConfig(
            id="strict",
            name="strict",
            endpoint_id=eid,
            provider="shared",
            base_url="http://localhost:8000/v1",
            deployment_type=deployment,
            strict_reasoning=True,
            reasoning_effort_map={level: level for level in levels},
            **kwargs,
        )
        return OpenAICompatAdapter(config), 1

    route = RouteConfig(
        adapters=[
            route_entry("local", "self_hosted", ["max", "high"]),
            route_entry("cloud", "provider_api", ["none", "high"]),
            route_entry("lab", "self_hosted", ["none"], route_metadata={"lab_machine": "lab"}),
            route_entry("stopped", "provider_api", ["max", "low"]),
        ]
    )
    policy = compile_policy(route, disabled=frozenset({"stopped"}))
    assert provider_routes._reasoning_coverage(route, policy).model_dump() == {
        "default_effort": None,
        "levels": [
            {"effort": "max", "local": 1, "cloud": 0},
            {"effort": "high", "local": 1, "cloud": 1},
            {"effort": "none", "local": 0, "cloud": 1},
        ],
    }


@pytest.mark.asyncio
async def test_capability_edit_cannot_remove_the_last_configured_default(admin_client):
    client, store, router, _, _ = admin_client
    services = client.app.state.services
    model = "minimax-fast"
    for adapter, _ in router.routes[model].adapters:
        cfg = adapter.config
        cfg.strict_reasoning = True
        cfg.default_reasoning_effort = "high"
        level = "high" if cfg.endpoint_id == FEATHERLESS else "low"
        cfg.reasoning_effort_map = {level: level}
    _resync_catalog_seeds(services)
    original = services.live_routing_table.resolve(model)
    assert original.reasoning_policy.endpoints["high"] == {FEATHERLESS}
    response = await client.put(
        EFFORT_CAPABILITIES_PATH,
        json=_with_effort_map(DEFAULT_CAPABILITIES, {"low": "low"}),
        headers=AUTH,
    )
    assert response.status_code == 422, response.text
    assert "default_reasoning_effort" in response.text
    store.upsert_route_capability_override.assert_not_awaited()
    assert services.live_routing_table.resolve(model) is original


@pytest.mark.asyncio
async def test_strict_admin_save_returns_coverage_from_the_new_publication(admin_client):
    client, _, router, _, _ = admin_client
    for adapter, _weight in router.routes["minimax-fast"].adapters:
        adapter.config.strict_reasoning = True
        adapter.config.default_reasoning_effort = "high"
        adapter.config.reasoning_effort_map = {"high": "high"}
    _resync_catalog_seeds(client.app.state.services)
    response = await client.put(
        EFFORT_CAPABILITIES_PATH,
        json=_with_effort_map(DEFAULT_CAPABILITIES, {"none": "none", "high": "high"}),
        headers=AUTH,
    )
    assert response.status_code == 200, response.text
    row = response.json()
    assert row["reasoning_included"] is True
    assert row["model_reasoning_efforts_published"] == ["high", "none"]
    assert row["model_reasoning_coverage"] == {
        "default_effort": "high",
        "levels": [
            {"effort": "high", "local": 0, "cloud": 3},
            {"effort": "none", "local": 0, "cloud": 1},
        ],
    }
    listed = await client.get("/admin/routing/provider-routes/minimax-fast", headers=AUTH)
    for sibling in listed.json()["routes"]:
        assert sibling["model_reasoning_coverage"] == row["model_reasoning_coverage"]


@pytest.mark.asyncio
async def test_each_row_carries_the_levels_the_model_listing_publishes(admin_client):
    """A row also says what /v1/models lists for the whole model: the levels every route takes."""
    client, _op_store, _route_executor, _routewise, _verify = admin_client
    maps = {
        "minimax-fast:chutes-api": {"low": "low", "high": "high", "max": "max"},
        "minimax-fast:featherless-api": ROUTE_EFFORT_MAP,
        "minimax-fast:openrouter[deepinfra]-api": {"max": "max", "high": "high"},
    }
    published = []
    for route_id, effort_map in maps.items():
        response = await client.put(
            f"/admin/routing/provider-route-capabilities/minimax-fast/{route_id}",
            json=_with_effort_map(DEFAULT_CAPABILITIES, effort_map),
            headers=AUTH,
        )
        assert response.status_code == 200, response.text
        published.append(response.json()["model_reasoning_efforts_published"])

    # Unknown while any route has no declaration; then the shared levels, in
    # the order of the model's first route.
    assert published == [None, None, ["high", "max"]]
    adapters = (adapter for adapter, _ in _live_route(client, "minimax-fast").adapters)
    assert model_effort_domain(adapters) == ["high", "max"]
    listed = await client.get("/admin/routing/provider-routes/minimax-fast", headers=AUTH)
    assert {tuple(row["model_reasoning_efforts_published"]) for row in listed.json()["routes"]} == {
        ("high", "max")
    }


@pytest.mark.asyncio
async def test_an_edit_saves_target_and_map_together(admin_client):
    client, op_store, route_executor, _routewise, _verify = admin_client

    response = await client.put(
        f"/admin/routing/provider-routes/{YAML_ROUTE_PATH}",
        json={**FEATHERLESS_V2_TARGET, "capabilities": _with_effort_map(RUNTIME_CAPABILITIES)},
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    rebuilt = _route_adapter(route_executor, EFFORT_ROUTE_ID)
    assert rebuilt.config.base_url == "https://api.featherless.ai/v2"
    assert rebuilt.config.reasoning_effort_map == ROUTE_EFFORT_MAP
    assert response.json()["reasoning_efforts_published"] == ["low", "high", "max"]
    assert _stored_capabilities(op_store) == _stored_form(_with_effort_map(RUNTIME_CAPABILITIES))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "effort_map",
    [{}, {"low": ""}, {"low high": "x"}, ["low"]],
    ids=["empty", "blank", "spaces", "list"],
)
async def test_a_malformed_map_is_refused_and_nothing_changes(admin_client, effort_map):
    client, op_store, route_executor, _routewise, _verify = admin_client

    response = await client.put(
        EFFORT_CAPABILITIES_PATH,
        json=_with_effort_map(DEFAULT_CAPABILITIES, effort_map),
        headers=AUTH,
    )

    assert response.status_code == 422, response.text
    assert _stored_capabilities(op_store) is None
    assert _route_adapter(route_executor, EFFORT_ROUTE_ID).config.reasoning_effort_map == {}


@pytest.mark.asyncio
async def test_a_map_on_a_route_that_sends_no_effort_is_refused(admin_client):
    client, op_store, route_executor, _routewise, _verify = admin_client
    adapter = _route_adapter(route_executor, EFFORT_ROUTE_ID)
    adapter.forwards_reasoning_effort = False  # as a native Anthropic or Gemini route
    _resync_catalog_seeds(client.app.state.services)

    response = await client.put(
        EFFORT_CAPABILITIES_PATH, json=_with_effort_map(DEFAULT_CAPABILITIES), headers=AUTH
    )

    assert response.status_code == 422, response.text
    assert "sends reasoning_effort" in response.text
    assert _stored_capabilities(op_store) is None
    listed = await client.get("/admin/routing/provider-routes/minimax-fast", headers=AUTH)
    row = {r["route_id"]: r for r in listed.json()["routes"]}[EFFORT_ROUTE_ID]
    assert row["reasoning_effort_mappable"] is False
    assert row["reasoning_efforts_published"] is None


@pytest.mark.asyncio
async def test_a_save_the_route_does_not_take_is_not_reported_as_done(admin_client, monkeypatch):
    client, op_store, _route_executor, _routewise, _verify = admin_client
    await _reconcile_cold_start(client.app.state.services, op_store)
    unchanged_bundle = client.app.state.services.live_routing_table.resolve("minimax-fast")

    async def applies_nothing(*_args, **_kwargs):
        return unchanged_bundle

    monkeypatch.setattr(
        client.app.state.services.routing_reconciler,
        "reconcile_model_locked",
        applies_nothing,
    )

    response = await client.put(
        EFFORT_CAPABILITIES_PATH, json=_with_effort_map(DEFAULT_CAPABILITIES), headers=AUTH
    )

    assert response.status_code == 409, response.text
    assert "not serving the saved reasoning-effort map" in response.text


@pytest.mark.asyncio
async def test_a_runtime_route_takes_only_the_map_it_declares(admin_client):
    client, op_store, route_executor, _routewise, _verify = admin_client
    # The model's first route (the template a runtime route is cloned from) has one.
    _route_adapter(route_executor, "minimax-fast:chutes-api").config.reasoning_effort_map = {
        "max": "max"
    }
    _resync_catalog_seeds(client.app.state.services)
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    op_store.list_provider_keys.return_value = [
        ProviderKeyRow(
            id="db-openrouter",
            provider="openrouter",
            key_prefix="openrou...7890",
            label="staging",
            status="active",
            created_at=NOW,
        )
    ]
    base = {
        "route_type": "on_demand",
        "upstream_provider": "openrouter",
        "base_url": "https://openrouter.ai/api/v1",
        "api_key_id": "db-openrouter",
        "provider_model_id": "minimax/minimax-m2.5",
        "weight": 1.0,
    }

    plain = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json={**base, "openrouter_provider": "parasail", "capabilities": RUNTIME_CAPABILITIES},
        headers=AUTH,
    )
    mapped = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json={
            **base,
            "openrouter_provider": "novita",
            "capabilities": _with_effort_map(RUNTIME_CAPABILITIES),
        },
        headers=AUTH,
    )

    assert plain.status_code == 200, plain.text
    assert mapped.status_code == 200, mapped.text
    assert plain.json()["capabilities"]["reasoning_effort_map"] is None
    assert mapped.json()["capabilities"]["reasoning_effort_map"] == ROUTE_EFFORT_MAP
    declared = [call.args[12] for call in op_store.upsert_provider_route_candidate.await_args_list]
    assert declared == [RUNTIME_CAPABILITIES, _stored_form(_with_effort_map(RUNTIME_CAPABILITIES))]


@pytest.mark.asyncio
async def test_a_save_without_a_map_keeps_the_console_map_and_null_returns_to_yaml(admin_client):
    """Absent keeps the route's current effort setting; null follows models.yaml again."""
    client, op_store, route_executor, _routewise, _verify = admin_client
    adapter = _route_adapter(route_executor, EFFORT_ROUTE_ID)
    adapter.config.reasoning_effort_map = dict(YAML_EFFORT_MAP)
    _resync_catalog_seeds(client.app.state.services)
    await client.put(
        EFFORT_CAPABILITIES_PATH, json=_with_effort_map(DEFAULT_CAPABILITIES), headers=AUTH
    )

    four = {**DEFAULT_CAPABILITIES, "max_output_length": 2048}
    kept = await client.put(EFFORT_CAPABILITIES_PATH, json=four, headers=AUTH)

    assert kept.status_code == 200, kept.text
    assert kept.json()["capabilities"]["max_output_length"] == 2048
    assert kept.json()["capabilities"]["reasoning_effort_map"] == ROUTE_EFFORT_MAP
    assert _route_adapter(route_executor, EFFORT_ROUTE_ID).config.reasoning_effort_map == (
        ROUTE_EFFORT_MAP
    )
    assert _stored_capabilities(op_store) == _stored_form(_with_effort_map(four))

    # The same through a route edit's capabilities.
    edited = await client.put(
        f"/admin/routing/provider-routes/{YAML_ROUTE_PATH}",
        json={**FEATHERLESS_V2_TARGET, "capabilities": four},
        headers=AUTH,
    )
    assert edited.status_code == 200, edited.text
    assert _route_adapter(route_executor, EFFORT_ROUTE_ID).config.reasoning_effort_map == (
        ROUTE_EFFORT_MAP
    )

    followed = await client.put(
        EFFORT_CAPABILITIES_PATH, json={**four, "reasoning_effort_map": None}, headers=AUTH
    )
    assert followed.status_code == 200, followed.text
    assert followed.json()["capabilities"]["reasoning_effort_map"] == YAML_EFFORT_MAP
    assert followed.json()["capabilities"]["max_output_length"] == 2048
    assert _route_adapter(route_executor, EFFORT_ROUTE_ID).config.reasoning_effort_map == (
        YAML_EFFORT_MAP
    )
    assert _stored_capabilities(op_store) == four


@pytest.mark.asyncio
async def test_old_runtime_route_inherits_preset_and_admin_can_clear_only_effort(
    admin_client, monkeypatch
):
    from serving.config import reasoning_effort_presets as presets

    client, op_store, _route_executor, _routewise, _verify = admin_client
    monkeypatch.setattr(presets, "_PRESETS", {})
    # This row predates reasoning_effort_map and will not be rewritten.
    row = _stored_runtime_row(FIRST_ROUTE, RUNTIME_CAPABILITIES)
    presets.register_reasoning_effort_preset(
        provider=row["provider"],
        adapter_kind="openrouter",
        provider_model_id=row["provider_model_id"],
        base_url=row["base_url"],
        label="Verified test preset",
        effort_map=ROUTE_EFFORT_MAP,
    )
    restored = await _restore_runtime_rows(admin_client, [row])
    adapter = restored[FIRST_ROUTE[0]]
    assert provider_routes._declared_capabilities(adapter) == RUNTIME_CAPABILITIES

    preview = await client.post(
        "/admin/routing/reasoning-effort-preset",
        json={key: row[key] for key in ("provider", "provider_model_id", "base_url")},
        headers=AUTH,
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["reasoning_effort_map"] == ROUTE_EFFORT_MAP

    path = f"/admin/routing/provider-route-capabilities/{row['model_id']}/{row['route_id']}"
    # An older console can still edit other capabilities with no map.
    four = {**RUNTIME_CAPABILITIES, "max_output_length": 4096}
    inherited = await client.put(path, json=four, headers=AUTH)
    assert inherited.status_code == 200, inherited.text
    assert inherited.json()["reasoning_effort_source"] == "preset"
    assert inherited.json()["reasoning_efforts_published"] == ["low", "high", "max"]
    assert inherited.json()["capabilities"]["reasoning_effort_map"] == ROUTE_EFFORT_MAP

    override = await client.put(path, json=_with_effort_map(four, YAML_EFFORT_MAP), headers=AUTH)
    assert override.status_code == 200, override.text
    assert override.json()["reasoning_effort_source"] == "override"
    assert override.json()["reasoning_efforts_published"] == ["high"]

    inherited = await client.put(path, json=_with_effort_map(four, None), headers=AUTH)
    assert inherited.status_code == 200, inherited.text
    assert inherited.json()["reasoning_effort_source"] == "preset"
    assert inherited.json()["reasoning_efforts_published"] == ["low", "high", "max"]
    assert inherited.json()["capabilities"]["max_output_length"] == 4096
    stored = op_store.capability_rows[(row["model_id"], row["route_id"])]["capabilities"]
    assert json.loads(stored) == four


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "label", "upstream", "pin", "url"),
    [
        ("openai_compat", "analytics-label", "openai_compat", None, "https://effort.example/v1"),
        (
            "openrouter[parasail]",
            "openrouter",
            "openrouter",
            "parasail",
            "https://openrouter.ai/api/v1",
        ),
    ],
)
async def test_effort_preset_matches_catalog_preview_and_credential_edit(
    admin_client, monkeypatch, kind, label, upstream, pin, url
):
    from serving.adapters.reasoning_effort import effort_contract, translate_effort
    from serving.config import reasoning_effort_presets as presets

    client, op_store, route_executor, _routewise, _verify = admin_client
    monkeypatch.setattr(presets, "_PRESETS", {})
    presets.register_reasoning_effort_preset(
        provider=upstream,
        adapter_kind=kind,
        provider_model_id="verified",
        base_url=url,
        label="Verified preset",
        effort_map=ROUTE_EFFORT_MAP,
    )
    register_models_text(
        route_executor,
        f"""
models:
  - id: effort-preview
    route:
      - kind: "{kind}"
        provider: {label}
        base_url: {url}
        provider_model_id: verified
""",
    )
    route = route_executor.routes["effort-preview"]
    adapter, _weight, route_id = route.raw_adapters[0]
    assert translate_effort(effort_contract(adapter.config), "high") == "xhigh"

    target = {
        "provider_model_id": "verified",
        "base_url": url,
        "openrouter_provider": pin,
    }
    preview = await client.post(
        "/admin/routing/reasoning-effort-preset",
        json={**target, "provider": upstream, "base_url": url.removeprefix("https://")},
        headers=AUTH,
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["reasoning_effort_map"] == ROUTE_EFFORT_MAP
    if pin:
        unpinned = await client.post(
            "/admin/routing/reasoning-effort-preset",
            json={**target, "provider": upstream, "openrouter_provider": None},
            headers=AUTH,
        )
        assert unpinned.json() is None

    op_store.get_provider_key_full.return_value = (upstream, "fixture-provider-key")
    edited = await client.put(
        f"/admin/routing/provider-routes/effort-preview/{route_id}",
        json={**target, "upstream_provider": upstream, "api_key_id": "replacement-key"},
        headers=AUTH,
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["reasoning_effort_source"] == "preset"
    assert edited.json()["reasoning_efforts_published"] == ["low", "high", "max"]
    assert translate_effort(effort_contract(route.raw_adapters[0][0].config), "high") == "xhigh"


@pytest.mark.asyncio
async def test_retarget_effort_defaults_follow_the_catalog_identity(admin_client, monkeypatch):
    from serving.adapters.reasoning_effort import effort_contract, translate_effort
    from serving.config import reasoning_effort_presets as presets

    client, _store, route_executor, _routewise, _verify = admin_client
    monkeypatch.setattr(presets, "_PRESETS", {})
    original = _route_adapter(route_executor, EFFORT_ROUTE_ID).config
    original.supported_params = ["reasoning_effort"]
    original.reasoning_efforts = ["medium", "high"]
    for model in (original.provider_model_id, "verified-other-model"):
        presets.register_reasoning_effort_preset(
            provider="featherless",
            adapter_kind="featherless",
            provider_model_id=model,
            base_url=original.base_url,
            label="Verified preset",
            effort_map=ROUTE_EFFORT_MAP,
        )

    async def edit(model):
        response = await client.put(
            f"/admin/routing/provider-routes/{YAML_ROUTE_PATH}",
            json={
                "upstream_provider": "featherless",
                "base_url": original.base_url,
                "provider_model_id": model,
            },
            headers=AUTH,
        )
        assert response.status_code == 200, response.text
        return response.json()

    switched = await edit("verified-other-model")
    assert switched["reasoning_effort_source"] == "preset"
    assert switched["reasoning_efforts_published"] == ["low", "high", "max"]
    assert (
        translate_effort(
            effort_contract(_route_adapter(route_executor, EFFORT_ROUTE_ID).config), "high"
        )
        == "xhigh"
    )

    # A saved admin override still outranks the new upstream's preset.
    override = await client.put(
        EFFORT_CAPABILITIES_PATH,
        json=_with_effort_map(RUNTIME_CAPABILITIES, {"high": "custom"}),
        headers=AUTH,
    )
    assert override.status_code == 200, override.text
    preview = await client.post(
        "/admin/routing/reasoning-effort-preset",
        json={
            "provider": "featherless",
            "base_url": original.base_url,
            "provider_model_id": original.provider_model_id,
            "model_route_path": YAML_ROUTE_PATH,
        },
        headers=AUTH,
    )
    assert preview.status_code == 200, preview.text
    assert preview.json() == {"reasoning_efforts_published": ["medium", "high"]}
    back = await edit(original.provider_model_id)
    assert back["reasoning_effort_source"] == "override"
    assert (
        translate_effort(
            effort_contract(_route_adapter(route_executor, EFFORT_ROUTE_ID).config), "high"
        )
        == "custom"
    )

    cleared = await client.delete(EFFORT_CAPABILITIES_PATH, headers=AUTH)
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["reasoning_efforts_published"] == ["medium", "high"]
    assert (
        translate_effort(
            effort_contract(_route_adapter(route_executor, EFFORT_ROUTE_ID).config), "high"
        )
        == "high"
    )


# --- reading each provider's keys once per listing ---------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["", "/minimax-fast"], ids=["all-models", "one-model"])
@pytest.mark.parametrize("source", ["db", "env"])
async def test_a_listing_reads_the_keys_many_routes_share_once(
    admin_client, monkeypatch, path, source
):
    client, op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    env_key = "openrouter-env-key-1234567890"
    monkeypatch.setattr(dynamic_keys, "env_key_candidates", lambda provider: [env_key])
    monkeypatch.setattr(provider_routes, "_route_provider_options", AsyncMock(return_value=[]))
    key_id = "db-openrouter" if source == "db" else dynamic_keys.env_key_id(env_key)
    op_store.list_provider_keys.return_value = [
        ProviderKeyRow(
            id="db-openrouter",
            provider="openrouter",
            key_prefix="openrou...7890",
            label="staging",
            status="active",
            created_at=NOW,
        )
    ]
    pinned = [
        {
            "model_id": "minimax-fast",
            "route_id": provider_routes._route_id_for_entry(adapter, endpoint_id),
            "provider": "openrouter[parasail]",
            "base_url": adapter.config.base_url,
            "api_key_id": key_id,
            "provider_model_id": "minimax/minimax-m2.5",
            "updated_at": NOW,
            "updated_by": "127.0.0.1",
        }
        for adapter, _weight, endpoint_id in provider_routes._raw_route_entries(
            route_executor.routes["minimax-fast"]
        )
    ]
    assert len(pinned) > 1
    op_store.list_all_provider_route_configs.return_value = pinned
    op_store.list_provider_route_configs_for_model.return_value = pinned
    reads = (
        op_store.list_provider_keys
        if source == "db"
        else op_store.list_disabled_provider_env_key_hashes
    )

    for listings in (1, 2):
        listed = await client.get(f"/admin/routing/provider-routes{path}", headers=AUTH)
        assert listed.status_code == 200, listed.text
        shown = [r["api_key"] for r in listed.json()["routes"] if r["api_key_id"] == key_id]
        assert [key["source"] for key in shown] == [source] * len(pinned)
        # Once a listing, and again for the next one: nothing is kept between them.
        assert reads.await_count == listings


async def test_off_mode_is_preserved_by_an_older_capability_editor(admin_client):
    client, _, route_executor, _, _ = admin_client
    path = f"/admin/routing/provider-route-capabilities/{YAML_ROUTE_PATH}"
    capabilities = {
        **RUNTIME_CAPABILITIES,
        "reasoning_effort_map": {"none": "none", "high": "high"},
        "reasoning_off_mode": "thinking_disabled",
    }
    for edit in (capabilities, RUNTIME_CAPABILITIES):
        response = await client.put(path, json=edit, headers=AUTH)
        assert response.status_code == 200, response.text
        assert response.json()["capabilities"]["reasoning_off_mode"] == "thinking_disabled"
        adapter = _route_adapter(route_executor, "minimax-fast:featherless-api")
        assert adapter.config.reasoning_off_mode == "thinking_disabled"
    response = await client.delete(path, headers=AUTH)
    assert response.status_code == 200, response.text
    assert "reasoning_off_mode" not in response.json()["capabilities"]
    assert (
        _route_adapter(route_executor, "minimax-fast:featherless-api").config.reasoning_off_mode
        == "effort_none"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["disable", "zero", "synced_zero"])
async def test_strict_default_can_go_offline_and_recover(admin_client, operation, monkeypatch):
    from serving.config.weight_overrides import WeightOverrideResolver
    from serving.protocols.reasoning import ReasoningIntent
    from serving.routing_runtime.reasoning import ReasoningRefusal

    client, store, router, _, _ = admin_client
    _RouteStateTable(client, store, router)
    store.log_admin_action = AsyncMock()
    services = client.app.state.services
    services.weight_override_resolver = router.weight_override_resolver = WeightOverrideResolver(
        store
    )
    model = "minimax-fast"
    for adapter, _ in router.routes[model].adapters:
        cfg = adapter.config
        cfg.strict_reasoning = True
        cfg.default_reasoning_effort = "high"
        level = "high" if cfg.endpoint_id == FEATHERLESS else "low"
        cfg.reasoning_effort_map = {level: level}
    _resync_catalog_seeds(services)

    async def change(disabled):
        if operation == "disable":
            return await _set_state(client, FEATHERLESS, disabled)
        return await client.put(
            f"/admin/routing/weights/{model}/{FEATHERLESS}",
            json={"weight": 0 if disabled else 1},
            headers=AUTH,
        )

    table = services.live_routing_table
    original = table.resolve(model)
    # Reconciliation publishes the next bundle before it awaits retirement
    # of the old router. Shared resolvers may still have the old version.
    stopping = []
    stop = original.router.stop

    async def read_during_stop():
        try:
            stopping.append(
                await client.get(f"/admin/routing/provider-routes/{model}", headers=AUTH)
            )
        finally:
            await stop()

    monkeypatch.setattr(original.router, "stop", read_during_stop)
    read_configs = store.list_provider_route_configs_for_model.side_effect

    async def refresh_during_list(*args, **kwargs):
        store.list_provider_route_configs_for_model.side_effect = read_configs
        if operation == "synced_zero":
            # A write from another worker does not update this worker's resolver.
            await store.upsert_weight_override(model, FEATHERLESS, 0.0, "other")
            await services.routing_reconciler.reconcile_model(model, op_store=store)
        else:
            response = await change(True)
            assert response.status_code == 200, response.text
        return await read_configs(*args, **kwargs)

    monkeypatch.setattr(
        store.list_provider_route_configs_for_model, "side_effect", refresh_during_list
    )
    listing = await client.get(f"/admin/routing/provider-routes/{model}", headers=AUTH)
    assert listing.status_code == 200, listing.text
    old = next(row for row in listing.json()["routes"] if row["route_id"] == FEATHERLESS)
    assert old["reasoning_included"] is True
    assert "high" in old["model_reasoning_efforts_published"]
    assert old["disabled"] is False
    assert old["effective_weight"] > 0
    current = table.resolve(model)
    assert current is not original
    assert model not in services.routing_retry_models
    assert current.reasoning_policy.supported_efforts == ("low",)
    listing = await client.get(f"/admin/routing/provider-routes/{model}", headers=AUTH)
    rows = {row["route_id"]: row for row in listing.json()["routes"]}
    [during_stop] = stopping
    assert during_stop.status_code == 200, during_stop.text
    transitioning = {row["route_id"]: row for row in during_stop.json()["routes"]}
    for published in (transitioning, rows):
        target = published[FEATHERLESS]
        assert target["reasoning_included"] is False
        assert target["model_reasoning_efforts_published"] == ["low"]
        assert target["disabled"] is (operation == "disable")
        assert (target["effective_weight"] == 0) is (operation != "disable")
    assert rows[FEATHERLESS]["reasoning_included"] is False
    assert rows[CHUTES]["reasoning_included"] is True
    for row in rows.values():
        assert row["model_reasoning_coverage"] == {
            "default_effort": "high",
            "levels": [{"effort": "low", "local": 0, "cloud": 2}],
        }
    # Rebuilding from the persisted state must also publish the restricted set.
    await services.routing_reconciler.reconcile_model(model, op_store=store)
    current = table.resolve(model)
    policy = current.reasoning_policy
    assert policy.default_effort == "high"
    assert policy.supported_efforts == ("low",)
    for intent in (ReasoningIntent(), ReasoningIntent("effort", "high")):
        with pytest.raises(ReasoningRefusal) as refused:
            policy.scope(policy.resolve(intent), current.route)
        assert refused.value.status == 503
    low = policy.resolve(ReasoningIntent("effort", "low"))
    assert policy.scope(low, current.route) == {CHUTES, DEEPINFRA}
    response = await change(False)
    assert response.status_code == 200, response.text
    restored = table.resolve(model)
    policy = restored.reasoning_policy
    assert "high" in policy.supported_efforts
    assert policy.scope(policy.resolve(ReasoningIntent()), restored.route) == {FEATHERLESS}
    listing = await client.get(f"/admin/routing/provider-routes/{model}", headers=AUTH)
    rows = {row["route_id"]: row for row in listing.json()["routes"]}
    assert rows[FEATHERLESS]["reasoning_included"] is True
    assert {"effort": "high", "local": 0, "cloud": 1} in rows[CHUTES]["model_reasoning_coverage"][
        "levels"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["catalog", "override"])
async def test_strict_off_switch_survives_removing_and_restoring_none(admin_client, source):
    client, store, router, _, _ = admin_client
    mode = "thinking_disabled"
    for adapter, _ in router.routes["minimax-fast"].adapters:
        cfg = adapter.config
        cfg.strict_reasoning = True
        cfg.reasoning_effort_map = {"high": "high"}
        if cfg.endpoint_id == FEATHERLESS and source == "catalog":
            cfg.reasoning_effort_map["none"] = "none"
            cfg.reasoning_off_mode = mode
    services = client.app.state.services
    _resync_catalog_seeds(services)

    async def save(levels, **extra):
        return await client.put(
            EFFORT_CAPABILITIES_PATH,
            json={**DEFAULT_CAPABILITIES, "reasoning_effort_map": levels, **extra},
            headers=AUTH,
        )

    with_off = {"none": "none", "high": "high"}
    without_off = {"high": "high", "max": "max"}
    if source == "override":
        assert (await save(with_off, reasoning_off_mode=mode)).status_code == 200
    # A contradictory explicit edit is still a configuration error.
    assert (await save(without_off, reasoning_off_mode=mode)).status_code == 422
    for levels in (without_off, with_off):
        response = await save(levels)
        assert response.status_code == 200, response.text
        assert response.json()["capabilities"]["reasoning_off_mode"] == mode
        await services.routing_reconciler.reconcile_model("minimax-fast", op_store=store)
        policy = services.live_routing_table.resolve("minimax-fast").reasoning_policy
        assert ("none" in policy.endpoints) == ("none" in levels)
        assert policy.bindings[FEATHERLESS].off_mode == mode


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["list", "list_all", "save"])
async def test_admin_reasoning_rows_hold_one_publication_during_refresh(
    admin_client, monkeypatch, operation
):
    """Re-publish the same endpoint while the response is waiting for storage."""
    client, store, router, _, _ = admin_client
    model = "minimax-fast"
    for adapter, _ in router.routes[model].adapters:
        cfg = adapter.config
        cfg.strict_reasoning = True
        level = "high" if cfg.endpoint_id == FEATHERLESS and operation != "save" else "low"
        cfg.reasoning_effort_map = {level: level}
    _resync_catalog_seeds(client.app.state.services)
    url = "/admin/routing/provider-routes"
    coverage = MagicMock(wraps=provider_routes._reasoning_coverage)
    monkeypatch.setattr(provider_routes, "_reasoning_coverage", coverage)

    async def save(level):
        response = await client.put(
            EFFORT_CAPABILITIES_PATH,
            json=_with_effort_map(DEFAULT_CAPABILITIES, {level: level}),
            headers=AUTH,
        )
        assert response.status_code == 200, response.text
        return response.json()

    async def listing():
        response = await client.get(
            url if operation == "list_all" else f"{url}/{model}", headers=AUTH
        )
        assert response.status_code == 200, response.text
        return [row for row in response.json()["routes"] if row["model_id"] == model]

    owner, name = (
        (store.list_provider_route_configs_for_model, "side_effect")
        if operation == "list"
        else (provider_routes, "_api_key_ref")
    )
    read = getattr(owner, name)
    refreshed = False

    async def refresh_then_read(*args, **kwargs):
        nonlocal refreshed
        if not refreshed:
            refreshed = True
            await save("max")
        return await read(*args, **kwargs)

    monkeypatch.setattr(owner, name, refresh_then_read)
    original = [await save("high")] if operation == "save" else await listing()
    assert refreshed

    def check(rows, level, source):
        target = next(row for row in rows if row["route_id"] == FEATHERLESS)
        assert target["capabilities"]["reasoning_effort_map"] == {level: level}
        assert target["reasoning_effort_source"] == source
        assert target["reasoning_efforts_published"] == [level]
        assert target["reasoning_included"] is True
        for row in rows:
            assert set(row["model_reasoning_efforts_published"]) == {"low", level}
            levels = row["model_reasoning_coverage"]["levels"]
            assert {item["effort"]: item["cloud"] for item in levels} == {"low": 2, level: 1}

    check(original, "high", "override" if operation == "save" else "configured")
    coverage.reset_mock()
    check(await listing(), "max", "override")
    coverage.assert_called_once()


@pytest.mark.asyncio
async def test_admin_injected_route_uses_its_own_state(admin_client, monkeypatch):
    from dataclasses import replace

    from serving.config.weight_overrides import WeightOverrideResolver

    client, store, router, _, _ = admin_client
    services = client.app.state.services
    model = "minimax-fast"
    _resync_catalog_seeds(services)
    published = services.live_routing_table.resolve(model)
    assert published is not None
    # An explicitly supplied route can have the same model and endpoint IDs.
    injected = replace(published.route)
    states = _RouteStateTable(client, store, router)
    states.resolver.set_state(model, FEATHERLESS, RouteState(disabled=True))
    services.weight_override_resolver = WeightOverrideResolver(store)
    services.weight_override_resolver.set_override(model, FEATHERLESS, 3.0)

    # Even while live_routing_table holds a published bundle for the same model,
    # an explicitly supplied distinct route object must not borrow that bundle's state.
    direct = await provider_routes._list_model_routes_response(services, store, model, injected)
    direct_row = next(row for row in direct.routes if row.route_id == FEATHERLESS)
    assert direct_row.disabled is True
    assert direct_row.effective_weight == 3.0

    # Standalone explicit router injection (without LiveRoutingTable) also reads its own state.
    with monkeypatch.context() as mp:
        mp.setitem(router.routes, model, injected)
        mp.setattr(services, "live_routing_table", None)
        mp.setattr(services, "routing_reconciler", None)
        response = await client.get(f"/admin/routing/provider-routes/{model}", headers=AUTH)
    assert response.status_code == 200, response.text
    row = next(row for row in response.json()["routes"] if row["route_id"] == FEATHERLESS)
    assert row["disabled"] is True
    assert row["effective_weight"] == 3.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "operation"),
    [
        ("fixed_to_routewise", "list"),
        ("fixed_to_routewise", "list_all"),
        ("fixed_to_routewise", "save"),
        ("nimbus_fixed_to_routewise", "list"),
        ("nimbus_fixed_to_routewise", "list_all"),
        ("nimbus_fixed_to_routewise", "save"),
    ],
)
async def test_admin_publication_holds_strategy_and_remote_strategy_across_awaits(
    admin_client, monkeypatch, scenario, operation
):
    """Republishing strategy or Nimbus remote_strategy during async reads keeps V1 consistent."""
    from dataclasses import replace

    from serving.routing_runtime.bundle import PublishedModelBundle
    from serving.routing_runtime.snapshot import SnapshotStamp

    client, store, router, _, _ = admin_client
    services = client.app.state.services
    model = "minimax-fast"
    _resync_catalog_seeds(services)
    base_bundle = services.live_routing_table.resolve(model)
    assert base_bundle is not None

    def _publish_version(
        *, strategy: str, nimbus_params: dict[str, Any] | None, revision: int
    ) -> PublishedModelBundle:
        bundle = PublishedModelBundle(
            model_id=model,
            model_type="chat",
            origin="catalog",
            aliases=base_bundle.aliases,
            required_role=base_bundle.required_role,
            strategy=strategy,
            stamp=SnapshotStamp(
                epoch="0123456789abcdef",
                model_revision=revision,
                provider_revision=1,
                routewise_defaults_revision=0,
            ),
            endpoints=base_bundle.endpoints,
            route=base_bundle.route,
            route_table=base_bundle.route_table,
            router=base_bundle.router,
            nimbus_params=nimbus_params,
            capability_overrides=base_bundle.capability_overrides,
            removed_routes=base_bundle.removed_routes,
        )
        services.live_routing_table.publish(bundle, services=services)
        return bundle

    if scenario == "fixed_to_routewise":
        v1_strategy, v1_remote = "fixed", None
        v2_strategy, v2_remote = "routewise", None
        _publish_version(strategy="fixed", nimbus_params=None, revision=10)
    else:
        v1_strategy, v1_remote = "nimbus", "fixed"
        v2_strategy, v2_remote = "nimbus", "routewise"
        _publish_version(
            strategy="nimbus",
            nimbus_params={"cloud_ttft": {"fixed_ms": 100}},
            revision=10,
        )

    configured_before = provider_routes._configured_strategy_for_model(services, model)
    assert configured_before == "routewise"

    switched = False

    def _switch_to_v2() -> None:
        nonlocal switched
        if not switched:
            switched = True
            if scenario == "fixed_to_routewise":
                _publish_version(strategy="routewise", nimbus_params=None, revision=11)
            else:
                _publish_version(
                    strategy="nimbus",
                    nimbus_params={"cloud_ttft": {"fixed_ms": 100}, "routewise": {}},
                    revision=11,
                )

    if operation == "list":
        orig = store.list_provider_route_configs_for_model.side_effect

        async def _switch_during_list(*args, **kwargs):
            _switch_to_v2()
            return await orig(*args, **kwargs)

        monkeypatch.setattr(
            store.list_provider_route_configs_for_model, "side_effect", _switch_during_list
        )
        resp = await client.get(f"/admin/routing/provider-routes/{model}", headers=AUTH)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert switched
        assert body["strategy"] == v1_strategy
        assert body["remote_strategy"] == v1_remote
        assert body["configured_strategy"] == configured_before
        for row in body["routes"]:
            assert row["strategy"] == v1_strategy
            assert row["remote_strategy"] == v1_remote
            assert row["configured_strategy"] == configured_before
    elif operation == "list_all":
        orig_key_ref = provider_routes._api_key_ref

        async def _switch_during_key_ref(*args, **kwargs):
            _switch_to_v2()
            return await orig_key_ref(*args, **kwargs)

        monkeypatch.setattr(provider_routes, "_api_key_ref", _switch_during_key_ref)
        resp = await client.get("/admin/routing/provider-routes", headers=AUTH)
        assert resp.status_code == 200, resp.text
        rows = [row for row in resp.json()["routes"] if row["model_id"] == model]
        assert switched and rows
        for row in rows:
            assert row["strategy"] == v1_strategy
            assert row["remote_strategy"] == v1_remote
            assert row["configured_strategy"] == configured_before
    else:
        # Write return path: switch strategy during post-lock _api_key_ref read.
        from serving.config.batch_routes import BatchRouteResolver

        store.list_all_provider_route_batch_policies = AsyncMock(return_value=[])
        store.set_provider_route_batch_policy = AsyncMock()
        batch_resolver = BatchRouteResolver(store)
        await batch_resolver.load_all()
        router.batch_route_resolver = batch_resolver
        services.batch_route_resolver = batch_resolver
        orig_key_ref = provider_routes._api_key_ref

        async def _switch_during_save_row(*args, **kwargs):
            _switch_to_v2()
            return await orig_key_ref(*args, **kwargs)

        monkeypatch.setattr(provider_routes, "_api_key_ref", _switch_during_save_row)
        resp = await client.patch(
            f"/admin/routing/provider-route-batch/{model}/{FEATHERLESS}",
            json={"batch_allowed": True},
            headers=AUTH,
        )
        assert resp.status_code == 200, resp.text
        row = resp.json()
        assert switched
        assert row["strategy"] == v1_strategy
        assert row["remote_strategy"] == v1_remote
        assert row["configured_strategy"] == configured_before

    # Next read observes V2 consistently in header and all rows while configured_strategy stays unchanged.
    next_resp = await client.get(f"/admin/routing/provider-routes/{model}", headers=AUTH)
    assert next_resp.status_code == 200, next_resp.text
    next_body = next_resp.json()
    assert next_body["strategy"] == v2_strategy
    assert next_body["remote_strategy"] == v2_remote
    assert next_body["configured_strategy"] == configured_before
    for row in next_body["routes"]:
        assert row["strategy"] == v2_strategy
        assert row["remote_strategy"] == v2_remote
        assert row["configured_strategy"] == configured_before

    # Explicitly injected distinct route keeps its own registry strategy (does not borrow V2 bundle).
    if scenario == "fixed_to_routewise" and operation == "list":
        v2_bundle = services.live_routing_table.resolve(model)
        assert v2_bundle is not None
        injected_route = replace(v2_bundle.route)
        monkeypatch.setattr(services.model_router_registry, "get_router_name", lambda _mid: "fixed")
        direct = await provider_routes._list_model_routes_response(
            services, store, model, injected_route
        )
        assert direct.strategy == "fixed"
        assert direct.remote_strategy is None
        for row in direct.routes:
            assert row.strategy == "fixed"
            assert row.remote_strategy is None


@pytest.mark.asyncio
async def test_admin_strategy_update_returns_404_when_runtime_model_deleted_concurrently(
    admin_client,
    monkeypatch,
):
    """Concurrent deletion of a runtime-only model's last candidate during strategy update
    must return 404 Unknown model (not 500) and audit the committed write exactly once,
    while a non-deleted update still returns the reconciled bundle publication without
    re-reading live state.
    """
    client, op_store, _route_table, _, _ = admin_client
    services = client.app.state.services
    op_store.get_provider_key_full.return_value = ("openrouter", "openrouter-db-key-1234567890")
    op_store.list_provider_keys.return_value = [
        ProviderKeyRow(
            id="db-openrouter",
            provider="openrouter",
            key_prefix="openrou...7890",
            label="staging",
            status="active",
            created_at=NOW,
        )
    ]

    # Create a runtime-only model (not in catalog).
    create_resp = await client.post(
        "/admin/routing/provider-route-models",
        json={
            "model_id": "rt-strategy-race",
            "strategy": "fixed",
            "route_type": "on_demand",
            "upstream_provider": "openrouter",
            "openrouter_provider": "parasail",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_id": "db-openrouter",
            "provider_model_id": "deepseek/rt-strategy-race",
            "weight": 1.0,
            "pricing": RUNTIME_PRICING,
            "capabilities": RUNTIME_CAPABILITIES,
        },
        headers=AUTH,
    )
    assert create_resp.status_code == 200, create_resp.text

    audit_calls: list[dict[str, Any]] = []
    orig_audit = provider_routes._audit_committed_action

    async def _recording_audit(*args, **kwargs):
        audit_calls.append(dict(kwargs))
        return await orig_audit(*args, **kwargs)

    monkeypatch.setattr(provider_routes, "_audit_committed_action", _recording_audit)

    # First verify the normal (non-deleted) strategy update uses the returned bundle
    # directly even if live state changes right before returning the response.
    from dataclasses import replace

    from serving.routing_runtime.bundle import PublishedModelBundle

    orig_key_ref = provider_routes._api_key_ref
    switched_live = False

    async def _mutate_live_after_reconcile(*args, **kwargs):
        nonlocal switched_live
        if not switched_live:
            switched_live = True
            current = services.live_routing_table.resolve("rt-strategy-race")
            if current is not None:
                services.live_routing_table.publish(
                    PublishedModelBundle(
                        model_id=current.model_id,
                        model_type=current.model_type,
                        origin=current.origin,
                        aliases=current.aliases,
                        required_role=current.required_role,
                        strategy="routewise",
                        stamp=replace(
                            current.stamp, model_revision=current.stamp.model_revision + 1
                        ),
                        endpoints=current.endpoints,
                        route=current.route,
                        route_table=current.route_table,
                        router=current.router,
                        capability_overrides=current.capability_overrides,
                    ),
                    services=services,
                )
        return await orig_key_ref(*args, **kwargs)

    monkeypatch.setattr(provider_routes, "_api_key_ref", _mutate_live_after_reconcile)
    ok_resp = await client.patch(
        "/admin/routing/provider-route-strategies/rt-strategy-race",
        json={"strategy": "fixed"},
        headers=AUTH,
    )
    assert ok_resp.status_code == 200, ok_resp.text
    assert switched_live
    assert ok_resp.json()["strategy"] == "fixed"
    assert all(row["strategy"] == "fixed" for row in ok_resp.json()["routes"])
    assert len(audit_calls) == 1
    assert audit_calls[0]["action"] == "routing.provider_routes.strategy.update"
    assert audit_calls[0].get("refresh_error") is None

    # Restore key ref reader and simulate another process deleting the runtime model's
    # last candidate while _reload_committed_exclusions yields.
    monkeypatch.setattr(provider_routes, "_api_key_ref", orig_key_ref)
    audit_calls.clear()
    orig_reload = provider_routes._reload_committed_exclusions

    async def _delete_last_candidate_during_reload(*args, **kwargs):
        await orig_reload(*args, **kwargs)
        # Clear runtime candidates for this model so strict reconcile returns None (retired).
        op_store.list_provider_route_candidates_for_model.side_effect = AsyncMock(return_value=[])
        op_store.list_provider_route_candidates_for_model.return_value = []

    monkeypatch.setattr(
        provider_routes,
        "_reload_committed_exclusions",
        _delete_last_candidate_during_reload,
    )

    gone_resp = await client.patch(
        "/admin/routing/provider-route-strategies/rt-strategy-race",
        json={"strategy": "fixed"},
        headers=AUTH,
    )
    assert gone_resp.status_code == 404, gone_resp.text
    assert "Unknown model" in gone_resp.json()["detail"]
    assert len(audit_calls) == 1
    assert audit_calls[0]["action"] == "routing.provider_routes.strategy.update"
    assert audit_calls[0].get("refresh_error") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["PUT", "DELETE"])
async def test_weight_cannot_activate_an_unmapped_strict_route(admin_client, method):
    """A stopped route may lack a map, but cannot become live by changing its weight."""
    from serving.config.weight_overrides import WeightOverrideResolver

    client, store, router, _, _ = admin_client
    store.log_admin_action = AsyncMock()
    services = client.app.state.services
    model = "minimax-fast"
    resolver = WeightOverrideResolver(store)
    services.weight_override_resolver = router.weight_override_resolver = resolver
    resolver.set_override(model, FEATHERLESS, 0.0)
    store.list_weight_overrides_for_model.return_value = [
        {"model_id": model, "endpoint_id": FEATHERLESS, "weight": 0.0}
    ]
    for adapter, _ in router.routes[model].adapters:
        cfg = adapter.config
        cfg.strict_reasoning = True
        cfg.default_reasoning_effort = "high"
        cfg.reasoning_effort_map = {} if cfg.endpoint_id == FEATHERLESS else {"high": "high"}
    _resync_catalog_seeds(services)
    original = services.live_routing_table.resolve(model)
    assert original.reasoning_policy.supported_efforts == ("high",)
    assert FEATHERLESS not in original.reasoning_policy.enabled
    before = await store.list_weight_overrides_for_model(model)
    path = f"/admin/routing/weights/{model}/{FEATHERLESS}"
    if method == "DELETE":
        result = await client.delete(path, headers=AUTH)
    else:
        result = await client.put(path, json={"weight": 1}, headers=AUTH)

    assert result.status_code == 422, result.text
    assert "reasoning_effort_map" in result.text
    store.upsert_weight_override.assert_not_awaited()
    store.delete_weight_override.assert_not_awaited()
    assert await store.list_weight_overrides_for_model(model) == before
    assert resolver.get_snapshot_for_model(model) == {FEATHERLESS: 0.0}
    assert services.live_routing_table.resolve(model) is original
    assert model not in services.routing_retry_models
