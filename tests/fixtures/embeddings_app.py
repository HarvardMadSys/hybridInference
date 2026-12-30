"""An ``/v1/embeddings`` app with a fake adapter and loggers that capture what it logs.

They lived in ``tests/unit/serving/servers/routers/test_embeddings_logging.py``,
which other test modules imported. Imported from a test module, the helpers
loaded a second copy of it; from here there is one.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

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
from serving.servers.routers import embeddings

if TYPE_CHECKING:
    from collections.abc import Sequence

    from serving.storage.base import CostIncrement

# A prompt price of 1.0 USD / 1M tokens.
_PAID_PRICING = {"prompt": "1.0", "completion": "0"}


class _FakeAdapter:
    def __init__(
        self,
        *,
        response: dict[str, Any] | None = None,
        raises: Exception | None = None,
        pricing: dict[str, str] | None = None,
    ):
        self.config = SimpleNamespace(
            id="emb-model",
            provider="fake-provider",
            pricing=_PAID_PRICING if pricing is None else pricing,
        )
        self._response = response
        self._raises = raises

    async def embeddings(self, input_data, **params):
        if self._raises is not None:
            raise self._raises
        return self._response


class _CapturingLogger:
    """Stand-in for ``CompletionsLogger`` that records scheduled payloads."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def schedule_log(self, request_id: str, log_data: dict[str, Any]) -> None:
        self.calls.append((request_id, log_data))


class _CapturingOpStore:
    """Records ``increment_user_costs`` calls from the embeddings handler."""

    def __init__(self) -> None:
        self.increments: list[tuple[str, float]] = []
        self.key_ids: list[int | None] = []

    async def increment_user_costs(self, increments: Sequence[CostIncrement]) -> None:
        self.increments.extend((i.user_id, float(i.cost_usd)) for i in increments)
        self.key_ids.extend(i.api_key_id for i in increments)


class _FakeRuntimeSettings:
    """Minimal RuntimeSettings stub returning a fixed log_synthetic_probes."""

    def __init__(self, log_synthetic_probes: bool = False) -> None:
        self._log_synthetic_probes = log_synthetic_probes

    async def get_bool(self, key: str) -> bool:
        return self._log_synthetic_probes if key == "log_synthetic_probes" else False


def _build_app(
    adapter: _FakeAdapter,
    logger: _CapturingLogger,
    op_store: _CapturingOpStore | None = None,
    *,
    log_synthetic_probes: bool = False,
    user_role: str = "internal",
) -> FastAPI:
    # ``internal`` by default so the probe-suppression tests exercise a caller
    # whose X-Probe marker is actually honoured; pass a lower role to model an
    # untrusted caller.
    app = FastAPI()
    app.include_router(embeddings.router)

    app.dependency_overrides[verify_api_key] = lambda: {
        "user_id": "user-emb",
        "role": user_role,
        "authenticated": True,
        "api_key_id": 9,
    }
    app.dependency_overrides[enforce_user_concurrency] = lambda: None
    # Register the access gate the surface now requires (fail-closed): a
    # registered adapter without a gate record answers 404 regardless of role.
    router_exec = FixedRouter()
    router_exec.register_embedding_route("emb-model", [(adapter, 1.0)], required_role="free")
    app.dependency_overrides[get_router] = lambda: router_exec
    app.dependency_overrides[get_model_visibility_resolver] = lambda: None
    app.dependency_overrides[get_embedding_adapters] = lambda: {"emb-model": adapter}
    app.dependency_overrides[get_log_store] = lambda: object()  # truthy → logging enabled
    app.dependency_overrides[get_completions_logger] = lambda: logger
    app.dependency_overrides[get_operational_store] = lambda: op_store
    app.dependency_overrides[get_runtime_settings] = lambda: _FakeRuntimeSettings(
        log_synthetic_probes
    )
    return app


async def _post(app: FastAPI, payload: dict[str, Any], headers: dict[str, str] | None = None):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/v1/embeddings", json=payload, headers=headers)
    # Let the fire-and-forget cost-increment background task settle.
    await asyncio.sleep(0.05)
    return resp


def _ok_response() -> dict[str, Any]:
    return {
        "object": "list",
        "model": "emb-model",
        "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}],
        "usage": {"prompt_tokens": 1000, "total_tokens": 1000},
    }
