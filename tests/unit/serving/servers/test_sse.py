from __future__ import annotations

import json
import random
import time

import pytest

from serving.servers.sse import SSEFrameTooLarge, SSEParser, WholeEvents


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
def test_sse_parser_feed_data_matches_feed_across_chunk_boundaries():
    """``feed_data``/``flush_data`` must extract identical non-empty payloads to ``feed``/``flush``."""
    raw = (
        b": keepalive comment\n\n"
        b'data: {"id":"1","choices":[{"delta":{"content":"hi"}}]}\n\n'
        b'event: message\r\ndata: {"id":"2"}\r\n\r\n'
        b"data: line1\ndata: line2\n\n"
        b"event: ping\n\n"
        b"data:   spaced  \n\n"
        b"data: [DONE]\n\n"
        b'data: {"tail":true}'
    )

    for step in (1, 3, 7, 19, len(raw)):
        p_full = SSEParser()
        p_data = SSEParser()
        full_payloads: list[str] = []
        fast_payloads: list[str] = []
        for idx in range(0, len(raw), step):
            piece = raw[idx : idx + step]
            full_payloads.extend(msg.data for msg in p_full.feed(piece) if msg.data)
            fast_payloads.extend(p_data.feed_data(piece))
        full_payloads.extend(msg.data for msg in p_full.flush() if msg.data)
        fast_payloads.extend(p_data.flush_data())
        assert fast_payloads == full_payloads


@pytest.mark.unit
def test_sse_parser_feed_data_enforces_max_frame_chars():
    """Oversized frames must raise ``SSEFrameTooLarge`` identically in ``feed_data``."""
    parser = SSEParser(max_frame_chars=16)
    with pytest.raises(SSEFrameTooLarge):
        parser.feed_data(b"data: " + b"x" * 32)


@pytest.mark.unit
def test_whole_events_fast_path_preserves_split_transitions():
    """Whole-frame fast path returns exact bytes and transitions cleanly to split reads."""
    relay = WholeEvents()
    ev1 = b'event: content_block_delta\ndata: {"delta":{"text":"a"}}\n\n'
    ev2 = b'event: content_block_delta\ndata: {"delta":{"text":"b"}}\n\n'
    assert relay.feed(ev1) is ev1
    assert relay.feed(ev2[:12]) == b""
    assert relay.feed(ev2[12:]) == ev2
    assert relay.feed(ev1) is ev1
    assert relay.flush() == b""


@pytest.mark.unit
def test_sse_parser_feed_data_single_frame_fast_path_parity():
    """Single-frame bytes fast path matches ``feed()`` across ASCII, UTF-8, invalid UTF-8, CRLF, and splits."""
    chunks = [
        b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n',
        'data: {"choices":[{"delta":{"content":"你好🚀"}}]}\n\n'.encode(),
        # Invalid UTF-8 inside single frame must fall back cleanly to U+FFFD replacement.
        b'data: {"bad":"\xff\xfe"}\n\n',
        # CRLF single frame falls back to normalizer.
        b'data: {"crlf":true}\r\n\r\n',
        # Split multibyte UTF-8 across two chunks exercises _decoder_dirty set & reset.
        b'data: {"split":"\xe4',
        b'\xb8\xad"}\n\n',
        # Clean ASCII single frame immediately after dirty decoder resets must fast-path cleanly.
        b'data: {"after":"clean"}\n\n',
        # Multi-frame single chunk falls back cleanly.
        b'data: {"m":1}\n\ndata: {"m":2}\n\n',
    ]
    p_full = SSEParser()
    p_fast = SSEParser()
    for chunk in chunks:
        full_out = [m.data for m in p_full.feed(chunk) if m.data]
        fast_out = p_fast.feed_data(chunk)
        assert fast_out == full_out
    assert p_fast.flush_data() == [m.data for m in p_full.flush() if m.data]


@pytest.mark.unit
def test_sse_parser_feed_data_fast_path_matches_feed_on_multibyte_and_unterminated():
    """Multibyte single frame and unterminated oversized frame match ``feed()`` identically."""
    # 'data: {"c":"中中中"}' has 17 chars, 23 UTF-8 bytes.
    raw = 'data: {"c":"中中中"}\n\n'.encode()
    for limit in (16, 17, 25):
        p_full = SSEParser(max_frame_chars=limit)
        p_fast = SSEParser(max_frame_chars=limit)
        assert p_fast.feed_data(raw) == [m.data for m in p_full.feed(raw) if m.data]

    unterminated = 'data: {"c":"中中中"}'.encode()  # 17 chars, no blank line
    p_small = SSEParser(max_frame_chars=16)
    with pytest.raises(SSEFrameTooLarge):
        p_small.feed_data(unterminated)
