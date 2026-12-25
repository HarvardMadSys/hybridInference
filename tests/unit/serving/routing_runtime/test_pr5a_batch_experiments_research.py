"""PR 5a Batch 5a-3 tests: Batch, Experiments, and Research readers on LiveRoutingTable."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from routing.endpoints import LAB_MACHINE_METADATA_KEY
from serving.adapters.base import ModelConfig
from serving.batch.targets import AdmissionContext, ItemRejected, admit_item
from serving.config.batch_routes import (
    BatchRouteResolver,
    batch_may_use_lab_route,
    batch_route_available,
    batch_route_paused,
    lab_routes_served,
)
from serving.config.experiments import (
    EngineTarget,
    EngineVariant,
    Experiment,
    ExperimentCaps,
    ExperimentFilters,
)
from serving.config.lab_machines import LabMachine, LabMachineResolver, LabMachinesDocument
from serving.experiments.runner import ExperimentRunner
from serving.experiments.shadow import LiveServices
from serving.experiments.variants import (
    build_inventory,
    live_router,
    load_inventory,
    plan_engine,
)
from serving.routing_runtime.seeding import capture_catalog_inputs
from serving.servers.embedding_fallback import FallbackEmbeddingAdapter
from serving.servers.routers import experiment_control, research
from serving.storage.batch_store import (
    TARGET_CHAT,
    TARGET_COMPLETIONS,
    TARGET_EMBEDDINGS,
    TARGET_MESSAGES,
)
from tests.fixtures.routing_runtime import (
    KEY,
    ControlledAdapter,
    bind_versioned_reconciler,
    make_default_world,
)

pytestmark = pytest.mark.unit


class _EngineControlledAdapter(ControlledAdapter):
    """ControlledAdapter subclass with engine flags enabled for text-completions/logprob tests."""

    serves_text_completions = True
    forwards_logprob_token_ids = True


def _make_adapter(
    model_id: str,
    route_id: str,
    port: int,
    *,
    model_type: str = "chat",
    provider: str = "openai_compat",
    deployment_type: str = "self_hosted",
    pricing: dict[str, str] | None = None,
    is_lab: bool = False,
    engine: bool = False,
    strict_reasoning: bool = False,
    reasoning_effort_map: dict[str, Any] | None = None,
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
        name=model_id,
        provider=provider,
        base_url=f"http://127.0.0.1:{port}/v1",
        api_key=KEY,
        model_type=model_type,
        endpoint_id=f"{model_id}:{route_id}",
        deployment_type=deployment_type,
        pricing=dict(pricing or {"prompt": "1.0", "completion": "2.0"}),
        supports_tools=True,
        supported_params=(
            ["temperature", "max_tokens", "logprobs", "logprob_token_ids"]
            if engine
            else ["temperature", "max_tokens"]
        ),
        strict_reasoning=strict_reasoning,
        reasoning_effort_map=dict(reasoning_effort_map or {}),
        route_metadata=meta,
    )
    cls = _EngineControlledAdapter if engine else ControlledAdapter
    return cls(cfg)


class _FakeVisibilityStore:
    def __init__(self, overrides: list[dict[str, Any]] | None = None) -> None:
        self._overrides = list(overrides or [])

    async def list_model_visibility_overrides(self) -> list[dict[str, Any]]:
        return list(self._overrides)


def _build_batch_and_experiments_world():
    services, db, op_store, _ = make_default_world()

    # 1. User-facing chat model on self-hosted local engine + alias + strict thinking.
    local_chat = _make_adapter(
        "batch-chat",
        "local-eng",
        12101,
        provider="local-vllm",
        deployment_type="self_hosted",
        engine=True,
        strict_reasoning=True,
        reasoning_effort_map={"low": "low", "high": "high"},
    )
    services.router.register_route(
        "batch-chat",
        [(local_chat, 1.0)],
        aliases=["batch-chat-alias"],
        required_role="free",
    )

    # 2. Lab-only model (paused when lab switches are off, available when on).
    lab_ep = _make_adapter(
        "lab-only-model",
        "lab-route",
        12102,
        provider="lab-gpu",
        deployment_type="self_hosted",
        is_lab=True,
        engine=True,
    )
    services.router.register_route(
        "lab-only-model",
        [(lab_ep, 1.0)],
        required_role="free",
    )

    # 3. Admin-only shadow target model (distinct key/engine from user routes).
    shadow_ep = _make_adapter(
        "shadow-target",
        "shadow-r1",
        12103,
        provider="shadow-provider",
        deployment_type="self_hosted",
    )
    services.router.register_route(
        "shadow-target",
        [(shadow_ep, 1.0)],
        aliases=["shadow-alias"],
        required_role="admin",
    )

    # 4. Self-hosted embedding model + alias.
    emb_ep = _make_adapter(
        "batch-embed",
        "emb-local",
        12104,
        model_type="embedding",
        provider="local-embed",
        deployment_type="self_hosted",
        pricing={"prompt": "0.1", "completion": "0"},
    )
    emb_fallback = FallbackEmbeddingAdapter(
        [emb_ep],
        dispatch_gate=services.security_gate,
        model_id="batch-embed",
    )
    services.router.register_embedding_route(
        "batch-embed",
        [(emb_ep, 1.0)],
        aliases=["batch-embed-alias"],
        required_role="free",
    )
    services.embedding_adapters = {
        "batch-embed": emb_fallback,
        "batch-embed-alias": emb_fallback,
    }

    # Wire batch route & lab machine resolvers.
    lab_machines = LabMachineResolver(store=None)
    lab_machines.set_document(
        LabMachinesDocument(enabled=False, machines={"lab-1": LabMachine(enabled=True)})
    )
    batch_resolver = BatchRouteResolver(store=None, lab_machines=lab_machines)
    services.router.batch_route_resolver = batch_resolver

    inputs = capture_catalog_inputs(
        services.router,
        embedding_adapters=services.embedding_adapters,
        model_router_registry=services.model_router_registry,
    )
    reconciler = bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: (
            _EngineControlledAdapter(cfg)
            if cfg.id in ("batch-chat", "lab-only-model")
            else ControlledAdapter(cfg)
        ),
        catalog_inputs=inputs,
    )
    return services, db, op_store, reconciler, lab_machines


@pytest.mark.asyncio
async def test_batch_admission_and_routes_read_live_table_with_cleared_mirrors() -> None:
    """Batch targets, lab-route pause/availability, and thinking scope work with cleared mirrors."""
    services, _db, op_store, reconciler, lab_machines = _build_batch_and_experiments_world()
    await reconciler.reconcile_all(op_store=op_store, start_managed=False)

    # Clear legacy mirrors completely!
    services.router.routes.clear()
    services.router.embedding_routes.clear()
    assert services.embedding_adapters is not None
    services.embedding_adapters.clear()

    assert lab_routes_served(services.router, None, "lab-only-model", app_services=services) is True
    assert batch_route_available(services, "batch-chat") is True
    assert batch_route_available(services, "batch-chat", text=True) is True
    assert batch_route_available(services, "batch-embed", embeddings=True) is True
    # Lab global switch is off -> lab-only-model is paused, not available, and may use lab route.
    assert batch_route_available(services, "lab-only-model") is False
    assert batch_route_paused(services, "lab-only-model") is True
    assert batch_may_use_lab_route(services, "lab-only-model") is True

    # Flip global lab switch on -> lab-only-model becomes available and no longer paused.
    lab_machines.set_document(lab_machines.document().with_enabled(True))
    assert batch_route_available(services, "lab-only-model") is True
    assert batch_route_paused(services, "lab-only-model") is False

    # AdmissionContext.from_services admits chat (with strict reasoning + logprob_token_ids),
    # completions, and embeddings via LiveRoutingTable even with empty mirrors!
    ctx = AdmissionContext.from_services(
        {"user_id": "u-batch", "role": "pro"},
        services=services,
        router_exec=services.router,
        visibility_resolver=None,
    )
    assert ctx.live_table is services.live_routing_table

    chat_canonical = await admit_item(
        TARGET_CHAT,
        {
            "model": "batch-chat-alias",
            "messages": [{"role": "user", "content": "hi"}],
            "reasoning_effort": "high",
            "logprobs": True,
            "logprob_token_ids": [1, 2],
        },
        ctx,
    )
    assert chat_canonical == "batch-chat"

    comp_canonical = await admit_item(
        TARGET_COMPLETIONS,
        {"model": "batch-chat-alias", "prompt": "hello"},
        ctx,
    )
    assert comp_canonical == "batch-chat"

    emb_canonical = await admit_item(
        TARGET_EMBEDDINGS,
        {"model": "batch-embed-alias", "input": "embed me"},
        ctx,
    )
    assert emb_canonical == "batch-embed"

    # Retiring batch-chat immediately makes it unavailable to batch admission (404), no ghost resurrection.
    await reconciler.retire_catalog_model_and_cleanup_visibility("batch-chat", op_store=op_store)
    await reconciler.live_table.await_drain_tasks()
    # Re-plant a ghost in legacy router.routes to prove it is ignored.
    ghost = _make_adapter("batch-chat", "ghost", 12199, engine=True)
    services.router.register_route("batch-chat", [(ghost, 1.0)], required_role="free")

    ctx_after = AdmissionContext.from_services(
        {"user_id": "u-batch", "role": "pro"},
        services=services,
        router_exec=services.router,
        visibility_resolver=None,
    )
    with pytest.raises(ItemRejected) as exc_info:
        await admit_item(
            TARGET_CHAT,
            {"model": "batch-chat", "messages": [{"role": "user", "content": "hi"}]},
            ctx_after,
        )
    assert exc_info.value.status == 404

    with pytest.raises(ItemRejected) as msg_exc:
        await admit_item(
            TARGET_MESSAGES,
            {
                "model": "batch-chat",
                "max_tokens": 100,
                "messages": [{"role": "user", "content": "hi"}],
            },
            ctx_after,
        )
    assert msg_exc.value.status in (400, 404)


@pytest.mark.asyncio
async def test_experiments_and_research_read_live_table_with_cleared_mirrors() -> None:
    """Experiments inventory, live_router, canonical alias checks, and Research APIs read LiveRoutingTable."""
    services, _db, op_store, reconciler, _lab = _build_batch_and_experiments_world()
    await reconciler.reconcile_all(op_store=op_store, start_managed=False)

    # Steady-state parity before clearing mirrors.
    fake_store = _FakeVisibilityStore()
    legacy_inv = build_inventory(services.router, {})
    live_inv = await load_inventory(services.router, fake_store, app_services=services)
    assert set(live_inv.routes) == set(legacy_inv.routes)
    assert live_inv.serves_users == legacy_inv.serves_users
    assert live_inv.user_endpoint_ids == legacy_inv.user_endpoint_ids

    # Clear legacy mirrors completely and plant a stale ghost to prove it's ignored.
    services.router.routes.clear()
    services.router.embedding_routes.clear()
    assert services.embedding_adapters is not None
    services.embedding_adapters.clear()
    services.router.register_route(
        "ghost-research-model",
        [(_make_adapter("ghost-research-model", "ghost-r", 12198), 1.0)],
        required_role="free",
    )

    # Research /models and /targets read LiveRoutingTable via app_services.
    models_resp = await research.research_models(services=services, op_store=fake_store)
    model_ids = {m.id for m in models_resp.models}
    assert "batch-chat" in model_ids
    assert "lab-only-model" in model_ids
    assert "shadow-target" not in model_ids  # admin-only
    assert "batch-embed" not in model_ids  # embedding
    assert "ghost-research-model" not in model_ids  # stale mirror ghost ignored

    targets_resp = await research.research_targets(services=services, op_store=fake_store)
    shadow_targets = [t for t in targets_resp.targets if t.model == "shadow-target"]
    assert len(shadow_targets) == 1
    assert shadow_targets[0].admin_only is True
    assert shadow_targets[0].problem is None
    assert not any(t.model == "ghost-research-model" for t in targets_resp.targets)

    # experiment_control._canonical_problem detects alias from LiveRoutingTable without router.routes.
    problem = experiment_control._canonical_problem(services, "batch-chat-alias", "source_model")
    assert problem is not None and "batch-chat" in problem
    assert experiment_control._canonical_problem(services, "batch-chat", "source_model") is None

    # live_router resolves bundle.route_table for fixed strategy (not empty services.router!).
    resolved_router = live_router(
        services.router,
        services.model_router_registry,
        "shadow-target",
        live_table=services.live_routing_table,
    )
    assert resolved_router is not None
    shadow_bundle = services.live_routing_table.resolve("shadow-target")
    assert shadow_bundle is not None
    assert resolved_router is shadow_bundle.route_table

    # plan_engine in router mode uses bundle.route_table even with cleared mirrors.
    now = datetime.now(UTC)
    exp = Experiment(
        experiment_id="exp-live-table",
        name="Live table test",
        version=1,
        state="running",
        source_model="batch-chat",
        rate=1.0,
        sample_by="request",
        salt="s" * 16,
        variant=EngineVariant(target=EngineTarget(mode="router", model="shadow-target")),
        filters=ExperimentFilters(surfaces=["chat"]),
        caps=ExperimentCaps(max_in_flight=2, timeout_s=5.0, daily_budget_usd=10.0),
        expires_at=now + timedelta(days=1),
        created_at=now,
        created_by="admin",
        updated_at=now,
        updated_by="admin",
    )
    inv_after = await load_inventory(services.router, fake_store, app_services=services)
    from serving.experiments.variants import RequestNeeds, check_variant

    check = check_variant(services.router, exp, inv_after, text_storage=False)
    assert check.problem is None
    plan = plan_engine(
        exp,
        check,
        "unit-1",
        RequestNeeds(),
        router=services.router,
        registry=services.model_router_registry,
        live_table=services.live_routing_table,
    )
    assert plan.decline is None
    assert plan.router is shadow_bundle.route_table

    # ExperimentRunner.refresh_inventory reads LiveRoutingTable (not empty/poisoned router.routes).
    live_svcs = LiveServices(
        router=services.router,
        visibility=None,
        pricing_lookup=None,
        response_store=None,
        runtime_settings=None,
        live_routing_table=services.live_routing_table,
    )
    runner = ExperimentRunner(
        resolver=SimpleNamespace(
            experiments_for_model=lambda *_a, **_kw: [], list_records=lambda: {}
        ),
        store=SimpleNamespace(persist_text=False, keeps_text=lambda _s: False),
        runtime_settings=None,
        live=live_svcs,
        model_router_registry=services.model_router_registry,
        op_store=fake_store,
    )
    await runner.refresh_inventory()
    assert runner._inventory is not None
    assert "batch-chat" in runner._inventory.routes
    assert "ghost-research-model" not in runner._inventory.routes

    # Retiring shadow-target removes it from Research /targets and live_router immediately.
    await reconciler.retire_catalog_model_and_cleanup_visibility("shadow-target", op_store=op_store)
    await reconciler.live_table.await_drain_tasks()
    assert (
        live_router(
            services.router,
            services.model_router_registry,
            "shadow-target",
            live_table=services.live_routing_table,
        )
        is None
    )
    targets_after = await research.research_targets(services=services, op_store=fake_store)
    assert not any(t.model == "shadow-target" for t in targets_after.targets)
