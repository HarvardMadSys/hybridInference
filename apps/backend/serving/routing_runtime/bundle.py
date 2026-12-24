"""Immutable published model bundles, atomic LiveRoutingTable, and ref-counted draining."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from routing.routers import FixedRouter, ManagedRouter, RouteConfig
from serving.adapters import dynamic_keys
from serving.utils import context as req_ctx
from serving.utils.logging import get_logger

from .fence import RoutingSecurityGate, stricter_role
from .snapshot import freeze_value, thaw_value

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from routing.protocols import RouterProtocol
    from routing.routewise.router import RouteWiseRuntimeState

    from .snapshot import SnapshotStamp
    from .specs import CompiledEndpoint

logger = get_logger(__name__)

__all__ = [
    "BASELINE_ENTRIES_ATTR",
    "CAPABILITY_OVERRIDES_ATTR",
    "REMOVED_ENTRIES_ATTR",
    "LiveRoutingTable",
    "PublishedModelBundle",
    "close_exclusive_adapter",
    "wrap_stream_with_bundle_lease",
]

#: Compatibility attributes read by Admin GET endpoints on RouteConfig.
BASELINE_ENTRIES_ATTR = "_provider_route_baseline_entries"
CAPABILITY_OVERRIDES_ATTR = "_provider_route_capability_overrides"
REMOVED_ENTRIES_ATTR = "_provider_route_removed_entries"


def _schedule_coro_safe(coro: Any) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        close = getattr(coro, "close", None)
        if callable(close):
            close()
        return
    task = loop.create_task(coro)
    task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)


class _BundleLease:
    """Idempotent in-flight reference lease keeping a ``PublishedModelBundle`` alive."""

    __slots__ = ("_bundle", "_released")

    def __init__(self, bundle: PublishedModelBundle) -> None:
        """Bind a new active lease to *bundle*."""
        self._bundle = bundle
        self._released = False

    @property
    def bundle(self) -> PublishedModelBundle:
        """Return the bound model bundle."""
        return self._bundle

    def fork(self) -> _BundleLease | None:
        """Fork a sibling in-flight lease on the exact bundle this lease holds."""
        if self._released:
            return None
        return self._bundle.try_fork_inflight_lease()

    def release(self) -> None:
        """Idempotently release this request's hold on the bundle."""
        if self._released:
            return
        self._released = True
        self._bundle._release_lease()

    def __enter__(self) -> PublishedModelBundle:
        return self._bundle

    def __exit__(self, *args: object) -> None:
        self.release()


class _BundleLeaseAsyncIterator:
    """Wrap an async iterator so each step runs with *lease* in its own ContextVar."""

    def __init__(self, inner: Any, lease: Any) -> None:
        self._inner = inner.__aiter__()
        self._lease = lease

    def __aiter__(self) -> _BundleLeaseAsyncIterator:
        return self

    async def __anext__(self) -> Any:
        with req_ctx.push_bundle_lease(self._lease):
            return await self._inner.__anext__()

    async def aclose(self) -> None:
        close = getattr(self._inner, "aclose", None)
        if callable(close):
            with req_ctx.push_bundle_lease(self._lease):
                await close()


def wrap_stream_with_bundle_lease(stream: Any, lease: Any | None) -> Any:
    """Bind *lease* into its own ContextVar per step of *stream* without touching ``req_ctx``."""
    if lease is None:
        return stream
    return _BundleLeaseAsyncIterator(stream, lease)


class PublishedModelBundle:
    """Complete, validated, atomic unit of publication for one canonical model."""

    def __init__(
        self,
        *,
        model_id: str,
        model_type: Literal["chat", "completion", "embedding"],
        origin: Literal["catalog", "runtime"],
        aliases: tuple[str, ...],
        required_role: str,
        strategy: str,
        stamp: SnapshotStamp,
        endpoints: tuple[CompiledEndpoint, ...],
        route: RouteConfig,
        route_table: FixedRouter,
        router: RouterProtocol,
        embedding_adapter: Any | None = None,
        nimbus_params: Mapping[str, Any] | None = None,
        capability_overrides: Mapping[str, Mapping[str, Any]] | None = None,
        nimbus_local_pending: bool = False,
    ) -> None:
        """Initialize a published bundle with ref-counted draining state."""
        self.model_id = model_id
        self.model_type = model_type
        self.origin = origin
        self.aliases = tuple(aliases)
        self.required_role = required_role
        self.strategy = strategy
        self.stamp = stamp
        self.endpoints = tuple(endpoints)
        self.route = route
        self.route_table = route_table
        self.router = router
        self.embedding_adapter = embedding_adapter
        self.nimbus_params = freeze_value(nimbus_params) if nimbus_params is not None else None
        self.capability_overrides = freeze_value(capability_overrides or {})
        self.nimbus_local_pending = bool(nimbus_local_pending)

        self._lock = threading.Lock()
        self._active_leases = 0
        self._retired = False
        self._drained = False
        self._on_drained: Any | None = None

    @property
    def active_leases(self) -> int:
        """Return the number of currently held in-flight request/stream leases."""
        with self._lock:
            return self._active_leases

    @property
    def retired(self) -> bool:
        """Return whether a newer bundle (or model deletion) has replaced this bundle."""
        with self._lock:
            return self._retired

    @property
    def drained(self) -> bool:
        """Return whether this bundle has retired and drained all in-flight leases."""
        with self._lock:
            return self._drained

    def acquire_lease(self) -> _BundleLease:
        """Acquire an in-flight lease on this bundle."""
        with self._lock:
            self._active_leases += 1
        return _BundleLease(self)

    def _try_acquire_active_lease(self) -> _BundleLease | None:
        with self._lock:
            if self._retired:
                return None
            self._active_leases += 1
        return _BundleLease(self)

    def try_fork_inflight_lease(self) -> _BundleLease | None:
        """Fork an in-flight child lease while this bundle has not yet drained."""
        with self._lock:
            if self._drained:
                return None
            self._active_leases += 1
        return _BundleLease(self)

    def _release_lease(self) -> None:
        callback = None
        with self._lock:
            if self._active_leases > 0:
                self._active_leases -= 1
            if self._retired and self._active_leases == 0 and not self._drained:
                self._drained = True
                callback = self._on_drained
                self._on_drained = None
        if callback is not None:
            callback(self)

    def mark_retired(self, on_drained: Any | None = None) -> None:
        """Mark this bundle retired; run *on_drained* immediately if idle, else upon drain."""
        callback = None
        with self._lock:
            self._retired = True
            if on_drained is not None and not self._drained:
                self._on_drained = on_drained
            if self._active_leases == 0 and not self._drained:
                self._drained = True
                callback = self._on_drained
                self._on_drained = None
        if callback is not None:
            callback(self)


_ADAPTER_CLOSE_LOCK = threading.Lock()


def close_exclusive_adapter(adapter: Any, key_provider: str | None) -> None:
    """Idempotently unregister and close an exclusive retired adapter at most once."""
    if key_provider:
        with contextlib.suppress(Exception):
            dynamic_keys.unregister_adapter_for_provider(key_provider, adapter)
    with _ADAPTER_CLOSE_LOCK:
        if getattr(adapter, "_routing_runtime_closed", False):
            return
        with contextlib.suppress(Exception):
            adapter._routing_runtime_closed = True
    aclose = getattr(adapter, "aclose", None)
    if callable(aclose):
        try:
            res = aclose()
            if asyncio.iscoroutine(res):
                _schedule_coro_safe(res)
        except Exception:
            logger.debug("Adapter aclose failed during bundle retirement", exc_info=True)
        return
    close = getattr(adapter, "close", None)
    if callable(close):
        try:
            res = close()
            if asyncio.iscoroutine(res):
                _schedule_coro_safe(res)
        except Exception:
            logger.debug("Adapter close failed during bundle retirement", exc_info=True)


@dataclass
class LiveRoutingTable:
    """Atomic process-local registry of ``PublishedModelBundle``s and per-model runtime state."""

    security_gate: RoutingSecurityGate = field(default_factory=RoutingSecurityGate)
    on_adapter_unregistered: Callable[[str], None] | None = None
    _lock: threading.RLock = field(default_factory=threading.RLock)
    _bundles: dict[str, PublishedModelBundle] = field(default_factory=dict)
    _alias_to_canonical: dict[str, str] = field(default_factory=dict)
    _routewise_states: dict[str, RouteWiseRuntimeState] = field(default_factory=dict)
    _baseline_adapter_ids: set[int] = field(default_factory=set)
    _retiring_bundles: set[PublishedModelBundle] = field(default_factory=set)

    def register_baseline_adapters(self, adapters: tuple[Any, ...] | list[Any]) -> None:
        """Remember catalog boot adapters so retiring an override never closes a baseline object."""
        with self._lock:
            for adapter in adapters:
                self._baseline_adapter_ids.add(id(adapter))

    def unregister_baseline_adapters(self, adapters: tuple[Any, ...] | list[Any]) -> None:
        """Release catalog boot adapters when their catalog model is permanently retired."""
        with self._lock:
            for adapter in adapters:
                self._baseline_adapter_ids.discard(id(adapter))

    def canonical_model_id(self, model_or_alias: str) -> str:
        """Resolve an alias to its canonical model id if published."""
        with self._lock:
            if model_or_alias in self._bundles:
                return model_or_alias
            return self._alias_to_canonical.get(model_or_alias, model_or_alias)

    def resolve(self, model_or_alias: str) -> PublishedModelBundle | None:
        """Return the currently published bundle for *model_or_alias* without acquiring a lease."""
        with self._lock:
            bundle = self._bundles.get(model_or_alias)
            if bundle is not None:
                return bundle
            canonical = self._alias_to_canonical.get(model_or_alias)
            return self._bundles.get(canonical) if canonical is not None else None

    def acquire(
        self, model_or_alias: str
    ) -> tuple[PublishedModelBundle, _BundleLease] | tuple[None, None]:
        """Atomically look up *model_or_alias* and acquire an in-flight lease before return."""
        with self._lock:
            bundle = self._bundles.get(model_or_alias)
            if bundle is None:
                canonical = self._alias_to_canonical.get(model_or_alias)
                if canonical is not None:
                    bundle = self._bundles.get(canonical)
            if bundle is None:
                return None, None
            lease = bundle._try_acquire_active_lease()
            if lease is None:
                return None, None
            return bundle, lease

    def effective_required_role_for_bundle(self, bundle: PublishedModelBundle | None) -> str | None:
        """Return the effective required role for *bundle*, honoring pending local tightenings."""
        if bundle is None or bundle.stamp.epoch == "boot":
            return None
        policy = self.security_gate.policy_for(bundle.model_id)
        if policy is not None:
            return stricter_role(bundle.required_role, policy.required_role)
        return bundle.required_role

    def all_bundles(self) -> dict[str, PublishedModelBundle]:
        """Return a shallow snapshot of ``{canonical_model_id: PublishedModelBundle}``."""
        with self._lock:
            return dict(self._bundles)

    def routewise_state_for(self, canonical_model_id: str) -> RouteWiseRuntimeState | None:
        """Return the active per-model ``RouteWiseRuntimeState`` for *canonical_model_id*."""
        with self._lock:
            return self._routewise_states.get(canonical_model_id)

    def set_routewise_state(self, canonical_model_id: str, state: RouteWiseRuntimeState) -> None:
        """Record the active per-model ``RouteWiseRuntimeState`` during initial seeding."""
        with self._lock:
            self._routewise_states[canonical_model_id] = state

    def live_adapter_ids(self) -> set[int]:
        """Return object ids of all adapters referenced by currently active bundles or baseline."""
        with self._lock:
            ids = set(self._baseline_adapter_ids)
            for bundle in self._bundles.values():
                for ep in bundle.endpoints:
                    ids.add(id(ep.adapter))
                if bundle.embedding_adapter is not None:
                    ids.add(id(bundle.embedding_adapter))
                    for backend in getattr(bundle.embedding_adapter, "backends", ()):
                        ids.add(id(backend))
            return ids

    def _on_bundle_drained(
        self,
        old_bundle: PublishedModelBundle,
        *,
        stop_router: bool,
    ) -> None:
        with self._lock:
            self._retiring_bundles.discard(old_bundle)
            still_live = self.live_adapter_ids()
            for other in self._retiring_bundles:
                if other is not old_bundle:
                    for ep in other.endpoints:
                        still_live.add(id(ep.adapter))

        unregistered_providers: set[str] = set()
        for ep in old_bundle.endpoints:
            if id(ep.adapter) not in still_live:
                close_exclusive_adapter(ep.adapter, ep.spec.key_provider)
                if ep.spec.key_provider:
                    unregistered_providers.add(ep.spec.key_provider)

        if unregistered_providers and callable(self.on_adapter_unregistered):
            for provider in unregistered_providers:
                with contextlib.suppress(Exception):
                    self.on_adapter_unregistered(provider)

        if stop_router and isinstance(old_bundle.router, ManagedRouter):
            _schedule_coro_safe(old_bundle.router.stop())

        with self._lock:
            if old_bundle.model_id not in self._bundles and not any(
                b.model_id == old_bundle.model_id for b in self._retiring_bundles
            ):
                self._routewise_states.pop(old_bundle.model_id, None)

    def publish(
        self,
        bundle: PublishedModelBundle,
        *,
        services: Any | None = None,
        before_visible_commit: Callable[[], None] | None = None,
    ) -> PublishedModelBundle | None:
        """Atomically publish *bundle* and schedule ref-counted retirement of any prior bundle."""
        previous_owner_to_stop: Any | None = None
        with self._lock:
            previous = self._bundles.get(bundle.model_id)

            # Run any fallible activation BEFORE mutating aliases, bundles, or credentials.
            activate = getattr(bundle.router, "activate_runtime_state", None)
            if callable(activate):
                previous_owner_to_stop = activate()

            if callable(before_visible_commit):
                before_visible_commit()

            if previous is not None:
                for old_alias in previous.aliases:
                    if self._alias_to_canonical.get(old_alias) == bundle.model_id:
                        self._alias_to_canonical.pop(old_alias, None)

            from serving.servers.routewise_compat import routewise_router_for

            rw_router = routewise_router_for(bundle.router)
            if rw_router is not None:
                self._routewise_states[bundle.model_id] = rw_router.runtime_state
                bind_lease = getattr(rw_router, "bind_bundle_lease_source", None)
                if callable(bind_lease):
                    bind_lease(
                        bundle._try_acquire_active_lease,
                        inflight_fork_source=bundle.try_fork_inflight_lease,
                    )
            else:
                existing_state = self._routewise_states.get(bundle.model_id)
                if existing_state is not None:
                    relinquished_owner, _ = existing_state.relinquish_owner()
                    if previous_owner_to_stop is None:
                        previous_owner_to_stop = relinquished_owner

            self._alias_to_canonical.pop(bundle.model_id, None)
            self._bundles[bundle.model_id] = bundle
            for alias in bundle.aliases:
                if alias != bundle.model_id:
                    self._alias_to_canonical[alias] = bundle.model_id

            if services is not None:
                self._mirror_publish_to_services_locked(bundle, previous, services)

            if previous is not None and previous is not bundle:
                self._retiring_bundles.add(previous)
                same_router = previous.router is bundle.router
                previous.mark_retired(
                    lambda retired, stop=not same_router: self._on_bundle_drained(
                        retired,
                        stop_router=stop,
                    )
                )

        if previous_owner_to_stop is not None and previous_owner_to_stop is not (
            previous.router if previous is not None else None
        ):
            stop_fn = getattr(previous_owner_to_stop, "stop", None)
            if callable(stop_fn):
                _schedule_coro_safe(stop_fn())

        return previous

    def retire(
        self,
        canonical_model_id: str,
        *,
        services: Any | None = None,
    ) -> PublishedModelBundle | None:
        """Atomically unlink *canonical_model_id* and drain in-flight leases before closing."""
        relinquished_owner: Any | None = None
        with self._lock:
            previous = self._bundles.pop(canonical_model_id, None)
            existing_state = self._routewise_states.get(canonical_model_id)
            if existing_state is not None:
                relinquished_owner, _ = existing_state.relinquish_owner()
            if previous is None and not any(
                b.model_id == canonical_model_id for b in self._retiring_bundles
            ):
                self._routewise_states.pop(canonical_model_id, None)
            self.security_gate.mark_model_retired(
                canonical_model_id,
                aliases=previous.aliases if previous is not None else (),
            )
            if previous is not None:
                for alias in previous.aliases:
                    if self._alias_to_canonical.get(alias) == canonical_model_id:
                        self._alias_to_canonical.pop(alias, None)
            if services is not None:
                self._mirror_retire_to_services_locked(canonical_model_id, previous, services)
            if previous is not None:
                self._retiring_bundles.add(previous)
                previous.mark_retired(
                    lambda retired: self._on_bundle_drained(retired, stop_router=True)
                )
        if relinquished_owner is not None and relinquished_owner is not (
            previous.router if previous is not None else None
        ):
            stop_fn = getattr(relinquished_owner, "stop", None)
            if callable(stop_fn):
                _schedule_coro_safe(stop_fn())
        return previous

    @staticmethod
    def _mirror_publish_to_services_locked(
        bundle: PublishedModelBundle,
        previous: PublishedModelBundle | None,
        services: Any,
    ) -> None:
        shared_router = getattr(services, "router", None)
        if shared_router is not None and hasattr(shared_router, "_lock"):
            with shared_router._lock:
                if previous is not None:
                    for old_alias in previous.aliases:
                        if old_alias != bundle.model_id:
                            shared_router.routes.pop(old_alias, None)
                            shared_router.embedding_routes.pop(old_alias, None)
                if bundle.model_type == "embedding":
                    shared_router.routes.pop(bundle.model_id, None)
                    if bundle.embedding_adapter is not None:
                        shared_router.embedding_routes[bundle.model_id] = bundle.route
                        for alias in bundle.aliases:
                            shared_router.embedding_routes[alias] = bundle.route
                    else:
                        shared_router.embedding_routes.pop(bundle.model_id, None)
                else:
                    shared_router.embedding_routes.pop(bundle.model_id, None)
                    shared_router.routes[bundle.model_id] = bundle.route
                    for alias in bundle.aliases:
                        shared_router.routes[alias] = bundle.route

        if bundle.model_type == "embedding":
            emb_map = getattr(services, "embedding_adapters", None)
            if emb_map is None and bundle.embedding_adapter is not None:
                emb_map = {}
                services.embedding_adapters = emb_map
            if isinstance(emb_map, dict):
                if previous is not None:
                    for old_alias in previous.aliases:
                        emb_map.pop(old_alias, None)
                if bundle.embedding_adapter is not None:
                    emb_map[bundle.model_id] = bundle.embedding_adapter
                    for alias in bundle.aliases:
                        emb_map[alias] = bundle.embedding_adapter
                else:
                    emb_map.pop(bundle.model_id, None)

        prior_cached_router: Any | None = None
        registry = getattr(services, "model_router_registry", None)
        if (
            registry is not None
            and bundle.model_type != "embedding"
            and isinstance(getattr(registry, "_router_overrides", None), dict)
            and isinstance(getattr(registry, "_cache", None), dict)
        ):
            prior_cached_router = registry._cache.get(bundle.model_id)
            configured = registry.get_configured_router_name(bundle.model_id)
            if bundle.strategy == configured and bundle.strategy != "nimbus":
                registry._router_overrides.pop(bundle.model_id, None)
                registry._nimbus_overrides.pop(bundle.model_id, None)
            elif bundle.strategy == "nimbus":
                catalog_nimbus = registry.get_catalog_nimbus_params(bundle.model_id)
                nimbus_dict = (
                    thaw_value(bundle.nimbus_params) if bundle.nimbus_params is not None else None
                )
                if configured == "nimbus" and nimbus_dict == catalog_nimbus:
                    registry._router_overrides.pop(bundle.model_id, None)
                    registry._nimbus_overrides.pop(bundle.model_id, None)
                else:
                    registry._router_overrides[bundle.model_id] = "nimbus"
                    if nimbus_dict is not None:
                        registry._nimbus_overrides[bundle.model_id] = nimbus_dict
            else:
                registry._router_overrides[bundle.model_id] = bundle.strategy
                registry._nimbus_overrides.pop(bundle.model_id, None)

            registry._alias_to_model.pop(bundle.model_id, None)
            for alias in bundle.aliases:
                if alias != bundle.model_id:
                    registry._alias_to_model[alias] = bundle.model_id
            registry._invalidate_router_cache(bundle.model_id)
            cached_router = (
                shared_router
                if (
                    bundle.strategy == "fixed"
                    and type(bundle.router) is FixedRouter
                    and shared_router is not None
                )
                else bundle.router
            )
            registry._cache[bundle.model_id] = cached_router
            for alias in bundle.aliases:
                registry._cache[alias] = cached_router
            registry._bump_router_revision(bundle.model_id)

        managed = getattr(services, "managed_routers", None)
        if isinstance(managed, list):
            stale_managed = [
                r
                for r in (
                    previous.router if previous is not None else None,
                    prior_cached_router,
                )
                if r is not None and r is not bundle.router
            ]
            if stale_managed:
                managed[:] = [r for r in managed if all(r is not s for s in stale_managed)]
            if isinstance(bundle.router, ManagedRouter) and all(
                r is not bundle.router for r in managed
            ):
                managed.append(bundle.router)

    @staticmethod
    def _mirror_retire_to_services_locked(
        canonical_model_id: str,
        previous: PublishedModelBundle | None,
        services: Any,
    ) -> None:
        shared_router = getattr(services, "router", None)
        aliases = previous.aliases if previous is not None else ()
        if shared_router is not None and hasattr(shared_router, "_lock"):
            with shared_router._lock:
                shared_router.routes.pop(canonical_model_id, None)
                shared_router.embedding_routes.pop(canonical_model_id, None)
                for alias in aliases:
                    shared_router.routes.pop(alias, None)
                    shared_router.embedding_routes.pop(alias, None)

        emb_map = getattr(services, "embedding_adapters", None)
        if isinstance(emb_map, dict):
            emb_map.pop(canonical_model_id, None)
            for alias in aliases:
                emb_map.pop(alias, None)

        registry = getattr(services, "model_router_registry", None)
        if registry is not None:
            clear_override = getattr(registry, "clear_router_override", None)
            if callable(clear_override):
                clear_override(canonical_model_id)
            if isinstance(getattr(registry, "_alias_to_model", None), dict) and isinstance(
                getattr(registry, "_cache", None), dict
            ):
                for alias in aliases:
                    registry._alias_to_model.pop(alias, None)
                    registry._cache.pop(alias, None)

        managed = getattr(services, "managed_routers", None)
        if isinstance(managed, list) and previous is not None:
            managed[:] = [r for r in managed if r is not previous.router]
