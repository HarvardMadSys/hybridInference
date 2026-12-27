"""Shared test doubles for routing observability contracts."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from routing.observability import CircuitAlertPolicy

if TYPE_CHECKING:
    from collections.abc import Callable


class RecordingHealthAlertSink:
    """In-memory ``EndpointHealthAlertSink`` for pure routing unit tests."""

    def __init__(
        self,
        *,
        policy: CircuitAlertPolicy | None = None,
        deliver_result: bool = True,
    ) -> None:
        self.policy = policy if policy is not None else CircuitAlertPolicy()
        self.deliver_result = deliver_result
        self.interrupted_settles: list[str] = []
        self.suppressed: list[dict[str, Any]] = []
        self.transitions: list[dict[str, Any]] = []

    def circuit_policy(self) -> CircuitAlertPolicy:
        """Return the configured test policy."""
        return self.policy

    def interrupt_settle(self, key: str) -> None:
        """Record a settle interruption."""
        self.interrupted_settles.append(key)

    def record_suppressed(
        self,
        key: str,
        *,
        reason: str,
        title: str,
        context: dict[str, Any],
    ) -> None:
        """Record a suppressed state-alert decision."""
        self.suppressed.append(
            {
                "key": key,
                "reason": reason,
                "title": title,
                "context": dict(context),
            }
        )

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
        """Record a firing or resolving transition and return ``deliver_result``."""
        self.transitions.append(
            {
                "key": key,
                "breached": breached,
                "title": title,
                "context": context(),
                "cooldown_sec": cooldown_sec,
                "settle_sec": settle_sec,
                "fence": fence,
            }
        )
        return self.deliver_result

    def firing_transitions(self) -> list[dict[str, Any]]:
        """Return only recorded firing (``breached=True``) transitions."""
        return [t for t in self.transitions if t["breached"] is True]
