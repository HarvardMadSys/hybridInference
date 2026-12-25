"""HTTP-agnostic immutable read-only projections of ``LiveRoutingTable`` state.

Read-only consumers (startup loaders, model listings, pricing sync, Admin GET
views, and steady-state dual-read tests) read immutable value objects built
from a single lock-consistent snapshot of :class:`LiveRoutingTable`.

None of the objects exposed here carry an executable ``BaseAdapter``,
``RouterProtocol``, ``KeyPool``, or upstream credential secret.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

from routing.endpoints import endpoint_id_for_adapter, is_lab_route, route_id_for_adapter
from serving.adapters.base import ModelConfig
from serving.protocols.text_completions import serves_text_completions

from .fence import stricter_role
from .snapshot import SnapshotStamp, freeze_value

if TYPE_CHECKING:
    from .bundle import LiveRoutingTable, PublishedModelBundle
    from .reasoning import CompiledReasoningPolicy
    from .seeding import CatalogModelSeed

__all__ = [
    "CatalogModelBaselineView",
    "CatalogRouteBaselineView",
    "PublishedEndpointView",
    "PublishedModelView",
    "ReadOnlyRoutingSnapshot",
    "RemovedRouteRecord",
    "build_catalog_baseline_view",
    "build_readonly_routing_snapshot",
]


def _redacted_model_config(cfg: Any) -> ModelConfig:
    """Return a detached, credential-free ``ModelConfig`` copy for read-only views."""
    if isinstance(cfg, ModelConfig):
        return replace(
            cfg,
            api_key=None,
            api_keys=None,
            aliases=list(cfg.aliases) if cfg.aliases is not None else [],
            input_modalities=(
                list(cfg.input_modalities) if cfg.input_modalities is not None else ["text"]
            ),
            output_modalities=(
                list(cfg.output_modalities) if cfg.output_modalities is not None else ["text"]
            ),
            supported_params=(
                list(cfg.supported_params) if cfg.supported_params is not None else []
            ),
            reasoning_efforts=(
                list(cfg.reasoning_efforts) if cfg.reasoning_efforts is not None else []
            ),
            reasoning_effort_map=(
                dict(cfg.reasoning_effort_map)
                if isinstance(cfg.reasoning_effort_map, Mapping)
                else {}
            ),
            reasoning_effort_preset_map=(
                dict(cfg.reasoning_effort_preset_map)
                if isinstance(cfg.reasoning_effort_preset_map, Mapping)
                else {}
            ),
            pricing=dict(cfg.pricing) if isinstance(cfg.pricing, Mapping) else {},
            pricing_source=(
                dict(cfg.pricing_source) if isinstance(cfg.pricing_source, Mapping) else None
            ),
            extra_headers={},
            extra_query=dict(cfg.extra_query) if isinstance(cfg.extra_query, Mapping) else {},
            extra_body=freeze_value(cfg.extra_body) if isinstance(cfg.extra_body, Mapping) else {},
            route_metadata=(
                freeze_value(cfg.route_metadata) if isinstance(cfg.route_metadata, Mapping) else {}
            ),
            quota_source=(
                freeze_value(cfg.quota_source) if isinstance(cfg.quota_source, Mapping) else None
            ),
            quota=freeze_value(cfg.quota) if isinstance(cfg.quota, Mapping) else None,
            concurrency=(
                freeze_value(cfg.concurrency) if isinstance(cfg.concurrency, Mapping) else None
            ),
        )
    raw_pricing_source = getattr(cfg, "pricing_source", None)
    raw_route_metadata = getattr(cfg, "route_metadata", None)
    return ModelConfig(
        id=str(getattr(cfg, "id", "")),
        name=str(getattr(cfg, "name", getattr(cfg, "id", ""))),
        provider=str(getattr(cfg, "provider", "")),
        base_url=str(getattr(cfg, "base_url", "")),
        api_key=None,
        api_keys=None,
        model_type=str(getattr(cfg, "model_type", "chat")),
        aliases=list(getattr(cfg, "aliases", ()) or ()),
        provider_model_id=getattr(cfg, "provider_model_id", None),
        endpoint_id=getattr(cfg, "endpoint_id", None),
        input_modalities=list(getattr(cfg, "input_modalities", None) or ["text"]),
        output_modalities=list(getattr(cfg, "output_modalities", None) or ["text"]),
        context_length=int(getattr(cfg, "context_length", 8192)),
        max_output_length=int(getattr(cfg, "max_output_length", 4096)),
        token_limits_declared=bool(getattr(cfg, "token_limits_declared", False)),
        supports_tools=bool(getattr(cfg, "supports_tools", False)),
        supports_structured_output=bool(getattr(cfg, "supports_structured_output", False)),
        on_demand=bool(getattr(cfg, "on_demand", False)),
        supported_params=list(getattr(cfg, "supported_params", ()) or ()),
        reasoning_efforts=list(getattr(cfg, "reasoning_efforts", ()) or ()),
        reasoning_effort_map=dict(getattr(cfg, "reasoning_effort_map", None) or {}),
        pricing=dict(getattr(cfg, "pricing", None) or {}),
        pricing_schedule=getattr(cfg, "pricing_schedule", None),
        pricing_source=(
            dict(raw_pricing_source) if isinstance(raw_pricing_source, Mapping) else None
        ),
        deployment_type=getattr(cfg, "deployment_type", "auto"),
        deployment_type_inferred=bool(getattr(cfg, "deployment_type_inferred", False)),
        admission=getattr(cfg, "admission", None),
        route_metadata=(
            freeze_value(raw_route_metadata) if isinstance(raw_route_metadata, Mapping) else {}
        ),
    )


@dataclass(frozen=True, slots=True)
class RemovedRouteRecord:
    """Immutable metadata for a removed catalog route carried across bundle versions."""

    route_id: str
    endpoint_id: str
    weight: float
    origin: str
    upstream_provider: str
    route_provider: str
    key_provider: str
    base_url: str
    provider_model_id: str
    deployment_type: str


@dataclass(frozen=True, slots=True)
class CatalogRouteBaselineView:
    """Immutable read-only projection of one boot-time ``CatalogRouteSeed``."""

    route_id: str
    endpoint_id: str
    yaml_weight: float
    provider: str
    upstream_provider: str
    route_provider: str
    key_provider: str
    registered_kind: str
    base_url: str
    provider_model_id: str
    deployment_type: str
    config: ModelConfig


@dataclass(frozen=True, slots=True)
class CatalogModelBaselineView:
    """Immutable read-only projection of one boot-time ``CatalogModelSeed``."""

    model_id: str
    model_type: Literal["chat", "completion", "embedding"]
    aliases: tuple[str, ...]
    required_role: str
    configured_strategy: str
    router_params: Mapping[str, Any]
    routes: tuple[CatalogRouteBaselineView, ...]


@dataclass(frozen=True, slots=True)
class PublishedEndpointView:
    """Immutable read-only projection of one endpoint inside a published bundle."""

    route_id: str
    endpoint_id: str
    origin: str
    route_type: str
    provider: str
    upstream_provider: str
    route_provider: str
    key_provider: str
    registered_kind: str
    native_format: str
    base_url: str
    provider_model_id: str
    configured_weight: float
    effective_weight: float
    disabled: bool
    admitted: bool
    is_lab_route: bool
    serves_text_completions: bool
    forwards_reasoning_effort: bool
    config: ModelConfig


@dataclass(frozen=True, slots=True)
class PublishedModelView:
    """Immutable read-only projection of one published ``PublishedModelBundle``."""

    model_id: str
    model_type: Literal["chat", "completion", "embedding"]
    origin: Literal["catalog", "runtime"]
    aliases: tuple[str, ...]
    declared_required_role: str
    effective_required_role: str | None
    enforced_required_role: str
    admin_only: bool
    strategy: str
    stamp: SnapshotStamp
    endpoints: tuple[PublishedEndpointView, ...]
    active_endpoints: tuple[PublishedEndpointView, ...]
    eligible_endpoints: tuple[PublishedEndpointView, ...]
    has_embedding_adapter: bool
    embedding_backend_configs: tuple[ModelConfig, ...]
    capability_overrides: Mapping[str, Mapping[str, Any]]
    removed_routes: Mapping[str, RemovedRouteRecord]
    nimbus_params: Mapping[str, Any] | None
    nimbus_local_pending: bool
    transition_blocked: bool
    published: bool = True
    nimbus_policy_blocked: bool = False
    reasoning_policy: CompiledReasoningPolicy | None = None


@dataclass(frozen=True, slots=True)
class ReadOnlyRoutingSnapshot:
    """Lock-consistent immutable snapshot of all published models and catalog baselines."""

    models: Mapping[str, PublishedModelView]
    alias_to_canonical: Mapping[str, str]
    catalog_baselines: Mapping[str, CatalogModelBaselineView]
    disabled_providers: frozenset[str]

    def resolve_model(self, model_or_alias: str) -> PublishedModelView | None:
        """Resolve a published model view by canonical id or alias."""
        direct = self.models.get(model_or_alias)
        if direct is not None:
            return direct
        canonical = self.alias_to_canonical.get(model_or_alias)
        return self.models.get(canonical) if canonical is not None else None

    def resolve_chat_or_completion(self, model_or_alias: str) -> PublishedModelView | None:
        """Resolve a published chat or completion model view by canonical id or alias."""
        view = self.resolve_model(model_or_alias)
        if view is None or view.model_type == "embedding":
            return None
        return view

    def resolve_embedding(self, model_or_alias: str) -> PublishedModelView | None:
        """Resolve a published embedding model view by canonical id or alias."""
        view = self.resolve_model(model_or_alias)
        if view is None or view.model_type != "embedding":
            return None
        return view

    def chat_entries(self) -> tuple[tuple[str, PublishedModelView], ...]:
        """Return ``(model_or_alias, view)`` pairs for every published chat/completion model."""
        entries: list[tuple[str, PublishedModelView]] = []
        for canonical, view in self.models.items():
            if view.model_type == "embedding":
                continue
            entries.append((canonical, view))
            for alias in view.aliases:
                if alias != canonical and self.alias_to_canonical.get(alias) == canonical:
                    entries.append((alias, view))
        return tuple(entries)

    def embedding_entries(self) -> tuple[tuple[str, PublishedModelView], ...]:
        """Return ``(model_or_alias, view)`` pairs for every published embedding model."""
        entries: list[tuple[str, PublishedModelView]] = []
        for canonical, view in self.models.items():
            if view.model_type != "embedding" or not view.has_embedding_adapter:
                continue
            entries.append((canonical, view))
            for alias in view.aliases:
                if alias != canonical and self.alias_to_canonical.get(alias) == canonical:
                    entries.append((alias, view))
        return tuple(entries)


def build_catalog_baseline_view(seed: CatalogModelSeed) -> CatalogModelBaselineView:
    """Project a boot-time ``CatalogModelSeed`` into an adapter-free immutable view."""
    routes: list[CatalogRouteBaselineView] = []
    for r_seed in seed.routes:
        cfg = r_seed.adapter.config
        meta = getattr(cfg, "route_metadata", None) or {}
        upstream = str(meta.get("upstream_provider") or getattr(cfg, "provider", "openai_compat"))
        routes.append(
            CatalogRouteBaselineView(
                route_id=r_seed.route_id,
                endpoint_id=r_seed.endpoint_id,
                yaml_weight=float(r_seed.yaml_weight),
                provider=str(getattr(cfg, "provider", "")),
                upstream_provider=upstream,
                route_provider=str(meta.get("route_provider") or upstream),
                key_provider=str(meta.get("key_provider") or upstream),
                registered_kind=str(
                    getattr(r_seed.adapter, "registered_kind", None)
                    or meta.get("adapter_kind")
                    or getattr(cfg, "provider", "openai_compat")
                ),
                base_url=str(getattr(cfg, "base_url", "")),
                provider_model_id=str(getattr(cfg, "provider_model_id", None) or cfg.id),
                deployment_type=str(getattr(cfg, "deployment_type", "provider_api")),
                config=_redacted_model_config(cfg),
            )
        )
    return CatalogModelBaselineView(
        model_id=seed.model_id,
        model_type=seed.model_type,
        aliases=tuple(seed.aliases),
        required_role=seed.required_role,
        configured_strategy=seed.configured_strategy,
        router_params=seed.router_params,
        routes=tuple(routes),
    )


def _endpoint_view_from_compiled(
    ep: Any,
    *,
    configured_weight: float,
    effective_weight: float,
    admitted: bool,
) -> PublishedEndpointView:
    adapter = ep.adapter
    cfg = adapter.config
    spec = ep.spec
    return PublishedEndpointView(
        route_id=spec.route_id,
        endpoint_id=spec.endpoint_id,
        origin=spec.origin,
        route_type=spec.route_type,
        provider=str(getattr(cfg, "provider", "")),
        upstream_provider=spec.upstream_provider,
        route_provider=spec.route_provider,
        key_provider=spec.key_provider,
        registered_kind=spec.adapter_kind,
        native_format=str(getattr(adapter, "native_format", "openai")),
        base_url=spec.base_url,
        provider_model_id=spec.provider_model_id,
        configured_weight=float(configured_weight),
        effective_weight=float(effective_weight),
        disabled=bool(spec.disabled),
        admitted=bool(admitted),
        is_lab_route=bool(is_lab_route(adapter)),
        serves_text_completions=bool(serves_text_completions(adapter)),
        forwards_reasoning_effort=bool(getattr(adapter, "forwards_reasoning_effort", False)),
        config=_redacted_model_config(cfg),
    )


def _endpoint_view_from_adapter(
    adapter: Any,
    *,
    configured_weight: float,
    effective_weight: float,
    admitted: bool,
) -> PublishedEndpointView:
    cfg = adapter.config
    meta = getattr(cfg, "route_metadata", None) or {}
    ep_id = endpoint_id_for_adapter(adapter)
    rid = route_id_for_adapter(adapter) or ep_id
    upstream = str(meta.get("upstream_provider") or getattr(cfg, "provider", "openai_compat"))
    return PublishedEndpointView(
        route_id=rid,
        endpoint_id=ep_id,
        origin="catalog",
        route_type=str(getattr(cfg, "provider_type", "on_demand")),
        provider=str(getattr(cfg, "provider", "")),
        upstream_provider=upstream,
        route_provider=str(meta.get("route_provider") or upstream),
        key_provider=str(meta.get("key_provider") or upstream),
        registered_kind=str(
            getattr(adapter, "registered_kind", None)
            or meta.get("adapter_kind")
            or getattr(cfg, "provider", "openai_compat")
        ),
        native_format=str(getattr(adapter, "native_format", "openai")),
        base_url=str(getattr(cfg, "base_url", "")),
        provider_model_id=str(getattr(cfg, "provider_model_id", None) or cfg.id),
        configured_weight=float(configured_weight),
        effective_weight=float(effective_weight),
        disabled=False,
        admitted=bool(admitted),
        is_lab_route=bool(is_lab_route(adapter)),
        serves_text_completions=bool(serves_text_completions(adapter)),
        forwards_reasoning_effort=bool(getattr(adapter, "forwards_reasoning_effort", False)),
        config=_redacted_model_config(cfg),
    )


def _collect_embedding_backend_configs(embedding_adapter: Any) -> tuple[ModelConfig, ...]:
    if embedding_adapter is None:
        return ()
    configs: list[ModelConfig] = []

    def _walk(node: Any) -> None:
        children = getattr(node, "_adapters", None) or getattr(node, "backends", None)
        if children:
            for child in children:
                _walk(child)
            return
        cfg = getattr(node, "config", None)
        if cfg is not None:
            configs.append(_redacted_model_config(cfg))

    _walk(embedding_adapter)
    return tuple(configs)


def _project_bundle(
    bundle: PublishedModelBundle,
    *,
    live_table: LiveRoutingTable,
    disabled_providers: frozenset[str],
) -> PublishedModelView:
    security_gate = live_table.security_gate
    canonical = bundle.model_id
    policy = security_gate.policy_for(canonical)
    transition_blocked = security_gate.transition_block_for(canonical) is not None
    effective_required_role = live_table.effective_required_role_for_bundle(bundle)
    enforced_required_role = (
        stricter_role(bundle.required_role, policy.required_role)
        if policy is not None
        else bundle.required_role
    )

    effective_weight_by_id: dict[int, float] = {}
    eligible_pairs: list[tuple[Any, float]] = []
    eligible_ids: set[int] = set()

    if bundle.model_type != "embedding":
        effective_route = bundle.route_table.effective_route_for_model(canonical)
        if effective_route is not None:
            for adapter, eff_w in effective_route.adapters:
                effective_weight_by_id[id(adapter)] = float(eff_w)
        if not transition_blocked:
            eligible_pairs = list(bundle.route_table.eligible_adapters(canonical))
            eligible_ids = {id(adapter) for adapter, _w in eligible_pairs}
    else:
        weight_res = bundle.route_table.weight_override_resolver
        weight_snap = (
            weight_res.get_snapshot_for_model(canonical)
            if weight_res is not None
            and callable(getattr(weight_res, "get_snapshot_for_model", None))
            else {}
        )
        zero_fenced = policy.zero_weight_endpoint_ids if policy is not None else frozenset()
        for ep in bundle.endpoints:
            eff_w = float(weight_snap.get(ep.spec.endpoint_id, ep.spec.weight))
            if (
                ep.spec.disabled
                or ep.adapter.config.provider in disabled_providers
                or ep.spec.endpoint_id in zero_fenced
                or eff_w <= 0.0
            ):
                effective_weight_by_id[id(ep.adapter)] = 0.0
            else:
                effective_weight_by_id[id(ep.adapter)] = eff_w
                if not transition_blocked:
                    eligible_pairs.append((ep.adapter, eff_w))
                    eligible_ids.add(id(ep.adapter))

    compiled_by_adapter_id = {id(ep.adapter): ep for ep in bundle.endpoints}
    endpoints: list[PublishedEndpointView] = []
    for ep in bundle.endpoints:
        eff_w = effective_weight_by_id.get(id(ep.adapter), 0.0)
        endpoints.append(
            _endpoint_view_from_compiled(
                ep,
                configured_weight=float(ep.spec.weight),
                effective_weight=eff_w,
                admitted=(id(ep.adapter) in eligible_ids),
            )
        )

    active_endpoints: list[PublishedEndpointView] = []
    for adapter, route_w in bundle.route.adapters:
        eff_w = effective_weight_by_id.get(id(adapter), 0.0)
        admitted = id(adapter) in eligible_ids
        comp = compiled_by_adapter_id.get(id(adapter))
        if comp is not None:
            active_endpoints.append(
                _endpoint_view_from_compiled(
                    comp,
                    configured_weight=float(route_w),
                    effective_weight=eff_w,
                    admitted=admitted,
                )
            )
        else:
            active_endpoints.append(
                _endpoint_view_from_adapter(
                    adapter,
                    configured_weight=float(route_w),
                    effective_weight=eff_w,
                    admitted=admitted,
                )
            )

    eligible_endpoints: list[PublishedEndpointView] = []
    for adapter, eff_w in eligible_pairs:
        comp = compiled_by_adapter_id.get(id(adapter))
        if comp is not None:
            eligible_endpoints.append(
                _endpoint_view_from_compiled(
                    comp,
                    configured_weight=float(comp.spec.weight),
                    effective_weight=float(eff_w),
                    admitted=True,
                )
            )
        else:
            eligible_endpoints.append(
                _endpoint_view_from_adapter(
                    adapter,
                    configured_weight=float(eff_w),
                    effective_weight=float(eff_w),
                    admitted=True,
                )
            )

    return PublishedModelView(
        model_id=canonical,
        model_type=bundle.model_type,
        origin=bundle.origin,
        aliases=tuple(bundle.aliases),
        declared_required_role=bundle.required_role,
        effective_required_role=effective_required_role,
        enforced_required_role=enforced_required_role,
        admin_only=bool(bundle.route.admin_only),
        strategy=bundle.strategy,
        stamp=bundle.stamp,
        endpoints=tuple(endpoints),
        active_endpoints=tuple(active_endpoints),
        eligible_endpoints=tuple(eligible_endpoints),
        has_embedding_adapter=(
            bundle.model_type == "embedding" and bundle.embedding_adapter is not None
        ),
        embedding_backend_configs=_collect_embedding_backend_configs(bundle.embedding_adapter),
        capability_overrides=bundle.capability_overrides,
        removed_routes=bundle.removed_routes,
        nimbus_params=bundle.nimbus_params,
        nimbus_local_pending=bundle.nimbus_local_pending,
        transition_blocked=transition_blocked,
        published=bool(getattr(bundle.route, "published", True)),
        nimbus_policy_blocked=bool(getattr(bundle.route, "nimbus_policy_blocked", False)),
        reasoning_policy=getattr(bundle, "reasoning_policy", None),
    )


def build_readonly_routing_snapshot(
    live_table: LiveRoutingTable,
    *,
    catalog_seeds: Mapping[str, CatalogModelSeed] | None = None,
) -> ReadOnlyRoutingSnapshot:
    """Capture a lock-consistent immutable ``ReadOnlyRoutingSnapshot`` from *live_table*."""
    with live_table._lock:
        bundles = dict(live_table._bundles)
        alias_map = dict(live_table._alias_to_canonical)
    disabled_providers = live_table.security_gate.disabled_providers

    models_map: dict[str, PublishedModelView] = {}
    for canonical, bundle in bundles.items():
        if live_table.security_gate.is_model_retired(canonical):
            continue
        if not getattr(bundle.route, "published", True):
            continue
        models_map[canonical] = _project_bundle(
            bundle,
            live_table=live_table,
            disabled_providers=disabled_providers,
        )

    filtered_aliases = {
        alias: canonical
        for alias, canonical in alias_map.items()
        if canonical in models_map and alias != canonical
    }
    baselines_map: dict[str, CatalogModelBaselineView] = {
        mid: build_catalog_baseline_view(seed) for mid, seed in (catalog_seeds or {}).items()
    }
    return ReadOnlyRoutingSnapshot(
        models=MappingProxyType(models_map),
        alias_to_canonical=MappingProxyType(filtered_aliases),
        catalog_baselines=MappingProxyType(baselines_map),
        disabled_providers=disabled_providers,
    )
