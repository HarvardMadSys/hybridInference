"""``dispatch_item`` on every target: chat and embeddings upstreams, the services the
registry leaves, the batch's owner, a request body per target, an embeddings admission,
and readers for the spend increments and logs a dispatch leaves.

They lived in ``tests/unit/serving/batch/test_batch_targets_dispatch.py``, which other
test modules imported. Imported from a test module, the helpers loaded a second copy of
it; from here there is one.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from fastapi import FastAPI

from routing.routers import FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig, UsageInfo
from serving.servers.deps import AppServices

MODEL = "target-model"


EMBED = "embed-model"


EMBED_ALIAS = "embed-alias"


PRICING = {
    "prompt": "1.00",
    "completion": "2.00",
    "input_cache_reads": "0",
    "input_cache_writes": "0",
    "image": "0",
    "request": "0",
}


class _Upstream(BaseAdapter):
    # An engine route, so it serves /v1/completions (a text completion) too.
    serves_text_completions = True

    def __init__(self, model: str = MODEL) -> None:
        super().__init__(
            ModelConfig(
                id=model,
                name=model,
                provider="openai",
                base_url="https://upstream.test",
                # The gateway's own server, so batch work may use it.
                deployment_type="self_hosted",
                pricing=PRICING,
            )
        )
        self.calls: list[dict[str, Any]] = []
        self.usage = UsageInfo(prompt_tokens=100, completion_tokens=50, total_tokens=150)

    async def chat_completion(self, messages: list[dict[str, Any]], **params: Any) -> dict:
        self.calls.append({"messages": messages, "params": params})
        return self.format_response(content="answer", model=self.config.id, usage=self.usage)

    async def stream_chat_completion(self, messages, **params):  # pragma: no cover
        raise AssertionError("a batch item must never stream")
        yield


class _Embedder:
    def __init__(self) -> None:
        self.config = ModelConfig(
            id=EMBED,
            name=EMBED,
            provider="openai",
            base_url="https://emb.test",
            deployment_type="self_hosted",
            pricing=PRICING,
        )
        self.calls: list[Any] = []

    async def embeddings(self, inputs: Any, **params: Any) -> dict[str, Any]:
        self.calls.append(inputs)
        return {
            "object": "list",
            "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}],
            "model": EMBED,
            "usage": {"prompt_tokens": 1000, "total_tokens": 1000},
        }


def _setup(
    *, embed_role: str | None = "free", visibility_resolver: Any = None
) -> tuple[FastAPI, AppServices, _Upstream, _Embedder]:
    """The services as the registry leaves them.

    An embedding model is registered the way
    ``register_from_models_document`` registers one: its adapter under the canonical id and each alias, and its
    access gate on the router under the same names. ``embed_role=None`` leaves
    the gate out, the inconsistency /v1/embeddings must refuse.
    """
    upstream, embedder = _Upstream(), _Embedder()
    router = FixedRouter()
    router.register_route(MODEL, [(upstream, 1.0)])
    if embed_role is not None:
        router.register_embedding_route(
            EMBED, [(embedder, 1.0)], aliases=[EMBED_ALIAS], required_role=embed_role
        )
    log_store = MagicMock()
    log_store.log_request = AsyncMock()
    op_store = MagicMock()
    op_store.increment_user_cost = AsyncMock()
    # The native ledger function the accounting-aware billing points call on a
    # non-USD deployment. Configured for every setup so a CNY test never awaits
    # an unconfigured MagicMock; the USD tests still assert only the USD call.
    op_store.increment_user_cost_amount = AsyncMock()
    services = AppServices(
        router=router,
        log_store=log_store,
        operational_store=op_store,
        embedding_adapters={EMBED: embedder, EMBED_ALIAS: embedder},
        model_visibility_resolver=visibility_resolver,
    )
    app = FastAPI()
    app.state.services = services
    return app, services, upstream, embedder


def _owner() -> dict[str, Any]:
    return {
        "user_id": "owner-1",
        "role": "internal",
        "authenticated": True,
        "is_admin": False,
        "disabled_models": [],
        "max_concurrent_requests": None,
        "auth_key_hash": "owner-key-hash",
    }


_BODIES = {
    "chat": {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]},
    "completions": {"model": MODEL, "prompt": "Once upon", "max_tokens": 8},
    "embeddings": {"model": EMBED, "input": "hello"},
    "messages": {"model": MODEL, "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]},
    "responses": {"model": MODEL, "input": "hi", "store": False},
}


async def _increments(services: AppServices) -> list[float]:
    for _ in range(50):
        await asyncio.sleep(0)
    return [call.args[1] for call in services.operational_store.increment_user_cost.await_args_list]


async def _logged(services: AppServices) -> dict[str, Any]:
    for _ in range(200):
        if services.log_store.log_request.await_count:
            return services.log_store.log_request.await_args.kwargs
        await asyncio.sleep(0.001)
    raise AssertionError("no request log row was written")


async def _admit_embedding(services: AppServices, *, model: str = EMBED, **owner: Any):
    """Admit one embeddings item through the context /v1/batches builds."""
    from serving.batch.targets import check_item
    from serving.servers.routers.batches import _admission_context

    ctx = _admission_context(
        {**_owner(), **owner},
        services=services,
        router_exec=services.router,
        visibility_resolver=services.model_visibility_resolver,
    )
    return await check_item("embeddings", {"model": model, "input": "hello"}, ctx)
