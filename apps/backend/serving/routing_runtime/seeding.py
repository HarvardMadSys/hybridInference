"""Boot-time catalog route seeding and immutable seed metadata for ``RoutingReconciler``."""

from __future__ import annotations

import contextlib
from collections.abc import Collection, Mapping, Sequence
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
    "CatalogModelInput",
    "CatalogModelSeed",
    "CatalogRouteSeed",
    "SingleModelOffloadPolicySource",
    "capture_catalog_inputs",
    "declared_capabilities_from_adapter",
    "ensure_catalog_seed",
    "seed_from_catalog_inputs",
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


@dataclass(frozen=True, slots=True)
class CatalogModelInput:
    """Explicit immutable boot-time catalog baseline input for one canonical model.

    Captured once from catalog registration at startup so boot seeding and lazy
    seeding never scrape mutable legacy mirror tables after initialization or
    resurrect deleted models.
    """

    model_id: str
    model_type: Literal["chat", "completion", "embedding"]
    aliases: tuple[str, ...]
    required_role: str
    configured_strategy: str
    router_params: Mapping[str, Any]
    baseline_entries: tuple[tuple[Any, float, str], ...]
    live_entries: tuple[tuple[Any, float, str], ...]
    active_pairs: tuple[tuple[Any, float], ...]
    capability_overrides: Mapping[str, Mapping[str, Any]]
    active_strategy: str
    initial_router: Any | None = None
    nimbus_params: Mapping[str, Any] | None = None
    embedding_adapter: Any | None = None
    is_runtime_only: bool = False
    published: bool = True
    nimbus_local_pending: bool = False
    nimbus_policy_blocked: bool = False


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
        if getattr(cfg, "reasoning_off_mode", "effort_none") != "effort_none":
            declared["reasoning_off_mode"] = cfg.reasoning_off_mode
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


def _entries_have_closed_adapter(
    entries: Sequence[tuple[Any, float, str]],
    baseline_entries: Sequence[tuple[Any, float, str]] = (),
    embedding_adapter: Any | None = None,
) -> bool:
    for adapter, _weight, _ep_id in (*entries, *baseline_entries):
        if getattr(adapter, "_routing_runtime_closed", False) is True:
            return True
    if embedding_adapter is not None:
        if getattr(embedding_adapter, "_routing_runtime_closed", False) is True:
            return True
        for child in (
            *(getattr(embedding_adapter, "_adapters", ()) or ()),
            *(getattr(embedding_adapter, "backends", ()) or ()),
        ):
            if getattr(child, "_routing_runtime_closed", False) is True:
                return True
    return False


def _is_retired_for_seeding(
    model_id: str,
    *,
    live_table: LiveRoutingTable,
    security_gate: RoutingSecurityGate,
    retired_models: Collection[str],
    retired_aliases: Collection[str] = (),
) -> bool:
    return (
        model_id in retired_models
        or model_id in retired_aliases
        or live_table.is_model_retired(model_id)
        or security_gate.is_model_retired(model_id)
    )


def _capture_chat_model_input(
    canonical: str,
    route: RouteConfig,
    aliases: tuple[str, ...],
    *,
    shared_router: FixedRouter,
    registry: Any | None,
    model_info: Any | None = None,
) -> CatalogModelInput:
    live_entries = tuple(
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
        ()
        if is_runtime_only
        else tuple(explicit_baseline if explicit_baseline is not None else live_entries)
    )
    model_type: Literal["chat", "completion"] = (
        "completion"
        if is_completion_model(a.config for a, _, _ in (baseline_entries or live_entries))
        else "chat"
    )
    role_for_route = route.required_role or ("admin" if route.admin_only else "free")
    route_cap_overrides = getattr(route, CAPABILITY_OVERRIDES_ATTR, None) or {}
    if model_info is not None and getattr(model_info, "router", None) is not None:
        cfg_strategy = str(model_info.router)
    elif registry is not None and callable(getattr(registry, "get_configured_router_name", None)):
        cfg_strategy = registry.get_configured_router_name(canonical)
    else:
        cfg_strategy = "fixed"
    if model_info is not None and getattr(model_info, "router_params", None) is not None:
        raw_params = model_info.router_params or {}
    else:
        raw_cfg = (
            registry._configs.get(canonical, {})
            if registry is not None and isinstance(getattr(registry, "_configs", None), dict)
            else {}
        )
        raw_params = raw_cfg.get("router_params") or {}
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
    initial_router = None if (reg_router is shared_router or reg_router is None) else reg_router
    nimbus_params = (
        registry.get_nimbus_params(canonical)
        if registry is not None
        and active_strategy == "nimbus"
        and callable(getattr(registry, "get_nimbus_params", None))
        else None
    )
    return CatalogModelInput(
        model_id=canonical,
        model_type=model_type,
        aliases=aliases,
        required_role=role_for_route,
        configured_strategy=cfg_strategy,
        router_params=freeze_value(raw_params),
        baseline_entries=baseline_entries,
        live_entries=live_entries,
        active_pairs=tuple(route.adapters),
        capability_overrides=freeze_value(dict(route_cap_overrides)),
        active_strategy=active_strategy,
        initial_router=initial_router,
        nimbus_params=freeze_value(nimbus_params) if nimbus_params is not None else None,
        embedding_adapter=None,
        is_runtime_only=is_runtime_only,
        published=bool(getattr(route, "published", True)),
        nimbus_local_pending=bool(getattr(route, "nimbus_local_pending", False)),
        nimbus_policy_blocked=bool(getattr(route, "nimbus_policy_blocked", False)),
    )


def _capture_embedding_model_input(
    canonical: str,
    route: RouteConfig,
    aliases: tuple[str, ...],
    *,
    emb_adapters: Mapping[str, Any],
) -> CatalogModelInput:
    raw_entries = tuple(
        getattr(route, BASELINE_ENTRIES_ATTR, None)
        or route.raw_adapters
        or [
            (adapter, weight, endpoint_id_for_adapter(adapter))
            for adapter, weight in route.adapters
        ]
    )
    role_for_route = route.required_role or ("admin" if route.admin_only else "free")
    return CatalogModelInput(
        model_id=canonical,
        model_type="embedding",
        aliases=aliases,
        required_role=role_for_route,
        configured_strategy="fixed",
        router_params=freeze_value({}),
        baseline_entries=raw_entries,
        live_entries=raw_entries,
        active_pairs=tuple((adapter, float(weight)) for adapter, weight, _ in raw_entries),
        capability_overrides=freeze_value({}),
        active_strategy="fixed",
        initial_router=None,
        nimbus_params=None,
        embedding_adapter=emb_adapters.get(canonical),
        is_runtime_only=False,
        published=bool(getattr(route, "published", True)),
        nimbus_local_pending=bool(getattr(route, "nimbus_local_pending", False)),
        nimbus_policy_blocked=bool(getattr(route, "nimbus_policy_blocked", False)),
    )


def capture_catalog_inputs(
    router: Any,
    *,
    embedding_adapters: Mapping[str, Any] | None = None,
    model_router_registry: Any | None = None,
    model_infos: Sequence[Any] | None = None,
) -> tuple[CatalogModelInput, ...]:
    """Capture explicit immutable ``CatalogModelInput`` entries from boot catalog registration."""
    if not isinstance(router, FixedRouter):
        return ()
    info_by_model: dict[str, Any] = {
        str(info.model_id): info for info in (model_infos or ()) if getattr(info, "model_id", None)
    }
    aliases_by_canonical: dict[str, list[str]] = {}
    for canonical, info in info_by_model.items():
        for alias in getattr(info, "aliases", ()) or ():
            if alias and alias != canonical:
                aliases_by_canonical.setdefault(canonical, []).append(str(alias))
    for key, route in list(router.routes.items()):
        canonical = route.canonical_model_id or (
            route.adapters[0][0].config.id if route.adapters else key
        )
        if key != canonical:
            aliases_by_canonical.setdefault(canonical, []).append(key)
    for key, route in list(router.embedding_routes.items()):
        canonical = route.canonical_model_id or (
            route.adapters[0][0].config.id if route.adapters else key
        )
        if key != canonical:
            aliases_by_canonical.setdefault(canonical, []).append(key)

    inputs: list[CatalogModelInput] = []
    for model_id, route in list(router.routes.items()):
        canonical = route.canonical_model_id or (
            route.adapters[0][0].config.id if route.adapters else model_id
        )
        if model_id != canonical:
            continue
        aliases = tuple(sorted(set(aliases_by_canonical.get(canonical, ()))))
        inputs.append(
            _capture_chat_model_input(
                canonical,
                route,
                aliases,
                shared_router=router,
                registry=model_router_registry,
                model_info=info_by_model.get(canonical),
            )
        )

    emb_map = embedding_adapters or {}
    for model_id, route in list(router.embedding_routes.items()):
        canonical = route.canonical_model_id or (
            route.adapters[0][0].config.id if route.adapters else model_id
        )
        if model_id != canonical:
            continue
        aliases = tuple(sorted(set(aliases_by_canonical.get(canonical, ()))))
        inputs.append(
            _capture_embedding_model_input(
                canonical,
                route,
                aliases,
                emb_adapters=emb_map,
            )
        )
    return tuple(inputs)


def _seed_one_chat_input(
    item: CatalogModelInput,
    *,
    shared_router: FixedRouter | None,
    boot_stamp: SnapshotStamp,
    baseline_adapters: list[Any],
    live_table: LiveRoutingTable,
    security_gate: RoutingSecurityGate,
    catalog_seeds: dict[str, CatalogModelSeed],
    alias_to_catalog: dict[str, str],
    reserved_canonicals: Collection[str] = (),
    embedding_adapters: dict[str, Any] | None = None,
) -> None:
    canonical = item.model_id
    aliases = item.aliases
    live_entries = list(item.live_entries)
    baseline_entries = list(item.baseline_entries)
    is_runtime_only = item.is_runtime_only
    model_type: Literal["chat", "completion"] = (
        "completion" if item.model_type == "completion" else "chat"
    )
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
    route_cap_overrides = {
        str(rid): dict(caps) for rid, caps in (item.capability_overrides or {}).items()
    }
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
    role_for_route = item.required_role or "free"
    allowed_rids = frozenset(ep.spec.route_id for ep in compiled_eps)
    with live_table._lock:
        owned_gate_aliases = tuple(
            alias
            for alias in aliases
            if alias not in reserved_canonicals
            and alias not in catalog_seeds
            and live_table._can_register_alias_locked(canonical, alias)
        )
    if not is_runtime_only:
        seed = CatalogModelSeed(
            model_id=canonical,
            model_type=model_type,
            aliases=aliases,
            required_role=role_for_route,
            configured_strategy=item.configured_strategy,
            router_params=item.router_params,
            routes=tuple(seeds),
        )
        catalog_seeds[canonical] = seed
        nimbus_cap = (
            item.router_params.get("cloud_max_input_tokens")
            if item.configured_strategy == "nimbus"
            else None
        )
        security_gate.seed_baseline_model(
            canonical,
            aliases=owned_gate_aliases,
            required_role=seed.required_role,
            nimbus_active=(item.configured_strategy == "nimbus"),
            cloud_max_input_tokens=int(nimbus_cap) if nimbus_cap is not None else None,
            allowed_route_ids=allowed_rids,
        )
    else:
        security_gate.seed_baseline_model(
            canonical,
            aliases=owned_gate_aliases,
            required_role=role_for_route,
            allowed_route_ids=allowed_rids,
        )

    boot_table = FixedRouter(
        health_registry=(
            shared_router.endpoint_health_registry if shared_router is not None else None
        ),
        weight_override_resolver=_detach_weight_resolver(
            shared_router.weight_override_resolver if shared_router is not None else None,
            canonical,
        ),
        route_state_resolver=_detach_state_resolver(
            shared_router.route_state_resolver if shared_router is not None else None,
            canonical,
        ),
        disabled_provider_resolver=_detach_disabled_provider_resolver(
            shared_router.disabled_provider_resolver if shared_router is not None else None
        ),
        offload_policy_resolver=_detach_offload_resolver(
            shared_router.offload_policy_resolver if shared_router is not None else None,
            canonical,
        ),
        dispatch_gate=security_gate,
        prefill_load=shared_router.prefill_load if shared_router is not None else None,
        affinity_owner=shared_router,
    )
    if shared_router is not None:
        boot_table.batch_route_resolver = getattr(shared_router, "batch_route_resolver", None)
    boot_route = RouteConfig(
        adapters=list(item.active_pairs),
        raw_adapters=live_entries,
        canonical_model_id=canonical,
        admin_only=(role_for_route == "admin"),
        required_role=role_for_route,
        published=item.published,
        nimbus_local_pending=item.nimbus_local_pending,
        nimbus_policy_blocked=item.nimbus_policy_blocked,
    )
    boot_table.routes[canonical] = boot_route
    for alias in aliases:
        boot_table.routes[alias] = boot_route
    setattr(boot_route, BASELINE_ENTRIES_ATTR, list(baseline_entries))
    boot_route._catalog_or_runtime_baseline_role = role_for_route
    if route_cap_overrides:
        setattr(boot_route, CAPABILITY_OVERRIDES_ATTR, dict(route_cap_overrides))

    if item.initial_router is None:
        active_router: Any = boot_table
    else:
        active_router = item.initial_router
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
        strategy=item.active_strategy,
        stamp=boot_stamp,
        endpoints=tuple(compiled_eps),
        route=boot_route,
        route_table=boot_table,
        router=active_router,
        nimbus_params=item.nimbus_params,
        capability_overrides=dict(route_cap_overrides),
        nimbus_local_pending=item.nimbus_local_pending,
    )
    if rw is not None:
        bind_lease = getattr(rw, "bind_bundle_lease_source", None)
        if callable(bind_lease):
            bind_lease(boot_bundle._try_acquire_active_lease)
    with live_table._lock:
        live_table._capture_running_loop_locked()
        previous = live_table._bundles.get(canonical)
        if previous is not None and previous is not boot_bundle:
            for old_alias in previous.aliases:
                if live_table._alias_to_canonical.get(old_alias) == canonical:
                    live_table._alias_to_canonical.pop(old_alias, None)
        live_table._retired_models.discard(canonical)
        live_table._alias_to_canonical.pop(canonical, None)
        alias_to_catalog.pop(canonical, None)
        live_table._bundles[canonical] = boot_bundle
        live_table._bump_model_generation_locked(canonical)
        for alias in aliases:
            if (
                alias not in reserved_canonicals
                and alias not in catalog_seeds
                and live_table._can_register_alias_locked(canonical, alias)
            ):
                live_table._alias_to_canonical[alias] = canonical
                if not is_runtime_only:
                    alias_to_catalog[alias] = canonical
        if previous is not None and previous is not boot_bundle:
            live_table._retiring_bundles.add(previous)
            previous.mark_retired(live_table._on_bundle_drained)
    if shared_router is not None:
        with shared_router._lock:
            shared_router.embedding_routes.pop(canonical, None)
            shared_router.routes[canonical] = boot_route
            for alias in aliases:
                if live_table._alias_to_canonical.get(alias) == canonical:
                    shared_router.routes[alias] = boot_route
    if isinstance(embedding_adapters, dict):
        embedding_adapters.pop(canonical, None)


def _seed_one_embedding_input(
    item: CatalogModelInput,
    *,
    shared_router: FixedRouter | None,
    boot_stamp: SnapshotStamp,
    baseline_adapters: list[Any],
    live_table: LiveRoutingTable,
    security_gate: RoutingSecurityGate,
    catalog_seeds: dict[str, CatalogModelSeed],
    alias_to_catalog: dict[str, str],
    reserved_canonicals: Collection[str] = (),
    embedding_adapters: dict[str, Any] | None = None,
) -> None:
    canonical = item.model_id
    aliases = item.aliases
    raw_entries = list(item.baseline_entries)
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
    role_for_route = item.required_role or "free"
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
    with live_table._lock:
        owned_gate_aliases = tuple(
            alias
            for alias in aliases
            if alias not in reserved_canonicals
            and alias not in catalog_seeds
            and live_table._can_register_alias_locked(canonical, alias)
        )
    security_gate.seed_baseline_model(
        canonical,
        aliases=owned_gate_aliases,
        required_role=seed.required_role,
        allowed_route_ids=frozenset(ep.spec.route_id for ep in compiled_eps),
    )
    emb_adapter = item.embedding_adapter
    if isinstance(emb_adapter, FallbackEmbeddingAdapter):
        emb_adapter._dispatch_gate = security_gate
        emb_adapter._model_id = canonical
    emb_boot_table = FixedRouter(
        health_registry=(
            shared_router.endpoint_health_registry if shared_router is not None else None
        ),
        weight_override_resolver=_detach_weight_resolver(
            shared_router.weight_override_resolver if shared_router is not None else None,
            canonical,
        ),
        route_state_resolver=_detach_state_resolver(
            shared_router.route_state_resolver if shared_router is not None else None,
            canonical,
        ),
        disabled_provider_resolver=_detach_disabled_provider_resolver(
            shared_router.disabled_provider_resolver if shared_router is not None else None
        ),
        dispatch_gate=security_gate,
    )
    if shared_router is not None:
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
    emb_boot_route.published = item.published
    emb_boot_route.nimbus_local_pending = item.nimbus_local_pending
    emb_boot_route.nimbus_policy_blocked = item.nimbus_policy_blocked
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
        nimbus_local_pending=item.nimbus_local_pending,
    )
    with live_table._lock:
        live_table._capture_running_loop_locked()
        previous = live_table._bundles.get(canonical)
        if previous is not None and previous is not boot_bundle:
            for old_alias in previous.aliases:
                if live_table._alias_to_canonical.get(old_alias) == canonical:
                    live_table._alias_to_canonical.pop(old_alias, None)
        live_table._retired_models.discard(canonical)
        live_table._alias_to_canonical.pop(canonical, None)
        alias_to_catalog.pop(canonical, None)
        live_table._bundles[canonical] = boot_bundle
        live_table._bump_model_generation_locked(canonical)
        for alias in aliases:
            if (
                alias not in reserved_canonicals
                and alias not in catalog_seeds
                and live_table._can_register_alias_locked(canonical, alias)
            ):
                live_table._alias_to_canonical[alias] = canonical
                alias_to_catalog[alias] = canonical
        if previous is not None and previous is not boot_bundle:
            live_table._retiring_bundles.add(previous)
            previous.mark_retired(live_table._on_bundle_drained)
    if shared_router is not None:
        with shared_router._lock:
            shared_router.routes.pop(canonical, None)
            shared_router.embedding_routes[canonical] = emb_boot_route
            for alias in aliases:
                if live_table._alias_to_canonical.get(alias) == canonical:
                    shared_router.embedding_routes[alias] = emb_boot_route
    if isinstance(embedding_adapters, dict) and emb_adapter is not None:
        embedding_adapters[canonical] = emb_adapter
        for alias in aliases:
            if live_table._alias_to_canonical.get(alias) == canonical:
                embedding_adapters[alias] = emb_adapter


def seed_from_catalog_inputs(
    inputs: Sequence[CatalogModelInput],
    *,
    shared_router: FixedRouter | None,
    live_table: LiveRoutingTable,
    security_gate: RoutingSecurityGate,
    catalog_seeds: dict[str, CatalogModelSeed],
    alias_to_catalog: dict[str, str],
    retired_models: Collection[str] = (),
    retired_aliases: Collection[str] = (),
    embedding_adapters: dict[str, Any] | None = None,
    extra_reserved_canonicals: Collection[str] = (),
) -> None:
    """Publish boot bundles into ``LiveRoutingTable`` from explicit ``CatalogModelInput`` items."""
    boot_stamp = SnapshotStamp(
        epoch="boot",
        model_revision=0,
        provider_revision=0,
        routewise_defaults_revision=0,
    )
    baseline_adapters: list[Any] = []
    batch_canonicals = frozenset(
        (
            *(
                item.model_id
                for item in inputs
                if not _is_retired_for_seeding(
                    item.model_id,
                    live_table=live_table,
                    security_gate=security_gate,
                    retired_models=retired_models,
                    retired_aliases=retired_aliases,
                )
            ),
            *extra_reserved_canonicals,
        )
    )
    for item in inputs:
        canonical = item.model_id
        if _is_retired_for_seeding(
            canonical,
            live_table=live_table,
            security_gate=security_gate,
            retired_models=retired_models,
            retired_aliases=retired_aliases,
        ):
            continue
        if _entries_have_closed_adapter(
            item.live_entries, item.baseline_entries, item.embedding_adapter
        ):
            continue
        existing = live_table.resolve(canonical)
        if existing is not None and (existing.stamp.epoch != "boot" or canonical in catalog_seeds):
            continue
        if item.model_type == "embedding":
            _seed_one_embedding_input(
                item,
                shared_router=shared_router,
                boot_stamp=boot_stamp,
                baseline_adapters=baseline_adapters,
                live_table=live_table,
                security_gate=security_gate,
                catalog_seeds=catalog_seeds,
                alias_to_catalog=alias_to_catalog,
                reserved_canonicals=batch_canonicals,
                embedding_adapters=embedding_adapters,
            )
        else:
            _seed_one_chat_input(
                item,
                shared_router=shared_router,
                boot_stamp=boot_stamp,
                baseline_adapters=baseline_adapters,
                live_table=live_table,
                security_gate=security_gate,
                catalog_seeds=catalog_seeds,
                alias_to_catalog=alias_to_catalog,
                reserved_canonicals=batch_canonicals,
                embedding_adapters=embedding_adapters,
            )
    if baseline_adapters:
        live_table.register_baseline_adapters(baseline_adapters)


def seed_from_services(
    services: Any,
    *,
    live_table: LiveRoutingTable,
    security_gate: RoutingSecurityGate,
    catalog_seeds: dict[str, CatalogModelSeed],
    alias_to_catalog: dict[str, str],
    retired_models: Collection[str] = (),
    retired_aliases: Collection[str] = (),
) -> None:
    """Capture initial boot catalog routes and publish boot bundles into ``LiveRoutingTable``."""
    shared_router = getattr(services, "router", None)
    if not isinstance(shared_router, FixedRouter):
        return
    registry = getattr(services, "model_router_registry", None)
    emb_adapters = getattr(services, "embedding_adapters", None)
    inputs = capture_catalog_inputs(
        shared_router,
        embedding_adapters=emb_adapters or {},
        model_router_registry=registry,
    )
    seed_from_catalog_inputs(
        inputs,
        shared_router=shared_router,
        live_table=live_table,
        security_gate=security_gate,
        catalog_seeds=catalog_seeds,
        alias_to_catalog=alias_to_catalog,
        retired_models=retired_models,
        retired_aliases=retired_aliases,
        embedding_adapters=emb_adapters if isinstance(emb_adapters, dict) else None,
    )


def ensure_catalog_seed(
    services: Any,
    model_id: str,
    *,
    live_table: LiveRoutingTable,
    security_gate: RoutingSecurityGate,
    catalog_seeds: dict[str, CatalogModelSeed],
    alias_to_catalog: dict[str, str],
    retired_models: Collection[str] = (),
    retired_aliases: Collection[str] = (),
) -> None:
    """Capture an unseeded catalog route on ``services.router`` lazily before reconciling."""
    with live_table._lock:
        already_published = model_id in live_table._bundles
    if (
        model_id in catalog_seeds
        or already_published
        or _is_retired_for_seeding(
            model_id,
            live_table=live_table,
            security_gate=security_gate,
            retired_models=retired_models,
            retired_aliases=retired_aliases,
        )
    ):
        return
    shared_router = getattr(services, "router", None)
    if not isinstance(shared_router, FixedRouter):
        return

    route = shared_router.routes.get(model_id)
    if route is not None:
        canonical = route.canonical_model_id or (
            route.adapters[0][0].config.id if route.adapters else model_id
        )
        with live_table._lock:
            canonical_published = canonical in live_table._bundles
        if (
            canonical in catalog_seeds
            or canonical_published
            or _is_retired_for_seeding(
                canonical,
                live_table=live_table,
                security_gate=security_gate,
                retired_models=retired_models,
                retired_aliases=retired_aliases,
            )
        ):
            return
        aliases = tuple(
            sorted(
                k
                for k, r in list(shared_router.routes.items())
                if k != canonical and (r is route or (r.canonical_model_id or k) == canonical)
            )
        )
        registry = getattr(services, "model_router_registry", None)
        item = _capture_chat_model_input(
            canonical,
            route,
            aliases,
            shared_router=shared_router,
            registry=registry,
        )
        if not item.is_runtime_only:
            seed_from_catalog_inputs(
                (item,),
                shared_router=shared_router,
                live_table=live_table,
                security_gate=security_gate,
                catalog_seeds=catalog_seeds,
                alias_to_catalog=alias_to_catalog,
                retired_models=retired_models,
                retired_aliases=retired_aliases,
            )
        return

    emb_route = shared_router.embedding_routes.get(model_id)
    if emb_route is not None:
        canonical = emb_route.canonical_model_id or (
            emb_route.adapters[0][0].config.id if emb_route.adapters else model_id
        )
        with live_table._lock:
            canonical_published = canonical in live_table._bundles
        if (
            canonical in catalog_seeds
            or canonical_published
            or _is_retired_for_seeding(
                canonical,
                live_table=live_table,
                security_gate=security_gate,
                retired_models=retired_models,
                retired_aliases=retired_aliases,
            )
        ):
            return
        aliases = tuple(
            sorted(
                k
                for k, r in list(shared_router.embedding_routes.items())
                if k != canonical and (r is emb_route or (r.canonical_model_id or k) == canonical)
            )
        )
        emb_adapters = getattr(services, "embedding_adapters", None) or {}
        item = _capture_embedding_model_input(
            canonical,
            emb_route,
            aliases,
            emb_adapters=emb_adapters,
        )
        seed_from_catalog_inputs(
            (item,),
            shared_router=shared_router,
            live_table=live_table,
            security_gate=security_gate,
            catalog_seeds=catalog_seeds,
            alias_to_catalog=alias_to_catalog,
            retired_models=retired_models,
            retired_aliases=retired_aliases,
        )
