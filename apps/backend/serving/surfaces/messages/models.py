"""Immutable request preparation snapshots for Anthropic Messages execution."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from serving.surfaces.messages.routewise_gate import copy_messages_body

if TYPE_CHECKING:
    from collections.abc import Callable

    from serving.adapters.reasoning_effort import ResolvedReasoning
    from serving.protocols.reasoning import ReasoningIntent
    from serving.utils.session_identity import SessionIdentity


def snapshot_locked_body(
    body: dict[str, Any],
    resolved: ResolvedReasoning | None,
    had_reasoning_effort: bool,
    orig_reasoning_effort: Any,
    copy_body: Callable[[dict[str, Any]], dict[str, Any] | None] = copy_messages_body,
) -> dict[str, Any] | None:
    """Return a container copy of *body* with pre-resolution ``reasoning_effort`` restored.

    Replaces the ``_snapshot_locked_body`` closure in ``_execute_messages_bound``
    so Nimbus and RouteWise pool paths take a clean post-rewrite body snapshot
    without capturing outer locals.
    """
    snap = copy_body(body)
    if snap is None:
        return None
    if resolved is not None:
        if had_reasoning_effort:
            snap["reasoning_effort"] = orig_reasoning_effort
        else:
            snap.pop("reasoning_effort", None)
    return snap


@dataclass(slots=True, frozen=True)
class PreparedMessagesRequest:
    """Immutable snapshot of a resolved and prepared Anthropic Messages request."""

    request_id: str
    start: float
    asked_model: str
    asked_model_for_gate: str
    canonical: str
    route_model: str
    served_model_id: str | None
    all_served_names: frozenset[str]
    request_payload_for_log: dict[str, Any]
    messages_for_log: Any
    params_for_log: dict[str, Any]
    declared_session: SessionIdentity | None
    forwarded_headers: dict[str, str]
    intent: ReasoningIntent
    resolved_reasoning: ResolvedReasoning | None
    reasoning_scope: frozenset[str] | None
    foreign_thinking_stripped: bool
    is_synthetic_probe: bool
    caller_role_for_gate: str
    model_role_exempt: bool
    reroute_info: dict[str, Any] | None
    orig_reasoning_effort: Any
    had_reasoning_effort: bool

    def snapshot_locked_body(
        self,
        body: dict[str, Any],
        copy_body: Callable[[dict[str, Any]], dict[str, Any] | None] = copy_messages_body,
    ) -> dict[str, Any] | None:
        """Snapshot *body* with its original ``reasoning_effort`` state restored."""
        return snapshot_locked_body(
            body,
            self.resolved_reasoning,
            self.had_reasoning_effort,
            self.orig_reasoning_effort,
            copy_body,
        )
