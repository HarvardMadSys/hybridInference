"""PostgreSQL integration regression: interrupted /v1/responses persists before shutdown closes DB."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

import pytest
from fastapi import FastAPI

from serving.adapters import dispatch_watch
from serving.servers import bootstrap
from serving.servers.auth import verify_api_key
from serving.servers.routers import responses
from serving.storage.responses_store import ResponseStore
from tests.fixtures import postgres
from tests.fixtures.routing_runtime import (
    MODEL_ID,
    ControlledAdapter,
    make_default_world,
    seed_cloud_candidate,
)

pytestmark = [pytest.mark.integration, pytest.mark.dbtest, pytest.mark.asyncio]


@pytest.mark.asyncio
async def test_interrupted_responses_stream_persists_to_postgres_before_bootstrap_shutdown_closes_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a ``store=True`` streaming ``/v1/responses`` request disconnects right as
    ``bootstrap.shutdown`` runs, the detached ``responses_save`` task must finish writing its
    ``incomplete`` row to PostgreSQL before ``db_pools.cleanup()`` closes the real asyncpg pool.
    """
    monkeypatch.setattr(bootstrap.live_config.COORDINATOR, "stop", AsyncMock())
    monkeypatch.setattr(bootstrap.email_scheduler, "stop_scheduler", lambda: None)
    monkeypatch.setattr(bootstrap, "flush_settling", AsyncMock())
    monkeypatch.setattr(bootstrap.alert_history_runtime, "stop_runtime", AsyncMock())
    monkeypatch.setattr(bootstrap, "close_nimbus_lease_clients", AsyncMock())
    monkeypatch.setattr(bootstrap.AsyncHTTPClient.shared(), "close", AsyncMock())
    monkeypatch.setattr(bootstrap, "_LIVE_CONFIG_STOP_SECONDS", 0.2)

    user_id = f"u-resp-pg-shutdown-{uuid.uuid4().hex[:10]}"
    pool = await postgres.create_pool(min_size=1, max_size=3)
    got = asyncio.Event()
    disconnect = asyncio.Event()
    save_started = asyncio.Event()
    allow_save = asyncio.Event()

    class _ManagedPoolCloser:
        def __init__(self, target_pool: Any) -> None:
            self._pool = target_pool
            self.closed = False

        async def cleanup(self) -> None:
            self.closed = True
            await self._pool.close()

    class _BarrierResponseStore(ResponseStore):
        async def save(self, **kwargs: Any) -> None:
            save_started.set()
            await allow_save.wait()
            await super().save(**kwargs)

    async def serve(adapter: Any, messages: Any, params: Any) -> AsyncIterator[dict[str, Any]]:
        del adapter, messages, params
        dispatch_watch.report_sent()
        yield {
            "id": "chatcmpl-resp-pg-1",
            "object": "chat.completion.chunk",
            "created": 1700000000,
            "model": MODEL_ID,
            "choices": [
                {"index": 0, "delta": {"content": "partial-pg-output"}, "finish_reason": None}
            ],
            "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10},
        }
        await asyncio.Event().wait()

    db_pools = _ManagedPoolCloser(pool)
    svc, db, op, rec = make_default_world(
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg, on_stream=serve)
    )
    seed_cloud_candidate(db, route_id="route1", port=15351)
    db.bump(MODEL_ID)
    bundle = await rec.reconcile_model(MODEL_ID, op_store=op, start_managed=False)
    assert bundle is not None
    op.atomic_cost_increments = True  # type: ignore[attr-defined]
    op.increment_user_costs = AsyncMock()  # type: ignore[attr-defined]
    op.increment_user_cost = AsyncMock()  # type: ignore[attr-defined]
    op.cleanup = AsyncMock()  # type: ignore[attr-defined]
    svc.db_pools = db_pools
    svc.responses_store = _BarrierResponseStore(pool)

    app = FastAPI()
    app.include_router(responses.router)
    app.state.services = svc

    async def auth() -> dict[str, Any]:
        return {"user_id": user_id, "role": "pro", "is_admin": False}

    app.dependency_overrides[verify_api_key] = auth

    payload = json.dumps(
        {
            "model": MODEL_ID,
            "input": "persist across shutdown",
            "stream": True,
            "store": True,
        }
    ).encode("utf-8")
    sent_body = False

    async def receive() -> dict[str, Any]:
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if b"partial-pg-output" in message.get("body", b""):
            got.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/responses",
        "raw_path": b"/v1/responses",
        "root_path": "",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 21011),
        "server": ("127.0.0.1", 31011),
    }

    try:
        req = asyncio.create_task(app(scope, receive, send))
        await asyncio.wait_for(got.wait(), timeout=4.0)
        disconnect.set()
        await asyncio.wait_for(save_started.wait(), timeout=4.0)
        assert bundle.active_leases == 0

        shutdown_task = asyncio.create_task(bootstrap.shutdown(svc))
        try:
            await asyncio.sleep(0.06)
        finally:
            allow_save.set()

        await asyncio.wait_for(shutdown_task, timeout=5.0)
        await asyncio.wait_for(req, timeout=3.0)
        assert db_pools.closed is True

        verify_pool = await postgres.create_pool(min_size=1, max_size=2)
        try:
            async with verify_pool.acquire() as conn:
                rows = await conn.fetch(
                    "SELECT id, response, model FROM openai_responses WHERE user_id = $1",
                    user_id,
                )
            assert len(rows) == 1
            stored = json.loads(rows[0]["response"])
            assert rows[0]["model"] == MODEL_ID
            assert stored["status"] == "incomplete"
            assert stored["incomplete_details"] == {"reason": "interrupted"}
        finally:
            async with verify_pool.acquire() as conn:
                await conn.execute("DELETE FROM openai_responses WHERE user_id = $1", user_id)
            await verify_pool.close()
    finally:
        allow_save.set()
        if not db_pools.closed:
            await pool.close()
