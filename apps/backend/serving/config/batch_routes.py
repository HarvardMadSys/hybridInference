"""Which routes batch work may use: a per-route admin choice over a locality default.

A batch is work nobody waits on, so by default it runs only on the servers this
gateway runs itself and never spends a cloud provider's quota or money: a route
is batch-allowed when it is local (``is_local_endpoint``: its declared
``deployment_type``, or for ``auto`` its host). An administrator can allow or
forbid any route for batch work (``provider_route_batch_policies``); a route
with no stored choice follows its locality, so a route that moves keeps
following where it now points.

Interactive requests are untouched. A batch request is narrowed to its model's
batch-allowed routes through the routers' own per-request range
(``RoutingRequestOptions.endpoint_scope``), which every selection, retry,
fallback and offload path already honors, so routing gains no new rule. A batch
whose model has no batch-allowed route is refused when it is submitted, and an
item already queued fails with the same reason when its turn comes
(:func:`batch_route_refusal`), rather than waiting for a route that will never
come.

Routes are named by their route id (``routing.endpoints.route_id_for_adapter``)
under the model's canonical id, as the per-route admin state is. The snapshot is
read synchronously during routing, like ``RouteStateResolver``.

A lab route (``routing.endpoints.is_lab_route``) runs on a machine lent to batch
work (``serving.config.lab_machines``) and serves batch work only. It is
batch-allowed when the global lab machine switch and its machine's switch are
both on, and then by its stored choice, or else always: its locality is not
asked. Without the switches (no resolver) it is off. Only the shared
``FixedRouter`` serves it, so under any other strategy it is not batch-allowed
either (``lab_routes`` below). A model whose only batch routes are lab routes
switched off is *paused* rather than unavailable: its batches are accepted,
and its queued items wait (:func:`batch_route_paused`) instead of failing.
"""

from __future__ import annotations

from threading import RLock
from typing import TYPE_CHECKING, Any

from routing.endpoints import (
    endpoint_id_for_adapter,
    lab_machine_for_adapter,
    route_id_for_adapter,
)
from serving.adapters.upstream_limiter import is_local_endpoint
from serving.config.lab_machines import is_valid_machine_id
from serving.routing_runtime.view import (
    resolve_active_live_routing_table,
    resolve_readonly_model_view,
)
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from serving.adapters.base import BaseAdapter
    from serving.config.lab_machines import LabMachineResolver

logger = get_logger(__name__)

#: The item error code of a batch request its model cannot serve as batch work.
BATCH_ROUTE_UNAVAILABLE = "batch_route_unavailable"
#: The error code of a batch attempt whose model is paused: its only batch routes
#: are lab routes switched off. Never a final result: the item goes back.
BATCH_ROUTE_PAUSED = "batch_route_paused"
#: Seconds a queued item of a paused model waits before it is tried again.
BATCH_PAUSED_RETRY_SECONDS = 300.0


class BatchRoutesPaused(Exception):
    """A batch request's model has no batch route now only because lab machines are off.

    Raised as the cause of the ``HTTPException`` a batch surface answers with, so
    the batch worker gives the item back instead of failing it.
    """

    def __init__(self, model_id: str) -> None:
        """Name the paused model."""
        super().__init__(batch_route_paused_message(model_id))
        self.model_id = model_id


def default_batch_allowed(adapter: BaseAdapter) -> bool:
    """Whether a route with no stored choice may serve batch work: a local one.

    A lab route's default is True whatever its locality: its machine's switches
    decide (:meth:`BatchRouteResolver.allows`).
    """
    if lab_machine_for_adapter(adapter) is not None:
        return True
    config = adapter.config
    return is_local_endpoint(
        getattr(config, "base_url", None),
        deployment_type=getattr(config, "deployment_type", "auto"),
    )


class BatchRouteResolver:
    """Hold the per-route batch choices for synchronous reads during routing.

    A local write advances the generation, so a reload that read its rows before
    the write cannot undo it.
    """

    def __init__(self, store: Any, lab_machines: LabMachineResolver | None = None) -> None:
        self._store = store
        #: The lab machine switches; without them every lab route is off.
        self.lab_machines = lab_machines
        self._choices: dict[tuple[str, str], bool] = {}
        self._generation = 0
        self._lock = RLock()
        # "never" until a load is attempted, "failed" while none has succeeded.
        self._load_state = "never"

    @property
    def ready(self) -> bool:
        """Whether admin writes can build on the snapshot.

        False from a failed first load until a load succeeds: an unread
        snapshot is unknown, not empty. A later failed reload keeps the last
        good snapshot, and a resolver never asked to load holds what it is given.
        """
        with self._lock:
            return self._load_state != "failed"

    async def load_all(self) -> bool:
        """Reload every stored choice and return whether the snapshot changed.

        A local write during the read makes the rows stale, so they are read
        again: returning would hide a change another process made.

        Raises:
            RuntimeError: If local writes overlapped every read.
        """
        for _attempt in range(3):
            with self._lock:
                generation = self._generation
            try:
                rows = await self._store.list_all_provider_route_batch_policies()
            except Exception:
                with self._lock:
                    if self._load_state == "never":
                        self._load_state = "failed"
                raise
            choices = {
                (str(row["model_id"]), str(row["route_id"])): bool(row["batch_allowed"])
                for row in rows
            }
            with self._lock:
                if generation != self._generation:
                    continue
                changed = choices != self._choices
                self._choices = choices
                self._load_state = "loaded"
                return changed
        raise RuntimeError("local writes kept overlapping the read of the batch route choices")

    def choice(self, model_id: str, route_id: str) -> bool | None:
        """Return the stored choice for a route, or None when it follows its locality."""
        with self._lock:
            return self._choices.get((model_id, route_id))

    def set_choice(self, model_id: str, route_id: str, allowed: bool | None) -> None:
        """Update the snapshot after a successful admin write (None clears it)."""
        with self._lock:
            self._generation += 1
            if allowed is None:
                self._choices.pop((model_id, route_id), None)
            else:
                self._choices[(model_id, route_id)] = allowed

    def clear_route(self, model_id: str, route_id: str) -> None:
        """Forget the choice of a deleted route."""
        self.set_choice(model_id, route_id, None)

    def clear_model(self, model_id: str) -> None:
        """Forget every choice of a removed model."""
        with self._lock:
            self._generation += 1
            self._choices = {
                key: value for key, value in self._choices.items() if key[0] != model_id
            }

    def lab_machine_enabled(self, machine_id: str) -> bool:
        """Whether a lab machine's routes may serve batch work: both its switches on."""
        lab_machines = self.lab_machines
        return lab_machines is not None and lab_machines.machine_enabled(machine_id)

    def choice_allows(self, model_id: str, adapter: BaseAdapter) -> bool:
        """Whether the route's stored choice, or else its default, allows batch work.

        A lab route's machine switches are not asked: :meth:`allows` adds them.
        """
        choice = self.choice(model_id, route_id_for_adapter(adapter))
        return default_batch_allowed(adapter) if choice is None else choice

    def allows(self, model_id: str, adapter: BaseAdapter) -> bool:
        """Whether batch work may use this route of ``model_id`` (its canonical id).

        A lab route needs its machine switched on as well as its choice.
        """
        machine_id = lab_machine_for_adapter(adapter)
        if machine_id is not None and not self.lab_machine_enabled(machine_id):
            return False
        return self.choice_allows(model_id, adapter)


def route_batch_allowed(
    resolver: BatchRouteResolver | None,
    model_id: str,
    adapter: Any,
    *,
    lab_routes: bool = True,
) -> bool:
    """Whether batch work may use a route, by the resolver or else by its locality.

    ``lab_routes`` is False for a model the shared ``FixedRouter`` does not route
    (:func:`lab_routes_served`): a lab route then serves nothing. A lab route is
    off without a resolver, which holds its machine switches.
    """
    if lab_machine_for_adapter(adapter) is not None and (not lab_routes or resolver is None):
        return False
    if resolver is None:
        return default_batch_allowed(adapter)
    return resolver.allows(model_id, adapter)


def route_batch_paused(
    resolver: BatchRouteResolver | None,
    model_id: str,
    adapter: Any,
    *,
    lab_routes: bool = True,
) -> bool:
    """Whether a route would serve batch work but for its lab machine's switches.

    True only for a lab route whose stored choice allows it, of a model the
    shared ``FixedRouter`` routes, while the global switch or its machine's
    switch is off. An invalid machine id is never paused: no switch can turn
    it on.
    """
    if resolver is None or not lab_routes:
        return False
    machine_id = lab_machine_for_adapter(adapter)
    if machine_id is None or resolver.lab_machines is None:
        return False
    if not is_valid_machine_id(machine_id) or resolver.lab_machine_enabled(machine_id):
        return False
    return resolver.choice_allows(model_id, adapter)


def routes_paused(
    resolver: BatchRouteResolver | None,
    model_id: str,
    adapters: Any,
    *,
    lab_routes: bool = True,
) -> bool:
    """Whether a model's routes are paused: none batch-allowed, a lab route held back.

    That is, its batch work waits for an administrator to switch a lab machine
    back on, rather than for a route that will never come.
    """
    adapters = list(adapters)
    if any(
        route_batch_allowed(resolver, model_id, adapter, lab_routes=lab_routes)
        for adapter in adapters
    ):
        return False
    return any(
        route_batch_paused(resolver, model_id, adapter, lab_routes=lab_routes)
        for adapter in adapters
    )


def lab_routes_served(
    router: Any,
    registry: Any,
    model_id: str,
    *,
    app_services: Any | None = None,
    model_view: Any | None = None,
) -> bool:
    """Whether ``model_id``'s lab routes may serve its batch work at all.

    Only when the shared ``FixedRouter`` (*router*) routes the model: RouteWise,
    the hybrid composition and the nimbus router never select a lab route, so
    under them it serves nothing. Without a registry every model is routed by
    *router*. A registry that cannot answer counts as another strategy, so
    lab routes stay out.
    """
    if model_view is not None:
        return (
            getattr(model_view, "model_type", None) != "embedding"
            and getattr(model_view, "strategy", None) == "fixed"
            and not getattr(model_view, "uses_hybrid_composition", False)
        )
    active_table = resolve_active_live_routing_table(app_services, router)
    if active_table is not None:
        view = resolve_readonly_model_view(app_services, model_id, router, live_table=active_table)
        if view is None or view.model_type == "embedding":
            return False
        return view.strategy == "fixed" and not view.uses_hybrid_composition
    if registry is None:
        return True
    try:
        if registry.get_router_name(model_id) != "fixed":
            return False
        return registry.get_router(model_id) is router
    except Exception:
        logger.warning(
            "Could not tell which router serves model %s; its lab routes take no batch work",
            model_id,
            exc_info=True,
        )
        return False


def batch_endpoint_scope(
    router: Any, model_id: str, *, lab_routes: bool = True, text: bool = False
) -> frozenset[str] | None:
    """The endpoint ids of ``model_id``'s routes batch work may use.

    Every configured route counts, whatever its weight, circuit or admin state
    at the moment: those change by the minute and leave an item waiting, as they
    leave an interactive request failing over, while a route batch work may not
    use never serves it. ``None`` when ``router`` has no route table entry for
    the model (an embedding model, or a router without a route table), so the
    caller applies no range. ``lab_routes`` as for :func:`route_batch_allowed`.
    With ``text``, only the routes that serve a text completion
    (``serving.protocols.text_completions.serves_text_completions``) count.
    """
    routes = getattr(router, "routes", None)
    if not isinstance(routes, dict):
        return None
    route = routes.get(model_id)
    if route is None:
        return None
    canonical = getattr(route, "canonical_model_id", None) or model_id
    resolver = getattr(router, "batch_route_resolver", None)
    return frozenset(
        endpoint_id_for_adapter(adapter)
        for adapter in _route_adapters(route, text=text)
        if route_batch_allowed(resolver, canonical, adapter, lab_routes=lab_routes)
    )


def _route_adapters(route: Any, *, text: bool) -> list[Any]:
    """A route's adapters; with *text*, those that serve a text completion."""
    adapters = [adapter for adapter, _weight in route.adapters]
    if not text:
        return adapters
    from serving.protocols.text_completions import serves_text_completions

    return [adapter for adapter in adapters if serves_text_completions(adapter)]


def batch_scope_paused(
    router: Any, model_id: str, *, lab_routes: bool = True, text: bool = False
) -> bool:
    """Whether ``model_id``'s chat routes are paused for batch work (:func:`routes_paused`).

    With ``text``, only the routes that serve a text completion count.
    """
    routes = getattr(router, "routes", None)
    if not isinstance(routes, dict):
        return False
    route = routes.get(model_id)
    if route is None:
        return False
    canonical = getattr(route, "canonical_model_id", None) or model_id
    resolver = getattr(router, "batch_route_resolver", None)
    return routes_paused(
        resolver,
        canonical,
        _route_adapters(route, text=text),
        lab_routes=lab_routes,
    )


def any_batch_route(
    resolver: BatchRouteResolver | None,
    model_id: str,
    adapters: Any,
    *,
    lab_routes: bool = True,
) -> bool:
    """Whether any of ``model_id``'s route adapters may serve batch work."""
    return any(
        route_batch_allowed(resolver, model_id, adapter, lab_routes=lab_routes)
        for adapter in adapters
    )


def embedding_backends(adapter: Any) -> list[Any]:
    """The backends of an embedding model's adapter: a fallback chain's, or itself."""
    backends = getattr(adapter, "backends", None)
    return list(backends) if backends is not None else [adapter]


def batch_embedding_adapter(adapter: Any, model_id: str, router: Any) -> Any | None:
    """The adapter a batch embedding request may use, or None when no backend may serve it.

    An embedding model is not in the route table, so it has no stored choice to
    make (``batch_endpoint_scope`` answers None for it); its backends follow
    their locality. A fallback chain keeps the batch-allowed backends, in order.
    """
    from serving.servers.embedding_fallback import FallbackEmbeddingAdapter

    resolver = getattr(router, "batch_route_resolver", None)
    backends = embedding_backends(adapter)
    allowed = [backend for backend in backends if route_batch_allowed(resolver, model_id, backend)]
    if len(allowed) == len(backends):
        return adapter
    if not allowed:
        return None
    return allowed[0] if len(allowed) == 1 else FallbackEmbeddingAdapter(allowed)


def _view_endpoints(view: Any, *, text: bool) -> list[Any]:
    """A published model view's active endpoints; with *text*, those serving text completions."""
    endpoints = list(view.active_endpoints)
    if not text:
        return endpoints
    from serving.protocols.text_completions import serves_text_completions

    return [ep for ep in endpoints if serves_text_completions(ep)]


def batch_route_available(
    services: Any, model_id: str, *, embeddings: bool = False, text: bool = False
) -> bool:
    """Whether a batch item for ``model_id`` (its canonical id) has a route it may use.

    True for a model this gateway does not know at all: the dispatch fails such
    an item as unavailable, which says more than that it has no batch route.
    A text completion (*text*) may use only the routes that serve one.
    """
    router = getattr(services, "router", None)
    active_table = resolve_active_live_routing_table(services, router)
    if active_table is not None:
        view = resolve_readonly_model_view(services, model_id, router, live_table=active_table)
        resolver = getattr(router, "batch_route_resolver", None)
        if embeddings:
            if view is None or view.model_type != "embedding" or not view.has_embedding_adapter:
                return True
            return any_batch_route(resolver, view.model_id, view.active_endpoints)
        if view is None or view.model_type == "embedding":
            return True
        lab_ok = lab_routes_served(router, None, view.model_id, model_view=view)
        return any_batch_route(
            resolver, view.model_id, _view_endpoints(view, text=text), lab_routes=lab_ok
        )
    if embeddings:
        adapter = (getattr(services, "embedding_adapters", None) or {}).get(model_id)
        if adapter is None:
            return True
        resolver = getattr(router, "batch_route_resolver", None)
        return any_batch_route(resolver, model_id, embedding_backends(adapter))
    registry = getattr(services, "model_router_registry", None)
    scope = batch_endpoint_scope(
        router, model_id, lab_routes=batch_lab_routes(router, registry, model_id), text=text
    )
    return scope is None or bool(scope)


def batch_route_paused(services: Any, model_id: str, *, text: bool = False) -> bool:
    """Whether a batch item for ``model_id`` (its canonical id) waits for a lab machine.

    True when the model has no route batch work may use now only because its
    lab routes are switched off: the item is given back to wait, unspent, rather
    than failed as :data:`BATCH_ROUTE_UNAVAILABLE`. Embedding models have no lab
    routes (the catalog refuses them). A text completion (*text*) waits only for
    the routes that serve one.
    """
    router = getattr(services, "router", None)
    active_table = resolve_active_live_routing_table(services, router)
    if active_table is not None:
        view = resolve_readonly_model_view(services, model_id, router, live_table=active_table)
        if view is None or view.model_type == "embedding":
            return False
        if not any(lab_machine_for_adapter(ep) is not None for ep in view.active_endpoints):
            return False
        lab_ok = lab_routes_served(router, None, view.model_id, model_view=view)
        return routes_paused(
            getattr(router, "batch_route_resolver", None),
            view.model_id,
            _view_endpoints(view, text=text),
            lab_routes=lab_ok,
        )
    if not has_lab_routes(router, model_id):
        return False
    registry = getattr(services, "model_router_registry", None)
    return batch_scope_paused(
        router, model_id, lab_routes=lab_routes_served(router, registry, model_id), text=text
    )


def batch_may_use_lab_route(services: Any, model_id: str) -> bool:
    """Whether batch work for ``model_id`` (its canonical id) may run on a lab machine.

    True when one of its lab routes serves batch work now, or would once its
    machine is switched on (:func:`route_batch_paused`). Lab routes batch work
    never uses do not count: those of a model another strategy routes
    (:func:`lab_routes_served`), those its stored choice refuses, any without
    the switches, and any naming no valid machine.
    """
    router = getattr(services, "router", None)
    active_table = resolve_active_live_routing_table(services, router)
    if active_table is not None:
        view = resolve_readonly_model_view(services, model_id, router, live_table=active_table)
        if view is None or view.model_type == "embedding":
            return False
        if not any(lab_machine_for_adapter(ep) is not None for ep in view.active_endpoints):
            return False
        served = lab_routes_served(router, None, view.model_id, model_view=view)
        resolver = getattr(router, "batch_route_resolver", None)
        return any(
            lab_machine_for_adapter(ep) is not None
            and (
                route_batch_allowed(resolver, view.model_id, ep, lab_routes=served)
                or route_batch_paused(resolver, view.model_id, ep, lab_routes=served)
            )
            for ep in view.active_endpoints
        )
    if not has_lab_routes(router, model_id):
        return False
    route = router.routes[model_id]
    canonical = getattr(route, "canonical_model_id", None) or model_id
    served = lab_routes_served(router, getattr(services, "model_router_registry", None), model_id)
    resolver = getattr(router, "batch_route_resolver", None)
    return any(
        lab_machine_for_adapter(adapter) is not None
        and (
            route_batch_allowed(resolver, canonical, adapter, lab_routes=served)
            or route_batch_paused(resolver, canonical, adapter, lab_routes=served)
        )
        for adapter, _weight in route.adapters
    )


def has_lab_routes(router: Any, model_id: str) -> bool:
    """Whether ``model_id``'s entry in *router*'s route table has a lab route."""
    routes = getattr(router, "routes", None)
    route = routes.get(model_id) if isinstance(routes, dict) else None
    return route is not None and any(
        lab_machine_for_adapter(adapter) is not None for adapter, _weight in route.adapters
    )


def batch_lab_routes(router: Any, registry: Any, model_id: str) -> bool:
    """The ``lab_routes`` a batch request for ``model_id`` is routed with.

    :func:`lab_routes_served` for a model with a lab route, and True for any
    other, where it changes nothing, so the registry is asked only about models
    that have one.
    """
    if not has_lab_routes(router, model_id):
        return True
    return lab_routes_served(router, registry, model_id)


def batch_route_refusal(model_id: str) -> str:
    """The reason a batch request for ``model_id`` is refused or fails, worded once."""
    return (
        f"Model '{model_id}' has no route that batch requests may use. Batch requests run "
        "only on the routes an administrator allows for batch work (by default, the "
        "gateway's own servers)."
    )


def batch_route_paused_message(model_id: str) -> str:
    """Why a batch request for ``model_id`` waits instead of running, worded once."""
    return (
        f"Model '{model_id}' serves batch requests only on machines that are switched "
        "off for batch work right now; the request waits until one is switched on."
    )
