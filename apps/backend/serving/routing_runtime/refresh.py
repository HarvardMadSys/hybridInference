"""Process-local routing transition locks and the reload of the effective route resolvers."""

from __future__ import annotations

import asyncio
from typing import Any

__all__ = [
    "model_router_transition_lock",
    "reload_effective_route_resolvers",
]


def model_router_transition_lock(services: Any, canonical_model_id: str) -> asyncio.Lock:
    """Return the process-local mutation lock for one canonical model."""
    return services.model_router_transition_locks.setdefault(
        canonical_model_id,
        asyncio.Lock(),
    )


async def _reload_resolver(resolver: Any) -> None:
    """Reload one resolver, after any reload of it already in flight."""
    lock = getattr(resolver, "_effective_reload_lock", None)
    if lock is None:
        lock = resolver._effective_reload_lock = asyncio.Lock()
    # Concurrent reads can publish an older snapshot over a newer one or make
    # the weight resolver discard the newer read as a concurrent admin write.
    async with lock:
        await resolver.load_all()


async def reload_effective_route_resolvers(services: Any) -> None:
    """Read the committed weights, exclusions and offload policies into their resolvers.

    No router is rebuilt here: each published bundle has its own detached route
    table, and ``RoutingReconciler`` replaces the bundle of a model that changed.
    """
    offload = getattr(services, "offload_route_resolver", None)
    if offload is not None:
        await offload.load_all()
    for attr in ("weight_override_resolver", "route_state_resolver", "disabled_provider_resolver"):
        resolver = getattr(services, attr, None)
        if callable(getattr(resolver, "load_all", None)):
            await _reload_resolver(resolver)
