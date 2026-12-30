"""Unit tests for closure-free Messages streaming state machine, handle lease ownership, and live timeouts."""

from __future__ import annotations

import asyncio
import gc
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from routing.nimbus import NimbusRouter
from routing.routers import FixedRouter
from routing.strategies.nimbus import CloudTtft, NimbusParams
from serving.adapters.base import ModelConfig
from serving.adapters.upstream_limiter import EngineDeclined
from serving.config import app_config
from serving.protocols.reasoning import ReasoningIntent
from serving.routing_runtime.bundle import LiveRoutingTable, PublishedModelBundle
from serving.routing_runtime.snapshot import SnapshotStamp
from serving.routing_runtime.specs import CompiledEndpoint, EndpointSpec
from serving.servers.routers.anthropic_messages import (
    MessagesConstraints,
    MessagesError,
    MessagesServices,
    MessagesStream,
    execute_messages,
)
from serving.servers.routers.completions_cost import CostTracker, PricingLookup
from serving.servers.routers.completions_logging import CompletionsLogger
from serving.surfaces.context import UNTRACKED, ClientOrigin, ExecutionContext
from serving.surfaces.messages import settlement, streaming
from serving.surfaces.messages.dispatch import MessagesDispatchBinding
from serving.surfaces.messages.models import PreparedMessagesRequest
from serving.surfaces.messages.settlement import MessagesSettlementContext
from serving.surfaces.messages.streaming import (
    MessagesStreamHandle,
    MessagesStreamLedger,
    MessagesStreamRequest,
    account_messages_sse_events,
    build_messages_stream,
)
from serving.utils.request_ip import ClientIpInfo
from tests.fixtures.app_config_store import row
from tests.fixtures.routing_runtime import ControlledAdapter


def _collect_max_freevars(source_path: Path) -> dict[str, tuple[str, ...]]:
    code = compile(source_path.read_text(encoding="utf-8"), str(source_path), "exec")
    found: dict[str, tuple[str, ...]] = {}

    def walk(c: Any, prefix: str = "") -> None:
        name = f"{prefix}.{c.co_name}" if prefix else c.co_name
        if c.co_freevars:
            found[name] = c.co_freevars
        for const in c.co_consts:
            if hasattr(const, "co_code"):
                walk(const, name)

    walk(code)
    return found


def test_streaming_module_has_zero_closures_no_weakref_and_slotted_ledger() -> None:
    source_path = Path(streaming.__file__)
    text = source_path.read_text(encoding="utf-8")
    assert "weakref" not in text
    assert "host_module" not in text
    assert "sys.modules" not in text
    assert "MessagesStreamRuntimeHooks" not in text

    freevars = _collect_max_freevars(source_path)
    assert freevars == {}

    ledger = MessagesStreamLedger()
    assert not hasattr(ledger, "__dict__")
    assert ledger.stream_status_code == 200
    assert ledger.sent_frames is False

    handle = MessagesStreamHandle()
    assert not hasattr(handle, "__dict__")


def _sse_event(event_type: str, data: dict[str, Any]) -> bytes:
    return f"event: {event_type}\ndata: {json.dumps(data)}\n\n".encode()


def _make_stream_request(
    *,
    stream_fn: Any,
    admission_spill: Any = None,
    serve_on_cloud_fn: Any = None,
    timeout_probe: Any = None,
) -> tuple[MessagesStreamRequest, MagicMock, MagicMock]:
    health_registry = MagicMock()
    prefill_load = MagicMock()
    prefill_load.acquire.return_value = "lease-1"
    adapter = SimpleNamespace(
        native_format="anthropic",
        config=SimpleNamespace(
            id="claude-sonnet-4-6",
            provider="anthropic",
            pricing={"prompt": "3", "completion": "15"},
            priority_scheduling=False,
        ),
        stream_messages=stream_fn,
    )
    prepared = PreparedMessagesRequest(
        request_id="req-stream-1",
        start=time.time() - 0.02,
        asked_model="claude-sonnet-4-6",
        asked_model_for_gate="claude-sonnet-4-6",
        canonical="claude-sonnet-4-6",
        route_model="claude-sonnet-4-6",
        served_model_id="claude-sonnet-4-6",
        intent=ReasoningIntent(),
        resolved_reasoning=None,
        reasoning_scope=None,
        declared_session=None,
        forwarded_headers={},
        request_payload_for_log={
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": "hi"}],
        },
        messages_for_log=[{"role": "user", "content": "hi"}],
        params_for_log={"stream": True},
        foreign_thinking_stripped=False,
        is_synthetic_probe=False,
        caller_role_for_gate="free",
        model_role_exempt=False,
        reroute_info=None,
        all_served_names=frozenset(),
        orig_reasoning_effort=None,
        had_reasoning_effort=False,
    )
    binding = MessagesDispatchBinding(
        execution=SimpleNamespace(effective_router_exec=SimpleNamespace(routes={})),  # type: ignore[arg-type]
        adapter=adapter,
        dispatcher=None,
        dispatch_body={"model": "claude-sonnet-4-6", "stream": True},
        dispatch_endpoint_id="claude:ant",
        dispatch_target=adapter,
        dispatch_claim="claim-1",
        owns_endpoint_lifecycle=True,
        observation_router=None,
        health_registry=health_registry,
        prefill_load=prefill_load,
        prefill_tokens=12,
        prefill_messages=[{"role": "user", "content": "hi"}],
        prefill_tools=None,
        prefill_affinity="_anon",
        prefill_fingerprint="fp-stream-1",
        prefill_anchor=None,
        schedules_by_priority=False,
        admission_spill=admission_spill,
        admission_terms={},
        security_gate=None,
        caller_role_for_gate="free",
        model_role_exempt=False,
        gate_model_id="claude-sonnet-4-6",
        is_shadow_dispatch=False,
        nimbus=None,
        offload_reason=None,
        locked_body=None,
        lowered_effort=None,
    )
    settlement_ctx = MessagesSettlementContext(
        prepared=prepared,
        binding=binding,
        metadata={"surface": "anthropic_messages", "endpoint_id": "claude:ant"},
        is_shadow=False,
        log_store=object(),
        op_store=None,
        user_id="u-1",
        completions_logger=SimpleNamespace(schedule_log=lambda *_: None),
    )
    req = MessagesStreamRequest(
        prepared=prepared,
        binding=binding,
        auto_selection=None,
        carry=None,
        timeout_probe=timeout_probe,
        settlement=settlement_ctx,
        error_factory=lambda status, message, **kw: MessagesError(
            status=status,
            message=message,
            error_type=kw.get("error_type", "api_error"),
            headers=kw.get("headers"),
        ),
        serve_on_cloud_fn=serve_on_cloud_fn,
    )
    return req, health_registry, prefill_load


def test_account_messages_sse_events_records_first_content_and_midstream_error() -> None:
    req, health, prefill = _make_stream_request(stream_fn=lambda *a, **k: None)
    ledger = MessagesStreamLedger(prefill_lease="lease-1")

    ok = account_messages_sse_events(
        [
            (
                "message_start",
                json.dumps(
                    {
                        "type": "message_start",
                        "message": {"id": "m1", "usage": {"input_tokens": 9, "output_tokens": 1}},
                    }
                ),
            ),
            (
                "content_block_start",
                json.dumps({"index": 0, "content_block": {"type": "text", "text": ""}}),
            ),
            (
                "content_block_delta",
                json.dumps({"index": 0, "delta": {"type": "text_delta", "text": "Hello"}}),
            ),
            (
                "content_block_delta",
                json.dumps({"index": 0, "delta": {"type": "text_delta", "text": " world"}}),
            ),
        ],
        ledger,
        req,
    )
    assert ok is True
    assert ledger.health_success_recorded is True
    health.record_success.assert_called_once()
    prefill.release.assert_called_once_with("lease-1", prefill_confirmed=True)

    account_messages_sse_events(
        [
            (
                "error",
                json.dumps(
                    {
                        "type": "error",
                        "error": {"type": "overloaded_error", "message": "upstream overloaded"},
                    }
                ),
            )
        ],
        ledger,
        req,
    )
    assert ledger.stream_failed is True
    assert ledger.stream_status_code == 529
    health.record_failure.assert_called_once()
    assert health.record_failure.call_args.kwargs["reason"] == "messages_stream_error_event"


@pytest.mark.asyncio
async def test_streaming_happy_path_settles_log_and_health(monkeypatch) -> None:
    logged_rows: list[dict[str, Any]] = []
    monkeypatch.setattr(settlement, "_schedule_log_store_task", lambda **kw: logged_rows.append(kw))

    async def _fake_upstream(body: dict[str, Any], *, request_id: str, usage_sink: dict, **kw):
        usage_sink.update({"input_tokens": 14, "output_tokens": 6})
        yield _sse_event(
            "message_start",
            {
                "type": "message_start",
                "message": {"id": "m_ok", "usage": {"input_tokens": 14, "output_tokens": 1}},
            },
        )
        yield _sse_event(
            "content_block_start",
            {"index": 0, "content_block": {"type": "text", "text": ""}},
        )
        yield _sse_event(
            "content_block_delta",
            {"index": 0, "delta": {"type": "text_delta", "text": "Hello stream!"}},
        )
        yield _sse_event(
            "message_delta",
            {"delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 6}},
        )
        yield _sse_event("message_stop", {"type": "message_stop"})

    req, health, prefill = _make_stream_request(stream_fn=_fake_upstream)
    execution = SimpleNamespace(handoff=lambda s: s)
    ms = build_messages_stream(req, execution=execution, stream_cls=MessagesStream)

    received = b"".join([frame async for frame in ms.frames])
    assert b"Hello stream!" in received
    health.record_failure.assert_not_called()
    health.record_success.assert_called_once()
    health.end_dispatch.assert_called_once_with("claim-1")
    prefill.release.assert_any_call("lease-1")
    assert len(logged_rows) == 1
    assert logged_rows[0]["status_code"] == 200
    assert logged_rows[0]["usage"] == {"input_tokens": 14, "output_tokens": 6}
    assert logged_rows[0]["ttft_ms"] is not None


@pytest.mark.asyncio
async def test_streaming_keepalive_idle_timeout_and_nimbus_spillover(monkeypatch) -> None:
    logged_rows: list[dict[str, Any]] = []
    monkeypatch.setattr(settlement, "_schedule_log_store_task", lambda **kw: logged_rows.append(kw))
    monkeypatch.setattr(streaming, "_KEEPALIVE_INTERVAL", 0.01)
    monkeypatch.setattr(streaming, "_MAX_STREAM_IDLE", 0.025)
    monkeypatch.setattr(streaming, "_MAX_FIRST_FRAME_IDLE", 0.025)

    async def _stalled_upstream(body: dict[str, Any], **kw):
        await asyncio.sleep(10)
        yield b""  # pragma: no cover

    req, health, _prefill = _make_stream_request(stream_fn=_stalled_upstream)
    execution = SimpleNamespace(handoff=lambda s: s)
    ms = build_messages_stream(req, execution=execution, stream_cls=MessagesStream)

    frames = [frame async for frame in ms.frames]
    joined = b"".join(frames)
    assert b": keepalive\n\n" in joined
    assert b"event: error\n" in joined
    health.record_failure.assert_called_once()
    assert health.record_failure.call_args.kwargs["reason"] == "messages_stream_idle"
    assert logged_rows[-1]["status_code"] == 504
    assert logged_rows[-1]["charge"] is False
    health.end_dispatch.assert_called_once_with("claim-1")

    logged_rows.clear()
    spill = SimpleNamespace(offload="last_resort")

    async def _declining_upstream(body: dict[str, Any], **kw):
        if False:
            yield b""
        raise EngineDeclined("queue_full")

    async def _cloud_fallback(sp: Any, fork_source: Any) -> MessagesError:
        assert sp.offload == "queue_full"
        assert isinstance(fork_source, MessagesStreamHandle)
        return MessagesError(status=503, message="Cloud overloaded", error_type="overloaded_error")

    req_spill, health_spill, _prefill_spill = _make_stream_request(
        stream_fn=_declining_upstream,
        admission_spill=spill,
        serve_on_cloud_fn=_cloud_fallback,
    )
    ms_spill = build_messages_stream(req_spill, execution=execution, stream_cls=MessagesStream)
    spill_out = b"".join([frame async for frame in ms_spill.frames])
    assert b"Cloud overloaded" in spill_out
    health_spill.record_failure.assert_not_called()
    assert logged_rows == []
    health_spill.end_dispatch.assert_called_once_with("claim-1")


# -- Real-resource-owner regression tests (P1 #4 & P1 #5) ----------------------


def _make_real_bundle_world() -> tuple[Any, LiveRoutingTable]:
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


def _make_real_adapter(
    model_id: str,
    *,
    location: str,
    port: int = 9100,
    deployment_type: str = "provider_api",
    admission: str | None = None,
    stream_fn: Any | None = None,
    stream_messages_fn: Any | None = None,
) -> ControlledAdapter:
    cfg = ModelConfig(
        id=model_id,
        name=model_id,
        provider="openai_compat",
        base_url=f"http://127.0.0.1:{port}/{location}",
        endpoint_id=f"{model_id}:{location}",
        api_key="sk-test",
        pricing={"prompt": "0.000001", "completion": "0.000001"},
        supported_params=["temperature", "max_tokens", "stream"],
        input_modalities=["text"],
        deployment_type=deployment_type,
        admission=admission,
        admission_lease_socket="/run/nimbus/test.sock" if admission == "nimbus" else None,
    )
    adapter = ControlledAdapter(cfg, on_stream=stream_fn)
    adapter.native_format = "openai"  # type: ignore[attr-defined]
    if stream_messages_fn is not None:
        adapter.stream_messages = stream_messages_fn  # type: ignore[method-assign]
    return adapter


def _publish_real_bundle(
    table: LiveRoutingTable,
    services: Any,
    *,
    model_id: str,
    adapters: list[tuple[ControlledAdapter, float]],
    revision: int,
    strategy: str = "fixed",
    router: Any | None = None,
) -> PublishedModelBundle:
    route_table = FixedRouter(
        health_registry=services.router.endpoint_health_registry,
        dispatch_gate=table.security_gate,
    )
    route_table.register_route(model_id, list(adapters), required_role="free")
    route = route_table.routes[model_id]
    compiled = tuple(
        CompiledEndpoint(
            spec=EndpointSpec(
                model_id=model_id,
                route_id=adapter.config.endpoint_id or f"{model_id}:ep{idx}",
                endpoint_id=adapter.config.endpoint_id or f"{model_id}:ep{idx}",
                origin="db",
                model_type="chat",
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
        model_type="chat",
        origin="catalog",
        aliases=(),
        required_role="free",
        strategy=strategy,
        stamp=SnapshotStamp(epoch="ep-1", model_revision=revision, provider_revision=1),
        endpoints=compiled,
        route=route,
        route_table=route_table,
        router=router if router is not None else route_table,
        embedding_adapter=None,
    )
    table.publish(bundle, services=services)
    return bundle


def _exec_ctx() -> ExecutionContext:
    return ExecutionContext(
        user_ctx={"user_id": "u1", "role": "pro", "authenticated": True},
        origin=ClientOrigin.for_batch(
            path="/v1/messages",
            ip=ClientIpInfo(
                client_ip="127.0.0.1",
                peer_ip="127.0.0.1",
                source="peer",
                trusted_proxy_headers=False,
                resolved=True,
            ),
            user_agent="pytest",
        ),
        admission=UNTRACKED,
        batch=None,
        timeout_probe=None,
    )


@pytest.mark.asyncio
async def test_frames_only_full_iteration_holds_and_drains_published_bundle_without_stream_wrapper() -> (
    None
):
    """P1 #4 regression: caller keeping only ``outcome.frames`` (dropping ``outcome``) holds v1 lease until drain."""
    services, table = _make_real_bundle_world()
    resume_gate = asyncio.Event()

    async def _gated_stream(_adapter: Any, _messages: Any, _params: Any):
        yield {
            "id": "c1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "m-frames-full",
            "choices": [{"index": 0, "delta": {"content": "part-1 "}, "finish_reason": None}],
        }
        await resume_gate.wait()
        yield {
            "id": "c1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "m-frames-full",
            "choices": [{"index": 0, "delta": {"content": "part-2"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
        }

    v1_adapter = _make_real_adapter(
        "m-frames-full", location="v1", port=9301, stream_fn=_gated_stream
    )
    v2_adapter = _make_real_adapter("m-frames-full", location="v2", port=9302)
    v1_bundle = _publish_real_bundle(
        table, services, model_id="m-frames-full", adapters=[(v1_adapter, 1.0)], revision=1
    )

    outcome = await execute_messages(
        {
            "model": "m-frames-full",
            "max_tokens": 32,
            "stream": True,
            "messages": [{"role": "user", "content": "hello"}],
        },
        _exec_ctx(),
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
    assert isinstance(outcome, MessagesStream)
    frames = outcome.frames
    del outcome
    gc.collect()

    assert v1_bundle.active_leases == 1

    # Start iterating frames-only, then retire v1_bundle mid-flight and force GC again.
    first_chunk = await anext(frames)
    assert first_chunk
    _publish_real_bundle(
        table, services, model_id="m-frames-full", adapters=[(v2_adapter, 1.0)], revision=2
    )
    gc.collect()

    assert v1_bundle.retired is True
    assert v1_bundle.active_leases == 1
    assert v1_bundle.drained is False
    assert v1_adapter.aclose_calls == 0

    resume_gate.set()
    rest = b"".join([chunk async for chunk in frames])
    assert b"part-2" in rest

    await table.await_drain_tasks()
    assert v1_bundle.active_leases == 0
    assert v1_bundle.drained is True
    assert v1_adapter.aclose_calls == 1


@pytest.mark.asyncio
async def test_frames_only_early_aclose_releases_and_drains_published_bundle() -> None:
    """P1 #4 regression: early ``await frames.aclose()`` with ``outcome`` dropped releases lease and drains bundle."""
    services, table = _make_real_bundle_world()
    upstream_closed = asyncio.Event()

    async def _hanging_stream(_adapter: Any, _messages: Any, _params: Any):
        try:
            yield {
                "id": "c1",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "m-frames-close",
                "choices": [{"index": 0, "delta": {"content": "hello"}, "finish_reason": None}],
            }
            await asyncio.Event().wait()
        finally:
            upstream_closed.set()

    v1_adapter = _make_real_adapter(
        "m-frames-close", location="v1", port=9311, stream_fn=_hanging_stream
    )
    v2_adapter = _make_real_adapter("m-frames-close", location="v2", port=9312)
    v1_bundle = _publish_real_bundle(
        table, services, model_id="m-frames-close", adapters=[(v1_adapter, 1.0)], revision=1
    )

    outcome = await execute_messages(
        {
            "model": "m-frames-close",
            "max_tokens": 32,
            "stream": True,
            "messages": [{"role": "user", "content": "hello"}],
        },
        _exec_ctx(),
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
    assert isinstance(outcome, MessagesStream)
    frames = outcome.frames
    del outcome
    gc.collect()

    saw_delta = False
    async for chunk in frames:
        if b"content_block_delta" in chunk:
            saw_delta = True
            break
    assert saw_delta

    _publish_real_bundle(
        table, services, model_id="m-frames-close", adapters=[(v2_adapter, 1.0)], revision=2
    )
    gc.collect()
    assert v1_bundle.active_leases == 1
    assert v1_bundle.drained is False

    await frames.aclose()
    await asyncio.wait_for(upstream_closed.wait(), 5.0)
    await table.await_drain_tasks()
    assert v1_bundle.active_leases == 0
    assert v1_bundle.drained is True
    assert v1_adapter.aclose_calls == 1


@pytest.mark.asyncio
async def test_frames_only_nimbus_spillover_forks_from_handle_lease_without_stream_wrapper() -> (
    None
):
    """P1 #4 regression: Nimbus local decline spillover succeeds when caller kept only ``outcome.frames``."""
    services, table = _make_real_bundle_world()
    served_by: list[str] = []

    async def _cloud_v1_stream(_adapter: Any, _messages: Any, _params: Any):
        served_by.append("cloud-v1")
        yield {
            "id": "c-cloud-1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "m-frames-nimbus",
            "choices": [
                {"index": 0, "delta": {"content": "from-cloud-v1"}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
        }

    local_v1 = _make_real_adapter(
        "m-frames-nimbus",
        location="local-v1",
        port=9321,
        deployment_type="self_hosted",
        admission="nimbus",
    )
    cloud_v1 = _make_real_adapter(
        "m-frames-nimbus",
        location="cloud-v1",
        port=9322,
        deployment_type="provider_api",
        stream_fn=_cloud_v1_stream,
    )
    cloud_v2 = _make_real_adapter(
        "m-frames-nimbus",
        location="cloud-v2",
        port=9323,
        deployment_type="provider_api",
    )

    v1_route_table = FixedRouter(
        health_registry=services.router.endpoint_health_registry,
        dispatch_gate=table.security_gate,
    )
    v1_route_table.register_route("m-frames-nimbus", [(local_v1, 1.0), (cloud_v1, 1.0)])
    nimbus = NimbusRouter(
        params=NimbusParams(cloud_ttft=CloudTtft(fixed_ms=100.0, per_input_token_ms=0.1)),
        health_registry=services.router.endpoint_health_registry,
        dispatch_gate=table.security_gate,
    )
    nimbus.attach_route_table(v1_route_table, model_scope=("m-frames-nimbus",))
    v1_bundle = _publish_real_bundle(
        table,
        services,
        model_id="m-frames-nimbus",
        adapters=[(local_v1, 1.0), (cloud_v1, 1.0)],
        revision=1,
        strategy="nimbus",
        router=nimbus,
    )

    def _forbid_direct_acquire() -> Any:
        raise AssertionError("spillover must fork from live handle lease, not acquire_lease()")

    v1_bundle.acquire_lease = _forbid_direct_acquire  # type: ignore[method-assign]
    retired = False

    async def _local_stream_declines(_body: dict[str, Any], **_kw: Any):
        nonlocal retired
        if not retired:
            retired = True
            _publish_real_bundle(
                table,
                services,
                model_id="m-frames-nimbus",
                adapters=[(cloud_v2, 1.0)],
                revision=2,
                strategy="fixed",
            )
            gc.collect()
            assert v1_bundle.active_leases == 1
        raise EngineDeclined("local_busy")
        yield b""  # pragma: no cover

    local_v1.stream_messages = _local_stream_declines  # type: ignore[method-assign]

    outcome = await execute_messages(
        {
            "model": "m-frames-nimbus",
            "max_tokens": 32,
            "stream": True,
            "messages": [{"role": "user", "content": "spill me"}],
        },
        _exec_ctx(),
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
    assert isinstance(outcome, MessagesStream)
    frames = outcome.frames
    del outcome
    gc.collect()

    payload = b"".join([chunk async for chunk in frames])
    assert b"from-cloud-v1" in payload
    assert served_by == ["cloud-v1"]

    await table.await_drain_tasks()
    assert v1_bundle.active_leases == 0
    assert v1_bundle.drained is True
    assert local_v1.aclose_calls == 1
    assert cloud_v1.aclose_calls == 1


@pytest.mark.asyncio
async def test_inflight_stream_live_timeout_updates_on_raise_and_lower(monkeypatch) -> None:
    """P1 #5 regression: raising or lowering ``STREAM_MAX_*_IDLE_S`` mid-flight updates in-flight streams."""
    logged_rows: list[dict[str, Any]] = []
    monkeypatch.setattr(settlement, "_schedule_log_store_task", lambda **kw: logged_rows.append(kw))
    execution = SimpleNamespace(handoff=lambda s: s)

    # 1) Raising STREAM_MAX_FIRST_FRAME_IDLE_S mid-flight rescues an in-flight prefill past its old ceiling.
    try:
        monkeypatch.setattr(streaming, "_KEEPALIVE_INTERVAL", 0.35)
        app_config._apply(
            {
                "STREAM_MAX_IDLE_S": row("STREAM_MAX_IDLE_S", "1"),
                "STREAM_MAX_FIRST_FRAME_IDLE_S": row("STREAM_MAX_FIRST_FRAME_IDLE_S", "1"),
            },
            boot=True,
        )
        assert streaming._MAX_FIRST_FRAME_IDLE == 1

        release_prefill = asyncio.Event()

        async def _slow_prefill_upstream(body: dict[str, Any], *, usage_sink: dict, **kw):
            await release_prefill.wait()
            usage_sink.update({"input_tokens": 5, "output_tokens": 2})
            yield _sse_event(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": "m_live_up",
                        "usage": {"input_tokens": 5, "output_tokens": 1},
                    },
                },
            )
            yield _sse_event(
                "content_block_start",
                {"index": 0, "content_block": {"type": "text", "text": ""}},
            )
            yield _sse_event(
                "content_block_delta",
                {"index": 0, "delta": {"type": "text_delta", "text": "rescued-after-raise"}},
            )
            yield _sse_event(
                "message_delta",
                {"delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}},
            )
            yield _sse_event("message_stop", {"type": "message_stop"})

        req_raise, _h1, _p1 = _make_stream_request(stream_fn=_slow_prefill_upstream)
        ms_raise = build_messages_stream(req_raise, execution=execution, stream_cls=MessagesStream)

        # Consume the first keepalive heartbeat so the stream is mid-wait under the 1s ceiling.
        first_beat = await anext(ms_raise.frames)
        assert first_beat == b": keepalive\n\n"

        # Operator raises STREAM_MAX_FIRST_FRAME_IDLE_S from 1s -> 10s mid-flight via app_config.
        app_config._apply(
            {
                "STREAM_MAX_IDLE_S": row("STREAM_MAX_IDLE_S", "1"),
                "STREAM_MAX_FIRST_FRAME_IDLE_S": row("STREAM_MAX_FIRST_FRAME_IDLE_S", "10"),
            },
            boot=False,
        )
        assert streaming._MAX_FIRST_FRAME_IDLE == 10

        # Wait past 3 keepalive ticks (> 1.05s > old 1s ceiling), then release upstream frames.
        second_beat = await anext(ms_raise.frames)
        third_beat = await anext(ms_raise.frames)
        assert second_beat == b": keepalive\n\n"
        assert third_beat == b": keepalive\n\n"
        release_prefill.set()

        remaining = b"".join([chunk async for chunk in ms_raise.frames])
        assert b"rescued-after-raise" in remaining
        assert b"event: error" not in remaining
        assert logged_rows[-1]["status_code"] == 200

        # 2) Lowering STREAM_MAX_IDLE_S mid-flight aborts a stalled mid-stream decode immediately.
        logged_rows.clear()
        app_config._apply(
            {
                "STREAM_MAX_IDLE_S": row("STREAM_MAX_IDLE_S", "240"),
                "STREAM_MAX_FIRST_FRAME_IDLE_S": row("STREAM_MAX_FIRST_FRAME_IDLE_S", "300"),
            },
            boot=False,
        )
        assert streaming._MAX_STREAM_IDLE == 240

        async def _stalled_decode_upstream(body: dict[str, Any], **kw):
            yield _sse_event(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": "m_live_down",
                        "usage": {"input_tokens": 5, "output_tokens": 1},
                    },
                },
            )
            yield _sse_event(
                "content_block_start",
                {"index": 0, "content_block": {"type": "text", "text": ""}},
            )
            yield _sse_event(
                "content_block_delta",
                {"index": 0, "delta": {"type": "text_delta", "text": "partial"}},
            )
            await asyncio.Event().wait()

        req_lower, health_lower, _p2 = _make_stream_request(stream_fn=_stalled_decode_upstream)
        ms_lower = build_messages_stream(req_lower, execution=execution, stream_cls=MessagesStream)

        # Drain through the initial content delta and one keepalive heartbeat under the 240s ceiling.
        seen_chunks: list[bytes] = []
        async for chunk in ms_lower.frames:
            seen_chunks.append(chunk)
            if chunk == b": keepalive\n\n":
                break
        assert any(b"partial" in c for c in seen_chunks)

        # Operator lowers STREAM_MAX_IDLE_S from 240s -> 1s mid-flight via app_config.
        app_config._apply(
            {
                "STREAM_MAX_IDLE_S": row("STREAM_MAX_IDLE_S", "1"),
                "STREAM_MAX_FIRST_FRAME_IDLE_S": row("STREAM_MAX_FIRST_FRAME_IDLE_S", "300"),
            },
            boot=False,
        )
        assert streaming._MAX_STREAM_IDLE == 1

        tail = await asyncio.wait_for(
            asyncio.shield(asyncio.ensure_future(_collect_rest(ms_lower.frames))),
            timeout=3.0,
        )
        assert b"event: error\n" in tail
        assert b"Upstream sent no data for 1s" in tail
        assert logged_rows[-1]["status_code"] == 504
        health_lower.record_failure.assert_called_once()
        assert health_lower.record_failure.call_args.kwargs["reason"] == "messages_stream_idle"
    finally:
        app_config.reset_state()


async def _collect_rest(frames: Any) -> bytes:
    return b"".join([chunk async for chunk in frames])
