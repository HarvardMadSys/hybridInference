"""Admin endpoints for runtime provider route target overrides."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import socket
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal, TypeVar

import aiohttp
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from llm_nimbus.manager.contract import managed_id

from routing.endpoints import endpoint_id_for_adapter, is_lab_route, route_id_for_adapter
from routing.model_selection import is_auto_model_id
from routing.routers import FixedRouter
from serving.accounting import USD, get_accounting_policy
from serving.adapters import dynamic_keys, provider_registry
from serving.adapters.reasoning_effort import (
    EFFORT_MAP_FIELD,
    has_legacy_effort_declaration,
    inherited_effort_map,
    read_effort_map,
    stored_effort_map,
)
from serving.adapters.upstream_limiter import (
    engine_address,
    infer_deployment_type,
    is_local_endpoint,
    resolve_deployment_classification,
    resolve_deployment_type,
)
from serving.audit import AuditActor, AuditTarget
from serving.config import app_config, nimbus_routes
from serving.config.batch_routes import (
    default_batch_allowed,
    lab_routes_served,
    route_batch_allowed,
)
from serving.config.nimbus_catalog import validate_override, validate_target
from serving.config.nimbus_instances import load_document as load_nimbus_document
from serving.config.offload_routes import offload_route_setting_key
from serving.config.reasoning_effort_presets import find_reasoning_effort_preset
from serving.config.route_states import ENABLED, RouteState
from serving.config.settings import VALID_ROLES
from serving.exceptions import AdminConfirmationRequiredError
from serving.http import UpstreamRedirectRefused, probe_session
from serving.model_effort_capabilities import adapter_effort_domain, model_effort_domain
from serving.reserved_models import reserved_for
from serving.routing_runtime import snapshot as _runtime_snapshot
from serving.routing_runtime.errors import (
    BaseUrlNotResolvedError,
    PrivateUpstreamRefusedError,
    RoutesNotResolvedError,
    RoutingRuntimeError,
    StoredRouteUnbuildableError,
)
from serving.routing_runtime.provider_specs import (
    OPENROUTER_API_BASE_URL as OPENROUTER_API_BASE_URL,
    PROVIDER_TARGETS,
    ProviderTarget,
    apply_target_adapter_defaults as _apply_target_adapter_defaults,
    config_managed_provider_names as _config_managed_provider_names,
    config_route_provider_labels,
    configured_provider_specs as _configured_provider_specs,
    model_config_provider_for_target as _model_config_provider_for_target,
    normalize_openrouter_sort as _runtime_normalize_openrouter_sort,
    openrouter_pin_for_target as _openrouter_pin_for_target,
    primary_provider_for_target as _primary_provider_for_target,
    same_upstream_target as _same_upstream_target,
    stored_catalog_model_ids as _stored_catalog_model_ids,
    target_for_provider as _runtime_target_for_provider,
)
from serving.routing_runtime.snapshot import (
    MODEL_ROUTER_STRATEGIES,
    PROVIDERS_SCOPE,
    ROUTEWISE_DEFAULTS_SCOPE,
    model_required_role_setting_key as _model_required_role_setting_key,
    model_strategy_setting_key as _model_strategy_setting_key,
    normalize_runtime_model_capabilities as _normalize_runtime_model_capabilities,
    normalize_runtime_model_pricing as _normalize_runtime_model_pricing,
)
from serving.routing_runtime.specs import (
    OpenRouterEndpointPricing,
    adapter_route_type as _route_type,
    allowed_route_types as _allowed_route_types,
    canonical_base_url as _canonical_base_url,
    capability_config_fields as _capability_config_fields,
    committed_model_strategy as _runtime_committed_model_strategy,
    config_to_dict as _runtime_config_to_dict,
    fetch_openrouter_endpoint_payload as _runtime_fetch_openrouter_endpoint_payload,
    normalize_base_url as _runtime_normalize_base_url,
    origin_text as _origin_text,
    parse_openrouter_endpoint_pricing as _parse_openrouter_endpoint_pricing,
    preserved_catalog_route_metadata as _preserved_catalog_route_metadata,
    refuse_openrouter_pin_elsewhere as _runtime_refuse_openrouter_pin_elsewhere,
    refuse_query_or_fragment as _runtime_refuse_query_or_fragment,
    relabelled_analytics_label as _runtime_relabelled_analytics_label,
    reset_unresolved_host_state as _runtime_reset_unresolved_host_state,
    resolve_base_url_host as _runtime_resolve_base_url_host,
    route_type_policy as _route_type_policy,
    url_origin as _url_origin,
    validate_base_url as _runtime_validate_base_url,
    validate_base_url_for_target as _runtime_validate_base_url_for_target,
    validate_create_route_type_for_provider as _runtime_validate_create_route_type_for_provider,
    validate_hidden_reasoning as _runtime_validate_hidden_reasoning,
    validate_positive_weight as _runtime_validate_positive_weight,
    validate_resource_route_target as _runtime_validate_resource_route_target,
    validate_route_for_strategy as _runtime_validate_route_for_strategy,
    validate_route_type_for_strategy as _runtime_validate_route_type_for_strategy,
)
from serving.schemas_admin import (
    CreateProviderRouteModelRequest,
    CreateProviderRouteRequest,
    ListAllProviderRoutesResponse,
    ListOpenRouterProviderOptionsResponse,
    ListProviderRoutesResponse,
    OpenRouterProviderOption,
    ProviderRouteApiKeyRef,
    ProviderRouteItem,
    ProviderRouteOption,
    RemoveProviderRouteRequest,
    RouteCapabilitiesItem,
    RouteCapabilityEdit,
    RouteEffortPresetItem,
    RouteEffortPresetTarget,
    RouteLegacyEffortItem,
    RuntimeModelCapabilities,
    UpdateProviderRouteBatchRequest,
    UpdateProviderRouteCandidateRequest,
    UpdateProviderRouteRequest,
    UpdateProviderRouteStateRequest,
    UpdateProviderRouteStrategyRequest,
    VerifyProviderRouteResponse,
)
from serving.servers.auth import log_admin_action
from serving.servers.deps import (
    AppServices,
    get_admin_audit_actor,
    get_admin_user_id,
    get_operational_store,
    get_services,
    model_router_transition_lock,
    verify_admin_access,
)
from serving.servers.registry import (
    _make_adapter,
    _make_provider_id,
    parse_openrouter_kind,
)
from serving.servers.routers.admin._common import (
    nimbus_engine as _nimbus_engine,
    raw_route_entries as _raw_route_entries,
)
from serving.servers.routers.admin.reauthentication import (
    ask_then_confirm_administrator,
    confirm_administrator,
)
from serving.servers.routers.admin.strategy_snapshot import StrategySnapshot
from serving.servers.routewise_compat import (
    EnvelopeNotCalibratedError,
    model_routewise_setting_keys,
    routewise_router_for,
)
from serving.utils.admin_upstreams import (
    admin_upstream_socket,
    private_upstreams_allowed,
)
from serving.utils.logging import get_logger
from serving.utils.upstream_errors import (
    connection_failure,
    error_message,
    mask_provider_key,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Collection, Iterable, Mapping, Sequence

    from routing.model_router_registry import ModelRouterRegistry

router = APIRouter(prefix="/admin")
logger = get_logger(__name__)
VERIFY_TIMEOUT_SEC = 20.0
MANAGED_ROUTER_STOP_TIMEOUT_SEC = 10.0
BASE_URL_DNS_TIMEOUT_SEC = 5.0
# How long a rebuild waits before it looks up again a host it could not
# resolve (_resolve_base_url_host).
UNRESOLVED_HOST_RETRY_SEC = 60.0
OPENROUTER_ENDPOINT_DISCOVERY_TIMEOUT_SEC = 8.0
OPENROUTER_ENDPOINT_DISCOVERY_CACHE_TTL_SEC = 300.0
BASELINE_ENTRIES_ATTR = "_provider_route_baseline_entries"
# Route attribute holding its model's admin capability overrides by route id, as
# last read from the store. It lives on the route so every path that installs
# an adapter (_set_route_entries) applies them without reading the store.
CAPABILITY_OVERRIDES_ATTR = "_provider_route_capability_overrides"
# Route attribute holding, by route id, the entry each deleted config route was
# serving when it was deleted. Its endpoint id is where the route's saved edit
# puts it back, so it stays reserved along with the route's models.yaml ids.
REMOVED_ENTRIES_ATTR = "_provider_route_removed_entries"
# Adapter attribute holding the stored override row a config route's adapter
# was built from (see _override_row_key). The adapter does not say which key
# row it uses, so this is how a reconcile tells that it already serves the row.
OVERRIDE_ROW_ATTR = "_provider_route_override_row"
DEFAULT_RUNTIME_MODEL_REQUIRED_ROLE = "admin"
OPENROUTER_PROVIDER_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*$")
OPENROUTER_MODEL_ID_RE = re.compile(
    r"^[A-Za-z0-9_.:-]*[A-Za-z0-9][A-Za-z0-9_.:-]*/"
    r"[A-Za-z0-9_.:-]*[A-Za-z0-9][A-Za-z0-9_.:-]*$"
)
_T = TypeVar("_T")


RESOURCE_ROUTE_TYPES = {"quota", "concurrency"}


@dataclass
class PreparedRouteUpdate:
    """Prepared replacement for an existing provider route target.

    It names the route by its id, never by position: a route deleted or
    restored while the edit is verified moves every route after it.
    """

    route: Any
    route_id: str
    adapter: Any
    endpoint_id: str
    upstream_provider: str
    openrouter_sort: str | None
    key_provider: str
    base_url: str
    api_key_id: str | None
    provider_model_id: str
    quota_limit: int | None
    concurrency_limit: int | None
    # What the override row should declare. None keeps the row's existing
    # declaration, so a route that never chose one keeps following the catalog.
    deployment_type_declaration: str | None = None
    deployment_type_inferred_declaration: bool | None = None


@dataclass
class PreparedRouteCandidate:
    """Prepared runtime provider route candidate ready to install."""

    route: Any
    route_id: str
    adapter: Any
    endpoint_id: str
    upstream_provider: str
    openrouter_sort: str | None
    key_provider: str
    base_url: str
    api_key_id: str | None
    provider_model_id: str
    route_type: str
    quota_limit: int | None
    concurrency_limit: int | None
    weight: float


@dataclass
class PreparedRouteUpdateContext:
    """Original route state plus the prepared replacement update."""

    model_id: str
    route_id: str
    route: Any
    old_adapter: Any
    old_weight: float
    old_endpoint_id: str
    old_upstream_provider: str
    route_provider: str
    update: PreparedRouteUpdate


@dataclass(frozen=True)
class RouteCandidateTarget:
    """Where a runtime route sends requests: what an upstream check covers."""

    upstream_provider: str
    openrouter_sort: str | None
    base_url: str
    api_key_id: str | None
    provider_model_id: str


@dataclass(frozen=True)
class RouteCandidateEdit:
    """An admin's edit to one runtime route; None keeps the current value."""

    target: RouteCandidateTarget | None = None
    deployment_type: str | None = None
    quota_limit: int | None = None
    concurrency_limit: int | None = None


@dataclass
class PreparedRouteCandidateEdit:
    """Replacement for one runtime route, with the live state it replaces."""

    model_id: str
    route_id: str
    route: Any
    old_adapter: Any
    old_weight: float
    old_endpoint_id: str
    candidate: PreparedRouteCandidate
    # Whether requests would go somewhere else (provider, URL, key or upstream
    # model), so the edit must reach that upstream before it is saved.
    target_changed: bool
    # The live limits the edit was built from. A limit-only edit changes them
    # on the same adapter, so its identity alone cannot show that it moved on.
    old_quota_limit: int | None
    old_concurrency_limit: int | None
    # A limit-only edit: ``candidate.adapter`` is the live adapter, whose limit
    # is changed in place instead of swapping in a rebuilt one.
    in_place: bool = False

    def is_stale(self, route: Any, adapter: Any) -> bool:
        """Whether the live route moved on since this edit was built from it."""
        del route
        return (
            adapter is not self.old_adapter
            or _quota_limit_for_adapter(adapter) != self.old_quota_limit
            or _concurrency_limit_for_adapter(adapter) != self.old_concurrency_limit
        )

    @property
    def stored_endpoint_id(self) -> str | None:
        """Return the endpoint id the row stores: None while it is the route id."""
        endpoint_id = self.candidate.endpoint_id
        return None if endpoint_id == self.route_id else endpoint_id


def _strategy_for_model(services: AppServices, model_id: str) -> str:
    registry = services.model_router_registry
    if registry is None:
        return "fixed"
    return registry.get_router_name(model_id)


def _nimbus_uses_routewise(services: AppServices, model_id: str) -> bool:
    registry = services.model_router_registry
    return registry is not None and registry.nimbus_uses_routewise(model_id)


def _remote_strategy_for_model(
    services: AppServices, model_id: str, strategy: str
) -> Literal["fixed", "routewise"] | None:
    if strategy != "nimbus":
        return None
    return "routewise" if _nimbus_uses_routewise(services, model_id) else "fixed"


def _configured_strategy_for_model(services: AppServices, model_id: str) -> str:
    registry = services.model_router_registry
    if registry is None:
        return "fixed"
    getter = getattr(registry, "get_configured_router_name", None)
    if callable(getter):
        configured = getter(model_id)
        if isinstance(configured, str) and configured:
            return configured
    return _strategy_for_model(services, model_id)


def committed_model_strategy(
    services: AppServices,
    model_id: str,
    entries: dict,
    stored_strategy: str | None,
) -> str | None:
    """Resolve the model's committed strategy from PostgreSQL settings before worker memory."""
    routes = getattr(getattr(services, "router", None), "routes", None)
    route = routes.get(model_id) if isinstance(routes, dict) else None
    is_runtime = route is None or _is_runtime_created_route(route)
    configured = (
        _configured_strategy_for_model(services, model_id)
        if getattr(services, "router", None) is not None
        else "fixed"
    )
    return _runtime_committed_model_strategy(
        is_runtime_model=is_runtime,
        configured_strategy=configured,
        model_id=model_id,
        nimbus_models=entries,
        stored_strategy=stored_strategy,
    )


def _require_model_router_registry(services: AppServices) -> ModelRouterRegistry:
    """Return the model router registry or raise a stable admin error."""
    registry = services.model_router_registry
    if registry is None:
        raise HTTPException(status_code=500, detail="Model router registry not configured")
    return registry


def _offload_route_id(services: Any, model_id: str) -> str | None:
    """Return the route id of the model's stored offload route, if it has one."""
    resolver = getattr(services, "offload_route_resolver", None)
    get_policy = getattr(resolver, "get_offload_policy", None)
    if not callable(get_policy):
        return None
    policy = get_policy(model_id)
    return policy.route_id if policy is not None else None


def _clear_offload_route_snapshot(services: Any, model_id: str) -> None:
    """Drop a removed model's offload route from the routing snapshot."""
    resolver = getattr(services, "offload_route_resolver", None)
    clear_model = getattr(resolver, "clear_model", None)
    if callable(clear_model):
        clear_model(model_id)


class _OffloadStrategyConflict(HTTPException):
    """A stored strategy may need a fresher offload snapshot before it can apply."""


def _validate_model_router_strategy(
    services: AppServices,
    model_id: str,
    strategy: str,
    *,
    nimbus_params: dict | None = None,
    restoring_nimbus: bool = False,
) -> tuple[str, Any]:
    if strategy not in MODEL_ROUTER_STRATEGIES and strategy != "nimbus":
        raise HTTPException(status_code=422, detail="strategy must be fixed or routewise")
    registry = _require_model_router_registry(services)
    route = _validate_canonical_route(services, model_id)
    canonical_model_id = route.adapters[0][0].config.id
    configured_strategy = _configured_strategy_for_model(services, canonical_model_id)
    if strategy == "nimbus" and configured_strategy != "nimbus" and nimbus_params is None:
        raise HTTPException(
            status_code=422,
            detail="nimbus strategy requires router: nimbus in the model catalog",
        )
    # Require both pools when enabling Nimbus. A worker applying an already
    # committed policy must keep its limits even if a provider was disabled
    # afterwards. NimbusRouter still validates the declared route topology.
    if strategy == "nimbus" and not restoring_nimbus:
        usable = _usable_route_ids(services, canonical_model_id, route)
        usable_entries = [
            adapter
            for adapter, _weight, endpoint_id in _raw_route_entries(route)
            if _route_id_for_entry(adapter, endpoint_id) in usable
        ]
        if not any(
            getattr(adapter.config, "admission", None) == "nimbus" for adapter in usable_entries
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"enable at least one Nimbus admission route of {canonical_model_id} "
                    "before switching to nimbus"
                ),
            )
        if not any(
            getattr(adapter.config, "admission", None) != "nimbus" for adapter in usable_entries
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"enable at least one cloud route of {canonical_model_id} "
                    "before switching to nimbus"
                ),
            )
    if strategy != "fixed" and _offload_route_id(services, model_id) is not None:
        # Offload is a FixedRouter behavior; switching away would leave the
        # model's reserved route silently back in ordinary selection.
        raise _OffloadStrategyConflict(
            status_code=422,
            detail=(
                f"clear the model's offload route before switching to {strategy}: "
                "offload routes need fixed routing"
            ),
        )
    try:
        if nimbus_params is None:
            registry.validate_router_strategy(canonical_model_id, strategy)
        else:
            registry.validate_router_strategy(
                canonical_model_id, strategy, nimbus_params=nimbus_params
            )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if strategy == "fixed" or (
        strategy == "nimbus"
        and not (
            nimbus_params.get("routewise") is not None
            if nimbus_params is not None
            else registry.nimbus_uses_routewise(canonical_model_id)
        )
    ):
        resource_route_types = sorted(
            {
                _route_type(adapter)
                for adapter, _weight, _endpoint_id in _raw_route_entries(route)
                if _route_type(adapter) in RESOURCE_ROUTE_TYPES
            }
        )
        if resource_route_types:
            resource_text = ", ".join(resource_route_types)
            label = "fixed strategy" if strategy == "fixed" else "nimbus strategy without RouteWise"
            raise HTTPException(
                status_code=422,
                detail=f"{label} cannot be used while model has {resource_text} routes",
            )
    return canonical_model_id, route


def _routes_routewise_would_take_in_full(
    services: AppServices,
    model_id: str,
    *,
    cloud_only: bool = False,
) -> list[tuple[str, float]]:
    """Return each route weighted above 0 but below the model's heaviest route.

    As ``(endpoint id, weight / heaviest weight)``, from the effective route
    table RouteWise itself reads: weight overrides and disabled routes and
    providers applied. A ratio, because the table may hold renormalised weights.
    """
    snapshot_for_transition = getattr(services.router, "snapshot_for_transition", None)
    if not callable(snapshot_for_transition):
        return []
    adapters: tuple[tuple[Any, float], ...] = ()
    for effective_route in snapshot_for_transition(model_id).iter_effective_routes():
        if effective_route.canonical_model_id == model_id:
            adapters = effective_route.adapters
            break
    weighted = [
        (endpoint_id_for_adapter(adapter), float(weight))
        for adapter, weight in adapters
        if float(weight) > 0
        and not _nimbus_engine(adapter)
        and not (cloud_only and getattr(adapter.config, "admission", None) == "nimbus")
    ]
    if not weighted:
        return []
    heaviest = max(weight for _endpoint_id, weight in weighted)
    return [
        (endpoint_id, weight / heaviest)
        for endpoint_id, weight in weighted
        if weight < heaviest * (1.0 - 1e-9)
    ]


def _guard_strategy_switch(
    services: AppServices,
    model_id: str,
    strategy: str,
    snapshot: StrategySnapshot | None,
    *,
    remote_routewise: bool,
) -> None:
    """Refuse switching a model to RouteWise while its route weights mean something.

    RouteWise does not split traffic by weight. It chooses each request's route
    by cost and latency from every route weighted above 0, so a route weighted
    to take a small share -- a 1% staging canary, a last-resort fallback --
    would become a full peer and could take all of the model's traffic,
    production prompts sent to staging included. ``optional: true`` cannot be
    told apart at runtime: it only decides whether a route whose environment is
    unset is skipped at startup, and production routes use it too.

    Only this interactive switch refuses. Boot and a config restore re-apply a
    persisted override through the same transition, and refusing there would
    silently put a running model back on its configured router on the next
    restart; RouteWise logs those weightings instead. A model already on
    RouteWise is not switched, so it is not refused either.
    """
    if (
        snapshot is not None
        and strategy != "fixed"
        and offload_route_setting_key(model_id) in snapshot.settings
    ):
        raise HTTPException(422, "Clear the offload route before switching strategy")
    if strategy != "routewise" and not (strategy == "nimbus" and remote_routewise):
        return
    if snapshot is None:
        current = _strategy_for_model(services, model_id)
        current_remote = _nimbus_uses_routewise(services, model_id)
    else:
        entry = nimbus_routes.decode(snapshot.settings.get(nimbus_routes.SETTING_KEY)).get(model_id)
        if entry and entry["active"]:
            current = "nimbus"
            current_remote = entry["remote_strategy"] == "routewise"
        else:
            current = snapshot.settings.get(
                _model_strategy_setting_key(model_id),
                _configured_strategy_for_model(services, model_id),
            )
            current_remote = _nimbus_uses_routewise(services, model_id)
    # Switching from Nimbus to standalone RouteWise may expose static local
    # routes to RouteWise for the first time. Check their weights too.
    if current == "routewise" or (current == "nimbus" and strategy == "nimbus" and current_remote):
        return
    lighter = _routes_routewise_would_take_in_full(
        services, model_id, cloud_only=strategy == "nimbus"
    )
    if not lighter:
        return
    named = ", ".join(
        f"{endpoint_id} ({share * 100:.3g}% of the heaviest route's weight)"
        for endpoint_id, share in lighter
    )
    raise HTTPException(
        status_code=422,
        detail=(
            "routewise does not split traffic by route weight: it can send any "
            "share of the traffic to every route weighted above 0, so these routes "
            f"would no longer be held to a smaller share: {named}. Set their weight "
            "to 0 to keep them out of routewise, or give every route the same "
            "weight, then switch again"
        ),
    )


async def _finish_router_transition_on_cancellation(
    operation: Awaitable[_T],
) -> _T:
    """Finish an already-started publish step before delivering cancellation."""
    task = asyncio.create_task(operation)
    outer_cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.done() and task.cancelled():
                break
            outer_cancelled = True

    result = task.result()
    if outer_cancelled:
        raise asyncio.CancelledError
    return result


def _is_canonical_model(model_id: str, route) -> bool:
    return bool(route.adapters) and route.adapters[0][0].config.id == model_id


def _route_id_for_entry(adapter, endpoint_id: str) -> str:
    route_metadata = getattr(adapter.config, "route_metadata", None) or {}
    route_id = route_metadata.get("route_id")
    return str(route_id or endpoint_id)


def _baseline_route_entries(route) -> list[tuple[object, float, str]]:
    baseline = getattr(route, BASELINE_ENTRIES_ATTR, None)
    if baseline is None:
        baseline = list(_raw_route_entries(route))
        setattr(route, BASELINE_ENTRIES_ATTR, baseline)
    return list(baseline)


def _removed_baseline_entries(
    route, entries: list[tuple[object, float, str]] | None = None
) -> list[tuple[object, float, str]]:
    """Return the config routes an admin removed from this deployment.

    Only a removal takes a models.yaml route out of the live table (edits and
    resets replace it in place), so a baseline route missing from it is one.
    ``entries`` stands in for the live table, for a table about to be published.
    """
    baseline = getattr(route, BASELINE_ENTRIES_ATTR, None) or []
    live_ids = {
        _route_id_for_entry(adapter, endpoint_id)
        for adapter, _weight, endpoint_id in (
            _raw_route_entries(route) if entries is None else entries
        )
    }
    return [entry for entry in baseline if _route_id_for_entry(entry[0], entry[2]) not in live_ids]


def _identity_entries(
    route, entries: list[tuple[object, float, str]] | None = None
) -> list[tuple[object, float, str]]:
    """Return the routes whose ids a new or edited route must not take.

    A removed config route keeps its ids reserved, its models.yaml ids and the
    endpoint id it served on when deleted (where its saved edit restores it),
    so restoring it never collides with a route added while it was gone.
    ``entries`` stands in for the live table, for a table about to be published.
    """
    entries = _raw_route_entries(route) if entries is None else list(entries)
    removed = _removed_baseline_entries(route, entries)
    removed_ids = {
        _route_id_for_entry(adapter, endpoint_id) for adapter, _w, endpoint_id in removed
    }
    served = getattr(route, REMOVED_ENTRIES_ATTR, None) or {}
    return (
        entries + removed + [entry for route_id, entry in served.items() if route_id in removed_ids]
    )


def _endpoint_holder(
    entries: list[tuple[object, float, str]],
    endpoint_id: str,
    *,
    except_route_id: str,
) -> str | None:
    """Return the id of a route other than ``except_route_id`` holding ``endpoint_id``."""
    for adapter, _weight, entry_endpoint_id in entries:
        entry_route_id = _route_id_for_entry(adapter, entry_endpoint_id)
        if entry_route_id != except_route_id and endpoint_id in {entry_route_id, entry_endpoint_id}:
            return entry_route_id
    return None


def _ensure_endpoint_free(route, route_id: str, endpoint_id: str) -> None:
    """Refuse to serve ``route_id`` on an endpoint id another live route holds.

    Health, latency and weight overrides are keyed by endpoint id, so two routes
    sharing one would share all three; RouteWise refuses such a table outright.
    """
    holder = _endpoint_holder(_raw_route_entries(route), endpoint_id, except_route_id=route_id)
    if holder is not None:
        raise HTTPException(
            status_code=409,
            detail=f"route {holder!r} already uses endpoint id {endpoint_id!r}",
        )


def _route_state_resolver(services) -> Any | None:
    return getattr(services, "route_state_resolver", None)


def _route_state(services, model_id: str, route_id: str) -> RouteState:
    resolver = _route_state_resolver(services)
    return resolver.get(model_id, route_id) if resolver is not None else ENABLED


def _batch_route_resolver(services) -> Any | None:
    return getattr(services, "batch_route_resolver", None)


def _batch_fields(services, model_id: str, route_id: str, adapter) -> dict[str, Any]:
    """A route's batch fields: whether batch work may use it, by choice or by its locality.

    ``batch_allowed`` is the gate batch routing applies: for a lab route it also
    needs its lab machine switched on and the model routed by the shared
    ``FixedRouter`` (``serving.config.batch_routes``), whatever the choice says.
    """
    resolver = _batch_route_resolver(services)
    choice = resolver.choice(model_id, route_id) if resolver is not None else None
    default = default_batch_allowed(adapter)
    lab_routes = not is_lab_route(adapter) or lab_routes_served(
        services.router, getattr(services, "model_router_registry", None), model_id
    )
    return {
        "batch_allowed": route_batch_allowed(resolver, model_id, adapter, lab_routes=lab_routes),
        "batch_allowed_default": default,
        "batch_allowed_choice": choice,
    }


def _usable_route_ids(services, model_id: str, route) -> set[str]:
    """Return the routes selection can pick for a model: effective weight above 0."""
    iter_routes = getattr(services.router, "iter_effective_routes", None)
    if callable(iter_routes):
        for effective in iter_routes():
            if effective.canonical_model_id == model_id:
                return {
                    route_id_for_adapter(adapter)
                    for adapter, weight in effective.adapters
                    if float(weight) > 0
                }
        return set()
    # A lab route serves batch work only: its effective weight is 0 to selection.
    return {
        _route_id_for_entry(adapter, endpoint_id)
        for adapter, weight, endpoint_id in _raw_route_entries(route)
        if float(weight) > 0 and not is_lab_route(adapter)
    }


def _ensure_not_last_usable_route(
    services, model_id: str, route, route_id: str, action: str, *, strategy: str | None = None
):
    """Refuse to leave a served model with no route selection can pick."""
    usable = _usable_route_ids(services, model_id, route)
    if route_id in usable and not usable - {route_id}:
        raise HTTPException(
            status_code=409,
            detail=(
                f"route {route_id!r} is the last enabled route of {model_id}; enable or add "
                f"another route before you {action} it"
            ),
        )
    if (strategy or _strategy_for_model(services, model_id)) == "nimbus":
        admitted_usable = {
            _route_id_for_entry(adapter, endpoint_id)
            for adapter, _weight, endpoint_id in _raw_route_entries(route)
            if _route_id_for_entry(adapter, endpoint_id) in usable
            and getattr(adapter.config, "admission", None) == "nimbus"
        }
        if usable - admitted_usable == {route_id}:
            raise HTTPException(
                status_code=409, detail="Keep at least one enabled cloud route for Nimbus"
            )
        if route_id in admitted_usable and not admitted_usable - {route_id}:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"route {route_id!r} is the last enabled Nimbus admission route of "
                    f"{model_id}; enable or add another admission route before you {action} it"
                ),
            )


def _route_index_for_id(entries: list[tuple[object, float, str]], route_id: str) -> int:
    if not route_id:
        raise HTTPException(status_code=400, detail="unknown route id")
    matches: list[int] = []
    for index, (adapter, _weight, endpoint_id) in enumerate(entries):
        if _route_id_for_entry(adapter, endpoint_id) == route_id:
            matches.append(index)
    if len(matches) > 1:
        raise HTTPException(
            status_code=409,
            detail=(
                f"duplicate provider route id {route_id!r}; set unique endpoint_id values "
                "before editing this route"
            ),
        )
    if matches:
        return matches[0]
    raise HTTPException(status_code=400, detail="unknown route id")


def _validate_canonical_route(services, model_id: str):
    route = services.router.routes.get(model_id)
    if route is None or not _is_canonical_model(model_id, route):
        raise HTTPException(status_code=404, detail=f"Unknown model: {model_id}")
    return route


def _model_exists(services, model_id: str) -> bool:
    return services.router.routes.get(model_id) is not None


def _validate_new_model_id(services, model_id: str) -> str:
    cleaned = model_id.strip()
    if not cleaned:
        raise HTTPException(status_code=422, detail="model_id must not be blank")
    if _model_exists(services, cleaned):
        raise HTTPException(status_code=409, detail=f"Model already exists: {cleaned}")
    return cleaned


def _split_model_route_path(services, model_route_path: str) -> tuple[str, str, Any]:
    for model_id in sorted(services.router.routes, key=len, reverse=True):
        route = services.router.routes[model_id]
        prefix = f"{model_id}/"
        if _is_canonical_model(model_id, route) and model_route_path.startswith(prefix):
            route_id = model_route_path[len(prefix) :]
            if not route_id:
                raise HTTPException(status_code=400, detail="unknown route id")
            if any(
                _nimbus_engine(adapter) and _route_id_for_entry(adapter, endpoint_id) == route_id
                for adapter, _, endpoint_id in _raw_route_entries(route)
            ):
                raise HTTPException(
                    status_code=409, detail="Edit local engines in the model's Nimbus settings"
                )
            return model_id, route_id, route
    raise HTTPException(status_code=404, detail="Unknown model")


def _raise_http(exc: RoutingRuntimeError) -> Any:
    raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


def _target_for_provider(provider: str) -> ProviderTarget:
    try:
        return _runtime_target_for_provider(provider)
    except RoutingRuntimeError as exc:
        _raise_http(exc)


def _edited_endpoint_id(
    model_id: str,
    target: ProviderTarget,
    current_adapter,
    base_url: str,
) -> str:
    """Return the endpoint id a config route serves on once edited onto ``target``."""
    canonical_url = _canonical_base_url(base_url)
    kind = target.kind
    if _same_upstream_target(target, _upstream_provider(current_adapter)):
        if canonical_url is not None and canonical_url == _canonical_base_url(
            current_adapter.config.base_url
        ):
            return endpoint_id_for_adapter(current_adapter)
        kind = getattr(current_adapter, "registered_kind", None) or kind
    return _make_provider_id(model_id, kind, base_url)


def _target_provider_from_request(
    upstream_provider: str,
    openrouter_provider: str | None,
) -> str:
    provider = upstream_provider.strip()
    pin = openrouter_provider.strip().lower() if openrouter_provider else None
    if not provider:
        raise HTTPException(status_code=422, detail="upstream_provider must not be blank")
    if pin is None:
        return provider
    if provider != "openrouter":
        raise HTTPException(
            status_code=422,
            detail="openrouter_provider is only valid when upstream_provider is openrouter",
        )
    if pin in {"auto", "default", "none"}:
        return "openrouter"
    if not OPENROUTER_PROVIDER_RE.fullmatch(pin):
        raise HTTPException(status_code=422, detail="openrouter_provider has invalid characters")
    return f"openrouter[{pin}]"


def _openrouter_sort_from_request(
    upstream_provider: str,
    openrouter_sort: str | None,
) -> str | None:
    try:
        return _runtime_normalize_openrouter_sort(upstream_provider, openrouter_sort)
    except RoutingRuntimeError as exc:
        _raise_http(exc)


def _provider_option_for_target(
    target: ProviderTarget,
    policy: dict[str, frozenset[str]],
) -> ProviderRouteOption:
    return ProviderRouteOption(
        provider=target.provider,
        label=target.label,
        kind=target.kind,
        key_provider=target.key_provider,
        default_base_url=target.default_base_url,
        route_types=_allowed_route_types(_primary_provider_for_target(target), policy),
    )


def _provider_option_for_custom(
    custom: provider_registry.RuntimeProviderDefinition,
    policy: dict[str, frozenset[str]],
    serving_without_key: Collection[str] = (),
) -> ProviderRouteOption:
    return ProviderRouteOption(
        provider=custom.provider,
        label=custom.display_name,
        kind=custom.adapter_kind,
        key_provider=custom.provider,
        default_base_url=custom.default_base_url,
        route_types=_allowed_route_types(custom.provider, policy),
        serves_without_key=custom.provider in serving_without_key,
    )


def _registry_providers() -> set[str]:
    """Return the provider slugs the model registry file declares."""
    return set(_configured_provider_specs())


def _built_in_target_in_use(
    target: ProviderTarget,
    *,
    registry_providers: set[str],
    known_providers: set[str],
) -> bool:
    """Return True when this deployment has shown it uses a built-in target.

    A built-in vendor kind is offered as a route target only where the
    deployment already has a route for it — in the registry file or the live
    route table — or a credential configured for it. A fresh checkout
    therefore advertises no vendor at all: the selector holds whatever the
    operator has wired up, plus their custom providers. A pinned OpenRouter
    entry is a routing preference on the OpenRouter target, never a target of
    its own.
    """
    provider = _primary_provider_for_target(target)
    if provider != target.provider:
        return False
    if provider in registry_providers or provider in known_providers:
        return True
    return bool(dynamic_keys.configured_env_keys_for_provider(provider))


def _provider_options(serving_without_key: Collection[str] = ()) -> list[ProviderRouteOption]:
    """The route targets offered; the custom providers in *serving_without_key* marked so."""
    policy = _route_type_policy()
    custom_by_provider = {
        custom.provider: custom for custom in provider_registry.list_provider_definitions()
    }
    registry_providers = _registry_providers()
    known_providers = set(dynamic_keys.get_known_providers())
    options: list[ProviderRouteOption] = []
    for target in PROVIDER_TARGETS.values():
        if target.provider in custom_by_provider:
            options.append(
                _provider_option_for_custom(
                    custom_by_provider[target.provider], policy, serving_without_key
                )
            )
        elif _built_in_target_in_use(
            target,
            registry_providers=registry_providers,
            known_providers=known_providers,
        ):
            options.append(_provider_option_for_target(target, policy))
    for custom in custom_by_provider.values():
        if custom.provider in PROVIDER_TARGETS:
            continue
        options.append(_provider_option_for_custom(custom, policy, serving_without_key))
    for provider in sorted(known_providers - set(PROVIDER_TARGETS) - set(custom_by_provider)):
        options.append(
            ProviderRouteOption(
                provider=provider,
                label=provider,
                kind=provider,
                key_provider=provider,
                default_base_url="",
                route_types=_allowed_route_types(provider, policy),
            )
        )
    options.sort(key=lambda option: option.label.lower())
    return options


async def _route_provider_options(op_store) -> list[ProviderRouteOption]:
    """The route targets offered, each custom provider that serves without a key now marked so."""
    serving_without_key = await _providers_serving_without_keys(
        op_store,
        [custom.provider for custom in provider_registry.list_provider_definitions()],
    )
    return _provider_options(serving_without_key)


def _pinned_openrouter_provider(adapter) -> str | None:
    pinned = getattr(adapter.config, "openrouter_pinned_provider", None)
    if pinned:
        return str(pinned).strip().lower() or None
    try:
        _base_kind, pin = parse_openrouter_kind(_upstream_provider(adapter))
    except ValueError:
        return None
    return pin


def _openrouter_provider_options(services) -> list[OpenRouterProviderOption]:
    """Return the OpenRouter pins this deployment already routes through.

    These are the pin choices offered before per-model discovery
    (``GET /admin/routing/openrouter-providers``) has run, so the list is the
    deployment's own routing history rather than a fixed set of vendors.
    """
    # Lazy: provider_definitions imports this module for the target table.
    from serving.servers.routers.admin.provider_definitions import _route_adapters

    pins: dict[str, str] = {}
    routes = getattr(getattr(services, "router", None), "routes", None) or {}
    for route in routes.values():
        for adapter in _route_adapters(route):
            pin = _pinned_openrouter_provider(adapter)
            if pin and pin not in pins:
                pins[pin] = _openrouter_provider_label(pin, None)
    return [
        OpenRouterProviderOption(provider=provider, label=label)
        for provider, label in sorted(pins.items())
    ]


def _openrouter_provider_label(slug: str, provider_name: Any) -> str:
    """Display name for an OpenRouter sub-provider pin.

    OpenRouter's endpoint listing supplies the vendor's own name; a pin known
    only by its slug is title-cased, with a variant suffix
    (``minimax/highspeed``) appended in words.
    """
    base_slug, separator, suffix = slug.partition("/")
    label = str(provider_name).strip() if provider_name else ""
    if not label:
        label = re.sub(r"[-_.]+", " ", base_slug).title()

    if separator and label and suffix:
        suffix_label = re.sub(r"[-_.]+", " ", suffix).title()
        if suffix_label.lower() not in label.lower():
            label = f"{label} {suffix_label}"
    return label or slug


def _openrouter_endpoint_provider_slug(endpoint: dict[str, Any]) -> str | None:
    tag = endpoint.get("tag")
    if isinstance(tag, str) and tag.strip():
        slug = tag.strip().lower()
        if OPENROUTER_PROVIDER_RE.fullmatch(slug):
            return slug

    provider_name = endpoint.get("provider_name")
    if isinstance(provider_name, str) and provider_name.strip():
        slug = re.sub(r"[^a-z0-9_.-]+", "-", provider_name.strip().lower()).strip("-")
        if slug and OPENROUTER_PROVIDER_RE.fullmatch(slug):
            return slug
    return None


def _parse_openrouter_provider_options(payload: dict[str, Any]) -> list[OpenRouterProviderOption]:
    data = payload.get("data")
    endpoints = data.get("endpoints") if isinstance(data, dict) else None
    if not isinstance(endpoints, list):
        return []

    providers: list[OpenRouterProviderOption] = []
    seen: set[str] = set()
    # One vendor name per base slug: the first endpoint's name labels every
    # variant, so "deepinfra/fp8" and "deepinfra/bf16" read as one vendor.
    base_names: dict[str, Any] = {}
    for endpoint in endpoints:
        if not isinstance(endpoint, dict):
            continue
        slug = _openrouter_endpoint_provider_slug(endpoint)
        if not slug or slug in seen:
            continue
        base_slug = slug.split("/", 1)[0]
        provider_name = base_names.setdefault(base_slug, endpoint.get("provider_name"))
        providers.append(
            OpenRouterProviderOption(
                provider=slug,
                label=_openrouter_provider_label(slug, provider_name),
            )
        )
        seen.add(slug)
    return providers


async def _fetch_openrouter_endpoint_payload(provider_model_id: str) -> dict[str, Any]:
    try:
        return await _runtime_fetch_openrouter_endpoint_payload(provider_model_id)
    except RoutingRuntimeError as exc:
        _raise_http(exc)


async def _fetch_openrouter_provider_options(
    provider_model_id: str,
) -> list[OpenRouterProviderOption]:
    payload = await _fetch_openrouter_endpoint_payload(provider_model_id)
    providers = _parse_openrouter_provider_options(payload)
    return providers


async def _openrouter_pricing_for_target(
    *,
    provider_model_id: str,
    target: ProviderTarget,
    openrouter_sort: str | None,
) -> OpenRouterEndpointPricing | None:
    _base_kind, pinned_provider = parse_openrouter_kind(target.kind)
    if not pinned_provider:
        return None
    try:
        payload = await _fetch_openrouter_endpoint_payload(provider_model_id)
    except HTTPException as exc:
        logger.warning(
            "Failed to fetch OpenRouter endpoint pricing for model=%s provider=%s: %s",
            provider_model_id,
            pinned_provider,
            exc.detail,
        )
        return None
    except Exception as exc:
        logger.warning(
            "Failed to fetch OpenRouter endpoint pricing for model=%s provider=%s: %s",
            provider_model_id,
            pinned_provider,
            exc,
        )
        return None
    pricing = _parse_openrouter_endpoint_pricing(payload, pinned_provider)
    if pricing is None:
        logger.warning(
            "OpenRouter endpoint pricing unavailable for model=%s provider=%s",
            provider_model_id,
            pinned_provider,
        )
    return pricing


_PRICE_FIELDS = ("pricing", "pricing_currency", "pricing_schedule", "pricing_source")


async def _apply_openrouter_endpoint_pricing(
    cfg: dict[str, Any],
    *,
    provider_model_id: str,
    target: ProviderTarget,
    openrouter_sort: str | None,
    catalog_config: Any,
    keep_endpoint_price: bool = False,
) -> None:
    """Price a route as OpenRouter lists its pinned endpoint, else as *catalog_config* does.

    ``cfg`` is cloned from a live route, which can carry an earlier pin's
    price, so the fallback is the catalog's: what every rebuild starts from.
    ``keep_endpoint_price`` is for a route that stays on its pin and model: a
    failed listing leaves the price it has.
    """
    endpoint_pricing = await _openrouter_pricing_for_target(
        provider_model_id=provider_model_id,
        target=target,
        openrouter_sort=openrouter_sort,
    )
    route_metadata = dict(cfg.get("route_metadata") or {})
    if endpoint_pricing is None:
        if keep_endpoint_price and route_metadata.get("pricing_source") == "openrouter_endpoint":
            return
        catalog = _config_to_dict(catalog_config)
        cfg.update({name: catalog[name] for name in _PRICE_FIELDS if name in catalog})
        route_metadata.pop("pricing_source", None)
        route_metadata.pop("pricing_provider", None)
        cfg["route_metadata"] = route_metadata
        return
    cfg["pricing"] = endpoint_pricing.pricing
    if get_accounting_policy().native:
        # OpenRouter quotes USD; on another ledger the route says so, whatever
        # its model declares. A USD ledger's routes keep the shape they had.
        cfg["pricing_currency"] = USD
    # OpenRouter's endpoint-specific price is authoritative for this route; a
    # model-level provider schedule must not overwrite it later.
    cfg["pricing_schedule"] = None
    cfg["pricing_source"] = None
    route_metadata["pricing_source"] = "openrouter_endpoint"
    route_metadata["pricing_provider"] = endpoint_pricing.provider
    cfg["route_metadata"] = route_metadata


def _upstream_provider(adapter) -> str:
    pinned = getattr(adapter.config, "openrouter_pinned_provider", None)
    if pinned:
        return str(pinned)
    # A route relabelled via `provider:` in models.yaml carries its real
    # upstream identity in metadata. There, config.provider is only the
    # analytics label and would not resolve to a ProviderTarget.
    route_metadata = getattr(adapter.config, "route_metadata", None) or {}
    upstream = route_metadata.get("upstream_provider")
    if isinstance(upstream, str) and upstream.strip():
        return upstream.strip()
    return str(adapter.config.provider)


def _openrouter_sort(adapter) -> str | None:
    raw = getattr(adapter.config, "openrouter_sort", None)
    if raw:
        return str(raw)
    route_metadata = getattr(adapter.config, "route_metadata", None) or {}
    raw = route_metadata.get("openrouter_sort")
    return str(raw) if raw else None


def _route_provider(adapter) -> str:
    route_metadata = getattr(adapter.config, "route_metadata", None) or {}
    provider = route_metadata.get("route_provider")
    if provider:
        return str(provider)
    return _upstream_provider(adapter)


class _BaseUrlNotResolved(HTTPException):
    """HTTP-facing wrapper for transient DNS host resolution failure."""


class _PrivateUpstreamRefused(HTTPException):
    """HTTP-facing wrapper for private/loopback upstream refusal."""


_RoutesNotResolved = RoutesNotResolvedError


async def _committed_view(
    services: AppServices, op_store, model_id: str
) -> tuple[AppServices, str | None, StrategySnapshot | None]:
    """The model's stored routes and strategy, and the snapshot to write them under.

    For an edit that takes a route out of service: another gateway process may
    already have taken out the others. Pass the snapshot to
    :func:`_fenced_store`, which refuses the write if the model changed since.
    Without a configuration store there is one process: its live routes, and None.
    """
    store = app_config.attached_store()
    if store is None:
        if services.routing_sync is not None:
            raise HTTPException(503, "Could not verify the current routing policy. Retry.")
        return services, None, None
    snapshot = await StrategySnapshot.read(store, op_store, model_id)
    view, created = await _strategy_view(services, op_store, snapshot, strict=False)
    if created:
        services.routing_reconciler._discard_unused_adapters(created)
    strategy = committed_model_strategy(
        services,
        model_id,
        nimbus_routes.decode(snapshot.settings.get(nimbus_routes.SETTING_KEY)),
        snapshot.settings.get(_model_strategy_setting_key(model_id)),
    )
    return view, strategy, snapshot


@asynccontextmanager
async def _fenced_store(op_store, snapshot: StrategySnapshot | None):
    """The store to write with; 409 when the model's routes changed since *snapshot*."""
    store = app_config.attached_store() if snapshot is not None else None
    if snapshot is None or store is None:
        yield op_store
        return
    async with store.transaction() as tx, tx.connection() as conn:
        await snapshot.lock_for_write(conn)
        yield op_store.on_connection(conn)


async def _check_route_delete(
    services: AppServices, op_store, model_id: str, route, route_id: str
) -> StrategySnapshot | None:
    """Refuse a delete the stored routes do not allow; return the snapshot to write it under."""
    # Deleting the only route removes the model, which this process must not
    # decide from a table another process has since changed.
    only_route = all(
        _route_id_for_entry(adapter, endpoint_id) == route_id
        for adapter, _weight, endpoint_id in _raw_route_entries(route)
    )
    view, strategy, snapshot = await _committed_view(services, op_store, model_id)
    stored = view.router.routes[model_id]
    if not only_route:
        _ensure_not_last_usable_route(view, model_id, stored, route_id, "delete", strategy=strategy)
    if snapshot is not None:
        others = {
            _route_id_for_entry(adapter, endpoint_id)
            for adapter, _weight, endpoint_id in _raw_route_entries(stored)
        } - {route_id}
        others = {other for other in others if not snapshot.states.get(model_id, other).removed}
        if only_route == bool(others):
            raise HTTPException(409, "The model's routes changed. Reload before deleting one.")
    return snapshot


def reset_unresolved_host_state() -> None:
    """Clear the process-wide negative DNS cache used during background rebuilds."""
    _runtime_reset_unresolved_host_state()


def _normalize_base_url(base_url: str) -> str:
    try:
        return _runtime_normalize_base_url(base_url)
    except RoutingRuntimeError as exc:
        _raise_http(exc)


async def _resolve_base_url_host(hostname: str, port: int | None, *, rebuilt: bool) -> list[str]:
    try:
        return await _runtime_resolve_base_url_host(
            hostname,
            port,
            rebuilt=rebuilt,
            dns_timeout_sec=BASE_URL_DNS_TIMEOUT_SEC,
            unresolved_retry_sec=UNRESOLVED_HOST_RETRY_SEC,
            monotonic_fn=time.monotonic,
            getaddrinfo_fn=socket.getaddrinfo,
        )
    except BaseUrlNotResolvedError as exc:
        raise _BaseUrlNotResolved(status_code=422, detail=exc.detail) from exc
    except RoutingRuntimeError as exc:
        _raise_http(exc)


def _refuse_query_or_fragment(base_url: str) -> None:
    try:
        _runtime_refuse_query_or_fragment(base_url)
    except RoutingRuntimeError as exc:
        _raise_http(exc)


async def _validate_base_url(base_url: str, *, rebuilt: bool = False) -> str:
    try:
        return await _runtime_validate_base_url(
            base_url,
            rebuilt=rebuilt,
            dns_timeout_sec=BASE_URL_DNS_TIMEOUT_SEC,
            unresolved_retry_sec=UNRESOLVED_HOST_RETRY_SEC,
            monotonic_fn=time.monotonic,
            resolve_host_fn=_resolve_base_url_host,
        )
    except _BaseUrlNotResolved:
        raise
    except BaseUrlNotResolvedError as exc:
        raise _BaseUrlNotResolved(status_code=422, detail=exc.detail) from exc
    except PrivateUpstreamRefusedError as exc:
        raise _PrivateUpstreamRefused(status_code=422, detail=exc.detail) from exc
    except RoutingRuntimeError as exc:
        _raise_http(exc)


def _validate_base_url_for_target(target: ProviderTarget, base_url: str) -> None:
    try:
        _runtime_validate_base_url_for_target(target, base_url)
    except RoutingRuntimeError as exc:
        _raise_http(exc)


def _refuse_openrouter_pin_elsewhere(target: ProviderTarget, base_url: str) -> None:
    try:
        _runtime_refuse_openrouter_pin_elsewhere(target, base_url)
    except RoutingRuntimeError as exc:
        _raise_http(exc)


_UNCLONEABLE_ENDPOINT_FACTS = ("null_cache_details_means_miss",)


def _config_to_dict(
    config: Any,
    *,
    strip_route_capabilities: bool = False,
    same_provider: bool = False,
    keep_route_metadata: bool = False,
) -> dict[str, Any]:
    return _runtime_config_to_dict(
        config,
        strip_route_capabilities=strip_route_capabilities,
        same_provider=same_provider,
        keep_route_metadata=keep_route_metadata,
    )


def _carry_endpoint_facts_if_unmoved(
    cfg: dict[str, Any],
    *,
    current_adapter: Any,
    base_url: str,
) -> None:
    """Re-apply endpoint-specific facts when an edit did not repoint the route.

    Rotating a credential leaves the route pointing at the same server, so a
    probe result taken against it still holds. Anything that changes the kind or
    the base URL points it somewhere unprobed, and the fact is dropped -- the
    caller re-declares it in config once the new endpoint has been probed.

    Both halves are needed. ``endpoint_id`` alone is too coarse: it collapses to
    ``<service>-api`` for a remote provider, so two different hosts on the same
    service share one. A raw base-URL comparison is too fine: it would read a
    re-spelling as a move.
    """
    current = getattr(current_adapter, "config", None)
    if current is None:
        return
    if cfg.get("endpoint_id") != getattr(current, "endpoint_id", None):
        return
    canonical = _canonical_base_url(base_url)
    if canonical is None or canonical != _canonical_base_url(getattr(current, "base_url", None)):
        return
    for name in _UNCLONEABLE_ENDPOINT_FACTS:
        value = getattr(current, name, None)
        if value:
            cfg[name] = value


def _unique(values: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


async def _active_env_keys_for_provider(op_store, key_provider: str) -> list[str]:
    disabled_hashes: set[str] = set()
    try:
        disabled_hashes = set(await op_store.list_disabled_provider_env_key_hashes(key_provider))
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Failed to load disabled env keys for {key_provider}: {exc}",
        ) from exc

    active_keys: list[str] = []
    for key in dynamic_keys.env_key_candidates(key_provider):
        key_hash = dynamic_keys.env_key_hash(key)
        if key_hash in disabled_hashes or dynamic_keys.is_env_key_disabled(
            key_provider,
            key_hash,
        ):
            continue
        active_keys.append(key)
    return active_keys


async def _active_db_keys(op_store, key_provider: str) -> set[str]:
    """Return the raw values of *key_provider*'s active key rows; a 503 if unreadable."""
    try:
        return set(await op_store.list_provider_keys_full(key_provider))
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Failed to load provider keys for {key_provider}: {exc}",
        ) from exc


async def _withhold_disabled_keys(
    op_store, adapter, *, key_provider: str, api_key_id: str | None
) -> None:
    """Take a disabled pinned key out of a restored route's pool, keeping the binding.

    The key stays in the route's config, which is what binds the route to it,
    so the credential reconcile puts it back in the pool once the key is
    enabled, as it does for a route that was serving when the key was disabled.
    """
    if api_key_id is None or api_key_id.startswith("env:"):
        return
    active_keys = await _active_db_keys(op_store, key_provider)
    configured = [*(adapter.config.api_keys or []), adapter.config.api_key]
    if all(key in active_keys for key in configured if key):
        return
    pool = getattr(adapter, "_key_pool", None)
    if pool is None:
        # Nothing to take the key out of: the route would serve it.
        raise HTTPException(status_code=409, detail="Provider key is disabled")
    for key in pool.snapshot_keys():
        if key not in active_keys:
            pool.remove_key(key)


async def _serves_without_keys(op_store, key_provider: str) -> bool:
    """Whether *key_provider* is a custom provider recorded as taking no API key.

    Such a provider is a server that takes none -- a vLLM or SGLang engine
    started without ``--api-key``, Ollama -- which an administrator created
    without a key (``POST /admin/provider-definitions``), so its routes send
    no ``Authorization`` header. A key added later on the Keys tab joins every
    such route's adapter, which promotes it to a key pool
    (``dynamic_keys.add_key_to_provider``).

    It is a recorded choice, never inferred from a provider having no key now,
    which is also what a provider whose last key was deleted, or a backup
    restored without its secrets, looks like. So all of these must hold:

    - it is a custom provider registered here: a built-in one is an API that
      needs its key;
    - its definition row, read now rather than from this process's registry,
      which another process may have left stale, is active and has
      ``serves_without_key``. Adding a key row clears that for good
      (the ``provider_key_added`` trigger);
    - it has no key row, disabled ones included: disabling a provider's last
      key stops its routes;
    - no environment or catalog key pools under its name, and none has been
      disabled or removed: once disabled, such a key is in no pool and no
      adapter's candidates, only in ``disabled_provider_env_keys``.

    Raises:
        HTTPException: 503 when the provider's definition or keys cannot be read.
    """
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
        disabled_env_keys = await op_store.list_disabled_provider_env_key_hashes(key_provider)
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Failed to load provider keys for {key_provider}: {exc}",
        ) from exc
    return not disabled_env_keys


async def _providers_serving_without_keys(op_store, providers: Iterable[str]) -> set[str]:
    """The *providers* that serve without a key now, by :func:`_serves_without_keys`.

    Only a custom provider registered here can, so no other is read. This is
    shown to an administrator, never relied on: a route's key material is
    resolved again when it is saved. So a provider whose records cannot be read
    is left out, as needing a key, with a warning, and the response it is part
    of still answers.
    """
    serving: set[str] = set()
    if op_store is None:
        return serving
    for provider in sorted(set(providers)):
        if provider_registry.get_provider_definition(provider) is None:
            continue
        try:
            if await _serves_without_keys(op_store, provider):
                serving.add(provider)
        except HTTPException as exc:
            logger.warning(
                "Could not tell whether provider %s serves without a key: %s",
                provider,
                exc.detail,
            )
    return serving


def _read_as_openrouter_pin(provider: str) -> bool:
    """Whether :func:`_target_for_provider` reads *provider* as an OpenRouter pin.

    It does for want of any provider by that name: no custom definition here,
    no built-in target and no provider this process knows keys for.
    """
    return (
        provider_registry.get_provider_definition(provider) is None
        and provider not in PROVIDER_TARGETS
        and provider not in dynamic_keys.get_known_providers()
        and OPENROUTER_PROVIDER_RE.fullmatch(provider) is not None
    )


async def _load_unsynced_provider(op_store, provider: str) -> None:
    """Register *provider*'s stored definition when this process has not loaded it yet.

    A process loads a custom provider created on another one at its next
    routing refresh (:mod:`serving.config.routing_sync`). A route save, edit
    or Verify naming the provider can reach this process first: the Connect
    GPU server dialog creates the provider and saves its models at once.
    Until then :func:`_target_for_provider` would read the name as an
    OpenRouter provider pin, so only such a name is looked up. The definition
    is registered as the refresh registers it
    (``provider_registry.apply_provider_definitions_at_boot``): never a
    disabled one, nor one under a name the code or the model catalog manages,
    except a route's provider label.

    Raises:
        HTTPException: 503 when the definition cannot be read.
    """
    if op_store is None or not provider or not _read_as_openrouter_pin(provider):
        return
    try:
        row = await op_store.get_provider_definition(provider)
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Failed to load the definition of provider {provider}: {exc}",
        ) from exc
    if row is None or getattr(row, "status", "active") != "active":
        return

    specs = _configured_provider_specs()
    if provider in _config_managed_provider_names(specs) and provider not in (
        config_route_provider_labels(specs)
    ):
        return
    provider_registry.register_provider_definition(row)
    logger.info("Loaded custom provider %s ahead of this process's routing refresh", provider)


async def _resolve_key_material(
    op_store,
    *,
    key_provider: str,
    api_key_id: str | None,
    restoring: bool = False,
) -> tuple[str | None, list[str] | None]:
    # Pre-commit key resolution for verification/preview adapters stays strictly
    # side-effect-free; RoutingReconciler stages and commits tier declarations
    # and DB-key provenance atomically upon publication.
    if _runtime_snapshot.has_async_store_method(op_store, "list_provider_env_key_min_roles"):
        try:
            await op_store.list_provider_env_key_min_roles(key_provider)
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail=f"Failed to load env key tier reservations for {key_provider}: {exc}",
            ) from exc
    if _runtime_snapshot.has_async_store_method(op_store, "list_provider_key_min_roles"):
        try:
            await op_store.list_provider_key_min_roles(key_provider)
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail=f"Failed to load DB key tier reservations for {key_provider}: {exc}",
            ) from exc

    if api_key_id is None:
        keys = await _active_env_keys_for_provider(op_store, key_provider)
        try:
            bound_ids: set[str] = set()
            if _runtime_snapshot.has_async_store_method(
                op_store, "list_all_provider_route_configs"
            ) and _runtime_snapshot.has_async_store_method(
                op_store, "list_all_provider_route_candidates"
            ):
                bound_ids = await dynamic_keys._list_route_bound_db_key_ids(op_store)
            if bound_ids:
                excluded_key_ids = bound_ids
                db_keys = await op_store.list_provider_keys_full(
                    key_provider,
                    exclude_ids=excluded_key_ids,
                )
            else:
                db_keys = await op_store.list_provider_keys_full(key_provider)
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail=f"Failed to load provider keys for {key_provider}: {exc}",
            ) from exc
        keys.extend(db_keys)
        keys = _unique([key for key in keys if key.strip()])
        if not keys:
            if await _serves_without_keys(op_store, key_provider):
                return None, None
            raise HTTPException(
                status_code=400,
                detail=f"No API keys configured for provider {key_provider!r}",
            )
        return None, keys

    if api_key_id.startswith("env:"):
        for raw in await _active_env_keys_for_provider(op_store, key_provider):
            if dynamic_keys.env_key_id(raw) == api_key_id:
                return None, [raw]
        raise HTTPException(status_code=404, detail="Env provider key not found")

    row = await op_store.get_provider_key_full(api_key_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Provider key not found")
    row_provider, raw_key = row
    if row_provider != key_provider:
        raise HTTPException(
            status_code=400,
            detail=f"Provider key belongs to {row_provider!r}, expected {key_provider!r}",
        )
    if not restoring and raw_key not in await _active_db_keys(op_store, key_provider):
        raise HTTPException(status_code=409, detail="Provider key is disabled")
    return None, [raw_key]


async def _api_key_ref(
    op_store,
    *,
    key_provider: str,
    api_key_id: str | None,
    sends_no_key: bool = False,
    key_lists: dict[tuple[str, str], Any] | None = None,
) -> ProviderRouteApiKeyRef:
    """The key a route lists: the one it is bound to, or its provider's.

    *sends_no_key* says the route's live adapter holds no key at all
    (:func:`_sends_no_key`), as a route to a custom provider serving without
    one does; a route bound to no key then lists ``No key``, which is what it
    sends, rather than its provider's keys.

    *key_lists* keeps the keys read for each provider through one request, so
    a listing of many routes reads each provider's once.
    """
    if key_lists is None:
        key_lists = {}
    if api_key_id is None:
        if sends_no_key:
            return ProviderRouteApiKeyRef(
                id=None,
                provider=key_provider,
                label="No key",
                key_prefix=None,
                source="none",
            )
        return ProviderRouteApiKeyRef(
            id=None,
            provider=key_provider,
            label="Provider default",
            key_prefix=None,
            source="default",
        )
    if api_key_id.startswith("env:"):
        env_keys = key_lists.get(("env", key_provider))
        if env_keys is None:
            env_keys = await _active_env_keys_for_provider(op_store, key_provider)
            key_lists["env", key_provider] = env_keys
        for raw in env_keys:
            if dynamic_keys.env_key_id(raw) == api_key_id:
                return ProviderRouteApiKeyRef(
                    id=api_key_id,
                    provider=key_provider,
                    label=None,
                    key_prefix=mask_provider_key(raw),
                    source="env",
                )
        return ProviderRouteApiKeyRef(
            id=api_key_id,
            provider=key_provider,
            label="Missing key",
            key_prefix=None,
            source="missing",
        )

    rows = key_lists.get(("db", key_provider))
    if rows is None:
        rows = key_lists["db", key_provider] = await op_store.list_provider_keys(key_provider)
    for row in rows:
        if row.id == api_key_id:
            return ProviderRouteApiKeyRef(
                id=row.id,
                provider=row.provider,
                label=row.label,
                key_prefix=row.key_prefix,
                source="db",
            )
    return ProviderRouteApiKeyRef(
        id=api_key_id,
        provider=key_provider,
        label="Missing key",
        key_prefix=None,
        source="missing",
    )


def _resolve_provider_model_id(
    model_id: str,
    upstream_provider: str,
    route_entries: list[tuple[object, float, str]],
    current_adapter,
) -> str:
    current_provider = _upstream_provider(current_adapter)
    current_provider_model_id = getattr(current_adapter.config, "provider_model_id", None)
    if upstream_provider == current_provider and current_provider_model_id:
        return str(current_provider_model_id)
    if upstream_provider == current_provider:
        return model_id

    for adapter, _weight, _endpoint_id in route_entries:
        if _upstream_provider(adapter) == upstream_provider:
            provider_model_id = getattr(adapter.config, "provider_model_id", None)
            if provider_model_id:
                return str(provider_model_id)

    target = _target_for_provider(upstream_provider)
    base_kind, _pinned = parse_openrouter_kind(target.kind)
    if base_kind == "openrouter":
        for adapter, _weight, _endpoint_id in route_entries:
            if getattr(adapter.config, "provider", None) == "openrouter":
                provider_model_id = getattr(adapter.config, "provider_model_id", None)
                if provider_model_id:
                    return str(provider_model_id)

    raise HTTPException(
        status_code=400,
        detail=f"{upstream_provider} is not configured for {model_id} yet",
    )


def _relabelled_analytics_label(adapter) -> str | None:
    return _runtime_relabelled_analytics_label(getattr(adapter, "config", None))


def _preserve_route_semantics(
    cfg: dict[str, Any],
    *,
    current_adapter,
    upstream_provider: str,
    route_id: str,
) -> None:
    route_metadata = dict(cfg.get("route_metadata") or {})
    preserved_policy_meta = _preserved_catalog_route_metadata(current_adapter.config)
    if preserved_policy_meta:
        for key, value in preserved_policy_meta.items():
            route_metadata.setdefault(key, value)
    route_metadata["route_id"] = route_id
    route_metadata["route_provider"] = _route_provider(current_adapter)
    route_metadata["upstream_provider"] = upstream_provider
    route_metadata["openrouter_sort"] = cfg.get("openrouter_sort")

    # A route relabelled in models.yaml keeps its dashboard label across
    # updates and restarts. Its key pool follows the (possibly new) upstream.
    analytics_label = _relabelled_analytics_label(current_adapter)
    if analytics_label is not None:
        cfg["provider"] = analytics_label
        route_metadata["key_provider"] = upstream_provider

    provider_type = _route_type(current_adapter)
    cfg["provider_type"] = provider_type
    route_metadata["provider_type"] = provider_type
    cfg["route_metadata"] = route_metadata


def _quota_limit_for_adapter(adapter) -> int | None:
    if _route_type(adapter) != "quota":
        return None
    quota = getattr(adapter.config, "quota", None)
    if not isinstance(quota, dict):
        return None
    raw_limit = quota.get("limit")
    return int(raw_limit) if raw_limit is not None else None


def _is_runtime_candidate(adapter) -> bool:
    route_metadata = getattr(adapter.config, "route_metadata", None)
    return isinstance(route_metadata, dict) and route_metadata.get("runtime_candidate") is True


def _is_runtime_created_route(route) -> bool:
    return getattr(route, BASELINE_ENTRIES_ATTR, None) == []


def _is_config_model(route) -> bool:
    """Whether *route* was registered from the model catalog, not created at runtime.

    A runtime model stores an empty baseline. A catalog model has either no
    baseline yet or the entries the catalog gave it.
    """
    return not _is_runtime_created_route(route)


def _route_is_runtime_candidate(services, model_id: str, route_id: str) -> bool:
    try:
        route = _validate_canonical_route(services, model_id)
        entries = _raw_route_entries(route)
        adapter, _weight, _endpoint_id = entries[_route_index_for_id(entries, route_id)]
    except Exception:
        return False
    return _is_runtime_candidate(adapter)


def _concurrency_limit_for_adapter(adapter) -> int | None:
    if _route_type(adapter) != "concurrency":
        return None
    concurrency = getattr(adapter.config, "concurrency", None)
    if not isinstance(concurrency, dict):
        return None
    raw_limit = concurrency.get("limit")
    return int(raw_limit) if raw_limit is not None else None


def _validate_positive_weight(weight: float) -> float:
    try:
        return _runtime_validate_positive_weight(weight)
    except RoutingRuntimeError as exc:
        _raise_http(exc)


_DECLARED_CAPABILITIES = "declared_capabilities"
_CAPABILITY_BASELINE = "capability_baseline"
_BASELINE_TOKEN_LIMITS_DECLARED = "capability_baseline_token_limits_declared"


def _config_capabilities(config) -> dict[str, Any]:
    """Return the capability values a route config serves with.

    The four limits, and its reasoning-effort map when it has one: a route
    without one stores and reports exactly what it did before the map existed.
    """
    capabilities: dict[str, Any] = {
        "context_length": int(config.context_length),
        "max_output_length": int(config.max_output_length),
        "input_modalities": list(config.input_modalities or ["text"]),
        "supports_tools": bool(config.supports_tools),
    }
    effort_map = getattr(config, EFFORT_MAP_FIELD, None)
    if effort_map:
        capabilities[EFFORT_MAP_FIELD] = dict(effort_map)
    return capabilities


def _with_kept_effort_map(
    route, route_id: str, capabilities: dict[str, Any] | None, *, sent: bool
) -> dict[str, Any] | None:
    """``capabilities``, keeping the route's current effort override when the body named none.

    The map is the one optional value of an override. Left out of a save, the
    route keeps the effort setting it has -- its console map if one is set --
    so a client that only knows the four (an older console, a script) never
    clears one. ``null`` asks for the route's own map (models.yaml or its
    creation); a map sets it.
    """
    if sent or capabilities is None:
        return capabilities
    current = (getattr(route, CAPABILITY_OVERRIDES_ATTR, None) or {}).get(route_id) or {}
    kept = current.get(EFFORT_MAP_FIELD)
    return {**capabilities, EFFORT_MAP_FIELD: kept} if kept else capabilities


def _refuse_unmappable_effort(adapter, capabilities: dict[str, Any] | None) -> None:
    """422 for an effort map on a route whose adapter never sends ``reasoning_effort``."""
    if (
        capabilities is not None
        and capabilities.get(EFFORT_MAP_FIELD)
        and not getattr(adapter, "forwards_reasoning_effort", False)
    ):
        raise HTTPException(
            status_code=422,
            detail=(
                f"{EFFORT_MAP_FIELD} applies only to a route whose adapter sends "
                "reasoning_effort (an OpenAI-compatible route); this one does not"
            ),
        )


def _require_served_effort_map(adapter, capabilities: dict[str, Any] | None) -> None:
    """409 unless the live route now serves the effort map a capability save asked for.

    Read back from the adapter that serves requests, so a save is reported as
    done only when this process's route uses it. ``None`` (a reset, or an
    override without a map) asks for the baseline's map.
    """
    config = adapter.config
    wanted = (capabilities or {}).get(EFFORT_MAP_FIELD)
    if wanted is None:
        wanted = _baseline_capabilities(config).get(EFFORT_MAP_FIELD)
    served = getattr(config, EFFORT_MAP_FIELD, None) or {}
    if list(read_effort_map(wanted).items()) != list(served.items()):
        raise HTTPException(
            status_code=409,
            detail=(
                "The capability change was saved, but this route is not serving the "
                "saved reasoning-effort map; reload the route and check it"
            ),
        )


def _drop_unmappable_effort(adapter) -> None:
    """Clear an effort map a rebuilt route cannot carry (its new adapter sends no effort).

    A target edit clones the route's config, map included; one that moves the
    route to an adapter without ``reasoning_effort`` leaves nothing to translate,
    so the map -- live and in the baseline -- goes rather than ride along unused.
    """
    if getattr(adapter, "forwards_reasoning_effort", False):
        return
    config = adapter.config
    setattr(config, EFFORT_MAP_FIELD, {})
    route_metadata = getattr(config, "route_metadata", None)
    baseline = (
        route_metadata.get(_CAPABILITY_BASELINE) if isinstance(route_metadata, dict) else None
    )
    if isinstance(baseline, dict) and baseline.get(EFFORT_MAP_FIELD):
        route_metadata[_CAPABILITY_BASELINE] = {**baseline, EFFORT_MAP_FIELD: None}


def _baseline_capabilities(config) -> dict[str, Any]:
    """Return a route's capabilities without any admin override."""
    route_metadata = getattr(config, "route_metadata", None) or {}
    baseline = route_metadata.get(_CAPABILITY_BASELINE)
    return dict(baseline) if isinstance(baseline, dict) else _config_capabilities(config)


def _declared_capabilities(adapter) -> dict[str, Any] | None:
    """Return the capabilities a runtime route persists, or None if it declared none.

    This is the route's own declaration, never an admin override on top of it:
    the override has its own row, and resetting it returns to this value.
    """
    config = adapter.config
    route_metadata = getattr(config, "route_metadata", None)
    if (
        not isinstance(route_metadata, dict)
        or route_metadata.get(_DECLARED_CAPABILITIES) is not True
    ):
        return None
    declared = _baseline_capabilities(config)
    if EFFORT_MAP_FIELD in declared:
        # Stored as ordered pairs: a JSONB object would lose the offer order.
        declared[EFFORT_MAP_FIELD] = stored_effort_map(read_effort_map(declared[EFFORT_MAP_FIELD]))
    return declared


def _apply_capability_overrides(route, entries: list[tuple[object, float, str]]) -> None:
    """Give each entry its admin capability override, or its baseline when it has none.

    Idempotent, and run on every adapter a route installs, so an override
    survives whatever rebuilds the route (a target edit, a reset, an added
    route) and a cleared one leaves no trace. The config is changed in place:
    adapters and routers read these four fields on each request, so the next
    request is served with them, and an adapter's identity, endpoint id and
    RouteWise state stay as they were. An override's window and output limit
    count as declared (``ModelConfig.token_limits_declared``); a reset gives the
    route back its own.
    """
    overrides = getattr(route, CAPABILITY_OVERRIDES_ATTR, None) or {}
    for adapter, _weight, endpoint_id in entries:
        config = adapter.config
        route_metadata = dict(getattr(config, "route_metadata", None) or {})
        baseline = route_metadata.get(_CAPABILITY_BASELINE)
        override = overrides.get(_route_id_for_entry(adapter, endpoint_id))
        if override is not None:
            if not isinstance(baseline, dict):
                baseline = _config_capabilities(config)
                route_metadata[_CAPABILITY_BASELINE] = baseline
                route_metadata[_BASELINE_TOKEN_LIMITS_DECLARED] = (
                    getattr(config, "token_limits_declared", False) is True
                )
            target = override
            limits_declared = True
        elif isinstance(baseline, dict):
            del route_metadata[_CAPABILITY_BASELINE]
            target = baseline
            limits_declared = route_metadata.pop(_BASELINE_TOKEN_LIMITS_DECLARED, False) is True
        else:
            continue
        config.context_length = int(target["context_length"])
        config.max_output_length = int(target["max_output_length"])
        config.token_limits_declared = limits_declared
        config.input_modalities = list(target["input_modalities"])
        config.supports_tools = bool(target["supports_tools"])
        # The effort map is optional in an override: one without it (every row
        # stored before it existed) keeps the baseline's map. Only an adapter
        # that sends reasoning_effort carries one.
        effort_map = target.get(EFFORT_MAP_FIELD)
        if effort_map is None:
            effort_map = baseline.get(EFFORT_MAP_FIELD)
        forwards = getattr(adapter, "forwards_reasoning_effort", False)
        setattr(config, EFFORT_MAP_FIELD, read_effort_map(effort_map) if forwards else {})
        config.route_metadata = route_metadata


def _jsonb_value(raw: Any) -> Any:
    """Decode a JSONB column read back without a codec, which asyncpg returns as text."""
    return json.loads(raw) if isinstance(raw, str) else raw


def _validate_create_route_type_for_provider(route_type: str, upstream_provider: str) -> None:
    try:
        _runtime_validate_create_route_type_for_provider(route_type, upstream_provider)
    except RoutingRuntimeError as exc:
        _raise_http(exc)


def _validate_resource_route_target(route_type: str, target: ProviderTarget) -> None:
    try:
        _runtime_validate_resource_route_target(route_type, target)
    except RoutingRuntimeError as exc:
        _raise_http(exc)


def _validate_route_type_for_strategy(
    route_type: str, strategy: str, *, admission: str | None = None, nimbus_routewise: bool = False
) -> None:
    try:
        _runtime_validate_route_type_for_strategy(
            route_type, strategy, admission=admission, nimbus_routewise=nimbus_routewise
        )
    except RoutingRuntimeError as exc:
        _raise_http(exc)


async def _refuse_reserved_engine(base_url: str) -> None:
    """Check before the verification request. Persistence repeats this under the DB lock."""
    store = app_config.attached_store()
    if store is None:
        return
    models = nimbus_routes.decode(await store.fetch_setting(nimbus_routes.SETTING_KEY))
    if models and nimbus_routes.address(base_url) in nimbus_routes.engine_addresses(models):
        raise HTTPException(409, "This engine requires a Nimbus lease")


def _refuse_lease_bypass(route, base_url: str) -> None:
    """Do not let an Admin route reach the model's leased engine without a lease."""
    for adapter, _, _ in [
        *_raw_route_entries(route),
        *(getattr(route, BASELINE_ENTRIES_ATTR, None) or []),
    ]:
        if adapter.config.admission == "nimbus" and engine_address(
            adapter.config.base_url
        ) == engine_address(base_url):
            raise HTTPException(status_code=422, detail="This engine requires a Nimbus lease")


def _validate_route_for_strategy(adapter, strategy: str, *, nimbus_routewise: bool = False) -> None:
    try:
        _runtime_validate_route_for_strategy(adapter, strategy, nimbus_routewise=nimbus_routewise)
    except RoutingRuntimeError as exc:
        _raise_http(exc)


def _validate_hidden_reasoning(adapter) -> None:
    try:
        _runtime_validate_hidden_reasoning(adapter)
    except RoutingRuntimeError as exc:
        _raise_http(exc)


def _ensure_route_id_available(
    entries: list[tuple[object, float, str]],
    route_id: str,
    endpoint_id: str | None = None,
    *,
    replacing_route_id: str | None = None,
) -> None:
    """Refuse a route whose route id or endpoint id another route of the model holds.

    Both ids are checked against both: an edited route keeps its route id while
    its endpoint id moves, so a new route's minted id can equal an old route's
    endpoint id. Health, latency and weight overrides are keyed by endpoint id,
    so two routes sharing one would share all three.
    """
    wanted = {route_id, endpoint_id or route_id}
    for adapter, _weight, entry_endpoint_id in entries:
        entry_route_id = _route_id_for_entry(adapter, entry_endpoint_id)
        if replacing_route_id is not None and entry_route_id == replacing_route_id:
            continue
        if wanted & {entry_route_id, entry_endpoint_id}:
            if replacing_route_id is None:
                raise HTTPException(status_code=409, detail="provider route already exists")
            raise HTTPException(
                status_code=409,
                detail=(
                    f"another route of this model already uses endpoint id "
                    f"{(endpoint_id or route_id)!r}"
                ),
            )


def _runtime_quota_pool(_model_id: str, route_id: str) -> str:
    return f"{route_id}:runtime-quota"


def _runtime_concurrency_pool(_model_id: str, route_id: str) -> str:
    return f"{route_id}:runtime-concurrency"


def _runtime_route_id_for_target(
    *,
    model_id: str,
    target: ProviderTarget,
    base_url: str,
    route_id: str | None,
) -> str:
    expected = _make_provider_id(model_id, target.kind, base_url)
    if route_id is None:
        return expected
    if route_id == expected:
        return route_id

    known_providers = set(PROVIDER_TARGETS) | {
        definition.provider for definition in provider_registry.list_provider_definitions()
    }
    for provider in sorted(known_providers):
        try:
            other = _target_for_provider(provider)
        except HTTPException:
            continue
        if other.kind == target.kind:
            continue
        if route_id == _make_provider_id(model_id, other.kind, base_url):
            raise HTTPException(
                status_code=422,
                detail=(
                    f"runtime route_id {route_id!r} belongs to provider "
                    f"{other.provider!r}, not {target.provider!r}"
                ),
            )
    return route_id


def _runtime_route_ids_for_target(
    *,
    model_id: str,
    target: ProviderTarget,
    base_url: str,
    route_id: str | None,
    endpoint_id: str | None,
) -> tuple[str, str]:
    """Return a runtime route's (route id, endpoint id) for its target.

    Without ``endpoint_id`` the route has never moved and both ids are the one
    the target implies. With it, the route was edited onto another endpoint:
    its route id is only its identity, and the endpoint id is what must belong
    to the target.
    """
    if endpoint_id is None:
        candidate_route_id = _runtime_route_id_for_target(
            model_id=model_id,
            target=target,
            base_url=base_url,
            route_id=route_id,
        )
        return candidate_route_id, candidate_route_id
    if route_id is None:
        raise ValueError("endpoint_id requires route_id")
    return route_id, _runtime_route_id_for_target(
        model_id=model_id,
        target=target,
        base_url=base_url,
        route_id=endpoint_id,
    )


async def _target_base_url(
    target: ProviderTarget,
    base_url: str,
    *,
    validate_url: bool,
    restoring: bool,
    rebuilt: bool = False,
) -> str:
    cleaned = base_url
    if validate_url:
        if not restoring:
            # A route stored before this rule still loads with a bare `?` or `#`.
            _refuse_query_or_fragment(base_url)
        if rebuilt:
            cleaned = await _validate_base_url(base_url, rebuilt=True)
        else:
            cleaned = await _validate_base_url(base_url)
        _validate_base_url_for_target(target, cleaned)
    # Whether or not the URL was validated again: a route that keeps its URL
    # was built before this rule, or by a process that misread its provider.
    _refuse_openrouter_pin_elsewhere(target, cleaned)
    return cleaned


async def _prepare_route_candidate(
    services,
    op_store,
    *,
    model_id: str,
    route_type: str,
    upstream_provider: str,
    openrouter_sort: str | None,
    base_url: str,
    api_key_id: str | None,
    provider_model_id: str,
    quota_limit: int | None,
    concurrency_limit: int | None,
    weight: float,
    route_id: str | None = None,
    capabilities: dict[str, Any] | None = None,
    deployment_type: str | None = None,
    deployment_type_inferred: bool = False,
    endpoint_id: str | None = None,
    replacing_route_id: str | None = None,
    validate_url: bool = True,
    strategy: str | None = None,
    identity_entries: list[tuple[object, float, str]] | None = None,
    restoring: bool = False,
    rebuilt: bool = False,
    nimbus_engine: dict | None = None,
) -> PreparedRouteCandidate:
    """Build a runtime route for an existing model, cloning its first route's config.

    ``replacing_route_id`` builds a replacement for that route (an edit), so it
    is left out of the identity check. ``validate_url=False`` is only for an
    edit that keeps the route's exact registered URL and target. ``strategy``
    and ``identity_entries`` stand in for the model's live strategy and route
    table, for a reconcile that publishes the route together with them.
    ``restoring`` builds a stored route, which keeps a disabled pinned key's
    binding without serving the key, and a bare ``?`` or ``#`` in its Base URL.
    ``rebuilt`` is a stored route this process rebuilds at start or in the
    routing refresh, which is not refused for a private address
    (:func:`_validate_base_url`).
    """
    route = _validate_canonical_route(services, model_id)
    entries = _raw_route_entries(route)
    if route_type not in {"quota", "concurrency", "on_demand"}:
        raise HTTPException(status_code=422, detail="unknown route_type")
    canonical_model_id = entries[0][0].config.id
    strategy = strategy or _strategy_for_model(services, canonical_model_id)
    nimbus_routewise = _nimbus_uses_routewise(services, canonical_model_id)
    _validate_route_type_for_strategy(route_type, strategy, nimbus_routewise=nimbus_routewise)
    if route_type == "quota" and quota_limit is None:
        raise HTTPException(status_code=422, detail="quota_limit is required for quota routes")
    if route_type != "quota" and quota_limit is not None:
        raise HTTPException(status_code=422, detail="quota_limit is only valid for quota routes")
    if route_type == "concurrency" and concurrency_limit is None:
        raise HTTPException(
            status_code=422,
            detail="concurrency_limit is required for concurrency routes",
        )
    if route_type != "concurrency" and concurrency_limit is not None:
        raise HTTPException(
            status_code=422,
            detail="concurrency_limit is only valid for concurrency routes",
        )

    if nimbus_engine is not None:
        target = ProviderTarget("sglang", "SGLang", "sglang", "sglang", base_url)
    else:
        target = _target_for_provider(upstream_provider)
        _validate_create_route_type_for_provider(route_type, upstream_provider)
    _validate_resource_route_target(route_type, target)
    openrouter_sort = _openrouter_sort_from_request(
        _primary_provider_for_target(target),
        openrouter_sort,
    )
    cleaned_base_url = await _target_base_url(
        target,
        base_url,
        validate_url=validate_url,
        restoring=restoring,
        rebuilt=rebuilt,
    )
    provider_model_id = provider_model_id.strip()
    if not provider_model_id:
        raise HTTPException(status_code=422, detail="provider_model_id must not be blank")
    raw_weight = _validate_positive_weight(weight)

    if nimbus_engine is None:
        _refuse_lease_bypass(route, cleaned_base_url)
        if not restoring:
            await _refuse_reserved_engine(cleaned_base_url)
    provider_for_cfg = _model_config_provider_for_target(target)
    if nimbus_engine is not None:
        candidate_route_id = candidate_endpoint_id = nimbus_engine["route_id"]
    else:
        candidate_route_id, candidate_endpoint_id = _runtime_route_ids_for_target(
            model_id=model_id,
            target=target,
            base_url=cleaned_base_url,
            route_id=route_id,
            endpoint_id=endpoint_id,
        )
    _ensure_route_id_available(
        _identity_entries(route) if identity_entries is None else identity_entries,
        candidate_route_id,
        candidate_endpoint_id,
        replacing_route_id=replacing_route_id,
    )

    # A keyless SGLang engine must never inherit another engine's credentials.
    if nimbus_engine is not None and api_key_id is None:
        api_key, api_keys = None, None
    else:
        api_key, api_keys = await _resolve_key_material(
            op_store,
            key_provider=target.key_provider,
            api_key_id=api_key_id,
            restoring=restoring,
        )

    template_adapter = entries[0][0]
    cfg = _config_to_dict(template_adapter.config, strip_route_capabilities=True)
    # Cloned legacy params keep their existing fallback behavior. They are not
    # an effort declaration about this new upstream.
    cfg["reasoning_effort_declared"] = False
    resolved_deployment_type, resolved_deployment_inferred = resolve_deployment_classification(
        deployment_type,
        cleaned_base_url,
        inferred=deployment_type_inferred,
    )
    cfg.update(
        {
            "id": model_id,
            "name": model_id,
            "provider": provider_for_cfg,
            "base_url": cleaned_base_url,
            "deployment_type": resolved_deployment_type,
            "deployment_type_inferred": resolved_deployment_inferred,
            # Added providers do not inherit the template engine's admission,
            # nor what its process passes on to the engine.
            "admission": None,
            "admission_lease_socket": None,
            "admission_json_formats": False,
            "api_key": api_key,
            "api_keys": api_keys,
            "provider_model_id": provider_model_id,
            "openrouter_sort": openrouter_sort,
            "endpoint_id": candidate_endpoint_id,
            "provider_type": route_type,
            "quota_pool": None,
            "quota_source": None,
            "quota": None,
            "concurrency_pool": None,
            "concurrency": None,
            "route_metadata": {
                "route_id": candidate_route_id,
                "route_provider": upstream_provider,
                "upstream_provider": upstream_provider,
                "provider_type": route_type,
                "openrouter_sort": openrouter_sort,
                "api_key_id": api_key_id,
                "runtime_candidate": True,
            },
        }
    )
    # A route's capabilities are its own: declared by the admin adding it, or
    # restored from its row. Routes of one model can differ (a narrower mirror,
    # a smaller hosted window), so the first route's values never stand in for
    # a declaration. A stored row from before routes declared them keeps the
    # first route's baseline values, as it always did, but no flag: nothing was
    # declared for it, so nothing is written for it.
    if capabilities is not None:
        cfg.update(_capability_config_fields(capabilities))
        cfg["route_metadata"][_DECLARED_CAPABILITIES] = True
    else:
        # Never the first route's effort map: it names one server's values.
        cfg.update(
            _capability_config_fields(
                {**_baseline_capabilities(template_adapter.config), EFFORT_MAP_FIELD: None},
                declared=False,
            )
        )
    _apply_target_adapter_defaults(cfg, target)
    if nimbus_engine is not None:
        cfg.update(
            admission="nimbus",
            admission_lease_socket=nimbus_engine["admission_lease_socket"],
            input_modalities=["text"],
        )
        cfg["route_metadata"].update(runtime_candidate=False, nimbus_engine=nimbus_engine)
    await _apply_openrouter_endpoint_pricing(
        cfg,
        provider_model_id=provider_model_id,
        target=target,
        openrouter_sort=openrouter_sort,
        catalog_config=(getattr(route, BASELINE_ENTRIES_ATTR, None) or entries)[0][0].config,
    )
    if route_type == "quota":
        quota_pool = _runtime_quota_pool(model_id, candidate_route_id)
        cfg["quota_pool"] = quota_pool
        cfg["quota_source"] = {
            "provider": "local",
            "usage_label": f"routewise:{quota_pool}",
            "unit": "requests",
        }
        cfg["quota"] = {"limit": quota_limit}
        cfg["route_metadata"]["local_quota_fallback"] = True
    elif route_type == "concurrency":
        cfg["concurrency_pool"] = _runtime_concurrency_pool(model_id, candidate_route_id)
        cfg["concurrency"] = {"limit": concurrency_limit}

    adapter = _make_adapter(target.kind, cfg)
    _validate_route_for_strategy(adapter, strategy, nimbus_routewise=nimbus_routewise)
    _validate_hidden_reasoning(adapter)
    _drop_unmappable_effort(adapter)
    if restoring:
        await _withhold_disabled_keys(
            op_store, adapter, key_provider=target.key_provider, api_key_id=api_key_id
        )
    return PreparedRouteCandidate(
        route=route,
        route_id=candidate_route_id,
        adapter=adapter,
        endpoint_id=endpoint_id_for_adapter(adapter),
        upstream_provider=upstream_provider,
        openrouter_sort=openrouter_sort,
        key_provider=target.key_provider,
        base_url=cleaned_base_url,
        api_key_id=api_key_id,
        provider_model_id=provider_model_id,
        route_type=route_type,
        quota_limit=_quota_limit_for_adapter(adapter),
        concurrency_limit=_concurrency_limit_for_adapter(adapter),
        weight=raw_weight,
    )


async def _prepare_model_route_candidate(
    services,
    op_store,
    *,
    model_id: str,
    route_type: str,
    upstream_provider: str,
    openrouter_sort: str | None,
    base_url: str,
    api_key_id: str | None,
    provider_model_id: str,
    quota_limit: int | None,
    concurrency_limit: int | None,
    weight: float,
    pricing: dict[str, str] | str | None,
    capabilities: dict[str, Any] | str | None,
    strategy: str,
    route_id: str | None = None,
    deployment_type: str | None = None,
    deployment_type_inferred: bool = False,
    endpoint_id: str | None = None,
    existing_model: bool = False,
    validate_url: bool = True,
    restoring: bool = False,
    rebuilt: bool = False,
) -> PreparedRouteCandidate:
    """Build the route a runtime model is created (or restored) from.

    ``existing_model`` rebuilds that route for a model already registered (an
    edit); the caller checks its identity against the model's other routes.
    ``restoring`` builds a stored route, which keeps a disabled pinned key's
    binding without serving the key, and a bare ``?`` or ``#`` in its Base URL.
    ``rebuilt`` is a stored route this process rebuilds at start or in the
    routing refresh, which is not refused for a private address
    (:func:`_validate_base_url`).
    """
    model_id = model_id.strip() if existing_model else _validate_new_model_id(services, model_id)
    if route_type not in {"quota", "concurrency", "on_demand"}:
        raise HTTPException(status_code=422, detail="unknown route_type")
    _validate_route_type_for_strategy(route_type, strategy)
    if route_type == "quota" and quota_limit is None:
        raise HTTPException(status_code=422, detail="quota_limit is required for quota routes")
    if route_type != "quota" and quota_limit is not None:
        raise HTTPException(status_code=422, detail="quota_limit is only valid for quota routes")
    if route_type == "concurrency" and concurrency_limit is None:
        raise HTTPException(
            status_code=422,
            detail="concurrency_limit is required for concurrency routes",
        )
    if route_type != "concurrency" and concurrency_limit is not None:
        raise HTTPException(
            status_code=422,
            detail="concurrency_limit is only valid for concurrency routes",
        )

    target = _target_for_provider(upstream_provider)
    _validate_create_route_type_for_provider(route_type, upstream_provider)
    _validate_resource_route_target(route_type, target)
    openrouter_sort = _openrouter_sort_from_request(
        _primary_provider_for_target(target),
        openrouter_sort,
    )
    cleaned_base_url = await _target_base_url(
        target,
        base_url,
        validate_url=validate_url,
        restoring=restoring,
        rebuilt=rebuilt,
    )
    provider_model_id = provider_model_id.strip()
    if not provider_model_id:
        raise HTTPException(status_code=422, detail="provider_model_id must not be blank")
    raw_weight = _validate_positive_weight(weight)
    if not restoring:
        await _refuse_reserved_engine(cleaned_base_url)
    normalized_pricing = _normalize_runtime_model_pricing(pricing)
    declared_capabilities = _normalize_runtime_model_capabilities(capabilities)

    provider_for_cfg = _model_config_provider_for_target(target)
    candidate_route_id, candidate_endpoint_id = _runtime_route_ids_for_target(
        model_id=model_id,
        target=target,
        base_url=cleaned_base_url,
        route_id=route_id,
        endpoint_id=endpoint_id,
    )
    api_key, api_keys = await _resolve_key_material(
        op_store,
        key_provider=target.key_provider,
        api_key_id=api_key_id,
        restoring=restoring,
    )

    resolved_deployment_type, resolved_deployment_inferred = resolve_deployment_classification(
        deployment_type,
        cleaned_base_url,
        inferred=deployment_type_inferred,
    )
    cfg: dict[str, Any] = {
        "id": model_id,
        "name": model_id,
        "provider": provider_for_cfg,
        "base_url": cleaned_base_url,
        "deployment_type": resolved_deployment_type,
        "deployment_type_inferred": resolved_deployment_inferred,
        "api_key": api_key,
        "api_keys": api_keys,
        "provider_model_id": provider_model_id,
        "openrouter_sort": openrouter_sort,
        "endpoint_id": candidate_endpoint_id,
        "provider_type": route_type,
        "quota_pool": None,
        "quota_source": None,
        "quota": None,
        "concurrency_pool": None,
        "concurrency": None,
        "pricing": normalized_pricing,
        "route_metadata": {
            "route_id": candidate_route_id,
            "route_provider": upstream_provider,
            "upstream_provider": upstream_provider,
            "provider_type": route_type,
            "openrouter_sort": openrouter_sort,
            "api_key_id": api_key_id,
            "runtime_candidate": True,
        },
    }
    if declared_capabilities is not None:
        cfg.update(_capability_config_fields(declared_capabilities))
        cfg["route_metadata"][_DECLARED_CAPABILITIES] = True
    _apply_target_adapter_defaults(cfg, target)
    if route_type == "quota":
        quota_pool = _runtime_quota_pool(model_id, candidate_route_id)
        cfg["quota_pool"] = quota_pool
        cfg["quota_source"] = {
            "provider": "local",
            "usage_label": f"routewise:{quota_pool}",
            "unit": "requests",
        }
        cfg["quota"] = {"limit": quota_limit}
        cfg["route_metadata"]["local_quota_fallback"] = True
    elif route_type == "concurrency":
        cfg["concurrency_pool"] = _runtime_concurrency_pool(model_id, candidate_route_id)
        cfg["concurrency"] = {"limit": concurrency_limit}

    adapter = _make_adapter(target.kind, cfg)
    _drop_unmappable_effort(adapter)
    if restoring:
        await _withhold_disabled_keys(
            op_store, adapter, key_provider=target.key_provider, api_key_id=api_key_id
        )
    return PreparedRouteCandidate(
        route=None,
        route_id=candidate_route_id,
        adapter=adapter,
        endpoint_id=endpoint_id_for_adapter(adapter),
        upstream_provider=upstream_provider,
        openrouter_sort=openrouter_sort,
        key_provider=target.key_provider,
        base_url=cleaned_base_url,
        api_key_id=api_key_id,
        provider_model_id=provider_model_id,
        route_type=route_type,
        quota_limit=_quota_limit_for_adapter(adapter),
        concurrency_limit=_concurrency_limit_for_adapter(adapter),
        weight=raw_weight,
    )


def _catalog_adapter(route, route_id: str) -> Any | None:
    """The adapter the catalog gives route *route_id*, or None when it lists no such route."""
    baseline = getattr(route, BASELINE_ENTRIES_ATTR, None)
    if baseline is None:
        baseline = _raw_route_entries(route)
    return next(
        (
            adapter
            for adapter, _weight, endpoint_id in baseline
            if _route_id_for_entry(adapter, endpoint_id) == route_id
        ),
        None,
    )


def _effort_catalog_adapter(
    route, route_id: str, target: ProviderTarget, base_url: str, provider_model_id: str
):
    """The original adapter if the edit points at its catalog upstream."""
    catalog_adapter = _catalog_adapter(route, route_id)
    if catalog_adapter is None or _is_runtime_candidate(catalog_adapter):
        return None
    config = catalog_adapter.config
    url = _canonical_base_url(base_url)
    if (
        url is not None
        and url == _canonical_base_url(config.base_url)
        and _same_upstream_target(target, _upstream_provider(catalog_adapter))
        and provider_model_id == (getattr(config, "provider_model_id", None) or config.id)
    ):
        return catalog_adapter
    return None


def _same_route_destination(
    provider: str, base_url: str, current_provider: str, current_base_url: str
) -> bool:
    """Whether a route on *provider* at *base_url* goes where one on the current pair goes.

    The test an edit passes to keep its Base URL unchecked
    (:func:`_prepare_route_update`): the same upstream target, at the same
    canonical Base URL.
    """
    canonical_url = _canonical_base_url(base_url)
    if canonical_url is None or canonical_url != _canonical_base_url(current_base_url):
        return False
    try:
        target = _target_for_provider(provider)
    except HTTPException:
        return False
    return _same_upstream_target(target, current_provider)


def _catalog_route_destination(services, model_id: str, route_id: str) -> tuple[str, str] | None:
    """The upstream provider and Base URL the catalog gives config route *route_id*, if any."""
    routes = getattr(getattr(services, "router", None), "routes", None)
    route = routes.get(model_id) if isinstance(routes, dict) else None
    if route is None:
        return None
    baseline = getattr(route, BASELINE_ENTRIES_ATTR, None)
    for adapter, _weight, endpoint_id in (
        _raw_route_entries(route) if baseline is None else baseline
    ):
        if _route_id_for_entry(adapter, endpoint_id) == route_id and not _is_runtime_candidate(
            adapter
        ):
            return _upstream_provider(adapter), str(adapter.config.base_url)
    return None


async def _check_managed_target(op_store, instance_id: str, base_url: str) -> None:
    try:
        validate_target(instance_id, base_url, await load_nimbus_document(op_store))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


async def _prepare_route_update(
    services,
    op_store,
    *,
    model_id: str,
    route_id: str,
    upstream_provider: str,
    openrouter_sort: str | None,
    base_url: str,
    api_key_id: str | None,
    provider_model_id_override: str | None = None,
    quota_limit_override: int | None = None,
    concurrency_limit_override: int | None = None,
    deployment_type_override: str | None = None,
    deployment_type_inferred_override: bool = False,
    removed_entry: tuple[object, float, str] | None = None,
    restoring: bool = False,
    rebuilt: bool = False,
    strategy: str | None = None,
) -> PreparedRouteUpdate:
    """Build a config route's edited adapter without installing it.

    ``removed_entry`` is the models.yaml entry of a deleted route, for a restore
    that prepares the route's saved edit before the route is served again, or
    the route's models.yaml entry for a reconcile that rebuilds its saved edit.
    ``restoring`` builds a saved edit, which keeps a disabled pinned key's
    binding without serving the key, and a bare ``?`` or ``#`` in its Base URL.
    ``rebuilt`` is a saved edit this process rebuilds at start or in the
    routing refresh, which is not refused for a private address
    (:func:`_validate_base_url`).
    """
    route = _validate_canonical_route(services, model_id)
    entries = _raw_route_entries(route)
    if removed_entry is None:
        current_adapter = entries[_route_index_for_id(entries, route_id)][0]
    else:
        current_adapter = removed_entry[0]
    if _is_runtime_candidate(current_adapter):
        raise HTTPException(
            status_code=400,
            detail="Runtime-added provider routes cannot be overridden",
        )
    instance_id = managed_id(getattr(current_adapter.config, "admission_lease_socket", None))
    if instance_id:
        await _check_managed_target(op_store, instance_id, base_url)
    target = _target_for_provider(upstream_provider)
    # The Base URL is checked before the limits and the sort. A restore leaves
    # out a saved edit that fails one of those but keeps its row, which every
    # rebuild builds without the private address rule once that check passes
    # (after a catalog change, say). Checked first, the restore is refused for
    # it instead (_prepare_restored_route_edit).
    # Reusing the exact registered target does not grant access to a new
    # destination; keep its URL verbatim for metadata/credential edits and
    # reloads. Any URL or provider change still passes the Base URL policy.
    canonical_url = _canonical_base_url(base_url)
    same_target = _same_upstream_target(target, _upstream_provider(current_adapter))
    same_url = canonical_url is not None and canonical_url == _canonical_base_url(
        current_adapter.config.base_url
    )
    if same_target and same_url:
        cleaned_base_url = current_adapter.config.base_url
    else:
        if not restoring:
            # As in _target_base_url: a saved edit still loads with a bare `?` or `#`.
            _refuse_query_or_fragment(base_url)
        if rebuilt:
            cleaned_base_url = await _validate_base_url(base_url, rebuilt=True)
        else:
            cleaned_base_url = await _validate_base_url(base_url)
        _validate_base_url_for_target(target, cleaned_base_url)
    # Kept URL or not: see _target_base_url.
    _refuse_openrouter_pin_elsewhere(target, cleaned_base_url)
    route_type = _route_type(current_adapter)
    route_provider = _route_provider(current_adapter)
    if quota_limit_override is not None:
        if route_type != "quota":
            raise HTTPException(
                status_code=400,
                detail="quota_limit can only be set for quota routes",
            )
        if route_provider == upstream_provider:
            if not restoring:
                raise HTTPException(
                    status_code=400,
                    detail="quota_limit is only supported when using an override provider",
                )
            # Rows saved by an earlier release hold one. The catalog owns it here.
            quota_limit_override = None
    if concurrency_limit_override is not None and route_type != "concurrency":
        raise HTTPException(
            status_code=400,
            detail="concurrency_limit can only be set for concurrency routes",
        )
    openrouter_sort = _openrouter_sort_from_request(
        _primary_provider_for_target(target),
        openrouter_sort,
    )

    api_key, api_keys = await _resolve_key_material(
        op_store,
        key_provider=target.key_provider,
        api_key_id=api_key_id,
        restoring=restoring,
    )
    provider_model_id = provider_model_id_override or _resolve_provider_model_id(
        model_id, upstream_provider, entries, current_adapter
    )

    # Validation may normalize a scheme-less public URL. Compare the actual
    # resulting endpoint before deciding whether its ownership still applies.
    effective_url = _canonical_base_url(cleaned_base_url)
    same_url = effective_url is not None and effective_url == _canonical_base_url(
        current_adapter.config.base_url
    )
    cfg = _config_to_dict(
        current_adapter.config,
        strip_route_capabilities=not (same_target and same_url),
        same_provider=same_target,
        keep_route_metadata=True,
    )
    # A route the catalog no longer lists is priced as it is now.
    catalog_config = (_catalog_adapter(route, route_id) or current_adapter).config
    # Legacy effort fields come from the catalog target. Preserve their
    # fallback behavior, but only let them outrank a preset on that target.
    # Compare against the catalog entry so moving back and replaying saved
    # edits at startup agree even after several consecutive target edits.
    catalog_adapter = _effort_catalog_adapter(
        route, route_id, target, cleaned_base_url, provider_model_id
    )
    # A lease grants capacity on one specific engine. A saved override
    # cannot move the request while leaving its admission process behind.
    if cfg.get("admission") != "nimbus":
        _refuse_lease_bypass(route, cleaned_base_url)
        if not restoring:
            await _refuse_reserved_engine(cleaned_base_url)
    elif catalog_adapter is None or deployment_type_override not in (None, "self_hosted"):
        raise HTTPException(
            status_code=422,
            detail="Change a Nimbus lease route's engine and socket together in the model catalog",
        )
    cfg["reasoning_effort_declared"] = catalog_adapter is not None and getattr(
        catalog_adapter.config, "reasoning_effort_declared", True
    )
    deployment_type_declaration = deployment_type_override
    deployment_type_inferred_declaration: bool | None = None
    if deployment_type_declaration == "auto":
        deployment_type_declaration = infer_deployment_type(cleaned_base_url)
        deployment_type_inferred_declaration = True
    elif deployment_type_declaration is None and not (same_target and same_url):
        # Older clients and legacy DB overrides omit this field. A declaration
        # about the old endpoint must not follow a move to a different service.
        deployment_type_declaration = infer_deployment_type(cleaned_base_url)
        deployment_type_inferred_declaration = True
    elif deployment_type_declaration is not None:
        deployment_type_inferred_declaration = bool(deployment_type_inferred_override)
    if deployment_type_declaration is not None:
        cfg["deployment_type"] = deployment_type_declaration
        cfg["deployment_type_inferred"] = bool(deployment_type_inferred_declaration)
    cfg["base_url"] = cleaned_base_url
    cfg["api_key"] = api_key
    cfg["api_keys"] = api_keys
    cfg["provider_model_id"] = provider_model_id
    cfg["openrouter_sort"] = openrouter_sort
    # An ownership-only edit keeps route identities and their in-flight accounting.
    cfg["endpoint_id"] = _edited_endpoint_id(model_id, target, current_adapter, cleaned_base_url)
    if route_type == "quota" and route_provider == upstream_provider:
        cfg["quota"] = getattr(catalog_config, "quota", None)
    if quota_limit_override is not None:
        quota = dict(cfg.get("quota") or {})
        quota["limit"] = quota_limit_override
        cfg["quota"] = quota
    if concurrency_limit_override is not None:
        concurrency = dict(cfg.get("concurrency") or {})
        concurrency["limit"] = concurrency_limit_override
        cfg["concurrency"] = concurrency

    # The same provider keeps its registered protocol even when moving to
    # a newly validated URL. Endpoint-specific capabilities are handled above.
    registered_kind = getattr(current_adapter, "registered_kind", None)
    if same_target and registered_kind:
        adapter_kind = registered_kind
    else:
        adapter_kind = target.kind
        cfg["provider"] = _model_config_provider_for_target(target)
        _apply_target_adapter_defaults(cfg, target)
    _carry_endpoint_facts_if_unmoved(
        cfg,
        current_adapter=current_adapter,
        base_url=cleaned_base_url,
    )
    _preserve_route_semantics(
        cfg,
        current_adapter=current_adapter,
        upstream_provider=upstream_provider,
        route_id=route_id,
    )
    await _apply_openrouter_endpoint_pricing(
        cfg,
        provider_model_id=provider_model_id,
        target=target,
        openrouter_sort=openrouter_sort,
        catalog_config=catalog_config,
        keep_endpoint_price=same_target
        and provider_model_id == getattr(current_adapter.config, "provider_model_id", None),
    )

    adapter = _make_adapter(adapter_kind, cfg)
    _validate_route_for_strategy(
        adapter,
        strategy or _strategy_for_model(services, model_id),
        nimbus_routewise=_nimbus_uses_routewise(services, model_id),
    )
    _validate_hidden_reasoning(adapter)
    _drop_unmappable_effort(adapter)
    if restoring:
        await _withhold_disabled_keys(
            op_store, adapter, key_provider=target.key_provider, api_key_id=api_key_id
        )

    return PreparedRouteUpdate(
        route=route,
        route_id=route_id,
        adapter=adapter,
        endpoint_id=endpoint_id_for_adapter(adapter),
        upstream_provider=upstream_provider,
        openrouter_sort=openrouter_sort,
        key_provider=target.key_provider,
        base_url=cleaned_base_url,
        api_key_id=api_key_id,
        provider_model_id=provider_model_id,
        quota_limit=_quota_limit_for_adapter(adapter),
        concurrency_limit=_concurrency_limit_for_adapter(adapter),
        deployment_type_declaration=deployment_type_declaration,
        deployment_type_inferred_declaration=deployment_type_inferred_declaration,
    )


def _mutate_router_routes(services, mutate):
    """Run a short route-table mutation under the FixedRouter lock."""
    lock = getattr(services.router, "_lock", None)
    if lock is not None:
        with lock:
            return mutate()
    return mutate()


def _sends_no_key(adapter: Any) -> bool:
    """Whether a route's *adapter* holds no key at all: no key pool and no configured key.

    An adapter with a pool sends one of the pool's keys, or refuses while the
    pool is empty; one with a configured key sends that.
    """
    return getattr(adapter, "_key_pool", None) is None and not _route_secrets(adapter)


def _candidate_target(adapter: Any) -> RouteCandidateTarget:
    """Return where a runtime route sends requests, as its row stores it."""
    route_metadata = getattr(adapter.config, "route_metadata", None) or {}
    api_key_id = route_metadata.get("api_key_id")
    return RouteCandidateTarget(
        upstream_provider=_route_provider(adapter),
        openrouter_sort=_openrouter_sort(adapter),
        base_url=str(adapter.config.base_url),
        api_key_id=str(api_key_id) if api_key_id is not None else None,
        provider_model_id=str(
            getattr(adapter.config, "provider_model_id", "") or adapter.config.id
        ),
    )


def _catalog_route_target_changed(
    context: PreparedRouteUpdateContext, served_row: Mapping[str, Any] | None
) -> bool:
    """Whether a catalog route edit sends the route's requests somewhere new.

    Somewhere new is what a runtime route edit's ``target_changed`` compares: an
    upstream provider, base URL, OpenRouter sort, stored key or upstream model
    other than the route's. *served_row* is the route's stored edit while it is
    what the route serves, which names the key it sends. What cannot be
    compared counts as a change.
    """
    old_adapter = context.old_adapter
    update = context.update
    try:
        same_provider = _same_upstream_target(
            _target_for_provider(update.upstream_provider), context.old_upstream_provider
        )
    except HTTPException:
        same_provider = False
    new_url = _canonical_base_url(update.base_url)
    old_api_key_id = served_row.get("api_key_id") if served_row is not None else None
    return not (
        same_provider
        and update.endpoint_id == context.old_endpoint_id
        and new_url is not None
        and new_url == _canonical_base_url(str(old_adapter.config.base_url))
        and update.openrouter_sort == _openrouter_sort(old_adapter)
        and update.api_key_id == (str(old_api_key_id) if old_api_key_id is not None else None)
        and update.provider_model_id
        == str(getattr(old_adapter.config, "provider_model_id", None) or old_adapter.config.id)
    )


async def _prepare_route_candidate_edit(
    services,
    op_store,
    *,
    model_id: str,
    route_id: str,
    route: Any,
    edit: RouteCandidateEdit,
) -> PreparedRouteCandidateEdit:
    """Build the replacement for one runtime route, as a restart would rebuild it.

    The route keeps its route id, route type and raw weight. Its endpoint id
    follows the rule config-route edits use: it stays while the route keeps its
    target and URL, and is minted afresh when the route moves, so health and
    latency learned from one upstream never describe another.
    """
    entries = _raw_route_entries(route)
    index = _route_index_for_id(entries, route_id)
    old_adapter, old_weight, old_endpoint_id = entries[index]
    if not _is_runtime_candidate(old_adapter):
        raise HTTPException(
            status_code=400,
            detail="Only runtime-added provider routes can be edited as candidates",
        )
    route_type = _route_type(old_adapter)
    old_quota_limit = _quota_limit_for_adapter(old_adapter)
    old_concurrency_limit = _concurrency_limit_for_adapter(old_adapter)
    if edit.quota_limit is not None and route_type != "quota":
        raise HTTPException(status_code=422, detail="quota_limit is only valid for quota routes")
    if edit.concurrency_limit is not None and route_type != "concurrency":
        raise HTTPException(
            status_code=422,
            detail="concurrency_limit is only valid for concurrency routes",
        )

    if edit.target is not None:
        await _load_unsynced_provider(op_store, edit.target.upstream_provider)
    current = _candidate_target(old_adapter)
    deployment_unchanged = edit.deployment_type is None or (
        edit.deployment_type == old_adapter.config.deployment_type
        and not getattr(old_adapter.config, "deployment_type_inferred", False)
    )
    if (edit.target is None or edit.target == current) and deployment_unchanged:
        # Only a limit changes (the edit form resends the target as it is), so
        # the route keeps its adapter: its key pool, the key it resolved and its
        # OpenRouter price. A rebuild would look both up again, and a failed
        # price lookup would leave the route on the first route's price.
        return PreparedRouteCandidateEdit(
            model_id=model_id,
            route_id=route_id,
            route=route,
            old_adapter=old_adapter,
            old_weight=float(old_weight),
            old_endpoint_id=old_endpoint_id,
            candidate=PreparedRouteCandidate(
                route=route,
                route_id=route_id,
                adapter=old_adapter,
                endpoint_id=old_endpoint_id,
                upstream_provider=current.upstream_provider,
                openrouter_sort=current.openrouter_sort,
                key_provider=_target_for_provider(current.upstream_provider).key_provider,
                base_url=current.base_url,
                api_key_id=current.api_key_id,
                provider_model_id=current.provider_model_id,
                route_type=route_type,
                quota_limit=(edit.quota_limit if edit.quota_limit is not None else old_quota_limit),
                concurrency_limit=(
                    edit.concurrency_limit
                    if edit.concurrency_limit is not None
                    else old_concurrency_limit
                ),
                weight=float(old_weight),
            ),
            target_changed=False,
            old_quota_limit=old_quota_limit,
            old_concurrency_limit=old_concurrency_limit,
            in_place=True,
        )
    requested = edit.target or current
    target = _target_for_provider(requested.upstream_provider)
    same_target = _same_upstream_target(target, current.upstream_provider)
    canonical_url = _canonical_base_url(requested.base_url)
    same_url = canonical_url is not None and canonical_url == _canonical_base_url(current.base_url)
    if same_target and same_url:
        # As for config routes: the exact registered target grants no new
        # destination, so its URL is kept verbatim and not re-resolved.
        base_url = current.base_url
    else:
        _refuse_query_or_fragment(requested.base_url)
        base_url = await _validate_base_url(requested.base_url)
        _validate_base_url_for_target(target, base_url)
        effective_url = _canonical_base_url(base_url)
        same_url = effective_url is not None and effective_url == _canonical_base_url(
            current.base_url
        )
    same_endpoint = same_target and same_url
    endpoint_id = (
        old_endpoint_id if same_endpoint else _make_provider_id(model_id, target.kind, base_url)
    )
    if edit.deployment_type is not None:
        deployment_type, deployment_type_inferred = resolve_deployment_classification(
            edit.deployment_type, base_url, inferred=False
        )
    elif same_endpoint:
        deployment_type, deployment_type_inferred = resolve_deployment_classification(
            str(old_adapter.config.deployment_type),
            base_url,
            inferred=bool(getattr(old_adapter.config, "deployment_type_inferred", False)),
        )
    else:
        deployment_type, deployment_type_inferred = infer_deployment_type(base_url), True
    build_args: dict[str, Any] = {
        "route_type": route_type,
        "upstream_provider": requested.upstream_provider,
        "openrouter_sort": requested.openrouter_sort,
        "base_url": base_url,
        "api_key_id": requested.api_key_id,
        "provider_model_id": requested.provider_model_id,
        "quota_limit": edit.quota_limit if edit.quota_limit is not None else old_quota_limit,
        "concurrency_limit": (
            edit.concurrency_limit if edit.concurrency_limit is not None else old_concurrency_limit
        ),
        "weight": float(old_weight),
        "route_id": route_id,
        "endpoint_id": None if endpoint_id == route_id else endpoint_id,
        "deployment_type": deployment_type,
        "deployment_type_inferred": deployment_type_inferred,
        "validate_url": False,
    }
    if _is_runtime_created_route(route) and index == 0:
        # The route a runtime model was created from is rebuilt from its own
        # row at boot (declared pricing, no template), so an edit does the same.
        try:
            candidate = await _prepare_model_route_candidate(
                services,
                op_store,
                model_id=model_id,
                pricing=old_adapter.config.pricing,
                capabilities=_declared_capabilities(old_adapter),
                strategy=_strategy_for_model(services, model_id),
                existing_model=True,
                **build_args,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        candidate.route = route
        _ensure_route_id_available(
            _identity_entries(route),
            candidate.route_id,
            candidate.endpoint_id,
            replacing_route_id=route_id,
        )
    else:
        candidate = await _prepare_route_candidate(
            services,
            op_store,
            model_id=model_id,
            # The route's declaration, as boot restores it from its row: never
            # its capability override, which is keyed by the route id the edit
            # keeps and is applied on top when the route is installed.
            capabilities=_declared_capabilities(old_adapter),
            replacing_route_id=route_id,
            **build_args,
        )

    target_changed = (
        not same_endpoint
        or requested.upstream_provider != current.upstream_provider
        or candidate.openrouter_sort != current.openrouter_sort
        or candidate.api_key_id != current.api_key_id
        or candidate.provider_model_id != current.provider_model_id
    )
    return PreparedRouteCandidateEdit(
        model_id=model_id,
        route_id=route_id,
        route=route,
        old_adapter=old_adapter,
        old_weight=float(old_weight),
        old_endpoint_id=old_endpoint_id,
        candidate=candidate,
        target_changed=target_changed,
        old_quota_limit=old_quota_limit,
        old_concurrency_limit=old_concurrency_limit,
    )


def _candidate_row_describes(row: dict[str, Any], adapter: Any, endpoint_id: str) -> bool:
    """Whether a stored runtime route row is the route this process is serving.

    Runtime routes load at boot, so another gateway process can have edited the
    row since. Editing from this process's stale copy would write its old
    values back over that edit for every field the admin did not touch.
    """
    current = _candidate_target(adapter)
    return (
        str(row["provider"]) == current.upstream_provider
        and row.get("openrouter_sort") == current.openrouter_sort
        and str(row["base_url"]) == current.base_url
        and row.get("api_key_id") == current.api_key_id
        and str(row["provider_model_id"]) == current.provider_model_id
        and row.get("quota_limit") == _quota_limit_for_adapter(adapter)
        and row.get("concurrency_limit") == _concurrency_limit_for_adapter(adapter)
        and resolve_deployment_classification(
            row.get("deployment_type"),
            str(row["base_url"]),
            inferred=bool(row.get("deployment_type_inferred", False)),
        )
        == resolve_deployment_classification(
            adapter.config.deployment_type,
            adapter.config.base_url,
            inferred=bool(getattr(adapter.config, "deployment_type_inferred", False)),
        )
        and (row.get("endpoint_id") or row["route_id"]) == endpoint_id
    )


def _truncate(value: str, limit: int = 500) -> str:
    value = value.strip()
    if len(value) <= limit:
        return value
    return f"{value[:limit]}..."


def _route_secrets(adapter: Any) -> list[str]:
    """Every key a route's request could carry: its configured keys and its pool's."""
    config = getattr(adapter, "config", None)
    keys: list[Any] = [getattr(config, "api_key", None), *(getattr(config, "api_keys", None) or [])]
    pool = getattr(adapter, "_key_pool", None)
    if pool is not None:
        keys.extend(pool.snapshot_keys())
    return [key for key in keys if isinstance(key, str) and key]


def _verification_error_detail(exc: BaseException, *, secrets: Sequence[str] = ()) -> str:
    """Why a route's verification failed, without what an arbitrary upstream answered.

    The upstream is whatever the administrator typed, so its body is quoted
    only as the message of an API's error envelope, with every key the request
    could have carried (*secrets*) masked. A connection failure is named by its
    kind, not by the client library's text, which names the resolved address
    (:mod:`serving.utils.upstream_errors`). Any other failure is named by its
    type alone: an adapter's own message can quote the answer it could not
    parse (Gemini's puts the whole JSON body in a ``ValueError``).
    """
    prefix = "Provider verification failed"
    if isinstance(exc, asyncio.TimeoutError):
        return f"Provider verification timed out after {VERIFY_TIMEOUT_SEC:.0f}s"
    if isinstance(exc, UpstreamRedirectRefused):
        # Not followed, and where it points is not shown: it may name an
        # internal address the administrator never typed.
        return (
            f"Provider answered with a redirect (HTTP {exc.redirect_status}), which verification "
            "does not follow. Use the Base URL it redirects to."
        )
    if isinstance(exc, aiohttp.ClientResponseError):
        message = error_message(getattr(exc, "error_body", ""), secrets=secrets)
        return f"{prefix} with HTTP {exc.status}" + (f": {message}" if message else "")
    if isinstance(exc, aiohttp.ClientError):
        return connection_failure(exc, prefix=prefix)
    return f"{prefix} ({type(exc).__name__})."


async def _verify_provider_route(update: PreparedRouteUpdate | PreparedRouteCandidate) -> None:
    """Send a minimal upstream request before accepting a route target change.

    The request runs in a probe session of its own (:func:`serving.http.probe_session`):
    each socket is opened through :func:`admin_upstream_socket`, so a name that
    passed ``_validate_base_url`` and now resolves to a refused address --
    metadata always, private or loopback under
    ``ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS=0`` -- is refused when it connects;
    no pooled connection is reused; and a redirect is reported, not followed,
    so a validated host cannot send the probe somewhere it was never checked.
    Inference to saved routes keeps the shared session.
    """
    try:
        async with probe_session(admin_upstream_socket):
            await asyncio.wait_for(
                update.adapter.chat_completion(
                    [{"role": "user", "content": "ping"}],
                    max_tokens=1,
                    temperature=0,
                ),
                timeout=VERIFY_TIMEOUT_SEC,
            )
    except Exception as exc:
        detail = _verification_error_detail(exc, secrets=_route_secrets(update.adapter))
        raise HTTPException(status_code=400, detail=detail) from exc


#: Where a request goes: its scheme, lower-cased host and port.
_Origin = tuple[str, str, int]


def _url_origins(urls: Sequence[str]) -> set[_Origin]:
    return {origin for url in urls if (origin := _url_origin(url)) is not None}


async def _origins_given_keys(
    op_store, prepared: PreparedRouteUpdate | PreparedRouteCandidate
) -> set[_Origin]:
    """Where the gateway already sends *prepared*'s keys: scheme, host and port.

    The provider's own default base URL (which a deployment's ``*_BASE_URL``
    setting or a custom provider's definition sets), and the base URL of every
    live route that draws on the same provider's keys. The scheme and the port
    count as well as the host: plain http to the provider's host would send the
    keys unencrypted, and another port on it is another server.

    A custom provider's own URLs count only for the keys stored for it on the
    Keys tab. Whoever added the provider chose its Base URL, not the
    deployment's environment keys, yet a ``*_API_KEY`` setting by the same name
    pools under it all the same, and so does the key of a catalog route
    labelled with its name. Such a key already goes only where a live route
    sends it, so a route that would send it anywhere else is credited with no
    origin: Verify refuses it, and a save asks the signed-in administrator to
    confirm first.
    """
    origins = _url_origins(dynamic_keys.get_registered_base_urls(prepared.key_provider))
    try:
        own = _url_origin(_target_for_provider(prepared.upstream_provider).default_base_url)
    except HTTPException:
        own = None
    if own is not None:
        origins.add(own)
    if provider_registry.get_provider_definition(prepared.key_provider) is None:
        return origins
    stored = await _active_db_keys(op_store, prepared.key_provider)
    for key in _route_secrets(prepared.adapter):
        if key not in stored:
            origins &= _url_origins(
                dynamic_keys.get_registered_base_urls_sending(prepared.key_provider, key)
            )
    return origins


async def _keys_go_to(op_store, prepared: PreparedRouteUpdate | PreparedRouteCandidate) -> bool:
    """Whether the gateway already sends *prepared*'s keys where its base URL points."""
    origin = _url_origin(prepared.base_url)
    return origin is not None and origin in await _origins_given_keys(op_store, prepared)


async def _audit_check(
    op_store,
    actor: AuditActor,
    *,
    model_id: str,
    route_id: str | None,
    prepared: PreparedRouteUpdate | PreparedRouteCandidate,
    error: str | None = None,
) -> None:
    """Record one upstream check of *prepared*, or its refusal, and where it points."""
    details: dict[str, Any] = {
        "model_id": model_id,
        "route_id": route_id,
        "upstream_provider": prepared.upstream_provider,
        "base_url": prepared.base_url,
        "api_key_id": prepared.api_key_id,
    }
    await log_admin_action(
        op_store,
        action="routing.provider_routes.verify",
        actor=actor,
        target=AuditTarget.model(model_id),
        details=details if error is None else {**details, "error": error},
        success=error is None,
    )


async def _audited_check(
    op_store,
    actor: AuditActor,
    *,
    model_id: str,
    route_id: str | None,
    prepared: PreparedRouteUpdate | PreparedRouteCandidate,
) -> None:
    """Check *prepared* against its upstream, and audit the check whatever it answers.

    Raises:
        HTTPException: 400 when the upstream refuses the check.
    """
    try:
        await _verify_provider_route(prepared)
    except HTTPException as exc:
        await _audit_check(
            op_store,
            actor,
            model_id=model_id,
            route_id=route_id,
            prepared=prepared,
            error=str(exc.detail),
        )
        raise
    await _audit_check(op_store, actor, model_id=model_id, route_id=route_id, prepared=prepared)


async def _verify_dry_run(
    op_store,
    actor: AuditActor,
    *,
    model_id: str,
    route_id: str | None,
    prepared: PreparedRouteUpdate | PreparedRouteCandidate,
) -> None:
    """Check *prepared* against its upstream, saving nothing, and record that it was checked.

    A check sends the provider's stored key -- the one named, or the provider's
    own -- to the route's base URL. Saving nothing, it left nothing to see, so a
    base URL of anyone's choosing collected the key unnoticed. A check now goes
    only where those keys already go (:func:`_origins_given_keys`): the scheme,
    host and port of the provider's own base URL, or of a live route that sends
    them. Saving a route elsewhere asks the signed-in administrator to confirm
    first (:func:`_verify_for_save`), and is audited the same way.

    Raises:
        HTTPException: 422 for a scheme, host or port the keys do not go to;
            400 when the upstream refuses the check.
    """
    if not await _keys_go_to(op_store, prepared):
        await _audit_check(
            op_store,
            actor,
            model_id=model_id,
            route_id=route_id,
            prepared=prepared,
            error="the provider's keys do not go to this scheme, host and port",
        )
        origin = _url_origin(prepared.base_url)
        where = _origin_text(origin) if origin else prepared.base_url
        save_instead = (
            "Save the route instead: saving asks you to confirm, checks it against the "
            "upstream the same way, and the audit log records where it points."
        )
        if not _route_secrets(prepared.adapter):
            # A route that holds no key sends none now, but a key added for its
            # provider later joins it, so the rule is the same; the words differ.
            raise HTTPException(
                status_code=422,
                detail=f"No route of {prepared.key_provider} goes to {where}. This route "
                f"sends no API key, but a key added for {prepared.key_provider} later would be "
                f"sent there. {save_instead}",
            )
        raise HTTPException(
            status_code=422,
            detail=f"Verify would send {prepared.key_provider}'s stored API keys to {where}, "
            f"where no route of that provider sends them. {save_instead}",
        )
    await _audited_check(op_store, actor, model_id=model_id, route_id=route_id, prepared=prepared)


#: What a save that would send a provider's keys somewhere new asks to confirm.
#: Like every action raised to the console, it names no provider, model or
#: host: the console tells the request for a confirmation by its error code,
#: which a message matching another code's words would hide.
_KEYS_ELSEWHERE = "Sending the provider's stored API keys where none of its routes sends them"
#: What creating a model accounts other than administrators may use asks to confirm:
#: one whose role is not ``admin``, or one reserved for an application, whose
#: users reach it whatever its role (:mod:`serving.reserved_models`).
_MODEL_FOR_OTHER_ACCOUNTS = "Creating a model that accounts other than administrators may use"
#: What removing a catalog model with its last route asks to confirm.
_CATALOG_MODEL_REMOVAL = "Removing a model from the model catalog with its last route"


@dataclass(frozen=True, slots=True)
class _AlsoConfirm:
    """A change a route save makes beyond the route, which the administrator confirms.

    It is confirmed together with the keys' new address when the route needs
    that too, since a fresh single sign-on confirms one change only.
    """

    #: What the administrator is asked to confirm, in fixed words.
    action: str
    #: The audit action a refused confirmation is recorded as, failed.
    audited_as: str
    #: What that record holds, beside the error.
    details: dict[str, Any]


async def _verify_for_save(
    request: Request,
    op_store,
    actor: AuditActor,
    *,
    model_id: str,
    route_id: str | None,
    prepared: PreparedRouteUpdate | PreparedRouteCandidate,
    password: str | None,
    also_confirm: _AlsoConfirm | None = None,
) -> None:
    """Check the route a save writes against its upstream before anything is saved.

    The check sends the provider's stored key to the route's base URL. Where
    the provider's keys already go -- the same scheme, host and port
    (:func:`_origins_given_keys`) -- it runs at once, so an ordinary edit is
    unchanged. Anywhere else, plain http or another port on the provider's own
    host included, the signed-in administrator confirms first
    (:func:`confirm_administrator`), so neither a copied console session alone
    nor ``ADMIN_TOKEN``, which has no account to confirm, can point the keys at
    a server of its choosing. A signed-in administrator who sent no
    ``password`` is asked for it before any proof is checked, which costs no
    sign-in attempt; an empty one confirms with an authenticator code or a
    fresh single sign-on instead. Every check is audited as Verify's
    (``routing.provider_routes.verify``), a failed one too, and so is a refused
    confirmation, without the password. Asking for one --
    ``ADMIN_CONFIRMATION_REQUIRED``, or a code the session owes -- is the
    console's ordinary way to a confirmed save and is not audited.

    *also_confirm* is a change the save makes beyond the route, which needs
    the same confirmation wherever the keys go: one confirmation covers both,
    and a refused one is audited as that change's action too.

    Raises:
        AdminConfirmationRequiredError: 403, asking the signed-in administrator
            to confirm.
        HTTPException: 403 for the admin token and 400 or 429 for a refused
            confirmation; 400 when the upstream refuses the check.
        TwoFactorRequiredError: 403 when the session owes a code.
    """
    keys_elsewhere = not await _keys_go_to(op_store, prepared)
    if keys_elsewhere or also_confirm is not None:
        if also_confirm is None:
            action = _KEYS_ELSEWHERE
        elif keys_elsewhere:
            action = f"{also_confirm.action}, and {_KEYS_ELSEWHERE[0].lower()}{_KEYS_ELSEWHERE[1:]}"
        else:
            action = also_confirm.action
        if password is None and get_admin_user_id(request) is not None:
            raise AdminConfirmationRequiredError(action)
        try:
            await confirm_administrator(request, op_store, password or None, action=action)
        except HTTPException as exc:
            # The admin token, a wrong password, too many attempts: nothing was
            # sent or saved, but the attempt is on record.
            error = f"the confirmation was refused (HTTP {exc.status_code})"
            if keys_elsewhere:
                await _audit_check(
                    op_store,
                    actor,
                    model_id=model_id,
                    route_id=route_id,
                    prepared=prepared,
                    error=error,
                )
            if also_confirm is not None:
                await log_admin_action(
                    op_store,
                    action=also_confirm.audited_as,
                    actor=actor,
                    target=AuditTarget.model(model_id),
                    details={**also_confirm.details, "error": error},
                    success=False,
                )
            raise
    await _audited_check(op_store, actor, model_id=model_id, route_id=route_id, prepared=prepared)


async def _prepare_candidate_from_payload(
    services,
    op_store,
    *,
    model_id: str,
    payload: CreateProviderRouteRequest,
) -> PreparedRouteCandidate:
    upstream_provider = _target_provider_from_request(
        payload.upstream_provider,
        payload.openrouter_provider,
    )
    openrouter_sort = _openrouter_sort_from_request(
        payload.upstream_provider,
        payload.openrouter_sort,
    )
    await _load_unsynced_provider(op_store, upstream_provider)
    candidate = await _prepare_route_candidate(
        services,
        op_store,
        model_id=model_id,
        route_type=payload.route_type,
        upstream_provider=upstream_provider,
        openrouter_sort=openrouter_sort,
        base_url=payload.base_url,
        api_key_id=payload.api_key_id,
        provider_model_id=payload.provider_model_id,
        quota_limit=payload.quota_limit,
        concurrency_limit=payload.concurrency_limit,
        weight=payload.weight,
        capabilities=payload.capabilities.model_dump(exclude_none=True),
        deployment_type=payload.deployment_type,
    )
    _refuse_unmappable_effort(candidate.adapter, payload.capabilities.model_dump(exclude_none=True))
    return candidate


async def _prepare_model_candidate_from_payload(
    services,
    op_store,
    *,
    payload: CreateProviderRouteModelRequest,
    route_id: str | None = None,
) -> PreparedRouteCandidate:
    # The auto models are served under these names (serving/auto_mode.py). A
    # model created under one would be hidden by a tier of that name, or turn
    # auto off at the next start. Checked here, on the admin's request, and not
    # where persisted models are restored, so one created before the names were
    # reserved still loads.
    if is_auto_model_id(payload.model_id.strip()):
        raise HTTPException(
            status_code=422,
            detail=f"Model id {payload.model_id.strip()!r} is reserved for auto models",
        )
    upstream_provider = _target_provider_from_request(
        payload.upstream_provider,
        payload.openrouter_provider,
    )
    openrouter_sort = _openrouter_sort_from_request(
        payload.upstream_provider,
        payload.openrouter_sort,
    )
    await _load_unsynced_provider(op_store, upstream_provider)
    candidate = await _prepare_model_route_candidate(
        services,
        op_store,
        model_id=payload.model_id,
        route_type=payload.route_type,
        upstream_provider=upstream_provider,
        openrouter_sort=openrouter_sort,
        base_url=payload.base_url,
        api_key_id=payload.api_key_id,
        provider_model_id=payload.provider_model_id,
        quota_limit=payload.quota_limit,
        concurrency_limit=payload.concurrency_limit,
        weight=payload.weight,
        deployment_type=payload.deployment_type,
        pricing=payload.pricing,
        capabilities=payload.capabilities.model_dump(exclude_none=True),
        strategy=payload.strategy,
        route_id=route_id,
    )
    _refuse_unmappable_effort(candidate.adapter, payload.capabilities.model_dump(exclude_none=True))
    return candidate


async def _prepare_update_context_from_payload(
    services,
    op_store,
    *,
    model_route_path: str,
    payload: UpdateProviderRouteRequest,
) -> PreparedRouteUpdateContext:
    model_id, route_id, route = _split_model_route_path(services, model_route_path)
    old_entries = _raw_route_entries(route)
    old_adapter, old_weight, old_endpoint_id = old_entries[
        _route_index_for_id(old_entries, route_id)
    ]
    old_upstream_provider = _upstream_provider(old_adapter)
    route_provider = _route_provider(old_adapter)
    raw_upstream_provider = payload.upstream_provider or payload.provider
    if not raw_upstream_provider:
        raise HTTPException(status_code=422, detail="upstream_provider must not be blank")
    upstream_provider = _target_provider_from_request(
        raw_upstream_provider,
        payload.openrouter_provider,
    )
    openrouter_sort = _openrouter_sort_from_request(
        raw_upstream_provider,
        payload.openrouter_sort,
    )
    provider_model_id = payload.provider_model_id.strip() if payload.provider_model_id else None
    if payload.provider_model_id is not None and not provider_model_id:
        raise HTTPException(status_code=422, detail="provider_model_id must not be blank")

    await _load_unsynced_provider(op_store, upstream_provider)
    update = await _prepare_route_update(
        services,
        op_store,
        model_id=model_id,
        route_id=route_id,
        upstream_provider=upstream_provider,
        openrouter_sort=openrouter_sort,
        base_url=payload.base_url,
        api_key_id=payload.api_key_id,
        provider_model_id_override=provider_model_id,
        quota_limit_override=payload.quota_limit,
        concurrency_limit_override=payload.concurrency_limit,
        deployment_type_override=payload.deployment_type,
    )
    if update.endpoint_id != old_endpoint_id:
        # A move mints the endpoint id of its new target, which another route
        # of the model may already hold (a runtime route, say), or a deleted
        # route may need for its restore. Boot skips a saved edit only while a
        # live route holds its endpoint, and keeps the row.
        _ensure_route_id_available(
            _identity_entries(route),
            route_id,
            update.endpoint_id,
            replacing_route_id=route_id,
        )
    return PreparedRouteUpdateContext(
        model_id=model_id,
        route_id=route_id,
        route=route,
        old_adapter=old_adapter,
        old_weight=float(old_weight),
        old_endpoint_id=old_endpoint_id,
        old_upstream_provider=old_upstream_provider,
        route_provider=route_provider,
        update=update,
    )


def _clear_weight_override_snapshot(services, model_id: str, endpoint_id: str) -> None:
    resolver = getattr(services, "weight_override_resolver", None)
    if resolver is not None:
        clear_override = getattr(resolver, "clear_override", None)
        if callable(clear_override):
            clear_override(model_id, endpoint_id)


async def _delete_weight_override_for_route(
    services,
    op_store,
    *,
    model_id: str,
    endpoint_id: str,
) -> None:
    try:
        await op_store.delete_weight_override(model_id, endpoint_id)
        _clear_weight_override_snapshot(services, model_id, endpoint_id)
    except Exception as exc:
        logger.warning(
            "Failed to delete weight override while removing runtime route "
            "model=%s endpoint_id=%s: %s",
            model_id,
            endpoint_id,
            exc,
        )


async def _clear_capability_override_for_route(
    services,
    op_store,
    *,
    model_id: str,
    route_id: str,
) -> None:
    """Drop a route id's capability override, so a route added later under it starts clean.

    Called once a runtime route has left the route table, and before a new
    route takes an id: the new route declares its own capabilities, and a row
    left behind by an earlier route (or one a failed cleanup kept) must not
    replace them. A failed delete raises, so each caller decides whether it
    can go on with the row still stored.
    """
    route = services.router.routes.get(model_id)
    overrides = getattr(route, CAPABILITY_OVERRIDES_ATTR, None) if route is not None else None
    if overrides:
        overrides.pop(route_id, None)
    await op_store.delete_route_capability_override(model_id, route_id)


async def _delete_weight_overrides_for_model(
    services,
    op_store,
    *,
    model_id: str,
    fallback_endpoint_id: str,
) -> None:
    try:
        rows = await op_store.list_weight_overrides_for_model(model_id)
    except Exception as exc:
        logger.warning(
            "Failed to list weight overrides while removing runtime model=%s: %s",
            model_id,
            exc,
        )
        rows = [{"endpoint_id": fallback_endpoint_id}]

    endpoint_ids = {str(row["endpoint_id"]) for row in rows if row.get("endpoint_id") is not None}
    endpoint_ids.add(fallback_endpoint_id)
    for endpoint_id in endpoint_ids:
        await _delete_weight_override_for_route(
            services,
            op_store,
            model_id=model_id,
            endpoint_id=endpoint_id,
        )


def _invalidate_model_visibility(services, model_id: str) -> None:
    """Drop this process's cached visibility override of *model_id*.

    The resolver keeps an override for up to its TTL. A model that leaves this
    process drops it, so a model later created or restored under the same id
    is not served with the earlier model's access for that long.
    """
    resolver = getattr(services, "model_visibility_resolver", None)
    invalidate = getattr(resolver, "invalidate_model", None)
    if callable(invalidate):
        invalidate(model_id)


async def _teardown_runtime_model_locked(
    services,
    op_store,
    *,
    model_id: str,
    route,
    route_id: str,
    persistence_cleared: bool = False,
) -> tuple[object, float, str]:
    """Remove a runtime-created model while its transition lock is held.

    Deleting the last route of a runtime model removes the model itself: drop the
    in-memory route, clear any runtime strategy override/managed router, and delete
    persisted runtime settings/visibility/weight overrides so the model is not
    resurrected and does not inherit stale access or routing policy on restart.
    """
    entries = _raw_route_entries(route)
    adapter, raw_weight, endpoint_id = entries[_route_index_for_id(entries, route_id)]

    is_runtime = _is_runtime_created_route(route)
    services.routing_reconciler.tombstone_model_fail_closed(
        model_id,
        drop_catalog_seed=not is_runtime,
        schedule_recovery=is_runtime and not persistence_cleared,
    )

    if not persistence_cleared:
        for setting_key in (
            _model_required_role_setting_key(model_id),
            _model_strategy_setting_key(model_id),
            *model_routewise_setting_keys(model_id),
            offload_route_setting_key(model_id),
        ):
            try:
                await op_store.delete_setting(setting_key)
            except Exception as exc:
                logger.warning(
                    "Failed to delete setting %s while removing runtime model=%s: %s",
                    setting_key,
                    model_id,
                    exc,
                )

        try:
            await op_store.delete_model_visibility_override(model_id)
        except Exception as exc:
            logger.warning(
                "Failed to delete visibility override while removing runtime model=%s: %s",
                model_id,
                exc,
            )

    if not persistence_cleared:
        try:
            await op_store.delete_model_concurrency_exemption(model_id)
        except Exception as exc:
            logger.warning(
                "Failed to delete concurrency exemption while removing runtime model=%s: %s",
                model_id,
                exc,
            )

    concurrency_resolver = getattr(services, "model_concurrency_resolver", None)
    if concurrency_resolver is not None:
        invalidate = getattr(concurrency_resolver, "invalidate_model", None)
        if callable(invalidate):
            invalidate(model_id)

    if not persistence_cleared:
        await _delete_weight_overrides_for_model(
            services,
            op_store,
            model_id=model_id,
            fallback_endpoint_id=endpoint_id,
        )
    return adapter, float(raw_weight), endpoint_id


def _effective_weight(services, model_id: str, raw_weight: float, endpoint_id: str) -> float:
    resolver = getattr(services, "weight_override_resolver", None)
    if resolver is None:
        return float(raw_weight)
    get_snapshot = getattr(resolver, "get_snapshot_for_model", None)
    if get_snapshot is None:
        return float(raw_weight)
    return float(get_snapshot(model_id).get(endpoint_id, raw_weight))


def _quota_state_for_row(services: AppServices, model_id: str, adapter) -> dict[str, Any]:
    if _route_type(adapter) != "quota":
        return {}
    quota_pool_id = getattr(adapter.config, "quota_pool", None)
    if not quota_pool_id:
        return {}
    registry = services.model_router_registry
    if registry is None:
        return {}
    try:
        router_obj = registry.get_router(model_id)
    except Exception:
        logger.debug("provider route quota state unavailable", exc_info=True)
        return {}
    routewise_router = routewise_router_for(router_obj)
    if routewise_router is None:
        return {}
    quota_pool = routewise_router.quota_pools.get(str(quota_pool_id))
    if quota_pool is None or not quota_pool.ready:
        return {}
    used = quota_pool.effective_used
    return {
        "quota_current_limit": int(quota_pool.limit),
        "quota_used": float(used) if used is not None else None,
        "quota_remaining": int(quota_pool.remaining),
        "quota_reset_at": quota_pool.reset_at,
    }


def _quota_limit_for_row(adapter, override_row: dict[str, Any] | None) -> int | None:
    if _route_type(adapter) != "quota":
        return None
    if override_row and override_row.get("quota_limit") is not None:
        return int(override_row["quota_limit"])
    return _quota_limit_for_adapter(adapter)


def _concurrency_limit_for_row(adapter, override_row: dict[str, Any] | None) -> int | None:
    if _route_type(adapter) != "concurrency":
        return None
    if override_row and override_row.get("concurrency_limit") is not None:
        return int(override_row["concurrency_limit"])
    return _concurrency_limit_for_adapter(adapter)


async def _route_row(
    services,
    op_store,
    *,
    model_id: str,
    strategy: str,
    route_id: str,
    adapter,
    yaml_weight: float,
    endpoint_id: str,
    override_row: dict[str, Any] | None,
    removed: bool = False,
    key_lists: dict[tuple[str, str], Any] | None = None,
) -> ProviderRouteItem:
    is_runtime = _is_runtime_candidate(adapter)
    route_metadata = getattr(adapter.config, "route_metadata", None)
    route_metadata = route_metadata if isinstance(route_metadata, dict) else {}

    # Runtime-added candidates own their full config row. Ignore any stale
    # override row for the same route_id so list responses do not mix sources.
    stored_override = None if is_runtime else override_row
    # A row that could not be applied (its host did not resolve, say) leaves
    # the route on what it served, its models.yaml target at start. Report
    # what is actually serving instead of the row, and say the row is not in
    # effect.
    override_applied = stored_override is None or _canonical_base_url(
        str(stored_override["base_url"])
    ) == _canonical_base_url(str(adapter.config.base_url))
    effective_override = stored_override if override_applied else None
    raw_route_provider = _route_provider(adapter)
    raw_upstream_provider = (
        str(effective_override["provider"]) if effective_override else _upstream_provider(adapter)
    )
    route_target = _target_for_provider(raw_route_provider)
    target = _target_for_provider(raw_upstream_provider)
    route_provider = _primary_provider_for_target(route_target)
    upstream_provider = _primary_provider_for_target(target)
    openrouter_provider = _openrouter_pin_for_target(target)
    openrouter_sort = (
        str(effective_override["openrouter_sort"])
        if effective_override and effective_override.get("openrouter_sort") is not None
        else _openrouter_sort(adapter)
    )
    api_key_id = (
        str(effective_override["api_key_id"])
        if effective_override and effective_override.get("api_key_id") is not None
        else (
            str(route_metadata["api_key_id"])
            if is_runtime and route_metadata.get("api_key_id") is not None
            else None
        )
    )
    api_key = await _api_key_ref(
        op_store,
        key_provider=target.key_provider,
        api_key_id=api_key_id,
        sends_no_key=_sends_no_key(adapter),
        key_lists=key_lists,
    )
    base_url = (
        str(effective_override["base_url"]) if effective_override else str(adapter.config.base_url)
    )
    provider_model_id = (
        str(effective_override["provider_model_id"])
        if effective_override and effective_override.get("provider_model_id") is not None
        else getattr(adapter.config, "provider_model_id", None)
    )
    source = "runtime" if is_runtime else ("override" if stored_override else "yaml")
    capabilities = _config_capabilities(adapter.config)
    baseline = _baseline_capabilities(adapter.config)
    preset = inherited_effort_map(adapter.config)
    published = adapter_effort_domain(adapter)
    live_route = services.router.routes.get(model_id)
    # What /v1/models lists for the model: only the levels every route delivers.
    model_published = (
        model_effort_domain(live_adapter for live_adapter, _ in live_route.adapters)
        if live_route is not None
        else None
    )
    overrides = getattr(live_route, CAPABILITY_OVERRIDES_ATTR, None) or {}
    saved_override = overrides.get(route_id)
    removed_has_override = bool(removed and isinstance(saved_override, dict))
    if removed_has_override:
        capabilities = dict(saved_override)
        if capabilities.get(EFFORT_MAP_FIELD) is None and baseline.get(EFFORT_MAP_FIELD):
            capabilities[EFFORT_MAP_FIELD] = dict(baseline[EFFORT_MAP_FIELD])
    if overrides.get(route_id, {}).get(EFFORT_MAP_FIELD) and EFFORT_MAP_FIELD in capabilities:
        effort_source = "override"
    elif EFFORT_MAP_FIELD in capabilities:
        effort_source = "configured"
    elif preset:
        effort_source = "preset"
        capabilities[EFFORT_MAP_FIELD] = dict(preset)
    else:
        effort_source = "unknown" if published is None else "configured"
    uses_preset_baseline = bool(preset and EFFORT_MAP_FIELD not in baseline)
    if uses_preset_baseline:
        baseline[EFFORT_MAP_FIELD] = dict(preset)
    admission = getattr(adapter.config, "admission", None)
    socket_path = getattr(adapter.config, "admission_lease_socket", None)
    deployment_type = resolve_deployment_type(
        getattr(adapter.config, "deployment_type", None),
        adapter.config.base_url,
    )
    return ProviderRouteItem(
        model_id=model_id,
        strategy=strategy,
        remote_strategy=_remote_strategy_for_model(services, model_id, strategy),
        configured_strategy=_configured_strategy_for_model(services, model_id),
        route_id=route_id,
        route_type=_route_type(adapter),
        provider=route_provider,
        upstream_provider=upstream_provider,
        openrouter_provider=openrouter_provider,
        openrouter_sort=openrouter_sort,
        key_provider=target.key_provider,
        base_url=base_url,
        # The live value: a NULL row declaration follows the model catalog.
        deployment_type=deployment_type,
        self_hosted=is_local_endpoint(adapter.config.base_url, deployment_type=deployment_type),
        admission=admission,
        admission_lease_socket=socket_path,
        nimbus_instance_id=managed_id(socket_path),
        api_key_id=api_key_id,
        api_key=api_key,
        provider_model_id=provider_model_id,
        quota_limit=_quota_limit_for_row(adapter, effective_override),
        concurrency_limit=_concurrency_limit_for_row(adapter, effective_override),
        **_quota_state_for_row(services, model_id, adapter),
        endpoint_id=endpoint_id,
        yaml_weight=float(yaml_weight),
        effective_weight=_effective_weight(services, model_id, float(yaml_weight), endpoint_id),
        source=source,
        override_applied=override_applied,
        disabled=_route_state(services, model_id, route_id).disabled,
        removed=removed,
        **_batch_fields(services, model_id, route_id, adapter),
        updated_at=stored_override.get("updated_at") if stored_override else None,
        updated_by=stored_override.get("updated_by") if stored_override else None,
        capabilities=RouteCapabilitiesItem(**capabilities),
        capabilities_baseline=RouteCapabilitiesItem(**baseline),
        capabilities_overridden=(
            removed_has_override or isinstance(route_metadata.get(_CAPABILITY_BASELINE), dict)
        ),
        reasoning_effort_mappable=bool(getattr(adapter, "forwards_reasoning_effort", False)),
        reasoning_efforts_published=published,
        model_reasoning_efforts_published=model_published,
        reasoning_effort_source=effort_source,
        reasoning_effort_preset_label=(
            adapter.config.reasoning_effort_preset_label if uses_preset_baseline else None
        ),
    )


async def _build_routes_for_model(
    services,
    op_store,
    *,
    model_id: str,
    route,
    overrides: dict[str, dict[str, Any]],
    key_lists: dict[tuple[str, str], Any] | None = None,
) -> list[ProviderRouteItem]:
    strategy = _strategy_for_model(services, model_id)
    key_lists = {} if key_lists is None else key_lists
    rows: list[ProviderRouteItem] = []
    removed_entries = _removed_baseline_entries(route)
    for adapter, yaml_weight, endpoint_id in [*_raw_route_entries(route), *removed_entries]:
        if _nimbus_engine(adapter):
            # Owned by the Nimbus editor even when inactive.
            continue
        route_id = _route_id_for_entry(adapter, endpoint_id)
        rows.append(
            await _route_row(
                services,
                op_store,
                model_id=model_id,
                strategy=strategy,
                route_id=route_id,
                adapter=adapter,
                yaml_weight=float(yaml_weight),
                endpoint_id=endpoint_id,
                override_row=overrides.get(route_id),
                # Listed so it can be restored; it shows its models.yaml target.
                removed=any(entry[0] is adapter for entry in removed_entries),
                key_lists=key_lists,
            )
        )
    return rows


def _rows_by_route_id(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(row["route_id"]): row for row in rows}


def _can_use_tx_compensation(config_store: Any, op_store: Any) -> bool:
    """Return True when both configuration and operational stores share PostgreSQL transactions."""
    from unittest.mock import NonCallableMock

    return (
        config_store is not None
        and not isinstance(config_store, NonCallableMock)
        and not isinstance(op_store, NonCallableMock)
        and hasattr(op_store, "on_connection")
    )


async def _read_owned_model_revision(
    conn: Any,
    model_id: str,
    *,
    lock: bool = False,
) -> tuple[str, int | None] | None:
    """Return ``(epoch, model_revision)`` identifying the exact committed write on *conn*."""
    from serving.config import revisions

    version, _ = (
        await revisions.lock_version(conn, "routing")
        if lock
        else await revisions.read_version(conn, "routing")
    )
    if version is None:
        return None
    rev_val = await conn.fetchval(
        "SELECT revision FROM routing_config_revisions WHERE model_id = $1",
        model_id,
    )
    return version.epoch, (int(rev_val) if rev_val is not None else None)


async def _save_provider_route_config_on_store(
    store,
    *,
    model_id: str,
    route_id: str,
    snapshot: dict[str, Any] | None,
) -> None:
    if snapshot is None:
        await store.delete_provider_route_config(model_id, route_id)
        return
    raw_deployment_type = snapshot.get("deployment_type")
    restored_deployment_type = (
        infer_deployment_type(str(snapshot["base_url"]))
        if raw_deployment_type == "auto"
        else raw_deployment_type
    )
    restored_deployment_inferred = (
        True
        if raw_deployment_type == "auto"
        else bool(snapshot.get("deployment_type_inferred", False))
    )
    try:
        await store.upsert_provider_route_config(
            model_id,
            route_id,
            str(snapshot["provider"]),
            snapshot.get("openrouter_sort"),
            str(snapshot["base_url"]),
            snapshot.get("api_key_id"),
            str(snapshot["provider_model_id"]),
            snapshot.get("quota_limit"),
            snapshot.get("concurrency_limit"),
            snapshot.get("updated_by"),
            deployment_type=restored_deployment_type,
            deployment_type_inferred=restored_deployment_inferred,
        )
    except nimbus_routes.NimbusRouteConflict as exc:
        raise HTTPException(409, str(exc)) from exc


async def _write_provider_route_config(
    op_store,
    *,
    model_id: str,
    route_id: str,
    snapshot: dict[str, Any] | None,
    instance_id: str | None = None,
    tx: Any | None = None,
    conn: Any | None = None,
) -> tuple[str, int | None] | None:
    """Serialize a route override (including rollback) with managed catalog edits."""
    if tx is not None and conn is not None:
        if snapshot is not None:
            try:
                await validate_override(
                    tx, model_id, route_id, str(snapshot["base_url"]), instance_id
                )
            except RoutingRuntimeError as exc:
                _raise_http(exc)
        await _save_provider_route_config_on_store(
            op_store.on_connection(conn),
            model_id=model_id,
            route_id=route_id,
            snapshot=snapshot,
        )
        return await _read_owned_model_revision(conn, model_id)

    config_store = app_config.attached_store()
    if config_store is None:
        if instance_id:
            raise HTTPException(503, "Nimbus configuration needs a database")
        await _save_provider_route_config_on_store(
            op_store,
            model_id=model_id,
            route_id=route_id,
            snapshot=snapshot,
        )
        return None
    async with config_store.transaction() as open_tx, open_tx.connection() as open_conn:
        if snapshot is not None:
            try:
                await validate_override(
                    open_tx, model_id, route_id, str(snapshot["base_url"]), instance_id
                )
            except RoutingRuntimeError as exc:
                _raise_http(exc)
        bound_store = (
            op_store.on_connection(open_conn) if hasattr(op_store, "on_connection") else op_store
        )
        await _save_provider_route_config_on_store(
            bound_store,
            model_id=model_id,
            route_id=route_id,
            snapshot=snapshot,
        )
        if _can_use_tx_compensation(config_store, op_store):
            return await _read_owned_model_revision(open_conn, model_id)
        return None


async def _restore_provider_route_candidate_snapshot(
    op_store,
    *,
    model_id: str,
    route_id: str,
    snapshot: dict[str, Any],
) -> None:
    """Restore the semantic contents of one runtime candidate row."""
    # The snapshot is a row as read back, so its JSONB columns are JSON text;
    # passed through as-is, the store would encode them a second time.
    restored_deployment_type, restored_deployment_inferred = resolve_deployment_classification(
        snapshot.get("deployment_type"),
        str(snapshot["base_url"]),
        inferred=bool(snapshot.get("deployment_type_inferred", False)),
    )
    await op_store.upsert_provider_route_candidate(
        model_id,
        route_id,
        str(snapshot["route_type"]),
        str(snapshot["provider"]),
        snapshot.get("openrouter_sort"),
        str(snapshot["base_url"]),
        snapshot.get("api_key_id"),
        str(snapshot["provider_model_id"]),
        snapshot.get("quota_limit"),
        snapshot.get("concurrency_limit"),
        float(snapshot["weight"]),
        _jsonb_value(snapshot.get("pricing")),
        _jsonb_value(snapshot.get("capabilities")),
        snapshot.get("updated_by"),
        deployment_type=restored_deployment_type,
        deployment_type_inferred=restored_deployment_inferred,
        endpoint_id=snapshot.get("endpoint_id"),
    )


@router.get("/routing/provider-routes/{model_id:path}", response_model=ListProviderRoutesResponse)
async def list_provider_routes(
    model_id: str,
    _admin_id: str = Depends(verify_admin_access),
    services: AppServices = Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ListProviderRoutesResponse:
    """List runtime provider route targets for one canonical model."""
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")

    route = _validate_canonical_route(services, model_id)
    override_rows = await op_store.list_provider_route_configs_for_model(model_id)
    strategy = _strategy_for_model(services, model_id)
    return ListProviderRoutesResponse(
        model_id=model_id,
        strategy=strategy,
        remote_strategy=_remote_strategy_for_model(services, model_id, strategy),
        configured_strategy=_configured_strategy_for_model(services, model_id),
        provider_options=await _route_provider_options(op_store),
        openrouter_provider_options=_openrouter_provider_options(services),
        routes=await _build_routes_for_model(
            services,
            op_store,
            model_id=model_id,
            route=route,
            overrides=_rows_by_route_id(override_rows),
        ),
    )


@router.get("/routing/provider-routes", response_model=ListAllProviderRoutesResponse)
async def list_all_provider_routes(
    _admin_id: str = Depends(verify_admin_access),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ListAllProviderRoutesResponse:
    """List runtime provider route targets for all canonical models."""
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")

    override_rows = await op_store.list_all_provider_route_configs()
    overrides_by_model: dict[str, dict[str, dict[str, Any]]] = {}
    for row in override_rows:
        model_id = str(row["model_id"])
        overrides_by_model.setdefault(model_id, {})[str(row["route_id"])] = row

    all_rows: list[ProviderRouteItem] = []
    key_lists: dict[tuple[str, str], Any] = {}
    for model_id in sorted(services.router.routes):
        route = services.router.routes[model_id]
        if not _is_canonical_model(model_id, route):
            continue
        all_rows.extend(
            await _build_routes_for_model(
                services,
                op_store,
                model_id=model_id,
                route=route,
                overrides=overrides_by_model.get(model_id, {}),
                key_lists=key_lists,
            )
        )
    return ListAllProviderRoutesResponse(
        provider_options=await _route_provider_options(op_store),
        openrouter_provider_options=_openrouter_provider_options(services),
        routes=all_rows,
    )


@router.post(
    "/routing/reasoning-effort-preset",
    response_model=RouteEffortPresetItem | RouteLegacyEffortItem | None,
)
async def preview_reasoning_effort_preset(
    payload: RouteEffortPresetTarget,
    _admin_id: str = Depends(verify_admin_access),
    services=Depends(get_services),
) -> RouteEffortPresetItem | RouteLegacyEffortItem | None:
    """Preview the effective effort default without probing the selected upstream."""
    target = _target_for_provider(
        _target_provider_from_request(payload.provider, payload.openrouter_provider)
    )
    base_url = _normalize_base_url(payload.base_url)
    provider_model_id = payload.provider_model_id.strip()
    adapter_kind = target.kind
    if payload.model_route_path:
        _model_id, route_id, route = _split_model_route_path(services, payload.model_route_path)
        catalog_adapter = _effort_catalog_adapter(
            route, route_id, target, base_url, provider_model_id
        )
        if catalog_adapter is not None and has_legacy_effort_declaration(catalog_adapter.config):
            return RouteLegacyEffortItem(
                reasoning_efforts_published=adapter_effort_domain(catalog_adapter, legacy=True)
            )
        entries = _raw_route_entries(route)
        current_adapter = entries[_route_index_for_id(entries, route_id)][0]
        if _same_upstream_target(target, _upstream_provider(current_adapter)):
            adapter_kind = getattr(current_adapter, "registered_kind", None) or adapter_kind
    preset = find_reasoning_effort_preset(
        target.provider, adapter_kind, provider_model_id, base_url
    )
    if preset is None:
        return None
    return RouteEffortPresetItem(label=preset.label, reasoning_effort_map=dict(preset.effort_map))


@router.get(
    "/routing/openrouter-providers",
    response_model=ListOpenRouterProviderOptionsResponse,
)
async def list_openrouter_provider_options(
    provider_model_id: str = Query(..., min_length=1, max_length=512),
    _admin_id: str = Depends(verify_admin_access),
) -> ListOpenRouterProviderOptionsResponse:
    """List OpenRouter backend providers available for one OpenRouter model slug."""
    model_id = provider_model_id.strip()
    providers = await _fetch_openrouter_provider_options(model_id)
    return ListOpenRouterProviderOptionsResponse(
        provider_model_id=model_id,
        providers=providers,
    )


def _retry_in_routing_refresh(services, model_id: str) -> None:
    """Have the routing refresh try *model_id* again, whatever its revision counter says."""
    pending = getattr(services, "routing_retry_models", None)
    if isinstance(pending, set):
        pending.add(model_id)


async def _reconcile_model_via_runtime(
    services,
    op_store,
    model_id: str,
    *,
    strict: bool = False,
    required_route_id: str | None = None,
):
    """Publish *model_id* through ``RoutingReconciler`` (caller holds transition lock)."""
    reconciler = services.routing_reconciler
    try:
        return await reconciler.reconcile_model_locked(
            model_id,
            op_store=op_store,
            strict=strict,
            required_route_ids=(required_route_id,) if required_route_id else (),
            raise_on_unresolved=strict,
            openrouter_payload_fetcher=_fetch_openrouter_endpoint_payload,
        )
    except EnvelopeNotCalibratedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RoutingRuntimeError as exc:
        if not strict and isinstance(exc, RoutesNotResolvedError):
            raise
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


async def _reconcile_after_rollback_locked(services, op_store, model_id: str) -> None:
    """Reconcile in-memory routing state back to durable storage after a write rollback."""
    reconciler = services.routing_reconciler
    try:
        await reconciler.reconcile_model_locked(
            model_id,
            op_store=op_store,
            strict=False,
            raise_on_unresolved=False,
            openrouter_payload_fetcher=_fetch_openrouter_endpoint_payload,
        )
    except Exception:
        _retry_in_routing_refresh(services, reconciler.canonical_model_id(model_id))
        logger.error(
            "Failed to reconcile in-memory bundle after rolling back model=%s",
            model_id,
            exc_info=True,
        )


def _require_published_entry_for_route(bundle, route_id: str) -> tuple[Any, float, str]:
    """Return the published entry for *route_id* or fail closed if absent from *bundle*."""
    if bundle is not None:
        for ep in bundle.endpoints:
            if ep.spec.route_id == route_id:
                return ep.adapter, float(ep.spec.weight), ep.spec.endpoint_id
    raise HTTPException(
        status_code=503,
        detail=f"Provider route {route_id!r} could not be published",
    )


@router.patch(
    "/routing/provider-route-strategies/{model_id:path}",
    response_model=ListProviderRoutesResponse,
)
async def update_provider_route_strategy(
    model_id: str,
    payload: UpdateProviderRouteStrategyRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services: AppServices = Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ListProviderRoutesResponse:
    """Persist and hot-apply the router strategy for one canonical model."""
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")

    store = app_config.attached_store()
    snapshot = await StrategySnapshot.read(store, op_store, model_id) if store is not None else None
    if snapshot and model_id in nimbus_routes.decode(
        snapshot.settings.get(nimbus_routes.SETTING_KEY)
    ):
        raise HTTPException(409, "Change this model's strategy with its Nimbus settings")
    route = _validate_canonical_route(services, model_id)
    strategy_key = _model_strategy_setting_key(model_id)
    previous_setting: Any = None
    previous_setting_loaded = False
    strategy_committed = False
    written_revision = None

    async def write_strategy(bound) -> None:
        nonlocal previous_setting, previous_setting_loaded
        previous_setting = await bound.get_setting(strategy_key)
        previous_setting_loaded = True
        if payload.strategy not in MODEL_ROUTER_STRATEGIES:
            await bound.delete_setting(strategy_key)
        else:
            await bound.set_setting(strategy_key, payload.strategy, "string", admin_id)

    async def persist_strategy() -> None:
        nonlocal strategy_committed, written_revision
        if any(_nimbus_engine(a) for a, _, _ in _raw_route_entries(route)):
            raise HTTPException(409, "Change this model's strategy with its Nimbus settings")
        if store is None:
            await write_strategy(op_store)
            strategy_committed = True
            return
        async with store.transaction() as tx, tx.connection() as conn:
            await snapshot.lock_for_write(conn)
            if model_id in nimbus_routes.decode(await tx.fetch_setting(nimbus_routes.SETTING_KEY)):
                raise HTTPException(409, "Change this model's strategy with its Nimbus settings")
            await write_strategy(op_store.on_connection(conn))
            written_revision = await snapshot.model_revision(conn)
        strategy_committed = True
        await _reload_committed_exclusions(services)

    async def restore_previous(bound) -> None:
        if previous_setting is None:
            await bound.delete_setting(strategy_key)
            return
        await bound.set_setting(
            strategy_key,
            str(previous_setting["value"]),
            str(previous_setting.get("value_type") or "string"),
            previous_setting.get("updated_by"),
        )

    async def restore_strategy() -> None:
        if not previous_setting_loaded or not strategy_committed:
            return
        if store is None:
            await restore_previous(op_store)
        elif written_revision is not None:
            # A newer edit owns the strategy now, even if it wrote the same value.
            async with store.transaction() as tx, tx.connection() as conn:
                if await snapshot.model_revision(conn, lock=True) == written_revision:
                    await restore_previous(op_store.on_connection(conn))

    async def audit_strategy_update() -> None:
        await log_admin_action(
            op_store,
            action="routing.provider_routes.strategy.update",
            actor=actor,
            target=AuditTarget.model(model_id),
            details={
                "model_id": model_id,
                "strategy": payload.strategy,
            },
        )

    def guard(view: AppServices) -> None:
        _guard_strategy_switch(
            view,
            model_id,
            payload.strategy,
            snapshot,
            remote_routewise=payload.strategy == "nimbus"
            and _nimbus_uses_routewise(view, model_id),
        )

    async with model_router_transition_lock(services, model_id):
        route = _validate_canonical_route(services, model_id)
        if snapshot is not None:
            view, created = await _strategy_view(services, op_store, snapshot)
            try:
                _validate_model_router_strategy(view, model_id, payload.strategy)
                guard(view)
            finally:
                services.routing_reconciler._discard_unused_adapters(created)
        else:
            _validate_model_router_strategy(services, model_id, payload.strategy)
            guard(services)

        async def persist_and_reconcile_strategy() -> None:
            try:
                await persist_strategy()
                await _reconcile_model_via_runtime(
                    services,
                    op_store,
                    model_id,
                    strict=True,
                )
            except BaseException:
                try:
                    await restore_strategy()
                except Exception:
                    logger.error(
                        "Failed to roll back persisted strategy after failed publication model=%s",
                        model_id,
                        exc_info=True,
                    )
                await _reconcile_after_rollback_locked(services, op_store, model_id)
                raise
            await audit_strategy_update()

        await _finish_router_transition_on_cancellation(persist_and_reconcile_strategy())
    route = _validate_canonical_route(services, model_id)

    override_rows = await op_store.list_provider_route_configs_for_model(model_id)
    strategy = _strategy_for_model(services, model_id)
    return ListProviderRoutesResponse(
        model_id=model_id,
        strategy=strategy,
        remote_strategy=_remote_strategy_for_model(services, model_id, strategy),
        configured_strategy=_configured_strategy_for_model(services, model_id),
        provider_options=await _route_provider_options(op_store),
        openrouter_provider_options=_openrouter_provider_options(services),
        routes=await _build_routes_for_model(
            services,
            op_store,
            model_id=model_id,
            route=route,
            overrides=_rows_by_route_id(override_rows),
        ),
    )


async def _refuse_persisted_runtime_model_state(op_store, model_id: str) -> None:
    """Refuse to create *model_id* while rows of an earlier runtime model of that id remain.

    A crash can leave them behind, and the new model would take them over.

    Raises:
        HTTPException: 409 when a route, a route edit or a model setting is
            still stored under the id.
    """
    persisted_candidates = await op_store.list_provider_route_candidates_for_model(model_id)
    persisted_configs = await op_store.list_provider_route_configs_for_model(model_id)
    persisted_settings = [
        await op_store.get_setting(setting_key)
        for setting_key in _config_model_setting_keys(model_id)
    ]
    if persisted_candidates or persisted_configs or any(persisted_settings):
        raise HTTPException(
            status_code=409,
            detail=f"Persisted runtime model state already exists: {model_id}",
        )


async def _visibility_override_to_discard(op_store, model_id: str) -> dict[str, Any] | None:
    """A visibility override that an earlier model of *model_id* left, which a new one drops.

    Who may use a model is its override when it has one, else its own role
    (:class:`~serving.config.model_visibility.ModelVisibilityResolver`), and an
    override is keyed by the model's id alone. Removing a model from the model
    catalog leaves its override stored, so a model created under the same id
    would be open to whom that override opened the earlier one, whatever role
    it was created with. The new model drops it instead, as it drops the
    earlier model's capability overrides, so it is open to exactly the role it
    is created with, which the administrator confirms unless it is ``admin``
    and the model is reserved for no application.

    An override stays while the stored model catalog lists the id, or cannot be
    read to show it does not: it may belong to a catalog model of that id that
    this process does not serve, which takes a runtime model of the same id
    over at the next start, and dropping its override would open it unconfirmed.
    Creating the model is refused then.

    Returns:
        The override row to drop, or None when none is stored.

    Raises:
        HTTPException: 409 when an override is stored and the catalog lists
            the id or cannot be read.
    """
    row = await op_store.get_model_visibility_override(model_id)
    if row is None:
        return None
    listed = _stored_catalog_model_ids()
    if listed is None or model_id in listed:
        raise HTTPException(
            status_code=409,
            detail=(
                f"A visibility override is stored for {model_id}, and the model catalog lists "
                f"{model_id} or cannot be read: the override may be a catalog model's. Remove "
                f"{model_id} from the model catalog, or create the model under another id."
            ),
        )
    return row


@router.post("/routing/provider-route-models", response_model=ProviderRouteItem)
async def create_provider_route_model(
    request: Request,
    payload: CreateProviderRouteModelRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services: AppServices = Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ProviderRouteItem:
    """Create a DB-backed runtime model with its first provider route.

    Its route is checked against the upstream first (:func:`_verify_for_save`).
    A model that accounts other than administrators may use is confirmed by
    the signed-in administrator first, as changing who may use a model is
    (``PATCH /admin/models/{model_id}/visibility``): otherwise removing a
    model's last route and creating it again would widen who may use it
    unconfirmed. That is a model whose ``required_role`` is not ``admin``, and
    one whose id ``API_KEY_AUTHORIZATION_RESERVED_MODELS`` reserves for an
    application, which serves every user of that application whatever the
    role (:mod:`serving.reserved_models`). ``ADMIN_TOKEN`` cannot confirm, so
    it creates only admin-only models that no application has reserved. A
    visibility override an earlier model of the same id left is dropped, so
    the model is open to exactly that role
    (:func:`_visibility_override_to_discard`). What would refuse the model is
    checked before the confirmation, so a refused model spends none.
    """
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")
    if payload.strategy != "fixed" and services.model_router_registry is None:
        raise HTTPException(status_code=500, detail="Model router registry not configured")

    candidate = await _prepare_model_candidate_from_payload(
        services,
        op_store,
        payload=payload,
    )
    model_id = candidate.adapter.config.id
    # Checked again under the model's transition lock, once confirmed.
    await _refuse_persisted_runtime_model_state(op_store, model_id)
    await _visibility_override_to_discard(op_store, model_id)
    # The applications whose users the model serves whatever its role.
    reserved = reserved_for(model_id)
    await _verify_for_save(
        request,
        op_store,
        actor,
        model_id=model_id,
        route_id=candidate.route_id,
        prepared=candidate,
        password=payload.password,
        also_confirm=(
            None
            if payload.required_role == "admin" and not reserved
            else _AlsoConfirm(
                action=_MODEL_FOR_OTHER_ACCOUNTS,
                audited_as="routing.provider_routes.model.create",
                details={
                    "model_id": model_id,
                    "required_role": payload.required_role,
                    **({"reserved_for": reserved} if reserved else {}),
                    "route_id": candidate.route_id,
                    "upstream_provider": candidate.upstream_provider,
                    "base_url": candidate.base_url,
                },
            )
        ),
    )

    persisted_candidate = False
    persisted_setting_keys: list[str] = []
    transition_committed = False
    # Read again under the model's transition lock.
    discarded_override: dict[str, Any] | None = None

    async def persist_model_on_store(target_store) -> None:
        nonlocal persisted_candidate
        # A model of this name deleted by a build that kept no capability
        # overrides can leave rows behind; the new model declares its own.
        for row in await target_store.list_route_capability_overrides_for_model(model_id):
            await target_store.delete_route_capability_override(model_id, str(row["route_id"]))
        # Before the role marker commits the model, so no start serves it with
        # the earlier model's override. A create that fails later does not put
        # the override back: no model had the id to open.
        if discarded_override is not None:
            await target_store.delete_model_visibility_override(model_id)
            _invalidate_model_visibility(services, model_id)
        try:
            persisted_candidate = True
            await target_store.upsert_provider_route_candidate(
                model_id,
                candidate.route_id,
                candidate.route_type,
                candidate.upstream_provider,
                candidate.openrouter_sort,
                candidate.base_url,
                candidate.api_key_id,
                candidate.provider_model_id,
                candidate.quota_limit,
                candidate.concurrency_limit,
                candidate.weight,
                candidate.adapter.config.pricing,
                _declared_capabilities(candidate.adapter),
                admin_id,
                deployment_type=candidate.adapter.config.deployment_type,
                deployment_type_inferred=candidate.adapter.config.deployment_type_inferred,
            )
        except nimbus_routes.NimbusRouteConflict as exc:
            persisted_candidate = False
            raise HTTPException(409, str(exc)) from exc
        if services.model_router_registry is not None:
            strategy_key = _model_strategy_setting_key(model_id)
            persisted_setting_keys.append(strategy_key)
            await target_store.set_setting(
                strategy_key,
                payload.strategy,
                "string",
                admin_id,
            )
        # The role marker is the runtime-model commit record. Write it
        # last so a crash cannot publish a partially persisted strategy.
        required_role_key = _model_required_role_setting_key(model_id)
        persisted_setting_keys.append(required_role_key)
        await target_store.set_setting(
            required_role_key,
            payload.required_role,
            "string",
            admin_id,
        )

    async def audit_model_create() -> None:
        details: dict[str, Any] = {
            "model_id": model_id,
            "strategy": payload.strategy,
            "required_role": payload.required_role,
            "route_id": candidate.route_id,
            "route_type": candidate.route_type,
            "upstream_provider": candidate.upstream_provider,
            "openrouter_sort": candidate.openrouter_sort,
            "endpoint_id": candidate.endpoint_id,
            "api_key_id": candidate.api_key_id,
            "quota_limit": candidate.quota_limit,
            "concurrency_limit": candidate.concurrency_limit,
            "weight": candidate.weight,
            "capabilities": _declared_capabilities(candidate.adapter),
            "deployment_type": candidate.adapter.config.deployment_type,
        }
        if reserved:
            details["reserved_for"] = reserved
        if discarded_override is not None:
            details["discarded_override_required_role"] = discarded_override.get("required_role")
        await log_admin_action(
            op_store,
            action="routing.provider_routes.model.create",
            actor=actor,
            target=AuditTarget.model(model_id),
            details=details,
        )

    published_adapter = candidate.adapter
    published_weight = candidate.weight
    published_endpoint_id = candidate.endpoint_id

    async with model_router_transition_lock(services, model_id):
        await _refuse_persisted_runtime_model_state(op_store, model_id)
        discarded_override = await _visibility_override_to_discard(op_store, model_id)

        async def persist_and_reconcile_new_model() -> None:
            nonlocal transition_committed
            nonlocal published_adapter, published_weight, published_endpoint_id
            config_store = app_config.attached_store()
            use_tx = _can_use_tx_compensation(config_store, op_store)
            owned_revision: tuple[str, int | None] | None = None
            db_committed = False
            try:
                if use_tx:
                    assert config_store is not None
                    async with config_store.transaction() as tx, tx.connection() as conn:
                        await persist_model_on_store(op_store.on_connection(conn))
                        owned_revision = await _read_owned_model_revision(conn, model_id)
                    db_committed = True
                else:
                    await persist_model_on_store(op_store)
                    db_committed = True
                bundle = await _reconcile_model_via_runtime(
                    services,
                    op_store,
                    model_id,
                    strict=True,
                    required_route_id=candidate.route_id,
                )
                published_adapter, published_weight, published_endpoint_id = (
                    _require_published_entry_for_route(
                        bundle,
                        candidate.route_id,
                    )
                )
                transition_committed = True
            except BaseException:
                if not transition_committed:
                    if use_tx:
                        if db_committed and owned_revision is not None:
                            assert config_store is not None
                            with contextlib.suppress(Exception):
                                async with (
                                    config_store.transaction() as tx,
                                    tx.connection() as conn,
                                ):
                                    if (
                                        await _read_owned_model_revision(conn, model_id, lock=True)
                                        == owned_revision
                                    ):
                                        tx_store = op_store.on_connection(conn)
                                        for setting_key in reversed(persisted_setting_keys):
                                            await tx_store.delete_setting(setting_key)
                                        if persisted_candidate:
                                            await tx_store.delete_provider_route_candidate(
                                                model_id,
                                                candidate.route_id,
                                            )
                    else:
                        for setting_key in reversed(persisted_setting_keys):
                            with contextlib.suppress(Exception):
                                await op_store.delete_setting(setting_key)
                        if persisted_candidate:
                            with contextlib.suppress(Exception):
                                await op_store.delete_provider_route_candidate(
                                    model_id,
                                    candidate.route_id,
                                )
                    if db_committed or not use_tx:
                        await _reconcile_after_rollback_locked(services, op_store, model_id)
                raise
            await audit_model_create()

        await _finish_router_transition_on_cancellation(persist_and_reconcile_new_model())

    return await _route_row(
        services,
        op_store,
        model_id=model_id,
        strategy=_strategy_for_model(services, model_id),
        route_id=candidate.route_id,
        adapter=published_adapter,
        yaml_weight=published_weight,
        endpoint_id=published_endpoint_id,
        override_row=None,
    )


@router.post(
    "/routing/provider-route-model-verifications",
    response_model=VerifyProviderRouteResponse,
)
async def verify_provider_route_model(
    payload: CreateProviderRouteModelRequest,
    _admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services: AppServices = Depends(get_services),
    op_store=Depends(get_operational_store),
) -> VerifyProviderRouteResponse:
    """Verify a new runtime model route without registering or persisting it.

    Audited, and only where the provider's keys already go (:func:`_verify_dry_run`).
    """
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")
    if payload.strategy != "fixed" and services.model_router_registry is None:
        raise HTTPException(status_code=500, detail="Model router registry not configured")

    candidate = await _prepare_model_candidate_from_payload(
        services,
        op_store,
        payload=payload,
    )
    await _verify_dry_run(
        op_store,
        actor,
        model_id=payload.model_id,
        route_id=candidate.route_id,
        prepared=candidate,
    )
    return VerifyProviderRouteResponse(ok=True)


@router.post("/routing/provider-route-candidates/{model_id:path}", response_model=ProviderRouteItem)
async def create_provider_route_candidate(
    request: Request,
    model_id: str,
    payload: CreateProviderRouteRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ProviderRouteItem:
    """Add a DB-backed runtime provider route candidate for one model.

    The route is checked against the upstream first (:func:`_verify_for_save`).
    """
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")

    candidate = await _prepare_candidate_from_payload(
        services,
        op_store,
        model_id=model_id,
        payload=payload,
    )
    await _verify_for_save(
        request,
        op_store,
        actor,
        model_id=candidate.adapter.config.id,
        route_id=candidate.route_id,
        prepared=candidate,
        password=payload.password,
    )
    canonical_model_id = _raw_route_entries(candidate.route)[0][0].config.id
    async with model_router_transition_lock(services, canonical_model_id):
        current_route = _validate_canonical_route(services, canonical_model_id)
        if current_route is not candidate.route:
            raise HTTPException(status_code=409, detail="model routes changed during verification")
        _validate_route_for_strategy(
            candidate.adapter,
            _strategy_for_model(services, canonical_model_id),
            nimbus_routewise=_nimbus_uses_routewise(services, canonical_model_id),
        )
        _ensure_route_id_available(
            _identity_entries(current_route),
            candidate.route_id,
            candidate.endpoint_id,
        )
        persisted_candidate = _rows_by_route_id(
            await op_store.list_provider_route_candidates_for_model(canonical_model_id)
        ).get(candidate.route_id)
        if persisted_candidate is not None:
            raise HTTPException(
                status_code=409,
                detail=f"Persisted provider route candidate already exists: {candidate.route_id}",
            )

        async def persist_and_install() -> None:
            persistence_attempted = False
            try:
                await _clear_capability_override_for_route(
                    services,
                    op_store,
                    model_id=canonical_model_id,
                    route_id=candidate.route_id,
                )
            except Exception as exc:
                # Nothing is stored or installed yet. Added past the row, the
                # route would serve with its values instead of the ones it
                # declares, from the next sync or restart on.
                raise HTTPException(
                    status_code=503,
                    detail=(
                        "could not clear any capability override left under route id "
                        f"{candidate.route_id!r}; the route was not added"
                    ),
                ) from exc
            config_store = app_config.attached_store()
            use_tx = _can_use_tx_compensation(config_store, op_store)
            owned_revision: tuple[str, int | None] | None = None
            db_committed = False
            try:
                persistence_attempted = True
                if use_tx:
                    assert config_store is not None
                    async with config_store.transaction() as tx, tx.connection() as conn:
                        await op_store.on_connection(conn).upsert_provider_route_candidate(
                            canonical_model_id,
                            candidate.route_id,
                            candidate.route_type,
                            candidate.upstream_provider,
                            candidate.openrouter_sort,
                            candidate.base_url,
                            candidate.api_key_id,
                            candidate.provider_model_id,
                            candidate.quota_limit,
                            candidate.concurrency_limit,
                            candidate.weight,
                            (
                                candidate.adapter.config.pricing
                                if _is_runtime_created_route(candidate.route)
                                else None
                            ),
                            _declared_capabilities(candidate.adapter),
                            admin_id,
                            deployment_type=candidate.adapter.config.deployment_type,
                            deployment_type_inferred=candidate.adapter.config.deployment_type_inferred,
                        )
                        owned_revision = await _read_owned_model_revision(conn, canonical_model_id)
                    db_committed = True
                else:
                    await op_store.upsert_provider_route_candidate(
                        canonical_model_id,
                        candidate.route_id,
                        candidate.route_type,
                        candidate.upstream_provider,
                        candidate.openrouter_sort,
                        candidate.base_url,
                        candidate.api_key_id,
                        candidate.provider_model_id,
                        candidate.quota_limit,
                        candidate.concurrency_limit,
                        candidate.weight,
                        (
                            candidate.adapter.config.pricing
                            if _is_runtime_created_route(candidate.route)
                            else None
                        ),
                        _declared_capabilities(candidate.adapter),
                        admin_id,
                        deployment_type=candidate.adapter.config.deployment_type,
                        deployment_type_inferred=candidate.adapter.config.deployment_type_inferred,
                    )
                    db_committed = True
                bundle = await _reconcile_model_via_runtime(
                    services,
                    op_store,
                    canonical_model_id,
                    required_route_id=candidate.route_id,
                )
                (
                    candidate.adapter,
                    candidate.weight,
                    candidate.endpoint_id,
                ) = _require_published_entry_for_route(
                    bundle,
                    candidate.route_id,
                )
            except nimbus_routes.NimbusRouteConflict as exc:
                raise HTTPException(409, str(exc)) from exc
            except BaseException:
                if persistence_attempted and (db_committed or not use_tx):
                    try:
                        if use_tx:
                            if owned_revision is not None:
                                assert config_store is not None
                                async with (
                                    config_store.transaction() as tx,
                                    tx.connection() as conn,
                                ):
                                    if (
                                        await _read_owned_model_revision(
                                            conn, canonical_model_id, lock=True
                                        )
                                        == owned_revision
                                    ):
                                        await op_store.on_connection(
                                            conn
                                        ).delete_provider_route_candidate(
                                            canonical_model_id,
                                            candidate.route_id,
                                        )
                        else:
                            await op_store.delete_provider_route_candidate(
                                canonical_model_id,
                                candidate.route_id,
                            )
                    except Exception:
                        logger.error(
                            "Failed to roll back persisted provider route candidate "
                            "model=%s route_id=%s",
                            canonical_model_id,
                            candidate.route_id,
                            exc_info=True,
                        )
                    await _reconcile_after_rollback_locked(services, op_store, canonical_model_id)
                raise

            await log_admin_action(
                op_store,
                action="routing.provider_routes.candidate.create",
                actor=actor,
                target=AuditTarget.model(canonical_model_id),
                details={
                    "model_id": canonical_model_id,
                    "route_id": candidate.route_id,
                    "route_type": candidate.route_type,
                    "upstream_provider": candidate.upstream_provider,
                    "openrouter_sort": candidate.openrouter_sort,
                    "endpoint_id": candidate.endpoint_id,
                    "api_key_id": candidate.api_key_id,
                    "quota_limit": candidate.quota_limit,
                    "concurrency_limit": candidate.concurrency_limit,
                    "weight": candidate.weight,
                    "deployment_type": candidate.adapter.config.deployment_type,
                    "capabilities": _declared_capabilities(candidate.adapter),
                },
            )

        await _finish_router_transition_on_cancellation(persist_and_install())

    model_id = canonical_model_id

    return await _route_row(
        services,
        op_store,
        model_id=model_id,
        strategy=_strategy_for_model(services, model_id),
        route_id=candidate.route_id,
        adapter=candidate.adapter,
        yaml_weight=candidate.weight,
        endpoint_id=candidate.endpoint_id,
        override_row=None,
    )


@router.post(
    "/routing/provider-route-candidate-verifications/{model_id:path}",
    response_model=VerifyProviderRouteResponse,
)
async def verify_provider_route_candidate(
    model_id: str,
    payload: CreateProviderRouteRequest,
    _admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> VerifyProviderRouteResponse:
    """Verify a runtime provider route candidate without persisting it.

    Audited, and only where the provider's keys already go (:func:`_verify_dry_run`).
    """
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")

    candidate = await _prepare_candidate_from_payload(
        services,
        op_store,
        model_id=model_id,
        payload=payload,
    )
    await _verify_dry_run(
        op_store,
        actor,
        model_id=candidate.adapter.config.id,
        route_id=candidate.route_id,
        prepared=candidate,
    )
    return VerifyProviderRouteResponse(ok=True)


_CANDIDATE_TARGET_FIELDS = frozenset(
    {
        "upstream_provider",
        "openrouter_provider",
        "openrouter_sort",
        "base_url",
        "api_key_id",
        "provider_model_id",
    }
)


def _candidate_target_from_request(
    *,
    upstream_provider: str,
    openrouter_provider: str | None,
    openrouter_sort: str | None,
    base_url: str,
    api_key_id: str | None,
    provider_model_id: str,
) -> RouteCandidateTarget:
    cleaned_provider_model_id = provider_model_id.strip()
    if not cleaned_provider_model_id:
        raise HTTPException(status_code=422, detail="provider_model_id must not be blank")
    return RouteCandidateTarget(
        upstream_provider=_target_provider_from_request(upstream_provider, openrouter_provider),
        openrouter_sort=_openrouter_sort_from_request(upstream_provider, openrouter_sort),
        base_url=base_url,
        api_key_id=api_key_id,
        provider_model_id=cleaned_provider_model_id,
    )


def _candidate_edit_from_patch(payload: UpdateProviderRouteCandidateRequest) -> RouteCandidateEdit:
    """Read a candidate PATCH: a limit-only body keeps the route's target."""
    target = None
    if _CANDIDATE_TARGET_FIELDS & payload.model_fields_set:
        if payload.upstream_provider is None:
            raise HTTPException(
                status_code=422,
                detail="upstream_provider is required to change a route's target",
            )
        if payload.base_url is None or payload.provider_model_id is None:
            raise HTTPException(
                status_code=422,
                detail="base_url and provider_model_id are required with upstream_provider",
            )
        target = _candidate_target_from_request(
            upstream_provider=payload.upstream_provider,
            openrouter_provider=payload.openrouter_provider,
            openrouter_sort=payload.openrouter_sort,
            base_url=payload.base_url,
            api_key_id=payload.api_key_id,
            provider_model_id=payload.provider_model_id,
        )
    return RouteCandidateEdit(
        target=target,
        deployment_type=payload.deployment_type,
        quota_limit=payload.quota_limit,
        concurrency_limit=payload.concurrency_limit,
    )


def _candidate_edit_from_update(payload: UpdateProviderRouteRequest, adapter) -> RouteCandidateEdit:
    """Read a route-edit body (the edit form's Verify) for a runtime route."""
    raw_upstream_provider = payload.upstream_provider or payload.provider
    if not raw_upstream_provider:
        raise HTTPException(status_code=422, detail="upstream_provider must not be blank")
    return RouteCandidateEdit(
        target=_candidate_target_from_request(
            upstream_provider=raw_upstream_provider,
            openrouter_provider=payload.openrouter_provider,
            openrouter_sort=payload.openrouter_sort,
            base_url=payload.base_url,
            api_key_id=payload.api_key_id,
            provider_model_id=(
                payload.provider_model_id
                if payload.provider_model_id is not None
                else _candidate_target(adapter).provider_model_id
            ),
        ),
        deployment_type=payload.deployment_type,
        quota_limit=payload.quota_limit,
        concurrency_limit=payload.concurrency_limit,
    )


def _runtime_route_adapter(route, route_id: str) -> Any | None:
    entries = _raw_route_entries(route)
    adapter = entries[_route_index_for_id(entries, route_id)][0]
    return adapter if _is_runtime_candidate(adapter) else None


@router.patch(
    "/routing/provider-route-candidates/{model_route_path:path}",
    response_model=ProviderRouteItem,
)
async def update_provider_route_candidate(
    request: Request,
    model_route_path: str,
    payload: UpdateProviderRouteCandidateRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ProviderRouteItem:
    """Edit a DB-backed runtime provider route candidate in place.

    The route keeps its route id, type and weight. A change to where requests
    go is checked against the upstream before anything is saved
    (:func:`_verify_for_save`); the row is
    updated in place (compare-and-swap on ``updated_at``) and the live route
    swapped under the model's transition lock, and a failed swap restores the
    row, so the database and the serving route never disagree. A limit-only
    edit changes the live route's limit in place and rebuilds nothing. A
    capability change in the body is saved with the edit and restored with it.
    """
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")

    model_id, route_id, route = _split_model_route_path(services, model_route_path)
    edit = await _prepare_route_candidate_edit(
        services,
        op_store,
        model_id=model_id,
        route_id=route_id,
        route=route,
        edit=_candidate_edit_from_patch(payload),
    )
    if edit.target_changed:
        await _verify_for_save(
            request,
            op_store,
            actor,
            model_id=model_id,
            route_id=route_id,
            prepared=edit.candidate,
            password=payload.password,
        )
    candidate = edit.candidate

    async with model_router_transition_lock(services, model_id):
        current_route = _validate_canonical_route(services, model_id)
        current_entries = _raw_route_entries(current_route)
        current_adapter = current_entries[_route_index_for_id(current_entries, route_id)][0]
        # A limit-only edit saved meanwhile keeps the adapter but changes its
        # limits, and the row it rewrites would then pass the check below.
        if edit.is_stale(current_route, current_adapter):
            raise HTTPException(
                status_code=409, detail="provider route changed during verification"
            )
        if not edit.in_place:
            # Checked when the edit was built; another route may have taken
            # the endpoint while it was verified.
            _ensure_route_id_available(
                _identity_entries(current_route),
                candidate.route_id,
                candidate.endpoint_id,
                replacing_route_id=route_id,
            )
        _validate_route_for_strategy(
            candidate.adapter,
            _strategy_for_model(services, model_id),
            nimbus_routewise=_nimbus_uses_routewise(services, model_id),
        )
        snapshot = _rows_by_route_id(
            await op_store.list_provider_route_candidates_for_model(model_id)
        ).get(route_id)
        if snapshot is None:
            raise HTTPException(
                status_code=409,
                detail=f"Persisted provider route candidate not found: {route_id}",
            )
        if not _candidate_row_describes(snapshot, edit.old_adapter, edit.old_endpoint_id):
            raise HTTPException(
                status_code=409,
                detail=(
                    "The saved route no longer matches the one this gateway is serving; "
                    "it was changed from another gateway process. Restart this process "
                    "or edit the route there."
                ),
            )
        pricing = candidate.adapter.config.pricing if _is_runtime_created_route(route) else None
        capability_write = _route_capability_write(
            payload,
            model_id=model_id,
            route_id=route_id,
            route=current_route,
            adapter=current_adapter,
            serving_adapter=candidate.adapter,
        )

        async def persist_and_install() -> None:
            config_store = app_config.attached_store()
            use_tx = _can_use_tx_compensation(config_store, op_store)
            owned_revision: tuple[str, int | None] | None = None
            updated_at = None
            if use_tx:
                assert config_store is not None
                try:
                    async with config_store.transaction() as tx, tx.connection() as conn:
                        tx_store = op_store.on_connection(conn)
                        updated_at = await tx_store.update_provider_route_candidate(
                            model_id,
                            route_id,
                            expected_updated_at=snapshot["updated_at"],
                            provider=candidate.upstream_provider,
                            openrouter_sort=candidate.openrouter_sort,
                            base_url=candidate.base_url,
                            api_key_id=candidate.api_key_id,
                            provider_model_id=candidate.provider_model_id,
                            quota_limit=candidate.quota_limit,
                            concurrency_limit=candidate.concurrency_limit,
                            pricing=pricing,
                            deployment_type=candidate.adapter.config.deployment_type,
                            deployment_type_inferred=candidate.adapter.config.deployment_type_inferred,
                            endpoint_id=edit.stored_endpoint_id,
                            previous_endpoint_id=edit.old_endpoint_id,
                            updated_by=admin_id,
                        )
                        if updated_at is None:
                            raise HTTPException(
                                status_code=409,
                                detail="provider route candidate changed concurrently; reload and retry",
                            )
                        if capability_write is not None:
                            await capability_write.persist_on_store(tx_store, admin_id)
                        owned_revision = await _read_owned_model_revision(conn, model_id)
                except nimbus_routes.NimbusRouteConflict as exc:
                    raise HTTPException(409, str(exc)) from exc
            else:
                try:
                    updated_at = await op_store.update_provider_route_candidate(
                        model_id,
                        route_id,
                        expected_updated_at=snapshot["updated_at"],
                        provider=candidate.upstream_provider,
                        openrouter_sort=candidate.openrouter_sort,
                        base_url=candidate.base_url,
                        api_key_id=candidate.api_key_id,
                        provider_model_id=candidate.provider_model_id,
                        quota_limit=candidate.quota_limit,
                        concurrency_limit=candidate.concurrency_limit,
                        pricing=pricing,
                        deployment_type=candidate.adapter.config.deployment_type,
                        deployment_type_inferred=candidate.adapter.config.deployment_type_inferred,
                        endpoint_id=edit.stored_endpoint_id,
                        previous_endpoint_id=edit.old_endpoint_id,
                        updated_by=admin_id,
                    )
                except nimbus_routes.NimbusRouteConflict as exc:
                    raise HTTPException(409, str(exc)) from exc
                if updated_at is None:
                    raise HTTPException(
                        status_code=409,
                        detail="provider route candidate changed concurrently; reload and retry",
                    )
            try:
                if not use_tx and capability_write is not None:
                    await capability_write.persist(op_store, admin_id)
                bundle = await _reconcile_model_via_runtime(
                    services,
                    op_store,
                    model_id,
                    required_route_id=route_id,
                )
                (
                    candidate.adapter,
                    edit.old_weight,
                    candidate.endpoint_id,
                ) = _require_published_entry_for_route(
                    bundle,
                    route_id,
                )
                if capability_write is not None:
                    _require_served_effort_map(candidate.adapter, capability_write.capabilities)
            except BaseException:
                rollback_deployment_type, rollback_deployment_inferred = (
                    resolve_deployment_classification(
                        snapshot.get("deployment_type"),
                        str(snapshot["base_url"]),
                        inferred=bool(snapshot.get("deployment_type_inferred", False)),
                    )
                )
                if use_tx:
                    if owned_revision is not None:
                        assert config_store is not None
                        try:
                            async with (
                                config_store.transaction() as tx,
                                tx.connection() as conn,
                            ):
                                if (
                                    await _read_owned_model_revision(conn, model_id, lock=True)
                                    == owned_revision
                                ):
                                    tx_store = op_store.on_connection(conn)
                                    if capability_write is not None:
                                        await capability_write.restore_on_store(tx_store)
                                    await tx_store.update_provider_route_candidate(
                                        model_id,
                                        route_id,
                                        expected_updated_at=updated_at,
                                        provider=str(snapshot["provider"]),
                                        openrouter_sort=snapshot.get("openrouter_sort"),
                                        base_url=str(snapshot["base_url"]),
                                        api_key_id=snapshot.get("api_key_id"),
                                        provider_model_id=str(snapshot["provider_model_id"]),
                                        quota_limit=snapshot.get("quota_limit"),
                                        concurrency_limit=snapshot.get("concurrency_limit"),
                                        pricing=_jsonb_value(snapshot.get("pricing")),
                                        deployment_type=rollback_deployment_type,
                                        deployment_type_inferred=rollback_deployment_inferred,
                                        endpoint_id=snapshot.get("endpoint_id"),
                                        previous_endpoint_id=candidate.endpoint_id,
                                        updated_by=snapshot.get("updated_by"),
                                    )
                        except Exception:
                            logger.error(
                                "Failed to restore persisted provider route candidate after live "
                                "update failure model=%s route_id=%s",
                                model_id,
                                route_id,
                                exc_info=True,
                            )
                else:
                    if capability_write is not None:
                        await capability_write.undo(op_store)
                    try:
                        await op_store.update_provider_route_candidate(
                            model_id,
                            route_id,
                            expected_updated_at=updated_at,
                            provider=str(snapshot["provider"]),
                            openrouter_sort=snapshot.get("openrouter_sort"),
                            base_url=str(snapshot["base_url"]),
                            api_key_id=snapshot.get("api_key_id"),
                            provider_model_id=str(snapshot["provider_model_id"]),
                            quota_limit=snapshot.get("quota_limit"),
                            concurrency_limit=snapshot.get("concurrency_limit"),
                            pricing=_jsonb_value(snapshot.get("pricing")),
                            deployment_type=rollback_deployment_type,
                            deployment_type_inferred=rollback_deployment_inferred,
                            endpoint_id=snapshot.get("endpoint_id"),
                            previous_endpoint_id=candidate.endpoint_id,
                            updated_by=snapshot.get("updated_by"),
                        )
                    except Exception:
                        logger.error(
                            "Failed to restore persisted provider route candidate after live "
                            "update failure model=%s route_id=%s",
                            model_id,
                            route_id,
                            exc_info=True,
                        )
                await _reconcile_after_rollback_locked(services, op_store, model_id)
                raise

            old_target = _candidate_target(edit.old_adapter)
            await log_admin_action(
                op_store,
                action="routing.provider_routes.candidate.update",
                actor=actor,
                target=AuditTarget.model(model_id),
                details={
                    "model_id": model_id,
                    "route_id": route_id,
                    "route_type": candidate.route_type,
                    "old_upstream_provider": old_target.upstream_provider,
                    "upstream_provider": candidate.upstream_provider,
                    "old_openrouter_sort": old_target.openrouter_sort,
                    "openrouter_sort": candidate.openrouter_sort,
                    "old_base_url": old_target.base_url,
                    "base_url": candidate.base_url,
                    "old_api_key_id": old_target.api_key_id,
                    "api_key_id": candidate.api_key_id,
                    "old_provider_model_id": old_target.provider_model_id,
                    "provider_model_id": candidate.provider_model_id,
                    "old_endpoint_id": edit.old_endpoint_id,
                    "endpoint_id": candidate.endpoint_id,
                    "old_quota_limit": edit.old_quota_limit,
                    "quota_limit": candidate.quota_limit,
                    "old_concurrency_limit": edit.old_concurrency_limit,
                    "concurrency_limit": candidate.concurrency_limit,
                    "old_deployment_type": resolve_deployment_type(
                        edit.old_adapter.config.deployment_type,
                        edit.old_adapter.config.base_url,
                    ),
                    "deployment_type": resolve_deployment_type(
                        candidate.adapter.config.deployment_type,
                        candidate.adapter.config.base_url,
                    ),
                    "verified": edit.target_changed,
                },
            )
            if capability_write is not None:
                await capability_write.log(op_store, actor, candidate.adapter)

        await _finish_router_transition_on_cancellation(persist_and_install())

    return await _route_row(
        services,
        op_store,
        model_id=model_id,
        strategy=_strategy_for_model(services, model_id),
        route_id=route_id,
        adapter=candidate.adapter,
        yaml_weight=edit.old_weight,
        endpoint_id=candidate.endpoint_id,
        override_row=None,
    )


async def _log_capability_change(
    op_store,
    *,
    actor: AuditActor,
    model_id: str,
    route_id: str,
    reset: bool,
    old_capabilities: dict[str, Any],
    capabilities: dict[str, Any],
) -> None:
    await log_admin_action(
        op_store,
        action=(
            "routing.provider_routes.capabilities.reset"
            if reset
            else "routing.provider_routes.capabilities.update"
        ),
        actor=actor,
        target=AuditTarget.model(model_id),
        details={
            "model_id": model_id,
            "route_id": route_id,
            "old_capabilities": old_capabilities,
            "capabilities": capabilities,
        },
    )


@dataclass
class RouteCapabilityWrite:
    """One route's capability change, saved by the request that edits its target.

    Used under the model's transition lock, around the target's own save:
    ``persist`` stores the row, ``publish`` serves the values (before the
    target is installed, so a rebuilt adapter is built with them), and
    ``undo`` puts the row and the served values back when anything in the
    edit fails. The target and the capabilities are then saved together or
    not at all. As with the target's own restore, this is compensation, not
    one database transaction: an ``undo`` that cannot reach the database is
    logged and the original error is raised.
    """

    model_id: str
    route_id: str
    route: Any
    # None clears the override, so the route follows its baseline again.
    capabilities: dict[str, Any] | None
    old_capabilities: dict[str, Any]
    stored_snapshot: dict[str, Any] | None = None
    snapshot_taken: bool = False
    served_snapshot: dict[str, dict[str, Any]] | None = None
    published: bool = False

    @property
    def reset(self) -> bool:
        """Whether this change clears the override rather than setting one."""
        return self.capabilities is None

    def _entries(self) -> list[tuple[object, float, str]]:
        return _raw_route_entries(self.route) + _removed_baseline_entries(self.route)

    async def persist_on_store(self, store, admin_id: str) -> None:
        """Store the change on *store* (connection-bound or pool-backed), keeping the replaced row."""
        rows = await store.list_route_capability_overrides_for_model(self.model_id)
        self.stored_snapshot = next(
            (row for row in rows if str(row["route_id"]) == self.route_id), None
        )
        self.snapshot_taken = True
        if self.capabilities is None:
            await store.delete_route_capability_override(self.model_id, self.route_id)
        else:
            await store.upsert_route_capability_override(
                self.model_id, self.route_id, self.capabilities, admin_id
            )

    async def persist(self, op_store, admin_id: str) -> None:
        """Store the change, keeping the row it replaces for ``undo``."""
        await self.persist_on_store(op_store, admin_id)

    async def restore_on_store(self, store) -> None:
        """Restore the snapshotted capability row on *store*."""
        if not self.snapshot_taken:
            return
        if self.stored_snapshot is None:
            await store.delete_route_capability_override(self.model_id, self.route_id)
        else:
            raw = self.stored_snapshot["capabilities"]
            await store.upsert_route_capability_override(
                self.model_id,
                self.route_id,
                json.loads(raw) if isinstance(raw, str) else raw,
                self.stored_snapshot.get("updated_by"),
            )

    async def undo(
        self,
        op_store,
        *,
        config_store: Any | None = None,
        owned_revision: tuple[str, int | None] | None = None,
    ) -> None:
        """Restore stored capabilities when *owned_revision* still owns the model."""
        if not self.snapshot_taken:
            return
        try:
            if _can_use_tx_compensation(config_store, op_store):
                if owned_revision is None:
                    return
                assert config_store is not None
                async with config_store.transaction() as tx, tx.connection() as conn:
                    if (
                        await _read_owned_model_revision(conn, self.model_id, lock=True)
                        == owned_revision
                    ):
                        await self.restore_on_store(op_store.on_connection(conn))
            else:
                await self.restore_on_store(op_store)
        except Exception:
            logger.error(
                "Failed to restore route capability override after edit failure "
                "model=%s route_id=%s",
                self.model_id,
                self.route_id,
                exc_info=True,
            )

    async def log(self, op_store, actor: AuditActor, adapter) -> None:
        """Audit the change as the capabilities endpoint does."""
        await _log_capability_change(
            op_store,
            actor=actor,
            model_id=self.model_id,
            route_id=self.route_id,
            reset=self.reset,
            old_capabilities=self.old_capabilities,
            capabilities=_config_capabilities(adapter.config),
        )


def _route_capability_write(
    payload: RouteCapabilityEdit,
    *,
    model_id: str,
    route_id: str,
    route,
    adapter,
    serving_adapter,
) -> RouteCapabilityWrite | None:
    """Read an edit body's capability change for the live route, or None if it has none.

    ``serving_adapter`` is the adapter the edit installs (``adapter`` itself
    when the target is unchanged); an effort map must be one it can send.
    """
    if not payload.reset_capabilities and payload.capabilities is None:
        return None
    # Its override is kept, and applies again when the route is restored.
    _refuse_removed_route(route, route_id)
    capabilities = (
        None
        if payload.capabilities is None
        else _with_kept_effort_map(
            route,
            route_id,
            payload.capabilities.model_dump(exclude_none=True),
            sent=EFFORT_MAP_FIELD in payload.capabilities.model_fields_set,
        )
    )
    _refuse_unmappable_effort(serving_adapter, capabilities)
    return RouteCapabilityWrite(
        model_id=model_id,
        route_id=route_id,
        route=route,
        capabilities=capabilities,
        old_capabilities=_config_capabilities(adapter.config),
    )


async def _change_route_capabilities(
    services,
    op_store,
    *,
    model_route_path: str,
    capabilities: dict[str, Any] | None,
    admin_id: str,
    actor: AuditActor,
    effort_map_sent: bool = True,
) -> ProviderRouteItem:
    """Store or clear one route's capability override and serve the route with it."""
    model_id, route_id, _route = _split_model_route_path(services, model_route_path)
    async with model_router_transition_lock(services, model_id):
        model_id, route_id, route = _split_model_route_path(services, model_route_path)
        capabilities = _with_kept_effort_map(route, route_id, capabilities, sent=effort_map_sent)
        # Its override is kept, and applies again when the route is restored.
        _refuse_removed_route(route, route_id)
        entries = _raw_route_entries(route)
        adapter, raw_weight, endpoint_id = entries[_route_index_for_id(entries, route_id)]
        _refuse_unmappable_effort(adapter, capabilities)
        if (
            _strategy_for_model(services, model_id) == "nimbus"
            and getattr(adapter.config, "admission", None) == "nimbus"
            and capabilities is not None
        ):
            modalities = set(capabilities.get("input_modalities") or ["text"])
            if modalities - {"text"}:
                raise HTTPException(
                    status_code=422,
                    detail="Nimbus admission routes only support text input",
                )
        old_capabilities = _config_capabilities(adapter.config)

        async def persist_and_apply() -> None:
            nonlocal adapter, raw_weight, endpoint_id
            config_store = app_config.attached_store()
            use_tx = _can_use_tx_compensation(config_store, op_store)
            cap_write = RouteCapabilityWrite(
                model_id=model_id,
                route_id=route_id,
                route=route,
                capabilities=capabilities,
                old_capabilities=old_capabilities,
            )
            owned_revision: tuple[str, int | None] | None = None
            if use_tx:
                assert config_store is not None
                async with config_store.transaction() as tx, tx.connection() as conn:
                    await cap_write.persist_on_store(op_store.on_connection(conn), admin_id)
                    owned_revision = await _read_owned_model_revision(conn, model_id)
            else:
                await cap_write.persist(op_store, admin_id)
            try:
                bundle = await _reconcile_model_via_runtime(
                    services,
                    op_store,
                    model_id,
                    required_route_id=route_id,
                )
                adapter, raw_weight, endpoint_id = _require_published_entry_for_route(
                    bundle,
                    route_id,
                )
                _require_served_effort_map(adapter, capabilities)
            except BaseException:
                await cap_write.undo(
                    op_store,
                    config_store=config_store if use_tx else None,
                    owned_revision=owned_revision,
                )
                await _reconcile_after_rollback_locked(services, op_store, model_id)
                raise
            await _log_capability_change(
                op_store,
                actor=actor,
                model_id=model_id,
                route_id=route_id,
                reset=capabilities is None,
                old_capabilities=old_capabilities,
                capabilities=_config_capabilities(adapter.config),
            )

        await _finish_router_transition_on_cancellation(persist_and_apply())
        overrides = _rows_by_route_id(
            await op_store.list_provider_route_configs_for_model(model_id)
        )

    return await _route_row(
        services,
        op_store,
        model_id=model_id,
        strategy=_strategy_for_model(services, model_id),
        route_id=route_id,
        adapter=adapter,
        yaml_weight=float(raw_weight),
        endpoint_id=endpoint_id,
        override_row=overrides.get(route_id),
    )


@router.put(
    "/routing/provider-route-capabilities/{model_route_path:path}",
    response_model=ProviderRouteItem,
)
async def update_provider_route_capabilities(
    model_route_path: str,
    payload: RuntimeModelCapabilities,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ProviderRouteItem:
    """Set one route's context window, output cap, input modalities and tool support.

    Applies to models.yaml routes and runtime routes alike, takes effect on the
    next request, and survives restarts. The route's own values stay as the
    baseline that resetting returns to.
    """
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")
    return await _change_route_capabilities(
        services,
        op_store,
        model_route_path=model_route_path,
        capabilities=payload.model_dump(exclude_none=True),
        admin_id=admin_id,
        actor=actor,
        effort_map_sent=EFFORT_MAP_FIELD in payload.model_fields_set,
    )


@router.delete(
    "/routing/provider-route-capabilities/{model_route_path:path}",
    response_model=ProviderRouteItem,
)
async def reset_provider_route_capabilities(
    model_route_path: str,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ProviderRouteItem:
    """Clear one route's capability override, returning it to its baseline values."""
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")
    return await _change_route_capabilities(
        services,
        op_store,
        model_route_path=model_route_path,
        capabilities=None,
        admin_id=admin_id,
        actor=actor,
    )


@router.put("/routing/provider-routes/{model_route_path:path}", response_model=ProviderRouteItem)
async def update_provider_route(
    request: Request,
    model_route_path: str,
    payload: UpdateProviderRouteRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ProviderRouteItem:
    """Update the provider/base URL/key target for one route candidate.

    The new target is checked against the upstream first
    (:func:`_verify_for_save`). A body with ``capabilities`` or
    ``reset_capabilities`` saves that change in the same request: a failure in
    either restores both.
    """
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")

    context = await _prepare_update_context_from_payload(
        services,
        op_store,
        model_route_path=model_route_path,
        payload=payload,
    )
    model_id = context.model_id
    route_id = context.route_id
    update = context.update
    await _verify_for_save(
        request,
        op_store,
        actor,
        model_id=model_id,
        route_id=route_id,
        prepared=update,
        password=payload.password,
    )
    async with model_router_transition_lock(services, model_id):
        current_route = _validate_canonical_route(services, model_id)
        current_entries = _raw_route_entries(current_route)
        current_adapter = current_entries[_route_index_for_id(current_entries, route_id)][0]
        if current_adapter is not context.old_adapter:
            raise HTTPException(
                status_code=409, detail="provider route changed during verification"
            )
        if update.endpoint_id != context.old_endpoint_id:
            # Checked when the edit was prepared; a route added, edited or
            # restored while it was verified may hold the endpoint now.
            _ensure_route_id_available(
                _identity_entries(current_route),
                route_id,
                update.endpoint_id,
                replacing_route_id=route_id,
            )
        _validate_route_for_strategy(
            update.adapter,
            _strategy_for_model(services, model_id),
            nimbus_routewise=_nimbus_uses_routewise(services, model_id),
        )
        override_snapshot = _rows_by_route_id(
            await op_store.list_provider_route_configs_for_model(model_id)
        ).get(route_id)
        # An undeclared edit keeps the row's declaration only while that row is
        # what serves. A row that failed to apply at boot describes another
        # endpoint; carrying its value would replace the live one on restart.
        same_snapshot_endpoint = override_snapshot is not None and _canonical_base_url(
            str(override_snapshot["base_url"])
        ) == _canonical_base_url(str(current_adapter.config.base_url))
        raw_stored_deployment_type = (
            override_snapshot.get("deployment_type") if same_snapshot_endpoint else None
        )
        # Audited, so the administrator-activity alert reports a save that sends
        # the route's requests somewhere new and not one that changes a limit.
        target_changed = _catalog_route_target_changed(
            context, override_snapshot if same_snapshot_endpoint else None
        )
        if raw_stored_deployment_type == "auto":
            stored_deployment_type: str | None = infer_deployment_type(update.base_url)
            stored_deployment_inferred = True
        else:
            stored_deployment_type = raw_stored_deployment_type
            stored_deployment_inferred = (
                bool(override_snapshot.get("deployment_type_inferred", False))
                if same_snapshot_endpoint and stored_deployment_type is not None
                else False
            )
        capability_write = _route_capability_write(
            payload,
            model_id=model_id,
            route_id=route_id,
            route=current_route,
            adapter=current_adapter,
            serving_adapter=update.adapter,
        )
        stored_row = {
            "provider": update.upstream_provider,
            "openrouter_sort": update.openrouter_sort,
            "base_url": update.base_url,
            "api_key_id": update.api_key_id,
            "provider_model_id": update.provider_model_id,
            # On the route's own provider the catalog owns the limit.
            "quota_limit": (
                None if update.upstream_provider == context.route_provider else update.quota_limit
            ),
            "concurrency_limit": update.concurrency_limit,
            "deployment_type": (
                update.deployment_type_declaration
                if update.deployment_type_declaration is not None
                else stored_deployment_type
            ),
            "deployment_type_inferred": (
                bool(update.deployment_type_inferred_declaration)
                if update.deployment_type_declaration is not None
                else stored_deployment_inferred
            ),
        }

        async def persist_and_install() -> None:
            config_store = app_config.attached_store()
            use_tx = _can_use_tx_compensation(config_store, op_store)
            owned_revision: tuple[str, int | None] | None = None
            instance_id = managed_id(update.adapter.config.admission_lease_socket)
            if use_tx:
                assert config_store is not None
                async with config_store.transaction() as tx, tx.connection() as conn:
                    await _write_provider_route_config(
                        op_store,
                        model_id=model_id,
                        route_id=route_id,
                        snapshot={**stored_row, "updated_by": admin_id},
                        instance_id=instance_id,
                        tx=tx,
                        conn=conn,
                    )
                    if capability_write is not None:
                        await capability_write.persist_on_store(
                            op_store.on_connection(conn), admin_id
                        )
                    owned_revision = await _read_owned_model_revision(conn, model_id)
            else:
                owned_revision = await _write_provider_route_config(
                    op_store,
                    model_id=model_id,
                    route_id=route_id,
                    snapshot={**stored_row, "updated_by": admin_id},
                    instance_id=instance_id,
                )
            try:
                if not use_tx and capability_write is not None:
                    await capability_write.persist(op_store, admin_id)
                bundle = await _reconcile_model_via_runtime(
                    services,
                    op_store,
                    model_id,
                    required_route_id=route_id,
                )
                (
                    update.adapter,
                    context.old_weight,
                    update.endpoint_id,
                ) = _require_published_entry_for_route(
                    bundle,
                    route_id,
                )
                if capability_write is not None:
                    _require_served_effort_map(update.adapter, capability_write.capabilities)
            except BaseException:
                if use_tx:
                    if owned_revision is not None:
                        assert config_store is not None
                        try:
                            async with (
                                config_store.transaction() as tx,
                                tx.connection() as conn,
                            ):
                                if (
                                    await _read_owned_model_revision(conn, model_id, lock=True)
                                    == owned_revision
                                ):
                                    tx_store = op_store.on_connection(conn)
                                    if capability_write is not None:
                                        await capability_write.restore_on_store(tx_store)
                                    await _save_provider_route_config_on_store(
                                        tx_store,
                                        model_id=model_id,
                                        route_id=route_id,
                                        snapshot=override_snapshot,
                                    )
                        except Exception:
                            logger.error(
                                "Failed to restore provider route override after live update "
                                "failure model=%s route_id=%s",
                                model_id,
                                route_id,
                                exc_info=True,
                            )
                else:
                    if capability_write is not None:
                        await capability_write.undo(op_store)
                    try:
                        await _write_provider_route_config(
                            op_store,
                            model_id=model_id,
                            route_id=route_id,
                            snapshot=override_snapshot,
                        )
                    except Exception:
                        logger.error(
                            "Failed to restore provider route override after live update "
                            "failure model=%s route_id=%s",
                            model_id,
                            route_id,
                            exc_info=True,
                        )
                await _reconcile_after_rollback_locked(services, op_store, model_id)
                raise

            await log_admin_action(
                op_store,
                action="routing.provider_routes.update",
                actor=actor,
                target=AuditTarget.model(model_id),
                details={
                    "model_id": model_id,
                    "route_id": route_id,
                    "route_provider": context.route_provider,
                    "old_upstream_provider": context.old_upstream_provider,
                    "old_endpoint_id": context.old_endpoint_id,
                    "new_upstream_provider": update.upstream_provider,
                    "openrouter_sort": update.openrouter_sort,
                    "new_endpoint_id": update.endpoint_id,
                    "api_key_id": update.api_key_id,
                    "target_changed": target_changed,
                    "quota_limit": update.quota_limit,
                    "concurrency_limit": update.concurrency_limit,
                    "old_deployment_type": resolve_deployment_type(
                        context.old_adapter.config.deployment_type,
                        context.old_adapter.config.base_url,
                    ),
                    "deployment_type": resolve_deployment_type(
                        update.adapter.config.deployment_type,
                        update.adapter.config.base_url,
                    ),
                },
            )
            if capability_write is not None:
                await capability_write.log(op_store, actor, update.adapter)

        await _finish_router_transition_on_cancellation(persist_and_install())

    override_rows = await op_store.list_provider_route_configs_for_model(model_id)
    return await _route_row(
        services,
        op_store,
        model_id=model_id,
        strategy=_strategy_for_model(services, model_id),
        route_id=route_id,
        adapter=update.adapter,
        yaml_weight=context.old_weight,
        endpoint_id=update.endpoint_id,
        override_row=_rows_by_route_id(override_rows).get(route_id),
    )


@router.post(
    "/routing/provider-route-verifications/{model_route_path:path}",
    response_model=VerifyProviderRouteResponse,
)
async def verify_provider_route_update(
    model_route_path: str,
    payload: UpdateProviderRouteRequest,
    _admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> VerifyProviderRouteResponse:
    """Verify a provider route edit without persisting or installing it.

    Serves the edit form for both route kinds: a runtime-added route is
    prepared exactly as its candidate PATCH would build it. Audited, and only
    where the provider's keys already go (:func:`_verify_dry_run`).
    """
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")

    model_id, route_id, route = _split_model_route_path(services, model_route_path)
    runtime_adapter = _runtime_route_adapter(route, route_id)
    if runtime_adapter is not None:
        edit = await _prepare_route_candidate_edit(
            services,
            op_store,
            model_id=model_id,
            route_id=route_id,
            route=route,
            edit=_candidate_edit_from_update(payload, runtime_adapter),
        )
        await _verify_dry_run(
            op_store, actor, model_id=model_id, route_id=route_id, prepared=edit.candidate
        )
        return VerifyProviderRouteResponse(ok=True)

    context = await _prepare_update_context_from_payload(
        services,
        op_store,
        model_route_path=model_route_path,
        payload=payload,
    )
    await _verify_dry_run(
        op_store,
        actor,
        model_id=context.model_id,
        route_id=context.route_id,
        prepared=context.update,
    )
    return VerifyProviderRouteResponse(ok=True)


@router.delete("/routing/provider-routes/{model_route_path:path}", response_model=ProviderRouteItem)
async def delete_provider_route_override(
    model_route_path: str,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ProviderRouteItem:
    """Remove a runtime provider route override and restore the YAML route."""
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")

    model_id, route_id, route = _split_model_route_path(services, model_route_path)
    canonical_model_id = _raw_route_entries(route)[0][0].config.id
    async with model_router_transition_lock(services, canonical_model_id):
        model_id, route_id, route = _split_model_route_path(services, model_route_path)
        old_entries = _raw_route_entries(route)
        old_adapter, _old_weight, old_endpoint_id = old_entries[
            _route_index_for_id(old_entries, route_id)
        ]
        if _is_runtime_candidate(old_adapter):
            raise HTTPException(
                status_code=400,
                detail="Runtime-added provider routes must be deleted as candidates",
            )
        baseline_entries = _baseline_route_entries(route)
        baseline_adapter = baseline_entries[_route_index_for_id(baseline_entries, route_id)][0]
        _validate_route_for_strategy(
            baseline_adapter,
            _strategy_for_model(services, model_id),
            nimbus_routewise=_nimbus_uses_routewise(services, canonical_model_id),
        )
        override_snapshot = _rows_by_route_id(
            await op_store.list_provider_route_configs_for_model(model_id)
        ).get(route_id)

        async def persist_and_restore() -> tuple[object, float, str]:
            config_store = app_config.attached_store()
            use_tx = _can_use_tx_compensation(config_store, op_store)
            owned_revision: tuple[str, int | None] | None = None
            db_deleted = False
            try:
                if use_tx:
                    assert config_store is not None
                    async with config_store.transaction() as tx, tx.connection() as conn:
                        deleted = await op_store.on_connection(conn).delete_provider_route_config(
                            model_id, route_id
                        )
                        if not deleted:
                            raise HTTPException(
                                status_code=404,
                                detail="Provider route override not found",
                            )
                        owned_revision = await _read_owned_model_revision(conn, model_id)
                    db_deleted = True
                else:
                    deleted = await op_store.delete_provider_route_config(model_id, route_id)
                    if not deleted:
                        raise HTTPException(
                            status_code=404,
                            detail="Provider route override not found",
                        )
                    db_deleted = True
                bundle = await _reconcile_model_via_runtime(
                    services,
                    op_store,
                    model_id,
                    required_route_id=route_id,
                )
                restored = _require_published_entry_for_route(
                    bundle,
                    route_id,
                )
            except BaseException:
                if db_deleted and override_snapshot is not None:
                    try:
                        if use_tx:
                            if owned_revision is not None:
                                assert config_store is not None
                                async with (
                                    config_store.transaction() as tx,
                                    tx.connection() as conn,
                                ):
                                    if (
                                        await _read_owned_model_revision(conn, model_id, lock=True)
                                        == owned_revision
                                    ):
                                        await _save_provider_route_config_on_store(
                                            op_store.on_connection(conn),
                                            model_id=model_id,
                                            route_id=route_id,
                                            snapshot=override_snapshot,
                                        )
                        else:
                            await _write_provider_route_config(
                                op_store,
                                model_id=model_id,
                                route_id=route_id,
                                snapshot=override_snapshot,
                            )
                    except Exception:
                        logger.error(
                            "Failed to restore deleted provider route override after "
                            "live restore failure model=%s route_id=%s",
                            model_id,
                            route_id,
                            exc_info=True,
                        )
                    await _reconcile_after_rollback_locked(services, op_store, model_id)
                raise

            await log_admin_action(
                op_store,
                action="routing.provider_routes.delete",
                actor=actor,
                target=AuditTarget.model(model_id),
                details={
                    "model_id": model_id,
                    "route_id": route_id,
                    "old_upstream_provider": _upstream_provider(old_adapter),
                    "old_endpoint_id": old_endpoint_id,
                    "restored_upstream_provider": _upstream_provider(restored[0]),
                    "restored_endpoint_id": restored[2],
                    "old_deployment_type": resolve_deployment_type(
                        old_adapter.config.deployment_type,
                        old_adapter.config.base_url,
                    ),
                    "restored_deployment_type": resolve_deployment_type(
                        restored[0].config.deployment_type,
                        restored[0].config.base_url,
                    ),
                },
            )
            return restored

        (
            restored_adapter,
            restored_weight,
            restored_endpoint_id,
        ) = await _finish_router_transition_on_cancellation(persist_and_restore())

    return await _route_row(
        services,
        op_store,
        model_id=model_id,
        strategy=_strategy_for_model(services, model_id),
        route_id=route_id,
        adapter=restored_adapter,
        yaml_weight=restored_weight,
        endpoint_id=restored_endpoint_id,
        override_row=None,
    )


async def _delete_unserved_candidate(
    services, op_store, *, model_id: str, route_id: str, row: Mapping[str, Any], actor: AuditActor
) -> None:
    """Delete a stored runtime route this process does not serve, and what is keyed to it.

    A route that cannot be built (its pinned key or provider is gone) is in no
    live table, yet its row blocks a strategy change and holds its id.
    """
    if _offload_route_id(services, model_id) == route_id:
        raise HTTPException(
            status_code=409,
            detail=(
                f"route {route_id!r} is the model's offload route; clear the offload "
                "route before deleting it"
            ),
        )
    route = services.router.routes[model_id]
    snapshot = await _check_route_delete(services, op_store, model_id, route, route_id)
    endpoint_id = str(row.get("endpoint_id") or route_id)
    async with _fenced_store(op_store, snapshot) as bound:
        deleted = await bound.delete_provider_route_candidate_with_config(model_id, route_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Provider route candidate not found")
    await _forget_deleted_candidate(
        services, op_store, model_id=model_id, route_id=route_id, endpoint_id=endpoint_id
    )
    await log_admin_action(
        op_store,
        action="routing.provider_routes.candidate.delete",
        actor=actor,
        target=AuditTarget.model(model_id),
        details={
            "model_id": model_id,
            "route_id": route_id,
            "upstream_provider": str(row["provider"]),
            "endpoint_id": endpoint_id,
        },
    )


async def _forget_deleted_candidate(
    services, op_store, *, model_id: str, route_id: str, endpoint_id: str
) -> None:
    """Drop the state, batch choice, weight and capabilities of a deleted runtime route."""
    route_states = _route_state_resolver(services)
    if route_states is not None:
        route_states.set_state(model_id, route_id, ENABLED)
    batch_routes = _batch_route_resolver(services)
    if batch_routes is not None:
        batch_routes.clear_route(model_id, route_id)
    await _delete_weight_override_for_route(
        services,
        op_store,
        model_id=model_id,
        endpoint_id=endpoint_id,
    )
    try:
        await _clear_capability_override_for_route(
            services,
            op_store,
            model_id=model_id,
            route_id=route_id,
        )
    except Exception:
        # The route is already out of the table and its
        # candidate row deleted, so the delete stands: failing
        # here would put that row back for a route this process
        # no longer serves. Adding a route under this id clears
        # the override first.
        logger.error(
            "Failed to delete capability override of removed runtime route "
            "model=%s route_id=%s; a row left behind is cleared before a "
            "route is added under this id",
            model_id,
            route_id,
            exc_info=True,
        )


@router.delete(
    "/routing/provider-route-candidates/{model_route_path:path}",
    response_model=ListProviderRoutesResponse,
)
async def delete_provider_route_candidate(
    request: Request,
    model_route_path: str,
    payload: RemoveProviderRouteRequest | None = Body(None),
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ListProviderRoutesResponse:
    """Delete a DB-backed runtime provider route candidate.

    A stored route this process could not build is deleted too, though the
    model's route list leaves it out (:func:`_delete_unserved_candidate`).

    When it is the last live route of a catalog model, the model leaves the
    model catalog with it, which the signed-in administrator confirms first
    (:func:`_remove_config_model_locked`): ``password`` in the optional body.
    """
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")

    model_id, route_id, route = _split_model_route_path(services, model_route_path)
    canonical_model_id = _raw_route_entries(route)[0][0].config.id
    async with model_router_transition_lock(services, canonical_model_id):
        model_id, route_id, route = _split_model_route_path(services, model_route_path)
        current_entries = _raw_route_entries(route)
        if not any(
            _route_id_for_entry(a, endpoint) == route_id for a, _w, endpoint in current_entries
        ):
            row = _rows_by_route_id(
                await op_store.list_provider_route_candidates_for_model(model_id)
            ).get(route_id)
            if row is not None:
                await _finish_router_transition_on_cancellation(
                    _delete_unserved_candidate(
                        services,
                        op_store,
                        model_id=model_id,
                        route_id=route_id,
                        row=row,
                        actor=actor,
                    )
                )
                return await _list_model_routes_response(services, op_store, model_id, route)
        current_adapter = current_entries[_route_index_for_id(current_entries, route_id)][0]
        if not _is_runtime_candidate(current_adapter):
            raise HTTPException(
                status_code=400,
                detail="Only runtime-added provider routes can be deleted",
            )
        # Decide last-route teardown only after acquiring the same lock used by
        # candidate creation and strategy changes, fencing against concurrent
        # edits from other workers before mutating local state.
        snapshot = await _check_route_delete(services, op_store, model_id, route, route_id)
        persisted_candidates_by_id = (
            _rows_by_route_id(await op_store.list_provider_route_candidates_for_model(model_id))
            if _runtime_snapshot.has_async_store_method(
                op_store, "list_provider_route_candidates_for_model"
            )
            else {}
        )
        other_persisted_ids = {rid for rid in persisted_candidates_by_id if rid != route_id}
        deleting_model = len(current_entries) == 1 and (
            _is_config_model(route) or snapshot is not None or not other_persisted_ids
        )
        if deleting_model and _is_config_model(route):
            # The last live route of a catalog model is this runtime route: the
            # catalog entry is what a restart would serve, so it has to go too.
            await _finish_router_transition_on_cancellation(
                _remove_config_model_locked(
                    request,
                    services,
                    op_store,
                    model_id=model_id,
                    route=route,
                    route_id=route_id,
                    admin_id=admin_id,
                    actor=actor,
                    password=payload.password if payload is not None else None,
                )
            )
            return await _gone_model_response(services, op_store, model_id)
        if not deleting_model and _offload_route_id(services, model_id) == route_id:
            # Refused rather than cleared as a side effect: the admin chose this
            # route to take the model's overflow, and deleting it would quietly
            # change where queued requests go.
            raise HTTPException(
                status_code=409,
                detail=(
                    f"route {route_id!r} is the model's offload route; clear the offload "
                    "route before deleting it"
                ),
            )
        target_entry = current_entries[_route_index_for_id(current_entries, route_id)]
        target_endpoint_id = target_entry[2]
        candidate_snapshot = persisted_candidates_by_id.get(route_id)
        override_snapshot = _rows_by_route_id(
            await op_store.list_provider_route_configs_for_model(model_id)
        ).get(route_id)
        state_snapshot = (
            next(
                (
                    dict(r)
                    for r in await op_store.list_all_provider_route_states()
                    if str(r.get("model_id")) == model_id and str(r.get("route_id")) == route_id
                ),
                None,
            )
            if not deleting_model
            and _runtime_snapshot.has_async_store_method(op_store, "list_all_provider_route_states")
            else None
        )
        batch_snapshot = (
            next(
                (
                    dict(r)
                    for r in await op_store.list_all_provider_route_batch_policies()
                    if str(r.get("model_id")) == model_id and str(r.get("route_id")) == route_id
                ),
                None,
            )
            if not deleting_model
            and _runtime_snapshot.has_async_store_method(
                op_store, "list_all_provider_route_batch_policies"
            )
            else None
        )
        weight_snapshot = (
            next(
                (
                    dict(r)
                    for r in await op_store.list_weight_overrides_for_model(model_id)
                    if str(r.get("endpoint_id")) == target_endpoint_id
                ),
                None,
            )
            if not deleting_model
            and _runtime_snapshot.has_async_store_method(
                op_store, "list_weight_overrides_for_model"
            )
            else None
        )
        capability_snapshot = (
            _rows_by_route_id(
                await op_store.list_route_capability_overrides_for_model(model_id)
            ).get(route_id)
            if not deleting_model
            and _runtime_snapshot.has_async_store_method(
                op_store, "list_route_capability_overrides_for_model"
            )
            else None
        )

        async def _restore_deleted_candidate_on_store(store) -> None:
            if candidate_snapshot is None:
                return
            await _restore_provider_route_candidate_snapshot(
                store,
                model_id=model_id,
                route_id=route_id,
                snapshot=candidate_snapshot,
            )
            if override_snapshot is not None:
                await _save_provider_route_config_on_store(
                    store,
                    model_id=model_id,
                    route_id=route_id,
                    snapshot=override_snapshot,
                )
            if state_snapshot is not None and _runtime_snapshot.has_async_store_method(
                store, "set_provider_route_state"
            ):
                await store.set_provider_route_state(
                    model_id,
                    route_id,
                    disabled=bool(state_snapshot["disabled"]),
                    removed=bool(state_snapshot["removed"]),
                    updated_by=state_snapshot.get("updated_by"),
                )
            if batch_snapshot is not None and _runtime_snapshot.has_async_store_method(
                store, "set_provider_route_batch_policy"
            ):
                await store.set_provider_route_batch_policy(
                    model_id,
                    route_id,
                    batch_allowed=bool(batch_snapshot["batch_allowed"]),
                    updated_by=batch_snapshot.get("updated_by"),
                )
            if weight_snapshot is not None and _runtime_snapshot.has_async_store_method(
                store, "upsert_weight_override"
            ):
                await store.upsert_weight_override(
                    model_id,
                    target_endpoint_id,
                    float(weight_snapshot["weight"]),
                    updated_by=weight_snapshot.get("updated_by"),
                )
            if capability_snapshot is not None and _runtime_snapshot.has_async_store_method(
                store, "upsert_route_capability_override"
            ):
                raw_caps = capability_snapshot.get("capabilities")
                await store.upsert_route_capability_override(
                    model_id,
                    route_id,
                    json.loads(raw_caps) if isinstance(raw_caps, str) else raw_caps,
                    capability_snapshot.get("updated_by"),
                )

        async def persist_and_remove() -> tuple[object, float, str]:
            from unittest.mock import NonCallableMock

            from serving.config import revisions

            live_removed = refused = False
            owned_epoch: str | None = None
            owned_model_rev: int | None = None
            tx_body_finished = False
            db_delete_committed = False
            config_store = app_config.attached_store()
            use_tx_delete = (
                not deleting_model
                and config_store is not None
                and hasattr(op_store, "on_connection")
                and not isinstance(
                    getattr(op_store, "delete_provider_route_candidate_with_config", None),
                    NonCallableMock,
                )
            )
            use_tx_model_delete = (
                deleting_model
                and config_store is not None
                and hasattr(op_store, "on_connection")
                and not isinstance(
                    getattr(op_store, "delete_runtime_model_state", None),
                    NonCallableMock,
                )
            )
            try:
                if deleting_model:
                    delete_setting_keys = (
                        _model_required_role_setting_key(model_id),
                        _model_strategy_setting_key(model_id),
                        *model_routewise_setting_keys(model_id),
                        offload_route_setting_key(model_id),
                    )
                    try:
                        if use_tx_model_delete and config_store is not None:
                            async with config_store.transaction() as tx, tx.connection() as conn:
                                if snapshot is not None:
                                    await snapshot.lock_for_write(conn)
                                tx_store = op_store.on_connection(conn)
                                tx_candidates = _rows_by_route_id(
                                    await tx_store.list_provider_route_candidates_for_model(
                                        model_id
                                    )
                                )
                                if any(rid != route_id for rid in tx_candidates):
                                    raise HTTPException(
                                        status_code=409,
                                        detail=(
                                            f"Model {model_id!r} has another persisted route; "
                                            "reload and retry"
                                        ),
                                    )
                                await tx_store.delete_runtime_model_state(
                                    model_id,
                                    delete_setting_keys,
                                )
                        else:
                            async with _fenced_store(op_store, snapshot) as bound:
                                await bound.delete_runtime_model_state(
                                    model_id,
                                    delete_setting_keys,
                                )
                    except nimbus_routes.NimbusRouteConflict as exc:
                        raise HTTPException(409, str(exc)) from exc
                    except HTTPException:
                        # The model changed meanwhile, and nothing was written.
                        raise
                    except BaseException:
                        try:
                            removed = await _teardown_runtime_model_locked(
                                services,
                                op_store,
                                model_id=model_id,
                                route=route,
                                route_id=route_id,
                                persistence_cleared=False,
                            )
                            live_removed = True
                        except BaseException:
                            live_removed = services.router.routes.get(model_id) is not route
                            logger.error(
                                "Failed to finish fail-closed teardown after ambiguous "
                                "runtime model delete model=%s",
                                model_id,
                                exc_info=True,
                            )
                        try:
                            await op_store.delete_provider_route_candidate_with_config(
                                model_id,
                                route_id,
                            )
                        except BaseException:
                            logger.error(
                                "Failed to remove runtime model candidate after ambiguous "
                                "bulk delete model=%s route_id=%s",
                                model_id,
                                route_id,
                                exc_info=True,
                            )
                        raise
                elif use_tx_delete and config_store is not None:
                    nonlocal candidate_snapshot, override_snapshot, state_snapshot
                    nonlocal batch_snapshot, weight_snapshot, capability_snapshot
                    async with config_store.transaction() as tx, tx.connection() as conn:
                        if snapshot is not None:
                            await snapshot.lock_for_write(conn)
                        tx_store = op_store.on_connection(conn)
                        candidate_snapshot = _rows_by_route_id(
                            await tx_store.list_provider_route_candidates_for_model(model_id)
                        ).get(route_id)
                        if candidate_snapshot is None:
                            raise HTTPException(
                                status_code=404,
                                detail="Provider route candidate not found",
                            )
                        override_snapshot = _rows_by_route_id(
                            await tx_store.list_provider_route_configs_for_model(model_id)
                        ).get(route_id)
                        state_snapshot = next(
                            (
                                dict(r)
                                for r in await tx_store.list_all_provider_route_states()
                                if str(r.get("model_id")) == model_id
                                and str(r.get("route_id")) == route_id
                            ),
                            None,
                        )
                        batch_snapshot = next(
                            (
                                dict(r)
                                for r in await tx_store.list_all_provider_route_batch_policies()
                                if str(r.get("model_id")) == model_id
                                and str(r.get("route_id")) == route_id
                            ),
                            None,
                        )
                        weight_snapshot = next(
                            (
                                dict(r)
                                for r in await tx_store.list_weight_overrides_for_model(model_id)
                                if str(r.get("endpoint_id")) == target_endpoint_id
                            ),
                            None,
                        )
                        capability_snapshot = _rows_by_route_id(
                            await tx_store.list_route_capability_overrides_for_model(model_id)
                        ).get(route_id)
                        deleted = await tx_store.delete_provider_route_candidate_with_config(
                            model_id,
                            route_id,
                        )
                        if not deleted:
                            raise HTTPException(
                                status_code=404,
                                detail="Provider route candidate not found",
                            )
                        await tx_store.delete_weight_override(model_id, target_endpoint_id)
                        await tx_store.delete_route_capability_override(model_id, route_id)
                        ver, _ = await revisions.read_version(conn, "routing")
                        if ver is not None:
                            owned_epoch = ver.epoch
                        rev_val = await conn.fetchval(
                            "SELECT revision FROM routing_config_revisions WHERE model_id = $1",
                            model_id,
                        )
                        owned_model_rev = int(rev_val) if rev_val is not None else 0
                        tx_body_finished = True
                    db_delete_committed = True
                else:
                    try:
                        async with _fenced_store(op_store, snapshot) as bound:
                            deleted = await bound.delete_provider_route_candidate_with_config(
                                model_id,
                                route_id,
                            )
                    except HTTPException:
                        refused = True
                        raise
                    if not deleted:
                        raise HTTPException(
                            status_code=404,
                            detail="Provider route candidate not found",
                        )
                    db_delete_committed = True
                if deleting_model:
                    removed = await _teardown_runtime_model_locked(
                        services,
                        op_store,
                        model_id=model_id,
                        route=route,
                        route_id=route_id,
                        persistence_cleared=True,
                    )
                    if not isinstance(
                        getattr(op_store, "delete_runtime_model_state", None),
                        NonCallableMock,
                    ):
                        await services.routing_reconciler.reconcile_after_committed_write(
                            model_id,
                            op_store=op_store,
                            already_locked=True,
                        )
                else:
                    removed = current_entries[_route_index_for_id(current_entries, route_id)]
                    if not use_tx_delete:
                        await _delete_weight_override_for_route(
                            services,
                            op_store,
                            model_id=model_id,
                            endpoint_id=removed[2],
                        )
                        try:
                            await _clear_capability_override_for_route(
                                services,
                                op_store,
                                model_id=model_id,
                                route_id=route_id,
                            )
                        except Exception:
                            logger.error(
                                "Failed to delete capability override of removed runtime route "
                                "model=%s route_id=%s; a row left behind is cleared before a "
                                "route is added under this id",
                                model_id,
                                route_id,
                                exc_info=True,
                            )
                    await _reconcile_model_via_runtime(
                        services,
                        op_store,
                        model_id,
                        strict=False,
                    )
                    route_states = _route_state_resolver(services)
                    if route_states is not None:
                        route_states.set_state(model_id, route_id, ENABLED)
                    batch_routes = _batch_route_resolver(services)
                    if batch_routes is not None:
                        batch_routes.clear_route(model_id, route_id)
                    _clear_weight_override_snapshot(services, model_id, removed[2])
                live_removed = True
            except BaseException:
                live_removed = live_removed or services.router.routes.get(model_id) is not route
                if (
                    not deleting_model
                    and not live_removed
                    and not refused
                    and candidate_snapshot is not None
                ):
                    if not db_delete_committed:
                        if not use_tx_delete or tx_body_finished:
                            await _reconcile_after_rollback_locked(services, op_store, model_id)
                        raise
                    restored_in_db = False
                    try:
                        if use_tx_delete and config_store is not None:
                            if owned_epoch is not None:
                                async with (
                                    config_store.transaction() as tx,
                                    tx.connection() as conn,
                                ):
                                    cur_ver, _ = await revisions.read_version(conn, "routing")
                                    cur_rev_val = await conn.fetchval(
                                        "SELECT revision FROM routing_config_revisions WHERE model_id = $1",
                                        model_id,
                                    )
                                    cur_rev = int(cur_rev_val) if cur_rev_val is not None else 0
                                    if (
                                        cur_ver is not None
                                        and cur_ver.epoch == owned_epoch
                                        and cur_rev == (owned_model_rev or 0)
                                    ):
                                        await _restore_deleted_candidate_on_store(
                                            op_store.on_connection(conn)
                                        )
                                        restored_in_db = True
                        else:
                            await _restore_deleted_candidate_on_store(op_store)
                            restored_in_db = True
                    except Exception:
                        logger.error(
                            "Failed to restore provider route candidate after live "
                            "delete failure model=%s route_id=%s",
                            model_id,
                            route_id,
                            exc_info=True,
                        )
                    if restored_in_db:
                        route_states = _route_state_resolver(services)
                        if route_states is not None and state_snapshot is not None:
                            route_states.set_state(
                                model_id,
                                route_id,
                                RouteState(
                                    disabled=bool(state_snapshot["disabled"]),
                                    removed=bool(state_snapshot["removed"]),
                                ),
                            )
                        batch_routes = _batch_route_resolver(services)
                        if batch_routes is not None and batch_snapshot is not None:
                            set_choice = getattr(batch_routes, "set_choice", None)
                            if callable(set_choice):
                                set_choice(
                                    model_id, route_id, bool(batch_snapshot["batch_allowed"])
                                )
                        weight_overrides = getattr(services, "weight_override_resolver", None)
                        if (
                            weight_overrides is not None
                            and weight_snapshot is not None
                            and hasattr(weight_overrides, "set_override")
                        ):
                            weight_overrides.set_override(
                                model_id,
                                target_endpoint_id,
                                float(weight_snapshot["weight"]),
                            )
                    await _reconcile_after_rollback_locked(services, op_store, model_id)
                raise

            await log_admin_action(
                op_store,
                action=(
                    "routing.provider_routes.model.delete"
                    if deleting_model
                    else "routing.provider_routes.candidate.delete"
                ),
                actor=actor,
                target=AuditTarget.model(model_id),
                details={
                    "model_id": model_id,
                    "route_id": route_id,
                    "upstream_provider": _upstream_provider(removed[0]),
                    "endpoint_id": removed[2],
                },
            )
            return removed

        (
            _deleted_adapter,
            _raw_weight,
            _deleted_endpoint_id,
        ) = await _finish_router_transition_on_cancellation(persist_and_remove())

    if deleting_model:
        return await _gone_model_response(services, op_store, model_id)
    route = services.router.routes.get(model_id, route)
    return await _list_model_routes_response(services, op_store, model_id, route)


async def _list_model_routes_response(services, op_store, model_id: str, route):
    override_rows = await op_store.list_provider_route_configs_for_model(model_id)
    strategy = _strategy_for_model(services, model_id)
    return ListProviderRoutesResponse(
        model_id=model_id,
        strategy=strategy,
        remote_strategy=_remote_strategy_for_model(services, model_id, strategy),
        provider_options=await _route_provider_options(op_store),
        openrouter_provider_options=_openrouter_provider_options(services),
        routes=await _build_routes_for_model(
            services,
            op_store,
            model_id=model_id,
            route=route,
            overrides=_rows_by_route_id(override_rows),
        ),
    )


def _require_route_state_resolver(services):
    resolver = _route_state_resolver(services)
    if resolver is None:
        raise HTTPException(status_code=503, detail="Route state is not available")
    if not resolver.ready:
        # Each write keeps the other flag from the snapshot, so one made while
        # the stored states could not be read would overwrite them.
        raise HTTPException(
            status_code=503, detail="Route states are still loading; try again shortly"
        )
    return resolver


async def _store_route_state(
    op_store,
    model_id: str,
    route_id: str,
    state: RouteState,
    *,
    expected: RouteState,
    updated_by: str | None,
) -> None:
    """Write a route's state only while the stored one is still ``expected``.

    ``expected`` is this process's snapshot. Another gateway process may have
    changed the stored state since (deleted the route, say); writing both
    flags from the snapshot would silently undo that, so the write is refused.
    """
    written = await op_store.set_provider_route_state(
        model_id,
        route_id,
        disabled=state.disabled,
        removed=state.removed,
        updated_by=updated_by,
        expected_disabled=expected.disabled,
        expected_removed=expected.removed,
    )
    if not written:
        raise HTTPException(
            status_code=409,
            detail=(
                f"route {route_id!r} was changed from another gateway process; reload and try again"
            ),
        )


def _refuse_removed_route(route, route_id: str) -> None:
    if any(
        _route_id_for_entry(adapter, endpoint_id) == route_id
        for adapter, _weight, endpoint_id in _removed_baseline_entries(route)
    ):
        raise HTTPException(
            status_code=409,
            detail=f"route {route_id!r} is deleted from this deployment; restore it first",
        )


@router.patch(
    "/routing/provider-route-states/{model_route_path:path}",
    response_model=ProviderRouteItem,
)
async def update_provider_route_state(
    model_route_path: str,
    payload: UpdateProviderRouteStateRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ProviderRouteItem:
    """Disable or enable one route, of either source, keeping its config and weights."""
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")
    resolver = _require_route_state_resolver(services)

    model_id, route_id, route = _split_model_route_path(services, model_route_path)
    async with model_router_transition_lock(services, model_id):
        model_id, route_id, route = _split_model_route_path(services, model_route_path)
        _refuse_removed_route(route, route_id)
        entries = _raw_route_entries(route)
        adapter, raw_weight, endpoint_id = entries[_route_index_for_id(entries, route_id)]
        previous = resolver.get(model_id, route_id)
        if previous.removed:
            raise HTTPException(
                status_code=409,
                detail=f"route {route_id!r} is deleted from this deployment; restore it first",
            )
        config_store = app_config.attached_store()
        store = config_store if payload.disabled else None
        snapshot = None
        if payload.disabled:
            # Another worker may already have zeroed the only other cloud route.
            # Keep the target's original CAS as well as fencing the whole pool.
            view, strategy, snapshot = await _committed_view(services, op_store, model_id)
            stored = view.router.routes[model_id]
            _route_index_for_id(_raw_route_entries(stored), route_id)
            _ensure_not_last_usable_route(
                view, model_id, stored, route_id, "disable", strategy=strategy
            )
        state = RouteState(disabled=payload.disabled)
        weight_overrides = getattr(services, "weight_override_resolver", None)
        get_snapshot = getattr(weight_overrides, "get_snapshot_for_model", None)
        legacy_zero = (
            not payload.disabled
            and callable(get_snapshot)
            and get_snapshot(model_id).get(endpoint_id) == 0
        )

        async def persist(bound) -> None:
            await _store_route_state(
                bound, model_id, route_id, state, expected=previous, updated_by=admin_id
            )

        async def persist_and_apply() -> None:
            use_tx = _can_use_tx_compensation(config_store, op_store)
            committed_revision: tuple[str, int | None] | None = None
            zero_cleared = False
            if snapshot is not None:
                assert store is not None
                async with store.transaction() as tx, tx.connection() as conn:
                    await snapshot.lock_for_write(conn)
                    bound = op_store.on_connection(conn)
                    await persist(bound)
                    if legacy_zero:
                        await bound.delete_weight_override(model_id, endpoint_id)
                    if use_tx:
                        committed_revision = await _read_owned_model_revision(conn, model_id)
                if legacy_zero:
                    _clear_weight_override_snapshot(services, model_id, endpoint_id)
                    zero_cleared = True
            elif use_tx:
                assert config_store is not None
                async with config_store.transaction() as tx, tx.connection() as conn:
                    bound = op_store.on_connection(conn)
                    await persist(bound)
                    if legacy_zero:
                        await bound.delete_weight_override(model_id, endpoint_id)
                    committed_revision = await _read_owned_model_revision(conn, model_id)
                if legacy_zero:
                    _clear_weight_override_snapshot(services, model_id, endpoint_id)
                    zero_cleared = True
            else:
                await persist(op_store)
            try:
                if legacy_zero and not zero_cleared:
                    await op_store.delete_weight_override(model_id, endpoint_id)
                    _clear_weight_override_snapshot(services, model_id, endpoint_id)
                    zero_cleared = True
                resolver.set_state(model_id, route_id, state)
                await _reconcile_model_via_runtime(services, op_store, model_id)
            except BaseException:
                resolver.set_state(model_id, route_id, previous)
                try:
                    if use_tx:
                        if committed_revision is not None:
                            assert config_store is not None
                            async with (
                                config_store.transaction() as tx,
                                tx.connection() as conn,
                            ):
                                if (
                                    await _read_owned_model_revision(conn, model_id, lock=True)
                                    == committed_revision
                                ):
                                    tx_store = op_store.on_connection(conn)
                                    await _store_route_state(
                                        tx_store,
                                        model_id,
                                        route_id,
                                        previous,
                                        expected=state,
                                        updated_by=admin_id,
                                    )
                                    if zero_cleared:
                                        await tx_store.upsert_weight_override(
                                            model_id, endpoint_id, 0.0, admin_id
                                        )
                                        weight_overrides.set_override(model_id, endpoint_id, 0.0)
                    else:
                        await _store_route_state(
                            op_store,
                            model_id,
                            route_id,
                            previous,
                            expected=state,
                            updated_by=admin_id,
                        )
                        if zero_cleared:
                            await op_store.upsert_weight_override(
                                model_id, endpoint_id, 0.0, admin_id
                            )
                            weight_overrides.set_override(model_id, endpoint_id, 0.0)
                except Exception:
                    logger.error(
                        "Failed to restore route state after a failed update model=%s route_id=%s",
                        model_id,
                        route_id,
                        exc_info=True,
                    )
                await _reconcile_after_rollback_locked(services, op_store, model_id)
                raise

            await log_admin_action(
                op_store,
                action=(
                    "routing.provider_routes.disable"
                    if state.disabled
                    else "routing.provider_routes.enable"
                ),
                actor=actor,
                target=AuditTarget.model(model_id),
                details={
                    "model_id": model_id,
                    "route_id": route_id,
                    "endpoint_id": endpoint_id,
                    "source": "runtime" if _is_runtime_candidate(adapter) else "config",
                    "cleared_zero_weight_override": legacy_zero,
                },
            )

        await _finish_router_transition_on_cancellation(persist_and_apply())

    override_row = (
        None
        if _is_runtime_candidate(adapter)
        else _rows_by_route_id(await op_store.list_provider_route_configs_for_model(model_id)).get(
            route_id
        )
    )
    return await _route_row(
        services,
        op_store,
        model_id=model_id,
        strategy=_strategy_for_model(services, model_id),
        route_id=route_id,
        adapter=adapter,
        yaml_weight=float(raw_weight),
        endpoint_id=endpoint_id,
        override_row=override_row,
    )


@router.patch(
    "/routing/provider-route-batch/{model_route_path:path}",
    response_model=ProviderRouteItem,
)
async def update_provider_route_batch(
    model_route_path: str,
    payload: UpdateProviderRouteBatchRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ProviderRouteItem:
    """Allow or forbid batch work on one route, or let it follow its locality (``null``).

    Batch requests run only on the routes batch work may use: by default the
    gateway's own servers (``serving.config.batch_routes``). Interactive traffic
    is unaffected. A model left with none refuses new batches, and its queued
    batch requests fail when their turn comes. The choice takes effect on this
    process at once and on the others within ten seconds.
    """
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")
    resolver = _batch_route_resolver(services)
    if resolver is None:
        raise HTTPException(status_code=503, detail="Batch route choices are not available")
    if not resolver.ready:
        raise HTTPException(
            status_code=503, detail="Batch route choices are still loading; try again shortly"
        )

    model_id, route_id, route = _split_model_route_path(services, model_route_path)
    async with model_router_transition_lock(services, model_id):
        model_id, route_id, route = _split_model_route_path(services, model_route_path)
        _refuse_removed_route(route, route_id)
        entries = _raw_route_entries(route)
        adapter, raw_weight, endpoint_id = entries[_route_index_for_id(entries, route_id)]
        previous = resolver.choice(model_id, route_id)
        await op_store.set_provider_route_batch_policy(
            model_id, route_id, batch_allowed=payload.batch_allowed, updated_by=admin_id
        )
        resolver.set_choice(model_id, route_id, payload.batch_allowed)
        await log_admin_action(
            op_store,
            action="routing.provider_routes.batch",
            actor=actor,
            target=AuditTarget.model(model_id),
            details={
                "model_id": model_id,
                "route_id": route_id,
                "endpoint_id": endpoint_id,
                "previous_choice": previous,
                "choice": payload.batch_allowed,
                "batch_allowed": resolver.allows(model_id, adapter),
            },
        )

    override_row = (
        None
        if _is_runtime_candidate(adapter)
        else _rows_by_route_id(await op_store.list_provider_route_configs_for_model(model_id)).get(
            route_id
        )
    )
    return await _route_row(
        services,
        op_store,
        model_id=model_id,
        strategy=_strategy_for_model(services, model_id),
        route_id=route_id,
        adapter=adapter,
        yaml_weight=float(raw_weight),
        endpoint_id=endpoint_id,
        override_row=override_row,
    )


async def _remove_model_from_catalog(model_id: str, *, updated_by: str) -> None:
    """Drop *model_id* from the stored model catalog.

    The database row then wins over a catalog the environment still holds, so
    the next start does not register the model and the deployment can stop
    shipping that file. A catalog that does not list the model is left as it is.

    Raises:
        HTTPException: The catalog lists the model and cannot be saved. The
            live model is unchanged, so a refused write does not stop serving.
    """
    from serving.config import app_config
    from serving.config.documents import DocumentError, check, encode, parse, without_model

    raw = app_config.configured_value("MODEL_CATALOG") or ""
    try:
        document = parse(raw) if raw.strip() else {}
        updated, removed = without_model(document, model_id)
        if removed:
            check("models", updated)
    except DocumentError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"The model catalog cannot be updated: {exc}",
        ) from None
    if not removed:
        return
    if app_config.attached_store() is None:
        raise HTTPException(
            status_code=503,
            detail="Configuration storage is unavailable: the database is not connected.",
        )
    try:
        await app_config.update(
            {"MODEL_CATALOG": encode(updated)},
            updated_by=updated_by,
            expected_version=app_config.source_version(),
        )
    except app_config.ConfigUpdateError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None


def _drop_model_aliases(services, model_id: str, route) -> None:
    """Drop alias route-table entries that still point at a removed model."""
    routes = services.router.routes
    emb_routes = getattr(services.router, "embedding_routes", None)
    keys = [
        key
        for key, item in list(routes.items())
        if key != model_id
        and (item is route or getattr(item, "canonical_model_id", None) == model_id)
    ]
    emb_keys = (
        [
            key
            for key, item in list(emb_routes.items())
            if key != model_id
            and (item is route or getattr(item, "canonical_model_id", None) == model_id)
        ]
        if isinstance(emb_routes, dict)
        else []
    )
    if not keys and not emb_keys:
        return

    def mutate() -> None:
        for key in keys:
            routes.pop(key, None)
        if isinstance(emb_routes, dict):
            for key in emb_keys:
                emb_routes.pop(key, None)

    _mutate_router_routes(services, mutate)


async def _gone_model_response(services, op_store, model_id: str) -> ListProviderRoutesResponse:
    """The route list of a model that was just removed."""
    return ListProviderRoutesResponse(
        model_id=model_id,
        strategy="fixed",
        remote_strategy=None,
        provider_options=await _route_provider_options(op_store),
        openrouter_provider_options=_openrouter_provider_options(services),
        routes=[],
    )


def _config_model_setting_keys(model_id: str) -> tuple[str, ...]:
    return (
        _model_required_role_setting_key(model_id),
        _model_strategy_setting_key(model_id),
        *model_routewise_setting_keys(model_id),
        offload_route_setting_key(model_id),
    )


async def _remove_config_model_locked(
    request: Request,
    services,
    op_store,
    *,
    model_id: str,
    route,
    route_id: str,
    admin_id: str,
    actor: AuditActor,
    password: str | None,
) -> None:
    """Remove a catalog model from the stored catalog and from this process.

    The caller holds the model's transition lock. The removal rewrites
    ``MODEL_CATALOG`` and deletes the model's overrides, its required role
    among them, so the signed-in administrator confirms it first
    (:func:`ask_then_confirm_administrator`): a request without ``password``
    is asked for one, and ``ADMIN_TOKEN``, which cannot confirm, is refused.
    A refused confirmation is audited as a failed
    ``routing.provider_routes.model.delete``. The catalog is updated next,
    and a refusal leaves the model serving. Once the catalog no longer lists
    it, the live model is dropped even when a later cleanup fails, so a
    removal that was saved is not left serving until restart.
    """
    try:
        await ask_then_confirm_administrator(
            request, op_store, password, action=_CATALOG_MODEL_REMOVAL
        )
    except HTTPException as exc:
        await log_admin_action(
            op_store,
            action="routing.provider_routes.model.delete",
            actor=actor,
            target=AuditTarget.model(model_id),
            details={
                "model_id": model_id,
                "route_id": route_id,
                "source": "config",
                "error": f"the confirmation was refused (HTTP {exc.status_code})",
            },
            success=False,
        )
        raise
    await _remove_model_from_catalog(model_id, updated_by=admin_id)
    setting_keys = _config_model_setting_keys(model_id)

    async def persist_and_remove() -> None:
        try:
            await op_store.delete_runtime_model_state(model_id, setting_keys)
        except BaseException:
            # The catalog already omits the model. Tombstone it here too, so a
            # cleanup that may have committed is not left serving.
            try:
                await _teardown_runtime_model_locked(
                    services,
                    op_store,
                    model_id=model_id,
                    route=route,
                    route_id=route_id,
                    persistence_cleared=False,
                )
                _drop_model_aliases(services, model_id, route)
            except BaseException:
                logger.error(
                    "Failed to finish removal of catalog model=%s after a cleanup error",
                    model_id,
                    exc_info=True,
                )
            raise
        await services.routing_reconciler.retire_catalog_model_and_cleanup_visibility(
            model_id,
            op_store=op_store,
        )
        _drop_model_aliases(services, model_id, route)
        await log_admin_action(
            op_store,
            action="routing.provider_routes.model.delete",
            actor=actor,
            target=AuditTarget.model(model_id),
            details={"model_id": model_id, "route_id": route_id, "source": "config"},
        )

    await _finish_router_transition_on_cancellation(persist_and_remove())


async def retire_models_removed_from_catalog(services) -> None:
    """Drop catalog models this process still serves that the stored catalog lacks."""
    present = _stored_catalog_model_ids()
    if present is None:
        return
    reconciler = services.routing_reconciler
    reconciler.seed_from_services()
    catalog_ids = set(reconciler.catalog_seeds) | {
        mid for mid, b in reconciler.live_table.all_bundles().items() if b.origin == "catalog"
    }
    missing = sorted(mid for mid in catalog_ids if mid not in present)
    for model_id in missing:
        async with model_router_transition_lock(services, model_id):
            is_still_catalog = model_id in reconciler.catalog_seeds or (
                (b := reconciler.live_table.resolve(model_id)) is not None and b.origin == "catalog"
            )
            if not is_still_catalog:
                continue
            latest = _stored_catalog_model_ids()
            if latest is None or model_id in latest:
                continue
            prior_bundle = reconciler.live_table.resolve(model_id)
            route_for_cleanup = (
                prior_bundle.route
                if prior_bundle is not None
                else (
                    getattr(services.router, "routes", {}).get(model_id)
                    or getattr(services.router, "embedding_routes", {}).get(model_id)
                )
            )
            await reconciler.retire_catalog_model_and_cleanup_visibility(model_id)
            if route_for_cleanup is not None:
                _drop_model_aliases(services, model_id, route_for_cleanup)
            logger.info(
                "Stopped serving catalog model removed from configuration model=%s",
                model_id,
            )


@router.post(
    "/routing/provider-route-removals/{model_route_path:path}",
    response_model=ListProviderRoutesResponse,
)
async def remove_config_provider_route(
    request: Request,
    model_route_path: str,
    payload: RemoveProviderRouteRequest | None = Body(None),
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ListProviderRoutesResponse:
    """Delete a catalog route from this deployment.

    A model that still has another route keeps the deleted one as a removal
    mark: the catalog is not edited, and Restore brings the route back with
    its edits and weight. (Reset is different: it discards the edit and keeps
    the route.) Deleting the model's last route removes the model from the
    stored catalog, once the signed-in administrator confirms it
    (``password`` in the optional body; :func:`_remove_config_model_locked`).
    It stops serving now and is not registered on the next start, which is
    what lets a deployment stop shipping a model file. Runtime-added routes
    are deleted as candidates instead.
    """
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")
    resolver = _require_route_state_resolver(services)

    model_id, route_id, route = _split_model_route_path(services, model_route_path)
    async with model_router_transition_lock(services, model_id):
        model_id, route_id, route = _split_model_route_path(services, model_route_path)
        _refuse_removed_route(route, route_id)
        entries = _raw_route_entries(route)
        adapter, _raw_weight, endpoint_id = entries[_route_index_for_id(entries, route_id)]
        if _is_runtime_candidate(adapter):
            raise HTTPException(
                status_code=400,
                detail="Runtime-added provider routes must be deleted as candidates",
            )
        if len(entries) == 1:
            await _check_route_delete(services, op_store, model_id, route, route_id)
            await _remove_config_model_locked(
                request,
                services,
                op_store,
                model_id=model_id,
                route=route,
                route_id=route_id,
                admin_id=admin_id,
                actor=actor,
                password=payload.password if payload is not None else None,
            )
            return await _gone_model_response(services, op_store, model_id)
        if _offload_route_id(services, model_id) == route_id:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"route {route_id!r} is the model's offload route; clear the offload "
                    "route before deleting it"
                ),
            )
        snapshot = await _check_route_delete(services, op_store, model_id, route, route_id)
        previous = resolver.get(model_id, route_id)
        # The baseline must hold the route before it leaves the live table.
        _baseline_route_entries(route)

        removed_state = RouteState(disabled=previous.disabled, removed=True)

        async def persist_and_remove() -> None:
            async with _fenced_store(op_store, snapshot) as bound:
                await _store_route_state(
                    bound, model_id, route_id, removed_state, expected=previous, updated_by=admin_id
                )
            try:
                resolver.set_state(model_id, route_id, removed_state)
                served = getattr(route, REMOVED_ENTRIES_ATTR, None)
                if served is None:
                    served = {}
                    setattr(route, REMOVED_ENTRIES_ATTR, served)
                served[route_id] = (adapter, float(_raw_weight), endpoint_id)
                await _reconcile_model_via_runtime(services, op_store, model_id)
            except BaseException:
                resolver.set_state(model_id, route_id, previous)
                try:
                    await _store_route_state(
                        op_store,
                        model_id,
                        route_id,
                        previous,
                        expected=removed_state,
                        updated_by=admin_id,
                    )
                except Exception:
                    logger.error(
                        "Failed to restore route state after a failed removal model=%s route_id=%s",
                        model_id,
                        route_id,
                        exc_info=True,
                    )
                await _reconcile_after_rollback_locked(services, op_store, model_id)
                raise

            await log_admin_action(
                op_store,
                action="routing.provider_routes.remove",
                actor=actor,
                target=AuditTarget.model(model_id),
                details={
                    "model_id": model_id,
                    "route_id": route_id,
                    "endpoint_id": endpoint_id,
                    "upstream_provider": _upstream_provider(adapter),
                },
            )

        await _finish_router_transition_on_cancellation(persist_and_remove())

    route = services.router.routes.get(model_id, route)
    return await _list_model_routes_response(services, op_store, model_id, route)


def _refuse_restore_onto_a_taken_endpoint(
    model_id: str,
    route,
    route_id: str,
    baseline_adapter,
    override_row: dict[str, Any],
) -> None:
    """Refuse to restore a route whose saved edit serves on an endpoint another route uses.

    The endpoint stays reserved while the route is deleted, but a route can
    still hold it: one restored at boot ahead of the edit, or added by another
    gateway process or an older build. Restoring would make two routes share it.
    """
    try:
        target = _target_for_provider(str(override_row["provider"]))
    except HTTPException:
        # An edit naming no provider this gateway knows does not apply; the
        # route comes back on its models.yaml target, which is reserved.
        return
    endpoint_id = _edited_endpoint_id(
        model_id, target, baseline_adapter, str(override_row["base_url"])
    )
    holder = _endpoint_holder(_raw_route_entries(route), endpoint_id, except_route_id=route_id)
    if holder is not None:
        raise HTTPException(
            status_code=409,
            detail=(
                f"route {route_id!r} cannot be restored: its saved edit serves endpoint id "
                f"{endpoint_id!r}, which route {holder!r} now uses. Delete that route or "
                "move it to another endpoint, then restore this one."
            ),
        )


async def _prepare_restored_route_edit(
    services,
    op_store,
    *,
    model_id: str,
    route_id: str,
    route,
    baseline_entry: tuple[object, float, str],
    override_row: dict[str, Any],
) -> PreparedRouteUpdate | None:
    """Build a deleted route's saved edit, or None when it no longer applies."""
    try:
        update = await _prepare_route_update(
            services,
            op_store,
            model_id=model_id,
            route_id=route_id,
            upstream_provider=str(override_row["provider"]),
            openrouter_sort=override_row.get("openrouter_sort"),
            base_url=str(override_row["base_url"]),
            api_key_id=override_row.get("api_key_id"),
            provider_model_id_override=str(override_row["provider_model_id"]),
            quota_limit_override=override_row.get("quota_limit"),
            concurrency_limit_override=override_row.get("concurrency_limit"),
            deployment_type_override=override_row.get("deployment_type"),
            deployment_type_inferred_override=bool(
                override_row.get("deployment_type_inferred", False)
            ),
            removed_entry=baseline_entry,
            restoring=True,
        )
        _ensure_endpoint_free(route, route_id, update.endpoint_id)
    except Exception as exc:
        if (
            isinstance(exc, (_PrivateUpstreamRefused, _BaseUrlNotResolved))
            and not private_upstreams_allowed()
        ):
            raise HTTPException(
                status_code=422,
                detail=(
                    f"route {route_id!r} cannot be restored while "
                    "ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS=0, which refuses the Base URL of "
                    f"its saved edit: {exc.detail}"
                ),
            ) from exc
        logger.warning(
            "Restored route model=%s route_id=%s without its edit override: %s",
            model_id,
            route_id,
            exc,
        )
        return None
    return update


@router.delete(
    "/routing/provider-route-removals/{model_route_path:path}",
    response_model=ListProviderRoutesResponse,
)
async def restore_config_provider_route(
    model_route_path: str,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ListProviderRoutesResponse:
    """Restore a deleted config route, with the edit override and weights it had.

    A route that was disabled when it was deleted comes back disabled. The
    route returns in one step, already on its edited target and with its state
    published, so no request or RouteWise rebuild sees it on its models.yaml
    target or still marked deleted.
    """
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")
    resolver = _require_route_state_resolver(services)

    model_id, route_id, route = _split_model_route_path(services, model_route_path)
    async with model_router_transition_lock(services, model_id):
        model_id, route_id, route = _split_model_route_path(services, model_route_path)
        removed = {
            _route_id_for_entry(entry[0], entry[2]): entry
            for entry in _removed_baseline_entries(route)
        }
        baseline_entry = removed.get(route_id)
        if baseline_entry is None:
            raise HTTPException(status_code=404, detail=f"route {route_id!r} is not deleted")
        _ensure_route_id_available(_raw_route_entries(route), route_id, baseline_entry[2])
        previous = resolver.get(model_id, route_id)
        restored_state = RouteState(disabled=previous.disabled)
        override_row = _rows_by_route_id(
            await op_store.list_provider_route_configs_for_model(model_id)
        ).get(route_id)
        update: PreparedRouteUpdate | None = None
        if override_row is not None:
            await _load_unsynced_provider(op_store, str(override_row["provider"]))
            _refuse_restore_onto_a_taken_endpoint(
                model_id, route, route_id, baseline_entry[0], override_row
            )
            update = await _prepare_restored_route_edit(
                services,
                op_store,
                model_id=model_id,
                route_id=route_id,
                route=route,
                baseline_entry=baseline_entry,
                override_row=override_row,
            )
        override_applied = override_row is None or update is not None
        restored_entry = (
            baseline_entry
            if update is None
            else (update.adapter, float(baseline_entry[1]), update.endpoint_id)
        )

        _validate_route_for_strategy(
            restored_entry[0],
            _strategy_for_model(services, model_id),
            nimbus_routewise=_nimbus_uses_routewise(services, model_id),
        )

        def unpublish_state() -> None:
            resolver.set_state(model_id, route_id, previous)

        async def persist_and_restore() -> None:
            await _store_route_state(
                op_store,
                model_id,
                route_id,
                restored_state,
                expected=previous,
                updated_by=admin_id,
            )
            try:
                resolver.set_state(model_id, route_id, restored_state)
                await _reconcile_model_via_runtime(services, op_store, model_id)
            except BaseException:
                unpublish_state()
                try:
                    await _store_route_state(
                        op_store,
                        model_id,
                        route_id,
                        previous,
                        expected=restored_state,
                        updated_by=admin_id,
                    )
                except Exception:
                    logger.error(
                        "Failed to restore the removal mark after a failed restore "
                        "model=%s route_id=%s",
                        model_id,
                        route_id,
                        exc_info=True,
                    )
                await _reconcile_after_rollback_locked(services, op_store, model_id)
                raise
            (getattr(route, REMOVED_ENTRIES_ATTR, None) or {}).pop(route_id, None)

            await log_admin_action(
                op_store,
                action="routing.provider_routes.restore",
                actor=actor,
                target=AuditTarget.model(model_id),
                details={
                    "model_id": model_id,
                    "route_id": route_id,
                    "endpoint_id": restored_entry[2],
                    "disabled": restored_state.disabled,
                    "override_applied": override_applied,
                },
            )

        await _finish_router_transition_on_cancellation(persist_and_restore())

    route = services.router.routes.get(model_id, route)
    return await _list_model_routes_response(services, op_store, model_id, route)


async def reconcile_live_routes_from_store(services, op_store) -> None:
    """Publish complete model policies after a restore without exposing a cloud-only interim."""
    routes = getattr(getattr(services, "router", None), "routes", None)
    if not isinstance(routes, dict):
        return

    reconciler = services.routing_reconciler
    sync = getattr(services, "routing_sync", None)
    local = (
        set(reconciler.live_table.all_bundles())
        | set(reconciler.catalog_seeds)
        | {mid for mid, route in routes.items() if _is_canonical_model(mid, route)}
        | {PROVIDERS_SCOPE, ROUTEWISE_DEFAULTS_SCOPE}
    )
    if sync is not None:
        services.routing_retry_models.update(local)
        applied = await sync.refresh()
        if not applied:
            raise RuntimeError("Some restored routes could not be applied")
        return

    await retire_models_removed_from_catalog(services)
    await reconciler.reconcile_all(op_store=op_store, raise_on_error=True)


def nimbus_model_defaults(services, model_id: str) -> dict:
    """Seed the inline editor from catalog settings without inventing a cloud SLO."""
    _validate_canonical_route(services, model_id)
    registry = _require_model_router_registry(services)
    params = registry.get_nimbus_params(model_id) or {}
    strategy = registry.get_router_name(model_id)
    return {
        "active": strategy == "nimbus",
        "cloud_ttft": params.get("cloud_ttft"),
        "cloud_max_input_tokens": params.get("cloud_max_input_tokens"),
        "remote_strategy": "routewise"
        if strategy == "routewise" or params.get("routewise") is not None
        else "fixed",
        "engines": [],
    }


def _nimbus_params(services, model_id: str, model: dict) -> dict:
    registry = _require_model_router_registry(services)
    return {
        "cloud_ttft": model["cloud_ttft"],
        "cloud_max_input_tokens": model["cloud_max_input_tokens"],
        "routewise": registry.get_configured_routewise_params(model_id)
        if model["remote_strategy"] == "routewise"
        else None,
    }


async def _strategy_view(
    services: AppServices,
    op_store,
    snapshot: StrategySnapshot,
    *,
    strict: bool = True,
) -> tuple[AppServices, list[tuple[Any, str]]]:
    """Prepare this model's committed cloud routes privately via ``RoutingReconciler``."""
    model_id = snapshot.model_id
    route = services.router.routes.get(model_id)
    if route is not None:
        _validate_canonical_route(services, model_id)
    elif not snapshot.candidates:
        raise HTTPException(404, f"Unknown model: {model_id}")
    runtime = route is None or _is_runtime_created_route(route)
    strategy = snapshot.settings.get(_model_strategy_setting_key(model_id))
    if runtime and (
        strategy not in MODEL_ROUTER_STRATEGIES
        or snapshot.settings.get(_model_required_role_setting_key(model_id)) not in VALID_ROLES
    ):
        raise HTTPException(409, "Model changed. Reload before saving.")
    try:
        table, created = await services.routing_reconciler.compile_validation_table(
            snapshot,
            op_store=op_store,
            strict=strict,
            openrouter_payload_fetcher=_fetch_openrouter_endpoint_payload,
        )
    except StoredRouteUnbuildableError as exc:
        raise HTTPException(503, f"Could not verify all cloud routes: {exc}") from exc
    except RoutesNotResolvedError as exc:
        raise HTTPException(503, f"Could not verify all cloud routes: {exc}. Retry.") from exc
    except Exception as exc:
        logger.warning("Could not prepare stored routes for model=%s", model_id, exc_info=True)
        raise HTTPException(503, "Could not verify all cloud routes. Retry.") from exc
    if (
        table is None
        or model_id not in table.routes
        or (strict and not _raw_route_entries(table.routes[model_id]))
    ):
        services.routing_reconciler._discard_unused_adapters(created)
        raise HTTPException(409, "Keep an enabled cloud route")
    view = replace(
        services,
        router=table,
        model_router_registry=_require_model_router_registry(services).for_validation(table),
        weight_override_resolver=snapshot.weights,
        route_state_resolver=snapshot.states,
        disabled_provider_resolver=snapshot.providers,
        offload_route_resolver=None,
    )
    return view, created


async def validate_nimbus_model(
    services,
    op_store,
    model_id: str,
    model: dict,
    strategy: str,
    *,
    previous_engines: Sequence[Mapping[str, Any]] = (),
    snapshot: StrategySnapshot | None = None,
) -> None:
    """Check the complete proposed table privately before committing either settings document."""
    from copy import copy

    from routing.nimbus import NimbusRoutingError

    live_routes = services.router.routes
    created_for_view: list[tuple[Any, str]] = []
    validation_services = services
    if snapshot is not None:
        validation_services, created_for_view = await _strategy_view(services, op_store, snapshot)
    try:
        route = _validate_canonical_route(validation_services, model_id)
        if route.adapters[0][0].config.model_type != "chat":
            raise HTTPException(status_code=422, detail="Nimbus requires a chat model")
        proposed_sockets = {
            nimbus_routes.address(engine["base_url"]): engine["admission_lease_socket"]
            for engine in model["engines"]
        }
        if proposed_sockets:
            for other_id, other_route in live_routes.items():
                if not _is_canonical_model(other_id, other_route):
                    continue
                for adapter, _, _ in [
                    *_raw_route_entries(other_route),
                    *(getattr(other_route, BASELINE_ENTRIES_ATTR, None) or []),
                ]:
                    if _nimbus_engine(adapter) and other_id == model_id:
                        continue
                    addr = nimbus_routes.address(adapter.config.base_url)
                    if addr in proposed_sockets:
                        sock = (
                            adapter.config.admission_lease_socket
                            if adapter.config.admission == "nimbus"
                            else None
                        )
                        if other_id != model_id or sock != proposed_sockets[addr]:
                            raise HTTPException(
                                status_code=409,
                                detail="A live route already targets this engine without its Nimbus lease",
                            )
        registry = _require_model_router_registry(validation_services)
        registry.get_router(model_id)
        entries = [row for row in _raw_route_entries(route) if not _nimbus_engine(row[0])]
        if model["engines"] and any(a.config.admission == "nimbus" for a, _, _ in entries):
            raise HTTPException(
                status_code=422,
                detail="Nimbus supports at most one local engine per model",
            )
        params = (
            _nimbus_params(validation_services, model_id, model) if strategy == "nimbus" else None
        )
        remote_rw = params is not None and params["routewise"] is not None
        _guard_strategy_switch(
            validation_services, model_id, strategy, snapshot, remote_routewise=remote_rw
        )

        # Validate proposed Nimbus engines privately without mutating live pools or tables.
        live_route_for_reuse = live_routes.get(model_id, route)
        current_engines = {
            _route_id_for_entry(adapter, endpoint): (adapter, weight, endpoint)
            for adapter, weight, endpoint in _raw_route_entries(live_route_for_reuse)
            if _nimbus_engine(adapter)
        }
        previous_by_id = {engine["route_id"]: engine for engine in previous_engines}
        for engine in model["engines"]:
            enabled = model["active"] and not engine["disabled"] and engine["weight"] > 0
            if not enabled and (
                (prior := previous_by_id.get(engine["route_id"])) is not None
                and prior["base_url"] == engine["base_url"]
            ):
                continue
            existing = current_engines.get(engine["route_id"])
            if existing and engine == _nimbus_engine(existing[0]):
                if enabled:
                    entries.append(existing)
                continue
            candidate = await _prepare_route_candidate(
                validation_services,
                op_store,
                model_id=model_id,
                route_type="on_demand",
                upstream_provider="sglang",
                openrouter_sort=None,
                base_url=engine["base_url"],
                api_key_id=engine["api_key_id"],
                provider_model_id=engine["provider_model_id"],
                quota_limit=None,
                concurrency_limit=None,
                weight=engine["weight"] or 1,
                deployment_type="self_hosted",
                strategy="nimbus",
                identity_entries=_identity_entries(live_route_for_reuse, entries),
                nimbus_engine=engine,
                restoring=False,
                rebuilt=False,
            )
            if enabled:
                entries.append((candidate.adapter, candidate.weight, candidate.endpoint_id))

        total = sum(weight for _, weight, _ in entries)
        if total <= 0:
            raise HTTPException(status_code=409, detail="Keep an enabled cloud route")
        val_route = copy(route)
        val_route.raw_adapters = list(entries)
        val_route.adapters = [(adapter, weight / total) for adapter, weight, _ in entries]
        val_route.nimbus_local_pending = False
        val_route.published = True
        val_table = FixedRouter(
            health_registry=validation_services.router.endpoint_health_registry,
            weight_override_resolver=validation_services.router.weight_override_resolver,
            route_state_resolver=validation_services.router.route_state_resolver,
            disabled_provider_resolver=validation_services.router.disabled_provider_resolver,
        )
        val_table.routes[model_id] = val_route
        val_registry = registry.for_validation(val_table)
        val_services = replace(
            validation_services,
            router=val_table,
            model_router_registry=val_registry,
        )
        try:
            _validate_model_router_strategy(val_services, model_id, strategy, nimbus_params=params)
            for adapter, _, _ in entries:
                _validate_route_for_strategy(adapter, strategy, nimbus_routewise=remote_rw)
            if params is not None:
                change = val_registry.prepare_router_strategy_change(
                    model_id, strategy, nimbus_params=params
                )
                if problems := change.router.route_problems():
                    raise HTTPException(422, problems[0])
        except (ValueError, NimbusRoutingError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        if created_for_view:
            services.routing_reconciler._discard_unused_adapters(created_for_view)


async def _reload_committed_exclusions(services) -> None:
    from serving.routing_runtime.refresh import reload_effective_route_resolvers

    try:
        await reload_effective_route_resolvers(services)
    except Exception as exc:
        raise HTTPException(503, "Could not apply route weights and exclusions. Retry.") from exc


async def refresh_nimbus_model(services, op_store, model_id: str) -> None:
    """Apply the committed model through the same reconciler as every other worker."""
    sync = getattr(services, "routing_sync", None)
    if sync is not None:
        if not await sync.refresh(model_id=model_id):
            raise HTTPException(status_code=503, detail="Nimbus saved, routing refresh will retry")
        return
    reconciler = services.routing_reconciler
    try:
        await reconciler.reconcile_model(model_id, op_store=op_store)
    except Exception as exc:
        _retry_in_routing_refresh(services, reconciler.canonical_model_id(model_id))
        raise HTTPException(
            status_code=503,
            detail="Nimbus saved, routing refresh will retry",
        ) from exc
