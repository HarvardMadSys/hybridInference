"""Attempt history and routing metadata for the hybrid dispatch layer.

One request handled by :class:`routing.hybrid.HybridRouter` can be served by
more than one execution backend: attempt 1 on local, the answer from cloud. The
``_routing`` metadata that explains that -- which attempts failed, which backend
answered, whether the policy's preferred target could be honored -- is plain
data, and the streaming path serializes the same records into one synthetic SSE
frame.

That record shape lives here so it has a single home: the router keeps the
coordination (which attempt runs next, which error a caller sees, when a stream
is committed) and this module only materializes the metadata those decisions
produce. Field names are part of the contract: the DB log and the fallback
diagnostic resolve an attempt's provider from these records, and a record that
drops a field loses attribution instead of failing loudly.

The single-router equivalents live in :mod:`routing.telemetry`, which builds
them from an adapter it holds. This layer holds no adapters, so an attempt's
provider and endpoint can only come from the failing router's own ``_routing``
block, and the record is keyed by the backend that ran it.

Nothing here selects a backend, dispatches an attempt, or decides an outcome.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from routing.endpoint_health import http_status_of
from routing.telemetry import attempt_error, is_uncharged_failure
from serving.exceptions import lost_answer

if TYPE_CHECKING:
    from routing.decisions import RoutingTarget

__all__ = [
    "attach_attempt_history",
    "attempt_history_chunk",
    "attempt_record",
    "attempt_records",
    "failed_endpoint",
    "merge_attempt_history",
    "tag_backend",
    "tag_preference",
]


def failed_endpoint(backend_name: str, endpoint_id: str | None, exc: BaseException) -> str:
    """Return the endpoint ``exc`` came from, or the plan's when it names none."""
    routing = getattr(exc, "_routing", None)
    observed = routing.get("endpoint_id") if isinstance(routing, dict) else None
    return str(observed or endpoint_id or backend_name)


def attempt_records(
    backend_name: str,
    endpoint_id: str | None,
    exc: BaseException,
) -> list[dict[str, Any]]:
    """Return a record of every upstream attempt behind one failed dispatch, in order.

    A pool that walked several of its routes raises one error, whose ``_routing``
    block lists them all. A dispatch that lists none is its own one attempt.
    """
    routing = getattr(exc, "_routing", None)
    walked = routing.get("failed_attempts") if isinstance(routing, dict) else None
    records = [
        {**record, "backend": backend_name}
        for record in (walked if isinstance(walked, list) else [])
        if isinstance(record, dict)
    ]
    return records or [attempt_record(backend_name, endpoint_id, exc)]


def attempt_record(
    backend_name: str,
    endpoint_id: str | None,
    exc: BaseException,
) -> dict[str, Any]:
    """Return the routing-metadata record for one failed attempt.

    The shape keeps the fields the single router's ``failed_attempt`` produced --
    ``provider``, ``endpoint_id``, ``error_type``, ``error`` (the same
    operator-safe text, :func:`routing.telemetry.attempt_error`), ``status_code``
    when the failure carried one, and ``uncharged`` for a failure no endpoint
    is charged with -- because consumers read them: the DB log and the fallback diagnostic both resolve an attempt's
    provider from here, and a record without one loses the attribution rather
    than failing loudly. ``backend`` is added, since once one request can span two
    execution domains "which domain" is worth recording and no legacy field
    carries it.

    ``provider`` comes from the failing router's own ``_routing`` block, which is
    the only place this layer can read it: it holds no adapters. An attempt that
    failed before any router touched it -- an empty stream -- has no provider to
    report, and the caller falls back to the endpoint id as it always did.
    """
    error_routing = getattr(exc, "_routing", None)
    routing = error_routing if isinstance(error_routing, dict) else {}
    record: dict[str, Any] = {
        "endpoint_id": failed_endpoint(backend_name, endpoint_id, exc),
        "error_type": exc.__class__.__name__,
        "error": attempt_error(exc),
    }
    provider = routing.get("provider")
    if provider:
        record["provider"] = str(provider)
    status = http_status_of(exc)
    if status is not None:
        record["status_code"] = status
    if is_uncharged_failure(exc):
        record["uncharged"] = True
    if lost_answer(exc):
        record["earlier_answer_lost"] = True
    record["backend"] = backend_name
    return record


def merge_attempt_history(response: dict[str, Any], attempts: list[dict[str, Any]]) -> None:
    """Put every earlier attempt ahead of the serving pool's own in the routing metadata.

    The list is in the order the attempts ran: its first entry is read as the
    failure that started the fallback.
    """
    if not attempts:
        return
    routing = response.get("_routing")
    if not isinstance(routing, dict):
        routing = {}
        response["_routing"] = routing
    routing.setdefault("fallback", True)
    existing = routing.get("failed_attempts")
    routing["failed_attempts"] = [
        *attempts,
        *(existing if isinstance(existing, list) else []),
    ]


def attempt_history_chunk(
    attempts: list[dict[str, Any]],
    *,
    target: RoutingTarget | None,
    resolved_endpoint: str | None,
) -> dict[str, Any]:
    """Build the routing-metadata chunk carrying earlier backends' attempts.

    Also carries the preferred target, so the stream's routing metadata explains
    why this fallback happened the same way the non-streaming answer does.
    """
    routing: dict[str, Any] = {"fallback": True, "failed_attempts": attempts}
    if resolved_endpoint is not None:
        routing["preferred_endpoint_id"] = resolved_endpoint
    if target is not None:
        routing["preferred_target"] = target.describe()
        routing["preference_in_range"] = resolved_endpoint is not None
    return {"choices": [], "_routing": routing}


def attach_attempt_history(exc: BaseException, attempts: list[dict[str, Any]]) -> None:
    """Record every attempt on the error the caller is told about.

    ``attempts`` is the whole request in the order it ran, including what the
    error's own router listed, so it replaces that list. The order is read: the
    first entry is the failure that started the fallback, and a last entry
    naming the error's own endpoint is the terminal attempt, counted once.
    """
    if not attempts:
        return
    routing = getattr(exc, "_routing", None)
    if isinstance(routing, dict):
        routing["failed_attempts"] = list(attempts)


def tag_backend(response: dict[str, Any], backend_name: str) -> None:
    """Record the serving backend in a response's routing metadata."""
    routing = response.get("_routing")
    if isinstance(routing, dict):
        routing.setdefault("backend", backend_name)


def tag_preference(
    response: dict[str, Any],
    target: RoutingTarget | None,
    resolved_endpoint: str | None,
) -> None:
    """Record the policy's target and whether this backend could honor it."""
    routing = response.get("_routing")
    if not isinstance(routing, dict):
        return
    if resolved_endpoint is not None:
        routing.setdefault("preferred_endpoint_id", resolved_endpoint)
    if target is not None:
        routing.setdefault("preferred_target", target.describe())
        routing.setdefault("preference_in_range", resolved_endpoint is not None)
