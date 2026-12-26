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
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

__all__ = [
    "AttemptDispatchState",
    "get_attempt_state",
    "get_bundle_lease",
    "is_attempt_field_set",
    "push_attempt_state",
    "push_bundle_lease",
    "raw_attempt_state",
    "resolve_attempt_field",
    "validate_upstream_send",
]

_UNSET: Any = object()


@dataclass(frozen=True, slots=True)
class AttemptDispatchState:
    """Attempt-scoped dispatch controls pushed by routers for downstream adapters."""

    send_validator: Callable[[Any, str | None], None] | None = None
    priority: int | None = None
    queue_deadline: float | None = None
    dispatch_watch: Any | None = None
    engine_hold: Any | None = None
    admission_terms: Any | None = None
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
    next_state = AttemptDispatchState(
        send_validator=(
            base.send_validator
            if updates.get("send_validator", _UNSET) is _UNSET
            else updates["send_validator"]
        ),
        priority=(
            base.priority if updates.get("priority", _UNSET) is _UNSET else updates["priority"]
        ),
        queue_deadline=(
            base.queue_deadline
            if updates.get("queue_deadline", _UNSET) is _UNSET
            else updates["queue_deadline"]
        ),
        dispatch_watch=(
            base.dispatch_watch
            if updates.get("dispatch_watch", _UNSET) is _UNSET
            else updates["dispatch_watch"]
        ),
        engine_hold=(
            base.engine_hold
            if updates.get("engine_hold", _UNSET) is _UNSET
            else updates["engine_hold"]
        ),
        admission_terms=(
            base.admission_terms
            if updates.get("admission_terms", _UNSET) is _UNSET
            else updates["admission_terms"]
        ),
        model=base.model if updates.get("model", _UNSET) is _UNSET else updates["model"],
        provider=(
            base.provider if updates.get("provider", _UNSET) is _UNSET else updates["provider"]
        ),
    )
    next_explicit = explicit | frozenset(
        key for key, value in updates.items() if value is not _UNSET
    )
    state_token = _attempt_state.set(next_state)
    explicit_token = _attempt_explicit_fields.set(next_explicit)
    try:
        yield
    finally:
        _attempt_explicit_fields.reset(explicit_token)
        _attempt_state.reset(state_token)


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
