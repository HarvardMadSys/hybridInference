"""Direct-Anthropic adapter (kind: anthropic).

Talks api.anthropic.com using x-api-key auth (no Vertex, no OAuth subscription).

Provides:
  - messages() / stream_messages()        Anthropic-format identity passthrough
                                          (Task 8 fills these in; placeholders
                                          raise NotImplementedError until then).
  - chat_completion() / stream_chat_completion()
                                          OpenAI-format northbound -> translates
                                          OpenAI -> Anthropic upstream using the
                                          existing claude_format helpers.

Sibling of the Vertex ClaudeAdapter (serving/adapters/claude.py); same forward
translation logic, different upstream auth/path.
"""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any

import aiohttp

from serving.http import (
    AsyncHTTPClient,
    UpstreamPayloadTooLarge,
    read_error_text,
    stream_timeout,
)
from serving.servers.sse import SSEFrameTooLarge, SSEMessage, SSEParser
from serving.stream import done_sentinel
from serving.utils import context as req_ctx
from serving.utils.errors import echoed_value
from serving.utils.logging import get_logger
from serving.utils.tokens import dispatched_output_cap

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator
    from contextlib import AbstractAsyncContextManager

from .base import BaseAdapter
from .claude_format import (
    ToolCallAccumulator,
    build_final_usage,
    convert_messages,
    convert_tool_choice,
    convert_tools,
    extract_system,
    handle_stream_event,
    is_output_event,
    map_stop_reason,
    parse_response_content,
    parse_usage,
)
from .dispatch_watch import report_first_token, report_hidden_reasoning
from .openai_compat import _key_pool_provider_label, completion_timeout_s
from .upstream_limiter import UpstreamSlot, upstream_slot

logger = get_logger(__name__)


def _feed(parser: SSEParser, raw: bytes) -> list[SSEMessage]:
    """Feed one read to *parser* and return the events it completed.

    The adapter's own loops appended every read to one buffer and searched all
    of it for the blank line that ends a frame: quadratic in a frame's length,
    and unbounded for an upstream that never ends one. :class:`SSEParser` keeps
    an unfinished frame as pieces and fails one past its limit, raised here as
    the ``UpstreamPayloadTooLarge`` the shared client raises for it.

    At a clean end of body, ``parser.flush()`` returns the event the upstream
    left without its terminating blank line -- usually ``message_delta`` /
    ``message_stop``, the output-token count and ``stop_reason``. An aborted
    read raises out of the read loop first, so a half-received frame is never
    parsed.
    """
    try:
        return parser.feed(raw)
    except SSEFrameTooLarge as exc:
        raise UpstreamPayloadTooLarge(str(exc)) from exc


async def _sse_events(source: AsyncIterator[bytes]) -> AsyncIterator[SSEMessage]:
    """Yield the SSE events of ``source``, the unterminated last one included (:func:`_feed`)."""
    parser = SSEParser()
    async for raw in source:
        for message in _feed(parser, raw):
            yield message
    for message in parser.flush():
        yield message


def _data_lines(message: SSEMessage) -> list[str]:
    """Return the payload of each ``data:`` line of *message*, stripped, blanks dropped."""
    return [line.strip() for line in message.data.split("\n") if line.strip()]


def _carries_output(message: SSEMessage) -> bool:
    """Return whether one passthrough event carries generated output.

    Stricter than ``claude_format.is_output_event``, which the converted streams
    use, because what it decides here is when a held place at a self-hosted
    engine is given back: an engine may open a content block before it has
    generated anything, and an empty block start is not a first token. A delta
    counts when it carries text, thinking or tool-call JSON; a block start when
    it opens a tool call or already carries text or thinking.
    """
    for payload in _data_lines(message):
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and _is_generated_output(event):
            return True
    return False


def _is_generated_output(event: dict[str, Any]) -> bool:
    """Return whether one parsed passthrough event carries generated output."""
    kind = event.get("type")
    if kind == "content_block_delta":
        part = event.get("delta")
        keys: tuple[str, ...] = ("text", "thinking", "partial_json")
    elif kind == "content_block_start":
        part = event.get("content_block")
        if isinstance(part, dict) and part.get("type") == "tool_use":
            return True
        keys = ("text", "thinking")
    else:
        return False
    return isinstance(part, dict) and any(
        isinstance(part.get(key), str) and part.get(key) for key in keys
    )


#: Content blocks of reasoning the stream bills as output but counts only in the
#: ``message_delta`` that ends it: omitted or summarized ``thinking``, and
#: ``redacted_thinking``.
_REASONING_BLOCKS = ("thinking", "redacted_thinking")


def _opens_reasoning(message: SSEMessage) -> bool:
    """Return whether one passthrough event opens a ``thinking`` or ``redacted_thinking`` block.

    Only a ``content_block_start`` can, so the deltas that make up nearly all of
    a stream are passed over without being parsed.
    """
    if message.event not in (None, "content_block_start"):
        return False
    for payload in _data_lines(message):
        if "content_block_start" not in payload:
            continue
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or event.get("type") != "content_block_start":
            continue
        block = event.get("content_block")
        if isinstance(block, dict) and block.get("type") in _REASONING_BLOCKS:
            return True
    return False


def _count_usage(message: SSEMessage, usage: dict[str, int]) -> None:
    """Fold the usage counts in one passthrough event into *usage*."""
    from serving.adapters.anthropic_translator import extract_anthropic_usage_from_sse

    frame = "".join(f"data: {line}\n" for line in _data_lines(message))
    if frame:
        extract_anthropic_usage_from_sse(f"{frame}\n".encode(), usage)


# -- What the native passthrough refuses ---------------------------------------
#
# The passthrough forwards the caller's body and ``anthropic-beta`` header. Some
# of what they can ask for runs on the provider's servers and is billed per use
# on top of tokens -- web search, web fetch, code execution containers, tool
# search, the advisor (a second model), MCP connectors, Agent Skills -- and none
# of it reaches the gateway's billing: the usage it reads is input and output
# tokens. Until the gateway can price that work, such a request is refused,
# before anything is sent, rather than served at the operator's expense.

#: Anthropic-defined tool types the *client* executes: Claude asks for the call
#: and the caller runs it, as with a custom tool, so the request costs only its
#: tokens. Every other ``type`` is refused, a future server tool included.
_CLIENT_TOOL_TYPE_PREFIXES = ("bash_", "text_editor_", "memory_", "computer_")
#: Top-level fields that set the provider's servers to work: MCP connectors, and
#: the code-execution container Agent Skills run in.
_SERVER_SIDE_FIELDS = ("mcp_servers", "container")
#: Betas that exist to enable that work.
_SERVER_TOOL_BETA_PREFIXES = (
    "mcp-client-",
    "code-execution-",
    "web-fetch-",
    "web-search-",
    "advisor-tool-",
    "skills-",
)


class ServerToolRefused(aiohttp.ClientResponseError):
    """A native request for provider-side tool work the gateway cannot bill.

    A 400 raised before anything is sent upstream: a ``ClientResponseError`` so
    ``/v1/messages`` answers ``invalid_request_error`` with its message, and the
    endpoint's breaker exempts it as the caller's request, as for any 4xx.
    """

    def __init__(self, message: str) -> None:
        super().__init__(
            request_info=None,  # type: ignore[arg-type]
            history=(),
            status=400,
            message=message,
        )

    def __str__(self) -> str:
        # ``ClientResponseError.__str__`` reads the request's URL, and there is
        # no request.
        return f"400, message={self.message!r}"


def refuse_server_tools(body: dict[str, Any], extra_headers: dict[str, str] | None) -> None:
    """Raise :class:`ServerToolRefused` when the request asks for a server-side tool.

    Checks the tools' ``type`` (custom tools and :data:`_CLIENT_TOOL_TYPE_PREFIXES`
    pass), the top-level :data:`_SERVER_SIDE_FIELDS` and the forwarded betas.
    """
    unsupported = "is not available through this gateway, which cannot bill the work it does"
    for name in _SERVER_SIDE_FIELDS:
        if body.get(name) is not None:
            raise ServerToolRefused(f"`{name}` {unsupported}.")
    tools = body.get("tools")
    if isinstance(tools, list):
        for index, tool in enumerate(tools):
            kind = tool.get("type") if isinstance(tool, dict) else None
            if kind is None or kind == "custom":
                continue
            if isinstance(kind, str) and kind.startswith(_CLIENT_TOOL_TYPE_PREFIXES):
                continue
            raise ServerToolRefused(
                f"tools.{index}: the server tool {echoed_value(kind)} {unsupported}. "
                "Define your own tool and run it instead."
            )
    betas = (extra_headers or {}).get("anthropic-beta") or ""
    for beta in (part.strip() for part in betas.split(",")):
        if beta.startswith(_SERVER_TOOL_BETA_PREFIXES):
            raise ServerToolRefused(f"The beta {echoed_value(beta)} {unsupported}.")


#: The ``anthropic-version`` values a batch item may carry upstream; the batch
#: profiles (serving/batch/profiles.py) are held to this set by a test.
_KNOWN_BATCH_VERSIONS = frozenset({"2023-06-01", "2026-10-21"})


class AnthropicAdapter(BaseAdapter):
    """Direct Anthropic Messages API adapter."""

    native_format = "anthropic"

    ANTHROPIC_VERSION = "2023-06-01"
    DEFAULT_BASE = "https://api.anthropic.com"

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _base_url(self) -> str:
        """Return the base URL, stripped of trailing slash."""
        return (self.config.base_url or self.DEFAULT_BASE).rstrip("/")

    def _upstream_url(self) -> str:
        """Return the full Anthropic Messages API endpoint URL."""
        return f"{self._base_url()}/v1/messages"

    def _upstream_model(self) -> str:
        """Return the upstream model identifier."""
        return self.config.provider_model_id or self.config.id

    def _api_version(self) -> str:
        """The ``anthropic-version`` to send: a batch item's own, else the fixed default.

        Only the Messages execution of a batch item publishes a version (the
        ``anthropic-version`` a Messages batch was created with, see
        ``serving.batch.profiles``), and only a known one is honoured; every
        other request keeps :attr:`ANTHROPIC_VERSION`.
        """
        requested = req_ctx.get().get(req_ctx.ANTHROPIC_VERSION)
        if isinstance(requested, str) and requested in _KNOWN_BATCH_VERSIONS:
            return requested
        return self.ANTHROPIC_VERSION

    def _upstream_headers(
        self, *, streaming: bool, extra_headers: dict[str, str] | None = None
    ) -> dict[str, str]:
        """Build request headers for upstream Anthropic API calls.

        ``extra_headers`` (e.g. forwarded ``anthropic-beta`` from the inbound
        request) are merged in first; our controlled headers (auth, content-type)
        always win on collision.
        """
        headers: dict[str, str] = dict(extra_headers) if extra_headers else {}
        headers.update(
            {
                "x-api-key": self.config.api_key or "",
                "anthropic-version": self._api_version(),
                "content-type": "application/json",
            }
        )
        if streaming:
            headers["accept"] = "text/event-stream"
            headers["accept-encoding"] = "identity"
        else:
            headers["accept"] = "application/json"
        return headers

    def _upstream_slot(self) -> AbstractAsyncContextManager[UpstreamSlot]:
        """Return a guard holding an outbound concurrency slot for the block.

        This adapter is single-key (``config.api_key``), so the bucket is fixed
        for the route. For a stream the guard must wrap the whole body
        iteration, not just the response open — concurrency is generations in
        flight. Entering it raises ``UpstreamSaturated`` when the provider
        account's allowance is already full, which the router turns into a
        fallback to another endpoint.
        """
        return upstream_slot(
            _key_pool_provider_label(self.config),
            self.config.api_key,
            base_url=self.config.base_url,
            deployment_type=self.config.deployment_type,
        )

    # ------------------------------------------------------------------
    # OpenAI-format northbound -> Anthropic upstream
    # ------------------------------------------------------------------

    async def chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> dict[str, Any]:
        """Execute a non-streaming chat completion request.

        Translates OpenAI-format input to Anthropic upstream format and
        converts the response back to OpenAI-compatible Chat Completion shape.

        Args:
            messages: Chat history in OpenAI-compatible format.
            **params: Parameters including system, max_tokens, temperature, etc.

        Returns:
            OpenAI-compatible response dictionary.
        """
        validated = self.validate_params(params)

        payload: dict[str, Any] = {
            "model": self._upstream_model(),
            "messages": convert_messages(await self._inline_remote_media(messages)),
            "max_tokens": validated.get("max_tokens", self.config.max_output_length),
        }

        sys_text = params.get("system") or extract_system(messages)
        if sys_text:
            payload["system"] = sys_text

        for k in ("temperature", "top_p"):
            if k in validated:
                payload[k] = validated[k]

        # top_k is never emitted by validate_params -- read the raw params
        # (same as openai_compat's supported-params passthrough).
        if "top_k" in params and "top_k" in self.config.supported_params:
            payload["top_k"] = params["top_k"]

        if "stop" in validated:
            payload["stop_sequences"] = validated["stop"]

        if params.get("tools") and self.config.supports_tools:
            converted_tools = convert_tools(params["tools"])
            if converted_tools:
                payload["tools"] = converted_tools
                if params.get("tool_choice") is not None:
                    convert_tool_choice(params["tool_choice"], payload)

        http = AsyncHTTPClient.shared()
        # retries=1 => exactly one attempt, NO retry: a messages POST is
        # non-idempotent (re-sending after a post-generation timeout or on a
        # deterministic 4xx double-bills / hammers a 429'd provider). Resilience
        # comes from the router's fallback chain (same policy as openai_compat).
        async with self._upstream_slot():
            upstream = await http.json_post_with_retry(
                self._upstream_url(),
                json=payload,
                headers=self._upstream_headers(streaming=False),
                timeout=aiohttp.ClientTimeout(total=completion_timeout_s()),
                retries=1,
            )

        # Translate Anthropic response -> OpenAI Chat Completion shape.
        text, tool_calls = parse_response_content(upstream.get("content", []))
        usage = parse_usage(upstream.get("usage", {}))
        finish_reason = map_stop_reason(upstream.get("stop_reason", "end_turn"))

        return self.format_response(
            content=text or None,
            model=self.config.id,
            usage=usage,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
        )

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> AsyncGenerator[str, None]:
        """Execute a streaming chat completion request.

        Translates OpenAI-format input to Anthropic SSE upstream format and
        converts Anthropic SSE events to OpenAI-compatible delta chunks.

        Yields SSE-formatted chunks compatible with OpenAI clients.
        """
        validated = self.validate_params(params)

        payload: dict[str, Any] = {
            "model": self._upstream_model(),
            "messages": convert_messages(await self._inline_remote_media(messages)),
            "max_tokens": validated.get("max_tokens", self.config.max_output_length),
            "stream": True,
        }

        sys_text = params.get("system") or extract_system(messages)
        if sys_text:
            payload["system"] = sys_text

        for k in ("temperature", "top_p"):
            if k in validated:
                payload[k] = validated[k]

        # top_k is never emitted by validate_params -- read the raw params, as
        # chat_completion does.
        if "top_k" in params and "top_k" in self.config.supported_params:
            payload["top_k"] = params["top_k"]

        if "stop" in validated:
            payload["stop_sequences"] = validated["stop"]

        if params.get("tools") and self.config.supports_tools:
            converted_tools = convert_tools(params["tools"])
            if converted_tools:
                payload["tools"] = converted_tools
                if params.get("tool_choice") is not None:
                    convert_tool_choice(params["tool_choice"], payload)

        # What thinking this stream leaves out may cost: the max_tokens sent.
        output_cap = dispatched_output_cap(
            payload, "max_tokens", route_limit=self.config.max_output_length
        )
        http = AsyncHTTPClient.shared()
        session = await http._ensure_session()
        # No total (generation runs as long as it runs), but a bounded connect.
        timeout = stream_timeout()
        accum = ToolCallAccumulator()

        input_tokens = 0
        output_tokens = 0
        cache_read_input_tokens = 0
        cache_creation_input_tokens = 0
        cache_read_reported = False
        finish_reason = "stop"
        total_content = ""
        saw_output = False

        # The slot is chained onto the response context manager so it is held for
        # the whole body iteration below — a generation in flight, not just an
        # open response — and released on every exit, client disconnect included.
        async with (
            self._upstream_slot() as slot,
            session.post(
                self._upstream_url(),
                json=payload,
                headers=self._upstream_headers(streaming=True),
                timeout=timeout,
            ) as resp,
        ):
            if resp.status >= 400:
                error_body = await read_error_text(resp)
                raise aiohttp.ClientResponseError(
                    request_info=resp.request_info,
                    history=resp.history,
                    status=resp.status,
                    message=error_body[:500],
                    headers=resp.headers,
                )
            async for message in _sse_events(resp.content.iter_any()):
                for payload in _data_lines(message):
                    try:
                        evt = json.loads(payload)
                    except json.JSONDecodeError:
                        continue

                    # Before the handler keeps a tool call's JSON back: a
                    # router waiting on a first token must hear it now.
                    if not saw_output and is_output_event(evt):
                        saw_output = True
                        report_first_token(slot)

                    result = handle_stream_event(evt, accum)

                    if result.hidden_reasoning:
                        report_hidden_reasoning(output_cap)
                    if result.input_tokens:
                        input_tokens = result.input_tokens
                    if result.output_tokens:
                        output_tokens = result.output_tokens
                    if result.cache_read_tokens:
                        cache_read_input_tokens = result.cache_read_tokens
                    if result.cache_read_reported:
                        cache_read_reported = True
                    if result.cache_write_tokens:
                        cache_creation_input_tokens = result.cache_write_tokens

                    if result.text_delta:
                        total_content += result.text_delta
                        yield self.format_stream_chunk(result.text_delta, self.config.id)

                    if result.finish_reason:
                        finish_reason = result.finish_reason

        # Always emit final usage chunk and [DONE] after upstream closes,
        # even if message_stop was never received (truncated upstream).
        completed_tools = accum.get_completed()
        if completed_tools:
            yield self.format_tool_chunk(completed_tools, self.config.id)
            # Do NOT override a "length" finish: a tool call truncated at
            # max_tokens must stay "length" so the client sees max_tokens
            # (truncated/unparseable arguments) rather than a spuriously
            # complete tool call (same policy as openai_compat).
            if finish_reason in (None, "", "stop"):
                finish_reason = "tool_calls"

        usage_obj = build_final_usage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_input_tokens=cache_read_input_tokens,
            cache_creation_input_tokens=cache_creation_input_tokens,
            cache_read_reported=cache_read_reported,
        )
        final_chunk: dict[str, Any] = {
            "id": f"chatcmpl-{int(time.time() * 1000)}",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": self.config.id,
            "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
            "usage": usage_obj,
        }
        yield f"data: {json.dumps(final_chunk)}\n\n"
        yield done_sentinel()

    # ------------------------------------------------------------------
    # Anthropic-format northbound -> identity passthrough
    # ------------------------------------------------------------------

    async def messages(
        self,
        body: dict[str, Any],
        *,
        request_id: str,
        usage_sink: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Anthropic-format identity passthrough -> api.anthropic.com/v1/messages.

        ``usage_sink`` is accepted for interface compatibility and left empty:
        the response's own Anthropic usage is all there is, with thinking
        already counted in ``output_tokens`` and no separate reasoning count.

        Raises:
            ServerToolRefused: The request asks for a server-side tool
                (:func:`refuse_server_tools`); nothing was sent.
        """
        refuse_server_tools(body, extra_headers)
        forward = dict(body)
        forward["model"] = self._upstream_model()
        if isinstance(body.get("messages"), list):
            forward["messages"] = await self._inline_remote_anthropic_media(body["messages"])

        http = AsyncHTTPClient.shared()
        # retries=1: non-idempotent POST, see chat_completion.
        async with self._upstream_slot():
            return await http.json_post_with_retry(
                self._upstream_url(),
                json=forward,
                headers=self._upstream_headers(streaming=False, extra_headers=extra_headers),
                timeout=aiohttp.ClientTimeout(total=completion_timeout_s()),
                retries=1,
            )

    async def stream_messages(
        self,
        body: dict[str, Any],
        *,
        request_id: str,
        usage_sink: dict[str, int] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> AsyncGenerator[bytes, None]:
        """Anthropic-format streaming identity passthrough.

        Forwards raw upstream SSE bytes to the caller and accumulates the
        per-event usage counts into ``usage_sink`` so the router can
        record them in DB logging once the stream completes.

        The caller's ``max_tokens`` goes upstream as it is, not clamped to the
        route's ``max_output_length``. A ``thinking`` or ``redacted_thinking``
        block is reported to the dispatch record with that ``max_tokens``
        (``dispatch_watch.report_hidden_reasoning``), before the client can have
        it: its text is omitted or a summary, but all of it is billed as output,
        counted only in the ``message_delta`` that ends the stream.

        Raises:
            ServerToolRefused: The request asks for a server-side tool
                (:func:`refuse_server_tools`); nothing was sent.
        """
        refuse_server_tools(body, extra_headers)
        forward = dict(body)
        forward["model"] = self._upstream_model()
        if isinstance(body.get("messages"), list):
            forward["messages"] = await self._inline_remote_anthropic_media(body["messages"])
        forward["stream"] = True
        # The most output the upstream may generate: what the caller sent, which
        # is what it honours; the route's limit only for a body without one.
        output_cap = dispatched_output_cap(
            forward, "max_tokens", route_limit=self.config.max_output_length
        )

        http = AsyncHTTPClient.shared()
        session = await http._ensure_session()
        # No total (generation runs as long as it runs), but a bounded connect.
        timeout = stream_timeout()

        usage = {
            "input_tokens": 0,
            "output_tokens": 0,
        }

        # Slot held for the whole passthrough stream; see stream_chat_completion.
        async with (
            self._upstream_slot() as slot,
            session.post(
                self._upstream_url(),
                json=forward,
                headers=self._upstream_headers(streaming=True, extra_headers=extra_headers),
                timeout=timeout,
            ) as resp,
        ):
            if resp.status >= 400:
                error_body = await read_error_text(resp)
                raise aiohttp.ClientResponseError(
                    request_info=resp.request_info,
                    history=resp.history,
                    status=resp.status,
                    message=error_body[:500],
                    headers=resp.headers,
                )
            parser = SSEParser()
            saw_output = False
            reasoning_reported = False

            def read(messages: list[SSEMessage]) -> None:
                # A self-hosted engine behind this route frees its queue's place
                # for the next request the moment it starts answering.
                nonlocal saw_output, reasoning_reported
                if not saw_output and any(_carries_output(message) for message in messages):
                    saw_output = True
                    report_first_token(slot)
                for message in messages:
                    _count_usage(message, usage)
                    if not reasoning_reported and _opens_reasoning(message):
                        reasoning_reported = True
                        report_hidden_reasoning(output_cap)

            async for chunk in resp.content.iter_any():
                # Read before the bytes go on, not when the caller next pulls:
                # this generator sleeps at the yield. They go on verbatim.
                read(_feed(parser, chunk))
                yield chunk
            # Clean EOF with the last event left unterminated: complete it for
            # usage extraction, or this request's output tokens go uncounted.
            # Only our accounting needs this -- the client already received
            # those bytes verbatim above, so nothing is added to the wire.
            read(parser.flush())

        if usage_sink is not None:
            usage_sink.update(usage)
