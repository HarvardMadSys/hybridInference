"""RoutingReconciler: sole publisher of live routing bundles across all runtime triggers."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal

from llm_nimbus.manager.contract import managed_id

from routing.dependencies import RouterBuildDependencies
from routing.endpoints import endpoint_id_for_adapter, route_id_for_adapter
from routing.routers import FixedRouter, ManagedRouter, RouteConfig
from routing.strategies import validate_router_config
from serving.adapters import OpenAICompatAdapter, dynamic_keys, provider_registry
from serving.adapters.upstream_limiter import resolve_deployment_classification
from serving.config import app_config, nimbus_catalog, nimbus_instances, nimbus_routes, revisions
from serving.config.offload_routes import offload_route_setting_key
from serving.config.settings import VALID_ROLES
from serving.protocols.text_completions import is_completion_model
from serving.servers.embedding_fallback import FallbackEmbeddingAdapter
from serving.servers.registry import _make_adapter, _make_provider_id
from serving.servers.routewise_compat import (
    ROUTEWISE_AVAILABLE,
    RouteWiseRouter,
    routewise_router_for,
)
from serving.utils.logging import get_logger

from .bundle import (
    BASELINE_ENTRIES_ATTR,
    CAPABILITY_OVERRIDES_ATTR,
    REMOVED_ENTRIES_ATTR,
    LiveRoutingTable,
    PublishedModelBundle,
    close_exclusive_adapter,
)
from .errors import (
    BaseUrlNotResolvedError,
    EpochChangedError,
    RoutesNotResolvedError,
    RoutingBadRequestError,
    RoutingConflictError,
    RoutingRuntimeError,
    RoutingUnavailableError,
    RoutingValidationError,
    StoredRouteUnbuildableError,
)
from .fence import RoutingSecurityGate
from .provider_specs import (
    OPENROUTER_PROVIDER_RE,
    PROVIDER_TARGETS,
    ProviderTarget,
    config_managed_provider_names,
    config_route_provider_labels,
    configured_provider_specs,
    normalize_openrouter_sort,
    primary_provider_for_target,
    same_upstream_target,
    target_for_provider,
    warn_of_custom_providers_under_reserved_names,
)
from .refresh import model_router_transition_lock, reload_effective_route_resolvers
from .snapshot import (
    MODEL_ROUTER_STRATEGIES,
    PROVIDERS_SCOPE,
    ROUTEWISE_DEFAULTS_SCOPE,
    RoutingModelSnapshot,
    SnapshotStamp,
    _build_detached_providers,
    _build_detached_states,
    _build_detached_weights,
    _read_scope,
    candidate_restore_sort_key,
    candidate_row_args,
    freeze_value,
    has_async_store_method,
    model_required_role_setting_key,
    model_strategy_setting_key,
    normalize_runtime_model_capabilities,
    normalize_runtime_model_pricing,
    thaw_value,
)
from .specs import (
    CompiledEndpoint,
    EndpointSpec,
    adapter_route_type,
    canonical_base_url,
    compile_endpoint,
    preserved_catalog_route_metadata,
    refuse_openrouter_pin_elsewhere,
    resolve_openrouter_endpoint_pricing_with_status,
    validate_base_url,
    validate_base_url_for_target,
    validate_create_route_type_for_provider,
    validate_hidden_reasoning,
    validate_model_type_for_strategy,
    validate_positive_weight,
    validate_resource_route_target,
    validate_route_for_strategy,
    validate_route_limits,
)

if TYPE_CHECKING:
    from routing.offload import OffloadPolicy

logger = get_logger(__name__)

__all__ = [
    "CatalogModelSeed",
    "RoutingReconciler",
]


def _is_base_url_not_resolved_error(exc: BaseException) -> bool:
    if isinstance(exc, BaseUrlNotResolvedError):
        return True
    return (
        getattr(exc, "status_code", None) == 422
        and "could not be resolved" in str(getattr(exc, "detail", exc)).lower()
    )


def _is_unbuildable_route_error(exc: BaseException) -> bool:
    if isinstance(
        exc,
        (RoutingBadRequestError, RoutingConflictError, RoutingValidationError, ValueError),
    ):
        return True
    return getattr(exc, "status_code", None) in (400, 409, 422)


async def _validate_url(base_url: str, *, rebuilt: bool) -> str:
    """Validate *base_url* and normalize DNS failures into ``BaseUrlNotResolvedError``."""
    try:
        return await validate_base_url(base_url, rebuilt=rebuilt)
    except Exception as exc:
        if _is_base_url_not_resolved_error(exc) and not isinstance(exc, BaseUrlNotResolvedError):
            raise BaseUrlNotResolvedError(str(getattr(exc, "detail", exc))) from exc
        raise


@dataclass(frozen=True, slots=True)
class _CatalogRouteSeed:
    """Immutable boot-time baseline route entry captured from MODEL_CATALOG registration."""

    route_id: str
    endpoint_id: str
    yaml_weight: float
    adapter: Any


@dataclass(frozen=True, slots=True)
class CatalogModelSeed:
    """Immutable boot-time baseline model metadata and adapters."""

    model_id: str
    model_type: Literal["chat", "completion", "embedding"]
    aliases: tuple[str, ...]
    required_role: str
    configured_strategy: str
    router_params: Mapping[str, Any]
    routes: tuple[_CatalogRouteSeed, ...]


class _SingleModelOffloadPolicySource:
    """Detached, immutable single-model offload policy view bound to one bundle."""

    __slots__ = ("_model_id", "_policy")

    def __init__(self, model_id: str, policy: OffloadPolicy | None) -> None:
        self._model_id = model_id
        self._policy = policy

    def get_offload_policy(self, model_id: str) -> OffloadPolicy | None:
        return self._policy if model_id == self._model_id else None


@dataclass(frozen=True, slots=True)
class _ResolvedCredentials:
    api_key: str | None
    api_keys: list[str] | None
    active_keys_for_fp: list[str] | None
    withhold_inactive_from: set[str] | frozenset[str] | None = None
    serves_without_key: bool = False
    key_provider: str = ""
    db_keys_to_mark: tuple[str, ...] = ()
    bound_db_keys: tuple[str, ...] = ()
    owned_env_keys: tuple[str, ...] = ()
    active_db_keys: frozenset[str] | None = None
    shared_db_keys: frozenset[str] | None = None
    disabled_env_hashes: frozenset[str] | None = None
    provider_serves_without_key: bool | None = None
    staged_env_tiers: dict[str, str] | None = None
    staged_db_tiers: dict[str, str] | None = None


def _unique_strings(values: Sequence[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for val in values:
        if val in seen:
            continue
        seen.add(val)
        out.append(val)
    return out


def _adapter_sends_no_key(adapter: Any) -> bool:
    cfg = getattr(adapter, "config", None)
    pool = getattr(adapter, "_key_pool", None)
    return bool(
        pool is None and not getattr(cfg, "api_key", None) and not getattr(cfg, "api_keys", None)
    )


def _joins_provider_keys(adapter: Any) -> bool:
    return isinstance(adapter, OpenAICompatAdapter) or hasattr(adapter, "_key_pool")


def _capability_overrides_map(
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    overrides: dict[str, dict[str, Any]] = {}
    for row in rows:
        route_id = str(row.get("route_id") or "").strip()
        if not route_id:
            continue
        raw_caps = row.get("capabilities")
        if raw_caps is not None:
            try:
                normalized = normalize_runtime_model_capabilities(raw_caps)
                if normalized is not None:
                    overrides[route_id] = normalized
            except ValueError:
                logger.warning(
                    "Ignoring invalid capability override row for route_id=%s",
                    route_id,
                    exc_info=True,
                )
            continue
        candidate_dict: dict[str, Any] = {}
        for field_name in (
            "context_length",
            "max_output_length",
            "input_modalities",
            "supports_tools",
            "reasoning_effort_map",
        ):
            if field_name in row and row[field_name] is not None:
                candidate_dict[field_name] = thaw_value(row[field_name])
        if candidate_dict:
            try:
                normalized = normalize_runtime_model_capabilities(candidate_dict)
                if normalized is not None:
                    overrides[route_id] = normalized
            except ValueError:
                logger.warning(
                    "Ignoring invalid capability override columns for route_id=%s",
                    route_id,
                    exc_info=True,
                )
    return overrides


def _runtime_route_ids_for_target(
    *,
    model_id: str,
    target: ProviderTarget,
    base_url: str,
    route_id: str | None,
    endpoint_id: str | None,
) -> tuple[str, str]:
    def check_id(rid: str | None) -> str:
        expected = _make_provider_id(model_id, target.kind, base_url)
        if rid is None or rid == expected:
            return expected
        known_providers = set(PROVIDER_TARGETS) | {
            d.provider for d in provider_registry.list_provider_definitions()
        }
        for provider in sorted(known_providers):
            try:
                other = target_for_provider(provider)
            except RoutingRuntimeError:
                continue
            if other.kind == target.kind:
                continue
            if rid == _make_provider_id(model_id, other.kind, base_url):
                raise RoutingValidationError(
                    f"runtime route_id {rid!r} belongs to provider "
                    f"{other.provider!r}, not {target.provider!r}"
                )
        return rid

    if endpoint_id is None:
        minted = check_id(route_id)
        return minted, minted
    if route_id is None:
        raise RoutingValidationError("endpoint_id requires route_id")
    return route_id, check_id(endpoint_id)


def _declared_capabilities_from_adapter(adapter: Any) -> dict[str, Any] | None:
    cfg = adapter.config
    meta = getattr(cfg, "route_metadata", None)
    if not isinstance(meta, Mapping) or meta.get("declared_capabilities") is not True:
        return None
    baseline = meta.get("capability_baseline")
    if isinstance(baseline, Mapping):
        declared = dict(baseline)
    else:
        declared = {
            "context_length": int(cfg.context_length),
            "max_output_length": int(cfg.max_output_length),
            "input_modalities": list(cfg.input_modalities or ["text"]),
            "supports_tools": bool(cfg.supports_tools),
        }
        effort_map = getattr(cfg, "reasoning_effort_map", None)
        if effort_map:
            declared["reasoning_effort_map"] = dict(effort_map)
    return normalize_runtime_model_capabilities(declared)


def _preserved_openrouter_pricing_from_prior(
    prior_entry: tuple[Any, float, str] | None,
    *,
    target: ProviderTarget,
    cleaned_url: str,
    provider_model_id: str,
    pinned_provider: str,
) -> dict[str, Any] | None:
    """Preserve valid OpenRouter pinned-endpoint pricing across transient discovery outages."""
    if prior_entry is None:
        return None
    prior_cfg = getattr(prior_entry[0], "config", None)
    if prior_cfg is None:
        return None
    prior_meta = getattr(prior_cfg, "route_metadata", None) or {}
    if prior_meta.get("pricing_source") != "openrouter_endpoint":
        return None
    prior_pricing = getattr(prior_cfg, "pricing", None)
    if not isinstance(prior_pricing, Mapping) or not prior_pricing:
        return None
    prior_upstream = str(prior_meta.get("upstream_provider") or getattr(prior_cfg, "provider", ""))
    if not same_upstream_target(target, prior_upstream):
        return None
    if canonical_base_url(getattr(prior_cfg, "base_url", None)) != canonical_base_url(cleaned_url):
        return None
    prior_pm_id = str(
        getattr(prior_cfg, "provider_model_id", None) or getattr(prior_cfg, "id", "")
    ).strip()
    if prior_pm_id != provider_model_id.strip():
        return None
    return {
        "provider": str(prior_meta.get("pricing_provider") or pinned_provider),
        "pricing": {str(k): str(v) for k, v in dict(prior_pricing).items()},
    }


def _prior_matches_base_spec(
    prior_adapter: Any,
    prior_endpoint_id: str,
    ep_spec: EndpointSpec,
) -> bool:
    """Return whether an already-live adapter matches *ep_spec* apart from active credentials."""
    if _adapter_sends_no_key(prior_adapter):
        return False
    registered_kind = getattr(prior_adapter, "registered_kind", None)
    if registered_kind is not None and registered_kind != ep_spec.adapter_kind:
        return False
    cfg = prior_adapter.config
    meta = getattr(cfg, "route_metadata", None) or {}
    base_fp = meta.get("adapter_base_fingerprint")
    if isinstance(base_fp, str) and base_fp:
        return base_fp == ep_spec.adapter_fingerprint()
    prior_origin: Literal["catalog_override", "runtime_candidate"] | None = (
        "runtime_candidate"
        if meta.get("runtime_candidate") is True
        else (
            "catalog_override"
            if ep_spec.origin == "catalog_override" and meta.get("route_id") == ep_spec.route_id
            else None
        )
    )
    if prior_origin != ep_spec.origin:
        return False
    if prior_endpoint_id != ep_spec.endpoint_id:
        return False
    if meta.get("api_key_id") != ep_spec.api_key_id:
        return False
    if str(meta.get("upstream_provider") or cfg.provider) != ep_spec.upstream_provider:
        return False
    if canonical_base_url(getattr(cfg, "base_url", None)) != canonical_base_url(ep_spec.base_url):
        return False
    if str(getattr(cfg, "provider_model_id", None) or cfg.id) != ep_spec.provider_model_id:
        return False
    if adapter_route_type(prior_adapter) != ep_spec.route_type:
        return False
    if ep_spec.pricing is not None and thaw_value(getattr(cfg, "pricing", None)) != thaw_value(
        ep_spec.pricing
    ):
        return False
    return _declared_capabilities_from_adapter(prior_adapter) == thaw_value(ep_spec.capabilities)


def _spec_from_existing_adapter(
    *,
    model_id: str,
    model_type: str,
    route_id: str,
    endpoint_id: str,
    weight: float,
    adapter: Any,
    origin: Literal["catalog", "catalog_override", "runtime_candidate", "nimbus_local"],
    disabled: bool = False,
    capabilities: Mapping[str, Any] | None = None,
    capability_override: Mapping[str, Any] | None = None,
) -> EndpointSpec:
    cfg = adapter.config
    meta = getattr(cfg, "route_metadata", None) or {}
    upstream = str(meta.get("upstream_provider") or getattr(cfg, "provider", "openai_compat"))
    route_prov = str(meta.get("route_provider") or upstream)
    key_prov = str(meta.get("key_provider") or upstream)
    extra_meta = dict(meta) if isinstance(meta, Mapping) else {}
    preserved_meta = preserved_catalog_route_metadata(cfg)
    if preserved_meta and "_analytics_label" in preserved_meta:
        extra_meta["_analytics_label"] = preserved_meta["_analytics_label"]
    adapter_kind = str(
        getattr(adapter, "registered_kind", None)
        or meta.get("adapter_kind")
        or getattr(cfg, "provider", "openai_compat")
    )
    quota = getattr(cfg, "quota", None) or {}
    conc = getattr(cfg, "concurrency", None) or {}
    resolved_caps = (
        capabilities if capabilities is not None else _declared_capabilities_from_adapter(adapter)
    )
    return EndpointSpec(
        model_id=model_id,
        route_id=route_id,
        endpoint_id=endpoint_id,
        origin=origin,
        model_type=model_type,
        route_type=adapter_route_type(adapter),
        upstream_provider=upstream,
        route_provider=route_prov,
        adapter_kind=adapter_kind,
        key_provider=key_prov,
        base_url=str(getattr(cfg, "base_url", "")),
        provider_model_id=str(getattr(cfg, "provider_model_id", None) or cfg.id),
        api_key_id=meta.get("api_key_id"),
        openrouter_sort=getattr(cfg, "openrouter_sort", None),
        deployment_type=str(getattr(cfg, "deployment_type", "provider_api")),
        deployment_type_inferred=bool(getattr(cfg, "deployment_type_inferred", False)),
        weight=float(weight),
        disabled=disabled,
        quota_limit=quota.get("limit") if isinstance(quota, Mapping) else None,
        concurrency_limit=conc.get("limit") if isinstance(conc, Mapping) else None,
        admission=getattr(cfg, "admission", None),
        admission_lease_socket=getattr(cfg, "admission_lease_socket", None),
        admission_json_formats=bool(getattr(cfg, "admission_json_formats", False)),
        capabilities=resolved_caps,
        capability_override=capability_override,
        routewise_pool=getattr(cfg, "routewise_pool", None),
        quota_pool=getattr(cfg, "quota_pool", None),
        quota_source=getattr(cfg, "quota_source", None),
        quota_config=quota if isinstance(quota, Mapping) and quota else None,
        concurrency_pool=getattr(cfg, "concurrency_pool", None),
        concurrency_config=conc if isinstance(conc, Mapping) and conc else None,
        extra_route_metadata=extra_meta,
    )


def _detach_weight_resolver(resolver: Any | None, model_id: str) -> Any | None:
    if resolver is None:
        return None
    get_snap = getattr(resolver, "get_snapshot_for_model", None)
    if callable(get_snap):
        try:
            weights = dict(get_snap(model_id))
            return _build_detached_weights(model_id, weights)
        except Exception:
            pass
    return _build_detached_weights(model_id, {})


def _detach_state_resolver(
    resolver: Any | None,
    model_id: str | None = None,
) -> Any | None:
    if resolver is None:
        return None
    raw_states = getattr(resolver, "_states", None)
    if isinstance(raw_states, Mapping):
        if model_id is not None:
            return _build_detached_states(
                {
                    key: st
                    for key, st in raw_states.items()
                    if isinstance(key, tuple) and len(key) == 2 and key[0] == model_id
                }
            )
        return _build_detached_states(dict(raw_states))
    return _build_detached_states({})


def _detach_disabled_provider_resolver(resolver: Any | None) -> Any | None:
    if resolver is None:
        return None
    raw_disabled = getattr(resolver, "_disabled", None)
    if raw_disabled is not None:
        return _build_detached_providers(frozenset(raw_disabled))
    return _build_detached_providers(frozenset())


def _detach_offload_resolver(resolver: Any | None, model_id: str) -> Any | None:
    if resolver is None:
        return None
    get_policy = getattr(resolver, "get_offload_policy", None)
    if callable(get_policy):
        with contextlib.suppress(Exception):
            return _SingleModelOffloadPolicySource(model_id, get_policy(model_id))
    return None


class RoutingReconciler:
    """Sole publisher of runtime routing bundles across startup, sync, restore and Admin writes."""

    def __init__(
        self,
        services: Any,
        *,
        live_table: LiveRoutingTable | None = None,
        adapter_factory: Callable[[str, dict[str, Any]], Any] = _make_adapter,
        seed: bool = True,
    ) -> None:
        """Bind *services* to a single ``LiveRoutingTable`` and seed initial catalog routes."""
        self.services = services
        shared_router = getattr(services, "router", None)
        if live_table is None:
            existing_gate = (
                shared_router.dispatch_gate if isinstance(shared_router, FixedRouter) else None
            )
            gate = (
                existing_gate
                if isinstance(existing_gate, RoutingSecurityGate)
                else RoutingSecurityGate()
            )
            live_table = LiveRoutingTable(security_gate=gate)
        self.live_table = live_table
        self.security_gate = live_table.security_gate
        self._adapter_factory = adapter_factory
        if isinstance(shared_router, FixedRouter):
            shared_router.dispatch_gate = self.security_gate
        registry = getattr(services, "model_router_registry", None)
        if registry is not None and getattr(registry, "_dependencies", None) is not None:
            deps = registry._dependencies
            if getattr(deps, "dispatch_gate", None) is not self.security_gate:
                registry._dependencies = RouterBuildDependencies(
                    health_registry=deps.health_registry,
                    dispatch_gate=self.security_gate,
                )
        self._catalog_seeds: dict[str, CatalogModelSeed] = {}
        self._alias_to_catalog: dict[str, str] = {}
        self._bound_db_keys_lock = threading.Lock()
        self._bound_db_keys_cache: tuple[str, int, frozenset[str]] | None = None
        if seed:
            self.seed_from_services()

    def cache_bound_db_keys(
        self,
        epoch: str,
        provider_revision: int,
        bound_db_key_ids: frozenset[str],
    ) -> None:
        """Cache global DB key bindings for one ``(epoch, @providers revision)`` pair."""
        if epoch in ("", "in-memory", "local"):
            return
        with self._bound_db_keys_lock:
            self._bound_db_keys_cache = (epoch, int(provider_revision), frozenset(bound_db_key_ids))

    def get_cached_bound_db_keys(self) -> tuple[str, int, frozenset[str]] | None:
        """Return the cached ``(epoch, provider_revision, bound_db_key_ids)`` tuple, if any."""
        with self._bound_db_keys_lock:
            return self._bound_db_keys_cache

    @property
    def catalog_seeds(self) -> Mapping[str, CatalogModelSeed]:
        """Return immutable catalog boot seeds keyed by canonical model id."""
        return self._catalog_seeds

    def _seed_one_chat_model(
        self,
        canonical: str,
        route: RouteConfig,
        aliases: tuple[str, ...],
        *,
        shared_router: FixedRouter,
        registry: Any | None,
        boot_stamp: SnapshotStamp,
        baseline_adapters: list[Any],
    ) -> None:
        live_entries = list(
            route.raw_adapters
            or [
                (adapter, weight, endpoint_id_for_adapter(adapter))
                for adapter, weight in route.adapters
            ]
        )
        explicit_baseline = getattr(route, BASELINE_ENTRIES_ATTR, None)
        is_runtime_only = explicit_baseline == [] or (
            explicit_baseline is None
            and bool(live_entries)
            and all(
                (getattr(a.config, "route_metadata", None) or {}).get("runtime_candidate") is True
                for a, _, _ in live_entries
            )
        )
        baseline_entries = (
            []
            if is_runtime_only
            else list(explicit_baseline if explicit_baseline is not None else live_entries)
        )
        # Chat and text-only models share a route table. Catalog overrides and
        # new endpoints must retain the original interface across republishes.
        model_type: Literal["chat", "completion"] = (
            "completion"
            if is_completion_model(a.config for a, _, _ in baseline_entries)
            else "chat"
        )
        if not is_runtime_only:
            setattr(route, BASELINE_ENTRIES_ATTR, list(baseline_entries))
        seeds: list[_CatalogRouteSeed] = []
        baseline_adapter_ids: set[int] = set()
        for adapter, weight, ep_id in baseline_entries:
            rid = route_id_for_adapter(adapter) or ep_id
            seeds.append(
                _CatalogRouteSeed(
                    route_id=rid,
                    endpoint_id=ep_id,
                    yaml_weight=float(weight),
                    adapter=adapter,
                )
            )
            baseline_adapters.append(adapter)
            baseline_adapter_ids.add(id(adapter))
        route_cap_overrides = getattr(route, CAPABILITY_OVERRIDES_ATTR, None) or {}
        compiled_eps: list[CompiledEndpoint] = []
        for adapter, weight, ep_id in live_entries:
            rid = route_id_for_adapter(adapter) or ep_id
            meta = getattr(adapter.config, "route_metadata", None) or {}
            if is_runtime_only or meta.get("runtime_candidate") is True:
                ep_origin: Literal[
                    "catalog", "catalog_override", "runtime_candidate", "nimbus_local"
                ] = "runtime_candidate"
            elif meta.get("nimbus_engine") is not None:
                ep_origin = "nimbus_local"
            elif id(adapter) not in baseline_adapter_ids:
                ep_origin = "catalog_override"
            else:
                ep_origin = "catalog"
            ep_spec = _spec_from_existing_adapter(
                model_id=canonical,
                model_type=model_type,
                route_id=rid,
                endpoint_id=ep_id,
                weight=float(weight),
                adapter=adapter,
                origin=ep_origin,
                capability_override=route_cap_overrides.get(rid),
            )
            compiled_eps.append(
                CompiledEndpoint(
                    spec=ep_spec,
                    fingerprint=ep_spec.adapter_fingerprint(),
                    adapter=adapter,
                    reused=True,
                )
            )
        role_for_route = route.required_role or ("admin" if route.admin_only else "free")
        allowed_rids = frozenset(ep.spec.route_id for ep in compiled_eps)
        if not is_runtime_only:
            cfg_strategy = (
                registry.get_configured_router_name(canonical)
                if registry is not None
                and callable(getattr(registry, "get_configured_router_name", None))
                else "fixed"
            )
            raw_cfg = (
                registry._configs.get(canonical, {})
                if registry is not None and isinstance(getattr(registry, "_configs", None), dict)
                else {}
            )
            router_params = freeze_value(raw_cfg.get("router_params") or {})
            seed = CatalogModelSeed(
                model_id=canonical,
                model_type=model_type,
                aliases=aliases,
                required_role=role_for_route,
                configured_strategy=cfg_strategy,
                router_params=router_params,
                routes=tuple(seeds),
            )
            self._catalog_seeds[canonical] = seed
            nimbus_cap = (
                router_params.get("cloud_max_input_tokens") if cfg_strategy == "nimbus" else None
            )
            self.security_gate.seed_baseline_model(
                canonical,
                aliases=aliases,
                required_role=seed.required_role,
                nimbus_active=(cfg_strategy == "nimbus"),
                cloud_max_input_tokens=int(nimbus_cap) if nimbus_cap is not None else None,
                allowed_route_ids=allowed_rids,
            )
        else:
            self.security_gate.seed_baseline_model(
                canonical,
                aliases=aliases,
                required_role=role_for_route,
                allowed_route_ids=allowed_rids,
            )

        # Detach resolver snapshots so a later reconciliation mutating the shared
        # resolvers cannot perturb requests still bound to this boot bundle.
        boot_table = FixedRouter(
            health_registry=shared_router.endpoint_health_registry,
            weight_override_resolver=_detach_weight_resolver(
                shared_router.weight_override_resolver, canonical
            ),
            route_state_resolver=_detach_state_resolver(
                shared_router.route_state_resolver, canonical
            ),
            disabled_provider_resolver=_detach_disabled_provider_resolver(
                shared_router.disabled_provider_resolver
            ),
            offload_policy_resolver=_detach_offload_resolver(
                shared_router.offload_policy_resolver, canonical
            ),
            dispatch_gate=self.security_gate,
            prefill_load=shared_router.prefill_load,
            affinity_owner=shared_router,
        )
        boot_table.batch_route_resolver = getattr(shared_router, "batch_route_resolver", None)
        boot_pairs = [(ep.adapter, ep.spec.weight) for ep in compiled_eps]
        boot_triples = [(ep.adapter, ep.spec.weight, ep.spec.endpoint_id) for ep in compiled_eps]
        if boot_pairs:
            boot_table.register_route(
                canonical,
                boot_pairs,
                aliases=list(aliases),
                admin_only=(role_for_route == "admin"),
                required_role=role_for_route,
                published=route.published,
            )
            boot_route = boot_table.routes[canonical]
            boot_route.raw_adapters = boot_triples
        else:
            boot_route = RouteConfig(
                adapters=[],
                raw_adapters=boot_triples,
                canonical_model_id=canonical,
                admin_only=(role_for_route == "admin"),
                required_role=role_for_route,
                published=route.published,
            )
            boot_table.routes[canonical] = boot_route
            for alias in aliases:
                boot_table.routes[alias] = boot_route
        setattr(boot_route, BASELINE_ENTRIES_ATTR, list(baseline_entries))
        boot_route._catalog_or_runtime_baseline_role = role_for_route
        if route_cap_overrides:
            setattr(boot_route, CAPABILITY_OVERRIDES_ATTR, dict(route_cap_overrides))

        active_strategy = (
            registry.get_router_name(canonical)
            if registry is not None and callable(getattr(registry, "get_router_name", None))
            else "fixed"
        )
        reg_router = (
            registry.get_cached_router(canonical)
            if registry is not None
            and isinstance(getattr(registry, "_cache", None), dict)
            and callable(getattr(registry, "get_cached_router", None))
            else shared_router
        )
        if reg_router is shared_router or reg_router is None:
            active_router: Any = boot_table
        else:
            active_router = reg_router
            boot_table.offload_policy_resolver = None
            attach_fn = getattr(active_router, "attach_route_table", None)
            if callable(attach_fn):
                attach_fn(boot_table, model_scope={canonical})
        rw = routewise_router_for(active_router)
        if rw is not None:
            rw._dispatch_gate = self.security_gate
            self.live_table.set_routewise_state(canonical, rw.runtime_state)
        if hasattr(active_router, "_dispatch_gate"):
            active_router._dispatch_gate = self.security_gate

        boot_bundle = PublishedModelBundle(
            model_id=canonical,
            model_type=model_type,
            origin="runtime" if is_runtime_only else "catalog",
            aliases=aliases,
            required_role=role_for_route,
            strategy=active_strategy,
            stamp=boot_stamp,
            endpoints=tuple(compiled_eps),
            route=boot_route,
            route_table=boot_table,
            router=active_router,
            nimbus_params=(
                registry.get_nimbus_params(canonical)
                if registry is not None
                and active_strategy == "nimbus"
                and callable(getattr(registry, "get_nimbus_params", None))
                else None
            ),
            capability_overrides=dict(route_cap_overrides),
        )
        if rw is not None:
            bind_lease = getattr(rw, "bind_bundle_lease_source", None)
            if callable(bind_lease):
                bind_lease(
                    boot_bundle._try_acquire_active_lease,
                    inflight_fork_source=boot_bundle.try_fork_inflight_lease,
                )
        with self.live_table._lock:
            self.live_table._bundles[canonical] = boot_bundle
            for alias in aliases:
                self.live_table._alias_to_canonical[alias] = canonical
                self._alias_to_catalog[alias] = canonical
        # Mirror boot_route back into shared_router.routes so inference paths
        # confirm identity with the seeded bundle before any DB reconcile runs.
        with shared_router._lock:
            shared_router.routes[canonical] = boot_route
            for alias in aliases:
                shared_router.routes[alias] = boot_route

    def _seed_one_embedding_model(
        self,
        canonical: str,
        route: RouteConfig,
        aliases: tuple[str, ...],
        *,
        shared_router: FixedRouter,
        emb_adapters: Mapping[str, Any],
        boot_stamp: SnapshotStamp,
        baseline_adapters: list[Any],
    ) -> None:
        raw_entries = list(
            getattr(route, BASELINE_ENTRIES_ATTR, None)
            or route.raw_adapters
            or [
                (adapter, weight, endpoint_id_for_adapter(adapter))
                for adapter, weight in route.adapters
            ]
        )
        setattr(route, BASELINE_ENTRIES_ATTR, list(raw_entries))
        seeds: list[_CatalogRouteSeed] = []
        compiled_eps: list[CompiledEndpoint] = []
        for adapter, weight, ep_id in raw_entries:
            rid = route_id_for_adapter(adapter) or ep_id
            seeds.append(
                _CatalogRouteSeed(
                    route_id=rid,
                    endpoint_id=ep_id,
                    yaml_weight=float(weight),
                    adapter=adapter,
                )
            )
            baseline_adapters.append(adapter)
            ep_spec = _spec_from_existing_adapter(
                model_id=canonical,
                model_type="embedding",
                route_id=rid,
                endpoint_id=ep_id,
                weight=float(weight),
                adapter=adapter,
                origin="catalog",
            )
            compiled_eps.append(
                CompiledEndpoint(
                    spec=ep_spec,
                    fingerprint=ep_spec.adapter_fingerprint(),
                    adapter=adapter,
                    reused=True,
                )
            )
        role_for_route = route.required_role or ("admin" if route.admin_only else "free")
        seed = CatalogModelSeed(
            model_id=canonical,
            model_type="embedding",
            aliases=aliases,
            required_role=role_for_route,
            configured_strategy="fixed",
            router_params=freeze_value({}),
            routes=tuple(seeds),
        )
        self._catalog_seeds[canonical] = seed
        self.security_gate.seed_baseline_model(
            canonical,
            aliases=aliases,
            required_role=seed.required_role,
            allowed_route_ids=frozenset(ep.spec.route_id for ep in compiled_eps),
        )
        emb_adapter = emb_adapters.get(canonical)
        if isinstance(emb_adapter, FallbackEmbeddingAdapter):
            emb_adapter._dispatch_gate = self.security_gate
            emb_adapter._model_id = canonical
        emb_boot_table = FixedRouter(
            health_registry=shared_router.endpoint_health_registry,
            weight_override_resolver=_detach_weight_resolver(
                shared_router.weight_override_resolver, canonical
            ),
            route_state_resolver=_detach_state_resolver(
                shared_router.route_state_resolver, canonical
            ),
            disabled_provider_resolver=_detach_disabled_provider_resolver(
                shared_router.disabled_provider_resolver
            ),
            dispatch_gate=self.security_gate,
        )
        emb_boot_table.batch_route_resolver = getattr(shared_router, "batch_route_resolver", None)
        emb_pairs = [(ep.adapter, ep.spec.weight) for ep in compiled_eps]
        emb_triples = [(ep.adapter, ep.spec.weight, ep.spec.endpoint_id) for ep in compiled_eps]
        if emb_pairs:
            emb_boot_table.register_embedding_route(
                canonical,
                emb_pairs,
                aliases=list(aliases),
                admin_only=(seed.required_role == "admin"),
                required_role=seed.required_role,
            )
            emb_boot_route = emb_boot_table.embedding_routes[canonical]
            emb_boot_route.raw_adapters = emb_triples
        else:
            emb_boot_route = RouteConfig(
                adapters=[],
                raw_adapters=emb_triples,
                canonical_model_id=canonical,
                admin_only=(seed.required_role == "admin"),
                required_role=seed.required_role,
            )
            emb_boot_table.embedding_routes[canonical] = emb_boot_route
            for alias in aliases:
                emb_boot_table.embedding_routes[alias] = emb_boot_route
        setattr(emb_boot_route, BASELINE_ENTRIES_ATTR, list(raw_entries))
        emb_boot_route._catalog_or_runtime_baseline_role = seed.required_role
        boot_bundle = PublishedModelBundle(
            model_id=canonical,
            model_type="embedding",
            origin="catalog",
            aliases=aliases,
            required_role=seed.required_role,
            strategy="fixed",
            stamp=boot_stamp,
            endpoints=tuple(compiled_eps),
            route=emb_boot_route,
            route_table=emb_boot_table,
            router=emb_boot_table,
            embedding_adapter=emb_adapter,
        )
        with self.live_table._lock:
            self.live_table._bundles[canonical] = boot_bundle
            for alias in aliases:
                self.live_table._alias_to_canonical[alias] = canonical
                self._alias_to_catalog[alias] = canonical
        with shared_router._lock:
            shared_router.embedding_routes[canonical] = emb_boot_route
            for alias in aliases:
                shared_router.embedding_routes[alias] = emb_boot_route

    def seed_from_services(self) -> None:
        """Capture initial boot catalog routes and publish boot bundles into ``LiveRoutingTable``."""
        shared_router = getattr(self.services, "router", None)
        if not isinstance(shared_router, FixedRouter):
            return
        registry = getattr(self.services, "model_router_registry", None)
        aliases_by_canonical: dict[str, list[str]] = {}
        for key, route in list(shared_router.routes.items()):
            canonical = route.canonical_model_id or (
                route.adapters[0][0].config.id if route.adapters else key
            )
            if key != canonical:
                aliases_by_canonical.setdefault(canonical, []).append(key)
                self._alias_to_catalog[key] = canonical
        for key, route in list(shared_router.embedding_routes.items()):
            canonical = route.canonical_model_id or (
                route.adapters[0][0].config.id if route.adapters else key
            )
            if key != canonical:
                aliases_by_canonical.setdefault(canonical, []).append(key)
                self._alias_to_catalog[key] = canonical

        boot_stamp = SnapshotStamp(
            epoch="boot",
            model_revision=0,
            provider_revision=0,
            routewise_defaults_revision=0,
        )
        baseline_adapters: list[Any] = []

        for model_id, route in list(shared_router.routes.items()):
            canonical = route.canonical_model_id or (
                route.adapters[0][0].config.id if route.adapters else model_id
            )
            if model_id != canonical:
                continue
            existing = self.live_table.resolve(canonical)
            if existing is not None and existing.stamp.epoch != "boot":
                continue
            aliases = tuple(sorted(set(aliases_by_canonical.get(canonical, ()))))
            self._seed_one_chat_model(
                canonical,
                route,
                aliases,
                shared_router=shared_router,
                registry=registry,
                boot_stamp=boot_stamp,
                baseline_adapters=baseline_adapters,
            )

        emb_adapters = getattr(self.services, "embedding_adapters", None) or {}
        for model_id, route in list(shared_router.embedding_routes.items()):
            canonical = route.canonical_model_id or (
                route.adapters[0][0].config.id if route.adapters else model_id
            )
            if model_id != canonical:
                continue
            existing = self.live_table.resolve(canonical)
            if existing is not None and existing.stamp.epoch != "boot":
                continue
            aliases = tuple(sorted(set(aliases_by_canonical.get(canonical, ()))))
            self._seed_one_embedding_model(
                canonical,
                route,
                aliases,
                shared_router=shared_router,
                emb_adapters=emb_adapters,
                boot_stamp=boot_stamp,
                baseline_adapters=baseline_adapters,
            )

        if baseline_adapters:
            self.live_table.register_baseline_adapters(baseline_adapters)

    def _ensure_catalog_seed(self, model_id: str) -> None:
        """Capture an unseeded catalog route on ``services.router`` lazily before reconciling."""
        if (
            model_id in self._catalog_seeds
            or model_id in self._alias_to_catalog
            or self.live_table.resolve(model_id) is not None
            or self.security_gate.is_model_retired(model_id)
        ):
            return
        shared_router = getattr(self.services, "router", None)
        if not isinstance(shared_router, FixedRouter):
            return
        boot_stamp = SnapshotStamp(
            epoch="boot",
            model_revision=0,
            provider_revision=0,
            routewise_defaults_revision=0,
        )
        baseline_adapters: list[Any] = []
        route = shared_router.routes.get(model_id)
        if route is not None:
            live_entries = list(
                route.raw_adapters
                or [
                    (adapter, weight, endpoint_id_for_adapter(adapter))
                    for adapter, weight in route.adapters
                ]
            )
            explicit_baseline = getattr(route, BASELINE_ENTRIES_ATTR, None)
            is_runtime_only = explicit_baseline == [] or (
                explicit_baseline is None
                and bool(live_entries)
                and all(
                    (getattr(a.config, "route_metadata", None) or {}).get("runtime_candidate")
                    is True
                    for a, _, _ in live_entries
                )
            )
            if not is_runtime_only:
                canonical = route.canonical_model_id or (
                    route.adapters[0][0].config.id if route.adapters else model_id
                )
                aliases = tuple(
                    sorted(
                        k
                        for k, r in list(shared_router.routes.items())
                        if k != canonical
                        and (r is route or (r.canonical_model_id or k) == canonical)
                    )
                )
                registry = getattr(self.services, "model_router_registry", None)
                self._seed_one_chat_model(
                    canonical,
                    route,
                    aliases,
                    shared_router=shared_router,
                    registry=registry,
                    boot_stamp=boot_stamp,
                    baseline_adapters=baseline_adapters,
                )
                if baseline_adapters:
                    self.live_table.register_baseline_adapters(baseline_adapters)
            return

        emb_route = shared_router.embedding_routes.get(model_id)
        if emb_route is not None:
            canonical = emb_route.canonical_model_id or (
                emb_route.adapters[0][0].config.id if emb_route.adapters else model_id
            )
            aliases = tuple(
                sorted(
                    k
                    for k, r in list(shared_router.embedding_routes.items())
                    if k != canonical
                    and (r is emb_route or (r.canonical_model_id or k) == canonical)
                )
            )
            emb_adapters = getattr(self.services, "embedding_adapters", None) or {}
            self._seed_one_embedding_model(
                canonical,
                emb_route,
                aliases,
                shared_router=shared_router,
                emb_adapters=emb_adapters,
                boot_stamp=boot_stamp,
                baseline_adapters=baseline_adapters,
            )
            if baseline_adapters:
                self.live_table.register_baseline_adapters(baseline_adapters)

    def canonical_model_id(self, model_id: str) -> str:
        """Resolve *model_id* through catalog aliases and ``LiveRoutingTable``."""
        self._ensure_catalog_seed(model_id)
        if model_id in self._alias_to_catalog:
            return self._alias_to_catalog[model_id]
        return self.live_table.canonical_model_id(model_id)

    async def read_snapshot(
        self,
        model_id: str,
        *,
        config_store: Any | None = None,
        op_store: Any | None = None,
    ) -> RoutingModelSnapshot:
        """Read a detached ``RoutingModelSnapshot`` (using ``REPEATABLE READ`` when DB-backed)."""
        canonical_id = self.canonical_model_id(model_id)
        store = config_store if config_store is not None else app_config.attached_store()
        operational = (
            op_store if op_store is not None else getattr(self.services, "operational_store", None)
        )
        if operational is None:
            raise RoutingUnavailableError("Operational store is not configured")
        if store is not None and callable(getattr(store, "connection", None)):
            snap = await RoutingModelSnapshot.read(
                store,
                operational,
                canonical_id,
                cached_bound_db_keys=self.get_cached_bound_db_keys(),
            )
            if snap.bound_db_key_ids is not None:
                self.cache_bound_db_keys(
                    snap.stamp.epoch,
                    snap.stamp.provider_revision,
                    snap.bound_db_key_ids,
                )
            return snap
        return await RoutingModelSnapshot.from_op_store(
            operational,
            canonical_id,
            version=revisions.SourceVersion("in-memory", 0),
        )

    async def check_stamp_fresh(
        self,
        built_stamp: SnapshotStamp,
        model_id: str,
        *,
        config_store: Any | None = None,
        op_store: Any | None = None,
        expected_bound_db_key_ids: frozenset[str] | None = None,
    ) -> tuple[bool, bool]:
        """Return ``(is_fresh, epoch_changed)`` against PostgreSQL right before publishing."""
        operational = (
            op_store if op_store is not None else getattr(self.services, "operational_store", None)
        )
        if built_stamp.epoch == "in-memory":
            if (
                expected_bound_db_key_ids is not None
                and operational is not None
                and has_async_store_method(operational, "list_all_provider_route_configs")
                and has_async_store_method(operational, "list_all_provider_route_candidates")
            ):
                current_bound = frozenset(
                    await dynamic_keys._list_route_bound_db_key_ids(operational)
                )
                if current_bound != expected_bound_db_key_ids:
                    return False, False
            return True, False
        store = config_store if config_store is not None else app_config.attached_store()
        if store is None or not callable(getattr(store, "connection", None)):
            return True, False
        async with (
            store.connection() as conn,
            conn.transaction(isolation="repeatable_read", readonly=True),
        ):
            version, _ = await revisions.read_version(conn, "routing")
            if version is None:
                raise RoutingUnavailableError("Missing routing revision")
            scope_dict = await _read_scope(conn, model_id)
        observed = SnapshotStamp(
            epoch=version.epoch,
            model_revision=scope_dict.get(model_id, 0),
            provider_revision=scope_dict.get(PROVIDERS_SCOPE, 0),
            routewise_defaults_revision=scope_dict.get(ROUTEWISE_DEFAULTS_SCOPE, 0),
        )
        if not built_stamp.same_epoch(observed):
            return False, True
        if not built_stamp.matches_observed(observed):
            return False, False
        return True, False

    async def _serves_without_keys(self, op_store: Any, key_provider: str) -> bool:
        if provider_registry.get_provider_definition(key_provider) is None:
            return False
        if dynamic_keys.env_key_candidates(key_provider):
            return False
        try:
            definition = await op_store.get_provider_definition(key_provider)
            if (
                definition is None
                or definition.status != "active"
                or getattr(definition, "serves_without_key", None) is not True
            ):
                return False
            if await op_store.list_provider_keys(key_provider):
                return False
            disabled_env = await op_store.list_disabled_provider_env_key_hashes(key_provider)
        except Exception as exc:
            raise RoutingUnavailableError(
                f"Failed to load provider keys for {key_provider}: {exc}"
            ) from exc
        return not disabled_env

    async def _load_unsynced_provider(self, op_store: Any, provider: str) -> None:
        if (
            op_store is None
            or not provider
            or provider_registry.get_provider_definition(provider) is not None
            or provider in PROVIDER_TARGETS
            or provider in dynamic_keys.get_known_providers()
            or OPENROUTER_PROVIDER_RE.fullmatch(provider) is None
        ):
            return
        try:
            row = await op_store.get_provider_definition(provider)
        except Exception as exc:
            raise RoutingUnavailableError(
                f"Failed to load the definition of provider {provider}: {exc}"
            ) from exc
        if row is None or getattr(row, "status", "active") != "active":
            return
        specs = configured_provider_specs()
        if provider in config_managed_provider_names(
            specs
        ) and provider not in config_route_provider_labels(specs):
            return
        provider_registry.register_provider_definition(row)

    async def resolve_route_credentials(
        self,
        op_store: Any,
        *,
        key_provider: str,
        api_key_id: str | None,
        restoring: bool = True,
        nimbus_keyless: bool = False,
        bound_db_key_ids: frozenset[str] | set[str] | None = None,
    ) -> _ResolvedCredentials:
        """Resolve credential material privately without mutating live pools pre-publish."""
        if nimbus_keyless and api_key_id is None:
            return _ResolvedCredentials(
                api_key=None,
                api_keys=None,
                active_keys_for_fp=None,
                serves_without_key=False,
                key_provider=key_provider,
            )

        env_min_roles: dict[str, str] | None = None
        db_min_roles: dict[str, str] | None = None
        if has_async_store_method(op_store, "list_provider_env_key_min_roles"):
            try:
                env_min_roles = dict(await op_store.list_provider_env_key_min_roles(key_provider))
            except Exception as exc:
                raise RoutingUnavailableError(
                    f"Failed to read env key tier reservations for {key_provider}: {exc}"
                ) from exc
        if has_async_store_method(op_store, "list_provider_key_min_roles"):
            try:
                db_min_roles = dict(await op_store.list_provider_key_min_roles(key_provider))
            except Exception as exc:
                raise RoutingUnavailableError(
                    f"Failed to read DB key tier reservations for {key_provider}: {exc}"
                ) from exc

        has_disabled_env_api = has_async_store_method(
            op_store, "list_disabled_provider_env_key_hashes"
        )
        try:
            disabled_hashes = (
                set(await op_store.list_disabled_provider_env_key_hashes(key_provider))
                if has_disabled_env_api
                else set()
            )
            active_db_list = list(await op_store.list_provider_keys_full(key_provider))
            if bound_db_key_ids is not None:
                bound_ids = set(bound_db_key_ids)
            elif has_async_store_method(
                op_store, "list_all_provider_route_configs"
            ) and has_async_store_method(op_store, "list_all_provider_route_candidates"):
                bound_ids = set(await dynamic_keys._list_route_bound_db_key_ids(op_store))
            else:
                bound_ids = set()
            try:
                shared_db_list = list(
                    await op_store.list_provider_keys_full(key_provider, exclude_ids=bound_ids)
                )
            except TypeError:
                if bound_ids and api_key_id is None:
                    raise
                shared_db_list = list(active_db_list)
        except Exception as exc:
            raise RoutingUnavailableError(
                f"Failed to load provider keys for {key_provider}: {exc}"
            ) from exc

        active_db_set = frozenset(active_db_list)
        shared_db_set = frozenset(shared_db_list)
        authoritative_disabled_hashes = frozenset(disabled_hashes) if has_disabled_env_api else None
        configured_provider_env = tuple(
            _unique_strings(
                [
                    k
                    for k in dynamic_keys.configured_env_keys_for_provider(key_provider)
                    if k.strip()
                ]
            )
        )
        all_env_candidates = _unique_strings(
            [k for k in dynamic_keys.env_key_candidates(key_provider) if k.strip()]
        )
        active_env: list[str] = []
        for raw in all_env_candidates:
            h = dynamic_keys.env_key_hash(raw)
            if h in disabled_hashes or (
                not has_disabled_env_api and dynamic_keys.is_env_key_disabled(key_provider, h)
            ):
                continue
            active_env.append(raw)

        if api_key_id is None:
            staged_db_keys = tuple(shared_db_list)
            combined = _unique_strings([k for k in [*active_env, *shared_db_list] if k.strip()])
            if not combined:
                if await self._serves_without_keys(op_store, key_provider):
                    return _ResolvedCredentials(
                        api_key=None,
                        api_keys=None,
                        active_keys_for_fp=None,
                        serves_without_key=True,
                        key_provider=key_provider,
                        db_keys_to_mark=staged_db_keys,
                        owned_env_keys=configured_provider_env,
                        active_db_keys=active_db_set,
                        shared_db_keys=shared_db_set,
                        disabled_env_hashes=authoritative_disabled_hashes,
                        provider_serves_without_key=True,
                        staged_env_tiers=env_min_roles,
                        staged_db_tiers=db_min_roles,
                    )
                if restoring:
                    return _ResolvedCredentials(
                        api_key=None,
                        api_keys=[],
                        active_keys_for_fp=[],
                        key_provider=key_provider,
                        db_keys_to_mark=staged_db_keys,
                        owned_env_keys=configured_provider_env,
                        active_db_keys=active_db_set,
                        shared_db_keys=shared_db_set,
                        disabled_env_hashes=authoritative_disabled_hashes,
                        provider_serves_without_key=False,
                        staged_env_tiers=env_min_roles,
                        staged_db_tiers=db_min_roles,
                    )
                raise RoutingBadRequestError(
                    f"No API keys configured for provider {key_provider!r}"
                )
            return _ResolvedCredentials(
                api_key=None,
                api_keys=combined,
                active_keys_for_fp=combined,
                key_provider=key_provider,
                db_keys_to_mark=staged_db_keys,
                owned_env_keys=configured_provider_env,
                active_db_keys=active_db_set,
                shared_db_keys=shared_db_set,
                disabled_env_hashes=authoritative_disabled_hashes,
                staged_env_tiers=env_min_roles,
                staged_db_tiers=db_min_roles,
            )

        if api_key_id.startswith("env:"):
            for raw in active_env:
                if dynamic_keys.env_key_id(raw) == api_key_id:
                    return _ResolvedCredentials(
                        api_key=None,
                        api_keys=[raw],
                        active_keys_for_fp=[raw],
                        key_provider=key_provider,
                        owned_env_keys=(raw,),
                        active_db_keys=active_db_set,
                        shared_db_keys=shared_db_set,
                        disabled_env_hashes=authoritative_disabled_hashes,
                        staged_env_tiers=env_min_roles,
                        staged_db_tiers=db_min_roles,
                    )
            if restoring:
                for raw in all_env_candidates:
                    if dynamic_keys.env_key_id(raw) == api_key_id:
                        return _ResolvedCredentials(
                            api_key=None,
                            api_keys=[raw],
                            active_keys_for_fp=[],
                            withhold_inactive_from=frozenset(active_env),
                            key_provider=key_provider,
                            owned_env_keys=(raw,),
                            active_db_keys=active_db_set,
                            shared_db_keys=shared_db_set,
                            disabled_env_hashes=authoritative_disabled_hashes,
                            staged_env_tiers=env_min_roles,
                            staged_db_tiers=db_min_roles,
                        )
            raise RoutingValidationError("Env provider key not found")

        row = await op_store.get_provider_key_full(api_key_id)
        if row is None:
            raise RoutingValidationError("Provider key not found")
        row_provider, raw_key = row
        if row_provider != key_provider:
            raise RoutingBadRequestError(
                f"Provider key belongs to {row_provider!r}, expected {key_provider!r}"
            )
        if raw_key not in active_db_set:
            if not restoring:
                raise RoutingConflictError("Provider key is disabled")
            return _ResolvedCredentials(
                api_key=None,
                api_keys=[raw_key],
                active_keys_for_fp=[],
                withhold_inactive_from=set(active_db_set),
                key_provider=key_provider,
                db_keys_to_mark=(raw_key,),
                bound_db_keys=(raw_key,),
                active_db_keys=active_db_set,
                shared_db_keys=shared_db_set,
                disabled_env_hashes=authoritative_disabled_hashes,
                staged_env_tiers=env_min_roles,
                staged_db_tiers=db_min_roles,
            )
        return _ResolvedCredentials(
            api_key=None,
            api_keys=[raw_key],
            active_keys_for_fp=[raw_key],
            key_provider=key_provider,
            db_keys_to_mark=(raw_key,),
            bound_db_keys=(raw_key,),
            active_db_keys=active_db_set,
            shared_db_keys=shared_db_set,
            disabled_env_hashes=authoritative_disabled_hashes,
            staged_env_tiers=env_min_roles,
            staged_db_tiers=db_min_roles,
        )

    async def _stage_provider_credential_state(
        self,
        op_store: Any,
        *,
        key_provider: str,
        bound_db_key_ids: frozenset[str] | None,
    ) -> _ResolvedCredentials | None:
        """Stage authoritative DB credential revocations/restorations for catalog endpoints."""
        if (
            op_store is None
            or not key_provider
            or not has_async_store_method(op_store, "list_provider_keys_full")
            or not has_async_store_method(op_store, "list_disabled_provider_env_key_hashes")
        ):
            return None
        env_min_roles: dict[str, str] | None = None
        db_min_roles: dict[str, str] | None = None
        if has_async_store_method(op_store, "list_provider_env_key_min_roles"):
            env_min_roles = dict(await op_store.list_provider_env_key_min_roles(key_provider))
        if has_async_store_method(op_store, "list_provider_key_min_roles"):
            db_min_roles = dict(await op_store.list_provider_key_min_roles(key_provider))
        disabled_hashes = frozenset(
            await op_store.list_disabled_provider_env_key_hashes(key_provider)
        )
        active_db_list = list(await op_store.list_provider_keys_full(key_provider))
        if bound_db_key_ids is not None:
            bound_ids = set(bound_db_key_ids)
        elif has_async_store_method(
            op_store, "list_all_provider_route_configs"
        ) and has_async_store_method(op_store, "list_all_provider_route_candidates"):
            bound_ids = set(await dynamic_keys._list_route_bound_db_key_ids(op_store))
        else:
            bound_ids = set()
        try:
            shared_db_list = list(
                await op_store.list_provider_keys_full(key_provider, exclude_ids=bound_ids)
            )
        except TypeError:
            shared_db_list = list(active_db_list)
        configured_provider_env = tuple(
            _unique_strings(
                [
                    k
                    for k in dynamic_keys.configured_env_keys_for_provider(key_provider)
                    if k.strip()
                ]
            )
        )
        return _ResolvedCredentials(
            api_key=None,
            api_keys=None,
            active_keys_for_fp=None,
            key_provider=key_provider,
            db_keys_to_mark=tuple(shared_db_list),
            owned_env_keys=configured_provider_env,
            active_db_keys=frozenset(active_db_list),
            shared_db_keys=frozenset(shared_db_list),
            disabled_env_hashes=disabled_hashes,
            staged_env_tiers=env_min_roles,
            staged_db_tiers=db_min_roles,
        )

    def _existing_adapters_by_route_and_fp(
        self,
        canonical_id: str,
    ) -> tuple[dict[str, tuple[Any, float, str]], dict[str, Any]]:
        live_by_route: dict[str, tuple[Any, float, str]] = {}
        by_fp: dict[str, Any] = {}
        current_bundle = self.live_table.resolve(canonical_id)
        if current_bundle is not None:
            for ep in current_bundle.endpoints:
                live_by_route[ep.spec.route_id] = (
                    ep.adapter,
                    ep.spec.weight,
                    ep.spec.endpoint_id,
                )
                if ep.fingerprint:
                    by_fp[ep.fingerprint] = ep.adapter
        else:
            shared_router = getattr(self.services, "router", None)
            route = (
                shared_router.routes.get(canonical_id)
                if isinstance(shared_router, FixedRouter)
                else None
            )
            if route is not None:
                for adapter, w, ep_id in route.raw_adapters or [
                    (a, wt, endpoint_id_for_adapter(a)) for a, wt in route.adapters
                ]:
                    rid = route_id_for_adapter(adapter) or ep_id
                    live_by_route[rid] = (adapter, float(w), ep_id)
                    meta = getattr(adapter.config, "route_metadata", None) or {}
                    fp = meta.get("adapter_fingerprint")
                    if isinstance(fp, str) and fp:
                        by_fp[fp] = adapter
        return live_by_route, by_fp

    async def compile_validation_table(
        self,
        snapshot: RoutingModelSnapshot,
        *,
        op_store: Any | None = None,
        strict: bool = True,
        openrouter_payload_fetcher: Any | None = None,
    ) -> tuple[FixedRouter | None, list[tuple[Any, str]]]:
        """Compile an isolated cloud validation route table without mutating live state.

        Caller is responsible for discarding the returned ``created_adapters`` via
        :meth:`_discard_unused_adapters` after validation finishes.
        """
        operational = (
            op_store if op_store is not None else getattr(self.services, "operational_store", None)
        )
        self._ensure_catalog_seed(snapshot.model_id)
        stripped_settings = {
            k: v for k, v in snapshot.settings.items() if k != nimbus_routes.SETTING_KEY
        }
        cloud_snapshot = replace(snapshot, settings=stripped_settings)
        (
            bundle,
            unresolved,
            newly_created,
            _staged_creds,
            _empty_pools,
        ) = await self._compile_candidate_bundle_with_creds(
            cloud_snapshot,
            op_store=operational,
            strict=strict,
            validate_calibration=False,
            openrouter_payload_fetcher=openrouter_payload_fetcher,
        )
        if unresolved and strict:
            self._discard_unused_adapters(newly_created)
            raise RoutesNotResolvedError(snapshot.model_id, unresolved)
        if bundle is None:
            return None, newly_created
        table = FixedRouter(
            health_registry=getattr(
                getattr(self.services, "router", None), "endpoint_health_registry", None
            ),
            weight_override_resolver=snapshot.weights,
            route_state_resolver=snapshot.states,
            disabled_provider_resolver=snapshot.providers,
        )
        if bundle.model_type == "embedding":
            table.embedding_routes[bundle.model_id] = bundle.route
        else:
            table.routes[bundle.model_id] = bundle.route
            for alias in bundle.aliases:
                table.routes[alias] = bundle.route
        return table, newly_created

    async def compile_candidate_bundle(
        self,
        snapshot: RoutingModelSnapshot,
        *,
        op_store: Any,
        strict: bool = False,
        validate_calibration: bool = True,
        openrouter_payload_fetcher: Any | None = None,
    ) -> tuple[PublishedModelBundle | None, list[tuple[str, Any]], list[tuple[Any, str]]]:
        """Compile a complete ``PublishedModelBundle`` offline without mutating live state."""
        (
            bundle,
            unresolved,
            created,
            _staged_creds,
            _empty_pool_on_commit,
        ) = await self._compile_candidate_bundle_with_creds(
            snapshot,
            op_store=op_store,
            strict=strict,
            validate_calibration=validate_calibration,
            openrouter_payload_fetcher=openrouter_payload_fetcher,
        )
        return bundle, unresolved, created

    async def _compile_candidate_bundle_with_creds(
        self,
        snapshot: RoutingModelSnapshot,
        *,
        op_store: Any,
        strict: bool = False,
        required_route_ids: Sequence[str] = (),
        validate_calibration: bool = True,
        openrouter_payload_fetcher: Any | None = None,
    ) -> tuple[
        PublishedModelBundle | None,
        list[tuple[str, Any]],
        list[tuple[Any, str]],
        list[_ResolvedCredentials],
        list[Any],
    ]:
        """Compile a candidate bundle and return privately staged credentials alongside it."""
        model_id = snapshot.model_id
        seed = self._catalog_seeds.get(model_id)
        is_runtime = seed is None
        registry = getattr(self.services, "model_router_registry", None)

        nimbus_models = nimbus_routes.decode(snapshot.settings.get(nimbus_routes.SETTING_KEY))
        nimbus_entry = nimbus_models.get(model_id)
        active_nimbus = nimbus_entry if nimbus_entry and nimbus_entry.get("active") else None
        stored_strategy = snapshot.settings.get(model_strategy_setting_key(model_id))
        stored_role = snapshot.settings.get(model_required_role_setting_key(model_id))

        if is_runtime:
            committed = bool(snapshot.candidates) and stored_role in VALID_ROLES
            if (
                registry is not None
                and stored_strategy not in MODEL_ROUTER_STRATEGIES
                and not active_nimbus
            ):
                committed = False
            if not committed:
                return None, [], [], [], []
            model_type: Literal["chat", "completion", "embedding"] = "chat"
            required_role = str(stored_role)
            aliases: tuple[str, ...] = ()
            configured_strategy = stored_strategy or "fixed"
        else:
            assert seed is not None
            model_type = seed.model_type
            required_role = seed.required_role
            aliases = seed.aliases
            configured_strategy = seed.configured_strategy

        offload_policy = snapshot.resolve_offload_policy()
        if active_nimbus is not None:
            effective_strategy = "nimbus"
        else:
            has_strategy_override = stored_strategy in MODEL_ROUTER_STRATEGIES
            target_strat = stored_strategy if has_strategy_override else configured_strategy
            if (
                target_strat == "routewise"
                and offload_policy is not None
                and has_strategy_override
                and (is_runtime or configured_strategy != "routewise")
            ):
                raise RoutingConflictError(
                    f"Model {model_id!r} cannot switch to routewise while an offload route is set"
                )
            effective_strategy = target_strat

        validate_model_type_for_strategy(model_type, effective_strategy)

        configured_rw_params: dict[str, Any] = {}
        if registry is not None and model_type != "embedding":
            with contextlib.suppress(KeyError, ValueError, TypeError):
                get_cat_rw = getattr(registry, "get_catalog_routewise_params", None)
                if callable(get_cat_rw):
                    raw_rw = get_cat_rw(model_id)
                    if isinstance(raw_rw, Mapping):
                        configured_rw_params = dict(raw_rw)
                else:
                    get_cfg_rw = getattr(registry, "get_configured_routewise_params", None)
                    if callable(get_cfg_rw):
                        raw_rw = get_cfg_rw(model_id)
                        if isinstance(raw_rw, Mapping):
                            configured_rw_params = dict(raw_rw)

        router_nimbus_params: dict[str, Any] | None = None
        registry_nimbus_params: dict[str, Any] | None = None
        remote_routewise = False
        if effective_strategy == "nimbus":
            if active_nimbus is not None:
                remote_routewise = active_nimbus["remote_strategy"] == "routewise"
                router_rw_block: dict[str, Any] | None = None
                if remote_routewise:
                    router_rw_block = {
                        **configured_rw_params,
                        **snapshot.resolve_routewise_overrides(configured_rw_params),
                    }
                router_nimbus_params = {
                    "cloud_ttft": active_nimbus["cloud_ttft"],
                    "cloud_max_input_tokens": active_nimbus["cloud_max_input_tokens"],
                    "routewise": router_rw_block,
                }
                registry_nimbus_params = {
                    "cloud_ttft": active_nimbus["cloud_ttft"],
                    "cloud_max_input_tokens": active_nimbus["cloud_max_input_tokens"],
                    "routewise": dict(configured_rw_params) if remote_routewise else None,
                }
            elif registry is not None:
                get_cat_np = getattr(registry, "get_catalog_nimbus_params", None)
                catalog_np = (get_cat_np(model_id) if callable(get_cat_np) else None) or {}
                if isinstance(catalog_np, Mapping):
                    remote_routewise = catalog_np.get("routewise") is not None
                    if remote_routewise:
                        router_rw_block = {
                            **configured_rw_params,
                            **snapshot.resolve_routewise_overrides(configured_rw_params),
                        }
                        router_nimbus_params = {**catalog_np, "routewise": router_rw_block}
                    else:
                        router_nimbus_params = dict(catalog_np)
                    registry_nimbus_params = dict(catalog_np)

        cap_overrides = _capability_overrides_map(snapshot.capabilities)
        live_by_route, existing_by_fp = self._existing_adapters_by_route_and_fp(model_id)
        newly_created: list[tuple[Any, str]] = []
        try:
            return await self._compile_candidate_bundle_inner(
                snapshot,
                op_store=op_store,
                strict=strict,
                required_route_ids=required_route_ids,
                validate_calibration=validate_calibration,
                openrouter_payload_fetcher=openrouter_payload_fetcher,
                model_id=model_id,
                seed=seed,
                is_runtime=is_runtime,
                active_nimbus=active_nimbus,
                model_type=model_type,
                required_role=required_role,
                aliases=aliases,
                effective_strategy=effective_strategy,
                offload_policy=offload_policy,
                configured_rw_params=configured_rw_params,
                router_nimbus_params=router_nimbus_params,
                registry_nimbus_params=registry_nimbus_params,
                remote_routewise=remote_routewise,
                cap_overrides=cap_overrides,
                live_by_route=live_by_route,
                existing_by_fp=existing_by_fp,
                newly_created=newly_created,
            )
        except BaseException:
            self._discard_unused_adapters(newly_created)
            raise

    async def _compile_candidate_bundle_inner(
        self,
        snapshot: RoutingModelSnapshot,
        *,
        op_store: Any,
        strict: bool,
        required_route_ids: Sequence[str] = (),
        validate_calibration: bool,
        openrouter_payload_fetcher: Any | None,
        model_id: str,
        seed: CatalogModelSeed | None,
        is_runtime: bool,
        active_nimbus: Mapping[str, Any] | None,
        model_type: Literal["chat", "completion", "embedding"],
        required_role: str,
        aliases: tuple[str, ...],
        effective_strategy: str,
        offload_policy: OffloadPolicy | None,
        configured_rw_params: dict[str, Any],
        router_nimbus_params: dict[str, Any] | None,
        registry_nimbus_params: dict[str, Any] | None,
        remote_routewise: bool,
        cap_overrides: dict[str, dict[str, Any]],
        live_by_route: dict[str, tuple[Any, float, str]],
        existing_by_fp: dict[str, Any],
        newly_created: list[tuple[Any, str]],
    ) -> tuple[
        PublishedModelBundle | None,
        list[tuple[str, Any]],
        list[tuple[Any, str]],
        list[_ResolvedCredentials],
        list[Any],
    ]:
        required_set = frozenset(required_route_ids)
        unresolved: list[tuple[str, Any]] = []
        staged_creds: list[_ResolvedCredentials] = []
        empty_pool_on_commit: list[Any] = []

        config_compiled: dict[str, CompiledEndpoint] = {}
        config_order: list[str] = []
        pending_configs: list[tuple[_CatalogRouteSeed, Mapping[str, Any]]] = []

        if not is_runtime and seed is not None:
            nimbus_doc = None
            for r_seed in seed.routes:
                st = snapshot.route_states.get((model_id, r_seed.route_id))
                if st is not None and st.removed:
                    continue
                config_order.append(r_seed.route_id)
                override_row = snapshot.configs.get(r_seed.route_id)
                cap_ov = cap_overrides.get(r_seed.route_id)
                is_disabled = bool(st is not None and st.disabled)
                if override_row is None and cap_ov is None:
                    seed_meta = getattr(r_seed.adapter.config, "route_metadata", None)
                    if isinstance(seed_meta, dict) and "capability_baseline" in seed_meta:
                        restored_meta = dict(seed_meta)
                        base_caps = restored_meta.pop("capability_baseline")
                        base_lim_decl = bool(
                            restored_meta.pop("capability_baseline_token_limits_declared", False)
                        )
                        if isinstance(base_caps, Mapping):
                            r_seed.adapter.config.context_length = int(base_caps["context_length"])
                            r_seed.adapter.config.max_output_length = int(
                                base_caps["max_output_length"]
                            )
                            r_seed.adapter.config.token_limits_declared = base_lim_decl
                            r_seed.adapter.config.input_modalities = list(
                                base_caps["input_modalities"]
                            )
                            r_seed.adapter.config.supports_tools = bool(base_caps["supports_tools"])
                            forwards = getattr(r_seed.adapter, "forwards_reasoning_effort", False)
                            r_seed.adapter.config.reasoning_effort_map = (
                                dict(base_caps.get("reasoning_effort_map") or {})
                                if forwards
                                else {}
                            )
                            r_seed.adapter.config.route_metadata = restored_meta
                    validate_route_for_strategy(
                        r_seed.adapter,
                        effective_strategy,
                        nimbus_routewise=remote_routewise,
                        expected_model_type=model_type,
                    )
                    ep_spec = _spec_from_existing_adapter(
                        model_id=model_id,
                        model_type=model_type,
                        route_id=r_seed.route_id,
                        endpoint_id=r_seed.endpoint_id,
                        weight=r_seed.yaml_weight,
                        adapter=r_seed.adapter,
                        origin="catalog",
                        disabled=is_disabled,
                    )
                    config_compiled[r_seed.route_id] = CompiledEndpoint(
                        spec=ep_spec,
                        fingerprint=ep_spec.adapter_fingerprint(),
                        adapter=r_seed.adapter,
                        reused=True,
                    )
                elif override_row is None and cap_ov is not None:
                    base_cfg = r_seed.adapter.config
                    base_meta = getattr(base_cfg, "route_metadata", None) or {}
                    upstream_prov = str(base_meta.get("upstream_provider") or base_cfg.provider)
                    key_prov = str(base_meta.get("key_provider") or upstream_prov)
                    pool = getattr(r_seed.adapter, "_key_pool", None)
                    api_key = None if pool is not None else getattr(base_cfg, "api_key", None)
                    api_keys = (
                        pool.snapshot_keys()
                        if pool is not None
                        else (
                            list(base_cfg.api_keys)
                            if getattr(base_cfg, "api_keys", None) is not None
                            else None
                        )
                    )
                    ep_spec = _spec_from_existing_adapter(
                        model_id=model_id,
                        model_type=model_type,
                        route_id=r_seed.route_id,
                        endpoint_id=r_seed.endpoint_id,
                        weight=r_seed.yaml_weight,
                        adapter=r_seed.adapter,
                        origin="catalog",
                        disabled=is_disabled,
                        capability_override=cap_ov,
                    )
                    comp = compile_endpoint(
                        ep_spec,
                        strategy=effective_strategy,
                        remote_routewise=remote_routewise,
                        expected_model_type=model_type,
                        existing_by_fingerprint=existing_by_fp,
                        api_key=api_key,
                        api_keys=api_keys,
                        template_config=base_cfg,
                        adapter_factory=self._adapter_factory,
                    )
                    if not comp.reused:
                        newly_created.append((comp.adapter, key_prov))
                    config_compiled[r_seed.route_id] = comp
                else:
                    assert override_row is not None
                    instance_id = managed_id(
                        getattr(r_seed.adapter.config, "admission_lease_socket", None)
                    )
                    if instance_id:
                        try:
                            if nimbus_doc is None:
                                nimbus_doc = nimbus_instances.decode_document(
                                    snapshot.settings.get(nimbus_instances.SETTING_KEY)
                                )
                            nimbus_catalog.validate_target(
                                instance_id,
                                str(override_row["base_url"]),
                                nimbus_doc,
                            )
                        except ValueError as exc:
                            if strict or r_seed.route_id in required_set:
                                raise RoutingValidationError(str(exc)) from exc
                            logger.warning(
                                "Skipping invalid managed Nimbus target override for model=%s route=%s: %s",
                                model_id,
                                r_seed.route_id,
                                exc,
                            )
                            ep_spec = _spec_from_existing_adapter(
                                model_id=model_id,
                                model_type=model_type,
                                route_id=r_seed.route_id,
                                endpoint_id=r_seed.endpoint_id,
                                weight=r_seed.yaml_weight,
                                adapter=r_seed.adapter,
                                origin="catalog",
                                disabled=is_disabled,
                            )
                            config_compiled[r_seed.route_id] = CompiledEndpoint(
                                spec=ep_spec,
                                fingerprint=ep_spec.adapter_fingerprint(),
                                adapter=r_seed.adapter,
                                reused=True,
                            )
                            continue
                    pending_configs.append((r_seed, override_row))

        candidate_compiled: dict[str, CompiledEndpoint] = {}

        def occupied_ids(excluding_route_id: str | None = None) -> set[str]:
            taken: set[str] = set()
            for rid, comp in config_compiled.items():
                if rid != excluding_route_id:
                    taken.add(comp.spec.route_id)
                    taken.add(comp.spec.endpoint_id)
            for r_seed, _row in pending_configs:
                if r_seed.route_id != excluding_route_id:
                    taken.add(r_seed.route_id)
                    taken.add(r_seed.endpoint_id)
            for rid, comp in candidate_compiled.items():
                if rid != excluding_route_id:
                    taken.add(comp.spec.route_id)
                    taken.add(comp.spec.endpoint_id)
            return taken

        template_config = seed.routes[0].adapter.config if (seed and seed.routes) else None
        sorted_candidates = sorted(snapshot.candidates, key=candidate_restore_sort_key)

        for idx, row in enumerate(sorted_candidates):
            args = candidate_row_args(row)
            route_id = args["route_id"]
            st = snapshot.route_states.get((model_id, route_id))
            is_disabled = bool(st is not None and st.disabled)
            try:
                await self._load_unsynced_provider(op_store, args["upstream_provider"])
                target = target_for_provider(args["upstream_provider"])
                validate_create_route_type_for_provider(
                    args["route_type"], args["upstream_provider"]
                )
                validate_resource_route_target(args["route_type"], target)
                openrouter_sort = normalize_openrouter_sort(
                    primary_provider_for_target(target),
                    args["openrouter_sort"],
                )
                route_strict = strict or route_id in required_set
                cleaned_url = await _validate_url(args["base_url"], rebuilt=not route_strict)
                validate_base_url_for_target(target, cleaned_url)
                refuse_openrouter_pin_elsewhere(target, cleaned_url)

                cand_rid, cand_epid = _runtime_route_ids_for_target(
                    model_id=model_id,
                    target=target,
                    base_url=cleaned_url,
                    route_id=route_id,
                    endpoint_id=args["endpoint_id"],
                )
                taken = occupied_ids(excluding_route_id=cand_rid)
                if cand_rid in taken or cand_epid in taken:
                    raise RoutingConflictError(
                        f"another route of model {model_id!r} already uses {cand_epid!r}"
                    )

                pricing: dict[str, str] | None = None
                if is_runtime and (idx == 0 or template_config is None):
                    pricing = normalize_runtime_model_pricing(row.get("pricing"))
                elif row.get("pricing") is not None:
                    with contextlib.suppress(ValueError):
                        pricing = normalize_runtime_model_pricing(row.get("pricing"))

                route_strict = route_strict or cand_rid in required_set
                (
                    or_ep_pricing,
                    pinned_or_provider,
                    or_fetch_error,
                ) = await resolve_openrouter_endpoint_pricing_with_status(
                    provider_model_id=args["provider_model_id"].strip(),
                    target=target,
                    fetcher=openrouter_payload_fetcher,
                )
                if (
                    or_ep_pricing is None
                    and pinned_or_provider is not None
                    and or_fetch_error is not None
                ):
                    prior_or = live_by_route.get(cand_rid) or live_by_route.get(route_id)
                    or_ep_pricing = _preserved_openrouter_pricing_from_prior(
                        prior_or,
                        target=target,
                        cleaned_url=cleaned_url,
                        provider_model_id=args["provider_model_id"].strip(),
                        pinned_provider=pinned_or_provider,
                    )
                    retry_set = getattr(self.services, "routing_retry_models", None)
                    if isinstance(retry_set, set):
                        retry_set.add(model_id)
                ep_spec = EndpointSpec(
                    model_id=model_id,
                    route_id=cand_rid,
                    endpoint_id=cand_epid,
                    origin="runtime_candidate",
                    model_type=model_type,
                    route_type=args["route_type"],
                    upstream_provider=args["upstream_provider"],
                    route_provider=args["upstream_provider"],
                    adapter_kind=target.kind,
                    key_provider=target.key_provider,
                    base_url=cleaned_url,
                    provider_model_id=args["provider_model_id"].strip(),
                    api_key_id=args["api_key_id"],
                    openrouter_sort=openrouter_sort,
                    deployment_type=args["deployment_type"],
                    deployment_type_inferred=args["deployment_type_inferred"],
                    weight=validate_positive_weight(args["weight"]),
                    disabled=is_disabled,
                    quota_limit=args["quota_limit"],
                    concurrency_limit=args["concurrency_limit"],
                    capabilities=args["capabilities"],
                    capability_override=cap_overrides.get(cand_rid),
                    pricing=pricing,
                    openrouter_endpoint_pricing=or_ep_pricing,
                )
                try:
                    creds = await self.resolve_route_credentials(
                        op_store,
                        key_provider=target.key_provider,
                        api_key_id=args["api_key_id"],
                        restoring=not route_strict,
                        bound_db_key_ids=snapshot.bound_db_key_ids,
                    )
                except (RoutingValidationError, RoutingBadRequestError):
                    prior = live_by_route.get(cand_rid) if not route_strict else None
                    if prior is None or not _prior_matches_base_spec(prior[0], prior[2], ep_spec):
                        raise
                    validate_route_for_strategy(
                        prior[0],
                        effective_strategy,
                        nimbus_routewise=remote_routewise,
                        expected_model_type=model_type,
                    )
                    validate_hidden_reasoning(prior[0])
                    empty_pool_on_commit.append(prior[0])
                    comp = CompiledEndpoint(
                        spec=ep_spec,
                        fingerprint=ep_spec.adapter_fingerprint(),
                        adapter=prior[0],
                        reused=True,
                    )
                else:
                    staged_creds.append(creds)
                    comp = self._compile_with_credentials(
                        ep_spec,
                        creds=creds,
                        strategy=effective_strategy,
                        remote_routewise=remote_routewise,
                        expected_model_type=model_type,
                        existing_by_fp=existing_by_fp,
                        template_config=template_config,
                    )
                    if not comp.reused:
                        newly_created.append((comp.adapter, target.key_provider))
                if is_runtime and template_config is None:
                    template_config = comp.adapter.config
                candidate_compiled[cand_rid] = comp
            except BaseUrlNotResolvedError as exc:
                if strict or route_id in required_set:
                    raise
                unresolved.append((route_id, exc))
                prior = live_by_route.get(route_id)
                if prior is not None:
                    prior_adapter, prior_w, prior_epid = prior
                    if prior_epid not in occupied_ids(excluding_route_id=route_id):
                        ep_spec = _spec_from_existing_adapter(
                            model_id=model_id,
                            model_type=model_type,
                            route_id=route_id,
                            endpoint_id=prior_epid,
                            weight=prior_w,
                            adapter=prior_adapter,
                            origin="runtime_candidate",
                            disabled=is_disabled,
                        )
                        candidate_compiled[route_id] = CompiledEndpoint(
                            spec=ep_spec,
                            fingerprint=ep_spec.adapter_fingerprint(),
                            adapter=prior_adapter,
                            reused=True,
                        )
                continue
            except Exception as exc:
                if not _is_unbuildable_route_error(exc):
                    raise
                if route_id in required_set:
                    raise
                if strict:
                    raise StoredRouteUnbuildableError(route_id, exc) from exc
                logger.warning(
                    "Skipping unbuildable runtime candidate for model=%s route_id=%s: %s",
                    model_id,
                    route_id,
                    exc,
                )
                continue

        while pending_configs:
            r_seed, row = pending_configs.pop(0)
            route_id = r_seed.route_id
            st = snapshot.route_states.get((model_id, route_id))
            is_disabled = bool(st is not None and st.disabled)
            route_strict = strict or route_id in required_set
            try:
                upstream_provider = str(row["provider"])
                await self._load_unsynced_provider(op_store, upstream_provider)
                target = target_for_provider(upstream_provider)
                raw_url = str(row["base_url"])
                base_cfg = r_seed.adapter.config
                base_meta = getattr(base_cfg, "route_metadata", None) or {}
                base_upstream = str(base_meta.get("upstream_provider") or base_cfg.provider)
                canon_raw = canonical_base_url(raw_url)
                same_dest = (
                    canon_raw is not None
                    and canon_raw == canonical_base_url(getattr(base_cfg, "base_url", None))
                    and same_upstream_target(target, base_upstream)
                )
                if same_dest:
                    cleaned_url = raw_url.strip()
                    refuse_openrouter_pin_elsewhere(target, cleaned_url)
                else:
                    cleaned_url = await _validate_url(raw_url, rebuilt=not route_strict)
                    validate_base_url_for_target(target, cleaned_url)
                    refuse_openrouter_pin_elsewhere(target, cleaned_url)

                openrouter_sort = normalize_openrouter_sort(
                    primary_provider_for_target(target),
                    row.get("openrouter_sort"),
                )
                route_type = adapter_route_type(r_seed.adapter)
                validate_resource_route_target(route_type, target)
                base_route_provider = str(base_meta.get("route_provider") or base_upstream)
                row_quota_limit = row.get("quota_limit")
                if row_quota_limit is not None and base_route_provider == upstream_provider:
                    if route_strict:
                        raise RoutingValidationError(
                            "quota_limit is only supported when using an override provider"
                        )
                    # Rows saved by an earlier release hold one; the catalog owns it here.
                    row_quota_limit = None
                quota_limit = (
                    row_quota_limit
                    if row_quota_limit is not None
                    else (getattr(base_cfg, "quota", None) or {}).get("limit")
                )
                conc_limit = (
                    row.get("concurrency_limit")
                    if row.get("concurrency_limit") is not None
                    else (getattr(base_cfg, "concurrency", None) or {}).get("limit")
                )
                validate_route_limits(route_type, quota_limit, conc_limit)

                explicit_ep_id = (base_meta or {}).get("explicit_endpoint_id")
                new_ep_id = (
                    str(explicit_ep_id)
                    if explicit_ep_id
                    else (
                        r_seed.endpoint_id
                        if same_dest
                        else _make_provider_id(model_id, target.kind, cleaned_url)
                    )
                )
                if new_ep_id in occupied_ids(excluding_route_id=route_id):
                    raise RoutingConflictError(
                        f"another route of model {model_id!r} already uses endpoint id {new_ep_id!r}"
                    )

                override_pm_id = str(
                    row.get("provider_model_id")
                    or getattr(base_cfg, "provider_model_id", None)
                    or model_id
                ).strip()
                (
                    or_ep_pricing,
                    pinned_or_provider,
                    or_fetch_error,
                ) = await resolve_openrouter_endpoint_pricing_with_status(
                    provider_model_id=override_pm_id,
                    target=target,
                    fetcher=openrouter_payload_fetcher,
                )
                if (
                    or_ep_pricing is None
                    and pinned_or_provider is not None
                    and or_fetch_error is not None
                ):
                    or_ep_pricing = _preserved_openrouter_pricing_from_prior(
                        live_by_route.get(route_id),
                        target=target,
                        cleaned_url=cleaned_url,
                        provider_model_id=override_pm_id,
                        pinned_provider=pinned_or_provider,
                    )
                    retry_set = getattr(self.services, "routing_retry_models", None)
                    if isinstance(retry_set, set):
                        retry_set.add(model_id)
                resolved_dep, resolved_inf = resolve_deployment_classification(
                    row.get("deployment_type")
                    or (getattr(base_cfg, "deployment_type", None) if same_dest else None),
                    cleaned_url,
                    inferred=bool(row.get("deployment_type_inferred", False)),
                )
                override_adapter_kind = (
                    str(r_seed.adapter.registered_kind)
                    if same_upstream_target(target, base_upstream)
                    and getattr(r_seed.adapter, "registered_kind", None)
                    else target.kind
                )
                ep_spec = EndpointSpec(
                    model_id=model_id,
                    route_id=route_id,
                    endpoint_id=new_ep_id,
                    origin="catalog_override",
                    model_type=model_type,
                    route_type=route_type,
                    upstream_provider=upstream_provider,
                    route_provider=base_route_provider,
                    adapter_kind=override_adapter_kind,
                    key_provider=target.key_provider,
                    base_url=cleaned_url,
                    provider_model_id=override_pm_id,
                    api_key_id=row.get("api_key_id"),
                    openrouter_sort=openrouter_sort,
                    deployment_type=resolved_dep,
                    deployment_type_inferred=resolved_inf,
                    weight=r_seed.yaml_weight,
                    disabled=is_disabled,
                    quota_limit=quota_limit if route_type == "quota" else None,
                    concurrency_limit=conc_limit if route_type == "concurrency" else None,
                    admission=getattr(base_cfg, "admission", None),
                    admission_lease_socket=getattr(base_cfg, "admission_lease_socket", None),
                    admission_json_formats=bool(getattr(base_cfg, "admission_json_formats", False)),
                    capability_override=cap_overrides.get(route_id),
                    openrouter_endpoint_pricing=or_ep_pricing,
                    routewise_pool=getattr(base_cfg, "routewise_pool", None),
                    quota_pool=getattr(base_cfg, "quota_pool", None),
                    concurrency_pool=getattr(base_cfg, "concurrency_pool", None),
                    quota_source=getattr(base_cfg, "quota_source", None),
                    quota_config=getattr(base_cfg, "quota", None),
                    concurrency_config=getattr(base_cfg, "concurrency", None),
                    extra_route_metadata=preserved_catalog_route_metadata(base_cfg),
                )
                try:
                    creds = await self.resolve_route_credentials(
                        op_store,
                        key_provider=target.key_provider,
                        api_key_id=row.get("api_key_id"),
                        restoring=not route_strict,
                        bound_db_key_ids=snapshot.bound_db_key_ids,
                    )
                except (RoutingValidationError, RoutingBadRequestError):
                    prior = live_by_route.get(route_id) if not route_strict else None
                    if (
                        prior is None
                        or prior[0] is r_seed.adapter
                        or not _prior_matches_base_spec(prior[0], prior[2], ep_spec)
                    ):
                        raise
                    validate_route_for_strategy(
                        prior[0],
                        effective_strategy,
                        nimbus_routewise=remote_routewise,
                        expected_model_type=model_type,
                    )
                    validate_hidden_reasoning(prior[0])
                    empty_pool_on_commit.append(prior[0])
                    comp = CompiledEndpoint(
                        spec=ep_spec,
                        fingerprint=ep_spec.adapter_fingerprint(),
                        adapter=prior[0],
                        reused=True,
                    )
                else:
                    staged_creds.append(creds)
                    comp = self._compile_with_credentials(
                        ep_spec,
                        creds=creds,
                        strategy=effective_strategy,
                        remote_routewise=remote_routewise,
                        expected_model_type=model_type,
                        existing_by_fp=existing_by_fp,
                        template_config=base_cfg,
                    )
                    if not comp.reused:
                        newly_created.append((comp.adapter, target.key_provider))
                config_compiled[route_id] = comp
            except BaseUrlNotResolvedError as exc:
                if strict or route_id in required_set:
                    raise
                unresolved.append((route_id, exc))
                prior = live_by_route.get(route_id)
                if prior is not None and prior[2] not in occupied_ids(excluding_route_id=route_id):
                    pa, pw, pep = prior
                    ep_spec = _spec_from_existing_adapter(
                        model_id=model_id,
                        model_type=model_type,
                        route_id=route_id,
                        endpoint_id=pep,
                        weight=pw,
                        adapter=pa,
                        origin="catalog_override",
                        disabled=is_disabled,
                    )
                    config_compiled[route_id] = CompiledEndpoint(
                        spec=ep_spec,
                        fingerprint=ep_spec.adapter_fingerprint(),
                        adapter=pa,
                        reused=True,
                    )
                else:
                    ep_spec = _spec_from_existing_adapter(
                        model_id=model_id,
                        model_type=model_type,
                        route_id=route_id,
                        endpoint_id=r_seed.endpoint_id,
                        weight=r_seed.yaml_weight,
                        adapter=r_seed.adapter,
                        origin="catalog",
                        disabled=is_disabled,
                    )
                    config_compiled[route_id] = CompiledEndpoint(
                        spec=ep_spec,
                        fingerprint=ep_spec.adapter_fingerprint(),
                        adapter=r_seed.adapter,
                        reused=True,
                    )
            except Exception as exc:
                if not _is_unbuildable_route_error(exc):
                    raise
                if route_id in required_set:
                    raise
                if strict:
                    raise StoredRouteUnbuildableError(route_id, exc) from exc
                logger.warning(
                    "Skipping invalid route override for model=%s route_id=%s; keeping baseline: %s",
                    model_id,
                    route_id,
                    exc,
                )
                ep_spec = _spec_from_existing_adapter(
                    model_id=model_id,
                    model_type=model_type,
                    route_id=route_id,
                    endpoint_id=r_seed.endpoint_id,
                    weight=r_seed.yaml_weight,
                    adapter=r_seed.adapter,
                    origin="catalog",
                    disabled=is_disabled,
                )
                config_compiled[route_id] = CompiledEndpoint(
                    spec=ep_spec,
                    fingerprint=ep_spec.adapter_fingerprint(),
                    adapter=r_seed.adapter,
                    reused=True,
                )

        ordered_endpoints: list[CompiledEndpoint] = [
            config_compiled[rid] for rid in config_order if rid in config_compiled
        ]
        seen_cands: set[str] = set()
        for live_rid in live_by_route:
            if live_rid in candidate_compiled:
                ordered_endpoints.append(candidate_compiled[live_rid])
                seen_cands.add(live_rid)
        for row in sorted_candidates:
            rid = str(row["route_id"])
            if rid in candidate_compiled and rid not in seen_cands:
                ordered_endpoints.append(candidate_compiled[rid])
                seen_cands.add(rid)

        if is_runtime and not ordered_endpoints:
            if required_set:
                missing_rid = sorted(required_set)[0]
                raise RoutingUnavailableError(
                    f"Provider route {missing_rid!r} could not be published"
                )
            return None, unresolved, newly_created, staged_creds, empty_pool_on_commit

        local_unresolved: list[tuple[str, Any]] = []
        if active_nimbus is not None:
            for engine in active_nimbus.get("engines", ()):
                enabled = (
                    active_nimbus["active"]
                    and not engine.get("disabled", False)
                    and float(engine.get("weight") or 0) > 0
                )
                if not enabled:
                    continue
                eng_rid = str(engine["route_id"])
                try:
                    cleaned_eng_url = await _validate_url(
                        str(engine["base_url"]), rebuilt=not strict
                    )
                    taken_now = {ep.spec.route_id for ep in ordered_endpoints} | {
                        ep.spec.endpoint_id for ep in ordered_endpoints
                    }
                    if eng_rid in taken_now:
                        raise RoutingConflictError(
                            f"Nimbus engine route_id {eng_rid!r} collides with an existing route"
                        )
                    creds = await self.resolve_route_credentials(
                        op_store,
                        key_provider="sglang",
                        api_key_id=engine.get("api_key_id"),
                        restoring=not strict,
                        nimbus_keyless=True,
                        bound_db_key_ids=snapshot.bound_db_key_ids,
                    )
                    if engine.get("api_key_id") is not None:
                        staged_creds.append(creds)
                    eng_tpl = (
                        ordered_endpoints[0].adapter.config
                        if ordered_endpoints
                        else template_config
                    )
                    ep_spec = EndpointSpec(
                        model_id=model_id,
                        route_id=eng_rid,
                        endpoint_id=eng_rid,
                        origin="nimbus_local",
                        model_type="chat",
                        route_type="on_demand",
                        upstream_provider="sglang",
                        route_provider="sglang",
                        adapter_kind="sglang",
                        key_provider="sglang",
                        base_url=cleaned_eng_url,
                        provider_model_id=str(engine["provider_model_id"]).strip(),
                        api_key_id=engine.get("api_key_id"),
                        deployment_type="self_hosted",
                        deployment_type_inferred=False,
                        weight=validate_positive_weight(float(engine["weight"])),
                        disabled=False,
                        admission="nimbus",
                        admission_lease_socket=str(engine["admission_lease_socket"]),
                        extra_route_metadata={"nimbus_engine": dict(engine)},
                    )
                    comp = self._compile_with_credentials(
                        ep_spec,
                        creds=creds,
                        strategy="nimbus",
                        remote_routewise=remote_routewise,
                        expected_model_type="chat",
                        existing_by_fp=existing_by_fp,
                        template_config=eng_tpl,
                    )
                    if not comp.reused:
                        newly_created.append((comp.adapter, "sglang"))
                    ordered_endpoints.append(comp)
                except BaseUrlNotResolvedError as exc:
                    if strict:
                        raise
                    local_unresolved.append((eng_rid, exc))
                    prior = live_by_route.get(eng_rid)
                    if (
                        prior is not None
                        and getattr(prior[0].config, "admission", None) == "nimbus"
                    ):
                        pa, pw, pep = prior
                        ep_spec = _spec_from_existing_adapter(
                            model_id=model_id,
                            model_type="chat",
                            route_id=eng_rid,
                            endpoint_id=pep,
                            weight=pw,
                            adapter=pa,
                            origin="nimbus_local",
                        )
                        ordered_endpoints.append(
                            CompiledEndpoint(
                                spec=ep_spec,
                                fingerprint=ep_spec.adapter_fingerprint(),
                                adapter=pa,
                                reused=True,
                            )
                        )

        nimbus_local_pending = bool(
            effective_strategy == "nimbus"
            and local_unresolved
            and not any(
                getattr(ep.adapter.config, "admission", None) == "nimbus"
                for ep in ordered_endpoints
            )
        )

        shared_router = getattr(self.services, "router", None)
        is_fixed_shared = isinstance(shared_router, FixedRouter)
        bundle_table = FixedRouter(
            health_registry=(shared_router.endpoint_health_registry if is_fixed_shared else None),
            weight_override_resolver=snapshot.build_weight_override_view(),
            route_state_resolver=snapshot.build_route_state_view(),
            disabled_provider_resolver=snapshot.build_disabled_provider_view(),
            offload_policy_resolver=None,
            dispatch_gate=self.security_gate,
            prefill_load=shared_router.prefill_load if is_fixed_shared else None,
            affinity_owner=shared_router if is_fixed_shared else None,
        )
        if is_fixed_shared:
            bundle_table.batch_route_resolver = getattr(shared_router, "batch_route_resolver", None)

        admin_only = required_role == "admin"
        effective_required_role = (
            (
                snapshot.visibility_override
                if snapshot.visibility_override in VALID_ROLES
                else "admin"
            )
            if snapshot.visibility_override is not None
            else required_role
        )
        all_pairs = [(ep.adapter, ep.spec.weight) for ep in ordered_endpoints]
        raw_triples = [
            (ep.adapter, ep.spec.weight, ep.spec.endpoint_id) for ep in ordered_endpoints
        ]
        embedding_adapter: Any | None = None

        if model_type == "embedding":
            if all_pairs:
                active_emb_adapters = [
                    ep.adapter
                    for ep in ordered_endpoints
                    if not ep.spec.disabled
                    and snapshot.weight_overrides.get(ep.spec.endpoint_id, ep.spec.weight) > 0
                    and ep.adapter.config.provider not in snapshot.disabled_providers
                ]
                ordered_adapters = (
                    active_emb_adapters
                    if active_emb_adapters
                    else [ep.adapter for ep in ordered_endpoints]
                )
                embedding_adapter = (
                    ordered_adapters[0]
                    if len(ordered_adapters) == 1
                    else FallbackEmbeddingAdapter(
                        ordered_adapters,
                        dispatch_gate=self.security_gate,
                        model_id=model_id,
                    )
                )
                bundle_table.register_embedding_route(
                    model_id,
                    all_pairs,
                    aliases=list(aliases),
                    admin_only=admin_only,
                    required_role=required_role,
                )
                route_cfg = bundle_table.embedding_routes[model_id]
                route_cfg.raw_adapters = raw_triples
            else:
                route_cfg = RouteConfig(
                    adapters=[],
                    raw_adapters=raw_triples,
                    canonical_model_id=model_id,
                    admin_only=admin_only,
                    required_role=required_role,
                )
                bundle_table.embedding_routes[model_id] = route_cfg
                for alias in aliases:
                    bundle_table.embedding_routes[alias] = route_cfg
        elif all_pairs:
            bundle_table.register_route(
                model_id,
                all_pairs,
                aliases=list(aliases),
                admin_only=admin_only,
                required_role=required_role,
            )
            route_cfg = bundle_table.routes[model_id]
            route_cfg.raw_adapters = raw_triples
        else:
            route_cfg = RouteConfig(
                adapters=[],
                raw_adapters=raw_triples,
                canonical_model_id=model_id,
                admin_only=admin_only,
                required_role=required_role,
            )
            bundle_table.routes[model_id] = route_cfg
            for alias in aliases:
                bundle_table.routes[alias] = route_cfg

        route_cfg.nimbus_local_pending = nimbus_local_pending
        route_cfg._catalog_or_runtime_baseline_role = required_role
        setattr(route_cfg, CAPABILITY_OVERRIDES_ATTR, cap_overrides)
        prior_bundle = self.live_table.resolve(model_id)
        if prior_bundle is not None:
            prior_removed = getattr(prior_bundle.route, REMOVED_ENTRIES_ATTR, None)
            if isinstance(prior_removed, dict) and prior_removed:
                live_rids = {ep.spec.route_id for ep in ordered_endpoints}
                kept_removed = {
                    rid: ent for rid, ent in prior_removed.items() if rid not in live_rids
                }
                if kept_removed:
                    setattr(route_cfg, REMOVED_ENTRIES_ATTR, kept_removed)
        if seed is not None:
            setattr(
                route_cfg,
                BASELINE_ENTRIES_ATTR,
                [(s.adapter, s.yaml_weight, s.endpoint_id) for s in seed.routes],
            )
        else:
            setattr(route_cfg, BASELINE_ENTRIES_ATTR, [])

        bundle_router = self._build_strategy_router_offline(
            model_id=model_id,
            model_type=model_type,
            effective_strategy=effective_strategy,
            bundle_table=bundle_table,
            snapshot=snapshot,
            configured_rw_params=configured_rw_params,
            nimbus_params=router_nimbus_params,
            op_store=op_store,
            validate_calibration=validate_calibration,
            previous_bundle=prior_bundle,
            route_cfg=route_cfg,
            raw_triples=raw_triples,
            cap_overrides=cap_overrides,
        )
        if prior_bundle is not None and bundle_router is prior_bundle.router:
            bundle_table = prior_bundle.route_table
            route_cfg = prior_bundle.route
        if (
            bundle_router is bundle_table
            and effective_strategy == "fixed"
            and offload_policy is not None
        ):
            bundle_table.offload_policy_resolver = _SingleModelOffloadPolicySource(
                model_id,
                offload_policy,
            )

        if required_set:
            compiled_route_ids = {ep.spec.route_id for ep in ordered_endpoints}
            for req_rid in required_set:
                req_state = snapshot.route_states.get((model_id, req_rid))
                if req_state is not None and req_state.removed:
                    continue
                if req_rid not in compiled_route_ids:
                    raise RoutingUnavailableError(
                        f"Provider route {req_rid!r} could not be published"
                    )

        already_staged_provs = {c.key_provider for c in staged_creds if c.key_provider}
        for ep in ordered_endpoints:
            if ep.spec.origin == "nimbus_local" and ep.spec.api_key_id is None:
                continue
            kp = ep.spec.key_provider
            if kp and kp not in already_staged_provs:
                already_staged_provs.add(kp)
                extra_cred = await self._stage_provider_credential_state(
                    op_store,
                    key_provider=kp,
                    bound_db_key_ids=snapshot.bound_db_key_ids,
                )
                if extra_cred is not None:
                    staged_creds.append(extra_cred)

        bundle = PublishedModelBundle(
            model_id=model_id,
            model_type=model_type,
            origin="runtime" if is_runtime else "catalog",
            aliases=aliases,
            required_role=effective_required_role,
            strategy=effective_strategy,
            stamp=snapshot.stamp,
            endpoints=tuple(ordered_endpoints),
            route=route_cfg,
            route_table=bundle_table,
            router=bundle_router,
            embedding_adapter=embedding_adapter,
            nimbus_params=registry_nimbus_params,
            capability_overrides=cap_overrides,
            nimbus_local_pending=nimbus_local_pending,
        )
        all_unresolved = [*unresolved, *local_unresolved]
        return bundle, all_unresolved, newly_created, staged_creds, empty_pool_on_commit

    def _compile_with_credentials(
        self,
        ep_spec: EndpointSpec,
        *,
        creds: _ResolvedCredentials,
        strategy: str,
        remote_routewise: bool,
        expected_model_type: str,
        existing_by_fp: Mapping[str, Any],
        template_config: Any | None,
    ) -> CompiledEndpoint:
        comp = compile_endpoint(
            ep_spec,
            strategy=strategy,
            remote_routewise=remote_routewise,
            expected_model_type=expected_model_type,
            existing_by_fingerprint=existing_by_fp,
            api_key=creds.api_key,
            api_keys=(
                creds.active_keys_for_fp if creds.withhold_inactive_from is None else creds.api_keys
            ),
            fingerprint_api_keys=creds.active_keys_for_fp,
            template_config=template_config,
            adapter_factory=self._adapter_factory,
        )
        if creds.withhold_inactive_from is not None:
            pool = getattr(comp.adapter, "_key_pool", None)
            if pool is None:
                raise RoutingConflictError("Provider key is disabled")
            for k in pool.snapshot_keys():
                if k not in creds.withhold_inactive_from:
                    pool.remove_key(k)
        return comp

    def _build_strategy_router_offline(
        self,
        *,
        model_id: str,
        model_type: Literal["chat", "completion", "embedding"],
        effective_strategy: str,
        bundle_table: FixedRouter,
        snapshot: RoutingModelSnapshot,
        configured_rw_params: Mapping[str, Any],
        nimbus_params: Mapping[str, Any] | None,
        op_store: Any,
        validate_calibration: bool = True,
        previous_bundle: PublishedModelBundle | None = None,
        route_cfg: RouteConfig | None = None,
        raw_triples: Sequence[tuple[Any, float, str]] = (),
        cap_overrides: Mapping[str, Any] | None = None,
    ) -> Any:
        if model_type == "embedding":
            return bundle_table

        registry = getattr(self.services, "model_router_registry", None)
        shared_router = getattr(self.services, "router", None)
        health_reg = (
            shared_router.endpoint_health_registry
            if isinstance(shared_router, FixedRouter)
            else None
        )
        deps = (
            RouterBuildDependencies(
                health_registry=health_reg,
                dispatch_gate=self.security_gate,
            )
            if health_reg is not None
            else None
        )

        if effective_strategy == "fixed":
            raw_cfg = (
                registry._configs.get(model_id, {})
                if registry is not None and isinstance(getattr(registry, "_configs", None), dict)
                else {}
            )
            configured_name = (
                registry.get_configured_router_name(model_id)
                if registry is not None
                and callable(getattr(registry, "get_configured_router_name", None))
                else "fixed"
            )
            fixed_params = (
                dict(raw_cfg.get("router_params") or {}) if configured_name == "fixed" else {}
            )
            validate_router_config("fixed", fixed_params, dependencies=deps)
            hybrid_factory = (
                getattr(registry, "_hybrid_router_factory", None) if registry is not None else None
            )
            if hybrid_factory is not None:
                hybrid = hybrid_factory.build(
                    shared_fixed=bundle_table,
                    model_id=model_id,
                    params=fixed_params,
                )
                if hybrid is not None:
                    return hybrid
            return bundle_table

        can_reuse_prior = False
        if (
            previous_bundle is not None
            and route_cfg is not None
            and effective_strategy == previous_bundle.strategy
            and effective_strategy in ("routewise", "nimbus")
            and previous_bundle.route is not None
            and previous_bundle.route_table is not None
            and tuple((id(a), w, eid) for a, w, eid in raw_triples)
            == tuple((id(a), w, eid) for a, w, eid in previous_bundle.route.raw_adapters)
            and tuple((id(a), w) for a, w in route_cfg.adapters)
            == tuple((id(a), w) for a, w in previous_bundle.route.adapters)
            and freeze_value(dict(cap_overrides or {})) == previous_bundle.capability_overrides
        ):
            prev_w = previous_bundle.route_table.weight_override_resolver
            new_w = bundle_table.weight_override_resolver
            prev_weights = prev_w.get_snapshot_for_model(model_id) if prev_w is not None else {}
            new_weights = new_w.get_snapshot_for_model(model_id) if new_w is not None else {}
            prev_states = {
                k: v
                for k, v in (
                    getattr(previous_bundle.route_table.route_state_resolver, "_states", {}) or {}
                ).items()
                if k[0] == model_id
            }
            new_states = {
                k: v
                for k, v in (
                    getattr(bundle_table.route_table.route_state_resolver, "_states", {}) or {}
                    if hasattr(bundle_table, "route_table")
                    else getattr(bundle_table.route_state_resolver, "_states", {}) or {}
                ).items()
                if k[0] == model_id
            }
            prev_disabled = frozenset(
                getattr(previous_bundle.route_table.disabled_provider_resolver, "_disabled", ())
                or ()
            )
            new_disabled = frozenset(
                getattr(bundle_table.disabled_provider_resolver, "_disabled", ()) or ()
            )
            can_reuse_prior = (
                prev_weights == new_weights
                and prev_states == new_states
                and prev_disabled == new_disabled
            )

        existing_rw_state = self.live_table.routewise_state_for(model_id)
        if existing_rw_state is None and registry is not None:
            cached_rw = routewise_router_for(registry.get_cached_router(model_id))
            if cached_rw is not None and getattr(cached_rw, "runtime_state", None) is not None:
                existing_rw_state = cached_rw.runtime_state

        if effective_strategy == "routewise":
            merged_rw_params = {
                **configured_rw_params,
                **snapshot.resolve_routewise_overrides(configured_rw_params),
            }
            validated_rw = validate_router_config(
                "routewise",
                merged_rw_params,
                dependencies=deps,
            )
            if not ROUTEWISE_AVAILABLE:
                from routing.strategies import build_router

                router_obj = build_router("routewise", merged_rw_params, dependencies=deps)
                attach = getattr(router_obj, "attach_route_table", None)
                if callable(attach):
                    attach(bundle_table, model_scope={model_id})
                return router_obj

            if can_reuse_prior and previous_bundle is not None:
                from routing.routewise.config import RouteWiseConfig as _RWC

                prev_router = previous_bundle.router
                if (
                    isinstance(prev_router, RouteWiseRouter)
                    and prev_router.config == _RWC(**validated_rw.model_dump())
                    and (
                        not validate_calibration
                        or getattr(prev_router, "_lifecycle_started", False)
                    )
                ):
                    if prev_router._operational_store is None and op_store is not None:
                        prev_router.attach_operational_store(op_store)
                    return prev_router

            rw_router = RouteWiseRouter(
                params=validated_rw,
                health_registry=health_reg,
                dispatch_gate=self.security_gate,
                runtime_state=existing_rw_state,
                stage_runtime_state=True,
            )
            rw_router.attach_route_table(bundle_table, model_scope={model_id})
            rw_router.attach_operational_store(op_store)
            if validate_calibration:
                rw_router._validate_envelope_calibration()
            return rw_router

        if effective_strategy == "nimbus":
            from routing.nimbus import NimbusRouter

            validated_np = validate_router_config(
                "nimbus",
                dict(nimbus_params or {}),
                dependencies=deps,
            )
            if can_reuse_prior and previous_bundle is not None:
                prev_router = previous_bundle.router
                if (
                    isinstance(prev_router, NimbusRouter)
                    and prev_router.params == validated_np
                    and (not validate_calibration or getattr(prev_router, "_started", False))
                ):
                    return prev_router

            nimbus_router = NimbusRouter(
                params=validated_np,
                health_registry=health_reg,
                dispatch_gate=self.security_gate,
                runtime_state=existing_rw_state if validated_np.routewise is not None else None,
                stage_runtime_state=validated_np.routewise is not None,
            )
            nimbus_router.attach_route_table(bundle_table, model_scope={model_id})
            cloud_rw = nimbus_router.cloud_routewise_router
            if cloud_rw is not None:
                cloud_rw.attach_operational_store(op_store)
            return nimbus_router

        raise RoutingValidationError(f"Unsupported router strategy {effective_strategy!r}")

    @staticmethod
    def _discard_unused_adapters(created: Sequence[tuple[Any, str]]) -> None:
        for adapter, key_prov in created:
            close_exclusive_adapter(adapter, key_prov or None)

    def _commit_bundle_key_pools(
        self,
        bundle: PublishedModelBundle,
        *,
        staged_creds: Sequence[_ResolvedCredentials] = (),
        stamp: SnapshotStamp | None = None,
        expected_mutation_mark: int | None = None,
    ) -> bool:
        staged_items: list[
            tuple[str, tuple[str, ...], dict[str, str] | None, dict[str, str] | None]
        ] = []
        staged_bound_db_keys: dict[str, set[str]] = {}
        staged_provider_snapshots: dict[
            str,
            tuple[
                frozenset[str],
                frozenset[str],
                frozenset[str] | None,
                bool | None,
            ],
        ] = {}
        unpinned_env_by_provider: dict[str, tuple[str, ...]] = {}
        pinned_env_by_key_id: dict[str, tuple[str, ...]] = {}
        for cred in staged_creds:
            if cred.key_provider:
                staged_items.append(
                    (
                        cred.key_provider,
                        cred.db_keys_to_mark,
                        cred.staged_env_tiers,
                        cred.staged_db_tiers,
                    )
                )
                if cred.bound_db_keys:
                    staged_bound_db_keys.setdefault(cred.key_provider, set()).update(
                        cred.bound_db_keys
                    )
                if cred.owned_env_keys:
                    if len(cred.owned_env_keys) == 1:
                        pinned_env_by_key_id[dynamic_keys.env_key_id(cred.owned_env_keys[0])] = (
                            cred.owned_env_keys
                        )
                    prev_unpinned = unpinned_env_by_provider.get(cred.key_provider, ())
                    if len(cred.owned_env_keys) >= len(prev_unpinned):
                        unpinned_env_by_provider[cred.key_provider] = cred.owned_env_keys
                if cred.active_db_keys is not None and cred.shared_db_keys is not None:
                    prev_snap = staged_provider_snapshots.get(cred.key_provider)
                    prov_keyless = cred.provider_serves_without_key
                    if prov_keyless is None and prev_snap is not None:
                        prov_keyless = prev_snap[3]
                    staged_provider_snapshots[cred.key_provider] = (
                        cred.active_db_keys,
                        cred.shared_db_keys,
                        cred.disabled_env_hashes,
                        prov_keyless,
                    )
        known_providers: list[str] = []
        adapter_registrations: list[tuple[str, object, bool, str | None, bool]] = []
        adapter_owned_env_keys: dict[int, tuple[str, ...]] = {}
        for ep in bundle.endpoints:
            if ep.spec.origin == "nimbus_local" and ep.spec.api_key_id is None:
                continue
            known_providers.append(ep.spec.key_provider)
            if _joins_provider_keys(ep.adapter):
                serves_without_key = bool(
                    ep.spec.origin in ("runtime_candidate", "catalog_override")
                    and ep.spec.api_key_id is None
                    and _adapter_sends_no_key(ep.adapter)
                )
                if (
                    ep.spec.origin in ("runtime_candidate", "catalog_override")
                    and ep.spec.api_key_id is None
                ):
                    prov_env = unpinned_env_by_provider.get(ep.spec.key_provider)
                    if prov_env:
                        adapter_owned_env_keys[id(ep.adapter)] = prov_env
                elif ep.spec.api_key_id is not None and ep.spec.api_key_id.startswith("env:"):
                    pin_env = pinned_env_by_key_id.get(ep.spec.api_key_id)
                    if pin_env:
                        adapter_owned_env_keys[id(ep.adapter)] = pin_env
                adapter_registrations.append(
                    (
                        ep.spec.key_provider,
                        ep.adapter,
                        ep.spec.api_key_id is None,
                        ep.spec.api_key_id,
                        serves_without_key,
                    )
                )
        return dynamic_keys.commit_staged_bundle_credentials(
            staged_items=staged_items,
            adapter_registrations=adapter_registrations,
            known_providers=known_providers,
            adapter_owned_env_keys=adapter_owned_env_keys,
            staged_bound_db_keys=staged_bound_db_keys,
            staged_provider_snapshots=staged_provider_snapshots,
            expected_mutation_mark=expected_mutation_mark,
            epoch=stamp.epoch if stamp is not None else None,
            provider_revision=stamp.provider_revision if stamp is not None else 0,
        )

    def _sync_shared_resolvers_from_snapshot(self, snapshot: RoutingModelSnapshot) -> None:
        model_id = snapshot.model_id
        weight_res = getattr(self.services, "weight_override_resolver", None)
        if weight_res is not None:
            clear_model = getattr(weight_res, "clear_model", None)
            if callable(clear_model):
                clear_model(model_id)
            if hasattr(weight_res, "set_override"):
                for ep_id, w in snapshot.weight_overrides.items():
                    weight_res.set_override(model_id, ep_id, w)

        state_res = getattr(self.services, "route_state_resolver", None)
        if state_res is not None and hasattr(state_res, "_states"):
            kept = {
                key: st
                for key, st in state_res._states.items()
                if isinstance(key, tuple) and len(key) == 2 and key[0] != model_id
            }
            for key, st in snapshot.route_states.items():
                if key[0] == model_id:
                    kept[key] = st
            state_res._states = kept
            state_res._load_state = "loaded"

        disabled_res = getattr(self.services, "disabled_provider_resolver", None)
        if disabled_res is not None and hasattr(disabled_res, "_disabled"):
            disabled_res._disabled = set(self.security_gate.disabled_providers)

        offload_res = getattr(self.services, "offload_route_resolver", None)
        if offload_res is not None:
            policy = snapshot.resolve_offload_policy()
            if policy is None and hasattr(offload_res, "clear_model"):
                offload_res.clear_model(model_id)
            elif policy is not None and hasattr(offload_res, "set_policy"):
                offload_key = offload_route_setting_key(model_id)
                updated_by, updated_at = snapshot.settings_audit.get(offload_key, (None, None))
                offload_res.set_policy(
                    model_id,
                    policy,
                    updated_by=updated_by,
                    updated_at=updated_at,
                )

        rw_res = getattr(self.services, "routewise_settings_resolver", None)
        if rw_res is not None and hasattr(rw_res, "_lock") and hasattr(rw_res, "_snapshots"):
            from .snapshot import (
                ROUTEWISE_SETTING_KEYS,
                _coerce_setting_value,
                model_routewise_setting_key,
            )

            model_overrides: dict[str, bool | int | float] = {}
            global_updates: dict[str, bool | int | float] = {}
            for key in ROUTEWISE_SETTING_KEYS:
                per_model_key = model_routewise_setting_key(key, model_id)
                if per_model_key in snapshot.settings:
                    with contextlib.suppress(TypeError, ValueError):
                        model_overrides[key] = _coerce_setting_value(
                            key, snapshot.settings[per_model_key]
                        )
                if key in snapshot.settings:
                    with contextlib.suppress(TypeError, ValueError):
                        global_updates[key] = _coerce_setting_value(key, snapshot.settings[key])
            with rw_res._lock:
                if model_overrides:
                    rw_res._snapshots[model_id] = model_overrides
                else:
                    rw_res._snapshots.pop(model_id, None)
                if hasattr(rw_res, "_snapshot_generation"):
                    rw_res._snapshot_generation += 1
                if hasattr(rw_res, "_global_lkg"):
                    from serving.config.runtime_settings import RUNTIME_SETTINGS_REGISTRY
                    from serving.config.settings import get_settings

                    for key in ROUTEWISE_SETTING_KEYS:
                        if key in global_updates:
                            rw_res._global_lkg[key] = global_updates[key]
                        else:
                            entry = RUNTIME_SETTINGS_REGISTRY.get(key, {})
                            raw_val = getattr(get_settings(), key, entry.get("default"))
                            with contextlib.suppress(TypeError, ValueError):
                                rw_res._global_lkg[key] = _coerce_setting_value(key, raw_val)
                    if hasattr(rw_res, "_global_refresh_generation"):
                        rw_res._global_refresh_generation += 1

    async def refresh_disabled_providers(
        self,
        op_store: Any | None = None,
        *,
        config_store: Any | None = None,
    ) -> frozenset[str]:
        """Read and version-commit the authoritative disabled-provider set without swallowing errors."""
        operational = (
            op_store if op_store is not None else getattr(self.services, "operational_store", None)
        )
        if operational is None:
            raise RoutingUnavailableError("Operational store is not configured")
        prov_fence_mark = self.security_gate.provider_fence_mark()
        store = config_store if config_store is not None else app_config.attached_store()
        if store is not None and callable(getattr(store, "connection", None)):
            async with (
                store.connection() as conn,
                conn.transaction(isolation="repeatable_read", readonly=True),
            ):
                version, _ = await revisions.read_version(conn, "routing")
                if version is None:
                    raise RoutingUnavailableError("Missing routing revision")
                scope_dict = await _read_scope(conn, PROVIDERS_SCOPE)
                bound_op = operational.on_connection(conn)
                raw_disabled = await bound_op.list_disabled_providers()
            disabled_set = frozenset(
                str(item["provider"] if isinstance(item, Mapping) else item)
                for item in raw_disabled
                if str(item["provider"] if isinstance(item, Mapping) else item)
            )
            self.security_gate.commit_disabled_providers(
                disabled_set,
                epoch=version.epoch,
                provider_revision=scope_dict.get(PROVIDERS_SCOPE, 0),
                read_fence_mark=prov_fence_mark,
            )
        else:
            raw_disabled = await operational.list_disabled_providers()
            disabled_set = frozenset(
                str(item["provider"] if isinstance(item, Mapping) else item)
                for item in raw_disabled
                if str(item["provider"] if isinstance(item, Mapping) else item)
            )
            self.security_gate.commit_disabled_providers(
                disabled_set,
                read_fence_mark=prov_fence_mark,
            )
        disabled_res = getattr(self.services, "disabled_provider_resolver", None)
        if disabled_res is not None and hasattr(disabled_res, "_disabled"):
            disabled_res._disabled = set(self.security_gate.disabled_providers)
        return self.security_gate.disabled_providers

    def tombstone_model_fail_closed(
        self,
        model_id: str,
        *,
        drop_catalog_seed: bool = False,
        schedule_recovery: bool = False,
    ) -> PublishedModelBundle | None:
        """Retire *model_id* fail-closed through the sole publisher/retirer.

        Engages ``security_gate.mark_model_retired`` immediately so any in-flight
        request holding a prior ``BundleLease`` is refused before initiating new
        upstream I/O, drains leases before unregistering adapters from
        ``dynamic_keys``, and optionally schedules authoritative recovery via
        ``services.routing_retry_models``.
        """
        canonical_id = self.canonical_model_id(model_id)
        seed = (
            self._catalog_seeds.pop(canonical_id, None)
            if drop_catalog_seed
            else self._catalog_seeds.get(canonical_id)
        )
        prior_bundle = self.live_table.resolve(canonical_id)
        aliases = (
            prior_bundle.aliases
            if prior_bundle is not None
            else (seed.aliases if seed is not None else ())
        )
        if drop_catalog_seed:
            for alias in aliases:
                self._alias_to_catalog.pop(alias, None)
            if seed is not None:
                self.live_table.unregister_baseline_adapters([s.adapter for s in seed.routes])
            registry = getattr(self.services, "model_router_registry", None)
            if registry is not None and hasattr(registry, "unregister_model"):
                registry.unregister_model(canonical_id)
                bump_fn = getattr(registry, "_bump_router_revision", None)
                if callable(bump_fn):
                    bump_fn(canonical_id)
        self.security_gate.mark_model_retired(canonical_id, aliases=aliases)
        retired = self.live_table.retire(canonical_id, services=self.services)
        if drop_catalog_seed and seed is not None:
            self._close_detached_seed_adapters(seed, retired)
        shared_router = getattr(self.services, "router", None)
        if shared_router is not None:
            for alias in aliases:
                shared_router.routes.pop(alias, None)
                shared_router.embedding_routes.pop(alias, None)
        for resolver_attr in (
            "route_state_resolver",
            "weight_override_resolver",
            "offload_route_resolver",
            "routewise_settings_resolver",
            "batch_route_resolver",
        ):
            res = getattr(self.services, resolver_attr, None)
            clear_fn = getattr(res, "clear_model", None) if res is not None else None
            if callable(clear_fn):
                with contextlib.suppress(Exception):
                    clear_fn(canonical_id)
        self._invalidate_visibility_cache(canonical_id)
        if schedule_recovery:
            pending = getattr(self.services, "routing_retry_models", None)
            if isinstance(pending, set):
                pending.add(canonical_id)
        return retired

    async def _cleanup_removed_catalog_visibility_override(
        self,
        canonical_id: str,
        base_role: str | None,
        operational: Any | None,
    ) -> None:
        from serving.config.settings import ROLE_RANK

        if operational is None or base_role is None:
            return
        try:
            row = await operational.get_model_visibility_override(canonical_id)
            if row is not None:
                override = row.get("required_role")
                override_rank = (
                    ROLE_RANK.get(override, len(ROLE_RANK))
                    if isinstance(override, str) and override in VALID_ROLES
                    else ROLE_RANK["admin"]
                )
                base_rank = ROLE_RANK.get(base_role, len(ROLE_RANK))
                if (
                    override_rank < base_rank
                    and await operational.get_setting(model_required_role_setting_key(canonical_id))
                    is None
                ):
                    await operational.delete_model_visibility_override(canonical_id)
                    logger.info(
                        "Deleted the visibility override that opened removed catalog model=%s to role=%s",
                        canonical_id,
                        override,
                    )
        except Exception:
            logger.warning(
                "Failed to delete the visibility override of removed catalog model=%s",
                canonical_id,
                exc_info=True,
            )
        finally:
            self._invalidate_visibility_cache(canonical_id)

    def _close_detached_seed_adapters(
        self,
        seed: CatalogModelSeed,
        retired: PublishedModelBundle | None,
    ) -> None:
        """Close and unregister baseline adapters no longer referenced by any live or retiring bundle."""
        retired_endpoint_ids = (
            {id(ep.adapter) for ep in retired.endpoints} if retired is not None else set()
        )
        still_live = self.live_table.live_adapter_ids()
        for retiring in self.live_table._retiring_bundles:
            for ep in retiring.endpoints:
                still_live.add(id(ep.adapter))
        for r_seed in seed.routes:
            if (
                id(r_seed.adapter) not in still_live
                and id(r_seed.adapter) not in retired_endpoint_ids
            ):
                base_meta = getattr(r_seed.adapter.config, "route_metadata", None) or {}
                key_prov = str(
                    base_meta.get("key_provider")
                    or base_meta.get("upstream_provider")
                    or r_seed.adapter.config.provider
                )
                close_exclusive_adapter(r_seed.adapter, key_prov)

    async def retire_catalog_model_and_cleanup_visibility(
        self,
        model_id: str,
        *,
        op_store: Any | None = None,
    ) -> PublishedModelBundle | None:
        """Retire a removed catalog model and delete any permissive visibility override."""
        from serving.model_access import baseline_required_role

        canonical_id = self.canonical_model_id(model_id)
        seed = self._catalog_seeds.get(canonical_id)
        prior_bundle = self.live_table.resolve(canonical_id)
        shared_router = getattr(self.services, "router", None)
        shared_route = (
            (
                getattr(shared_router, "routes", {}).get(canonical_id)
                or getattr(shared_router, "embedding_routes", {}).get(canonical_id)
            )
            if shared_router is not None
            else None
        )

        base_role: str | None = None
        if seed is not None:
            base_role = seed.required_role
        else:
            route_obj = prior_bundle.route if prior_bundle is not None else shared_route
            if route_obj is not None:
                raw_base = getattr(route_obj, "_catalog_or_runtime_baseline_role", None)
                base_role = (
                    raw_base
                    if isinstance(raw_base, str) and raw_base
                    else baseline_required_role(route_obj)
                )

        retired = self.tombstone_model_fail_closed(
            canonical_id,
            drop_catalog_seed=True,
            schedule_recovery=False,
        )
        operational = (
            op_store if op_store is not None else getattr(self.services, "operational_store", None)
        )
        await self._cleanup_removed_catalog_visibility_override(
            canonical_id,
            base_role,
            operational,
        )
        if (
            operational is not None
            and has_async_store_method(operational, "get_setting")
            and await operational.get_setting(model_required_role_setting_key(canonical_id))
            is not None
        ):
            replacement = await self.reconcile_model_locked(canonical_id, op_store=operational)
            if replacement is not None:
                return replacement
        return retired

    def _invalidate_visibility_cache(self, canonical_id: str) -> None:
        vis = getattr(self.services, "model_visibility_resolver", None)
        if vis is not None:
            inv_model = getattr(vis, "invalidate_model", None)
            if callable(inv_model):
                inv_model(canonical_id)
                return
            inv = getattr(vis, "invalidate_cache", None)
            if callable(inv):
                inv()

    async def reconcile_after_committed_write(
        self,
        model_id: str,
        *,
        config_store: Any | None = None,
        op_store: Any | None = None,
        already_locked: bool = False,
    ) -> PublishedModelBundle | None:
        """Best-effort post-commit reconciliation that never aborts an already-committed write."""
        canonical_id = self.canonical_model_id(model_id)
        try:
            if already_locked:
                return await self.reconcile_model_locked(
                    canonical_id,
                    config_store=config_store,
                    op_store=op_store,
                    raise_on_unresolved=False,
                )
            return await self.reconcile_model(
                canonical_id,
                config_store=config_store,
                op_store=op_store,
                raise_on_unresolved=False,
            )
        except asyncio.CancelledError:
            pending = getattr(self.services, "routing_retry_models", None)
            if isinstance(pending, set):
                pending.add(canonical_id)
            raise
        except Exception:
            operational = (
                op_store
                if op_store is not None
                else getattr(self.services, "operational_store", None)
            )
            if operational is not None:
                with contextlib.suppress(Exception):
                    await dynamic_keys.reconcile_db_keys(operational)
            pending = getattr(self.services, "routing_retry_models", None)
            if isinstance(pending, set):
                pending.add(canonical_id)
            logger.warning(
                "Post-commit reconciliation deferred for model=%s; background sync will retry",
                canonical_id,
                exc_info=True,
            )
            return None

    async def reconcile_model(
        self,
        model_id: str,
        *,
        config_store: Any | None = None,
        op_store: Any | None = None,
        strict: bool = False,
        required_route_ids: Sequence[str] = (),
        max_retries: int = 4,
        start_managed: bool = True,
        raise_on_unresolved: bool = True,
        openrouter_payload_fetcher: Any | None = None,
    ) -> PublishedModelBundle | None:
        """Acquire the model transition lock, reconcile *model_id*, and publish atomically."""
        canonical_id = self.canonical_model_id(model_id)
        async with model_router_transition_lock(self.services, canonical_id):
            return await self.reconcile_model_locked(
                canonical_id,
                config_store=config_store,
                op_store=op_store,
                strict=strict,
                required_route_ids=required_route_ids,
                max_retries=max_retries,
                start_managed=start_managed,
                raise_on_unresolved=raise_on_unresolved,
                openrouter_payload_fetcher=openrouter_payload_fetcher,
            )

    async def reconcile_model_locked(
        self,
        model_id: str,
        *,
        config_store: Any | None = None,
        op_store: Any | None = None,
        strict: bool = False,
        required_route_ids: Sequence[str] = (),
        max_retries: int = 4,
        start_managed: bool = True,
        raise_on_unresolved: bool = True,
        openrouter_payload_fetcher: Any | None = None,
    ) -> PublishedModelBundle | None:
        """Reconcile *model_id* assuming the caller already holds ``model_router_transition_lock``."""
        canonical_id = self.canonical_model_id(model_id)
        operational = (
            op_store if op_store is not None else getattr(self.services, "operational_store", None)
        )
        if operational is None:
            raise RoutingUnavailableError("Operational store is not configured")

        for attempt in range(max(1, max_retries)):
            cred_mark = dynamic_keys.credential_mutation_mark()
            prov_fence_mark = self.security_gate.provider_fence_mark()
            role_fence_mark = self.security_gate.role_fence_mark()
            weight_fence_mark = self.security_gate.weight_fence_mark()
            snapshot = await self.read_snapshot(
                canonical_id,
                config_store=config_store,
                op_store=operational,
            )
            baseline_model = self._catalog_seeds.get(canonical_id)
            target_policy = self.security_gate.observe_snapshot(snapshot, baseline_model)

            (
                bundle,
                unresolved,
                newly_created,
                staged_creds,
                empty_pool_on_commit,
            ) = await self._compile_candidate_bundle_with_creds(
                snapshot,
                op_store=operational,
                strict=strict,
                required_route_ids=required_route_ids,
                validate_calibration=start_managed,
                openrouter_payload_fetcher=openrouter_payload_fetcher,
            )

            published = False
            router_started = False
            try:
                is_fresh, epoch_changed = await self.check_stamp_fresh(
                    snapshot.stamp,
                    canonical_id,
                    config_store=config_store,
                    op_store=operational,
                    expected_bound_db_key_ids=snapshot.bound_db_key_ids,
                )
                if epoch_changed:
                    raise EpochChangedError(snapshot.stamp.epoch, "changed")
                if not is_fresh or dynamic_keys.credential_mutation_mark() != cred_mark:
                    self._discard_unused_adapters(newly_created)
                    newly_created = []
                    if attempt + 1 < max(1, max_retries):
                        continue
                    raise RoutingConflictError(
                        f"Routing snapshot for model {canonical_id!r} changed concurrently during build"
                    )

                previous_bundle = self.live_table.resolve(canonical_id)
                registry_for_pre = getattr(self.services, "model_router_registry", None)
                pre_existing_managed = (
                    registry_for_pre.get_cached_router(canonical_id)
                    if (previous_bundle is None and registry_for_pre is not None)
                    else None
                )
                if bundle is None:
                    self._discard_unused_adapters(newly_created)
                    newly_created = []
                    retired_bundle = self.live_table.retire(canonical_id, services=self.services)
                    if (
                        retired_bundle is not None
                        and retired_bundle.active_leases == 0
                        and isinstance(retired_bundle.router, ManagedRouter)
                    ):
                        with contextlib.suppress(Exception):
                            await retired_bundle.router.stop()
                    if isinstance(pre_existing_managed, ManagedRouter):
                        managed = getattr(self.services, "managed_routers", None)
                        if isinstance(managed, list):
                            managed[:] = [r for r in managed if r is not pre_existing_managed]
                        with contextlib.suppress(Exception):
                            await pre_existing_managed.stop()
                    self.security_gate.commit_published(
                        target_policy,
                        snapshot.stamp,
                        disabled_providers=snapshot.disabled_providers,
                        read_fence_mark=prov_fence_mark,
                        read_role_fence_mark=role_fence_mark,
                        read_weight_fence_mark=weight_fence_mark,
                    )
                    self._sync_shared_resolvers_from_snapshot(snapshot)
                    if previous_bundle is not None:
                        self._invalidate_visibility_cache(canonical_id)
                    published = True
                    if unresolved:
                        if raise_on_unresolved:
                            raise RoutesNotResolvedError(canonical_id, unresolved)
                        pending = getattr(self.services, "routing_retry_models", None)
                        if isinstance(pending, set):
                            pending.add(canonical_id)
                    return None

                rw_candidate = routewise_router_for(bundle.router)
                was_staged = bool(
                    rw_candidate is not None
                    and getattr(rw_candidate, "_staged_runtime_state", False)
                )
                if (
                    start_managed
                    and isinstance(bundle.router, ManagedRouter)
                    and (previous_bundle is None or bundle.router is not previous_bundle.router)
                ):
                    await bundle.router.start()
                    router_started = True

                cred_contended = False
                with self.live_table._lock, dynamic_keys._lock:
                    if not dynamic_keys.can_commit_staged_bundle_credentials(
                        expected_mutation_mark=cred_mark,
                        epoch=snapshot.stamp.epoch,
                        provider_revision=snapshot.stamp.provider_revision,
                    ):
                        cred_contended = True
                    else:

                        def _commit_creds_and_empty_pools(
                            b: PublishedModelBundle = bundle,
                            sc: list[_ResolvedCredentials] = staged_creds,
                            st: SnapshotStamp = snapshot.stamp,
                            cm: int = cred_mark,
                            emp: list[Any] = empty_pool_on_commit,
                        ) -> None:
                            self._commit_bundle_key_pools(
                                b,
                                staged_creds=sc,
                                stamp=st,
                                expected_mutation_mark=cm,
                            )
                            for empty_adapter in emp:
                                ensure = getattr(empty_adapter, "ensure_key_pool", None)
                                pool = getattr(empty_adapter, "_key_pool", None) or (
                                    ensure() if callable(ensure) else None
                                )
                                if pool is not None:
                                    for stale_key in list(pool.snapshot_keys()):
                                        pool.remove_key(stale_key)

                        self.live_table.publish(
                            bundle,
                            services=self.services,
                            before_visible_commit=_commit_creds_and_empty_pools,
                        )
                        published = True

                if cred_contended:
                    if router_started and isinstance(bundle.router, ManagedRouter):
                        with contextlib.suppress(Exception):
                            await bundle.router.stop()
                        router_started = False
                    self._discard_unused_adapters(newly_created)
                    newly_created = []
                    if attempt + 1 < max(1, max_retries):
                        continue
                    raise RoutingConflictError(
                        f"Provider credentials for model {canonical_id!r} changed concurrently before commit"
                    )
            except BaseException:
                if not published:
                    if (
                        router_started
                        and bundle is not None
                        and isinstance(bundle.router, ManagedRouter)
                    ):
                        with contextlib.suppress(Exception):
                            await bundle.router.stop()
                    self._discard_unused_adapters(newly_created)
                raise
            if start_managed and was_staged and rw_candidate is not None:
                rw_candidate._ensure_quota_refresh_task()
                await rw_candidate.refresh_probe_task()
            if (
                previous_bundle is not None
                and previous_bundle.router is not bundle.router
                and previous_bundle.active_leases == 0
                and isinstance(previous_bundle.router, ManagedRouter)
            ):
                with contextlib.suppress(Exception):
                    await previous_bundle.router.stop()
            if (
                previous_bundle is None
                and isinstance(pre_existing_managed, ManagedRouter)
                and pre_existing_managed is not bundle.router
            ):
                with contextlib.suppress(Exception):
                    await pre_existing_managed.stop()

            self.security_gate.commit_published(
                target_policy,
                snapshot.stamp,
                aliases=bundle.aliases,
                disabled_providers=snapshot.disabled_providers,
                read_fence_mark=prov_fence_mark,
                read_role_fence_mark=role_fence_mark,
                read_weight_fence_mark=weight_fence_mark,
            )
            self._sync_shared_resolvers_from_snapshot(snapshot)
            if previous_bundle is None or previous_bundle.required_role != bundle.required_role:
                self._invalidate_visibility_cache(canonical_id)

            if unresolved:
                nimbus_only = all(rid.startswith("nimbus-") for rid, _exc in unresolved)
                if raise_on_unresolved:
                    raise RoutesNotResolvedError(
                        canonical_id,
                        unresolved,
                        nimbus_only=nimbus_only,
                    )
                pending = getattr(self.services, "routing_retry_models", None)
                if isinstance(pending, set):
                    pending.add(canonical_id)
            return bundle
        return None

    async def reconcile_all(
        self,
        *,
        config_store: Any | None = None,
        op_store: Any | None = None,
        strict: bool = False,
        start_managed: bool = True,
        is_cold_start: bool = False,
        raise_on_error: bool = False,
    ) -> set[str]:
        """Reconcile provider definitions, all catalog/live/stored models, and credentials."""
        operational = (
            op_store if op_store is not None else getattr(self.services, "operational_store", None)
        )
        if operational is None:
            return set()

        if not self._catalog_seeds:
            self.seed_from_services()

        failed: set[str] = set()
        first_error: BaseException | None = None
        keyless_mark = dynamic_keys.keyless_registration_mark()

        defined_before = {row.provider for row in provider_registry.list_provider_definitions()}
        try:
            specs = configured_provider_specs()
            await provider_registry.apply_provider_definitions_at_boot(
                operational,
                reserved_providers=config_managed_provider_names(specs),
                config_label_providers=config_route_provider_labels(specs),
                remove_missing=True,
            )
            warn_of_custom_providers_under_reserved_names()
        except Exception as exc:
            failed.add(PROVIDERS_SCOPE)
            if first_error is None:
                first_error = exc
            logger.warning(
                "Provider definitions refresh failed during reconcile_all", exc_info=True
            )
        undefined = defined_before - {
            row.provider for row in provider_registry.list_provider_definitions()
        }

        with contextlib.suppress(Exception):
            await reload_effective_route_resolvers(self.services)
        rw_res = getattr(self.services, "routewise_settings_resolver", None)
        if rw_res is not None and callable(getattr(rw_res, "load_all", None)):
            with contextlib.suppress(Exception):
                await rw_res.load_all()

        model_ids: set[str] = set(self._catalog_seeds) | set(self.live_table.all_bundles())
        try:
            for row in await operational.list_all_provider_route_candidates():
                model_ids.add(str(row["model_id"]))
            for row in await operational.list_all_provider_route_configs():
                model_ids.add(str(row["model_id"]))
            settings_rows = await operational.list_settings()
            for row in settings_rows:
                if str(row["key"]) == nimbus_routes.SETTING_KEY and row.get("value"):
                    model_ids.update(nimbus_routes.decode(str(row["value"])).keys())
        except Exception as exc:
            logger.warning("Failed listing stored route models during reconcile_all", exc_info=True)
            if first_error is None:
                first_error = exc
            failed.update(model_ids or {"_store"})
            model_ids = set()

        for mid in sorted(model_ids):
            canonical = self.canonical_model_id(mid)
            if canonical != mid:
                continue
            try:
                await self.reconcile_model(
                    canonical,
                    config_store=config_store,
                    op_store=operational,
                    strict=strict,
                    start_managed=start_managed,
                )
            except EpochChangedError:
                try:
                    await self.reconcile_model(
                        canonical,
                        config_store=config_store,
                        op_store=operational,
                        strict=strict,
                        start_managed=start_managed,
                    )
                except Exception as exc:
                    failed.add(canonical)
                    if first_error is None:
                        first_error = exc
                    logger.warning(
                        "Model %s failed reconciliation after epoch rotation",
                        canonical,
                        exc_info=True,
                    )
            except Exception as exc:
                if type(exc).__name__ == "_RouteWiseRouterTypeError":
                    raise
                failed.add(canonical)
                if first_error is None:
                    first_error = exc
                logger.warning("Model %s failed reconciliation", canonical, exc_info=True)

        for prov in sorted(undefined):
            with contextlib.suppress(Exception):
                if provider_registry.get_provider_definition(prov) is None:
                    dynamic_keys.unregister_known_provider(prov)

        try:
            await dynamic_keys.reconcile_db_keys(operational, keyless_registered_by=keyless_mark)
        except Exception as exc:
            failed.add(PROVIDERS_SCOPE)
            if first_error is None:
                first_error = exc
            logger.warning("Credential reconciliation failed during reconcile_all", exc_info=True)

        if is_cold_start and failed:
            pending = getattr(self.services, "routing_retry_models", None)
            if isinstance(pending, set):
                pending.update(failed)
            fenced_models = (
                sorted(set(self._catalog_seeds) | set(self.live_table.all_bundles()))
                if PROVIDERS_SCOPE in failed
                else sorted(mid for mid in failed if mid != PROVIDERS_SCOPE)
            )
            if fenced_models:
                self.security_gate.install_startup_fence(tuple(fenced_models))

        if raise_on_error and failed:
            if first_error is not None:
                raise RuntimeError(
                    f"Some restored routes could not be applied: {first_error}"
                ) from first_error
            raise RuntimeError("Some restored routes could not be applied")

        return failed
