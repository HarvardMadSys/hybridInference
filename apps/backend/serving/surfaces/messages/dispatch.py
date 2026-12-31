"""Nimbus local admission, RouteWise/mixed-pool dispatchers, and cloud spillover for Messages.

Owns the per-request dispatch binding stage between request preparation and
unary/streaming upstream execution:

1. Nimbus ``surface_plan`` evaluation across local engines and cloud fallbacks,
   plus ``_Spill`` / ``_SpillCarry`` state carried into a declined request's
   cloud second pass.
2. Per-hop ``_MessagesLeafExecutor`` and ``_RoutedMessagesDispatcher`` for
   top-level ``RouteWiseRouter`` and Nimbus ``RouteWiseCloudBackend`` pools
   (pure OpenAI or mixed native-Anthropic + OpenAI).
3. ``MessagesDispatchBinding`` holding bound endpoint health, prefill load,
   priority scheduling, and security-gate state without nested handler closures.
4. Closure-free ``serve_messages_spill_on_cloud`` executing a declined Nimbus
   request's cloud second pass and logging pre-dispatch cloud failures.
"""

from __future__ import annotations

import contextlib
import json
import time
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Any

import aiohttp
from fastapi import HTTPException

from routing.backends import CloudBackend, LeafBackend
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
    adapter_supports_modalities,
)
from serving.adapters.anthropic import unbilled_work_refusal
from serving.adapters.anthropic_translator import (
    ATTEMPT_START_SINK_KEY,
    INPUT_SEED_SINK_KEY,
    OPENAI_USAGE_SINK_KEY,
    ROUTING_SINK_KEY,
    OpenAIToAnthropicStreamTranslator,
    has_unreadable_document,
    merge_stream_routing_chunk,
    messages_from_chat,
    stream_messages_from_chat,
)
from serving.adapters.claude_format import stream_error
from serving.adapters.engine_admission import admission_context
from serving.adapters.messages_chat import finish_messages_from_chat
from serving.adapters.openai_compat import _INCOMPLETE_STREAM_ERROR
from serving.adapters.upstream_limiter import EngineDeclined
from serving.auto_mode import strip_foreign_thinking
from serving.exceptions import safe_detail_text
from serving.pricing import require_source_pricing
from serving.protocols.anthropic.accumulator import _is_message_end
from serving.protocols.anthropic.sse_parser import (
    _ends_with_sse_blank_line,
    _MessagesSSEParser,
    _parse_complete_sse_block,
    _split_complete_sse_events,
)
from serving.protocols.anthropic.token_count import _unreadable_document_message
from serving.protocols.capabilities import ProtocolCapabilityGate
from serving.protocols.reasoning import ReasoningIntent
from serving.protocols.structured_output import requested_format, schema_refusal, with_instruction
from serving.routing_runtime.reasoning import unavailable
from serving.schemas import message_modalities
from serving.servers import sse as sse_mod
from serving.servers.routers.routing_refusal import unsupported_modality_message
from serving.servers.routewise_compat import RouteWiseRouter
from serving.servers.sse import WholeEvents
from serving.surfaces.messages import (
    preparation as _preparation_mod,
    routewise_gate as _routewise_gate_mod,
)
from serving.surfaces.messages.preparation import (
    _enabled_adapters_for,
    _pick_adapter_for_role,
    _prompt_tokens,
)
from serving.surfaces.messages.routewise_gate import (
    NESTED_TOO_DEEPLY,
    RouteWiseGateRefusal,
    apply_reasoning_effort,
    effective_structured_formats,
    openai_response_format_from_output_config,
    ordered_candidates_for_role,
    prepare_openai_body_for_adapter,
    sanitize_for_openai_backend,
    undeclared_mapped_effort,
    validate_and_narrow_for_routewise,
)
from serving.utils import context as req_ctx
from serving.utils.logging import get_logger
from serving.utils.tokens import estimate_prompt_tokens_bounded

if TYPE_CHECKING:
    from collections.abc import (
        AsyncGenerator,
        AsyncIterator,
        Awaitable,
        Callable,
        Mapping,
    )

    from routing.nimbus import AdmissionSurfacePlan
    from serving.adapters.reasoning_effort import ResolvedReasoning
    from serving.auto_mode import AutoSelection
    from serving.routing_runtime.checkout import BoundRequestExecution
    from serving.surfaces.context import ExecutionContext
    from serving.surfaces.messages.models import PreparedMessagesRequest

logger = get_logger("serving.servers.routers.anthropic_messages")

#: Sentinel returned by :func:`_unless_spilled` when an admission process declines a dispatch.
_SPILLED: Any = object()

_CAPABILITY_GATE = ProtocolCapabilityGate()

_MESSAGES_RESPONSE_KEY = "_hi_messages_response"
_MESSAGES_USAGE_SINK_KEY = "_hi_messages_usage_sink"
_MESSAGES_SINK_UPDATE_KEY = "_hi_messages_sink_update"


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


def _nimbus_router(services: Any, canonical: str) -> NimbusRouter | None:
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


def _routewise_router(services: Any, canonical: str) -> RouteWiseRouter | None:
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


def _flush_sse_residue(residue: bytes, *, max_frame_chars: int) -> list[tuple[str, str]]:
    """Parse and flush any trailing SSE *residue* at clean upstream EOF."""
    parser = _MessagesSSEParser(max_frame_chars=max_frame_chars)
    events = parser.feed(residue) if residue else []
    events.extend(parser.flush())
    return events


def _inspect_leaf_sse_events(events: list[tuple[str, str]]) -> tuple[bool, bool]:
    """Inspect parsed SSE *events* on a native ``LeafBackend`` hop.

    Returns ``(well_formed, saw_message_end)`` and raises ``stream_error(...)``
    immediately if an upstream SSE ``error`` event was emitted.
    """
    well_formed = bool(events)
    saw_end = False
    for event_type, data in events:
        try:
            payload = json.loads(data)
        except (json.JSONDecodeError, ValueError, RecursionError):
            well_formed = False
            saw_end = saw_end or "[DONE]" in data.split("\n")
            continue
        saw_end = saw_end or _is_message_end(event_type, payload)
        if isinstance(payload, dict) and "error" in (event_type, payload.get("type")):
            raise stream_error(payload.get("error"))
    return well_formed, saw_end


class IncompleteNativeTail(bytes):
    """A complete last event from a native leaf that already saw a premature EOF."""

    __slots__ = ()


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
        "_copy_body",
        "_extra_headers",
        "_intent",
        "_last_endpoint_id",
        "_max_frame_chars",
        "_openai_routes",
        "_raw_body",
        "_request_id",
        "_resolved",
        "_schema_retry",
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
        copy_body: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
        max_frame_chars: int | None = None,
    ) -> None:
        self._raw_body = raw_body
        self._request_id = request_id
        self._extra_headers = extra_headers
        self._auto_selection = auto_selection
        self._resolved = resolved
        self._intent = intent
        self._openai_routes = openai_routes
        self._session_id = session_id
        self._copy_body = _routewise_gate_mod.copy_messages_body if copy_body is None else copy_body
        self._max_frame_chars = max_frame_chars
        self._schema_retry = False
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
        copied = self._copy_body(self._raw_body)
        if copied is None:
            raise ValueError(NESTED_TOO_DEEPLY)
        return copied

    def _prepare_openai_hop(
        self, adapter: Any, *, stream: bool
    ) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
        attempt_body = self._fresh_body()
        effort_routes = self._openai_routes if self._openai_routes else [adapter]
        prepare_openai_body_for_adapter(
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
        if openai_response_format_from_output_config(self._raw_body) is not None:
            # Check only the winning reply. Each re-ask must pass through
            # router selection and reservation again, never loop inside a leaf.
            if self._schema_retry and (wanted := requested_format(oai_params)) is not None:
                oai_messages = with_instruction(oai_messages, wanted)
            return await adapter.chat_completion(oai_messages, **oai_params)
        oai_resp = await adapter.chat_completion(oai_messages, **oai_params)
        ant_resp = messages_from_chat(oai_resp, attempt_body, attempt_sink)
        envelope = {
            _MESSAGES_RESPONSE_KEY: ant_resp,
            _MESSAGES_USAGE_SINK_KEY: attempt_sink,
        }
        if isinstance(oai_resp, dict) and isinstance(oai_resp.get("_routing"), dict):
            envelope["_routing"] = dict(oai_resp["_routing"])
        return envelope

    async def _stream_native(
        self,
        *,
        adapter: Any,
        ep_id: str,
        attempt_sink: dict[str, Any],
    ) -> AsyncGenerator[Any, None]:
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
        frame_limit = (
            self._max_frame_chars if self._max_frame_chars is not None else sse_mod.MAX_FRAME_CHARS
        )
        whole = WholeEvents(opening_limit=frame_limit)
        message_ended = False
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
                            _, saw_end = _inspect_leaf_sse_events(_parse_complete_sse_block(block))
                            message_ended = message_ended or saw_end
                        except Exception:
                            internal_error = True
                            raise
                        yield block
                    if passthrough_tail:
                        internal_error = True
                        raise aiohttp.ClientError("Upstream SSE frame exceeded maximum size")
        except Exception:
            if not internal_error:
                ready = whole.flush_complete()
                if ready:
                    blocks, _ = _split_complete_sse_events(ready)
                    for block in blocks:
                        _, saw_end = _inspect_leaf_sse_events(_parse_complete_sse_block(block))
                        message_ended = message_ended or saw_end
                        yield block
            raise

        residue = whole.flush()
        tail_events = _flush_sse_residue(residue, max_frame_chars=frame_limit)
        complete, saw_end = _inspect_leaf_sse_events(tail_events)
        message_ended = message_ended or saw_end
        if complete or message_ended:
            out = residue + (
                b"\n\n" if complete and not _ends_with_sse_blank_line(residue) else b""
            )
            if out:
                # Let the router see the same bytes and commit the same attempt.
                # The consumer must record the following failure before yielding them.
                yield out if message_ended else IncompleteNativeTail(out)
        if not message_ended:
            raise aiohttp.ClientError(_INCOMPLETE_STREAM_ERROR)
        if attempt_sink:
            yield {_MESSAGES_SINK_UPDATE_KEY: dict(attempt_sink)}

    async def _stream_openai(
        self,
        *,
        adapter: Any,
        attempt_sink: dict[str, Any],
    ) -> AsyncGenerator[Any, None]:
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
            return self._stream_native(adapter=adapter, ep_id=ep_id, attempt_sink=attempt_sink)
        return self._stream_openai(adapter=adapter, attempt_sink=attempt_sink)


def _is_pre_io_reservation_refusal(exc: BaseException) -> bool:
    """True when *exc* is a pre-upstream-I/O reservation or circuit admission refusal."""
    return (
        isinstance(exc, (TargetUnavailableError, AllCircuitsOpenError))
        and getattr(exc, "prior_upstream_error", None) is None
    )


def _retry_size(messages: list[dict[str, Any]], params: dict[str, Any], candidate: Any) -> int:
    return estimate_prefill_tokens(
        messages,
        tools=params.get("tools"),
        response_format=candidate.forwarded_response_format(params.get("response_format")),
    )


@dataclass(slots=True)
class _FixedChatSender:
    """Keep every re-ask on the original claimed leaf, subject to fresh admission."""

    leaf: LeafBackend
    router: Any
    canonical: str
    batch: bool
    plan_retry: Callable[[int], AdmissionSurfacePlan] | None
    prefill_load: Any
    initial_lease: Any
    first: bool = True

    async def __call__(self, messages: list[dict[str, Any]], **params: Any) -> Any:
        if self.first:
            self.first = False
            return await self.leaf.chat_completion(messages, **params)

        # The first generation completed. A retry has its own prompt and
        # admission terms, but keeps the request's endpoint health claim.
        if self.initial_lease is not None:
            self.prefill_load.release(self.initial_lease, prefill_confirmed=True)
            self.initial_lease = None
        tokens = _retry_size(messages, params, self.leaf.adapter)
        if self.router is not None:
            eligible = self.router.eligible_adapters(
                self.canonical,
                endpoint_scope=CanonicalEndpointIds((self.leaf.endpoint_id,)),
                size_prompt=partial(_retry_size, messages, params),
                batch=self.batch,
            )
            if not any(candidate is self.leaf.adapter for candidate, _ in eligible):
                raise TargetUnavailableError("Messages endpoint cannot take the retry prompt")
        terms = {}
        if self.plan_retry is not None:
            plan = self.plan_retry(tokens)
            if self.leaf.endpoint_id not in plan.local:
                raise TargetUnavailableError("Messages retry no longer fits the local window")
            terms = admission_context(plan.terms)
        lease = self.prefill_load.acquire(self.leaf.endpoint_id, tokens)
        try:
            with req_ctx.push(**terms):
                return await self.leaf.chat_completion(messages, **params)
        finally:
            self.prefill_load.release(lease)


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
        copy_body: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
        max_frame_chars: int | None = None,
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
        self._copy_body = _routewise_gate_mod.copy_messages_body if copy_body is None else copy_body
        self._max_frame_chars = max_frame_chars

    def _lease_ctx(self) -> Any:
        if self.lease_scope is not None:
            return self.lease_scope.push_context()
        return contextlib.nullcontext()

    def _prepare_estimation_body(self, body: dict[str, Any], *, request_id: str) -> dict[str, Any]:
        """Build a throwaway OpenAI-sanitized body copy for routing estimation."""
        est_body = self._copy_body(body)
        if est_body is None:
            raise ValueError(NESTED_TOO_DEEPLY)
        if self._openai_routes:
            prepare_openai_body_for_adapter(
                est_body,
                self._openai_routes[0],
                request_id=request_id,
                resolved=self._resolved,
                intent=self._intent,
                routes=self._openai_routes,
            )
        else:
            if fmt := openai_response_format_from_output_config(est_body):
                est_body["response_format"] = fmt
            sanitize_for_openai_backend(est_body)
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
        raw_snapshot = self._copy_body(body)
        if raw_snapshot is None:
            raise ValueError(NESTED_TOO_DEEPLY)
        return _MessagesLeafExecutor(
            raw_body=raw_snapshot,
            request_id=request_id,
            extra_headers=extra_headers,
            auto_selection=self._auto_selection,
            resolved=self._resolved,
            intent=self._intent,
            openai_routes=self._openai_routes,
            session_id=self.session_id,
            copy_body=self._copy_body,
            max_frame_chars=self._max_frame_chars,
        )

    async def _retry_schema(
        self,
        body: dict[str, Any],
        extra_headers: dict[str, str] | None,
        prompt: list[dict[str, Any]],
        **params: Any,
    ) -> Any:
        retry = self._build_leaf_executor(
            body, request_id=params["request_id"], extra_headers=extra_headers
        )
        retry._schema_retry = True
        params[LEAF_EXECUTOR_PARAM] = retry
        with self._lease_ctx():
            return await self.router.chat_completion(self.canonical, prompt, **params)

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
        if openai_response_format_from_output_config(body) is not None:
            # Keep the winning scope and lease. A native sibling needs no
            # chat retry and cannot consume a translated chat prompt.
            if self._openai_routes:
                openai_ids = CanonicalEndpointIds(
                    endpoint_id_for_adapter(a) for a in self._openai_routes
                )
                options = oai_params["routing_options"]
                retry_scope = (
                    openai_ids if scope is None else CanonicalEndpointIds(openai_ids & scope)
                )
                oai_params["routing_options"] = replace(options, endpoint_scope=retry_scope)
            resend = partial(self._retry_schema, body, extra_headers)
            return await finish_messages_from_chat(
                oai_resp, resend, oai_messages, oai_params, body, usage_sink
            )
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
    keeps single is one the process refuses. The caller adds the schema in
    the format appropriate for the selected route.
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
    router_exec: Any,
    canonical: str,
    user_role: str,
    endpoints: frozenset[str],
    *,
    modalities: frozenset[str] = frozenset(),
) -> Any:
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


@dataclass(slots=True, frozen=True)
class _PromptFreeSendValidator:
    """Prompt-free ``UPSTREAM_SEND_VALIDATOR`` carrying token size only, never the prompt."""

    security_gate: Any
    gate_model_id: str
    dispatch_endpoint_id: str
    prefill_tokens: int
    caller_role_for_gate: str
    model_role_exempt: bool

    def __call__(self, adapter: Any, selected_api_key: Any = None) -> None:
        self.security_gate.check_attempt(
            model_id=self.gate_model_id,
            endpoint_id=self.dispatch_endpoint_id,
            adapter=adapter,
            params={"_estimated_input_tokens": self.prefill_tokens},
            caller_role=self.caller_role_for_gate,
            model_role_exempt=self.model_role_exempt,
            selected_api_key=selected_api_key,
        )


@dataclass(slots=True)
class MessagesDispatchBinding:
    """Bound target, endpoint health claim, prefill accounting, and gate state for one dispatch."""

    execution: BoundRequestExecution
    adapter: Any
    dispatcher: _RoutedMessagesDispatcher | None
    dispatch_body: dict[str, Any]
    dispatch_endpoint_id: str
    dispatch_target: Any
    dispatch_claim: Any
    owns_endpoint_lifecycle: bool
    observation_router: RouteWiseRouter | None
    health_registry: Any
    prefill_load: Any
    prefill_tokens: int
    prefill_messages: list[dict[str, Any]]
    prefill_tools: Any
    prefill_affinity: str
    prefill_fingerprint: Any
    prefill_anchor: Any
    schedules_by_priority: bool
    admission_spill: _Spill | None
    admission_terms: dict[str, Any]
    security_gate: Any
    caller_role_for_gate: str
    model_role_exempt: bool
    gate_model_id: str
    structured_output: bool = False
    plan_retry: Callable[[int], AdmissionSurfacePlan] | None = None
    batch: bool = False
    is_shadow_dispatch: bool = False
    nimbus: NimbusRouter | None = None
    offload_reason: str | None = None
    locked_body: dict[str, Any] | None = None
    lowered_effort: dict[str, str] | None = None

    @property
    def enforces_security_gate(self) -> bool:
        """True when this binding owns direct endpoint dispatch subject to the security gate."""
        return (
            self.owns_endpoint_lifecycle
            and self.security_gate is not None
            and not self.is_shadow_dispatch
        )

    def fixed_chat_sender(
        self, canonical: str, initial_lease: Any
    ) -> Callable[..., Awaitable[Any]]:
        """Keep Fixed retries on the original leased endpoint and recheck each prompt."""
        leaf = LeafBackend(
            self.adapter,
            endpoint_id=self.dispatch_endpoint_id,
            model_id=self.gate_model_id,
            dispatch_gate=self.security_gate if self.enforces_security_gate else None,
            caller_role=self.caller_role_for_gate,
            model_role_exempt=self.model_role_exempt,
        )
        router = None if self.is_shadow_dispatch else self.execution.effective_router_exec
        return _FixedChatSender(
            leaf,
            router,
            canonical,
            batch=self.batch,
            plan_retry=self.plan_retry,
            prefill_load=self.prefill_load,
            initial_lease=initial_lease,
        )

    def record_dispatch_failure(
        self,
        endpoint_id: str | None = None,
        **kwargs: Any,
    ) -> None:
        """Record an endpoint failure and drop its warm-prefix hints when it may have lost them."""
        if not self.owns_endpoint_lifecycle:
            return
        target_endpoint_id = self.dispatch_endpoint_id if endpoint_id is None else endpoint_id
        if failure_may_lose_prefix_cache(kwargs.get("exc")):
            self.prefill_load.forget_endpoint(target_endpoint_id)
        kwargs.setdefault("caller_id", req_ctx.caller())
        kwargs.setdefault("caller_label", req_ctx.caller_label())
        self.health_registry.record_failure(target_endpoint_id, **kwargs)

    def begin_prefill(self) -> Any:
        """Publish this request's priority and charge its prefill to the endpoint."""
        if not self.owns_endpoint_lifecycle:
            return None
        # An experiment's shadow keeps the priority its experiment set
        # (``serving.experiments.context``).
        if self.schedules_by_priority and not self.is_shadow_dispatch:
            req_ctx.update(
                {
                    req_ctx.UPSTREAM_PRIORITY: priority_for_prefill(
                        self.prefill_load.uncached_estimate(
                            self.dispatch_endpoint_id,
                            self.prefill_tokens,
                            self.prefill_affinity,
                            fingerprint=self.prefill_fingerprint,
                            messages=self.prefill_messages,
                        )
                    )
                }
            )
        return self.prefill_load.acquire(
            self.dispatch_endpoint_id,
            self.prefill_tokens,
            affinity_key=self.prefill_affinity,
            fingerprint=self.prefill_fingerprint,
            anchor=self.prefill_anchor,
        )

    def check_initial_security_gate(self) -> None:
        """Run the pre-send security gate check against the bound prompt and tools."""
        if not self.enforces_security_gate:
            return
        self.security_gate.check_attempt(
            model_id=self.gate_model_id,
            endpoint_id=self.dispatch_endpoint_id,
            adapter=self.adapter,
            messages=self.prefill_messages,
            params={
                "tools": self.prefill_tools,
                "_estimated_input_tokens": self.prefill_tokens,
            },
            caller_role=self.caller_role_for_gate,
            model_role_exempt=self.model_role_exempt,
        )

    def make_upstream_send_validator(self) -> _PromptFreeSendValidator:
        """Build a prompt-free send validator safe to store in connection-lifetime context."""
        return _PromptFreeSendValidator(
            security_gate=self.security_gate,
            gate_model_id=self.gate_model_id,
            dispatch_endpoint_id=self.dispatch_endpoint_id,
            prefill_tokens=self.prefill_tokens,
            caller_role_for_gate=self.caller_role_for_gate,
            model_role_exempt=self.model_role_exempt,
        )


async def bind_messages_dispatch(
    execution: BoundRequestExecution,
    *,
    prepared: PreparedMessagesRequest,
    body: dict[str, Any],
    route: Any,
    adapter: Any,
    model_id: str,
    user_ctx: Mapping[str, Any] | None,
    services: Any,
    constraints: Any,
    carry: _SpillCarry | None,
    auto_selection: AutoSelection | None,
    affinity_key: str,
    copy_body: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    max_frame_chars: int | None = None,
) -> MessagesDispatchBinding | RouteWiseGateRefusal:
    """Plan Nimbus/RouteWise/direct dispatch, claim endpoint health, and size prefill load."""
    effective_copy_body = _routewise_gate_mod.copy_messages_body if copy_body is None else copy_body
    bound_bundle = execution.bundle
    effective_router_exec = execution.effective_router_exec
    is_shadow_dispatch = services.dispatch is not None

    canonical = prepared.canonical
    request_id = prepared.request_id
    asked_model_for_gate = prepared.asked_model_for_gate
    declared_session = prepared.declared_session
    forwarded_headers = prepared.forwarded_headers
    intent = prepared.intent
    resolved = prepared.resolved_reasoning
    reasoning_scope = prepared.reasoning_scope
    foreign_thinking_stripped = prepared.foreign_thinking_stripped
    caller_role_for_gate = prepared.caller_role_for_gate
    model_role_exempt = prepared.model_role_exempt

    offload_reason = carry.offload if carry is not None else None
    admission_spill: _Spill | None = None
    admission_terms: dict[str, Any] = {}
    plan_retry = None
    if is_shadow_dispatch and getattr(adapter.config, "admission", None) is not None:
        plan_messages, plan_tools = _preparation_mod.prefill_inputs(body)
        shadow_oai_fmt, shadow_native_fmt = effective_structured_formats(body)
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

    security_gate = execution.security_gate
    dispatcher: _RoutedMessagesDispatcher | None = None
    observation_router: RouteWiseRouter | None = None
    locked_body: dict[str, Any] | None = None
    nimbus = carry.nimbus if carry is not None else None
    if nimbus is None and constraints.adapter_requirement is None and not is_shadow_dispatch:
        if bound_bundle is not None:
            nimbus = bound_bundle.router if isinstance(bound_bundle.router, NimbusRouter) else None
        else:
            nimbus = _nimbus_router(services, canonical)

    if nimbus is not None:
        locked_body = prepared.snapshot_locked_body(body, effective_copy_body)
        if locked_body is None:
            return RouteWiseGateRefusal(status=400, detail=NESTED_TOO_DEEPLY)
        enabled_adapters = _enabled_adapters_for(effective_router_exec, canonical, route)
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
                return RouteWiseGateRefusal(
                    status=503,
                    detail=failure.messages_detail,
                    rejection_error_code=failure.code,
                )
            return RouteWiseGateRefusal(
                status=cap_decision.refusal.status,
                detail=cap_decision.refusal.message,
                rejection_error_code=cap_decision.refusal.error_code,
            )
        gated_scope = cap_decision.endpoint_scope
        plan_messages, plan_tools = _preparation_mod.prefill_inputs(locked_body)
        openai_output_fmt, native_output_fmt = effective_structured_formats(locked_body)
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
            for entry in route.adapters
            if getattr(entry[0], "native_format", "openai") != "openai"
        )
        scoped_native_eps = CanonicalEndpointIds(
            endpoint_id_for_adapter(entry[0])
            for entry in route.adapters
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
                return RouteWiseGateRefusal(
                    status=400,
                    detail=f"Prompt is too long for every route of model '{asked_model_for_gate}'",
                    rejection_error_code="prompt_too_long",
                )
            if reasoning_scope is not None:
                failure = unavailable()
                return RouteWiseGateRefusal(
                    status=503,
                    detail=failure.messages_detail,
                    rejection_error_code=failure.code,
                )
            if not effective_router_exec.accepts_input_modalities(canonical, modalities):
                return RouteWiseGateRefusal(
                    status=400,
                    detail=unsupported_modality_message(asked_model_for_gate, modalities),
                    rejection_error_code="unsupported_modality",
                )
            return RouteWiseGateRefusal(
                status=503,
                detail=f"No provider is currently available for model '{asked_model_for_gate}'",
                rejection_error_code="no_provider_available",
            )
        if chosen is not adapter:
            try:
                require_source_pricing(chosen.config)
            except HTTPException as exc:
                return RouteWiseGateRefusal(
                    status=exc.status_code,
                    detail=safe_detail_text(exc.detail, exc.status_code),
                )
            adapter = chosen
        if local is not None:
            admission_spill = _Spill(offload=OFFLOAD_LAST_RESORT)
            admission_terms = admission_context(asked.terms)
            if openai_output_fmt is not None and not body.get("stream"):
                plan_retry = partial(
                    nimbus.surface_plan,
                    canonical,
                    imposed=gated_scope,
                    asks=plan_asks,
                    required_modalities=modalities,
                    session_id=asked.terms.session_id,
                    request_id=request_id,
                    caller_role=plan_caller_role,
                )
        else:
            if offload_reason is None:
                offload_reason = asked.offload
                _log_offload(canonical, offload_reason, request_id)
            cloud_pool = nimbus.cloud_backend
            if cloud_pool is not None and cloud_endpoints:
                enabled_ep_ids = {endpoint_id_for_adapter(a) for a in enabled_adapters}
                cloud_enabled = [
                    entry[0]
                    for entry in route.adapters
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
                all_cloud_scope = cloud_pool.dispatch_scope(canonical)
                cloud_pool_has_native = any(
                    getattr(a, "native_format", "openai") != "openai"
                    for a in enabled_adapters
                    if endpoint_id_for_adapter(a) in all_cloud_scope
                )
                if cloud_enabled:
                    cloud_plan = validate_and_narrow_for_routewise(
                        pool_enabled=cloud_enabled,
                        pool_eligible=cloud_eligible,
                        base_scope=cloud_endpoints,
                        rw_router=nimbus.cloud_routewise_router,
                        pool_has_native=cloud_pool_has_native,
                        user_role=user_role,
                        canonical=canonical,
                        asked_model_for_gate=asked_model_for_gate,
                        locked_body=locked_body,
                        request_id=request_id,
                        forwarded_headers=forwarded_headers,
                        intent=intent,
                        resolved=resolved,
                        prefer_native="thinking_signature" in cap_decision.requirements.soft_hints,
                        copy_body=effective_copy_body,
                    )
                    if cloud_plan.refusal is not None:
                        return cloud_plan.refusal
                    rep_cloud = ordered_candidates_for_role(
                        cloud_plan.admissible_eligible or cloud_plan.admissible_enabled,
                        user_role,
                    )[0]
                    adapter = rep_cloud
                    observation_router = nimbus.cloud_routewise_router
                    dispatcher = _RoutedMessagesDispatcher(
                        router=cloud_pool,
                        canonical=canonical,
                        representative_adapter=rep_cloud,
                        modalities=modalities,
                        endpoint_scope=cloud_plan.final_scope,
                        ordered_endpoint_ids=cloud_plan.ordered_endpoint_ids,
                        preferred_endpoint_scope=cloud_plan.preferred_scope,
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
                            cand
                            for cand in cloud_plan.admissible_enabled
                            if cand.native_format == "openai"
                        ],
                        copy_body=effective_copy_body,
                        max_frame_chars=max_frame_chars,
                    )
    elif (
        constraints.adapter_requirement is None
        and not constraints.batch_routes_only
        and not is_shadow_dispatch
    ):
        top_rw = (
            (bound_bundle.router if isinstance(bound_bundle.router, RouteWiseRouter) else None)
            if bound_bundle is not None
            else _routewise_router(services, canonical)
        )
        if top_rw is not None:
            locked_body = prepared.snapshot_locked_body(body, effective_copy_body)
            if locked_body is None:
                return RouteWiseGateRefusal(status=400, detail=NESTED_TOO_DEEPLY)
            enabled_adapters = _enabled_adapters_for(effective_router_exec, canonical, route)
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
                return RouteWiseGateRefusal(
                    status=cap_decision.refusal.status,
                    detail=cap_decision.refusal.message,
                    rejection_error_code=cap_decision.refusal.error_code,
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
                rw_plan = validate_and_narrow_for_routewise(
                    pool_enabled=route_candidates,
                    pool_eligible=eligible_for_rw,
                    base_scope=gated_scope,
                    rw_router=top_rw,
                    pool_has_native=pool_has_native,
                    user_role=user_role,
                    canonical=canonical,
                    asked_model_for_gate=asked_model_for_gate,
                    locked_body=locked_body,
                    request_id=request_id,
                    forwarded_headers=forwarded_headers,
                    intent=intent,
                    resolved=resolved,
                    prefer_native="thinking_signature" in cap_decision.requirements.soft_hints,
                    copy_body=effective_copy_body,
                )
                if rw_plan.refusal is not None:
                    return rw_plan.refusal
                rep_adapter = ordered_candidates_for_role(
                    rw_plan.admissible_eligible or rw_plan.admissible_enabled,
                    user_role,
                )[0]
                adapter = rep_adapter
                observation_router = top_rw
                dispatcher = _RoutedMessagesDispatcher(
                    router=top_rw,
                    canonical=canonical,
                    representative_adapter=rep_adapter,
                    modalities=modalities,
                    endpoint_scope=rw_plan.final_scope,
                    ordered_endpoint_ids=rw_plan.ordered_endpoint_ids,
                    preferred_endpoint_scope=rw_plan.preferred_scope,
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
                        cand
                        for cand in rw_plan.admissible_enabled
                        if cand.native_format == "openai"
                    ],
                    copy_body=effective_copy_body,
                    max_frame_chars=max_frame_chars,
                )

    health_registry = (
        services.dispatch.health
        if is_shadow_dispatch
        else effective_router_exec.endpoint_health_registry
    )
    owns_endpoint_lifecycle = dispatcher is None
    if (
        owns_endpoint_lifecycle
        and adapter.native_format == "openai"
        and has_unreadable_document(body)
    ):
        unreadable = _unreadable_document_message(asked_model_for_gate)
        return RouteWiseGateRefusal(
            status=400,
            detail=unreadable,
            rejection_error_code="invalid_request",
        )
    # The representative can be native even when a translated sibling wins.
    # Check the final pool before claiming health or reserving quota.
    translated = (
        bool(dispatcher._openai_routes) if dispatcher else adapter.native_format == "openai"
    )
    config = body.get("output_config")
    structured_output = False
    if translated and config is not None:
        if not isinstance(config, dict):
            return RouteWiseGateRefusal(status=400, detail="output_config must be an object")
        if "format" in config:
            fmt = openai_response_format_from_output_config(body)
            reason = (
                await schema_refusal(fmt["json_schema"]["schema"])
                if fmt is not None
                else "expected type json_schema and an object schema"
            )
            if reason:
                return RouteWiseGateRefusal(status=400, detail=f"output_config.format: {reason}")
            structured_output = True

    dispatch_target: Any = dispatcher if dispatcher is not None else adapter
    dispatch_endpoint_id = endpoint_id_for_adapter(adapter)
    dispatch_claim: Any = None
    if owns_endpoint_lifecycle:
        health_registry.ensure(dispatch_endpoint_id)
        if (
            resolved is None
            and adapter.native_format == "openai"
            and (refused := undeclared_mapped_effort(body, adapter))
        ):
            return RouteWiseGateRefusal(status=400, detail=refused.message)
        if adapter.native_format == "anthropic" and (
            unbillable := unbilled_work_refusal(body, forwarded_headers)
        ):
            logger.warning(f"[{request_id}] Refused before dispatch: {unbillable}")
            return RouteWiseGateRefusal(
                status=400,
                detail=unbillable,
                rejection_error_code="invalid_request",
            )
        dispatch_claim = health_registry.begin_dispatch(dispatch_endpoint_id)
        if dispatch_claim is None:
            return RouteWiseGateRefusal(
                status=503,
                detail=f"No provider is currently available for model '{model_id}'",
            )
    if carry is not None:
        carry.dispatched = True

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
            lowered_effort = prepare_openai_body_for_adapter(
                body,
                adapter,
                request_id=request_id,
                resolved=resolved,
                intent=intent,
                routes=[adapter],
            )
    elif resolved is None and dispatcher._openai_routes and locked_body is not None:
        probe_body = effective_copy_body(locked_body)
        if probe_body is not None:
            lowered_effort = apply_reasoning_effort(
                probe_body,
                dispatcher._openai_routes[0],
                request_id,
                routes=dispatcher._openai_routes,
            )

    dispatch_body = locked_body if (dispatcher is not None and locked_body is not None) else body
    prefill_source = (
        dispatcher._prepare_estimation_body(dispatch_body, request_id=request_id)
        if dispatcher is not None and getattr(adapter, "native_format", "openai") == "openai"
        else body
    )
    prefill_messages, prefill_tools = _preparation_mod.prefill_inputs(prefill_source)
    prefill_tokens = _prompt_tokens(prefill_source, adapter)
    prefill_fingerprint = conversation_fingerprint(prefill_messages, tools=prefill_tools)
    schedules_by_priority = bool(getattr(adapter.config, "priority_scheduling", False))
    prefill_anchor = prompt_anchor(prefill_messages) if schedules_by_priority else None
    prefill_load = (
        services.dispatch.prefill if is_shadow_dispatch else effective_router_exec.prefill_load
    )
    gate_model_id = bound_bundle.model_id if bound_bundle is not None else canonical

    return MessagesDispatchBinding(
        execution=execution,
        adapter=adapter,
        dispatcher=dispatcher,
        dispatch_body=dispatch_body,
        dispatch_endpoint_id=dispatch_endpoint_id,
        dispatch_target=dispatch_target,
        dispatch_claim=dispatch_claim,
        owns_endpoint_lifecycle=owns_endpoint_lifecycle,
        observation_router=observation_router,
        health_registry=health_registry,
        prefill_load=prefill_load,
        prefill_tokens=prefill_tokens,
        prefill_messages=prefill_messages,
        prefill_tools=prefill_tools,
        prefill_affinity=affinity_key,
        prefill_fingerprint=prefill_fingerprint,
        prefill_anchor=prefill_anchor,
        schedules_by_priority=schedules_by_priority,
        admission_spill=admission_spill,
        admission_terms=admission_terms,
        security_gate=security_gate,
        caller_role_for_gate=caller_role_for_gate,
        model_role_exempt=model_role_exempt,
        gate_model_id=gate_model_id,
        structured_output=structured_output,
        plan_retry=plan_retry,
        batch=constraints.batch_routes_only and is_lab_route(adapter),
        is_shadow_dispatch=is_shadow_dispatch,
        nimbus=nimbus,
        offload_reason=offload_reason,
        locked_body=locked_body,
        lowered_effort=lowered_effort,
    )


async def serve_messages_spill_on_cloud(
    spill: _Spill,
    *,
    fork_source: Any,
    canonical: str,
    model_id: str,
    served_model_id: str | None,
    request_id: str,
    start: float,
    nimbus: NimbusRouter | None,
    locked_body: dict[str, Any] | None,
    request_payload_for_log: dict[str, Any] | None,
    messages_for_log: Any,
    params_for_log: dict[str, Any],
    metadata: Mapping[str, Any],
    auto_selection: AutoSelection | None,
    reroute_info: dict[str, Any] | None,
    carry: _SpillCarry | None,
    ctx: ExecutionContext,
    services: Any,
    constraints: Any,
    intent: ReasoningIntent,
    execute_fn: Callable[..., Awaitable[Any]],
    schedule_log_fn: Callable[..., None],
    copy_body: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
) -> Any:
    """Serve a declined Nimbus request once more on the model's cloud routes.

    Under the same ``request_id`` and ``start``, and pinned to the locked model
    and rewritten body so concurrent setting or Auto changes cannot reroute it.
    A second pass that fails before claiming a cloud route logs nothing itself,
    so its failure is logged here (the stream may already have answered 200).
    """
    effective_copy_body = _routewise_gate_mod.copy_messages_body if copy_body is None else copy_body
    _log_offload(canonical, spill.offload, request_id)
    fork_spill = getattr(fork_source, "fork_spill_execution", None)
    child_execution = fork_spill() if callable(fork_spill) else fork_source.fork_child_execution()
    try:
        resolved_alias_input = (
            carry.alias_input
            if carry is not None
            else (model_id if model_id != canonical else None)
        )
        handed = _SpillCarry(
            request_id=request_id,
            start=start,
            offload=spill.offload,
            nimbus=nimbus,
            execution=child_execution,
            canonical_model=canonical,
            rewritten_body=effective_copy_body(locked_body) if locked_body is not None else None,
            auto_selection=auto_selection,
            client_request=request_payload_for_log,
            reroute_info=reroute_info,
            alias_input=resolved_alias_input,
        )
        outcome = await execute_fn(
            effective_copy_body(locked_body)
            if locked_body is not None
            else (
                effective_copy_body(request_payload_for_log)
                if request_payload_for_log is not None
                else None
            ),
            ctx,
            services,
            replace(constraints, pin_model=True, reasoning_intent=intent),
            carry=handed,
        )
    except BaseException:
        if not child_execution.handed_off:
            child_execution.release()
        raise
    is_error_outcome = hasattr(outcome, "status") and hasattr(outcome, "error_type")
    if is_error_outcome and not handed.dispatched and services.log_store:
        schedule_log_fn(
            request_id=request_id,
            model_id=canonical,
            served_model_id=served_model_id,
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
            op_store=services.op_store,
            user_id=ctx.user_ctx.get("user_id"),
            completions_logger=services.completions_logger,
            charge=False,
        )
    return outcome
