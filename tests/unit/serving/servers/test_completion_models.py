"""A completion model (catalog ``model_type: completion``) on every surface of the gateway.

A model with no chat template, such as a base model, is served on
``/v1/completions`` alone. A chat request to it -- chat completions, the
``/completion`` alias, Responses, Messages and its token count -- is refused
before anything runs, with OpenAI's message for the case, rather than sent to an
engine that can only answer 400. Listings and auto selection leave it out of
what they offer for chat.
"""

from __future__ import annotations

from typing import Any

import pytest

from routing.model_selection import parse_auto_config
from serving.adapters.base import ModelConfig
from serving.auto_mode import AutoMode
from serving.protocols.text_completions import (
    NOT_A_CHAT_MODEL,
    chat_refusal,
    text_completion_refusal,
)
from serving.servers.routers import anthropic_messages
from tests.fixtures import auto_mode_gateway
from tests.fixtures.auto_mode_gateway import (
    MID,
    USER,
    _anthropic,
    _chat,
    _Gateway,
    _Recorder,
)

BASE = "base-model"


class _Engine(_Recorder):
    """A vLLM route of a model: it serves text completions."""

    @property
    def serves_text_completions(self) -> bool:
        return True


def _base_config(**overrides: Any) -> ModelConfig:
    return ModelConfig(
        **{
            "id": BASE,
            "name": BASE,
            "provider": "vllm",
            "base_url": "http://test",
            "model_type": "completion",
            # What a chat model's entry would declare: a completion model
            # still lists none of it.
            "supports_tools": True,
            "supports_structured_output": True,
            **overrides,
        }
    )


def _with_base(gateway: _Gateway) -> _Engine:
    engine = _Engine(_base_config(), gateway._served)
    gateway.router.register_route(BASE, [(engine, 1.0)])
    return engine


@pytest.fixture
def gateway(mock_db_pools, mock_log_store) -> _Gateway:
    return _Gateway(mock_db_pools, mock_log_store)


@pytest.fixture
def engine(gateway) -> _Engine:
    return _with_base(gateway)


def _openai_refusal(endpoint: str) -> dict[str, Any]:
    return {
        "error": {
            "message": chat_refusal(endpoint),
            "type": "invalid_request_error",
            "param": "model",
            "code": None,
        }
    }


# -- chat surfaces refuse it before anything runs --------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streamed"])
@pytest.mark.parametrize("path", ["/v1/chat/completions", "/completion"])
async def test_a_chat_request_is_refused_with_openais_answer(gateway, engine, path, stream):
    response = await gateway.post(path, _chat(BASE, stream=stream))

    assert response.status_code == 400
    assert response.headers["content-type"].startswith("application/json")
    assert response.json() == _openai_refusal("v1/chat/completions")
    assert engine.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streamed"])
async def test_a_responses_request_is_refused_naming_its_endpoint(gateway, engine, stream):
    response = await gateway.post(
        "/v1/responses", {"model": BASE, "input": "hi", "stream": stream, "store": False}
    )

    assert response.status_code == 400
    assert response.json() == _openai_refusal("v1/responses")
    assert engine.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streamed"])
async def test_a_messages_request_is_refused_in_anthropics_shape(gateway, engine, stream):
    response = await gateway.post("/v1/messages", _anthropic(BASE, stream=stream))

    assert response.status_code == 400
    assert response.headers["content-type"].startswith("application/json")
    assert response.json() == {
        "type": "error",
        "error": {"type": "invalid_request_error", "message": chat_refusal("v1/messages")},
    }
    assert engine.calls == []


@pytest.mark.asyncio
async def test_a_token_count_for_a_messages_request_is_refused_too(gateway, engine):
    response = await gateway.post("/v1/messages/count_tokens", _anthropic(BASE))

    assert response.status_code == 400
    assert response.json()["error"] == {
        "type": "invalid_request_error",
        "message": chat_refusal("v1/messages"),
    }


@pytest.mark.asyncio
async def test_the_refusal_is_logged_as_a_400_with_its_message(gateway, engine):
    await gateway.post("/v1/chat/completions", _chat(BASE))

    row = await gateway.logged()
    assert row["model_id"] == BASE
    assert row["status_code"] == 400
    assert row["error"] == chat_refusal("v1/chat/completions")


@pytest.mark.asyncio
async def test_a_messages_refusal_is_logged_under_its_own_code(gateway, engine, monkeypatch):
    from serving.surfaces.messages import execution as messages_execution

    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(
        messages_execution, "_log_rejection", lambda _ctx, _services, **row: rows.append(row)
    )

    await gateway.post("/v1/messages", _anthropic(BASE))

    assert len(rows) == 1
    assert rows[0]["status_code"] == 400
    # Not a provider outage: the failed-request alert leaves this code out.
    assert rows[0]["error_code"] == NOT_A_CHAT_MODEL
    assert rows[0]["reason"] == chat_refusal("v1/messages")


# -- /v1/completions serves it ------------------------------------------------------


@pytest.mark.asyncio
async def test_a_text_completion_is_served(gateway, engine):
    response = await gateway.post(
        "/v1/completions", {"model": BASE, "prompt": "Once upon", "max_tokens": 4}
    )

    assert response.status_code == 200
    assert response.json()["object"] == "text_completion"
    assert len(engine.calls) == 1


@pytest.mark.asyncio
async def test_with_no_engine_route_its_text_completion_refusal_does_not_point_to_chat(gateway):
    cloud = _Recorder(_base_config(provider="cloud"), gateway._served)
    gateway.router.register_route(BASE, [(cloud, 1.0)])

    response = await gateway.post("/v1/completions", {"model": BASE, "prompt": "Once upon"})

    assert response.status_code == 400
    assert response.json()["error"]["message"] == text_completion_refusal(BASE, chat=False)
    assert cloud.calls == []


@pytest.mark.asyncio
async def test_a_chat_model_still_serves_chat(gateway, engine):
    response = await gateway.post("/v1/chat/completions", _chat(MID))

    assert response.status_code == 200
    assert engine.calls == []


# -- listings ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_model_list_marks_it_as_answering_completions_only(gateway, engine):
    response = await gateway.get("/v1/models")

    items = {item["id"]: item for item in response.json()["data"]}
    assert items[BASE]["supported_features"] == ["completions"]
    # A chat model of the same declarations keeps its chat features.
    assert "completions" not in items[MID]["supported_features"]


@pytest.mark.asyncio
async def test_the_anthropic_model_list_leaves_it_out(gateway, engine):
    response = await gateway.get("/anthropic/v1/models")

    ids = [item["id"] for item in response.json()["data"]]
    assert BASE not in ids
    assert MID in ids


# -- auto models never pick it ----------------------------------------------------------


_BASE_FIRST = {
    "default_profile": "plain",
    "profiles": {"plain": {"candidates": [{"model": BASE}, {"model": MID}]}},
}


@pytest.mark.asyncio
async def test_an_auto_tier_does_not_reach_it(gateway, engine):
    auto_mode = AutoMode(parse_auto_config(_BASE_FIRST))

    reachable = await auto_mode.reachable("auto", gateway.router, USER, gateway.visibility)

    assert set(reachable) == {MID}


@pytest.mark.asyncio
async def test_an_auto_request_is_served_by_the_next_candidate(
    mock_db_pools, mock_log_store, monkeypatch
):
    monkeypatch.setattr(auto_mode_gateway, "AUTO_SECTION", _BASE_FIRST)
    gateway = _Gateway(mock_db_pools, mock_log_store)
    engine = _with_base(gateway)

    response = await gateway.post("/v1/chat/completions", _chat("auto"))

    assert response.status_code == 200
    assert gateway.served() == [MID]
    assert engine.calls == []
