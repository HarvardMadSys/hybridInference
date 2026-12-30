"""Closure-free SSE streaming state machine and ledger for Anthropic Messages."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import weakref
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import aiohttp

from routing.routers import (
    AllCircuitsOpenError,
    TargetUnavailableError,
    UnsupportedInputModalityError,
    drop_tracebacks,
)
from serving.adapters.anthropic import UnconfirmedStreamStart
from serving.adapters.anthropic_translator import ATTEMPT_START_SINK_KEY, ROUTING_SINK_KEY
from serving.adapters.claude_format import stream_error
from serving.adapters.dispatch_watch import NO_FLOOR, DispatchRecord
from serving.adapters.key_pool import KeyPoolEmpty, KeyPoolExhausted
from serving.adapters.openai_compat import _INCOMPLETE_STREAM_ERROR, UpstreamStreamError
from serving.adapters.upstream_limiter import EngineDeclined, UpstreamSaturated
from serving.auto_mode import AnthropicStreamModelRenamer
from serving.exceptions import operator_safe_error, scrub_error_for_user
from serving.http import UpstreamPayloadTooLarge
from serving.protocols.anthropic.accumulator import (
    _accumulated_output_text,
    _apply_sse_payload,
    _finalize_response_acc,
    _hidden_reasoning_floor,
    _is_content_delta,
    _is_message_end,
    _resolve_stream_usage,
    _with_reported_usage,
)
from serving.protocols.anthropic.sse_parser import _MessagesSSEParser
from serving.servers.routers.routing_refusal import no_route_refusal, unsupported_modality_refusal
from serving.servers.sse import MAX_FRAME_CHARS, WholeEvents
from serving.servers.streaming_response import await_cancelled_reader
from serving.stream import ReusableTimeout, StreamQueue, pump_stream
from serving.surfaces.messages.settlement import (
    _ERROR_TYPE_BY_STATUS,
    MessagesSettlementContext,
    _error_frame,
    _log_upstream_status_error,
    _map_upstream_status,
    _record_messages_routewise_observation,
    _resolve_messages_log_routing,
    _schedule_log_store_task,
)
from serving.utils import context as req_ctx
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    from serving.adapters.reasoning_effort import ResolvedReasoning
    from serving.auto_mode import AutoSelection
    from serving.routing_runtime.checkout import BoundRequestExecution

logger = get_logger("serving.servers.routers.anthropic_messages")

_STREAM_SENTINEL: Any = object()

SSE_RESPONSE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}

__all__ = [
    "SSE_RESPONSE_HEADERS",
    "MessagesCloudSpillRunner",
    "MessagesStreamLedger",
    "MessagesStreamRequest",
    "MessagesStreamRuntimeHooks",
    "account_messages_sse_events",
    "build_dispatch_unavailable_error",
    "build_messages_stream",
    "drain_completed_before_error",
    "run_messages_stream_gen",
    "settle_messages_stream_finally",
]


def build_dispatch_unavailable_error(
    asked_model: str,
    request_id: str,
    *,
    resolved: Any,
    error_factory: Callable[..., Any],
) -> Any:
    """Build the 503 ``overloaded_error`` value for circuit or capacity exhaustion."""
    refusal = no_route_refusal(asked_model, request_id, reasoning=resolved is not None)
    message = f"{refusal.code}: {refusal.message}" if refusal.code else refusal.message
    return error_factory(
        refusal.status,
        message,
        error_type="overloaded_error",
        headers=refusal.headers,
    )


@dataclass(slots=True, frozen=True)
class MessagesCloudSpillRunner:
    """Closure-free callable executing Nimbus cloud spillover on local admission decline."""

    canonical: str
    model_id: str
    served_model_id: str | None
    request_id: str
    start: float
    nimbus: Any
    locked_body: dict[str, Any] | None
    request_payload_for_log: dict[str, Any] | None
    messages_for_log: Any
    params_for_log: dict[str, Any]
    metadata: dict[str, Any]
    auto_selection: AutoSelection | None
    reroute_info: dict[str, Any] | None
    carry: Any | None
    ctx: Any
    services: Any
    constraints: Any
    intent: Any
    execute_fn: Callable[..., Awaitable[Any]]
    settlement: MessagesSettlementContext
    copy_body: Callable[[dict[str, Any]], dict[str, Any] | None]

    async def __call__(self, spill: Any, fork_source: Any) -> Any:
        """Execute the declined request's cloud second pass."""
        from serving.surfaces.messages.dispatch import serve_messages_spill_on_cloud

        return await serve_messages_spill_on_cloud(
            spill,
            fork_source=fork_source,
            canonical=self.canonical,
            model_id=self.model_id,
            served_model_id=self.served_model_id,
            request_id=self.request_id,
            start=self.start,
            nimbus=self.nimbus,
            locked_body=self.locked_body,
            request_payload_for_log=self.request_payload_for_log,
            messages_for_log=self.messages_for_log,
            params_for_log=self.params_for_log,
            metadata=self.metadata,
            auto_selection=self.auto_selection,
            reroute_info=self.reroute_info,
            carry=self.carry,
            ctx=self.ctx,
            services=self.services,
            constraints=self.constraints,
            intent=self.intent,
            execute_fn=self.execute_fn,
            schedule_log_fn=self.settlement.resolve_schedule_log_fn(),
            copy_body=self.copy_body,
        )


@dataclass(slots=True)
class _StreamSendGateState:
    """Single-boolean flag flipped once a stream emits frames or records health success."""

    committed: bool = False


@dataclass(slots=True)
class MessagesStreamLedger:
    """Mutable per-request streaming accounting and error state.

    Allocated once per streaming request with ``slots=True`` so per-frame SSE
    accounting incurs zero closure or dictionary allocation overhead.
    """

    whole_events: WholeEvents = field(default_factory=WholeEvents)
    response_acc: dict[str, Any] | None = None
    usage_reported: bool = False
    sent_frames: bool = False
    message_ended: bool = False
    health_success_recorded: bool = False
    stream_failed: bool = False
    stream_status_code: int = 200
    stream_error_message: str | None = None
    stream_error_operator: str | None = None
    stream_exception: BaseException | None = None
    prefill_lease: Any = None
    send_gate_state: _StreamSendGateState = field(default_factory=_StreamSendGateState)


@dataclass(slots=True, frozen=True)
class MessagesStreamRuntimeHooks:
    """Runtime-tunable timeouts and factories resolved at stream start."""

    keepalive_interval: float = 15
    max_stream_idle: float = 240
    max_first_frame_idle: float = 300
    max_frame_chars: int = MAX_FRAME_CHARS
    sse_parser_factory: Callable[[], Any] = _MessagesSSEParser
    dispatch_record_factory: Callable[[], DispatchRecord] = DispatchRecord
    schedule_log_fn: Callable[..., None] = _schedule_log_store_task

    @classmethod
    def from_module(cls, host_module: Any | None) -> MessagesStreamRuntimeHooks:
        """Read current timeouts and patched factories from *host_module* globals."""
        if host_module is None:
            return cls()
        return cls(
            keepalive_interval=getattr(host_module, "_KEEPALIVE_INTERVAL", 15),
            max_stream_idle=getattr(host_module, "_MAX_STREAM_IDLE", 240),
            max_first_frame_idle=getattr(host_module, "_MAX_FIRST_FRAME_IDLE", 300),
            max_frame_chars=getattr(host_module, "MAX_FRAME_CHARS", MAX_FRAME_CHARS),
            sse_parser_factory=getattr(host_module, "_MessagesSSEParser", _MessagesSSEParser),
            dispatch_record_factory=getattr(host_module, "DispatchRecord", DispatchRecord),
            schedule_log_fn=getattr(
                host_module, "_schedule_log_store_task", _schedule_log_store_task
            ),
        )


@dataclass(slots=True, frozen=True)
class MessagesStreamRequest:
    """Immutable per-request inputs required by the streaming state machine."""

    request_id: str
    start: float
    canonical: str
    asked_model: str
    dispatch_body: dict[str, Any]
    dispatch_target: Any
    dispatch_endpoint_id: str
    dispatch_claim: Any
    adapter: Any
    dispatcher: Any | None
    owns_endpoint_lifecycle: bool
    health_registry: Any
    prefill_load: Any
    prefill_messages: list[dict[str, Any]]
    prefill_tools: Any
    prefill_tokens: int
    begin_prefill_fn: Callable[[], Any]
    record_failure_fn: Callable[..., None]
    forwarded_headers: dict[str, str]
    auto_selection: AutoSelection | None
    all_served_names: frozenset[str]
    resolved: ResolvedReasoning | None
    carry: Any | None
    admission_spill: Any | None
    admission_terms: dict[str, Any]
    security_gate: Any | None
    gate_model_id: str
    caller_role_for_gate: str
    model_role_exempt: bool
    is_shadow_dispatch: bool
    timeout_probe: Callable[[], bool] | None
    settlement: MessagesSettlementContext
    error_factory: Callable[..., Any]
    serve_on_cloud_fn: Callable[[Any, Any], Awaitable[Any]] | None = None
    host_module: Any | None = None
    hooks: MessagesStreamRuntimeHooks | None = None

    def resolve_hooks(self) -> MessagesStreamRuntimeHooks:
        """Resolve runtime hooks, reading *host_module* globals when unpinned."""
        if self.hooks is not None:
            return self.hooks
        return MessagesStreamRuntimeHooks.from_module(self.host_module)

    def build_unavailable_error(self) -> Any:
        """Build the 503 ``overloaded_error`` value for circuit/capacity exhaustion."""
        return build_dispatch_unavailable_error(
            self.asked_model,
            self.request_id,
            resolved=self.resolved,
            error_factory=self.error_factory,
        )

    @classmethod
    def from_binding(
        cls,
        binding: Any,
        *,
        request_id: str,
        start: float,
        canonical: str,
        asked_model: str,
        forwarded_headers: dict[str, str],
        auto_selection: AutoSelection | None,
        all_served_names: frozenset[str],
        resolved: ResolvedReasoning | None,
        carry: Any | None,
        timeout_probe: Callable[[], bool] | None,
        settlement: MessagesSettlementContext,
        error_factory: Callable[..., Any],
        serve_on_cloud_fn: Callable[[Any, Any], Awaitable[Any]] | None = None,
        host_module: Any | None = None,
    ) -> MessagesStreamRequest:
        """Construct a :class:`MessagesStreamRequest` from a :class:`MessagesDispatchBinding`."""
        return cls(
            request_id=request_id,
            start=start,
            canonical=canonical,
            asked_model=asked_model,
            dispatch_body=binding.dispatch_body,
            dispatch_target=binding.dispatch_target,
            dispatch_endpoint_id=binding.dispatch_endpoint_id,
            dispatch_claim=binding.dispatch_claim,
            adapter=binding.adapter,
            dispatcher=binding.dispatcher,
            owns_endpoint_lifecycle=binding.owns_endpoint_lifecycle,
            health_registry=binding.health_registry,
            prefill_load=binding.prefill_load,
            prefill_messages=binding.prefill_messages,
            prefill_tools=binding.prefill_tools,
            prefill_tokens=binding.prefill_tokens,
            begin_prefill_fn=binding.begin_prefill,
            record_failure_fn=binding.record_dispatch_failure,
            forwarded_headers=forwarded_headers,
            auto_selection=auto_selection,
            all_served_names=all_served_names,
            resolved=resolved,
            carry=carry,
            admission_spill=binding.admission_spill,
            admission_terms=binding.admission_terms,
            security_gate=binding.security_gate,
            gate_model_id=binding.gate_model_id,
            caller_role_for_gate=binding.caller_role_for_gate,
            model_role_exempt=binding.model_role_exempt,
            is_shadow_dispatch=binding.is_shadow_dispatch,
            timeout_probe=timeout_probe,
            settlement=settlement,
            error_factory=error_factory,
            serve_on_cloud_fn=serve_on_cloud_fn,
            host_module=host_module,
        )


@dataclass(slots=True)
class _MessagesStreamHandle:
    """Cycle-free lifecycle bridge between :class:`MessagesStream` and the outer stream generator."""

    req: MessagesStreamRequest | None
    owns_endpoint_lifecycle: bool
    health_registry: Any
    dispatch_claim: Any
    gen_started: bool = False
    messages_stream_ref: weakref.ReferenceType[Any] | None = None

    @property
    def messages_stream(self) -> Any | None:
        """Dereference the weak reference to the owning :class:`MessagesStream`."""
        return self.messages_stream_ref() if self.messages_stream_ref is not None else None

    def is_started(self) -> bool:
        """Return whether the outer stream generator has started iterating."""
        return self.gen_started

    def clear(self) -> None:
        """Drop per-request references immediately upon stream completion or teardown."""
        self.req = None
        self.health_registry = None
        self.dispatch_claim = None
        self.messages_stream_ref = None

    def release_unstarted(self) -> None:
        """Release the health dispatch claim when the stream is closed before starting."""
        try:
            if self.owns_endpoint_lifecycle and self.health_registry is not None:
                self.health_registry.end_dispatch(self.dispatch_claim)
        finally:
            self.clear()


@dataclass(slots=True, frozen=True)
class _StreamSendValidator:
    """Prompt-free ``UPSTREAM_SEND_VALIDATOR`` callback for streaming attempts."""

    state: _StreamSendGateState
    security_gate: Any
    gate_model_id: str
    dispatch_endpoint_id: str
    prefill_tokens: int
    caller_role_for_gate: str
    model_role_exempt: bool

    def __call__(self, adapter: Any, selected_api_key: Any = None) -> None:
        """Enforce security-gate attempt check before any frame or success is recorded."""
        if self.state.committed:
            return
        assert self.security_gate is not None
        self.security_gate.check_attempt(
            model_id=self.gate_model_id,
            endpoint_id=self.dispatch_endpoint_id,
            adapter=adapter,
            params={"_estimated_input_tokens": self.prefill_tokens},
            caller_role=self.caller_role_for_gate,
            model_role_exempt=self.model_role_exempt,
            selected_api_key=selected_api_key,
        )


def account_messages_sse_events(
    events: list[tuple[str, str]],
    ledger: MessagesStreamLedger,
    req: MessagesStreamRequest,
) -> bool:
    """Apply parsed SSE *events* to *ledger* and report health/prefill milestones.

    Returns whether at least one event was extracted and every event was
    well-formed JSON.
    """
    well_formed = bool(events)
    for event_type, data in events:
        try:
            payload = json.loads(data)
        except (json.JSONDecodeError, ValueError, RecursionError):
            well_formed = False
            ledger.message_ended = ledger.message_ended or "[DONE]" in data.split("\n")
            continue
        ledger.message_ended = ledger.message_ended or _is_message_end(event_type, payload)
        ledger.response_acc = _apply_sse_payload(ledger.response_acc, event_type, payload)
        if (
            event_type == "message_delta"
            and isinstance(payload, dict)
            and isinstance(payload.get("usage"), dict)
            and "output_tokens" in payload["usage"]
        ):
            ledger.usage_reported = True
        if not ledger.health_success_recorded and _is_content_delta(event_type, payload):
            ledger.health_success_recorded = True
            ledger.send_gate_state.committed = True
            if req.owns_endpoint_lifecycle:
                req.health_registry.record_success(
                    req.dispatch_endpoint_id, caller_id=req_ctx.caller()
                )
                req.prefill_load.release(ledger.prefill_lease, prefill_confirmed=True)
        if (
            not ledger.stream_failed
            and isinstance(payload, dict)
            and "error" in (event_type, payload.get("type"))
        ):
            ledger.stream_failed = True
            ledger.stream_exception = exc = stream_error(payload.get("error"))
            ledger.stream_status_code, _ = _map_upstream_status(exc.status)
            ledger.stream_error_message = scrub_error_for_user(
                exc if ledger.stream_status_code == exc.status else None,
                req.request_id,
                ledger.stream_status_code,
            )
            ledger.stream_error_operator = operator_safe_error(exc)
            logger.warning(
                f"[{req.request_id}] Upstream reported an error inside the "
                f"stream, status {exc.status}"
            )
            req.record_failure_fn(
                req.dispatch_endpoint_id,
                reason="messages_stream_error_event",
                detail=ledger.stream_error_operator,
                exc=exc,
            )
    return well_formed


def drain_completed_before_error(
    ledger: MessagesStreamLedger,
    sse_parser: Any,
    renamer: AnthropicStreamModelRenamer | None,
    req: MessagesStreamRequest,
) -> bytes:
    """Account and release any completed event held only for a trailing CR."""
    account_messages_sse_events(sse_parser.resolve_trailing_cr(), ledger, req)
    ready = ledger.whole_events.flush_complete()
    if ready and renamer is not None:
        ready = renamer.feed(ready)
    if ready:
        ledger.sent_frames = True
        ledger.send_gate_state.committed = True
    return ready


def settle_messages_stream_finally(
    *,
    req: MessagesStreamRequest,
    ledger: MessagesStreamLedger,
    request_usage: dict[str, Any],
    upstream_dispatch: DispatchRecord,
    stream_cancelled: bool,
    ttft_ms: int | None,
    schedule_log_fn: Callable[..., None],
) -> None:
    """Settle usage recovery, log row scheduling, billing, and RouteWise observation on teardown."""
    settlement = req.settlement
    latency_ms = int((time.time() - req.start) * 1000)
    final_acc = _finalize_response_acc(ledger.response_acc)
    raw_routing = request_usage.get(ROUTING_SINK_KEY)
    (
        served_provider,
        served_pricing,
        routed_metadata,
        upstream_cost_usd,
        routing_info,
    ) = _resolve_messages_log_routing(
        base_metadata=settlement.metadata,
        raw_routing=raw_routing,
        fallback_adapter=settlement.adapter,
        router_exec=settlement.effective_router_exec,
        canonical=settlement.canonical,
        request_id=settlement.request_id,
        router_dispatched=settlement.router_dispatched,
    )
    output_floor = NO_FLOOR
    reported_usage = reported_prompt = None
    if stream_cancelled and not ledger.stream_failed and upstream_dispatch.sent:
        reported_usage = upstream_dispatch.reported_usage
        if reported_usage and "completion_tokens" not in reported_usage:
            reported_usage, reported_prompt = None, reported_usage
    if (
        stream_cancelled
        and upstream_dispatch.sent
        and not (ledger.stream_failed or ledger.usage_reported or reported_usage)
    ):
        try:
            output_floor = _hidden_reasoning_floor(final_acc, upstream_dispatch)
        except Exception:
            logger.warning(
                f"[{req.request_id}] hidden-reasoning floor failed, billed without it",
                exc_info=True,
            )
    try:
        if ledger.stream_failed:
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
                settlement.request_payload_for_log,
                output_floor=output_floor.tokens,
                withheld_text=withheld_text,
                reported_prompt=reported_prompt,
            )
            usage_estimated = usage_estimated or relayed_estimate_billed
    except Exception:
        logger.debug(f"[{req.request_id}] stream usage resolution failed", exc_info=True)
        resolved_usage, usage_estimated = request_usage, False

    is_empty_completion = (
        not ledger.stream_failed and not _accumulated_output_text(final_acc).strip()
    )
    if settlement.log_store:
        log_metadata = (
            {**routed_metadata, "usage_estimated": True} if usage_estimated else routed_metadata
        )
        if (
            usage_estimated
            and output_floor.tokens
            and resolved_usage.get("output_tokens") == output_floor.tokens
        ):
            log_metadata = {
                **log_metadata,
                "usage_output_floor": output_floor.tokens,
                "usage_output_floor_bound": output_floor.bound,
            }
        if is_empty_completion:
            log_metadata = {**log_metadata, "empty_completion": True}
        schedule_log_fn(
            request_id=settlement.request_id,
            model_id=settlement.canonical,
            served_model_id=settlement.served_model_id,
            provider=served_provider,
            usage=resolved_usage,
            latency_ms=latency_ms,
            status_code=ledger.stream_status_code,
            pricing=served_pricing,
            metadata=log_metadata,
            params=settlement.params_for_log,
            prompt=settlement.messages_for_log,
            response=final_acc,
            request_payload=settlement.request_payload_for_log,
            ttft_ms=ttft_ms,
            upstream_cost_usd=None if ledger.stream_failed else upstream_cost_usd,
            error=ledger.stream_error_message if ledger.stream_failed else None,
            operator_error=ledger.stream_error_operator if ledger.stream_failed else None,
            op_store=settlement.op_store,
            user_id=settlement.user_id,
            completions_logger=settlement.completions_logger,
            charge=not ledger.stream_failed,
        )
    if (
        settlement.observation_router is not None
        and not stream_cancelled
        and not settlement.is_synthetic_probe
        and not settlement.is_shadow
        and not isinstance(
            ledger.stream_exception,
            (
                AllCircuitsOpenError,
                TargetUnavailableError,
                UnsupportedInputModalityError,
            ),
        )
    ):
        _record_messages_routewise_observation(
            completions_logger=settlement.completions_logger,
            routewise_router=settlement.observation_router,
            canonical=settlement.canonical,
            routing=routing_info if routing_info is not None else raw_routing,
            request_id=settlement.request_id,
            ttft_ms=ttft_ms,
            total_latency_ms=(time.time() - req.start) * 1000,
            usage_source=None if ledger.stream_failed else resolved_usage,
            success=not ledger.stream_failed and not is_empty_completion,
            exc=ledger.stream_exception if ledger.stream_failed else None,
        )


async def run_messages_stream_gen(
    req: MessagesStreamRequest,
    handle: _MessagesStreamHandle,
) -> AsyncGenerator[bytes, None]:
    """Closure-free streaming state machine for Anthropic ``/v1/messages``."""
    hooks = req.resolve_hooks()
    keepalive_interval = hooks.keepalive_interval
    max_stream_idle = hooks.max_stream_idle
    max_first_frame_idle = hooks.max_first_frame_idle

    if req.auto_selection is not None:
        req_ctx.update(
            {req_ctx.CONCEALED_MODEL: (req.auto_selection.requested, req.all_served_names)}
        )

    renamer = (
        AnthropicStreamModelRenamer(
            req.auto_selection.requested,
            served_names=req.all_served_names,
        )
        if req.auto_selection is not None
        else None
    )
    initial_whole_events = (
        WholeEvents(opening_limit=hooks.max_frame_chars)
        if (
            req.owns_endpoint_lifecycle
            and getattr(req.adapter, "native_format", None) == "anthropic"
        )
        or renamer is not None
        else WholeEvents()
    )
    ledger = MessagesStreamLedger(
        whole_events=initial_whole_events,
        prefill_lease=req.begin_prefill_fn(),
    )
    request_usage: dict[str, Any] = {
        "input_tokens": 0,
        "output_tokens": 0,
    }
    upstream_dispatch = hooks.dispatch_record_factory()
    spilled = False
    stream_cancelled = False
    ttft_ms: int | None = None
    ttft_buffer = b""
    sse_parser = hooks.sse_parser_factory()
    last_sent = time.monotonic()

    try:
        if (
            req.owns_endpoint_lifecycle
            and req.security_gate is not None
            and not req.is_shadow_dispatch
        ):
            req.security_gate.check_attempt(
                model_id=req.gate_model_id,
                endpoint_id=req.dispatch_endpoint_id,
                adapter=req.adapter,
                messages=req.prefill_messages,
                params={
                    "tools": req.prefill_tools,
                    "_estimated_input_tokens": req.prefill_tokens,
                },
                caller_role=req.caller_role_for_gate,
                model_role_exempt=req.model_role_exempt,
            )
        upstream = req.dispatch_target.stream_messages(
            req.dispatch_body,
            request_id=req.request_id,
            usage_sink=request_usage,
            extra_headers=req.forwarded_headers,
        )
        if req.dispatcher is None and handle.messages_stream is not None:
            upstream = handle.messages_stream.wrap_upstream(upstream)

        chunk_queue = StreamQueue()
        stream_ctx_entries: dict[str, Any] = {
            req_ctx.UPSTREAM_DISPATCH_RECORD: upstream_dispatch,
            **req.admission_terms,
        }
        if req.auto_selection is not None:
            stream_ctx_entries[req_ctx.CONCEALED_MODEL] = (
                req.auto_selection.requested,
                req.all_served_names,
            )
        if (
            req.owns_endpoint_lifecycle
            and req.security_gate is not None
            and not req.is_shadow_dispatch
        ):
            stream_ctx_entries[req_ctx.UPSTREAM_SEND_VALIDATOR] = _StreamSendValidator(
                state=ledger.send_gate_state,
                security_gate=req.security_gate,
                gate_model_id=req.gate_model_id,
                dispatch_endpoint_id=req.dispatch_endpoint_id,
                prefill_tokens=req.prefill_tokens,
                caller_role_for_gate=req.caller_role_for_gate,
                model_role_exempt=req.model_role_exempt,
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
                        with keepalive_timer.arm(keepalive_interval):
                            item = await chunk_queue.get()
                    except TimeoutError:
                        idle_seconds += keepalive_interval
                        idle_ceiling = (
                            max_stream_idle if saw_upstream_frame else max_first_frame_idle
                        )
                        if idle_seconds >= idle_ceiling:
                            pending_ready = drain_completed_before_error(
                                ledger, sse_parser, renamer, req
                            )
                            if ledger.stream_failed:
                                if pending_ready:
                                    yield pending_ready + b"\n\n"
                                break
                            ledger.stream_failed = True
                            ledger.stream_status_code = 504
                            ledger.stream_error_message = (
                                f"Upstream sent no data for {idle_ceiling}s"
                            )
                            ledger.stream_error_operator = ledger.stream_error_message
                            logger.warning(
                                f"[{req.request_id}] Stream idle timeout after "
                                f"{idle_ceiling}s "
                                f"({'mid-stream' if saw_upstream_frame else 'before first frame'})"
                                "; aborting"
                            )
                            req.record_failure_fn(
                                req.dispatch_endpoint_id,
                                reason="messages_stream_idle",
                                detail=ledger.stream_error_operator,
                            )
                            if pending_ready:
                                yield pending_ready
                            yield _error_frame("api_error", ledger.stream_error_message)
                            break
                        yield b": keepalive\n\n"
                        last_sent = time.monotonic()
                        continue
                idle_seconds = 0.0
                if (
                    not saw_upstream_frame
                    and isinstance(item, UnconfirmedStreamStart)
                    and renamer is None
                ):
                    ledger.whole_events = WholeEvents()
                saw_upstream_frame = True
                if item is _STREAM_SENTINEL:
                    complete = account_messages_sse_events(sse_parser.flush(), ledger, req)
                    ended = ledger.message_ended or ledger.stream_failed or reader_task.cancelled()
                    if complete or ended:
                        residue = ledger.whole_events.flush() + (b"\n\n" if complete else b"")
                        if renamer is not None:
                            residue = renamer.feed(residue)
                        if residue:
                            yield residue
                    if not ended:
                        raise aiohttp.ClientError(_INCOMPLETE_STREAM_ERROR)
                    break
                if isinstance(item, Exception):
                    if (
                        req.admission_spill is not None
                        and isinstance(item, EngineDeclined)
                        and not ledger.sent_frames
                    ):
                        req.admission_spill.offload = item.decision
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
                            attempt_start = request_usage.get(ATTEMPT_START_SINK_KEY, req.start)
                            ttft_ms = int(max(0.0, time.time() - attempt_start) * 1000)
                            ttft_buffer = b""
                    elif len(ttft_buffer) > 16384:
                        ttft_buffer = b""
                account_messages_sse_events(sse_parser.feed(chunk), ledger, req)
                chunk = ledger.whole_events.feed(chunk)
                if renamer is not None:
                    if ledger.whole_events.in_passthrough:
                        raise UpstreamPayloadTooLarge("Upstream SSE frame exceeded maximum size")
                    chunk = renamer.feed(chunk)
                if chunk:
                    ledger.sent_frames = True
                    ledger.send_gate_state.committed = True
                    yield chunk
                    last_sent = time.monotonic()
                elif time.monotonic() - last_sent >= keepalive_interval:
                    yield b": keepalive\n\n"
                    last_sent = time.monotonic()
                if ledger.stream_failed:
                    break
        finally:
            keepalive_timer.close()
            reader_task.cancel()
            await await_cancelled_reader(
                reader_task,
                handle.messages_stream if handle.messages_stream is not None else upstream,
            )
    except (aiohttp.ClientResponseError, UpstreamStreamError) as exc:
        pending_ready = drain_completed_before_error(ledger, sse_parser, renamer, req)
        if ledger.stream_failed:
            if pending_ready:
                yield pending_ready + b"\n\n"
        else:
            ledger.stream_failed = True
            ledger.stream_exception = exc
            client_status, err_type = _map_upstream_status(exc.status)
            ledger.stream_status_code = client_status
            scrub_exc = exc if client_status == exc.status else None
            ledger.stream_error_message = scrub_error_for_user(
                scrub_exc, req.request_id, client_status
            )
            ledger.stream_error_operator = operator_safe_error(exc)
            _log_upstream_status_error(req.request_id, "Streaming dispatch", exc)
            req.record_failure_fn(
                req.dispatch_endpoint_id,
                reason="messages_stream_exception",
                detail=ledger.stream_error_operator,
                exc=exc,
            )
            if pending_ready:
                yield pending_ready
            yield _error_frame(err_type, ledger.stream_error_message)
    except KeyPoolExhausted as exc:
        no_key = isinstance(exc, KeyPoolEmpty)
        ledger.stream_failed = True
        ledger.stream_exception = exc
        ledger.stream_status_code = 503 if no_key else 429
        ledger.stream_error_message = scrub_error_for_user(
            None, req.request_id, ledger.stream_status_code
        )
        ledger.stream_error_operator = operator_safe_error(exc)
        logger.warning(
            f"[{req.request_id}] Streaming dispatch failed: "
            + ("no API key configured" if no_key else "key pool exhausted")
        )
        req.record_failure_fn(
            req.dispatch_endpoint_id,
            reason="messages_stream_exception",
            detail=ledger.stream_error_operator,
            exc=exc,
        )
        yield _error_frame(
            _ERROR_TYPE_BY_STATUS[ledger.stream_status_code], ledger.stream_error_message
        )
    except UpstreamSaturated as exc:
        pending_ready = drain_completed_before_error(ledger, sse_parser, renamer, req)
        if ledger.stream_failed:
            if pending_ready:
                yield pending_ready + b"\n\n"
        else:
            declined = isinstance(exc, EngineDeclined)
            ledger.stream_failed = True
            ledger.stream_exception = exc
            ledger.stream_status_code = 503 if declined else 429
            ledger.stream_error_message = scrub_error_for_user(
                None, req.request_id, ledger.stream_status_code
            )
            ledger.stream_error_operator = operator_safe_error(exc)
            logger.warning(
                f"[{req.request_id}] Streaming dispatch failed: "
                + ("its engine declined it" if declined else "upstream concurrency saturated")
            )
            req.record_failure_fn(
                req.dispatch_endpoint_id,
                reason="messages_stream_exception",
                detail=ledger.stream_error_operator,
                exc=exc,
            )
            if pending_ready:
                yield pending_ready
            yield _error_frame(
                "overloaded_error" if declined else "rate_limit_error",
                ledger.stream_error_message,
            )
    except UnsupportedInputModalityError as exc:
        ledger.stream_failed = True
        ledger.stream_exception = exc
        ledger.stream_status_code = 400
        ledger.stream_error_message = unsupported_modality_refusal(
            req.asked_model, exc.modalities, req.request_id
        ).message
        ledger.stream_error_operator = operator_safe_error(exc)
        logger.warning(
            f"[{req.request_id}] Streaming dispatch refused: {ledger.stream_error_operator}"
        )
        yield _error_frame("invalid_request_error", ledger.stream_error_message)
    except (AllCircuitsOpenError, TargetUnavailableError) as exc:
        ledger.stream_failed = True
        ledger.stream_exception = exc
        ledger.stream_status_code = 503
        refusal = req.build_unavailable_error()
        ledger.stream_error_message = refusal.message
        if req.carry is not None and req.resolved is not None and not ledger.sent_frames:
            assert handle.messages_stream is not None
            handle.messages_stream.admission_error = refusal
        ledger.stream_error_operator = operator_safe_error(exc)
        logger.warning(
            f"[{req.request_id}] Streaming dispatch unavailable: {ledger.stream_error_operator}"
        )
        yield _error_frame("overloaded_error", ledger.stream_error_message)
    except Exception as exc:
        pending_ready = drain_completed_before_error(ledger, sse_parser, renamer, req)
        if ledger.stream_failed:
            if pending_ready:
                yield pending_ready + b"\n\n"
        else:
            ledger.stream_failed = True
            ledger.stream_exception = exc
            ledger.stream_status_code = 502
            ledger.stream_error_message = scrub_error_for_user(exc, req.request_id, 502)
            ledger.stream_error_operator = operator_safe_error(exc)
            logger.exception(f"[{req.request_id}] Streaming dispatch failed")
            req.record_failure_fn(
                req.dispatch_endpoint_id,
                reason="messages_stream_exception",
                detail=ledger.stream_error_operator,
                exc=exc,
            )
            if pending_ready:
                yield pending_ready
            yield b"\n" + _error_frame("api_error", ledger.stream_error_message)
    except (asyncio.CancelledError, GeneratorExit):
        if ledger.stream_failed:
            raise
        stream_cancelled = True
        timed_out = False
        if req.timeout_probe is not None:
            with contextlib.suppress(Exception):
                timed_out = bool(req.timeout_probe())
        ledger.stream_status_code = 504 if timed_out else 499
        raise
    finally:
        if req.owns_endpoint_lifecycle:
            req.prefill_load.release(ledger.prefill_lease)
            req.health_registry.end_dispatch(req.dispatch_claim)
        if not spilled:
            schedule_log_fn = (
                getattr(req.host_module, "_schedule_log_store_task", hooks.schedule_log_fn)
                if req.host_module is not None
                else hooks.schedule_log_fn
            )
            settle_messages_stream_finally(
                req=req,
                ledger=ledger,
                request_usage=request_usage,
                upstream_dispatch=upstream_dispatch,
                stream_cancelled=stream_cancelled,
                ttft_ms=ttft_ms,
                schedule_log_fn=schedule_log_fn,
            )
        drop_tracebacks([ledger.stream_exception])

    if spilled and req.admission_spill is not None:
        assert handle.messages_stream is not None
        assert req.serve_on_cloud_fn is not None
        outcome = await req.serve_on_cloud_fn(req.admission_spill, handle.messages_stream)
        if hasattr(outcome, "frames") and hasattr(outcome, "aclose"):
            try:
                async for frame in outcome.frames:
                    if getattr(outcome, "admission_error", None) is not None:
                        handle.messages_stream.admission_error = outcome.admission_error
                    yield frame
            finally:
                await outcome.aclose()
        elif hasattr(outcome, "error_type") and hasattr(outcome, "message"):
            if req.resolved is not None:
                handle.messages_stream.admission_error = outcome
            yield _error_frame(outcome.error_type, outcome.message)


async def _stream_outer_gen(handle: _MessagesStreamHandle) -> AsyncGenerator[bytes, None]:
    """Bind task ownership, iterate the inner stream state machine, and release stream lease."""
    handle.gen_started = True
    ms = handle.messages_stream
    if ms is not None:
        ms.bind_current_task()
    req = handle.req
    handle.req = None
    assert req is not None
    try:
        async with contextlib.aclosing(run_messages_stream_gen(req, handle)) as inner_frames:
            del req
            async for frame in inner_frames:
                yield frame
    finally:
        ms = handle.messages_stream
        handle.clear()
        if ms is not None:
            ms.release_stream_lease()


def build_messages_stream(
    req: MessagesStreamRequest,
    *,
    execution: BoundRequestExecution,
    stream_cls: type[Any],
) -> Any:
    """Create and hand off a :class:`MessagesStream` backed by the closure-free generator."""
    handle = _MessagesStreamHandle(
        req=req,
        owns_endpoint_lifecycle=req.owns_endpoint_lifecycle,
        health_registry=req.health_registry,
        dispatch_claim=req.dispatch_claim,
    )
    messages_stream = stream_cls(
        _stream_outer_gen(handle),
        headers=dict(SSE_RESPONSE_HEADERS),
        started=handle.is_started,
        release_unstarted=handle.release_unstarted,
    )
    handle.messages_stream_ref = weakref.ref(messages_stream)
    messages_stream.wait_for_admission = (
        req.resolved is not None and req.admission_spill is not None
    )
    return execution.handoff(messages_stream)
