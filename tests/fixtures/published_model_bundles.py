"""Build real routing tables with controlled test adapters."""

from __future__ import annotations

from typing import Any

from routing.routers import FixedRouter, RouteConfig
from serving.adapters.base import ModelConfig
from serving.routing_runtime.bundle import PublishedModelBundle
from serving.routing_runtime.seeding import spec_from_existing_adapter
from serving.routing_runtime.snapshot import SnapshotStamp
from serving.routing_runtime.specs import CompiledEndpoint
from tests.fixtures.routing_runtime import KEY, ControlledAdapter


def make_test_route_adapter(
    model_id: str,
    route_id: str,
    port: int,
    *,
    provider: str = "openai_compat",
    model_type: str = "chat",
    pricing: dict[str, str] | None = None,
    on_chat: Any | None = None,
    on_stream: Any | None = None,
) -> ControlledAdapter:
    cfg = ModelConfig(
        id=model_id,
        name=model_id,
        provider=provider,
        base_url=f"http://127.0.0.1:{port}/v1",
        api_key=KEY,
        model_type=model_type,
        endpoint_id=f"{model_id}:{route_id}",
        deployment_type="provider_api",
        pricing=dict(pricing or {"prompt": "1.0", "completion": "2.0"}),
        context_length=8192,
        max_output_length=1024,
        supports_tools=True,
        input_modalities=["text"],
        route_metadata={
            "route_id": route_id,
            "upstream_provider": provider,
            "route_provider": provider,
            "key_provider": provider,
            "adapter_kind": "openai_compat",
        },
    )
    return ControlledAdapter(cfg, on_chat=on_chat, on_stream=on_stream)


def build_test_model_bundle(
    services: Any,
    model_id: str,
    adapters: list[tuple[ControlledAdapter, float]],
    *,
    aliases: tuple[str, ...] = (),
    revision: int = 1,
    model_type: str = "chat",
    strategy: str = "fixed",
    router: Any | None = None,
    embedding_adapter: Any | None = None,
    published: bool = True,
) -> PublishedModelBundle:
    route = RouteConfig(
        adapters=list(adapters),
        canonical_model_id=model_id,
        required_role="free",
        published=published,
    )
    table = FixedRouter(dispatch_gate=services.security_gate)
    if model_type == "embedding":
        table.register_embedding_route(
            model_id, list(adapters), aliases=list(aliases), required_role="free"
        )
    else:
        table.register_route(
            model_id,
            list(adapters),
            aliases=list(aliases),
            required_role="free",
            published=published,
        )
    compiled: list[CompiledEndpoint] = []
    for adapter, weight in adapters:
        route_id = (adapter.config.route_metadata or {}).get("route_id", "r1")
        spec = spec_from_existing_adapter(
            model_id=model_id,
            model_type=model_type,
            route_id=route_id,
            endpoint_id=adapter.config.endpoint_id,
            weight=weight,
            adapter=adapter,
            origin="runtime_candidate",
        )
        compiled.append(
            CompiledEndpoint(
                spec=spec,
                fingerprint=spec.adapter_fingerprint(),
                adapter=adapter,
                reused=False,
            )
        )
    actual_router = router if router is not None else table
    return PublishedModelBundle(
        model_id=model_id,
        model_type=model_type,
        origin="runtime",
        aliases=aliases,
        required_role="free",
        strategy=strategy,
        stamp=SnapshotStamp(
            epoch="0123456789abcdef",
            model_revision=revision,
            provider_revision=1,
            routewise_defaults_revision=0,
        ),
        endpoints=tuple(compiled),
        route=route,
        route_table=table,
        router=actual_router,
        embedding_adapter=embedding_adapter,
    )
