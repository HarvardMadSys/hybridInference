"""Per-attempt dispatch context passed from routers to adapters without ``req_ctx``.

Routers push attempt-scoped controls (send validators, priority, queue
deadlines, dispatch watches, engine holds, admission terms, and route identity)
through :func:`push_attempt_state`, and adapters read them from
:func:`get_attempt_state` or :func:`resolve_attempt_field`.

This module imports only the Python standard library so routing modules can
depend on it without pulling in serving-layer request context or configuration.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from serving.adapters.engine_admission import AdmissionTerms
    from serving.adapters.upstream_limiter import EngineHold

__all__ = [
    "AttemptDispatchState",
    "check_dispatch_guard",
    "clear_dispatch_guard",
    "get_attempt_state",
    "get_bundle_lease",
    "get_dispatch_guard",
    "is_attempt_field_set",
    "push_attempt_state",
    "push_bundle_lease",
    "push_dispatch_guard",
    "raw_attempt_state",
    "resolve_attempt_field",
    "validate_upstream_send",
]


@dataclass(frozen=True, slots=True)
class AttemptDispatchState:
    """Attempt-scoped dispatch controls pushed by routers for downstream adapters."""

    send_validator: Callable[[Any, str | None], None] | None = None
    priority: int | None = None
    queue_deadline: float | None = None
    dispatch_watch: Any | None = None
    engine_hold: EngineHold | None = None
    admission_terms: AdmissionTerms | None = None
    model: str | None = None
    provider: str | None = None


_EMPTY_STATE = AttemptDispatchState()
_STATE_FIELDS = frozenset(AttemptDispatchState.__slots__)

_attempt_state: ContextVar[AttemptDispatchState | None] = ContextVar(
    "attempt_dispatch_state", default=None
)
_attempt_explicit_fields: ContextVar[frozenset[str]] = ContextVar(
    "attempt_dispatch_explicit_fields", default=frozenset()
)
# Separate ContextVar for the active request's ``_BundleLease`` so per-step
# stream wrapping never touches or resets request or attempt context.
_bundle_lease: ContextVar[Any | None] = ContextVar("routing_bundle_lease", default=None)
# Separate ContextVar for pre-dispatch attempt guards (e.g. shadow kill switches)
# so outer stream wrappers never touch or reset router-owned AttemptDispatchState
# across generator yields.
_dispatch_guard: ContextVar[Callable[[], None] | None] = ContextVar(
    "attempt_dispatch_guard", default=None
)


def raw_attempt_state() -> AttemptDispatchState | None:
    """Return the active :class:`AttemptDispatchState`, or ``None`` outside any push."""
    return _attempt_state.get()


def get_attempt_state() -> AttemptDispatchState:
    """Return the active :class:`AttemptDispatchState`, or an empty default instance."""
    state = _attempt_state.get()
    return state if state is not None else _EMPTY_STATE


def is_attempt_field_set(field_name: str) -> bool:
    """Return whether *field_name* was explicitly set in an active attempt scope."""
    return _attempt_state.get() is not None and field_name in _attempt_explicit_fields.get()


def resolve_attempt_field(field_name: str, fallback: Callable[[], Any]) -> Any:
    """Return *field_name* from attempt state if explicitly set, else call *fallback*."""
    state = _attempt_state.get()
    if state is not None and field_name in _attempt_explicit_fields.get():
        return getattr(state, field_name)
    return fallback()


@contextmanager
def push_attempt_state(**updates: Any) -> Iterator[None]:
    """Push attempt-scoped dispatch fields, inheriting omitted keys from outer scopes.

    Passing an explicit ``None`` overrides any outer value (and prevents
    downstream readers from falling back to ``req_ctx`` for that field), while
    omitted keys inherit from the enclosing :class:`AttemptDispatchState`.
    """
    unknown = set(updates) - _STATE_FIELDS
    if unknown:
        names = ", ".join(sorted(unknown))
        raise TypeError(f"Unknown AttemptDispatchState field(s): {names}")

    base = _attempt_state.get() or _EMPTY_STATE
    explicit = _attempt_explicit_fields.get()
    next_state = replace(base, **updates)
    next_explicit = explicit | frozenset(updates)
    state_token = _attempt_state.set(next_state)
    explicit_token = _attempt_explicit_fields.set(next_explicit)
    try:
        yield
    finally:
        _attempt_explicit_fields.reset(explicit_token)
        _attempt_state.reset(state_token)


def get_dispatch_guard() -> Callable[[], None] | None:
    """Return the active pre-dispatch guard callback, if any."""
    return _dispatch_guard.get()


def check_dispatch_guard() -> None:
    """Invoke the active pre-dispatch guard callback, if one is installed."""
    guard = _dispatch_guard.get()
    if callable(guard):
        guard()


@contextmanager
def push_dispatch_guard(guard: Callable[[], None] | None) -> Iterator[None]:
    """Push *guard* into its own ContextVar without touching router attempt state.

    When an outer guard is already installed, the inner guard runs first and
    then the outer guard.
    """
    if guard is None:
        yield
        return
    outer = _dispatch_guard.get()
    if outer is None or outer is guard:
        effective: Callable[[], None] = guard
    else:

        def effective() -> None:
            guard()
            outer()

    token = _dispatch_guard.set(effective)
    try:
        yield
    finally:
        _dispatch_guard.reset(token)


@contextmanager
def clear_dispatch_guard() -> Iterator[None]:
    """Clear the active dispatch guard in its own ContextVar without touching attempt state."""
    if _dispatch_guard.get() is None:
        yield
        return
    token = _dispatch_guard.set(None)
    try:
        yield
    finally:
        _dispatch_guard.reset(token)


def validate_upstream_send(adapter: Any, *, api_key: str | None = None) -> None:
    """Invoke the active attempt's send-time validator, if one is installed."""
    state = _attempt_state.get()
    if state is None:
        return
    validator = state.send_validator
    if callable(validator):
        validator(adapter, api_key)


def get_bundle_lease() -> Any | None:
    """Return the active request's bound ``_BundleLease``, if any."""
    return _bundle_lease.get()


@contextmanager
def push_bundle_lease(lease: Any | None, *, bind_task: bool = True) -> Iterator[None]:
    """Bind *lease* into its own ContextVar without touching request or attempt state."""
    if lease is None:
        yield
        return
    if bind_task:
        bind = getattr(lease, "bind_current_task", None)
        if callable(bind):
            bind()
    token = _bundle_lease.set(lease)
    try:
        yield
    finally:
        _bundle_lease.reset(token)
