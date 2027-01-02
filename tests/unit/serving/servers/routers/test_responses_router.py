"""End-to-end tests for the OpenAI Responses API router (``/v1/responses``).

Exercises the full delegation path through ``chat_completions`` with stub
adapters: request translation, response shaping, streaming SSE re-framing,
tools, and statefulness (``store`` / ``previous_response_id`` / GET / DELETE).
"""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest
import pytest_asyncio
from fastapi import FastAPI, Header, HTTPException
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.protocols.request_limits import MAX_BODY_VALUES, MAX_MESSAGES
from serving.servers.auth import verify_api_key
from serving.servers.concurrency import enforce_user_concurrency
from serving.servers.deps import AppServices
from serving.servers.middleware.error import install_error_handlers
from serving.servers.routers import responses
from serving.stream import done_sentinel, make_final_usage_chunk
from tests.fixtures.playground import INTERNAL, _client, _Deployment

RESPONSES_TEST_API_KEY = "hyi-responses-test"
OTHER_USER_API_KEY = "hyi-responses-other"
TEXT_MODEL = "glm-4.7"
TOOL_MODEL = "tool-model"


def _auth() -> dict[str, str]:
    return {"x-api-key": RESPONSES_TEST_API_KEY}


def _rc(messages: list[dict[str, Any]]) -> list[tuple[Any, Any]]:
    """(role, content) pairs — chat_completions adds None defaults via model_dump."""
    return [(m.get("role"), m.get("content")) for m in messages]


def _cfg(model_id: str) -> ModelConfig:
    return ModelConfig(
        id=model_id,
        name=model_id,
        provider="test",
        base_url="http://test",
        context_length=8192,
        max_output_length=4096,
        supports_tools=True,
        supported_params=["temperature", "top_p", "max_tokens", "tools", "tool_choice"],
        pricing={"prompt": "0", "completion": "0"},
    )


class TextAdapter(BaseAdapter):
    """Echoes the last captured request params; returns a fixed text reply."""

    last_params: dict[str, Any] = {}  # noqa: RUF012
    last_messages: list[dict[str, Any]] = []  # noqa: RUF012

    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        type(self).last_params = params
        type(self).last_messages = messages
        return {
            "id": "chatcmpl-x",
            "object": "chat.completion",
            "created": 1,
            "model": self.config.id,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "Hello there"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        }

    async def stream_chat_completion(self, messages: list[dict[str, Any]], **params):
        type(self).last_params = params
        type(self).last_messages = messages
        yield self.format_stream_chunk(model=self.config.id, content="Hello ")
        yield self.format_stream_chunk(model=self.config.id, content="there")
        yield make_final_usage_chunk(
            model=self.config.id, messages=messages, total_content="Hello there"
        )
        yield done_sentinel()


class ToolAdapter(BaseAdapter):
    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        return {
            "id": "chatcmpl-t",
            "object": "chat.completion",
            "created": 1,
            "model": self.config.id,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "get_weather", "arguments": '{"city":"sf"}'},
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
        }

    async def stream_chat_completion(self, messages: list[dict[str, Any]], **params):
        mid = self.config.id
        yield {
            "id": "t",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": mid,
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "get_weather", "arguments": ""},
                            }
                        ]
                    },
                    "finish_reason": None,
                }
            ],
        }
        yield {
            "id": "t",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": mid,
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": None,
                                "type": None,
                                "function": {"name": None, "arguments": "{}"},
                            }
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ],
        }
        yield make_final_usage_chunk(model=mid, messages=messages, total_content="")
        yield done_sentinel()


class _FakeResponseStore:
    """In-memory ResponseStore stand-in for router tests."""

    def __init__(self) -> None:
        self.data: dict[str, dict[str, Any]] = {}
        self.persist_enabled = True

    async def save(
        self,
        *,
        response_id: str,
        user_id: str,
        response: dict[str, Any],
        messages: list[dict[str, Any]],
        previous_response_id: str | None = None,
        model: str | None = None,
    ) -> None:
        self.data[response_id] = {
            "id": response_id,
            "user_id": user_id,
            "response": response,
            "messages": messages,
            "previous_response_id": previous_response_id,
            "model": model,
        }

    async def get(self, response_id: str) -> dict[str, Any] | None:
        return self.data.get(response_id)

    async def get_response(self, response_id: str, *, user_id: str) -> bytes | None:
        row = self.data.get(response_id)
        if not row or row["user_id"] != user_id:
            return None
        return json.dumps(row["response"]).encode()

    async def get_conversation(self, response_id: str, *, user_id: str) -> tuple[Any, int] | None:
        row = self.data.get(response_id)
        if not row or row["user_id"] != user_id:
            return None
        text = json.dumps(row["messages"])
        return text, row.get("messages_bytes", len(text.encode()))

    async def delete(self, response_id: str, *, user_id: str | None = None) -> bool:
        row = self.data.get(response_id)
        if not row or (user_id is not None and row["user_id"] != user_id):
            return False
        del self.data[response_id]
        return True


@pytest_asyncio.fixture
async def responses_store() -> _FakeResponseStore:
    return _FakeResponseStore()


@pytest_asyncio.fixture
async def responses_app(responses_store, mock_db_pools, mock_operational_store, mock_log_store):
    router = FixedRouter()
    router.register_route(TEXT_MODEL, [(TextAdapter(_cfg(TEXT_MODEL)), 1.0)])
    router.register_route(TOOL_MODEL, [(ToolAdapter(_cfg(TOOL_MODEL)), 1.0)])

    services = AppServices(
        router=router,
        db_pools=mock_db_pools,
        operational_store=mock_operational_store,
        log_store=mock_log_store,
        responses_store=responses_store,
        routing_manager=None,
    )

    app = FastAPI(title="Responses Compat Test App")
    app.state.services = services

    async def fake_verify(
        authorization: str | None = Header(None),
        x_api_key: str | None = Header(None, alias="X-API-Key"),
    ):
        token = None
        if authorization and authorization.startswith("Bearer "):
            token = authorization[len("Bearer ") :]
        elif x_api_key:
            token = x_api_key
        if token == OTHER_USER_API_KEY:
            return {"authenticated": True, "user_id": "other-user", "role": "internal"}
        if token != RESPONSES_TEST_API_KEY:
            raise HTTPException(status_code=401, detail="Invalid API key")
        return {"authenticated": True, "user_id": "test-user", "role": "internal"}

    app.dependency_overrides[verify_api_key] = fake_verify
    app.dependency_overrides[enforce_user_concurrency] = lambda: None

    install_error_handlers(app)
    app.include_router(responses.router)
    return app


@pytest_asyncio.fixture
async def responses_client(responses_app):
    transport = ASGITransport(app=responses_app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


# --- non-streaming ---------------------------------------------------------


@pytest.mark.asyncio
async def test_privacy_mode_store_disabled_not_persisted(responses_client, responses_store):
    """When the store has persistence disabled (privacy mode), nothing is saved
    and the echoed store flag is false."""
    responses_store.persist_enabled = False
    r = await responses_client.post(
        "/v1/responses",
        json={"model": TEXT_MODEL, "input": "hi"},
        headers=_auth(),
    )
    assert r.status_code == 200
    assert r.json()["store"] is False
    assert responses_store.data == {}


@pytest.mark.asyncio
async def test_tool_call_response(responses_client):
    r = await responses_client.post(
        "/v1/responses",
        json={
            "model": TOOL_MODEL,
            "input": "weather in sf?",
            "tools": [
                {"type": "function", "name": "get_weather", "parameters": {"type": "object"}}
            ],
        },
        headers=_auth(),
    )
    assert r.status_code == 200
    out = r.json()
    fc = out["output"][0]
    assert fc["type"] == "function_call"
    assert fc["name"] == "get_weather"
    assert fc["call_id"] == "call_1"
    assert fc["arguments"] == '{"city":"sf"}'


@pytest.mark.asyncio
async def test_missing_model_returns_400(responses_client):
    r = await responses_client.post("/v1/responses", json={"input": "hi"}, headers=_auth())
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_input_over_an_element_limit_returns_400_before_translation(responses_client):
    r = await responses_client.post(
        "/v1/responses",
        json={
            "model": TEXT_MODEL,
            "input": [{"role": "user", "content": "hi"}] * (MAX_MESSAGES + 1),
        },
        headers=_auth(),
    )
    assert r.status_code == 400
    assert r.json()["error"]["message"] == (
        f"Too many input items: {MAX_MESSAGES + 1}, at most {MAX_MESSAGES}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("part_type", ["input_file", "input_image"])
@pytest.mark.parametrize("field", ["content", "output"])
async def test_a_file_reference_is_refused_before_chat(
    responses_client, responses_store, field, part_type, stream
):
    parts = [
        {"type": "input_text", "text": "Describe this."},
        {"type": part_type, "file_id": "file-private"},
    ]
    if field == "content":
        items = [
            {"role": "user", "content": "Hello"},
            {"type": "message", "role": "user", "content": parts},
        ]
    else:
        items = [
            {"type": "function_call", "call_id": "c", "name": "read", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c", "output": parts},
        ]
    TextAdapter.last_messages = []
    r = await responses_client.post(
        "/v1/responses",
        json={"model": TEXT_MODEL, "input": items, "stream": stream},
        headers=_auth(),
    )

    assert r.status_code == 400
    error = r.json()["error"]
    assert (error["type"], error["code"]) == ("invalid_request_error", "unsupported_file_reference")
    assert f"input.1.{field}.1.file_id" in error["message"]
    assert part_type in error["message"]
    assert "file-private" not in r.text
    assert TextAdapter.last_messages == []
    assert responses_store.data == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "part",
    [
        {"type": "input_file", "filename": "a.pdf", "file_data": "data:application/pdf;base64,QQ"},
        {"type": "input_file", "file_url": "https://example.org/private.pdf"},
        {"type": "file", "file": {"filename": "a.pdf", "file_data": "QQ"}},
        {"type": "file", "file_id": "file-private"},
    ],
)
@pytest.mark.parametrize("field", ["content", "output"])
async def test_a_file_part_is_refused_before_chat(
    responses_client, responses_store, field, part, stream
):
    parts = [{"type": "input_text", "text": "Summarize this."}, part]
    if field == "content":
        items = [
            {"role": "user", "content": "Hello"},
            {"type": "message", "role": "user", "content": parts},
        ]
    else:
        items = [
            {"type": "function_call", "call_id": "c", "name": "read", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c", "output": parts},
        ]
    TextAdapter.last_messages = []
    r = await responses_client.post(
        "/v1/responses",
        json={"model": TEXT_MODEL, "input": items, "stream": stream},
        headers=_auth(),
    )

    assert r.status_code == 400
    error = r.json()["error"]
    assert (error["type"], error["code"]) == ("invalid_request_error", "unsupported_file_input")
    assert error["message"].startswith(f"input.1.{field}.1: {part['type']} is not supported")
    assert "private" not in r.text
    assert TextAdapter.last_messages == []
    assert responses_store.data == {}


@pytest.mark.asyncio
async def test_a_file_reference_keeps_its_answer_beside_another_file_part(responses_client):
    parts = [
        {"type": "input_file", "file_url": "https://example.org/a.pdf"},
        {"type": "input_file", "file_id": "file-a"},
    ]
    items = [{"role": "user", "content": parts}]
    r = await responses_client.post(
        "/v1/responses", json={"model": TEXT_MODEL, "input": items}, headers=_auth()
    )

    assert r.status_code == 400
    error = r.json()["error"]
    assert error["code"] == "unsupported_file_reference"
    assert "input.0.content.1.file_id" in error["message"]


@pytest.mark.asyncio
async def test_playground_responses_refuses_a_file_reference_before_streaming():
    deployment = _Deployment()
    parts = [{"type": "input_text", "text": "Read"}, {"type": "input_file", "file_id": "file-a"}]
    items = [{"role": "user", "content": parts}]
    async with _client(deployment, INTERNAL) as client:
        r = await client.post(
            "/internal/playground/responses",
            json={"model": "open-model", "input": items, "stream": True},
        )

    assert r.status_code == 400
    assert "input.0.content.1.file_id" in r.json()["detail"]["error"]["message"]
    assert deployment.calls == 0


@pytest.mark.asyncio
async def test_a_file_id_in_text_tool_arguments_and_tool_data_reaches_chat(responses_client):
    data = {"type": "input_file", "file_id": "file-a"}
    text = json.dumps(data)
    items = [
        {"role": "user", "content": [{"type": "input_text", "text": text}]},
        {"type": "function_call", "call_id": "c", "name": "read", "arguments": text},
        {"type": "function_call_output", "call_id": "c", "output": data},
    ]
    r = await responses_client.post(
        "/v1/responses", json={"model": TEXT_MODEL, "input": items}, headers=_auth()
    )

    assert r.status_code == 200, r.text
    user, call, result = TextAdapter.last_messages
    assert user["content"] == result["content"] == text
    assert json.loads(call["tool_calls"][0]["function"]["arguments"]) == data


@pytest.mark.asyncio
async def test_tool_calls_of_too_many_values_return_413_with_the_stored_turns_counted(
    responses_client,
):
    """Two turns, each within the bound: the second continues the first, which the store keeps."""

    def call(call_id: str) -> dict[str, Any]:
        arguments = json.dumps({"rows": [0] * (MAX_BODY_VALUES // 3)})
        return {"type": "function_call", "call_id": call_id, "name": "f", "arguments": arguments}

    async def ask(**fields: Any):
        body = {"model": TEXT_MODEL, **fields}
        return await responses_client.post("/v1/responses", json=body, headers=_auth())

    first = await ask(input=[call("c1")])
    assert first.status_code == 200
    TextAdapter.last_messages = []
    second = await ask(input=[call("c2")], previous_response_id=first.json()["id"])

    assert second.status_code == 413
    error = second.json()["error"]
    assert (error["type"], error["code"]) == ("request_too_large", 413)
    assert error["message"].startswith("The JSON text of the request's tool calls holds too many")
    assert TextAdapter.last_messages == []


@pytest.mark.asyncio
async def test_the_dropped_tools_line_names_a_few_short_types(responses_client, caplog):
    """A request may send any number of hosted tools, of any type: the line stays short."""
    tools = [{"type": f"hosted_{i}"} for i in range(20)]
    tools += [{"type": "x" * 100_000}, {"type": [0] * 10_000}]
    with caplog.at_level(logging.INFO):
        r = await responses_client.post(
            "/v1/responses",
            json={"model": TEXT_MODEL, "input": "hello", "tools": tools},
            headers=_auth(),
        )
    assert r.status_code == 200
    [line] = [
        record
        for record in caplog.records
        if record.getMessage().startswith("Dropped unsupported hosted tool types")
    ]
    # 22 names: the 20 hosted_<i>, <string> and <array>; the first 8 sorted.
    assert line.levelno == logging.INFO
    assert line.getMessage() == (
        "Dropped unsupported hosted tool types for Responses request: "
        "['<array>', '<string>', 'hosted_0', 'hosted_1', 'hosted_10', 'hosted_11', "
        "'hosted_12', 'hosted_13'] and 14 more"
    )


@pytest.mark.asyncio
async def test_missing_auth_returns_401(responses_client):
    r = await responses_client.post("/v1/responses", json={"model": TEXT_MODEL, "input": "hi"})
    assert r.status_code == 401


# --- streaming -------------------------------------------------------------


@pytest.mark.asyncio
async def test_streaming_tool_call_events(responses_client):
    body = {"model": TOOL_MODEL, "input": "weather?", "stream": True}
    collected = b""
    async with responses_client.stream("POST", "/v1/responses", json=body, headers=_auth()) as r:
        assert r.status_code == 200
        async for chunk in r.aiter_bytes():
            collected += chunk
    text = collected.decode()
    assert '"type":"function_call"' in text or '"type": "function_call"' in text
    assert "event: response.function_call_arguments.done" in text
    assert "event: response.completed" in text
    completed = next(
        json.loads(line[len("data: ") :])
        for line in text.splitlines()
        if line.startswith("data: ") and '"response.completed"' in line
    )
    function_call = completed["response"]["output"][0]
    assert function_call["call_id"] == "call_1"
    assert function_call["name"] == "get_weather"
    assert function_call["arguments"] == "{}"


# --- statefulness ----------------------------------------------------------


@pytest.mark.asyncio
async def test_streaming_response_persisted_by_stream_close(responses_client, responses_store):
    """A stored streaming response must be persisted before the terminal events,
    so an immediate GET after the stream closes cannot race the write."""
    body = {"model": TEXT_MODEL, "input": "hi", "stream": True}
    collected = b""
    async with responses_client.stream("POST", "/v1/responses", json=body, headers=_auth()) as r:
        assert r.status_code == 200
        async for chunk in r.aiter_bytes():
            collected += chunk
    resp_id = None
    for line in collected.decode().splitlines():
        if line.startswith("data: ") and '"response.created"' in line:
            resp_id = json.loads(line[len("data: ") :])["response"]["id"]
            break
    assert resp_id is not None
    # Persisted synchronously before the stream closed — no background race.
    assert resp_id in responses_store.data
    g = await responses_client.get(f"/v1/responses/{resp_id}", headers=_auth())
    assert g.status_code == 200


@pytest.mark.asyncio
async def test_store_false_not_persisted(responses_client, responses_store):
    r = await responses_client.post(
        "/v1/responses",
        json={"model": TEXT_MODEL, "input": "hello", "store": False},
        headers=_auth(),
    )
    assert r.status_code == 200
    assert responses_store.data == {}


@pytest.mark.asyncio
async def test_delete_response(responses_client, responses_store):
    r = await responses_client.post(
        "/v1/responses",
        json={"model": TEXT_MODEL, "input": "hello"},
        headers=_auth(),
    )
    resp_id = r.json()["id"]
    d = await responses_client.delete(f"/v1/responses/{resp_id}", headers=_auth())
    assert d.status_code == 200
    assert d.json() == {"id": resp_id, "object": "response.deleted", "deleted": True}
    assert resp_id not in responses_store.data

    g = await responses_client.get(f"/v1/responses/{resp_id}", headers=_auth())
    assert g.status_code == 404


# --- session identity ------------------------------------------------------


# --- one user's stored responses are not another's ---------------------------


async def _stored_by_test_user(client) -> str:
    r = await client.post(
        "/v1/responses", json={"model": TEXT_MODEL, "input": "my secret"}, headers=_auth()
    )
    assert r.status_code == 200
    return r.json()["id"]


def _other() -> dict[str, str]:
    return {"x-api-key": OTHER_USER_API_KEY}


@pytest.mark.asyncio
async def test_another_user_cannot_read_a_stored_response(responses_client):
    resp_id = await _stored_by_test_user(responses_client)

    g = await responses_client.get(f"/v1/responses/{resp_id}", headers=_other())

    assert g.status_code == 404
    assert "my secret" not in g.text


@pytest.mark.asyncio
@pytest.mark.parametrize("escape", [r"\u0000", r"\ud800"])
async def test_a_previous_response_id_no_row_can_have_is_a_404(responses_client, escape):
    r = await responses_client.post(
        "/v1/responses",
        content=f'{{"model":"{TEXT_MODEL}","input":"hi","previous_response_id":"r{escape}"}}',
        headers={**_auth(), "Content-Type": "application/json"},
    )

    assert r.status_code == 404


@pytest.mark.asyncio
async def test_an_oversized_conversation_is_refused_before_it_is_decoded(
    responses_client, responses_store, monkeypatch
):
    resp_id = await _stored_by_test_user(responses_client)
    responses_store.data[resp_id]["messages_bytes"] = 64 * 1024 * 1024

    def decode(value: Any) -> list[dict[str, Any]]:
        raise AssertionError("decoded a conversation it was about to refuse")

    monkeypatch.setattr(responses, "decode_conversation", decode)
    r = await responses_client.post(
        "/v1/responses",
        json={"model": TEXT_MODEL, "input": "and then?", "previous_response_id": resp_id},
        headers=_auth(),
    )

    assert r.status_code == 400


@pytest.mark.asyncio
async def test_another_user_cannot_delete_a_stored_response(responses_client, responses_store):
    resp_id = await _stored_by_test_user(responses_client)

    d = await responses_client.delete(f"/v1/responses/{resp_id}", headers=_other())

    assert d.status_code == 404
    assert resp_id in responses_store.data


@pytest.mark.asyncio
async def test_another_user_cannot_continue_a_stored_conversation(responses_client):
    resp_id = await _stored_by_test_user(responses_client)
    TextAdapter.last_messages = []

    r = await responses_client.post(
        "/v1/responses",
        json={"model": TEXT_MODEL, "input": "what did I say?", "previous_response_id": resp_id},
        headers=_other(),
    )

    assert r.status_code == 404
    assert TextAdapter.last_messages == []  # nothing reached a provider


# --- without a response store ----------------------------------------------------


@pytest.mark.asyncio
async def test_without_a_store_a_response_is_served_but_not_kept(responses_app, responses_client):
    responses_app.state.services.responses_store = None

    r = await responses_client.post(
        "/v1/responses", json={"model": TEXT_MODEL, "input": "hi"}, headers=_auth()
    )
    assert r.status_code == 200
    assert r.json()["store"] is False
    resp_id = r.json()["id"]

    assert (
        await responses_client.get(f"/v1/responses/{resp_id}", headers=_auth())
    ).status_code == 404
    d = await responses_client.delete(f"/v1/responses/{resp_id}", headers=_auth())
    assert d.status_code == 404
    chained = await responses_client.post(
        "/v1/responses",
        json={"model": TEXT_MODEL, "input": "again", "previous_response_id": resp_id},
        headers=_auth(),
    )
    assert chained.status_code == 404


@pytest.mark.asyncio
async def test_a_store_failure_does_not_fail_the_request(responses_client, responses_store, caplog):
    async def broken_save(**kwargs):
        raise RuntimeError("database down")

    responses_store.save = broken_save

    r = await responses_client.post(
        "/v1/responses", json={"model": TEXT_MODEL, "input": "hi"}, headers=_auth()
    )

    assert r.status_code == 200
    assert r.json()["output"][0]["content"][0]["text"] == "Hello there"
    assert any("Failed to persist response" in rec.getMessage() for rec in caplog.records)


# --- malformed requests -------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "detail"),
    [
        (b"{not json", "Invalid JSON in request body"),
        (b'["a", "list"]', "Request body must be a JSON object"),
        (json.dumps({"model": TEXT_MODEL}).encode(), "Missing required parameter: 'input'"),
        (
            json.dumps({"model": TEXT_MODEL, "input": "hi", "previous_response_id": 1}).encode(),
            "Invalid 'previous_response_id': expected a string",
        ),
    ],
    ids=["not-json", "not-an-object", "no-input", "previous-response-not-a-string"],
)
async def test_a_malformed_request_is_a_400(responses_client, content, detail):
    r = await responses_client.post(
        "/v1/responses",
        content=content,
        headers={**_auth(), "content-type": "application/json"},
    )

    assert r.status_code == 400
    assert r.json()["error"]["message"] == detail


@pytest.mark.asyncio
async def test_a_non_dict_chat_result_is_a_502(responses_client, monkeypatch, responses_store):
    from serving.servers.routers.completions import ChatResponse

    async def odd_delegate(*args, **kwargs):
        return ChatResponse("not a completion", None)

    monkeypatch.setattr(responses, "execute_chat", odd_delegate)

    r = await responses_client.post(
        "/v1/responses", json={"model": TEXT_MODEL, "input": "hi"}, headers=_auth()
    )

    assert r.status_code == 502
    assert responses_store.data == {}


# --- a stream the client walks away from ----------------------------------------------


def _chunk(content: str | None = None, finish: str | None = None) -> dict[str, Any]:
    delta = {"content": content} if content is not None else {}
    return {
        "id": "c",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": TEXT_MODEL,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


async def _open_stream(
    monkeypatch,
    store,
    chunks: list[dict[str, Any] | str],
    *,
    keep: bool = True,
    hang: bool = True,
):
    """Re-frame a chat stream that yields ``chunks``, then hangs unless ``hang`` is false."""
    import asyncio

    async def upstream():
        for chunk in chunks:
            yield chunk
        if hang:
            await asyncio.Event().wait()  # the client leaves before the upstream finishes

    return responses._response_events(
        upstream(),
        response_store=store,
        body={"model": TEXT_MODEL, "input": "hi", "stream": True},
        model=TEXT_MODEL,
        response_id="resp_walked_away",
        created_at=1,
        previous_response_id=None,
        store=keep,
        convo_messages=[{"role": "user", "content": "hi"}],
        user_id="test-user",
    )


async def _drain_background() -> None:
    import asyncio

    await asyncio.gather(*list(responses._background_tasks))


async def _read_until(events, marker: str) -> str:
    seen = ""
    while marker not in seen:
        seen += (await events.__anext__()).decode()
    return seen


@pytest.mark.asyncio
async def test_a_stream_the_client_leaves_is_kept_as_interrupted(monkeypatch, responses_store):
    """The partial turn stays chainable, but never as a normal completion."""
    events = await _open_stream(monkeypatch, responses_store, [_chunk("Hel"), _chunk("lo")])

    await _read_until(events, '"lo"')
    await events.aclose()
    await _drain_background()

    row = responses_store.data["resp_walked_away"]
    assert row["response"]["status"] == "incomplete"
    assert row["response"]["incomplete_details"] == {"reason": "interrupted"}
    assert row["user_id"] == "test-user"
    assert row["messages"] == [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "Hello"},
    ]


def _tool_chunk(arguments: str, *, index: int = 0, finish: str | None = None) -> dict[str, Any]:
    chunk = _chunk(finish=finish)
    call = {
        "index": index,
        "id": f"call_{index}",
        "type": "function",
        "function": {"name": "write", "arguments": arguments},
    }
    chunk["choices"][0]["delta"] = {"tool_calls": [call]}
    return chunk


@pytest.mark.asyncio
async def test_a_tool_call_cut_off_by_the_client_is_not_stored(monkeypatch, responses_store):
    """Its arguments end mid-JSON: the next turn would replay a call no provider accepts."""
    events = await _open_stream(
        monkeypatch,
        responses_store,
        [_chunk("Hello"), _tool_chunk('{"a":1}'), _tool_chunk('{"path":"/t', index=1)],
    )

    await _read_until(events, "/t")
    await events.aclose()
    await _drain_background()

    row = responses_store.data["resp_walked_away"]
    assert row["response"]["status"] == "incomplete"
    assert [item["type"] for item in row["response"]["output"]] == ["message", "function_call"]
    assert [call["id"] for call in row["messages"][-1]["tool_calls"]] == ["call_0"]


@pytest.mark.asyncio
async def test_a_tool_call_the_model_finished_is_stored_when_the_client_leaves(
    monkeypatch, responses_store
):
    """A call of a tool with no parameters may carry no arguments at all."""
    events = await _open_stream(
        monkeypatch, responses_store, [_tool_chunk("", finish="tool_calls"), _chunk("x")]
    )

    await _read_until(events, '"x"')
    await events.aclose()
    await _drain_background()

    message = responses_store.data["resp_walked_away"]["messages"][-1]
    assert [call["id"] for call in message["tool_calls"]] == ["call_0"]


@pytest.mark.asyncio
async def test_a_finished_stream_cut_off_while_it_is_stored_stays_completed(
    monkeypatch, responses_store
):
    """The answer is whole; only the request that was storing it ended."""
    import asyncio

    saving = asyncio.Event()
    save = responses_store.save

    async def interrupted_save(**kwargs):
        if saving.is_set():
            return await save(**kwargs)
        saving.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(responses_store, "save", interrupted_save)
    events = await _open_stream(
        monkeypatch,
        responses_store,
        [_chunk("Hello"), _chunk(finish="stop"), "data: [DONE]\n\n"],
        hang=False,
    )

    async def drain() -> None:
        async for _ in events:
            pass

    request = asyncio.create_task(drain())
    await asyncio.wait_for(saving.wait(), timeout=5)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    await _drain_background()

    row = responses_store.data["resp_walked_away"]
    assert row["response"]["status"] == "completed"
    assert row["response"].get("incomplete_details") is None
    assert row["messages"][-1] == {"role": "assistant", "content": "Hello"}


@pytest.mark.asyncio
async def test_a_stream_left_with_store_false_keeps_nothing(monkeypatch, responses_store):
    events = await _open_stream(monkeypatch, responses_store, [_chunk("Hel")], keep=False)

    await _read_until(events, '"Hel"')
    await events.aclose()
    await _drain_background()

    assert responses_store.data == {}


@pytest.mark.asyncio
async def test_a_stream_the_upstream_failed_keeps_nothing(monkeypatch, responses_store):
    """An upstream error mid-stream is a failed turn, whether or not the client stays."""
    error = {"error": {"code": "overloaded", "message": "try later"}}
    # The keepalive after the error tells the test the error has been read.
    events = await _open_stream(monkeypatch, responses_store, [_chunk("Hel"), error, ": ping\n\n"])

    await _read_until(events, "keepalive")
    await events.aclose()
    await _drain_background()

    assert responses_store.data == {}


@pytest.mark.asyncio
async def test_a_failed_stream_ends_with_response_failed_and_keeps_nothing(
    monkeypatch, responses_store
):
    async def upstream():
        yield _chunk("Hel")
        yield {"error": {"code": "overloaded", "message": "try later"}}

    events = responses._response_events(
        upstream(),
        response_store=responses_store,
        body={"model": TEXT_MODEL, "input": "hi", "stream": True},
        model=TEXT_MODEL,
        response_id="resp_failed",
        created_at=1,
        previous_response_id=None,
        store=True,
        convo_messages=[{"role": "user", "content": "hi"}],
        user_id="test-user",
    )

    text = "".join([event.decode() async for event in events])

    assert "event: response.failed" in text
    assert '"code": "overloaded"' in text or '"code":"overloaded"' in text
    assert "response.completed" not in text
    assert responses_store.data == {}


# --- how large a stored conversation may grow --------------------------------


def _stored_size(store: _FakeResponseStore, resp_id: str) -> int:
    return len(json.dumps(store.data[resp_id]["messages"]).encode())


@pytest.mark.asyncio
async def test_storing_another_turn_of_an_oversized_conversation_is_refused_before_the_model(
    responses_client, responses_store, monkeypatch
):
    resp_id = await _stored_by_test_user(responses_client)
    size = _stored_size(responses_store, resp_id)
    monkeypatch.setattr(responses, "configured_max_body_bytes", lambda: size - 1)
    TextAdapter.last_messages = []
    stored_before = set(responses_store.data)

    r = await responses_client.post(
        "/v1/responses",
        json={
            "model": TEXT_MODEL,
            "input": "and then?",
            "previous_response_id": resp_id,
            "stream": False,
        },
        headers=_auth(),
    )

    assert r.status_code == 400
    message = r.json()["error"]["message"]
    assert f"is {size} bytes, more than the {size - 1} bytes" in message
    assert "Start a new conversation, or continue this one with 'store' set to false" in message
    assert TextAdapter.last_messages == []  # nothing reached a provider
    assert set(responses_store.data) == stored_before


@pytest.mark.asyncio
async def test_an_oversized_conversation_continues_when_nothing_is_stored(
    responses_client, responses_store, monkeypatch
):
    resp_id = await _stored_by_test_user(responses_client)
    monkeypatch.setattr(
        responses, "configured_max_body_bytes", lambda: _stored_size(responses_store, resp_id) - 1
    )
    stored_before = set(responses_store.data)

    r = await responses_client.post(
        "/v1/responses",
        json={
            "model": TEXT_MODEL,
            "input": "and then?",
            "previous_response_id": resp_id,
            "store": False,
        },
        headers=_auth(),
    )

    assert r.status_code == 200
    assert ("user", "my secret") in _rc(TextAdapter.last_messages)
    assert set(responses_store.data) == stored_before


@pytest.mark.asyncio
async def test_the_size_the_store_reports_is_the_one_checked(responses_client, responses_store):
    """The stored text's size, read with the row, rather than serializing the conversation again."""
    resp_id = await _stored_by_test_user(responses_client)
    responses_store.data[resp_id]["messages_bytes"] = 64 * 1024 * 1024

    r = await responses_client.post(
        "/v1/responses",
        json={"model": TEXT_MODEL, "input": "and then?", "previous_response_id": resp_id},
        headers=_auth(),
    )

    assert r.status_code == 400
    assert (
        f"is {64 * 1024 * 1024} bytes, more than the {32 * 1024 * 1024} bytes"
        in (r.json()["error"]["message"])
    )
