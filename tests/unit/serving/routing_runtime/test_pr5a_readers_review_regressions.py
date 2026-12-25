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
            routing_snapshot=snapshot,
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
        routing_snapshot=snapshot,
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
        routing_snapshot=resolve_readonly_routing_snapshot(services, services.router),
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
        routing_snapshot=resolve_readonly_routing_snapshot(services, services.router),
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
            routing_snapshot=resolve_readonly_routing_snapshot(services, services.router),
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
        async def reserve(self, amount: float, *, operation: str = "request") -> tuple[Any, Any]:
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
        routing_snapshot=resolve_readonly_routing_snapshot(services, services.router),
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
