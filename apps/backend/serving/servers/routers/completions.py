"""OpenAI-compatible chat completions endpoint with routing and auth."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import json
import logging
import math
import secrets
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import msgspec
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.exceptions import ResponseValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import ValidationError

from routing.endpoint_health import http_status_of
from routing.endpoints import endpoint_id_for_adapter, is_lab_route
from routing.prefill_load import conversation_fingerprint
from routing.protocols import RoutingRequestOptions
from routing.routers import (
    AllCircuitsOpenError,
    ProviderPinError,
    TargetUnavailableError,
    UnsupportedInputModalityError,
    adapter_in_endpoint_scope,
)
from routing.telemetry import is_uncharged_failure
from serving.adapters.base import logprob_token_ids_refusal
from serving.adapters.dispatch_watch import DispatchRecord
from serving.adapters.upstream_limiter import EngineDeclined
from serving.auto_mode import (
    AutoModelUnavailable,
    apply_to_chat_request,
    auto_mode_for,
    hide_served_model,
    openai_features,
    session_key,
)
from serving.config.batch_routes import (
    BatchRoutesPaused,
    batch_endpoint_scope,
    batch_lab_routes,
    batch_route_paused_message,
    batch_route_refusal,
    batch_scope_paused,
)
from serving.config.provider_names import current_provider_name
from serving.config.runtime_settings import RuntimeSettings, get_runtime_settings
from serving.exceptions import UpstreamModelQueued, scrub_error_for_user
from serving.experiments.edge import (
    _ERROR_ANSWER_STATE as _EXPERIMENT_ERROR_ANSWER_STATE,
    _answered as _experiment_answered,
    _failed as _experiment_failed,
    _runner as _experiment_runner,
    _take as _experiment_take,
    capture_for,
)
from serving.grant_auth import ledger_attribution
from serving.model_access import ModelAccessDenial, route_canonical_model_id
from serving.pricing import require_route_pricing, require_source_pricing
from serving.protocols.openai_chat_serializer import resolve_mode, sanitize_response
from serving.protocols.reasoning import InvalidReasoning, ReasoningIntent, parse_reasoning
from serving.protocols.request_limits import (
    MAX_EFFORT_CHARS,
    MAX_STOP_CHARS,
    TooManyValues,
    chat_limit_problem,
)
from serving.protocols.structured_output import conform_reply, requested_format
from serving.protocols.text_completions import (
    SURFACE as TEXT_COMPLETION_SURFACE,
    TEXT_COMPLETION_PARAM,
    TextCompletion,
    chat_refusal_detail,
    completion_model,
    serves_text_completions,
    text_completion_chunk,
    text_completion_refusal,
    text_completion_response,
)
from serving.reserved_models import is_model_reserved_for
from serving.routing_runtime.checkout import BoundRequestExecution, checkout_model
from serving.routing_runtime.reasoning import ReasoningRefusal, policy_for, unavailable
from serving.routing_runtime.view import resolve_active_live_routing_table
from serving.schemas import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    ErrorResponse,
    block_modality,
    required_modalities as _required_modalities,
)
from serving.servers.auth import verify_api_key
from serving.servers.concurrency import (
    admit_interactive_request,
    enforce_user_concurrency,
    estimated_as,
)
from serving.servers.deps import (
    get_completions_logger,
    get_cost_tracker,
    get_log_store,
    get_model_router_registry,
    get_model_visibility_resolver,
    get_pricing_lookup,
    get_router,
)
from serving.servers.middleware.body_limit import too_large_detail
from serving.servers.model_availability import model_not_found_detail
from serving.servers.request_body import take_json_body
from serving.servers.routers.completions_cost import charge_kwargs
from serving.servers.routers.completions_stream import StreamSession, ToolCallAccumulator
from serving.servers.routers.routing_info import (
    RoutingInfo,
    _publish_error_provider,
    _status_code_from_exception,
    build_initial_routing_info,
    merge_adapter_routing,
)
from serving.servers.routers.routing_refusal import (
    RoutingRefusal,
    no_route_refusal,
    unsupported_modality_refusal,
)
from serving.servers.routewise_compat import routewise_router_for
from serving.servers.streaming_response import (
    ClosingStreamingResponse,
    await_cancelled_reader,
    close_body,
)
from serving.servers.streaming_state import STREAMING_RESPONSE_SCOPE_STATE_KEY
from serving.servers.surface_http import (
    ClientDisconnectedError,
    await_while_connected,
    client_origin,
    timeout_probe,
)
from serving.servers.usage_billing import spent_now, with_billing
from serving.spend_ledger import spend_check_of
from serving.storage.bounded_log import served_chat_body, without_logprobs
from serving.storage.utils import json_safe
from serving.stream import (
    ReusableTimeout,
    StreamChunk,
    StreamQueue,
    format_sse_bytes,
    format_sse_frame,
    pump_stream,
)
from serving.surfaces.context import ExecutionContext, admission_from, read_only
from serving.utils import context as req_ctx
from serving.utils.errors import format_exception_for_db, summarize_validation_error
from serving.utils.logging import get_logger
from serving.utils.request_ip import derive_affinity_key
from serving.utils.session_identity import session_identity
from serving.utils.synthetic_probe import is_trusted_probe_headers
from serving.utils.token_utils import (
    normalize_usage,
    optional_token_count,
    sanitize_usage,
    usage_count,
)
from serving.utils.tokens import estimate_prompt_tokens_bounded, tool_and_reasoning_texts

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Mapping

    from serving.auto_mode import AutoSelection
    from serving.servers.routers.completions_cost import CostTracker, PricingLookup
    from serving.servers.routers.completions_logging import CompletionsLogger

logger = get_logger(__name__)

_SERVICES_MISSING = object()
_FAST_CHAT_ROLES = frozenset({"system", "user", "assistant", "tool"})
_FAST_ROUTE_CONTEXT_GETTER = None
try:
    from fastapi.routing import _get_scope_effective_route_context as _FAST_ROUTE_CONTEXT_GETTER
except ImportError:  # pragma: no cover - defensive across FastAPI versions
    _FAST_ROUTE_CONTEXT_GETTER = None


@dataclass(slots=True)
class _FastChatRequest:
    """Validated view of a plain chat completion request without Pydantic model overhead."""

    model: str
    stream: bool | None = False
    temperature: float | None = None
    top_p: float | None = None
    top_k: int | None = None
    min_p: float | None = None
    max_tokens: int | None = None
    max_completion_tokens: int | None = None
    stop: str | list[str] | None = None
    seed: int | None = None
    frequency_penalty: float | None = None
    presence_penalty: float | None = None
    logprobs: bool | None = None
    top_logprobs: int | None = None
    logprob_token_ids: None = None
    reasoning_effort: str | None = None
    thinking: None = None
    tools: None = None
    tool_choice: None = None
    parallel_tool_calls: bool | None = None
    response_format: None = None


def _to_finite_float(value: Any) -> float | None:
    """Convert a JSON int/float to a finite ``float``, or ``None`` on bool/non-number/overflow."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _fast_parse_chat_request(
    body: Any,
) -> tuple[_FastChatRequest, list[dict[str, Any]]] | None:
    """Validate a common plain chat request dict without Pydantic roundtrip overhead.

    Returns ``(request_view, dumped_messages)`` matching
    ``ChatCompletionRequest.model_validate(body)`` and
    ``payload.model_dump(include={"messages"})["messages"]`` exactly. Returns
    ``None`` on any complex field (``tools``, ``tool_choice``, ``thinking``,
    ``response_format``, ``logprob_token_ids``, ``developer`` role, ``tool_calls``)
    or any type/range mismatch so Pydantic handles coercion and 400 error details.
    """
    if not isinstance(body, dict):
        return None
    model = body.get("model")
    raw_messages = body.get("messages")
    if not isinstance(model, str) or not isinstance(raw_messages, list):
        return None
    # Complex/validator-heavy fields delegate straight to Pydantic.
    if (
        body.get("tools") is not None
        or body.get("tool_choice") is not None
        or body.get("thinking") is not None
        or body.get("response_format") is not None
        or body.get("logprob_token_ids") is not None
    ):
        return None

    stream = body.get("stream", False)
    if stream is not None and not isinstance(stream, bool):
        return None

    temperature = body.get("temperature")
    if temperature is not None:
        temperature = _to_finite_float(temperature)
        if temperature is None or temperature < 0.0 or temperature > 2.0:
            return None

    top_p = body.get("top_p")
    if top_p is not None:
        top_p = _to_finite_float(top_p)
        if top_p is None or top_p < 0.0 or top_p > 1.0:
            return None

    top_k = body.get("top_k")
    if top_k is not None and (type(top_k) is not int or top_k < 0):
        return None

    min_p = body.get("min_p")
    if min_p is not None:
        min_p = _to_finite_float(min_p)
        if min_p is None or min_p < 0.0 or min_p > 1.0:
            return None

    max_tokens = body.get("max_tokens")
    if max_tokens is not None and (type(max_tokens) is not int or max_tokens < 1):
        return None

    max_completion_tokens = body.get("max_completion_tokens")
    if max_completion_tokens is not None and (
        type(max_completion_tokens) is not int or max_completion_tokens < 1
    ):
        return None
    effective_max_tokens = max_tokens
    if max_completion_tokens is not None and (
        effective_max_tokens is None or max_completion_tokens < effective_max_tokens
    ):
        effective_max_tokens = max_completion_tokens

    stop = body.get("stop")
    if stop is not None:
        if isinstance(stop, str):
            if len(stop) > MAX_STOP_CHARS:
                return None
        elif isinstance(stop, list):
            for item in stop:
                if not isinstance(item, str) or len(item) > MAX_STOP_CHARS:
                    return None
        else:
            return None

    seed = body.get("seed")
    if seed is not None and type(seed) is not int:
        return None

    frequency_penalty = body.get("frequency_penalty")
    if frequency_penalty is not None:
        frequency_penalty = _to_finite_float(frequency_penalty)
        if frequency_penalty is None:
            return None

    presence_penalty = body.get("presence_penalty")
    if presence_penalty is not None:
        presence_penalty = _to_finite_float(presence_penalty)
        if presence_penalty is None:
            return None

    logprobs = body.get("logprobs")
    if logprobs is not None and not isinstance(logprobs, bool):
        return None

    top_logprobs = body.get("top_logprobs")
    if top_logprobs is not None and (
        type(top_logprobs) is not int or top_logprobs < 0 or top_logprobs > 20
    ):
        return None

    reasoning_effort = body.get("reasoning_effort")
    if reasoning_effort is not None and (
        not isinstance(reasoning_effort, str) or len(reasoning_effort) > MAX_EFFORT_CHARS
    ):
        return None

    parallel_tool_calls = body.get("parallel_tool_calls")
    if parallel_tool_calls is not None and not isinstance(parallel_tool_calls, bool):
        return None

    messages: list[dict[str, Any]] = []
    for raw_msg in raw_messages:
        if not isinstance(raw_msg, dict):
            return None
        role = raw_msg.get("role")
        if not isinstance(role, str) or role not in _FAST_CHAT_ROLES:
            return None
        tool_calls = raw_msg.get("tool_calls")
        if tool_calls is not None:
            return None
        tool_call_id = raw_msg.get("tool_call_id")
        if tool_call_id is not None and not isinstance(tool_call_id, str):
            return None
        name = raw_msg.get("name")
        if name is not None and not isinstance(name, str):
            return None
        reasoning_content = raw_msg.get("reasoning_content")
        if reasoning_content is not None and not isinstance(reasoning_content, str):
            return None
        messages.append(
            {
                "role": role,
                "content": raw_msg.get("content"),
                "tool_call_id": tool_call_id,
                "name": name,
                "reasoning_content": reasoning_content,
                "tool_calls": None,
            }
        )

    return (
        _FastChatRequest(
            model=model,
            stream=stream,
            temperature=temperature,
            top_p=top_p,
            top_k=top_k,
            min_p=min_p,
            max_tokens=effective_max_tokens,
            max_completion_tokens=max_completion_tokens,
            stop=stop,
            seed=seed,
            frequency_penalty=frequency_penalty,
            presence_penalty=presence_penalty,
            logprobs=logprobs,
            top_logprobs=top_logprobs,
            reasoning_effort=reasoning_effort,
            parallel_tool_calls=parallel_tool_calls,
        ),
        messages,
    )


class _FastChatRoute(APIRoute):
    """Bypass FastAPI's per-request dependency solver on ``POST /v1/chat/completions``.

    Preserves the full declared ``route.dependant`` tree (for OpenAPI,
    route-inspection tests, and ``app.dependency_overrides``) while avoiding
    recursive ``solve_dependencies`` / ``request_params_to_args`` /
    per-request ``get_route_handler()`` overhead in production when no
    dependency overrides or extra router-level dependencies are present.
    """

    def get_route_handler(self) -> Any:
        """Normalize bodyless statuses and custom ``Content-Type`` on FastAPI's native path."""
        orig_handler = super().get_route_handler()

        async def _normalized_handler(request: Request) -> Response:
            response = await orig_handler(request)
            if (
                self.endpoint is chat_completions
                and isinstance(response, Response)
                and not isinstance(response, StreamingResponse)
            ):
                if _is_bodyless_status(response.status_code):
                    response.body = b""
                    response.raw_headers[:] = [
                        (k, v)
                        for k, v in response.raw_headers
                        if k.lower() not in (b"content-length", b"content-type")
                    ]
                else:
                    ct_indices = [
                        idx
                        for idx, (k, _v) in enumerate(response.raw_headers)
                        if k.lower() == b"content-type"
                    ]
                    if len(ct_indices) > 1:
                        keep_idx = ct_indices[-1]
                        response.raw_headers[:] = [
                            hdr
                            for idx, hdr in enumerate(response.raw_headers)
                            if idx == keep_idx or hdr[0].lower() != b"content-type"
                        ]
            return response

        return _normalized_handler

    async def handle(self, scope: Any, receive: Any, send: Any) -> None:
        if self.endpoint is not chat_completions or scope.get("method") != "POST":
            await super().handle(scope, receive, send)
            return
        app = scope.get("app")
        if app is None or getattr(app, "dependency_overrides", None):
            await super().handle(scope, receive, send)
            return
        services = getattr(getattr(app, "state", None), "services", None)
        if (
            services is None
            or getattr(services, "operational_store", _SERVICES_MISSING) is _SERVICES_MISSING
        ):
            await super().handle(scope, receive, send)
            return
        if _FAST_ROUTE_CONTEXT_GETTER is not None:
            effective_context = _FAST_ROUTE_CONTEXT_GETTER(scope)
            if (
                effective_context is not None
                and effective_context.original_route is self
                and len(effective_context.dependant.dependencies)
                != len(self.dependant.dependencies)
            ):
                await super().handle(scope, receive, send)
                return

        scope["route"] = self
        request = Request(scope, receive, send)
        authorization: str | None = None
        x_api_key: str | None = None
        x_on_behalf_of: str | None = None
        for raw_name, raw_val in scope.get("headers") or ():
            if raw_name == b"authorization":
                if authorization is None:
                    authorization = raw_val.decode("latin-1")
            elif raw_name == b"x-api-key":
                if x_api_key is None:
                    x_api_key = raw_val.decode("latin-1")
            elif raw_name == b"x-on-behalf-of" and x_on_behalf_of is None:
                x_on_behalf_of = raw_val.decode("latin-1")

        user_ctx = await verify_api_key(
            request=request,
            authorization=authorization,
            x_api_key=x_api_key,
            x_on_behalf_of=x_on_behalf_of,
            op_store=services.operational_store,
            log_store=getattr(services, "log_store", None),
        )
        router_obj = getattr(services, "router", None)
        embedding_adapters = (
            {}
            if resolve_active_live_routing_table(services, router_obj) is not None
            else (getattr(services, "embedding_adapters", None) or {})
        )
        async with admit_interactive_request(
            request,
            user_ctx,
            limiter=getattr(services, "user_concurrency_limiter", None),
            router=router_obj,
            concurrency_resolver=getattr(services, "model_concurrency_resolver", None),
            embedding_adapters=embedding_adapters,
        ) as admission:
            streams: list[ChatStream] = []
            try:
                runner = _experiment_runner(services)
                fork = None
                started = 0.0
                if runner is not None:
                    started = time.monotonic()
                    fork = await _experiment_take(runner, request, user_ctx, "chat")
                try:
                    http_response = Response()
                    # Starlette seeds ``Response()`` with ``content-length: 0``; FastAPI's
                    # ``solve_dependencies`` strips it so the rendered body sets the true length.
                    http_response.raw_headers.clear()
                    completions_logger = (
                        services.completions_logger
                        if getattr(services, "completions_logger", None) is not None
                        else await get_completions_logger(services)
                    )
                    pricing_lookup = (
                        services.pricing_lookup
                        if getattr(services, "pricing_lookup", None) is not None
                        else await get_pricing_lookup(services)
                    )
                    cost_tracker = (
                        services.cost_tracker
                        if getattr(services, "cost_tracker", None) is not None
                        else await get_cost_tracker(services)
                    )
                    scope["_fast_chat_route"] = True
                    result = await chat_completions(
                        request,
                        http_response,
                        authorization=authorization,
                        user_ctx=user_ctx,
                        router_exec=router_obj,
                        log_store=getattr(services, "log_store", None),
                        model_router_registry=getattr(services, "model_router_registry", None),
                        model_visibility_resolver=getattr(
                            services, "model_visibility_resolver", None
                        ),
                        runtime_settings=getattr(services, "runtime_settings", None),
                        completions_logger=completions_logger,
                        pricing_lookup=pricing_lookup,
                        cost_tracker=cost_tracker,
                        _concurrency_slot=admission,
                        _streams=streams,
                        _experiment=None,
                    )
                    if isinstance(result, Response):
                        response = result
                    else:
                        try:
                            validated = ChatCompletionResponse.model_validate(result)
                        except ValidationError as exc:
                            raise ResponseValidationError(errors=exc.errors(), body=result) from exc
                        status_code = http_response.status_code or 200
                        if _is_bodyless_status(status_code):
                            response = _make_bodyless_response(http_response, status_code)
                        else:
                            response = JSONResponse(
                                content=validated.model_dump(exclude_none=True, mode="json"),
                                status_code=status_code,
                            )
                            has_custom_ct = _has_content_type_header(http_response)
                            if has_custom_ct:
                                response.raw_headers[:] = [
                                    (k, v)
                                    for k, v in response.raw_headers
                                    if k.lower() != b"content-type"
                                ]
                            _copy_http_response_headers(
                                http_response, response, drop_content_headers=not has_custom_ct
                            )
                    await response(scope, receive, send)
                except Exception as exc:
                    if fork is not None and runner is not None:
                        runner.primary_ended(fork, arm=_experiment_failed(exc, started))
                    raise
                except BaseException:
                    if fork is not None and runner is not None:
                        runner.primary_ended(fork)
                    raise
                else:
                    if fork is not None and runner is not None:
                        answered = getattr(request.state, _EXPERIMENT_ERROR_ANSWER_STATE, None)
                        runner.primary_ended(
                            fork,
                            arm=None
                            if answered is None
                            else _experiment_answered(answered, started),
                        )
            finally:
                for stream in streams:
                    await stream.close_if_unstarted()


router = APIRouter(route_class=_FastChatRoute)


def unreadable_body_detail(exc: Exception) -> str:
    """The 400 message for a request body that could not be decoded as JSON.

    Says where the JSON breaks when the decoder knows, never what it read.
    """
    if isinstance(exc, json.JSONDecodeError):
        return f"Request body is not valid JSON: {exc.msg} (line {exc.lineno}, column {exc.colno})"
    return "Request body is not valid JSON"


def invalid_body_detail(body: Any, exc: Exception) -> str:
    """The 400 message for a decoded body that is not a chat completion request.

    Names the first field at fault, as the Responses and Messages APIs do, so a
    client sending ``{"model": ...}`` alone learns that ``messages`` is missing.
    """
    if not isinstance(body, dict):
        return "Request body must be a JSON object"
    if isinstance(exc, ValidationError):
        return f"Invalid request body: {summarize_validation_error(exc, body)}"
    return "Invalid request body"


def _find_unsupported_modality(
    messages: list[dict[str, Any]], model_modalities: list[str] | None
) -> str | None:
    """Return the first input modality a message requires but the model lacks.

    Scans structured ``content`` blocks across messages. Returns the modality
    name (e.g. ``"image"`` or ``"audio"``) of the first block whose modality is
    not in ``model_modalities``, or ``None`` when every block is supported.
    """
    supported = set(model_modalities or [])
    for msg in messages:
        content = msg.get("content")
        # `content` may be a list of blocks (multimodal) or a single block
        # mapping; a bare dict must not bypass the modality gate.
        if isinstance(content, dict):
            blocks: list[Any] = [content]
        elif isinstance(content, list):
            blocks = content
        else:
            continue
        for block in blocks:
            required = block_modality(block)
            if required and required not in supported:
                return required
    return None


async def _should_force_chat_completions_streaming(
    runtime_settings: RuntimeSettings | None,
    requested_stream: bool,
) -> bool:
    if requested_stream or runtime_settings is None:
        return False
    if not hasattr(runtime_settings, "get_bool"):
        return False
    try:
        return await runtime_settings.get_bool("force_chat_completions_streaming")
    except KeyError:
        return False


_ROUTING_OPTION_METHODS = ("chat_completion", "stream_chat_completion")


def _callable_accepts_routing_options(method: Any) -> bool:
    if not callable(method):
        return False
    try:
        return "routing_options" in inspect.signature(method).parameters
    except (TypeError, ValueError):
        return False


@functools.lru_cache(maxsize=64)
def _class_accepts_routing_options(router_cls: type[Any]) -> bool:
    return any(
        _callable_accepts_routing_options(getattr(router_cls, method_name, None))
        for method_name in _ROUTING_OPTION_METHODS
    )


def _accepts_routing_options(router: Any) -> bool:
    """Return whether *router* declares an explicit ``routing_options`` parameter."""
    instance_dict = getattr(router, "__dict__", None)
    if instance_dict is None or not any(
        method_name in instance_dict for method_name in _ROUTING_OPTION_METHODS
    ):
        return _class_accepts_routing_options(type(router))
    return any(
        _callable_accepts_routing_options(getattr(router, method_name, None))
        for method_name in _ROUTING_OPTION_METHODS
    )


def _answered_by_admission(route: Any) -> bool:
    """Return whether a route of the model is answered by an engine's admission process.

    The process serves streams only, and it is a closed connection that tells
    it a waiting request's client has gone (``ModelConfig.admission``). Sent
    upstream as a stream and buffered, a non-streaming request reaches it as
    every other request does, and its client is kept alive while it waits.
    """
    return any(
        getattr(adapter.config, "admission", None) is not None
        for adapter, _weight in getattr(route, "adapters", None) or ()
    )


def _buffers_for_admission(options: ChatOptions, params: dict[str, Any], route: Any) -> bool:
    """Return whether a non-streaming request goes upstream as a buffered stream.

    For a model an engine's admission process answers for
    (``_answered_by_admission``), on the routes that may buffer
    (``ChatOptions.buffers_for_admission``). Not for a request whose
    ``response_format`` asks for JSON: only the non-streaming path checks the
    reply against it and asks again (``conform_reply``), so buffering it would
    change the answer.
    """
    return (
        options.buffers_for_admission
        and requested_format(params) is None
        and _answered_by_admission(route)
    )


_FORCE_STREAMING_KEEPALIVE_S = 15


async def _close_stream_quietly(stream: Any) -> None:
    # Shielded and bounded, like the response's own close around it: a shield
    # with no deadline here would keep that deadline from ever reaching a hung
    # upstream close (serving.servers.streaming_response.close_body).
    if not callable(getattr(stream, "aclose", None)):
        return
    await close_body(stream, quiet=True)


def _pre_commit_error(chunk: StreamChunk | None) -> tuple[int, str | None] | None:
    """Return ``(status, message)`` when ``chunk`` is an error chunk.

    Applied only to a stream's first item, and only while ``StreamSession`` has
    not committed: there an error chunk is a failure that happened before a byte
    was sent (see ``StreamSession.stream``). ``code`` is the status the session
    extracted from the upstream exception; anything that is not an HTTP error
    status becomes a 500, the status that frame would otherwise have carried.
    ``message`` is already scrubbed for the user by the session.
    """
    if not isinstance(chunk, dict):
        return None
    error = chunk.get("error")
    if not isinstance(error, dict):
        return None
    code = error.get("code")
    is_status = isinstance(code, int) and not isinstance(code, bool) and 400 <= code <= 599
    message = error.get("message")
    return (
        code if is_status else 500,
        message if isinstance(message, str) and message.strip() else None,
    )


async def _streaming_response_with_keepalive(
    stream_chunks: Any,
    *,
    request_id: str,
    model: str,
    request_headers: Any,
    force_close_source: Any = None,
) -> Any:
    """Buffer a streaming response while yielding whitespace keepalive bytes.

    Keeps intermediate proxies (e.g. Cloudflare) from timing out by
    yielding ``b" "`` every ``_FORCE_STREAMING_KEEPALIVE_S`` seconds while
    accumulating SSE chunks, then yields the final ``application/json`` body.
    The leading whitespace before the JSON object is harmless — all standard
    JSON parsers ignore it.
    """
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls = ToolCallAccumulator()
    # Per-token logprobs, for a request that asked for them.
    logprob_tokens: list[Any] = []
    usage: dict[str, Any] | None = None
    finish_reason: str | None = None
    response_id = request_id
    created = int(time.time())

    last_client_byte = time.monotonic()
    yielded_any = False
    # Bounded, with a reader that stops cleanly however it is left (see
    # ``pump_stream``).
    chunk_queue = StreamQueue()
    reader_task = asyncio.create_task(pump_stream(stream_chunks, chunk_queue, end=None))
    keepalive_timer = ReusableTimeout()
    try:
        while True:
            if not chunk_queue.empty():
                chunk = chunk_queue.get_nowait()
            else:
                try:
                    with keepalive_timer.arm(_FORCE_STREAMING_KEEPALIVE_S):
                        chunk = await chunk_queue.get()
                except TimeoutError:
                    yield b" "
                    yielded_any = True
                    last_client_byte = time.monotonic()
                    continue

            if chunk is None:
                break
            if isinstance(chunk, Exception):
                # Handle BEFORE the idle-keepalive emission below: yielding a
                # byte first would commit a 200 only to abort it immediately.
                if yielded_any:
                    # Bytes already committed a 200 -- emit the error envelope
                    # as the JSON body instead of aborting mid-body.
                    logger.error(
                        f"Upstream exception in stream: {chunk!r}",
                        extra={"request_id": request_id},
                    )
                    detail = scrub_error_for_user(None, request_id, 500)
                    yield json.dumps({"error": {"message": detail, "code": 500}}).encode()
                    return
                raise chunk

            chunk_json = chunk if isinstance(chunk, dict) else None

            # StreamSession.stream converts adapter exceptions into in-band
            # error chunks, so like the Exception guard above they must be
            # handled BEFORE the idle-keepalive emission below -- a keepalive
            # byte would commit a 200 and downgrade the clean HTTPException
            # (real status code) into a 200-with-error-body.
            error = chunk_json.get("error") if chunk_json is not None else None
            frame_error = _pre_commit_error(chunk_json) if isinstance(error, dict) else None
            if frame_error is not None:
                status_code, message = frame_error
                logger.error(f"Upstream error in stream: {error}", extra={"request_id": request_id})
                # The session already scrubbed the frame's message for the user, and
                # the streaming path relays it: a "queued, retry later" has to reach
                # a non-streaming caller too, not a generic server error.
                detail = message or scrub_error_for_user(None, request_id, status_code)
                if yielded_any:
                    # A keepalive byte already committed a 200 response --
                    # raising now would abort the connection mid-body with no
                    # error payload. Emit the error envelope as the JSON body
                    # instead (parsers ignore the leading whitespace).
                    yield json.dumps({"error": {"message": detail, "code": status_code}}).encode()
                    return
                raise HTTPException(status_code=status_code, detail=detail)

            # Inner traffic (buffered content chunks, SSE keepalive comments)
            # advances the keepalive timer above without sending the client a
            # single byte -- the JSON body is only emitted at the end. Track
            # the last client-visible byte ourselves and emit a keepalive
            # whenever the client has been idle a full interval, or proxies
            # (e.g. Cloudflare) time the connection out mid-generation.
            if time.monotonic() - last_client_byte >= _FORCE_STREAMING_KEEPALIVE_S:
                yield b" "
                yielded_any = True
                last_client_byte = time.monotonic()

            if chunk_json is None:
                continue

            response_id = chunk_json.get("id") or response_id
            created = int(chunk_json.get("created") or created)
            if chunk_json.get("usage"):
                raw_usage = chunk_json.get("usage")
                normalized_usage = normalize_usage(raw_usage)
                usage = normalized_usage if normalized_usage is not None else raw_usage

            choices = chunk_json.get("choices") or []
            if not choices:
                continue
            choice = choices[0]
            finish_reason = choice.get("finish_reason") or finish_reason
            delta = choice.get("delta") or {}
            content = delta.get("content")
            if isinstance(content, str) and content:
                content_parts.append(content)
            reasoning = (
                delta.get("reasoning_content") or delta.get("reasoning") or delta.get("thinking")
            )
            if isinstance(reasoning, str) and reasoning:
                reasoning_parts.append(reasoning)
            if delta.get("tool_calls"):
                tool_calls.add(delta["tool_calls"])
            logprobs = choice.get("logprobs")
            if isinstance(logprobs, dict) and isinstance(logprobs.get("content"), list):
                logprob_tokens.extend(logprobs["content"])
    finally:
        keepalive_timer.close()
        reader_task.cancel()
        await await_cancelled_reader(reader_task, force_close_source)
        await _close_stream_quietly(stream_chunks)

    message: dict[str, Any] = {
        "role": "assistant",
        "content": "".join(content_parts),
    }
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if tool_calls:
        message["tool_calls"] = tool_calls.to_list()

    response: dict[str, Any] = {
        "id": response_id,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason or "stop",
            }
        ],
    }
    if logprob_tokens:
        response["choices"][0]["logprobs"] = {"content": logprob_tokens}
    if usage:
        # The client's body only (billing ran in the stream session): give it the
        # totals the response model requires.
        response["usage"] = sanitize_usage(usage, complete=True)
    sanitized = sanitize_response(response, resolve_mode(request_headers)).response_json
    yield json.dumps(sanitized).encode()


def _fallback_error_summary(routing: RoutingInfo) -> str | None:
    failed_attempts = routing.extra.get("failed_attempts")
    if not isinstance(failed_attempts, list) or not failed_attempts:
        return None
    first = failed_attempts[0]
    if not isinstance(first, dict):
        return None
    provider = first.get("endpoint_id") or first.get("provider") or "upstream"
    error_type = first.get("error_type") or "error"
    error = first.get("error") or "unknown"
    return f"Upstream fallback after {provider}: {error_type}: {error}"


def _metadata_with_fallback_diagnostic(
    metadata: dict[str, Any],
    routing: RoutingInfo,
) -> dict[str, Any]:
    fallback_error = _fallback_error_summary(routing)
    if fallback_error is None:
        return metadata
    return {**metadata, "upstream_error": fallback_error}


def _reply_usage(reply: Any) -> dict[str, Any] | None:
    """The normalized usage of one upstream reply, or None when it reported none."""
    usage = reply.get("usage") if isinstance(reply, dict) else None
    return normalize_usage(usage) if isinstance(usage, dict) else None


def _total_usage(usages: list[dict[str, Any] | None]) -> dict[str, Any] | None:
    """Add up the normalized usage of several upstream calls, to bill and log them as one.

    The counts are summed. A cache or reasoning count no call reported stays
    unreported, and ``total_tokens`` is kept only when every call reported one:
    billing reads it as evidence of whether ``completion_tokens`` already
    includes reasoning (``billable_output_tokens``), so a sum of some calls'
    totals would decide that wrongly. None when no call reported usage.
    """
    reported = [usage for usage in usages if usage]
    if not reported:
        return None
    total: dict[str, Any] = {
        field: sum(usage_count(usage.get(field), field=field) for usage in reported)
        for field in ("prompt_tokens", "completion_tokens")
    }
    totals = [optional_token_count(usage.get("total_tokens")) for usage in reported]
    known_totals = [count for count in totals if count is not None]
    total["total_tokens"] = sum(known_totals) if len(known_totals) == len(totals) else None
    for field in ("reasoning_tokens", "cache_read_tokens", "cache_write_tokens"):
        counts = [optional_token_count(usage.get(field)) for usage in reported]
        if any(count is not None for count in counts):
            total[field] = sum(count or 0 for count in counts)
    return total


class _UpstreamCalls:
    """The upstream calls a non-streaming chat request makes, so that each is billed.

    ``replies`` are the answers, in order: a request with ``response_format``
    may be asked again (:func:`~serving.protocols.structured_output.conform_reply`), and
    each answer was a generation the upstream charged for. ``pending`` is the
    call in flight: whether it has left the gateway
    (:class:`~serving.adapters.dispatch_watch.DispatchRecord`) and the messages
    it sent, for billing a cancellation that cuts it short. A call that fails is
    not kept, and is not billed, as a failed request is not. ``settled`` is set
    once the request has been billed.
    """

    __slots__ = ("pending", "pending_messages", "replies", "settled")

    def __init__(self) -> None:
        """Start with no call made."""
        self.replies: list[Any] = []
        self.pending: DispatchRecord | None = None
        self.pending_messages: list[dict[str, Any]] = []
        self.settled = False

    async def call(
        self,
        send: Callable[[list[dict[str, Any]]], Awaitable[Any]],
        messages: list[dict[str, Any]],
    ) -> Any:
        """Make one upstream call through *send*, keeping track of it."""
        record = DispatchRecord()
        self.pending, self.pending_messages = record, messages
        try:
            with req_ctx.push(**{req_ctx.UPSTREAM_DISPATCH_RECORD: record}):
                reply = await send(messages)
        except Exception:
            self.pending = None
            raise
        self.pending = None
        self.replies.append(reply)
        return reply


def _finalize_cancelled_reply(
    calls: _UpstreamCalls,
    *,
    timed_out: bool,
    routing: RoutingInfo,
    request_id: str,
    model: str,
    messages: list[dict[str, Any]],
    params: dict[str, Any],
    body: Any,
    metadata: dict[str, Any],
    user_id: str,
    start_time: float,
    services: ChatServices,
    log: bool,
    served_model_id: str | None = None,
) -> None:
    """Bill and log a non-streaming request a cancellation cut off before it answered.

    The gateway's own deadline (``TimeoutMiddleware``, 504), or the client
    leaving (499). The upstream goes on with what it was sent either way, so the
    request is billed as a cut-off stream is (``StreamSession._bill_cancelled``):
    the replies it already gave (a structured-output retry was in flight) as
    they reported, and the call in flight by an estimate of its prompt -- once
    it left the gateway (``DispatchRecord.sent``); before that the upstream never
    saw it, and nothing is charged for it. ``metadata.usage_estimated`` marks
    the estimate. The row records no routing observation: a cancellation says
    nothing about the endpoint.

    Must not suspend, and never raises: it runs while the request task is being
    cancelled.
    """
    if timed_out:
        status_code, terminal_state = 504, "request_timeout"
        error_text = "Request cancelled: gateway request timeout exceeded"
    else:
        status_code, terminal_state = 499, "client_disconnect"
        error_text = "Client disconnected before the response was ready"
    usage: dict[str, Any] | None = None
    estimated = False
    billed_routing = routing
    try:
        usages = [_reply_usage(reply) for reply in calls.replies]
        if calls.replies and isinstance(calls.replies[-1], dict):
            replied = calls.replies[-1].get("_routing")
            billed_routing = merge_adapter_routing(
                routing, replied if isinstance(replied, dict) else None
            )
        pending = calls.pending
        if pending is not None and pending.sent:
            tools = params.get("tools")
            tool_texts: tuple[str, ...] = ()
            if isinstance(tools, list) and tools:
                with contextlib.suppress(TypeError, ValueError):
                    tool_texts = (json.dumps(tools, ensure_ascii=False),)
            prompt_tokens = estimate_prompt_tokens_bounded(
                calls.pending_messages,
                extra_texts=(*tool_texts, *tool_and_reasoning_texts(calls.pending_messages)),
            )
            usages.append(
                {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": 0,
                    "total_tokens": prompt_tokens,
                }
            )
            estimated = True
            if not calls.replies:
                # Priced at the route the call was sent to.
                billed_routing = RoutingInfo(
                    request_id=routing.request_id,
                    model=routing.model,
                    provider=pending.provider or routing.provider,
                )
        usage = _total_usage(usages)
        if usage:
            billed_routing = services.cost_tracker.charge(
                user_id=user_id,
                api_key_id=metadata.get("api_key_id"),
                routing=billed_routing,
                prompt_tokens=usage["prompt_tokens"],
                completion_tokens=usage["completion_tokens"],
                total_tokens=usage["total_tokens"],
                cache_read_tokens=usage.get("cache_read_tokens"),
                cache_write_tokens=usage.get("cache_write_tokens"),
                reasoning_tokens=usage.get("reasoning_tokens") or 0,
            )
    except Exception:
        logger.exception(
            f"Billing a cancelled request failed: model={model}, request_id={request_id}"
        )
        usage, estimated = None, False

    if not log:
        return
    try:
        metadata_for_log: dict[str, Any] = {**metadata, "terminal_state": terminal_state}
        if estimated:
            metadata_for_log["usage_estimated"] = True
        services.completions_logger.schedule_log(
            request_id,
            {
                "request_id": request_id,
                "model_id": model,
                "served_model_id": served_model_id,
                "provider": billed_routing.provider or "router",
                "prompt": messages,
                "response": None,
                "usage": usage,
                "latency_ms": int((time.time() - start_time) * 1000),
                "status_code": status_code,
                "error": error_text,
                "params": params,
                "metadata": metadata_for_log,
                # The price billed above, so the row's cost_usd is the charge.
                "pricing": (
                    services.pricing_lookup.raw_dict_for_routing(billed_routing) if usage else None
                ),
                "upstream_cost_usd": billed_routing.upstream_cost_usd,
                "request_payload": body,
            },
        )
    except Exception:
        logger.exception(
            f"Logging a cancelled request failed: model={model}, request_id={request_id}"
        )


# --- Protocol execution, shared with Responses, compat and Batch (issue #1690) --


@dataclass(frozen=True, slots=True, kw_only=True)
class ChatOptions:
    """How a caller of :func:`execute_chat` has the response delivered.

    ``runtime_settings`` decides two things only: whether a non-streaming
    request is streamed upstream and buffered (``force_chat_completions_streaming``),
    and whether a trusted probe is logged (``log_synthetic_probes``). Without
    settings neither applies. ``buffers_for_admission`` buffers a
    non-streaming request the same way, whatever the settings say, when an
    engine's admission process answers for its model (``_answered_by_admission``).
    Responses also carries the original reasoning intent across translation.
    """

    runtime_settings: RuntimeSettings | None
    buffers_for_admission: bool = False
    #: A text completion (``/v1/completions``): served only by the routes that
    #: serve one, by the adapter's completions path, and answered in the
    #: completions shape (``serving.protocols.text_completions``). Never
    #: buffered: the buffered answer is assembled as a chat message.
    text_completion: TextCompletion | None = None
    #: The chat endpoint the request came in on, as OpenAI's refusal of a
    #: completion model names it (``chat_refusal``).
    chat_endpoint: str = "v1/chat/completions"
    reasoning_intent: ReasoningIntent | None = None

    @classmethod
    def online(cls, runtime_settings: RuntimeSettings | None) -> ChatOptions:
        """``/v1/chat/completions`` and the compatibility routes."""
        return cls(runtime_settings=runtime_settings, buffers_for_admission=True)

    @classmethod
    def text(cls, runtime_settings: RuntimeSettings | None, text: TextCompletion) -> ChatOptions:
        """``/v1/completions``: answered as requested, never force-streamed."""
        return cls(runtime_settings=runtime_settings, text_completion=text)

    @classmethod
    def delegated(cls, intent: ReasoningIntent) -> ChatOptions:
        """The Responses API: answered as requested, never force-streamed."""
        return cls(runtime_settings=None, chat_endpoint="v1/responses", reasoning_intent=intent)

    @classmethod
    def batch(cls) -> ChatOptions:
        """A batch item: never streamed."""
        return cls(runtime_settings=None)


@dataclass(frozen=True, slots=True, kw_only=True)
class ChatServices:
    """What :func:`execute_chat` serves a request with."""

    #: The routing manager; a pinned request goes to it directly.
    router: Any
    #: Per-model routers (Fixed, RouteWise, ...); None routes everything via ``router``.
    model_router_registry: Any
    visibility: Any
    log_store: Any
    completions_logger: CompletionsLogger
    pricing_lookup: PricingLookup
    cost_tracker: CostTracker
    #: The application's services, for the auto-mode configuration.
    app_services: Any


@dataclass(frozen=True, slots=True)
class ChatResponse:
    """A served non-streaming request."""

    #: The response as the route returns it (before its response model).
    body: Any
    #: ``X-Provider`` for a trusted probe, else None.
    provider_header: str | None


class ChatStream:
    """A streaming request past every check, its upstream not yet read.

    The router's stream has been created but not iterated, and the session that
    turns it into SSE frames (billing, logging and routing observation at its
    end) is built. :meth:`prime` reads the first item -- before a response is
    started, as the SSE route always has -- and raises ``HTTPException`` when
    that item is a failure nothing was committed for; :meth:`frames` then yields
    everything, unbuffered. A forced (buffered) stream is rendered by the HTTP
    route from :meth:`session_stream` instead (see :meth:`adopt`).

    Once primed, the session stream is running. If the response body is then
    never iterated (a client already gone when the response starts),
    :meth:`close_if_unstarted` closes it, so it ends as a client disconnect
    rather than whenever the abandoned generator happens to be collected.
    """

    __slots__ = (
        "_frames_started",
        "_head",
        "_sse",
        "_stream_lease",
        "_tail",
        "adapter_chunks",
        "buffered",
        "frame_shape",
        "model",
        "provider_header",
        "request_headers",
        "request_id",
        "session",
    )

    def __init__(
        self,
        *,
        session: StreamSession,
        adapter_chunks: Any,
        buffered: bool,
        request_id: str,
        model: str,
        request_headers: Mapping[str, str],
        provider_header: str | None,
        bundle_lease: Any | None = None,
        frame_shape: Callable[[Any], Any] | None = None,
    ) -> None:
        """Hold the session and the router stream it reads.

        ``frame_shape`` reshapes each item the response body yields, after the
        session has billed and logged it as a chat chunk; an item it maps to
        None is left out. A text completion's are answered in the completions
        shape (``serving.protocols.text_completions.text_completion_chunk``).
        """
        self.session = session
        self.adapter_chunks = adapter_chunks
        self.buffered = buffered
        self.request_id = request_id
        self.model = model
        self.request_headers = request_headers
        self.provider_header = provider_header
        self._stream_lease = bundle_lease
        self.frame_shape = frame_shape
        self._sse: Any = None
        # What the response body yields: a first item already read, then the
        # rest of the started stream it came from.
        self._head: Any = None
        self._tail: Any = None
        self._frames_started = False

    def bind_stream_lease(self, owner: Any) -> None:
        """Attach the handed-off stream lease owner to this stream."""
        self._stream_lease = owner

    def _release_stream_lease(self) -> None:
        stream_lease = getattr(self, "_stream_lease", None)
        if stream_lease is not None:
            stream_lease.release()
            self._stream_lease = None

    async def prime(self) -> StreamChunk | None:
        """Read the first item; refuse with its status if it is an uncommitted failure.

        A 200 is committed with the first byte, and everything the stream could
        say after it arrives in-band: a failure becomes an error frame and a
        close with no [DONE], which a client that is itself a gateway (every
        `kind: staging` / `openai_compat` hop) reads as a truncated generation
        and scores against this endpoint. StreamSession holds its bytes back
        until it has something to send, so a failure that came back first -- a
        4xx the upstream answered in milliseconds, every circuit open -- is the
        first item, with nothing committed yet, and the client can be told the
        real status instead.
        """
        self._sse = self.session.stream(self.adapter_chunks)
        first_sse: StreamChunk | None
        try:
            first_sse = await self._sse.__anext__()
        except StopAsyncIteration:
            first_sse = None
        pre_commit_error = (
            None if self.session.yielded_first_chunk else _pre_commit_error(first_sse)
        )
        if pre_commit_error is not None:
            await _close_stream_quietly(self._sse)
            self._release_stream_lease()
            # This now relays the upstream's status to the client, so attribute
            # it, as the buffered path does: a relayed 401 with no label reads as
            # the gateway's own routine auth churn to RequestLogMiddleware and the
            # failed-request rule. The session only records the label.
            req_ctx.publish_upstream_provider(self.session.error_provider)
            if self.session.model_queued:
                req_ctx.mark_model_queued()
            refusal = self.session.refusal
            if refusal is not None:
                # Routing refused it: the frame carries the status and message,
                # and the refusal what a frame cannot -- its error body and
                # ``Retry-After``.
                raise refusal.http_exception()
            status_code, message = pre_commit_error
            raise HTTPException(
                status_code=status_code,
                detail=message or scrub_error_for_user(None, self.request_id, status_code),
            )
        self.adopt(first_sse, self._sse)
        return first_sse

    def adopt(self, first: Any, rest: Any) -> None:
        """Make *first*, then the rest of the started stream *rest*, the response body."""
        self._head, self._tail = first, rest

    def frames(self) -> AsyncIterator[Any]:
        """The first item already read, then the rest serialized as SSE; closed when done."""
        return self._frames(serialize=True)

    def frames_bytes(self) -> AsyncIterator[bytes]:
        """The first item already read, then the rest serialized as UTF-8 SSE bytes."""
        return self._frames(serialize=True, as_bytes=True)

    def chunks(self) -> AsyncIterator[Any]:
        """The first structured item already read, then the rest unserialized; closed when done."""
        return self._frames(serialize=False)

    def chunk_batches(self) -> AsyncIterator[Any]:
        """Unserialized items, draining ready post-commit batches in one yield when backed by StreamSession."""
        return self._frames(serialize=False, batch_ready=True)

    async def _frames(
        self,
        *,
        serialize: bool = True,
        as_bytes: bool = False,
        batch_ready: bool = False,
    ) -> AsyncIterator[Any]:
        if self._tail is None:
            raise RuntimeError("ChatStream must be primed or adopted before reading frames")
        self._frames_started = True
        stream_lease = getattr(self, "_stream_lease", None)
        bind_task = getattr(stream_lease, "bind_current_task", None)
        if callable(bind_task):
            bind_task()
        shape = self.frame_shape
        formatter = format_sse_bytes if as_bytes else format_sse_frame
        raw_session = getattr(self, "session", None)
        live_session = (
            raw_session
            if raw_session is not None and self._tail is getattr(self, "_sse", None)
            else None
        )
        try:
            if self._head is not None:
                head = shape(self._head) if shape is not None else self._head
                if head is not None:
                    yield formatter(head) if serialize else head
            if live_session is not None:
                if serialize and as_bytes:
                    if shape is None:
                        live_session.enable_wire_coalescing(format_sse_bytes)
                    else:

                        def _shaped_wire(item: Any) -> bytes | None:
                            shaped = shape(item)
                            return None if shaped is None else format_sse_bytes(shaped)

                        live_session.enable_wire_coalescing(_shaped_wire)
                elif not serialize and batch_ready and shape is None:
                    live_session.enable_chunk_batching()
            async for data in self._tail:
                if serialize and as_bytes and isinstance(data, bytes):
                    yield data
                    continue
                if not serialize and batch_ready and isinstance(data, list):
                    yield data
                    continue
                if shape is not None:
                    data = shape(data)
                    if data is None:
                        continue
                yield formatter(data) if serialize else data
        finally:
            try:
                await _close_stream_quietly(self._tail)
            finally:
                self._release_stream_lease()

    async def _session_stream(self, *, bind_task: bool = True) -> AsyncIterator[StreamChunk]:
        if bind_task:
            stream_lease = getattr(self, "_stream_lease", None)
            bind_current = getattr(stream_lease, "bind_current_task", None)
            if callable(bind_current):
                bind_current()
        try:
            async with contextlib.aclosing(self.session.stream(self.adapter_chunks)) as stream:
                async for item in stream:
                    yield item
        finally:
            self._release_stream_lease()

    def session_stream(self, *, bind_task: bool = True) -> AsyncIterator[StreamChunk]:
        """The session's structured items from the start, for a forced (buffered) stream."""
        return self._session_stream(bind_task=bind_task)

    async def close_if_unstarted(self) -> None:
        """Close a stream read ahead whose response body never started; else nothing.

        A body that started closes the stream in its own ``finally``.
        """
        if not self._frames_started:
            await self.aclose()

    async def aclose(self) -> None:
        """Close whatever has been started."""
        try:
            if self._tail is not None:
                await _close_stream_quietly(self._tail)
            else:
                await _close_stream_quietly(
                    self._sse if self._sse is not None else self.adapter_chunks
                )
        finally:
            self._release_stream_lease()


async def release_unstarted_chat_streams() -> AsyncIterator[list[ChatStream]]:
    """Hold a route's chat stream; once the response is over, close it if it never ran.

    Declared with ``scope="request"``, so this ends after the response has been
    sent -- or abandoned. The stream was read ahead to choose the response's
    status, so its session and upstream are running; a client already gone when
    the response starts can leave Starlette never iterating the body (an ASGI
    server reporting spec 2.4+ fails the first send). Closed here, the session
    ends as a client disconnect (499, charged for what the upstream had done by
    then, as any disconnect is) and the upstream stream, its
    reader task and the router's claim are released at the end of the request,
    instead of whenever the abandoned generator is collected -- which an
    exception traceback kept alive can postpone indefinitely. A stream whose
    body started is left to close itself, as before.
    """
    held: list[ChatStream] = []
    try:
        yield held
    finally:
        for stream in held:
            await stream.close_if_unstarted()


ChatOutcome = ChatResponse | ChatStream


_VALID_QUOTA_SCOPES = frozenset({"key", "project", "account"})
_VALID_QUOTA_WINDOWS = frozenset({"day", "month"})
from typing import get_args as _get_type_args

from serving.accounting import Currency as _AccountingCurrency

_VALID_CURRENCIES = frozenset(_get_type_args(_AccountingCurrency))


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    fval = float(value)
    return fval if math.isfinite(fval) else None


def _shape_usage_quota(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    scope = raw.get("scope")
    window = raw.get("window")
    reset_at = raw.get("reset_at")
    if (
        scope not in _VALID_QUOTA_SCOPES
        or window not in _VALID_QUOTA_WINDOWS
        or not isinstance(reset_at, str)
    ):
        return None
    quota_usd = _finite_float(raw.get("quota_usd"))
    spent_usd = _finite_float(raw.get("spent_usd"))
    remaining_usd = _finite_float(raw.get("remaining_usd"))
    if quota_usd is None or spent_usd is None or remaining_usd is None:
        return None
    shaped: dict[str, Any] = {
        "scope": scope,
        "window": window,
        "quota_usd": quota_usd,
        "spent_usd": spent_usd,
        "remaining_usd": remaining_usd,
        "reset_at": reset_at,
    }
    for name in ("quota", "spent", "remaining"):
        val = raw.get(name)
        if val is not None:
            fval = _finite_float(val)
            if fval is None:
                return None
            shaped[name] = fval
    currency = raw.get("currency")
    if currency is not None:
        if currency not in _VALID_CURRENCIES:
            return None
        shaped["currency"] = currency
    return shaped


def _shape_usage(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    prompt_tokens = raw.get("prompt_tokens")
    completion_tokens = raw.get("completion_tokens")
    total_tokens = raw.get("total_tokens")
    if (
        type(prompt_tokens) is not int
        or type(completion_tokens) is not int
        or type(total_tokens) is not int
    ):
        return None
    # Match BillingUsage._billing_shape: token counts first, then non-None money fields
    # in BILLING_USAGE_FIELDS order (cost_usd, cost, currency, quota).
    shaped: dict[str, Any] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
    }
    for name in ("reasoning_tokens", "cache_read_tokens", "cache_write_tokens"):
        val = raw.get(name)
        if val is not None:
            if type(val) is not int:
                return None
            shaped[name] = val
    for name in ("cost_usd", "cost"):
        val = raw.get(name)
        if val is not None:
            fval = _finite_float(val)
            if fval is None:
                return None
            shaped[name] = fval
    currency = raw.get("currency")
    if currency is not None:
        if currency not in _VALID_CURRENCIES:
            return None
        shaped["currency"] = currency
    quota_raw = raw.get("quota")
    if quota_raw is not None:
        quota_shaped = _shape_usage_quota(quota_raw)
        if quota_shaped is None:
            return None
        shaped["quota"] = quota_shaped
    return shaped


def _fast_encode_chat_completion(body: Any) -> bytes | None:
    """Serialize a valid ``ChatCompletionResponse`` dict via ``msgspec.json``.

    Mirrors ``ChatCompletionResponse.model_validate(body).model_dump(exclude_none=True)``
    with strict allowlist field filtering, defaults, and ``BillingUsage._billing_shape``
    key ordering. Returns ``None`` on any shape/type deviation so FastAPI's standard
    Pydantic response validation handles coercion or error reporting identically.
    """
    if not isinstance(body, dict):
        return None
    resp_id = body.get("id")
    obj = body.get("object", "chat.completion")
    created = body.get("created")
    model = body.get("model")
    raw_choices = body.get("choices")
    if (
        not isinstance(resp_id, str)
        or obj != "chat.completion"
        or type(created) is not int
        or not isinstance(model, str)
        or not isinstance(raw_choices, list)
    ):
        return None
    choices: list[dict[str, Any]] = []
    for raw_choice in raw_choices:
        if not isinstance(raw_choice, dict):
            return None
        idx = raw_choice.get("index")
        raw_msg = raw_choice.get("message")
        if type(idx) is not int or not isinstance(raw_msg, dict):
            return None
        role = raw_msg.get("role", "assistant")
        if role != "assistant":
            return None
        msg: dict[str, Any] = {"role": "assistant"}
        if "content" not in raw_msg:
            msg["content"] = ""
        else:
            content = raw_msg["content"]
            if content is not None:
                if not isinstance(content, str):
                    return None
                msg["content"] = content
        rc = raw_msg.get("reasoning_content")
        if rc is not None:
            if not isinstance(rc, str):
                return None
            msg["reasoning_content"] = rc
        tc = raw_msg.get("tool_calls")
        if tc is not None:
            if not isinstance(tc, list) or not all(isinstance(item, dict) for item in tc):
                return None
            msg["tool_calls"] = tc
        choice: dict[str, Any] = {"index": idx, "message": msg}
        fr = raw_choice.get("finish_reason")
        if fr is not None:
            if not isinstance(fr, str):
                return None
            choice["finish_reason"] = fr
        lp = raw_choice.get("logprobs")
        if lp is not None:
            if not isinstance(lp, dict):
                return None
            choice["logprobs"] = lp
        choices.append(choice)
    shaped: dict[str, Any] = {
        "id": resp_id,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": choices,
    }
    raw_usage = body.get("usage")
    if raw_usage is not None:
        shaped_usage = _shape_usage(raw_usage)
        if shaped_usage is None:
            return None
        shaped["usage"] = shaped_usage
    try:
        return msgspec.json.encode(shaped)
    except (TypeError, ValueError):
        # ValueError includes UnicodeEncodeError (e.g. lone UTF-16 surrogates).
        return None


def _is_bodyless_status(status_code: int) -> bool:
    """Return True for HTTP status codes that forbid a response body (1xx, 204, 205, 304)."""
    return status_code in (204, 205, 304) or 100 <= status_code < 200


def _has_content_type_header(response: Response) -> bool:
    """Return True when *response* explicitly declares a ``Content-Type`` header."""
    return any(raw_name.lower() == b"content-type" for raw_name, _ in response.raw_headers)


def _copy_http_response_headers(
    src: Response,
    dst: Response,
    *,
    drop_content_headers: bool,
) -> None:
    """Copy raw headers from *src* to *dst*, preserving repeated headers (e.g. ``Set-Cookie``)."""
    skip = (b"content-length", b"content-type") if drop_content_headers else (b"content-length",)
    for raw_name, raw_value in src.raw_headers:
        if raw_name.lower() in skip:
            continue
        dst.raw_headers.append((raw_name, raw_value))


def _make_bodyless_response(src: Response, status_code: int) -> Response:
    """Build a 0-byte response for 1xx/204/205/304 with no Content-Type/Content-Length."""
    resp = Response(status_code=status_code)
    resp.raw_headers[:] = [
        (k, v) for k, v in resp.raw_headers if k.lower() not in (b"content-length", b"content-type")
    ]
    _copy_http_response_headers(src, resp, drop_content_headers=True)
    return resp


async def render_chat_http(
    outcome: ChatOutcome,
    request: Request,
    http_response: Response,
    *,
    fast_chat_response: bool = False,
) -> Any:
    """Return what the Chat route answers *outcome* with.

    A streaming outcome is primed before the response starts (an uncommitted
    failure raises ``HTTPException``); a forced stream is buffered behind
    whitespace keepalives and answered as one JSON body.
    """
    if isinstance(outcome, ChatResponse):
        if outcome.provider_header is not None:
            http_response.headers["X-Provider"] = outcome.provider_header
        if fast_chat_response:
            encoded = _fast_encode_chat_completion(outcome.body)
            if encoded is not None:
                status_code = http_response.status_code or 200
                if _is_bodyless_status(status_code):
                    return _make_bodyless_response(http_response, status_code)
                has_custom_ct = _has_content_type_header(http_response)
                resp = Response(
                    content=encoded,
                    status_code=status_code,
                    media_type=None if has_custom_ct else "application/json",
                )
                _copy_http_response_headers(
                    http_response, resp, drop_content_headers=not has_custom_ct
                )
                return resp
        return outcome.body
    return await _render_chat_stream(outcome, request, http_response)


async def _render_chat_stream(
    stream: ChatStream, request: Request, http_response: Response
) -> Response:
    if stream.buffered:
        keepalive_gen = _streaming_response_with_keepalive(
            stream.session_stream(bind_task=False),
            request_id=stream.request_id,
            model=stream.model,
            request_headers=stream.request_headers,
            force_close_source=stream.adapter_chunks,
        )
        first_chunk: bytes | None = None
        try:
            first_chunk = await await_while_connected(request, keepalive_gen.__anext__())
        except ClientDisconnectedError:
            await _close_stream_quietly(keepalive_gen)
            await stream.aclose()
            return Response(status_code=499)
        except StopAsyncIteration:
            first_chunk = None
        except HTTPException:
            await _close_stream_quietly(keepalive_gen)
            await stream.aclose()
            # A pre-first-byte upstream error on this path is relayed to the
            # client with the upstream's own status: the stream converts it to
            # an in-band error frame and the buffering wrapper re-raises that
            # frame's ``code`` as a fresh HTTPException carrying no
            # ``_routing``. So the handler's own attribution below resolves to
            # the "router" sentinel and publishes nothing, and a relayed 401
            # arrives at RequestLogMiddleware and the failed-request rule as a
            # bare, unattributed 401 — filed as routine client-auth churn, the
            # exact silence this alerting exists to break. The label has to be
            # republished *here*, in the request's own context: the stream
            # generator runs inside the wrapper's reader task, so its own
            # publish landed in a context copy that ends with the task.
            req_ctx.publish_upstream_provider(stream.session.error_provider)
            if stream.session.model_queued:
                req_ctx.mark_model_queued()
            refusal = stream.session.refusal
            if refusal is not None:
                # As the SSE path answers it (ChatStream.prime): the refusal's
                # body and ``Retry-After``, which the re-raised frame lacks.
                raise refusal.http_exception() from None
            raise
        except BaseException:
            await _close_stream_quietly(keepalive_gen)
            await stream.aclose()
            raise
        if stream.provider_header:
            http_response.headers["X-Provider"] = stream.provider_header

        # This path emits keepalive whitespace to keep intermediaries alive;
        # without no-transform / no-buffering a CDN (e.g. Cloudflare) can
        # buffer it and defeat the keepalive on long completions.
        request.scope.setdefault("state", {})[STREAMING_RESPONSE_SCOPE_STATE_KEY] = True
        streaming_headers: dict[str, str] = {
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        }
        if stream.provider_header:
            streaming_headers["X-Provider"] = stream.provider_header

        stream.adopt(first_chunk, keepalive_gen)
        return ClosingStreamingResponse(
            stream.frames(),
            media_type="application/json",
            headers=streaming_headers,
        )

    try:
        await await_while_connected(request, stream.prime())
    except ClientDisconnectedError:
        await stream.aclose()
        return Response(status_code=499)
    # `no-transform` stops intermediary CDNs (e.g. Cloudflare) from buffering
    # the stream to compress it, which collapses TTFT to total latency.
    response_headers = {
        "Cache-Control": "no-cache, no-transform",
        "X-Accel-Buffering": "no",
    }
    if stream.provider_header:
        response_headers["X-Provider"] = stream.provider_header
    return ClosingStreamingResponse(
        stream.frames_bytes(),
        media_type="text/event-stream",
        headers=response_headers,
    )


@router.post(
    "/v1/chat/completions",
    response_model=ChatCompletionResponse,
    response_model_exclude_none=True,
    responses={
        400: {"model": ErrorResponse, "description": "Bad Request"},
        404: {"model": ErrorResponse, "description": "Model Not Found"},
        429: {"model": ErrorResponse, "description": "Too Many Requests"},
        500: {"model": ErrorResponse, "description": "Server Error"},
        503: {"model": ErrorResponse, "description": "Service Unavailable"},
    },
)
@estimated_as("chat")
async def chat_completions(
    request: Request,
    http_response: Response,
    authorization: str | None = Header(None),
    user_ctx: dict = Depends(verify_api_key),
    router_exec=Depends(get_router),
    log_store=Depends(get_log_store),
    model_router_registry=Depends(get_model_router_registry),
    model_visibility_resolver=Depends(get_model_visibility_resolver),
    runtime_settings: RuntimeSettings | None = Depends(get_runtime_settings),
    completions_logger: CompletionsLogger = Depends(get_completions_logger),
    pricing_lookup: PricingLookup = Depends(get_pricing_lookup),
    cost_tracker: CostTracker = Depends(get_cost_tracker),
    _concurrency_slot=Depends(enforce_user_concurrency),
    _streams: list[ChatStream] = Depends(release_unstarted_chat_streams, scope="request"),
    _experiment: None = Depends(capture_for("chat"), scope="request"),
) -> dict[str, Any]:
    """Handle chat completion requests with routing and fallback.

    Reads the request and serves it through :func:`execute_chat`, which the
    Responses API, the compatibility routes and the batch worker call too.
    An experiment takes its copy of the request before this runs, once it is
    admitted (``serving.experiments.edge``).
    """
    try:
        body = await take_json_body(request)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, unreadable_body_detail(e)) from e
    serving = serve_chat_http(
        body,
        request,
        http_response,
        authorization=authorization,
        user_ctx=user_ctx,
        concurrency_slot=_concurrency_slot,
        streams=_streams,
        services=ChatServices(
            router=router_exec,
            model_router_registry=model_router_registry,
            visibility=model_visibility_resolver,
            log_store=log_store,
            completions_logger=completions_logger,
            pricing_lookup=pricing_lookup,
            cost_tracker=cost_tracker,
            app_services=getattr(request.app.state, "services", None),
        ),
        runtime_settings=runtime_settings,
        fast_chat_response=bool(request.scope.get("_fast_chat_route")),
    )
    # The body is the call's now, and the call lets it go once it has built
    # what it serves the request from (execute_chat): this frame keeps none of
    # it while the answer is awaited, which an upstream can take minutes to
    # start.
    del body
    return await serving


async def serve_chat_http(
    body: Any,
    request: Request,
    http_response: Response,
    *,
    authorization: str | None,
    user_ctx: Mapping[str, Any],
    concurrency_slot: object,
    streams: list[ChatStream],
    services: ChatServices,
    runtime_settings: RuntimeSettings | None,
    options: ChatOptions | None = None,
    fast_chat_response: bool = False,
) -> Any:
    """Serve a decoded chat request for an HTTP route and render the answer.

    For ``/v1/chat/completions`` and the compatibility routes, each under its
    own concurrency dependency: *concurrency_slot* is what it yielded, and
    *streams* what :func:`release_unstarted_chat_streams` yielded. *options*
    default to :meth:`ChatOptions.online`; ``/v1/completions`` passes
    :meth:`ChatOptions.text`.
    """
    executing = execute_chat(
        body,
        ExecutionContext(
            user_ctx=read_only(user_ctx),
            origin=client_origin(request, authorization=authorization),
            admission=admission_from(concurrency_slot),
            batch=None,
            timeout_probe=timeout_probe(request),
        ),
        services,
        options if options is not None else ChatOptions.online(runtime_settings),
    )
    # As in chat_completions: the call holds the body, and this frame does not.
    del body
    outcome = await executing
    if isinstance(outcome, ChatStream):
        try:
            streams.append(outcome)
        except BaseException:
            await outcome.aclose()
            raise
    return await render_chat_http(
        outcome, request, http_response, fast_chat_response=fast_chat_response
    )


def _reasoning_error(exc: ReasoningRefusal) -> HTTPException:
    return RoutingRefusal(
        exc.status,
        str(exc),
        "invalid_request_error" if exc.status == 400 else "server_error",
        exc.code,
        5 if exc.status == 503 else None,
    ).http_exception()


async def execute_chat(
    body: Any,
    ctx: ExecutionContext,
    services: ChatServices,
    options: ChatOptions,
) -> ChatOutcome:
    """Serve one chat completion request: online, delegated, or as a batch item.

    *body* is the decoded request body; it is validated here, so a caller that
    translated it (the Responses API) gets the same 400 for an invalid one.
    Routes through the model's own router (FixedRouter, RouteWise, ...), whose
    selection, retries, fallback and health this does not touch; bills, logs
    and reports the routing observation of a non-streaming request within the
    call. A streaming request is returned as a :class:`ChatStream`, not yet
    read. Errors are raised as ``HTTPException`` with the status and message
    the route answers with.
    """
    user_ctx = ctx.user_ctx
    router_exec = services.router
    log_store = services.log_store
    model_visibility_resolver = services.visibility
    runtime_settings = options.runtime_settings
    completions_logger = services.completions_logger
    # Element counts first: validation and every later step cost per element,
    # and the byte limit alone admits millions of them (serving/protocols/request_limits.py).
    limit_problem = chat_limit_problem(body)
    if isinstance(limit_problem, TooManyValues):
        raise HTTPException(413, too_large_detail(limit_problem))
    if limit_problem is not None:
        raise HTTPException(400, limit_problem)
    fast_parsed = _fast_parse_chat_request(body)
    payload: ChatCompletionRequest | _FastChatRequest
    fast_messages: list[dict[str, Any]] | None
    if fast_parsed is not None:
        payload, fast_messages = fast_parsed
    else:
        try:
            payload = ChatCompletionRequest.model_validate(body)
        except Exception as e:
            raise HTTPException(400, invalid_body_detail(body, e)) from e
        fast_messages = None

    intent = options.reasoning_intent
    if intent is None:
        try:
            intent = parse_reasoning(body, "chat")
        except InvalidReasoning as exc:
            raise RoutingRefusal(
                400, str(exc), "invalid_request_error", "invalid_reasoning"
            ).http_exception() from exc

    # The probe marker is honoured only from a caller who cannot abuse it: an
    # authenticated internal/admin key, never an agent-sandbox credential.
    # An untrusted caller's header is simply ignored — the request logs,
    # records routing observations and gets no X-Provider header, like any
    # other traffic. See serving/utils/synthetic_probe.py.
    is_synthetic_probe = is_trusted_probe_headers(ctx.origin.headers, user_ctx)
    # Published immediately, before any of the early 404/403 exits below:
    # RequestLogMiddleware demotes probe request lines from this ctx key, so a
    # later publish would leave a trusted probe's unknown-model 404 suppressed
    # in api_logs yet logged at INFO — the two noise controls disagreeing
    # about the same request.
    req_ctx.update({"synthetic_probe": is_synthetic_probe})
    # ``log_synthetic_probes`` opts probe traffic into api_logs persistence so
    # it (and its real usage/cost) shows in the requests dashboard. The
    # X-Provider header stays keyed on ``is_synthetic_probe``; the per-user
    # quota increment is unconditional (the marker affects noise, never money).
    # A setting read failure defaults to suppression.
    log_synthetic_probes = False
    if (
        is_synthetic_probe
        and runtime_settings is not None
        and hasattr(runtime_settings, "get_bool")
    ):
        try:
            log_synthetic_probes = await runtime_settings.get_bool("log_synthetic_probes")
        except Exception:
            log_synthetic_probes = False
    suppress_synthetic_logging = is_synthetic_probe and not log_synthetic_probes

    model = payload.model
    # One dump of the whole list: the same dicts as dumping each message, in a
    # third of the time (50,000 messages: 41 ms against 122 ms).
    messages = (
        fast_messages
        if fast_messages is not None
        else payload.model_dump(include={"messages"})["messages"]
    )

    # Debug-only: log inbound message roles to verify client behavior. Built
    # only when debug logging is on: the list is as long as the conversation.
    if logger.isEnabledFor(logging.DEBUG):
        roles = [msg.get("role") for msg in messages]
        logger.debug(
            "Inbound roles: model=%s, roles=%s, tool_messages=%d, total=%d",
            model,
            roles,
            roles.count("tool"),
            len(roles),
        )

    # A shadow keeps the id it was sampled under, so its row and routing
    # observations are named as its experiment result is.
    request_id = ctx.shadow.request_id if ctx.shadow is not None else f"req_{secrets.token_hex(16)}"
    start_time = time.time()
    is_authenticated = bool(user_ctx.get("authenticated"))
    # Whatever session the client declared, in whichever idiom it uses: the
    # gateway's own header, an agent's session header, or the session carried in
    # the request body (see serving/utils/session_identity.py). Coding agents
    # declare one but never under the canonical header, so reading that header
    # alone logged the whole agent fleet as session_id = NULL and left
    # ``session_id`` out of the routing ``params`` below.
    declared_session = session_identity(ctx.origin.headers, body)
    session_id = declared_session.session_id if declared_session is not None else None
    requested_stream = bool(payload.stream)
    text = options.text_completion
    force_streaming = text is None and await _should_force_chat_completions_streaming(
        runtime_settings,
        requested_stream,
    )
    effective_stream = requested_stream or force_streaming

    metadata = {
        "user_agent": ctx.origin.user_agent,
        "referer": ctx.origin.referer,
        "ip": ctx.origin.ip.client_ip,
        "authorization": ctx.origin.authorization_header or is_authenticated,
        "authenticated": is_authenticated,
        "user_id": user_ctx.get("user_id"),
    }
    # The key the usage is attributed to, for its owner's per-key views.
    if user_ctx.get("api_key_id") is not None:
        metadata["api_key_id"] = user_ctx["api_key_id"]
    if user_ctx.get("project_id"):
        metadata["project_id"] = user_ctx["project_id"]
    if is_synthetic_probe:
        metadata["synthetic_probe"] = True
    if text is not None:
        metadata["surface"] = TEXT_COMPLETION_SURFACE
    if declared_session is not None:
        metadata["session_id"] = session_id
        metadata["session_id_source"] = declared_session.source
    # Present only when the caller authenticated with an agent-sandbox
    # capability token; lands in api_logs.agent_job_id, which is both the
    # owner's cost report and the ledger the job's budget is measured from.
    if user_ctx.get("agent_job_id"):
        metadata["agent_job_id"] = user_ctx["agent_job_id"]
    # Present only when the batch worker runs the request for a batch
    # (serving/batch/dispatch.py); lands in api_logs.batch_job_id, the batch's
    # cost and usage attribution, with the item and attempt in the metadata.
    # Or, for a turn of the console Playground, the word that it is one.
    metadata.update(ctx.source_log_metadata())
    metadata.update(ledger_attribution(user_ctx, started_at=start_time))

    early_params: dict[str, Any] = {"stream": effective_stream}
    if session_id:
        early_params["session_id"] = session_id

    # A request naming an auto model (``auto``, ``auto-<tier>``) is rewritten
    # here to the model its tier chooses, and from here on is served exactly as
    # a request naming that model: the access check below runs on it, its own
    # router picks the endpoint, and it is logged and billed under it with the
    # decision in ``metadata.auto`` (serving/auto_mode.py). The caller is not
    # told which model that is: responses name the auto model, and so do error
    # messages.
    auto_selection: AutoSelection | None = None
    auto_mode = await auto_mode_for(model, services.app_services)
    if auto_mode is not None:
        features = openai_features(
            messages,
            tools=payload.tools,
            response_format=(
                payload.response_format.model_dump(by_alias=True, exclude_none=True)
                if payload.response_format is not None
                else None
            ),
            max_tokens=payload.max_tokens,
            required_modalities=_required_modalities(messages),
        )
        try:
            auto_selection, execution = await auto_mode.select_with_checkout(
                model,
                features,
                intent=intent,
                router_exec=router_exec,
                user_ctx=user_ctx,
                visibility_resolver=model_visibility_resolver,
                session=session_key(user_ctx, declared_session, conversation_fingerprint(messages)),
                app_services=services.app_services,
            )
            del features
        except ReasoningRefusal as exc:
            raise _reasoning_error(exc) from exc
        except AutoModelUnavailable as exc:
            if log_store and not suppress_synthetic_logging:
                completions_logger.schedule_log(
                    request_id,
                    {
                        "request_id": request_id,
                        "model_id": model,
                        "provider": "router",
                        "prompt": messages,
                        "response": None,
                        "usage": None,
                        "latency_ms": int((time.time() - start_time) * 1000),
                        "status_code": exc.status_code,
                        "error": exc.detail or f"Model '{model}' not found",
                        "params": early_params,
                        "metadata": metadata,
                        "pricing": None,
                        "request_payload": body,
                    },
                )
            if exc.reasoning is not None:
                raise _reasoning_error(exc.reasoning) from exc
            if exc.status_code == 404:
                req_ctx.mark_model_not_found()
                raise HTTPException(404, model_not_found_detail(model, user_ctx=user_ctx)) from None
            raise HTTPException(exc.status_code, exc.detail) from None
    else:
        execution = checkout_model(
            model,
            router_exec=router_exec,
            app_services=services.app_services,
        )

    async with execution:
        running = _execute_chat_bound(
            execution,
            body=body,
            payload=payload,
            intent=intent,
            messages=messages,
            model=model,
            auto_selection=auto_selection,
            ctx=ctx,
            services=services,
            options=options,
            request_id=request_id,
            start_time=start_time,
            metadata=metadata,
            early_params=early_params,
            session_id=session_id,
            text=text,
            effective_stream=effective_stream,
            force_streaming=force_streaming,
            is_synthetic_probe=is_synthetic_probe,
            suppress_synthetic_logging=suppress_synthetic_logging,
        )
        del body, payload, messages
        return await running


async def _execute_chat_bound(
    execution: BoundRequestExecution,
    *,
    body: Any,
    payload: ChatCompletionRequest,
    intent: ReasoningIntent,
    messages: list[dict[str, Any]],
    model: str,
    auto_selection: AutoSelection | None,
    ctx: ExecutionContext,
    services: ChatServices,
    options: ChatOptions,
    request_id: str,
    start_time: float,
    metadata: dict[str, Any],
    early_params: dict[str, Any],
    session_id: str | None,
    text: TextCompletion | None,
    effective_stream: bool,
    force_streaming: bool,
    is_synthetic_probe: bool,
    suppress_synthetic_logging: bool,
) -> ChatOutcome:
    user_ctx = ctx.user_ctx
    model_router_registry = services.model_router_registry
    model_visibility_resolver = services.visibility
    log_store = services.log_store
    completions_logger = services.completions_logger
    pricing_lookup = services.pricing_lookup
    cost_tracker = services.cost_tracker

    if auto_selection is not None:
        apply_to_chat_request(auto_selection, payload, intent)
        hide_served_model(auto_selection)
        model = auto_selection.model_id
        metadata["auto"] = auto_selection.log_metadata()
    # The model name the client is shown, when it is not the one serving it.
    response_model = auto_selection.requested if auto_selection is not None else None

    bound_bundle = execution.bundle
    effective_router_exec = execution.effective_router_exec

    # Check if model has routing configured
    if execution.route is None:
        if log_store and not suppress_synthetic_logging:
            completions_logger.schedule_log(
                request_id,
                {
                    "request_id": request_id,
                    "model_id": model,
                    "provider": "router",
                    "prompt": messages,
                    "response": None,
                    "usage": None,
                    "latency_ms": int((time.time() - start_time) * 1000),
                    "status_code": 404,
                    "error": f"Model '{model}' not found",
                    "params": early_params,
                    "metadata": metadata,
                    "pricing": None,
                    "request_payload": body,
                },
            )
        req_ctx.mark_model_not_found()
        raise HTTPException(404, model_not_found_detail(model, user_ctx=user_ctx))

    # Every reason the caller may not use this model gets one answer: the model
    # does not exist. A sandbox cannot enumerate what is outside its scope by
    # reading the difference between 403 and 404 (serving/model_access.py).
    route = execution.route
    denial = await execution.check_access(
        user_ctx,
        visibility_resolver=model_visibility_resolver,
    )
    if denial is not None:
        if denial is ModelAccessDenial.ROLE:
            logger.info(
                "Insufficient role for model",
                extra={
                    "model": model,
                    "user_id": user_ctx.get("user_id"),
                    "role": user_ctx.get("role", "free"),
                },
            )
        # An unpublished route is a runtime model creation that has not
        # committed yet. It is refused without a request log row, as it was
        # before this check was shared.
        if (
            denial is not ModelAccessDenial.UNPUBLISHED
            and log_store
            and not suppress_synthetic_logging
        ):
            completions_logger.schedule_log(
                request_id,
                {
                    "request_id": request_id,
                    "model_id": model,
                    "provider": "router",
                    "prompt": messages,
                    "response": None,
                    "usage": None,
                    "latency_ms": int((time.time() - start_time) * 1000),
                    "status_code": 404,
                    "error": f"Model '{model}' not found",
                    "params": early_params,
                    "metadata": metadata,
                    "pricing": None,
                    "request_payload": body,
                },
            )
        req_ctx.mark_model_not_found()
        raise HTTPException(404, model_not_found_detail(model, user_ctx=user_ctx))

    # The concurrency dependency saw the caller's virtual auto model before
    # selection. Move its full-lifetime load count to the concrete canonical
    # model now that dispatch has resolved it (nothing to move for a batch item).
    route_model = route_canonical_model_id(route, model)
    ctx.admission.retarget(route_model)
    # ``api_logs.served_model_id``: the model behind an alias. A shadow goes
    # where its experiment sends it, which only the experiment's runner knows,
    # so its row leaves this unset.
    served_model_id = route_model if ctx.shadow is None else None

    if text is None and completion_model(route):
        # A model with no chat template: every engine of it could only answer
        # 400 to a chat request. Refused before anything runs, with OpenAI's
        # answer for the case, which points to /v1/completions. Streamed or not,
        # and for a batch item too, which then fails for good.
        refusal = chat_refusal_detail(options.chat_endpoint)
        if log_store and not suppress_synthetic_logging:
            completions_logger.schedule_log(
                request_id,
                {
                    "request_id": request_id,
                    "model_id": model,
                    "served_model_id": served_model_id,
                    "provider": "router",
                    "prompt": messages,
                    "response": None,
                    "usage": None,
                    "latency_ms": int((time.time() - start_time) * 1000),
                    "status_code": 400,
                    "error": refusal["error"]["message"],
                    "params": early_params,
                    "metadata": metadata,
                    "pricing": None,
                    "request_payload": body,
                },
            )
        raise HTTPException(status_code=400, detail=refusal)

    policy = policy_for(route) if text is None else None
    if policy is None:
        require_route_pricing(route)

    # Extract parameters
    params: dict[str, Any] = {"stream": effective_stream}
    if payload.temperature is not None:
        params["temperature"] = payload.temperature
    if payload.top_p is not None:
        params["top_p"] = payload.top_p
    if payload.top_k is not None:
        params["top_k"] = payload.top_k
    if payload.min_p is not None:
        params["min_p"] = payload.min_p
    # The one output limit, ``max_completion_tokens`` folded in by the schema.
    # Without one, an OpenAI-compatible route that declared its limits sends its
    # max_output_length where the prompt leaves room
    # (OpenAICompatAdapter._apply_default_output_limit).
    if payload.max_tokens is not None:
        params["max_tokens"] = payload.max_tokens
    if payload.stop is not None:
        params["stop"] = payload.stop
    if payload.seed is not None:
        params["seed"] = payload.seed
    if payload.frequency_penalty is not None:
        params["frequency_penalty"] = payload.frequency_penalty
    if payload.presence_penalty is not None:
        params["presence_penalty"] = payload.presence_penalty
    if payload.logprobs is not None:
        params["logprobs"] = payload.logprobs
    if payload.top_logprobs is not None:
        params["top_logprobs"] = payload.top_logprobs
    if payload.logprob_token_ids is not None:
        params["logprob_token_ids"] = payload.logprob_token_ids
    if payload.reasoning_effort is not None:
        params["reasoning_effort"] = payload.reasoning_effort
    if intent.mode == "off" and payload.reasoning_effort is None:
        # Also covers the template switch. Never forward arbitrary template kwargs.
        params["thinking"] = {"type": "disabled"}
    elif payload.thinking is not None and intent.mode != "off":
        params["thinking"] = payload.thinking
    if payload.tools is not None:
        params["tools"] = payload.tools
    if payload.tool_choice is not None:
        params["tool_choice"] = payload.tool_choice
    if payload.parallel_tool_calls is not None:
        params["parallel_tool_calls"] = payload.parallel_tool_calls
    if payload.response_format is not None:
        params["response_format"] = payload.response_format.model_dump(
            by_alias=True, exclude_none=True
        )
    if session_id:
        params["session_id"] = session_id

    # Stable user identifier used by cost tracking
    user_id: str = user_ctx.get("user_id") or "anonymous"

    # Affinity key for multi-key API rotation — pinned to the specific
    # hyi-xxx key in use (not user_id, since a user may have multiple keys),
    # or to the grant for a sandbox, which presents no key hash.
    auth_key_hash = user_ctx.get("auth_key_hash")
    ip_info = ctx.origin.ip
    affinity_key = derive_affinity_key(
        auth_key_hash,
        ip_info,
        grant_id=user_ctx.get("agent_grant_id"),
    )
    req_ctx.update(
        {
            "request_id": request_id,
            "auth_key_hash": auth_key_hash or "_anon",
            "affinity_key": affinity_key,
            req_ctx.CLIENT_SESSION: session_id,
            # synthetic_probe is already published, right after the trust
            # check — before the early 404/403 exits above.
            # User identity for blast-radius reporting — the routing layer reads
            # these to name the callers a failure streak hit in circuit-breaker
            # alerts.
            "user_id": user_id,
            "user_name": user_ctx.get("user_name"),
        }
    )

    # Provider pinning: allows the harness (or admin tooling) to force routing
    # to a specific backend.  Only honoured for admin users to prevent abuse.
    pin_provider = ctx.origin.headers.get("X-Route-Pin")
    if pin_provider and not user_ctx.get("is_admin", False):
        pin_provider = None  # silently ignore for non-admin
    if pin_provider:
        pin_provider = current_provider_name(pin_provider.strip())

    # Typed routing context. Enriched once the adapter response surfaces its
    # ``_routing`` dict via ``merge_adapter_routing``. Frozen — every
    # enrichment returns a new instance.
    routing: RoutingInfo = build_initial_routing_info(
        payload, request_id=request_id, pin_provider=pin_provider
    )

    def get_adapter_config_for_provider(provider_name: str, base_url: str | None = None) -> Any:
        """Return the adapter config object for the provider/base_url used."""
        if model not in effective_router_exec.routes:
            return None
        route_config = effective_router_exec.routes[model]
        for adapter, _ in route_config.adapters:
            cfg = getattr(adapter, "config", None)
            if not cfg:
                continue
            if cfg.provider != provider_name:
                continue
            if base_url and getattr(cfg, "base_url", None) != base_url:
                continue
            return cfg
        return None

    def get_single_route_provider() -> str | None:
        """Return a provider name when the route has exactly one backend."""
        if len(route.adapters) != 1:
            return None
        adapter, _ = route.adapters[0]
        config = getattr(adapter, "config", None)
        return getattr(config, "provider", None)

    # Non-text modalities this request needs; computed once for both the
    # pre-flight capability check and modality-aware routing below.
    required_modalities = _required_modalities(messages)

    # Pre-flight: reject media content when the model does not support it.
    # This check is placed before routing so both streaming and non-streaming
    # paths get a clean 400 instead of silently stripping image/audio blocks.
    route_config = effective_router_exec.routes.get(model)
    if required_modalities:
        # A model "supports" a modality if ANY of its routes declares it (the union
        # across routes). The modality-aware router then dispatches media only to
        # the routes that actually accept it, so this 400 fires only when no route
        # can handle the modality at all. A lab route serves batch work only, so
        # what it accepts counts for a batch item alone: an interactive request
        # that only a lab route could take would pass here and fail as a 503.
        supported_modalities: set[str] = set()
        if route_config and route_config.adapters:
            for _route_adapter, _ in route_config.adapters:
                if ctx.batch is None and is_lab_route(_route_adapter):
                    continue
                supported_modalities.update(_route_adapter.config.input_modalities or ["text"])
        unsupported_modality = _find_unsupported_modality(messages, sorted(supported_modalities))
        if unsupported_modality:
            error_message = f"Model '{model}' does not support {unsupported_modality} input"
            if log_store and not suppress_synthetic_logging:
                completions_logger.schedule_log(
                    request_id,
                    {
                        "request_id": request_id,
                        "model_id": model,
                        "served_model_id": served_model_id,
                        "provider": "router",
                        "prompt": messages,
                        "response": None,
                        "usage": None,
                        "latency_ms": int((time.time() - start_time) * 1000),
                        "status_code": 400,
                        "error": error_message,
                        "params": early_params,
                        "metadata": metadata,
                        "pricing": None,
                        "request_payload": body,
                    },
                )
            raise HTTPException(status_code=400, detail=error_message)

    # Pre-flight: validate pin_provider before routing.  For streaming this is
    # critical (HTTP 200 is already committed once StreamingResponse starts),
    # but we check unconditionally so non-stream also gets a clean 400.
    if pin_provider:
        route = effective_router_exec.routes.get(model)
        if not route or not any(
            (
                adapter.config.provider == pin_provider
                or endpoint_id_for_adapter(adapter) == pin_provider
            )
            and weight > 0
            for adapter, weight in route.adapters
        ):
            raise HTTPException(
                status_code=400,
                detail=f"Pinned provider '{pin_provider}' not found for model {model}",
            )

    lab_routes = ctx.batch is not None and (
        ctx.shadow is not None
        or (
            bound_bundle.strategy == "fixed"
            and type(bound_bundle.router) is type(effective_router_exec)
            if bound_bundle is not None
            else batch_lab_routes(effective_router_exec, model_router_registry, model)
        )
    )
    batch_scope = (
        batch_endpoint_scope(effective_router_exec, model, lab_routes=lab_routes)
        if ctx.batch is not None
        else None
    )
    if batch_scope is not None and not batch_scope:
        # A text completion waits only for a route that serves one.
        if batch_scope_paused(
            effective_router_exec, model, lab_routes=lab_routes, text=text is not None
        ):
            raise HTTPException(
                status_code=503, detail=batch_route_paused_message(model)
            ) from BatchRoutesPaused(model)
        raise HTTPException(status_code=400, detail=batch_route_refusal(model))

    # The routes that may serve the request: the item's batch range for a batch
    # item, and every route but the lab routes otherwise. Weight, circuit and
    # admin state do not narrow it: they change by the minute, as for the batch
    # range.
    serving_routes = (
        [
            adapter
            for adapter, _ in route_config.adapters
            if (
                adapter_in_endpoint_scope(adapter, batch_scope)
                if ctx.batch is not None
                else not is_lab_route(adapter)
            )
        ]
        if route_config is not None
        else []
    )
    endpoint_scope = batch_scope
    if text is not None:
        # A text completion goes to the routes that serve one and nowhere
        # else: the range narrows every selection, retry and fallback to them,
        # as a batch item's does to the batch routes. A model with none is
        # refused before anything runs, unless it is a batch item whose only
        # such routes are lab routes switched off: that waits, as above.
        serving_routes = [adapter for adapter in serving_routes if serves_text_completions(adapter)]
        if not serving_routes:
            if ctx.batch is not None and batch_scope_paused(
                effective_router_exec, model, lab_routes=lab_routes, text=True
            ):
                raise HTTPException(
                    status_code=503, detail=batch_route_paused_message(model)
                ) from BatchRoutesPaused(model)
            text_refusal = text_completion_refusal(
                response_model or model, chat=not completion_model(route)
            )
            if log_store and not suppress_synthetic_logging:
                completions_logger.schedule_log(
                    request_id,
                    {
                        "request_id": request_id,
                        "model_id": model,
                        "served_model_id": served_model_id,
                        "provider": "router",
                        "prompt": messages,
                        "response": None,
                        "usage": None,
                        "latency_ms": int((time.time() - start_time) * 1000),
                        "status_code": 400,
                        "error": text_refusal,
                        "params": early_params,
                        "metadata": metadata,
                        "pricing": None,
                        "request_payload": body,
                    },
                )
            raise HTTPException(status_code=400, detail=text_refusal)
        endpoint_scope = frozenset(endpoint_id_for_adapter(adapter) for adapter in serving_routes)

    resolved = None
    try:
        if policy is not None:
            resolved = policy.resolve(intent, candidate=payload.reasoning_effort)
            if resolved is None:
                require_route_pricing(route)
        if resolved is not None:
            endpoint_scope = policy.scope(
                resolved,
                route,
                modalities=required_modalities,
                existing=endpoint_scope,
                pin=pin_provider,
                batch=ctx.batch is not None,
            )
            # Check every endpoint inside the enforced request scope, including
            # backups. Health and capacity are transient and cannot waive pricing.
            for adapter, _weight in route.adapters:
                if endpoint_id_for_adapter(adapter) in endpoint_scope:
                    require_source_pricing(adapter.config)
            if not effective_router_exec.eligible_adapters(
                model, endpoint_scope=endpoint_scope, batch=lab_routes
            ):
                raise unavailable()
            serving_routes = [
                adapter
                for adapter in serving_routes
                if adapter_in_endpoint_scope(adapter, endpoint_scope)
            ]
            params.pop("thinking", None)
            params["reasoning_effort"] = resolved.level
    except ReasoningRefusal as exc:
        raise _reasoning_error(exc) from exc

    # Pre-flight: refuse ``logprob_token_ids`` a route could drop, before routing
    # and before a stream commits its 200. A route that does not take the field
    # drops it and answers with ordinary logprobs, which a client cannot tell
    # from the ones it asked for. No router narrows its candidates by the field,
    # so every route that may serve the request must take it. An empty list asks
    # for nothing, as the schema reads it, so dropping one loses nothing and it
    # is not refused.
    if payload.logprob_token_ids and route_config is not None:
        logprob_refusal = logprob_token_ids_refusal(model, serving_routes)
        if logprob_refusal is not None:
            if log_store and not suppress_synthetic_logging:
                completions_logger.schedule_log(
                    request_id,
                    {
                        "request_id": request_id,
                        "model_id": model,
                        "served_model_id": served_model_id,
                        "provider": "router",
                        "prompt": messages,
                        "response": None,
                        "usage": None,
                        "latency_ms": int((time.time() - start_time) * 1000),
                        "status_code": 400,
                        "error": logprob_refusal,
                        "params": early_params,
                        "metadata": metadata,
                        "pricing": None,
                        "request_payload": body,
                    },
                )
            raise HTTPException(status_code=400, detail=logprob_refusal)

    # Per-model routing strategy via ModelRouterRegistry. Pinned requests still
    # bypass RouteWise, but both selected routers now share one execution call
    # contract below.
    # A text completion, narrowed to its routes, leaves the caller's endpoint
    # affinity alone, as a batch item does: following it there would re-pin the
    # caller's chat requests to those routes.
    active_router = execution.active_router(
        pin_provider=pin_provider,
        model_router_registry=model_router_registry,
        shadow_override=ctx.shadow is not None,
    )
    if resolved is not None:
        reference_router = routewise_router_for(active_router)
        if reference_router is not None:
            reference_router.require_reference_pricing(model, endpoint_scope)
    caller_role_for_gate = (user_ctx or {}).get("role") or "free"
    model_role_exempt = bool(is_model_reserved_for(route_model, user_ctx))
    req_ctx_values = req_ctx.get()
    # A composed router delegates to gated leaves without exposing their gate.
    # Keep the caller's verified role, identity, and reservation on the routing
    # options; legacy custom strategies without an explicit ``routing_options``
    # parameter still receive only upstream params when unpinned.
    routing_options = (
        RoutingRequestOptions(
            pin_provider=pin_provider,
            required_modalities=required_modalities,
            endpoint_scope=endpoint_scope,
            affinity=ctx.batch is None and text is None,
            batch=lab_routes,
            caller_role=caller_role_for_gate,
            model_role_exempt=model_role_exempt,
            affinity_key=req_ctx_values.get("affinity_key") or None,
            caller_id=req_ctx.caller(),
            caller_label=req_ctx.caller_label(),
            bundle_lease=execution.lease or req_ctx.get_bundle_lease(),
        )
        if (
            pin_provider
            or required_modalities
            or endpoint_scope is not None
            or ctx.batch is not None
            or text is not None
            or model_role_exempt
            or bound_bundle is not None
            or ctx.shadow is not None
            or getattr(active_router, "dispatch_gate", None) is not None
            or _accepts_routing_options(active_router)
        )
        else None
    )
    if not effective_stream and _buffers_for_admission(options, params, route):
        force_streaming = True
        effective_stream = True
        params["stream"] = True

    # The request is served from here, for minutes if it streams, and the body
    # is read only for its log row: what the row keeps of it is built now and
    # the decoded body let go (serving.storage.bounded_log.served_chat_body).
    # The row is marked as cut, as it would have been.
    body, unlogged = served_chat_body(body, messages=messages, tools=params.get("tools"))
    if unlogged:
        metadata["payload_truncated"] = True

    # Thread the external request id into params so the router correlates its
    # routing metadata and observation under one id instead of generating a
    # divergent internal id.
    params["request_id"] = request_id
    router_params = dict(params)
    if resolved is not None:
        router_params["_resolved_reasoning"] = resolved
    if routing_options is not None:
        # Keep router-owned controls out of provider adapter kwargs. Empty
        # options are still omitted for one-release custom-router compatibility.
        router_params["routing_options"] = routing_options
    if text is not None:
        # For the adapter alone: routers pass their parameters on unchanged,
        # and the log row keeps ``params``, which the prompt stays out of.
        router_params[TEXT_COMPLETION_PARAM] = text

    # Streaming path
    if effective_stream:
        with execution.push_lease_context():
            raw_adapter_chunks = active_router.stream_chat_completion(
                model,
                messages,
                **router_params,
            )
        adapter_chunks = execution.wrap_stream(raw_adapter_chunks)

        session = StreamSession(
            routing=routing,
            model=model,
            messages=messages,
            params=params,
            request_id=request_id,
            start_time=start_time,
            request_headers=ctx.origin.headers,
            metadata=metadata,
            user_id=user_id,
            is_synthetic_probe=is_synthetic_probe,
            suppress_synthetic_logging=suppress_synthetic_logging,
            log_store=log_store,
            active_router=active_router,
            cost_tracker=cost_tracker,
            completions_logger=completions_logger,
            pricing_lookup=pricing_lookup,
            get_adapter_config_for_provider=get_adapter_config_for_provider,
            request_payload=body,
            strict_effort=resolved is not None,
            timeout_fired_probe=ctx.timeout_probe,
            response_model=response_model,
            spend_check=spend_check_of(user_ctx),
            served_model_id=served_model_id,
        )

        logger.debug(f"Creating StreamingResponse for model: {model}")

        chat_stream = ChatStream(
            session=session,
            adapter_chunks=adapter_chunks,
            buffered=force_streaming,
            request_id=request_id,
            model=response_model or model,
            request_headers=ctx.origin.headers,
            provider_header=get_single_route_provider() if is_synthetic_probe else None,
            frame_shape=text_completion_chunk if text is not None else None,
        )
        return execution.handoff(chat_stream)

    # Non-streaming path. Every reply the upstream generates for this request is
    # paid for upstream, so each is billed (_UpstreamCalls); one a cancellation
    # cuts short is billed by estimate once it was sent (_finalize_cancelled_reply).
    calls = _UpstreamCalls()
    # Read up front: ``ctx`` is rebound below when a reply is not a dict.
    timeout_fired = ctx.timeout_probe
    # A batch attempt cut off at its deadline is settled by the batch worker.
    bill_cancellation = ctx.batch is None
    # A batch item stores its whole answer itself (batch_items.response), so
    # its row keeps the answer without the logprobs (bounded_log.without_logprobs):
    # the queued row would otherwise hold them, decoded, until it is written.
    batch_item = ctx.batch is not None

    def _log_failure(exc: Exception, status_code: int, provider: str) -> None:
        """Queue the log row of a request answered with an error."""
        if not log_store or suppress_synthetic_logging:
            return
        exc_routing = getattr(exc, "_routing", None)
        metadata_for_error = metadata
        if isinstance(exc_routing, dict):
            metadata_for_error = {
                **metadata,
                **json_safe({k: v for k, v in exc_routing.items() if k != "upstream_cost_usd"}),
            }
        completions_logger.schedule_log(
            request_id,
            {
                "request_id": request_id,
                "model_id": model,
                "served_model_id": served_model_id,
                "provider": provider,
                "prompt": messages,
                "response": None,
                "usage": None,
                "latency_ms": int((time.time() - start_time) * 1000),
                "status_code": status_code,
                "error": format_exception_for_db(exc),
                "params": params,
                "metadata": metadata_for_error,
                "pricing": None,  # Error case - no pricing available
                "request_payload": body,
            },
        )

    async def _send(call_messages: list[dict[str, Any]]) -> Any:
        with execution.push_lease_context():
            return await active_router.chat_completion(model, call_messages, **router_params)

    try:
        response = await calls.call(_send, messages)
        wanted_format = requested_format(params)
        if wanted_format is not None:

            async def _retry(retry_messages: list[dict[str, Any]]) -> Any:
                return await calls.call(_send, retry_messages)

            response, metadata["structured_output"] = await conform_reply(
                response, wanted_format, _retry, messages
            )
        set_aside = [reply for reply in calls.replies if reply is not response]
        serializer_mode = resolve_mode(ctx.origin.headers)

        # Apply serializer: strip _routing metadata and enforce reasoning_content
        # policy (strict / passthrough), mirroring the streaming path contract.
        provider = "router"
        base_url = None
        unfiltered_response = response if isinstance(response, dict) else None
        if isinstance(response, dict):
            sanitize_result = sanitize_response(response, serializer_mode)
            response = sanitize_result.response_json
            if isinstance(response.get("usage"), dict):
                # An unreadable count is billed as 0 (token_utils.usage_count).
                # Not completed here: billing and the log read this usage, and
                # a total made up for the response model would change billing.
                response["usage"] = sanitize_usage(response["usage"])
            if response_model is not None:
                response.pop("provider", None)
                if "model" in response:
                    response["model"] = response_model
            routing_info = sanitize_result.routing_info
            if routing_info:
                routing = merge_adapter_routing(routing, routing_info)
                provider = routing.provider or "router"
                base_url = routing.base_url
                # See comment above: strip upstream_cost_usd before merging into metadata JSONB.
                # Persisted metadata intentionally keeps adapter-emitted legacy keys like
                # routewise for DB log compatibility; RoutingInfo.strategy_metadata is
                # only the in-process isolation boundary.
                metadata.update({k: v for k, v in routing_info.items() if k != "upstream_cost_usd"})  # type: ignore[arg-type]
        else:
            # Fallback: get provider from request context when response is not a dict
            ctx = req_ctx.get()
            if ctx and "provider" in ctx:
                provider = ctx["provider"]
                logger.debug(
                    f"Using provider from context for non-streaming DB logging: {provider}"
                )

        # Increment daily cost counter for billed requests (non-streaming).
        # Done before response return so ``routing.charged`` is populated for
        # usage billing while ``routing.upstream_cost_usd`` retains any
        # upstream-reported dollar cost.
        # Unconditional — probes included: the ``x-probe`` header must be able
        # to affect log noise but never cost/quota (mirrors embeddings.py).
        billed_usage = (
            normalize_usage(response.get("usage")) if isinstance(response, dict) else None
        )
        if set_aside:
            # The replies conform_reply asked for and did not return were
            # generated too: billed with the one returned, at its price, and
            # logged as billed. The client's copy keeps the returned reply's own.
            billed_usage = _total_usage(
                [billed_usage, *(_reply_usage(reply) for reply in set_aside)]
            )
        _ns_usage = billed_usage or {}
        # What the caller had spent before this charge, for the usage the
        # client is told (serving.servers.usage_billing): taken first, since
        # the charge goes into the spend ledger this reads.
        billing_check = spent_now(spend_check_of(user_ctx))
        if _ns_usage:
            routing = cost_tracker.charge(
                user_id=user_id,
                api_key_id=metadata.get("api_key_id"),
                routing=routing,
                **charge_kwargs(_ns_usage),
            )
        calls.settled = True

        # Background DB log so the row write doesn't block the HTTP response.
        if log_store and not suppress_synthetic_logging:
            # raw_dict_for_routing prefers adapter-emitted ``extra["pricing"]``
            # then falls back to a registry walk — same precedence the prior
            # ``routing_pricing or get_pricing_for_provider(...)`` had when
            # ``routing.pricing`` was a dict.
            pricing = pricing_lookup.raw_dict_for_routing(routing)
            completions_logger.schedule_log(
                request_id,
                {
                    "request_id": request_id,
                    "model_id": model,
                    "served_model_id": served_model_id,
                    "provider": provider,
                    "prompt": messages,
                    "response": without_logprobs(response) if batch_item else response,
                    "unfiltered_response": (
                        without_logprobs(unfiltered_response) if batch_item else unfiltered_response
                    ),
                    "usage": billed_usage,
                    "latency_ms": int((time.time() - start_time) * 1000),
                    "status_code": 200,
                    "params": completions_logger.build_db_params(
                        params,
                        provider,
                        base_url,
                        get_adapter_config_for_provider,
                    ),
                    "metadata": _metadata_with_fallback_diagnostic(metadata, routing),
                    "pricing": pricing,
                    "upstream_cost_usd": routing.upstream_cost_usd,
                    "request_payload": body,
                },
            )

        # Record routing observation for online learning (RouteWise)
        if not is_synthetic_probe:
            if not set_aside:
                ns_usage = billed_usage or {}
            else:
                raw_usage = response.get("usage", {}) if isinstance(response, dict) else {}
                ns_usage = normalize_usage(raw_usage) or {}
            # Authoritative observed cache usage from the provider, through the
            # canonical helper so this path shares one validation rule with
            # cost and persistence. None means "provider did not report" (NOT
            # equivalent to 0).
            cached_tokens = optional_token_count(ns_usage.get("cache_read_tokens"))
            completions_logger.record_routing_observation(
                active_router,
                model,
                routing if isinstance(response, dict) else None,
                request_id=request_id,
                ttft_ms=None,
                total_latency_ms=(time.time() - start_time) * 1000,
                prompt_tokens=int(ns_usage.get("prompt_tokens", 0) or 0),
                completion_tokens=int(ns_usage.get("completion_tokens", 0) or 0),
                success=True,
                cached_tokens=cached_tokens,
            )

        provider_header = provider if is_synthetic_probe and provider != "router" else None
        if isinstance(response, dict) and isinstance(response.get("usage"), dict):
            # The client's copy only: the response model requires all three
            # totals. It also states what the request was charged -- the
            # set-aside replies included -- and the caller's quota after it.
            client_usage = with_billing(
                sanitize_usage(response["usage"], complete=True),
                cost=routing.charged,
                check=billing_check,
            )
            response = {**response, "usage": client_usage}
        if text is not None:
            response = text_completion_response(response)
        return ChatResponse(response, provider_header)

    except asyncio.CancelledError:
        # TimeoutMiddleware's deadline, or the client gone. Not a failure of the
        # upstream, which goes on with the request: billed and logged without
        # awaiting anything, then the cancellation goes on.
        if bill_cancellation and not calls.settled:
            timed_out = False
            if timeout_fired is not None:
                with contextlib.suppress(Exception):
                    timed_out = bool(timeout_fired())
            _finalize_cancelled_reply(
                calls,
                timed_out=timed_out,
                routing=routing,
                request_id=request_id,
                model=model,
                messages=messages,
                params=params,
                body=body,
                metadata=metadata,
                user_id=user_id,
                start_time=start_time,
                services=services,
                log=bool(log_store) and not suppress_synthetic_logging,
                served_model_id=served_model_id,
            )
        raise

    # The refusals below are logged like any failed request, but recorded as no
    # routing observation: routing refused before any upstream was tried.
    except ProviderPinError as exc:
        _log_failure(exc, 400, "router")
        raise HTTPException(
            status_code=400,
            detail=scrub_error_for_user(exc, request_id, 400),
        ) from exc

    except UnsupportedInputModalityError as exc:
        # No enabled route takes the request's media: a 400 the client must not
        # retry. Caught here because it is a ValueError, which the generic
        # handler below would answer 500.
        _log_failure(exc, 400, "router")
        raise unsupported_modality_refusal(
            response_model or model, exc.modalities, request_id
        ).http_exception() from exc

    except (AllCircuitsOpenError, TargetUnavailableError, EngineDeclined) as exc:
        # An engine's admission process declined a request nothing else could
        # take -- one pinned to its route, say, which no router carries to the
        # cloud. The decline has no status of its own, and is no internal fault.
        #
        # Full provider outage: every circuit breaker for this model is open.
        # Surface this as 503 Service Unavailable so clients can distinguish
        # "we're temporarily overloaded / all upstreams down" from a generic
        # 500 server error, with a message that says so and ``Retry-After``.
        _log_failure(exc, 503, "router")
        raise no_route_refusal(
            response_model or model, request_id, reasoning=resolved is not None
        ).http_exception() from exc

    except Exception as exc:
        # ``exc._routing`` is still a raw dict from the routing layer;
        # ``record_routing_observation`` accepts both shapes. Computed
        # unconditionally so the failed-probe log branch below can reuse it
        # when ``log_synthetic_probes`` is enabled.
        exc_routing = getattr(exc, "_routing", None)
        # Record failure observation for online learning (RouteWise). A throwing
        # observation update must never abort the error log below: persisting the
        # failed request is the priority (an online-learning router's
        # ``record_observation`` does real work and can raise). If it did, the
        # ``schedule_log`` call further down would be skipped and the failed
        # request would be dropped from ``api_logs``.
        if not is_synthetic_probe:
            try:
                completions_logger.record_routing_observation(
                    active_router,
                    model,
                    exc_routing,
                    request_id=request_id,
                    ttft_ms=None,
                    total_latency_ms=(time.time() - start_time) * 1000,
                    prompt_tokens=0,
                    completion_tokens=0,
                    success=False,
                    # The upstream's own status, or None: not the 500 the
                    # response below defaults a status-less failure to.
                    status_code=http_status_of(exc),
                    # Nothing sent (no outbound slot, no usable key): no
                    # evidence about the endpoint the failure names.
                    uncharged=is_uncharged_failure(exc),
                )
            except Exception:
                logger.exception(
                    "record_routing_observation failed on the failure path; "
                    "continuing to the error log"
                )

        # Best-effort extraction of status code from exception. The 6-attribute
        # fallback chain (status_code → response.status_code → response.status →
        # status → code → 500) lives in ``routing_info._status_code_from_exception``;
        # see that function for the per-library mapping.
        exc_status_code = _status_code_from_exception(exc)

        # Attribution for the error path, used twice: the background DB log below
        # takes it as a value, while RequestLogMiddleware and the in-process alert
        # rules read it from req_ctx, which this also republishes because the
        # ``req_ctx.push`` scope around the adapter call is already unwound here.
        # See ``_publish_error_provider`` for why the "router" sentinel is not
        # published and what breaks when the label is missing.
        provider_for_error = _publish_error_provider(exc_routing)
        if isinstance(exc, UpstreamModelQueued):
            # Not a failure: the failed-request alert leaves it out.
            req_ctx.mark_model_queued()

        _log_failure(exc, exc_status_code, provider_for_error)
        raise HTTPException(
            exc_status_code,
            scrub_error_for_user(exc, request_id, exc_status_code),
        ) from exc
