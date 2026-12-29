"""Anthropic Messages <-> OpenAI Chat Completions translator (reverse direction).

Forward direction (OpenAI -> Anthropic) lives in serving/adapters/claude_format.py.
This module handles the reverse direction needed when Anthropic-format requests
arrive on the northbound surface and must be dispatched to OpenAI-style backends.

Pure functions plus one stateful streaming translator. No I/O, no logging.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from collections import deque
from contextlib import aclosing
from typing import TYPE_CHECKING, Any

import aiohttp

from serving.adapters.reasoning_effort import ResolvedReasoning
from serving.protocols.openai_chat_serializer import MATCHED_STOP_KEY
from serving.storage.utils import billable_output_tokens
from serving.stream import CodecBatch, ContentSSEBytes, FramingSSEBytes
from serving.utils import context as req_ctx
from serving.utils.token_utils import (
    extract_cache_tokens,
    extract_reasoning_tokens,
    optional_token_count,
    usage_count,
)
from serving.utils.tokens import estimate_prompt_tokens_bounded
from serving.utils.tool_json import loads_tool_json

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterator

    from serving.stream import StreamChunk

# ---------------------------------------------------------------------------
# Request translation: Anthropic -> OpenAI
# ---------------------------------------------------------------------------


class UntranslatableRequest(aiohttp.ClientResponseError):
    """A request the translation cannot read. A 400, raised before any upstream I/O.

    :func:`anthropic_request_to_openai` reads nothing but the client's body, so
    an error it raises is about that body and never about the endpoint the
    request was bound for. Raised as it was -- a ``TypeError`` from a text block
    whose ``text`` is a number -- it reached ``/v1/messages``'s catch-all, was
    answered 502 and was counted by that endpoint's circuit breaker: three such
    requests from one caller opened the circuit for every caller of the model,
    with nothing sent upstream. An ``aiohttp`` ``ClientResponseError`` with status
    400, as ``ReasoningEffortRefused`` is, so every caller handles it as the
    upstream 400 it stands in for: the breaker exempts it as a client error, and
    ``/v1/messages`` answers ``invalid_request_error``. The error it replaces is
    its ``__cause__``. The conversions of a chat request raise it too, through
    :func:`serving.adapters.base.converts_client_body`.
    """

    def __init__(
        self,
        message: str = "Invalid request: a message or system block has an unsupported shape",
    ) -> None:
        super().__init__(
            request_info=None,  # type: ignore[arg-type]
            history=(),
            status=400,
            message=message,
        )

    def __str__(self) -> str:
        # ``ClientResponseError.__str__`` reads the request's URL, and there is none.
        return f"400, message={self.message!r}"


def anthropic_request_to_openai(
    body: dict[str, Any],
    *,
    tool_images: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Translate an Anthropic Messages API request to OpenAI Chat Completions.

    Args:
        body: The Anthropic Messages request.
        tool_images: Whether the destination reads images. When it does, an
            image a ``tool_result`` returned is carried in the user message
            after the tool messages; when it does not, it is an ``[image]``
            placeholder, so a text-only route keeps answering a conversation
            in which a tool once returned a screenshot.

    Returns:
        (openai_messages, openai_params) where openai_params holds non-message
        fields like max_tokens, temperature, tools, etc.

    Raises:
        UntranslatableRequest: The system prompt or a message has a shape the
            translation cannot read.
    """
    # Only the walk over the client's system prompt and messages is answered as
    # the client's error. ``_place_tool_images`` reads what this function built,
    # and the fields ``_translate_params`` reads are typed by the surface first
    # (``_shape_error``), so an error from either is the gateway's own and stays
    # a gateway error rather than telling a client its valid request is wrong.
    try:
        # An inline `role: "system"` message goes wherever normalize_inline_system
        # puts it, so this path and the native passthrough place it the same way.
        body = normalize_inline_system(body)
        messages: list[dict[str, Any]] = []

        # System prompt -> system message prepended.
        if system_text := _flatten_system(body.get("system")):
            messages.append({"role": "system", "content": system_text})

        for msg in body.get("messages", []):
            if isinstance(msg, dict):
                messages.extend(_translate_message(msg, tool_images=tool_images))
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError) as exc:
        raise UntranslatableRequest() from exc
    messages = _place_tool_images(messages)

    params = _translate_params(body)
    if isinstance(body.get("_resolved_reasoning"), ResolvedReasoning):
        params["_resolved_reasoning"] = body["_resolved_reasoning"]
    return messages, params


def normalize_inline_system(body: dict[str, Any]) -> dict[str, Any]:
    """Move every ``role: "system"`` message out of ``messages``.

    Clients do put system messages inside ``messages``, even though the
    Anthropic surface reserves a top-level field for them: Claude Code sends its
    agent-type listing that way, and some sessions add one on every turn (a
    remaining-token budget, an environment update). Left in place, every
    destination breaks:

    - a native Anthropic upstream is forwarded the body unchanged, and rejects
      an inline system message outright — the role is not in its schema;
    - an OpenAI-style upstream gets a translated body whose system message
      sits after a user message, which strict providers refuse with
      "System message must be at the beginning".

    Where each one goes depends on what precedes it:

    - before the first conversation message, it joins the top-level ``system``
      field. Nothing has been said yet, so this moves nothing out of order;
    - later on, it becomes a ``<system-reminder>`` text block in a neighbouring
      user message: appended to the one just before it, or else put at the head
      of the one just after it, behind its ``tool_result`` blocks, which must
      come first. With no user message on either side, it becomes one.

    A later one must not join the ``system`` field. Clients append these at the
    end of the conversation, and hoisting turns that append into an insertion
    just ahead of the first message: every turn then misses the upstream's
    prefix cache for the entire conversation, re-prefilling hundreds of
    thousands of tokens to add a few dozen. Kept beside the turn it was sent
    with, it stays where the client put it and the prompt stays append-only. Its
    block keeps its other keys, so a client's ``cache_control`` breakpoint keeps
    marking the end of the conversation.

    Normalizing once here means neither route has to know about it. Returns the
    body unchanged (same object) when there is nothing to move, so the common
    case costs one scan and no copy.
    """
    messages = body.get("messages")
    if not isinstance(messages, list) or not any(_is_system_message(m) for m in messages):
        return body

    hoisted: list[dict[str, Any]] = []
    kept: list[Any] = []
    pending: list[dict[str, Any]] = []
    # Index in `kept` of the latest message. A non-dict entry is kept as it was
    # sent but is no message: the translator skips it, so it neither ends the
    # leading run nor stands between a system message and its user turn.
    previous = -1
    # Index in `kept` of the user message last replaced by a copy, which further
    # reminders extend.
    copied = -1
    for message in messages:
        if not isinstance(message, dict):
            kept.append(message)
            continue
        if message.get("role") != "system":
            if pending:
                if message.get("role") == "user":
                    message = _with_reminders(message, pending, at_end=False)
                else:
                    kept.append({"role": "user", "content": pending})
                pending = []
            kept.append(message)
            previous = len(kept) - 1
            continue
        blocks = _system_text_blocks(message.get("content"))
        if previous < 0:
            hoisted.extend(blocks)
        elif blocks:
            reminders = [_as_system_reminder(b) for b in blocks]
            if copied == previous:
                kept[previous]["content"].extend(reminders)
            elif kept[previous].get("role") == "user":
                kept[previous] = _with_reminders(kept[previous], reminders, at_end=True)
                copied = previous
            else:
                pending.extend(reminders)
    if pending:
        kept.append({"role": "user", "content": pending})

    normalized = dict(body)
    normalized["messages"] = kept
    if hoisted:
        existing = body.get("system")
        if isinstance(existing, str) and existing:
            hoisted.insert(0, {"type": "text", "text": existing})
        elif isinstance(existing, list):
            hoisted[:0] = existing
        normalized["system"] = hoisted
    return normalized


def _is_system_message(message: Any) -> bool:
    return isinstance(message, dict) and message.get("role") == "system"


def _system_text_blocks(content: Any) -> list[dict[str, Any]]:
    """Return a system message's non-empty text as text blocks.

    Only text survives: an image in a system message has nowhere to go in
    either destination's system field. Empty text is dropped too, since
    Anthropic rejects an empty text block.
    """
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if isinstance(content, list):
        return [
            b for b in content if isinstance(b, dict) and b.get("type") == "text" and b.get("text")
        ]
    return []


def _as_system_reminder(block: dict[str, Any]) -> dict[str, Any]:
    return {**block, "text": f"<system-reminder>\n{block['text']}\n</system-reminder>"}


def _with_reminders(
    message: dict[str, Any], reminders: list[dict[str, Any]], *, at_end: bool
) -> dict[str, Any]:
    """Return a copy of user ``message`` carrying ``reminders``.

    At the end, or else ahead of its content but after any leading
    ``tool_result`` blocks: Anthropic requires those to open the message that
    answers a ``tool_use``, and the OpenAI translation emits them as ``tool``
    messages that must directly follow the assistant's ``tool_calls``.
    """
    content = message.get("content")
    if isinstance(content, str):
        blocks: list[Any] = [{"type": "text", "text": content}] if content else []
    elif isinstance(content, list):
        blocks = list(content)
    elif isinstance(content, dict):
        blocks = [content]
    else:
        blocks = []
    if at_end:
        split = len(blocks)
    else:
        split = 0
        while split < len(blocks) and _is_tool_result(blocks[split]):
            split += 1
    return {**message, "content": [*blocks[:split], *reminders, *blocks[split:]]}


def _is_tool_result(block: Any) -> bool:
    return isinstance(block, dict) and block.get("type") == "tool_result"


def _flatten_system(system: Any) -> str | None:
    if not system:
        return None
    if isinstance(system, str):
        return system
    if isinstance(system, list):
        parts = []
        for block in system:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
        return "\n\n".join(p for p in parts if p) or None
    return None


def _normalize_tool_input(raw: Any) -> dict[str, Any]:
    """Return an object suitable for OpenAI function-call arguments.

    Anthropic requires ``tool_use.input`` to be an object, but clients can echo
    a raw string after an upstream streaming parser emits malformed partial
    JSON. Recover a JSON-encoded object when possible; otherwise use an empty
    object so one poisoned historical tool call cannot wedge every later turn.
    """
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = loads_tool_json(raw)
        except ValueError:
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def _translate_message(msg: dict[str, Any], *, tool_images: bool = True) -> list[dict[str, Any]]:
    """Translate a single Anthropic message.

    May produce multiple OpenAI messages (tool_result blocks become separate
    role:"tool" messages).
    """
    role = msg.get("role")
    content = msg.get("content")

    if isinstance(content, str):
        return [{"role": role, "content": content}]

    if not isinstance(content, list):
        return [{"role": role, "content": ""}]

    # Bucket blocks: text/image -> content parts, tool_use -> tool_calls,
    # tool_result -> separate role:"tool" messages.
    text_parts: list[dict[str, Any]] = []
    tool_calls: list[dict[str, Any]] = []
    tool_results: list[dict[str, Any]] = []
    text_only_buffer: list[str] = []
    reasoning_parts: list[str] = []

    for block in content:
        if isinstance(block, str):
            # `content: ["hi"]` is not the documented Anthropic shape, but
            # clients send it and the intent is unambiguous. Treating it as a
            # text block beats 500ing on a request we can obviously satisfy.
            text_parts.append({"type": "text", "text": block})
            text_only_buffer.append(block)
            continue
        if not isinstance(block, dict):
            # Anything else (number, null, nested list) carries no content we
            # could translate; dropping it degrades one block instead of the
            # whole conversation. `_flatten_system` already works this way.
            continue
        btype = block.get("type")

        if btype == "text":
            text_parts.append({"type": "text", "text": block.get("text", "")})
            text_only_buffer.append(block.get("text", ""))

        elif btype == "image":
            url = _image_block_to_url(block.get("source", {}))
            if url is not None:
                text_parts.append({"type": "image_url", "image_url": {"url": url}})

        elif btype in _DOCUMENT_BLOCKS:
            document = _document_text(block)
            text_parts.append({"type": "text", "text": document})
            text_only_buffer.append(document)

        elif btype == "tool_use":
            tool_calls.append(
                {
                    "id": block.get("id", ""),
                    "type": "function",
                    "function": {
                        "name": block.get("name", ""),
                        "arguments": json.dumps(_normalize_tool_input(block.get("input", {}))),
                    },
                }
            )

        elif btype == "tool_result":
            tool_results.append(_translate_tool_result(block, carry_images=tool_images))

        elif btype == "thinking" and role == "assistant":
            # An earlier turn's chain of thought, returned by the client. On an
            # OpenAI-compatible upstream it is the assistant message's
            # reasoning, as on /v1/chat/completions (#2137); the signature is
            # Anthropic's alone and goes nowhere.
            thought = block.get("thinking")
            if isinstance(thought, str) and thought:
                reasoning_parts.append(thought)

        # Unknown blocks ignored, redacted_thinking too: it has no text to send.

    out: list[dict[str, Any]] = []

    # tool_result blocks become standalone tool-role messages. OpenAI requires
    # each tool message to directly follow the assistant tool_calls message it
    # answers, so they must precede any user text in this same turn. Claude Code
    # routinely appends <system-reminder> text blocks alongside tool results, so
    # emitting the text first would produce assistant(tool_calls) -> user(text)
    # -> tool(...), which strict upstreams reject.
    out.extend(tool_results)

    # Build the primary translated message (text + image parts + tool_calls +
    # reasoning). A thinking-only turn (a reply cut off while thinking) is still
    # an assistant turn, sent with empty content.
    has_image = any(p.get("type") == "image_url" for p in text_parts)
    if text_parts or tool_calls or reasoning_parts:
        primary: dict[str, Any] = {"role": role}
        if has_image:
            primary["content"] = text_parts
        else:
            # Join separate text blocks with blank lines (matching
            # _flatten_system) so block boundaries survive instead of fusing the
            # user's text onto a trailing <system-reminder>. Fall back to None
            # only when there were no text blocks at all: an all-empty buffer
            # keeps content="" (a valid message), never None without tool_calls.
            joined = "\n\n".join(t for t in text_only_buffer if t)
            primary["content"] = joined if text_only_buffer else (None if tool_calls else "")
        if tool_calls:
            primary["tool_calls"] = tool_calls
        if reasoning_parts:
            primary["reasoning_content"] = "\n\n".join(reasoning_parts)
        out.append(primary)

    return out


def _image_block_to_url(source: Any) -> str | None:
    """The image's URL form, or ``None`` when ``source`` has none (or is malformed).

    ``source`` arrives from the client unvalidated: anything but a mapping is
    an image this surface cannot carry, not a reason to fail the request.
    """
    if not isinstance(source, dict):
        return None
    src_type = source.get("type")
    if src_type == "url":
        return source.get("url")
    if src_type == "base64":
        media_type = source.get("media_type", "application/octet-stream")
        data = source.get("data", "")
        return f"data:{media_type};base64,{data}"
    return None


#: The blocks a client sends a text it did not write in: a file, a search hit.
_DOCUMENT_BLOCKS = ("document", "search_result")


def has_unreadable_document(body: dict[str, Any]) -> bool:
    """Whether a message of ``body`` holds a document the translation has no text of.

    A PDF, or a URL or Files API source, which an OpenAI-compatible route
    cannot be sent. The surface refuses such a request before dispatch. One
    inside a ``tool_result`` does not count: it stays a ``[document]``
    placeholder, as an image there does for a text-only route, so a
    conversation in which a tool once returned a PDF goes on.
    """
    messages = body.get("messages")
    return any(
        isinstance(block, dict)
        and block.get("type") == "document"
        and _document_source_text(block.get("source")) is None
        for message in (messages if isinstance(messages, list) else ())
        if isinstance(message, dict) and isinstance(message.get("content"), list)
        for block in message["content"]
    )


def _document_source_text(source: Any) -> str | None:
    """The text of a ``text`` or ``content`` document source, or ``None`` for any other."""
    if isinstance(source, dict):
        if source.get("type") == "text" and isinstance(source.get("data"), str):
            return source["data"]
        if source.get("type") == "content" and isinstance(source.get("content"), str | list):
            return _flatten_tool_result_content(source["content"], carry_images=False)
    return None


def _document_text(block: dict[str, Any]) -> str:
    """A ``document`` or ``search_result`` block as text, under its title.

    The title is followed by a document's ``context`` or by where a search
    result came from. A document without readable text is ``[document]``.
    """
    if block.get("type") == "search_result":
        about = block.get("source")
        text = _flatten_tool_result_content(block.get("content"), carry_images=False)
    else:
        about = block.get("context")
        source_text = _document_source_text(block.get("source"))
        text = "[document]" if source_text is None else source_text
    heading = "\n".join(v for v in (block.get("title"), about) if isinstance(v, str) and v)
    return "\n\n".join(part for part in (heading, text) if part)


def _translate_tool_result(block: dict[str, Any], *, carry_images: bool) -> dict[str, Any]:
    """One tool_result block as a ``role: "tool"`` message.

    The images it returned are held under :data:`_TOOL_IMAGES`, as ``image_url``
    parts introduced by a text part naming the call, until
    :func:`_place_tool_images` moves them out. The tool message says they
    follow, so an image-only result is never read as "the tool returned
    nothing". Without ``carry_images`` each image stays an ``[image]``
    placeholder in the tool message.
    """
    content = block.get("content")
    tool_use_id = block.get("tool_use_id", "")
    result_text = _flatten_tool_result_content(content, carry_images=carry_images)
    images = _tool_result_images(content) if carry_images else []
    if images:
        note = _tool_image_note(len(images))
        result_text = f"{result_text}\n{note}" if result_text else note
    if block.get("is_error"):
        # OpenAI tool messages have no error flag; prepend a marker so
        # the model can distinguish a failed tool call from a successful
        # one instead of treating raw stderr as a valid result.
        result_text = f"[tool error]\n{result_text}" if result_text else "[tool error]"
    message: dict[str, Any] = {"role": "tool", "tool_call_id": tool_use_id, "content": result_text}
    if images:
        label = {"type": "text", "text": f"Image output of tool call {tool_use_id}:"}
        message[_TOOL_IMAGES] = [label, *images]
    return message


#: Where a translated tool message holds its images until they are placed.
_TOOL_IMAGES = "_tool_images"


def _place_tool_images(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Move each run of tool messages' images to the user message after the run.

    A tool message holds text only, and the tool messages answering one
    assistant turn must stay contiguous -- also when the client split the
    results over adjacent user messages, which the Anthropic surface allows.
    So the images go after the whole run: into the user message that follows
    it, ahead of its own content (the turn's text, e.g. a
    ``<system-reminder>``, came after the results), or else into a new user
    message, so the conversation keeps one user message per turn.
    """
    if not any(_TOOL_IMAGES in message for message in messages):
        return messages
    out: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    for message in messages:
        if message.get("role") == "tool":
            images = message.get(_TOOL_IMAGES)
            if images is not None:
                message = {k: v for k, v in message.items() if k != _TOOL_IMAGES}
                pending.extend(images)
            out.append(message)
            continue
        if pending:
            if message.get("role") == "user":
                message = {
                    **message,
                    "content": [*pending, *_content_parts(message.get("content"))],
                }
            else:
                out.append({"role": "user", "content": pending})
            pending = []
        out.append(message)
    if pending:
        out.append({"role": "user", "content": pending})
    return out


def _content_parts(content: Any) -> list[dict[str, Any]]:
    """A translated message's content as a list of chat content parts."""
    if isinstance(content, list):
        return content
    if isinstance(content, str) and content:
        return [{"type": "text", "text": content}]
    return []


def _tool_image_note(count: int) -> str:
    noun = "an image" if count == 1 else f"{count} images"
    return f"[The tool returned {noun}; attached in the next user message.]"


def _tool_result_images(content: Any) -> list[dict[str, Any]]:
    """The tool_result's image blocks that have a URL form, as ``image_url`` parts."""
    if not isinstance(content, list):
        return []
    parts: list[dict[str, Any]] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "image":
            url = _image_block_to_url(block.get("source"))
            if url is not None:
                parts.append({"type": "image_url", "image_url": {"url": url}})
    return parts


def _flatten_tool_result_content(content: Any, *, carry_images: bool = True) -> str:
    """Flatten Anthropic tool_result content's text to a string.

    Anthropic tool_result content can be a string or list of blocks; OpenAI tool
    messages take a string. Text blocks are joined with newlines. A
    ``tool_reference`` block, which a tool search returns for each tool it found,
    becomes a line naming that tool: dropped, a search that found only tools
    read as an empty result, and the model was left to guess which one to call.
    A ``document`` or ``search_result`` block becomes its text (``_document_text``).
    An image block is not text: ``_tool_result_images`` carries it to the next
    user message.
    An image that is not carried -- the destination reads no images, or the
    image has no URL form (an unknown ``source`` type) -- leaves an ``[image]``
    placeholder, so the result does not read as empty.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                text_val = block.get("text")
                if isinstance(text_val, str):
                    parts.append(text_val)
            elif btype == "tool_reference":
                name = block.get("tool_name")
                if isinstance(name, str) and name:
                    parts.append(f"Tool found: {name}")
            elif btype in _DOCUMENT_BLOCKS:
                parts.append(_document_text(block))
            elif btype == "image" and not (
                carry_images and _image_block_to_url(block.get("source")) is not None
            ):
                parts.append("[image]")
        return "\n".join(p for p in parts if p)
    return ""


def _translate_params(body: dict[str, Any]) -> dict[str, Any]:
    params: dict[str, Any] = {}
    # A null field is an unset one, as on the chat surface: passed on as None,
    # the adapter's clamps raise TypeError before any upstream call.
    if body.get("max_tokens") is not None:
        params["max_tokens"] = body["max_tokens"]
    if body.get("temperature") is not None:
        params["temperature"] = body["temperature"]
    if body.get("top_p") is not None:
        params["top_p"] = body["top_p"]
    if body.get("stop_sequences") is not None:
        params["stop"] = body["stop_sequences"]
    if body.get("stream"):
        params["stream"] = True
    if body.get("tools"):
        params["tools"] = [_translate_tool(t) for t in body["tools"]]
    if "tool_choice" in body:
        tc = _translate_tool_choice(body["tool_choice"])
        if tc is not None:
            params["tool_choice"] = tc
        # Anthropic spells "at most one tool call this turn" as a flag inside
        # tool_choice; the OpenAI dialect's switch is the top-level
        # parallel_tool_calls (issue #876 P3). Anthropic only ever sends the
        # flag to disable, so the key is written only for True — a provider's
        # OpenAI-dialect default of True must not be second-guessed, and an
        # explicit False would be indistinguishable from the disabled spelling.
        if (
            isinstance(body["tool_choice"], dict)
            and body["tool_choice"].get("disable_parallel_tool_use") is True
        ):
            params["parallel_tool_calls"] = False
    metadata = body.get("metadata") or {}
    user_id = metadata.get("user_id")
    if user_id:
        params["user"] = user_id
    if "reasoning_effort" in body:
        # Written by the Anthropic router from `output_config.effort`, already
        # checked against the resolved model's declared domain. Transport only:
        # the policy lives at the call site that knows which model was picked,
        # and the adapter still gates on `supported_params` on the way out.
        params["reasoning_effort"] = body["reasoning_effort"]
    elif body.get("thinking") == {"type": "disabled"}:
        # An explicit switch-off can be represented on compatible routes.
        params["thinking"] = {"type": "disabled"}
    if isinstance(body.get("response_format"), dict):
        # Written by the Anthropic router when translating `output_config.format`
        # for an OpenAI-compatible route that declares `supports_structured_output`.
        params["response_format"] = body["response_format"]
    return params


def _translate_tool_choice(tc: Any) -> Any:
    """Translate Anthropic tool_choice to OpenAI tool_choice format."""
    if not isinstance(tc, dict):
        return None
    t = tc.get("type")
    if t == "auto":
        return "auto"
    if t == "any":
        return "required"
    if t == "none":
        # A real instruction, not an absence of one: the caller attached the
        # tool definitions but this turn must not use them (issue #876 P3).
        return "none"
    if t == "tool" and tc.get("name"):
        return {"type": "function", "function": {"name": tc["name"]}}
    return None


def _translate_tool(tool: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": tool.get("name", ""),
            "description": tool.get("description", ""),
            "parameters": tool.get("input_schema", {"type": "object", "properties": {}}),
        },
    }


# ---------------------------------------------------------------------------
# Response translation: OpenAI -> Anthropic
# ---------------------------------------------------------------------------

_FINISH_REASON_MAP = {
    "stop": "end_turn",
    "length": "max_tokens",
    "tool_calls": "tool_use",
    "content_filter": "refusal",
}


def _stop_sequence_hit(matched: Any, stop_sequences: Any) -> str | None:
    """Return ``matched`` when it is one of the caller's own ``stop_sequences``.

    An engine also stops on strings the caller never sent, such as one from the
    route's ``extra_body``; to the caller that is an ordinary end of turn. So is
    a hit on an upstream that does not say what it matched.
    """
    if isinstance(matched, str) and isinstance(stop_sequences, list) and matched in stop_sequences:
        return matched
    return None


def _parse_tool_arguments(raw: Any) -> dict[str, Any]:
    """Parse an OpenAI tool_call ``arguments`` field into an Anthropic input dict.

    ``arguments`` is a JSON *string* per the OpenAI spec, but some vLLM/Ollama/GLM
    deployments return an already-decoded object. Accept both: pass a dict
    through unchanged (previously it was silently replaced with ``{}``), and
    json-decode a string, falling back to ``{}`` only on genuinely malformed
    input.
    """
    if isinstance(raw, dict):
        return raw
    try:
        parsed = loads_tool_json(raw or "{}")
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


#: ``usage_sink`` key under which a translated request hands the router the
#: upstream's own OpenAI-shaped counts. Anthropic usage has no reasoning field
#: and no total, so these never reach the client; the router logs and bills
#: from them instead of from the Anthropic shape.
OPENAI_USAGE_SINK_KEY = "openai_usage"

#: ``usage_sink`` key under which a translated stream declares the estimate it
#: seeded ``message_start.usage.input_tokens`` with, before the upstream was
#: asked. That number is the gateway's guess, not a count: the router must not
#: bill a stream cut off after message_start for it as if the upstream had
#: reported it. The native passthrough declares nothing, because its
#: message_start carries the provider's own count.
INPUT_SEED_SINK_KEY = "input_tokens_seed"

#: ``usage_sink`` key under which a translated request or router dispatch hands
#: ``/v1/messages`` the internal ``_routing`` metadata block (served provider,
#: endpoint_id, pricing snapshot, upstream_cost_usd, openrouter_provider,
#: routewise decision metadata, and failed_attempts).
ROUTING_SINK_KEY = "_routing"

#: ``usage_sink`` key recording when the winning fallback attempt opened on a
#: translated stream, so ``ttft_ms`` measures the winning attempt rather than
#: including earlier failed attempts' timeout latency.
ATTEMPT_START_SINK_KEY = "_attempt_started_at"


def merge_stream_routing_chunk(
    base: dict[str, Any] | None,
    incoming: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    """Merge one streamed ``_routing`` dict into *base*, returning ``(merged, opened_new_attempt)``."""
    opens_new_attempt = bool(
        incoming.get("fallback") and ("provider" in incoming or "endpoint_id" in incoming)
    )
    if opens_new_attempt or not isinstance(base, dict):
        return dict(incoming), opens_new_attempt
    merged = {**base, **incoming}
    incoming_ep = incoming.get("endpoint_id")
    base_ep = base.get("endpoint_id")
    if (
        incoming_ep is not None
        and base_ep is not None
        and incoming_ep != base_ep
        and "pricing" not in incoming
    ):
        merged.pop("pricing", None)
    existing_rw = base.get("routewise")
    incoming_rw = incoming.get("routewise")
    if isinstance(existing_rw, dict) and isinstance(incoming_rw, dict):
        merged["routewise"] = {**existing_rw, **incoming_rw}
    return merged, False


def openai_usage_record(usage: dict[str, Any]) -> dict[str, int | None]:
    """The upstream's OpenAI-shaped counts, kept for logging and billing.

    Every count is the one the upstream reported; nothing is derived from
    content. ``reasoning_tokens`` and ``total_tokens`` stay ``None`` when the
    upstream did not report them: a missing reasoning count is unknown, not 0,
    and a reported total is the evidence of whether ``completion_tokens``
    already includes reasoning (see ``billable_output_tokens``), so none is
    made up here. Cache counts are present only when reported.
    """
    record: dict[str, int | None] = {
        "prompt_tokens": usage_count(usage.get("prompt_tokens"), field="prompt_tokens"),
        "completion_tokens": usage_count(usage.get("completion_tokens"), field="completion_tokens"),
        "total_tokens": optional_token_count(usage.get("total_tokens")),
        "reasoning_tokens": optional_token_count(extract_reasoning_tokens(usage)),
    }
    cache_read, cache_write = extract_cache_tokens(usage)
    if cache_read is not None:
        record["cache_read_tokens"] = cache_read
    if cache_write is not None:
        record["cache_write_tokens"] = cache_write
    return record


def anthropic_output_tokens(record: dict[str, int | None]) -> int:
    """Anthropic ``output_tokens`` for an OpenAI usage record.

    Anthropic counts thinking inside ``output_tokens``. OpenAI-compatible
    upstreams differ: DeepSeek and OpenAI already include reasoning in
    ``completion_tokens``, Gemini does not. This is the number the chat surface
    bills at the completion price for the same usage, so the client and the
    billed output agree; the log row keeps the upstream's own
    ``completion_tokens`` and ``reasoning_tokens`` beside it.

    With no reported total there is no evidence either way, and like chat this
    bills completion plus reasoning, even for a count nested in
    ``completion_tokens_details`` that OpenAI semantics would already include.
    """
    return int(
        billable_output_tokens(
            prompt_tokens=record.get("prompt_tokens") or 0,
            completion_tokens=record.get("completion_tokens") or 0,
            reasoning_tokens=record.get("reasoning_tokens") or 0,
            total_tokens=record.get("total_tokens"),
        )
    )


def openai_response_to_anthropic(
    resp: dict[str, Any], *, model: str, stop_sequences: Any = None
) -> dict[str, Any]:
    """Translate an OpenAI ChatCompletion response to Anthropic Messages format.

    ``stop_sequences`` is the request's own field, which tells a stop-sequence
    hit from an ordinary end of turn (see :func:`_stop_sequence_hit`).
    """
    choice = (resp.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    content_blocks: list[dict[str, Any]] = []

    # Reasoning models expose chain-of-thought on ``reasoning_content`` (or
    # ``reasoning`` / ``thinking`` on upstreams that emit those aliases).
    # Surface it as a thinking block (before the answer) so it isn't silently
    # dropped -- otherwise a response truncated during thinking yields an empty
    # content array even though the provider produced (and billed) reasoning
    # output.
    reasoning = next(
        (
            val
            for key in ("reasoning_content", "reasoning", "thinking")
            if isinstance(val := message.get(key), str) and val
        ),
        None,
    )
    if reasoning:
        content_blocks.append({"type": "thinking", "thinking": reasoning, "signature": ""})

    text = message.get("content")
    if text:
        content_blocks.append({"type": "text", "text": text})

    for tc in message.get("tool_calls") or []:
        fn = tc.get("function") or {}
        content_blocks.append(
            {
                "type": "tool_use",
                "id": tc.get("id", ""),
                "name": fn.get("name", ""),
                "input": _parse_tool_arguments(fn.get("arguments")),
            }
        )

    finish = choice.get("finish_reason") or "stop"
    stop_reason = _FINISH_REASON_MAP.get(finish, "end_turn")
    # Some providers return tool_calls with finish_reason "stop" (the streaming
    # path defends against this too). If tool_use blocks are present but the
    # finish mapped to a plain end_turn, force "tool_use" so the client runs the
    # tools. A "length"/max_tokens finish is left intact -- a tool call
    # truncated at max_tokens must stay max_tokens, not look complete.
    if stop_reason == "end_turn" and any(b.get("type") == "tool_use" for b in content_blocks):
        stop_reason = "tool_use"
    stop_sequence = None
    if stop_reason == "end_turn":
        stop_sequence = _stop_sequence_hit(resp.get(MATCHED_STOP_KEY), stop_sequences)
        if stop_sequence is not None:
            stop_reason = "stop_sequence"

    raw_id = resp.get("id") or ""
    if raw_id.startswith("msg_"):
        msg_id = raw_id
    elif raw_id:
        msg_id = f"msg_{raw_id}"
    else:
        msg_id = f"msg_{uuid.uuid4().hex[:24]}"

    usage_in = resp.get("usage") or {}
    cache_read, cache_write = extract_cache_tokens(usage_in)
    prompt_tokens = int(usage_in.get("prompt_tokens", 0) or 0)
    # OpenAI prompt_tokens is cache-inclusive; Anthropic input_tokens is the
    # non-cached remainder. Subtract cache subset and clamp to >= 0 so the
    # translated shape stays disjoint when the upstream usage is inconsistent.
    input_tokens = max(0, prompt_tokens - (cache_read or 0) - (cache_write or 0))
    anthropic_usage: dict[str, int] = {
        "input_tokens": input_tokens,
        "output_tokens": anthropic_output_tokens(openai_usage_record(usage_in)),
    }
    if cache_read is not None:
        anthropic_usage["cache_read_input_tokens"] = cache_read
    if cache_write is not None:
        anthropic_usage["cache_creation_input_tokens"] = cache_write

    return {
        "id": msg_id,
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content_blocks,
        "stop_reason": stop_reason,
        "stop_sequence": stop_sequence,
        "usage": anthropic_usage,
    }


# ---------------------------------------------------------------------------
# Streaming translation: OpenAI SSE -> Anthropic SSE
# ---------------------------------------------------------------------------

# A valid SSE comment frame. The translator emits one while it is holding back
# real content (see the buffer rules below), so the router's frame-level idle
# watchdog can tell "upstream is talking, we are not allowed to forward this
# yet" from "upstream is silent". It carries no Anthropic event or content and
# is ignored by clients and by the router's accounting.
_ACTIVITY_FRAME = b": keepalive\n\n"

# Lexical states of a streamed tool-arguments value; see _ToolArguments.
_ARGS_EMPTY = 0  # only JSON whitespace so far
_ARGS_OBJECT = 1  # inside the top-level object
_ARGS_CLOSED = 2  # the top-level object's closing brace was seen
_ARGS_INVALID = 3  # can never become a complete JSON object

# JSON's own whitespace set. ``str.strip()`` removes other Unicode spaces too,
# which ``json.loads`` rejects.
_JSON_NON_WHITESPACE = re.compile(r"[^ \t\n\r]")
_JSON_STRUCTURAL = re.compile(r'["{}\[\]]')
# The rest of a string body: stops at its closing quote, at the end of the
# fragment, or at a backslash that is the fragment's last character (an escape
# split across fragments).
_JSON_STRING_BODY = re.compile(r'[^"\\]*(?:\\[\s\S][^"\\]*)*')


def _is_json_object(text: str) -> bool:
    """Whether ``text`` is exactly one JSON object, with optional whitespace.

    Anthropic tool input is an object. Requiring one also stops a scalar
    prefix (``1`` on the way to ``123``) from looking complete.
    """
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError, RecursionError):
        return False
    return isinstance(parsed, dict)


class _ToolArguments:
    """The argument bytes of one streamed tool call, and their completeness.

    Fragments are kept as a list and joined only when the whole value is
    needed: once to emit a pending call's backlog when its block opens, and at
    most once to validate it. Appending to one string instead copies
    everything received so far on every fragment.

    Completeness means the bytes are exactly one JSON object, as
    ``json.loads`` would decide. Re-parsing the growing prefix on every
    fragment is quadratic, so each fragment is scanned once instead, tracking
    strings (escapes may split across fragments) and bracket depth. Only when
    the top-level object's closing brace has been seen is the value parsed,
    once, and the result kept. That is exact rather than heuristic: in valid
    JSON the lexical close is where the object ends, so if the bytes up to it
    are not a valid object no extension is, and any later non-whitespace is
    trailing data that ``json.loads`` rejects. Whitespace may follow.
    """

    __slots__ = ("_chunks", "_depth", "_escaped", "_in_string", "_size", "_state", "_valid")

    def __init__(self) -> None:
        self._chunks: list[str] = []
        self._size = 0
        self._state = _ARGS_EMPTY
        self._depth = 0
        self._in_string = False
        self._escaped = False
        self._valid: bool | None = None

    def __bool__(self) -> bool:
        return self._size > 0

    def append(self, fragment: str) -> None:
        self._chunks.append(fragment)
        self._size += len(fragment)
        self._scan(fragment)

    def text(self) -> str:
        """Return every byte received so far, joined once and kept joined."""
        if len(self._chunks) > 1:
            self._chunks[:] = ["".join(self._chunks)]
        return self._chunks[0] if self._chunks else ""

    def complete(self) -> bool:
        """Whether the bytes so far form exactly one JSON object."""
        if self._state != _ARGS_CLOSED:
            return False
        if self._valid is None:
            self._valid = _is_json_object(self.text())
        return self._valid

    def _scan(self, fragment: str) -> None:
        pos, end = 0, len(fragment)
        while pos < end:
            if self._state == _ARGS_INVALID:
                return
            if self._state != _ARGS_OBJECT:
                # Outside the object only whitespace may appear, and the
                # object may begin only if nothing else came first.
                match = _JSON_NON_WHITESPACE.search(fragment, pos)
                if match is None:
                    return
                if self._state == _ARGS_EMPTY and match.group() == "{":
                    self._state, self._depth, pos = _ARGS_OBJECT, 1, match.end()
                    continue
                self._state = _ARGS_INVALID
                return
            if self._in_string:
                if self._escaped:
                    self._escaped = False
                    pos += 1
                    continue
                pos = _JSON_STRING_BODY.match(fragment, pos).end()
                if pos < end:
                    if fragment[pos] == '"':
                        self._in_string = False
                    else:
                        self._escaped = True
                    pos += 1
                continue
            match = _JSON_STRUCTURAL.search(fragment, pos)
            if match is None:
                return
            pos = match.end()
            char = match.group()
            if char == '"':
                self._in_string = True
            elif char in "{[":
                self._depth += 1
            else:
                self._depth -= 1
                if self._depth == 0:
                    self._state = _ARGS_CLOSED


class OpenAIToAnthropicStreamTranslator:
    """Stateful translator: feed OpenAI SSE chunks, emit Anthropic SSE bytes.

    OpenAI emits per-chunk JSON deltas. Anthropic emits a richer event sequence:
    message_start -> content_block_start -> content_block_delta...
    -> content_block_stop -> ... -> message_delta -> message_stop.

    Caller pattern:
        t = OpenAIToAnthropicStreamTranslator(model="m")
        async for chunk in upstream_openai_stream:
            for ant in t.feed(chunk):
                yield ant
        for ant in t.finalize():
            yield ant

    Buffer rules:

    * A tool_use block is closed when its accumulated ``arguments`` parse as a
      complete JSON object and the next queued event needs the wire. Until
      then, interleaved content cannot be forwarded without closing the tool
      and later reopening an orphan with no id/name.
    * Tool-start markers and text/reasoning fragments share one FIFO queue in
      arrival order. An event is emitted only after every earlier event; a
      pending call opens exactly once when it reaches the head. Text before a
      pending call therefore stays before it, and text after it stays after.
      While real input is withheld behind an incomplete open tool, the
      translator yields an SSE comment so the router sees upstream activity;
      it never invents a content delta.
    * A complete tool JSON is evidence that one arguments value is complete,
      not that the upstream stream ended. While that block is still open,
      whitespace-only continuations stay part of its valid JSON. After it has
      been closed, whitespace-only continuations are ignored; any
      non-whitespace continuation is a protocol violation, because a complete
      JSON object cannot be extended, and raises ``ValueError`` rather than
      inventing a second tool invocation with the same id.
    * ``finalize`` is the success path and drains the FIFO before emitting the
      terminal events. ``abort`` is only for an upstream error: it drains the
      same FIFO and closes open blocks without a false ``message_stop``. After
      ``abort`` the translator is terminal: ``feed`` and ``finalize`` are
      no-ops, so a late call cannot revive the stream or turn the failure into
      a successful ending.

    ``input_tokens_estimate`` seeds message_start.usage.input_tokens. OpenAI
    streams report prompt tokens only in the final chunk, so message_start would
    otherwise carry 0 -- but Anthropic clients read input usage from
    message_start, where a 0 breaks their context/cost accounting. The estimate
    is corrected to the exact value in the terminal message_delta once the
    upstream reports it.

    ``stop_sequences`` is the request's own field, as in
    :func:`openai_response_to_anthropic`.
    """

    def __init__(
        self, *, model: str, input_tokens_estimate: int = 0, stop_sequences: Any = None
    ) -> None:
        self.model = model
        self._stop_sequences = stop_sequences
        self._matched_stop: Any = None
        self._message_id = f"msg_{uuid.uuid4().hex[:24]}"
        self._started = False
        self._closed = False
        self._aborted = False
        self._current_thinking_index: int | None = None
        self._current_text_index: int | None = None
        # One FIFO of deferred wire events in arrival order: tool-start markers
        # and typed text/reasoning fragments share this queue so a later event
        # cannot overtake an earlier pending call or the content around it.
        # Argument bytes themselves stay on the per-index call state below and
        # are emitted only when that call's marker reaches the head and the
        # block is put on the wire.
        self._pending_events: deque[tuple[str, Any]] = deque()
        # Every OpenAI tool call seen in this stream, keyed by its upstream
        # index. A call may be pending (its marker is queued), open, or closed.
        # Keeping the state after close is what lets a late argument fragment
        # find its original id/name instead of reopening an empty orphan block.
        self._tool_calls: dict[int, dict[str, Any]] = {}
        # The one OpenAI index whose tool_use block is currently open on the
        # wire, if any. Anthropic SSE allows exactly one open block at a time.
        self._open_tool: int | None = None
        self._next_index = 0
        self._finish_reason: str | None = None
        self._usage: dict[str, int] = {
            "input_tokens": max(0, int(input_tokens_estimate)),
            "output_tokens": 0,
        }
        # Every usage field the upstream has reported in this stream, merged in
        # arrival order. None until a chunk carries usage, so an estimate is
        # never mistaken for a reported count.
        self._upstream_usage: dict[str, Any] | None = None
        self._upstream_routing: dict[str, Any] | None = None
        self._attempt_started_at: float | None = None

    @property
    def routing(self) -> dict[str, Any] | None:
        """Return a copy of the merged upstream ``_routing`` metadata, if any."""
        return dict(self._upstream_routing) if self._upstream_routing is not None else None

    @property
    def attempt_started_at(self) -> float | None:
        """Wall-clock timestamp when a fallback attempt opened, or None."""
        return self._attempt_started_at

    @property
    def usage(self) -> dict[str, int]:
        """Return a copy of current usage counters."""
        return dict(self._usage)

    @property
    def openai_usage(self) -> dict[str, int | None] | None:
        """The upstream's reported OpenAI-shaped counts, or None if it reported none.

        Internal accounting only (see :func:`openai_usage_record`); the
        Anthropic events this translator emits never carry it.
        """
        if self._upstream_usage is None:
            return None
        return openai_usage_record(self._upstream_usage)

    def feed(self, chunk: StreamChunk) -> Iterator[bytes]:
        """Consume one OpenAI stream chunk and yield zero or more Anthropic SSE frames.

        A finalized or aborted translator is terminal: further input is dropped
        rather than emitted after the terminal/error boundary.
        """
        if self._closed or self._aborted:
            return
        if isinstance(chunk, dict):
            yield from self._handle_chunk(chunk)

    def finalize(self) -> Iterator[bytes]:
        """Flush any buffered state and emit the terminal message_delta / message_stop events."""
        if self._closed or self._aborted:
            return
        if not self._started:
            yield from self._emit_message_start()
        # OpenAI has no per-tool end marker, so the end of the upstream stream
        # is the one boundary at which the currently open tool block and every
        # queued event must be drained in FIFO order. An incomplete pending
        # call is closed with exactly the argument bytes already received.
        yield from self._drain_pending_events(finalizing=True)
        yield from self._close_open_tool()
        yield from self._close_visible_blocks()
        # Emit message_delta with stop_reason + final usage. input_tokens are
        # unknown when message_start is emitted (upstream reports usage only in
        # its final chunk), so message_start carries 0; the client picks up the
        # real input/cache counts from this terminal message_delta.usage.
        stop_reason = _FINISH_REASON_MAP.get(self._finish_reason or "stop", "end_turn")
        stop_sequence = None
        if stop_reason == "end_turn":
            stop_sequence = _stop_sequence_hit(self._matched_stop, self._stop_sequences)
            if stop_sequence is not None:
                stop_reason = "stop_sequence"
        delta_usage: dict[str, int] = {
            "input_tokens": self._usage.get("input_tokens", 0),
            "output_tokens": self._usage["output_tokens"],
        }
        if "cache_read_input_tokens" in self._usage:
            delta_usage["cache_read_input_tokens"] = self._usage["cache_read_input_tokens"]
        if "cache_creation_input_tokens" in self._usage:
            delta_usage["cache_creation_input_tokens"] = self._usage["cache_creation_input_tokens"]
        yield self._sse(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason, "stop_sequence": stop_sequence},
                "usage": delta_usage,
            },
        )
        yield self._sse("message_stop", {"type": "message_stop"})
        self._closed = True

    def abort(self) -> Iterator[bytes]:
        """Flush content already received when the upstream fails mid-stream.

        This is deliberately *not* ``finalize``: an upstream error is not a
        successful end of message, so no ``message_delta`` and no
        ``message_stop`` are emitted. The caller re-raises, and the router
        turns that into an error event. Text/reasoning fragments that were
        waiting behind an open tool block are already complete content, so
        they are emitted instead of being discarded with the exception.

        Cancellation does not call this path: the client is gone, and the
        upstream did not fail.
        """
        if self._closed or self._aborted:
            return
        self._aborted = True
        if not self._started:
            return
        # Preserve every received call/content event in FIFO order. At an
        # error boundary an incomplete pending call is closed with the bytes
        # already received (no invented arguments), and there is deliberately
        # no successful terminal event.
        yield from self._drain_pending_events(finalizing=True)
        yield from self._close_open_tool()
        yield from self._close_visible_blocks()

    # -- internals --

    def _handle_chunk(self, obj: dict[str, Any]) -> Iterator[bytes]:
        raw_routing = obj.get("_routing")
        if isinstance(raw_routing, dict) and raw_routing:
            self._upstream_routing, opened_new_attempt = merge_stream_routing_chunk(
                self._upstream_routing, raw_routing
            )
            if opened_new_attempt:
                self._attempt_started_at = time.time()

        usage = obj.get("usage")
        if isinstance(usage, dict) and usage:
            self._upstream_usage = {**(self._upstream_usage or {}), **usage}
            cache_read, cache_write = extract_cache_tokens(usage)
            prompt_tokens = usage_count(usage.get("prompt_tokens"), field="prompt_tokens")
            # OpenAI prompt_tokens is cache-inclusive; Anthropic input_tokens
            # is the non-cached remainder. Clamp to >= 0 if upstream usage is
            # inconsistent.
            input_tokens = max(0, prompt_tokens - (cache_read or 0) - (cache_write or 0))
            if "prompt_tokens" in usage:
                self._usage["input_tokens"] = input_tokens
            if self._upstream_usage.get("completion_tokens") is not None:
                # Includes reasoning the upstream counted outside completion
                # (Gemini), as Anthropic output_tokens does, whichever chunk
                # carried each count.
                self._usage["output_tokens"] = anthropic_output_tokens(
                    openai_usage_record(self._upstream_usage)
                )
            if cache_read is not None:
                self._usage["cache_read_input_tokens"] = cache_read
            if cache_write is not None:
                self._usage["cache_creation_input_tokens"] = cache_write

        if MATCHED_STOP_KEY in obj:
            self._matched_stop = obj[MATCHED_STOP_KEY]

        choices = obj.get("choices") or []
        if not choices:
            return
        choice = choices[0]
        delta = choice.get("delta") or {}

        if not self._started:
            yield from self._emit_message_start()

        # Reasoning/thinking deltas (DeepSeek-R1, Zhipu, ...) arrive on their own
        # field. Emit them as thinking-block frames: this both preserves the
        # chain-of-thought for the client and keeps the stream producing bytes
        # during a long reasoning phase, so the router's idle watchdog doesn't
        # abort a healthy upstream that hasn't emitted visible text yet.
        reasoning = (
            delta.get("reasoning_content") or delta.get("reasoning") or delta.get("thinking")
        )
        if isinstance(reasoning, str) and reasoning:
            yield from self._handle_content("thinking", reasoning)

        text = delta.get("content")
        if text:
            yield from self._handle_content("text", text)

        for tc in delta.get("tool_calls") or []:
            yield from self._emit_tool_call_delta(tc)

        fr = choice.get("finish_reason")
        if fr:
            self._finish_reason = fr

    def _emit_message_start(self) -> Iterator[bytes]:
        self._started = True
        yield self._sse(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": self._message_id,
                    "type": "message",
                    "role": "assistant",
                    "model": self.model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": dict(self._usage),
                },
            },
        )

    def _handle_content(self, kind: str, text: str) -> Iterator[bytes]:
        """Queue one text/reasoning fragment and drain in arrival order."""
        self._pending_events.append((kind, text))
        yield from self._drain_pending_events()
        if self._pending_events:
            # The fragment is still behind an incomplete open tool (or an
            # earlier pending event). Real upstream input was received but
            # cannot be forwarded yet; a comment keeps the router's idle
            # watchdog from mistaking that for silence.
            yield _ACTIVITY_FRAME

    def _emit_thinking(self, text: str) -> Iterator[bytes]:
        if self._current_thinking_index is None:
            # Anthropic SSE allows one open block at a time. Reasoning usually
            # precedes visible output, but with interleaved thinking it can
            # follow text or a tool call, so close any open visible block
            # first. Callers close a tool_use block before this point.
            yield from self._close_text()
            self._current_thinking_index = self._next_index
            self._next_index += 1
            yield self._sse(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": self._current_thinking_index,
                    "content_block": {"type": "thinking", "thinking": "", "signature": ""},
                },
            )
        yield self._sse(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": self._current_thinking_index,
                "delta": {"type": "thinking_delta", "thinking": text},
            },
        )

    def _close_thinking(self) -> Iterator[bytes]:
        if self._current_thinking_index is not None:
            yield self._sse(
                "content_block_stop",
                {"type": "content_block_stop", "index": self._current_thinking_index},
            )
            self._current_thinking_index = None

    def _emit_text(self, text: str) -> Iterator[bytes]:
        if self._current_text_index is None:
            # A thinking block precedes visible text; close it first. Anthropic
            # SSE requires exactly one open content block at a time.
            yield from self._close_thinking()
            self._current_text_index = self._next_index
            self._next_index += 1
            yield self._sse(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": self._current_text_index,
                    "content_block": {"type": "text", "text": ""},
                },
            )
        yield self._sse(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": self._current_text_index,
                "delta": {"type": "text_delta", "text": text},
            },
        )

    def _close_text(self) -> Iterator[bytes]:
        if self._current_text_index is not None:
            yield self._sse(
                "content_block_stop",
                {"type": "content_block_stop", "index": self._current_text_index},
            )
            self._current_text_index = None

    def _close_visible_blocks(self) -> Iterator[bytes]:
        """Close the open thinking/text block; a tool block is handled separately."""
        yield from self._close_thinking()
        yield from self._close_text()

    def _drain_pending_events(self, *, finalizing: bool = False) -> Iterator[bytes]:
        """Emit queued tool starts and typed fragments strictly in FIFO order.

        The head of the queue is emitted only when the wire is free: any
        currently open tool must first have complete arguments, and it is
        closed to make room. A queued tool opens exactly once and is then
        closed once its arguments are complete and another queued event needs
        the wire (or immediately at an end/error boundary). If its arguments are incomplete,
        later events stay queued and the caller signals activity instead of
        overtaking them.
        """
        while self._pending_events:
            kind, payload = self._pending_events[0]

            if kind == "tool":
                idx = payload
                call = self._tool_calls[idx]
                if call["opened"] or call["closed"]:
                    self._pending_events.popleft()
                    continue
                if self._open_tool is not None:
                    open_call = self._tool_calls[self._open_tool]
                    if not finalizing and not self._call_arguments_complete(open_call):
                        return
                    yield from self._close_open_tool()
                    continue
                self._pending_events.popleft()
                if finalizing and not (call["id"] or call["name"] or call["arguments"]):
                    # At an end/error boundary an index that never carried any
                    # call data is not a call; opening it would put an empty
                    # orphan on the wire.
                    continue
                yield from self._open_tool_block(idx)
                if finalizing or (self._pending_events and self._call_arguments_complete(call)):
                    yield from self._close_open_tool()
                    continue
                return

            # Text/reasoning fragment.
            if self._open_tool is not None:
                open_call = self._tool_calls[self._open_tool]
                if not finalizing and not self._call_arguments_complete(open_call):
                    return
                yield from self._close_open_tool()
                continue
            self._pending_events.popleft()
            if kind == "thinking":
                yield from self._emit_thinking(payload)
            else:
                yield from self._emit_text(payload)

    def _call_arguments_complete(self, call: dict[str, Any]) -> bool:
        """Whether an in-flight call's arguments form a complete JSON object.

        This is a *local* completeness check, not proof that the upstream has
        finished the call: OpenAI has no per-tool end marker. It is used only
        to decide whether content that follows can be streamed without closing
        a block that a later argument fragment would have to reopen. Empty or
        whitespace-only arguments are not complete -- the call may still
        receive its arguments -- and trailing non-whitespace is not either.
        The drain asks on every queued event, so the answer is tracked
        incrementally rather than by re-parsing the prefix (see
        :class:`_ToolArguments`).
        """
        return call["arguments"].complete()

    def _tool_call_state(self, idx: int, tc: dict[str, Any], fn: dict[str, Any]) -> dict[str, Any]:
        """Return this index's state, recording id/name without overwriting them.

        Reusing the first non-empty id/name is what keeps a later argument-only
        fragment (or a repeated tool delta) attached to the block that already
        started, rather than minting an empty orphan.
        """
        call = self._tool_calls.get(idx)
        if call is None:
            call = {
                "anthropic_index": None,
                "id": "",
                "name": "",
                "arguments": _ToolArguments(),
                "opened": False,
                "closed": False,
            }
            self._tool_calls[idx] = call
            # The marker shares the FIFO with typed content, so calls and the
            # text/reasoning around them keep their arrival order.
            self._pending_events.append(("tool", idx))
        call_id = tc.get("id")
        if isinstance(call_id, str) and call_id and not call["id"]:
            call["id"] = call_id
        name = fn.get("name")
        if isinstance(name, str) and name and not call["name"]:
            call["name"] = name
        return call

    @staticmethod
    def _normalize_partial_arguments(tc: dict[str, Any]) -> str | None:
        """Return the argument fragment as the JSON string Anthropic expects."""
        fn = tc.get("function") or {}
        partial = fn.get("arguments")
        # partial_json must be a JSON *string* fragment. Most providers stream
        # string fragments; some send the whole arguments object as a dict in
        # one delta -- serialize that to a string so the client's SSE parser
        # doesn't receive a partial_json that is an object.
        if isinstance(partial, dict):
            return json.dumps(partial)
        if partial is None or isinstance(partial, str):
            return partial
        return None

    def _open_tool_block(self, idx: int) -> Iterator[bytes]:
        """Start the one open tool_use block and emit its accumulated arguments."""
        call = self._tool_calls[idx]
        if self._open_tool is not None:
            # Callers only open after closing the previous tool. Guarding here
            # keeps a future state-machine mistake from putting two blocks on
            # the wire at once.
            yield from self._close_open_tool()
        yield from self._close_visible_blocks()
        anthropic_index = self._next_index
        self._next_index += 1
        call["anthropic_index"] = anthropic_index
        call["opened"] = True
        self._open_tool = idx
        yield self._sse(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": anthropic_index,
                "content_block": {
                    "type": "tool_use",
                    "id": call["id"],
                    "name": call["name"],
                    "input": {},
                },
            },
        )
        backlog = call["arguments"].text()
        if backlog:
            yield self._sse(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": anthropic_index,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": backlog,
                    },
                },
            )

    def _close_open_tool(self) -> Iterator[bytes]:
        if self._open_tool is None:
            return
        call = self._tool_calls[self._open_tool]
        yield self._sse(
            "content_block_stop",
            {"type": "content_block_stop", "index": call["anthropic_index"]},
        )
        call["closed"] = True
        self._open_tool = None

    def _emit_tool_call_delta(self, tc: dict[str, Any]) -> Iterator[bytes]:
        # A missing index means a single call, as before. Anything else must be
        # an integer: it is the only key tying a later argument fragment to its
        # call, so an explicit null or a string cannot be mapped to one without
        # guessing. Fail like any other upstream protocol error, before any state
        # or block exists for it. bool is an int subclass, not an index.
        idx = tc.get("index", 0)
        if not isinstance(idx, int) or isinstance(idx, bool):
            raise ValueError(
                f"tool call index must be an integer, got {type(idx).__name__}; "
                "argument fragments cannot be attributed to a call"
            )
        fn = tc.get("function") or {}
        call = self._tool_call_state(idx, tc, fn)
        partial = self._normalize_partial_arguments(tc)

        if call["closed"]:
            # The block already stopped. Whitespace is harmless and may still
            # arrive from providers that pad the end of the JSON value; any
            # non-whitespace suffix would extend an already-complete JSON
            # object, which is not a valid continuation. Reject it instead of
            # inventing a second tool_use block with the same id.
            if partial and partial.strip():
                raise ValueError(
                    f"tool call index {idx!r} received non-whitespace arguments after "
                    "its tool_use block was closed; a complete JSON value cannot be "
                    "extended"
                )
            return

        if partial:
            call["arguments"].append(partial)

        if call["opened"]:
            if partial:
                yield self._sse(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": call["anthropic_index"],
                        "delta": {"type": "input_json_delta", "partial_json": partial},
                    },
                )
            # The final argument fragment may have completed this call; release
            # any content/start marker already waiting behind it now rather
            # than waiting for another event or EOF.
            yield from self._drain_pending_events()
            return

        # The call's start marker is already in the FIFO (queued when state was
        # created). Drain may put it on the wire now, or may still be blocked
        # behind an earlier incomplete call. In the latter case its argument
        # bytes are retained here and only a real received fragment signals
        # activity; nothing is invented.
        yield from self._drain_pending_events()
        if not call["opened"] and partial:
            yield _ACTIVITY_FRAME

    def _sse(self, event: str, payload: dict[str, Any]) -> bytes:
        has_content = False
        if event == "content_block_delta":
            delta = payload.get("delta")
            if isinstance(delta, dict):
                has_content = any(
                    isinstance(delta.get(k), str) and bool(delta[k])
                    for k in ("text", "thinking", "partial_json")
                )
        elif event == "content_block_start":
            cb = payload.get("content_block")
            if isinstance(cb, dict):
                has_content = cb.get("type") == "tool_use" or any(
                    isinstance(cb.get(k), str) and bool(cb[k]) for k in ("text", "thinking")
                )
        raw = f"event: {event}\ndata: {json.dumps(payload)}\n\n".encode()
        return ContentSSEBytes(raw) if has_content else FramingSSEBytes(raw)


# ---------------------------------------------------------------------------
# Anthropic-native SSE usage extraction (moved from anthropic_proxy.py)
# ---------------------------------------------------------------------------


_ANTHROPIC_PROMPT_COUNTS = (
    "input_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)


def extract_anthropic_usage_from_event(obj: dict[str, Any], usage: dict[str, int]) -> None:
    """Fold usage counters from one parsed Anthropic SSE event object into *usage*.

    ``message_delta`` may carry the prompt's counts too: an Anthropic-compatible
    server that did not know them at ``message_start`` reports them there.
    """
    event_type = obj.get("type", "")
    if event_type == "message_start":
        message = obj.get("message")
        reported = message.get("usage") if isinstance(message, dict) else None
        # Its output count is a placeholder; the real one ends the stream.
        fields = _ANTHROPIC_PROMPT_COUNTS
    elif event_type == "message_delta":
        reported = obj.get("usage")
        fields = ("output_tokens", *_ANTHROPIC_PROMPT_COUNTS)
    else:
        return
    if not isinstance(reported, dict):
        return
    for field in fields:
        count = optional_token_count(reported.get(field))
        # Counts are cumulative, so a later 0 never replaces an earlier count.
        if count or (count == 0 and field not in usage):
            usage[field] = count


# ---------------------------------------------------------------------------
# One Messages call over a chat backend, whole or streamed
# ---------------------------------------------------------------------------


def messages_from_chat(
    oai_resp: Any, body: dict[str, Any], usage_sink: dict[str, Any] | None
) -> dict[str, Any]:
    """Return the Anthropic response to *body* for the chat response *oai_resp*.

    ``usage_sink``, when given, receives what the Anthropic response has no
    field for and the router logs and bills: the upstream's OpenAI-shaped counts
    under ``OPENAI_USAGE_SINK_KEY`` and its ``_routing`` under ``ROUTING_SINK_KEY``.
    """
    resp = openai_response_to_anthropic(
        oai_resp, model=body.get("model", ""), stop_sequences=body.get("stop_sequences")
    )
    if usage_sink is not None and isinstance(oai_resp, dict):
        upstream_usage = oai_resp.get("usage")
        if isinstance(upstream_usage, dict) and upstream_usage:
            usage_sink[OPENAI_USAGE_SINK_KEY] = openai_usage_record(upstream_usage)
        upstream_routing = oai_resp.get("_routing")
        if isinstance(upstream_routing, dict) and upstream_routing:
            usage_sink[ROUTING_SINK_KEY] = dict(upstream_routing)
    return resp


async def stream_messages_from_chat(
    upstream: AsyncGenerator[StreamChunk, None],
    body: dict[str, Any],
    oai_messages: list[dict[str, Any]],
    oai_params: dict[str, Any],
    usage_sink: dict[str, Any] | None,
) -> AsyncGenerator[bytes, None]:
    """Yield the Anthropic SSE frames answering *body* from the chat stream *upstream*.

    ``usage_sink`` receives the Anthropic counts and, when the upstream reported
    them, what :func:`messages_from_chat` hands over. Before the first event it
    also receives, under ``INPUT_SEED_SINK_KEY``, the estimate message_start is
    seeded with. *upstream* is owned here: it is closed on every exit.
    """
    sink = usage_sink if usage_sink is not None else {}
    # Seed message_start.usage.input_tokens with an estimate: OpenAI streams
    # report prompt tokens only in the final chunk, but Anthropic clients
    # read input usage from message_start. The exact count replaces this in
    # the terminal message_delta once the upstream reports it. Counted as
    # count_tokens counts the request, but without earlier turns' reasoning
    # and tool calls: the messages plus the serialized tool definitions,
    # which are input too, and often most of a coding agent's prompt.
    # Bounded, because this runs on the event loop for every
    # streamed turn, and a full encode of a coding agent's context took tens
    # of milliseconds there: exact up to INLINE_ESTIMATE_MAX_CHARS of text,
    # sampled beyond.
    tools = oai_params.get("tools")
    try:
        input_estimate = estimate_prompt_tokens_bounded(
            oai_messages, extra_texts=(json.dumps(tools, ensure_ascii=False),) if tools else ()
        )
    except Exception:
        input_estimate = 0
    # A guess, not a count: declared so that a stream cut off after
    # message_start is billed from the router's own estimate of the
    # request rather than from this number.
    sink[INPUT_SEED_SINK_KEY] = input_estimate
    translator = OpenAIToAnthropicStreamTranslator(
        model=body.get("model", ""),
        input_tokens_estimate=input_estimate,
        stop_sequences=body.get("stop_sequences"),
    )
    accept_batch = bool(req_ctx.get().get(req_ctx.MESSAGES_STREAM_CODEC_CONFIG))
    msg_codec_cfg = {
        "model": body.get("model", ""),
        "input_tokens_estimate": input_estimate,
        "stop_sequences": body.get("stop_sequences"),
        "usage_sink": sink,
    }
    saw_batch_codec = False
    raw_codec: Any = None
    raw_openai_usage: dict[str, Any] | None = None
    raw_terminal_done = False

    def _sync_raw_codec_sink() -> None:
        if raw_codec is None:
            return
        final_msg = raw_codec.final_message()
        ant_usage = final_msg.get("usage")
        if isinstance(ant_usage, dict):
            sink.update(ant_usage)
        if raw_openai_usage is not None:
            sink[OPENAI_USAGE_SINK_KEY] = openai_usage_record(raw_openai_usage)
        final_routing = final_msg.get("_routing")
        if isinstance(final_routing, dict) and final_routing:
            cur_r = sink.get(ROUTING_SINK_KEY)
            merged_r, _ = merge_stream_routing_chunk(
                cur_r if isinstance(cur_r, dict) else None, final_routing
            )
            sink[ROUTING_SINK_KEY] = merged_r

    # ``async for`` alone does not close the owned upstream generator when
    # this generator is closed early (client disconnect / consumer aclose).
    # ``aclosing`` makes the inner ``finally`` run on every exit -- normal
    # end, upstream error, cancellation and GeneratorExit -- instead of
    # leaving the provider stream to the event loop's finalizer.
    # Never span a ``yield`` inside ``with req_ctx.push(...)``: hedged streams
    # pull Phase 1 in child tasks and Phase 3 in the caller's task, so
    # resetting a ContextVar token across tasks raises ``ValueError``. Push
    # strictly around each upstream ``__anext__()`` step instead.
    async with aclosing(upstream) as chunks:
        try:
            chunks_iter = chunks.__aiter__()
            while True:
                with req_ctx.push(**{req_ctx.MESSAGES_STREAM_CODEC_CONFIG: msg_codec_cfg}):
                    try:
                        chunk = await chunks_iter.__anext__()
                    except StopAsyncIteration:
                        break
                if isinstance(chunk, CodecBatch):
                    saw_batch_codec = True
                    if chunk.step.routing_meta:
                        cur_r = sink.get(ROUTING_SINK_KEY)
                        merged_r, opened_new = merge_stream_routing_chunk(
                            cur_r if isinstance(cur_r, dict) else None,
                            chunk.step.routing_meta,
                        )
                        sink[ROUTING_SINK_KEY] = merged_r
                        if opened_new:
                            sink[ATTEMPT_START_SINK_KEY] = time.time()
                    if accept_batch:
                        yield chunk  # type: ignore[misc]
                    elif chunk.wire_bytes:
                        yield chunk.wire_bytes
                    continue
                if isinstance(chunk, (bytes, bytearray)):
                    if raw_codec is None:
                        from serving.protocols.stream_codec import (
                            create_openai_to_anthropic_stream_codec,
                        )

                        raw_codec = create_openai_to_anthropic_stream_codec(
                            model=body.get("model", ""),
                            input_tokens_estimate=input_estimate,
                            stop_sequences=body.get("stop_sequences"),
                        )
                    step = raw_codec.feed_chunk(bytes(chunk))
                    if step.routing_meta:
                        cur_r = sink.get(ROUTING_SINK_KEY)
                        merged_r, opened_new = merge_stream_routing_chunk(
                            cur_r if isinstance(cur_r, dict) else None,
                            step.routing_meta,
                        )
                        sink[ROUTING_SINK_KEY] = merged_r
                        if opened_new:
                            sink[ATTEMPT_START_SINK_KEY] = time.time()
                    if step.usage_snapshot:
                        raw_openai_usage = dict(step.usage_snapshot)
                        sink[OPENAI_USAGE_SINK_KEY] = openai_usage_record(raw_openai_usage)
                    if step.terminal == "done":
                        raw_terminal_done = True
                        _sync_raw_codec_sink()
                    if step.terminal == "error":
                        from serving.adapters.openai_compat import UpstreamStreamError
                        from serving.adapters.upstream_limiter import refusal_text

                        err_status, err_msg = (
                            step.pre_commit_error
                            or getattr(raw_codec, "last_error", None)
                            or (502, "Upstream reported an error mid-stream")
                        )
                        if step.downstream_bytes:
                            yield step.downstream_bytes
                        raise UpstreamStreamError(
                            err_msg or "Upstream reported an error mid-stream",
                            int(err_status) if err_status else 502,
                            refusal_text(getattr(raw_codec, "last_error_raw", None)),
                        )
                    if step.downstream_bytes:
                        yield step.downstream_bytes
                    if raw_terminal_done:
                        break
                    continue
                if isinstance(chunk, dict) and "_routing" in chunk and not chunk.get("choices"):
                    raw_r = chunk.get("_routing")
                    if isinstance(raw_r, dict) and raw_r:
                        cur_r = sink.get(ROUTING_SINK_KEY)
                        merged_r, opened_new = merge_stream_routing_chunk(
                            cur_r if isinstance(cur_r, dict) else None,
                            raw_r,
                        )
                        sink[ROUTING_SINK_KEY] = merged_r
                        if opened_new:
                            sink[ATTEMPT_START_SINK_KEY] = time.time()
                    if saw_batch_codec or raw_codec is not None:
                        continue
                frames = list(translator.feed(chunk))
                if translator.routing is not None:
                    sink[ROUTING_SINK_KEY] = translator.routing
                if translator.attempt_started_at is not None:
                    sink[ATTEMPT_START_SINK_KEY] = translator.attempt_started_at
                for frame in frames:
                    yield frame
            if raw_codec is not None and not raw_terminal_done:
                eof_step = raw_codec.flush_eof()
                if eof_step.routing_meta:
                    cur_r = sink.get(ROUTING_SINK_KEY)
                    merged_r, opened_new = merge_stream_routing_chunk(
                        cur_r if isinstance(cur_r, dict) else None,
                        eof_step.routing_meta,
                    )
                    sink[ROUTING_SINK_KEY] = merged_r
                    if opened_new:
                        sink[ATTEMPT_START_SINK_KEY] = time.time()
                if eof_step.usage_snapshot:
                    raw_openai_usage = dict(eof_step.usage_snapshot)
                    sink[OPENAI_USAGE_SINK_KEY] = openai_usage_record(raw_openai_usage)
                if eof_step.terminal == "done":
                    raw_terminal_done = True
                    _sync_raw_codec_sink()
                if eof_step.terminal == "error":
                    from serving.adapters.openai_compat import UpstreamStreamError
                    from serving.adapters.upstream_limiter import refusal_text

                    err_status, err_msg = (
                        eof_step.pre_commit_error
                        or getattr(raw_codec, "last_error", None)
                        or (502, "Upstream reported an error mid-stream")
                    )
                    if eof_step.downstream_bytes:
                        yield eof_step.downstream_bytes
                    raise UpstreamStreamError(
                        err_msg or "Upstream reported an error mid-stream",
                        int(err_status) if err_status else 502,
                        refusal_text(getattr(raw_codec, "last_error_raw", None)),
                    )
                if eof_step.downstream_bytes:
                    yield eof_step.downstream_bytes
                if eof_step.terminal == "incomplete":
                    from serving.adapters.openai_compat import _INCOMPLETE_STREAM_ERROR

                    raise aiohttp.ClientError(_INCOMPLETE_STREAM_ERROR)
        except BaseException as exc:
            # A router's error names the route it failed on.
            routing = (
                sink.get(ROUTING_SINK_KEY)
                if (saw_batch_codec or raw_codec is not None)
                else translator.routing
            )
            exc_routing = getattr(exc, "_routing", None)
            if isinstance(exc_routing, dict) and exc_routing:
                routing, _ = merge_stream_routing_chunk(
                    routing if isinstance(routing, dict) else None, exc_routing
                )
            if routing is not None:
                sink[ROUTING_SINK_KEY] = routing
            # The upstream failed mid-stream. Emit content the translator
            # had already received (deferred behind a tool block) before
            # unwinding, but never run finalize(): a failed stream must not
            # end with a fabricated message_delta/message_stop. Not on a
            # cancellation or a closed generator, which must not yield: the
            # client is gone and the upstream did not fail.
            if isinstance(exc, Exception):
                if raw_codec is not None:
                    aborted = raw_codec.abort()
                    if aborted:
                        yield aborted
                elif not saw_batch_codec:
                    for frame in translator.abort():
                        yield frame
            raise
    if saw_batch_codec or raw_codec is not None:
        return
    # Hand the accumulated usage to the router's DB-logging step. The
    # upstream has finished and finalize() changes no count, so this is
    # done before the terminal events are yielded: a client that leaves
    # while they are in flight still gets its exact usage logged. The cache
    # counts are there only when reported: an absent one written as zero
    # would turn an unknown into a measured miss in /v1/messages logging.
    sink.update(translator.usage)
    openai_usage = translator.openai_usage
    if openai_usage is not None:
        sink[OPENAI_USAGE_SINK_KEY] = openai_usage
    for frame in translator.finalize():
        yield frame
