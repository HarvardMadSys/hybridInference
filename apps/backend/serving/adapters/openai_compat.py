"""Generic adapter for OpenAI-compatible APIs (gateways, local VLLM, etc.)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from contextlib import aclosing, nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeVar
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import aiohttp

from serving.config.app_config import config_value, on_change
from serving.config.settings import get_settings
from serving.exceptions import UpstreamStreamIdleError
from serving.http import (
    MAX_RESPONSE_BODY_BYTES,
    AsyncHTTPClient,
    UpstreamPayloadTooLarge,
    mask_sent_keys,
    stream_post_raw_validated,
    stream_post_validated,
    tries,
)
from serving.protocols.openai_chat_serializer import MATCHED_STOP_KEY
from serving.protocols.stream_codec import (
    StreamBatchStep,
    create_chat_stream_codec,
    create_openai_to_anthropic_stream_codec,
    is_stream_batch_codec_enabled,
)
from serving.protocols.structured_output import requested_format, with_instruction
from serving.protocols.text_completions import (
    CHAT_ONLY_BODY_FIELDS,
    TEXT_COMPLETION_KINDS,
    TEXT_COMPLETION_PARAM,
    TextCompletion,
    chat_chunk_from_engine,
)
from serving.servers.middleware.request_log import loggable_url
from serving.servers.sse import SSEFrameTooLarge
from serving.stream import (
    CodecBatch,
    ReusableTimeout,
    StreamChunk,
    StreamText,
    done_sentinel,
    new_completion_id,
)
from serving.utils import context as req_ctx
from serving.utils.logging import get_logger
from serving.utils.messages import (
    flatten_text_content,
    merge_leading_system_messages,
    move_tool_media,
)
from serving.utils.tokens import (
    default_output_limit,
    dispatched_output_cap,
    estimate_prompt_tokens_bounded,
    estimate_text_tokens,
)

from . import attempt_context
from .base import (
    BaseAdapter,
    UsageInfo,
    key_pool_provider_label as _key_pool_provider_label,
)
from .dispatch_watch import report_first_token, report_hidden_reasoning, report_withheld_output
from .engine_admission import SESSION_HEADER, admission_session
from .key_pool import (
    KeyPool,
    KeyPoolEmpty,
    KeyPoolExhausted,
    KeyPoolRoleRestricted,
    ReleaseOutcome,
)
from .nimbus_lease import complete_lease, engine_lease, lease_token_count
from .processors import DefaultProcessor, get_processor
from .profiles import (
    ProviderProfile,
    default_chat_path,
    drop_reasoning_only_turns,
    extract_tool_calls,
    filter_response_format,
    filter_sampling_params,
    get_stream_first_byte_timeout_seconds,
    get_stream_idle_timeout_seconds,
    get_usage_normalizer,
    normalize_messages_for_profile,
    normalize_tools_for_profile,
    supports_guided_json,
)
from .reasoning_effort import (
    EFFORT_PARAM,
    EffortContract,
    ResolvedReasoning,
    effort_contract,
    translate_effort,
)
from .upstream_limiter import (
    UpstreamSaturated,
    UpstreamSlot,
    acquire_upstream_slot,
    outcome_status,
    refusal_status,
    refusal_text,
    try_acquire_upstream_slot,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Mapping

    from llm_nimbus.server.leases import ClientLease

    from .base import ModelConfig

logger = get_logger(__name__)

_FrameT = TypeVar("_FrameT")

# Saved at import time so tests that monkeypatch AsyncHTTPClient.stream_post on
# the class (or on an adapter's http instance) transparently stay on stream_post.
_ORIG_ASYNC_HTTP_STREAM_POST = AsyncHTTPClient.stream_post

_INCOMPLETE_STREAM_ERROR = (
    "Upstream stream ended without a terminal finish_reason or [DONE] sentinel"
)

#: The body fields an OpenAI-compatible upstream reads as the output limit.
_OUTPUT_LIMIT_FIELDS = ("max_tokens", "max_completion_tokens")


def _merge_tool_call(calls: dict[int, dict[str, Any]], delta: Any) -> None:
    """Add one streamed piece of a tool call to the calls gathered so far, by index."""
    if not isinstance(delta, dict):
        return
    index = delta.get("index")
    index = index if isinstance(index, int) and not isinstance(index, bool) else 0
    call = calls.setdefault(
        index, {"id": None, "type": "function", "function": {"name": "", "arguments": ""}}
    )
    if delta.get("id"):
        call["id"] = delta["id"]
    if delta.get("type"):
        call["type"] = delta["type"]
    function = delta.get("function")
    if isinstance(function, dict):
        if isinstance(function.get("name"), str):
            call["function"]["name"] += function["name"]
        if isinstance(function.get("arguments"), str):
            call["function"]["arguments"] += function["arguments"]


class UpstreamStreamError(aiohttp.ClientError):
    """An error the upstream reported *inside* an otherwise-200 SSE stream.

    OpenAI-compatible servers -- this gateway among them -- answer a mid-stream
    failure with a ``data: {"error": {...}}`` frame and then close, emitting no
    terminal ``finish_reason`` and no ``[DONE]``. To a reader that only looks
    for terminators, that is indistinguishable from a truncated generation, so
    the adapter raised ``_INCOMPLETE_STREAM_ERROR`` -- a statusless
    ``aiohttp.ClientError`` -- and the frame's own explanation was dropped.

    A statusless exception is the problem. ``endpoint_health.record_failure``
    exempts client errors from the circuit breaker by duck-typing an HTTP
    status off the exception, so a relayed 4xx that the upstream had *already*
    excused as the caller's fault ("you've reached your concurrent request
    limit") arrived here with nothing to classify on, counted against the
    endpoint, and paged -- while the upstream itself had logged
    ``client_error_skip_breaker`` for the very same request.

    Carrying ``status`` restores that classification, and the message carries
    the upstream's own text so the caller reads the real reason instead of a
    framing complaint. ``ClientError`` is the base so the existing mid-stream
    ``except aiohttp.ClientError`` handling (key release, propagation) is
    unchanged. ``refusal`` is what the outbound limiter reads: the frame's
    message with its code and type (``upstream_limiter.refusal_text``).
    """

    def __init__(self, message: str, status: int, refusal: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.refusal = refusal or message


# vLLM ends a request it aborted -- its engine shutting down under it, say --
# with ``finish_reason: "abort"`` and whatever it had generated so far, inside
# an ordinary 200. That is a failed generation, not a finished one: raised as
# an upstream error, the router falls back and a batch item is retried instead
# of the caller receiving a truncated or empty reply as the model's answer.
_ABORTED_FINISH_REASON = "abort"
_ABORTED_ERROR = "Upstream aborted the generation before it finished"


# Used when an error frame names no usable HTTP status. Not a client error, so
# the breaker still counts it -- which is what a statusless error frame did
# before this, and the safe direction for an upstream fault we cannot classify.
_UNCLASSIFIED_STREAM_ERROR_STATUS = 502


def _stream_error_status(error: Any) -> int:
    """Extract the HTTP status an upstream error frame reports, or 502."""
    if isinstance(error, dict):
        # ``code`` is the OpenAI-compatible spelling, and it is frequently a
        # string enum ("rate_limit_exceeded") rather than a number -- only an
        # in-range int is a status. ``status`` / ``status_code`` cover the
        # servers that mirror the HTTP code under a different key.
        for key in ("code", "status", "status_code"):
            val = error.get(key)
            if isinstance(val, bool):
                continue
            if isinstance(val, int) and 100 <= val <= 599:
                return val
    return _UNCLASSIFIED_STREAM_ERROR_STATUS


def _stream_error_message(error: Any) -> str:
    """Render an upstream error frame as a single operator-readable line."""
    if isinstance(error, dict):
        msg = error.get("message")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
    if isinstance(error, str) and error.strip():
        return error.strip()
    return "Upstream reported an error mid-stream"


def _frame_has_output(choices: Any) -> bool:
    """Return whether an upstream frame's choices carry generated output.

    Text, reasoning, or any part of a tool call: what an engine sends once it has
    started answering, as opposed to a role-only delta, a finish or a usage
    frame. Read from the upstream's own frame, before a stream processor can hold
    any of it back -- the GLM and Qwen Coder processors keep an XML tool call
    until it is complete, and the MiniMax one strips a ``<think>`` block out.
    """
    if not isinstance(choices, list):
        return False
    for choice in choices:
        delta = choice.get("delta") if isinstance(choice, dict) else None
        if not isinstance(delta, dict):
            continue
        for key in ("content", "reasoning_content", "reasoning", "thinking"):
            value = delta.get(key)
            if isinstance(value, str) and value:
                return True
        if delta.get("tool_calls") or delta.get("function_call"):
            return True
    return False


def _reasoning_control(payload: Mapping[str, Any]) -> bool | None:
    """Whether a request body turns the upstream's reasoning on or off; None when it says neither.

    Read from the body as sent, the route's ``extra_body`` included:
    ``reasoning_effort`` (OpenAI and most compatible APIs) is on unless it is
    ``"none"``; a ``reasoning`` object (OpenRouter's) is on unless it says
    ``"enabled": false`` or ``"effort": "none"``, ``"exclude": true`` among
    the ways to say on; a ``thinking`` object is on unless its ``type`` is
    ``"disabled"``. A control that turns reasoning on wins over one that turns
    it off.
    """
    said_off = False
    effort = payload.get(EFFORT_PARAM)
    if isinstance(effort, str):
        if effort.strip().lower() != "none":
            return True
        said_off = True
    reasoning = payload.get("reasoning")
    if isinstance(reasoning, dict):
        effort = reasoning.get("effort")
        if reasoning.get("enabled") is False or (
            isinstance(effort, str) and effort.strip().lower() == "none"
        ):
            said_off = True
        else:
            return True
    thinking = payload.get("thinking")
    if isinstance(thinking, dict):
        kind = thinking.get("type")
        if isinstance(kind, str) and kind.strip().lower() == "disabled":
            said_off = True
        else:
            return True
    return False if said_off else None


def asks_for_reasoning(payload: Mapping[str, Any], *, by_default: bool = False) -> bool:
    """Whether the upstream reasons for a request body as sent (:func:`_reasoning_control`).

    A body that says neither leaves it to the route: *by_default* is a route's
    ``hides_reasoning``, an upstream that reasons unless told not to.
    """
    control = _reasoning_control(payload)
    return by_default if control is None else control


# Total timeout (seconds) for a non-streaming upstream completion POST. The old
# 120s cap killed long-but-healthy generations (reasoning models, large
# max_tokens) with a generic 502 even while the upstream was still producing.
# A non-streaming response arrives as one body at the end, so an idle/sock_read
# timeout can't distinguish "still generating" from "hung" -- only a generous
# total bound works. A persistent timeout still rotates onto another key, so
# raising the ceiling doesn't weaken failover. Override with
# UPSTREAM_COMPLETION_TIMEOUT_S for slow local backends. Streaming requests are
# unaffected (they set their own timeout).
_DEFAULT_COMPLETION_TIMEOUT_S = 600.0
_COMPLETION_TIMEOUT_S = _DEFAULT_COMPLETION_TIMEOUT_S
_COMPLETION_TIMEOUT = aiohttp.ClientTimeout(total=_DEFAULT_COMPLETION_TIMEOUT_S)


def _load_completion_timeout() -> None:
    """Read ``UPSTREAM_COMPLETION_TIMEOUT_S``, falling back to the default on bad input."""
    global _COMPLETION_TIMEOUT_S
    raw = config_value("UPSTREAM_COMPLETION_TIMEOUT_S")
    try:
        _COMPLETION_TIMEOUT_S = _DEFAULT_COMPLETION_TIMEOUT_S if raw is None else float(raw)
    except ValueError:
        logger.warning(
            "Invalid UPSTREAM_COMPLETION_TIMEOUT_S=%r; falling back to %.0fs",
            raw,
            _DEFAULT_COMPLETION_TIMEOUT_S,
        )
        _COMPLETION_TIMEOUT_S = _DEFAULT_COMPLETION_TIMEOUT_S


_load_completion_timeout()
on_change(_load_completion_timeout)


def completion_timeout_s() -> float:
    """Return the current non-streaming completion timeout, in seconds.

    Other adapters call this rather than importing ``_COMPLETION_TIMEOUT_S``: an
    imported name keeps the value it had at import, before the configuration
    loaded and through every later change.
    """
    return _COMPLETION_TIMEOUT_S


#: The response bytes an embeddings request may bring back per input: one
#: vector of 8,192 dimensions written as JSON floats (about 200 KB) and the
#: object around it. Floats come back at most about 24 bytes each.
EMBEDDING_RESPONSE_BYTES_PER_INPUT = 256 * 1024
#: ... and once per response, for the list's own fields (``model``, ``usage``).
_EMBEDDING_RESPONSE_BASE_BYTES = 64 * 1024


def embeddings_response_limit(input_data: str | list[str]) -> int:
    """Return the most response bytes read for an embeddings request of *input_data*.

    An embeddings response is one vector per input, so its size follows from
    the request: a few inputs cannot make the gateway read and decode hundreds
    of MiB. Never more than the limit on any response body.
    """
    count = len(input_data) if isinstance(input_data, list) else 1
    return min(
        MAX_RESPONSE_BODY_BYTES,
        _EMBEDDING_RESPONSE_BASE_BYTES + count * EMBEDDING_RESPONSE_BYTES_PER_INPUT,
    )


async def _prime_raw_sse_bytes(stream_iter: AsyncIterator[bytes]) -> bytes:
    r"""Pull raw upstream SSE chunks until at least one complete ``data:`` frame arrives.

    Leading SSE comments (``: ping\n\n``) emitted during prefill do not commit
    the stream or start the post-first-frame idle timer. Matches ``stream_post``:
    EOF before any ``data:`` frame raises ``StopAsyncIteration``, and an
    oversized comment or frame raises ``UpstreamPayloadTooLarge``.
    """
    from serving.protocols.msgspec_stream_codec import _FastBytesSSEParser

    probe = _FastBytesSSEParser()
    parts: list[bytes] = []
    while True:
        try:
            chunk = await stream_iter.__anext__()
        except StopAsyncIteration:
            if not parts:
                raise
            try:
                if probe.flush():
                    return parts[0] if len(parts) == 1 else b"".join(parts)
            except SSEFrameTooLarge as exc:
                raise UpstreamPayloadTooLarge(str(exc)) from exc
            raise
        if not chunk:
            continue
        parts.append(chunk)
        try:
            payloads = probe.feed(chunk)
        except SSEFrameTooLarge as exc:
            raise UpstreamPayloadTooLarge(str(exc)) from exc
        if payloads:
            return parts[0] if len(parts) == 1 else b"".join(parts)


async def _iter_with_idle_timeout(
    source: AsyncIterator[_FrameT],
    idle_timeout: float | None,
    *,
    endpoint_id: str | None = None,
    frames_already_seen: int = 0,
) -> AsyncIterator[_FrameT]:
    """Re-yield ``source``, raising if it goes quiet for ``idle_timeout`` seconds.

    The caller has already pulled the first frame out of ``source`` (that is what
    commits the key lease), so every gap this measures is an *inter-chunk* gap.
    Prefill is over by the time the first frame lands, which is precisely why a
    budget this tight is safe here and would not be safe on the socket.

    The clock runs only while awaiting the upstream. A consumer that stops
    pulling -- a slow client, backpressure -- suspends this generator at the
    ``yield``, outside the timed await, so a slow *reader* can never be mistaken
    for a silent *writer*.

    ``ReusableTimeout`` cancels the pending ``__anext__`` on expiry, which throws
    ``CancelledError`` into ``stream_post`` at its read and unwinds its
    ``__aexit__`` -- so the wedged connection is torn down rather than left
    hanging on a backend that will never answer. A cancellation arriving from
    *outside* (client disconnect) is a ``BaseException`` that propagates through
    this generator untouched and is never converted into an upstream fault.
    """
    if idle_timeout is None:
        async for item in source:
            yield item
        return

    frames = frames_already_seen
    timer = ReusableTimeout()
    next_item = source.__anext__
    try:
        while True:
            try:
                with timer.arm(idle_timeout):
                    item = await next_item()
            except StopAsyncIteration:
                return
            except TimeoutError as exc:
                raise UpstreamStreamIdleError(
                    idle_timeout, endpoint_id=endpoint_id, frames=frames
                ) from exc
            frames += 1
            yield item
    finally:
        timer.close()


async def idle_bounded(
    source: AsyncIterator[_FrameT], config: ModelConfig
) -> AsyncIterator[_FrameT]:
    """Re-yield ``source`` under ``STREAM_IDLE_TIMEOUT_SECONDS``, its first frame untimed.

    For the adapters that open their stream and read it in one loop: the wait
    for the first frame is prefill, which :func:`_iter_with_idle_timeout` must
    not measure.
    """
    async for first in source:
        yield first
        break
    async for item in _iter_with_idle_timeout(
        source,
        get_stream_idle_timeout_seconds(),
        endpoint_id=getattr(config, "endpoint_id", None) or config.provider,
        frames_already_seen=1,
    ):
        yield item


def _normalize_text_content(content: Any) -> Any:
    """Normalize structured content blocks into plain text when needed."""
    # Anything that is not a block mapping or a block list is already what the
    # upstream expects (a plain string, or a scalar the schema let through) and
    # is returned as-is rather than stringified. A bare block mapping not
    # wrapped in a list is still valid per the permissive `content: Any`
    # schema, so it flattens too.
    if not isinstance(content, dict | list):
        return content
    return flatten_text_content(content)


def _without_media_ids(content: Any) -> Any:
    """Return *content* without the ``uuid`` of its parts, as a copy where one has it.

    vLLM takes it for the name of the picture, sound or video in its media
    cache, which all callers of the engine share. Without it the engine names
    each by its content.
    """
    if isinstance(content, list):
        return [_without_media_ids(part) if isinstance(part, dict) else part for part in content]
    if isinstance(content, dict) and "uuid" in content:
        return {key: value for key, value in content.items() if key != "uuid"}
    return content


def _repaired_tool_arguments(raw: Any) -> str | None:
    """Return a replacement for a tool call's ``arguments``, or None to keep it.

    ``function.arguments`` must be a string holding a JSON *object*. sglang and
    vLLM enforce that on every historical assistant tool call in the request,
    not just the newest one, and reject the whole turn with a 400
    (``Assistant tool call function.arguments must be valid JSON.`` or
    ``... must be a JSON object.``). Because clients replay the transcript, a
    single malformed call poisons that conversation permanently: every later
    turn resends it and fails the same way. Three broken shapes were observed
    in production -- a truncated ``"{"``, a fragment missing its leading brace,
    and an empty string -- all of them produced by a client-side streaming
    tool-call parser, none of them repairable into the arguments the model
    originally meant.

    So normalize rather than validate: anything that does not decode to an
    object becomes ``"{}"``. The substitution only ever turns a guaranteed 400
    into a request the upstream accepts -- every input that would have
    succeeded (a JSON object string) is handed back untouched, by identity, so
    the caller can tell a repair happened. A ``dict`` is re-encoded rather than
    discarded: it is not the shape the OpenAI schema asks for, but several
    clients send the decoded object and its content is intact — unless it will
    not encode to JSON, which puts it back with every other unusable shape.

    This mirrors what the gateway's other ingresses already do --
    ``anthropic_translator._normalize_tool_input``, ``claude_format`` and
    ``gemini`` all coerce a malformed tool input to an empty object. The
    ``/v1/messages`` surface is structurally immune because it re-serializes
    through ``json.dumps``; ``/v1/chat/completions`` forwards the client's
    string verbatim and so needs this.
    """
    if isinstance(raw, dict):
        try:
            # allow_nan=False: `json.loads` accepts the non-standard NaN and
            # Infinity literals, so a decoded object can hold a float that the
            # default `dumps` re-emits bare -- not JSON, and rejected by the
            # very upstream check this function exists to satisfy.
            return json.dumps(raw, allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            return "{}"
    try:
        # Non-strings and blank strings never reach `json.loads`: the guard
        # sends them straight to `parsed = None` to be repaired. The catch
        # covers what parsing a real string can still throw -- malformed JSON,
        # and RecursionError from a deeply nested argument string, which a
        # client can reach in a few kilobytes because the request body's own
        # parse saw `arguments` as an opaque string and never decoded its
        # contents. An integer of more than 4,300 digits, which Python does not
        # convert, raises a plain ValueError. TypeError is belt and braces for
        # a non-str slipping past the guard.
        parsed = json.loads(raw) if isinstance(raw, str) and raw.strip() else None
    except (ValueError, TypeError, RecursionError):
        parsed = None
    return None if isinstance(parsed, dict) else "{}"


def _sanitize_tool_call_arguments(
    messages: list[dict[str, Any]], *, endpoint_id: str
) -> list[dict[str, Any]]:
    """Repair malformed ``tool_calls[*].function.arguments`` copy-on-write.

    Copy-on-write is load-bearing, not stylistic: the list handed in is the
    router's ``self._messages``, which is written verbatim to
    ``api_logs.prompt`` and re-read on every fallback attempt. Mutating it
    would rewrite the request log to something the client never sent and change
    what the next route in the fallback chain sees. Only the messages and tool
    calls that actually needed a repair are rebuilt; a well-formed list is
    handed back as the same object, like the system-ordering pass above it.

    Every unexpected shape (``tool_calls`` absent, None, or not a list; an
    entry that is not a mapping or carries no ``function``) is skipped rather
    than raised on -- this sits on the request path for every model, so it must
    never be the thing that fails a turn.
    """
    repaired_messages: list[dict[str, Any]] | None = None

    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        tool_calls = message.get("tool_calls")
        if not isinstance(tool_calls, list):
            continue

        repaired_calls: list[Any] | None = None
        for call_index, tool_call in enumerate(tool_calls):
            if not isinstance(tool_call, dict):
                continue
            function = tool_call.get("function")
            if not isinstance(function, dict):
                continue
            raw = function.get("arguments")
            repaired = _repaired_tool_arguments(raw)
            if repaired is None:
                continue

            if repaired_calls is None:
                repaired_calls = list(tool_calls)
            repaired_calls[call_index] = {
                **tool_call,
                "function": {**function, "arguments": repaired},
            }
            # The producer-side bug outlives the consumer-side symptom: once
            # the 400s stop, this line is the only remaining evidence that a
            # client is still emitting unparseable tool calls. The argument
            # text itself is user data and is never logged -- the id and the
            # function name are enough to find the conversation.
            logger.warning(
                "tool_call_arguments_repaired",
                extra={
                    "event": "tool_call_arguments_repaired",
                    "tool_call_id": tool_call.get("id"),
                    # Not "name": logging refuses an `extra` key that collides
                    # with a LogRecord attribute, and LogRecord.name is the
                    # logger's own name.
                    "tool_name": function.get("name"),
                    "endpoint_id": endpoint_id,
                },
            )

        if repaired_calls is None:
            continue
        if repaired_messages is None:
            repaired_messages = list(messages)
        repaired_messages[index] = {**message, "tool_calls": repaired_calls}

    return messages if repaired_messages is None else repaired_messages


def _caller_role() -> str | None:
    """Return the requesting user's role, or None for an unrestricted caller.

    Set by the API-key auth dependency on the request context. Absent for
    internal callers with no user identity (health probes, warmups, the admin
    playground), which the key pool treats as unrestricted — a reserved key is
    kept away from lower *tiers*, not from the gateway's own machinery.
    """
    from serving.utils import context as req_ctx

    role = req_ctx.get().get(req_ctx.USER_ROLE)
    return role if isinstance(role, str) and role else None


#: Sent with a batch item's attempt to an on-demand route: ``1`` while other items
#: of its model were queued when it was claimed, ``0`` when it was among the last.
#: The proxy in front of an on-demand GPU job reads it to stop the job once the
#: model's batch work has run out. Never sent to another route, nor for a request
#: that is not a batch item.
BATCH_QUEUED_HEADER = "X-FI-Batch-Queued"


def _batch_more_queued() -> bool | None:
    """The current batch attempt's ``req_ctx.BATCH_MORE_QUEUED``, or None outside one."""
    from serving.utils import context as req_ctx

    value = req_ctx.get().get(req_ctx.BATCH_MORE_QUEUED)
    return value if isinstance(value, bool) else None


def _pool_affinity_key() -> str | None:
    """Return the caller identity the key pool binds an upstream key to.

    Prefers ``affinity_key`` — the per-caller value every request surface
    publishes (the API-key hash when authenticated, an IP bucket otherwise).
    An explicit ``None`` means the producer knows caller provenance is
    unresolved and requests non-sticky pool selection. Missing context retains
    the ``auth_key_hash`` fallback, with ``_anon`` as the last resort for
    internal traffic such as health probes and warmups.
    """
    from serving.utils import context as req_ctx

    ctx = req_ctx.get()
    if "affinity_key" in ctx:
        return ctx["affinity_key"]
    return ctx.get("auth_key_hash") or "_anon"


def _let_go_of_request(replaced: list[BaseException]) -> None:
    """Drop the tracebacks of errors that a request no longer ends with.

    The HTTP library keeps the error of a connection it could not open, and its
    traceback would keep the request.
    """
    from routing.routers import drop_tracebacks

    drop_tracebacks(replaced)


def unpack_first_choice(
    response: dict[str, Any], provider: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return ``(choice, message)`` from a non-streaming completion body.

    A 200 does not guarantee a completion. OpenAI-compatible servers answer 200
    with ``choices: []`` when an input content filter trips (Azure-style
    deployments do this, and so do several self-hosted servers), and some return
    200 carrying only an in-band ``error`` object when the upstream they proxy to
    failed after their own request succeeded. Indexing straight into
    ``choices[0]["message"]`` turns those into an IndexError or KeyError raised
    from inside the parser -- which the router does treat as a failure and does
    fall back on, but which reaches the operator as "list index out of range"
    with no provider, no status and no upstream text.

    Raising a described error instead keeps the fallback behavior and makes the
    log say what the upstream actually did. The streaming paths already use the
    ``chunk.get("choices") or []`` form; this is the non-streaming counterpart.

    Args:
        response: Decoded JSON body from the upstream completion call.
        provider: Provider label, for the message only.

    Returns:
        The first choice and its message object.

    Raises:
        ValueError: The body carries no usable choice.
    """
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices:
        upstream_error = response.get("error")
        detail = f": {upstream_error}" if upstream_error else ""
        raise ValueError(
            f"{provider} returned a 200 with no choices{detail} (keys: {sorted(response)})"
        )
    choice = choices[0]
    if not isinstance(choice, dict):
        raise ValueError(f"{provider} returned a non-object choice: {type(choice).__name__}")
    message = choice.get("message")
    if not isinstance(message, dict):
        # A bare `text` choice is the legacy completions shape; accept it rather
        # than failing a response that does carry content.
        text = choice.get("text")
        if isinstance(text, str):
            return choice, {"content": text}
        raise ValueError(f"{provider} returned a choice with no message object")
    return choice, message


def _matched_stop(choice: Any) -> str | None:
    """Return the stop string a local engine says ended this choice, if any.

    OpenAI's ``finish_reason: "stop"`` covers both a finished turn and a matched
    stop string. vLLM tells them apart with ``stop_reason`` on the choice, SGLang
    with ``matched_stop``. Either may instead hold the id of a stop token, which
    is an ordinary end of turn.
    """
    if not isinstance(choice, dict):
        return None
    for key in ("stop_reason", "matched_stop"):
        value = choice.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def extract_reasoning_text(message_or_delta: Mapping[str, Any]) -> str | None:
    """Return the first non-empty reasoning string from a message or delta dict.

    OpenAI-compatible upstreams disagree on the field name for chain-of-thought
    output: DeepSeek, SGLang and llama-server emit ``reasoning_content``;
    OpenRouter, Ollama and current vLLM releases emit ``reasoning``; and several
    providers emit ``thinking``. Non-string values
    (such as structured reasoning arrays/objects) are ignored so callers always
    receive ``str | None``.
    """
    for key in ("reasoning_content", "reasoning", "thinking"):
        value = message_or_delta.get(key)
        if isinstance(value, str) and value:
            return value
    return None


@dataclass(frozen=True, slots=True)
class _OwnedKeyLease:
    """Pairs a leased key entry, and its key, with the ``KeyPool`` instance that issued it."""

    pool: KeyPool
    lease: Any
    api_key: str


class OpenAICompatAdapter(BaseAdapter):
    """Generic adapter for OpenAI-compatible APIs.

    Works with:
    - API gateways (Chutes, Featherless, OpenRouter)
    - Local deployments (VLLM, sglang)
    - Any OpenAI-compatible service

    Configuration is fully driven by ModelConfig fields.
    Optional overrides are applied when present on the config:
    - chat_path (default: /v1/chat/completions)
    - auth_header_name (default: Authorization)
    - auth_format (default: Bearer {api_key})
    - extra_headers / extra_query (dict[str,str])
    """

    #: ``_apply_supported_passthrough_params`` forwards it, translated on a
    #: route with a ``reasoning_effort_map``.
    forwards_reasoning_effort = True
    #: ``_apply_supported_passthrough_params`` forwards it.
    forwards_logprob_token_ids = True

    @property
    def serves_text_completions(self) -> bool:
        """A vLLM or SGLang engine serves ``/v1/completions``, unless an admission process answers for it.

        The engines implement OpenAI's completions path beside their chat path.
        An admission process (Nimbus) admits chat streams only.
        """
        return self.registered_kind in TEXT_COMPLETION_KINDS and self.config.admission is None

    def __init__(self, config):
        super().__init__(config)

        # Multi-key API rotation pool (None when single api_key is configured).
        # For RouteWise, this is intentionally modeled as one aggregate
        # endpoint candidate. Per-key scarcity must be represented by separate
        # route entries, not hidden behind this adapter-level pool.
        self._key_pool: KeyPool | None = None
        self._key_pool_provider_label = _key_pool_provider_label(config)
        if config.api_keys:
            self._key_pool = KeyPool(
                keys=list(config.api_keys),
                provider_label=self._key_pool_provider_label,
            )

        # The address may carry a login (user:password@), which no log line shows.
        logger.info(
            f"[OpenAICompat] Initialized for {config.id} at {loggable_url(config.base_url)}"
        )

        # Store model ID for per-request processor creation (avoids shared mutable state)
        self._processor_model_id = config.provider_model_id or config.id
        self._processor_override = config.processor
        processor_name = get_processor(
            self._processor_model_id, override=self._processor_override
        ).__class__.__name__
        logger.debug(f"[OpenAICompat] Processor type: {processor_name}")

        # Provider profile for usage extraction (e.g. DeepSeek cache hit/miss semantics)
        profile_str = getattr(config, "provider_profile", None)
        try:
            self._usage_profile = (
                ProviderProfile(profile_str) if profile_str else ProviderProfile.DEFAULT
            )
        except ValueError:
            self._usage_profile = ProviderProfile.DEFAULT
        # Route-level statement that a null details block from this endpoint is
        # a reported cache miss rather than "no cache reporting at all".
        self._usage_normalizer = get_usage_normalizer(
            self._usage_profile,
            null_cache_details_means_miss=bool(
                getattr(config, "null_cache_details_means_miss", False)
            ),
        )

    def _no_usable_key_error(
        self,
        provider: str,
        role: str | None,
        *,
        pool: KeyPool | None = None,
        sent: bool = False,
    ) -> KeyPoolExhausted:
        """Build the "no key for this caller" error, typed by cause.

        Raise it as it is returned: a local that kept it would keep the request too
        (see ``serving.http.tries``). ``sent`` says that another key was already used.

        Must classify the same way ``KeyPool.acquire`` does, because the surfaces
        and the health logs tell the errors apart. A pool holding no key at all
        (or no pool) is ``KeyPoolEmpty`` whatever the caller's role: nothing is
        configured to send, and the surfaces answer 503 for it rather than 429.
        Otherwise the question is "could this pool serve an unrestricted caller
        right now": ``acquire`` asks its cooldown-aware selector, so asking the
        cooldown-blind ``size`` here would mislabel the case where every key is
        muted (an endpoint problem) as a tier problem.
        """
        target_pool = pool if pool is not None else self._key_pool
        error: KeyPoolExhausted
        if target_pool is None or target_pool.size() <= 0:
            error = KeyPoolEmpty.for_provider(provider)
        else:
            message = (
                f"No active API keys for provider {provider!r} available to "
                f"role={role or 'unrestricted'}"
            )
            if role is not None and target_pool.can_serve_role(None, caller=req_ctx.caller()):
                error = KeyPoolRoleRestricted(message)
            else:
                error = KeyPoolExhausted(message)
        if not sent:
            error.uncharged_policy_refusal = True  # type: ignore[attr-defined]
        return error

    def has_capacity_for_role(self, role: str | None) -> bool:
        """Whether this adapter can serve *role* right now.

        Used by surfaces that pick one adapter up front instead of walking the
        router's fallback chain (``/v1/messages``), so tier reservation cannot
        turn an otherwise routable request into a hard failure. A pool-less
        single-``api_key`` adapter carries no reservation and always qualifies.

        Cooldown counts here, unlike in the rotation-bounding ``size`` checks: the
        caller commits to this adapter and has nowhere to rotate, so an adapter
        whose only key for this tier is muted must not be preselected while another
        adapter can serve. Free callers made that newly reachable — a muted shared
        key alongside a healthy reserved one is a pool that ``size`` calls usable
        and ``acquire`` does not.
        """
        pool = self._key_pool
        if pool is None:
            return True
        return pool.can_serve_role(role, caller=req_ctx.caller())

    def ensure_key_pool(self) -> KeyPool | None:
        """Create a pool from the adapter's static keys if it has none yet.

        Used to enforce env-key tombstones even when no runtime key is present:
        a single-``api_key`` adapter otherwise serves ``config.api_key`` via the
        legacy path, bypassing tombstones. Returns the pool (existing or new),
        or None when there is no static key to seed.
        """
        if self._key_pool is not None:
            return self._key_pool
        seed: list[str] = []
        if self.config.api_keys:
            seed.extend(k.strip() for k in self.config.api_keys if isinstance(k, str) and k.strip())
        static = self.config.api_key
        if isinstance(static, str) and static.strip() and static.strip() not in seed:
            seed.append(static.strip())
        if not seed:
            return None
        self._key_pool = KeyPool(keys=seed, provider_label=self._key_pool_provider_label)
        return self._key_pool

    def add_runtime_key(self, key: str) -> bool:
        """Attach a runtime-managed API key, creating the pool if needed.

        Single-key adapters are constructed without a ``KeyPool`` (the legacy
        fast path in ``_post_with_pool``/``_stream_with_pool``). When an admin
        adds a key at runtime (provider-keys dashboard) we lazily promote the
        adapter to a pool seeded with the original static ``api_key`` so both
        the env-configured key and the new key keep serving traffic. The
        request path reads ``self._key_pool`` per request, so the promotion is
        picked up without a restart.

        Keys land untiered: ``dynamic_keys`` owns tier reservations and sweeps the
        pool right after attaching, so a tier written here would only be a second
        writer racing that one.

        Returns True once the key is attached (always, for pool-capable
        adapters).
        """
        normalized = key.strip() if isinstance(key, str) else ""
        if not normalized:
            return False
        if self._key_pool is None:
            seed: list[str] = []
            static = self.config.api_key
            if isinstance(static, str) and static.strip():
                seed.append(static.strip())
            if normalized not in seed:
                seed.append(normalized)
            self._key_pool = KeyPool(keys=seed, provider_label=self._key_pool_provider_label)
            return True
        self._key_pool.add_key(normalized)
        return True

    def _resolve_effort(self, params: dict[str, Any]) -> tuple[EffortContract, Any]:
        """This request's effort contract, and on a mapped route the value to send.

        Raises:
            ReasoningEffortRefused: A mapped route was asked for a level it does
                not declare (400), before any I/O.
        """
        resolved = params.get("_resolved_reasoning")
        if isinstance(resolved, ResolvedReasoning):
            eid = self.config.endpoint_id or self.config.provider
            contract = resolved.bindings[eid].contract
            return contract, translate_effort(contract, resolved.level)
        contract = effort_contract(self.config)
        requested = params.get(EFFORT_PARAM)
        if not contract.mapped or requested is None:
            return contract, None
        return contract, translate_effort(contract, requested)

    def _apply_supported_passthrough_params(
        self,
        payload: dict[str, Any],
        params: dict[str, Any],
        *,
        effort: tuple[EffortContract, Any] | None = None,
    ) -> None:
        """Forward OpenAI-like params that do not need special normalization.

        ``effort`` is :meth:`_resolve_effort`'s answer for this request, read
        before its first await; resolved here when not given.
        """
        contract, upstream_value = effort if effort is not None else self._resolve_effort(params)
        resolved = params.get("_resolved_reasoning")
        if isinstance(resolved, ResolvedReasoning):
            # extra_body is shared across requests. Never mutate its nested template.
            for key in (EFFORT_PARAM, "thinking", "reasoning"):
                payload.pop(key, None)
            raw_template = payload.pop("chat_template_kwargs", None)
            template = dict(raw_template) if isinstance(raw_template, dict) else {}
            template.pop("thinking", None)
            template.pop("enable_thinking", None)
            binding = resolved.bindings[self.config.endpoint_id or self.config.provider]
            mode = binding.off_mode if resolved.level == "none" else "effort_none"
            if mode == "thinking_disabled":
                payload["thinking"] = {"type": "disabled"}
            elif mode == "reasoning_disabled":
                payload["reasoning"] = {"enabled": False}
            elif mode in ("template_thinking_false", "template_enable_thinking_false"):
                template["thinking" if mode == "template_thinking_false" else "enable_thinking"] = (
                    False
                )
            else:
                payload[EFFORT_PARAM] = upstream_value
            if template:
                payload["chat_template_kwargs"] = template

        # A switch-off can arrive as a thinking control even when this leaf
        # expresses it as an effort. Use this attempt's frozen contract only.
        off_as_effort = (
            params.get("thinking") == {"type": "disabled"}
            and EFFORT_PARAM not in params
            and "none" in (contract.levels or ())
        )
        if off_as_effort:
            payload[EFFORT_PARAM] = translate_effort(contract, "none")
        elif (
            params.get(EFFORT_PARAM) == "none"
            and not contract.forwards
            and "thinking" in self.config.supported_params
        ):
            payload["thinking"] = {"type": "disabled"}
        passthrough_params = (
            "top_k",
            "min_p",
            "frequency_penalty",
            "presence_penalty",
            # Self-hosted vLLM/sglang return them; most hosted APIs do not, so
            # only models whose supported_params declare them send them.
            # logprob_token_ids is vLLM's alone, and a chat request that
            # carries it never reaches a route that would drop it here
            # (serving.adapters.base.logprob_token_ids_refusal).
            "logprobs",
            "top_logprobs",
            "logprob_token_ids",
            "reasoning_effort",
            "thinking",
            "tool_stream",
            # The Anthropic translator spells tool_choice's
            # disable_parallel_tool_use as this top-level switch (issue #876
            # P3). Like reasoning_effort it only travels for models whose
            # supported_params declare it: a provider that rejects the field
            # must not start seeing it.
            "parallel_tool_calls",
        )
        for name in passthrough_params:
            if isinstance(resolved, ResolvedReasoning) and name in (EFFORT_PARAM, "thinking"):
                continue
            if name == EFFORT_PARAM and contract.mapped:
                # A mapped route forwards the parameter on its own declaration,
                # translated once, here, on the adapter about to send it.
                # ``params`` keeps the public value, so a retry or another route
                # never sees a translated one.
                if upstream_value is not None:
                    payload[name] = upstream_value
                continue
            if name in params and name in self.config.supported_params:
                if name == "thinking" and off_as_effort:
                    continue
                if name == "parallel_tool_calls" and not payload.get("tools"):
                    continue
                payload[name] = params[name]

    def _prepare_messages(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Normalize request messages for OpenAI-compatible upstreams.

        System-message ordering is normalized for every profile, not just
        strict ones. sglang and vLLM — the local inference servers this
        gateway is built around — reject a list with more than one ``system``
        message, or one that is not first, with a 400 (``System message must
        be at the beginning``), so the whole turn fails rather than degrading.
        Both shapes reach here unrewritten: the northbound Anthropic surface
        moves an inline system message out of the list
        (``anthropic_translator.normalize_inline_system``), but a client
        posting straight to ``/v1/chat/completions`` can send several system
        messages, or leave one mid-transcript when it re-sends a transcript.

        Collapsing them here rather than at the northbound schema covers
        every inbound surface at once, and keeps the logged prompt as the
        client sent it — bar a request that used ``developer``, which
        :class:`~serving.schemas.ChatCompletionRequest` has to fold before
        logging to relabel the role. It also puts this path in line with the
        gateway's other
        adapters, which already hoist: ``claude`` gathers system text from
        anywhere in the list into the Anthropic top-level ``system`` field,
        and ``gemini`` into ``systemInstruction``. The ordering pass is a
        no-op on a list already in the accepted shape — it hands back the
        argument itself, no copy — while the profile normalization and
        per-message cleaning below apply as they always have.

        Media a tool returned are moved out of its ``role: "tool"`` message,
        which holds text only, into the user message after the run of tool
        messages (:func:`~serving.utils.messages.move_tool_media`). Otherwise
        an image-capable route forwarded the image part inside the tool
        message, where OpenAI refuses it and other upstreams refuse or drop it.

        Historical tool-call ``arguments`` are repaired for the same reason and
        on the same terms — see :func:`_sanitize_tool_call_arguments`. This
        method is the single chokepoint both :meth:`chat_completion` and
        :meth:`stream_chat_completion` build their payload through, and
        ``OpenRouterAdapter`` inherits all three, so every OpenAI-compatible
        route is covered by the one call.
        """
        messages = merge_leading_system_messages(messages)
        messages = move_tool_media(messages)
        messages = normalize_messages_for_profile(self._usage_profile, messages)
        messages = drop_reasoning_only_turns(self._get_model_identifier(), messages)
        messages = _sanitize_tool_call_arguments(
            messages,
            endpoint_id=getattr(self.config, "endpoint_id", None) or self.config.provider,
        )
        return [self._clean_message(msg) for msg in messages]

    def _refuse_long_cache_lifetime(
        self,
        messages: list[dict[str, Any]],
        cleaned: list[dict[str, Any]],
        params: dict[str, Any],
    ) -> None:
        """Refuse a cache marker this request would send with a ``ttl`` no price covers.

        ``input_cache_writes`` is the price of a five-minute write, whichever
        API asked for it, so the rule is the one ``/v1/messages`` applies.

        Raises:
            ServerToolRefused: A marker in the *cleaned* messages or the tools
                asks for another lifetime (400), before any I/O.
        """
        # Imported here: that module imports this one.
        from .anthropic import refuse_long_chat_cache_lifetime

        tools = params.get("tools") if self.config.supports_tools else None
        refuse_long_chat_cache_lifetime(
            {"messages": cleaned, "tools": tools}, {"messages": messages, "tools": tools}
        )

    def _normalize_tools(self, tools: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
        """Normalize tool definitions for the active provider profile."""
        return normalize_tools_for_profile(self._usage_profile, tools)

    def _build_stream_timeout(self) -> aiohttp.ClientTimeout | None:
        """Return the socket-level streaming timeout, if one is configured.

        ``sock_read`` is a *byte-anchored* clock: aiohttp restarts it on every
        read, including the one that waits out prefill for the first token. It
        therefore cannot express "give the first token as long as it needs, but
        not the tenth" -- so only the first-byte budget goes here (unbounded by
        default), and the mid-stream idle budget is enforced per frame in
        ``_iter_with_idle_timeout`` where the two can be told apart.
        """
        first_byte_timeout = get_stream_first_byte_timeout_seconds()
        if first_byte_timeout is None:
            return None
        return aiohttp.ClientTimeout(total=None, sock_read=first_byte_timeout)

    def _format_passthrough_chunk(self, processed_chunk: dict[str, Any]) -> dict[str, Any]:
        """Forward an upstream delta while normalizing model/role fields.

        Its ``finish_reason`` and ``usage`` are left to the final chunk, which
        carries both: a client that stops at the first finish would miss what
        follows, and the raw usage block names what the upstream charged.
        """
        chunk_copy = dict(processed_chunk)
        chunk_copy["model"] = self.config.id
        chunk_copy.pop("usage", None)

        choices = list(chunk_copy.get("choices") or [])
        if choices:
            choice = dict(choices[0])
            delta = dict(choice.get("delta") or {})
            # The router emits the initial role chunk, so avoid duplicating it here.
            delta.pop("role", None)
            choice["delta"] = delta
            choice["finish_reason"] = None
            choices[0] = choice
            chunk_copy["choices"] = choices

        return chunk_copy

    def _clean_message(self, message: dict[str, Any]) -> dict[str, Any]:
        """Remove None values and normalize text content for API compatibility.

        Structured content (lists of text/image/audio blocks) is forwarded as
        it is, bar the parts' ids (:func:`_without_media_ids`), when the model
        declares any non-text input modality. For text-only models the blocks
        are flattened to a plain string so that upstreams which only accept
        string content don't 400. Block types the model cannot handle are
        rejected earlier by the router pre-flight, so anything reaching here
        is safe to pass through.
        """
        cleaned = {k: v for k, v in message.items() if v is not None}
        modalities = self.config.input_modalities or ["text"]
        supports_structured_content = any(m != "text" for m in modalities)
        if "content" in cleaned:
            if supports_structured_content:
                cleaned["content"] = _without_media_ids(cleaned["content"])
            else:
                cleaned["content"] = _normalize_text_content(cleaned["content"])
        return cleaned

    def _build_headers(self, api_key_override: str | None = None) -> dict[str, str]:
        """Build HTTP headers for request.

        Args:
            api_key_override: when set (multi-key flow), use this key instead
                of ``self.config.api_key``.
        """
        headers = {"Content-Type": "application/json"}
        raw = api_key_override if api_key_override is not None else self.config.api_key
        api_key = raw.strip() if isinstance(raw, str) else raw

        # Add standard OpenAI authentication
        if api_key and getattr(self.config, "use_bearer_auth", True):
            headers["Authorization"] = f"Bearer {api_key}"

        # Custom header formatting (if provided)
        auth_name = getattr(self.config, "auth_header_name", None)
        auth_format = getattr(self.config, "auth_format", None)
        if auth_name and auth_format and api_key:
            headers[auth_name] = auth_format.format(api_key=api_key)

        # Merge any extra headers
        extra_headers = getattr(self.config, "extra_headers", None)
        if isinstance(extra_headers, dict):
            headers.update(extra_headers)

        if self.config.admission == "nimbus" and (session := admission_session()):
            headers[SESSION_HEADER] = session
        if self.config.on_demand and (queued := _batch_more_queued()) is not None:
            headers[BATCH_QUEUED_HEADER] = "1" if queued else "0"
        return headers

    def _request_headers(self, messages: list[dict[str, Any]]) -> dict[str, str]:
        """Return the headers this one request needs beyond :meth:`_build_headers`.

        Hook for subclasses, called with the client's messages. A key rotation
        sends the same headers again with the next key.
        """
        return {}

    async def _acquire_upstream_slot(self, api_key: str | None) -> UpstreamSlot:
        """Take an outbound concurrency slot for the key this request will use.

        Buckets are per (provider label, key), so a pooled adapter must pass the
        key it just leased rather than the route's configured one — sibling keys
        are usually separate accounts with separate allowances. Self-hosted
        engines instead use engine admission when a router requests a hold
        (see ``upstream_limiter.is_local_endpoint``).

        Raises:
            UpstreamSaturated: no slot came free within the acquire timeout.
        """
        return await acquire_upstream_slot(
            self._key_pool_provider_label,
            api_key,
            base_url=self.config.base_url,
            deployment_type=self.config.deployment_type,
        )

    def _try_upstream_slot(self, api_key: str | None) -> UpstreamSlot | None:
        """Take an outbound slot for *api_key* if one is free now; None otherwise."""
        return try_acquire_upstream_slot(
            self._key_pool_provider_label,
            api_key,
            base_url=self.config.base_url,
            deployment_type=self.config.deployment_type,
        )

    def _lease_key(
        self,
        affinity_key: str | None,
        role: str | None,
        tried: set[int],
        *,
        pool: KeyPool | None = None,
    ) -> tuple[str, Any, UpstreamSlot | None]:
        """Lease the next key to send on: one with an outbound slot free now, if any.

        Returns ``(api_key, lease, slot)``. Every key the caller may use and has
        not tried is asked for a free slot first, in the pool's order, so a
        request does not queue on a full key while a sibling has room (the
        caller's binding stays on its key). When none has one, the slot is None
        and the key is the one :meth:`KeyPool.acquire` picks, for the caller to
        wait on.

        Raises:
            KeyPoolExhausted: No key is left for this caller.
        """
        active_pool = pool if pool is not None else self._key_pool
        if active_pool is None:
            raise KeyPoolEmpty.for_provider(self._key_pool_provider_label)
        caller = req_ctx.caller()
        picked = active_pool.acquire_with(
            affinity_key, self._try_upstream_slot, role=role, exclude=tried, caller=caller
        )
        if picked is not None:
            return picked
        api_key, lease = active_pool.acquire(affinity_key, role=role, exclude=tried, caller=caller)
        return api_key, lease, None

    async def _post_with_pool(
        self,
        url: str,
        payload: dict[str, Any],
        *,
        max_body_bytes: int | None = None,
        request_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """POST JSON with sequential key-pool rotation on any upstream error.

        When ``self._key_pool`` is None, falls through to the legacy single-key
        path with retries. When set, the pool hands out keys sequentially: a
        request uses one key until it hits a key-specific or transient failure
        (429, 401/402/403, 408/425, 5xx, or a timeout/connection error), at
        which point the loop advances to the next key. Keys already tried are
        passed back to the pool so the advance actually happens: rotation comes
        before muting, so the key that just failed is usually still selectable.
        ``release`` reports ``PROPAGATE`` when there is nothing to rotate to —
        a request-scoped error (other 4xx like 400/422, which fail on every key),
        or a transient error on the last usable key — and the error propagates.
        Pool exhaustion re-raises the last error (or KeyPoolExhausted if none was
        seen yet), which the caller surfaces as an upstream failure for the
        router fallback chain.

        Both branches hold an outbound concurrency slot for the duration of the
        request (see ``upstream_limiter``). In the pooled branch a saturated key
        rotates like any other key-specific failure — a sibling key may have
        room — and only a request that finds every usable key saturated fails
        with ``UpstreamSaturated``.

        ``max_body_bytes``, when given, bounds the response body read (see
        ``AsyncHTTPClient.json_post``); otherwise the client's default applies.
        ``request_headers`` (:meth:`_request_headers`) go with every key tried.
        """
        # Passed only when set: the chat path's call is unchanged.
        limit = {} if max_body_bytes is None else {"max_body_bytes": max_body_bytes}
        for _pool_epoch, refused in tries(4):
            lease_pool = self._key_pool
            if lease_pool is None:
                base_headers = self._build_headers()
                headers = (
                    base_headers if not request_headers else {**base_headers, **request_headers}
                )
                try:
                    slot = await self._acquire_upstream_slot(self.config.api_key)
                except UpstreamSaturated as exc:
                    exc.uncharged_policy_refusal = True  # type: ignore[attr-defined]
                    raise
                if self._key_pool is not None:
                    slot.release()
                    continue
                try:
                    req_ctx.validate_upstream_send(self, api_key=self.config.api_key)
                    response = await self.http.json_post(
                        url=url,
                        json=payload,
                        headers=headers,
                        timeout=_COMPLETION_TIMEOUT
                        if _COMPLETION_TIMEOUT_S == _DEFAULT_COMPLETION_TIMEOUT_S
                        else aiohttp.ClientTimeout(total=_COMPLETION_TIMEOUT_S),
                        **limit,
                    )
                except (TimeoutError, aiohttp.ClientError) as e:
                    slot.release(status_code=outcome_status(e))
                    raise
                else:
                    slot.release(status_code=200)
                    return response
                finally:
                    slot.release()

            affinity_key = _pool_affinity_key()
            provider = self._key_pool_provider_label
            role = _caller_role()

            max_attempts = lease_pool.size(role)
            if max_attempts <= 0:
                if self._key_pool is not lease_pool:
                    continue
                raise self._no_usable_key_error(provider, role, pool=lease_pool)
            refused.clear()
            tried: set[int] = set()
            sent_any_upstream = False
            restart_pool_epoch = False

            for _ in range(max_attempts):
                try:
                    if "_lease_key" in self.__dict__:
                        api_key, lease, slot = self._lease_key(affinity_key, role, tried)
                    else:
                        api_key, lease, slot = self._lease_key(
                            affinity_key,
                            role,
                            tried,
                            pool=lease_pool,
                        )
                except KeyPoolExhausted as exhausted:
                    if not sent_any_upstream and self._key_pool is not lease_pool:
                        restart_pool_epoch = True
                        break
                    logger.warning(
                        "key_pool_exhausted",
                        extra={
                            "event": "key_pool_exhausted",
                            "provider": provider,
                            "stage": "acquire",
                        },
                    )
                    if refused:
                        if not sent_any_upstream:
                            refused[-1].uncharged_policy_refusal = True  # type: ignore[attr-defined]
                        raise refused[-1] from exhausted
                    if not sent_any_upstream:
                        exhausted.uncharged_policy_refusal = True  # type: ignore[attr-defined]
                    raise

                tried.add(lease.key_index)
                logger.debug(
                    "key_pool_request",
                    extra={
                        "event": "key_pool_request",
                        "provider": provider,
                        "key_index": lease.key_index,
                    },
                )

                lease_released = False
                slot_released = False
                try:
                    if slot is None:
                        try:
                            slot = await self._acquire_upstream_slot(api_key)
                        except UpstreamSaturated as saturated:
                            lease_pool.release(lease, status_code=None)
                            lease_released = True
                            _let_go_of_request(refused)
                            refused.append(saturated)
                            continue

                    if self._key_pool is not lease_pool:
                        slot.release(status_code=None)
                        slot_released = True
                        lease_pool.release(lease, status_code=None)
                        lease_released = True
                        if not sent_any_upstream:
                            restart_pool_epoch = True
                        break
                    if not lease_pool.is_key_usable_now(api_key, role=role, caller=lease.caller):
                        slot.release(status_code=None)
                        slot_released = True
                        lease_pool.release(lease, status_code=None)
                        lease_released = True
                        continue

                    base_headers = self._build_headers(api_key_override=api_key)
                    headers = (
                        base_headers if not request_headers else {**base_headers, **request_headers}
                    )
                    try:
                        req_ctx.validate_upstream_send(self, api_key=api_key)
                    except BaseException as policy_exc:
                        slot.release(status_code=None)
                        slot_released = True
                        lease_pool.release(lease, status_code=None)
                        lease_released = True
                        if sent_any_upstream:
                            policy_exc.uncharged_policy_refusal = False  # type: ignore[attr-defined]
                            from routing.routers import AllCircuitsOpenError, TargetUnavailableError

                            if (
                                refused
                                and isinstance(policy_exc, TargetUnavailableError)
                                and not isinstance(policy_exc, AllCircuitsOpenError)
                            ):
                                raise refused[-1] from policy_exc
                            if refused:
                                policy_exc.prior_upstream_error = refused[-1]  # type: ignore[attr-defined]
                        raise
                    # Whatever this key brings replaces them.
                    _let_go_of_request(refused)
                    try:
                        sent_any_upstream = True
                        response = await self.http.json_post(
                            url=url,
                            json=payload,
                            headers=headers,
                            timeout=_COMPLETION_TIMEOUT
                            if _COMPLETION_TIMEOUT_S == _DEFAULT_COMPLETION_TIMEOUT_S
                            else aiohttp.ClientTimeout(total=_COMPLETION_TIMEOUT_S),
                            **limit,
                        )
                    except (TimeoutError, aiohttp.ClientError) as e:
                        status = e.status if isinstance(e, aiohttp.ClientResponseError) else 0
                        slot.release(status_code=outcome_status(e))
                        slot_released = True
                        outcome = lease_pool.release(lease, status_code=status, tried=tried)
                        lease_released = True
                        if outcome is ReleaseOutcome.PROPAGATE:
                            raise
                        logger.warning(
                            "key_pool_cooldown",
                            extra={
                                "event": "key_pool_cooldown",
                                "provider": provider,
                                "key_index": lease.key_index,
                                "status": status,
                                "muted": outcome is ReleaseOutcome.MUTED,
                                "outcome": outcome.name.lower(),
                            },
                        )
                        refused.append(e)
                        continue
                    else:
                        slot.release(status_code=200)
                        slot_released = True
                        lease_pool.release(lease, status_code=200)
                        lease_released = True
                        logger.debug(
                            "key_pool_active_affinities",
                            extra={
                                "event": "key_pool_active_affinities",
                                "provider": provider,
                                "count": lease_pool.affinity_count(),
                            },
                        )
                        return response
                finally:
                    if slot is not None and not slot_released:
                        slot.release()
                    if not lease_released:
                        lease_pool.release(lease, status_code=None)

            if restart_pool_epoch:
                continue

            logger.warning(
                "key_pool_exhausted",
                extra={
                    "event": "key_pool_exhausted",
                    "provider": provider,
                    "stage": "all_errored",
                },
            )
            if refused:
                if not sent_any_upstream:
                    refused[-1].uncharged_policy_refusal = True  # type: ignore[attr-defined]
                raise refused[-1]
            raise self._no_usable_key_error(provider, role, pool=lease_pool, sent=sent_any_upstream)

        raise self._no_usable_key_error(self._key_pool_provider_label, _caller_role())

    async def _open_stream_with_pool(
        self,
        url: str,
        payload: dict[str, Any],
        timeout: Any = None,
        *,
        grant: ClientLease | None = None,
        request_headers: dict[str, str] | None = None,
        raw_bytes: bool = False,
    ) -> AsyncGenerator[tuple[Any, Any, Any, UpstreamSlot], None]:
        """Open a streaming POST with sequential key-pool rotation on opening errors.

        Yields exactly one tuple: ``(stream_iter, lease, first_chunk, slot)``.

        - ``stream_iter`` is the underlying async iterator from ``stream_post``;
          the caller should continue iterating it after processing
          ``first_chunk``.
        - ``lease`` is the ``Lease`` to release according to the stream outcome,
          or ``None`` when no pool is configured.
        - ``first_chunk`` is the first chunk already pulled from the iterator
          (must be processed first by the caller).
        - ``slot`` is the outbound concurrency slot, which the caller must
          release wherever it releases the lease. Concurrency means *generations
          in flight*, not responses opened, so the slot has to live as long as
          the stream does — every exit path included (normal end, mid-stream
          error, client disconnect). Releasing it here, where the body has not
          been read yet, would cap nothing.

        Rotates keys only on status (``ClientResponseError``) opening errors,
        which the client raises before any response-body byte is read: 429/auth
        rotate (muting the key only once there is nothing left to rotate to),
        request-scoped 4xx propagate. A key whose outbound allowance is full
        rotates the same way, without touching the key's own state. A non-status
        I/O error may instead be a disconnect after the upstream returned 2xx and
        began streaming, so it propagates without rotating to avoid re-submitting
        (duplicate generation / double billing). Mid-stream errors are handled by
        the streaming consumer, not here. ``request_headers``
        (:meth:`_request_headers`) go with every key tried.
        """

        def open_stream(headers: dict[str, str], selected_key: str | None) -> AsyncIterator[Any]:
            if grant is not None:
                req_ctx.validate_upstream_send(self, api_key=selected_key)
                try:
                    grant.sent()
                except OSError as exc:
                    raise aiohttp.ClientConnectionError(
                        "Nimbus grant expired before dispatch"
                    ) from exc
                if raw_bytes:
                    return self.http.stream_post_raw(
                        url=url, json=payload, headers=headers, timeout=timeout, single_attempt=True
                    )
                return self.http.stream_post(
                    url=url, json=payload, headers=headers, timeout=timeout, single_attempt=True
                )
            if raw_bytes:
                return stream_post_raw_validated(
                    self.http,
                    url=url,
                    json=payload,
                    headers=headers,
                    timeout=timeout,
                    before_attempt=lambda key=selected_key: req_ctx.validate_upstream_send(
                        self, api_key=key
                    ),
                )
            return stream_post_validated(
                self.http,
                url=url,
                json=payload,
                headers=headers,
                timeout=timeout,
                before_attempt=lambda key=selected_key: req_ctx.validate_upstream_send(
                    self, api_key=key
                ),
            )

        for _pool_epoch, refused in tries(4):
            lease_pool = self._key_pool
            if lease_pool is None:
                headers = {**self._build_headers(), **(request_headers or {})}
                try:
                    slot = await self._acquire_upstream_slot(self.config.api_key)
                except UpstreamSaturated as exc:
                    exc.uncharged_policy_refusal = True  # type: ignore[attr-defined]
                    raise
                if self._key_pool is not None:
                    slot.release()
                    continue
                try:
                    stream_iter = open_stream(headers, self.config.api_key)
                    first = (
                        await _prime_raw_sse_bytes(stream_iter)
                        if raw_bytes
                        else await stream_iter.__anext__()
                    )
                except StopAsyncIteration:
                    slot.release(status_code=0)
                    return
                except BaseException as exc:
                    slot.release(
                        status_code=(
                            outcome_status(exc)
                            if isinstance(exc, aiohttp.ClientResponseError)
                            else None
                        )
                    )
                    raise
                yield stream_iter, None, first, slot
                return

            affinity_key = _pool_affinity_key()
            provider = self._key_pool_provider_label
            role = _caller_role()
            max_attempts = lease_pool.size(role)
            if max_attempts <= 0:
                if self._key_pool is not lease_pool:
                    continue
                raise self._no_usable_key_error(provider, role, pool=lease_pool)
            refused.clear()
            tried: set[int] = set()
            sent_any_upstream = False
            restart_pool_epoch = False

            for _ in range(max_attempts):
                try:
                    if "_lease_key" in self.__dict__:
                        api_key, lease, slot = self._lease_key(affinity_key, role, tried)
                    else:
                        api_key, lease, slot = self._lease_key(
                            affinity_key,
                            role,
                            tried,
                            pool=lease_pool,
                        )
                except KeyPoolExhausted as exhausted:
                    if not sent_any_upstream and self._key_pool is not lease_pool:
                        restart_pool_epoch = True
                        break
                    logger.warning(
                        "key_pool_exhausted",
                        extra={
                            "event": "key_pool_exhausted",
                            "provider": provider,
                            "stage": "stream_acquire",
                        },
                    )
                    if refused:
                        if not sent_any_upstream:
                            refused[-1].uncharged_policy_refusal = True  # type: ignore[attr-defined]
                        raise refused[-1] from exhausted
                    if not sent_any_upstream:
                        exhausted.uncharged_policy_refusal = True  # type: ignore[attr-defined]
                    raise

                tried.add(lease.key_index)
                logger.debug(
                    "key_pool_request",
                    extra={
                        "event": "key_pool_request",
                        "provider": provider,
                        "key_index": lease.key_index,
                        "stage": "stream",
                    },
                )

                committed_to_caller = False
                lease_released = False
                slot_released = False
                try:
                    if slot is None:
                        try:
                            slot = await self._acquire_upstream_slot(api_key)
                        except UpstreamSaturated as saturated:
                            lease_pool.release(lease, status_code=None)
                            lease_released = True
                            refused.append(saturated)
                            continue

                    if self._key_pool is not lease_pool:
                        slot.release(status_code=None)
                        slot_released = True
                        lease_pool.release(lease, status_code=None)
                        lease_released = True
                        if not sent_any_upstream:
                            restart_pool_epoch = True
                        break
                    if not lease_pool.is_key_usable_now(api_key, role=role, caller=lease.caller):
                        slot.release(status_code=None)
                        slot_released = True
                        lease_pool.release(lease, status_code=None)
                        lease_released = True
                        continue

                    headers = {
                        **self._build_headers(api_key_override=api_key),
                        **(request_headers or {}),
                    }
                    try:
                        req_ctx.validate_upstream_send(self, api_key=api_key)
                    except BaseException as policy_exc:
                        slot.release(status_code=None)
                        slot_released = True
                        lease_pool.release(lease, status_code=None)
                        lease_released = True
                        if sent_any_upstream:
                            policy_exc.uncharged_policy_refusal = False  # type: ignore[attr-defined]
                            from routing.routers import AllCircuitsOpenError, TargetUnavailableError

                            if (
                                refused
                                and isinstance(policy_exc, TargetUnavailableError)
                                and not isinstance(policy_exc, AllCircuitsOpenError)
                            ):
                                raise refused[-1] from policy_exc
                            if refused:
                                policy_exc.prior_upstream_error = refused[-1]  # type: ignore[attr-defined]
                        raise
                    try:
                        sent_any_upstream = True
                        stream_iter = open_stream(headers, api_key)
                        first = (
                            await _prime_raw_sse_bytes(stream_iter)
                            if raw_bytes
                            else await stream_iter.__anext__()
                        )
                    except StopAsyncIteration:
                        slot.release(status_code=0)
                        slot_released = True
                        lease_pool.release(lease, status_code=0)
                        lease_released = True
                        logger.debug(
                            "key_pool_active_affinities",
                            extra={
                                "event": "key_pool_active_affinities",
                                "provider": provider,
                                "count": lease_pool.affinity_count(),
                            },
                        )
                        return
                    except aiohttp.ClientResponseError as e:
                        slot.release(status_code=outcome_status(e))
                        slot_released = True
                        outcome = lease_pool.release(
                            lease, status_code=e.status, tried=() if grant is not None else tried
                        )
                        lease_released = True
                        if grant is not None or outcome is ReleaseOutcome.PROPAGATE:
                            raise
                        logger.warning(
                            "key_pool_cooldown",
                            extra={
                                "event": "key_pool_cooldown",
                                "provider": provider,
                                "key_index": lease.key_index,
                                "status": e.status,
                                "stage": "stream",
                                "muted": outcome is ReleaseOutcome.MUTED,
                                "outcome": outcome.name.lower(),
                            },
                        )
                        refused.append(e)
                        continue
                    except (TimeoutError, aiohttp.ClientError):
                        slot.release(status_code=None)
                        slot_released = True
                        lease_pool.release(lease, status_code=None)
                        lease_released = True
                        raise
                    except BaseException as exc:
                        slot.release()
                        slot_released = True
                        lease_pool.release(lease, status_code=None)
                        lease_released = True
                        if sent_any_upstream and getattr(exc, "uncharged_policy_refusal", False):
                            exc.uncharged_policy_refusal = False  # type: ignore[attr-defined]
                            if refused:
                                exc.prior_upstream_error = refused[-1]  # type: ignore[attr-defined]
                        raise

                    committed_to_caller = True
                    yield stream_iter, _OwnedKeyLease(lease_pool, lease, api_key), first, slot
                    return
                finally:
                    if not committed_to_caller:
                        if slot is not None and not slot_released:
                            slot.release()
                        if not lease_released:
                            lease_pool.release(lease, status_code=None)

            if restart_pool_epoch:
                continue

            logger.warning(
                "key_pool_exhausted",
                extra={
                    "event": "key_pool_exhausted",
                    "provider": provider,
                    "stage": "stream_all_errored",
                },
            )
            if refused:
                if not sent_any_upstream:
                    refused[-1].uncharged_policy_refusal = True  # type: ignore[attr-defined]
                raise refused[-1]
            raise self._no_usable_key_error(provider, role, pool=lease_pool, sent=sent_any_upstream)

        raise self._no_usable_key_error(self._key_pool_provider_label, _caller_role())

    def _build_url(self) -> str:
        """Build full endpoint URL (standard OpenAI path)."""
        base = (self.config.base_url or "").rstrip("/")

        chat_path = getattr(self.config, "chat_path", None) or default_chat_path(
            self._usage_profile
        )
        if not chat_path and base.endswith("/v1"):
            chat_path = "/chat/completions"
        if not chat_path:
            chat_path = "/v1/chat/completions"
        if not chat_path.startswith("/"):
            chat_path = f"/{chat_path}"
        url = f"{base}{chat_path}"

        extra_query = getattr(self.config, "extra_query", None) or {}
        if not extra_query:
            return url

        parts = urlsplit(url)
        query_pairs = dict(parse_qsl(parts.query, keep_blank_values=True))
        query_pairs.update({str(k): str(v) for k, v in extra_query.items()})
        return urlunsplit(
            (parts.scheme, parts.netloc, parts.path, urlencode(query_pairs), parts.fragment)
        )

    def _get_model_identifier(self) -> str:
        """Get model ID to send to upstream API."""
        return self.config.provider_model_id or self.config.id

    def _apply_upstream_priority(self, payload: dict[str, Any]) -> None:
        """Stamp the router's scheduling priority for priority-scheduling endpoints.

        sglang declares ``priority`` on its OpenAI-compatible request schema and
        honours it when the server was started with
        ``--enable-priority-scheduling``; the value only means anything there, so
        it is emitted for routes that declare the server runs with it and for no
        others. A server without the flag ignores the field, but a remote
        provider that validates its request body strictly would not, and this
        adapter serves both.

        The value comes from the router (via req_ctx), never from the caller: it
        ranks a request by the cost it imposes on a shared replica, which is not
        a number its sender should get to choose. A client that puts ``priority``
        in its request body is already dropped by ``validate_params``.
        """
        if not self.config.priority_scheduling:
            return
        from serving.utils import context as req_ctx

        priority = attempt_context.resolve_attempt_field(
            "priority",
            lambda: req_ctx.get().get(req_ctx.UPSTREAM_PRIORITY),
        )
        # Absent means no router published one -- a direct adapter call, a warmup
        # probe. Upstream's own default is the right answer then.
        if isinstance(priority, int) and not isinstance(priority, bool):
            payload["priority"] = priority

    def _apply_response_format(
        self, payload: dict[str, Any], params: dict[str, Any], *, stream: bool
    ) -> None:
        """Forward the request's ``response_format`` as far as this endpoint takes it.

        What the endpoint cannot take is described in the prompt instead: a
        route without ``supports_structured_output``, or a provider that keeps
        only ``json_object`` of a schema, would otherwise answer free text with
        the model never having been told the shape it was asked for.

        A vLLM route also gets ``structured_outputs`` with
        ``disable_any_whitespace``: vLLM's JSON grammar otherwise admits any
        amount of whitespace between tokens, and a model can loop on newlines
        until ``max_tokens`` without ever writing a key. vLLM merges the schema
        from ``response_format`` into it, and a server too old to know the
        field ignores it.
        """
        wanted = requested_format(params)
        filtered_rf = filter_response_format(self._usage_profile, params.get("response_format"))
        if filtered_rf and self.config.supports_structured_output:
            payload["response_format"] = filtered_rf
            if self.config.vllm_structured_outputs and wanted is not None:
                if wanted.schema is not None:
                    payload["structured_outputs"] = {
                        "json": wanted.schema,
                        "disable_any_whitespace": True,
                    }
                elif wanted.kind == "json_object":
                    payload["structured_outputs"] = {
                        "json_object": True,
                        "disable_any_whitespace": True,
                    }
            elif (
                stream
                and supports_guided_json(self._usage_profile)
                and (schema := params.get("response_format", {}).get("schema"))
            ):
                payload["guided_json"] = schema
        if wanted is None:
            return
        forwarded = payload.get("response_format")
        if forwarded is None or (
            wanted.schema is not None and forwarded.get("type") != "json_schema"
        ):
            payload["messages"] = with_instruction(payload["messages"], wanted)

    def _augment_payload(self, payload: dict[str, Any], *, stream: bool) -> dict[str, Any]:
        """Subclass extension point for provider-specific payload mutation.

        Called inside chat_completion / stream_chat_completion right before
        the request is dispatched, after profile-level transforms have run.
        Default implementation returns the payload unchanged.
        """
        return payload

    def _apply_default_output_limit(self, payload: dict[str, Any]) -> None:
        """Send the route's declared output limit with a request that names none, if it fits.

        Without ``max_tokens`` an engine generates until its context window is
        full: a model caught in a repetition loop streamed hundreds of
        thousands of tokens past ``max_output_length``, holding a decode slot
        and the caller's concurrency slot all the while, and charging the
        caller output it never used. The Anthropic adapters always send a
        limit. This one sends ``max_output_length`` when the route declared its
        window and output limit (``ModelConfig.token_limits_declared``), the
        payload about to go upstream -- the client's parameters and the route's
        ``extra_body`` -- names no output limit, and
        :func:`~serving.utils.tokens.default_output_limit` finds room for it
        beside the prompt. Otherwise it sends nothing, as before: ModelConfig's
        own defaults are no fact about the upstream, and an engine refuses a
        request whose prompt and ``max_tokens`` exceed its window.
        """
        if getattr(self.config, "token_limits_declared", False) is not True:
            return
        if any(field in payload for field in _OUTPUT_LIMIT_FIELDS):
            return
        limit = default_output_limit(
            payload.get("messages") or [],
            tools=payload.get("tools"),
            context_length=self.config.context_length,
            max_output_length=self.config.max_output_length,
        )
        if limit:
            payload["max_tokens"] = limit

    async def chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> dict[str, Any]:
        """Execute non-streaming chat completion.

        Args:
            messages: Chat messages in OpenAI format
            **params: Optional parameters (temperature, max_tokens, tools, etc.)

        Returns:
            OpenAI-compatible response dict
        """
        text = params.get(TEXT_COMPLETION_PARAM)
        if text is not None:
            return await self._text_completion(text, params)

        # Stream even a buffered reply so Nimbus sees progress and cancellations.
        if self.config.admission == "nimbus":
            return await self._chat_completion_from_stream(messages, params)

        # Before anything else this request would fetch or send, and once: the
        # route's map as it is now, whatever an admin edit does meanwhile.
        effort = self._resolve_effort(params)
        validated = filter_sampling_params(self._usage_profile, self.validate_params(params))

        # Clean messages to remove None fields (some APIs reject them)
        cleaned_messages = self._prepare_messages(messages)
        self._refuse_long_cache_lifetime(messages, cleaned_messages, params)

        # Build request payload
        payload = {
            **self.config.extra_body,
            "messages": await self._inline_remote_media(cleaned_messages),
            "model": self._get_model_identifier(),
            **validated,
        }
        # Add optional features
        if params.get("tools") and self.config.supports_tools:
            payload["tools"] = self._normalize_tools(params["tools"])
            tool_choice = params.get("tool_choice")
            if tool_choice is not None:
                payload["tool_choice"] = tool_choice

        self._apply_supported_passthrough_params(payload, params, effort=effort)

        self._apply_response_format(payload, params, stream=False)
        self._apply_upstream_priority(payload)
        payload = self._augment_payload(payload, stream=False)
        self._apply_default_output_limit(payload)

        # Make request
        url = self._build_url()
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                f"[OpenAICompat] POST {loggable_url(url)} model={payload.get('model', '<omitted>')}"
            )
            _log_payload = get_settings().log_full_payload
            try:
                from serving.config.runtime_settings import get_runtime_settings_instance

                rs = get_runtime_settings_instance()
                _log_payload = await rs.get_bool("log_full_payload")
            except (RuntimeError, KeyError):
                pass
            if _log_payload:
                logger.debug(f"[OpenAICompat] Payload: {payload}")

        # Passed only when an adapter has some: the other kinds' call is unchanged.
        extra = self._request_headers(messages)
        response = await self._post_with_pool(
            url, payload, **({"request_headers": extra} if extra else {})
        )

        # Process output format (e.g. remove XML tags)
        processor = get_processor(self._processor_model_id, override=self._processor_override)
        processed_response = processor.process_response(response)

        # Parse response
        return self._parse_completion_response(processed_response)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> AsyncGenerator[StreamChunk, None]:
        """Execute streaming chat completion.

        Args:
            messages: Chat messages in OpenAI format
            **params: Optional parameters

        Yields:
            Structured chunk dicts and the terminal ``[DONE]`` sentinel
        """
        text = params.get(TEXT_COMPLETION_PARAM)
        if text is not None:
            async with aclosing(self._stream_text_completion(text, messages, params)) as stream:
                async for chunk in stream:
                    yield chunk
            return

        # Before anything else this request would fetch or send, and once: the
        # route's map as it is now, whatever an admin edit does meanwhile.
        effort = self._resolve_effort(params)
        validated = filter_sampling_params(self._usage_profile, self.validate_params(params))

        # Clean messages to remove None fields (some APIs reject them)
        cleaned_messages = self._prepare_messages(messages)
        self._refuse_long_cache_lifetime(messages, cleaned_messages, params)

        payload = {
            **self.config.extra_body,
            "messages": await self._inline_remote_media(cleaned_messages),
            "model": self._get_model_identifier(),
            "stream": True,
            **validated,
        }
        # Add optional features
        if params.get("tools") and self.config.supports_tools:
            payload["tools"] = self._normalize_tools(params["tools"])
            tool_choice = params.get("tool_choice")
            if tool_choice is not None:
                payload["tool_choice"] = tool_choice

        self._apply_supported_passthrough_params(payload, params, effort=effort)
        # Whether the upstream reasons for this request: a reasoning control
        # the body sends, the route's extra_body included, or a route that
        # reasons unless told not to (hides_reasoning). Then an answer with no
        # reasoning text before it was reasoned out of sight (format_and_yield).
        resolved = params.get("_resolved_reasoning")
        reasoning_asked = (
            resolved.level != "none"
            if isinstance(resolved, ResolvedReasoning)
            else asks_for_reasoning(
                payload, by_default=getattr(self.config, "hides_reasoning", False) is True
            )
        )

        self._apply_response_format(payload, params, stream=True)
        if getattr(self.config, "include_usage_in_stream", False):
            existing_options = payload.get("stream_options") or {}
            payload["stream_options"] = {**existing_options, "include_usage": True}
        self._apply_upstream_priority(payload)
        payload = self._augment_payload(payload, stream=True)
        self._apply_default_output_limit(payload)
        url = self._build_url()
        stream_timeout = self._build_stream_timeout()
        admission = (
            engine_lease(
                self.config.admission_lease_socket,
                payload,
                url,
                timeout=stream_timeout.sock_read if stream_timeout else None,
            )
            if self.config.admission == "nimbus"
            else nullcontext()
        )
        async with (
            admission as grant,
            aclosing(
                self._stream_prepared(
                    url,
                    payload,
                    cleaned_messages,
                    reasoning_asked,
                    grant,
                    stream_timeout,
                    request_headers=self._request_headers(messages),
                )
            ) as stream,
        ):
            async for chunk in stream:
                yield chunk

    # -- Text completions (``/v1/completions``, serving.protocols.text_completions) --

    def _text_completion_payload(
        self, text: TextCompletion, params: dict[str, Any], *, stream: bool
    ) -> dict[str, Any]:
        """Build the engine's completions request: the prompt as given, never templated.

        The output limit, temperature, top_p and stop are clamped as on chat.
        OpenAI's completions parameters go to every engine, since each one that
        serves this path implements them; the engine's own extensions follow the
        model's ``supported_params``, as on chat. Without a limit the engine's
        default applies, 16 tokens, as on OpenAI. The route's ``extra_body``
        goes too, without the fields only a chat request reads.
        """
        if not self.serves_text_completions:
            # The execution narrows a text completion to the routes that serve
            # it; a route that got one anyway must not answer it as chat.
            raise ValueError(
                f"Route {self.config.provider} of {self.config.id} does not serve /v1/completions"
            )
        limits = dict(params)
        if text.max_tokens is not None:
            limits["max_tokens"] = text.max_tokens
        payload: dict[str, Any] = {
            **{
                name: value
                for name, value in self.config.extra_body.items()
                if name not in CHAT_ONLY_BODY_FIELDS
            },
            "model": self._get_model_identifier(),
            **text.engine_fields(),
            **self.validate_params(limits),
        }
        for name in ("seed", "presence_penalty", "frequency_penalty"):
            if params.get(name) is not None:
                payload[name] = params[name]
        for name in ("top_k", "min_p", "logprob_token_ids"):
            if params.get(name) is not None and name in self.config.supported_params:
                payload[name] = params[name]
        if stream:
            payload["stream"] = True
            if getattr(self.config, "include_usage_in_stream", False):
                existing_options = payload.get("stream_options") or {}
                payload["stream_options"] = {**existing_options, "include_usage": True}
        self._apply_upstream_priority(payload)
        return payload

    def _build_completions_url(self) -> str:
        """Return the engine's completions URL, beside its chat one.

        OpenAI-compatible servers serve ``…/completions`` where they serve
        ``…/chat/completions``, so the route's chat URL, ``chat_path`` and
        ``extra_query`` included, names it.
        """
        parts = urlsplit(self._build_url())
        chat_suffix = "/chat/completions"
        if not parts.path.endswith(chat_suffix):
            raise ValueError(f"No completions path beside the chat path {parts.path!r}")
        path = parts.path[: -len(chat_suffix)] + "/completions"
        return urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))

    async def _text_completion(
        self, text: TextCompletion, params: dict[str, Any]
    ) -> dict[str, Any]:
        """Serve a text completion, answered in the chat shape the execution reads.

        The engine's one ``text`` choice becomes the message content; its
        logprobs, usage and finish reason go on as they are.
        """
        payload = self._text_completion_payload(text, params, stream=False)
        response = await self._post_with_pool(self._build_completions_url(), payload)
        return self._parse_completion_response(response)

    async def _stream_text_completion(
        self, text: TextCompletion, messages: list[dict[str, Any]], params: dict[str, Any]
    ) -> AsyncGenerator[StreamChunk, None]:
        """Stream a text completion as chat chunks, through the chat stream's own reader."""
        payload = self._text_completion_payload(text, params, stream=True)
        async with aclosing(
            self._stream_prepared(
                self._build_completions_url(),
                payload,
                self._prepare_messages(messages),
                False,
                None,
                self._build_stream_timeout(),
                text_completion=True,
            )
        ) as stream:
            async for chunk in stream:
                yield chunk

    async def _stream_prepared(
        self,
        url: str,
        payload: dict[str, Any],
        cleaned_messages: list[dict[str, Any]],
        reasoning_asked: bool,
        grant: ClientLease | None,
        stream_timeout: aiohttp.ClientTimeout | None,
        *,
        text_completion: bool = False,
        request_headers: dict[str, str] | None = None,
    ) -> AsyncGenerator[StreamChunk, None]:
        """Read an upstream stream into chat chunks.

        With ``text_completion`` the upstream is an engine's completions
        stream: each frame is read as the chat chunk it corresponds to
        (``chat_chunk_from_engine``), and no processor rewrites the text, which
        is the model's raw output.
        """
        counted = 0
        # What reasoning out of sight may cost: the output limit as sent, read
        # from the payload that goes upstream, never from the client's body.
        output_cap = dispatched_output_cap(
            payload,
            *_OUTPUT_LIMIT_FIELDS,
            route_limit=self.config.max_output_length,
        )

        # NOTE: headers are built per-attempt inside _open_stream_with_pool

        # Fresh processor per request — avoids shared mutable state across concurrent streams
        processor = (
            DefaultProcessor()
            if text_completion
            else get_processor(self._processor_model_id, override=self._processor_override)
        )

        # Opt-in raw-bytes buffer-batched streaming path (pure-Python msgspec
        # StreamFrameCodec) bypassing per-frame SSEParser/dict/StreamQueue walks.
        if (
            not text_completion
            and type(processor) is DefaultProcessor
            and getattr(self, "_batch_codec_enabled", True)
            and isinstance(self.http, AsyncHTTPClient)
            and (
                "stream_post_raw" in self.http.__dict__
                or (
                    "stream_post" not in self.http.__dict__
                    and AsyncHTTPClient.stream_post is _ORIG_ASYNC_HTTP_STREAM_POST
                )
            )
            and "_open_stream_with_pool" not in self.__dict__
            and getattr(type(self), "_open_stream_with_pool", None)
            is OpenAICompatAdapter._open_stream_with_pool
            and is_stream_batch_codec_enabled()
        ):
            ctx_map = req_ctx.get()
            chat_cfg = ctx_map.get(req_ctx.CHAT_STREAM_CODEC_CONFIG)
            msg_cfg = ctx_map.get(req_ctx.MESSAGES_STREAM_CODEC_CONFIG)
            if isinstance(msg_cfg, dict) or isinstance(chat_cfg, dict):
                async with aclosing(
                    self._stream_prepared_batched(
                        url=url,
                        payload=payload,
                        cleaned_messages=cleaned_messages,
                        reasoning_asked=reasoning_asked,
                        grant=grant,
                        output_cap=output_cap,
                        stream_timeout=stream_timeout,
                        request_headers=request_headers,
                        chat_cfg=chat_cfg if isinstance(chat_cfg, dict) else None,
                        msg_cfg=msg_cfg if isinstance(msg_cfg, dict) else None,
                    )
                ) as batched_stream:
                    async for item in batched_stream:
                        yield item
                return

        # The output so far, for the usage estimate when the upstream reports
        # none: content and reasoning, the text the processor withheld (a
        # stripped <think> block), and tool-call names and arguments. Kept as
        # ``StreamText``, read once at the end -- appending to a string the
        # closure below rebinds copies all of it on every token, quadratic in
        # the answer.
        content_text = StreamText()
        tool_text = StreamText()
        finish_reason = "stop"
        upstream_usage: dict[str, Any] | None = None
        upstream_provider_name: str | None = None
        prompt_tokens_override: int | None = None
        saw_tool_calls = False
        saw_done = False
        saw_terminal_finish_reason = False
        matched_stop: str | None = None
        # One id for every chunk this stream builds, not a uuid4 per frame.
        completion_id = new_completion_id()
        # Whether reasoning text came before the answer, and whether the answer
        # was reported as reasoned out of sight (dispatch_watch).
        saw_reasoning = False
        hidden_reported = False

        # Helper to yield formatted chunks from processed data
        def format_and_yield(processed_chunk: dict[str, Any]) -> dict[str, Any] | None:
            nonlocal finish_reason, upstream_usage, prompt_tokens_override, saw_tool_calls
            nonlocal saw_reasoning, hidden_reported

            choices = processed_chunk.get("choices") or []

            # Capture usage if present
            if processed_chunk.get("usage"):
                upstream_usage = processed_chunk["usage"]
                pt = upstream_usage.get("prompt_tokens")
                if isinstance(pt, int):
                    prompt_tokens_override = pt

            if not choices:
                return None

            delta = choices[0].get("delta", {})

            # Capture finish_reason FIRST (before any early returns)
            fr = choices[0].get("finish_reason")
            if fr:
                finish_reason = fr

            # Accumulate visible content and reasoning independently for the fallback
            content = delta.get("content")
            if isinstance(content, str) and content:
                content_text.append(content)

            reasoning = (
                delta.get("reasoning_content") or delta.get("reasoning") or delta.get("thinking")
            )
            if isinstance(reasoning, str) and reasoning:
                content_text.append(reasoning)

            has_reasoning = (
                bool(delta.get("reasoning_content"))
                or bool(delta.get("reasoning"))
                or bool(delta.get("thinking"))
            )
            has_tool_calls = isinstance(delta.get("tool_calls"), list) and bool(
                delta.get("tool_calls")
            )

            if has_reasoning:
                saw_reasoning = True
            elif (
                reasoning_asked
                and not saw_reasoning
                and not hidden_reported
                and (has_tool_calls or (isinstance(content, str) and bool(content)))
            ):
                # The upstream was asked to reason and answers with no reasoning
                # text before it: its reasoning tokens come only with the usage
                # at the end of the stream, which a cut-off stream never gets.
                hidden_reported = True
                report_hidden_reasoning(output_cap)

            if has_reasoning or has_tool_calls:
                if has_tool_calls:
                    saw_tool_calls = True
                    # Accumulate tool-call text so the fallback usage estimate
                    # can count tool tokens when the provider omits a usage
                    # chunk. Skip malformed entries (non-dict entry or
                    # `function` value) rather than crashing the stream.
                    for entry in delta.get("tool_calls") or []:
                        fn = entry.get("function") if isinstance(entry, dict) else None
                        if not isinstance(fn, dict):
                            continue
                        name = fn.get("name") or ""
                        args = fn.get("arguments") or ""
                        if isinstance(name, str):
                            tool_text.append(name)
                        if isinstance(args, str):
                            tool_text.append(args)
                return self._format_passthrough_chunk(processed_chunk)

            if choices[0].get("logprobs") is not None:
                # Rebuilding the chunk from its text would drop them, and a token
                # that completes no character has logprobs but no text.
                return self._format_passthrough_chunk(processed_chunk)

            if isinstance(content, str) and content:
                return self.format_stream_chunk(
                    content=content,
                    model=self.config.id,
                    completion_id=completion_id,
                )

            return None

        # Open the stream via the key-pool-aware helper. The helper rotates
        # keys on opening errors BEFORE the first chunk is yielded; once we
        # receive the primed first chunk, the lease is committed for the
        # lifetime of the stream. A mid-stream error has nowhere to rotate to
        # -- the upstream has already begun answering -- so it releases with an
        # error status and no ``tried`` set, taking the pool's mute path and
        # putting the key in cooldown so the next request starts elsewhere.
        primed: str | None = None
        stream_iter: AsyncIterator[str] | None = None
        active_lease = None
        active_slot: UpstreamSlot | None = None

        async for it, lease, first, slot in self._open_stream_with_pool(
            url,
            payload,
            timeout=stream_timeout,
            **({"grant": grant} if grant is not None else {}),
            **({"request_headers": request_headers} if request_headers else {}),
        ):
            stream_iter = it
            active_lease = lease
            active_slot = slot
            primed = first
            break  # helper yields exactly once

        def without_key(text: str) -> str:
            """*text*, an error of this stream's, without the key the request carried."""
            key = active_lease.api_key if isinstance(active_lease, _OwnedKeyLease) else None
            return mask_sent_keys(text, self._build_headers(key))

        idle_timeout = get_stream_idle_timeout_seconds()
        stream_endpoint_id = getattr(self.config, "endpoint_id", None) or self.config.provider

        async def _drain() -> AsyncIterator[str]:
            if primed is not None:
                yield primed
            if stream_iter is not None:
                # Guarded from here on, not from the first frame: ``primed`` is
                # already in hand, so prefill is behind us and what remains is
                # decode, where silence means a stalled backend rather than a
                # long prompt.
                async for c in _iter_with_idle_timeout(
                    stream_iter,
                    idle_timeout,
                    endpoint_id=stream_endpoint_id,
                    frames_already_seen=1,  # ``primed``
                ):
                    yield c

        # Stream response. Only failures reading from the upstream iterator mute
        # the leased key: an idle timeout or a mid-stream I/O error
        # (aiohttp.ClientError — disconnect, ClientPayloadError) is key-specific
        # or transient. Chunk-processing errors (json / processor / format) are
        # request/model/processor-scoped and propagate WITHOUT muting, and
        # cancellations (CancelledError, GeneratorExit) are BaseExceptions that
        # never mute either.
        stream_error = False
        stream_error_status: int | None = None
        stream_refusal = ""
        # The stream was abandoned before it finished: the client went away, or
        # the router cancelled the attempt -- an engine that never started
        # answering is cancelled by the router's first-token wait. Released
        # neutrally, as ``upstream_limiter.outcome_status`` releases every
        # cancellation: an unfinished generation is evidence neither of headroom
        # (a 200 counts toward the AIMD probe) nor of a working key (a 200 resets
        # its failure streak).
        abandoned = False
        # Whether the upstream has sent any output yet (``_frame_has_output``).
        saw_output = False
        try:
            async for chunk in _drain():
                if not chunk.strip():
                    continue

                if chunk.startswith("data: "):
                    data_str = chunk[6:]

                    if data_str.strip() == "[DONE]":
                        saw_done = True
                        break

                    try:
                        data = json.loads(data_str)
                        if text_completion:
                            data = chat_chunk_from_engine(data)

                        if isinstance(data, dict):
                            raw_provider = data.get("provider")
                            if isinstance(raw_provider, str) and raw_provider.strip():
                                upstream_provider_name = raw_provider.strip()

                        raw_choices = data.get("choices") if isinstance(data, dict) else None

                        # An error frame ends the stream: the upstream is
                        # telling us why it stopped, so surface *that* rather
                        # than letting the loop fall out and report the missing
                        # terminator. Guarded on empty choices because a normal
                        # content chunk may legitimately carry a null `error`.
                        # OpenRouter's mid-stream error keeps its choices and
                        # marks them ``finish_reason: "error"``: a failure, never
                        # a finish, with or without the error object beside it.
                        errored = isinstance(raw_choices, list) and any(
                            isinstance(choice, dict)
                            and choice.get("finish_reason") in ("error", _ABORTED_FINISH_REASON)
                            for choice in raw_choices
                        )
                        if isinstance(data, dict) and (
                            (data.get("error") and not raw_choices) or errored
                        ):
                            error = data.get("error") or (
                                _ABORTED_ERROR
                                if any(
                                    isinstance(choice, dict)
                                    and choice.get("finish_reason") == _ABORTED_FINISH_REASON
                                    for choice in raw_choices or ()
                                )
                                else None
                            )
                            raise UpstreamStreamError(
                                without_key(_stream_error_message(error)),
                                _stream_error_status(error),
                                refusal_text(error),
                            )
                        if isinstance(raw_choices, list) and any(
                            isinstance(choice, dict) and bool(choice.get("finish_reason"))
                            for choice in raw_choices
                        ):
                            saw_terminal_finish_reason = True
                            # Read off the engine's own frame: a processor may
                            # rebuild the choice without it.
                            matched_stop = _matched_stop(raw_choices[0]) or matched_stop

                        # The engine has started answering, even if the processor
                        # below holds this output back: a router waiting on a
                        # first token must hear it now, not when the processor
                        # lets something through (``dispatch_watch``), and the
                        # engine's next held request can go.
                        has_output = (grant is not None or not saw_output) and _frame_has_output(
                            raw_choices
                        )
                        if grant is not None:
                            # SGLang reports cumulative counts, including merged
                            # tokens. Measure before processors buffer or hide output.
                            usage = data.pop("usage", None)
                            total = None
                            if isinstance(usage, dict) and usage:
                                upstream_usage = usage
                                pt = lease_token_count(usage.get("prompt_tokens"))
                                if pt is not None:
                                    prompt_tokens_override = pt
                                total = lease_token_count(usage.get("completion_tokens"))
                            if has_output and total is None and upstream_usage:
                                # Earlier usage no longer covers the whole reply.
                                upstream_usage.pop("completion_tokens", None)
                                upstream_usage.pop("total_tokens", None)
                            produced = (
                                max(0, total - counted) if total is not None else int(has_output)
                            )
                            try:
                                counted = grant.observe(produced)
                            except OSError as exc:
                                abandoned = True  # Losing the grant says nothing about the key.
                                raise aiohttp.ClientConnectionError("Nimbus lease lost") from exc
                        if not saw_output and has_output:
                            saw_output = True
                            report_first_token(active_slot)

                        # Process output format (returns a list of chunks)
                        processed_chunks = processor.process_stream_chunk(data)
                        # Generated and billed upstream, but never relayed: told
                        # before this frame's output goes on, so a stream cut
                        # off after it is billed for it too.
                        withheld = processor.take_withheld()
                        if withheld:
                            content_text.append(withheld)
                            report_withheld_output(withheld)

                        for p_chunk in processed_chunks:
                            formatted = format_and_yield(p_chunk)
                            if formatted:
                                yield formatted

                    except (json.JSONDecodeError, RecursionError):
                        data_str = without_key(data_str)
                        logger.warning(f"[OpenAICompat] Failed to parse chunk: {data_str[:100]}")

            if not saw_done and not saw_terminal_finish_reason:
                # A clean TCP/HTTP EOF is not proof that generation completed.
                # Surfacing it as an upstream error keeps partial content
                # observable without fabricating a normal final chunk + [DONE].
                raise aiohttp.ClientError(_INCOMPLETE_STREAM_ERROR)
            if grant is not None:
                complete_lease(grant, counted, upstream_usage, prompt_tokens_override)
        except UpstreamStreamIdleError as exc:
            # The mid-stream idle detector fired. Mute the key and propagate --
            # the router charges the endpoint a ``stream_exception``, which is
            # the whole point: a wedged replica has to stop being selected.
            stream_error = True
            logger.warning(
                "upstream_stream_idle",
                extra={
                    "event": "upstream_stream_idle",
                    "model": self.config.id,
                    "provider": self.config.provider,
                    "endpoint_id": stream_endpoint_id,
                    "idle_seconds": exc.idle_seconds,
                    "frames": exc.frames,
                },
            )
            raise
        except TimeoutError as exc:
            # A socket-level read timeout, i.e. the optional first-byte budget.
            # It used to be swallowed here and the stream capped with a normal
            # flush + [DONE], which handed the caller a truncated answer dressed
            # as a complete one and told the router nothing. Re-raised as the
            # same distinct fault so both timers land in one place.
            stream_error = True
            sock_read = getattr(stream_timeout, "sock_read", None) if stream_timeout else None
            raise UpstreamStreamIdleError(
                float(sock_read) if sock_read else 0.0,
                endpoint_id=stream_endpoint_id,
            ) from exc
        except aiohttp.ClientError as exc:
            # Mid-stream upstream I/O failure (disconnect, ClientPayloadError):
            # mute the key, then propagate to the client as before.
            stream_error = True
            # An error *frame* names a status, and a 4xx one is the caller's
            # request being refused -- the key is healthy and muting it would
            # sideline a working credential over someone else's bad request.
            # Hand the pool the real status and let its own policy decide;
            # everything statusless keeps the historical 0 ("non-HTTP failure").
            # ``UpstreamStreamError`` subclasses ``aiohttp.ClientError``, which
            # is how an error frame reaches this handler at all.
            if isinstance(exc, UpstreamStreamError):
                stream_error_status = exc.status
                stream_refusal = exc.refusal
            raise
        except (asyncio.CancelledError, GeneratorExit):
            abandoned = True
            raise
        finally:
            # The outbound slot was held for the whole generation, not just the
            # response open, so it comes back here — on every exit path this
            # ``finally`` covers, client disconnect and mid-stream error
            # included. Released with the same outcome as the lease, and
            # unconditionally on the pool: a pool-less adapter still holds one.
            slot_status: int | None
            release_status: int | None
            if abandoned:
                slot_status = release_status = None
            elif stream_error:
                # An error frame's own status, so a 429 one shrinks the AIMD
                # limit as a 429 response would; 0 for everything statusless.
                release_status = stream_error_status if stream_error_status else 0
                slot_status = refusal_status(release_status, stream_refusal)
            else:
                slot_status = release_status = 200
            if active_slot is not None:
                active_slot.release(status_code=slot_status)
            if isinstance(active_lease, _OwnedKeyLease):
                active_lease.pool.release(active_lease.lease, status_code=release_status)
                logger.debug(
                    "key_pool_active_affinities",
                    extra={
                        "event": "key_pool_active_affinities",
                        "provider": self.config.provider,
                        "count": active_lease.pool.affinity_count(),
                    },
                )
            elif active_lease is not None and self._key_pool is not None:
                self._key_pool.release(active_lease, status_code=release_status)
                logger.debug(
                    "key_pool_active_affinities",
                    extra={
                        "event": "key_pool_active_affinities",
                        "provider": self.config.provider,
                        "count": self._key_pool.affinity_count(),
                    },
                )

            if grant is not None and stream_iter is not None:
                # Also close when the primed frame failed or the downstream
                # consumer stopped pulling before the next read.
                await stream_iter.aclose()

        # Flush processor buffer at end of stream
        # This is crucial for buffered tool calls (e.g. GLM XML, Qwen XML)
        final_chunks = processor.flush()
        withheld = processor.take_withheld()
        if withheld:
            content_text.append(withheld)
            report_withheld_output(withheld)
        for p_chunk in final_chunks:
            formatted = format_and_yield(p_chunk)
            if formatted:
                yield formatted

        # Final usage and done sentinel. Some providers stream tool calls but
        # report finish_reason="stop"; normalize those to "tool_calls". Do NOT
        # override a "length" finish -- a tool call truncated at max_tokens must
        # stay "length" so the client sees max_tokens (truncated/unparseable
        # arguments) rather than a spuriously complete tool_use.
        if saw_tool_calls and finish_reason in (None, "", "stop"):
            finish_reason = "tool_calls"
        if upstream_usage:
            usage_info = self._usage_normalizer(upstream_usage)
            final_usage = usage_info.to_dict()
        else:
            usage_info = None
            final_usage = self._build_fallback_usage(
                messages=cleaned_messages,
                total_content=content_text.text,
                prompt_tokens_override=prompt_tokens_override,
                tool_text=tool_text.text,
            )
        final_chunk = self._build_final_chunk(
            usage=final_usage,
            finish_reason=finish_reason,
            usage_info=usage_info,
            upstream_provider=upstream_provider_name,
            matched_stop=matched_stop,
        )
        yield final_chunk
        yield done_sentinel()

    async def _stream_prepared_batched(
        self,
        *,
        url: str,
        payload: dict[str, Any],
        cleaned_messages: list[dict[str, Any]],
        reasoning_asked: bool,
        grant: ClientLease | None,
        output_cap: int | None,
        stream_timeout: aiohttp.ClientTimeout | None,
        request_headers: dict[str, str] | None,
        chat_cfg: dict[str, Any] | None,
        msg_cfg: dict[str, Any] | None,
    ) -> AsyncGenerator[Any, None]:
        """Raw-bytes buffer-batched stream path feeding TCP chunks straight into StreamFrameCodec."""
        is_messages = msg_cfg is not None
        if is_messages:
            assert msg_cfg is not None
            codec: Any = create_openai_to_anthropic_stream_codec(
                model=msg_cfg["model"],
                input_tokens_estimate=msg_cfg.get("input_tokens_estimate", 0),
                stop_sequences=msg_cfg.get("stop_sequences"),
                reasoning_asked=reasoning_asked,
            )
            usage_sink: dict[str, Any] | None = msg_cfg.get("usage_sink")
        else:
            assert chat_cfg is not None
            codec = create_chat_stream_codec(
                model=self.config.id,
                completion_id=chat_cfg["completion_id"],
                serializer_mode=chat_cfg["serializer_mode"],
                response_model=chat_cfg.get("response_model"),
                reasoning_asked=reasoning_asked,
                emit_done_sentinel=False,
                suppress_empty_terminal=True,
            )
            usage_sink = None

        upstream_usage: dict[str, Any] | None = None
        prompt_tokens_override: int | None = None
        counted = 0
        saw_done = False

        primed: bytes | None = None
        stream_iter: AsyncIterator[bytes] | None = None
        active_lease = None
        active_slot: UpstreamSlot | None = None

        async for it, lease, first, slot in self._open_stream_with_pool(
            url,
            payload,
            timeout=stream_timeout,
            **({"grant": grant} if grant is not None else {}),
            **({"request_headers": request_headers} if request_headers else {}),
            raw_bytes=True,
        ):
            stream_iter = it
            active_lease = lease
            active_slot = slot
            primed = first
            break

        def without_key(text: str) -> str:
            key = active_lease.api_key if isinstance(active_lease, _OwnedKeyLease) else None
            return mask_sent_keys(text, self._build_headers(key))

        idle_timeout = get_stream_idle_timeout_seconds()
        stream_endpoint_id = getattr(self.config, "endpoint_id", None) or self.config.provider

        def _populate_messages_usage_sink() -> None:
            if not is_messages or usage_sink is None:
                return
            from serving.adapters.anthropic_translator import (
                OPENAI_USAGE_SINK_KEY,
                ROUTING_SINK_KEY,
                merge_stream_routing_chunk,
                openai_usage_record,
            )

            final_msg = codec.final_message()
            ant_usage = final_msg.get("usage")
            if isinstance(ant_usage, dict):
                usage_sink.update(ant_usage)
            usage_info = self._usage_normalizer(upstream_usage) if upstream_usage else None
            if usage_info is not None:
                usage_sink[OPENAI_USAGE_SINK_KEY] = openai_usage_record(usage_info.to_dict())
            routing: dict[str, Any] = {
                "provider": self.config.provider,
                "base_url": self.config.base_url,
                "endpoint_id": getattr(self.config, "endpoint_id", None) or self.config.provider,
            }
            if usage_info is not None and usage_info.upstream_cost_usd is not None:
                routing["upstream_cost_usd"] = usage_info.upstream_cost_usd
            self._augment_routing(
                routing,
                upstream_provider=getattr(codec, "upstream_provider", None),
            )
            cur_r = usage_sink.get(ROUTING_SINK_KEY)
            merged_r, _ = merge_stream_routing_chunk(
                cur_r if isinstance(cur_r, dict) else None, routing
            )
            usage_sink[ROUTING_SINK_KEY] = merged_r

        def _apply_step_usage_and_grant(step_obj: Any) -> None:
            nonlocal upstream_usage, prompt_tokens_override, counted, abandoned
            if step_obj.usage_snapshot:
                upstream_usage = dict(step_obj.usage_snapshot)
                pt = lease_token_count(upstream_usage.get("prompt_tokens"))
                if pt is not None:
                    prompt_tokens_override = pt
                if is_messages and usage_sink is not None:
                    from serving.adapters.anthropic_translator import (
                        OPENAI_USAGE_SINK_KEY,
                        openai_usage_record,
                    )

                    usage_sink[OPENAI_USAGE_SINK_KEY] = openai_usage_record(
                        self._usage_normalizer(upstream_usage).to_dict()
                    )
            if grant is not None:
                comp = getattr(step_obj, "usage_completion_tokens", None)
                trailing = getattr(step_obj, "trailing_output_frames", None)
                if trailing is None:
                    total = (
                        lease_token_count(step_obj.usage_snapshot.get("completion_tokens"))
                        if step_obj.usage_snapshot
                        else None
                    )
                    frame_out = getattr(step_obj, "output_frame_count", None)
                    if frame_out is None:
                        frame_out = 1 if step_obj.downstream_bytes else 0
                    comp = total
                    trailing = 0 if total is not None else frame_out
                if trailing > 0 and upstream_usage:
                    upstream_usage.pop("completion_tokens", None)
                    upstream_usage.pop("total_tokens", None)
                delta_usage = max(0, comp - counted) if comp is not None else 0
                produced = delta_usage + trailing
                if produced or comp is not None:
                    try:
                        counted = grant.observe(produced)
                    except OSError as exc:
                        abandoned = True
                        raise aiohttp.ClientConnectionError("Nimbus lease lost") from exc

        stream_error = False
        stream_error_status: int | None = None
        stream_refusal = ""
        abandoned = False
        idle_timer = ReusableTimeout() if idle_timeout is not None else None
        loop = asyncio.get_running_loop()
        data_frames_seen = 0
        idle_wait_s = 0.0
        next_raw = stream_iter.__anext__ if stream_iter is not None else None
        pending_first = primed
        try:
            while True:
                if pending_first is not None:
                    raw_chunk = pending_first
                    pending_first = None
                elif next_raw is None:
                    break
                elif idle_timeout is not None and idle_timer is not None:
                    remaining = idle_timeout - idle_wait_s
                    if remaining <= 0.0:
                        raise UpstreamStreamIdleError(
                            idle_timeout,
                            endpoint_id=stream_endpoint_id,
                            frames=data_frames_seen,
                        )
                    t_wait = loop.time()
                    try:
                        with idle_timer.arm(remaining):
                            raw_chunk = await next_raw()
                    except StopAsyncIteration:
                        break
                    except TimeoutError as exc:
                        raise UpstreamStreamIdleError(
                            idle_timeout,
                            endpoint_id=stream_endpoint_id,
                            frames=data_frames_seen,
                        ) from exc
                    idle_wait_s += loop.time() - t_wait
                else:
                    try:
                        raw_chunk = await next_raw()
                    except StopAsyncIteration:
                        break

                try:
                    step = codec.feed_chunk(raw_chunk)
                except SSEFrameTooLarge as exc:
                    raise UpstreamPayloadTooLarge(str(exc)) from exc

                step_data_frames = getattr(step, "data_frame_count", 0)
                if step_data_frames > 0:
                    data_frames_seen += step_data_frames
                    idle_wait_s = 0.0
                elif (
                    idle_timeout is not None
                    and data_frames_seen > 0
                    and idle_wait_s >= idle_timeout
                ):
                    raise UpstreamStreamIdleError(
                        idle_timeout,
                        endpoint_id=stream_endpoint_id,
                        frames=data_frames_seen,
                    )

                if step.saw_first_token:
                    report_first_token(active_slot)
                if step.saw_hidden_reasoning:
                    report_hidden_reasoning(output_cap)
                _apply_step_usage_and_grant(step)

                if step.terminal == "error":
                    err_status, err_msg = (
                        step.pre_commit_error
                        or getattr(codec, "last_error", None)
                        or (502, "Upstream reported an error mid-stream")
                    )
                    if step.downstream_bytes:
                        # Flush valid pre-error frames (Chat) or abort close frames
                        # (Messages) before raising UpstreamStreamError so prior
                        # content in the same TCP read is never lost.
                        pre_step = (
                            step
                            if is_messages
                            else StreamBatchStep(
                                downstream_bytes=step.downstream_bytes,
                                content_delta=step.content_delta,
                                reasoning_delta=step.reasoning_delta,
                                tool_call_deltas=step.tool_call_deltas,
                                saw_first_token=step.saw_first_token,
                                saw_hidden_reasoning=step.saw_hidden_reasoning,
                                usage_snapshot=step.usage_snapshot,
                                routing_meta=step.routing_meta,
                                terminal="open",
                                output_frame_count=getattr(step, "output_frame_count", 0),
                            )
                        )
                        yield CodecBatch(step.downstream_bytes, pre_step, codec)
                    raise UpstreamStreamError(
                        without_key(err_msg or "Upstream reported an error mid-stream"),
                        int(err_status) if err_status else 502,
                        refusal_text(getattr(codec, "last_error_raw", None)),
                    )

                if step.terminal == "done":
                    saw_done = True
                    if grant is not None:
                        complete_lease(grant, counted, upstream_usage, prompt_tokens_override)
                    _populate_messages_usage_sink()

                if (
                    step.downstream_bytes
                    or step.routing_meta
                    or step.saw_first_token
                    or step.terminal != "open"
                ):
                    yield CodecBatch(step.downstream_bytes, step, codec)

                if saw_done:
                    break

            if not saw_done:
                eof_step = codec.flush_eof()
                if eof_step.saw_first_token:
                    report_first_token(active_slot)
                if eof_step.saw_hidden_reasoning:
                    report_hidden_reasoning(output_cap)
                _apply_step_usage_and_grant(eof_step)
                if eof_step.terminal == "error":
                    err_status, err_msg = (
                        eof_step.pre_commit_error
                        or getattr(codec, "last_error", None)
                        or (502, "Upstream reported an error mid-stream")
                    )
                    if eof_step.downstream_bytes:
                        pre_eof_step = (
                            eof_step
                            if is_messages
                            else StreamBatchStep(
                                downstream_bytes=eof_step.downstream_bytes,
                                content_delta=eof_step.content_delta,
                                reasoning_delta=eof_step.reasoning_delta,
                                tool_call_deltas=eof_step.tool_call_deltas,
                                saw_first_token=eof_step.saw_first_token,
                                saw_hidden_reasoning=eof_step.saw_hidden_reasoning,
                                usage_snapshot=eof_step.usage_snapshot,
                                routing_meta=eof_step.routing_meta,
                                terminal="open",
                                output_frame_count=getattr(eof_step, "output_frame_count", 0),
                            )
                        )
                        yield CodecBatch(eof_step.downstream_bytes, pre_eof_step, codec)
                    raise UpstreamStreamError(
                        without_key(err_msg or "Upstream reported an error mid-stream"),
                        int(err_status) if err_status else 502,
                        refusal_text(getattr(codec, "last_error_raw", None)),
                    )
                if eof_step.terminal == "done":
                    if grant is not None:
                        complete_lease(grant, counted, upstream_usage, prompt_tokens_override)
                    _populate_messages_usage_sink()
                if eof_step.downstream_bytes or eof_step.routing_meta or eof_step.saw_first_token:
                    yield CodecBatch(eof_step.downstream_bytes, eof_step, codec)
                if eof_step.terminal == "incomplete":
                    raise aiohttp.ClientError(_INCOMPLETE_STREAM_ERROR)
        except UpstreamStreamIdleError:
            stream_error = True
            if is_messages:
                aborted_bytes = codec.abort()
                if aborted_bytes:
                    yield CodecBatch(
                        aborted_bytes,
                        StreamBatchStep(downstream_bytes=aborted_bytes, terminal="error"),
                        codec,
                    )
            raise
        except TimeoutError as exc:
            stream_error = True
            if is_messages:
                aborted_bytes = codec.abort()
                if aborted_bytes:
                    yield CodecBatch(
                        aborted_bytes,
                        StreamBatchStep(downstream_bytes=aborted_bytes, terminal="error"),
                        codec,
                    )
            sock_read = getattr(stream_timeout, "sock_read", None) if stream_timeout else None
            raise UpstreamStreamIdleError(
                float(sock_read) if sock_read else 0.0,
                endpoint_id=stream_endpoint_id,
            ) from exc
        except aiohttp.ClientError as exc:
            stream_error = True
            if isinstance(exc, UpstreamStreamError):
                stream_error_status = exc.status
                stream_refusal = exc.refusal
            if is_messages:
                aborted_bytes = codec.abort()
                if aborted_bytes:
                    yield CodecBatch(
                        aborted_bytes,
                        StreamBatchStep(downstream_bytes=aborted_bytes, terminal="error"),
                        codec,
                    )
            raise
        except (asyncio.CancelledError, GeneratorExit):
            abandoned = True
            raise
        except Exception:
            if is_messages:
                aborted_bytes = codec.abort()
                if aborted_bytes:
                    yield CodecBatch(
                        aborted_bytes,
                        StreamBatchStep(downstream_bytes=aborted_bytes, terminal="error"),
                        codec,
                    )
            raise
        finally:
            if idle_timer is not None:
                idle_timer.close()
            if abandoned:
                slot_status: int | None = None
                release_status: int | None = None
            elif stream_error:
                release_status = stream_error_status if stream_error_status else 0
                slot_status = refusal_status(release_status, stream_refusal)
            else:
                slot_status = release_status = 200
            if active_slot is not None:
                active_slot.release(status_code=slot_status)
            if isinstance(active_lease, _OwnedKeyLease):
                active_lease.pool.release(active_lease.lease, status_code=release_status)
            elif active_lease is not None and self._key_pool is not None:
                self._key_pool.release(active_lease, status_code=release_status)
            if stream_iter is not None:
                await stream_iter.aclose()

        if is_messages:
            return

        # Emit single canonical final usage + finish_reason chunk + [DONE] for Chat.
        final_msg = codec.final_message()
        choice0 = (final_msg.get("choices") or [{}])[0]
        msg_obj = choice0.get("message") or {}
        finish_reason = choice0.get("finish_reason") or "stop"
        tool_calls_final = msg_obj.get("tool_calls") or []
        if tool_calls_final and finish_reason in (None, "", "stop"):
            finish_reason = "tool_calls"
        if upstream_usage:
            usage_info = self._usage_normalizer(upstream_usage)
            final_usage = usage_info.to_dict()
        else:
            usage_info = None
            total_content = (msg_obj.get("content") or "") + (
                msg_obj.get("reasoning_content") or ""
            )
            tool_pieces = []
            for tc in tool_calls_final:
                fn = tc.get("function") or {}
                tool_pieces.append(fn.get("name") or "")
                tool_pieces.append(fn.get("arguments") or "")
            final_usage = self._build_fallback_usage(
                messages=cleaned_messages,
                total_content=total_content,
                prompt_tokens_override=prompt_tokens_override,
                tool_text="".join(tool_pieces),
            )
        final_chunk = self._build_final_chunk(
            usage=final_usage,
            finish_reason=finish_reason,
            usage_info=usage_info,
            upstream_provider=getattr(codec, "upstream_provider", None),
            matched_stop=getattr(codec, "matched_stop", None),
        )
        yield final_chunk
        yield done_sentinel()

    def _build_embeddings_url(self) -> str:
        """Build full endpoint URL for embeddings."""
        base = (self.config.base_url or "").rstrip("/")
        override = self.config.embeddings_path
        if override:
            return f"{base}/{override.lstrip('/')}"
        if base.endswith("/v1"):
            return f"{base}/embeddings"
        return f"{base}/v1/embeddings"

    async def embeddings(self, input_data: str | list[str], **params: Any) -> dict[str, Any]:
        """Execute an embedding request against the upstream API.

        Args:
            input_data: Text string or list of strings to embed.
            **params: Optional parameters (encoding_format, dimensions).

        Returns:
            OpenAI-compatible embedding response dict.
        """
        payload: dict[str, Any] = {
            "model": self._get_model_identifier(),
            "input": input_data,
        }
        if params.get("encoding_format"):
            payload["encoding_format"] = params["encoding_format"]
        if params.get("dimensions"):
            payload["dimensions"] = params["dimensions"]

        url = self._build_embeddings_url()

        logger.debug(f"[OpenAICompat] POST {loggable_url(url)} model={payload['model']}")

        return await self._post_with_pool(
            url, payload, max_body_bytes=embeddings_response_limit(input_data)
        )

    async def _chat_completion_from_stream(
        self, messages: list[dict[str, Any]], params: dict[str, Any]
    ) -> dict[str, Any]:
        """Buffer the SGLang stream while reporting progress on the lease."""
        logprob_tokens: list[Any] = []
        text: list[str] = []
        reasoning: list[str] = []
        calls: dict[int, dict[str, Any]] = {}
        finish_reason = "stop"
        usage: dict[str, Any] | None = None
        stream_routing: dict[str, Any] | None = None
        matched_stop: str | None = None
        stream = self.stream_chat_completion(messages, **{**params, "stream": True})
        async with aclosing(stream) as chunks:
            async for chunk in chunks:
                if not isinstance(chunk, dict):
                    continue
                if isinstance(chunk.get("usage"), dict) and chunk["usage"]:
                    usage = chunk["usage"]
                if isinstance(chunk.get("_routing"), dict):
                    stream_routing = {**(stream_routing or {}), **chunk["_routing"]}
                matched_stop = chunk.get(MATCHED_STOP_KEY) or matched_stop
                for choice in chunk.get("choices") or ():
                    if not isinstance(choice, dict):
                        continue
                    delta = choice.get("delta") or {}
                    if isinstance(delta.get("content"), str):
                        text.append(delta["content"])
                    thought = extract_reasoning_text(delta)
                    if thought:
                        reasoning.append(thought)
                    for call in delta.get("tool_calls") or ():
                        _merge_tool_call(calls, call)
                    logprobs = choice.get("logprobs")
                    if isinstance(logprobs, dict) and isinstance(logprobs.get("content"), list):
                        logprob_tokens.extend(logprobs["content"])
                    if choice.get("finish_reason"):
                        finish_reason = choice["finish_reason"]
        tool_calls = [calls[index] for index in sorted(calls)]
        response = self.format_response(
            content="".join(text) if text or not tool_calls else None,
            model=self.config.id,
            tool_calls=tool_calls or None,
            reasoning_content="".join(reasoning) if reasoning else None,
            finish_reason=finish_reason,
        )
        if logprob_tokens:
            response["choices"][0]["logprobs"] = {"content": logprob_tokens}
        if usage is not None:
            response["usage"] = usage
        if stream_routing and (set(stream_routing) - {"provider", "base_url", "endpoint_id"}):
            response["_routing"] = stream_routing
        if matched_stop:
            response[MATCHED_STOP_KEY] = matched_stop
        return response

    def _parse_completion_response(self, response: dict[str, Any]) -> dict[str, Any]:
        """Parse response into OpenAI-compatible format."""
        choice, message = unpack_first_choice(response, self.config.provider)
        finish_reason = choice.get("finish_reason") or "stop"
        if finish_reason in ("error", _ABORTED_FINISH_REASON):
            # A failure, never a finish, as in a stream: what was generated so
            # far must not pass for the model's answer.
            error = choice.get("error") or response.get("error")
            if not error:
                error = (
                    _ABORTED_ERROR
                    if finish_reason == _ABORTED_FINISH_REASON
                    else "Upstream reported that the generation failed"
                )
            raise UpstreamStreamError(_stream_error_message(error), _stream_error_status(error))
        tool_calls = extract_tool_calls(message)
        # Some providers report "stop" beside tool calls; never mask "length".
        if tool_calls and finish_reason == "stop":
            finish_reason = "tool_calls"

        usage = self._parse_usage(response.get("usage"))

        formatted = self.format_response(
            content=message.get("content", ""),
            model=self.config.id,
            usage=usage,
            tool_calls=tool_calls,
            reasoning_content=extract_reasoning_text(message),
            finish_reason=finish_reason,
        )
        if choice.get("logprobs") is not None:
            formatted["choices"][0]["logprobs"] = choice["logprobs"]
        if matched_stop := _matched_stop(choice):
            formatted[MATCHED_STOP_KEY] = matched_stop
        if routing := self._completion_routing(response, usage):
            formatted["_routing"] = routing
        return formatted

    def _completion_routing(
        self, response: dict[str, Any], usage: UsageInfo
    ) -> dict[str, Any] | None:
        """Return the ``_routing`` metadata of a non-streaming reply, if the provider has any."""
        del response, usage
        return None

    def _parse_usage(self, usage_data: dict[str, Any] | None) -> UsageInfo:
        """Parse usage information from response using the adapter's profile."""
        return self._usage_normalizer(usage_data or {})

    def _build_fallback_usage(
        self,
        *,
        messages: list[dict[str, Any]],
        total_content: str,
        prompt_tokens_override: int | None,
        tool_text: str = "",
    ) -> dict[str, int]:
        # Bounded: this runs on the event loop at the end of the stream, and the
        # prompt is the caller's size. Exact up to the inline bound, sampled past it.
        prompt_tokens = (
            int(prompt_tokens_override)
            if prompt_tokens_override is not None and prompt_tokens_override > 0
            else int(estimate_prompt_tokens_bounded(messages))
        )
        # The tool-text estimate intentionally skews low: it counts only the
        # function name + arguments text, not the per-call function-calling
        # scaffolding overhead (~4-11 tokens per call depending on the model).
        completion_tokens = int(estimate_text_tokens(total_content)) + int(
            estimate_text_tokens(tool_text)
        )
        return {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        }

    def _augment_routing(
        self,
        routing: dict[str, Any],
        *,
        upstream_provider: str | None = None,
    ) -> None:
        """Attach adapter-specific metadata onto an internal ``_routing`` dict."""
        del routing, upstream_provider

    def _build_final_chunk(
        self,
        *,
        usage: dict[str, Any],
        finish_reason: str,
        usage_info: UsageInfo | None = None,
        upstream_provider: str | None = None,
        matched_stop: str | None = None,
    ) -> dict[str, Any]:
        routing: dict[str, Any] = {
            "provider": self.config.provider,
            "base_url": self.config.base_url,
            "endpoint_id": getattr(self.config, "endpoint_id", None) or self.config.provider,
        }
        if usage_info is not None and usage_info.upstream_cost_usd is not None:
            routing["upstream_cost_usd"] = usage_info.upstream_cost_usd
        self._augment_routing(routing, upstream_provider=upstream_provider)

        chunk: dict[str, Any] = {
            "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": self.config.id,
            "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
            "usage": usage,
            "_routing": routing,
        }
        if matched_stop:
            chunk[MATCHED_STOP_KEY] = matched_stop
        return chunk
