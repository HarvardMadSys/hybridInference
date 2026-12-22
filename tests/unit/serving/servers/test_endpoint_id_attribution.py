"""api_logs endpoint attribution for the surfaces that bypass FixedRouter.

``LogStore.log_request`` recovers ``api_logs.served_endpoint_id`` from
``metadata["endpoint_id"]``. The chat/completions surface gets that key for
free: ``FixedRouter`` injects ``_routing.endpoint_id`` into the response (and
into the synthetic routing SSE chunk) and the handler merges the blob into
metadata.

``/v1/messages`` picks its adapter itself via ``eligible_adapters``, and
``/v1/embeddings`` looks one up by model id -- neither ever sees a ``_routing``
blob. With no explicit key the column fell through the store's fallback chain
(endpoint_id -> routewise primary -> base_url -> provider) to the bare provider
label, so rows for a local sglang model, its Anthropic-facing alias, and bge-m3
embeddings were all filed under ``"sglang"`` -- a provider, not an endpoint,
and therefore useless for telling two GPU boxes apart.

This is attribution only. Routing and circuit breaking always read
``endpoint_id_for_adapter`` directly and were never affected; the health
recording contracts live in test_anthropic_messages_health_recording.py.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.endpoints import endpoint_id_for_config
from routing.routers import FixedRouter
from serving.config.runtime_settings import get_runtime_settings
from serving.servers.auth import verify_api_key
from serving.servers.concurrency import enforce_user_concurrency
from serving.servers.deps import (
    get_completions_logger,
    get_embedding_adapters,
    get_log_store,
    get_model_visibility_resolver,
    get_operational_store,
    get_router,
)
from serving.servers.embedding_fallback import FallbackEmbeddingAdapter
from serving.servers.routers import embeddings

# --- /v1/messages ----------------------------------------------------------


# --- /v1/embeddings --------------------------------------------------------


_EMB_PRICING = {"prompt": "0", "completion": "0"}
_EMB_RESPONSE = {
    "object": "list",
    "model": "emb-model",
    "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}],
    "usage": {"prompt_tokens": 5, "total_tokens": 5},
}


class _FakeEmbeddingAdapter:
    def __init__(
        self,
        *,
        provider: str = "sglang",
        endpoint_id: str | None = "bge-m3:local-8005",
        raises: Exception | None = None,
    ) -> None:
        self.config = SimpleNamespace(
            id="emb-model",
            provider=provider,
            endpoint_id=endpoint_id,
            pricing=_EMB_PRICING,
        )
        self._raises = raises

    async def embeddings(self, input_data, **params):
        if self._raises is not None:
            raise self._raises
        return _EMB_RESPONSE


class _CapturingLogger:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def schedule_log(self, request_id: str, log_data: dict[str, Any]) -> None:
        self.calls.append((request_id, log_data))


class _FakeRuntimeSettings:
    async def get_bool(self, key: str) -> bool:
        return False


def _build_embeddings_app(adapter, logger: _CapturingLogger) -> FastAPI:
    app = FastAPI()
    app.include_router(embeddings.router)
    app.dependency_overrides[verify_api_key] = lambda: {
        "user_id": "user-emb",
        "authenticated": True,
    }
    app.dependency_overrides[enforce_user_concurrency] = lambda: None
    # Register the access gate the surface now requires (fail-closed).
    router_exec = FixedRouter()
    router_exec.register_embedding_route(
        "emb-model", [(adapter, 1.0)], aliases=["emb-alias"], required_role="free"
    )
    app.dependency_overrides[get_router] = lambda: router_exec
    app.dependency_overrides[get_model_visibility_resolver] = lambda: None
    app.dependency_overrides[get_embedding_adapters] = lambda: {
        "emb-model": adapter,
        "emb-alias": adapter,
    }
    app.dependency_overrides[get_log_store] = lambda: object()  # truthy → logging enabled
    app.dependency_overrides[get_completions_logger] = lambda: logger
    app.dependency_overrides[get_operational_store] = lambda: None
    app.dependency_overrides[get_runtime_settings] = lambda: _FakeRuntimeSettings()
    return app


async def _post_embeddings(app: FastAPI, model: str = "emb-model"):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/v1/embeddings", json={"model": model, "input": "hello"})
    await asyncio.sleep(0.05)
    return resp


@pytest.mark.asyncio
async def test_embeddings_fallback_logs_the_endpoint_that_served():
    """When the primary is down the canary served, so the canary is logged.

    ``provider`` already followed ``serving_config`` here; the endpoint id has
    to follow it for the same reason, or a fallback request is attributed to a
    box that never ran it.
    """
    primary = _FakeEmbeddingAdapter(
        endpoint_id="bge-m3:local-8005", raises=RuntimeError("primary down")
    )
    canary = _FakeEmbeddingAdapter(provider="sglang-staging", endpoint_id="bge-m3:staging-8005")
    logger = _CapturingLogger()
    app = _build_embeddings_app(FallbackEmbeddingAdapter([primary, canary]), logger)

    resp = await _post_embeddings(app)
    assert resp.status_code == 200

    _, log_data = logger.calls[0]
    assert log_data["metadata"]["endpoint_id"] == "bge-m3:staging-8005"
    assert log_data["provider"] == "sglang-staging"


@pytest.mark.asyncio
async def test_embeddings_without_a_configured_endpoint_id_omits_the_key():
    """A config with no endpoint id must not fall back to the provider label.

    Writing ``"sglang"`` into ``metadata["endpoint_id"]`` would short-circuit
    the store's fallback chain and re-create the very row this change fixes.
    """
    logger = _CapturingLogger()
    app = _build_embeddings_app(_FakeEmbeddingAdapter(endpoint_id=None), logger)

    resp = await _post_embeddings(app)
    assert resp.status_code == 200

    _, log_data = logger.calls[0]
    assert "endpoint_id" not in log_data["metadata"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raises", "status_code"), [(None, 200), (RuntimeError("down"), 500)], ids=["served", "failed"]
)
async def test_an_embedding_alias_logs_the_model_behind_it(raises, status_code):
    logger = _CapturingLogger()
    app = _build_embeddings_app(_FakeEmbeddingAdapter(raises=raises), logger)

    resp = await _post_embeddings(app, model="emb-alias")
    assert resp.status_code == status_code

    _, log_data = logger.calls[0]
    assert (log_data["model_id"], log_data["served_model_id"]) == ("emb-alias", "emb-model")


# --- helper contract -------------------------------------------------------


@pytest.mark.parametrize(
    "config, expected",
    [
        (SimpleNamespace(endpoint_id="bge-m3:local-8005"), "bge-m3:local-8005"),
        (SimpleNamespace(endpoint_id="  bge-m3:local-8005  "), "bge-m3:local-8005"),
        (SimpleNamespace(endpoint_id=None, provider="sglang"), None),
        (SimpleNamespace(endpoint_id="", provider="sglang"), None),
        (SimpleNamespace(endpoint_id="   ", provider="sglang"), None),
        (SimpleNamespace(provider="sglang"), None),
        (None, None),
    ],
)
def test_endpoint_id_for_config_never_substitutes_the_provider(config, expected):
    assert endpoint_id_for_config(config) == expected
