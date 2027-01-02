"""Pure Anthropic Messages body validation and bounded token estimation.

Contains zero network I/O, zero storage imports, and zero routing or lease state.
"""

from __future__ import annotations

import contextlib
import json
from typing import Any

from serving.utils.tokens import (
    estimate_prompt_tokens_bounded,
    estimate_text_tokens,
    tool_and_reasoning_texts,
)

# Above this many characters, estimate with a cheap char heuristic instead of
# tiktoken. Usage recovery runs in the streaming teardown path; coding agents
# send very large contexts, and a full tiktoken encode of hundreds of KB would
# block the event loop. ~400K chars is well past any real prompt's token cap.
_ESTIMATE_CHAR_CAP = 400_000

#: Most text one count_tokens request tokenizes: about two million characters,
#: well past any model's context window and some 150 ms of the tokenizer pool.
#: A request within it is counted exactly as before; a larger one is sampled
#: (:func:`serving.utils.tokens.estimate_texts_tokens_bounded`).
COUNT_TOKENS_MAX_CHARS = 2_000_000


def _bounded_text_tokens(text: str) -> int:
    """:func:`estimate_text_tokens` with a size cap for the teardown path."""
    if len(text) > _ESTIMATE_CHAR_CAP:
        return max(1, len(text) // 4)
    return estimate_text_tokens(text)


def _estimate_request_input_tokens(
    request_payload: dict[str, Any] | None, *, chat: bool = False
) -> int:
    """Estimate prompt tokens from a stored Anthropic request payload.

    Folds the top-level ``system`` prompt into the message list (Anthropic keeps
    it separate from ``messages``) and adds a coarse estimate for tool schemas,
    since coding agents send large tool definitions. Used only as a fallback
    when the upstream never reported usage.

    Runs on the event loop as the stream is torn down -- a client leaving
    mid-prefill is an ordinary turn of a coding agent -- so it tokenizes at most
    :data:`~serving.utils.tokens.INLINE_ESTIMATE_MAX_CHARS` characters: exact
    for a prompt within that, sampled within a few percent beyond it.
    """
    if not isinstance(request_payload, dict):
        return 0
    messages = request_payload.get("messages")
    est_messages: list[dict[str, Any]] = list(messages) if isinstance(messages, list) else []
    system = request_payload.get("system")
    if system:
        # ``system`` is a string or a list of content blocks; both shapes are
        # handled by the content estimator via a synthetic system message.
        est_messages = [{"role": "system", "content": system}, *est_messages]
    tool_texts: tuple[str, ...] = ()
    tools = request_payload.get("tools")
    if isinstance(tools, list) and tools:
        with contextlib.suppress(TypeError, ValueError):
            tool_texts = (json.dumps(tools, ensure_ascii=False),)
    if chat:
        response_format = request_payload.get("response_format")
    else:
        from serving.adapters.anthropic_translator import openai_response_format_from_output_config

        response_format = openai_response_format_from_output_config(request_payload)
    if response_format:
        tool_texts += (json.dumps(response_format, ensure_ascii=False),)
    # Multimodal-safe: image/audio blocks are flat-counted, never tokenized as
    # base64 text.
    return estimate_prompt_tokens_bounded(
        est_messages, extra_texts=(*tool_texts, *tool_and_reasoning_texts(messages))
    )


def _count_request_tokens(body: dict[str, Any]) -> int:
    """The ``input_tokens`` count_tokens reports for an Anthropic request body.

    The messages as translated for an OpenAI-backed upstream, with the
    reasoning that carries earlier turns' thinking (#2137) and the tool calls
    of earlier turns, plus the tool schemas, which are billed as input,
    approximated by their serialized size.
    Runs in the tokenizer pool, on a body no other code is using.
    """
    from serving.adapters.anthropic_translator import anthropic_request_to_openai

    oai_messages, oai_params = anthropic_request_to_openai(body)
    for message in oai_messages:
        for call in message.get("tool_calls", ()):
            # Decoded: the translation escapes a character outside ASCII, which
            # would count a Chinese one as several tokens.
            call["function"]["arguments"] = json.loads(call["function"]["arguments"])
    tools = oai_params.get("tools")
    return estimate_prompt_tokens_bounded(
        oai_messages,
        max_chars=COUNT_TOKENS_MAX_CHARS,
        extra_texts=(
            *tool_and_reasoning_texts(oai_messages),
            *(
                json.dumps(value, ensure_ascii=False)
                for value in (tools, oai_params.get("response_format"))
                if value
            ),
        ),
    )


def _text_block_problem(blocks: Any, where: str) -> str | None:
    """Name a text block in ``blocks`` whose ``text`` the translation cannot join, or None."""
    if not isinstance(blocks, list):
        return None
    for index, block in enumerate(blocks):
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if text and not isinstance(text, str):
                return f"Invalid field: {where}[{index}].text must be a string"
    return None


def _shape_error(body: dict[str, Any]) -> str | None:
    """Name a field whose JSON type the dispatch cannot take, or return None."""
    model = body.get("model")
    if model is not None and not isinstance(model, str):
        return "Invalid field: model must be a string"
    messages = body.get("messages")
    if not isinstance(messages, list):
        return "Invalid field: messages must be an array"
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            return f"Invalid field: messages[{index}] must be an object"
        if problem := _text_block_problem(message.get("content"), f"messages[{index}].content"):
            return problem
    if problem := _text_block_problem(body.get("system"), "system"):
        return problem
    metadata = body.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        return "Invalid field: metadata must be an object"
    for name in ("max_tokens", "temperature", "top_p"):
        value = body.get(name)
        if value is not None and not isinstance(value, (int, float)):
            return f"Invalid field: {name} must be a number"
    tools = body.get("tools")
    if tools:
        if not isinstance(tools, list):
            return "Invalid field: tools must be an array"
        for index, tool in enumerate(tools):
            if not isinstance(tool, dict):
                return f"Invalid field: tools[{index}] must be an object"
    return None


def _unreadable_document_message(model_id: str) -> str:
    """The 400 for a document or image an OpenAI-compatible model cannot be sent."""
    return (
        f"Model '{model_id}' cannot read a document from a PDF, URL or file source, or an image "
        "from a file source: send the document's text, or the image as base64 or a URL"
    )
