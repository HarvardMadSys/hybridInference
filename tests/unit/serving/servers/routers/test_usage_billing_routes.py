"""Each OpenAI-compatible surface returns the request's charge and the caller's quota.

Through the real handlers, cost tracker and spend ledger, with a stand-in
upstream: the ``usage`` block a client receives states what the request was
charged -- the amount the spend ledger records against the caller -- and the
caller's tightest limit after it, on Chat Completions (plain and streamed), the
Responses API (plain and streamed) and embeddings.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.observability.tracked_tasks import _TRACKED_TASKS
from serving.servers.auth import verify_api_key
from serving.servers.concurrency import enforce_user_concurrency
from serving.servers.deps import AppServices
from serving.servers.middleware.error import install_error_handlers
from serving.servers.routers import completions, responses
from serving.spend_ledger import SPEND_CHECK_KEY, SpendCheck, ledger_for
from tests.fixtures.embeddings_app import (
    _build_app,
    _CapturingLogger,
    _CapturingOpStore,
    _FakeAdapter,
    _ok_response,
    _post,
)

pytestmark = pytest.mark.asyncio

MODEL = "billed-model"
# $1 per million prompt tokens and $2 per million completion tokens: 1,000
# prompt and 500 completion tokens cost $0.002.
PRICING = {"prompt": "1.00", "completion": "2.00"}
USAGE = {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500}
COST = 0.002

#: What an upstream's own billing may put in its usage block (OpenRouter's,
#: another gateway's): never passed on.
UPSTREAM_ACCOUNTING = {
    "cost": 0.75,
    "cost_details": {"upstream_inference_cost": 0.5},
    "is_byok": False,
    "cost_usd": 0.75,
    "quota": {"scope": "account", "remaining_usd": 123.0},
}


def _check(ledger: Any = None) -> SpendCheck:
    """The gate's reading: $2.50 of a $10 daily quota spent."""
    return SpendCheck(
        ledger=ledger,
        user_id="user-1",
        key_id=None,
        read_at=time.monotonic(),
        account_quota_usd=10.0,
        account_spent_usd=2.5,
    )


def _assert_quota(quota: dict[str, Any], cost: float) -> None:
    """*quota* is the daily account quota of :func:`_check` once *cost* is counted."""
    spent = round(2.5 + cost, 6)
    assert {name: value for name, value in quota.items() if name != "reset_at"} == {
        "scope": "account",
        "window": "day",
        "quota_usd": 10.0,
        "spent_usd": spent,
        "remaining_usd": round(10.0 - spent, 6),
    }
    # The next UTC midnight, within a day of now.
    reset_at = datetime.fromisoformat(quota["reset_at"])
    assert (reset_at.hour, reset_at.minute, reset_at.second) == (0, 0, 0)
    assert reset_at.utcoffset() == timedelta(0)
    assert timedelta(0) < reset_at - datetime.now(UTC) <= timedelta(days=1)


class _BilledUpstream(BaseAdapter):
    """Answers with fixed usage, adding *extra* to its usage block."""

    def __init__(
        self, extra: dict[str, Any] | None = None, pricing: dict[str, str] | None = None
    ) -> None:
        super().__init__(
            ModelConfig(
                id=MODEL,
                name=MODEL,
                provider="upstream",
                base_url="https://upstream.test",
                pricing=pricing or PRICING,
            )
        )
        self.extra = extra or {}

    async def chat_completion(self, messages: list[dict[str, Any]], **params: Any) -> Any:
        return {
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "created": 1,
            "model": MODEL,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "answer"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {**USAGE, **self.extra},
        }

    async def stream_chat_completion(self, messages: list[dict[str, Any]], **params: Any) -> Any:
        yield self.format_stream_chunk(model=MODEL, content="answer")
        final = {
            "id": "chatcmpl-1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": MODEL,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {**USAGE, **self.extra},
            "_routing": {
                "provider": "upstream",
                "base_url": "https://upstream.test",
                "endpoint_id": f"{MODEL}:upstream",
            },
        }
        yield f"data: {json.dumps(final)}\n\n"
        yield "data: [DONE]\n\n"


def _op_store() -> MagicMock:
    store = MagicMock()
    store.increment_user_cost = AsyncMock()
    return store


@pytest.fixture
async def chat_app():
    """Build chat apps; once the test is over, let their request-log writes finish."""
    apps: list[FastAPI] = []

    def build(
        upstream: _BilledUpstream, op_store: MagicMock, *, check: bool = True, live: bool = False
    ) -> FastAPI:
        app = _chat_app(upstream, op_store, check=check, live=live)
        apps.append(app)
        return app

    yield build
    for app in apps:
        logger = getattr(app.state.services, "completions_logger", None)
        if logger is not None:
            await logger.stop()
    await asyncio.gather(*list(_TRACKED_TASKS))


def _chat_app(
    upstream: _BilledUpstream, op_store: MagicMock, *, check: bool = True, live: bool = False
) -> FastAPI:
    """An app whose gate reads $2.50 spent; with *live*, a new reading per request on its ledger."""
    router = FixedRouter()
    router.register_route(MODEL, [(upstream, 1.0)])
    log_store = MagicMock()
    log_store.log_request = AsyncMock()
    app = FastAPI()
    app.state.services = AppServices(router=router, log_store=log_store, operational_store=op_store)

    context: dict[str, Any] = {"user_id": "user-1", "role": "internal", "authenticated": True}
    if check:
        context[SPEND_CHECK_KEY] = _check()

    async def fake_verify() -> dict[str, Any]:
        if live:
            # As the real gate: read for each request, on the store's ledger.
            return {**context, SPEND_CHECK_KEY: _check(ledger_for(op_store))}
        return dict(context)

    app.dependency_overrides[verify_api_key] = fake_verify
    app.dependency_overrides[enforce_user_concurrency] = lambda: None
    install_error_handlers(app)
    app.include_router(completions.router)
    app.include_router(responses.router)
    return app


async def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _recorded_charge(op_store: MagicMock) -> float:
    """The amount the spend ledger wrote to the caller's counters."""
    for _ in range(200):
        if op_store.increment_user_cost.await_count:
            return op_store.increment_user_cost.await_args.args[1]
        await asyncio.sleep(0.005)
    raise AssertionError("the request was never charged")


def _sse_payloads(text: str) -> list[dict[str, Any]]:
    payloads = []
    for line in text.splitlines():
        if line.startswith("data: ") and line != "data: [DONE]":
            payloads.append(json.loads(line[len("data: ") :]))
    return payloads


# -- Chat Completions ---------------------------------------------------------------


async def test_a_chat_completion_states_its_charge_and_the_quota_after_it(chat_app):
    op_store = _op_store()
    async with await _client(chat_app(_BilledUpstream(), op_store)) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}]},
        )

    assert response.status_code == 200
    usage = response.json()["usage"]
    assert usage["cost_usd"] == COST
    assert usage["cost_usd"] == pytest.approx(await _recorded_charge(op_store))
    _assert_quota(usage["quota"], COST)
    # The token counts come first, as they always have.
    assert list(usage)[:3] == ["prompt_tokens", "completion_tokens", "total_tokens"]


async def test_a_streamed_chat_completion_states_them_in_its_usage_chunk(chat_app):
    op_store = _op_store()
    async with await _client(chat_app(_BilledUpstream(), op_store)) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": MODEL,
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
        )

    assert response.status_code == 200
    usages = [chunk["usage"] for chunk in _sse_payloads(response.text) if "usage" in chunk]
    assert len(usages) == 1
    usage = usages[0]
    # Stated before the stream is charged at its end, and the same amount.
    assert usage["cost_usd"] == COST
    assert usage["cost_usd"] == pytest.approx(await _recorded_charge(op_store))
    _assert_quota(usage["quota"], COST)


@pytest.mark.parametrize("stream", [False, True])
async def test_an_upstreams_own_accounting_never_reaches_the_client(chat_app, stream):
    op_store = _op_store()
    upstream = _BilledUpstream(extra=UPSTREAM_ACCOUNTING)
    async with await _client(chat_app(upstream, op_store)) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": MODEL,
                "messages": [{"role": "user", "content": "hi"}],
                "stream": stream,
            },
        )

    assert response.status_code == 200
    if stream:
        usage = next(c["usage"] for c in _sse_payloads(response.text) if "usage" in c)
    else:
        usage = response.json()["usage"]
    assert usage["cost_usd"] == COST
    _assert_quota(usage["quota"], COST)
    assert not {"cost", "cost_details", "is_byok", "currency"} & set(usage)


async def test_without_a_quota_gate_only_the_charge_is_stated(chat_app):
    op_store = _op_store()
    async with await _client(chat_app(_BilledUpstream(), op_store, check=False)) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}]},
        )

    usage = response.json()["usage"]
    assert usage["cost_usd"] == COST
    assert "quota" not in usage


# -- the Responses API ----------------------------------------------------------------


async def test_a_response_states_its_charge_and_the_quota_after_it(chat_app):
    op_store = _op_store()
    async with await _client(chat_app(_BilledUpstream(), op_store)) as client:
        response = await client.post(
            "/v1/responses", json={"model": MODEL, "input": "hi", "store": False}
        )

    assert response.status_code == 200
    usage = response.json()["usage"]
    assert (usage["input_tokens"], usage["output_tokens"]) == (1000, 500)
    assert usage["cost_usd"] == COST
    _assert_quota(usage["quota"], COST)


async def test_a_streamed_response_states_them_when_it_completes(chat_app):
    op_store = _op_store()
    async with await _client(chat_app(_BilledUpstream(), op_store)) as client:
        response = await client.post(
            "/v1/responses",
            json={"model": MODEL, "input": "hi", "store": False, "stream": True},
        )

    assert response.status_code == 200
    completed = [
        event for event in _sse_payloads(response.text) if event["type"] == "response.completed"
    ]
    assert len(completed) == 1
    usage = completed[0]["response"]["usage"]
    assert usage["cost_usd"] == COST
    assert usage["cost_usd"] == pytest.approx(await _recorded_charge(op_store))
    _assert_quota(usage["quota"], COST)


# -- embeddings ---------------------------------------------------------------------


def _embeddings_app(response: dict[str, Any], op_store: _CapturingOpStore) -> FastAPI:
    app = _build_app(_FakeAdapter(response=response), _CapturingLogger(), op_store)
    app.dependency_overrides[verify_api_key] = lambda: {
        "user_id": "user-1",
        "role": "internal",
        "authenticated": True,
        SPEND_CHECK_KEY: _check(),
    }
    return app


async def test_an_embedding_states_its_charge_and_the_quota_after_it():
    op_store = _CapturingOpStore()
    # 1,000 prompt tokens at $1 per million.
    response = await _post(
        _embeddings_app(_ok_response(), op_store), {"model": "emb-model", "input": "hi"}
    )

    assert response.status_code == 200
    usage = response.json()["usage"]
    assert usage["cost_usd"] == 0.001
    assert op_store.increments == [("user-1", pytest.approx(0.001))]
    _assert_quota(usage["quota"], 0.001)
    assert list(usage)[:2] == ["prompt_tokens", "total_tokens"]


async def test_an_embedding_upstreams_accounting_neither_fails_nor_reaches_the_client():
    # Not of the gateway's shape: validated as it came, it would be a 500.
    upstream = _ok_response()
    upstream["usage"] = {**upstream["usage"], "quota": 5, "cost": "a lot", "currency": "EUR"}
    op_store = _CapturingOpStore()

    response = await _post(
        _embeddings_app(upstream, op_store), {"model": "emb-model", "input": "hi"}
    )

    assert response.status_code == 200
    usage = response.json()["usage"]
    assert usage["cost_usd"] == 0.001
    assert usage["quota"]["scope"] == "account"
    assert not {"cost", "currency"} & set(usage)


async def test_an_embedding_without_a_quota_gate_states_no_quota_and_no_nulls():
    op_store = _CapturingOpStore()
    app = _build_app(_FakeAdapter(response=_ok_response()), _CapturingLogger(), op_store)

    response = await _post(app, {"model": "emb-model", "input": "hi"})

    assert response.json()["usage"] == {
        "prompt_tokens": 1000,
        "total_tokens": 1000,
        "cost_usd": 0.001,
    }


@pytest.mark.parametrize("stream", [False, True])
async def test_back_to_back_requests_count_the_charge_not_yet_written(chat_app, stream):
    """The caller's next request reads counters its previous cost has not reached yet."""
    op_store = _op_store()
    written = asyncio.Event()

    async def slow_write(*args: Any, **kwargs: Any) -> None:
        await written.wait()

    op_store.increment_user_cost.side_effect = slow_write
    app = chat_app(_BilledUpstream(), op_store, live=True)
    body = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}], "stream": stream}

    async with await _client(app) as client:
        quotas = []
        for _ in range(3):
            response = await client.post("/v1/chat/completions", json=body)
            if stream:
                usage = next(c["usage"] for c in _sse_payloads(response.text) if "usage" in c)
            else:
                usage = response.json()["usage"]
            quotas.append(usage["quota"])

    written.set()
    # Each gate read $2.50, but each request counts the ones before it.
    assert [quota["spent_usd"] for quota in quotas] == [2.502, 2.504, 2.506]
    assert [quota["remaining_usd"] for quota in quotas] == [7.498, 7.496, 7.494]


@pytest.mark.parametrize("stream", [False, True])
async def test_a_cost_beyond_the_per_request_ceiling_is_stated_as_the_ceiling_charged(
    chat_app, monkeypatch, stream
):
    """A malformed price or usage report: the ledger records the ceiling, and so does usage."""
    from serving import spend_ledger

    alerts: list[str] = []
    monkeypatch.setattr(spend_ledger, "_send_alert", lambda send: alerts.append("sent"))
    op_store = _op_store()
    # 1,000 prompt tokens at $2,000,000 per million: $2,000, twice the ceiling.
    upstream = _BilledUpstream(pricing={"prompt": "2000000", "completion": "0"})
    body = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}], "stream": stream}

    async with await _client(chat_app(upstream, op_store)) as client:
        response = await client.post("/v1/chat/completions", json=body)

    if stream:
        usage = next(c["usage"] for c in _sse_payloads(response.text) if "usage" in c)
    else:
        usage = response.json()["usage"]
    assert usage["cost_usd"] == spend_ledger.MAX_REQUEST_COST_USD
    assert await _recorded_charge(op_store) == spend_ledger.MAX_REQUEST_COST_USD
    assert usage["quota"]["remaining_usd"] == 0.0
    assert alerts == ["sent"]
