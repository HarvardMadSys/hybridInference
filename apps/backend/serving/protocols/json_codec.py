"""Stateless JSON and SSE serialization helpers for streaming hot paths.

Uses ``msgspec.json`` unconditionally for lower-overhead decoding and UTF-8 byte
encoding on streaming frames, falling back to stdlib ``json`` only when
``json.loads`` or ``json.dumps`` is monkeypatched by tests or when confronted
with Python-only edge cases such as lone UTF-16 surrogates or ``NaN``.
"""

from __future__ import annotations

import json
from typing import Any

import msgspec

#: Exceptions raised by :func:`loads_json` on malformed or excessively nested JSON.
JSON_DECODE_ERRORS: tuple[type[BaseException], ...] = (
    msgspec.DecodeError,
    json.JSONDecodeError,
    RecursionError,
)

_STDLIB_LOADS = json.loads
_STDLIB_DUMPS = json.dumps


def loads_json(data: str | bytes) -> Any:
    """Decode one JSON payload using ``msgspec``, with stdlib fallback for edge cases."""
    if json.loads is not _STDLIB_LOADS:
        return json.loads(data)
    try:
        return msgspec.json.decode(data)
    except (msgspec.DecodeError, UnicodeEncodeError) as err:
        try:
            return json.loads(data)
        except UnicodeDecodeError:
            raise err from None


def _escape_line_separators_utf8(encoded: bytes) -> bytes:
    """Escape U+2028, U+2029, and U+0085 so line-oriented SSE clients keep JSON intact."""
    if b"\xe2\x80\xa8" in encoded:
        encoded = encoded.replace(b"\xe2\x80\xa8", b"\\u2028")
    if b"\xe2\x80\xa9" in encoded:
        encoded = encoded.replace(b"\xe2\x80\xa9", b"\\u2029")
    if b"\xc2\x85" in encoded:
        encoded = encoded.replace(b"\xc2\x85", b"\\u0085")
    return encoded


def dumps_json_bytes(obj: Any) -> bytes:
    """Encode *obj* to UTF-8 JSON bytes using ``msgspec``."""
    if json.dumps is not _STDLIB_DUMPS:
        return json.dumps(obj).encode("utf-8")
    try:
        return _escape_line_separators_utf8(msgspec.json.encode(obj))
    except (UnicodeEncodeError, TypeError):
        return json.dumps(obj).encode("utf-8")


def dumps_json_str(obj: Any) -> str:
    """Encode *obj* to a JSON string using ``msgspec``."""
    if json.dumps is not _STDLIB_DUMPS:
        return json.dumps(obj)
    try:
        return _escape_line_separators_utf8(msgspec.json.encode(obj)).decode("utf-8")
    except (UnicodeEncodeError, TypeError):
        return json.dumps(obj)


def format_sse_data_bytes(obj: dict[str, Any]) -> bytes:
    r"""Format a JSON-serializable dict as one ``data: ...\n\n`` SSE frame in bytes."""
    return b"data: " + dumps_json_bytes(obj) + b"\n\n"


def format_sse_event_bytes(event_type: str, obj: dict[str, Any]) -> bytes:
    r"""Format a typed SSE event ``event: <type>\ndata: <json>\n\n`` in UTF-8 bytes."""
    return b"event: " + event_type.encode("utf-8") + b"\ndata: " + dumps_json_bytes(obj) + b"\n\n"
