"""Admin endpoints for runtime provider route target overrides."""

from __future__ import annotations

import asyncio
import json
import math
import re
import socket
import time
from collections.abc import Collection, Iterable, Mapping, MutableMapping, Sequence
from contextlib import asynccontextmanager
from copy import copy
from dataclasses import asdict, dataclass, fields, is_dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Literal, TypeVar
from urllib.parse import quote, urlparse, urlsplit, urlunsplit

import aiohttp
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from llm_nimbus.manager.contract import managed_id

from routing.endpoints import endpoint_id_for_adapter, is_lab_route, route_id_for_adapter
from routing.model_router_registry import StaleRouterStrategyChangeError
from routing.model_selection import is_auto_model_id
from routing.protocols import RouteTableRefreshable
from routing.routers import FixedRouter, ManagedRouter
from serving.accounting import USD, get_accounting_policy
from serving.adapters import ModelConfig, OpenAICompatAdapter, dynamic_keys, provider_registry
from serving.adapters.openrouter import openrouter_attribution_headers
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
from serving.config.app_config import config_value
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
from serving.config.settings import (
    ROLE_RANK,
    ROUTE_TYPE_ORDER,
    VALID_ROLES,
    get_settings,
    parse_provider_route_types,
)
from serving.exceptions import AdminConfirmationRequiredError
from serving.http import UpstreamRedirectRefused, probe_session
from serving.model_access import baseline_required_role
from serving.model_effort_capabilities import adapter_effort_domain, model_effort_domain
from serving.reserved_models import reserved_for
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
    HIDES_REASONING_NEEDS_STREAM_USAGE,
    _make_adapter,
    _make_provider_id,
    adapter_asks_for_stream_usage,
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
    apply_routewise_settings_to_router,
    model_routewise_setting_keys,
    routewise_router_for,
)
from serving.servers.routewise_rebuild import (
    rebuild_routewise_routers as _rebuild_routewise_routers,
)
from serving.utils.admin_upstreams import (
    admin_upstream_socket,
    private_upstreams_allowed,
    upstream_refusal,
)
from serving.utils.ip_classification import parse_ip
from serving.utils.logging import get_logger
from serving.utils.metadata_addresses import is_metadata_hostname
from serving.utils.upstream_errors import (
    connection_failure,
    error_message,
    mask_provider_key,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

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
OPENROUTER_API_BASE_URL = "https://openrouter.ai/api/v1"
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
MODEL_ROUTER_STRATEGY_SETTING_PREFIX = "model_router_strategy:"
MODEL_REQUIRED_ROLE_SETTING_PREFIX = "model_required_role:"
MODEL_ROUTER_STRATEGIES = {"fixed", "routewise"}
DEFAULT_RUNTIME_MODEL_REQUIRED_ROLE = "admin"
OPENROUTER_PROVIDER_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*$")
OPENROUTER_MODEL_ID_RE = re.compile(
    r"^[A-Za-z0-9_.:-]*[A-Za-z0-9][A-Za-z0-9_.:-]*/"
    r"[A-Za-z0-9_.:-]*[A-Za-z0-9][A-Za-z0-9_.:-]*$"
)
OPENROUTER_SORT_POLICIES = {"price", "throughput", "latency"}
OPENROUTER_ENDPOINT_DISCOVERY_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
# Hosts a rebuild could not resolve: when the lookup failed and why.
_UNRESOLVED_HOSTS: dict[str, tuple[float, str]] = {}
_T = TypeVar("_T")


@dataclass(frozen=True)
class ProviderTarget:
    """Static metadata for an admin-selectable provider target."""

    provider: str
    label: str
    kind: str
    key_provider: str
    default_base_url: str
    chat_path: str | None = None


@dataclass(frozen=True)
class OpenRouterEndpointPricing:
    """OpenRouter endpoint pricing normalized to USD per million tokens."""

    provider: str
    pricing: dict[str, str]


def _env_default(name: str, fallback: str) -> str:
    return (config_value(name) or fallback).strip()


# Built-in targets whose default base URL a deployment may override, with the
# setting that overrides it and the built-in fallback.
_BASE_URL_SETTINGS: dict[str, tuple[str, str]] = {
    "chutes": ("CHUTES_BASE_URL", "https://llm.chutes.ai/v1"),
    "featherless": ("FEATHERLESS_BASE_URL", "https://api.featherless.ai/v1"),
    "minimax": ("MINIMAX_BASE_URL", "https://api.minimax.io/v1"),
}


class _ProviderTargets(MutableMapping[str, ProviderTarget]):
    """Extension-writable targets, with each overridable base URL read at lookup.

    A changed ``*_BASE_URL`` setting therefore applies to the next admin
    request instead of waiting for a restart.
    """

    def __init__(self, targets: dict[str, ProviderTarget]) -> None:
        self._targets = targets.copy()

    def __getitem__(self, provider: str) -> ProviderTarget:
        target = self._targets[provider]
        setting = _BASE_URL_SETTINGS.get(provider)
        if setting is None:
            return target
        return replace(target, default_base_url=_env_default(setting[0], target.default_base_url))

    def __setitem__(self, provider: str, target: ProviderTarget) -> None:
        self._targets[provider] = target

    def __delitem__(self, provider: str) -> None:
        del self._targets[provider]

    def __contains__(self, provider: object) -> bool:
        return provider in self._targets

    def __iter__(self) -> Iterator[str]:
        return iter(self._targets)

    def __len__(self) -> int:
        return len(self._targets)


_BUILT_IN_TARGETS: dict[str, ProviderTarget] = {
    "chutes": ProviderTarget(
        provider="chutes",
        label="Chutes",
        kind="chutes",
        key_provider="chutes",
        default_base_url=_BASE_URL_SETTINGS["chutes"][1],
    ),
    "featherless": ProviderTarget(
        provider="featherless",
        label="Featherless",
        kind="featherless",
        key_provider="featherless",
        default_base_url=_BASE_URL_SETTINGS["featherless"][1],
    ),
    "minimax": ProviderTarget(
        provider="minimax",
        label="MiniMax",
        kind="minimax",
        key_provider="minimax",
        default_base_url=_BASE_URL_SETTINGS["minimax"][1],
    ),
    "openrouter": ProviderTarget(
        provider="openrouter",
        label="OpenRouter",
        kind="openrouter",
        key_provider="openrouter",
        default_base_url=OPENROUTER_API_BASE_URL,
    ),
    "deepinfra": ProviderTarget(
        provider="deepinfra",
        label="DeepInfra via OpenRouter",
        kind="openrouter[deepinfra]",
        key_provider="openrouter",
        default_base_url=OPENROUTER_API_BASE_URL,
    ),
    "parasail": ProviderTarget(
        provider="parasail",
        label="Parasail via OpenRouter",
        kind="openrouter[parasail]",
        key_provider="openrouter",
        default_base_url=OPENROUTER_API_BASE_URL,
    ),
}

PROVIDER_TARGETS: MutableMapping[str, ProviderTarget] = _ProviderTargets(_BUILT_IN_TARGETS)

RESOURCE_ROUTE_TYPES = {"quota", "concurrency"}


def _route_type_policy() -> dict[str, frozenset[str]]:
    """Return the deployment's per-provider route-type policy.

    Read from ``PROVIDER_ROUTE_TYPES`` on every call so a settings reload is
    seen at once; parsing a short string is cheap and every caller is an
    admin-only endpoint.
    """
    return parse_provider_route_types(get_settings().provider_route_types)


def _allowed_route_types(provider: str, policy: dict[str, frozenset[str]]) -> list[str]:
    allowed = policy.get(provider)
    return [kind for kind in ROUTE_TYPE_ORDER if allowed is None or kind in allowed]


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
        return (
            route is not self.route
            or adapter is not self.old_adapter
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
    entry = entries.get(model_id)
    if entry is not None and entry["active"]:
        return "nimbus"
    if stored_strategy in ("fixed", "routewise"):
        return stored_strategy
    if getattr(services, "router", None) is None:
        return None
    return _configured_strategy_for_model(services, model_id)


def _require_model_router_registry(services: AppServices) -> ModelRouterRegistry:
    """Return the model router registry or raise a stable admin error."""
    registry = services.model_router_registry
    if registry is None:
        raise HTTPException(status_code=500, detail="Model router registry not configured")
    return registry


def _model_strategy_setting_key(model_id: str) -> str:
    return f"{MODEL_ROUTER_STRATEGY_SETTING_PREFIX}{model_id}"


def _model_id_from_strategy_setting_key(key: str) -> str | None:
    if not key.startswith(MODEL_ROUTER_STRATEGY_SETTING_PREFIX):
        return None
    model_id = key[len(MODEL_ROUTER_STRATEGY_SETTING_PREFIX) :]
    return model_id or None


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


def _model_required_role_setting_key(model_id: str) -> str:
    return f"{MODEL_REQUIRED_ROLE_SETTING_PREFIX}{model_id}"


def _model_id_from_required_role_setting_key(key: str) -> str | None:
    if not key.startswith(MODEL_REQUIRED_ROLE_SETTING_PREFIX):
        return None
    model_id = key[len(MODEL_REQUIRED_ROLE_SETTING_PREFIX) :]
    return model_id or None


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
    try:
        if nimbus_params is None:
            registry.validate_router_strategy(canonical_model_id, strategy)
        else:
            registry.validate_router_strategy(
                canonical_model_id, strategy, nimbus_params=nimbus_params
            )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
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


def _managed_router_ids(services: AppServices) -> set[int]:
    return {id(router_obj) for router_obj in services.managed_routers}


def _refresh_router_for_transition(
    services: AppServices,
    route: Any,
    router_obj: RouteTableRefreshable,
) -> None:
    """Refresh a candidate while keeping a staged route hidden globally."""
    if route.published:
        router_obj.refresh_route_table()
        return

    snapshot_for_transition = getattr(services.router, "snapshot_for_transition", None)
    attach_route_table = getattr(router_obj, "attach_route_table", None)
    if not callable(snapshot_for_transition) or not callable(attach_route_table):
        raise RuntimeError("staged router transition requires a private route-table snapshot")
    attach_route_table(snapshot_for_transition(route.adapters[0][0].config.id))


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


async def _stop_unpublished_managed_router(
    services: AppServices,
    router_obj: ManagedRouter,
    *,
    model_id: str,
    reason: str,
) -> None:
    """Best-effort cleanup for a candidate that was never published."""
    try:
        await asyncio.wait_for(
            router_obj.stop(),
            timeout=MANAGED_ROUTER_STOP_TIMEOUT_SEC,
        )
    except asyncio.CancelledError:
        if id(router_obj) not in _managed_router_ids(services):
            services.managed_routers.append(router_obj)
        raise
    except Exception as exc:
        logger.warning(
            "Failed to stop unpublished managed router for model=%s after %s: %s",
            model_id,
            reason,
            exc,
        )
        if id(router_obj) not in _managed_router_ids(services):
            # The candidate never served traffic, but a partial start may have
            # left background work alive. Keep it reachable so shutdown retries.
            services.managed_routers.append(router_obj)


async def _retire_previous_managed_router(
    services: AppServices,
    *,
    model_id: str,
    previous_router: Any,
    active_router: Any,
    stop_managed: bool,
) -> None:
    """Retire an unreferenced old router after the new router is committed."""
    if previous_router is active_router or not isinstance(previous_router, ManagedRouter):
        return
    registry = _require_model_router_registry(services)
    if id(previous_router) in {id(router_obj) for router_obj in registry.cached_routers()}:
        return
    if id(previous_router) not in _managed_router_ids(services):
        return
    if stop_managed:
        try:
            await asyncio.wait_for(
                previous_router.stop(),
                timeout=MANAGED_ROUTER_STOP_TIMEOUT_SEC,
            )
        except Exception as exc:
            # Routing is already committed. Keep the old instance tracked so
            # application shutdown can retry cleanup without rolling traffic back.
            logger.warning(
                "Failed to stop replaced managed router for model=%s: %s",
                model_id,
                exc,
            )
            return
    services.managed_routers[:] = [
        router_obj
        for router_obj in services.managed_routers
        if id(router_obj) != id(previous_router)
    ]


def _with_route_entries(
    services,
    route,
    entries,
    build: Callable[[], _T],
    *,
    nimbus_local_pending: bool = False,
    validation_view: AppServices | None = None,
) -> _T:
    """Build against prospective entries under the same lock as FixedRouter reads.

    This is synchronous. Restore the published view before any worker can
    observe it or we await starting a new managed router.
    """
    if entries is None:
        return build()

    def stage() -> _T:
        previous = route.raw_adapters, route.adapters
        was_pending = getattr(route, "nimbus_local_pending", False)
        was_published = route.published
        total = sum(weight for _, weight, _ in entries)
        if total <= 0:
            raise HTTPException(status_code=409, detail="Keep an enabled cloud route")
        route.raw_adapters = entries
        route.adapters = [(adapter, weight / total) for adapter, weight, _ in entries]
        route.nimbus_local_pending = nimbus_local_pending
        # A newly staged Nimbus model needs both scoped pools to see this table
        # during synchronous preparation, before the async start and commit.
        route.published = True
        # A new candidate can start probing before persistence. Its initial
        # pool needs the same exclusions as the validated entries. Restore
        # the live resolvers under the route lock before yielding control.
        saved = {}
        try:
            if validation_view is not None:
                for attr in (
                    "weight_override_resolver",
                    "route_state_resolver",
                    "disabled_provider_resolver",
                ):
                    saved[attr] = getattr(services.router, attr)
                    setattr(services.router, attr, getattr(validation_view.router, attr))
            return build()
        finally:
            for attr, resolver in saved.items():
                setattr(services.router, attr, resolver)
            route.raw_adapters, route.adapters = previous
            route.nimbus_local_pending = was_pending
            route.published = was_published

    return _mutate_router_routes(services, stage)


async def _apply_model_router_strategy_locked(
    services: AppServices,
    model_id: str,
    strategy: str,
    *,
    start_managed: bool = True,
    before_commit: Callable[[], Awaitable[None]] | None = None,
    rollback_before_commit: Callable[[], Awaitable[None]] | None = None,
    on_commit: Callable[[], None] | None = None,
    after_commit: Callable[[], Awaitable[None]] | None = None,
    staged_entries: list[tuple[object, float, str]] | None = None,
    validation_view: AppServices | None = None,
    nimbus_params: dict | None = None,
    nimbus_local_pending: bool = False,
) -> None:
    """Apply one strategy transition while its canonical operation lock is held."""
    registry = _require_model_router_registry(services)
    route = _validate_canonical_route(services, model_id)

    def prepare():
        canonical, _ = _validate_model_router_strategy(
            validation_view or services,
            model_id,
            strategy,
            nimbus_params=nimbus_params,
            restoring_nimbus=nimbus_params is not None,
        )
        if nimbus_params is None:
            return registry.prepare_router_strategy_change(canonical, strategy)
        return registry.prepare_router_strategy_change(
            canonical, strategy, nimbus_params=nimbus_params
        )

    if staged_entries is not None:
        registry.get_router(model_id)  # Cache the old router against its own table.
    change = _with_route_entries(
        services,
        route,
        staged_entries,
        prepare,
        nimbus_local_pending=nimbus_local_pending,
        validation_view=validation_view,
    )
    canonical_model_id = route.adapters[0][0].config.id
    candidate = change.router
    candidate_needs_tracking = isinstance(candidate, ManagedRouter) and id(
        candidate
    ) not in _managed_router_ids(services)
    candidate_started = False
    candidate_start_attempted = False
    candidate_start_deferred = candidate_needs_tracking and start_managed and not route.published

    routewise_router = routewise_router_for(candidate)
    if routewise_router is not None:
        routewise_router.attach_operational_store(services.operational_store)
        settings_resolver = services.routewise_settings_resolver
        if settings_resolver is not None:
            await apply_routewise_settings_to_router(
                settings_resolver,
                registry,
                canonical_model_id,
                routewise_router,
                refresh_probe_task=False,
            )

    if candidate_needs_tracking and start_managed and not candidate_start_deferred:
        try:
            candidate_start_attempted = True
            await candidate.start()
            candidate_started = True
        except BaseException as exc:
            await _finish_router_transition_on_cancellation(
                _stop_unpublished_managed_router(
                    services,
                    candidate,
                    model_id=canonical_model_id,
                    reason="start failure",
                )
            )
            if isinstance(exc, EnvelopeNotCalibratedError):
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            raise

    async def publish() -> None:
        nonlocal candidate_start_attempted, candidate_started
        persistence_attempted = False
        committed = False
        try:
            if before_commit is not None:
                # A store call can commit and then surface a transport error.
                # Treat every attempted write as needing semantic compensation.
                persistence_attempted = True
                await before_commit()
            if isinstance(candidate, RouteTableRefreshable):
                _with_route_entries(
                    services,
                    route,
                    staged_entries,
                    lambda: _refresh_router_for_transition(services, route, candidate),
                    nimbus_local_pending=nimbus_local_pending,
                )
            if candidate_start_deferred:
                candidate_start_attempted = True
                await candidate.start()
                candidate_started = True

            def commit() -> None:
                nonlocal committed
                if staged_entries is not None:
                    # A failed table swap must keep the old router as well.
                    registry.commit_router_strategy_change(change, before_publish=on_commit)
                    route.nimbus_policy_blocked = False
                    committed = True
                else:
                    registry.commit_router_strategy_change(change)
                    committed = True
                    if on_commit is not None:
                        on_commit()

            _mutate_router_routes(services, commit)
        except BaseException:
            if committed:
                # The registry is already live. Its synchronous post-commit
                # hook failed, so preserve the matching persisted strategy and
                # let the caller perform any model-specific tombstone cleanup.
                if candidate_needs_tracking and id(candidate) not in _managed_router_ids(services):
                    services.managed_routers.append(candidate)
                raise
            if persistence_attempted and rollback_before_commit is not None:
                try:
                    await rollback_before_commit()
                except BaseException:
                    logger.error(
                        "Failed to restore persisted router strategy after publish "
                        "failure for model=%s",
                        canonical_model_id,
                        exc_info=True,
                    )
            if candidate_start_attempted:
                try:
                    await _stop_unpublished_managed_router(
                        services,
                        candidate,
                        model_id=canonical_model_id,
                        reason="publish failure",
                    )
                except BaseException:
                    logger.error(
                        "Failed to finish candidate cleanup after publish failure for model=%s",
                        canonical_model_id,
                        exc_info=True,
                    )
            raise

        if candidate_needs_tracking:
            services.managed_routers.append(candidate)
        await _retire_previous_managed_router(
            services,
            model_id=canonical_model_id,
            previous_router=change.previous_router,
            active_router=candidate,
            stop_managed=start_managed,
        )
        if after_commit is not None:
            await after_commit()

    try:
        await _finish_router_transition_on_cancellation(publish())
    except EnvelopeNotCalibratedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except StaleRouterStrategyChangeError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"router strategy changed concurrently for model {canonical_model_id}",
        ) from exc


async def _apply_model_router_strategy(
    services: AppServices,
    model_id: str,
    strategy: str,
    *,
    start_managed: bool = True,
    before_commit: Callable[[], Awaitable[None]] | None = None,
    rollback_before_commit: Callable[[], Awaitable[None]] | None = None,
    on_commit: Callable[[], None] | None = None,
    after_commit: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """Serialize and apply one canonical model strategy transition."""
    canonical_model_id, _route = _validate_model_router_strategy(services, model_id, strategy)
    async with model_router_transition_lock(services, canonical_model_id):
        await _apply_model_router_strategy_locked(
            services,
            canonical_model_id,
            strategy,
            start_managed=start_managed,
            before_commit=before_commit,
            rollback_before_commit=rollback_before_commit,
            on_commit=on_commit,
            after_commit=after_commit,
        )


def _detach_model_router_strategy_override(
    services: AppServices,
    model_id: str,
) -> Any:
    """Synchronously detach a runtime override and return its active router."""
    registry = services.model_router_registry
    if registry is None:
        return None

    router_obj = None
    try:
        router_obj = registry.get_router(model_id)
    except Exception as exc:
        logger.warning(
            "Failed to load router while rolling back strategy override for model=%s: %s",
            model_id,
            exc,
        )
    registry.clear_router_override(model_id)
    return router_obj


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


def _target_for_provider(provider: str) -> ProviderTarget:
    base_kind, pinned = parse_openrouter_kind(provider)
    if base_kind == "openrouter" and pinned:
        if not OPENROUTER_PROVIDER_RE.fullmatch(pinned):
            raise HTTPException(
                status_code=422,
                detail="openrouter_provider has invalid characters",
            )
        return ProviderTarget(
            provider=provider,
            label=_openrouter_provider_label(pinned, None),
            kind=f"openrouter[{pinned}]",
            key_provider="openrouter",
            default_base_url=OPENROUTER_API_BASE_URL,
        )

    custom = provider_registry.get_provider_definition(provider)
    if custom is not None:
        return ProviderTarget(
            provider=custom.provider,
            label=custom.display_name,
            kind=custom.adapter_kind,
            key_provider=custom.provider,
            default_base_url=custom.default_base_url,
            chat_path="/chat/completions",
        )
    if provider in PROVIDER_TARGETS:
        return PROVIDER_TARGETS[provider]
    known = dynamic_keys.get_known_providers()
    if provider in known:
        return ProviderTarget(
            provider=provider,
            label=provider,
            kind=provider,
            key_provider=provider,
            default_base_url="",
        )
    if OPENROUTER_PROVIDER_RE.fullmatch(provider):
        return ProviderTarget(
            provider=provider,
            label=_openrouter_provider_label(provider, None),
            kind=f"openrouter[{provider}]",
            key_provider="openrouter",
            default_base_url=OPENROUTER_API_BASE_URL,
        )
    raise HTTPException(
        status_code=400,
        detail=(
            f"Unknown provider {provider!r}: not a built-in kind, a custom provider, "
            "or a provider with a configured route or key"
        ),
    )


def _edited_endpoint_id(
    model_id: str,
    target: ProviderTarget,
    current_adapter,
    base_url: str,
) -> str:
    """Return the endpoint id a config route serves on once edited onto ``target``.

    An edit that keeps the route's registered target and URL keeps its endpoint
    id, and the in-flight accounting under it; any other edit takes the id its
    new target implies, so health learned at one upstream never describes another.
    """
    canonical_url = _canonical_base_url(base_url)
    kind = target.kind
    if _same_upstream_target(target, _upstream_provider(current_adapter)):
        if canonical_url is not None and canonical_url == _canonical_base_url(
            current_adapter.config.base_url
        ):
            return endpoint_id_for_adapter(current_adapter)
        kind = getattr(current_adapter, "registered_kind", None) or kind
    return _make_provider_id(model_id, kind, base_url)


def _same_upstream_target(target: ProviderTarget, current_provider: str) -> bool:
    """Whether *target* is the upstream a route already goes through.

    A pinned OpenRouter route reports its bare pin (``parasail``) while a request
    names it ``openrouter[parasail]``; both resolve to the same adapter kind.
    """
    try:
        current = _target_for_provider(current_provider)
    except HTTPException:
        return False
    if parse_openrouter_kind(target.kind)[0] == "openrouter":
        return target.kind == current.kind
    return target.provider == current.provider


def _openrouter_pin_for_target(target: ProviderTarget) -> str | None:
    base_kind, pinned = parse_openrouter_kind(target.kind)
    if base_kind != "openrouter":
        return None
    return pinned


def _primary_provider_for_target(target: ProviderTarget) -> str:
    base_kind, _pinned = parse_openrouter_kind(target.kind)
    if base_kind == "openrouter":
        return "openrouter"
    return target.provider


def _model_config_provider_for_target(target: ProviderTarget) -> str:
    """Return the provider label to store on ModelConfig for a route target."""
    base_kind, _pinned = parse_openrouter_kind(target.kind)
    if base_kind == "openrouter":
        return "openrouter"
    if base_kind == "openai_compat" and target.provider != base_kind:
        return target.provider
    return base_kind


def _apply_target_adapter_defaults(cfg: dict[str, Any], target: ProviderTarget) -> None:
    cfg["chat_path"] = target.chat_path
    # Derived from the adapter kind, and set by ``_make_adapter`` only for the
    # kinds that have them. ``cfg`` is a copy of another route's config, whose
    # values would otherwise outlive a change of kind: an OpenRouter pin on a
    # Chutes route lists, keys and probes it as OpenRouter.
    cfg["openrouter_pinned_provider"] = None
    cfg["provider_profile"] = None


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
    sort = openrouter_sort.strip() if openrouter_sort else None
    if not sort:
        return None
    if upstream_provider != "openrouter":
        raise HTTPException(
            status_code=422,
            detail="openrouter_sort is only valid when upstream_provider is openrouter",
        )
    if sort not in OPENROUTER_SORT_POLICIES:
        allowed = ", ".join(sorted(OPENROUTER_SORT_POLICIES))
        raise HTTPException(status_code=422, detail=f"openrouter_sort must be one of: {allowed}")
    return sort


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
    # Lazy: provider_definitions imports this module for the target table.
    from serving.servers.routers.admin.provider_definitions import _configured_provider_specs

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


def _openrouter_price_per_million(raw: Any) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        value = Decimal(text) * Decimal("1000000")
    except (InvalidOperation, ValueError):
        return None
    if not value.is_finite() or value < 0:
        return None
    normalized = format(value.normalize(), "f")
    if "." in normalized:
        normalized = normalized.rstrip("0").rstrip(".")
    return normalized or "0"


def _openrouter_endpoint_pricing(endpoint: dict[str, Any]) -> dict[str, str] | None:
    raw_pricing = endpoint.get("pricing")
    if not isinstance(raw_pricing, dict):
        return None

    prompt = _openrouter_price_per_million(raw_pricing.get("prompt"))
    completion = _openrouter_price_per_million(raw_pricing.get("completion"))
    if prompt is None or completion is None:
        return None

    return {
        "prompt": prompt,
        "completion": completion,
        "image": "0",
        "request": "0",
        "input_cache_reads": _openrouter_price_per_million(raw_pricing.get("input_cache_read"))
        or "0",
        "input_cache_writes": _openrouter_price_per_million(raw_pricing.get("input_cache_write"))
        or "0",
    }


def _openrouter_provider_matches(slug: str, provider: str) -> bool:
    if slug == provider:
        return True
    return "/" not in provider and slug.split("/", 1)[0] == provider


def _parse_openrouter_endpoint_pricing(
    payload: dict[str, Any],
    provider: str,
) -> OpenRouterEndpointPricing | None:
    pin = provider.strip().lower()
    if not pin:
        return None

    data = payload.get("data")
    endpoints = data.get("endpoints") if isinstance(data, dict) else None
    if not isinstance(endpoints, list):
        return None

    exact_matches: list[OpenRouterEndpointPricing] = []
    base_matches: list[OpenRouterEndpointPricing] = []
    for endpoint in endpoints:
        if not isinstance(endpoint, dict):
            continue
        slug = _openrouter_endpoint_provider_slug(endpoint)
        if not slug:
            continue
        pricing = _openrouter_endpoint_pricing(endpoint)
        if pricing is None:
            continue
        option = OpenRouterEndpointPricing(provider=slug, pricing=pricing)
        if slug == pin:
            exact_matches.append(option)
        elif _openrouter_provider_matches(slug, pin):
            base_matches.append(option)

    matches = exact_matches or base_matches
    if not matches:
        return None
    return min(
        matches,
        key=lambda option: (
            Decimal(option.pricing["prompt"]) + Decimal(option.pricing["completion"]),
            option.provider,
        ),
    )


def _openrouter_endpoints_url(model_id: str) -> str:
    if not OPENROUTER_MODEL_ID_RE.fullmatch(model_id):
        raise HTTPException(
            status_code=422,
            detail="provider_model_id must be an OpenRouter slug like provider/model",
        )
    encoded_model_id = "/".join(quote(segment, safe="") for segment in model_id.split("/"))
    return f"{OPENROUTER_API_BASE_URL}/models/{encoded_model_id}/endpoints"


async def _fetch_openrouter_endpoint_payload(provider_model_id: str) -> dict[str, Any]:
    model_id = provider_model_id.strip()
    if not model_id:
        raise HTTPException(status_code=422, detail="provider_model_id must not be blank")

    now = time.monotonic()
    cached = OPENROUTER_ENDPOINT_DISCOVERY_CACHE.get(model_id)
    if cached and now - cached[0] < OPENROUTER_ENDPOINT_DISCOVERY_CACHE_TTL_SEC:
        return cached[1]

    url = _openrouter_endpoints_url(model_id)
    timeout = aiohttp.ClientTimeout(total=OPENROUTER_ENDPOINT_DISCOVERY_TIMEOUT_SEC)
    try:
        async with (
            aiohttp.ClientSession(timeout=timeout) as session,
            session.get(
                url,
                headers=openrouter_attribution_headers(),
            ) as response,
        ):
            if response.status >= 400:
                body = await response.text()
                detail = _truncate(body or response.reason or "", 300)
                raise HTTPException(
                    status_code=502,
                    detail=(
                        "OpenRouter provider discovery failed with HTTP "
                        f"{response.status}: {detail}"
                    ),
                )
            payload = await response.json(content_type=None)
    except HTTPException:
        raise
    except (TimeoutError, aiohttp.ClientError) as exc:
        raise HTTPException(
            status_code=502,
            detail=f"OpenRouter provider discovery failed: {_truncate(str(exc) or type(exc).__name__)}",
        ) from exc

    OPENROUTER_ENDPOINT_DISCOVERY_CACHE[model_id] = (now, payload)
    return payload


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


def _route_type(adapter) -> str:
    route_metadata = getattr(adapter.config, "route_metadata", None) or {}
    provider_type = (
        getattr(adapter.config, "provider_type", None)
        or route_metadata.get("provider_type")
        or "on_demand"
    )
    return str(provider_type).strip().lower()


class _BaseUrlNotResolved(HTTPException):
    """A base URL whose host did not resolve: a passing fault, not a bad URL.

    Answered like any other refused URL. Start and the routing refresh keep the
    route's row and try it again (:func:`_retry_in_routing_refresh`,
    :class:`_RoutesNotResolved`), looking the host up at most once a minute
    (:func:`_resolve_base_url_host`). Meanwhile the route serves what it
    served, a config route its models.yaml target at start, and a new runtime
    route waits.
    """


class _PrivateUpstreamRefused(HTTPException):
    """A base URL on a private address while ``ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS`` is off."""


class _RoutesNotResolved(Exception):
    """Stored routes left as they were because their host did not resolve.

    Raised once the rest of the model is applied, so that the routing refresh
    tries the model again.
    """

    def __init__(
        self,
        model_id: str,
        unresolved: list[tuple[str, HTTPException]],
        *,
        nimbus_only: bool = False,
    ) -> None:
        self.nimbus_only = nimbus_only
        routes = ", ".join(f"{route_id!r} ({exc.detail})" for route_id, exc in unresolved)
        super().__init__(f"model {model_id!r} waits for these routes' hosts to resolve: {routes}")


class _StoredRouteUnbuildable(Exception):
    """A stored route that will not build until an administrator changes it."""

    def __init__(self, route_id: str, exc: Exception) -> None:
        reason = exc.detail if isinstance(exc, HTTPException) else "its stored values are not valid"
        super().__init__(
            f"stored route {route_id!r} cannot be built ({reason}). Fix or delete that route first."
        )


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
    view, _ = await _strategy_view(services, op_store, snapshot, strict=False)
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


def _normalize_base_url(base_url: str) -> str:
    cleaned = base_url.strip()
    if not cleaned:
        raise HTTPException(status_code=422, detail="base_url must not be blank")
    if "://" not in cleaned:
        return f"https://{cleaned.lstrip('/')}"
    return cleaned


def reset_unresolved_host_state() -> None:
    """Forget the hosts rebuilds could not resolve (tests)."""
    _UNRESOLVED_HOSTS.clear()


async def _resolve_base_url_host(hostname: str, port: int | None, *, rebuilt: bool) -> list[str]:
    """Return the addresses *hostname* resolves to, or raise :class:`_BaseUrlNotResolved`.

    A rebuild that could not resolve a host does not look it up again for
    ``UNRESOLVED_HOST_RETRY_SEC``: the routing refresh rebuilds a route held
    back by its host every few seconds, and a lookup that times out keeps its
    thread running in the default executor, where inference resolves names
    too. An Admin request always looks the host up, and a lookup that succeeds
    clears it.
    """
    held = _UNRESOLVED_HOSTS.get(hostname)
    if rebuilt and held is not None and time.monotonic() - held[0] < UNRESOLVED_HOST_RETRY_SEC:
        raise _BaseUrlNotResolved(status_code=422, detail=held[1])
    try:
        resolved = await asyncio.wait_for(
            asyncio.to_thread(
                socket.getaddrinfo,
                hostname,
                port,
                type=socket.SOCK_STREAM,
            ),
            timeout=BASE_URL_DNS_TIMEOUT_SEC,
        )
    except (TimeoutError, socket.gaierror) as exc:
        detail = (
            "base_url host resolution timed out"
            if isinstance(exc, TimeoutError)
            else "base_url host could not be resolved"
        )
        if rebuilt:
            now = time.monotonic()
            for host, (failed_at, _detail) in list(_UNRESOLVED_HOSTS.items()):
                if now - failed_at >= UNRESOLVED_HOST_RETRY_SEC:
                    del _UNRESOLVED_HOSTS[host]
            _UNRESOLVED_HOSTS[hostname] = (now, detail)
        raise _BaseUrlNotResolved(status_code=422, detail=detail) from exc
    _UNRESOLVED_HOSTS.pop(hostname, None)
    return [str(result[4][0]) for result in resolved]


#: How a Base URL with a query or fragment is refused, whatever follows the ``?`` or ``#``.
_QUERY_OR_FRAGMENT = "base_url must not include a query or fragment"


def _refuse_query_or_fragment(base_url: str) -> None:
    """Refuse a Base URL that holds a ``?`` or ``#``, whether or not anything follows it.

    :func:`_validate_base_url` refuses a query or fragment only when it holds
    something, so ``http://h/v1?`` passes it, and the path the gateway appends
    would land in the query: a route would post to ``/v1?/chat/completions``,
    a request for ``/v1``. After ``http://h/v1#`` the appended path would not
    be sent at all. A Base URL needs neither character, so either one is
    refused, with one message, before the host is looked up.

    Only where an administrator saves or checks a route's or a provider's Base
    URL. Boot, the routing refresh and a restore build a stored route with
    :func:`_validate_base_url` alone, so a route saved with a bare ``?`` or
    ``#`` before this rule keeps loading rather than drop out on a deploy.

    Raises:
        HTTPException: 422 for a Base URL holding ``?`` or ``#``.
    """
    if "?" in base_url or "#" in base_url:
        raise HTTPException(status_code=422, detail=_QUERY_OR_FRAGMENT)


async def _validate_base_url(base_url: str, *, rebuilt: bool = False) -> str:
    """Return *base_url* normalized, or raise ``HTTPException`` (422) for a refused URL.

    ``rebuilt`` checks a route this process rebuilds from its stored row, at
    start or in the routing refresh: one the deployment already serves. It is
    not refused for a private or loopback address while
    ``ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS`` is off, since the switch governs
    what Admin accepts and probes, and a route saved before it was turned off
    keeps serving. An Admin request is checked as a new route is, even one
    that brings a stored route back. A cloud metadata address is refused for
    every route.
    """
    cleaned = _normalize_base_url(base_url)
    try:
        parsed = urlparse(cleaned)
        _ = parsed.port  # Validate malformed and out-of-range ports before DNS.
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="base_url must be a valid URL") from exc
    if not parsed.netloc or not parsed.hostname:
        raise HTTPException(status_code=422, detail="base_url must include a host")
    if parsed.username or parsed.password:
        raise HTTPException(status_code=422, detail="base_url must not include credentials")
    if parsed.query or parsed.fragment:
        raise HTTPException(status_code=422, detail=_QUERY_OR_FRAGMENT)

    if parsed.scheme not in {"http", "https"}:
        raise HTTPException(status_code=422, detail="base_url must use http or https")

    # Admins are trusted to point a route at any upstream, plain-http and
    # private hosts included (self-hosted engines, on-prem gateways). Cloud
    # instance metadata endpoints are refused in every spelling, IPv4 carried
    # in IPv6 included: no inference upstream lives there, and they hand out
    # the host's own credentials. A deployment may also refuse private and
    # loopback hosts (ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS=0, see
    # serving.utils.admin_upstreams). This check gives the admin a clear
    # error; the connection itself is guarded again at connect time, since the
    # name may resolve differently.
    hostname = parsed.hostname.rstrip(".").lower()
    if is_metadata_hostname(hostname):
        raise HTTPException(status_code=422, detail="base_url host is not allowed")

    try:
        addresses = [str(parse_ip(hostname))]
    except ValueError:
        addresses = await _resolve_base_url_host(hostname, parsed.port, rebuilt=rebuilt)

    for address in addresses:
        refusal = upstream_refusal(address)
        if refusal == "invalid":
            raise HTTPException(
                status_code=422,
                detail="base_url host resolved to an invalid address",
            )
        if refusal == "metadata":
            raise HTTPException(status_code=422, detail="base_url host is not allowed")
        if refusal == "private" and not rebuilt:
            raise _PrivateUpstreamRefused(
                status_code=422,
                detail="base_url host is a private, loopback or link-local address, which this "
                "deployment does not allow (ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS)",
            )
    return cleaned


def _default_base_url_host(target: ProviderTarget) -> str | None:
    if not target.default_base_url:
        return None
    parsed = urlparse(target.default_base_url)
    return parsed.hostname.rstrip(".").lower() if parsed.hostname else None


def _validate_base_url_for_target(target: ProviderTarget, base_url: str) -> None:
    hostname = urlparse(base_url).hostname
    if hostname is None:
        return
    normalized_host = hostname.rstrip(".").lower()
    expected_host = _default_base_url_host(target)
    if expected_host and normalized_host == expected_host:
        return

    target_provider = _primary_provider_for_target(target)
    for other in PROVIDER_TARGETS.values():
        other_provider = _primary_provider_for_target(other)
        if other_provider == target_provider:
            continue
        if normalized_host == _default_base_url_host(other):
            raise HTTPException(
                status_code=422,
                detail=(
                    f"base_url host belongs to provider {other_provider!r}, not {target_provider!r}"
                ),
            )


def _refuse_openrouter_pin_elsewhere(target: ProviderTarget, base_url: str) -> None:
    """Refuse a route read as an OpenRouter pin for want of a provider, if it goes elsewhere.

    :func:`_target_for_provider` reads a name no provider here has as
    ``openrouter[<name>]``, an OpenRouter route pinned to that name, which
    sends this deployment's OpenRouter keys. So it reads a custom provider's
    route on a process that has not loaded the definition, or once the
    definition is gone. Such a route goes to OpenRouter's API host only
    (``https``, its own port), whatever the path, and fails closed anywhere
    else: refused at save, Verify and edit, and left out, with the reason
    logged, at boot and by the routing refresh.

    A pin named as one, ``openrouter[<slug>]`` or a built-in pin such as
    ``deepinfra`` and ``parasail``, is not refused here: an administrator chose
    OpenRouter, and its Base URL, an OpenRouter proxy say, passes the host
    checks and the new-host confirmation any route's does.

    Raises:
        HTTPException: 422 naming the provider and where *base_url* points.
    """
    pin = _openrouter_pin_for_target(target)
    if pin is None or target.provider != pin or pin in PROVIDER_TARGETS:
        return
    allowed = _url_origin(OPENROUTER_API_BASE_URL)
    origin = _url_origin(base_url)
    if allowed is not None and origin == allowed:
        return
    where = _origin_text(origin) if origin is not None else repr(base_url)
    openrouter = _origin_text(allowed) if allowed is not None else OPENROUTER_API_BASE_URL
    raise HTTPException(
        status_code=422,
        detail=(
            f"No provider named {pin!r} is defined here, so this route would be an OpenRouter "
            f"route pinned to {pin!r}, which sends this deployment's OpenRouter keys and goes "
            f"only to {openrouter}, not {where}. Create the provider first."
        ),
    )


# Fields that describe the *server behind* a route rather than the route's
# policy, and so must never ride a clone to a different endpoint. Both admin
# paths build a new config by cloning an existing route's and overriding a fixed
# set of fields; anything not in that override set is inherited silently.
#
# ``null_cache_details_means_miss`` is a probe result -- "this endpoint was
# started with sglang's --enable-cache-report, so its null details block is a
# measured miss". On the models that carry it the licensed sglang route is the
# first one, i.e. the clone template for every fallback an admin adds, so
# inheriting it is precisely how an unprobed OpenRouter/Chutes endpoint would
# begin recording fabricated measured misses. Dropped here so the default is
# "unlicensed"; the update path re-applies it only when the route still points
# at the same endpoint.
_UNCLONEABLE_ENDPOINT_FACTS = ("null_cache_details_means_miss",)


def _config_to_dict(config: Any, *, strip_route_capabilities: bool = False) -> dict[str, Any]:
    if is_dataclass(config):
        values = asdict(config)
        # ``asdict`` recursively converts PricingSchedule into its internal
        # dataclass shape, which ModelConfig does not accept as config input.
        values["pricing_schedule"] = getattr(config, "pricing_schedule", None)
    else:
        values = {}
        for field in fields(ModelConfig):
            if hasattr(config, field.name):
                values[field.name] = getattr(config, field.name)
    for name in _UNCLONEABLE_ENDPOINT_FACTS:
        values.pop(name, None)
    if strip_route_capabilities:
        # Whether another endpoint takes stream_options is unknown. Whether the
        # model reasons out of sight (``hides_reasoning``) is kept: a route the
        # admin adds serves the same model, and without it a stream cut off
        # there would be billed for its visible text alone.
        values.pop("include_usage_in_stream", None)
    return values


def _canonical_base_url(base_url: str | None) -> str | None:
    """Normalize a base URL down to what actually decides the upstream request.

    Adapters do ``base_url.rstrip("/")`` before appending the chat path, and
    scheme and host are case-insensitive, so two spellings that build the same
    request must compare equal -- otherwise a credential-only edit that happens
    to add or drop a trailing slash reads as a repointing and silently revokes
    an endpoint fact the route is still entitled to.

    Everything else has to survive, because the adapter sends the base URL
    verbatim: ``urlsplit`` (not ``urlparse``) so an RFC 3986 ``;params`` segment
    stays part of the path -- ``/v1;blue`` and ``/v1;green`` build different
    requests and must not collapse together.

    Returns ``None`` for anything that cannot be canonicalized -- no input, or a
    ``?``/``#`` the adapter would carry into the request path. ``None`` never
    compares equal, so an unresolvable spelling drops the fact rather than
    risking carrying it to a different endpoint.
    """
    if not base_url:
        return None
    cleaned = base_url.strip()
    if "?" in cleaned or "#" in cleaned:
        # An administrator can no longer save either, but a route stored
        # before that rule may carry the empty `?`/`#` form, which
        # _validate_base_url lets through. urlsplit drops the bare separator
        # while the adapter keeps it, which would make two different request
        # paths look identical.
        return None
    try:
        parts = urlsplit(cleaned)
        port = parts.port
    except ValueError:
        return None
    if not parts.scheme:
        return cleaned.rstrip("/")
    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower()
    if (scheme, port) in {("https", 443), ("http", 80)}:
        netloc = netloc.rsplit(":", 1)[0]
    return urlunsplit((scheme, netloc, parts.path.rstrip("/"), "", ""))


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
    # Lazy: provider_definitions imports this module for the target table.
    from serving.servers.routers.admin.provider_definitions import (
        _config_managed_provider_names,
        _configured_provider_specs,
        config_route_provider_labels,
    )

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
    # Every route/candidate/model install resolves its key material here, so this is
    # where a provider's tier declarations get loaded before its adapter registers.
    # A live install can be the first time this process hears of a provider — it
    # need not appear in models.yaml or in a persisted route — and registration can
    # only reconcile against what is cached, so without this the new pool would hand
    # that provider's reserved keys to every tier until the next restart.
    await dynamic_keys.load_min_role_declarations_for_provider(op_store, key_provider)

    if api_key_id is None:
        keys = await _active_env_keys_for_provider(op_store, key_provider)
        try:
            db_keys = await op_store.list_provider_keys_full(key_provider)
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail=f"Failed to load provider keys for {key_provider}: {exc}",
            ) from exc
        for key in db_keys:
            dynamic_keys.mark_db_key_for_provider(key_provider, key)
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
    # A disabled key is no key material for a new or edited route. A stored
    # route being restored keeps its binding instead, and its builder takes the
    # key out of the pool (_withhold_disabled_keys). Judged by value, as the
    # pools are reconciled: a credential another active row holds keeps serving.
    if not restoring and raw_key not in await _active_db_keys(op_store, key_provider):
        raise HTTPException(status_code=409, detail="Provider key is disabled")
    dynamic_keys.mark_db_key_for_provider(key_provider, raw_key)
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
    """Return a route's models.yaml provider label, if it was relabelled.

    Only the registry's ``provider:`` relabelling makes ``config.provider``
    diverge from the pinned ``upstream_provider``, so that divergence is what
    distinguishes an analytics label from an ordinary provider — including a
    route whose upstream an admin has overridden, where the two stay equal.

    The pinned value is compared in its bare form: an OpenRouter-pinned route
    stores ``openrouter[parasail]`` against a ``openrouter`` provider, and
    reading that as a label would pin the provider on later retargets.
    """
    config = getattr(adapter, "config", None)
    label = str(getattr(config, "provider", "") or "")
    route_metadata = getattr(config, "route_metadata", None) or {}
    pinned = str(route_metadata.get("upstream_provider") or "")
    if not label or not pinned:
        return None
    try:
        base_pinned, _pin = parse_openrouter_kind(pinned)
    except ValueError:
        base_pinned = pinned
    return label if label != base_pinned else None


def _preserve_route_semantics(
    cfg: dict[str, Any],
    *,
    current_adapter,
    upstream_provider: str,
    route_id: str,
) -> None:
    route_metadata = dict(cfg.get("route_metadata") or {})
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
    value = float(weight)
    if not math.isfinite(value) or value <= 0:
        raise HTTPException(status_code=422, detail="weight must be a positive finite number")
    return value


def _normalize_runtime_model_pricing(raw: Any) -> dict[str, str]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError) as exc:
            raise ValueError("runtime model pricing must be a JSON object") from exc
    if not isinstance(raw, dict):
        raise ValueError("runtime model pricing is required")

    required_keys = ("prompt", "completion")
    missing = [key for key in required_keys if key not in raw]
    if missing:
        raise ValueError(f"runtime model pricing missing: {', '.join(missing)}")

    pricing: dict[str, str] = {}
    for key, value in raw.items():
        key_text = str(key).strip()
        value_text = str(value).strip()
        if not key_text:
            raise ValueError("runtime model pricing keys must not be blank")
        try:
            parsed = float(value_text)
        except ValueError as exc:
            raise ValueError(f"runtime model pricing.{key_text} must be numeric") from exc
        if not math.isfinite(parsed) or parsed < 0:
            raise ValueError(
                f"runtime model pricing.{key_text} must be a non-negative finite number"
            )
        pricing[key_text] = value_text
    return pricing


# route_metadata flag on a runtime route whose context window, output cap, input
# modalities and tool support were declared when its model was created. A
# runtime model created before they could be declared has no flag: it keeps
# ModelConfig's defaults and its rows keep NULL, so a default is never written
# back as if somebody had declared it.
_DECLARED_CAPABILITIES = "declared_capabilities"


def _normalize_runtime_model_capabilities(raw: Any) -> dict[str, Any] | None:
    """Return a runtime model's declared capabilities, or None if none were declared."""
    if raw is None:
        return None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError) as exc:
            raise ValueError("runtime model capabilities must be a JSON object") from exc
    return RuntimeModelCapabilities.model_validate(raw).model_dump(exclude_none=True)


# route_metadata key holding what a route had before an admin capability
# override: its models.yaml values or the ones it was created with. It travels
# with the config, so a route rebuilt from an overridden config (a target edit)
# still knows what resetting the override returns it to.
_CAPABILITY_BASELINE = "capability_baseline"
# route_metadata key holding, beside the baseline, whether the route's own
# context window and output limit were declared (ModelConfig.token_limits_declared).
# An override's are, since the admin states them; resetting it returns the route
# to its own.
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


def _capability_config_fields(
    capabilities: dict[str, Any], *, declared: bool = True
) -> dict[str, Any]:
    """The ``ModelConfig`` fields a route declared with ``capabilities`` is built with.

    A declaration without an effort map -- every one stored before the field
    existed -- builds a route with none, which is what such a route always had.
    ``declared=False`` for values nobody declared for this route (another
    route's baseline): its token limits are then not declared either
    (``ModelConfig.token_limits_declared``).
    """
    return {
        "context_length": capabilities["context_length"],
        "max_output_length": capabilities["max_output_length"],
        "token_limits_declared": declared,
        "input_modalities": capabilities["input_modalities"],
        "supports_tools": capabilities["supports_tools"],
        EFFORT_MAP_FIELD: read_effort_map(capabilities.get(EFFORT_MAP_FIELD)),
    }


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


def _capability_overrides_by_model(
    rows: Collection[Any],
) -> dict[str, dict[str, dict[str, Any]]]:
    """Return stored capability overrides as ``{model id: {route id: capabilities}}``.

    A row that no longer validates is skipped with a warning, so its route
    keeps its baseline.
    """
    by_model: dict[str, dict[str, dict[str, Any]]] = {}
    for row in rows:
        try:
            capabilities = _normalize_runtime_model_capabilities(row["capabilities"])
        except ValueError as exc:
            logger.warning(
                "Ignoring invalid capability override for model=%s route_id=%s: %s",
                row.get("model_id"),
                row.get("route_id"),
                exc,
            )
            continue
        if capabilities is not None:
            by_model.setdefault(str(row["model_id"]), {})[str(row["route_id"])] = capabilities
    return by_model


async def sync_route_capability_overrides(
    services,
    op_store,
    model_id: str | None = None,
) -> None:
    """Load admin capability overrides from the store and apply them to live routes.

    The one path from stored overrides to the routes this process serves: boot
    runs it for every model, an admin edit for the model it changed. A periodic
    run would bring other processes along; with one process it is not needed.
    A row that no longer validates is skipped with a warning, so its route
    keeps its baseline. A row naming no route this process serves is reported
    too, since nothing else shows it: a models.yaml port or URL change re-mints
    a route's id, and the console lists routes, not rows.
    """
    rows = (
        await op_store.list_all_route_capability_overrides()
        if model_id is None
        else await op_store.list_route_capability_overrides_for_model(model_id)
    )
    by_model = _capability_overrides_by_model(rows)

    served: dict[str, set[str]] = {}
    model_ids = list(services.router.routes) if model_id is None else [model_id]
    for target_model_id in model_ids:
        route = services.router.routes.get(target_model_id)
        if route is None or not _is_canonical_model(target_model_id, route):
            continue
        # A config route deleted from this deployment keeps its override for
        # the restore that brings it back: it is listed with it, and its row
        # is not reported as naming no route.
        entries = _raw_route_entries(route) + _removed_baseline_entries(route)
        setattr(route, CAPABILITY_OVERRIDES_ATTR, by_model.get(target_model_id, {}))
        _apply_capability_overrides(route, entries)
        served[target_model_id] = {
            _route_id_for_entry(adapter, endpoint_id) for adapter, _weight, endpoint_id in entries
        }

    for orphan_model_id, overrides in by_model.items():
        for route_id in sorted(overrides.keys() - served.get(orphan_model_id, set())):
            logger.warning(
                "Capability override for model=%s route_id=%s names no route this "
                "gateway serves; it is not applied",
                orphan_model_id,
                route_id,
                extra={
                    "event": "route_capability_override_orphaned",
                    "model_id": orphan_model_id,
                    "route_id": route_id,
                },
            )


def _stored_capabilities(row: dict[str, Any]) -> dict[str, Any] | None:
    """Return the capabilities a stored runtime route declared, or None to restore without.

    A stored value that no longer validates (edited by hand, or written by a
    build that allowed more) restores the route as undeclared rather than
    dropping it, and is left in place: the store never overwrites a stored
    declaration with NULL, so nobody's value is replaced by a default.
    """
    try:
        return _normalize_runtime_model_capabilities(row.get("capabilities"))
    except ValueError as exc:
        logger.warning(
            "Ignoring invalid stored capabilities for model=%s route_id=%s; "
            "restoring the route without them: %s",
            row.get("model_id"),
            row.get("route_id"),
            exc,
        )
        return None


def _jsonb_value(raw: Any) -> Any:
    """Decode a JSONB column read back without a codec, which asyncpg returns as text."""
    return json.loads(raw) if isinstance(raw, str) else raw


def _candidate_restore_sort_key(row: dict[str, Any]) -> tuple[str, bool, str]:
    try:
        _normalize_runtime_model_pricing(row.get("pricing"))
        missing_runtime_pricing = False
    except ValueError:
        missing_runtime_pricing = True
    return (
        str(row["model_id"]),
        missing_runtime_pricing,
        str(row["route_id"]),
    )


def _validate_create_route_type_for_provider(route_type: str, upstream_provider: str) -> None:
    target = _target_for_provider(upstream_provider)
    provider = _primary_provider_for_target(target)
    allowed = _route_type_policy().get(provider)
    if allowed is None or route_type in allowed:
        return
    allowed_text = ", ".join(sorted(allowed))
    raise HTTPException(
        status_code=422,
        detail=f"{provider} can only be added as {allowed_text}",
    )


def _validate_resource_route_target(route_type: str, target: ProviderTarget) -> None:
    if route_type != "concurrency" or _primary_provider_for_target(target) != "openrouter":
        return
    _base_kind, pinned = parse_openrouter_kind(target.kind)
    if pinned:
        return
    raise HTTPException(
        status_code=422,
        detail="openrouter concurrency routes require openrouter_provider",
    )


def _validate_route_type_for_strategy(
    route_type: str, strategy: str, *, admission: str | None = None, nimbus_routewise: bool = False
) -> None:
    if route_type not in RESOURCE_ROUTE_TYPES:
        return
    if admission == "nimbus":
        raise HTTPException(
            status_code=422, detail=f"Nimbus admission routes cannot use {route_type}"
        )
    if strategy == "routewise" or (strategy == "nimbus" and nimbus_routewise):
        return
    if strategy == "nimbus":
        raise HTTPException(
            status_code=422,
            detail=(
                f"{route_type} routes on a nimbus model require RouteWise on its remote pool "
                "(router_params.routewise)"
            ),
        )
    raise HTTPException(
        status_code=422,
        detail=f"{route_type} routes require routewise strategy (or nimbus with router_params.routewise)",
    )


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
    config = adapter.config
    admission = config.admission
    _validate_route_type_for_strategy(
        _route_type(adapter), strategy, admission=admission, nimbus_routewise=nimbus_routewise
    )
    if strategy != "nimbus":
        return
    self_hosted = is_local_endpoint(config.base_url, deployment_type=config.deployment_type)
    if self_hosted and admission != "nimbus":
        raise HTTPException(
            status_code=422,
            detail="A self-hosted route on a Nimbus model must declare Nimbus admission in the catalog",
        )
    if not self_hosted and admission == "nimbus":
        raise HTTPException(
            status_code=422, detail="Nimbus admission requires a self-hosted engine"
        )
    if admission == "nimbus":
        modalities = set(getattr(config, "input_modalities", None) or ["text"])
        if modalities - {"text"}:
            raise HTTPException(
                status_code=422, detail="Nimbus admission routes only support text input"
            )


def _validate_hidden_reasoning(adapter) -> None:
    """Refuse a route that would hide its reasoning without asking for stream usage.

    A route the editor adds keeps the model's ``hides_reasoning``, and a route it
    moves keeps its own, but neither keeps ``include_usage_in_stream``
    (:func:`_config_to_dict`): whether another endpoint takes ``stream_options``
    is unknown, so the new provider's default applies. Where that default asks
    for no usage, a stream that runs to its end would be billed for its visible
    text alone, less than one cut off before its end. The model catalog refuses
    the same declaration (``registry._check_route``), with the same reason, and
    only the catalog can declare the flag. An adapter that is not
    OpenAI-compatible reads its reasoning from the stream and ignores the flag.
    """
    if getattr(adapter.config, "hides_reasoning", False) is not True:
        return
    if not isinstance(adapter, OpenAICompatAdapter) or adapter_asks_for_stream_usage(adapter):
        return
    raise HTTPException(
        status_code=422,
        detail=(
            f"{HIDES_REASONING_NEEDS_STREAM_USAGE}. This route keeps hides_reasoning from the "
            "model catalog, and the route editor cannot set include_usage_in_stream: declare "
            "the route in the model catalog instead"
        ),
    )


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


def _set_route_entries(services, route, entries: list[tuple[object, float, str]]) -> None:
    total_weight = sum(float(weight) for _adapter, weight, _endpoint_id in entries)
    if total_weight <= 0:
        raise HTTPException(status_code=400, detail="cannot zero all routes for model")
    _apply_capability_overrides(route, entries)

    def mutate() -> None:
        route.raw_adapters = list(entries)
        route.adapters = [
            (adapter, float(weight) / total_weight) for adapter, weight, _endpoint_id in entries
        ]

    _mutate_router_routes(services, mutate)


def _replace_route_entries(
    services,
    route,
    entries: list[tuple[object, float, str]],
    *,
    rollback: Callable[[], None] | None = None,
    refresh: bool = True,
) -> None:
    """Replace route entries and restore the prior snapshot if refresh fails.

    A caller that published other routing state with the entries (a route
    state, a weight override) passes ``rollback`` to undo it. It runs before
    the prior snapshot is rebuilt, so RouteWise is rebuilt from what is
    actually restored rather than from a mix of the two.
    """
    previous_entries = _raw_route_entries(route)
    _set_route_entries(services, route, entries)
    if not refresh:
        # Its successor already bound the staged entries. Do not let the
        # retiring RouteWise owner discover a new local probe target.
        return
    try:
        _rebuild_routewise_routers(services)
    except BaseException:
        if rollback is not None:
            rollback()
        _set_route_entries(services, route, previous_entries)
        try:
            _rebuild_routewise_routers(services)
        except Exception:
            logger.error(
                "Failed to refresh RouteWise after restoring route table",
                exc_info=True,
            )
        raise


def _sends_no_key(adapter: Any) -> bool:
    """Whether a route's *adapter* holds no key at all: no key pool and no configured key.

    An adapter with a pool sends one of the pool's keys, or refuses while the
    pool is empty; one with a configured key sends that.
    """
    return getattr(adapter, "_key_pool", None) is None and not _route_secrets(adapter)


def _joins_provider_keys(adapter: Any) -> bool:
    """Whether a runtime route's *adapter* registers for its provider's keys.

    One with a key pool does, so the keys added, disabled and re-tiered on the
    Keys tab reach it. So does one that holds no key at all: a route to a
    custom provider added without one (``_serves_without_keys``), which the
    first key added for that provider promotes to a pool
    (``dynamic_keys.add_key_to_provider``) instead of it going on sending none.
    """
    engine = _nimbus_engine(adapter)
    if engine and not engine["api_key_id"]:
        return False
    if getattr(adapter, "_key_pool", None) is not None:
        return True
    return callable(getattr(adapter, "add_runtime_key", None)) and _sends_no_key(adapter)


def _register_route_keys(item: PreparedRouteCandidate | PreparedRouteUpdate) -> bool:
    """Register a route's adapter for its provider's keys, if it takes them; whether it did.

    A route built with no key at all serves a custom provider recorded as
    taking none (:func:`_resolve_key_material`), and is registered as such: the
    routing refresh stops it sending requests without a key once its provider
    no longer serves without one (``dynamic_keys.reconcile_db_keys``).
    """
    if not _joins_provider_keys(item.adapter):
        return False
    dynamic_keys.register_adapter_for_provider(
        item.key_provider,
        item.adapter,
        allow_db_key_injection=item.api_key_id is None,
        api_key_id=item.api_key_id,
        serves_without_key=_sends_no_key(item.adapter),
    )
    return True


def _unregister_dynamic_adapter(adapter: Any) -> None:
    if not _joins_provider_keys(adapter):
        return
    try:
        key_provider = _target_for_provider(_upstream_provider(adapter)).key_provider
    except HTTPException:
        key_provider = str(adapter.config.provider)
    dynamic_keys.unregister_adapter_for_provider(key_provider, adapter)


def _unregister_replaced_dynamic_adapter(route, adapter: Any) -> None:
    """Unregister an adapter unless the immutable YAML baseline retains it."""
    baseline_entries = getattr(route, BASELINE_ENTRIES_ATTR, None) or []
    if any(baseline_adapter is adapter for baseline_adapter, _weight, _id in baseline_entries):
        return
    _unregister_dynamic_adapter(adapter)


def _install_route_update(services, update: PreparedRouteUpdate) -> None:
    _baseline_route_entries(update.route)
    entries = _raw_route_entries(update.route)
    index = _route_index_for_id(entries, update.route_id)
    old_adapter, raw_weight, _old_endpoint_id = entries[index]
    entries[index] = (update.adapter, float(raw_weight), update.endpoint_id)

    dynamic_keys.register_known_provider(update.key_provider)
    registered = _register_route_keys(update)

    try:
        _replace_route_entries(services, update.route, entries)
    except BaseException:
        if registered:
            dynamic_keys.unregister_adapter_for_provider(update.key_provider, update.adapter)
        raise
    _unregister_replaced_dynamic_adapter(update.route, old_adapter)


def _install_route_restore(services, route, route_id: str) -> tuple[object, float, str]:
    baseline_entries = _baseline_route_entries(route)
    current_entries = _raw_route_entries(route)
    current_index = _route_index_for_id(current_entries, route_id)
    baseline_index = _route_index_for_id(baseline_entries, route_id)
    baseline_adapter, baseline_weight, baseline_endpoint_id = baseline_entries[baseline_index]
    current_entries[current_index] = (
        baseline_adapter,
        float(baseline_weight),
        baseline_endpoint_id,
    )

    current_adapter = _raw_route_entries(route)[current_index][0]
    _replace_route_entries(services, route, current_entries)
    _unregister_replaced_dynamic_adapter(route, current_adapter)
    return baseline_adapter, float(baseline_weight), baseline_endpoint_id


def _install_route_candidate(services, candidate: PreparedRouteCandidate) -> None:
    _baseline_route_entries(candidate.route)
    entries = _raw_route_entries(candidate.route)
    _ensure_route_id_available(
        _identity_entries(candidate.route), candidate.route_id, candidate.endpoint_id
    )
    entries.append((candidate.adapter, candidate.weight, candidate.endpoint_id))

    dynamic_keys.register_known_provider(candidate.key_provider)
    registered = _register_route_keys(candidate)

    try:
        _replace_route_entries(services, candidate.route, entries)
    except BaseException:
        if registered:
            dynamic_keys.unregister_adapter_for_provider(candidate.key_provider, candidate.adapter)
        raise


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


def _candidate_row_serves(row: Mapping[str, Any], entry: tuple[object, float, str]) -> bool:
    """Whether a live route already serves this stored runtime route row, weight included.

    A route that does keeps its adapter through a reconcile: its key pool, the
    key it resolved and its endpoint stay as they are.
    """
    adapter, weight, endpoint_id = entry
    try:
        declared = _normalize_runtime_model_capabilities(row.get("capabilities"))
    except ValueError:
        declared = None
    return (
        _is_runtime_candidate(adapter)
        and _candidate_row_describes(dict(row), adapter, endpoint_id)
        and _built_for_row_target(row, adapter)
        and str(row["route_type"]) == _route_type(adapter)
        and float(row["weight"]) == float(weight)
        and declared == _declared_capabilities(adapter)
    )


def _built_for_row_target(row: Mapping[str, Any], adapter: Any) -> bool:
    """Whether *adapter* is of the kind its row's provider names now, and may go where it points.

    A process that read the provider before it had loaded the provider's
    definition built another kind: an OpenRouter pin, which sends OpenRouter's
    keys. Such a route is not kept but rebuilt from its row, and one whose
    target refuses its Base URL (:func:`_refuse_openrouter_pin_elsewhere`) is
    left out. So is a route whose custom provider's definition is gone. An
    adapter built outside the registry, which records no kind, is judged by its
    row alone.
    """
    try:
        target = _target_for_provider(str(row["provider"]))
        _refuse_openrouter_pin_elsewhere(target, str(row["base_url"]))
    except HTTPException:
        return False
    registered_kind = getattr(adapter, "registered_kind", None)
    return registered_kind is None or registered_kind == target.kind


def _override_row_key(row: Mapping[str, Any]) -> tuple[Any, ...]:
    """Return what a stored config route override row says, in one comparable value."""

    def limit(value: Any) -> int | None:
        return None if value is None else int(value)

    return (
        str(row["provider"]),
        row.get("openrouter_sort") or None,
        str(row["base_url"]),
        row.get("api_key_id") or None,
        str(row["provider_model_id"]),
        limit(row.get("quota_limit")),
        limit(row.get("concurrency_limit")),
        row.get("deployment_type") or None,
        bool(row.get("deployment_type_inferred", False)),
    )


def _remember_override_row(adapter: Any, row: Mapping[str, Any]) -> None:
    """Record on a config route's adapter the stored override row it serves."""
    setattr(adapter, OVERRIDE_ROW_ATTR, _override_row_key(row))


def _put_weight_override_snapshot(
    services,
    model_id: str,
    endpoint_id: str,
    weight: float | None,
) -> None:
    """Set an endpoint's in-memory weight override, or clear it for None."""
    if weight is None:
        _clear_weight_override_snapshot(services, model_id, endpoint_id)
        return
    resolver = getattr(services, "weight_override_resolver", None)
    set_override = getattr(resolver, "set_override", None)
    if callable(set_override):
        set_override(model_id, endpoint_id, weight)


def _stage_weight_override_move(
    services,
    model_id: str,
    old_endpoint_id: str,
    new_endpoint_id: str,
) -> Callable[[], None]:
    """Give a moving route's new endpoint id its weight override; return the undo.

    Staged before the route table is swapped, so the RouteWise rebuild that
    publishes the moved route already reads its weight: an override of 0 keeps
    it out of the candidates, as the database and the console say. The old id
    keeps its override until the caller clears it once the swap stands.
    """
    resolver = getattr(services, "weight_override_resolver", None)
    get_snapshot = getattr(resolver, "get_snapshot_for_model", None)
    if old_endpoint_id == new_endpoint_id or not callable(get_snapshot):
        return lambda: None
    snapshot = get_snapshot(model_id)
    displaced = snapshot.get(new_endpoint_id)
    _put_weight_override_snapshot(
        services, model_id, new_endpoint_id, snapshot.get(old_endpoint_id)
    )
    return lambda: _put_weight_override_snapshot(services, model_id, new_endpoint_id, displaced)


def _set_route_limits_in_place(
    services,
    adapter: Any,
    *,
    quota_limit: int | None,
    concurrency_limit: int | None,
) -> None:
    """Change a live runtime route's quota or concurrency limit, keeping its adapter.

    RouteWise reads the limits when it builds its candidates, so it is rebuilt;
    a failed rebuild puts the old limits back.
    """
    old_quota = getattr(adapter.config, "quota", None)
    old_concurrency = getattr(adapter.config, "concurrency", None)
    quota = old_quota if quota_limit is None else {**(old_quota or {}), "limit": quota_limit}
    concurrency = (
        old_concurrency
        if concurrency_limit is None
        else {**(old_concurrency or {}), "limit": concurrency_limit}
    )

    def set_limits(quota_value: Any, concurrency_value: Any) -> None:
        def mutate() -> None:
            adapter.config.quota = quota_value
            adapter.config.concurrency = concurrency_value

        _mutate_router_routes(services, mutate)

    set_limits(quota, concurrency)
    try:
        _rebuild_routewise_routers(services)
    except BaseException:
        set_limits(old_quota, old_concurrency)
        try:
            _rebuild_routewise_routers(services)
        except Exception:
            logger.error(
                "Failed to refresh RouteWise after restoring a route's limits",
                exc_info=True,
            )
        raise


def _install_route_candidate_edit(services, edit: PreparedRouteCandidateEdit) -> None:
    """Swap an edited runtime route in at its position, keeping its raw weight."""
    candidate = edit.candidate
    entries = _raw_route_entries(edit.route)
    index = _route_index_for_id(entries, edit.route_id)
    old_adapter, raw_weight, _old_endpoint_id = entries[index]
    if edit.is_stale(edit.route, old_adapter):
        raise HTTPException(status_code=409, detail="provider route changed during verification")
    if edit.in_place:
        _set_route_limits_in_place(
            services,
            old_adapter,
            quota_limit=candidate.quota_limit,
            concurrency_limit=candidate.concurrency_limit,
        )
        return
    _ensure_route_id_available(
        _identity_entries(edit.route),
        candidate.route_id,
        candidate.endpoint_id,
        replacing_route_id=edit.route_id,
    )
    entries[index] = (candidate.adapter, float(raw_weight), candidate.endpoint_id)

    dynamic_keys.register_known_provider(candidate.key_provider)
    registered = _register_route_keys(candidate)

    undo_weight = _stage_weight_override_move(
        services,
        edit.model_id,
        edit.old_endpoint_id,
        candidate.endpoint_id,
    )
    try:
        _replace_route_entries(services, edit.route, entries)
    except BaseException:
        undo_weight()
        if registered:
            dynamic_keys.unregister_adapter_for_provider(candidate.key_provider, candidate.adapter)
        raise
    _unregister_replaced_dynamic_adapter(edit.route, old_adapter)
    if edit.old_endpoint_id != candidate.endpoint_id:
        _clear_weight_override_snapshot(services, edit.model_id, edit.old_endpoint_id)


def _install_provider_route_model(
    services,
    candidate: PreparedRouteCandidate,
    *,
    required_role: str = DEFAULT_RUNTIME_MODEL_REQUIRED_ROLE,
    published: bool = True,
) -> None:
    model_id = candidate.adapter.config.id
    if _model_exists(services, model_id):
        raise HTTPException(status_code=409, detail=f"Model already exists: {model_id}")

    registered = False
    try:
        _mutate_router_routes(
            services,
            lambda: services.router.register_route(
                model_id,
                [(candidate.adapter, candidate.weight)],
                required_role=required_role,
                published=published,
            ),
        )
        registered = True
        route = services.router.routes[model_id]
        setattr(route, BASELINE_ENTRIES_ATTR, [])
        candidate.route = route

        dynamic_keys.register_known_provider(candidate.key_provider)
        _register_route_keys(candidate)

        if published:
            _rebuild_routewise_routers(services)
    except Exception:
        if registered:
            _discard_provider_route_model_install(services, candidate)
        raise


def _publish_provider_route_model(
    services: AppServices,
    candidate: PreparedRouteCandidate,
    *,
    active_router: Any | None = None,
) -> None:
    """Make a staged runtime model selectable after its strategy commits."""
    model_id = candidate.adapter.config.id

    def publish() -> None:
        route = services.router.routes.get(model_id)
        if route is None or route is not candidate.route:
            raise RuntimeError(f"staged runtime model disappeared before publish: {model_id}")
        route.published = True

    _mutate_router_routes(services, publish)
    try:
        attach_route_table = getattr(active_router, "attach_route_table", None)
        if callable(attach_route_table):
            attach_route_table(services.router)
        _rebuild_routewise_routers(services)
    except BaseException:
        _mutate_router_routes(
            services,
            lambda: setattr(candidate.route, "published", False),
        )
        try:
            _rebuild_routewise_routers(services)
        except Exception:
            logger.error(
                "Failed to restore RouteWise tables after runtime model publish failure model=%s",
                model_id,
                exc_info=True,
            )
        raise


def _install_route_candidate_delete(services, route, route_id: str) -> tuple[object, float, str]:
    current_entries = _raw_route_entries(route)
    current_index = _route_index_for_id(current_entries, route_id)
    adapter, raw_weight, endpoint_id = current_entries[current_index]
    if not _is_runtime_candidate(adapter):
        raise HTTPException(
            status_code=400,
            detail="Only runtime-added provider routes can be deleted",
        )
    next_entries = current_entries[:current_index] + current_entries[current_index + 1 :]
    if not next_entries:
        raise HTTPException(status_code=400, detail="cannot delete the last route for model")

    _replace_route_entries(services, route, next_entries)
    _unregister_replaced_dynamic_adapter(route, adapter)
    return adapter, float(raw_weight), endpoint_id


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


#: The port a base URL's scheme connects to when it names none.
_DEFAULT_PORTS = {"http": 80, "https": 443}

#: Where a request goes: its scheme, lower-cased host and port.
_Origin = tuple[str, str, int]


def _url_origin(url: str | None) -> _Origin | None:
    """Where *url* sends a request: its scheme, its host and the port it connects to.

    The host is lower-cased, without a trailing dot, and the port is the
    scheme's own when *url* names none. A URL without a scheme is taken as
    https, as a saved base URL is (:func:`_normalize_base_url`). None when
    *url* names no host, a malformed port or another scheme.
    """
    if not url:
        return None
    try:
        parsed = urlparse(url if "://" in url else f"https://{url.lstrip('/')}")
        port = parsed.port
    except ValueError:
        return None
    default_port = _DEFAULT_PORTS.get(parsed.scheme)
    if not parsed.hostname or default_port is None:
        return None
    return (
        parsed.scheme,
        parsed.hostname.rstrip(".").lower(),
        default_port if port is None else port,
    )


def _origin_text(origin: _Origin) -> str:
    """*origin* as a URL prefix, its port left out when it is the scheme's own."""
    scheme, host, port = origin
    shown = f"[{host}]" if ":" in host else host
    return f"{scheme}://{shown}" if port == _DEFAULT_PORTS[scheme] else f"{scheme}://{shown}:{port}"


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


def _discard_provider_route_model_install(services, candidate: PreparedRouteCandidate) -> None:
    """Best-effort cleanup for a runtime model installed only in memory."""
    model_id = candidate.adapter.config.id
    if _joins_provider_keys(candidate.adapter):
        unregister = getattr(dynamic_keys, "unregister_adapter_for_provider", None)
        if unregister is not None:
            unregister(candidate.key_provider, candidate.adapter)

    removed_route = _mutate_router_routes(
        services,
        lambda: services.router.routes.pop(model_id, None),
    )
    if removed_route is not None and candidate.route is removed_route:
        candidate.route = None

    try:
        _rebuild_routewise_routers(services)
    except Exception as exc:
        logger.warning(
            "Failed to rebuild routewise routers while rolling back runtime model=%s: %s",
            model_id,
            exc,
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

    # Tombstone the route and registry state without yielding. From this point
    # onward cancellation cannot leave a resource route serving via the
    # configured FixedRouter fallback.
    previous_router = _detach_model_router_strategy_override(services, model_id)
    _mutate_router_routes(services, lambda: services.router.routes.pop(model_id, None))
    try:
        _rebuild_routewise_routers(services)
    except Exception:
        # The route is already tombstoned and must stay fail-closed. Continue
        # durable cleanup even when another RouteWise cache cannot refresh.
        logger.error(
            "Failed to refresh RouteWise while removing runtime model=%s",
            model_id,
            exc_info=True,
        )

    for removed_adapter, _weight, _removed_endpoint_id in entries:
        _unregister_dynamic_adapter(removed_adapter)

    if previous_router is not None:
        await _retire_previous_managed_router(
            services,
            model_id=model_id,
            previous_router=previous_router,
            active_router=None,
            stop_managed=True,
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

    _invalidate_model_visibility(services, model_id)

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
    # Clear the complete synchronous model snapshot even when per-row cleanup
    # only knew about the final endpoint or the bulk delete result was
    # ambiguous. A future same-id model must never inherit old route weights.
    weight_resolver = getattr(services, "weight_override_resolver", None)
    clear_model = getattr(weight_resolver, "clear_model", None)
    if callable(clear_model):
        clear_model(model_id)

    routewise_settings_resolver = getattr(services, "routewise_settings_resolver", None)
    clear_routewise_settings = getattr(routewise_settings_resolver, "clear_model", None)
    if callable(clear_routewise_settings):
        clear_routewise_settings(model_id)

    # Same reason as the weight snapshot: a future model created under this id
    # must not inherit the old one's reserved route, nor its disabled routes.
    _clear_offload_route_snapshot(services, model_id)
    route_states = _route_state_resolver(services)
    if route_states is not None:
        route_states.clear_model(model_id)
    batch_routes = _batch_route_resolver(services)
    if batch_routes is not None:
        batch_routes.clear_model(model_id)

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
        capabilities_overridden=isinstance(route_metadata.get(_CAPABILITY_BASELINE), dict),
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


async def _write_provider_route_config(
    op_store,
    *,
    model_id: str,
    route_id: str,
    snapshot: dict[str, Any] | None,
    instance_id: str | None = None,
) -> None:
    """Serialize a route override (including rollback) with managed catalog edits."""
    if snapshot is None:
        await op_store.delete_provider_route_config(model_id, route_id)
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

    async def save(store) -> None:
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

    # Even a worker with no managed routes at boot can be serving a route
    # that was just bound. Commit the row before publishing to the router.
    config_store = app_config.attached_store()
    if config_store is None:
        if instance_id:
            raise HTTPException(503, "Nimbus configuration needs a database")
        await save(op_store)
        return
    async with config_store.transaction() as tx, tx.connection() as conn:
        await validate_override(tx, model_id, route_id, str(snapshot["base_url"]), instance_id)
        await save(op_store.on_connection(conn))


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
        nonlocal written_revision
        if any(_nimbus_engine(a) for a, _, _ in _raw_route_entries(route)):
            raise HTTPException(409, "Change this model's strategy with its Nimbus settings")
        if store is None:
            await write_strategy(op_store)
            return
        async with store.transaction() as tx, tx.connection() as conn:
            await snapshot.lock_for_write(conn)
            if model_id in nimbus_routes.decode(await tx.fetch_setting(nimbus_routes.SETTING_KEY)):
                raise HTTPException(409, "Change this model's strategy with its Nimbus settings")
            await write_strategy(op_store.on_connection(conn))
            written_revision = await snapshot.model_revision(conn)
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
        if not previous_setting_loaded:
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

    # Candidate startup proves the target is serviceable before persistence.
    # Persistence and live publication then complete as one serialized,
    # cancellation-deferred step so DB and in-process state cannot reorder.
    def guard(view: AppServices) -> None:
        _guard_strategy_switch(
            view,
            model_id,
            payload.strategy,
            snapshot,
            remote_routewise=payload.strategy == "nimbus"
            and _nimbus_uses_routewise(view, model_id),
        )

    if snapshot is None:
        _validate_model_router_strategy(services, model_id, payload.strategy)
        guard(services)
        await _apply_model_router_strategy(
            services,
            model_id,
            payload.strategy,
            before_commit=persist_strategy,
            rollback_before_commit=restore_strategy,
            after_commit=audit_strategy_update,
        )
    else:
        async with model_router_transition_lock(services, model_id):
            route = _validate_canonical_route(services, model_id)
            view, prepared = await _strategy_view(services, op_store, snapshot)
            guard(view)
            entries = _raw_route_entries(view.router.routes[model_id])

            def publish() -> None:
                # The preview recorded the baseline on a private copy. Keep
                # the live catalog identity before installing runtime entries.
                _baseline_route_entries(route)
                _publish_reconciled_entries(
                    services,
                    route,
                    entries,
                    capability_overrides=_capability_overrides_by_model(snapshot.capabilities).get(
                        model_id, {}
                    ),
                    required_role=snapshot.settings.get(_model_required_role_setting_key(model_id))
                    if _is_runtime_created_route(route)
                    else None,
                    prepared=prepared,
                    refresh=False,
                )

            await _apply_model_router_strategy_locked(
                services,
                model_id,
                payload.strategy,
                before_commit=persist_strategy,
                rollback_before_commit=restore_strategy,
                after_commit=audit_strategy_update,
                on_commit=publish,
                staged_entries=entries,
                validation_view=view,
            )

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

    installed = False
    persisted_candidate = False
    persisted_setting_keys: list[str] = []
    transition_committed = False
    model_published = False
    # Read again under the model's transition lock.
    discarded_override: dict[str, Any] | None = None

    async def persist_model() -> None:
        nonlocal persisted_candidate
        # A model of this name deleted by a build that kept no capability
        # overrides can leave rows behind; the new model declares its own.
        for row in await op_store.list_route_capability_overrides_for_model(model_id):
            await op_store.delete_route_capability_override(model_id, str(row["route_id"]))
        # Before the role marker commits the model, so no start serves it with
        # the earlier model's override. A create that fails later does not put
        # the override back: no model had the id to open.
        if discarded_override is not None:
            await op_store.delete_model_visibility_override(model_id)
            _invalidate_model_visibility(services, model_id)
        try:
            persisted_candidate = True
            await op_store.upsert_provider_route_candidate(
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
            await op_store.set_setting(
                strategy_key,
                payload.strategy,
                "string",
                admin_id,
            )
        # The role marker is bootstrap's runtime-model commit record. Write it
        # last so a crash cannot publish a partially persisted strategy.
        required_role_key = _model_required_role_setting_key(model_id)
        persisted_setting_keys.append(required_role_key)
        await op_store.set_setting(
            required_role_key,
            payload.required_role,
            "string",
            admin_id,
        )

    def mark_transition_committed() -> None:
        nonlocal model_published, transition_committed
        registry = _require_model_router_registry(services)
        _publish_provider_route_model(
            services,
            candidate,
            active_router=registry.get_router(model_id),
        )
        model_published = True
        transition_committed = True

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

    async def persist_and_publish_without_registry() -> None:
        nonlocal model_published
        await persist_model()
        _publish_provider_route_model(services, candidate)
        model_published = True
        await audit_model_create()

    async with model_router_transition_lock(services, model_id):
        try:
            await _refuse_persisted_runtime_model_state(op_store, model_id)
            discarded_override = await _visibility_override_to_discard(op_store, model_id)
            _install_provider_route_model(
                services,
                candidate,
                required_role=payload.required_role,
                published=False,
            )
            installed = True
            if services.model_router_registry is not None:
                await _apply_model_router_strategy_locked(
                    services,
                    model_id,
                    payload.strategy,
                    before_commit=persist_model,
                    on_commit=mark_transition_committed,
                    after_commit=audit_model_create,
                )
            else:
                await _finish_router_transition_on_cancellation(
                    persist_and_publish_without_registry()
                )
        except BaseException:
            # Once persistence and publication completed, cancellation means the
            # durable operation succeeded even if the client disconnected.
            if transition_committed or (services.model_router_registry is None and model_published):
                raise

            previous_router = (
                _detach_model_router_strategy_override(services, model_id) if installed else None
            )
            if installed:
                _discard_provider_route_model_install(services, candidate)

            async def rollback_persistence() -> None:
                if previous_router is not None:
                    await _retire_previous_managed_router(
                        services,
                        model_id=model_id,
                        previous_router=previous_router,
                        active_router=None,
                        stop_managed=True,
                    )
                for setting_key in reversed(persisted_setting_keys):
                    try:
                        await op_store.delete_setting(setting_key)
                    except Exception as cleanup_exc:
                        logger.warning(
                            "Failed to delete setting %s while rolling back runtime model=%s: %s",
                            setting_key,
                            model_id,
                            cleanup_exc,
                        )
                if persisted_candidate:
                    try:
                        await op_store.delete_provider_route_candidate(
                            model_id,
                            candidate.route_id,
                        )
                    except Exception as cleanup_exc:
                        logger.warning(
                            "Failed to delete provider route candidate while rolling back "
                            "runtime model=%s route_id=%s: %s",
                            model_id,
                            candidate.route_id,
                            cleanup_exc,
                        )

            await _finish_router_transition_on_cancellation(rollback_persistence())
            raise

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
            try:
                persistence_attempted = True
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
                _install_route_candidate(services, candidate)
            except nimbus_routes.NimbusRouteConflict as exc:
                raise HTTPException(409, str(exc)) from exc
            except BaseException:
                if persistence_attempted:
                    try:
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
                if capability_write is not None:
                    await capability_write.persist(op_store, admin_id)
                    capability_write.publish()
                _install_route_candidate_edit(services, edit)
                if capability_write is not None:
                    capability_write.require_served()
            except BaseException:
                if capability_write is not None:
                    await capability_write.undo(op_store)
                try:
                    rollback_deployment_type, rollback_deployment_inferred = (
                        resolve_deployment_classification(
                            snapshot.get("deployment_type"),
                            str(snapshot["base_url"]),
                            inferred=bool(snapshot.get("deployment_type_inferred", False)),
                        )
                    )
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

    async def persist(self, op_store, admin_id: str) -> None:
        """Store the change, keeping the row it replaces for ``undo``."""
        rows = await op_store.list_route_capability_overrides_for_model(self.model_id)
        self.stored_snapshot = next(
            (row for row in rows if str(row["route_id"]) == self.route_id), None
        )
        self.snapshot_taken = True
        if self.capabilities is None:
            await op_store.delete_route_capability_override(self.model_id, self.route_id)
        else:
            await op_store.upsert_route_capability_override(
                self.model_id, self.route_id, self.capabilities, admin_id
            )

    def publish(self) -> None:
        """Serve the change from the next request on; no I/O, so nothing runs in between."""
        current = getattr(self.route, CAPABILITY_OVERRIDES_ATTR, None) or {}
        self.served_snapshot = dict(current)
        overrides = dict(current)
        if self.capabilities is None:
            overrides.pop(self.route_id, None)
        else:
            overrides[self.route_id] = self.capabilities
        setattr(self.route, CAPABILITY_OVERRIDES_ATTR, overrides)
        self.published = True
        _apply_capability_overrides(self.route, self._entries())

    async def undo(self, op_store) -> None:
        """Serve and store what the route had before; a failed restore is logged."""
        if self.published:
            setattr(self.route, CAPABILITY_OVERRIDES_ATTR, self.served_snapshot or {})
            _apply_capability_overrides(self.route, self._entries())
            self.published = False
        if not self.snapshot_taken:
            return
        try:
            if self.stored_snapshot is None:
                await op_store.delete_route_capability_override(self.model_id, self.route_id)
            else:
                raw = self.stored_snapshot["capabilities"]
                await op_store.upsert_route_capability_override(
                    self.model_id,
                    self.route_id,
                    json.loads(raw) if isinstance(raw, str) else raw,
                    self.stored_snapshot.get("updated_by"),
                )
        except Exception:
            logger.error(
                "Failed to restore route capability override after edit failure "
                "model=%s route_id=%s",
                self.model_id,
                self.route_id,
                exc_info=True,
            )

    def require_served(self) -> None:
        """409 (and so the edit's undo) unless the installed route serves the saved effort map."""
        entries = _raw_route_entries(self.route)
        adapter = entries[_route_index_for_id(entries, self.route_id)][0]
        _require_served_effort_map(adapter, self.capabilities)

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
            if capabilities is None:
                await op_store.delete_route_capability_override(model_id, route_id)
            else:
                await op_store.upsert_route_capability_override(
                    model_id, route_id, capabilities, admin_id
                )
            await sync_route_capability_overrides(services, op_store, model_id)
            _require_served_effort_map(adapter, capabilities)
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
        if current_route is not context.route or current_adapter is not context.old_adapter:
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
            await _write_provider_route_config(
                op_store,
                model_id=model_id,
                route_id=route_id,
                snapshot={**stored_row, "updated_by": admin_id},
                instance_id=managed_id(update.adapter.config.admission_lease_socket),
            )
            try:
                if capability_write is not None:
                    await capability_write.persist(op_store, admin_id)
                    capability_write.publish()
                _remember_override_row(update.adapter, stored_row)
                _install_route_update(services, update)
                if capability_write is not None:
                    capability_write.require_served()
            except BaseException:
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
            try:
                deleted = await op_store.delete_provider_route_config(model_id, route_id)
                if not deleted:
                    raise HTTPException(
                        status_code=404,
                        detail="Provider route override not found",
                    )
                restored = _install_route_restore(services, route, route_id)
            except BaseException:
                if override_snapshot is not None:
                    try:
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
        # candidate creation and strategy changes.
        deleting_model = len(current_entries) == 1
        snapshot = await _check_route_delete(services, op_store, model_id, route, route_id)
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
        candidate_snapshot = _rows_by_route_id(
            await op_store.list_provider_route_candidates_for_model(model_id)
        ).get(route_id)
        override_snapshot = _rows_by_route_id(
            await op_store.list_provider_route_configs_for_model(model_id)
        ).get(route_id)

        async def persist_and_remove() -> tuple[object, float, str]:
            live_removed = refused = False
            try:
                if deleting_model:
                    # The validated live route is authoritative here. Treat a
                    # zero-row result as an idempotent cleanup so bulk policy
                    # deletion cannot return 404 while leaving the model live.
                    try:
                        async with _fenced_store(op_store, snapshot) as bound:
                            await bound.delete_runtime_model_state(
                                model_id,
                                (
                                    _model_required_role_setting_key(model_id),
                                    _model_strategy_setting_key(model_id),
                                    *model_routewise_setting_keys(model_id),
                                    offload_route_setting_key(model_id),
                                ),
                            )
                    except nimbus_routes.NimbusRouteConflict as exc:
                        # Definite refusal, never tombstone the still committed model.
                        raise HTTPException(409, str(exc)) from exc
                    except HTTPException:
                        # The model changed meanwhile, and nothing was written.
                        raise
                    except BaseException:
                        # A transport error cannot tell us whether the database
                        # transaction committed. Tombstone the live model even
                        # on an ambiguous result so a durably deleted model is
                        # never left serving until this process restarts.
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
                if deleting_model:
                    removed = await _teardown_runtime_model_locked(
                        services,
                        op_store,
                        model_id=model_id,
                        route=route,
                        route_id=route_id,
                        persistence_cleared=True,
                    )
                else:
                    removed = _install_route_candidate_delete(services, route, route_id)
                    await _forget_deleted_candidate(
                        services,
                        op_store,
                        model_id=model_id,
                        route_id=route_id,
                        endpoint_id=removed[2],
                    )
                live_removed = True
            except BaseException:
                live_removed = live_removed or services.router.routes.get(model_id) is not route
                if (
                    not deleting_model
                    and not live_removed
                    and not refused
                    and candidate_snapshot is not None
                ):
                    try:
                        await _restore_provider_route_candidate_snapshot(
                            op_store,
                            model_id=model_id,
                            route_id=route_id,
                            snapshot=candidate_snapshot,
                        )
                        await _write_provider_route_config(
                            op_store,
                            model_id=model_id,
                            route_id=route_id,
                            snapshot=override_snapshot,
                        )
                    except Exception:
                        logger.error(
                            "Failed to restore provider route candidate after live "
                            "delete failure model=%s route_id=%s",
                            model_id,
                            route_id,
                            exc_info=True,
                        )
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


def _install_config_route_removal(
    services,
    route,
    index: int,
    *,
    rollback: Callable[[], None] | None = None,
) -> tuple[object, float, str]:
    """Take the config route at ``index`` out of the live table; return its live entry.

    Its models.yaml entry stays in the baseline, listed and restorable, and is
    given the capability override its restore brings back, so the deleted
    route is listed with the values it will serve again. The entry it was
    serving is kept so its endpoint id stays reserved (see _identity_entries).
    """
    _baseline_route_entries(route)
    entries = _raw_route_entries(route)
    removed = entries[index]
    _replace_route_entries(
        services, route, entries[:index] + entries[index + 1 :], rollback=rollback
    )
    _apply_capability_overrides(route, _removed_baseline_entries(route))
    served = getattr(route, REMOVED_ENTRIES_ATTR, None)
    if served is None:
        served = {}
        setattr(route, REMOVED_ENTRIES_ATTR, served)
    served[_route_id_for_entry(removed[0], removed[2])] = removed
    return removed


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
    """Disable or enable one route, of either source, keeping its config and weights.

    A disabled route stays listed and editable but is selected by nothing: no new
    request, retry, fallback or offload goes to it (requests already on it finish
    as usual). Enabling it brings back the weights it had. Enabling also clears a
    weight override of exactly 0, which is how routes were disabled before this
    flag existed, so a route never reads enabled while routing still skips it.
    """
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
            # Marked deleted, though its removal has not reached this table yet.
            raise HTTPException(
                status_code=409,
                detail=f"route {route_id!r} is deleted from this deployment; restore it first",
            )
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

        async def persist_and_apply() -> None:
            async with _fenced_store(op_store, snapshot) as bound:
                await _store_route_state(
                    bound, model_id, route_id, state, expected=previous, updated_by=admin_id
                )
            zero_cleared = False
            try:
                if legacy_zero:
                    await op_store.delete_weight_override(model_id, endpoint_id)
                    _clear_weight_override_snapshot(services, model_id, endpoint_id)
                    zero_cleared = True
                resolver.set_state(model_id, route_id, state)
                _rebuild_routewise_routers(services)
            except BaseException:
                resolver.set_state(model_id, route_id, previous)
                try:
                    await _store_route_state(
                        op_store,
                        model_id,
                        route_id,
                        previous,
                        expected=state,
                        updated_by=admin_id,
                    )
                    if zero_cleared:
                        await op_store.upsert_weight_override(model_id, endpoint_id, 0.0, admin_id)
                        weight_overrides.set_override(model_id, endpoint_id, 0.0)
                except Exception:
                    logger.error(
                        "Failed to restore route state after a failed update model=%s route_id=%s",
                        model_id,
                        route_id,
                        exc_info=True,
                    )
                try:
                    _rebuild_routewise_routers(services)
                except Exception:
                    logger.error("Failed to refresh RouteWise after restoring route state")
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


def _stored_catalog_model_ids() -> set[str] | None:
    """Return ids in the latest stored catalog, or None when that set is not known.

    None keeps every live model. A process that has not loaded configuration,
    or a catalog the validator refuses, must not be treated as an empty catalog:
    that would drop the deployment's models. A saved empty catalog is an empty set.
    """
    from serving.config import app_config
    from serving.config.documents import DocumentError, parse

    if not app_config.loaded_from_database():
        return None
    if app_config.validation_problem("MODEL_CATALOG"):
        return None
    raw = app_config.configured_value("MODEL_CATALOG") or ""
    try:
        document = parse(raw) if raw.strip() else {}
    except DocumentError:
        return None
    models = document.get("models")
    if models is None:
        return set()
    if not isinstance(models, list):
        return None
    found: set[str] = set()
    for model in models:
        if not isinstance(model, dict):
            continue
        model_id = model.get("id")
        if isinstance(model_id, str) and model_id:
            found.add(model_id)
    return found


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
    keys = [
        key
        for key, item in list(routes.items())
        if key != model_id
        and (item is route or getattr(item, "canonical_model_id", None) == model_id)
    ]
    if not keys:
        return

    def mutate() -> None:
        for key in keys:
            routes.pop(key, None)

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
        await _teardown_runtime_model_locked(
            services,
            op_store,
            model_id=model_id,
            route=route,
            route_id=route_id,
            persistence_cleared=True,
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


def _role_rank(role: object) -> int:
    """How few accounts *role* admits: a role nobody holds ranks above admin."""
    return ROLE_RANK.get(role, len(ROLE_RANK)) if isinstance(role, str) else len(ROLE_RANK)


async def _drop_override_that_opened_a_removed_model(services, model_id: str, route) -> None:
    """Delete a retired catalog model's visibility override when it opened the model wider.

    The override is keyed by the model's id and outlives the model. One that
    let more accounts use the model than its catalog entry did would open the
    next model under that id, a catalog entry added back or a model created in
    Admin, to the same accounts unasked, so it goes. One that narrowed the
    model stays: another process serves the model until its own next refresh,
    and deleting a narrowing override would open the model there meanwhile. So
    does any override once a model has been created in Admin under the id (its
    ``model_required_role:`` marker is stored), as that model's own.

    A model that leaves the catalog while no process runs to retire it keeps
    its override; a model created under the id drops it
    (:func:`_visibility_override_to_discard`).
    """
    op_store = getattr(services, "operational_store", None)
    if op_store is None:
        return
    try:
        row = await op_store.get_model_visibility_override(model_id)
        if row is None:
            return
        override = row.get("required_role")
        # The resolver serves an unknown override as admin.
        override_rank = _role_rank(override) if override in VALID_ROLES else ROLE_RANK["admin"]
        if override_rank >= _role_rank(baseline_required_role(route)):
            return
        if await op_store.get_setting(_model_required_role_setting_key(model_id)) is not None:
            return
        await op_store.delete_model_visibility_override(model_id)
        logger.info(
            "Deleted the visibility override that opened removed catalog model=%s to role=%s",
            model_id,
            override,
        )
    except Exception:
        logger.warning(
            "Failed to delete the visibility override of removed catalog model=%s",
            model_id,
            exc_info=True,
        )
    finally:
        _invalidate_model_visibility(services, model_id)


async def retire_models_removed_from_catalog(services) -> None:
    """Drop catalog models this process still serves that the stored catalog lacks.

    Runtime-created models are not in the catalog and stay. A catalog that
    cannot be read drops nothing. Each model is retired under its transition
    lock, and checked again there, so an edit that put it back is kept. An
    override that opened a retired model to more accounts than its catalog
    entry did goes with it (:func:`_drop_override_that_opened_a_removed_model`).
    """
    present = _stored_catalog_model_ids()
    if present is None:
        return
    routes = getattr(getattr(services, "router", None), "routes", None)
    if not isinstance(routes, dict):
        return
    missing = [
        model_id
        for model_id, route in list(routes.items())
        if _is_canonical_model(model_id, route)
        and _is_config_model(route)
        and model_id not in present
    ]
    for model_id in missing:
        async with model_router_transition_lock(services, model_id):
            route = services.router.routes.get(model_id)
            if route is None or not _is_canonical_model(model_id, route):
                continue
            if not _is_config_model(route):
                continue
            latest = _stored_catalog_model_ids()
            if latest is None or model_id in latest:
                continue
            await _retire_runtime_model(services, model_id, route)
            _drop_model_aliases(services, model_id, route)
            logger.info(
                "Stopped serving catalog model removed from configuration model=%s",
                model_id,
            )
            await _drop_override_that_opened_a_removed_model(services, model_id, route)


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
                _install_config_route_removal(
                    services,
                    route,
                    # By id: positions are only stable while nothing awaits.
                    _route_index_for_id(_raw_route_entries(route), route_id),
                    # The route goes back into the table: the rebuild that
                    # follows must see it as it was, not as removed.
                    rollback=lambda: resolver.set_state(model_id, route_id, previous),
                )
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
                raise
            _unregister_replaced_dynamic_adapter(route, adapter)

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


def _entries_with_restored_route(
    route,
    route_id: str,
    restored_entry: tuple[object, float, str],
) -> list[tuple[object, float, str]]:
    """Return the live entries with a restored config route back at its models.yaml place."""
    live = {
        _route_id_for_entry(adapter, endpoint_id): (adapter, weight, endpoint_id)
        for adapter, weight, endpoint_id in _raw_route_entries(route)
    }
    ordered: list[tuple[object, float, str]] = []
    for adapter, _weight, endpoint_id in _baseline_route_entries(route):
        baseline_id = _route_id_for_entry(adapter, endpoint_id)
        if baseline_id in live:
            ordered.append(live.pop(baseline_id))
        elif baseline_id == route_id:
            ordered.append(restored_entry)
    # Runtime-added routes keep their order after the config routes.
    ordered.extend(live.values())
    return ordered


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
    """Build a deleted route's saved edit, or None when it no longer applies.

    Built while the route is still out of the table, so nothing selects it on
    its models.yaml target meanwhile. An edit that no longer applies leaves
    that target serving, the way boot treats it, and is reported as such.

    The restore is an Admin request, so the edit's Base URL is checked as a new
    one is, before the rest of the edit (:func:`_prepare_route_update`). While
    ``ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS`` is off, one on a private address,
    or whose host does not resolve to show it is not, refuses the restore
    (422): restored without it, the route would keep the edit's row, which
    every process builds when it next rebuilds the model. An edit that keeps
    the route's catalog provider and Base URL is not checked, as in Admin.
    """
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
        # Checked before anything was built; this holds the line if the edit
        # resolves to another endpoint than that check saw.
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
    _remember_override_row(update.adapter, override_row)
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
            registered: PreparedRouteUpdate | None = None
            try:
                if update is not None:
                    dynamic_keys.register_known_provider(update.key_provider)
                    if _register_route_keys(update):
                        registered = update
                # Published before the table, with no await between them, so
                # the rebuild that adds the route reads it as restored; a
                # route state reload that finds nothing changed rebuilds nothing.
                resolver.set_state(model_id, route_id, restored_state)
                _replace_route_entries(
                    services,
                    route,
                    _entries_with_restored_route(route, route_id, restored_entry),
                    rollback=unpublish_state,
                )
            except BaseException:
                unpublish_state()
                if registered is not None:
                    dynamic_keys.unregister_adapter_for_provider(
                        registered.key_provider, registered.adapter
                    )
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

    return await _list_model_routes_response(services, op_store, model_id, route)


def apply_persisted_provider_route_removals(
    services,
    model_ids: Collection[str] | None = None,
) -> None:
    """Take config routes an admin deleted out of the route table at boot.

    Runs after the candidates and overrides are applied, so it sees the routes
    as they would serve. A removal that cannot be applied leaves the route in
    the table, where its removal mark still keeps routing from selecting it.
    ``model_ids`` limits it to those models, for a caller that holds their
    transition locks.
    """
    resolver = _route_state_resolver(services)
    if resolver is None:
        return
    for model_id, route_id in resolver.removed_routes():
        if model_ids is not None and model_id not in model_ids:
            continue
        route = services.router.routes.get(model_id)
        if route is None or not _is_canonical_model(model_id, route):
            continue
        try:
            entries = _raw_route_entries(route)
            matches = [
                index
                for index, (adapter, _weight, endpoint_id) in enumerate(entries)
                if _route_id_for_entry(adapter, endpoint_id) == route_id
                and not _is_runtime_candidate(adapter)
            ]
            if not matches:
                continue
            adapter = _install_config_route_removal(services, route, matches[0])[0]
            _unregister_replaced_dynamic_adapter(route, adapter)
        except Exception as exc:
            logger.warning(
                "Failed to remove deleted config route model=%s route_id=%s: %s",
                model_id,
                route_id,
                exc,
            )


async def apply_persisted_provider_route_candidates(services, op_store) -> set[str]:
    """Apply persisted runtime provider route candidates to the in-process router.

    Returns ids for runtime-created models restored with a RouteWise strategy so
    bootstrap can warm their routers from logs before managed routers start.
    """
    rows = sorted(
        await op_store.list_all_provider_route_candidates(),
        key=_candidate_restore_sort_key,
    )
    restored_routewise_model_ids: set[str] = set()
    strategy_overrides: dict[str, str] = {}
    role_overrides: dict[str, str] = {}
    try:
        for row in await op_store.list_settings():
            key = str(row["key"])
            value = str(row["value"])
            model_id = _model_id_from_strategy_setting_key(key)
            if model_id is not None and value in MODEL_ROUTER_STRATEGIES:
                strategy_overrides[model_id] = value
                continue
            model_id = _model_id_from_required_role_setting_key(key)
            if model_id is not None and value in VALID_ROLES:
                role_overrides[model_id] = value
                continue
            if model_id is not None:
                logger.warning(
                    "Ignoring invalid runtime model required_role for model=%s role=%s",
                    model_id,
                    value,
                )
    except Exception as exc:
        logger.warning("Failed to load runtime model settings for route restore: %s", exc)

    for row in rows:
        model_id = str(row["model_id"])
        route_id = str(row["route_id"])
        installed_runtime_candidate: PreparedRouteCandidate | None = None
        try:
            if services.router.routes.get(model_id) is None:
                # Only resurrect models that were created through the runtime
                # create-model endpoint, which always persists a
                # ``model_required_role:<id>`` marker. Without that marker this
                # row is a leftover candidate for a model that no longer exists
                # in the router (e.g. a YAML model that was removed or renamed);
                # registering it would silently bring the retired model back.
                if model_id not in role_overrides:
                    logger.warning(
                        "Quarantining provider route candidate for unknown model=%s "
                        "route_id=%s: no runtime model commit marker; leaving "
                        "persisted state untouched for manual reconciliation",
                        model_id,
                        route_id,
                    )
                    continue
                if (
                    services.model_router_registry is not None
                    and model_id not in strategy_overrides
                ):
                    logger.warning(
                        "Skipping runtime model restore for model=%s route_id=%s "
                        "because its strategy commit record is missing",
                        model_id,
                        route_id,
                    )
                    await op_store.delete_runtime_model_state(
                        model_id,
                        (
                            _model_required_role_setting_key(model_id),
                            _model_strategy_setting_key(model_id),
                            *model_routewise_setting_keys(model_id),
                            offload_route_setting_key(model_id),
                        ),
                    )
                    continue
                candidate = await _prepare_model_route_candidate(
                    services,
                    op_store,
                    model_id=model_id,
                    route_id=route_id,
                    route_type=str(row["route_type"]),
                    upstream_provider=str(row["provider"]),
                    openrouter_sort=row.get("openrouter_sort"),
                    base_url=str(row["base_url"]),
                    api_key_id=row.get("api_key_id"),
                    provider_model_id=str(row["provider_model_id"]),
                    quota_limit=row.get("quota_limit"),
                    concurrency_limit=row.get("concurrency_limit"),
                    weight=float(row["weight"]),
                    deployment_type=resolve_deployment_classification(
                        row.get("deployment_type"),
                        str(row["base_url"]),
                        inferred=bool(row.get("deployment_type_inferred", False)),
                    )[0],
                    deployment_type_inferred=resolve_deployment_classification(
                        row.get("deployment_type"),
                        str(row["base_url"]),
                        inferred=bool(row.get("deployment_type_inferred", False)),
                    )[1],
                    pricing=row.get("pricing"),
                    capabilities=_stored_capabilities(row),
                    strategy=strategy_overrides.get(model_id, "fixed"),
                    endpoint_id=row.get("endpoint_id"),
                    restoring=True,
                    rebuilt=True,
                )
                _install_provider_route_model(
                    services,
                    candidate,
                    required_role=role_overrides.get(
                        model_id,
                        DEFAULT_RUNTIME_MODEL_REQUIRED_ROLE,
                    ),
                    published=False,
                )
                installed_runtime_candidate = candidate
                strategy = strategy_overrides.get(model_id, "fixed")
                if services.model_router_registry is not None:
                    await _apply_model_router_strategy(
                        services,
                        model_id,
                        strategy,
                        start_managed=False,
                    )
                    if strategy == "routewise":
                        restored_routewise_model_ids.add(model_id)
                active_router = (
                    services.model_router_registry.get_router(model_id)
                    if services.model_router_registry is not None
                    else None
                )
                _publish_provider_route_model(
                    services,
                    candidate,
                    active_router=active_router,
                )
            else:
                candidate = await _prepare_route_candidate(
                    services,
                    op_store,
                    model_id=model_id,
                    route_id=route_id,
                    route_type=str(row["route_type"]),
                    upstream_provider=str(row["provider"]),
                    openrouter_sort=row.get("openrouter_sort"),
                    base_url=str(row["base_url"]),
                    api_key_id=row.get("api_key_id"),
                    provider_model_id=str(row["provider_model_id"]),
                    quota_limit=row.get("quota_limit"),
                    concurrency_limit=row.get("concurrency_limit"),
                    weight=float(row["weight"]),
                    capabilities=_stored_capabilities(row),
                    deployment_type=resolve_deployment_classification(
                        row.get("deployment_type"),
                        str(row["base_url"]),
                        inferred=bool(row.get("deployment_type_inferred", False)),
                    )[0],
                    deployment_type_inferred=resolve_deployment_classification(
                        row.get("deployment_type"),
                        str(row["base_url"]),
                        inferred=bool(row.get("deployment_type_inferred", False)),
                    )[1],
                    endpoint_id=row.get("endpoint_id"),
                    restoring=True,
                    rebuilt=True,
                )
                _install_route_candidate(services, candidate)
        except BaseException as exc:
            if installed_runtime_candidate is not None:
                previous_router = _detach_model_router_strategy_override(services, model_id)
                _discard_provider_route_model_install(
                    services,
                    installed_runtime_candidate,
                )
                if previous_router is not None:
                    await _finish_router_transition_on_cancellation(
                        _retire_previous_managed_router(
                            services,
                            model_id=model_id,
                            previous_router=previous_router,
                            active_router=None,
                            stop_managed=False,
                        )
                    )
                restored_routewise_model_ids.discard(model_id)
            if not isinstance(exc, Exception):
                raise
            logger.warning(
                "Failed to apply provider route candidate for model=%s route_id=%s: %s",
                model_id,
                route_id,
                exc,
            )
            if not _is_unbuildable_route(exc):
                _retry_in_routing_refresh(services, model_id)
    return restored_routewise_model_ids


def _retry_in_routing_refresh(services, model_id: str) -> None:
    """Have the routing refresh try *model_id* again, whatever its revision counter says.

    For a stored route start could not build for a fault that can pass, such
    as a host that did not resolve. The refresh's first pass checks only the
    models the counters name, so one whose rows predate the counters would
    otherwise wait for its next edit or restart.
    """
    pending = getattr(services, "routing_retry_models", None)
    if isinstance(pending, set):
        pending.add(model_id)


async def apply_persisted_provider_route_configs(services, op_store) -> None:
    """Apply persisted provider route configs to the in-process router at boot.

    An edit that cannot be built is left out with a warning and its row is
    kept: the route serves its models.yaml target meanwhile. What stops it can
    pass (a host that does not resolve yet), and the routing refresh then tries
    the edit again, or be put right in Admin; deleting the row would take the
    edit out of every process. Only an edit stored under a runtime route's id
    is removed, since nothing can ever apply it.
    """
    rows = await op_store.list_all_provider_route_configs()
    for row in rows:
        model_id = str(row["model_id"])
        route_id = str(row["route_id"])
        if _route_is_runtime_candidate(services, model_id, route_id):
            # Edits apply to models.yaml routes. A runtime route refuses them
            # and keeps its target in its own row, and deleting it deletes this
            # row too, so nothing can ever apply this one: it is left over, from
            # a removed models.yaml route of the same id, say.
            logger.warning(
                "Removing provider route config for model=%s route_id=%s: the route is a "
                "runtime route, which takes no config override",
                model_id,
                route_id,
            )
            try:
                await op_store.delete_provider_route_config(model_id, route_id)
            except Exception as cleanup_exc:
                logger.warning(
                    "Failed to clean up stale provider route config for model=%s route_id=%s: %s",
                    model_id,
                    route_id,
                    cleanup_exc,
                )
            continue
        try:
            update = await _prepare_route_update(
                services,
                op_store,
                model_id=model_id,
                route_id=route_id,
                upstream_provider=str(row["provider"]),
                openrouter_sort=row.get("openrouter_sort"),
                base_url=str(row["base_url"]),
                api_key_id=row.get("api_key_id"),
                provider_model_id_override=str(row["provider_model_id"]),
                quota_limit_override=row.get("quota_limit"),
                concurrency_limit_override=row.get("concurrency_limit"),
                deployment_type_override=row.get("deployment_type"),
                deployment_type_inferred_override=bool(row.get("deployment_type_inferred", False)),
                restoring=True,
                rebuilt=True,
            )
            # Runtime routes are restored first, so one that holds the endpoint
            # this edit moves to keeps it: the edit is skipped (its row kept)
            # and the route serves its models.yaml target, the same on every
            # start and for either router.
            _ensure_endpoint_free(update.route, route_id, update.endpoint_id)
            _remember_override_row(update.adapter, row)
            _install_route_update(services, update)
        except Exception as exc:
            logger.warning(
                "Failed to apply provider route config for model=%s route_id=%s, keeping it "
                "stored: %s",
                model_id,
                route_id,
                exc,
            )
            if not _is_unbuildable_route(exc):
                _retry_in_routing_refresh(services, model_id)


async def apply_persisted_model_router_strategy_overrides(services, op_store) -> None:
    """Apply persisted per-model router strategy overrides at boot."""
    rows = await op_store.list_settings()
    for row in rows:
        key = str(row["key"])
        model_id = _model_id_from_strategy_setting_key(key)
        if model_id is None:
            continue
        strategy = str(row["value"])
        try:
            await _apply_model_router_strategy(
                services,
                model_id,
                strategy,
                start_managed=False,
            )
        except Exception as exc:
            logger.warning(
                "Failed to apply model router strategy override for model=%s strategy=%s: %s",
                model_id,
                strategy,
                exc,
            )


async def reconcile_live_routes_from_store(services, op_store) -> None:
    """Publish complete model policies after a restore without exposing a cloud-only interim."""
    routes = getattr(getattr(services, "router", None), "routes", None)
    if not isinstance(routes, dict):
        return

    # Unlike startup, a restore runs with requests in flight. Never detach
    # Nimbus to replay the cloud strategy before reading the lease settings.
    local = {mid for mid, route in routes.items() if _is_canonical_model(mid, route)}
    sync = getattr(services, "routing_sync", None)
    if sync is not None:
        # Recheck even models without counters and models removed by the backup.
        # The synchronizer serializes restores with polling and fences newer edits.
        services.routing_retry_models.update(local)
        applied = await sync.refresh()
    else:
        store = app_config.attached_store()
        if store is None:
            stored = await read_stored_model_routes(op_store)
        else:
            async with (
                store.connection() as conn,
                conn.transaction(isolation="repeatable_read", readonly=True),
            ):
                stored = await read_stored_model_routes(op_store.on_connection(conn))
        applied = True
        for model_id in sorted(local | stored.keys()):
            try:
                async with model_router_transition_lock(services, model_id):
                    await reconcile_model_from_store(
                        services, op_store, model_id, stored.get(model_id)
                    )
            except Exception:
                applied = False
                _retry_in_routing_refresh(services, model_id)
                logger.warning("Could not restore routes for model=%s", model_id, exc_info=True)

    _rebuild_routewise_routers(services)
    await _start_restored_routewise_routers(services)
    if not applied:
        raise RuntimeError("Some restored routes could not be applied")


@dataclass
class StoredModelRoutes:
    """One model's routing rows, as one read of the store holds them."""

    candidates: list[dict[str, Any]]
    configs: dict[str, dict[str, Any]]
    capability_rows: list[dict[str, Any]]
    strategy: str | None = None
    required_role: str | None = None
    nimbus: dict | None = None


async def read_stored_model_routes(op_store) -> dict[str, StoredModelRoutes]:
    """Read every model's routing rows in one pass, by model id.

    A synchronizer passes a store bound to one snapshot, so the rows of every
    model it reconciles agree with each other and with the counters it read.
    """
    stored: dict[str, StoredModelRoutes] = {}

    def rows_for(model_id: str) -> StoredModelRoutes:
        return stored.setdefault(model_id, StoredModelRoutes([], {}, []))

    for row in sorted(
        await op_store.list_all_provider_route_candidates(), key=_candidate_restore_sort_key
    ):
        rows_for(str(row["model_id"])).candidates.append(row)
    for row in await op_store.list_all_provider_route_configs():
        rows_for(str(row["model_id"])).configs[str(row["route_id"])] = row
    for row in await op_store.list_all_route_capability_overrides():
        rows_for(str(row["model_id"])).capability_rows.append(row)
    for row in await op_store.list_settings():
        key, value = str(row["key"]), str(row["value"])
        if key == nimbus_routes.SETTING_KEY:
            for model_id, model in nimbus_routes.decode(value).items():
                rows_for(model_id).nimbus = model
            continue
        model_id = _model_id_from_strategy_setting_key(key)
        if model_id is not None:
            if value in MODEL_ROUTER_STRATEGIES:
                rows_for(model_id).strategy = value
            continue
        model_id = _model_id_from_required_role_setting_key(key)
        if model_id is not None and value in VALID_ROLES:
            rows_for(model_id).required_role = value
    return stored


def _is_unbuildable_route(exc: BaseException) -> bool:
    """Whether a stored route fails to build for what is stored, not for a passing fault.

    Boot leaves such a route out with a warning, and so does a live reconcile:
    a deleted pinned key, a provider that no longer exists, a row that no
    longer validates. A failed read or name lookup can pass, so the reconcile
    that met it is retried instead.
    """
    if isinstance(exc, HTTPException):
        return 400 <= exc.status_code < 500 and not isinstance(exc, _BaseUrlNotResolved)
    return isinstance(exc, ValueError)


def _candidate_row_args(row: Mapping[str, Any]) -> dict[str, Any]:
    """Return the build arguments a stored runtime route row gives, as boot passes them."""
    return {
        "model_id": str(row["model_id"]),
        "route_id": str(row["route_id"]),
        "route_type": str(row["route_type"]),
        "upstream_provider": str(row["provider"]),
        "openrouter_sort": row.get("openrouter_sort"),
        "base_url": str(row["base_url"]),
        "api_key_id": row.get("api_key_id"),
        "provider_model_id": str(row["provider_model_id"]),
        "quota_limit": row.get("quota_limit"),
        "concurrency_limit": row.get("concurrency_limit"),
        "weight": float(row["weight"]),
        "deployment_type": resolve_deployment_classification(
            row.get("deployment_type"),
            str(row["base_url"]),
            inferred=bool(row.get("deployment_type_inferred", False)),
        )[0],
        "deployment_type_inferred": resolve_deployment_classification(
            row.get("deployment_type"),
            str(row["base_url"]),
            inferred=bool(row.get("deployment_type_inferred", False)),
        )[1],
        "endpoint_id": row.get("endpoint_id"),
        "capabilities": _stored_capabilities(dict(row)),
    }


def _stored_strategy_change(services, model_id: str, stored_strategy: str | None) -> str | None:
    """Return the strategy a model must move to for its stored override, None to keep its router."""
    registry = services.model_router_registry
    if registry is None:
        return None
    if stored_strategy is not None:
        return None if stored_strategy == registry.get_router_name(model_id) else stored_strategy
    # No override is stored: one this process still serves gives way to the
    # model's configured router, as a restart would. Prefer querying the
    # configured strategy by model id directly because multiple models override
    # onto the shared FixedRouter instance.
    get_configured = getattr(registry, "get_configured_router_name", None)
    if callable(get_configured):
        configured = get_configured(model_id)
        if isinstance(configured, str) and configured:
            return None if configured == registry.get_router_name(model_id) else configured
    try:
        current = registry.get_cached_router(model_id)
        override = registry.runtime_override_for_router(current) if current is not None else None
    except Exception:
        return None
    return override.configured_strategy if override is not None else None


def _stored_strategy_applies(services, model_id: str, strategy: str) -> bool:
    """Whether the model can take its stored strategy; a warning, as at boot, when not."""
    try:
        _validate_model_router_strategy(services, model_id, strategy)
    except _OffloadStrategyConflict:
        # An offload reload can be superseded by a local write. Do not
        # acknowledge the revision while we are still serving the old router.
        raise
    except (HTTPException, ValueError) as exc:
        if not _is_unbuildable_route(exc):
            raise
        logger.warning(
            "Failed to apply model router strategy override for model=%s strategy=%s: %s",
            model_id,
            strategy,
            exc,
        )
        return False
    return True


async def _apply_stored_strategy(services, model_id: str, strategy: str) -> None:
    """Move a model onto its stored strategy, starting the new router before it serves.

    A stored strategy the model cannot take is left alone. A router that does
    not start raises: the model keeps the router it has, and the reconcile is
    retried.
    """
    if _stored_strategy_applies(services, model_id, strategy):
        await _apply_model_router_strategy_locked(services, model_id, strategy)


async def _retire_runtime_model(services, model_id: str, route) -> None:
    """Take a runtime model the store no longer holds out of this process."""
    entries = _raw_route_entries(route)
    previous_router = _detach_model_router_strategy_override(services, model_id)
    _mutate_router_routes(services, lambda: services.router.routes.pop(model_id, None))
    _invalidate_model_visibility(services, model_id)
    for adapter, _weight, _endpoint_id in entries:
        _unregister_dynamic_adapter(adapter)
    try:
        _rebuild_routewise_routers(services)
    except Exception:
        logger.error(
            "Failed to refresh RouteWise while removing runtime model=%s", model_id, exc_info=True
        )
    if previous_router is not None:
        await _retire_previous_managed_router(
            services,
            model_id=model_id,
            previous_router=previous_router,
            active_router=None,
            stop_managed=True,
        )


async def _install_runtime_model(
    services, op_store, model_id: str, stored: StoredModelRoutes
) -> None:
    """Install a runtime model this process does not serve yet, from its stored rows.

    As boot restores it: its first row that builds creates it and the others
    join it. It stays unpublished until every route is in place and its router
    has started, so the model appears whole or not at all. A route whose host
    does not resolve is left out until it does (:class:`_RoutesNotResolved`).
    """
    strategy = stored.strategy or "fixed"
    registry = services.model_router_registry
    active = stored.nimbus and stored.nimbus["active"]
    staged: list[PreparedRouteCandidate] = []
    unresolved: list[tuple[str, HTTPException]] = []
    published = False

    def publish() -> None:
        nonlocal published
        # Who may use it is read afresh: a model another process created under
        # the id of one this process served may have dropped that one's override.
        _invalidate_model_visibility(services, model_id)
        _publish_provider_route_model(
            services,
            staged[0],
            # Nimbus already bound both scoped pools. Reattaching the owner
            # here would discard its model scope and its running cloud router.
            active_router=registry.get_router(model_id)
            if registry is not None and not active
            else None,
        )
        published = True

    try:
        for row in stored.candidates:
            args = _candidate_row_args(row)
            try:
                if not staged:
                    candidate = await _prepare_model_route_candidate(
                        services,
                        op_store,
                        **args,
                        pricing=row.get("pricing"),
                        strategy=strategy,
                        restoring=True,
                        rebuilt=True,
                    )
                    _install_provider_route_model(
                        services,
                        candidate,
                        required_role=stored.required_role,
                        published=False,
                    )
                else:
                    candidate = await _prepare_route_candidate(
                        services,
                        op_store,
                        **args,
                        strategy=strategy,
                        restoring=True,
                        rebuilt=True,
                    )
                    _install_route_candidate(services, candidate)
            except _BaseUrlNotResolved as exc:
                unresolved.append((args["route_id"], exc))
                continue
            except Exception as exc:
                if not _is_unbuildable_route(exc):
                    raise
                logger.warning(
                    "Failed to apply provider route candidate for model=%s route_id=%s: %s",
                    model_id,
                    args["route_id"],
                    exc,
                )
                continue
            staged.append(candidate)
        if staged:
            if active:
                # Never expose the plain cloud router between installing the
                # cloud rows and applying the committed Nimbus input limit.
                await _reconcile_live_model(
                    services,
                    op_store,
                    model_id,
                    staged[0].route,
                    stored,
                    runtime=True,
                    on_install=publish,
                )
            elif registry is None:
                publish()
            else:
                await _apply_model_router_strategy_locked(
                    services, model_id, strategy, on_commit=publish
                )
    except BaseException:
        if staged and not published:
            previous_router = _detach_model_router_strategy_override(services, model_id)
            for adapter, _, _ in _raw_route_entries(staged[0].route)[1:]:
                _unregister_dynamic_adapter(adapter)
            _discard_provider_route_model_install(services, staged[0])
            if previous_router is not None:
                await _finish_router_transition_on_cancellation(
                    _retire_previous_managed_router(
                        services,
                        model_id=model_id,
                        previous_router=previous_router,
                        active_router=None,
                        stop_managed=True,
                    )
                )
        raise
    if unresolved:
        raise _RoutesNotResolved(model_id, unresolved)


def _entry_ids_free(entries: list[tuple[object, float, str]], route_id: str, entry) -> bool:
    """Whether no route of *entries* but *route_id* holds *entry*'s route or endpoint id."""
    try:
        _ensure_route_id_available(entries, route_id, entry[2], replacing_route_id=route_id)
    except HTTPException:
        return False
    return True


def _removed_route_ids(services, model_id: str) -> set[str] | None:
    """Return the ids of the model's config routes deleted from this deployment.

    None while route states are unknown: a reconcile then keeps the table's
    config routes as they are rather than guess which are deleted.
    """
    resolver = _route_state_resolver(services)
    if resolver is None or not resolver.ready:
        return None
    return {route_id for owner, route_id in resolver.removed_routes() if owner == model_id}


def _publish_reconciled_entries(
    services,
    route,
    entries: list[tuple[object, float, str]],
    *,
    capability_overrides: dict[str, dict[str, Any]],
    required_role: str | None,
    prepared: list[PreparedRouteCandidate | PreparedRouteUpdate],
    refresh: bool = True,
    nimbus_local_pending: bool = False,
) -> None:
    """Publish a model's reconciled routes, capability overrides and role in one swap.

    The new adapters register their key pools first. If the swap fails, the
    previous table, overrides and role are put back and the new pools leave.
    """
    previous = _raw_route_entries(route)
    previous_overrides = getattr(route, CAPABILITY_OVERRIDES_ATTR, None)
    previous_role = route.required_role
    previous_pending = getattr(route, "nimbus_local_pending", False)
    in_use = {id(adapter) for adapter, _weight, _endpoint_id in entries}
    registered: list[PreparedRouteCandidate | PreparedRouteUpdate] = []
    for item in prepared:
        if id(item.adapter) not in in_use:
            continue
        dynamic_keys.register_known_provider(item.key_provider)
        if _register_route_keys(item):
            registered.append(item)

    def put_back() -> None:
        setattr(route, CAPABILITY_OVERRIDES_ATTR, previous_overrides)
        route.nimbus_local_pending = previous_pending
        _mutate_router_routes(services, lambda: setattr(route, "required_role", previous_role))

    route.nimbus_local_pending = nimbus_local_pending
    setattr(route, CAPABILITY_OVERRIDES_ATTR, capability_overrides)
    if required_role is not None:
        _mutate_router_routes(services, lambda: setattr(route, "required_role", required_role))
    try:
        if [(id(a), float(w), e) for a, w, e in entries] != [
            (id(a), float(w), e) for a, w, e in previous
        ]:
            _replace_route_entries(services, route, entries, rollback=put_back, refresh=refresh)
        else:
            _apply_capability_overrides(route, entries)
    except BaseException:
        put_back()
        _apply_capability_overrides(route, previous)
        for item in registered:
            dynamic_keys.unregister_adapter_for_provider(item.key_provider, item.adapter)
        raise
    _apply_capability_overrides(route, _removed_baseline_entries(route))
    for adapter, _weight, _endpoint_id in previous:
        if id(adapter) not in in_use:
            _unregister_replaced_dynamic_adapter(route, adapter)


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


async def _append_nimbus_engines(
    services,
    op_store,
    model_id,
    route,
    model,
    entries,
    prepared,
    *,
    restoring: bool,
    previous_engines: Sequence[Mapping[str, Any]] = (),
    unresolved: list[tuple[str, HTTPException]] | None = None,
) -> None:
    """Add only active lease-gated engines. Inactive engines never enter any probe pool."""
    current = {
        _route_id_for_entry(adapter, endpoint): (adapter, weight, endpoint)
        for adapter, weight, endpoint in _raw_route_entries(route)
        if _nimbus_engine(adapter)
    }
    previous = {engine["route_id"]: engine for engine in previous_engines}
    for engine in model["engines"]:
        enabled = model["active"] and not engine["disabled"] and engine["weight"] > 0
        if not enabled and (
            restoring
            or (
                (prior := previous.get(engine["route_id"])) is not None
                and prior["base_url"] == engine["base_url"]
            )
        ):
            continue
        existing = current.get(engine["route_id"])
        if existing and engine == _nimbus_engine(existing[0]):
            if enabled:
                entries.append(existing)
            continue
        try:
            candidate = await _prepare_route_candidate(
                services,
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
                identity_entries=_identity_entries(route, entries),
                nimbus_engine=engine,
                restoring=restoring,
                rebuilt=restoring,
            )
        except _BaseUrlNotResolved as exc:
            if unresolved is None:
                raise
            unresolved.append((engine["route_id"], exc))
            if existing and enabled:
                entries.append(existing)
            continue
        if enabled:
            entries.append((candidate.adapter, candidate.weight, candidate.endpoint_id))
            prepared.append(candidate)


async def _strategy_view(
    services: AppServices, op_store, snapshot: StrategySnapshot, *, strict: bool = True
) -> tuple[AppServices, list[PreparedRouteCandidate | PreparedRouteUpdate]]:
    """Prepare this model's committed routes privately, outside the database transaction.

    A strategy change needs every stored route to build. ``strict=False`` is
    for an edit that only takes traffic off a route: it leaves out what the
    reconciler would, so one dead row does not lock the model's other routes.
    Such a row counts as no route, which only makes the last-route checks refuse
    more.
    """
    model_id = snapshot.model_id
    route = services.router.routes.get(model_id)
    if route is not None:
        route = copy(_validate_canonical_route(services, model_id))
    elif not snapshot.candidates:
        raise HTTPException(404, f"Unknown model: {model_id}")
    runtime = route is None or _is_runtime_created_route(route)
    strategy = snapshot.settings.get(_model_strategy_setting_key(model_id))
    if runtime and (
        strategy not in MODEL_ROUTER_STRATEGIES
        or snapshot.settings.get(_model_required_role_setting_key(model_id)) not in VALID_ROLES
    ):
        raise HTTPException(409, "Model changed. Reload before saving.")
    table = FixedRouter(
        health_registry=services.router.endpoint_health_registry,
        weight_override_resolver=snapshot.weights,
        route_state_resolver=snapshot.states,
        disabled_provider_resolver=snapshot.providers,
    )
    view = replace(
        services,
        router=table,
        model_router_registry=_require_model_router_registry(services).for_validation(table),
        weight_override_resolver=snapshot.weights,
        route_state_resolver=snapshot.states,
        disabled_provider_resolver=snapshot.providers,
        offload_route_resolver=None,
    )
    stored = StoredModelRoutes(
        sorted(snapshot.candidates, key=_candidate_restore_sort_key), snapshot.configs, []
    )
    try:
        if route is None:
            # This worker may not have installed a newly created runtime
            # model yet. Seed only the private table, without registering keys.
            first = stored.candidates[0]
            try:
                seed = await _prepare_model_route_candidate(
                    view,
                    op_store,
                    **_candidate_row_args(first),
                    pricing=first.get("pricing"),
                    strategy=strategy,
                    restoring=True,
                    rebuilt=True,
                )
            except Exception as exc:
                if not _is_unbuildable_route(exc):
                    raise
                raise _StoredRouteUnbuildable(str(first["route_id"]), exc) from exc
            table.register_route(model_id, [(seed.adapter, seed.weight)])
            route = table.routes[model_id]
            setattr(route, BASELINE_ENTRIES_ATTR, [])
        else:
            table.routes[model_id] = route
        entries, prepared, unresolved = await _prepare_stored_entries(
            view,
            op_store,
            model_id,
            route,
            stored,
            runtime=runtime,
            strategy=strategy or _configured_strategy_for_model(view, model_id),
            strict=strict,
        )
        if unresolved and strict:
            raise _RoutesNotResolved(model_id, unresolved)
    except _StoredRouteUnbuildable as exc:
        raise HTTPException(503, f"Could not verify all cloud routes: {exc}") from exc
    except _RoutesNotResolved as exc:
        raise HTTPException(503, f"Could not verify all cloud routes: {exc}. Retry.") from exc
    except Exception as exc:
        logger.warning("Could not prepare stored routes for model=%s", model_id, exc_info=True)
        raise HTTPException(503, "Could not verify all cloud routes. Retry.") from exc
    if not entries and strict:
        raise HTTPException(409, "Keep an enabled cloud route")
    # Only the route container is private. Do not change the capabilities
    # or key bindings of any adapter reused from the live table.
    route.raw_adapters = entries
    route.adapters = [(adapter, weight) for adapter, weight, _ in entries]
    route.nimbus_local_pending = False
    return view, prepared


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
    """Check the complete proposed table before committing either settings document."""
    from routing.nimbus import NimbusRoutingError

    live_routes = services.router.routes
    if snapshot is not None:
        services, _ = await _strategy_view(services, op_store, snapshot)
    route = _validate_canonical_route(services, model_id)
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
    registry = _require_model_router_registry(services)
    registry.get_router(model_id)
    entries = [row for row in _raw_route_entries(route) if not _nimbus_engine(row[0])]
    if model["engines"] and any(a.config.admission == "nimbus" for a, _, _ in entries):
        raise HTTPException(
            status_code=422,
            detail="Nimbus supports at most one local engine per model",
        )
    params = _nimbus_params(services, model_id, model) if strategy == "nimbus" else None
    remote_rw = params is not None and params["routewise"] is not None
    _guard_strategy_switch(services, model_id, strategy, snapshot, remote_routewise=remote_rw)
    await _append_nimbus_engines(
        services,
        op_store,
        model_id,
        live_routes.get(model_id, route),
        model,
        entries,
        [],
        restoring=False,
        previous_engines=previous_engines,
    )

    def validate() -> None:
        _validate_model_router_strategy(services, model_id, strategy, nimbus_params=params)
        for adapter, _, _ in entries:
            _validate_route_for_strategy(adapter, strategy, nimbus_routewise=remote_rw)
        if params is not None:
            change = registry.prepare_router_strategy_change(
                model_id, strategy, nimbus_params=params
            )
            if problems := change.router.route_problems():
                raise HTTPException(422, problems[0])

    try:
        _with_route_entries(services, route, entries, validate)
    except (ValueError, NimbusRoutingError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


async def _reload_committed_exclusions(services) -> None:
    from serving.servers.bootstrap import reload_effective_route_resolvers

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
    async with model_router_transition_lock(services, model_id):
        stored = await read_stored_model_routes(op_store)
        await reconcile_model_from_store(services, op_store, model_id, stored.get(model_id))


async def _prepare_stored_entries(
    services,
    op_store,
    model_id,
    route,
    stored,
    *,
    runtime: bool,
    strategy: str,
    strict: bool = False,
):
    """Build the catalog and database routes without publishing adapters or starting a router.

    Background reconciliation can skip an unbuildable row and retry DNS failures.
    A strategy switch must validate the entire pool, including any missing canary:
    ``strict`` raises for an unbuildable row and names it.
    """
    live = _raw_route_entries(route)
    live_ids = [_route_id_for_entry(adapter, endpoint_id) for adapter, _w, endpoint_id in live]
    live_by_id = dict(zip(live_ids, live, strict=True))

    # Config routes in models.yaml order: unchanged, back on their models.yaml
    # target, or with an override still to build.
    config_ids: list[str] = []
    config_entries: dict[str, tuple[object, float, str]] = {}
    pending_configs: list[tuple[str, tuple[object, float, str], Mapping[str, Any]]] = []
    if not runtime:
        removed = _removed_route_ids(services, model_id)
        for baseline_entry in _baseline_route_entries(route):
            route_id = _route_id_for_entry(baseline_entry[0], baseline_entry[2])
            current = live_by_id.get(route_id)
            if removed is not None and route_id in removed:
                # Deleted from this deployment: one still in the table leaves it
                # below as it is, and one already out stays out.
                if current is not None:
                    config_ids.append(route_id)
                    config_entries[route_id] = current
                continue
            if current is None and removed is None:
                continue
            config_ids.append(route_id)
            row = stored.configs.get(route_id)
            if row is None:
                served = current is not None and current[0] is baseline_entry[0]
                config_entries[route_id] = current if served else baseline_entry
            elif current is not None and getattr(
                current[0], OVERRIDE_ROW_ATTR, None
            ) == _override_row_key(row):
                config_entries[route_id] = current
            else:
                pending_configs.append((route_id, baseline_entry, row))

    candidate_entries: dict[str, tuple[object, float, str]] = {}
    pending_candidates: list[Mapping[str, Any]] = []
    for row in stored.candidates:
        route_id = str(row["route_id"])
        current = live_by_id.get(route_id)
        if current is not None and _candidate_row_serves(row, current):
            candidate_entries[route_id] = current
        else:
            pending_candidates.append(row)

    def identity_view() -> list[tuple[object, float, str]]:
        # A config route whose override is still to build holds its models.yaml
        # ids meanwhile, as at boot, where runtime routes are restored first.
        return _identity_entries(
            route,
            [
                *config_entries.values(),
                *(baseline_entry for _route_id, baseline_entry, _row in pending_configs),
                *candidate_entries.values(),
            ],
        )

    prepared: list[PreparedRouteCandidate | PreparedRouteUpdate] = []
    # Routes whose host did not resolve keep what they served (a config route
    # that served nothing, its models.yaml target) while the rest is applied;
    # the model is then tried again.
    unresolved: list[tuple[str, HTTPException]] = []
    template_route_id = live_ids[0] if runtime and live_ids else None
    for row in pending_candidates:
        args = _candidate_row_args(row)
        route_id = args["route_id"]
        current = live_by_id.get(route_id)
        replacing = route_id if current is not None and _is_runtime_candidate(current[0]) else None
        try:
            if route_id == template_route_id:
                # The route a runtime model was created from is rebuilt from
                # its own row, as boot and an edit rebuild it.
                candidate = await _prepare_model_route_candidate(
                    services,
                    op_store,
                    **args,
                    pricing=row.get("pricing"),
                    strategy=strategy,
                    existing_model=True,
                    restoring=True,
                    rebuilt=True,
                )
                _ensure_route_id_available(
                    identity_view(),
                    candidate.route_id,
                    candidate.endpoint_id,
                    replacing_route_id=replacing,
                )
                candidate.route = route
            else:
                candidate = await _prepare_route_candidate(
                    services,
                    op_store,
                    **args,
                    replacing_route_id=replacing,
                    strategy=strategy,
                    identity_entries=identity_view(),
                    restoring=True,
                    rebuilt=True,
                )
        except _BaseUrlNotResolved as exc:
            unresolved.append((route_id, exc))
            if replacing is not None and _entry_ids_free(identity_view(), route_id, current):
                candidate_entries[route_id] = current
            continue
        except Exception as exc:
            if not _is_unbuildable_route(exc):
                raise
            if strict:
                raise _StoredRouteUnbuildable(route_id, exc) from exc
            logger.warning(
                "Failed to apply provider route candidate for model=%s route_id=%s: %s",
                model_id,
                route_id,
                exc,
            )
            continue
        candidate_entries[route_id] = (candidate.adapter, candidate.weight, candidate.endpoint_id)
        prepared.append(candidate)

    while pending_configs:
        route_id, baseline_entry, row = pending_configs.pop(0)
        try:
            update = await _prepare_route_update(
                services,
                op_store,
                model_id=model_id,
                route_id=route_id,
                upstream_provider=str(row["provider"]),
                openrouter_sort=row.get("openrouter_sort"),
                base_url=str(row["base_url"]),
                api_key_id=row.get("api_key_id"),
                provider_model_id_override=str(row["provider_model_id"]),
                quota_limit_override=row.get("quota_limit"),
                concurrency_limit_override=row.get("concurrency_limit"),
                deployment_type_override=row.get("deployment_type"),
                deployment_type_inferred_override=bool(row.get("deployment_type_inferred", False)),
                removed_entry=baseline_entry,
                restoring=True,
                rebuilt=True,
                strategy=strategy,
            )
            # A runtime route holding the endpoint this edit moves to keeps it,
            # and the route serves its models.yaml target, as at boot.
            holder = _endpoint_holder(identity_view(), update.endpoint_id, except_route_id=route_id)
            if holder is not None:
                raise HTTPException(
                    status_code=409,
                    detail=f"route {holder!r} already uses endpoint id {update.endpoint_id!r}",
                )
        except _BaseUrlNotResolved as exc:
            unresolved.append((route_id, exc))
            current = live_by_id.get(route_id)
            kept = current is not None and _entry_ids_free(identity_view(), route_id, current)
            config_entries[route_id] = current if kept else baseline_entry
            continue
        except Exception as exc:
            if not _is_unbuildable_route(exc):
                raise
            if strict:
                raise _StoredRouteUnbuildable(route_id, exc) from exc
            logger.warning(
                "Failed to apply provider route config for model=%s route_id=%s: %s",
                model_id,
                route_id,
                exc,
            )
            config_entries[route_id] = baseline_entry
            continue
        _remember_override_row(update.adapter, row)
        config_entries[route_id] = (update.adapter, float(baseline_entry[1]), update.endpoint_id)
        prepared.append(update)

    # Runtime routes after the config routes, in the order they are served,
    # and new ones after them, in the order boot restores them.
    entries = [config_entries[route_id] for route_id in config_ids]
    entries += [
        candidate_entries[route_id] for route_id in live_ids if route_id in candidate_entries
    ]
    entries += [
        candidate_entries[str(row["route_id"])]
        for row in stored.candidates
        if str(row["route_id"]) in candidate_entries and str(row["route_id"]) not in live_by_id
    ]
    return entries, prepared, unresolved


async def _reconcile_live_model(
    services,
    op_store,
    model_id: str,
    route,
    stored: StoredModelRoutes,
    *,
    runtime: bool,
    on_install: Callable[[], None] | None = None,
) -> None:
    """Reconcile a model this process serves: keep what matches, rebuild what changed."""
    # The ordinary strategy key remains a valid cloud-only commit marker for
    # older workers. Never store a local candidate in their route tables.
    active = stored.nimbus if stored.nimbus and stored.nimbus["active"] else None
    if active:
        # Stop a stale cloud-only router (or one with a looser cap) from
        # accepting new work while we build its replacement. A failed build
        # stays closed until a subsequent reconciliation publishes safely.
        owner = _require_model_router_registry(services)
        current = owner.get_nimbus_params(model_id) or {}
        old_cap = current.get("cloud_max_input_tokens")
        cap = active["cloud_max_input_tokens"]
        if owner.get_router_name(model_id) != "nimbus" or (
            cap is not None and (old_cap is None or cap < old_cap)
        ):
            route.nimbus_policy_blocked = True
    strategy_change = _stored_strategy_change(services, model_id, stored.strategy)
    if (
        not active
        and strategy_change == "routewise"
        and not _stored_strategy_applies(services, model_id, strategy_change)
    ):
        # Routes are built for the strategy they will serve under.
        strategy_change = None
    strategy = (
        active["remote_strategy"]
        if active
        else strategy_change or _strategy_for_model(services, model_id)
    )
    live = _raw_route_entries(route)
    entries, prepared, unresolved = await _prepare_stored_entries(
        services, op_store, model_id, route, stored, runtime=runtime, strategy=strategy
    )
    if runtime and not entries:
        # No stored route builds: boot would not install the model either.
        await _retire_runtime_model(services, model_id, route)
        if unresolved:
            raise _RoutesNotResolved(model_id, unresolved)
        return

    params = None
    registry = services.model_router_registry
    local_unresolved: list[tuple[str, HTTPException]] = []
    local_pending = False
    if active:
        await _append_nimbus_engines(
            services,
            op_store,
            model_id,
            route,
            active,
            entries,
            prepared,
            restoring=True,
            unresolved=local_unresolved,
        )
        # An empty local pool is valid only while restoring a committed
        # engine that failed DNS. The Nimbus owner still enforces its cap.
        local_pending = bool(local_unresolved) and not any(
            adapter.config.admission == "nimbus" for adapter, _, _ in entries
        )
        params = _nimbus_params(services, model_id, active)
        registry = _require_model_router_registry(services)
        strategy_change = (
            "nimbus"
            if registry.get_router_name(model_id) != "nimbus"
            or registry.get_nimbus_params(model_id) != params
            else None
        )
    elif (
        strategy_change is None
        and registry is not None
        and registry.get_router_name(model_id) == "nimbus"
    ):
        catalog_params = registry.get_catalog_nimbus_params(model_id)
        if catalog_params is not None and registry.get_nimbus_params(model_id) != catalog_params:
            params = catalog_params
            strategy_change = "nimbus"

    model_overrides = _capability_overrides_by_model(stored.capability_rows)
    capability_overrides = model_overrides.get(model_id, {})
    required_role = (
        stored.required_role if runtime and stored.required_role != route.required_role else None
    )
    changed = (
        [(id(a), float(w), e) for a, w, e in entries] != [(id(a), float(w), e) for a, w, e in live]
        or capability_overrides != (getattr(route, CAPABILITY_OVERRIDES_ATTR, None) or {})
        or required_role is not None
        or local_pending != getattr(route, "nimbus_local_pending", False)
    )
    swapping = bool(
        strategy_change
        and (
            params is not None
            or getattr(route, "nimbus_local_pending", False)
            or any(_nimbus_engine(a) for a, _, _ in live)
        )
    )

    def publish() -> None:
        if not changed:
            return
        _publish_reconciled_entries(
            services,
            route,
            entries,
            capability_overrides=capability_overrides,
            required_role=required_role,
            prepared=prepared,
            refresh=not swapping,
            nimbus_local_pending=local_pending,
        )

    if swapping and strategy_change is not None:
        await _apply_model_router_strategy_locked(
            services,
            model_id,
            strategy_change,
            staged_entries=entries,
            nimbus_params=params,
            nimbus_local_pending=local_pending,
            on_commit=publish,
        )
    else:
        # Only standalone RouteWise accepts any route topology. Fixed and Nimbus
        # must validate against the reconciled routes, including any new cloud route.
        if strategy_change == "routewise":
            await _apply_stored_strategy(services, model_id, strategy_change)
        publish()
        if strategy_change is not None and strategy_change != "routewise":
            await _apply_stored_strategy(services, model_id, strategy_change)
        route.nimbus_policy_blocked = False
    if not runtime:
        apply_persisted_provider_route_removals(services, {model_id})
    if on_install is not None:
        on_install()
    if unresolved or local_unresolved:
        raise _RoutesNotResolved(
            model_id, unresolved + local_unresolved, nimbus_only=not unresolved
        )


async def reconcile_model_from_store(
    services, op_store, model_id: str, stored: StoredModelRoutes | None
) -> None:
    """Bring one model's live routes, router and capability overrides to its stored rows.

    Run by the routing synchronizer of every process, with the model's
    transition lock held. What already matches stays as it is: a route whose
    row is unchanged keeps its adapter, and a model whose strategy is unchanged
    keeps its router, with what it learned and the reservations it holds. What
    changed is built first and published in one swap, so no request sees the
    model half swapped, or a target the store has replaced in between.

    A stored route that cannot be built is left out with a warning, as boot
    leaves it out. A route whose host does not resolve keeps what it served (a
    config route that served nothing, its models.yaml target) while the rest is
    applied, and :class:`_RoutesNotResolved` is raised after, so the model is
    tried again. Any other failure raises before the model's table changes, so
    the model keeps serving what it served until a later reconcile.
    """
    stored = stored or StoredModelRoutes([], {}, [])
    route = services.router.routes.get(model_id)
    if route is not None and (
        not _is_canonical_model(model_id, route) or not getattr(route, "published", True)
    ):
        # An alias follows its canonical model; an unpublished route is a
        # runtime model this process is still creating.
        return
    if route is not None and not _is_runtime_created_route(route):
        await _reconcile_live_model(services, op_store, model_id, route, stored, runtime=False)
        return
    committed = bool(stored.candidates) and stored.required_role is not None
    if services.model_router_registry is not None and stored.strategy is None:
        committed = False
    if not committed:
        if route is not None:
            await _retire_runtime_model(services, model_id, route)
        return
    if route is None:
        await _install_runtime_model(services, op_store, model_id, stored)
        route = services.router.routes.get(model_id)
        if route is None or not stored.nimbus or stored.nimbus["active"]:
            return
    await _reconcile_live_model(services, op_store, model_id, route, stored, runtime=True)


async def _start_restored_routewise_routers(services) -> None:
    """Start restored RouteWise and Nimbus owners with their boot settings.

    A configured router may have been created lazily by ``get_router``.
    Attach and track it so quota refreshes run after a live restore.

    Only RouteWise needs the operational store and model settings. Each owner
    is tracked and started. ``start`` is idempotent, so a router that was
    already running only picks up the restored settings and any quota source a
    restored route added.
    """
    registry = services.model_router_registry
    routes = getattr(getattr(services, "router", None), "routes", None)
    if registry is None or not isinstance(routes, dict):
        return
    handled: set[int] = set()
    for model_id, route in list(routes.items()):
        if not _is_canonical_model(model_id, route):
            continue
        try:
            strategy = registry.get_router_name(model_id)
            if strategy not in ("routewise", "nimbus"):
                continue
            router_obj = registry.get_router(model_id)
        except Exception as exc:
            logger.warning(
                "Failed to load the router for model=%s after restore: %s",
                model_id,
                exc,
            )
            continue
        routewise_router = routewise_router_for(router_obj)
        if id(router_obj) in handled or not isinstance(router_obj, ManagedRouter):
            continue
        if routewise_router is None and strategy != "nimbus":
            continue
        handled.add(id(router_obj))
        if routewise_router is not None:
            routewise_router.attach_operational_store(services.operational_store)
            settings_resolver = services.routewise_settings_resolver
            if settings_resolver is not None:
                try:
                    await apply_routewise_settings_to_router(
                        settings_resolver,
                        registry,
                        model_id,
                        routewise_router,
                        # A running Nimbus owner treats start() as a no-op.
                        refresh_probe_task=routewise_router is not router_obj,
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to apply RouteWise settings for model=%s after restore: %s",
                        model_id,
                        exc,
                    )
        if id(router_obj) not in _managed_router_ids(services):
            services.managed_routers.append(router_obj)
        try:
            await router_obj.start()
        except EnvelopeNotCalibratedError as exc:
            logger.error(
                "RouteWise router for model=%s cannot start after restore: %s",
                model_id,
                exc,
            )
        except Exception as exc:
            logger.warning(
                "Failed to start the router for model=%s after restore: %s",
                model_id,
                exc,
            )
