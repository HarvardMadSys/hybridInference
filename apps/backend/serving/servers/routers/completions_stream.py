"""``StreamSession`` — one-shot orchestrator for streaming chat completions.

Replaces the inner ``stream_generator`` and ``_adapter_reader`` closures
that previously lived in ``apps/backend/serving/servers/routers/completions.py``.
The class is instantiated per request, consumes the adapter's chunk stream,
emits sanitized SSE bytes to the client, and finalizes cost + DB log + routing
observations on completion.

Public surface:

- ``__init__(...)`` — capture per-request state (routing, params, deps).
- ``async def stream(adapter_chunks)`` — async generator yielding SSE bytes.
- ``yielded_first_chunk`` — bool property telling the router whether a
  fallback is still safe (no fallback after the first SSE byte).

Internal helpers: ``ToolCallAccumulator`` for
delta-merging tool_calls across chunks, ``_TTFTTracker`` for the
time-to-first-token measurement.

The streaming SSE wire format must remain byte-for-byte identical to the
prior inline implementation; the existing FastAPI integration tests in
``tests/unit/serving/servers/routers/test_completions.py`` are the safety net.
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import json
import logging
import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from routing.endpoint_health import http_status_of
from routing.routers import drop_tracebacks
from routing.telemetry import is_uncharged_failure
from serving.adapters import attempt_context
from serving.adapters.dispatch_watch import (
    _ATTEMPT,
    NO_FLOOR,
    Attempt,
    DispatchRecord,
    OutputFloor,
    hidden_reasoning_rate,
)
from serving.exceptions import UpstreamModelQueued, scrub_error_for_user
from serving.protocols.openai_chat_serializer import (
    MATCHED_STOP_KEY,
    SerializerMode,
    resolve_mode,
    sanitize_chunk,
)
from serving.servers.routers.completions_cost import charge_kwargs
from serving.servers.routers.routing_info import (
    RoutingInfo,
    _provider_for_error,
    _status_code_from_exception,
    merge_adapter_routing,
)
from serving.servers.routers.routing_refusal import RoutingRefusal, routing_refusal
from serving.servers.streaming_response import await_cancelled_reader, close_source_in_context
from serving.servers.usage_billing import spent_now, with_billing
from serving.storage.utils import json_safe
from serving.stream import (
    _INBAND_KEEPALIVE,
    STREAM_KEEPALIVE_TICK,
    InBandKeepaliveState,
    ReusableTimeout,
    StreamChunk,
    StreamQueue,
    StreamText,
    await_in_context,
    encode_sse_json_bytes,
    format_sse_frame,
    format_sse_frame_bytes,
    make_role_chunk,
    new_completion_id,
    pump_stream,
)
from serving.utils import context as req_ctx
from serving.utils.errors import format_exception_for_db, is_caller_error_status
from serving.utils.logging import get_logger
from serving.utils.token_utils import (
    normalize_usage,
    optional_token_count,
    sanitize_usage,
    with_completion_at_least,
)
from serving.utils.tokens import (
    INLINE_ESTIMATE_MAX_CHARS,
    estimate_prompt_tokens_bounded,
    estimate_texts_tokens_bounded,
    tool_and_reasoning_texts,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from serving.accounting import Money
    from serving.servers.routers.completions_cost import CostTracker, PricingLookup
    from serving.servers.routers.completions_logging import CompletionsLogger
    from serving.spend_ledger import SpendCheck

logger = get_logger(__name__)

# Keepalive cadence: emit an SSE comment after this many idle seconds so
# intermediate proxies (Cloudflare, 125s by default) see activity and don't
# drop the connection during long upstream pauses (e.g., reasoning).
_KEEPALIVE_INTERVAL = 15
_SENTINEL: Any = object()
_NO_DEFERRED: Any = object()
_MAX_SSE_BATCH_FRAMES = 16
_MAX_SSE_BATCH_BYTES = 16384


def _is_empty_completion(response_for_db: dict[str, Any]) -> bool:
    """Whether a "successful" stream produced no deliverable content.

    Some upstreams occasionally return a well-formed 200 stream that ends
    with an empty message and finish_reason "stop" -- no exception, but
    nothing for the user either (seen on zai, minimax, and local sglang
    routes). Mirrors ``has_non_empty_content``'s definition of "started output"
    (content, reasoning, or tool_calls) so a stream that never trips that check
    is also flagged here.
    """
    message = (response_for_db.get("choices") or [{}])[0].get("message") or {}
    return not (
        message.get("content") or message.get("reasoning_content") or message.get("tool_calls")
    )


def _unparseable_tool_call_arguments(
    tool_calls: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], str]]:
    """Return ``(tool_call, reason)`` for every call whose arguments won't parse.

    ``function.arguments`` is a *string* that must carry a JSON object: the
    client feeds it straight to its tool executor, and every OpenAI-compatible
    upstream re-validates it when the call comes back inside the next turn's
    history. A malformed one is therefore not a cosmetic defect -- local sglang
    answers a replayed bad call with a hard 400 ("Assistant tool call
    function.arguments must be valid JSON"), which wedges that conversation
    permanently, because the poisoned turn is in the history from then on.

    Reasons are reported apart so a log reader can tell the shapes seen in
    production from each other:

    - ``empty`` -- ``""``, arguments that never started;
    - ``invalid_json`` -- ``"{"`` (truncated) or ``'"text": "..."}'`` (missing
      its opening brace);
    - ``not_an_object`` -- parses, but as an array/scalar, so no tool can be
      called with it. Stricter than what sglang rejects; kept separate so the
      difference is visible in the logs rather than argued about here.
    """
    findings: list[tuple[dict[str, Any], str]] = []
    for tool_call in tool_calls:
        function = tool_call.get("function")
        arguments = function.get("arguments") if isinstance(function, dict) else None
        if not isinstance(arguments, str):
            # ToolCallAccumulator only ever stores a str here; a non-str means
            # some other producer built the dict, and we have nothing to judge.
            continue
        if not arguments:
            findings.append((tool_call, "empty"))
            continue
        try:
            parsed = json.loads(arguments)
        except json.JSONDecodeError:
            findings.append((tool_call, "invalid_json"))
            continue
        if not isinstance(parsed, dict):
            findings.append((tool_call, "not_an_object"))
    return findings


class ToolCallAccumulator:
    """Merge tool_calls deltas indexed by ``index`` into complete tool calls.

    Adapters emit tool_calls as deltas; the public response (and the DB log
    payload) needs the merged form. Mirrors the prior inline merge logic
    from completions.py lines 543-570.

    A call's name and arguments arrive in pieces and are kept as
    :class:`~serving.stream.StreamText`, read by :meth:`to_list`: a long tool
    call -- a file written by an agent -- arrives in thousands of argument
    fragments.
    """

    def __init__(self) -> None:
        self._calls: dict[int, dict[str, Any]] = {}
        # Per call index: the name and the arguments so far.
        self._pieces: dict[int, tuple[StreamText, StreamText]] = {}

    def add(self, deltas: list[dict[str, Any]]) -> None:
        """Merge a list of tool_call deltas into the accumulator."""
        for tc_delta in deltas:
            idx = tc_delta.get("index", 0)
            if idx not in self._calls:
                self._calls[idx] = {
                    "index": idx,
                    "id": tc_delta.get("id") or "",
                    "type": tc_delta.get("type") or "function",
                    "function": {"name": "", "arguments": ""},
                }
                self._pieces[idx] = (StreamText(), StreamText())
            id_delta = tc_delta.get("id")
            if not self._calls[idx]["id"] and isinstance(id_delta, str) and id_delta:
                self._calls[idx]["id"] = id_delta
            type_delta = tc_delta.get("type")
            if not self._calls[idx]["type"] and isinstance(type_delta, str) and type_delta:
                self._calls[idx]["type"] = type_delta
            fn_delta = tc_delta.get("function")
            if isinstance(fn_delta, dict):
                name, arguments = self._pieces[idx]
                name_delta = fn_delta.get("name")
                if isinstance(name_delta, str):
                    name.append(name_delta)
                arguments_delta = fn_delta.get("arguments")
                if isinstance(arguments_delta, str):
                    arguments.append(arguments_delta)

    def __bool__(self) -> bool:
        return bool(self._calls)

    def to_list(self) -> list[dict[str, Any]]:
        """Return tool_calls sorted by ``index`` for the final message."""
        for idx, call in self._calls.items():
            name, arguments = self._pieces[idx]
            call["function"]["name"] = name.text
            call["function"]["arguments"] = arguments.text
        return [tc for _, tc in sorted(self._calls.items())]


class _TTFTTracker:
    """Record the time-to-first-token measurement.

    The first non-empty delta (content, tool_calls, reasoning_content,
    reasoning, or thinking) sets the value; subsequent deltas leave it
    untouched. The reference clock restarts when a fallback attempt
    begins, so ttft_ms measures the attempt that actually produced the
    first token rather than accumulating the failed attempts before it.

    A second clock never restarts: from_entry_ms is the same first token
    measured from the request's entry, what its client waited. The two
    differ only for a request that left one upstream for another before
    any output, such as a local engine's queue for the cloud.
    """

    def __init__(self, start_time: float) -> None:
        self._entry = start_time
        self._start = start_time
        self._ttft_ms: int | None = None
        self._from_entry_ms: int | None = None

    def maybe_record(self, has_meaningful_delta: bool) -> None:
        """Record TTFT if not already set and a meaningful delta is present."""
        if self._ttft_ms is None and has_meaningful_delta:
            now = time.time()
            self._ttft_ms = int((now - self._start) * 1000)
            self._from_entry_ms = int((now - self._entry) * 1000)
            logger.debug(f"TTFT recorded: {self._ttft_ms}ms")

    def restart(self, new_start: float) -> None:
        """Restart the reference clock because a new upstream attempt began.

        No-op once a TTFT has been recorded: a first token already
        delivered belongs to the attempt that produced it (RouteWise also
        emits a trailing fallback-flagged decision chunk after content,
        which must not move a recorded value).
        """
        if self._ttft_ms is None:
            self._start = new_start

    @property
    def ttft_ms(self) -> int | None:
        return self._ttft_ms

    @property
    def from_entry_ms(self) -> int | None:
        """The first token's time from the request's entry; None before it."""
        return self._from_entry_ms

    def annotate(self, metadata: dict[str, Any]) -> None:
        """Add ``ttft_from_entry_ms`` to a log row's metadata when it differs from ``ttft_ms``.

        A row that changed upstream before its first token then keeps what its
        client waited beside the serving attempt's own time; every other row
        is left as it was.
        """
        if self._from_entry_ms is not None and self._from_entry_ms != self._ttft_ms:
            metadata["ttft_from_entry_ms"] = self._from_entry_ms


class StreamSession:
    """One-shot streaming orchestrator for /v1/chat/completions.

    Consumes an adapter's async chunk stream, emits sanitized SSE bytes to
    the client, accumulates content / reasoning / tool_calls for the DB log
    payload, and finalizes cost increments + DB logging + routing
    observations once the stream completes (or fails).

    Not reusable — instantiate per request.
    """

    def __init__(
        self,
        *,
        routing: RoutingInfo,
        model: str,
        messages: list[dict[str, Any]],
        params: dict[str, Any],
        request_id: str,
        start_time: float,
        request_headers: Any,
        metadata: dict[str, Any],
        user_id: str,
        is_synthetic_probe: bool,
        suppress_synthetic_logging: bool,
        log_store: Any,
        active_router: Any,
        cost_tracker: CostTracker,
        completions_logger: CompletionsLogger,
        pricing_lookup: PricingLookup,
        get_adapter_config_for_provider: Callable[[str, str | None], Any],
        request_payload: Any | None = None,
        timeout_fired_probe: Callable[[], bool] | None = None,
        response_model: str | None = None,
        spend_check: SpendCheck | None = None,
        served_model_id: str | None = None,
        strict_effort: bool = False,
    ) -> None:
        """Capture per-request state and dependencies.

        Args:
            routing: Initial typed routing context. Enriched in-place
                (functionally; via ``dataclasses.replace``) as adapter
                ``_routing`` metadata surfaces in incoming chunks.
            model: Model id from the request payload.
            messages: Inbound messages list.
            params: Forwarded request params (already filtered).
            request_id: Per-request id used for DB log + error scrubbing.
            start_time: ``time.time()`` at request entry — used for total
                latency, and as the initial TTFT reference (the TTFT clock
                restarts when a fallback attempt begins).
            request_headers: Starlette headers (case-insensitive).
            metadata: Mutable metadata dict the handler will update with
                adapter routing keys (minus ``upstream_cost_usd``).
            user_id: Stable user identifier for cost increments.
            is_synthetic_probe: Skip the routing-observation side effects.
                Only ever True for a *trusted* probe caller (the handler
                resolves it via ``serving.utils.synthetic_probe``). Cost is
                never skipped — the marker affects noise, not money.
            suppress_synthetic_logging: Skip only the api_logs persistence for
                this request. Separate from ``is_synthetic_probe`` so the
                ``log_synthetic_probes`` admin toggle can log probes (with
                their cost) while still excluding them from request metrics.
            log_store: ``LogStore`` instance — gating only; the
                ``CompletionsLogger`` performs the actual writes.
            active_router: Router used for the routing observation.
            cost_tracker: Shared :class:`CostTracker` for cost increments.
            completions_logger: Shared :class:`CompletionsLogger` for DB log
                + routing observation forwarding.
            pricing_lookup: Shared :class:`PricingLookup` for pricing dict
                resolution at finalization time.
            get_adapter_config_for_provider: Closure from the handler that
                resolves the adapter config for a given provider+base_url.
                Captured so the session can reconstruct DB params.
            request_payload: Original raw request payload, retained for
                downstream logging and replay reconstruction; ``None`` when
                the caller does not need to preserve it.
            timeout_fired_probe: Zero-arg callable returning ``True`` when the
                TimeoutMiddleware deadline for this request has fired. Used to
                classify a mid-stream cancellation as a gateway timeout (504)
                rather than a client disconnect (499). ``None`` means "no
                middleware signal available" and classifies as disconnect.
            response_model: The model name every chunk the client receives
                carries, when it must not be the one serving the request: the
                auto model the client asked for (``serving/auto_mode.py``).
                ``None`` leaves the chunks as the adapter made them.
            spend_check: The gate's reading the request was admitted on
                (:func:`serving.spend_ledger.spend_check_of`), for the quota a
                usage chunk reports (:mod:`serving.servers.usage_billing`).
                ``None`` when the request passed no quota gate.
            strict_effort: Whether a routing outage is specific to a resolved
                reasoning level and should carry the corresponding error code.
            served_model_id: The model behind ``model`` when that is an alias,
                for ``api_logs.served_model_id``. ``None`` logs ``model``.
        """
        self._routing: RoutingInfo = routing
        self._strict_effort = strict_effort
        self._model = model
        self._response_model = response_model
        self._messages = messages
        self._params = params
        self._request_id = request_id
        self._start_time = start_time
        self._request_headers = request_headers
        self._metadata = metadata
        self._user_id = user_id
        self._is_synthetic_probe = is_synthetic_probe
        self._suppress_synthetic_logging = suppress_synthetic_logging
        self._log_store = log_store
        self._active_router = active_router
        self._cost_tracker = cost_tracker
        self._completions_logger = completions_logger
        self._pricing_lookup = pricing_lookup
        self._get_adapter_config_for_provider = get_adapter_config_for_provider
        self._request_payload = request_payload
        self._timeout_fired_probe = timeout_fired_probe
        self._spend_check = spend_check
        self._served_model_id = served_model_id
        # spent_now of the gate's reading, taken at the first usage chunk and
        # kept: nothing of this stream is charged before it ends, and a usage
        # block repeated on every chunk must not walk the ledger every time.
        self._spend_before_charge: SpendCheck | None = None
        self._spend_taken = False

        # Every frame of this response carries one id, including the ones
        # adapters mint with their own; the router relabels those on the way
        # out so clients can group a completion's chunks.
        self._completion_id = new_completion_id()

        # Streaming-loop state
        self._yielded_first_chunk = False
        self._chunk_count = 0
        # The answer and the reasoning so far (see ``StreamText``); read
        # through ``_final_text`` / ``_final_reasoning``.
        self._text = StreamText()
        self._reasoning = StreamText()
        self._finish_reason_for_db = "stop"
        self._tool_calls = ToolCallAccumulator()
        self._ttft = _TTFTTracker(start_time)
        self._usage_data: dict[str, Any] | None = None
        # The current attempt's ``_routing`` dicts (raw), merged in arrival order
        # so a later block overrides an earlier one key by key; ``None`` until
        # the first chunk that exposes one. Kept for the request log's metadata.
        # Merged rather than replaced: the router's block for an attempt carries
        # ``fallback`` / ``failed_attempts`` / ``offload``, and an adapter that
        # ends its stream with a ``_routing`` block of its own (openai_compat
        # does) would otherwise drop them from the request log.
        self._adapter_routing: dict[str, Any] | None = None
        # Whether the attempt in flight has left the gateway, for billing a
        # stream the client leaves: the outbound limiter marks it when it gives
        # the request its slot (``dispatch_watch.report_sent``). The router
        # announces an attempt before the adapter fetches remote media, waits
        # for a slot or sends anything.
        self._dispatch = DispatchRecord()
        # The floor a cut-off stream's output was billed at, when its hidden
        # reasoning set the count (``_hidden_reasoning_floor``); NO_FLOOR when
        # the stream was billed for its output without one.
        self._output_floor: OutputFloor = NO_FLOOR
        # Whether an upstream took this stream: a ``_routing`` block named it, or
        # the request context did (``_adopt_provider_from_ctx``). The one
        # condition the stream is quoted, charged and priced in its log row on,
        # all from ``_routing``, so the row and the spend ledger agree.
        self._upstream_named = False
        # Upstream label resolved on the failure path, exposed for the caller
        # (see ``error_provider``). ``None`` until this stream fails.
        self._error_provider: str | None = None
        # Whether that failure was an upstream "model queued" answer (see
        # ``model_queued``); crosses to the caller the same way.
        self._model_queued = False
        # How the caller answers a failure routing refused before sending
        # anything (see ``refusal``); crosses to it the same way.
        self._refusal: RoutingRefusal | None = None
        # Opted in by ``ChatStream.wire_frames`` after ``prime()`` when no
        # ``frame_shape`` transform is active: encodes directly to UTF-8 bytes
        # and drains ready queued chunks non-blockingly under backpressure.
        self._wire_bytes_batching = False
        self._on_finish: Callable[[], None] | None = None

    # -- public surface ------------------------------------------------------

    @property
    def error_provider(self) -> str | None:
        """Upstream this stream's failure was attributed to, if it failed.

        Exists because a contextvar cannot carry it out. Every driver of this
        generator runs it in a task of its own — the buffered
        (``force_chat_completions_streaming``) caller through its own
        ``asyncio.create_task`` reader, the SSE path through the task Starlette's
        ``StreamingResponse`` starts for any ASGI server advertising spec_version
        below 2.4 (uvicorn says 2.3) — and a task gets a *copy* of the context, so
        anything this generator writes to ``req_ctx`` dies with it, unseen by the
        handler, ``RequestLogMiddleware`` and the alert rules. An attribute on a
        shared object crosses that boundary; ``ContextVar.set`` does not. The
        callers that relay this failure's status to the client -- the buffered
        caller, and the SSE handler for a failure before the commit -- read it
        and publish in the request's own context.

        ``None`` when the stream never failed, and the ``"router"`` sentinel when
        it failed before any upstream was selected. Both are safe to hand straight
        to ``req_ctx.publish_upstream_provider``, which drops them.
        """
        return self._error_provider

    @property
    def model_queued(self) -> bool:
        """Whether this stream failed on an upstream "model queued" answer.

        Read by the same callers as ``error_provider``, for the same reason: they
        tag the request in its own context (``req_ctx.mark_model_queued``) so the
        failed-request alert leaves the 503 out.
        """
        return self._model_queued

    @property
    def refusal(self) -> RoutingRefusal | None:
        """How to answer this stream's failure, when routing refused the request.

        Set when no route could be dispatched to (``routing_refusal``): its media
        no enabled route accepts, or none can take it right now. Read by the
        callers that turn a failure before the commit into the response's
        status, so the client gets the refusal's own body and ``Retry-After``
        rather than the generic envelope an error frame becomes. None otherwise.
        """
        return self._refusal

    @property
    def served_route(self) -> dict[str, Any]:
        """The upstream that served this response so far, as routing metadata.

        The raw shape an adapter announces under ``_routing``, which the public
        surfaces strip: only the playground republishes an allow-listed summary
        of it. Empty when no attempt has announced itself yet.
        """
        route: dict[str, Any] = dict(self._adapter_routing or {})
        for key, value in (
            ("provider", self._routing.provider),
            ("endpoint_id", self._routing.endpoint_id),
            ("base_url", self._routing.base_url),
        ):
            if value:
                route[key] = value
        attempts = self._routing.extra.get("failed_attempts")
        if isinstance(attempts, list) and attempts:
            route["failed_attempts"] = attempts
        return route

    def enable_wire_bytes_batching(self) -> None:
        """Enable UTF-8 byte serialization and non-blocking queue drain batching after commit."""
        self._wire_bytes_batching = True

    def set_on_finish(self, callback: Callable[[], None]) -> None:
        """Register an idempotent cleanup callback invoked when ``stream()`` exits."""
        self._on_finish = callback

    @property
    def yielded_first_chunk(self) -> bool:
        """Return ``True`` once the response has been committed.

        Committed means the role chunk, which precedes every other byte of a
        response, has been yielded. Once bytes have reached the client we
        cannot start a new adapter without breaking the SSE wire contract.

        An error frame yielded while this is still ``False`` is a failure that
        happened before anything was sent, which the caller can -- and the SSE
        handler does -- answer with a real HTTP status instead.
        """
        return self._yielded_first_chunk

    async def stream(
        self, adapter_chunks: AsyncIterator[StreamChunk]
    ) -> AsyncIterator[StreamChunk]:
        """Yield structured stream chunks (and non-JSON SSE control lines) for the response.

        Owns: initial role chunk emission, keepalive heartbeats, per-chunk
        sanitization, tool-call delta merging, reasoning-content extraction,
        TTFT measurement, final usage propagation, and DB-log + cost
        finalization. On error, emits an error chunk and schedules an error
        DB log.

        Nothing is yielded until there is something to show the client or the
        keepalive interval runs out (see ``_commit``), so a failure that comes
        back first -- a 4xx the upstream answered in a few milliseconds, every
        circuit open -- is this generator's *first* item, an error chunk with
        no role chunk before it. The SSE handler reads that item before it
        starts the response and answers with the real status instead.

        ``adapter_chunks`` is consumed via a queue + background task so
        idle pauses can be filled with keepalive comments without
        cancelling the upstream read.
        """
        try:
            # Initial assistant role chunk — many OpenAI-compatible clients
            # (e.g., Cursor) expect role:"assistant" before any content.
            #
            # Held back, not yielded up front. The first byte commits the response
            # -- Starlette sends the 200 with it -- and after that a failure can
            # only be reported in-band: a ``data: {"error": ...}`` frame, then the
            # stream closes with no ``[DONE]``. A client that is itself a gateway
            # reads that as a truncated generation, a ``stream_exception`` against
            # this endpoint: a caller's malformed tool schema, rejected by the
            # upstream in 100ms, tripped a downstream breaker and paged on it. So
            # the role chunk goes out with the first byte the client would see
            # anyway: every yield below is preceded by ``_commit`` until one has.
            #
            # Bounded by the keepalive interval: the Cloudflare tunnel in front
            # drops a connection that shows no byte for 100s, and a long prefill
            # can take longer than that to produce anything. When the interval
            # expires with nothing to show, the role chunk is the byte that goes
            # out -- the same moment a keepalive comment would have -- so a slow
            # upstream is committed exactly as before, just 15s later.
            role_chunk = make_role_chunk(
                model=self._response_model or self._model, completion_id=self._completion_id
            )
            debug_enabled = logger.isEnabledFor(logging.DEBUG)

            def _commit() -> dict[str, Any]:
                """Mark the response committed and return the role chunk that commits it."""
                self._yielded_first_chunk = True
                if debug_enabled:
                    logger.debug(f"Yielding initial role chunk: {repr(role_chunk)[:150]}")
                return role_chunk

            serializer_mode = resolve_mode(self._request_headers)
            if debug_enabled and serializer_mode.value != "strict_openai":
                logger.debug(
                    f"OpenAI chat serializer mode={serializer_mode.value} for model={self._model}"
                )

            if debug_enabled:
                logger.debug(f"Starting to consume adapter stream for model: {self._model}")

            # Keepalive & single-task Phase B:
            # Phase A pulls pre-commit items via a 1-shot task so long prefills can
            # emit ``_commit()`` / ``: keepalive`` without cancelling the upstream
            # HTTP connect/headers await. Once committed, if ``AsyncHTTPClient``
            # registered an active ``aiohttp.StreamReader`` (``active_readers > 0``),
            # we arm in-band keepalive on that reader and run Phase B directly in
            # this single task (zero ``pump_stream`` task, zero ``StreamQueue``, zero
            # cross-task wake-up per frame). Non-``StreamReader`` sources (unit-test
            # mocks, custom adapters) seamlessly fall back to ``pump_stream`` +
            # ``StreamQueue`` after Phase A.
            last_client_yield = time.monotonic()
            keepalive_state = InBandKeepaliveState(_KEEPALIVE_INTERVAL)
            attempt_key = Attempt("chat_stream")
            source_iter = aiter(adapter_chunks)
            next_upstream = source_iter.__anext__
            source_lease = (
                getattr(adapter_chunks, "bundle_lease", None)
                if getattr(type(adapter_chunks), "_has_bundle_lease", False) is True
                else None
            )
            # Capture one dedicated Context for every step of ``source_iter``
            # (Phase A task, Phase B direct awaits, fallback pump_stream, and aclose)
            # so ContextVar scopes held across yields in routers never mismatch.
            req_ctx_var = req_ctx._ctx
            lease_var = attempt_context._bundle_lease
            base_ctx = req_ctx_var.get()
            stream_ctx_dict = (
                {**base_ctx, req_ctx.UPSTREAM_DISPATCH_RECORD: self._dispatch}
                if base_ctx is not None
                else {req_ctx.UPSTREAM_DISPATCH_RECORD: self._dispatch}
            )
            tok_ctx = req_ctx_var.set(stream_ctx_dict)
            tok_att = _ATTEMPT.set(attempt_key)
            tok_ka = _INBAND_KEEPALIVE.set(keepalive_state)
            tok_lease = lease_var.set(source_lease) if source_lease is not None else None
            try:
                stream_context = contextvars.copy_context()
            finally:
                if tok_lease is not None:
                    lease_var.reset(tok_lease)
                _INBAND_KEEPALIVE.reset(tok_ka)
                _ATTEMPT.reset(tok_att)
                req_ctx_var.reset(tok_ctx)

            is_passthrough = serializer_mode is SerializerMode.REASONING_PASSTHROUGH
            completion_id = self._completion_id
            response_model = self._response_model
            ttft = self._ttft
            text_buf = self._text
            text_write = text_buf._buffer.write
            sse_id_prefix = (
                b'data: {"id": '
                + encode_sse_json_bytes(completion_id)
                + b', "object": "chat.completion.chunk", "created": '
            )
            cached_model_str: str | None = None
            cached_model_mid = b""
            cached_created_val: int | None = None
            cached_created_bytes = b""

            def _encode_wire_frame(out_obj: Any) -> bytes:
                """Serialize one post-commit stream item to UTF-8 SSE bytes using cached header fragments."""
                nonlocal \
                    cached_model_str, \
                    cached_model_mid, \
                    cached_created_val, \
                    cached_created_bytes
                if (
                    type(out_obj) is dict
                    and len(out_obj) == 5
                    and out_obj.get("object") == "chat.completion.chunk"
                    and out_obj.get("id") == completion_id
                ):
                    choices = out_obj.get("choices")
                    created_val = out_obj.get("created")
                    model_val = out_obj.get("model")
                    if (
                        type(choices) is list
                        and len(choices) == 1
                        and type(created_val) is int
                        and type(model_val) is str
                    ):
                        choice0 = choices[0]
                        if (
                            type(choice0) is dict
                            and len(choice0) == 3
                            and choice0.get("index") == 0
                            and type(choice0.get("index")) is int
                            and "finish_reason" in choice0
                            and choice0["finish_reason"] is None
                        ):
                            delta = choice0.get("delta")
                            if (
                                type(delta) is dict
                                and len(delta) == 1
                                and "content" in delta
                                and type(delta["content"]) is str
                            ):
                                if model_val != cached_model_str:
                                    cached_model_str = model_val
                                    cached_model_mid = (
                                        b', "model": '
                                        + encode_sse_json_bytes(model_val)
                                        + b', "choices": [{"index": 0, "delta": {"content": '
                                    )
                                if created_val != cached_created_val:
                                    cached_created_val = created_val
                                    cached_created_bytes = str(created_val).encode("ascii")
                                return (
                                    sse_id_prefix
                                    + cached_created_bytes
                                    + cached_model_mid
                                    + encode_sse_json_bytes(delta["content"])
                                    + b'}, "finish_reason": null}]}\n\n'
                                )
                return format_sse_frame_bytes(out_obj)

            def _prepare_dict_chunk(chunk: dict[str, Any]) -> dict[str, Any] | None:
                """Process one structured dict chunk; return client-visible dict or None if suppressed."""
                if (
                    is_passthrough
                    and "_routing" not in chunk
                    and MATCHED_STOP_KEY not in chunk
                    and "usage" not in chunk
                ):
                    if ttft._ttft_ms is None:
                        self._record_ttft_from_delta(chunk)
                    choices = chunk.get("choices")
                    if choices:
                        choice0 = choices[0]
                        delta = choice0.get("delta")
                        if delta and len(delta) == 1 and "content" in delta:
                            content_piece = delta["content"]
                            if content_piece:
                                if not isinstance(content_piece, str):
                                    ttft.maybe_record(True)
                                    raise TypeError(
                                        f"stream content delta is "
                                        f"{type(content_piece).__name__}, not str"
                                    )
                                text_write(content_piece)
                                text_buf._text = None
                            fr = choice0.get("finish_reason")
                            if fr:
                                self._finish_reason_for_db = fr
                        else:
                            self._accumulate_state_from_chunk(chunk)
                    if chunk.get("object") == "chat.completion.chunk":
                        chunk["id"] = completion_id
                    if response_model is not None:
                        chunk.pop("provider", None)
                        if "model" in chunk:
                            chunk["model"] = response_model
                    if debug_enabled:
                        logger.debug(
                            f"Yielding sanitized chunk {self._chunk_count} "
                            f"to client: {repr(chunk)[:150]}"
                        )
                    return chunk

                if "_routing" in chunk:
                    chunk = dict(chunk)
                result = sanitize_chunk(chunk, serializer_mode)

                if result.usage_data:
                    self._usage_data = result.usage_data
                    if debug_enabled:
                        logger.debug(
                            f"Extracted usage from chunk {self._chunk_count}: {self._usage_data}"
                        )
                if result.routing_info:
                    opens_new_attempt = bool(
                        result.routing_info.get("fallback")
                        and (
                            "provider" in result.routing_info
                            or "endpoint_id" in result.routing_info
                        )
                    )
                    incoming_ep = result.routing_info.get("endpoint_id")
                    prev_ep = (self._adapter_routing or {}).get("endpoint_id")
                    merged_adapter_routing = (
                        dict(result.routing_info)
                        if opens_new_attempt
                        else {**(self._adapter_routing or {}), **result.routing_info}
                    )
                    if (
                        not opens_new_attempt
                        and incoming_ep is not None
                        and prev_ep is not None
                        and incoming_ep != prev_ep
                        and "pricing" not in result.routing_info
                    ):
                        merged_adapter_routing.pop("pricing", None)
                    self._adapter_routing = merged_adapter_routing
                    self._upstream_named = True
                    self._routing = merge_adapter_routing(self._routing, result.routing_info)
                    if opens_new_attempt:
                        ttft.restart(time.time())
                    if debug_enabled:
                        logger.debug(
                            f"Extracted routing from chunk "
                            f"{self._chunk_count}: {result.routing_info}"
                        )

                if ttft._ttft_ms is None:
                    self._record_ttft_from_delta(chunk)
                self._accumulate_state_from_chunk(chunk)

                if not result.should_forward:
                    return None

                out_json = result.chunk_json or chunk
                if out_json.get("object") == "chat.completion.chunk":
                    out_json["id"] = completion_id
                if response_model is not None:
                    out_json.pop("provider", None)
                    if "model" in out_json:
                        out_json["model"] = response_model
                if isinstance(out_json.get("usage"), dict):
                    out_json["usage"] = with_billing(
                        sanitize_usage(out_json["usage"], complete=True),
                        cost=self._quoted_charge(),
                        check=self._spend_before_this_charge(),
                    )
                if debug_enabled:
                    logger.debug(
                        f"Yielding sanitized chunk {self._chunk_count} "
                        f"to client: {repr(out_json)[:150]}"
                    )
                return out_json

            pending_next: asyncio.Task[Any] | None = None
            reader_task: asyncio.Task[Any] | None = None
            keepalive_timer: ReusableTimeout | None = None
            upstream_exhausted = False
            saw_non_routing = False
            phase_a_buf: list[Any] = []

            def _is_routing_only(item: Any) -> bool:
                return (
                    isinstance(item, dict)
                    and "_routing" in item
                    and not item.get("choices")
                    and item.get("usage") is None
                )

            def _drain_phase_a_routing_only() -> None:
                while phase_a_buf and _is_routing_only(phase_a_buf[0]):
                    r_chunk = phase_a_buf.pop(0)
                    self._chunk_count += 1
                    if not self._upstream_named:
                        stream_context.run(self._adopt_provider_from_ctx)
                    if debug_enabled and (self._chunk_count <= 10 or self._chunk_count % 10 == 0):
                        logger.debug(
                            f"Chunk {self._chunk_count} received from adapter: {repr(r_chunk)[:200]}"
                        )
                    _prepare_dict_chunk(r_chunk)

            async def _pull_until_visible() -> bool:
                """Pull pre-commit items inside one child task until a visible chunk or EOF.

                Running every pre-commit ``next_upstream()`` step from step 0 in a
                dedicated child task ensures router timers such as
                ``FixedRouter._await_first_token`` (``asyncio.timeout``) bind strictly
                to this child task and never cancel the client request task, while
                coalescing leading synthetic ``_routing`` chunks with the first token
                in one task hop.
                """
                while True:
                    try:
                        item = await next_upstream()
                    except StopAsyncIteration:
                        return True
                    phase_a_buf.append(item)
                    if not _is_routing_only(item):
                        return False

            try:
                # --- Phase A: pre-commit pull in one child task with non-cancelling keepalive ---
                while not (self._yielded_first_chunk and saw_non_routing):
                    if pending_next is None:
                        pending_next = asyncio.create_task(
                            _pull_until_visible(), context=stream_context
                        )
                    done, _ = await asyncio.wait({pending_next}, timeout=_KEEPALIVE_INTERVAL)
                    if not done:
                        _drain_phase_a_routing_only()
                        if not self._yielded_first_chunk:
                            role_frame = _commit()
                            yield (
                                format_sse_frame_bytes(role_frame)
                                if self._wire_bytes_batching
                                else role_frame
                            )
                        else:
                            if debug_enabled:
                                logger.debug(
                                    f"Emitting SSE keepalive (no chunk in "
                                    f"{_KEEPALIVE_INTERVAL}s) for model={self._model}"
                                )
                            yield (
                                b": keepalive\n\n"
                                if self._wire_bytes_batching
                                else ": keepalive\n\n"
                            )
                        last_client_yield = time.monotonic()
                        continue

                    finished_task = pending_next
                    pending_next = None
                    if finished_task.cancelled():
                        _drain_phase_a_routing_only()
                        cur_task = asyncio.current_task()
                        if cur_task is None or cur_task.cancelling() == 0:
                            upstream_exhausted = True
                            break
                        raise asyncio.CancelledError

                    try:
                        reached_eof = finished_task.result()
                    except BaseException:
                        # Preserve any leading routing metadata emitted before the error.
                        _drain_phase_a_routing_only()
                        raise

                    pulled = list(phase_a_buf)
                    phase_a_buf.clear()
                    for chunk in pulled:
                        self._chunk_count += 1
                        if not self._upstream_named:
                            stream_context.run(self._adopt_provider_from_ctx)
                        if debug_enabled and (
                            self._chunk_count <= 10 or self._chunk_count % 10 == 0
                        ):
                            logger.debug(
                                f"Chunk {self._chunk_count} received from adapter: "
                                f"{repr(chunk)[:200]}"
                            )

                        if isinstance(chunk, dict):
                            out_item: Any = _prepare_dict_chunk(chunk)
                            if out_item is None:
                                if keepalive_state.active_readers > 0:
                                    saw_non_routing = True
                                now = time.monotonic()
                                if now - last_client_yield >= _KEEPALIVE_INTERVAL:
                                    if not self._yielded_first_chunk:
                                        role_frame = _commit()
                                        yield (
                                            format_sse_frame_bytes(role_frame)
                                            if self._wire_bytes_batching
                                            else role_frame
                                        )
                                    else:
                                        if debug_enabled:
                                            logger.debug(
                                                f"Sending keepalive instead of "
                                                f"reasoning chunk {self._chunk_count} "
                                                f"for model={self._model}"
                                            )
                                        yield (
                                            b": keepalive\n\n"
                                            if self._wire_bytes_batching
                                            else ": keepalive\n\n"
                                        )
                                    last_client_yield = now
                                continue
                            is_dict_out = True
                        else:
                            if debug_enabled:
                                logger.debug(
                                    f"Yielding chunk {self._chunk_count} to client: "
                                    f"{repr(chunk)[:150]}"
                                )
                            out_item = chunk
                            is_dict_out = False

                        saw_non_routing = True
                        if not self._yielded_first_chunk:
                            role_frame = _commit()
                            yield (
                                format_sse_frame_bytes(role_frame)
                                if self._wire_bytes_batching
                                else role_frame
                            )
                            # Keep the first post-commit item unbatched for immediate TTFT.
                            if self._wire_bytes_batching:
                                yield _encode_wire_frame(out_item)
                                last_client_yield = time.monotonic()
                            else:
                                yield out_item
                                if is_dict_out:
                                    last_client_yield = time.monotonic()
                        elif self._wire_bytes_batching:
                            yield _encode_wire_frame(out_item)
                            last_client_yield = time.monotonic()
                        else:
                            yield out_item
                            if is_dict_out:
                                last_client_yield = time.monotonic()

                    if reached_eof:
                        upstream_exhausted = True
                        break

                # --- Phase B (Fast Path): single-task direct pull with in-band keepalive ---
                if not upstream_exhausted and keepalive_state.active_readers > 0:
                    keepalive_state.armed = True
                    while True:
                        try:
                            chunk = await await_in_context(next_upstream(), stream_context)
                        except StopAsyncIteration:
                            upstream_exhausted = True
                            break
                        except asyncio.CancelledError:
                            cur_task = asyncio.current_task()
                            if cur_task is None or cur_task.cancelling() == 0:
                                upstream_exhausted = True
                                break
                            raise
                        if not self._upstream_named:
                            stream_context.run(self._adopt_provider_from_ctx)

                        if chunk is STREAM_KEEPALIVE_TICK:
                            if debug_enabled:
                                logger.debug(
                                    f"Emitting SSE keepalive (no chunk in "
                                    f"{_KEEPALIVE_INTERVAL}s) for model={self._model}"
                                )
                            yield (
                                b": keepalive\n\n"
                                if self._wire_bytes_batching
                                else ": keepalive\n\n"
                            )
                            last_client_yield = time.monotonic()
                            continue

                        self._chunk_count += 1
                        if debug_enabled and (
                            self._chunk_count <= 10 or self._chunk_count % 10 == 0
                        ):
                            logger.debug(
                                f"Chunk {self._chunk_count} received from adapter: "
                                f"{repr(chunk)[:200]}"
                            )

                        # Fused steady-state passthrough plain-text delta -> UTF-8 SSE bytes.
                        if (
                            self._wire_bytes_batching
                            and is_passthrough
                            and not debug_enabled
                            and type(chunk) is dict
                            and len(chunk) == 5
                            and "id" in chunk
                            and chunk.get("object") == "chat.completion.chunk"
                        ):
                            choices = chunk.get("choices")
                            created_val = chunk.get("created")
                            raw_model = chunk.get("model")
                            if (
                                type(choices) is list
                                and len(choices) == 1
                                and type(created_val) is int
                                and type(raw_model) is str
                            ):
                                choice0 = choices[0]
                                if (
                                    type(choice0) is dict
                                    and len(choice0) == 3
                                    and choice0.get("index") == 0
                                    and type(choice0.get("index")) is int
                                    and "finish_reason" in choice0
                                    and choice0["finish_reason"] is None
                                ):
                                    delta = choice0.get("delta")
                                    if (
                                        type(delta) is dict
                                        and len(delta) == 1
                                        and "content" in delta
                                    ):
                                        content_piece = delta["content"]
                                        if type(content_piece) is str and content_piece:
                                            if ttft._ttft_ms is None:
                                                ttft.maybe_record(True)
                                            text_write(content_piece)
                                            text_buf._text = None
                                            out_model = (
                                                response_model
                                                if response_model is not None
                                                else raw_model
                                            )
                                            if out_model != cached_model_str:
                                                cached_model_str = out_model
                                                cached_model_mid = (
                                                    b', "model": '
                                                    + encode_sse_json_bytes(out_model)
                                                    + b', "choices": [{"index": 0, "delta": {"content": '
                                                )
                                            if created_val != cached_created_val:
                                                cached_created_val = created_val
                                                cached_created_bytes = str(created_val).encode(
                                                    "ascii"
                                                )
                                            yield (
                                                sse_id_prefix
                                                + cached_created_bytes
                                                + cached_model_mid
                                                + encode_sse_json_bytes(content_piece)
                                                + b'}, "finish_reason": null}]}\n\n'
                                            )
                                            last_client_yield = time.monotonic()
                                            continue

                        if isinstance(chunk, dict):
                            out_item = _prepare_dict_chunk(chunk)
                            if out_item is None:
                                now = time.monotonic()
                                if now - last_client_yield >= _KEEPALIVE_INTERVAL:
                                    if debug_enabled:
                                        logger.debug(
                                            f"Sending keepalive instead of "
                                            f"reasoning chunk {self._chunk_count} "
                                            f"for model={self._model}"
                                        )
                                    yield (
                                        b": keepalive\n\n"
                                        if self._wire_bytes_batching
                                        else ": keepalive\n\n"
                                    )
                                    last_client_yield = now
                                continue
                            is_dict_out = True
                        else:
                            if debug_enabled:
                                logger.debug(
                                    f"Yielding chunk {self._chunk_count} "
                                    f"to client: {repr(chunk)[:150]}"
                                )
                            out_item = chunk
                            is_dict_out = False

                        if self._wire_bytes_batching:
                            yield _encode_wire_frame(out_item)
                            last_client_yield = time.monotonic()
                        else:
                            yield out_item
                            if is_dict_out:
                                last_client_yield = time.monotonic()

                # --- Phase B (Fallback): pump_stream + StreamQueue for non-StreamReader sources ---
                elif not upstream_exhausted:
                    chunk_queue = StreamQueue()
                    reader_task = asyncio.create_task(
                        pump_stream(source_iter, chunk_queue, end=_SENTINEL),
                        context=stream_context,
                    )
                    keepalive_timer = ReusableTimeout()
                    deferred_item: Any = _NO_DEFERRED
                    while True:
                        if deferred_item is not _NO_DEFERRED:
                            item = deferred_item
                            deferred_item = _NO_DEFERRED
                        elif not chunk_queue.empty():
                            item = chunk_queue.get_nowait()
                        else:
                            try:
                                with keepalive_timer.arm(_KEEPALIVE_INTERVAL):
                                    item = await chunk_queue.get()
                            except TimeoutError:
                                if debug_enabled:
                                    logger.debug(
                                        f"Emitting SSE keepalive (no chunk in "
                                        f"{_KEEPALIVE_INTERVAL}s) for model={self._model}"
                                    )
                                yield (
                                    b": keepalive\n\n"
                                    if self._wire_bytes_batching
                                    else ": keepalive\n\n"
                                )
                                last_client_yield = time.monotonic()
                                continue
                        if item is _SENTINEL:
                            upstream_exhausted = True
                            break
                        if isinstance(item, Exception):
                            raise item

                        chunk = item
                        self._chunk_count += 1
                        if not self._upstream_named:
                            stream_context.run(self._adopt_provider_from_ctx)
                        if debug_enabled and (
                            self._chunk_count <= 10 or self._chunk_count % 10 == 0
                        ):
                            logger.debug(
                                f"Chunk {self._chunk_count} received from adapter: "
                                f"{repr(chunk)[:200]}"
                            )

                        if isinstance(chunk, dict):
                            out_item = _prepare_dict_chunk(chunk)
                            if out_item is None:
                                now = time.monotonic()
                                if now - last_client_yield >= _KEEPALIVE_INTERVAL:
                                    if debug_enabled:
                                        logger.debug(
                                            f"Sending keepalive instead of "
                                            f"reasoning chunk {self._chunk_count} "
                                            f"for model={self._model}"
                                        )
                                    yield (
                                        b": keepalive\n\n"
                                        if self._wire_bytes_batching
                                        else ": keepalive\n\n"
                                    )
                                    last_client_yield = now
                                continue
                            is_dict_out = True
                        else:
                            if debug_enabled:
                                logger.debug(
                                    f"Yielding chunk {self._chunk_count} "
                                    f"to client: {repr(chunk)[:150]}"
                                )
                            out_item = chunk
                            is_dict_out = False

                        if not self._wire_bytes_batching:
                            yield out_item
                            if is_dict_out:
                                last_client_yield = time.monotonic()
                            continue

                        first_wire = _encode_wire_frame(out_item)
                        if chunk_queue.empty():
                            yield first_wire
                            last_client_yield = time.monotonic()
                            continue

                        batch = [first_wire]
                        batch_bytes = len(first_wire)
                        while (
                            len(batch) < _MAX_SSE_BATCH_FRAMES
                            and batch_bytes < _MAX_SSE_BATCH_BYTES
                            and not chunk_queue.empty()
                        ):
                            next_item = chunk_queue.get_nowait()
                            if next_item is _SENTINEL or isinstance(next_item, Exception):
                                deferred_item = next_item
                                break
                            self._chunk_count += 1
                            if not self._upstream_named:
                                stream_context.run(self._adopt_provider_from_ctx)
                            if debug_enabled and (
                                self._chunk_count <= 10 or self._chunk_count % 10 == 0
                            ):
                                logger.debug(
                                    f"Chunk {self._chunk_count} received from adapter: "
                                    f"{repr(next_item)[:200]}"
                                )
                            try:
                                if isinstance(next_item, dict):
                                    next_out = _prepare_dict_chunk(next_item)
                                    if next_out is None:
                                        continue
                                    frame_bytes = _encode_wire_frame(next_out)
                                else:
                                    if debug_enabled:
                                        logger.debug(
                                            f"Yielding chunk {self._chunk_count} "
                                            f"to client: {repr(next_item)[:150]}"
                                        )
                                    frame_bytes = format_sse_frame_bytes(next_item)
                            except Exception as batch_exc:
                                deferred_item = batch_exc
                                break
                            batch.append(frame_bytes)
                            batch_bytes += len(frame_bytes)
                        yield b"".join(batch)
                        last_client_yield = time.monotonic()
            finally:
                if keepalive_timer is not None:
                    keepalive_timer.close()
                if pending_next is not None:
                    pending_next.cancel()
                    with suppress(Exception):
                        await await_cancelled_reader(pending_next, adapter_chunks)
                    _drain_phase_a_routing_only()
                if reader_task is not None:
                    reader_task.cancel()
                    await await_cancelled_reader(reader_task, adapter_chunks)
                else:
                    await close_source_in_context(
                        source_iter,
                        stream_context,
                        shutdown_owner=adapter_chunks,
                        exhausted=upstream_exhausted,
                    )

            # An upstream that finished without one client-visible chunk still
            # answers with the role chunk, as it always has.
            if not self._yielded_first_chunk:
                role_frame = _commit()
                yield (
                    format_sse_frame_bytes(role_frame) if self._wire_bytes_batching else role_frame
                )

            logger.debug("Stream complete: total_chunks=%d", self._chunk_count)

            if not self._final_text and not self._tool_calls:
                logger.warning(
                    f"Stream completed with no visible content or tool_calls: "
                    f"model={self._model}, chunks={self._chunk_count}, "
                    f"request_id={self._request_id}"
                )

            # Suppressed deliberately: the check is diagnostics, and anything
            # that raises inside this ``try`` becomes an error chunk appended to
            # a response the client has already received in full, plus a 500
            # ``api_logs`` row for a request that succeeded. That is the check
            # rewriting the outcome it exists only to observe -- the one thing
            # "detection only" forbids. Not hypothetical: ``json.loads`` raises
            # ``RecursionError`` (a sibling of ``JSONDecodeError``, not a
            # subclass, so the helper's own handler does not cover it) past
            # ~10k nesting levels, which a runaway generation reaches on its
            # own. Same rule the Anthropic stream accumulator states as
            # "logging must never disrupt the forwarded stream"
            # (``routers/anthropic_messages.py``).
            with suppress(Exception):
                self._warn_on_unparseable_tool_calls()

            await self._finalize_success()
        except Exception as exc:
            self._refusal = routing_refusal(
                exc,
                model=self._response_model or self._model,
                request_id=self._request_id,
                reasoning=self._strict_effort,
            )
            exc_status_code = (
                self._refusal.status
                if self._refusal is not None
                else _status_code_from_exception(exc)
            )
            # A routing refusal names its own status: 400 for media no enabled
            # route takes, 503 when one exists but cannot take it now.
            callers_fault = is_caller_error_status(exc_status_code)
            if callers_fault:
                # The request's own fault, answered with the 4xx it earned: a
                # routing refusal (#2076: media no enabled route takes) or an
                # upstream that refused the request itself (context length, an
                # effort level, a media URL). Nothing failed, so no traceback and
                # no ``stream_failed`` event: ``StreamFailureRateRule`` counts
                # streams that failed on their own, and a client looping on a bad
                # request would otherwise page about a healthy model (#2107).
                logger.info(
                    f"Stream refused for model={self._model} request_id={self._request_id}: "
                    f"{type(exc).__name__}, status {exc_status_code}",
                    extra={
                        "event": "stream_refused",
                        "model": self._model,
                        "error_type": type(exc).__name__,
                    },
                )
            else:
                # exc_info, not just the scrubbed user message: a router-internal
                # crash (as opposed to a relayed upstream error) leaves no other
                # trace anywhere. The IndexError behind #1361 ran for 18 days with
                # nothing in the logs but "Internal server error" -- no type, no
                # frame, nothing to grep for.
                # The ``extra`` is load-bearing, not decoration: ``StreamFailureRateRule``
                # (serving/observability/alert_rules.py) selects on ``event`` and scopes
                # its window by ``model``. Matching a structured attribute rather than a
                # substring of this message is what keeps the alert engine -- whose
                # handler sits on the root logger and therefore sees its own output --
                # from ever triggering the rule on a record it emitted itself. Removing
                # or renaming these fields silently disables that alert; the message
                # text stays as it is because operators grep for it.
                logger.error(
                    f"Stream failed for model={self._model} request_id={self._request_id}",
                    exc_info=True,
                    extra={
                        "event": "stream_failed",
                        "model": self._model,
                        # Class name only. The exception *message* can quote relayed
                        # upstream text, which can echo the caller's own content, and
                        # this field is rendered on an alert card.
                        "error_type": type(exc).__name__,
                    },
                )
            await self._finalize_failure(exc)
            drop_tracebacks([exc])
            if self._refusal is not None:
                # Nothing was sent: say why in the client's terms, naming no
                # endpoint, rather than as an internal error.
                error_chunk = self._refusal.stream_frame()
            else:
                user_msg = scrub_error_for_user(exc, self._request_id, exc_status_code)
                error_chunk = {
                    "error": {
                        "message": user_msg,
                        "type": "server_error",
                        "code": exc_status_code,
                    }
                }
            error_msg = format_sse_frame(error_chunk)
            # Before the commit this is the stream's first item, and no role chunk
            # precedes it: the SSE handler turns it into the HTTP status in
            # ``code`` (``completions.py``). After the commit it is the in-band
            # report it has always been.
            if callers_fault:
                logger.info(f"Yielding error chunk: {error_msg}")
            else:
                logger.error(f"Yielding error chunk: {error_msg}")
            yield (
                format_sse_frame_bytes(error_chunk) if self._wire_bytes_batching else error_chunk
            )
        except (asyncio.CancelledError, GeneratorExit):
            # Both a TimeoutMiddleware deadline (cancels the response task via
            # ``anyio.move_on_after``) and a client disconnect (uvicorn cancels
            # the ASGI task, or closes the generator with ``GeneratorExit``)
            # land here — both are ``BaseException`` subclasses, so the
            # ``except Exception`` above never runs. Previously these skipped
            # finalization entirely: no ``api_logs`` row was written, so under
            # load every timed-out request vanished. Persist the row (and bill
            # what the upstream already did, see ``_finalize_cancelled``) before
            # re-propagating so aborted requests stay visible — but through
            # ``_finalize_cancelled``, not ``_finalize_failure``: an abort is
            # not a provider failure, so it must not be logged as a 500 or
            # recorded as a ``success=False`` routing observation.
            # (``KeyboardInterrupt`` / ``SystemExit`` are intentionally NOT caught
            # here: those are process-level signals, not request failures, and
            # must propagate without writing a misleading failure log.)
            #
            # We deliberately do NOT emit a client error chunk here: the
            # connection is already being torn down, and yielding while a
            # ``GeneratorExit`` is in flight is illegal.
            #
            # ``_finalize_cancelled`` must stay synchronous (no suspending
            # ``await``): it only *schedules* the DB writes (the log row and the
            # cost increment), so it runs to completion here even while this
            # task is being cancelled. The writes themselves are separate tasks
            # retained beyond this request by ``tracked_task``'s module-level
            # ``_TRACKED_TASKS`` set (and the shared
            # ``CompletionsLogger._background_tasks`` set), so they survive the
            # cancellation. If async work is ever genuinely needed in
            # finalization, schedule it as its own background task rather than
            # awaiting it here, or a cancellation could abort it mid-flight.
            with suppress(Exception):
                self._finalize_cancelled()
            raise
        finally:
            if self._on_finish is not None:
                self._on_finish()

    # -- internal: accumulated output ---------------------------------------

    @property
    def _final_text(self) -> str:
        """The content streamed so far."""
        return self._text.text

    @property
    def _final_reasoning(self) -> str:
        """The reasoning streamed so far."""
        return self._reasoning.text

    # -- internal: per-chunk handlers ---------------------------------------

    def _adopt_provider_from_ctx(self) -> None:
        """Take the provider from the request context until a ``_routing`` block names one.

        Every router announces each attempt in a ``_routing`` block, ahead of
        the adapter's own chunks, so this serves only a stream driven without
        one whose caller put the provider in the request context. It goes into
        ``_routing``, where a block that names a provider overrides it.
        """
        if self._upstream_named:
            return
        provider = req_ctx.get().get(req_ctx.PROVIDER)
        if not provider or provider == req_ctx.ROUTER_PROVIDER_SENTINEL:
            return
        self._routing = dataclasses.replace(self._routing, provider=provider)
        self._upstream_named = True
        logger.debug(f"Extracted provider from context: {provider}")

    def _record_ttft_from_delta(self, chunk_json: dict[str, Any]) -> None:
        """Record TTFT on the first delta carrying any meaningful field."""
        try:
            choices_local = chunk_json.get("choices", [])
            if not choices_local:
                return
            delta_local = choices_local[0].get("delta", {})
            has_content = bool(delta_local.get("content"))
            has_tool_calls = bool(delta_local.get("tool_calls"))
            has_reasoning = (
                bool(delta_local.get("reasoning_content"))
                or bool(delta_local.get("reasoning"))
                or bool(delta_local.get("thinking"))
            )
            self._ttft.maybe_record(has_content or has_tool_calls or has_reasoning)
        except Exception:
            # Swallow malformed-chunk parse errors; TTFT is best-effort.
            pass

    def _accumulate_state_from_chunk(self, chunk_json: dict[str, Any]) -> None:
        """Accumulate content / reasoning / tool_calls / finish_reason for DB."""
        choices = chunk_json.get("choices")
        if not choices:
            return
        choice = choices[0]
        delta = choice.get("delta")
        if delta:
            content_piece = delta.get("content")
            if content_piece:
                # Belt-and-suspenders TTFT: matches the prior inline behavior
                # which set ttft_ms here too (covered by _record_ttft_from_delta
                # above, but kept for parity with the legacy code path).
                self._ttft.maybe_record(True)
                if not isinstance(content_piece, str):
                    # What appending it to the answer string raised, here, at the
                    # chunk that carried it, as before: the stream fails with it.
                    raise TypeError(
                        f"stream content delta is {type(content_piece).__name__}, not str"
                    )
                self._text.append(content_piece)

            if len(delta) > 1 or "content" not in delta:
                reasoning_piece = delta.get("reasoning_content")
                if not (isinstance(reasoning_piece, str) and reasoning_piece):
                    reasoning_piece = delta.get("reasoning")
                if not (isinstance(reasoning_piece, str) and reasoning_piece):
                    reasoning_piece = delta.get("thinking")
                if isinstance(reasoning_piece, str) and reasoning_piece:
                    self._reasoning.append(reasoning_piece)

                tool_calls_delta = delta.get("tool_calls")
                if tool_calls_delta:
                    self._tool_calls.add(tool_calls_delta)

        fr = choice.get("finish_reason")
        if fr:
            self._finish_reason_for_db = fr

    # -- internal: end-of-stream checks -------------------------------------

    def _warn_on_unparseable_tool_calls(self) -> None:
        """Log every tool call this stream emitted that a client cannot execute.

        Detection only. We deliberately do NOT repair the arguments, drop the
        call, or rewrite ``finish_reason``: from here the gateway cannot tell an
        upstream that truncated from a model that emitted garbage, and silently
        relabelling would make a real upstream failure look like a clean stop.
        That is the same policy the adapters already follow when they refuse to
        overwrite a ``"length"`` finish (see ``adapters/openai_compat.py`` and
        ``adapters/anthropic.py``) -- this check adds the missing half, which is
        knowing it happened at all. The bytes the client receives are unchanged.

        Runs once, at end of stream, over strings the per-chunk loop has already
        accumulated, so it costs nothing per delta.

        Success path only. ``_finalize_cancelled`` (client disconnect, gateway
        timeout) and ``_finalize_failure`` (mid-stream exception) deliberately
        skip it: in both cases the accumulation was cut off by something we
        already know about and already log -- a disconnect-truncated tool call
        is the client's doing, not a gateway bug, and the abort logs show these
        are common. Warning there would bury the case this exists for, which is
        a stream that ran to completion and still handed the client a tool call
        it cannot run (in the incident that prompted this, the poisoned call
        arrived with ``finish_reason: "tool_calls"``, because openai_compat
        normalizes a tool-bearing ``"stop"`` to ``"tool_calls"``).

        ``finish_reason`` rides along on the record for exactly that reason: a
        ``"length"`` finish explains truncated arguments (max_tokens hit), while
        ``"tool_calls"`` or ``"stop"`` means the upstream called it complete and
        it was not.
        """
        if not self._tool_calls:
            return
        for tool_call, reason in _unparseable_tool_call_arguments(self._tool_calls.to_list()):
            function = tool_call.get("function")
            function = function if isinstance(function, dict) else {}
            arguments = function.get("arguments")
            logger.warning(
                "Emitted a tool call whose function.arguments is not a JSON object "
                f"(reason={reason}): model={self._model}, request_id={self._request_id}",
                extra={
                    "event": "tool_call_arguments_unparseable",
                    "request_id": self._request_id,
                    "model": self._model,
                    "endpoint_id": self._routing.endpoint_id,
                    "tool_call_id": tool_call.get("id") or None,
                    "function_name": function.get("name") or None,
                    "finish_reason": self._finish_reason_for_db,
                    "reason": reason,
                    # Length only, never the string itself: tool arguments carry
                    # user data (paths, queries, message bodies), and this record
                    # exists to say a call was broken, not to quote it. The length
                    # is what distinguishes "a couple of bytes" from "cut off at
                    # the very end of a long argument".
                    "arguments_len": len(arguments) if isinstance(arguments, str) else 0,
                },
            )

    # -- internal: finalization ---------------------------------------------

    def _quoted_charge(self) -> Money | None:
        """Return what the stream is charged for the usage reported so far.

        A usage chunk reaches the client before the stream is charged at its
        end (:meth:`_finalize_success`, or :meth:`_bill_cancelled` for a
        stream cut off after it), which charges the last usage reported, on
        the routing then, in the usage block :meth:`_build_response_for_db`
        builds. So this quotes exactly that, now: the same amount, unless the
        upstream reports usage again later. None when nothing would be charged
        yet (no upstream took the stream) or the price is unknown.

        Never raises: a quote that fails is left out of the chunk, which must
        not turn the stream into a failure.
        """
        try:
            usage = self._usage_for_db()
            if not self._upstream_named or usage is None:
                return None
            return self._cost_tracker.quote(routing=self._routing, usage=usage)
        except Exception:
            logger.warning(
                "The stream's charge could not be quoted for its usage chunk; left out",
                exc_info=True,
                extra={"event": "usage_billing_failed"},
            )
            return None

    def _spend_before_this_charge(self) -> SpendCheck | None:
        """The caller's spend before this stream's charge, read once per stream.

        Nothing of the stream is charged before it ends, so the spend read at
        its first usage chunk is the spend before its charge; it is kept for
        the chunks after, so a usage block repeated on every chunk does not
        walk the spend ledger every time (:func:`spent_now`, which never
        raises).
        """
        if not self._spend_taken:
            self._spend_before_charge = spent_now(self._spend_check)
            self._spend_taken = True
        return self._spend_before_charge

    def _usage_for_db(self) -> dict[str, Any] | None:
        """The usage reported so far as the api_logs row and the charge read it, or None."""
        if not self._usage_data:
            return None
        # An explicit None check, not a truthiness fallback: normalize_usage can
        # return {} when every direct count was invalid, and restoring the raw
        # mapping would put the invalid counts back into persistence.
        normalized_usage = normalize_usage(self._usage_data)
        return normalized_usage if normalized_usage is not None else self._usage_data

    def _build_response_for_db(self) -> dict[str, Any]:
        """Assemble the synthetic ``chat.completion`` for the api_logs row."""
        message_for_db: dict[str, Any] = {
            "role": "assistant",
            "content": self._final_text if self._final_text else None,
        }
        if self._final_reasoning:
            message_for_db["reasoning_content"] = self._final_reasoning
        response_for_db: dict[str, Any] = {
            # Match the identity stamped onto every client-visible SSE frame,
            # not the independent internal request/log identity.
            "id": self._completion_id,
            "object": "chat.completion",
            "created": int(time.time()),
            "model": self._model,
            "choices": [
                {
                    "index": 0,
                    "message": message_for_db,
                    "finish_reason": self._finish_reason_for_db,
                }
            ],
        }
        if self._tool_calls:
            response_for_db["choices"][0]["message"]["tool_calls"] = self._tool_calls.to_list()
        usage = self._usage_for_db()
        if usage is not None:
            response_for_db["usage"] = usage
        return response_for_db

    async def _finalize_success(self) -> None:
        """Schedule cost increment, DB log, and routing observation."""
        response_for_db = self._build_response_for_db()
        usage_for_log = response_for_db.get("usage")
        if usage_for_log is None:
            usage_for_log = self._usage_data
        is_empty_completion = _is_empty_completion(response_for_db)
        if is_empty_completion:
            self._metadata["empty_completion"] = True

        provider = "router"
        pricing: dict[str, str] | None = None
        if self._upstream_named:
            provider = self._routing.provider or "router"
            pricing = self._pricing_lookup.raw_dict_for_routing(self._routing)
        if self._adapter_routing:
            # Strip upstream_cost_usd from metadata JSONB; the dedicated column
            # api_logs.upstream_cost_usd is the canonical store. Avoids leaking the
            # internal cost into any future admin route that returns raw metadata.
            # Persisted metadata intentionally keeps adapter-emitted legacy keys like
            # routewise for DB log compatibility; RoutingInfo.strategy_metadata is
            # only the in-process isolation boundary.
            self._metadata.update(
                {k: v for k, v in self._adapter_routing.items() if k != "upstream_cost_usd"}
            )

        # Increment daily cost counter for billed requests via the
        # CostTracker (same fire-and-forget semantics as before; populates
        # ``self._routing.charged`` while preserving any upstream-reported
        # ``self._routing.upstream_cost_usd``).
        # Unconditional w.r.t. the probe flag: the ``x-probe`` header may
        # affect log noise but never cost/quota (mirrors embeddings.py).
        # The usage chunk already told the client this charge
        # (``_quoted_charge``): the same usage, on the same routing.
        if self._upstream_named:
            self._routing = self._cost_tracker.charge(
                user_id=self._user_id,
                api_key_id=self._metadata.get("api_key_id"),
                routing=self._routing,
                **charge_kwargs(response_for_db.get("usage") or {}),
            )

        if self._log_store and not self._suppress_synthetic_logging:
            self._ttft.annotate(self._metadata)
            self._completions_logger.schedule_log(
                self._request_id,
                {
                    "request_id": self._request_id,
                    "model_id": self._model,
                    "served_model_id": self._served_model_id,
                    "provider": provider,
                    "prompt": self._messages,
                    "response": response_for_db,
                    "usage": usage_for_log,
                    "latency_ms": int((time.time() - self._start_time) * 1000),
                    "status_code": 200,
                    "params": self._completions_logger.build_db_params(
                        self._params,
                        provider,
                        self._routing.base_url,
                        self._get_adapter_config_for_provider,
                    ),
                    "metadata": self._metadata,
                    "ttft_ms": self._ttft.ttft_ms,
                    "pricing": pricing,
                    "upstream_cost_usd": self._routing.upstream_cost_usd,
                    "request_payload": self._request_payload,
                },
            )

        if not self._is_synthetic_probe:
            stream_usage = normalize_usage(self._usage_data) if self._usage_data else {}
            # Authoritative observed cache usage from the provider, through the
            # canonical helper so this path shares one validation rule with
            # cost and persistence. None means "provider did not report" (NOT
            # equivalent to 0).
            cached_tokens = optional_token_count(stream_usage.get("cache_read_tokens"))
            self._completions_logger.record_routing_observation(
                self._active_router,
                self._model,
                self._routing,
                request_id=self._request_id,
                ttft_ms=float(self._ttft.ttft_ms) if self._ttft.ttft_ms is not None else None,
                total_latency_ms=(time.time() - self._start_time) * 1000,
                prompt_tokens=int(stream_usage.get("prompt_tokens", 0) or 0),
                completion_tokens=int(stream_usage.get("completion_tokens", 0) or 0),
                # An empty completion is a 200 with no exception, but it's not
                # a routing win either -- don't reward RouteWise's cost/quality
                # model for a response the user got nothing out of.
                success=not is_empty_completion,
                cached_tokens=cached_tokens,
            )

    async def _finalize_failure(self, exc: BaseException) -> None:
        """Record failure observation and schedule the error DB log."""
        # ``exc._routing`` is still a raw dict from the routing layer;
        # ``record_routing_observation`` accepts both shapes so we don't need to
        # coerce here. Computed unconditionally so the failed-probe log branch
        # below can reuse it when ``log_synthetic_probes`` is enabled.
        exc_routing = getattr(exc, "_routing", None)
        if not self._is_synthetic_probe:
            # A throwing observation update must never abort the error log below:
            # persisting the failed request is the priority (an online-learning
            # router's ``record_observation`` does real work and can raise). If
            # it did, the ``schedule_log`` call further down would be skipped and
            # the failed request would be dropped from ``api_logs``.
            try:
                self._completions_logger.record_routing_observation(
                    self._active_router,
                    self._model,
                    exc_routing or self._routing,
                    request_id=self._request_id,
                    ttft_ms=float(self._ttft.ttft_ms) if self._ttft.ttft_ms is not None else None,
                    total_latency_ms=(time.time() - self._start_time) * 1000,
                    prompt_tokens=0,
                    completion_tokens=0,
                    success=False,
                    status_code=http_status_of(exc),
                    # Nothing sent (no outbound slot, no usable key): no
                    # evidence about the endpoint the failure names.
                    uncharged=is_uncharged_failure(exc),
                )
            except Exception:
                logger.exception(
                    "record_routing_observation failed on the stream failure path; "
                    "continuing to the error log"
                )

        # Prefer the real upstream provider preserved on ``exc._routing``; the
        # req_ctx push scope has already been reset here, so a genuine upstream
        # failure would otherwise be misattributed to the "router" sentinel and
        # hidden from the provider-performance aggregations. When the exception
        # carried no routing block, fall back to the provider the stream itself
        # named, as _finalize_success and _finalize_cancelled log it.
        provider_for_error = _provider_for_error(exc_routing)
        if provider_for_error == "router":
            provider_for_error = self._routing.provider or "router"
        # Expose the label as well as logging it as a value below: the buffered
        # caller, and the SSE handler for a failure before the commit, relay this
        # failure's status to the client and need the attribution in req_ctx,
        # which they cannot get from here. See ``error_provider``. Deliberately
        # not published from this generator — which context a publish would land
        # in depends on the task driving it (the buffered caller's reader task,
        # Starlette's streaming task, or the SSE handler for the first item), so
        # a publish here would read as a fix while, on most paths, doing nothing.
        self._error_provider = provider_for_error
        self._model_queued = isinstance(exc, UpstreamModelQueued)
        exc_status_code = _status_code_from_exception(exc)

        if self._log_store and not self._suppress_synthetic_logging:
            metadata_for_error = self._metadata
            if isinstance(exc_routing, dict):
                metadata_for_error = {
                    **self._metadata,
                    **json_safe({k: v for k, v in exc_routing.items() if k != "upstream_cost_usd"}),
                }
            self._ttft.annotate(metadata_for_error)
            self._completions_logger.schedule_log(
                self._request_id,
                {
                    "request_id": self._request_id,
                    "model_id": self._model,
                    "served_model_id": self._served_model_id,
                    "provider": provider_for_error,
                    "prompt": self._messages,
                    "response": None,
                    "usage": None,
                    "latency_ms": int((time.time() - self._start_time) * 1000),
                    "status_code": exc_status_code,
                    "error": format_exception_for_db(exc),
                    "params": self._params,
                    "metadata": metadata_for_error,
                    "ttft_ms": self._ttft.ttft_ms,
                    "pricing": None,
                    "request_payload": self._request_payload,
                },
            )

        return

    def _cancelled_usage(self) -> tuple[dict[str, Any], bool]:
        """Return ``(usage, estimated)`` for a stream cut off before its end.

        A usage chunk the upstream sent is used as reported. The counts an
        adapter read mid-stream and reported to the dispatch record
        (``dispatch_watch.report_usage``: Gemini's usage metadata, a Claude
        stream's events) are the upstream's too, but their completion count can
        trail what the stream relayed, so the completion is at least an estimate
        of the relayed output (``token_utils.with_completion_at_least``;
        estimated when that raised it). A Claude stream counts its prompt at the
        start and its completion only at the end: cut off in between, it is
        billed the prompt it counted. What the upstream did not count is
        estimated, as ``/v1/messages`` estimates it for the same case
        (``_resolve_stream_usage``): the prompt from the request (messages, plus
        the tool definitions sent with them), the output from what the stream
        produced before it stopped (content, reasoning, tool calls, and text a
        processor withheld). Both use the bounded estimators, so the cost stays
        a few milliseconds whatever the size of the conversation. When the
        stream's reasoning was hidden, the output is at least the floor the
        dispatch record sets for it (:meth:`_hidden_reasoning_floor`), recorded
        in ``_output_floor`` when it is what the output is billed at. A floor
        that fails is logged and left out: the stream is still billed its
        estimate, never nothing.
        """
        if self._usage_data:
            normalized = normalize_usage(self._usage_data)
            return (normalized if normalized is not None else dict(self._usage_data)), False
        reported = normalize_usage(self._dispatch.reported_usage) or {}
        if "completion_tokens" in reported:
            # Reasoning text is the reported reasoning count's, when there is one.
            relayed = self._relayed_output_tokens(reasoning=not reported.get("reasoning_tokens"))
            return with_completion_at_least(reported, relayed)
        prompt_tokens = reported.get("prompt_tokens")
        if not prompt_tokens:
            tool_texts: tuple[str, ...] = ()
            tools = self._params.get("tools")
            if isinstance(tools, list) and tools:
                with suppress(TypeError, ValueError):
                    tool_texts = (json.dumps(tools, ensure_ascii=False),)
            prompt_tokens = estimate_prompt_tokens_bounded(
                self._messages, extra_texts=(*tool_texts, *tool_and_reasoning_texts(self._messages))
            )
        relayed = self._relayed_output_tokens()
        try:
            floor = self._hidden_reasoning_floor()
        except Exception:
            # Billed without the floor rather than not at all, as /v1/messages is.
            logger.warning(
                f"Hidden-reasoning floor failed, billed without it: model={self._model}, "
                f"request_id={self._request_id}",
                exc_info=True,
            )
            floor = NO_FLOOR
        if floor.tokens and floor.tokens >= relayed:
            # The floor is what the output is billed at.
            self._output_floor = floor
        completion_tokens = max(relayed, floor.tokens)
        return {
            **reported,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        }, True

    def _relayed_output_tokens(self, *, reasoning: bool = True) -> int:
        """Estimate the output the stream produced: content, tool calls and, optionally, reasoning.

        Reasoning is the reasoning text relayed and the text a processor kept
        from the client (``DispatchRecord.withheld_output``, a stripped
        ``<think>`` block), which the upstream counts as reasoning too.
        """
        output_texts = [self._final_text]
        if reasoning:
            output_texts.append(self._final_reasoning)
            output_texts.append(self._dispatch.withheld_output)
        for tool_call in self._tool_calls.to_list():
            function = tool_call.get("function") or {}
            output_texts.append(function.get("name") or "")
            output_texts.append(function.get("arguments") or "")
        return estimate_texts_tokens_bounded(output_texts, max_chars=INLINE_ESTIMATE_MAX_CHARS)

    def _hidden_reasoning_floor(self) -> OutputFloor:
        """The least output a cut-off stream is billed when it reasoned out of sight.

        An adapter reports reasoning its stream does not show, with the most
        output the request it sent lets the upstream generate: Claude's
        thinking, which the chat format drops, or an answer with no reasoning
        text before it from a route asked to reason, or that reasons unasked
        (``hides_reasoning``). The upstream bills those tokens as output and
        counts them only in the usage at the end, so the relayed text says
        nothing of them. Once the stream relayed part of the answer, it is
        billed at least what the relayed attempt can have generated
        (``DispatchRecord.output_floor``): the ``max_tokens`` the adapter sent
        -- the client's, clamped to the route's ``max_output_length`` -- or that
        limit when it sent none, or, when less, the seconds since it was sent
        times ``HIDDEN_REASONING_TOKENS_PER_SECOND``. Never a field of the
        client's body that no upstream saw. :data:`NO_FLOOR` for any other
        stream, which keeps its estimate.
        """
        if not (self._final_text or self._final_reasoning or self._tool_calls):
            return NO_FLOOR
        return self._dispatch.output_floor(hidden_reasoning_rate())

    def _bill_cancelled(self) -> tuple[dict[str, Any] | None, bool]:
        """Charge a cut-off stream for what it used; return ``(usage, estimated)``.

        Billed only once the router chose the endpoint and began the attempt
        -- the same condition the success path bills on (``_upstream_named``) --
        and only while that attempt has left the gateway
        (``DispatchRecord.sent``). Before that the client was waiting on the
        gateway (a remote image, an outbound slot, a local engine's queue) and
        no upstream was asked for anything. Never raises: billing must not cost
        the request its log row.
        """
        if not self._upstream_named or not self._dispatch.sent:
            return None, False
        try:
            usage, estimated = self._cancelled_usage()
            self._routing = self._cost_tracker.charge(
                user_id=self._user_id,
                api_key_id=self._metadata.get("api_key_id"),
                routing=self._routing,
                **charge_kwargs(usage),
            )
        except Exception:
            logger.exception(
                f"Billing a cancelled stream failed: model={self._model}, "
                f"request_id={self._request_id}"
            )
            return None, False
        return usage, estimated

    def _finalize_cancelled(self) -> None:
        """Bill and schedule the api_logs row for a stream aborted by cancellation.

        Covers client disconnects and TimeoutMiddleware deadline expiry.
        Unlike ``_finalize_failure`` this deliberately:

        - classifies the row as 499 (client closed request, nginx
          convention) or 504 (gateway timeout) instead of the generic 500 —
          an abort is not a provider error and must not inflate 5xx metrics;
        - bills what the upstream already did: the usage it reported, or else
          an estimate of the prompt and of the output produced so far
          (``metadata.usage_estimated`` marks the estimate), as the success
          path and ``/v1/messages`` bill it; after reasoning the stream did not
          show, at least what the upstream can have generated, by the output
          cap the request was sent with and the time it ran
          (``metadata.usage_output_floor``, with the bound that set it in
          ``metadata.usage_output_floor_bound``). A stream the client closes early
          is otherwise free, and its quota never moves. A gateway timeout is
          billed the same way: ``/v1/messages`` cannot tell the two apart and
          bills both, and in both the upstream did the work. (A mid-stream
          upstream *failure* goes to ``_finalize_failure`` and stays
          unbilled, as on ``/v1/messages``.);
        - persists the partial response and that usage instead of dropping
          them;
        - records NO routing observation: client behavior must not count as
          a ``success=False`` sample against the serving endpoint's health
          or RouteWise profiles.

        Must not suspend (sync ``def``, no ``await``): it runs while the
        request task is being cancelled — see the caller's comment in
        ``stream()``.
        """
        timed_out = False
        if self._timeout_fired_probe is not None:
            with suppress(Exception):
                timed_out = bool(self._timeout_fired_probe())
        if timed_out:
            status_code = 504
            terminal_state = "request_timeout"
            error_text = "Stream cancelled: gateway request timeout exceeded"
        else:
            status_code = 499
            terminal_state = "client_disconnect"
            error_text = "Client disconnected before the stream completed"

        logger.info(
            f"Stream aborted ({terminal_state}): model={self._model}, "
            f"chunks={self._chunk_count}, request_id={self._request_id}"
        )

        # Before the logging gate: the probe flag and a missing log store
        # affect noise, never money (see ``_finalize_success``).
        billed_usage, usage_estimated = self._bill_cancelled()

        if not self._log_store or self._suppress_synthetic_logging:
            return

        # The provider that was billed: after a fallback, the one that took over.
        provider = self._routing.provider or "router"
        metadata_for_log: dict[str, Any] = dict(self._metadata)
        pricing: dict[str, str] | None = None
        # The price billed above, so the row's cost_usd matches the charge.
        if billed_usage is not None:
            pricing = self._pricing_lookup.raw_dict_for_routing(self._routing)
        if self._adapter_routing:
            metadata_for_log.update(
                json_safe(
                    {k: v for k, v in self._adapter_routing.items() if k != "upstream_cost_usd"}
                )
            )
        metadata_for_log["terminal_state"] = terminal_state
        self._ttft.annotate(metadata_for_log)
        if usage_estimated:
            metadata_for_log["usage_estimated"] = True
            if self._output_floor.tokens:
                metadata_for_log["usage_output_floor"] = self._output_floor.tokens
                metadata_for_log["usage_output_floor_bound"] = self._output_floor.bound

        response_for_db = self._build_response_for_db()
        usage_for_log = billed_usage
        if usage_for_log is None:
            usage_for_log = response_for_db.get("usage")
        if usage_for_log is None:
            usage_for_log = self._usage_data
        self._completions_logger.schedule_log(
            self._request_id,
            {
                "request_id": self._request_id,
                "model_id": self._model,
                "served_model_id": self._served_model_id,
                "provider": provider,
                "prompt": self._messages,
                "response": response_for_db,
                "usage": usage_for_log,
                "latency_ms": int((time.time() - self._start_time) * 1000),
                "status_code": status_code,
                "error": error_text,
                "params": self._params,
                "metadata": metadata_for_log,
                "ttft_ms": self._ttft.ttft_ms,
                "pricing": pricing,
                "upstream_cost_usd": self._routing.upstream_cost_usd,
                "request_payload": self._request_payload,
            },
        )
