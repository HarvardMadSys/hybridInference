"""OpenAI-to-Gemini request conversion: messages, schemas, sampling and tool choice.

Gemini 400s on what OpenAI accepts (an array schema without ``items``, an empty
text part, a functionResponse that names no prior call), and some OpenAI
settings have no field of the same name. Most of these conversions had no test.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.adapters.base import ModelConfig
from serving.adapters.gemini import GeminiAdapter
from serving.protocols.request_limits import MAX_BODY_VALUES


@pytest.fixture
def adapter() -> GeminiAdapter:
    adapter = GeminiAdapter(
        ModelConfig(
            id="gemini-test",
            name="Gemini Test",
            provider="gemini",
            base_url="https://mock",
            api_key="test-key",
        )
    )
    adapter.http = MagicMock()
    return adapter


# --- messages --------------------------------------------------------------------


def test_text_is_flattened_and_empty_parts_are_dropped(adapter):
    body = adapter._convert_messages_to_gemini(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "look"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}},
                    "and this",
                    {"type": "text", "text": ""},
                ],
            },
            {"role": "user", "content": ""},  # an empty turn would 400
            {"role": "assistant", "content": None},
            {"role": "user", "content": {"text": "a mapping"}},
            {"role": "user", "content": {"no": "text field"}},
        ]
    )

    assert body["contents"] == [
        {
            "role": "user",
            "parts": [
                {"text": "look"},
                {"inlineData": {"mimeType": "image/png", "data": "AA"}},
                {"text": "and this"},
            ],
        },
        {"role": "user", "parts": [{"text": "a mapping"}]},
        {"role": "user", "parts": [{"text": '{"no": "text field"}'}]},
    ]
    assert "systemInstruction" not in body


def test_every_system_message_is_kept(adapter):
    """A later system message must not silently replace an earlier one."""
    body = adapter._convert_messages_to_gemini(
        [
            {"role": "system", "content": "You are terse."},
            {"role": "user", "content": "hi"},
            {"role": "system", "content": [{"type": "text", "text": "Answer in French."}]},
        ]
    )

    assert body["systemInstruction"] == {
        "role": "system",
        "parts": [{"text": "You are terse.\n\nAnswer in French."}],
    }


@pytest.mark.parametrize(
    ("content", "response"),
    [
        ('{"temp": 18}', {"temp": 18}),
        ({"temp": 18}, {"temp": 18}),
        ("18 degrees", {"output": "18 degrees"}),
        (None, {}),
        # FunctionResponse.response is a Struct: an object, never an array or a scalar.
        ('[{"title": "a"}]', {"output": [{"title": "a"}]}),
        ("42", {"output": 42}),
        (
            [{"type": "text", "text": "18 "}, {"type": "text", "text": "degrees"}],
            {"output": "18 degrees"},
        ),
    ],
    ids=[
        "json-text",
        "object",
        "plain-text",
        "none",
        "json-array",
        "json-number",
        "content-parts",
    ],
)
def test_a_tool_result_becomes_a_function_response(adapter, content, response):
    body = adapter._convert_messages_to_gemini(
        [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "weather", "arguments": "{bad"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": content},
        ]
    )

    assert body["contents"][0]["parts"] == [{"functionCall": {"name": "weather", "args": {}}}]
    assert body["contents"][1] == {
        "role": "user",
        "parts": [{"functionResponse": {"name": "weather", "response": response}}],
    }


def test_tool_results_of_too_many_values_stay_text(adapter):
    """Together the results decode into no more values than a request body may hold.

    What is past that is sent as its text, like a result that is not JSON.
    """
    rows = [0] * (MAX_BODY_VALUES // 5)  # each counts two: two fifths of the bound
    results = [json.dumps({"rows": rows})] * 3 + ['{"temp": 18}']
    body = adapter._convert_messages_to_gemini(
        [{"role": "tool", "name": "read", "content": text} for text in results]
    )

    sent = [part["functionResponse"]["response"] for part in body["contents"][0]["parts"]]
    assert sent == [{"rows": rows}, {"rows": rows}, {"output": results[2]}, {"temp": 18}]


def test_the_results_of_parallel_calls_answer_their_turn_together(adapter):
    """Gemini wants one function response per call of a turn, in one content.

    Each result was sent as a content of its own, so after any turn with two
    calls Gemini refused the request, and every later turn replaying it.
    """
    calls = [
        {"id": f"c{n}", "type": "function", "function": {"name": name, "arguments": "{}"}}
        for n, name in ((1, "weather"), (2, "time"))
    ]
    body = adapter._convert_messages_to_gemini(
        [
            {"role": "user", "content": "weather and time?"},
            {"role": "assistant", "content": None, "tool_calls": calls},
            {"role": "tool", "tool_call_id": "c1", "content": '{"temp": 18}'},
            {"role": "tool", "tool_call_id": "c2", "content": '{"time": "noon"}'},
            {"role": "user", "content": "thanks"},
        ]
    )

    assert [content["role"] for content in body["contents"]] == ["user", "model", "user", "user"]
    assert body["contents"][2]["parts"] == [
        {"functionResponse": {"name": "weather", "response": {"temp": 18}}},
        {"functionResponse": {"name": "time", "response": {"time": "noon"}}},
    ]
    # A user message after the results stays a turn of its own.
    assert body["contents"][3] == {"role": "user", "parts": [{"text": "thanks"}]}


# --- tools -------------------------------------------------------------------------


def test_tools_become_one_set_of_function_declarations(adapter):
    tools = adapter._convert_tools(
        [
            {
                "type": "function",
                "function": {
                    "name": "search",
                    "description": "find things",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "minLength": 1},
                            "tags": {"type": "array"},  # no items: Gemini would 400
                            "limit": {"type": ["integer", "null"], "maximum": 50, "default": 10},
                            "mode": {"type": "string", "enum": ["fast", "deep"]},
                            "filter": {
                                "type": "object",
                                "properties": {
                                    "ids": {"type": "array", "items": {"type": "integer"}}
                                },
                                "required": ["ids"],
                            },
                        },
                        "required": ["query"],
                    },
                },
            },
            {"type": "function", "function": {"name": "ping"}},
            {"type": "function", "function": {"description": "nameless"}},
            {"type": "retrieval"},
        ]
    )

    [group] = tools
    search, ping = group["functionDeclarations"]
    assert ping == {"name": "ping", "description": ""}
    props = search["parameters"]["properties"]
    assert search["parameters"]["required"] == ["query"]
    assert props["query"] == {"type": "string", "minLength": 1}
    assert props["tags"] == {"type": "array", "items": {"type": "string"}}
    assert props["limit"] == {"type": "integer", "maximum": 50, "default": 10}
    assert props["mode"] == {"type": "string", "enum": ["fast", "deep"]}
    assert props["filter"] == {
        "type": "object",
        "properties": {"ids": {"type": "array", "items": {"type": "integer"}}},
        "required": ["ids"],
    }
    assert adapter._convert_tools([{"type": "retrieval"}]) == []


def _declared(adapter, parameters: dict[str, Any]) -> dict[str, Any]:
    [group] = adapter._convert_tools(
        [{"type": "function", "function": {"name": "f", "parameters": parameters}}]
    )
    return group["functionDeclarations"][0]["parameters"]


def test_optional_and_nested_parameters_keep_their_types(adapter):
    """Pydantic writes an optional as ``anyOf`` with null and a nested model as a ``$ref``.

    Each was declared as a string, so the model sent strings and the client's
    validation of the call failed.
    """
    declared = _declared(
        adapter,
        {
            "type": "object",
            "$defs": {
                "Filter": {
                    "type": "object",
                    "description": "What to keep.",
                    "properties": {
                        "year": {"type": "integer"},
                        "sort": {"$ref": "#/$defs/Sort"},
                    },
                    "required": ["year"],
                },
                "Sort": {"type": "string", "enum": ["asc", "desc"]},
                "a/b~c": {"type": "boolean"},
            },
            "properties": {
                "limit": {
                    "anyOf": [{"type": "integer", "maximum": 50}, {"type": "null"}],
                    "default": 10,
                    "description": "How many.",
                },
                "tags": {
                    "oneOf": [{"type": "null"}, {"type": "array", "items": {"type": "string"}}]
                },
                "filter": {"$ref": "#/$defs/Filter"},
                "other": {
                    "anyOf": [{"$ref": "#/$defs/Filter"}, {"type": "null"}],
                    "description": "What to drop.",
                },
                "filters": {"type": "array", "items": {"$ref": "#/$defs/Filter"}},
                "escaped": {"$ref": "#/$defs/a~1b~0c"},
                "missing": {"$ref": "#/$defs/Nowhere"},
                "remote": {"$ref": "https://example.com/schema.json"},
                "anything": {},
            },
            "required": ["filter"],
        },
    )

    filter_ = {
        "type": "object",
        "description": "What to keep.",
        "properties": {
            "year": {"type": "integer"},
            "sort": {"type": "string", "enum": ["asc", "desc"]},
        },
        "required": ["year"],
    }
    assert declared == {
        "type": "object",
        "properties": {
            "limit": {
                "type": "integer",
                "maximum": 50,
                "default": 10,
                "description": "How many.",
            },
            "tags": {"type": "array", "items": {"type": "string"}},
            "filter": filter_,
            "other": {**filter_, "description": "What to drop."},
            "filters": {"type": "array", "items": filter_},
            "escaped": {"type": "boolean"},
            "missing": {"type": "string"},
            "remote": {"type": "string"},
            "anything": {"type": "string"},
        },
        "required": ["filter"],
    }


def test_a_schema_that_refers_to_itself_stops_there(adapter):
    node = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "children": {"type": "array", "items": {"$ref": "#/$defs/Node"}},
        },
    }

    declared = _declared(adapter, {"$ref": "#/$defs/Node", "$defs": {"Node": node}})
    loop = _declared(
        adapter,
        {
            "type": "object",
            "$defs": {"A": {"$ref": "#/$defs/B"}, "B": {"anyOf": [{"$ref": "#/$defs/A"}]}},
            "properties": {"a": {"$ref": "#/$defs/A"}},
        },
    )

    assert declared == {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "children": {"type": "array", "items": {"type": "string"}},
        },
    }
    assert loop["properties"] == {"a": {"type": "string"}}


@pytest.mark.parametrize(("depth", "width"), [(60, 2), (3, 400)], ids=["deep", "wide"])
def test_nested_refs_cannot_multiply_a_small_request(adapter, depth, width):
    """Each definition names the next ``width`` times: ``width ** depth`` copies in full."""
    defs: dict[str, Any] = {
        f"D{n}": {
            "type": "object",
            "properties": {f"p{i}": {"$ref": f"#/$defs/D{n + 1}"} for i in range(width)},
        }
        for n in range(depth)
    }
    defs[f"D{depth}"] = {
        "type": "object",
        "description": "x" * 1_000,
        "properties": {"value": {"type": "string"}},
    }

    declared = _declared(adapter, {"$ref": "#/$defs/D0", "$defs": defs})

    assert declared["properties"]["p0"]["type"] == "object"
    sent = json.dumps(declared)
    assert len(sent) < 5_000_000
    assert '"properties": {}' not in sent


def test_keywords_gemini_has_no_field_for_are_left_out(adapter):
    """Its ``enum`` is a list of strings and it has no ``uniqueItems``: it refuses either."""
    declared = _declared(
        adapter,
        {
            "type": "object",
            "properties": {
                "level": {"anyOf": [{"type": "integer", "enum": [1, 2]}, {"type": "null"}]},
                "ids": {"type": "array", "items": {"type": "integer"}, "uniqueItems": True},
            },
        },
    )

    assert declared["properties"] == {
        "level": {"type": "integer"},
        "ids": {"type": "array", "items": {"type": "integer"}},
    }


# --- sampling and tool choice --------------------------------------------------------


def test_sampling_parameters_map_to_generation_config(adapter):
    assert adapter._apply_generation_config(
        {
            "max_tokens": 64,
            "temperature": 0.2,
            "top_p": 0.9,
            "top_k": "40",
            "stop": "END",
            "response_format": {"type": "json_object"},
        }
    ) == {
        "maxOutputTokens": 64,
        "temperature": 0.2,
        "topP": 0.9,
        "topK": 40,
        "stopSequences": ["END"],
        "responseMimeType": "application/json",
    }
    assert adapter._apply_generation_config({"top_k": 0, "stop": ["a", "b"]}) == {
        "stopSequences": ["a", "b"]
    }
    assert adapter._apply_generation_config({"top_k": "many"}) == {}


@pytest.mark.parametrize("name", ["max_tokens", "max_completion_tokens"])
def test_the_output_limit_is_capped_at_the_routes(adapter, name):
    adapter.config.max_output_length = 8192

    assert adapter._apply_generation_config({name: 100_000}) == {"maxOutputTokens": 8192}
    assert adapter._apply_generation_config({name: 100}) == {"maxOutputTokens": 100}


@pytest.mark.parametrize(
    ("choice", "config"),
    [
        (None, {}),
        ("auto", {}),
        ("none", {"toolConfig": {"functionCallingConfig": {"mode": "NONE"}}}),
        # OpenAI's "required" means a tool must be called: Gemini's ANY, not AUTO.
        ("required", {"toolConfig": {"functionCallingConfig": {"mode": "ANY"}}}),
        (
            {"type": "function", "function": {"name": "search"}},
            {
                "toolConfig": {
                    "functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["search"]}
                }
            },
        ),
        ({"type": "function", "function": {}}, {}),
    ],
    ids=["unset", "auto", "none", "required", "named", "unnamed"],
)
def test_tool_choice_maps_to_tool_config(adapter, choice, config):
    params: dict[str, Any] = {"tool_choice": choice} if choice is not None else {}

    assert adapter._apply_tool_config(params) == config


# --- structured output ------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False], ids=["stream", "chat"])
async def test_a_json_schema_is_described_in_the_prompt(adapter, stream):
    schema = {"type": "object", "properties": {"city": {"type": "string"}}}
    wanted = {"type": "json_schema", "json_schema": {"name": "c", "schema": schema}}
    reply = {"candidates": [{"content": {"parts": [{"text": "{}"}]}, "finishReason": "STOP"}]}
    adapter.http.json_post = AsyncMock(return_value=reply)
    sent: dict[str, Any] = {}

    async def stream_post(url, **kw):
        sent.update(kw["json"])
        yield f"data: {json.dumps(reply)}"

    adapter.http.stream_post = stream_post
    messages = [{"role": "user", "content": "where?"}]

    if stream:
        async for _ in adapter.stream_chat_completion(messages, response_format=wanted):
            pass
    else:
        await adapter.chat_completion(messages, response_format=wanted)
        sent.update(adapter.http.json_post.call_args.kwargs["json"])

    text = sent["contents"][-1]["parts"][0]["text"]
    assert text.startswith("where?")
    assert json.dumps(schema, separators=(",", ":")) in text


# --- images -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "part"),
    [
        (
            "data:image/png;base64,AAAA",
            {"inlineData": {"mimeType": "image/png", "data": "AAAA"}},
        ),
        (
            "data:image/png;base64,iVBO%2BA%3D%3D",
            {"inlineData": {"mimeType": "image/png", "data": "iVBO+A=="}},
        ),
        (
            "data:image/png;base64,iVBO+A==",
            {"inlineData": {"mimeType": "image/png", "data": "iVBO+A=="}},
        ),
        ("data:image/jpg,%01%02", {"inlineData": {"mimeType": "image/jpeg", "data": "AQI="}}),
        (
            "https://example.com/cat.png",
            {"text": "[Image not attached: only a data: URL can be sent to this model]"},
        ),
    ],
    ids=["base64", "encoded-base64", "base64-with-plus", "percent-encoded", "remote"],
)
def test_an_image_stays_where_it_stands_in_the_user_turn(adapter, url, part):
    content = [
        {"type": "text", "text": "before"},
        {"type": "image_url", "image_url": {"url": url}},
        {"type": "text", "text": "after"},
    ]

    body = adapter._convert_messages_to_gemini([{"role": "user", "content": content}])

    assert body["contents"] == [
        {"role": "user", "parts": [{"text": "before"}, part, {"text": "after"}]}
    ]


@pytest.mark.parametrize("url", ["", "data:image/png;base64,", "data:image/png,"])
def test_an_image_without_data_is_left_out(adapter, url):
    content = [
        {"type": "text", "text": "before"},
        {"type": "image_url", "image_url": {"url": url}},
    ]

    body = adapter._convert_messages_to_gemini([{"role": "user", "content": content}])

    assert body["contents"] == [{"role": "user", "parts": [{"text": "before"}]}]
