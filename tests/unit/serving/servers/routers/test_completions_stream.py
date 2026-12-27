"""Tests for ``StreamSession``."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from serving.servers.routers.completions_cost import CostTracker, PricingLookup
from serving.servers.routers.completions_logging import CompletionsLogger
from serving.servers.routers.completions_stream import (
    _TTFTTracker,
    _unparseable_tool_call_arguments,
)
from serving.servers.routers.routing_info import RoutingInfo
from serving.storage.utils import calculate_cost
from serving.utils import context as req_ctx
from serving.utils.errors import is_caller_error_status
from serving.utils.logging import JsonFormatter, PlainFormatter
from tests.fixtures.completions import (
    _make_session,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


async def _aiter(items: list[Any]) -> AsyncIterator[Any]:
    for item in items:
        yield item


async def _consume(stream: AsyncIterator[Any]) -> list[Any]:
    return [chunk async for chunk in stream]


def _content_chunk(model: str, content: str, finish: str | None = None) -> dict[str, Any]:
    return {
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


def _usage_chunk(model: str, usage: dict[str, int]) -> dict[str, Any]:
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 1234567890,
        "model": model,
        "choices": [],
        "usage": usage,
    }


def _routing_chunk(provider: str, *, fallback: bool = False) -> dict[str, Any]:
    """Synthetic ``_routing`` chunk mirroring ``routing.telemetry.routing_chunk``."""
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
    return {"choices": [], "_routing": routing}


# ---------------------------------------------------------------------------
# ToolCallAccumulator
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _TTFTTracker
# ---------------------------------------------------------------------------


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
    # Measured from the restart, not the original reference.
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
async def test_two_completions_do_not_share_an_id():
    """Unique between completions is the other half of the same contract."""
    ids = []
    for _ in range(2):
        session = _make_session()
        out = await _consume(session.stream(_aiter([_content_chunk("gpt-4", "hi")])))
        ids.append(out[0]["id"])

    assert ids[0] != ids[1]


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

    def _tc_chunk(deltas: list[dict[str, Any]], finish: str | None = None) -> dict[str, Any]:
        return {
            "id": "x",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gpt-4",
            "choices": [{"index": 0, "delta": {"tool_calls": deltas}, "finish_reason": finish}],
        }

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
async def test_finalization_does_not_restore_invalid_cache_usage():
    """The persisted usage stays normalized when an invalid cache field is stripped."""
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(completions_logger=cl_logger)
    routed_chunk = {
        "id": "x",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "gpt-4",
        "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}],
        "_routing": {"provider": "openai", "base_url": "https://api.openai.com/v1"},
    }
    invalid_usage = _usage_chunk(
        "gpt-4",
        {"prompt_tokens": 5, "completion_tokens": 2, "cache_read_tokens": True},
    )

    await _consume(session.stream(_aiter([routed_chunk, invalid_usage])))

    log_data = cl_logger.schedule_log.call_args.args[1]
    assert log_data["usage"] == {"prompt_tokens": 5, "completion_tokens": 2}


# ---------------------------------------------------------------------------
# StreamSession — TTFT
# ---------------------------------------------------------------------------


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
async def test_a_row_served_by_its_first_upstream_gains_no_entry_ttft():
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
    assert "ttft_from_entry_ms" not in log_data["metadata"]


def _adapter_final_chunk(provider: str) -> dict[str, Any]:
    """Final chunk carrying the adapter's own ``_routing`` block, as openai_compat emits."""
    return {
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


@pytest.mark.asyncio
async def test_router_routing_keys_survive_the_adapters_own_routing_block():
    """``fallback`` / ``failed_attempts`` / ``offload`` must reach the request log.

    The router announces each attempt with its own block, and the adapter then
    ends the stream with a ``_routing`` block of its own. Keeping only the last
    block used to drop every router-owned key from a streamed request's log.
    """
    cl_logger = MagicMock(spec=CompletionsLogger)
    session = _make_session(completions_logger=cl_logger)
    offload_attempt = _routing_chunk("anthropic", fallback=True)
    offload_attempt["_routing"]["offload"] = "queue_wait"
    chunks = [
        _routing_chunk("openai"),
        offload_attempt,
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
    last_resort_primary = _routing_chunk("openai")
    last_resort_primary["_routing"]["offload"] = "last_resort"
    chunks = [
        last_resort_primary,
        _routing_chunk("anthropic", fallback=True),
        _content_chunk("gpt-4", "hello"),
        _adapter_final_chunk("anthropic"),
    ]
    await _consume(session.stream(_aiter(chunks)))

    metadata = cl_logger.schedule_log.call_args.args[1]["metadata"]
    assert "offload" not in metadata
    assert metadata["fallback"] is True


# ---------------------------------------------------------------------------
# StreamSession — tool calls
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# StreamSession — error path
# ---------------------------------------------------------------------------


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
async def test_empty_stream_still_answers_with_the_role_chunk():
    session = _make_session()
    out = await _consume(session.stream(_aiter([])))
    assert len(out) == 1
    assert out[0]["choices"][0]["delta"] == {"role": "assistant"}
    assert session.yielded_first_chunk is True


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


# ---------------------------------------------------------------------------
# StreamSession — non-JSON / [DONE] passthrough
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# StreamSession — the structured event StreamFailureRateRule alerts on
# ---------------------------------------------------------------------------


# StreamSession — producer-side tool-call argument checking
#
# A tool call whose ``function.arguments`` is not a JSON object is one the
# client cannot execute and, once it is in the conversation history, one that
# local sglang answers with a hard 400 on every following turn. These cover the
# end-of-stream detection that makes the gateway emitting one visible.
# ---------------------------------------------------------------------------

_UNPARSEABLE_EVENT = "tool_call_arguments_unparseable"


def _tool_call_chunk(deltas: list[dict[str, Any]], finish: str | None = None) -> dict[str, Any]:
    return {
        "id": "x",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "gpt-4",
        "choices": [{"index": 0, "delta": {"tool_calls": deltas}, "finish_reason": finish}],
    }


def _tool_call_stream(
    arguments: str,
    *,
    name: str = "phone_away",
    call_id: str = "call_eff0b25a44c543059151a2c7",
    finish: str = "tool_calls",
) -> list[dict[str, Any]]:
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
        chunk
        for chunk in out[1:]  # skip the synthesized role chunk
        if isinstance(chunk, dict)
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

    assert not any(
        ("error" in chunk if isinstance(chunk, dict) else '"error"' in chunk) for chunk in out
    )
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


# -- the charge a usage chunk states (serving.servers.usage_billing) --------------------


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

    assert not any(("error" in c if isinstance(c, dict) else '"error"' in c) for c in out)
    assert out[-1] == "data: [DONE]\n\n"
    usage = next(c["usage"] for c in out if isinstance(c, dict) and "usage" in c)
    assert "cost_usd" not in usage
    session._cost_tracker.charge.assert_called_once()
    assert any(record.__dict__.get("event") == "usage_billing_failed" for record in caplog.records)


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

    usages = [c["usage"] for c in out if isinstance(c, dict) and "usage" in c]
    assert [u["completion_tokens"] for u in usages] == [1, 2, 3]
    assert all(u["cost_usd"] == 0.007 for u in usages)
    assert [u["quota"]["spent_usd"] for u in usages] == [1.007, 1.007, 1.007]
    assert _CountingLedger.reads == 1
    # The last usage chunk's is the one the stream is charged for.
    last_quote = session._cost_tracker.quote.call_args.kwargs["usage"]
    charged = session._cost_tracker.charge.call_args.kwargs
    assert (charged["prompt_tokens"], charged["completion_tokens"]) == (7, 3)
    assert (last_quote["prompt_tokens"], last_quote["completion_tokens"]) == (7, 3)


# -- the log row and the spend ledger agree on what a stream cost (#1826) ---------------

_USAGE = {"prompt_tokens": 1200, "completion_tokens": 30, "total_tokens": 1230}
_PRICES = {
    "openai": {"prompt": "10", "completion": "40"},
    "deepseek": {"prompt": "2", "completion": "8"},
    "unpriced": None,
}


def _priced_routes(model: str) -> dict[str, Any]:
    """A route table serving *model* from each provider of ``_PRICES``."""
    adapters = [
        (
            SimpleNamespace(
                config=SimpleNamespace(
                    provider=provider,
                    base_url=f"https://api.{provider}.example/v1",
                    endpoint_id=f"{provider}:api:443",
                    pricing=pricing,
                )
            ),
            1.0,
        )
        for provider, pricing in _PRICES.items()
    ]
    return {model: SimpleNamespace(adapters=adapters)}


@pytest.mark.parametrize(
    ("in_context", "announced", "served_by"),
    [
        ("deepseek", None, "deepseek"),
        ("deepseek", "openai", "openai"),
        ("unpriced", None, "unpriced"),
        ("router", None, "router"),
        (None, None, "router"),
    ],
    ids=["context-only", "block-over-context", "unpriced", "sentinel", "nobody-named"],
)
async def test_the_row_the_ledger_and_the_quote_state_one_cost(in_context, announced, served_by):
    """Whoever named the upstream, a ``_routing`` block or the request context alone.

    A context-only stream used to log a priced row that the ledger never saw.
    """
    op_store = MagicMock()
    op_store.increment_user_cost = AsyncMock()
    pricing = PricingLookup(router=SimpleNamespace(routes=_priced_routes("m")))
    tracker = CostTracker(op_store=op_store, pricing=pricing)
    session = _make_session(
        cost_tracker=tracker,
        pricing_lookup=pricing,
        routing=RoutingInfo(request_id="rid-1", model="m"),
    )
    chunks = [_content_chunk("m", "hi", finish="stop"), _usage_chunk("m", _USAGE)]
    if announced:
        chunks.insert(0, _routing_chunk(announced))

    with req_ctx.push(**({"provider": in_context} if in_context else {})):
        out = await _consume(session.stream(_aiter(chunks)))
    for task in list(tracker._background_tasks):
        await task

    expected = calculate_cost(_USAGE, _PRICES.get(served_by))
    row = session._completions_logger.schedule_log.call_args.args[1]
    assert row["provider"] == served_by
    assert calculate_cost(row["usage"], row["pricing"]) == expected
    charged = [call.args[1] for call in op_store.increment_user_cost.call_args_list]
    assert charged == ([] if expected is None else [pytest.approx(expected)])
    usage = next(c["usage"] for c in out if isinstance(c, dict) and "usage" in c)
    assert usage.get("cost_usd") == (None if expected is None else pytest.approx(expected))


async def test_a_failure_nobody_attributed_names_the_attempt_that_took_over():
    """After a fallback, the error row names the last upstream, not the first."""

    async def _fails_after_a_fallback() -> AsyncIterator[Any]:
        yield _routing_chunk("openai")
        yield _routing_chunk("deepseek", fallback=True)
        exc = RuntimeError("boom")
        exc._routing = {"provider": "router"}  # type: ignore[attr-defined]
        raise exc

    session = _make_session()
    await _consume(session.stream(_fails_after_a_fallback()))

    assert session.error_provider == "deepseek"
    row = session._completions_logger.schedule_log.call_args.args[1]
    assert row["provider"] == "deepseek"


# ---------------------------------------------------------------------------
# StreamSession -- a failed stream, and a request the stream refused (#2107)
#
# ``StreamFailureRateRule`` counts ``stream_failed`` events: streams that failed
# on their own. A request refused for its own fault (a 400, 413 or 422)
# is answered the same way but logged once at INFO, with no traceback and no
# ``stream_failed`` event, so a client repeating a bad request cannot page
# about a healthy model.
# ---------------------------------------------------------------------------

_STREAM_LOGGER = "serving.servers.routers.completions_stream"


async def _raising(exc: BaseException) -> AsyncIterator[str]:
    raise exc
    yield ""  # pragma: no cover - makes this an async generator


def _upstream_error(status: int) -> aiohttp.ClientResponseError:
    return aiohttp.ClientResponseError(
        request_info=MagicMock(real_url="http://upstream.test/v1/chat/completions"),
        history=(),
        status=status,
        message="refused",
    )


def _events(caplog: pytest.LogCaptureFixture, event: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "event", None) == event]


@pytest.mark.parametrize(
    ("status", "callers"),
    [
        *[(status, True) for status in (400, 413, 422)],
        *[(status, False) for status in (401, 404, 429, 500, 200)],
    ],
)
def test_only_a_malformed_too_large_or_unprocessable_request_is_the_callers_fault(
    status: int, callers: bool
):
    """An upstream 401/402/403/404 rejects the gateway's key, account or model id."""
    assert is_caller_error_status(status) is callers


@pytest.mark.asyncio
async def test_a_request_the_upstream_refused_logs_no_stream_failure(
    caplog: pytest.LogCaptureFixture,
):
    session = _make_session()
    with caplog.at_level(logging.INFO, logger=_STREAM_LOGGER):
        out = await _consume(session.stream(_raising(_upstream_error(400))))

    assert any(isinstance(c, dict) and c.get("error", {}).get("code") == 400 for c in out)
    assert not _events(caplog, "stream_failed")
    (refused,) = _events(caplog, "stream_refused")
    assert refused.levelno == logging.INFO
    assert refused.exc_info is None
    assert (refused.model, refused.error_type) == ("gpt-4", "ClientResponseError")
    assert not [
        r for r in caplog.records if r.name == _STREAM_LOGGER and r.levelno >= logging.ERROR
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [_upstream_error(502), RuntimeError("boom")],
    ids=["upstream-502", "gateway-crash"],
)
async def test_a_stream_that_failed_still_logs_a_failure_with_its_traceback(
    caplog: pytest.LogCaptureFixture, exc: BaseException
):
    session = _make_session()
    with caplog.at_level(logging.INFO, logger=_STREAM_LOGGER):
        await _consume(session.stream(_raising(exc)))

    assert not _events(caplog, "stream_refused")
    (failed,) = _events(caplog, "stream_failed")
    assert failed.levelno == logging.ERROR
    assert failed.exc_info is not None
    assert failed.error_type == type(exc).__name__


@pytest.mark.asyncio
async def test_wire_bytes_batching_coalesces_ready_chunks_and_stops_before_error():
    """Drain batching coalesces bursty queued frames while delivering all valid chunks before errors."""
    session = _make_session()

    async def burst_then_fail():
        for i in range(10):
            yield {
                "id": "up-1",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "gpt-4",
                "choices": [{"index": 0, "delta": {"content": f"t{i}"}, "finish_reason": None}],
            }
        raise RuntimeError("upstream burst failure")

    gen = session.stream(burst_then_fail())
    first = await gen.__anext__()
    assert isinstance(first, dict)
    assert first["choices"][0]["delta"] == {"role": "assistant"}

    # Enable wire bytes batching right after prime(), matching ChatStream.wire_frames().
    session.enable_wire_bytes_batching()
    # Let the background reader fill the queue so multiple chunks + the exception wait together.
    await asyncio.sleep(0.02)

    raw_items: list[Any] = []
    async for item in gen:
        raw_items.append(item)

    # First post-commit item is unbatched dict; steady-state items are coalesced bytes;
    # error frame is delivered AFTER all 10 valid chunks.
    assert any(isinstance(item, bytes) and item.count(b"\n\n") >= 2 for item in raw_items)
    wire = b"".join(
        item
        if isinstance(item, bytes)
        else (f"data: {json.dumps(item)}\n\n".encode() if isinstance(item, dict) else item.encode())
        for item in raw_items
    ).decode("utf-8")
    tokens = []
    saw_error = False
    for frame in wire.split("\n\n"):
        if not frame.startswith("data: "):
            continue
        payload = json.loads(frame[6:])
        if "error" in payload:
            saw_error = True
        elif payload.get("choices"):
            c = payload["choices"][0].get("delta", {}).get("content")
            if c:
                assert not saw_error, "valid token arrived after error frame"
                tokens.append(c)
    assert tokens == [f"t{i}" for i in range(10)]
    assert saw_error


@pytest.mark.asyncio
async def test_wire_bytes_batching_flushes_prior_frames_before_mid_batch_type_error():
    """A malformed non-str content delta inside a burst must not drop earlier valid frames."""
    session = _make_session()

    async def burst_with_bad_delta():
        for i in range(4):
            yield {
                "id": "up-1",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "gpt-4",
                "choices": [{"index": 0, "delta": {"content": f"ok{i}"}, "finish_reason": None}],
            }
        yield {
            "id": "up-1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gpt-4",
            "choices": [{"index": 0, "delta": {"content": 12345}, "finish_reason": None}],
        }

    gen = session.stream(burst_with_bad_delta())
    _role = await gen.__anext__()
    session.enable_wire_bytes_batching()
    await asyncio.sleep(0.02)

    raw_items = [item async for item in gen]
    wire = b"".join(
        item
        if isinstance(item, bytes)
        else (f"data: {json.dumps(item)}\n\n".encode() if isinstance(item, dict) else item.encode())
        for item in raw_items
    ).decode("utf-8")
    tokens = []
    saw_error = False
    for frame in wire.split("\n\n"):
        if not frame.startswith("data: "):
            continue
        payload = json.loads(frame[6:])
        if "error" in payload:
            saw_error = True
        elif payload.get("choices"):
            c = payload["choices"][0].get("delta", {}).get("content")
            if c:
                assert not saw_error
                tokens.append(c)
    assert tokens == ["ok0", "ok1", "ok2", "ok3"]
    assert saw_error
