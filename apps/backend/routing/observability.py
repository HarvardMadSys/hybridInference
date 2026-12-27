"""Routing-layer observability contracts (alert sink and detached task tracking).

Keeps ``routing/`` independent of ``serving.observability`` while letting the
composition root inject concrete alerting and task-tracking implementations.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Callable


@dataclass(frozen=True, slots=True)
class CircuitAlertPolicy:
    """Effective circuit-open alerting knobs read by the breaker."""

    enabled: bool = True
    cooldown_sec: float = 300.0
    settle_sec: float = 60.0
    page_on_usage_limit: bool = True


@runtime_checkable
class EndpointHealthAlertSink(Protocol):
    """Boundary through which endpoint health reports state transitions."""

    def circuit_policy(self) -> CircuitAlertPolicy:
        """Return the active circuit-open alert policy."""
        ...

    def interrupt_settle(self, key: str) -> None:
        """Cancel any pending recovery settle for ``key`` on recurrence."""
        ...

    def record_suppressed(
        self,
        key: str,
        *,
        reason: str,
        title: str,
        context: dict[str, Any],
    ) -> None:
        """Record a breach held back before reaching transition delivery."""
        ...

    async def report_transition(
        self,
        *,
        key: str,
        breached: bool,
        title: str,
        context: Callable[[], dict[str, Any]],
        cooldown_sec: float,
        settle_sec: float = 0.0,
        fence: Callable[[], bool] | None = None,
    ) -> bool:
        """Report a firing or resolving state transition; return whether delivered."""
        ...


class NullHealthAlertSink:
    """Default no-op alert sink for isolated routing usage and pure unit tests."""

    def __init__(self, policy: CircuitAlertPolicy | None = None) -> None:
        self._policy = policy if policy is not None else CircuitAlertPolicy()

    def circuit_policy(self) -> CircuitAlertPolicy:
        """Return the configured default policy."""
        return self._policy

    def interrupt_settle(self, key: str) -> None:
        """No-op settle interruption."""

    def record_suppressed(
        self,
        key: str,
        *,
        reason: str,
        title: str,
        context: dict[str, Any],
    ) -> None:
        """No-op suppressed decision recorder."""

    async def report_transition(
        self,
        *,
        key: str,
        breached: bool,
        title: str,
        context: Callable[[], dict[str, Any]],
        cooldown_sec: float,
        settle_sec: float = 0.0,
        fence: Callable[[], bool] | None = None,
    ) -> bool:
        """No-op transition delivery; always returns False."""
        return False


class TaskTracker(Protocol):
    """Track a background task until completion and return it."""

    def __call__(self, task: asyncio.Task[Any], *, name: str = "") -> asyncio.Task[Any]:
        """Register ``task`` under ``name`` and return ``task``."""
        ...


def noop_task_tracker(task: asyncio.Task[Any], *, name: str = "") -> asyncio.Task[Any]:
    """Default task tracker that returns ``task`` unchanged."""
    return task
