"""Decoding the JSON text inside a tool call, which a client or a model wrote."""

from __future__ import annotations

import json
from typing import Any

#: How many arrays and objects deep a decoded value may nest: far more than a
#: tool's arguments ever do, and far fewer than ``json`` can encode.
MAX_TOOL_JSON_DEPTH = 500


def loads_tool_json(text: str) -> Any:
    """``json.loads`` for a value that is encoded again inside a request or a response.

    ``json`` raises ``RecursionError`` for text nested about 10,000 levels deep,
    and decodes text just short of that into a value it cannot encode a few
    levels further down. Text nested past :data:`MAX_TOOL_JSON_DEPTH` is a
    ``ValueError`` instead, like text that is not JSON.
    """
    try:
        value = json.loads(text)
    except RecursionError as exc:
        raise ValueError("JSON nested too deeply") from exc
    # Few texts hold enough brackets to nest that deep; only those are walked.
    if text.count("[") + text.count("{") > MAX_TOOL_JSON_DEPTH and _nests_past_limit(value):
        raise ValueError("JSON nested too deeply")
    return value


def _nests_past_limit(value: Any) -> bool:
    level = [value]
    for _ in range(MAX_TOOL_JSON_DEPTH + 1):
        containers = [item for item in level if isinstance(item, dict | list)]
        if not containers:
            return False
        level = [
            child
            for container in containers
            for child in (container.values() if isinstance(container, dict) else container)
        ]
    return True
