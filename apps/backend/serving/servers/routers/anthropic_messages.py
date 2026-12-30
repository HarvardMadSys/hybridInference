"""Anthropic Messages API northbound HTTP router.

Serves ``/v1/messages``, ``/anthropic/v1/messages``, ``/v1/messages/count_tokens``,
``/anthropic/v1/messages/count_tokens``, ``/anthropic/user/balance``, and the
path-aware HTTP / validation exception handlers. Request preparation, routing,
streaming, and post-dispatch billing/settlement live in
:mod:`serving.surfaces.messages` and :mod:`serving.protocols.anthropic`.
"""

from __future__ import annotations

import asyncio  # noqa: F401
import sys
import time  # noqa: F401
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from routing.prefill_load import estimate_prefill_tokens  # noqa: F401
from routing.routers import drop_tracebacks
from serving import spend_ledger  # noqa: F401
from serving.accounting import get_accounting_policy
from serving.adapters.anthropic_aliases import resolve_anthropic_alias
from serving.adapters.anthropic_translator import (
    OPENAI_USAGE_SINK_KEY,  # noqa: F401
    has_unreadable_document,
)
from serving.adapters.dispatch_watch import DispatchRecord  # noqa: F401
from serving.auto_mode import auto_mode_for
from serving.batch.attempts import (
    note_request_id,  # noqa: F401
    observe_billing,  # noqa: F401
)
from serving.exceptions import (
    conceal_served_model,
    generic_message_for_status,
    safe_detail_text,
)
from serving.experiments.edge import capture_for, note_error_answer
from serving.protocols.anthropic.accumulator import (
    _accumulated_output_text,  # noqa: F401
    _apply_sse_payload,  # noqa: F401
    _finalize_block,  # noqa: F401
    _finalize_response_acc,  # noqa: F401
    _hidden_reasoning_floor,  # noqa: F401
    _resolve_stream_usage,  # noqa: F401
    _with_reported_usage,  # noqa: F401
)
from serving.protocols.anthropic.sse_parser import _MessagesSSEParser  # noqa: F401
from serving.protocols.anthropic.token_count import (
    _ESTIMATE_CHAR_CAP,  # noqa: F401
    COUNT_TOKENS_MAX_CHARS,
    _bounded_text_tokens,  # noqa: F401
    _count_request_tokens as _protocol_count_request_tokens,
    _estimate_request_input_tokens,  # noqa: F401
    _shape_error,
    _unreadable_document_message,
)
from serving.protocols.request_limits import TooManyValues, messages_limit_problem
from serving.routing_runtime.checkout import checkout_model
from serving.schemas import message_modalities  # noqa: F401
from serving.servers.auth import (
    _next_utc_midnight,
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
from serving.servers.sse import MAX_FRAME_CHARS  # noqa: F401
from serving.servers.streaming_response import close_body
from serving.servers.surface_http import (
    ClientDisconnectedError,
    await_while_connected,
    client_origin,
    timeout_probe,
)
from serving.surfaces.context import ExecutionContext, admission_from, read_only
from serving.surfaces.messages import (
    execution as _messages_execution,
    preparation as _messages_preparation,
)
from serving.surfaces.messages.dispatch import _RoutedMessagesDispatcher  # noqa: F401
from serving.surfaces.messages.execution import (
    _KEEPALIVE_INTERVAL,  # noqa: F401
    _STREAM_SENTINEL,  # noqa: F401
    MALFORMED_BODY,
    MessagesConstraints,
    MessagesDispatch,  # noqa: F401
    MessagesError,
    MessagesOutcome,
    MessagesResponse,  # noqa: F401
    MessagesServices,
    MessagesStream,
    _execute_messages_bound,  # noqa: F401
    _execute_messages_entry,  # noqa: F401
    _load_stream_limits,  # noqa: F401
    _log_rejection,  # noqa: F401
    _messages_error,  # noqa: F401
    _rejection_source,  # noqa: F401
    execute_messages,
)
from serving.surfaces.messages.preparation import (
    _is_tool_safety_check,  # noqa: F401
    _maybe_reroute_small_reasoning_call,  # noqa: F401
    _pick_adapter_for_role,  # noqa: F401
    _pick_dispatch_adapter,  # noqa: F401
    _reroute_enabled,  # noqa: F401
    _resolve,
    may_reroute_small_call,  # noqa: F401
    prefill_inputs,  # noqa: F401
)
from serving.surfaces.messages.routewise_gate import (
    apply_reasoning_effort as _apply_reasoning_effort,  # noqa: F401
    copied_containers as _copied_containers,  # noqa: F401
    copy_messages_body as _copy_of,  # noqa: F401
    openai_response_format_from_output_config as _openai_response_format_from_output_config,  # noqa: F401
)
from serving.surfaces.messages.settlement import (
    _ERROR_TYPE_BY_STATUS,
    _log_upstream_status_error,  # noqa: F401
    _map_upstream_status,  # noqa: F401
    _schedule_log_store_task,  # noqa: F401
)
from serving.utils import context as req_ctx
from serving.utils.logging import get_logger
from serving.utils.tokens import (
    estimate_prompt_tokens_bounded,
    estimate_text_tokens,  # noqa: F401
    run_tokenization,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from fastapi.exceptions import RequestValidationError
    from fastapi.responses import StreamingResponse

logger = get_logger(__name__)
router = APIRouter()

# Dynamic app_config-backed globals (kept synced by _messages_execution._load_stream_limits
# and _messages_preparation._load_small_call_reroute without ast.ImportFrom binding).
_MAX_STREAM_IDLE = _messages_execution._MAX_STREAM_IDLE
_MAX_FIRST_FRAME_IDLE = _messages_execution._MAX_FIRST_FRAME_IDLE
_SMALL_MAXTOK_REROUTE_TARGET = _messages_preparation._SMALL_MAXTOK_REROUTE_TARGET
_SMALL_MAXTOK_THRESHOLD = _messages_preparation._SMALL_MAXTOK_THRESHOLD
_SMALL_MAXTOK_FLOOR = _messages_preparation._SMALL_MAXTOK_FLOOR

_ANTHROPIC_PATHS = ("/v1/messages", "/anthropic/")


def _anthropic_error(
    status: int,
    message: str,
    *,
    error_type: str | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Render an Anthropic JSON error response with auto-mode served models concealed."""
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


async def anthropic_aware_http_exception_handler(request: Request, exc: HTTPException):
    """Emit Anthropic-shaped errors on Anthropic routes and OpenRouter JSON elsewhere."""
    path = request.url.path
    is_anthropic = any(path.startswith(p) for p in _ANTHROPIC_PATHS)

    if isinstance(exc.detail, dict) and "error" in exc.detail:
        if is_anthropic:
            inner = exc.detail["error"]
            message: Any = None
            if isinstance(inner, dict):
                message = inner.get("message") or inner.get("code")
            elif isinstance(inner, str):
                message = inner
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
    log_http_error(request, exc, err_type)
    drop_tracebacks([exc])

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
    from serving.servers.middleware.error import _build_error_response

    content = _build_error_response(
        safe_detail_text(exc.detail, exc.status_code), code=exc.status_code, typ=err_type
    )
    return JSONResponse(
        status_code=exc.status_code, content=content, headers=dict(exc.headers or {})
    )


_MAX_REPORTED_VALIDATION_FIELDS = 10
_MAX_LOGGED_VALIDATION_ERRORS = 64
_MAX_VALIDATION_TEXT_CHARS = 256
_MAX_VALIDATION_LOC_PARTS = 32
_RAW_ERRORS_ATTR = "_errors"


def _short(value: Any) -> Any:
    """Return *value*, truncated to :data:`_MAX_VALIDATION_TEXT_CHARS` when longer text."""
    if isinstance(value, str) and len(value) > _MAX_VALIDATION_TEXT_CHARS:
        return value[:_MAX_VALIDATION_TEXT_CHARS] + "…"
    return value


def _bounded_loc(loc: Any) -> Any:
    """Return *loc* bounded by segment count and per-segment character length."""
    if not isinstance(loc, tuple | list):
        return _short(loc)
    if len(loc) <= _MAX_VALIDATION_LOC_PARTS and not any(
        isinstance(part, str) and len(part) > _MAX_VALIDATION_TEXT_CHARS for part in loc
    ):
        return loc
    return tuple(_short(part) for part in loc[:_MAX_VALIDATION_LOC_PARTS])


def _logged_validation_error(error: Any) -> Any:
    """Return bounded ``type``, ``loc``, and ``msg`` fields of a validation error for logging."""
    if not isinstance(error, dict):
        return "<error>"
    logged = {key: _short(error[key]) for key in ("type", "loc", "msg") if key in error}
    if "loc" in logged:
        logged["loc"] = _bounded_loc(error["loc"])
    return logged


def _validation_field_paths(errors: list[Any] | None) -> list[str]:
    """Return bounded ``loc`` paths of validation errors without reading submitted ``input``."""
    paths: list[str] = []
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


def _unrenderable_validation_detail(exc: RequestValidationError, failure: str | None) -> str:
    """Describe a validation error whose ``errors()`` raised without echoing submitted values."""
    if failure is None:
        return "Invalid request"
    detail = f"Invalid request (validation errors unrenderable: {failure})"
    try:
        raw = getattr(exc, _RAW_ERRORS_ATTR, None)
        fields = _validation_field_paths(raw if isinstance(raw, list) else None)
    except Exception:
        fields = []
    if fields:
        detail += f"; fields: {', '.join(fields)}"
    return detail


async def anthropic_aware_validation_exception_handler(
    request: Request, exc: RequestValidationError
):
    """Render 422 validation errors with ``loc`` paths only, never echoing submitted ``input``."""
    errors: list[Any] | None
    errors_failure: str | None = None
    try:
        errors = exc.errors()
    except Exception as render_exc:
        errors = None
        errors_failure = type(render_exc).__name__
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


def render_messages_http(
    outcome: MessagesOutcome, *, first_frame: bytes | None = None
) -> JSONResponse | StreamingResponse:
    """Convert a :data:`MessagesOutcome` into the HTTP response sent by Messages routes."""
    if isinstance(outcome, MessagesStream):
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
        return JSONResponse(
            status_code=outcome.status, content=outcome.body(), headers=outcome.headers
        )
    return JSONResponse(content=outcome.body)


async def _unstarted_stream_release() -> AsyncIterator[list[MessagesStream]]:
    """Request-scoped dependency releasing any stream abandoned before ASGI iteration began."""
    held: list[MessagesStream] = []
    try:
        yield held
    finally:
        for stream in held:
            stream.release_if_unstarted()
            if stream.wait_for_admission:
                await close_body(stream.frames, quiet=True)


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
    """Handle Anthropic Messages API requests via :func:`execute_messages`."""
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
    """Commit public and Playground HTTP responses after the shared admission check."""
    if isinstance(outcome, MessagesStream):
        try:
            streams.append(outcome)
        except BaseException:
            await outcome.aclose()
            raise
        if outcome.wait_for_admission:
            try:
                first = await await_while_connected(request, anext(outcome.frames, None))
            except ClientDisconnectedError:
                return JSONResponse(status_code=499, content=None)
            if outcome.admission_error is None:
                return render_messages_http(outcome, first_frame=first)
            outcome = outcome.admission_error
    if isinstance(outcome, MessagesError):
        note_error_answer(request, status=outcome.status, error=outcome.message)
    return render_messages_http(outcome)


@router.post("/v1/messages/count_tokens", response_model=None)
@router.post("/anthropic/v1/messages/count_tokens", response_model=None)
async def anthropic_count_tokens(
    request: Request,
    user_ctx: dict = Depends(verify_api_key),
    router_exec=Depends(get_router),
    model_visibility_resolver=Depends(get_model_visibility_resolver),
    _slot: None = Depends(enforce_count_tokens_concurrency),
):
    """Handle Anthropic ``POST /v1/messages/count_tokens`` requests."""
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
                if has_unreadable_document(body) and all(
                    entry[0].native_format == "openai" for entry in route.adapters
                ):
                    return _anthropic_error(400, _unreadable_document_message(model_id))
    except HTTPException as exc:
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
    """Return the caller's *name* (``quota_daily_cost``, ``spent_today``) in ledger units."""
    policy = get_accounting_policy()
    if policy.native and user_ctx.get(name) is not None:
        return policy.number(user_ctx[name])
    return policy.in_ledger(user_ctx.get(f"{name}_usd") or 0.0)


@router.get("/anthropic/user/balance")
async def anthropic_user_balance(
    user_ctx: dict = Depends(verify_api_key_for_balance),
):
    """Return the caller's remaining daily quota as an Anthropic-surface balance check."""
    policy = get_accounting_policy()
    if not user_ctx.get("authenticated"):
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
    remaining = round(unrounded, 4)
    native = (
        {
            "balance": str(unrounded),
            "daily_limit": str(daily_limit),
            "spent_today": str(spent_today),
        }
        if policy.native
        else {}
    )
    return JSONResponse(
        content={
            "is_available": (unrounded if policy.native else remaining) > 0,
            "currency": policy.currency,
            **native,
            "balance_usd": round(policy.usd_value(unrounded), 4) if policy.native else remaining,
            "daily_limit_usd": round(policy.usd_value(daily_limit), 4),
            "spent_today_usd": round(policy.usd_value(spent_today), 4),
            "reset_at": _next_utc_midnight().isoformat(),
        }
    )
