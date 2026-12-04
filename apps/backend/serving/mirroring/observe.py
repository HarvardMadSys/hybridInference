"""How each arm of a sample ended, read as the results table records it.

The copy's arm is read from what its call produced: the reply of a call that
did not stream, or each frame of one that did (:class:`StreamObserver`), or
the exception that ended it (:func:`classify_failure`). The user's arm is read
from the row its request logged (:func:`primary_outcome`), so it is measured
exactly as ``api_logs`` measures it.

Both arms read alike: the answer is the text the request-log classifier reads
(``routing.response_text.response_text``: the content, else the reasoning,
else a marker for a tool call), the tokens are the normalized usage, and the
would-be cost is what the price the arm ran at charges for that usage, as
``log_request`` computes a row's cost. Each arm's latency runs from its own
start: the user's from when the gateway began the request, the copy's from
when it was sent.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import aiohttp

from routing.endpoint_health import http_status_of
from routing.engine_wait import EngineWaitExpired
from routing.nimbus import NimbusRoutingError
from routing.response_text import response_text
from routing.routers import AllCircuitsOpenError, TargetUnavailableError
from serving.accounting import get_accounting_policy
from serving.adapters.key_pool import KeyPoolExhausted, KeyPoolRoleRestricted
from serving.adapters.remote_media import RemoteMediaRefused
from serving.adapters.upstream_limiter import (
    EngineDeclined,
    UpstreamQueueWaitExpired,
    UpstreamSaturated,
)
from serving.exceptions import UpstreamModelQueued, UpstreamRequestTimedOut, UpstreamStreamIdleError
from serving.storage.traffic_mirror_store import (
    ANSWER_COMPARED_CHARS,
    ERROR_MAX_CHARS,
    ArmOutcome,
    MirrorOutcome,
)
from serving.storage.utils import calculate_cost
from serving.utils.errors import format_exception_for_db
from serving.utils.token_utils import normalize_usage

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

#: A copy that ended with its answer.
STATUS_OK = "ok"
#: A copy the target failed: an error status, a refused or broken connection.
STATUS_ERROR = "error"
#: A copy the target did not finish in time.
STATUS_TIMEOUT = "timeout"
#: A copy that found no capacity free at once: a full upstream, no usable key,
#: an engine's admission declining it. Nothing reached the target.
STATUS_NO_CAPACITY = "no_capacity"
#: A copy the gateway could not send, for a reason of the request's own.
STATUS_NOT_SENT = "not_sent"
#: A copy the gateway stopped: the test stopped, mirroring was switched off,
#: the process is draining or shutting down.
STATUS_CANCELLED = "cancelled"

#: The marker :func:`response_text` reads a tool call as.
_TOOL_CALL = "[tool_call]"


def usd(amount: Any) -> Any:
    """A computed cost in USD, as ``log_request`` writes a row's ``cost_usd``."""
    if amount is None:
        return None
    return get_accounting_policy().usd_and_native(amount)[0]


def would_be_cost(usage: Mapping[str, Any] | None, pricing: Mapping[str, Any] | None) -> Any:
    """What *usage* costs at *pricing*, in USD; None when either is missing."""
    if not usage or not pricing:
        return None
    try:
        return usd(calculate_cost(dict(usage), dict(pricing)))
    except Exception:
        return None


def _tokens(usage: Mapping[str, Any] | None) -> dict[str, Any]:
    usage = usage or {}
    return {
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "reasoning_tokens": usage.get("reasoning_tokens"),
        "cache_read_tokens": usage.get("cache_read_tokens"),
    }


def _normalized(usage: Any) -> dict[str, Any] | None:
    if not isinstance(usage, dict):
        return None
    try:
        return normalize_usage(usage) or usage
    except Exception:
        return usage


def _finish_reason(response: Any) -> str | None:
    if not isinstance(response, dict):
        return None
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    reason = choices[0].get("finish_reason")
    return reason if isinstance(reason, str) else None


def _ms(seconds: float | None) -> int | None:
    return None if seconds is None else max(0, int(seconds * 1000))


class _Answer:
    """Text arriving in pieces, kept up to a bound, counted in full."""

    __slots__ = ("_kept", "_parts", "chars", "limit")

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self._parts: list[str] = []
        self._kept = 0
        self.chars = 0

    def add(self, piece: Any) -> None:
        if not isinstance(piece, str) or not piece:
            return
        self.chars += len(piece)
        room = self.limit - self._kept
        if room > 0:
            kept = piece[:room]
            self._parts.append(kept)
            self._kept += len(kept)

    @property
    def text(self) -> str:
        return "".join(self._parts)


@dataclass(frozen=True, slots=True)
class Answer:
    """An arm's answer as compared: its text, as far as it is kept, and its length."""

    text: str | None
    chars: int | None


def answer_of(response: Any) -> Answer:
    """The answer of a reply that did not stream, as :func:`response_text` reads it."""
    text = response_text(response)
    return Answer(text=text, chars=None if text is None else len(text))


class StreamObserver:
    """Reads a copy's stream frames as they pass, recording what its row needs.

    :meth:`feed` takes each frame as the adapter or router yields it: an SSE
    ``data:`` line as text or bytes, or a chunk already parsed. It never raises:
    a frame it cannot read is skipped.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        answer_limit: int = ANSWER_COMPARED_CHARS,
    ) -> None:
        self._clock = clock
        self._content = _Answer(answer_limit)
        self._reasoning = _Answer(answer_limit)
        self._tool_call = False
        #: When the first frame with output arrived, on the observer's clock.
        self.first_output_at: float | None = None
        #: The last usage block seen.
        self.usage: dict[str, Any] | None = None
        #: Every ``_routing`` block seen, merged in arrival order.
        self.routing: dict[str, Any] = {}
        self.finish_reason: str | None = None
        #: The message of the first error frame, if one arrived.
        self.error: str | None = None
        #: Whether the ``[DONE]`` sentinel arrived.
        self.done = False
        self.frames = 0

    def feed(self, frame: Any) -> None:
        """Read one frame."""
        self.frames += 1
        try:
            if isinstance(frame, (str, bytes)):
                text = frame.decode("utf-8", "replace") if isinstance(frame, bytes) else frame
                for line in text.splitlines():
                    line = line.strip()
                    if not line.startswith("data:"):
                        continue
                    payload = line[len("data:") :].strip()
                    if payload == "[DONE]":
                        self.done = True
                        continue
                    if payload:
                        self._chunk(json.loads(payload))
            elif isinstance(frame, dict):
                self._chunk(frame)
        except Exception:
            return

    def _chunk(self, chunk: Any) -> None:
        if not isinstance(chunk, dict):
            return
        routing = chunk.get("_routing")
        if isinstance(routing, dict):
            self.routing.update(routing)
        usage = chunk.get("usage")
        if isinstance(usage, dict) and usage:
            self.usage = usage
        error = chunk.get("error")
        if error and self.error is None:
            message = error.get("message") if isinstance(error, dict) else error
            self.error = str(message)
        # The first choice, as the user's stream reads it.
        choices = chunk.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return
        choice = choices[0]
        delta = choice.get("delta")
        if isinstance(delta, dict):
            content = delta.get("content")
            reasoning = next(
                (
                    piece
                    for piece in (
                        delta.get("reasoning_content"),
                        delta.get("reasoning"),
                        delta.get("thinking"),
                    )
                    if isinstance(piece, str) and piece
                ),
                None,
            )
            self._content.add(content)
            self._reasoning.add(reasoning)
            if delta.get("tool_calls"):
                self._tool_call = True
            # What starts the user's time to first token starts the copy's.
            if self.first_output_at is None and (
                bool(content) or bool(delta.get("tool_calls")) or reasoning is not None
            ):
                self.first_output_at = self._clock()
        reason = choice.get("finish_reason")
        if isinstance(reason, str) and reason:
            self.finish_reason = reason

    def answer(self) -> Answer:
        """The answer streamed so far, read as :func:`response_text` reads a reply."""
        if self._content.chars:
            return Answer(text=self._content.text, chars=self._content.chars)
        if self._reasoning.chars:
            return Answer(text=self._reasoning.text, chars=self._reasoning.chars)
        if self._tool_call:
            return Answer(text=_TOOL_CALL, chars=len(_TOOL_CALL))
        return Answer(text=None, chars=None)


@dataclass(frozen=True, slots=True)
class Failure:
    """How a copy that raised ended."""

    status: str
    error_class: str
    status_code: int | None = None


def classify_failure(exc: BaseException) -> Failure:
    """How the exception that ended a copy is recorded.

    ``no_capacity``: nothing reached the target because it had no room, which
    backs it off. ``not_sent``: the gateway would not send this request, for a
    reason of the request's own (its media, or keys reserved above its caller's
    role), which says nothing about the target. :func:`counts_against_target`
    has the whole rule.
    """
    code = http_status_of(exc)
    if isinstance(exc, asyncio.CancelledError):
        return Failure(STATUS_CANCELLED, "cancelled")
    if isinstance(exc, UpstreamStreamIdleError):
        return Failure(STATUS_TIMEOUT, "stream_idle")
    if isinstance(exc, UpstreamRequestTimedOut):
        return Failure(STATUS_TIMEOUT, "upstream_timeout", code)
    if isinstance(exc, TimeoutError):
        return Failure(STATUS_TIMEOUT, "timeout")
    if isinstance(exc, RemoteMediaRefused):
        return Failure(STATUS_NOT_SENT, "remote_media_refused", code)
    if isinstance(exc, KeyPoolRoleRestricted):
        # The pool's keys are reserved above this caller's role, and it serves
        # the roles that own them: no evidence about the target (key_pool.py).
        return Failure(STATUS_NOT_SENT, "key_pool_role_restricted")
    if isinstance(exc, KeyPoolExhausted):
        return Failure(STATUS_NO_CAPACITY, "key_pool_exhausted")
    if isinstance(exc, EngineDeclined):
        return Failure(STATUS_NO_CAPACITY, "engine_declined")
    if isinstance(exc, UpstreamQueueWaitExpired):
        return Failure(STATUS_NO_CAPACITY, "upstream_busy")
    if isinstance(exc, UpstreamSaturated):
        return Failure(STATUS_NO_CAPACITY, "upstream_saturated")
    if isinstance(exc, EngineWaitExpired):
        return Failure(STATUS_NO_CAPACITY, "engine_wait_expired")
    if isinstance(exc, UpstreamModelQueued):
        return Failure(STATUS_NO_CAPACITY, "model_queued", code)
    if isinstance(exc, AllCircuitsOpenError):
        return Failure(STATUS_NO_CAPACITY, "all_circuits_open")
    if isinstance(exc, TargetUnavailableError):
        return Failure(STATUS_NO_CAPACITY, "target_unavailable")
    if isinstance(exc, NimbusRoutingError):
        return Failure(STATUS_NO_CAPACITY, "admission_unavailable")
    if code is not None:
        return Failure(STATUS_ERROR, f"http_{code}", code)
    if isinstance(exc, aiohttp.ClientConnectionError):
        return Failure(STATUS_ERROR, "connection")
    if isinstance(exc, aiohttp.ClientError):
        return Failure(STATUS_ERROR, "client_error")
    return Failure(STATUS_ERROR, type(exc).__name__)


#: Errors without an HTTP status that come from the target: its connection
#: failed or broke off, or its stream reported an error.
_TARGET_FAULTS = frozenset({"connection", "client_error", "stream_error"})


def counts_against_target(outcome: MirrorOutcome) -> bool | None:
    """Whether a copy's end backs its target off (True), clears it (False), or neither (None).

    A timeout, no capacity, a 5xx or 429, and a connection that failed or broke
    off (:data:`_TARGET_FAULTS`) back the target off; a success clears it. The
    request's own 4xx, a copy not sent, a cancelled one, and any other error,
    such as a local one before the copy was sent, say nothing about the target.
    """
    if outcome.status == STATUS_OK:
        return False
    if outcome.status in (STATUS_TIMEOUT, STATUS_NO_CAPACITY):
        return True
    if outcome.status == STATUS_ERROR:
        code = outcome.status_code
        if code is None:
            return True if outcome.error_class in _TARGET_FAULTS else None
        if code == 429 or code >= 500:
            return True
    return None


def mirror_reply_outcome(
    response: Any,
    *,
    sent_at: float,
    ended_at: float,
    endpoint_id: str | None,
    served_model_id: str | None,
    pricing: Mapping[str, Any] | None,
    started_after_ms: int | None,
) -> tuple[MirrorOutcome, Answer]:
    """The copy's arm for a call that did not stream, and its answer.

    Args:
        response: The reply the call returned.
        sent_at: When the copy was sent, on the monotonic clock.
        ended_at: When the reply arrived, on the same clock.
        endpoint_id: The endpoint that served it, if known.
        served_model_id: The model that served it.
        pricing: The price the copy ran at, for its would-be cost.
        started_after_ms: Milliseconds from the fork to the copy's dispatch.

    Returns:
        The outcome, without its answer's digest, and the answer to digest.
    """
    routing = response.get("_routing") if isinstance(response, dict) else None
    if isinstance(routing, dict):
        endpoint_id = routing.get("endpoint_id") or endpoint_id
        if isinstance(routing.get("pricing"), dict):
            pricing = routing["pricing"]
    usage = _normalized(response.get("usage") if isinstance(response, dict) else None)
    outcome = MirrorOutcome(
        status=STATUS_OK,
        status_code=200,
        endpoint_id=endpoint_id,
        served_model_id=served_model_id,
        latency_ms=_ms(ended_at - sent_at),
        cost_usd=would_be_cost(usage, pricing),
        finish_reason=_finish_reason(response),
        started_after_ms=started_after_ms,
        **_tokens(usage),
    )
    return outcome, answer_of(response)


def mirror_stream_outcome(
    observer: StreamObserver,
    *,
    sent_at: float,
    ended_at: float,
    endpoint_id: str | None,
    served_model_id: str | None,
    pricing: Mapping[str, Any] | None,
    started_after_ms: int | None,
    failure: Failure | None = None,
    error: str | None = None,
) -> tuple[MirrorOutcome, Answer]:
    """The copy's arm for a call that streamed, from what its observer read.

    A stream that carried an error frame failed, as one that raised did.

    Args:
        observer: What the stream carried.
        sent_at: When the copy was sent, on the observer's clock.
        ended_at: When the stream ended, on the same clock.
        endpoint_id: The endpoint that served it, when the stream does not say.
        served_model_id: The model that served it.
        pricing: The price the copy ran at, when the stream does not say.
        started_after_ms: Milliseconds from the fork to the copy's dispatch.
        failure: How it ended, when it raised.
        error: The error it raised with, when it did.

    Returns:
        The outcome, without its answer's digest, and the answer to digest.
    """
    routing = observer.routing
    endpoint_id = routing.get("endpoint_id") or endpoint_id
    if isinstance(routing.get("pricing"), dict):
        pricing = routing["pricing"]
    if failure is None and observer.error is not None:
        failure = Failure(STATUS_ERROR, "stream_error")
        error = observer.error
    usage = _normalized(observer.usage)
    ttft = None if observer.first_output_at is None else observer.first_output_at - sent_at
    outcome = MirrorOutcome(
        status=STATUS_OK if failure is None else failure.status,
        status_code=200 if failure is None else failure.status_code,
        error_class=None if failure is None else failure.error_class,
        error=error,
        endpoint_id=endpoint_id,
        served_model_id=served_model_id,
        latency_ms=_ms(ended_at - sent_at),
        ttft_ms=_ms(ttft),
        cost_usd=would_be_cost(usage, pricing),
        finish_reason=observer.finish_reason,
        started_after_ms=started_after_ms,
        **_tokens(usage),
    )
    return outcome, observer.answer()


def mirror_failure_outcome(
    exc: BaseException,
    *,
    sent_at: float | None,
    ended_at: float,
    endpoint_id: str | None,
    served_model_id: str | None,
    started_after_ms: int | None,
) -> MirrorOutcome:
    """The copy's arm for a call that raised before it produced anything to read."""
    failure = classify_failure(exc)
    return MirrorOutcome(
        status=failure.status,
        status_code=failure.status_code,
        error_class=failure.error_class,
        error=describe_error(exc),
        endpoint_id=endpoint_id,
        served_model_id=served_model_id,
        latency_ms=None if sent_at is None else _ms(ended_at - sent_at),
        started_after_ms=started_after_ms,
    )


def describe_error(exc: BaseException) -> str:
    """The exception as ``api_logs.error`` records one: credentials redacted, capped."""
    try:
        return format_exception_for_db(exc, max_len=ERROR_MAX_CHARS)
    except Exception:
        return type(exc).__name__


def primary_outcome(log_data: Mapping[str, Any]) -> tuple[ArmOutcome, Answer]:
    """The user's arm, from the payload its request logged.

    Args:
        log_data: What ``CompletionsLogger.schedule_log`` was given for the
            request's ``api_logs`` row.

    Returns:
        The outcome, without its answer's digest, and the answer to digest.
    """
    metadata = log_data.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    response = log_data.get("response")
    usage = _normalized(log_data.get("usage"))
    pricing = log_data.get("pricing")
    served = log_data.get("served_model_id") or log_data.get("model_id")
    error = log_data.get("error")
    outcome = ArmOutcome(
        status_code=log_data.get("status_code"),
        endpoint_id=metadata.get("endpoint_id"),
        served_model_id=served if isinstance(served, str) else None,
        latency_ms=log_data.get("latency_ms"),
        ttft_ms=log_data.get("ttft_ms"),
        cost_usd=would_be_cost(usage, pricing if isinstance(pricing, dict) else None),
        finish_reason=_finish_reason(response),
        error=None if error is None else str(error),
        **_tokens(usage),
    )
    return outcome, answer_of(response)
