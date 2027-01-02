"""/v1/messages: what the stream accumulator keeps, and the error answers in between.

When a streaming client disconnects, the logged usage is estimated from the
response accumulated off the forwarded SSE. Only its text path had a test: a
tool call or thinking block left out of the accumulator would make an aborted
agent turn log near-zero output. The rest covers the SSE splitter's CRLF and
size cap, the malformed-request 400s, count_tokens charging tool schemas, and
the two gateway-side refusals (no slot free, every key muted) on both the
buffered and the streaming path.
"""

from __future__ import annotations

import gc
import json
import time
from typing import Any

import pytest

from serving.adapters.anthropic import AnthropicAdapter
from serving.adapters.key_pool import KeyPoolExhausted
from serving.adapters.upstream_limiter import UpstreamSaturated
from serving.batch.admission import MAX_JSON_DEPTH
from serving.protocols import request_limits
from serving.protocols.request_limits import MAX_MESSAGES
from serving.servers.routers import anthropic_messages as amod
from serving.surfaces.messages import settlement as messages_settlement
from serving.utils.tokens import estimate_text_tokens
from tests.fixtures.anthropic_upstream import record_upstream
from tests.fixtures.request_bodies import (
    record_decodes,
    text_of_too_many_values,
    with_too_many_values,
)

NATIVE_MODEL = "claude-opus-4.7"
OPENAI_MODEL = "glm-4.7"


def _auth():
    from tests.fixtures.server_app import ANTHROPIC_TEST_API_KEY

    return {"x-api-key": ANTHROPIC_TEST_API_KEY}


def _feed(events: list[tuple[str, dict]]) -> dict | None:
    acc = None
    for event_type, payload in events:
        acc = amod._apply_sse_payload(acc, event_type, payload)
    return acc


def _start() -> tuple[str, dict]:
    return (
        "message_start",
        {
            "message": {
                "id": "msg_1",
                "model": "claude",
                "role": "assistant",
                "usage": {"input_tokens": 12, "output_tokens": 1},
            }
        },
    )


def _block(idx: int, block: dict) -> tuple[str, dict]:
    return ("content_block_start", {"index": idx, "content_block": block})


def _delta(idx: int, delta: dict) -> tuple[str, dict]:
    return ("content_block_delta", {"index": idx, "delta": delta})


# --- the accumulator ----------------------------------------------------------------


def test_text_thinking_and_tool_blocks_are_all_accumulated():
    acc = _feed(
        [
            _start(),
            _block(0, {"type": "thinking", "thinking": ""}),
            _delta(0, {"type": "thinking_delta", "thinking": "Need the "}),
            _delta(0, {"type": "thinking_delta", "thinking": "weather."}),
            ("content_block_stop", {"index": 0}),
            _block(1, {"type": "text"}),
            _delta(1, {"type": "text_delta", "text": "Checking."}),
            ("content_block_stop", {"index": 1}),
            _block(2, {"type": "tool_use", "id": "toolu_1", "name": "weather"}),
            _delta(2, {"type": "input_json_delta", "partial_json": '{"city": '}),
            _delta(2, {"type": "input_json_delta", "partial_json": '"Rome"}'}),
            ("content_block_stop", {"index": 2}),
            (
                "message_delta",
                {
                    "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                    "usage": {"output_tokens": 30, "cache_read_input_tokens": 400},
                },
            ),
        ]
    )

    assert acc["content"] == [
        {"type": "thinking", "thinking": "Need the weather."},
        {"type": "text", "text": "Checking."},
        {"type": "tool_use", "id": "toolu_1", "name": "weather", "input": {"city": "Rome"}},
    ]
    assert acc["stop_reason"] == "tool_use"
    assert acc["usage"] == {
        "input_tokens": 12,
        "output_tokens": 30,
        "cache_read_input_tokens": 400,
    }
    # A tool call counts its name as well as its arguments, as chat counts it.
    assert amod._accumulated_output_text(acc) == 'Need the weather.Checking.weather{"city": "Rome"}'
    assert amod._accumulated_output_text(acc, thinking=False) == 'Checking.weather{"city": "Rome"}'


@pytest.mark.parametrize("later", [0, None])
def test_a_cut_off_stream_keeps_the_prompt_counts_its_message_delta_reported(later):
    """A server that learns the prompt's size late reports it in ``message_delta``.

    The counts are cumulative: a later 0 or null replaces none of them.
    """
    prompt = {"input_tokens": 1200, "cache_read_input_tokens": 9000}
    acc = _feed(
        [
            ("message_start", {"message": {"usage": {"input_tokens": 0, "output_tokens": 0}}}),
            ("message_delta", {"delta": {}, "usage": {**prompt, "output_tokens": 7}}),
            (
                "message_delta",
                {"delta": {}, "usage": dict.fromkeys([*prompt, "output_tokens"], later)},
            ),
        ]
    )

    assert acc["usage"] == {**prompt, "output_tokens": 7}
    usage, _estimated = amod._resolve_stream_usage(
        {"input_tokens": 0, "output_tokens": 0},
        acc,
        {"messages": [{"role": "user", "content": "word " * 9000}]},
    )
    assert {key: usage[key] for key in prompt} == prompt


@pytest.mark.parametrize(
    "events",
    [
        [_delta(0, {"type": "text_delta", "text": "before start"})],  # nothing to add to yet
        [_start(), ("content_block_start", ["not", "an", "object"])],
        [_start(), ("content_block_start", {"index": "0", "content_block": {"type": "text"}})],
        [_start(), ("content_block_delta", {"index": 0, "delta": "text"})],
        [_start(), ("content_block_stop", {"index": None})],
        [_start(), ("message_start", {"message": "not an object"})],
    ],
    ids=[
        "before-start",
        "non-object",
        "string-index",
        "string-delta",
        "no-stop-index",
        "bad-restart",
    ],
)
def test_malformed_events_are_ignored_not_raised(events):
    acc = _feed(events)

    assert acc is None or acc["content"] == []


def test_the_output_text_skips_what_is_not_a_block():
    acc = {
        "content": [
            "stray",
            {"type": "text", "text": "a"},
            {"type": "tool_use", "input": "raw-args"},
            {"type": "image"},
        ]
    }

    assert amod._accumulated_output_text(acc) == "araw-args"
    assert amod._accumulated_output_text(None) == ""


def test_tool_text_outside_ascii_is_counted_as_it_was_written():
    """Escaped, a Chinese character is six characters long, and a cut-off request paid for them."""
    acc = {"content": [{"type": "tool_use", "name": "write", "input": {"text": "北京天气"}}]}
    assert amod._accumulated_output_text(acc) == 'write{"text": "北京天气"}'

    tools = [{"name": "weather", "description": "查询一个城市的天气预报。" * 20}]
    body = {"messages": [{"role": "user", "content": "hi"}]}
    added = amod._estimate_request_input_tokens(
        {**body, "tools": tools}
    ) - amod._estimate_request_input_tokens(body)
    assert added == estimate_text_tokens(json.dumps(tools, ensure_ascii=False))


# --- the SSE splitter -------------------------------------------------------------------


def test_crlf_and_lf_separated_events_are_both_split():
    parser = amod._MessagesSSEParser()
    events = parser.feed(
        b'event: message_start \r\ndata: {"a": 1} \r\n\r\n'
        b": keepalive\n\n"  # comment frame carries no data
        b"\n\n"  # an empty block between events
        b'event: ping\ndata: {"b": 2}\n\n'
        b"event: content_block_delta\ndata: one\ndata: two\n\n"
        b"event: partial\ndata: {"
    )

    assert events == [
        ("message_start", '{"a": 1}'),
        ("ping", '{"b": 2}'),
        ("content_block_delta", "one\ntwo"),
    ]
    assert parser.flush() == [("partial", "{")]


@pytest.mark.parametrize("separator", [chr(0x2028), chr(0x2029), chr(0x85)])
def test_unicode_line_separators_inside_data_do_not_split_the_line(separator):
    # Only CR, LF and CRLF end an SSE line; JSON carries these raw inside strings.
    data = json.dumps({"delta": {"text": f"a{separator}b"}}, ensure_ascii=False)
    raw = f"event: content_block_delta\ndata: {data}\n\n".encode()
    # Split right inside the multibyte UTF-8 separator to verify incremental decoding.
    sep_offset = raw.index(separator.encode()) + 1

    parser = amod._MessagesSSEParser()
    assert parser.feed(raw[:sep_offset]) == []
    events = parser.feed(raw[sep_offset:])

    assert events == [("content_block_delta", data)]


def test_a_stream_that_never_separates_its_events_is_not_buffered_forever():
    parser = amod._MessagesSSEParser(max_frame_chars=128)

    # Completed events earlier in the same read survive the trailing overflow.
    assert parser.feed(
        b'event: message_start\ndata: {"a": 1}\n\n' + b"event: big\ndata: " + b"x" * 200
    ) == [("message_start", '{"a": 1}')]
    # Mid-frame decoy data lines before the next blank line are discarded.
    assert parser.feed(b'more\ndata: {"decoy": true}\n') == []
    assert parser.flush() == []

    # After resynchronizing on a blank line (even split across reads), parsing resumes.
    parser2 = amod._MessagesSSEParser(max_frame_chars=128)
    assert parser2.feed(b"data: " + b"x" * 200 + b"\r\n\r") == []
    assert parser2.feed(b'\nevent: message_delta\ndata: {"usage":{"output_tokens":3}}\n\n') == [
        ("message_delta", '{"usage":{"output_tokens":3}}')
    ]


def test_oversized_recovery_does_not_treat_single_crlf_as_blank_line():
    """Single CRLF line endings inside an oversized frame must not end discard mode early."""
    parser = amod._MessagesSSEParser(max_frame_chars=128)

    assert parser.feed(b"event: big\r\ndata: " + b"x" * 200 + b"\r\n") == []
    # Single CRLF (inline and split across reads) stays inside the discarded frame.
    assert parser.feed(b'event: fake\r\ndata: {"decoy": 1}\r') == []
    assert parser.feed(b'\nevent: fake2\r\ndata: {"decoy": 2}\r\n') == []
    # Only a real blank line (\r\n\r\n) ends the discarded frame and resumes parsing.
    assert parser.feed(
        b'\r\nevent: message_delta\r\ndata: {"usage":{"output_tokens":7}}\r\n\r\n'
    ) == [("message_delta", '{"usage":{"output_tokens":7}}')]

    # Single-chunk CRLF continuation followed by CRLF blank line discards the decoy too.
    parser_inline = amod._MessagesSSEParser(max_frame_chars=128)
    assert parser_inline.feed(b"data: " + b"x" * 200) == []
    assert parser_inline.feed(
        b'\r\nevent: fake\r\ndata: {"decoy": 3}\r\n\r\n'
        b'event: message_delta\r\ndata: {"usage":{"output_tokens":9}}\r\n\r\n'
    ) == [("message_delta", '{"usage":{"output_tokens":9}}')]

    # Bare CR blank line (\r\r) still resynchronizes.
    parser_cr = amod._MessagesSSEParser(max_frame_chars=128)
    assert parser_cr.feed(b"data: " + b"x" * 200 + b"\r") == []
    assert parser_cr.feed(b'\revent: ping\ndata: {"ok":true}\n\n') == [("ping", '{"ok":true}')]


def test_finalize_block_handles_deeply_nested_tool_json_without_recursion_error():
    """Deeply nested tool arguments retained past 64 KiB must not crash block finalization."""
    raw = ("[" * 15000) + ("]" * 15000)
    block: dict[str, Any] = {
        "type": "tool_use",
        "id": "t1",
        "name": "fn",
        "input": {},
        "_partial_json": raw,
    }

    amod._finalize_block(block)

    assert block["input"] == raw
    assert "_partial_json" not in block


def test_large_event_past_64kb_split_across_reads_is_preserved():
    """Frames larger than the old 64 KiB cap (e.g. large tool call args) must survive."""
    large_json = json.dumps({"payload": "x" * (200 * 1024)})
    payload = json.dumps(
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "input_json_delta", "partial_json": large_json},
        }
    )
    raw = f"event: content_block_delta\ndata: {payload}\n\n".encode()

    parser = amod._MessagesSSEParser()
    events: list[tuple[str, str]] = []
    for offset in range(0, len(raw), 4096):
        events.extend(parser.feed(raw[offset : offset + 4096]))

    assert events == [("content_block_delta", payload)]


def test_batched_lf_events_parse_in_linear_time():
    """Batched LF-only chunks must not rescan the remaining buffer for CRLF per event."""
    count = 8192
    one_event = (
        b"event: content_block_delta\n"
        b'data: {"type":"content_block_delta","index":0,'
        b'"delta":{"type":"text_delta","text":"a"}}\n\n'
    )
    batch = one_event * count

    parser = amod._MessagesSSEParser()
    # CPU time of this thread: the wall clock also counts the other tests' turns.
    start = time.thread_time()
    events = parser.feed(batch)
    elapsed = time.thread_time() - start

    assert len(events) == count
    assert elapsed < 1.0, f"parsing {count} batched LF events took {elapsed:.3f}s"


# --- malformed requests ---------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "content", "message"),
    [
        ("/v1/messages", b"{not json", "Invalid JSON in request body"),
        ("/v1/messages", b'{"messages": [], "max_tokens": 5}', "Missing required field: model"),
        (
            "/v1/messages",
            json.dumps({"model": NATIVE_MODEL, "max_tokens": 5}).encode(),
            "Missing required field: messages",
        ),
        (
            "/v1/messages",
            json.dumps({"model": NATIVE_MODEL, "messages": []}).encode(),
            "Missing required field: max_tokens",
        ),
        ("/v1/messages", b"[]", "Request body must be a JSON object"),
        (
            "/v1/messages",
            b'{"model": 1, "messages": [], "max_tokens": 5}',
            "Invalid field: model must be a string",
        ),
        (
            "/v1/messages",
            json.dumps({"model": OPENAI_MODEL, "messages": "hi", "max_tokens": 5}).encode(),
            "Invalid field: messages must be an array",
        ),
        (
            "/v1/messages",
            json.dumps(
                {
                    "model": OPENAI_MODEL,
                    "messages": [{"role": "user", "content": "hi"}, 1],
                    "max_tokens": 5,
                }
            ).encode(),
            "Invalid field: messages[1] must be an object",
        ),
        (
            "/v1/messages",
            json.dumps(
                {
                    "model": OPENAI_MODEL,
                    "messages": [{"role": "user", "content": "hi"}],
                    "max_tokens": 5,
                    "metadata": "user-1",
                }
            ).encode(),
            "Invalid field: metadata must be an object",
        ),
        ("/v1/messages/count_tokens", b"{not json", "Invalid JSON in request body"),
        ("/v1/messages/count_tokens", b"[]", "Request body must be a JSON object"),
        (
            "/v1/messages/count_tokens",
            json.dumps({"model": NATIVE_MODEL}).encode(),
            "Missing required field: messages",
        ),
        (
            "/v1/messages/count_tokens",
            b'{"model": ["a"], "messages": []}',
            "Invalid field: model must be a string",
        ),
        (
            "/v1/messages/count_tokens",
            json.dumps({"model": OPENAI_MODEL, "messages": 1}).encode(),
            "Invalid field: messages must be an array",
        ),
        (
            "/v1/messages/count_tokens",
            json.dumps({"model": OPENAI_MODEL, "messages": [], "metadata": "user-1"}).encode(),
            "Invalid field: metadata must be an object",
        ),
        (
            "/v1/messages/count_tokens",
            json.dumps({"model": OPENAI_MODEL, "messages": [], "tools": ["lookup"]}).encode(),
            "Invalid field: tools[0] must be an object",
        ),
        (
            "/v1/messages",
            json.dumps(
                {
                    "model": OPENAI_MODEL,
                    "messages": [{"role": "user", "content": "hi"}] * (MAX_MESSAGES + 1),
                    "max_tokens": 5,
                }
            ).encode(),
            f"Too many messages: {MAX_MESSAGES + 1}, at most {MAX_MESSAGES}",
        ),
        (
            "/v1/messages/count_tokens",
            json.dumps(
                {
                    "model": OPENAI_MODEL,
                    "messages": [{"role": "user", "content": "hi"}] * (MAX_MESSAGES + 1),
                }
            ).encode(),
            f"Too many messages: {MAX_MESSAGES + 1}, at most {MAX_MESSAGES}",
        ),
    ],
    ids=[
        "not-json",
        "no-model",
        "no-messages",
        "no-max-tokens",
        "not-an-object",
        "model-not-a-string",
        "messages-not-an-array",
        "message-not-an-object",
        "metadata-not-an-object",
        "count-not-json",
        "count-not-an-object",
        "count-no-messages",
        "count-model-not-a-string",
        "count-messages-not-an-array",
        "count-metadata-not-an-object",
        "count-tool-not-an-object",
        "too-many-messages",
        "count-too-many-messages",
    ],
)
async def test_a_malformed_request_gets_an_anthropic_400(
    anthropic_test_client, path, content, message
):
    r = await anthropic_test_client.post(
        path, content=content, headers={**_auth(), "content-type": "application/json"}
    )

    assert r.status_code == 400
    assert r.json() == {
        "type": "error",
        "error": {"type": "invalid_request_error", "message": message},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/messages", "/v1/messages/count_tokens"])
async def test_a_body_of_too_many_values_gets_an_anthropic_413_before_it_is_decoded(
    anthropic_test_client, monkeypatch, path
):
    """Counted on the bytes, so it is refused before any of the 400s above can be found."""
    decoded = record_decodes(monkeypatch)
    raw = with_too_many_values({"model": OPENAI_MODEL})
    r = await anthropic_test_client.post(
        path, content=raw, headers={**_auth(), "content-type": "application/json"}
    )

    assert r.status_code == 413
    assert r.json() == {
        "type": "error",
        "error": {
            "type": "request_too_large",
            "message": request_limits.body_values_problem(raw),
        },
    }
    assert r.json()["error"]["message"].endswith(f". {request_limits.VALUES_ADVICE}.")
    assert decoded == []


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/messages", "/v1/messages/count_tokens"])
async def test_a_tool_input_sent_as_text_of_too_many_values_gets_an_anthropic_413(
    anthropic_test_client, path
):
    """One string of the body, and JSON that the translation to a chat request decodes."""
    use = {"type": "tool_use", "id": "t", "name": "f", "input": text_of_too_many_values()}
    messages = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": [use]}]
    body = {"model": OPENAI_MODEL, "max_tokens": 5, "messages": messages}

    r = await anthropic_test_client.post(path, json=body, headers=_auth())

    assert r.status_code == 413
    error = r.json()["error"]
    assert error["type"] == "request_too_large"
    assert error["message"].startswith("The JSON text of the request's tool calls holds too many")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "message", "stream"),
    [
        ({"temperature": "0.5"}, "Invalid field: temperature must be a number", False),
        ({"max_tokens": "100"}, "Invalid field: max_tokens must be a number", False),
        ({"tools": {"name": "lookup"}}, "Invalid field: tools must be an array", True),
        ({"tools": ["lookup"]}, "Invalid field: tools[0] must be an object", False),
    ],
    ids=["temperature", "max-tokens", "tools-not-an-array", "tool-not-an-object"],
)
async def test_a_wrongly_typed_field_is_a_400_and_never_charged_to_the_endpoint(
    anthropic_test_client, anthropic_compat_router, field, message, stream
):
    """The adapter clamps these with min()/max() and reads each tool as an object.

    A value of another JSON type raised TypeError there, after the endpoint's
    dispatch claim: a 502 for the client's mistake, counted by the circuit
    breaker, so three such requests from one caller opened the endpoint for
    every user of the model.
    """
    from routing.endpoints import endpoint_id_for_adapter

    adapter = anthropic_compat_router.routes[OPENAI_MODEL].adapters[0][0]
    endpoint_id = endpoint_id_for_adapter(adapter)
    body = {
        "model": OPENAI_MODEL,
        "max_tokens": 5,
        "stream": stream,
        "messages": [{"role": "user", "content": "hi"}],
        **field,
    }

    for _ in range(3):
        r = await anthropic_test_client.post(
            "/v1/messages",
            content=json.dumps(body).encode(),
            headers={**_auth(), "content-type": "application/json"},
        )
        assert r.status_code == 400
        assert r.json() == {
            "type": "error",
            "error": {"type": "invalid_request_error", "message": message},
        }

    assert anthropic_compat_router.endpoint_health_registry.allow_request(endpoint_id)


_PDF = {
    "type": "document",
    "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0="},
}
_FILE_IMAGE = {"type": "image", "source": {"type": "file", "file_id": "file_abc"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("block", [_PDF, _FILE_IMAGE], ids=["pdf", "image-from-a-file"])
@pytest.mark.parametrize(
    ("path", "stream"),
    [
        ("/v1/messages", False),
        ("/v1/messages", True),
        ("/v1/messages/count_tokens", False),
    ],
    ids=["json", "stream", "count-tokens"],
)
async def test_media_a_translated_route_cannot_be_sent_is_refused(
    anthropic_test_client, anthropic_compat_router, monkeypatch, path, stream, block
):
    """An OpenAI-compatible route dropped it and answered as if it had never been sent.

    Refused before dispatch, so a streamed request gets a 400 as well, and a
    native route still gets the block as it is.
    """
    sent = record_upstream(monkeypatch)
    translated = anthropic_compat_router.routes[OPENAI_MODEL].adapters[0][0]
    translated.config.input_modalities = ["text", "image"]
    body = {
        "model": OPENAI_MODEL,
        "max_tokens": 5,
        "stream": stream,
        "messages": [{"role": "user", "content": [block, {"type": "text", "text": "Sum it up"}]}],
    }

    refused = await anthropic_test_client.post(path, json=body, headers=_auth())
    native = await anthropic_test_client.post(
        path, json={**body, "model": NATIVE_MODEL}, headers=_auth()
    )

    assert refused.status_code == 400
    assert refused.json() == {
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "message": (
                "Model 'glm-4.7' cannot read a document from a PDF, URL or file source, or an "
                "image from a file source: send the document's text, or the image as base64 or "
                "a URL"
            ),
        },
    }
    assert native.status_code == 200
    if path == "/v1/messages":
        (request,) = sent
        assert request["json"]["messages"] == body["messages"]


@pytest.mark.asyncio
async def test_a_text_only_model_refuses_an_image_from_a_file_as_any_image(
    anthropic_test_client, monkeypatch
):
    """Sending it as base64, which the file refusal asks for, would not help."""
    sent = record_upstream(monkeypatch)
    body = {
        "model": OPENAI_MODEL,
        "max_tokens": 5,
        "messages": [{"role": "user", "content": [_FILE_IMAGE]}],
    }

    r = await anthropic_test_client.post("/v1/messages", json=body, headers=_auth())

    assert r.status_code == 400
    assert r.json()["error"]["message"] == "Model 'glm-4.7' does not support image input"
    assert sent == []


def _nested(depth: int) -> list:
    return json.loads("[" * depth + "]" * depth)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [NATIVE_MODEL, OPENAI_MODEL])
@pytest.mark.parametrize(
    ("nest", "depth"),
    [
        (
            lambda body, nested: body["messages"][0].update(
                content=[{"type": "text", "text": "hi", "x": nested}]
            ),
            MAX_JSON_DEPTH,
        ),
        (lambda body, nested: body.update(pad=nested), 5_000),
    ],
    ids=["content-block-at-the-limit", "unknown-field"],
)
async def test_a_body_nested_too_deeply_to_copy_is_a_400_not_a_500(
    anthropic_test_client, model, depth, nest
):
    body = {"model": model, "max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]}
    nest(body, _nested(depth))

    r = await anthropic_test_client.post(
        "/v1/messages",
        content=json.dumps(body).encode(),
        headers={**_auth(), "content-type": "application/json"},
    )

    assert r.status_code == 400
    assert r.json() == {
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "message": "Request body is nested too deeply",
        },
    }


_DECODED = (
    '{"model": "m", "max_tokens": 5, "stream": true, "stop_sequences": null,'
    ' "metadata": {"user_id": "u"}, "temperature": 0.5,'
    ' "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]}'
)


def test_a_copy_shares_the_text_of_a_body():
    """A snapshot costs a body's objects and arrays, not its text.

    A held stream keeps its snapshot for as long as it runs: a copy of every
    string would keep a body of one long text twice.
    """
    body = json.loads(_DECODED)
    body["system"] = "x" * 100_000 + "\U0001f600"

    copied = amod._copy_of(body)

    assert copied["system"] is body["system"]
    text = body["messages"][0]["content"][0]["text"]
    assert copied["messages"][0]["content"][0]["text"] is text
    assert copied["messages"][0]["content"][0] is not body["messages"][0]["content"][0]


def test_a_body_nested_past_the_batch_depth_limit_is_not_copied():
    """The online path refuses what a batch item may not hold, before the recursion limit."""
    at_limit = {"pad": _nested(MAX_JSON_DEPTH - 1)}  # the body itself is the first level
    past_it = {"pad": _nested(MAX_JSON_DEPTH)}

    assert amod._copy_of(at_limit) == at_limit
    assert amod._copy_of(past_it) is None


def test_a_copy_sets_off_no_collection_and_leaves_the_collector_as_it_was():
    """Its containers set off a collection every few hundred, which could free none of them."""
    body = {"pad": [[0] for _ in range(50_000)]}
    started: list[int] = []

    def watch(phase: str, info: dict[str, Any]) -> None:
        if phase == "start":
            started.append(info["generation"])

    was_enabled = gc.isenabled()
    gc.enable()
    try:
        gc.callbacks.append(watch)
        try:
            copied = amod._copy_of(body)
        finally:
            gc.callbacks.remove(watch)
        assert gc.isenabled()
        with pytest.raises(TypeError):
            amod._copy_of([0])  # type: ignore[arg-type]
        assert gc.isenabled()
        gc.disable()
        assert amod._copy_of(body) == body
        assert not gc.isenabled()
    finally:
        if was_enabled:
            gc.enable()
        else:
            gc.disable()

    assert copied == body
    assert started == []


# --- gateway-side refusals --------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_free_upstream_slot_is_a_429_with_a_one_second_retry(
    anthropic_test_client, monkeypatch
):
    async def saturated(self, body, **kwargs):
        raise UpstreamSaturated("no slot")

    monkeypatch.setattr(AnthropicAdapter, "messages", saturated)

    r = await anthropic_test_client.post(
        "/v1/messages",
        json={
            "model": NATIVE_MODEL,
            "max_tokens": 5,
            "messages": [{"role": "user", "content": "hi"}],
        },
        headers=_auth(),
    )

    assert r.status_code == 429
    assert r.headers["retry-after"] == "1"
    assert r.json()["error"]["type"] == "rate_limit_error"
    assert "no slot" not in r.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refusal",
    [KeyPoolExhausted("all keys muted"), UpstreamSaturated("no slot")],
    ids=["keys-muted", "no-slot"],
)
async def test_a_streaming_refusal_ends_in_a_rate_limit_error_event(
    anthropic_test_client, monkeypatch, refusal
):
    captured: dict = {}

    async def refused(self, body, **kwargs):
        raise refusal
        yield b""  # an async generator, like the real one

    monkeypatch.setattr(AnthropicAdapter, "stream_messages", refused)
    monkeypatch.setattr(
        messages_settlement, "_schedule_log_store_task", lambda **kw: captured.update(kw)
    )

    body = {
        "model": NATIVE_MODEL,
        "max_tokens": 5,
        "stream": True,
        "messages": [{"role": "user", "content": "hi"}],
    }
    async with anthropic_test_client.stream(
        "POST", "/v1/messages", json=body, headers=_auth()
    ) as r:
        text = b"".join([chunk async for chunk in r.aiter_bytes()]).decode()

    assert "event: error" in text
    error_line = next(
        line for line in text.splitlines() if line.startswith('data: {"type": "error"')
    )
    error = json.loads(error_line[len("data: ") :])["error"]
    assert error["type"] == "rate_limit_error"
    assert str(refusal) not in error["message"]  # the operator cause stays in the log
    assert captured["status_code"] == 429
    assert str(refusal) in captured["operator_error"]
