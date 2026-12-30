"""HTTP-agnostic request checkout, atomic rebind, and stream lease handoff.

This module owns the per-request lifecycle contract on top of
:mod:`serving.routing_runtime.bundle`:

- :func:`checkout_model` and :func:`checkout_embedding_model` bind a request
  to a single published :class:`~serving.routing_runtime.bundle.PublishedModelBundle`
  version (or fall back to an isolated router in unit tests without a matching
  published bundle) and return a :class:`BoundRequestExecution` context manager.
- :meth:`BoundRequestExecution.try_rebind` supports pre-dispatch model rebinds
  (such as small-budget reasoning reroutes) while holding the original lease,
  validating on the candidate bundle version, and atomically swapping binding
  plus releasing the prior lease with no ``await`` between swap and commit.
- :meth:`BoundRequestExecution.handoff` synchronously transfers lease ownership
  to an already-constructed closeable stream object.
- :meth:`BoundRequestExecution.fork_child_execution` forks a sibling lease from
  an active lease on the exact same bundle for same-version continuation passes
  (such as Nimbus local-decline cloud spillover).
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any, TypeVar

from serving.config.settings import has_role
from serving.model_access import ModelAccessDenial, model_access_denial, route_canonical_model_id
from serving.reserved_models import is_model_reserved_for
from serving.utils import context as req_ctx

from .bundle import LiveRoutingTable, PublishedModelBundle, wrap_stream_with_bundle_lease
from .view import resolve_active_live_routing_table

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping
    from contextlib import AbstractContextManager

    from routing.routers import RouteConfig

    from .fence import RoutingSecurityGate

__all__ = [
    "BoundRequestExecution",
    "acquire_shadow_target_lease",
    "boot_epoch_role_denied",
    "checkout_embedding_model",
    "checkout_model",
    "resolve_live_routing_table",
]


def boot_epoch_role_denied(
    live_table: LiveRoutingTable | None,
    bundle: PublishedModelBundle | None,
    canonical_model_id: str,
    user_ctx: Mapping[str, Any] | None,
) -> bool:
    """Return whether a boot-epoch bundle's security-gate role fence denies *user_ctx*."""
    if live_table is None or bundle is None or bundle.stamp.epoch != "boot":
        return False
    policy = live_table.security_gate.policy_for(canonical_model_id)
    if policy is None:
        return False
    user_dict = (
        user_ctx
        if isinstance(user_ctx, dict)
        else (dict(user_ctx) if user_ctx is not None else None)
    )
    return not is_model_reserved_for(canonical_model_id, user_dict) and not has_role(
        (user_dict or {}).get("role") or "free", policy.required_role
    )


_T = TypeVar("_T")
_StreamT = TypeVar("_StreamT")


def resolve_live_routing_table(
    app_services: Any | None, router_exec: Any
) -> LiveRoutingTable | None:
    """Return *app_services*'s ``LiveRoutingTable`` when *router_exec* wraps its live router."""
    if app_services is None:
        return None
    live_table = getattr(app_services, "live_routing_table", None)
    if live_table is None:
        return None
    underlying_router = getattr(router_exec, "_router", router_exec)
    if underlying_router is getattr(app_services, "router", None):
        return live_table
    return None


class _BoundLeaseScope:
    """Read-only lease context helper for dispatchers that never own lease release."""

    __slots__ = ("_lease",)

    def __init__(self, lease: Any | None) -> None:
        self._lease = lease

    @property
    def lease(self) -> Any | None:
        """Return the bound bundle lease, if any."""
        return self._lease

    def push_context(self) -> AbstractContextManager[None]:
        """Push the bound lease into ``req_ctx`` without binding helper tasks as lease owners."""
        return req_ctx.push_bundle_lease(self._lease, bind_task=False)

    def wrap_stream(self, stream: Any) -> Any:
        """Wrap *stream* so each step executes with the bound lease in ``req_ctx``."""
        return wrap_stream_with_bundle_lease(stream, self._lease)


class _StreamLeaseOwner:
    """Stream-side owner of a handed-off bundle lease, supporting idempotent release and fork."""

    __slots__ = (
        "_app_services",
        "_bundle",
        "_effective_router_exec",
        "_lease",
        "_live_table",
        "_lookup_key",
        "_raw_router_exec",
        "_released",
        "_requested_model",
        "_route",
    )

    def __init__(
        self,
        *,
        lease: Any | None,
        bundle: PublishedModelBundle | None,
        raw_router_exec: Any,
        app_services: Any | None,
        live_table: LiveRoutingTable | None,
        requested_model: str,
        lookup_key: str,
        route: RouteConfig | None,
        effective_router_exec: Any,
    ) -> None:
        self._lease = lease
        self._bundle = bundle
        self._raw_router_exec = raw_router_exec
        self._app_services = app_services
        self._live_table = live_table
        self._requested_model = requested_model
        self._lookup_key = lookup_key
        self._route = route
        self._effective_router_exec = effective_router_exec
        self._released = False

    def bind_current_task(self) -> None:
        """Record the currently running task as driving this handed-off stream lease."""
        if not self._released and self._lease is not None:
            bind = getattr(self._lease, "bind_current_task", None)
            if callable(bind):
                bind()

    def wrap_stream(self, stream: Any) -> Any:
        """Wrap *stream* with the handed-off bundle lease while it remains active."""
        if self._released or self._lease is None:
            return stream
        return wrap_stream_with_bundle_lease(stream, self._lease)

    def shutdown_force_close_event(self) -> Any | None:
        """Return the bound lease's Stage-3 shutdown force-close event while active."""
        if self._released or self._lease is None:
            return None
        fn = getattr(self._lease, "shutdown_force_close_event", None)
        return fn() if callable(fn) else None

    def enter_reader_close(self) -> None:
        """Notify the bound lease that cancelled reader teardown is in progress."""
        if not self._released and self._lease is not None:
            fn = getattr(self._lease, "enter_reader_close", None)
            if callable(fn):
                fn()

    def exit_reader_close(self) -> None:
        """Notify the bound lease that cancelled reader teardown has finished."""
        if self._lease is not None:
            fn = getattr(self._lease, "exit_reader_close", None)
            if callable(fn):
                fn()

    def release(self) -> None:
        """Idempotently release the handed-off bundle lease."""
        if self._released:
            return
        self._released = True
        lease = self._lease
        self._lease = None
        if lease is not None:
            lease.release()

    def fork_child_execution(self) -> BoundRequestExecution:
        """Fork an independent child execution on the exact same bundle before release."""
        if self._bundle is not None:
            if self._released or self._lease is None:
                raise RuntimeError("Cannot fork child execution from a released stream lease")
            child_lease = self._lease.fork()
            if child_lease is None:
                raise RuntimeError("Cannot fork child execution from a drained bundle")
            return BoundRequestExecution(
                requested_model=self._requested_model,
                lookup_key=self._lookup_key,
                bundle=self._bundle,
                lease=child_lease,
                route=self._bundle.route,
                effective_router_exec=self._bundle.route_table,
                embedding_adapter=self._bundle.embedding_adapter,
                live_table=self._live_table,
                raw_router_exec=self._raw_router_exec,
                app_services=self._app_services,
            )
        return BoundRequestExecution(
            requested_model=self._requested_model,
            lookup_key=self._lookup_key,
            bundle=None,
            lease=None,
            route=self._route,
            effective_router_exec=self._effective_router_exec,
            embedding_adapter=None,
            live_table=self._live_table,
            raw_router_exec=self._raw_router_exec,
            app_services=self._app_services,
        )


class BoundRequestExecution:
    """Version-pinned request execution owning one checked-out ``PublishedModelBundle`` lease."""

    __slots__ = (
        "_app_services",
        "_handed_off",
        "_lease",
        "_raw_router_exec",
        "_released",
        "bundle",
        "effective_router_exec",
        "embedding_adapter",
        "live_table",
        "lookup_key",
        "requested_model",
        "route",
    )

    def __init__(
        self,
        *,
        requested_model: str,
        lookup_key: str,
        bundle: PublishedModelBundle | None,
        lease: Any | None,
        route: RouteConfig | None,
        effective_router_exec: Any,
        embedding_adapter: Any | None,
        live_table: LiveRoutingTable | None,
        raw_router_exec: Any,
        app_services: Any | None,
    ) -> None:
        """Initialize a bound request execution."""
        self.requested_model = requested_model
        self.lookup_key = lookup_key
        self.bundle = bundle
        self._lease = lease
        self.route = route
        self.effective_router_exec = effective_router_exec
        self.embedding_adapter = embedding_adapter
        self.live_table = live_table
        self._raw_router_exec = raw_router_exec
        self._app_services = app_services
        self._handed_off = False
        self._released = False

    @property
    def canonical_model_id(self) -> str:
        """Return the canonical model id pinned by this execution."""
        if self.bundle is not None:
            return self.bundle.model_id
        if self.route is not None:
            return route_canonical_model_id(self.route, self.lookup_key)
        return self.lookup_key

    @property
    def security_gate(self) -> RoutingSecurityGate | None:
        """Return the active ``RoutingSecurityGate`` governing outbound attempts."""
        if self.live_table is not None:
            return self.live_table.security_gate
        return getattr(self.effective_router_exec, "dispatch_gate", None)

    @property
    def effective_required_role(self) -> str | None:
        """Return the effective required role for the bound bundle, honoring local fences."""
        if self.live_table is not None:
            return self.live_table.effective_required_role_for_bundle(self.bundle)
        if self.bundle is not None and self.bundle.stamp.epoch != "boot":
            return self.bundle.required_role
        return None

    @property
    def reasoning_policy(self) -> Any | None:
        """Return the bound bundle's compiled reasoning policy when available."""
        return getattr(self.bundle, "reasoning_policy", None)

    @property
    def handed_off(self) -> bool:
        """Return whether lease ownership has been transferred to a stream object."""
        return self._handed_off

    @property
    def released(self) -> bool:
        """Return whether this execution no longer holds an active lease."""
        return self._released or self._handed_off

    def release(self) -> None:
        """Idempotently release this execution's bundle lease unless already handed off."""
        if self._handed_off or self._released:
            return
        self._released = True
        lease = self._lease
        self._lease = None
        if lease is not None:
            lease.release()

    def __enter__(self) -> BoundRequestExecution:
        return self

    def __exit__(self, *args: object) -> None:
        if not self._handed_off:
            self.release()

    async def __aenter__(self) -> BoundRequestExecution:
        return self

    async def __aexit__(self, *args: object) -> None:
        if not self._handed_off:
            self.release()

    def _require_active(self, action: str) -> None:
        if self._handed_off:
            raise RuntimeError(f"Cannot {action} after lease handoff")
        if self._released:
            raise RuntimeError(f"Cannot {action} after execution release")

    @property
    def lease(self) -> Any | None:
        """Return the active bundle lease bound to this execution, if any."""
        return self._lease

    def lease_scope(self) -> _BoundLeaseScope:
        """Return a read-only lease scope helper for dispatchers on this execution."""
        self._require_active("create lease scope")
        return _BoundLeaseScope(self._lease)

    def push_lease_context(self) -> AbstractContextManager[None]:
        """Push this execution's active bundle lease into ``req_ctx``."""
        self._require_active("push lease context")
        return req_ctx.push_bundle_lease(self._lease)

    def wrap_stream(self, stream: Any) -> Any:
        """Wrap *stream* so each step executes with this execution's lease in ``req_ctx``."""
        self._require_active("wrap stream")
        return wrap_stream_with_bundle_lease(stream, self._lease)

    def active_router(
        self,
        *,
        pin_provider: str | None = None,
        model_router_registry: Any | None = None,
        shadow_override: bool = False,
    ) -> Any:
        """Resolve the router instance to execute chat/completions requests against."""
        if shadow_override and model_router_registry is not None:
            return model_router_registry.get_router(self.lookup_key)
        if self.bundle is not None:
            return self.effective_router_exec if pin_provider is not None else self.bundle.router
        if model_router_registry is not None and pin_provider is None:
            return model_router_registry.get_router(self.lookup_key)
        return self.effective_router_exec

    async def check_access(
        self,
        user_ctx: Mapping[str, Any] | None,
        *,
        visibility_resolver: Any | None = None,
        grant_scope: bool = True,
    ) -> ModelAccessDenial | None:
        """Run the shared access gate against this execution's bound route and role."""
        if self.route is None:
            return None
        user_dict = (
            user_ctx
            if isinstance(user_ctx, dict)
            else (dict(user_ctx) if user_ctx is not None else None)
        )
        denial = await model_access_denial(
            self.route,
            self.lookup_key,
            user_dict,
            visibility_resolver=visibility_resolver,
            effective_required_role=self.effective_required_role,
            grant_scope=grant_scope,
        )
        if denial is None and boot_epoch_role_denied(
            self.live_table, self.bundle, self.canonical_model_id, user_dict
        ):
            return ModelAccessDenial.ROLE
        return denial

    async def try_rebind(
        self,
        target_model: str,
        *,
        validator: Callable[[BoundRequestExecution], Awaitable[_T | None]],
        on_commit: Callable[[BoundRequestExecution, _T], None] | None = None,
        alias_normalizer: Callable[[str], str] | None = None,
        recoverable_exceptions: tuple[type[BaseException], ...] = (),
    ) -> tuple[bool, _T | None]:
        """Atomically rebind to *target_model* before dispatch while holding the original lease.

        Acquires a candidate execution for *target_model*, runs *validator*
        against that candidate's exact bound bundle version, and on success
        synchronously swaps this execution's binding, runs *on_commit*, and
        releases the old lease with no ``await`` in between.

        Recoverable refusals (``validator`` returning ``None`` or raising a type
        in *recoverable_exceptions*) release only the candidate lease and leave
        this execution untouched. Cancellations and unexpected exceptions
        release the candidate lease and propagate outward.
        """
        self._require_active("rebind")
        candidate = checkout_model(
            target_model,
            router_exec=self._raw_router_exec,
            app_services=self._app_services,
            alias_normalizer=alias_normalizer,
        )
        try:
            validated = await validator(candidate)
        except BaseException as exc:
            candidate.release()
            if recoverable_exceptions and isinstance(exc, recoverable_exceptions):
                return False, None
            raise
        if validated is None:
            candidate.release()
            return False, None

        old_lease = self._lease
        self.requested_model = candidate.requested_model
        self.lookup_key = candidate.lookup_key
        self.bundle = candidate.bundle
        self._lease = candidate._lease
        self.route = candidate.route
        self.effective_router_exec = candidate.effective_router_exec
        self.embedding_adapter = candidate.embedding_adapter
        candidate._handed_off = True
        candidate._lease = None
        try:
            if on_commit is not None:
                on_commit(self, validated)
        finally:
            if old_lease is not None:
                old_lease.release()
        return True, validated

    def handoff(
        self,
        target: _StreamT,
        *,
        bind_owner: Callable[[_StreamT, Any], None] | None = None,
    ) -> _StreamT:
        """Synchronously transfer lease ownership from this execution to *target*.

        Once handed off, exiting this execution context does not release the
        lease, and subsequent ``handoff`` or ``try_rebind`` calls raise
        ``RuntimeError``. If attaching the lease owner to *target* fails, this
        execution retains ownership and releases it on exit.
        """
        self._require_active("handoff")
        owner = _StreamLeaseOwner(
            lease=self._lease,
            bundle=self.bundle,
            raw_router_exec=self._raw_router_exec,
            app_services=self._app_services,
            live_table=self.live_table,
            requested_model=self.requested_model,
            lookup_key=self.lookup_key,
            route=self.route,
            effective_router_exec=self.effective_router_exec,
        )
        if bind_owner is not None:
            bind_owner(target, owner)
        else:
            target.bind_stream_lease(owner)  # type: ignore[attr-defined]
        self._handed_off = True
        self._lease = None
        return target

    def fork_child_execution(self) -> BoundRequestExecution:
        """Fork a sibling execution on the exact same bundle while this lease is live."""
        self._require_active("fork child execution")
        if self.bundle is not None:
            if self._lease is None:
                raise RuntimeError("Missing active bundle lease on bound execution")
            child_lease = self._lease.fork()
            if child_lease is None:
                raise RuntimeError("Cannot fork child execution from a drained bundle")
            return BoundRequestExecution(
                requested_model=self.requested_model,
                lookup_key=self.lookup_key,
                bundle=self.bundle,
                lease=child_lease,
                route=self.bundle.route,
                effective_router_exec=self.bundle.route_table,
                embedding_adapter=self.bundle.embedding_adapter,
                live_table=self.live_table,
                raw_router_exec=self._raw_router_exec,
                app_services=self._app_services,
            )
        return BoundRequestExecution(
            requested_model=self.requested_model,
            lookup_key=self.lookup_key,
            bundle=None,
            lease=None,
            route=self.route,
            effective_router_exec=self.effective_router_exec,
            embedding_adapter=self.embedding_adapter,
            live_table=self.live_table,
            raw_router_exec=self._raw_router_exec,
            app_services=self._app_services,
        )


def checkout_model(
    model_id: str,
    *,
    router_exec: Any,
    app_services: Any | None = None,
    alias_normalizer: Callable[[str], str] | None = None,
) -> BoundRequestExecution:
    """Check out a version-pinned chat/completion execution for *model_id*."""
    lookup_key = alias_normalizer(model_id) if alias_normalizer is not None else model_id
    active_table = resolve_active_live_routing_table(app_services, router_exec)
    live_table = (
        active_table
        if active_table is not None
        else resolve_live_routing_table(app_services, router_exec)
    )
    bound_bundle: PublishedModelBundle | None = None
    bundle_lease: Any | None = None
    if active_table is not None:
        cand_bundle, cand_lease = active_table.acquire(lookup_key)
        if cand_bundle is not None and cand_lease is not None:
            if cand_bundle.model_type != "embedding":
                bound_bundle = cand_bundle
                bundle_lease = cand_lease
            else:
                cand_lease.release()
        effective_router_exec = (
            bound_bundle.route_table if bound_bundle is not None else router_exec
        )
        route = bound_bundle.route if bound_bundle is not None else None
    else:
        routes = getattr(router_exec, "routes", None)
        effective_router_exec = router_exec
        route = routes.get(lookup_key) if isinstance(routes, dict) else None
    return BoundRequestExecution(
        requested_model=model_id,
        lookup_key=lookup_key,
        bundle=bound_bundle,
        lease=bundle_lease,
        route=route,
        effective_router_exec=effective_router_exec,
        embedding_adapter=None,
        live_table=live_table,
        raw_router_exec=router_exec,
        app_services=app_services,
    )


def checkout_embedding_model(
    model_id: str,
    *,
    router_exec: Any,
    embedding_adapters: Mapping[str, Any],
    app_services: Any | None = None,
) -> BoundRequestExecution:
    """Check out a version-pinned embedding execution for *model_id*."""
    active_table = resolve_active_live_routing_table(app_services, router_exec)
    live_table = (
        active_table
        if active_table is not None
        else resolve_live_routing_table(app_services, router_exec)
    )
    bound_bundle: PublishedModelBundle | None = None
    bundle_lease: Any | None = None
    if active_table is not None:
        cand_bundle, cand_lease = active_table.acquire(model_id)
        if cand_bundle is not None and cand_lease is not None:
            if cand_bundle.model_type == "embedding" and cand_bundle.embedding_adapter is not None:
                bound_bundle = cand_bundle
                bundle_lease = cand_lease
            else:
                cand_lease.release()
        effective_router_exec = (
            bound_bundle.route_table if bound_bundle is not None else router_exec
        )
        route = bound_bundle.route if bound_bundle is not None else None
        adapter = bound_bundle.embedding_adapter if bound_bundle is not None else None
    else:
        embedding_routes = getattr(router_exec, "embedding_routes", None)
        effective_router_exec = router_exec
        route = embedding_routes.get(model_id) if isinstance(embedding_routes, dict) else None
        adapter = embedding_adapters.get(model_id)
    return BoundRequestExecution(
        requested_model=model_id,
        lookup_key=model_id,
        bundle=bound_bundle,
        lease=bundle_lease,
        route=route,
        effective_router_exec=effective_router_exec,
        embedding_adapter=adapter,
        live_table=live_table,
        raw_router_exec=router_exec,
        app_services=app_services,
    )


def _shadow_canonical_candidates(
    live_table: LiveRoutingTable,
    target_model: str,
    *,
    adapter: Any | None = None,
    router: Any | None = None,
) -> tuple[str, ...]:
    """Return distinct candidate canonical model ids for *target_model* (including aliases)."""
    candidates: list[str] = [target_model]
    resolved_canonical = live_table.canonical_model_id(target_model)
    if resolved_canonical and resolved_canonical not in candidates:
        candidates.append(resolved_canonical)
    adapter_model_id = getattr(getattr(adapter, "config", None), "id", None)
    if (
        isinstance(adapter_model_id, str)
        and adapter_model_id
        and adapter_model_id not in candidates
    ):
        candidates.append(adapter_model_id)
    routes = getattr(router, "routes", None)
    if isinstance(routes, dict):
        route = routes.get(target_model)
        if route is not None:
            route_canonical = route_canonical_model_id(route, target_model)
            if route_canonical and route_canonical not in candidates:
                candidates.append(route_canonical)
    return tuple(candidates)


def acquire_shadow_target_lease(
    live_table: LiveRoutingTable | None,
    *,
    target_model: str,
    adapter: Any | None = None,
    router: Any | None = None,
) -> tuple[bool, Any | None]:
    """Acquire and verify a target bundle lease for an experiment shadow dispatch.

    *target_model* is normally canonical; alias inputs are also checked via
    ``live_table``, *adapter*, and *router* before falling back to the
    unmanaged-router path so an alias of a retired model never bypasses lease
    verification.

    Returns ``(ok, lease)``. When ``live_table`` is ``None`` or the target was
    registered outside ``live_table`` (unmanaged unit test router), returns
    ``(True, None)``. When the target was concurrently retired or replaced so
    the leased bundle no longer owns *adapter* / *router*, releases any
    mismatched lease and returns ``(False, None)``.
    """
    if live_table is None:
        return True, None
    cand_bundle, cand_lease = live_table.acquire(target_model)
    if cand_bundle is None or cand_lease is None:
        candidates = _shadow_canonical_candidates(
            live_table, target_model, adapter=adapter, router=router
        )
        if all(
            not live_table.security_gate.is_model_retired(cid)
            and live_table.model_generation(cid) == 0
            for cid in candidates
        ):
            return True, None
        return False, None
    matched = True
    if adapter is not None:
        matched = any(ep.adapter is adapter for ep in cand_bundle.endpoints) or any(
            route_adapter is adapter for route_adapter, _ in cand_bundle.route.adapters
        )
    elif router is not None:
        routes = getattr(router, "routes", None)
        is_fixed_plain = (
            cand_bundle.strategy == "fixed"
            and type(cand_bundle.router) is type(cand_bundle.route_table)
            and type(router) is type(cand_bundle.route_table)
        )
        matched = cand_bundle.model_type != "embedding" and (
            cand_bundle.router is router
            or cand_bundle.route_table is router
            or (
                is_fixed_plain
                and (
                    type(routes) is not dict
                    or (
                        (cand_bundle.model_id not in routes and target_model not in routes)
                        or routes.get(cand_bundle.model_id) is cand_bundle.route
                        or routes.get(target_model) is cand_bundle.route
                    )
                )
            )
        )
    if not matched:
        with contextlib.suppress(Exception):
            cand_lease.release()
        return False, None
    return True, cand_lease
