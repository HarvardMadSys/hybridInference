"""PR 5a Batch 5a-4 tests: Admin, PricingLookup, Health, SiteConfig, and Console views on LiveRoutingTable."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import Response

from routing.endpoints import LAB_MACHINE_METADATA_KEY
from serving.adapters.base import ModelConfig
from serving.config.batch_routes import BatchRouteResolver
from serving.config.lab_machines import LabMachine, LabMachineResolver, LabMachinesDocument
from serving.config.routewise_model_settings import RouteWiseSettingsResolver
from serving.routing_runtime.seeding import capture_catalog_inputs
from serving.routing_runtime.view import (
    published_provider_status,
    published_route_exclusions,
)
from serving.servers.embedding_fallback import FallbackEmbeddingAdapter
from serving.servers.routers import (
    health as health_router,
    organization as org_router,
    playground as playground_router,
    site_config as site_config_router,
    user_routes,
)
from serving.servers.routers.admin import (
    batch as admin_batch,
    lab_machines as admin_lab_machines,
    model_concurrency as admin_model_concurrency,
    model_visibility as admin_model_visibility,
    offload_routes as admin_offload_routes,
    provider_routes as admin_provider_routes,
    providers as admin_providers,
    routing_weights as admin_routing_weights,
    stats as admin_stats,
    user_tags as admin_user_tags,
    users as admin_users,
)
from serving.servers.routers.completions_cost import PricingLookup
from serving.servers.routers.routing_info import RoutingInfo
from tests.fixtures.routing_runtime import (
    KEY,
    ControlledAdapter,
    bind_versioned_reconciler,
    make_default_world,
)

pytestmark = pytest.mark.unit


def _make_adapter(
    model_id: str,
    route_id: str,
    port: int,
    *,
    model_type: str = "chat",
    provider: str = "openai_compat",
    pricing: dict[str, str] | None = None,
    is_lab: bool = False,
) -> ControlledAdapter:
    meta: dict[str, Any] = {
        "route_id": route_id,
        "upstream_provider": provider,
        "route_provider": provider,
        "key_provider": provider,
        "adapter_kind": "openai_compat",
    }
    if is_lab:
        meta[LAB_MACHINE_METADATA_KEY] = "lab-1"
    cfg = ModelConfig(
        id=model_id,
        name=f"Display {model_id}",
        provider=provider,
        base_url=f"http://127.0.0.1:{port}/v1",
        api_key=KEY,
        model_type=model_type,
        endpoint_id=f"{model_id}:{route_id}",
        pricing=dict(pricing or {"prompt": "1.5", "completion": "4.5"}),
        deployment_type="provider_api",
        route_metadata=meta,
    )
    return ControlledAdapter(cfg)


class _EmptyOpStore:
    async def list_model_concurrency_exemptions(self) -> list[dict[str, Any]]:
        return []

    async def list_model_visibility_overrides(self) -> list[dict[str, Any]]:
        return []

    async def list_all_weight_overrides(self) -> list[dict[str, Any]]:
        return []

    async def list_weight_overrides_for_model(self, _model_id: str) -> list[dict[str, Any]]:
        return []

    async def list_all_provider_route_configs(self) -> list[dict[str, Any]]:
        return []

    async def list_provider_route_configs_for_model(self, _model_id: str) -> list[dict[str, Any]]:
        return []

    async def list_provider_keys(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        return []

    async def list_settings(self) -> list[dict[str, Any]]:
        return []

    async def get_setting(self, _key: str) -> dict[str, Any] | None:
        return None


def _build_admin_and_obs_world():
    services, db, op_store, _ = make_default_world()

    chat_primary = _make_adapter(
        "obs-chat",
        "r-primary",
        13101,
        provider="provider-a",
        pricing={"prompt": "2.0", "completion": "6.0"},
    )
    chat_primary.config.route_metadata["provider_display_name"] = "Primary"
    chat_backup = _make_adapter(
        "obs-chat",
        "r-backup",
        13102,
        provider="provider-b",
        pricing={"prompt": "3.0", "completion": "9.0"},
    )
    lab_ep = _make_adapter(
        "obs-chat",
        "r-lab",
        13103,
        provider="lab-prov",
        pricing={"prompt": "0.1", "completion": "0.2"},
        is_lab=True,
    )
    services.router.register_route(
        "obs-chat",
        [(chat_primary, 1.0), (chat_backup, 1.0), (lab_ep, 1.0)],
        aliases=["obs-chat-alias"],
        required_role="free",
    )

    emb_ep = _make_adapter(
        "obs-embed",
        "emb-r1",
        13104,
        model_type="embedding",
        provider="embed-prov",
        pricing={"prompt": "0.2", "completion": "0"},
    )
    emb_adapter = FallbackEmbeddingAdapter(
        [emb_ep],
        dispatch_gate=services.security_gate,
        model_id="obs-embed",
    )
    services.router.register_embedding_route(
        "obs-embed",
        [(emb_ep, 1.0)],
        aliases=["obs-embed-alias"],
        required_role="free",
    )
    services.embedding_adapters = {
        "obs-embed": emb_adapter,
        "obs-embed-alias": emb_adapter,
    }

    lab_machines = LabMachineResolver(store=None)
    lab_machines.set_document(
        LabMachinesDocument(enabled=True, machines={"lab-1": LabMachine(enabled=True)})
    )
    services.router.batch_route_resolver = BatchRouteResolver(store=None, lab_machines=lab_machines)
    services.batch_route_resolver = services.router.batch_route_resolver

    inputs = capture_catalog_inputs(
        services.router,
        embedding_adapters=services.embedding_adapters,
        model_router_registry=services.model_router_registry,
    )
    reconciler = bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
        catalog_inputs=inputs,
    )
    return services, db, op_store, reconciler


@pytest.mark.asyncio
async def test_pricing_health_site_config_and_console_views_read_live_table_with_cleared_mirrors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PricingLookup, Health, SiteConfig, Org/User/Playground views work when legacy mirrors are cleared."""
    services, db, op_store, reconciler = _build_admin_and_obs_world()
    db.weights[("obs-chat", "obs-chat:r-backup")] = 0.0
    db.bump("obs-chat")
    await reconciler.reconcile_all(op_store=op_store, start_managed=False)

    # Clear legacy mirrors completely and plant a ghost model in router.routes to prove it is ignored.
    services.router.routes.clear()
    services.router.embedding_routes.clear()
    assert services.embedding_adapters is not None
    services.embedding_adapters.clear()
    services.router.register_route(
        "ghost-obs-model",
        [(_make_adapter("ghost-obs-model", "ghost-r", 13199), 1.0)],
        required_role="free",
    )

    # 1. PricingLookup resolves endpoint_id and provider pricing from LiveRoutingTable (not router.routes).
    lookup = PricingLookup(router=services.router, live_table=services.live_routing_table)
    typed_ep = lookup.for_routing(
        RoutingInfo(
            request_id="req-1",
            model="obs-chat-alias",
            provider="provider-a",
            endpoint_id="obs-chat:r-primary",
            base_url="http://127.0.0.1:13101/v1",
        )
    )
    assert typed_ep is not None
    assert typed_ep.prompt_price == pytest.approx(2.0)
    assert typed_ep.completion_price == pytest.approx(6.0)
    assert (
        lookup.for_routing(
            RoutingInfo(
                request_id="req-2",
                model="ghost-obs-model",
                provider="openai_compat",
                endpoint_id="ghost-r",
            )
        )
        is None
    )

    # 2. site_config._deployment_state sees published bundles in LiveRoutingTable (not empty mirrors).
    monkeypatch.setattr(site_config_router, "refresh_setup_state", AsyncMock(return_value=False))
    state = await site_config_router._deployment_state(services.router, services=services)
    assert state["configuration"]["incomplete"] is False

    # 3. Health exclusion/provider-status helpers and /health, /routing ignore ghost mirrors.
    exclusions = published_route_exclusions(services, services.router)
    excluded_eps = {e["endpoint_id"] for e in exclusions}
    assert "obs-chat:r-backup" in excluded_eps
    assert "obs-chat:r-lab" in excluded_eps
    provider_status = published_provider_status(services, services.router)
    assert "obs-chat:r-backup" in provider_status
    assert "obs-chat" in provider_status["obs-chat:r-backup"]["excluded_from_models"]

    health_body = await health_router._health_body(
        Response(), services.router, None, None, services=services
    )
    # obs-chat + obs-chat-alias = 2 published chat entries; ghost-obs-model is ignored.
    assert health_body["routes_configured"] == 2

    routing_resp = await health_router.get_routing(
        router_exec=services.router, services=services, admin=True
    )
    assert set(routing_resp["routes"]) == {"obs-chat", "obs-chat-alias"}

    # 4. Organization, User allowlist, and Playground list_models read LiveRoutingTable.
    user_models = await user_routes.get_user_models(
        current_user={"user_id": "u1", "role": "pro", "is_admin": False},
        services=services,
        router_exec=services.router,
        embedding_adapters={},
        model_visibility_resolver=None,
        op_store=None,
    )
    assert {m.id for m in user_models.data} == {"obs-chat", "obs-embed"}

    canonical_allow = await user_routes._canonical_allowlist(
        ["obs-chat-alias", "obs-embed-alias"],
        current_user={"user_id": "u1", "role": "pro", "is_admin": False},
        router_exec=services.router,
        embedding_adapters={},
        model_visibility_resolver=None,
        op_store=None,
        services=services,
    )
    assert canonical_allow == ["obs-chat", "obs-embed"]

    member_models = await org_router._member_models(
        {"id": "u1", "role": "pro", "preferences": {}},
        router_exec=services.router,
        embedding_adapters={},
        resolver=None,
        services=services,
    )
    assert member_models.available == ["obs-chat", "obs-embed"]

    pg_models = await playground_router.list_models(
        _admin={"user_id": "u1", "role": "admin", "is_admin": True},
        services=services,
        router_exec=services.router,
        model_visibility_resolver=None,
    )
    assert [m["id"] for m in pg_models["models"]] == ["obs-chat"]


@pytest.mark.asyncio
async def test_admin_routers_read_live_table_with_cleared_mirrors() -> None:
    """Admin views (provider_routes, weights, offload, visibility, concurrency, batch, lab, stats, tags, routewise) read LiveRoutingTable."""
    services, _db, op_store, reconciler = _build_admin_and_obs_world()
    await reconciler.reconcile_all(op_store=op_store, start_managed=False)

    # Clear legacy mirrors completely!
    services.router.routes.clear()
    services.router.embedding_routes.clear()
    assert services.embedding_adapters is not None
    services.embedding_adapters.clear()

    empty_store = _EmptyOpStore()

    # 1. Admin /admin/routing (stats.py).
    stats_resp = await admin_stats.admin_get_routing(
        router_exec=services.router, services=services, _admin_id="admin"
    )
    assert set(stats_resp["routes"]) == {"obs-chat", "obs-chat-alias"}

    # 2. Admin /admin/models/concurrency.
    conc_resp = await admin_model_concurrency.list_model_concurrency(
        _admin_id="admin", services=services, op_store=empty_store
    )
    assert [m.model_id for m in conc_resp.models] == ["obs-chat", "obs-embed"]

    # 3. Admin /admin/models/visibility.
    vis_resp = await admin_model_visibility.list_model_visibility(
        _admin_id="admin", services=services, op_store=empty_store
    )
    assert [m.model_id for m in vis_resp.models] == ["obs-chat", "obs-embed"]

    # 4. Admin /admin/routing/weights.
    weights_resp = await admin_routing_weights.list_all_route_weights(
        _admin_id="admin", services=services, op_store=empty_store
    )
    assert {r.model_id for r in weights_resp.routes} == {"obs-chat"}

    # 5. Admin /admin/offload-routes helpers.
    assert admin_offload_routes._canonical_route(services, "obs-chat") is not None
    assert admin_offload_routes._router_blocker(services, "obs-chat") is None

    # 6. Admin /admin/batch/models.
    fake_batch_store = SimpleNamespace(
        list_model_limits=AsyncMock(return_value={}),
        model_stats=AsyncMock(return_value={}),
    )
    batch_limits = await admin_batch.list_batch_model_limits(
        _admin_id="admin", services=services, batch_store=fake_batch_store
    )
    assert [m.model_id for m in batch_limits.models] == ["obs-chat"]

    # 7. Admin lab_machines helpers.
    lab_map = admin_lab_machines._lab_routes(services)
    assert "lab-1" in lab_map and len(lab_map["lab-1"]) == 1
    assert lab_map["lab-1"][0].model_id == "obs-chat"
    origins = admin_lab_machines._key_origins(services, lab_map, KEY)
    assert "lab-1" in origins and ("http", "127.0.0.1", 13103) in origins["lab-1"]

    # 8. Admin user_tags canonicalization.
    assert admin_user_tags._canonical_models(
        ["obs-chat-alias", "obs-embed-alias"],
        services.router,
        {},
        services=services,
    ) == ["obs-chat", "obs-embed"]

    # 9. Admin provider_routes helpers.
    assert admin_provider_routes._model_exists(services, "obs-chat") is True
    assert admin_provider_routes._model_exists(services, "obs-chat-alias") is True
    assert admin_provider_routes._validate_canonical_route(services, "obs-chat") is not None
    mid, rid, _r = admin_provider_routes._split_model_route_path(services, "obs-chat/r-primary")
    assert (mid, rid) == ("obs-chat", "r-primary")

    # 10. RouteWiseSettingsResolver resolves aliases via live_table.
    rw_resolver = RouteWiseSettingsResolver(
        empty_store,
        None,
        services.model_router_registry,
        live_table=services.live_routing_table,
    )
    assert rw_resolver.canonical_model_id("obs-chat-alias") == "obs-chat"


@pytest.mark.asyncio
async def test_admin_provider_lists_follow_published_routes_after_retirement() -> None:
    services, db, store, reconciler = _build_admin_and_obs_world()
    await reconciler.reconcile_all(op_store=store, start_managed=False)
    services.router.routes.clear()
    services.router.register_route(
        "stale", [(_make_adapter("stale", "old", 13199, provider="ghost"), 1.0)]
    )
    db.disabled_providers.add("provider-b")

    async def listed():
        response = await admin_providers.admin_list_routable_providers(
            _admin_id="admin", services=services, op_store=store
        )
        return {p.provider: p for p in response.providers}

    providers = await listed()
    assert set(providers) == {"provider-a", "provider-b", "lab-prov"}
    # The alias must not duplicate the model or the endpoint.
    assert (providers["provider-a"].model_count, providers["provider-a"].endpoint_count) == (1, 1)
    assert providers["provider-a"].display_name == "Primary"
    assert providers["provider-b"].disabled and providers["provider-b"].endpoint_count == 1

    logs = SimpleNamespace(list_user_activity_providers=AsyncMock(return_value=["historical"]))
    filters = await admin_users.list_user_filter_providers(
        _admin_id="admin", services=services, op_store=logs
    )
    assert {p.provider for p in filters.providers if p.routable} == set(providers)
    assert {p.provider for p in filters.providers if p.in_logs} == {"historical"}

    services.live_routing_table.retire("obs-chat")
    services.live_routing_table.retire("obs-embed")
    await services.live_routing_table.await_drain_tasks()
    remaining = await listed()
    assert set(remaining) == {"provider-b"}
    assert remaining["provider-b"].disabled and remaining["provider-b"].model_count == 0
