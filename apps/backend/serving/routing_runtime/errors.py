"""HTTP-agnostic domain exceptions and refresh helpers for routing configuration."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence


def model_router_transition_lock(services: Any, canonical_model_id: str) -> asyncio.Lock:
    """Return the process-local mutation lock for one canonical model."""
    return services.model_router_transition_locks.setdefault(
        canonical_model_id,
        asyncio.Lock(),
    )


@dataclass(slots=True)
class EffectiveRouteRefreshState:
    """Serialize snapshot publication and remember a failed RouteWise rebuild."""

    rebuild_pending: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _default_rebuild_routewise_routers(model_router_registry: Any | None) -> None:
    if model_router_registry is not None:
        model_router_registry.refresh_route_tables()


def effective_refresh_state(resolver: Any) -> EffectiveRouteRefreshState:
    """Share one lock and rebuild flag across periodic and admin reloads."""
    state = getattr(resolver, "_effective_refresh_state", None)
    if state is None:
        state = EffectiveRouteRefreshState()
        resolver._effective_refresh_state = state
    return state


async def reload_effective_route_state(
    resolver: Any,
    model_router_registry: Any | None,
    refresh_state: EffectiveRouteRefreshState | None = None,
    *,
    rebuild_fn: Callable[[Any | None], None] = _default_rebuild_routewise_routers,
) -> bool:
    """Reload one resolver snapshot and apply any pending RouteWise rebuild."""
    if refresh_state is None:
        refresh_state = effective_refresh_state(resolver)
    # Concurrent reads can publish an older snapshot over a newer one or make
    # the weight resolver discard the newer read as a concurrent admin write.
    async with refresh_state.lock:
        if await resolver.load_all():
            refresh_state.rebuild_pending = True
        if not refresh_state.rebuild_pending:
            return False
        rebuild_fn(model_router_registry)
        refresh_state.rebuild_pending = False
        return True


async def reload_effective_route_resolvers(
    services: Any,
    *,
    rebuild_fn: Callable[[Any | None], None] = _default_rebuild_routewise_routers,
) -> None:
    """Apply committed weights and exclusions before publishing new route tables."""
    registry = getattr(services, "model_router_registry", None)
    offload = getattr(services, "offload_route_resolver", None)
    if offload is not None:
        await offload.load_all()
    for attr in ("weight_override_resolver", "route_state_resolver", "disabled_provider_resolver"):
        resolver = getattr(services, attr, None)
        if callable(getattr(resolver, "load_all", None)):
            await reload_effective_route_state(resolver, registry, rebuild_fn=rebuild_fn)


class RoutingRuntimeError(Exception):
    """Base domain error raised by routing config and snapshot helpers.

    HTTP handlers convert this into ``fastapi.HTTPException`` using
    ``status_code`` and ``detail``, keeping ``serving/routing_runtime`` and
    ``serving/config`` free of FastAPI dependencies.
    """

    def __init__(self, detail: str, *, status_code: int = 422) -> None:
        """Initialize the error with a message and HTTP-equivalent status code."""
        self.status_code = int(status_code)
        self.detail = str(detail)
        super().__init__(self.detail)


class RoutingConflictError(RoutingRuntimeError):
    """Concurrent revision mismatch or managed Nimbus lease conflict (HTTP 409)."""

    def __init__(self, detail: str) -> None:
        """Initialize a 409 conflict error."""
        super().__init__(detail, status_code=409)


class RoutingValidationError(RoutingRuntimeError):
    """Semantic validation failure for routing bindings or configuration (HTTP 422)."""

    def __init__(self, detail: str) -> None:
        """Initialize a 422 validation error."""
        super().__init__(detail, status_code=422)


class RoutingUnavailableError(RoutingRuntimeError):
    """Transient store failure while reading routing snapshots (HTTP 503)."""

    def __init__(self, detail: str) -> None:
        """Initialize a 503 unavailable error."""
        super().__init__(detail, status_code=503)


class RoutesNotResolvedError(Exception):
    """Stored routes left as they were because their host did not resolve.

    Raised once the rest of the model is applied, so that the routing refresh
    tries the model again.
    """

    def __init__(
        self,
        model_id: str,
        unresolved: Sequence[tuple[str, Any]],
        *,
        nimbus_only: bool = False,
    ) -> None:
        """Record unresolved route hostnames for retry on the next refresh."""
        self.nimbus_only = nimbus_only
        routes = ", ".join(
            f"{route_id!r} ({getattr(exc, 'detail', str(exc))})" for route_id, exc in unresolved
        )
        super().__init__(f"model {model_id!r} waits for these routes' hosts to resolve: {routes}")
