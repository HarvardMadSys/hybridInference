"""PR 5a-1 unit tests: startup/initial-load readers, non-resurrection, and dual-read parity."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from routing.config import Deployment, RoutingConfig, RoutingParameter
from routing.manager import RoutingManager
from serving.adapters.base import ModelConfig
from serving.auto_mode import (
    _registered_catalog,
    _registered_catalog_from_snapshot,
    auto_mode_from_document,
    auto_mode_from_readonly_snapshot,
)
from serving.config import app_config
from serving.config.documents import encode
from serving.config.model_visibility import ModelVisibilityResolver
from serving.model_access import ModelAccessDenial, model_access_denial
from serving.pricing_sources.sync import configured_source_models
from serving.routing_runtime.checkout import checkout_embedding_model, checkout_model
from serving.routing_runtime.compiler import _existing_adapters_by_route_and_fp
from serving.routing_runtime.reconciler import RoutingReconciler
from serving.routing_runtime.seeding import capture_catalog_inputs, seed_from_catalog_inputs
from serving.routing_runtime.snapshot import PROVIDERS_SCOPE
from serving.servers import bootstrap
from serving.servers.embedding_fallback import FallbackEmbeddingAdapter
from serving.servers.registry import ModelRegistrationInfo
from serving.servers.routers.admin.provider_routes import retire_models_removed_from_catalog
from tests.fixtures.app_config_store import FakeAppConfigStore, row as config_row
from tests.fixtures.routing_runtime import (
    KEY,
    MODEL_ID,
    PRICING,
    ControlledAdapter,
    FakeConfigStore,
    assert_same_version_dual_read_consistency,
    bind_versioned_reconciler,
    make_catalog_endpoint,
    make_default_world,
    make_runtime_world,
    seed_cloud_candidate,
)

pytestmark = pytest.mark.unit


class _FakeEmbeddingAdapter:
    """Minimal embedding adapter double carrying a ``ModelConfig``."""

    def __init__(self, cfg: ModelConfig) -> None:
        self.config = cfg
        self.aclose_calls = 0

    async def aclose(self) -> None:
        self.aclose_calls += 1


def _embedding_adapter(
    model_id: str,
    endpoint_id: str,
    port: int,
    *,
    pricing_source: dict[str, str] | None = None,
) -> _FakeEmbeddingAdapter:
    return _FakeEmbeddingAdapter(
        ModelConfig(
            id=model_id,
            name=model_id,
            provider="chutes",
            base_url=f"http://127.0.0.1:{port}/v1",
            api_key=KEY,
            model_type="embedding",
            endpoint_id=endpoint_id,
            deployment_type="provider_api",
            pricing=PRICING,
            pricing_source=pricing_source,
        )
    )


def _completion_adapter(model_id: str, endpoint_id: str, port: int) -> ControlledAdapter:
    adapter = ControlledAdapter(
        ModelConfig(
            id=model_id,
            name=model_id,
            provider="vllm",
            base_url=f"http://127.0.0.1:{port}/v1",
            api_key=KEY,
            model_type="completion",
            endpoint_id=endpoint_id,
            deployment_type="self_hosted",
            pricing=PRICING,
        )
    )
    adapter.registered_kind = "vllm"
    return adapter


@pytest.mark.asyncio
async def test_explicit_catalog_inputs_boot_seeding_preserves_boot_permissions_and_dual_read() -> (
    None
):
    """Explicit boot inputs build chat, completion, and embedding boot bundles with parity."""
    services, db, store, _ = make_runtime_world()
    router = services.router
    local = make_catalog_endpoint("local", 9101, model_id=MODEL_ID)
    remote = make_catalog_endpoint("remote", 9102, model_id=MODEL_ID)
    remote.config.pricing_source = {"provider": "deepseek", "model": "deepseek-flash"}
    router.register_route(
        MODEL_ID,
        [(local, 0.4), (remote, 0.6)],
        aliases=["qwen-alias"],
        required_role="free",
    )
    manager = RoutingManager(router)
    manager.load_config(
        RoutingConfig(
            routing_parameter=RoutingParameter(local_fraction=0.0),
            local_deployment=[Deployment(endpoint=local.config.base_url, models=[MODEL_ID])],
            remote_deployment=[Deployment(endpoint=remote.config.base_url, models=[MODEL_ID])],
        )
    )
    assert manager.apply() == 1

    comp_adapter = _completion_adapter("base-complete", "base-complete:local", 9103)
    router.register_route("base-complete", [(comp_adapter, 1.0)], required_role="free")

    emb_a = _embedding_adapter(
        "embed-1",
        "embed-1:a",
        9104,
        pricing_source={"provider": "deepseek", "model": "deepseek-v4-pro"},
    )
    emb_b = _embedding_adapter("embed-1", "embed-1:b", 9105)
    emb_fallback = FallbackEmbeddingAdapter([emb_a, emb_b])
    router.register_embedding_route(
        "embed-1",
        [(emb_a, 1.0), (emb_b, 0.5)],
        aliases=["embed-alias"],
        required_role="free",
    )
    services.embedding_adapters = {"embed-1": emb_fallback, "embed-alias": emb_fallback}

    infos = [
        ModelRegistrationInfo(model_id=MODEL_ID, aliases=["qwen-alias"]),
        ModelRegistrationInfo(model_id="base-complete"),
        ModelRegistrationInfo(model_id="embed-1", aliases=["embed-alias"]),
    ]
    catalog_inputs = capture_catalog_inputs(
        router,
        embedding_adapters=services.embedding_adapters,
        model_router_registry=services.model_router_registry,
        model_infos=infos,
    )
    reconciler = bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
        catalog_inputs=catalog_inputs,
        seed=True,
    )

    snapshot = assert_same_version_dual_read_consistency(services)

    chat_view = snapshot.resolve_chat_or_completion("qwen-alias")
    assert chat_view is not None
    assert chat_view.model_id == MODEL_ID
    assert chat_view.stamp.epoch == "boot"
    assert chat_view.declared_required_role == "free"
    # Boot epoch keeps effective_required_role=None so live visibility overrides still apply.
    assert chat_view.effective_required_role is None
    assert chat_view.enforced_required_role == "free"
    assert [ep.endpoint_id for ep in chat_view.eligible_endpoints] == ["remote"]

    comp_view = snapshot.resolve_chat_or_completion("base-complete")
    assert comp_view is not None
    assert comp_view.model_type == "completion"

    emb_view = snapshot.resolve_embedding("embed-alias")
    assert emb_view is not None
    assert emb_view.model_id == "embed-1"
    assert len(emb_view.embedding_backend_configs) == 2

    # Boot-stage permission handling: DB visibility override tightens free->pro on boot bundle
    # (because effective_required_role stays None on boot), while a local SecurityGate tightening
    # to admin immediately blocks pro as well.
    db.visibility_overrides[MODEL_ID] = "pro"
    vis = ModelVisibilityResolver(store)
    with checkout_model(MODEL_ID, router_exec=router, app_services=services) as execution:
        assert await execution.check_access({"role": "free"}, visibility_resolver=vis) is not None
        assert await execution.check_access({"role": "pro"}, visibility_resolver=vis) is None
    reconciler.security_gate.observe_local_role_tightening(MODEL_ID, "admin")
    tightened_snap = reconciler.readonly_snapshot()
    assert tightened_snap.models[MODEL_ID].enforced_required_role == "admin"
    with checkout_model(MODEL_ID, router_exec=router, app_services=services) as execution:
        assert await execution.check_access({"role": "pro"}, visibility_resolver=vis) is not None
        assert await execution.check_access({"role": "admin"}, visibility_resolver=vis) is None

    # Startup pricing source discovery matches legacy mirror read identically.
    assert configured_source_models(
        None, None, routing_snapshot=snapshot
    ) == configured_source_models(router, services.embedding_adapters)
    assert configured_source_models(None, None, routing_snapshot=snapshot) == {
        "deepseek-flash",
        "deepseek-v4-pro",
    }

    # Baseline views expose immutable metadata without adapters.
    baselines = reconciler.catalog_baseline_views()
    assert set(baselines) == {MODEL_ID, "base-complete", "embed-1"}
    route_base = reconciler.catalog_route_baseline(MODEL_ID, "local")
    assert route_base is not None
    assert route_base.yaml_weight == 0.4
    assert route_base.config.api_key is None


@pytest.mark.asyncio
async def test_lazy_seeding_reads_only_explicit_catalog_inputs_not_mutated_router() -> None:
    """With explicit catalog_inputs and seed=False, rogue entries in router.routes are ignored."""
    services, _db, _store, _ = make_runtime_world()
    router = services.router
    legit = make_catalog_endpoint("legit-ep", 9110, model_id=MODEL_ID)
    router.register_route(MODEL_ID, [(legit, 1.0)], aliases=["legit-alias"])

    catalog_inputs = capture_catalog_inputs(
        router,
        model_router_registry=services.model_router_registry,
    )
    # Clear legitimate route from legacy mirror and inject a rogue model directly into router.
    router.routes.clear()
    rogue = make_catalog_endpoint("rogue-ep", 9111, model_id="rogue-model")
    router.register_route("rogue-model", [(rogue, 1.0)], aliases=["rogue-alias"])

    reconciler = RoutingReconciler(
        services,
        live_table=services.live_routing_table,
        catalog_inputs=catalog_inputs,
        seed=False,
    )
    services.routing_reconciler = reconciler

    # Lazy resolution via alias materializes ONLY the explicit catalog baseline.
    assert reconciler.canonical_model_id("legit-alias") == MODEL_ID
    assert reconciler.live_table.resolve(MODEL_ID) is not None
    assert MODEL_ID in reconciler.catalog_seeds

    # Rogue model present only in legacy router.routes must NOT be seeded lazily or via seed().
    assert reconciler.canonical_model_id("rogue-model") == "rogue-model"
    assert reconciler.canonical_model_id("rogue-alias") == "rogue-alias"
    assert reconciler.live_table.resolve("rogue-model") is None
    assert "rogue-model" not in reconciler.catalog_seeds

    reconciler.seed_from_services()
    assert reconciler.live_table.resolve("rogue-model") is None
    assert "rogue-model" not in reconciler.catalog_seeds


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_inputs", [True, False], ids=["explicit-inputs", "legacy-seed"])
async def test_deleted_catalog_model_cannot_be_resurrected_by_lazy_load_or_reseed(
    explicit_inputs: bool,
) -> None:
    """Deleting the sole catalog model never lets stale router.routes entries resurrect it."""
    services, db, store, rec = make_default_world()
    router = services.router
    ep = make_catalog_endpoint("ep-1", 9120, model_id=MODEL_ID)
    ep.config.pricing_source = {"provider": "deepseek", "model": "deepseek-flash"}
    router.register_route(MODEL_ID, [(ep, 1.0)], aliases=["gone-alias"])

    emb = _embedding_adapter(
        "embed-gone",
        "embed-gone:ep",
        9121,
        pricing_source={"provider": "deepseek", "model": "deepseek-v4-pro"},
    )
    router.register_embedding_route("embed-gone", [(emb, 1.0)], aliases=["embed-gone-alias"])
    services.embedding_adapters = {"embed-gone": emb, "embed-gone-alias": emb}

    if explicit_inputs:
        inputs = capture_catalog_inputs(
            router,
            embedding_adapters=services.embedding_adapters,
            model_router_registry=services.model_router_registry,
        )
        rec = bind_versioned_reconciler(
            services,
            db,
            adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
            catalog_inputs=inputs,
            seed=True,
        )
    else:
        rec.seed_from_services()

    orig_chat_route = router.routes[MODEL_ID]
    orig_emb_route = router.embedding_routes["embed-gone"]

    # Retire BOTH catalog models so _catalog_seeds becomes completely empty.
    await rec.retire_catalog_model_and_cleanup_visibility(MODEL_ID, op_store=store)
    await rec.retire_catalog_model_and_cleanup_visibility("embed-gone", op_store=store)
    await rec.live_table.await_drain_tasks()
    assert dict(rec.catalog_seeds) == {}
    assert rec.live_table.all_bundles() == {}
    assert rec.live_table.is_model_retired(MODEL_ID)
    assert rec.live_table.is_model_retired("embed-gone")

    # Simulate stale legacy mirror tables retaining the old RouteConfig entries.
    router.routes[MODEL_ID] = orig_chat_route
    router.routes["gone-alias"] = orig_chat_route
    router.embedding_routes["embed-gone"] = orig_emb_route
    router.embedding_routes["embed-gone-alias"] = orig_emb_route
    services.embedding_adapters["embed-gone"] = emb

    # Every seeding, lazy lookup, sync, catalog retirement, and startup reader path
    # must refuse to resurrect the deleted models.
    rec.seed_from_services()
    rec.canonical_model_id(MODEL_ID)
    rec.canonical_model_id("gone-alias")
    rec.canonical_model_id("embed-gone")
    rec.canonical_model_id("embed-gone-alias")
    await rec.reconcile_all(op_store=store, start_managed=False)

    cfg_store = FakeAppConfigStore([config_row("MODEL_CATALOG", encode({"models": []}))])
    await app_config.load(cfg_store, bootstrap=False)
    app_config.attach(cfg_store)
    await retire_models_removed_from_catalog(services)

    assert dict(rec.catalog_seeds) == {}
    assert rec.live_table.all_bundles() == {}
    snap = rec.readonly_snapshot()
    assert snap.models == {}
    assert snap.chat_entries() == ()
    assert snap.embedding_entries() == ()
    assert configured_source_models(router, services.embedding_adapters, routing_snapshot=snap) == (
        set()
    )

    auto_doc = {
        "auto": {
            "default_profile": "fast",
            "profiles": {
                "fast": {
                    "candidates": [{"model": MODEL_ID}],
                }
            },
        }
    }
    with patch("serving.servers.bootstrap.get_document", return_value=auto_doc):
        # Snapshot reports MODEL_ID absent, unlike stale router.routes.
        assert (
            bootstrap._load_auto_mode(
                router,
                live_routing_table=rec.live_table,
                routing_reconciler=rec,
            )
            is not None
        )
    # Candidate is NOT present in snapshot catalog (would warn as unknown model).
    assert snap.resolve_chat_or_completion(MODEL_ID) is None

    # Compiler must also refuse to read stale adapters from router.routes for retired models.
    live_by_route, by_fp = _existing_adapters_by_route_and_fp(services, rec.live_table, MODEL_ID)
    assert live_by_route == {}
    assert by_fp == {}

    # A genuine DB runtime model created under the same model_id later publishes cleanly
    # as origin="runtime" without resurrecting the old catalog seed or closed adapter.
    # Clean stale mirror before runtime publish dual-read check.
    router.routes.clear()
    router.embedding_routes.clear()
    services.embedding_adapters.clear()
    seed_cloud_candidate(db, model_id=MODEL_ID, route_id="rt-new", port=9125)
    db.bump(MODEL_ID)
    recreated = await rec.reconcile_model(MODEL_ID, op_store=store, start_managed=False)
    assert recreated is not None
    assert recreated.origin == "runtime"
    assert MODEL_ID not in rec.catalog_seeds
    assert all(ep_item.adapter is not ep for ep_item in recreated.endpoints)
    assert_same_version_dual_read_consistency(services)


@pytest.mark.asyncio
async def test_deleted_runtime_model_cannot_be_resurrected_from_legacy_router() -> None:
    """Retiring a runtime model prevents re-seeding or adapter fallback from router.routes."""
    services, db, store, rec = make_default_world()
    seed_cloud_candidate(db, model_id=MODEL_ID, route_id="rt-1", port=9130)
    db.bump(MODEL_ID)

    bundle = await rec.reconcile_model(MODEL_ID, op_store=store, start_managed=False)
    assert bundle is not None
    assert bundle.origin == "runtime"
    stale_route = bundle.route
    assert MODEL_ID not in services.router.routes
    assert_same_version_dual_read_consistency(services)

    # Delete runtime candidate in DB -> retire.
    db.candidates.clear()
    db.bump(MODEL_ID)
    assert await rec.reconcile_model(MODEL_ID, op_store=store, start_managed=False) is None
    await rec.live_table.await_drain_tasks()
    assert rec.live_table.is_model_retired(MODEL_ID)

    # Re-inject stale RouteConfig in legacy router.routes.
    services.router.routes[MODEL_ID] = stale_route
    rec.seed_from_services()
    rec.canonical_model_id(MODEL_ID)
    assert rec.live_table.resolve(MODEL_ID) is None
    assert MODEL_ID not in rec.catalog_seeds
    live_by_route, by_fp = _existing_adapters_by_route_and_fp(services, rec.live_table, MODEL_ID)
    assert live_by_route == {}
    assert by_fp == {}


def test_bootstrap_collect_routewise_skips_cold_start_retired_catalog_model() -> None:
    """Post-reconcile RouteWise collection never resurrects a catalog model retired at boot."""
    services, _db, _store, rec = make_runtime_world()
    ep = make_catalog_endpoint("rw-ep", 9140, model_id=MODEL_ID)
    services.router.register_route(MODEL_ID, [(ep, 1.0)], aliases=["rw-alias"])

    mock_rw = MagicMock()
    mock_rw.config = SimpleNamespace(envelope_bootstrap_donor_models=[])
    registry = MagicMock()
    registry.get_router_name.return_value = "routewise"
    registry.get_router = MagicMock(return_value=mock_rw)
    registry.configured_model_ids.return_value = [MODEL_ID]
    registry.registered_models.return_value = {MODEL_ID: "RouteWiseRouter"}

    inputs = capture_catalog_inputs(services.router)
    rec = RoutingReconciler(
        services,
        live_table=services.live_routing_table,
        catalog_inputs=inputs,
        seed=True,
    )
    # Simulate cold-start reconcile retiring MODEL_ID (e.g. all routes removed in DB).
    rec.live_table.retire(MODEL_ID, services=services)
    assert rec.live_table.is_model_retired(MODEL_ID)

    managed: list[Any] = []
    infos = [ModelRegistrationInfo(model_id=MODEL_ID, aliases=["rw-alias"], router="routewise")]
    routers, model_ids_by_router, donors = bootstrap._collect_routewise_from_published(
        rec.live_table,
        registry,
        infos,
        managed,
    )
    assert routers == []
    assert model_ids_by_router == {}
    assert donors == {}
    assert managed == []
    registry.get_router.assert_not_called()


@pytest.mark.asyncio
async def test_removed_routes_metadata_persists_without_mirror_attr_and_dual_read_holds_across_versions() -> (
    None
):
    """Same-version dual-read parity holds across boot, overrides, removals, restores, and switches."""
    services, db, store, rec = make_default_world()
    router = services.router
    ep_a = make_catalog_endpoint("ep-a", 9150, model_id=MODEL_ID)
    ep_b = make_catalog_endpoint("ep-b", 9151, model_id=MODEL_ID)
    ep_a.config.pricing_source = {"provider": "deepseek", "model": "deepseek-flash"}
    router.register_route(MODEL_ID, [(ep_a, 1.0), (ep_b, 1.0)], aliases=["alias-a"])

    emb_a = _embedding_adapter("embed-dual", "embed-dual:a", 9152)
    emb_b = _embedding_adapter("embed-dual", "embed-dual:b", 9153)
    emb_fb = FallbackEmbeddingAdapter([emb_a, emb_b])
    router.register_embedding_route(
        "embed-dual", [(emb_a, 1.0), (emb_b, 1.0)], aliases=["embed-dual-alias"]
    )
    services.embedding_adapters = {"embed-dual": emb_fb, "embed-dual-alias": emb_fb}

    inputs = capture_catalog_inputs(
        router,
        embedding_adapters=services.embedding_adapters,
        model_router_registry=services.model_router_registry,
    )
    rec = bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
        catalog_inputs=inputs,
        seed=True,
    )

    # Version 1: boot seed
    snap_boot = assert_same_version_dual_read_consistency(services)
    assert snap_boot.models[MODEL_ID].stamp.epoch == "boot"

    # Version 2: DB reconcile with capability override, weight override, and catalog route removal.
    db.capabilities[(MODEL_ID, "ep-a")] = {
        "model_id": MODEL_ID,
        "route_id": "ep-a",
        "context_length": 65536,
        "max_output_length": 8192,
        "input_modalities": ["text"],
        "supports_tools": True,
    }
    db.weights[(MODEL_ID, "ep-a")] = 0.25
    db.route_states[(MODEL_ID, "ep-b")] = (False, True)
    db.bump(MODEL_ID)
    b2 = await rec.reconcile_model(MODEL_ID, op_store=store, start_managed=False)
    assert b2 is not None
    assert "ep-b" in b2.removed_routes
    assert b2.removed_routes["ep-b"].endpoint_id == "ep-b"
    assert not hasattr(b2.removed_routes["ep-b"], "adapter")
    snap_v2 = assert_same_version_dual_read_consistency(services)
    assert "ep-b" in snap_v2.models[MODEL_ID].removed_routes
    assert "ep-a" in snap_v2.models[MODEL_ID].capability_overrides

    # Verify no private mirror route attribute is attached; compiler relies strictly
    # on explicit bundle.removed_routes.
    assert not hasattr(b2.route, "_provider_route_removed_entries")

    # Version 3: Add runtime candidate & switch strategy fixed -> routewise while ep-b stays removed.
    seed_cloud_candidate(db, model_id=MODEL_ID, route_id="rt-extra", port=9155)
    db.settings[f"model_router_strategy:{MODEL_ID}"] = "routewise"
    db.bump(MODEL_ID)
    b3 = await rec.reconcile_model(MODEL_ID, op_store=store, start_managed=False)
    assert b3 is not None
    assert b3.strategy == "routewise"
    assert "ep-b" in b3.removed_routes
    snap_v3 = assert_same_version_dual_read_consistency(services)
    assert snap_v3.models[MODEL_ID].strategy == "routewise"
    assert "ep-b" in snap_v3.models[MODEL_ID].removed_routes
    assert {ep.endpoint_id for ep in snap_v3.models[MODEL_ID].active_endpoints} == {
        "ep-a",
        "rt-extra",
    }

    # Version 4: Restore ep-b -> removed_routes clears ep-b; also add a pure runtime model.
    del db.route_states[(MODEL_ID, "ep-b")]
    db.bump(MODEL_ID)
    b4 = await rec.reconcile_model(MODEL_ID, op_store=store, start_managed=False)
    assert b4 is not None
    assert "ep-b" not in b4.removed_routes

    runtime_id = "runtime-only-dual"
    db.settings[f"model_router_strategy:{runtime_id}"] = "fixed"
    db.settings[f"model_required_role:{runtime_id}"] = "pro"
    seed_cloud_candidate(db, model_id=runtime_id, route_id="rt-solo", port=9156)
    db.bump(runtime_id)
    b_rt = await rec.reconcile_model(runtime_id, op_store=store, start_managed=False)
    assert b_rt is not None and b_rt.origin == "runtime"

    # Reconcile embedding model too.
    db.bump("embed-dual")
    b_emb = await rec.reconcile_model("embed-dual", op_store=store, start_managed=False)
    assert b_emb is not None and b_emb.model_type == "embedding"

    snap_v4 = assert_same_version_dual_read_consistency(services)

    # Consumer parity: AutoMode and PricingSyncService produce identical results
    # whether fed ReadOnlyRoutingSnapshot or a standalone reference route map
    # built from the exact same published bundles.
    auto_doc = {
        "auto": {
            "default_profile": "balanced",
            "profiles": {
                "balanced": {
                    "candidates": [
                        {"model": "alias-a"},
                        {"model": runtime_id},
                    ]
                }
            },
        }
    }
    ref_routes: dict[str, Any] = {}
    for published_bundle in rec.live_table.all_bundles().values():
        if published_bundle.model_type == "embedding":
            continue
        ref_routes[published_bundle.model_id] = published_bundle.route
        for alias in published_bundle.aliases:
            ref_routes[alias] = published_bundle.route
    assert _registered_catalog_from_snapshot(snap_v4) == _registered_catalog(ref_routes)
    am_snapshot = auto_mode_from_readonly_snapshot(auto_doc, snap_v4)
    am_legacy = auto_mode_from_document(auto_doc, ref_routes)
    assert am_snapshot is not None and am_legacy is not None
    assert am_snapshot.config.default_profile == am_legacy.config.default_profile
    assert am_snapshot.config.virtual_model_ids == am_legacy.config.virtual_model_ids
    assert {
        name: (profile.candidates, profile.version)
        for name, profile in am_snapshot.config.profiles.items()
    } == {
        name: (profile.candidates, profile.version)
        for name, profile in am_legacy.config.profiles.items()
    }

    ref_router = SimpleNamespace(routes=ref_routes, embedding_routes={})
    assert configured_source_models(
        None, None, routing_snapshot=snap_v4
    ) == configured_source_models(ref_router, {})

    # Version 5: Disable provider chutes -> eligible_endpoints becomes empty in both views.
    db.disabled_providers.add("chutes")
    db.bump(PROVIDERS_SCOPE)
    await rec.refresh_disabled_providers(config_store=FakeConfigStore(db), op_store=store)
    await rec.reconcile_model(MODEL_ID, op_store=store, start_managed=False)
    snap_v5 = assert_same_version_dual_read_consistency(services)
    assert snap_v5.models[MODEL_ID].eligible_endpoints == ()
    assert "chutes" in snap_v5.disabled_providers

    await rec.live_table.await_drain_tasks()


@pytest.mark.asyncio
@pytest.mark.parametrize("model_type", ["chat", "embedding"])
async def test_boot_bundle_lease_survives_repeated_seeding_and_catalog_retirement(
    model_type: str,
) -> None:
    """Repeated boot seeding and catalog retirement must not close an in-flight boot adapter."""
    services, _db, store, _ = make_runtime_world()
    model_id = "boot-chat-model" if model_type == "chat" else "boot-emb-model"
    if model_type == "chat":
        adapter: Any = make_catalog_endpoint("ep-boot", 9201, model_id=model_id)
        services.router.register_route(model_id, [(adapter, 1.0)], required_role="free")
    else:
        adapter = _embedding_adapter(model_id, "ep-boot-emb", 9202)
        services.router.register_embedding_route(model_id, [(adapter, 1.0)], required_role="free")
        services.embedding_adapters = {model_id: adapter}

    inputs = capture_catalog_inputs(
        services.router,
        embedding_adapters=services.embedding_adapters,
        model_router_registry=services.model_router_registry,
    )
    rec = RoutingReconciler(
        services,
        live_table=services.live_routing_table,
        catalog_inputs=inputs,
        seed=True,
    )
    services.routing_reconciler = rec

    # Simulate cold-start DB reconciliation failing so the model stays on boot bundle B1.
    original_read = rec.read_snapshot

    async def _fail_initial_read(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("cold-start db unavailable")

    rec.read_snapshot = _fail_initial_read  # type: ignore[method-assign]
    failed = await rec.reconcile_all(op_store=store, start_managed=False)
    assert model_id in failed
    rec.read_snapshot = original_read  # type: ignore[method-assign]

    b1 = rec.live_table.resolve(model_id)
    assert b1 is not None and b1.stamp.epoch == "boot"

    # In-flight request checks out a lease on boot bundle B1.
    execution = (
        checkout_model(model_id, router_exec=services.router, app_services=services)
        if model_type == "chat"
        else checkout_embedding_model(
            model_id,
            router_exec=services.router,
            embedding_adapters=services.embedding_adapters,
            app_services=services,
        )
    )
    assert execution.bundle is b1
    assert b1.active_leases == 1

    # Stored MODEL_CATALOG no longer lists the model; housekeeping calls
    # retire_models_removed_from_catalog -> reconciler.seed_from_services() -> retire.
    cfg_store = FakeAppConfigStore([config_row("MODEL_CATALOG", encode({"models": []}))])
    app_config.attach(cfg_store)
    await app_config.refresh()
    try:
        await retire_models_removed_from_catalog(services)
        await rec.live_table.await_drain_tasks()

        # Adapter MUST NOT be closed while B1's lease is still held.
        assert adapter.aclose_calls == 0

        # Release B1's lease -> adapter drains and closes once and only once.
        execution.release()
        await rec.live_table.await_drain_tasks()
        assert adapter.aclose_calls == 1

        # Subsequent seeding never resurrects the retired model.
        rec.seed_from_services()
        assert rec.live_table.resolve(model_id) is None
        assert adapter.aclose_calls == 1
    finally:
        app_config.attach(None)


@pytest.mark.asyncio
async def test_forced_boot_reseed_registers_previous_boot_bundle_as_retiring() -> None:
    """Even a direct B1->B2 boot overwrite must track B1 in _retiring_bundles until drained."""
    services, _db, _store, _ = make_runtime_world()
    adapter = make_catalog_endpoint("ep-ov", 9203, model_id="boot-overwrite")
    services.router.register_route("boot-overwrite", [(adapter, 1.0)], required_role="free")
    inputs = capture_catalog_inputs(
        services.router,
        embedding_adapters=services.embedding_adapters,
        model_router_registry=services.model_router_registry,
    )
    rec = RoutingReconciler(
        services,
        live_table=services.live_routing_table,
        catalog_inputs=inputs,
        seed=True,
    )
    services.routing_reconciler = rec

    b1 = rec.live_table.resolve("boot-overwrite")
    assert b1 is not None and b1.stamp.epoch == "boot"
    execution = checkout_model("boot-overwrite", router_exec=services.router, app_services=services)
    assert execution.bundle is b1
    assert b1.active_leases == 1

    # Force a B2 overwrite bypassing the idempotent catalog_seeds check.
    rec._catalog_seeds.clear()
    seed_from_catalog_inputs(
        inputs,
        shared_router=services.router,
        live_table=rec.live_table,
        security_gate=rec.security_gate,
        catalog_seeds=rec._catalog_seeds,
        alias_to_catalog=rec._alias_to_catalog,
    )
    b2 = rec.live_table.resolve("boot-overwrite")
    assert b2 is not None and b2 is not b1
    assert b1.retired is True

    # Retiring idle B2 while B1 is still leased must not close the shared boot adapter.
    await rec.retire_catalog_model_and_cleanup_visibility("boot-overwrite")
    await rec.live_table.await_drain_tasks()
    assert adapter.aclose_calls == 0

    execution.release()
    await rec.live_table.await_drain_tasks()
    assert b1.drained is True
    assert adapter.aclose_calls == 1


@pytest.mark.asyncio
async def test_apply_cached_routewise_model_settings_applies_to_published_bundle(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Startup per-model RouteWise settings apply to published bundles with the 4-arg contract."""
    import logging

    from serving.config.routewise_model_settings import (
        RouteWiseSettingsResolver,
        model_routewise_setting_key,
    )

    services, db, store, rec = make_default_world()
    seed_cloud_candidate(db, model_id=MODEL_ID, route_id="rw-ep", port=9204)
    db.settings[f"model_router_strategy:{MODEL_ID}"] = "routewise"
    db.bump(MODEL_ID)
    bundle = await rec.reconcile_model(MODEL_ID, op_store=store, start_managed=False)
    assert bundle is not None and bundle.strategy == "routewise"
    rw_router = bundle.router

    settings_store = MagicMock()
    settings_store.list_settings = AsyncMock(
        return_value=[
            {
                "key": model_routewise_setting_key("routewise_budget_alpha", MODEL_ID),
                "value": "0.75",
            }
        ]
    )
    resolver = RouteWiseSettingsResolver(settings_store, None, services.model_router_registry)
    await resolver.load_all()

    with caplog.at_level(logging.WARNING, logger="serving.servers.bootstrap"):
        await bootstrap._apply_cached_routewise_model_settings(
            resolver,
            services.model_router_registry,
            {},
            live_routing_table=services.live_routing_table,
        )

    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert rw_router.config.budget_alpha == pytest.approx(0.75)
    await rec.live_table.await_drain_tasks()


@pytest.mark.asyncio
async def test_boot_seeding_preserves_unpublished_staged_route_and_nimbus_flags() -> None:
    """Explicitly staged (published=False) and Nimbus-flagged routes keep flags across boot seed."""
    services, _db, _store, _ = make_runtime_world()
    router = services.router

    pub_adapter = make_catalog_endpoint("pub", 9210, model_id="pub-m")
    router.register_route("pub-m", [(pub_adapter, 1.0)], required_role="free")

    staged_adapter = make_catalog_endpoint("staged", 9211, model_id="staged-m")
    staged_adapter.config.pricing_source = {"provider": "deepseek", "model": "deepseek-flash"}
    router.register_route(
        "staged-m",
        [(staged_adapter, 1.0)],
        aliases=["staged-alias"],
        required_role="free",
        published=False,
    )

    nimbus_adapter = make_catalog_endpoint("nim", 9212, model_id="nimbus-flagged")
    router.register_route("nimbus-flagged", [(nimbus_adapter, 1.0)], required_role="free")
    router.routes["nimbus-flagged"].nimbus_local_pending = True
    router.routes["nimbus-flagged"].nimbus_policy_blocked = True

    inputs = capture_catalog_inputs(
        router,
        embedding_adapters=services.embedding_adapters,
        model_router_registry=services.model_router_registry,
    )
    rec = RoutingReconciler(
        services,
        live_table=services.live_routing_table,
        catalog_inputs=inputs,
        seed=True,
    )
    services.routing_reconciler = rec

    staged_bundle = rec.live_table.resolve("staged-m")
    assert staged_bundle is not None
    assert staged_bundle.route.published is False
    assert router.routes["staged-m"].published is False
    assert router.routes["staged-alias"].published is False

    admin_ctx = {"user_id": "adm", "role": "admin", "authenticated": True}
    assert (
        await model_access_denial(staged_bundle.route, "staged-m", admin_ctx)
        is ModelAccessDenial.UNPUBLISHED
    )
    async with checkout_model("staged-m", router_exec=router, app_services=services) as ex:
        assert await ex.check_access(admin_ctx) is ModelAccessDenial.UNPUBLISHED
    assert staged_bundle.route_table.eligible_adapters("staged-m") == []

    # Unpublished staged model must not leak into startup read-only views, Auto catalog,
    # or pricing-source discovery.
    snap = rec.readonly_snapshot()
    assert "pub-m" in snap.models
    assert "staged-m" not in snap.models
    assert snap.resolve_model("staged-m") is None
    assert snap.resolve_model("staged-alias") is None
    assert "staged-m" not in _registered_catalog_from_snapshot(snap)
    assert "staged-alias" not in _registered_catalog_from_snapshot(snap)
    assert configured_source_models(None, None, routing_snapshot=snap) == set()
    assert configured_source_models(router, None) == set()
    assert_same_version_dual_read_consistency(services)

    # Nimbus route flags survive capture and seed verbatim.
    nimbus_bundle = rec.live_table.resolve("nimbus-flagged")
    assert nimbus_bundle is not None
    assert nimbus_bundle.route.nimbus_local_pending is True
    assert nimbus_bundle.nimbus_local_pending is True
    assert nimbus_bundle.route.nimbus_policy_blocked is True
    assert nimbus_bundle.route_table.eligible_adapters("nimbus-flagged") == []
    assert snap.models["nimbus-flagged"].nimbus_local_pending is True
    assert snap.models["nimbus-flagged"].nimbus_policy_blocked is True
    assert snap.models["nimbus-flagged"].eligible_endpoints == ()
    await rec.live_table.await_drain_tasks()


@pytest.mark.asyncio
async def test_null_aliases_and_nullable_collections_on_model_config_boot_and_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real ModelConfig with aliases=None and nullable fields must boot and snapshot cleanly."""
    services, _db, _store, _ = make_runtime_world()
    router = services.router
    cfg = ModelConfig(
        id="null-alias-model",
        name="null-alias-model",
        provider="deepseek",
        base_url="http://127.0.0.1:9215/v1",
        api_key=KEY,
        endpoint_id="null-alias-model:ep1",
        deployment_type="provider_api",
        pricing=PRICING,
        pricing_source={"provider": "deepseek", "model": "deepseek-flash"},
        aliases=None,  # type: ignore[arg-type]
        input_modalities=None,  # type: ignore[arg-type]
        output_modalities=None,  # type: ignore[arg-type]
        supported_params=None,  # type: ignore[arg-type]
        reasoning_efforts=None,  # type: ignore[arg-type]
        reasoning_effort_map=None,  # type: ignore[arg-type]
        reasoning_effort_preset_map=None,  # type: ignore[arg-type]
    )
    adapter = ControlledAdapter(cfg)
    adapter.registered_kind = "deepseek"
    router.register_route("null-alias-model", [(adapter, 1.0)], required_role="free")

    inputs = capture_catalog_inputs(
        router,
        embedding_adapters=services.embedding_adapters,
        model_router_registry=services.model_router_registry,
        model_infos=[ModelRegistrationInfo(model_id="null-alias-model")],
    )
    rec = RoutingReconciler(
        services,
        live_table=services.live_routing_table,
        catalog_inputs=inputs,
        seed=True,
    )
    services.routing_reconciler = rec

    snap = rec.readonly_snapshot()
    assert "null-alias-model" in snap.models
    view = snap.models["null-alias-model"]
    assert view.aliases == ()
    assert view.endpoints[0].config.aliases == ()
    assert view.endpoints[0].config.input_modalities == ("text",)
    assert view.endpoints[0].config.output_modalities == ("text",)
    assert view.endpoints[0].config.supported_params == ()
    assert view.endpoints[0].config.reasoning_efforts == ()
    assert view.endpoints[0].config.reasoning_effort_map == {}
    assert view.endpoints[0].config.reasoning_effort_preset_map == {}
    assert configured_source_models(None, None, routing_snapshot=snap) == {"deepseek-flash"}
    assert configured_source_models(router, None) == {"deepseek-flash"}

    # Full bootstrap.initialize() with aliases=None on a real ModelConfig must not crash.
    monkeypatch.setenv("ENABLE_DB_LOGGING", "false")
    monkeypatch.setenv("JWT_SECRET_KEY", "test-jwt-secret-boot-null-aliases")
    monkeypatch.setenv("API_KEY_SECRET", "test-api-key-secret-boot-null-aliases")
    from serving.config.settings import get_settings

    get_settings.cache_clear()

    async def _register_null_alias_catalog(boot_router: Any, **_kwargs: Any) -> Any:
        boot_router.register_route("null-alias-model", [(adapter, 1.0)], required_role="free")
        return {}, [ModelRegistrationInfo(model_id="null-alias-model")]

    mock_pricing_sync = MagicMock()
    mock_pricing_sync.initialize = AsyncMock(return_value=None)
    mock_pricing_sync.start = MagicMock()
    mock_pricing_sync.stop = AsyncMock(return_value=None)
    mock_pricing_sync.snapshot = MagicMock(return_value=None)
    with (
        patch("serving.servers.bootstrap._load_app_config", new=AsyncMock(return_value=None)),
        patch("serving.servers.bootstrap._init_db_pools", return_value=None),
        patch(
            "serving.servers.bootstrap._init_router_and_models", new=_register_null_alias_catalog
        ),
        patch("serving.servers.bootstrap._apply_routing_manager", return_value=None),
        patch(
            "serving.pricing_sources.sync.configured_source_models",
            wraps=configured_source_models,
        ) as discover_sources,
        patch(
            "serving.pricing_sources.sync.PricingSyncService",
            return_value=mock_pricing_sync,
        ) as sync_cls,
    ):
        boot_services = await bootstrap.initialize()
        try:
            boot_snap = boot_services.routing_reconciler.readonly_snapshot()
            assert "null-alias-model" in boot_snap.models
            assert boot_snap.models["null-alias-model"].endpoints[0].config.aliases == ()
            assert discover_sources.called
            assert discover_sources.call_args.kwargs.get("routing_snapshot") is not None
            assert sync_cls.called
        finally:
            await bootstrap.shutdown(boot_services)
            get_settings.cache_clear()
    await rec.live_table.await_drain_tasks()


@pytest.mark.asyncio
async def test_readonly_snapshot_redacts_extra_query_and_copies_catalog_seeds() -> None:
    """Read-only projections strip extra_query credentials and snapshot catalog_seeds defensively."""
    services, _db, _store, _rec = make_default_world()
    router = services.router
    ep = make_catalog_endpoint("ep-secret", 9160, model_id="secret-q-model")
    ep.config.api_key = "sk-secret"
    ep.config.extra_headers = {"Authorization": "Bearer top-secret"}
    ep.config.extra_query = {"key": "query-secret-token", "api-key": "another-secret"}
    router.register_route("secret-q-model", [(ep, 1.0)], required_role="free")

    inputs = capture_catalog_inputs(
        router,
        embedding_adapters=services.embedding_adapters,
        model_router_registry=services.model_router_registry,
    )
    rec = RoutingReconciler(
        services,
        live_table=services.live_routing_table,
        catalog_inputs=inputs,
        seed=True,
    )

    snap = rec.readonly_snapshot()
    ep_cfg = snap.models["secret-q-model"].endpoints[0].config
    base_cfg = snap.catalog_baselines["secret-q-model"].routes[0].config
    assert ep_cfg.api_key is None
    assert ep_cfg.extra_headers == {}
    assert ep_cfg.extra_query == {}
    assert base_cfg.api_key is None
    assert base_cfg.extra_headers == {}
    assert base_cfg.extra_query == {}
    # Mutating the source catalog_seeds mapping after snapshot creation does not affect snapshot.
    assert ep.config.extra_query == {"key": "query-secret-token", "api-key": "another-secret"}

    class _MutatingSeeds(dict):
        def items(self):
            snapshot = list(super().items())
            self["late-added"] = snapshot[0][1]
            return snapshot

    mutating = _MutatingSeeds(rec._catalog_seeds)
    snap2 = rec.live_table.readonly_snapshot(catalog_seeds=mutating)
    assert "secret-q-model" in snap2.catalog_baselines
    await rec.live_table.await_drain_tasks()


@pytest.mark.asyncio
async def test_restored_but_unresolved_route_does_not_stay_in_removed_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restoring a removed catalog route clears removed_routes even if it is absent from live_rids."""
    from serving.routing_runtime import compiler as runtime_compiler

    services, db, store, _rec = make_default_world()
    router = services.router
    ep_a = make_catalog_endpoint("ep-a", 9170, model_id=MODEL_ID)
    ep_b = make_catalog_endpoint("ep-b", 9171, model_id=MODEL_ID)
    router.register_route(MODEL_ID, [(ep_a, 1.0), (ep_b, 1.0)])

    inputs = capture_catalog_inputs(
        router,
        embedding_adapters=services.embedding_adapters,
        model_router_registry=services.model_router_registry,
    )
    rec = bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
        catalog_inputs=inputs,
        seed=True,
    )

    # Step 1: Mark ep-b removed -> ep-b recorded in removed_routes.
    db.route_states[(MODEL_ID, "ep-b")] = (False, True)
    db.bump(MODEL_ID)
    b_removed = await rec.reconcile_model(MODEL_ID, op_store=store, start_managed=False)
    assert b_removed is not None
    assert "ep-b" in b_removed.removed_routes

    # Step 2: Restore ep-b (removed=False) while simulating that ep-b fails to resolve into live_rids.
    db.route_states[(MODEL_ID, "ep-b")] = (False, False)
    orig_compile_seed = runtime_compiler._compile_catalog_entries

    def _drop_ep_b_from_live(ctx: Any) -> None:
        orig_compile_seed(ctx)
        ctx.config_compiled.pop("ep-b", None)

    monkeypatch.setattr(runtime_compiler, "_compile_catalog_entries", _drop_ep_b_from_live)
    db.bump(MODEL_ID)
    b_restored = await rec.reconcile_model(
        MODEL_ID, op_store=store, strict=False, start_managed=False
    )
    assert b_restored is not None
    assert "ep-b" not in {ep.spec.route_id for ep in b_restored.endpoints}
    assert "ep-b" not in b_restored.removed_routes
    await rec.live_table.await_drain_tasks()


def test_runtime_only_completion_model_preserves_completion_model_type() -> None:
    """Capturing a runtime-only completion route tags model_type as completion, not chat."""
    services, _db, _store, _rec = make_default_world()
    router = services.router
    comp_adapter = ControlledAdapter(
        ModelConfig(
            id="rt-comp-model",
            name="rt-comp-model",
            provider="vllm",
            base_url="http://127.0.0.1:9180/v1",
            model_type="completion",
            route_metadata={"runtime_candidate": True},
        )
    )
    router.register_route("rt-comp-model", [(comp_adapter, 1.0)], required_role="free")

    inputs = capture_catalog_inputs(
        router,
        embedding_adapters=services.embedding_adapters,
        model_router_registry=services.model_router_registry,
    )
    assert len(inputs) == 1
    assert inputs[0].model_id == "rt-comp-model"
    assert inputs[0].is_runtime_only is True
    assert inputs[0].model_type == "completion"
