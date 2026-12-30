"""HTTP-independent request execution and outcome types for Anthropic Messages.

Owns :func:`execute_messages` and the protocol value types shared across the
public HTTP route (``/v1/messages``, ``/anthropic/v1/messages``), the console
Playground, the Batch worker, and Experiment shadow replays:

* :data:`MALFORMED_BODY`
* :class:`MessagesConstraints`
* :class:`MessagesDispatch`
* :class:`MessagesServices`
* :class:`MessagesResponse`, :class:`MessagesError`, :class:`MessagesStream`

No FastAPI ``Request`` or ``Response`` enters this module. Request preparation,
route/pool binding, SSE streaming, and post-dispatch billing/logging live in
their dedicated sibling modules under ``serving.surfaces.messages``.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Protocol

import aiohttp
from fastapi import HTTPException

from routing.prefill_load import (
    conversation_fingerprint,
    estimate_prefill_tokens,
)
from routing.routers import (
    AllCircuitsOpenError,
    TargetUnavailableError,
    UnsupportedInputModalityError,
)
from serving.adapters.anthropic_aliases import resolve_anthropic_alias
from serving.adapters.anthropic_translator import normalize_inline_system
from serving.adapters.dispatch_watch import DispatchRecord
from serving.adapters.key_pool import KeyPool, KeyPoolEmpty, KeyPoolExhausted
from serving.adapters.upstream_limiter import EngineDeclined, UpstreamSaturated
from serving.auto_mode import (
    AutoModelUnavailable,
    anthropic_features,
    apply_to_anthropic_body,
    auto_mode_for,
    hide_served_model,
    session_key,
)
from serving.batch.attempts import note_request_id
from serving.batch.targets import AdapterRequirement
from serving.config.app_config import config_value, on_change
from serving.exceptions import (
    UpstreamModelQueued,
    conceal_served_model,
    model_queued_cause,
    operator_safe_error,
    scrub_error_for_user,
    upstreams_only_refused,
)
from serving.grant_auth import ledger_attribution
from serving.observability import detached_tasks
from serving.observability.rejection_log import RejectionSource, log_rejection_from
from serving.protocols.anthropic.sse_parser import _MessagesSSEParser
from serving.protocols.anthropic.token_count import _shape_error
from serving.protocols.reasoning import (
    InvalidReasoning,
    ReasoningIntent,
    parse_reasoning,
)
from serving.protocols.request_limits import TooManyValues, messages_limit_problem
from serving.routing_runtime.checkout import BoundRequestExecution, checkout_model
from serving.routing_runtime.reasoning import ReasoningRefusal
from serving.servers.model_availability import model_not_found_detail
from serving.servers.routers.routing_refusal import unsupported_modality_refusal
from serving.servers.sse import MAX_FRAME_CHARS
from serving.surfaces.messages.dispatch import (
    _SPILLED,
    MessagesDispatchBinding,
    _SpillCarry,
    _unless_spilled,
    bind_messages_dispatch,
)
from serving.surfaces.messages.preparation import (
    _is_tool_safety_check,
    prefill_inputs,
    prepare_messages_request,
)
from serving.surfaces.messages.routewise_gate import (
    NESTED_TOO_DEEPLY as _NESTED_TOO_DEEPLY,
    RouteWiseGateRefusal,
    copy_messages_body as _copy_of,
)
from serving.surfaces.messages.settlement import (
    _ERROR_TYPE_BY_STATUS,
    MessagesSettlementContext,
    _log_upstream_status_error,
    _map_upstream_status,
    _schedule_log_store_task,
)
from serving.surfaces.messages.streaming import (
    MessagesCloudSpillRunner,
    MessagesStreamRequest,
    build_dispatch_unavailable_error,
    build_messages_stream,
)
from serving.utils import context as req_ctx
from serving.utils.logging import get_logger
from serving.utils.request_ip import derive_affinity_key
from serving.utils.session_identity import session_identity
from serving.utils.synthetic_probe import probe_marker_in

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Mapping

    from routing.route_scope import CanonicalEndpointIds
    from serving.adapters.reasoning_effort import ResolvedReasoning
    from serving.auto_mode import AutoSelection
    from serving.surfaces.context import ExecutionContext
    from serving.utils.session_identity import SessionIdentity

logger = get_logger("serving.servers.routers.anthropic_messages")

_LEGACY_ROUTER_MODULE = "serving.servers.routers.anthropic_messages"
_MISSING: Any = object()

# Streaming keepalive and idle ceilings. During idle gaps the stream emits an
# SSE comment heartbeat every _KEEPALIVE_INTERVAL seconds. Before the first
# forwarded frame the upstream is prefilling (_MAX_FIRST_FRAME_IDLE, default
# 300s); after the first frame it is decoding (_MAX_STREAM_IDLE, default 240s,
# ordered between the adapter's 180s byte-level idle detector and the 300s
# proxy read timeout). Both ceilings refresh whenever app_config changes.
_KEEPALIVE_INTERVAL = 15
_MAX_STREAM_IDLE = 240
_MAX_FIRST_FRAME_IDLE = 300
_CONFIGURED_KEEPALIVE_INTERVAL = 15
_CONFIGURED_MAX_STREAM_IDLE = 240
_CONFIGURED_MAX_FIRST_FRAME_IDLE = 300
_STREAM_SENTINEL: Any = object()


def _load_stream_limits() -> None:
    """Read ``STREAM_MAX_IDLE_S`` and ``STREAM_MAX_FIRST_FRAME_IDLE_S`` and sync legacy globals."""
    global _MAX_STREAM_IDLE, _MAX_FIRST_FRAME_IDLE
    global _CONFIGURED_MAX_STREAM_IDLE, _CONFIGURED_MAX_FIRST_FRAME_IDLE
    try:
        max_stream_idle = int(config_value("STREAM_MAX_IDLE_S", "240") or "")
    except (TypeError, ValueError):
        max_stream_idle = 240
    try:
        max_first_frame_idle = int(config_value("STREAM_MAX_FIRST_FRAME_IDLE_S", "300") or "")
    except (TypeError, ValueError):
        max_first_frame_idle = 300
    effective_first_frame = max(max_first_frame_idle, max_stream_idle)
    _MAX_STREAM_IDLE = _CONFIGURED_MAX_STREAM_IDLE = max_stream_idle
    _MAX_FIRST_FRAME_IDLE = _CONFIGURED_MAX_FIRST_FRAME_IDLE = effective_first_frame
    legacy = sys.modules.get(_LEGACY_ROUTER_MODULE)
    if legacy is not None:
        legacy._MAX_STREAM_IDLE = max_stream_idle  # type: ignore[attr-defined]
        legacy._MAX_FIRST_FRAME_IDLE = effective_first_frame  # type: ignore[attr-defined]


_load_stream_limits()
on_change(_load_stream_limits)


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
    """Build a :class:`MessagesError` value with auto-mode served models concealed."""
    return MessagesError(
        status=status,
        message=conceal_served_model(message),
        error_type=error_type or _ERROR_TYPE_BY_STATUS.get(status, "api_error"),
        headers=headers,
        queued=queued,
        upstream_status=upstream_status,
        upstreams_only_refused=only_refused,
    )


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
    ``anthropic_version`` is not a narrowing but a frozen protocol option: the
    ``anthropic-version`` a Messages batch was created under, validated and
    stored then, sent to a native upstream so the item keeps that version's
    semantics. Built by :meth:`online` or :meth:`for_batch_item`; nothing here
    can relax access, billing, logging, health or admission.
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
    not reach the user's routing state.
    """

    #: The adapter the request is sent to.
    adapter: Any
    #: The endpoint health records the dispatch is claimed on and reported to.
    health: Any
    #: The prefill accounting the dispatch is charged to.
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
        """What the admission process at the adapter's route is told, as request-context values."""
        ...


@dataclass(frozen=True, slots=True, kw_only=True)
class MessagesServices:
    """What :func:`execute_messages` serves a request with."""

    router: Any
    log_store: Any
    op_store: Any
    visibility: Any
    completions_logger: Any
    #: The application's services: auto-mode config, live routing table, and rejection logging.
    app_services: Any
    #: Where an experiment's shadow is sent (:class:`MessagesDispatch`); None otherwise.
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
    #: The upstream's "model queued" answer behind this error, if it is one.
    queued: UpstreamModelQueued | None = field(default=None, repr=False, compare=False)
    #: The provider's own HTTP status behind this error, when a provider answered.
    upstream_status: int | None = field(default=None, repr=False, compare=False)
    #: Every provider asked refused the request, so none can have charged for it.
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
        """Release the claim of a stream that never started; leave a started one alone."""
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
    """Write the rejection row of a request refused with a 4xx or 503, once it is answered."""
    if ctx.shadow is not None:
        return
    detached_tasks.rejection_log(
        log_rejection_from(source=_rejection_source(ctx, services), **fields)
    )


# --- Monkeypatch-compatible runtime hook resolution ------------------------

_DEFAULT_TIME = time
_DEFAULT_NOTE_REQUEST_ID = note_request_id
_DEFAULT_COPY_OF = _copy_of
_DEFAULT_LOG_REJECTION = _log_rejection
_DEFAULT_SHAPE_ERROR = _shape_error
_DEFAULT_PREFILL_INPUTS = prefill_inputs
_DEFAULT_IS_TOOL_SAFETY_CHECK = _is_tool_safety_check
_DEFAULT_MAX_FRAME_CHARS = MAX_FRAME_CHARS
_DEFAULT_DISPATCH_RECORD = DispatchRecord
_DEFAULT_SSE_PARSER = _MessagesSSEParser
_DEFAULT_SCHEDULE_LOG = _schedule_log_store_task


def _resolve_exec_hook(name: str, local_value: Any, baseline_value: Any) -> Any:
    """Return *local_value* if patched here, else any patched legacy router value."""
    if local_value != baseline_value:
        return local_value
    legacy = sys.modules.get(_LEGACY_ROUTER_MODULE)
    if legacy is not None:
        val = getattr(legacy, name, _MISSING)
        if val is not _MISSING and val != baseline_value:
            return val
    return local_value


class _CompatHostView:
    """Stateless proxy exposing monkeypatched execution/router attributes to streaming & settlement."""

    __slots__ = ()

    def __getattr__(self, name: str) -> Any:
        if name == "_KEEPALIVE_INTERVAL":
            return _resolve_exec_hook(name, _KEEPALIVE_INTERVAL, _CONFIGURED_KEEPALIVE_INTERVAL)
        if name == "_MAX_STREAM_IDLE":
            return _resolve_exec_hook(name, _MAX_STREAM_IDLE, _CONFIGURED_MAX_STREAM_IDLE)
        if name == "_MAX_FIRST_FRAME_IDLE":
            return _resolve_exec_hook(name, _MAX_FIRST_FRAME_IDLE, _CONFIGURED_MAX_FIRST_FRAME_IDLE)
        if name == "MAX_FRAME_CHARS":
            return _resolve_exec_hook(name, MAX_FRAME_CHARS, _DEFAULT_MAX_FRAME_CHARS)
        if name == "_MessagesSSEParser":
            return _resolve_exec_hook(name, _MessagesSSEParser, _DEFAULT_SSE_PARSER)
        if name == "DispatchRecord":
            return _resolve_exec_hook(name, DispatchRecord, _DEFAULT_DISPATCH_RECORD)
        if name == "_schedule_log_store_task":
            return _resolve_exec_hook(name, _schedule_log_store_task, _DEFAULT_SCHEDULE_LOG)
        legacy = sys.modules.get(_LEGACY_ROUTER_MODULE)
        if legacy is not None:
            val = getattr(legacy, name, _MISSING)
            if val is not _MISSING:
                return val
        raise AttributeError(name)


_COMPAT_HOST_VIEW = _CompatHostView()


# --- Protocol execution entry points ---------------------------------------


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
    if carry is None:
        legacy_mod = sys.modules.get(_LEGACY_ROUTER_MODULE)
        if legacy_mod is not None:
            patched_fn = getattr(legacy_mod, "execute_messages", None)
            if patched_fn is not None and patched_fn is not execute_messages:
                return await patched_fn(body, ctx, services, constraints)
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
    clock = _resolve_exec_hook("time", time, _DEFAULT_TIME)
    note_req_id = _resolve_exec_hook("note_request_id", note_request_id, _DEFAULT_NOTE_REQUEST_ID)
    copy_fn = _resolve_exec_hook("_copy_of", _copy_of, _DEFAULT_COPY_OF)
    log_rejection_fn = _resolve_exec_hook("_log_rejection", _log_rejection, _DEFAULT_LOG_REJECTION)
    shape_error_fn = _resolve_exec_hook("_shape_error", _shape_error, _DEFAULT_SHAPE_ERROR)

    if carry is not None:
        request_id = carry.request_id
    elif ctx.shadow is not None:
        request_id = ctx.shadow.request_id
    else:
        request_id = f"amsg_{int(clock.time() * 1_000_000)}_{uuid.uuid4().hex[:16]}"
    start = carry.start if carry is not None else clock.time()
    note_req_id(request_id)
    if constraints.anthropic_version:
        req_ctx.update({req_ctx.ANTHROPIC_VERSION: constraints.anthropic_version})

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
    limit_problem = messages_limit_problem(body)
    if limit_problem is not None:
        return _messages_error(
            413 if isinstance(limit_problem, TooManyValues) else 400, limit_problem
        )
    shape_error = shape_error_fn(body)
    if shape_error is not None:
        return _messages_error(400, shape_error)

    try:
        intent = constraints.reasoning_intent or parse_reasoning(body, "messages")
    except InvalidReasoning as exc:
        return _messages_error(400, f"invalid_reasoning: {exc}")

    if intent.is_explicit:
        constraints = replace(constraints, pin_model=True)

    body = normalize_inline_system(body)

    auto_selection: AutoSelection | None = None
    client_request: dict[str, Any] | None = None
    if carried_execution is not None:
        spill_body = (
            copy_fn(carry.rewritten_body)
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
        prefill_fn = _resolve_exec_hook("prefill_inputs", prefill_inputs, _DEFAULT_PREFILL_INPUTS)
        safety_fn = _resolve_exec_hook(
            "_is_tool_safety_check", _is_tool_safety_check, _DEFAULT_IS_TOOL_SAFETY_CHECK
        )
        prompt_messages, prompt_tools = prefill_fn(body)
        features = anthropic_features(
            body,
            prompt_tokens=estimate_prefill_tokens(prompt_messages, tools=prompt_tools),
            side_call=safety_fn(body),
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
            log_rejection_fn(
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
        alias_fn = _resolve_exec_hook(
            "resolve_anthropic_alias", resolve_anthropic_alias, resolve_anthropic_alias
        )
        execution = checkout_model(
            model_id,
            router_exec=router_exec,
            app_services=services.app_services,
            alias_normalizer=alias_fn,
        )

    async with execution:
        if auto_selection is not None:
            client_request = copy_fn(body)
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


def _build_messages_log_metadata(
    *,
    ctx: ExecutionContext,
    user_ctx: Mapping[str, Any],
    ip_info: Any,
    carry: _SpillCarry | None,
    model_id: str,
    canonical: str,
    reroute_info: dict[str, Any] | None,
    auto_selection: AutoSelection | None,
    dispatch_endpoint_id: str,
    nimbus: Any,
    is_synthetic_probe: bool,
    admission_spill: Any,
    offload_reason: Any,
    lowered_effort: dict[str, str] | None,
    declared_session: SessionIdentity | None,
    start: float,
) -> dict[str, Any]:
    """Assemble base ``api_logs`` metadata for an Anthropic Messages turn."""
    metadata: dict[str, Any] = {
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
        "endpoint_id": dispatch_endpoint_id,
    }
    if nimbus is not None and not is_synthetic_probe and ctx.shadow is None:
        metadata["nimbus"] = nimbus.decision_metadata(canonical, local=admission_spill is not None)
    if offload_reason is not None:
        metadata["offload"] = offload_reason
    if lowered_effort is not None:
        metadata["reasoning_effort"] = lowered_effort
    if declared_session is not None:
        metadata["session_id"] = declared_session.session_id
        metadata["session_id_source"] = declared_session.source
    if user_ctx.get("agent_job_id"):
        metadata["agent_job_id"] = user_ctx["agent_job_id"]
    if user_ctx.get("api_key_id") is not None:
        metadata["api_key_id"] = user_ctx["api_key_id"]
    if user_ctx.get("project_id"):
        metadata["project_id"] = user_ctx["project_id"]
    metadata.update(ctx.source_log_metadata())
    metadata.update(ledger_attribution(user_ctx, started_at=start))
    return metadata


async def _execute_unary_messages(
    *,
    execution: BoundRequestExecution,
    dispatch_binding: MessagesDispatchBinding,
    settlement: MessagesSettlementContext,
    spill_runner: MessagesCloudSpillRunner | None,
    ctx: ExecutionContext,
    auto_selection: AutoSelection | None,
    asked_model: str,
    resolved: ResolvedReasoning | None,
    forwarded_headers: dict[str, str],
    request_id: str,
) -> MessagesOutcome:
    """Execute a non-streaming Messages request, map upstream failures, and settle billing."""
    dispatch_target = dispatch_binding.dispatch_target
    dispatch_body = dispatch_binding.dispatch_body
    dispatch_endpoint_id = dispatch_binding.dispatch_endpoint_id
    dispatch_claim = dispatch_binding.dispatch_claim
    owns_endpoint_lifecycle = dispatch_binding.owns_endpoint_lifecycle
    prefill_load = dispatch_binding.prefill_load
    health_registry = dispatch_binding.health_registry
    admission_spill = dispatch_binding.admission_spill
    admission_terms = dispatch_binding.admission_terms

    prefill_lease = dispatch_binding.begin_prefill()
    request_usage: dict[str, Any] = {}
    dispatch_record_cls = _resolve_exec_hook(
        "DispatchRecord", DispatchRecord, _DEFAULT_DISPATCH_RECORD
    )
    dispatch = dispatch_record_cls()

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
    """Orchestrate request preparation, route binding, and unary or streaming execution."""
    user_ctx = ctx.user_ctx
    copy_fn = _resolve_exec_hook("_copy_of", _copy_of, _DEFAULT_COPY_OF)
    log_rejection_fn = _resolve_exec_hook("_log_rejection", _log_rejection, _DEFAULT_LOG_REJECTION)
    prefill_fn = _resolve_exec_hook("prefill_inputs", prefill_inputs, _DEFAULT_PREFILL_INPUTS)
    max_frame_chars = _resolve_exec_hook(
        "MAX_FRAME_CHARS", MAX_FRAME_CHARS, _DEFAULT_MAX_FRAME_CHARS
    )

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
        log_rejection_fn=log_rejection_fn,
        copy_body=copy_fn,
        host_module=None,
    )
    if not isinstance(prepared_outcome, tuple):
        return prepared_outcome
    prepared, route, adapter = prepared_outcome

    dispatch_outcome = bind_messages_dispatch(
        execution,
        prepared=prepared,
        body=body,
        route=route,
        adapter=adapter,
        model_id=model_id,
        user_ctx=user_ctx,
        services=services,
        constraints=constraints,
        carry=carry,
        auto_selection=auto_selection,
        affinity_key=affinity_key,
        prefill_inputs_fn=prefill_fn,
        copy_body=copy_fn,
        max_frame_chars=max_frame_chars,
    )
    if isinstance(dispatch_outcome, RouteWiseGateRefusal):
        if dispatch_outcome.rejection_error_code is not None and carry is None:
            log_rejection_fn(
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
    canonical = prepared.canonical
    metadata = _build_messages_log_metadata(
        ctx=ctx,
        user_ctx=user_ctx,
        ip_info=ip_info,
        carry=carry,
        model_id=model_id,
        canonical=canonical,
        reroute_info=prepared.reroute_info,
        auto_selection=auto_selection,
        dispatch_endpoint_id=dispatch_binding.dispatch_endpoint_id,
        nimbus=dispatch_binding.nimbus,
        is_synthetic_probe=prepared.is_synthetic_probe,
        admission_spill=dispatch_binding.admission_spill,
        offload_reason=dispatch_binding.offload_reason,
        lowered_effort=dispatch_binding.lowered_effort,
        declared_session=prepared.declared_session,
        start=start,
    )

    settlement = MessagesSettlementContext(
        request_id=request_id,
        canonical=canonical,
        served_model_id=prepared.served_model_id,
        start=start,
        metadata=metadata,
        params_for_log=prepared.params_for_log,
        messages_for_log=prepared.messages_for_log,
        request_payload_for_log=prepared.request_payload_for_log,
        adapter=dispatch_binding.adapter,
        effective_router_exec=execution.effective_router_exec,
        router_dispatched=dispatch_binding.dispatcher is not None,
        observation_router=dispatch_binding.observation_router,
        is_synthetic_probe=prepared.is_synthetic_probe,
        is_shadow=ctx.shadow is not None,
        log_store=services.log_store,
        op_store=services.op_store,
        user_id=user_ctx.get("user_id"),
        completions_logger=services.completions_logger,
        host_module=_COMPAT_HOST_VIEW,
    )
    spill_runner = (
        MessagesCloudSpillRunner(
            canonical=canonical,
            model_id=model_id,
            served_model_id=prepared.served_model_id,
            request_id=request_id,
            start=start,
            nimbus=dispatch_binding.nimbus,
            locked_body=dispatch_binding.locked_body,
            request_payload_for_log=prepared.request_payload_for_log,
            messages_for_log=prepared.messages_for_log,
            params_for_log=prepared.params_for_log,
            metadata=metadata,
            auto_selection=auto_selection,
            reroute_info=prepared.reroute_info,
            carry=carry,
            ctx=ctx,
            services=services,
            constraints=constraints,
            intent=intent,
            execute_fn=execute_messages,
            settlement=settlement,
            copy_body=copy_fn,
        )
        if dispatch_binding.admission_spill is not None
        else None
    )

    if bool(body.get("stream")):
        stream_req = MessagesStreamRequest.from_binding(
            dispatch_binding,
            request_id=request_id,
            start=start,
            canonical=canonical,
            asked_model=prepared.asked_model,
            forwarded_headers=prepared.forwarded_headers,
            auto_selection=auto_selection,
            all_served_names=prepared.all_served_names,
            resolved=prepared.resolved_reasoning,
            carry=carry,
            timeout_probe=ctx.timeout_probe,
            settlement=settlement,
            error_factory=_messages_error,
            serve_on_cloud_fn=spill_runner,
            host_module=_COMPAT_HOST_VIEW,
        )
        return build_messages_stream(
            stream_req,
            execution=execution,
            stream_cls=MessagesStream,
        )

    return await _execute_unary_messages(
        execution=execution,
        dispatch_binding=dispatch_binding,
        settlement=settlement,
        spill_runner=spill_runner,
        ctx=ctx,
        auto_selection=auto_selection,
        asked_model=prepared.asked_model,
        resolved=prepared.resolved_reasoning,
        forwarded_headers=prepared.forwarded_headers,
        request_id=request_id,
    )
