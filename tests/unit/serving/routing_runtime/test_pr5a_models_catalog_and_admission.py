"""PR 5a Batch 5a-2 tests: model listings, internal catalog/grants, and admission read-only snapshots."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient

from routing.endpoints import LAB_MACHINE_METADATA_KEY
from routing.model_selection import parse_auto_config
from routing.routers import FixedRouter, RouteConfig
from serving import auto_mode as auto_mode_mod
from serving.adapters import ModelConfig
from serving.config.model_visibility import ModelVisibilityResolver
from serving.config.settings import get_settings
from serving.model_access import ModelAccessDenial, model_view_access_denial
from serving.model_catalog import (
    agent_model_reasoning,
    agent_model_reasoning_efforts,
    agent_visible_models,
)
from serving.routing_runtime.bundle import PublishedModelBundle
from serving.routing_runtime.seeding import capture_catalog_inputs
from serving.routing_runtime.snapshot import SnapshotStamp
from serving.routing_runtime.view import resolve_readonly_routing_snapshot
from serving.servers import concurrency
from serving.servers.auth import optional_verify_api_key, verify_api_key
from serving.servers.deps import (
    get_auto_mode,
    get_embedding_adapters,
    get_model_concurrency_resolver,
    get_model_visibility_resolver,
    get_operational_store,
    get_router,
    get_user_concurrency_limiter,
)
from serving.servers.embedding_fallback import FallbackEmbeddingAdapter
from serving.servers.routers import agent_grants, internal_lookups, models as models_router
from serving.servers.routers.internal_auth import ENV_DISPATCH_TOKEN
from serving.spend_ledger import SpendCheck, SpendLedger
from tests.fixtures.routing_runtime import (
    KEY,
    ControlledAdapter,
    assert_models_catalog_admission_dual_read_parity,
    bind_versioned_reconciler,
    make_default_world,
)

if TYPE_CHECKING:
    from datetime import datetime

pytestmark = pytest.mark.unit

_DISPATCH = "pr5a-2-dispatch-token"
_INTERNAL_AUTH = {"Authorization": f"Bearer {_DISPATCH}"}


@pytest.fixture(autouse=True)
def _signing_secret(monkeypatch: pytest.MonkeyPatch):
    """Ensure API_KEY_SECRET is set for grant minting and never leaks cached settings."""
    monkeypatch.setenv("API_KEY_SECRET", "pr5a-2-test-api-key-secret")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class _FakeInternalUserStore:
    """Minimal operational store double for /internal/model-catalog and /internal/agent-grants."""

    def __init__(self, users: dict[str, dict[str, Any]]) -> None:
        self.users = users
        self.grants: dict[tuple[str, str], dict[str, Any]] = {}

    async def get_user_by_id(self, user_id: str) -> dict[str, Any] | None:
        return self.users.get(user_id)

    async def get_quota_context_for_user(self, _user_id: str) -> list[dict[str, Any]]:
        return []

    async def get_organization(self, _org_id: str) -> dict[str, Any] | None:
        return None

    async def upsert_agent_grant(
        self,
        *,
        grant_id: str,
        user_id: str,
        external_job_id: str,
        external_attempt_id: str,
        allowed_models: list[str],
        expires_at: datetime,
    ) -> dict[str, Any]:
        key = (external_job_id, external_attempt_id)
        existing = self.grants.get(key)
        if existing is not None:
            return existing
        row = {
            "grant_id": grant_id,
            "user_id": user_id,
            "external_job_id": external_job_id,
            "external_attempt_id": external_attempt_id,
            "allowed_models": list(allowed_models),
            "expires_at": expires_at,
            "revoked_at": None,
        }
        self.grants[key] = row
        return row


class _ExemptResolver:
    def __init__(self, exempt_models: set[str]) -> None:
        self._exempt = set(exempt_models)

    async def is_exempt(self, model_id: str) -> bool:
        return model_id in self._exempt


def _make_endpoint(
    model_id: str,
    endpoint_id: str,
    port: int,
    *,
    model_type: str = "chat",
    provider: str = "chutes",
    pricing: dict[str, str] | None = None,
    context_length: int = 16384,
    max_output_length: int = 4096,
    supports_tools: bool = True,
    supports_structured_output: bool = True,
    supported_params: list[str] | None = None,
    reasoning_efforts: list[str] | None = None,
    reasoning_effort_map: dict[str, str] | None = None,
    strict_reasoning: bool = False,
    default_reasoning_effort: str | None = None,
    is_lab: bool = False,
    on_demand: bool = False,
) -> ControlledAdapter:
    cfg = ModelConfig(
        id=model_id,
        name=f"Display {model_id}",
        provider=provider,
        base_url=f"http://127.0.0.1:{port}/v1",
        api_key=KEY,
        model_type=model_type,
        endpoint_id=endpoint_id,
        context_length=context_length,
        max_output_length=max_output_length,
        supports_tools=supports_tools,
        supports_structured_output=supports_structured_output,
        supported_params=list(supported_params or ["temperature", "top_p", "max_tokens"]),
        reasoning_efforts=list(reasoning_efforts or []),
        reasoning_effort_map=dict(reasoning_effort_map or {}),
        strict_reasoning=strict_reasoning,
        default_reasoning_effort=default_reasoning_effort,
        pricing=dict(pricing or {"prompt": "1.0", "completion": "2.0"}),
        deployment_type="provider_api",
        route_metadata={LAB_MACHINE_METADATA_KEY: "lab-gpu-1"} if is_lab else {},
        on_demand=on_demand,
    )
    return ControlledAdapter(cfg)


def _build_rich_catalog_world():
    """Build a multi-model runtime world covering Thinking, completions, embeddings, and Auto."""
    services, db, op_store, _ = make_default_world()

    # 1. Strict Thinking model with two routes (different levels) + alias + lab route.
    strict_lab = _make_endpoint(
        "strict-think",
        "strict-lab",
        9200,
        provider="lab-provider",
        pricing={"prompt": "0.1", "completion": "0.2"},
        strict_reasoning=True,
        default_reasoning_effort="max",
        reasoning_effort_map={"none": "none"},
        is_lab=True,
    )
    strict_fast = _make_endpoint(
        "strict-think",
        "strict-fast",
        9201,
        provider="chutes",
        pricing={"prompt": "1.0", "completion": "3.0"},
        context_length=32768,
        max_output_length=4096,
        strict_reasoning=True,
        default_reasoning_effort="max",
        reasoning_effort_map={"none": "none"},
    )
    strict_deep = _make_endpoint(
        "strict-think",
        "strict-deep",
        9202,
        provider="chutes",
        pricing={"prompt": "2.0", "completion": "6.0"},
        context_length=65536,
        max_output_length=8192,
        strict_reasoning=True,
        default_reasoning_effort="max",
        reasoning_effort_map={"max": "high"},
    )
    services.router.register_route(
        "strict-think",
        [(strict_lab, 1.0), (strict_fast, 1.0), (strict_deep, 1.0)],
        aliases=["strict-alias"],
        required_role="free",
    )

    # 2. Legacy chat model with mapped reasoning effort, pro-only role, and alias.
    pro_ep = _make_endpoint(
        "claude-sonnet-4.6",
        "pro-ep",
        9203,
        provider="chutes",
        pricing={"prompt": "3.0", "completion": "15.0"},
        reasoning_effort_map={"low": "low", "high": "high"},
        on_demand=True,
    )
    services.router.register_route(
        "claude-sonnet-4.6",
        [(pro_ep, 1.0)],
        aliases=["sonnet-latest"],
        required_role="pro",
    )

    # 3. Text-completion model (must be marked completions in OpenAI /v1/models,
    #    omitted from Anthropic /v1/models and Cloud Agent /internal/model-catalog).
    comp_ep = _make_endpoint(
        "base-completion",
        "comp-ep",
        9204,
        model_type="completion",
        pricing={"prompt": "0.5", "completion": "1.5"},
        supports_tools=False,
        supports_structured_output=False,
        reasoning_effort_map={"high": "high"},
    )
    services.router.register_route(
        "base-completion",
        [(comp_ep, 1.0)],
        aliases=["base-alias"],
        required_role="free",
    )

    # 4. Multi-backend Embedding model (FallbackEmbeddingAdapter) + alias.
    emb_primary = _make_endpoint(
        "embed-v1",
        "emb-primary",
        9205,
        model_type="embedding",
        provider="embed-primary",
        pricing={"prompt": "0.2", "completion": "0"},
        context_length=8192,
        max_output_length=0,
        supports_tools=False,
        supports_structured_output=False,
    )
    emb_backup = _make_endpoint(
        "embed-v1",
        "emb-backup",
        9206,
        model_type="embedding",
        provider="embed-backup",
        pricing={"prompt": "0.4", "completion": "0"},
        context_length=8192,
        max_output_length=0,
        supports_tools=False,
        supports_structured_output=False,
    )
    emb_fallback = FallbackEmbeddingAdapter(
        [emb_primary, emb_backup],
        dispatch_gate=services.security_gate,
        model_id="embed-v1",
    )
    services.router.register_embedding_route(
        "embed-v1",
        [(emb_primary, 1.0), (emb_backup, 1.0)],
        aliases=["embed-alias"],
        required_role="free",
    )
    services.embedding_adapters = {
        "embed-v1": emb_fallback,
        "embed-alias": emb_fallback,
    }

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
            "default_profile": "balanced",
            "profiles": {
                "balanced": {
                    "candidates": [
                        {"model": "strict-think"},
                        {"model": "claude-sonnet-4.6"},
                    ]
                }
            },
        }
    )
    services.auto_mode = auto_mode_mod.AutoMode(auto_cfg)
    return services, db, op_store, reconciler


@pytest.mark.asyncio
async def test_same_version_dual_read_parity_across_listings_catalog_and_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Snapshot path and legacy mirror path agree byte-for-byte at the same version."""
    services, db, op_store, reconciler = _build_rich_catalog_world()
    monkeypatch.setattr(models_router, "auto_mode_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(auto_mode_mod, "auto_mode_enabled", AsyncMock(return_value=True))

    # Boot epoch parity for both free and pro callers.
    for role in ("free", "pro"):
        await assert_models_catalog_admission_dual_read_parity(
            services,
            user_ctx={"role": role, "user_id": f"user-{role}"},
            auto_mode=services.auto_mode,
        )

    # Reconcile all models (including zero-weighting strict-deep to prove disabled/zero-weight
    # exclusion from Thinking levels) and verify post-reconcile same-version parity.
    db.weights[("strict-think", "strict-deep")] = 0.0
    db.bump("strict-think")
    await reconciler.reconcile_all(op_store=op_store, start_managed=False)

    for role in ("free", "pro"):
        await assert_models_catalog_admission_dual_read_parity(
            services,
            user_ctx={"role": role, "user_id": f"user-{role}"},
            auto_mode=services.auto_mode,
        )

    # Check exact semantic expectations on the OpenAI listing, Anthropic listing, and Agent catalog.
    listing = await models_router._build_model_list_async(
        services.router,
        services.embedding_adapters or {},
        user_ctx={"role": "pro"},
        auto_mode=services.auto_mode,
        app_services=services,
    )
    by_id = {item.id: item for item in listing.data}
    # Primary config skips the lab route, so owned_by comes from strict-fast ("chutes").
    assert by_id["strict-think"].owned_by == "chutes"
    # Zero-weighted strict-deep is excluded from supported_efforts while preserving default_effort.
    assert by_id["strict-think"].reasoning == {
        "supported_efforts": ["none"],
        "default_effort": "max",
    }
    assert by_id["claude-sonnet-4.6"].reasoning == {"supported_efforts": ["low", "high"]}
    assert by_id["base-completion"].supported_features == ["completions"]
    assert by_id["base-completion"].reasoning is None
    assert by_id["embed-v1"].supported_features == ["embeddings"]
    assert by_id["embed-v1"].owned_by == "embed-primary"
    assert "auto" in by_id and "auto-balanced" in by_id

    anthropic_list = await models_router._format_anthropic_model_list(
        services.router,
        user_ctx={"role": "pro"},
        auto_mode=services.auto_mode,
        app_services=services,
    )
    anth_by_id = {item["id"]: item for item in anthropic_list["data"]}
    assert "strict-think" in anth_by_id
    assert "claude-sonnet-4.6" in anth_by_id
    assert anth_by_id["claude-sonnet-4.6"]["capabilities"]["effort"]["high"]["supported"] is True
    assert "base-completion" not in anth_by_id
    assert "embed-v1" not in anth_by_id
    assert "auto" in anth_by_id

    visible_pro = await agent_visible_models(
        services.router, user_ctx={"role": "pro"}, app_services=services
    )
    assert visible_pro == ["strict-think", "claude-sonnet-4.6"]
    assert "base-completion" not in visible_pro
    assert "embed-v1" not in visible_pro
    efforts, defaults = agent_model_reasoning(services.router, visible_pro, app_services=services)
    assert efforts == {
        "strict-think": ["none"],
        "claude-sonnet-4.6": ["low", "high"],
    }
    assert defaults == {"strict-think": "max"}
    assert (
        agent_model_reasoning_efforts(services.router, visible_pro, app_services=services)
        == efforts
    )


@pytest.mark.asyncio
async def test_role_visibility_boot_override_and_security_gate_tightening() -> None:
    """Boot visibility overrides, post-boot DB overrides, and local security-gate tightenings hold."""
    services, db, op_store, reconciler = _build_rich_catalog_world()

    # Boot epoch: ModelVisibilityResolver tightens strict-think from free -> pro while
    # claude-sonnet-4.6 stays fail-closed to its seeded security_gate role ("pro") until reconcile.
    override_store = SimpleNamespace(
        get_model_visibility_override=AsyncMock(
            side_effect=lambda mid: (
                {"model_id": mid, "required_role": "pro"}
                if mid == "strict-think"
                else (
                    {"model_id": mid, "required_role": "free"}
                    if mid == "claude-sonnet-4.6"
                    else None
                )
            )
        )
    )
    resolver = ModelVisibilityResolver(override_store)
    boot_snapshot = resolve_readonly_routing_snapshot(services, services.router)
    assert boot_snapshot is not None
    assert boot_snapshot.models["strict-think"].effective_required_role is None
    assert (
        await model_view_access_denial(
            boot_snapshot.models["strict-think"],
            {"role": "free"},
            visibility_resolver=resolver,
            grant_scope=False,
        )
        is ModelAccessDenial.ROLE
    )
    # Fail-closed baseline policy on security_gate matches BoundRequestExecution.check_access.
    assert (
        await model_view_access_denial(
            boot_snapshot.models["claude-sonnet-4.6"],
            {"role": "free"},
            visibility_resolver=resolver,
            grant_scope=False,
        )
        is ModelAccessDenial.ROLE
    )

    # Boot epoch local tightening via RoutingSecurityGate denies free callers immediately even
    # without a visibility override.
    services.security_gate.observe_local_role_tightening("strict-think", "pro")
    tightened_snapshot = resolve_readonly_routing_snapshot(services, services.router)
    assert tightened_snapshot is not None
    assert (
        await model_view_access_denial(
            tightened_snapshot.models["strict-think"],
            {"role": "free"},
            visibility_resolver=None,
            grant_scope=False,
        )
        is ModelAccessDenial.ROLE
    )
    free_listing = await models_router._build_model_list_async(
        services.router,
        services.embedding_adapters or {},
        None,
        user_ctx={"role": "free"},
        app_services=services,
    )
    free_ids = {item.id for item in free_listing.data}
    assert "strict-think" not in free_ids
    assert "base-completion" in free_ids

    # Post-boot reconciled bundle commits DB visibility overrides into effective_required_role
    # and security_gate, lowering claude-sonnet-4.6 to free and raising strict-think to admin.
    db.visibility_overrides["claude-sonnet-4.6"] = "free"
    db.visibility_overrides["strict-think"] = "admin"
    db.bump("claude-sonnet-4.6")
    db.bump("strict-think")
    await reconciler.reconcile_all(op_store=op_store, start_managed=False)

    reconciled_free = await agent_visible_models(
        services.router,
        user_ctx={"role": "free", "disabled_models": []},
        app_services=services,
    )
    assert reconciled_free == ["claude-sonnet-4.6"]
    reconciled_admin = await agent_visible_models(
        services.router,
        user_ctx={"role": "admin", "disabled_models": ["claude-sonnet-4.6"]},
        app_services=services,
    )
    assert reconciled_admin == ["strict-think"]


@pytest.mark.asyncio
async def test_internal_model_catalog_agent_grants_and_shadow_ambiguity_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP /internal/model-catalog & /internal/agent-grants read one snapshot and flag 503 ambiguity."""
    monkeypatch.setenv(ENV_DISPATCH_TOKEN, _DISPATCH)
    services, _db, op_store, reconciler = _build_rich_catalog_world()
    await reconciler.reconcile_all(op_store=op_store, start_managed=False)

    internal_store = _FakeInternalUserStore(
        {
            "u-free": {"id": "u-free", "role": "free", "status": "active", "preferences": {}},
            "u-pro": {"id": "u-pro", "role": "pro", "status": "active", "preferences": {}},
        }
    )

    app = FastAPI()
    app.state.services = services
    app.include_router(internal_lookups.router)
    app.include_router(agent_grants.router)
    app.dependency_overrides[get_operational_store] = lambda: internal_store
    app.dependency_overrides[get_router] = lambda: services.router
    app.dependency_overrides[get_model_visibility_resolver] = lambda: None

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp_free = await client.get(
            "/internal/model-catalog?user_id=u-free", headers=_INTERNAL_AUTH
        )
        assert resp_free.status_code == 200
        body_free = resp_free.json()
        assert body_free["models"] == ["strict-think"]
        assert body_free["aliases"] == {"strict-alias": "strict-think"}
        assert body_free["reasoning_efforts"] == {"strict-think": ["none", "max"]}
        assert body_free["default_reasoning_efforts"] == {"strict-think": "max"}

        resp_pro = await client.get("/internal/model-catalog?user_id=u-pro", headers=_INTERNAL_AUTH)
        assert resp_pro.status_code == 200
        body_pro = resp_pro.json()
        assert body_pro["models"] == ["strict-think", "claude-sonnet-4.6"]
        assert body_pro["aliases"] == {
            "strict-alias": "strict-think",
            "sonnet-latest": "claude-sonnet-4.6",
        }
        assert body_pro["reasoning_efforts"] == {
            "strict-think": ["none", "max"],
            "claude-sonnet-4.6": ["low", "high"],
        }
        assert body_pro["default_reasoning_efforts"] == {"strict-think": "max"}

        grant_resp = await client.post(
            "/internal/agent-grants",
            json={
                "user_id": "u-free",
                "external_job_id": "job-5a2",
                "external_attempt_id": "1",
                "allowed_models": [
                    "strict-think",
                    "claude-sonnet-4.6",
                    "base-completion",
                    "embed-v1",
                ],
            },
            headers=_INTERNAL_AUTH,
        )
        assert grant_resp.status_code == 200
        assert grant_resp.json()["allowed_models"] == ["strict-think"]

    # Ambiguous catalog: model-b declares model-a's canonical id as an alias while model-a
    # remains visible through its own alias -> snapshot detects shadowing and answers 503.
    shadow_services, shadow_db, _shadow_op_store, _ = make_default_world()
    ep_a = _make_endpoint("model-a", "ep-a", 9220)
    ep_b = _make_endpoint("model-b", "ep-b", 9221)
    shadow_services.router.register_route(
        "model-a", [(ep_a, 1.0)], aliases=["alias-a"], required_role="free"
    )
    shadow_inputs = capture_catalog_inputs(
        shadow_services.router,
        embedding_adapters=shadow_services.embedding_adapters,
        model_router_registry=shadow_services.model_router_registry,
    )
    bind_versioned_reconciler(
        shadow_services,
        shadow_db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
        catalog_inputs=shadow_inputs,
    )
    route_b = RouteConfig(
        adapters=[(ep_b, 1.0)],
        canonical_model_id="model-b",
        required_role="free",
    )
    table_b = FixedRouter(dispatch_gate=shadow_services.security_gate)
    table_b.register_route("model-b", [(ep_b, 1.0)], aliases=["model-a"], required_role="free")
    bundle_b = PublishedModelBundle(
        model_id="model-b",
        model_type="chat",
        origin="runtime",
        aliases=("model-a",),
        required_role="free",
        strategy="fixed",
        stamp=SnapshotStamp(
            epoch="0123456789abcdef",
            model_revision=2,
            provider_revision=1,
            routewise_defaults_revision=0,
        ),
        endpoints=(),
        route=route_b,
        route_table=table_b,
        router=table_b,
    )
    shadow_services.live_routing_table.publish(bundle_b, services=shadow_services)
    shadow_snap = resolve_readonly_routing_snapshot(shadow_services, shadow_services.router)
    assert shadow_snap is not None
    # Canonical id wins over colliding alias, so model-a is listed under its canonical name
    # (no openrouter slug rewrite) while /internal/model-catalog still refuses ambiguity with 503.
    shadow_list = await models_router._build_model_list_async(
        shadow_services.router,
        {},
        user_ctx={"role": "free"},
        app_services=shadow_services,
    )
    shadow_by_id = {item.id: item for item in shadow_list.data}
    assert shadow_by_id["model-a"].openrouter is None

    shadow_app = FastAPI()
    shadow_app.state.services = shadow_services
    shadow_app.include_router(internal_lookups.router)
    shadow_app.dependency_overrides[get_operational_store] = lambda: internal_store
    shadow_app.dependency_overrides[get_router] = lambda: shadow_services.router
    shadow_app.dependency_overrides[get_model_visibility_resolver] = lambda: None
    async with AsyncClient(
        transport=ASGITransport(app=shadow_app), base_url="http://test"
    ) as client:
        resp_503 = await client.get(
            "/internal/model-catalog?user_id=u-free", headers=_INTERNAL_AUTH
        )
        assert resp_503.status_code == 503
        assert resp_503.json()["detail"]["error"]["type"] == "ambiguous_model_catalog"


@pytest.mark.asyncio
async def test_concurrency_and_spend_admission_use_readonly_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Admission resolves aliases, exempt slots, dearest chat/embedding/Auto spend via snapshot."""
    services, _db, op_store, reconciler = _build_rich_catalog_world()
    await reconciler.reconcile_all(op_store=op_store, start_managed=False)
    monkeypatch.setattr(auto_mode_mod, "auto_mode_enabled", AsyncMock(return_value=True))

    snapshot = resolve_readonly_routing_snapshot(services, services.router)
    assert snapshot is not None

    # Clear legacy mirrors to prove admission works solely from ReadOnlyRoutingSnapshot.
    services.router.routes.clear()
    services.router.embedding_routes.clear()
    assert services.embedding_adapters is not None
    services.embedding_adapters.clear()

    # Anthropic display alias, context-marker alias, catalog alias, and embedding alias resolve
    # purely via snapshot.
    assert (
        concurrency.canonical_model_id(
            "claude-3-5-sonnet-latest",
            router=services.router,
            embedding_adapters={},
            model_view_lookup=snapshot.resolve_model,
        )
        == "claude-sonnet-4.6"
    )
    assert (
        concurrency.canonical_model_id(
            "claude-sonnet-4-6[1m]",
            router=services.router,
            embedding_adapters={},
            model_view_lookup=snapshot.resolve_model,
        )
        == "claude-sonnet-4.6"
    )
    assert (
        concurrency.canonical_model_id(
            "strict-alias",
            router=services.router,
            embedding_adapters={},
            model_view_lookup=snapshot.resolve_model,
        )
        == "strict-think"
    )
    assert (
        concurrency.canonical_model_id(
            "embed-alias",
            router=services.router,
            embedding_adapters={},
            model_view_lookup=snapshot.resolve_model,
        )
        == "embed-v1"
    )

    # FastAPI end-to-end admission test: exempt slot + spend reservation for Auto & chat models.
    limiter = concurrency.UserConcurrencyLimiter(
        concurrency.static_limits_provider({"free": 1, "pro": 1, "internal": 1, "admin": 0})
    )
    ledger = SpendLedger(None)
    recorded_reservations: list[float] = []
    original_reserve = SpendCheck.reserve

    async def _spy_reserve(self: SpendCheck, amount: float, **kwargs: Any):
        recorded_reservations.append(amount)
        return await original_reserve(self, amount, **kwargs)

    monkeypatch.setattr(SpendCheck, "reserve", _spy_reserve)

    app = FastAPI()
    app.state.services = services
    app.dependency_overrides[get_router] = lambda: services.router
    app.dependency_overrides[get_embedding_adapters] = lambda: {}
    app.dependency_overrides[get_user_concurrency_limiter] = lambda: limiter
    app.dependency_overrides[get_model_concurrency_resolver] = lambda: _ExemptResolver(
        {"strict-think"}
    )
    app.dependency_overrides[verify_api_key] = lambda: {
        "user_id": "u-admit",
        "role": "pro",
        "is_admin": False,
        "spend_check": SpendCheck(
            ledger=ledger,
            user_id="u-admit",
            key_id=None,
            read_at=0.0,
            account_quota_usd=100.0,
            account_spent_usd=0.0,
        ),
    }

    @app.post("/v1/chat/completions")
    @concurrency.estimated_as("chat")
    async def _chat(_adm=Depends(concurrency.enforce_user_concurrency)):
        normal_slot = limiter._slots.get("u-admit")
        exempt_slot = limiter._slots.get("u-admit:exempt")
        return {
            "normal_in_flight": normal_slot.in_use if normal_slot is not None else 0,
            "exempt_in_flight": exempt_slot.in_use if exempt_slot is not None else 0,
        }

    @app.post("/v1/embeddings")
    @concurrency.estimated_as("embeddings")
    async def _embed(_adm=Depends(concurrency.enforce_user_concurrency)):
        return {"ok": True}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Alias for exempt model routes to the separate :exempt slot.
        r_exempt = await client.post(
            "/v1/chat/completions",
            json={
                "model": "strict-alias",
                "max_tokens": 1000,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert r_exempt.status_code == 200
        assert r_exempt.json() == {"normal_in_flight": 0, "exempt_in_flight": 1}

        # 2. Auto model reserves at the dearest reachable tier candidate (claude-sonnet-4-6: $15/M output)
        #    even though services.router.routes is empty!
        r_auto = await client.post(
            "/v1/chat/completions",
            json={
                "model": "auto-balanced",
                "max_tokens": 1000,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert r_auto.status_code == 200
        assert r_auto.json() == {"normal_in_flight": 1, "exempt_in_flight": 0}
        # strict-think dearest output is $6/M (~0.006 for 1000 tokens); claude-sonnet-4-6 is $15/M (~0.015).
        assert recorded_reservations[1] > recorded_reservations[0]
        assert recorded_reservations[1] >= 0.015

        # 3. Embedding request estimates input-only cost from snapshot primary_embedding_config.
        r_emb = await client.post(
            "/v1/embeddings",
            json={"model": "embed-alias", "input": "x" * 4000},
        )
        assert r_emb.status_code == 200
        assert recorded_reservations[2] > 0.0


@pytest.mark.asyncio
async def test_deleted_models_stay_hidden_even_with_stale_mirror_ghosts_and_empty_mirrors_still_serve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR 5a-2 readers never resurrect deleted models from stale mirrors and work when mirrors are cleared."""
    monkeypatch.setenv(ENV_DISPATCH_TOKEN, _DISPATCH)
    monkeypatch.setattr(models_router, "auto_mode_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(auto_mode_mod, "auto_mode_enabled", AsyncMock(return_value=True))

    services, _db, op_store, reconciler = _build_rich_catalog_world()
    await reconciler.reconcile_all(op_store=op_store, start_managed=False)

    # Retire strict-think permanently and drain.
    await reconciler.retire_catalog_model_and_cleanup_visibility("strict-think", op_store=op_store)
    await reconciler.live_table.await_drain_tasks()

    # Inject a stale ghost of strict-think and a ghost embedding back into legacy mirrors!
    ghost_chat = _make_endpoint("strict-think", "ghost-ep", 9299)
    services.router.register_route(
        "strict-think", [(ghost_chat, 1.0)], aliases=["strict-alias"], required_role="free"
    )
    ghost_emb = _make_endpoint("ghost-embed", "ghost-emb-ep", 9298, model_type="embedding")
    services.router.register_embedding_route(
        "ghost-embed", [(ghost_emb, 1.0)], required_role="free"
    )
    assert services.embedding_adapters is not None
    services.embedding_adapters["ghost-embed"] = ghost_emb

    # All 5a-2 readers MUST ignore the stale mirror ghosts.
    openai_list = await models_router._build_model_list_async(
        services.router,
        services.embedding_adapters,
        user_ctx={"role": "pro"},
        auto_mode=services.auto_mode,
        app_services=services,
    )
    openai_ids = {item.id for item in openai_list.data}
    assert "strict-think" not in openai_ids
    assert "ghost-embed" not in openai_ids
    assert "claude-sonnet-4.6" in openai_ids
    assert "embed-v1" in openai_ids

    anth_list = await models_router._format_anthropic_model_list(
        services.router,
        user_ctx={"role": "pro"},
        auto_mode=services.auto_mode,
        app_services=services,
    )
    anth_ids = {item["id"] for item in anth_list["data"]}
    assert "strict-think" not in anth_ids
    assert "claude-sonnet-4.6" in anth_ids

    visible = await agent_visible_models(
        services.router, user_ctx={"role": "pro"}, app_services=services
    )
    assert visible == ["claude-sonnet-4.6"]
    snap = resolve_readonly_routing_snapshot(services, services.router)
    assert snap is not None
    assert internal_lookups._aliases_for(services.router, visible, routing_snapshot=snap) == {
        "sonnet-latest": "claude-sonnet-4.6"
    }
    assert (
        concurrency.canonical_model_id(
            "strict-think",
            router=services.router,
            embedding_adapters=services.embedding_adapters,
            model_view_lookup=snap.resolve_model,
        )
        is None
    )
    assert (
        concurrency.canonical_model_id(
            "ghost-embed",
            router=services.router,
            embedding_adapters=services.embedding_adapters,
            model_view_lookup=snap.resolve_model,
        )
        is None
    )

    # Now wipe legacy mirrors completely (simulating PR 5b removing mirror writes) and verify
    # live HTTP endpoints (/v1/models, /anthropic/v1/models, /internal/model-catalog, /internal/agent-grants)
    # still serve the exact published catalog from ReadOnlyRoutingSnapshot!
    services.router.routes.clear()
    services.router.embedding_routes.clear()
    services.embedding_adapters.clear()

    internal_store = _FakeInternalUserStore(
        {"u-pro": {"id": "u-pro", "role": "pro", "status": "active", "preferences": {}}}
    )
    app = FastAPI()
    app.state.services = services
    app.include_router(models_router.router)
    app.include_router(internal_lookups.router)
    app.include_router(agent_grants.router)
    app.dependency_overrides[get_operational_store] = lambda: internal_store
    app.dependency_overrides[get_router] = lambda: services.router
    app.dependency_overrides[get_embedding_adapters] = lambda: services.embedding_adapters
    app.dependency_overrides[get_auto_mode] = lambda: services.auto_mode
    app.dependency_overrides[get_model_visibility_resolver] = lambda: None
    app.dependency_overrides[optional_verify_api_key] = lambda: {"role": "pro"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r_openai = await client.get("/v1/models")
        assert r_openai.status_code == 200
        assert {item["id"] for item in r_openai.json()["data"]} == {
            "claude-sonnet-4.6",
            "base-completion",
            "auto",
            "auto-balanced",
            "embed-v1",
        }

        r_anth = await client.get("/anthropic/v1/models")
        assert r_anth.status_code == 200
        assert {item["id"] for item in r_anth.json()["data"]} == {
            "claude-sonnet-4.6",
            "auto",
            "auto-balanced",
        }

        r_cat = await client.get("/internal/model-catalog?user_id=u-pro", headers=_INTERNAL_AUTH)
        assert r_cat.status_code == 200
        assert r_cat.json()["models"] == ["claude-sonnet-4.6"]
        assert r_cat.json()["aliases"] == {"sonnet-latest": "claude-sonnet-4.6"}
        assert r_cat.json()["reasoning_efforts"] == {"claude-sonnet-4.6": ["low", "high"]}

        r_grant = await client.post(
            "/internal/agent-grants",
            json={
                "user_id": "u-pro",
                "external_job_id": "job-empty-mirrors",
                "external_attempt_id": "1",
                "allowed_models": None,
            },
            headers=_INTERNAL_AUTH,
        )
        assert r_grant.status_code == 200
        assert r_grant.json()["allowed_models"] == ["claude-sonnet-4.6"]
