"""Thinking capability parity between startup, publication and Auto checkout."""

from __future__ import annotations

import logging
from unittest.mock import patch

import pytest

from routing.model_selection import RequestFeatures, TurnKind
from serving.auto_mode import _registered_catalog, _registered_catalog_from_snapshot
from serving.model_access import ModelAccessDenial
from serving.model_catalog import agent_model_reasoning, agent_visible_models
from serving.protocols.reasoning import ReasoningIntent
from serving.reserved_models import ENV_RESERVED_MODELS, KEY_APPLICATION_KEY
from serving.routing_runtime.checkout import checkout_model
from serving.routing_runtime.reasoning import ReasoningRefusal
from serving.routing_runtime.seeding import capture_catalog_inputs
from serving.servers import bootstrap
from serving.servers.routers.admin.provider_routes import _reasoning_coverage
from serving.servers.routers.internal_lookups import _aliases_for
from serving.servers.routers.models import _build_model_list_async, _format_anthropic_model_list
from tests.fixtures.routing_runtime import (
    ALIAS,
    MODEL_ID,
    ControlledAdapter,
    bind_versioned_reconciler,
    make_catalog_endpoint,
    make_default_world,
    seed_cloud_candidate,
)

pytestmark = pytest.mark.unit


def _world(*, strict=True):
    services, db, store, _ = make_default_world()
    fast = make_catalog_endpoint("fast", 9120)
    deep = make_catalog_endpoint("deep", 9121)
    for adapter in (fast, deep):
        adapter.config.strict_reasoning = strict
        adapter.config.default_reasoning_effort = "max" if strict else None
    fast.config.reasoning_effort_map = {"none": "none"}
    deep.config.reasoning_effort_map = {"max": "high"}
    services.router.register_route(
        MODEL_ID, [(fast, 1.0), (deep, 1.0)], aliases=[ALIAS], required_role="free"
    )
    inputs = capture_catalog_inputs(
        services.router,
        embedding_adapters=services.embedding_adapters,
        model_router_registry=services.model_router_registry,
    )
    rec = bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
        catalog_inputs=inputs,
    )
    return services, db, store, rec


async def _assert_catalog(services, levels, *, strict=True):
    listing = await _build_model_list_async(
        services.router, {}, user_ctx={"role": "free"}, app_services=services
    )
    listed = {model.id: model.reasoning for model in listing.data}
    snapshot = services.live_routing_table.readonly_snapshot()
    visible = await agent_visible_models(
        services.router, user_ctx={"role": "free"}, routing_snapshot=snapshot
    )
    efforts, defaults = agent_model_reasoning(services.router, visible, routing_snapshot=snapshot)
    anthropic = await _format_anthropic_model_list(
        services.router, user_ctx={"role": "free"}, app_services=services
    )
    by_id = {m["id"]: m for m in anthropic["data"]}
    assert visible == ([MODEL_ID] if levels else [])
    assert set(by_id) == set(listed) == set(visible)
    aliases = _aliases_for(services.router, visible, routing_snapshot=snapshot)
    assert aliases == ({ALIAS: MODEL_ID} if strict and levels else {})
    if not levels:
        assert MODEL_ID not in listed and ALIAS not in listed
        assert not efforts and not defaults
        return
    effort = by_id[MODEL_ID]["capabilities"]["effort"]
    assert "none" not in effort
    offered = {k for k, v in effort.items() if k != "supported" and v["supported"]}
    assert offered == set(levels) - {"none"}
    expected = {"supported_efforts": levels}
    if strict:
        expected["default_effort"] = "max"
        bundle = services.live_routing_table.resolve(MODEL_ID)
        assert bundle is not None
        route = bundle.route
        coverage = _reasoning_coverage(route, bundle.reasoning_policy)
        assert coverage.default_effort == "max"
        assert [(c.effort, c.local, c.cloud) for c in coverage.levels] == [
            (level, 0, 1) for level in levels
        ]
    assert listed[MODEL_ID] == expected
    assert efforts == {MODEL_ID: levels}
    assert defaults == ({MODEL_ID: "max"} if strict else {})


@pytest.mark.asyncio
async def test_reserved_reasoning_catalog_and_alias_respect_admin_scope(monkeypatch):
    monkeypatch.setenv(ENV_RESERVED_MODELS, f"agent.example.org={MODEL_ID}")
    services, _, store, rec = _world()
    await rec.reconcile_all(op_store=store, start_managed=False)
    router = services.router
    snapshot = rec.readonly_snapshot()
    admin = {"role": "admin", "authenticated": True}
    for user, denial in [
        ({"role": "admin"}, None),
        (admin, None),
        ({**admin, KEY_APPLICATION_KEY: "other.example.org"}, None),
        ({"role": "free", KEY_APPLICATION_KEY: "agent.example.org"}, None),
        ({"role": "admin", "authenticated": False}, ModelAccessDenial.RESERVED),
        ({"role": "free"}, ModelAccessDenial.RESERVED),
        ({**admin, "key_allowed_models": ["other"]}, ModelAccessDenial.OUTSIDE_KEY),
        ({**admin, "project_allowed_models": ["other"]}, ModelAccessDenial.OUTSIDE_PROJECT),
        ({**admin, "tag_allowed_models": []}, ModelAccessDenial.OUTSIDE_TAG),
        ({**admin, "disabled_models": [MODEL_ID]}, ModelAccessDenial.DISABLED),
    ]:
        listing = await _build_model_list_async(router, {}, user_ctx=user, app_services=services)
        visible = await agent_visible_models(router, user_ctx=user, routing_snapshot=snapshot)
        expected = [MODEL_ID] if denial is None else []
        assert [model.id for model in listing.data] == visible == expected
        efforts, defaults = agent_model_reasoning(router, visible, routing_snapshot=snapshot)
        if expected:
            assert efforts == {MODEL_ID: ["none", "max"]}
            assert defaults == {MODEL_ID: "max"}
        else:
            assert not efforts and not defaults
        async with checkout_model(ALIAS, router_exec=router, app_services=services) as execution:
            assert execution.canonical_model_id == MODEL_ID
            assert await execution.check_access(user) is denial

    # A grant narrows execution. The owner's listing deliberately ignores grant scope.
    async with checkout_model(ALIAS, router_exec=router, app_services=services) as execution:
        restricted = {**admin, "agent_allowed_models": []}
        assert await execution.check_access(restricted) is ModelAccessDenial.OUTSIDE_GRANT
        assert await execution.check_access(restricted, grant_scope=False) is None


def _startup(services, rec):
    profile = {"candidates": [{"model": ALIAS, "reasoning_effort": "max"}]}
    document = {"auto": {"default_profile": "fast", "profiles": {"fast": profile}}}
    with patch.object(bootstrap, "get_document", return_value=document):
        auto = bootstrap._load_auto_mode(services.router, routing_reconciler=rec)
    assert auto is not None
    return auto


@pytest.mark.asyncio
@pytest.mark.parametrize("reconcile", [False, True], ids=["boot", "first-reconcile"])
async def test_auto_boot_accepts_a_level_served_by_one_endpoint(reconcile, caplog):
    services, _, store, rec = _world()
    if reconcile:
        await rec.reconcile_all(op_store=store, start_managed=False)
    snapshot = rec.readonly_snapshot()
    view = snapshot.resolve_chat_or_completion(ALIAS)
    assert (view.stamp.epoch == "boot") is not reconcile
    with caplog.at_level(logging.WARNING):
        auto = _startup(services, rec)
    assert f"{ALIAS}@max: model accepts" not in caplog.text
    catalog = _registered_catalog_from_snapshot(snapshot)
    published_bundle = services.live_routing_table.resolve(MODEL_ID)
    assert published_bundle is not None
    ref_routes = {MODEL_ID: published_bundle.route, ALIAS: published_bundle.route}
    assert catalog == _registered_catalog(ref_routes)
    await _assert_catalog(services, ["none", "max"])
    assert (
        catalog[ALIAS].reasoning_efforts == catalog[MODEL_ID].reasoning_efforts == {"none", "max"}
    )
    for intent, endpoint in [
        (ReasoningIntent(), "deep"),
        (ReasoningIntent("effort", "max"), "deep"),
        (ReasoningIntent("off"), "fast"),
    ]:
        selected, execution = await auto.select_with_checkout(
            "auto-fast",
            RequestFeatures(prompt_tokens=1, turn=TurnKind.NEW_TURN),
            router_exec=services.router,
            user_ctx={"role": "free"},
            visibility_resolver=None,
            session=None,
            app_services=services,
            intent=intent,
        )
        async with execution:
            assert selected.model_id == MODEL_ID
            policy = execution.reasoning_policy
            assert policy is view.reasoning_policy
            choice = policy.resolve(intent, candidate=selected.candidate.reasoning_effort)
            assert policy.scope(choice, execution.route) == {endpoint}


def test_legacy_boot_preserves_intersection_and_warning(caplog):
    services, _, _, rec = _world(strict=False)
    with caplog.at_level(logging.WARNING):
        _startup(services, rec)
    assert f"{ALIAS}@max: model accepts" in caplog.text
    assert not _registered_catalog_from_snapshot(rec.readonly_snapshot())[ALIAS].reasoning_efforts


@pytest.mark.asyncio
async def test_auto_snapshot_tracks_stopped_and_restored_default():
    services, db, store, rec = _world()
    boot = rec.readonly_snapshot()
    db.weights[(MODEL_ID, "deep")] = 0.0
    db.bump(MODEL_ID)
    stopped = await rec.reconcile_model(MODEL_ID, op_store=store, start_managed=False)
    snapshot = rec.readonly_snapshot()
    assert _registered_catalog_from_snapshot(snapshot)[ALIAS].reasoning_efforts == {"none"}
    policy = snapshot.models[MODEL_ID].reasoning_policy
    assert policy.default_effort == "max"
    await _assert_catalog(services, ["none"])
    with pytest.raises(ReasoningRefusal) as exc:
        policy.scope(policy.resolve(ReasoningIntent()), stopped.route)
    assert exc.value.status == 503

    del db.weights[(MODEL_ID, "deep")]
    db.bump(MODEL_ID)
    await rec.reconcile_model(MODEL_ID, op_store=store, start_managed=False)
    await _assert_catalog(services, ["none", "max"])
    for current in (boot, rec.readonly_snapshot()):
        assert _registered_catalog_from_snapshot(current)[ALIAS].reasoning_efforts == {
            "none",
            "max",
        }
    assert _registered_catalog_from_snapshot(snapshot)[ALIAS].reasoning_efforts == {"none"}


@pytest.mark.asyncio
async def test_recreated_runtime_model_does_not_inherit_catalog_efforts():
    services, db, store, rec = _world()
    await rec.reconcile_all(op_store=store, start_managed=False)
    old = rec.readonly_snapshot()
    await rec.retire_catalog_model_and_cleanup_visibility(MODEL_ID, op_store=store)
    await rec.live_table.await_drain_tasks()
    rec.seed_from_services()
    assert not _registered_catalog_from_snapshot(rec.readonly_snapshot())
    assert rec.live_table.resolve(MODEL_ID) is None
    assert rec.live_table.resolve(ALIAS) is None
    await _assert_catalog(services, [])

    seed_cloud_candidate(db, model_id=MODEL_ID, route_id="deep", port=9122)
    db.candidates[(MODEL_ID, "deep")]["capabilities"] = {
        "context_length": 8192,
        "max_output_length": 4096,
        "input_modalities": ["text"],
        "supports_tools": True,
        "reasoning_effort_map": [["low", "medium"]],
    }
    db.bump(MODEL_ID)
    replacement = await rec.reconcile_model(MODEL_ID, op_store=store, start_managed=False)
    assert replacement.origin == "runtime"
    current = rec.readonly_snapshot()
    assert current.resolve_model(ALIAS) is None
    assert current.models[MODEL_ID].reasoning_policy is None
    await _assert_catalog(services, ["low"], strict=False)
    assert _registered_catalog_from_snapshot(current)[MODEL_ID].reasoning_efforts == {"low"}
    assert _registered_catalog_from_snapshot(old)[ALIAS].reasoning_efforts == {"none", "max"}


@pytest.mark.asyncio
async def test_removed_route_only_contributes_after_restore():
    services, db, store, rec = _world()
    db.route_states[(MODEL_ID, "fast")] = (False, True)
    db.bump(MODEL_ID)
    await rec.reconcile_model(MODEL_ID, op_store=store, start_managed=False)
    removed = rec.readonly_snapshot()
    view = removed.models[MODEL_ID]
    assert "fast" in view.removed_routes
    await _assert_catalog(services, ["max"])
    assert _registered_catalog_from_snapshot(removed)[ALIAS].reasoning_efforts == {"max"}
    with pytest.raises(ReasoningRefusal) as exc:
        view.reasoning_policy.resolve(ReasoningIntent("off"))
    assert exc.value.status == 400

    del db.route_states[(MODEL_ID, "fast")]
    db.bump(MODEL_ID)
    await rec.reconcile_model(MODEL_ID, op_store=store, start_managed=False)
    restored = rec.readonly_snapshot()
    assert "fast" not in restored.models[MODEL_ID].removed_routes
    await _assert_catalog(services, ["none", "max"])
    assert _registered_catalog_from_snapshot(restored)[ALIAS].reasoning_efforts == {"none", "max"}
    assert _registered_catalog_from_snapshot(removed)[ALIAS].reasoning_efforts == {"max"}


@pytest.mark.asyncio
async def test_strict_alias_visibility_matches_checkout_after_role_change():
    services, db, store, rec = _world()
    db.visibility_overrides[MODEL_ID] = "pro"
    db.bump(MODEL_ID)
    await rec.reconcile_all(op_store=store, start_managed=False)
    snapshot = rec.readonly_snapshot()
    auto = _startup(services, rec)
    router = services.router
    for user, denial in [
        ({"role": "free"}, ModelAccessDenial.ROLE),
        ({"role": "pro", "disabled_models": [MODEL_ID]}, ModelAccessDenial.DISABLED),
        ({"role": "pro", "key_allowed_models": []}, ModelAccessDenial.OUTSIDE_KEY),
        ({"role": "pro", "key_allowed_models": [MODEL_ID]}, None),
    ]:
        visible = await agent_visible_models(router, user_ctx=user, routing_snapshot=snapshot)
        listing = await _build_model_list_async(router, {}, user_ctx=user, app_services=services)
        assert [m.id for m in listing.data] == visible == ([MODEL_ID] if denial is None else [])
        aliases = _aliases_for(router, visible, routing_snapshot=snapshot)
        assert aliases == ({ALIAS: MODEL_ID} if denial is None else {})
        reachable = await auto.reachable("auto-fast", router, user, None, routing_snapshot=snapshot)
        assert set(reachable) == set(aliases)
        if denial is None:
            assert reachable[ALIAS].info.reasoning_efforts == {"none", "max"}
        async with checkout_model(ALIAS, router_exec=router, app_services=services) as execution:
            assert execution.canonical_model_id == MODEL_ID
            assert await execution.check_access(user) is denial


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", [None, "max"])
@pytest.mark.parametrize("feature", ["tools", "context"])
async def test_auto_constraints_use_model_or_candidate_default(choice, feature):
    from serving.auto_mode import AutoMode, parse_auto_config

    services, _, _, rec = _world()
    route = rec.live_table.resolve(MODEL_ID).route
    fast, deep = (a.config for a, _ in route.adapters)
    fast.supports_tools = False
    deep.supports_tools = True
    fast.context_length = 128
    deep.context_length = 8192
    profile = {"candidates": [{"model": ALIAS, "reasoning_effort": choice}]}
    auto = AutoMode(parse_auto_config({"default_profile": "fast", "profiles": {"fast": profile}}))
    selected, execution = await auto.select_with_checkout(
        "auto-fast",
        RequestFeatures(
            prompt_tokens=500 if feature == "context" else 1,
            uses_tools=feature == "tools",
            turn=TurnKind.NEW_TURN,
        ),
        router_exec=services.router,
        user_ctx={"role": "free"},
        visibility_resolver=None,
        session=None,
        app_services=services,
        intent=ReasoningIntent(),
    )
    async with execution:
        assert selected.model_id == MODEL_ID
        assert selected.candidate.reasoning_effort == choice
