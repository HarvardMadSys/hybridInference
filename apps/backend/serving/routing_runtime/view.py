"""HTTP-agnostic immutable read-only projections of ``LiveRoutingTable`` state.

Read-only consumers (startup loaders, model listings, pricing sync, Admin GET
views, and steady-state dual-read tests) read immutable value objects built
from a single lock-consistent snapshot of :class:`LiveRoutingTable`.

None of the objects exposed here carry an executable ``BaseAdapter``,
``RouterProtocol``, ``KeyPool``, or upstream credential secret.
"""

from __future__ import annotations

import contextlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

from routing.endpoints import endpoint_id_for_adapter, is_lab_route, route_id_for_adapter
from routing.routers import FixedRouter
from serving.adapters.base import ModelConfig
from serving.pricing import PricingSchedule, freeze_schedule
from serving.protocols.text_completions import serves_text_completions

from .fence import stricter_role
from .snapshot import SnapshotStamp, freeze_value

if TYPE_CHECKING:
    from serving.adapters.base import Admission, DeploymentType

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
    "log_published_route_weight_divergence",
    "published_provider_status",
    "published_route_exclusions",
    "resolve_active_live_routing_table",
    "resolve_readonly_model_view",
    "resolve_readonly_routing_snapshot",
]


_EMPTY_MAP: Mapping[str, Any] = MappingProxyType({})
_DEFAULT_MODALITIES: tuple[str, ...] = ("text",)
_DEFAULT_SUPPORTED_PARAMS: tuple[str, ...] = ("temperature", "top_p", "max_tokens")
_DEFAULT_PRICING: Mapping[str, str] = MappingProxyType(
    {
        "prompt": "0",
        "completion": "0",
        "image": "0",
        "request": "0",
        "input_cache_reads": "0",
        "input_cache_writes": "0",
    }
)


def _freeze_mapping(value: Any) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or not value:
        return _EMPTY_MAP
    return freeze_value(value)


def _freeze_optional_mapping(value: Any) -> Mapping[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    return freeze_value(value) if value else _EMPTY_MAP


def _freeze_pricing_schedule(value: Any) -> PricingSchedule | Mapping[str, Any] | None:
    if isinstance(value, PricingSchedule):
        return freeze_schedule(value)
    if value is None:
        return None
    return freeze_value(value)


@dataclass(frozen=True, slots=True)
class _FrozenModelConfig:
    """Deeply immutable, credential-free read-only projection of ``ModelConfig``."""

    id: str
    name: str
    provider: str
    base_url: str
    api_key: None = None
    api_keys: None = None
    model_type: str = "chat"
    aliases: tuple[str, ...] = ()
    provider_model_id: str | None = None
    endpoint_id: str | None = None
    quantization: str = "bf16"
    input_modalities: tuple[str, ...] = _DEFAULT_MODALITIES
    output_modalities: tuple[str, ...] = _DEFAULT_MODALITIES
    context_length: int = 8192
    max_output_length: int = 4096
    token_limits_declared: bool = False
    supports_tools: bool = False
    supports_structured_output: bool = False
    vllm_structured_outputs: bool = False
    on_demand: bool = False
    supported_params: tuple[str, ...] = _DEFAULT_SUPPORTED_PARAMS
    reasoning_efforts: tuple[str, ...] = ()
    reasoning_effort_map: Mapping[str, str] = field(default_factory=lambda: _EMPTY_MAP)
    strict_reasoning: bool = False
    default_reasoning_effort: str | None = None
    reasoning_off_mode: str = "effort_none"
    reasoning_effort_preset_label: str | None = None
    reasoning_effort_preset_map: Mapping[str, str] = field(default_factory=lambda: _EMPTY_MAP)
    reasoning_effort_declared: bool = True
    pricing: Mapping[str, str] = field(default_factory=lambda: _DEFAULT_PRICING)
    pricing_schedule: PricingSchedule | Mapping[str, Any] | None = None
    pricing_source: Mapping[str, str] | None = None
    pricing_currency: Literal["USD", "CNY"] = "USD"
    processor: str | None = None
    use_bearer_auth: bool = True
    auth_header_name: str | None = None
    auth_format: str | None = None
    extra_headers: Mapping[str, str] = field(default_factory=lambda: _EMPTY_MAP)
    extra_query: Mapping[str, str] = field(default_factory=lambda: _EMPTY_MAP)
    extra_body: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_MAP)
    chat_path: str | None = None
    embeddings_path: str | None = None
    priority_scheduling: bool = False
    admission: Admission | None = None
    admission_lease_socket: str | None = None
    admission_json_formats: bool = False
    null_cache_details_means_miss: bool = False
    provider_profile: str | None = None
    route_metadata: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_MAP)
    deployment_type: DeploymentType = "auto"
    deployment_type_inferred: bool = False
    provider_type: str = "on_demand"
    routewise_pool: str | None = None
    quota_pool: str | None = None
    concurrency_pool: str | None = None
    quota_source: Mapping[str, Any] | None = None
    quota: Mapping[str, Any] | None = None
    concurrency: Mapping[str, Any] | None = None
    include_usage_in_stream: bool = False
    hides_reasoning: bool = False
    openrouter_pinned_provider: str | None = None
    openrouter_sort: str | None = None


def _redacted_model_config(cfg: Any) -> _FrozenModelConfig:
    """Return a detached, credential-free deeply immutable ``ModelConfig`` projection."""
    if isinstance(cfg, _FrozenModelConfig) and (
        cfg.api_key is None
        and cfg.api_keys is None
        and not cfg.extra_headers
        and not cfg.extra_query
    ):
        return cfg
    if isinstance(cfg, ModelConfig):
        return _FrozenModelConfig(
            id=cfg.id,
            name=cfg.name,
            provider=cfg.provider,
            base_url=cfg.base_url,
            api_key=None,
            api_keys=None,
            model_type=cfg.model_type,
            aliases=tuple(cfg.aliases) if cfg.aliases is not None else (),
            provider_model_id=cfg.provider_model_id,
            endpoint_id=cfg.endpoint_id,
            quantization=cfg.quantization,
            input_modalities=(
                tuple(cfg.input_modalities)
                if cfg.input_modalities is not None
                else _DEFAULT_MODALITIES
            ),
            output_modalities=(
                tuple(cfg.output_modalities)
                if cfg.output_modalities is not None
                else _DEFAULT_MODALITIES
            ),
            context_length=cfg.context_length,
            max_output_length=cfg.max_output_length,
            token_limits_declared=cfg.token_limits_declared,
            supports_tools=cfg.supports_tools,
            supports_structured_output=cfg.supports_structured_output,
            vllm_structured_outputs=cfg.vllm_structured_outputs,
            on_demand=cfg.on_demand,
            supported_params=(
                tuple(cfg.supported_params) if cfg.supported_params is not None else ()
            ),
            reasoning_efforts=(
                tuple(cfg.reasoning_efforts) if cfg.reasoning_efforts is not None else ()
            ),
            reasoning_effort_map=_freeze_mapping(cfg.reasoning_effort_map),
            strict_reasoning=cfg.strict_reasoning,
            default_reasoning_effort=cfg.default_reasoning_effort,
            reasoning_off_mode=cfg.reasoning_off_mode,
            reasoning_effort_preset_label=cfg.reasoning_effort_preset_label,
            reasoning_effort_preset_map=_freeze_mapping(cfg.reasoning_effort_preset_map),
            reasoning_effort_declared=cfg.reasoning_effort_declared,
            pricing=_freeze_mapping(cfg.pricing),
            pricing_schedule=_freeze_pricing_schedule(cfg.pricing_schedule),
            pricing_source=_freeze_optional_mapping(cfg.pricing_source),
            pricing_currency=cfg.pricing_currency,
            processor=cfg.processor,
            use_bearer_auth=cfg.use_bearer_auth,
            auth_header_name=cfg.auth_header_name,
            auth_format=cfg.auth_format,
            extra_headers=_EMPTY_MAP,
            extra_query=_EMPTY_MAP,
            extra_body=_freeze_mapping(cfg.extra_body),
            chat_path=cfg.chat_path,
            embeddings_path=cfg.embeddings_path,
            priority_scheduling=cfg.priority_scheduling,
            admission=cfg.admission,
            admission_lease_socket=cfg.admission_lease_socket,
            admission_json_formats=cfg.admission_json_formats,
            null_cache_details_means_miss=cfg.null_cache_details_means_miss,
            provider_profile=cfg.provider_profile,
            route_metadata=_freeze_mapping(cfg.route_metadata),
            deployment_type=cfg.deployment_type,
            deployment_type_inferred=cfg.deployment_type_inferred,
            provider_type=cfg.provider_type,
            routewise_pool=cfg.routewise_pool,
            quota_pool=cfg.quota_pool,
            concurrency_pool=cfg.concurrency_pool,
            quota_source=_freeze_optional_mapping(cfg.quota_source),
            quota=_freeze_optional_mapping(cfg.quota),
            concurrency=_freeze_optional_mapping(cfg.concurrency),
            include_usage_in_stream=cfg.include_usage_in_stream,
            hides_reasoning=cfg.hides_reasoning,
            openrouter_pinned_provider=cfg.openrouter_pinned_provider,
            openrouter_sort=cfg.openrouter_sort,
        )
    return _FrozenModelConfig(
        id=str(getattr(cfg, "id", "")),
        name=str(getattr(cfg, "name", getattr(cfg, "id", ""))),
        provider=str(getattr(cfg, "provider", "")),
        base_url=str(getattr(cfg, "base_url", "")),
        api_key=None,
        api_keys=None,
        model_type=str(getattr(cfg, "model_type", "chat")),
        aliases=tuple(getattr(cfg, "aliases", ()) or ()),
        provider_model_id=getattr(cfg, "provider_model_id", None),
        endpoint_id=getattr(cfg, "endpoint_id", None),
        quantization=str(getattr(cfg, "quantization", "bf16")),
        input_modalities=tuple(getattr(cfg, "input_modalities", None) or _DEFAULT_MODALITIES),
        output_modalities=tuple(getattr(cfg, "output_modalities", None) or _DEFAULT_MODALITIES),
        context_length=int(getattr(cfg, "context_length", 8192)),
        max_output_length=int(getattr(cfg, "max_output_length", 4096)),
        token_limits_declared=bool(getattr(cfg, "token_limits_declared", False)),
        supports_tools=bool(getattr(cfg, "supports_tools", False)),
        supports_structured_output=bool(getattr(cfg, "supports_structured_output", False)),
        vllm_structured_outputs=bool(getattr(cfg, "vllm_structured_outputs", False)),
        on_demand=bool(getattr(cfg, "on_demand", False)),
        supported_params=tuple(getattr(cfg, "supported_params", ()) or ()),
        reasoning_efforts=tuple(getattr(cfg, "reasoning_efforts", ()) or ()),
        reasoning_effort_map=_freeze_mapping(getattr(cfg, "reasoning_effort_map", None)),
        strict_reasoning=bool(getattr(cfg, "strict_reasoning", False)),
        default_reasoning_effort=getattr(cfg, "default_reasoning_effort", None),
        reasoning_off_mode=str(getattr(cfg, "reasoning_off_mode", "effort_none")),
        reasoning_effort_preset_label=getattr(cfg, "reasoning_effort_preset_label", None),
        reasoning_effort_preset_map=_freeze_mapping(
            getattr(cfg, "reasoning_effort_preset_map", None)
        ),
        reasoning_effort_declared=bool(getattr(cfg, "reasoning_effort_declared", True)),
        pricing=_freeze_mapping(getattr(cfg, "pricing", None)),
        pricing_schedule=_freeze_pricing_schedule(getattr(cfg, "pricing_schedule", None)),
        pricing_source=_freeze_optional_mapping(getattr(cfg, "pricing_source", None)),
        pricing_currency=getattr(cfg, "pricing_currency", "USD"),
        processor=getattr(cfg, "processor", None),
        use_bearer_auth=bool(getattr(cfg, "use_bearer_auth", True)),
        auth_header_name=getattr(cfg, "auth_header_name", None),
        auth_format=getattr(cfg, "auth_format", None),
        extra_headers=_EMPTY_MAP,
        extra_query=_EMPTY_MAP,
        extra_body=_freeze_mapping(getattr(cfg, "extra_body", None)),
        chat_path=getattr(cfg, "chat_path", None),
        embeddings_path=getattr(cfg, "embeddings_path", None),
        priority_scheduling=bool(getattr(cfg, "priority_scheduling", False)),
        admission=getattr(cfg, "admission", None),
        admission_lease_socket=getattr(cfg, "admission_lease_socket", None),
        admission_json_formats=bool(getattr(cfg, "admission_json_formats", False)),
        null_cache_details_means_miss=bool(getattr(cfg, "null_cache_details_means_miss", False)),
        provider_profile=getattr(cfg, "provider_profile", None),
        route_metadata=_freeze_mapping(getattr(cfg, "route_metadata", None)),
        deployment_type=getattr(cfg, "deployment_type", "auto"),
        deployment_type_inferred=bool(getattr(cfg, "deployment_type_inferred", False)),
        provider_type=str(getattr(cfg, "provider_type", "on_demand")),
        routewise_pool=getattr(cfg, "routewise_pool", None),
        quota_pool=getattr(cfg, "quota_pool", None),
        concurrency_pool=getattr(cfg, "concurrency_pool", None),
        quota_source=_freeze_optional_mapping(getattr(cfg, "quota_source", None)),
        quota=_freeze_optional_mapping(getattr(cfg, "quota", None)),
        concurrency=_freeze_optional_mapping(getattr(cfg, "concurrency", None)),
        include_usage_in_stream=bool(getattr(cfg, "include_usage_in_stream", False)),
        hides_reasoning=bool(getattr(cfg, "hides_reasoning", False)),
        openrouter_pinned_provider=getattr(cfg, "openrouter_pinned_provider", None),
        openrouter_sort=getattr(cfg, "openrouter_sort", None),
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
    config: _FrozenModelConfig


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
    config: _FrozenModelConfig
    forwards_logprob_token_ids: bool = False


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
    embedding_backend_configs: tuple[_FrozenModelConfig, ...]
    capability_overrides: Mapping[str, Mapping[str, Any]]
    removed_routes: Mapping[str, RemovedRouteRecord]
    nimbus_params: Mapping[str, Any] | None
    nimbus_local_pending: bool
    transition_blocked: bool
    published: bool = True
    nimbus_policy_blocked: bool = False
    security_gate_required_role: str | None = None
    reasoning_policy: CompiledReasoningPolicy | None = None
    uses_hybrid_composition: bool = False

    @property
    def primary_embedding_config(self) -> _FrozenModelConfig | None:
        """Return the primary backend config of an embedding model, if available."""
        return self.embedding_backend_configs[0] if self.embedding_backend_configs else None


@dataclass(frozen=True, slots=True)
class ReadOnlyRoutingSnapshot:
    """Lock-consistent immutable snapshot of all published models and catalog baselines."""

    models: Mapping[str, PublishedModelView]
    alias_to_canonical: Mapping[str, str]
    catalog_baselines: Mapping[str, CatalogModelBaselineView]
    disabled_providers: frozenset[str]

    def resolve_model(self, model_or_alias: str) -> PublishedModelView | None:
        """Resolve a published model view by canonical id first, then alias."""
        direct = self.models.get(model_or_alias)
        if direct is not None:
            return direct
        canonical = self.alias_to_canonical.get(model_or_alias)
        if canonical is not None:
            return self.models.get(canonical)
        return None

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
                if (
                    alias != canonical
                    and alias not in self.models
                    and self.alias_to_canonical.get(alias) == canonical
                ):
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
                if (
                    alias != canonical
                    and alias not in self.models
                    and self.alias_to_canonical.get(alias) == canonical
                ):
                    entries.append((alias, view))
        return tuple(entries)


def _seed_has_capability_baseline(seed: CatalogModelSeed) -> bool:
    for r_seed in seed.routes:
        meta = getattr(r_seed.adapter.config, "route_metadata", None)
        if isinstance(meta, Mapping) and "capability_baseline" in meta:
            return True
    return False


def build_catalog_baseline_view(seed: CatalogModelSeed) -> CatalogModelBaselineView:
    """Project a boot-time ``CatalogModelSeed`` into an adapter-free immutable view."""
    cacheable = not _seed_has_capability_baseline(seed)
    if cacheable:
        cached = getattr(seed, "_cached_baseline_view", None)
        if cached is not None:
            return cached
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
    view = CatalogModelBaselineView(
        model_id=seed.model_id,
        model_type=seed.model_type,
        aliases=tuple(seed.aliases),
        required_role=seed.required_role,
        configured_strategy=seed.configured_strategy,
        router_params=_freeze_mapping(seed.router_params),
        routes=tuple(routes),
    )
    if cacheable:
        with contextlib.suppress(AttributeError, TypeError):
            object.__setattr__(seed, "_cached_baseline_view", view)
    return view


def _redacted_config_for_bundle_adapter(
    bundle: PublishedModelBundle, adapter: Any
) -> _FrozenModelConfig:
    cache = getattr(bundle, "_redacted_configs_by_adapter_id", None)
    if cache is None:
        return _redacted_model_config(adapter.config)
    adapter_id = id(adapter)
    cached = cache.get(adapter_id)
    if cached is not None:
        return cached
    redacted = _redacted_model_config(adapter.config)
    cache[adapter_id] = redacted
    return redacted


def _endpoint_view_from_compiled(
    ep: Any,
    *,
    configured_weight: float,
    effective_weight: float,
    admitted: bool,
    redacted_config: _FrozenModelConfig | None = None,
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
        config=redacted_config if redacted_config is not None else _redacted_model_config(cfg),
        forwards_logprob_token_ids=getattr(adapter, "forwards_logprob_token_ids", False) is True,
    )


def _endpoint_view_from_adapter(
    adapter: Any,
    *,
    configured_weight: float,
    effective_weight: float,
    admitted: bool,
    redacted_config: _FrozenModelConfig | None = None,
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
        config=redacted_config if redacted_config is not None else _redacted_model_config(cfg),
        forwards_logprob_token_ids=getattr(adapter, "forwards_logprob_token_ids", False) is True,
    )


def _collect_embedding_leaf_adapters(embedding_adapter: Any) -> tuple[Any, ...]:
    if embedding_adapter is None:
        return ()
    leaves: list[Any] = []

    def _walk(node: Any) -> None:
        children = getattr(node, "_adapters", None) or getattr(node, "backends", None)
        if children:
            for child in children:
                _walk(child)
            return
        leaves.append(node)

    _walk(embedding_adapter)
    return tuple(leaves)


def _embedding_backend_configs_for_bundle(
    bundle: PublishedModelBundle,
) -> tuple[_FrozenModelConfig, ...]:
    cached = getattr(bundle, "_cached_embedding_configs", None)
    if cached is not None:
        return cached
    if bundle.embedding_adapter is None:
        configs: tuple[_FrozenModelConfig, ...] = ()
    else:
        configs = tuple(
            _redacted_config_for_bundle_adapter(bundle, leaf)
            for leaf in _collect_embedding_leaf_adapters(bundle.embedding_adapter)
            if getattr(leaf, "config", None) is not None
        )
    if hasattr(bundle, "_cached_embedding_configs"):
        bundle._cached_embedding_configs = configs
    return configs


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

    if bundle.model_type != "embedding":
        effective_route = bundle.route_table.effective_route_for_model(canonical)
        if effective_route is not None:
            for adapter, eff_w in effective_route.adapters:
                effective_weight_by_id[id(adapter)] = float(eff_w)
        if not transition_blocked:
            eligible_pairs = list(bundle.route_table.eligible_adapters(canonical))
    else:
        weight_res = bundle.route_table.weight_override_resolver
        weight_snap = (
            weight_res.get_snapshot_for_model(canonical)
            if weight_res is not None
            and callable(getattr(weight_res, "get_snapshot_for_model", None))
            else {}
        )
        disabled_routes = policy.disabled_route_ids if policy is not None else frozenset()
        allowed_routes = policy.allowed_route_ids if policy is not None else None
        zero_fenced = policy.zero_weight_endpoint_ids if policy is not None else frozenset()
        for ep in bundle.endpoints:
            eff_w = float(weight_snap.get(ep.spec.endpoint_id, ep.spec.weight))
            route_id = ep.spec.route_id
            if (
                ep.spec.disabled
                or ep.adapter.config.provider in disabled_providers
                or (disabled_routes and route_id in disabled_routes)
                or (allowed_routes is not None and route_id and route_id not in allowed_routes)
                or ep.spec.endpoint_id in zero_fenced
                or eff_w <= 0.0
            ):
                effective_weight_by_id[id(ep.adapter)] = 0.0
            else:
                effective_weight_by_id[id(ep.adapter)] = eff_w
                if not transition_blocked:
                    eligible_pairs.append((ep.adapter, eff_w))

    admin_only = bool(bundle.route.admin_only)
    published = bool(getattr(bundle.route, "published", True))
    nimbus_policy_blocked = bool(getattr(bundle.route, "nimbus_policy_blocked", False))
    cache_key = (
        policy,
        transition_blocked,
        disabled_providers,
        effective_required_role,
        enforced_required_role,
        admin_only,
        published,
        nimbus_policy_blocked,
        tuple(
            (
                id(ep.adapter),
                float(ep.spec.weight),
                bool(ep.spec.disabled),
                effective_weight_by_id.get(id(ep.adapter), 0.0),
            )
            for ep in bundle.endpoints
        ),
        tuple(
            (id(a), float(w), effective_weight_by_id.get(id(a), 0.0))
            for a, w in bundle.route.adapters
        ),
        tuple((id(a), float(w)) for a, w in eligible_pairs),
    )
    cached = getattr(bundle, "_cached_projected_view", None)
    if cached is not None and cached[0] == cache_key:
        return cached[1]

    eligible_ids = {id(adapter) for adapter, _w in eligible_pairs}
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
                redacted_config=_redacted_config_for_bundle_adapter(bundle, ep.adapter),
            )
        )

    active_endpoints: list[PublishedEndpointView] = []
    if bundle.model_type == "embedding":
        route_weights_by_id = {
            id(adapter): float(route_w) for adapter, route_w in bundle.route.adapters
        }
        active_pairs: list[tuple[Any, float]] = [
            (
                leaf,
                route_weights_by_id.get(
                    id(leaf),
                    float(comp.spec.weight)
                    if (comp := compiled_by_adapter_id.get(id(leaf))) is not None
                    else 1.0,
                ),
            )
            for leaf in _collect_embedding_leaf_adapters(bundle.embedding_adapter)
        ]
    else:
        active_pairs = [(adapter, float(route_w)) for adapter, route_w in bundle.route.adapters]

    for adapter, route_w in active_pairs:
        eff_w = effective_weight_by_id.get(id(adapter), 0.0)
        admitted = id(adapter) in eligible_ids
        comp = compiled_by_adapter_id.get(id(adapter))
        redacted_cfg = _redacted_config_for_bundle_adapter(bundle, adapter)
        if comp is not None:
            active_endpoints.append(
                _endpoint_view_from_compiled(
                    comp,
                    configured_weight=float(route_w),
                    effective_weight=eff_w,
                    admitted=admitted,
                    redacted_config=redacted_cfg,
                )
            )
        else:
            active_endpoints.append(
                _endpoint_view_from_adapter(
                    adapter,
                    configured_weight=float(route_w),
                    effective_weight=eff_w,
                    admitted=admitted,
                    redacted_config=redacted_cfg,
                )
            )

    eligible_endpoints: list[PublishedEndpointView] = []
    for adapter, eff_w in eligible_pairs:
        comp = compiled_by_adapter_id.get(id(adapter))
        redacted_cfg = _redacted_config_for_bundle_adapter(bundle, adapter)
        if comp is not None:
            eligible_endpoints.append(
                _endpoint_view_from_compiled(
                    comp,
                    configured_weight=float(comp.spec.weight),
                    effective_weight=float(eff_w),
                    admitted=True,
                    redacted_config=redacted_cfg,
                )
            )
        else:
            eligible_endpoints.append(
                _endpoint_view_from_adapter(
                    adapter,
                    configured_weight=float(eff_w),
                    effective_weight=float(eff_w),
                    admitted=True,
                    redacted_config=redacted_cfg,
                )
            )

    view = PublishedModelView(
        model_id=canonical,
        model_type=bundle.model_type,
        origin=bundle.origin,
        aliases=tuple(bundle.aliases),
        declared_required_role=bundle.required_role,
        effective_required_role=effective_required_role,
        enforced_required_role=enforced_required_role,
        admin_only=admin_only,
        strategy=bundle.strategy,
        stamp=bundle.stamp,
        endpoints=tuple(endpoints),
        active_endpoints=tuple(active_endpoints),
        eligible_endpoints=tuple(eligible_endpoints),
        has_embedding_adapter=(
            bundle.model_type == "embedding" and bundle.embedding_adapter is not None
        ),
        embedding_backend_configs=_embedding_backend_configs_for_bundle(bundle),
        capability_overrides=bundle.capability_overrides,
        removed_routes=bundle.removed_routes,
        nimbus_params=bundle.nimbus_params,
        nimbus_local_pending=bundle.nimbus_local_pending,
        transition_blocked=transition_blocked,
        published=published,
        nimbus_policy_blocked=nimbus_policy_blocked,
        security_gate_required_role=(policy.required_role if policy is not None else None),
        reasoning_policy=getattr(bundle, "reasoning_policy", None),
        uses_hybrid_composition=(
            bundle.strategy == "fixed" and not isinstance(bundle.router, FixedRouter)
        ),
    )
    if hasattr(bundle, "_cached_projected_view"):
        bundle._cached_projected_view = (cache_key, view)
    return view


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
        if canonical in models_map and alias != canonical and not live_table.is_model_retired(alias)
    }
    # Preserve declared aliases that collide with a canonical model id regardless
    # of publish order so /internal/model-catalog keeps refusing ambiguous catalogs.
    for canonical, view in models_map.items():
        for alias in view.aliases:
            if (
                alias != canonical
                and alias not in filtered_aliases
                and not live_table.is_model_retired(alias)
            ):
                filtered_aliases[alias] = canonical
    seed_items = list(catalog_seeds.items()) if catalog_seeds is not None else []
    baselines_map: dict[str, CatalogModelBaselineView] = {
        mid: build_catalog_baseline_view(seed) for mid, seed in seed_items
    }
    return ReadOnlyRoutingSnapshot(
        models=MappingProxyType(models_map),
        alias_to_canonical=MappingProxyType(filtered_aliases),
        catalog_baselines=MappingProxyType(baselines_map),
        disabled_providers=disabled_providers,
    )


def resolve_active_live_routing_table(
    app_services: Any | None,
    router_exec: Any | None = None,
) -> LiveRoutingTable | None:
    """Return the active ``LiveRoutingTable`` when *app_services* owns runtime state."""
    if app_services is None:
        return None
    live_table = getattr(app_services, "live_routing_table", None)
    if live_table is None:
        return None
    if router_exec is not None:
        underlying = getattr(router_exec, "_router", router_exec)
        if underlying is not getattr(app_services, "router", None):
            return None
    reconciler = getattr(app_services, "routing_reconciler", None)
    is_active = (
        bool(getattr(live_table, "initial_seed_completed", False))
        or bool(getattr(reconciler, "_initial_seed_completed", False))
        or live_table.has_published_history
        or live_table.has_any_bundle()
    )
    return live_table if is_active else None


def resolve_readonly_model_view(
    app_services: Any | None,
    model_or_alias: str,
    router_exec: Any | None = None,
    *,
    live_table: LiveRoutingTable | None = None,
) -> PublishedModelView | None:
    """Resolve and project one published model view in O(1) without scanning other models."""
    if not model_or_alias:
        return None
    table = (
        live_table
        if live_table is not None
        else resolve_active_live_routing_table(app_services, router_exec)
    )
    if table is None or table.is_model_retired(model_or_alias):
        return None
    with table._lock:
        bundle = table._bundles.get(model_or_alias)
        if bundle is None:
            canonical = table._alias_to_canonical.get(model_or_alias)
            bundle = table._bundles.get(canonical) if canonical is not None else None
    if (
        bundle is None
        or table.is_model_retired(bundle.model_id)
        or not getattr(bundle.route, "published", True)
    ):
        return None
    return _project_bundle(
        bundle,
        live_table=table,
        disabled_providers=table.security_gate.disabled_providers,
    )


def resolve_readonly_routing_snapshot(
    app_services: Any | None,
    router_exec: Any | None = None,
) -> ReadOnlyRoutingSnapshot | None:
    """Return an immutable ``ReadOnlyRoutingSnapshot`` when *app_services* owns active runtime state."""
    live_table = resolve_active_live_routing_table(app_services, router_exec)
    if live_table is None:
        return None
    reconciler = getattr(app_services, "routing_reconciler", None)
    if reconciler is not None and callable(getattr(reconciler, "readonly_snapshot", None)):
        return reconciler.readonly_snapshot()
    return live_table.readonly_snapshot()


def published_route_exclusions(
    app_services: Any | None,
    router_exec: Any | None,
) -> list[dict[str, Any]]:
    """Return route-exclusion facts across all published chat models."""
    active_table = resolve_active_live_routing_table(app_services, router_exec)
    if active_table is None:
        get_exclusions = getattr(router_exec, "get_route_exclusions", None)
        return get_exclusions() if callable(get_exclusions) else []
    exclusions: list[dict[str, Any]] = []
    for bundle in active_table.all_bundles().values():
        if bundle.model_type == "embedding" or active_table.is_model_retired(bundle.model_id):
            continue
        get_exclusions = getattr(bundle.route_table, "get_route_exclusions", None)
        if callable(get_exclusions):
            exclusions.extend(get_exclusions())
    return exclusions


def published_provider_status(
    app_services: Any | None,
    router_exec: Any | None,
) -> dict[str, dict[str, Any]]:
    """Return provider health snapshot merged with route exclusions from ``LiveRoutingTable``."""
    active_table = resolve_active_live_routing_table(app_services, router_exec)
    if active_table is None:
        get_status = getattr(router_exec, "get_provider_status", None)
        return get_status() if callable(get_status) else {}
    health_registry = getattr(router_exec, "_health_registry", None) or getattr(
        router_exec, "endpoint_health_registry", None
    )
    status: dict[str, dict[str, Any]] = (
        health_registry.snapshot()
        if health_registry is not None and callable(getattr(health_registry, "snapshot", None))
        else {}
    )
    for fact in published_route_exclusions(app_services, router_exec):
        entry = status.setdefault(fact["endpoint_id"], {})
        models = entry.setdefault("excluded_from_models", [])
        if fact["model_id"] not in models:
            models.append(fact["model_id"])
        reasons = entry.setdefault("exclusion_reasons", [])
        for reason in fact["reasons"]:
            if reason not in reasons:
                reasons.append(reason)
    for entry in status.values():
        if "excluded_from_models" in entry:
            entry["excluded_from_models"].sort()
            entry["exclusion_reasons"].sort()
    return status


def log_published_route_weight_divergence(
    router_exec: Any | None,
    *,
    live_table: LiveRoutingTable | None = None,
) -> None:
    """Log weight-divergence warnings across all published chat models."""
    if live_table is not None and (
        bool(getattr(live_table, "initial_seed_completed", False))
        or live_table.has_published_history
        or live_table.has_any_bundle()
    ):
        for bundle in live_table.all_bundles().values():
            if bundle.model_type == "embedding" or live_table.is_model_retired(bundle.model_id):
                continue
            report = getattr(bundle.route_table, "log_route_weight_divergence", None)
            if callable(report):
                report()
        return
    report = getattr(router_exec, "log_route_weight_divergence", None)
    if callable(report):
        report()
