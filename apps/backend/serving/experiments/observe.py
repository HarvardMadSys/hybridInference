"""How each arm of a sample ended, read from the row it logged.

Both arms are read from the ``api_logs`` row the same executor code builds:
the user's from the row its request logged (``CompletionsLogger.schedule_log``),
the shadow's from the row its replay would have logged, which the shadow's
logger keeps instead of writing (:mod:`serving.experiments.shadow`). So
latency, first-token time, tokens, cost, finish reason, endpoint and error are
measured alike for both arms, and as ``api_logs`` measures them. Each arm's
latency runs from its own start; the shadow's start is recorded apart, as
``started_after_ms``.

The answer is what the reply said and did (:func:`answer_of`): its content,
then each tool call it made, on a line of its own as ``[tool_call]
name(arguments)``; a reply with neither is read by its reasoning. A Messages
row's response, an Anthropic message, is read the same way from its blocks, in
their order, and its finish reason is its ``stop_reason``. A streamed row's
response is the reply its stream assembled, so one reader serves both stream
modes. The would-be cost is what the price the
arm ran at charges for its usage, as ``log_request`` computes a row's cost.

How a shadow ended (:func:`shadow_outcome`) is read from its row and from the
exception that ended it, if one did (:func:`classify_failure`): the one it
raised, or the one its target raised when the replay turned it into an error
row, as a stream does. Its own timeout and a cancellation override both.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

import aiohttp
from starlette.exceptions import HTTPException

from routing.endpoint_health import http_status_of
from routing.engine_wait import EngineWaitExpired
from routing.nimbus import NimbusRoutingError
from routing.routers import (
    AllCircuitsOpenError,
    TargetUnavailableError,
    UnsupportedInputModalityError,
)
from serving.accounting import get_accounting_policy
from serving.adapters.key_pool import KeyPoolEmpty, KeyPoolExhausted, KeyPoolRoleRestricted
from serving.adapters.remote_media import RemoteMediaRefused
from serving.adapters.upstream_limiter import (
    EngineDeclined,
    UpstreamQueueWaitExpired,
    UpstreamSaturated,
)
from serving.exceptions import UpstreamModelQueued, UpstreamRequestTimedOut, UpstreamStreamIdleError
from serving.experiments.prompts import PromptNotEditable
from serving.routing_runtime.reasoning import ReasoningRefusal
from serving.storage.experiment_store import ERROR_MAX_CHARS, ArmOutcome, ShadowOutcome
from serving.storage.utils import calculate_cost
from serving.utils.errors import format_exception_for_db
from serving.utils.token_utils import normalize_usage

if TYPE_CHECKING:
    from collections.abc import Mapping

#: A shadow that ended with its answer.
STATUS_OK = "ok"
#: A shadow the target failed: an error status, a refused or broken connection.
STATUS_ERROR = "error"
#: A shadow the target did not finish in time.
STATUS_TIMEOUT = "timeout"
#: A shadow that found no capacity free at once: a full upstream, no usable
#: key, an engine's admission declining it. Nothing reached the target.
STATUS_NO_CAPACITY = "no_capacity"
#: A shadow the gateway could not send, for a reason of the request's own.
STATUS_NOT_SENT = "not_sent"
#: A shadow the gateway stopped: the experiment stopped, experiments were
#: switched off, the process is draining or shutting down.
STATUS_CANCELLED = "cancelled"

#: The error class of a shadow that ended without an exception or a row.
NO_ROW = "no_row"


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


#: What starts the line of each tool call in an answer.
TOOL_CALL_MARKER = "[tool_call]"
#: The arguments of a tool call that cannot be written again: nested too deep.
UNWRITABLE_ARGUMENTS = "…"


def _is_anthropic_message(response: Any) -> bool:
    """Whether a logged reply is an Anthropic message, as a Messages row's is."""
    return (
        isinstance(response, dict)
        and response.get("type") == "message"
        and isinstance(response.get("content"), list)
    )


def _finish_reason(response: Any) -> str | None:
    if not isinstance(response, dict):
        return None
    if _is_anthropic_message(response):
        reason = response.get("stop_reason")
        return reason if isinstance(reason, str) else None
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    reason = choices[0].get("finish_reason")
    return reason if isinstance(reason, str) else None


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


@dataclass(frozen=True, slots=True)
class Answer:
    """An arm's answer as compared: its text and its length."""

    text: str | None
    chars: int | None


NO_ANSWER = Answer(text=None, chars=None)


def _arguments_text(arguments: Any) -> str:
    """A tool call's arguments as its answer writes them.

    JSON is written again with one spacing, so two calls with the same
    arguments read alike however the engine spaced them, and a chat reply's
    JSON string reads as a Messages block's object does. Arguments that are not
    JSON are kept as sent; a call without any has ``{}``, as the Messages
    translation gives it.
    """
    raw = arguments if isinstance(arguments, str) else None
    if raw is not None:
        if not raw.strip():
            return "{}"
        try:
            arguments = json.loads(raw)
        except (ValueError, RecursionError):
            return raw
    elif arguments is None:
        return "{}"
    try:
        return json.dumps(arguments, ensure_ascii=False)
    except (TypeError, ValueError, RecursionError):
        return raw if raw is not None else UNWRITABLE_ARGUMENTS


def _tool_call_line(name: Any, arguments: Any) -> str:
    """One tool call of an answer: ``[tool_call] name(arguments)``. Its id is left out."""
    called = name if isinstance(name, str) else ""
    return f"{TOOL_CALL_MARKER} {called}({_arguments_text(arguments)})"


def _chat_answer(response: Mapping[str, Any]) -> str | None:
    """A chat reply's answer: its content, then each tool call; else its reasoning."""
    choices = response.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices else None
    message = choice.get("message") if isinstance(choice, dict) else None
    if not isinstance(message, dict):
        return None
    parts: list[str] = []
    content = message.get("content")
    if isinstance(content, str) and content:
        parts.append(content)
    calls = message.get("tool_calls")
    for call in calls if isinstance(calls, list) else ():
        if isinstance(call, dict):
            function = call.get("function")
            function = function if isinstance(function, dict) else {}
            parts.append(_tool_call_line(function.get("name"), function.get("arguments")))
    if parts:
        return "\n".join(parts)
    reasoning = message.get("reasoning_content")
    return reasoning if isinstance(reasoning, str) and reasoning else None


def _blocks_answer(blocks: list[Any]) -> str | None:
    """An Anthropic message's answer, read from its blocks as a chat reply is read.

    Its text, with each tool call on a line of its own where its block stands;
    else its thinking.
    """
    parts: list[str] = []
    text: list[str] = []
    thinking: list[str] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str):
            text.append(block["text"])
        elif kind == "thinking" and isinstance(block.get("thinking"), str):
            thinking.append(block["thinking"])
        elif kind == "tool_use":
            if joined := "".join(text):
                parts.append(joined)
            text.clear()
            parts.append(_tool_call_line(block.get("name"), block.get("input")))
    if joined := "".join(text):
        parts.append(joined)
    if parts:
        return "\n".join(parts)
    return "".join(thinking) or None


def answer_of(response: Any) -> Answer:
    """The answer of a logged reply: what it said and each tool call it made.

    A reply whose ``content`` is a list of blocks, and that has no
    ``choices``, is read as an Anthropic message; any other as a chat reply.
    """
    if not isinstance(response, dict):
        return NO_ANSWER
    content = response.get("content")
    if "choices" not in response and isinstance(content, list):
        text = _blocks_answer(content)
    else:
        text = _chat_answer(response)
    return Answer(text=text, chars=None if text is None else len(text))


def row_outcome(log_data: Mapping[str, Any]) -> tuple[ArmOutcome, Answer]:
    """An arm, from the payload of the row it logged.

    Args:
        log_data: What ``CompletionsLogger.schedule_log`` was given for the
            row: the user's request's, or the one a shadow's replay built.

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
    endpoint = metadata.get("endpoint_id")
    outcome = ArmOutcome(
        status_code=_int(log_data.get("status_code")),
        endpoint_id=endpoint if isinstance(endpoint, str) else None,
        served_model_id=served if isinstance(served, str) else None,
        latency_ms=_int(log_data.get("latency_ms")),
        ttft_ms=_int(log_data.get("ttft_ms")),
        ttft_from_entry_ms=_int(metadata.get("ttft_from_entry_ms")),
        cost_usd=would_be_cost(usage, pricing if isinstance(pricing, dict) else None),
        finish_reason=_finish_reason(response),
        error=None if error is None else str(error),
        **_tokens(usage),
    )
    return outcome, answer_of(response)


def raised_arm(exc: BaseException, *, latency_ms: int | None = None) -> ArmOutcome:
    """The user's arm of a request that ended raising *exc*, for one that logged no row.

    An ``HTTPException`` carries the status the client was answered with, and
    the exception it was raised from, if any, is the error; anything else was
    answered with a 500.
    """
    if isinstance(exc, HTTPException):
        cause = exc.__cause__
        return ArmOutcome(
            status_code=exc.status_code,
            error=describe_error(cause if cause is not None else exc),
            latency_ms=latency_ms,
        )
    return ArmOutcome(status_code=500, error=describe_error(exc), latency_ms=latency_ms)


def cancelled_arm(*, timed_out: bool, latency_ms: int | None = None) -> ArmOutcome:
    """The user's arm of a batch item abandoned before its response, which logs no row."""
    return ArmOutcome(
        status_code=504 if timed_out else 499,
        error=(
            "Request cancelled: the batch item's deadline passed"
            if timed_out
            else "Request cancelled before the response was ready"
        ),
        latency_ms=latency_ms,
    )


def row_failed(arm: ArmOutcome) -> bool:
    """Whether a row records a failure: an error, or a status other than success."""
    code = arm.status_code
    return arm.error is not None or (code is not None and not 200 <= code < 300)


@dataclass(frozen=True, slots=True)
class Failure:
    """How a shadow that failed ended."""

    status: str
    error_class: str
    status_code: int | None = None


def classify_failure(exc: BaseException) -> Failure:
    """How the exception that ended a shadow is recorded.

    An ``HTTPException`` the replay raised from another exception is read as
    that one, which says more about the target. ``no_capacity``: nothing
    reached the target because it had no room, which backs it off.
    ``not_sent``: the gateway would not send this request, for a reason of the
    request's own (its media, which a remote fetch refused or no enabled route
    accepts, keys reserved above its caller's role, or a prompt with no place
    for a prompt variant's change), which says nothing about the target. :func:`counts_against_target` has the whole
    rule.
    """
    if isinstance(exc, HTTPException):
        cause = exc.__cause__
        if cause is not None and cause is not exc and not isinstance(cause, HTTPException):
            inner = classify_failure(cause)
            if inner.status_code is None and inner.status == STATUS_ERROR:
                inner = replace(inner, status_code=exc.status_code)
            return inner
    code = http_status_of(exc)
    if isinstance(exc, asyncio.CancelledError):
        return Failure(STATUS_CANCELLED, "cancelled")
    if isinstance(exc, UpstreamStreamIdleError):
        return Failure(STATUS_TIMEOUT, "stream_idle")
    if isinstance(exc, UpstreamRequestTimedOut):
        return Failure(STATUS_TIMEOUT, "upstream_timeout", code)
    if isinstance(exc, TimeoutError):
        return Failure(STATUS_TIMEOUT, "timeout")
    if isinstance(exc, ReasoningRefusal):
        return Failure(STATUS_NOT_SENT, exc.code, exc.status)
    if isinstance(exc, RemoteMediaRefused):
        return Failure(STATUS_NOT_SENT, "remote_media_refused", code)
    if isinstance(exc, UnsupportedInputModalityError):
        return Failure(STATUS_NOT_SENT, "unsupported_input_modality")
    if isinstance(exc, PromptNotEditable):
        # The copy point declines such a request; a replay that still finds no
        # place for the change sent nothing.
        return Failure(STATUS_NOT_SENT, "prompt_not_editable")
    if isinstance(exc, KeyPoolRoleRestricted):
        # The pool's keys are reserved above this caller's role, and it serves
        # the roles that own them: no evidence about the target (key_pool.py).
        return Failure(STATUS_NOT_SENT, "key_pool_role_restricted")
    if isinstance(exc, KeyPoolEmpty):
        # The target's route has no key left: it refuses every request until it
        # holds one again, so it is backed off like a target with no room.
        return Failure(STATUS_NO_CAPACITY, "key_pool_empty")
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
#: failed or broke off.
_TARGET_FAULTS = frozenset({"connection", "client_error"})


def counts_against_target(outcome: ShadowOutcome) -> bool | None:
    """Whether a shadow's end backs its target off (True), clears it (False), or neither (None).

    A timeout, no capacity, a 5xx or 429, and a connection that failed or broke
    off (:data:`_TARGET_FAULTS`) back the target off; a success clears it. The
    request's own 4xx, a shadow not sent, a cancelled one, and any other error,
    such as a local one before the shadow was sent, say nothing about the
    target.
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


def describe_error(exc: BaseException) -> str:
    """The exception as ``api_logs.error`` records one: credentials redacted, capped."""
    try:
        return format_exception_for_db(exc, max_len=ERROR_MAX_CHARS)
    except Exception:
        return type(exc).__name__


def shadow_outcome(
    row: Mapping[str, Any] | None,
    *,
    raised: BaseException | None = None,
    target_error: BaseException | None = None,
    override: Failure | None = None,
    started_after_ms: int | None = None,
    served_model: str | None = None,
) -> tuple[ShadowOutcome, Answer]:
    """How a shadow ended, from its row and what ended it.

    Args:
        row: The row its replay would have logged, if it built one.
        raised: What the replay raised, if it raised.
        target_error: What its target last raised, which a replay that turned
            it into an error row (a stream does) no longer carries. Read when
            the row records a failure and the replay raised nothing, or raised
            an ``HTTPException`` of its own with no cause: a stream refused
            before its first byte is re-raised that way, with the target's
            status and none of its exception.
        override: How it ended when the runner ended it: its own timeout, or a
            cancellation. Takes the place of everything else.
        started_after_ms: Milliseconds from the user's request's arrival to the
            shadow's start.
        served_model: The model the shadow was sent to. Its row names the
            model the request asked for, which a variant sending it to
            another model did not serve it; a row naming the model that
            served it (``served_model_id``) is read as it is.

    Returns:
        The outcome, without its answer's digest, and the answer to digest.
    """
    if row is not None:
        arm, answer = row_outcome(row)
        if served_model is not None and not row.get("served_model_id"):
            arm = replace(arm, served_model_id=served_model)
    else:
        arm, answer = ArmOutcome(), NO_ANSWER
    failure = override
    if failure is None and raised is not None:
        if target_error is not None and _bare_http(raised):
            failure = classify_failure(target_error)
        else:
            failure = classify_failure(raised)
    if failure is None and row is not None and row_failed(arm):
        if target_error is not None:
            failure = classify_failure(target_error)
        elif arm.status_code is not None and not 200 <= arm.status_code < 300:
            failure = Failure(STATUS_ERROR, f"http_{arm.status_code}", arm.status_code)
        else:
            failure = Failure(STATUS_ERROR, "error")
    if failure is None and row is None:
        failure = Failure(STATUS_ERROR, NO_ROW)
    error = arm.error
    if error is None and override is None and raised is not None:
        error = describe_error(raised)
    if failure is None:
        status, error_class, status_code = STATUS_OK, None, arm.status_code
    else:
        status, error_class = failure.status, failure.error_class
        status_code = failure.status_code
        if status_code is None and failure.status == STATUS_ERROR:
            status_code = arm.status_code
    outcome = ShadowOutcome(
        **{name: getattr(arm, name) for name in _ARM_FIELDS},
        status=status,
        error_class=error_class,
        started_after_ms=started_after_ms,
    )
    return replace(outcome, status_code=status_code, error=error), answer


def _bare_http(exc: BaseException) -> bool:
    """Whether *exc* is an ``HTTPException`` the replay raised itself, from no other exception."""
    return isinstance(exc, HTTPException) and exc.__cause__ is None


_ARM_FIELDS = tuple(
    name
    for name in ArmOutcome.__dataclass_fields__
    if name not in ("response_text", "response_chars", "response_hash")
)
