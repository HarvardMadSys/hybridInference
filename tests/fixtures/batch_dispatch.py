"""One batch item through the real chat-completions handler: an upstream that records what
each call saw, the services it runs on, the batch's owner and a request body.

They lived in ``tests/unit/serving/batch/test_batch_dispatch.py``, which other test
modules imported. Imported from a test module, the helpers loaded a second copy of it;
from here there is one.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from fastapi import FastAPI

from routing.routers import FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig, UsageInfo
from serving.servers.deps import AppServices
from serving.utils import context as req_ctx

MODEL = "batch-model"


PRICING = {
    "prompt": "1.00",
    "completion": "2.00",
    "input_cache_reads": "0",
    "input_cache_writes": "0",
    "image": "0",
    "request": "0",
}


class _Upstream(BaseAdapter):
    """Answers non-streaming calls, recording what each one saw."""

    def __init__(self, *, error: BaseException | None = None, delay: float = 0.0) -> None:
        super().__init__(
            ModelConfig(
                id=MODEL,
                name="Batch Model",
                provider="openai",
                base_url="https://upstream.test",
                # The gateway's own server, so batch work may use it.
                deployment_type="self_hosted",
                pricing=PRICING,
            )
        )
        self.error = error
        self.delay = delay
        self.calls: list[dict[str, Any]] = []

    async def chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> dict[str, Any]:
        self.calls.append({"messages": messages, "params": params, "ctx": dict(req_ctx.get())})
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.format_response(
            content="batch answer",
            model=MODEL,
            usage=UsageInfo(prompt_tokens=100, completion_tokens=50, total_tokens=150),
        )

    async def stream_chat_completion(self, messages: list[dict[str, Any]], **params: Any) -> Any:
        raise AssertionError("a batch item must never stream")
        yield  # pragma: no cover


def _setup(upstream: _Upstream) -> tuple[FastAPI, AppServices]:
    router = FixedRouter()
    router.register_route(MODEL, [(upstream, 1.0)])
    log_store = MagicMock()
    log_store.log_request = AsyncMock()
    op_store = MagicMock()
    op_store.increment_user_costs = AsyncMock()
    services = AppServices(router=router, log_store=log_store, operational_store=op_store)
    app = FastAPI()
    app.state.services = services
    return app, services


def _owner(**overrides: Any) -> dict[str, Any]:
    ctx = {
        "user_id": "owner-1",
        "user_name": "Batch Owner",
        "role": "internal",
        "authenticated": True,
        "is_admin": False,
        "disabled_models": [],
        "max_concurrent_requests": None,
        "auth_key_hash": "owner-key-hash",
        "api_key_id": 41,
    }
    ctx.update(overrides)
    return ctx


def _body(**overrides: Any) -> dict[str, Any]:
    body = {"model": MODEL, "messages": [{"role": "user", "content": "hello"}]}
    body.update(overrides)
    return body
