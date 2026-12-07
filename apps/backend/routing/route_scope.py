"""Candidate-range views over a read-only route table.

Every backend in a hybrid composition must be told which candidates it may
dispatch to. ``RouteTableView`` is already the composition port for that range,
but the process-scoped table carries every endpoint of every model, so a router
handed the whole table can select a candidate outside its own domain -- most
visibly RouteWise's active latency probe, which walks every endpoint it
classified.

``RouteScopeView`` narrows a table to one backend's candidates without copying
adapter state and without exposing a mutable route table: it implements the
same ``RouteTableView`` port, filters the immutable ``EffectiveRoute`` snapshot
by model and by endpoint, and delegates canonical-id resolution to the source.

Scope is expressed by endpoint identity or provider label, never inferred from a
hostname or URL. Callers decide what "local" and "cloud" mean for their
deployment and pass that decision in.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from routing.endpoints import endpoint_id_for_adapter
from routing.route_table import EffectiveRoute, RouteTableView

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable

    from serving.adapters.base import BaseAdapter

__all__ = [
    "CanonicalEndpointIds",
    "ObservationScope",
    "RouteScopeView",
    "adapter_in_endpoint_scope",
    "endpoint_ids_in_view",
    "freeze_endpoint_scope",
    "scope_view_for_endpoints",
]


class CanonicalEndpointIds(frozenset[str]):
    """A resolved grant whose entries name endpoints exclusively.

    Provider labels and custom endpoint IDs share a namespace. Once a caller
    has resolved its grant, treating an ID as a label can expand it again.
    """


def freeze_endpoint_scope(scope: Collection[str]) -> frozenset[str]:
    """Freeze a declared range while preserving an already resolved grant."""
    return scope if isinstance(scope, frozenset) else frozenset(scope)


class ObservationScope:
    """The endpoint/provider set a backend claims for feedback attribution.

    Distinct from :class:`RouteScopeView` on purpose. A view answers "which
    candidates may this router dispatch to"; an observation scope answers "did
    this backend serve that endpoint". The two can differ: a candidate the
    circuit breaker currently excludes is still this backend's own endpoint, so
    its feedback must land here rather than being broadcast.

    A scope entry may be a canonical endpoint id (``{model}:{location}``) or a
    provider label. The provider case needs an endpoint-to-provider index,
    because an observation carries only the canonical endpoint id: declaring
    ``{"local-service"}`` must claim ``combo-model:local-12003`` once that
    endpoint is known to belong to ``local-service``. Pass the adapters this
    backend serves to build the index up front; entries stay unresolved (and so
    unmatched) until an adapter for that endpoint has been seen.

    ``None`` means the backend declares no scope and claims every endpoint.
    That is correct for a backend that is the only one in its composition, and
    wrong for a hybrid one -- two always-claiming backends cannot be told apart
    from an observation alone. Prefer passing the explicit set.
    """

    __slots__ = ("_endpoint_providers", "_endpoints")

    def __init__(
        self,
        endpoint_scope: Collection[str] | None = None,
        *,
        adapters: Iterable[BaseAdapter] = (),
    ) -> None:
        self._endpoints = (
            freeze_endpoint_scope(endpoint_scope) if endpoint_scope is not None else None
        )
        self._endpoint_providers: dict[str, str] = {}
        if self._endpoints is not None:
            self.prime(adapters)

    @property
    def endpoint_scope(self) -> frozenset[str] | None:
        """Return the declared endpoints and provider labels, if any."""
        return self._endpoints

    def prime(self, adapters: Iterable[BaseAdapter]) -> None:
        """Rebuild the endpoint-to-provider index from ``adapters``.

        Authoritative, not incremental: the index describes the range as it is
        now, so an endpoint no longer present stops being claimed. Rebuilding
        also keeps the map bounded under repeated route churn, which appending
        would not.
        """
        if self._endpoints is None:
            return
        indexed: dict[str, str] = {}
        for adapter in adapters:
            endpoint_id = endpoint_id_for_adapter(adapter)
            provider = getattr(adapter.config, "provider", None)
            if isinstance(provider, str):
                indexed[endpoint_id] = provider
        self._endpoint_providers = indexed

    def includes_endpoint(self, endpoint_id: str) -> bool:
        """Return whether an endpoint id is inside the scope.

        An explicit entry matches by id. A provider entry matches once this
        endpoint has been indexed as belonging to that provider; an endpoint
        nothing has indexed stays outside the scope rather than being claimed
        by a backend that may not serve it.
        """
        endpoints = self._endpoints
        if endpoints is None:
            return True
        if endpoint_id in endpoints:
            return True
        if isinstance(endpoints, CanonicalEndpointIds):
            return False
        provider = self._endpoint_providers.get(endpoint_id)
        return provider is not None and provider in endpoints


def adapter_in_endpoint_scope(
    adapter: BaseAdapter,
    endpoint_scope: Collection[str],
) -> bool:
    """Return whether ``adapter`` belongs to an explicit endpoint/provider set.

    The set holds canonical endpoint ids (``{model}:{location}``) and provider
    labels. An empty set selects nothing: a backend whose range nobody declared
    must not silently fall back to the whole fleet.

    Matching an adapter directly is what makes a provider entry usable at all;
    :class:`ObservationScope` needs the adapter-derived index instead because an
    observation names only an endpoint id.
    """
    if not endpoint_scope:
        return False
    return endpoint_id_for_adapter(adapter) in endpoint_scope or (
        not isinstance(endpoint_scope, CanonicalEndpointIds)
        and getattr(adapter.config, "provider", None) in endpoint_scope
    )


def endpoint_ids_in_view(view: RouteTableView) -> frozenset[str]:
    """Return every endpoint id reachable through ``view``.

    Used for observation ownership, which is checked against the *intended*
    range: a candidate the circuit breaker or an empty weight currently
    excludes still belongs to its backend, so its feedback must land there
    instead of being broadcast to a backend that never serves it.
    """
    endpoints: set[str] = set()
    for route in view.iter_effective_routes():
        for adapter, _weight in route.adapters:
            endpoints.add(endpoint_id_for_adapter(adapter))
    return frozenset(endpoints)


def scope_view_for_endpoints(
    source: RouteTableView,
    endpoint_scope: Collection[str],
    *,
    model_scope: Collection[str] | None = None,
) -> RouteScopeView:
    """Build the candidate-range view a scoped backend should be bound to."""
    allowed = freeze_endpoint_scope(endpoint_scope)
    return RouteScopeView(
        source,
        filter=lambda adapter, _weight: adapter_in_endpoint_scope(adapter, allowed),
        model_scope=model_scope,
    )


class RouteScopeView:
    """Read-only ``RouteTableView`` restricted to one backend's candidates.

    Args:
        source: The table to project. Never mutated, never retained under an
            extra lock: filtering runs over the immutable snapshot the source
            already returns.
        filter: Candidate predicate applied to every ``(adapter, weight)`` pair.
            A route whose candidates are all filtered out is omitted entirely,
            so a scoped router cannot fall back to a model it does not own.
        model_scope: Optional canonical model ids this view exposes. ``None``
            keeps every model the source publishes.

    The projected snapshot is cached because ``RouteWiseRouter`` re-iterates the
    bound table on every route-table refresh and every probe-target walk. The
    cache never outlives a refresh: a backend rebinds a fresh view whenever it
    rebuilds from the table, and ``clear_cache()`` is available for callers
    that mutate the source table in place.

    Captured weights are preserved rather than renormalized. A cloud adapter
    weighted 0.5 next to a local adapter weighted 0.5 keeps 0.5 inside a
    cloud-scoped view, because that number is its share of the pool the
    operator configured -- not a share of what survived the filter.
    """

    def __init__(
        self,
        source: RouteTableView,
        *,
        filter: Callable[[BaseAdapter, float], bool],
        model_scope: Collection[str] | None = None,
    ) -> None:
        self._source = source
        self._filter = filter
        self._model_scope = frozenset(model_scope) if model_scope is not None else None
        self._cache: tuple[EffectiveRoute, ...] | None = None

    @property
    def source(self) -> RouteTableView:
        """Return the unfiltered table this view projects."""
        return self._source

    @property
    def model_scope(self) -> frozenset[str] | None:
        """Return the models this view exposes, or ``None`` for every model."""
        return self._model_scope

    def includes_model(self, model_id: str) -> bool:
        """Return whether ``model_id`` resolves to a model inside the scope."""
        if self._model_scope is None:
            return True
        return self._source.canonical_id(model_id) in self._model_scope

    def clear_cache(self) -> None:
        """Drop the projected snapshot so the next read re-filters the source."""
        self._cache = None

    def snapshot_cache(self) -> tuple[EffectiveRoute, ...] | None:
        """Return the currently cached projection so a failed refresh can restore it."""
        return self._cache

    def restore_cache(self, cached: tuple[EffectiveRoute, ...] | None) -> None:
        """Restore a previously snapshotted projection after a rejected refresh."""
        self._cache = cached

    def iter_effective_routes(self) -> tuple[EffectiveRoute, ...]:
        """Return the immutable, scope-filtered route snapshot."""
        cached = self._cache
        if cached is not None:
            return cached
        source = self._source
        scope = self._model_scope
        projected: list[EffectiveRoute] = []
        for route in source.iter_effective_routes():
            if scope is not None and route.canonical_model_id not in scope:
                continue
            adapters = tuple(
                (adapter, weight)
                for adapter, weight in route.adapters
                if self._filter(adapter, weight)
            )
            if not adapters:
                continue
            projected.append(
                EffectiveRoute(
                    route_key=route.route_key,
                    canonical_model_id=route.canonical_model_id,
                    adapters=adapters,
                )
            )
        snapshot = tuple(projected)
        self._cache = snapshot
        return snapshot

    def canonical_id(self, model_id: str) -> str:
        """Resolve aliases through the source table."""
        return self._source.canonical_id(model_id)
