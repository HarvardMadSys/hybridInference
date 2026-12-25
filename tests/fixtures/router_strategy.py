"""Give a model another routing strategy the way the running gateway does."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from routing.routers import RouteConfig
from routing.strategies import build_router
from serving.routing_runtime.bundle import LiveRoutingTable, PublishedModelBundle
from serving.routing_runtime.snapshot import SnapshotStamp


def publish_strategy(
    reg: Any, model_id: str, strategy: str, nimbus_params: dict[str, Any] | None = None
) -> Any:
    """Publish ``strategy`` for ``model_id`` as Admin's edit does; return the router.

    The live routing table is the one writer of a runtime strategy; it records
    it in the registry, whose readers these tests check.
    """
    fixed, canonical = reg._shared_fixed, reg.canonical_model_id(model_id)
    router = fixed
    if strategy != "fixed":
        router = build_router(strategy, nimbus_params or {}, dependencies=reg._dependencies)
        router.attach_route_table(fixed, model_scope={canonical})
    if strategy == "nimbus":
        nimbus_params = router.params.model_dump()
    bundle = PublishedModelBundle(
        model_id=canonical,
        model_type="chat",
        origin="catalog",
        aliases=tuple(alias for alias in ("alias",) if reg.canonical_model_id(alias) == canonical),
        required_role="free",
        strategy=strategy,
        stamp=SnapshotStamp(epoch="e"),
        endpoints=(),
        route=fixed.routes.get(canonical) or RouteConfig(adapters=[]),
        route_table=fixed,
        router=router,
        nimbus_params=nimbus_params,
    )
    LiveRoutingTable().publish(
        bundle, services=SimpleNamespace(router=fixed, model_router_registry=reg)
    )
    return router
