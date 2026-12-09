"""Shared response extraction for completion outcome classification."""

from __future__ import annotations

from typing import Any


def response_text(response: Any) -> str | None:
    """Extract generated content from a non-streaming response body.

    Supports both OpenAI ``choices`` bodies and Anthropic ``content`` block
    arrays. A tool call is represented by a non-empty sentinel so the
    classifier treats a structured call as real work even when it has no prose
    or usage.
    """
    if not isinstance(response, dict):
        return None
    if "choices" in response or not isinstance(response.get("content"), list):
        choices = response.get("choices") or [{}]
        message = (choices[0] or {}).get("message") or {}
        content = message.get("content") or message.get("reasoning_content")
        if isinstance(content, str) and content:
            return content
        if message.get("tool_calls"):
            return "[tool_call]"
        return None
    parts: list[str] = []
    saw_tool_use = False
    for block in response.get("content") or ():
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text" and isinstance(block.get("text"), str) and block["text"]:
            parts.append(block["text"])
        elif btype == "thinking" and isinstance(block.get("thinking"), str) and block["thinking"]:
            parts.append(block["thinking"])
        elif btype == "tool_use":
            saw_tool_use = True
    if parts:
        return "".join(parts)
    if saw_tool_use:
        return "[tool_call]"
    return None
