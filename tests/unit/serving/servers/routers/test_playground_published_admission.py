"""Admission and execution must agree on the published route and price."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request

from serving import auto_mode as auto_mode_mod
from serving.auto_mode import auto_mode_from_readonly_snapshot
from serving.routing_runtime.view import (
    build_readonly_routing_snapshot,
    resolve_readonly_routing_snapshot,
)
from serving.servers import concurrency
from serving.servers.deps import get_current_user
from serving.servers.middleware.exception_handler import install_exception_handlers
from serving.servers.routers import playground
from serving.servers.routers.completions_cost import CostTracker
from serving.shared_spend.ledger import SharedSpendLedger
from serving.spend_ledger import SpendCheck, ledger_for
from serving.storage.pools import DatabaseBusyError
from serving.utils import context as req_ctx
from tests.fixtures.published_model_bundles import build_test_model_bundle, make_test_route_adapter
from tests.fixtures.routing_runtime import (
    ControlledAdapter,
    bind_versioned_reconciler,
    make_default_world,
)
from tests.fixtures.shared_spend import FakeSharedBackend

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.unit


class _NoExempt:
    async def is_exempt(self, canonical_model: str) -> bool:
        del canonical_model
        return False


def _make_post_request(
    app: FastAPI,
    payload: dict[str, Any],
    *,
    path: str = "/internal/playground/chat",
) -> Request:
    body = json.dumps(payload).encode("utf-8")
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "app": app,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8000),
    }
    req = Request(scope, receive)
    req._body = body
    req.scope["route"] = next(
        route for route in playground.router.routes if getattr(route, "path", None) == path
    )
    return req


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario", ["increase", "discount", "over_quota", "cancel_read", "cancel_commit", "churn"]
)
async def test_playground_reprices_one_reservation_and_releases_both_slots(
    monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    """Recheck the published price before streaming, even if it changes inside reserve."""
    services, db, op_store, _ = make_default_world()
    bind_versioned_reconciler(
        services,
        db,
        adapter_factory=lambda _kind, cfg: ControlledAdapter(cfg),
    )
    low_price = {"prompt": "1.0", "completion": "2.0"}
    high_price = {"prompt": "100.0", "completion": "200.0"}
    if scenario == "discount":
        low_price, high_price = high_price, low_price
    model_id = "pg-reprice-model"
    ep_v1 = make_test_route_adapter(model_id, "r1", 15311, pricing=low_price)
    ep_v2 = make_test_route_adapter(model_id, "r2", 15312, pricing=high_price)
    services.live_routing_table.publish(
        build_test_model_bundle(services, model_id, [(ep_v1, 1.0)], revision=1),
        services=services,
    )

    backend = FakeSharedBackend()
    backend.settle_gate = asyncio.Event()
    user_id = "u-pg-reprice"
    ledger = SharedSpendLedger(backend, instance_id="inst-pg-reprice")
    quota = 0.05 if scenario == "over_quota" else 1.0
    paused = asyncio.Event()
    unblock = asyncio.Event()
    reservation_ids: list[str] = []
    held: list[Decimal] = []

    async def pause(stage: str) -> None:
        if stage == "read" and reservation_ids and scenario == "cancel_read":
            paused.set()
            await unblock.wait()
        if stage != "committed":
            return
        assert len(backend.rows) == 1
        reservation_ids.append(next(iter(backend.rows)))
        held.append(backend.held(user_id))
        n = len(held)
        if n == 1 or scenario == "churn":
            if scenario == "over_quota":
                backend.counters[user_id] = Decimal("0.05")
            # Every change must exceed the minimum hold to force another write.
            endpoint = (
                ep_v2
                if n == 1
                else make_test_route_adapter(
                    model_id,
                    f"r{n + 1}",
                    15311 + n,
                    pricing={"prompt": str(100 * n), "completion": str(200 * n)},
                )
            )
            services.live_routing_table.publish(
                build_test_model_bundle(services, model_id, [(endpoint, 1.0)], revision=n + 1),
                services=services,
            )
        if n == 2 and scenario == "cancel_commit":
            paused.set()
            await unblock.wait()

    ledger.pause = pause
    check = SpendCheck(
        ledger=ledger,
        user_id=user_id,
        key_id=None,
        read_at=0.0,
        account_quota_usd=quota,
        account_spent_usd=0.0,
    )
    monkeypatch.setattr(
        playground,
        "_account_quotas",
        AsyncMock(return_value=(quota, 10.0, None, None, {})),
    )
    monkeypatch.setattr(
        playground,
        "_gate",
        AsyncMock(return_value=(check, None, None)),
    )

    app = FastAPI()
    app.state.services = services
    payload = {
        "model": model_id,
        "messages": [{"role": "user", "content": "hello " * 100}],
        "max_tokens": 500,
    }
    request = _make_post_request(app, payload, path="/internal/playground/chat")
    limiter = concurrency.UserConcurrencyLimiter(
        concurrency.static_limits_provider({"free": 2, "pro": 2, "internal": 1, "admin": 0})
    )

    gen = playground._playground_slot(
        request=request,
        user={"user_id": user_id, "role": "internal", "is_admin": False},
        limiter=limiter,
        op_store=op_store,
        router_exec=services.router,
        concurrency_resolver=_NoExempt(),
        embedding_adapters={},
    )
    minimum, increased = Decimal("0.01"), Decimal("0.117300")

    async def run() -> None:
        try:
            if scenario in {"churn", "over_quota"}:
                with pytest.raises(HTTPException) as exc:
                    await anext(gen)
                assert exc.value.status_code == (503 if scenario == "churn" else 429)
                return
            admission = await anext(gen)
            assert admission is not None
            assert scenario in {"increase", "discount"}
            assert len(backend.rows) == 1
            quoted = concurrency.request_cost_estimate(
                request._body,
                payload,
                [model_id],
                surface="chat",
                router=services.router,
                embedding_adapters={},
                model_view_lookup=resolve_readonly_routing_snapshot(
                    services, services.router
                ).resolve_model,
            )
            active = req_ctx.get().get(req_ctx.SPEND_RESERVATION)
            expected = increased if scenario == "increase" else minimum
            assert active is not None and active.amount == expected
            assert max(Decimal(str(quoted)), minimum) == pytest.approx(
                expected, abs=Decimal("0.000001")
            )
        finally:
            await gen.aclose()
            assert req_ctx.get().get(req_ctx.SPEND_RESERVATION) is None

    task = asyncio.create_task(run())
    try:
        if scenario.startswith("cancel_"):
            await asyncio.wait_for(paused.wait(), 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
        else:
            await asyncio.wait_for(task, 3)
    finally:
        unblock.set()
        backend.settle_gate.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert await ledger.flush(5)

    assert len(set(reservation_ids)) == 1
    if scenario == "churn":
        assert len(held) == concurrency._MAX_ADMISSION_CONVERGENCE_PASSES
        assert held == [minimum] + [increased * i for i in range(1, len(held))]
    elif scenario == "discount":
        assert held == [increased, minimum]
    elif scenario in {"over_quota", "cancel_read"}:
        assert held == [minimum]
    else:
        assert held == [minimum, increased]
    assert backend.rows == {}
    assert backend.counters.get(user_id, 0) == (Decimal("0.05") if scenario == "over_quota" else 0)
    for key in (user_id, concurrency.intake_slot_key(user_id)):
        granted, _, _ = await limiter.try_acquire(key, "internal", False, 1)
        assert granted
        limiter.release(key)


@pytest.mark.asyncio
@pytest.mark.parametrize("disable_source", ["organization", "account"])
async def test_playground_auto_only_reserves_for_the_callers_visible_models(
    monkeypatch: pytest.MonkeyPatch,
    disable_source: str,
) -> None:
    """A disabled expensive candidate must not use the quota for a second request."""
    services, _db, _op, _rec = make_default_world()
    cheap_started = asyncio.Event()
    cheap_gate = asyncio.Event()
    stream_seq = 0

    async def serve_cheap(
        adapter: Any, messages: Any, params: Any
    ) -> AsyncIterator[dict[str, Any] | str]:
        nonlocal stream_seq
        del adapter, messages, params
        stream_seq += 1
        sequence = stream_seq
        is_first = sequence == 1
        yield {
            "id": f"chatcmpl-pg-auto-{sequence}",
            "object": "chat.completion.chunk",
            "created": 1700000000,
            "model": "cheap-a",
            "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": None}],
        }
        if is_first:
            cheap_started.set()
            await cheap_gate.wait()
        yield {
            "id": f"chatcmpl-pg-auto-{sequence}",
            "object": "chat.completion.chunk",
            "created": 1700000000,
            "model": "cheap-a",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
        }
        yield "data: [DONE]\n\n"

    cheap_ep = make_test_route_adapter(
        "cheap-a",
        "r-cheap",
        15361,
        pricing={"prompt": "1.0", "completion": "2.0"},
        on_stream=serve_cheap,
    )
    expensive_ep = make_test_route_adapter(
        "expensive-b",
        "r-expensive",
        15362,
        pricing={"prompt": "200.0", "completion": "400.0"},
    )
    services.live_routing_table.publish(
        build_test_model_bundle(services, "cheap-a", [(cheap_ep, 1.0)], revision=1),
        services=services,
    )
    services.live_routing_table.publish(
        build_test_model_bundle(services, "expensive-b", [(expensive_ep, 1.0)], revision=1),
        services=services,
    )
    auto_doc = {
        "auto": {
            "default_profile": "balanced",
            "profiles": {
                "balanced": {
                    "candidates": [
                        {"model": "cheap-a"},
                        {"model": "expensive-b"},
                    ]
                }
            },
        }
    }
    services.auto_mode = auto_mode_from_readonly_snapshot(
        auto_doc,
        build_readonly_routing_snapshot(services.live_routing_table),
    )
    assert services.auto_mode is not None
    monkeypatch.setattr(auto_mode_mod, "auto_mode_enabled", AsyncMock(return_value=True))

    user_id = f"u-pg-auto-{disable_source}"
    pref_calls = 0
    org_calls = 0
    quota_calls = 0

    class _PlaygroundAutoStore:
        async def get_user_preferences(self, uid: str) -> dict[str, Any]:
            nonlocal pref_calls
            del uid
            pref_calls += 1
            if disable_source == "account":
                return {"disabled_models": ["expensive-b"]}
            return {}

        async def get_organization_membership(self, uid: str) -> dict[str, Any] | None:
            nonlocal org_calls
            del uid
            org_calls += 1
            if disable_source == "organization":
                return {
                    "organization_id": "org-pg-auto",
                    "role": "member",
                    "account_role": "internal",
                    "disabled_models": ["expensive-b"],
                }
            return None

        async def get_quota_context_for_user(self, uid: str) -> list[dict[str, Any]]:
            nonlocal quota_calls
            del uid
            quota_calls += 1
            return [{"quota_daily_cost_usd": 0.15, "quota_monthly_cost_usd": None}]

        async def get_account_quota(self, uid: str) -> dict[str, Any] | None:
            del uid
            return None

        async def get_user_cost_today(self, uid: str) -> float:
            del uid
            return 0.0

        async def increment_user_cost(
            self,
            uid: str,
            cost: float,
            *,
            day: str,
            api_key_id: int | None = None,
            requests: int = 1,
            **_: Any,
        ) -> None:
            del uid, cost, day, api_key_id, requests

    store = _PlaygroundAutoStore()
    limiter = concurrency.UserConcurrencyLimiter(
        concurrency.static_limits_provider({"free": 2, "pro": 2, "internal": 4, "admin": 0})
    )
    services.operational_store = store
    services.user_concurrency_limiter = limiter
    services.cost_tracker = CostTracker(op_store=store, pricing=services.pricing_lookup)

    app = FastAPI()
    install_exception_handlers(app)
    app.include_router(playground.router)
    app.state.services = services

    active_user: dict[str, Any] = {"user_id": "u-pro-denied", "role": "pro", "is_admin": False}
    app.dependency_overrides[get_current_user] = lambda: active_user

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Role check runs first: a pro user is refused 403 before disabled_models or quota.
            denied = await client.post(
                "/internal/playground/chat",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "hi"}],
                    "max_tokens": 64,
                },
            )
            assert denied.status_code == 403
            assert denied.json()["detail"] == "Requires role 'internal' or higher."
            assert (pref_calls, org_calls, quota_calls) == (0, 0, 0)
            assert all(slot.in_use == 0 for slot in limiter._slots.values())

            # 2. Internal user calls Auto: disabled expensive-b must not inflate the reservation.
            active_user = {"user_id": user_id, "role": "internal", "is_admin": False}
            first_task = asyncio.create_task(
                client.post(
                    "/internal/playground/chat",
                    json={
                        "model": "auto",
                        "messages": [{"role": "user", "content": "hello " * 100}],
                        "max_tokens": 500,
                    },
                )
            )
            try:
                await asyncio.wait_for(cheap_started.wait(), timeout=4.0)
                # FastAPI caches _require_internal per request across admission and handler.
                assert pref_calls == 1
                assert org_calls == 1
                assert quota_calls == 1
                assert expensive_ep.stream_calls == 0 and expensive_ep.chat_calls == 0

                ledger = ledger_for(store)
                amount, count = ledger._reserved_users[user_id]
                assert count == 1

                # With the expensive model excluded, the first request leaves enough
                # headroom for this same account to send another one.
                second = await client.post(
                    "/internal/playground/chat",
                    json={
                        "model": "cheap-a",
                        "messages": [{"role": "user", "content": "hi"}],
                        "max_tokens": 64,
                    },
                )
                assert second.status_code == 200, (amount, second.text)
                assert float(amount) == pytest.approx(0.01, abs=1e-6)
            finally:
                cheap_gate.set()
                await asyncio.wait_for(first_task, timeout=4.0)

            first = first_task.result()
            assert first.status_code == 200, first.text
            assert cheap_ep.stream_calls == 2
            for delivered in (first, second):
                assert delivered.text.count("data: [DONE]") == 1
                assert '"error"' not in delivered.text

        assert await ledger_for(store).flush()
        assert user_id not in ledger_for(store)._reserved_users
        assert all(slot.in_use == 0 for slot in limiter._slots.values())
        assert expensive_ep.stream_calls == 0 and expensive_ep.chat_calls == 0
    finally:
        cheap_gate.set()
        if services.completions_logger is not None:
            await services.completions_logger.stop()
        await services.live_routing_table.await_drain_tasks()


@pytest.mark.asyncio
async def test_playground_skips_quota_lookup_when_full() -> None:
    """A busy quota store cannot change a concurrency rejection from 429 to 503."""
    services, _db, _op, _rec = make_default_world()
    open_ep = make_test_route_adapter("open-model", "r-open", 15363)
    services.live_routing_table.publish(
        build_test_model_bundle(services, "open-model", [(open_ep, 1.0)], revision=1),
        services=services,
    )

    busy_quota = AsyncMock(side_effect=DatabaseBusyError("quota pool saturated"))
    busy_store = SimpleNamespace(
        get_user_preferences=AsyncMock(return_value={}),
        get_organization_membership=AsyncMock(return_value=None),
        get_quota_context_for_user=busy_quota,
        get_account_quota=AsyncMock(return_value=None),
        get_user_cost_today=AsyncMock(return_value=0.0),
    )
    user_id = "u-pg-slot-full"
    limiter = concurrency.UserConcurrencyLimiter(
        concurrency.static_limits_provider({"free": 1, "pro": 1, "internal": 1, "admin": 0})
    )
    services.operational_store = busy_store
    services.user_concurrency_limiter = limiter
    services.model_concurrency_resolver = _NoExempt()

    app = FastAPI()
    install_exception_handlers(app)
    app.include_router(playground.router)
    app.state.services = services
    app.dependency_overrides[get_current_user] = lambda: {
        "user_id": user_id,
        "role": "internal",
        "is_admin": False,
    }

    granted, _limit, _label = await limiter.try_acquire(user_id, "internal", False, None)
    assert granted is True
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/internal/playground/chat",
                json={
                    "model": "open-model",
                    "messages": [{"role": "user", "content": "hi"}],
                    "max_tokens": 64,
                },
            )
        assert resp.status_code == 429, resp.text
        assert resp.json()["detail"] == "Too many concurrent requests (limit: 1)."
        assert busy_quota.await_count == 0
    finally:
        limiter.release(user_id)
        if services.completions_logger is not None:
            await services.completions_logger.stop()
        await services.live_routing_table.await_drain_tasks()
    assert all(slot.in_use == 0 for slot in limiter._slots.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_while_loading", [False, True])
async def test_playground_rechecks_price_after_loading_quota(cancel_while_loading: bool) -> None:
    """Load quota once even if a price change restarts admission."""
    services, _db, _op, _rec = make_default_world()
    model_id = "pg-lazy-reprice"
    ep_v1 = make_test_route_adapter(
        model_id, "r1", 15364, pricing={"prompt": "1.0", "completion": "2.0"}
    )
    ep_v2 = make_test_route_adapter(
        model_id, "r2", 15365, pricing={"prompt": "100.0", "completion": "200.0"}
    )
    services.live_routing_table.publish(
        build_test_model_bundle(services, model_id, [(ep_v1, 1.0)], revision=1),
        services=services,
    )
    quota_prep_calls = 0
    entered = asyncio.Event()
    resume = asyncio.Event()

    class _RepricingQuotaStore:
        async def get_quota_context_for_user(self, uid: str) -> list[dict[str, Any]]:
            nonlocal quota_prep_calls
            del uid
            quota_prep_calls += 1
            if cancel_while_loading:
                entered.set()
                await resume.wait()
            services.live_routing_table.publish(
                build_test_model_bundle(services, model_id, [(ep_v2, 1.0)], revision=2),
                services=services,
            )
            return [{"quota_daily_cost_usd": 1.0, "quota_monthly_cost_usd": None}]

        async def get_account_quota(self, uid: str) -> dict[str, Any] | None:
            del uid
            return None

        async def get_user_cost_today(self, uid: str) -> float:
            del uid
            return 0.0

        async def increment_user_cost(self, *_args: Any, **_kwargs: Any) -> None:
            return None

    store = _RepricingQuotaStore()
    limiter = concurrency.UserConcurrencyLimiter(
        concurrency.static_limits_provider({"free": 1, "pro": 1, "internal": 1, "admin": 0})
    )
    app = FastAPI()
    app.state.services = services
    payload = {
        "model": model_id,
        "messages": [{"role": "user", "content": "hello " * 100}],
        "max_tokens": 500,
    }
    req = _make_post_request(app, payload, path="/internal/playground/chat")
    user = "u-pg-lazy-reprice"
    gen = playground._playground_slot(
        request=req,
        user={"user_id": user, "role": "internal", "is_admin": False},
        limiter=limiter,
        op_store=store,
        router_exec=services.router,
        concurrency_resolver=_NoExempt(),
        embedding_adapters={},
    )

    async def run() -> None:
        try:
            admission = await gen.__anext__()
            assert admission is not None
            reserved, count = ledger_for(store)._reserved_users[user]
            assert count == 1
            expected_v2 = concurrency.request_cost_estimate(
                req._body,
                payload,
                [model_id],
                surface="chat",
                router=services.router,
                embedding_adapters={},
                model_view_lookup=resolve_readonly_routing_snapshot(
                    services, services.router
                ).resolve_model,
            )
            assert float(expected_v2) == pytest.approx(0.1173, abs=1e-6)
            assert float(reserved) == pytest.approx(float(expected_v2), abs=1e-6)
        finally:
            await gen.aclose()
            assert req_ctx.get().get(req_ctx.SPEND_RESERVATION) is None

    task = asyncio.create_task(run())
    try:
        if cancel_while_loading:
            await asyncio.wait_for(entered.wait(), 3)
            assert limiter._slots[user].in_use == 1
            assert user not in ledger_for(store)._reserved_users
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
        else:
            await asyncio.wait_for(task, 3)
        assert quota_prep_calls == 1
    finally:
        resume.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if services.completions_logger is not None:
            await services.completions_logger.stop()
        await services.live_routing_table.await_drain_tasks()
    assert user not in ledger_for(store)._reserved_users
    assert all(slot.in_use == 0 for slot in limiter._slots.values())
