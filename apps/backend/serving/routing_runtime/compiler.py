"""Offline bundle compilation, validation-table assembly, and router construction."""

from __future__ import annotations

import contextlib
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal

from llm_nimbus.manager.contract import managed_id

from routing.dependencies import RouterBuildDependencies
from routing.observability import noop_task_tracker
from routing.routers import FixedRouter, RouteConfig
from routing.strategies import validate_router_config
from serving.adapters import provider_registry
from serving.adapters.upstream_limiter import resolve_deployment_classification
from serving.admin.provider_quotas import resolve_serving_quota_fetcher
from serving.config import nimbus_catalog, nimbus_instances, nimbus_routes
from serving.config.settings import VALID_ROLES
from serving.observability import detached_tasks
from serving.servers.embedding_fallback import FallbackEmbeddingAdapter
from serving.servers.registry import _make_adapter, _make_provider_id
from serving.servers.routewise_compat import (
    ROUTEWISE_AVAILABLE,
    RouteWiseRouter,
    routewise_router_for,
)
from serving.utils.logging import get_logger
from serving.utils.workers import configured_worker_count

from . import specs as runtime_specs
from .bundle import (
    LiveRoutingTable,
    PublishedModelBundle,
    close_exclusive_adapter,
)
from .credentials import (
    ProviderKeyRows,
    ResolvedCredentials,
    adapter_sends_no_key,
    load_unsynced_provider,
    resolve_route_credentials,
    stage_provider_credential_state,
)
from .errors import (
    BaseUrlNotResolvedError,
    RoutesNotResolvedError,
    RoutingBadRequestError,
    RoutingConflictError,
    RoutingRuntimeError,
    RoutingUnavailableError,
    RoutingValidationError,
    StoredRouteUnbuildableError,
)
from .provider_specs import (
    PROVIDER_TARGETS,
    ProviderTarget,
    normalize_openrouter_sort,
    primary_provider_for_target,
    same_upstream_target,
    target_for_provider,
)
from .seeding import (
    CatalogModelSeed,
    CatalogRouteSeed,
    SingleModelOffloadPolicySource,
    declared_capabilities_from_adapter,
    spec_from_existing_adapter,
)
from .snapshot import (
    MODEL_ROUTER_STRATEGIES,
    RoutingModelSnapshot,
    candidate_restore_sort_key,
    candidate_row_args,
    freeze_value,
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
from .view import RemovedRouteRecord

if TYPE_CHECKING:
    from routing.offload import OffloadPolicy

    from .fence import RoutingSecurityGate

logger = get_logger(__name__)

__all__ = [
    "compile_candidate_bundle_with_creds",
    "compile_validation_table",
    "discard_unused_adapters",
    "preflight_proposed_snapshot",
    "preserved_openrouter_pricing_from_prior",
    "runtime_route_ids_for_target",
    "without_unusable_strategy",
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
            "reasoning_off_mode",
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


def runtime_route_ids_for_target(
    *,
    model_id: str,
    target: ProviderTarget,
    base_url: str,
    route_id: str | None,
    endpoint_id: str | None,
) -> tuple[str, str]:
    """Validate or mint the ``(route_id, endpoint_id)`` pair for a runtime candidate."""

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


def preserved_openrouter_pricing_from_prior(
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
    if adapter_sends_no_key(prior_adapter):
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
    return declared_capabilities_from_adapter(prior_adapter) == thaw_value(ep_spec.capabilities)


def discard_unused_adapters(
    created: Sequence[tuple[Any, str]],
    *,
    live_table: LiveRoutingTable | None = None,
) -> None:
    """Close and unregister adapters created during a discarded or failed compile."""
    for adapter, key_prov in created:
        if live_table is not None:
            live_table.close_adapter(adapter, key_prov or None)
        else:
            close_exclusive_adapter(adapter, key_prov or None)


def _existing_adapters_by_route_and_fp(
    services: Any,
    live_table: LiveRoutingTable,
    canonical_id: str,
) -> tuple[dict[str, tuple[Any, float, str]], dict[str, Any]]:
    _ = services
    live_by_route: dict[str, tuple[Any, float, str]] = {}
    by_fp: dict[str, Any] = {}
    current_bundle = live_table.resolve(canonical_id)
    if current_bundle is not None:
        for ep in current_bundle.endpoints:
            live_by_route[ep.spec.route_id] = (
                ep.adapter,
                ep.spec.weight,
                ep.spec.endpoint_id,
            )
            if ep.fingerprint:
                by_fp[ep.fingerprint] = ep.adapter
    return live_by_route, by_fp


def _compile_with_credentials(
    ep_spec: EndpointSpec,
    *,
    creds: ResolvedCredentials,
    strategy: str,
    remote_routewise: bool,
    expected_model_type: str,
    existing_by_fp: Mapping[str, Any],
    template_config: Any | None,
    adapter_factory: Callable[[str, dict[str, Any]], Any],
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
        adapter_factory=adapter_factory,
    )
    if creds.withhold_inactive_from is not None:
        pool = getattr(comp.adapter, "_key_pool", None)
        if pool is None:
            raise RoutingConflictError("Provider key is disabled")
        for k in pool.snapshot_keys():
            if k not in creds.withhold_inactive_from:
                pool.remove_key(k)
    return comp


@dataclass
class _CompileContext:
    """Shared inputs and mutable accumulators for compiling one model bundle."""

    snapshot: RoutingModelSnapshot
    services: Any
    live_table: LiveRoutingTable
    security_gate: RoutingSecurityGate
    op_store: Any
    model_id: str
    seed: CatalogModelSeed | None
    is_runtime: bool
    active_nimbus: Mapping[str, Any] | None
    model_type: Literal["chat", "completion", "embedding"]
    required_role: str
    aliases: tuple[str, ...]
    effective_strategy: str
    offload_policy: OffloadPolicy | None
    configured_rw_params: dict[str, Any]
    router_nimbus_params: dict[str, Any] | None
    registry_nimbus_params: dict[str, Any] | None
    remote_routewise: bool
    cap_overrides: dict[str, dict[str, Any]]
    live_by_route: dict[str, tuple[Any, float, str]]
    existing_by_fp: dict[str, Any]
    strict: bool
    required_set: frozenset[str]
    validate_calibration: bool
    openrouter_payload_fetcher: Any | None
    adapter_factory: Callable[[str, dict[str, Any]], Any]
    load_provider_fn: Callable[[Any, str], Awaitable[None]]
    resolve_credentials_fn: Callable[..., Awaitable[ResolvedCredentials]]
    key_rows: dict[str, ProviderKeyRows] = field(default_factory=dict)
    newly_created: list[tuple[Any, str]] = field(default_factory=list)
    unresolved: list[tuple[str, Any]] = field(default_factory=list)
    staged_creds: list[ResolvedCredentials] = field(default_factory=list)
    empty_pool_on_commit: list[Any] = field(default_factory=list)
    config_compiled: dict[str, CompiledEndpoint] = field(default_factory=dict)
    config_order: list[str] = field(default_factory=list)
    pending_configs: list[tuple[CatalogRouteSeed, Mapping[str, Any]]] = field(default_factory=list)
    candidate_compiled: dict[str, CompiledEndpoint] = field(default_factory=dict)

    def occupied_ids(self, excluding_route_id: str | None = None) -> set[str]:
        taken: set[str] = set()
        for rid, comp in self.config_compiled.items():
            if rid != excluding_route_id:
                taken.add(comp.spec.route_id)
                taken.add(comp.spec.endpoint_id)
        for r_seed, _row in self.pending_configs:
            if r_seed.route_id != excluding_route_id:
                taken.add(r_seed.route_id)
                taken.add(r_seed.endpoint_id)
        for rid, comp in self.candidate_compiled.items():
            if rid != excluding_route_id:
                taken.add(comp.spec.route_id)
                taken.add(comp.spec.endpoint_id)
        return taken


def _compile_catalog_entries(ctx: _CompileContext) -> None:
    assert ctx.seed is not None
    nimbus_doc = None

    for r_seed in ctx.seed.routes:
        st = ctx.snapshot.route_states.get((ctx.model_id, r_seed.route_id))
        if st is not None and st.removed:
            continue
        ctx.config_order.append(r_seed.route_id)
        override_row = ctx.snapshot.configs.get(r_seed.route_id)
        cap_ov = ctx.cap_overrides.get(r_seed.route_id)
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
                    r_seed.adapter.config.max_output_length = int(base_caps["max_output_length"])
                    r_seed.adapter.config.token_limits_declared = base_lim_decl
                    r_seed.adapter.config.input_modalities = list(base_caps["input_modalities"])
                    r_seed.adapter.config.supports_tools = bool(base_caps["supports_tools"])
                    forwards = getattr(r_seed.adapter, "forwards_reasoning_effort", False)
                    r_seed.adapter.config.reasoning_effort_map = (
                        dict(base_caps.get("reasoning_effort_map") or {}) if forwards else {}
                    )
                    r_seed.adapter.config.reasoning_off_mode = base_caps.get(
                        "reasoning_off_mode", "effort_none"
                    )
                    r_seed.adapter.config.route_metadata = restored_meta
            validate_route_for_strategy(
                r_seed.adapter,
                ctx.effective_strategy,
                nimbus_routewise=ctx.remote_routewise,
                expected_model_type=ctx.model_type,
            )
            ep_spec = spec_from_existing_adapter(
                model_id=ctx.model_id,
                model_type=ctx.model_type,
                route_id=r_seed.route_id,
                endpoint_id=r_seed.endpoint_id,
                weight=r_seed.yaml_weight,
                adapter=r_seed.adapter,
                origin="catalog",
                disabled=is_disabled,
            )
            ctx.config_compiled[r_seed.route_id] = CompiledEndpoint(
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
            ep_spec = spec_from_existing_adapter(
                model_id=ctx.model_id,
                model_type=ctx.model_type,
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
                strategy=ctx.effective_strategy,
                remote_routewise=ctx.remote_routewise,
                expected_model_type=ctx.model_type,
                existing_by_fingerprint=ctx.existing_by_fp,
                api_key=api_key,
                api_keys=api_keys,
                template_config=base_cfg,
                adapter_factory=ctx.adapter_factory,
            )
            if not comp.reused:
                ctx.newly_created.append((comp.adapter, key_prov))
            ctx.config_compiled[r_seed.route_id] = comp
        else:
            assert override_row is not None
            instance_id = managed_id(getattr(r_seed.adapter.config, "admission_lease_socket", None))
            if instance_id:
                try:
                    if nimbus_doc is None:
                        nimbus_doc = nimbus_instances.decode_document(
                            ctx.snapshot.settings.get(nimbus_instances.SETTING_KEY)
                        )
                    nimbus_catalog.validate_target(
                        instance_id,
                        str(override_row["base_url"]),
                        nimbus_doc,
                    )
                except ValueError as exc:
                    if ctx.strict or r_seed.route_id in ctx.required_set:
                        raise RoutingValidationError(str(exc)) from exc
                    logger.warning(
                        "Skipping invalid managed Nimbus target override for model=%s route=%s: %s",
                        ctx.model_id,
                        r_seed.route_id,
                        exc,
                    )
                    ep_spec = spec_from_existing_adapter(
                        model_id=ctx.model_id,
                        model_type=ctx.model_type,
                        route_id=r_seed.route_id,
                        endpoint_id=r_seed.endpoint_id,
                        weight=r_seed.yaml_weight,
                        adapter=r_seed.adapter,
                        origin="catalog",
                        disabled=is_disabled,
                    )
                    ctx.config_compiled[r_seed.route_id] = CompiledEndpoint(
                        spec=ep_spec,
                        fingerprint=ep_spec.adapter_fingerprint(),
                        adapter=r_seed.adapter,
                        reused=True,
                    )
                    continue
            ctx.pending_configs.append((r_seed, override_row))


async def _compile_runtime_candidate_entries(
    ctx: _CompileContext,
    sorted_candidates: Sequence[Mapping[str, Any]],
    template_config: Any | None,
) -> Any | None:
    for idx, row in enumerate(sorted_candidates):
        args = candidate_row_args(row)
        route_id = args["route_id"]
        st = ctx.snapshot.route_states.get((ctx.model_id, route_id))
        is_disabled = bool(st is not None and st.disabled)
        try:
            await ctx.load_provider_fn(ctx.op_store, args["upstream_provider"])
            target = target_for_provider(args["upstream_provider"])
            validate_create_route_type_for_provider(args["route_type"], args["upstream_provider"])
            validate_resource_route_target(args["route_type"], target)
            openrouter_sort = normalize_openrouter_sort(
                primary_provider_for_target(target),
                args["openrouter_sort"],
            )
            route_strict = ctx.strict or route_id in ctx.required_set
            cleaned_url = await _validate_url(args["base_url"], rebuilt=not route_strict)
            validate_base_url_for_target(target, cleaned_url)
            runtime_specs.refuse_openrouter_pin_elsewhere(target, cleaned_url)

            cand_rid, cand_epid = runtime_route_ids_for_target(
                model_id=ctx.model_id,
                target=target,
                base_url=cleaned_url,
                route_id=route_id,
                endpoint_id=args["endpoint_id"],
            )
            taken = ctx.occupied_ids(cand_rid)
            if cand_rid in taken or cand_epid in taken:
                raise RoutingConflictError(
                    f"another route of model {ctx.model_id!r} already uses {cand_epid!r}"
                )

            pricing: dict[str, str] | None = None
            if ctx.is_runtime and (idx == 0 or template_config is None):
                pricing = normalize_runtime_model_pricing(row.get("pricing"))
            elif row.get("pricing") is not None:
                with contextlib.suppress(ValueError):
                    pricing = normalize_runtime_model_pricing(row.get("pricing"))

            route_strict = route_strict or cand_rid in ctx.required_set
            (
                or_ep_pricing,
                pinned_or_provider,
                or_fetch_error,
            ) = await resolve_openrouter_endpoint_pricing_with_status(
                provider_model_id=args["provider_model_id"].strip(),
                target=target,
                fetcher=ctx.openrouter_payload_fetcher,
            )
            if (
                or_ep_pricing is None
                and pinned_or_provider is not None
                and or_fetch_error is not None
            ):
                prior_or = ctx.live_by_route.get(cand_rid) or ctx.live_by_route.get(route_id)
                or_ep_pricing = preserved_openrouter_pricing_from_prior(
                    prior_or,
                    target=target,
                    cleaned_url=cleaned_url,
                    provider_model_id=args["provider_model_id"].strip(),
                    pinned_provider=pinned_or_provider,
                )
                retry_set = getattr(ctx.services, "routing_retry_models", None)
                if isinstance(retry_set, set) and or_fetch_error.retryable:
                    retry_set.add(ctx.model_id)
            ep_spec = EndpointSpec(
                model_id=ctx.model_id,
                route_id=cand_rid,
                endpoint_id=cand_epid,
                origin="runtime_candidate",
                model_type=ctx.model_type,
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
                capability_override=ctx.cap_overrides.get(cand_rid),
                pricing=pricing,
                openrouter_endpoint_pricing=or_ep_pricing,
            )
            try:
                creds = await ctx.resolve_credentials_fn(
                    ctx.op_store,
                    key_provider=target.key_provider,
                    api_key_id=args["api_key_id"],
                    restoring=not route_strict,
                    bound_db_key_ids=ctx.snapshot.bound_db_key_ids,
                    key_rows=ctx.key_rows,
                )
            except (RoutingValidationError, RoutingBadRequestError):
                prior = ctx.live_by_route.get(cand_rid) if not route_strict else None
                if prior is None or not _prior_matches_base_spec(prior[0], prior[2], ep_spec):
                    raise
                validate_route_for_strategy(
                    prior[0],
                    ctx.effective_strategy,
                    nimbus_routewise=ctx.remote_routewise,
                    expected_model_type=ctx.model_type,
                )
                validate_hidden_reasoning(prior[0])
                ctx.empty_pool_on_commit.append(prior[0])
                comp = CompiledEndpoint(
                    spec=ep_spec,
                    fingerprint=ep_spec.adapter_fingerprint(),
                    adapter=prior[0],
                    reused=True,
                )
            else:
                ctx.staged_creds.append(creds)
                comp = _compile_with_credentials(
                    ep_spec,
                    creds=creds,
                    strategy=ctx.effective_strategy,
                    remote_routewise=ctx.remote_routewise,
                    expected_model_type=ctx.model_type,
                    existing_by_fp=ctx.existing_by_fp,
                    template_config=template_config,
                    adapter_factory=ctx.adapter_factory,
                )
                if not comp.reused:
                    ctx.newly_created.append((comp.adapter, target.key_provider))
            if ctx.is_runtime and template_config is None:
                template_config = comp.adapter.config
            ctx.candidate_compiled[cand_rid] = comp
        except BaseUrlNotResolvedError as exc:
            if ctx.strict or route_id in ctx.required_set:
                raise
            ctx.unresolved.append((route_id, exc))
            prior = ctx.live_by_route.get(route_id)
            if prior is not None:
                prior_adapter, prior_w, prior_epid = prior
                if prior_epid not in ctx.occupied_ids(route_id):
                    ep_spec = spec_from_existing_adapter(
                        model_id=ctx.model_id,
                        model_type=ctx.model_type,
                        route_id=route_id,
                        endpoint_id=prior_epid,
                        weight=prior_w,
                        adapter=prior_adapter,
                        origin="runtime_candidate",
                        disabled=is_disabled,
                    )
                    ctx.candidate_compiled[route_id] = CompiledEndpoint(
                        spec=ep_spec,
                        fingerprint=ep_spec.adapter_fingerprint(),
                        adapter=prior_adapter,
                        reused=True,
                    )
            continue
        except Exception as exc:
            if not _is_unbuildable_route_error(exc):
                raise
            if route_id in ctx.required_set:
                raise
            if ctx.strict:
                raise StoredRouteUnbuildableError(route_id, exc) from exc
            logger.warning(
                "Skipping unbuildable runtime candidate for model=%s route_id=%s: %s",
                ctx.model_id,
                route_id,
                exc,
            )
            continue
    return template_config


async def _compile_pending_config_overrides(ctx: _CompileContext) -> None:
    while ctx.pending_configs:
        r_seed, row = ctx.pending_configs.pop(0)
        route_id = r_seed.route_id
        st = ctx.snapshot.route_states.get((ctx.model_id, route_id))
        is_disabled = bool(st is not None and st.disabled)
        route_strict = ctx.strict or route_id in ctx.required_set
        try:
            upstream_provider = str(row["provider"])
            await ctx.load_provider_fn(ctx.op_store, upstream_provider)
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
                runtime_specs.refuse_openrouter_pin_elsewhere(target, cleaned_url)
            else:
                cleaned_url = await _validate_url(raw_url, rebuilt=not route_strict)
                validate_base_url_for_target(target, cleaned_url)
                runtime_specs.refuse_openrouter_pin_elsewhere(target, cleaned_url)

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
                    else _make_provider_id(ctx.model_id, target.kind, cleaned_url)
                )
            )
            if new_ep_id in ctx.occupied_ids(route_id):
                raise RoutingConflictError(
                    f"another route of model {ctx.model_id!r} already uses endpoint id {new_ep_id!r}"
                )

            override_pm_id = str(
                row.get("provider_model_id")
                or getattr(base_cfg, "provider_model_id", None)
                or ctx.model_id
            ).strip()
            (
                or_ep_pricing,
                pinned_or_provider,
                or_fetch_error,
            ) = await resolve_openrouter_endpoint_pricing_with_status(
                provider_model_id=override_pm_id,
                target=target,
                fetcher=ctx.openrouter_payload_fetcher,
            )
            if (
                or_ep_pricing is None
                and pinned_or_provider is not None
                and or_fetch_error is not None
            ):
                or_ep_pricing = preserved_openrouter_pricing_from_prior(
                    ctx.live_by_route.get(route_id),
                    target=target,
                    cleaned_url=cleaned_url,
                    provider_model_id=override_pm_id,
                    pinned_provider=pinned_or_provider,
                )
                retry_set = getattr(ctx.services, "routing_retry_models", None)
                if isinstance(retry_set, set) and or_fetch_error.retryable:
                    retry_set.add(ctx.model_id)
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
                model_id=ctx.model_id,
                route_id=route_id,
                endpoint_id=new_ep_id,
                origin="catalog_override",
                model_type=ctx.model_type,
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
                capability_override=ctx.cap_overrides.get(route_id),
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
                creds = await ctx.resolve_credentials_fn(
                    ctx.op_store,
                    key_provider=target.key_provider,
                    api_key_id=row.get("api_key_id"),
                    restoring=not route_strict,
                    bound_db_key_ids=ctx.snapshot.bound_db_key_ids,
                    key_rows=ctx.key_rows,
                )
            except (RoutingValidationError, RoutingBadRequestError):
                prior = ctx.live_by_route.get(route_id) if not route_strict else None
                if (
                    prior is None
                    or prior[0] is r_seed.adapter
                    or not _prior_matches_base_spec(prior[0], prior[2], ep_spec)
                ):
                    raise
                validate_route_for_strategy(
                    prior[0],
                    ctx.effective_strategy,
                    nimbus_routewise=ctx.remote_routewise,
                    expected_model_type=ctx.model_type,
                )
                validate_hidden_reasoning(prior[0])
                ctx.empty_pool_on_commit.append(prior[0])
                comp = CompiledEndpoint(
                    spec=ep_spec,
                    fingerprint=ep_spec.adapter_fingerprint(),
                    adapter=prior[0],
                    reused=True,
                )
            else:
                ctx.staged_creds.append(creds)
                comp = _compile_with_credentials(
                    ep_spec,
                    creds=creds,
                    strategy=ctx.effective_strategy,
                    remote_routewise=ctx.remote_routewise,
                    expected_model_type=ctx.model_type,
                    existing_by_fp=ctx.existing_by_fp,
                    template_config=base_cfg,
                    adapter_factory=ctx.adapter_factory,
                )
                if not comp.reused:
                    ctx.newly_created.append((comp.adapter, target.key_provider))
            ctx.config_compiled[route_id] = comp
        except BaseUrlNotResolvedError as exc:
            if ctx.strict or route_id in ctx.required_set:
                raise
            ctx.unresolved.append((route_id, exc))
            # The earlier target stands in for the moved one, whose weight is stored
            # under an endpoint id of its own: a weight of zero there holds here too.
            moved_id = _make_provider_id(ctx.model_id, target.kind, raw_url)
            parked = ctx.snapshot.weight_overrides.get(moved_id) == 0
            weight = 0.0 if parked else r_seed.yaml_weight
            prior = ctx.live_by_route.get(route_id)
            if prior is not None and prior[2] not in ctx.occupied_ids(route_id):
                pa, _, pep = prior
                ep_spec = spec_from_existing_adapter(
                    model_id=ctx.model_id,
                    model_type=ctx.model_type,
                    route_id=route_id,
                    endpoint_id=pep,
                    weight=weight,
                    adapter=pa,
                    origin="catalog_override",
                    disabled=is_disabled,
                )
                ctx.config_compiled[route_id] = CompiledEndpoint(
                    spec=ep_spec,
                    fingerprint=ep_spec.adapter_fingerprint(),
                    adapter=pa,
                    reused=True,
                )
            else:
                ep_spec = spec_from_existing_adapter(
                    model_id=ctx.model_id,
                    model_type=ctx.model_type,
                    route_id=route_id,
                    endpoint_id=r_seed.endpoint_id,
                    weight=weight,
                    adapter=r_seed.adapter,
                    origin="catalog",
                    disabled=is_disabled,
                )
                ctx.config_compiled[route_id] = CompiledEndpoint(
                    spec=ep_spec,
                    fingerprint=ep_spec.adapter_fingerprint(),
                    adapter=r_seed.adapter,
                    reused=True,
                )
        except Exception as exc:
            if not _is_unbuildable_route_error(exc):
                raise
            if route_id in ctx.required_set:
                raise
            if ctx.strict:
                raise StoredRouteUnbuildableError(route_id, exc) from exc
            logger.warning(
                "Skipping invalid route override for model=%s route_id=%s; keeping baseline: %s",
                ctx.model_id,
                route_id,
                exc,
            )
            ep_spec = spec_from_existing_adapter(
                model_id=ctx.model_id,
                model_type=ctx.model_type,
                route_id=route_id,
                endpoint_id=r_seed.endpoint_id,
                weight=r_seed.yaml_weight,
                adapter=r_seed.adapter,
                origin="catalog",
                disabled=is_disabled,
            )
            ctx.config_compiled[route_id] = CompiledEndpoint(
                spec=ep_spec,
                fingerprint=ep_spec.adapter_fingerprint(),
                adapter=r_seed.adapter,
                reused=True,
            )


async def _compile_nimbus_engine_entries(
    ctx: _CompileContext,
    ordered_endpoints: list[CompiledEndpoint],
    template_config: Any | None,
) -> list[tuple[str, Any]]:
    assert ctx.active_nimbus is not None
    local_unresolved: list[tuple[str, Any]] = []
    for engine in ctx.active_nimbus.get("engines", ()):
        enabled = (
            ctx.active_nimbus["active"]
            and not engine.get("disabled", False)
            and float(engine.get("weight") or 0) > 0
        )
        if not enabled:
            continue
        eng_rid = str(engine["route_id"])
        try:
            cleaned_eng_url = await _validate_url(str(engine["base_url"]), rebuilt=not ctx.strict)
            taken_now = {ep.spec.route_id for ep in ordered_endpoints} | {
                ep.spec.endpoint_id for ep in ordered_endpoints
            }
            if eng_rid in taken_now:
                raise RoutingConflictError(
                    f"Nimbus engine route_id {eng_rid!r} collides with an existing route"
                )
            creds = await ctx.resolve_credentials_fn(
                ctx.op_store,
                key_provider="sglang",
                api_key_id=engine.get("api_key_id"),
                restoring=not ctx.strict,
                nimbus_keyless=True,
                bound_db_key_ids=ctx.snapshot.bound_db_key_ids,
                key_rows=ctx.key_rows,
            )
            if engine.get("api_key_id") is not None:
                ctx.staged_creds.append(creds)
            eng_tpl = ordered_endpoints[0].adapter.config if ordered_endpoints else template_config
            ep_spec = EndpointSpec(
                model_id=ctx.model_id,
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
            comp = _compile_with_credentials(
                ep_spec,
                creds=creds,
                strategy="nimbus",
                remote_routewise=ctx.remote_routewise,
                expected_model_type="chat",
                existing_by_fp=ctx.existing_by_fp,
                template_config=eng_tpl,
                adapter_factory=ctx.adapter_factory,
            )
            if not comp.reused:
                ctx.newly_created.append((comp.adapter, "sglang"))
            ordered_endpoints.append(comp)
        except BaseUrlNotResolvedError as exc:
            if ctx.strict:
                raise
            local_unresolved.append((eng_rid, exc))
            prior = ctx.live_by_route.get(eng_rid)
            if prior is not None and getattr(prior[0].config, "admission", None) == "nimbus":
                pa, pw, pep = prior
                ep_spec = spec_from_existing_adapter(
                    model_id=ctx.model_id,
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
    return local_unresolved


def _removed_record_from_entry(
    rid: str,
    adapter: Any,
    weight: float,
    endpoint_id: str,
    *,
    origin: str = "catalog",
) -> RemovedRouteRecord:
    cfg = adapter.config
    meta = getattr(cfg, "route_metadata", None) or {}
    upstream = str(meta.get("upstream_provider") or getattr(cfg, "provider", "openai_compat"))
    return RemovedRouteRecord(
        route_id=rid,
        endpoint_id=endpoint_id,
        weight=float(weight),
        origin=origin,
        upstream_provider=upstream,
        route_provider=str(meta.get("route_provider") or upstream),
        key_provider=str(meta.get("key_provider") or upstream),
        base_url=str(getattr(cfg, "base_url", "")),
        provider_model_id=str(getattr(cfg, "provider_model_id", None) or cfg.id),
        deployment_type=str(getattr(cfg, "deployment_type", "provider_api")),
    )


def _assemble_bundle_route(
    ctx: _CompileContext,
    ordered_endpoints: Sequence[CompiledEndpoint],
    *,
    nimbus_local_pending: bool,
) -> tuple[
    FixedRouter,
    RouteConfig,
    Any | None,
    list[tuple[Any, float, str]],
    dict[str, RemovedRouteRecord],
]:
    shared_router = getattr(ctx.services, "router", None)
    is_fixed_shared = isinstance(shared_router, FixedRouter)
    bundle_table = FixedRouter(
        health_registry=(shared_router.endpoint_health_registry if is_fixed_shared else None),
        weight_override_resolver=ctx.snapshot.build_weight_override_view(),
        route_state_resolver=ctx.snapshot.build_route_state_view(),
        disabled_provider_resolver=ctx.snapshot.build_disabled_provider_view(),
        offload_policy_resolver=None,
        dispatch_gate=ctx.security_gate,
        prefill_load=shared_router.prefill_load if is_fixed_shared else None,
        affinity_owner=shared_router if is_fixed_shared else None,
    )
    if is_fixed_shared:
        bundle_table.batch_route_resolver = getattr(shared_router, "batch_route_resolver", None)

    admin_only = ctx.required_role == "admin"
    all_pairs = [(ep.adapter, ep.spec.weight) for ep in ordered_endpoints]
    raw_triples = [(ep.adapter, ep.spec.weight, ep.spec.endpoint_id) for ep in ordered_endpoints]
    embedding_adapter: Any | None = None

    if ctx.model_type == "embedding":
        if all_pairs:
            active_emb_adapters = [
                ep.adapter
                for ep in ordered_endpoints
                if not ep.spec.disabled
                and ctx.snapshot.weight_overrides.get(ep.spec.endpoint_id, ep.spec.weight) > 0
                and ep.adapter.config.provider not in ctx.snapshot.disabled_providers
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
                    dispatch_gate=ctx.security_gate,
                    model_id=ctx.model_id,
                )
            )
            bundle_table.register_embedding_route(
                ctx.model_id,
                all_pairs,
                aliases=list(ctx.aliases),
                admin_only=admin_only,
                required_role=ctx.required_role,
            )
            route_cfg = bundle_table.embedding_routes[ctx.model_id]
            route_cfg.raw_adapters = raw_triples
        else:
            route_cfg = RouteConfig(
                adapters=[],
                raw_adapters=raw_triples,
                canonical_model_id=ctx.model_id,
                admin_only=admin_only,
                required_role=ctx.required_role,
            )
            bundle_table.embedding_routes[ctx.model_id] = route_cfg
            for alias in ctx.aliases:
                bundle_table.embedding_routes[alias] = route_cfg
    elif all_pairs:
        bundle_table.register_route(
            ctx.model_id,
            all_pairs,
            aliases=list(ctx.aliases),
            admin_only=admin_only,
            required_role=ctx.required_role,
        )
        route_cfg = bundle_table.routes[ctx.model_id]
        route_cfg.raw_adapters = raw_triples
    else:
        route_cfg = RouteConfig(
            adapters=[],
            raw_adapters=raw_triples,
            canonical_model_id=ctx.model_id,
            admin_only=admin_only,
            required_role=ctx.required_role,
        )
        bundle_table.routes[ctx.model_id] = route_cfg
        for alias in ctx.aliases:
            bundle_table.routes[alias] = route_cfg

    route_cfg.nimbus_local_pending = nimbus_local_pending
    route_cfg._catalog_or_runtime_baseline_role = ctx.required_role
    live_rids = {ep.spec.route_id for ep in ordered_endpoints}
    catalog_seed_rids = {s.route_id for s in ctx.seed.routes} if ctx.seed is not None else set()
    prior_bundle = ctx.live_table.resolve(ctx.model_id)
    removed_routes: dict[str, RemovedRouteRecord] = {}
    if prior_bundle is not None:
        for rid, rec in prior_bundle.removed_routes.items():
            st = ctx.snapshot.route_states.get((ctx.model_id, rid))
            if (
                rid not in live_rids
                and st is not None
                and st.removed
                and (not catalog_seed_rids or rid in catalog_seed_rids)
            ):
                removed_routes[rid] = rec
        for prior_ep in prior_bundle.endpoints:
            rid = prior_ep.spec.route_id
            if rid in live_rids or rid in removed_routes:
                continue
            st = ctx.snapshot.route_states.get((ctx.model_id, rid))
            if st is not None and st.removed:
                removed_routes[rid] = RemovedRouteRecord(
                    route_id=rid,
                    endpoint_id=prior_ep.spec.endpoint_id,
                    weight=float(prior_ep.spec.weight),
                    origin=prior_ep.spec.origin,
                    upstream_provider=prior_ep.spec.upstream_provider,
                    route_provider=prior_ep.spec.route_provider,
                    key_provider=prior_ep.spec.key_provider,
                    base_url=prior_ep.spec.base_url,
                    provider_model_id=prior_ep.spec.provider_model_id,
                    deployment_type=prior_ep.spec.deployment_type,
                )
    if ctx.seed is not None:
        for r_seed in ctx.seed.routes:
            rid = r_seed.route_id
            if rid in live_rids or rid in removed_routes:
                continue
            st = ctx.snapshot.route_states.get((ctx.model_id, rid))
            if st is not None and st.removed:
                removed_routes[rid] = _removed_record_from_entry(
                    rid,
                    r_seed.adapter,
                    r_seed.yaml_weight,
                    r_seed.endpoint_id,
                    origin="catalog",
                )
    return bundle_table, route_cfg, embedding_adapter, raw_triples, removed_routes


def _build_strategy_router_offline(
    ctx: _CompileContext,
    *,
    bundle_table: FixedRouter,
    previous_bundle: PublishedModelBundle | None,
    route_cfg: RouteConfig,
    raw_triples: Sequence[tuple[Any, float, str]],
) -> Any:
    if ctx.model_type == "embedding":
        return bundle_table

    registry = getattr(ctx.services, "model_router_registry", None)
    shared_router = getattr(ctx.services, "router", None)
    health_reg = (
        shared_router.endpoint_health_registry if isinstance(shared_router, FixedRouter) else None
    )
    registry_deps = getattr(registry, "_dependencies", None) if registry is not None else None
    quota_fetcher_resolver = (
        getattr(registry_deps, "quota_fetcher_resolver", None) or resolve_serving_quota_fetcher
    )
    registry_task_tracker = getattr(registry_deps, "task_tracker", None)
    task_tracker = (
        registry_task_tracker
        if registry_task_tracker is not None and registry_task_tracker is not noop_task_tracker
        else detached_tasks.track
    )
    worker_count = configured_worker_count() or 1
    deps = (
        RouterBuildDependencies(
            health_registry=health_reg,
            dispatch_gate=ctx.security_gate,
            quota_fetcher_resolver=quota_fetcher_resolver,
            task_tracker=task_tracker,
            worker_count=worker_count,
        )
        if health_reg is not None
        else None
    )

    if ctx.effective_strategy == "fixed":
        configs = getattr(registry, "_configs", None) if registry is not None else None
        raw_cfg = configs.get(ctx.model_id, {}) if isinstance(configs, Mapping) else {}
        if isinstance(configs, Mapping) and registry is not None:
            configured_name = str(
                (raw_cfg.get("router") if isinstance(raw_cfg, Mapping) else None)
                or getattr(registry, "_default", "fixed")
            )
        elif registry is not None and callable(
            getattr(registry, "get_configured_router_name", None)
        ):
            configured_name = registry.get_configured_router_name(ctx.model_id)
        else:
            configured_name = "fixed"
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
                model_id=ctx.model_id,
                params=fixed_params,
            )
            if hybrid is not None:
                return hybrid
        return bundle_table

    can_reuse_prior = False
    if (
        previous_bundle is not None
        and ctx.effective_strategy == previous_bundle.strategy
        and ctx.effective_strategy in ("routewise", "nimbus")
        and previous_bundle.route is not None
        and previous_bundle.route_table is not None
        and tuple((id(a), w, eid) for a, w, eid in raw_triples)
        == tuple((id(a), w, eid) for a, w, eid in previous_bundle.route.raw_adapters)
        and tuple((id(a), w) for a, w in route_cfg.adapters)
        == tuple((id(a), w) for a, w in previous_bundle.route.adapters)
        and freeze_value(dict(ctx.cap_overrides)) == previous_bundle.capability_overrides
    ):
        prev_w = previous_bundle.route_table.weight_override_resolver
        new_w = bundle_table.weight_override_resolver
        prev_weights = prev_w.get_snapshot_for_model(ctx.model_id) if prev_w is not None else {}
        new_weights = new_w.get_snapshot_for_model(ctx.model_id) if new_w is not None else {}
        prev_states = {
            k: v
            for k, v in (
                getattr(previous_bundle.route_table.route_state_resolver, "_states", {}) or {}
            ).items()
            if k[0] == ctx.model_id
        }
        new_states = {
            k: v
            for k, v in (getattr(bundle_table.route_state_resolver, "_states", {}) or {}).items()
            if k[0] == ctx.model_id
        }
        prev_disabled = frozenset(
            getattr(previous_bundle.route_table.disabled_provider_resolver, "_disabled", ()) or ()
        )
        new_disabled = frozenset(
            getattr(bundle_table.disabled_provider_resolver, "_disabled", ()) or ()
        )
        can_reuse_prior = (
            prev_weights == new_weights
            and prev_states == new_states
            and prev_disabled == new_disabled
        )

    existing_rw_state = ctx.live_table.routewise_state_for(ctx.model_id)
    if (
        existing_rw_state is None
        and registry is not None
        and ctx.live_table.model_generation(ctx.model_id) == 0
        and not ctx.live_table.is_model_retired(ctx.model_id)
    ):
        cached_rw = routewise_router_for(registry.get_cached_router(ctx.model_id))
        if cached_rw is not None and getattr(cached_rw, "runtime_state", None) is not None:
            existing_rw_state = cached_rw.runtime_state

    if ctx.effective_strategy == "routewise":
        merged_rw_params = {
            **ctx.configured_rw_params,
            **ctx.snapshot.resolve_routewise_overrides(ctx.configured_rw_params),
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
                attach(bundle_table, model_scope={ctx.model_id})
            return router_obj

        if can_reuse_prior and previous_bundle is not None:
            from routing.routewise.config import RouteWiseConfig as _RWC

            prev_router = previous_bundle.router
            if (
                isinstance(prev_router, RouteWiseRouter)
                and not ctx.live_table.is_router_retired(prev_router)
                and prev_router.config == _RWC(**validated_rw.model_dump())
                and (
                    not ctx.validate_calibration
                    or getattr(prev_router, "_lifecycle_started", False)
                )
            ):
                if prev_router._operational_store is None and ctx.op_store is not None:
                    prev_router.attach_operational_store(ctx.op_store)
                return prev_router

        rw_router = RouteWiseRouter(
            params=validated_rw,
            health_registry=health_reg,
            dispatch_gate=ctx.security_gate,
            quota_fetcher_resolver=quota_fetcher_resolver,
            task_tracker=task_tracker,
            runtime_state=existing_rw_state,
            stage_runtime_state=True,
            worker_count=worker_count,
        )
        rw_router.attach_route_table(bundle_table, model_scope={ctx.model_id})
        rw_router.attach_operational_store(ctx.op_store)
        if ctx.validate_calibration:
            rw_router._validate_envelope_calibration()
        return rw_router

    if ctx.effective_strategy == "nimbus":
        from routing.nimbus import NimbusRouter

        validated_np = validate_router_config(
            "nimbus",
            dict(ctx.router_nimbus_params or {}),
            dependencies=deps,
        )
        if can_reuse_prior and previous_bundle is not None:
            prev_router = previous_bundle.router
            if (
                isinstance(prev_router, NimbusRouter)
                and not ctx.live_table.is_router_retired(prev_router)
                and not ctx.live_table.is_router_retired(prev_router.cloud_routewise_router)
                and prev_router.params == validated_np
                and (not ctx.validate_calibration or getattr(prev_router, "_started", False))
            ):
                return prev_router

        nimbus_router = NimbusRouter(
            params=validated_np,
            health_registry=health_reg,
            dispatch_gate=ctx.security_gate,
            quota_fetcher_resolver=quota_fetcher_resolver,
            task_tracker=task_tracker,
            runtime_state=existing_rw_state if validated_np.routewise is not None else None,
            stage_runtime_state=validated_np.routewise is not None,
            worker_count=worker_count,
        )
        nimbus_router.attach_route_table(bundle_table, model_scope={ctx.model_id})
        cloud_rw = nimbus_router.cloud_routewise_router
        if cloud_rw is not None:
            cloud_rw.attach_operational_store(ctx.op_store)
            if ctx.validate_calibration:
                cloud_rw._validate_envelope_calibration()
        return nimbus_router

    raise RoutingValidationError(f"Unsupported router strategy {ctx.effective_strategy!r}")


async def compile_candidate_bundle_with_creds(
    snapshot: RoutingModelSnapshot,
    *,
    services: Any,
    live_table: LiveRoutingTable,
    security_gate: RoutingSecurityGate,
    catalog_seeds: Mapping[str, CatalogModelSeed],
    op_store: Any,
    strict: bool = False,
    required_route_ids: Sequence[str] = (),
    validate_calibration: bool = True,
    openrouter_payload_fetcher: Any | None = None,
    adapter_factory: Callable[[str, dict[str, Any]], Any] = _make_adapter,
    load_provider_fn: Callable[[Any, str], Awaitable[None]] = load_unsynced_provider,
    resolve_credentials_fn: Callable[..., Awaitable[ResolvedCredentials]] = (
        resolve_route_credentials
    ),
) -> tuple[
    PublishedModelBundle | None,
    list[tuple[str, Any]],
    list[tuple[Any, str]],
    list[ResolvedCredentials],
    list[Any],
]:
    """Compile a candidate bundle and return privately staged credentials alongside it."""
    model_id = snapshot.model_id
    seed = catalog_seeds.get(model_id)
    is_runtime = seed is None
    registry = getattr(services, "model_router_registry", None)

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
            reg_configs = getattr(registry, "_configs", None)
            if isinstance(reg_configs, Mapping):
                raw_model_cfg = reg_configs.get(model_id, {})
                cfg_router = str(
                    (raw_model_cfg.get("router") if isinstance(raw_model_cfg, Mapping) else None)
                    or getattr(registry, "_default", "fixed")
                )
                raw_params = (
                    raw_model_cfg.get("router_params")
                    if isinstance(raw_model_cfg, Mapping)
                    else None
                )
                if cfg_router == "routewise" and isinstance(raw_params, Mapping):
                    configured_rw_params = dict(raw_params)
                elif (
                    cfg_router == "nimbus"
                    and isinstance(raw_params, Mapping)
                    and isinstance(raw_params.get("routewise"), Mapping)
                ):
                    configured_rw_params = dict(raw_params["routewise"])
            else:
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
            reg_configs = getattr(registry, "_configs", None)
            if isinstance(reg_configs, Mapping):
                raw_model_cfg = reg_configs.get(model_id, {})
                cfg_router = str(
                    (raw_model_cfg.get("router") if isinstance(raw_model_cfg, Mapping) else None)
                    or getattr(registry, "_default", "fixed")
                )
                if cfg_router == "nimbus":
                    raw_params = (
                        dict(raw_model_cfg.get("router_params") or {})
                        if isinstance(raw_model_cfg, Mapping)
                        else {}
                    )
                    validated_np = validate_router_config(
                        "nimbus",
                        raw_params,
                        dependencies=getattr(registry, "_dependencies", None),
                    )
                    catalog_np = (
                        validated_np.model_dump()
                        if hasattr(validated_np, "model_dump")
                        else (dict(validated_np) if isinstance(validated_np, Mapping) else {})
                    )
                else:
                    catalog_np = {}
            else:
                get_cat_np = getattr(registry, "get_nimbus_params", None)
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
    live_by_route, existing_by_fp = _existing_adapters_by_route_and_fp(
        services, live_table, model_id
    )
    ctx = _CompileContext(
        snapshot=snapshot,
        services=services,
        live_table=live_table,
        security_gate=security_gate,
        op_store=op_store,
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
        strict=strict,
        required_set=frozenset(required_route_ids),
        validate_calibration=validate_calibration,
        openrouter_payload_fetcher=openrouter_payload_fetcher,
        adapter_factory=adapter_factory,
        load_provider_fn=load_provider_fn,
        resolve_credentials_fn=resolve_credentials_fn,
    )
    try:
        return await _compile_candidate_bundle_inner(ctx)
    except BaseException:
        discard_unused_adapters(ctx.newly_created, live_table=live_table)
        raise


async def _compile_candidate_bundle_inner(
    ctx: _CompileContext,
) -> tuple[
    PublishedModelBundle | None,
    list[tuple[str, Any]],
    list[tuple[Any, str]],
    list[ResolvedCredentials],
    list[Any],
]:
    if not ctx.is_runtime and ctx.seed is not None:
        _compile_catalog_entries(ctx)

    template_config = ctx.seed.routes[0].adapter.config if (ctx.seed and ctx.seed.routes) else None
    sorted_candidates = sorted(ctx.snapshot.candidates, key=candidate_restore_sort_key)

    template_config = await _compile_runtime_candidate_entries(
        ctx, sorted_candidates, template_config
    )
    await _compile_pending_config_overrides(ctx)

    ordered_endpoints: list[CompiledEndpoint] = [
        ctx.config_compiled[rid] for rid in ctx.config_order if rid in ctx.config_compiled
    ]
    seen_cands: set[str] = set()
    for live_rid in ctx.live_by_route:
        if live_rid in ctx.candidate_compiled:
            ordered_endpoints.append(ctx.candidate_compiled[live_rid])
            seen_cands.add(live_rid)
    for row in sorted_candidates:
        rid = str(row["route_id"])
        if rid in ctx.candidate_compiled and rid not in seen_cands:
            ordered_endpoints.append(ctx.candidate_compiled[rid])
            seen_cands.add(rid)

    if ctx.is_runtime and not ordered_endpoints:
        if ctx.required_set:
            missing_rid = sorted(ctx.required_set)[0]
            raise RoutingUnavailableError(f"Provider route {missing_rid!r} could not be published")
        return None, ctx.unresolved, ctx.newly_created, ctx.staged_creds, ctx.empty_pool_on_commit

    local_unresolved: list[tuple[str, Any]] = []
    if ctx.active_nimbus is not None:
        local_unresolved = await _compile_nimbus_engine_entries(
            ctx, ordered_endpoints, template_config
        )

    nimbus_local_pending = bool(
        ctx.effective_strategy == "nimbus"
        and local_unresolved
        and not any(
            getattr(ep.adapter.config, "admission", None) == "nimbus" for ep in ordered_endpoints
        )
    )

    bundle_table, route_cfg, embedding_adapter, raw_triples, removed_routes = (
        _assemble_bundle_route(
            ctx,
            ordered_endpoints,
            nimbus_local_pending=nimbus_local_pending,
        )
    )

    effective_required_role = (
        (
            ctx.snapshot.visibility_override
            if ctx.snapshot.visibility_override in VALID_ROLES
            else "admin"
        )
        if ctx.snapshot.visibility_override is not None
        else ctx.required_role
    )
    prior_bundle = ctx.live_table.resolve(ctx.model_id)
    bundle_router = _build_strategy_router_offline(
        ctx,
        bundle_table=bundle_table,
        previous_bundle=prior_bundle,
        route_cfg=route_cfg,
        raw_triples=raw_triples,
    )
    if prior_bundle is not None and bundle_router is prior_bundle.router:
        bundle_table = prior_bundle.route_table
        route_cfg = prior_bundle.route
    if (
        bundle_router is bundle_table
        and ctx.effective_strategy == "fixed"
        and ctx.offload_policy is not None
    ):
        bundle_table.offload_policy_resolver = SingleModelOffloadPolicySource(
            ctx.model_id,
            ctx.offload_policy,
        )

    if ctx.required_set:
        compiled_route_ids = {ep.spec.route_id for ep in ordered_endpoints}
        for req_rid in ctx.required_set:
            req_state = ctx.snapshot.route_states.get((ctx.model_id, req_rid))
            if req_state is not None and req_state.removed:
                continue
            if req_rid not in compiled_route_ids:
                raise RoutingUnavailableError(f"Provider route {req_rid!r} could not be published")

    already_staged_provs = {c.key_provider for c in ctx.staged_creds if c.key_provider}
    for ep in ordered_endpoints:
        if ep.spec.origin == "nimbus_local" and ep.spec.api_key_id is None:
            continue
        kp = ep.spec.key_provider
        if kp and kp not in already_staged_provs:
            already_staged_provs.add(kp)
            extra_cred = await stage_provider_credential_state(
                ctx.op_store,
                key_provider=kp,
                bound_db_key_ids=ctx.snapshot.bound_db_key_ids,
            )
            if extra_cred is not None:
                ctx.staged_creds.append(extra_cred)

    bundle = PublishedModelBundle(
        model_id=ctx.model_id,
        model_type=ctx.model_type,
        origin="runtime" if ctx.is_runtime else "catalog",
        aliases=ctx.aliases,
        required_role=effective_required_role,
        strategy=ctx.effective_strategy,
        stamp=ctx.snapshot.stamp,
        endpoints=tuple(ordered_endpoints),
        route=route_cfg,
        route_table=bundle_table,
        router=bundle_router,
        embedding_adapter=embedding_adapter,
        nimbus_params=ctx.registry_nimbus_params,
        capability_overrides=ctx.cap_overrides,
        reasoning_config=ctx.seed.routes[0].adapter.config
        if ctx.seed is not None and ctx.seed.routes
        else None,
        removed_routes=removed_routes,
        nimbus_local_pending=nimbus_local_pending,
    )
    all_unresolved = [*ctx.unresolved, *local_unresolved]
    return bundle, all_unresolved, ctx.newly_created, ctx.staged_creds, ctx.empty_pool_on_commit


def without_unusable_strategy(
    snapshot: RoutingModelSnapshot, seed: CatalogModelSeed | None
) -> RoutingModelSnapshot:
    """Leave out of *snapshot* a stored strategy that the catalog's routes do not allow.

    The catalog can gain a plan route after ``fixed`` was chosen in Admin. The model then
    runs on its configured strategy, with every other stored row in force. A strategy
    that is only proposed is not left out: the build refuses it.
    """
    key = model_strategy_setting_key(snapshot.model_id)
    strategy = snapshot.settings.get(key)
    if seed is None or strategy not in MODEL_ROUTER_STRATEGIES:
        return snapshot
    try:
        validate_model_type_for_strategy(seed.model_type, strategy)
        for route in seed.routes:
            state = snapshot.route_states.get((snapshot.model_id, route.route_id))
            if state is None or not state.removed:
                validate_route_for_strategy(
                    route.adapter, strategy, expected_model_type=seed.model_type
                )
    except RoutingValidationError as exc:
        logger.warning(
            "Skipping stored strategy %s for model=%s, its catalog routes do not allow it: %s",
            strategy,
            snapshot.model_id,
            exc,
        )
        settings = {name: value for name, value in snapshot.settings.items() if name != key}
        return replace(snapshot, settings=settings)
    return snapshot


async def compile_validation_table(
    snapshot: RoutingModelSnapshot,
    *,
    services: Any,
    live_table: LiveRoutingTable,
    security_gate: RoutingSecurityGate,
    catalog_seeds: Mapping[str, CatalogModelSeed],
    op_store: Any | None = None,
    strict: bool = True,
    openrouter_payload_fetcher: Any | None = None,
    compile_bundle_fn: Callable[..., Awaitable[Any]] | None = None,
) -> tuple[FixedRouter | None, list[tuple[Any, str]]]:
    """Compile an isolated cloud validation route table without mutating live state.

    Caller is responsible for discarding the returned ``created_adapters`` via
    :func:`discard_unused_adapters` after validation finishes.
    """
    operational = op_store if op_store is not None else getattr(services, "operational_store", None)
    stripped_settings = {
        k: v for k, v in snapshot.settings.items() if k != nimbus_routes.SETTING_KEY
    }
    cloud_snapshot = without_unusable_strategy(
        replace(snapshot, settings=stripped_settings), catalog_seeds.get(snapshot.model_id)
    )
    if compile_bundle_fn is not None:
        (
            bundle,
            unresolved,
            newly_created,
            _staged_creds,
            _empty_pools,
        ) = await compile_bundle_fn(
            cloud_snapshot,
            op_store=operational,
            strict=strict,
            validate_calibration=False,
            openrouter_payload_fetcher=openrouter_payload_fetcher,
        )
    else:
        (
            bundle,
            unresolved,
            newly_created,
            _staged_creds,
            _empty_pools,
        ) = await compile_candidate_bundle_with_creds(
            cloud_snapshot,
            services=services,
            live_table=live_table,
            security_gate=security_gate,
            catalog_seeds=catalog_seeds,
            op_store=operational,
            strict=strict,
            validate_calibration=False,
            openrouter_payload_fetcher=openrouter_payload_fetcher,
        )
    if unresolved and strict:
        discard_unused_adapters(newly_created, live_table=live_table)
        raise RoutesNotResolvedError(snapshot.model_id, unresolved)
    if bundle is None:
        return None, newly_created
    table = FixedRouter(
        health_registry=getattr(
            getattr(services, "router", None), "endpoint_health_registry", None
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


async def preflight_proposed_snapshot(
    snapshot: RoutingModelSnapshot,
    *,
    services: Any,
    live_table: LiveRoutingTable,
    security_gate: RoutingSecurityGate,
    catalog_seeds: Mapping[str, CatalogModelSeed],
    op_store: Any | None = None,
    strict: bool = True,
    required_route_ids: Sequence[str] = (),
    validate_calibration: bool = True,
    openrouter_payload_fetcher: Any | None = None,
    compile_bundle_fn: Callable[..., Awaitable[Any]] | None = None,
) -> None:
    """Compile and validate *snapshot* completely offline with zero live side effects."""
    operational = op_store if op_store is not None else getattr(services, "operational_store", None)
    newly_created: list[tuple[Any, str]] = []
    try:
        if compile_bundle_fn is not None:
            bundle, unresolved, newly_created, _creds, _empty = await compile_bundle_fn(
                snapshot,
                op_store=operational,
                strict=strict,
                required_route_ids=required_route_ids,
                validate_calibration=validate_calibration,
                openrouter_payload_fetcher=openrouter_payload_fetcher,
            )
        else:
            (
                bundle,
                unresolved,
                newly_created,
                _creds,
                _empty,
            ) = await compile_candidate_bundle_with_creds(
                snapshot,
                services=services,
                live_table=live_table,
                security_gate=security_gate,
                catalog_seeds=catalog_seeds,
                op_store=operational,
                strict=strict,
                required_route_ids=required_route_ids,
                validate_calibration=validate_calibration,
                openrouter_payload_fetcher=openrouter_payload_fetcher,
            )
        if unresolved and strict:
            raise RoutesNotResolvedError(snapshot.model_id, unresolved)
        if bundle is None and required_route_ids:
            raise RoutingConflictError(
                f"Model {snapshot.model_id!r} no longer exists; "
                "reload before adding or editing routes"
            )
        if bundle is not None:
            route_problems = getattr(bundle.router, "route_problems", None)
            if callable(route_problems):
                problems = route_problems()
                if problems:
                    raise RoutingValidationError(str(problems[0]))
    finally:
        if newly_created:
            discard_unused_adapters(newly_created, live_table=live_table)
