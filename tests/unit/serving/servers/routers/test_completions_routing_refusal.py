"""What a chat request is told when routing found nothing to send it to (issue #2061).

Two refusals that used to read alike, as a 503 "Internal server error":

- no enabled route accepts the request's media -- the issue's repro, a text-only
  route at weight 1 and the only image route at weight 0. A 400
  ``invalid_request_error`` with the code ``unsupported_input_modality``, which
  clients do not retry, since a retry fails the same way;
- the model's media route exists but cannot take the request right now (its
  circuit is open). Still a 503, with ``Retry-After`` and a message that says
  so.

Each is driven through every way a chat request is answered: plain, SSE, and a
non-streaming request buffered from an upstream stream. Neither answer names an
endpoint: those stay in the operator's log.
"""

from __future__ import annotations

import logging
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.endpoint_health import _CircuitState
from routing.routers import FixedRouter
from serving.adapters.base import ModelConfig
from serving.servers.deps import AppServices
from serving.servers.middleware.error import install_error_handlers
from serving.servers.routers import completions, responses
from tests.fixtures.completions import DummyAdapter

MUTED = "muted-vision"
DARK = "dark-vision"
#: What no answer may name: the endpoints, and why routing passed them over.
_INTERNALS = ("text-api", "vision-api", "weight_0", "circuit_open", "filtered out")
_IMAGE_PART = {"type": "image_url", "image_url": {"url": "https://example.com/cat.png"}}


def _route(model: str, location: str, modalities: list[str]) -> DummyAdapter:
    return DummyAdapter(
        ModelConfig(
            id=model,
            name=model,
            provider=f"{location}-p",
            base_url=f"http://{location}.test",
            endpoint_id=f"{model}:{location}-api",
            input_modalities=modalities,
        )
    )


def _app(mock_db_logger: Any, mock_log_store: Any, *, buffered: bool) -> FastAPI:
    router = FixedRouter()
    router.register_route(
        MUTED,
        [
            (_route(MUTED, "text", ["text"]), 1.0),
            (_route(MUTED, "vision", ["text", "image"]), 0.0),
        ],
    )
    router.register_route(
        DARK,
        [
            (_route(DARK, "text", ["text"]), 1.0),
            (_route(DARK, "vision", ["text", "image"]), 1.0),
        ],
    )
    registry = router.endpoint_health_registry
    registry.ensure(f"{DARK}:vision-api")
    registry._circuits[f"{DARK}:vision-api"].state = _CircuitState.OPEN
    registry._circuits[f"{DARK}:vision-api"].last_opened = time.perf_counter()

    runtime_settings = MagicMock()
    # ``force_chat_completions_streaming``: a non-streaming request goes upstream
    # as a stream and is buffered into one JSON body.
    runtime_settings.get_bool = AsyncMock(return_value=buffered)
    app = FastAPI(title="Routing Refusal Test App")
    app.state.services = AppServices(
        router=router,
        db_logger=mock_db_logger,
        log_store=mock_log_store,
        runtime_settings=runtime_settings,
    )
    install_error_handlers(app)
    app.include_router(completions.router)
    app.include_router(responses.router)
    return app


async def _post(app: FastAPI, path: str, body: dict[str, Any]) -> Any:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.post(path, json=body)


def _chat(model: str, *, stream: bool) -> dict[str, Any]:
    return {
        "model": model,
        "stream": stream,
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "What is this?"}, _IMAGE_PART]}
        ],
    }


_MODES = [
    pytest.param(False, False, id="plain"),
    pytest.param(True, False, id="sse"),
    pytest.param(False, True, id="buffered-stream"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("stream", "buffered"), _MODES)
async def test_media_only_a_muted_route_takes_is_a_400_the_client_does_not_retry(
    monkeypatch, mock_db_logger, mock_log_store, stream: bool, buffered: bool
):
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    app = _app(mock_db_logger, mock_log_store, buffered=buffered)

    resp = await _post(app, "/v1/chat/completions", _chat(MUTED, stream=stream))

    assert resp.status_code == 400, resp.text
    error = resp.json()["error"]
    assert (error["type"], error["code"]) == ("invalid_request_error", "unsupported_input_modality")
    assert error["message"].startswith(
        f"Model '{MUTED}' has no enabled route that accepts image input (request_id: "
    )
    assert "retry-after" not in resp.headers
    assert not [word for word in _INTERNALS if word in resp.text]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "event"), [(MUTED, "stream_refused"), (DARK, "stream_failed")], ids=["400", "503"]
)
async def test_only_a_refusal_the_request_earned_is_kept_out_of_the_stream_failures(
    monkeypatch, caplog, mock_db_logger, mock_log_store, model: str, event: str
):
    """The 400 is the client's to fix: no ``stream_failed`` event, no traceback (#2107).

    The 503 says the model's media route is down, which the operator's
    stream-failure alert is for.
    """
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    app = _app(mock_db_logger, mock_log_store, buffered=False)

    with caplog.at_level(logging.INFO, logger="serving.servers.routers.completions_stream"):
        await _post(app, "/v1/chat/completions", _chat(model, stream=True))

    events = [getattr(r, "event", None) for r in caplog.records]
    other = "stream_failed" if event == "stream_refused" else "stream_refused"
    assert event in events
    assert other not in events
    if event == "stream_refused":
        assert not [r for r in caplog.records if r.exc_info or r.levelno >= logging.ERROR]


@pytest.mark.asyncio
@pytest.mark.parametrize(("stream", "buffered"), _MODES)
async def test_a_media_route_that_cannot_take_it_right_now_is_a_503_that_says_so(
    monkeypatch, mock_db_logger, mock_log_store, stream: bool, buffered: bool
):
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    app = _app(mock_db_logger, mock_log_store, buffered=buffered)

    resp = await _post(app, "/v1/chat/completions", _chat(DARK, stream=stream))

    assert resp.status_code == 503, resp.text
    assert resp.headers["retry-after"] == "5"
    message = resp.json()["error"]["message"]
    assert message.startswith(f"No provider is currently available for model '{DARK}'")
    assert "Internal server error" not in message
    assert not [word for word in _INTERNALS if word in resp.text]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["plain", "sse"])
async def test_responses_answers_the_refusal_as_chat_does(
    monkeypatch, mock_db_logger, mock_log_store, stream: bool
):
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    app = _app(mock_db_logger, mock_log_store, buffered=False)
    image_input = [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "What is this?"},
                {"type": "input_image", "image_url": "https://example.com/cat.png"},
            ],
        }
    ]

    muted = await _post(
        app, "/v1/responses", {"model": MUTED, "input": image_input, "stream": stream}
    )
    dark = await _post(
        app, "/v1/responses", {"model": DARK, "input": image_input, "stream": stream}
    )

    assert muted.status_code == 400, muted.text
    assert muted.json()["error"]["code"] == "unsupported_input_modality"
    assert dark.status_code == 503, dark.text
    assert dark.headers["retry-after"] == "5"
    assert not [word for word in _INTERNALS if word in muted.text + dark.text]


@pytest.mark.asyncio
async def test_text_still_goes_to_the_enabled_route(monkeypatch, mock_db_logger, mock_log_store):
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    app = _app(mock_db_logger, mock_log_store, buffered=False)

    resp = await _post(
        app,
        "/v1/chat/completions",
        {"model": MUTED, "messages": [{"role": "user", "content": "Hello"}]},
    )

    assert resp.status_code == 200, resp.text
