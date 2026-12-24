"""Direct-Anthropic adapter (kind: anthropic).

Talks api.anthropic.com using x-api-key auth (no Vertex, no OAuth subscription).

Provides:
  - messages() / stream_messages()        Anthropic-format identity passthrough
  - chat_completion() / stream_chat_completion()
                                          OpenAI-format northbound -> translates
                                          OpenAI -> Anthropic upstream using the
                                          existing claude_format helpers.

Sibling of the Vertex ClaudeAdapter (serving/adapters/claude.py); same forward
translation logic, different upstream auth/path.
"""

from __future__ import annotations

import json
import re
import time
from typing import TYPE_CHECKING, Any

import aiohttp

from serving.http import (
    AsyncHTTPClient,
    SentKeyMask,
    UpstreamPayloadTooLarge,
    read_error_text,
    stream_timeout,
    upstream_status_error,
)
from serving.servers.sse import SSEFrameTooLarge, SSEMessage, SSEParser
from serving.stream import StreamChunk, done_sentinel, new_completion_id
from serving.utils import context as req_ctx
from serving.utils.errors import echoed_value
from serving.utils.logging import get_logger
from serving.utils.tokens import dispatched_output_cap

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Iterator
    from contextlib import AbstractAsyncContextManager

from .anthropic_translator import extract_anthropic_usage_from_event
from .base import BaseAdapter
from .claude_format import (
    USAGE_EVENTS,
    ToolCallAccumulator,
    build_final_usage,
    convert_messages,
    convert_stop,
    convert_tool_choice,
    convert_tools,
    extract_system,
    handle_stream_event,
    is_output_event,
    map_stop_reason,
    parse_response_content,
    parse_usage,
    report_usage_so_far,
)
from .dispatch_watch import report_first_token, report_hidden_reasoning
from .openai_compat import _INCOMPLETE_STREAM_ERROR, completion_timeout_s, idle_bounded
from .upstream_limiter import UpstreamSlot, single_key_upstream_slot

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
        except (json.JSONDecodeError, ValueError, RecursionError):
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
        except (json.JSONDecodeError, ValueError, RecursionError):
            continue
        if not isinstance(event, dict) or event.get("type") != "content_block_start":
            continue
        block = event.get("content_block")
        if isinstance(block, dict) and block.get("type") in _REASONING_BLOCKS:
            return True
    return False


#: Anthropic SSE event types that never carry token usage counts.
#: Any other ``event:`` label -- including ``message_start``, ``message_delta``,
#: missing/default ``message``, or a compatible upstream's custom label such as
#: ``completion`` -- still runs through payload inspection so usage is never
#: silently dropped.
_NON_USAGE_EVENTS = frozenset(
    {
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "message_stop",
        "ping",
        "error",
    }
)


#: The events an answer is made of. Anything else in the stream may be an error:
#: an ``error`` event, one without a name, or a body that is no event stream.
_ANSWER_EVENTS = (
    "content_block_delta",
    "content_block_start",
    "content_block_stop",
    "message_start",
    "message_delta",
    "message_stop",
    "ping",
)
_ANSWER_EVENT_STARTS = tuple(f"event: {name}\n" for name in _ANSWER_EVENTS)


def _may_hold_an_error(messages: list[SSEMessage], unfinished: str) -> bool:
    """Return whether a read may hold an error, told by the names of its events alone.

    ``messages`` are the events the read ended, ``unfinished`` is the start of
    the one still arriving.
    """
    if any(message.event not in _ANSWER_EVENTS for message in messages):
        return True
    return bool(unfinished) and not any(
        start.startswith(unfinished[: len(start)]) for start in _ANSWER_EVENT_STARTS
    )


def _count_usage(message: SSEMessage, usage: dict[str, int]) -> None:
    """Fold the usage counts in one passthrough event into *usage*.

    Skips known non-usage Anthropic event types (``content_block_delta``,
    ``ping``, etc.) immediately, and skips payloads that cannot name
    ``message_start`` or ``message_delta``, avoiding re-encoding and per-delta
    JSON decoding while remaining compatible with custom ``event:`` labels.
    Best-effort: never raises.
    """
    try:
        if not message.data:
            return
        event_name = message.event.strip() if message.event is not None else ""
        if event_name in _NON_USAGE_EVENTS:
            return
        if (
            "\\u" not in message.data
            and "message_start" not in message.data
            and "message_delta" not in message.data
        ):
            return
        if "\n" not in message.data:
            payload = message.data.strip()
            if not payload or payload == "[DONE]":
                return
            obj = json.loads(payload)
            if isinstance(obj, dict):
                extract_anthropic_usage_from_event(obj, usage)
            return
        # Per SSE, consecutive ``data:`` lines join with LF into one payload;
        # fall back to per-line JSON objects if the joined text is not a single
        # JSON document.
        try:
            obj = json.loads(message.data)
        except (json.JSONDecodeError, ValueError, RecursionError):
            for payload in _data_lines(message):
                if payload == "[DONE]":
                    continue
                try:
                    item = json.loads(payload)
                    if isinstance(item, dict):
                        extract_anthropic_usage_from_event(item, usage)
                except Exception:
                    continue
        else:
            if isinstance(obj, dict):
                extract_anthropic_usage_from_event(obj, usage)
    except Exception:
        # Best-effort: never disturb the streaming pass-through. Failures
        # here only affect DB-logged usage counts.
        pass


# -- What the native passthrough refuses ---------------------------------------
#
# The passthrough forwards the caller's body and ``anthropic-beta`` header, and
# billing reads four counts from the response's top-level usage -- input,
# output, cache reads and cache writes -- each at the route's one price for its
# class (``serving.storage.utils.calculate_cost``). Whatever a request can ask
# for that the provider bills outside those counts, or above those prices, would
# be served at the operator's expense, so such a request is refused, before
# anything is sent:
#
# - Server tools -- web search, web fetch, code execution containers, tool
#   search, the advisor (a second model), MCP connectors, Agent Skills -- run on
#   the provider's servers and are billed per use on top of tokens.
# - Compaction (a ``compact_*`` context edit, or the ``compaction`` field) and
#   server-side ``fallbacks`` run further model calls, reported only in
#   ``usage.iterations``: a compaction pass over the whole history, an attempt a
#   fallback replaced, the fallback itself at another model's rates.
# - Fast mode (``speed``), US-only inference (``inference_geo``), a one-hour
#   cache (``cache_control.ttl``) and the 1M-context beta are billed at a
#   multiple of the prices a route is configured with.
#
# The checks fail closed where the provider names billed work: a top-level
# field, a beta, a tool type, a context edit, a kind of review or a key of one
# (``safeguards``) and a cache marker key not known to cost only the tokens
# billing reads are refused, so an option the provider adds there later is
# refused until it is reviewed here, never forwarded unpriced. A beta, tool type
# or context edit passes only as a whole name: a reviewed family and a date.
# Another name that merely starts with a reviewed family's
# (``prompt-caching-premium-...``) is a feature nobody has reviewed. What the
# checks read must also have the API's JSON type -- ``tools`` an array of
# objects, ``context_management`` an object, a cache marker an object -- or the
# request is refused: in another form it could not be checked.
#
# Below those names the checks do not fail closed: what a forwarded field holds
# is not read key by key -- the settings of ``output_config``, ``thinking``,
# ``tool_choice``, ``metadata`` and ``diagnostics``, the options of a
# ``clear_*`` edit, the context a review reads. None reviewed so far is billed
# outside the four counts, but one added later would pass unreviewed. Billed
# options have so far come as a field, beta or type of their own, as ``speed``
# and ``fallbacks`` did, which the checks above refuse until they are reviewed.
#
# A refusal names what it refuses, often the caller's own text, and is logged
# and stored with the request: that text is shown escaped and cut
# (:func:`_shown`, :func:`_dotted`).

#: Anthropic-defined tool types the *client* executes, each a family and its
#: date (``bash_20250124``): Claude asks for the call and the caller runs it,
#: as with a custom tool, so the request costs only its tokens. Every other
#: ``type`` is refused, a future server tool included.
_CLIENT_TOOL_TYPE = re.compile(
    r"(?:bash|text_editor|memory|computer|computer_toolset|browser_toolset)_[0-9]{8}"
)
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
#: Top-level fields forwarded as sent: each costs at most the tokens billing
#: reads. ``cache_control``, ``context_management``, ``speed``,
#: ``inference_geo``, ``service_tier`` and ``safeguards`` pass only with the
#: values :func:`refuse_unpriced_options` accepts, and the server-side fields
#: only as null (:func:`refuse_server_tools`). Every other field is refused:
#: ``fallbacks``, ``compaction`` and whatever comes next.
_FORWARDED_FIELDS = frozenset(
    {
        "model",
        "messages",
        "max_tokens",
        "system",
        "metadata",
        "stop_sequences",
        "stream",
        "temperature",
        "top_p",
        "top_k",
        "tools",
        "tool_choice",
        "thinking",
        "output_config",
        "output_format",
        # Why a request missed the cache; reported, not billed.
        "diagnostics",
        # Redeems a refused request's credit, which only lowers what the retry
        # is billed.
        "fallback_credit_token",
        "cache_control",
        "context_management",
        "speed",
        "inference_geo",
        "service_tier",
        "safeguards",
        *_SERVER_SIDE_FIELDS,
    }
)
#: The kinds of review ``safeguards`` may ask for. ``dangerous_tool_use``, with
#: a ``dangerous-tool-use-`` beta, is the review of a Claude Code auto-mode
#: session's tool calls: the provider runs it as part of the request, at no
#: charge, and returns its verdicts in the response's ``safeguard_results``,
#: which the passthrough returns unchanged. Refused, Claude Code checks each
#: tool call with a classifier request of its own, billed as tokens, or, with
#: its feature-flag fetching turned off, cannot check them at all. Its
#: ``classifier_context`` is the data the review reads. Another kind of review
#: is refused until it is reviewed here.
_SAFEGUARD_TYPES = frozenset({"dangerous_tool_use"})
#: What a ``safeguards`` entry may hold: its kind, and the context the review
#: reads. Another key asks the review for something nobody has reviewed here.
_SAFEGUARD_KEYS = frozenset({"type", "classifier_context"})
#: The ``service_tier`` values: the provider account's own tier, the default
#: (``auto``), or standard capacity only. A tier added later may be priced
#: otherwise, and is refused until it is reviewed.
_SERVICE_TIERS = frozenset({"auto", "standard_only"})
#: Context-editing strategies that only clear content from what the model reads,
#: so cost nothing the input count does not show, each a strategy and its date.
#: ``compact_*`` summarizes it with another model call, and an unknown strategy
#: is refused too.
_FREE_CONTEXT_EDIT = re.compile(r"(?:clear_tool_uses|clear_thinking)_[0-9]{8}")
#: What a cache marker may hold: its ``type``, which must be ``ephemeral``, its
#: lifetime and its scope. Any other key asks for something nobody has reviewed.
_CACHE_MARKER_KEYS = frozenset({"type", "ttl", "scope"})
#: The cache lifetime ``input_cache_writes`` prices: five minutes, the default.
#: A one-hour write is billed at twice the base input price.
_PRICED_CACHE_TTL = "5m"
#: The cache scope a marker may name (beta ``prompt-caching-scope``), the one
#: Claude Code sends: it decides which requests may read the entry, which is
#: still written and read as cache writes and reads. Another scope is refused
#: until it is reviewed.
_CACHE_SCOPE = "global"
#: Beta families known to cost nothing beyond the tokens billing reads. A beta
#: passes when it is one of them followed by a date, as ``effort-2025-11-24`` and
#: ``claude-code-20250219`` are (:data:`_FREE_BETA`), so that a later version of
#: a reviewed feature passes and nothing else does. Every other beta is refused:
#: ``compact-``, ``server-side-fallback-``, ``fast-mode-``,
#: ``extended-cache-ttl-``, ``context-1m-`` (long-context prices) and any beta
#: not reviewed here. What Claude Code sends by default is among them, as
#: captured from its requests (``tests/fixtures/claude_code_requests``).
_FREE_BETA_FAMILIES = (
    "claude-code",
    "oauth",
    # Billed as the tokens they use. Thinking is billed as output tokens however
    # it is turned on (``interleaved-thinking``, ``adaptive-thinking``), and
    # ``thinking-token-count`` only reports how many of the output tokens were
    # thinking.
    "interleaved-thinking",
    "adaptive-thinking",
    "thinking-token-count",
    "fine-grained-tool-streaming",
    "token-efficient-tools",
    "output-128k",
    "effort",
    "structured-outputs",
    "task-budgets",
    "tool-examples",
    "pdfs",
    "token-counting",
    "computer-use",
    # How thinking, tools and system messages are carried through a conversation.
    # A tool a message adds by value is checked as a ``tools`` entry is
    # (:func:`_tool_definitions`). System messages, ``clear_at`` included, are
    # input tokens.
    "thinking-binding-controls",
    "mid-conversation-tool-changes",
    "mid-conversation-output-config",
    "mid-conversation-system",
    "mid-conversation-system-clear-at",
    "mid-conversation-effort",
    "per-turn-control",
    "inline-tools",
    # What a response shows, not what it costs: thinking is billed the same
    # whether it comes back summarized, as progress updates or redacted, and a
    # cache diagnosis (the ``diagnostics`` field) only reports why the cache
    # missed.
    "thinking-display-updates",
    "redact-thinking",
    "cache-diagnosis",
    # Only lowers what a retry after a refusal is billed.
    "fallback-credit",
    # What these enable is checked in the body: context edits, cache markers.
    "context-management",
    "prompt-caching",
    "prompt-caching-scope",
    # Tool search, whose server tools are refused by tool type.
    "advanced-tool-use",
    "tool-search-tool",
    # Claude Code's auto mode. ``afk-mode`` marks each main request of an
    # auto-mode session, and ``dangerous-tool-use`` asks for the review of its
    # tool calls that ``safeguards`` describes (:data:`_SAFEGUARD_TYPES`).
    # Anthropic's price list has no charge for either, and Claude Code's
    # documentation says the provider runs that review at no charge.
    "afk-mode",
    "dangerous-tool-use",
)
#: A beta :func:`refuse_unpriced_options` forwards, matched against the whole of
#: one comma-separated item: a reviewed family, then its date.
_FREE_BETA = re.compile(
    "(?:{})-(?:[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}|[0-9]{{8}})".format(
        "|".join(re.escape(family) for family in _FREE_BETA_FAMILIES)
    )
)
#: Keys under which a tool holds the caller's own values rather than content:
#: its schema and its example inputs. A tool call's arguments (the ``input`` of
#: a ``tool_use``, ``server_tool_use`` or ``mcp_tool_use`` block) are the same.
#: A ``cache_control`` key there is data, not a marker, so :func:`_objects`
#: does not read them.
_DATA_KEYS = frozenset({"input_schema", "input_examples"})
#: A name a refusal shows as sent: letters, digits, ``_`` and ``-`` only, as in
#: every field, key and beta the API names, and short. Any other text of the
#: caller's is shown escaped and cut (:func:`echoed_value`).
_PLAIN_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
#: The longest path a refusal shows; a longer one keeps its start and its end.
_PATH_MAX_CHARS = 160

#: Where an object sits in a request: its parent's position, then the key or
#: index under it, ``None`` above the top level. Rendered only for a refusal
#: (:func:`_dotted`), so that a walk costs no more than the request is long.
_Path = tuple[Any, str | int]


class ServerToolRefused(aiohttp.ClientResponseError):
    """A native request for provider-side work the gateway cannot bill.

    A server tool, or an option the provider bills outside or above the token
    counts billing reads (:func:`refuse_unbilled_work`). A 400 raised before
    anything is sent upstream: a ``ClientResponseError`` so ``/v1/messages``
    answers ``invalid_request_error`` with its message, and the endpoint's
    breaker exempts it as the caller's request, as for any 4xx.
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


def _shown(value: Any) -> str:
    """*value*, a name the caller sent, as a refusal shows it.

    A plain name (:data:`_PLAIN_NAME`) in backticks, as sent; anything else
    escaped and cut by :func:`echoed_value`, so that no control character,
    markup or length of the caller's reaches the message, the log or the
    stored request.
    """
    if isinstance(value, str) and _PLAIN_NAME.fullmatch(value):
        return f"`{value}`"
    return echoed_value(value)


def _json_type(value: Any) -> str:
    """The JSON type of *value*, as a refusal names it."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, int | float):
        return "a number"
    if isinstance(value, str):
        return "a string"
    if isinstance(value, list):
        return "an array"
    if isinstance(value, dict):
        return "an object"
    return type(value).__name__


def _malformed(where: str, expected: str, value: Any, checked: str) -> ServerToolRefused:
    """A refusal of *value*, at the path *where*, for not being the JSON *expected*."""
    return ServerToolRefused(
        f"`{where}` must be {expected}, not {_json_type(value)}: this gateway checks every "
        f"{checked} before it forwards a request."
    )


def _beta_refused(beta: str, why: str) -> ServerToolRefused:
    """A refusal of *beta*, opening as Anthropic's API refuses a beta it does not offer.

    Claude Code reads that sentence (``Unexpected value(s) `...` for the
    `anthropic-beta` header``) as the API's refusal of the beta it names: it
    sends the request once more without it, and leaves it out of later requests
    to that model until it exits.
    """
    return ServerToolRefused(
        f"Unexpected value(s) {_shown(beta)} for the `anthropic-beta` header: the beta is "
        f"not available through this gateway, {why}."
    )


def refuse_server_tools(body: dict[str, Any], extra_headers: dict[str, str] | None) -> None:
    """Raise :class:`ServerToolRefused` when the request asks for a server-side tool.

    Checks the ``type`` of every tool the request defines (:func:`_tool_definitions`;
    custom tools and :data:`_CLIENT_TOOL_TYPE` pass), the top-level
    :data:`_SERVER_SIDE_FIELDS` and the forwarded betas.
    """
    unsupported = "is not available through this gateway, which cannot bill the work it does"
    for name in _SERVER_SIDE_FIELDS:
        if body.get(name) is not None:
            raise ServerToolRefused(f"`{name}` {unsupported}.")
    for path, tool in _tool_definitions(body):
        kind = tool.get("type")
        if kind is None or kind == "custom":
            continue
        if isinstance(kind, str) and _CLIENT_TOOL_TYPE.fullmatch(kind):
            continue
        raise ServerToolRefused(
            f"{_dotted(path)}: the server tool {echoed_value(kind)} {unsupported}. "
            "Define your own tool and run it instead."
        )
    for beta in _betas(extra_headers):
        if beta.lower().startswith(_SERVER_TOOL_BETA_PREFIXES):
            raise _beta_refused(beta, "which cannot bill the work it does")


def _betas(extra_headers: dict[str, str] | None) -> list[str]:
    """The betas of the forwarded ``anthropic-beta`` header, stripped, blanks dropped.

    The header's name is matched in any case: each spelling is sent upstream.
    Its value is split at commas only, so that anything else between two betas
    stays inside an item, which then names no reviewed beta.
    """
    betas: list[str] = []
    for name, value in (extra_headers or {}).items():
        if name.lower() == "anthropic-beta" and isinstance(value, str):
            betas.extend(beta for beta in (part.strip() for part in value.split(",")) if beta)
    return betas


def _dotted(path: _Path | None) -> str:
    """*path* as a refusal names it: ``system.0.cache_control``.

    A key that is not a plain name (:data:`_PLAIN_NAME`) is escaped and cut by
    :func:`echoed_value`. A path longer than :data:`_PATH_MAX_CHARS` keeps its
    start and its end, joined by ``…``.
    """
    keys: list[str] = []
    while path is not None:
        path, key = path
        plain = isinstance(key, int) or _PLAIN_NAME.fullmatch(key)
        keys.append(str(key) if plain else echoed_value(key))
    dotted = ".".join(reversed(keys))
    if len(dotted) <= _PATH_MAX_CHARS:
        return dotted
    kept = (_PATH_MAX_CHARS - 1) // 2
    return f"{dotted[:kept]}…{dotted[-kept:]}"


def _objects(body: dict[str, Any]) -> Iterator[tuple[_Path, dict[str, Any]]]:
    """Yield ``(path, object)`` for every JSON object in ``system``, ``tools`` and ``messages``.

    Every object at any depth, in the order the request lists them: a system
    block, a tool, a message and its content blocks, and whatever a block holds
    -- a tool result's or search result's content, a web fetch result and its
    document, a document's source, the tool a ``tool_addition`` adds. What a
    tool holds of the caller's own (:data:`_DATA_KEYS`) and a tool call's
    ``input`` are not read. Walked with a stack, and each path links to its
    parent's, so neither the depth nor the size of a request makes the walk
    more than linear.
    """
    pending: list[tuple[_Path, Any]] = [
        ((None, field), body[field])
        for field in ("messages", "tools", "system")
        if isinstance(body.get(field), (dict, list))
    ]
    while pending:
        path, value = pending.pop()
        if isinstance(value, dict):
            yield path, value
            kind = value.get("type")
            calls_a_tool = isinstance(kind, str) and kind.endswith("tool_use")
            inner = [
                ((path, key), item)
                for key, item in value.items()
                if isinstance(item, (dict, list))
                and key not in _DATA_KEYS
                and not (calls_a_tool and key == "input")
            ]
        else:
            inner = [
                ((path, index), item)
                for index, item in enumerate(value)
                if isinstance(item, (dict, list))
            ]
        # Reversed, so that the stack pops them in the order the request lists them.
        pending.extend(reversed(inner))


def _tool_definitions(body: dict[str, Any]) -> Iterator[tuple[_Path, dict[str, Any]]]:
    """Yield ``(path, tool)`` for every tool *body* defines.

    Each ``tools`` entry, and each tool a message adds by value: the
    ``tool.definition`` of a ``tool_addition`` block (beta ``inline-tools-``). A
    ``tool_addition`` that refers to a ``tools`` entry by name adds nothing to
    check.

    Raises:
        ServerToolRefused: ``tools`` that is not an array, a tool that is not an
            object, or a ``tool_addition`` that neither refers to a tool nor
            defines one as an object: what it would add cannot be checked.
    """
    tools = body.get("tools")
    if tools is not None and not isinstance(tools, list):
        raise _malformed("tools", "an array", tools, "tool")
    for index, tool in enumerate(tools or ()):
        if not isinstance(tool, dict):
            raise _malformed(f"tools.{index}", "an object", tool, "tool")
        yield ((None, "tools"), index), tool
    for path, block in _objects(body):
        if block.get("type") != "tool_addition":
            continue
        tool = block.get("tool")
        kind = tool.get("type") if isinstance(tool, dict) else None
        if kind == "tool_reference":
            continue
        if kind == "tool_definition":
            where = ((path, "tool"), "definition")
            definition = tool.get("definition")
            if not isinstance(definition, dict):
                raise _malformed(_dotted(where), "an object", definition, "tool")
            yield where, definition
            continue
        raise ServerToolRefused(
            f"{_dotted((path, 'tool'))}: a tool addition of type {echoed_value(kind)} is not "
            "available through this gateway, which forwards only the additions it can check: "
            "a `tool_reference` to a `tools` entry, or a `tool_definition`."
        )


def _cache_markers(body: dict[str, Any]) -> Iterator[tuple[_Path, Any]]:
    """Yield ``(path, cache_control)`` for every cache marker *body* carries, in order.

    The top-level marker, then each one on an object :func:`_objects` walks.
    """
    if body.get("cache_control") is not None:
        yield (None, "cache_control"), body["cache_control"]
    for path, found in _objects(body):
        if found.get("cache_control") is not None:
            yield (path, "cache_control"), found["cache_control"]


def long_cache_lifetime(body: dict[str, Any]) -> tuple[str, Any] | None:
    """The first cache marker in *body* asking for a lifetime other than five minutes.

    Returned as ``(path, ttl)``, the path naming the marker as a refusal does
    (:func:`_dotted`), such as ``system.0.cache_control``; ``None`` when every
    marker keeps the default five minutes, the only lifetime
    ``input_cache_writes`` prices.
    """
    for path, marker in _cache_markers(body):
        ttl = marker.get("ttl") if isinstance(marker, dict) else None
        if ttl is not None and ttl != _PRICED_CACHE_TTL:
            return _dotted(path), ttl
    return None


def _refuse_cache_markers(body: dict[str, Any]) -> None:
    """Refuse every cache marker but an ``ephemeral`` one billed at the priced rates.

    A marker is an object of :data:`_CACHE_MARKER_KEYS`: ``type``
    ``ephemeral``, a ``ttl`` of five minutes or none, and the ``scope``
    :data:`_CACHE_SCOPE` or none.
    """
    for path, marker in _cache_markers(body):
        where = _dotted(path)
        if not isinstance(marker, dict):
            raise _malformed(where, "an object", marker, "cache marker")
        for key in marker:
            if key not in _CACHE_MARKER_KEYS:
                raise ServerToolRefused(
                    f"`{_dotted((path, key))}` is not available through this gateway, which "
                    "forwards only a cache marker's `type`, `ttl` and `scope`."
                )
        kind = marker.get("type")
        if kind != "ephemeral":
            raise ServerToolRefused(
                f"`{where}.type` {echoed_value(kind)} is not available through this gateway, "
                "which forwards only `ephemeral` cache markers."
            )
        ttl = marker.get("ttl")
        if ttl is not None and ttl != _PRICED_CACHE_TTL:
            raise ServerToolRefused(
                f"`{where}.ttl` {echoed_value(ttl)} is not available through this gateway, "
                "which bills cache writes at the five-minute rate only. Leave `ttl` out for "
                "the default five minutes."
            )
        scope = marker.get("scope")
        if scope is not None and scope != _CACHE_SCOPE:
            raise ServerToolRefused(
                f"`{where}.scope` {echoed_value(scope)} is not available through this gateway, "
                f"which forwards only the `{_CACHE_SCOPE}` scope."
            )


def cache_marker_refusal(body: dict[str, Any]) -> str | None:
    """The message :func:`_refuse_cache_markers` refuses *body* with, or ``None``.

    For a batch item, refused when the batch is created rather than when the
    item runs.
    """
    try:
        _refuse_cache_markers(body)
    except ServerToolRefused as refused:
        return refused.message
    return None


def service_tier_refusal(tier: Any) -> str | None:
    """Why a request's ``service_tier`` is refused (:data:`_SERVICE_TIERS`), or ``None``.

    For a batch item, refused when the batch is created rather than when the
    item runs.
    """
    if tier is None or (isinstance(tier, str) and tier in _SERVICE_TIERS):
        return None
    return (
        f"`service_tier` {echoed_value(tier)} is not available through this gateway, which "
        "forwards only `auto` and `standard_only`."
    )


def refuse_unpriced_options(body: dict[str, Any], extra_headers: dict[str, str] | None) -> None:
    """Raise :class:`ServerToolRefused` for an option billed beyond the counts billing reads.

    Fails closed on the names the provider bills by (:data:`_FORWARDED_FIELDS`,
    :data:`_FREE_CONTEXT_EDIT`, :data:`_SAFEGUARD_TYPES`,
    :data:`_SAFEGUARD_KEYS`, :data:`_CACHE_MARKER_KEYS`, :data:`_FREE_BETA`):
    a field, context edit, kind of review, review or cache marker key, or beta
    not known to be free is refused with the rest. The settings inside a
    forwarded field are not read one by one (see the comment above
    :data:`_CLIENT_TOOL_TYPE`). A field set to null asks for nothing and passes.
    """
    for name, value in body.items():
        if value is not None and name not in _FORWARDED_FIELDS:
            raise ServerToolRefused(
                f"{_shown(name)} is not available through this gateway, which forwards only "
                "the request fields whose cost it can bill."
            )
    speed = body.get("speed")
    if speed is not None and speed != "standard":
        raise ServerToolRefused(
            f"`speed` {echoed_value(speed)} is not available through this gateway, which bills "
            "standard-speed rates only."
        )
    geo = body.get("inference_geo")
    if geo is not None and geo != "global":
        raise ServerToolRefused(
            f"`inference_geo` {echoed_value(geo)} is not available through this gateway, "
            "which bills global inference rates only."
        )
    if tier_refused := service_tier_refusal(body.get("service_tier")):
        raise ServerToolRefused(tier_refused)
    _refuse_context_edits(body.get("context_management"))
    _refuse_safeguards(body.get("safeguards"))
    _refuse_cache_markers(body)
    for beta in _betas(extra_headers):
        if not _FREE_BETA.fullmatch(beta):
            raise _beta_refused(beta, "which forwards only the betas whose cost it can bill")


def _refuse_safeguards(safeguards: Any) -> None:
    """Refuse every review but that of tool calls (:data:`_SAFEGUARD_TYPES`).

    ``safeguards`` is an array of objects, each a ``type`` of review and the
    context it reads (:data:`_SAFEGUARD_KEYS`).
    """
    if safeguards is None:
        return
    if not isinstance(safeguards, list):
        raise _malformed("safeguards", "an array", safeguards, "review")
    for index, safeguard in enumerate(safeguards):
        where = f"safeguards.{index}"
        if not isinstance(safeguard, dict):
            raise _malformed(where, "an object", safeguard, "review")
        kind = safeguard.get("type")
        if not (isinstance(kind, str) and kind in _SAFEGUARD_TYPES):
            raise ServerToolRefused(
                f"`{where}`: the review {echoed_value(kind)} is not available through this "
                "gateway, which forwards only the review of tool calls (`dangerous_tool_use`)."
            )
        for key in safeguard:
            if key not in _SAFEGUARD_KEYS:
                raise ServerToolRefused(
                    f"`{_dotted((((None, 'safeguards'), index), key))}` is not available "
                    "through this gateway, which forwards only a review's `type` and "
                    "`classifier_context`."
                )


def _refuse_context_edits(context_management: Any) -> None:
    """Refuse every context edit but those that only clear content (``clear_*``)."""
    if context_management is None:
        return
    if not isinstance(context_management, dict):
        raise _malformed("context_management", "an object", context_management, "context edit")
    only_clearing = (
        "is not available through this gateway, which forwards only the edits that clear "
        "content (clear_tool_uses, clear_thinking)."
    )
    for key, value in context_management.items():
        if key != "edits" and value is not None:
            raise ServerToolRefused(
                f"`{_dotted(((None, 'context_management'), key))}` {only_clearing}"
            )
    edits = context_management.get("edits")
    if edits is None:
        return
    if not isinstance(edits, list):
        raise _malformed("context_management.edits", "an array", edits, "context edit")
    for index, edit in enumerate(edits):
        if not isinstance(edit, dict):
            raise _malformed(f"context_management.edits.{index}", "an object", edit, "context edit")
        kind = edit.get("type")
        if not (isinstance(kind, str) and _FREE_CONTEXT_EDIT.fullmatch(kind)):
            raise ServerToolRefused(
                f"`context_management.edits.{index}`: the edit {echoed_value(kind)} {only_clearing}"
            )


def refuse_unbilled_work(body: dict[str, Any], extra_headers: dict[str, str] | None) -> None:
    """Raise :class:`ServerToolRefused` when the request asks for work the gateway cannot bill.

    Server tools (:func:`refuse_server_tools`), then every other option the
    provider bills outside or above the token counts billing reads
    (:func:`refuse_unpriced_options`). Run by the adapter before anything is
    sent, and by ``/v1/messages`` before dispatch so that a streamed request is
    answered with a 400 rather than in the stream.
    """
    refuse_server_tools(body, extra_headers)
    refuse_unpriced_options(body, extra_headers)


def unbilled_work_refusal(body: dict[str, Any], extra_headers: dict[str, str] | None) -> str | None:
    """The message :func:`refuse_unbilled_work` refuses *body* with, or ``None``."""
    try:
        refuse_unbilled_work(body, extra_headers)
    except ServerToolRefused as refused:
        return refused.message
    return None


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
        """Return an ``async with`` guard holding a single-key outbound slot."""
        return single_key_upstream_slot(self.config)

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
            payload["stop_sequences"] = convert_stop(validated["stop"])

        if params.get("tools") and self.config.supports_tools:
            converted_tools = convert_tools(params["tools"])
            if converted_tools:
                payload["tools"] = converted_tools
                if params.get("tool_choice") is not None:
                    convert_tool_choice(params["tool_choice"], payload)

        http = AsyncHTTPClient.shared()
        async with self._upstream_slot():
            req_ctx.validate_upstream_send(self, api_key=self.config.api_key)
            upstream = await http.json_post(
                self._upstream_url(),
                json=payload,
                headers=self._upstream_headers(streaming=False),
                timeout=aiohttp.ClientTimeout(total=completion_timeout_s()),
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
    ) -> AsyncGenerator[StreamChunk, None]:
        """Execute a streaming chat completion request.

        Translates OpenAI-format input to Anthropic SSE upstream format and
        converts Anthropic SSE events to OpenAI-compatible delta chunks.

        Yields structured chunk dicts and the terminal ``[DONE]`` sentinel.
        """
        validated = self.validate_params(params)
        # One id for every chunk this stream builds, not a uuid4 per frame.
        completion_id = new_completion_id()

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
            payload["stop_sequences"] = convert_stop(validated["stop"])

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
        headers = self._upstream_headers(streaming=True)
        accum = ToolCallAccumulator()

        input_tokens = 0
        output_tokens = 0
        cache_read_input_tokens = 0
        cache_creation_input_tokens = 0
        cache_read_reported = False

        def usage_so_far() -> dict[str, Any]:
            return build_final_usage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_input_tokens=cache_read_input_tokens,
                cache_creation_input_tokens=cache_creation_input_tokens,
                cache_read_reported=cache_read_reported,
            )

        finish_reason = "stop"
        saw_output = False
        saw_end = False

        # The slot is chained onto the response context manager so it is held for
        # the whole body iteration below — a generation in flight, not just an
        # open response — and released on every exit, client disconnect included.
        async with self._upstream_slot() as slot:
            req_ctx.validate_upstream_send(self, api_key=self.config.api_key)
            async with session.post(
                self._upstream_url(),
                json=payload,
                headers=headers,
                timeout=timeout,
            ) as resp:
                if resp.status >= 400:
                    raise upstream_status_error(resp, await read_error_text(resp))
                # The clock wraps the parsed events, so a ping counts as a sign of life.
                async for message in idle_bounded(
                    _sse_events(resp.content.iter_any()), self.config
                ):
                    for payload in _data_lines(message):
                        if payload == "[DONE]":
                            saw_end = True
                            continue
                        try:
                            evt = json.loads(payload)
                        except json.JSONDecodeError:
                            continue

                        # Before the handler keeps a tool call's JSON back: a
                        # router waiting on a first token must hear it now.
                        if not saw_output and is_output_event(evt):
                            saw_output = True
                            report_first_token(slot)

                        result = handle_stream_event(evt, accum, headers)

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
                        if evt.get("type") in USAGE_EVENTS:
                            report_usage_so_far(evt, usage_so_far())

                        if result.text_delta:
                            yield self.format_stream_chunk(
                                result.text_delta, self.config.id, completion_id=completion_id
                            )

                        if result.finish_reason:
                            finish_reason = result.finish_reason
                        if result.finish_reason or result.is_done:
                            saw_end = True

                if not saw_end:
                    # A clean close is no proof the generation finished: report it,
                    # as openai_compat does, rather than end a cut-off answer as stop.
                    raise aiohttp.ClientError(_INCOMPLETE_STREAM_ERROR)

        completed_tools = accum.get_completed(finish_reason)
        if completed_tools:
            yield self.format_tool_chunk(completed_tools, self.config.id)
            # Do NOT override a "length" finish: a tool call truncated at
            # max_tokens must stay "length" so the client sees max_tokens
            # (truncated/unparseable arguments) rather than a spuriously
            # complete tool call (same policy as openai_compat).
            if finish_reason in (None, "", "stop"):
                finish_reason = "tool_calls"

        usage_obj = usage_so_far()
        final_chunk: dict[str, Any] = {
            "id": f"chatcmpl-{int(time.time() * 1000)}",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": self.config.id,
            "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
            "usage": usage_obj,
        }
        yield final_chunk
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
            ServerToolRefused: The request asks for work the gateway cannot
                bill (:func:`refuse_unbilled_work`); nothing was sent.
        """
        refuse_unbilled_work(body, extra_headers)
        forward = dict(body)
        forward["model"] = self._upstream_model()
        if isinstance(body.get("messages"), list):
            forward["messages"] = await self._inline_remote_anthropic_media(body["messages"])

        http = AsyncHTTPClient.shared()
        async with self._upstream_slot():
            req_ctx.validate_upstream_send(self, api_key=self.config.api_key)
            return await http.json_post(
                self._upstream_url(),
                json=forward,
                headers=self._upstream_headers(streaming=False, extra_headers=extra_headers),
                timeout=aiohttp.ClientTimeout(total=completion_timeout_s()),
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

        Forwards raw upstream SSE bytes to the caller, an error without the
        request's own key (``SentKeyMask``), and accumulates the
        per-event usage counts into ``usage_sink`` so the router can
        record them in DB logging once the stream completes.

        The caller's ``max_tokens`` goes upstream as it is, not clamped to the
        route's ``max_output_length``. A ``thinking`` or ``redacted_thinking``
        block is reported to the dispatch record with that ``max_tokens``
        (``dispatch_watch.report_hidden_reasoning``), before the client can have
        it: its text is omitted or a summary, but all of it is billed as output,
        counted only in the ``message_delta`` that ends the stream.

        Raises:
            ServerToolRefused: The request asks for work the gateway cannot
                bill (:func:`refuse_unbilled_work`); nothing was sent.
        """
        refuse_unbilled_work(body, extra_headers)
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
        headers = self._upstream_headers(streaming=True, extra_headers=extra_headers)
        key_mask = SentKeyMask(headers)

        usage = {
            "input_tokens": 0,
            "output_tokens": 0,
        }

        # Slot held for the whole passthrough stream; see stream_chat_completion.
        async with self._upstream_slot() as slot:
            req_ctx.validate_upstream_send(self, api_key=self.config.api_key)
            async with session.post(
                self._upstream_url(),
                json=forward,
                headers=headers,
                timeout=timeout,
            ) as resp:
                if resp.status >= 400:
                    raise upstream_status_error(resp, await read_error_text(resp))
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
                    # this generator sleeps at the yield. They go on verbatim,
                    # except for the request's own key in an error.
                    messages = _feed(parser, chunk)
                    read(messages)
                    if _may_hold_an_error(messages, parser.unfinished):
                        chunk = key_mask.feed(chunk)
                    else:
                        chunk = key_mask.flush() + chunk
                    if chunk:
                        yield chunk
                # Clean EOF with the last event left unterminated: complete it for
                # usage extraction, or this request's output tokens go uncounted.
                # Only our accounting needs this -- the client already received
                # those bytes above, so nothing is added to the wire.
                read(parser.flush())
                if held := key_mask.flush():
                    yield held

        if usage_sink is not None:
            usage_sink.update(usage)
