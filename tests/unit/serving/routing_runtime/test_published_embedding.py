"""A published embedding route must be visible and executable under the same policy."""

from __future__ import annotations

from typing import Any

import pytest

from serving.routing_runtime.view import build_readonly_routing_snapshot
from serving.schemas import EmbeddingRequest
from serving.servers.deps import get_embedding_adapters
from serving.servers.embedding_fallback import FallbackEmbeddingAdapter
from serving.servers.routers.embeddings import EmbeddingServices, execute_embeddings
from serving.surfaces.context import UNTRACKED, ClientOrigin, ExecutionContext
from serving.utils.request_ip import ClientIpInfo
from tests.fixtures.published_model_bundles import build_test_model_bundle, make_test_route_adapter
from tests.fixtures.routing_runtime import make_default_world

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_embedding_view_eligible_endpoints_and_fallback_respect_security_gate_routes() -> (
    None
):
    """Embedding ``PublishedModelView.eligible_endpoints`` must obey
    ``SecurityGate.disabled_route_ids`` and ``allowed_route_ids`` consistently with
    ``execute_embeddings`` / ``FallbackEmbeddingAdapter``.
    """
    services, _db, op_store, _ = make_default_world()
    emb_model = "embed-gated"
    primary_calls = 0
    secondary_calls = 0

    async def _primary_embed(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal primary_calls
        primary_calls += 1
        return {
            "object": "list",
            "data": [{"object": "embedding", "index": 0, "embedding": [0.1]}],
            "model": emb_model,
            "usage": {"prompt_tokens": 2, "total_tokens": 2},
        }

    async def _secondary_embed(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal secondary_calls
        secondary_calls += 1
        return {
            "object": "list",
            "data": [{"object": "embedding", "index": 0, "embedding": [0.2]}],
            "model": emb_model,
            "usage": {"prompt_tokens": 2, "total_tokens": 2},
        }

    emb1 = make_test_route_adapter(emb_model, "emb-r1", 15341, model_type="embedding")
    emb2 = make_test_route_adapter(emb_model, "emb-r2", 15342, model_type="embedding")
    emb1.embeddings = _primary_embed  # type: ignore[attr-defined]
    emb2.embeddings = _secondary_embed  # type: ignore[attr-defined]
    fallback_adapter = FallbackEmbeddingAdapter(
        [emb1, emb2],
        dispatch_gate=services.security_gate,
        model_id=emb_model,
    )
    bundle = build_test_model_bundle(
        services,
        emb_model,
        [(emb1, 1.0), (emb2, 1.0)],
        revision=1,
        model_type="embedding",
        embedding_adapter=fallback_adapter,
    )
    services.live_routing_table.publish(bundle, services=services)

    # 1. disabled_route_ids blocks emb-r1 in both read-only view and live fallback execution.
    services.security_gate.seed_baseline_model(
        emb_model,
        disabled_route_ids=frozenset({"emb-r1"}),
    )
    snap_disabled = build_readonly_routing_snapshot(services.live_routing_table)
    view_disabled = snap_disabled.resolve_model(emb_model)
    assert view_disabled is not None
    assert [ep.route_id for ep in view_disabled.eligible_endpoints] == ["emb-r2"]
    ep1_view = next(ep for ep in view_disabled.endpoints if ep.route_id == "emb-r1")
    assert ep1_view.effective_weight == 0.0 and ep1_view.admitted is False

    origin = ClientOrigin.for_batch(
        path="/v1/embeddings",
        ip=ClientIpInfo(
            client_ip="127.0.0.1",
            peer_ip="127.0.0.1",
            source="peer",
            trusted_proxy_headers=False,
            resolved=True,
        ),
        user_agent="pytest",
    )
    resp = await execute_embeddings(
        EmbeddingRequest(model=emb_model, input="hello"),
        {"model": emb_model, "input": "hello"},
        ExecutionContext(
            user_ctx={"user_id": "u-emb-gate", "role": "pro", "authenticated": True},
            origin=origin,
            admission=UNTRACKED,
            batch=None,
            timeout_probe=None,
        ),
        EmbeddingServices(
            embedding_adapters=await get_embedding_adapters(services),
            router=services.router,
            visibility=None,
            log_store=None,
            completions_logger=None,
            op_store=op_store,
            runtime_settings=None,
            app_services=services,
        ),
    )
    assert resp["data"][0]["embedding"] == [0.2]
    assert primary_calls == 0 and secondary_calls == 1

    # 2. allowed_route_ids restricts eligible_endpoints to emb-r2 alone.
    services.security_gate.seed_baseline_model(
        emb_model,
        allowed_route_ids=frozenset({"emb-r2"}),
    )
    snap_allowed = build_readonly_routing_snapshot(services.live_routing_table)
    view_allowed = snap_allowed.resolve_model(emb_model)
    assert view_allowed is not None
    assert [ep.route_id for ep in view_allowed.eligible_endpoints] == ["emb-r2"]
