"""An app whose key and account reserve spend before they are charged: its store,
its client and a wait for the settled charge.

They lived in ``tests/unit/serving/servers/test_spend_reservation.py``, which other test modules imported. Imported from a
test module, the helpers loaded a second copy of it; from here there is one.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from fastapi import Depends, FastAPI
from fastapi.responses import StreamingResponse
from httpx import ASGITransport, AsyncClient

from serving.servers.concurrency import (
    UserConcurrencyLimiter,
    enforce_user_concurrency,
    estimated_as,
)
from serving.servers.deps import (
    get_embedding_adapters,
    get_log_store,
    get_model_concurrency_resolver,
    get_operational_store,
    get_router,
    get_user_concurrency_limiter,
)
from serving.storage.base import OperationalStore

USER = "user-r"


KEY_ID = 31


LIMITS = {"free": 50, "pro": 50, "internal": 50, "admin": 50}


def _store(*, quota_usd: float, spent_usd: float = 0.0, **row: Any) -> MagicMock:
    store = MagicMock(spec=OperationalStore)
    store.get_auth_context_with_spend = AsyncMock(
        return_value={
            "id": KEY_ID,
            "user_id": USER,
            "quota_daily_cost_usd": quota_usd,
            "role": "free",
            "email": "r@example.com",
            "email_verified": True,
            "cost_usd": spent_usd,
            **row,
        }
    )
    store.update_key_last_used = AsyncMock()
    store.increment_user_costs = AsyncMock()
    return store


def _app(store: MagicMock, limiter: UserConcurrencyLimiter, router: Any = None) -> FastAPI:
    app = FastAPI()
    app.state.gate = asyncio.Event()
    app.dependency_overrides[get_operational_store] = lambda: store
    app.dependency_overrides[get_log_store] = lambda: None
    app.dependency_overrides[get_user_concurrency_limiter] = lambda: limiter
    app.dependency_overrides[get_router] = lambda: router
    app.dependency_overrides[get_model_concurrency_resolver] = lambda: None
    app.dependency_overrides[get_embedding_adapters] = lambda: {}

    # Each stands for a Chat Completions route: its admission reads the body as that API does.
    @app.post("/hold", dependencies=[Depends(enforce_user_concurrency)])
    @estimated_as("chat")
    async def hold() -> dict[str, bool]:
        await app.state.gate.wait()
        return {"ok": True}

    async def body():
        yield b"one\n"
        await app.state.gate.wait()
        yield b"two\n"

    @app.post("/stream", dependencies=[Depends(enforce_user_concurrency)])
    @estimated_as("chat")
    async def stream() -> StreamingResponse:
        return StreamingResponse(body(), media_type="text/plain")

    @app.post("/raise", dependencies=[Depends(enforce_user_concurrency)])
    @estimated_as("chat")
    async def boom() -> None:
        raise RuntimeError("boom")

    return app


def _client(app: FastAPI) -> AsyncClient:
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    return AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"Authorization": "Bearer hyi-reserve"},
    )


async def _until(predicate, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.005)
