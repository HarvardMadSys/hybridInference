"""``POST /v1/completions``: OpenAI's text completions, served on engine routes only (issue #2284).

The route serves the request through the chat execution, narrowed to the
routes that serve text completions, and answers in the completions shape:
``object: "text_completion"`` and ``choices[].text``, streamed or not. A model
with no such route is refused, and so is a request for more than one
completion.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.protocols.text_completions import TEXT_COMPLETION_PARAM, TextCompletion
from serving.servers.auth import verify_api_key
from serving.servers.deps import AppServices
from serving.servers.middleware.error import install_error_handlers
from serving.servers.routers import compat, completions

_LOGPROBS = {
    "tokens": [" upon", " a"],
    "token_logprobs": [-0.1, -0.2],
    "top_logprobs": [{" upon": -0.1}, {" a": -0.2}],
    "text_offset": [9, 14],
}
_USAGE = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}


class _Route(BaseAdapter):
    """Answers as the adapter of an engine (or not) would, and records what it was sent."""

    def __init__(self, cfg: ModelConfig, *, engine: bool) -> None:
        super().__init__(cfg)
        self._engine = engine
        self.calls: list[dict[str, Any]] = []

    @property
    def serves_text_completions(self) -> bool:
        return self._engine

    async def chat_completion(self, messages, **params) -> dict[str, Any]:
        self.calls.append({"messages": messages, "params": params})
        response = self.format_response(content=" upon a", model=self.config.id)
        response["choices"][0]["logprobs"] = _LOGPROBS
        response["choices"][0]["finish_reason"] = "length"
        response["usage"] = dict(_USAGE)
        return response

    async def stream_chat_completion(self, messages, **params):
        self.calls.append({"messages": messages, "params": params})
        first = self.format_stream_chunk(model=self.config.id, content=" upon")
        first["choices"][0]["logprobs"] = _LOGPROBS
        yield first
        yield self.format_stream_chunk(model=self.config.id, content=" a", finish_reason="length")
        yield {
            "id": "chatcmpl-usage",
            "object": "chat.completion.chunk",
            "model": self.config.id,
            "choices": [],
            "usage": dict(_USAGE),
        }
        yield "data: [DONE]\n\n"


def _cfg(model_id: str, provider: str) -> ModelConfig:
    return ModelConfig(
        id=model_id,
        name=model_id,
        provider=provider,
        base_url="http://test",
        pricing={"prompt": "1", "completion": "2"},
    )


class _App:
    def __init__(self, mock_db_pools, mock_log_store) -> None:
        self.engine = _Route(_cfg("base", "vllm"), engine=True)
        self.mixed_engine = _Route(_cfg("mixed", "vllm"), engine=True)
        self.mixed_cloud = _Route(_cfg("mixed", "cloud"), engine=False)
        self.cloud = _Route(_cfg("chat-only", "cloud"), engine=False)
        router = FixedRouter()
        router.register_route("base", [(self.engine, 1.0)])
        router.register_route("mixed", [(self.mixed_cloud, 1.0), (self.mixed_engine, 1.0)])
        router.register_route("chat-only", [(self.cloud, 1.0)])
        self.log_store = mock_log_store
        self.app = FastAPI()
        install_error_handlers(self.app)
        self.app.state.services = AppServices(
            router=router, db_pools=mock_db_pools, log_store=mock_log_store
        )
        self.app.include_router(compat.router)
        self.app.include_router(completions.router)
        self.app.dependency_overrides[verify_api_key] = lambda: {
            "user_id": "user-1",
            "role": "internal",
            "authenticated": True,
            "is_admin": False,
        }

    async def post(self, body: dict[str, Any]) -> Any:
        transport = ASGITransport(app=self.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post("/v1/completions", json=body)

    async def rows(self, count: int = 1) -> list[dict[str, Any]]:
        for _ in range(200):
            if self.log_store.log_request.call_count >= count:
                break
            await asyncio.sleep(0.01)
        return [call.kwargs for call in self.log_store.log_request.call_args_list]


@pytest.fixture
def gw(mock_db_pools, mock_log_store) -> _App:
    return _App(mock_db_pools, mock_log_store)


@pytest.mark.asyncio
async def test_the_answer_has_openais_completions_shape(gw):
    response = await gw.post({"model": "base", "prompt": "Once upon", "logprobs": 2})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["object"] == "text_completion"
    assert body["id"].startswith("cmpl-")
    assert body["model"] == "base"
    assert body["choices"] == [
        {"index": 0, "text": " upon a", "logprobs": _LOGPROBS, "finish_reason": "length"}
    ]
    assert body["usage"]["prompt_tokens"] == 3
    assert body["usage"]["completion_tokens"] == 2


@pytest.mark.asyncio
async def test_the_engine_is_handed_the_prompt_and_the_completions_fields(gw):
    await gw.post(
        {
            "model": "base",
            "prompt": [128000, 12805],
            "max_tokens": 0,
            "echo": True,
            "logprobs": 1,
            "temperature": 0.0,
        }
    )

    (call,) = gw.engine.calls
    text = call["params"][TEXT_COMPLETION_PARAM]
    assert text == TextCompletion(prompt=[128000, 12805], max_tokens=0, logprobs=1, echo=True)
    assert call["params"]["temperature"] == 0.0


@pytest.mark.asyncio
async def test_a_stream_is_answered_in_completions_chunks(gw):
    transport = ASGITransport(app=gw.app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/v1/completions", json={"model": "base", "prompt": "Once upon", "stream": True}
        )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    data = [
        line[len("data: ") :] for line in response.text.splitlines() if line.startswith("data: ")
    ]
    assert data[-1] == "[DONE]"
    chunks = [json.loads(item) for item in data[:-1]]
    assert chunks, response.text
    assert all(chunk["object"] == "text_completion" for chunk in chunks)
    assert all(chunk["id"].startswith("cmpl-") for chunk in chunks)
    # No role chunk: every chunk with choices carries text, logprobs or a finish.
    assert all(
        choice["text"] or choice["logprobs"] or choice["finish_reason"]
        for chunk in chunks
        for choice in chunk["choices"]
    )
    text = "".join(choice["text"] for chunk in chunks for choice in chunk["choices"])
    assert text == " upon a"
    assert any(choice["logprobs"] == _LOGPROBS for chunk in chunks for choice in chunk["choices"])
    assert any(
        choice["finish_reason"] == "length" for chunk in chunks for choice in chunk["choices"]
    )


@pytest.mark.asyncio
async def test_a_model_with_an_engine_route_is_served_on_it_alone(gw):
    for _ in range(12):
        response = await gw.post({"model": "mixed", "prompt": "Once upon"})
        assert response.status_code == 200

    # Weighted 1:1, the cloud route would have taken about half of them.
    assert gw.mixed_cloud.calls == []
    assert len(gw.mixed_engine.calls) == 12


@pytest.mark.asyncio
async def test_a_model_no_engine_serves_is_refused(gw):
    response = await gw.post({"model": "chat-only", "prompt": "Once upon"})

    assert response.status_code == 400
    assert response.json()["error"]["message"] == (
        "Model 'chat-only' does not support /v1/completions, which is served only by "
        "self-hosted engines. Use /v1/chat/completions."
    )
    assert gw.cloud.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"n": 2}, "n and best_of must be 1"),
        ({"best_of": 3}, "n and best_of must be 1"),
        ({"prompt": ["one", "two"]}, "one prompt per request"),
        ({"prompt": [[1, 2], [3]]}, "one prompt per request"),
        ({"prompt": []}, "one prompt per request"),
        ({"logprobs": True}, "logprobs"),
        ({"prompt": None}, "prompt"),
    ],
    ids=["n", "best_of", "two-prompts", "two-token-prompts", "empty", "bool-logprobs", "none"],
)
async def test_what_the_gateway_does_not_serve_is_a_400(gw, fields, message):
    response = await gw.post({"model": "base", "prompt": "Once upon", **fields})

    assert response.status_code == 400
    assert message in response.json()["error"]["message"]
    assert gw.engine.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prompt", [["Once upon"], [[128000, 12805]]], ids=["one-string", "one-token-list"]
)
async def test_a_list_of_one_prompt_is_one_prompt(gw, prompt):
    response = await gw.post({"model": "base", "prompt": prompt})

    assert response.status_code == 200
    (call,) = gw.engine.calls
    assert call["params"][TEXT_COMPLETION_PARAM].prompt == prompt[0]


@pytest.mark.asyncio
async def test_the_log_row_is_marked_as_a_text_completion_and_keeps_the_prompt_out_of_params(gw):
    await gw.post({"model": "base", "prompt": "Once upon", "max_tokens": 5})

    (row,) = await gw.rows(1)
    assert row["status_code"] == 200
    assert row["metadata"]["surface"] == "completions"
    assert row["prompt"][0]["content"] == "Once upon"
    assert TEXT_COMPLETION_PARAM not in row["params"]
    assert row["usage"]["completion_tokens"] == 2


@pytest.mark.asyncio
async def test_text_completion_keeps_engine_scope_without_chat_reasoning_defaults(gw):
    from serving.routing_runtime.reasoning import CompiledReasoningPolicy

    route = gw.app.state.services.router.routes["mixed"]
    # Only the chat-only cloud endpoint offers the chat default.
    route.reasoning_policy = CompiledReasoningPolicy(
        default_effort="high",
        supported_efforts=("high",),
        endpoints={"high": frozenset({"cloud"})},
        bindings={},
        enabled=frozenset({"cloud"}),
    )
    response = await gw.post({"model": "mixed", "prompt": "Once upon"})
    assert response.status_code == 200, response.text
    assert not gw.mixed_cloud.calls
    [call] = gw.mixed_engine.calls
    assert "reasoning_effort" not in call["params"]
    assert "_resolved_reasoning" not in call["params"]
