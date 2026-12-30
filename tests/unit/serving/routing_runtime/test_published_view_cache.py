"""Unit tests for ``PublishedModelView`` and ``_CatalogModelBaselineView`` projection caching."""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from dataclasses import MISSING, FrozenInstanceError, fields, is_dataclass
from types import MappingProxyType, SimpleNamespace
from typing import Any

import pytest

from routing import endpoint_health
from serving.adapters.base import ModelConfig
from serving.config import revisions
from serving.config.disabled_providers import DisabledProviderResolver
from serving.config.route_states import RouteStateResolver
from serving.config.weight_overrides import WeightOverrideResolver
from serving.pricing import PricingSchedule, effective_pricing
from serving.routing_runtime import view as view_mod
from serving.routing_runtime.seeding import CatalogModelSeed, CatalogRouteSeed
from serving.routing_runtime.snapshot import RoutingModelSnapshot, SnapshotStamp
from serving.routing_runtime.view import (
    _build_catalog_baseline_view,
    _FrozenModelConfig,
    build_readonly_routing_snapshot,
    resolve_readonly_model_view,
)
from serving.servers.embedding_fallback import FallbackEmbeddingAdapter
from tests.fixtures.published_model_bundles import build_test_model_bundle, make_test_route_adapter
from tests.fixtures.routing_runtime import make_default_world

pytestmark = pytest.mark.unit


def _make_chat_world(
    model_id: str = "cached-chat",
    *,
    aliases: tuple[str, ...] = ("cached-chat-alias",),
) -> tuple[Any, Any, Any, Any]:
    services, _db, _op_store, _ = make_default_world()
    ep1 = make_test_route_adapter(model_id, "route-a", 15401, provider="prov-a")
    ep2 = make_test_route_adapter(model_id, "route-b", 15402, provider="prov-b")
    ep1.config.api_key = "sk-secret-a"
    ep1.config.extra_headers = {"Authorization": "Bearer secret-a"}
    ep1.config.extra_query = {"api_key": "query-secret-a"}
    bundle = build_test_model_bundle(
        services,
        model_id,
        [(ep1, 0.6), (ep2, 0.4)],
        aliases=aliases,
        revision=1,
    )
    services.live_routing_table.publish(bundle, services=services)
    return services, bundle, ep1, ep2


def test_resolve_readonly_model_view_caches_steady_state_and_reuses_redacted_configs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Steady-state projection returns the exact cached view and redacts each adapter once."""
    services, bundle, ep1, _ep2 = _make_chat_world()

    redact_calls = 0
    orig_redact = view_mod._redacted_model_config

    def _counting_redact(cfg: Any) -> Any:
        nonlocal redact_calls
        redact_calls += 1
        return orig_redact(cfg)

    monkeypatch.setattr(view_mod, "_redacted_model_config", _counting_redact)

    view1 = resolve_readonly_model_view(services, "cached-chat", services.router)
    view2 = resolve_readonly_model_view(services, "cached-chat", services.router)
    view_alias = resolve_readonly_model_view(services, "cached-chat-alias", services.router)
    snap = build_readonly_routing_snapshot(services.live_routing_table)

    assert view1 is not None
    assert view1 is view2
    assert view1 is view_alias
    assert snap.models["cached-chat"] is view1
    # Two unique adapters in the bundle -> redacted exactly once each despite endpoints,
    # active_endpoints, eligible_endpoints, and repeated calls.
    assert redact_calls == 2
    assert len(bundle._redacted_configs_by_adapter_id) == 2

    ep1_view = next(ep for ep in view1.endpoints if ep.route_id == "route-a")
    assert ep1_view.config.api_key is None
    assert ep1_view.config.extra_headers == {}
    assert ep1_view.config.extra_query == {}
    # Source adapter config stays untouched.
    assert ep1.config.api_key == "sk-secret-a"
    assert ep1.config.extra_query == {"api_key": "query-secret-a"}


def test_circuit_breaker_trip_and_cooldown_recovery_invalidate_view_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Circuit open, cooldown half-open admissibility, and probe claims invalidate cache immediately."""
    clock = [1000.0]
    monkeypatch.setattr(endpoint_health.time, "perf_counter", lambda: clock[0])

    services, bundle, ep1, _ep2 = _make_chat_world("cb-model")
    ep1_id = ep1.config.endpoint_id
    health_registry = bundle.route_table._health_registry

    redact_calls = 0
    orig_redact = view_mod._redacted_model_config

    def _counting_redact(cfg: Any) -> Any:
        nonlocal redact_calls
        redact_calls += 1
        return orig_redact(cfg)

    monkeypatch.setattr(view_mod, "_redacted_model_config", _counting_redact)

    view_closed = resolve_readonly_model_view(services, "cb-model", services.router)
    assert view_closed is not None
    assert resolve_readonly_model_view(services, "cb-model", services.router) is view_closed
    assert [ep.route_id for ep in view_closed.eligible_endpoints] == ["route-a", "route-b"]
    assert all(ep.admitted for ep in view_closed.endpoints)
    assert redact_calls == 2

    # Trip ep1's circuit breaker (OPEN) without mutating LiveRoutingTable or security_gate.
    circuit = health_registry._ensure_circuit_locked(ep1_id)
    for _ in range(circuit.failure_threshold):
        health_registry.record_failure(ep1_id, reason="upstream_500")
    assert health_registry.circuit_state(ep1_id) == "open"
    assert health_registry.allow_request(ep1_id) is False

    view_open = resolve_readonly_model_view(services, "cb-model", services.router)
    assert view_open is not None
    assert view_open is not view_closed
    assert [ep.route_id for ep in view_open.eligible_endpoints] == ["route-b"]
    ep1_open = next(ep for ep in view_open.endpoints if ep.route_id == "route-a")
    ep2_open = next(ep for ep in view_open.endpoints if ep.route_id == "route-b")
    assert ep1_open.admitted is False
    assert ep2_open.admitted is True
    # Steady while open -> cached again, with zero extra config redactions.
    assert resolve_readonly_model_view(services, "cb-model", services.router) is view_open
    assert redact_calls == 2

    # Advance monotonic clock past cooldown -> time-dependent OPEN -> admissible recovery
    # must invalidate the view cache even with zero state mutations.
    clock[0] += float(circuit.cooldown_seconds) + 1.0
    assert health_registry.allow_request(ep1_id) is True

    view_recovered = resolve_readonly_model_view(services, "cb-model", services.router)
    assert view_recovered is not None
    assert view_recovered is not view_open
    assert [ep.route_id for ep in view_recovered.eligible_endpoints] == ["route-a", "route-b"]
    assert all(ep.admitted for ep in view_recovered.endpoints)
    assert resolve_readonly_model_view(services, "cb-model", services.router) is view_recovered

    # Claiming the single half-open probe makes allow_request False again -> invalidates cache.
    claim = health_registry.begin_dispatch(ep1_id)
    assert claim is not None
    view_probing = resolve_readonly_model_view(services, "cb-model", services.router)
    assert view_probing is not None
    assert view_probing is not view_recovered
    assert [ep.route_id for ep in view_probing.eligible_endpoints] == ["route-b"]
    assert next(ep for ep in view_probing.endpoints if ep.route_id == "route-a").admitted is False

    # Probe succeeds and closes circuit -> invalidates cache and re-admits ep1.
    health_registry.record_success(ep1_id)
    health_registry.end_dispatch(claim)
    view_reclosed = resolve_readonly_model_view(services, "cb-model", services.router)
    assert view_reclosed is not None
    assert view_reclosed is not view_probing
    assert [ep.route_id for ep in view_reclosed.eligible_endpoints] == ["route-a", "route-b"]
    assert all(ep.admitted for ep in view_reclosed.endpoints)
    assert redact_calls == 2


def test_security_gate_mutations_immediately_invalidate_view_cache() -> None:
    """Disabled providers, local role tightening, zero-weight fences, and transition blocks invalidate cache."""
    services, bundle, ep1, ep2 = _make_chat_world("sec-model")
    gate = services.security_gate
    gate.seed_baseline_model("sec-model", required_role="free")

    view0 = resolve_readonly_model_view(services, "sec-model", services.router)
    assert view0 is not None
    assert resolve_readonly_model_view(services, "sec-model", services.router) is view0
    assert [ep.route_id for ep in view0.eligible_endpoints] == ["route-a", "route-b"]
    assert view0.effective_required_role == "free"
    assert view0.enforced_required_role == "free"
    assert view0.transition_blocked is False

    # 1. observe_disabled_providers invalidates cache and drops prov-a endpoint.
    gate.observe_disabled_providers(frozenset({"prov-a"}))
    view_disabled_prov = resolve_readonly_model_view(services, "sec-model", services.router)
    assert view_disabled_prov is not None
    assert view_disabled_prov is not view0
    assert [ep.route_id for ep in view_disabled_prov.eligible_endpoints] == ["route-b"]
    assert (
        next(ep for ep in view_disabled_prov.endpoints if ep.route_id == "route-a").admitted
        is False
    )
    assert resolve_readonly_model_view(services, "sec-model", services.router) is view_disabled_prov

    # Re-enabling provider via commit_disabled_providers invalidates cache and restores prov-a.
    gate.commit_disabled_providers(frozenset())
    view_reenabled = resolve_readonly_model_view(services, "sec-model", services.router)
    assert view_reenabled is not None
    assert view_reenabled is not view_disabled_prov
    assert [ep.route_id for ep in view_reenabled.eligible_endpoints] == ["route-a", "route-b"]

    # 2. observe_local_role_tightening invalidates cache and updates role fields.
    gate.observe_local_role_tightening("sec-model", "pro")
    view_role = resolve_readonly_model_view(services, "sec-model", services.router)
    assert view_role is not None
    assert view_role is not view_reenabled
    assert view_role.effective_required_role == "pro"
    assert view_role.enforced_required_role == "pro"
    assert view_role.security_gate_required_role == "pro"
    assert resolve_readonly_model_view(services, "sec-model", services.router) is view_role

    # 3. observe_local_zero_weight_endpoint invalidates cache and drops ep2.
    gate.observe_local_zero_weight_endpoint("sec-model", ep2.config.endpoint_id)
    view_zero = resolve_readonly_model_view(services, "sec-model", services.router)
    assert view_zero is not None
    assert view_zero is not view_role
    assert [ep.route_id for ep in view_zero.eligible_endpoints] == ["route-a"]
    assert next(ep for ep in view_zero.endpoints if ep.route_id == "route-b").admitted is False

    # 4. observe_snapshot tightening role from pro -> admin installs a transition block.
    snap_epoch = bundle.stamp.epoch
    tight_stamp = SnapshotStamp(epoch=snap_epoch, model_revision=2, provider_revision=1)
    tight_snapshot = RoutingModelSnapshot(
        model_id="sec-model",
        version=revisions.SourceVersion(snap_epoch, 2),
        scope={"sec-model": 2, "@providers": 1},
        settings={
            "model_router_strategy:sec-model": "fixed",
            "model_required_role:sec-model": "admin",
        },
        candidates=[
            {"route_id": "route-a", "weight": 0.6},
            {"route_id": "route-b", "weight": 0.4},
        ],
        configs={},
        capabilities=[],
        weights=WeightOverrideResolver(None),
        states=RouteStateResolver(None),
        providers=DisabledProviderResolver(None),
        stamp=tight_stamp,
        visibility_override="admin",
    )
    target_policy = gate.observe_snapshot(tight_snapshot)
    assert gate.transition_block_for("sec-model") is not None

    view_blocked = resolve_readonly_model_view(services, "sec-model", services.router)
    assert view_blocked is not None
    assert view_blocked is not view_zero
    assert view_blocked.transition_blocked is True
    assert view_blocked.eligible_endpoints == ()
    assert all(not ep.admitted for ep in view_blocked.endpoints)
    assert view_blocked.enforced_required_role == "admin"
    assert view_blocked.effective_required_role == "admin"
    assert resolve_readonly_model_view(services, "sec-model", services.router) is view_blocked

    # Committing the published policy clears the transition block -> invalidates cache immediately.
    gate.commit_published(target_policy, tight_stamp)
    assert gate.transition_block_for("sec-model") is None
    view_unblocked = resolve_readonly_model_view(services, "sec-model", services.router)
    assert view_unblocked is not None
    assert view_unblocked is not view_blocked
    assert view_unblocked.transition_blocked is False
    # ep2 is still locally zero-weight fenced, while ep1 is re-admitted.
    assert [ep.route_id for ep in view_unblocked.eligible_endpoints] == ["route-a"]
    assert next(
        ep for ep in view_unblocked.endpoints if ep.endpoint_id == ep1.config.endpoint_id
    ).admitted


def test_embedding_view_cache_and_invalidation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Embedding views cache projected views and backend configs, invalidating on weight/gate changes."""
    services, _db, _op_store, _ = make_default_world()
    emb_model = "embed-cached"
    emb1 = make_test_route_adapter(
        emb_model, "emb-r1", 15411, provider="emb-prov-a", model_type="embedding"
    )
    emb2 = make_test_route_adapter(
        emb_model, "emb-r2", 15412, provider="emb-prov-b", model_type="embedding"
    )
    emb1.config.api_key = "sk-embed-secret"
    fallback_adapter = FallbackEmbeddingAdapter(
        [emb1, emb2],
        dispatch_gate=services.security_gate,
        model_id=emb_model,
    )
    bundle = build_test_model_bundle(
        services,
        emb_model,
        [(emb1, 1.0), (emb2, 1.0)],
        revision=1,
        model_type="embedding",
        embedding_adapter=fallback_adapter,
    )
    weight_resolver = WeightOverrideResolver(None)
    bundle.route_table.weight_override_resolver = weight_resolver
    services.live_routing_table.publish(bundle, services=services)

    redact_calls = 0
    orig_redact = view_mod._redacted_model_config

    def _counting_redact(cfg: Any) -> Any:
        nonlocal redact_calls
        redact_calls += 1
        return orig_redact(cfg)

    monkeypatch.setattr(view_mod, "_redacted_model_config", _counting_redact)

    v1 = resolve_readonly_model_view(services, emb_model, services.router)
    v2 = resolve_readonly_model_view(services, emb_model, services.router)
    assert v1 is not None
    assert v1 is v2
    assert len(v1.embedding_backend_configs) == 2
    assert v1.embedding_backend_configs[0].api_key is None
    assert bundle._cached_embedding_configs == v1.embedding_backend_configs
    assert [ep.route_id for ep in v1.eligible_endpoints] == ["emb-r1", "emb-r2"]
    assert redact_calls == 2

    # 1. Dynamic weight override to 0.0 invalidates cache and drops emb-r1.
    weight_resolver.set_override(emb_model, emb1.config.endpoint_id, 0.0)
    v_zero_w = resolve_readonly_model_view(services, emb_model, services.router)
    assert v_zero_w is not None
    assert v_zero_w is not v1
    assert [ep.route_id for ep in v_zero_w.eligible_endpoints] == ["emb-r2"]
    ep1_zero = next(ep for ep in v_zero_w.endpoints if ep.route_id == "emb-r1")
    assert ep1_zero.effective_weight == 0.0 and ep1_zero.admitted is False
    assert v_zero_w.embedding_backend_configs is v1.embedding_backend_configs
    assert resolve_readonly_model_view(services, emb_model, services.router) is v_zero_w
    assert redact_calls == 2

    # 2. Restoring non-zero weight invalidates cache and updates effective_weight.
    weight_resolver.set_override(emb_model, emb1.config.endpoint_id, 0.5)
    v_half_w = resolve_readonly_model_view(services, emb_model, services.router)
    assert v_half_w is not None
    assert v_half_w is not v_zero_w
    assert [ep.route_id for ep in v_half_w.eligible_endpoints] == ["emb-r1", "emb-r2"]
    ep1_half = next(ep for ep in v_half_w.endpoints if ep.route_id == "emb-r1")
    assert ep1_half.effective_weight == pytest.approx(0.5)
    assert ep1_half.admitted is True

    # 3. Disabling provider invalidates cache and drops emb-r2.
    services.security_gate.observe_disabled_providers(frozenset({"emb-prov-b"}))
    v_dis_prov = resolve_readonly_model_view(services, emb_model, services.router)
    assert v_dis_prov is not None
    assert v_dis_prov is not v_half_w
    assert [ep.route_id for ep in v_dis_prov.eligible_endpoints] == ["emb-r1"]
    assert next(ep for ep in v_dis_prov.endpoints if ep.route_id == "emb-r2").admitted is False
    assert redact_calls == 2

    # 4. Local zero-weight fence invalidates cache and drops remaining emb-r1.
    services.security_gate.observe_local_zero_weight_endpoint(emb_model, emb1.config.endpoint_id)
    v_all_blocked = resolve_readonly_model_view(services, emb_model, services.router)
    assert v_all_blocked is not None
    assert v_all_blocked is not v_dis_prov
    assert v_all_blocked.eligible_endpoints == ()
    assert all(not ep.admitted for ep in v_all_blocked.endpoints)
    assert redact_calls == 2


def test_catalog_baseline_view_cache_and_capability_baseline_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``_build_catalog_baseline_view`` caches clean seeds and bypasses cache for mutable baselines."""
    adapter = make_test_route_adapter("seed-model", "r1", 15421, provider="prov-seed")
    seed = CatalogModelSeed(
        model_id="seed-model",
        model_type="chat",
        aliases=("seed-alias",),
        required_role="free",
        configured_strategy="fixed",
        router_params={},
        routes=(
            CatalogRouteSeed(
                route_id="r1",
                endpoint_id=adapter.config.endpoint_id,
                yaml_weight=1.0,
                adapter=adapter,
            ),
        ),
    )

    redact_calls = 0
    orig_redact = view_mod._redacted_model_config

    def _counting_redact(cfg: Any) -> Any:
        nonlocal redact_calls
        redact_calls += 1
        return orig_redact(cfg)

    monkeypatch.setattr(view_mod, "_redacted_model_config", _counting_redact)

    b1 = _build_catalog_baseline_view(seed)
    b2 = _build_catalog_baseline_view(seed)
    assert b1 is b2
    assert redact_calls == 1

    # Seed carrying a legacy capability_baseline marker must not cache prematurely.
    legacy_adapter = make_test_route_adapter("legacy-seed", "r1", 15422, provider="prov-seed")
    legacy_adapter.config.context_length = 4096
    legacy_adapter.config.route_metadata = {
        **legacy_adapter.config.route_metadata,
        "capability_baseline": {"context_length": 16384},
    }
    legacy_seed = CatalogModelSeed(
        model_id="legacy-seed",
        model_type="chat",
        aliases=(),
        required_role="free",
        configured_strategy="fixed",
        router_params={},
        routes=(
            CatalogRouteSeed(
                route_id="r1",
                endpoint_id=legacy_adapter.config.endpoint_id,
                yaml_weight=1.0,
                adapter=legacy_adapter,
            ),
        ),
    )

    lb1 = _build_catalog_baseline_view(legacy_seed)
    assert lb1.routes[0].config.context_length == 4096
    # Simulate compiler.py restoring capability_baseline and popping the marker.
    legacy_adapter.config.context_length = 16384
    restored_meta = dict(legacy_adapter.config.route_metadata)
    restored_meta.pop("capability_baseline")
    legacy_adapter.config.route_metadata = restored_meta

    lb2 = _build_catalog_baseline_view(legacy_seed)
    lb3 = _build_catalog_baseline_view(legacy_seed)
    assert lb2.routes[0].config.context_length == 16384
    assert lb2 is lb3


def test_frozen_model_config_matches_model_config_fields_exactly() -> None:
    """``_FrozenModelConfig`` must mirror every field of ``ModelConfig`` without drift."""
    assert {f.name for f in fields(ModelConfig)} == {f.name for f in fields(_FrozenModelConfig)}


def test_cached_view_config_is_deeply_immutable_and_isolated_across_requests() -> None:
    """Cached ``PublishedModelView`` configs reject every scalar and container mutation."""
    services, _bundle, ep1, _ep2 = _make_chat_world("cache-model", aliases=("cache-model-alias",))
    ep1.config.context_length = 8192
    ep1.config.aliases = ["cache-model-alias"]
    ep1.config.input_modalities = ["text", "image"]
    ep1.config.output_modalities = ["text"]
    ep1.config.supported_params = ["temperature", "reasoning_effort"]
    ep1.config.reasoning_efforts = ["low", "high"]
    ep1.config.reasoning_effort_map = {"low": "low", "high": "high"}
    ep1.config.reasoning_effort_preset_map = {"default": "high"}
    ep1.config.pricing = {"prompt": "0.14", "completion": "0.28"}
    ep1.config.pricing_source = {"provider": "deepseek", "model": "deepseek-flash"}
    ep1.config.extra_body = {"nested": {"flag": True, "items": [1, 2]}}
    ep1.config.route_metadata = {
        **ep1.config.route_metadata,
        "nested": {"owner": "ops", "tags": ["a", "b"]},
    }
    ep1.config.quota_source = {"kind": "static", "meta": {"tier": 1}}
    ep1.config.quota = {"limit": 100, "window": {"seconds": 60}}
    ep1.config.concurrency = {"limit": 8, "burst": [1, 2]}
    ep1.config.pricing_schedule = PricingSchedule.from_raw(
        {
            "effective_at": "2026-08-16T16:00:00Z",
            "default": {"prompt": "0.22"},
            "windows": [{"start": "17:00", "end": "18:00", "pricing": {"prompt": "0.44"}}],
        }
    )

    view1 = resolve_readonly_model_view(services, "cache-model", services.router)
    assert view1 is not None
    cfg = view1.endpoints[0].config
    assert isinstance(cfg, _FrozenModelConfig)
    assert cfg.context_length == 8192

    # Scalar attribute mutation is blocked by frozen dataclass.
    with pytest.raises(FrozenInstanceError):
        cfg.context_length = 17  # type: ignore[misc]

    # Sequence fields are immutable tuples.
    for seq_attr in (
        "aliases",
        "input_modalities",
        "output_modalities",
        "supported_params",
        "reasoning_efforts",
    ):
        seq_val = getattr(cfg, seq_attr)
        assert isinstance(seq_val, tuple), seq_attr
        with pytest.raises(AttributeError):
            seq_val.append("mutated")  # type: ignore[attr-defined]
        with pytest.raises(TypeError):
            seq_val[0] = "mutated"  # type: ignore[index]

    # Top-level mapping fields are read-only MappingProxyType instances.
    for map_attr in (
        "pricing",
        "pricing_source",
        "reasoning_effort_map",
        "reasoning_effort_preset_map",
        "extra_headers",
        "extra_query",
        "extra_body",
        "route_metadata",
        "quota",
        "quota_source",
        "concurrency",
    ):
        map_val = getattr(cfg, map_attr)
        assert isinstance(map_val, MappingProxyType), map_attr
        with pytest.raises(TypeError):
            map_val["injected"] = "bad"  # type: ignore[index]

    # Nested containers inside extra_body, route_metadata, quota, concurrency, and PricingSchedule
    # are also frozen.
    with pytest.raises(TypeError):
        cfg.extra_body["nested"]["flag"] = False
    with pytest.raises(AttributeError):
        cfg.extra_body["nested"]["items"].append(3)
    with pytest.raises(TypeError):
        cfg.route_metadata["nested"]["owner"] = "tampered"
    with pytest.raises(AttributeError):
        cfg.route_metadata["nested"]["tags"].append("c")
    with pytest.raises(TypeError):
        cfg.quota["window"]["seconds"] = 1  # type: ignore[index]
    with pytest.raises(TypeError):
        cfg.quota_source["meta"]["tier"] = 99  # type: ignore[index]
    with pytest.raises(AttributeError):
        cfg.concurrency["burst"].append(99)  # type: ignore[index]
    assert isinstance(cfg.pricing_schedule, PricingSchedule)
    with pytest.raises(TypeError):
        cfg.pricing_schedule.default["prompt"] = "999"  # type: ignore[index]
    with pytest.raises(TypeError):
        cfg.pricing_schedule.windows[0].pricing["prompt"] = "999"  # type: ignore[index]

    # Raw dict pricing_schedule (e.g. duck-typed config stub) is also deeply frozen.
    duck_cfg = view_mod._redacted_model_config(
        SimpleNamespace(
            id="duck",
            name="Duck",
            provider="prov",
            base_url="http://127.0.0.1:9999/v1",
            pricing={"prompt": "0.10", "completion": "0.20"},
            pricing_schedule={
                "effective_at": "2026-08-16T16:00:00Z",
                "default": {"prompt": "0.20"},
                "windows": [{"start": "01:00", "end": "02:00", "pricing": {"prompt": "0.30"}}],
            },
            extra_body={"nested": {"k": [1]}},
            route_metadata={"nested": {"k": [2]}},
            quota={"limit": 10},
            quota_source={"kind": "static"},
            concurrency={"limit": 4},
        )
    )
    assert isinstance(duck_cfg, _FrozenModelConfig)
    assert isinstance(duck_cfg.pricing_schedule, MappingProxyType)
    with pytest.raises(TypeError):
        duck_cfg.pricing_schedule["default"]["prompt"] = "999"
    with pytest.raises(TypeError):
        duck_cfg.pricing_schedule["windows"][0]["pricing"]["prompt"] = "999"
    # effective_pricing still resolves frozen MappingProxyType pricing into a plain dict.
    resolved_default = effective_pricing(
        duck_cfg, at=dt.datetime(2026, 8, 17, 12, 0, tzinfo=dt.UTC)
    )
    assert isinstance(resolved_default, dict)
    assert resolved_default["prompt"] == "0.20"
    resolved_window = effective_pricing(duck_cfg, at=dt.datetime(2026, 8, 17, 1, 30, tzinfo=dt.UTC))
    assert isinstance(resolved_window, dict)
    assert resolved_window["prompt"] == "0.30"
    # Before effective_at, falls back to base frozen pricing as a plain dict.
    resolved_before = effective_pricing(duck_cfg, at=dt.datetime(2026, 8, 16, 15, 0, tzinfo=dt.UTC))
    assert isinstance(resolved_before, dict)
    assert resolved_before["prompt"] == "0.10"

    # Subsequent reads via canonical id, via alias, and after security-gate invalidation
    # all observe original values and untouched containers.
    view_canonical = resolve_readonly_model_view(services, "cache-model", services.router)
    view_alias = resolve_readonly_model_view(services, "cache-model-alias", services.router)
    assert view_canonical is view1
    assert view_alias is view1

    services.security_gate.observe_local_role_tightening("cache-model", "pro")
    view_role = resolve_readonly_model_view(services, "cache-model", services.router)
    assert view_role is not None
    assert view_role is not view1
    assert view_role.endpoints[0].config.context_length == 8192
    assert view_role.endpoints[0].config.pricing == {"prompt": "0.14", "completion": "0.28"}
    assert view_role.endpoints[0].config.aliases == ("cache-model-alias",)

    services.security_gate.observe_disabled_providers(frozenset({"prov-b"}))
    view_disabled = resolve_readonly_model_view(services, "cache-model", services.router)
    assert view_disabled is not None
    assert view_disabled is not view_role
    assert view_disabled.endpoints[0].config.context_length == 8192
    assert view_disabled.endpoints[0].config.extra_body["nested"]["flag"] is True


def test_embedding_and_catalog_baseline_configs_and_router_params_are_frozen() -> None:
    """Embedding backend configs, catalog baseline configs, and baseline router_params reject mutation."""
    services, _db, _op_store, _ = make_default_world()
    emb_model = "embed-frozen"
    emb1 = make_test_route_adapter(
        emb_model, "emb-r1", 15431, provider="emb-prov", model_type="embedding"
    )
    emb1.config.pricing = {"prompt": "0.05", "completion": "0"}
    emb1.config.route_metadata = {**emb1.config.route_metadata, "nested": {"x": [1]}}
    fallback_adapter = FallbackEmbeddingAdapter(
        [emb1],
        dispatch_gate=services.security_gate,
        model_id=emb_model,
    )
    bundle = build_test_model_bundle(
        services,
        emb_model,
        [(emb1, 1.0)],
        revision=1,
        model_type="embedding",
        embedding_adapter=fallback_adapter,
    )
    services.live_routing_table.publish(bundle, services=services)

    seed = CatalogModelSeed(
        model_id=emb_model,
        model_type="embedding",
        aliases=("embed-frozen-alias",),
        required_role="free",
        configured_strategy="fixed",
        router_params={"hybrid_composition": False, "nested": {"threshold": 2}},
        routes=(
            CatalogRouteSeed(
                route_id="emb-r1",
                endpoint_id=emb1.config.endpoint_id,
                yaml_weight=1.0,
                adapter=emb1,
            ),
        ),
    )

    view = resolve_readonly_model_view(services, emb_model, services.router)
    snap = build_readonly_routing_snapshot(
        services.live_routing_table, catalog_seeds={emb_model: seed}
    )
    assert view is not None
    emb_cfg = view.embedding_backend_configs[0]
    assert isinstance(emb_cfg, _FrozenModelConfig)
    with pytest.raises(FrozenInstanceError):
        emb_cfg.context_length = 1  # type: ignore[misc]
    with pytest.raises(TypeError):
        emb_cfg.pricing["prompt"] = "999"  # type: ignore[index]
    with pytest.raises(TypeError):
        emb_cfg.route_metadata["nested"]["x"] = [2]
    assert effective_pricing(emb_cfg) == {"prompt": "0.05", "completion": "0"}

    baseline = snap.catalog_baselines[emb_model]
    base_cfg = baseline.routes[0].config
    assert isinstance(base_cfg, _FrozenModelConfig)
    with pytest.raises(FrozenInstanceError):
        base_cfg.context_length = 1  # type: ignore[misc]
    with pytest.raises(TypeError):
        base_cfg.pricing["prompt"] = "999"  # type: ignore[index]
    assert isinstance(baseline.router_params, MappingProxyType)
    with pytest.raises(TypeError):
        baseline.router_params["hybrid_composition"] = True  # type: ignore[index]
    with pytest.raises(TypeError):
        baseline.router_params["nested"]["threshold"] = 99


def test_view_dataclasses_avoid_python311_mappingproxy_direct_defaults() -> None:
    """Dataclass fields in ``view.py`` must use default_factory for MappingProxyType (Python 3.11)."""
    # Python 3.11 rejects direct MappingProxyType defaults on dataclasses because
    # MappingProxyType.__hash__ is None on 3.11.
    view_dataclasses = [
        obj
        for obj in vars(view_mod).values()
        if isinstance(obj, type) and is_dataclass(obj) and obj.__module__ == view_mod.__name__
    ]
    assert _FrozenModelConfig in view_dataclasses
    for cls in view_dataclasses:
        for f in fields(cls):
            assert f.default is MISSING or not isinstance(f.default, (Mapping, list, dict, set)), (
                f"{cls.__name__}.{f.name} uses direct mapping/container default {type(f.default)!r}; "
                "use field(default_factory=...) for Python 3.11 compatibility"
            )

    default_cfg = _FrozenModelConfig(
        id="default-model",
        name="Default Model",
        provider="openai_compat",
        base_url="http://127.0.0.1:8000/v1",
    )
    assert default_cfg.reasoning_effort_map == {}
    assert default_cfg.reasoning_effort_preset_map == {}
    assert default_cfg.extra_headers == {}
    assert default_cfg.extra_query == {}
    assert default_cfg.extra_body == {}
    assert default_cfg.route_metadata == {}
    assert default_cfg.pricing == {
        "prompt": "0",
        "completion": "0",
        "image": "0",
        "request": "0",
        "input_cache_reads": "0",
        "input_cache_writes": "0",
    }
    for attr in (
        "reasoning_effort_map",
        "reasoning_effort_preset_map",
        "pricing",
        "extra_headers",
        "extra_query",
        "extra_body",
        "route_metadata",
    ):
        val = getattr(default_cfg, attr)
        assert isinstance(val, MappingProxyType), attr
        with pytest.raises(TypeError):
            val["k"] = "v"  # type: ignore[index]
