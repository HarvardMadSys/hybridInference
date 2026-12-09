"""The RouteWise cloud domain: a scoped view over an existing RouteWise router.

Nimbus uses this wrapper to delegate cloud requests to RouteWise. It is also
available to the explicit ``hybrid_composition`` path. The accepted
[composable-routing design](../../../docs/agents/specs/2026-09-14-composable-hybrid-routing-design.zh.md)
uses ``TreeBackend(router=RouteWiseRouter(...))`` for a scoped pool and does
not require a RouteWise-specific CloudBackend subclass.

Selection, fallback, quota and concurrency accounting, hedging and streaming all
execute inside the wrapped RouteWiseRouter. This wrapper contributes two things
only: the candidate range and the delegation.

The wrapped router attach_route_table is called once with the scoped view, so
every route-derived structure it builds -- candidates, endpoint map, latency
profiles, resource pools and active probe targets -- is restricted to the
declared endpoint scope. It is not RouteWise architectural home: RouteWise is a
routing policy in its own right, able to choose across local and cloud
candidates, and a model with router: routewise keeps its existing entry point and
full candidate pool.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from routing.backends_domains import CloudBackend
from routing.endpoints import endpoint_id_for_adapter
from routing.route_scope import (
    CanonicalEndpointIds,
    RouteScopeView,
    adapter_in_endpoint_scope,
    freeze_endpoint_scope,
)
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

    from routing.decisions import RoutingTarget
    from routing.route_table import RouteTableView
    from routing.routers import RoutingObservation
    from routing.routewise.router import RouteWiseRouter

__all__ = ["RouteWiseCloudBackend"]

logger = get_logger(__name__)


class RouteWiseCloudBackend(CloudBackend):
    """RouteWise implementation of the cloud execution role.

    Selection, fallback, quota/concurrency accounting, hedging and streaming
    all execute inside the wrapped :class:`RouteWiseRouter`. This class
    contributes two things only: the candidate range and the delegation.

    Args:
        router: The RouteWise router to delegate to.
        table: Full read-only table the cloud candidates live in.
        endpoint_scope: Canonical endpoint ids or provider labels this backend may
            dispatch to, or a callable supplying the current range on refresh.
            A static range must be non-empty. An empty live range serves nothing.
        model_scope: Optional canonical model ids this backend owns.
        name: Backend identity reported in routing metadata and diagnostics.
        manage_lifecycle: When True this backend starts and stops the wrapped
            router. Default False: the composition root that built the router
            owns it, and this wrapper leaves the router's background work alone.

    The wrapped router's ``attach_route_table`` is called once with the scoped
    view, so every route-derived structure it builds -- candidates, endpoint
    map, latency profiles, resource pools and active probe targets -- is
    restricted to ``endpoint_scope``.
    """

    def __init__(
        self,
        router: RouteWiseRouter,
        *,
        table: RouteTableView,
        endpoint_scope: Collection[str] | Callable[[], Collection[str]],
        model_scope: Collection[str] | None = None,
        name: str = "cloud",
        manage_lifecycle: bool = False,
    ) -> None:
        if not callable(endpoint_scope) and not endpoint_scope:
            raise ValueError(
                "RouteWiseCloudBackend requires a non-empty endpoint_scope; "
                "declaring no cloud endpoints would let the backend fall back to "
                "every endpoint in the process route table"
            )
        super().__init__(router, name=name, manage_lifecycle=manage_lifecycle)
        self._table = table
        self._endpoint_scope = (
            endpoint_scope if callable(endpoint_scope) else freeze_endpoint_scope(endpoint_scope)
        )
        self._model_scope = frozenset(model_scope) if model_scope is not None else None
        self._view = self._build_view()
        self._allowed_endpoints_cache: dict[str, frozenset[str]] | None = None
        self._bind_view()

    @property
    def table(self) -> RouteTableView:
        """Return the full table this backend's candidates were drawn from."""
        return self._table

    @property
    def view(self) -> RouteScopeView:
        """Return the scope-restricted view bound to the wrapped router."""
        return self._view

    @property
    def router(self) -> RouteWiseRouter:
        """The RouteWise router bound to this cloud view."""
        return cast("RouteWiseRouter", self._router)

    @property
    def endpoint_scope(self) -> frozenset[str]:
        """Return the declared cloud endpoints and provider labels."""
        scope = self._endpoint_scope
        return freeze_endpoint_scope(scope()) if callable(scope) else scope

    def _build_view(self) -> RouteScopeView:
        """Project the declared cloud range out of the full route table."""
        return RouteScopeView(
            self._table,
            filter=lambda adapter, _weight: adapter_in_endpoint_scope(adapter, self.endpoint_scope),
            model_scope=self._model_scope,
        )

    def _bind_view(self) -> None:
        """Bind the current scoped view to the wrapped router."""
        attach = getattr(self._router, "attach_route_table", None)
        if callable(attach):
            attach(self._view, model_scope=self._model_scope)

    def refresh_route_table(self) -> None:
        """Rebuild route-derived state from the current route table.

        Mirrors ``RouteWiseRouter.refresh_route_table`` rather than re-binding
        the view: the view is live, so dropping its projection cache is enough
        to make the router's own refresh re-read the source table. Re-binding
        through ``attach_route_table`` would take that method's *attach* path,
        which clears ``pending_prefix_cache`` -- discarding the prefix-cache
        feedback of every in-flight request, a side effect a refresh does not
        have today.

        If the refreshed cloud routes fail validation, the previous valid view
        snapshot is restored and the error propagates so callers (such as Admin
        route edits) can roll back instead of emptying a healthy cloud pool.
        """
        previous_cache = self._view.snapshot_cache()
        previous_allowed = self._allowed_endpoints_cache
        self._view.clear_cache()
        self._allowed_endpoints_cache = None
        try:
            self.router.refresh_route_table()
        except Exception:
            self._view.restore_cache(previous_cache)
            self._allowed_endpoints_cache = previous_allowed
            logger.exception("Invalid RouteWise cloud routes for %s", self._model_scope)
            raise

    def canonical_id(self, model_id: str) -> str:
        """Resolve ``model_id`` through the cloud candidate view."""
        return self._view.canonical_id(model_id)

    def serves(self, model_id: str) -> bool:
        """Return whether the scoped cloud view includes ``model_id``."""
        return self._view.includes_model(model_id)

    def dispatch_scope(self, model_id: str) -> frozenset[str]:
        """Return the declared cloud endpoints for ``model_id``."""
        return self._endpoints_by_model().get(self.canonical_id(model_id), frozenset())

    def resolve_target(self, target: RoutingTarget, model_id: str) -> str | None:
        """Resolve a policy target inside the declared cloud range.

        Endpoint targets are checked against the same scoped view that bounds
        every other candidate decision here, so a local endpoint can never be
        accepted as a cloud target. Provider targets go through the wrapped
        router's own scope-aware resolution.
        """
        if target.endpoint_id:
            return (
                target.endpoint_id if target.endpoint_id in self.dispatch_scope(model_id) else None
            )
        resolver = getattr(self._router, "preferred_endpoint_for_provider", None)
        if callable(resolver) and target.provider:
            endpoint_id = resolver(model_id, target.provider)
            if endpoint_id is not None and endpoint_id in self.dispatch_scope(model_id):
                return endpoint_id
        return None

    def owns_model(self, model_id: str) -> bool:
        """Return whether the cloud range covers ``model_id``."""
        return self._view.includes_model(model_id)

    def allowed_endpoints(self) -> frozenset[str]:
        """Return every endpoint id inside the declared cloud range."""
        return frozenset().union(*self._endpoints_by_model().values())

    def _endpoints_by_model(self) -> dict[str, frozenset[str]]:
        if self._allowed_endpoints_cache is None:
            self._allowed_endpoints_cache = {
                route.canonical_model_id: CanonicalEndpointIds(
                    endpoint_id_for_adapter(adapter) for adapter, _weight in route.adapters
                )
                for route in self._view.iter_effective_routes()
            }
        return self._allowed_endpoints_cache

    def owns_observation(self, obs: RoutingObservation) -> bool:
        """Return whether ``obs`` belongs to the declared cloud range."""
        return obs.endpoint_id in self.dispatch_scope(obs.model_id)
