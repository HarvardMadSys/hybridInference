"""Preserve stream ownership and persist interrupted responses during shutdown."""

from __future__ import annotations

import asyncio
import contextlib
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from routing.routewise.config import RouteWiseConfig
from routing.routewise.router import RouteWiseRouter
from serving.adapters import dispatch_watch
from serving.servers import bootstrap
from serving.servers.auth import verify_api_key
from serving.servers.deps import AppServices
from serving.servers.routers import anthropic_messages, completions, responses
from serving.servers.routers.completions_cost import CostTracker
from serving.servers.routers.completions_logging import CompletionsLogger
from serving.utils import context as req_ctx
from tests.fixtures.published_model_bundles import build_test_model_bundle, make_test_route_adapter
from tests.fixtures.routing_runtime import (
    CHAT_PATH,
    MESSAGES_PATH,
    MODEL_ID,
    ControlledAdapter,
    chat_request,
    make_default_world,
    seed_cloud_candidate,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from serving.routing_runtime.bundle import PublishedModelBundle

pytestmark = pytest.mark.unit


def _patch_shutdown_externals(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bootstrap.live_config.COORDINATOR, "stop", AsyncMock())
    monkeypatch.setattr(bootstrap.email_scheduler, "stop_scheduler", lambda: None)
    monkeypatch.setattr(bootstrap, "flush_settling", AsyncMock())
    monkeypatch.setattr(bootstrap.alert_history_runtime, "stop_runtime", AsyncMock())
    monkeypatch.setattr(bootstrap, "close_nimbus_lease_clients", AsyncMock())
    monkeypatch.setattr(bootstrap.AsyncHTTPClient.shared(), "close", AsyncMock())


async def _configure_fake_op_for_shutdown(svc: Any, op: Any, log_store: Any) -> None:
    """Provide spend-ledger and cleanup hooks on FakeOperationalStore and swap logger cleanly."""
    op.atomic_cost_increments = True  # type: ignore[attr-defined]
    op.increment_user_costs = AsyncMock()  # type: ignore[attr-defined]
    op.increment_user_cost = AsyncMock()  # type: ignore[attr-defined]
    op.cleanup = AsyncMock()  # type: ignore[attr-defined]
    if getattr(svc, "completions_logger", None) is not None:
        await svc.completions_logger.stop()
    svc.log_store = log_store
    svc.completions_logger = CompletionsLogger(log_store=log_store)


def _task_coro_qualname(task: asyncio.Task[Any]) -> str:
    coro = task.get_coro()
    return str(getattr(coro, "__qualname__", None) or getattr(coro, "__name__", ""))


def _assert_only_outer_lease_owners(
    owner_tasks: list[asyncio.Task[Any]],
    reader_tasks: list[asyncio.Task[Any]],
) -> None:
    """Assert that internal ``pump_stream`` readers are tracked as readers, never lease owners."""
    assert owner_tasks, "expected at least one outer request/response lease owner task"
    owner_coros = [_task_coro_qualname(task) for task in owner_tasks]
    reader_coros = [_task_coro_qualname(task) for task in reader_tasks]
    assert "pump_stream" not in owner_coros, (
        f"internal pump_stream reader must not be bound as lease owner: {owner_tasks!r}"
    )
    assert set(owner_tasks).isdisjoint(reader_tasks), (
        f"lease owner tasks must be disjoint from reader tasks: "
        f"owners={owner_tasks!r}, readers={reader_tasks!r}"
    )
    assert "pump_stream" in reader_coros, (
        f"stream wrapper must track pump_stream in reader_tasks: {reader_tasks!r}"
    )
    for task in owner_tasks:
        qualname = _task_coro_qualname(task)
        assert (
            qualname == "FastAPI.__call__"
            or "StreamingResponse.__call__" in task.get_name()
            or "StreamingResponse.__call__" in qualname
        ), f"unexpected lease owner task: name={task.get_name()!r} coro={qualname!r}"


@pytest.mark.asyncio
async def test_routed_messages_stream_shutdown_cancels_upstream_aclose_only_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``_RoutedMessagesDispatcher.stream_messages`` runs inside ``pump_stream``.

    ``_BoundLeaseScope.push_context`` must not bind the internal reader task as a lease owner;
    otherwise Stage 1 shutdown cancels both the outer response task and the reader task, and the
    outer finally cancels the reader task a second time while upstream ``aclose`` is running.
    """
    _patch_shutdown_externals(monkeypatch)
    monkeypatch.setattr(bootstrap, "_LIVE_CONFIG_STOP_SECONDS", 0.05)

    events: list[str] = []
    rows: list[dict[str, Any]] = []
    got = asyncio.Event()
    closing = asyncio.Event()
    finished = asyncio.Event()

    class _LogStore:
        async def log_request(self, **kw: Any) -> None:
            rows.append({"status": kw["status_code"], "pricing": kw.get("pricing")})

        async def cleanup(self) -> None:
            events.append("log-close")

    async def serve(adapter: Any, messages: Any, params: Any) -> AsyncIterator[dict[str, Any]]:
        del adapter, messages, params
        dispatch_watch.report_sent()
        try:
            yield {
                "id": "chatcmpl-rw-msg-1",
                "object": "chat.completion.chunk",
                "created": 1700000000,
                "model": MODEL_ID,
                "choices": [{"index": 0, "delta": {"content": "served"}, "finish_reason": None}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            }
            await asyncio.Event().wait()
        finally:
            events.append("upstream-closing")
            closing.set()
            try:
                async with asyncio.timeout(2):
                    await finished.wait()
            except asyncio.CancelledError:
                events.append("second-cancel")
                raise
            events.append("upstream-closed")

    svc, _db, op, _rec = make_default_world()
    adapter = make_test_route_adapter(MODEL_ID, "rw-r1", 15301, on_stream=serve)
    rw_table = FixedRouter(dispatch_gate=svc.security_gate)
    rw_table.register_route(MODEL_ID, [(adapter, 1.0)], required_role="free")
    rw_router = RouteWiseRouter(
        rw_table,
        config=RouteWiseConfig(),
        dispatch_gate=svc.security_gate,
    )
    bundle = build_test_model_bundle(
        svc,
        MODEL_ID,
        [(adapter, 1.0)],
        revision=1,
        strategy="routewise",
        router=rw_router,
    )
    svc.live_routing_table.publish(bundle, services=svc)
    await _configure_fake_op_for_shutdown(svc, op, _LogStore())
    svc.cost_tracker = CostTracker(op_store=op, pricing=svc.pricing_lookup)

    app = FastAPI()
    app.include_router(anthropic_messages.router)
    app.state.services = svc

    async def auth() -> dict[str, Any]:
        return {"user_id": "u-rw-msg-shutdown", "role": "pro", "is_admin": False}

    app.dependency_overrides[verify_api_key] = auth

    payload = json.dumps(
        {
            "model": MODEL_ID,
            "max_tokens": 64,
            "stream": True,
            "messages": [{"role": "user", "content": "hello"}],
        }
    ).encode("utf-8")
    sent_body = False
    disconnect_gate = asyncio.Event()

    async def receive() -> dict[str, Any]:
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await disconnect_gate.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if b"served" in message.get("body", b""):
            got.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": MESSAGES_PATH,
        "raw_path": MESSAGES_PATH.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 21001),
        "server": ("127.0.0.1", 31001),
    }

    req = asyncio.create_task(app(scope, receive, send))
    live_owner_tasks: list[asyncio.Task[Any]] = []
    live_reader_tasks: list[asyncio.Task[Any]] = []
    live_streams: list[Any] = []
    try:
        await asyncio.wait_for(got.wait(), timeout=4.0)
        assert bundle.active_leases == 1
        live_owner_tasks, live_reader_tasks, _closing_tasks, live_streams = (
            bundle.collect_inflight_abort_targets()
        )

        shutdown_task = asyncio.create_task(bootstrap.shutdown(svc))
        try:
            await asyncio.wait_for(closing.wait(), timeout=3.0)
            await asyncio.sleep(0.06)
        finally:
            finished.set()
            disconnect_gate.set()

        await asyncio.wait_for(shutdown_task, timeout=5.0)
    finally:
        finished.set()
        disconnect_gate.set()
        if not req.done():
            req.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(req, timeout=3.0)

    assert live_streams, "expected active stream wrapper to remain attached for Stage-3 abort"
    _assert_only_outer_lease_owners(live_owner_tasks, live_reader_tasks)
    assert "second-cancel" not in events, events
    assert "upstream-closed" in events, events
    assert bundle.active_leases == 0 and bundle.drained is True
    assert len(rows) == 1 and rows[0]["status"] == 499


@pytest.mark.asyncio
async def test_routed_messages_non_streaming_preserves_feedback_and_legacy_fallback() -> None:
    """Non-streaming ``/v1/messages`` binds only the caller
    task, preserves RouteWise observation feedback under the leased bundle, releases cleanly, and
    keeps the unseeded legacy ``FixedRouter`` fallback working.
    """
    rows: list[dict[str, Any]] = []
    recorded_obs: list[Any] = []
    seen_in_chat: dict[str, Any] = {}

    class _LogStore:
        async def log_request(self, **kw: Any) -> None:
            rows.append({"status": kw["status_code"]})

        async def cleanup(self) -> None:
            return None

    svc, _db, op, _rec = make_default_world()
    bundle_ref: list[PublishedModelBundle] = []

    async def serve_chat(
        adapter: Any, messages: list[dict[str, Any]], params: dict[str, Any]
    ) -> dict[str, Any]:
        del adapter, messages, params
        active_bundle = bundle_ref[0]
        owners, readers, closing, streams = active_bundle.collect_inflight_abort_targets()
        lease = req_ctx.get_bundle_lease()
        seen_in_chat.update(
            {
                "active_leases": active_bundle.active_leases,
                "owners": owners,
                "current_task": asyncio.current_task(),
                "readers": readers,
                "closing": closing,
                "streams": streams,
                "lease_bundle": getattr(lease, "bundle", None),
            }
        )
        return {
            "id": "chatcmpl-rw-msg-ns-1",
            "object": "chat.completion",
            "created": 1700000000,
            "model": MODEL_ID,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "non-stream-ok"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
        }

    adapter = make_test_route_adapter(MODEL_ID, "rw-ns-r1", 15309, on_chat=serve_chat)
    rw_table = FixedRouter(dispatch_gate=svc.security_gate)
    rw_table.register_route(MODEL_ID, [(adapter, 1.0)], required_role="free")
    rw_router = RouteWiseRouter(
        rw_table,
        config=RouteWiseConfig(),
        dispatch_gate=svc.security_gate,
    )
    orig_record = rw_router.record_observation

    def _spy_record(obs: Any) -> None:
        recorded_obs.append(obs)
        orig_record(obs)

    rw_router.record_observation = _spy_record  # type: ignore[method-assign]
    bundle = build_test_model_bundle(
        svc,
        MODEL_ID,
        [(adapter, 1.0)],
        revision=1,
        strategy="routewise",
        router=rw_router,
    )
    bundle_ref.append(bundle)
    svc.live_routing_table.publish(bundle, services=svc)
    await _configure_fake_op_for_shutdown(svc, op, _LogStore())
    svc.cost_tracker = CostTracker(op_store=op, pricing=svc.pricing_lookup)

    app = FastAPI()
    app.include_router(anthropic_messages.router)
    app.state.services = svc

    async def auth() -> dict[str, Any]:
        return {"user_id": "u-rw-msg-ns", "role": "pro", "is_admin": False}

    app.dependency_overrides[verify_api_key] = auth

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                MESSAGES_PATH,
                json={
                    "model": MODEL_ID,
                    "max_tokens": 32,
                    "stream": False,
                    "messages": [{"role": "user", "content": "hello"}],
                },
            )
    finally:
        await svc.completions_logger.stop()
        await svc.live_routing_table.await_drain_tasks()

    assert resp.status_code == 200
    assert seen_in_chat["active_leases"] == 1
    assert seen_in_chat["owners"] == [seen_in_chat["current_task"]]
    assert seen_in_chat["readers"] == []
    assert seen_in_chat["closing"] == []
    assert seen_in_chat["streams"] == []
    assert seen_in_chat["lease_bundle"] is bundle
    assert bundle.active_leases == 0
    assert len(recorded_obs) == 1
    assert len(rows) == 1 and rows[0]["status"] == 200

    # Legacy unseeded FixedRouter fallback (inactive LiveRoutingTable, lease is None).
    legacy_router = FixedRouter()
    legacy_adapter = make_test_route_adapter("legacy-msg-model", "leg-r1", 15310)
    legacy_router.register_route("legacy-msg-model", [(legacy_adapter, 1.0)], required_role="free")
    legacy_svc = AppServices(router=legacy_router)
    legacy_app = FastAPI()
    legacy_app.include_router(anthropic_messages.router)
    legacy_app.state.services = legacy_svc
    legacy_app.dependency_overrides[verify_api_key] = auth

    try:
        async with AsyncClient(
            transport=ASGITransport(app=legacy_app), base_url="http://test"
        ) as legacy_client:
            legacy_resp = await legacy_client.post(
                MESSAGES_PATH,
                json={
                    "model": "legacy-msg-model",
                    "max_tokens": 32,
                    "stream": False,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
    finally:
        if legacy_svc.completions_logger is not None:
            await legacy_svc.completions_logger.stop()
    assert legacy_resp.status_code == 200
    assert legacy_adapter.chat_calls == 1
    assert legacy_svc.live_routing_table.has_any_bundle() is False


@pytest.mark.asyncio
async def test_buffered_forced_chat_stream_shutdown_cancels_upstream_aclose_only_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forced-streaming keepalive wrapper runs ``ChatStream.session_stream()`` inside
    ``pump_stream``; binding that reader task as a lease owner causes Stage 1 shutdown plus the
    wrapper's ``finally`` to cancel upstream cleanup twice.
    """
    _patch_shutdown_externals(monkeypatch)
    monkeypatch.setattr(bootstrap, "_LIVE_CONFIG_STOP_SECONDS", 0.05)
    monkeypatch.setattr(completions, "_FORCE_STREAMING_KEEPALIVE_S", 0.02)

    events: list[str] = []
    rows: list[dict[str, Any]] = []
    keepalive_sent = asyncio.Event()
    closing = asyncio.Event()
    finished = asyncio.Event()

    class _LogStore:
        async def log_request(self, **kw: Any) -> None:
            rows.append({"status": kw["status_code"]})

        async def cleanup(self) -> None:
            events.append("log-close")

    async def serve(adapter: Any, messages: Any, params: Any) -> AsyncIterator[dict[str, Any]]:
        del adapter, messages, params
        dispatch_watch.report_sent()
        try:
            yield {
                "id": "chatcmpl-buffered-1",
                "object": "chat.completion.chunk",
                "created": 1700000000,
                "model": MODEL_ID,
                "choices": [{"index": 0, "delta": {"content": "buffered"}, "finish_reason": None}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            }
            await asyncio.Event().wait()
        finally:
            events.append("upstream-closing")
            closing.set()
            try:
                async with asyncio.timeout(2):
                    await finished.wait()
            except asyncio.CancelledError:
                events.append("second-cancel")
                raise
            events.append("upstream-closed")

    svc, db, op, rec = make_default_world(
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg, on_stream=serve)
    )
    seed_cloud_candidate(db, route_id="route1", port=15302)
    db.candidates[(MODEL_ID, "route1")]["pricing"] = {"prompt": "1", "completion": "2"}
    db.bump(MODEL_ID)
    bundle = await rec.reconcile_model(MODEL_ID, op_store=op, start_managed=False)
    assert bundle is not None

    svc.runtime_settings = SimpleNamespace(
        get_bool=AsyncMock(side_effect=lambda key: key == "force_chat_completions_streaming")
    )
    await _configure_fake_op_for_shutdown(svc, op, _LogStore())
    svc.cost_tracker = CostTracker(op_store=op, pricing=svc.pricing_lookup)

    app = FastAPI()
    app.include_router(completions.router)
    app.state.services = svc

    async def auth() -> dict[str, Any]:
        return {"user_id": "u-buffered-shutdown", "role": "pro", "is_admin": False}

    app.dependency_overrides[verify_api_key] = auth

    payload = json.dumps(chat_request(MODEL_ID, stream=False)).encode("utf-8")
    sent_body = False
    disconnect_gate = asyncio.Event()

    async def receive() -> dict[str, Any]:
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await disconnect_gate.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body" and message.get("body") == b" ":
            keepalive_sent.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": CHAT_PATH,
        "raw_path": CHAT_PATH.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 21002),
        "server": ("127.0.0.1", 31002),
    }

    req = asyncio.create_task(app(scope, receive, send))
    live_owner_tasks: list[asyncio.Task[Any]] = []
    live_reader_tasks: list[asyncio.Task[Any]] = []
    live_streams: list[Any] = []
    try:
        await asyncio.wait_for(keepalive_sent.wait(), timeout=4.0)
        assert bundle.active_leases == 1
        live_owner_tasks, live_reader_tasks, _closing_tasks, live_streams = (
            bundle.collect_inflight_abort_targets()
        )

        shutdown_task = asyncio.create_task(bootstrap.shutdown(svc))
        try:
            await asyncio.wait_for(closing.wait(), timeout=3.0)
            await asyncio.sleep(0.06)
        finally:
            finished.set()
            disconnect_gate.set()

        await asyncio.wait_for(shutdown_task, timeout=5.0)
    finally:
        finished.set()
        disconnect_gate.set()
        if not req.done():
            req.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(req, timeout=3.0)

    assert live_streams, "expected active stream wrapper to remain attached for Stage-3 abort"
    _assert_only_outer_lease_owners(live_owner_tasks, live_reader_tasks)
    assert "second-cancel" not in events, events
    assert "upstream-closed" in events, events
    assert bundle.active_leases == 0 and bundle.drained is True
    assert len(rows) == 1 and rows[0]["status"] == 499


@pytest.mark.asyncio
async def test_responses_interrupted_stream_persists_before_bootstrap_shutdown_closes_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Interrupted ``/v1/responses`` streams release the routing lease before scheduling
    ``_persist``; ``bootstrap.shutdown`` must drain detached ``responses_save`` tasks before
    closing ``db_pools``.
    """
    _patch_shutdown_externals(monkeypatch)
    monkeypatch.setattr(bootstrap, "_LIVE_CONFIG_STOP_SECONDS", 0.2)

    got = asyncio.Event()
    disconnect = asyncio.Event()
    save_started = asyncio.Event()
    allow_save = asyncio.Event()
    saved_rows: list[dict[str, Any]] = []
    save_errors: list[str] = []

    class _FakeDbPools:
        closed = False

        async def cleanup(self) -> None:
            self.closed = True

    db_pools = _FakeDbPools()

    class _FakeResponseStore:
        persist_enabled = True

        async def save(
            self,
            *,
            response_id: str,
            user_id: str,
            response: dict[str, Any],
            messages: list[dict[str, Any]],
            previous_response_id: str | None,
            model: str,
        ) -> None:
            del user_id, messages, previous_response_id, model
            save_started.set()
            await allow_save.wait()
            if db_pools.closed:
                save_errors.append("db_pools_closed_before_responses_save")
                raise RuntimeError("pool is closed")
            saved_rows.append({"id": response_id, **response})

    async def serve(adapter: Any, messages: Any, params: Any) -> AsyncIterator[dict[str, Any]]:
        del adapter, messages, params
        dispatch_watch.report_sent()
        yield {
            "id": "chatcmpl-resp-shutdown",
            "object": "chat.completion.chunk",
            "created": 1700000000,
            "model": MODEL_ID,
            "choices": [{"index": 0, "delta": {"content": "partial"}, "finish_reason": None}],
            "usage": {"prompt_tokens": 8, "completion_tokens": 1, "total_tokens": 9},
        }
        await asyncio.Event().wait()

    svc, db, op, rec = make_default_world(
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg, on_stream=serve)
    )
    seed_cloud_candidate(db, route_id="route1", port=15303)
    db.bump(MODEL_ID)
    bundle = await rec.reconcile_model(MODEL_ID, op_store=op, start_managed=False)
    assert bundle is not None
    await _configure_fake_op_for_shutdown(
        svc, op, SimpleNamespace(log_request=AsyncMock(), cleanup=AsyncMock())
    )
    svc.cost_tracker = CostTracker(op_store=op, pricing=svc.pricing_lookup)
    svc.db_pools = db_pools
    svc.responses_store = _FakeResponseStore()

    app = FastAPI()
    app.include_router(responses.router)
    app.state.services = svc

    async def auth() -> dict[str, Any]:
        return {"user_id": "u-resp-shutdown", "role": "pro", "is_admin": False}

    app.dependency_overrides[verify_api_key] = auth

    payload = json.dumps(
        {
            "model": MODEL_ID,
            "input": "say hello",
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
        if b"partial" in message.get("body", b""):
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
        "client": ("127.0.0.1", 21003),
        "server": ("127.0.0.1", 31003),
    }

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

    assert save_errors == []
    assert db_pools.closed is True
    assert len(saved_rows) == 1
    assert saved_rows[0]["status"] == "incomplete"
    assert saved_rows[0]["incomplete_details"] == {"reason": "interrupted"}


@pytest.mark.asyncio
async def test_bundle_lease_iterator_weakref_cache_context_scoping_and_abort() -> None:
    """``_BundleLeaseAsyncIterator`` caches weakref per task, scopes ContextVar, and honors abort."""
    from serving.adapters import attempt_context
    from serving.routing_runtime.bundle import wrap_stream_with_bundle_lease
    from serving.stream import StreamQueue, pump_stream

    lease = object()
    seen_leases: list[Any] = []

    async def source() -> AsyncIterator[int]:
        for i in range(4):
            seen_leases.append(attempt_context.get_bundle_lease())
            yield i

    # Standalone iteration sets and resets ContextVar on every step and caches task weakref.
    wrapped = wrap_stream_with_bundle_lease(source(), lease)
    assert attempt_context.get_bundle_lease() is None
    assert await wrapped.__anext__() == 0
    assert attempt_context.get_bundle_lease() is None
    first_ref = wrapped._reader_task_ref
    assert first_ref is not None
    assert await wrapped.__anext__() == 1
    assert wrapped._reader_task_ref is first_ref
    assert attempt_context.get_bundle_lease() is None

    # Stepping from a different task updates the weakref rather than pinning the first task.
    async def pull_one() -> int:
        return await wrapped.__anext__()

    other_task = asyncio.create_task(pull_one())
    assert await other_task == 2
    assert wrapped._reader_task_ref is not first_ref

    # abort_for_shutdown stops advancement cleanly.
    wrapped.abort_for_shutdown()
    with pytest.raises(StopAsyncIteration):
        await wrapped.__anext__()
    assert seen_leases == [lease, lease, lease]

    # Inside pump_stream, lease is bound once for the loop and reset on completion.
    seen_leases.clear()
    wrapped2 = wrap_stream_with_bundle_lease(source(), lease)
    q: StreamQueue = StreamQueue()
    end = object()
    await pump_stream(wrapped2, q, end=end)
    assert attempt_context.get_bundle_lease() is None
    drained = []
    while not q.empty():
        item = q.get_nowait()
        if item is not end:
            drained.append(item)
    assert drained == [0, 1, 2, 3]
    assert seen_leases == [lease, lease, lease, lease]
