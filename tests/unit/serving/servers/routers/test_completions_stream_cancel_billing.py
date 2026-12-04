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
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.adapters.dispatch_watch import report_sent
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
    INLINE_ESTIMATE_MAX_CHARS,
    estimate_prompt_tokens_bounded,
    estimate_texts_tokens_bounded,
)
from tests.fixtures.completions import DEEPSEEK_PRICING, deepseek_pricing_lookup

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

MESSAGES = [
    {"role": "system", "content": "You are terse."},
    {"role": "user", "content": "Explain the halting problem in one paragraph."},
]
TOOLS = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]


def _routing_chunk() -> str:
    routing = {
        "provider": "openai",
        "base_url": "https://api.openai.example/v1",
        "endpoint_id": "m:openai-api",
        "pricing": DEEPSEEK_PRICING,
    }
    return f"data: {json.dumps({'choices': [], '_routing': routing})}\n\n"


def _delta_chunk(delta: dict[str, Any]) -> str:
    payload = {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "m",
        "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
    }
    return f"data: {json.dumps(payload)}\n\n"


def _usage_chunk(usage: dict[str, int]) -> str:
    payload = {"id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 1}
    payload.update({"model": "m", "choices": [], "usage": usage})
    return f"data: {json.dumps(payload)}\n\n"


async def _sent_after_routing(chunks: list[str]) -> AsyncIterator[str]:
    """Yield *chunks*, reporting the request sent after the router's routing chunk.

    As the adapter does through the outbound limiter, which reports each request
    it lets go (``dispatch_watch.report_sent``).
    """
    for chunk in chunks:
        yield chunk
        if '"_routing"' in chunk:
            report_sent()


async def _sent_before_first_chunk(chunks: list[str]) -> AsyncIterator[str]:
    """Yield *chunks*, reporting the request sent before the first one.

    Without a routing chunk there is no frame to hang the report on; the
    adapter still reports the request when it sends it.
    """
    for index, chunk in enumerate(chunks):
        if index == 0:
            report_sent()
        yield chunk


class _Harness:
    """A session over a real CostTracker, whose store records every increment."""

    def __init__(
        self,
        *,
        timed_out: bool = False,
        probe: bool = False,
        provider: str | None = None,
        pricing_lookup: PricingLookup | None = None,
        model: str = "m",
    ) -> None:
        self.op_store = MagicMock()
        self.op_store.increment_user_cost = AsyncMock()
        self.provider = provider
        self.tracker = CostTracker(
            op_store=self.op_store,
            pricing=pricing_lookup or PricingLookup(router=MagicMock(routes={})),
        )
        self.logger = MagicMock(spec=CompletionsLogger)
        self.session = StreamSession(
            routing=RoutingInfo(request_id="rid", model=model),
            model=model,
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

    def _context(self):
        """The request context the routing layer publishes the provider into."""
        return req_ctx.push(provider=self.provider) if self.provider else nullcontext()

    async def run_then_cancel(self, chunks: list[str], *, sent_before_first: bool = False) -> None:
        """Feed *chunks*, then cancel the response task while the stream waits for more."""
        arrived = asyncio.Event()
        reported = (
            _sent_before_first_chunk(chunks) if sent_before_first else _sent_after_routing(chunks)
        )

        async def _upstream() -> AsyncIterator[str]:
            async for chunk in reported:
                yield chunk
            arrived.set()
            await asyncio.sleep(30)

        async def _respond() -> None:
            with self._context():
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

    async def run_then_close(self, chunks: list[str], last_text: str) -> None:
        """Feed *chunks*, then close the stream once *last_text* reached the client."""

        async def _upstream() -> AsyncIterator[str]:
            async for chunk in _sent_after_routing(chunks):
                yield chunk
            await asyncio.sleep(30)

        with self._context():
            gen = self.session.stream(_upstream())
            while last_text not in await gen.__anext__():
                pass
            await gen.aclose()

    async def charged(self) -> list[tuple[str, float, dict[str, Any]]]:
        for task in list(self.tracker._background_tasks):
            await task
        return [
            (c.args[0], c.args[1], c.kwargs)
            for c in self.op_store.increment_user_cost.call_args_list
        ]

    def row(self) -> dict[str, Any]:
        self.logger.schedule_log.assert_called_once()
        return self.logger.schedule_log.call_args.args[1]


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

    expected = calculate_cost({"prompt_tokens": 1200, "completion_tokens": 30}, DEEPSEEK_PRICING)
    charged = await harness.charged()
    assert [(user, cost) for user, cost, _ in charged] == [("user-1", pytest.approx(expected))]
    assert charged[0][2]["api_key_id"] == 41
    row = harness.row()
    assert row["status_code"] == 499
    assert "usage_estimated" not in row["metadata"]
    assert row["usage"]["prompt_tokens"] == 1200
    assert row["usage"]["completion_tokens"] == 30
    # The row's own cost is computed from the same usage and price: it is the charge.
    assert row["pricing"] == DEEPSEEK_PRICING
    assert calculate_cost(row["usage"], row["pricing"]) == pytest.approx(expected)
    assert row["upstream_cost_usd"] == pytest.approx(expected)


@pytest.mark.asyncio
async def test_disconnect_without_usage_bills_the_bounded_estimate():
    harness = _Harness()
    await harness.run_then_cancel(
        [
            _routing_chunk(),
            _delta_chunk({"reasoning_content": "Turing showed"}),
            _delta_chunk({"content": "No program can decide, for every program"}),
            _delta_chunk(
                {
                    "tool_calls": [
                        {"index": 0, "id": "c1", "function": {"name": "lookup", "arguments": "{"}}
                    ]
                }
            ),
        ]
    )

    prompt = estimate_prompt_tokens_bounded(MESSAGES, extra_texts=(json.dumps(TOOLS),))
    output = estimate_texts_tokens_bounded(
        ["No program can decide, for every program", "Turing showed", "lookup", "{"],
        max_chars=INLINE_ESTIMATE_MAX_CHARS,
    )
    assert prompt > 0 and output > 0
    expected = calculate_cost(
        {"prompt_tokens": prompt, "completion_tokens": output}, DEEPSEEK_PRICING
    )
    charged = await harness.charged()
    assert [(user, cost) for user, cost, _ in charged] == [("user-1", pytest.approx(expected))]

    row = harness.row()
    assert row["status_code"] == 499
    assert row["metadata"]["usage_estimated"] is True
    assert row["metadata"]["terminal_state"] == "client_disconnect"
    assert row["usage"] == {
        "prompt_tokens": prompt,
        "completion_tokens": output,
        "total_tokens": prompt + output,
    }
    assert calculate_cost(row["usage"], row["pricing"]) == pytest.approx(expected)
    # Still no routing observation for client behavior.
    harness.logger.record_routing_observation.assert_not_called()


@pytest.mark.asyncio
async def test_generator_close_is_billed_like_a_cancellation():
    harness = _Harness()
    await harness.run_then_close(
        [_routing_chunk(), _delta_chunk({"content": "partial answer"})], "partial answer"
    )

    assert len(await harness.charged()) == 1
    assert harness.row()["metadata"]["usage_estimated"] is True


@pytest.mark.asyncio
async def test_gateway_timeout_is_billed_like_a_disconnect():
    harness = _Harness(timed_out=True)
    await harness.run_then_cancel([_routing_chunk(), _delta_chunk({"content": "slow"})])

    assert len(await harness.charged()) == 1
    row = harness.row()
    assert row["status_code"] == 504
    assert row["metadata"]["terminal_state"] == "request_timeout"
    assert row["metadata"]["usage_estimated"] is True
    assert row["pricing"] == DEEPSEEK_PRICING


@pytest.mark.asyncio
async def test_abort_before_any_attempt_began_charges_nothing():
    """No routing chunk: no endpoint was chosen, so nothing was asked of an upstream."""
    harness = _Harness()
    await harness.run_then_cancel([])

    assert await harness.charged() == []
    row = harness.row()
    assert row["status_code"] == 499
    assert row["pricing"] is None
    assert "usage_estimated" not in row["metadata"]


@pytest.mark.asyncio
async def test_probe_disconnect_is_billed_without_a_row():
    """The probe marker suppresses the log row, never the charge."""
    harness = _Harness(probe=True)
    await harness.run_then_cancel([_routing_chunk(), _delta_chunk({"content": "x"})])

    assert len(await harness.charged()) == 1
    harness.logger.schedule_log.assert_not_called()


@pytest.mark.asyncio
async def test_mid_stream_upstream_failure_stays_unbilled():
    """An upstream failure is not the client's choice: unbilled, as on /v1/messages."""
    harness = _Harness()

    async def _failing() -> AsyncIterator[str]:
        yield _routing_chunk()
        yield _delta_chunk({"content": "partial"})
        raise RuntimeError("upstream reset")

    frames = [frame async for frame in harness.session.stream(_failing())]

    assert any('"error"' in frame for frame in frames)
    assert await harness.charged() == []
    assert harness.row()["status_code"] == 500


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


async def _leave_once(harness: _Harness, upstream: AsyncIterator[str], cue: asyncio.Event) -> None:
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

    async def _router() -> AsyncIterator[str]:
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

    async def _router() -> AsyncIterator[str]:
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
    assert charged[0][1] == pytest.approx(
        calculate_cost({"prompt_tokens": prompt, "completion_tokens": 0}, DEEPSEEK_PRICING)
    )
    assert harness.row()["metadata"]["usage_estimated"] is True


@pytest.mark.asyncio
async def test_a_disconnect_without_a_routing_block_bills_the_context_provider():
    """Only the request context names the provider; the disconnect still bills it."""
    harness = _Harness(
        provider="deepseek",
        pricing_lookup=deepseek_pricing_lookup(),
        model="deepseek-chat",
    )
    await harness.run_then_cancel(
        [
            _delta_chunk({"content": "The halting problem"}),
            _usage_chunk({"prompt_tokens": 1200, "completion_tokens": 30, "total_tokens": 1230}),
        ],
        sent_before_first=True,
    )

    expected = calculate_cost({"prompt_tokens": 1200, "completion_tokens": 30}, DEEPSEEK_PRICING)
    charged = await harness.charged()
    assert [(user, cost) for user, cost, _ in charged] == [("user-1", pytest.approx(expected))]
    row = harness.row()
    assert row["status_code"] == 499
    assert row["provider"] == "deepseek"
    assert row["pricing"] == DEEPSEEK_PRICING
    assert row["upstream_cost_usd"] == pytest.approx(expected)


@pytest.mark.asyncio
async def test_a_disconnect_names_the_provider_that_priced_it():
    """An adapter routing block wins over the context: the row names what charged.

    The success path has always named the adapter's provider. A cancelled row
    named the context provider instead, so a request whose adapter block and
    request context disagreed could show one provider while charging another.
    """
    harness = _Harness(provider="deepseek")
    await harness.run_then_cancel(
        [
            _routing_chunk(),
            _delta_chunk({"content": "The halting problem"}),
            _usage_chunk({"prompt_tokens": 1200, "completion_tokens": 30, "total_tokens": 1230}),
        ]
    )

    expected = calculate_cost({"prompt_tokens": 1200, "completion_tokens": 30}, DEEPSEEK_PRICING)
    charged = await harness.charged()
    assert [(user, cost) for user, cost, _ in charged] == [("user-1", pytest.approx(expected))]
    row = harness.row()
    assert row["provider"] == "openai"
    assert row["pricing"] == DEEPSEEK_PRICING
    assert row["upstream_cost_usd"] == pytest.approx(expected)
