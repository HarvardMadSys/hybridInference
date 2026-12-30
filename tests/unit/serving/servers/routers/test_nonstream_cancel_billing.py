"""A non-streaming request cut off before it answered is billed for what it sent (H15).

``TimeoutMiddleware`` cancels a request at the gateway's deadline (120 s by
default) and answers 504, while the upstream -- whose own timeout is 600 s --
goes on with the request. A stream cut off that way has long been billed for
what it used; a non-streaming request was neither billed nor logged. Now it is
billed by an estimate of its prompt once it left the gateway (the outbound
limiter's ``report_sent``), and logged as 504, or as 499 when the client left.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.model_router_registry import ModelRouterRegistry
from routing.routers import FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.adapters.dispatch_watch import report_sent
from serving.batch.dispatch import dispatch_item
from serving.servers.auth import verify_api_key
from serving.servers.deps import AppServices
from serving.servers.embedding_fallback import FallbackEmbeddingAdapter
from serving.servers.middleware.timeout import TimeoutMiddleware
from serving.servers.routers import completions, responses
from serving.servers.routers.completions_cost import CostTracker, PricingLookup
from serving.spend_ledger import ledger_for
from serving.storage.utils import calculate_cost
from serving.utils.tokens import estimate_text_tokens
from tests.fixtures.batch_targets import EMBED, _owner, _setup
from tests.fixtures.cost_increments import written_costs
from tests.fixtures.embeddings_app import _build_app, _CapturingLogger, _CapturingOpStore
from tests.fixtures.server_app import ANTHROPIC_TEST_API_KEY

pytestmark = pytest.mark.asyncio

PRICING = {"prompt": "2.8", "completion": "6.4"}
PROMPT = "lorem ipsum dolor sit amet " * 4_000


class _SlowUpstream(BaseAdapter):
    """Takes the request, and answers long after any deadline.

    ``first`` is a reply given at once, before the call that hangs.
    ``sends=False`` hangs before the request leaves the gateway: a slot wait,
    say, which never reports the request sent.
    """

    def __init__(self, *, sends: bool = True, first: dict[str, Any] | None = None) -> None:
        super().__init__(
            ModelConfig(
                id="m",
                name="m",
                provider="test",
                endpoint_id="m:test",
                base_url="http://localhost:9999/v1",
                context_length=400_000,
                max_output_length=131_072,
                pricing=dict(PRICING),
            )
        )
        self.sends = sends
        self.first = first
        self.calls = 0
        self.sent = asyncio.Event()

    async def chat_completion(self, messages: list[dict[str, Any]], **params: Any) -> dict:
        self.calls += 1
        if self.first is not None and self.calls == 1:
            return self.first
        if self.sends:
            # What the outbound limiter reports as it gives the request its slot.
            report_sent()
            self.sent.set()
        await asyncio.sleep(30)
        raise AssertionError("unreachable")

    async def stream_chat_completion(self, messages, **params):  # pragma: no cover
        raise AssertionError("not streamed")
        yield


def _chat_app(
    upstream: _SlowUpstream, log_store: Any, *, timeout_s: float = 0.3
) -> tuple[FastAPI, AsyncMock, CostTracker]:
    table = FixedRouter()
    table.register_route("m", [(upstream, 1.0)])
    registry = ModelRouterRegistry({"m": {"router": "fixed"}}, shared_fixed_router=table)
    pricing = PricingLookup(router=table)
    store = AsyncMock()
    tracker = CostTracker(op_store=store, pricing=pricing)
    app = FastAPI()
    app.include_router(completions.router)
    app.add_middleware(TimeoutMiddleware, timeout_s=timeout_s, stream_timeout_s=60)
    app.state.services = AppServices(
        router=table,
        model_router_registry=registry,
        log_store=log_store,
        pricing_lookup=pricing,
        cost_tracker=tracker,
    )
    app.dependency_overrides[verify_api_key] = lambda: {
        "user_id": "u",
        "role": "internal",
        "authenticated": True,
    }
    return app, store, tracker


def _chat(**extra: Any) -> dict[str, Any]:
    return {"model": "m", "messages": [{"role": "user", "content": PROMPT}], **extra}


async def _logged_row(log_store: Any) -> dict[str, Any]:
    for _ in range(300):
        if log_store.log_request.await_count:
            return log_store.log_request.await_args.kwargs
        await asyncio.sleep(0.01)
    raise AssertionError("no request log row was written")


#: The counters keep six places of a dollar, half a unit of the last away at most.
_COUNTED_TO = 5.1e-7


async def _charged(store: AsyncMock, tasks: set[asyncio.Task[Any]]) -> float | None:
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    await asyncio.sleep(0.01)
    if not store.increment_user_costs.await_count:
        return None
    return float(written_costs(store)[-1].cost_usd)


async def test_a_request_cut_off_before_it_was_sent_is_logged_but_not_billed(
    monkeypatch, mock_log_store
):
    """Before the upstream was asked, there is nothing it charged for."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    upstream = _SlowUpstream(sends=False)
    app, store, tracker = _chat_app(upstream, mock_log_store)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        response = await client.post("/v1/chat/completions", json=_chat())

    assert response.status_code == 504
    row = await _logged_row(mock_log_store)
    assert (row["status_code"], row["usage"], row["pricing"]) == (504, None, None)
    assert await _charged(store, tracker._background_tasks) is None


async def test_a_reply_already_given_is_billed_with_the_retry_cut_off(monkeypatch, mock_log_store):
    """A structured-output retry in flight: the first reply as reported, the retry by estimate."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    first = {
        "id": "first",
        "object": "chat.completion",
        "created": 1,
        "model": "m",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": "prose, not JSON"},
            }
        ],
        "usage": {"prompt_tokens": 1_000, "completion_tokens": 50, "total_tokens": 1_050},
    }
    upstream = _SlowUpstream(first=first)
    app, store, tracker = _chat_app(upstream, mock_log_store)
    body = _chat(response_format={"type": "json_object"})

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        response = await client.post("/v1/chat/completions", json=body)

    assert response.status_code == 504
    assert upstream.calls == 2
    row = await _logged_row(mock_log_store)
    assert row["usage"]["completion_tokens"] == 50
    assert row["usage"]["prompt_tokens"] > 1_000 + 10_000
    charged = await _charged(store, tracker._background_tasks)
    assert charged == pytest.approx(calculate_cost(row["usage"], row["pricing"]), abs=_COUNTED_TO)


async def test_a_client_that_leaves_after_dispatch_is_billed_and_logged_as_499(
    monkeypatch, mock_log_store
):
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    upstream = _SlowUpstream()
    app, store, tracker = _chat_app(upstream, mock_log_store, timeout_s=60)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        pending = asyncio.create_task(client.post("/v1/chat/completions", json=_chat()))
        await asyncio.wait_for(upstream.sent.wait(), 3)
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)

    row = await _logged_row(mock_log_store)
    assert row["status_code"] == 499
    assert row["metadata"]["terminal_state"] == "client_disconnect"
    assert await _charged(store, tracker._background_tasks) == pytest.approx(
        calculate_cost(row["usage"], row["pricing"]), abs=_COUNTED_TO
    )


async def test_a_request_cut_off_is_billed_for_its_tool_calls(monkeypatch, mock_log_store):
    """A tool call's arguments are input as the messages' text is."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    app, store, tracker = _chat_app(_SlowUpstream(), mock_log_store)
    call = {"id": "c1", "type": "function", "function": {"name": "edit", "arguments": PROMPT}}
    messages = [
        {"role": "user", "content": "Shorten the notes."},
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
    ]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        response = await client.post("/v1/chat/completions", json=_chat(messages=messages))

    assert response.status_code == 504
    row = await _logged_row(mock_log_store)
    assert row["usage"]["prompt_tokens"] == pytest.approx(estimate_text_tokens(PROMPT), rel=0.05)
    assert await _charged(store, tracker._background_tasks) == pytest.approx(
        calculate_cost(row["usage"], row["pricing"]), abs=_COUNTED_TO
    )


async def test_a_request_cut_off_pays_for_its_tool_definitions_as_written(
    monkeypatch, mock_log_store
):
    """Not for the escapes of a description outside ASCII, which no upstream reads."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    app, _store, _tracker = _chat_app(_SlowUpstream(), mock_log_store)
    function = {"name": "weather", "description": "查询一个城市的天气预报。" * 100}
    tools = [{"type": "function", "function": function}]
    messages = [{"role": "user", "content": "hi"}]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        await client.post("/v1/chat/completions", json=_chat(messages=messages, tools=tools))

    row = await _logged_row(mock_log_store)
    as_written = estimate_text_tokens(json.dumps(tools, ensure_ascii=False))
    assert row["usage"]["prompt_tokens"] == pytest.approx(as_written, rel=0.05)


async def test_a_responses_request_the_deadline_cuts_off_after_dispatch_is_billed(
    monkeypatch, mock_log_store
):
    """The Responses API delegates to the chat execution, and is billed the same way."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    upstream = _SlowUpstream()
    app, store, tracker = _chat_app(upstream, mock_log_store)
    app.include_router(responses.router)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        response = await client.post(
            "/v1/responses", json={"model": "m", "input": PROMPT, "store": False}
        )

    assert response.status_code == 504
    row = await _logged_row(mock_log_store)
    assert (row["status_code"], row["metadata"]["terminal_state"]) == (504, "request_timeout")
    charged = await _charged(store, tracker._background_tasks)
    assert charged
    assert charged == pytest.approx(calculate_cost(row["usage"], row["pricing"]), abs=_COUNTED_TO)


async def test_a_batch_attempt_cut_off_at_its_deadline_is_left_to_the_batch_worker():
    """The batch worker settles its own abandoned attempts; nothing is billed here."""
    upstream = _SlowUpstream()
    router = FixedRouter()
    router.register_route("m", [(upstream, 1.0)])
    log_store = MagicMock()
    log_store.log_request = AsyncMock()
    op_store = MagicMock()
    op_store.increment_user_costs = AsyncMock()
    services = AppServices(router=router, log_store=log_store, operational_store=op_store)
    app = FastAPI()
    app.state.services = services

    result = await dispatch_item(
        app=app,
        services=services,
        user_ctx={
            "user_id": "owner-1",
            "role": "internal",
            "authenticated": True,
            "is_admin": False,
            "disabled_models": [],
            "max_concurrent_requests": None,
            "auth_key_hash": "owner-key-hash",
        },
        body=_chat(),
        batch_id="batch-t",
        target="chat",
        timeout_s=0.3,
    )

    assert result.status_code == 504
    assert result.cost_status == "unknown"
    await asyncio.sleep(0.05)
    op_store.increment_user_costs.assert_not_awaited()
    log_store.log_request.assert_not_awaited()


async def test_a_messages_request_the_deadline_cuts_off_after_dispatch_is_billed_and_logged(
    anthropic_test_app, anthropic_compat_router, mock_operational_store, mock_log_store, monkeypatch
):
    adapter = anthropic_compat_router.routes["glm-4.7"].adapters[0][0]

    async def _slow_messages(body: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        report_sent()
        await asyncio.sleep(30)
        raise AssertionError("unreachable")

    monkeypatch.setattr(adapter, "messages", _slow_messages)
    anthropic_test_app.add_middleware(TimeoutMiddleware, timeout_s=0.3, stream_timeout_s=60)
    body = {
        "model": "glm-4.7",
        "max_tokens": 64,
        "system": "You are terse.",
        "messages": [{"role": "user", "content": PROMPT}],
        "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
    }

    async with AsyncClient(
        transport=ASGITransport(app=anthropic_test_app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/v1/messages",
            json=body,
            headers={"Authorization": f"Bearer {ANTHROPIC_TEST_API_KEY}"},
        )

    assert response.status_code == 504
    row = await _logged_row(mock_log_store)
    assert row["status_code"] == 504
    assert row["metadata"]["terminal_state"] == "request_timeout"
    assert row["metadata"]["usage_estimated"] is True
    prompt_tokens = row["usage"]["prompt_tokens"]
    assert prompt_tokens > 10_000
    assert row["usage"]["completion_tokens"] == 0
    await ledger_for(mock_operational_store).flush()
    charged = await _charged(mock_operational_store, set())
    assert charged == pytest.approx(calculate_cost(row["usage"], row["pricing"]), abs=_COUNTED_TO)
    assert charged == pytest.approx(prompt_tokens * 0.6 / 1_000_000, abs=_COUNTED_TO)


class _SlowEmbedder:
    """An embedding backend that hangs, or fails at once with *error*."""

    def __init__(
        self,
        provider: str = "emb",
        *,
        price: str = "1.0",
        sends: bool = True,
        error: Exception | None = None,
    ) -> None:
        self.config = ModelConfig(
            id="emb-model",
            name="emb-model",
            provider=provider,
            endpoint_id=f"emb-model:{provider}",
            base_url="http://localhost:9999/v1",
            pricing={"prompt": price, "completion": "0"},
        )
        self.sends = sends
        self.error = error
        self.sent = asyncio.Event()

    async def embeddings(self, input_data: Any, **params: Any) -> dict[str, Any]:
        if self.sends:
            report_sent()
            self.sent.set()
        if self.error is not None:
            raise self.error
        await asyncio.sleep(30)
        raise AssertionError("unreachable")


async def _embed_past_the_deadline(
    adapter: Any, payload: Any = PROMPT, **app_options: Any
) -> tuple[_CapturingLogger, list[tuple[str, float]]]:
    logger, store = _CapturingLogger(), _CapturingOpStore()
    app = _build_app(adapter, logger, store, **app_options)
    app.add_middleware(TimeoutMiddleware, timeout_s=0.3, stream_timeout_s=60)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        response = await client.post(
            "/v1/embeddings",
            json={"model": "emb-model", "input": payload},
            headers={"X-Probe": "synthetic"} if app_options else None,
        )
    assert response.status_code == 504
    await ledger_for(store).flush()
    return logger, store.increments


@pytest.mark.parametrize("payload", [PROMPT, ["hello there", "general"]], ids=["long", "list"])
async def test_an_embedding_the_deadline_cuts_off_is_billed_and_logged(payload):
    logger, increments = await _embed_past_the_deadline(_SlowEmbedder(), payload)

    ((_, row),) = logger.calls
    assert (row["status_code"], row["metadata"]["terminal_state"]) == (504, "request_timeout")
    assert row["metadata"]["usage_estimated"] is True
    assert row["metadata"]["endpoint_id"] == "emb-model:emb"
    exact = sum(estimate_text_tokens(t) for t in ([payload] if payload is PROMPT else payload))
    assert row["usage"]["prompt_tokens"] == pytest.approx(exact, rel=0.1)
    ((user, charged),) = increments
    assert user == "user-emb"
    assert charged == pytest.approx(
        row["usage"]["prompt_tokens"] * 1.0 / 1_000_000, abs=_COUNTED_TO
    )
    assert charged == pytest.approx(calculate_cost(row["usage"], row["pricing"]), abs=_COUNTED_TO)


async def test_an_embedding_cut_off_before_it_was_sent_is_logged_but_not_billed():
    logger, increments = await _embed_past_the_deadline(_SlowEmbedder(sends=False))

    ((_, row),) = logger.calls
    assert (row["status_code"], row["usage"]) == (504, None)
    assert "usage_estimated" not in row["metadata"]
    assert increments == []


async def test_a_cut_off_embedding_is_priced_at_the_fallback_in_flight():
    chain = FallbackEmbeddingAdapter(
        [
            _SlowEmbedder("down", price="9", error=RuntimeError("down")),
            _SlowEmbedder("up", price="2"),
        ]
    )
    logger, increments = await _embed_past_the_deadline(chain)

    ((_, row),) = logger.calls
    assert (row["provider"], row["metadata"]["endpoint_id"]) == ("up", "emb-model:up")
    ((_, charged),) = increments
    assert charged == pytest.approx(row["usage"]["prompt_tokens"] * 2 / 1_000_000, abs=_COUNTED_TO)


async def test_a_cut_off_embedding_probe_is_billed_but_its_row_stays_suppressed():
    logger, increments = await _embed_past_the_deadline(_SlowEmbedder(), log_synthetic_probes=False)

    assert logger.calls == []
    assert len(increments) == 1


async def test_an_embedding_whose_client_left_is_billed_and_logged_as_499():
    embedder, logger, store = _SlowEmbedder(), _CapturingLogger(), _CapturingOpStore()
    app = _build_app(embedder, logger, store)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        task = asyncio.create_task(
            client.post("/v1/embeddings", json={"model": "emb-model", "input": "hello"})
        )
        await embedder.sent.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await ledger_for(store).flush()

    ((_, row),) = logger.calls
    assert (row["status_code"], row["metadata"]["terminal_state"]) == (499, "client_disconnect")
    assert len(store.increments) == 1


async def test_a_batch_embedding_cut_off_at_its_deadline_is_left_to_the_batch_worker():
    app, services, _, embedder = _setup()
    embedder.embeddings = _SlowEmbedder().embeddings

    result = await dispatch_item(
        app=app,
        services=services,
        user_ctx=_owner(),
        body={"model": EMBED, "input": "hello"},
        batch_id="batch-t",
        target="embeddings",
        timeout_s=0.3,
    )

    assert (result.status_code, result.cost_status) == (504, "unknown")
    await asyncio.sleep(0.05)
    services.operational_store.increment_user_costs.assert_not_awaited()
    services.log_store.log_request.assert_not_awaited()
