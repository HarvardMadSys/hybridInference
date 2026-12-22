from __future__ import annotations

import json

import pytest

from serving.servers.sse import SSEParser


@pytest.mark.unit
def test_sse_parser_handles_utf8_boundary_split():
    """UTF-8 multibyte characters split across chunks are parsed correctly."""
    parser = SSEParser()
    events = []
    events.extend(parser.feed(b'data: {"text":"'))
    # '中' in UTF-8 split across chunk boundary
    events.extend(parser.feed(b"\xe4\xb8\xad"))
    events.extend(parser.feed(b'"}\n\n'))

    # Last event should be a valid JSON with the Chinese character
    payloads = [json.loads(e.data) for e in events if e.data and e.data != "[DONE]"]
    assert payloads[-1] == {"text": "中"}


@pytest.mark.unit
@pytest.mark.parametrize("separator", [chr(0x2028), chr(0x2029), chr(0x85)])
def test_sse_parser_keeps_unicode_line_separators_inside_data(separator):
    """Only CR, LF and CRLF end an SSE line; JSON may carry U+2028/U+2029/U+0085 raw."""
    parser = SSEParser()
    text = f"before{separator}after"
    frame = "data: " + json.dumps({"text": text}, ensure_ascii=False) + "\n\n"

    events = parser.feed(frame.encode())

    assert [json.loads(e.data) for e in events] == [{"text": text}]


@pytest.mark.unit
def test_sse_parser_discard_mode_resynchronizes_across_eol_variants():
    """Discard mode drops oversized partial frames and resumes cleanly after any blank line."""
    from serving.servers.sse import SSEMessage

    with pytest.raises(ValueError, match="on_frame_too_large"):
        SSEParser(on_frame_too_large="ignore")  # type: ignore[arg-type]

    # Completed events before an overflow survive; single CRLF inside discarded body does not
    # end discard mode early, even when split across reads.
    parser = SSEParser(max_frame_chars=64, on_frame_too_large="discard")
    assert parser.feed(
        b'event: start\r\ndata: {"a":1}\r\n\r\n' + b"event: big\r\ndata: " + b"x" * 120 + b"\r\n"
    ) == [SSEMessage(data='{"a":1}', event="start")]
    assert parser.oversized_frames_dropped == 1
    assert parser.feed(b'event: fake\r\ndata: {"decoy":1}\r') == []
    assert parser.feed(b'\nevent: fake2\r\ndata: {"decoy":2}\r\n') == []
    assert parser.feed(b'\r\nevent: delta\r\ndata: {"ok":true}\r\n\r\n') == [
        SSEMessage(data='{"ok":true}', event="delta")
    ]

    # Empty / lone-CR chunks while discarding must preserve a trailing LF from the prior chunk.
    parser_mixed = SSEParser(max_frame_chars=64, on_frame_too_large="discard")
    assert parser_mixed.feed(b"data: " + b"x" * 100 + b"\n") == []
    assert parser_mixed.feed(b"") == []
    assert parser_mixed.feed(b"\r") == []
    assert parser_mixed.feed(b'\nevent: ok\ndata: {"v":2}\n\n') == [
        SSEMessage(data='{"v":2}', event="ok")
    ]

    # Bare CR blank line (\r\r) resynchronizes too, and flush() while discarding returns [].
    parser_cr = SSEParser(max_frame_chars=64, on_frame_too_large="discard")
    assert parser_cr.feed(b"data: " + b"x" * 100 + b"\r") == []
    assert parser_cr.feed(b'\rdata: {"v":3}\n\n') == [SSEMessage(data='{"v":3}')]
    assert parser_cr.feed(b"data: " + b"y" * 100) == []
    assert parser_cr.oversized_frames_dropped == 2
    assert parser_cr.flush() == []
    assert parser_cr.feed(b'data: {"v":4}\n\n') == [SSEMessage(data='{"v":4}')]


@pytest.mark.unit
def test_sse_parser_fast_paths_preserve_field_and_cr_semantics():
    """Single-line, two-line, multiline, and direct CR frame parses match SSE semantics."""
    from serving.servers.sse import SSEMessage

    parser = SSEParser()
    msgs = parser.feed(
        b'data: {"n":1}\n\n'
        b'event: content_block_delta\ndata: {"n":2}\n\n'
        b"id: 42\n\n"
        b": comment only\n\n"
        b"data: \ndata: second\n\n"
        b"event: meta\n\n"
    )
    assert msgs == [
        SSEMessage(data='{"n":1}'),
        SSEMessage(data='{"n":2}', event="content_block_delta"),
        SSEMessage(data="", id="42"),
        SSEMessage(data=""),
        SSEMessage(data="\nsecond"),
        SSEMessage(data="", event="meta"),
    ]
    assert SSEParser._parse_frame("event: e\r\ndata: d1\r\ndata: d2\r") == SSEMessage(
        data="d1\nd2", event="e"
    )
