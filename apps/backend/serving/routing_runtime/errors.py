"""HTTP-agnostic domain exceptions for routing configuration and snapshots."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = [
    "RoutesNotResolvedError",
    "RoutingConflictError",
    "RoutingRuntimeError",
    "RoutingUnavailableError",
    "RoutingValidationError",
]


class RoutingRuntimeError(Exception):
    """Base domain error raised by routing config and snapshot helpers.

    HTTP handlers convert this into ``fastapi.HTTPException`` using
    ``status_code`` and ``detail``, keeping ``serving/routing_runtime`` and
    ``serving/config`` free of FastAPI dependencies.
    """

    def __init__(self, detail: str, *, status_code: int = 422) -> None:
        """Initialize the error with a message and HTTP-equivalent status code."""
        self.status_code = int(status_code)
        self.detail = str(detail)
        super().__init__(self.detail)


class RoutingConflictError(RoutingRuntimeError):
    """Concurrent revision mismatch or managed Nimbus lease conflict (HTTP 409)."""

    def __init__(self, detail: str) -> None:
        """Initialize a 409 conflict error."""
        super().__init__(detail, status_code=409)


class RoutingValidationError(RoutingRuntimeError):
    """Semantic validation failure for routing bindings or configuration (HTTP 422)."""

    def __init__(self, detail: str) -> None:
        """Initialize a 422 validation error."""
        super().__init__(detail, status_code=422)


class RoutingUnavailableError(RoutingRuntimeError):
    """Transient store failure while reading routing snapshots (HTTP 503)."""

    def __init__(self, detail: str) -> None:
        """Initialize a 503 unavailable error."""
        super().__init__(detail, status_code=503)


class RoutesNotResolvedError(Exception):
    """Stored routes left as they were because their host did not resolve.

    Raised once the rest of the model is applied, so that the routing refresh
    tries the model again.
    """

    def __init__(
        self,
        model_id: str,
        unresolved: Sequence[tuple[str, Any]],
        *,
        nimbus_only: bool = False,
    ) -> None:
        """Record unresolved route hostnames for retry on the next refresh."""
        self.nimbus_only = nimbus_only
        routes = ", ".join(
            f"{route_id!r} ({getattr(exc, 'detail', str(exc))})" for route_id, exc in unresolved
        )
        super().__init__(f"model {model_id!r} waits for these routes' hosts to resolve: {routes}")
