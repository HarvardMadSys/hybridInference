"""Scaling and semantics regression tests for hot-path inference admission (PR 5 Item 1).

Proves that ``enforce_user_concurrency`` (and ``_admit_spend``) never project
the full routing catalog, unrelated models, unrelated endpoints, or
``catalog_seeds`` on fixed-model, alias, Anthropic display-alias, embedding,
or Auto requests, while preserving permissions, disabled providers/routes,
effective weights, Auto reachability, Thinking metadata, and spend reservation.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient

from routing.model_selection import parse_auto_config
from serving import auto_mode as auto_mode_mod
from serving.adapters.base import ModelConfig
from serving.config.model_visibility import ModelVisibilityResolver
from serving.routing_runtime import view as view_mod
from serving.routing_runtime.seeding import capture_catalog_inputs
from serving.servers import concurrency
from serving.servers.auth import verify_api_key
from serving.servers.concurrency import UserConcurrencyLimiter
from serving.servers.deps import (
    get_embedding_adapters,
    get_model_concurrency_resolver,
    get_router,
    get_user_concurrency_limiter,
)
from serving.servers.embedding_fallback import FallbackEmbeddingAdapter
from serving.spend_ledger import SpendCheck, SpendLedger
from tests.fixtures.routing_runtime import (
    KEY,
    ControlledAdapter,
    bind_versioned_reconciler,
    make_default_world,
)

logger = logging.getLogger(__name__)


def _make_endpoint(
    model_id: str,
    route_id: str,
    port: int,
    *,
    model_type: str = "chat",
    provider: str = "openai_compat",
    pricing: dict[str, str] | None = None,
    reasoning_effort_map: dict[str, Any] | None = None,
    strict_reasoning: bool = False,
    default_reasoning_effort: str | None = None,
) -> ControlledAdapter:
    cfg = ModelConfig(
        id=model_id,
        name=model_id,
        provider=provider,
        base_url=f"http://127.0.0.1:{port}",
        api_key=KEY,
        model_type=model_type,
        endpoint_id=f"{model_id}:{route_id}",
        pricing=pricing if pricing is not None else {"prompt": "1.0", "completion": "2.0"},
        context_length=128000,
        max_output_length=8192,
        reasoning_effort_map=dict(reasoning_effort_map or {}),
        strict_reasoning=strict_reasoning,
        default_reasoning_effort=default_reasoning_effort,
        route_metadata={
            "route_id": route_id,
            "upstream_provider": provider,
            "route_provider": provider,
            "key_provider": provider,
            "adapter_kind": "openai_compat",
        },
    )
    return ControlledAdapter(cfg)


class _ExemptResolver:
    def __init__(self, exempt_models: set[str]) -> None:
        self._exempt = set(exempt_models)

    async def is_exempt(self, model_id: str) -> bool:
        return model_id in self._exempt


def _build_scaled_world(unrelated_count: int) -> tuple[Any, Any, Any, Any]:
    """Build a seeded runtime world with *unrelated_count* multi-endpoint filler models."""
    services, db, op_store, _ = make_default_world()

    # Target fixed chat model with alias + thinking config.
    target_fast = _make_endpoint(
        "target-chat",
        "target-fast",
        10101,
        provider="provider-fast",
        pricing={"prompt": "2.0", "completion": "6.0"},
        reasoning_effort_map={"none": {"enable_thinking": False}},
        strict_reasoning=True,
        default_reasoning_effort="high",
    )
    target_deep = _make_endpoint(
        "target-chat",
        "target-deep",
        10102,
        provider="provider-deep",
        pricing={"prompt": "3.0", "completion": "8.0"},
        reasoning_effort_map={"high": {"enable_thinking": True}},
        strict_reasoning=True,
        default_reasoning_effort="high",
    )
    services.router.register_route(
        "target-chat",
        [(target_fast, 1.0), (target_deep, 1.0)],
        aliases=["target-alias"],
        required_role="free",
    )

    # Anthropic display alias target ("claude-3-5-sonnet-latest" -> "claude-sonnet-4.6").
    sonnet_ep = _make_endpoint(
        "claude-sonnet-4.6",
        "sonnet-ep",
        10103,
        provider="anthropic",
        pricing={"prompt": "3.0", "completion": "15.0"},
        reasoning_effort_map={"low": "low", "high": "high"},
    )
    services.router.register_route(
        "claude-sonnet-4.6",
        [(sonnet_ep, 1.0)],
        aliases=["sonnet-alias"],
        required_role="pro",
    )

    # Second Auto candidate (free tier: $5/M completion -> $0.025 for 5000 tokens, above flat min).
    cand_free_ep = _make_endpoint(
        "auto-cand-free",
        "cand-free-ep",
        10104,
        provider="provider-free",
        pricing={"prompt": "1.0", "completion": "5.0"},
        reasoning_effort_map={"low": "low"},
    )
    services.router.register_route(
        "auto-cand-free",
        [(cand_free_ep, 1.0)],
        required_role="free",
    )

    # Target embedding model with alias.
    emb_ep = _make_endpoint(
        "target-embed",
        "emb-ep",
        10105,
        model_type="embedding",
        provider="embed-provider",
        pricing={"prompt": "0.25", "completion": "0"},
    )
    emb_adapter = FallbackEmbeddingAdapter(
        [emb_ep],
        dispatch_gate=services.security_gate,
        model_id="target-embed",
    )
    services.router.register_embedding_route(
        "target-embed",
        [(emb_ep, 1.0)],
        aliases=["target-embed-alias"],
        required_role="free",
    )
    services.embedding_adapters = {
        "target-embed": emb_adapter,
        "target-embed-alias": emb_adapter,
    }

    # Unrelated filler models (2 endpoints each + catalog seeds).
    for idx in range(unrelated_count):
        mid = f"filler-model-{idx:03d}"
        ep1 = _make_endpoint(mid, f"r1-{idx}", 11000 + idx * 2, provider=f"filler-p-{idx % 5}")
        ep2 = _make_endpoint(mid, f"r2-{idx}", 11001 + idx * 2, provider=f"filler-q-{idx % 5}")
        services.router.register_route(
            mid,
            [(ep1, 1.0), (ep2, 1.0)],
            aliases=[f"filler-alias-{idx:03d}"],
            required_role="free",
        )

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

    auto_cfg = parse_auto_config(
        {
            "default_profile": "fast",
            "profiles": {
                "fast": {
                    "candidates": [
                        {"model": "auto-cand-free"},
                        {"model": "claude-sonnet-4.6"},
                    ]
                }
            },
        }
    )
    services.auto_mode = auto_mode_mod.AutoMode(auto_cfg)
    return services, db, op_store, reconciler


def _make_admission_app(
    services: Any,
    *,
    role: str = "pro",
    exempt_models: set[str] | None = None,
    limiter: UserConcurrencyLimiter | None = None,
    quota_usd: float = 100.0,
) -> tuple[FastAPI, UserConcurrencyLimiter, SpendLedger]:
    active_limiter = (
        limiter
        if limiter is not None
        else UserConcurrencyLimiter(
            concurrency.static_limits_provider({"free": 4, "pro": 4, "internal": 4, "admin": 0})
        )
    )
    ledger = SpendLedger(None)
    app = FastAPI()
    app.state.services = services
    app.dependency_overrides[get_router] = lambda: services.router
    app.dependency_overrides[get_embedding_adapters] = lambda: services.embedding_adapters or {}
    app.dependency_overrides[get_user_concurrency_limiter] = lambda: active_limiter
    app.dependency_overrides[get_model_concurrency_resolver] = lambda: _ExemptResolver(
        exempt_models or set()
    )
    app.dependency_overrides[verify_api_key] = lambda: {
        "user_id": "u-scale",
        "role": role,
        "is_admin": False,
        "spend_check": SpendCheck(
            ledger=ledger,
            user_id="u-scale",
            key_id=None,
            read_at=0.0,
            account_quota_usd=quota_usd,
            account_spent_usd=0.0,
        ),
    }

    @app.post("/v1/chat/completions")
    @concurrency.estimated_as("chat")
    async def _chat(_adm=Depends(concurrency.enforce_user_concurrency)):
        normal_slot = active_limiter._slots.get("u-scale")
        exempt_slot = active_limiter._slots.get("u-scale:exempt")
        return {
            "normal_in_flight": normal_slot.in_use if normal_slot is not None else 0,
            "exempt_in_flight": exempt_slot.in_use if exempt_slot is not None else 0,
        }

    @app.post("/v1/messages")
    @concurrency.estimated_as("messages")
    async def _messages(_adm=Depends(concurrency.enforce_user_concurrency)):
        return {"ok": True}

    @app.post("/v1/embeddings")
    @concurrency.estimated_as("embeddings")
    async def _embeddings(_adm=Depends(concurrency.enforce_user_concurrency)):
        return {"ok": True}

    return app, active_limiter, ledger


@pytest.mark.asyncio
@pytest.mark.parametrize("unrelated_count", [5, 50, 200])
async def test_hotpath_admission_work_is_constant_as_unrelated_models_scale(
    unrelated_count: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fixed, alias, Anthropic display alias, embedding, and Auto admission stay O(1)/O(K) across N=5,50,200."""
    services, _db, _op_store, _reconciler = _build_scaled_world(unrelated_count)
    monkeypatch.setattr(auto_mode_mod, "auto_mode_enabled", AsyncMock(return_value=True))

    projected_models: list[str] = []
    baseline_models: list[str] = []
    full_snapshot_calls = 0

    orig_project = view_mod._project_bundle
    orig_baseline = view_mod._build_catalog_baseline_view
    orig_reconciler_snapshot = _reconciler.readonly_snapshot

    def _spy_project(bundle: Any, **kwargs: Any) -> Any:
        projected_models.append(bundle.model_id)
        return orig_project(bundle, **kwargs)

    def _spy_baseline(seed: Any) -> Any:
        baseline_models.append(seed.model_id)
        return orig_baseline(seed)

    def _spy_snapshot(*args: Any, **kwargs: Any) -> Any:
        nonlocal full_snapshot_calls
        full_snapshot_calls += 1
        return orig_reconciler_snapshot(*args, **kwargs)

    monkeypatch.setattr(view_mod, "_project_bundle", _spy_project)
    monkeypatch.setattr(view_mod, "_build_catalog_baseline_view", _spy_baseline)
    monkeypatch.setattr(_reconciler, "readonly_snapshot", _spy_snapshot)

    app, _limiter, _ledger = _make_admission_app(
        services,
        role="pro",
        exempt_models={"target-chat"},
    )

    def _reset_counts() -> None:
        nonlocal full_snapshot_calls
        projected_models.clear()
        baseline_models.clear()
        full_snapshot_calls = 0

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Fixed canonical model -> must project ONLY target-chat (1 bundle), 0 baselines, 0 full snapshots.
        _reset_counts()
        r_fixed = await client.post(
            "/v1/chat/completions",
            json={
                "model": "target-chat",
                "max_tokens": 500,
                "messages": [{"role": "user", "content": "hello"}],
            },
        )
        assert r_fixed.status_code == 200
        assert r_fixed.json() == {"normal_in_flight": 0, "exempt_in_flight": 1}
        assert (
            full_snapshot_calls == 0
            and baseline_models == []
            and projected_models == ["target-chat"]
        ), (
            f"unrelated_count={unrelated_count}: full_snapshot_calls={full_snapshot_calls}, "
            f"projected_count={len(projected_models)}, baseline_count={len(baseline_models)}"
        )

        # 2. Catalog alias -> must project ONLY target-chat (1 bundle), 0 baselines, 0 full snapshots.
        _reset_counts()
        r_alias = await client.post(
            "/v1/chat/completions",
            json={
                "model": "target-alias",
                "max_tokens": 500,
                "messages": [{"role": "user", "content": "hello"}],
            },
        )
        assert r_alias.status_code == 200
        assert r_alias.json() == {"normal_in_flight": 0, "exempt_in_flight": 1}
        assert full_snapshot_calls == 0
        assert baseline_models == []
        assert projected_models == ["target-chat"]

        # 3. Anthropic display alias ("claude-3-5-sonnet-latest" -> "claude-sonnet-4.6").
        _reset_counts()
        r_anth = await client.post(
            "/v1/messages",
            json={
                "model": "claude-3-5-sonnet-latest",
                "max_tokens": 500,
                "messages": [{"role": "user", "content": "hello"}],
            },
        )
        assert r_anth.status_code == 200
        assert full_snapshot_calls == 0
        assert baseline_models == []
        assert projected_models == ["claude-sonnet-4.6"]

        # 4. Embedding alias -> must project ONLY target-embed (1 bundle), 0 baselines, 0 full snapshots.
        _reset_counts()
        r_emb = await client.post(
            "/v1/embeddings",
            json={"model": "target-embed-alias", "input": "embedding text"},
        )
        assert r_emb.status_code == 200
        assert full_snapshot_calls == 0
        assert baseline_models == []
        assert projected_models == ["target-embed"]

        # 5. Auto model -> must project ONLY the 2 candidates of its tier, 0 unrelated fillers, 0 baselines.
        _reset_counts()
        r_auto = await client.post(
            "/v1/chat/completions",
            json={
                "model": "auto-fast",
                "max_tokens": 500,
                "messages": [{"role": "user", "content": "hello"}],
            },
        )
        assert r_auto.status_code == 200
        assert full_snapshot_calls == 0
        assert baseline_models == []
        assert sorted(projected_models) == ["auto-cand-free", "claude-sonnet-4.6"]
        assert not any(mid.startswith("filler-") for mid in projected_models)


@pytest.mark.asyncio
async def test_hotpath_admission_preserves_permissions_disabled_weights_auto_thinking_and_spend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Single-model admission lookup preserves permissions, disabled routes, weights, Auto, Thinking, and spend."""
    services, db, op_store, reconciler = _build_scaled_world(20)
    monkeypatch.setattr(auto_mode_mod, "auto_mode_enabled", AsyncMock(return_value=True))

    # 0. Boot-epoch ModelVisibilityResolver tightening works via single-model Auto lookup.
    boot_override_store = SimpleNamespace(
        get_model_visibility_override=AsyncMock(
            side_effect=lambda mid: (
                {"model_id": mid, "required_role": "admin"} if mid == "claude-sonnet-4.6" else None
            )
        )
    )
    boot_reachable_pro = await services.auto_mode.reachable(
        "auto-fast",
        services.router,
        {"role": "pro", "user_id": "u-scale"},
        ModelVisibilityResolver(boot_override_store),
        app_services=services,
        model_view_lookup=lambda key: view_mod.resolve_readonly_model_view(
            services, key, services.router
        ),
    )
    assert "auto-cand-free" in boot_reachable_pro
    assert "claude-sonnet-4.6" not in boot_reachable_pro

    await reconciler.reconcile_all(op_store=op_store, start_managed=False)

    # Clear legacy mirrors to prove hot-path admission reads LiveRoutingTable, not router.routes.
    services.router.routes.clear()
    services.router.embedding_routes.clear()
    assert services.embedding_adapters is not None
    services.embedding_adapters.clear()

    recorded_reservations: list[float] = []
    original_reserve = SpendCheck.reserve

    async def _spy_reserve(self: SpendCheck, amount: float, **kwargs: Any):
        recorded_reservations.append(amount)
        return await original_reserve(self, amount, **kwargs)

    monkeypatch.setattr(SpendCheck, "reserve", _spy_reserve)

    # 1. Free caller on auto-fast cannot access pro candidate claude-sonnet-4.6 -> reserves at
    #    auto-cand-free ($5/M completion -> ~$0.025 for 5000 tokens) rather than
    #    claude-sonnet-4.6 ($15/M completion -> ~$0.075 for 5000 tokens).
    free_app, _free_limiter, _free_ledger = _make_admission_app(services, role="free")
    pro_app, _pro_limiter, _pro_ledger = _make_admission_app(services, role="pro")

    async with AsyncClient(transport=ASGITransport(app=free_app), base_url="http://test") as client:
        r_free_auto = await client.post(
            "/v1/chat/completions",
            json={
                "model": "auto-fast",
                "max_tokens": 5000,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert r_free_auto.status_code == 200
    free_auto_reserved = recorded_reservations[-1]

    async with AsyncClient(transport=ASGITransport(app=pro_app), base_url="http://test") as client:
        r_pro_auto = await client.post(
            "/v1/chat/completions",
            json={
                "model": "auto-fast",
                "max_tokens": 5000,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert r_pro_auto.status_code == 200
    pro_auto_reserved = recorded_reservations[-1]
    assert pro_auto_reserved >= 0.075
    assert 0.02 <= free_auto_reserved < 0.04

    # 2. Tighten auto-cand-free to pro via RoutingSecurityGate -> free caller has 0 reachable
    #    candidates so Auto reservation drops to the flat minimum (no privileged candidate leak).
    services.security_gate.observe_local_role_tightening("auto-cand-free", "pro")
    async with AsyncClient(transport=ASGITransport(app=free_app), base_url="http://test") as client:
        r_free_after_tighten = await client.post(
            "/v1/chat/completions",
            json={
                "model": "auto-fast",
                "max_tokens": 5000,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert r_free_after_tighten.status_code == 200
    assert recorded_reservations[-1] < free_auto_reserved

    # 3. Disable provider-deep & zero-weight target-deep -> Thinking view reflects only target-fast
    #    ("none") while keeping default_effort="high", and weight override is respected.
    db.weights[("target-chat", "target-deep")] = 0.0
    db.bump("target-chat")
    await reconciler.reconcile_all(op_store=op_store, start_managed=False)
    services.security_gate.observe_disabled_providers(["provider-deep"])

    single_view = view_mod.resolve_readonly_model_view(services, "target-alias", services.router)
    assert single_view is not None
    assert single_view.model_id == "target-chat"
    assert [ep.route_id for ep in single_view.eligible_endpoints] == ["target-fast"]
    assert single_view.reasoning_policy is not None
    eligible_ids = {ep.endpoint_id for ep in single_view.eligible_endpoints}
    supported_efforts = [
        level
        for level in single_view.reasoning_policy.supported_efforts
        if single_view.reasoning_policy.endpoints[level] & eligible_ids
    ]
    assert supported_efforts == ["none"]

    # 4. Reconciled DB visibility tightening on claude-sonnet-4.6 works via single-model Auto lookup.
    db.visibility_overrides["claude-sonnet-4.6"] = "admin"
    db.bump("claude-sonnet-4.6")
    await reconciler.reconcile_all(op_store=op_store, start_managed=False)
    reachable_pro = await services.auto_mode.reachable(
        "auto-fast",
        services.router,
        {"role": "pro", "user_id": "u-scale"},
        None,
        app_services=services,
        model_view_lookup=lambda key: view_mod.resolve_readonly_model_view(
            services, key, services.router
        ),
    )
    assert "auto-cand-free" in reachable_pro
    assert "claude-sonnet-4.6" not in reachable_pro

    # 5. Retiring target-chat immediately hides it from single-model admission lookup and
    #    exempt slot canonicalization.
    await reconciler.retire_catalog_model_and_cleanup_visibility("target-chat", op_store=op_store)
    await reconciler.live_table.await_drain_tasks()
    assert view_mod.resolve_readonly_model_view(services, "target-chat", services.router) is None
    assert view_mod.resolve_readonly_model_view(services, "target-alias", services.router) is None
