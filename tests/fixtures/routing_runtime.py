"""Shared in-memory routing runtime harness for unit regression & invariant tests."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.dependencies import RouterBuildDependencies
from routing.endpoint_health import EndpointHealthRegistry
from routing.endpoints import endpoint_id_for_adapter
from routing.model_router_registry import ModelRouterRegistry
from routing.routers import FixedRouter
from serving.adapters import ModelConfig, OpenAICompatAdapter
from serving.config import nimbus_routes, revisions
from serving.reserved_models import KEY_APPLICATION_KEY
from serving.routing_runtime import checkout as runtime_checkout
from serving.routing_runtime.bundle import LiveRoutingTable
from serving.routing_runtime.fence import RoutingSecurityGate
from serving.routing_runtime.reconciler import RoutingReconciler
from serving.routing_runtime.snapshot import (
    PROVIDERS_SCOPE,
    ROUTEWISE_DEFAULTS_SCOPE,
    RoutingModelSnapshot,
    SnapshotStamp,
    thaw_value,
)
from serving.servers.auth import verify_api_key
from serving.servers.deps import AppServices
from serving.servers.middleware.error import install_error_handlers
from serving.servers.routers import anthropic_messages, compat, completions
from serving.servers.routers.completions_cost import CostTracker, PricingLookup
from serving.servers.routers.completions_logging import CompletionsLogger
from tests.fixtures.provider_key_states import ProviderKeyStates

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping

    import pytest

    from serving.routing_runtime.view import ReadOnlyRoutingSnapshot
    from serving.stream import StreamChunk

MODEL_ID = "qwen3-concurrency"
PRICING = {"prompt": "0", "completion": "0"}
KEY = "test-fixture-key-aaa"
ALIAS = "catalog-alias"
CHAT_PATH = "/v1/chat/completions"
MESSAGES_PATH = "/v1/messages"


class InMemoryVersionedRoutingDB:
    """Deterministic in-memory backing store supporting 4D ``SnapshotStamp``s."""

    def __init__(self, *, epoch: str = "0123456789abcdef") -> None:
        self.epoch = epoch
        self.revision = 1
        self.revisions: dict[str, int] = {}
        self.settings: dict[str, str] = {}
        self.settings_audit: dict[str, tuple[str | None, Any]] = {}
        self.candidates: dict[tuple[str, str], dict[str, Any]] = {}
        self.configs: dict[tuple[str, str], dict[str, Any]] = {}
        self.capabilities: dict[tuple[str, str], dict[str, Any]] = {}
        self.weights: dict[tuple[str, str], float] = {}
        self.route_states: dict[tuple[str, str], tuple[bool, bool]] = {}
        self.disabled_providers: set[str] = set()
        self.visibility_overrides: dict[str, str] = {}
        self.provider_definitions: dict[str, Any] = {}
        # key_id -> (provider, raw_key, status, min_role)
        self.keys: dict[str, tuple[str, str, str, str]] = {}
        self.disabled_env_hashes: dict[str, set[str]] = {}

    def bump(self, scope_key: str) -> int:
        self.revision += 1
        self.revisions[scope_key] = self.revision
        return self.revision

    def rotate_epoch(self, new_epoch: str) -> None:
        self.epoch = new_epoch
        self.revision += 1

    def stamp_for(self, model_id: str) -> SnapshotStamp:
        return SnapshotStamp(
            epoch=self.epoch,
            model_revision=self.revisions.get(model_id, 0),
            provider_revision=self.revisions.get(PROVIDERS_SCOPE, 0),
            routewise_defaults_revision=self.revisions.get(ROUTEWISE_DEFAULTS_SCOPE, 0),
        )

    def snapshot_for(self, model_id: str) -> RoutingModelSnapshot:
        scope = {
            k: self.revisions[k]
            for k in (model_id, PROVIDERS_SCOPE, ROUTEWISE_DEFAULTS_SCOPE)
            if k in self.revisions
        }
        cands = [dict(row) for (mid, _rid), row in self.candidates.items() if mid == model_id]
        cfgs = [dict(row) for (mid, _rid), row in self.configs.items() if mid == model_id]
        caps = [dict(row) for (mid, _rid), row in self.capabilities.items() if mid == model_id]
        raw_weights = [
            {"model_id": mid, "endpoint_id": epid, "weight": w}
            for (mid, epid), w in self.weights.items()
            if mid == model_id
        ]
        raw_states = [
            {"model_id": mid, "route_id": rid, "disabled": dis, "removed": rem}
            for (mid, rid), (dis, rem) in self.route_states.items()
            if mid == model_id
        ]
        raw_disabled = [{"provider": p} for p in sorted(self.disabled_providers)]
        role = self.visibility_overrides.get(model_id)
        vis_row = {"model_id": model_id, "required_role": role} if role is not None else None
        return RoutingModelSnapshot._assemble(
            model_id=model_id,
            version=revisions.SourceVersion(self.epoch, self.revision),
            scope_dict=scope,
            settings_map=dict(self.settings),
            settings_audit_map=dict(self.settings_audit),
            candidate_rows=cands,
            config_rows=cfgs,
            capability_rows=caps,
            raw_weights=raw_weights,
            raw_states=raw_states,
            raw_disabled=raw_disabled,
            vis_row=vis_row,
            all_config_rows=[dict(row) for row in self.configs.values()],
            all_candidate_rows=[dict(row) for row in self.candidates.values()],
        )


class FakeOperationalStore(ProviderKeyStates):
    """Operational store over ``InMemoryVersionedRoutingDB``."""

    def __init__(self, db: InMemoryVersionedRoutingDB) -> None:
        self.db = db

    def on_connection(self, _conn: Any) -> FakeOperationalStore:
        return self

    async def list_weight_overrides_for_model(self, model_id: str) -> list[dict[str, Any]]:
        return [
            {"model_id": mid, "endpoint_id": epid, "weight": w}
            for (mid, epid), w in self.db.weights.items()
            if mid == model_id
        ]

    async def list_all_weight_overrides(self) -> list[dict[str, Any]]:
        return [
            {"model_id": mid, "endpoint_id": epid, "weight": w}
            for (mid, epid), w in self.db.weights.items()
        ]

    async def list_all_provider_route_states(self) -> list[dict[str, Any]]:
        return [
            {"model_id": mid, "route_id": rid, "disabled": dis, "removed": rem}
            for (mid, rid), (dis, rem) in self.db.route_states.items()
        ]

    async def list_provider_route_states_for_model(self, model_id: str) -> list[dict[str, Any]]:
        return [
            {"model_id": mid, "route_id": rid, "disabled": dis, "removed": rem}
            for (mid, rid), (dis, rem) in self.db.route_states.items()
            if mid == model_id
        ]

    async def set_provider_route_state(
        self,
        model_id: str,
        route_id: str,
        *,
        disabled: bool,
        removed: bool = False,
        updated_by: str | None = None,
        expected_disabled: bool | None = None,
        expected_removed: bool | None = None,
    ) -> bool:
        del updated_by
        cur_dis, cur_rem = self.db.route_states.get((model_id, route_id), (False, False))
        if expected_disabled is not None and cur_dis != expected_disabled:
            return False
        if expected_removed is not None and cur_rem != expected_removed:
            return False
        if not disabled and not removed:
            self.db.route_states.pop((model_id, route_id), None)
        else:
            self.db.route_states[(model_id, route_id)] = (disabled, removed)
        self.db.bump(model_id)
        return True

    async def list_disabled_providers(self) -> list[dict[str, str]]:
        return [{"provider": p} for p in sorted(self.db.disabled_providers)]

    async def list_settings(self) -> list[dict[str, Any]]:
        return [
            {
                "key": k,
                "value": v,
                "updated_by": self.db.settings_audit.get(k, (None, None))[0],
                "updated_at": self.db.settings_audit.get(k, (None, None))[1],
            }
            for k, v in self.db.settings.items()
        ]

    async def get_setting(self, key: str) -> dict[str, str] | None:
        if key not in self.db.settings:
            return None
        return {"key": key, "value": self.db.settings[key], "value_type": "string"}

    async def list_provider_route_configs_for_model(self, model_id: str) -> list[dict[str, Any]]:
        return [dict(r) for (mid, _), r in self.db.configs.items() if mid == model_id]

    async def list_provider_route_candidates_for_model(self, model_id: str) -> list[dict[str, Any]]:
        return [dict(r) for (mid, _), r in self.db.candidates.items() if mid == model_id]

    async def list_all_provider_route_candidates(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.candidates.values()]

    async def list_all_provider_route_configs(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.configs.values()]

    async def list_route_capability_overrides_for_model(
        self, model_id: str
    ) -> list[dict[str, Any]]:
        return [dict(r) for (mid, _), r in self.db.capabilities.items() if mid == model_id]

    async def get_model_visibility_override(self, model_id: str) -> dict[str, str] | None:
        role = self.db.visibility_overrides.get(model_id)
        return {"model_id": model_id, "required_role": role} if role is not None else None

    async def get_provider_definition(self, provider: str) -> Any:
        return self.db.provider_definitions.get(provider)

    async def list_provider_definitions(self) -> list[Any]:
        return list(self.db.provider_definitions.values())

    async def get_provider_key_full(self, key_id: str) -> tuple[str, str] | None:
        row = self.db.keys.get(key_id)
        return (row[0], row[1]) if row is not None else None

    async def list_provider_keys(self, provider: str | None = None) -> list[Any]:
        return [
            SimpleNamespace(id=kid, provider=prov, status=st, min_role=mr)
            for kid, (prov, _raw, st, mr) in self.db.keys.items()
            if provider is None or prov == provider
        ]

    async def list_provider_keys_full(
        self, provider: str, *, exclude_ids: set[str] | None = None
    ) -> list[str]:
        excluded = exclude_ids or set()
        return [
            raw
            for kid, (prov, raw, st, _mr) in self.db.keys.items()
            if prov == provider and st == "active" and kid not in excluded
        ]

    async def list_disabled_provider_env_key_hashes(self, provider: str) -> set[str]:
        return set(self.db.disabled_env_hashes.get(provider, set()))

    async def list_provider_key_min_roles(
        self, provider: str, *, exclude_ids: set[str] | None = None
    ) -> dict[str, str]:
        excluded = exclude_ids or set()
        out: dict[str, str] = {}
        for kid, (prov, raw, st, mr) in self.db.keys.items():
            if prov == provider and st == "active" and kid not in excluded and mr != "free":
                out[raw] = mr
        return out

    async def list_provider_env_key_min_roles(self, _provider: str) -> dict[str, str]:
        return {}

    async def list_routewise_probe_samples(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return []


class FakeSyncConn:
    """AsyncPG-like connection double backed by ``InMemoryVersionedRoutingDB``."""

    def __init__(self, db: InMemoryVersionedRoutingDB) -> None:
        self._db = db

    def transaction(self, **_kw: Any) -> FakeSyncConn:
        return self

    async def __aenter__(self) -> FakeSyncConn:
        return self

    async def __aexit__(self, *_a: Any) -> bool:
        return False

    async def fetchrow(self, _sql: str, _src: str) -> dict[str, Any]:
        return {"epoch": self._db.epoch, "revision": self._db.revision, "contracts": {}}

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if "site_settings" in sql:
            requested = args[0] if args else self._db.settings.keys()
            return [
                {
                    "key": k,
                    "value": self._db.settings[k],
                    "updated_by": self._db.settings_audit.get(k, (None, None))[0],
                    "updated_at": self._db.settings_audit.get(k, (None, None))[1],
                }
                for k in requested
                if k in self._db.settings
            ]
        if args:
            requested = set(args[0])
            return [
                {"model_id": k, "revision": v}
                for k, v in self._db.revisions.items()
                if k in requested
            ]
        return [{"model_id": k, "revision": v} for k, v in self._db.revisions.items()]

    async def fetchval(self, _sql: str, mid: str) -> int | None:
        return self._db.revisions.get(mid)


class FakeConfigStore:
    """AppConfigStore-like connection factory backed by ``InMemoryVersionedRoutingDB``."""

    def __init__(self, db: InMemoryVersionedRoutingDB) -> None:
        self._db = db

    def connection(self) -> FakeSyncConn:
        return FakeSyncConn(self._db)


class FakeSyncPool:
    """AsyncPG-like pool double backed by ``InMemoryVersionedRoutingDB``."""

    def __init__(self, db: InMemoryVersionedRoutingDB) -> None:
        self._db = db

    def acquire(self) -> FakeSyncConn:
        return FakeSyncConn(self._db)


def _to_model_config(raw: ModelConfig | Mapping[str, Any]) -> ModelConfig:
    if isinstance(raw, ModelConfig):
        return raw
    return ModelConfig(**dict(raw))


class ControlledAdapter(OpenAICompatAdapter):
    """OpenAI-compatible adapter double with deterministic event hooks and close tracking."""

    def __init__(
        self,
        config: ModelConfig | Mapping[str, Any],
        *,
        on_chat: Any | None = None,
        on_stream: Any | None = None,
    ) -> None:
        super().__init__(_to_model_config(config))
        self._on_chat = on_chat
        self._on_stream = on_stream
        self.chat_calls = 0
        self.stream_calls = 0
        self.aclose_calls = 0

    async def chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> dict[str, Any]:
        self.chat_calls += 1
        if self._on_chat is not None:
            return await self._on_chat(self, messages, params)
        return {
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "created": 1700000000,
            "model": self.config.id,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": f"served-by:{self.config.endpoint_id}",
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 24, "completion_tokens": 4, "total_tokens": 28},
        }

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> AsyncGenerator[StreamChunk, None]:
        self.stream_calls += 1
        if self._on_stream is not None:
            async for item in self._on_stream(self, messages, params):
                yield item
            return
        chunk = {
            "id": "chatcmpl-stream",
            "object": "chat.completion.chunk",
            "created": 1700000000,
            "model": self.config.id,
            "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": None}],
        }
        yield chunk
        done_chunk = {
            "id": "chatcmpl-stream",
            "object": "chat.completion.chunk",
            "created": 1700000000,
            "model": self.config.id,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 1, "total_tokens": 13},
        }
        yield done_chunk
        yield "data: [DONE]\n\n"

    async def aclose(self) -> None:
        self.aclose_calls += 1


def bind_versioned_reconciler(
    services: AppServices,
    db: InMemoryVersionedRoutingDB,
    *,
    adapter_factory: Any,
    catalog_inputs: Any | None = None,
    seed: bool = True,
) -> RoutingReconciler:
    """Attach a ``RoutingReconciler`` whose snapshots and stamp checks read from *db*."""
    reconciler = RoutingReconciler(
        services,
        live_table=services.live_routing_table,
        adapter_factory=adapter_factory,
        catalog_inputs=catalog_inputs,
        seed=seed,
    )

    async def read_snapshot(
        model_id: str,
        *,
        config_store: Any | None = None,
        op_store: Any | None = None,
    ) -> RoutingModelSnapshot:
        del config_store, op_store
        return db.snapshot_for(reconciler.canonical_model_id(model_id))

    async def check_stamp_fresh(
        built_stamp: SnapshotStamp,
        model_id: str,
        *,
        config_store: Any | None = None,
        op_store: Any | None = None,
        expected_bound_db_key_ids: frozenset[str] | None = None,
    ) -> tuple[bool, bool]:
        del config_store, op_store, expected_bound_db_key_ids
        observed = db.stamp_for(reconciler.canonical_model_id(model_id))
        if not built_stamp.same_epoch(observed):
            return False, True
        if not built_stamp.matches_observed(observed):
            return False, False
        return True, False

    reconciler.read_snapshot = read_snapshot  # type: ignore[method-assign]
    reconciler.check_stamp_fresh = check_stamp_fresh  # type: ignore[method-assign]
    services.routing_reconciler = reconciler
    services.live_routing_table = reconciler.live_table
    return reconciler


def make_runtime_world(
    *,
    adapter_factory: Any | None = None,
) -> tuple[AppServices, InMemoryVersionedRoutingDB, FakeOperationalStore, RoutingReconciler]:
    """Build a fresh in-memory ``AppServices`` + ``RoutingReconciler`` world."""
    factory = adapter_factory or (lambda kind, cfg: ControlledAdapter(cfg))
    db = InMemoryVersionedRoutingDB()
    op_store = FakeOperationalStore(db)
    health_registry = EndpointHealthRegistry()
    security_gate = RoutingSecurityGate()
    live_table = LiveRoutingTable(security_gate=security_gate)
    router = FixedRouter(health_registry=health_registry, dispatch_gate=security_gate)
    deps = RouterBuildDependencies(health_registry=health_registry, dispatch_gate=security_gate)
    registry = ModelRouterRegistry(
        models_config={},
        shared_fixed_router=router,
        dependencies=deps,
    )
    services = AppServices(
        router=router,
        operational_store=op_store,
        model_router_registry=registry,
        completions_logger=CompletionsLogger(log_store=None),
        pricing_lookup=PricingLookup(router=router),
        cost_tracker=CostTracker(op_store=None, pricing=PricingLookup(router=router)),
        live_routing_table=live_table,
    )
    reconciler = bind_versioned_reconciler(services, db, adapter_factory=factory)
    return services, db, op_store, reconciler


def seed_cloud_candidate(
    db: InMemoryVersionedRoutingDB,
    *,
    model_id: str = MODEL_ID,
    route_id: str,
    port: int | None = None,
    base_url: str | None = None,
    provider: str = "chutes",
    route_type: str = "on_demand",
    concurrency_limit: int | None = None,
    api_key_id: str | None = "k-cloud",
    weight: float = 1.0,
) -> None:
    resolved_url = base_url if base_url is not None else f"http://127.0.0.1:{port or 9101}/v1"
    db.candidates[(model_id, route_id)] = {
        "model_id": model_id,
        "route_id": route_id,
        "route_type": route_type,
        "provider": provider,
        "openrouter_sort": None,
        "base_url": resolved_url,
        "api_key_id": api_key_id,
        "provider_model_id": "upstream/qwen3",
        "quota_limit": None,
        "concurrency_limit": concurrency_limit,
        "weight": weight,
        "pricing": PRICING,
        "capabilities": None,
        "deployment_type": "provider_api",
        "deployment_type_inferred": False,
        "endpoint_id": route_id,
    }


def make_default_world(
    *,
    adapter_factory: Any | None = None,
) -> tuple[AppServices, InMemoryVersionedRoutingDB, FakeOperationalStore, RoutingReconciler]:
    services, db, store, rec = make_runtime_world(adapter_factory=adapter_factory)
    db.keys["k-cloud"] = ("chutes", KEY, "active", "free")
    db.bump(PROVIDERS_SCOPE)
    db.settings[f"model_router_strategy:{MODEL_ID}"] = "fixed"
    db.settings[f"model_required_role:{MODEL_ID}"] = "free"
    db.bump(MODEL_ID)
    return services, db, store, rec


def make_catalog_endpoint(name: str, port: int, *, model_id: str = MODEL_ID) -> ControlledAdapter:
    return ControlledAdapter(
        ModelConfig(
            name=model_id,
            id=model_id,
            endpoint_id=name,
            provider="chutes",
            base_url=f"http://127.0.0.1:{port}/v1",
            api_key=KEY,
            deployment_type="provider_api",
            pricing=PRICING,
        )
    )


def chat_request(model: str = MODEL_ID, *, stream: bool = False) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": "token " * 40}],
    }
    if stream:
        body["stream"] = True
    return body


async def activate_nimbus(
    db: InMemoryVersionedRoutingDB,
    rec: RoutingReconciler,
    *,
    model_id: str = MODEL_ID,
    cloud_max_input_tokens: int = 1,
    engine_base_url: str = "http://127.0.0.1:30000/v1",
    raise_on_unresolved: bool = True,
) -> Any:
    db.settings[nimbus_routes.SETTING_KEY] = json.dumps(
        {
            model_id: {
                "active": True,
                "cloud_ttft": {"fixed_ms": 100, "per_input_token_ms": 0.04},
                "cloud_max_input_tokens": cloud_max_input_tokens,
                "remote_strategy": "fixed",
                "engines": [
                    {
                        "route_id": "nimbus-0000000000000001",
                        "instance_id": None,
                        "base_url": engine_base_url,
                        "provider_model_id": "local/qwen3",
                        "api_key_id": None,
                        "admission_lease_socket": "/tmp/nimbus-review.sock",
                        "weight": 1.0,
                        "disabled": False,
                    }
                ],
            }
        }
    )
    db.bump(model_id)
    bundle = await rec.reconcile_model(model_id, raise_on_unresolved=raise_on_unresolved)
    assert bundle is not None and bundle.strategy == "nimbus"
    assert rec.security_gate.transition_block_for(model_id) is None
    return bundle


def pause_auth(monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.Event, asyncio.Event]:
    entered, resume = asyncio.Event(), asyncio.Event()
    original = runtime_checkout.model_access_denial

    async def paused(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        await asyncio.wait_for(resume.wait(), 5)
        return await original(*args, **kwargs)

    monkeypatch.setattr(runtime_checkout, "model_access_denial", paused)
    return entered, resume


def intercept_http(monkeypatch: pytest.MonkeyPatch, adapter: ControlledAdapter) -> list[bool]:
    sent: list[bool] = []

    async def mock_post(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        sent.append(KEY in str(kwargs["headers"]))
        return {
            "id": "x",
            "object": "chat.completion",
            "created": 1700000000,
            "model": "qwen",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 12, "completion_tokens": 1, "total_tokens": 13},
        }

    monkeypatch.setattr(
        adapter, "chat_completion", OpenAICompatAdapter.chat_completion.__get__(adapter)
    )
    monkeypatch.setattr(adapter, "http", SimpleNamespace(json_post=mock_post))
    return sent


@asynccontextmanager
async def completions_client(
    services: AppServices,
    *,
    role: str = "free",
    application: str | None = None,
    include_messages: bool = False,
) -> AsyncGenerator[AsyncClient, None]:
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(completions.router)
    app.include_router(compat.router)
    if include_messages:
        app.include_router(anthropic_messages.router)
    app.state.services = services
    app.dependency_overrides[verify_api_key] = lambda: {
        "user_id": "test-user",
        "role": role,
        "is_admin": role == "admin",
        KEY_APPLICATION_KEY: application,
    }
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        yield client


def _leaf_embedding_configs(adapter: Any) -> list[Any]:
    children = getattr(adapter, "_adapters", None) or getattr(adapter, "backends", None)
    if children:
        out: list[Any] = []
        for child in children:
            out.extend(_leaf_embedding_configs(child))
        return out
    cfg = getattr(adapter, "config", None)
    return [cfg] if cfg is not None else []


def assert_same_version_dual_read_consistency(services: AppServices) -> ReadOnlyRoutingSnapshot:
    """Assert steady-state parity between ``ReadOnlyRoutingSnapshot`` and legacy mirrors.

    Intended strictly for test-only same-version verification while PR 5a keeps
    legacy mirror writes intact. Also verifies that the read-only snapshot never
    exposes executable adapters or upstream credentials.
    """
    reconciler = services.routing_reconciler
    live_table = services.live_routing_table
    snapshot = reconciler.readonly_snapshot()

    assert snapshot.disabled_providers == live_table.security_gate.disabled_providers

    # 1. Adapter-free and secret-free structural invariants.
    for view in snapshot.models.values():
        assert not hasattr(view, "router")
        assert not hasattr(view, "route_table")
        assert not hasattr(view, "embedding_adapter")
        for ep in (*view.endpoints, *view.active_endpoints, *view.eligible_endpoints):
            assert not hasattr(ep, "adapter")
            assert ep.config.api_key is None
            assert ep.config.api_keys is None
            assert not ep.config.extra_headers
        for cfg in view.embedding_backend_configs:
            assert cfg.api_key is None
            assert cfg.api_keys is None
            assert not cfg.extra_headers
        for removed_rec in view.removed_routes.values():
            assert not hasattr(removed_rec, "adapter")
    for baseline in snapshot.catalog_baselines.values():
        for route_base in baseline.routes:
            assert not hasattr(route_base, "adapter")
            assert route_base.config.api_key is None
            assert route_base.config.api_keys is None
            assert not route_base.config.extra_headers

    # 2. Chat / completion parity with LiveRoutingTable bundles and catalog_seeds.
    chat_map = dict(snapshot.chat_entries())
    live_chat_keys: set[str] = set()
    for bundle in live_table.all_bundles().values():
        if (
            bundle.model_type == "embedding"
            or live_table.is_model_retired(bundle.model_id)
            or not getattr(bundle.route, "published", True)
        ):
            continue
        live_chat_keys.add(bundle.model_id)
        for alias in bundle.aliases:
            if not live_table.is_model_retired(alias):
                live_chat_keys.add(alias)
    assert set(chat_map) == live_chat_keys
    catalog_seeds = reconciler.catalog_seeds if reconciler is not None else {}
    for key, view in chat_map.items():
        bundle = live_table.resolve(key)
        assert bundle is not None
        route = bundle.route
        assert view.model_id == bundle.model_id
        assert view.published == bool(route.published)
        assert view.admin_only == bool(route.admin_only)
        assert view.reasoning_policy is bundle.reasoning_policy
        expected_declared = route.required_role or ("admin" if route.admin_only else "free")
        assert view.declared_required_role == expected_declared
        assert view.effective_required_role == live_table.effective_required_role_for_bundle(bundle)
        if view.stamp.epoch == "boot":
            assert view.effective_required_role is None
        assert view.strategy == bundle.strategy
        raw_expected = [
            (eid, float(w))
            for _a, w, eid in (
                route.raw_adapters
                or [(a, wt, endpoint_id_for_adapter(a)) for a, wt in route.adapters]
            )
        ]
        assert [(ep.endpoint_id, ep.configured_weight) for ep in view.endpoints] == raw_expected
        active_expected = [(endpoint_id_for_adapter(a), float(w)) for a, w in route.adapters]
        assert [
            (ep.endpoint_id, ep.configured_weight) for ep in view.active_endpoints
        ] == active_expected
        eligible_expected = (
            []
            if view.transition_blocked
            else [
                endpoint_id_for_adapter(a)
                for a, _w in bundle.route_table.eligible_adapters(view.model_id)
            ]
        )
        assert [ep.endpoint_id for ep in view.eligible_endpoints] == eligible_expected
        assert thaw_value(view.capability_overrides) == thaw_value(bundle.capability_overrides)
        if view.origin == "catalog":
            assert view.model_id in snapshot.catalog_baselines
            seed = catalog_seeds.get(view.model_id)
            if seed is not None:
                base_view = snapshot.catalog_baselines[view.model_id]
                assert [(r.endpoint_id, r.yaml_weight) for r in base_view.routes] == [
                    (rs.endpoint_id, float(rs.yaml_weight)) for rs in seed.routes
                ]
        else:
            assert view.model_id not in snapshot.catalog_baselines
        assert set(bundle.removed_routes) == set(view.removed_routes)

    # 3. Embedding parity with LiveRoutingTable embedding bundles.
    emb_map = dict(snapshot.embedding_entries())
    live_emb_keys: set[str] = set()
    for bundle in live_table.all_bundles().values():
        if (
            bundle.model_type != "embedding"
            or live_table.is_model_retired(bundle.model_id)
            or not getattr(bundle.route, "published", True)
        ):
            continue
        live_emb_keys.add(bundle.model_id)
        for alias in bundle.aliases:
            if not live_table.is_model_retired(alias):
                live_emb_keys.add(alias)
    assert set(emb_map) == live_emb_keys
    for key, view in emb_map.items():
        bundle = live_table.resolve(key)
        assert bundle is not None
        route = bundle.route
        assert view.model_id == bundle.model_id
        assert view.published == bool(route.published)
        assert view.has_embedding_adapter == (bundle.embedding_adapter is not None)
        if bundle.embedding_adapter is not None:
            expected_cfgs = _leaf_embedding_configs(bundle.embedding_adapter)
            assert [
                (c.id, c.base_url, c.pricing_source) for c in view.embedding_backend_configs
            ] == [(c.id, c.base_url, c.pricing_source) for c in expected_cfgs]
            assert [ep.endpoint_id for ep in view.active_endpoints] == [
                endpoint_id_for_adapter(SimpleNamespace(config=c)) for c in expected_cfgs
            ]

    return snapshot


async def assert_models_catalog_admission_dual_read_parity(
    services: AppServices,
    *,
    user_ctx: dict[str, Any] | None = None,
    visibility_resolver: Any | None = None,
    auto_mode: Any | None = None,
    sample_models: tuple[str, ...] = (),
    sample_body: bytes = b'{"model":"m","messages":[{"role":"user","content":"hello world"}]}',
    sample_payload: dict[str, Any] | None = None,
) -> ReadOnlyRoutingSnapshot:
    """Test-only same-version parity check between LiveRoutingTable views and standalone readers."""
    from serving.model_catalog import agent_model_reasoning, agent_visible_models
    from serving.servers import concurrency
    from serving.servers.routers import internal_lookups, models as models_router

    snapshot = assert_same_version_dual_read_consistency(services)
    live_table = services.live_routing_table
    ref_router = FixedRouter(
        health_registry=getattr(services.router, "endpoint_health_registry", None),
        weight_override_resolver=getattr(services.router, "weight_override_resolver", None),
        route_state_resolver=getattr(services.router, "route_state_resolver", None),
        disabled_provider_resolver=getattr(services.router, "disabled_provider_resolver", None),
        dispatch_gate=live_table.security_gate,
    )
    ref_emb: dict[str, Any] = {}
    for bundle in live_table.all_bundles().values():
        if live_table.is_model_retired(bundle.model_id):
            continue
        if bundle.model_type == "embedding":
            ref_router.embedding_routes[bundle.model_id] = bundle.route
            for alias in bundle.aliases:
                ref_router.embedding_routes[alias] = bundle.route
            if bundle.embedding_adapter is not None:
                ref_emb[bundle.model_id] = bundle.embedding_adapter
                for alias in bundle.aliases:
                    ref_emb[alias] = bundle.embedding_adapter
        else:
            ref_router.routes[bundle.model_id] = bundle.route
            for alias in bundle.aliases:
                ref_router.routes[alias] = bundle.route

    snap_openai = await models_router._build_model_list_async(
        services.router,
        {},
        visibility_resolver,
        user_ctx=user_ctx,
        auto_mode=auto_mode,
        app_services=services,
    )
    legacy_openai = await models_router._build_model_list_async(
        ref_router,
        ref_emb,
        visibility_resolver,
        user_ctx=user_ctx,
        auto_mode=auto_mode,
        app_services=None,
    )
    assert snap_openai.model_dump() == legacy_openai.model_dump()

    snap_anthropic = await models_router._format_anthropic_model_list(
        services.router,
        visibility_resolver,
        user_ctx=user_ctx,
        auto_mode=auto_mode,
        app_services=services,
    )
    legacy_anthropic = await models_router._format_anthropic_model_list(
        ref_router,
        visibility_resolver,
        user_ctx=user_ctx,
        auto_mode=auto_mode,
        app_services=None,
    )
    assert snap_anthropic == legacy_anthropic

    snap_visible = await agent_visible_models(
        services.router,
        visibility_resolver=visibility_resolver,
        user_ctx=user_ctx,
        app_services=services,
    )
    legacy_visible = await agent_visible_models(
        ref_router,
        visibility_resolver=visibility_resolver,
        user_ctx=user_ctx,
    )
    assert snap_visible == legacy_visible

    snap_reasoning = agent_model_reasoning(
        services.router,
        snap_visible,
        app_services=services,
    )
    legacy_reasoning = agent_model_reasoning(ref_router, legacy_visible)
    assert snap_reasoning == legacy_reasoning

    snap_aliases = internal_lookups._aliases_for(
        services.router,
        snap_visible,
        routing_snapshot=snapshot,
    )
    legacy_aliases = internal_lookups._aliases_for(ref_router, legacy_visible)
    assert snap_aliases == legacy_aliases

    payload = (
        sample_payload
        if sample_payload is not None
        else {"max_tokens": 512, "max_output_tokens": 256}
    )
    probe_names = sample_models or tuple(
        dict.fromkeys(
            (
                *snapshot.models.keys(),
                *snapshot.alias_to_canonical.keys(),
                "nonexistent-model",
            )
        )
    )
    for name in probe_names:
        assert concurrency.canonical_model_id(
            name,
            router=services.router,
            embedding_adapters={},
            routing_snapshot=snapshot,
        ) == concurrency.canonical_model_id(
            name,
            router=ref_router,
            embedding_adapters=ref_emb,
        )
        for surface in ("chat", "messages", "responses", "embeddings"):
            assert concurrency.request_cost_estimate(
                sample_body,
                payload,
                [name],
                surface=surface,
                router=services.router,
                embedding_adapters={},
                routing_snapshot=snapshot,
            ) == concurrency.request_cost_estimate(
                sample_body,
                payload,
                [name],
                surface=surface,
                router=ref_router,
                embedding_adapters=ref_emb,
            )

    return snapshot
