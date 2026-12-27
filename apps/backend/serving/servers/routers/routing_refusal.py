"""What a client is told when routing found nothing to send its request to.

Routing refuses a request before anything reaches an upstream for two different
reasons, and a client has to be able to tell them apart:

- :class:`~routing.routers.UnsupportedInputModalityError`: no enabled route of
  the model accepts the media the request carries. The same request fails the
  same way until an administrator changes the model's routes, so it is
  answered ``400`` ``invalid_request_error`` with the code
  :data:`UNSUPPORTED_INPUT_MODALITY`, which clients do not retry.
- ``AllCircuitsOpenError``, ``TargetUnavailableError`` and ``EngineDeclined``:
  the model has routes for the request and none can take it right now (open
  circuits, a held probe, spent capacity, an engine declining it). Answered
  ``503`` with ``Retry-After`` and a message that says so, not the "Internal
  server error" a fault of the gateway gets.

Neither message names an endpoint: they are built from the model the caller
asked for and the media its request carries. The exception's own text, which
names the endpoints, stays in the operator's log.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from routing.routers import (
    AllCircuitsOpenError,
    TargetUnavailableError,
    UnsupportedInputModalityError,
)
from serving.adapters.upstream_limiter import EngineDeclined
from serving.exceptions import conceal_served_model

if TYPE_CHECKING:
    from collections.abc import Iterable

#: The ``code`` of the 400 a request gets when no enabled route takes its media.
UNSUPPORTED_INPUT_MODALITY = "unsupported_input_modality"

#: ``Retry-After`` on the 503 for a request no route can take right now. Nothing
#: was sent upstream, so a retry is cheap; an open circuit lets a test request
#: through ``CIRCUIT_COOLDOWN_SECONDS`` after it opened, and a held probe, spent
#: capacity or a busy engine frees up sooner.
NO_ROUTE_RETRY_AFTER_SECONDS = 5

#: The routing refusals that mean "no route can take this request right now".
NO_ROUTE_NOW = (AllCircuitsOpenError, TargetUnavailableError, EngineDeclined)


def _modality_phrase(modalities: Iterable[str]) -> str:
    """Return ``image``, ``audio and image``, or ``audio, image and video``."""
    names = sorted(modalities) or ["non-text"]
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " and " + names[-1]


def unsupported_modality_message(model: str, modalities: Iterable[str]) -> str:
    """Return the message for a request whose media no enabled route of ``model`` accepts."""
    return f"Model '{model}' has no enabled route that accepts {_modality_phrase(modalities)} input"


def no_route_message(model: str) -> str:
    """Return the message for a request no route of ``model`` can take right now.

    The wording ``/v1/messages`` and batch results already use for the case.
    """
    return f"No provider is currently available for model '{model}'"


@dataclass(frozen=True, slots=True)
class RoutingRefusal:
    """How an OpenAI-shaped surface answers one routing refusal.

    ``message`` is final: concealed for an auto request, and suffixed with the
    request id when one is known. ``code`` is None for an answer in the
    surface's ordinary error envelope.
    """

    status: int
    message: str
    error_type: str
    code: str | None = None
    retry_after: int | None = None

    @property
    def headers(self) -> dict[str, str] | None:
        """The response headers: ``Retry-After`` when the client should come back."""
        if self.retry_after is None:
            return None
        return {"Retry-After": str(self.retry_after)}

    def http_exception(self) -> HTTPException:
        """Return the ``HTTPException`` that answers the refusal."""
        if self.code is None:
            return HTTPException(self.status, detail=self.message, headers=self.headers)
        return HTTPException(
            self.status,
            detail={"error": {"message": self.message, "type": self.error_type, "code": self.code}},
            headers=self.headers,
        )

    def stream_frame(self) -> dict[str, Any]:
        """Return the SSE error frame a stream ends with when it was refused.

        ``code`` stays the HTTP status, as in every error frame: the handler
        that answers a refusal before the commit reads it as one.
        """
        error: dict[str, Any] = {
            "message": self.message,
            "type": self.error_type,
            "code": self.status,
        }
        if self.retry_after is not None:
            error["retry_after"] = self.retry_after
        return {"error": error}


def _with_request_id(message: str, request_id: str | None) -> str:
    """Return ``message`` concealed for an auto request, with the request id appended."""
    message = conceal_served_model(message)
    return f"{message} (request_id: {request_id})" if request_id else message


def unsupported_modality_refusal(
    model: str, modalities: Iterable[str], request_id: str | None
) -> RoutingRefusal:
    """Return the 400 for a request whose media no enabled route of ``model`` accepts."""
    return RoutingRefusal(
        status=400,
        message=_with_request_id(unsupported_modality_message(model, modalities), request_id),
        error_type="invalid_request_error",
        code=UNSUPPORTED_INPUT_MODALITY,
    )


def no_route_refusal(
    model: str, request_id: str | None, *, reasoning: bool = False
) -> RoutingRefusal:
    """Return the 503 for a request no route of ``model`` can take right now."""
    return RoutingRefusal(
        status=503,
        message=_with_request_id(no_route_message(model), request_id),
        error_type="server_error",
        retry_after=NO_ROUTE_RETRY_AFTER_SECONDS,
        code="reasoning_unavailable" if reasoning else None,
    )


def routing_refusal(
    exc: BaseException, *, model: str, request_id: str | None, reasoning: bool = False
) -> RoutingRefusal | None:
    """Return how a request for ``model`` that routing refused with ``exc`` is answered.

    None when ``exc`` is no routing refusal. ``model`` is the model the caller
    asked for.
    """
    if isinstance(exc, UnsupportedInputModalityError):
        return unsupported_modality_refusal(model, exc.modalities, request_id)
    if isinstance(exc, NO_ROUTE_NOW):
        return no_route_refusal(model, request_id, reasoning=reasoning)
    return None
