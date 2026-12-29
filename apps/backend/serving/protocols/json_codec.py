"""Stateless JSON and SSE serialization helpers for streaming hot paths.

Uses ``msgspec.json`` by default for lower-overhead decoding and UTF-8 byte
encoding on streaming frames, with clean fallback to stdlib ``json`` whenever
disabled by environment flag, monkeypatched by tests, or confronted with
Python-only edge cases such as lone UTF-16 surrogates.
"""

from __future__ import annotations

import json
import os
from typing import Any

import msgspec

#: Exceptions raised by :func:`loads_json` on malformed or excessively nested JSON.
JSON_DECODE_ERRORS: tuple[type[BaseException], ...] = (
    msgspec.DecodeError,
    json.JSONDecodeError,
    RecursionError,
)

_DISABLED_VALUES = frozenset({"0", "false", "no", "off"})
_STDLIB_BACKENDS = frozenset({"python", "stdlib"})
_STDLIB_LOADS = json.loads
_STDLIB_DUMPS = json.dumps


def is_stream_msgspec_enabled() -> bool:
    """Return whether streaming JSON hot paths should use ``msgspec``."""
    env = os.environ
    raw = env.get("HI_STREAM_MSGSPEC_JSON")
    if raw is not None and raw.strip().lower() in _DISABLED_VALUES:
        return False
    batch = env.get("HI_STREAM_BATCH_CODEC")
    if batch is not None and batch.strip().lower() in _DISABLED_VALUES:
        return False
    backend = env.get("HI_STREAM_CODEC_BACKEND")
    return backend is None or backend.strip().lower() not in _STDLIB_BACKENDS


def loads_json(data: str | bytes) -> Any:
    """Decode one JSON payload using ``msgspec`` when enabled, else stdlib ``json``."""
    if json.loads is not _STDLIB_LOADS or not is_stream_msgspec_enabled():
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
    """Encode *obj* to UTF-8 JSON bytes using ``msgspec`` when enabled."""
    if json.dumps is not _STDLIB_DUMPS or not is_stream_msgspec_enabled():
        return json.dumps(obj).encode("utf-8")
    try:
        return _escape_line_separators_utf8(msgspec.json.encode(obj))
    except (UnicodeEncodeError, TypeError):
        return json.dumps(obj).encode("utf-8")


def dumps_json_str(obj: Any) -> str:
    """Encode *obj* to a JSON string using ``msgspec`` when enabled."""
    if json.dumps is not _STDLIB_DUMPS or not is_stream_msgspec_enabled():
        return json.dumps(obj)
    try:
        return _escape_line_separators_utf8(msgspec.json.encode(obj)).decode("utf-8")
    except (UnicodeEncodeError, TypeError):
        return json.dumps(obj)


def format_sse_data_bytes(obj: dict[str, Any]) -> bytes:
    r"""Format a JSON-serializable dict as one ``data: ...\n\n`` SSE frame in bytes."""
    return b"data: " + dumps_json_bytes(obj) + b"\n\n"
