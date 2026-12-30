"""Unit tests for pure Anthropic Messages SSE framing and block parsing."""

from __future__ import annotations

import ast
import logging
from pathlib import Path

import pytest

from serving.protocols.anthropic import sse_parser
from serving.protocols.anthropic.sse_parser import (
    _ends_with_sse_blank_line,
    _MessagesSSEParser,
    _parse_complete_sse_block,
    _split_complete_sse_events,
)


def test_sse_parser_module_has_zero_network_storage_or_routing_imports() -> None:
    source = Path(sse_parser.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden_prefixes = (
        "aiohttp",
        "httpx",
        "fastapi",
        "routing",
        "serving.http",
        "serving.storage",
    )
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    offenders = [
        mod
        for mod in imported
        if any(mod == prefix or mod.startswith(f"{prefix}.") for prefix in forbidden_prefixes)
    ]
    assert offenders == []


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (b"event: ping\ndata: {}\n\n", True),
        (b"event: ping\r\ndata: {}\r\n\r\n", True),
        (b"event: ping\rdata: {}\r\r", True),
        (b"data: {}\r\n\n", True),
        (b"data: {}\n\r\n", True),
        (b"data: {}\n\r", True),
        (b"event: ping\ndata: {}\n", False),
        (b"event: ping\r\ndata: {}", False),
        (b"", False),
    ],
)
def test_ends_with_sse_blank_line(data: bytes, expected: bool) -> None:
    assert _ends_with_sse_blank_line(data) is expected


def test_split_complete_sse_events_keeps_crlf_field_separators_intact() -> None:
    first = b'event: message_start\r\ndata: {"type":"message_start"}\r\n\r\n'
    second = b'event: content_block_delta\ndata: {"type":"content_block_delta"}\n\n'
    tail = b'event: message_delta\r\ndata: {"partial":true}'

    blocks, rem = _split_complete_sse_events(first + second + tail)

    assert blocks == [first, second]
    assert rem == tail


def test_parse_complete_sse_block_handles_bom_crlf_cr_and_multiline_data() -> None:
    bom_block = b'\xef\xbb\xbfevent: content_block_delta\r\ndata: {"a":1}\r\ndata: {"b":2}\r\n\r\n'
    cr_block = b'event: message_stop\rdata: {"type":"message_stop"}   \r\r'

    assert _parse_complete_sse_block(bom_block) == [
        ("content_block_delta", '{"a":1}\n{"b":2}'),
    ]
    assert _parse_complete_sse_block(cr_block) == [
        ("message_stop", '{"type":"message_stop"}'),
    ]
    assert _parse_complete_sse_block(b"   \r\n\r\n") == []
    assert _parse_complete_sse_block(b": keepalive\n\n") == []


def test_messages_sse_parser_handles_split_utf8_trailing_cr_and_truncated_utf8_eof() -> None:
    parser = _MessagesSSEParser()
    # "你好" in UTF-8 split mid-character across two chunks, closed by bare-CR blank line (\r\r)
    payload = 'event: content_block_delta\rdata: {"text":"你好"}\r\r'.encode()
    split_at = payload.index("好".encode()) + 1

    assert parser.feed(payload[:split_at]) == []
    # Trailing '\r' is held back in case '\n' follows; resolve_trailing_cr releases it.
    assert parser.feed(payload[split_at:]) == []
    assert parser.resolve_trailing_cr() == [("content_block_delta", '{"text":"你好"}')]

    # Incomplete UTF-8 at EOF must NOT be flushed as a valid frame.
    trunc_parser = _MessagesSSEParser()
    assert trunc_parser.feed(b'event: message_stop\ndata: {"x":"' + "好".encode()[:2]) == []
    assert trunc_parser.flush() == []


def test_messages_sse_parser_discards_oversized_frame_and_recovers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    parser = _MessagesSSEParser(max_frame_chars=64)
    oversized = b"event: content_block_delta\ndata: " + (b"x" * 128)
    valid_next = b'event: message_stop\ndata: {"type":"message_stop"}\n'

    with caplog.at_level(logging.WARNING, logger="serving.servers.routers.anthropic_messages"):
        assert parser.feed(oversized) == []
        assert parser.feed(b"\n\n" + valid_next) == []
        flushed = parser.flush()

    assert flushed == [("message_stop", '{"type":"message_stop"}')]
    warnings = [r for r in caplog.records if "exceeded 64 chars" in r.getMessage()]
    assert len(warnings) == 1
