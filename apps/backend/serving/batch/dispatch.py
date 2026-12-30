"""Run one batch item through the execution function of its target.

A batch item is served by the same protocol execution its online route calls
(issue #1690), so model access, routing (and the router's own fallback and
circuit breaking), cost accounting and request logging apply to it unchanged:

=================  ==========================================================
target             execution
=================  ==========================================================
``chat``           ``completions.execute_chat`` (``ChatOptions.batch()``)
``completions``    ``completions.execute_chat`` (``ChatOptions.text()``)
``embeddings``     ``embeddings.execute_embeddings``
``messages``       ``anthropic_messages.execute_messages``
``responses``      ``responses.execute_responses`` (no response store)
=================  ==========================================================

No HTTP request is built and no route handler is called. What the HTTP stack
provides around a route is provided here instead:

* a request scope, opened as ``RequestIdMiddleware`` opens one, in a context of
  its own, so nothing leaks between items or into the worker;
* the caller role, published as ``verify_api_key`` publishes it, so the
  upstream key pool keeps keys reserved for a higher tier away from batch
  traffic exactly as it does from the owner's own requests;
* the execution context: the owner as authenticated for this attempt, an
  origin with no network peer (a batch item must never pass for a trusted or
  loopback caller: its client is ``"unknown"``, unresolved, so its routing
  affinity follows the owner's key), no interactive admission, and the batch
  attribution its ``api_logs`` rows carry;
* the item's body with ``stream`` forced off, and for a Messages item the
  constraints it was admitted under (served as written, on its model, under its
  stored ``anthropic-version``);
* the serialization the route applies to the execution's answer.

The answer leaves here as the JSON text its batch item stores
(:class:`~serving.storage.batch_store.EncodedResponse`), so the decoded answer
and its serialized copy, several times larger, are gone before the worker
waits for the database to record it.

The execution's own billing point reports what it charged
(:mod:`serving.batch.attempts`); nothing here charges anything.

Whether an item runs at all -- its owner re-authenticated, the owner's
batch quota, the model's capacity and the lease held -- is the worker's
decision (:mod:`serving.batch.scheduler`).
"""

from __future__ import annotations

import asyncio
import contextvars
import datetime as dt
import json
import math
import secrets
from dataclasses import dataclass, replace
from typing import Any

import aiohttp
import anyio
from fastapi import HTTPException
from pydantic import ValidationError

from routing.routers import AllCircuitsOpenError, TargetUnavailableError, drop_tracebacks
from serving.adapters.key_pool import KeyPoolEmpty
from serving.adapters.upstream_limiter import EngineDeclined
from serving.batch.admission import has_invalid_unicode
from serving.batch.attempts import observing
from serving.batch.targets import TARGET_PATHS
from serving.config.batch_routes import (
    BATCH_PAUSED_RETRY_SECONDS,
    BATCH_ROUTE_PAUSED,
    BatchRoutesPaused,
)
from serving.exceptions import (
    model_queued_cause,
    safe_detail_text,
    scrub_error_for_user,
    upstreams_only_refused,
)
from serving.experiments.edge import batch_copy
from serving.pricing import get_pricing_snapshot
from serving.schemas import ChatCompletionResponse, EmbeddingRequest
from serving.servers.auth import publish_caller_role
from serving.servers.deps import get_completions_logger, get_cost_tracker, get_pricing_lookup
from serving.storage.batch_store import (
    TARGET_CHAT,
    TARGET_COMPLETIONS,
    TARGET_EMBEDDINGS,
    TARGET_MESSAGES,
    TARGET_RESPONSES,
    EncodedResponse,
    encode_response,
)
from serving.storage.utils import json_safe
from serving.surfaces.context import (
    UNTRACKED,
    BatchAttribution,
    ClientOrigin,
    ExecutionContext,
    read_only,
)
from serving.utils import context as req_ctx
from serving.utils.logging import get_logger
from serving.utils.request_ip import ClientIpInfo
from serving.utils.token_utils import extract_cache_tokens

logger = get_logger(__name__)

#: User agent of every request the batch worker runs, as ``api_logs`` records it.
BATCH_USER_AGENT = "hybridinference-batch/1.0"

# Statuses an execution answers with when an upstream call was made but its
# answer lost (a gateway timeout, a broken connection, an internal failure after
# sending): the attempt's cost is unknown, not zero.
_UNCERTAIN_STATUSES = frozenset({500, 502, 504})

# Statuses besides 5xx on which the same request may well succeed later (529:
# Anthropic's "overloaded").
_RETRYABLE_STATUSES = frozenset({408, 425, 429})

#: Seconds before an item answered "model queued" is tried again when the
#: upstream named no ``Retry-After`` of its own.
MODEL_QUEUED_RETRY_SECONDS = 120.0
#: Keep upstream hints within the longest supported batch window. A bogus
#: header must not overflow datetime arithmetic or hold a model forever.
MAX_MODEL_QUEUED_RETRY_SECONDS = 168 * 3600.0

#: A provider's statuses that refuse this gateway's own account, never the
#: owner's request, so a later attempt can succeed once an operator fixes it:
#: the unambiguous credential challenges (401, 407; see
#: ``routing.endpoint_health._AUTH_MISCONFIG_STATUSES``) and an account out of
#: credit (402). Not 403, which providers also answer to one request (content
#: policy, a safety block, a region) that no retry would change.
_PROVIDER_ACCOUNT_STATUSES = frozenset({401, 402, 407})

_ERROR_CODES: dict[int, str] = {
    400: "invalid_request",
    401: "forbidden",
    403: "forbidden",
    404: "model_not_found",
    408: "timeout",
    413: "invalid_request",
    422: "invalid_request",
    425: "rate_limited",
    429: "rate_limited",
    503: "service_unavailable",
    504: "timeout",
    529: "service_unavailable",
}

# Who a batch item's request comes from, as client-IP resolution
# (serving/utils/request_ip.py) would answer it. No network peer: unknown and
# unresolved, never a loopback, private or trusted-proxy address. Supplied
# rather than resolved because resolving a request without a peer logs
# ``client_ip_resolution_unresolved``, the signal for degraded client
# provenance, and batch traffic would flood it with one line per item.
_BATCH_CLIENT = ClientIpInfo(
    client_ip="unknown",
    peer_ip="unknown",
    source="batch",
    trusted_proxy_headers=False,
    resolved=False,
)


@dataclass(frozen=True)
class DispatchResult:
    """How one attempt at a batch item went.

    ``response`` is the target's response body on success, encoded as the
    item stores it (``usage`` holds the part of it the worker reads). On failure,
    ``error`` is ``{"code", "message", "status"}`` (plus ``"anthropic"``, the
    Anthropic error object, for a Messages item) and ``retryable`` says whether
    the same request may succeed if sent again. ``request_id`` is the
    ``api_logs`` id of the request, once the execution got far enough to log it.
    ``cost_status`` is ``billed`` (``cost_usd`` was charged), ``not_billed`` or
    ``unknown``.
    ``cached_tokens`` is the part of ``prompt_tokens`` the upstream served from
    its prompt cache, or None when the usage reports nothing about caching.
    ``requeue_after`` is set when the model's upstream answered that the model
    is queued for capacity: the item is to wait that many seconds and run
    again, without the attempt counting. ``timed_out`` says the attempt ran out
    of time (a 504, the upstream call's own timeout, or the item's deadline):
    the request is generating longer than any limit allows, and sent again it
    most likely would again. ``paused`` says the model's only batch routes are
    lab routes switched off (``serving.config.batch_routes``): nothing was sent,
    and the item waits ``requeue_after`` seconds without the attempt counting,
    and without holding the model as a queued upstream does.
    """

    status_code: int
    response: EncodedResponse | None = None
    error: dict[str, Any] | None = None
    retryable: bool = False
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cost_usd: float | None = None
    request_id: str | None = None
    usage: dict[str, Any] | None = None
    cost_status: str = "not_billed"
    cached_tokens: int | None = None
    requeue_after: float | None = None
    timed_out: bool = False
    paused: bool = False


async def dispatch_item(
    *,
    app: Any,
    services: Any,
    user_ctx: dict[str, Any],
    body: dict[str, Any],
    batch_id: str,
    target: str = TARGET_CHAT,
    item_id: int | None = None,
    attempt: int | None = None,
    protocol_profile: str | None = None,
    timeout_s: float | None = None,
    spend_reservation: Any = None,
    more_queued: bool | None = None,
) -> DispatchResult:
    """Run one batch item's request and report how it went. Never raises.

    Args:
        app: The FastAPI application, whose services the routes read their
            auto-mode configuration and rejection-log destination from.
        services: The application's services.
        user_ctx: The owner's user context for this attempt, as
            :func:`serving.servers.auth.authenticate_stored_key` returned it.
        body: The item's request body for *target*.
        batch_id: The item's batch, recorded in ``api_logs.batch_job_id``.
        target: ``chat``, ``completions``, ``embeddings``, ``messages`` or
            ``responses``.
        item_id: The item, recorded in the log row's metadata.
        attempt: The attempt number, recorded likewise.
        protocol_profile: The ``anthropic-version`` of a Messages item.
        timeout_s: How long the attempt may run before it is abandoned as a
            timeout; ``None`` for no limit beyond the upstream timeouts.
        spend_reservation: The attempt's shared spend reservation, if any:
            published in its request scope so the costs it records are settled
            with it (``req_ctx.SPEND_RESERVATION``).
        more_queued: Whether other items of the model were queued when this one
            was claimed: published in its request scope
            (``req_ctx.BATCH_MORE_QUEUED``) for an on-demand route's proxy.
            None publishes nothing.

    Returns:
        The outcome. Cancellation still propagates, as it must.
    """
    # A task of its own, in an empty context: the request scope it opens can
    # neither leak into the caller's context nor inherit anything from it.
    return await asyncio.create_task(
        _dispatch(
            app=app,
            services=services,
            user_ctx=user_ctx,
            body=body,
            batch_id=batch_id,
            target=target,
            item_id=item_id,
            attempt=attempt,
            protocol_profile=protocol_profile,
            timeout_s=timeout_s,
            spend_reservation=spend_reservation,
            more_queued=more_queued,
        ),
        name=f"batch_dispatch:{batch_id}",
        context=contextvars.Context(),
    )


async def _dispatch(
    *,
    app: Any,
    services: Any,
    user_ctx: dict[str, Any],
    body: dict[str, Any],
    batch_id: str,
    target: str,
    item_id: int | None,
    attempt: int | None,
    protocol_profile: str | None,
    timeout_s: float | None,
    spend_reservation: Any = None,
    more_queued: bool | None = None,
) -> DispatchResult:
    if not isinstance(body, dict):
        return _failure(400, "The request body must be a JSON object.")
    executor = _EXECUTORS.get(target)
    if executor is None:
        return _failure(400, f"Unsupported batch target {target!r}.")
    request_body = {**body, "stream": False} if target != TARGET_EMBEDDINGS else dict(body)
    try:
        json.dumps(request_body)
    except (TypeError, ValueError):
        return _failure(400, "The request body is not valid JSON.")

    scope_request_id = secrets.token_hex(12)
    seed: dict[str, Any] = {
        "request_id": scope_request_id,
        "client_user_agent": BATCH_USER_AGENT,
        "pricing_time": dt.datetime.now(dt.UTC),
        "pricing_snapshot": get_pricing_snapshot(),
    }
    if spend_reservation is not None and getattr(spend_reservation, "charge", None) is not None:
        seed[req_ctx.SPEND_RESERVATION] = spend_reservation
    if more_queued is not None:
        seed[req_ctx.BATCH_MORE_QUEUED] = more_queued
    result: Any = None
    # The upstream may have run, and charged, without its billing point reporting it:
    # an attempt abandoned at its deadline, or one that crashed.
    uncertain = False
    # For an upstream 4xx, the final refusal decides retryability. Only the
    # entire attempt history can tell us that nothing may have been billed.
    only_refused: bool | None = None
    deadline = anyio.move_on_after(timeout_s)
    with observing() as observer:
        try:
            # The scope RequestIdMiddleware opens for an HTTP request.
            req_ctx.reset_request_scope(**seed)
            publish_caller_role(user_ctx)
            ctx = ExecutionContext(
                user_ctx=read_only(user_ctx),
                origin=ClientOrigin.for_batch(
                    path=TARGET_PATHS[target], ip=_BATCH_CLIENT, user_agent=BATCH_USER_AGENT
                ),
                # Not interactive traffic: the worker's own admission (the
                # owner's batch quota, the model's capacity, the lease) holds it.
                admission=UNTRACKED,
                batch=BatchAttribution(batch_id, item_id, attempt),
                # Whether the item's own deadline cut it off: what an online
                # request's probe says of ``TimeoutMiddleware``'s.
                timeout_probe=lambda: deadline.cancel_called,
            )
            with deadline:
                # An experiment may copy the item (serving.experiments.edge),
                # in its own scope and as its owner, as it copies a request.
                async with batch_copy(
                    services,
                    target=target,
                    body=request_body,
                    raw_body=lambda: json.dumps(request_body).encode(),
                    origin=ctx.origin,
                    user_ctx=user_ctx,
                    batch=ctx.batch,
                    timed_out=lambda: deadline.cancel_called,
                ):
                    result = await executor(
                        services, ctx, request_body, app=app, protocol_profile=protocol_profile
                    )
        except HTTPException as exc:
            if deadline.cancel_called:
                outcome, uncertain = _TIMED_OUT, True
            elif isinstance(exc.__cause__, BatchRoutesPaused):
                outcome = _paused(_detail_message(exc.detail, exc.status_code))
            elif (queued := model_queued_cause(exc)) is not None:
                outcome = _model_queued(queued, _detail_message(exc.detail, exc.status_code))
            elif (refused := _upstream_client_error(exc)) is not None:
                only_refused = upstreams_only_refused(refused)
                if refused.status in _PROVIDER_ACCOUNT_STATUSES:
                    # Retry a refusal of the operator's account, not the owner's
                    # request: a batch can outlive the account being fixed.
                    outcome = _failure(
                        502,
                        f"The model's provider refused this gateway's account (HTTP {refused.status}).",
                    )
                else:
                    outcome = _failure(
                        exc.status_code, _detail_message(exc.detail, exc.status_code)
                    )
            elif _caused_by_timeout(exc):
                # The surface answers its upstream call's own timeout with the
                # status it finds on the exception, 500 when there is none, and
                # a generic "Internal server error". The result says what it was.
                outcome = _UPSTREAM_TIMED_OUT
            elif _no_route(exc):
                outcome = _failure(503, _no_route_message(request_body))
            else:
                outcome = _failure(exc.status_code, _detail_message(exc.detail, exc.status_code))
            drop_tracebacks([exc])
        except Exception as exc:
            uncertain = True
            if deadline.cancel_called:
                outcome = _TIMED_OUT
            else:
                logger.exception(
                    "batch item dispatch failed unexpectedly (batch %s)",
                    batch_id,
                    extra={"event": "batch_dispatch_error", "error_type": type(exc).__name__},
                )
                outcome = _failure(500, scrub_error_for_user(exc, None, 500))
        else:
            if deadline.cancelled_caught:
                outcome, uncertain = _TIMED_OUT, True
            else:
                try:
                    outcome = _completed(target, result)
                    if target == TARGET_MESSAGES:
                        only_refused = _messages_only_refused(result)
                except Exception as exc:
                    # Inference already returned (and may have been billed).
                    # Leaving this claim to its lease would run it again; the
                    # serialization failure is final, with the billing report
                    # below retained even when its answer cannot be stored.
                    logger.warning(
                        "batch item response could not be rendered (batch %s)",
                        batch_id,
                        extra={
                            "event": "batch_response_encoding_error",
                            "error_type": type(exc).__name__,
                        },
                        exc_info=True,
                    )
                    outcome = replace(
                        _failure(502, "The upstream response could not be encoded as JSON."),
                        retryable=False,
                    )
        request_id = observer.request_id or _logged_request_id(scope_request_id)
        cost_usd: float | None = None
        if observer.billed:
            cost_status = "billed" if observer.cost_known else "unknown"
            cost_usd = observer.cost_usd
        elif only_refused is not None:
            cost_status = "not_billed" if only_refused else "unknown"
        elif uncertain or outcome.error is None or outcome.status_code in _UNCERTAIN_STATUSES:
            # Served (or perhaps served) but never priced by its billing point:
            # unknown, never zero. A gateway timeout or a broken connection
            # answered as 502/504 is the same: the upstream may have finished,
            # and charged, after the answer was lost.
            cost_status = "unknown"
        else:
            # The execution answered with an error; the surfaces bill only success.
            cost_status = "not_billed"
        # The target's own usage object (native shape) when the response has one.
        usage = outcome.usage or observer.usage
    prompt_tokens, completion_tokens = _usage_tokens(usage, outcome)
    cached_tokens = extract_cache_tokens(usage)[0] if isinstance(usage, dict) else None
    return replace(
        outcome,
        cost_usd=cost_usd,
        cost_status=cost_status,
        request_id=request_id,
        usage=usage,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cached_tokens=cached_tokens if cached_tokens is not None else outcome.cached_tokens,
    )


# -- executors: one per target, each calling its protocol's execution -----------


async def _run_chat(
    services: Any, ctx: ExecutionContext, body: dict, *, app: Any, protocol_profile: str | None
) -> Any:
    from serving.servers.routers.completions import ChatOptions, ChatStream, execute_chat

    outcome = await execute_chat(
        body, ctx, await _chat_services(services, app), ChatOptions.batch()
    )
    if isinstance(outcome, ChatStream):
        # Never expected (stream is forced off); closed here, answered as a 502.
        await outcome.aclose()
    return outcome


async def _run_completions(
    services: Any, ctx: ExecutionContext, body: dict, *, app: Any, protocol_profile: str | None
) -> Any:
    """Serve a text completion as ``/v1/completions`` serves one, with no runtime settings.

    Its prompt reaches the engine untemplated, on the batch routes that serve a
    text completion; the answer is a ``text_completion``.
    """
    from fastapi import HTTPException

    from serving.protocols.text_completions import TextCompletionRequestError, chat_request
    from serving.servers.routers.completions import ChatOptions, ChatStream, execute_chat

    try:
        chat_body, text = chat_request(body)
    except TextCompletionRequestError as exc:
        # Admitted when the batch was created; refused as the route refuses it.
        raise HTTPException(400, exc.message) from None
    outcome = await execute_chat(
        chat_body, ctx, await _chat_services(services, app), ChatOptions.text(None, text)
    )
    if isinstance(outcome, ChatStream):
        # Never expected (stream is forced off); closed here, answered as a 502.
        await outcome.aclose()
    return outcome


async def _chat_services(services: Any, app: Any) -> Any:
    """The services the chat route would serve with, from the application's own."""
    from serving.servers.routers.completions import ChatServices

    return ChatServices(
        router=services.router,
        model_router_registry=getattr(services, "model_router_registry", None),
        visibility=getattr(services, "model_visibility_resolver", None),
        log_store=getattr(services, "log_store", None),
        completions_logger=await get_completions_logger(services),
        pricing_lookup=await get_pricing_lookup(services),
        cost_tracker=await get_cost_tracker(services),
        # The services the route reads off its application: auto-mode config and
        # live routing table.
        app_services=getattr(getattr(app, "state", None), "services", None) or services,
    )


async def _run_embeddings(
    services: Any, ctx: ExecutionContext, body: dict, *, app: Any, protocol_profile: str | None
) -> Any:
    from serving.routing_runtime.view import resolve_active_live_routing_table
    from serving.servers.routers.embeddings import EmbeddingServices, execute_embeddings

    try:
        payload = EmbeddingRequest.model_validate(body)
    except ValidationError as exc:
        raise HTTPException(400, "The request is not a valid embeddings request.") from exc
    app_services = getattr(getattr(app, "state", None), "services", None) or services
    embedding_adapters = (
        {}
        if resolve_active_live_routing_table(app_services, services.router) is not None
        else (getattr(services, "embedding_adapters", None) or {})
    )
    return await execute_embeddings(
        payload,
        body,
        ctx,
        EmbeddingServices(
            embedding_adapters=embedding_adapters,
            # The access gate recorded on the router (refusing a model without
            # one) and its runtime overrides apply as on /v1/embeddings.
            router=services.router,
            visibility=getattr(services, "model_visibility_resolver", None),
            log_store=getattr(services, "log_store", None),
            completions_logger=await get_completions_logger(services),
            op_store=getattr(services, "operational_store", None),
            runtime_settings=None,
            app_services=app_services,
        ),
    )


async def _run_messages(
    services: Any, ctx: ExecutionContext, body: dict, *, app: Any, protocol_profile: str | None
) -> Any:
    from serving.servers.routers.anthropic_messages import (
        MessagesConstraints,
        MessagesServices,
        MessagesStream,
        execute_messages,
    )

    outcome = await execute_messages(
        body,
        ctx,
        MessagesServices(
            router=services.router,
            log_store=getattr(services, "log_store", None),
            op_store=getattr(services, "operational_store", None),
            visibility=getattr(services, "model_visibility_resolver", None),
            completions_logger=await get_completions_logger(services),
            # The services the Messages route reads off its application: the
            # auto-mode configuration, live routing table, and rejection logging.
            app_services=getattr(getattr(app, "state", None), "services", None) or services,
        ),
        # Served only by an adapter that takes the item as written, never
        # rerouted, under the anthropic-version the batch was created with.
        MessagesConstraints.for_batch_item(body, protocol_profile),
    )
    if isinstance(outcome, MessagesStream):
        # Never expected (stream is forced off); its health claim is released
        # here, in the item's own scope, and the attempt answered as a 502.
        await outcome.aclose()
    return outcome


async def _run_responses(
    services: Any, ctx: ExecutionContext, body: dict, *, app: Any, protocol_profile: str | None
) -> Any:
    from serving.servers.routers.responses import (
        ResponsesServices,
        ResponsesStream,
        execute_responses,
    )

    outcome = await execute_responses(
        body,
        ctx,
        ResponsesServices(
            chat=await _chat_services(services, app),
            # Never stored: a batch Responses request is independent (see targets).
            response_store=None,
        ),
    )
    if isinstance(outcome, ResponsesStream):
        # Never expected (stream is forced off); closed here, answered as a 502.
        try:
            await outcome.events.aclose()
        finally:
            if outcome.chat_stream is not None:
                await outcome.chat_stream.aclose()
    return outcome


#: Each target's executor: its protocol's execution function, with no request.
_EXECUTORS = {
    TARGET_CHAT: _run_chat,
    TARGET_COMPLETIONS: _run_completions,
    TARGET_EMBEDDINGS: _run_embeddings,
    TARGET_MESSAGES: _run_messages,
    TARGET_RESPONSES: _run_responses,
}


def _client_body(result: dict[str, Any]) -> dict[str, Any]:
    """Return the body ``POST /v1/chat/completions`` would have sent for *result*.

    The route serializes the execution's answer through its response model
    (``ChatCompletionResponse``, ``exclude_none``); a direct call skips that,
    so it is applied here. A result the model rejects is kept as it came rather
    than dropped: the request was served, and billed.
    """
    try:
        return ChatCompletionResponse.model_validate(result).model_dump(
            mode="json", exclude_none=True
        )
    except ValidationError:
        logger.warning(
            "batch item response does not match the chat completion schema; stored as returned",
            extra={"event": "batch_response_unvalidated"},
        )
        return json_safe(result)


def _logged_request_id(scope_request_id: str) -> str | None:
    """Return the ``api_logs`` request id the execution published, if it got that far.

    The execution publishes its own id over the scope's once it has passed its
    early checks (unknown model, access, modality); a request refused before
    that has none to report.
    """
    published = req_ctx.get().get("request_id")
    if isinstance(published, str) and published != scope_request_id:
        return published
    return None


def _detail_message(detail: Any, status_code: int) -> str:
    """Return the message an ``HTTPException`` detail carries for the caller.

    The same text the route's error envelope would show: an ``{"error": {...}}``
    detail is passed through as the body, anything else goes through
    :func:`serving.exceptions.safe_detail_text`.
    """
    if isinstance(detail, dict) and isinstance(detail.get("error"), dict):
        message = detail["error"].get("message")
        if isinstance(message, str) and message:
            return message
    return safe_detail_text(detail, status_code)


def _error_code(status_code: int) -> str:
    """Return the batch error code for an HTTP status."""
    code = _ERROR_CODES.get(status_code)
    if code is not None:
        return code
    return "upstream_error" if status_code >= 500 else "invalid_request"


def _upstream_client_error(exc: BaseException) -> aiohttp.ClientResponseError | None:
    """The upstream 4xx behind *exc*, if any.

    Follow only ``__cause__``: the ``__context__`` of a fallback's error is
    the failure of the route tried before it.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, aiohttp.ClientResponseError) and 400 <= current.status < 500:
            return current
        seen.add(id(current))
        current = current.__cause__
    return None


def _failure(
    status_code: int, message: str, *, anthropic: dict[str, Any] | None = None
) -> DispatchResult:
    """Return a failed attempt with *status_code*, retryable when that status is."""
    error: dict[str, Any] = {
        "code": _error_code(status_code),
        "message": message,
        "status": status_code,
    }
    if anthropic is not None:
        error["anthropic"] = anthropic
    return DispatchResult(
        status_code=status_code,
        error=error,
        retryable=status_code >= 500 or status_code in _RETRYABLE_STATUSES,
        timed_out=status_code == 504,
    )


def _caused_by_timeout(exc: BaseException) -> bool:
    """Whether an execution's error was raised from the upstream call timing out.

    The chat surface answers an upstream timeout with the status it can find on
    the exception, 500 when there is none, and chains the timeout as the
    HTTPException's cause.

    Not a connection that timed out opening (``aiohttp.ConnectionTimeoutError``,
    a ``TimeoutError`` too): nothing was sent, so it says nothing about how long
    a generation runs, and is retried like a refused connection.
    """
    cause = exc.__cause__
    if isinstance(cause, aiohttp.ConnectionTimeoutError):
        return False
    return isinstance(cause, (TimeoutError, asyncio.TimeoutError))


def _model_queued(exc: BaseException, message: str) -> DispatchResult:
    """Return an attempt the model's upstream answered "model queued".

    The model's on-demand deployment is waiting for capacity. Nothing ran, so
    the attempt is not billed and does not count: the item waits for the
    upstream's ``Retry-After`` (``MODEL_QUEUED_RETRY_SECONDS`` without a valid
    one), capped at the longest supported batch window, and runs again for as
    long as its batch's completion window lasts.
    """
    try:
        retry_after = float(getattr(exc, "retry_after", None))
    except (TypeError, ValueError, OverflowError):
        retry_after = MODEL_QUEUED_RETRY_SECONDS
    if not math.isfinite(retry_after) or retry_after < 0:
        retry_after = MODEL_QUEUED_RETRY_SECONDS
    retry_after = min(retry_after, MAX_MODEL_QUEUED_RETRY_SECONDS)
    return DispatchResult(
        status_code=503,
        error={"code": "model_queued", "message": message, "status": 503},
        retryable=True,
        requeue_after=retry_after,
    )


def _paused(message: str) -> DispatchResult:
    """Return an attempt whose model waits for a lab machine to be switched back on.

    Its only batch routes are lab routes an administrator switched off after
    the worker checked. Nothing ran: the item goes back, its attempt unspent,
    as one the worker finds paused before dispatch does.
    """
    return DispatchResult(
        status_code=503,
        error={"code": BATCH_ROUTE_PAUSED, "message": message, "status": 503},
        retryable=True,
        requeue_after=BATCH_PAUSED_RETRY_SECONDS,
        paused=True,
    )


# An attempt abandoned at its deadline.
_TIMED_OUT = _failure(504, "The request did not complete in time.")

#: An attempt whose upstream call ran past its own timeout
#: (``UPSTREAM_COMPLETION_TIMEOUT_S``): ``timeout``, as the batch results
#: document it, not the surface's generic 500, so the caller can tell a
#: generation too long for the limit (lower ``max_tokens``, or split the
#: prompt) from a server fault.
_UPSTREAM_TIMED_OUT = _failure(504, "The upstream did not answer within its timeout.")

#: What a surface raises when no route of the model could take the request:
#: every circuit open or its half-open probe held, every route at weight 0, an
#: engine's admission declining what nothing else could carry, or a route
#: holding no key at all (its key deleted or disabled) while no other route
#: served the request. A batch item runs inside its batch range, so even a
#: request whose media no enabled route accepts ends here rather than as
#: ``UnsupportedInputModalityError`` (a 400, which fails the item without a
#: retry): routes the range holds may come back. The result names no request
#: id, and words it as the Messages surface does.
_NO_ROUTE_CAUSES = (AllCircuitsOpenError, TargetUnavailableError, EngineDeclined, KeyPoolEmpty)


def _no_route(exc: HTTPException) -> bool:
    """Whether the surface answered 503 because no route could take the request."""
    return exc.status_code == 503 and isinstance(exc.__cause__, _NO_ROUTE_CAUSES)


def _no_route_message(body: dict[str, Any]) -> str:
    """The Messages surface's wording for the same case, which names no endpoint."""
    model = body.get("model")
    if isinstance(model, str) and model:
        return f"No provider is currently available for model '{model}'"
    return "No provider is currently available for this model"


def _messages_only_refused(result: Any) -> bool | None:
    """The same attempt history check for Messages, which returns rather than raises a 4xx."""
    from serving.servers.routers.anthropic_messages import MessagesError

    if (
        isinstance(result, MessagesError)
        and result.upstream_status is not None
        and 400 <= result.upstream_status < 500
    ):
        return result.upstreams_only_refused
    return None


def _messages_completed(result: Any) -> tuple[int, Any] | DispatchResult:
    """``(status, body)`` of a Messages outcome, as the route would have sent it.

    The body goes through the JSON encoding the route's response applies, so
    the result stored is the one an online caller receives; a body that cannot
    be encoded raises. That includes one with a lone surrogate, which the route
    answers with its JSON escape but which PostgreSQL does not store.
    """
    from serving.servers.routers.anthropic_messages import (
        MessagesError,
        MessagesResponse,
        MessagesStream,
    )

    if isinstance(result, MessagesError):
        if result.queued is not None:
            # The model waits for capacity upstream, as the other targets'
            # executions say by raising: the item goes back, its attempt unspent.
            return _model_queued(result.queued, result.message)
        if result.upstream_status is not None:
            # Classified by the provider's own status, as on the other
            # targets: the surface answers a provider's 401, 402 and 403 alike
            # as 502 for the Anthropic SDK, which would retry a prompt the
            # provider refused (403) until the window closes.
            status = result.upstream_status
            return (502 if status in _PROVIDER_ACCOUNT_STATUSES else status), result.body()
        return result.status, result.body()
    if isinstance(result, MessagesResponse):
        encoded = json.dumps(
            result.body, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )
        return 200, json.loads(encoded.encode("utf-8"))
    if isinstance(result, MessagesStream):
        # The item forced stream off; a stream here never contacted the upstream.
        return _failure(502, "The handler returned a stream for a batch request.")
    return _failure(502, "The upstream response had an unexpected shape.")


def _chat_completed(result: Any) -> Any:
    """The body of a Chat outcome, or the failed attempt it is."""
    from serving.servers.routers.completions import ChatResponse, ChatStream

    if isinstance(result, ChatResponse):
        return result.body
    if isinstance(result, ChatStream):
        # The item forced stream off; a stream here was never read.
        return _failure(502, "The handler returned a stream for a batch request.")
    return result


def _responses_completed(result: Any) -> Any:
    """The body of a Responses outcome, or the failed attempt it is."""
    from serving.servers.routers.responses import ResponsesResult, ResponsesStream

    if isinstance(result, ResponsesResult):
        return result.body
    if isinstance(result, ResponsesStream):
        return _failure(502, "The handler returned a stream for a batch request.")
    return result


def _completed(target: str, result: Any) -> DispatchResult:
    """Return the attempt that produced *result*, the execution's return value."""
    if target == TARGET_RESPONSES:
        result = _responses_completed(result)
        if isinstance(result, DispatchResult):
            return result
    if target in (TARGET_CHAT, TARGET_COMPLETIONS):
        result = _chat_completed(result)
        if isinstance(result, DispatchResult):
            return result
    if target == TARGET_MESSAGES:
        read = _messages_completed(result)
        if isinstance(read, DispatchResult):
            return read
        status, body = read
        if status >= 400 or not isinstance(body, dict):
            return _error_from_body(target, status if status >= 400 else 502, body)
        result = body
    if not isinstance(result, dict):
        return _failure(502, "The upstream response had an unexpected shape.")
    if target == TARGET_MESSAGES and result.get("type") == "error":
        return _error_from_body(target, 502, result)
    # A text completion is stored as the route answers it: the route has no
    # response model to apply (``serving.protocols.text_completions``).
    response = _client_body(result) if target == TARGET_CHAT else json_safe(result)
    # Messages already passed its HTTP JSON/UTF-8 encoding above. The other
    # targets need the same Unicode guarantee before PostgreSQL or a JSONL
    # export encounters an escaped surrogate and strands a billed claim.
    if target != TARGET_MESSAGES and has_invalid_unicode(response):
        raise ValueError("The response contains invalid Unicode")
    usage = response.get("usage") if isinstance(response, dict) else None
    # Encoded here, once, as the item stores it: the decoded answer and the
    # copy serialized above are several times the size of the text (a long
    # completion with top_logprobs decodes to tens of megabytes), and nothing
    # past this point reads them, so neither waits for the item's write.
    return DispatchResult(
        status_code=200,
        response=encode_response(response),
        usage=usage if isinstance(usage, dict) else None,
    )


def _error_from_body(target: str, status: int, body: Any) -> DispatchResult:
    """A failed attempt from an error body the execution answered with."""
    message = None
    anthropic = None
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            message = error.get("message")
            if target == TARGET_MESSAGES and isinstance(error.get("type"), str):
                anthropic = {"type": error["type"], "message": message or ""}
        elif isinstance(body.get("detail"), str):
            message = body["detail"]
    if not isinstance(message, str) or not message:
        message = safe_detail_text(None, status)
    return _failure(status, message, anthropic=anthropic)


def _usage_tokens(usage: Any, outcome: DispatchResult) -> tuple[int | None, int | None]:
    """Prompt and completion tokens from a usage object of any target's shape."""
    if not isinstance(usage, dict):
        return outcome.prompt_tokens, outcome.completion_tokens
    prompt = _token_count(usage.get("prompt_tokens"))
    if prompt is None:
        prompt = _token_count(usage.get("input_tokens"))
        if prompt is not None:
            # Anthropic counts cached input apart; the batch totals count it all.
            for extra in ("cache_read_input_tokens", "cache_creation_input_tokens"):
                prompt += _token_count(usage.get(extra)) or 0
    completion = _token_count(usage.get("completion_tokens"))
    if completion is None:
        completion = _token_count(usage.get("output_tokens"))
    return prompt, completion


def _token_count(value: Any) -> int | None:
    """Return *value* as a token count, or None when it is not one."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value
