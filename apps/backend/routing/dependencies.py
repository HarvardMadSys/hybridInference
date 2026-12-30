"""Explicit dependencies shared by router instances built at application startup."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from routing.observability import TaskTracker, noop_task_tracker

if TYPE_CHECKING:
    from routing.endpoint_health import EndpointHealthRegistry
    from routing.protocols import OutboundDispatchGate
    from routing.routewise.quota import QuotaFetcherResolver


@dataclass(frozen=True, slots=True)
class RouterBuildDependencies:
    """Process-scoped collaborators supplied to router strategy factories."""

    health_registry: EndpointHealthRegistry
    dispatch_gate: OutboundDispatchGate | None = None
    quota_fetcher_resolver: QuotaFetcherResolver | None = None
    task_tracker: TaskTracker = noop_task_tracker
    worker_count: int | None = None
