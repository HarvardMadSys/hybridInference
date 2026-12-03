"""Tests for ``StreamSession``."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.servers.routers.completions_cost import CostTracker, PricingLookup
from serving.servers.routers.completions_logging import CompletionsLogger
from serving.servers.routers.completions_stream import (
    ToolCallAccumulator,
    _TTFTTracker,
    _unparseable_tool_call_arguments,
)
from serving.servers.routers.routing_info import RoutingInfo
from serving.storage.utils import calculate_cost
from serving.utils import context as req_ctx
from serving.utils.logging import _STRUCTURED_LOG_KEYS, JsonFormatter, PlainFormatter
from tests.fixtures.completions import (
    DEEPSEEK_PRICING,
    _make_session,
    deepseek_pricing_lookup,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


async def _aiter(items: list[Any]) -> AsyncIterator[Any]:
    for item in items:
        yield item


async def _consume(stream: AsyncIterator[str]) -> list[str]:
    return [chunk async for chunk in stream]


def _content_chunk(model: str, content: str, finish: str | None = None) -> str:
    payload = {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 1234567890,
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": {"content": content},
                "finish_reason": finish,
            }
        ],
    }
    return f"data: {json.dumps(payload)}\n\n"


def _usage_chunk(model: str, usage: dict[str, int]) -> str:
    payload = {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 1234567890,
        "model": model,
        "choices": [],
        "usage": usage,
    }
    return f"data: {json.dumps(payload)}\n\n"


def _routing_chunk(provider: str, *, fallback: bool = False) -> str:
    """Synthetic ``_routing`` SSE chunk mirroring ``routing.telemetry.routing_chunk``."""
    routing: dict[str, Any] = {
        "provider": provider,
        "base_url": f"https://api.{provider}.example/v1",
        "endpoint_id": f"{provider}:api:443",
    }
    if fallback:
        routing["fallback"] = True
        routing["failed_attempts"] = [
            {
                "provider": "openai",
                "endpoint_id": "openai:api:443",
                "error_type": "RuntimeError",
                "error": "boom",
            }
        ]
    return f"data: {json.dumps({'choices': [], '_routing': routing})}\n\n"


# ---------------------------------------------------------------------------
# ToolCallAccumulator
# ---------------------------------------------------------------------------


def test_tool_call_accumulator_merges_deltas_by_index():
    acc = ToolCallAccumulator()
    acc.add(
        [
            {
                "index": 0,
                "id": "call_1",
                "type": "function",
                "function": {"name": "lookup", "arguments": ""},
            }
        ]
    )
    acc.add([{"index": 0, "function": {"arguments": '{"q":'}}])
    acc.add([{"index": 0, "function": {"arguments": '"hi"}'}}])
    out = acc.to_list()
    assert len(out) == 1
    assert out[0]["id"] == "call_1"
    assert out[0]["function"]["name"] == "lookup"
    assert out[0]["function"]["arguments"] == '{"q":"hi"}'


def test_tool_call_accumulator_handles_multiple_indices():
    acc = ToolCallAccumulator()
    acc.add([{"index": 1, "id": "b", "function": {"name": "f2", "arguments": ""}}])
    acc.add([{"index": 0, "id": "a", "function": {"name": "f1", "arguments": ""}}])
    out = acc.to_list()
    # Sorted by index — deterministic order regardless of insertion order.
    assert [tc["id"] for tc in out] == ["a", "b"]


def test_tool_call_accumulator_keeps_first_nonempty_id_and_type():
    acc = ToolCallAccumulator()
    acc.add([{"index": 0, "id": "call_1", "type": "function", "function": {}}])
    acc.add([{"index": 0, "id": "call_repeated", "type": "other", "function": {}}])

    tool_call = acc.to_list()[0]
    assert tool_call["id"] == "call_1"
    assert tool_call["type"] == "function"


def test_tool_call_accumulator_ignores_null_continuation_fields():
    acc = ToolCallAccumulator()
    acc.add(
        [
            {
                "index": 0,
                "id": "call_1",
                "type": "function",
                "function": {"name": "exec_command", "arguments": ""},
            }
        ]
    )
    # SGLang repeats these keys with null values on argument-only deltas.
    acc.add(
        [
            {
                "index": 0,
                "id": None,
                "type": None,
                "function": {"name": None, "arguments": '{"cmd":'},
            }
        ]
    )
    acc.add([{"index": 0, "function": {"arguments": '"pwd"}'}}])

    assert acc.to_list() == [
        {
            "index": 0,
            "id": "call_1",
            "type": "function",
            "function": {"name": "exec_command", "arguments": '{"cmd":"pwd"}'},
        }
    ]


def test_tool_call_accumulator_bool_when_empty():
    assert not ToolCallAccumulator()
    acc = ToolCallAccumulator()
    acc.add([{"index": 0, "id": "x", "function": {}}])
    assert acc


# ---------------------------------------------------------------------------
# _TTFTTracker
# ---------------------------------------------------------------------------


def test_ttft_tracker_records_on_first_meaningful_delta():
    start = time.time() - 0.1  # 100ms ago
    t = _TTFTTracker(start)
    t.maybe_record(False)
    assert t.ttft_ms is None
    t.maybe_record(True)
    assert t.ttft_ms is not None
    first = t.ttft_ms
    # Subsequent calls don't overwrite.
    t.maybe_record(True)
    assert t.ttft_ms == first


def test_ttft_tracker_restart_moves_reference_clock():
    # Reference set 10s in the past — a failed primary attempt burned that time.
    t = _TTFTTracker(time.time() - 10.0)
    t.restart(time.time())
    t.maybe_record(True)
    # Measured from the restart, not the original reference.
    assert t.ttft_ms < 5000


def test_ttft_tracker_restart_is_noop_after_record():
    t = _TTFTTracker(time.time() - 0.1)
    t.maybe_record(True)
    first = t.ttft_ms
    # RouteWise emits a trailing fallback-flagged decision chunk after
    # content; a restart then must not disturb the recorded value.
    t.restart(time.time() - 100.0)
    t.maybe_record(True)
    assert t.ttft_ms == first


def test_ttft_tracker_entry_clock_survives_a_restart():
    # A local queue held the request 10s before it left for the cloud.
    t = _TTFTTracker(time.time() - 10.0)
    t.restart(time.time())
    t.maybe_record(True)
    assert t.ttft_ms < 5000
    assert t.from_entry_ms >= 10000
    metadata: dict = {}
    t.annotate(metadata)
    assert metadata == {"ttft_from_entry_ms": t.from_entry_ms}


def test_ttft_tracker_annotates_nothing_without_a_restart_or_a_token():
    t = _TTFTTracker(time.time() - 0.1)
    metadata: dict = {}
    t.annotate(metadata)  # no first token yet
    assert metadata == {}
    t.maybe_record(True)
    assert t.from_entry_ms == t.ttft_ms
    t.annotate(metadata)
    assert metadata == {}


# ---------------------------------------------------------------------------
# StreamSession.stream — happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stream_yields_role_chunk_first_then_passthrough_chunks():
    session = _make_session()
    chunks = [_content_chunk("gpt-4", "Hello "), _content_chunk("gpt-4", "world")]
    out = await _consume(session.stream(_aiter(chunks)))
    # First yielded chunk is the role chunk.
    assert out[0].startswith("data: ")
    payload = json.loads(out[0][6:])
    assert payload["choices"][0]["delta"] == {"role": "assistant"}
    # Followed by the two content chunks, unchanged except for the completion
    # id the router stamps on everything it forwards.
    for forwarded, original in zip(out[1:], chunks, strict=True):
        assert json.loads(forwarded[6:]) == {
            **json.loads(original[6:]),
            "id": payload["id"],
        }


@pytest.mark.asyncio
async def test_every_chunk_of_one_completion_repeats_a_single_id():
    """Clients group a streamed completion by id, so it cannot change mid-stream."""
    session = _make_session()
    chunks = [
        _content_chunk("gpt-4", "Hello "),
        _content_chunk("gpt-4", "world", finish="stop"),
    ]

    out = await _consume(session.stream(_aiter(chunks)))

    ids = {
        json.loads(line[6:])["id"]
        for line in out
        if line.startswith("data: ") and not line.startswith("data: [DONE]")
    }
    assert len(ids) == 1, f"one completion emitted several ids: {sorted(ids)}"
    assert next(iter(ids)).startswith("chatcmpl-")


@pytest.mark.asyncio
async def test_two_completions_do_not_share_an_id():
    """Unique between completions is the other half of the same contract."""
    ids = []
    for _ in range(2):
        session = _make_session()
        out = await _consume(session.stream(_aiter([_content_chunk("gpt-4", "hi")])))
        ids.append(json.loads(out[0][6:])["id"])

    assert ids[0] != ids[1]


@pytest.mark.asyncio
async def test_yielded_first_chunk_flag_flips_after_first_yield():
    session = _make_session()
    assert session.yielded_first_chunk is False
    chunks = [_content_chunk("gpt-4", "x")]
    # Pull the first item only.
    gen = session.stream(_aiter(chunks))
    first = await gen.__anext__()
    assert first  # role chunk
    assert session.yielded_first_chunk is True
    # Drain the rest so the generator finalizes cleanly.
    async for _ in gen:
        pass


@pytest.mark.asyncio
async def test_finalization_schedules_log_and_records_observation():
    log_store = MagicMock()
    log_store.log_request = AsyncMock()
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(
        log_store=log_store,
        completions_logger=cl_logger,
    )
    chunks = [_content_chunk("gpt-4", "hi", finish="stop")]
    emitted = await _consume(session.stream(_aiter(chunks)))

    cl_logger.schedule_log.assert_called_once()
    request_id, log_data = cl_logger.schedule_log.call_args.args
    assert request_id == "rid-1"
    assert log_data["response"]["id"] == json.loads(emitted[0][6:])["id"]
    assert log_data["response"]["id"] != request_id
    assert log_data["status_code"] == 200
    assert log_data["response"]["choices"][0]["message"]["content"] == "hi"
    assert log_data["response"]["choices"][0]["finish_reason"] == "stop"
    cl_logger.record_routing_observation.assert_called_once()
    obs_kwargs = cl_logger.record_routing_observation.call_args.kwargs
    assert obs_kwargs["request_id"] == "rid-1"
    assert obs_kwargs["success"] is True


@pytest.mark.asyncio
async def test_finalization_flags_empty_completion_and_skips_routewise_reward():
    """A 200 stream that ends with no content is not a routing win.

    Seen in prod on zai/minimax/local-sglang routes: a well-formed stream
    with an empty message and finish_reason "stop" -- no exception raised,
    but nothing delivered either. Regression for treating that identically
    to a normal completion (rewarding RouteWise, no observability signal).
    """
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(completions_logger=cl_logger)
    chunks = [_content_chunk("gpt-4", "", finish="stop")]
    await _consume(session.stream(_aiter(chunks)))

    log_data = cl_logger.schedule_log.call_args.args[1]
    assert log_data["response"]["choices"][0]["message"]["content"] is None
    assert log_data["metadata"]["empty_completion"] is True
    obs_kwargs = cl_logger.record_routing_observation.call_args.kwargs
    assert obs_kwargs["success"] is False


@pytest.mark.asyncio
async def test_finalization_tool_call_only_response_not_flagged_empty():
    """A tool-call-only response (no text) is a real completion, not empty."""
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(completions_logger=cl_logger)

    def _tc_chunk(deltas: list[dict[str, Any]], finish: str | None = None) -> str:
        payload = {
            "id": "x",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gpt-4",
            "choices": [{"index": 0, "delta": {"tool_calls": deltas}, "finish_reason": finish}],
        }
        return f"data: {json.dumps(payload)}\n\n"

    chunks = [
        _tc_chunk(
            [
                {
                    "index": 0,
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": "{}"},
                }
            ],
            finish="tool_calls",
        )
    ]
    await _consume(session.stream(_aiter(chunks)))

    log_data = cl_logger.schedule_log.call_args.args[1]
    assert "empty_completion" not in log_data["metadata"]
    obs_kwargs = cl_logger.record_routing_observation.call_args.kwargs
    assert obs_kwargs["success"] is True


@pytest.mark.asyncio
async def test_finalization_propagates_usage_and_schedules_cost_when_routing_present():
    cl_logger = MagicMock(spec=CompletionsLogger)
    cost_tracker = MagicMock(spec=CostTracker)

    async def _ident(**kwargs):
        return kwargs["routing"]

    cost_tracker.schedule_increment = AsyncMock(side_effect=_ident)

    # Adapter chunk that surfaces ``_routing`` so the finalizer takes the
    # main branch (cost-increment scheduled, pricing looked up).
    routed_chunk = (
        'data: {"id": "x", "object": "chat.completion.chunk", "created": 1, '
        '"model": "gpt-4", "choices": [{"index": 0, "delta": {"content": "ok"}, '
        '"finish_reason": "stop"}], '
        '"_routing": {"provider": "openai", "base_url": "https://api.openai.com/v1"}}\n\n'
    )
    usage_only = _usage_chunk("gpt-4", {"prompt_tokens": 5, "completion_tokens": 2})

    session = _make_session(cost_tracker=cost_tracker, completions_logger=cl_logger)
    await _consume(session.stream(_aiter([routed_chunk, usage_only])))

    cost_tracker.schedule_increment.assert_awaited_once()
    inc_kwargs = cost_tracker.schedule_increment.call_args.kwargs
    assert inc_kwargs["prompt_tokens"] == 5
    assert inc_kwargs["completion_tokens"] == 2
    cl_logger.schedule_log.assert_called_once()
    log_data = cl_logger.schedule_log.call_args.args[1]
    assert log_data["provider"] == "openai"
    assert log_data["usage"]["prompt_tokens"] == 5


CONTEXT_ONLY_USAGE = {"prompt_tokens": 1200, "completion_tokens": 30, "total_tokens": 1230}


@pytest.mark.asyncio
async def test_a_context_only_stream_bills_the_row_it_logs():
    """A stream without an adapter ``_routing`` block prices the row and charges it alike.

    Every shipped router emits a synthetic routing frame, so this is the
    extension surface: only ``gemini``/``anthropic`` adapters can stream without
    one, and only when something outside those routers drives them. Billing used
    to price the row from a patched routing copy while charging from the
    unpriced one, so api_logs claimed a cost the spend ledger never recorded.
    """
    op_store = MagicMock()
    op_store.increment_user_cost = AsyncMock()
    tracker = CostTracker(op_store=op_store, pricing=deepseek_pricing_lookup())
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(
        cost_tracker=tracker,
        pricing_lookup=tracker._pricing,
        completions_logger=cl_logger,
        routing=RoutingInfo(request_id="rid-1", model="deepseek-chat"),
    )
    chunks = [
        _content_chunk("deepseek-chat", "hi", finish="stop"),
        _usage_chunk("deepseek-chat", CONTEXT_ONLY_USAGE),
    ]

    with req_ctx.push(provider="deepseek"):
        await _consume(session.stream(_aiter(chunks)))
    for task in list(tracker._background_tasks):
        await task

    expected = calculate_cost(CONTEXT_ONLY_USAGE, DEEPSEEK_PRICING)
    row = cl_logger.schedule_log.call_args.args[1]
    charged = [(call.args[0], call.args[1]) for call in op_store.increment_user_cost.call_args_list]

    assert row["provider"] == "deepseek"
    assert row["pricing"] == DEEPSEEK_PRICING
    assert charged == [("user-1", pytest.approx(expected))]
    assert calculate_cost(row["usage"], row["pricing"]) == pytest.approx(expected)
    assert row["upstream_cost_usd"] == pytest.approx(expected)


@pytest.mark.asyncio
async def test_a_context_only_stream_quotes_the_charge_it_makes():
    """The usage chunk tells the client the amount the stream is charged.

    The quote read ``_adapter_routing`` only, so a context-only stream charged
    at its end quoted nothing in its usage chunk: the client was shown no cost
    for a request the ledger billed.
    """
    op_store = MagicMock()
    op_store.increment_user_cost = AsyncMock()
    tracker = CostTracker(op_store=op_store, pricing=deepseek_pricing_lookup())
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(
        cost_tracker=tracker,
        pricing_lookup=tracker._pricing,
        completions_logger=cl_logger,
        routing=RoutingInfo(request_id="rid-1", model="deepseek-chat"),
    )
    chunks = [
        _content_chunk("deepseek-chat", "hi", finish="stop"),
        _usage_chunk("deepseek-chat", CONTEXT_ONLY_USAGE),
    ]

    with req_ctx.push(provider="deepseek"):
        frames = await _consume(session.stream(_aiter(chunks)))
    for task in list(tracker._background_tasks):
        await task

    expected = calculate_cost(CONTEXT_ONLY_USAGE, DEEPSEEK_PRICING)
    quoted = [json.loads(frame[6:])["usage"]["cost_usd"] for frame in frames if "cost_usd" in frame]
    assert quoted == [pytest.approx(expected)]


@pytest.mark.asyncio
async def test_a_context_only_stream_on_an_unpriced_route_logs_no_cost_and_charges_nothing():
    """A known provider without a price keeps both records empty.

    The widened charge guard must not turn an unknown price into a zero-cost
    charge or a priced row: the row and the ledger agree by staying empty.
    """
    op_store = MagicMock()
    op_store.increment_user_cost = AsyncMock()
    tracker = CostTracker(
        op_store=op_store,
        pricing=PricingLookup(router=SimpleNamespace(routes={})),
    )
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(
        cost_tracker=tracker,
        pricing_lookup=tracker._pricing,
        completions_logger=cl_logger,
        routing=RoutingInfo(request_id="rid-2", model="deepseek-chat"),
    )
    chunks = [
        _content_chunk("deepseek-chat", "hi", finish="stop"),
        _usage_chunk("deepseek-chat", CONTEXT_ONLY_USAGE),
    ]

    with req_ctx.push(provider="deepseek"):
        frames = await _consume(session.stream(_aiter(chunks)))
    for task in list(tracker._background_tasks):
        await task

    row = cl_logger.schedule_log.call_args.args[1]
    assert row["provider"] == "deepseek"
    assert row["pricing"] is None
    assert row["upstream_cost_usd"] is None
    op_store.increment_user_cost.assert_not_awaited()
    assert not any("cost_usd" in frame for frame in frames)


@pytest.mark.asyncio
async def test_finalization_does_not_restore_invalid_cache_usage():
    """The persisted usage stays normalized when an invalid cache field is stripped."""
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(completions_logger=cl_logger)
    routed_chunk = (
        'data: {"id": "x", "object": "chat.completion.chunk", "created": 1, '
        '"model": "gpt-4", "choices": [{"index": 0, "delta": {"content": "ok"}, '
        '"finish_reason": "stop"}], '
        '"_routing": {"provider": "openai", "base_url": "https://api.openai.com/v1"}}\n\n'
    )
    invalid_usage = _usage_chunk(
        "gpt-4",
        {"prompt_tokens": 5, "completion_tokens": 2, "cache_read_tokens": True},
    )

    await _consume(session.stream(_aiter([routed_chunk, invalid_usage])))

    log_data = cl_logger.schedule_log.call_args.args[1]
    assert log_data["usage"] == {"prompt_tokens": 5, "completion_tokens": 2}


@pytest.mark.asyncio
async def test_probe_skips_log_and_observation_but_still_bills():
    """The probe flag suppresses noise, never money.

    The api_logs row and the RouteWise observation are skipped, but the cost
    increment runs exactly as for ordinary traffic: the (caller-controlled)
    marker must not be able to gate billing — mirrors the unconditional
    increment in embeddings.py.
    """
    log_store = MagicMock()
    log_store.log_request = AsyncMock()
    cl_logger = MagicMock(spec=CompletionsLogger)
    cost_tracker = MagicMock(spec=CostTracker)

    async def _identity_increment(**kwargs):
        return kwargs["routing"]

    cost_tracker.schedule_increment = AsyncMock(side_effect=_identity_increment)

    session = _make_session(
        log_store=log_store,
        cost_tracker=cost_tracker,
        completions_logger=cl_logger,
        is_synthetic_probe=True,
    )
    chunks = [
        _routing_chunk("openai"),
        _content_chunk("gpt-4", "hi", finish="stop"),
        _usage_chunk("gpt-4", {"prompt_tokens": 5, "completion_tokens": 2}),
    ]
    await _consume(session.stream(_aiter(chunks)))

    cl_logger.schedule_log.assert_not_called()
    cl_logger.record_routing_observation.assert_not_called()
    cost_tracker.schedule_increment.assert_awaited_once()
    inc_kwargs = cost_tracker.schedule_increment.call_args.kwargs
    assert inc_kwargs["prompt_tokens"] == 5
    assert inc_kwargs["completion_tokens"] == 2


# ---------------------------------------------------------------------------
# StreamSession — TTFT
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ttft_recorded_on_first_content_chunk():
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(completions_logger=cl_logger)
    chunks = [_content_chunk("gpt-4", "first"), _content_chunk("gpt-4", "second")]
    await _consume(session.stream(_aiter(chunks)))

    log_data = cl_logger.schedule_log.call_args.args[1]
    assert log_data["ttft_ms"] is not None
    assert log_data["ttft_ms"] >= 0


@pytest.mark.asyncio
async def test_ttft_clock_restarts_on_fallback_routing_chunk():
    """TTFT must exclude the failed primary attempt's latency after a fallback.

    The handler's ``start_time`` is 10s in the past, standing in for a primary
    attempt that burned 10s before failing. The fallback-flagged routing chunk
    (emitted by the router before the fallback adapter's stream starts) must
    restart the TTFT clock, while latency_ms keeps the full wall time.
    """
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(completions_logger=cl_logger, start_time=time.time() - 10.0)
    chunks = [
        _routing_chunk("anthropic", fallback=True),
        _content_chunk("gpt-4", "hello", finish="stop"),
    ]
    await _consume(session.stream(_aiter(chunks)))

    log_data = cl_logger.schedule_log.call_args.args[1]
    assert log_data["ttft_ms"] is not None
    assert log_data["ttft_ms"] < 5000
    assert log_data["latency_ms"] >= 10000
    # The routing observation reports the same per-attempt TTFT.
    obs_kwargs = cl_logger.record_routing_observation.call_args.kwargs
    assert obs_kwargs["ttft_ms"] < 5000
    assert obs_kwargs["total_latency_ms"] >= 10000


@pytest.mark.asyncio
async def test_a_fallback_row_keeps_the_clients_wait_beside_the_attempts_ttft():
    """A request that left its first upstream before any output (a local engine's
    queue for the cloud, say) logs what its client waited for the first token as
    ``metadata.ttft_from_entry_ms``, beside ``ttft_ms``, the serving attempt's."""
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(completions_logger=cl_logger, start_time=time.time() - 10.0)
    chunks = [
        _routing_chunk("anthropic", fallback=True),
        _content_chunk("gpt-4", "hello", finish="stop"),
    ]
    await _consume(session.stream(_aiter(chunks)))

    log_data = cl_logger.schedule_log.call_args.args[1]
    assert log_data["ttft_ms"] < 5000
    assert log_data["metadata"]["ttft_from_entry_ms"] >= 10000


@pytest.mark.asyncio
async def test_a_row_served_by_its_first_upstream_gains_no_entry_ttft():
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(completions_logger=cl_logger, start_time=time.time() - 10.0)
    chunks = [
        _routing_chunk("openai"),
        _content_chunk("gpt-4", "hello", finish="stop"),
    ]
    await _consume(session.stream(_aiter(chunks)))

    log_data = cl_logger.schedule_log.call_args.args[1]
    assert log_data["ttft_ms"] >= 10000
    assert "ttft_from_entry_ms" not in log_data["metadata"]


def _adapter_final_chunk(provider: str) -> str:
    """Final chunk carrying the adapter's own ``_routing`` block, as openai_compat emits."""
    payload = {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 1234567890,
        "model": "gpt-4",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        "_routing": {
            "provider": provider,
            "base_url": f"https://api.{provider}.example/v1",
            "endpoint_id": f"{provider}:api:443",
        },
    }
    return f"data: {json.dumps(payload)}\n\n"


@pytest.mark.asyncio
async def test_router_routing_keys_survive_the_adapters_own_routing_block():
    """``fallback`` / ``failed_attempts`` / ``offload`` must reach the request log.

    The router announces each attempt with its own block, and the adapter then
    ends the stream with a ``_routing`` block of its own. Keeping only the last
    block used to drop every router-owned key from a streamed request's log.
    """
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(completions_logger=cl_logger)
    offload_attempt = json.loads(_routing_chunk("anthropic", fallback=True)[len("data: ") :])
    offload_attempt["_routing"]["offload"] = "queue_wait"
    chunks = [
        _routing_chunk("openai"),
        f"data: {json.dumps(offload_attempt)}\n\n",
        _content_chunk("gpt-4", "hello"),
        _adapter_final_chunk("anthropic"),
    ]
    await _consume(session.stream(_aiter(chunks)))

    metadata = cl_logger.schedule_log.call_args.args[1]["metadata"]
    assert metadata["offload"] == "queue_wait"
    assert metadata["fallback"] is True
    assert metadata["failed_attempts"][0]["endpoint_id"] == "openai:api:443"
    assert metadata["endpoint_id"] == "anthropic:api:443"


@pytest.mark.asyncio
async def test_a_new_attempt_does_not_inherit_the_last_attempts_offload_marker():
    """An offload primary that failed must not label the ordinary route that served."""
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(completions_logger=cl_logger)
    last_resort_primary = json.loads(_routing_chunk("openai")[len("data: ") :])
    last_resort_primary["_routing"]["offload"] = "last_resort"
    chunks = [
        f"data: {json.dumps(last_resort_primary)}\n\n",
        _routing_chunk("anthropic", fallback=True),
        _content_chunk("gpt-4", "hello"),
        _adapter_final_chunk("anthropic"),
    ]
    await _consume(session.stream(_aiter(chunks)))

    metadata = cl_logger.schedule_log.call_args.args[1]["metadata"]
    assert "offload" not in metadata
    assert metadata["fallback"] is True


@pytest.mark.asyncio
async def test_ttft_clock_not_restarted_by_primary_routing_chunk():
    """A non-fallback routing chunk keeps the request-entry TTFT reference."""
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(completions_logger=cl_logger, start_time=time.time() - 10.0)
    chunks = [
        _routing_chunk("openai"),
        _content_chunk("gpt-4", "hello", finish="stop"),
    ]
    await _consume(session.stream(_aiter(chunks)))

    log_data = cl_logger.schedule_log.call_args.args[1]
    assert log_data["ttft_ms"] >= 10000


# ---------------------------------------------------------------------------
# StreamSession — tool calls
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tool_call_deltas_merged_into_db_response():
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(completions_logger=cl_logger)

    def _tc_chunk(deltas: list[dict[str, Any]], finish: str | None = None) -> str:
        payload = {
            "id": "x",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gpt-4",
            "choices": [{"index": 0, "delta": {"tool_calls": deltas}, "finish_reason": finish}],
        }
        return f"data: {json.dumps(payload)}\n\n"

    chunks = [
        _tc_chunk(
            [
                {
                    "index": 0,
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": ""},
                }
            ]
        ),
        _tc_chunk([{"index": 0, "function": {"arguments": '{"q":"hi"}'}}], finish="tool_calls"),
    ]
    await _consume(session.stream(_aiter(chunks)))

    log_data = cl_logger.schedule_log.call_args.args[1]
    message = log_data["response"]["choices"][0]["message"]
    assert message["content"] is None
    assert message["tool_calls"] == [
        {
            "index": 0,
            "id": "call_1",
            "type": "function",
            "function": {"name": "lookup", "arguments": '{"q":"hi"}'},
        }
    ]
    assert log_data["response"]["choices"][0]["finish_reason"] == "tool_calls"


# ---------------------------------------------------------------------------
# StreamSession — error path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_error_emits_error_chunk_and_schedules_error_log():
    cl_logger = MagicMock(spec=CompletionsLogger)
    log_store = MagicMock()
    log_store.log_request = AsyncMock()
    session = _make_session(log_store=log_store, completions_logger=cl_logger)

    async def _gen():
        yield _content_chunk("gpt-4", "partial")
        raise RuntimeError("upstream blew up")

    out = await _consume(session.stream(_gen()))
    # role chunk + content chunk + error chunk
    assert len(out) == 3
    assert "error" in out[-1]
    error_payload = json.loads(out[-1][6:])
    assert error_payload["error"]["code"] == 500
    cl_logger.schedule_log.assert_called_once()
    log_data = cl_logger.schedule_log.call_args.args[1]
    assert log_data["status_code"] == 500
    # The exception type is part of the recorded text: an unattributable
    # message ("list index out of range") is what made #1361 ungreppable.
    assert log_data["error"] == "RuntimeError: upstream blew up"
    cl_logger.record_routing_observation.assert_called_once()
    obs_kwargs = cl_logger.record_routing_observation.call_args.kwargs
    assert obs_kwargs["request_id"] == "rid-1"
    assert obs_kwargs["success"] is False


@pytest.mark.asyncio
async def test_error_log_includes_routewise_metadata_from_exception():
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(completions_logger=cl_logger, metadata={"user_id": "user-1"})
    routewise = {
        "selected_provider_type": "on_demand",
        "selected_provider": "openai",
        "gain_c": float("-inf"),
        "hedging_triggered": True,
        "hedge_backup_provider": "anthropic",
    }

    async def _gen():
        exc = RuntimeError("upstream blew up")
        exc._routing = {"provider": "openai", "routewise": routewise}
        raise exc
        if False:  # pragma: no cover
            yield ""

    await _consume(session.stream(_gen()))

    log_data = cl_logger.schedule_log.call_args.args[1]
    # The real upstream provider from ``exc._routing`` must land on the provider
    # column (not the "router" sentinel), else the error is hidden from the
    # provider-performance aggregations.
    assert log_data["provider"] == "openai"
    assert log_data["metadata"]["user_id"] == "user-1"
    assert log_data["metadata"]["routewise"] == {**routewise, "gain_c": None}


@pytest.mark.asyncio
async def test_error_provider_recovered_from_routing_chunk_when_exc_has_no_routing():
    """A mid-stream failure without ``exc._routing`` still attributes the provider.

    When a ``_routing`` chunk arrived before the failure, the provider captured
    from it is used rather than the "router" sentinel.
    """
    cl_logger = MagicMock(spec=CompletionsLogger)
    routed_chunk = (
        'data: {"id": "x", "object": "chat.completion.chunk", "created": 1, '
        '"model": "gpt-4", "choices": [{"index": 0, "delta": {"content": "ok"}}], '
        '"_routing": {"provider": "openai", "base_url": "https://api.openai.com/v1"}}\n\n'
    )
    session = _make_session(completions_logger=cl_logger)

    async def _gen():
        yield routed_chunk
        raise RuntimeError("mid-stream boom")  # note: no exc._routing attached

    await _consume(session.stream(_gen()))

    log_data = cl_logger.schedule_log.call_args.args[1]
    assert log_data["provider"] == "openai"


@pytest.mark.asyncio
async def test_error_before_any_chunk_yields_the_error_frame_alone():
    """A failure before anything was sent is the first item, with no role chunk.

    Nothing has been committed, so the SSE handler can still answer with the
    frame's status -- a role chunk in front of it would have sent the 200.
    """
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(completions_logger=cl_logger)

    async def _gen():
        raise RuntimeError("connection refused")
        if False:  # pragma: no cover
            yield ""

    out = await _consume(session.stream(_gen()))
    assert len(out) == 1
    assert json.loads(out[0][6:])["error"]["code"] == 500
    assert session.yielded_first_chunk is False
    log_data = cl_logger.schedule_log.call_args.args[1]
    assert log_data["status_code"] == 500
    # TTFT was never set since no meaningful delta arrived.
    assert log_data["ttft_ms"] is None


@pytest.mark.asyncio
async def test_failure_after_a_routing_chunk_is_still_uncommitted():
    """The router's synthetic ``_routing`` chunk is not a byte the client sees.

    ``FixedRouter.stream_chat_completion`` yields one before every attempt, so a
    request whose every attempt fails produces routing chunks and then the error.
    Committing on the first of them would put every such failure back in-band.
    """
    routing_only = (
        'data: {"choices": [], "_routing": {"provider": "openai", '
        '"endpoint_id": "gpt-4:openai-api"}}\n\n'
    )
    session = _make_session()

    async def _gen():
        yield routing_only
        raise RuntimeError("400 from upstream")

    out = await _consume(session.stream(_gen()))
    assert len(out) == 1
    assert "error" in json.loads(out[0][6:])
    assert session.yielded_first_chunk is False


@pytest.mark.asyncio
async def test_role_chunk_goes_out_with_the_first_content_chunk():
    """Held back, the role chunk still leads: success output is byte-identical."""
    routing_only = 'data: {"choices": [], "_routing": {"provider": "openai"}}\n\n'
    session = _make_session()
    out = await _consume(
        session.stream(_aiter([routing_only, _content_chunk("gpt-4", "hi", finish="stop")]))
    )
    assert json.loads(out[0][6:])["choices"][0]["delta"] == {"role": "assistant"}
    assert json.loads(out[1][6:])["choices"][0]["delta"] == {"content": "hi"}
    assert len(out) == 2


@pytest.mark.asyncio
async def test_empty_stream_still_answers_with_the_role_chunk():
    session = _make_session()
    out = await _consume(session.stream(_aiter([])))
    assert len(out) == 1
    assert json.loads(out[0][6:])["choices"][0]["delta"] == {"role": "assistant"}
    assert session.yielded_first_chunk is True


@pytest.mark.asyncio
async def test_slow_upstream_commits_when_the_keepalive_interval_expires(monkeypatch):
    """With nothing to show for a whole interval, the role chunk is that interval's byte.

    The proxies in front still need a byte within the interval, so the hold is
    bounded by it; a failure after that point is reported in-band, as before.
    """
    real_wait_for = asyncio.wait_for

    async def fast_wait_for(awaitable, timeout=None):
        shortened = 0.01 if timeout is not None and timeout > 0.01 else timeout
        return await real_wait_for(awaitable, timeout=shortened)

    monkeypatch.setattr(
        "serving.servers.routers.completions_stream.asyncio.wait_for", fast_wait_for
    )
    session = _make_session()

    async def _slow_then_fail():
        await asyncio.sleep(0.05)
        raise RuntimeError("upstream died during prefill")
        if False:  # pragma: no cover
            yield ""

    out = await _consume(session.stream(_slow_then_fail()))
    # The first timeout commits with the role chunk -- not a keepalive comment.
    assert json.loads(out[0][6:])["choices"][0]["delta"] == {"role": "assistant"}
    assert session.yielded_first_chunk is True
    assert any(line == ": keepalive\n\n" for line in out[1:-1])
    assert "error" in json.loads(out[-1][6:])


@pytest.mark.asyncio
async def test_cancellation_mid_stream_logs_client_disconnect_and_reraises():
    """A cancelled stream must persist a 499 abort row, not a 500 failure.

    ``asyncio.CancelledError`` is a ``BaseException``, so it bypasses the
    ``except Exception`` error branch. The row must still be scheduled (aborted
    requests may not vanish from ``api_logs``) but classified as a client
    disconnect — not a provider error — and the cancellation must propagate
    (never be swallowed).
    """
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(completions_logger=cl_logger)

    async def _slow():
        yield _content_chunk("gpt-4", "partial")
        await asyncio.sleep(10)  # suspends here until cancelled

    gen = session.stream(_slow())
    await gen.__anext__()  # role chunk
    await gen.__anext__()  # forwarded content chunk

    # Simulate the response task being cancelled (client went away) while the
    # generator is suspended awaiting the next upstream chunk.
    with pytest.raises(asyncio.CancelledError):
        await gen.athrow(asyncio.CancelledError())

    cl_logger.schedule_log.assert_called_once()
    log_data = cl_logger.schedule_log.call_args.args[1]
    assert log_data["status_code"] == 499
    assert log_data["error"] == "Client disconnected before the stream completed"
    assert log_data["metadata"]["terminal_state"] == "client_disconnect"
    # The partial content the client already received is persisted, not dropped.
    assert log_data["response"]["choices"][0]["message"]["content"] == "partial"
    # Client behavior is not a provider failure: no success=False observation.
    cl_logger.record_routing_observation.assert_not_called()


@pytest.mark.asyncio
async def test_cancellation_after_middleware_timeout_logs_504():
    """When TimeoutMiddleware's deadline fired, the abort row is a 504."""
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(completions_logger=cl_logger, timeout_fired_probe=lambda: True)

    async def _slow():
        yield _content_chunk("gpt-4", "partial")
        await asyncio.sleep(10)

    gen = session.stream(_slow())
    await gen.__anext__()
    await gen.__anext__()

    with pytest.raises(asyncio.CancelledError):
        await gen.athrow(asyncio.CancelledError())

    log_data = cl_logger.schedule_log.call_args.args[1]
    assert log_data["status_code"] == 504
    assert log_data["metadata"]["terminal_state"] == "request_timeout"
    cl_logger.record_routing_observation.assert_not_called()


@pytest.mark.asyncio
async def test_cancellation_preserves_usage_already_delivered():
    """Usage the upstream already reported survives into the abort row."""
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(completions_logger=cl_logger)

    async def _slow():
        yield _content_chunk("gpt-4", "partial")
        yield _usage_chunk("gpt-4", {"prompt_tokens": 7, "completion_tokens": 3})
        await asyncio.sleep(10)

    gen = session.stream(_slow())
    for _ in range(3):  # role chunk + content + usage chunk
        await gen.__anext__()

    with pytest.raises(asyncio.CancelledError):
        await gen.athrow(asyncio.CancelledError())

    log_data = cl_logger.schedule_log.call_args.args[1]
    assert log_data["status_code"] == 499
    assert log_data["usage"]["prompt_tokens"] == 7
    assert log_data["usage"]["completion_tokens"] == 3


@pytest.mark.asyncio
async def test_client_disconnect_midstream_logs_499():
    """A client disconnect (generator ``aclose`` → ``GeneratorExit``) still logs.

    ``GeneratorExit`` is a ``BaseException`` too, so like a cancellation it must
    not silently drop the in-flight request from ``api_logs`` — and it is a
    client abort, not a 500.
    """
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(completions_logger=cl_logger)

    async def _slow():
        yield _content_chunk("gpt-4", "partial")
        await asyncio.sleep(10)  # suspends here until the consumer goes away

    gen = session.stream(_slow())
    await gen.__anext__()  # role chunk
    await gen.__anext__()  # forwarded content chunk

    # Consumer abandons the stream: closing the generator raises GeneratorExit
    # at the suspended await.
    await gen.aclose()

    cl_logger.schedule_log.assert_called_once()
    log_data = cl_logger.schedule_log.call_args.args[1]
    assert log_data["status_code"] == 499
    assert log_data["metadata"]["terminal_state"] == "client_disconnect"
    cl_logger.record_routing_observation.assert_not_called()


@pytest.mark.asyncio
async def test_failure_log_scheduled_even_when_observation_raises():
    """A throwing routing-observation update must not drop the error log.

    ``record_routing_observation`` runs before the DB log is scheduled; an
    online-learning router's ``record_observation`` does real work and can
    raise. If it did, the failed request must still be persisted.
    """
    cl_logger = MagicMock(spec=CompletionsLogger)
    cl_logger.record_routing_observation.side_effect = RuntimeError("observation boom")
    session = _make_session(completions_logger=cl_logger)

    async def _gen():
        raise RuntimeError("upstream blew up")
        if False:  # pragma: no cover
            yield ""

    out = await _consume(session.stream(_gen()))

    # The client still receives the error chunk...
    assert "error" in out[-1]
    # ...and the failed request is still persisted despite the observation throw.
    cl_logger.schedule_log.assert_called_once()
    log_data = cl_logger.schedule_log.call_args.args[1]
    assert log_data["status_code"] == 500
    # The exception type is part of the recorded text: an unattributable
    # message ("list index out of range") is what made #1361 ungreppable.
    assert log_data["error"] == "RuntimeError: upstream blew up"


# ---------------------------------------------------------------------------
# StreamSession — keepalive
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_keepalive_emitted_during_idle_window(monkeypatch):
    """Idle stream emits SSE keepalive comments without dropping the upstream."""
    session = _make_session()

    real_wait_for = asyncio.wait_for

    async def fast_wait_for(awaitable, timeout=None):
        shortened = 0.01 if timeout is not None and timeout > 0.01 else timeout
        return await real_wait_for(awaitable, timeout=shortened)

    # Patch the module-level asyncio so the keepalive timer fires near-instantly.
    monkeypatch.setattr(
        "serving.servers.routers.completions_stream.asyncio.wait_for", fast_wait_for
    )

    async def _slow():
        await asyncio.sleep(0.05)
        yield _content_chunk("gpt-4", "late", finish="stop")

    out = await _consume(session.stream(_slow()))
    assert any(line == ": keepalive\n\n" for line in out)
    # Final content still delivered after keepalive(s).
    data_payloads = [
        json.loads(line[6:])
        for line in out
        if line.startswith("data: ") and not line.startswith("data: [DONE]")
    ]
    contents = [
        p["choices"][0]["delta"].get("content")
        for p in data_payloads
        if p.get("choices") and p["choices"][0].get("delta", {}).get("content") is not None
    ]
    assert "late" in contents


# ---------------------------------------------------------------------------
# StreamSession — non-JSON / [DONE] passthrough
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_done_sentinel_passes_through_unchanged():
    session = _make_session()
    chunks = [_content_chunk("gpt-4", "hi", finish="stop"), "data: [DONE]\n\n"]
    out = await _consume(session.stream(_aiter(chunks)))
    assert out[-1] == "data: [DONE]\n\n"


# ---------------------------------------------------------------------------
# StreamSession — the structured event StreamFailureRateRule alerts on
# ---------------------------------------------------------------------------


def _stream_failed_records(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "event", None) == "stream_failed"]


@pytest.mark.asyncio
async def test_stream_failure_emits_structured_event_for_the_alert_rule(caplog):
    """The failure log carries the attributes ``StreamFailureRateRule`` selects on.

    The rule matches ``event``/``model`` rather than a substring of the message
    precisely so the alert engine — whose handler sits on the root logger and
    therefore sees its own output — can never trigger it on a record it emitted
    itself. That only holds while these extras exist, so they are asserted here.
    """
    session = _make_session()

    async def _gen():
        yield _content_chunk("gpt-4", "partial")
        raise RuntimeError("upstream blew up")

    with caplog.at_level(logging.ERROR, logger="serving.servers.routers.completions_stream"):
        await _consume(session.stream(_gen()))

    records = _stream_failed_records(caplog)
    assert len(records) == 1
    assert records[0].model == "gpt-4"
    # The exception *class*, never its message: a relayed upstream error can
    # quote the caller's own request back, and this field reaches Slack.
    assert records[0].error_type == "RuntimeError"
    assert "upstream blew up" not in str(records[0].error_type)
    # The human-readable message operators grep for is unchanged.
    assert "Stream failed for model=gpt-4" in records[0].getMessage()


@pytest.mark.asyncio
async def test_client_disconnect_emits_no_stream_failed_event(caplog):
    """A disconnect must not page. It is what makes a threshold of 8 safe.

    ``GeneratorExit`` is a ``BaseException``, so it bypasses the ``except
    Exception`` branch that emits the event. If this ever regressed, the rule
    would fire on ordinary client behaviour.
    """
    session = _make_session()

    async def _slow():
        yield _content_chunk("gpt-4", "partial")
        await asyncio.sleep(10)

    gen = session.stream(_slow())
    await gen.__anext__()
    await gen.__anext__()

    with caplog.at_level(logging.ERROR, logger="serving.servers.routers.completions_stream"):
        await gen.aclose()

    assert _stream_failed_records(caplog) == []


@pytest.mark.asyncio
async def test_middleware_timeout_emits_no_stream_failed_event(caplog):
    """A ``TimeoutMiddleware`` deadline is a cancellation, not a stream failure."""
    session = _make_session(timeout_fired_probe=lambda: True)

    async def _slow():
        yield _content_chunk("gpt-4", "partial")
        await asyncio.sleep(10)

    gen = session.stream(_slow())
    await gen.__anext__()
    await gen.__anext__()

    with (
        caplog.at_level(logging.ERROR, logger="serving.servers.routers.completions_stream"),
        pytest.raises(asyncio.CancelledError),
    ):
        await gen.athrow(asyncio.CancelledError())

    assert _stream_failed_records(caplog) == []


# StreamSession — producer-side tool-call argument checking
#
# A tool call whose ``function.arguments`` is not a JSON object is one the
# client cannot execute and, once it is in the conversation history, one that
# local sglang answers with a hard 400 on every following turn. These cover the
# end-of-stream detection that makes the gateway emitting one visible.
# ---------------------------------------------------------------------------

_UNPARSEABLE_EVENT = "tool_call_arguments_unparseable"


def _tool_call_chunk(deltas: list[dict[str, Any]], finish: str | None = None) -> str:
    payload = {
        "id": "x",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "gpt-4",
        "choices": [{"index": 0, "delta": {"tool_calls": deltas}, "finish_reason": finish}],
    }
    return f"data: {json.dumps(payload)}\n\n"


def _tool_call_stream(
    arguments: str,
    *,
    name: str = "phone_away",
    call_id: str = "call_eff0b25a44c543059151a2c7",
    finish: str = "tool_calls",
) -> list[str]:
    """Chunks for a stream that emits exactly one tool call with ``arguments``."""
    return [
        _routing_chunk("sglang"),
        _tool_call_chunk(
            [{"index": 0, "id": call_id, "type": "function", "function": {"name": name}}]
        ),
        _tool_call_chunk([{"index": 0, "function": {"arguments": arguments}}], finish=finish),
    ]


def _unparseable_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "event", None) == _UNPARSEABLE_EVENT]


def test_unparseable_tool_call_arguments_classifies_the_shapes():
    """The helper separates the three production shapes from a healthy call."""
    findings = _unparseable_tool_call_arguments(
        [
            {"id": "ok", "function": {"name": "f", "arguments": '{"q": "hi"}'}},
            {"id": "ok_empty_object", "function": {"name": "f", "arguments": "{}"}},
            {"id": "never_started", "function": {"name": "f", "arguments": ""}},
            {"id": "truncated", "function": {"name": "f", "arguments": "{"}},
            {"id": "no_open_brace", "function": {"name": "f", "arguments": '"text": "hi"}'}},
            {"id": "array", "function": {"name": "f", "arguments": "[1, 2]"}},
        ]
    )

    assert [(tc["id"], reason) for tc, reason in findings] == [
        ("never_started", "empty"),
        ("truncated", "invalid_json"),
        ("no_open_brace", "invalid_json"),
        ("array", "not_an_object"),
    ]


def test_unparseable_tool_call_arguments_ignores_a_missing_arguments_string():
    """A dict built by some other producer, with no arguments string, is skipped."""
    assert _unparseable_tool_call_arguments([{"id": "a"}, {"id": "b", "function": {}}]) == []


@pytest.mark.asyncio
async def test_valid_tool_call_arguments_log_nothing(caplog: pytest.LogCaptureFixture):
    """A clean tool-call stream produces no producer-side warning."""
    session = _make_session()
    with caplog.at_level(logging.WARNING):
        await _consume(session.stream(_aiter(_tool_call_stream('{"minutes": 30}'))))

    assert _unparseable_records(caplog) == []


@pytest.mark.asyncio
async def test_stream_without_tool_calls_logs_nothing(caplog: pytest.LogCaptureFixture):
    """Ordinary text completions never reach the check."""
    session = _make_session()
    with caplog.at_level(logging.WARNING):
        await _consume(session.stream(_aiter([_content_chunk("gpt-4", "hi", finish="stop")])))

    assert _unparseable_records(caplog) == []


@pytest.mark.asyncio
async def test_truncated_tool_call_arguments_warn_once_with_full_attribution(
    caplog: pytest.LogCaptureFixture,
):
    """The production shape: arguments ``"{"`` delivered as a complete tool call.

    Reproduces the call that wedged a conversation for 14 days -- streamed out
    with ``finish_reason: "tool_calls"``, so it looked complete to the client
    and to us. One warning, naming the call precisely enough to find it in the
    history that carries it.
    """
    session = _make_session()
    with caplog.at_level(logging.WARNING):
        await _consume(session.stream(_aiter(_tool_call_stream("{"))))

    records = _unparseable_records(caplog)
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.WARNING
    assert record.reason == "invalid_json"
    assert record.request_id == "rid-1"
    assert record.model == "gpt-4"
    assert record.endpoint_id == "sglang:api:443"
    assert record.tool_call_id == "call_eff0b25a44c543059151a2c7"
    assert record.function_name == "phone_away"
    assert record.finish_reason == "tool_calls"
    assert record.arguments_len == 1


@pytest.mark.asyncio
async def test_empty_and_brace_less_argument_shapes_are_reported_apart(
    caplog: pytest.LogCaptureFixture,
):
    """The other two shapes seen in prod get their own reasons."""
    for arguments, expected_reason, expected_len in (
        ("", "empty", 0),
        ('"text": "hi"}', "invalid_json", 13),
    ):
        caplog.clear()
        session = _make_session()
        with caplog.at_level(logging.WARNING):
            await _consume(session.stream(_aiter(_tool_call_stream(arguments))))

        records = _unparseable_records(caplog)
        assert len(records) == 1, f"{arguments!r} produced {len(records)} warnings"
        assert records[0].reason == expected_reason
        assert records[0].arguments_len == expected_len


def _rendered_lines(record: logging.LogRecord) -> tuple[str, str]:
    """Render one record through both production formatters.

    ``logger.warning(extra={...})`` writes every key onto the ``LogRecord``
    whatever it is called, so asserting on a record attribute cannot tell "we
    logged it" from "we dropped it at format time": both formatters serialize
    only the keys listed in ``_STRUCTURED_LOG_KEYS`` and discard the rest
    silently. These two strings are what an operator actually greps -- which
    makes them also the honest place to prove the arguments are *not* in the
    line, rather than trusting a record attribute nothing emits.
    """
    json_line = JsonFormatter().format(record)
    plain_line = PlainFormatter(fmt="%(asctime)s - %(name)s - %(levelname)s - %(message)s").format(
        record
    )
    return json_line, plain_line


@pytest.mark.asyncio
async def test_the_unparseable_event_fields_reach_the_emitted_line(
    caplog: pytest.LogCaptureFixture,
):
    """Every field the event exists to carry survives both formatters.

    Asserted directly against the allowlist as well as through the formatters,
    because this is the failure the formatter assertions would otherwise report
    as a puzzling "the attribution is missing from the JSON" -- the cause is one
    tuple. Without the registration the record still carries all seven fields
    and every line emitted in production carries none of them, which is the
    whole event reduced to a message string.
    """
    for key in ("tool_call_id", "function_name", "finish_reason", "arguments_len"):
        assert key in _STRUCTURED_LOG_KEYS, (
            f"{key!r} is what locates the broken call; unlisted, both formatters "
            "drop it and the warning names no call at all"
        )

    session = _make_session()
    with caplog.at_level(logging.WARNING):
        await _consume(session.stream(_aiter(_tool_call_stream("{"))))

    (record,) = _unparseable_records(caplog)
    json_line, plain_line = _rendered_lines(record)
    assert json.loads(json_line)["event"] == _UNPARSEABLE_EVENT
    for line in (json_line, plain_line):
        assert "call_eff0b25a44c543059151a2c7" in line
        assert "phone_away" in line
        assert "tool_calls" in line
        assert "invalid_json" in line
        assert "sglang:api:443" in line


@pytest.mark.asyncio
async def test_warning_never_carries_the_argument_content(caplog: pytest.LogCaptureFixture):
    """Tool arguments are user data: the record reports a length, never the text.

    Asserted against the lines both production formatters emit, and against the
    whole record besides, since a key that is merely unlisted today would start
    leaking the moment someone allowlists it.
    """
    secret = '{"path": "/srv/data/quarterly-plan.txt", "note": "canary-must-not-be-logged'
    session = _make_session()
    with caplog.at_level(logging.WARNING):
        await _consume(session.stream(_aiter(_tool_call_stream(secret))))

    records = _unparseable_records(caplog)
    assert len(records) == 1
    rendered = "".join(
        (
            records[0].getMessage(),
            json.dumps(records[0].__dict__, default=str),
            *_rendered_lines(records[0]),
        )
    )
    assert "quarterly-plan" not in rendered
    assert "canary-must-not-be-logged" not in rendered
    assert records[0].arguments_len == len(secret)


@pytest.mark.asyncio
async def test_several_bad_tool_calls_warn_once_each(caplog: pytest.LogCaptureFixture):
    """Each broken call is named individually; a healthy sibling is not."""
    session = _make_session()
    chunks = [
        _tool_call_chunk(
            [
                {"index": 0, "id": "call_a", "function": {"name": "f1", "arguments": "{"}},
                {"index": 1, "id": "call_b", "function": {"name": "f2", "arguments": '{"ok": 1}'}},
                {"index": 2, "id": "call_c", "function": {"name": "f3", "arguments": ""}},
            ],
            finish="tool_calls",
        )
    ]
    with caplog.at_level(logging.WARNING):
        await _consume(session.stream(_aiter(chunks)))

    records = _unparseable_records(caplog)
    assert [(r.tool_call_id, r.reason) for r in records] == [
        ("call_a", "invalid_json"),
        ("call_c", "empty"),
    ]


@pytest.mark.asyncio
async def test_detection_does_not_alter_what_the_client_receives(
    caplog: pytest.LogCaptureFixture,
):
    """Detection only: the SSE bytes and the logged finish_reason are untouched.

    The gateway cannot tell an upstream truncation from a client disconnect from
    a model emitting garbage, so it must not repair the arguments or rewrite
    ``finish_reason`` -- the client keeps seeing exactly what the upstream sent.
    """
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(completions_logger=cl_logger)
    chunks = _tool_call_stream("{")

    with caplog.at_level(logging.WARNING):
        out = await _consume(session.stream(_aiter(chunks)))

    forwarded = [
        json.loads(line[6:])
        for line in out[1:]  # skip the synthesized role chunk
        if line.startswith("data: ")
    ]
    tool_deltas = [
        tc
        for payload in forwarded
        for choice in payload.get("choices") or []
        for tc in choice.get("delta", {}).get("tool_calls") or []
    ]
    assert tool_deltas[-1]["function"]["arguments"] == "{"
    assert [c.get("finish_reason") for p in forwarded for c in p.get("choices") or []][-1] == (
        "tool_calls"
    )

    log_data = cl_logger.schedule_log.call_args.args[1]
    message = log_data["response"]["choices"][0]["message"]
    assert message["tool_calls"][0]["function"]["arguments"] == "{"
    assert log_data["response"]["choices"][0]["finish_reason"] == "tool_calls"
    assert log_data["status_code"] == 200


@pytest.mark.asyncio
async def test_client_disconnect_mid_tool_call_does_not_warn(caplog: pytest.LogCaptureFixture):
    """A disconnect-truncated tool call is the client's doing, not a gateway bug.

    Documented choice: the check runs on the success path only. Aborts are
    common (the abort log line already records them) and their arguments are
    truncated by definition, so warning here would bury the case the event
    exists for -- a stream that ran to completion and still emitted a broken
    call.
    """
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(completions_logger=cl_logger)

    async def _slow():
        yield _tool_call_chunk(
            [{"index": 0, "id": "call_a", "type": "function", "function": {"name": "f"}}]
        )
        yield _tool_call_chunk([{"index": 0, "function": {"arguments": "{"}}])
        await asyncio.sleep(10)  # client goes away mid-arguments

    with caplog.at_level(logging.WARNING):
        gen = session.stream(_slow())
        for _ in range(3):  # role chunk + the two tool-call chunks
            await gen.__anext__()
        with pytest.raises(asyncio.CancelledError):
            await gen.athrow(asyncio.CancelledError())

    assert _unparseable_records(caplog) == []
    # The abort itself is still recorded, so this really did take the abort path.
    assert cl_logger.schedule_log.call_args.args[1]["status_code"] == 499


@pytest.mark.asyncio
async def test_mid_stream_failure_does_not_warn(caplog: pytest.LogCaptureFixture):
    """An upstream exception already explains the truncation, and is already logged."""
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(completions_logger=cl_logger)

    async def _gen():
        yield _tool_call_chunk(
            [{"index": 0, "id": "call_a", "type": "function", "function": {"name": "f"}}]
        )
        yield _tool_call_chunk([{"index": 0, "function": {"arguments": "{"}}])
        raise RuntimeError("upstream blew up")

    with caplog.at_level(logging.WARNING):
        await _consume(session.stream(_gen()))

    assert _unparseable_records(caplog) == []
    assert cl_logger.schedule_log.call_args.args[1]["status_code"] == 500


@pytest.mark.asyncio
async def test_arguments_json_loads_cannot_handle_still_finish_the_stream():
    """The check can never turn a stream that succeeded into one that failed.

    ``json.loads`` answers ~10k nesting levels with ``RecursionError``, which is
    a sibling of ``JSONDecodeError`` rather than a subclass -- and a runaway
    generation emitting thousands of ``[`` reaches that on its own. The check
    runs inside the ``try`` that converts an exception into an error chunk and a
    500 row, so an unhandled one here would append a failure to a response the
    client had already received in full: detection rewriting the outcome it
    exists to observe.
    """
    depth = 20_000
    arguments = "[" * depth + "]" * depth
    with pytest.raises(RecursionError):
        json.loads(arguments)  # the premise of this test, asserted not assumed

    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(completions_logger=cl_logger)
    out = await _consume(session.stream(_aiter(_tool_call_stream(arguments))))

    assert not any('"error"' in chunk for chunk in out)
    log_data = cl_logger.schedule_log.call_args.args[1]
    assert log_data["status_code"] == 200
    message = log_data["response"]["choices"][0]["message"]
    assert message["tool_calls"][0]["function"]["arguments"] == arguments


# ---------------------------------------------------------------------------
# A client that stops reading
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_client_that_stops_reading_stops_the_upstream_reads_and_still_tears_down():
    """The reader runs a bounded way ahead of the client, not to the end of the generation.

    An unbounded queue let the reader drain the whole upstream into memory while
    the client read nothing: about 260 bytes per token for up to an hour.
    """
    from serving.stream import STREAM_QUEUE_MAX_ITEMS, make_stream_chunk

    session = _make_session()
    produced = 0
    closed = False

    async def upstream():
        nonlocal produced, closed
        try:
            for _ in range(5_000):
                produced += 1
                yield make_stream_chunk(model="gpt-4", content="token")
                await asyncio.sleep(0)
            yield "data: [DONE]\n\n"
        finally:
            closed = True

    frames = session.stream(upstream())
    await frames.__anext__()  # the client reads one frame, then stops reading
    for _ in range(500):
        await asyncio.sleep(0)
    assert produced <= STREAM_QUEUE_MAX_ITEMS + 4

    await asyncio.wait_for(frames.aclose(), timeout=2)  # then goes away
    assert closed  # the upstream request was ended, not left to the collector


@pytest.mark.anyio
async def test_stream_warmup_notice_classifies_transient_through_finalizer():
    """The streaming finalizer must hand the real text to the classifier.

    Regression for the review's C1 follow-up: the handler used to pass no
    response body at all, so a warmup notice streamed with output tokens
    classified PROGRESS and warmed prefix memory. This drives the real
    StreamSession._finalize_success path and asserts the observation the
    router receives is TRANSIENT_NO_PROGRESS.
    """
    from routing.completion_outcome import CompletionOutcome
    from serving.stream import StreamText

    session = _make_session()
    # What the stream accumulated; ``_final_text`` reads it.
    session._text = StreamText(
        "The model is starting up - this takes about 120 seconds. Please wait..."
    )
    session._reasoning = StreamText()
    session._finish_reason_for_db = "stop"
    session._usage_data = {"prompt_tokens": 10, "completion_tokens": 20}
    session._messages = [{"role": "user", "content": "hi"}]
    session._params = {"stream": True}
    session._metadata = {}
    session._request_payload = None
    session._get_adapter_config_for_provider = lambda _p, _b: None
    session._adapter_routing = False
    session._log_store = None  # skip DB scheduling
    session._suppress_synthetic_logging = True  # skip DB log
    session._response_model = None

    captured: dict[str, Any] = {}

    def _record(
        active_router,
        model_id,
        routing,
        *,
        request_id,
        ttft_ms,
        total_latency_ms,
        prompt_tokens,
        completion_tokens,
        success,
        cached_tokens=None,
        response_body=None,
    ):
        captured.update(
            success=success,
            response_body=response_body,
            completion_tokens=completion_tokens,
        )

    session._completions_logger = SimpleNamespace(
        record_routing_observation=_record,
        schedule_log=lambda *a, **k: None,
        build_db_params=lambda params, provider, base_url, get_cfg: params,
    )

    await session._finalize_success()

    body = captured["response_body"]
    assert isinstance(body, dict), "finalizer must pass the structured body"
    message = body["choices"][0]["message"]
    assert "starting up" in (message.get("content") or "")

    outcome = CompletionsLogger.classify_outcome(
        success=captured["success"], response_body=body, usage={"completion_tokens": 20}
    )
    assert outcome is CompletionOutcome.TRANSIENT_NO_PROGRESS


# -- the charge a usage chunk states (serving.servers.usage_billing) --------------------


async def test_a_usage_chunk_states_the_charge_its_stream_is_then_charged():
    session = _make_session()
    session._cost_tracker.quote = MagicMock(return_value=0.0042)
    chunks = [
        _routing_chunk("openai"),
        _content_chunk("gpt-4", "hi"),
        _usage_chunk("gpt-4", {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}),
        "data: [DONE]\n\n",
    ]

    out = await _consume(session.stream(_aiter(chunks)))

    usage = next(json.loads(c[6:])["usage"] for c in out if '"usage"' in c)
    assert usage["cost_usd"] == 0.0042
    # Quoted from the usage the stream is charged for, on its routing.
    quoted = session._cost_tracker.quote.call_args.kwargs
    assert quoted["usage"]["prompt_tokens"] == 7
    assert quoted["routing"].provider == "openai"
    charged = session._cost_tracker.schedule_increment.await_args.kwargs
    assert (charged["prompt_tokens"], charged["completion_tokens"]) == (7, 3)


async def test_a_quote_that_fails_leaves_the_stream_and_its_charge_alone(caplog):
    session = _make_session()
    session._cost_tracker.quote = MagicMock(side_effect=RuntimeError("pricing broke"))
    chunks = [
        _routing_chunk("openai"),
        _content_chunk("gpt-4", "hi"),
        _usage_chunk("gpt-4", {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}),
        "data: [DONE]\n\n",
    ]

    with caplog.at_level(logging.WARNING):
        out = await _consume(session.stream(_aiter(chunks)))

    assert not any('"error"' in c for c in out)
    assert out[-1] == "data: [DONE]\n\n"
    usage = next(json.loads(c[6:])["usage"] for c in out if '"usage"' in c)
    assert "cost_usd" not in usage
    session._cost_tracker.schedule_increment.assert_awaited_once()
    assert any(record.__dict__.get("event") == "usage_billing_failed" for record in caplog.records)


async def test_a_stream_without_its_routing_yet_quotes_nothing():
    # Nothing would be charged without the attempt's routing (_finalize_success).
    session = _make_session()
    session._cost_tracker.quote = MagicMock(return_value=0.5)
    chunks = [
        _content_chunk("gpt-4", "hi"),
        _usage_chunk("gpt-4", {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}),
        "data: [DONE]\n\n",
    ]

    out = await _consume(session.stream(_aiter(chunks)))

    usage = next(json.loads(c[6:])["usage"] for c in out if '"usage"' in c)
    assert "cost_usd" not in usage
    session._cost_tracker.quote.assert_not_called()


async def test_usage_repeated_on_every_chunk_reads_the_spend_once_and_ends_on_the_charge():
    """Some upstreams attach a running usage to every chunk (vLLM's continuous stats)."""
    from serving.spend_ledger import SpendCheck, SpendLedger

    class _CountingLedger(SpendLedger):
        reads = 0

        def recorded_costs(self, check):
            type(self).reads += 1
            return super().recorded_costs(check)

    session = _make_session()
    session._spend_check = SpendCheck(
        ledger=_CountingLedger(object()),
        user_id="user-1",
        key_id=None,
        read_at=time.monotonic(),
        account_quota_usd=10.0,
        account_spent_usd=1.0,
    )
    session._cost_tracker.quote = MagicMock(
        side_effect=lambda *, routing, usage: usage["prompt_tokens"] / 1000
    )
    chunks = [_routing_chunk("openai")]
    for completion in (1, 2, 3):
        chunks.append(_content_chunk("gpt-4", "x"))
        chunks.append(
            _usage_chunk(
                "gpt-4",
                {
                    "prompt_tokens": 7,
                    "completion_tokens": completion,
                    "total_tokens": 7 + completion,
                },
            )
        )
    chunks.append("data: [DONE]\n\n")

    out = await _consume(session.stream(_aiter(chunks)))

    usages = [json.loads(c[6:])["usage"] for c in out if '"usage"' in c]
    assert [u["completion_tokens"] for u in usages] == [1, 2, 3]
    assert all(u["cost_usd"] == 0.007 for u in usages)
    assert [u["quota"]["spent_usd"] for u in usages] == [1.007, 1.007, 1.007]
    assert _CountingLedger.reads == 1
    # The last usage chunk's is the one the stream is charged for.
    last_quote = session._cost_tracker.quote.call_args.kwargs["usage"]
    charged = session._cost_tracker.schedule_increment.await_args.kwargs
    assert (charged["prompt_tokens"], charged["completion_tokens"]) == (7, 3)
    assert (last_quote["prompt_tokens"], last_quote["completion_tokens"]) == (7, 3)
