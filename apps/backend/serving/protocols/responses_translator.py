"""Translation between the OpenAI Responses API and Chat Completions.

The Responses API (``POST /v1/responses``) is a re-shaping of Chat
Completions: a different request/response envelope over the same underlying
model call. Rather than re-implement routing, cost accounting, logging and
metrics, the northbound router (``serving/servers/routers/responses.py``)
translates a Responses request into a Chat Completions request, dispatches it
through the existing ``/v1/chat/completions`` handler, and translates the
result back into a Responses object. This module owns that translation.

It is pure (no I/O, no logging). Three concerns:

1. **Request → chat** — :func:`responses_input_to_messages` turns the
   Responses ``input`` into OpenAI chat messages and
   :func:`responses_request_to_chat_params` extracts the sampling / tool /
   structured-output params.
2. **Chat → response (non-streaming)** — :func:`chat_response_to_responses`
   builds the Responses object; :func:`assistant_message_from_chat` extracts
   the assistant turn for conversation persistence.
3. **Chat → response (streaming)** — :class:`ResponsesStreamTranslator`
   consumes OpenAI SSE chunks and emits Responses-API SSE events.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from serving.protocols.json_codec import dumps_json_str, format_sse_event_bytes
from serving.storage.bounded_log import LOGGED_FIELDS_MAX_CHARS, json_size_within
from serving.stream import StreamText
from serving.utils.messages import flatten_text_content, merge_leading_system_messages
from serving.utils.token_utils import BILLING_USAGE_FIELDS, normalize_usage

if TYPE_CHECKING:
    from collections.abc import Iterator

    from serving.stream import StreamChunk

__all__ = [
    "ResponsesStreamTranslator",
    "SharedText",
    "TurnMessages",
    "assistant_message_from_chat",
    "chat_response_to_responses",
    "echo_problem",
    "file_input_problem",
    "file_reference_problem",
    "file_reference_problem_for_part",
    "merge_leading_system_messages",
    "new_response_id",
    "request_echo",
    "responses_input_to_messages",
    "responses_request_to_chat_params",
    "turn_messages",
    "written",
    "written_messages",
]


# --- ids -------------------------------------------------------------------


def new_response_id() -> str:
    """Return a fresh Responses object id (``resp_...``)."""
    return f"resp_{uuid.uuid4().hex}"


def _msg_item_id() -> str:
    return f"msg_{uuid.uuid4().hex}"


def _fc_item_id() -> str:
    return f"fc_{uuid.uuid4().hex}"


# --- request translation ---------------------------------------------------


def file_reference_problem_for_part(
    part: Any, index: int, field: str, part_index: int
) -> str | None:
    """Check one part so batch admission can use its existing walk of the input."""
    if not isinstance(part, dict) or not part.get("file_id"):
        return None
    part_type = part.get("type")
    if part_type not in ("input_file", "input_image"):
        return None
    return (
        f"input.{index}.{field}.{part_index}.file_id is not supported for "
        f"{part_type}; send text directly or use image_url without file_id"
    )


def _translated_parts(input_value: Any) -> Iterator[tuple[int, str, int, Any]]:
    """Yield ``(item index, field, part index, part)`` of each part translation reads.

    Only the part lists translated by :func:`_content_parts_to_text_or_blocks`.
    A file in function arguments, a result object or text is the caller's data.
    """
    if not isinstance(input_value, list):
        return
    for index, item in enumerate(input_value):
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind in (None, "message"):
            field = "content"
        elif kind == "function_call_output":
            field = "output"
        else:
            continue
        parts = item.get(field)
        if not isinstance(parts, list):
            continue
        for part_index, part in enumerate(parts):
            yield index, field, part_index, part


def file_reference_problem(input_value: Any) -> str | None:
    """Locate the first file reference before translation drops it."""
    for index, field, part_index, part in _translated_parts(input_value):
        if problem := file_reference_problem_for_part(part, index, field, part_index):
            return problem
    return None


def file_input_problem(input_value: Any) -> str | None:
    """Locate the first file part, however it gives the file, before translation drops it."""
    for index, field, part_index, part in _translated_parts(input_value):
        if isinstance(part, dict) and part.get("type") in ("input_file", "file"):
            return (
                f"input.{index}.{field}.{part_index}: {part['type']} is not supported; "
                "send the document's text as input_text"
            )
    return None


def _content_parts_to_text_or_blocks(content: Any) -> Any:
    """Translate Responses content (string or part list) to chat content.

    A bare string passes through. A list of typed parts maps to OpenAI chat
    content blocks: ``input_text`` / ``output_text`` → ``text``;
    ``input_image`` → ``image_url``. Unknown part types are dropped.

    When the result is a single text block it is collapsed back to a plain
    string so the common text-only case yields ``content: "..."`` exactly as a
    hand-written chat request would.
    """
    if content is None:
        return None
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return content

    blocks: list[dict[str, Any]] = []
    for part in content:
        if isinstance(part, str):
            blocks.append({"type": "text", "text": part})
            continue
        if not isinstance(part, dict):
            continue
        ptype = part.get("type")
        if ptype in ("input_text", "output_text", "text", "summary_text"):
            blocks.append({"type": "text", "text": part.get("text", "")})
        elif ptype in ("input_image", "image_url", "image"):
            # Responses uses {type:input_image, image_url:"<url>"|{url}}; chat
            # uses {type:image_url, image_url:{url, detail?}}.
            image_url = part.get("image_url")
            detail = part.get("detail")
            if isinstance(image_url, str):
                url_obj: dict[str, Any] = {"url": image_url}
            elif isinstance(image_url, dict):
                url_obj = dict(image_url)
            else:
                continue
            if detail and "detail" not in url_obj:
                url_obj["detail"] = detail
            blocks.append({"type": "image_url", "image_url": url_obj})
        # Other part types are dropped; the route refuses files (file_input_problem).

    if not blocks:
        return ""
    if len(blocks) == 1 and blocks[0].get("type") == "text":
        return blocks[0]["text"]
    return blocks


def _function_call_output_to_content(output: Any) -> Any:
    """Coerce a Responses ``function_call_output.output`` into chat tool content.

    The spec's array form (``input_text`` / ``input_image`` parts) is translated
    as message content is: text alone collapses to a string, and an image stays
    an image block, so the modality check sees it. The OpenAI-compatible
    adapter then moves it out of the tool message, which holds text only
    (``serving.utils.messages.move_tool_media``). Anything else is serialized.
    """
    if isinstance(output, str):
        return output
    if isinstance(output, list):
        return _content_parts_to_text_or_blocks(output)
    return json.dumps(output)


def responses_input_to_messages(input_value: Any) -> list[dict[str, Any]]:
    """Translate the Responses ``input`` to chat messages.

    ``input`` may be a plain string (single user turn) or a list of input
    items. Supported item types:

    - ``message`` (or a bare ``{role, content}``) → a chat message, with
      content parts translated by :func:`_content_parts_to_text_or_blocks`.
    - ``function_call`` → merged into the preceding assistant message's
      ``tool_calls`` (a new assistant message is started if none is open).
    - ``function_call_output`` → a ``role: "tool"`` message keyed by
      ``call_id``.

    Reasoning items and other unknown item types are skipped.

    Neither ``instructions`` nor prior-turn context (``previous_response_id``)
    is handled here; the caller prepends both to this result.
    """
    messages: list[dict[str, Any]] = []
    if input_value is None:
        return messages

    if isinstance(input_value, str):
        messages.append({"role": "user", "content": input_value})
        return messages

    if not isinstance(input_value, list):
        # Be permissive: stringify anything unexpected as a user turn.
        messages.append({"role": "user", "content": str(input_value)})
        return messages

    for item in input_value:
        if not isinstance(item, dict):
            if isinstance(item, str):
                messages.append({"role": "user", "content": item})
            continue
        itype = item.get("type")

        if itype in (None, "message"):
            role = item.get("role", "user")
            # The Responses API allows a "developer" role (high-priority app
            # instructions). ChatCompletionRequest folds it to system on
            # validation; do it here too so the dicts this builds are already
            # normalized.
            if role == "developer":
                role = "system"
            content = _content_parts_to_text_or_blocks(item.get("content"))
            msg: dict[str, Any] = {"role": role, "content": content}
            messages.append(msg)

        elif itype == "function_call":
            tool_call = {
                "id": item.get("call_id") or item.get("id") or "",
                "type": "function",
                "function": {
                    "name": item.get("name", ""),
                    "arguments": item.get("arguments", "") or "",
                },
            }
            # Attach to a trailing assistant message with no content, or open one.
            if (
                messages
                and messages[-1].get("role") == "assistant"
                and not messages[-1].get("content")
            ):
                messages[-1].setdefault("tool_calls", []).append(tool_call)
            else:
                messages.append({"role": "assistant", "content": None, "tool_calls": [tool_call]})

        elif itype == "function_call_output":
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": item.get("call_id") or item.get("id") or "",
                    "content": _function_call_output_to_content(item.get("output")),
                }
            )
        # reasoning / item_reference / other types: skipped (no chat analogue).

    return messages


#: The longest hosted-tool ``type`` a dropped tool is named by.
MAX_DROPPED_TOOL_TYPE_CHARS = 64

#: The kind a dropped tool's ``type`` is named by when it is not a short string.
_JSON_KINDS: dict[type, str] = {
    dict: "object",
    list: "array",
    str: "string",
    bool: "boolean",
    int: "number",
    float: "number",
    type(None): "null",
}


def _dropped_tool_name(ttype: Any) -> str:
    """Name a dropped hosted tool by its ``type``, or by that value's kind.

    A ``type`` may be any JSON value, as long as the body allows: one that is
    not a string of at most :data:`MAX_DROPPED_TOOL_TYPE_CHARS` characters is
    named ``<array>``, ``<string>`` and so on, so what the route keeps and logs
    of a dropped tool is small whatever was sent.
    """
    if isinstance(ttype, str) and len(ttype) <= MAX_DROPPED_TOOL_TYPE_CHARS:
        return ttype
    return f"<{_JSON_KINDS.get(type(ttype), 'value')}>"


def _convert_tools(tools: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """Translate Responses tools to chat-completions tools.

    Responses function tools are flat (``{type:"function", name, description,
    parameters}``); chat tools nest the schema under ``function``. Built-in
    hosted tools (``web_search``, ``file_search``, ``code_interpreter``, ...)
    have no chat-completions equivalent and are dropped.

    Returns ``(chat_tools, dropped_tool_types)``, each dropped tool named by
    :func:`_dropped_tool_name`.
    """
    if not isinstance(tools, list):
        return [], []
    chat_tools: list[dict[str, Any]] = []
    dropped: list[str] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        ttype = tool.get("type", "function")
        if ttype == "function":
            # Already-nested chat shape passes through unchanged.
            if "function" in tool and "name" not in tool:
                chat_tools.append(tool)
                continue
            fn: dict[str, Any] = {"name": tool.get("name", "")}
            if tool.get("description") is not None:
                fn["description"] = tool["description"]
            if tool.get("parameters") is not None:
                fn["parameters"] = tool["parameters"]
            if tool.get("strict") is not None:
                fn["strict"] = tool["strict"]
            chat_tools.append({"type": "function", "function": fn})
        else:
            dropped.append(_dropped_tool_name(ttype))
    return chat_tools, dropped


def _convert_tool_choice(tool_choice: Any) -> Any:
    """Translate a Responses ``tool_choice`` to the chat-completions form."""
    if isinstance(tool_choice, str):
        return tool_choice  # "auto" | "none" | "required"
    if isinstance(tool_choice, dict):
        if tool_choice.get("type") == "function":
            func = tool_choice.get("function")
            name = tool_choice.get("name") or (func.get("name") if isinstance(func, dict) else None)
            if name:
                return {"type": "function", "function": {"name": name}}
        return tool_choice
    return tool_choice


def _convert_text_format(text: Any) -> dict[str, Any] | None:
    """Translate Responses ``text.format`` to a chat ``response_format``.

    ``{type:"json_object"}`` passes through. ``{type:"json_schema", name,
    schema, strict}`` (flat, Responses shape) becomes the nested chat shape
    ``{type:"json_schema", json_schema:{name, schema, strict}}``.
    """
    if not isinstance(text, dict):
        return None
    fmt = text.get("format")
    if not isinstance(fmt, dict):
        return None
    ftype = fmt.get("type")
    if ftype == "text":
        return None
    if ftype == "json_object":
        return {"type": "json_object"}
    if ftype == "json_schema":
        json_schema: dict[str, Any] = {}
        if fmt.get("name") is not None:
            json_schema["name"] = fmt["name"]
        if fmt.get("schema") is not None:
            json_schema["schema"] = fmt["schema"]
        if fmt.get("strict") is not None:
            json_schema["strict"] = fmt["strict"]
        if fmt.get("description") is not None:
            json_schema["description"] = fmt["description"]
        return {"type": "json_schema", "json_schema": json_schema}
    return None


def responses_request_to_chat_params(body: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Extract chat-completions params from a Responses request body.

    Returns ``(params, dropped)`` where ``params`` is a dict that can be merged
    into a chat request body alongside ``model`` and ``messages`` (it never
    contains either of those), and ``dropped`` names the unsupported hosted
    tools (:func:`_dropped_tool_name`) for best-effort warning logging.

    Field mapping: ``max_output_tokens`` → ``max_tokens``; ``reasoning.effort``
    → ``reasoning_effort``; ``text.format`` → ``response_format``; ``tools`` /
    ``tool_choice`` translated to chat shape. ``temperature``, ``top_p``,
    ``stop``, ``seed``, ``frequency_penalty``, ``presence_penalty``,
    ``parallel_tool_calls`` and ``stream`` pass through when present.
    """
    params: dict[str, Any] = {}
    dropped: list[str] = []

    if body.get("max_output_tokens") is not None:
        params["max_tokens"] = body["max_output_tokens"]
    for key in (
        "temperature",
        "top_p",
        "stop",
        "seed",
        "frequency_penalty",
        "presence_penalty",
        "parallel_tool_calls",
        "stream",
    ):
        if body.get(key) is not None:
            params[key] = body[key]

    reasoning = body.get("reasoning")
    if isinstance(reasoning, dict) and reasoning.get("effort"):
        params["reasoning_effort"] = reasoning["effort"]

    response_format = _convert_text_format(body.get("text"))
    if response_format is not None:
        params["response_format"] = response_format

    chat_tools, dropped_tools = _convert_tools(body.get("tools"))
    if chat_tools:
        params["tools"] = chat_tools
    dropped.extend(dropped_tools)

    if body.get("tool_choice") is not None:
        params["tool_choice"] = _convert_tool_choice(body["tool_choice"])

    return params, dropped


# --- a turn's messages, and what else holds their text ---------------------


@dataclass(frozen=True, slots=True)
class SharedText:
    """A text held as its place in a longer string, and read out only where it is written.

    The chat request a Responses turn becomes joins the turn's system-level
    text into one new string (:func:`turn_messages`), and holds it for as
    long as the turn is served. The instructions the answer echoes, and the
    system items a stored turn keeps, are each a part of that string: held
    this way, they keep no second copy of their text meanwhile
    (:func:`written`, :func:`written_messages`).
    """

    source: str
    start: int
    end: int

    def read(self) -> str:
        """The text, copied out of the string it is a part of."""
        return self.source[self.start : self.end]


@dataclass(frozen=True, slots=True)
class TurnMessages:
    """The messages a Responses turn's chat request carries, and what holds their text besides."""

    #: The chat request's messages, every system message collapsed into the first.
    chat: list[dict[str, Any]]
    #: The instructions' place in the text the chat request joined them into,
    #: or None where it carries the instructions as they were sent.
    instructions: SharedText | None
    #: The conversation as a stored turn keeps it, sharing that text too.
    conversation: list[dict[str, Any]]


def turn_messages(instructions: Any, conversation: list[dict[str, Any]]) -> TurnMessages:
    """The chat messages of a Responses turn of *instructions* and *conversation*.

    The chat request carries the instructions, when there are any, as a
    leading system message, then the conversation, with every system message
    in it collapsed into that leading one (:func:`merge_leading_system_messages`):
    some backends refuse two, or one that is not first. Where there are two
    or more, their text is joined into a new string, which the chat request
    holds while it is served. So do the answer, which echoes the
    instructions, and a stored turn, which keeps the conversation as it was
    sent; each text of theirs that the join copied is held as its place in
    the joined string (:class:`SharedText`), once it is found there, and is
    read out where it is written. Costs a comparison of the joined text with
    the texts it was joined from, which copies nothing.
    """
    chat: list[dict[str, Any]] = (
        [{"role": "system", "content": instructions}] if instructions else []
    )
    chat.extend(conversation)
    merged = merge_leading_system_messages(chat)
    systems = [message for message in chat if message.get("role") == "system"]
    joined = merged[0].get("content") if merged else None
    if len(systems) < 2 or not isinstance(joined, str):
        return TurnMessages(chat=merged, instructions=None, conversation=conversation)
    shared: dict[int, dict[str, Any]] = {}
    at = 0
    for message in systems:
        content, length = _sharing(message.get("content"), joined, at)
        shared[id(message)] = {**message, "content": content}
        if length:
            at += length + len(_SYSTEM_SEPARATOR)
    lead = shared[id(chat[0])]["content"] if instructions else None
    return TurnMessages(
        chat=merged,
        instructions=lead if isinstance(lead, SharedText) else None,
        conversation=[shared.get(id(message), message) for message in conversation],
    )


#: What :func:`merge_leading_system_messages` joins system messages' text
#: with, and :func:`flatten_text_content` the texts of one message's parts.
_SYSTEM_SEPARATOR = "\n\n"
_PART_SEPARATOR = "\n"


def _sharing(content: Any, joined: str, start: int) -> tuple[Any, int]:
    """*content* holding its texts as their places in *joined*, and the length it takes there.

    *start* is where the text :func:`flatten_text_content` makes of
    *content* starts in *joined*: a string whole, or the texts of a list's
    parts, or of a lone part, joined by newlines. A text not found where the
    join put it is held as it was.
    """
    if isinstance(content, str):
        return _placed(content, joined, start), len(content)
    if not isinstance(content, dict | list):
        return content, len(flatten_text_content(content))
    parts: list[Any] = []
    at = start
    for part in [content] if isinstance(content, dict) else content:
        text = (
            part if isinstance(part, str) else part.get("text") if isinstance(part, dict) else None
        )
        if isinstance(text, str) and text:
            placed = _placed(text, joined, at)
            part = placed if isinstance(part, str) else {**part, "text": placed}
            at += len(text) + len(_PART_SEPARATOR)
        parts.append(part)
    length = max(at - start - len(_PART_SEPARATOR), 0)
    return (parts[0] if isinstance(content, dict) else parts), length


def _placed(text: str, joined: str, start: int) -> str | SharedText:
    """*text* as its place in *joined*, if it is there from *start*, and else *text* itself."""
    # Compared where it stands, with no copy of either.
    if text and joined.startswith(text, start):
        return SharedText(joined, start, start + len(text))
    return text


def written(value: Any) -> Any:
    """*value* as it is written: a :class:`SharedText` read out, anything else as it is."""
    return value.read() if isinstance(value, SharedText) else value


def written_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """*messages* as they were sent: each text held as a :class:`SharedText` read out."""
    return [_written_message(message) for message in messages]


def _written_message(message: Any) -> Any:
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, SharedText):
        return {**message, "content": content.read()}
    if isinstance(content, dict) and _holds_shared_text(content):
        return {**message, "content": _written_part(content)}
    if isinstance(content, list) and any(_holds_shared_text(part) for part in content):
        return {**message, "content": [_written_part(part) for part in content]}
    return message


def _holds_shared_text(part: Any) -> bool:
    return isinstance(part, SharedText) or (
        isinstance(part, dict) and isinstance(part.get("text"), SharedText)
    )


def _written_part(part: Any) -> Any:
    if isinstance(part, SharedText):
        return part.read()
    if isinstance(part, dict) and isinstance(part.get("text"), SharedText):
        return {**part, "text": part["text"].read()}
    return part


# --- response translation (non-streaming) ----------------------------------


def _map_status(finish_reason: str | None) -> tuple[str, dict[str, Any] | None]:
    """Map a chat ``finish_reason`` to a Responses ``(status, incomplete)``."""
    if finish_reason == "length":
        return "incomplete", {"reason": "max_output_tokens"}
    if finish_reason == "content_filter":
        return "incomplete", {"reason": "content_filter"}
    # "stop", "tool_calls", "function_call", None → completed.
    return "completed", None


def _map_usage(chat_usage: dict[str, Any] | None) -> dict[str, Any] | None:
    """Translate chat ``usage`` to the Responses usage shape.

    Preserve three distinct cache-evidence states for those who read the
    Responses usage: clients (the FI Gateway among them) and the batch worker,
    which takes an item's cache count from it. (The gateway's own api_logs,
    billing and RouteWise observations read the chat usage before
    translation.) The states:

    - UNKNOWN: the provider reported no cache measurement at all. Emit
      ``cache_read_reported: false``; ``cached_tokens`` stays 0 only because
      the public Responses schema requires a number there, and is NOT
      evidence of a miss.
    - MISS: the provider explicitly reported a count of 0. Emit
      ``cache_read_reported: true`` with ``cached_tokens: 0``.
    - HIT: the provider reported a positive count. Emit
      ``cache_read_reported: true`` with ``cached_tokens: N``.

    The indicator is the single authority for the state. A consumer that
    reads only ``cached_tokens`` cannot tell UNKNOWN from MISS, which is the
    defect that made staging MiniMax-M3 traffic score a fabricated miss on
    every request: the upstream chat surface there omits cache fields
    entirely, so the previous code emitted ``cached_tokens: 0`` and every
    reader of the Responses usage saw a measured miss.

    What the chat usage says about money -- the request's charge and the
    caller's quota (``BILLING_USAGE_FIELDS``) -- is carried over as it is.
    """
    if not chat_usage:
        return None
    input_tokens = int(chat_usage.get("prompt_tokens", 0) or 0)
    output_tokens = int(chat_usage.get("completion_tokens", 0) or 0)
    total = int(chat_usage.get("total_tokens", input_tokens + output_tokens) or 0)
    # Accept both the gateway-normalised flat keys and the raw OpenAI nested
    # shapes (prompt_tokens_details.cached_tokens /
    # completion_tokens_details.reasoning_tokens) so cache/reasoning tokens are
    # not under-reported for providers that emit the nested form.
    normalized = normalize_usage(chat_usage) or {}
    completion_details = normalized.get("completion_tokens_details") or {}
    cached = normalized.get("cache_read_tokens")
    # A normalized count is a measurement only when it is a real count.
    # Presence alone is not enough: ``normalize_usage`` keeps a None-valued
    # ``cache_read_tokens`` key, and such a null means the provider reported
    # nothing, which must not be coerced into a miss.
    cache_reported = cached is not None
    reasoning = int(
        normalized.get("reasoning_tokens") or completion_details.get("reasoning_tokens") or 0
    )
    return {
        "input_tokens": input_tokens,
        "input_tokens_details": {
            # The public shape requires a numeric field, so an unreported
            # measurement is serialized as 0 for SDK compatibility.
            "cached_tokens": cached if cached is not None else 0,
        },
        # Distinguishes a provider-reported miss (true) from an unreported
        # measurement (false). Consumers that need the three-state contract
        # read this flag; a consumer reading only cached_tokens cannot tell
        # UNKNOWN from MISS.
        "cache_read_reported": cache_reported,
        "output_tokens": output_tokens,
        "output_tokens_details": {"reasoning_tokens": reasoning},
        "total_tokens": total,
        **{key: chat_usage[key] for key in BILLING_USAGE_FIELDS if key in chat_usage},
    }


def _output_items_from_message(
    message: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build Responses ``output`` items from an assistant chat message.

    A non-empty ``content`` yields a ``message`` item with an ``output_text``
    content part; ``tool_calls`` each yield a ``function_call`` item.
    """
    output: list[dict[str, Any]] = []
    content = message.get("content")
    if isinstance(content, str) and content:
        output.append(
            {
                "type": "message",
                "id": _msg_item_id(),
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": content, "annotations": []}],
            }
        )
    for tc in message.get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        output.append(
            {
                "type": "function_call",
                "id": _fc_item_id(),
                "call_id": tc.get("id", ""),
                "name": fn.get("name", ""),
                "arguments": fn.get("arguments", "") or "",
                "status": "completed",
            }
        )
    return output


def assistant_message_from_chat(chat: dict[str, Any]) -> dict[str, Any]:
    """Extract the assistant chat message (content + tool_calls) for storage.

    Used to append the model's turn onto the persisted conversation so a
    follow-up request via ``previous_response_id`` can replay it. ``reasoning_content``
    is preserved because some providers (e.g. DeepSeek) require the assistant's
    reasoning history to be echoed back in thinking-mode tool flows. A turn with
    neither text nor tool calls, such as one cut off while reasoning, has empty
    content rather than null: the adapter drops null fields, and upstreams refuse
    an assistant message with neither ``content`` nor ``tool_calls``.
    """
    choices = chat.get("choices") or []
    message = (choices[0].get("message") if choices else None) or {}
    out: dict[str, Any] = {"role": "assistant", "content": message.get("content")}
    if message.get("tool_calls"):
        out["tool_calls"] = message["tool_calls"]
    elif out["content"] is None:
        out["content"] = ""
    if message.get("reasoning_content"):
        out["reasoning_content"] = message["reasoning_content"]
    return out


#: The request fields a Responses object echoes (:func:`_echo_request_fields`).
_ECHOED_REQUEST_FIELDS = (
    "instructions",
    "max_output_tokens",
    "temperature",
    "top_p",
    "tools",
    "tool_choice",
    "parallel_tool_calls",
    "text",
    "reasoning",
    "metadata",
    "truncation",
)


#: The Responses API's bounds on ``metadata``: its pairs, and the characters
#: of a key and of a value, which is a string.
METADATA_MAX_PAIRS = 16
METADATA_KEY_MAX_CHARS = 64
METADATA_VALUE_MAX_CHARS = 512

#: The values ``truncation`` takes.
_TRUNCATION_MODES = ("auto", "disabled")

#: The fields of a function tool in the Responses shape; the request forwards them.
_FUNCTION_TOOL_FIELDS = ("type", "name", "description", "parameters", "strict")

#: The fields of ``text.format`` and ``reasoning`` the Responses API defines.
_FORMAT_FIELDS = ("type", "name", "schema", "description", "strict")
_REASONING_FIELDS = ("effort", "summary", "generate_summary")


def echo_problem(request_body: dict[str, Any]) -> str | None:
    """Why *request_body*'s ``truncation`` or ``metadata`` is not one the Responses API takes.

    None when both are. A Responses object echoes both, and nothing else
    reads them, so they are held to what the API defines for them: a mode,
    and at most :data:`METADATA_MAX_PAIRS` short string pairs.
    """
    truncation = request_body.get("truncation")
    if truncation is not None and truncation not in _TRUNCATION_MODES:
        return "Invalid 'truncation': expected 'auto' or 'disabled'"
    metadata = request_body.get("metadata")
    if metadata is None:
        return None
    if (
        not isinstance(metadata, dict)
        or len(metadata) > METADATA_MAX_PAIRS
        or not all(
            isinstance(key, str)
            and len(key) <= METADATA_KEY_MAX_CHARS
            and isinstance(value, str)
            and len(value) <= METADATA_VALUE_MAX_CHARS
            for key, value in metadata.items()
        )
    ):
        return (
            f"Invalid 'metadata': expected an object of at most {METADATA_MAX_PAIRS} pairs,"
            f" whose keys are strings of at most {METADATA_KEY_MAX_CHARS} characters and"
            f" whose values are strings of at most {METADATA_VALUE_MAX_CHARS}"
        )
    return None


def _is_forwarded_tool(tool: Any) -> bool:
    """Whether the chat request carries *tool* on: a function tool (:func:`_convert_tools`)."""
    return isinstance(tool, dict) and tool.get("type", "function") == "function"


def _echoed_tool(tool: dict[str, Any]) -> dict[str, Any]:
    """A function tool as it is echoed: a chat-shaped one as sent, a flat one in its own fields."""
    if "function" in tool and "name" not in tool:
        return tool  # forwarded as it is
    if all(key in _FUNCTION_TOOL_FIELDS for key in tool):
        return tool
    return {key: tool[key] for key in _FUNCTION_TOOL_FIELDS if key in tool}


def _held_as_sent(key: str, value: Any) -> bool:
    """Whether an echoed field's *value* costs nothing to hold: small, or held for the request."""
    if value is None or isinstance(value, bool | int | float):
        return True
    if key in ("truncation", "metadata"):
        return True  # held to what the API defines (echo_problem)
    if key == "instructions" and isinstance(value, str | SharedText):
        # The chat request carries the same string, or one it is a part of.
        return True
    if key == "tool_choice" and isinstance(value, str):
        return True  # the chat request carries the same string
    # A tool_choice naming anything but a function is forwarded as it is.
    return key == "tool_choice" and isinstance(value, dict) and value.get("type") != "function"


def request_echo(
    request_body: dict[str, Any],
    max_chars: int = LOGGED_FIELDS_MAX_CHARS,
    *,
    shared_instructions: SharedText | None = None,
) -> dict[str, Any]:
    """The fields of *request_body* a Responses object echoes, as a request body of its own.

    A stream holds what it echoes for as long as it runs, and what the chat
    request does not carry on is held for the echo alone: a hosted tool, a
    ``reasoning`` summary, ``text.verbosity``, a value of a type the API
    does not define. So the echo holds as sent what is small or what the
    chat request holds anyway (``instructions`` text, the function tools,
    the ``text.format`` it forwards), and of the rest what fits in
    *max_chars* together, each whole, smallest first; ``text`` and
    ``reasoning`` keep only the fields the API defines. What does not fit is
    echoed as if it had not been sent (:func:`_echo_request_fields`).
    Where the chat request joined the ``instructions`` text with other text,
    the echo holds *shared_instructions*, its place in the joined string
    (:attr:`TurnMessages.instructions`), in place of the string sent.
    ``truncation`` and ``metadata`` must have passed :func:`echo_problem`.
    Costs at most a budget's walk per value.
    """
    echo: dict[str, Any] = {}
    # (field, place in it or None for the whole field, value) of what is
    # held for the echo alone.
    unread: list[tuple[str, Any, Any]] = []
    for key in _ECHOED_REQUEST_FIELDS:
        if key not in request_body:
            continue
        value = request_body[key]
        if key == "instructions" and shared_instructions is not None:
            value = shared_instructions
        if key == "tools" and isinstance(value, list):
            echo[key] = []
            for index, tool in enumerate(value):
                if _is_forwarded_tool(tool):
                    echo[key].append((index, _echoed_tool(tool)))
                else:
                    unread.append((key, index, tool))
        elif key == "text" and isinstance(value, dict):
            echo[key] = {}
            fmt = value.get("format")
            format_type = fmt.get("type") if isinstance(fmt, dict) else None
            if format_type == "json_schema":
                # Forwarded as the chat request's response_format.
                echo[key]["format"] = {name: fmt[name] for name in _FORMAT_FIELDS if name in fmt}
            elif format_type in ("text", "json_object"):
                echo[key]["format"] = {"type": format_type}
            elif "format" in value:
                unread.append((key, "format", fmt))
            if "verbosity" in value:
                unread.append((key, "verbosity", value["verbosity"]))
        elif key == "reasoning" and isinstance(value, dict):
            defined = {name: value[name] for name in _REASONING_FIELDS if name in value}
            unread.append((key, None, defined))
        elif _held_as_sent(key, value):
            echo[key] = value
        else:
            unread.append((key, None, value))
    sized: list[tuple[int, str, Any, Any]] = []
    for key, place, value in unread:
        size = json_size_within(value, max_chars)
        if size is not None:
            sized.append((size, key, place, value))
    left = max_chars
    for size, key, place, value in sorted(sized, key=lambda entry: entry[0]):
        if size > left:
            break
        left -= size
        if place is None:
            echo[key] = value
        elif key == "tools":
            echo[key].append((place, value))
        else:
            echo[key][place] = value
    if isinstance(request_body.get("tools"), list):
        echo["tools"] = [tool for _, tool in sorted(echo["tools"], key=lambda entry: entry[0])]
    return echo


def _echo_request_fields(target: dict[str, Any], request_body: dict[str, Any]) -> None:
    """Copy request-echo fields onto a Responses object, mirroring OpenAI."""
    target["instructions"] = written(request_body.get("instructions"))
    target["max_output_tokens"] = request_body.get("max_output_tokens")
    target["temperature"] = request_body.get("temperature")
    target["top_p"] = request_body.get("top_p")
    target["tools"] = request_body.get("tools") or []
    target["tool_choice"] = request_body.get("tool_choice", "auto")
    target["parallel_tool_calls"] = request_body.get("parallel_tool_calls", True)
    target["text"] = request_body.get("text") or {"format": {"type": "text"}}
    target["reasoning"] = request_body.get("reasoning") or {"effort": None, "summary": None}
    target["metadata"] = request_body.get("metadata") or {}
    target["truncation"] = request_body.get("truncation", "disabled")


def chat_response_to_responses(
    chat: dict[str, Any],
    *,
    response_id: str,
    created_at: int,
    model: str,
    request_body: dict[str, Any],
    previous_response_id: str | None = None,
    store: bool = True,
) -> dict[str, Any]:
    """Translate a ``chat.completion`` dict into a Responses object dict."""
    choices = chat.get("choices") or []
    choice = choices[0] if choices else {}
    message = choice.get("message") or {}
    finish_reason = choice.get("finish_reason")
    status, incomplete = _map_status(finish_reason)

    response: dict[str, Any] = {
        "id": response_id,
        "object": "response",
        "created_at": created_at,
        "status": status,
        "error": None,
        "incomplete_details": incomplete,
        "model": model,
        "output": _output_items_from_message(message),
        "previous_response_id": previous_response_id,
        "store": store,
    }
    _echo_request_fields(response, request_body)
    usage = _map_usage(chat.get("usage"))
    if usage is not None:
        response["usage"] = usage
    return response


# --- response translation (streaming) --------------------------------------


def _sse(event_type: str, payload: dict[str, Any]) -> str:
    """Serialize one Responses SSE event."""
    return f"event: {event_type}\ndata: {dumps_json_str(payload)}\n\n"


def _sse_bytes(event_type: str, payload: dict[str, Any]) -> bytes:
    """Serialize one Responses SSE event directly to UTF-8 wire bytes."""
    return format_sse_event_bytes(event_type, payload)


class ResponsesStreamTranslator:
    """Convert an OpenAI chat-completions SSE stream to Responses SSE events.

    Fed the chunk strings emitted by the ``/v1/chat/completions`` streaming
    handler (each a complete ``data: {...}`` frame, a ``: keepalive`` comment,
    or ``data: [DONE]``), it emits the Responses event sequence:

        response.created → response.in_progress
        → response.output_item.added (message)
        → response.content_part.added (output_text)
        → response.output_text.delta (per token)
        → response.output_text.done → response.content_part.done
        → response.output_item.done
        [ → function_call items with response.function_call_arguments.delta ]
        → response.completed

    On an upstream error chunk it emits ``response.failed`` + ``error``.

    After :meth:`finalize` the accumulated :attr:`final_response`,
    :attr:`assistant_message` and :attr:`usage` are available for persistence.
    """

    def __init__(
        self,
        *,
        response_id: str,
        created_at: int,
        model: str,
        request_body: dict[str, Any],
        previous_response_id: str | None = None,
        store: bool = True,
    ) -> None:
        self._response_id = response_id
        self._created_at = created_at
        self._model = model
        self._request_body = request_body
        self._previous_response_id = previous_response_id
        self._store = store

        self._seq = 0
        self._created_emitted = False
        # Position in the response ``output`` array, assigned-then-incremented
        # per output item so the first emitted item is always index 0 (whether
        # it is text or a tool call).
        self._next_output_index = 0

        # Currently-open text message item (a stream may open several, e.g.
        # text → tool call → text). Each is tracked as its own output item.
        self._cur_text_id: str | None = None
        self._cur_text_index: int | None = None
        # The open item's text, and the reasoning, kept as ``StreamText`` and
        # read once: appending to a string held in an attribute or a dict copies
        # all of it on every delta, quadratic in the answer. Tool-call arguments
        # below are kept the same way.
        self._cur_text = StreamText()
        # Completed text segments: {"item_id", "output_index", "text"}.
        self._text_segments: list[dict[str, Any]] = []
        # Accumulated reasoning_content (not emitted as Responses output, but
        # carried into the persisted assistant message for chaining — some
        # providers require it echoed in thinking-mode tool flows).
        self._reasoning_accum = StreamText()

        # Tool call accumulation, keyed by chat delta index.
        self._tool_calls: dict[int, dict[str, Any]] = {}
        self._tool_order: list[int] = []

        self._finish_reason: str | None = None
        self._usage: dict[str, Any] | None = None
        self._failed = False
        self._error_payload: dict[str, Any] | None = None

        self._final_response: dict[str, Any] | None = None
        self._assistant_message: dict[str, Any] | None = None

    # -- public accessors ----------------------------------------------------

    @property
    def final_response(self) -> dict[str, Any] | None:
        """The terminal Responses object, available after :meth:`finalize`."""
        return self._final_response

    @property
    def assistant_message(self) -> dict[str, Any] | None:
        """The assistant chat message (for persistence), set by :meth:`finalize`."""
        return self._assistant_message

    @property
    def usage(self) -> dict[str, Any] | None:
        """Raw chat usage captured from the final upstream chunk, if any."""
        return self._usage

    @property
    def failed(self) -> bool:
        """True when an upstream error chunk was seen."""
        return self._failed

    # -- event helpers -------------------------------------------------------

    def _next_seq(self) -> int:
        n = self._seq
        self._seq += 1
        return n

    def _skeleton(self, status: str) -> dict[str, Any]:
        """Build a Responses object skeleton at the given status."""
        resp: dict[str, Any] = {
            "id": self._response_id,
            "object": "response",
            "created_at": self._created_at,
            "status": status,
            "error": None,
            "incomplete_details": None,
            "model": self._model,
            "output": [],
            "previous_response_id": self._previous_response_id,
            "store": self._store,
        }
        _echo_request_fields(resp, self._request_body)
        return resp

    def _emit(self, event_type: str, extra: dict[str, Any]) -> str:
        payload = {"type": event_type, "sequence_number": self._next_seq()}
        payload.update(extra)
        return _sse(event_type, payload)

    def _emit_bytes(self, event_type: str, extra: dict[str, Any]) -> bytes:
        payload = {"type": event_type, "sequence_number": self._next_seq()}
        payload.update(extra)
        return _sse_bytes(event_type, payload)

    # -- feed / finalize -----------------------------------------------------

    def feed(self, chunk: StreamChunk) -> Iterator[str]:
        """Process one chat stream chunk; yield Responses SSE events."""
        for raw in self.iter_feed_bytes(chunk):
            yield raw.decode("utf-8")

    def iter_feed_bytes(self, chunk: StreamChunk) -> Iterator[bytes]:
        """Process one chat stream chunk; yield each Responses SSE event as UTF-8 bytes."""
        if isinstance(chunk, dict):
            yield from self._process_obj(chunk)
            return
        if isinstance(chunk, str) and chunk.lstrip().startswith(":"):
            # Forward the delegate's keepalive comments so idle Responses
            # streams aren't dropped by proxies/clients, matching the chat
            # surface's behavior.
            yield b": keepalive\n\n"

    def _process_obj(self, obj: dict[str, Any]) -> Iterator[bytes]:
        if not isinstance(obj, dict):
            return

        error = obj.get("error")
        if isinstance(error, dict):
            self._failed = True
            self._error_payload = {
                "code": str(error.get("code") or "server_error"),
                "message": error.get("message") or "upstream error",
            }
            return

        if not self._created_emitted:
            self._created_emitted = True
            yield self._emit_bytes("response.created", {"response": self._skeleton("in_progress")})
            yield self._emit_bytes(
                "response.in_progress", {"response": self._skeleton("in_progress")}
            )

        if obj.get("usage"):
            self._usage = obj["usage"]

        choices = obj.get("choices") or []
        if not choices:
            return
        choice = choices[0]
        delta = choice.get("delta") or {}
        if choice.get("finish_reason"):
            self._finish_reason = choice["finish_reason"]

        content = delta.get("content")
        if isinstance(content, str) and content:
            yield from self._feed_text(content)

        reasoning = (
            delta.get("reasoning_content") or delta.get("reasoning") or delta.get("thinking")
        )
        if isinstance(reasoning, str) and reasoning:
            self._reasoning_accum.append(reasoning)

        tool_calls = delta.get("tool_calls")
        if tool_calls:
            yield from self._feed_tool_calls(tool_calls)

    def _feed_text(self, content: str) -> Iterator[bytes]:
        if self._cur_text_id is None:
            self._cur_text_id = _msg_item_id()
            self._cur_text_index = self._next_output_index
            self._next_output_index += 1
            self._cur_text = StreamText()
            item = {
                "type": "message",
                "id": self._cur_text_id,
                "status": "in_progress",
                "role": "assistant",
                "content": [],
            }
            yield self._emit_bytes(
                "response.output_item.added",
                {"output_index": self._cur_text_index, "item": item},
            )
            yield self._emit_bytes(
                "response.content_part.added",
                {
                    "item_id": self._cur_text_id,
                    "output_index": self._cur_text_index,
                    "content_index": 0,
                    "part": {"type": "output_text", "text": "", "annotations": []},
                },
            )
        self._cur_text.append(content)
        yield self._emit_bytes(
            "response.output_text.delta",
            {
                "item_id": self._cur_text_id,
                "output_index": self._cur_text_index,
                "content_index": 0,
                "delta": content,
            },
        )

    def _feed_tool_calls(self, tool_calls: list[dict[str, Any]]) -> Iterator[bytes]:
        # Close an open text block before any tool call opens.
        if self._cur_text_id is not None:
            yield from self._close_text_block()

        for tc in tool_calls:
            if not isinstance(tc, dict):
                continue
            idx = tc.get("index", 0)
            fn = tc.get("function") or {}
            is_new = idx not in self._tool_calls
            if is_new:
                self._tool_calls[idx] = {
                    "item_id": _fc_item_id(),
                    "output_index": self._next_output_index,
                    "call_id": "",
                    "name": "",
                    "arguments": StreamText(),
                }
                self._next_output_index += 1
                self._tool_order.append(idx)
            state = self._tool_calls[idx]
            # Capture id/name fragments (name may arrive in pieces) before
            # emitting the item-added event so it carries what we know.
            if tc.get("id"):
                state["call_id"] = tc["id"]
            if fn.get("name"):
                state["name"] += fn["name"]
            if is_new:
                yield self._emit_bytes(
                    "response.output_item.added",
                    {
                        "output_index": state["output_index"],
                        "item": {
                            "type": "function_call",
                            "id": state["item_id"],
                            "call_id": state["call_id"],
                            "name": state["name"],
                            "arguments": "",
                            "status": "in_progress",
                        },
                    },
                )
            arg_delta = fn.get("arguments")
            if arg_delta:
                if not isinstance(arg_delta, str):
                    # What appending it to the arguments raised, here, as before.
                    raise TypeError(f"arguments delta is {type(arg_delta).__name__}, not str")
                state["arguments"].append(arg_delta)
                yield self._emit_bytes(
                    "response.function_call_arguments.delta",
                    {
                        "item_id": state["item_id"],
                        "output_index": state["output_index"],
                        "delta": arg_delta,
                    },
                )

    def _close_text_block(self) -> Iterator[bytes]:
        item_id = self._cur_text_id
        if item_id is None:
            return
        text_oi = self._cur_text_index
        text = self._cur_text.text
        # Reset current-item state so a later text run opens a fresh item.
        self._cur_text_id = None
        self._cur_text_index = None
        self._cur_text = StreamText()
        yield self._emit_bytes(
            "response.output_text.done",
            {
                "item_id": item_id,
                "output_index": text_oi,
                "content_index": 0,
                "text": text,
            },
        )
        part = {"type": "output_text", "text": text, "annotations": []}
        yield self._emit_bytes(
            "response.content_part.done",
            {
                "item_id": item_id,
                "output_index": text_oi,
                "content_index": 0,
                "part": part,
            },
        )
        yield self._emit_bytes(
            "response.output_item.done",
            {
                "output_index": text_oi,
                "item": {
                    "type": "message",
                    "id": item_id,
                    "status": "completed",
                    "role": "assistant",
                    "content": [part],
                },
            },
        )
        self._text_segments.append({"item_id": item_id, "output_index": text_oi, "text": text})

    def _cut_off(self, arguments: str) -> bool:
        """Whether a call holding *arguments* was still being written when the stream stopped."""
        if self._finish_reason is not None:
            return False
        try:
            json.loads(arguments)
        except ValueError:
            return True
        return False

    def finalize(self, *, interrupted: bool = False) -> Iterator[str]:
        """Emit the closing events and the terminal ``response.completed``."""
        for raw in self.iter_finalize_bytes(interrupted=interrupted):
            yield raw.decode("utf-8")

    def iter_finalize_bytes(self, *, interrupted: bool = False) -> Iterator[bytes]:
        """Emit each closing event and terminal ``response.completed`` as UTF-8 bytes."""
        # Close a still-open text block (no tool call followed it).
        if self._cur_text_id is not None:
            yield from self._close_text_block()

        if self._failed:
            err = self._error_payload or {"code": "server_error", "message": "upstream error"}
            failed = self._skeleton("failed")
            failed["error"] = err
            self._final_response = failed
            yield self._emit_bytes("response.failed", {"response": failed})
            yield self._emit_bytes("error", dict(err))
            return

        # Finalize items. Collect each with its streamed ``output_index`` so the
        # terminal ``output`` array can be ordered to match the live events
        # (a tool call may precede text, taking index 0; text may resume after a
        # tool call as a second message item).
        indexed_output: list[tuple[int, dict[str, Any]]] = []
        for seg in self._text_segments:
            if not seg["text"]:
                continue
            indexed_output.append(
                (
                    seg["output_index"],
                    {
                        "type": "message",
                        "id": seg["item_id"],
                        "status": "completed",
                        "role": "assistant",
                        "content": [
                            {"type": "output_text", "text": seg["text"], "annotations": []}
                        ],
                    },
                )
            )
        tool_calls_for_msg: list[dict[str, Any]] = []
        for idx in self._tool_order:
            st = self._tool_calls[idx]
            st["arguments"] = st["arguments"].text
            if interrupted and self._cut_off(st["arguments"]):
                continue
            item = {
                "type": "function_call",
                "id": st["item_id"],
                "call_id": st["call_id"],
                "name": st["name"],
                "arguments": st["arguments"],
                "status": "completed",
            }
            yield self._emit_bytes(
                "response.function_call_arguments.done",
                {
                    "item_id": st["item_id"],
                    "output_index": st["output_index"],
                    "arguments": st["arguments"],
                },
            )
            yield self._emit_bytes(
                "response.output_item.done",
                {"output_index": st["output_index"], "item": item},
            )
            indexed_output.append((st["output_index"], item))
            tool_calls_for_msg.append(
                {
                    "id": st["call_id"],
                    "type": "function",
                    "function": {"name": st["name"], "arguments": st["arguments"]},
                }
            )

        output = [item for _, item in sorted(indexed_output, key=lambda pair: pair[0])]

        status, incomplete = _map_status(self._finish_reason)
        final = self._skeleton(status)
        final["incomplete_details"] = incomplete
        final["output"] = output
        usage = _map_usage(self._usage)
        if usage is not None:
            final["usage"] = usage
        self._final_response = final

        full_text = "".join(seg["text"] for seg in self._text_segments)
        assistant_msg: dict[str, Any] = {
            "role": "assistant",
            # Not null without tool calls: see :func:`assistant_message_from_chat`.
            "content": full_text or (None if tool_calls_for_msg else ""),
        }
        if tool_calls_for_msg:
            assistant_msg["tool_calls"] = tool_calls_for_msg
        reasoning = self._reasoning_accum.text
        if reasoning:
            assistant_msg["reasoning_content"] = reasoning
        self._assistant_message = assistant_msg

        # Truncated responses (length / content_filter) terminate with
        # ``response.incomplete``, not ``response.completed`` — clients dispatch
        # on the terminal event type.
        terminal = "response.incomplete" if status == "incomplete" else "response.completed"
        yield self._emit_bytes(terminal, {"response": final})


def now_ts() -> int:
    """Return the current Unix timestamp (seconds)."""
    return int(time.time())
