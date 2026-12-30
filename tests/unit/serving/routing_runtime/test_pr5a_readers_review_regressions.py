"""Deterministic regressions for read-only routing views, alias ownership, and admission."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient

from routing.model_selection import RequestFeatures, TurnKind, parse_auto_config
from routing.routers import FixedRouter, RouteConfig
from serving import auto_mode as auto_mode_mod
from serving.adapters.base import ModelConfig
from serving.batch.interactive_load import INTERACTIVE_LOAD
from serving.batch.targets import AdmissionContext, ItemRejected, admit_item
from serving.config.batch_routes import BATCH_ROUTE_UNAVAILABLE, batch_route_available
from serving.routing_runtime import view as view_mod
from serving.routing_runtime.bundle import PublishedModelBundle
from serving.routing_runtime.checkout import checkout_embedding_model, checkout_model
from serving.routing_runtime.seeding import capture_catalog_inputs
from serving.routing_runtime.snapshot import SnapshotStamp
from serving.routing_runtime.view import (
    resolve_readonly_model_view,
    resolve_readonly_routing_snapshot,
)
from serving.servers import concurrency
from serving.servers.deps import (
    get_model_visibility_resolver,
    get_operational_store,
    get_router,
)
from serving.servers.embedding_fallback import FallbackEmbeddingAdapter
from serving.servers.routers import (
    completions_cost,
    embeddings as embeddings_router,
    internal_lookups,
)
from serving.servers.routers.completions_cost import PricingLookup
from serving.servers.routers.internal_auth import ENV_DISPATCH_TOKEN
from serving.servers.routers.routing_info import RoutingInfo
from serving.spend_ledger import SpendCheck
from serving.storage.batch_store import TARGET_CHAT, TARGET_EMBEDDINGS
from serving.utils import context as req_ctx
from tests.fixtures.routing_runtime import (
    KEY,
    ControlledAdapter,
    bind_versioned_reconciler,
    make_default_world,
    seed_cloud_candidate,
)

pytestmark = pytest.mark.unit

_DISPATCH_TOKEN = "dispatch-secret-readers-review-0123456789"
_INTERNAL_AUTH = {"Authorization": f"Bearer {_DISPATCH_TOKEN}"}


def _make_adapter(
    model_id: str,
    route_id: str,
    port: int,
    *,
    provider: str = "openai_compat",
    deployment_type: str = "provider_api",
    model_type: str = "chat",
    pricing: dict[str, str] | None = None,
    pricing_schedule: dict[str, Any] | None = None,
) -> ControlledAdapter:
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
        pricing_schedule=pricing_schedule,
        context_length=8192,
        max_output_length=1024,
        supports_tools=True,
        route_metadata={
            "route_id": route_id,
            "upstream_provider": provider,
            "route_provider": provider,
            "key_provider": provider,
            "adapter_kind": "openai_compat",
        },
    )
    return ControlledAdapter(cfg)


def _build_bundle(
    services: Any,
    model_id: str,
    adapter: ControlledAdapter,
    *,
    aliases: tuple[str, ...] = (),
    revision: int = 1,
) -> PublishedModelBundle:
    route = RouteConfig(
        adapters=[(adapter, 1.0)],
        canonical_model_id=model_id,
        required_role="free",
    )
    table = FixedRouter(dispatch_gate=services.security_gate)
    table.register_route(model_id, [(adapter, 1.0)], aliases=list(aliases), required_role="free")
    return PublishedModelBundle(
        model_id=model_id,
        model_type="chat",
        origin="runtime",
        aliases=aliases,
        required_role="free",
        strategy="fixed",
        stamp=SnapshotStamp(
            epoch="0123456789abcdef",
            model_revision=revision,
            provider_revision=1,
            routewise_defaults_revision=0,
        ),
        endpoints=(),
        route=route,
        route_table=table,
        router=table,
    )


def _make_post_request(app: FastAPI, payload: dict[str, Any], *, surface: str = "chat") -> Request:
    raw_body = json.dumps(payload).encode("utf-8")

    async def _receive() -> dict[str, Any]:
        return {"type": "http.request", "body": raw_body, "more_body": False}

    @concurrency.estimated_as(surface)
    async def _dummy_endpoint() -> None:
        return None

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/chat/completions",
        "headers": [(b"content-type", b"application/json")],
        "app": app,
        "route": SimpleNamespace(endpoint=_dummy_endpoint),
    }
    request = Request(scope, _receive)
    request._body = raw_body  # type: ignore[attr-defined]
    request._json = payload  # type: ignore[attr-defined]
    return request


# ---------------------------------------------------------------------------
# Canonical ID priority over colliding aliases
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("publish_order", ["A_then_B", "B_then_A"])
async def test_canonical_id_priority_over_alias_collision(
    monkeypatch: pytest.MonkeyPatch,
    publish_order: str,
) -> None:
    """Single-model view, readonly snapshot, concurrency, Auto, Batch, and checkout all prefer
    canonical ID over a colliding alias in both publish orders, while /internal/model-catalog
    continues to refuse ambiguity with 503.
    """
    monkeypatch.setenv(ENV_DISPATCH_TOKEN, _DISPATCH_TOKEN)
    services, db, _op_store, _ = make_default_world()
    bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
    )

    # Model A: cheap, concurrency-exempt, self-hosted (batch allowed by default).
    ep_a = _make_adapter(
        "model-a",
        "local-a",
        14101,
        provider="local-vllm",
        deployment_type="self_hosted",
        pricing={"prompt": "1.0", "completion": "2.0"},
    )
    # Model B with colliding alias "model-a": expensive, NOT exempt, cloud (batch disallowed).
    ep_b = _make_adapter(
        "model-b",
        "cloud-b",
        14102,
        provider="cloud-prov",
        deployment_type="provider_api",
        pricing={"prompt": "100.0", "completion": "200.0"},
    )

    bundle_a = _build_bundle(services, "model-a", ep_a, aliases=("alias-a",), revision=1)
    bundle_b = _build_bundle(services, "model-b", ep_b, aliases=("model-a",), revision=2)
    if publish_order == "A_then_B":
        services.live_routing_table.publish(bundle_a, services=services)
        services.live_routing_table.publish(bundle_b, services=services)
    else:
        services.live_routing_table.publish(bundle_b, services=services)
        services.live_routing_table.publish(bundle_a, services=services)

    # 1. Single-model lookup and full readonly snapshot both resolve canonical model-a.
    single_view = resolve_readonly_model_view(services, "model-a", services.router)
    assert single_view is not None
    assert single_view.model_id == "model-a"

    snapshot = resolve_readonly_routing_snapshot(services, services.router)
    assert snapshot is not None
    snap_view = snapshot.resolve_model("model-a")
    assert snap_view is not None
    assert snap_view.model_id == "model-a"
    chat_entries = dict(snapshot.chat_entries())
    assert chat_entries["model-a"].model_id == "model-a"

    # 2. Execution checkout acquires canonical model-a.
    execution = checkout_model("model-a", router_exec=services.router, app_services=services)
    try:
        assert execution.route is not None
        assert execution.bundle is not None
        assert execution.bundle.model_id == "model-a"
    finally:
        execution.release()

    # 3. Concurrency canonicalization, exemption, and spend estimate match canonical model-a.
    lookup = concurrency._make_model_view_lookup(services, services.router)
    assert lookup is not None
    assert (
        concurrency.canonical_model_id(
            "model-a",
            router=services.router,
            embedding_adapters={},
            model_view_lookup=lookup,
        )
        == "model-a"
    )
    assert (
        concurrency.canonical_model_id(
            "model-a",
            router=services.router,
            embedding_adapters={},
            model_view_lookup=snapshot.resolve_model,
        )
        == "model-a"
    )

    payload = {
        "model": "model-a",
        "messages": [{"role": "user", "content": "hello " * 100}],
        "max_tokens": 500,
    }
    body = json.dumps(payload).encode("utf-8")
    cost_a_expected = concurrency.request_cost_estimate(
        body,
        payload,
        ["alias-a"],
        surface="chat",
        router=services.router,
        embedding_adapters={},
        model_view_lookup=lookup,
    )
    cost_b_expected = concurrency.request_cost_estimate(
        body,
        payload,
        ["model-b"],
        surface="chat",
        router=services.router,
        embedding_adapters={},
        model_view_lookup=lookup,
    )
    assert cost_b_expected > cost_a_expected * 10

    cost_via_lookup = concurrency.request_cost_estimate(
        body,
        payload,
        ["model-a"],
        surface="chat",
        router=services.router,
        embedding_adapters={},
        model_view_lookup=lookup,
    )
    cost_via_snapshot = concurrency.request_cost_estimate(
        body,
        payload,
        ["model-a"],
        surface="chat",
        router=services.router,
        embedding_adapters={},
        model_view_lookup=snapshot.resolve_model,
    )
    assert cost_via_lookup == pytest.approx(cost_a_expected)
    assert cost_via_snapshot == pytest.approx(cost_a_expected)

    # 4. AutoMode resolves canonical model-a via both snapshot and model_view_lookup.
    auto_cfg = parse_auto_config(
        {
            "default_profile": "std",
            "profiles": {"std": {"candidates": [{"model": "model-a"}]}},
        }
    )
    auto_mode = auto_mode_mod.AutoMode(auto_cfg)
    reach_snap = await auto_mode.reachable(
        "auto",
        services.router,
        {"role": "free"},
        None,
        app_services=services,
        routing_snapshot=snapshot,
    )
    reach_lookup = await auto_mode.reachable(
        "auto",
        services.router,
        {"role": "free"},
        None,
        app_services=services,
        model_view_lookup=lookup,
    )
    assert reach_snap["model-a"].canonical == "model-a"
    assert reach_lookup["model-a"].canonical == "model-a"

    sel, auto_exec = await auto_mode.select_with_checkout(
        "auto",
        RequestFeatures(prompt_tokens=10, turn=TurnKind.NEW_TURN),
        router_exec=services.router,
        user_ctx={"role": "free"},
        visibility_resolver=None,
        session=None,
        app_services=services,
    )
    try:
        assert sel.model_id == "model-a"
        assert auto_exec.bundle is not None
        assert auto_exec.bundle.model_id == "model-a"
    finally:
        auto_exec.release()

    # 5. Batch admission resolves canonical self-hosted model-a (not cloud-only model-b).
    ctx = AdmissionContext.from_services(
        {"role": "free"},
        services=services,
        router_exec=services.router,
        visibility_resolver=None,
    )
    batch_canonical = await admit_item(
        TARGET_CHAT,
        {"model": "model-a", "messages": [{"role": "user", "content": "hi"}]},
        ctx,
    )
    assert batch_canonical == "model-a"

    # 6. /internal/model-catalog STILL refuses the ambiguous catalog with 503.
    class _FakeStore:
        async def get_user_by_id(self, user_id: str) -> dict[str, Any] | None:
            return {"id": user_id, "role": "free", "status": "active", "email": "u@test"}

        async def get_quota_context_for_user(self, _user_id: str) -> list[dict[str, Any]]:
            return []

    app = FastAPI()
    app.state.services = services
    app.include_router(internal_lookups.router)
    app.dependency_overrides[get_operational_store] = lambda: _FakeStore()
    app.dependency_overrides[get_router] = lambda: services.router
    app.dependency_overrides[get_model_visibility_resolver] = lambda: None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp_503 = await client.get(
            "/internal/model-catalog?user_id=u-free", headers=_INTERNAL_AUTH
        )
        assert resp_503.status_code == 503
        assert resp_503.json()["detail"]["error"]["type"] == "ambiguous_model_catalog"

    # 7. After retiring model-a, single-model view, snapshot, and checkout stay aligned (refused).
    services.live_routing_table.retire("model-a", services=services)
    assert resolve_readonly_model_view(services, "model-a", services.router) is None
    post_snap = resolve_readonly_routing_snapshot(services, services.router)
    assert post_snap is not None
    assert post_snap.resolve_model("model-a") is None
    retired_exec = checkout_model("model-a", router_exec=services.router, app_services=services)
    try:
        assert retired_exec.route is None
        assert retired_exec.bundle is None
    finally:
        retired_exec.release()


# ---------------------------------------------------------------------------
# Spend reservation refresh across async admission waits
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_spend_reservation_refreshes_across_async_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Republishing cheap V1 -> expensive V2 while is_exempt awaits must reserve V2's price,
    while an unchanged publication reuses the cached view without re-projecting.
    """
    services, db, _op_store, _ = make_default_world()
    bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
    )

    ep_v1 = _make_adapter(
        "hot-model",
        "ep-v1",
        14201,
        pricing={"prompt": "1.0", "completion": "2.0"},
    )
    ep_v2 = _make_adapter(
        "hot-model",
        "ep-v2",
        14202,
        pricing={"prompt": "100.0", "completion": "200.0"},
    )
    bundle_v1 = _build_bundle(services, "hot-model", ep_v1, revision=1)
    bundle_v2 = _build_bundle(services, "hot-model", ep_v2, revision=2)
    services.live_routing_table.publish(bundle_v1, services=services)

    app = FastAPI()
    app.state.services = services
    payload = {
        "model": "hot-model",
        "messages": [{"role": "user", "content": "hello " * 100}],
        "max_tokens": 500,
    }
    raw_body = json.dumps(payload).encode("utf-8")

    v1_cost = concurrency.request_cost_estimate(
        raw_body,
        payload,
        ["hot-model"],
        surface="chat",
        router=services.router,
        embedding_adapters={},
        model_view_lookup=resolve_readonly_routing_snapshot(
            services, services.router
        ).resolve_model,
    )

    # Compute V2's expected cost by projecting V2 directly on a temporary snapshot? Or compute after swap.
    reserved_amounts: list[float] = []

    class _RecordingSpendCheck(SpendCheck):
        async def reserve(self, amount: float, *, operation: str = "request") -> tuple[Any, Any]:
            reserved_amounts.append(float(amount))
            return SimpleNamespace(charge=None, release=lambda: None), None

    spend_check = _RecordingSpendCheck(
        ledger=None,
        user_id="u-hot",
        key_id=None,
        read_at=0.0,
        account_quota_usd=1000.0,
        account_spent_usd=0.0,
    )

    class _BlockingConcurrencyResolver:
        def __init__(self, entered: asyncio.Event, proceed: asyncio.Event) -> None:
            self.entered = entered
            self.proceed = proceed

        async def is_exempt(self, canonical: str) -> bool:
            assert canonical == "hot-model"
            self.entered.set()
            await asyncio.wait_for(self.proceed.wait(), timeout=5.0)
            return False

    class _DummyLimiter:
        async def try_acquire(self, *_args: Any, **_kwargs: Any) -> tuple[bool, int, str]:
            return True, 10, "free"

        def release(self, *_args: Any, **_kwargs: Any) -> None:
            return None

    # --- Subcase A: Republish V1 -> V2 during async is_exempt wait ---
    entered = asyncio.Event()
    proceed = asyncio.Event()
    resolver = _BlockingConcurrencyResolver(entered, proceed)
    user_ctx = {
        "user_id": "u-hot",
        "role": "free",
        "spend_check": spend_check,
    }
    req = _make_post_request(app, payload, surface="chat")

    async def _run_admission() -> str:
        gen = concurrency.enforce_user_concurrency(
            req,
            user=user_ctx,
            limiter=_DummyLimiter(),  # type: ignore[arg-type]
            router=services.router,
            concurrency_resolver=resolver,
            embedding_adapters={},
        )
        await gen.__anext__()
        # Simulate checkout right after admission completes.
        exec_bound = checkout_model("hot-model", router_exec=services.router, app_services=services)
        assert exec_bound.bundle is not None
        served_rev = exec_bound.bundle.stamp.model_revision
        exec_bound.release()
        await gen.aclose()
        return str(served_rev)

    task = asyncio.create_task(_run_admission())
    await asyncio.wait_for(entered.wait(), timeout=5.0)
    # Hot-republish V2 (expensive) while the request is waiting inside is_exempt().
    services.live_routing_table.publish(bundle_v2, services=services)
    v2_cost = concurrency.request_cost_estimate(
        raw_body,
        payload,
        ["hot-model"],
        surface="chat",
        router=services.router,
        embedding_adapters={},
        model_view_lookup=resolve_readonly_routing_snapshot(
            services, services.router
        ).resolve_model,
    )
    assert v2_cost > v1_cost * 10
    proceed.set()
    served_rev = await asyncio.wait_for(task, timeout=5.0)

    assert served_rev == "2"
    assert len(reserved_amounts) == 1
    assert reserved_amounts[0] == pytest.approx(v2_cost)

    # --- Subcase B: No republish during wait -> _project_bundle runs only once ---
    project_calls = 0
    orig_project = view_mod._project_bundle

    def _counting_project(*args: Any, **kwargs: Any) -> Any:
        nonlocal project_calls
        project_calls += 1
        return orig_project(*args, **kwargs)

    monkeypatch.setattr(view_mod, "_project_bundle", _counting_project)
    entered2 = asyncio.Event()
    proceed2 = asyncio.Event()
    proceed2.set()
    resolver2 = _BlockingConcurrencyResolver(entered2, proceed2)
    req2 = _make_post_request(app, payload, surface="chat")
    gen2 = concurrency.enforce_user_concurrency(
        req2,
        user=user_ctx,
        limiter=_DummyLimiter(),  # type: ignore[arg-type]
        router=services.router,
        concurrency_resolver=resolver2,
        embedding_adapters={},
    )
    await gen2.__anext__()
    await gen2.aclose()
    assert project_calls == 1


# ---------------------------------------------------------------------------
# Batch Embedding active_endpoints parity with executable chain
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_batch_embedding_matches_executable_chain() -> None:
    """Zero-weight or disabled local embedding routes must not pass Batch admission when
    only non-batch cloud endpoints remain executable; restoring local re-admits Batch.
    """
    services, db, op_store, _ = make_default_world()
    local_emb = _make_adapter(
        "emb-batch",
        "emb-local",
        14301,
        model_type="embedding",
        provider="local-vllm",
        deployment_type="self_hosted",
        pricing={"prompt": "0.1", "completion": "0"},
    )
    cloud_emb = _make_adapter(
        "emb-batch",
        "emb-cloud",
        14302,
        model_type="embedding",
        provider="cloud-prov",
        deployment_type="provider_api",
        pricing={"prompt": "0.5", "completion": "0"},
    )
    fallback = FallbackEmbeddingAdapter(
        [local_emb, cloud_emb],
        dispatch_gate=services.security_gate,
        model_id="emb-batch",
    )
    services.router.register_embedding_route(
        "emb-batch",
        [(local_emb, 1.0), (cloud_emb, 1.0)],
        required_role="free",
    )
    services.embedding_adapters = {"emb-batch": fallback}

    from serving.routing_runtime.seeding import capture_catalog_inputs

    catalog_inputs = capture_catalog_inputs(
        services.router,
        embedding_adapters=services.embedding_adapters,
        model_router_registry=services.model_router_registry,
    )
    reconciler = bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
        catalog_inputs=catalog_inputs,
    )

    emb_item = {"model": "emb-batch", "input": "embed this text"}

    # Subcase A: local route weight overridden to 0.0 -> only cloud_emb is executable.
    db.weights[("emb-batch", "emb-batch:emb-local")] = 0.0
    db.bump("emb-batch")
    bundle_zero = await reconciler.reconcile_model("emb-batch", op_store=op_store)
    assert bundle_zero is not None
    assert (
        embeddings_router.batch_embedding_adapter(
            bundle_zero.embedding_adapter, "emb-batch", bundle_zero.route_table
        )
        is None
    )

    view_zero = resolve_readonly_model_view(services, "emb-batch", services.router)
    assert view_zero is not None
    assert [ep.endpoint_id for ep in view_zero.active_endpoints] == ["emb-batch:emb-cloud"]
    assert len(view_zero.endpoints) == 2
    assert batch_route_available(services, "emb-batch", embeddings=True) is False
    ctx_zero = AdmissionContext.from_services(
        {"role": "free"},
        services=services,
        router_exec=services.router,
        visibility_resolver=None,
    )
    with pytest.raises(ItemRejected) as exc_zero:
        await admit_item(TARGET_EMBEDDINGS, emb_item, ctx_zero)
    assert exc_zero.value.code == BATCH_ROUTE_UNAVAILABLE
    assert exc_zero.value.status == 400

    # Subcase B: local route weight restored to 1.0 but disabled=True -> still refused.
    db.weights.pop(("emb-batch", "emb-batch:emb-local"), None)
    db.route_states[("emb-batch", "emb-local")] = (True, False)
    db.bump("emb-batch")
    bundle_dis = await reconciler.reconcile_model("emb-batch", op_store=op_store)
    assert bundle_dis is not None
    assert (
        embeddings_router.batch_embedding_adapter(
            bundle_dis.embedding_adapter, "emb-batch", bundle_dis.route_table
        )
        is None
    )

    view_dis = resolve_readonly_model_view(services, "emb-batch", services.router)
    assert view_dis is not None
    assert [ep.endpoint_id for ep in view_dis.active_endpoints] == ["emb-batch:emb-cloud"]
    assert batch_route_available(services, "emb-batch", embeddings=True) is False
    ctx_dis = AdmissionContext.from_services(
        {"role": "free"},
        services=services,
        router_exec=services.router,
        visibility_resolver=None,
    )
    with pytest.raises(ItemRejected) as exc_dis:
        await admit_item(TARGET_EMBEDDINGS, emb_item, ctx_dis)
    assert exc_dis.value.code == BATCH_ROUTE_UNAVAILABLE
    assert exc_dis.value.status == 400

    # Subcase C: local route restored (enabled, weight=1.0) -> admitted and executable.
    db.route_states.pop(("emb-batch", "emb-local"), None)
    db.bump("emb-batch")
    bundle_ok = await reconciler.reconcile_model("emb-batch", op_store=op_store)
    assert bundle_ok is not None
    assert (
        embeddings_router.batch_embedding_adapter(
            bundle_ok.embedding_adapter, "emb-batch", bundle_ok.route_table
        )
        is not None
    )
    view_ok = resolve_readonly_model_view(services, "emb-batch", services.router)
    assert view_ok is not None
    assert [ep.endpoint_id for ep in view_ok.active_endpoints] == [
        "emb-batch:emb-local",
        "emb-batch:emb-cloud",
    ]
    assert batch_route_available(services, "emb-batch", embeddings=True) is True
    ctx_ok = AdmissionContext.from_services(
        {"role": "free"},
        services=services,
        router_exec=services.router,
        visibility_resolver=None,
    )
    assert await admit_item(TARGET_EMBEDDINGS, emb_item, ctx_ok) == "emb-batch"


# ---------------------------------------------------------------------------
# PricingLookup static pricing cache hit, invalidation, and dynamic schedule
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pricing_lookup_static_cache_and_invalidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Static fallback pricing hits cache across calls, avoids double projection in for_routing,
    invalidates on model republish, and keeps dynamic scheduled pricing live (uncached).
    """
    services, db, _op_store, _ = make_default_world()
    bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
    )

    ep_v1 = _make_adapter(
        "priced-chat",
        "ep-1",
        14401,
        provider="chutes",
        pricing={"prompt": "2.0", "completion": "6.0"},
    )
    bundle_v1 = _build_bundle(services, "priced-chat", ep_v1, revision=1)
    services.live_routing_table.publish(bundle_v1, services=services)

    lookup = PricingLookup(router=services.router, live_table=services.live_routing_table)
    routing = RoutingInfo(
        request_id="req-static-1",
        model="priced-chat",
        provider="chutes",
        base_url="http://127.0.0.1:14401/v1",
        endpoint_id="priced-chat:ep-1",
        extra={},
    )

    eff_calls = 0
    orig_eff = completions_cost.effective_pricing

    def _counting_eff(cfg: Any) -> dict[str, str]:
        nonlocal eff_calls
        eff_calls += 1
        return orig_eff(cfg)

    walk_calls = 0
    orig_walk = lookup._walk_routes_for_pricing_config

    def _counting_walk(info: RoutingInfo) -> Any:
        nonlocal walk_calls
        walk_calls += 1
        return orig_walk(info)

    monkeypatch.setattr(completions_cost, "effective_pricing", _counting_eff)
    monkeypatch.setattr(lookup, "_walk_routes_for_pricing_config", _counting_walk)

    # First call: computes static pricing in a single walk (not two).
    p1 = lookup.for_routing(routing)
    assert p1 is not None
    assert p1.prompt_price == pytest.approx(2.0)
    assert p1.completion_price == pytest.approx(6.0)
    assert eff_calls == 1
    assert walk_calls == 1

    # Second call on the same generation: hits static cache without calling effective_pricing again.
    p2 = lookup.for_routing(routing)
    assert p2 == p1
    assert eff_calls == 1
    raw2 = lookup.raw_dict_for_routing(routing)
    assert raw2 == {"prompt": "2.0", "completion": "6.0"}
    assert eff_calls == 1

    # Republish V2 with new static pricing -> generation changes, cache invalidates immediately.
    ep_v2 = _make_adapter(
        "priced-chat",
        "ep-1",
        14401,
        provider="chutes",
        pricing={"prompt": "5.0", "completion": "15.0"},
    )
    bundle_v2 = _build_bundle(services, "priced-chat", ep_v2, revision=2)
    services.live_routing_table.publish(bundle_v2, services=services)

    p3 = lookup.for_routing(routing)
    assert p3 is not None
    assert p3.prompt_price == pytest.approx(5.0)
    assert p3.completion_price == pytest.approx(15.0)
    assert eff_calls == 2
    assert lookup.raw_dict_for_routing(routing) == {"prompt": "5.0", "completion": "15.0"}
    assert eff_calls == 2

    # Dynamic scheduled pricing must stay live (never cached).
    ep_dyn = _make_adapter(
        "dyn-chat",
        "ep-dyn",
        14402,
        provider="chutes",
        pricing={"prompt": "1.0", "completion": "2.0"},
        pricing_schedule={
            "effective_at": "2026-01-01T00:00:00Z",
            "timezone": "UTC",
            "default": {"prompt": "1.0", "completion": "2.0"},
            "windows": [
                {
                    "start": "00:00",
                    "end": "23:59",
                    "pricing": {"prompt": "9.0", "completion": "18.0"},
                }
            ],
        },
    )
    bundle_dyn = _build_bundle(services, "dyn-chat", ep_dyn, revision=1)
    services.live_routing_table.publish(bundle_dyn, services=services)
    dyn_routing = RoutingInfo(
        request_id="req-dyn-1",
        model="dyn-chat",
        provider="chutes",
        base_url="http://127.0.0.1:14402/v1",
        endpoint_id="dyn-chat:ep-dyn",
        extra={},
    )
    schedule_prices = iter(
        [
            {"prompt": "1.0", "completion": "2.0"},
            {"prompt": "9.0", "completion": "18.0"},
        ]
    )
    monkeypatch.setattr(completions_cost, "effective_pricing", lambda _cfg: next(schedule_prices))
    dyn_p1 = lookup.for_routing(dyn_routing)
    dyn_p2 = lookup.for_routing(dyn_routing)
    assert dyn_p1 is not None and dyn_p1.prompt_price == pytest.approx(1.0)
    assert dyn_p2 is not None and dyn_p2.prompt_price == pytest.approx(9.0)


# ---------------------------------------------------------------------------
# Colliding-alias republish/retire protection and retirement non-resurrection
# ---------------------------------------------------------------------------


def _build_embedding_bundle(
    services: Any,
    model_id: str,
    adapter: ControlledAdapter,
    *,
    aliases: tuple[str, ...] = (),
    revision: int = 1,
) -> PublishedModelBundle:
    route = RouteConfig(
        adapters=[(adapter, 1.0)],
        canonical_model_id=model_id,
        required_role="free",
    )
    table = FixedRouter(dispatch_gate=services.security_gate)
    table.register_embedding_route(
        model_id, [(adapter, 1.0)], aliases=list(aliases), required_role="free"
    )
    return PublishedModelBundle(
        model_id=model_id,
        model_type="embedding",
        origin="runtime",
        aliases=aliases,
        required_role="free",
        strategy="fixed",
        stamp=SnapshotStamp(
            epoch="0123456789abcdef",
            model_revision=revision,
            provider_revision=1,
            routewise_defaults_revision=0,
        ),
        endpoints=(),
        route=route,
        route_table=table,
        router=table,
        embedding_adapter=adapter,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("canonical_kind", ["chat", "embedding"])
@pytest.mark.parametrize("publish_order", ["A_then_B", "B_then_A"])
async def test_republish_or_retire_colliding_alias_preserves_canonical_chat_and_embedding(
    canonical_kind: str,
    publish_order: str,
) -> None:
    """Republishing (keeping or renaming alias) or retiring B whose alias collides with
    canonical A must never drop A's route, lease, embedding adapter, or views in either order.
    """
    services, db, _op_store, _ = make_default_world()
    bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
    )

    if canonical_kind == "embedding":
        ep_a = _make_adapter(
            "model-a",
            "emb-a",
            14501,
            provider="local-vllm",
            deployment_type="self_hosted",
            model_type="embedding",
        )
        bundle_a = _build_embedding_bundle(
            services, "model-a", ep_a, aliases=("alias-a",), revision=1
        )
    else:
        ep_a = _make_adapter(
            "model-a",
            "chat-a",
            14501,
            provider="local-vllm",
            deployment_type="self_hosted",
        )
        bundle_a = _build_bundle(services, "model-a", ep_a, aliases=("alias-a",), revision=1)

    def _make_bundle_b(revision: int, aliases: tuple[str, ...]) -> PublishedModelBundle:
        ep_b = _make_adapter(
            "model-b",
            f"cloud-b-{revision}",
            14510 + revision,
            provider="cloud-prov",
            deployment_type="provider_api",
        )
        return _build_bundle(services, "model-b", ep_b, aliases=aliases, revision=revision)

    bundle_b_v1 = _make_bundle_b(2, ("model-a",))
    if publish_order == "A_then_B":
        services.live_routing_table.publish(bundle_a, services=services)
        services.live_routing_table.publish(bundle_b_v1, services=services)
    else:
        services.live_routing_table.publish(bundle_b_v1, services=services)
        services.live_routing_table.publish(bundle_a, services=services)

    def _assert_canonical_a_intact(stage: str) -> None:
        assert services.live_routing_table.resolve("model-a") is bundle_a, stage
        acq_bundle, acq_lease = services.live_routing_table.acquire("model-a")
        try:
            assert acq_bundle is bundle_a, stage
            assert acq_lease is not None, stage
        finally:
            if acq_lease is not None:
                acq_lease.release()

        single = resolve_readonly_model_view(services, "model-a", services.router)
        assert single is not None and single.model_id == "model-a", stage
        snap = resolve_readonly_routing_snapshot(services, services.router)
        assert snap is not None
        snap_view = snap.resolve_model("model-a")
        assert snap_view is not None and snap_view.model_id == "model-a", stage

        lookup = concurrency._make_model_view_lookup(services, services.router)
        assert lookup is not None
        assert (
            concurrency.canonical_model_id(
                "model-a",
                router=services.router,
                embedding_adapters=services.embedding_adapters,
                model_view_lookup=lookup,
            )
            == "model-a"
        ), stage

        if canonical_kind == "embedding":
            execution = checkout_embedding_model(
                "model-a",
                router_exec=services.router,
                embedding_adapters=services.embedding_adapters,
                app_services=services,
            )
            try:
                assert execution.bundle is bundle_a, stage
                assert execution._lease is not None, stage
                assert bundle_a.active_leases == 1, stage
                assert execution.route is bundle_a.route, stage
                assert execution.embedding_adapter is bundle_a.embedding_adapter, stage
            finally:
                execution.release()
            assert bundle_a.active_leases == 0, stage
        else:
            execution = checkout_model(
                "model-a",
                router_exec=services.router,
                app_services=services,
            )
            try:
                assert execution.bundle is bundle_a, stage
                assert execution._lease is not None, stage
                assert bundle_a.active_leases == 1, stage
                assert execution.route is bundle_a.route, stage
            finally:
                execution.release()
            assert bundle_a.active_leases == 0, stage

    _assert_canonical_a_intact("initial")

    # 1. Republish B keeping colliding alias "model-a".
    services.live_routing_table.publish(_make_bundle_b(3, ("model-a",)), services=services)
    _assert_canonical_a_intact("republish_b_keep_alias")

    # 2. Republish B renaming colliding alias to a non-colliding alias.
    services.live_routing_table.publish(_make_bundle_b(4, ("model-b-renamed",)), services=services)
    _assert_canonical_a_intact("republish_b_rename_alias")

    # 3. Republish B with colliding alias again, then retire B via live_routing_table.retire.
    services.live_routing_table.publish(_make_bundle_b(5, ("model-a",)), services=services)
    services.live_routing_table.retire("model-b", services=services)
    _assert_canonical_a_intact("retire_b")

    # 4. Republish B with colliding alias again, then retire B via reconciler.tombstone_model_fail_closed.
    services.live_routing_table.publish(_make_bundle_b(6, ("model-a",)), services=services)
    services.routing_reconciler.tombstone_model_fail_closed("model-b")
    _assert_canonical_a_intact("tombstone_b")


@pytest.mark.asyncio
@pytest.mark.parametrize("republish_via", ["direct_publish", "reconciler"])
async def test_retired_canonical_not_resurrected_by_republishing_colliding_alias(
    monkeypatch: pytest.MonkeyPatch,
    republish_via: str,
) -> None:
    """Retiring canonical A and then republishing B (which still declares alias A) must not
    resurrect A on resolve/acquire/checkout/views/admission until A itself is republished.
    """
    monkeypatch.setenv(ENV_DISPATCH_TOKEN, _DISPATCH_TOKEN)
    services, db, op_store, _ = make_default_world()
    bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
    )

    ep_a = _make_adapter(
        "model-a",
        "local-a",
        14601,
        provider="local-vllm",
        deployment_type="self_hosted",
    )
    ep_b_v1 = _make_adapter(
        "model-b",
        "cloud-b-1",
        14602,
        provider="cloud-prov",
        deployment_type="provider_api",
    )
    ep_b_v2 = _make_adapter(
        "model-b",
        "cloud-b-2",
        14603,
        provider="cloud-prov",
        deployment_type="provider_api",
    )

    bundle_a_v1 = _build_bundle(services, "model-a", ep_a, aliases=("alias-a",), revision=1)
    bundle_b_v1 = _build_bundle(services, "model-b", ep_b_v1, aliases=("model-a",), revision=2)
    bundle_b_v2 = _build_bundle(services, "model-b", ep_b_v2, aliases=("model-a",), revision=3)

    services.live_routing_table.publish(bundle_a_v1, services=services)
    services.live_routing_table.publish(bundle_b_v1, services=services)

    # Retire canonical A, then republish B which still carries colliding alias "model-a".
    services.live_routing_table.retire("model-a", services=services)
    services.live_routing_table.publish(bundle_b_v2, services=services)

    # Retired "model-a" must remain refused everywhere (never resurrected as alias -> B).
    assert services.live_routing_table.is_model_retired("model-a") is True
    assert services.live_routing_table.resolve("model-a") is None
    acq_bundle, acq_lease = services.live_routing_table.acquire("model-a")
    try:
        assert acq_bundle is None
        assert acq_lease is None
    finally:
        if acq_lease is not None:
            acq_lease.release()

    retired_exec = checkout_model("model-a", router_exec=services.router, app_services=services)
    try:
        assert retired_exec.bundle is None
        assert retired_exec._lease is None
        assert retired_exec.route is None
    finally:
        retired_exec.release()

    assert resolve_readonly_model_view(services, "model-a", services.router) is None
    post_snap = resolve_readonly_routing_snapshot(services, services.router)
    assert post_snap is not None
    assert post_snap.resolve_model("model-a") is None

    auto_cfg = parse_auto_config(
        {
            "default_profile": "std",
            "profiles": {"std": {"candidates": [{"model": "model-a"}]}},
        }
    )
    auto_mode = auto_mode_mod.AutoMode(auto_cfg)
    lookup = concurrency._make_model_view_lookup(services, services.router)
    assert (
        await auto_mode.reachable(
            "auto",
            services.router,
            {"role": "free"},
            None,
            app_services=services,
            model_view_lookup=lookup,
        )
        == {}
    )
    ctx = AdmissionContext.from_services(
        {"role": "free"},
        services=services,
        router_exec=services.router,
        visibility_resolver=None,
    )
    with pytest.raises(ItemRejected):
        await admit_item(
            TARGET_CHAT,
            {"model": "model-a", "messages": [{"role": "user", "content": "hi"}]},
            ctx,
        )

    # Republishing A itself lifts the retirement and restores canonical A (not B).
    if republish_via == "direct_publish":
        ep_a_v2 = _make_adapter(
            "model-a",
            "local-a-2",
            14604,
            provider="local-vllm",
            deployment_type="self_hosted",
        )
        expected_a = _build_bundle(services, "model-a", ep_a_v2, aliases=("alias-a",), revision=4)
        services.live_routing_table.publish(expected_a, services=services)
    else:
        db.settings["model_router_strategy:model-a"] = "fixed"
        db.settings["model_required_role:model-a"] = "free"
        seed_cloud_candidate(db, model_id="model-a", route_id="rt-a-2", port=14605)
        db.bump("model-a")
        expected_a = await services.routing_reconciler.reconcile_model(
            "model-a", op_store=op_store, start_managed=False
        )
        assert expected_a is not None

    assert services.live_routing_table.is_model_retired("model-a") is False
    assert services.live_routing_table.resolve("model-a") is expected_a
    re_bundle, re_lease = services.live_routing_table.acquire("model-a")
    try:
        assert re_bundle is expected_a
        assert re_lease is not None
    finally:
        if re_lease is not None:
            re_lease.release()

    restored_exec = checkout_model("model-a", router_exec=services.router, app_services=services)
    try:
        assert restored_exec.bundle is expected_a
        assert restored_exec._lease is not None
        assert restored_exec.route is expected_a.route
    finally:
        restored_exec.release()

    restored_view = resolve_readonly_model_view(services, "model-a", services.router)
    assert restored_view is not None and restored_view.model_id == "model-a"
    restored_snap = resolve_readonly_routing_snapshot(services, services.router)
    assert restored_snap is not None
    snap_a = restored_snap.resolve_model("model-a")
    assert snap_a is not None and snap_a.model_id == "model-a"

    class _FakeStore:
        async def get_user_by_id(self, user_id: str) -> dict[str, Any] | None:
            return {"id": user_id, "role": "free", "status": "active", "email": "u@test"}

        async def get_quota_context_for_user(self, _user_id: str) -> list[dict[str, Any]]:
            return []

    app = FastAPI()
    app.state.services = services
    app.include_router(internal_lookups.router)
    app.dependency_overrides[get_operational_store] = lambda: _FakeStore()
    app.dependency_overrides[get_router] = lambda: services.router
    app.dependency_overrides[get_model_visibility_resolver] = lambda: None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp_503 = await client.get(
            "/internal/model-catalog?user_id=u-free", headers=_INTERNAL_AUTH
        )
        assert resp_503.status_code == 503
        assert resp_503.json()["detail"]["error"]["type"] == "ambiguous_model_catalog"


@pytest.mark.asyncio
async def test_concurrency_revalidates_slot_ownership_when_canonical_publishes_during_is_exempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When B (exempt, alias A) resolves first and canonical non-exempt A publishes while
    is_exempt(B) is blocked, admission must revalidate slot ownership against A:
    - If normal budget is full, refuse with 429 (never borrow B's exempt slot) with zero leaks.
    - If normal budget has capacity, acquire A's normal slot, reserve A's price, track
      interactive load on A, and release all slots cleanly on exit.
    """
    monkeypatch.setattr(concurrency.detached_tasks, "rejection_log", lambda coro: coro.close())

    async def _run_race(*, prefill_normal_slot: bool) -> dict[str, Any]:
        services, db, _op_store, _ = make_default_world()
        bind_versioned_reconciler(
            services,
            db,
            adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
        )
        # B is cheap & concurrency-exempt, declaring colliding alias "model-a".
        ep_b = _make_adapter(
            "model-b",
            "ep-b",
            14701,
            pricing={"prompt": "1.0", "completion": "2.0"},
        )
        # Canonical A is expensive & NOT concurrency-exempt.
        ep_a = _make_adapter(
            "model-a",
            "ep-a",
            14702,
            pricing={"prompt": "100.0", "completion": "200.0"},
        )
        bundle_b = _build_bundle(services, "model-b", ep_b, aliases=("model-a",), revision=1)
        bundle_a = _build_bundle(services, "model-a", ep_a, aliases=("alias-a",), revision=2)
        services.live_routing_table.publish(bundle_b, services=services)

        app = FastAPI()
        app.state.services = services
        payload = {
            "model": "model-a",
            "messages": [{"role": "user", "content": "hello " * 100}],
            "max_tokens": 500,
        }
        raw_body = json.dumps(payload).encode("utf-8")
        request = _make_post_request(app, payload, surface="chat")

        limiter = concurrency.UserConcurrencyLimiter(
            concurrency.static_limits_provider({"free": 1, "pro": 2, "internal": 4, "admin": 0})
        )
        user_id = "u-slot-race"
        if prefill_normal_slot:
            granted_pre, _, _ = await limiter.try_acquire(user_id, "free", False, None)
            assert granted_pre is True

        reserved_amounts: list[float] = []
        released_reservations = 0

        class _RecordingSpendCheck(SpendCheck):
            async def reserve(
                self, amount: float, *, operation: str = "request"
            ) -> tuple[Any, Any]:
                nonlocal released_reservations
                reserved_amounts.append(float(amount))

                def _release() -> None:
                    nonlocal released_reservations
                    released_reservations += 1

                return SimpleNamespace(charge=None, release=_release), None

        spend_check = _RecordingSpendCheck(
            ledger=None,
            user_id=user_id,
            key_id=None,
            read_at=0.0,
            account_quota_usd=1000.0,
            account_spent_usd=0.0,
        )
        user = {
            "user_id": user_id,
            "role": "free",
            "is_admin": False,
            "spend_check": spend_check,
        }

        entered_b_exempt = asyncio.Event()
        release_b_exempt = asyncio.Event()
        exempt_queries: list[str] = []

        class _RacingConcurrencyResolver:
            async def is_exempt(self, canonical_model: str) -> bool:
                exempt_queries.append(canonical_model)
                if canonical_model == "model-b":
                    entered_b_exempt.set()
                    await release_b_exempt.wait()
                    return True
                return False

        expected_cost_a: float | None = None

        async def _enter_and_hold() -> dict[str, Any]:
            gen = concurrency.enforce_user_concurrency(
                request=request,
                user=user,
                limiter=limiter,
                router=services.router,
                concurrency_resolver=_RacingConcurrencyResolver(),
                embedding_adapters={},
            )
            try:
                admission = await gen.__anext__()
                snapshot_during = {
                    "admitted": True,
                    "normal_in_use": limiter._slots.get(user_id).in_use
                    if user_id in limiter._slots
                    else 0,
                    "exempt_in_use": limiter._slots.get(f"{user_id}:exempt").in_use
                    if f"{user_id}:exempt" in limiter._slots
                    else 0,
                    "intake_in_use": limiter._slots.get(f"{user_id}:intake").in_use
                    if f"{user_id}:intake" in limiter._slots
                    else 0,
                    "load_a": INTERACTIVE_LOAD.in_flight("model-a"),
                    "load_b": INTERACTIVE_LOAD.in_flight("model-b"),
                    "admission_present": admission is not None,
                }
            except HTTPException as exc:
                return {"admitted": False, "status_code": exc.status_code, "detail": exc.detail}
            finally:
                await gen.aclose()
            return snapshot_during

        task = asyncio.create_task(_enter_and_hold())
        await entered_b_exempt.wait()
        # Publish canonical non-exempt A while is_exempt("model-b") is blocked.
        services.live_routing_table.publish(bundle_a, services=services)
        expected_cost_a = concurrency.request_cost_estimate(
            raw_body,
            payload,
            ["model-a"],
            surface="chat",
            router=services.router,
            embedding_adapters={},
            model_view_lookup=resolve_readonly_routing_snapshot(
                services, services.router
            ).resolve_model,
        )
        release_b_exempt.set()
        outcome = await task

        # Compute post-exit slot counts (before releasing prefill holder if any).
        post_normal = limiter._slots.get(user_id).in_use if user_id in limiter._slots else 0
        post_exempt = (
            limiter._slots.get(f"{user_id}:exempt").in_use
            if f"{user_id}:exempt" in limiter._slots
            else 0
        )
        post_intake = (
            limiter._slots.get(f"{user_id}:intake").in_use
            if f"{user_id}:intake" in limiter._slots
            else 0
        )
        if prefill_normal_slot:
            limiter.release(user_id)

        return {
            **outcome,
            "exempt_queries": exempt_queries,
            "reserved_amounts": reserved_amounts,
            "released_reservations": released_reservations,
            "expected_cost_a": expected_cost_a,
            "post_normal": post_normal,
            "post_exempt": post_exempt,
            "post_intake": post_intake,
            "post_load_a": INTERACTIVE_LOAD.in_flight("model-a"),
            "post_load_b": INTERACTIVE_LOAD.in_flight("model-b"),
        }

    # Case 1: Normal slot already full (1/1) -> must reject with 429, never borrow B's exempt slot.
    rejected = await _run_race(prefill_normal_slot=True)
    assert rejected["admitted"] is False
    assert rejected["status_code"] == 429
    assert rejected["detail"]["error"]["code"] == "concurrency_limit_exceeded"
    assert rejected["reserved_amounts"] == []
    assert rejected["post_normal"] == 1  # only the prefill holder remains
    assert rejected["post_exempt"] == 0
    assert rejected["post_intake"] == 0
    assert rejected["post_load_a"] == 0
    assert rejected["post_load_b"] == 0

    # Case 2: Normal slot available (0/1) -> acquires normal slot (not exempt), reserves A's price,
    # tracks interactive load on A, and releases all slots/reservations cleanly on exit.
    admitted = await _run_race(prefill_normal_slot=False)
    assert admitted["admitted"] is True
    assert admitted["normal_in_use"] == 1
    assert admitted["exempt_in_use"] == 0
    assert admitted["intake_in_use"] == 0
    assert admitted["load_a"] == 1
    assert admitted["load_b"] == 0
    assert len(admitted["reserved_amounts"]) == 1
    assert admitted["reserved_amounts"][0] == pytest.approx(admitted["expected_cost_a"])
    assert admitted["released_reservations"] == 1
    assert admitted["post_normal"] == 0
    assert admitted["post_exempt"] == 0
    assert admitted["post_intake"] == 0
    assert admitted["post_load_a"] == 0
    assert admitted["post_load_b"] == 0


# ---------------------------------------------------------------------------
# Explicit catalog_inputs ordering, cross-type Chat/Embedding seeding, normal
# alias restoration on republish, and ownership-checked alias retirement
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("a_kind", ["chat", "embedding"])
@pytest.mark.parametrize("input_order", ["A_then_B", "B_then_A"])
@pytest.mark.parametrize("seed_eager", [True, False])
async def test_explicit_catalog_inputs_orders_and_cross_type_embedding(
    a_kind: str,
    input_order: str,
    seed_eager: bool,
) -> None:
    """Explicit catalog_inputs must preserve canonical-first identity in both orders and across
    Chat B(aliases=('model-a',)) vs Embedding canonical A: canonical_model_id, individual refresh,
    retirement, and runtime republishing of A never retire or clobber B, and Chat checkout refuses
    canonical Embedding A while Embedding checkout acquires A's lease.
    """
    services, db, op_store, _ = make_default_world()
    ep_b = _make_adapter(
        "model-b",
        "chat-b",
        14801,
        provider="chutes",
        deployment_type="provider_api",
    )
    if a_kind == "embedding":
        ep_a = _make_adapter(
            "model-a",
            "emb-a",
            14802,
            provider="chutes",
            deployment_type="provider_api",
            model_type="embedding",
        )
    else:
        ep_a = _make_adapter(
            "model-a",
            "chat-a",
            14802,
            provider="chutes",
            deployment_type="provider_api",
        )

    # Capture CatalogModelInput entries using separate staging routers so capture_catalog_inputs
    # produces realistic boot inputs without pre-populating services.router or colliding during capture.
    staging_a = FixedRouter()
    staging_emb: dict[str, Any] = {}
    if a_kind == "embedding":
        staging_a.register_embedding_route("model-a", [(ep_a, 1.0)], aliases=["alias-a"])
        staging_emb["model-a"] = ep_a
    else:
        staging_a.register_route("model-a", [(ep_a, 1.0)], aliases=["alias-a"])
    item_a = capture_catalog_inputs(staging_a, embedding_adapters=staging_emb)[0]

    staging_b = FixedRouter()
    staging_b.register_route("model-b", [(ep_b, 1.0)], aliases=["model-a", "alias-b"])
    item_b = capture_catalog_inputs(staging_b)[0]

    inputs = (item_a, item_b) if input_order == "A_then_B" else (item_b, item_a)
    services.embedding_adapters = {}

    # Also simulate capture_catalog_inputs on a shared boot router in cross-type B_then_A
    # where Chat B wrote routes['model-a'] before Embedding A was registered.
    if a_kind == "embedding" and input_order == "B_then_A":
        services.router.register_route("model-b", [(ep_b, 1.0)], aliases=["model-a", "alias-b"])
        services.router.register_embedding_route("model-a", [(ep_a, 1.0)], aliases=["alias-a"])
        services.embedding_adapters["model-a"] = ep_a

    rec = bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
        catalog_inputs=inputs,
        seed=seed_eager,
    )
    if not seed_eager:
        # Exercise lazy _ensure_catalog_seed in B-first order before A.
        assert rec.canonical_model_id("model-b") == "model-b"
        assert rec.canonical_model_id("model-a") == "model-a"
    else:
        assert rec.canonical_model_id("model-a") == "model-a"
        assert rec.canonical_model_id("model-b") == "model-b"

    # Canonical A and B both resolve to themselves on live_table.
    bundle_a = services.live_routing_table.resolve("model-a")
    bundle_b = services.live_routing_table.resolve("model-b")
    assert bundle_a is not None and bundle_a.model_id == "model-a"
    assert bundle_b is not None and bundle_b.model_id == "model-b"

    # Cross-type check: Chat checkout("model-a") must refuse Embedding A, while Embedding holds A's lease.
    if a_kind == "embedding":
        chat_exec = checkout_model("model-a", router_exec=services.router, app_services=services)
        try:
            assert chat_exec.bundle is None
            assert chat_exec.route is None
        finally:
            chat_exec.release()

        emb_exec = checkout_embedding_model(
            "model-a",
            router_exec=services.router,
            embedding_adapters=services.embedding_adapters,
            app_services=services,
        )
        try:
            assert emb_exec.bundle is bundle_a
            assert emb_exec._lease is not None
            assert emb_exec.embedding_adapter is ep_a
        finally:
            emb_exec.release()
    else:
        chat_exec = checkout_model("model-a", router_exec=services.router, app_services=services)
        try:
            assert chat_exec.bundle is bundle_a
            assert chat_exec._lease is not None
        finally:
            chat_exec.release()

    # Retiring canonical A must retire A ONLY — B must remain active and routable.
    rec.tombstone_model_fail_closed("model-a", drop_catalog_seed=True)
    assert services.live_routing_table.is_model_retired("model-a") is True
    assert services.live_routing_table.resolve("model-a") is None
    assert services.live_routing_table.is_model_retired("model-b") is False
    assert services.live_routing_table.resolve("model-b") is bundle_b
    b_exec = checkout_model("model-b", router_exec=services.router, app_services=services)
    try:
        assert b_exec.bundle is bundle_b
        assert b_exec._lease is not None
    finally:
        b_exec.release()

    # Republishing A via reconciler restores A while keeping B active throughout.
    db.settings["model_router_strategy:model-a"] = "fixed"
    db.settings["model_required_role:model-a"] = "free"
    seed_cloud_candidate(db, model_id="model-a", route_id="rt-a-reborn", port=14809)
    db.bump("model-a")
    reborn_a = await rec.reconcile_model("model-a", op_store=op_store, start_managed=False)
    assert reborn_a is not None and reborn_a.model_id == "model-a"
    assert services.live_routing_table.resolve("model-a") is reborn_a
    assert services.live_routing_table.resolve("model-b") is bundle_b


@pytest.mark.asyncio
@pytest.mark.parametrize("republish_via", ["direct_publish", "reconciler"])
async def test_republishing_retired_model_restores_normal_alias_immediately(
    republish_via: str,
) -> None:
    """First republish of retired A restores A's own normal alias immediately on
    resolve/acquire/checkout/views while preserving stricter role restrictions and
    keeping independently retired canonical C refused.
    """
    services, db, op_store, _ = make_default_world()
    bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
    )

    ep_c = _make_adapter("model-c", "ep-c", 14820)
    bundle_c = _build_bundle(services, "model-c", ep_c, revision=1)
    services.live_routing_table.publish(bundle_c, services=services)
    services.live_routing_table.retire("model-c", services=services)
    assert services.live_routing_table.is_model_retired("model-c") is True

    ep_a_v1 = _make_adapter("model-a", "ep-a-1", 14821)
    bundle_a_v1 = _build_bundle(
        services,
        "model-a",
        ep_a_v1,
        aliases=("alias-a", "model-c"),
        revision=2,
    )
    services.live_routing_table.publish(bundle_a_v1, services=services)
    assert services.live_routing_table.resolve("alias-a") is bundle_a_v1
    assert services.live_routing_table.resolve("model-c") is None

    # Retire A: both A and its normal alias "alias-a" become retired.
    services.live_routing_table.retire("model-a", services=services)
    assert services.live_routing_table.is_model_retired("model-a") is True
    assert services.live_routing_table.is_model_retired("alias-a") is True
    assert services.live_routing_table.resolve("alias-a") is None

    # First republish of A with stricter required_role="pro" and aliases=("alias-a", "model-c").
    if republish_via == "direct_publish":
        ep_a_v2 = _make_adapter("model-a", "ep-a-2", 14822)
        route_v2 = RouteConfig(
            adapters=[(ep_a_v2, 1.0)],
            canonical_model_id="model-a",
            required_role="pro",
        )
        table_v2 = FixedRouter(dispatch_gate=services.security_gate)
        table_v2.register_route(
            "model-a",
            [(ep_a_v2, 1.0)],
            aliases=["alias-a", "model-c"],
            required_role="pro",
        )
        reborn = PublishedModelBundle(
            model_id="model-a",
            model_type="chat",
            origin="runtime",
            aliases=("alias-a", "model-c"),
            required_role="pro",
            strategy="fixed",
            stamp=SnapshotStamp(
                epoch="0123456789abcdef",
                model_revision=3,
                provider_revision=1,
                routewise_defaults_revision=0,
            ),
            endpoints=(),
            route=route_v2,
            route_table=table_v2,
            router=table_v2,
        )
        services.live_routing_table.publish(reborn, services=services)
    else:
        # Re-seed via catalog_inputs preserving alias ("alias-a", "model-c") as a catalog model.
        ep_seed = _make_adapter("model-a", "ep-a-seed", 14823, provider="chutes")
        staging_cat = FixedRouter()
        staging_cat.register_route(
            "model-a",
            [(ep_seed, 1.0)],
            aliases=["alias-a", "model-c"],
            required_role="free",
        )
        item_a = capture_catalog_inputs(staging_cat)[0]
        rec = bind_versioned_reconciler(
            services,
            db,
            adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
            catalog_inputs=(item_a,),
            seed=False,
        )
        # Attach catalog seed without un-retiring, then reconcile with stricter required_role="pro".
        from serving.routing_runtime.seeding import CatalogModelSeed, CatalogRouteSeed

        rec._catalog_seeds["model-a"] = CatalogModelSeed(
            model_id="model-a",
            model_type="chat",
            aliases=("alias-a", "model-c"),
            required_role="free",
            configured_strategy="fixed",
            router_params=item_a.router_params,
            routes=(
                CatalogRouteSeed(
                    route_id="ep-a-seed",
                    endpoint_id="model-a:ep-a-seed",
                    yaml_weight=1.0,
                    adapter=ep_seed,
                ),
            ),
        )
        services.routing_reconciler = rec
        db.settings["model_router_strategy:model-a"] = "fixed"
        db.visibility_overrides["model-a"] = "pro"
        seed_cloud_candidate(db, model_id="model-a", route_id="rt-a-2", port=14824)
        db.bump("model-a")
        reborn = await rec.reconcile_model("model-a", op_store=op_store, start_managed=False)
        assert reborn is not None

    # First republish must IMMEDIATELY restore normal alias "alias-a" across all paths.
    assert services.live_routing_table.is_model_retired("alias-a") is False
    assert services.live_routing_table.resolve("alias-a") is reborn
    acq_bundle, acq_lease = services.live_routing_table.acquire("alias-a")
    try:
        assert acq_bundle is reborn
        assert acq_lease is not None
    finally:
        if acq_lease is not None:
            acq_lease.release()

    alias_exec = checkout_model("alias-a", router_exec=services.router, app_services=services)
    try:
        assert alias_exec.bundle is reborn
        assert alias_exec._lease is not None
        assert alias_exec.effective_required_role == "pro"
    finally:
        alias_exec.release()

    alias_view = resolve_readonly_model_view(services, "alias-a", services.router)
    assert alias_view is not None and alias_view.model_id == "model-a"
    assert alias_view.enforced_required_role == "pro"
    snap = resolve_readonly_routing_snapshot(services, services.router)
    assert snap is not None
    snap_alias = snap.resolve_model("alias-a")
    assert snap_alias is not None and snap_alias.model_id == "model-a"

    # Security gate must enforce the updated stricter role ("pro") on "alias-a" (refusing "free").
    with pytest.raises(Exception, match="pro"):
        services.live_routing_table.security_gate.check_model_entry("alias-a", caller_role="free")
    services.live_routing_table.security_gate.check_model_entry("alias-a", caller_role="pro")

    # Independently retired canonical "model-c" MUST remain retired and un-resurrected.
    assert services.live_routing_table.is_model_retired("model-c") is True
    assert services.live_routing_table.resolve("model-c") is None
    assert services.live_routing_table.acquire("model-c") == (None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("retire_via", ["table_retire", "tombstone"])
async def test_retiring_former_alias_owner_preserves_current_owner(
    retire_via: str,
) -> None:
    """When A then B declare non-canonical alias X (so B owns X), retiring A must not
    mark X retired in security_gate or break resolve/acquire/checkout/views for B.
    """
    services, db, _op_store, _ = make_default_world()
    bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
    )

    ep_a = _make_adapter("model-a", "ep-a", 14830)
    ep_b = _make_adapter("model-b", "ep-b", 14831)
    bundle_a = _build_bundle(services, "model-a", ep_a, aliases=("shared-x", "only-a"), revision=1)
    bundle_b = _build_bundle(services, "model-b", ep_b, aliases=("shared-x", "only-b"), revision=2)
    services.live_routing_table.publish(bundle_a, services=services)
    services.live_routing_table.publish(bundle_b, services=services)

    assert services.live_routing_table.resolve("shared-x") is bundle_b

    # Retire former owner A.
    if retire_via == "table_retire":
        services.live_routing_table.retire("model-a", services=services)
    else:
        services.routing_reconciler.tombstone_model_fail_closed("model-a")

    # A and A's exclusive alias "only-a" are retired.
    assert services.live_routing_table.is_model_retired("model-a") is True
    assert services.live_routing_table.is_model_retired("only-a") is True
    assert services.live_routing_table.resolve("only-a") is None

    # B's currently owned alias "shared-x" (and "only-b") stay active and aligned everywhere.
    assert services.live_routing_table.is_model_retired("shared-x") is False
    assert services.live_routing_table.security_gate.is_model_retired("shared-x") is False
    assert services.live_routing_table.resolve("shared-x") is bundle_b
    acq_b, acq_lease = services.live_routing_table.acquire("shared-x")
    try:
        assert acq_b is bundle_b
        assert acq_lease is not None
    finally:
        if acq_lease is not None:
            acq_lease.release()

    x_exec = checkout_model("shared-x", router_exec=services.router, app_services=services)
    try:
        assert x_exec.bundle is bundle_b
        assert x_exec._lease is not None
        assert x_exec.route is bundle_b.route
    finally:
        x_exec.release()

    # Security gate entry check for "shared-x" must pass (not raise retired for A).
    services.live_routing_table.security_gate.check_model_entry("shared-x", caller_role="free")
    x_view = resolve_readonly_model_view(services, "shared-x", services.router)
    assert x_view is not None and x_view.model_id == "model-b"
    snap = resolve_readonly_routing_snapshot(services, services.router)
    assert snap is not None
    snap_x = snap.resolve_model("shared-x")
    assert snap_x is not None and snap_x.model_id == "model-b"


# ---------------------------------------------------------------------------
# Concurrency admission state-machine safety: cancellation during re-acquire,
# async SharedReservation realignment, and alias removal/restoration flip-flop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_during_slot_reacquire_never_decrements_other_requests_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling while awaiting try_acquire on a new slot after releasing an old slot must
    never decrement another request's pre-occupied normal slot.
    """
    monkeypatch.setattr(concurrency.detached_tasks, "rejection_log", lambda coro: coro.close())
    services, db, _op_store, _ = make_default_world()
    bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
    )

    ep_b = _make_adapter("model-b", "ep-b", 14901)
    ep_a = _make_adapter("model-a", "ep-a", 14902)
    bundle_b = _build_bundle(services, "model-b", ep_b, aliases=("model-a",), revision=1)
    bundle_a = _build_bundle(services, "model-a", ep_a, aliases=("alias-a",), revision=2)
    services.live_routing_table.publish(bundle_b, services=services)

    app = FastAPI()
    app.state.services = services
    payload = {
        "model": "model-a",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 16,
    }
    request = _make_post_request(app, payload, surface="chat")
    user_id = "u-cancel-slot"

    limits_calls = 0
    cancel_gate = asyncio.Event()
    entered_reacquire_limits = asyncio.Event()

    async def _limits_provider() -> dict[str, int]:
        nonlocal limits_calls
        limits_calls += 1
        # Call 1: pre-occupy normal slot. Call 2: intake slot. Call 3: first exempt slot acquire.
        if limits_calls == 3:
            # Publish exempt canonical A during first try_acquire("u:exempt").
            services.live_routing_table.publish(bundle_a, services=services)
        elif limits_calls == 4:
            # Re-acquiring normal slot "u" after A was retired -> suspend for cancellation.
            entered_reacquire_limits.set()
            await cancel_gate.wait()
        return {"free": 1, "pro": 2, "internal": 4, "admin": 0}

    limiter = concurrency.UserConcurrencyLimiter(_limits_provider)
    pre_ok, _, _ = await limiter.try_acquire(user_id, "free", False, None)
    assert pre_ok is True
    assert limiter._slots[user_id].in_use == 1

    class _ExemptThenRetireResolver:
        async def is_exempt(self, canonical_model: str) -> bool:
            if canonical_model == "model-a":
                # Retire A while waiting on A's exemption check so next pass needs normal slot "u".
                services.live_routing_table.retire("model-a", services=services)
                return True
            return canonical_model == "model-b"

    user = {"user_id": user_id, "role": "free", "is_admin": False}

    async def _run_request() -> None:
        gen = concurrency.enforce_user_concurrency(
            request=request,
            user=user,
            limiter=limiter,
            router=services.router,
            concurrency_resolver=_ExemptThenRetireResolver(),
            embedding_adapters={},
        )
        try:
            await gen.__anext__()
        finally:
            await gen.aclose()

    task = asyncio.create_task(_run_request())
    await asyncio.wait_for(entered_reacquire_limits.wait(), timeout=3.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Pre-existing request's normal slot MUST remain 1, and current request holds 0 slots.
    assert limiter._slots[user_id].in_use == 1
    assert (
        limiter._slots[f"{user_id}:exempt"].in_use if f"{user_id}:exempt" in limiter._slots else 0
    ) == 0
    assert (
        limiter._slots[f"{user_id}:intake"].in_use if f"{user_id}:intake" in limiter._slots else 0
    ) == 0
    limiter.release(user_id)


@pytest.mark.asyncio
async def test_shared_spend_reserve_await_realigns_slot_load_and_reservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When cheap exempt B(alias A) switches to expensive normal canonical A while async
    SharedSpend reserve() is suspended, admission must release the stale B reservation,
    clear req_ctx.SPEND_RESERVATION, acquire A's normal slot, re-reserve A's price, and
    track interactive load on A; unchanged requests still project only once.
    """
    monkeypatch.setattr(concurrency.detached_tasks, "rejection_log", lambda coro: coro.close())
    services, db, _op_store, _ = make_default_world()
    bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
    )

    ep_b = _make_adapter(
        "model-b",
        "ep-b",
        14911,
        pricing={"prompt": "1.0", "completion": "2.0"},
    )
    ep_a = _make_adapter(
        "model-a",
        "ep-a",
        14912,
        pricing={"prompt": "100.0", "completion": "200.0"},
    )
    bundle_b = _build_bundle(services, "model-b", ep_b, aliases=("model-a",), revision=1)
    bundle_a = _build_bundle(services, "model-a", ep_a, aliases=("alias-a",), revision=2)
    services.live_routing_table.publish(bundle_b, services=services)

    app = FastAPI()
    app.state.services = services
    payload = {
        "model": "model-a",
        "messages": [{"role": "user", "content": "hello " * 100}],
        "max_tokens": 500,
    }
    raw_body = json.dumps(payload).encode("utf-8")
    request = _make_post_request(app, payload, surface="chat")
    limiter = concurrency.UserConcurrencyLimiter(
        concurrency.static_limits_provider({"free": 2, "pro": 2, "internal": 4, "admin": 0})
    )
    user_id = "u-shared-reserve"

    class _FakeSharedReservation:
        def __init__(self, amount: float) -> None:
            self.amount = amount
            self.release_calls = 0

        def charge(self, _line: Any) -> bool:
            return self.release_calls == 0

        def release(self) -> None:
            self.release_calls += 1

    reservations: list[_FakeSharedReservation] = []
    entered_first_reserve = asyncio.Event()
    release_first_reserve = asyncio.Event()

    class _SharedRecordingSpendCheck(SpendCheck):
        async def reserve(
            self,
            amount: float,
            *,
            operation: str = "request",
            replacing: Any | None = None,
        ) -> tuple[Any, Any]:
            if replacing is not None:
                replacing.release()
            res = _FakeSharedReservation(float(amount))
            reservations.append(res)
            if len(reservations) == 1:
                entered_first_reserve.set()
                await release_first_reserve.wait()
            return res, None

    spend_check = _SharedRecordingSpendCheck(
        ledger=None,
        user_id=user_id,
        key_id=None,
        read_at=0.0,
        account_quota_usd=1000.0,
        account_spent_usd=0.0,
    )
    user = {"user_id": user_id, "role": "free", "is_admin": False, "spend_check": spend_check}

    class _BExemptOnlyResolver:
        async def is_exempt(self, canonical_model: str) -> bool:
            return canonical_model == "model-b"

    observed: dict[str, Any] = {}

    async def _run_request() -> None:
        req_ctx.reset_request_scope(request_id="req-shared-reserve")
        gen = concurrency.enforce_user_concurrency(
            request=request,
            user=user,
            limiter=limiter,
            router=services.router,
            concurrency_resolver=_BExemptOnlyResolver(),
            embedding_adapters={},
        )
        try:
            await gen.__anext__()
            observed["ctx_res"] = req_ctx.get().get(req_ctx.SPEND_RESERVATION)
            observed["normal_in_use"] = (
                limiter._slots[user_id].in_use if user_id in limiter._slots else 0
            )
            observed["exempt_in_use"] = (
                limiter._slots[f"{user_id}:exempt"].in_use
                if f"{user_id}:exempt" in limiter._slots
                else 0
            )
            observed["load_a"] = INTERACTIVE_LOAD.in_flight("model-a")
            observed["load_b"] = INTERACTIVE_LOAD.in_flight("model-b")
        finally:
            await gen.aclose()

    task = asyncio.create_task(_run_request())
    await asyncio.wait_for(entered_first_reserve.wait(), timeout=3.0)
    # Publish expensive non-exempt canonical A while B's SharedReservation reserve() is awaiting.
    services.live_routing_table.publish(bundle_a, services=services)
    expected_cost_a = concurrency.request_cost_estimate(
        raw_body,
        payload,
        ["model-a"],
        surface="chat",
        router=services.router,
        embedding_adapters={},
        model_view_lookup=resolve_readonly_routing_snapshot(
            services, services.router
        ).resolve_model,
    )
    release_first_reserve.set()
    await task

    assert len(reservations) == 2
    res_b, res_a = reservations
    assert res_b.amount < expected_cost_a / 10
    assert res_b.release_calls == 1
    assert res_a.amount == pytest.approx(expected_cost_a)
    assert res_a.release_calls == 1
    assert observed["ctx_res"] is res_a
    assert observed["normal_in_use"] == 1
    assert observed["exempt_in_use"] == 0
    assert observed["load_a"] == 1
    assert observed["load_b"] == 0
    assert limiter._slots[user_id].in_use == 0
    assert (
        limiter._slots[f"{user_id}:exempt"].in_use if f"{user_id}:exempt" in limiter._slots else 0
    ) == 0
    assert INTERACTIVE_LOAD.in_flight("model-a") == 0

    # Verify unchanged hot path still projects only ONCE.
    proj_calls = 0
    orig_proj = view_mod._project_bundle

    def _counting_proj(*args: Any, **kwargs: Any) -> Any:
        nonlocal proj_calls
        proj_calls += 1
        return orig_proj(*args, **kwargs)

    monkeypatch.setattr(view_mod, "_project_bundle", _counting_proj)
    steady_req = _make_post_request(app, payload, surface="chat")
    steady_gen = concurrency.enforce_user_concurrency(
        request=steady_req,
        user=user,
        limiter=limiter,
        router=services.router,
        concurrency_resolver=_BExemptOnlyResolver(),
        embedding_adapters={},
    )
    try:
        await steady_gen.__anext__()
    finally:
        await steady_gen.aclose()
    assert proj_calls == 1


@pytest.mark.asyncio
async def test_alias_removed_then_restored_across_rounds_does_not_false_429(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Removing and restoring B's alias X across two granted slot acquisitions must distinguish
    ownership shifts from real rate-limiting and admit cleanly without false 429.
    """
    monkeypatch.setattr(concurrency.detached_tasks, "rejection_log", lambda coro: coro.close())
    services, db, _op_store, _ = make_default_world()
    bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
    )

    ep_b1 = _make_adapter("model-b", "ep-b1", 14921)
    ep_b2 = _make_adapter("model-b", "ep-b2", 14922)
    ep_b3 = _make_adapter("model-b", "ep-b3", 14923)
    bundle_b1 = _build_bundle(services, "model-b", ep_b1, aliases=("alias-x",), revision=1)
    bundle_b2 = _build_bundle(services, "model-b", ep_b2, aliases=(), revision=2)
    bundle_b3 = _build_bundle(services, "model-b", ep_b3, aliases=("alias-x",), revision=3)
    services.live_routing_table.publish(bundle_b1, services=services)

    app = FastAPI()
    app.state.services = services
    payload = {
        "model": "alias-x",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 16,
    }
    request = _make_post_request(app, payload, surface="chat")
    user_id = "u-flipflop"

    limits_calls = 0

    async def _flip_limits_provider() -> dict[str, int]:
        nonlocal limits_calls
        limits_calls += 1
        # Call 1: intake. Call 2: round 1 try_acquire("u:exempt") -> remove alias-x.
        # Call 3: round 2 try_acquire("u") -> restore alias-x.
        if limits_calls == 2:
            services.live_routing_table.publish(bundle_b2, services=services)
        elif limits_calls == 3:
            services.live_routing_table.publish(bundle_b3, services=services)
        return {"free": 2, "pro": 2, "internal": 4, "admin": 0}

    limiter = concurrency.UserConcurrencyLimiter(_flip_limits_provider)

    class _BExemptResolver:
        async def is_exempt(self, canonical_model: str) -> bool:
            return canonical_model == "model-b"

    user = {"user_id": user_id, "role": "free", "is_admin": False}
    gen = concurrency.enforce_user_concurrency(
        request=request,
        user=user,
        limiter=limiter,
        router=services.router,
        concurrency_resolver=_BExemptResolver(),
        embedding_adapters={},
    )
    try:
        admission = await gen.__anext__()
        assert admission is not None
        assert limiter._slots[f"{user_id}:exempt"].in_use == 1
        assert (limiter._slots[user_id].in_use if user_id in limiter._slots else 0) == 0
        assert INTERACTIVE_LOAD.in_flight("model-b") == 1
    finally:
        await gen.aclose()

    assert limiter._slots[f"{user_id}:exempt"].in_use == 0
    assert (limiter._slots[user_id].in_use if user_id in limiter._slots else 0) == 0
    assert (
        limiter._slots[f"{user_id}:intake"].in_use if f"{user_id}:intake" in limiter._slots else 0
    ) == 0
    assert INTERACTIVE_LOAD.in_flight("model-b") == 0


@pytest.mark.asyncio
async def test_final_pass_ownership_shift_to_full_normal_slot_rejects_429_without_borrowing_exempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ownership shift on the 4th limits read to a non-exempt canonical model must never
    enter execution holding the old exempt slot when the normal user slot is full.
    """
    monkeypatch.setattr(concurrency.detached_tasks, "rejection_log", lambda coro: coro.close())
    services, db, _op_store, _ = make_default_world()
    bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
    )

    ep_b1 = _make_adapter("model-b", "ep-b1", 14931)
    ep_b2 = _make_adapter("model-b", "ep-b2", 14932)
    ep_b3 = _make_adapter("model-b", "ep-b3", 14933)
    ep_x = _make_adapter("alias-x", "ep-x1", 14934)
    bundle_b1 = _build_bundle(services, "model-b", ep_b1, aliases=("alias-x",), revision=1)
    bundle_b2 = _build_bundle(services, "model-b", ep_b2, aliases=(), revision=2)
    bundle_b3 = _build_bundle(services, "model-b", ep_b3, aliases=("alias-x",), revision=3)
    bundle_x = _build_bundle(services, "alias-x", ep_x, aliases=(), revision=1)
    services.live_routing_table.publish(bundle_b1, services=services)

    app = FastAPI()
    app.state.services = services
    payload = {
        "model": "alias-x",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 16,
    }
    request = _make_post_request(app, payload, surface="chat")
    user_id = "u-final-slot-shift"

    limits_calls = 0

    async def _shifting_limits_provider() -> dict[str, int]:
        nonlocal limits_calls
        limits_calls += 1
        # Call 1: intake. Call 2: round 1 exempt acquire -> remove alias-x.
        # Call 3: round 2 normal acquire -> restore alias-x on exempt model-b.
        # Call 4: round 3 exempt acquire -> publish non-exempt canonical alias-x!
        if limits_calls == 2:
            services.live_routing_table.publish(bundle_b2, services=services)
        elif limits_calls == 3:
            services.live_routing_table.publish(bundle_b3, services=services)
        elif limits_calls == 4:
            services.live_routing_table.publish(bundle_x, services=services)
        return {"free": 1, "pro": 1, "internal": 4, "admin": 0}

    limiter = concurrency.UserConcurrencyLimiter(_shifting_limits_provider)
    # Pre-occupy the normal user slot so non-exempt alias-x MUST be rejected with 429.
    granted, _, _ = await limiter.try_acquire(user_id, "free", False, None)
    assert granted is True
    limits_calls = 0  # Reset counter before the test request begins.

    class _BExemptResolver:
        async def is_exempt(self, canonical_model: str) -> bool:
            return canonical_model == "model-b"

    user = {"user_id": user_id, "role": "free", "is_admin": False}
    gen = concurrency.enforce_user_concurrency(
        request=request,
        user=user,
        limiter=limiter,
        router=services.router,
        concurrency_resolver=_BExemptResolver(),
        embedding_adapters={},
    )
    with pytest.raises(HTTPException) as exc_info:
        await gen.__anext__()
    assert exc_info.value.status_code == 429
    # Exempt and intake slots are clean; the pre-occupied normal slot is untouched.
    assert (
        limiter._slots[f"{user_id}:exempt"].in_use if f"{user_id}:exempt" in limiter._slots else 0
    ) == 0
    assert (
        limiter._slots[f"{user_id}:intake"].in_use if f"{user_id}:intake" in limiter._slots else 0
    ) == 0
    assert limiter._slots[user_id].in_use == 1
    assert INTERACTIVE_LOAD.in_flight("alias-x") == 0
    assert INTERACTIVE_LOAD.in_flight("model-b") == 0


@pytest.mark.asyncio
async def test_continuous_oscillation_through_final_await_fails_503_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When model ownership keeps shifting on every await including the final pass,
    admission stops within its bounded passes, returns 503 with Retry-After, and cleans up.
    """
    from serving.shared_spend.ledger import SharedSpendLedger
    from tests.fixtures.shared_spend import FakeSharedBackend

    monkeypatch.setattr(concurrency.detached_tasks, "rejection_log", lambda coro: coro.close())
    services, db, _op_store, _ = make_default_world()
    bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
    )

    rev = 1

    def _publish_next(prompt_price: str) -> None:
        nonlocal rev
        rev += 1
        ep = _make_adapter(
            "osc-model",
            f"ep-{rev}",
            14940 + rev,
            pricing={"prompt": prompt_price, "completion": prompt_price},
        )
        services.live_routing_table.publish(
            _build_bundle(services, "osc-model", ep, revision=rev),
            services=services,
        )

    _publish_next("1.0")
    backend = FakeSharedBackend()
    backend.settle_gate = asyncio.Event()
    ledger = SharedSpendLedger(backend, instance_id="inst-osc-503")

    async def _mutate_during_admit(stage: str) -> None:
        if stage == "committed":
            _publish_next(f"{1000.0 * rev:.1f}")

    ledger.pause = _mutate_during_admit
    app = FastAPI()
    app.state.services = services
    payload = {
        "model": "osc-model",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 100,
    }
    request = _make_post_request(app, payload, surface="chat")
    user_id = "u-osc-503"
    check = SpendCheck(
        ledger=ledger,
        user_id=user_id,
        key_id=11,
        read_at=0.0,
        account_quota_usd=1.0,
        account_spent_usd=0.0,
    )
    user = {"user_id": user_id, "role": "free", "is_admin": False, "spend_check": check}
    limiter = concurrency.UserConcurrencyLimiter(
        concurrency.static_limits_provider({"free": 2, "pro": 2, "internal": 4, "admin": 0})
    )

    class _NoExemptResolver:
        async def is_exempt(self, _canonical_model: str) -> bool:
            return False

    gen = concurrency.enforce_user_concurrency(
        request=request,
        user=user,
        limiter=limiter,
        router=services.router,
        concurrency_resolver=_NoExemptResolver(),
        embedding_adapters={},
    )
    with pytest.raises(HTTPException) as exc_info:
        await gen.__anext__()
    assert exc_info.value.status_code == 503
    assert exc_info.value.headers is not None and exc_info.value.headers.get("Retry-After") == "1"
    assert limiter._slots[user_id].in_use == 0
    assert (
        limiter._slots[f"{user_id}:intake"].in_use if f"{user_id}:intake" in limiter._slots else 0
    ) == 0
    assert req_ctx.get().get(req_ctx.SPEND_RESERVATION) is None
    assert ledger.holdings()["active"] == 0
    backend.settle_gate.set()
    assert await ledger.flush(5)
    assert backend.rows == {}


@pytest.mark.asyncio
async def test_shared_spend_reservation_revises_in_place_under_paused_settlement_without_self_blocking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Re-evaluating a shared spend reservation after a mid-admission price increase must
    revise the single active reservation in place without blocking itself on unsettled rows,
    without relaxing other callers' quotas, without double-charging, and with cancellation cleanup.
    """
    from decimal import Decimal

    from serving.shared_spend.ledger import SharedSpendLedger
    from tests.fixtures.shared_spend import FakeSharedBackend

    monkeypatch.setattr(concurrency.detached_tasks, "rejection_log", lambda coro: coro.close())
    services, db, _op_store, _ = make_default_world()
    bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
    )

    ep_cheap = _make_adapter(
        "price-shift-model",
        "ep-cheap",
        14961,
        pricing={"prompt": "1.0", "completion": "2.0"},
    )
    ep_expensive = _make_adapter(
        "price-shift-model",
        "ep-exp",
        14962,
        pricing={"prompt": "5000.0", "completion": "10000.0"},
    )
    services.live_routing_table.publish(
        _build_bundle(services, "price-shift-model", ep_cheap, revision=1),
        services=services,
    )

    backend = FakeSharedBackend()
    backend.settle_gate = asyncio.Event()  # Pause background settlement completely!
    user_id = "u-shared-revise"
    backend.counters[user_id] = Decimal("0.035000")
    ledger = SharedSpendLedger(backend, instance_id="inst-shared-revise")

    # Mutate to expensive pricing during the first admission's commit pause.
    shifted = False

    async def _shift_once(stage: str) -> None:
        nonlocal shifted
        if not shifted and stage == "committed":
            shifted = True
            services.live_routing_table.publish(
                _build_bundle(services, "price-shift-model", ep_expensive, revision=2),
                services=services,
            )

    ledger.pause = _shift_once
    app = FastAPI()
    app.state.services = services
    payload = {
        "model": "price-shift-model",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 50,
    }
    request = _make_post_request(app, payload, surface="chat")
    check = SpendCheck(
        ledger=ledger,
        user_id=user_id,
        key_id=21,
        read_at=0.0,
        account_quota_usd=0.05,
        account_spent_usd=0.035,
    )
    user = {"user_id": user_id, "role": "free", "is_admin": False, "spend_check": check}
    limiter = concurrency.UserConcurrencyLimiter(
        concurrency.static_limits_provider({"free": 2, "pro": 2, "internal": 4, "admin": 0})
    )

    class _NoExemptResolver:
        async def is_exempt(self, _canonical_model: str) -> bool:
            return False

    gen = concurrency.enforce_user_concurrency(
        request=request,
        user=user,
        limiter=limiter,
        router=services.router,
        concurrency_resolver=_NoExemptResolver(),
        embedding_adapters={},
    )
    try:
        admission = await gen.__anext__()
        assert admission is not None
        # Exactly ONE active reservation row exists, revised to the clamped final headroom $0.015.
        assert len(backend.rows) == 1
        assert ledger.holdings()["active"] == 1
        assert ledger.holdings()["queued"] == 0
        active_res = req_ctx.get().get(req_ctx.SPEND_RESERVATION)
        assert active_res is not None
        assert active_res.amount == Decimal("0.015000")
        assert backend.held(user_id) == Decimal("0.015000")

        # Another concurrent request for the same user must still be refused (no quota relaxation).
        other_res, other_refusal = await ledger.admit(check, 0.01)
        assert other_res is None and other_refusal is not None

        # Recording actual cost charges the single active reservation once.
        ledger.record(user_id, 0.012, api_key_id=21)
    finally:
        await gen.aclose()

    assert req_ctx.get().get(req_ctx.SPEND_RESERVATION) is None
    assert ledger.holdings()["active"] == 0
    backend.settle_gate.set()
    assert await ledger.flush(5)
    assert backend.rows == {}
    assert backend.counters[user_id] == Decimal("0.047000")

    # Cancellation during readmit must still release the single active reservation and scrub ctx.
    services.live_routing_table.publish(
        _build_bundle(services, "price-shift-model", ep_cheap, revision=3),
        services=services,
    )
    backend.counters[user_id] = Decimal("0.000000")
    backend.settle_gate = asyncio.Event()
    entered_readmit = asyncio.Event()
    release_readmit = asyncio.Event()
    admit_calls = 0

    async def _pause_on_second_admit(stage: str) -> None:
        nonlocal admit_calls
        if stage == "committed":
            admit_calls += 1
            if admit_calls == 1:
                services.live_routing_table.publish(
                    _build_bundle(services, "price-shift-model", ep_expensive, revision=4),
                    services=services,
                )
        elif stage == "locked" and admit_calls >= 1:
            entered_readmit.set()
            await release_readmit.wait()

    ledger.pause = _pause_on_second_admit
    cancel_req = _make_post_request(app, payload, surface="chat")
    cancel_check = SpendCheck(
        ledger=ledger,
        user_id=user_id,
        key_id=21,
        read_at=0.0,
        account_quota_usd=0.05,
        account_spent_usd=0.0,
    )
    cancel_user = {
        "user_id": user_id,
        "role": "free",
        "is_admin": False,
        "spend_check": cancel_check,
    }
    cancel_gen = concurrency.enforce_user_concurrency(
        request=cancel_req,
        user=cancel_user,
        limiter=limiter,
        router=services.router,
        concurrency_resolver=_NoExemptResolver(),
        embedding_adapters={},
    )
    task = asyncio.create_task(cancel_gen.__anext__())
    await asyncio.wait_for(entered_readmit.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await cancel_gen.aclose()
    assert req_ctx.get().get(req_ctx.SPEND_RESERVATION) is None
    assert ledger.holdings()["active"] == 0
    assert limiter._slots[user_id].in_use == 0
    backend.settle_gate.set()
    assert await ledger.flush(5)
    assert backend.rows == {}


@pytest.mark.asyncio
async def test_concurrency_without_exempt_resolver_keeps_normal_slot_first_and_rechecks_spend_on_price_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When concurrency_resolver is None and limiter is present, normal slot acquisition stays
    before body parsing, and spend estimation still converges across mid-wait price updates.
    """
    from decimal import Decimal

    from serving.shared_spend.ledger import SharedSpendLedger
    from tests.fixtures.shared_spend import FakeSharedBackend

    monkeypatch.setattr(concurrency.detached_tasks, "rejection_log", lambda coro: coro.close())
    services, db, _op_store, _ = make_default_world()
    bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
    )

    ep_cheap = _make_adapter(
        "no-resolver-model",
        "ep-cheap",
        14971,
        pricing={"prompt": "1.0", "completion": "2.0"},
    )
    ep_expensive = _make_adapter(
        "no-resolver-model",
        "ep-exp",
        14972,
        pricing={"prompt": "5000.0", "completion": "10000.0"},
    )
    services.live_routing_table.publish(
        _build_bundle(services, "no-resolver-model", ep_cheap, revision=1),
        services=services,
    )

    app = FastAPI()
    app.state.services = services
    payload = {
        "model": "no-resolver-model",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 50,
    }
    user_id = "u-no-resolver"

    # Subcheck A: full normal slot rejects 429 BEFORE reading the request body.
    limiter_full = concurrency.UserConcurrencyLimiter(
        concurrency.static_limits_provider({"free": 1, "pro": 1, "internal": 4, "admin": 0})
    )
    ok, _, _ = await limiter_full.try_acquire(user_id, "free", False, None)
    assert ok is True
    body_read = False

    async def _spy_receive() -> dict[str, Any]:
        nonlocal body_read
        body_read = True
        return {"type": "http.request", "body": json.dumps(payload).encode(), "more_body": False}

    scope: dict[str, Any] = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/chat/completions",
        "raw_path": b"/v1/chat/completions",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "app": app,
        "route": SimpleNamespace(endpoint=concurrency.estimated_as("chat")(lambda: None)),
    }
    unread_req = Request(scope, _spy_receive)
    gen_full = concurrency.enforce_user_concurrency(
        request=unread_req,
        user={"user_id": user_id, "role": "free", "is_admin": False},
        limiter=limiter_full,
        router=services.router,
        concurrency_resolver=None,
        embedding_adapters={},
    )
    with pytest.raises(HTTPException) as exc_info:
        await gen_full.__anext__()
    assert exc_info.value.status_code == 429
    assert body_read is False

    # Subcheck B: price change during wait updates the shared reservation without self-blocking.
    backend = FakeSharedBackend()
    backend.settle_gate = asyncio.Event()
    backend.counters[user_id] = Decimal("0.035000")
    ledger = SharedSpendLedger(backend, instance_id="inst-no-resolver")
    shifted = False

    async def _shift_price(stage: str) -> None:
        nonlocal shifted
        if not shifted and stage == "committed":
            shifted = True
            services.live_routing_table.publish(
                _build_bundle(services, "no-resolver-model", ep_expensive, revision=2),
                services=services,
            )

    ledger.pause = _shift_price
    limiter = concurrency.UserConcurrencyLimiter(
        concurrency.static_limits_provider({"free": 2, "pro": 2, "internal": 4, "admin": 0})
    )
    req = _make_post_request(app, payload, surface="chat")
    check = SpendCheck(
        ledger=ledger,
        user_id=user_id,
        key_id=31,
        read_at=0.0,
        account_quota_usd=0.05,
        account_spent_usd=0.035,
    )
    gen = concurrency.enforce_user_concurrency(
        request=req,
        user={"user_id": user_id, "role": "free", "is_admin": False, "spend_check": check},
        limiter=limiter,
        router=services.router,
        concurrency_resolver=None,
        embedding_adapters={},
    )
    try:
        admission = await gen.__anext__()
        assert admission is not None
        assert len(backend.rows) == 1
        active_res = req_ctx.get().get(req_ctx.SPEND_RESERVATION)
        assert active_res is not None
        assert active_res.amount == Decimal("0.015000")
    finally:
        await gen.aclose()
    backend.settle_gate.set()
    assert await ledger.flush(5)
    assert backend.rows == {}


@pytest.mark.asyncio
async def test_limiter_none_rechecks_spend_and_refuses_503_on_unbounded_price_oscillation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When limiter is None, a one-shot price change converges to the final shared reservation
    and continuous price oscillation through the final pass fails 503 instead of using stale cost.
    """
    from decimal import Decimal

    from serving.shared_spend.ledger import SharedSpendLedger
    from tests.fixtures.shared_spend import FakeSharedBackend

    monkeypatch.setattr(concurrency.detached_tasks, "rejection_log", lambda coro: coro.close())
    services, db, _op_store, _ = make_default_world()
    bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
    )

    rev = 1

    def _publish_price(price: str) -> None:
        nonlocal rev
        rev += 1
        ep = _make_adapter(
            "no-limiter-model",
            f"ep-{rev}",
            14980 + rev,
            pricing={"prompt": price, "completion": price},
        )
        services.live_routing_table.publish(
            _build_bundle(services, "no-limiter-model", ep, revision=rev),
            services=services,
        )

    _publish_price("1.0")
    app = FastAPI()
    app.state.services = services
    payload = {
        "model": "no-limiter-model",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 50,
    }
    user_id = "u-no-limiter"

    # Subcheck A: single price increase converges in place under paused settlement.
    backend_ok = FakeSharedBackend()
    backend_ok.settle_gate = asyncio.Event()
    backend_ok.counters[user_id] = Decimal("0.035000")
    ledger_ok = SharedSpendLedger(backend_ok, instance_id="inst-no-limiter-ok")
    shifted = False

    async def _shift_once(stage: str) -> None:
        nonlocal shifted
        if not shifted and stage == "committed":
            shifted = True
            _publish_price("8000.0")

    ledger_ok.pause = _shift_once
    check_ok = SpendCheck(
        ledger=ledger_ok,
        user_id=user_id,
        key_id=41,
        read_at=0.0,
        account_quota_usd=0.05,
        account_spent_usd=0.035,
    )
    gen_ok = concurrency.enforce_user_concurrency(
        request=_make_post_request(app, payload, surface="chat"),
        user={"user_id": user_id, "role": "free", "is_admin": False, "spend_check": check_ok},
        limiter=None,
        router=services.router,
        concurrency_resolver=None,
        embedding_adapters={},
    )
    try:
        await gen_ok.__anext__()
        assert len(backend_ok.rows) == 1
        active_res = req_ctx.get().get(req_ctx.SPEND_RESERVATION)
        assert active_res is not None
        assert active_res.amount == Decimal("0.015000")
    finally:
        await gen_ok.aclose()
    backend_ok.settle_gate.set()
    assert await ledger_ok.flush(5)
    assert backend_ok.rows == {}

    # Subcheck B: continuous price oscillation across every pass fails 503 and cleans up.
    _publish_price("1.0")
    backend_osc = FakeSharedBackend()
    backend_osc.settle_gate = asyncio.Event()
    ledger_osc = SharedSpendLedger(backend_osc, instance_id="inst-no-limiter-osc")

    async def _shift_every_time(stage: str) -> None:
        if stage == "committed":
            _publish_price(f"{1000.0 * rev:.1f}")

    ledger_osc.pause = _shift_every_time
    check_osc = SpendCheck(
        ledger=ledger_osc,
        user_id=user_id,
        key_id=42,
        read_at=0.0,
        account_quota_usd=1.0,
        account_spent_usd=0.0,
    )
    gen_osc = concurrency.enforce_user_concurrency(
        request=_make_post_request(app, payload, surface="chat"),
        user={"user_id": user_id, "role": "free", "is_admin": False, "spend_check": check_osc},
        limiter=None,
        router=services.router,
        concurrency_resolver=None,
        embedding_adapters={},
    )
    with pytest.raises(HTTPException) as exc_info:
        await gen_osc.__anext__()
    assert exc_info.value.status_code == 503
    assert exc_info.value.headers is not None and exc_info.value.headers.get("Retry-After") == "1"
    assert req_ctx.get().get(req_ctx.SPEND_RESERVATION) is None
    assert ledger_osc.holdings()["active"] == 0
    backend_osc.settle_gate.set()
    assert await ledger_osc.flush(5)
    assert backend_osc.rows == {}


@pytest.mark.asyncio
async def test_shared_catalog_alias_follows_live_owner_for_reconcile_checkout_and_retire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When two catalog models legitimately declare the same alias X and a refresh of A
    transfers live ownership of X from B to A, canonical_model_id, reconcile_model,
    checkout_model, and tombstone_model_fail_closed must all agree on A without harming B,
    while /internal/model-catalog still rejects canonical-vs-alias ambiguity.
    """
    from serving.servers.registry import ModelRegistrationInfo

    services, db, op_store, _ = make_default_world()
    ep_a = _make_adapter("cat-a", "ep-a", 14991)
    ep_b = _make_adapter("cat-b", "ep-b", 14992)
    # Register A then B with the same non-canonical alias "shared-x" (valid in MODEL_CATALOG);
    # boot order leaves B owning "shared-x".
    services.router.register_route(
        "cat-a", [(ep_a, 1.0)], aliases=["shared-x"], required_role="free"
    )
    services.router.register_route(
        "cat-b", [(ep_b, 1.0)], aliases=["shared-x"], required_role="free"
    )
    catalog_inputs = capture_catalog_inputs(
        services.router,
        model_router_registry=services.model_router_registry,
        model_infos=[
            ModelRegistrationInfo(model_id="cat-a", aliases=["shared-x"]),
            ModelRegistrationInfo(model_id="cat-b", aliases=["shared-x"]),
        ],
    )
    reconciler = bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
        catalog_inputs=catalog_inputs,
        seed=True,
    )

    assert reconciler.canonical_model_id("shared-x") == "cat-b"
    exec_b = checkout_model("shared-x", router_exec=services.router, app_services=services)
    try:
        assert exec_b.bundle is not None and exec_b.bundle.model_id == "cat-b"
    finally:
        exec_b.release()

    # Reconcile A with a new cloud candidate so live table publishes A claiming "shared-x".
    seed_cloud_candidate(db, model_id="cat-a", route_id="cand-a1", port=14993)
    db.bump("cat-a")
    bundle_a = await reconciler.reconcile_model("cat-a", op_store=op_store)
    assert bundle_a is not None and bundle_a.model_id == "cat-a"
    assert services.live_routing_table.canonical_model_id("shared-x") == "cat-a"

    # All runtime entry points must now agree that "shared-x" belongs to "cat-a".
    assert reconciler.canonical_model_id("shared-x") == "cat-a"
    exec_a = checkout_model("shared-x", router_exec=services.router, app_services=services)
    try:
        assert exec_a.bundle is not None and exec_a.bundle.model_id == "cat-a"
    finally:
        exec_a.release()

    # Reconciling via alias "shared-x" refreshes cat-a, not cat-b.
    seed_cloud_candidate(db, model_id="cat-a", route_id="cand-a2", port=14994)
    db.bump("cat-a")
    refreshed = await reconciler.reconcile_model("shared-x", op_store=op_store)
    assert refreshed is not None and refreshed.model_id == "cat-a"

    # Tombstoning via alias "shared-x" (including an idempotent repeat) retires cat-a, not cat-b.
    reconciler.tombstone_model_fail_closed("shared-x", drop_catalog_seed=False)
    assert services.live_routing_table.is_model_retired("cat-a") is True
    assert services.live_routing_table.is_model_retired("cat-b") is False
    assert services.live_routing_table.resolve("cat-b") is not None

    reconciler.tombstone_model_fail_closed("shared-x", drop_catalog_seed=False)
    assert services.live_routing_table.is_model_retired("cat-b") is False
    assert services.live_routing_table.resolve("cat-b") is not None
    exec_b_after = checkout_model("cat-b", router_exec=services.router, app_services=services)
    try:
        assert exec_b_after.bundle is not None and exec_b_after.bundle.model_id == "cat-b"
    finally:
        exec_b_after.release()

    # Verify /internal/model-catalog still explicitly refuses canonical-vs-alias ambiguity.
    monkeypatch.setenv(ENV_DISPATCH_TOKEN, _DISPATCH_TOKEN)
    amb_services, _amb_db, amb_op, _ = make_default_world()
    amb_services.live_routing_table = None
    amb_ep1 = _make_adapter("amb-a", "ep-1", 14995)
    amb_ep2 = _make_adapter("amb-b", "ep-2", 14996)
    amb_services.router.register_route(
        "amb-a", [(amb_ep1, 1.0)], aliases=["amb-a-alias"], required_role="free"
    )
    amb_services.router.register_route(
        "amb-b", [(amb_ep2, 1.0)], aliases=["amb-a"], required_role="free"
    )
    amb_app = FastAPI()
    amb_app.state.services = amb_services
    amb_app.include_router(internal_lookups.router)
    amb_app.dependency_overrides[get_router] = lambda: amb_services.router
    amb_app.dependency_overrides[get_operational_store] = lambda: amb_op
    amb_app.dependency_overrides[get_model_visibility_resolver] = lambda: None
    amb_op.get_quota_context_for_user = lambda _uid: asyncio.sleep(0, result=[])
    amb_op.get_user_by_id = lambda _uid: asyncio.sleep(
        0, result={"id": "u-amb", "role": "free", "status": "active", "is_active": True}
    )
    amb_op.list_user_tags = lambda _uid: asyncio.sleep(0, result=[])
    amb_op.list_model_visibility_overrides = lambda: asyncio.sleep(0, result=[])
    async with AsyncClient(transport=ASGITransport(app=amb_app), base_url="http://test") as client:
        resp = await client.get(
            "/internal/model-catalog",
            params={"user_id": "u-amb"},
            headers=_INTERNAL_AUTH,
        )
    assert resp.status_code == 503
    assert resp.json()["detail"]["error"]["type"] == "ambiguous_model_catalog"


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["sole_up", "sole_down", "new_second"])
async def test_auto_candidate_changes_during_shared_reserve_revise_in_place(
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    """When an Auto tier's candidate rises/drops in price or a second pricier candidate comes
    online during the initial shared reservation wait, admission detects the candidate stamp
    change and revises the single active reservation in place under paused settlement without
    scanning unrelated models on fixed-model requests.
    """
    from decimal import Decimal
    from unittest.mock import AsyncMock

    from serving.shared_spend.ledger import SharedSpendLedger
    from tests.fixtures.shared_spend import FakeSharedBackend

    monkeypatch.setattr(concurrency.detached_tasks, "rejection_log", lambda coro: coro.close())
    monkeypatch.setattr(auto_mode_mod, "auto_mode_enabled", AsyncMock(return_value=True))
    services, db, _op_store, _ = make_default_world()
    bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
    )

    low_price = {"prompt": "1.0", "completion": "2.0"}
    high_price = {"prompt": "100.0", "completion": "200.0"}
    is_down = scenario == "sole_down"
    is_new_second = scenario == "new_second"

    ep_initial = _make_adapter(
        "auto-cand-1",
        "ep-1",
        15001,
        pricing=high_price if is_down else low_price,
    )
    target_model = "auto-cand-2" if is_new_second else "auto-cand-1"
    ep_target = _make_adapter(
        target_model,
        "ep-2",
        15002,
        pricing=low_price if is_down else high_price,
    )
    services.live_routing_table.publish(
        _build_bundle(services, "auto-cand-1", ep_initial, revision=1),
        services=services,
    )
    # Publish an unrelated model so we can verify fixed requests never inspect it.
    services.live_routing_table.publish(
        _build_bundle(services, "unrelated-model", _make_adapter("unrelated-model", "ep-u", 15009)),
        services=services,
    )
    candidates = [{"model": "auto-cand-1"}] + ([{"model": "auto-cand-2"}] if is_new_second else [])
    services.auto_mode = auto_mode_mod.AutoMode(
        parse_auto_config(
            {
                "default_profile": "balanced",
                "profiles": {"balanced": {"candidates": candidates}},
            }
        )
    )

    backend = FakeSharedBackend()
    backend.settle_gate = asyncio.Event()
    user_id = f"u-auto-{scenario}"
    ledger = SharedSpendLedger(backend, instance_id=f"inst-auto-{scenario}")
    shifted = False

    async def _shift_candidate_once(stage: str) -> None:
        nonlocal shifted
        if not shifted and stage == "committed":
            shifted = True
            services.live_routing_table.publish(
                _build_bundle(services, target_model, ep_target, revision=2),
                services=services,
            )

    ledger.pause = _shift_candidate_once
    app = FastAPI()
    app.state.services = services
    payload = {
        "model": "auto-balanced",
        "messages": [{"role": "user", "content": "hello " * 100}],
        "max_tokens": 500,
    }
    request = _make_post_request(app, payload, surface="chat")
    check = SpendCheck(
        ledger=ledger,
        user_id=user_id,
        key_id=51,
        read_at=0.0,
        account_quota_usd=1.0,
        account_spent_usd=0.0,
    )
    limiter = concurrency.UserConcurrencyLimiter(
        concurrency.static_limits_provider({"free": 2, "pro": 2, "internal": 4, "admin": 0})
    )

    class _NoExemptResolver:
        async def is_exempt(self, _canonical_model: str) -> bool:
            return False

    gen = concurrency.enforce_user_concurrency(
        request=request,
        user={"user_id": user_id, "role": "pro", "is_admin": False, "spend_check": check},
        limiter=limiter,
        router=services.router,
        concurrency_resolver=_NoExemptResolver(),
        embedding_adapters={},
    )
    try:
        admission = await gen.__anext__()
        assert admission is not None
        assert len(backend.rows) == 1
        assert ledger.holdings()["active"] == 1
        assert ledger.holdings()["queued"] == 0
        snapshot_after = resolve_readonly_routing_snapshot(services, services.router)
        expected_after = concurrency.request_cost_estimate(
            request._body,
            payload,
            [c["model"] for c in candidates],
            surface="chat",
            router=services.router,
            embedding_adapters={},
            model_view_lookup=snapshot_after.resolve_model,
        )
        active_res = req_ctx.get().get(req_ctx.SPEND_RESERVATION)
        assert active_res is not None
        assert float(active_res.amount) == pytest.approx(float(expected_after), abs=1e-6)
        if is_down:
            assert active_res.amount == Decimal("0.010000")
        else:
            assert active_res.amount > Decimal("0.100000")
    finally:
        await gen.aclose()
    backend.settle_gate.set()
    assert await ledger.flush(5)
    assert backend.rows == {}

    # Fixed-model admission must not scan unrelated or Auto candidate models.
    if scenario == "sole_up":
        projected_models: list[str] = []
        orig_proj = view_mod._project_bundle

        def _track_proj(bundle: Any, *args: Any, **kwargs: Any) -> Any:
            projected_models.append(bundle.model_id)
            return orig_proj(bundle, *args, **kwargs)

        monkeypatch.setattr(view_mod, "_project_bundle", _track_proj)
        ledger.pause = None
        fixed_payload = {
            "model": "auto-cand-1",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 16,
        }
        fixed_gen = concurrency.enforce_user_concurrency(
            request=_make_post_request(app, fixed_payload, surface="chat"),
            user={"user_id": user_id, "role": "pro", "is_admin": False, "spend_check": check},
            limiter=limiter,
            router=services.router,
            concurrency_resolver=_NoExemptResolver(),
            embedding_adapters={},
        )
        try:
            await fixed_gen.__anext__()
        finally:
            await fixed_gen.aclose()
        assert projected_models == ["auto-cand-1"]
        assert await ledger.flush(5)


@pytest.mark.asyncio
async def test_final_pass_rejected_try_acquire_after_ownership_shift_fails_503_not_stale_429(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ownership keeps shifting through the final pass's rejected try_acquire await
    (restoring an exempt model while normal slots are full), admission must fail 503 for
    instability and clean up instead of raising a stale 429 from the superseded non-exempt target.
    """
    monkeypatch.setattr(concurrency.detached_tasks, "rejection_log", lambda coro: coro.close())
    services, db, _op_store, _ = make_default_world()
    bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
    )

    ep_b1 = _make_adapter("model-b", "ep-b1", 15011)
    ep_b2 = _make_adapter("model-b", "ep-b2", 15012)
    ep_b3 = _make_adapter("model-b", "ep-b3", 15013)
    ep_b4 = _make_adapter("model-b", "ep-b4", 15014)
    ep_b5 = _make_adapter("model-b", "ep-b5", 15015)
    bundle_b1 = _build_bundle(services, "model-b", ep_b1, aliases=("alias-x",), revision=1)
    bundle_b2 = _build_bundle(services, "model-b", ep_b2, aliases=(), revision=2)
    bundle_b3 = _build_bundle(services, "model-b", ep_b3, aliases=("alias-x",), revision=3)
    bundle_b4 = _build_bundle(services, "model-b", ep_b4, aliases=(), revision=4)
    bundle_b5 = _build_bundle(services, "model-b", ep_b5, aliases=("alias-x",), revision=5)
    services.live_routing_table.publish(bundle_b1, services=services)

    app = FastAPI()
    app.state.services = services
    payload = {
        "model": "alias-x",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 16,
    }
    request = _make_post_request(app, payload, surface="chat")
    user_id = "u-final-try-acquire-shift"

    limits_calls = 0

    async def _oscillating_limits_provider() -> dict[str, int]:
        nonlocal limits_calls
        limits_calls += 1
        # Call 1: intake. Call 2 (pass 0 exempt): remove alias-x.
        # Call 3 (pass 1 normal, full -> rejected): restore alias-x on exempt model-b.
        # Call 4 (pass 2 exempt): remove alias-x again.
        # Call 5 (pass 3 final normal, full -> rejected): restore alias-x on exempt model-b!
        if limits_calls == 2:
            services.live_routing_table.publish(bundle_b2, services=services)
        elif limits_calls == 3:
            services.live_routing_table.publish(bundle_b3, services=services)
        elif limits_calls == 4:
            services.live_routing_table.publish(bundle_b4, services=services)
        elif limits_calls == 5:
            services.live_routing_table.publish(bundle_b5, services=services)
        return {"free": 1, "pro": 1, "internal": 4, "admin": 0}

    limiter = concurrency.UserConcurrencyLimiter(_oscillating_limits_provider)
    granted, _, _ = await limiter.try_acquire(user_id, "free", False, None)
    assert granted is True
    limits_calls = 0

    class _BExemptResolver:
        async def is_exempt(self, canonical_model: str) -> bool:
            return canonical_model == "model-b"

    gen = concurrency.enforce_user_concurrency(
        request=request,
        user={"user_id": user_id, "role": "free", "is_admin": False},
        limiter=limiter,
        router=services.router,
        concurrency_resolver=_BExemptResolver(),
        embedding_adapters={},
    )
    with pytest.raises(HTTPException) as exc_info:
        await gen.__anext__()
    assert exc_info.value.status_code == 503
    assert exc_info.value.headers is not None and exc_info.value.headers.get("Retry-After") == "1"
    assert (
        limiter._slots[f"{user_id}:exempt"].in_use if f"{user_id}:exempt" in limiter._slots else 0
    ) == 0
    assert (
        limiter._slots[f"{user_id}:intake"].in_use if f"{user_id}:intake" in limiter._slots else 0
    ) == 0
    assert limiter._slots[user_id].in_use == 1
    assert INTERACTIVE_LOAD.in_flight("model-b") == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fixed", "auto"])
async def test_anthropic_alias_raw_name_price_increase_revises_shared_reservation_in_place(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """When both a raw model id (claude-opus-4-6) and its Anthropic-mapped target
    (claude-opus-4.6) are separately registered canonical models, raising only the raw
    model's price during the shared reservation wait must trigger an in-place revision on
    both fixed and Auto admission while preserving canonical_model_id and exemption rules
    and avoiding extra projections when no Anthropic alias rewrite applies.
    """
    from decimal import Decimal
    from unittest.mock import AsyncMock

    from serving.shared_spend.ledger import SharedSpendLedger
    from tests.fixtures.shared_spend import FakeSharedBackend

    monkeypatch.setattr(concurrency.detached_tasks, "rejection_log", lambda coro: coro.close())
    monkeypatch.setattr(auto_mode_mod, "auto_mode_enabled", AsyncMock(return_value=True))
    services, db, _op_store, _ = make_default_world()
    bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
    )

    low_price = {"prompt": "1.0", "completion": "2.0"}
    high_price = {"prompt": "100.0", "completion": "200.0"}
    raw_name = "claude-opus-4-6"
    mapped_name = "claude-opus-4.6"

    ep_raw_v1 = _make_adapter(raw_name, "ep-raw-1", 15021, pricing=low_price)
    ep_raw_v2 = _make_adapter(raw_name, "ep-raw-2", 15022, pricing=high_price)
    ep_mapped = _make_adapter(mapped_name, "ep-mapped-1", 15023, pricing=low_price)
    services.live_routing_table.publish(
        _build_bundle(services, raw_name, ep_raw_v1, revision=1),
        services=services,
    )
    services.live_routing_table.publish(
        _build_bundle(services, mapped_name, ep_mapped, revision=1),
        services=services,
    )
    services.auto_mode = auto_mode_mod.AutoMode(
        parse_auto_config(
            {
                "default_profile": "balanced",
                "profiles": {"balanced": {"candidates": [{"model": raw_name}]}},
            }
        )
    )

    backend = FakeSharedBackend()
    backend.settle_gate = asyncio.Event()
    user_id = f"u-anth-raw-{mode}"
    ledger = SharedSpendLedger(backend, instance_id=f"inst-anth-raw-{mode}")
    shifted = False

    async def _shift_raw_only(stage: str) -> None:
        nonlocal shifted
        if not shifted and stage == "committed":
            shifted = True
            # Update ONLY claude-opus-4-6; claude-opus-4.6 remains untouched.
            services.live_routing_table.publish(
                _build_bundle(services, raw_name, ep_raw_v2, revision=2),
                services=services,
            )

    ledger.pause = _shift_raw_only
    app = FastAPI()
    app.state.services = services
    requested_model = raw_name if mode == "fixed" else "auto-balanced"
    payload = {
        "model": requested_model,
        "messages": [{"role": "user", "content": "hello " * 100}],
        "max_tokens": 500,
    }
    request = _make_post_request(app, payload, surface="chat")
    check = SpendCheck(
        ledger=ledger,
        user_id=user_id,
        key_id=61,
        read_at=0.0,
        account_quota_usd=1.0,
        account_spent_usd=0.0,
    )
    limiter = concurrency.UserConcurrencyLimiter(
        concurrency.static_limits_provider({"free": 2, "pro": 2, "internal": 4, "admin": 0})
    )

    exempt_checked: list[str] = []

    class _MappedExemptResolver:
        async def is_exempt(self, canonical_model: str) -> bool:
            exempt_checked.append(canonical_model)
            return canonical_model == mapped_name

    gen = concurrency.enforce_user_concurrency(
        request=request,
        user={"user_id": user_id, "role": "pro", "is_admin": False, "spend_check": check},
        limiter=limiter,
        router=services.router,
        concurrency_resolver=_MappedExemptResolver(),
        embedding_adapters={},
    )
    try:
        admission = await gen.__anext__()
        assert admission is not None
        assert len(backend.rows) == 1
        snapshot_after = resolve_readonly_routing_snapshot(services, services.router)
        expected_after = concurrency.request_cost_estimate(
            request._body,
            payload,
            [raw_name],
            surface="chat",
            router=services.router,
            embedding_adapters={},
            model_view_lookup=snapshot_after.resolve_model,
        )
        active_res = req_ctx.get().get(req_ctx.SPEND_RESERVATION)
        assert active_res is not None
        assert float(active_res.amount) == pytest.approx(float(expected_after), abs=1e-6)
        assert active_res.amount > Decimal("0.100000")
        if mode == "fixed":
            # canonical_model_id and exempt resolution preserve Anthropic alias mapping to 4.6.
            assert mapped_name in exempt_checked
            assert limiter._slots[f"{user_id}:exempt"].in_use == 1
    finally:
        await gen.aclose()
    backend.settle_gate.set()
    assert await ledger.flush(5)
    assert backend.rows == {}

    # Non-rewritten model names still project only once on the steady-state hot path.
    if mode == "fixed":
        plain_ep = _make_adapter("plain-single-proj", "ep-p1", 15024, pricing=low_price)
        services.live_routing_table.publish(
            _build_bundle(services, "plain-single-proj", plain_ep, revision=1),
            services=services,
        )
        proj_count = 0
        orig_proj = view_mod._project_bundle

        def _count_proj(*args: Any, **kwargs: Any) -> Any:
            nonlocal proj_count
            proj_count += 1
            return orig_proj(*args, **kwargs)

        monkeypatch.setattr(view_mod, "_project_bundle", _count_proj)
        ledger.pause = None
        plain_payload = {
            "model": "plain-single-proj",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 16,
        }
        plain_gen = concurrency.enforce_user_concurrency(
            request=_make_post_request(app, plain_payload, surface="chat"),
            user={"user_id": user_id, "role": "pro", "is_admin": False, "spend_check": check},
            limiter=limiter,
            router=services.router,
            concurrency_resolver=_MappedExemptResolver(),
            embedding_adapters={},
        )
        try:
            await plain_gen.__anext__()
        finally:
            await plain_gen.aclose()
        assert proj_count == 1
        assert await ledger.flush(5)


@pytest.mark.asyncio
async def test_auto_earlier_expensive_candidate_published_during_reachable_visibility_wait_rechecks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When Auto candidate A is initially missing and gets published while reachable() awaits
    get_effective_required_role on boot-seeded candidate B, admission must detect that declared
    candidates changed during reachable() and reserve at A's higher price.
    """
    from decimal import Decimal
    from unittest.mock import AsyncMock

    from serving.shared_spend.ledger import SharedSpendLedger
    from tests.fixtures.shared_spend import FakeSharedBackend

    monkeypatch.setattr(concurrency.detached_tasks, "rejection_log", lambda coro: coro.close())
    monkeypatch.setattr(auto_mode_mod, "auto_mode_enabled", AsyncMock(return_value=True))
    services, db, _op_store, _ = make_default_world()
    bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
    )

    low_price = {"prompt": "1.0", "completion": "2.0"}
    high_price = {"prompt": "100.0", "completion": "200.0"}
    ep_boot_b = _make_adapter("cand-boot-b", "ep-b", 15031, pricing=low_price)
    ep_high_a = _make_adapter("cand-high-a", "ep-a", 15032, pricing=high_price)

    # Seed B as a boot-epoch bundle so AutoMode.reachable awaits model_visibility_resolver for B.
    route_b = RouteConfig(
        adapters=[(ep_boot_b, 1.0)],
        canonical_model_id="cand-boot-b",
        required_role="free",
    )
    table_b = FixedRouter(dispatch_gate=services.security_gate)
    table_b.register_route("cand-boot-b", [(ep_boot_b, 1.0)], required_role="free")
    boot_bundle_b = PublishedModelBundle(
        model_id="cand-boot-b",
        model_type="chat",
        origin="catalog",
        aliases=(),
        required_role="free",
        strategy="fixed",
        stamp=SnapshotStamp(
            epoch="boot",
            model_revision=0,
            provider_revision=0,
            routewise_defaults_revision=0,
        ),
        endpoints=(),
        route=route_b,
        route_table=table_b,
        router=table_b,
    )
    services.live_routing_table.publish(boot_bundle_b, services=services)
    bundle_high_a = _build_bundle(services, "cand-high-a", ep_high_a, revision=1)

    # Profile declares missing high-price A FIRST, then boot-seeded low-price B.
    services.auto_mode = auto_mode_mod.AutoMode(
        parse_auto_config(
            {
                "default_profile": "balanced",
                "profiles": {
                    "balanced": {"candidates": [{"model": "cand-high-a"}, {"model": "cand-boot-b"}]}
                },
            }
        )
    )

    published_during_visibility = False

    class _PublishingVisibilityResolver:
        async def get_effective_required_role(self, model_id: str, default_role: str) -> str:
            nonlocal published_during_visibility
            if model_id == "cand-boot-b" and not published_during_visibility:
                published_during_visibility = True
                # A was already skipped by reachable(); publish A now while awaiting B's role!
                services.live_routing_table.publish(bundle_high_a, services=services)
            return default_role

    services.model_visibility_resolver = _PublishingVisibilityResolver()

    backend = FakeSharedBackend()
    backend.settle_gate = asyncio.Event()
    user_id = "u-auto-vis-race"
    ledger = SharedSpendLedger(backend, instance_id="inst-auto-vis-race")

    app = FastAPI()
    app.state.services = services
    payload = {
        "model": "auto-balanced",
        "messages": [{"role": "user", "content": "hello " * 100}],
        "max_tokens": 500,
    }
    request = _make_post_request(app, payload, surface="chat")
    check = SpendCheck(
        ledger=ledger,
        user_id=user_id,
        key_id=62,
        read_at=0.0,
        account_quota_usd=1.0,
        account_spent_usd=0.0,
    )
    limiter = concurrency.UserConcurrencyLimiter(
        concurrency.static_limits_provider({"free": 2, "pro": 2, "internal": 4, "admin": 0})
    )

    class _NoExemptResolver:
        async def is_exempt(self, _canonical_model: str) -> bool:
            return False

    gen = concurrency.enforce_user_concurrency(
        request=request,
        user={"user_id": user_id, "role": "pro", "is_admin": False, "spend_check": check},
        limiter=limiter,
        router=services.router,
        concurrency_resolver=_NoExemptResolver(),
        embedding_adapters={},
    )
    try:
        admission = await gen.__anext__()
        assert admission is not None
        assert published_during_visibility is True
        assert len(backend.rows) == 1
        assert ledger.holdings()["active"] == 1
        assert ledger.holdings()["queued"] == 0
        snapshot_after = resolve_readonly_routing_snapshot(services, services.router)
        expected_after = concurrency.request_cost_estimate(
            request._body,
            payload,
            ["cand-high-a", "cand-boot-b"],
            surface="chat",
            router=services.router,
            embedding_adapters={},
            model_view_lookup=snapshot_after.resolve_model,
        )
        active_res = req_ctx.get().get(req_ctx.SPEND_RESERVATION)
        assert active_res is not None
        assert float(active_res.amount) == pytest.approx(float(expected_after), abs=1e-6)
        assert active_res.amount > Decimal("0.100000")
    finally:
        await gen.aclose()
    backend.settle_gate.set()
    assert await ledger.flush(5)
    assert backend.rows == {}
    assert limiter._slots[user_id].in_use == 0
    assert INTERACTIVE_LOAD.in_flight("cand-high-a") == 0
    assert INTERACTIVE_LOAD.in_flight("cand-boot-b") == 0
