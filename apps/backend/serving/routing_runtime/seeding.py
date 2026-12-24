"""Boot-time catalog route seeding and immutable seed metadata for ``RoutingReconciler``."""

from __future__ import annotations

import contextlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from routing.endpoints import endpoint_id_for_adapter, route_id_for_adapter
from routing.routers import FixedRouter, RouteConfig
from serving.protocols.text_completions import is_completion_model
from serving.servers.embedding_fallback import FallbackEmbeddingAdapter
from serving.servers.routewise_compat import routewise_router_for

from .bundle import (
    BASELINE_ENTRIES_ATTR,
    CAPABILITY_OVERRIDES_ATTR,
    LiveRoutingTable,
    PublishedModelBundle,
)
from .snapshot import (
    SnapshotStamp,
    _build_detached_providers,
    _build_detached_states,
    _build_detached_weights,
    freeze_value,
    normalize_runtime_model_capabilities,
)
from .specs import (
    CompiledEndpoint,
    EndpointSpec,
    adapter_route_type,
    preserved_catalog_route_metadata,
)

if TYPE_CHECKING:
    from routing.offload import OffloadPolicy

    from .fence import RoutingSecurityGate

__all__ = [
    "CatalogModelSeed",
    "CatalogRouteSeed",
    "SingleModelOffloadPolicySource",
    "declared_capabilities_from_adapter",
    "ensure_catalog_seed",
    "seed_from_services",
    "spec_from_existing_adapter",
]


@dataclass(frozen=True, slots=True)
class CatalogRouteSeed:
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
    routes: tuple[CatalogRouteSeed, ...]


class SingleModelOffloadPolicySource:
    """Detached, immutable single-model offload policy view bound to one bundle."""

    __slots__ = ("_model_id", "_policy")

    def __init__(self, model_id: str, policy: OffloadPolicy | None) -> None:
        self._model_id = model_id
        self._policy = policy

    def get_offload_policy(self, model_id: str) -> OffloadPolicy | None:
        """Return the bound offload policy when *model_id* matches."""
        return self._policy if model_id == self._model_id else None


def declared_capabilities_from_adapter(adapter: Any) -> dict[str, Any] | None:
    """Extract normalized declared capabilities recorded on *adapter*, if any."""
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


def spec_from_existing_adapter(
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
    """Build a normalized ``EndpointSpec`` describing an already-instantiated *adapter*."""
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
        capabilities if capabilities is not None else declared_capabilities_from_adapter(adapter)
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
            return SingleModelOffloadPolicySource(model_id, get_policy(model_id))
    return None


def _seed_one_chat_model(
    canonical: str,
    route: RouteConfig,
    aliases: tuple[str, ...],
    *,
    shared_router: FixedRouter,
    registry: Any | None,
    boot_stamp: SnapshotStamp,
    baseline_adapters: list[Any],
    live_table: LiveRoutingTable,
    security_gate: RoutingSecurityGate,
    catalog_seeds: dict[str, CatalogModelSeed],
    alias_to_catalog: dict[str, str],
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
        "completion" if is_completion_model(a.config for a, _, _ in baseline_entries) else "chat"
    )
    if not is_runtime_only:
        setattr(route, BASELINE_ENTRIES_ATTR, list(baseline_entries))
    seeds: list[CatalogRouteSeed] = []
    baseline_adapter_ids: set[int] = set()
    for adapter, weight, ep_id in baseline_entries:
        rid = route_id_for_adapter(adapter) or ep_id
        seeds.append(
            CatalogRouteSeed(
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
        ep_spec = spec_from_existing_adapter(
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
        catalog_seeds[canonical] = seed
        nimbus_cap = (
            router_params.get("cloud_max_input_tokens") if cfg_strategy == "nimbus" else None
        )
        security_gate.seed_baseline_model(
            canonical,
            aliases=aliases,
            required_role=seed.required_role,
            nimbus_active=(cfg_strategy == "nimbus"),
            cloud_max_input_tokens=int(nimbus_cap) if nimbus_cap is not None else None,
            allowed_route_ids=allowed_rids,
        )
    else:
        security_gate.seed_baseline_model(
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
        route_state_resolver=_detach_state_resolver(shared_router.route_state_resolver, canonical),
        disabled_provider_resolver=_detach_disabled_provider_resolver(
            shared_router.disabled_provider_resolver
        ),
        offload_policy_resolver=_detach_offload_resolver(
            shared_router.offload_policy_resolver, canonical
        ),
        dispatch_gate=security_gate,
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
        rw._dispatch_gate = security_gate
        live_table.set_routewise_state(canonical, rw.runtime_state)
    if hasattr(active_router, "_dispatch_gate"):
        active_router._dispatch_gate = security_gate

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
    with live_table._lock:
        live_table._bundles[canonical] = boot_bundle
        for alias in aliases:
            live_table._alias_to_canonical[alias] = canonical
            alias_to_catalog[alias] = canonical
    # Mirror boot_route back into shared_router.routes so inference paths
    # confirm identity with the seeded bundle before any DB reconcile runs.
    with shared_router._lock:
        shared_router.routes[canonical] = boot_route
        for alias in aliases:
            shared_router.routes[alias] = boot_route


def _seed_one_embedding_model(
    canonical: str,
    route: RouteConfig,
    aliases: tuple[str, ...],
    *,
    shared_router: FixedRouter,
    emb_adapters: Mapping[str, Any],
    boot_stamp: SnapshotStamp,
    baseline_adapters: list[Any],
    live_table: LiveRoutingTable,
    security_gate: RoutingSecurityGate,
    catalog_seeds: dict[str, CatalogModelSeed],
    alias_to_catalog: dict[str, str],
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
    seeds: list[CatalogRouteSeed] = []
    compiled_eps: list[CompiledEndpoint] = []
    for adapter, weight, ep_id in raw_entries:
        rid = route_id_for_adapter(adapter) or ep_id
        seeds.append(
            CatalogRouteSeed(
                route_id=rid,
                endpoint_id=ep_id,
                yaml_weight=float(weight),
                adapter=adapter,
            )
        )
        baseline_adapters.append(adapter)
        ep_spec = spec_from_existing_adapter(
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
    catalog_seeds[canonical] = seed
    security_gate.seed_baseline_model(
        canonical,
        aliases=aliases,
        required_role=seed.required_role,
        allowed_route_ids=frozenset(ep.spec.route_id for ep in compiled_eps),
    )
    emb_adapter = emb_adapters.get(canonical)
    if isinstance(emb_adapter, FallbackEmbeddingAdapter):
        emb_adapter._dispatch_gate = security_gate
        emb_adapter._model_id = canonical
    emb_boot_table = FixedRouter(
        health_registry=shared_router.endpoint_health_registry,
        weight_override_resolver=_detach_weight_resolver(
            shared_router.weight_override_resolver, canonical
        ),
        route_state_resolver=_detach_state_resolver(shared_router.route_state_resolver, canonical),
        disabled_provider_resolver=_detach_disabled_provider_resolver(
            shared_router.disabled_provider_resolver
        ),
        dispatch_gate=security_gate,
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
    with live_table._lock:
        live_table._bundles[canonical] = boot_bundle
        for alias in aliases:
            live_table._alias_to_canonical[alias] = canonical
            alias_to_catalog[alias] = canonical
    with shared_router._lock:
        shared_router.embedding_routes[canonical] = emb_boot_route
        for alias in aliases:
            shared_router.embedding_routes[alias] = emb_boot_route


def seed_from_services(
    services: Any,
    *,
    live_table: LiveRoutingTable,
    security_gate: RoutingSecurityGate,
    catalog_seeds: dict[str, CatalogModelSeed],
    alias_to_catalog: dict[str, str],
) -> None:
    """Capture initial boot catalog routes and publish boot bundles into ``LiveRoutingTable``."""
    shared_router = getattr(services, "router", None)
    if not isinstance(shared_router, FixedRouter):
        return
    registry = getattr(services, "model_router_registry", None)
    aliases_by_canonical: dict[str, list[str]] = {}
    for key, route in list(shared_router.routes.items()):
        canonical = route.canonical_model_id or (
            route.adapters[0][0].config.id if route.adapters else key
        )
        if key != canonical:
            aliases_by_canonical.setdefault(canonical, []).append(key)
            alias_to_catalog[key] = canonical
    for key, route in list(shared_router.embedding_routes.items()):
        canonical = route.canonical_model_id or (
            route.adapters[0][0].config.id if route.adapters else key
        )
        if key != canonical:
            aliases_by_canonical.setdefault(canonical, []).append(key)
            alias_to_catalog[key] = canonical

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
        existing = live_table.resolve(canonical)
        if existing is not None and existing.stamp.epoch != "boot":
            continue
        aliases = tuple(sorted(set(aliases_by_canonical.get(canonical, ()))))
        _seed_one_chat_model(
            canonical,
            route,
            aliases,
            shared_router=shared_router,
            registry=registry,
            boot_stamp=boot_stamp,
            baseline_adapters=baseline_adapters,
            live_table=live_table,
            security_gate=security_gate,
            catalog_seeds=catalog_seeds,
            alias_to_catalog=alias_to_catalog,
        )

    emb_adapters = getattr(services, "embedding_adapters", None) or {}
    for model_id, route in list(shared_router.embedding_routes.items()):
        canonical = route.canonical_model_id or (
            route.adapters[0][0].config.id if route.adapters else model_id
        )
        if model_id != canonical:
            continue
        existing = live_table.resolve(canonical)
        if existing is not None and existing.stamp.epoch != "boot":
            continue
        aliases = tuple(sorted(set(aliases_by_canonical.get(canonical, ()))))
        _seed_one_embedding_model(
            canonical,
            route,
            aliases,
            shared_router=shared_router,
            emb_adapters=emb_adapters,
            boot_stamp=boot_stamp,
            baseline_adapters=baseline_adapters,
            live_table=live_table,
            security_gate=security_gate,
            catalog_seeds=catalog_seeds,
            alias_to_catalog=alias_to_catalog,
        )

    if baseline_adapters:
        live_table.register_baseline_adapters(baseline_adapters)


def ensure_catalog_seed(
    services: Any,
    model_id: str,
    *,
    live_table: LiveRoutingTable,
    security_gate: RoutingSecurityGate,
    catalog_seeds: dict[str, CatalogModelSeed],
    alias_to_catalog: dict[str, str],
) -> None:
    """Capture an unseeded catalog route on ``services.router`` lazily before reconciling."""
    if (
        model_id in catalog_seeds
        or model_id in alias_to_catalog
        or live_table.resolve(model_id) is not None
        or security_gate.is_model_retired(model_id)
    ):
        return
    shared_router = getattr(services, "router", None)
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
                (getattr(a.config, "route_metadata", None) or {}).get("runtime_candidate") is True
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
                    if k != canonical and (r is route or (r.canonical_model_id or k) == canonical)
                )
            )
            registry = getattr(services, "model_router_registry", None)
            _seed_one_chat_model(
                canonical,
                route,
                aliases,
                shared_router=shared_router,
                registry=registry,
                boot_stamp=boot_stamp,
                baseline_adapters=baseline_adapters,
                live_table=live_table,
                security_gate=security_gate,
                catalog_seeds=catalog_seeds,
                alias_to_catalog=alias_to_catalog,
            )
            if baseline_adapters:
                live_table.register_baseline_adapters(baseline_adapters)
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
                if k != canonical and (r is emb_route or (r.canonical_model_id or k) == canonical)
            )
        )
        emb_adapters = getattr(services, "embedding_adapters", None) or {}
        _seed_one_embedding_model(
            canonical,
            emb_route,
            aliases,
            shared_router=shared_router,
            emb_adapters=emb_adapters,
            boot_stamp=boot_stamp,
            baseline_adapters=baseline_adapters,
            live_table=live_table,
            security_gate=security_gate,
            catalog_seeds=catalog_seeds,
            alias_to_catalog=alias_to_catalog,
        )
        if baseline_adapters:
            live_table.register_baseline_adapters(baseline_adapters)
