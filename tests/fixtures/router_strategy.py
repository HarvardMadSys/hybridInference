"""Give a standalone ModelRouterRegistry another routing strategy in unit tests."""

from __future__ import annotations

from typing import Any

from routing.strategies import build_router


def publish_strategy(
    reg: Any, model_id: str, strategy: str, nimbus_params: dict[str, Any] | None = None
) -> Any:
    """Apply ``strategy`` override on standalone *reg* for unit tests; return the router."""
    fixed, canonical = reg._shared_fixed, reg.canonical_model_id(model_id)
    router = fixed
    if strategy != "fixed":
        router = build_router(strategy, nimbus_params or {}, dependencies=reg._dependencies)
        router.attach_route_table(fixed, model_scope={canonical})
    if strategy == "nimbus":
        nimbus_params = router.params.model_dump()

    configured = reg.get_configured_router_name(canonical)
    if strategy == configured and strategy != "nimbus":
        reg._router_overrides.pop(canonical, None)
        reg._nimbus_overrides.pop(canonical, None)
    elif strategy == "nimbus":
        catalog_nimbus = reg.get_catalog_nimbus_params(canonical)
        if configured == "nimbus" and nimbus_params == catalog_nimbus:
            reg._router_overrides.pop(canonical, None)
            reg._nimbus_overrides.pop(canonical, None)
        else:
            reg._router_overrides[canonical] = "nimbus"
            if nimbus_params is not None:
                reg._nimbus_overrides[canonical] = dict(nimbus_params)
    else:
        reg._router_overrides[canonical] = strategy
        reg._nimbus_overrides.pop(canonical, None)

    reg._invalidate_router_cache(canonical)
    reg._cache[canonical] = router
    for alias, target in list(reg._alias_to_model.items()):
        if target == canonical:
            reg._cache[alias] = router
    return router
