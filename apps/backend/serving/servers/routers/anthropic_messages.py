"""Anthropic Messages API northbound router.

Serves both /v1/messages and /anthropic/v1/messages via two decorators on the
same handler, streaming and not, and the token count beside them.

Field translation lives in adapter.messages() / adapter.stream_messages();
this router only owns:
  - auth, rate limiting, concurrency
  - model resolution (with Anthropic alias map)
  - field sanitization for OpenAI-backed dispatch
  - error formatting (Anthropic shape)
  - DB logging + metrics
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Protocol

import aiohttp
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from routing.prefill_load import (
    conversation_fingerprint,
    estimate_prefill_tokens,
)
from routing.routers import (
    AllCircuitsOpenError,
    TargetUnavailableError,
    UnsupportedInputModalityError,
    drop_tracebacks,
)
from serving import spend_ledger  # noqa: F401
from serving.accounting import get_accounting_policy
from serving.adapters.anthropic_aliases import resolve_anthropic_alias
from serving.adapters.anthropic_translator import (
    OPENAI_USAGE_SINK_KEY,  # noqa: F401
    has_unreadable_document,
    normalize_inline_system,
)
from serving.adapters.dispatch_watch import DispatchRecord
from serving.adapters.key_pool import KeyPool, KeyPoolEmpty, KeyPoolExhausted
from serving.adapters.upstream_limiter import (
    EngineDeclined,
    UpstreamSaturated,
)
from serving.auto_mode import (
    AutoModelUnavailable,
    anthropic_features,
    apply_to_anthropic_body,
    auto_mode_for,
    hide_served_model,
    session_key,
)
from serving.batch.attempts import (
    note_request_id,
    observe_billing,  # noqa: F401
)
from serving.batch.targets import AdapterRequirement
from serving.config.app_config import config_value, on_change
from serving.config.batch_routes import batch_endpoint_scope  # noqa: F401
from serving.exceptions import (
    UpstreamModelQueued,
    conceal_served_model,
    generic_message_for_status,
    model_queued_cause,
    operator_safe_error,
    safe_detail_text,
    scrub_error_for_user,
    upstreams_only_refused,
)
from serving.experiments.edge import capture_for, note_error_answer
from serving.grant_auth import ledger_attribution
from serving.observability import detached_tasks
from serving.observability.rejection_log import RejectionSource, log_rejection_from
from serving.protocols.anthropic.accumulator import (
    _MAX_CONTENT_BLOCKS,  # noqa: F401
    _PROMPT_COUNTS,  # noqa: F401
    _accumulated_output_text,  # noqa: F401
    _anthropic_prompt_counts,  # noqa: F401
    _append_fragment,  # noqa: F401
    _apply_sse_payload,  # noqa: F401
    _finalize_block,  # noqa: F401
    _finalize_response_acc,  # noqa: F401
    _Fragments,  # noqa: F401
    _hidden_reasoning_floor,  # noqa: F401
    _is_content_delta,  # noqa: F401
    _is_message_end,  # noqa: F401
    _relayed_output,  # noqa: F401
    _resolve_stream_usage,  # noqa: F401
    _with_reported_usage,  # noqa: F401
)
from serving.protocols.anthropic.sse_parser import (
    _SSE_MAX_FRAME_CHARS,  # noqa: F401
    _ends_with_sse_blank_line,  # noqa: F401
    _MessagesSSEParser,  # noqa: F401
    _parse_complete_sse_block,  # noqa: F401
    _split_complete_sse_events,  # noqa: F401
)
from serving.protocols.anthropic.token_count import (
    _ESTIMATE_CHAR_CAP,  # noqa: F401
    COUNT_TOKENS_MAX_CHARS,
    _bounded_text_tokens,  # noqa: F401
    _count_request_tokens as _protocol_count_request_tokens,
    _estimate_request_input_tokens,  # noqa: F401
    _shape_error,
    _text_block_problem,  # noqa: F401
    _unreadable_document_message,
)
from serving.protocols.reasoning import (
    InvalidReasoning,
    ReasoningIntent,
    parse_reasoning,
)
from serving.protocols.request_limits import TooManyValues, messages_limit_problem
from serving.quota import next_utc_midnight
from serving.routing_runtime.checkout import BoundRequestExecution, checkout_model
from serving.routing_runtime.reasoning import ReasoningRefusal
from serving.schemas import message_modalities  # noqa: F401
from serving.servers.auth import (
    verify_api_key,
    verify_api_key_for_balance,
)
from serving.servers.concurrency import (
    enforce_count_tokens_concurrency,
    enforce_user_concurrency,
    estimated_as,
)
from serving.servers.deps import (
    get_completions_logger,
    get_log_store,
    get_model_visibility_resolver,
    get_operational_store,
    get_router,
)
from serving.servers.model_availability import model_not_found_detail
from serving.servers.request_body import decode_json_body, take_json_body
from serving.servers.routers.routing_refusal import unsupported_modality_refusal
from serving.servers.sse import MAX_FRAME_CHARS
from serving.servers.streaming_response import close_body
from serving.servers.surface_http import (
    ClientDisconnectedError,
    await_while_connected,
    client_origin,
    timeout_probe,
)
from serving.surfaces.context import ExecutionContext, admission_from, read_only
from serving.surfaces.messages import preparation as _messages_preparation
from serving.surfaces.messages.dispatch import (
    _CAPABILITY_GATE,  # noqa: F401
    _MESSAGES_RESPONSE_KEY,  # noqa: F401
    _MESSAGES_SINK_UPDATE_KEY,  # noqa: F401
    _MESSAGES_USAGE_SINK_KEY,  # noqa: F401
    _SPILLED,
    MessagesDispatchBinding,  # noqa: F401
    _admission_asks,  # noqa: F401
    _enabled_adapters_for,  # noqa: F401
    _is_pre_io_reservation_refusal,  # noqa: F401
    _log_offload,  # noqa: F401
    _merge_usage_sink,  # noqa: F401
    _MessagesLeafExecutor,  # noqa: F401
    _nimbus_router,  # noqa: F401
    _pick_on,  # noqa: F401
    _RoutedMessagesDispatcher,  # noqa: F401
    _routewise_router,  # noqa: F401
    _Spill,  # noqa: F401
    _SpillCarry,
    _unless_spilled,
    bind_messages_dispatch,
    serve_messages_spill_on_cloud,  # noqa: F401
)
from serving.surfaces.messages.models import (
    PreparedMessagesRequest,  # noqa: F401
    snapshot_locked_body,  # noqa: F401
)
from serving.surfaces.messages.preparation import (
    _FORWARDED_HEADERS,  # noqa: F401
    _REASONING_PARAMS,  # noqa: F401
    _REROUTE_SETTING_KEY,  # noqa: F401
    _TOOL_SAFETY_SIGNATURES,  # noqa: F401
    _extract_forwarded_headers,  # noqa: F401
    _is_reasoning_model,  # noqa: F401
    _is_tool_safety_check,
    _load_small_call_reroute,  # noqa: F401
    _maybe_reroute_small_reasoning_call,  # noqa: F401
    _MessageReasoning,  # noqa: F401
    _modality_problem,  # noqa: F401
    _pick_adapter_for_role,  # noqa: F401
    _pick_dispatch_adapter,  # noqa: F401
    _prompt_tokens,  # noqa: F401
    _reroute_enabled,  # noqa: F401
    _resolve,
    _small_reasoning_call,  # noqa: F401
    may_reroute_small_call,  # noqa: F401
    prefill_inputs,
    prepare_messages_request,
)
from serving.surfaces.messages.routewise_gate import (
    NESTED_TOO_DEEPLY as _NESTED_TOO_DEEPLY,
    RouteWiseGateRefusal,
    apply_reasoning_effort as _apply_reasoning_effort,  # noqa: F401
    copied_containers as _copied_containers,  # noqa: F401
    copy_messages_body as _copy_of,
    effective_structured_formats as _effective_structured_formats,  # noqa: F401
    openai_response_format_from_output_config as _openai_response_format_from_output_config,  # noqa: F401
    ordered_candidates_for_role as _ordered_candidates_for_role,  # noqa: F401
    prepare_openai_body_for_adapter as _prepare_openai_body_for_adapter,  # noqa: F401
    requested_effort as _requested_effort,  # noqa: F401
    sanitize_for_openai_backend as _sanitize_for_openai_backend,  # noqa: F401
    undeclared_mapped_effort as _undeclared_mapped_effort,  # noqa: F401
    validate_and_narrow_for_routewise,  # noqa: F401
)
from serving.surfaces.messages.settlement import (
    _ERROR_TYPE_BY_STATUS,
    MessagesSettlementContext,
    _error_frame,  # noqa: F401
    _finalize_cancelled_message,  # noqa: F401
    _log_failure,  # noqa: F401
    _log_upstream_status_error,
    _map_upstream_status,
    _record_messages_routewise_observation,  # noqa: F401
    _resolve_messages_log_routing,  # noqa: F401
    _schedule_log_store_task,  # noqa: F401
    log_and_observe_unary_failure,  # noqa: F401
)
from serving.surfaces.messages.streaming import (
    SSE_RESPONSE_HEADERS,  # noqa: F401
    MessagesCloudSpillRunner,
    MessagesStreamLedger,  # noqa: F401
    MessagesStreamRequest,
    MessagesStreamRuntimeHooks,  # noqa: F401
    build_dispatch_unavailable_error,
    build_messages_stream,
)
from serving.utils import context as req_ctx
from serving.utils.logging import get_logger
from serving.utils.request_ip import derive_affinity_key
from serving.utils.session_identity import session_identity
from serving.utils.synthetic_probe import probe_marker_in
from serving.utils.tokens import (
    estimate_prompt_tokens_bounded,
    estimate_text_tokens,  # noqa: F401
    run_tokenization,
)

if TYPE_CHECKING:
    from collections.abc import (
        AsyncGenerator,
        AsyncIterator,
        Callable,
    )

    from fastapi.exceptions import RequestValidationError
    from fastapi.responses import StreamingResponse

    from routing.route_scope import CanonicalEndpointIds
    from serving.adapters.reasoning_effort import ResolvedReasoning
    from serving.auto_mode import AutoSelection

logger = get_logger(__name__)
router = APIRouter()

_SMALL_MAXTOK_REROUTE_TARGET = _messages_preparation._SMALL_MAXTOK_REROUTE_TARGET
_SMALL_MAXTOK_THRESHOLD = _messages_preparation._SMALL_MAXTOK_THRESHOLD
_SMALL_MAXTOK_FLOOR = _messages_preparation._SMALL_MAXTOK_FLOOR

# Streaming keepalive. Anthropic clients (e.g. Claude Code) drop a streaming
# request after ~30s of silence, but slow upstream backends can take longer to
# emit a first token. During idle gaps the stream emits an SSE comment heartbeat
# every _KEEPALIVE_INTERVAL seconds to keep the connection alive, giving the
# upstream a bounded number of seconds to produce the next FORWARDED frame before
# we give up. _STREAM_SENTINEL marks end-of-upstream on the internal queue.
#
# Two ceilings, not one, because the two waits are not the same budget. Before
# the first forwarded frame the upstream is prefilling, and prefill is
# legitimately slow -- a full 1M-token prompt measures 138s on the local sglang
# replicas -- so _MAX_FIRST_FRAME_IDLE stays at the historical 300s. After the
# first frame the upstream is decoding, and _MAX_STREAM_IDLE applies instead.
# Both are re-read whenever the configuration changes (_load_stream_limits).
#
# The idle timer only resets on a frame the adapter actually yields, but a
# provider can be actively streaming while producing no forwardable frame for a
# while -- e.g. GLM/Qwen processors buffer a whole XML tool call before emitting
# it, and a large tool call (a big Write) can buffer for a minute-plus. A 60s
# ceiling false-aborts those healthy generations, so the ceiling is generous and
# env-tunable. The client still gets a heartbeat every _KEEPALIVE_INTERVAL, so a
# higher ceiling only delays detection of a genuinely dead upstream.
#
# 240s rather than the 300s it used to be, because 300s is also the deployment
# proxy's byte-anchored read timeout: the two clocks expired together, so this
# surface never got an early warning and the two failures were indistinguishable
# after the fact. The three now fire in order -- the adapter's byte-level
# detector at 180s (STREAM_IDLE_TIMEOUT_SECONDS, and the only one that sees a
# stall on a still-open connection), this frame-level ceiling at 240s, the proxy
# at 300s -- so whichever layer actually lost the upstream is the one that says so.
_KEEPALIVE_INTERVAL = 15
_MAX_STREAM_IDLE = 240
_MAX_FIRST_FRAME_IDLE = 300


def _load_stream_limits() -> None:
    """Read ``STREAM_MAX_IDLE_S`` and ``STREAM_MAX_FIRST_FRAME_IDLE_S``."""
    global _MAX_STREAM_IDLE, _MAX_FIRST_FRAME_IDLE
    try:
        max_stream_idle = int(config_value("STREAM_MAX_IDLE_S", "240") or "")
    except (TypeError, ValueError):
        max_stream_idle = 240
    try:
        max_first_frame_idle = int(config_value("STREAM_MAX_FIRST_FRAME_IDLE_S", "300") or "")
    except (TypeError, ValueError):
        max_first_frame_idle = 300
    _MAX_STREAM_IDLE = max_stream_idle
    # An operator who raised STREAM_MAX_IDLE_S did so to stop a slow model being
    # cut off, and before the split that value covered prefill too. Never give
    # them less head room for the first frame than they asked for overall.
    _MAX_FIRST_FRAME_IDLE = max(max_first_frame_idle, max_stream_idle)


_load_stream_limits()
on_change(_load_stream_limits)
_STREAM_SENTINEL: Any = object()


# --- Anthropic-format error envelope ---------------------------------------


def _anthropic_error(
    status: int,
    message: str,
    *,
    error_type: str | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    # Every error this surface answers with passes here, so an auto request's
    # error never names the model serving it (serving/auto_mode.py).
    message = conceal_served_model(message)
    return JSONResponse(
        status_code=status,
        content={
            "type": "error",
            "error": {
                "type": error_type or _ERROR_TYPE_BY_STATUS.get(status, "api_error"),
                "message": message,
            },
        },
        headers=headers,
    )


def _messages_error(
    status: int,
    message: str,
    *,
    error_type: str | None = None,
    headers: dict[str, str] | None = None,
    queued: UpstreamModelQueued | None = None,
    upstream_status: int | None = None,
    only_refused: bool = False,
) -> MessagesError:
    """:func:`_anthropic_error` as a value, for the execution function.

    Concealed here, where ``_anthropic_error`` conceals, while the request
    scope still says which model an auto request is not to name.
    """
    return MessagesError(
        status=status,
        message=conceal_served_model(message),
        error_type=error_type or _ERROR_TYPE_BY_STATUS.get(status, "api_error"),
        headers=headers,
        queued=queued,
        upstream_status=upstream_status,
        upstreams_only_refused=only_refused,
    )


_ANTHROPIC_PATHS = ("/v1/messages", "/anthropic/")


async def anthropic_aware_http_exception_handler(request: Request, exc: HTTPException):
    """Path-aware HTTP exception handler.

    Emits Anthropic-format errors for requests against the Anthropic surfaces,
    and the default OpenRouter JSON shape for everything else. Pre-shaped
    error bodies (``exc.detail`` is a dict containing ``"error"``) are
    forwarded verbatim on non-Anthropic surfaces -- this preserves structured
    errors such as ``concurrency_limit_exceeded`` regardless of path. Matches
    the behaviour of the global handler installed by
    ``serving.servers.middleware.error.install_error_handlers``.
    """
    path = request.url.path
    is_anthropic = any(path.startswith(p) for p in _ANTHROPIC_PATHS)

    if isinstance(exc.detail, dict) and "error" in exc.detail:
        # This branch returns a caller-built body essentially verbatim, so the
        # redaction it needs cannot happen here: the bodies that come through
        # carry fields no blanket rule may touch -- the quota 429's quota_usd /
        # spent_usd / reset_at (the caller's own numbers, and what a client
        # needs in order to back off correctly) and the concurrency limiter's
        # structured code. The invariant is held at the *builders* instead:
        # every one of them (servers/auth.py, servers/concurrency.py,
        # quota.exceeded_payload, routers/internal_auth.error,
        # routers/identity._error) is now passed developer-authored static text
        # only. identity.py used to pass str(exc) here -- a raw PEM/key
        # misconfiguration string, from an unauthenticated endpoint -- and that
        # is the leak this branch was famous for; it is fixed at the raise site,
        # and tests/unit/serving/servers/middleware/test_error_redaction.py scans the builders
        # so it cannot creep back.
        #
        # On the Anthropic surfaces these dict bodies are NOT Anthropic-shaped,
        # so Claude Code's parser finds no error.type/message and shows an
        # opaque failure. Re-wrap them into the Anthropic envelope, preserving a
        # human-readable message from the inner error.
        if is_anthropic:
            inner = exc.detail["error"]
            message: Any = None
            if isinstance(inner, dict):
                message = inner.get("message") or inner.get("code")
            elif isinstance(inner, str):
                message = inner
            # str(inner) as a last resort would dump a whole dict of internals
            # into the message a client renders; the generic status message is
            # the safe floor. The status code is unchanged either way.
            return _anthropic_error(
                exc.status_code,
                safe_detail_text(message, exc.status_code),
                headers=dict(exc.headers or {}) or None,
            )
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.detail,
            headers=dict(exc.headers or {}),
        )

    from serving.servers.middleware.error import log_http_error
    from serving.utils.errors import categorize_exception

    err_type = categorize_exception(exc)
    # Under the neutral ``serving.servers.errors`` logger: this handler answers
    # every path, not only this router's. The detail is logged whatever the
    # response below carries.
    log_http_error(request, exc, err_type)
    drop_tracebacks([exc])

    # ``safe_detail_text`` rather than ``str(exc.detail)`` on both arms below.
    # A string detail is developer-authored contract text and is kept verbatim
    # -- "Missing required field: model", "Model 'x' not found", the auth
    # messages from deps.py -- because those are the messages a client is
    # supposed to act on. A non-string detail is an object someone put in the
    # message slot, and stringifying it is how internals reach a client.
    if is_anthropic:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "type": "error",
                "error": {
                    "type": _ERROR_TYPE_BY_STATUS.get(exc.status_code, "api_error"),
                    "message": safe_detail_text(exc.detail, exc.status_code),
                },
            },
            headers=dict(exc.headers or {}),
        )
    # Non-Anthropic paths: produce the same OpenRouter shape as install_error_handlers.
    from serving.servers.middleware.error import _build_error_response

    content = _build_error_response(
        safe_detail_text(exc.detail, exc.status_code), code=exc.status_code, typ=err_type
    )
    return JSONResponse(
        status_code=exc.status_code, content=content, headers=dict(exc.headers or {})
    )


#: How many ``loc`` paths a 422 body will name. A caller controls how many
#: validation errors one request produces -- a 500-element array of malformed
#: objects yields 500 entries -- so the field list is capped to keep the
#: response bounded. The log line below carries more of them.
_MAX_REPORTED_VALIDATION_FIELDS = 10

#: How many validation errors the log line renders. It keeps 2,000 characters,
#: which a few dozen fill, and a body can fail once per element it holds:
#: rendering every one cost as much as the body held, to be cut to that.
_MAX_LOGGED_VALIDATION_ERRORS = 64

#: Most characters of one ``loc`` segment, or of an error's type or message,
#: that the log line or the 422 renders, and most segments of a ``loc``. A
#: ``dict[str, ...]`` field's key is a segment, and the caller's, of any length.
_MAX_VALIDATION_TEXT_CHARS = 256
_MAX_VALIDATION_LOC_PARTS = 32


def _short(value: Any) -> Any:
    """*value*, cut to :data:`_MAX_VALIDATION_TEXT_CHARS` if it is longer text."""
    if isinstance(value, str) and len(value) > _MAX_VALIDATION_TEXT_CHARS:
        return value[:_MAX_VALIDATION_TEXT_CHARS] + "…"
    return value


def _bounded_loc(loc: Any) -> Any:
    """*loc* itself, or its first segments each cut short when it is longer than that."""
    if not isinstance(loc, tuple | list):
        return _short(loc)
    if len(loc) <= _MAX_VALIDATION_LOC_PARTS and not any(
        isinstance(part, str) and len(part) > _MAX_VALIDATION_TEXT_CHARS for part in loc
    ):
        return loc
    return tuple(_short(part) for part in loc[:_MAX_VALIDATION_LOC_PARTS])


def _logged_validation_error(error: Any) -> Any:
    """The type, ``loc`` and message of one validation error, each bounded, for the log line."""
    if not isinstance(error, dict):
        return "<error>"
    logged = {key: _short(error[key]) for key in ("type", "loc", "msg") if key in error}
    if "loc" in logged:
        logged["loc"] = _bounded_loc(error["loc"])
    return logged


def _validation_field_paths(errors: list[Any] | None) -> list[str]:
    r"""Return the ``loc`` paths of a validation error, and nothing else.

    Only ``loc`` is read. ``input`` (the caller's submitted value) and ``ctx``
    (which can embed that value in a custom validator's message) are never
    touched, so there is no path by which a submitted secret reaches the string
    this returns.

    ``loc`` segments are our own model field names plus list indices. The one
    caller-derived segment that can appear is a mapping *key* on a
    ``dict[str, ...]`` field -- a key name, never a value -- which is why
    publishing ``loc`` does not reopen the echo that publishing ``input`` was.

    A character UTF-8 cannot encode, a lone surrogate from a JSON ``\ud800``
    escape in such a key, comes back as that escape: sent as it came, it would
    make the 422 impossible to render, and the caller would get a 500 instead.
    Pydantic already replaces one in the paths it builds; a validation error
    raised by hand carries whatever it was given.
    """
    paths: list[str] = []
    # The first errors only: errors that share their paths would be read to
    # the end of a list as long as the body.
    for err in (errors or [])[:_MAX_LOGGED_VALIDATION_ERRORS]:
        if not isinstance(err, dict):
            continue
        loc = _bounded_loc(err.get("loc") or ())
        path = ".".join(str(part) for part in (loc if isinstance(loc, tuple | list) else (loc,)))
        path = path.encode("utf-8", "backslashreplace").decode("utf-8")
        if path and path not in paths:
            paths.append(path)
        if len(paths) >= _MAX_REPORTED_VALIDATION_FIELDS:
            break
    return paths


#: The validation error the request was raised with, when ``exc.errors()`` is
#: what fails. FastAPI keeps it in ``_errors``; naming the attribute keeps this
#: out of text rendering, which is where the submitted values are.
_RAW_ERRORS_ATTR = "_errors"


def _unrenderable_validation_detail(exc: RequestValidationError, failure: str | None) -> str:
    """Describe a validation error whose ``errors()`` could not be rendered.

    The log used to say only "Invalid request" in this case, and before the
    redaction it said ``str(exc)`` — which carried the caller's payload. This
    keeps the diagnostic value without that: the exception type that broke the
    rendering and, when they can still be read, the ``loc`` paths of the
    entries. ``_validation_field_paths`` reads only ``loc``, so no submitted
    value can reach this string.
    """
    if failure is None:
        return "Invalid request"
    detail = f"Invalid request (validation errors unrenderable: {failure})"
    try:
        raw = getattr(exc, _RAW_ERRORS_ATTR, None)
        fields = _validation_field_paths(raw if isinstance(raw, list) else None)
    except Exception:
        # Reading them can fail the same way rendering them did. The exception
        # type is already in the line; that is enough.
        fields = []
    if fields:
        detail += f"; fields: {', '.join(fields)}"
    return detail


async def anthropic_aware_validation_exception_handler(
    request: Request, exc: RequestValidationError
):
    """Replace FastAPI's default 422 body, which echoes the caller back at itself.

    FastAPI installs ``request_validation_exception_handler`` in
    ``FastAPI.__init__`` and nothing overrode it, so a schema mismatch answered
    with ``{"detail": exc.errors()}``. That list carries two different kinds of
    thing, and they get opposite treatment:

      * ``input`` -- the caller's own submitted value, echoed verbatim. On the
        auth and admin routers that is a password, a token, or an API key,
        written into a response body that lands in proxy logs and bug reports.
        **Never published**, on any surface.
      * ``loc`` -- which field failed. That is request-contract information: it
        is the one thing that lets a legitimate client fix its request instead
        of guessing, and a client cannot act on "Invalid request" alone.
        **Published**, on every surface.

    Both halves apply to ``/admin`` as well as to the public routers. The admin
    surface is not exempted: an operator gets the field names for the same
    reason a client does, and an operator's 422 is exactly as likely to be a
    mistyped credential body as anyone else's -- which is precisely the value
    that must not come back out.

    The status is unchanged at 422 -- same as FastAPI's default -- and the
    correlation id still rides on the ``X-Request-ID`` response header, so a
    client that reports "I got a 422, here is the id" is still supportable. The
    validation type, field path and message reach the log, without submitted
    ``input`` or validator ``ctx`` on any route. Credentials may occur in a
    valid field of an otherwise invalid body, including a missing-field error.

    Registered on the Anthropic-aware pair in ``create_app`` alongside the
    HTTPException handler, so the Anthropic surfaces keep their own envelope
    shape here too; a Claude Code client parses ``error.type``/``error.message``
    and shows an opaque failure for anything else. The field list therefore
    rides in ``message`` rather than in a sibling key: ``ErrorDetail`` drops
    unknown fields and the Anthropic envelope has nowhere to put one.
    """
    errors: list[Any] | None
    errors_failure: str | None = None
    try:
        errors = exc.errors()
    except Exception as render_exc:
        # .errors() can itself raise on exotic payloads (a ctx value pydantic
        # cannot render). Answering the request matters more than the log line,
        # and a body with no field list is still a correct 422. The log must not
        # become empty, though: record the exception *type* and the field paths
        # the exception itself carries, never its text, because the text (and
        # the payload it was rendered from) can hold submitted values.
        errors = None
        errors_failure = type(render_exc).__name__
    # Missing-field errors contain the entire body in ``input``. Do not rely
    # on route names to identify credentials: mounts and future endpoints
    # must receive the same protection. ``ctx`` can carry submitted values too.
    detail = (
        str([_logged_validation_error(error) for error in errors[:_MAX_LOGGED_VALIDATION_ERRORS]])
        if errors is not None
        else _unrenderable_validation_detail(exc, errors_failure)
    )
    logger.warning(
        "request_validation_error",
        extra={
            "error_type": "validation",
            "status_code": 422,
            "path": request.url.path,
            "method": request.method,
            "detail": detail[:2000],
        },
    )

    message = generic_message_for_status(422)
    fields = _validation_field_paths(errors)
    if fields:
        message = f"{message}: {', '.join(fields)}"
    if any(request.url.path.startswith(p) for p in _ANTHROPIC_PATHS):
        return _anthropic_error(422, message, error_type="invalid_request_error")

    from serving.servers.middleware.error import _build_error_response

    return JSONResponse(
        status_code=422,
        content=_build_error_response(message, code=422, typ="validation_error"),
    )


# --- Protocol execution, shared with the batch worker (issue #1690) ----------

#: The body of a request that was not valid JSON. ``execute_messages`` answers
#: it with a 400, after the steps that precede body validation (the request id,
#: the caller's upstream-key affinity), as the route always has.
MALFORMED_BODY: Any = object()


@dataclass(frozen=True, slots=True, kw_only=True)
class MessagesConstraints:
    """What a caller's own arrangement narrows a Messages request to.

    ``adapter_requirement``, ``pin_model`` and ``batch_routes_only`` only ever
    narrow: a batch item may go only to an adapter that serves it as written, on
    a route batch work may use, and is never rerouted to another model.
    ``anthropic_version`` is not a narrowing but a frozen
    protocol option: the ``anthropic-version`` a Messages batch was created
    under, validated and stored then, sent to a native upstream so the item
    keeps that version's semantics. Built by :meth:`online` or
    :meth:`for_batch_item`; nothing here can relax access, billing, logging,
    health or admission.
    """

    adapter_requirement: AdapterRequirement | None
    pin_model: bool
    anthropic_version: str | None
    batch_routes_only: bool = False
    # A Nimbus spill continues the same request with the original caller intent.
    reasoning_intent: ReasoningIntent | None = None

    @classmethod
    def online(cls) -> MessagesConstraints:
        """An online request: no narrowing, the adapter's own version."""
        return cls(adapter_requirement=None, pin_model=False, anthropic_version=None)

    @classmethod
    def for_batch_item(
        cls, body: dict[str, Any], protocol_profile: str | None
    ) -> MessagesConstraints:
        """A batch item: served as written, on its model and its batch routes, under its version."""
        return cls(
            adapter_requirement=AdapterRequirement(body=body),
            pin_model=True,
            anthropic_version=protocol_profile or None,
            batch_routes_only=True,
        )


class MessagesDispatch(Protocol):
    """Where a request is sent in place of its model's routes, and what records its dispatch.

    Given only to an experiment's shadow (``serving.experiments``), which must
    not reach the user's routing state. This surface picks its own adapter,
    claims and reports the endpoint's health, charges its prefill and plans an
    admission process's terms, all against the router's shared state; with a
    dispatch, :func:`execute_messages` takes each from it instead. The shadow
    is never rerouted to a small model and never makes a second pass to the
    cloud when an admission process declines it. Everything else is the
    request's own: its validation, the caller's access to the model it asked
    for, its translation, and the row it builds.
    """

    #: The adapter the request is sent to.
    adapter: Any
    #: The endpoint health records the dispatch is claimed on and reported to,
    #: with ``EndpointHealthRegistry``'s methods.
    health: Any
    #: The prefill accounting the dispatch is charged to, with
    #: ``PrefillLoadTracker``'s methods.
    prefill: Any

    def bind_reasoning(
        self, source: ResolvedReasoning, modalities: frozenset[str] | None
    ) -> tuple[ResolvedReasoning, CanonicalEndpointIds]:
        """Resolve the source's public choice against the leased shadow target."""
        ...

    def admission_terms(
        self,
        prefill_tokens: int,
        *,
        asks: dict[str, Any],
        required_modalities: frozenset[str],
        session_id: str | None,
        request_id: str,
    ) -> dict[str, Any]:
        """What the admission process at the adapter's route is told, as request-context values.

        Asked only when the adapter's route has an admission process; an empty
        result tells it nothing.
        """
        ...


@dataclass(frozen=True, slots=True, kw_only=True)
class MessagesServices:
    """What :func:`execute_messages` serves a request with."""

    router: Any
    log_store: Any
    op_store: Any
    visibility: Any
    completions_logger: Any
    #: The application's services: the auto-mode configuration, and the log
    #: store and runtime settings a rejection row is written under.
    app_services: Any
    #: Where an experiment's shadow is sent (:class:`MessagesDispatch`); None
    #: for every other request, which is dispatched on its model's routes.
    dispatch: MessagesDispatch | None = None


@dataclass(frozen=True, slots=True)
class MessagesResponse:
    """A served request: the Messages response body, as the upstream returned it."""

    body: Any


@dataclass(frozen=True, slots=True, kw_only=True)
class MessagesError:
    """A request answered with an Anthropic error before any byte of a response."""

    status: int
    #: Already scrubbed and concealed for the caller.
    message: str
    error_type: str
    headers: dict[str, str] | None = field(default=None)
    #: The upstream's "model queued" answer behind this error, if it is one:
    #: its model waits for capacity. Never rendered; a batch attempt reads it
    #: to requeue its item, as on the other targets, instead of failing it.
    queued: UpstreamModelQueued | None = field(default=None, repr=False, compare=False)
    #: The provider's own HTTP status behind this error, when a provider
    #: answered: ``status`` is what the caller gets, which remaps a provider's
    #: 401, 402 and 403 for the Anthropic SDK. Never rendered; a batch attempt
    #: classifies the provider's answer by it, as on the other targets.
    upstream_status: int | None = field(default=None, repr=False, compare=False)
    #: Every provider asked refused the request, so none can have charged for it
    #: (``serving.exceptions.upstreams_only_refused``). Never rendered.
    upstreams_only_refused: bool = field(default=False, repr=False, compare=False)

    def body(self) -> dict[str, Any]:
        """The Anthropic error envelope."""
        return {"type": "error", "error": {"type": self.error_type, "message": self.message}}


class MessagesStream:
    """A request past every check, as SSE frames not yet started.

    ``frames`` is the stream itself, unbuffered; nothing upstream has been
    contacted until it is first iterated. It holds the endpoint's health claim:
    iterating it to the end, or closing it once started, releases the claim in
    its own ``finally``. :meth:`aclose` on a stream never started releases the
    claim here instead, since an unstarted generator runs no ``finally``.
    """

    __slots__ = (
        "__weakref__",
        "_release_unstarted",
        "_started",
        "_stream_lease",
        "admission_error",
        "frames",
        "headers",
        "wait_for_admission",
    )

    def __init__(
        self,
        frames: AsyncGenerator[bytes, None],
        *,
        headers: dict[str, str],
        started: Callable[[], bool],
        release_unstarted: Callable[[], None],
    ) -> None:
        """Hold *frames* and how to release what an unstarted stream holds."""
        self.wait_for_admission = False
        self.admission_error: MessagesError | None = None
        self.frames = frames
        self.headers = headers
        self._started = started
        self._release_unstarted = release_unstarted
        self._stream_lease: Any | None = None

    def bind_stream_lease(self, owner: Any) -> None:
        """Attach the handed-off stream lease owner to this stream."""
        self._stream_lease = owner

    def bind_current_task(self) -> None:
        """Record the task iterating this stream on its handed-off bundle lease."""
        owner = getattr(self, "_stream_lease", None)
        if owner is not None:
            bind = getattr(owner, "bind_current_task", None)
            if callable(bind):
                bind()

    def wrap_upstream(self, upstream: Any) -> Any:
        """Wrap *upstream* with the handed-off bundle lease when active."""
        owner = getattr(self, "_stream_lease", None)
        if owner is not None:
            wrap = getattr(owner, "wrap_stream", None)
            if callable(wrap):
                return wrap(upstream)
        return upstream

    def shutdown_force_close_event(self) -> asyncio.Event | None:
        """Return the handed-off lease's Stage-3 shutdown force-close event, if active."""
        owner = getattr(self, "_stream_lease", None)
        if owner is not None:
            fn = getattr(owner, "shutdown_force_close_event", None)
            if callable(fn):
                ev = fn()
                return ev if isinstance(ev, asyncio.Event) else None
        return None

    def enter_reader_close(self) -> None:
        """Notify the handed-off stream lease that cancelled reader teardown is active."""
        owner = getattr(self, "_stream_lease", None)
        if owner is not None:
            fn = getattr(owner, "enter_reader_close", None)
            if callable(fn):
                fn()

    def exit_reader_close(self) -> None:
        """Notify the handed-off stream lease that cancelled reader teardown finished."""
        owner = getattr(self, "_stream_lease", None)
        if owner is not None:
            fn = getattr(owner, "exit_reader_close", None)
            if callable(fn):
                fn()

    def release_stream_lease(self) -> None:
        """Idempotently release the handed-off stream lease owner."""
        owner = getattr(self, "_stream_lease", None)
        self._stream_lease = None
        if owner is not None:
            owner.release()

    def fork_spill_execution(self) -> BoundRequestExecution:
        """Fork a same-bundle child execution for Nimbus cloud spillover before release."""
        if self._stream_lease is None:
            raise RuntimeError("Cannot fork spillover execution without an active stream lease")
        return self._stream_lease.fork_child_execution()

    def release_if_unstarted(self) -> None:
        """Release the claim of a stream that never started; leave a started one alone.

        A started stream returns its claim in its own ``finally``. Safe to call
        more than once: the release is the health registry's ``end_dispatch``,
        which is idempotent for a claim.
        """
        if not self._started():
            try:
                self._release_unstarted()
            finally:
                self.release_stream_lease()

    async def aclose(self) -> None:
        """Close the stream, releasing the claim whether or not it ever started."""
        try:
            self.release_if_unstarted()
            await self.frames.aclose()
        finally:
            if not self._started():
                self.release_stream_lease()


MessagesOutcome = MessagesResponse | MessagesError | MessagesStream


class _MessagesJSONResponse(JSONResponse):
    r"""A JSON response that can carry a lone surrogate.

    A model's tool arguments, parsed here into ``input``, may hold a lone
    ``\ud83d`` escape, which UTF-8 cannot encode. Such a body keeps its escapes.
    """

    def render(self, content: Any) -> bytes:
        try:
            return super().render(content)
        except UnicodeEncodeError:
            return json.dumps(content, allow_nan=False, separators=(",", ":")).encode("ascii")


def render_messages_http(
    outcome: MessagesOutcome, *, first_frame: bytes | None = None
) -> JSONResponse | StreamingResponse:
    """The HTTP response the Messages routes answer *outcome* with."""
    if isinstance(outcome, MessagesStream):
        # Looked up on use, as the handler always did, not bound at import.
        from serving.servers import streaming_response

        async def with_first_frame():
            try:
                yield first_frame
                async for frame in outcome.frames:
                    yield frame
            finally:
                await close_body(outcome.frames)

        return streaming_response.ClosingStreamingResponse(
            outcome.frames if first_frame is None else with_first_frame(),
            media_type="text/event-stream",
            headers=outcome.headers,
        )
    if isinstance(outcome, MessagesError):
        return _MessagesJSONResponse(
            status_code=outcome.status, content=outcome.body(), headers=outcome.headers
        )
    return _MessagesJSONResponse(content=outcome.body)


def _rejection_source(ctx: ExecutionContext, services: MessagesServices) -> RejectionSource:
    """Where a rejection row of this request is written, as the request said."""
    app_services = services.app_services
    return RejectionSource(
        route_path=ctx.origin.route_path,
        client_ip=lambda: ctx.origin.ip.client_ip,
        probe_marker=probe_marker_in(ctx.origin.headers),
        log_store=getattr(app_services, "log_store", None) if app_services else None,
        runtime_settings=getattr(app_services, "runtime_settings", None) if app_services else None,
    )


def _log_rejection(ctx: ExecutionContext, services: MessagesServices, **fields: Any) -> None:
    """Write the rejection row of a request refused with a 4xx or 503, once it is answered.

    An experiment's shadow writes none: it logs no row of the user's
    (``serving.experiments.isolation``).
    """
    if ctx.shadow is not None:
        return
    detached_tasks.rejection_log(
        log_rejection_from(source=_rejection_source(ctx, services), **fields)
    )


async def _unstarted_stream_release() -> AsyncIterator[list[MessagesStream]]:
    """Hold the route's stream; once the response is over, free it if it never ran.

    Declared with ``scope="request"``, so this ends after the response has been
    sent -- or abandoned. A client already gone when the response starts can
    leave Starlette never iterating the body (an ASGI server reporting spec
    2.4+ fails the first send), and an async generator that never started runs
    no ``finally``: the health claim taken in preflight -- a half-open probe,
    when the endpoint is recovering -- would stay held until its deadline,
    every request behind it refused. A stream that did start keeps releasing
    its own claim, unchanged.
    """
    held: list[MessagesStream] = []
    try:
        yield held
    finally:
        for stream in held:
            stream.release_if_unstarted()
            if stream.wait_for_admission:
                # A primed stream can lose its client before the first ASGI send.
                await close_body(stream.frames, quiet=True)


# --- Route handler ---------------------------------------------------------


@router.post("/v1/messages", response_model=None)
@router.post("/anthropic/v1/messages", response_model=None)
@estimated_as("messages")
async def anthropic_messages(
    request: Request,
    user_ctx: dict = Depends(verify_api_key),
    router_exec=Depends(get_router),
    log_store=Depends(get_log_store),
    op_store=Depends(get_operational_store),
    model_visibility_resolver=Depends(get_model_visibility_resolver),
    completions_logger=Depends(get_completions_logger),
    _conc=Depends(enforce_user_concurrency),
    _streams: list[MessagesStream] = Depends(_unstarted_stream_release, scope="request"),
    _experiment: None = Depends(capture_for("messages"), scope="request"),
):
    """Handle Anthropic Messages API requests, served by :func:`execute_messages`.

    An experiment may take its copy of the request once it is authenticated and
    admitted (``serving.experiments.edge``).
    """
    try:
        body: Any = await take_json_body(request)
    except HTTPException:
        raise
    except Exception:
        body = MALFORMED_BODY
    outcome = await execute_messages(
        body,
        ExecutionContext(
            user_ctx=read_only(user_ctx),
            origin=client_origin(request),
            admission=admission_from(_conc),
            batch=None,
            timeout_probe=timeout_probe(request),
        ),
        MessagesServices(
            router=router_exec,
            log_store=log_store,
            op_store=op_store,
            visibility=model_visibility_resolver,
            completions_logger=completions_logger,
            app_services=getattr(request.app.state, "services", None),
        ),
        MessagesConstraints.online(),
    )
    return await serve_messages_http(request, outcome, _streams)


async def serve_messages_http(
    request: Request, outcome: MessagesOutcome, streams: list[MessagesStream]
) -> JSONResponse | StreamingResponse:
    """Commit public and Playground responses after the same admission check."""
    if isinstance(outcome, MessagesStream):
        try:
            streams.append(outcome)
        except BaseException:
            await outcome.aclose()
            raise
        if outcome.wait_for_admission:
            # A strict local request can be declined without a capable fallback.
            # Delay the HTTP status only up to its first frame (including a heartbeat).
            try:
                first = await await_while_connected(request, anext(outcome.frames, None))
            except ClientDisconnectedError:
                return JSONResponse(status_code=499, content=None)
            if outcome.admission_error is None:
                return render_messages_http(outcome, first_frame=first)
            outcome = outcome.admission_error
    if isinstance(outcome, MessagesError):
        # Answered, not raised: an experiment's copy point reads it from here.
        note_error_answer(request, status=outcome.status, error=outcome.message)
    return render_messages_http(outcome)


async def execute_messages(
    body: Any,
    ctx: ExecutionContext,
    services: MessagesServices,
    constraints: MessagesConstraints,
    *,
    carry: _SpillCarry | None = None,
) -> MessagesOutcome:
    """Serve one Messages request, online or as a batch item.

    *body* is the decoded request body, or :data:`MALFORMED_BODY`. Every check
    that answers with an HTTP status happens before this returns: a
    :class:`MessagesError` means nothing was sent upstream, and a
    :class:`MessagesStream` has not contacted the upstream yet. A non-streaming
    request is served, logged and billed within this call. The request scope
    is the caller's; nothing here opens or closes one. The one exception is a
    batch item whose model waits for a lab machine: the ``HTTPException``
    caused by ``BatchRoutesPaused`` is raised, for the batch worker to give the
    item back.
    """
    if carry is not None and carry.execution is not None:
        async with carry.execution:
            running = _execute_messages_entry(
                body, ctx, services, constraints, carry=carry, carried_execution=carry.execution
            )
            del body
            return await running
    running = _execute_messages_entry(
        body, ctx, services, constraints, carry=carry, carried_execution=None
    )
    del body
    return await running


async def _execute_messages_entry(
    body: Any,
    ctx: ExecutionContext,
    services: MessagesServices,
    constraints: MessagesConstraints,
    *,
    carry: _SpillCarry | None,
    carried_execution: BoundRequestExecution | None,
) -> MessagesOutcome:
    user_ctx = ctx.user_ctx
    router_exec = services.router
    model_visibility_resolver = services.visibility
    # A declined request's second pass is the same request (_SpillCarry), and
    # an experiment's shadow keeps the id it was sampled under.
    if carry is not None:
        request_id = carry.request_id
    elif ctx.shadow is not None:
        request_id = ctx.shadow.request_id
    else:
        # In order of arrival, and unique between processes: a second row under
        # one id is dropped.
        request_id = f"amsg_{int(time.time() * 1_000_000)}_{uuid.uuid4().hex[:16]}"
    start = carry.start if carry is not None else time.time()
    # The log row's id, for a batch attempt running this request.
    note_request_id(request_id)
    if constraints.anthropic_version:
        # The version a batch was created under, for the native adapter to send
        # (``AnthropicAdapter._api_version``); online requests keep its default.
        req_ctx.update({req_ctx.ANTHROPIC_VERSION: constraints.anthropic_version})

    # Per-caller identity for multi-key rotation, published before any dispatch.
    # Pinned to the specific hyi-xxx key in use (not user_id — a user may hold
    # several), to the grant for a sandbox, or to the caller's IP bucket with no
    # credential at all. Without it every caller on this surface shared one
    # process-wide ``_anon`` binding, so nobody kept a stable upstream key and
    # provider-side prompt-cache locality was lost — worst here, where the
    # traffic is prefill-dominated Claude Code sessions.
    ip_info = ctx.origin.ip
    auth_key_hash = user_ctx.get("auth_key_hash")
    affinity_key = derive_affinity_key(
        auth_key_hash,
        ip_info,
        grant_id=user_ctx.get("agent_grant_id"),
    )
    req_ctx.update(
        {
            "auth_key_hash": auth_key_hash or "_anon",
            "affinity_key": affinity_key,
            # Who the request is, for the callers a circuit-open alert names
            # (``endpoint_health._caller_str``), as the chat surface publishes
            # them. Without them a trip on an endpoint this surface serves --
            # most of the Claude Code traffic -- listed no caller at all.
            "user_id": user_ctx.get("user_id") or "anonymous",
            "user_name": user_ctx.get("user_name"),
        }
    )

    if body is MALFORMED_BODY:
        return _messages_error(400, "Invalid JSON in request body")
    if not isinstance(body, dict):
        return _messages_error(400, "Request body must be a JSON object")

    model_id = body.get("model")
    if not model_id:
        return _messages_error(400, "Missing required field: model")
    if "messages" not in body:
        return _messages_error(400, "Missing required field: messages")
    if body.get("max_tokens") is None:
        return _messages_error(400, "Missing required field: max_tokens")
    # Element counts before anything walks the messages (serving/protocols/request_limits.py).
    limit_problem = messages_limit_problem(body)
    if limit_problem is not None:
        return _messages_error(
            413 if isinstance(limit_problem, TooManyValues) else 400, limit_problem
        )
    shape_error = _shape_error(body)
    if shape_error is not None:
        return _messages_error(400, shape_error)

    try:
        intent = constraints.reasoning_intent or parse_reasoning(body, "messages")
    except InvalidReasoning as exc:
        return _messages_error(400, f"invalid_reasoning: {exc}")

    if intent.is_explicit:
        # The fast model for tiny requests need not implement these controls.
        constraints = replace(constraints, pin_model=True)

    # Before dispatch, so this covers the native passthrough as well as the
    # translated path. A native Anthropic upstream is forwarded this body
    # unchanged and rejects an inline `role: "system"` message outright, so
    # normalizing only inside the OpenAI translator would leave the Anthropic
    # routes broken for exactly the clients that send it.
    body = normalize_inline_system(body)

    # A request naming an auto model (``auto``, ``auto-<tier>``) is rewritten
    # here to the model its tier chooses, and from here on is served exactly as
    # a request naming that model: resolved, access-checked and dispatched below,
    # and logged and billed under it with the decision in ``metadata.auto``
    # (serving/auto_mode.py). The caller is not told which model that is: the
    # response names the auto model, and so do error messages. Read before
    # ``consume_session_fields`` takes the session declarations out of the body.
    auto_selection: AutoSelection | None = None
    # What the client sent, for the log, taken before the rewrite below.
    client_request: dict[str, Any] | None = None
    if carried_execution is not None:
        spill_body = (
            _copy_of(carry.rewritten_body)
            if carry is not None and carry.rewritten_body is not None
            else body
        )
        if spill_body is None:
            return _messages_error(400, _NESTED_TOO_DEEPLY)
        spill_model_id = (
            carry.canonical_model
            if carry is not None and carry.canonical_model is not None
            else model_id
        )
        spill_auto = carry.auto_selection if carry is not None else None
        spill_client_request = carry.client_request if carry is not None else None
        if spill_auto is not None:
            hide_served_model(spill_auto)
        running = _execute_messages_bound(
            carried_execution,
            body=spill_body,
            model_id=spill_model_id,
            intent=intent,
            auto_selection=spill_auto,
            client_request=spill_client_request,
            ctx=ctx,
            services=services,
            constraints=constraints,
            carry=carry,
            request_id=request_id,
            start=start,
            ip_info=ip_info,
            affinity_key=affinity_key,
        )
        del body, spill_body, client_request
        return await running

    auto_mode = await auto_mode_for(model_id, services.app_services)
    if auto_mode is not None:
        prompt_messages, prompt_tools = prefill_inputs(body)
        features = anthropic_features(
            body,
            prompt_tokens=estimate_prefill_tokens(prompt_messages, tools=prompt_tools),
            side_call=_is_tool_safety_check(body),
        )
        try:
            auto_selection, execution = await auto_mode.select_with_checkout(
                model_id,
                features,
                intent=intent,
                router_exec=router_exec,
                user_ctx=user_ctx,
                visibility_resolver=model_visibility_resolver,
                session=session_key(
                    user_ctx,
                    session_identity(ctx.origin.headers, body),
                    conversation_fingerprint(prompt_messages),
                ),
                app_services=services.app_services,
            )
            del prompt_messages, prompt_tools, features
        except ReasoningRefusal as exc:
            return _messages_error(exc.status, f"{exc.code}: {exc}")
        except AutoModelUnavailable as exc:
            _log_rejection(  # its row is written after the 4xx is sent
                ctx,
                services,
                status_code=exc.status_code,
                error_code=(
                    "model_not_found"
                    if exc.status_code == 404
                    else "no_provider_available"
                    if exc.status_code == 503
                    else "invalid_request"
                ),
                reason=exc.detail or f"Model '{model_id}' not found",
                user=user_ctx,
                model_id=model_id,
                prompt=body.get("messages") or "",
            )
            if exc.reasoning is not None:
                return _messages_error(exc.status_code, f"{exc.reasoning.code}: {exc.reasoning}")
            if exc.status_code == 404:
                req_ctx.mark_model_not_found()
                return _messages_error(404, model_not_found_detail(model_id, user_ctx=user_ctx))
            return _messages_error(exc.status_code, exc.detail or "")
    else:
        execution = checkout_model(
            model_id,
            router_exec=router_exec,
            app_services=services.app_services,
            alias_normalizer=resolve_anthropic_alias,
        )

    async with execution:
        if auto_selection is not None:
            client_request = _copy_of(body)
            if client_request is None:
                return _messages_error(400, _NESTED_TOO_DEEPLY)
            apply_to_anthropic_body(auto_selection, body, intent)
            hide_served_model(auto_selection)
            model_id = auto_selection.model_id
        running = _execute_messages_bound(
            execution,
            body=body,
            model_id=model_id,
            intent=intent,
            auto_selection=auto_selection,
            client_request=client_request,
            ctx=ctx,
            services=services,
            constraints=constraints,
            carry=carry,
            request_id=request_id,
            start=start,
            ip_info=ip_info,
            affinity_key=affinity_key,
        )
        del body, client_request
        return await running


async def _execute_messages_bound(
    execution: BoundRequestExecution,
    *,
    body: dict[str, Any],
    model_id: str,
    intent: ReasoningIntent,
    auto_selection: AutoSelection | None,
    client_request: dict[str, Any] | None,
    ctx: ExecutionContext,
    services: MessagesServices,
    constraints: MessagesConstraints,
    carry: _SpillCarry | None,
    request_id: str,
    start: float,
    ip_info: Any,
    affinity_key: str,
) -> MessagesOutcome:
    user_ctx = ctx.user_ctx
    log_store = services.log_store
    op_store = services.op_store
    completions_logger = services.completions_logger
    this_module = sys.modules[__name__]

    prepared_outcome = await prepare_messages_request(
        execution,
        body=body,
        model_id=model_id,
        intent=intent,
        auto_selection=auto_selection,
        client_request=client_request,
        ctx=ctx,
        services=services,
        constraints=constraints,
        carry=carry,
        request_id=request_id,
        start=start,
        error_factory=_messages_error,
        log_rejection_fn=_log_rejection,
        copy_body=_copy_of,
        host_module=this_module,
    )
    if not isinstance(prepared_outcome, tuple):
        return prepared_outcome
    prepared, _route, adapter = prepared_outcome
    effective_router_exec = execution.effective_router_exec

    canonical = prepared.canonical
    resolved = prepared.resolved_reasoning
    served_model_id = prepared.served_model_id
    request_payload_for_log = prepared.request_payload_for_log
    messages_for_log = prepared.messages_for_log
    params_for_log = prepared.params_for_log
    declared_session = prepared.declared_session
    forwarded_headers = prepared.forwarded_headers
    asked_model = prepared.asked_model
    is_synthetic_probe = prepared.is_synthetic_probe
    reroute_info = prepared.reroute_info
    all_served_names = prepared.all_served_names

    dispatch_outcome = bind_messages_dispatch(
        execution,
        prepared=prepared,
        body=body,
        route=_route,
        adapter=adapter,
        model_id=model_id,
        user_ctx=user_ctx,
        services=services,
        constraints=constraints,
        carry=carry,
        auto_selection=auto_selection,
        affinity_key=affinity_key,
        prefill_inputs_fn=prefill_inputs,
        copy_body=_copy_of,
        max_frame_chars=MAX_FRAME_CHARS,
    )
    if isinstance(dispatch_outcome, RouteWiseGateRefusal):
        if dispatch_outcome.rejection_error_code is not None and carry is None:
            _log_rejection(
                ctx,
                services,
                status_code=dispatch_outcome.status,
                error_code=dispatch_outcome.rejection_error_code,
                reason=dispatch_outcome.detail,
                user=user_ctx,
                model_id=model_id,
                prompt=body.get("messages") or "",
            )
        return _messages_error(dispatch_outcome.status, dispatch_outcome.detail)

    dispatch_binding = dispatch_outcome
    adapter = dispatch_binding.adapter
    dispatcher = dispatch_binding.dispatcher
    dispatch_body = dispatch_binding.dispatch_body
    dispatch_endpoint_id = dispatch_binding.dispatch_endpoint_id
    dispatch_target = dispatch_binding.dispatch_target
    dispatch_claim = dispatch_binding.dispatch_claim
    owns_endpoint_lifecycle = dispatch_binding.owns_endpoint_lifecycle
    observation_router = dispatch_binding.observation_router
    health_registry = dispatch_binding.health_registry
    prefill_load = dispatch_binding.prefill_load
    admission_spill = dispatch_binding.admission_spill
    admission_terms = dispatch_binding.admission_terms
    nimbus = dispatch_binding.nimbus
    offload_reason = dispatch_binding.offload_reason
    locked_body = dispatch_binding.locked_body
    lowered_effort = dispatch_binding.lowered_effort

    metadata = {
        "user_agent": ctx.origin.user_agent,
        "referer": ctx.origin.referer,
        "ip": ip_info.client_ip,
        "peer_ip": ip_info.peer_ip,
        "ip_source": ip_info.source,
        "x_forwarded_for": ip_info.x_forwarded_for,
        "x_real_ip": ip_info.x_real_ip,
        "authenticated": bool(user_ctx.get("authenticated")),
        "user_id": user_ctx.get("user_id"),
        "surface": "anthropic_messages",
        "alias_input": (
            carry.alias_input
            if carry is not None
            else (model_id if model_id != canonical else None)
        ),
        "reroute": reroute_info,
        "auto": auto_selection.log_metadata() if auto_selection is not None else None,
        # ``LogStore.log_request`` recovers ``api_logs.served_endpoint_id`` from
        # ``metadata["endpoint_id"]``; without it the column falls through to the
        # bare provider label ("sglang"), so every endpoint of a provider — and
        # every alias pointing at one — collapses into a single cohort in the
        # per-endpoint dashboards. The chat surface gets this for free because
        # FixedRouter injects ``_routing.endpoint_id`` into the response and the
        # handler merges that dict into metadata; this surface picks its own
        # adapter via ``eligible_adapters`` and never sees a ``_routing`` blob.
        # Recorded from the same value the health registry keys on, so a breaker
        # event and the api_logs rows that produced it share one identifier. A
        # route declaring no endpoint_id degrades both sides to the provider
        # label together, which is what the log store would have written anyway:
        # this surface supplies neither routewise metadata nor base_url, so no
        # other rung of its fallback chain is reachable.
        "endpoint_id": dispatch_endpoint_id,
    }
    if nimbus is not None and not is_synthetic_probe and ctx.shadow is None:
        # Messages selects the pool itself. A decline re-enters here on the
        # cloud pass, which writes the single request log for both passes.
        metadata["nimbus"] = nimbus.decision_metadata(canonical, local=admission_spill is not None)
    if offload_reason is not None:
        metadata["offload"] = offload_reason
    if lowered_effort is not None:
        metadata["reasoning_effort"] = lowered_effort
    # The session resolved from the client's request, back where the body was
    # still pristine (see above).
    if declared_session is not None:
        metadata["session_id"] = declared_session.session_id
        metadata["session_id_source"] = declared_session.source
    # Agent-sandbox attribution (issue #1041). This surface is the one Claude
    # Code actually uses, so omitting it here would leave the flagship runtime's
    # spend unattributed — and the per-job budget reads this same ledger.
    if user_ctx.get("agent_job_id"):
        metadata["agent_job_id"] = user_ctx["agent_job_id"]
    # The key the usage is attributed to, for its owner's per-key views.
    if user_ctx.get("api_key_id") is not None:
        metadata["api_key_id"] = user_ctx["api_key_id"]
    if user_ctx.get("project_id"):
        metadata["project_id"] = user_ctx["project_id"]
    # Batch attribution (serving/batch/dispatch.py), or that it is a turn of the
    # console Playground; nothing for other traffic.
    metadata.update(ctx.source_log_metadata())
    # The usage window query needs the grant itself and the real start time;
    # ``ledger_attribution`` says why the insert timestamp is not enough.
    metadata.update(ledger_attribution(user_ctx, started_at=start))

    settlement = MessagesSettlementContext(
        request_id=request_id,
        canonical=canonical,
        served_model_id=served_model_id,
        start=start,
        metadata=metadata,
        params_for_log=params_for_log,
        messages_for_log=messages_for_log,
        request_payload_for_log=request_payload_for_log,
        adapter=adapter,
        effective_router_exec=effective_router_exec,
        router_dispatched=dispatcher is not None,
        observation_router=observation_router,
        is_synthetic_probe=is_synthetic_probe,
        is_shadow=ctx.shadow is not None,
        log_store=log_store,
        op_store=op_store,
        user_id=user_ctx.get("user_id"),
        completions_logger=completions_logger,
        host_module=this_module,
    )
    spill_runner = (
        MessagesCloudSpillRunner(
            canonical=canonical,
            model_id=model_id,
            served_model_id=served_model_id,
            request_id=request_id,
            start=start,
            nimbus=nimbus,
            locked_body=locked_body,
            request_payload_for_log=request_payload_for_log,
            messages_for_log=messages_for_log,
            params_for_log=params_for_log,
            metadata=metadata,
            auto_selection=auto_selection,
            reroute_info=reroute_info,
            carry=carry,
            ctx=ctx,
            services=services,
            constraints=constraints,
            intent=intent,
            execute_fn=execute_messages,
            settlement=settlement,
            copy_body=_copy_of,
        )
        if admission_spill is not None
        else None
    )

    is_streaming = bool(body.get("stream"))
    if is_streaming:
        stream_req = MessagesStreamRequest.from_binding(
            dispatch_binding,
            request_id=request_id,
            start=start,
            canonical=canonical,
            asked_model=asked_model,
            forwarded_headers=forwarded_headers,
            auto_selection=auto_selection,
            all_served_names=all_served_names,
            resolved=resolved,
            carry=carry,
            timeout_probe=ctx.timeout_probe,
            settlement=settlement,
            error_factory=_messages_error,
            serve_on_cloud_fn=spill_runner,
            host_module=this_module,
        )
        return build_messages_stream(
            stream_req,
            execution=execution,
            stream_cls=MessagesStream,
        )

    prefill_lease = dispatch_binding.begin_prefill()
    # This request's own sink: the adapter's OpenAI-shaped counts for the log,
    # kept out of the response the client receives.
    request_usage: dict[str, Any] = {}
    # Marked when the request leaves the gateway, for billing a cancellation.
    dispatch = DispatchRecord()

    try:
        ns_ctx_entries: dict[str, Any] = {
            req_ctx.UPSTREAM_DISPATCH_RECORD: dispatch,
            **admission_terms,
        }
        if dispatch_binding.enforces_security_gate:
            dispatch_binding.check_initial_security_gate()
            ns_ctx_entries[req_ctx.UPSTREAM_SEND_VALIDATOR] = (
                dispatch_binding.make_upstream_send_validator()
            )
        with req_ctx.push(**ns_ctx_entries):
            resp = await _unless_spilled(
                dispatch_target.messages(
                    dispatch_body,
                    request_id=request_id,
                    usage_sink=request_usage,
                    extra_headers=forwarded_headers,
                ),
                admission_spill,
            )
        if not (resp is _SPILLED and admission_spill is not None) and owns_endpoint_lifecycle:
            prefill_load.release(prefill_lease, prefill_confirmed=True)
    except HTTPException as exc:
        error_message = scrub_error_for_user(exc, request_id, exc.status_code)
        dispatch_binding.record_dispatch_failure(
            dispatch_endpoint_id,
            reason="messages_exception",
            detail=operator_safe_error(exc),
            exc=exc,
        )
        settlement.log_unary_failure(
            exc,
            request_usage=request_usage,
            status_code=exc.status_code,
            error_message=error_message,
            operator_error=operator_safe_error(exc),
        )
        return _messages_error(exc.status_code, error_message, queued=model_queued_cause(exc))
    except aiohttp.ClientResponseError as exc:
        client_status, err_type = _map_upstream_status(exc.status)
        scrub_exc = exc if client_status == exc.status else None
        error_message = scrub_error_for_user(scrub_exc, request_id, client_status)
        _log_upstream_status_error(request_id, "Adapter messages()", exc)
        dispatch_binding.record_dispatch_failure(
            dispatch_endpoint_id,
            reason="messages_exception",
            detail=operator_safe_error(exc),
            exc=exc,
        )
        settlement.log_unary_failure(
            exc,
            request_usage=request_usage,
            status_code=client_status,
            error_message=error_message,
            operator_error=operator_safe_error(exc),
        )
        return _messages_error(
            client_status,
            error_message,
            error_type=err_type,
            queued=model_queued_cause(exc),
            upstream_status=exc.status,
            only_refused=upstreams_only_refused(exc),
        )
    except KeyPoolExhausted as exc:
        no_key = isinstance(exc, KeyPoolEmpty)
        key_pool_status = 503 if no_key else 429
        error_message = scrub_error_for_user(None, request_id, key_pool_status)
        logger.warning(
            f"[{request_id}] Adapter messages() failed: "
            + ("no API key configured" if no_key else "key pool exhausted")
        )
        dispatch_binding.record_dispatch_failure(
            dispatch_endpoint_id,
            reason="messages_exception",
            detail=operator_safe_error(exc),
            exc=exc,
        )
        settlement.log_unary_failure(
            exc,
            request_usage=request_usage,
            status_code=key_pool_status,
            error_message=error_message,
            operator_error=operator_safe_error(exc),
        )
        retry_after = None if no_key else {"retry-after": str(int(KeyPool.MUTE_SECONDS))}
        return _messages_error(key_pool_status, error_message, headers=retry_after)
    except UpstreamSaturated as exc:
        saturated_status = 503 if isinstance(exc, EngineDeclined) else 429
        error_message = scrub_error_for_user(None, request_id, saturated_status)
        logger.warning(f"[{request_id}] Adapter messages() failed: upstream concurrency saturated")
        dispatch_binding.record_dispatch_failure(
            dispatch_endpoint_id,
            reason="messages_exception",
            detail=operator_safe_error(exc),
            exc=exc,
        )
        settlement.log_unary_failure(
            exc,
            request_usage=request_usage,
            status_code=saturated_status,
            error_message=error_message,
            operator_error=operator_safe_error(exc),
        )
        return _messages_error(saturated_status, error_message, headers={"retry-after": "1"})
    except UnsupportedInputModalityError as exc:
        error_message = unsupported_modality_refusal(
            asked_model, exc.modalities, request_id
        ).message
        logger.warning(f"[{request_id}] Routed messages() refused: {operator_safe_error(exc)}")
        settlement.log_unary_failure(
            exc,
            request_usage=request_usage,
            status_code=400,
            error_message=error_message,
            operator_error=operator_safe_error(exc),
            observe=False,
        )
        return _messages_error(400, error_message, error_type="invalid_request_error")
    except (AllCircuitsOpenError, TargetUnavailableError) as exc:
        refusal = build_dispatch_unavailable_error(
            asked_model,
            request_id,
            resolved=resolved,
            error_factory=_messages_error,
        )
        logger.warning(f"[{request_id}] Routed messages() unavailable: {operator_safe_error(exc)}")
        settlement.log_unary_failure(
            exc,
            request_usage=request_usage,
            status_code=503,
            error_message=refusal.message,
            operator_error=operator_safe_error(exc),
            observe=False,
        )
        return refusal
    except TimeoutError as exc:
        timeout_status = 502 if isinstance(exc, aiohttp.ConnectionTimeoutError) else 504
        error_message = scrub_error_for_user(None, request_id, timeout_status)
        logger.warning(f"[{request_id}] Adapter messages() timed out: {type(exc).__name__}")
        dispatch_binding.record_dispatch_failure(
            dispatch_endpoint_id,
            reason="messages_exception",
            detail=operator_safe_error(exc),
            exc=exc,
        )
        settlement.log_unary_failure(
            exc,
            request_usage=request_usage,
            status_code=timeout_status,
            error_message=error_message,
            operator_error=operator_safe_error(exc),
        )
        return _messages_error(timeout_status, error_message)
    except Exception as exc:
        error_message = scrub_error_for_user(exc, request_id, 502)
        logger.exception(f"[{request_id}] Adapter messages() failed")
        dispatch_binding.record_dispatch_failure(
            dispatch_endpoint_id,
            reason="messages_exception",
            detail=operator_safe_error(exc),
            exc=exc,
        )
        settlement.log_unary_failure(
            exc,
            request_usage=request_usage,
            status_code=502,
            error_message=error_message,
            operator_error=operator_safe_error(exc),
        )
        return _messages_error(502, error_message)
    except asyncio.CancelledError:
        if ctx.batch is None:
            timed_out = False
            if ctx.timeout_probe is not None:
                with contextlib.suppress(Exception):
                    timed_out = bool(ctx.timeout_probe())
            settlement.finalize_cancelled_unary(
                request_usage=request_usage,
                sent=dispatch.sent,
                timed_out=timed_out,
            )
        raise

    finally:
        if owns_endpoint_lifecycle:
            prefill_load.release(prefill_lease)
            health_registry.end_dispatch(dispatch_claim)

    if resp is _SPILLED and admission_spill is not None:
        assert spill_runner is not None
        return await spill_runner(admission_spill, execution)
    if owns_endpoint_lifecycle:
        health_registry.record_success(dispatch_endpoint_id, caller_id=req_ctx.caller())
    if auto_selection is not None and isinstance(resp, dict) and "model" in resp:
        resp["model"] = auto_selection.requested

    settlement.settle_unary_success(resp=resp, request_usage=request_usage)
    return MessagesResponse(resp)


@router.post("/v1/messages/count_tokens", response_model=None)
@router.post("/anthropic/v1/messages/count_tokens", response_model=None)
async def anthropic_count_tokens(
    request: Request,
    user_ctx: dict = Depends(verify_api_key),
    router_exec=Depends(get_router),
    model_visibility_resolver=Depends(get_model_visibility_resolver),
    _slot: None = Depends(enforce_count_tokens_concurrency),
):
    """Handle Anthropic ``POST /v1/messages/count_tokens`` requests.

    Claude Code calls this for context-window accounting and auto-compaction
    thresholds. There is no universal upstream token-counter across the
    OpenAI-compatible backends, so the count is estimated locally from the
    translated request (a useful estimate beats the 404 the client got before,
    which left its context tracking blind). Returns ``{"input_tokens": N}``.

    Counting is not billed, so it is bounded instead: the body by the request
    size limit and its count of JSON values, the caller by a per-user slot of
    its own (:func:`enforce_count_tokens_concurrency`), and the work by running
    the translation and the encode in the tokenizer pool, off the event loop,
    tokenizing at most :data:`COUNT_TOKENS_MAX_CHARS` characters.
    """
    try:
        body = await decode_json_body(request)
    except HTTPException:
        raise
    except Exception:
        return _anthropic_error(400, "Invalid JSON in request body")
    if not isinstance(body, dict):
        return _anthropic_error(400, "Request body must be a JSON object")

    model_id = body.get("model")
    if not model_id:
        return _anthropic_error(400, "Missing required field: model")
    if "messages" not in body:
        return _anthropic_error(400, "Missing required field: messages")
    limit_problem = messages_limit_problem(body)
    if limit_problem is not None:
        return _anthropic_error(
            413 if isinstance(limit_problem, TooManyValues) else 400, limit_problem
        )
    shape_error = _shape_error(body)
    if shape_error is not None:
        return _anthropic_error(400, shape_error)

    # Enforce the same model visibility as /v1/messages: an unknown, admin-only,
    # or per-user-disabled model must 404 here too, so token counting can't be
    # used to probe hidden models or make an unusable model look available.
    # Visibility only: the count is computed locally, so a provider outage must
    # not blind the client's context tracking.
    # An auto model is visible when the caller may use any of its tier's
    # models. Which one would serve does not change the estimate below.
    app_services = getattr(request.app.state, "services", None)
    auto_mode = await auto_mode_for(model_id, app_services)
    try:
        if auto_mode is not None:
            if not await auto_mode.reachable(
                model_id,
                router_exec,
                user_ctx,
                model_visibility_resolver,
                app_services=app_services,
            ):
                req_ctx.mark_model_not_found()
                raise HTTPException(404, model_not_found_detail(model_id, user_ctx=user_ctx))
        else:
            async with checkout_model(
                model_id,
                router_exec=router_exec,
                app_services=app_services,
                alias_normalizer=resolve_anthropic_alias,
            ) as count_execution:
                _canonical, route, _adapter = await _resolve(
                    model_id,
                    count_execution.effective_router_exec,
                    user_ctx,
                    model_visibility_resolver,
                    for_dispatch=False,
                    effective_required_role=count_execution.effective_required_role,
                    execution=count_execution,
                    host_module=sys.modules[__name__],
                )
                # /v1/messages refuses this body on every route of the model, so no
                # count of it would be right. A native route reads the document.
                if has_unreadable_document(body) and all(
                    entry[0].native_format == "openai" for entry in route.adapters
                ):
                    return _anthropic_error(400, _unreadable_document_message(model_id))
    except HTTPException as exc:
        # Visibility check only, and _resolve's messages are static contract
        # text; see the note on the same call in the messages handler.
        return _anthropic_error(exc.status_code, safe_detail_text(exc.detail, exc.status_code))

    try:
        input_tokens = await run_tokenization(_count_request_tokens, body)
    except Exception:
        logger.exception("count_tokens estimation failed")
        return _anthropic_error(500, "Failed to count tokens")

    return JSONResponse(content={"input_tokens": int(input_tokens)})


def _count_request_tokens(body: dict[str, Any]) -> int:
    """Delegate ``count_tokens`` estimation while honouring router-level monkeypatches."""
    return _protocol_count_request_tokens(
        body,
        estimate_bounded=estimate_prompt_tokens_bounded,
        max_chars=COUNT_TOKENS_MAX_CHARS,
    )


def _ledger_value(user_ctx: dict[str, Any], name: str) -> Any:
    """The caller's *name* (``quota_daily_cost``, ``spent_today``) in the ledger.

    A native ledger's gate puts the exact native amount in the context; a USD
    ledger reads the ``*_usd`` value as it always has.
    """
    policy = get_accounting_policy()
    if policy.native and user_ctx.get(name) is not None:
        return policy.number(user_ctx[name])
    return policy.in_ledger(user_ctx.get(f"{name}_usd") or 0.0)


@router.get("/anthropic/user/balance")
async def anthropic_user_balance(
    user_ctx: dict = Depends(verify_api_key_for_balance),
):
    """Return the caller's remaining daily quota as an Anthropic-surface balance check.

    This gateway has no persistent prepaid balance -- quota is a per-user
    daily allowance in the ledger currency that resets at UTC midnight. This endpoint exists for
    Anthropic-compatible clients that, when pointed at a custom
    ``ANTHROPIC_BASE_URL``, probe a conventional ``/user/balance`` path (as
    popularized by DeepSeek's API) for a status display. Deliberately uses
    :func:`verify_api_key_for_balance` rather than :func:`verify_api_key` so
    that checking a near-zero balance never itself fails with a quota-exceeded
    error.
    """
    policy = get_accounting_policy()
    # A native ledger adds its own amounts, exact, beside the USD ones; a USD
    # ledger answers exactly as it always has.
    if not user_ctx.get("authenticated"):
        # Auth disabled -- no per-user quota is tracked or enforced.
        native = (
            {"balance": None, "daily_limit": None, "spent_today": None} if policy.native else {}
        )
        return JSONResponse(
            content={
                "is_available": True,
                "currency": policy.currency,
                **native,
                "balance_usd": None,
                "daily_limit_usd": None,
                "spent_today_usd": None,
                "reset_at": None,
            }
        )

    daily_limit = _ledger_value(user_ctx, "quota_daily_cost")
    spent_today = _ledger_value(user_ctx, "spent_today")
    unrounded = max(policy.zero, daily_limit - spent_today)
    # Round before comparing so is_available can't say True while the balance
    # displays as 0.0 (e.g. a remainder of 0.00001 rounds down to 0.0).
    remaining = round(unrounded, 4)
    native = (
        {
            # Exact decimal strings: a native ledger keeps sub-cent amounts.
            "balance": str(unrounded),
            "daily_limit": str(daily_limit),
            "spent_today": str(spent_today),
        }
        if policy.native
        else {}
    )
    return JSONResponse(
        content={
            # A native ledger shows its balance exactly, so whatever is left of
            # it is available even where the USD alias rounds to zero.
            "is_available": (unrounded if policy.native else remaining) > 0,
            "currency": policy.currency,
            **native,
            "balance_usd": round(policy.usd_value(unrounded), 4) if policy.native else remaining,
            "daily_limit_usd": round(policy.usd_value(daily_limit), 4),
            "spent_today_usd": round(policy.usd_value(spent_today), 4),
            "reset_at": next_utc_midnight().isoformat(),
        }
    )
