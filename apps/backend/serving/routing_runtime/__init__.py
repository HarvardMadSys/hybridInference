"""HTTP-agnostic routing configuration parsing, snapshots, and sync primitives."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from .errors import (
    EffectiveRouteRefreshState,
    RoutesNotResolvedError,
    RoutingConflictError,
    RoutingRuntimeError,
    RoutingValidationError,
    effective_refresh_state,
    model_router_transition_lock,
    reload_effective_route_resolvers,
    reload_effective_route_state,
)
from .provider_specs import (
    OPENROUTER_API_BASE_URL,
    PROVIDER_TARGETS,
    ConfigProviderSpec,
    ProviderTarget,
    base_url_with_provider_default,
    config_managed_provider_names,
    config_route_provider_labels,
    configured_provider_specs,
    credential_owner,
    is_config_managed_provider,
    registry_provider_names,
    reserved_for_built_in_adapters,
    route_provider_slug,
    warn_of_custom_providers_under_reserved_names,
)
from .snapshot import (
    MODEL_REQUIRED_ROLE_SETTING_PREFIX,
    MODEL_ROUTER_STRATEGIES,
    MODEL_ROUTER_STRATEGY_SETTING_PREFIX,
    PROVIDERS_SCOPE,
    RoutingModelSnapshot,
    StoredModelRoutes,
    candidate_restore_sort_key,
    model_id_from_required_role_setting_key,
    model_id_from_strategy_setting_key,
    model_required_role_setting_key,
    model_strategy_setting_key,
    normalize_runtime_model_pricing,
    read_stored_model_routes,
)

ReconcileModelFn = Callable[[Any, Any, str, StoredModelRoutes | None], Awaitable[None]]

__all__ = [
    "MODEL_REQUIRED_ROLE_SETTING_PREFIX",
    "MODEL_ROUTER_STRATEGIES",
    "MODEL_ROUTER_STRATEGY_SETTING_PREFIX",
    "OPENROUTER_API_BASE_URL",
    "PROVIDERS_SCOPE",
    "PROVIDER_TARGETS",
    "ConfigProviderSpec",
    "EffectiveRouteRefreshState",
    "ProviderTarget",
    "ReconcileModelFn",
    "RoutesNotResolvedError",
    "RoutingConflictError",
    "RoutingModelSnapshot",
    "RoutingRuntimeError",
    "RoutingValidationError",
    "StoredModelRoutes",
    "base_url_with_provider_default",
    "candidate_restore_sort_key",
    "config_managed_provider_names",
    "config_route_provider_labels",
    "configured_provider_specs",
    "credential_owner",
    "effective_refresh_state",
    "is_config_managed_provider",
    "model_id_from_required_role_setting_key",
    "model_id_from_strategy_setting_key",
    "model_required_role_setting_key",
    "model_router_transition_lock",
    "model_strategy_setting_key",
    "normalize_runtime_model_pricing",
    "read_stored_model_routes",
    "registry_provider_names",
    "reload_effective_route_resolvers",
    "reload_effective_route_state",
    "reserved_for_built_in_adapters",
    "route_provider_slug",
    "warn_of_custom_providers_under_reserved_names",
]
