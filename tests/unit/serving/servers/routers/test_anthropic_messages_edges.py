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
from typing import Any

import pytest

from serving.adapters.anthropic import AnthropicAdapter
from serving.adapters.key_pool import KeyPoolExhausted
from serving.adapters.upstream_limiter import UpstreamSaturated
from serving.batch.admission import MAX_JSON_DEPTH
from serving.protocols import request_limits
from serving.protocols.request_limits import MAX_MESSAGES
from serving.servers.routers import anthropic_messages as amod
from tests.fixtures.request_bodies import record_decodes, with_too_many_values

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


def test_a_tool_call_cut_off_mid_arguments_still_counts_as_output():
    """A client that leaves mid tool call must not log ~0 output tokens."""
    acc = _feed(
        [
            _start(),
            _block(0, {"type": "tool_use", "id": "toolu_1", "name": "write_file"}),
            _delta(0, {"type": "input_json_delta", "partial_json": '{"path": "a.py", "body": "'}),
            _delta(0, {"type": "input_json_delta", "partial_json": "x = 1\\n" * 200}),
        ]
    )

    final = amod._finalize_response_acc(acc)

    [block] = final["content"]
    assert isinstance(block["input"], str) and block["input"].startswith('{"path": "a.py"')
    assert "_partial_json" not in block
    usage, estimated = amod._resolve_stream_usage({}, final, None)
    assert estimated is True
    assert usage["input_tokens"] == 12  # seen on message_start
    assert usage["output_tokens"] > 100


def test_a_tool_call_with_no_arguments_finalizes_to_an_empty_object():
    acc = _feed(
        [
            _start(),
            _block(0, {"type": "tool_use", "id": "toolu_1", "name": "now"}),
            ("content_block_stop", {"index": 0}),
        ]
    )

    assert acc["content"] == [{"type": "tool_use", "id": "toolu_1", "name": "now", "input": {}}]
    # The call is the answer: generated output, though it has no arguments.
    assert amod._accumulated_output_text(acc) == "now"
    assert amod._relayed_output(acc) is True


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


# --- the SSE splitter -------------------------------------------------------------------


def test_crlf_and_lf_separated_events_are_both_split():
    events, leftover = amod._parse_sse_chunk(
        b"",
        b'event: message_start\r\ndata: {"a": 1}\r\n\r\n'
        b"\n\n"  # an empty block between events
        b'event: ping\ndata: {"b": 2}\n\n'
        b"event: content_block_delta\ndata: one\ndata: two\n\n"
        b"event: partial\ndata: {",
    )

    assert events == [
        ("message_start", '{"a": 1}'),
        ("ping", '{"b": 2}'),
        ("content_block_delta", "one\ntwo"),
    ]
    assert leftover == b"event: partial\ndata: {"


def test_crlf_only_events_are_split():
    events, leftover = amod._parse_sse_chunk(
        b"",
        b'event: message_start\r\ndata: {"a": 1}\r\n\r\nevent: ping\r\ndata: {}\r\n\r\nevent: x',
    )

    assert events == [("message_start", '{"a": 1}'), ("ping", "{}")]
    assert leftover == b"event: x"


@pytest.mark.parametrize("separator", [chr(0x2028), chr(0x2029), chr(0x85)])
def test_unicode_line_separators_inside_data_do_not_split_the_line(separator):
    # Only CR, LF and CRLF end an SSE line; JSON carries these raw inside strings.
    data = json.dumps({"delta": {"text": f"a{separator}b"}}, ensure_ascii=False)

    events, _ = amod._parse_sse_chunk(b"", f"event: content_block_delta\ndata: {data}\n\n".encode())

    assert events == [("content_block_delta", data)]


def test_a_stream_that_never_separates_its_events_is_not_buffered_forever():
    events, leftover = amod._parse_sse_chunk(b"", b"data: " + b"x" * (amod._SSE_LEFTOVER_CAP + 1))

    assert events == []
    assert leftover == b""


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
        (
            "/v1/messages",
            json.dumps({"model": NATIVE_MODEL, "messages": [], "max_tokens": None}).encode(),
            "Missing required field: max_tokens",
        ),
        ("/v1/messages", b"[]", "Request body must be a JSON object"),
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
        "null-max-tokens",
        "not-an-object",
        "messages-not-an-array",
        "message-not-an-object",
        "metadata-not-an-object",
        "count-not-json",
        "count-not-an-object",
        "count-no-messages",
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
    r = await anthropic_test_client.post(
        path,
        content=with_too_many_values({"model": OPENAI_MODEL}),
        headers={**_auth(), "content-type": "application/json"},
    )

    assert r.status_code == 413
    assert r.json() == {
        "type": "error",
        "error": {
            "type": "request_too_large",
            "message": "Request body holds too many JSON values: "
            f"more than {request_limits.MAX_BODY_VALUES}. {request_limits.VALUES_ADVICE}.",
        },
    }
    assert decoded == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("field", "message"),
    [
        ({"temperature": "0.5"}, "Invalid field: temperature must be a number"),
        ({"top_p": [1]}, "Invalid field: top_p must be a number"),
        ({"max_tokens": "100"}, "Invalid field: max_tokens must be a number"),
        ({"tools": {"name": "lookup"}}, "Invalid field: tools must be an array"),
        ({"tools": ["lookup"]}, "Invalid field: tools[0] must be an object"),
    ],
    ids=["temperature", "top-p", "max-tokens", "tools-not-an-array", "tool-not-an-object"],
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


def _nested(depth: int) -> list:
    return json.loads("[" * depth + "]" * depth)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [NATIVE_MODEL, OPENAI_MODEL])
@pytest.mark.parametrize("depth", [MAX_JSON_DEPTH, 600, 5_000])
@pytest.mark.parametrize(
    "nest",
    [
        lambda body, nested: body.update(metadata={"user_id": "u", "x": nested}),
        lambda body, nested: body["messages"][0].update(
            content=[{"type": "text", "text": "hi", "x": nested}]
        ),
        lambda body, nested: body.update(pad=nested),
    ],
    ids=["metadata", "content-block", "unknown-field"],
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


def test_a_copy_of_a_body_is_equal_to_it_and_shares_no_object_or_array_with_it():
    body = json.loads(_DECODED)

    copied = amod._copy_of(body)

    assert copied == body
    copied["messages"][0]["content"][0]["text"] = "changed"
    copied["messages"][0]["content"].append({"type": "text", "text": "more"})
    copied["metadata"]["user_id"] = "v"
    del copied["temperature"]
    assert body == json.loads(_DECODED)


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


def test_a_value_json_does_not_decode_to_is_still_copied():
    """What is neither an object nor an array is shared, whatever its type."""

    class Tag(str):
        pass

    body = {"model": Tag("m"), "messages": [{"role": "user", "content": "hi"}]}

    copied = amod._copy_of(body)

    assert copied == body
    assert type(copied["model"]) is Tag
    assert copied["messages"] is not body["messages"]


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


@pytest.mark.asyncio
async def test_count_tokens_charges_for_tool_schemas(anthropic_test_client):
    body = {"model": OPENAI_MODEL, "messages": [{"role": "user", "content": "hi"}]}
    tools = [
        {
            "name": f"tool_{i}",
            "description": "a reasonably long description of what this tool does " * 3,
            "input_schema": {"type": "object", "properties": {"q": {"type": "string"}}},
        }
        for i in range(5)
    ]

    plain = await anthropic_test_client.post(
        "/v1/messages/count_tokens", json=body, headers=_auth()
    )
    with_tools = await anthropic_test_client.post(
        "/v1/messages/count_tokens", json={**body, "tools": tools}, headers=_auth()
    )

    assert plain.status_code == with_tools.status_code == 200
    assert with_tools.json()["input_tokens"] > plain.json()["input_tokens"] + 100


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
    monkeypatch.setattr(amod, "_schedule_log_store_task", lambda store, **kw: captured.update(kw))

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
