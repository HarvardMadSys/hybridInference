"""Process-local routing transition locks and effective route resolver refresh helpers."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .snapshot import StoredModelRoutes

ReconcileModelFn = Callable[[Any, Any, str, "StoredModelRoutes | None"], Awaitable[None]]

__all__ = [
    "EffectiveRouteRefreshState",
    "ReconcileModelFn",
    "effective_refresh_state",
    "model_router_transition_lock",
    "reload_effective_route_resolvers",
    "reload_effective_route_state",
]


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
