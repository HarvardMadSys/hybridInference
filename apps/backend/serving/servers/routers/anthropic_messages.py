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
import gc
import json
import re
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Protocol

import aiohttp
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from routing.backends import CloudBackend
from routing.backends_leaf import LEAF_EXECUTOR_PARAM
from routing.endpoint_health import failure_may_lose_prefix_cache
from routing.endpoints import endpoint_id_for_adapter, is_lab_route
from routing.nimbus import NimbusRouter
from routing.offload import OFFLOAD_LAST_RESORT
from routing.prefill_load import (
    conversation_fingerprint,
    estimate_prefill_tokens,
    priority_for_prefill,
    prompt_anchor,
)
from routing.protocols import RoutingRequestOptions
from routing.route_scope import CanonicalEndpointIds, adapter_in_endpoint_scope
from routing.routers import (
    AllCircuitsOpenError,
    TargetUnavailableError,
    UnsupportedInputModalityError,
    adapter_supports_modalities,
    drop_tracebacks,
)
from routing.telemetry import http_status_of, is_uncharged_failure
from serving import spend_ledger
from serving.accounting import get_accounting_policy
from serving.adapters import dispatch_watch
from serving.adapters.anthropic import UnconfirmedStreamStart, unbilled_work_refusal
from serving.adapters.anthropic_aliases import resolve_anthropic_alias
from serving.adapters.anthropic_translator import (
    ATTEMPT_START_SINK_KEY,
    INPUT_SEED_SINK_KEY,
    OPENAI_USAGE_SINK_KEY,
    ROUTING_SINK_KEY,
    OpenAIToAnthropicStreamTranslator,
    UntranslatableRequest,
    has_unreadable_document,
    merge_stream_routing_chunk,
    messages_from_chat,
    normalize_inline_system,
    openai_usage_record,
    stream_messages_from_chat,
)
from serving.adapters.claude_format import stream_error
from serving.adapters.dispatch_watch import (
    NO_FLOOR,
    DispatchRecord,
    OutputFloor,
    hidden_reasoning_rate,
)
from serving.adapters.engine_admission import admission_context
from serving.adapters.key_pool import KeyPool, KeyPoolEmpty, KeyPoolExhausted
from serving.adapters.openai_compat import _INCOMPLETE_STREAM_ERROR, UpstreamStreamError
from serving.adapters.reasoning_effort import (
    ReasoningEffortRefused,
    ResolvedReasoning,
    effort_contract,
    translate_effort,
)
from serving.adapters.upstream_limiter import (
    EngineDeclined,
    UpstreamSaturated,
)
from serving.auto_mode import (
    AnthropicStreamModelRenamer,
    AutoModelUnavailable,
    anthropic_features,
    apply_to_anthropic_body,
    auto_mode_for,
    hide_served_model,
    served_model_names,
    session_key,
    strip_foreign_thinking,
)
from serving.batch.admission import MAX_JSON_DEPTH
from serving.batch.attempts import note_request_id, observe_billing
from serving.batch.targets import AdapterRequirement
from serving.config.app_config import config_value, on_change
from serving.config.batch_routes import (
    BatchRoutesPaused,
    batch_endpoint_scope,
    batch_lab_routes,
    batch_route_paused_message,
    batch_route_refusal,
    batch_scope_paused,
)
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
from serving.http import UpstreamPayloadTooLarge
from serving.model_access import model_access_denial, route_canonical_model_id
from serving.model_effort_capabilities import model_effort_domain
from serving.observability import detached_tasks
from serving.observability.rejection_log import RejectionSource, log_rejection_from
from serving.pricing import effective_pricing, require_source_pricing
from serving.protocols.capabilities import ProtocolCapabilityGate
from serving.protocols.reasoning import (
    InvalidReasoning,
    ReasoningIntent,
    parse_reasoning,
)
from serving.protocols.request_limits import TooManyValues, messages_limit_problem
from serving.protocols.text_completions import (
    NOT_A_CHAT_MODEL,
    NotAChatModel,
    chat_refusal,
    completion_model,
)
from serving.quota import next_utc_midnight
from serving.routing_runtime.checkout import BoundRequestExecution, checkout_model
from serving.routing_runtime.reasoning import ReasoningRefusal, policy_for, unavailable
from serving.schemas import message_modalities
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
from serving.servers.routers.routing_info import RoutingInfo, merge_adapter_routing
from serving.servers.routers.routing_refusal import (
    no_route_refusal,
    unsupported_modality_message,
    unsupported_modality_refusal,
)
from serving.servers.routewise_compat import RouteWiseRouter
from serving.servers.sse import MAX_FRAME_CHARS, SSEMessage, SSEParser, WholeEvents
from serving.servers.streaming_response import await_cancelled_reader, close_body
from serving.servers.surface_http import (
    ClientDisconnectedError,
    await_while_connected,
    client_origin,
    timeout_probe,
)
from serving.storage.utils import json_safe
from serving.stream import ReusableTimeout, StreamQueue, StreamText, pump_stream
from serving.surfaces.context import ExecutionContext, admission_from, read_only
from serving.utils import context as req_ctx
from serving.utils.errors import is_caller_error_status
from serving.utils.logging import get_logger
from serving.utils.request_ip import derive_affinity_key
from serving.utils.session_identity import consume_session_fields, session_identity
from serving.utils.synthetic_probe import is_trusted_probe_headers, probe_marker_in
from serving.utils.token_utils import (
    optional_token_count,
    usage_count,
    with_completion_at_least,
)
from serving.utils.tokens import (
    estimate_prompt_tokens_bounded,
    estimate_text_tokens,
    run_tokenization,
    tool_and_reasoning_texts,
)

if TYPE_CHECKING:
    from collections.abc import (
        AsyncGenerator,
        AsyncIterator,
        Awaitable,
        Callable,
        Iterable,
        Mapping,
    )

    from fastapi.exceptions import RequestValidationError
    from fastapi.responses import StreamingResponse

    from serving.auto_mode import AutoSelection

logger = get_logger(__name__)
router = APIRouter()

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

# Upper bound on content blocks in one accumulated Anthropic message. The
# accumulator grows its list to whatever index the upstream names, so without a
# ceiling a single frame carrying index 100000000 -- a buggy provider, or a
# corrupted frame that still parses as JSON -- allocates hundreds of megabytes
# before any surrounding validation can matter. Far above any real message: heavy
# tool use runs to dozens of blocks, not thousands.
_MAX_CONTENT_BLOCKS = 1024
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

_ERROR_TYPE_BY_STATUS = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    413: "request_too_large",
    429: "rate_limit_error",
    500: "api_error",
    502: "api_error",
    503: "overloaded_error",
    529: "overloaded_error",
}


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


def _error_frame(error_type: str, message: str) -> bytes:
    """The SSE ``error`` event a stream that failed after its 200 ends with.

    The message is one already scrubbed for the caller.
    """
    err = {"type": "error", "error": {"type": error_type, "message": message}}
    return f"event: error\ndata: {json.dumps(err)}\n\n".encode()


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


def _map_upstream_status(status: int) -> tuple[int, str]:
    """Map an upstream provider HTTP status to (client_status, anthropic error type).

    Upstream auth/permission/billing failures mean the operator's provider
    account is invalid/revoked/out of credit -- never the client's gateway
    key, which already authenticated. Surfacing them verbatim would make the
    Anthropic SDK raise AuthenticationError / a 402 and Claude Code blame the
    user's (valid) key or payment, so 401/402/403 are remapped to a retryable
    502 api_error. Other statuses pass through with their natural Anthropic error
    type (429 -> rate_limit_error, 503 -> overloaded_error, ...).
    """
    if status in (401, 402, 403):
        return 502, "api_error"
    return status, _ERROR_TYPE_BY_STATUS.get(status, "api_error")


def _log_upstream_status_error(
    request_id: str, what: str, exc: aiohttp.ClientResponseError | UpstreamStreamError
) -> None:
    """Log a dispatch's error status: INFO when the request itself was refused, else ERROR.

    A 400, 413 or 422 is the caller's request being refused, by the upstream (a
    prompt over the context length, say) or by the gateway before sending it (an
    effort level the model lacks), and it is answered with that status, so it
    gets no traceback, as on the chat stream (#2107). Everything else is the
    operator's to see. So is an ``UntranslatableRequest``: a bug in the
    translation raises the same 400, and only the traceback says where.
    Call it from the ``except`` block: the ERROR carries the traceback.
    """
    if is_caller_error_status(exc.status) and not isinstance(exc, UntranslatableRequest):
        logger.info(f"[{request_id}] {what} refused: {type(exc).__name__}, status {exc.status}")
    else:
        logger.exception(f"[{request_id}] {what} failed")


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


def prefill_inputs(body: dict[str, Any]) -> tuple[list[dict[str, Any]], Any]:
    """Return (messages, tools) for prefill accounting on an Anthropic body.

    Anthropic carries the system prompt beside ``messages`` rather than inside
    it, and for a coding agent that block is the largest fixed part of the
    prompt -- omitting it would size every request short and, worse, leave the
    conversation identity blind to the one field that distinguishes two agents.
    It is prepended as a system message so the estimator, fingerprint and anchor
    see the prompt in the order the upstream will.
    """
    system = body.get("system")
    messages = [m for m in (body.get("messages") or []) if isinstance(m, dict)]
    if system:
        messages = [{"role": "system", "content": system}, *messages]
    return messages, body.get("tools")


def _prompt_tokens(body: dict[str, Any], adapter) -> int:
    """Return the estimated prompt tokens ``adapter`` would be sent for an Anthropic body.

    The inputs prefill accounting sizes (``prefill_inputs``), plus the
    structured-output schema in ``output_config.format`` for a native Anthropic
    adapter, which is forwarded the body as it is. An OpenAI-backed one never
    sees the schema: ``_sanitize_for_openai_backend`` drops ``output_config``.
    """
    messages, tools = prefill_inputs(body)
    output_format = None
    output_config = body.get("output_config")
    if adapter.native_format != "openai" and isinstance(output_config, dict):
        output_format = output_config.get("format")
    return estimate_prefill_tokens(messages, tools=tools, response_format=output_format)


# --- Nimbus models -----------------------------------------------------------

#: What :func:`_unless_spilled` returns for a dispatch its admission process declined.
_SPILLED: Any = object()


@dataclass(slots=True)
class _Spill:
    """A nimbus model's request on its way to its admission process, and what a decline does.

    The engine's line is kept by the admission process beside it
    (``routing.nimbus``). Declined (``EngineDeclined``) -- nothing has reached
    the engine, and nothing but keepalives the client -- the request is served
    once more, as the client sent it, on the model's cloud routes as they are
    then (:class:`_SpillCarry`), and logged with ``offload``, the process's own
    reason, as the reason it left its engine. That is this surface's one
    fallback: the cloud failing is the client's answer.
    """

    offload: str


@dataclass(slots=True)
class _SpillCarry:
    """What a request its admission process declined carries into its second pass.

    The second pass is the same request, on the cloud routes only: it keeps the
    first pass's ``request_id`` and ``start``, so its log row counts the time
    the request waited at the process and matches its ``route_offload``
    line. It keeps its Nimbus owner and locked model/rewrite state across
    strategy changes, Auto selections, and small-call reroutes. ``dispatched``
    is set once the second pass claims a cloud route, after
    which it logs its own outcome. A failure before that is logged by the first
    pass, whose stream may already have answered 200.
    """

    request_id: str
    start: float
    offload: str
    nimbus: NimbusRouter | None = None
    execution: BoundRequestExecution | None = None
    dispatched: bool = False
    canonical_model: str | None = None
    rewritten_body: dict[str, Any] | None = None
    auto_selection: AutoSelection | None = None
    client_request: dict[str, Any] | None = None
    reroute_info: dict[str, Any] | None = None
    alias_input: str | None = None


def _nimbus_router(services: MessagesServices, canonical: str) -> NimbusRouter | None:
    """Return the router of ``canonical`` when it is a nimbus one (``router: nimbus``)."""
    from serving.routing_runtime.view import resolve_active_live_routing_table

    active_table = resolve_active_live_routing_table(services.app_services, services.router)
    if active_table is not None:
        bundle = active_table.resolve(canonical)
        if (
            bundle is None
            or bundle.model_type == "embedding"
            or active_table.is_model_retired(bundle.model_id)
        ):
            return None
        return bundle.router if isinstance(bundle.router, NimbusRouter) else None
    registry = getattr(services.app_services, "model_router_registry", None)
    if registry is None:
        return None
    try:
        router = registry.get_router(canonical)
    except Exception:  # pragma: no cover - a model the registry cannot build is not nimbus
        return None
    return router if isinstance(router, NimbusRouter) else None


def _routewise_router(services: MessagesServices, canonical: str) -> RouteWiseRouter | None:
    """Return the router of ``canonical`` when it is a top-level RouteWise router."""
    from serving.routing_runtime.view import resolve_active_live_routing_table

    active_table = resolve_active_live_routing_table(services.app_services, services.router)
    if active_table is not None:
        bundle = active_table.resolve(canonical)
        if (
            bundle is None
            or bundle.model_type == "embedding"
            or active_table.is_model_retired(bundle.model_id)
        ):
            return None
        return bundle.router if isinstance(bundle.router, RouteWiseRouter) else None
    registry = getattr(services.app_services, "model_router_registry", None)
    if registry is None:
        return None
    try:
        router = registry.get_router(canonical)
    except Exception:  # pragma: no cover
        return None
    return router if isinstance(router, RouteWiseRouter) else None


_CAPABILITY_GATE = ProtocolCapabilityGate()

_MESSAGES_RESPONSE_KEY = "_hi_messages_response"
_MESSAGES_USAGE_SINK_KEY = "_hi_messages_usage_sink"
_MESSAGES_SINK_UPDATE_KEY = "_hi_messages_sink_update"


def _enabled_adapters_for(
    router_exec: Any, canonical: str, route: Any, *, batch: bool = False
) -> list[Any]:
    """Return enabled adapters (runtime weight > 0), ignoring circuit state."""
    get_eff = getattr(router_exec, "_get_effective_adapters", None)
    if callable(get_eff):
        return [adapter for adapter, weight in get_eff(canonical, route, batch=batch) if weight > 0]
    return [adapter for adapter, weight in route.adapters if weight > 0]


def _openai_response_format_from_output_config(
    body: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Return translated OpenAI ``response_format`` for a valid ``output_config.format``."""
    output_cfg = body.get("output_config")
    if not isinstance(output_cfg, dict):
        return None
    fmt = output_cfg.get("format")
    if (
        isinstance(fmt, dict)
        and fmt.get("type") == "json_schema"
        and isinstance(fmt.get("schema"), dict)
    ):
        name = fmt.get("name")
        json_schema: dict[str, Any] = {
            "name": name if isinstance(name, str) and name else "response",
            "strict": bool(fmt.get("strict", True)),
            "schema": fmt["schema"],
        }
        return {
            "type": "json_schema",
            "json_schema": json_schema,
        }
    return None


def _effective_structured_formats(
    body: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Return ``(openai_output_fmt, native_output_fmt)`` for structured-output sizing/admission."""
    output_cfg = body.get("output_config")
    if isinstance(output_cfg, dict) and isinstance(output_cfg.get("format"), dict):
        return _openai_response_format_from_output_config(body), output_cfg["format"]
    top_rf = body.get("response_format")
    if isinstance(top_rf, dict):
        return top_rf, None
    return None, None


def _translate_output_config_format(attempt_body: dict[str, Any], adapter: Any) -> None:
    """Translate ``output_config.format`` JSON schema into ``response_format`` when supported."""
    if not getattr(getattr(adapter, "config", None), "supports_structured_output", False):
        return
    translated = _openai_response_format_from_output_config(attempt_body)
    if translated is not None:
        attempt_body["response_format"] = translated


def _prepare_openai_body_for_adapter(
    attempt_body: dict[str, Any],
    adapter: Any,
    *,
    request_id: str,
    resolved: ResolvedReasoning | None,
    intent: ReasoningIntent,
    routes: list[Any],
) -> dict[str, str] | None:
    """Mutate *attempt_body* (already a fresh copy) for an OpenAI-backed adapter."""
    normalized_tool_inputs = _count_non_object_tool_inputs(attempt_body)
    if normalized_tool_inputs:
        logger.warning(
            f"[{request_id}] Normalizing {normalized_tool_inputs} non-object "
            "Anthropic tool_use.input value(s) before OpenAI-backed dispatch"
        )
    lowered_effort: dict[str, str] | None = None
    if resolved is None:
        lowered_effort = _apply_reasoning_effort(attempt_body, adapter, request_id, routes=routes)
    else:
        attempt_body["reasoning_effort"] = resolved.level
        attempt_body["_resolved_reasoning"] = resolved
    _translate_output_config_format(attempt_body, adapter)
    dropped = _sanitize_for_openai_backend(attempt_body)
    if intent.mode == "off" and "reasoning_effort" not in attempt_body:
        attempt_body["thinking"] = {"type": "disabled"}
    if dropped:
        logger.debug(f"[{request_id}] Dropped Anthropic-only fields for OpenAI backend: {dropped}")
    return lowered_effort


def _merge_usage_sink(
    usage_sink: dict[str, Any] | None,
    source: Mapping[str, Any] | None,
    merged_routing: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Merge per-hop usage/routing sink data into the caller's ``usage_sink``."""
    if not source:
        return merged_routing
    for key, value in source.items():
        if key == ROUTING_SINK_KEY and isinstance(value, dict) and value:
            merged_routing, _ = merge_stream_routing_chunk(merged_routing, value)
            if usage_sink is not None:
                usage_sink[ROUTING_SINK_KEY] = dict(merged_routing)
        elif usage_sink is not None:
            usage_sink[key] = value
    return merged_routing


_SSE_EOL_RE = re.compile(rb"\r\n|\n|\r")
_SSE_BLANK_LINE_SUFFIXES = (b"\n\n", b"\r\n\r\n", b"\r\r", b"\r\n\n", b"\n\r\n", b"\n\r")


def _ends_with_sse_blank_line(data: bytes) -> bool:
    """Return whether *data* ends with an SSE blank-line delimiter."""
    return data.endswith(_SSE_BLANK_LINE_SUFFIXES)


def _split_complete_sse_events(chunk: bytes) -> tuple[list[bytes], bytes]:
    r"""Split a ``WholeEvents`` chunk into complete SSE event blocks and any unclosed tail.

    Consumes ``\r\n`` atomically as one 2-byte line ending (never backtracking
    into ``\r`` + ``\n``) so a single CRLF between ``event:`` and ``data:`` is
    never mistaken for a blank line.
    """
    blocks: list[bytes] = []
    block_start = 0
    prev_eol_end = -1
    for match in _SSE_EOL_RE.finditer(chunk):
        start, end = match.span()
        if start == prev_eol_end:
            blocks.append(chunk[block_start:end])
            block_start = end
        prev_eol_end = end
    return blocks, chunk[block_start:]


def _parse_complete_sse_block(block: bytes) -> list[tuple[str, str]]:
    """Parse one complete SSE event block statelessly across LF, CRLF, and CR endings."""
    text = block.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    frame = text.rstrip("\n")
    if frame.startswith("\ufeff"):
        frame = frame[1:]
    if not frame or frame.isspace():
        return []
    return _MessagesSSEParser._to_events([SSEParser._parse_normalized_frame(frame)])


class _MessagesLeafExecutor:
    """Per-hop Messages executor invoked at each bound :class:`LeafBackend`.

    Allows a mixed-protocol pool (containing both ``AnthropicAdapter`` and
    ``OpenAICompatAdapter`` candidates) to execute through ``RouteWiseRouter``
    and ``RouteWiseCloudBackend`` while keeping atomic reservation, quota
    consumption, hedging, circuit breakers, and ``RoutingObservation`` intact.
    """

    __slots__ = (
        "_attempt_sinks",
        "_auto_selection",
        "_extra_headers",
        "_intent",
        "_last_endpoint_id",
        "_openai_routes",
        "_raw_body",
        "_request_id",
        "_resolved",
        "_session_id",
    )

    def __init__(
        self,
        *,
        raw_body: dict[str, Any],
        request_id: str,
        extra_headers: dict[str, str] | None,
        auto_selection: AutoSelection | None,
        resolved: ResolvedReasoning | None,
        intent: ReasoningIntent,
        openai_routes: list[Any],
        session_id: str | None,
    ) -> None:
        self._raw_body = raw_body
        self._request_id = request_id
        self._extra_headers = extra_headers
        self._auto_selection = auto_selection
        self._resolved = resolved
        self._intent = intent
        self._openai_routes = openai_routes
        self._session_id = session_id
        self._attempt_sinks: dict[str, dict[str, Any]] = {}
        self._last_endpoint_id: str | None = None

    @property
    def last_endpoint_id(self) -> str | None:
        return self._last_endpoint_id

    def sink_for(self, endpoint_id: str | None) -> dict[str, Any] | None:
        if endpoint_id is None:
            return None
        return self._attempt_sinks.get(endpoint_id)

    def _fresh_body(self) -> dict[str, Any]:
        copied = _copy_of(self._raw_body)
        if copied is None:
            raise ValueError(_NESTED_TOO_DEEPLY)
        return copied

    def _prepare_openai_hop(
        self, adapter: Any, *, stream: bool
    ) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
        attempt_body = self._fresh_body()
        effort_routes = self._openai_routes if self._openai_routes else [adapter]
        _prepare_openai_body_for_adapter(
            attempt_body,
            adapter,
            request_id=self._request_id,
            resolved=self._resolved,
            intent=self._intent,
            routes=effort_routes,
        )
        oai_messages, oai_params = adapter._anthropic_to_openai(attempt_body)
        oai_params["request_id"] = self._request_id
        if self._session_id:
            oai_params["session_id"] = self._session_id
        if stream:
            oai_params["stream"] = True
        return attempt_body, oai_messages, oai_params

    async def execute_unary(
        self,
        adapter: Any,
        messages: list[dict[str, Any]],
        params: dict[str, Any],
    ) -> dict[str, Any]:
        del messages, params
        ep_id = endpoint_id_for_adapter(adapter)
        attempt_sink: dict[str, Any] = {}
        self._attempt_sinks[ep_id] = attempt_sink
        self._last_endpoint_id = ep_id
        if getattr(adapter, "native_format", "openai") != "openai":
            attempt_body = self._fresh_body()
            if self._auto_selection is not None:
                removed = strip_foreign_thinking(self._auto_selection, attempt_body)
                if removed:
                    logger.info(
                        f"[{self._request_id}] Removed {removed} thinking block(s) another "
                        f"model may have written before native dispatch to {ep_id}"
                    )
            ant_resp = await adapter.messages(
                attempt_body,
                request_id=self._request_id,
                usage_sink=attempt_sink,
                extra_headers=self._extra_headers,
            )
            envelope: dict[str, Any] = {
                _MESSAGES_RESPONSE_KEY: ant_resp,
                _MESSAGES_USAGE_SINK_KEY: attempt_sink,
            }
            raw_routing = attempt_sink.get(ROUTING_SINK_KEY)
            if isinstance(raw_routing, dict) and raw_routing:
                envelope["_routing"] = dict(raw_routing)
            return envelope

        attempt_body, oai_messages, oai_params = self._prepare_openai_hop(adapter, stream=False)
        oai_resp = await adapter.chat_completion(oai_messages, **oai_params)
        ant_resp = messages_from_chat(oai_resp, attempt_body, attempt_sink)
        envelope = {
            _MESSAGES_RESPONSE_KEY: ant_resp,
            _MESSAGES_USAGE_SINK_KEY: attempt_sink,
        }
        if isinstance(oai_resp, dict) and isinstance(oai_resp.get("_routing"), dict):
            envelope["_routing"] = dict(oai_resp["_routing"])
        return envelope

    def execute_stream(
        self,
        adapter: Any,
        messages: list[dict[str, Any]],
        params: dict[str, Any],
    ) -> AsyncIterator[Any]:
        del messages, params
        ep_id = endpoint_id_for_adapter(adapter)
        attempt_sink: dict[str, Any] = {}
        self._attempt_sinks[ep_id] = attempt_sink
        self._last_endpoint_id = ep_id

        if getattr(adapter, "native_format", "openai") != "openai":

            async def _native_stream() -> AsyncGenerator[Any, None]:
                attempt_body = self._fresh_body()
                if self._auto_selection is not None:
                    removed = strip_foreign_thinking(self._auto_selection, attempt_body)
                    if removed:
                        logger.info(
                            f"[{self._request_id}] Removed {removed} thinking block(s) another "
                            f"model may have written before native dispatch to {ep_id}"
                        )
                raw_stream = adapter.stream_messages(
                    attempt_body,
                    request_id=self._request_id,
                    usage_sink=attempt_sink,
                    extra_headers=self._extra_headers,
                )
                whole = WholeEvents(opening_limit=MAX_FRAME_CHARS)
                message_ended = False

                def _inspect_events(events: list[tuple[str, str]]) -> bool:
                    nonlocal message_ended
                    well_formed = bool(events)
                    for event_type, data in events:
                        try:
                            payload = json.loads(data)
                        except (json.JSONDecodeError, ValueError, RecursionError):
                            well_formed = False
                            message_ended = message_ended or "[DONE]" in data.split("\n")
                            continue
                        message_ended = message_ended or _is_message_end(event_type, payload)
                        if isinstance(payload, dict) and "error" in (
                            event_type,
                            payload.get("type"),
                        ):
                            raise stream_error(payload.get("error"))
                    return well_formed

                internal_error = False
                eat_split_lf = False
                try:
                    async with contextlib.aclosing(raw_stream) as frames:
                        async for frame in frames:
                            raw_bytes = frame.encode("utf-8") if isinstance(frame, str) else frame
                            if not raw_bytes:
                                continue
                            if eat_split_lf:
                                eat_split_lf = False
                                if raw_bytes.startswith(b"\n"):
                                    raw_bytes = raw_bytes[1:]
                                    yield b"\n"
                                    if not raw_bytes:
                                        continue
                            chunk = whole.feed(raw_bytes)
                            cr_ready = whole.take_completed_cr()
                            if cr_ready:
                                chunk = chunk + cr_ready
                                eat_split_lf = True
                            if not chunk:
                                continue
                            blocks, passthrough_tail = _split_complete_sse_events(chunk)
                            for block in blocks:
                                try:
                                    _inspect_events(_parse_complete_sse_block(block))
                                except Exception:
                                    internal_error = True
                                    raise
                                yield block
                            if passthrough_tail:
                                internal_error = True
                                raise aiohttp.ClientError(
                                    "Upstream SSE frame exceeded maximum size"
                                )
                except Exception:
                    if not internal_error:
                        ready = whole.flush_complete()
                        if ready:
                            blocks, _ = _split_complete_sse_events(ready)
                            for block in blocks:
                                _inspect_events(_parse_complete_sse_block(block))
                                yield block
                    raise

                residue = whole.flush()
                eof_sse = _MessagesSSEParser()
                tail_events = eof_sse.feed(residue) if residue else []
                tail_events.extend(eof_sse.flush())
                complete = _inspect_events(tail_events)
                if complete or message_ended:
                    out = residue + (
                        b"\n\n" if complete and not _ends_with_sse_blank_line(residue) else b""
                    )
                    if out:
                        yield out
                if not message_ended:
                    raise aiohttp.ClientError(_INCOMPLETE_STREAM_ERROR)
                if attempt_sink:
                    yield {_MESSAGES_SINK_UPDATE_KEY: dict(attempt_sink)}

            return _native_stream()

        async def _openai_stream() -> AsyncGenerator[Any, None]:
            attempt_body, oai_messages, oai_params = self._prepare_openai_hop(adapter, stream=True)
            oai_stream = adapter.stream_chat_completion(oai_messages, **oai_params)
            translated = stream_messages_from_chat(
                oai_stream, attempt_body, oai_messages, oai_params, attempt_sink
            )
            async with contextlib.aclosing(translated) as frames:
                async for frame in frames:
                    yield frame
            if attempt_sink:
                yield {_MESSAGES_SINK_UPDATE_KEY: dict(attempt_sink)}

        return _openai_stream()


_MIXED_POOL_SELECTION_SETTING = "MESSAGES_MIXED_POOL_SELECTION"
_MIXED_POOL_PRESERVE_ORDER = "preserve_order"
_MIXED_POOL_ROUTEWISE = "routewise"


def _mixed_pool_selection_mode() -> str:
    """Return mixed-pool Messages selection mode: ``preserve_order`` (default) or ``routewise``."""
    raw = (
        (config_value(_MIXED_POOL_SELECTION_SETTING, _MIXED_POOL_PRESERVE_ORDER) or "")
        .strip()
        .lower()
    )
    return _MIXED_POOL_ROUTEWISE if raw == _MIXED_POOL_ROUTEWISE else _MIXED_POOL_PRESERVE_ORDER


def _ordered_candidates_for_role(candidates: Iterable[Any], user_role: str) -> list[Any]:
    """Order *candidates* by route declaration order + ``_pick_adapter_for_role`` tier preference."""
    preferred: list[Any] = []
    deferred: list[Any] = []
    for candidate in candidates:
        has_capacity = getattr(candidate, "has_capacity_for_role", None)
        if not callable(has_capacity) or has_capacity(user_role):
            preferred.append(candidate)
        else:
            deferred.append(candidate)
    return [*preferred, *deferred]


def _is_pre_io_reservation_refusal(exc: BaseException) -> bool:
    """True when *exc* is a pre-upstream-I/O reservation or circuit admission refusal."""
    return (
        isinstance(exc, (TargetUnavailableError, AllCircuitsOpenError))
        and getattr(exc, "prior_upstream_error", None) is None
    )


class _RoutedMessagesDispatcher:
    """Dispatch Messages across a RouteWise model or Nimbus cloud pool (OpenAI or mixed).

    The router owns selection, atomic resource reservations (concurrency and
    quota), health claims, hedging, and fallback. Each bound ``LeafBackend`` hop
    executes natively for ``native_format != "openai"`` adapters and translates
    freshly from an immutable copy for ``native_format == "openai"`` adapters.

    When ``ordered_endpoint_ids`` is provided (default ``preserve_order`` mode on
    mixed-protocol pools), candidates are tried in exact route-declaration +
    key-tier preference order by scoping each attempt to
    ``endpoint_scope=frozenset({ep_id})`` through the same RouteWise router:
    RouteWise still owns concurrency/quota reservations, streaming ``finally``
    release, and ``RoutingObservation``, while only pre-I/O reservation/circuit
    refusals advance to the next candidate.
    """

    native_format = "openai"

    def __init__(
        self,
        *,
        router: RouteWiseRouter | CloudBackend,
        canonical: str,
        representative_adapter: Any,
        modalities: frozenset[str],
        endpoint_scope: frozenset[str] | None = None,
        ordered_endpoint_ids: tuple[str, ...] | None = None,
        preferred_endpoint_scope: frozenset[str] | None = None,
        session_id: str | None = None,
        caller_role: str | None = None,
        model_role_exempt: bool = False,
        lease_scope: Any | None = None,
        auto_selection: AutoSelection | None = None,
        resolved: ResolvedReasoning | None = None,
        intent: ReasoningIntent = ReasoningIntent(),
        openai_routes: list[Any] | None = None,
    ) -> None:
        """Bind *router* to one ``/v1/messages`` request context."""
        self.router = router
        self.canonical = canonical
        self.config = representative_adapter.config
        self._representative = representative_adapter
        self.modalities = modalities
        self.endpoint_scope = endpoint_scope
        self._ordered_endpoint_ids = ordered_endpoint_ids
        self._preferred_endpoint_scope = preferred_endpoint_scope
        self.session_id = session_id
        self.caller_role = caller_role
        self.model_role_exempt = model_role_exempt
        self.lease_scope = lease_scope
        self._auto_selection = auto_selection
        self._resolved = resolved
        self._intent = intent
        self._openai_routes = list(openai_routes) if openai_routes is not None else []

    def _lease_ctx(self) -> Any:
        if self.lease_scope is not None:
            return self.lease_scope.push_context()
        return contextlib.nullcontext()

    def _prepare_estimation_body(self, body: dict[str, Any], *, request_id: str) -> dict[str, Any]:
        """Build a throwaway OpenAI-sanitized body copy for routing estimation."""
        est_body = _copy_of(body)
        if est_body is None:
            raise ValueError(_NESTED_TOO_DEEPLY)
        if self._openai_routes:
            _prepare_openai_body_for_adapter(
                est_body,
                self._openai_routes[0],
                request_id=request_id,
                resolved=self._resolved,
                intent=self._intent,
                routes=self._openai_routes,
            )
        else:
            _sanitize_for_openai_backend(est_body)
        return est_body

    def _prepare_openai_call(
        self,
        body: dict[str, Any],
        *,
        request_id: str,
        stream: bool,
        endpoint_scope_override: frozenset[str] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        oai_messages, oai_params = self._representative._anthropic_to_openai(body)
        oai_params["request_id"] = request_id
        if self.session_id:
            oai_params["session_id"] = self.session_id
        if stream:
            oai_params["stream"] = True
        ctx = req_ctx.get()
        effective_scope = (
            endpoint_scope_override if endpoint_scope_override is not None else self.endpoint_scope
        )
        oai_params["routing_options"] = RoutingRequestOptions(
            required_modalities=self.modalities,
            endpoint_scope=effective_scope,
            affinity=not isinstance(self.router, CloudBackend),
            caller_role=self.caller_role or ctx.get(req_ctx.USER_ROLE) or None,
            model_role_exempt=self.model_role_exempt,
            affinity_key=ctx.get("affinity_key") or None,
            caller_id=req_ctx.caller(),
            caller_label=req_ctx.caller_label(),
            bundle_lease=(
                (self.lease_scope.lease if self.lease_scope is not None else None)
                or req_ctx.get_bundle_lease()
            ),
        )
        return oai_messages, oai_params

    def _build_leaf_executor(
        self,
        body: dict[str, Any],
        *,
        request_id: str,
        extra_headers: dict[str, str] | None,
    ) -> _MessagesLeafExecutor:
        raw_snapshot = _copy_of(body)
        if raw_snapshot is None:
            raise ValueError(_NESTED_TOO_DEEPLY)
        return _MessagesLeafExecutor(
            raw_body=raw_snapshot,
            request_id=request_id,
            extra_headers=extra_headers,
            auto_selection=self._auto_selection,
            resolved=self._resolved,
            intent=self._intent,
            openai_routes=self._openai_routes,
            session_id=self.session_id,
        )

    def _scopes_to_try(self) -> list[frozenset[str] | None]:
        if self._ordered_endpoint_ids is not None:
            return [CanonicalEndpointIds((ep_id,)) for ep_id in self._ordered_endpoint_ids]
        if self._preferred_endpoint_scope is not None:
            return [self._preferred_endpoint_scope, self.endpoint_scope]
        return [self.endpoint_scope]

    async def messages(
        self,
        body: dict[str, Any],
        *,
        request_id: str,
        usage_sink: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Dispatch a non-streaming Messages call through the selected router."""
        est_body = self._prepare_estimation_body(body, request_id=request_id)
        leaf_executor = self._build_leaf_executor(
            body, request_id=request_id, extra_headers=extra_headers
        )
        scopes = self._scopes_to_try()
        last_reservation_err: BaseException | None = None
        oai_resp: Any = None
        for idx, scope in enumerate(scopes):
            oai_messages, oai_params = self._prepare_openai_call(
                est_body,
                request_id=request_id,
                stream=False,
                endpoint_scope_override=scope,
            )
            oai_params[LEAF_EXECUTOR_PARAM] = leaf_executor
            try:
                with self._lease_ctx():
                    oai_resp = await self.router.chat_completion(
                        self.canonical, oai_messages, **oai_params
                    )
                break
            except BaseException as exc:
                if idx + 1 < len(scopes) and _is_pre_io_reservation_refusal(exc):
                    last_reservation_err = exc
                    continue
                exc_routing = getattr(exc, "_routing", None)
                attempted_ep: str | None = None
                if isinstance(exc_routing, dict):
                    ep = exc_routing.get("endpoint_id")
                    if isinstance(ep, str) and ep:
                        attempted_ep = ep
                if attempted_ep is None:
                    attempted_ep = leaf_executor.last_endpoint_id
                merged_routing: dict[str, Any] | None = None
                if attempted_ep is not None:
                    merged_routing = _merge_usage_sink(
                        usage_sink, leaf_executor.sink_for(attempted_ep), merged_routing
                    )
                if isinstance(exc_routing, dict) and exc_routing:
                    merged_routing, _ = merge_stream_routing_chunk(merged_routing, exc_routing)
                if merged_routing is not None and usage_sink is not None:
                    usage_sink[ROUTING_SINK_KEY] = dict(merged_routing)
                raise
        else:
            assert last_reservation_err is not None
            raise last_reservation_err

        if isinstance(oai_resp, dict) and _MESSAGES_RESPONSE_KEY in oai_resp:
            merged_routing: dict[str, Any] | None = None
            merged_routing = _merge_usage_sink(
                usage_sink, oai_resp.get(_MESSAGES_USAGE_SINK_KEY), merged_routing
            )
            router_routing = oai_resp.get("_routing")
            if isinstance(router_routing, dict) and router_routing:
                merged_routing, _ = merge_stream_routing_chunk(merged_routing, router_routing)
                if usage_sink is not None:
                    usage_sink[ROUTING_SINK_KEY] = dict(merged_routing)
            return oai_resp[_MESSAGES_RESPONSE_KEY]
        return messages_from_chat(oai_resp, body, usage_sink)

    async def stream_messages(
        self,
        body: dict[str, Any],
        *,
        request_id: str,
        usage_sink: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> AsyncGenerator[bytes, None]:
        """Dispatch a streaming Messages call through the selected router."""
        est_body = self._prepare_estimation_body(body, request_id=request_id)
        leaf_executor = self._build_leaf_executor(
            body, request_id=request_id, extra_headers=extra_headers
        )
        scopes = self._scopes_to_try()
        last_reservation_err: BaseException | None = None

        for idx, scope in enumerate(scopes):
            oai_messages, oai_params = self._prepare_openai_call(
                est_body,
                request_id=request_id,
                stream=True,
                endpoint_scope_override=scope,
            )
            oai_params[LEAF_EXECUTOR_PARAM] = leaf_executor
            with self._lease_ctx():
                raw_upstream = self.router.stream_chat_completion(
                    self.canonical, oai_messages, **oai_params
                )
            upstream = (
                self.lease_scope.wrap_stream(raw_upstream)
                if self.lease_scope is not None
                else raw_upstream
            )
            merged_routing: dict[str, Any] | None = None
            active_endpoint_id: str | None = None
            fallback_translator: OpenAIToAnthropicStreamTranslator | None = None
            sink_emitted = False
            committed = False

            try:
                async with contextlib.aclosing(upstream) as chunks:
                    async for chunk in chunks:
                        committed = True
                        if isinstance(chunk, bytes):
                            yield chunk
                            continue
                        if isinstance(chunk, dict) and _MESSAGES_SINK_UPDATE_KEY in chunk:
                            sink_emitted = True
                            merged_routing = _merge_usage_sink(
                                usage_sink, chunk[_MESSAGES_SINK_UPDATE_KEY], merged_routing
                            )
                            continue
                        if (
                            isinstance(chunk, dict)
                            and isinstance(chunk.get("_routing"), dict)
                            and not chunk.get("choices")
                            and "usage" not in chunk
                            and "_matched_stop" not in chunk
                        ):
                            merged_routing, opened = merge_stream_routing_chunk(
                                merged_routing, chunk["_routing"]
                            )
                            ep = merged_routing.get("endpoint_id")
                            if isinstance(ep, str) and ep:
                                active_endpoint_id = ep
                            if usage_sink is not None:
                                usage_sink[ROUTING_SINK_KEY] = dict(merged_routing)
                                if opened:
                                    usage_sink[ATTEMPT_START_SINK_KEY] = time.time()
                            continue

                        # Legacy / mock router fallback (bypassed LeafBackend): translate raw OpenAI chunk.
                        if fallback_translator is None:
                            tools = oai_params.get("tools")
                            try:
                                input_estimate = estimate_prompt_tokens_bounded(
                                    oai_messages,
                                    extra_texts=(json.dumps(tools, ensure_ascii=False),)
                                    if tools
                                    else (),
                                )
                            except Exception:
                                input_estimate = 0
                            if usage_sink is not None:
                                usage_sink[INPUT_SEED_SINK_KEY] = input_estimate
                            fallback_translator = OpenAIToAnthropicStreamTranslator(
                                model=body.get("model", ""),
                                input_tokens_estimate=input_estimate,
                                stop_sequences=body.get("stop_sequences"),
                            )
                        frames = list(fallback_translator.feed(chunk))
                        if fallback_translator.routing is not None:
                            merged_routing, _ = merge_stream_routing_chunk(
                                merged_routing, fallback_translator.routing
                            )
                            if usage_sink is not None:
                                usage_sink[ROUTING_SINK_KEY] = dict(merged_routing)
                        if (
                            fallback_translator.attempt_started_at is not None
                            and usage_sink is not None
                        ):
                            usage_sink[ATTEMPT_START_SINK_KEY] = (
                                fallback_translator.attempt_started_at
                            )
                        for frame in frames:
                            yield frame
            except BaseException as exc:
                if not committed and idx + 1 < len(scopes) and _is_pre_io_reservation_refusal(exc):
                    last_reservation_err = exc
                    continue
                if fallback_translator is not None and fallback_translator.routing is not None:
                    merged_routing, _ = merge_stream_routing_chunk(
                        merged_routing, fallback_translator.routing
                    )
                exc_routing = getattr(exc, "_routing", None)
                if isinstance(exc_routing, dict) and exc_routing:
                    merged_routing, _ = merge_stream_routing_chunk(merged_routing, exc_routing)
                if not sink_emitted and active_endpoint_id is not None:
                    merged_routing = _merge_usage_sink(
                        usage_sink, leaf_executor.sink_for(active_endpoint_id), merged_routing
                    )
                if merged_routing is not None and usage_sink is not None:
                    usage_sink[ROUTING_SINK_KEY] = dict(merged_routing)
                if fallback_translator is not None and isinstance(exc, Exception):
                    for frame in fallback_translator.abort():
                        yield frame
                raise

            if fallback_translator is not None:
                if usage_sink is not None:
                    usage_sink.update(fallback_translator.usage)
                    openai_usage = fallback_translator.openai_usage
                    if openai_usage is not None:
                        usage_sink[OPENAI_USAGE_SINK_KEY] = openai_usage
                for frame in fallback_translator.finalize():
                    yield frame
            elif not sink_emitted and active_endpoint_id is not None:
                _merge_usage_sink(
                    usage_sink, leaf_executor.sink_for(active_endpoint_id), merged_routing
                )
            return

        if last_reservation_err is not None:
            raise last_reservation_err


def _admission_asks(body: dict[str, Any]) -> dict[str, Any]:
    """Return what a Messages body asks of an admission process's route, in chat terms.

    The tools and the tool choice, as the translator sends them to an
    OpenAI-backed route, which is what the nimbus router judges
    (``routing.nimbus.unsupported_locally``): a call the request forces or
    keeps single is one the process refuses. The structured-output schema is
    not here: this surface sends an OpenAI-backed route none.
    """
    asks: dict[str, Any] = {}
    if body.get("tools"):
        asks["tools"] = body["tools"]
    choice = body.get("tool_choice")
    if isinstance(choice, dict):
        kind = choice.get("type")
        if kind in ("auto", "none"):
            asks["tool_choice"] = kind
        elif kind in ("any", "tool"):
            asks["tool_choice"] = "required"
        if choice.get("disable_parallel_tool_use") is True:
            asks["parallel_tool_calls"] = False
    return asks


def _pick_on(
    router_exec,
    canonical: str,
    user_role: str,
    endpoints: frozenset[str],
    *,
    modalities: frozenset[str] = frozenset(),
):
    """Return the adapter this surface picks among ``endpoints``, or None when none is eligible.

    The surface's own rule (``_pick_dispatch_adapter``): admission first, in
    route order, then the key-tier preference, among the routes that accept the
    request's media.
    """
    if not endpoints:
        return None
    eligible = [
        entry
        for entry in router_exec.eligible_adapters(canonical, endpoint_scope=endpoints)
        if adapter_supports_modalities(entry[0], modalities)
    ]
    if not eligible:
        return None
    adapter, _weight = _pick_adapter_for_role(eligible, user_role)
    return adapter


def _log_offload(model_id: str, reason: str, request_id: str) -> None:
    """Log that a nimbus model's request goes to the cloud, as its router logs its own."""
    logger.info(
        "route_offload",
        extra={
            "event": "route_offload",
            "model_id": model_id,
            "reason": reason,
            "request_id": request_id,
            "router": "nimbus",
            "surface": "anthropic_messages",
        },
    )


async def _unless_spilled(dispatch: Awaitable[Any], spill: _Spill | None) -> Any:
    """Await a dispatch, or return :data:`_SPILLED` when its admission process declined it."""
    try:
        return await dispatch
    except EngineDeclined as declined:
        if spill is None:
            raise
        spill.offload = declined.decision
        return _SPILLED


# --- Model resolution ------------------------------------------------------


def _pick_dispatch_adapter(
    model_id: str,
    canonical: str,
    router_exec,
    user_role: str,
    size_prompt: Callable[[Any], int] | None = None,
    *,
    requirement: AdapterRequirement | None = None,
    batch_routes_only: bool = False,
    lab_routes: bool = False,
    endpoint_scope: frozenset[str] | None = None,
    modalities: frozenset[str] = frozenset(),
    fixed: bool = True,
    native_document: bool = False,
):
    """Return the route adapter this request may actually be dispatched to.

    This surface forwards an Anthropic-native body, which FixedRouter has no
    method for, so it picks its own adapter rather than calling into the router.
    Picking blind meant it ignored both of the router's admission rules: an
    admin-disabled provider still served traffic here, and an open circuit was
    still chosen while a healthy sibling on the same route sat idle. There is no
    fallback on this handler -- a dispatch failure is what the client gets -- so
    a bad pick is terminal.

    ``eligible_adapters`` applies those rules, in route order; the key-tier
    preference then chooses among the survivors. Admission comes first because it
    is a hard rule -- a disabled or tripped provider is not a candidate no matter
    whose keys it holds -- while the tier check only expresses a preference.
    Taking a survivor in route order also keeps the existing preference instead
    of introducing the router's weighted selection, which would redistribute
    traffic on this surface.

    Selection only *queries* admission: ``eligible_adapters`` filters on
    ``allow_request``, which is pure, so an open circuit or an endpoint already
    carrying a half-open probe drops out here without anything being claimed.
    The claim itself is taken in the handler, next to ``_begin_prefill`` and for
    the same reason -- the reroute below this can resolve a different model and
    discard this adapter, and a probe spent on an endpoint nothing is sent to is
    a recovery window burned for nothing.

    ``size_prompt`` sizes the request for the model's offload route, which a
    prompt over its max input may not be sent (``eligible_adapters``).
    ``requirement`` narrows the candidates of a batch item to the adapters that
    serve it as written (:class:`MessagesConstraints`); None for online traffic.
    ``batch_routes_only`` narrows them to the routes batch work may use
    (``serving.config.batch_routes``); a model with none refuses the item, and
    one whose only batch routes are lab routes switched off answers 503 caused
    by ``BatchRoutesPaused``, so the batch worker gives the item back.
    ``lab_routes`` lets a batch item's lab routes in (``batch_lab_routes``).
    ``modalities`` is the request's non-text media: only a route that accepts it
    is a candidate, since another one's adapter drops the media; a native route,
    which forwards them, stands in when no declaring route can serve the caller.
    On a ``fixed`` model, ``native_document`` means the same request also
    contains a document that cannot be translated. As on ``/v1/chat/completions``,
    no enabled route for the media means 400; a temporary outage means 503.
    """
    lab_routes = lab_routes and batch_routes_only
    scope = (
        batch_endpoint_scope(router_exec, canonical, lab_routes=lab_routes)
        if batch_routes_only
        else None
    )
    if scope is not None and not scope:
        if batch_scope_paused(router_exec, canonical, lab_routes=lab_routes):
            raise HTTPException(503, batch_route_paused_message(model_id)) from BatchRoutesPaused(
                model_id
            )
        raise HTTPException(400, batch_route_refusal(model_id))
    if endpoint_scope is not None:
        scope = endpoint_scope if scope is None else CanonicalEndpointIds(scope & endpoint_scope)
    eligible = router_exec.eligible_adapters(
        canonical, size_prompt=size_prompt, endpoint_scope=scope, batch=lab_routes
    )
    if endpoint_scope is not None and not eligible:
        raise unavailable()
    if requirement is not None and eligible:
        # A batch item may only go to an adapter that serves it as written
        # (serving/batch/targets.py): never one that would drop a parameter.
        eligible = [entry for entry in eligible if requirement.problem(entry[0]) is None]
        if not eligible:
            route = router_exec.routes.get(canonical)
            capable = route is not None and any(
                requirement.problem(entry[0]) is None
                for entry in route.adapters
                if scope is None or endpoint_id_for_adapter(entry[0]) in scope
            )
            if not capable:
                raise HTTPException(
                    400, f"Model '{model_id}' cannot serve this batch request as written"
                )
            raise HTTPException(503, f"No provider is currently available for model '{model_id}'")
    if modalities:
        declared, native_fallback = [], []
        for entry in eligible:
            adapter = entry[0]
            # Reject an incompatible target before a small-call rebind commits.
            # A route that translates images still cannot translate a PDF.
            if native_document and adapter.native_format == "openai":
                continue
            if adapter_supports_modalities(adapter, modalities):
                declared.append(entry)
            elif adapter.native_format != "openai":
                native_fallback.append(entry)
        # Keep native fallbacks through the tier check on fixed models: none
        # of the declaring routes may have a key the caller can use.
        eligible = declared + native_fallback if fixed else declared or native_fallback
        if not eligible and native_document:
            enabled = _enabled_adapters_for(router_exec, canonical, router_exec.routes[canonical])
            if not any(a.native_format != "openai" for a in enabled):
                message = _unreadable_document_message(model_id)
                raise HTTPException(400, message) from UntranslatableRequest(message)
            # The native route is enabled but unavailable: the usual 503 below.
        elif not eligible:
            problem = _modality_problem(
                model_id, canonical, router_exec, modalities, batch=batch_routes_only, fixed=fixed
            )
            if problem is not None:
                raise HTTPException(400, problem) from UnsupportedInputModalityError(
                    problem, model_id=canonical, modalities=modalities
                )
    if not eligible:
        # Every provider for this model is admin-disabled, has an open circuit,
        # or is already being probed. Same disposition the chat path gives
        # AllCircuitsOpenError: 503, which this surface renders as
        # overloaded_error so the client backs off instead of treating it as a
        # permanent failure.
        raise HTTPException(503, f"No provider is currently available for model '{model_id}'")
    adapter, _weight = _pick_adapter_for_role(eligible, user_role)
    return adapter


def _modality_problem(
    model_id: str,
    canonical: str,
    router_exec,
    modalities: frozenset[str],
    *,
    batch: bool,
    fixed: bool = True,
) -> str | None:
    """Why no route of the model can take the media, or None when one may again by itself.

    A batch item counts lab routes, and waits for a muted route rather than
    failing, as it does on the chat surface.
    """
    route = router_exec.routes[canonical]
    supported: set[str] = set()
    for adapter, _weight in route.adapters:
        if not batch and is_lab_route(adapter):
            continue
        if adapter.native_format != "openai":
            # A native route accepts undeclared media, but only one with a
            # positive effective weight can recover without an admin change.
            if batch or not fixed:
                return None
            if any(
                a.native_format != "openai" or adapter_supports_modalities(a, modalities)
                for a in _enabled_adapters_for(router_exec, canonical, route)
            ):
                return None
            return unsupported_modality_message(model_id, modalities)
        supported.update(adapter.config.input_modalities or ["text"])
    unsupported = sorted(modalities - supported)
    if unsupported:
        return f"Model '{model_id}' does not support {unsupported[0]} input"
    if not batch and not router_exec.accepts_input_modalities(canonical, modalities):
        return unsupported_modality_message(model_id, modalities)
    return None


async def _resolve(
    model_id: str,
    router_exec,
    user_ctx: dict | None,
    model_visibility_resolver=None,
    *,
    for_dispatch: bool = True,
    size_prompt: Callable[[Any], int] | None = None,
    requirement: AdapterRequirement | None = None,
    batch_routes_only: bool = False,
    lab_routes: bool = False,
    dispatch: MessagesDispatch | None = None,
    effective_required_role: str | None = None,
    execution: BoundRequestExecution | None = None,
    reasoning_scope_for: Callable[[Any], frozenset[str] | None] | None = None,
    modalities: frozenset[str] = frozenset(),
    native_document: bool = False,
    model_router_registry: Any | None = None,
):
    """Return (canonical_model_id, route, adapter).

    With ``for_dispatch`` (the default) the returned adapter is one the request
    may actually be sent to: admin-disabled providers and open circuits are
    skipped, and a 503 is raised once none are left. Callers that only need the
    visibility check pass ``for_dispatch=False`` -- count_tokens answers locally
    and never reaches an upstream, so a provider outage must not stop it.
    ``size_prompt`` returns the request's estimated prompt tokens as a given
    adapter would be sent them, for an offload route with a max input
    (``_pick_dispatch_adapter``). ``requirement``, ``batch_routes_only`` and
    ``lab_routes`` narrow the candidates of a batch item, and ``modalities``
    and ``native_document`` those of a request with media.
    An experiment's shadow is sent to its ``dispatch``'s adapter, after the same
    checks of the model it asked for, and none of the route's is picked.
    """
    canonical = resolve_anthropic_alias(model_id)
    route = execution.route if execution is not None else router_exec.routes.get(canonical)
    if route is None:
        req_ctx.mark_model_not_found()
        raise HTTPException(404, model_not_found_detail(model_id, canonical, user_ctx=user_ctx))
    # The same answer for every reason the caller may not use the model. The
    # check reads the canonical id off the route: the alias map above covers
    # Anthropic's display names only, a registry alias is a route-table key of
    # its own, and the visibility override, the denylist and a grant's list
    # all name the canonical id (serving/model_access.py).
    denial = (
        await execution.check_access(user_ctx, visibility_resolver=model_visibility_resolver)
        if execution is not None
        else await model_access_denial(
            route,
            canonical,
            user_ctx,
            visibility_resolver=model_visibility_resolver,
            effective_required_role=effective_required_role,
        )
    )
    if denial is not None:
        req_ctx.mark_model_not_found()
        raise HTTPException(404, model_not_found_detail(model_id, canonical, user_ctx=user_ctx))
    if not route.adapters:
        raise HTTPException(404, f"Model '{model_id}' has no adapters")
    if completion_model(route):
        # No chat template: a Messages request, or a count of one, could only
        # be refused by every engine of the model. A string detail, which the
        # Messages error envelope keeps (safe_detail_text).
        raise HTTPException(400, chat_refusal("v1/messages")) from NotAChatModel(canonical)
    if not for_dispatch:
        adapter, _ = route.adapters[0]
        return canonical, route, adapter
    endpoint_scope = reasoning_scope_for(route) if reasoning_scope_for else None
    if dispatch is not None:
        adapter = dispatch.adapter
        if endpoint_scope is not None and endpoint_id_for_adapter(adapter) not in endpoint_scope:
            raise unavailable()
    else:
        user_role = (user_ctx or {}).get("role", "free")
        # Every strategy has a FixedRouter route table. Consult the leased
        # model's own strategy, or the registry on an unbundled router.
        fixed = bool(modalities) and not batch_routes_only
        if fixed and execution is not None and execution.bundle is not None:
            fixed = execution.bundle.strategy == "fixed"
        elif fixed and model_router_registry is not None:
            fixed = model_router_registry.get_router_name(canonical) == "fixed"
        adapter = _pick_dispatch_adapter(
            model_id,
            canonical,
            router_exec,
            user_role,
            size_prompt,
            requirement=requirement,
            batch_routes_only=batch_routes_only,
            lab_routes=lab_routes,
            endpoint_scope=endpoint_scope,
            modalities=modalities,
            fixed=fixed,
            native_document=fixed and native_document,
        )
    require_source_pricing(adapter.config)
    return (
        canonical,
        route,
        adapter,
    )


def _pick_adapter_for_role(adapters, user_role: str):
    """Return the first of ``adapters`` that holds a key *user_role* may spend.

    This surface commits to one adapter up front instead of walking the router's
    fallback chain, so a first adapter whose keys are all reserved above the
    caller would turn an otherwise routable request into a hard 429 — even with a
    perfectly usable second provider on the route. Preferring a serviceable
    adapter keeps tier reservation from costing availability here.

    ``adapters`` is the already-admitted candidate list (see
    ``_pick_dispatch_adapter``), so key tiers only ever reorder providers this
    request was allowed to use in the first place.

    Falls back to the first candidate when none can serve the role, so the
    resulting error is the same one the caller would have seen before: the
    request is genuinely unservable, and the adapter raises the key-pool error
    the handler already maps (429, or 503 when the pool holds no key at all).
    """
    for entry in adapters:
        candidate = entry[0]
        has_capacity = getattr(candidate, "has_capacity_for_role", None)
        # Adapters without a key pool (or predating the check) are always eligible.
        if not callable(has_capacity) or has_capacity(user_role):
            return entry
    return adapters[0]


# --- Small-budget reasoning-call reroute -----------------------------------
#
# Agent harnesses (notably Claude Code) issue many tiny auxiliary calls --
# conversation-title generation, topic detection, auto-compaction summaries --
# with a very small ``max_tokens``. When such a call is routed to a *reasoning*
# model, the model spends the entire budget on hidden chain-of-thought and is
# truncated at ``max_tokens`` before emitting any visible content. The client
# gets back ``content: []`` with ``stop_reason: "max_tokens"`` -- no usable
# output -- while we still bill the full (often large) prompt, and the harness
# typically retries, multiplying the waste.
#
# These calls are rerouted to a fast non-reasoning model with an output budget
# large enough to actually answer. The reroute is best-effort: if the target is
# unavailable (not configured, or not visible to the caller) the request is left
# on its original model rather than failed. Set the threshold setting to 0 to
# disable entirely.
_SMALL_MAXTOK_REROUTE_TARGET: str | None = "qwen3.6-35b"
_SMALL_MAXTOK_THRESHOLD = 64
_SMALL_MAXTOK_FLOOR = 512


def _load_small_call_reroute() -> None:
    """Read the ``SMALL_MAXTOK_REASONING_*`` settings."""
    global _SMALL_MAXTOK_REROUTE_TARGET, _SMALL_MAXTOK_THRESHOLD, _SMALL_MAXTOK_FLOOR
    target = config_value("SMALL_MAXTOK_REASONING_TARGET", "qwen3.6-35b")
    try:
        threshold = int(config_value("SMALL_MAXTOK_REASONING_THRESHOLD", "64") or "")
    except (TypeError, ValueError):
        threshold = 64
    try:
        floor = int(config_value("SMALL_MAXTOK_REASONING_FLOOR", "512") or "")
    except (TypeError, ValueError):
        floor = 512
    _SMALL_MAXTOK_REROUTE_TARGET, _SMALL_MAXTOK_THRESHOLD, _SMALL_MAXTOK_FLOOR = (
        target,
        threshold,
        floor,
    )


_load_small_call_reroute()
on_change(_load_small_call_reroute)
# A model is treated as "reasoning" when it advertises a thinking/reasoning knob.
_REASONING_PARAMS = ("thinking", "reasoning_effort")

# Runtime kill-switch / opt-in. The reroute changes which model serves a class of
# requests, so it is gated on an admin-toggleable runtime setting (default off).
_REROUTE_SETTING_KEY = "reasoning_small_call_reroute_enabled"

# Tool-permission / safety-check calls are deliberately EXCLUDED from the reroute:
# the model that adjudicates "is this action safe to run?" must stay the model the
# caller's agent chose, never silently swapped underneath them. Claude Code's
# permission classifier ships a fixed preamble as its sole user turn; these phrases
# are distinctive to it and do not appear in ordinary coding prompts. When a small
# call carries this signature it is left on its original model. Matched
# case-insensitively.
_TOOL_SAFETY_SIGNATURES = (
    "the specific action under review",
    "must not lower your block threshold",
)


async def _reroute_enabled() -> bool:
    """Return whether the small-budget reroute is enabled (admin runtime toggle).

    Read defensively: if the runtime-settings singleton is not initialized (e.g.
    in unit tests) or the lookup fails, fall back to the registry default.
    """
    from serving.config.runtime_settings import (
        RUNTIME_SETTINGS_REGISTRY,
        get_runtime_settings_instance,
    )

    default = bool(RUNTIME_SETTINGS_REGISTRY[_REROUTE_SETTING_KEY]["default"])
    try:
        return await get_runtime_settings_instance().get_bool(_REROUTE_SETTING_KEY)
    except Exception:
        return default


def _is_reasoning_model(adapter) -> bool:
    """True when the adapter's model advertises a thinking/reasoning parameter."""
    cfg = getattr(adapter, "config", None)
    params = getattr(cfg, "supported_params", None) or ()
    return any(p in params for p in _REASONING_PARAMS)


def _is_tool_safety_check(body: dict[str, Any]) -> bool:
    """True when the request is Claude Code's tool-permission/safety classifier.

    The classifier carries its preamble in the system prompt and/or the first user
    turn; only those are scanned (and only their heads) to keep this cheap.
    """

    def text_of(block: dict[str, Any]) -> str:
        # Only a block typed "text" has had its text checked (_shape_error).
        text = block.get("text")
        return text if isinstance(text, str) else ""

    parts: list[str] = []
    sysval = body.get("system")
    if isinstance(sysval, str):
        parts.append(sysval[:4000])
    elif isinstance(sysval, list):
        parts.append(" ".join(text_of(b) for b in sysval if isinstance(b, dict))[:4000])
    for msg in body.get("messages", []) or []:
        if isinstance(msg, dict) and msg.get("role") == "user":
            content = msg.get("content")
            if isinstance(content, str):
                parts.append(content[:4000])
            elif isinstance(content, list):
                parts.append(
                    " ".join(
                        text_of(b)
                        for b in content
                        if isinstance(b, dict) and b.get("type") == "text"
                    )[:4000]
                )
            break  # the classifier prompt is the first user turn
    blob = " ".join(parts).lower()
    return any(sig in blob for sig in _TOOL_SAFETY_SIGNATURES)


def _small_reasoning_call(canonical: str, adapters: Iterable[Any], body: Mapping[str, Any]) -> bool:
    """Whether the reroute's in-memory gates take a call aimed at one of *adapters*.

    A budget of at most :data:`_SMALL_MAXTOK_THRESHOLD` tokens, on a model
    other than the reroute's target, served by a reasoning model, and not a
    tool-safety check.
    """
    max_tokens = body.get("max_tokens")
    return (
        _SMALL_MAXTOK_THRESHOLD > 0
        and isinstance(max_tokens, int)
        and max_tokens <= _SMALL_MAXTOK_THRESHOLD
        and canonical != _SMALL_MAXTOK_REROUTE_TARGET
        and any(_is_reasoning_model(adapter) for adapter in adapters)
        and not _is_tool_safety_check(body)
    )


async def may_reroute_small_call(canonical: str, route: Any, body: Mapping[str, Any]) -> bool:
    """Whether the small-budget reroute could serve this request on another model.

    For an experiment's copy point (``serving.experiments``), whose shadow
    would not serve the model the user's request ended up on. Read before the
    request picks its adapter, so any reasoning model among the route's
    adapters counts, and only while the reroute is switched on. Whether the
    target is configured and open to the caller is not read, so this can say
    yes for a request the reroute then leaves alone.

    Args:
        canonical: The model the request names, aliases resolved
            (``resolve_anthropic_alias``).
        route: That model's route.
        body: The request body; not changed.
    """
    adapters = [entry[0] for entry in getattr(route, "adapters", None) or ()]
    if not _small_reasoning_call(canonical, adapters, body):
        return False
    try:
        if parse_reasoning(body, "messages").is_explicit:
            return False
    except InvalidReasoning:
        return False
    return await _reroute_enabled()


@dataclass
class _MessageReasoning:
    """A public choice and its endpoint scope for one candidate binding."""

    resolved: ResolvedReasoning | None = None
    scope: CanonicalEndpointIds | None = None

    def select(
        self,
        route: Any,
        body: dict[str, Any],
        intent: ReasoningIntent,
        *,
        batch: bool = False,
        existing: frozenset[str] | None = None,
    ) -> CanonicalEndpointIds | None:
        """Resolve only after the candidate's visibility has been checked."""
        policy = policy_for(route)
        if policy is None:
            return None
        self.resolved = policy.resolve(intent, candidate=_requested_effort(body))
        if self.resolved is not None:
            # Preserve a paused batch's empty range across any switch edits.
            self.scope = (
                CanonicalEndpointIds()
                if existing is not None and not existing
                else policy.scope(
                    self.resolved,
                    route,
                    modalities=message_modalities(body),
                    existing=existing,
                    batch=batch,
                )
            )
        return self.scope


async def _maybe_reroute_small_reasoning_call(
    canonical: str,
    route,
    adapter,
    body: dict[str, Any],
    router_exec,
    user_ctx: dict | None,
    model_visibility_resolver,
    request_id: str,
    *,
    pin_model: bool = False,
    execution: BoundRequestExecution | None = None,
    model_router_registry: Any | None = None,
    modalities: frozenset[str] | None = None,
    native_document: bool = False,
    reasoning: _MessageReasoning | None = None,
    intent: ReasoningIntent = ReasoningIntent(),
):
    """Reroute a tiny-``max_tokens`` call aimed at a reasoning model to a fast model.

    Returns a possibly-updated ``(canonical, route, adapter)``. When a reroute
    applies, ``body["model"]`` and ``body["max_tokens"]`` are mutated in place.
    Any failure to resolve the target leaves everything unchanged. ``pin_model``
    (a batch item, or an experiment's shadow) leaves the request on its model.
    When *execution* is supplied, target validation and binding swap run
    atomically via :meth:`BoundRequestExecution.try_rebind`.
    """
    max_tokens = body.get("max_tokens")
    if pin_model:
        # A batch item runs on the model it was admitted for, never another.
        return canonical, route, adapter
    # Cheap, in-memory gates first (so ordinary traffic never reads the toggle):
    # only tiny budgets, aimed at a reasoning model, that are NOT tool-safety
    # checks. Safety verdicts are always left on the caller's chosen model.
    if not _small_reasoning_call(canonical, (adapter,), body):
        return canonical, route, adapter
    # Master switch (admin runtime toggle), checked only once the cheap gates pass.
    if not await _reroute_enabled():
        return canonical, route, adapter

    if modalities is None:  # Standalone calls have not resolved the original model here.
        modalities = message_modalities(body)
        native_document = bool(modalities) and has_unreadable_document(body)

    if execution is not None:
        if _SMALL_MAXTOK_REROUTE_TARGET is None:
            return canonical, route, adapter

        # Resolve into a separate result. A refused or cancelled rebind
        # must leave the original model's public level and scope intact.
        target = _MessageReasoning()

        async def _validate_target(cand_exec: BoundRequestExecution) -> tuple[str, Any, Any]:
            assert _SMALL_MAXTOK_REROUTE_TARGET is not None
            return await _resolve(
                _SMALL_MAXTOK_REROUTE_TARGET,
                cand_exec.effective_router_exec,
                user_ctx,
                model_visibility_resolver,
                size_prompt=lambda a: _prompt_tokens(body, a),
                execution=cand_exec,
                reasoning_scope_for=lambda route: target.select(route, body, intent),
                modalities=modalities,
                native_document=native_document,
                model_router_registry=model_router_registry,
            )

        def _commit_target(_rebound: BoundRequestExecution, resolved: tuple[str, Any, Any]) -> None:
            new_canon, _new_rt, _new_adp = resolved
            if reasoning is not None:
                reasoning.resolved, reasoning.scope = target.resolved, target.scope
            body["model"] = new_canon
            body["max_tokens"] = max(max_tokens, _SMALL_MAXTOK_FLOOR)

        rebound, resolved = await execution.try_rebind(
            _SMALL_MAXTOK_REROUTE_TARGET,
            validator=_validate_target,
            on_commit=_commit_target,
            alias_normalizer=resolve_anthropic_alias,
            recoverable_exceptions=(HTTPException, ReasoningRefusal),
        )
        if not rebound or resolved is None:
            return canonical, route, adapter
        new_canonical, new_route, new_adapter = resolved
        logger.info(
            f"[{request_id}] Rerouted small-budget reasoning call: {canonical} "
            f"(max_tokens={max_tokens}) -> {new_canonical} (max_tokens={body['max_tokens']})"
        )
        return new_canonical, new_route, new_adapter

    try:
        new_canonical, new_route, new_adapter = await _resolve(
            _SMALL_MAXTOK_REROUTE_TARGET,
            router_exec,
            user_ctx,
            model_visibility_resolver,
            size_prompt=lambda adapter: _prompt_tokens(body, adapter),
            modalities=modalities,
            native_document=native_document,
            model_router_registry=model_router_registry,
        )
    except HTTPException:
        # Target not configured, not visible to this caller, unable to take the
        # request's media, or currently unservable (every provider disabled /
        # circuit open) -- leave the request on its original model rather than
        # failing it.
        return canonical, route, adapter
    body["model"] = new_canonical
    body["max_tokens"] = max(max_tokens, _SMALL_MAXTOK_FLOOR)
    logger.info(
        f"[{request_id}] Rerouted small-budget reasoning call: {canonical} "
        f"(max_tokens={max_tokens}) -> {new_canonical} (max_tokens={body['max_tokens']})"
    )
    return new_canonical, new_route, new_adapter


# --- Inbound header forwarding to upstream ---------------------------------

_FORWARDED_HEADERS = ("anthropic-beta",)


def _extract_forwarded_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Extract allowlisted Anthropic headers from the inbound request to forward upstream.

    *headers* are the request's, looked up as Starlette's ``Headers`` are.

    Only headers in ``_FORWARDED_HEADERS`` are forwarded; auth-related headers
    (``x-api-key``, ``authorization``) are never forwarded because the adapter
    injects its own upstream credentials.
    """
    out: dict[str, str] = {}
    for k in _FORWARDED_HEADERS:
        v = headers.get(k)
        if v:
            out[k] = v
    return out


# --- Reasoning effort -------------------------------------------------------
#
# Claude Code sends its `--effort` choice as `output_config.effort`, the shape
# the Anthropic surface defines. Until this existed the facade did not merely
# fail to forward it -- it did not know the field by name, so the value went out
# with the sanitizer's silent bulk drop and did not even reach the dropped-field
# warning. The knob existed on the CLI, resolved to nothing here, and reported
# nothing: the worst of the three possible behaviours.
#
# Every OpenAI-compatible model that can honour it takes `reasoning_effort`
# instead, and the adapter already forwards that name when the model's
# `supported_params` lists it (openai_compat). What was missing is the
# translation and, more importantly, the domain check: the accepted values are
# per-model (glm-5.3 takes low/high/max and has no medium), so a value this
# model never declared is dropped here, and logged, rather than sent upstream
# to become a 400 nobody can trace back to a CLI flag. One level is lowered
# instead of dropped: `xhigh` becomes `high`, because the model's default may be
# less than either. Both lines are INFO: they are the documented outcome, and a
# client can repeat them on every request.


def _requested_effort(body: dict[str, Any]) -> Any:
    """The level a Messages body asks for: ``output_config.effort``, else ``reasoning_effort``.

    None for an effort beside disabled thinking, which is off (``parse_reasoning``).
    """
    requested = body.get("output_config")
    effort = requested.get("effort") if isinstance(requested, dict) else None
    if effort is None:
        return body.get("reasoning_effort")
    thinking = body.get("thinking")
    off = isinstance(thinking, dict) and thinking.get("type") == "disabled"
    return None if off and effort != "none" else effort


def _undeclared_mapped_effort_level(effort: Any, adapter) -> ReasoningEffortRefused | None:
    """The refusal for *effort* on ``adapter``'s mapped route, else ``None``."""
    contract = effort_contract(getattr(adapter, "config", None))
    if not contract.mapped or effort is None:
        return None
    try:
        translate_effort(contract, effort)
    except ReasoningEffortRefused as refused:
        return refused
    return None


def _undeclared_mapped_effort(body: dict[str, Any], adapter) -> ReasoningEffortRefused | None:
    """The refusal for a level ``adapter``'s mapped route does not declare, else ``None``."""
    return _undeclared_mapped_effort_level(_requested_effort(body), adapter)


def _apply_reasoning_effort(
    body: dict[str, Any], adapter, request_id: str, *, routes: list[Any]
) -> dict[str, str] | None:
    """Translate a requested reasoning effort into the OpenAI parameter.

    Reads ``output_config.effort`` (and a directly-supplied top-level
    ``reasoning_effort``, so both spellings meet the same check). Sets
    ``body["reasoning_effort"]`` when the resolved model both advertises the
    parameter and declares the value; otherwise removes it and logs why.

    An undeclared ``xhigh`` becomes ``high`` when every one of ``routes``, the
    adapters that may serve this request, delivers ``high``. A route with a
    ``reasoning_effort_map`` that lacks it would answer 400 to a request that
    runs today, so there the level is dropped like any other. Returns
    ``{"requested", "sent"}`` for the request log when it lowered the level.

    Postcondition: ``body["reasoning_effort"]`` is either absent or a value this
    model's own registry entry declared -- except on a route with a
    ``reasoning_effort_map``, where any requested level is kept for the adapter
    to translate or refuse (400), never dropped. Called after any reroute, so
    the check runs against the model that will actually serve the request.
    """
    effort = _requested_effort(body)
    body.pop("reasoning_effort", None)
    if effort is None:
        return None

    cfg = getattr(adapter, "config", None)
    contract = effort_contract(cfg)
    model_id = getattr(cfg, "id", "?")
    if contract.mapped:
        # A route with a reasoning_effort_map is strict: the adapter translates
        # a level it declares and refuses any other with a 400, so nothing is
        # dropped here -- except in a heterogeneous RouteWise pool where at
        # least one sibling route does not refuse this effort (so the up-front
        # all-refused check admitted the request), in which case dropping an
        # undeclared level avoids a spurious 400 on a route that runs without it.
        if (
            len(routes) > 1
            and _undeclared_mapped_effort_level(effort, adapter) is not None
            and any(_undeclared_mapped_effort_level(effort, cand) is None for cand in routes)
        ):
            logger.info(
                f"[{request_id}] Dropped reasoning effort {effort!r}: mapped route "
                f"{endpoint_id_for_adapter(adapter)!r} in heterogeneous pool does not declare it"
            )
            return None
        body["reasoning_effort"] = effort
        return None
    if not contract.forwards:
        logger.info(
            f"[{request_id}] Dropped reasoning effort {effort!r}: "
            f"model {model_id!r} does not support reasoning_effort"
        )
        return None
    declared = contract.levels or ()
    if effort in declared:
        body["reasoning_effort"] = effort
        return None
    if effort == "xhigh" and "high" in (model_effort_domain(routes) or ()):
        logger.info(
            f"[{request_id}] Lowered reasoning effort 'xhigh' to 'high': "
            f"model {model_id!r} declares {sorted(declared)}"
        )
        body["reasoning_effort"] = "high"
        return {"requested": "xhigh", "sent": "high"}
    logger.info(
        f"[{request_id}] Dropped reasoning effort {effort!r}: "
        f"model {model_id!r} declares {sorted(declared)}"
    )
    return None


def _sanitize_for_openai_backend(body: dict[str, Any]) -> list[str]:
    """Strip Anthropic-only fields the OpenAI translator can't represent.

    Removes ``cache_control`` from content blocks and pops top-level fields
    (``thinking``, ``top_k``, ``container``, ``output_config``) that have no
    OpenAI equivalent. Also detects unsupported ``metadata`` keys beyond
    ``user_id``.

    ``output_config`` is popped *after* :func:`_apply_reasoning_effort` has had
    its chance at the effort inside it; whatever else the field carried (a
    structured-output ``format``, say) has no representation here and is
    reported as dropped rather than vanishing.

    Returns sorted list of dropped-field names for warning logging.
    """
    dropped: set[str] = set()
    for msg in body.get("messages", []):
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and "cache_control" in block:
                    block.pop("cache_control")
                    dropped.add("cache_control")
    for k in ("thinking", "top_k", "container", "output_config"):
        if k in body:
            body.pop(k)
            dropped.add(k)
    metadata = body.get("metadata") or {}
    extra_meta = set(metadata.keys()) - {"user_id"}
    if extra_meta:
        dropped.add(f"metadata.{','.join(sorted(extra_meta))}")
    return sorted(dropped)


def _count_non_object_tool_inputs(body: dict[str, Any]) -> int:
    """Count tool-use inputs that the OpenAI translator will normalize."""
    count = 0
    for msg in body.get("messages", []):
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and not isinstance(block.get("input", {}), dict)
            ):
                count += 1
    return count


# --- DB logging (fire-and-forget) ------------------------------------------


def _schedule_log_store_task(
    *,
    request_id: str,
    model_id: str,
    provider: str,
    usage: dict[str, Any],
    latency_ms: int,
    status_code: int,
    pricing: dict[str, str],
    metadata: dict[str, Any],
    params: dict[str, Any],
    prompt: list[dict[str, Any]] | str | None = None,
    response: dict[str, Any] | str | None = None,
    request_payload: dict[str, Any] | None = None,
    ttft_ms: int | None = None,
    upstream_cost_usd: float | None = None,
    error: str | None = None,
    operator_error: str | None = None,
    op_store: Any = None,
    user_id: str | None = None,
    completions_logger,
    charge: bool | None = None,
    served_model_id: str | None = None,
) -> None:
    """Schedule a background log store task (fire-and-forget).

    ``served_model_id`` is the model that served the request where ``model_id``
    is another name for it (a catalog alias).

    ``error`` is the user-facing, scrubbed message (also returned to the
    client). ``operator_error`` is the richer operator-facing cause (secrets and
    provider URLs already removed) and is stored in ``metadata.operator_error``
    -- a field no user-facing route returns -- so the real failure cause is
    diagnosable without exposing it to the user.

    ``op_store`` / ``user_id``, when supplied, advance the per-user daily quota
    counter for successful (status 200) requests via
    :func:`serving.spend_ledger.charge`; error rows are logged only.
    ``charge`` overrides that rule for a row whose status does not say whether
    it is billed: a stream the client cut short is billed for what the upstream
    did, whatever status its row is logged with.

    ``usage`` is the upstream Anthropic usage shape with ``input_tokens`` /
    ``output_tokens`` (and optional ``cache_read_input_tokens`` /
    ``cache_creation_input_tokens``). A translated request also carries the
    upstream's own OpenAI-shaped counts under ``OPENAI_USAGE_SINK_KEY``; those
    are logged and billed as reported, exactly as the chat surface would log
    and bill the same upstream usage, so the reasoning count and the reported
    total reach ``api_logs``. To match OpenAI semantics used by the
    rest of the system (admin dashboard, completions logger, downstream
    metrics), ``prompt_tokens`` here is the *total* input including the
    cached subset (input_tokens + cache_read + cache_write). The cached
    subset is also stored in the dedicated ``cache_read_tokens`` /
    ``cache_write_tokens`` columns for separate billing; ``calculate_cost``
    subtracts the cached portion from ``prompt_tokens`` before applying
    ``prompt_price`` so cache is not double-billed.
    """
    if operator_error:
        # Operator-only: stored in metadata, never returned to the user.
        metadata = {**(metadata or {}), "operator_error": operator_error}
    input_tokens = usage_count(usage.get("input_tokens"), field="input_tokens")
    output_tokens = usage_count(usage.get("output_tokens"), field="output_tokens")
    # ``None`` means the upstream reported no cache usage, which is distinct
    # from a reported 0 (a measured miss). Preserve that distinction here so
    # the api_logs ``cache_read_tokens`` / ``cache_write_tokens`` columns stay
    # NULL for an unreported value instead of being persisted as a fabricated
    # 0; :func:`calculate_cost` already coerces ``None`` to 0 for billing.
    cache_read = optional_token_count(usage.get("cache_read_input_tokens"))
    cache_write = optional_token_count(usage.get("cache_creation_input_tokens"))
    prompt_tokens = input_tokens + (cache_read or 0) + (cache_write or 0)
    total_tokens = prompt_tokens + output_tokens
    prompt_for_log: list[dict[str, Any]] | str = prompt if prompt is not None else []

    # OpenAI-shaped usage, shared verbatim by the api_logs row and the quota
    # counter increment below so the logged cost_usd and the billed amount agree.
    # Cache keys are omitted entirely when the provider did not report them, so
    # the columns are stored NULL (unknown) rather than 0 (measured miss).
    usage_for_cost: dict[str, int | None] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": output_tokens,
        "total_tokens": total_tokens,
    }
    if cache_read is not None:
        usage_for_cost["cache_read_tokens"] = cache_read
    if cache_write is not None:
        usage_for_cost["cache_write_tokens"] = cache_write
    openai_usage = usage.get(OPENAI_USAGE_SINK_KEY)
    if isinstance(openai_usage, dict):
        # The translated path: the upstream's own counts. Its total is kept as
        # reported (None stays None) because billing reads it as the evidence of
        # whether completion_tokens already includes reasoning; a total made up
        # here would decide that instead. A reasoning count the upstream did not
        # report is left out, so the column stays NULL (unknown), not 0.
        usage_for_cost = {
            key: value
            for key, value in openai_usage.items()
            if value is not None or key == "total_tokens"
        }

    log_payload: dict[str, Any] = {
        "request_id": request_id,
        "model_id": model_id,
        "served_model_id": served_model_id,
        "provider": provider,
        "prompt": prompt_for_log,
        "response": response,
        "usage": usage_for_cost,
        "latency_ms": latency_ms,
        "status_code": status_code,
        "params": params,
        "metadata": metadata,
        "pricing": pricing,
        "ttft_ms": ttft_ms,
        "error": error,
        "request_payload": request_payload,
    }
    if upstream_cost_usd is not None:
        log_payload["upstream_cost_usd"] = upstream_cost_usd
    # Same bounded, shutdown-drained queue as every other api_logs surface.
    # The quota-authoritative cost increment remains separate below.
    completions_logger.schedule_log(request_id, log_payload)

    # Successful, billed requests must also advance the daily quota counter that
    # verify_api_key enforces; error rows (status != 200) are logged but never
    # billed, matching the chat/embedding paths.
    if charge if charge is not None else status_code == 200:
        charged = spend_ledger.charge(
            op_store, user_id, usage_for_cost, pricing, api_key_id=metadata.get("api_key_id")
        )
        # What this request is charged, for a batch attempt watching it. The
        # increment above is native; the observer contract is USD, so report the
        # USD equivalent of that same charge through the accounting policy.
        # Unknown pricing (no pricing dict) stays unknown; a legitimately zero
        # charge stays zero.
        observe_billing(
            cost_usd=(get_accounting_policy().usd_value(charged) if charged is not None else None),
            usage=usage_for_cost,
            request_id=request_id,
        )


# --- Endpoint health recording ---------------------------------------------


def _is_content_delta(event_type: str, payload: Any) -> bool:
    """Return whether one Anthropic SSE event's parsed ``data`` carries generated content.

    The Anthropic-native equivalent of ``routing.streaming.has_non_empty_content``,
    which the chat path uses as its stream success signal: a delta that actually
    produced text, thinking, or tool-call JSON proves the upstream is generating,
    where ``message_start`` and keepalive pings prove only that it answered.
    """
    if event_type != "content_block_delta" or not isinstance(payload, dict):
        return False
    delta = payload.get("delta")
    if not isinstance(delta, dict):
        return False
    return any(delta.get(key) for key in ("text", "thinking", "partial_json"))


def _is_message_end(event_type: str, payload: Any) -> bool:
    """Return whether one Anthropic SSE event's parsed ``data`` says that the message is complete.

    ``message_stop`` does, and so does a stop reason: a compatible server may
    close the body after it.
    """
    if not isinstance(payload, dict):
        return False
    if "message_stop" in (event_type, payload.get("type")):
        return True
    delta = payload.get("delta")
    return isinstance(delta, dict) and bool(delta.get("stop_reason"))


# --- Anthropic SSE accumulator ---------------------------------------------


class _Fragments(StreamText):
    """One streamed string field of a block, built up until the block finalizes.

    A block's ``text``, ``thinking`` and ``_partial_json`` arrive one delta at a
    time. Rebuilding the dict item's string per delta copied all of it on every
    token -- quadratic in the block, seconds of event loop for a long answer.
    The field is kept here instead (see :class:`~serving.stream.StreamText`)
    and read once, by :func:`_finalize_block`. A type of its own, so it is
    never mistaken for a value an upstream sent.
    """

    __slots__ = ()


def _append_fragment(block: dict, key: str, piece: Any) -> None:
    """Append ``piece`` to the string ``block[key]`` builds, without copying it.

    Raises ``TypeError`` for what adding it to the string raised before -- a
    piece or a starting value that is not a string -- which drops the event.
    """
    if not isinstance(piece, str):
        raise TypeError(f"{key} delta is {type(piece).__name__}, not str")
    current = block.get(key, "")
    if isinstance(current, _Fragments):
        current.append(piece)
    elif isinstance(current, str):
        fragments = _Fragments(current)
        fragments.append(piece)
        block[key] = fragments
    else:
        raise TypeError(f"{key} is {type(current).__name__}, not str")


def _apply_sse_payload(acc: dict | None, event_type: str, payload: Any) -> dict | None:
    """Update *acc* in place with one Anthropic SSE event's parsed ``data``; return it.

    Best-effort: an event of an unexpected shape is ignored, so streaming
    logging never affects the forwarded client stream. String fields are kept in
    :class:`_Fragments` until the block finalizes; read the accumulator through
    :func:`_finalize_response_acc`.
    """
    if event_type in ("ping", "message_stop", "error", ""):
        return acc
    if not isinstance(payload, dict):
        return acc

    try:
        if event_type == "message_start":
            msg = payload.get("message") or {}
            if not isinstance(msg, dict):
                return acc
            return {
                "id": msg.get("id"),
                "type": "message",
                "role": msg.get("role", "assistant"),
                "model": msg.get("model"),
                "content": list(msg.get("content") or []),
                "stop_reason": msg.get("stop_reason"),
                "stop_sequence": msg.get("stop_sequence"),
                "usage": dict(msg.get("usage") or {}),
            }

        if acc is None:
            return acc

        if event_type == "content_block_start":
            idx = payload.get("index")
            block_in = payload.get("content_block")
            if not isinstance(idx, int) or not isinstance(block_in, dict):
                return acc
            # Range, not just type. A negative index skips the grow loop below
            # and then writes through `content[idx]`, silently replacing a block
            # from the end; an absurd positive one grows the list to match it.
            # Dropping the block degrades one part of the message, which is what
            # the rest of this accumulator already does with malformed input.
            if not 0 <= idx < _MAX_CONTENT_BLOCKS:
                logger.warning(
                    f"Dropping content_block_start with out-of-range index {idx} "
                    f"(limit {_MAX_CONTENT_BLOCKS})"
                )
                return acc
            block = dict(block_in)
            if block.get("type") == "text":
                block.setdefault("text", "")
            elif block.get("type") == "tool_use":
                block.setdefault("input", {})
                block["_partial_json"] = ""
            content = acc["content"]
            while len(content) <= idx:
                content.append(None)
            content[idx] = block

        elif event_type == "content_block_delta":
            idx = payload.get("index")
            delta = payload.get("delta") or {}
            if not isinstance(idx, int) or not isinstance(delta, dict):
                return acc
            content = acc["content"]
            if 0 <= idx < len(content) and isinstance(content[idx], dict):
                block = content[idx]
                dtype = delta.get("type")
                if dtype == "text_delta":
                    _append_fragment(block, "text", delta.get("text") or "")
                elif dtype == "input_json_delta":
                    _append_fragment(block, "_partial_json", delta.get("partial_json") or "")
                elif dtype == "thinking_delta":
                    _append_fragment(block, "thinking", delta.get("thinking") or "")

        elif event_type == "content_block_stop":
            idx = payload.get("index")
            if not isinstance(idx, int):
                return acc
            content = acc["content"]
            if 0 <= idx < len(content) and isinstance(content[idx], dict):
                _finalize_block(content[idx])

        elif event_type == "message_delta":
            delta = payload.get("delta") or {}
            if isinstance(delta, dict):
                if "stop_reason" in delta:
                    acc["stop_reason"] = delta["stop_reason"]
                if "stop_sequence" in delta:
                    acc["stop_sequence"] = delta["stop_sequence"]
            extra_usage = payload.get("usage") or {}
            if isinstance(extra_usage, dict):
                # The prompt's counts too, from a server that did not know them
                # at message_start. Counts are cumulative, so a later 0 or null
                # never replaces an earlier count.
                for k in (
                    "input_tokens",
                    "output_tokens",
                    "cache_read_input_tokens",
                    "cache_creation_input_tokens",
                ):
                    count = optional_token_count(extra_usage.get(k))
                    if count or (count == 0 and k not in acc["usage"]):
                        acc["usage"][k] = count
    except Exception:
        # Logging must never disrupt the forwarded stream; drop this event.
        pass

    return acc


def _finalize_block(block: dict) -> None:
    """Read streamed fields, resolve a tool_use block's partial JSON, drop sentinel keys."""
    for key in ("text", "thinking", "_partial_json"):
        value = block.get(key)
        if isinstance(value, _Fragments):
            block[key] = value.text
    if block.get("type") == "tool_use" and "_partial_json" in block:
        raw = block.pop("_partial_json")
        try:
            block["input"] = json.loads(raw) if raw else block.get("input") or {}
        except (json.JSONDecodeError, ValueError, RecursionError):
            if raw:
                block["input"] = raw  # type: ignore[assignment]


def _finalize_response_acc(acc: dict | None) -> dict | None:
    """Normalize the accumulator for persistence: finalize partial blocks, drop sentinels."""
    if not isinstance(acc, dict):
        return acc
    for block in acc.get("content") or []:
        if isinstance(block, dict):
            _finalize_block(block)
    return acc


# Above this many characters, estimate with a cheap char heuristic instead of
# tiktoken. Usage recovery runs in the streaming teardown path; coding agents
# send very large contexts, and a full tiktoken encode of hundreds of KB would
# block the event loop. ~400K chars is well past any real prompt's token cap.
_ESTIMATE_CHAR_CAP = 400_000


def _bounded_text_tokens(text: str) -> int:
    """:func:`estimate_text_tokens` with a size cap for the teardown path."""
    if len(text) > _ESTIMATE_CHAR_CAP:
        return max(1, len(text) // 4)
    return estimate_text_tokens(text)


def _estimate_request_input_tokens(request_payload: dict[str, Any] | None) -> int:
    """Estimate prompt tokens from a stored Anthropic request payload.

    Folds the top-level ``system`` prompt into the message list (Anthropic keeps
    it separate from ``messages``) and adds a coarse estimate for tool schemas,
    since coding agents send large tool definitions. Used only as a fallback
    when the upstream never reported usage (see :func:`_resolve_stream_usage`).

    Runs on the event loop as the stream is torn down -- a client leaving
    mid-prefill is an ordinary turn of a coding agent -- so it tokenizes at most
    :data:`~serving.utils.tokens.INLINE_ESTIMATE_MAX_CHARS` characters: exact
    for a prompt within that, sampled within a few percent beyond it.
    """
    if not isinstance(request_payload, dict):
        return 0
    messages = request_payload.get("messages")
    est_messages: list[dict[str, Any]] = list(messages) if isinstance(messages, list) else []
    system = request_payload.get("system")
    if system:
        # ``system`` is a string or a list of content blocks; both shapes are
        # handled by the content estimator via a synthetic system message.
        est_messages = [{"role": "system", "content": system}, *est_messages]
    tool_texts: tuple[str, ...] = ()
    tools = request_payload.get("tools")
    if isinstance(tools, list) and tools:
        with contextlib.suppress(TypeError, ValueError):
            tool_texts = (json.dumps(tools, ensure_ascii=False),)
    # Multimodal-safe: image/audio blocks are flat-counted, never tokenized as
    # base64 text.
    return estimate_prompt_tokens_bounded(
        est_messages, extra_texts=(*tool_texts, *tool_and_reasoning_texts(messages))
    )


def _accumulated_output_text(response_acc: dict | None, *, thinking: bool = True) -> str:
    """Concatenate assistant text, thinking and tool calls from the accumulated response.

    Used for an output-token estimate when the upstream omitted usage. Expects a
    finalized accumulator (tool_use ``input`` already resolved). A tool call
    counts its name as well as its arguments, as the chat surface counts it:
    the model generated both, and a call with no arguments is still an answer.
    Thinking text is left out when *thinking* is false.
    """
    if not isinstance(response_acc, dict):
        return ""
    parts: list[str] = []
    for block in response_acc.get("content") or []:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
        elif btype == "thinking" and thinking and isinstance(block.get("thinking"), str):
            parts.append(block["thinking"])
        elif btype == "tool_use":
            name = block.get("name")
            if isinstance(name, str):
                parts.append(name)
            inp = block.get("input")
            if isinstance(inp, str):
                parts.append(inp)
            elif inp:
                with contextlib.suppress(TypeError, ValueError):
                    parts.append(json.dumps(inp, ensure_ascii=False))
    return "".join(parts)


def _relayed_output(response_acc: dict | None) -> bool:
    """Whether the stream relayed anything generated: text, thinking text or a tool call.

    A tool call counts from the block that opens it, before any argument has
    arrived: its name alone can be the answer (one tool per choice).
    """
    if not isinstance(response_acc, dict):
        return False
    return any(
        isinstance(block, dict) and block.get("type") == "tool_use"
        for block in response_acc.get("content") or []
    ) or bool(_accumulated_output_text(response_acc))


#: Anthropic's counts of a prompt. They are disjoint: what was read from or
#: written to the cache is not in ``input_tokens``.
_PROMPT_COUNTS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


def _anthropic_prompt_counts(usage: dict[str, Any]) -> dict[str, int]:
    """The prompt's counts in an OpenAI-shaped *usage*, as :data:`_PROMPT_COUNTS`."""
    record = openai_usage_record(usage)
    cache_read = record.get("cache_read_tokens")
    cache_write = record.get("cache_write_tokens")
    counts = {
        "input_tokens": max(0, record["prompt_tokens"] - (cache_read or 0) - (cache_write or 0)),
        "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_write,
    }
    return {key: count for key, count in counts.items() if count is not None}


def _resolve_stream_usage(
    request_usage: dict[str, Any],
    response_acc: dict | None,
    request_payload: dict[str, Any] | None,
    *,
    output_floor: int = 0,
    withheld_text: str = "",
    reported_prompt: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Resolve the usage to log for a streaming request, recovering lost counts.

    When the upstream stream is cut short before the adapter flushes
    ``usage_sink``, the counts are recovered from the forwarded stream or
    estimated rather than logged as zero.

    On a normal completion the adapter populates ``request_usage`` (input +
    output) at end of stream, so it is used verbatim. But when the client
    disconnects mid-stream -- common with coding agents that abort slow requests
    -- ``usage_sink`` is never flushed and ``request_usage`` stays all zero,
    which previously logged 0 input / 0 output even though a prompt was sent and
    tokens may already have been produced.

    Recovery, applied only when ``request_usage`` is empty:
      1. Real partial input/cache usage observed on the forwarded stream
         (``response_acc``'s ``message_start`` -- the native passthrough
         captures these even mid-stream). Not the estimate a translated
         stream seeded message_start with, which the adapter declares under
         ``INPUT_SEED_SINK_KEY``: that is a guess, not a count. Its adapter
         may have read the count, though: *reported_prompt*, OpenAI-shaped
         (``dispatch_watch.report_usage``).
      2. Estimate input tokens from the request payload (messages, system and
         tool definitions).
      3. Output: the larger of any observed count and an estimate from the
         accumulated assistant content and *withheld_text* (generated text a
         processor kept from the client, ``DispatchRecord.withheld_output``),
         and at least *output_floor*: the floor a stream cut off after
         reasoning it did not show is billed (:func:`_hidden_reasoning_floor`),
         0 for any other.

    Returns ``(usage, estimated)`` where ``usage`` is the Anthropic-shaped dict
    and ``estimated`` is True when any field was filled by estimation.
    """
    base: dict[str, Any] = {
        "input_tokens": int(request_usage.get("input_tokens", 0) or 0),
        "output_tokens": int(request_usage.get("output_tokens", 0) or 0),
    }
    for key in ("cache_read_input_tokens", "cache_creation_input_tokens"):
        value = optional_token_count(request_usage.get(key))
        if value is not None:
            base[key] = value
    openai_usage = request_usage.get(OPENAI_USAGE_SINK_KEY)
    if isinstance(openai_usage, dict):
        # Reported by the upstream, so the adapter flushed it: never estimated.
        base[OPENAI_USAGE_SINK_KEY] = dict(openai_usage)
        return base, False
    # Adapter flushed real usage (normal completion) -> trust it as-is.
    if base["input_tokens"] or base["output_tokens"]:
        return base, False

    estimated = False

    # 1. Real partial input/cache usage captured from the forwarded SSE. The
    #    native passthrough fills message_start.input_tokens (and cache counts)
    #    mid-stream; its output_tokens is only a placeholder, handled in step 3.
    #    A translated stream's message_start carries the adapter's seed
    #    instead, unless the upstream reported usage before it: an estimate
    #    made before the upstream was asked. It goes to step 2, which bills the
    #    tool definitions too, as a stream cut before message_start is billed.
    seed = request_usage.get(INPUT_SEED_SINK_KEY)
    acc_usage = response_acc.get("usage") if isinstance(response_acc, dict) else None
    if isinstance(acc_usage, dict):
        for key in _PROMPT_COUNTS:
            value = acc_usage.get(key)
            if key == "input_tokens":
                if (
                    isinstance(value, int)
                    and not isinstance(value, bool)
                    and value > 0
                    and value != seed
                ):
                    base[key] = value
            else:
                cache_count = optional_token_count(value)
                if cache_count is not None:
                    base[key] = cache_count
    if reported_prompt:
        base.update(_anthropic_prompt_counts(reported_prompt))

    # 2. Estimate input from the request when still unknown (translator path, or
    #    a disconnect before message_start was forwarded). A prompt read whole
    #    from the cache is known: it has 0 input tokens.
    if not any(base.get(key) for key in _PROMPT_COUNTS):
        est_in = _estimate_request_input_tokens(request_payload)
        if est_in > 0:
            base["input_tokens"] = est_in
            estimated = True

    # 3. Output tokens. message_start carries only a placeholder count (e.g. 1);
    #    the real total arrives in the terminal message_delta, which never fires
    #    on a mid-stream disconnect. Take the larger of any observed count and an
    #    estimate from the accumulated content, so a long partial response is not
    #    logged as ~1 output token.
    observed_output = 0
    if isinstance(acc_usage, dict):
        value = acc_usage.get("output_tokens")
        if isinstance(value, int) and value > 0:
            observed_output = value
    est_out = max(
        _bounded_text_tokens(_accumulated_output_text(response_acc) + withheld_text),
        output_floor,
    )
    base["output_tokens"] = max(observed_output, est_out)
    if est_out > observed_output:
        estimated = True

    return base, estimated


def _hidden_reasoning_floor(response_acc: dict | None, dispatch: DispatchRecord) -> OutputFloor:
    """The least output a stream cut off before its usage is billed, when it reasoned out of sight.

    Anthropic bills thinking as output whether its text is omitted or
    summarized, and counts it only in the terminal ``message_delta``; an
    OpenAI-compatible upstream that reasons, asked or by default
    (``hides_reasoning``), counts what it reasoned only in its final usage. A
    stream cut off after part of the answer would otherwise be billed for its
    relayed text alone. The adapter that read such reasoning reports it with
    the most output its request let the upstream generate, as sent: the
    ``max_tokens`` the native passthrough forwarded as the client wrote it, the
    one a translated route sent after clamping it, or the route's
    ``max_output_length`` when it sent none. Never a field of the client's body
    that no upstream saw. Once anything generated -- answer, tool call or
    thinking summary -- was relayed, the floor is that cap or, when less, what
    the relayed attempt can have generated since it was sent at
    ``HIDDEN_REASONING_TOKENS_PER_SECOND`` (``DispatchRecord.output_floor``);
    :data:`NO_FLOOR` before then, and when no adapter reported hidden reasoning.
    """
    if not _relayed_output(response_acc):
        return NO_FLOOR
    return dispatch.output_floor(hidden_reasoning_rate())


def _with_reported_usage(
    request_usage: dict[str, Any],
    reported: dict[str, Any] | None,
    response_acc: dict | None,
    *,
    withheld_text: str = "",
) -> tuple[dict[str, Any], bool]:
    """*request_usage*, or the usage an adapter reported mid-stream when it flushed none.

    A translated stream's adapter flushes the upstream's usage into the sink
    only once the upstream finished. One that read the usage as it arrived
    (``dispatch_watch.report_usage``: Gemini's usage metadata) has the counts so
    far for a stream cut off before then. They are the upstream's, but its
    completion count can trail what the stream relayed, or be missing, so the
    completion is at least an estimate of the relayed output
    (``token_utils.with_completion_at_least``): text and tool calls, and
    thinking text and *withheld_text* (generated text a processor kept from
    the client) unless a reasoning count was reported, which counts them.
    Returns the usage and whether that estimate raised it.
    """
    if (
        not reported
        or OPENAI_USAGE_SINK_KEY in request_usage
        or request_usage.get("input_tokens")
        or request_usage.get("output_tokens")
    ):
        return request_usage, False
    record = openai_usage_record(reported)
    reasoning_counted = bool(record.get("reasoning_tokens"))
    relayed = _accumulated_output_text(response_acc, thinking=not reasoning_counted)
    if not reasoning_counted:
        relayed += withheld_text
    record, raised = with_completion_at_least(record, _bounded_text_tokens(relayed))
    return {**request_usage, OPENAI_USAGE_SINK_KEY: record}, raised


def _resolve_messages_log_routing(
    *,
    base_metadata: dict[str, Any],
    raw_routing: Any,
    fallback_adapter: Any,
    router_exec: Any,
    canonical: str,
    request_id: str,
    router_dispatched: bool,
) -> tuple[str, dict[str, str], dict[str, Any], float | None, RoutingInfo | None]:
    """Resolve ``(provider, pricing, metadata, upstream_cost_usd, routing_info)`` for logging."""
    if isinstance(raw_routing, dict) and raw_routing:
        routing_info = merge_adapter_routing(
            RoutingInfo(request_id=request_id, model=canonical),
            raw_routing,
        )
        provider = routing_info.provider or (
            fallback_adapter.config.provider
            if not router_dispatched and fallback_adapter is not None
            else "router"
        )
        pricing: dict[str, str] | None = None
        embedded_pricing = raw_routing.get("pricing")
        if isinstance(embedded_pricing, dict):
            pricing = embedded_pricing
        else:
            route_cfg = getattr(router_exec, "routes", {}).get(canonical)
            if route_cfg is not None and routing_info.endpoint_id:
                for cand_adapter, _weight in route_cfg.adapters:
                    if endpoint_id_for_adapter(cand_adapter) == routing_info.endpoint_id:
                        pricing = effective_pricing(cand_adapter.config)
                        break
            if pricing is None and not router_dispatched and fallback_adapter is not None:
                pricing = effective_pricing(fallback_adapter.config)
        raw_cost = raw_routing.get("upstream_cost_usd")
        upstream_cost_usd = (
            float(raw_cost)
            if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool)
            else None
        )
        merged_metadata = {
            **base_metadata,
            **json_safe({k: v for k, v in raw_routing.items() if k != "upstream_cost_usd"}),
        }
        return provider, pricing or {}, merged_metadata, upstream_cost_usd, routing_info

    if router_dispatched:
        stripped_metadata = {k: v for k, v in base_metadata.items() if k != "endpoint_id"}
        return "router", {}, stripped_metadata, None, None
    return (
        fallback_adapter.config.provider,
        effective_pricing(fallback_adapter.config) or {},
        base_metadata,
        None,
        None,
    )


def _record_messages_routewise_observation(
    *,
    completions_logger: Any,
    routewise_router: RouteWiseRouter,
    canonical: str,
    routing: RoutingInfo | dict[str, Any] | None,
    request_id: str,
    ttft_ms: int | None,
    total_latency_ms: float,
    usage_source: dict[str, Any] | None,
    success: bool,
    exc: BaseException | None = None,
) -> None:
    """Forward a ``/v1/messages`` outcome to ``RouteWiseRouter.record_observation``."""
    if completions_logger is None:
        return
    prompt_tokens = 0
    completion_tokens = 0
    cached_tokens: int | None = None
    if isinstance(usage_source, dict):
        openai_usage = usage_source.get(OPENAI_USAGE_SINK_KEY)
        if isinstance(openai_usage, dict):
            prompt_tokens = int(openai_usage.get("prompt_tokens", 0) or 0)
            completion_tokens = int(openai_usage.get("completion_tokens", 0) or 0)
            cached_tokens = optional_token_count(openai_usage.get("cache_read_tokens"))
        else:
            input_toks = int(usage_source.get("input_tokens", 0) or 0)
            cache_read = optional_token_count(usage_source.get("cache_read_input_tokens"))
            cache_write = optional_token_count(usage_source.get("cache_creation_input_tokens"))
            prompt_tokens = input_toks + (cache_read or 0) + (cache_write or 0)
            completion_tokens = int(usage_source.get("output_tokens", 0) or 0)
            cached_tokens = cache_read
    try:
        completions_logger.record_routing_observation(
            routewise_router,
            canonical,
            routing,
            request_id=request_id,
            ttft_ms=float(ttft_ms) if ttft_ms is not None else None,
            total_latency_ms=total_latency_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            success=success,
            cached_tokens=cached_tokens,
            status_code=http_status_of(exc) if exc is not None else None,
            uncharged=is_uncharged_failure(exc) if exc is not None else False,
        )
    except Exception:
        logger.exception(
            "record_routing_observation failed on /v1/messages; continuing without aborting log"
        )


def _log_failure(
    log_store,
    *,
    request_id: str,
    canonical: str,
    metadata: dict[str, Any],
    params_for_log: dict[str, Any],
    messages_for_log,
    request_payload_for_log: dict[str, Any] | None,
    start: float,
    status_code: int,
    error_message: str,
    operator_error: str,
    completions_logger,
    provider: str,
    pricing: dict[str, str],
    served_model_id: str | None,
) -> None:
    latency_ms = int((time.time() - start) * 1000)
    if log_store:
        _schedule_log_store_task(
            request_id=request_id,
            model_id=canonical,
            served_model_id=served_model_id,
            provider=provider,
            usage={},
            latency_ms=latency_ms,
            status_code=status_code,
            pricing=pricing,
            metadata=metadata,
            params=params_for_log,
            prompt=messages_for_log,
            response=None,
            error=error_message,
            request_payload=request_payload_for_log,
            operator_error=operator_error,
            completions_logger=completions_logger,
        )


def _finalize_cancelled_message(
    *,
    sent: bool,
    timed_out: bool,
    adapter,
    canonical: str,
    request_id: str,
    request_payload: dict[str, Any] | None,
    messages_for_log,
    metadata: dict[str, Any],
    params_for_log: dict[str, Any],
    start: float,
    log_store,
    op_store: Any,
    user_id: str | None,
    completions_logger=None,
    provider_override: str | None = None,
    pricing_override: dict[str, str] | None = None,
    served_model_id: str | None = None,
) -> None:
    """Bill and log a non-streaming request a cancellation cut off before it answered.

    The gateway's own deadline (504) or the client leaving (499). The upstream
    goes on with what it was sent, so once the request left the gateway
    (*sent*, ``DispatchRecord``) it is billed as an interrupted stream is: its
    input estimated from the request -- messages, system prompt and tool
    definitions (:func:`_estimate_request_input_tokens`) -- and no output, with
    ``metadata.usage_estimated``. Before that the upstream never saw it, and it
    is logged unbilled. Billed whether or not there is a log store: that is
    noise, not money.

    Must not suspend, and never raises: it runs while the request task is being
    cancelled.
    """
    if timed_out:
        status_code, terminal_state = 504, "request_timeout"
        error_text = "Request cancelled: gateway request timeout exceeded"
    else:
        status_code, terminal_state = 499, "client_disconnect"
        error_text = "Client disconnected before the response was ready"
    usage: dict[str, Any] = {}
    log_metadata: dict[str, Any] = {**metadata, "terminal_state": terminal_state}
    pricing: dict[str, str] = {}
    try:
        pricing = (
            pricing_override
            if pricing_override is not None
            else (effective_pricing(adapter.config) or {})
        )
        if sent:
            input_tokens = _estimate_request_input_tokens(request_payload)
            usage = {"input_tokens": input_tokens, "output_tokens": 0}
            log_metadata["usage_estimated"] = True
            spend_ledger.charge(
                op_store,
                user_id,
                {
                    "prompt_tokens": input_tokens,
                    "completion_tokens": 0,
                    "total_tokens": input_tokens,
                },
                pricing,
                api_key_id=metadata.get("api_key_id"),
            )
    except Exception:
        logger.exception(f"[{request_id}] Billing a cancelled request failed")
    if not log_store:
        return
    try:
        _schedule_log_store_task(
            request_id=request_id,
            model_id=canonical,
            served_model_id=served_model_id,
            provider=provider_override
            if provider_override is not None
            else adapter.config.provider,
            usage=usage,
            latency_ms=int((time.time() - start) * 1000),
            status_code=status_code,
            pricing=pricing,
            metadata=log_metadata,
            params=params_for_log,
            prompt=messages_for_log,
            response=None,
            error=error_text,
            request_payload=request_payload,
            completions_logger=completions_logger,
        )
    except Exception:
        logger.exception(f"[{request_id}] Logging a cancelled request failed")


_SSE_MAX_FRAME_CHARS = MAX_FRAME_CHARS


class _MessagesSSEParser:
    """Incremental SSE framing for ``/v1/messages`` stream accounting.

    Delegates framing and oversized-frame recovery to the shared linear-time
    :class:`SSEParser` in ``discard`` mode so batched chunks, split CRLF/UTF-8
    sequences and large frames (such as buffered tool-call arguments past
    64 KiB) are parsed cleanly while keeping accounting best-effort.
    """

    __slots__ = ("_max_frame_chars", "_oversized_logged", "_parser")

    def __init__(self, *, max_frame_chars: int = _SSE_MAX_FRAME_CHARS) -> None:
        self._max_frame_chars = max_frame_chars
        self._oversized_logged = False
        self._parser = SSEParser(
            max_frame_chars=max_frame_chars,
            on_frame_too_large="discard",
        )

    def feed(self, raw: bytes) -> list[tuple[str, str]]:
        """Feed *raw* bytes and return complete ``(event_type, data)`` pairs."""
        messages = self._parser.feed(raw)
        if self._parser.oversized_frames_dropped and not self._oversized_logged:
            self._oversized_logged = True
            logger.warning(
                "Messages SSE accounting frame exceeded %d chars without ending; "
                "dropping oversized partial frame",
                self._max_frame_chars,
            )
        return self._to_events(messages)

    def resolve_trailing_cr(self) -> list[tuple[str, str]]:
        """Resolve a held trailing CR as a line end and return any completed event."""
        return self._to_events(self._parser.resolve_trailing_cr())

    def flush(self) -> list[tuple[str, str]]:
        """Flush any unterminated trailing event on a clean end of body."""
        if self._parser.has_incomplete_utf8:
            # The stream ended mid-multibyte UTF-8 sequence, so the trailing
            # frame on the wire is genuinely truncated and must not be credited
            # or terminated as a complete event.
            self._parser.flush()
            return []
        return self._to_events(self._parser.flush())

    @staticmethod
    def _to_events(messages: list[SSEMessage] | tuple[SSEMessage, ...]) -> list[tuple[str, str]]:
        events: list[tuple[str, str]] = []
        for message in messages:
            data = message.data
            if not data:
                continue
            event_type = message.event.strip() if message.event else ""
            if "\n" in data:
                data = "\n".join(line.strip() for line in data.split("\n"))
            else:
                data = data.rstrip()
            events.append((event_type, data))
        return events


def _shape_error(body: dict[str, Any]) -> str | None:
    """Name a field whose JSON type the dispatch cannot take, or return None.

    Preparing the dispatch reads ``messages`` as a list of objects and
    ``metadata`` as an object, after the endpoint's dispatch claim is taken.
    Anything else raised ``AttributeError`` there: a 500 for the client's
    mistake, and on a half-open endpoint a probe claim held until it timed out.
    Checked with the required fields instead, so it is a 400 before any claim.

    The adapter clamps ``max_tokens``, ``temperature`` and ``top_p`` with
    ``min()``/``max()`` and reads each entry of a non-empty ``tools`` as an
    object, also after the claim. A value of another JSON type raised there,
    and that failure was counted by the endpoint's circuit breaker: three such
    requests from one caller opened it for every user of the model. Only what
    raised is refused; an empty ``tools`` was skipped, and still is.

    The same went for a text block whose ``text`` is not a string, in a message
    or in ``system``: the translation for an OpenAI-backed route joins those
    values into one string (``_text_block_problem``). The translation now
    answers anything it cannot read as a 400 the breaker exempts
    (``UntranslatableRequest``), but a stream is committed by then and could
    only say so in-band, so the shape it was seen with is refused here.

    ``model`` is looked up as a name before any of this, so another type raised
    there. The token count reads the same fields and asks here too: what
    ``/v1/messages`` refuses, it does not count.
    """
    model = body.get("model")
    if model is not None and not isinstance(model, str):
        return "Invalid field: model must be a string"
    messages = body.get("messages")
    if not isinstance(messages, list):
        return "Invalid field: messages must be an array"
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            return f"Invalid field: messages[{index}] must be an object"
        if problem := _text_block_problem(message.get("content"), f"messages[{index}].content"):
            return problem
    if problem := _text_block_problem(body.get("system"), "system"):
        return problem
    metadata = body.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        return "Invalid field: metadata must be an object"
    for name in ("max_tokens", "temperature", "top_p"):
        value = body.get(name)
        if value is not None and not isinstance(value, (int, float)):
            return f"Invalid field: {name} must be a number"
    tools = body.get("tools")
    if tools:
        if not isinstance(tools, list):
            return "Invalid field: tools must be an array"
        for index, tool in enumerate(tools):
            if not isinstance(tool, dict):
                return f"Invalid field: tools[{index}] must be an object"
    return None


def _text_block_problem(blocks: Any, where: str) -> str | None:
    """Name a text block in ``blocks`` whose ``text`` the translation cannot join, or None.

    The translation joins the ``text`` of a list's text blocks into one string
    and drops an empty value first, so what raised is a non-empty value that is
    not a string; nothing else is refused (see :func:`_shape_error`).
    """
    if not isinstance(blocks, list):
        return None
    for index, block in enumerate(blocks):
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if text and not isinstance(text, str):
                return f"Invalid field: {where}[{index}].text must be a string"
    return None


def _unreadable_document_message(model_id: str) -> str:
    """The 400 for a document an OpenAI-compatible model has no text of."""
    return (
        f"Model '{model_id}' reads documents as text only, not from a PDF, URL or file source: "
        "send the document's text instead"
    )


#: The answer to a body nested too deeply to copy (:func:`_copy_of`).
_NESTED_TOO_DEEPLY = "Request body is nested too deeply"


def _copy_of(body: dict[str, Any]) -> dict[str, Any] | None:
    """Return a copy of *body*'s objects and arrays, or None when it is nested too deeply.

    Dispatch may rewrite a body's objects and arrays in place; its text and
    numbers cannot change, so the copy shares them with *body*, as
    ``copy.deepcopy`` did, and a body of long text costs it only its
    containers. Each container is copied in C (``dict``, ``list``) by a walk
    that keeps its own stacks, as
    :func:`~serving.batch.admission.nests_too_deeply` does: unlike
    ``copy.deepcopy``, it does not recurse, call itself for every string and
    number, or keep a memo of everything it copied. A body nested more than
    :data:`~serving.batch.admission.MAX_JSON_DEPTH` levels is not copied, as
    the batch path refuses one at admission, and the caller answers None with
    a 400.

    The garbage collector is paused while the walk runs. The copy makes no
    reference cycle, so a collection could free nothing it made, and the
    collections its containers set off would cost several times the copy: at
    the value bound, 0.4 s of CPU for a body of lists nested fifty deep
    instead of 0.15 s, the young collections it leaves for later included.
    """
    collecting = gc.isenabled()
    gc.disable()
    try:
        return _copied_containers(body)
    finally:
        if collecting:
            gc.enable()


def _copied_containers(body: dict[str, Any]) -> dict[str, Any] | None:
    """The walk of :func:`_copy_of`, which pauses the collector for it."""
    root = dict(body)
    containers: list[Any] = [root]
    depths = [1]
    while containers:
        container = containers.pop()
        depth = depths.pop()
        children = container.items() if isinstance(container, dict) else enumerate(container)
        for place, child in children:
            if isinstance(child, dict):
                child = dict(child)
            elif isinstance(child, list):
                child = list(child)
            else:
                continue
            if depth >= MAX_JSON_DEPTH:
                return None
            # A value replaced in place: the container keeps its size.
            container[place] = child
            containers.append(child)
            depths.append(depth + 1)
    return root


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
    router_exec = services.router
    log_store = services.log_store
    op_store = services.op_store
    model_visibility_resolver = services.visibility
    completions_logger = services.completions_logger

    bound_bundle = execution.bundle
    effective_router_exec = execution.effective_router_exec
    model_router_registry = getattr(services.app_services, "model_router_registry", None)

    # A small-call rebind changes the model and budget, not the input blocks.
    input_modalities = message_modalities(body)
    native_document = has_unreadable_document(body) if input_modalities else None
    reasoning = _MessageReasoning()
    use_lab = constraints.batch_routes_only and (
        bound_bundle.strategy == "fixed"
        and type(bound_bundle.router) is type(effective_router_exec)
        if bound_bundle is not None
        else batch_lab_routes(
            effective_router_exec,
            model_router_registry,
            resolve_anthropic_alias(model_id),
        )
    )

    def _reasoning_scope(route):
        reasoning.select(
            route,
            body,
            intent,
            batch=constraints.batch_routes_only,
            existing=batch_endpoint_scope(
                effective_router_exec, resolve_anthropic_alias(model_id), lab_routes=use_lab
            )
            if constraints.batch_routes_only
            else None,
        )
        if services.dispatch is not None and reasoning.resolved is not None:
            reasoning.resolved, reasoning.scope = services.dispatch.bind_reasoning(
                reasoning.resolved, input_modalities
            )
        return reasoning.scope

    try:
        canonical, _route, adapter = await _resolve(
            model_id,
            effective_router_exec,
            user_ctx,
            model_visibility_resolver,
            # Sized before dispatch rewrites the body, which only strips
            # Anthropic-only fields from it, and only when the model's offload
            # route has a max input to hold it to.
            size_prompt=lambda adapter: _prompt_tokens(body, adapter),
            requirement=constraints.adapter_requirement,
            batch_routes_only=constraints.batch_routes_only,
            # A batch item's lab routes, for a model the shared FixedRouter
            # routes (serving.config.batch_routes).
            lab_routes=use_lab,
            reasoning_scope_for=_reasoning_scope,
            dispatch=services.dispatch,
            effective_required_role=execution.effective_required_role,
            execution=execution,
            modalities=input_modalities,
            native_document=bool(native_document),
            model_router_registry=model_router_registry,
        )
    except (HTTPException, ReasoningRefusal) as exc:
        if isinstance(exc, ReasoningRefusal):
            return _messages_error(exc.status, f"{exc.code}: {exc}")
        if isinstance(exc.__cause__, BatchRoutesPaused):
            # Not an answer for the caller: the batch worker gives the item
            # back to wait for a lab machine (serving.batch.dispatch).
            raise
        if carry is not None:
            # A second pass: the first one logs the failure (_SpillCarry).
            return _messages_error(exc.status_code, safe_detail_text(exc.detail, exc.status_code))
        _log_rejection(  # its row is written after the 4xx is sent
            ctx,
            services,
            status_code=exc.status_code,
            error_code=(
                NOT_A_CHAT_MODEL
                if isinstance(exc.__cause__, NotAChatModel)
                else "unsupported_modality"
                if isinstance(exc.__cause__, UnsupportedInputModalityError)
                else "invalid_request"
                if isinstance(exc.__cause__, UntranslatableRequest)
                else {404: "model_not_found"}.get(exc.status_code, "no_provider_available")
            ),
            reason=str(exc.detail),
            # The full context, not a {user_id, role} projection: the
            # rejection log's probe-trust check also reads
            # ``authenticated`` and the agent-grant fields, and a slimmed
            # dict would make a trusted monitor's rejection log as
            # ordinary traffic. The log itself persists only the fields
            # it selects.
            user=user_ctx,
            model_id=model_id,
            prompt=body.get("messages") or "",
        )
        # _resolve raises developer-authored contract text ("Model 'x' not
        # found", "No provider is currently available ..."), which is kept --
        # that message is the whole answer for the client. safe_detail_text
        # only draws the line at a non-string detail. The rejection log above
        # keeps the raw detail server-side either way.
        return _messages_error(exc.status_code, safe_detail_text(exc.detail, exc.status_code))

    # The request's one snapshot, what the client sent: logged as the body, and
    # the source of the logged messages further down. An auto request took it
    # before selection rewrote the body.
    request_payload_for_log = client_request if client_request is not None else _copy_of(body)
    if request_payload_for_log is None:
        return _messages_error(400, _NESTED_TOO_DEEPLY)

    # Which session this request belongs to. This is the surface Claude Code
    # uses, and it sends no ``X-Session-ID``: it packs the run into
    # ``metadata.user_id`` instead (see serving/utils/session_identity.py). Read
    # that idiom or every request of a session logs session_id = NULL, and
    # nothing downstream can put one session's rows back together. Resolved from
    # the pristine copy above rather than ``body``, which dispatch rewrites from
    # here on; recorded into the log metadata further down.
    declared_session = session_identity(ctx.origin.headers, request_payload_for_log)
    req_ctx.update(
        {
            req_ctx.CLIENT_SESSION: (
                declared_session.session_id if declared_session is not None else None
            )
        }
    )
    # The body declarations are for the gateway, not for any provider:
    # Anthropic's Messages metadata admits ``user_id`` alone, and the native path
    # forwards this body verbatim, so leaving one in would turn a labelled
    # request into an upstream 400. Consumed here -- after the log copy has
    # preserved it, and before the OpenAI sanitizer reports dropped fields, so
    # it is neither reported as dropped nor sent.
    consume_session_fields(body)

    body["model"] = canonical

    # Reroute tiny-budget calls aimed at a reasoning model to a fast model so the
    # request returns usable content instead of an empty max_tokens stop. Mutates
    # body["model"]/["max_tokens"] in place; request_payload_for_log above keeps
    # the original client request intact. On a Nimbus cloud-spill second pass
    # (carry is not None), the target model and rewrite are already locked.
    if carry is not None:
        resolved, reasoning_scope = reasoning.resolved, reasoning.scope
        reroute_info = carry.reroute_info
    else:
        _orig_model, _orig_max_tokens = canonical, body.get("max_tokens")
        canonical, _route, adapter = await _maybe_reroute_small_reasoning_call(
            canonical,
            _route,
            adapter,
            body,
            router_exec,
            user_ctx,
            model_visibility_resolver,
            request_id,
            # A shadow is served where its experiment sends it. A request the
            # reroute would take is not sampled (``may_reroute_small_call``).
            pin_model=constraints.pin_model or services.dispatch is not None,
            execution=execution,
            model_router_registry=model_router_registry,
            modalities=input_modalities,
            native_document=bool(native_document),
            reasoning=reasoning,
            intent=intent,
        )
        resolved, reasoning_scope = reasoning.resolved, reasoning.scope
        bound_bundle = execution.bundle
        effective_router_exec = execution.effective_router_exec
        reroute_info = (
            {
                "from": _orig_model,
                "to": canonical,
                "reason": "small_max_tokens_reasoning",
                "orig_max_tokens": _orig_max_tokens,
                "new_max_tokens": body.get("max_tokens"),
            }
            if canonical != _orig_model
            else None
        )
    if auto_selection is not None and reroute_info is not None:
        # The reroute's target serves the request now; keep it from the caller too.
        hide_served_model(auto_selection, *(entry[0].config for entry in _route.adapters))

    # Capture whether the body originally carried reasoning_effort before
    # injecting resolved.level, so a pristine post-rewrite snapshot can be
    # taken lazily only for Nimbus/RouteWise without adding a second _copy_of
    # on ordinary FixedRouter turns.
    _had_reasoning_effort = "reasoning_effort" in body
    _orig_reasoning_effort = body.get("reasoning_effort")

    # Auto selection (and the small-budget reroute above) happen after the
    # concurrency dependency admitted the virtual model. Count the request on
    # the final concrete canonical model for the remainder of its lifetime.
    if resolved is not None:
        body["reasoning_effort"] = resolved.level
    route_model = route_canonical_model_id(_route, canonical)
    ctx.admission.retarget(route_model)
    # ``api_logs.served_model_id``. A shadow goes where its experiment sends it,
    # which only the experiment's runner knows, so its row leaves this unset.
    served_model_id = route_model if ctx.shadow is None else None

    forwarded_headers = _extract_forwarded_headers(ctx.origin.headers)
    asked_model_for_gate = auto_selection.requested if auto_selection is not None else model_id
    foreign_thinking_stripped = bool(auto_selection is not None and auto_selection.switches > 0)

    def _snapshot_locked_body() -> dict[str, Any] | None:
        snap = _copy_of(body)
        if snap is None:
            return None
        if resolved is not None:
            if _had_reasoning_effort:
                snap["reasoning_effort"] = _orig_reasoning_effort
            else:
                snap.pop("reasoning_effort", None)
        return snap

    def _unroutable(status: int, detail: str, error_code: str) -> MessagesError:
        """Refuse a nimbus model's request no route its router allows may take."""
        if carry is None:
            _log_rejection(  # its row is written after the 4xx is sent
                ctx,
                services,
                status_code=status,
                error_code=error_code,
                reason=detail,
                user=user_ctx,
                model_id=model_id,
                prompt=body.get("messages") or "",
            )
        return _messages_error(status, detail)

    # A nimbus model's request goes to the admission process beside its engine
    # first, and to the cloud when the process declines it (routing/nimbus.py).
    # Auto-selected and small-call-rerouted requests participate too: their
    # resolved model and rewritten body are locked into _SpillCarry so the
    # cloud second pass cannot re-select or re-reroute. Only batch items and
    # experiment shadows stay on their explicitly bound targets.
    offload_reason = carry.offload if carry is not None else None
    admission_spill: _Spill | None = None
    # What the process is told goes with the dispatch to its route.
    admission_terms: dict[str, Any] = {}
    if services.dispatch is not None and getattr(adapter.config, "admission", None) is not None:
        # An experiment's shadow: its target's admission process is told what
        # its experiment says (MessagesDispatch), and a decline is the shadow's
        # answer, with no second pass to the user's cloud routes.
        plan_messages, plan_tools = prefill_inputs(body)
        shadow_oai_fmt, shadow_native_fmt = _effective_structured_formats(body)
        is_openai_shadow = getattr(adapter, "native_format", "openai") == "openai"
        shadow_fmt = shadow_oai_fmt if is_openai_shadow else shadow_native_fmt
        shadow_asks = _admission_asks(body)
        if is_openai_shadow and shadow_oai_fmt is not None:
            shadow_asks["response_format"] = shadow_oai_fmt
        admission_terms = services.dispatch.admission_terms(
            estimate_prefill_tokens(plan_messages, tools=plan_tools, response_format=shadow_fmt),
            asks=shadow_asks,
            required_modalities=message_modalities(body),
            session_id=declared_session.session_id if declared_session is not None else None,
            request_id=request_id,
        )
    is_synthetic_probe = is_trusted_probe_headers(ctx.origin.headers, user_ctx)
    from serving.reserved_models import is_model_reserved_for as _is_reserved_for

    caller_role_for_gate = (user_ctx or {}).get("role") or "free"
    model_role_exempt = bool(_is_reserved_for(route_model, user_ctx))
    security_gate = execution.security_gate
    dispatcher: _RoutedMessagesDispatcher | None = None
    observation_router: RouteWiseRouter | None = None
    locked_body: dict[str, Any] | None = None
    nimbus = carry.nimbus if carry is not None else None
    if nimbus is None and constraints.adapter_requirement is None and services.dispatch is None:
        if bound_bundle is not None:
            nimbus = bound_bundle.router if isinstance(bound_bundle.router, NimbusRouter) else None
        else:
            nimbus = _nimbus_router(services, canonical)

    def _validate_and_narrow_for_routewise(
        *,
        pool_enabled: list[Any],
        pool_eligible: list[Any],
        base_scope: frozenset[str] | None,
        rw_router: RouteWiseRouter | None,
        pool_has_native: bool,
        user_role: str,
        prefer_native: bool = False,
    ) -> tuple[
        list[Any],
        list[Any],
        frozenset[str] | None,
        tuple[str, ...] | None,
        frozenset[str] | None,
        MessagesError | None,
    ]:
        """Enforce Invariant A (pre-reservation validation) & Invariant B (mixed-pool ordering).

        Runs strictly BEFORE RouteWise / RouteWiseCloudBackend can select or
        consume irreversible quota/concurrency reservations:
        1. Excludes candidates whose mapped ``effort_contract`` refuses the
           requested effort (returning 400 if zero enabled routes accept it).
        2. Validates OpenAI translation (``_anthropic_to_openai``) and parameter
           shape on admissible OpenAI routes (returning 400 if all fail).
        3. Validates billing legality: ``unbilled_work_refusal``,
           ``require_source_pricing`` on every admissible route, and
           ``require_reference_pricing`` on *rw_router*.
        4. Computes ``ordered_endpoint_ids`` when ``pool_has_native`` and
           ``MESSAGES_MIXED_POOL_SELECTION == "preserve_order"`` (default), or
           a soft 2-stage ``preferred_scope`` for native preference in
           ``routewise`` mode without stripping OpenAI fallbacks.
        """
        admissible_enabled = [
            c
            for c in pool_enabled
            if base_scope is None or adapter_in_endpoint_scope(c, base_scope)
        ]
        admissible_eligible = [
            c
            for c in pool_eligible
            if base_scope is None or adapter_in_endpoint_scope(c, base_scope)
        ]
        narrowed_scope = base_scope
        narrowed = False

        # (1) Per-candidate mapped effort_contract admissibility.
        if resolved is None and admissible_enabled:
            req_effort = _requested_effort(locked_body)
            if req_effort is not None:
                # Special xhigh-lowering compatibility: when xhigh is asked on a
                # pool containing an unmapped OpenAI route that does not declare
                # xhigh itself, _apply_reasoning_effort drops xhigh to None for
                # the OpenAI pool so mapped siblings never receive an undeclared
                # xhigh and do not raise 400.
                xhigh_dropped_poolwide = req_effort == "xhigh" and any(
                    getattr(c, "native_format", "openai") == "openai"
                    and not effort_contract(getattr(c, "config", None)).mapped
                    and "xhigh" not in (effort_contract(getattr(c, "config", None)).levels or ())
                    for c in admissible_enabled
                )
                if not xhigh_dropped_poolwide:
                    kept: list[Any] = []
                    first_refusal: ReasoningEffortRefused | None = None
                    for cand in admissible_enabled:
                        refusal = _undeclared_mapped_effort_level(req_effort, cand)
                        if refusal is None:
                            kept.append(cand)
                        elif first_refusal is None:
                            first_refusal = refusal
                    if not kept:
                        msg = (
                            first_refusal.message
                            if first_refusal is not None
                            else f"Unsupported reasoning effort: {req_effort!r}"
                        )
                        return (
                            [],
                            [],
                            frozenset(),
                            None,
                            None,
                            _unroutable(400, msg, "invalid_request"),
                        )
                    if len(kept) != len(admissible_enabled):
                        kept_ids = CanonicalEndpointIds(endpoint_id_for_adapter(c) for c in kept)
                        admissible_enabled = kept
                        admissible_eligible = [
                            c for c in admissible_eligible if endpoint_id_for_adapter(c) in kept_ids
                        ]
                        narrowed_scope = kept_ids
                        narrowed = True
                        if not admissible_eligible:
                            return (
                                [],
                                [],
                                frozenset(),
                                None,
                                None,
                                _unroutable(
                                    503,
                                    f"No provider is currently available for model '{asked_model_for_gate}'",
                                    "no_provider_available",
                                ),
                            )

        # (2) Pre-reservation OpenAI translation & parameter validity check.
        openai_enabled = [
            c for c in admissible_enabled if getattr(c, "native_format", "openai") == "openai"
        ]
        if openai_enabled:
            validation_cache: dict[tuple[bool, Any], BaseException | None] = {}
            kept_after_oai: list[Any] = []
            first_oai_error: BaseException | None = None
            for cand in admissible_enabled:
                if getattr(cand, "native_format", "openai") != "openai":
                    kept_after_oai.append(cand)
                    continue
                contract = effort_contract(getattr(cand, "config", None))
                cache_key = (
                    type(cand)._anthropic_to_openai,
                    bool(getattr(cand, "_reads_images", lambda: False)()),
                    contract.forwards,
                    contract.levels,
                    (
                        json.dumps(contract.upstream, sort_keys=True, default=str)
                        if contract.upstream is not None
                        else None
                    ),
                )
                if cache_key not in validation_cache:
                    probe = _copy_of(locked_body)
                    if probe is None:
                        return (
                            [],
                            [],
                            frozenset(),
                            None,
                            None,
                            _messages_error(400, _NESTED_TOO_DEEPLY),
                        )
                    try:
                        _prepare_openai_body_for_adapter(
                            probe,
                            cand,
                            request_id=request_id,
                            resolved=resolved,
                            intent=intent,
                            routes=openai_enabled,
                        )
                        cand._anthropic_to_openai(probe)
                        validation_cache[cache_key] = None
                    except (UntranslatableRequest, ReasoningEffortRefused, ValueError) as exc:
                        validation_cache[cache_key] = exc
                err = validation_cache[cache_key]
                if err is None:
                    kept_after_oai.append(cand)
                elif first_oai_error is None:
                    first_oai_error = err
            if not kept_after_oai:
                msg = (
                    first_oai_error.message
                    if isinstance(first_oai_error, aiohttp.ClientResponseError)
                    else str(first_oai_error or "Invalid request")
                )
                return [], [], frozenset(), None, None, _unroutable(400, msg, "invalid_request")
            if len(kept_after_oai) != len(admissible_enabled):
                kept_ids = CanonicalEndpointIds(endpoint_id_for_adapter(c) for c in kept_after_oai)
                admissible_enabled = kept_after_oai
                admissible_eligible = [
                    c for c in admissible_eligible if endpoint_id_for_adapter(c) in kept_ids
                ]
                narrowed_scope = kept_ids
                narrowed = True
                if not admissible_eligible:
                    return (
                        [],
                        [],
                        frozenset(),
                        None,
                        None,
                        _unroutable(
                            503,
                            f"No provider is currently available for model '{asked_model_for_gate}'",
                            "no_provider_available",
                        ),
                    )

        # (3) Billing legality before RouteWise reservation: unbilled_work_refusal,
        #     require_source_pricing on every admissible route, and unconditional
        #     require_reference_pricing on the RouteWise router.
        if any(getattr(c, "native_format", None) == "anthropic" for c in admissible_enabled) and (
            unbillable := unbilled_work_refusal(locked_body, forwarded_headers)
        ):
            logger.warning(f"[{request_id}] Refused before dispatch: {unbillable}")
            return [], [], frozenset(), None, None, _unroutable(400, unbillable, "invalid_request")

        admissible_ep_ids = CanonicalEndpointIds(
            endpoint_id_for_adapter(c) for c in admissible_enabled
        )
        scope_for_pricing = narrowed_scope if narrowed_scope is not None else admissible_ep_ids
        try:
            for cand in admissible_eligible or admissible_enabled:
                require_source_pricing(cand.config)
            if rw_router is not None and scope_for_pricing:
                rw_router.require_reference_pricing(canonical, scope_for_pricing)
        except HTTPException as exc:
            return (
                [],
                [],
                frozenset(),
                None,
                None,
                _messages_error(exc.status_code, safe_detail_text(exc.detail, exc.status_code)),
            )
        except ValueError as exc:
            return [], [], frozenset(), None, None, _messages_error(400, str(exc))

        final_scope = narrowed_scope if narrowed else base_scope

        # (4) Invariant B: pure-OpenAI pools keep full RouteWise LP selection;
        #     mixed-protocol pools (any enabled non-OpenAI route) preserve
        #     route-declaration + key-tier preference order by default unless
        #     MESSAGES_MIXED_POOL_SELECTION == "routewise". Soft native
        #     preferences (e.g. signed thinking) prioritize native routes
        #     without ever stripping OpenAI fallbacks from final_scope.
        ordered_ep_ids: tuple[str, ...] | None = None
        preferred_scope: frozenset[str] | None = None
        if pool_has_native:
            if _mixed_pool_selection_mode() != _MIXED_POOL_ROUTEWISE:
                ordered_cands = _ordered_candidates_for_role(admissible_enabled, user_role)
                if prefer_native:
                    native_ordered = [
                        c
                        for c in ordered_cands
                        if getattr(c, "native_format", "openai") != "openai"
                    ]
                    openai_ordered = [
                        c
                        for c in ordered_cands
                        if getattr(c, "native_format", "openai") == "openai"
                    ]
                    ordered_cands = [*native_ordered, *openai_ordered]
                ordered_ep_ids = tuple(endpoint_id_for_adapter(c) for c in ordered_cands)
            elif prefer_native:
                native_ids = CanonicalEndpointIds(
                    endpoint_id_for_adapter(c)
                    for c in admissible_enabled
                    if getattr(c, "native_format", "openai") != "openai"
                )
                has_openai = any(
                    getattr(c, "native_format", "openai") == "openai" for c in admissible_enabled
                )
                if native_ids and has_openai:
                    candidate_preferred = (
                        native_ids
                        if final_scope is None
                        else CanonicalEndpointIds(
                            endpoint_id_for_adapter(c)
                            for c in admissible_enabled
                            if getattr(c, "native_format", "openai") != "openai"
                            and adapter_in_endpoint_scope(c, final_scope)
                        )
                    )
                    if candidate_preferred:
                        preferred_scope = candidate_preferred

        return (
            admissible_enabled,
            admissible_eligible,
            final_scope,
            ordered_ep_ids,
            preferred_scope,
            None,
        )

    if nimbus is not None:
        locked_body = _snapshot_locked_body()
        if locked_body is None:
            return _messages_error(400, _NESTED_TOO_DEEPLY)
        enabled_adapters = _enabled_adapters_for(effective_router_exec, canonical, _route)
        eligible_adapters = [
            entry[0]
            for entry in effective_router_exec.eligible_adapters(
                canonical, endpoint_scope=reasoning_scope
            )
        ]
        cap_decision = _CAPABILITY_GATE.evaluate(
            locked_body,
            model_id=asked_model_for_gate,
            enabled_adapters=enabled_adapters,
            eligible_adapters=eligible_adapters,
            base_scope=reasoning_scope,
            extra_headers=forwarded_headers,
            foreign_thinking_stripped=foreign_thinking_stripped,
        )
        if cap_decision.refusal is not None:
            if cap_decision.refusal.status == 503 and reasoning_scope is not None:
                failure = unavailable()
                return _unroutable(503, f"{failure.code}: {failure}", failure.code)
            return _unroutable(
                cap_decision.refusal.status,
                cap_decision.refusal.message,
                cap_decision.refusal.error_code,
            )
        gated_scope = cap_decision.endpoint_scope
        plan_messages, plan_tools = prefill_inputs(locked_body)
        openai_output_fmt, native_output_fmt = _effective_structured_formats(locked_body)
        base_plan_tokens = estimate_prefill_tokens(plan_messages, tools=plan_tools)
        openai_plan_tokens = (
            estimate_prefill_tokens(
                plan_messages, tools=plan_tools, response_format=openai_output_fmt
            )
            if openai_output_fmt is not None
            else base_plan_tokens
        )
        native_plan_tokens = (
            estimate_prefill_tokens(
                plan_messages, tools=plan_tools, response_format=native_output_fmt
            )
            if native_output_fmt is not None
            else base_plan_tokens
        )
        modalities = cap_decision.requirements.modalities
        plan_caller_role = req_ctx.get().get(req_ctx.USER_ROLE) or None
        plan_asks = _admission_asks(locked_body)
        if openai_output_fmt is not None:
            plan_asks["response_format"] = openai_output_fmt
        asked = nimbus.surface_plan(
            canonical,
            openai_plan_tokens,
            imposed=gated_scope,
            asks=plan_asks,
            required_modalities=modalities,
            session_id=declared_session.session_id if declared_session is not None else None,
            request_id=request_id,
            caller_role=plan_caller_role,
        )
        cloud_endpoints = CanonicalEndpointIds(asked.cloud)
        too_long_flag = bool(asked.too_long)
        native_cloud_ep_ids = CanonicalEndpointIds(
            endpoint_id_for_adapter(entry[0])
            for entry in _route.adapters
            if getattr(entry[0], "native_format", "openai") != "openai"
        )
        scoped_native_eps = CanonicalEndpointIds(
            endpoint_id_for_adapter(entry[0])
            for entry in _route.adapters
            if getattr(entry[0], "native_format", "openai") != "openai"
            and (gated_scope is None or adapter_in_endpoint_scope(entry[0], gated_scope))
        )
        if scoped_native_eps and native_plan_tokens != openai_plan_tokens:
            asked_native = nimbus.surface_plan(
                canonical,
                native_plan_tokens,
                imposed=scoped_native_eps,
                asks=plan_asks,
                required_modalities=modalities,
                session_id=(declared_session.session_id if declared_session is not None else None),
                request_id=request_id,
                caller_role=plan_caller_role,
            )
            cloud_endpoints = CanonicalEndpointIds(
                (asked.cloud - native_cloud_ep_ids) | (asked_native.cloud & native_cloud_ep_ids)
            )
            too_long_flag = bool(
                not asked.local
                and not cloud_endpoints
                and (asked.too_long or asked_native.too_long)
            )
            if bool(asked.cloud) != bool(cloud_endpoints):
                asked = replace(
                    asked,
                    cloud=cloud_endpoints,
                    terms=replace(
                        asked.terms,
                        remote_ttft_ms=asked_native.terms.remote_ttft_ms,
                        remote_ttft_fixed_ms=asked_native.terms.remote_ttft_fixed_ms,
                        remote_ttft_per_token_ms=asked_native.terms.remote_ttft_per_token_ms,
                    ),
                )
        user_role = (user_ctx or {}).get("role", "free")
        # A second pass goes to the cloud routes as they are now, never back to
        # the process that declined it.
        local = (
            None
            if carry is not None
            else _pick_on(
                effective_router_exec,
                canonical,
                user_role,
                CanonicalEndpointIds(asked.local),
                modalities=modalities,
            )
        )
        chosen = local or _pick_on(
            effective_router_exec, canonical, user_role, cloud_endpoints, modalities=modalities
        )
        if chosen is None:
            if too_long_flag and not (asked.local or cloud_endpoints):
                return _unroutable(
                    400,
                    f"Prompt is too long for every route of model '{asked_model_for_gate}'",
                    "prompt_too_long",
                )
            if reasoning_scope is not None:
                failure = unavailable()
                return _unroutable(503, f"{failure.code}: {failure}", failure.code)
            if not effective_router_exec.accepts_input_modalities(canonical, modalities):
                # No enabled route takes the media, as the nimbus router itself
                # answers it: the request's to change, not a 503 to retry.
                return _unroutable(
                    400,
                    unsupported_modality_message(asked_model_for_gate, modalities),
                    "unsupported_modality",
                )
            return _unroutable(
                503,
                f"No provider is currently available for model '{asked_model_for_gate}'",
                "no_provider_available",
            )
        if chosen is not adapter:
            try:
                require_source_pricing(chosen.config)
            except HTTPException as exc:
                return _messages_error(
                    exc.status_code, safe_detail_text(exc.detail, exc.status_code)
                )
            adapter = chosen
        if local is not None:
            # Its reason is the process's own, known when it declines.
            admission_spill = _Spill(offload=OFFLOAD_LAST_RESORT)
            admission_terms = admission_context(asked.terms)
        else:
            if offload_reason is None:
                # Never sent to the process: its route cannot serve the request as
                # asked, or none could take it at all.
                offload_reason = asked.offload
                _log_offload(canonical, offload_reason, request_id)
            cloud_pool = nimbus.cloud_backend
            if cloud_pool is not None and cloud_endpoints:
                enabled_ep_ids = {endpoint_id_for_adapter(a) for a in enabled_adapters}
                cloud_enabled = [
                    entry[0]
                    for entry in _route.adapters
                    if endpoint_id_for_adapter(entry[0]) in cloud_endpoints
                    and endpoint_id_for_adapter(entry[0]) in enabled_ep_ids
                    and adapter_supports_modalities(entry[0], modalities)
                ]
                cloud_eligible = [
                    entry[0]
                    for entry in effective_router_exec.eligible_adapters(
                        canonical, endpoint_scope=cloud_endpoints
                    )
                    if adapter_supports_modalities(entry[0], modalities)
                ]
                # Mixed-pool classification looks at the model's enabled cloud
                # pool (not just post-gate survivors) so Tier-3 narrowing never
                # alters the mode for a mixed pool.
                all_cloud_scope = cloud_pool.dispatch_scope(canonical)
                cloud_pool_has_native = any(
                    getattr(a, "native_format", "openai") != "openai"
                    for a in enabled_adapters
                    if endpoint_id_for_adapter(a) in all_cloud_scope
                )
                if cloud_enabled:
                    (
                        admissible_cloud,
                        eligible_cloud,
                        final_cloud_scope,
                        ordered_cloud_eps,
                        preferred_cloud_scope,
                        pre_err,
                    ) = _validate_and_narrow_for_routewise(
                        pool_enabled=cloud_enabled,
                        pool_eligible=cloud_eligible,
                        base_scope=cloud_endpoints,
                        rw_router=nimbus.cloud_routewise_router,
                        pool_has_native=cloud_pool_has_native,
                        user_role=user_role,
                        prefer_native="thinking_signature" in cap_decision.requirements.soft_hints,
                    )
                    if pre_err is not None:
                        return pre_err
                    rep_cloud = _ordered_candidates_for_role(
                        eligible_cloud or admissible_cloud, user_role
                    )[0]
                    adapter = rep_cloud
                    observation_router = nimbus.cloud_routewise_router
                    dispatcher = _RoutedMessagesDispatcher(
                        router=cloud_pool,
                        canonical=canonical,
                        representative_adapter=rep_cloud,
                        modalities=modalities,
                        endpoint_scope=final_cloud_scope,
                        ordered_endpoint_ids=ordered_cloud_eps,
                        preferred_endpoint_scope=preferred_cloud_scope,
                        session_id=(
                            declared_session.session_id if declared_session is not None else None
                        ),
                        caller_role=caller_role_for_gate if security_gate is not None else None,
                        model_role_exempt=model_role_exempt if security_gate is not None else False,
                        lease_scope=execution.lease_scope(),
                        auto_selection=auto_selection,
                        resolved=resolved,
                        intent=intent,
                        openai_routes=[
                            cand for cand in admissible_cloud if cand.native_format == "openai"
                        ],
                    )
    elif (
        constraints.adapter_requirement is None
        and not constraints.batch_routes_only
        and services.dispatch is None
    ):
        top_rw = (
            (bound_bundle.router if isinstance(bound_bundle.router, RouteWiseRouter) else None)
            if bound_bundle is not None
            else _routewise_router(services, canonical)
        )
        if top_rw is not None:
            locked_body = _snapshot_locked_body()
            if locked_body is None:
                return _messages_error(400, _NESTED_TOO_DEEPLY)
            enabled_adapters = _enabled_adapters_for(effective_router_exec, canonical, _route)
            eligible_adapters = [
                entry[0]
                for entry in effective_router_exec.eligible_adapters(
                    canonical, endpoint_scope=reasoning_scope
                )
            ]
            cap_decision = _CAPABILITY_GATE.evaluate(
                locked_body,
                model_id=asked_model_for_gate,
                enabled_adapters=enabled_adapters,
                eligible_adapters=eligible_adapters,
                base_scope=reasoning_scope,
                extra_headers=forwarded_headers,
                foreign_thinking_stripped=foreign_thinking_stripped,
            )
            if cap_decision.refusal is not None:
                return _unroutable(
                    cap_decision.refusal.status,
                    cap_decision.refusal.message,
                    cap_decision.refusal.error_code,
                )
            gated_scope = cap_decision.endpoint_scope
            modalities = cap_decision.requirements.modalities
            route_candidates = [
                cand
                for cand in enabled_adapters
                if (gated_scope is None or adapter_in_endpoint_scope(cand, gated_scope))
                and adapter_supports_modalities(cand, modalities)
            ]
            if route_candidates:
                eligible_for_rw = [
                    entry[0]
                    for entry in effective_router_exec.eligible_adapters(
                        canonical, endpoint_scope=gated_scope
                    )
                    if adapter_supports_modalities(entry[0], modalities)
                ]
                pool_has_native = any(
                    getattr(a, "native_format", "openai") != "openai" for a in enabled_adapters
                )
                user_role = (user_ctx or {}).get("role", "free")
                (
                    admissible_rw,
                    eligible_rw,
                    final_rw_scope,
                    ordered_rw_eps,
                    preferred_rw_scope,
                    pre_err,
                ) = _validate_and_narrow_for_routewise(
                    pool_enabled=route_candidates,
                    pool_eligible=eligible_for_rw,
                    base_scope=gated_scope,
                    rw_router=top_rw,
                    pool_has_native=pool_has_native,
                    user_role=user_role,
                    prefer_native="thinking_signature" in cap_decision.requirements.soft_hints,
                )
                if pre_err is not None:
                    return pre_err
                rep_adapter = _ordered_candidates_for_role(eligible_rw or admissible_rw, user_role)[
                    0
                ]
                adapter = rep_adapter
                observation_router = top_rw
                dispatcher = _RoutedMessagesDispatcher(
                    router=top_rw,
                    canonical=canonical,
                    representative_adapter=rep_adapter,
                    modalities=modalities,
                    endpoint_scope=final_rw_scope,
                    ordered_endpoint_ids=ordered_rw_eps,
                    preferred_endpoint_scope=preferred_rw_scope,
                    session_id=(
                        declared_session.session_id if declared_session is not None else None
                    ),
                    caller_role=caller_role_for_gate if security_gate is not None else None,
                    model_role_exempt=model_role_exempt if security_gate is not None else False,
                    lease_scope=execution.lease_scope(),
                    auto_selection=auto_selection,
                    resolved=resolved,
                    intent=intent,
                    openai_routes=[
                        cand for cand in admissible_rw if cand.native_format == "openai"
                    ],
                )

    async def _serve_on_cloud(
        spill: _Spill, *, fork_source: BoundRequestExecution | MessagesStream
    ) -> MessagesOutcome:
        """Serve the request once more, as the client sent it, on the model's cloud routes.

        Under the same id and start, and on the same model, so the log row is
        this request's and a setting that changed meanwhile cannot reroute it. A
        second pass that fails before it reaches a cloud route logs nothing, so
        its failure is logged here: the stream may already have answered 200.
        """
        _log_offload(canonical, spill.offload, request_id)
        child_execution = (
            fork_source.fork_spill_execution()
            if isinstance(fork_source, MessagesStream)
            else fork_source.fork_child_execution()
        )
        resolved_alias_input = (
            carry.alias_input
            if carry is not None
            else (model_id if model_id != canonical else None)
        )
        spill_snapshot = _copy_of(locked_body) if locked_body is not None else None
        handed = _SpillCarry(
            request_id=request_id,
            start=start,
            offload=spill.offload,
            nimbus=nimbus,
            execution=child_execution,
            canonical_model=canonical,
            rewritten_body=spill_snapshot,
            auto_selection=auto_selection,
            client_request=request_payload_for_log,
            reroute_info=reroute_info,
            alias_input=resolved_alias_input,
        )
        try:
            outcome = await execute_messages(
                _copy_of(locked_body)
                if locked_body is not None
                else _copy_of(request_payload_for_log),
                ctx,
                services,
                replace(constraints, pin_model=True, reasoning_intent=intent),
                carry=handed,
            )
        except BaseException:
            if not child_execution.handed_off:
                child_execution.release()
            raise
        if isinstance(outcome, MessagesError) and not handed.dispatched and log_store:
            _schedule_log_store_task(
                request_id=request_id,
                model_id=canonical,
                served_model_id=served_model_id,
                # No upstream was asked for anything.
                provider="router",
                usage={"input_tokens": 0, "output_tokens": 0},
                latency_ms=int((time.time() - start) * 1000),
                status_code=outcome.status,
                pricing={},
                metadata={
                    **{
                        key: value
                        for key, value in metadata.items()
                        if key not in {"endpoint_id", "nimbus", "reasoning_effort"}
                    },
                    "offload": spill.offload,
                },
                params=params_for_log,
                prompt=messages_for_log,
                response=None,
                request_payload=request_payload_for_log,
                error=outcome.message,
                operator_error=outcome.message,
                op_store=op_store,
                user_id=user_ctx.get("user_id"),
                completions_logger=completions_logger,
                charge=False,
            )
        return outcome

    # Endpoint health is read on the way in (adapter admission) but, until this
    # surface recorded its own outcomes, was written only by the chat path. An
    # endpoint served exclusively through /v1/messages -- which is the bulk of
    # Claude Code traffic -- could therefore fail every request without ever
    # opening its breaker. Resolved after the reroute, so the outcome lands on
    # the endpoint that actually served the request.
    # An experiment's shadow claims and reports on records of its own, never
    # on the health of the user's endpoints (MessagesDispatch).
    health_registry = (
        services.dispatch.health
        if services.dispatch is not None
        else effective_router_exec.endpoint_health_registry
    )
    owns_endpoint_lifecycle = dispatcher is None
    if (
        owns_endpoint_lifecycle
        and adapter.native_format == "openai"
        and (native_document if native_document is not None else has_unreadable_document(body))
    ):
        # Before the claim, as the refusals below, so a streamed request gets a 400 too.
        unreadable = _unreadable_document_message(asked_model_for_gate)
        if carry is None:
            _log_rejection(  # its row is written after the 4xx is sent
                ctx,
                services,
                status_code=400,
                error_code="invalid_request",
                reason=unreadable,
                user=user_ctx,
                model_id=model_id,
                prompt=body.get("messages") or "",
            )
        return _messages_error(400, unreadable)
    dispatch_target: Any = dispatcher if dispatcher is not None else adapter
    dispatch_endpoint_id = endpoint_id_for_adapter(adapter)
    dispatch_claim: Any = None
    if owns_endpoint_lifecycle:
        # Register before dispatch so the endpoint appears in the health snapshot
        # even while its first request is still in flight (mirrors FixedRouter).
        health_registry.ensure(dispatch_endpoint_id)
        if (
            resolved is None
            and adapter.native_format == "openai"
            and (refused := _undeclared_mapped_effort(body, adapter))
        ):
            return _messages_error(400, refused.message)
        # The native passthrough forwards this body and the beta header as sent,
        # and refuses work it cannot bill (serving.adapters.anthropic). Asked
        # here too, before the claim, so that a streamed request is answered
        # with a 400 rather than inside a stream that already said 200.
        if adapter.native_format == "anthropic" and (
            unbillable := unbilled_work_refusal(body, forwarded_headers)
        ):
            logger.warning(f"[{request_id}] Refused before dispatch: {unbillable}")
            if carry is None:
                _log_rejection(  # its row is written after the 4xx is sent
                    ctx,
                    services,
                    status_code=400,
                    error_code="invalid_request",
                    reason=unbillable,
                    user=user_ctx,
                    model_id=model_id,
                    prompt=body.get("messages") or "",
                )
            return _messages_error(400, unbillable)
        dispatch_claim = health_registry.begin_dispatch(dispatch_endpoint_id)
        if dispatch_claim is None:
            return _messages_error(
                503, f"No provider is currently available for model '{model_id}'"
            )
    if carry is not None:
        # From here this pass logs its own outcome (_SpillCarry).
        carry.dispatched = True

    # The messages the client sent, for the log. Dispatch rewrites the body's in
    # place from here on (_sanitize_for_openai_backend strips cache_control
    # blocks, strip_foreign_thinking drops thinking), so the log reads them from
    # the one snapshot taken above: nothing between it and here touches
    # ``messages``, and a second deep copy of the conversation cost as much as
    # the first. Both are read-only from here on.
    messages_for_log = request_payload_for_log.get("messages")

    # After the log snapshot, which keeps what the client sent, and after the
    # reroute, so it is the serving adapter's format that decides.
    # For routed pools (dispatcher is not None), per-hop preparation runs inside
    # _MessagesLeafExecutor on a fresh copy of locked_body so native Anthropic
    # hops keep pristine fields while OpenAI hops sanitize their own copy.
    lowered_effort: dict[str, str] | None = None
    if dispatcher is None:
        if auto_selection is not None and adapter.native_format != "openai":
            removed_thinking = strip_foreign_thinking(auto_selection, body)
            if removed_thinking:
                logger.info(
                    f"[{request_id}] Removed {removed_thinking} thinking block(s) another "
                    f"model may have written before dispatch to {canonical}"
                )
        if adapter.native_format == "openai":
            lowered_effort = _prepare_openai_body_for_adapter(
                body,
                adapter,
                request_id=request_id,
                resolved=resolved,
                intent=intent,
                routes=[adapter],
            )
    elif resolved is None and dispatcher._openai_routes and locked_body is not None:
        # Preserve lowered-effort log metadata when every OpenAI route lowers xhigh -> high.
        probe_body = _copy_of(locked_body)
        if probe_body is not None:
            lowered_effort = _apply_reasoning_effort(
                probe_body,
                dispatcher._openai_routes[0],
                request_id,
                routes=dispatcher._openai_routes,
            )

    dispatch_body = locked_body if (dispatcher is not None and locked_body is not None) else body

    # Prefill accounting for this surface. Computed *after* the sanitizer,
    # which strips Anthropic-only fields from these very dicts in place: sizing
    # and anchoring the pre-sanitized form would store evidence for a prompt
    # that is not the one dispatched, and the next turn -- re-walking the same
    # mutated dicts -- would fail its own containment check every time. That
    # breaks the warm path for precisely the clients this serves, since
    # cache_control is what Claude Code sends. FixedRouter does this for
    # /v1/chat/completions, but this handler dispatches its own adapter and
    # never enters the router -- and this is where the prefill-dominated Claude
    # Code traffic arrives, so without it the local sglang backends would order
    # their queue by arrival for exactly the requests the priority exists to
    # order. Published durably rather than around the dispatch: there is no
    # fallback here to re-publish for, and the streaming path hands the upstream
    # to a background reader task, which copies the context at creation.
    prefill_source = (
        dispatcher._prepare_estimation_body(dispatch_body, request_id=request_id)
        if dispatcher is not None and getattr(adapter, "native_format", "openai") == "openai"
        else body
    )
    prefill_messages, prefill_tools = prefill_inputs(prefill_source)
    prefill_tokens = _prompt_tokens(prefill_source, adapter)
    prefill_fingerprint = conversation_fingerprint(prefill_messages, tools=prefill_tools)
    # The priority, and the anchor whose only reader is a later turn's priority,
    # reach the upstream only on a route that runs priority scheduling; anywhere
    # else they are a pass over the whole prompt for nothing (as in FixedRouter).
    schedules_by_priority = bool(getattr(adapter.config, "priority_scheduling", False))
    prefill_anchor = prompt_anchor(prefill_messages) if schedules_by_priority else None
    # A shadow's prefill is charged apart from the router's (MessagesDispatch).
    prefill_load = (
        services.dispatch.prefill
        if services.dispatch is not None
        else effective_router_exec.prefill_load
    )
    prefill_affinity = affinity_key

    def _record_dispatch_failure(endpoint_id: str, **kwargs: Any) -> None:
        """Record an endpoint failure and drop its warm-prefix hints when it may have lost them."""
        if not owns_endpoint_lifecycle:
            return
        if failure_may_lose_prefix_cache(kwargs.get("exc")):
            prefill_load.forget_endpoint(endpoint_id)
        kwargs.setdefault("caller_id", req_ctx.caller())
        kwargs.setdefault("caller_label", req_ctx.caller_label())
        health_registry.record_failure(endpoint_id, **kwargs)

    def _begin_prefill():
        """Publish this request's priority and charge its prefill to the endpoint."""
        if not owns_endpoint_lifecycle:
            return None
        # An experiment's shadow keeps the priority its experiment set
        # (``serving.experiments.context``).
        if schedules_by_priority and services.dispatch is None:
            req_ctx.update(
                {
                    req_ctx.UPSTREAM_PRIORITY: priority_for_prefill(
                        prefill_load.uncached_estimate(
                            dispatch_endpoint_id,
                            prefill_tokens,
                            prefill_affinity,
                            fingerprint=prefill_fingerprint,
                            messages=prefill_messages,
                        )
                    )
                }
            )
        return prefill_load.acquire(
            dispatch_endpoint_id,
            prefill_tokens,
            affinity_key=prefill_affinity,
            fingerprint=prefill_fingerprint,
            anchor=prefill_anchor,
        )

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

    params_for_log: dict[str, Any] = {"surface": "anthropic_messages"}
    for k in ("temperature", "top_p", "max_tokens", "stop_sequences", "stream"):
        if k in body:
            params_for_log[k] = body[k]
    if body.get("tools"):
        params_for_log["tools"] = request_payload_for_log["tools"]
        params_for_log["tool_count"] = len(body["tools"])

    # The model a routing refusal names: the one the caller asked for, so an
    # auto request's auto model rather than the model serving it. Named outright
    # because the stream builds its error events later, where the request scope
    # that conceals the served model may be gone.
    asked_model = auto_selection.requested if auto_selection is not None else model_id

    def _dispatch_unavailable() -> MessagesError:
        refusal = no_route_refusal(asked_model, request_id, reasoning=resolved is not None)
        message = f"{refusal.code}: {refusal.message}" if refusal.code else refusal.message
        return _messages_error(
            refusal.status, message, error_type="overloaded_error", headers=refusal.headers
        )

    is_streaming = bool(body.get("stream"))
    if is_streaming:
        sse_headers = {
            # `no-transform` stops intermediary CDNs (e.g. Cloudflare) from
            # buffering the stream to compress it, which collapses TTFT.
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        }

        gen_started = False
        messages_stream: MessagesStream | None = None

        async def _gen():
            nonlocal gen_started
            gen_started = True
            if messages_stream is not None:
                messages_stream.bind_current_task()
            try:
                async with contextlib.aclosing(_run_messages_stream_gen()) as inner_frames:
                    async for frame in inner_frames:
                        yield frame
            finally:
                if messages_stream is not None:
                    messages_stream.release_stream_lease()

        all_served_names: frozenset[str] = frozenset()
        if auto_selection is not None:
            served_cfgs = [entry[0].config for entry in _route.adapters]
            if adapter is not None and getattr(adapter, "config", None) is not None:
                served_cfgs.append(adapter.config)
            all_served_names = frozenset(auto_selection.served_names) | served_model_names(
                served_cfgs, canonical
            )

        async def _run_messages_stream_gen():
            if auto_selection is not None:
                req_ctx.update(
                    {req_ctx.CONCEALED_MODEL: (auto_selection.requested, all_served_names)}
                )
            # Bound to this generator's execution: see _begin_prefill.
            prefill_lease = _begin_prefill()
            request_usage: dict[str, Any] = {
                "input_tokens": 0,
                "output_tokens": 0,
            }
            # Marked by the outbound limiter when the request leaves the gateway
            # (``dispatch_watch.report_sent``); see the usage resolution below.
            upstream_dispatch = DispatchRecord()
            stream_failed = False
            # Declined to the cloud before any frame (_Spill).
            spilled = False
            sent_frames = False
            stream_status_code: int = 200
            stream_error_message: str | None = None
            stream_error_operator: str | None = None
            stream_exception: BaseException | None = None
            stream_cancelled = False
            # Whether the upstream's own output count reached the stream: the
            # terminal message_delta's usage, which a cut-off stream lacks.
            usage_reported = False
            # Whether the upstream has said that its message is complete.
            message_ended = False
            # Whether this stream's success has already been reported to the
            # health registry. Recorded once, on the first content delta.
            health_success_recorded = False
            ttft_ms: int | None = None
            ttft_buffer = b""
            response_acc: dict | None = None
            sse_parser = _MessagesSSEParser()
            # An auto request's stream names the auto model, not the one serving it.
            renamer = (
                AnthropicStreamModelRenamer(
                    auto_selection.requested,
                    served_names=all_served_names,
                )
                if auto_selection is not None
                else None
            )
            # The client is sent whole events, so that a heartbeat, or the error
            # that ends the stream, always stands between two of them.
            whole_events = (
                WholeEvents(opening_limit=MAX_FRAME_CHARS)
                if (
                    owns_endpoint_lifecycle
                    and getattr(adapter, "native_format", None) == "anthropic"
                )
                or renamer is not None
                else WholeEvents()
            )
            last_sent = time.monotonic()
            gate_model_id = bound_bundle.model_id if bound_bundle is not None else canonical

            def _account_events(events: list[tuple[str, str]]) -> bool:
                """Apply parsed SSE ``events`` to this request's state.

                Shared by the per-chunk path, trailing-CR drain, and end-of-body
                drain so all paths account an event identically. Does not touch
                the wire -- the caller owns that.

                Returns whether at least one event was extracted and every
                event was well-formed JSON, which tells the drain apart from
                a truncation: a complete event that merely lost its
                delimiter parses, and an upstream that stopped mid-event
                does not. A malformed event is skipped before
                ``_apply_sse_payload`` and ``_is_content_delta`` see it, so
                a truncation accounts nothing either way; the return exists
                so the wire and the accounting cannot disagree about what
                was delivered.
                """
                nonlocal response_acc, health_success_recorded, usage_reported
                nonlocal message_ended
                nonlocal stream_failed, stream_exception, stream_status_code
                nonlocal stream_error_message, stream_error_operator
                well_formed = bool(events)
                for event_type, data in events:
                    # Parsed once, here, for all three uses: the
                    # well-formedness verdict, the accumulator and the
                    # content check. A malformed event is none of them --
                    # each skipped it on its own before.
                    try:
                        payload = json.loads(data)
                    except (json.JSONDecodeError, ValueError, RecursionError):
                        well_formed = False
                        # Not JSON, but an end: some compatible servers send it.
                        message_ended = message_ended or "[DONE]" in data.split("\n")
                        continue
                    message_ended = message_ended or _is_message_end(event_type, payload)
                    response_acc = _apply_sse_payload(response_acc, event_type, payload)
                    if (
                        event_type == "message_delta"
                        and isinstance(payload, dict)
                        and isinstance(payload.get("usage"), dict)
                        and "output_tokens" in payload["usage"]
                    ):
                        usage_reported = True
                    if not health_success_recorded and _is_content_delta(event_type, payload):
                        # Same success signal as
                        # FixedRouter.stream_chat_completion: the first
                        # delta that carries content, not the mere fact
                        # that the upstream accepted the connection.
                        health_success_recorded = True
                        if owns_endpoint_lifecycle:
                            health_registry.record_success(
                                dispatch_endpoint_id, caller_id=req_ctx.caller()
                            )
                            # Prefill is done once content flows; the prompt
                            # is resident, so the endpoint is decoding and
                            # its prefix is safe to remember.
                            prefill_load.release(prefill_lease, prefill_confirmed=True)
                    if (
                        not stream_failed
                        and isinstance(payload, dict)
                        and "error" in (event_type, payload.get("type"))
                    ):
                        # The upstream failed after its 200: a failed
                        # stream, as on the chat surface. Its event reaches
                        # the client as sent, so no error event is added.
                        stream_failed = True
                        stream_exception = exc = stream_error(payload.get("error"))
                        stream_status_code, _ = _map_upstream_status(exc.status)
                        stream_error_message = scrub_error_for_user(
                            exc if stream_status_code == exc.status else None,
                            request_id,
                            stream_status_code,
                        )
                        stream_error_operator = operator_safe_error(exc)
                        logger.warning(
                            f"[{request_id}] Upstream reported an error inside the "
                            f"stream, status {exc.status}"
                        )
                        _record_dispatch_failure(
                            dispatch_endpoint_id,
                            reason="messages_stream_error_event",
                            detail=stream_error_operator,
                            exc=exc,
                        )
                return well_formed

            def _drain_completed_before_error() -> bytes:
                """Account and release any completed event held only for a trailing CR."""
                nonlocal sent_frames
                _account_events(sse_parser.resolve_trailing_cr())
                ready = whole_events.flush_complete()
                if ready and renamer is not None:
                    ready = renamer.feed(ready)
                if ready:
                    sent_frames = True
                return ready

            try:
                if (
                    owns_endpoint_lifecycle
                    and security_gate is not None
                    and services.dispatch is None
                ):
                    security_gate.check_attempt(
                        model_id=gate_model_id,
                        endpoint_id=dispatch_endpoint_id,
                        adapter=adapter,
                        messages=prefill_messages,
                        params={
                            "tools": prefill_tools,
                            "_estimated_input_tokens": prefill_tokens,
                        },
                        caller_role=caller_role_for_gate,
                        model_role_exempt=model_role_exempt,
                    )
                upstream = dispatch_target.stream_messages(
                    dispatch_body,
                    request_id=request_id,
                    usage_sink=request_usage,
                    extra_headers=forwarded_headers,
                )
                if dispatcher is None and messages_stream is not None:
                    upstream = messages_stream.wrap_upstream(upstream)
                # Consume the upstream via a queue + background reader so idle
                # gaps can be filled with keepalive heartbeats without cancelling
                # the upstream read (see _KEEPALIVE_INTERVAL / _MAX_STREAM_IDLE).
                # The queue is bounded, so a client that stops reading stops the
                # reads from the upstream too instead of the gateway buffering
                # the rest of the generation. Teardown cannot wedge on it:
                # ``pump_stream``, cancelled by the ``finally`` below, puts
                # nothing more on its way out -- not even the sentinel, which a
                # full queue nobody drains would never take -- and closes the
                # upstream, connection included, wherever it was waiting.
                chunk_queue = StreamQueue()

                # The adapter runs in the reader's copy of this context.
                stream_ctx_entries: dict[str, Any] = {
                    req_ctx.UPSTREAM_DISPATCH_RECORD: upstream_dispatch,
                    **admission_terms,
                }
                if auto_selection is not None:
                    stream_ctx_entries[req_ctx.CONCEALED_MODEL] = (
                        auto_selection.requested,
                        all_served_names,
                    )
                if (
                    owns_endpoint_lifecycle
                    and security_gate is not None
                    and services.dispatch is None
                ):
                    stream_ctx_entries[req_ctx.UPSTREAM_SEND_VALIDATOR] = lambda a, k=None: (
                        None
                        if (sent_frames or health_success_recorded)
                        else security_gate.check_attempt(
                            model_id=gate_model_id,
                            endpoint_id=dispatch_endpoint_id,
                            adapter=a,
                            # The size, not the prompt: a connection opened under
                            # this context keeps it for life.
                            params={"_estimated_input_tokens": prefill_tokens},
                            caller_role=caller_role_for_gate,
                            model_role_exempt=model_role_exempt,
                            selected_api_key=k,
                        )
                    )
                with req_ctx.push(**stream_ctx_entries):
                    reader_task = asyncio.create_task(
                        pump_stream(upstream, chunk_queue, end=_STREAM_SENTINEL)
                    )
                idle_seconds = 0.0
                saw_upstream_frame = False
                keepalive_timer = ReusableTimeout()
                try:
                    while True:
                        if not chunk_queue.empty():
                            item = chunk_queue.get_nowait()
                        else:
                            try:
                                with keepalive_timer.arm(_KEEPALIVE_INTERVAL):
                                    item = await chunk_queue.get()
                            except TimeoutError:
                                idle_seconds += _KEEPALIVE_INTERVAL
                                # Prefill before the first frame, decode after it.
                                idle_ceiling = (
                                    _MAX_STREAM_IDLE
                                    if saw_upstream_frame
                                    else _MAX_FIRST_FRAME_IDLE
                                )
                                if idle_seconds >= idle_ceiling:
                                    pending_ready = _drain_completed_before_error()
                                    if stream_failed:
                                        if pending_ready:
                                            yield pending_ready + b"\n\n"
                                        break
                                    stream_failed = True
                                    stream_status_code = 504
                                    stream_error_message = (
                                        f"Upstream sent no data for {idle_ceiling}s"
                                    )
                                    stream_error_operator = stream_error_message
                                    logger.warning(
                                        f"[{request_id}] Stream idle timeout after "
                                        f"{idle_ceiling}s "
                                        f"({'mid-stream' if saw_upstream_frame else 'before first frame'})"
                                        "; aborting"
                                    )
                                    # An upstream that went silent for the whole
                                    # ceiling is a genuine fault, even though it
                                    # arrives as a timer rather than an exception.
                                    # No ``exc``: there is no HTTP status, so the
                                    # registry's client-error exemption is moot.
                                    _record_dispatch_failure(
                                        dispatch_endpoint_id,
                                        reason="messages_stream_idle",
                                        detail=stream_error_operator,
                                    )
                                    if pending_ready:
                                        yield pending_ready
                                    yield _error_frame("api_error", stream_error_message)
                                    break
                                # Heartbeat so a slow stream isn't dropped by the client.
                                yield b": keepalive\n\n"
                                last_sent = time.monotonic()
                                continue
                        idle_seconds = 0.0
                        if (
                            not saw_upstream_frame
                            and isinstance(item, UnconfirmedStreamStart)
                            and renamer is None
                        ):
                            whole_events = WholeEvents()
                        # Anything off the queue -- a frame, the sentinel, an
                        # upstream exception -- proves the upstream got past
                        # prefill, so the tighter mid-stream ceiling applies from
                        # here on.
                        saw_upstream_frame = True
                        if item is _STREAM_SENTINEL:
                            # Clean end of body. ``_MessagesSSEParser`` only
                            # emits an event once it sees the blank line SSE
                            # delimits events with, so an upstream that closed
                            # straight after its last event left it pending in
                            # ``sse_parser``. Flush and account it: that event
                            # is normally message_delta / message_stop, carrying
                            # the output-token total and stop_reason, and when
                            # it holds the only content-bearing delta, dropping
                            # it also costs this endpoint the success credit
                            # that dilutes its recorded failures.
                            #
                            # Scoped to the sentinel on purpose. The idle-timeout
                            # break above and the ``raise item`` below leave a
                            # genuinely partial event unparsed and unsent, which
                            # is right -- there the stream really did stop early.
                            #
                            # When the residue was a whole event, send it with
                            # the delimiter that it lacks. Per the SSE spec a
                            # consumer discards a pending event once it reaches
                            # end of file, so these two bytes are the difference
                            # between the client dispatching that event and
                            # dropping it -- and without them this surface would
                            # credit the endpoint and log response content that
                            # a compliant client never observed. The delimiter
                            # carries no content, so completing the frame cannot
                            # alter what the upstream said. A truncated residue
                            # gets neither the credit nor the delimiter, so it
                            # is never dressed up as a complete answer: after
                            # the message has ended it goes out as it came,
                            # before that not at all.
                            complete = _account_events(sse_parser.flush())
                            ended = message_ended or stream_failed or reader_task.cancelled()
                            if complete or ended:
                                residue = whole_events.flush() + (b"\n\n" if complete else b"")
                                if renamer is not None:
                                    residue = renamer.feed(residue)
                                if residue:
                                    yield residue
                            if not ended:
                                # A clean close is no proof that the message is
                                # complete: a failure, as in the adapters that
                                # translate their upstream's stream. A
                                # cancellation from inside the upstream ends
                                # here too (``pump_stream``), and is none.
                                raise aiohttp.ClientError(_INCOMPLETE_STREAM_ERROR)
                            break
                        if isinstance(item, Exception):
                            if (
                                admission_spill is not None
                                and isinstance(item, EngineDeclined)
                                and not sent_frames
                            ):
                                admission_spill.offload = item.decision
                                spilled = True
                                break
                            raise item
                        chunk = item
                        if isinstance(chunk, str):
                            chunk = chunk.encode("utf-8")
                        if ttft_ms is None:
                            ttft_buffer += chunk
                            nl = max(ttft_buffer.rfind(b"\n"), ttft_buffer.rfind(b"\r"))
                            if nl >= 0:
                                head = ttft_buffer[: nl + 1]
                                ttft_buffer = ttft_buffer[nl + 1 :]
                                if b"event: content_block_delta" in head:
                                    attempt_start = request_usage.get(ATTEMPT_START_SINK_KEY, start)
                                    ttft_ms = int(max(0.0, time.time() - attempt_start) * 1000)
                                    ttft_buffer = b""
                            elif len(ttft_buffer) > 16384:
                                ttft_buffer = b""
                        _account_events(sse_parser.feed(chunk))
                        chunk = whole_events.feed(chunk)
                        if renamer is not None:
                            if whole_events.in_passthrough:
                                raise UpstreamPayloadTooLarge(
                                    "Upstream SSE frame exceeded maximum size"
                                )
                            chunk = renamer.feed(chunk)
                        if chunk:
                            sent_frames = True
                            yield chunk
                            last_sent = time.monotonic()
                        elif time.monotonic() - last_sent >= _KEEPALIVE_INTERVAL:
                            # A long event is still arriving, and each read of
                            # it has started the heartbeat's timer again.
                            yield b": keepalive\n\n"
                            last_sent = time.monotonic()
                        if stream_failed:
                            # The error event ends the message. Reading on could
                            # only fail a second time, as a dropped connection
                            # or an idle timeout with an error event of its own.
                            break
                finally:
                    keepalive_timer.close()
                    reader_task.cancel()
                    await await_cancelled_reader(
                        reader_task,
                        messages_stream if messages_stream is not None else upstream,
                    )
            except (aiohttp.ClientResponseError, UpstreamStreamError) as exc:
                pending_ready = _drain_completed_before_error()
                if stream_failed:
                    if pending_ready:
                        yield pending_ready + b"\n\n"
                else:
                    stream_failed = True
                    stream_exception = exc
                    # On a 200 SSE stream the error event's `error.type` is the only
                    # signal the client gets to classify the failure, so map the
                    # upstream status to the right Anthropic type (429 ->
                    # rate_limit_error, 503 -> overloaded_error) instead of a flat
                    # api_error. Upstream 401/403 are remapped to api_error so the
                    # client doesn't treat the operator's key failure as its own.
                    client_status, err_type = _map_upstream_status(exc.status)
                    # Log the client-facing status; the true upstream status stays
                    # in stream_error_operator.
                    stream_status_code = client_status
                    scrub_exc = exc if client_status == exc.status else None
                    stream_error_message = scrub_error_for_user(
                        scrub_exc, request_id, client_status
                    )
                    stream_error_operator = operator_safe_error(exc)
                    _log_upstream_status_error(request_id, "Streaming dispatch", exc)
                    # ``exc=`` so the registry can apply its client-error exemption:
                    # a 400 from a malformed request is one caller's mistake and
                    # must not open the circuit for everyone.
                    _record_dispatch_failure(
                        dispatch_endpoint_id,
                        reason="messages_stream_exception",
                        detail=stream_error_operator,
                        exc=exc,
                    )
                    if pending_ready:
                        yield pending_ready
                    yield _error_frame(err_type, stream_error_message)
            except KeyPoolExhausted as exc:
                # A route with no key at all is unavailable until it holds one
                # again, not rate-limited: 503 overloaded_error, as for an open
                # circuit.
                no_key = isinstance(exc, KeyPoolEmpty)
                stream_failed = True
                stream_exception = exc
                stream_status_code = 503 if no_key else 429
                stream_error_message = scrub_error_for_user(None, request_id, stream_status_code)
                stream_error_operator = operator_safe_error(exc)
                logger.warning(
                    f"[{request_id}] Streaming dispatch failed: "
                    + ("no API key configured" if no_key else "key pool exhausted")
                )
                # The registry filters this pre-dispatch refusal out of the
                # breaker and emits key_pool_exhausted_skip_breaker (or
                # key_pool_empty_skip_breaker); nothing was sent upstream.
                _record_dispatch_failure(
                    dispatch_endpoint_id,
                    reason="messages_stream_exception",
                    detail=stream_error_operator,
                    exc=exc,
                )
                yield _error_frame(_ERROR_TYPE_BY_STATUS[stream_status_code], stream_error_message)
            except UpstreamSaturated as exc:
                pending_ready = _drain_completed_before_error()
                if stream_failed:
                    if pending_ready:
                        yield pending_ready + b"\n\n"
                else:
                    declined = isinstance(exc, EngineDeclined)
                    stream_failed = True
                    stream_exception = exc
                    stream_status_code = 503 if declined else 429
                    stream_error_message = scrub_error_for_user(
                        None, request_id, stream_status_code
                    )
                    stream_error_operator = operator_safe_error(exc)
                    logger.warning(
                        f"[{request_id}] Streaming dispatch failed: "
                        + (
                            "its engine declined it"
                            if declined
                            else "upstream concurrency saturated"
                        )
                    )
                    _record_dispatch_failure(
                        dispatch_endpoint_id,
                        reason="messages_stream_exception",
                        detail=stream_error_operator,
                        exc=exc,
                    )
                    if pending_ready:
                        yield pending_ready
                    yield _error_frame(
                        "overloaded_error" if declined else "rate_limit_error",
                        stream_error_message,
                    )
            except UnsupportedInputModalityError as exc:
                # RouteWise found no enabled route that takes the request's
                # media. Nothing was sent, so no endpoint is charged with it,
                # and it is the request's to change: never a retryable 503.
                stream_failed = True
                stream_exception = exc
                stream_status_code = 400
                stream_error_message = unsupported_modality_refusal(
                    asked_model, exc.modalities, request_id
                ).message
                stream_error_operator = operator_safe_error(exc)
                logger.warning(
                    f"[{request_id}] Streaming dispatch refused: {stream_error_operator}"
                )
                yield _error_frame("invalid_request_error", stream_error_message)
            except (AllCircuitsOpenError, TargetUnavailableError) as exc:
                stream_failed = True
                stream_exception = exc
                stream_status_code = 503
                refusal = _dispatch_unavailable()
                stream_error_message = refusal.message
                # A strict Nimbus parent is still waiting for this cloud
                # stream's first frame. Only that parent can defer HTTP status.
                if carry is not None and resolved is not None and not sent_frames:
                    assert messages_stream is not None
                    messages_stream.admission_error = refusal
                stream_error_operator = operator_safe_error(exc)
                logger.warning(
                    f"[{request_id}] Streaming dispatch unavailable: {stream_error_operator}"
                )
                yield _error_frame("overloaded_error", stream_error_message)
            except Exception as exc:
                # Deliberately not BaseException: a client disconnect arrives as
                # CancelledError and must pass straight through. The client gave
                # up, the upstream did not fail, and counting it would let a
                # flaky network open the circuit for every other caller.
                pending_ready = _drain_completed_before_error()
                if stream_failed:
                    if pending_ready:
                        yield pending_ready + b"\n\n"
                else:
                    stream_failed = True
                    stream_exception = exc
                    stream_status_code = 502
                    stream_error_message = scrub_error_for_user(exc, request_id, 502)
                    stream_error_operator = operator_safe_error(exc)
                    logger.exception(f"[{request_id}] Streaming dispatch failed")
                    _record_dispatch_failure(
                        dispatch_endpoint_id,
                        reason="messages_stream_exception",
                        detail=stream_error_operator,
                        exc=exc,
                    )
                    if pending_ready:
                        yield pending_ready
                    # The line end is for a body that is no event stream: it was
                    # passed on as it came and may stop inside a line.
                    yield b"\n" + _error_frame("api_error", stream_error_message)
            except (asyncio.CancelledError, GeneratorExit):
                if stream_failed:
                    # Failed before the client left: it keeps that status.
                    raise
                stream_cancelled = True
                # The client went away (its task is cancelled, or this
                # generator closed), or the gateway's own deadline cancelled
                # the response. Neither is the upstream's failure, so the stream
                # is not marked failed and is billed as before; but its row is
                # not a 200 either. 499 or 504, as the chat surface logs them.
                timed_out = False
                if ctx.timeout_probe is not None:
                    with contextlib.suppress(Exception):
                        timed_out = bool(ctx.timeout_probe())
                stream_status_code = 504 if timed_out else 499
                raise
            finally:
                if owns_endpoint_lifecycle:
                    prefill_load.release(prefill_lease)
                    health_registry.end_dispatch(dispatch_claim)
                latency_ms = int((time.time() - start) * 1000)
                if not spilled:
                    final_acc = _finalize_response_acc(response_acc)
                    raw_routing = request_usage.get(ROUTING_SINK_KEY)
                    (
                        served_provider,
                        served_pricing,
                        routed_metadata,
                        upstream_cost_usd,
                        routing_info,
                    ) = _resolve_messages_log_routing(
                        base_metadata=metadata,
                        raw_routing=raw_routing,
                        fallback_adapter=adapter,
                        router_exec=effective_router_exec,
                        canonical=canonical,
                        request_id=request_id,
                        router_dispatched=dispatcher is not None,
                    )
                    # A stream cut off before the upstream reported its usage
                    # bills the counts an adapter read so far, at least the
                    # output it relayed, or else an estimate, which counts the
                    # text a processor withheld; after reasoning the stream did
                    # not show, at least what the upstream can have generated
                    # (_hidden_reasoning_floor).
                    output_floor = NO_FLOOR
                    reported_usage = reported_prompt = None
                    if stream_cancelled and not stream_failed and upstream_dispatch.sent:
                        reported_usage = upstream_dispatch.reported_usage
                        if reported_usage and "completion_tokens" not in reported_usage:
                            # A Claude stream that has counted only its prompt yet.
                            reported_usage, reported_prompt = None, reported_usage
                    if (
                        stream_cancelled
                        and upstream_dispatch.sent
                        and not (stream_failed or usage_reported or reported_usage)
                    ):
                        try:
                            output_floor = _hidden_reasoning_floor(final_acc, upstream_dispatch)
                        except Exception:
                            # Billed without the floor rather than not at all.
                            logger.warning(
                                f"[{request_id}] hidden-reasoning floor failed, billed without it",
                                exc_info=True,
                            )
                    try:
                        if stream_failed:
                            # Not billed, so its row gets no usage, which its
                            # cost is computed from: an adapter whose upstream
                            # closed the body has reported what it read.
                            resolved_usage, usage_estimated = {}, False
                        elif not upstream_dispatch.sent:
                            resolved_usage, usage_estimated = request_usage, False
                        else:
                            withheld_text = upstream_dispatch.withheld_output
                            billed_usage, relayed_estimate_billed = _with_reported_usage(
                                request_usage,
                                reported_usage,
                                final_acc,
                                withheld_text=withheld_text,
                            )
                            resolved_usage, usage_estimated = _resolve_stream_usage(
                                billed_usage,
                                final_acc,
                                request_payload_for_log,
                                output_floor=output_floor.tokens,
                                withheld_text=withheld_text,
                                reported_prompt=reported_prompt,
                            )
                            usage_estimated = usage_estimated or relayed_estimate_billed
                    except Exception:
                        logger.debug(
                            f"[{request_id}] stream usage resolution failed", exc_info=True
                        )
                        resolved_usage, usage_estimated = request_usage, False
                    is_empty_completion = (
                        not stream_failed and not _accumulated_output_text(final_acc).strip()
                    )
                    if log_store:
                        log_metadata = (
                            {**routed_metadata, "usage_estimated": True}
                            if usage_estimated
                            else routed_metadata
                        )
                        if (
                            usage_estimated
                            and output_floor.tokens
                            and resolved_usage.get("output_tokens") == output_floor.tokens
                        ):
                            # The floor is what the output was billed at.
                            log_metadata = {
                                **log_metadata,
                                "usage_output_floor": output_floor.tokens,
                                "usage_output_floor_bound": output_floor.bound,
                            }
                        if is_empty_completion:
                            log_metadata = {**log_metadata, "empty_completion": True}
                        _schedule_log_store_task(
                            request_id=request_id,
                            model_id=canonical,
                            served_model_id=served_model_id,
                            provider=served_provider,
                            usage=resolved_usage,
                            latency_ms=latency_ms,
                            status_code=stream_status_code,
                            pricing=served_pricing,
                            metadata=log_metadata,
                            params=params_for_log,
                            prompt=messages_for_log,
                            response=final_acc,
                            request_payload=request_payload_for_log,
                            ttft_ms=ttft_ms,
                            upstream_cost_usd=None if stream_failed else upstream_cost_usd,
                            error=stream_error_message if stream_failed else None,
                            operator_error=stream_error_operator if stream_failed else None,
                            op_store=op_store,
                            user_id=user_ctx.get("user_id"),
                            completions_logger=completions_logger,
                            charge=not stream_failed,
                        )
                    if (
                        observation_router is not None
                        and not stream_cancelled
                        and not is_synthetic_probe
                        and ctx.shadow is None
                        and not isinstance(
                            stream_exception,
                            (
                                AllCircuitsOpenError,
                                TargetUnavailableError,
                                UnsupportedInputModalityError,
                            ),
                        )
                    ):
                        _record_messages_routewise_observation(
                            completions_logger=completions_logger,
                            routewise_router=observation_router,
                            canonical=canonical,
                            routing=routing_info if routing_info is not None else raw_routing,
                            request_id=request_id,
                            ttft_ms=ttft_ms,
                            total_latency_ms=(time.time() - start) * 1000,
                            usage_source=None if stream_failed else resolved_usage,
                            success=not stream_failed and not is_empty_completion,
                            exc=stream_exception if stream_failed else None,
                        )
                drop_tracebacks([stream_exception])
            if spilled and admission_spill is not None:
                # Nothing but keepalives has reached the client: the cloud's
                # answer is this stream's. The parent stream lease stays live
                # until _gen()'s outer finally, so _serve_on_cloud forks a
                # child execution cleanly from it.
                assert messages_stream is not None
                outcome = await _serve_on_cloud(admission_spill, fork_source=messages_stream)
                if isinstance(outcome, MessagesStream):
                    try:
                        async for frame in outcome.frames:
                            if outcome.admission_error is not None:
                                messages_stream.admission_error = outcome.admission_error
                            yield frame
                    finally:
                        await outcome.aclose()
                elif isinstance(outcome, MessagesError):
                    if resolved is not None:
                        messages_stream.admission_error = outcome
                    yield _error_frame(outcome.error_type, outcome.message)

        def _release_unstarted_stream() -> None:
            if owns_endpoint_lifecycle:
                health_registry.end_dispatch(dispatch_claim)

        messages_stream = MessagesStream(
            _gen(),
            headers=sse_headers,
            started=lambda: gen_started,
            release_unstarted=_release_unstarted_stream,
        )
        messages_stream.wait_for_admission = resolved is not None and admission_spill is not None
        return execution.handoff(messages_stream)

    prefill_lease = _begin_prefill()
    # This request's own sink: the adapter's OpenAI-shaped counts for the log,
    # kept out of the response the client receives.
    request_usage: dict[str, Any] = {}
    # Marked when the request leaves the gateway, for billing a cancellation.
    dispatch = dispatch_watch.DispatchRecord()

    def _log_and_observe_ns_failure(
        exc: BaseException,
        *,
        status_code: int,
        error_message: str,
        operator_error: str,
        observe: bool = True,
    ) -> None:
        raw_routing = request_usage.get(ROUTING_SINK_KEY) or getattr(exc, "_routing", None)
        (
            err_provider,
            err_pricing,
            err_metadata,
            _unused_cost,
            err_routing_info,
        ) = _resolve_messages_log_routing(
            base_metadata=metadata,
            raw_routing=raw_routing,
            fallback_adapter=adapter,
            router_exec=effective_router_exec,
            canonical=canonical,
            request_id=request_id,
            router_dispatched=dispatcher is not None,
        )
        if (
            observe
            and observation_router is not None
            and not is_synthetic_probe
            and ctx.shadow is None
        ):
            _record_messages_routewise_observation(
                completions_logger=completions_logger,
                routewise_router=observation_router,
                canonical=canonical,
                routing=err_routing_info if err_routing_info is not None else raw_routing,
                request_id=request_id,
                ttft_ms=None,
                total_latency_ms=(time.time() - start) * 1000,
                usage_source=None,
                success=False,
                exc=exc,
            )
        _log_failure(
            log_store,
            request_id=request_id,
            canonical=canonical,
            metadata=err_metadata,
            params_for_log=params_for_log,
            messages_for_log=messages_for_log,
            request_payload_for_log=request_payload_for_log,
            start=start,
            status_code=status_code,
            error_message=error_message,
            operator_error=operator_error,
            completions_logger=completions_logger,
            provider=err_provider,
            pricing=err_pricing,
            served_model_id=served_model_id,
        )
        drop_tracebacks([exc])

    try:
        gate_model_id = bound_bundle.model_id if bound_bundle is not None else canonical
        ns_ctx_entries: dict[str, Any] = {
            req_ctx.UPSTREAM_DISPATCH_RECORD: dispatch,
            **admission_terms,
        }
        if owns_endpoint_lifecycle and security_gate is not None and services.dispatch is None:
            security_gate.check_attempt(
                model_id=gate_model_id,
                endpoint_id=dispatch_endpoint_id,
                adapter=adapter,
                messages=prefill_messages,
                params={
                    "tools": prefill_tools,
                    "_estimated_input_tokens": prefill_tokens,
                },
                caller_role=caller_role_for_gate,
                model_role_exempt=model_role_exempt,
            )
            ns_ctx_entries[req_ctx.UPSTREAM_SEND_VALIDATOR] = lambda a, k=None: (
                security_gate.check_attempt(
                    model_id=gate_model_id,
                    endpoint_id=dispatch_endpoint_id,
                    adapter=a,
                    # The size alone, as for the stream above.
                    params={"_estimated_input_tokens": prefill_tokens},
                    caller_role=caller_role_for_gate,
                    model_role_exempt=model_role_exempt,
                    selected_api_key=k,
                )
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
        _record_dispatch_failure(
            dispatch_endpoint_id,
            reason="messages_exception",
            detail=operator_safe_error(exc),
            exc=exc,
        )
        _log_and_observe_ns_failure(
            exc,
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
        _record_dispatch_failure(
            dispatch_endpoint_id,
            reason="messages_exception",
            detail=operator_safe_error(exc),
            exc=exc,
        )
        _log_and_observe_ns_failure(
            exc,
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
        # A route with no key at all is unavailable until it holds one again,
        # not rate-limited: 503, and no Retry-After, since no wait brings a key
        # back the way the mute window brings back a muted one.
        no_key = isinstance(exc, KeyPoolEmpty)
        key_pool_status = 503 if no_key else 429
        error_message = scrub_error_for_user(None, request_id, key_pool_status)
        logger.warning(
            f"[{request_id}] Adapter messages() failed: "
            + ("no API key configured" if no_key else "key pool exhausted")
        )
        _record_dispatch_failure(
            dispatch_endpoint_id,
            reason="messages_exception",
            detail=operator_safe_error(exc),
            exc=exc,
        )
        _log_and_observe_ns_failure(
            exc,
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
        _record_dispatch_failure(
            dispatch_endpoint_id,
            reason="messages_exception",
            detail=operator_safe_error(exc),
            exc=exc,
        )
        _log_and_observe_ns_failure(
            exc,
            status_code=saturated_status,
            error_message=error_message,
            operator_error=operator_safe_error(exc),
        )
        return _messages_error(saturated_status, error_message, headers={"retry-after": "1"})
    except UnsupportedInputModalityError as exc:
        # As the stream answers it: nothing was sent, and it is not a 502 or a
        # failure of any endpoint. A ValueError, so it must come before the
        # generic handler below.
        error_message = unsupported_modality_refusal(
            asked_model, exc.modalities, request_id
        ).message
        logger.warning(f"[{request_id}] Routed messages() refused: {operator_safe_error(exc)}")
        _log_and_observe_ns_failure(
            exc,
            status_code=400,
            error_message=error_message,
            operator_error=operator_safe_error(exc),
            observe=False,
        )
        return _messages_error(400, error_message, error_type="invalid_request_error")
    except (AllCircuitsOpenError, TargetUnavailableError) as exc:
        refusal = _dispatch_unavailable()
        logger.warning(f"[{request_id}] Routed messages() unavailable: {operator_safe_error(exc)}")
        _log_and_observe_ns_failure(
            exc,
            status_code=503,
            error_message=refusal.message,
            operator_error=operator_safe_error(exc),
            observe=False,
        )
        return refusal
    except TimeoutError as exc:
        # A connection that timed out opening is a TimeoutError too, but nothing
        # was sent: an unreachable upstream (502), as a refused connection is,
        # which a batch retries. A 504 it takes for a generation past its limit.
        timeout_status = 502 if isinstance(exc, aiohttp.ConnectionTimeoutError) else 504
        error_message = scrub_error_for_user(None, request_id, timeout_status)
        logger.warning(f"[{request_id}] Adapter messages() timed out: {type(exc).__name__}")
        _record_dispatch_failure(
            dispatch_endpoint_id,
            reason="messages_exception",
            detail=operator_safe_error(exc),
            exc=exc,
        )
        _log_and_observe_ns_failure(
            exc,
            status_code=timeout_status,
            error_message=error_message,
            operator_error=operator_safe_error(exc),
        )
        return _messages_error(timeout_status, error_message)
    except Exception as exc:
        error_message = scrub_error_for_user(exc, request_id, 502)
        logger.exception(f"[{request_id}] Adapter messages() failed")
        _record_dispatch_failure(
            dispatch_endpoint_id,
            reason="messages_exception",
            detail=operator_safe_error(exc),
            exc=exc,
        )
        _log_and_observe_ns_failure(
            exc,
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
            (
                cancel_provider,
                cancel_pricing,
                cancel_metadata,
                _unused_cost,
                _unused_routing,
            ) = _resolve_messages_log_routing(
                base_metadata=metadata,
                raw_routing=request_usage.get(ROUTING_SINK_KEY),
                fallback_adapter=adapter,
                router_exec=effective_router_exec,
                canonical=canonical,
                request_id=request_id,
                router_dispatched=dispatcher is not None,
            )
            _finalize_cancelled_message(
                sent=dispatch.sent,
                timed_out=timed_out,
                adapter=adapter,
                canonical=canonical,
                request_id=request_id,
                request_payload=request_payload_for_log,
                messages_for_log=messages_for_log,
                metadata=cancel_metadata,
                params_for_log=params_for_log,
                start=start,
                log_store=log_store,
                op_store=op_store,
                user_id=user_ctx.get("user_id"),
                completions_logger=completions_logger,
                provider_override=cancel_provider,
                pricing_override=cancel_pricing,
                served_model_id=served_model_id,
            )
        raise

    finally:
        if owns_endpoint_lifecycle:
            prefill_load.release(prefill_lease)
            health_registry.end_dispatch(dispatch_claim)

    if resp is _SPILLED and admission_spill is not None:
        # Declined by its admission process: the cloud serves it, and logs it.
        return await _serve_on_cloud(admission_spill, fork_source=execution)
    if owns_endpoint_lifecycle:
        health_registry.record_success(dispatch_endpoint_id, caller_id=req_ctx.caller())
    if auto_selection is not None and isinstance(resp, dict) and "model" in resp:
        resp["model"] = auto_selection.requested

    usage = (resp.get("usage") or {}) if isinstance(resp, dict) else {}
    usage_for_log = {
        field: usage_count(usage.get(field), field=field)
        for field in (
            "input_tokens",
            "output_tokens",
        )
    }
    for key in ("cache_read_input_tokens", "cache_creation_input_tokens"):
        cache_count = optional_token_count(usage.get(key))
        if cache_count is not None:
            usage_for_log[key] = cache_count
    if isinstance(request_usage.get(OPENAI_USAGE_SINK_KEY), dict):
        usage_for_log[OPENAI_USAGE_SINK_KEY] = request_usage[OPENAI_USAGE_SINK_KEY]
    latency_ms = int((time.time() - start) * 1000)
    raw_routing = request_usage.get(ROUTING_SINK_KEY)
    (
        provider,
        served_pricing,
        routed_metadata,
        upstream_cost_usd,
        routing_info,
    ) = _resolve_messages_log_routing(
        base_metadata=metadata,
        raw_routing=raw_routing,
        fallback_adapter=adapter,
        router_exec=effective_router_exec,
        canonical=canonical,
        request_id=request_id,
        router_dispatched=dispatcher is not None,
    )
    if log_store:
        _schedule_log_store_task(
            request_id=request_id,
            model_id=canonical,
            served_model_id=served_model_id,
            provider=provider,
            usage=usage_for_log,
            latency_ms=latency_ms,
            status_code=200,
            pricing=served_pricing,
            metadata=routed_metadata,
            params=params_for_log,
            prompt=messages_for_log,
            response=resp if isinstance(resp, dict) else None,
            request_payload=request_payload_for_log,
            upstream_cost_usd=upstream_cost_usd,
            op_store=op_store,
            user_id=user_ctx.get("user_id"),
            completions_logger=completions_logger,
        )
    if observation_router is not None and not is_synthetic_probe and ctx.shadow is None:
        _record_messages_routewise_observation(
            completions_logger=completions_logger,
            routewise_router=observation_router,
            canonical=canonical,
            routing=routing_info if routing_info is not None else raw_routing,
            request_id=request_id,
            ttft_ms=None,
            total_latency_ms=(time.time() - start) * 1000,
            usage_source=usage_for_log,
            success=True,
        )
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


#: Most text one count_tokens request tokenizes: about two million characters,
#: well past any model's context window and some 150 ms of the tokenizer pool.
#: A request within it is counted exactly as before; a larger one is sampled
#: (:func:`serving.utils.tokens.estimate_texts_tokens_bounded`).
COUNT_TOKENS_MAX_CHARS = 2_000_000


def _count_request_tokens(body: dict[str, Any]) -> int:
    """The ``input_tokens`` count_tokens reports for an Anthropic request body.

    The messages as translated for an OpenAI-backed upstream, with the
    reasoning that carries earlier turns' thinking (#2137) and the tool calls
    of earlier turns, plus the tool schemas, which are billed as input,
    approximated by their serialized size.
    Runs in the tokenizer pool, on a body no other code is using.
    """
    from serving.adapters.anthropic_translator import anthropic_request_to_openai

    oai_messages, oai_params = anthropic_request_to_openai(body)
    for message in oai_messages:
        for call in message.get("tool_calls", ()):
            # Decoded: the translation escapes a character outside ASCII, which
            # would count a Chinese one as several tokens.
            call["function"]["arguments"] = json.loads(call["function"]["arguments"])
    tools = oai_params.get("tools")
    return estimate_prompt_tokens_bounded(
        oai_messages,
        max_chars=COUNT_TOKENS_MAX_CHARS,
        extra_texts=(
            *tool_and_reasoning_texts(oai_messages),
            *([json.dumps(tools, ensure_ascii=False)] if tools else []),
        ),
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
