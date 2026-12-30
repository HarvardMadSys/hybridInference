"""PR 5b acceptance tests: LiveRoutingTable sole source and two-phase shutdown.

Proves that once ``LiveRoutingTable`` is active:
- Legacy mirrors (``services.router.routes``, ``services.router.embedding_routes``,
  ``services.embedding_adapters``) can be cleared, poisoned, or replaced with a
  ``ForbiddenMirrorMapping`` that raises on any read or write without breaking
  Chat, Messages, Embeddings, admission, Auto, listings, Batch, Experiments,
  Pricing, Health, SiteConfig, or Admin readers.
- Chat and Embedding requests hold and release proper bundle leases, retired
  models never resurrect from poisoned mirrors, and in-flight streams plus
  derived child tasks stay pinned to ``v1`` across a ``v1 -> v2`` hot update.
- Cold-start ``bootstrap.initialize()`` leaves all legacy mirrors empty.
- Two-phase ``bootstrap.shutdown()`` pauses router maintenance loops without
  early ``stop()``, drains in-flight leases before stopping loggers/flushing
  spend/retiring idle routers (deduplicated) and closing stores last, and logs
  ``(model_id, stamp, active_leases)`` on drain timeout without stopping a
  shared router prematurely.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator, MutableMapping
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.model_router_registry import ModelRouterRegistry
from routing.model_selection import RequestFeatures, TurnKind, parse_auto_config
from routing.routers import FixedRouter, RouteConfig
from routing.routewise.config import RouteWiseConfig
from routing.routewise.router import RouteWiseRouter
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.auto_mode import AutoMode
from serving.batch import dispatch as batch_dispatch
from serving.config import app_config
from serving.config.documents import encode as encode_config_document
from serving.config.settings import get_settings
from serving.experiments.variants import load_inventory
from serving.routing_runtime.bundle import LiveRoutingTable, PublishedModelBundle
from serving.routing_runtime.checkout import checkout_model
from serving.routing_runtime.snapshot import SnapshotStamp
from serving.routing_runtime.specs import CompiledEndpoint, EndpointSpec
from serving.routing_runtime.view import resolve_readonly_model_view
from serving.schemas import EmbeddingRequest
from serving.servers import bootstrap
from serving.servers.auth import verify_api_key
from serving.servers.deps import AppServices, get_services, verify_admin_access
from serving.servers.routers import (
    anthropic_messages,
    completions,
    embeddings,
    health,
    internal_lookups,
    models,
    site_config,
)
from serving.servers.routers.admin import provider_routes
from serving.servers.routers.completions_cost import PricingLookup
from serving.servers.routers.embeddings import EmbeddingServices, execute_embeddings
from serving.servers.routers.internal_auth import require_dispatch_token
from serving.servers.routers.routing_info import RoutingInfo
from serving.surfaces.context import UNTRACKED, ClientOrigin, ExecutionContext
from serving.utils.request_ip import ClientIpInfo
from tests.fixtures.routing_runtime import (
    ControlledAdapter,
    chat_request,
)

if TYPE_CHECKING:
    from pathlib import Path


class ForbiddenMirrorMapping(MutableMapping[str, Any]):
    """Mapping that raises ``AssertionError`` on every read, write, or truthiness check."""

    def __init__(self, label: str) -> None:
        self._label = label

    def _forbid(self, op: str) -> Any:
        raise AssertionError(f"legacy mirror {self._label!r} accessed via {op}")

    def __getitem__(self, key: str) -> Any:
        return self._forbid(f"__getitem__({key!r})")

    def __setitem__(self, key: str, value: Any) -> None:
        self._forbid(f"__setitem__({key!r})")

    def __delitem__(self, key: str) -> None:
        self._forbid(f"__delitem__({key!r})")

    def __iter__(self) -> Iterator[str]:
        return self._forbid("__iter__")

    def __len__(self) -> int:
        return self._forbid("__len__")

    def __bool__(self) -> bool:
        return self._forbid("__bool__")

    def __contains__(self, key: object) -> bool:
        return self._forbid(f"__contains__({key!r})")

    def get(self, key: str, default: Any = None) -> Any:
        return self._forbid(f"get({key!r})")

    def keys(self) -> Any:
        return self._forbid("keys")

    def values(self) -> Any:
        return self._forbid("values")

    def items(self) -> Any:
        return self._forbid("items")

    def pop(self, key: str, *args: Any) -> Any:
        return self._forbid(f"pop({key!r})")

    def clear(self) -> None:
        self._forbid("clear")

    def update(self, *args: Any, **kwargs: Any) -> None:
        self._forbid("update")

    def setdefault(self, key: str, default: Any = None) -> Any:
        return self._forbid(f"setdefault({key!r})")


class _TrackingEmbeddingAdapter(BaseAdapter):
    """Minimal embedding adapter that records calls and optional lease assertions."""

    def __init__(
        self,
        config: ModelConfig,
        *,
        tag: str,
        on_embed: Any | None = None,
    ) -> None:
        super().__init__(config)
        self.tag = tag
        self._on_embed = on_embed
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    async def chat_completion(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        raise NotImplementedError

    async def stream_chat_completion(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError

    def record_observation(self, observation: Any) -> None:
        return None
        yield  # pragma: no cover

    async def embeddings(
        self,
        input_data: Any,
        **params: Any,
    ) -> dict[str, Any]:
        inputs = [input_data] if isinstance(input_data, str) else list(input_data)
        self.calls.append({"inputs": inputs, "params": dict(params)})
        if self._on_embed is not None:
            result = self._on_embed(inputs)
            if asyncio.iscoroutine(result):
                await result
        return {
            "object": "list",
            "model": self.config.id,
            "data": [{"object": "embedding", "index": 0, "embedding": [1.0, 2.0]}],
            "usage": {"prompt_tokens": 3, "total_tokens": 3},
        }

    async def health_check(self) -> bool:
        return True

    async def aclose(self) -> None:
        self.closed = True


class _CountingManagedRouter:
    """Minimal managed router recording pause/stop calls for two-phase shutdown tests."""

    def __init__(self, name: str, events: list[str]) -> None:
        self.name = name
        self.events = events
        self.pause_calls = 0
        self.stop_calls = 0

    async def start(self) -> bool:
        return True

    async def pause_maintenance(self) -> None:
        self.pause_calls += 1
        self.events.append(f"{self.name}.pause_maintenance")

    async def stop(self) -> None:
        self.stop_calls += 1
        self.events.append(f"{self.name}.stop")

    async def chat_completion(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        raise NotImplementedError

    async def stream_chat_completion(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError

    def record_observation(self, observation: Any) -> None:
        return None


def _origin(path: str) -> ClientOrigin:
    return ClientOrigin.for_batch(
        path=path,
        ip=ClientIpInfo(
            client_ip="127.0.0.1",
            peer_ip="127.0.0.1",
            source="peer",
            trusted_proxy_headers=False,
            resolved=True,
        ),
        user_agent="pytest",
    )


def _stamp(rev: int) -> SnapshotStamp:
    return SnapshotStamp(
        epoch="pr5b-epoch",
        model_revision=rev,
        provider_revision=rev,
        routewise_defaults_revision=rev,
    )


def _make_chat_adapter(
    model_id: str,
    *,
    tag: str,
    port: int = 9200,
    on_chat: Any | None = None,
    on_stream: Any | None = None,
    on_messages: Any | None = None,
    on_stream_messages: Any | None = None,
    on_aclose: Any | None = None,
) -> ControlledAdapter:
    cfg = ModelConfig(
        id=model_id,
        name=model_id,
        provider="openai_compat",
        base_url=f"http://127.0.0.1:{port}/{tag}",
        endpoint_id=f"{model_id}:{tag}",
        api_key="sk-test",
        pricing={"prompt": "0.5", "completion": "1.5"},
        input_modalities=["text"],
        context_length=32768,
        max_output_length=4096,
        supports_tools=True,
    )
    adapter = ControlledAdapter(cfg, on_chat=on_chat, on_stream=on_stream)
    adapter.native_format = "openai"  # type: ignore[attr-defined]
    if on_messages is not None:
        adapter.messages = on_messages  # type: ignore[method-assign]
    if on_stream_messages is not None:
        adapter.messages_stream = on_stream_messages  # type: ignore[method-assign]
    if on_aclose is not None:
        orig_aclose = adapter.aclose

        async def tracked_aclose() -> None:
            result = on_aclose()
            if asyncio.iscoroutine(result):
                await result
            await orig_aclose()

        adapter.aclose = tracked_aclose  # type: ignore[method-assign]
    return adapter


def _make_chat_bundle(
    model_id: str,
    adapter: ControlledAdapter,
    *,
    rev: int = 1,
    aliases: tuple[str, ...] = (),
    router: Any | None = None,
    strategy: str = "fixed",
    required_role: str = "free",
    origin: str = "catalog",
) -> PublishedModelBundle:
    route_id = adapter.config.endpoint_id or f"{model_id}:ep"
    route_table = FixedRouter()
    route_table.register_route(
        model_id,
        [(adapter, 1.0)],
        aliases=list(aliases),
        required_role=required_role,
    )
    spec = EndpointSpec(
        model_id=model_id,
        route_id=route_id,
        endpoint_id=route_id,
        origin=origin,
        model_type="chat",
        route_type="on_demand",
        upstream_provider="openai_compat",
        route_provider="openai_compat",
        adapter_kind="openai_compat",
        key_provider="openai_compat",
        base_url=adapter.config.base_url,
        provider_model_id=model_id,
        weight=1.0,
    )
    compiled = CompiledEndpoint(
        spec=spec,
        fingerprint=spec.adapter_fingerprint(),
        adapter=adapter,
    )
    effective_router = route_table if router is None else router
    return PublishedModelBundle(
        model_id=model_id,
        model_type="chat",
        aliases=aliases,
        stamp=_stamp(rev),
        strategy=strategy,
        router=effective_router,
        route=route_table.routes[model_id],
        route_table=route_table,
        endpoints=(compiled,),
        required_role=required_role,
        origin=origin,
    )


def _make_embedding_bundle(
    model_id: str,
    adapter: _TrackingEmbeddingAdapter,
    *,
    rev: int = 1,
    aliases: tuple[str, ...] = (),
    required_role: str = "free",
) -> PublishedModelBundle:
    route_id = adapter.config.endpoint_id or f"{model_id}:emb"
    route_table = FixedRouter()
    route_table.register_embedding_route(
        model_id,
        [(adapter, 1.0)],
        aliases=list(aliases),
        required_role=required_role,
    )
    spec = EndpointSpec(
        model_id=model_id,
        route_id=route_id,
        endpoint_id=route_id,
        origin="catalog",
        model_type="embedding",
        route_type="on_demand",
        upstream_provider="openai_compat",
        route_provider="openai_compat",
        adapter_kind="openai_compat",
        key_provider="openai_compat",
        base_url=adapter.config.base_url,
        provider_model_id=model_id,
        weight=1.0,
    )
    compiled = CompiledEndpoint(
        spec=spec,
        fingerprint=spec.adapter_fingerprint(),
        adapter=adapter,
    )
    return PublishedModelBundle(
        model_id=model_id,
        model_type="embedding",
        aliases=aliases,
        stamp=_stamp(rev),
        strategy="fixed",
        router=route_table,
        route=route_table.embedding_routes[model_id],
        route_table=route_table,
        embedding_adapter=adapter,
        endpoints=(compiled,),
        required_role=required_role,
        origin="catalog",
    )


def _apply_mirror_mode(
    services: AppServices,
    mode: str,
    *,
    chat_model_id: str = "pr5b-chat",
    retired_chat_id: str = "pr5b-chat-retired",
    embed_model_id: str = "pr5b-embed",
    retired_embed_id: str = "pr5b-embed-retired",
) -> None:
    """Configure legacy mirrors on *services* to cleared, poisoned, or forbidden."""
    if mode == "cleared":
        services.router.routes = {}
        services.router.embedding_routes = {}
        services.embedding_adapters = {}
        return
    if mode == "forbidden":
        services.router.routes = ForbiddenMirrorMapping("router.routes")  # type: ignore[assignment]
        services.router.embedding_routes = ForbiddenMirrorMapping("router.embedding_routes")  # type: ignore[assignment]
        services.embedding_adapters = ForbiddenMirrorMapping("embedding_adapters")  # type: ignore[assignment]
        return
    if mode == "poisoned":
        poison_chat = _make_chat_adapter(
            chat_model_id,
            tag="poison",
            port=9991,
            on_chat=lambda *_a, **_kw: (_ for _ in ()).throw(
                AssertionError("poisoned chat mirror invoked")
            ),
            on_stream=lambda *_a, **_kw: (_ for _ in ()).throw(
                AssertionError("poisoned stream mirror invoked")
            ),
        )
        poison_retired = _make_chat_adapter(
            retired_chat_id,
            tag="poison-retired",
            port=9992,
            on_chat=lambda *_a, **_kw: (_ for _ in ()).throw(
                AssertionError("retired chat mirror resurrected")
            ),
        )
        poison_embed = _TrackingEmbeddingAdapter(
            ModelConfig(
                id=embed_model_id,
                name=embed_model_id,
                provider="openai_compat",
                base_url="http://127.0.0.1:9993/poison",
                endpoint_id=f"{embed_model_id}:poison",
                api_key="sk-poison",
            ),
            tag="poison-embed",
            on_embed=lambda *_a, **_kw: (_ for _ in ()).throw(
                AssertionError("poisoned embedding mirror invoked")
            ),
        )
        poison_retired_embed = _TrackingEmbeddingAdapter(
            ModelConfig(
                id=retired_embed_id,
                name=retired_embed_id,
                provider="openai_compat",
                base_url="http://127.0.0.1:9994/poison",
                endpoint_id=f"{retired_embed_id}:poison",
                api_key="sk-poison",
            ),
            tag="poison-retired-embed",
            on_embed=lambda *_a, **_kw: (_ for _ in ()).throw(
                AssertionError("retired embedding mirror resurrected")
            ),
        )
        services.router.routes = {
            chat_model_id: RouteConfig(
                adapters=[(poison_chat, 1.0)], canonical_model_id=chat_model_id
            ),
            retired_chat_id: RouteConfig(
                adapters=[(poison_retired, 1.0)], canonical_model_id=retired_chat_id
            ),
        }
        services.router.embedding_routes = {
            embed_model_id: RouteConfig(
                adapters=[(poison_embed, 1.0)], canonical_model_id=embed_model_id
            ),
            retired_embed_id: RouteConfig(
                adapters=[(poison_retired_embed, 1.0)], canonical_model_id=retired_embed_id
            ),
        }
        services.embedding_adapters = {
            embed_model_id: poison_embed,
            f"{embed_model_id}-alias": poison_embed,
            retired_embed_id: poison_retired_embed,
        }
        return
    raise ValueError(f"unknown mirror_mode: {mode!r}")


def test_forbidden_mirror_mapping_rejects_all_reads_and_writes() -> None:
    """Guardrail self-check: ForbiddenMirrorMapping raises on every mapping operation."""
    mirror = ForbiddenMirrorMapping("test")
    for op in (
        lambda: mirror["x"],
        lambda: mirror.__setitem__("x", 1),
        lambda: mirror.__delitem__("x"),
        lambda: list(iter(mirror)),
        lambda: len(mirror),
        lambda: bool(mirror),
        lambda: "x" in mirror,
        lambda: mirror.get("x"),
        lambda: mirror.keys(),
        lambda: mirror.values(),
        lambda: mirror.items(),
        lambda: mirror.pop("x", None),
        lambda: mirror.clear(),
        lambda: mirror.update({"x": 1}),
        lambda: mirror.setdefault("x", 1),
    ):
        with pytest.raises(AssertionError, match="legacy mirror 'test' accessed"):
            op()


@pytest.mark.asyncio
@pytest.mark.parametrize("mirror_mode", ["cleared", "poisoned", "forbidden"])
async def test_chat_buffered_and_streaming_use_live_table_leases_and_never_resurrect_retired(
    mirror_mode: str,
) -> None:
    """Chat buffered + streaming hold proper bundle leases and ignore legacy mirrors."""
    model_id = "pr5b-chat"
    alias_id = "pr5b-chat-alias"
    retired_id = "pr5b-chat-retired"
    live_table = LiveRoutingTable()
    seen_chat_leases: list[int] = []
    seen_stream_leases: list[int] = []

    bundle_ref: dict[str, PublishedModelBundle] = {}

    async def on_chat(_adapter: Any, _messages: Any, _kwargs: dict[str, Any]) -> dict[str, Any]:
        seen_chat_leases.append(bundle_ref["v1"].active_leases)
        return {
            "id": "chatcmpl-live",
            "object": "chat.completion",
            "created": 1700000000,
            "model": model_id,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "live-v1"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
        }

    async def on_stream(_adapter: Any, _messages: Any, _kwargs: dict[str, Any]):
        seen_stream_leases.append(bundle_ref["v1"].active_leases)
        yield {
            "id": "chatcmpl-stream-live",
            "object": "chat.completion.chunk",
            "created": 1700000000,
            "model": model_id,
            "choices": [{"index": 0, "delta": {"content": "chunk-v1"}, "finish_reason": None}],
        }
        seen_stream_leases.append(bundle_ref["v1"].active_leases)
        yield {
            "id": "chatcmpl-stream-live",
            "object": "chat.completion.chunk",
            "created": 1700000000,
            "model": model_id,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7},
        }

    adapter = _make_chat_adapter(model_id, tag="live-v1", on_chat=on_chat, on_stream=on_stream)
    retired_adapter = _make_chat_adapter(retired_id, tag="retired")
    v1_bundle = _make_chat_bundle(model_id, adapter, rev=1, aliases=(alias_id,))
    retired_bundle = _make_chat_bundle(retired_id, retired_adapter, rev=1)
    bundle_ref["v1"] = v1_bundle

    live_table.publish(v1_bundle)
    live_table.publish(retired_bundle)
    live_table.retire(retired_id)
    await live_table.await_drain_tasks()

    shared_router = FixedRouter()
    registry = ModelRouterRegistry(models_config={}, shared_fixed_router=shared_router)
    services = AppServices(
        router=shared_router,
        model_router_registry=registry,
        live_routing_table=live_table,
    )
    _apply_mirror_mode(
        services,
        mirror_mode,
        chat_model_id=model_id,
        retired_chat_id=retired_id,
    )

    app = FastAPI()
    app.state.services = services
    app.include_router(completions.router)
    app.dependency_overrides[get_services] = lambda: services
    app.dependency_overrides[verify_api_key] = lambda: {
        "authenticated": True,
        "user_id": "u-pr5b",
        "role": "free",
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Buffered request via alias holds lease during upstream call and releases after.
        resp = await client.post(
            "/v1/chat/completions",
            json=chat_request(model=alias_id, stream=False),
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["choices"][0]["message"]["content"] == "live-v1"
        assert seen_chat_leases == [1]
        assert v1_bundle.active_leases == 0

        # 2. Streaming request holds lease through final chunk and releases on EOF.
        async with client.stream(
            "POST",
            "/v1/chat/completions",
            json=chat_request(model=model_id, stream=True),
        ) as stream_resp:
            assert stream_resp.status_code == 200
            chunks = [line async for line in stream_resp.aiter_lines() if line.startswith("data: ")]
        assert any("chunk-v1" in line for line in chunks)
        assert seen_stream_leases == [1, 1]
        assert v1_bundle.active_leases == 0

        # 3. Retired model returns 404 and never resurrects from poisoned mirrors.
        retired_resp = await client.post(
            "/v1/chat/completions",
            json=chat_request(model=retired_id, stream=False),
        )
        assert retired_resp.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("mirror_mode", ["cleared", "poisoned", "forbidden"])
async def test_embeddings_canonical_and_alias_use_live_table_leases_and_never_resurrect_retired(
    mirror_mode: str,
) -> None:
    """Embeddings canonical + alias hold proper leases and never touch legacy mirrors."""
    model_id = "pr5b-embed"
    alias_id = "pr5b-embed-alias"
    retired_id = "pr5b-embed-retired"
    live_table = LiveRoutingTable()
    seen_leases: list[int] = []
    bundle_ref: dict[str, PublishedModelBundle] = {}

    embed_adapter = _TrackingEmbeddingAdapter(
        ModelConfig(
            id=model_id,
            name=model_id,
            provider="openai_compat",
            base_url="http://127.0.0.1:9210/v1",
            endpoint_id=f"{model_id}:live",
            api_key="sk-embed",
            pricing={"prompt": "0.02", "completion": "0"},
        ),
        tag="live-embed-v1",
        on_embed=lambda _inputs: seen_leases.append(bundle_ref["emb"].active_leases),
    )
    retired_adapter = _TrackingEmbeddingAdapter(
        ModelConfig(
            id=retired_id,
            name=retired_id,
            provider="openai_compat",
            base_url="http://127.0.0.1:9211/v1",
            endpoint_id=f"{retired_id}:retired",
            api_key="sk-embed",
        ),
        tag="retired-embed",
    )
    embed_bundle = _make_embedding_bundle(model_id, embed_adapter, rev=1, aliases=(alias_id,))
    retired_bundle = _make_embedding_bundle(retired_id, retired_adapter, rev=1)
    bundle_ref["emb"] = embed_bundle

    live_table.publish(embed_bundle)
    live_table.publish(retired_bundle)
    live_table.retire(retired_id)
    await live_table.await_drain_tasks()

    shared_router = FixedRouter()
    registry = ModelRouterRegistry(models_config={}, shared_fixed_router=shared_router)
    services = AppServices(
        router=shared_router,
        model_router_registry=registry,
        live_routing_table=live_table,
    )
    _apply_mirror_mode(
        services,
        mirror_mode,
        embed_model_id=model_id,
        retired_embed_id=retired_id,
    )

    app = FastAPI()
    app.state.services = services
    app.include_router(embeddings.router)
    app.dependency_overrides[get_services] = lambda: services
    app.dependency_overrides[verify_api_key] = lambda: {
        "authenticated": True,
        "user_id": "u-pr5b",
        "role": "free",
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for requested in (model_id, alias_id):
            resp = await client.post(
                "/v1/embeddings",
                json={"model": requested, "input": "hello pr5b"},
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["data"][0]["embedding"] == [1.0, 2.0]
            assert embed_bundle.active_leases == 0

        assert seen_leases == [1, 1]
        assert len(embed_adapter.calls) == 2

        retired_resp = await client.post(
            "/v1/embeddings",
            json={"model": retired_id, "input": "should fail"},
        )
        assert retired_resp.status_code == 404

    # Direct execute_embeddings path (used by batch dispatch) also ignores legacy mirrors.
    direct = await execute_embeddings(
        EmbeddingRequest(model=alias_id, input="batch embed"),
        {"model": alias_id, "input": "batch embed"},
        ExecutionContext(
            user_ctx={"user_id": "u-pr5b", "role": "free", "authenticated": True},
            origin=_origin("/v1/embeddings"),
            admission=UNTRACKED,
            batch=None,
            timeout_probe=None,
        ),
        EmbeddingServices(
            embedding_adapters={},
            router=shared_router,
            visibility=None,
            log_store=None,
            completions_logger=None,
            op_store=None,
            runtime_settings=None,
            app_services=services,
        ),
    )
    assert direct["data"][0]["embedding"] == [1.0, 2.0]
    assert seen_leases == [1, 1, 1]
    assert embed_bundle.active_leases == 0


@pytest.mark.asyncio
async def test_hot_update_keeps_inflight_stream_and_child_task_on_v1_under_forbidden_mirrors() -> (
    None
):
    """Under ForbiddenMirrorMapping, hot v1 -> v2 keeps stream + child task on v1 until drain."""
    model_id = "pr5b-hot-update"
    live_table = LiveRoutingTable()
    events: list[str] = []

    stream_started = asyncio.Event()
    release_stream = asyncio.Event()
    child_release = asyncio.Event()

    v1_router_events: list[str] = []

    class _StreamManagedRouter(_CountingManagedRouter):
        def __init__(self, name: str, route_table: FixedRouter) -> None:
            super().__init__(name, v1_router_events)
            self._rt = route_table

        async def chat_completion(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return await self._rt.chat_completion(*args, **kwargs)

        async def stream_chat_completion(self, *args: Any, **kwargs: Any):
            async for chunk in self._rt.stream_chat_completion(*args, **kwargs):
                yield chunk

    async def on_v1_stream(_adapter: Any, _messages: Any, _kwargs: dict[str, Any]):
        events.append("v1.stream.chunk1")
        yield {
            "id": "chatcmpl-v1",
            "object": "chat.completion.chunk",
            "created": 1700000000,
            "model": model_id,
            "choices": [{"index": 0, "delta": {"content": "from-v1-part1"}, "finish_reason": None}],
        }
        stream_started.set()
        await asyncio.wait_for(release_stream.wait(), timeout=5.0)
        events.append("v1.stream.chunk2")
        yield {
            "id": "chatcmpl-v1",
            "object": "chat.completion.chunk",
            "created": 1700000000,
            "model": model_id,
            "choices": [
                {"index": 0, "delta": {"content": "from-v1-part2"}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4},
        }

    async def on_v2_chat(_adapter: Any, _messages: Any, _kwargs: dict[str, Any]) -> dict[str, Any]:
        events.append("v2.chat")
        return {
            "id": "chatcmpl-v2",
            "object": "chat.completion",
            "created": 1700000000,
            "model": model_id,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "from-v2"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
        }

    v1_adapter = _make_chat_adapter(
        model_id,
        tag="v1",
        port=9221,
        on_stream=on_v1_stream,
        on_aclose=lambda: events.append("v1.adapter.aclose"),
    )
    v2_adapter = _make_chat_adapter(
        model_id,
        tag="v2",
        port=9222,
        on_chat=on_v2_chat,
        on_aclose=lambda: events.append("v2.adapter.aclose"),
    )

    v1_base_bundle = _make_chat_bundle(model_id, v1_adapter, rev=1)
    v1_managed = _StreamManagedRouter("v1_router", v1_base_bundle.route_table)
    v1_bundle = _make_chat_bundle(model_id, v1_adapter, rev=1, router=v1_managed)

    v2_base_bundle = _make_chat_bundle(model_id, v2_adapter, rev=2)
    v2_managed = _StreamManagedRouter("v2_router", v2_base_bundle.route_table)
    v2_bundle = _make_chat_bundle(model_id, v2_adapter, rev=2, router=v2_managed)

    live_table.publish(v1_bundle)

    shared_router = FixedRouter()
    registry = ModelRouterRegistry(models_config={}, shared_fixed_router=shared_router)
    services = AppServices(
        router=shared_router,
        model_router_registry=registry,
        live_routing_table=live_table,
    )
    _apply_mirror_mode(services, "forbidden")

    app = FastAPI()
    app.state.services = services
    app.include_router(completions.router)
    app.dependency_overrides[get_services] = lambda: services
    app.dependency_overrides[verify_api_key] = lambda: {
        "authenticated": True,
        "user_id": "u-pr5b",
        "role": "free",
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Start an in-flight stream on v1 AND a derived child task holding a v1 child lease.
        child_bound = checkout_model(
            model_id,
            app_services=services,
            router_exec=shared_router,
        )
        child_exec = child_bound.fork_child_execution()
        child_bound.release()
        assert v1_bundle.active_leases == 1

        async def child_worker() -> str:
            try:
                await asyncio.wait_for(child_release.wait(), timeout=5.0)
                assert child_exec.bundle is not None
                return child_exec.bundle.endpoints[0].adapter.config.endpoint_id
            finally:
                child_exec.release()

        child_task = asyncio.create_task(child_worker())

        async def run_stream() -> list[str]:
            async with client.stream(
                "POST",
                "/v1/chat/completions",
                json=chat_request(model=model_id, stream=True),
            ) as resp:
                assert resp.status_code == 200
                return [line async for line in resp.aiter_lines() if line.startswith("data: ")]

        stream_task = asyncio.create_task(run_stream())
        await asyncio.wait_for(stream_started.wait(), timeout=5.0)
        assert v1_bundle.active_leases == 2

        # Hot-publish v2 while v1 stream + child task are still active.
        live_table.publish(v2_bundle)
        await asyncio.sleep(0)

        # v1 adapter and v1 managed router MUST NOT close/stop while leases are held.
        assert "v1.adapter.aclose" not in events
        assert v1_managed.stop_calls == 0
        assert v1_bundle.active_leases == 2

        # Concurrent new request immediately binds and serves v2.
        v2_resp = await client.post(
            "/v1/chat/completions",
            json=chat_request(model=model_id, stream=False),
        )
        assert v2_resp.status_code == 200, v2_resp.text
        assert v2_resp.json()["choices"][0]["message"]["content"] == "from-v2"
        assert v2_bundle.active_leases == 0

        # Finish the in-flight stream first; child task still keeps v1 alive!
        release_stream.set()
        stream_lines = await asyncio.wait_for(stream_task, timeout=5.0)
        assert any("from-v1-part1" in line for line in stream_lines)
        assert any("from-v1-part2" in line for line in stream_lines)
        await asyncio.sleep(0)
        assert v1_bundle.active_leases == 1
        assert "v1.adapter.aclose" not in events
        assert v1_managed.stop_calls == 0

        # Now release the child task -> v1 drains to 0, stopping v1_router and closing v1_adapter once.
        child_release.set()
        child_ep = await asyncio.wait_for(child_task, timeout=5.0)
        assert child_ep == f"{model_id}:v1"
        await live_table.await_drain_tasks()

        assert v1_bundle.active_leases == 0
        assert events.count("v1.adapter.aclose") == 1
        assert v1_managed.stop_calls == 1
        assert v2_managed.stop_calls == 0

    live_table.retire_idle_routers_for_shutdown()
    await live_table.await_drain_tasks()
    assert v2_managed.stop_calls == 1
    assert events.count("v2.adapter.aclose") == 1


@pytest.mark.asyncio
async def test_readonly_admission_and_admin_readers_succeed_under_forbidden_mirrors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All read-only, admission, listing, pricing, batch, research, and admin paths ignore mirrors."""
    chat_id = "pr5b-reader-chat"
    chat_alias = "pr5b-reader-chat-alias"
    embed_id = "pr5b-reader-embed"
    retired_id = "pr5b-reader-retired"
    live_table = LiveRoutingTable()

    chat_adapter = _make_chat_adapter(chat_id, tag="live")
    chat_adapter.health_check = AsyncMock(return_value=True)  # type: ignore[method-assign]
    retired_adapter = _make_chat_adapter(retired_id, tag="retired")
    embed_adapter = _TrackingEmbeddingAdapter(
        ModelConfig(
            id=embed_id,
            name=embed_id,
            provider="openai_compat",
            base_url="http://127.0.0.1:9230/v1",
            endpoint_id=f"{embed_id}:live",
            api_key="sk-embed",
            pricing={"prompt": "0.05", "completion": "0"},
        ),
        tag="live-embed",
    )

    chat_bundle = _make_chat_bundle(chat_id, chat_adapter, rev=1, aliases=(chat_alias,))
    retired_bundle = _make_chat_bundle(retired_id, retired_adapter, rev=1)
    embed_bundle = _make_embedding_bundle(embed_id, embed_adapter, rev=1)

    live_table.publish(chat_bundle)
    live_table.publish(retired_bundle)
    live_table.publish(embed_bundle)
    live_table.retire(retired_id)
    await live_table.await_drain_tasks()

    shared_router = FixedRouter()
    registry = ModelRouterRegistry(models_config={}, shared_fixed_router=shared_router)
    auto_mode = AutoMode(
        parse_auto_config(
            {
                "default_profile": "balance",
                "profiles": {"balance": {"candidates": [{"model": chat_id}]}},
            }
        )
    )
    op_store = MagicMock()
    op_store.list_provider_route_configs_for_model = AsyncMock(return_value=[])
    op_store.list_provider_route_candidates_for_model = AsyncMock(return_value=[])
    op_store.list_route_capability_overrides_for_model = AsyncMock(return_value=[])
    op_store.list_all_provider_route_configs = AsyncMock(return_value=[])
    op_store.list_all_provider_route_candidates = AsyncMock(return_value=[])
    op_store.list_all_route_capability_overrides = AsyncMock(return_value=[])
    op_store.list_provider_keys = AsyncMock(return_value=[])
    op_store.list_provider_definitions = AsyncMock(return_value=[])
    op_store.list_disabled_providers = AsyncMock(return_value=[])
    op_store.list_disabled_provider_env_key_hashes = AsyncMock(return_value=set())
    op_store.list_removed_provider_env_key_hashes = AsyncMock(return_value=set())
    op_store.list_model_visibility_overrides = AsyncMock(return_value=[])
    op_store.get_quota_context_for_user = AsyncMock(return_value=[])
    op_store.get_user_by_id = AsyncMock(
        return_value={"id": "u-pr5b", "role": "free", "status": "active", "is_active": True}
    )
    op_store.list_user_tags = AsyncMock(return_value=[])
    op_store.health_check = AsyncMock(return_value=True)
    op_store.record_cost_counter_increments = AsyncMock()
    op_store.increment_cost_counters = AsyncMock()
    op_store.apply_cost_counter_increments = AsyncMock()
    op_store.increment_user_costs = AsyncMock()

    log_store = MagicMock()
    log_store.health_check = AsyncMock(return_value=True)
    log_store.log_request = AsyncMock()
    services = AppServices(
        router=shared_router,
        model_router_registry=registry,
        live_routing_table=live_table,
        auto_mode=auto_mode,
        operational_store=op_store,
        log_store=log_store,
    )
    _apply_mirror_mode(services, "forbidden")

    # 1. AutoMode reachability & selection.
    free_user = {"user_id": "u-pr5b", "role": "free", "authenticated": True}
    reachable = await auto_mode.reachable(
        "auto-balance",
        shared_router,
        free_user,
        None,
        app_services=services,
    )
    assert set(reachable) == {chat_id}
    decision = await auto_mode.select(
        "auto-balance",
        RequestFeatures(
            prompt_tokens=20,
            turn=TurnKind.NEW_TURN,
            max_tokens=64,
            input_modalities=frozenset({"text"}),
            uses_tools=False,
        ),
        router_exec=shared_router,
        user_ctx=free_user,
        visibility_resolver=None,
        session=None,
        app_services=services,
    )
    assert decision is not None
    assert decision.model_id == chat_id

    # 2. PricingLookup reads live bundle pricing without touching legacy mirrors.
    pricing = PricingLookup(router=shared_router, live_table=live_table)
    chat_price = pricing.raw_dict_for_routing(
        RoutingInfo(request_id="r1", model=chat_alias, endpoint_id=f"{chat_id}:live")
    )
    assert chat_price is not None and chat_price["prompt"] == "0.5"
    assert (
        pricing.raw_dict_for_routing(
            RoutingInfo(request_id="r2", model=retired_id, endpoint_id=f"{retired_id}:retired")
        )
        is None
    )

    # 3. Batch _run_embeddings works with ForbiddenMirrorMapping.
    emb_resp = await batch_dispatch._run_embeddings(
        services,
        ExecutionContext(
            user_ctx={"user_id": "u-pr5b", "role": "free", "authenticated": False},
            origin=_origin("/v1/embeddings"),
            admission=UNTRACKED,
            batch=None,
            timeout_probe=None,
        ),
        {"model": embed_id, "input": "batch check"},
        app=None,
        protocol_profile=None,
    )
    assert emb_resp["data"][0]["embedding"] == [1.0, 2.0]

    # 4. Experiments / Research inventory reads live_routing_table without touching legacy mirrors.
    inventory = await load_inventory(shared_router, op_store, app_services=services)
    assert chat_id in inventory.routes
    assert retired_id not in inventory.routes

    # 5. FastAPI read-only endpoints: /v1/models, /internal/model-catalog, /health, /site-config,
    #    and Admin /admin/routing/provider-routes/{model_id}.
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    app = FastAPI()
    app.state.services = services
    app.include_router(models.router)
    app.include_router(internal_lookups.router)
    app.include_router(health.router)
    app.include_router(site_config.router)
    app.include_router(provider_routes.router)
    app.dependency_overrides[get_services] = lambda: services
    app.dependency_overrides[require_dispatch_token] = lambda: None
    app.dependency_overrides[verify_admin_access] = lambda: {
        "authenticated": True,
        "user_id": "admin-pr5b",
        "role": "admin",
        "auth_method": "admin_token",
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        models_resp = await client.get("/v1/models")
        assert models_resp.status_code == 200, models_resp.text
        listed_ids = {item["id"] for item in models_resp.json()["data"]}
        assert chat_id in listed_ids
        assert embed_id in listed_ids
        assert retired_id not in listed_ids

        cat_resp = await client.get(
            "/internal/model-catalog",
            params={"user_id": "u-pr5b"},
        )
        assert cat_resp.status_code == 200, cat_resp.text
        cat_ids = set(cat_resp.json()["models"])
        assert chat_id in cat_ids
        assert retired_id not in cat_ids

        health_resp = await client.get("/health/deep")
        assert health_resp.status_code == 200, health_resp.text
        assert health_resp.json()["status"] == "healthy"

        site_resp = await client.get("/site-config")
        assert site_resp.status_code == 200, site_resp.text

        admin_resp = await client.get(
            f"/admin/routing/provider-routes/{chat_id}",
            headers={"Authorization": "Bearer test-admin"},
        )
        assert admin_resp.status_code == 200, admin_resp.text
        assert len(admin_resp.json()["routes"]) == 1

    # 6. Hot-path admission (resolve_readonly_model_view) works under ForbiddenMirrorMapping.
    view = resolve_readonly_model_view(services, chat_alias, shared_router)
    assert view is not None
    assert view.model_id == chat_id
    assert resolve_readonly_model_view(services, retired_id, shared_router) is None

    # 6b. Live reconcile_model publishes a runtime model without reading or writing legacy mirrors.
    from tests.fixtures.routing_runtime import (
        FakeConfigStore,
        FakeOperationalStore,
        InMemoryVersionedRoutingDB,
        seed_cloud_candidate,
    )

    rt_model_id = "pr5b-reconciled-runtime"
    rt_db = InMemoryVersionedRoutingDB()
    seed_cloud_candidate(
        rt_db,
        model_id=rt_model_id,
        route_id=f"{rt_model_id}:r1",
        provider="openrouter",
        base_url="https://openrouter.ai/api/v1",
        api_key_id=None,
    )
    rt_db.keys["k-or"] = ("openrouter", "sk-or-pr5b-test-key", "active", "free")
    rt_db.settings[f"model_router_strategy:{rt_model_id}"] = "fixed"
    rt_db.settings[f"model_required_role:{rt_model_id}"] = "free"
    rt_db.bump(rt_model_id)
    monkeypatch.setattr(
        "serving.routing_runtime.specs.resolve_base_url_host",
        AsyncMock(return_value=["93.184.216.34"]),
    )
    reconciled_bundle = await services.routing_reconciler.reconcile_model(
        rt_model_id,
        config_store=FakeConfigStore(rt_db),
        op_store=FakeOperationalStore(rt_db),
    )
    assert reconciled_bundle is not None
    assert live_table.resolve(rt_model_id) is reconciled_bundle

    # 7. Anthropic /v1/messages endpoint works under ForbiddenMirrorMapping.
    async def on_messages(body: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        return {
            "id": "msg-pr5b",
            "type": "message",
            "role": "assistant",
            "model": body["model"],
            "content": [{"type": "text", "text": "anthropic-ok"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 2, "output_tokens": 2},
        }

    chat_adapter.messages = on_messages  # type: ignore[method-assign]
    msg_app = FastAPI()
    msg_app.state.services = services
    msg_app.include_router(anthropic_messages.router)
    msg_app.dependency_overrides[get_services] = lambda: services
    msg_app.dependency_overrides[verify_api_key] = lambda: {
        "authenticated": True,
        "user_id": "u-pr5b",
        "role": "free",
    }
    async with AsyncClient(transport=ASGITransport(app=msg_app), base_url="http://test") as client:
        msg_resp = await client.post(
            "/v1/messages",
            json={
                "model": chat_alias,
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert msg_resp.status_code == 200, msg_resp.text
        assert msg_resp.json()["content"][0]["text"] == "anthropic-ok"
        assert chat_bundle.active_leases == 0
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_bootstrap_initialize_leaves_legacy_mirrors_empty_and_serves_chat_and_embeddings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cold-start bootstrap publishes chat + embedding models solely into LiveRoutingTable."""
    monkeypatch.setenv("DB_ENABLED", "false")
    monkeypatch.setenv("API_KEY_SECRET", "p" * 32)
    monkeypatch.setenv("JWT_SECRET_KEY", "j" * 32)
    monkeypatch.setenv("ADMIN_TOKEN", "a" * 32)
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "")
    monkeypatch.setenv("LOCAL_DEPLOYMENT_URL", "http://127.0.0.1:9301")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-boot-embed")

    catalog_doc = {
        "models": [
            {
                "id": "boot-chat",
                "name": "Boot Chat",
                "provider": "vllm",
                "base_url": "${LOCAL_DEPLOYMENT_URL}",
                "context_length": 8192,
                "max_output_length": 2048,
                "aliases": ["boot-chat-alias"],
                "route": [
                    {
                        "kind": "vllm",
                        "weight": 1.0,
                        "base_url": "${LOCAL_DEPLOYMENT_URL}",
                    }
                ],
            },
            {
                "id": "boot-embed",
                "name": "Boot Embed",
                "type": "embedding",
                "provider": "openai_compat",
                "base_url": "http://127.0.0.1:9302/v1",
                "api_key": "${OPENAI_API_KEY}",
                "aliases": ["boot-embed-alias"],
            },
        ]
    }
    monkeypatch.setenv("MODEL_CATALOG", encode_config_document(catalog_doc))
    app_config.reset_state()
    get_settings.cache_clear()

    with (
        patch("serving.servers.bootstrap._load_app_config", AsyncMock()),
        patch("serving.servers.bootstrap._init_db_pools", return_value=None),
        patch("serving.servers.bootstrap._apply_routing_manager", return_value=None),
    ):
        services = await bootstrap.initialize()

    try:
        assert services.router.routes == {}
        assert services.router.embedding_routes == {}
        assert services.embedding_adapters == {}

        chat_bundle = services.live_routing_table.resolve("boot-chat")
        assert chat_bundle is not None
        assert services.live_routing_table.resolve("boot-chat-alias") is chat_bundle

        embed_bundle = services.live_routing_table.resolve("boot-embed")
        assert embed_bundle is not None
        assert embed_bundle.embedding_adapter is not None
        assert services.live_routing_table.resolve("boot-embed-alias") is embed_bundle
    finally:
        await bootstrap.shutdown(services)
        app_config.reset_state()
        get_settings.cache_clear()

    assert services.live_routing_table.all_bundles() == {}
    assert services.live_routing_table.inflight_bundle_leases() == []


@pytest.mark.asyncio
async def test_two_phase_shutdown_pauses_maintenance_drains_leases_dedupes_stops_and_closes_stores_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two-phase shutdown: pause maintenance -> drain leases -> flush -> stop once -> close stores."""
    events: list[str] = []
    live_table = LiveRoutingTable()

    # Real RouteWiseRouter with running probe + quota tasks so Phase 1 pause is exercised end-to-end.
    rw_adapter = _make_chat_adapter(
        "rw-shutdown-model",
        tag="rw-v1",
        port=9240,
        on_aclose=lambda: events.append("rw.adapter.aclose"),
    )
    rw_route_table = FixedRouter()
    rw_route_table.register_route("rw-shutdown-model", [(rw_adapter, 1.0)])
    rw_router = RouteWiseRouter(
        rw_route_table,
        config=RouteWiseConfig(),
    )

    # Keep probe and quota loops alive as controllable background tasks.
    async def sleepy_loop() -> None:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            raise

    rw_router._lifecycle_started = True
    rw_router._probe_task = asyncio.create_task(sleepy_loop())
    rw_router._quota_refresh_task = asyncio.create_task(sleepy_loop())

    orig_rw_stop = rw_router.stop

    async def tracked_rw_stop() -> None:
        events.append("rw_router.stop")
        await orig_rw_stop()

    monkeypatch.setattr(rw_router, "stop", tracked_rw_stop)

    bundle = _make_chat_bundle(
        "rw-shutdown-model",
        rw_adapter,
        rev=1,
        router=rw_router,
        strategy="routewise",
    )
    live_table.publish(bundle)

    # Extra unbundled startup router + DUPLICATE reference to rw_router in services.managed_routers.
    extra_router = _CountingManagedRouter("extra_router", events)

    def record_event(label: str) -> None:
        events.append(label)

    completions_logger = SimpleNamespace(
        stop=AsyncMock(side_effect=lambda: record_event("completions_logger.stop"))
    )
    log_store = SimpleNamespace(
        cleanup=AsyncMock(side_effect=lambda: record_event("log_store.cleanup"))
    )
    operational_store = SimpleNamespace(
        cleanup=AsyncMock(side_effect=lambda: record_event("operational_store.cleanup"))
    )
    db_pools = SimpleNamespace(
        cleanup=AsyncMock(side_effect=lambda: record_event("db_pools.cleanup"))
    )
    routing_manager = SimpleNamespace(
        shutdown=AsyncMock(side_effect=lambda: record_event("routing_manager.shutdown"))
    )

    monkeypatch.setattr(
        bootstrap.spend_ledger,
        "flush_all",
        AsyncMock(side_effect=lambda **_kw: record_event("spend_ledger.flush_all")),
    )
    monkeypatch.setattr(bootstrap, "_LIVE_CONFIG_STOP_SECONDS", 5.0)

    shared_router = FixedRouter()
    services = AppServices(
        router=shared_router,
        model_router_registry=ModelRouterRegistry(
            models_config={}, shared_fixed_router=shared_router
        ),
        live_routing_table=live_table,
        managed_routers=[rw_router, extra_router],
        completions_logger=completions_logger,
        log_store=log_store,
        operational_store=operational_store,
        db_pools=db_pools,
        routing_manager=routing_manager,
    )

    # Simulate an in-flight stream holding a bundle lease while shutdown begins.
    acquired = live_table.acquire("rw-shutdown-model")
    assert acquired is not None
    _acquired_bundle, inflight_lease = acquired
    assert bundle.active_leases == 1

    shutdown_task = asyncio.create_task(bootstrap.shutdown(services))
    # Let Phase 1 run through maintenance pause and enter await_inflight_leases.
    for _ in range(10):
        await asyncio.sleep(0.01)
        if rw_router._maintenance_paused and extra_router.pause_calls == 1:
            break

    # Phase 1 assertions: maintenance paused, NO early stop, stores STILL open.
    assert rw_router._maintenance_paused is True
    assert rw_router._probe_task is None
    assert rw_router._quota_refresh_task is None
    assert extra_router.pause_calls == 1
    assert "rw_router.stop" not in events
    assert "extra_router.stop" not in events
    assert "rw.adapter.aclose" not in events
    assert "completions_logger.stop" not in events
    assert "log_store.cleanup" not in events
    assert "operational_store.cleanup" not in events
    assert "db_pools.cleanup" not in events
    assert not shutdown_task.done()

    # In-flight stream finishes writing usage/logs and releases its lease.
    events.append("inflight.write_complete")
    inflight_lease.release()

    await asyncio.wait_for(shutdown_task, timeout=5.0)

    # Phase 2 assertions: exact ordering, no duplicate stops, zero lingering tasks.
    assert events.count("rw_router.stop") == 1
    assert events.count("extra_router.stop") == 1
    assert events.count("rw.adapter.aclose") == 1
    assert events.index("inflight.write_complete") < events.index("completions_logger.stop")
    assert events.index("inflight.write_complete") < events.index("spend_ledger.flush_all")
    assert events.index("completions_logger.stop") < events.index("rw_router.stop")
    assert events.index("rw_router.stop") < events.index("log_store.cleanup")
    assert events.index("rw_router.stop") < events.index("operational_store.cleanup")
    assert events.index("rw_router.stop") < events.index("db_pools.cleanup")
    assert events.index("rw.adapter.aclose") < events.index("db_pools.cleanup")

    assert live_table.inflight_bundle_leases() == []
    assert not live_table._active_stop_records
    assert not live_table._active_adapter_tasks


@pytest.mark.asyncio
async def test_two_phase_shutdown_timeout_logs_details_and_preserves_shared_router_until_release(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Drain timeout logs (model_id, stamp, active_leases) and never stops a leased shared router."""
    events: list[str] = []
    live_table = LiveRoutingTable()
    shared_managed = _CountingManagedRouter("shared_router", events)

    held_adapter = _make_chat_adapter(
        "model-held",
        tag="held",
        port=9251,
        on_aclose=lambda: events.append("held.adapter.aclose"),
    )
    idle_adapter = _make_chat_adapter(
        "model-idle",
        tag="idle",
        port=9252,
        on_aclose=lambda: events.append("idle.adapter.aclose"),
    )

    held_bundle = _make_chat_bundle(
        "model-held", held_adapter, rev=7, router=shared_managed, strategy="routewise"
    )
    idle_bundle = _make_chat_bundle(
        "model-idle", idle_adapter, rev=8, router=shared_managed, strategy="routewise"
    )
    live_table.publish(held_bundle)
    live_table.publish(idle_bundle)

    # Hold one lease on model-held while sibling model-idle (sharing shared_managed) is idle.
    acquired_held = live_table.acquire("model-held")
    assert acquired_held is not None
    _held_b, held_lease = acquired_held
    monkeypatch.setattr(bootstrap, "_LIVE_CONFIG_STOP_SECONDS", 0.05)
    monkeypatch.setattr(bootstrap.spend_ledger, "flush_all", AsyncMock())

    shared_router = FixedRouter()
    services = AppServices(
        router=shared_router,
        model_router_registry=ModelRouterRegistry(
            models_config={}, shared_fixed_router=shared_router
        ),
        live_routing_table=live_table,
        managed_routers=[shared_managed],
    )

    with caplog.at_level(logging.WARNING, logger="serving.routing_runtime.bundle"):
        await asyncio.wait_for(bootstrap.shutdown(services), timeout=5.0)

    # Timeout warning must name model_id, stamp, and active_leases.
    assert "model-held" in caplog.text
    assert "active_leases=1" in caplog.text
    assert "pr5b-epoch" in caplog.text

    # Idle sibling's exclusive adapter closed, while shared_managed was NOT stopped early!
    assert events.count("idle.adapter.aclose") == 1
    assert shared_managed.stop_calls == 0
    assert "held.adapter.aclose" not in events

    # Releasing the stuck lease drains the remaining bundle and stops shared_managed exactly once.
    held_lease.release()
    await live_table.await_drain_tasks()
    assert shared_managed.stop_calls == 1
    assert events.count("held.adapter.aclose") == 1
    assert live_table.inflight_bundle_leases() == []
    assert not live_table._active_stop_records
    assert not live_table._active_adapter_tasks
