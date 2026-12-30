"""Resolve RouteWise settings against the active published catalog."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.model_router_registry import ModelRouterRegistry
from routing.routers import FixedRouter
from serving.audit import AuditActor
from serving.config.routewise_model_settings import RouteWiseSettingsResolver
from serving.config.runtime_settings import RuntimeSettings
from serving.routing_runtime.bundle import LiveRoutingTable
from serving.routing_runtime.checkout import checkout_model
from serving.routing_runtime.snapshot import PROVIDERS_SCOPE
from serving.servers.deps import AppServices, get_admin_audit_actor, verify_admin_access
from serving.servers.routers.admin import routewise as admin_routewise
from tests.fixtures.published_model_bundles import build_test_model_bundle, make_test_route_adapter
from tests.fixtures.routing_runtime import (
    KEY,
    ControlledAdapter,
    FakeOperationalStore,
    InMemoryVersionedRoutingDB,
    bind_versioned_reconciler,
    seed_cloud_candidate,
)

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_routewise_settings_canonical_model_id_rejects_embedding_and_retired_registry_fallback() -> (
    None
):
    """With an active ``LiveRoutingTable``, ``RouteWiseSettingsResolver.canonical_model_id``
    must reject embedding models and never fall back to stale ``ModelRouterRegistry`` entries for
    retired aliases or unbundled models.
    """
    db = InMemoryVersionedRoutingDB()
    op_store = FakeOperationalStore(db)
    shared_fixed = FixedRouter()
    registry = ModelRouterRegistry(
        models_config={
            "chat-live": {"router": "routewise", "aliases": ["chat-live-alias"]},
            "chat-gone": {"router": "routewise", "aliases": ["chat-gone-alias"]},
            "registry-only": {"router": "routewise", "aliases": ["registry-only-alias"]},
        },
        shared_fixed_router=shared_fixed,
    )
    live_table = LiveRoutingTable()
    services = AppServices(
        router=shared_fixed,
        model_router_registry=registry,
        live_routing_table=live_table,
    )
    chat_live_ep = make_test_route_adapter("chat-live", "r1", 15321)
    chat_gone_ep = make_test_route_adapter("chat-gone", "r1", 15322)
    embed_ep = make_test_route_adapter("embed-live", "e1", 15323, model_type="embedding")

    live_table.publish(
        build_test_model_bundle(
            services,
            "chat-live",
            [(chat_live_ep, 1.0)],
            aliases=("chat-live-alias",),
            revision=1,
        ),
        services=services,
    )
    live_table.publish(
        build_test_model_bundle(
            services,
            "chat-gone",
            [(chat_gone_ep, 1.0)],
            aliases=("chat-gone-alias",),
            revision=1,
        ),
        services=services,
    )
    live_table.publish(
        build_test_model_bundle(
            services,
            "embed-live",
            [(embed_ep, 1.0)],
            aliases=("embed-live-alias",),
            revision=1,
            model_type="embedding",
            embedding_adapter=embed_ep,
        ),
        services=services,
    )
    live_table.retire("chat-gone", services=services)
    await live_table.await_drain_tasks()

    resolver = RouteWiseSettingsResolver(
        op_store,
        None,
        registry,
        live_table=live_table,
    )

    assert resolver.canonical_model_id("chat-live") == "chat-live"
    assert resolver.canonical_model_id("chat-live-alias") == "chat-live"
    for rejected in (
        "embed-live",
        "embed-live-alias",
        "chat-gone",
        "chat-gone-alias",
        "registry-only",
        "registry-only-alias",
    ):
        with pytest.raises(KeyError):
            resolver.canonical_model_id(rejected)


@pytest.mark.asyncio
async def test_routewise_settings_empty_or_zero_weight_seed_does_not_flip_from_200_to_404_via_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After empty/all-zero-weight catalog seeding through ``RoutingReconciler``,
    Admin GET/PATCH for unserved catalog models and aliases must consistently return 404 both
    before and after an unrelated model is published (never flipping 200 -> 404), while an
    unseeded offline ``AppServices`` / ``ModelRouterRegistry`` remains supported.
    """
    db = InMemoryVersionedRoutingDB()
    op_store = FakeOperationalStore(db)

    async def _set_setting(
        key: str,
        value: str,
        value_type: str = "string",
        updated_by: str | None = None,
    ) -> None:
        del value_type, updated_by
        db.settings[key] = str(value)
        if key.startswith("model_routewise_setting:"):
            db.bump(key.rsplit(":", 1)[-1])

    op_store.set_setting = _set_setting  # type: ignore[attr-defined]
    monkeypatch.setattr(admin_routewise, "log_admin_action", AsyncMock())

    shared_fixed = FixedRouter()
    registry = ModelRouterRegistry(
        models_config={
            "zero-rw": {"router": "routewise", "aliases": ["zero-rw-alias"]},
            "live-other": {"router": "routewise", "aliases": ["live-other-alias"]},
        },
        alias_to_model={
            "zero-rw-alias": "zero-rw",
            "live-other-alias": "live-other",
        },
        shared_fixed_router=shared_fixed,
    )
    services = AppServices(
        router=shared_fixed,
        operational_store=op_store,
        runtime_settings=RuntimeSettings(op_store),
        model_router_registry=registry,
    )
    reconciler = bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
        catalog_inputs=(),
        seed=True,
    )
    assert services.live_routing_table.has_any_bundle() is False
    assert services.live_routing_table.has_published_history is False

    app = FastAPI()
    app.include_router(admin_routewise.router)
    app.state.services = services
    app.dependency_overrides[verify_admin_access] = lambda: "admin-1"
    app.dependency_overrides[get_admin_audit_actor] = lambda: AuditActor.admin(
        "admin-1", "127.0.0.1"
    )

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Before any bundle is published: unserved zero-weight model & alias are already 404.
            for target in ("zero-rw", "zero-rw-alias"):
                get_before = await client.get(
                    "/admin/routewise/model-settings",
                    params={"model_id": target},
                )
                assert get_before.status_code == 404, (target, get_before.text)
                patch_before = await client.patch(
                    "/admin/routewise/model-settings/routewise_budget_alpha",
                    params={"model_id": target},
                    json={"value": 0.42},
                )
                assert patch_before.status_code == 404, (target, patch_before.text)
            assert db.settings == {}

            # Publish an unrelated live RouteWise model: zero-rw stays 404 (no 200 -> 404 flip),
            # while the newly published live model is visible and mutable.
            db.keys["k-cloud"] = ("chutes", KEY, "active", "free")
            db.bump(PROVIDERS_SCOPE)
            seed_cloud_candidate(db, model_id="live-other", route_id="r-other", port=15351)
            db.settings["model_router_strategy:live-other"] = "routewise"
            db.settings["model_required_role:live-other"] = "free"
            db.bump("live-other")
            live_bundle = await reconciler.reconcile_model(
                "live-other", op_store=op_store, start_managed=False
            )
            assert live_bundle is not None and live_bundle.strategy == "routewise"

            for target in ("zero-rw", "zero-rw-alias"):
                get_after = await client.get(
                    "/admin/routewise/model-settings",
                    params={"model_id": target},
                )
                assert get_after.status_code == 404, (target, get_after.text)
                patch_after = await client.patch(
                    "/admin/routewise/model-settings/routewise_budget_alpha",
                    params={"model_id": target},
                    json={"value": 0.42},
                )
                assert patch_after.status_code == 404, (target, patch_after.text)

            get_live = await client.get(
                "/admin/routewise/model-settings",
                params={"model_id": "live-other"},
            )
            assert get_live.status_code == 200
            assert get_live.json()["model_id"] == "live-other"

            patch_live = await client.patch(
                "/admin/routewise/model-settings/routewise_budget_alpha",
                params={"model_id": "live-other"},
                json={"value": 0.42},
            )
            assert patch_live.status_code == 200
            assert patch_live.json()["value"] == pytest.approx(0.42)
            updated_bundle = services.live_routing_table.resolve("live-other")
            assert updated_bundle is not None
            assert updated_bundle.router.config.budget_alpha == pytest.approx(0.42)
    finally:
        await services.live_routing_table.await_drain_tasks()

    # Offline compatibility: an unseeded AppServices / standalone resolver with an explicitly
    # injected ModelRouterRegistry still resolves its configured models and aliases.
    offline_db = InMemoryVersionedRoutingDB()
    offline_op = FakeOperationalStore(offline_db)
    offline_fixed = FixedRouter()
    offline_registry = ModelRouterRegistry(
        models_config={"offline-rw": {"router": "routewise", "aliases": ["offline-rw-alias"]}},
        alias_to_model={"offline-rw-alias": "offline-rw"},
        shared_fixed_router=offline_fixed,
    )
    offline_services = AppServices(
        router=offline_fixed,
        operational_store=offline_op,
        runtime_settings=RuntimeSettings(offline_op),
        model_router_registry=offline_registry,
    )
    assert offline_services.live_routing_table.has_published_history is False
    assert offline_services.live_routing_table.has_any_bundle() is False

    offline_app = FastAPI()
    offline_app.include_router(admin_routewise.router)
    offline_app.state.services = offline_services
    offline_app.dependency_overrides[verify_admin_access] = lambda: "admin-offline"
    offline_app.dependency_overrides[get_admin_audit_actor] = lambda: AuditActor.admin(
        "admin-offline", "127.0.0.1"
    )
    async with AsyncClient(
        transport=ASGITransport(app=offline_app), base_url="http://test"
    ) as offline_client:
        for target in ("offline-rw", "offline-rw-alias"):
            resp = await offline_client.get(
                "/admin/routewise/model-settings",
                params={"model_id": target},
            )
            assert resp.status_code == 200, (target, resp.text)
            assert resp.json()["model_id"] == "offline-rw"

    standalone = RouteWiseSettingsResolver(offline_op, None, offline_registry)
    assert standalone.canonical_model_id("offline-rw-alias") == "offline-rw"


@pytest.mark.asyncio
async def test_empty_seeded_table_reattached_to_new_services_stays_fail_closed_for_settings_and_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reattaching an already empty-seeded ``LiveRoutingTable`` to a fresh ``AppServices``
    (whose default ``RoutingReconciler`` starts with ``seed=False``) must stay active and
    fail closed for both canonical names and aliases across Admin RouteWise settings and
    ``checkout_model``, while genuinely unseeded tables still keep offline compatibility.
    """
    db = InMemoryVersionedRoutingDB()
    store = FakeOperationalStore(db)
    store.set_setting = AsyncMock()  # type: ignore[attr-defined]
    monkeypatch.setattr(admin_routewise, "log_admin_action", AsyncMock())

    fixed = FixedRouter()
    registry = ModelRouterRegistry(
        models_config={"zero-rw": {"router": "routewise", "aliases": ["zero-alias"]}},
        alias_to_model={"zero-alias": "zero-rw"},
        shared_fixed_router=fixed,
    )
    first = AppServices(
        router=fixed,
        operational_store=store,
        runtime_settings=RuntimeSettings(store),
        model_router_registry=registry,
    )
    bind_versioned_reconciler(
        first,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
        catalog_inputs=(),
        seed=True,
    )
    table = first.live_routing_table
    assert table.has_published_history is False
    assert table.has_any_bundle() is False

    # Populate a stale legacy route on ``fixed`` after empty seeding completes so
    # ``checkout_model`` proves the shared activation predicate refuses fallback too.
    stale_ep = make_test_route_adapter("zero-rw", "r-stale", 15358)
    fixed.register_route("zero-rw", [(stale_ep, 1.0)], aliases=["zero-alias"], required_role="free")

    second = AppServices(
        router=fixed,
        operational_store=store,
        runtime_settings=RuntimeSettings(store),
        model_router_registry=registry,
        live_routing_table=table,
    )

    for attached in (first, second):
        app = FastAPI()
        app.include_router(admin_routewise.router)
        app.state.services = attached
        app.dependency_overrides[verify_admin_access] = lambda: "tester"
        app.dependency_overrides[get_admin_audit_actor] = lambda: AuditActor.admin(
            "tester", "127.0.0.1"
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for target in ("zero-rw", "zero-alias"):
                get_resp = await client.get(
                    "/admin/routewise/model-settings",
                    params={"model_id": target},
                )
                assert get_resp.status_code == 404, (
                    attached is first,
                    target,
                    get_resp.status_code,
                )
                patch_resp = await client.patch(
                    "/admin/routewise/model-settings/routewise_budget_alpha",
                    params={"model_id": target},
                    json={"value": 0.42},
                )
                assert patch_resp.status_code == 404, (
                    attached is first,
                    target,
                    patch_resp.status_code,
                )

                with checkout_model(target, router_exec=fixed, app_services=attached) as execution:
                    assert execution.bundle is None, (attached is first, target)
                    assert execution.route is None, (attached is first, target)

    # Unseeded compatibility: a brand-new unseeded AppServices still resolves both settings
    # and legacy checkout for canonical names and aliases.
    unseeded_fixed = FixedRouter()
    unseeded_ep = make_test_route_adapter("zero-rw", "r-offline", 15359)
    unseeded_fixed.register_route(
        "zero-rw", [(unseeded_ep, 1.0)], aliases=["zero-alias"], required_role="free"
    )
    unseeded_registry = ModelRouterRegistry(
        models_config={"zero-rw": {"router": "routewise", "aliases": ["zero-alias"]}},
        alias_to_model={"zero-alias": "zero-rw"},
        shared_fixed_router=unseeded_fixed,
    )
    unseeded_services = AppServices(
        router=unseeded_fixed,
        operational_store=store,
        runtime_settings=RuntimeSettings(store),
        model_router_registry=unseeded_registry,
    )
    unseeded_app = FastAPI()
    unseeded_app.include_router(admin_routewise.router)
    unseeded_app.state.services = unseeded_services
    unseeded_app.dependency_overrides[verify_admin_access] = lambda: "tester-offline"
    async with AsyncClient(
        transport=ASGITransport(app=unseeded_app), base_url="http://test"
    ) as unseeded_client:
        for target in ("zero-rw", "zero-alias"):
            resp = await unseeded_client.get(
                "/admin/routewise/model-settings",
                params={"model_id": target},
            )
            assert resp.status_code == 200, (target, resp.text)
            assert resp.json()["model_id"] == "zero-rw"
            with checkout_model(
                target, router_exec=unseeded_fixed, app_services=unseeded_services
            ) as execution:
                assert execution.bundle is None
                assert execution.route is unseeded_fixed.routes[target]
