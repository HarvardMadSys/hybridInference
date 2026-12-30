"""HTTP-agnostic domain exceptions for routing configuration and snapshots."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = [
    "BaseUrlNotResolvedError",
    "EpochChangedError",
    "PrivateUpstreamRefusedError",
    "RoutesNotResolvedError",
    "RoutingBadGatewayError",
    "RoutingBadRequestError",
    "RoutingBuildRacedError",
    "RoutingConflictError",
    "RoutingRuntimeError",
    "RoutingUnavailableError",
    "RoutingValidationError",
    "StoredRouteUnbuildableError",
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


class RoutingBadRequestError(RoutingRuntimeError):
    """Malformed or unknown provider target request (HTTP 400)."""

    def __init__(self, detail: str) -> None:
        """Initialize a 400 bad request error."""
        super().__init__(detail, status_code=400)


class RoutingConflictError(RoutingRuntimeError):
    """Concurrent revision mismatch or managed Nimbus lease conflict (HTTP 409)."""

    def __init__(self, detail: str) -> None:
        """Initialize a 409 conflict error."""
        super().__init__(detail, status_code=409)


class RoutingBuildRacedError(RoutingConflictError):
    """The model's stored or live state moved while its bundle was built; a new build can pass."""


class EpochChangedError(RoutingBuildRacedError):
    """Raised when the database routing epoch changed mid-build, requiring full resync."""

    def __init__(self, expected_epoch: str, observed_epoch: str) -> None:
        """Record expected and observed epochs for caller recovery."""
        self.expected_epoch = expected_epoch
        self.observed_epoch = observed_epoch
        super().__init__(
            f"Routing epoch changed from {expected_epoch!r} to {observed_epoch!r}; "
            "discarding stale build for full reconciliation"
        )


class RoutingValidationError(RoutingRuntimeError):
    """Semantic validation failure for routing bindings or configuration (HTTP 422)."""

    def __init__(self, detail: str) -> None:
        """Initialize a 422 validation error."""
        super().__init__(detail, status_code=422)


class PrivateUpstreamRefusedError(RoutingValidationError):
    """Base URL resolved to a private, loopback, or link-local address when disallowed."""


class BaseUrlNotResolvedError(RoutingValidationError):
    """Base URL hostname failed DNS resolution or timed out."""


class RoutingBadGatewayError(RoutingRuntimeError):
    """Upstream discovery failure while resolving provider endpoint metadata (HTTP 502).

    ``retryable`` is False when asking again gives the same answer.
    """

    def __init__(self, detail: str, *, retryable: bool = True) -> None:
        """Initialize a 502 bad gateway error."""
        self.retryable = retryable
        super().__init__(detail, status_code=502)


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


class StoredRouteUnbuildableError(RoutingRuntimeError):
    """A stored route cannot be built until an administrator fixes or deletes it."""

    def __init__(self, route_id: str, exc: Exception) -> None:
        """Record the unbuildable route identifier and underlying cause."""
        self.route_id = route_id
        self.cause = exc
        detail = getattr(exc, "detail", None)
        if isinstance(exc, RoutingRuntimeError) and exc.detail:
            reason = exc.detail
        elif isinstance(detail, str) and detail:
            reason = detail
        else:
            reason = "its stored values are not valid"
        super().__init__(
            f"stored route {route_id!r} cannot be built ({reason}). "
            "Fix or delete that route first.",
            status_code=503,
        )
