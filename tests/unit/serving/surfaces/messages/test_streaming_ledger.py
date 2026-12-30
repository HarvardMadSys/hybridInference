"""Unit tests for closure-free Messages streaming state machine and ledger."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from serving.adapters.upstream_limiter import EngineDeclined
from serving.servers.routers.anthropic_messages import MessagesError, MessagesStream
from serving.surfaces.messages import streaming
from serving.surfaces.messages.settlement import MessagesSettlementContext
from serving.surfaces.messages.streaming import (
    MessagesStreamLedger,
    MessagesStreamRequest,
    account_messages_sse_events,
    build_messages_stream,
)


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


def test_streaming_module_has_zero_closures_and_slotted_ledger() -> None:
    freevars = _collect_max_freevars(Path(streaming.__file__))
    assert all(len(v) <= 2 for v in freevars.values()), freevars
    assert freevars == {}

    ledger = MessagesStreamLedger()
    assert not hasattr(ledger, "__dict__")
    assert ledger.stream_status_code == 200
    assert ledger.sent_frames is False


def _sse_event(event_type: str, data: dict[str, Any]) -> bytes:
    return f"event: {event_type}\ndata: {json.dumps(data)}\n\n".encode()


def _make_stream_request(
    *,
    stream_fn: Any,
    host_module: Any,
    admission_spill: Any = None,
    serve_on_cloud_fn: Any = None,
    timeout_probe: Any = None,
) -> tuple[MessagesStreamRequest, MagicMock, MagicMock, list[tuple[str, dict[str, Any]]]]:
    health_registry = MagicMock()
    prefill_load = MagicMock()
    failures: list[tuple[str, dict[str, Any]]] = []
    adapter = SimpleNamespace(
        native_format="anthropic",
        config=SimpleNamespace(
            id="claude-sonnet-4-6",
            provider="anthropic",
            pricing={"prompt": "3", "completion": "15"},
        ),
        stream_messages=stream_fn,
    )
    settlement = MessagesSettlementContext(
        request_id="req-stream-1",
        canonical="claude-sonnet-4-6",
        served_model_id="claude-sonnet-4-6",
        start=time.time() - 0.02,
        metadata={"surface": "anthropic_messages", "endpoint_id": "claude:ant"},
        params_for_log={"stream": True},
        messages_for_log=[{"role": "user", "content": "hi"}],
        request_payload_for_log={
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": "hi"}],
        },
        adapter=adapter,
        effective_router_exec=SimpleNamespace(routes={}),
        router_dispatched=False,
        observation_router=None,
        is_synthetic_probe=False,
        is_shadow=False,
        log_store=object(),
        op_store=None,
        user_id="u-1",
        completions_logger=SimpleNamespace(schedule_log=lambda *_: None),
        host_module=host_module,
    )
    req = MessagesStreamRequest(
        request_id="req-stream-1",
        start=settlement.start,
        canonical="claude-sonnet-4-6",
        asked_model="claude-sonnet-4-6",
        dispatch_body={"model": "claude-sonnet-4-6", "stream": True},
        dispatch_target=adapter,
        dispatch_endpoint_id="claude:ant",
        dispatch_claim="claim-1",
        adapter=adapter,
        dispatcher=None,
        owns_endpoint_lifecycle=True,
        health_registry=health_registry,
        prefill_load=prefill_load,
        prefill_messages=[{"role": "user", "content": "hi"}],
        prefill_tools=None,
        prefill_tokens=12,
        begin_prefill_fn=lambda: "lease-1",
        record_failure_fn=lambda ep, **kw: failures.append((ep, kw)),
        forwarded_headers={},
        auto_selection=None,
        all_served_names=frozenset(),
        resolved=None,
        carry=None,
        admission_spill=admission_spill,
        admission_terms={},
        security_gate=None,
        gate_model_id="claude-sonnet-4-6",
        caller_role_for_gate="free",
        model_role_exempt=False,
        is_shadow_dispatch=False,
        timeout_probe=timeout_probe,
        settlement=settlement,
        error_factory=lambda status, message, **kw: MessagesError(
            status=status,
            message=message,
            error_type=kw.get("error_type", "api_error"),
            headers=kw.get("headers"),
        ),
        serve_on_cloud_fn=serve_on_cloud_fn,
        host_module=host_module,
    )
    return req, health_registry, prefill_load, failures


def test_account_messages_sse_events_records_first_content_and_midstream_error() -> None:
    rows: list[dict[str, Any]] = []
    host = SimpleNamespace(_schedule_log_store_task=lambda **kw: rows.append(kw))
    req, health, prefill, failures = _make_stream_request(
        stream_fn=lambda *a, **k: None, host_module=host
    )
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
    # Health success and prefill confirmation fire exactly once on the first content delta.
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
    assert len(failures) == 1
    assert failures[0][1]["reason"] == "messages_stream_error_event"


@pytest.mark.asyncio
async def test_streaming_happy_path_and_host_module_monkeypatches() -> None:
    logged_rows: list[dict[str, Any]] = []
    host = SimpleNamespace(
        _KEEPALIVE_INTERVAL=15,
        _MAX_STREAM_IDLE=240,
        _MAX_FIRST_FRAME_IDLE=300,
        _schedule_log_store_task=lambda **kw: logged_rows.append(kw),
    )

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

    req, health, prefill, failures = _make_stream_request(
        stream_fn=_fake_upstream, host_module=host
    )
    execution = SimpleNamespace(handoff=lambda s: s)
    ms = build_messages_stream(req, execution=execution, stream_cls=MessagesStream)

    received = b"".join([frame async for frame in ms.frames])
    assert b"Hello stream!" in received
    assert failures == []
    health.record_success.assert_called_once()
    health.end_dispatch.assert_called_once_with("claim-1")
    prefill.release.assert_any_call("lease-1")
    assert len(logged_rows) == 1
    assert logged_rows[0]["status_code"] == 200
    assert logged_rows[0]["usage"] == {"input_tokens": 14, "output_tokens": 6}
    assert logged_rows[0]["ttft_ms"] is not None


@pytest.mark.asyncio
async def test_streaming_keepalive_idle_timeout_and_nimbus_spillover() -> None:
    logged_rows: list[dict[str, Any]] = []
    host = SimpleNamespace(
        _KEEPALIVE_INTERVAL=0.01,
        _MAX_STREAM_IDLE=0.025,
        _MAX_FIRST_FRAME_IDLE=0.025,
        _schedule_log_store_task=lambda **kw: logged_rows.append(kw),
    )

    async def _stalled_upstream(body: dict[str, Any], **kw):
        await asyncio.sleep(10)
        yield b""  # pragma: no cover

    req, health, _prefill, failures = _make_stream_request(
        stream_fn=_stalled_upstream, host_module=host
    )
    execution = SimpleNamespace(handoff=lambda s: s)
    ms = build_messages_stream(req, execution=execution, stream_cls=MessagesStream)

    frames = [frame async for frame in ms.frames]
    joined = b"".join(frames)
    assert b": keepalive\n\n" in joined
    assert b"event: error\n" in joined
    assert len(failures) == 1
    assert failures[0][1]["reason"] == "messages_stream_idle"
    assert logged_rows[-1]["status_code"] == 504
    assert logged_rows[-1]["charge"] is False
    health.end_dispatch.assert_called_once_with("claim-1")

    # Nimbus pre-first-frame EngineDeclined spills cleanly to serve_on_cloud_fn without logging error
    logged_rows.clear()
    spill = SimpleNamespace(offload="last_resort")

    async def _declining_upstream(body: dict[str, Any], **kw):
        if False:
            yield b""  # make async generator
        raise EngineDeclined("queue_full")

    async def _cloud_fallback(sp: Any, fork_source: Any) -> MessagesError:
        assert sp.offload == "queue_full"
        assert fork_source is ms_spill
        return MessagesError(status=503, message="Cloud overloaded", error_type="overloaded_error")

    req_spill, health_spill, _prefill_spill, failures_spill = _make_stream_request(
        stream_fn=_declining_upstream,
        host_module=host,
        admission_spill=spill,
        serve_on_cloud_fn=_cloud_fallback,
    )
    ms_spill = build_messages_stream(req_spill, execution=execution, stream_cls=MessagesStream)
    spill_out = b"".join([frame async for frame in ms_spill.frames])
    assert b"Cloud overloaded" in spill_out
    assert failures_spill == []
    # First pass did not log a row of its own when spilled
    assert logged_rows == []
    health_spill.end_dispatch.assert_called_once_with("claim-1")
