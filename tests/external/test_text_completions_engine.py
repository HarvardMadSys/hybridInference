"""``/v1/completions`` against a live vLLM or SGLang server: the prompt arrives untemplated (issue #2284).

The gateway's own router, adapter, execution and route serve the request, in
process; only the engine is real. The engine has to read the prompt the
gateway was sent: as many prompt tokens as it counts for the same prompt sent
to it directly, the same most likely first token, and the prompt itself when
it is echoed. A chat template would add tokens and show in the echo. Every
OpenAI completions feature the gateway forwards has to come back in OpenAI's
shape. Whole answers are not compared: an engine busy with other requests can
answer the same greedy request differently, since its numerics depend on the
batch (seen on a live SGLang engine: three answers to eight requests).

Needs an OpenAI-compatible engine, or a proxy in front of one::

    TEXT_COMPLETIONS_ENGINE_URL=http://127.0.0.1:8016/v1 \\
    TEXT_COMPLETIONS_ENGINE_MODEL=humain-ai/ALLaM-7B-Instruct-preview \\
    TEXT_COMPLETIONS_ENGINE_KIND=vllm \\
    TEXT_COMPLETIONS_ENGINE_KEY_FILE=~/.config/engine-key \\
    uv run pytest -m external tests/external/test_text_completions_engine.py

Skipped unless ``TEXT_COMPLETIONS_ENGINE_URL`` is set. The key, if the server
takes one, is read from the file, so it is in no argument or environment.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.adapters.base import ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.http import AsyncHTTPClient
from serving.servers.auth import verify_api_key
from serving.servers.deps import AppServices
from serving.servers.middleware.error import install_error_handlers
from serving.servers.routers import compat, completions

pytest_plugins = ["tests.fixtures.server_app"]

ENGINE = os.environ.get("TEXT_COMPLETIONS_ENGINE_URL", "").rstrip("/")
UPSTREAM_MODEL = os.environ.get("TEXT_COMPLETIONS_ENGINE_MODEL", "")
KIND = os.environ.get("TEXT_COMPLETIONS_ENGINE_KIND", "vllm")
KEY_FILE = os.environ.get("TEXT_COMPLETIONS_ENGINE_KEY_FILE", "")

pytestmark = [
    pytest.mark.external,
    pytest.mark.asyncio,
    pytest.mark.skipif(not ENGINE, reason="TEXT_COMPLETIONS_ENGINE_URL is not set"),
]

MODEL = "engine-under-test"
PROMPT = "The capital of France is"
#: Several stream frames.
MAX_TOKENS = 8


def _key() -> str | None:
    if not KEY_FILE:
        return None
    return pathlib.Path(KEY_FILE).expanduser().read_text().strip() or None


def _app(mock_db_pools: Any, mock_log_store: Any, http: AsyncHTTPClient) -> FastAPI:
    key = _key()
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id=MODEL,
            name=MODEL,
            provider=KIND,
            base_url=ENGINE,
            provider_model_id=UPSTREAM_MODEL,
            api_key=key,
            include_usage_in_stream=True,
            supported_params=["temperature", "max_tokens", "stop", "stream"],
            pricing={"prompt": "1", "completion": "2"},
        )
    )
    adapter.registered_kind = KIND
    # Each test runs in its own event loop, and the shared client is bound to the first.
    adapter.http = http
    router = FixedRouter()
    router.register_route(MODEL, [(adapter, 1.0)])
    app = FastAPI()
    install_error_handlers(app)
    app.state.services = AppServices(
        router=router, db_pools=mock_db_pools, log_store=mock_log_store
    )
    app.include_router(compat.router)
    app.include_router(completions.router)
    app.dependency_overrides[verify_api_key] = lambda: {
        "user_id": "external-test",
        "role": "internal",
        "authenticated": True,
        "is_admin": False,
    }
    return app


async def _gateway(app: FastAPI, body: dict[str, Any]) -> httpx.Response:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://gateway", timeout=900
    ) as client:
        return await client.post("/v1/completions", json={"model": MODEL, **body})


async def _engine(body: dict[str, Any]) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {key}"} if (key := _key()) else {}
    async with httpx.AsyncClient(timeout=900) as client:
        response = await client.post(
            f"{ENGINE}/completions", json={"model": UPSTREAM_MODEL, **body}, headers=headers
        )
    response.raise_for_status()
    return response.json()


@pytest.fixture
async def app(mock_db_pools, mock_log_store):
    # A cold on-demand engine takes minutes to load: woken here, directly.
    await _engine({"prompt": PROMPT, "max_tokens": 1})
    http = AsyncHTTPClient()
    try:
        yield _app(mock_db_pools, mock_log_store, http)
    finally:
        await http.close()


async def test_the_engine_reads_the_prompt_as_sent_and_answers_in_openais_shape(app):
    greedy = {"prompt": PROMPT, "max_tokens": MAX_TOKENS, "temperature": 0.0, "logprobs": 1}

    direct = await _engine(greedy)
    response = await _gateway(app, greedy)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["object"] == "text_completion"
    assert body["id"].startswith("cmpl-")
    assert body["model"] == MODEL
    (choice,) = body["choices"]
    assert choice["text"]
    assert choice["finish_reason"] in ("stop", "length")
    assert body["usage"]["prompt_tokens"] == direct["usage"]["prompt_tokens"]
    first = choice["logprobs"]["tokens"][0]
    assert first == direct["choices"][0]["logprobs"]["tokens"][0]
    assert body["usage"]["completion_tokens"] == len(choice["logprobs"]["tokens"])


async def test_a_stream_is_answered_in_completions_chunks(app):
    greedy = {"prompt": PROMPT, "max_tokens": MAX_TOKENS, "temperature": 0.0}

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://gateway", timeout=900
    ) as client:
        response = await client.post(
            "/v1/completions", json={"model": MODEL, "stream": True, **greedy}
        )

    assert response.status_code == 200, response.text
    data = [line[6:] for line in response.text.splitlines() if line.startswith("data: ")]
    assert data[-1] == "[DONE]"
    chunks = [json.loads(item) for item in data[:-1]]
    assert all(chunk["object"] == "text_completion" for chunk in chunks)
    assert "".join(c["text"] for chunk in chunks for c in chunk["choices"])
    assert any(c["finish_reason"] for chunk in chunks for c in chunk["choices"])
    usage = [chunk["usage"] for chunk in chunks if chunk.get("usage")]
    assert usage
    assert usage[-1]["completion_tokens"] == MAX_TOKENS or any(
        c["finish_reason"] == "stop" for chunk in chunks for c in chunk["choices"]
    )


async def test_logprobs_come_back_in_the_completions_format(app):
    response = await _gateway(
        app, {"prompt": PROMPT, "max_tokens": 4, "temperature": 0.0, "logprobs": 2}
    )

    assert response.status_code == 200, response.text
    logprobs = response.json()["choices"][0]["logprobs"]
    tokens = logprobs["tokens"]
    assert tokens
    assert len(logprobs["token_logprobs"]) == len(tokens)
    assert len(logprobs["text_offset"]) == len(tokens)
    assert all(len(top) >= 1 for top in logprobs["top_logprobs"])


async def test_an_echo_returns_the_prompt_with_its_own_logprobs(app):
    """The engine echoes the prompt as it read it: a chat template would show here."""
    response = await _gateway(
        app, {"prompt": PROMPT, "max_tokens": 1, "temperature": 0.0, "echo": True, "logprobs": 1}
    )

    assert response.status_code == 200, response.text
    choice = response.json()["choices"][0]
    assert choice["text"].startswith(PROMPT)
    assert len(choice["logprobs"]["tokens"]) > response.json()["usage"]["completion_tokens"]


async def test_a_prompt_is_scored_with_no_completion(app):
    """``echo`` with a limit of 0: the prompt's own logprobs and nothing generated (vLLM)."""
    if KIND != "vllm":
        pytest.skip("SGLang refuses a limit of 0")
    scoring = {"prompt": PROMPT, "max_tokens": 0, "echo": True, "logprobs": 1, "temperature": 0.0}

    direct = await _engine(scoring)
    response = await _gateway(app, scoring)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["choices"][0]["text"] == PROMPT
    assert len(body["choices"][0]["logprobs"]["tokens"]) == body["usage"]["prompt_tokens"]
    # Billed as the engine counts it (vLLM counts one token it generates and drops).
    assert body["usage"]["completion_tokens"] == direct["usage"]["completion_tokens"]


async def test_a_token_id_prompt_reaches_the_engine_as_ids(app):
    response = await _gateway(app, {"prompt": [100, 200, 300], "max_tokens": 2})

    assert response.status_code == 200, response.text
    assert response.json()["usage"]["prompt_tokens"] == 3


async def test_the_log_row_bills_the_engines_usage(app, mock_log_store):
    response = await _gateway(app, {"prompt": PROMPT, "max_tokens": 3, "temperature": 0.0})
    assert response.status_code == 200, response.text

    for _ in range(200):
        if mock_log_store.log_request.call_count:
            break
        await asyncio.sleep(0.01)
    row = mock_log_store.log_request.call_args.kwargs
    assert row["metadata"]["surface"] == "completions"
    assert row["usage"]["completion_tokens"] == response.json()["usage"]["completion_tokens"]
    assert row["usage"]["prompt_tokens"] == response.json()["usage"]["prompt_tokens"]
