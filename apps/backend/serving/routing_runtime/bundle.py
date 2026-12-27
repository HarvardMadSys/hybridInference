"""Immutable published model bundles, atomic LiveRoutingTable, and ref-counted draining."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import threading
import time
import weakref
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

from routing.endpoints import endpoint_id_for_adapter, is_lab_route
from routing.routers import FixedRouter, ManagedRouter, RouteConfig
from serving.adapters import attempt_context, dynamic_keys
from serving.utils import context as req_ctx
from serving.utils.logging import get_logger

from .errors import RoutingConflictError
from .fence import RoutingSecurityGate, stricter_role
from .reasoning import compile_policy
from .snapshot import freeze_value
from .view import ReadOnlyRoutingSnapshot, RemovedRouteRecord, build_readonly_routing_snapshot

if TYPE_CHECKING:
    import concurrent.futures
    from collections.abc import Callable, Iterable

    from routing.protocols import RouterProtocol
    from routing.routewise.router import RouteWiseRuntimeState

    from .snapshot import SnapshotStamp
    from .specs import CompiledEndpoint

logger = get_logger(__name__)

__all__ = [
    "LiveRoutingTable",
    "PublishedModelBundle",
    "close_exclusive_adapter",
    "wrap_stream_with_bundle_lease",
]


_FALLBACK_BG_TASKS: set[asyncio.Task[Any]] = set()


def _schedule_coro_safe(coro: Any) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        close = getattr(coro, "close", None)
        if callable(close):
            close()
        return
    task = loop.create_task(coro)
    _FALLBACK_BG_TASKS.add(task)

    def _on_done(done_task: asyncio.Task[Any]) -> None:
        _FALLBACK_BG_TASKS.discard(done_task)
        if not done_task.cancelled():
            done_task.exception()

    task.add_done_callback(_on_done)


class _BundleLease:
    """Idempotent in-flight reference lease keeping a ``PublishedModelBundle`` alive."""

    __slots__ = (
        "_bundle",
        "_force_close_event",
        "_force_closed",
        "_reader_closing_depth",
        "_released",
        "_streams",
        "_task_refs",
    )

    def __init__(self, bundle: PublishedModelBundle) -> None:
        """Bind a new active lease to *bundle*."""
        self._bundle = bundle
        self._released = False
        self._force_closed = False
        self._force_close_event: asyncio.Event | None = None
        self._reader_closing_depth = 0
        self._streams: weakref.WeakSet[Any] = weakref.WeakSet()
        self._task_refs: list[weakref.ReferenceType[asyncio.Task[Any]]] = []
        self.bind_current_task()

    def bind_task(self, task: asyncio.Task[Any] | None, *, replace: bool = False) -> None:
        """Record *task* as an active holder of this lease, optionally replacing prior owners."""
        if self._released or task is None:
            return
        if replace:
            self._task_refs = [weakref.ref(task)]
            return
        live_refs: list[weakref.ReferenceType[asyncio.Task[Any]]] = []
        already_bound = False
        for ref in self._task_refs:
            existing = ref()
            if existing is None or existing.done():
                continue
            if existing is task:
                already_bound = True
            live_refs.append(ref)
        if not already_bound:
            live_refs.append(weakref.ref(task))
        self._task_refs = live_refs

    def bind_current_task(self) -> None:
        """Record the running asyncio task holding or advancing this lease, if any."""
        if self._released:
            return
        try:
            task = asyncio.current_task()
        except RuntimeError:
            task = None
        self.bind_task(task)

    def attach_stream(self, stream_wrapper: Any) -> None:
        """Associate an active stream wrapper with this lease for graceful shutdown abort."""
        if not self._released:
            self._streams.add(stream_wrapper)

    def shutdown_force_close_event(self) -> asyncio.Event:
        """Return an event signaled only when Stage-3 shutdown force-interrupts wedged closes."""
        if self._force_close_event is None:
            self._force_close_event = asyncio.Event()
            if self._force_closed:
                self._force_close_event.set()
        return self._force_close_event

    def force_close_for_shutdown(self) -> None:
        """Signal shielded stream reader waits to abandon wedged upstream closes in Stage 3."""
        self._force_closed = True
        if self._force_close_event is not None:
            self._force_close_event.set()
        for stream in list(self._streams):
            abort_fn = getattr(stream, "abort_for_shutdown", None)
            if callable(abort_fn):
                with contextlib.suppress(Exception):
                    abort_fn()

    def enter_reader_close(self) -> None:
        """Mark that an owner task is actively awaiting cancelled reader teardown."""
        if not self._released:
            self._reader_closing_depth += 1

    def exit_reader_close(self) -> None:
        """Clear one active cancelled-reader teardown wait on this lease."""
        if self._reader_closing_depth > 0:
            self._reader_closing_depth -= 1

    def collect_abort_targets(
        self,
        *,
        include_closing_owners: bool = False,
    ) -> tuple[
        list[asyncio.Task[Any]],
        list[asyncio.Task[Any]],
        list[asyncio.Task[Any]],
        list[Any],
    ]:
        """Return ``(owner_tasks, reader_tasks, closing_tasks, streams)`` bound to this lease."""
        raw_owners = [
            task for ref in self._task_refs if (task := ref()) is not None and not task.done()
        ]
        owner_tasks = (
            raw_owners if (include_closing_owners or self._reader_closing_depth == 0) else []
        )
        streams = list(self._streams)
        reader_tasks: list[asyncio.Task[Any]] = []
        closing_tasks: list[asyncio.Task[Any]] = []
        for stream in streams:
            reader_fn = getattr(stream, "reader_task", None)
            if callable(reader_fn):
                rt = reader_fn()
                if rt is not None and not rt.done():
                    reader_tasks.append(rt)
            closing_fn = getattr(stream, "closing_task", None)
            if callable(closing_fn):
                ct = closing_fn()
                if ct is not None and not ct.done():
                    closing_tasks.append(ct)
        # Standalone stream readers whose checkout task already exited still need
        # cooperative cancellation in Stage 1; when an owner task is live (or
        # already waiting inside await_cancelled_reader), do not promote reader_tasks.
        if not owner_tasks and reader_tasks and self._reader_closing_depth == 0:
            owner_tasks = list(reader_tasks)
        return owner_tasks, reader_tasks, closing_tasks, streams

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
        self._reader_closing_depth = 0
        self._streams.clear()
        self._task_refs.clear()
        self._bundle._release_lease(self)

    def __enter__(self) -> PublishedModelBundle:
        return self._bundle

    def __exit__(self, *args: object) -> None:
        self.release()


async def _stop_async_iteration() -> Any:
    raise StopAsyncIteration


class _BundleLeaseAsyncIterator:
    """Wrap an async iterator so each step runs with *lease* in its own ContextVar."""

    _has_bundle_lease = True

    __slots__ = (
        "__weakref__",
        "_aborted",
        "_closed",
        "_closing_task_ref",
        "_inner",
        "_lease",
        "_reader_task_ref",
    )

    def __init__(self, inner: Any, lease: Any) -> None:
        self._inner = inner.__aiter__()
        self._lease = lease
        self._aborted = False
        self._closed = False
        self._reader_task_ref: weakref.ReferenceType[asyncio.Task[Any]] | None = None
        self._closing_task_ref: weakref.ReferenceType[asyncio.Task[Any]] | None = None
        attach = getattr(lease, "attach_stream", None)
        if callable(attach):
            attach(self)

    @property
    def bundle_lease(self) -> Any:
        """Return the leased bundle bound to this stream wrapper."""
        return self._lease

    def abort_for_shutdown(self) -> None:
        """Signal this stream wrapper to stop advancing during graceful shutdown."""
        self._aborted = True

    def shutdown_force_close_event(self) -> asyncio.Event | None:
        """Return the bound lease's Stage-3 shutdown force-close event, if available."""
        fn = getattr(self._lease, "shutdown_force_close_event", None)
        return fn() if callable(fn) else None

    def enter_reader_close(self) -> None:
        """Notify the bound lease that cancelled reader teardown is in progress."""
        fn = getattr(self._lease, "enter_reader_close", None)
        if callable(fn):
            fn()

    def exit_reader_close(self) -> None:
        """Notify the bound lease that cancelled reader teardown has finished."""
        fn = getattr(self._lease, "exit_reader_close", None)
        if callable(fn):
            fn()

    def reader_task(self) -> asyncio.Task[Any] | None:
        """Return the live asyncio task iterating this stream, if any."""
        task = self._reader_task_ref() if self._reader_task_ref is not None else None
        return task if task is not None and not task.done() else None

    def closing_task(self) -> asyncio.Task[Any] | None:
        """Return the live asyncio task currently awaiting ``aclose()``, if any."""
        task = self._closing_task_ref() if self._closing_task_ref is not None else None
        return task if task is not None and not task.done() else None

    def __aiter__(self) -> _BundleLeaseAsyncIterator:
        return self

    def __anext__(self) -> Any:
        if self._aborted:
            return _stop_async_iteration()
        try:
            task = asyncio.current_task()
        except RuntimeError:
            task = None
        if task is not None:
            ref = self._reader_task_ref
            if ref is None or ref() is not task:
                self._reader_task_ref = weakref.ref(task)
        if attempt_context._bundle_lease.get() is self._lease:
            return self._inner.__anext__()
        return self._anext_with_lease()

    async def _anext_with_lease(self) -> Any:
        token = attempt_context._bundle_lease.set(self._lease)
        try:
            return await self._inner.__anext__()
        finally:
            attempt_context._bundle_lease.reset(token)

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        close = getattr(self._inner, "aclose", None)
        if not callable(close):
            return
        try:
            task = asyncio.current_task()
        except RuntimeError:
            task = None
        if task is not None:
            self._closing_task_ref = weakref.ref(task)
        try:
            with req_ctx.push_bundle_lease(self._lease, bind_task=False):
                await close()
        finally:
            self._closing_task_ref = None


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
        removed_routes: Mapping[str, RemovedRouteRecord] | None = None,
        nimbus_local_pending: bool = False,
        reasoning_config: Any | None = None,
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
        self.removed_routes: Mapping[str, RemovedRouteRecord] = MappingProxyType(
            dict(removed_routes or {})
        )
        self.nimbus_local_pending = bool(nimbus_local_pending)

        self.reasoning_policy = None
        if model_type == "chat":
            disabled = {ep.spec.endpoint_id for ep in endpoints if ep.spec.disabled}
            if getattr(reasoning_config, "strict_reasoning", False) is True or any(
                getattr(a.config, "strict_reasoning", False) is True for a, _ in route.adapters
            ):
                effective = route_table.effective_route_for_model(model_id)
                if effective is not None:
                    disabled.update(
                        endpoint_id_for_adapter(a)
                        for a, w in effective.adapters
                        if w <= 0 and not is_lab_route(a)
                    )
                self.reasoning_policy = compile_policy(
                    route, model_config=reasoning_config, disabled=frozenset(disabled)
                )
                route.reasoning_policy = self.reasoning_policy

        self._lock = threading.Lock()
        self._active_leases = 0
        self._active_lease_objs: set[_BundleLease] = set()
        self._retired = False
        self._drained = False
        self._on_drained: Any | None = None
        self._on_lease_zero: Callable[[PublishedModelBundle], None] | None = None
        self._redacted_configs_by_adapter_id: dict[int, Any] = {}
        self._cached_projected_view: tuple[Any, Any] | None = None
        self._cached_embedding_configs: tuple[Any, ...] | None = None

    def set_lease_zero_callback(
        self, callback: Callable[[PublishedModelBundle], None] | None
    ) -> None:
        """Register an event-driven hook notified whenever active leases drop to zero."""
        with self._lock:
            self._on_lease_zero = callback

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
        lease = _BundleLease(self)
        with self._lock:
            self._active_leases += 1
            self._active_lease_objs.add(lease)
        return lease

    def _try_acquire_active_lease(self) -> _BundleLease | None:
        with self._lock:
            if self._retired:
                return None
            lease = _BundleLease(self)
            self._active_leases += 1
            self._active_lease_objs.add(lease)
        return lease

    def try_fork_inflight_lease(self) -> _BundleLease | None:
        """Fork an in-flight child lease while this bundle has not yet drained."""
        with self._lock:
            if self._drained:
                return None
            lease = _BundleLease(self)
            self._active_leases += 1
            self._active_lease_objs.add(lease)
        return lease

    def collect_inflight_abort_targets(
        self,
        *,
        include_closing_owners: bool = False,
    ) -> tuple[
        list[asyncio.Task[Any]],
        list[asyncio.Task[Any]],
        list[asyncio.Task[Any]],
        list[Any],
    ]:
        """Collect live owner/reader/closing tasks and stream wrappers holding leases."""
        with self._lock:
            leases = list(self._active_lease_objs)
        owner_tasks: list[asyncio.Task[Any]] = []
        reader_tasks: list[asyncio.Task[Any]] = []
        closing_tasks: list[asyncio.Task[Any]] = []
        streams: list[Any] = []
        for lease in leases:
            l_owners, l_readers, l_closing, l_streams = lease.collect_abort_targets(
                include_closing_owners=include_closing_owners
            )
            owner_tasks.extend(l_owners)
            reader_tasks.extend(l_readers)
            closing_tasks.extend(l_closing)
            streams.extend(l_streams)
        return owner_tasks, reader_tasks, closing_tasks, streams

    def force_close_inflight_leases_for_shutdown(self) -> None:
        """Trigger Stage-3 shutdown force-close on every still-active lease of this bundle."""
        with self._lock:
            leases = list(self._active_lease_objs)
        for lease in leases:
            lease.force_close_for_shutdown()

    def _release_lease(self, lease: _BundleLease | None = None) -> None:
        callback = None
        lease_zero_cb = None
        with self._lock:
            if lease is not None:
                self._active_lease_objs.discard(lease)
            if self._active_leases > 0:
                self._active_leases -= 1
            if self._active_leases == 0:
                lease_zero_cb = self._on_lease_zero
                if self._retired and not self._drained:
                    self._drained = True
                    callback = self._on_drained
                    self._on_drained = None
        if callback is not None:
            callback(self)
        if lease_zero_cb is not None:
            lease_zero_cb(self)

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


def close_exclusive_adapter(
    adapter: Any,
    key_provider: str | None,
    *,
    schedule_coro: Callable[[Any], None] | None = None,
) -> None:
    """Idempotently unregister and close an exclusive retired adapter at most once."""
    if key_provider:
        with contextlib.suppress(Exception):
            dynamic_keys.unregister_adapter_for_provider(key_provider, adapter)
    with _ADAPTER_CLOSE_LOCK:
        if getattr(adapter, "_routing_runtime_closed", False) is True:
            return
        with contextlib.suppress(Exception):
            adapter._routing_runtime_closed = True
    scheduler = schedule_coro or _schedule_coro_safe
    aclose = getattr(adapter, "aclose", None)
    if callable(aclose):
        try:
            res = aclose()
            if asyncio.iscoroutine(res):
                scheduler(res)
        except Exception:
            logger.debug("Adapter aclose failed during bundle retirement", exc_info=True)
        return
    close = getattr(adapter, "close", None)
    if callable(close):
        try:
            res = close()
            if asyncio.iscoroutine(res):
                scheduler(res)
        except Exception:
            logger.debug("Adapter close failed during bundle retirement", exc_info=True)


@dataclass
class _RouterStopRecord:
    """Tracked single-instance stop operation for a drained ``ManagedRouter``."""

    router: Any | None
    inner_router: Any | None
    router_id: int
    inner_router_id: int | None
    model_id: str
    stamp: Any
    task: asyncio.Task[None] | None = None
    concurrent_future: concurrent.futures.Future[None] | None = None
    stop_invoked: bool = False
    completed: bool = False
    error: BaseException | None = None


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
    _baseline_adapters: dict[int, tuple[Any, str | None]] = field(
        default_factory=dict, init=False, repr=False
    )
    _retiring_bundles: set[PublishedModelBundle] = field(default_factory=set)
    _loop: asyncio.AbstractEventLoop | None = field(default=None, init=False, repr=False)
    _generation_seq: int = field(default=0, init=False, repr=False)
    _initial_seed_completed: bool = field(default=False, init=False, repr=False)
    _model_generations: dict[str, int] = field(default_factory=dict, init=False, repr=False)
    _retired_models: set[str] = field(default_factory=set, init=False, repr=False)
    _retired_routers: weakref.WeakSet[Any] = field(
        default_factory=weakref.WeakSet, init=False, repr=False
    )
    _active_stop_records: dict[int, _RouterStopRecord] = field(
        default_factory=dict, init=False, repr=False
    )
    _active_stop_router_ids: set[int] = field(default_factory=set, init=False, repr=False)
    _cancelled_unstopped_routers: dict[int, tuple[Any, str, Any]] = field(
        default_factory=dict, init=False, repr=False
    )
    _active_adapter_tasks: set[asyncio.Task[Any]] = field(
        default_factory=set, init=False, repr=False
    )
    _active_adapter_futures: set[concurrent.futures.Future[Any]] = field(
        default_factory=set, init=False, repr=False
    )
    _lease_waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = field(
        default_factory=list, init=False, repr=False
    )

    def _inflight_bundle_leases_locked(self) -> list[tuple[str, str, int]]:
        seen: set[int] = set()
        active: list[tuple[str, str, int]] = []
        for bundle in (*self._bundles.values(), *self._retiring_bundles):
            bid = id(bundle)
            if bid in seen:
                continue
            seen.add(bid)
            leases = bundle.active_leases
            if leases > 0:
                active.append((bundle.model_id, str(bundle.stamp), leases))
        return active

    def inflight_bundle_leases(self) -> list[tuple[str, str, int]]:
        """Return ``(model_id, stamp, active_leases)`` for every bundle still holding leases."""
        with self._lock:
            return self._inflight_bundle_leases_locked()

    def _notify_lease_zero(self, _bundle: PublishedModelBundle) -> None:
        with self._lock:
            if not self._lease_waiters:
                return
            if self._inflight_bundle_leases_locked():
                return
            waiters = list(self._lease_waiters)
        for loop, event in waiters:
            if not loop.is_closed():
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(event.set)

    async def pause_active_maintenance(self, *, extra_routers: Iterable[Any] = ()) -> None:
        """Pause background probe/quota loops on active routers without calling ``stop()``."""
        from serving.servers.routewise_compat import routewise_router_for

        with self._lock:
            candidates = [
                *(b.router for b in self._bundles.values()),
                *(b.router for b in self._retiring_bundles),
                *extra_routers,
            ]
        seen_ids: set[int] = set()
        for router in candidates:
            if router is None:
                continue
            rid = id(router)
            if rid in seen_ids:
                continue
            seen_ids.add(rid)
            pause_fn = getattr(router, "pause_maintenance", None)
            if callable(pause_fn):
                res = pause_fn()
                if inspect.isawaitable(res):
                    await res
                inner = routewise_router_for(router)
                if inner is not None:
                    seen_ids.add(id(inner))
                continue
            inner = routewise_router_for(router)
            if inner is not None and id(inner) not in seen_ids:
                seen_ids.add(id(inner))
                inner_pause = getattr(inner, "pause_maintenance", None)
                if callable(inner_pause):
                    res = inner_pause()
                    if inspect.isawaitable(res):
                        await res

    async def await_inflight_leases(self, *, timeout: float | None) -> bool:
        """Event-driven wait until all in-flight bundle leases drain or *timeout* expires.

        Returns ``True`` when every bundle reaches zero leases, or ``False`` after
        logging ``(model_id, stamp, active_leases)`` for any remaining leases.
        """
        running_loop = asyncio.get_running_loop()
        deadline = None if timeout is None else (time.monotonic() + max(0.0, float(timeout)))
        while True:
            ev = asyncio.Event()
            entry = (running_loop, ev)
            with self._lock:
                self._capture_running_loop_locked()
                remaining = self._inflight_bundle_leases_locked()
                if not remaining:
                    return True
                self._lease_waiters.append(entry)
            try:
                if deadline is None:
                    await ev.wait()
                else:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise TimeoutError
                    await asyncio.wait_for(ev.wait(), timeout=left)
            except TimeoutError:
                with self._lock:
                    with contextlib.suppress(ValueError):
                        self._lease_waiters.remove(entry)
                    remaining = self._inflight_bundle_leases_locked()
                if not remaining:
                    return True
                summary = ", ".join(
                    f"(model_id={mid!r}, stamp={st!r}, active_leases={cnt})"
                    for mid, st, cnt in remaining
                )
                logger.warning(
                    "Shutdown lease drain timed out with active in-flight leases: %s",
                    summary,
                    extra={
                        "event": "routing_shutdown_lease_drain_timeout",
                        "remaining_leases": [
                            {"model_id": mid, "stamp": st, "active_leases": cnt}
                            for mid, st, cnt in remaining
                        ],
                    },
                )
                return False
            finally:
                with self._lock, contextlib.suppress(ValueError):
                    self._lease_waiters.remove(entry)

    def _collect_active_abort_targets(
        self,
        *,
        current_task: asyncio.Task[Any] | None,
        include_closing_owners: bool = False,
    ) -> tuple[
        set[asyncio.Task[Any]],
        set[asyncio.Task[Any]],
        set[asyncio.Task[Any]],
        list[Any],
    ]:
        with self._lock:
            bundles = list(
                {id(b): b for b in (*self._bundles.values(), *self._retiring_bundles)}.values()
            )
        owner_tasks: set[asyncio.Task[Any]] = set()
        reader_tasks: set[asyncio.Task[Any]] = set()
        closing_tasks: set[asyncio.Task[Any]] = set()
        streams_to_abort: list[Any] = []
        for bundle in bundles:
            b_owners, b_readers, b_closing, b_streams = bundle.collect_inflight_abort_targets(
                include_closing_owners=include_closing_owners
            )
            for task in b_owners:
                if task is not current_task and not task.done():
                    owner_tasks.add(task)
            for task in b_readers:
                if task is not current_task and not task.done():
                    reader_tasks.add(task)
            for task in b_closing:
                if task is not current_task and not task.done():
                    closing_tasks.add(task)
            streams_to_abort.extend(b_streams)
        return owner_tasks, reader_tasks, closing_tasks, streams_to_abort

    async def abort_inflight_for_shutdown(
        self,
        *,
        timeout: float,
        late_close_timeout: float | None = None,
        finalize_timeout: float | None = None,
    ) -> bool:
        """Abort remaining in-flight leased streams/tasks in bounded stages before Phase 2 teardown.

        Bounded timeout contract:
        1. **Cooperative cancel & initial close grace** (*timeout*): signal attached
           stream iterators to stop and cancel owner tasks holding active leases
           (never cancelling the shutdown task itself, and never double-cancelling a
           ``pump_stream`` reader whose live owner task already cancels it once in
           ``finally:``), then wait up to *timeout* for leases to drain.
        2. **Late upstream close grace** (*late_close_timeout*): if leases remain because
           cancelled streams are still finishing upstream ``aclose()`` before reaching
           synchronous cancellation logging/billing (e.g. ``pump_stream`` -> ``StreamSession``),
           keep loggers and ledgers open for up to *late_close_timeout* without sending
           extra cancellations so delayed closes complete naturally in their original
           ``contextvars.Context``.
        3. **Force-interrupt wedged closes & finalization settle** (*finalize_timeout*):
           if leases still remain after ``timeout + late_close_timeout``, first cancel
           any reader/closing tasks still stuck in ``aclose()`` so stream finalizers
           run synchronously without interrupting the request task; if leases still
           persist (e.g. ``aclose()`` swallowed ``CancelledError`` or a derived cleanup
           task is wedged), issue a second cancellation to remaining owner tasks so
           ``with suppress(CancelledError): await reader_task`` unwinds into
           ``_finalize_cancelled()`` and releases leases within a bounded settle window,
           before logging any orphaned leases and returning ``False``.
        """
        current_task = asyncio.current_task()
        initial_budget = max(0.0, float(timeout))
        late_budget = (
            initial_budget if late_close_timeout is None else max(0.0, float(late_close_timeout))
        )
        settle_budget = (
            min(1.0, max(0.1, initial_budget))
            if finalize_timeout is None
            else max(0.1, float(finalize_timeout))
        )

        # Stage 1: cooperative owner cancel + initial close grace.
        owner_tasks, _, _, streams_to_abort = self._collect_active_abort_targets(
            current_task=current_task
        )
        for stream in streams_to_abort:
            abort_fn = getattr(stream, "abort_for_shutdown", None)
            if callable(abort_fn):
                with contextlib.suppress(Exception):
                    abort_fn()
        for task in owner_tasks:
            task.cancel()
        if await self.await_inflight_leases(timeout=initial_budget):
            return True

        # Stage 2: bounded wait for delayed upstream aclose() calls to finish
        # naturally before Phase 2 stops CompletionsLogger and SpendLedger.
        if late_budget > 0.0 and await self.await_inflight_leases(timeout=late_budget):
            return True

        # Stage 3a: cancel reader/closing tasks still stuck in upstream aclose()
        # so StreamSession / MessagesStream unwinds cleanly to _finalize_cancelled().
        _, remaining_readers, remaining_closing, _ = self._collect_active_abort_targets(
            current_task=current_task
        )
        for task in remaining_closing | remaining_readers:
            task.cancel()
        step3a = max(0.05, settle_budget * 0.5)
        if await self.await_inflight_leases(timeout=step3a):
            return True

        # Stage 3b: signal shielded stream reader waits to abandon wedged closes,
        # then cancel any remaining owner/cleanup tasks (e.g. a stream whose
        # reader swallowed CancelledError in aclose() or a wedged hedge cleanup task).
        with self._lock:
            bundles_to_force = [*self._bundles.values(), *self._retiring_bundles]
        for bundle in bundles_to_force:
            if bundle.active_leases > 0:
                bundle.force_close_inflight_leases_for_shutdown()
        remaining_owners, remaining_readers, remaining_closing, _ = (
            self._collect_active_abort_targets(
                current_task=current_task,
                include_closing_owners=True,
            )
        )
        for task in remaining_owners | remaining_closing | remaining_readers:
            task.cancel()
        step3b = max(0.05, settle_budget - step3a)
        if await self.await_inflight_leases(timeout=step3b):
            return True

        remaining = self.inflight_bundle_leases()
        if not remaining:
            return True
        summary = ", ".join(
            f"(model_id={mid!r}, stamp={st!r}, active_leases={cnt})" for mid, st, cnt in remaining
        )
        logger.warning(
            "Shutdown abort window exhausted with active in-flight leases: %s",
            summary,
            extra={
                "event": "routing_shutdown_lease_abort_incomplete",
                "remaining_leases": [
                    {"model_id": mid, "stamp": st, "active_leases": cnt}
                    for mid, st, cnt in remaining
                ],
            },
        )
        return False

    @staticmethod
    def _adapter_key_provider(adapter: Any) -> str | None:
        cfg = getattr(adapter, "config", None)
        meta = getattr(cfg, "route_metadata", None)
        if isinstance(meta, Mapping):
            kp = meta.get("key_provider")
            if isinstance(kp, str) and kp:
                return kp
        provider = getattr(cfg, "provider", None)
        return provider if isinstance(provider, str) and provider else None

    def retire_idle_routers_for_shutdown(self, *, extra_routers: Iterable[Any] = ()) -> None:
        """Retire published bundles and schedule deduplicated stops for idle routers.

        Releases boot baseline adapter ownership so idle or detached baseline adapters
        unregister from ``dynamic_keys`` and close once. Bundles still holding in-flight
        leases remain in ``_retiring_bundles`` so their routers and adapters close once
        automatically when those leases release.
        """
        detached_baselines: list[tuple[Any, str | None]] = []
        with self._lock:
            self._capture_running_loop_locked()
            detached_baselines = list(self._baseline_adapters.values())
            self._baseline_adapters.clear()
            self._baseline_adapter_ids.clear()
            current_bundles = list(self._bundles.values())
            self._bundles.clear()
            self._alias_to_canonical.clear()
            # Register every bundle into _retiring_bundles BEFORE marking any retired
            # so a shared router used by a still-leased bundle is never stopped early
            # while an idle sibling drains synchronously.
            for bundle in current_bundles:
                self._retired_models.add(bundle.model_id)
                self._bump_model_generation_locked(bundle.model_id)
                self._retiring_bundles.add(bundle)
            for bundle in current_bundles:
                bundle.mark_retired(self._on_bundle_drained)
            still_referenced = self.live_adapter_ids()
            for retiring in self._retiring_bundles:
                for ep in retiring.endpoints:
                    still_referenced.add(id(ep.adapter))
                if retiring.embedding_adapter is not None:
                    still_referenced.add(id(retiring.embedding_adapter))
                    for backend in getattr(retiring.embedding_adapter, "backends", ()):
                        still_referenced.add(id(backend))
            for model_id, state in list(self._routewise_states.items()):
                if not any(b.model_id == model_id for b in self._retiring_bundles):
                    owner, _ = state.relinquish_owner()
                    self._routewise_states.pop(model_id, None)
                    if owner is not None and not self._is_router_managed_by_any_bundle_locked(
                        owner
                    ):
                        self._register_router_stop_locked(
                            owner,
                            model_id=model_id,
                            stamp="shutdown",
                        )
            for router in extra_routers:
                if router is None:
                    continue
                if not isinstance(router, ManagedRouter) and not callable(
                    getattr(router, "stop", None)
                ):
                    continue
                if not self._is_router_managed_by_any_bundle_locked(router):
                    self._register_router_stop_locked(
                        router,
                        model_id="shutdown",
                        stamp="shutdown",
                    )

        unregistered_providers: set[str] = set()
        for adapter, key_provider in detached_baselines:
            if id(adapter) not in still_referenced:
                self.close_adapter(adapter, key_provider)
                if key_provider:
                    unregistered_providers.add(key_provider)
        if unregistered_providers and callable(self.on_adapter_unregistered):
            for provider in unregistered_providers:
                with contextlib.suppress(Exception):
                    self.on_adapter_unregistered(provider)

    def register_baseline_adapters(self, adapters: tuple[Any, ...] | list[Any]) -> None:
        """Remember catalog boot adapters so retiring an override never closes a baseline object."""
        with self._lock:
            for adapter in adapters:
                if adapter is None:
                    continue
                self._baseline_adapter_ids.add(id(adapter))
                self._baseline_adapters[id(adapter)] = (
                    adapter,
                    self._adapter_key_provider(adapter),
                )
                for backend in getattr(adapter, "backends", ()):
                    self._baseline_adapter_ids.add(id(backend))
                    self._baseline_adapters[id(backend)] = (
                        backend,
                        self._adapter_key_provider(backend),
                    )

    def unregister_baseline_adapters(self, adapters: tuple[Any, ...] | list[Any]) -> None:
        """Release catalog boot adapters when their catalog model is permanently retired."""
        with self._lock:
            for adapter in adapters:
                if adapter is None:
                    continue
                self._baseline_adapter_ids.discard(id(adapter))
                self._baseline_adapters.pop(id(adapter), None)
                for backend in getattr(adapter, "backends", ()):
                    self._baseline_adapter_ids.discard(id(backend))
                    self._baseline_adapters.pop(id(backend), None)

    def _can_register_alias_locked(self, canonical_model_id: str, alias: str) -> bool:
        return (
            bool(alias)
            and alias != canonical_model_id
            and alias not in self._bundles
            and alias not in self._retired_models
            and not self.security_gate.is_canonical_model_retired(alias)
            and self.security_gate.can_register_alias(canonical_model_id, alias)
        )

    def canonical_model_id(self, model_or_alias: str) -> str:
        """Resolve an alias to its canonical model id if published."""
        with self._lock:
            if model_or_alias in self._bundles or model_or_alias in self._retired_models:
                return model_or_alias
            return self._alias_to_canonical.get(model_or_alias, model_or_alias)

    def resolve(self, model_or_alias: str) -> PublishedModelBundle | None:
        """Return the currently published bundle for *model_or_alias* without acquiring a lease."""
        with self._lock:
            if self.is_model_retired(model_or_alias):
                return None
            bundle = self._bundles.get(model_or_alias)
            if bundle is not None:
                return None if self.is_model_retired(bundle.model_id) else bundle
            canonical = self._alias_to_canonical.get(model_or_alias)
            if canonical is None:
                return None
            bundle = self._bundles.get(canonical)
            if bundle is None or self.is_model_retired(bundle.model_id):
                return None
            return bundle

    def acquire(
        self, model_or_alias: str
    ) -> tuple[PublishedModelBundle, _BundleLease] | tuple[None, None]:
        """Atomically look up *model_or_alias* and acquire an in-flight lease before return."""
        with self._lock:
            if self.is_model_retired(model_or_alias):
                return None, None
            bundle = self._bundles.get(model_or_alias)
            if bundle is None:
                canonical = self._alias_to_canonical.get(model_or_alias)
                if canonical is not None:
                    bundle = self._bundles.get(canonical)
            if bundle is None or self.is_model_retired(bundle.model_id):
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

    def has_any_bundle(self) -> bool:
        """Return whether at least one bundle is currently published without copying ``_bundles``."""
        with self._lock:
            return bool(self._bundles)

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

    def model_generation(self, canonical_model_id: str) -> int:
        """Return the monotonic publication/retirement generation for *canonical_model_id*."""
        with self._lock:
            return self._model_generations.get(canonical_model_id, 0)

    @property
    def initial_seed_completed(self) -> bool:
        """Return whether initial catalog seeding has completed on this table."""
        with self._lock:
            return self._initial_seed_completed

    def mark_initial_seed_completed(self) -> None:
        """Record that initial catalog seeding has completed, even if zero bundles were published."""
        with self._lock:
            self._initial_seed_completed = True

    @property
    def has_published_history(self) -> bool:
        """Return whether this table has ever seeded, published, or retired any model."""
        with self._lock:
            return self._generation_seq > 0

    def is_model_retired(self, model_or_alias: str) -> bool:
        """Return whether *model_or_alias* is retired in this table or its security gate."""
        with self._lock:
            if model_or_alias in self._retired_models:
                return True
            if model_or_alias in self._bundles:
                return self.security_gate.is_canonical_model_retired(model_or_alias)
            canonical = self._alias_to_canonical.get(model_or_alias)
            if canonical is not None and canonical in self._retired_models:
                return True
        return self.security_gate.is_model_retired(model_or_alias)

    def readonly_snapshot(
        self,
        *,
        catalog_seeds: Mapping[str, Any] | None = None,
    ) -> ReadOnlyRoutingSnapshot:
        """Capture an immutable, adapter-free read-only snapshot of this table."""
        return build_readonly_routing_snapshot(self, catalog_seeds=catalog_seeds)

    def _bump_model_generation_locked(self, canonical_model_id: str) -> int:
        self._generation_seq += 1
        self._model_generations[canonical_model_id] = self._generation_seq
        return self._generation_seq

    @staticmethod
    def bundle_has_closed_adapter(bundle: PublishedModelBundle) -> bool:
        """Return whether any adapter referenced by *bundle* has already been closed."""
        if any(
            getattr(ep.adapter, "_routing_runtime_closed", False) is True for ep in bundle.endpoints
        ):
            return True
        emb = bundle.embedding_adapter
        if emb is not None:
            if getattr(emb, "_routing_runtime_closed", False) is True:
                return True
            if any(
                getattr(backend, "_routing_runtime_closed", False) is True
                for backend in getattr(emb, "backends", ())
            ):
                return True
        return False

    def _capture_running_loop_locked(self) -> asyncio.AbstractEventLoop | None:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            if self._loop is not None and not self._loop.is_closed():
                return self._loop
            return None
        self._loop = running
        return running

    def is_router_retired(self, router: Any) -> bool:
        """Return whether *router* has been scheduled for stop or already retired."""
        if router is None:
            return False
        if getattr(router, "_routing_runtime_retired", False) is True:
            return True
        with self._lock:
            if id(router) in self._active_stop_router_ids:
                return True
            with contextlib.suppress(TypeError):
                if router in self._retired_routers:
                    return True
        return False

    def _mark_router_retired_locked(self, router: Any) -> None:
        with contextlib.suppress(Exception):
            router._routing_runtime_retired = True
        with contextlib.suppress(TypeError):
            self._retired_routers.add(router)

    def _is_router_managed_by_any_bundle_locked(self, target_router: Any) -> bool:
        from serving.servers.routewise_compat import routewise_router_for

        for candidate_bundle in (*self._bundles.values(), *self._retiring_bundles):
            if (
                candidate_bundle.router is target_router
                or routewise_router_for(candidate_bundle.router) is target_router
            ):
                return True
        return False

    def _is_router_referenced_by_active_bundles_locked(self, target_router: Any) -> bool:
        from serving.servers.routewise_compat import routewise_router_for

        for active_bundle in self._bundles.values():
            if (
                active_bundle.router is target_router
                or routewise_router_for(active_bundle.router) is target_router
            ):
                return True
        return False

    def _register_router_stop_locked(
        self,
        router: Any,
        *,
        model_id: str,
        stamp: Any,
    ) -> _RouterStopRecord | None:
        if router is None:
            return None
        if not isinstance(router, ManagedRouter) and not callable(getattr(router, "stop", None)):
            return None
        if self.is_router_retired(router):
            return self._active_stop_records.get(id(router))

        from serving.servers.routewise_compat import routewise_router_for

        inner_rw = routewise_router_for(router)
        if inner_rw is router:
            inner_rw = None

        self._mark_router_retired_locked(router)
        if inner_rw is not None:
            self._mark_router_retired_locked(inner_rw)

        router_id = id(router)
        inner_id = id(inner_rw) if inner_rw is not None else None
        self._active_stop_router_ids.add(router_id)
        if inner_id is not None:
            self._active_stop_router_ids.add(inner_id)

        record = _RouterStopRecord(
            router=router,
            inner_router=inner_rw,
            router_id=router_id,
            inner_router_id=inner_id,
            model_id=model_id,
            stamp=stamp,
        )
        self._active_stop_records[router_id] = record
        self._launch_router_stop_locked(record)
        return record

    def _launch_router_stop_locked(self, record: _RouterStopRecord) -> None:
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is not None:
            self._loop = running_loop
            task = running_loop.create_task(
                self._run_router_stop(record),
                name=f"routing_runtime.stop_router:{record.model_id}",
            )
            record.task = task
            task.add_done_callback(
                lambda done_task, rec=record: self._on_router_stop_done(
                    rec,
                    cancelled=done_task.cancelled(),
                )
            )
            return

        target_loop = self._loop
        if target_loop is not None and not target_loop.is_closed() and target_loop.is_running():
            cf_fut = asyncio.run_coroutine_threadsafe(
                self._run_router_stop(record),
                target_loop,
            )
            record.concurrent_future = cf_fut
            cf_fut.add_done_callback(
                lambda done_fut, rec=record: self._on_router_stop_done(
                    rec,
                    cancelled=done_fut.cancelled(),
                )
            )
            return

        self._finish_router_stop(record)

    async def _run_router_stop(self, record: _RouterStopRecord) -> None:
        router = record.router
        try:
            if router is not None:
                stop_fn = getattr(router, "stop", None)
                if callable(stop_fn):
                    record.stop_invoked = True
                    res = stop_fn()
                    if inspect.isawaitable(res):
                        await res
        except Exception as exc:
            record.error = exc
            logger.error(
                "Managed router stop failed after bundle drain (model=%s, stamp=%s)",
                record.model_id,
                record.stamp,
                extra={
                    "model": record.model_id,
                    "stamp": str(record.stamp),
                },
                exc_info=True,
            )
        finally:
            router = None
            self._finish_router_stop(record)

    def _on_router_stop_done(self, record: _RouterStopRecord, *, cancelled: bool) -> None:
        with self._lock:
            if record.completed:
                return
            router = record.router
            if cancelled and not record.stop_invoked and router is not None:
                router_ref: Any = None
                with contextlib.suppress(TypeError):
                    router_ref = weakref.ref(router)
                if router_ref is not None:
                    self._cancelled_unstopped_routers[record.router_id] = (
                        router_ref,
                        record.model_id,
                        record.stamp,
                    )
            self._finish_router_stop(record)

    def _finish_router_stop(self, record: _RouterStopRecord) -> None:
        with self._lock:
            record.completed = True
            self._active_stop_records.pop(record.router_id, None)
            self._active_stop_router_ids.discard(record.router_id)
            if record.inner_router_id is not None:
                self._active_stop_router_ids.discard(record.inner_router_id)
            record.router = None
            record.inner_router = None

    def _discard_adapter_task(self, task: asyncio.Task[Any]) -> None:
        with self._lock:
            self._active_adapter_tasks.discard(task)
        if not task.cancelled():
            with contextlib.suppress(Exception):
                task.exception()

    def _discard_adapter_future(self, fut: concurrent.futures.Future[Any]) -> None:
        with self._lock:
            self._active_adapter_futures.discard(fut)
        if not fut.cancelled():
            with contextlib.suppress(Exception):
                fut.exception()

    def schedule_adapter_close(self, coro: Any) -> None:
        """Track and schedule an async adapter close coroutine on the owning event loop."""
        started = False

        async def _run_adapter_close() -> None:
            nonlocal started
            started = True
            try:
                await coro
            except Exception:
                logger.debug("Adapter aclose failed during bundle retirement", exc_info=True)
            finally:
                current = asyncio.current_task()
                if current is not None:
                    with self._lock:
                        self._active_adapter_tasks.discard(current)

        def _close_if_unstarted() -> None:
            if not started:
                close = getattr(coro, "close", None)
                if callable(close):
                    close()

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is not None:
            with self._lock:
                self._loop = running_loop
                task = running_loop.create_task(
                    _run_adapter_close(),
                    name="routing_runtime.close_adapter",
                )
                self._active_adapter_tasks.add(task)

            def _on_task_done(done_task: asyncio.Task[Any]) -> None:
                self._discard_adapter_task(done_task)
                _close_if_unstarted()

            task.add_done_callback(_on_task_done)
            return

        with self._lock:
            target_loop = self._loop
        if target_loop is not None and not target_loop.is_closed() and target_loop.is_running():
            cf_fut = asyncio.run_coroutine_threadsafe(_run_adapter_close(), target_loop)
            with self._lock:
                self._active_adapter_futures.add(cf_fut)

            def _on_future_done(done_fut: concurrent.futures.Future[Any]) -> None:
                self._discard_adapter_future(done_fut)
                _close_if_unstarted()

            cf_fut.add_done_callback(_on_future_done)
            return

        _close_if_unstarted()

    def close_adapter(self, adapter: Any, key_provider: str | None) -> None:
        """Close and unregister *adapter*, tracking any async close task in this table."""
        close_exclusive_adapter(
            adapter,
            key_provider,
            schedule_coro=self.schedule_adapter_close,
        )

    async def _drain_cancelled_unstopped_routers(
        self,
        *,
        only_ids: set[int] | None = None,
    ) -> None:
        with self._lock:
            if only_ids is None:
                entries = list(self._cancelled_unstopped_routers.values())
                self._cancelled_unstopped_routers.clear()
            else:
                entries = []
                for rid in only_ids:
                    entry = self._cancelled_unstopped_routers.pop(rid, None)
                    if entry is not None:
                        entries.append(entry)
        for router_ref, model_id, stamp in entries:
            router = router_ref() if callable(router_ref) else None
            if router is None:
                continue
            try:
                stop_fn = getattr(router, "stop", None)
                if callable(stop_fn):
                    res = stop_fn()
                    if inspect.isawaitable(res):
                        await res
            except Exception:
                logger.error(
                    "Managed router stop failed after cancelled drain task (model=%s, stamp=%s)",
                    model_id,
                    stamp,
                    extra={
                        "model": model_id,
                        "stamp": str(stamp),
                    },
                    exc_info=True,
                )
            finally:
                router = None

    async def _await_stop_records(self, records: list[_RouterStopRecord]) -> None:
        if not records:
            return
        running_loop = asyncio.get_running_loop()
        for record in records:
            if record.task is not None:
                if not record.task.done():
                    try:
                        await asyncio.shield(record.task)
                    except asyncio.CancelledError:
                        current = asyncio.current_task()
                        if current is not None and current.cancelling():
                            raise
                    except Exception:
                        pass
                if record.task.done() and not record.completed:
                    self._on_router_stop_done(record, cancelled=record.task.cancelled())
            elif record.concurrent_future is not None:
                if not record.concurrent_future.done():
                    try:
                        await asyncio.wrap_future(record.concurrent_future, loop=running_loop)
                    except asyncio.CancelledError:
                        current = asyncio.current_task()
                        if current is not None and current.cancelling():
                            raise
                    except Exception:
                        pass
                if record.concurrent_future.done() and not record.completed:
                    self._on_router_stop_done(
                        record,
                        cancelled=record.concurrent_future.cancelled(),
                    )

    async def await_registered_router_stops(self, routers: Iterable[Any]) -> None:
        """Await already-registered stop tasks for *routers* without scheduling new stops."""
        with self._lock:
            self._capture_running_loop_locked()
            records: list[_RouterStopRecord] = []
            target_ids: set[int] = set()
            seen_ids: set[int] = set()
            for router in routers:
                if router is None:
                    continue
                rid = id(router)
                target_ids.add(rid)
                if rid in seen_ids:
                    continue
                record = self._active_stop_records.get(rid)
                if record is not None:
                    seen_ids.add(rid)
                    records.append(record)
        await self._await_stop_records(records)
        if target_ids:
            await self._drain_cancelled_unstopped_routers(only_ids=target_ids)

    async def await_drain_tasks(self) -> None:
        """Await all currently registered router stop and exclusive adapter close tasks."""
        while True:
            with self._lock:
                self._capture_running_loop_locked()
                records = list(self._active_stop_records.values())
                adapter_tasks = list(self._active_adapter_tasks)
                adapter_futures = list(self._active_adapter_futures)
                has_unstopped = bool(self._cancelled_unstopped_routers)
            if not records and not adapter_tasks and not adapter_futures and not has_unstopped:
                return
            await self._await_stop_records(records)
            await self._drain_cancelled_unstopped_routers()
            running_loop = asyncio.get_running_loop()
            for task in adapter_tasks:
                if not task.done():
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        current = asyncio.current_task()
                        if current is not None and current.cancelling():
                            raise
                    except Exception:
                        pass
                if task.done():
                    with self._lock:
                        self._active_adapter_tasks.discard(task)
            for cf_fut in adapter_futures:
                if not cf_fut.done():
                    try:
                        await asyncio.wrap_future(cf_fut, loop=running_loop)
                    except asyncio.CancelledError:
                        current = asyncio.current_task()
                        if current is not None and current.cancelling():
                            raise
                    except Exception:
                        pass
                if cf_fut.done():
                    with self._lock:
                        self._active_adapter_futures.discard(cf_fut)

    def _on_bundle_drained(self, old_bundle: PublishedModelBundle) -> None:
        with self._lock:
            self._retiring_bundles.discard(old_bundle)
            still_live = self.live_adapter_ids()
            for other in self._retiring_bundles:
                if other is not old_bundle:
                    for ep in other.endpoints:
                        still_live.add(id(ep.adapter))
                    if other.embedding_adapter is not None:
                        still_live.add(id(other.embedding_adapter))
                        for backend in getattr(other.embedding_adapter, "backends", ()):
                            still_live.add(id(backend))

            if isinstance(
                old_bundle.router, ManagedRouter
            ) and not self._is_router_managed_by_any_bundle_locked(old_bundle.router):
                self._register_router_stop_locked(
                    old_bundle.router,
                    model_id=old_bundle.model_id,
                    stamp=old_bundle.stamp,
                )

            if old_bundle.model_id not in self._bundles and not any(
                b.model_id == old_bundle.model_id for b in self._retiring_bundles
            ):
                self._routewise_states.pop(old_bundle.model_id, None)

        unregistered_providers: set[str] = set()
        for ep in old_bundle.endpoints:
            if id(ep.adapter) not in still_live:
                self.close_adapter(ep.adapter, ep.spec.key_provider)
                if ep.spec.key_provider:
                    unregistered_providers.add(ep.spec.key_provider)
        emb = old_bundle.embedding_adapter
        if emb is not None:
            for backend in getattr(emb, "backends", ()):
                if id(backend) not in still_live:
                    kp = self._adapter_key_provider(backend)
                    self.close_adapter(backend, kp)
                    if kp:
                        unregistered_providers.add(kp)
            if id(emb) not in still_live:
                kp = self._adapter_key_provider(emb)
                self.close_adapter(emb, kp)
                if kp:
                    unregistered_providers.add(kp)

        if unregistered_providers and callable(self.on_adapter_unregistered):
            for provider in unregistered_providers:
                with contextlib.suppress(Exception):
                    self.on_adapter_unregistered(provider)

    def publish(
        self,
        bundle: PublishedModelBundle,
        *,
        services: Any | None = None,
        before_visible_commit: Callable[[], None] | None = None,
        unbundled_prior_router: Any | None = None,
        expected_generation: int | None = None,
    ) -> PublishedModelBundle | None:
        """Atomically publish *bundle* and schedule ref-counted retirement of any prior bundle."""
        previous_owner_to_stop: Any | None = None
        with self._lock:
            self._capture_running_loop_locked()

            if (
                expected_generation is not None
                and self._model_generations.get(bundle.model_id, 0) != expected_generation
            ):
                raise RoutingConflictError(
                    f"Routing generation for model {bundle.model_id!r} changed concurrently"
                )

            from serving.servers.routewise_compat import routewise_router_for

            rw_router = routewise_router_for(bundle.router)
            if self.is_router_retired(bundle.router) or (
                rw_router is not None and self.is_router_retired(rw_router)
            ):
                raise RoutingConflictError(
                    f"Cannot publish model {bundle.model_id!r} with a retired router instance"
                )
            if self.bundle_has_closed_adapter(bundle):
                raise RoutingConflictError(
                    f"Cannot publish model {bundle.model_id!r} with an already-closed adapter"
                )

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

            if rw_router is not None:
                self._routewise_states[bundle.model_id] = rw_router.runtime_state
                bind_lease = getattr(rw_router, "bind_bundle_lease_source", None)
                if callable(bind_lease):
                    bind_lease(bundle._try_acquire_active_lease)
            else:
                existing_state = self._routewise_states.get(bundle.model_id)
                if existing_state is not None:
                    relinquished_owner, _ = existing_state.relinquish_owner()
                    if previous_owner_to_stop is None:
                        previous_owner_to_stop = relinquished_owner

            self._retired_models.discard(bundle.model_id)
            if self.security_gate.is_canonical_model_retired(bundle.model_id):
                allowed_rids = (
                    frozenset(ep.spec.route_id for ep in bundle.endpoints if not ep.spec.disabled)
                    if bundle.endpoints
                    else None
                )
                disabled_rids = frozenset(
                    ep.spec.route_id for ep in bundle.endpoints if ep.spec.disabled
                )
                self.security_gate.clear_retirement_on_publish(
                    bundle.model_id,
                    stamp=bundle.stamp,
                    aliases=(),
                    required_role=bundle.required_role,
                    allowed_route_ids=allowed_rids,
                    disabled_route_ids=disabled_rids,
                )
            self._alias_to_canonical.pop(bundle.model_id, None)
            bundle.set_lease_zero_callback(self._notify_lease_zero)
            self._bundles[bundle.model_id] = bundle
            self._bump_model_generation_locked(bundle.model_id)
            registered_aliases: list[str] = []
            for alias in bundle.aliases:
                if self._can_register_alias_locked(bundle.model_id, alias):
                    self._alias_to_canonical[alias] = bundle.model_id
                    registered_aliases.append(alias)
            self.security_gate.replace_aliases(bundle.model_id, tuple(registered_aliases))

            if previous is not None and previous is not bundle:
                self._retiring_bundles.add(previous)
                previous.mark_retired(self._on_bundle_drained)

            if (
                unbundled_prior_router is not None
                and unbundled_prior_router is not bundle.router
                and isinstance(unbundled_prior_router, ManagedRouter)
                and not self._is_router_managed_by_any_bundle_locked(unbundled_prior_router)
            ):
                self._register_router_stop_locked(
                    unbundled_prior_router,
                    model_id=bundle.model_id,
                    stamp=bundle.stamp,
                )

            if (
                previous_owner_to_stop is not None
                and not self._is_router_managed_by_any_bundle_locked(previous_owner_to_stop)
            ):
                self._register_router_stop_locked(
                    previous_owner_to_stop,
                    model_id=bundle.model_id,
                    stamp=previous.stamp if previous is not None else bundle.stamp,
                )

        return previous

    def retire(
        self,
        canonical_model_id: str,
        *,
        services: Any | None = None,
        unbundled_prior_router: Any | None = None,
    ) -> PublishedModelBundle | None:
        """Atomically unlink *canonical_model_id* and drain in-flight leases before closing."""
        _ = services
        relinquished_owner: Any | None = None
        with self._lock:
            self._capture_running_loop_locked()
            previous = self._bundles.pop(canonical_model_id, None)
            self._retired_models.add(canonical_model_id)
            self._bump_model_generation_locked(canonical_model_id)
            existing_state = self._routewise_states.get(canonical_model_id)
            if existing_state is not None:
                relinquished_owner, _ = existing_state.relinquish_owner()
            if previous is None and not any(
                b.model_id == canonical_model_id for b in self._retiring_bundles
            ):
                self._routewise_states.pop(canonical_model_id, None)
            owned_aliases = (
                tuple(
                    alias
                    for alias in previous.aliases
                    if alias != canonical_model_id
                    and alias not in self._bundles
                    and self._alias_to_canonical.get(alias) == canonical_model_id
                )
                if previous is not None
                else ()
            )
            self.security_gate.mark_model_retired(
                canonical_model_id,
                aliases=owned_aliases,
            )
            if previous is not None:
                for alias in previous.aliases:
                    if self._alias_to_canonical.get(alias) == canonical_model_id:
                        self._alias_to_canonical.pop(alias, None)
            if previous is not None:
                self._retiring_bundles.add(previous)
                previous.mark_retired(self._on_bundle_drained)
            if (
                unbundled_prior_router is not None
                and isinstance(unbundled_prior_router, ManagedRouter)
                and not self._is_router_managed_by_any_bundle_locked(unbundled_prior_router)
            ):
                self._register_router_stop_locked(
                    unbundled_prior_router,
                    model_id=canonical_model_id,
                    stamp=previous.stamp if previous is not None else "retire",
                )
            if relinquished_owner is not None and not self._is_router_managed_by_any_bundle_locked(
                relinquished_owner
            ):
                self._register_router_stop_locked(
                    relinquished_owner,
                    model_id=canonical_model_id,
                    stamp=previous.stamp if previous is not None else "retire",
                )
        return previous
