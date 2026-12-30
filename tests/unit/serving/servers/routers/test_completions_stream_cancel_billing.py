"""A stream the client closes early is billed for what the upstream already did.

``StreamSession._finalize_cancelled`` used to log the 499/504 row and charge
nothing, so a client could take the useful part of an answer, disconnect before
``[DONE]``, and never move its daily cost quota. It now bills the way the
success path and ``/v1/messages`` do: the usage the upstream reported, or else an
estimate of the prompt plus the output produced so far, marked
``usage_estimated``.
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.adapters.dispatch_watch import (
    DECODE_TIME_BOUND,
    HIDDEN_REASONING_RATE_SETTING,
    OUTPUT_CAP_BOUND,
    DispatchRecord,
    report_hidden_reasoning,
    report_sent,
)
from serving.adapters.upstream_limiter import (
    UpstreamConcurrencyLimiter,
    acquire_upstream_slot,
    reset_upstream_limiter,
)
from serving.servers.routers.completions_cost import CostTracker, PricingLookup
from serving.servers.routers.completions_logging import CompletionsLogger
from serving.servers.routers.completions_stream import StreamSession
from serving.servers.routers.routing_info import RoutingInfo
from serving.storage.utils import calculate_cost
from serving.utils import context as req_ctx
from serving.utils.tokens import (
    estimate_prompt_tokens_bounded,
    estimate_text_tokens,
)
from tests.fixtures.cost_increments import written_costs

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from serving.storage.base import CostIncrement

PRICING = {"prompt": "2", "completion": "8"}
MESSAGES = [
    {"role": "system", "content": "You are terse."},
    {"role": "user", "content": "Explain the halting problem in one paragraph."},
]
TOOLS = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]


def _routing_chunk(provider: str = "openai", *, fallback: bool = False) -> dict[str, Any]:
    routing = {
        "provider": provider,
        "base_url": f"https://api.{provider}.example/v1",
        "endpoint_id": f"m:{provider}-api",
        "pricing": PRICING,
    }
    if fallback:
        routing["fallback"] = True
    return {"choices": [], "_routing": routing}


def _delta_chunk(delta: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "m",
        "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
    }


def _usage_chunk(usage: dict[str, int]) -> dict[str, Any]:
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "m",
        "choices": [],
        "usage": usage,
    }


async def _sent_after_routing(chunks: list[Any]) -> AsyncIterator[Any]:
    """Yield *chunks*, reporting the request sent after the router's routing chunk.

    As the adapter does through the outbound limiter, which reports each request
    it lets go (``dispatch_watch.report_sent``). A callable in *chunks* is
    called where it stands instead, as an adapter reports to the dispatch record
    before the frame that follows.
    """
    for chunk in chunks:
        if callable(chunk):
            chunk()
            continue
        yield chunk
        if isinstance(chunk, dict) and "_routing" in chunk:
            report_sent()


class _Clock:
    """The dispatch record's monotonic clock, moved only by the test."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _Harness:
    """A session over a real CostTracker, whose store records every increment."""

    def __init__(
        self,
        *,
        timed_out: bool = False,
        probe: bool = False,
        routes: dict[str, Any] | None = None,
    ) -> None:
        self.op_store = MagicMock()
        self.op_store.increment_user_costs = AsyncMock()
        self.tracker = CostTracker(
            op_store=self.op_store, pricing=PricingLookup(router=MagicMock(routes=routes or {}))
        )
        self.logger = MagicMock(spec=CompletionsLogger)
        self.session = StreamSession(
            routing=RoutingInfo(request_id="rid", model="m"),
            model="m",
            messages=MESSAGES,
            params={"stream": True, "tools": TOOLS},
            request_id="rid",
            start_time=time.time(),
            request_headers={},
            metadata={"api_key_id": 41},
            user_id="user-1",
            is_synthetic_probe=probe,
            suppress_synthetic_logging=probe,
            log_store=MagicMock(),
            active_router=MagicMock(),
            cost_tracker=self.tracker,
            completions_logger=self.logger,
            pricing_lookup=self.tracker._pricing,
            get_adapter_config_for_provider=lambda _p, _b: None,
            timeout_fired_probe=lambda: timed_out,
        )
        # How long the upstream ran, for a floor on hidden reasoning: as long as
        # the test says.
        self.clock = _Clock()
        self.session._dispatch = DispatchRecord(clock=self.clock)

    async def run_then_cancel(self, chunks: list[Any]) -> None:
        """Feed *chunks*, then cancel the response task while the stream waits for more."""
        arrived = asyncio.Event()

        async def _upstream() -> AsyncIterator[Any]:
            async for chunk in _sent_after_routing(chunks):
                yield chunk
            arrived.set()
            await asyncio.sleep(30)

        async def _respond() -> None:
            async for _frame in self.session.stream(_upstream()):
                pass

        response_task = asyncio.ensure_future(_respond())
        await arrived.wait()
        # Let the session take in everything the reader queued.
        for _ in range(20):
            await asyncio.sleep(0)
        response_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await response_task

    async def run_then_close(self, chunks: list[Any], last_text: str) -> None:
        """Feed *chunks*, then close the stream once *last_text* reached the client."""

        async def _upstream() -> AsyncIterator[Any]:
            async for chunk in _sent_after_routing(chunks):
                yield chunk
            await asyncio.sleep(30)

        gen = self.session.stream(_upstream())
        while True:
            frame = await gen.__anext__()
            rendered = json.dumps(frame) if isinstance(frame, dict) else frame
            if last_text in rendered:
                break
        await gen.aclose()

    async def charged(self) -> list[CostIncrement]:
        for task in list(self.tracker._background_tasks):
            await task
        return written_costs(self.op_store)

    def row(self) -> dict[str, Any]:
        self.logger.schedule_log.assert_called_once()
        return self.logger.schedule_log.call_args.args[1]


@pytest.mark.asyncio
async def test_a_cut_off_stream_pays_for_its_tool_definitions_as_written():
    """Not for the escapes of a description outside ASCII, which no upstream reads."""
    function = {"name": "weather", "description": "查询一个城市的天气预报。" * 100}
    tools = [{"type": "function", "function": function}]
    harness = _Harness()
    harness.session._params["tools"] = tools

    await harness.run_then_cancel([_routing_chunk(), _delta_chunk({"content": "The"})])

    assert harness.row()["usage"]["prompt_tokens"] == estimate_prompt_tokens_bounded(
        MESSAGES, extra_texts=(json.dumps(tools, ensure_ascii=False),)
    )


@pytest.mark.asyncio
async def test_disconnect_after_reported_usage_bills_the_reported_usage():
    harness = _Harness()
    await harness.run_then_cancel(
        [
            _routing_chunk(),
            _delta_chunk({"content": "The halting problem"}),
            _usage_chunk({"prompt_tokens": 1200, "completion_tokens": 30, "total_tokens": 1230}),
        ]
    )

    expected = calculate_cost({"prompt_tokens": 1200, "completion_tokens": 30}, PRICING)
    charged = await harness.charged()
    assert [(cost.user_id, cost.cost_usd) for cost in charged] == [
        ("user-1", pytest.approx(expected))
    ]
    assert charged[0].api_key_id == 41
    row = harness.row()
    assert row["status_code"] == 499
    assert "usage_estimated" not in row["metadata"]
    assert row["usage"]["prompt_tokens"] == 1200
    assert row["usage"]["completion_tokens"] == 30
    # The row's own cost is computed from the same usage and price: it is the charge.
    assert row["pricing"] == PRICING
    assert calculate_cost(row["usage"], row["pricing"]) == pytest.approx(expected)
    assert row["upstream_cost_usd"] is None


@pytest.mark.asyncio
async def test_a_stream_only_the_context_names_is_billed_as_its_row_says():
    """No ``_routing`` block, the provider in the request context (issue #1826)."""
    config = SimpleNamespace(
        provider="deepseek",
        base_url="https://api.deepseek.example/v1",
        endpoint_id="m:deepseek-api",
        pricing=PRICING,
    )
    route = SimpleNamespace(adapters=[(SimpleNamespace(config=config), 1.0)])
    harness = _Harness(routes={"m": route})
    with req_ctx.push(provider="deepseek"):
        await harness.run_then_cancel([report_sent, _delta_chunk({"content": "partial answer"})])

    row = harness.row()
    assert row["provider"] == "deepseek"
    cost = calculate_cost(row["usage"], row["pricing"])
    assert cost
    assert [charge.cost_usd for charge in await harness.charged()] == [pytest.approx(cost)]


@pytest.mark.asyncio
async def test_a_disconnect_after_a_fallback_names_the_provider_billed():
    """The row named the first upstream while the one that took over was billed."""
    harness = _Harness()
    await harness.run_then_cancel(
        [
            _routing_chunk("openai"),
            _routing_chunk("deepseek", fallback=True),
            _delta_chunk({"content": "partial answer"}),
        ]
    )

    assert len(await harness.charged()) == 1
    row = harness.row()
    assert row["provider"] == "deepseek"
    assert row["metadata"]["endpoint_id"] == "m:deepseek-api"


ANSWER = "No program can decide, for every program"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("seconds", "floor", "bound"),
    [(3600.0, 3000, OUTPUT_CAP_BOUND), (0.5, 1000, DECODE_TIME_BOUND)],
    ids=["ran-long-enough-for-the-cap", "stopped-early"],
)
async def test_hidden_reasoning_bills_the_floor_the_adapter_reported(
    monkeypatch, seconds, floor, bound
):
    """The cap the adapter reported, or what the default rate allows in the time it ran.

    Whatever the client wrote: the session reads no field of its body for the floor.
    """
    monkeypatch.delenv(HIDDEN_REASONING_RATE_SETTING, raising=False)
    harness = _Harness()
    harness.session._params = {**harness.session._params, "max_completion_tokens": 1}
    await harness.run_then_cancel(
        [
            _routing_chunk(),
            lambda: report_hidden_reasoning(3000),
            _delta_chunk({"content": ANSWER}),
            lambda: harness.clock.advance(seconds),
        ]
    )

    row = harness.row()
    assert row["usage"]["completion_tokens"] == floor
    assert row["metadata"]["usage_output_floor"] == floor
    assert row["metadata"]["usage_output_floor_bound"] == bound
    assert row["metadata"]["usage_estimated"] is True


@pytest.mark.asyncio
async def test_generator_close_is_billed_like_a_cancellation():
    harness = _Harness()
    await harness.run_then_close(
        [_routing_chunk(), _delta_chunk({"content": "partial answer"})], "partial answer"
    )

    assert len(await harness.charged()) == 1
    assert harness.row()["metadata"]["usage_estimated"] is True


@pytest.mark.asyncio
async def test_a_closed_stream_is_billed_for_tool_calls_and_reasoning():
    """They are input as the messages' text is, and most of a coding agent's prompt."""
    text = "The parser reads one token at a time. " * 200
    call = {"id": "c1", "type": "function", "function": {"name": "edit", "arguments": text}}
    harness = _Harness()
    harness.session._messages = [
        *MESSAGES,
        {"role": "assistant", "content": None, "reasoning_content": text, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
    ]
    await harness.run_then_close(
        [_routing_chunk(), _delta_chunk({"content": "partial answer"})], "partial answer"
    )

    usage = harness.row()["usage"]
    assert usage["prompt_tokens"] >= 2 * estimate_text_tokens(text)
    assert [charge.cost_usd for charge in await harness.charged()] == [
        pytest.approx(calculate_cost(usage, PRICING))
    ]


@pytest.mark.asyncio
async def test_probe_disconnect_is_billed_without_a_row():
    """The probe marker suppresses the log row, never the charge."""
    harness = _Harness(probe=True)
    await harness.run_then_cancel([_routing_chunk(), _delta_chunk({"content": "x"})])

    assert len(await harness.charged()) == 1
    harness.logger.schedule_log.assert_not_called()


@pytest.mark.asyncio
async def test_a_billing_failure_still_writes_the_row():
    harness = _Harness()
    harness.tracker.charge = MagicMock(side_effect=RuntimeError("pricing broke"))
    await harness.run_then_cancel([_routing_chunk(), _delta_chunk({"content": "x"})])

    row = harness.row()
    assert row["status_code"] == 499
    assert row["pricing"] is None


# -- a request still waiting in the gateway --------------------------------------
#
# The router announces an attempt (its routing chunk) before the adapter fetches
# remote media, waits for an outbound slot or sends anything. A client that
# leaves in between asked no upstream for anything.

ZAI = {"provider": "zai", "api_key": "zai-key", "base_url": "https://api.z.ai/api/paas/v4"}


@pytest.fixture
def one_slot():
    """The process-wide outbound limiter, with one slot per provider key."""
    reset_upstream_limiter(
        UpstreamConcurrencyLimiter(initial_limit=1, max_limit=1, acquire_timeout=30.0)
    )
    yield
    reset_upstream_limiter(None)


async def _take_slot():
    return await acquire_upstream_slot(ZAI["provider"], ZAI["api_key"], base_url=ZAI["base_url"])


async def _leave_once(harness: _Harness, upstream: AsyncIterator[Any], cue: asyncio.Event) -> None:
    """Stream *upstream* until *cue*, then cancel the response task, as a client leaving."""

    async def _respond() -> None:
        async for _frame in harness.session.stream(upstream):
            pass

    response_task = asyncio.ensure_future(_respond())
    await asyncio.wait_for(cue.wait(), timeout=5)
    for _ in range(20):
        await asyncio.sleep(0)
    response_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await response_task


@pytest.mark.asyncio
async def test_a_client_that_leaves_while_the_request_waits_for_a_slot_is_not_billed(one_slot):
    harness = _Harness()
    busy = await _take_slot()  # another request holds the provider's one slot
    queued = asyncio.Event()

    async def _router() -> AsyncIterator[Any]:
        yield _routing_chunk()
        queued.set()
        slot = await _take_slot()  # waits behind the other request
        slot.release()
        yield _delta_chunk({"content": "never"})

    try:
        await _leave_once(harness, _router(), queued)
    finally:
        busy.release()

    assert await harness.charged() == []
    row = harness.row()
    assert row["status_code"] == 499
    assert row["pricing"] is None
    assert "usage_estimated" not in row["metadata"]


@pytest.mark.asyncio
async def test_a_client_that_leaves_after_the_request_was_sent_is_billed(one_slot):
    harness = _Harness()
    sent = asyncio.Event()

    async def _router() -> AsyncIterator[Any]:
        yield _routing_chunk()
        slot = await _take_slot()  # free: the request goes at once
        sent.set()
        try:
            await asyncio.sleep(30)  # the upstream reads the prompt; nothing back yet
        finally:
            slot.release()
        yield _delta_chunk({"content": "never"})

    await _leave_once(harness, _router(), sent)

    prompt = estimate_prompt_tokens_bounded(MESSAGES, extra_texts=(json.dumps(TOOLS),))
    charged = await harness.charged()
    assert len(charged) == 1
    assert charged[0].cost_usd == pytest.approx(
        calculate_cost({"prompt_tokens": prompt, "completion_tokens": 0}, PRICING)
    )
    assert harness.row()["metadata"]["usage_estimated"] is True
