from __future__ import annotations

import json
import random
import time

import pytest

from serving.servers.sse import SSEMessage, SSEParser, WholeEvents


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
    assert parser.feed(b"event: e\r\ndata: d1\r\ndata: d2\r\n\r\n") == [
        SSEMessage(data="d1\nd2", event="e")
    ]


_KEEPALIVE = b": keepalive\n\n"


@pytest.mark.unit
def test_whole_events_leave_room_for_a_keepalive_after_every_read():
    """In every form of a blank line that the parser reads, wherever the reads are cut.

    A client that gets a keepalive after each read still gets the upstream's
    events, each one in the read that ends it.
    """
    line_ends = [b"\n", b"\r", b"\r\n"]
    pieces = [b"data: 1", b"event: x", b": note", "data: 中".encode(), *line_ends * 3]
    for seed in range(500):
        rng = random.Random(seed)
        body = b"".join(rng.choice(pieces) for _ in range(rng.randint(0, 40)))
        cuts = sorted(rng.choices(range(len(body) + 1), k=rng.randint(0, 12)))
        reads = [body[a:b] for a, b in zip([0, *cuts], [*cuts, len(body)], strict=True)]

        relay, upstream, client, sent = WholeEvents(), SSEParser(), SSEParser(), b""
        for read in reads:
            whole = relay.feed(read)
            sent += whole
            events = [event for event in upstream.feed(read) if event.data]
            received = [event for event in client.feed(whole + _KEEPALIVE) if event.data]
            assert received == events, seed
        assert sent + relay.flush() == body, seed


@pytest.mark.unit
@pytest.mark.parametrize("blank", [b"\n\n", b"\r\n\r\n", b"\r\n\n", b"\n\r\n"], ids=repr)
def test_an_event_goes_out_in_the_read_that_ends_it_blank_line_and_all(blank):
    event = b"event: x\ndata: 1" + blank

    assert WholeEvents().feed(event + b"event: y") == event
    relay = WholeEvents()
    assert [relay.feed(bytes([byte])) for byte in event] == [b""] * (len(event) - 1) + [event]


@pytest.mark.unit
@pytest.mark.usefixtures("untraced")
def test_a_long_event_in_many_reads_is_held_in_linear_time():
    """The bound is generous; copying what is held on every read would take many times as long."""
    relay, read = WholeEvents(), b"x" * 1024
    relay.feed(b"data: 1\n\ndata: ")
    started = time.thread_time()
    for _ in range(8 * 1024):
        assert relay.feed(read) == b""
    whole = relay.feed(b"\n\n")

    assert len(whole) == len(b"data: ") + 8 * 1024 * 1024 + 2
    assert time.thread_time() - started < 1.5


@pytest.mark.unit
def test_what_is_no_event_stream_is_not_held_to_its_end():
    """One line end between the events, as in JSON lines: no blank line ever comes."""
    relay, line = WholeEvents(), b'{"text": "' + b"x" * 1000 + b'"}\n'

    sent = [relay.feed(line) for _ in range(100)]

    assert sent[:10] == [b""] * 10
    assert b"".join(sent) == line * 100
    assert sent[-1] == line
    # From the first blank line on, events are held as ever.
    assert relay.feed(b"\n\ndata: 1") == b"\n\n"
    assert relay.feed(b"\n\ndata: 2") == b"data: 1\n\n"


@pytest.mark.unit
@pytest.mark.parametrize("blank", [b"\n\n", b"\r\r", b"\r\n\r\n", b"\r\n\n"], ids=repr)
def test_events_are_held_again_after_a_blank_line_in_two_reads(blank):
    for cut in range(len(blank) + 1):
        relay, long = WholeEvents(), b"x" * (64 * 1024 + 1)
        assert relay.feed(long) == long
        first, second = blank[:cut], blank[cut:] + b"data: 1"

        assert relay.feed(first) + relay.feed(second) == blank
        assert relay.feed(b"\n") == b""
        assert relay.feed(b"\ndata: 2") == b"data: 1\n\n"
        assert relay.flush() == b"data: 2"


@pytest.mark.unit
@pytest.mark.parametrize(
    "prefix",
    [
        b"event: error\ndata: ",
        b"\xef\xbb\xbfevent: message_start\ndata: ",
        b"data: ",
        b": comment\ndata: ",
        b"\nevent: message_start\ndata: ",
        b"\r\nevent: message_start\r\ndata: ",
        b"\revent: message_start\rdata: ",
        b"x-trace: sample\nevent: message_start\ndata: ",
        b"event: message_start\nx+trace: sample\ndata: ",
        b"event: message_start\n" + b"x" * 65 + b": sample\ndata: ",
        b"\xef\xbb\xbf\n: keepalive\nx-trace: sample\nevent: message_start\ndata: ",
    ],
)
def test_whole_events_holds_opening_sse_frame_past_64kib(prefix):
    """Opening SSE frames above 64 KiB stay buffered until their blank line up to MAX_FRAME_CHARS."""
    relay = WholeEvents()
    head = prefix + b"x" * (70 * 1024)
    for pos in range(0, len(head), 4096):
        assert relay.feed(head[pos : pos + 4096]) == b""
    assert relay.feed(b"\n\n") == head + b"\n\n"


@pytest.mark.unit
def test_whole_events_opening_line_check_handles_mid_field_cuts_and_non_sse_bodies():
    """Line-structured SSE opening check holds mid-field cuts and passes non-SSE through at 64 KiB."""
    from serving.servers.sse import MAX_FRAME_CHARS

    # Split mid-field-name after a 70 KiB data: line or comment line.
    for first_line in (b"data: " + b"x" * 70_000 + b"\nev", b": " + b"x" * 70_000 + b"\nev"):
        relay = WholeEvents()
        assert relay.feed(first_line) == b""
        tail = b"ent: message_start\n\n"
        assert relay.feed(tail) == first_line + tail

    # Multi-line extension headers starting with field:// followed by a sibling extension field stay buffered.
    relay_ext = WholeEvents()
    ext_head = b"x-trace://mock/path\nx-trace-extra: " + b"P" * 70_100 + b"\n"
    assert relay_ext.feed(ext_head[:67_000]) == b""
    assert not relay_ext.in_passthrough
    assert relay_ext.feed(ext_head[67_000:]) == b""
    assert not relay_ext.in_passthrough
    assert relay_ext.feed(b"\n") == ext_head + b"\n"
    assert not relay_ext.in_passthrough

    # Bare non-SSE token lists, JSON, URLs, HTML, and prose still pass through past 64 KiB.
    for non_sse in (
        b'{"type":"message","content":"' + b"x" * 70_000 + b'"}',
        b"token\n" * 12_000,
        b"https://example.com/" + b"a" * 70_000,
        b"<html><body>" + b"a" * 70_000,
        b"Hello world: " + b"a" * 70_000,
    ):
        relay_non = WholeEvents()
        assert not relay_non.in_passthrough
        assert relay_non.feed(non_sse) == non_sse
        assert relay_non.in_passthrough

    # Explicit opening_limit=MAX_FRAME_CHARS holds arbitrary opening bytes up to MAX_FRAME_CHARS.
    explicit = WholeEvents(opening_limit=MAX_FRAME_CHARS)
    payload = b"\n" + b"x" * (70 * 1024)
    assert explicit.feed(payload) == b""
    assert explicit.feed(b"\n\n") == payload + b"\n\n"


@pytest.mark.unit
def test_whole_events_take_completed_cr_only_returns_completed_cr_blank_lines():
    """take_completed_cr releases buffered \\r\\r and \\n\\r frames, leaving partial/passthrough untouched."""
    for frame in (
        b'event: ping\rdata: {"ok":true}\r\r',
        b'event: message_start\r\ndata: {"ok":true}\r\n\r',
        b'event: message_start\ndata: {"ok":true}\n\r',
    ):
        relay = WholeEvents()
        assert relay.feed(frame) == b""
        assert relay.take_completed_cr() == frame
        assert relay.take_completed_cr() == b""
        assert relay.flush() == b""

    # Single trailing CR or single CRLF is not a blank line.
    for incomplete in (b"event: a\rdata: 1\r", b"event: a\r\ndata: 1\r\n"):
        relay_inc = WholeEvents()
        assert relay_inc.feed(incomplete) == b""
        assert relay_inc.take_completed_cr() == b""

    # Passthrough mode (_limit == 0) must never release already-sent bytes.
    relay_pass = WholeEvents()
    raw = b"x" * (64 * 1024 + 2) + b"\r\r"
    assert relay_pass.feed(raw) == raw
    assert relay_pass.take_completed_cr() == b""


@pytest.mark.unit
def test_whole_events_flush_complete_releases_trailing_cr_and_drops_partial_tail():
    """flush_complete releases CR-terminated frames without re-emitting partial or sent bytes."""
    relay = WholeEvents()
    frame = b'event: ping\rdata: {"ok":true}\r\r'
    assert relay.feed(frame) == b""
    assert relay.flush_complete() == frame
    assert relay.flush() == b""

    relay_lf_cr = WholeEvents()
    lf_cr = b'event: message_start\ndata: {"type":"message_start"}\n\r'
    assert relay_lf_cr.feed(lf_cr) == b""
    assert relay_lf_cr.flush_complete() == lf_cr

    relay_partial = WholeEvents()
    assert relay_partial.feed(b'event: delta\rdata: {"partial":\r') == b""
    assert relay_partial.flush_complete() == b""

    # Passthrough mode (>64 KiB non-SSE ending with \r\r) must not re-emit already-sent bytes.
    relay_pass = WholeEvents()
    raw = b"x" * (64 * 1024 + 2) + b"\r\r"
    assert relay_pass.feed(raw) == raw
    assert relay_pass.flush_complete() == b""


@pytest.mark.unit
def test_sse_parser_resolve_trailing_cr_emits_only_completed_frames():
    """resolve_trailing_cr emits completed bare-CR/LF+CR events and leaves truncated lines pending."""
    from serving.servers.sse import SSEMessage

    for raw in (
        b'event: ping\rdata: {"n":1}\r\r',
        b'event: ping\ndata: {"n":1}\n\r',
        b'event: ping\r\ndata: {"n":1}\r\n\r',
    ):
        parser = SSEParser()
        assert parser.feed(raw) == []
        assert parser.resolve_trailing_cr() == [SSEMessage(data='{"n":1}', event="ping")]
        assert parser.resolve_trailing_cr() == []

    # A single trailing CR ends a line, not an event.
    incomplete = SSEParser()
    assert incomplete.feed(b'event: delta\rdata: {"partial":\r') == []
    assert incomplete.resolve_trailing_cr() == []

    # Discard mode resolves trailing CR without emitting discarded bytes.
    discard = SSEParser(max_frame_chars=16, on_frame_too_large="discard")
    assert discard.feed(b"data: " + b"x" * 32 + b"\r\r") == []
    assert discard.resolve_trailing_cr() == []
    assert discard.feed(b'data: {"ok":true}\n\n') == [SSEMessage(data='{"ok":true}')]


def test_sse_parser_utf8_fastpath_recovers_cleanly_after_split_multibyte_and_invalid_bytes():
    """Clean UTF-8 chunks use direct decode and seamlessly recover across split/invalid bytes."""
    parser = SSEParser()
    emoji_frame = 'data: {"text":"你好🚀世界"}\n\n'.encode()
    # 'data: {"text":"' is 15 ASCII bytes; offsets 16 and 22 slice straight through '你' and '🚀'.
    pieces = [emoji_frame[:16], emoji_frame[16:22], emoji_frame[22:]]
    out: list[SSEMessage] = []
    for idx, piece in enumerate(pieces):
        out.extend(parser.feed(piece))
        if idx < 2:
            assert parser.has_incomplete_utf8 is True
    assert parser.has_incomplete_utf8 is False
    assert out == [SSEMessage(data='{"text":"你好🚀世界"}')]

    # Invalid byte produces U+FFFD and resets dirty state for subsequent clean chunks.
    corrupt = parser.feed(b'data: {"bad":"\xff"}\n\n')
    assert corrupt == [SSEMessage(data='{"bad":"\ufffd"}')]
    assert parser.has_incomplete_utf8 is False
    assert parser.feed(b'data: {"next":"clean"}\n\n') == [SSEMessage(data='{"next":"clean"}')]
