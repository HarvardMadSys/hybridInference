"""Serving-layer implementation of :class:`routing.observability.EndpointHealthAlertSink`."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from routing.observability import CircuitAlertPolicy
from serving.observability.alert_history import hooks as alert_history
from serving.observability.alerts import AlertSeverity, alert_on_transition, interrupt_settle
from serving.observability.state_alert_policy import circuit_open_policy

if TYPE_CHECKING:
    from collections.abc import Callable


class ServingHealthAlertSink:
    """Bridge routing endpoint-health transitions into ``serving.observability``."""

    def circuit_policy(self) -> CircuitAlertPolicy:
        """Return the active startup-configured circuit-open alert policy."""
        policy = circuit_open_policy()
        return CircuitAlertPolicy(
            enabled=bool(policy.enabled),
            cooldown_sec=float(policy.cooldown_sec),
            settle_sec=float(policy.settle_sec),
            page_on_usage_limit=bool(policy.page_on_usage_limit),
        )

    def interrupt_settle(self, key: str) -> None:
        """Cancel any pending recovery settle timer for ``key``."""
        interrupt_settle(key)

    def record_suppressed(
        self,
        key: str,
        *,
        reason: str,
        title: str,
        context: dict[str, Any],
    ) -> None:
        """Record a suppressed state-alert decision into alert history."""
        alert_history.external_decision(
            key,
            reason=reason,
            severity=AlertSeverity.ERROR,
            title=title,
            kind="state",
            context=context,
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
        """Deliver a state-change transition through ``alert_on_transition``."""
        cooldown_arg: Any = int(cooldown_sec) if float(cooldown_sec).is_integer() else cooldown_sec
        return await alert_on_transition(
            key=key,
            breached=breached,
            severity=AlertSeverity.ERROR,
            title=title,
            context=context,
            cooldown_sec=cooldown_arg,
            kind="state",
            settle_sec=settle_sec,
            fence=fence,
        )
