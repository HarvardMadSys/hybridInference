"""PR 4 request-binding, atomic rebind, stream handoff, AutoMode, and Shadow lease tests."""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from routing.model_router_registry import ModelRouterRegistry
from routing.model_selection import RequestFeatures, TurnKind, parse_auto_config
from routing.nimbus import NimbusRouter
from routing.routers import FixedRouter, RouteConfig
from routing.routewise.config import RouteWiseConfig
from routing.routewise.hedging import CheckpointBackupDispatch
from routing.routewise.router import HedgePlan, RouteWiseRouter
from routing.strategies.nimbus import CloudTtft, NimbusParams
from serving.adapters.base import ModelConfig
from serving.adapters.engine_admission import AdmissionTerms
from serving.adapters.upstream_limiter import EngineDeclined
from serving.auto_mode import AutoMode, AutoModelUnavailable
from serving.experiments.shadow import LiveServices, ShadowRequest, replay, shadow_services
from serving.experiments.variants import (
    EngineDispatch,
    MessagesTarget,
    Route,
    ServingPlan,
    live_router,
)
from serving.protocols.text_completions import chat_request as text_chat_request
from serving.routing_runtime import checkout as runtime_checkout
from serving.routing_runtime.bundle import LiveRoutingTable, PublishedModelBundle
from serving.routing_runtime.checkout import (
    BoundRequestExecution,
    acquire_shadow_target_lease,
    checkout_embedding_model,
    checkout_model,
)
from serving.routing_runtime.snapshot import SnapshotStamp
from serving.routing_runtime.specs import CompiledEndpoint, EndpointSpec
from serving.schemas import EmbeddingRequest
from serving.servers.routers import anthropic_messages, completions
from serving.servers.routers.anthropic_messages import (
    MessagesConstraints,
    MessagesServices,
    MessagesStream,
    _unstarted_stream_release,
    execute_messages,
)
from serving.servers.routers.completions import (
    ChatOptions,
    ChatServices,
    ChatStream,
    execute_chat,
    release_unstarted_chat_streams,
)
from serving.servers.routers.completions_cost import CostTracker, PricingLookup
from serving.servers.routers.completions_logging import CompletionsLogger
from serving.servers.routers.embeddings import EmbeddingServices, execute_embeddings
from serving.servers.routers.responses import (
    ResponsesServices,
    ResponsesStream,
    execute_responses,
    render_responses_http,
)
from serving.surfaces.context import UNTRACKED, ClientOrigin, ExecutionContext, ShadowRun
from serving.utils import context as req_ctx
from serving.utils.request_ip import ClientIpInfo
from tests.fixtures.routing_runtime import (
    CHAT_PATH,
    MODEL_ID,
    ControlledAdapter,
    chat_request,
    completions_client,
    make_default_world,
    seed_cloud_candidate,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
ROUTERS_DIR = REPO_ROOT / "apps" / "backend" / "serving" / "servers" / "routers"
SURFACES_DIR = REPO_ROOT / "apps" / "backend" / "serving" / "surfaces"


def _origin(path: str = "/v1/chat/completions") -> ClientOrigin:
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


class _TrackingAdmission:
    def __init__(self) -> None:
        self.retargets: list[str] = []

    def retarget(self, model_id: str) -> None:
        self.retargets.append(model_id)


def _make_adapter(
    model_id: str,
    *,
    location: str = "ep1",
    port: int = 9100,
    provider: str = "openai_compat",
    native_format: str = "openai",
    supported_params: list[str] | None = None,
    chat_fn: Any | None = None,
    stream_fn: Any | None = None,
    messages_fn: Any | None = None,
    stream_messages_fn: Any | None = None,
    embeddings_fn: Any | None = None,
) -> ControlledAdapter:
    cfg = ModelConfig(
        id=model_id,
        name=model_id,
        provider=provider,
        base_url=f"http://127.0.0.1:{port}/{location}",
        endpoint_id=f"{model_id}:{location}",
        api_key="sk-test",
        pricing={"prompt": "0.000001", "completion": "0.000001"},
        supported_params=supported_params or [],
        input_modalities=["text"],
    )
    adapter = ControlledAdapter(cfg, on_chat=chat_fn, on_stream=stream_fn)
    adapter.native_format = native_format  # type: ignore[attr-defined]
    if messages_fn is not None:
        adapter.messages = messages_fn  # type: ignore[method-assign]
    if stream_messages_fn is not None:
        adapter.stream_messages = stream_messages_fn  # type: ignore[method-assign]
    if embeddings_fn is not None:
        adapter.embeddings = embeddings_fn  # type: ignore[attr-defined]
    return adapter


def _publish_bundle(
    table: LiveRoutingTable,
    services: Any,
    *,
    model_id: str,
    adapters: list[tuple[Any, float]],
    revision: int = 1,
    aliases: tuple[str, ...] = (),
    required_role: str = "free",
    model_type: str = "chat",
    strategy: str = "fixed",
    router: Any | None = None,
    embedding_adapter: Any | None = None,
    epoch: str = "ep-1",
) -> PublishedModelBundle:
    route_table = FixedRouter(
        health_registry=services.router.endpoint_health_registry,
        dispatch_gate=table.security_gate,
    )
    if model_type == "embedding":
        route = RouteConfig(
            adapters=list(adapters),
            published=True,
            required_role=required_role,
        )
        route_table.embedding_routes[model_id] = route
        for alias in aliases:
            route_table.embedding_routes[alias] = route
    else:
        route_table.register_route(
            model_id,
            list(adapters),
            aliases=list(aliases),
            required_role=required_role,
        )
        route = route_table.routes[model_id]

    compiled = tuple(
        CompiledEndpoint(
            spec=EndpointSpec(
                model_id=model_id,
                route_id=adapter.config.endpoint_id or f"{model_id}:ep{idx}",
                endpoint_id=adapter.config.endpoint_id or f"{model_id}:ep{idx}",
                origin="db",
                model_type=model_type,
                route_type="on_demand",
                upstream_provider=adapter.config.provider,
                adapter_kind="openai_compat",
                key_provider="",
                base_url=adapter.config.base_url or "http://127.0.0.1:9100",
                provider_model_id=adapter.config.provider_model_id or model_id,
                weight=float(weight),
                deployment_type=getattr(adapter.config, "deployment_type", "provider_api"),
            ),
            fingerprint=f"fp-{model_id}-{revision}-{idx}",
            adapter=adapter,
        )
        for idx, (adapter, weight) in enumerate(adapters)
    )
    bundle = PublishedModelBundle(
        model_id=model_id,
        model_type=model_type,  # type: ignore[arg-type]
        origin="catalog",
        aliases=aliases,
        required_role=required_role,
        strategy=strategy,
        stamp=SnapshotStamp(epoch=epoch, model_revision=revision, provider_revision=1),
        endpoints=compiled,
        route=route,
        route_table=route_table,
        router=router if router is not None else route_table,
        embedding_adapter=embedding_adapter,
    )
    table.publish(bundle, services=services)
    return bundle


def _make_light_services() -> tuple[Any, LiveRoutingTable]:
    table = LiveRoutingTable()
    shared_router = FixedRouter(dispatch_gate=table.security_gate)
    services = SimpleNamespace(
        router=shared_router,
        live_routing_table=table,
        embedding_adapters={},
        model_router_registry=None,
        model_visibility_resolver=None,
        log_store=None,
        operational_store=None,
        completions_logger=CompletionsLogger(log_store=None),
        pricing_lookup=PricingLookup(router=shared_router),
        cost_tracker=CostTracker(op_store=None, pricing=PricingLookup(router=shared_router)),
        managed_routers=[],
        auto_mode=None,
    )
    return services, table


# -- 1. Request-binding layer unit contract ------------------------------------


@pytest.mark.asyncio
async def test_checkout_model_and_embedding_alias_and_mirror_fallback() -> None:
    services, table = _make_light_services()
    chat_adapter = _make_adapter("chat-m1", location="a")
    chat_bundle = _publish_bundle(
        table,
        services,
        model_id="chat-m1",
        adapters=[(chat_adapter, 1.0)],
        aliases=("chat-alias",),
        required_role="pro",
    )
    sentinel_policy = SimpleNamespace(mode="strict", default_effort="high")
    chat_bundle.reasoning_policy = sentinel_policy  # type: ignore[attr-defined]

    async with checkout_model(
        "chat-alias", router_exec=services.router, app_services=services
    ) as execution:
        assert execution.bundle is chat_bundle
        assert execution.canonical_model_id == "chat-m1"
        assert execution.route is chat_bundle.route
        assert execution.effective_router_exec is chat_bundle.route_table
        assert execution.effective_required_role == "pro"
        assert execution.security_gate is table.security_gate
        assert execution.reasoning_policy is sentinel_policy
        assert chat_bundle.active_leases == 1
    assert chat_bundle.active_leases == 0

    # PR 5b sole production source: mutating services.router.routes directly is ignored
    # whenever LiveRoutingTable is active; the published bundle remains authoritative.
    override_route = RouteConfig(adapters=[(chat_adapter, 1.0)], published=True)
    services.router.routes["chat-alias"] = override_route
    async with checkout_model(
        "chat-alias", router_exec=services.router, app_services=services
    ) as sole_source_exec:
        assert sole_source_exec.bundle is chat_bundle
        assert sole_source_exec.route is chat_bundle.route
        assert chat_bundle.active_leases == 1
    assert chat_bundle.active_leases == 0

    # Explicit standalone test router injection (no active LiveRoutingTable) still works.
    async with checkout_model(
        "chat-alias", router_exec=services.router, app_services=None
    ) as standalone_exec:
        assert standalone_exec.bundle is None
        assert standalone_exec.route is override_route
        assert chat_bundle.active_leases == 0

    # Embedding checkout holds a lease directly from LiveRoutingTable (even when mirrors empty).
    emb_adapter = _make_adapter("emb-m1", location="e1")
    emb_bundle = _publish_bundle(
        table,
        services,
        model_id="emb-m1",
        adapters=[(emb_adapter, 1.0)],
        model_type="embedding",
        embedding_adapter=emb_adapter,
    )
    async with checkout_embedding_model(
        "emb-m1",
        router_exec=services.router,
        embedding_adapters={},
        app_services=services,
    ) as emb_exec:
        assert emb_exec.bundle is emb_bundle
        assert emb_exec.embedding_adapter is emb_adapter
        assert emb_bundle.active_leases == 1
    assert emb_bundle.active_leases == 0


@pytest.mark.asyncio
async def test_handoff_transfers_ownership_and_blocks_reuse_or_rebind() -> None:
    services, table = _make_light_services()
    adapter = _make_adapter("m-handoff", location="a")
    bundle = _publish_bundle(table, services, model_id="m-handoff", adapters=[(adapter, 1.0)])

    class _FakeStream:
        def __init__(self) -> None:
            self.owner: Any = None

        def bind_stream_lease(self, owner: Any) -> None:
            self.owner = owner

    # Failure inside bind_owner retains ownership and releases on exit.
    def _boom(_target: Any, _owner: Any) -> None:
        raise ValueError("attach failed")

    with pytest.raises(ValueError, match="attach failed"):
        async with checkout_model(
            "m-handoff", router_exec=services.router, app_services=services
        ) as exec_fail:
            assert bundle.active_leases == 1
            exec_fail.handoff(_FakeStream(), bind_owner=_boom)
    assert bundle.active_leases == 0

    # Successful handoff keeps lease alive past context exit and blocks reuse/rebind.
    stream = _FakeStream()
    async with checkout_model(
        "m-handoff", router_exec=services.router, app_services=services
    ) as exec_ok:
        returned = exec_ok.handoff(stream)
        assert returned is stream
        assert exec_ok.handed_off is True
        with pytest.raises(RuntimeError, match="handoff"):
            exec_ok.handoff(_FakeStream())
        with pytest.raises(RuntimeError, match="handoff"):
            await exec_ok.try_rebind("m-handoff", validator=lambda _c: asyncio.sleep(0))
        with pytest.raises(RuntimeError, match="handoff"):
            exec_ok.fork_child_execution()
        with pytest.raises(RuntimeError, match="handoff"):
            exec_ok.push_lease_context()
    assert bundle.active_leases == 1
    stream.owner.release()
    stream.owner.release()  # idempotent
    assert bundle.active_leases == 0


@pytest.mark.asyncio
async def test_try_rebind_atomic_version_consistency_refusal_and_cancellation() -> None:
    services, table = _make_light_services()
    src_adapter = _make_adapter("src-model", location="s1")
    tgt_v1_adapter = _make_adapter("tgt-model", location="t1")
    tgt_v2_adapter = _make_adapter("tgt-model", location="t2")

    src_bundle = _publish_bundle(
        table, services, model_id="src-model", adapters=[(src_adapter, 1.0)], revision=1
    )
    tgt_v1 = _publish_bundle(
        table, services, model_id="tgt-model", adapters=[(tgt_v1_adapter, 1.0)], revision=1
    )

    # 1) Target republishes mid-validation: selected adapter and held lease stay on v1.
    payload = {"model": "src-model", "max_tokens": 32}
    tgt_v2_holder: list[PublishedModelBundle] = []
    async with checkout_model(
        "src-model", router_exec=services.router, app_services=services
    ) as execution:
        assert src_bundle.active_leases == 1

        async def _validate_with_concurrent_publish(cand: BoundRequestExecution) -> Any:
            assert cand.bundle is tgt_v1
            assert src_bundle.active_leases == 1
            assert tgt_v1.active_leases == 1
            # Publish v2 of target mid-validation.
            v2 = _publish_bundle(
                table,
                services,
                model_id="tgt-model",
                adapters=[(tgt_v2_adapter, 1.0)],
                revision=2,
            )
            tgt_v2_holder.append(v2)
            assert tgt_v1.retired is True
            assert tgt_v1.drained is False
            return cand.route.adapters[0][0]  # type: ignore[union-attr]

        def _commit(_rebound: BoundRequestExecution, _selected: Any) -> None:
            payload["model"] = "tgt-model"
            payload["max_tokens"] = 512

        ok, selected = await execution.try_rebind(
            "tgt-model",
            validator=_validate_with_concurrent_publish,
            on_commit=_commit,
        )
        assert ok is True
        assert selected is tgt_v1_adapter
        assert execution.bundle is tgt_v1
        assert payload == {"model": "tgt-model", "max_tokens": 512}
        assert src_bundle.active_leases == 0
        assert tgt_v1.active_leases == 1
        assert tgt_v2_holder[0].active_leases == 0
    assert tgt_v1.active_leases == 0
    assert tgt_v1.drained is True
    await table.await_drain_tasks()
    assert tgt_v1_adapter.aclose_calls == 1

    # 2) Recoverable refusal releases only candidate lease; original binding & body intact.
    orig_body = {"model": "src-model", "max_tokens": 32}
    async with checkout_model(
        "src-model", router_exec=services.router, app_services=services
    ) as execution:

        async def _refuse(cand: BoundRequestExecution) -> Any:
            assert cand.bundle is tgt_v2_holder[0]
            assert tgt_v2_holder[0].active_leases == 1
            raise HTTPException(503, "target down")

        ok, selected = await execution.try_rebind(
            "tgt-model",
            validator=_refuse,
            recoverable_exceptions=(HTTPException,),
        )
        assert ok is False and selected is None
        assert execution.bundle is src_bundle
        assert orig_body == {"model": "src-model", "max_tokens": 32}
        assert src_bundle.active_leases == 1
        assert tgt_v2_holder[0].active_leases == 0
    assert src_bundle.active_leases == 0

    # 3) Cancellation during validator releases both target and original leases.
    with pytest.raises(asyncio.CancelledError):
        async with checkout_model(
            "src-model", router_exec=services.router, app_services=services
        ) as execution:

            async def _cancel(_cand: BoundRequestExecution) -> Any:
                raise asyncio.CancelledError

            await execution.try_rebind(
                "tgt-model",
                validator=_cancel,
                recoverable_exceptions=(HTTPException,),
            )
    assert src_bundle.active_leases == 0
    assert tgt_v2_holder[0].active_leases == 0


@pytest.mark.asyncio
async def test_fork_child_execution_shares_parent_bundle_and_refuses_drained() -> None:
    services, table = _make_light_services()
    a1 = _make_adapter("m-fork", location="v1")
    a2 = _make_adapter("m-fork", location="v2")
    b1 = _publish_bundle(table, services, model_id="m-fork", adapters=[(a1, 1.0)], revision=1)

    parent = checkout_model("m-fork", router_exec=services.router, app_services=services)
    assert b1.active_leases == 1
    b2 = _publish_bundle(table, services, model_id="m-fork", adapters=[(a2, 1.0)], revision=2)
    assert b1.retired is True and b1.drained is False

    child = parent.fork_child_execution()
    assert child.bundle is b1
    assert b1.active_leases == 2
    assert b2.active_leases == 0

    parent.release()
    assert b1.active_leases == 1
    assert b1.drained is False
    child.release()
    assert b1.active_leases == 0
    assert b1.drained is True

    with pytest.raises(RuntimeError, match="release"):
        parent.fork_child_execution()
    await table.await_drain_tasks()


def test_http_routers_have_no_raw_bundle_lease_handling() -> None:
    forbidden_calls = {
        "acquire_lease",
        "_release_bundle_lease",
        "_release_messages_bundle_lease",
        "_release_lease",
    }
    surface_paths = sorted(SURFACES_DIR.rglob("*.py"))
    assert surface_paths, f"expected surface modules under {SURFACES_DIR}"
    guarded_paths = [
        *(
            ROUTERS_DIR / name
            for name in ("completions.py", "anthropic_messages.py", "embeddings.py")
        ),
        *surface_paths,
    ]
    for path in guarded_paths:
        label = path.relative_to(REPO_ROOT / "apps" / "backend").as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Name) and func.id in forbidden_calls:
                    pytest.fail(f"{label}:{node.lineno} calls raw lease helper {func.id!r}")
                if isinstance(func, ast.Attribute) and func.attr in forbidden_calls:
                    pytest.fail(f"{label}:{node.lineno} calls raw lease method {func.attr!r}")
                if (
                    isinstance(func, ast.Attribute)
                    and func.attr == "acquire"
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "live_table"
                ):
                    pytest.fail(f"{label}:{node.lineno} calls live_table.acquire directly")
            elif (
                isinstance(node, ast.ImportFrom) and node.module == "serving.routing_runtime.bundle"
            ):
                imported = {a.name for a in node.names}
                assert "wrap_stream_with_bundle_lease" not in imported, (
                    f"{label}:{node.lineno} imports wrap_stream_with_bundle_lease directly"
                )


# -- 2. Failure-injection & surface lifecycle regressions ----------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["chat", "messages", "embeddings"])
async def test_cancellation_during_access_check_releases_lease(
    monkeypatch: pytest.MonkeyPatch, surface: str
) -> None:
    services, table = _make_light_services()
    adapter = _make_adapter("cancel-model", location="c1")
    bundle = _publish_bundle(
        table,
        services,
        model_id="cancel-model",
        adapters=[(adapter, 1.0)],
        model_type="embedding" if surface == "embeddings" else "chat",
        embedding_adapter=adapter if surface == "embeddings" else None,
    )

    entered = asyncio.Event()
    never = asyncio.Event()

    async def _blocking_access(*_args: Any, **_kwargs: Any) -> Any:
        entered.set()
        await never.wait()
        return None

    monkeypatch.setattr(runtime_checkout, "model_access_denial", _blocking_access)
    ctx = ExecutionContext(
        user_ctx={"user_id": "u1", "role": "pro", "authenticated": True},
        origin=_origin(),
        admission=_TrackingAdmission(),  # type: ignore[arg-type]
        batch=None,
        timeout_probe=None,
    )

    if surface == "chat":
        coro = execute_chat(
            {"model": "cancel-model", "messages": [{"role": "user", "content": "hi"}]},
            ctx,
            ChatServices(
                router=services.router,
                model_router_registry=None,
                visibility=None,
                log_store=None,
                completions_logger=services.completions_logger,
                pricing_lookup=services.pricing_lookup,
                cost_tracker=services.cost_tracker,
                app_services=services,
            ),
            ChatOptions.online(None),
        )
    elif surface == "messages":
        coro = execute_messages(
            {
                "model": "cancel-model",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "hi"}],
            },
            ctx,
            MessagesServices(
                router=services.router,
                log_store=None,
                op_store=None,
                visibility=None,
                completions_logger=services.completions_logger,
                app_services=services,
            ),
            MessagesConstraints.online(),
        )
    else:
        coro = execute_embeddings(
            EmbeddingRequest(model="cancel-model", input="hello"),
            {"model": "cancel-model", "input": "hello"},
            ctx,
            EmbeddingServices(
                embedding_adapters=services.embedding_adapters,
                router=services.router,
                visibility=None,
                log_store=None,
                completions_logger=services.completions_logger,
                op_store=None,
                runtime_settings=None,
                app_services=services,
            ),
        )

    task = asyncio.create_task(coro)
    await asyncio.wait_for(entered.wait(), 5.0)
    assert bundle.active_leases == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert bundle.active_leases == 0


@pytest.mark.asyncio
async def test_messages_small_budget_reroute_target_republish_keeps_adapter_and_lease_same_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services, table = _make_light_services()
    served_by: list[str] = []
    leases_seen_at_dispatch: list[tuple[int, int, int]] = []

    reasoning_adapter = _make_adapter(
        "reason-big",
        location="big",
        supported_params=["reasoning_effort"],
    )
    fast_v1_adapter = _make_adapter("fast-small", location="v1")
    fast_v2_adapter = _make_adapter("fast-small", location="v2")

    src_bundle = _publish_bundle(
        table, services, model_id="reason-big", adapters=[(reasoning_adapter, 1.0)], revision=1
    )
    tgt_v1 = _publish_bundle(
        table, services, model_id="fast-small", adapters=[(fast_v1_adapter, 1.0)], revision=1
    )
    tgt_v2_box: list[PublishedModelBundle] = []

    async def _fast_v1_messages(body: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        served_by.append("v1")
        v2_leases = tgt_v2_box[0].active_leases if tgt_v2_box else -1
        leases_seen_at_dispatch.append((src_bundle.active_leases, tgt_v1.active_leases, v2_leases))
        return {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": body["model"],
            "content": [{"type": "text", "text": "fast v1 answer"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 5, "output_tokens": 3},
        }

    async def _fast_v2_messages(body: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        served_by.append("v2")
        return {
            "id": "msg_2",
            "type": "message",
            "role": "assistant",
            "model": body["model"],
            "content": [{"type": "text", "text": "fast v2 answer"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 5, "output_tokens": 3},
        }

    fast_v1_adapter.messages = _fast_v1_messages  # type: ignore[method-assign]
    fast_v2_adapter.messages = _fast_v2_messages  # type: ignore[method-assign]

    from serving.surfaces.messages import preparation as messages_preparation

    monkeypatch.setattr(messages_preparation, "_SMALL_MAXTOK_REROUTE_TARGET", "fast-small")
    monkeypatch.setattr(messages_preparation, "_SMALL_MAXTOK_THRESHOLD", 64)
    monkeypatch.setattr(messages_preparation, "_SMALL_MAXTOK_FLOOR", 512)

    async def _always_reroute() -> bool:
        return True

    monkeypatch.setattr(messages_preparation, "_reroute_enabled", _always_reroute)

    orig_access = runtime_checkout.model_access_denial

    async def _republish_target_on_reroute_access(
        route: Any, model_id: str, *args: Any, **kwargs: Any
    ) -> Any:
        if model_id == "fast-small" and not tgt_v2_box:
            # Publish v2 of fast-small right in the middle of reroute validation.
            v2 = _publish_bundle(
                table,
                services,
                model_id="fast-small",
                adapters=[(fast_v2_adapter, 1.0)],
                revision=2,
            )
            tgt_v2_box.append(v2)
        return await orig_access(route, model_id, *args, **kwargs)

    monkeypatch.setattr(
        runtime_checkout, "model_access_denial", _republish_target_on_reroute_access
    )

    admission = _TrackingAdmission()
    ctx = ExecutionContext(
        user_ctx={"user_id": "u1", "role": "pro", "authenticated": True},
        origin=_origin("/v1/messages"),
        admission=admission,  # type: ignore[arg-type]
        batch=None,
        timeout_probe=None,
    )
    outcome = await execute_messages(
        {
            "model": "reason-big",
            "max_tokens": 32,
            "messages": [{"role": "user", "content": "Give a short title"}],
        },
        ctx,
        MessagesServices(
            router=services.router,
            log_store=None,
            op_store=None,
            visibility=None,
            completions_logger=services.completions_logger,
            app_services=services,
        ),
        MessagesConstraints.online(),
    )
    assert isinstance(outcome, anthropic_messages.MessagesResponse)
    assert served_by == ["v1"]
    assert leases_seen_at_dispatch == [(0, 1, 0)]
    assert admission.retargets == ["fast-small"]
    assert src_bundle.active_leases == 0
    assert tgt_v1.active_leases == 0
    assert tgt_v2_box[0].active_leases == 0
    assert tgt_v1.drained is True
    await table.await_drain_tasks()
    assert fast_v1_adapter.aclose_calls == 1


@pytest.mark.asyncio
async def test_unstarted_stream_cleanup_releases_lease_across_surfaces() -> None:
    services, table = _make_light_services()
    upstream_closed = asyncio.Event()

    async def _slow_stream(_adapter: Any, _messages: Any, _params: Any):
        try:
            yield {
                "id": "c1",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "m-unstarted",
                "choices": [{"index": 0, "delta": {"content": "hello"}, "finish_reason": None}],
            }
            await asyncio.sleep(60)
        finally:
            upstream_closed.set()

    adapter = _make_adapter("m-unstarted", location="u1", stream_fn=_slow_stream)
    bundle = _publish_bundle(table, services, model_id="m-unstarted", adapters=[(adapter, 1.0)])
    ctx = ExecutionContext(
        user_ctx={"user_id": "u1", "role": "pro", "authenticated": True},
        origin=_origin(),
        admission=UNTRACKED,
        batch=None,
        timeout_probe=None,
    )
    chat_services = ChatServices(
        router=services.router,
        model_router_registry=None,
        visibility=None,
        log_store=None,
        completions_logger=services.completions_logger,
        pricing_lookup=services.pricing_lookup,
        cost_tracker=services.cost_tracker,
        app_services=services,
    )

    # 1) ChatStream primed, then body never iterated (first-send failure).
    dep = release_unstarted_chat_streams()
    held = await dep.__anext__()
    stream = await execute_chat(
        {"model": "m-unstarted", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
        ctx,
        chat_services,
        ChatOptions.online(None),
    )
    assert isinstance(stream, ChatStream)
    held.append(stream)
    assert bundle.active_leases == 1
    await stream.prime()
    assert bundle.active_leases == 1
    # Simulate Starlette abandoning response without iterating frames().
    with pytest.raises(StopAsyncIteration):
        await dep.__anext__()
    await asyncio.wait_for(upstream_closed.wait(), 5.0)
    assert bundle.active_leases == 0

    # 2) ResponsesStream delegated from ChatStream, abandoned before iterating events.
    upstream_closed.clear()
    dep_resp = release_unstarted_chat_streams()
    held_resp = await dep_resp.__anext__()
    resp_stream = await execute_responses(
        {"model": "m-unstarted", "stream": True, "input": "hi"},
        ctx,
        ResponsesServices(chat=chat_services, response_store=None),
    )
    assert isinstance(resp_stream, ResponsesStream)
    assert resp_stream.chat_stream is not None
    assert bundle.active_leases == 1

    async def _never_receive() -> dict[str, Any]:
        await asyncio.sleep(60)
        return {"type": "http.request", "body": b"", "more_body": False}

    fake_request = Request(
        {"type": "http", "method": "POST", "path": "/v1/responses", "headers": []},
        receive=_never_receive,
    )
    await render_responses_http(resp_stream, fake_request, streams=held_resp)
    with pytest.raises(StopAsyncIteration):
        await dep_resp.__anext__()
    await asyncio.wait_for(upstream_closed.wait(), 5.0)
    assert bundle.active_leases == 0

    # 3) MessagesStream never iterated: _unstarted_stream_release drops lease & health claim.
    msg_dep = _unstarted_stream_release()
    held_msg = await msg_dep.__anext__()
    msg_stream = await execute_messages(
        {
            "model": "m-unstarted",
            "max_tokens": 32,
            "stream": True,
            "messages": [{"role": "user", "content": "hi"}],
        },
        ctx,
        MessagesServices(
            router=services.router,
            log_store=None,
            op_store=None,
            visibility=None,
            completions_logger=services.completions_logger,
            app_services=services,
        ),
        MessagesConstraints.online(),
    )
    assert isinstance(msg_stream, MessagesStream)
    held_msg.append(msg_stream)
    assert bundle.active_leases == 1
    with pytest.raises(StopAsyncIteration):
        await msg_dep.__anext__()
    assert bundle.active_leases == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_mode", [False, True, "disconnect"])
async def test_messages_teardown_releases_lease_after_log_and_observation(
    stream_mode: bool | str,
) -> None:
    services, table = _make_light_services()
    leases_at_log: list[int] = []
    leases_at_obs: list[int] = []

    class _SpyLogger(CompletionsLogger):
        def schedule_log(self, request_id: str, log_data: dict[str, Any]) -> None:
            leases_at_log.append(bundle.active_leases)

    class _SpyRouteWise(RouteWiseRouter):
        def record_observation(self, obs: Any) -> None:
            leases_at_obs.append(bundle.active_leases)
            super().record_observation(obs)

    async def _stream_ok(_adapter: Any, _messages: Any, _params: Any):
        yield {
            "id": "c1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "rw-msg",
            "choices": [{"index": 0, "delta": {"content": "hello"}, "finish_reason": None}],
        }
        if stream_mode == "disconnect":
            await asyncio.sleep(60)
        yield {
            "id": "c1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "rw-msg",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        }
        yield "data: [DONE]\n\n"

    adapter = _make_adapter("rw-msg", location="rw1", stream_fn=_stream_ok)
    route_table = FixedRouter(
        health_registry=services.router.endpoint_health_registry,
        dispatch_gate=table.security_gate,
    )
    route_table.register_route("rw-msg", [(adapter, 1.0)])
    rw_router = _SpyRouteWise(
        route_table=route_table,
        config=RouteWiseConfig(),
        health_registry=services.router.endpoint_health_registry,
        dispatch_gate=table.security_gate,
    )
    bundle = _publish_bundle(
        table,
        services,
        model_id="rw-msg",
        adapters=[(adapter, 1.0)],
        strategy="routewise",
        router=rw_router,
    )

    spy_logger = _SpyLogger(log_store=SimpleNamespace())
    ctx = ExecutionContext(
        user_ctx={"user_id": "u1", "role": "pro", "authenticated": True},
        origin=_origin("/v1/messages"),
        admission=UNTRACKED,
        batch=None,
        timeout_probe=None,
    )
    outcome = await execute_messages(
        {
            "model": "rw-msg",
            "max_tokens": 64,
            "stream": bool(stream_mode),
            "messages": [{"role": "user", "content": "hi"}],
        },
        ctx,
        MessagesServices(
            router=services.router,
            log_store=SimpleNamespace(),
            op_store=None,
            visibility=None,
            completions_logger=spy_logger,
            app_services=services,
        ),
        MessagesConstraints.online(),
    )
    if stream_mode:
        assert isinstance(outcome, MessagesStream)
        assert bundle.active_leases == 1
        if stream_mode == "disconnect":
            first_chunks: list[bytes] = []
            async for frame in outcome.frames:
                first_chunks.append(frame)
                if b"content_block_delta" in frame:
                    break
            await outcome.aclose()
            await outcome.aclose()  # idempotent
        else:
            async for _frame in outcome.frames:
                pass
            await outcome.aclose()
    else:
        assert isinstance(outcome, anthropic_messages.MessagesResponse)

    assert bundle.active_leases == 0
    assert len(leases_at_log) == 1 and leases_at_log[0] >= 1
    if stream_mode != "disconnect":
        assert len(leases_at_obs) == 1 and leases_at_obs[0] >= 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_mode", [False, True])
async def test_messages_nimbus_local_decline_spillover_forks_same_bundle_across_hot_reload(
    stream_mode: bool,
) -> None:
    services, table = _make_light_services()
    served_by: list[str] = []

    local_v1 = _make_adapter("nimbus-m", location="local-v1", port=9199)
    local_v1.config.deployment_type = "self_hosted"
    local_v1.config.admission = "nimbus"
    cloud_v1 = _make_adapter("nimbus-m", location="cloud-v1", port=9201)
    cloud_v1.config.deployment_type = "provider_api"
    cloud_v2 = _make_adapter("nimbus-m", location="cloud-v2", port=9202)
    cloud_v2.config.deployment_type = "provider_api"

    v1_route_table = FixedRouter(
        health_registry=services.router.endpoint_health_registry,
        dispatch_gate=table.security_gate,
    )
    v1_route_table.register_route("nimbus-m", [(local_v1, 1.0), (cloud_v1, 1.0)])
    nimbus = NimbusRouter(
        params=NimbusParams(cloud_ttft=CloudTtft(fixed_ms=100.0, per_input_token_ms=0.1)),
        health_registry=services.router.endpoint_health_registry,
        dispatch_gate=table.security_gate,
    )
    nimbus.attach_route_table(v1_route_table, model_scope=("nimbus-m",))
    v1_bundle = _publish_bundle(
        table,
        services,
        model_id="nimbus-m",
        adapters=[(local_v1, 1.0), (cloud_v1, 1.0)],
        revision=1,
        strategy="nimbus",
        router=nimbus,
    )
    v2_holder: list[PublishedModelBundle] = []

    # Guard: spillover must NEVER call v1_bundle.acquire_lease() directly.
    def _forbid_direct_acquire() -> Any:
        raise AssertionError("spillover must fork from live parent lease, not call acquire_lease()")

    v1_bundle.acquire_lease = _forbid_direct_acquire  # type: ignore[method-assign]

    async def _local_declines(_body: dict[str, Any], **_kw: Any) -> Any:
        # Publish v2 BEFORE declining to cloud so model-name re-lookup would hit v2.
        if not v2_holder:
            v2_holder.append(
                _publish_bundle(
                    table,
                    services,
                    model_id="nimbus-m",
                    adapters=[(cloud_v2, 1.0)],
                    revision=2,
                    strategy="fixed",
                )
            )
        raise EngineDeclined("local_busy")

    async def _local_stream_declines(_body: dict[str, Any], **_kw: Any):
        if not v2_holder:
            v2_holder.append(
                _publish_bundle(
                    table,
                    services,
                    model_id="nimbus-m",
                    adapters=[(cloud_v2, 1.0)],
                    revision=2,
                    strategy="fixed",
                )
            )
        raise EngineDeclined("local_busy")
        yield b""  # pragma: no cover

    async def _cloud_v1_chat(
        _adapter: ControlledAdapter, _messages: Any, _params: Any
    ) -> dict[str, Any]:
        served_by.append("cloud-v1")
        assert v1_bundle.active_leases >= 2  # parent + forked child both live
        assert v2_holder[0].active_leases == 0
        return {
            "id": "chatcmpl_cloud_v1",
            "object": "chat.completion",
            "created": 1,
            "model": "nimbus-m",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "cloud v1"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        }

    async def _cloud_v1_stream(_adapter: ControlledAdapter, _messages: Any, _params: Any):
        served_by.append("cloud-v1")
        assert v1_bundle.active_leases >= 2  # parent stream + forked child stream both live
        assert v2_holder[0].active_leases == 0
        yield {
            "id": "chatcmpl_cloud_v1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "nimbus-m",
            "choices": [{"index": 0, "delta": {"content": "cloud v1"}, "finish_reason": None}],
        }
        yield {
            "id": "chatcmpl_cloud_v1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "nimbus-m",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        }
        yield "data: [DONE]\n\n"

    local_v1.messages = _local_declines  # type: ignore[method-assign]
    local_v1.stream_messages = _local_stream_declines  # type: ignore[method-assign]
    cloud_v1._on_chat = _cloud_v1_chat
    cloud_v1._on_stream = _cloud_v1_stream

    ctx = ExecutionContext(
        user_ctx={"user_id": "u1", "role": "pro", "authenticated": True},
        origin=_origin("/v1/messages"),
        admission=UNTRACKED,
        batch=None,
        timeout_probe=None,
    )
    outcome = await execute_messages(
        {
            "model": "nimbus-m",
            "max_tokens": 64,
            "stream": stream_mode,
            "messages": [{"role": "user", "content": "hi"}],
        },
        ctx,
        MessagesServices(
            router=services.router,
            log_store=None,
            op_store=None,
            visibility=None,
            completions_logger=services.completions_logger,
            app_services=services,
        ),
        MessagesConstraints.online(),
    )
    if stream_mode:
        assert isinstance(outcome, MessagesStream)
        chunks = [c async for c in outcome.frames]
        await outcome.aclose()
        assert any(b"cloud v1" in c for c in chunks)
    else:
        assert isinstance(outcome, anthropic_messages.MessagesResponse)

    assert served_by == ["cloud-v1"]
    assert v1_bundle.active_leases == 0
    assert v1_bundle.drained is True
    assert v2_holder[0].active_leases == 0
    await table.await_drain_tasks()


@pytest.mark.asyncio
async def test_shared_routewise_hedge_forks_from_request_lease_not_router_instance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shared RouteWiseRouter across A -> B forks hedge child leases from A's request lease."""
    primary_started = asyncio.Event()
    primary_allow_close = asyncio.Event()
    primary_closing = asyncio.Event()
    backup_allow_win = asyncio.Event()

    primary_rid = f"{MODEL_ID}:primary"
    backup_rid = f"{MODEL_ID}:backup"

    async def _slow_primary(_adapter: ControlledAdapter, _messages: Any, _params: Any):
        primary_started.set()
        try:
            await asyncio.sleep(60)
            yield "data: [DONE]\n\n"
        finally:
            primary_closing.set()
            await asyncio.wait_for(primary_allow_close.wait(), 5.0)

    async def _fast_backup(_adapter: ControlledAdapter, _messages: Any, _params: Any):
        await asyncio.wait_for(backup_allow_win.wait(), 5.0)
        yield {
            "id": "backup",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": MODEL_ID,
            "choices": [{"index": 0, "delta": {"content": "backup-ok"}, "finish_reason": None}],
        }
        yield {
            "id": "backup",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": MODEL_ID,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        }
        yield "data: [DONE]\n\n"

    def _adapter_factory(_kind: str, cfg: Any) -> ControlledAdapter:
        endpoint_id = cfg.endpoint_id if hasattr(cfg, "endpoint_id") else cfg.get("endpoint_id")
        if endpoint_id == primary_rid:
            return ControlledAdapter(cfg, on_stream=_slow_primary)
        if endpoint_id == backup_rid:
            return ControlledAdapter(cfg, on_stream=_fast_backup)
        return ControlledAdapter(cfg)

    services, db, _store, rec = make_default_world(adapter_factory=_adapter_factory)
    seed_cloud_candidate(db, route_id=primary_rid, port=9201, weight=1.0)
    seed_cloud_candidate(db, route_id=backup_rid, port=9202, weight=1.0)
    db.candidates[(MODEL_ID, primary_rid)]["pricing"] = {"prompt": "0.0001", "completion": "0.0001"}
    db.candidates[(MODEL_ID, backup_rid)]["pricing"] = {"prompt": "0.01", "completion": "0.01"}
    db.settings[f"model_router_strategy:{MODEL_ID}"] = "routewise"
    db.bump(MODEL_ID)

    bundle_a = await rec.reconcile_model(MODEL_ID)
    assert bundle_a is not None
    rw_router = bundle_a.router
    assert isinstance(rw_router, RouteWiseRouter)
    assert not hasattr(rw_router, "_inflight_bundle_lease_fork")
    ep_by_id = {ep.spec.route_id: ep.adapter for ep in bundle_a.endpoints}
    backup_adapter = ep_by_id[backup_rid]

    monkeypatch.setattr(
        rw_router,
        "_select_hedge_plan",
        lambda **_kw: HedgePlan(checkpoints_sec=(0.01,), latency_slo_sec=1.0),
    )
    monkeypatch.setattr(
        rw_router,
        "_select_checkpoint_backup",
        lambda **_kw: CheckpointBackupDispatch(
            backup=rw_router._leaf_for_adapter(backup_adapter, MODEL_ID),
            elapsed_sec=0.01,
            release=lambda: None,
        ),
    )

    try:
        async with completions_client(services) as client:
            req_task = asyncio.create_task(
                client.post(CHAT_PATH, json=chat_request(MODEL_ID, stream=True))
            )
            await asyncio.wait_for(primary_started.wait(), 5.0)
            assert bundle_a.active_leases >= 1

            # Publish equivalent bundle B reusing the exact same RouteWiseRouter instance.
            db.bump(MODEL_ID)
            bundle_b = await rec.reconcile_model(MODEL_ID)
            assert bundle_b is not None and bundle_b is not bundle_a
            assert bundle_b.router is rw_router
            assert bundle_b.active_leases == 0

            # Allow backup leg to win and primary to enter detached cleanup.
            backup_allow_win.set()
            await asyncio.wait_for(primary_closing.wait(), 5.0)
            resp = await asyncio.wait_for(req_task, 5.0)
            assert resp.status_code == 200
            assert "backup-ok" in resp.text

            # Detached primary cleanup holds its forked child lease on A, NEVER on B!
            assert bundle_a.active_leases >= 1
            assert bundle_a.drained is False
            assert bundle_b.active_leases == 0

            primary_allow_close.set()
            for _ in range(100):
                if bundle_a.drained:
                    break
                await asyncio.sleep(0.01)
            assert bundle_a.active_leases == 0
            assert bundle_a.drained is True
            assert bundle_b.active_leases == 0
    finally:
        backup_allow_win.set()
        primary_allow_close.set()
        await rw_router.stop()
        await services.live_routing_table.await_drain_tasks()


@pytest.mark.asyncio
async def test_auto_mode_honors_security_gate_and_commits_session_after_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services, table = _make_light_services()
    a1 = _make_adapter("auto-c1", location="1")
    a2 = _make_adapter("auto-c2", location="2")
    b1 = _publish_bundle(table, services, model_id="auto-c1", adapters=[(a1, 1.0)], revision=1)
    b2 = _publish_bundle(table, services, model_id="auto-c2", adapters=[(a2, 1.0)], revision=1)

    cfg = parse_auto_config(
        {
            "default_profile": "balance",
            "profiles": {"balance": {"candidates": [{"model": "auto-c1"}, {"model": "auto-c2"}]}},
        }
    )
    auto = AutoMode(cfg)
    features = RequestFeatures(
        prompt_tokens=20,
        turn=TurnKind.NEW_TURN,
        max_tokens=64,
        input_modalities=frozenset({"text"}),
        uses_tools=False,
    )
    free_user = {"user_id": "u-free", "role": "free", "authenticated": True}

    # 1) Role tightening in RoutingSecurityGate hides auto-c1 from reachable() & select().
    table.security_gate.observe_local_role_tightening("auto-c1", "admin")
    reachable = await auto.reachable(
        "auto-balance",
        services.router,
        free_user,
        None,
        app_services=services,
    )
    assert "auto-c1" not in reachable and "auto-c2" in reachable

    session = (("u-free", None, "sess-1", "fp-1"), "declared")
    selection, execution = await auto.select_with_checkout(
        "auto-balance",
        features,
        router_exec=services.router,
        user_ctx=free_user,
        visibility_resolver=None,
        session=session,
        app_services=services,
    )
    assert selection.model_id == "auto-c2"
    assert execution.bundle is b2
    assert b2.active_leases == 1
    assert b1.active_leases == 0
    saved = auto.sessions.get(session[0])
    assert saved is not None and saved.candidate.model_id == "auto-c2"
    execution.release()
    assert b2.active_leases == 0

    # 2) Concurrent candidate retirement between reachable() and checkout_model()
    # falls through to auto-c2 without polluting session state with auto-c1.
    services2, table2 = _make_light_services()
    c1 = _make_adapter("auto-c1", location="1")
    c2 = _make_adapter("auto-c2", location="2")
    _publish_bundle(table2, services2, model_id="auto-c1", adapters=[(c1, 1.0)], revision=1)
    b2_second = _publish_bundle(
        table2, services2, model_id="auto-c2", adapters=[(c2, 1.0)], revision=1
    )
    auto2 = AutoMode(cfg)
    orig_checkout = runtime_checkout.checkout_model
    retired_once = False

    def _retire_c1_on_first_checkout(model_id: str, **kwargs: Any) -> BoundRequestExecution:
        nonlocal retired_once
        if model_id == "auto-c1" and not retired_once:
            retired_once = True
            table2.retire("auto-c1", services=services2)
        return orig_checkout(model_id, **kwargs)

    monkeypatch.setattr("serving.auto_mode.checkout_model", _retire_c1_on_first_checkout)
    session2 = (("u-free", None, "sess-2", "fp-2"), "declared")
    sel2, exec2 = await auto2.select_with_checkout(
        "auto-balance",
        features,
        router_exec=services2.router,
        user_ctx=free_user,
        visibility_resolver=None,
        session=session2,
        app_services=services2,
    )
    assert retired_once is True
    assert sel2.model_id == "auto-c2"
    assert exec2.bundle is b2_second
    assert b2_second.active_leases == 1
    saved2 = auto2.sessions.get(session2[0])
    assert saved2 is not None and saved2.candidate.model_id == "auto-c2"
    exec2.release()
    assert b2_second.active_leases == 0
    await table2.await_drain_tasks()


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["chat", "messages"])
async def test_shadow_dispatch_holds_target_bundle_lease_across_hot_reload(surface: str) -> None:
    services, table = _make_light_services()
    shadow_entered = asyncio.Event()
    shadow_release = asyncio.Event()

    src_adapter = _make_adapter("src-m", location="prod")
    tgt_v1 = _make_adapter("tgt-m", location="v1")
    tgt_v2 = _make_adapter("tgt-m", location="v2")

    async def _blocking_chat_stream(_adapter: Any, _messages: Any, _params: Any):
        shadow_entered.set()
        await shadow_release.wait()
        yield {
            "id": "s1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "tgt-m",
            "choices": [{"index": 0, "delta": {"content": "shadow-v1"}, "finish_reason": None}],
        }
        yield {
            "id": "s1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "tgt-m",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        }
        yield "data: [DONE]\n\n"

    async def _blocking_msg_stream(_body: dict[str, Any], **_kw: Any):
        shadow_entered.set()
        await shadow_release.wait()
        yield b'event: message_start\ndata: {"type":"message_start","message":{"id":"m1","model":"tgt-m","usage":{"input_tokens":5,"output_tokens":0}}}\n\n'
        yield b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"shadow-v1"}}\n\n'
        yield b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}\n\n'
        yield b'event: message_stop\ndata: {"type":"message_stop"}\n\n'

    tgt_v1._on_stream = _blocking_chat_stream
    tgt_v1.stream_messages = _blocking_msg_stream  # type: ignore[method-assign]

    src_bundle = _publish_bundle(
        table, services, model_id="src-m", adapters=[(src_adapter, 1.0)], revision=1
    )
    tgt_bundle_v1 = _publish_bundle(
        table, services, model_id="tgt-m", adapters=[(tgt_v1, 1.0)], revision=1
    )

    plan = ServingPlan(
        target_model="tgt-m",
        target_key="tgt-m:v1",
        route=Route(
            model_id="tgt-m",
            route_id="tgt-m:v1",
            endpoint_id="tgt-m:v1",
            adapter=tgt_v1,
            weight=1.0,
            exclusion=None,
        ),
    )
    ok, target_lease = acquire_shadow_target_lease(table, target_model="tgt-m", adapter=tgt_v1)
    assert ok is True and target_lease is not None
    dispatch: EngineDispatch | MessagesTarget = (
        MessagesTarget(plan, experiment_id="exp-1", bundle_lease=target_lease)
        if surface == "messages"
        else EngineDispatch(plan, experiment_id="exp-1", bundle_lease=target_lease)
    )
    live = LiveServices(
        router=services.router,
        visibility=None,
        pricing_lookup=services.pricing_lookup,
        runtime_settings=None,
        response_store=None,
        live_routing_table=table,
    )
    shd_services = shadow_services(live, dispatch, batch=False, surface=surface)
    body = (
        b'{"model":"src-m","max_tokens":32,"stream":true,"messages":[{"role":"user","content":"hi"}]}'
        if surface == "messages"
        else b'{"model":"src-m","stream":true,"messages":[{"role":"user","content":"hi"}]}'
    )
    shd_req = ShadowRequest(
        surface=surface,
        body=body,
        origin=_origin("/v1/messages" if surface == "messages" else "/v1/chat/completions"),
        user_ctx={"user_id": "u1", "role": "pro", "authenticated": True},
        shadow=ShadowRun(
            experiment_id="exp-1",
            experiment_version=1,
            variant_kind="engine",
            request_id="shd_1",
        ),
    )

    task = asyncio.create_task(replay(shd_req, shd_services))
    await asyncio.wait_for(shadow_entered.wait(), 5.0)
    assert src_bundle.active_leases >= 1
    assert tgt_bundle_v1.active_leases >= 1

    # Hot-reload target model to v2 while shadow is mid-stream.
    tgt_bundle_v2 = _publish_bundle(
        table, services, model_id="tgt-m", adapters=[(tgt_v2, 1.0)], revision=2
    )
    assert tgt_bundle_v1.retired is True
    assert tgt_bundle_v1.drained is False
    assert tgt_v1.aclose_calls == 0

    shadow_release.set()
    await asyncio.wait_for(task, 5.0)
    dispatch.release()
    await table.await_drain_tasks()

    assert src_bundle.active_leases == 0
    assert tgt_bundle_v1.active_leases == 0
    assert tgt_bundle_v1.drained is True
    assert tgt_v1.aclose_calls == 1
    assert tgt_bundle_v2.active_leases == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["chat_stream", "chat_disconnect", "text_completion", "responses"])
async def test_chat_text_and_responses_teardown_releases_lease_after_log_and_observation(
    mode: str,
) -> None:
    services, table = _make_light_services()
    leases_at_log: list[int] = []
    leases_at_obs: list[int] = []

    class _SpyLogger(CompletionsLogger):
        def schedule_log(self, request_id: str, log_data: dict[str, Any]) -> None:
            leases_at_log.append(bundle.active_leases)

    class _SpyRouteWise(RouteWiseRouter):
        def record_observation(self, obs: Any) -> None:
            leases_at_obs.append(bundle.active_leases)
            super().record_observation(obs)

    async def _stream_ok(_adapter: Any, _messages: Any, _params: Any):
        yield {
            "id": "c1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "rw-chat",
            "choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": None}],
        }
        if mode == "chat_disconnect":
            await asyncio.sleep(60)
        yield {
            "id": "c1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "rw-chat",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        }
        yield "data: [DONE]\n\n"

    adapter = _make_adapter("rw-chat", location="rw1", stream_fn=_stream_ok)
    adapter.registered_kind = "vllm"
    route_table = FixedRouter(
        health_registry=services.router.endpoint_health_registry,
        dispatch_gate=table.security_gate,
    )
    route_table.register_route("rw-chat", [(adapter, 1.0)])
    rw_router = _SpyRouteWise(
        route_table=route_table,
        config=RouteWiseConfig(),
        health_registry=services.router.endpoint_health_registry,
        dispatch_gate=table.security_gate,
    )
    bundle = _publish_bundle(
        table,
        services,
        model_id="rw-chat",
        adapters=[(adapter, 1.0)],
        strategy="routewise",
        router=rw_router,
    )

    spy_logger = _SpyLogger(log_store=SimpleNamespace())
    ctx = ExecutionContext(
        user_ctx={"user_id": "u1", "role": "pro", "authenticated": True},
        origin=_origin(),
        admission=UNTRACKED,
        batch=None,
        timeout_probe=None,
    )
    chat_services = ChatServices(
        router=services.router,
        model_router_registry=None,
        visibility=None,
        log_store=SimpleNamespace(),
        completions_logger=spy_logger,
        pricing_lookup=services.pricing_lookup,
        cost_tracker=services.cost_tracker,
        app_services=services,
    )

    if mode in ("chat_stream", "chat_disconnect"):
        stream = await execute_chat(
            {"model": "rw-chat", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
            ctx,
            chat_services,
            ChatOptions.online(None),
        )
        assert isinstance(stream, ChatStream)
        assert bundle.active_leases == 1
        await stream.prime()
        frames = stream.frames()
        if mode == "chat_disconnect":
            await frames.__anext__()
            await frames.aclose()
            await stream.aclose()
        else:
            async for _ in frames:
                pass
            await stream.aclose()
    elif mode == "text_completion":
        chat_body, text = text_chat_request({"model": "rw-chat", "prompt": "hi", "stream": False})
        outcome = await execute_chat(chat_body, ctx, chat_services, ChatOptions.text(None, text))
        assert isinstance(outcome, completions.ChatResponse)
    else:
        resp_stream = await execute_responses(
            {"model": "rw-chat", "stream": True, "input": "hi"},
            ctx,
            ResponsesServices(chat=chat_services, response_store=None),
        )
        assert isinstance(resp_stream, ResponsesStream)
        assert resp_stream.chat_stream is not None
        assert bundle.active_leases == 1
        await resp_stream.chat_stream.prime()
        async for _ in resp_stream.events:
            pass
        await resp_stream.chat_stream.aclose()

    assert bundle.active_leases == 0
    assert len(leases_at_log) == 1 and leases_at_log[0] >= 1
    if mode != "chat_disconnect":
        assert len(leases_at_obs) == 1 and leases_at_obs[0] >= 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_shadow_fixed_router_mode_binds_leased_version_across_hot_reload(
    stream: bool,
) -> None:
    services, table = _make_light_services()
    registry = ModelRouterRegistry(
        {"tgt-m": {"router": "fixed"}},
        shared_fixed_router=services.router,
    )
    services.model_router_registry = registry

    src_adapter = _make_adapter("src-m", location="prod")
    tgt_v1_entered = asyncio.Event()
    tgt_v1_release = asyncio.Event()
    v1_calls = 0
    v2_calls = 0

    async def _v1_chat(_adapter: Any, _messages: Any, _params: Any) -> dict[str, Any]:
        nonlocal v1_calls
        v1_calls += 1
        tgt_v1_entered.set()
        await tgt_v1_release.wait()
        return {
            "id": "v1-chat",
            "object": "chat.completion",
            "created": 1,
            "model": "tgt-m",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "from-v1"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        }

    async def _v1_stream(_adapter: Any, _messages: Any, _params: Any):
        nonlocal v1_calls
        v1_calls += 1
        tgt_v1_entered.set()
        await tgt_v1_release.wait()
        yield {
            "id": "v1-stream",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "tgt-m",
            "choices": [{"index": 0, "delta": {"content": "from-v1"}, "finish_reason": None}],
        }
        yield {
            "id": "v1-stream",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "tgt-m",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        }
        yield "data: [DONE]\n\n"

    async def _v2_chat(_adapter: Any, _messages: Any, _params: Any) -> dict[str, Any]:
        nonlocal v2_calls
        v2_calls += 1
        return {
            "id": "v2-chat",
            "object": "chat.completion",
            "created": 1,
            "model": "tgt-m",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "from-v2"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        }

    async def _v2_stream(_adapter: Any, _messages: Any, _params: Any):
        nonlocal v2_calls
        v2_calls += 1
        yield {
            "id": "v2-stream",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "tgt-m",
            "choices": [{"index": 0, "delta": {"content": "from-v2"}, "finish_reason": None}],
        }
        yield {
            "id": "v2-stream",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "tgt-m",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        }
        yield "data: [DONE]\n\n"

    tgt_v1 = _make_adapter("tgt-m", location="v1", chat_fn=_v1_chat, stream_fn=_v1_stream)
    tgt_v2 = _make_adapter("tgt-m", location="v2", chat_fn=_v2_chat, stream_fn=_v2_stream)

    src_bundle = _publish_bundle(
        table, services, model_id="src-m", adapters=[(src_adapter, 1.0)], revision=1
    )
    # Target model is admin-only so #2476's model_role_exempt=True is exercised too.
    tgt_bundle_v1 = _publish_bundle(
        table,
        services,
        model_id="tgt-m",
        adapters=[(tgt_v1, 1.0)],
        revision=1,
        required_role="admin",
    )
    table.security_gate.observe_local_role_tightening("tgt-m", "admin")

    # Live table resolves plain Fixed targets to the published bundle's own route_table/router.
    found_v1 = live_router(services.router, registry, "tgt-m", live_table=table)
    assert found_v1 is tgt_bundle_v1.router
    plan_v1 = ServingPlan("tgt-m", "router:tgt-m", router=found_v1)
    ok_v1, lease_v1 = acquire_shadow_target_lease(table, target_model="tgt-m", router=found_v1)
    assert ok_v1 is True and lease_v1 is not None
    assert tgt_bundle_v1.active_leases == 1

    dispatch_v1 = EngineDispatch(
        plan_v1,
        experiment_id="exp-fixed-router",
        registry=registry,
        bundle_lease=lease_v1,
    )

    # Hot-reload target model to V2 BEFORE the async shadow replay task starts.
    tgt_bundle_v2 = _publish_bundle(
        table,
        services,
        model_id="tgt-m",
        adapters=[(tgt_v2, 1.0)],
        revision=2,
        required_role="admin",
    )
    assert tgt_bundle_v1.retired is True
    assert tgt_bundle_v1.drained is False
    assert tgt_v1.aclose_calls == 0
    # Stale V1 router plan must not bind a lease against V2 after hot-reload.
    assert acquire_shadow_target_lease(table, target_model="tgt-m", router=found_v1) == (
        False,
        None,
    )

    live = LiveServices(
        router=services.router,
        visibility=None,
        pricing_lookup=services.pricing_lookup,
        runtime_settings=None,
        response_store=None,
        live_routing_table=table,
    )
    shd_services_v1 = shadow_services(live, dispatch_v1, batch=False, surface="chat")
    stream_flag = "true" if stream else "false"
    shd_req_v1 = ShadowRequest(
        surface="chat",
        body=(
            f'{{"model":"src-m","stream":{stream_flag},'
            f'"messages":[{{"role":"user","content":"hi"}}]}}'
        ).encode(),
        origin=_origin("/v1/chat/completions"),
        # Free caller against admin-only target verifies #2476 model_role_exempt=True.
        user_ctx={"user_id": "u-free", "role": "free", "authenticated": True},
        shadow=ShadowRun(
            experiment_id="exp-fixed-router",
            experiment_version=1,
            variant_kind="engine",
            request_id="shd_v1",
        ),
    )

    task_v1 = asyncio.create_task(replay(shd_req_v1, shd_services_v1))
    entered_waiter = asyncio.create_task(tgt_v1_entered.wait())
    _done, pending = await asyncio.wait(
        {task_v1, entered_waiter},
        return_when=asyncio.FIRST_COMPLETED,
        timeout=5.0,
    )
    for waiter in pending:
        if waiter is entered_waiter:
            waiter.cancel()
    assert tgt_v1_entered.is_set(), (
        f"expected V1 shadow to execute V1, got v1_calls={v1_calls}, v2_calls={v2_calls}, "
        f"row={shd_services_v1.logger.row}"
    )
    assert v1_calls == 1
    assert v2_calls == 0
    assert tgt_bundle_v1.active_leases == 1
    assert tgt_bundle_v1.drained is False
    assert tgt_v1.aclose_calls == 0

    tgt_v1_release.set()
    await asyncio.wait_for(task_v1, 5.0)
    assert shd_services_v1.logger.row is not None
    assert shd_services_v1.logger.row["status_code"] == 200
    assert shd_services_v1.logger.row["metadata"]["endpoint_id"] == "tgt-m:v1"
    assert v1_calls == 1 and v2_calls == 0

    dispatch_v1.release()
    await table.await_drain_tasks()
    assert src_bundle.active_leases == 0
    assert tgt_bundle_v1.active_leases == 0
    assert tgt_bundle_v1.drained is True
    assert tgt_v1.aclose_calls == 1

    # Subsequent shadow request after V2 publication executes on V2 and releases cleanly.
    found_v2 = live_router(services.router, registry, "tgt-m")
    assert found_v2 is services.router
    plan_v2 = ServingPlan("tgt-m", "router:tgt-m", router=found_v2)
    ok_v2, lease_v2 = acquire_shadow_target_lease(table, target_model="tgt-m", router=found_v2)
    assert ok_v2 is True and lease_v2 is not None
    assert tgt_bundle_v2.active_leases == 1

    dispatch_v2 = EngineDispatch(
        plan_v2,
        experiment_id="exp-fixed-router",
        registry=registry,
        bundle_lease=lease_v2,
    )
    shd_services_v2 = shadow_services(live, dispatch_v2, batch=False, surface="chat")
    shd_req_v2 = ShadowRequest(
        surface="chat",
        body=(
            f'{{"model":"src-m","stream":{stream_flag},'
            f'"messages":[{{"role":"user","content":"hi-v2"}}]}}'
        ).encode(),
        origin=_origin("/v1/chat/completions"),
        user_ctx={"user_id": "u-free", "role": "free", "authenticated": True},
        shadow=ShadowRun(
            experiment_id="exp-fixed-router",
            experiment_version=1,
            variant_kind="engine",
            request_id="shd_v2",
        ),
    )
    await asyncio.wait_for(replay(shd_req_v2, shd_services_v2), 5.0)
    assert shd_services_v2.logger.row is not None
    assert shd_services_v2.logger.row["status_code"] == 200
    assert shd_services_v2.logger.row["metadata"]["endpoint_id"] == "tgt-m:v2"
    assert v2_calls == 1

    dispatch_v2.release()
    await table.await_drain_tasks()
    assert tgt_bundle_v2.active_leases == 0


@pytest.mark.asyncio
async def test_auto_mode_select_with_checkout_releases_lease_and_preserves_session_on_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services, table = _make_light_services()
    a1 = _make_adapter("auto-c1", location="1")
    b1 = _publish_bundle(table, services, model_id="auto-c1", adapters=[(a1, 1.0)], revision=1)

    cfg = parse_auto_config(
        {
            "default_profile": "balance",
            "profiles": {"balance": {"candidates": [{"model": "auto-c1"}]}},
        }
    )
    features = RequestFeatures(
        prompt_tokens=20,
        turn=TurnKind.NEW_TURN,
        max_tokens=64,
        input_modalities=frozenset({"text"}),
        uses_tools=False,
    )
    user = {"user_id": "u1", "role": "free", "authenticated": True}

    # Subcase A: served_model_names fails -> lease released AND session NOT advanced.
    auto_a = AutoMode(cfg)
    sess_a = (("u1", None, "sess-err-a", "fp-a"), "declared")

    def _boom_served_names(*_args: Any, **_kwargs: Any) -> frozenset[str]:
        raise RuntimeError("boom-served-names")

    monkeypatch.setattr("serving.auto_mode.served_model_names", _boom_served_names)
    with pytest.raises(RuntimeError, match="boom-served-names"):
        await auto_a.select_with_checkout(
            "auto-balance",
            features,
            router_exec=services.router,
            user_ctx=user,
            visibility_resolver=None,
            session=sess_a,
            app_services=services,
        )
    assert b1.active_leases == 0
    assert auto_a.sessions.get(sess_a[0]) is None

    # Subcase B: sessions.put fails -> lease released cleanly.
    monkeypatch.undo()
    auto_b = AutoMode(cfg)
    sess_b = (("u1", None, "sess-err-b", "fp-b"), "declared")

    def _boom_session_put(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("boom-session-put")

    monkeypatch.setattr(auto_b.sessions, "put", _boom_session_put)
    with pytest.raises(RuntimeError, match="boom-session-put"):
        await auto_b.select_with_checkout(
            "auto-balance",
            features,
            router_exec=services.router,
            user_ctx=user,
            visibility_resolver=None,
            session=sess_b,
            app_services=services,
        )
    assert b1.active_leases == 0
    assert auto_b.sessions.get(sess_b[0]) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["chat", "messages"])
async def test_shadow_route_mode_leased_fixed_without_planner_ignores_v2_nimbus_terms(
    surface: str,
) -> None:
    services, table = _make_light_services()
    registry = ModelRouterRegistry(
        {"tgt-m": {"router": "fixed"}},
        shared_fixed_router=services.router,
    )
    services.model_router_registry = registry

    src_adapter = _make_adapter("src-m", location="prod")
    captured_contexts: list[dict[str, Any]] = []

    async def _stream_chat(_adapter: Any, _messages: Any, _params: Any):
        captured_contexts.append(dict(req_ctx.get() or {}))
        yield {
            "id": "s1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "tgt-m",
            "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": None}],
        }
        yield {
            "id": "s1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "tgt-m",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        }
        yield "data: [DONE]\n\n"

    async def _stream_messages(_body: dict[str, Any], **_kw: Any):
        captured_contexts.append(dict(req_ctx.get() or {}))
        yield b'event: message_start\ndata: {"type":"message_start","message":{"id":"m1","model":"tgt-m","usage":{"input_tokens":5,"output_tokens":0}}}\n\n'
        yield b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"ok"}}\n\n'
        yield b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}\n\n'
        yield b'event: message_stop\ndata: {"type":"message_stop"}\n\n'

    tgt_adapter = _make_adapter("tgt-m", location="local", stream_fn=_stream_chat)
    tgt_adapter.config.admission = object()  # type: ignore[assignment]
    tgt_adapter.stream_messages = _stream_messages  # type: ignore[method-assign]

    _publish_bundle(table, services, model_id="src-m", adapters=[(src_adapter, 1.0)], revision=1)
    # V1: Fixed router (no surface_plan) on an adapter carrying admission config.
    v1_bundle = _publish_bundle(
        table,
        services,
        model_id="tgt-m",
        adapters=[(tgt_adapter, 1.0)],
        revision=1,
        strategy="fixed",
    )

    plan = ServingPlan(
        target_model="tgt-m",
        target_key="tgt-m:local",
        route=Route(
            model_id="tgt-m",
            route_id="tgt-m:local",
            endpoint_id="tgt-m:local",
            adapter=tgt_adapter,
            weight=1.0,
            exclusion=None,
        ),
    )
    ok_v1, lease_v1 = acquire_shadow_target_lease(table, target_model="tgt-m", adapter=tgt_adapter)
    assert ok_v1 is True and lease_v1 is not None and lease_v1.bundle is v1_bundle

    dispatch_v1: EngineDispatch | MessagesTarget = (
        MessagesTarget(
            plan,
            experiment_id="exp-adm",
            registry=registry,
            bundle_lease=lease_v1,
        )
        if surface == "messages"
        else EngineDispatch(
            plan,
            experiment_id="exp-adm",
            registry=registry,
            bundle_lease=lease_v1,
        )
    )

    # Hot-switch target model from Fixed (V1) to Nimbus (V2) BEFORE V1 replay executes.
    v2_terms = AdmissionTerms(remote_ttft_ms=123.0, session_id="s-v2", request_id="r-v2")
    v2_plan_calls = 0

    class _FakeNimbusPlanner:
        def surface_plan(self, *_args: Any, **_kwargs: Any) -> Any:
            nonlocal v2_plan_calls
            v2_plan_calls += 1
            return SimpleNamespace(terms=v2_terms)

    v2_nimbus = _FakeNimbusPlanner()
    v2_bundle = _publish_bundle(
        table,
        services,
        model_id="tgt-m",
        adapters=[(tgt_adapter, 1.0)],
        revision=2,
        strategy="nimbus",
        router=v2_nimbus,
    )
    assert table.resolve("tgt-m").router is v2_nimbus

    live = LiveServices(
        router=services.router,
        visibility=None,
        pricing_lookup=services.pricing_lookup,
        runtime_settings=None,
        response_store=None,
        live_routing_table=table,
    )
    body = (
        b'{"model":"src-m","max_tokens":32,"stream":true,"messages":[{"role":"user","content":"hi"}]}'
        if surface == "messages"
        else b'{"model":"src-m","stream":true,"messages":[{"role":"user","content":"hi"}]}'
    )
    shd_req_v1 = ShadowRequest(
        surface=surface,
        body=body,
        origin=_origin("/v1/messages" if surface == "messages" else "/v1/chat/completions"),
        user_ctx={"user_id": "u1", "role": "pro", "authenticated": True},
        shadow=ShadowRun(
            experiment_id="exp-adm",
            experiment_version=1,
            variant_kind="engine",
            request_id="shd_v1_fixed",
        ),
    )

    shd_services_v1 = shadow_services(live, dispatch_v1, batch=False, surface=surface)
    await asyncio.wait_for(replay(shd_req_v1, shd_services_v1), 5.0)
    dispatch_v1.release()

    assert v2_plan_calls == 0
    assert len(captured_contexts) == 1
    assert req_ctx.UPSTREAM_ADMISSION not in captured_contexts[0]

    # Converse: a shadow leased on V2 Nimbus still receives V2's terms even after
    # V3 switches back to Fixed before V2's replay runs.
    ok_v2, lease_v2 = acquire_shadow_target_lease(table, target_model="tgt-m", adapter=tgt_adapter)
    assert ok_v2 is True and lease_v2 is not None and lease_v2.bundle is v2_bundle
    dispatch_v2: EngineDispatch | MessagesTarget = (
        MessagesTarget(
            plan,
            experiment_id="exp-adm",
            registry=registry,
            bundle_lease=lease_v2,
        )
        if surface == "messages"
        else EngineDispatch(
            plan,
            experiment_id="exp-adm",
            registry=registry,
            bundle_lease=lease_v2,
        )
    )
    _publish_bundle(
        table,
        services,
        model_id="tgt-m",
        adapters=[(tgt_adapter, 1.0)],
        revision=3,
        strategy="fixed",
    )
    shd_req_v2 = ShadowRequest(
        surface=surface,
        body=body,
        origin=_origin("/v1/messages" if surface == "messages" else "/v1/chat/completions"),
        user_ctx={"user_id": "u1", "role": "pro", "authenticated": True},
        shadow=ShadowRun(
            experiment_id="exp-adm",
            experiment_version=1,
            variant_kind="engine",
            request_id="shd_v2_nimbus",
        ),
    )
    shd_services_v2 = shadow_services(live, dispatch_v2, batch=False, surface=surface)
    await asyncio.wait_for(replay(shd_req_v2, shd_services_v2), 5.0)
    dispatch_v2.release()

    assert v2_plan_calls == 1
    assert len(captured_contexts) == 2
    assert captured_contexts[1].get(req_ctx.UPSTREAM_ADMISSION) is v2_terms
    await table.await_drain_tasks()


@pytest.mark.asyncio
async def test_strict_fallback_disconnect_closes_upstream_before_returning_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disconnect while the reader is blocked putting fallback chunks into a full queue."""
    services, table = _make_light_services()
    first = _make_adapter("m", location="first")
    second = _make_adapter("m", location="second")
    calls = []
    closed = []

    class Refused(Exception):
        status = 400

    async def upstream(adapter, messages, **params):
        calls.append((adapter.config.endpoint_id, params.get("reasoning_effort")))
        if adapter is first:
            raise Refused("refused")
        try:
            while True:
                yield {"choices": [{"index": 0, "delta": {"content": "ok"}}]}
        finally:
            closed.append(bundle.active_leases)

    for adapter in (first, second):
        adapter.config.strict_reasoning = True
        adapter.config.reasoning_effort_map = {"max": "high"}
    monkeypatch.setattr(ControlledAdapter, "stream_chat_completion", upstream)
    monkeypatch.setattr("routing.routers.random.random", lambda: 0.0)
    bundle = _publish_bundle(
        table, services, model_id="m", adapters=[(first, 0.5), (second, 0.5)], aliases=("alias",)
    )
    ctx = ExecutionContext(
        user_ctx={"user_id": "u1", "role": "pro", "authenticated": True},
        origin=_origin(),
        admission=UNTRACKED,
        batch=None,
        timeout_probe=None,
    )
    chat = ChatServices(
        router=services.router,
        model_router_registry=None,
        visibility=None,
        log_store=None,
        completions_logger=services.completions_logger,
        pricing_lookup=services.pricing_lookup,
        cost_tracker=services.cost_tracker,
        app_services=services,
    )
    body = {**chat_request("alias", stream=True), "reasoning_effort": "max"}
    stream = await execute_chat(body, ctx, chat, ChatOptions.online(None))
    assert isinstance(stream, ChatStream)
    try:
        await stream.prime()
        frames = stream.frames()
        try:
            await anext(frames)
            assert bundle.active_leases == 1
            assert not closed
        finally:
            await frames.aclose()
    finally:
        await stream.aclose()
    assert calls == [("m:first", "max"), ("m:second", "max")]
    assert closed == [1]
    assert bundle.active_leases == 0


@pytest.mark.asyncio
async def test_auto_mode_reachable_filters_retired_model_referenced_by_alias() -> None:
    services, table = _make_light_services()
    retired_adapter = _make_adapter("canon-retired", location="1")
    live_adapter = _make_adapter("canon-live", location="2")
    retired_bundle = _publish_bundle(
        table,
        services,
        model_id="canon-retired",
        aliases=("alias-retired",),
        adapters=[(retired_adapter, 1.0)],
        revision=1,
    )
    _publish_bundle(
        table,
        services,
        model_id="canon-live",
        adapters=[(live_adapter, 1.0)],
        revision=1,
    )

    # Retire the canonical model while a stale legacy mirror still holds the alias route.
    stale_alias_route = retired_bundle.route
    table.retire("canon-retired", services=services)
    services.router.routes["alias-retired"] = stale_alias_route

    cfg = parse_auto_config(
        {
            "default_profile": "balance",
            "profiles": {
                "balance": {
                    "candidates": [{"model": "alias-retired"}, {"model": "canon-live"}],
                }
            },
        }
    )
    auto = AutoMode(cfg)
    user = {"user_id": "u-free", "role": "free", "authenticated": True}
    reachable = await auto.reachable(
        "auto-balance",
        services.router,
        user,
        None,
        app_services=services,
    )
    assert "alias-retired" not in reachable
    assert "canon-live" in reachable
    await table.await_drain_tasks()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_kind", ["retired", "access_denied", "transition_blocked"])
async def test_auto_mode_post_checkout_refusal_returns_404_for_inaccessible_and_503_for_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    failure_kind: str,
) -> None:
    services, table = _make_light_services()
    adapter = _make_adapter("auto-only", location="1")
    _publish_bundle(table, services, model_id="auto-only", adapters=[(adapter, 1.0)], revision=1)

    cfg = parse_auto_config(
        {
            "default_profile": "balance",
            "profiles": {"balance": {"candidates": [{"model": "auto-only"}]}},
        }
    )
    auto = AutoMode(cfg)
    features = RequestFeatures(
        prompt_tokens=20,
        turn=TurnKind.NEW_TURN,
        max_tokens=64,
        input_modalities=frozenset({"text"}),
        uses_tools=False,
    )
    user = {"user_id": "u-free", "role": "free", "authenticated": True}

    # Keep reachable() returning the candidate (simulating a stale snapshot/race)
    # while post-checkout validation rejects it for the specific failure kind.
    initial_reachable = await auto.reachable(
        "auto-balance", services.router, user, None, app_services=services
    )
    assert "auto-only" in initial_reachable

    async def _stale_reachable(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return dict(initial_reachable)

    monkeypatch.setattr(auto, "reachable", _stale_reachable)
    orig_checkout = runtime_checkout.checkout_model

    def _mutate_on_checkout(model_id: str, **kwargs: Any) -> BoundRequestExecution:
        if failure_kind == "retired":
            table.retire("auto-only", services=services)
        elif failure_kind == "access_denied":
            table.security_gate.observe_local_role_tightening("auto-only", "admin")
        elif failure_kind == "transition_blocked":
            monkeypatch.setattr(
                table.security_gate,
                "transition_block_for",
                lambda mid: SimpleNamespace(reason="draining") if mid == "auto-only" else None,
            )
        return orig_checkout(model_id, **kwargs)

    monkeypatch.setattr("serving.auto_mode.checkout_model", _mutate_on_checkout)

    with pytest.raises(AutoModelUnavailable) as exc_info:
        await auto.select_with_checkout(
            "auto-balance",
            features,
            router_exec=services.router,
            user_ctx=user,
            visibility_resolver=None,
            session=None,
            app_services=services,
        )

    expected_status = 503 if failure_kind == "transition_blocked" else 404
    assert exc_info.value.status_code == expected_status
    await table.await_drain_tasks()


@pytest.mark.asyncio
async def test_acquire_shadow_target_lease_rejects_alias_of_retired_model() -> None:
    services, table = _make_light_services()
    adapter = _make_adapter("shadow-canon", location="1")
    _publish_bundle(
        table,
        services,
        model_id="shadow-canon",
        aliases=("shadow-alias",),
        adapters=[(adapter, 1.0)],
        revision=1,
    )
    legacy_router = FixedRouter(
        health_registry=services.router.endpoint_health_registry,
        dispatch_gate=table.security_gate,
    )
    legacy_router.register_route("shadow-canon", [(adapter, 1.0)], aliases=["shadow-alias"])

    table.retire("shadow-canon", services=services)

    ok_adapter, lease_adapter = acquire_shadow_target_lease(
        table, target_model="shadow-alias", adapter=adapter
    )
    assert ok_adapter is False and lease_adapter is None

    ok_router, lease_router = acquire_shadow_target_lease(
        table, target_model="shadow-alias", router=legacy_router
    )
    assert ok_router is False and lease_router is None
    await table.await_drain_tasks()


@pytest.mark.asyncio
async def test_boot_epoch_role_denied_shared_across_checkout_and_auto_mode() -> None:
    services, table = _make_light_services()
    adapter = _make_adapter("boot-gated", location="1")
    _publish_bundle(
        table,
        services,
        model_id="boot-gated",
        adapters=[(adapter, 1.0)],
        revision=0,
        required_role="free",
        epoch="boot",
    )
    table.security_gate.observe_local_role_tightening("boot-gated", "admin")

    free_user = {"user_id": "u-free", "role": "free", "authenticated": True}
    admin_user = {"user_id": "u-admin", "role": "admin", "authenticated": True}

    with checkout_model("boot-gated", router_exec=services.router, app_services=services) as ex:
        assert await ex.check_access(free_user) is not None
        assert await ex.check_access(admin_user) is None

    cfg = parse_auto_config(
        {
            "default_profile": "balance",
            "profiles": {"balance": {"candidates": [{"model": "boot-gated"}]}},
        }
    )
    auto = AutoMode(cfg)
    assert "boot-gated" not in await auto.reachable(
        "auto-balance", services.router, free_user, None, app_services=services
    )
    assert "boot-gated" in await auto.reachable(
        "auto-balance", services.router, admin_user, None, app_services=services
    )
