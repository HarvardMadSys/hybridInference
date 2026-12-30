"""Integration tests for /v1/chat/completions aligned with current server.

Covers non-streaming and streaming flows, model-not-found, invalid payload,
and fallback behavior using injected services.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from fastapi import FastAPI, status
from httpx import ASGITransport, AsyncClient

from routing.model_router_registry import ModelRouterRegistry
from routing.routers import (
    AllCircuitsOpenError,
    FixedRouter,
    ProviderPinError,
    UnsupportedInputModalityError,
)
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.servers.deps import AppServices
from serving.servers.middleware.error import install_error_handlers
from serving.servers.middleware.request_log import RequestLogMiddleware
from serving.servers.routers import compat, completions, health, models
from serving.servers.routers.completions_logging import CompletionsLogger
from serving.stream import done_sentinel, make_final_usage_chunk
from tests.fixtures.completions import (
    DummyAdapter,
    VisibilityResolver,
    _mk_cfg,
    _wait_for_db_log_kwargs,
)
from tests.fixtures.upstream_errors import answer_with_a_web_page

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


from serving.servers.auth import verify_api_key


@pytest.fixture(autouse=True)
def disable_auth_for_completions_tests(monkeypatch):
    """Disable auth for routing-focused completions tests."""
    from serving.config.settings import get_settings

    get_settings.cache_clear()
    monkeypatch.setattr("serving.servers.auth.is_user_auth_enabled", lambda: False)
    yield
    get_settings.cache_clear()


class ThinkingDeltaAdapter(BaseAdapter):
    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        return self.format_response(content="answer", model=self.config.id)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[dict[str, Any] | str, None]:
        thinking_chunk = {
            "id": "chatcmpl-thinking",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": self.config.id,
            "choices": [
                {
                    "index": 0,
                    "delta": {"thinking": "Thinking in alternate field..."},
                    "finish_reason": None,
                }
            ],
        }
        yield thinking_chunk
        yield self.format_stream_chunk(model=self.config.id, content="answer")
        yield make_final_usage_chunk(
            model=self.config.id,
            messages=messages,
            total_content="Thinking in alternate field...answer",
        )
        yield done_sentinel()


class SplitToolCallNameAdapter(BaseAdapter):
    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        raise RuntimeError("not implemented")

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[dict[str, Any] | str, None]:
        yield {
            "id": "tool-1",
            "object": "chat.completion.chunk",
            "created": 123,
            "model": "gpt-4",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "get_", "arguments": '{"city'},
                            }
                        ]
                    },
                    "finish_reason": None,
                }
            ],
        }
        yield {
            "id": "tool-1",
            "object": "chat.completion.chunk",
            "created": 123,
            "model": "gpt-4",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {"name": "weather", "arguments": '":"Boston"}'},
                            }
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ],
        }
        yield make_final_usage_chunk(model=self.config.id, messages=messages, total_content="")
        yield done_sentinel()


class FailingAdapter(BaseAdapter):
    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        raise RuntimeError("Primary adapter failed")

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[str, None]:
        raise RuntimeError("Primary adapter failed")
        if False:  # pragma: no cover
            yield ""


class AdapterWithReasoningContent(BaseAdapter):
    """Adapter that emits reasoning_content field like Zhipu GLM-4.6."""

    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        content = params.get("content", "Test response")
        resp = self.format_response(
            content=content,
            model=self.config.id,
            reasoning_content="Let me think through this carefully.",
        )
        return resp

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[dict[str, Any] | str, None]:
        # Emit a chunk with reasoning_content (non-standard field)
        yield {
            "id": "test-123",
            "object": "chat.completion.chunk",
            "created": 1234567890,
            "model": self.config.id,
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": "", "reasoning_content": "\n"},
                    "finish_reason": None,
                }
            ],
        }

        # Emit normal content chunks
        yield self.format_stream_chunk(model=self.config.id, content="Test ")
        yield self.format_stream_chunk(model=self.config.id, content="response")
        yield make_final_usage_chunk(
            model=self.config.id, messages=messages, total_content="Test response"
        )
        yield done_sentinel()


class RoutingAwareAdapter(BaseAdapter):
    """Adapter that returns explicit internal routing metadata."""

    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        response = self.format_response(content="Synthetic response", model=self.config.id)
        response["_routing"] = {
            "provider": self.config.provider,
            "base_url": self.config.base_url,
        }
        return response

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[str, None]:
        yield self.format_stream_chunk(model=self.config.id, content="Synthetic ")
        yield self.format_stream_chunk(model=self.config.id, content="response")
        yield done_sentinel()


@pytest.fixture
async def completions_app(monkeypatch, mock_db_pools, mock_log_store) -> FastAPI:
    """Create a FastAPI app with completions/compat routers and injected services.

    Note: We set app.state.services directly to avoid relying on lifespan handling
    in the test transport.
    """

    # Disable auth for routing-focused tests to avoid auth noise.
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")

    router = FixedRouter()
    router.register_route("gpt-4", [(DummyAdapter(_mk_cfg("gpt-4")), 1.0)])

    app = FastAPI(title="Test Completions App")
    # Inject services on state directly (no lifespan dependency in tests)
    app.state.services = AppServices(  # type: ignore[attr-defined]
        router=router,
        db_pools=mock_db_pools,
        log_store=mock_log_store,
    )

    install_error_handlers(app)
    app.include_router(health.router)
    app.include_router(models.router)
    app.include_router(completions.router)
    app.include_router(compat.router)
    return app


@pytest.fixture
async def completions_client(completions_app: FastAPI) -> AsyncGenerator[AsyncClient, None]:
    transport = ASGITransport(app=completions_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_source_pricing_unavailable_is_503_before_any_upstream_usage(
    completions_client, completions_app, monkeypatch, stream
):
    from serving.utils import context as req_ctx

    adapter = completions_app.state.services.router.routes["gpt-4"].adapters[0][0]
    adapter.config.pricing_source = {"provider": "deepseek", "model": "deepseek-flash"}
    dispatched = AsyncMock()
    monkeypatch.setattr(adapter, "chat_completion", dispatched)
    monkeypatch.setattr(adapter, "stream_chat_completion", dispatched)
    with req_ctx.push(pricing_snapshot=None):
        response = await completions_client.post(
            "/v1/chat/completions",
            json={
                "model": "gpt-4",
                "messages": [{"role": "user", "content": "Hi"}],
                "stream": stream,
            },
        )
    assert response.status_code == 503
    dispatched.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        pytest.param("plain", id="plain"),
        # Under ``force_chat_completions_streaming`` a non-stream request is served
        # by streaming upstream and buffering the reply, so a pre-first-byte
        # upstream error becomes a *fresh* ``HTTPException`` carrying no
        # ``_routing``. The stream generator resolves the label in a reader task
        # whose context copy dies with it, so it hands the label over as an
        # attribute and the handler publishes it in the request's own context:
        # publishing inside the generator type-checks, reads as a fix, and does
        # nothing.
        pytest.param("forced_stream", id="forced-streaming"),
        # ``stream: true`` relays a pre-first-byte upstream 401 as a 401 now that
        # the SSE path holds its first byte back (the 200 used to be committed
        # before the upstream was asked); the same attribution rule applies.
        pytest.param("sse", id="sse-before-first-byte"),
    ],
)
async def test_upstream_401_reaches_the_request_log_attributed_and_at_info(
    monkeypatch, mock_db_pools, mock_log_store, caplog, mode
):
    """A relayed upstream 401 must not be filed as a routine auth challenge.

    Regression for a production outage: a local proxy answered 401 to 100% of
    requests for an hour and the only artifact was a DEBUG line, because
    ``RequestLogMiddleware`` sees a status code and could not tell the gateway's
    own auth challenge from an upstream refusing the gateway's credential. Two
    halves fix it — the handler republishes the upstream attribution into
    ``req_ctx`` once the ``req_ctx.push`` scope around the adapter call has
    unwound, and the middleware demotes only *unattributed* 401s — and the second
    is a no-op without the first. So this drives the real route, on every way a
    chat request is served, instead of restating either half on a hand-written one.
    """
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")

    class _Unauthorized(Exception):
        """An upstream credential rejection, as aiohttp surfaces it."""

        status = 401

    class RejectingAdapter(BaseAdapter):
        async def chat_completion(self, messages: list[dict[str, Any]], **params):
            raise _Unauthorized("HTTP 401: invalid api key")

        async def stream_chat_completion(
            self, messages: list[dict[str, Any]], **params
        ) -> AsyncGenerator[str, None]:
            raise _Unauthorized("HTTP 401: invalid api key")
            if False:  # pragma: no cover
                yield ""

    cfg = ModelConfig(
        id="diffusiongemma",
        name="diffusiongemma",
        provider="diffusiongemma-local",
        base_url="http://localhost:8002/v1",
        context_length=8192,
        max_output_length=4096,
        supported_params=["temperature", "max_tokens"],
    )
    router = FixedRouter()
    router.register_route("diffusiongemma", [(RejectingAdapter(cfg), 1.0)])

    forced_streaming = MagicMock()
    forced_streaming.get_bool = AsyncMock(return_value=True)

    app = FastAPI(title="Upstream 401 App")
    app.state.services = AppServices(  # type: ignore[attr-defined]
        router=router,
        db_pools=mock_db_pools,
        log_store=mock_log_store,
        runtime_settings=forced_streaming if mode == "forced_stream" else None,
    )
    install_error_handlers(app)
    app.include_router(completions.router)
    app.add_middleware(RequestLogMiddleware)

    transport = ASGITransport(app=app)
    with caplog.at_level(logging.INFO, logger="serving.servers.middleware.request_log"):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "diffusiongemma",
                    "messages": [{"role": "user", "content": "Hi"}],
                    "stream": mode == "sse",
                },
            )

    assert resp.status_code == status.HTTP_401_UNAUTHORIZED
    assert resp.json()["error"]["code"] == 401

    records = [r for r in caplog.records if r.getMessage() == "http_request"]
    assert len(records) == 1, "expected exactly one request log line"
    record = records[0]
    assert record.status_code == 401
    # The handler published the failing upstream, so the middleware can tell this
    # from a gateway-issued challenge and keeps it at INFO instead of DEBUG.
    assert record.provider == "diffusiongemma-local"
    assert record.levelno == logging.INFO


def _content_from_sse_lines(lines: list[str]) -> str:
    content_parts: list[str] = []
    for line in lines:
        if not line.startswith("data: ") or line == "data: [DONE]":
            continue
        chunk = json.loads(line[6:])
        choices = chunk.get("choices") or []
        if not choices:
            continue
        delta = choices[0].get("delta") or {}
        content_parts.append(delta.get("content") or "")
    return "".join(content_parts)


@pytest.mark.asyncio
async def test_forced_streaming_buffers_thinking_delta_into_reasoning_content(monkeypatch):
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    runtime_settings = MagicMock()
    runtime_settings.get_bool = AsyncMock(return_value=True)

    router = FixedRouter()
    router.register_route(
        "thinking-model", [(ThinkingDeltaAdapter(_mk_cfg("thinking-model")), 1.0)]
    )

    app = FastAPI(title="Forced Streaming Thinking App")
    app.state.services = AppServices(
        router=router,
        log_store=None,
        runtime_settings=runtime_settings,
    )
    install_error_handlers(app)
    app.include_router(completions.router)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/v1/chat/completions",
            json={
                "model": "thinking-model",
                "messages": [{"role": "user", "content": "Hi"}],
                "stream": False,
            },
        )

    assert resp.status_code == status.HTTP_200_OK
    body = resp.json()
    message = body["choices"][0]["message"]
    assert message["content"] == "answer"
    assert message["reasoning_content"] == "Thinking in alternate field..."


@pytest.mark.asyncio
async def test_runtime_forced_buffered_probe_preserves_provider_header():
    from serving.servers.auth import verify_api_key

    runtime_settings = MagicMock()
    runtime_settings.get_bool = AsyncMock(return_value=True)
    router = FixedRouter()
    cfg = _mk_cfg("gpt-4")
    cfg.provider = "single-provider"
    router.register_route("gpt-4", [(DummyAdapter(cfg), 1.0)])

    app = FastAPI(title="Forced Buffered Probe Header App")
    app.state.services = AppServices(
        router=router,
        log_store=None,
        runtime_settings=runtime_settings,
    )
    install_error_handlers(app)
    app.include_router(completions.router)
    # X-Provider is exposed only to a trusted probe caller.
    app.dependency_overrides[verify_api_key] = lambda: {
        "user_id": "prober",
        "role": "internal",
        "authenticated": True,
    }

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/v1/chat/completions",
            headers={"X-Probe": "synthetic"},
            json={"model": "gpt-4", "messages": [{"role": "user", "content": "Hi"}]},
        )

    assert resp.status_code == status.HTTP_200_OK
    assert resp.headers["X-Provider"] == "single-provider"


@pytest.mark.asyncio
async def test_runtime_forced_buffered_stream_merges_split_tool_call_names():
    runtime_settings = MagicMock()
    runtime_settings.get_bool = AsyncMock(return_value=True)
    router = FixedRouter()
    router.register_route("gpt-4", [(SplitToolCallNameAdapter(_mk_cfg("gpt-4")), 1.0)])

    app = FastAPI(title="Forced Buffered Tool Call App")
    app.state.services = AppServices(
        router=router,
        log_store=None,
        runtime_settings=runtime_settings,
    )
    install_error_handlers(app)
    app.include_router(completions.router)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/v1/chat/completions",
            json={"model": "gpt-4", "messages": [{"role": "user", "content": "Hi"}]},
        )

    assert resp.status_code == status.HTTP_200_OK
    tool_call = resp.json()["choices"][0]["message"]["tool_calls"][0]
    assert tool_call["function"]["name"] == "get_weather"
    assert tool_call["function"]["arguments"] == '{"city":"Boston"}'


@pytest.mark.asyncio
async def test_runtime_forced_buffered_stream_preserves_all_circuits_open_503(
    monkeypatch,
    mock_log_store,
):
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    runtime_settings = MagicMock()
    runtime_settings.get_bool = AsyncMock(return_value=True)
    router = FixedRouter()
    adapter = DummyAdapter(_mk_cfg("circuit-open-model"))
    router.register_route("circuit-open-model", [(adapter, 1.0)])
    monkeypatch.setattr(router._health_registry, "allow_request", lambda _endpoint_id: False)

    app = FastAPI(title="Forced Buffered Circuit Open App")
    app.state.services = AppServices(
        router=router,
        log_store=mock_log_store,
        runtime_settings=runtime_settings,
    )
    install_error_handlers(app)
    app.include_router(completions.router)

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/v1/chat/completions",
            json={
                "model": "circuit-open-model",
                "messages": [{"role": "user", "content": "Hi"}],
            },
        )

    assert resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    db_kwargs = await _wait_for_db_log_kwargs(mock_log_store)
    assert db_kwargs is not None, "DB log_request should have been called on error path"
    assert db_kwargs["status_code"] == 503


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("refusal", "status_code"),
    [
        (AllCircuitsOpenError("every circuit is open"), 503),
        (ProviderPinError("the pinned provider is disabled"), 400),
        (UnsupportedInputModalityError(modalities=("image",)), 400),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else str(value),
)
async def test_a_plain_request_routing_refuses_is_logged_but_not_learned_from(
    monkeypatch, mock_log_store, refusal, status_code
):
    """Admin's requests must show an outage whether or not the caller streams."""
    router = FixedRouter()
    router.register_route("refused-model", [(DummyAdapter(_mk_cfg("refused-model")), 1.0)])
    monkeypatch.setattr(router, "chat_completion", AsyncMock(side_effect=refusal))
    observed = MagicMock()
    monkeypatch.setattr(CompletionsLogger, "record_routing_observation", observed)

    app = FastAPI(title="Refused Request App")
    app.state.services = AppServices(router=router, log_store=mock_log_store)
    install_error_handlers(app)
    app.include_router(completions.router)

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/v1/chat/completions",
            json={"model": "refused-model", "messages": [{"role": "user", "content": "Hi"}]},
        )

    assert resp.status_code == status_code
    db_kwargs = await _wait_for_db_log_kwargs(mock_log_store)
    assert db_kwargs is not None
    assert (db_kwargs["status_code"], db_kwargs["provider"]) == (status_code, "router")
    observed.assert_not_called()


@pytest.mark.asyncio
async def test_a_model_skipped_for_missing_configuration_says_so_to_an_admin(
    completions_app: FastAPI, completions_client: AsyncClient
):
    from serving.servers.auth import verify_api_key
    from serving.servers.model_availability import record_skipped_models, reset
    from serving.servers.registry import ModelLoadReport

    record_skipped_models(ModelLoadReport(skipped_models={"needs-key": []}))
    completions_app.dependency_overrides[verify_api_key] = lambda: {
        "user_id": "u-admin",
        "role": "admin",
        "authenticated": True,
    }
    try:
        resp = await completions_client.post(
            "/v1/chat/completions",
            json={"model": "needs-key", "messages": [{"role": "user", "content": "Hi"}]},
        )
    finally:
        reset()

    assert resp.status_code == status.HTTP_404_NOT_FOUND
    assert "configuration is incomplete" in resp.text
    assert "Contact the administrator" in resp.text


@pytest.mark.asyncio
async def test_unpublished_model_returns_404_before_routewise_router_lookup(
    completions_app: FastAPI,
):
    router = completions_app.state.services.router
    router.register_route(
        "staged-model",
        [(DummyAdapter(_mk_cfg("staged-model")), 1.0)],
        published=False,
    )
    model_router_registry = ModelRouterRegistry(
        models_config={},
        default_router_name="routewise",
        shared_fixed_router=router,
    )
    assert model_router_registry.get_router_name("staged-model") == "routewise"
    get_router = MagicMock(wraps=model_router_registry.get_router)
    model_router_registry.get_router = get_router
    completions_app.state.services.model_router_registry = model_router_registry

    transport = ASGITransport(app=completions_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/v1/chat/completions",
            json={
                "model": "staged-model",
                "messages": [{"role": "user", "content": "Hi"}],
            },
        )

    assert resp.status_code == status.HTTP_404_NOT_FOUND
    get_router.assert_not_called()


@pytest.mark.asyncio
async def test_model_hidden_by_runtime_visibility_returns_404(completions_app: FastAPI):
    completions_app.state.services.model_visibility_resolver = VisibilityResolver(
        {"gpt-4": "admin"}
    )
    completions_app.dependency_overrides[verify_api_key] = lambda: {
        "user_id": "free-user",
        "role": "free",
        "authenticated": True,
        "is_admin": False,
    }

    transport = ASGITransport(app=completions_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/v1/chat/completions",
            json={"model": "gpt-4", "messages": [{"role": "user", "content": "Hi"}]},
        )

    assert resp.status_code == status.HTTP_404_NOT_FOUND
    assert "error" in resp.json()


@pytest.mark.asyncio
async def test_non_stream_failure_logged_even_when_observation_raises(
    monkeypatch,
    mock_log_store,
):
    """A throwing routing-observation update must not drop the error log.

    On the failure path ``record_routing_observation`` runs before the DB log is
    scheduled. An online-learning router's ``record_observation`` does real work
    and can raise; if it did, the failed request was previously dropped from
    ``api_logs`` entirely. It must still be persisted.
    """
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    cfg = _mk_cfg("gpt-4")
    cfg.provider = "primary"
    router = FixedRouter()
    router.register_route("gpt-4", [(FailingAdapter(cfg), 1.0)])
    # Mimic an online-learning router whose observation update raises.
    router.record_observation = MagicMock(side_effect=RuntimeError("observation boom"))

    app = FastAPI(title="Observation Throw App")
    app.state.services = AppServices(  # type: ignore[attr-defined]
        router=router,
        log_store=mock_log_store,
    )
    install_error_handlers(app)
    app.include_router(completions.router)

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/v1/chat/completions",
            json={"model": "gpt-4", "messages": [{"role": "user", "content": "Hi"}]},
        )

    # The failure still surfaces as a 5xx to the client...
    assert resp.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    # ...and the failed request is still persisted despite the observation throw.
    db_kwargs = await _wait_for_db_log_kwargs(mock_log_store)
    assert db_kwargs is not None, "DB log_request should have been called on error path"
    assert db_kwargs["status_code"] == 500
    assert db_kwargs["error"]


@pytest.mark.asyncio
async def test_probe_marker_ignored_when_auth_disabled(monkeypatch, mock_db_pools):
    """With auth disabled, no caller's probe marker is honoured.

    That deployment mode hands every anonymous caller the admin role, but an
    open API is not a verifiable monitor identity (fail-closed): the marked
    request logs like ordinary traffic and gets no X-Provider header.
    """
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")

    router = FixedRouter()
    router.register_route("gpt-4", [(RoutingAwareAdapter(_mk_cfg("gpt-4")), 1.0)])

    app = FastAPI(title="Auth-Disabled Probe Test")
    mock_log_store = MagicMock()
    mock_log_store.log_request = AsyncMock()
    app.state.services = AppServices(  # type: ignore[attr-defined]
        router=router,
        db_pools=mock_db_pools,
        log_store=mock_log_store,
    )
    install_error_handlers(app)
    app.include_router(completions.router)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/v1/chat/completions",
            json={"model": "gpt-4", "messages": [{"role": "user", "content": "Hi"}]},
            headers={"X-Probe": "synthetic"},
        )

    assert resp.status_code == status.HTTP_200_OK
    assert "X-Provider" not in resp.headers
    db_kwargs = await _wait_for_db_log_kwargs(mock_log_store)
    assert db_kwargs is not None, "the marker must not suppress logging on an open deployment"
    assert "synthetic_probe" not in db_kwargs["metadata"]


def _probe_app_with_user_ctx(user_ctx: dict[str, Any], mock_db_pools, mock_log_store) -> FastAPI:
    """App with a real route and a fixed authenticated caller context."""
    from serving.servers.auth import verify_api_key

    router = FixedRouter()
    router.register_route("gpt-4", [(RoutingAwareAdapter(_mk_cfg("gpt-4")), 1.0)])
    app = FastAPI(title="Probe Trust Test")
    app.state.services = AppServices(  # type: ignore[attr-defined]
        router=router,
        db_pools=mock_db_pools,
        log_store=mock_log_store,
    )
    install_error_handlers(app)
    app.include_router(completions.router)
    app.dependency_overrides[verify_api_key] = lambda: user_ctx
    return app


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user_ctx",
    [
        pytest.param(
            {"user_id": "free-user", "role": "free", "authenticated": True},
            id="free-key",
        ),
        pytest.param(
            {
                "user_id": "owner",
                "role": "internal",
                "authenticated": True,
                "agent_grant_id": "grant-1",
                "agent_job_id": "job-1",
            },
            id="agent-grant-with-internal-owner",
        ),
    ],
)
async def test_probe_marker_from_untrusted_caller_is_ignored(mock_db_pools, user_ctx):
    """X-Probe: synthetic from anyone but an authenticated internal/admin key
    is inert: the request is logged (untagged) and no X-Provider is exposed.
    The header is caller-controlled, so honouring it here would be a
    self-service opt-out from api_logs — and, for a grant, would hand that
    power to sandboxed agent code running under the owner's role.
    """
    mock_log_store = MagicMock()
    mock_log_store.log_request = AsyncMock()
    app = _probe_app_with_user_ctx(user_ctx, mock_db_pools, mock_log_store)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/v1/chat/completions",
            json={"model": "gpt-4", "messages": [{"role": "user", "content": "Hi"}]},
            headers={"X-Probe": "synthetic"},
        )

    assert resp.status_code == status.HTTP_200_OK
    assert "X-Provider" not in resp.headers
    db_kwargs = await _wait_for_db_log_kwargs(mock_log_store)
    assert db_kwargs is not None, "an untrusted probe marker must not suppress the log row"
    assert "synthetic_probe" not in db_kwargs["metadata"]


@pytest.mark.asyncio
async def test_trusted_probe_early_404_stays_consistent(mock_db_pools, caplog):
    """A trusted probe hitting an unknown model gets one coherent verdict.

    The trust decision is published to req_ctx *before* the early 404 exits,
    so the two noise controls agree: the api_logs row is suppressed AND
    RequestLogMiddleware demotes the request line to DEBUG. Publishing late
    (the original placement) suppressed the row while logging the line at
    INFO.
    """
    import logging as _logging

    mock_log_store = MagicMock()
    mock_log_store.log_request = AsyncMock()
    app = _probe_app_with_user_ctx(
        {"user_id": "prober", "role": "internal", "authenticated": True},
        mock_db_pools,
        mock_log_store,
    )
    app.add_middleware(RequestLogMiddleware)

    with caplog.at_level(_logging.DEBUG, logger="serving.servers.middleware.request_log"):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/v1/chat/completions",
                json={"model": "no-such-model", "messages": [{"role": "user", "content": "Hi"}]},
                headers={"X-Probe": "synthetic"},
            )

    assert resp.status_code == status.HTTP_404_NOT_FOUND
    # api_logs side: the 404 row is suppressed for a trusted probe.
    await asyncio.sleep(0.05)
    mock_log_store.log_request.assert_not_called()
    # request-line side: the middleware saw the published verdict and demoted.
    records = [r for r in caplog.records if r.getMessage() == "http_request"]
    assert records, "expected the middleware to emit a request line"
    assert all(r.levelno == _logging.DEBUG for r in records)


class _UsageRoutingAdapter(RoutingAwareAdapter):
    """RoutingAwareAdapter that also reports token usage."""

    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        response = await super().chat_completion(messages, **params)
        response["usage"] = {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}
        return response


@pytest.mark.asyncio
async def test_trusted_probe_suppresses_log_but_still_bills(mock_db_pools):
    """A trusted probe keeps its log suppression and X-Provider header, but the
    cost increment runs anyway: the marker affects noise, never money.
    """
    from serving.servers.auth import verify_api_key

    router = FixedRouter()
    router.register_route("gpt-4", [(_UsageRoutingAdapter(_mk_cfg("gpt-4")), 1.0)])
    mock_log_store = MagicMock()
    mock_log_store.log_request = AsyncMock()
    cost_tracker = MagicMock()
    cost_tracker.charge = MagicMock(side_effect=lambda **kwargs: kwargs["routing"])

    app = FastAPI(title="Trusted Probe Billing Test")
    app.state.services = AppServices(  # type: ignore[attr-defined]
        router=router,
        db_pools=mock_db_pools,
        log_store=mock_log_store,
        cost_tracker=cost_tracker,
    )
    install_error_handlers(app)
    app.include_router(completions.router)
    app.dependency_overrides[verify_api_key] = lambda: {
        "user_id": "prober",
        "role": "internal",
        "authenticated": True,
    }

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/v1/chat/completions",
            json={"model": "gpt-4", "messages": [{"role": "user", "content": "Hi"}]},
            headers={"X-Probe": "synthetic"},
        )

    assert resp.status_code == status.HTTP_200_OK
    assert resp.headers.get("X-Provider") == "test"
    mock_log_store.log_request.assert_not_called()
    cost_tracker.charge.assert_called_once()
    inc_kwargs = cost_tracker.charge.call_args.kwargs
    assert inc_kwargs["prompt_tokens"] == 7
    assert inc_kwargs["completion_tokens"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "shows_reasoning"),
    [
        pytest.param({"X-Reasoning-Passthrough": "false"}, False, id="strict-strips"),
        pytest.param({}, True, id="visible-by-default"),
    ],
)
async def test_reasoning_content_passthrough_in_streaming(
    monkeypatch, mock_db_pools, headers, shows_reasoning
):
    """X-Reasoning-Passthrough: false strips reasoning_content from streaming output;
    by default it is preserved. The content arrives intact either way."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")

    router = FixedRouter()
    router.register_route("glm-4.6", [(AdapterWithReasoningContent(_mk_cfg("glm-4.6")), 1.0)])

    app = FastAPI(title="Test Streaming Reasoning Passthrough")
    app.state.services = AppServices(  # type: ignore[attr-defined]
        router=router,
        db_pools=mock_db_pools,
    )
    install_error_handlers(app)
    app.include_router(completions.router)

    transport = ASGITransport(app=app)
    async with (
        AsyncClient(transport=transport, base_url="http://test") as client,
        client.stream(
            "POST",
            "/v1/chat/completions",
            json={
                "model": "glm-4.6",
                "messages": [{"role": "user", "content": "Hi"}],
                "stream": True,
            },
            headers=headers,
        ) as resp,
    ):
        assert resp.status_code == status.HTTP_200_OK
        lines: list[str] = []
        async for line in resp.aiter_lines():
            if line.startswith("data: "):
                lines.append(line)

    deltas = [
        json.loads(line[6:])["choices"][0]["delta"]
        for line in lines
        if line != "data: [DONE]" and line != "data: {}"
    ]
    assert any("reasoning_content" in delta for delta in deltas) is shows_reasoning
    assert "".join(delta.get("content", "") for delta in deltas) == "Test response"


# ---------------------------------------------------------------------------
# Admin-only enforcement tests for /v1/chat/completions
# ---------------------------------------------------------------------------


def _build_admin_gate_app(user_ctx: dict, mock_db_pools) -> FastAPI:
    """Build test app with an admin_only model and injected user_ctx."""
    router_exec = FixedRouter()
    router_exec.register_route("public-model", [(DummyAdapter(_mk_cfg("public-model")), 1.0)])
    router_exec.register_route(
        "secret-model", [(DummyAdapter(_mk_cfg("secret-model")), 1.0)], admin_only=True
    )

    app = FastAPI()
    app.state.services = AppServices(
        router=router_exec,
        db_pools=mock_db_pools,
    )
    install_error_handlers(app)
    app.dependency_overrides[verify_api_key] = lambda: user_ctx
    app.include_router(completions.router)
    return app


@pytest.mark.asyncio
async def test_admin_only_rejected_for_non_admin(mock_db_pools):
    """Non-admin user calling admin_only model gets 404."""
    app = _build_admin_gate_app(
        {"user_id": "user1", "authenticated": True, "is_admin": False},
        mock_db_pools,
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/v1/chat/completions",
            json={"model": "secret-model", "messages": [{"role": "user", "content": "Hi"}]},
        )
        assert resp.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.asyncio
async def test_admin_only_allowed_for_admin(mock_db_pools):
    """Admin user calling admin_only model gets 200."""
    app = _build_admin_gate_app(
        {"user_id": "admin1", "authenticated": True, "is_admin": True, "role": "admin"},
        mock_db_pools,
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/v1/chat/completions",
            json={"model": "secret-model", "messages": [{"role": "user", "content": "Hi"}]},
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["choices"][0]["message"]["content"] == "Test response"


# ---------------------------------------------------------------------------
# TTFT (Time To First Token) tests
# ---------------------------------------------------------------------------


class SlowStartAdapter(BaseAdapter):
    """Adapter that stalls before the first visible chunk."""

    def __init__(self, config: ModelConfig, delay_s: float = 0.05) -> None:
        super().__init__(config)
        self.delay_s = delay_s

    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        return self.format_response(content="late", model=self.config.id)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[str, None]:
        await asyncio.sleep(self.delay_s)
        yield self.format_stream_chunk(model=self.config.id, content="late")
        yield make_final_usage_chunk(model=self.config.id, messages=messages, total_content="late")
        yield done_sentinel()


class ToolCallsOnlyAdapter(BaseAdapter):
    """Adapter that emits reasoning followed by tool calls and no text."""

    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        return self.format_response(content="", model=self.config.id)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[dict[str, Any] | str, None]:
        reasoning_chunk = {
            "id": "chatcmpl-tool-reasoning",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": self.config.id,
            "choices": [
                {
                    "index": 0,
                    "delta": {"reasoning_content": "Thinking about which file to inspect..."},
                    "finish_reason": None,
                }
            ],
        }
        yield reasoning_chunk
        yield self.format_tool_chunk(
            tool_calls=[
                {
                    "index": 0,
                    "id": "call_read_file_1",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": '{"path":"app/main.py"}',
                    },
                }
            ],
            model=self.config.id,
        )
        yield make_final_usage_chunk(
            model=self.config.id,
            messages=messages,
            total_content="",
            finish_reason="tool_calls",
        )
        yield done_sentinel()


class TrueEmptyTerminalAdapter(BaseAdapter):
    """Adapter that ends after reasoning without content or tool calls."""

    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        return self.format_response(content="", model=self.config.id)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[dict[str, Any] | str, None]:
        reasoning_chunk = {
            "id": "chatcmpl-empty-terminal",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": self.config.id,
            "choices": [
                {
                    "index": 0,
                    "delta": {"reasoning_content": "I am thinking, but never answering."},
                    "finish_reason": None,
                }
            ],
        }
        yield reasoning_chunk
        yield make_final_usage_chunk(model=self.config.id, messages=messages, total_content="")
        yield done_sentinel()


class UpstreamStatusErrorAdapter(BaseAdapter):
    """Adapter that raises an upstream HTTP status during streaming."""

    def __init__(
        self, config: ModelConfig, status_code: int, error_body: str | None = None
    ) -> None:
        super().__init__(config)
        self.status_code = status_code
        self.error_body = error_body

    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        raise RuntimeError("not implemented")

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[str, None]:
        exc = aiohttp.ClientResponseError(
            request_info=MagicMock(real_url="http://upstream.test/v1/chat/completions"),
            history=(),
            status=self.status_code,
            message="Service Unavailable",
            headers=None,
        )
        if self.error_body is not None:
            exc.error_body = self.error_body
        raise exc
        if False:  # pragma: no cover
            yield ""


def _build_ttft_app(model_id: str, adapter: BaseAdapter, mock_log_store, monkeypatch) -> FastAPI:
    """Build a minimal app for TTFT testing."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")

    router = FixedRouter()
    router.register_route(model_id, [(adapter, 1.0)])

    app = FastAPI(title="TTFT Test")
    app.state.services = AppServices(
        router=router,
        log_store=mock_log_store,
    )
    install_error_handlers(app)
    app.include_router(completions.router)
    return app


@pytest.mark.asyncio
async def test_an_upstream_answering_with_a_web_page_is_a_502(monkeypatch, mock_log_store):
    """A 200 that is not JSON is an upstream fault: to the client, the log and the key pool."""
    answer_with_a_web_page(monkeypatch)
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="web-page",
            name="web-page",
            provider="p",
            base_url="https://upstream.invalid/v1",
            api_keys=["k1"],
        )
    )
    app = _build_ttft_app("web-page", adapter, mock_log_store, monkeypatch)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "web-page", "messages": [{"role": "user", "content": "Hi"}]},
        )

    assert response.status_code == 502
    assert response.json()["error"]["code"] == 502
    logged = await _wait_for_db_log_kwargs(mock_log_store)
    assert logged is not None
    assert logged["status_code"] == 502
    # Counted against the key, not as a success that clears its failures.
    assert adapter._key_pool is not None
    assert adapter._key_pool._keys[0].consecutive_failures == 1


@pytest.mark.asyncio
async def test_keepalive_emitted_without_cancelling_upstream(monkeypatch, mock_log_store):
    """A long gap before the first chunk should emit keepalive comments and still deliver output."""
    app = _build_ttft_app(
        "slow-start",
        SlowStartAdapter(_mk_cfg("slow-start"), delay_s=0.05),
        mock_log_store,
        monkeypatch,
    )

    # Keepalive lives in StreamSession (completions_stream).
    from serving.servers.routers import completions_stream

    monkeypatch.setattr(completions_stream, "_KEEPALIVE_INTERVAL", 0.01)

    transport = ASGITransport(app=app)
    async with (
        AsyncClient(transport=transport, base_url="http://test") as client,
        client.stream(
            "POST",
            "/v1/chat/completions",
            json={
                "model": "slow-start",
                "messages": [{"role": "user", "content": "Hi"}],
                "stream": True,
            },
        ) as resp,
    ):
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines()]

    assert any(line == ": keepalive" for line in lines), "expected an SSE keepalive comment"
    data_lines = [line for line in lines if line.startswith("data: ")]
    content = "".join(
        json.loads(line[6:])["choices"][0]["delta"].get("content", "")
        for line in data_lines
        if line != "data: [DONE]" and line != "data: {}"
    )
    assert content == "late"


@pytest.mark.asyncio
async def test_tool_calls_only_stream_is_not_classified_as_empty(
    monkeypatch, mock_log_store, caplog
):
    """Tool-calls-only streams are valid output and should not trigger empty-output warnings."""
    app = _build_ttft_app(
        "tool-only",
        ToolCallsOnlyAdapter(_mk_cfg("tool-only")),
        mock_log_store,
        monkeypatch,
    )

    transport = ASGITransport(app=app)
    with caplog.at_level(logging.WARNING):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            async with client.stream(
                "POST",
                "/v1/chat/completions",
                json={
                    "model": "tool-only",
                    "messages": [{"role": "user", "content": "Inspect this file"}],
                    "stream": True,
                },
            ) as resp:
                assert resp.status_code == 200
                lines = [line async for line in resp.aiter_lines() if line.startswith("data: ")]

    tool_deltas = []
    for line in lines:
        if line == "data: [DONE]" or line == "data: {}":
            continue
        payload = json.loads(line[6:])
        if payload.get("choices"):
            delta = payload["choices"][0].get("delta", {})
            if delta.get("tool_calls"):
                tool_deltas.extend(delta["tool_calls"])

    assert tool_deltas, "expected at least one streamed tool call delta"
    assert not any(
        "no visible content or tool_calls" in record.getMessage() for record in caplog.records
    )

    db_kwargs = await _wait_for_db_log_kwargs(mock_log_store)
    assert db_kwargs is not None, "expected background DB logging to run"
    response = db_kwargs["response"]
    assert response["choices"][0]["message"]["content"] is None
    assert response["choices"][0]["message"]["tool_calls"]
    assert response["choices"][0]["finish_reason"] == "tool_calls"


@pytest.mark.asyncio
async def test_true_empty_terminal_stream_logs_warning_and_db_empty_response(
    monkeypatch, mock_log_store, caplog
):
    """Streams that end without content or tool calls should be classified as true empty output."""
    app = _build_ttft_app(
        "empty-terminal",
        TrueEmptyTerminalAdapter(_mk_cfg("empty-terminal")),
        mock_log_store,
        monkeypatch,
    )

    transport = ASGITransport(app=app)
    with caplog.at_level(logging.WARNING):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            async with client.stream(
                "POST",
                "/v1/chat/completions",
                json={
                    "model": "empty-terminal",
                    "messages": [{"role": "user", "content": "Hi"}],
                    "stream": True,
                },
                headers={"X-Reasoning-Passthrough": "true"},
            ) as resp:
                assert resp.status_code == 200
                lines = [line async for line in resp.aiter_lines() if line.startswith("data: ")]

    assert any(
        "no visible content or tool_calls" in record.getMessage() for record in caplog.records
    )
    # In passthrough mode, reasoning_content from upstream is visible
    assert any(
        "reasoning_content" in json.loads(line[6:])["choices"][0].get("delta", {})
        for line in lines
        if line not in {"data: [DONE]", "data: {}"} and json.loads(line[6:]).get("choices")
    )

    db_kwargs = await _wait_for_db_log_kwargs(mock_log_store)
    assert db_kwargs is not None, "expected background DB logging to run"
    response = db_kwargs["response"]
    assert response["choices"][0]["message"]["content"] is None
    assert "tool_calls" not in response["choices"][0]["message"]


@pytest.mark.asyncio
async def test_a_buffered_reply_is_logged_with_the_reasoning_its_client_declined(mock_log_store):
    """The row's output flags are read from it: a reply cut off while reasoning isn't empty."""

    class ReasoningOnlyAdapter(DummyAdapter):
        async def chat_completion(self, messages, **params):
            message = {"role": "assistant", "content": None, "reasoning_content": "Let me see."}
            return {
                "id": "x",
                "object": "chat.completion",
                "created": 0,
                "model": self.config.id,
                "choices": [{"index": 0, "message": message, "finish_reason": "length"}],
            }

    router = FixedRouter()
    router.register_route("m", [(ReasoningOnlyAdapter(_mk_cfg("m")), 1.0)])
    app = FastAPI(title="Declined Reasoning App")
    app.state.services = AppServices(router=router, log_store=mock_log_store)
    install_error_handlers(app)
    app.include_router(completions.router)

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        reply = await client.post(
            "/v1/chat/completions",
            json={"model": "m", "messages": [{"role": "user", "content": "Hi"}]},
            headers={"X-Reasoning-Passthrough": "false"},
        )

    assert "reasoning_content" not in reply.json()["choices"][0]["message"]
    db_kwargs = await _wait_for_db_log_kwargs(mock_log_store)
    assert db_kwargs is not None
    assert "reasoning_content" not in db_kwargs["response"]["choices"][0]["message"]
    unfiltered = db_kwargs["unfiltered_response"]["choices"][0]["message"]
    assert unfiltered["reasoning_content"] == "Let me see."


@pytest.mark.asyncio
async def test_an_online_reply_is_logged_with_its_logprobs(mock_log_store):
    """Only a batch item's row leaves them out: its batch item stores them (bounded_log)."""
    logprobs = {"content": [{"token": "Hi", "logprob": -0.5, "bytes": [72, 105]}]}

    class LogprobsAdapter(DummyAdapter):
        async def chat_completion(self, messages, **params):
            reply = await super().chat_completion(messages, **params)
            reply["choices"][0]["logprobs"] = logprobs
            return reply

    router = FixedRouter()
    router.register_route("m", [(LogprobsAdapter(_mk_cfg("m")), 1.0)])
    app = FastAPI(title="Online Logprobs App")
    app.state.services = AppServices(router=router, log_store=mock_log_store)
    install_error_handlers(app)
    app.include_router(completions.router)

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        reply = await client.post(
            "/v1/chat/completions",
            json={"model": "m", "messages": [{"role": "user", "content": "Hi"}], "logprobs": True},
        )

    assert reply.json()["choices"][0]["logprobs"] == logprobs
    db_kwargs = await _wait_for_db_log_kwargs(mock_log_store)
    assert db_kwargs is not None
    assert db_kwargs["response"]["choices"][0]["logprobs"] == logprobs
    assert db_kwargs["unfiltered_response"]["choices"][0]["logprobs"] == logprobs


@pytest.mark.asyncio
async def test_streaming_upstream_error_body_logged_to_db(monkeypatch, mock_log_store):
    """Streaming upstream HTTP errors should persist the upstream body for operators."""
    upstream_body = (
        '{"error":{"message":"cliproxy queue overloaded",'
        '"type":"server_error","api_key":"sk-secret"}}'
    )
    app = _build_ttft_app(
        "upstream-body-model",
        UpstreamStatusErrorAdapter(
            _mk_cfg("upstream-body-model"), status_code=503, error_body=upstream_body
        ),
        mock_log_store,
        monkeypatch,
    )

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with (
        AsyncClient(transport=transport, base_url="http://test") as client,
        client.stream(
            "POST",
            "/v1/chat/completions",
            json={
                "model": "upstream-body-model",
                "messages": [{"role": "user", "content": "Hi"}],
                "stream": True,
            },
        ) as resp,
    ):
        assert resp.status_code == 503
        client_body = (await resp.aread()).decode()

    db_kwargs = await _wait_for_db_log_kwargs(mock_log_store)
    assert db_kwargs is not None, "DB log_request should have been called on error path"
    assert "cliproxy queue overloaded" in db_kwargs["error"]
    assert "upstream_body=" in db_kwargs["error"]
    assert "sk-secret" not in db_kwargs["error"]
    # What the client reads is the session's scrubbed message, never the raw body.
    assert "sk-secret" not in client_body


@pytest.mark.asyncio
async def test_streaming_upstream_client_error_returns_real_status(monkeypatch, mock_log_store):
    """A 4xx the upstream answered before streaming reaches the client as that 4xx.

    The case that paged a downstream gateway: a caller's malformed tool schema,
    rejected by SGLang in ~100ms. As a 200 whose stream ends in an error frame
    with no [DONE], a gateway in front read it as a truncated generation and
    scored it against this endpoint; as a 400 it is a client error there too.
    """
    upstream_body = (
        '{"object":"error","message":"Tool 0 function has invalid \'parameters\' '
        "schema: 'string' is not of type 'object', 'boolean'\",\"type\":\"BadRequestError\","
        '"param":null,"code":400}'
    )
    app = _build_ttft_app(
        "bad-tools-model",
        UpstreamStatusErrorAdapter(
            _mk_cfg("bad-tools-model"), status_code=400, error_body=upstream_body
        ),
        mock_log_store,
        monkeypatch,
    )

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with (
        AsyncClient(transport=transport, base_url="http://test") as client,
        client.stream(
            "POST",
            "/v1/chat/completions",
            json={
                "model": "bad-tools-model",
                "messages": [{"role": "user", "content": "Hi"}],
                "stream": True,
            },
        ) as resp,
    ):
        assert resp.status_code == 400
        assert not resp.headers.get("content-type", "").startswith("text/event-stream")
        body = json.loads(await resp.aread())

    assert body["error"]["code"] == 400
    # The upstream's own explanation survives, so the caller can fix the request.
    assert "invalid 'parameters' schema" in body["error"]["message"]
    db_kwargs = await _wait_for_db_log_kwargs(mock_log_store)
    assert db_kwargs is not None
    assert db_kwargs["status_code"] == 400


# ===========================================================================
# X-Route-Pin integration tests
# ===========================================================================


class _ProviderEchoAdapter(DummyAdapter):
    """Expose the selected provider in response content for pin assertions."""

    async def chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> dict[str, Any]:
        return self.format_response(content=self.config.provider, model=self.config.id)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> AsyncGenerator[str, None]:
        provider = self.config.provider
        yield self.format_stream_chunk(model=self.config.id, content=provider)
        yield make_final_usage_chunk(
            model=self.config.id,
            messages=messages,
            total_content=provider,
        )
        yield done_sentinel()


class _LegacyCustomRouter:
    """One-release custom strategy shape that accepts only arbitrary params."""

    def __init__(self) -> None:
        self.adapter = _ProviderEchoAdapter(
            ModelConfig(
                id="test-model",
                name="test-model",
                provider="custom",
                base_url="http://custom",
            )
        )
        self.chat_params: list[dict[str, Any]] = []
        self.stream_params: list[dict[str, Any]] = []

    async def chat_completion(
        self,
        model_id: str,
        messages: list[dict[str, Any]],
        **params: Any,
    ) -> dict[str, Any]:
        self.chat_params.append(dict(params))
        return await self.adapter.chat_completion(messages, **params)

    async def stream_chat_completion(
        self,
        model_id: str,
        messages: list[dict[str, Any]],
        **params: Any,
    ) -> AsyncGenerator[str, None]:
        self.stream_params.append(dict(params))
        async for chunk in self.adapter.stream_chat_completion(messages, **params):
            yield chunk

    def record_observation(self, _observation: Any) -> None:
        return None

    def get_provider_status(self) -> dict[str, dict[str, Any]]:
        return {}


@pytest.fixture
async def pin_app(monkeypatch, mock_db_pools, mock_log_store) -> FastAPI:
    """App with multi-provider routes for pin testing."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")  # all callers are admin

    router = FixedRouter()
    zai = _ProviderEchoAdapter(_mk_cfg("test-model"))
    zai.config = ModelConfig(
        id="test-model",
        name="test-model",
        provider="zai",
        base_url="http://zai",
        context_length=8192,
        max_output_length=4096,
    )
    ollama = _ProviderEchoAdapter(_mk_cfg("test-model"))
    ollama.config = ModelConfig(
        id="test-model",
        name="test-model",
        provider="ollama",
        base_url="http://ollama",
        context_length=8192,
        max_output_length=4096,
    )
    disabled = _ProviderEchoAdapter(_mk_cfg("test-model"))
    disabled.config = ModelConfig(
        id="test-model",
        name="test-model",
        provider="featherless",
        base_url="http://featherless",
        context_length=8192,
        max_output_length=4096,
    )
    router.register_route("test-model", [(zai, 0.8), (ollama, 0.2), (disabled, 0.0)])

    app = FastAPI()
    app.state.services = AppServices(
        router=router,
        db_pools=mock_db_pools,
    )
    install_error_handlers(app)
    app.include_router(completions.router)
    return app


@pytest.fixture
async def pin_client(pin_app: FastAPI) -> AsyncGenerator[AsyncClient, None]:
    transport = ASGITransport(app=pin_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


def _chat_body(model: str = "test-model", stream: bool = False) -> dict:
    return {"model": model, "messages": [{"role": "user", "content": "hi"}], "stream": stream}


@pytest.mark.asyncio
async def test_pin_bypasses_model_router_registry(
    pin_client: AsyncClient,
    pin_app: FastAPI,
):
    """A provider pin must never dispatch through the per-model strategy."""
    routewise_router = MagicMock(name="routewise_router")
    registry = MagicMock()
    registry.get_router.return_value = routewise_router
    pin_app.state.services.model_router_registry = registry

    resp = await pin_client.post(
        "/v1/chat/completions",
        json=_chat_body(),
        headers={"X-Route-Pin": "ollama"},
    )

    assert resp.status_code == 200
    assert resp.json()["choices"][0]["message"]["content"] == "ollama"
    registry.get_router.assert_not_called()
    routewise_router.chat_completion.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_unpinned_custom_strategy_does_not_receive_routing_options(
    pin_client: AsyncClient,
    pin_app: FastAPI,
    stream: bool,
):
    """Legacy custom strategies keep receiving only upstream request params."""
    custom_router = _LegacyCustomRouter()
    registry = MagicMock()
    registry.get_router.return_value = custom_router
    pin_app.state.services.model_router_registry = registry

    if stream:
        async with pin_client.stream(
            "POST",
            "/v1/chat/completions",
            json=_chat_body(stream=True),
        ) as resp:
            assert resp.status_code == 200
            lines = [line async for line in resp.aiter_lines()]
        assert "data: [DONE]" in lines
        assert _content_from_sse_lines(lines) == "custom"
        observed_params = custom_router.stream_params
    else:
        resp = await pin_client.post(
            "/v1/chat/completions",
            json=_chat_body(),
        )
        assert resp.status_code == 200
        assert resp.json()["choices"][0]["message"]["content"] == "custom"
        observed_params = custom_router.chat_params

    registry.get_router.assert_called_once_with("test-model")
    assert observed_params
    assert all("routing_options" not in params for params in observed_params)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stream",
    [
        pytest.param(False, id="non-stream"),
        # Must be 400, NOT 200 with an SSE error chunk.
        pytest.param(True, id="stream"),
    ],
)
@pytest.mark.parametrize(
    "pin",
    [
        pytest.param("nonexistent", id="unknown-provider"),
        pytest.param("featherless", id="zero-weight-provider"),
    ],
)
async def test_a_pin_to_a_provider_that_cannot_serve_returns_400(
    pin_client: AsyncClient, pin: str, stream: bool
):
    """A pin to a nonexistent or weight=0 (disabled) provider returns 400."""
    resp = await pin_client.post(
        "/v1/chat/completions",
        json=_chat_body(stream=stream),
        headers={"X-Route-Pin": pin},
    )
    assert resp.status_code == 400
    assert pin in resp.json()["error"]["message"]


# --- Image modality gate tests ---


@pytest.fixture
async def image_gate_app(monkeypatch, mock_db_pools, mock_log_store) -> FastAPI:
    """App with a text-only model to test image rejection."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")

    router = FixedRouter()
    text_only_cfg = ModelConfig(
        id="text-model",
        name="Text Only",
        provider="zhipu",
        base_url="http://zhipu.test",
        input_modalities=["text"],
    )
    router.register_route("text-model", [(DummyAdapter(text_only_cfg), 1.0)])

    vision_cfg = ModelConfig(
        id="vision-model",
        name="Vision Model",
        provider="minimax",
        base_url="http://minimax.test",
        input_modalities=["text", "image"],
    )
    router.register_route("vision-model", [(DummyAdapter(vision_cfg), 1.0)])

    audio_cfg = ModelConfig(
        id="audio-model",
        name="Audio Model",
        provider="minimax",
        base_url="http://minimax.test",
        input_modalities=["text", "audio"],
    )
    router.register_route("audio-model", [(DummyAdapter(audio_cfg), 1.0)])

    video_cfg = ModelConfig(
        id="video-model",
        name="Video Model",
        provider="minimax",
        base_url="http://minimax.test",
        input_modalities=["text", "image", "video"],
    )
    router.register_route("video-model", [(DummyAdapter(video_cfg), 1.0)])

    # Model whose FIRST route is text-only but a later route accepts image. The
    # union gate must still admit image (route-aware dispatch then sends it to
    # the image-capable route, not the text-only primary).
    mixed_text = ModelConfig(
        id="mixed-model",
        name="Mixed Primary",
        provider="text-p",
        base_url="http://text.test",
        input_modalities=["text"],
    )
    mixed_vision = ModelConfig(
        id="mixed-model",
        name="Mixed Vision",
        provider="vis-p",
        base_url="http://vis.test",
        input_modalities=["text", "image"],
    )
    router.register_route(
        "mixed-model",
        [(DummyAdapter(mixed_text), 0.5), (DummyAdapter(mixed_vision), 0.5)],
    )

    # Model whose only image-capable route is a lab route, which serves batch
    # work only: an interactive request cannot reach it.
    lab_text = ModelConfig(
        id="lab-vision-model",
        name="Lab Vision Text",
        provider="text-p",
        base_url="http://text.test",
        input_modalities=["text"],
    )
    lab_vision = ModelConfig(
        id="lab-vision-model",
        name="Lab Vision",
        provider="lab-p",
        base_url="http://lab.test",
        input_modalities=["text", "image"],
        route_metadata={"lab_machine": "lab-a"},
    )
    router.register_route(
        "lab-vision-model",
        [(DummyAdapter(lab_vision), 0.5), (DummyAdapter(lab_text), 0.5)],
    )

    app = FastAPI(title="Image Gate Test App")
    app.state.services = AppServices(
        router=router,
        db_pools=mock_db_pools,
        log_store=mock_log_store,
    )
    install_error_handlers(app)
    app.include_router(completions.router)
    return app


@pytest.fixture
async def image_gate_client(image_gate_app: FastAPI) -> AsyncGenerator[AsyncClient, None]:
    transport = ASGITransport(app=image_gate_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


_MEDIA_BLOCKS = {
    "image": {"type": "image_url", "image_url": {"url": "https://example.com/img.png"}},
    "audio": {"type": "input_audio", "input_audio": {"data": "QUJD", "format": "wav"}},
    "video": {"type": "video_url", "video_url": {"url": "https://example.com/v.mp4"}},
}


def _media_body(model: str, media: str, *, stream: bool = False) -> dict:
    return {
        "model": model,
        "stream": stream,
        "messages": [
            {
                "role": "user",
                "content": [{"type": "text", "text": "What is this?"}, _MEDIA_BLOCKS[media]],
            }
        ],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "media", "stream"),
    [
        pytest.param("text-model", "image", False, id="image-to-text-only-model"),
        pytest.param("text-model", "image", True, id="image-to-text-only-model-streaming"),
        pytest.param("text-model", "audio", False, id="audio-to-text-only-model"),
        # An audio-capable model still rejects image content it can't handle.
        pytest.param("audio-model", "image", False, id="image-to-audio-only-model"),
        # A lab route's media support is no interactive request's: 400, not a retryable 503.
        pytest.param("lab-vision-model", "image", False, id="image-only-a-lab-route-takes"),
    ],
)
async def test_media_the_model_does_not_support_returns_400(
    image_gate_client: AsyncClient, model: str, media: str, stream: bool
):
    resp = await image_gate_client.post(
        "/v1/chat/completions", json=_media_body(model, media, stream=stream)
    )
    assert resp.status_code == 400
    assert f"does not support {media}" in resp.json()["error"]["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "media"),
    [
        pytest.param("vision-model", "image", id="image-to-vision-model"),
        pytest.param("audio-model", "audio", id="audio-to-audio-model"),
        pytest.param("video-model", "video", id="video-to-video-model"),
        # Union gate: image is admitted when ANY route supports it, not just the first.
        pytest.param("mixed-model", "image", id="image-when-only-a-secondary-route-takes-it"),
    ],
)
async def test_media_the_model_supports_is_served(
    image_gate_client: AsyncClient, model: str, media: str
):
    resp = await image_gate_client.post("/v1/chat/completions", json=_media_body(model, media))
    assert resp.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["plain", "forced_stream", "sse"])
async def test_upstream_model_queued_is_relayed_and_left_out_of_the_failure_rate(
    monkeypatch, mock_db_pools, mock_log_store, caplog, mode
):
    """An on-demand model waiting for a node: a 503 for the caller, no failure.

    The deployment answers 503 ``model_queued`` for as long as its cluster job
    waits, which can be hours; counted as failures, those answers page all along.
    The tag has to reach the request log on every way a chat request is served,
    and the stream paths cross a task boundary to get there (see the 401 tests
    above), so each is driven through the real route.
    """
    from serving.exceptions import UpstreamModelQueued
    from serving.observability.alert_rules import _is_failed_request

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")

    def _queued() -> UpstreamModelQueued:
        error = UpstreamModelQueued(
            request_info=MagicMock(), history=(), status=503, message="Service Unavailable"
        )
        error.retry_after = 120.0
        error.error_body = json.dumps(
            {
                "error": {
                    "message": "on-demand-model is queued on the cluster, waiting for a GPU.",
                    "type": "model_queued",
                    "code": "model_queued",
                }
            }
        )
        return error

    class QueuedAdapter(BaseAdapter):
        async def chat_completion(self, messages: list[dict[str, Any]], **params):
            raise _queued()

        async def stream_chat_completion(
            self, messages: list[dict[str, Any]], **params
        ) -> AsyncGenerator[str, None]:
            raise _queued()
            if False:  # pragma: no cover
                yield ""

    cfg = ModelConfig(
        id="on-demand-model",
        name="on-demand-model",
        provider="cluster-ondemand",
        base_url="http://localhost:8010/v1",
        context_length=8192,
        max_output_length=4096,
        supported_params=["temperature", "max_tokens"],
    )
    router = FixedRouter()
    router.register_route("on-demand-model", [(QueuedAdapter(cfg), 1.0)])

    runtime_settings = MagicMock()
    runtime_settings.get_bool = AsyncMock(return_value=mode == "forced_stream")
    app = FastAPI(title="Model Queued App")
    app.state.services = AppServices(  # type: ignore[attr-defined]
        router=router,
        db_pools=mock_db_pools,
        log_store=mock_log_store,
        runtime_settings=runtime_settings,
    )
    install_error_handlers(app)
    app.include_router(completions.router)
    app.add_middleware(RequestLogMiddleware)

    transport = ASGITransport(app=app)
    with caplog.at_level(logging.INFO, logger="serving.servers.middleware.request_log"):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "on-demand-model",
                    "messages": [{"role": "user", "content": "Hi"}],
                    "stream": mode == "sse",
                },
            )

    assert resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    if mode != "forced_stream":
        # The buffered path answers every relayed error with the generic text.
        assert "waiting for a GPU" in resp.text

    records = [r for r in caplog.records if r.getMessage() == "http_request"]
    assert len(records) == 1
    record = records[0]
    assert record.client_error_kind == "model_queued"
    assert not _is_failed_request(
        {
            "status": int(record.status_code),
            "provider": getattr(record, "provider", None),
            "client_error_kind": record.client_error_kind,
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["json", "stream"])
@pytest.mark.parametrize("adapter_class", [DummyAdapter, FailingAdapter], ids=["served", "failed"])
async def test_an_alias_request_logs_both_the_name_asked_for_and_the_model_behind_it(
    mock_log_store, adapter_class, stream
):
    router = FixedRouter()
    router.register_route("gpt-4", [(adapter_class(_mk_cfg("gpt-4")), 1.0)], aliases=["latest"])
    app = FastAPI(title="Alias Attribution App")
    app.state.services = AppServices(router=router, log_store=mock_log_store)
    install_error_handlers(app)
    app.include_router(completions.router)

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        await client.post(
            "/v1/chat/completions",
            json={
                "model": "latest",
                "messages": [{"role": "user", "content": "Hi"}],
                "stream": stream,
            },
        )

    db_kwargs = await _wait_for_db_log_kwargs(mock_log_store)
    assert db_kwargs is not None
    assert db_kwargs["status_code"] == (200 if adapter_class is DummyAdapter else 500)
    assert (db_kwargs["model_id"], db_kwargs["served_model_id"]) == ("latest", "gpt-4")


@pytest.mark.asyncio
async def test_a_request_refused_for_its_media_also_logs_the_model_behind_an_alias(mock_log_store):
    router = FixedRouter()
    router.register_route("gpt-4", [(DummyAdapter(_mk_cfg("gpt-4")), 1.0)], aliases=["latest"])
    app = FastAPI(title="Alias Refusal App")
    app.state.services = AppServices(router=router, log_store=mock_log_store)
    install_error_handlers(app)
    app.include_router(completions.router)

    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "latest", "messages": [{"role": "user", "content": [image]}]},
        )

    assert response.status_code == 400
    db_kwargs = await _wait_for_db_log_kwargs(mock_log_store)
    assert db_kwargs is not None
    assert (db_kwargs["model_id"], db_kwargs["served_model_id"]) == ("latest", "gpt-4")


def test_accepts_routing_options_caches_per_class_and_supports_instance_doubles(monkeypatch):
    """Class-level signature reflection is cached while instance-bound test doubles still work."""
    import inspect as _inspect
    from types import SimpleNamespace
    from unittest.mock import create_autospec

    class _ModernRouter:
        async def chat_completion(
            self, model: str, messages: list[dict[str, Any]], *, routing_options: Any = None
        ) -> dict[str, Any]:
            return {}

    class _LegacyRouter:
        async def chat_completion(
            self, model: str, messages: list[dict[str, Any]], **params: Any
        ) -> dict[str, Any]:
            return {}

    real_signature = _inspect.signature
    sig_calls: list[Any] = []

    def counting_signature(obj: Any, *args: Any, **kwargs: Any) -> Any:
        sig_calls.append(obj)
        return real_signature(obj, *args, **kwargs)

    completions._class_accepts_routing_options.cache_clear()
    monkeypatch.setattr(completions.inspect, "signature", counting_signature)

    # Repeated checks across distinct instances of the same class inspect only once.
    assert completions._accepts_routing_options(_ModernRouter()) is True
    assert len(sig_calls) == 1
    assert completions._accepts_routing_options(_ModernRouter()) is True
    assert completions._accepts_routing_options(_ModernRouter()) is True
    assert len(sig_calls) == 1

    # Legacy classes are also cached after their first inspection.
    sig_calls.clear()
    assert completions._accepts_routing_options(_LegacyRouter()) is False
    first_legacy_calls = len(sig_calls)
    assert first_legacy_calls >= 1
    assert completions._accepts_routing_options(_LegacyRouter()) is False
    assert len(sig_calls) == first_legacy_calls

    # Instance-bound test doubles bypass class cache and inspect the bound callables.
    def _with_options(model: str, messages: list[dict[str, Any]], routing_options: Any = None):
        return {}

    def _without_options(model: str, messages: list[dict[str, Any]], **params: Any):
        return {}

    assert completions._accepts_routing_options(SimpleNamespace(chat_completion=_with_options))
    assert not completions._accepts_routing_options(
        SimpleNamespace(chat_completion=_without_options)
    )

    mock_with = MagicMock()
    mock_with.chat_completion = _with_options
    assert completions._accepts_routing_options(mock_with) is True

    mock_without = MagicMock()
    mock_without.chat_completion = _without_options
    assert completions._accepts_routing_options(mock_without) is False

    autospec_modern = create_autospec(_ModernRouter, instance=True)
    assert completions._accepts_routing_options(autospec_modern) is True

    overridden_legacy = _LegacyRouter()
    overridden_legacy.chat_completion = _with_options  # type: ignore[method-assign]
    assert completions._accepts_routing_options(overridden_legacy) is True
