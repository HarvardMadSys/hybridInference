"""Unit & loopback tests for PR 5 protocols, input profiles, reconciliation, and fault streams."""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from benchmark.cli import _protocol_run_passed, main as bench_cli_main, parse_args_to_run_spec
from benchmark.common import probe as bench_probe
from benchmark.common.cluster import EngineInfo
from benchmark.common.config import RunSpec, preset_run_spec
from benchmark.common.probe import _SamplePhaseObserver
from benchmark.common.protocol_suite import (
    _transport_ok,
    audit_protocol_case_records,
    verify_disconnect_estimation,
    verify_mock_received_tools,
    verify_reasoning_result,
    verify_trailing_fulltext_result,
    verify_truncation_result,
)
from benchmark.common.protocols import (
    SUPPORTED_PROTOCOLS,
    StreamingPrefixTracker,
    build_protocol_request,
    compare_protocol_parity,
    direct_calibration_protocol,
    expected_log_surface,
    expected_mock_tool_summaries,
    measure_input_profile,
    serialize_protocol_body,
    summarize_context_overhead,
    validate_input_profile_name,
    validate_json_response,
    validate_protocol_name,
    validate_sse_stream,
    write_payload_template,
)
from benchmark.common.reconcile import UsageContract, estimate_cancelled_usage, reconcile_trial
from benchmark.common.report import (
    build_manifest,
    build_reproduce_command,
    build_streaming_trial_record,
    render_summary_markdown,
    write_run_bundle,
)
from benchmark.compare import compare_runs
from serving.adapters.anthropic_translator import (
    OpenAIToAnthropicStreamTranslator,
    anthropic_request_to_openai,
    openai_response_to_anthropic,
)
from serving.servers.routers.anthropic_messages import _estimate_request_input_tokens
from serving.servers.routers.completions_logging import CompletionsLogger
from serving.storage.pools import DatabaseBusyError
from serving.utils import context, tokens
from tests.fixtures.go_engine import go_engine

if TYPE_CHECKING:
    from collections.abc import Iterator


# ---------------------------------------------------------------------------
# Shared test builders (reused across protocol, reconciliation, CLI & loopback tests)
# ---------------------------------------------------------------------------


def _oai_sse(delta: dict[str, Any], *, finish_reason: str | None = None) -> bytes:
    payload = {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    return f"data: {json.dumps(payload)}\n\n".encode()


def _oai_usage_sse(prompt: int, completion: int) -> bytes:
    payload = {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "choices": [],
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
        },
    }
    return f"data: {json.dumps(payload)}\n\n".encode()


def _translate_oai_chunks(
    oai_chunks: list[tuple[int, bytes]],
    *,
    model: str = "bench-chat",
    input_estimate: int = 16,
    abort: bool = False,
) -> list[tuple[int, bytes]]:
    """Run OpenAI SSE chunks through the REAL gateway OpenAIToAnthropicStreamTranslator."""
    translator = OpenAIToAnthropicStreamTranslator(
        model=model, input_tokens_estimate=input_estimate
    )
    out: list[tuple[int, bytes]] = []
    last_ts = 0
    for ts_us, raw in oai_chunks:
        last_ts = ts_us
        for line in raw.splitlines():
            if not line.startswith(b"data:"):
                continue
            trimmed = line[5:].strip()
            if trimmed == b"[DONE]":
                out.extend((ts_us, frame) for frame in translator.finalize())
            elif trimmed:
                out.extend((ts_us, frame) for frame in translator.feed(json.loads(trimmed)))
    if abort:
        out.extend((last_ts, frame) for frame in translator.abort())
    return out


def _make_engine_info(binary_path: Path = Path("/tmp/engine")) -> EngineInfo:
    return EngineInfo(
        mode="source",
        binary_path=binary_path,
        binary_sha256="a" * 64,
        build_version="test",
        built_source_sha256="b" * 64,
        built_git_commit="abc",
        current_source_sha256="b" * 64,
        current_git_commit="abc",
        source_matches=True,
        go_version="go1.25",
        goos="linux",
        goarch="amd64",
    )


def _make_drain_ok(mock_total_requests: int = 1) -> dict[str, Any]:
    return {
        "reservations_after": 0,
        "progress_reserved": 0,
        "ledgers": [{"finished": True, "confirmed": True}],
        "log_queue": {
            "qsize": 0,
            "dropped_window": 0,
            "failed_window": 0,
            "post_drain_dropped_window": 0,
            "post_drain_failed_window": 0,
        },
        "logs_finished": True,
        "upstream_http_acquired": 0,
        "request_pool_in_use": 0,
        "mock_active_streams": 0,
        "mock_total_requests": mock_total_requests,
        "mock_dropped_timings": 0,
        "mock_dropped_events": 0,
    }


def _make_reconcile_case(
    *,
    bench_id: str = "req-0",
    log_id: str | None = None,
    protocol: str = "messages",
    surface: str | None = "__default__",
    status_code: int = 200,
    result: str = "ok",
    frames_seen: int = 4,
    prompt_tokens: int = 16,
    completion_tokens: int = 4,
    estimated: bool = False,
    cancelled_entry: dict[str, Any] | None = None,
    charge_override: dict[str, Any] | None = None,
    contract: UsageContract | None = None,
    day: str = "2026-12-27",
) -> dict[str, Any]:
    """Build a valid single-request ``reconcile_trial`` kwargs bundle with clean overrides."""
    eff_log_id = log_id or ("amsg_001" if protocol == "messages" else bench_id)
    eff_surface = expected_log_surface(protocol) if surface == "__default__" else surface
    amt = prompt_tokens + completion_tokens
    charge = (
        dict(charge_override)
        if charge_override is not None
        else {
            "user_id": "u0",
            "api_key_id": 101,
            "project_id": "p0",
            "day": day,
            "amount": amt,
            "request_id": bench_id,
            "transport_request_id": bench_id,
            "client_request_id": bench_id,
            "log_request_id": eff_log_id,
        }
    )
    eff_contract = contract or UsageContract.standard_synthetic(
        frames=frames_seen if status_code == 200 else max(frames_seen + 10, 40),
        frame_interval_ms=20.0,
        padding_style="streaming",
        protocol=protocol,
        input_profile="short_en_1k",
        expected_surface=expected_log_surface(protocol),
    )
    return {
        "requests": [
            {
                "id": bench_id,
                "account": 0,
                "result": result,
                "status": 200,
                "finish_unix_us": 2000,
                "frames_seen": frames_seen,
                "saw_done": status_code == 200,
                "saw_usage": status_code == 200,
            }
        ],
        "upstream": [
            {
                "bench_id": bench_id,
                "endpoint_alias": "primary",
                "attempt_seq": 1,
                "status": 200,
                "outcome": "ok" if status_code == 200 else "cancelled",
                "first_content_us": 200,
                "frames_sent": frames_seen,
                "usage_reported": status_code == 200,
                **(
                    {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens}
                    if status_code == 200
                    else {}
                ),
            }
        ],
        "logs": [
            {
                "request_id": eff_log_id,
                "client": bench_id,
                "user_id": "u0",
                "kid": "101",
                "col_key_id": 101,
                "project_id": "p0",
                "col_project_id": "p0",
                "surface": eff_surface,
                "status_code": status_code,
                "amount": amt,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "estimated": estimated,
                "has_content": False,
                "logged_day": day,
            }
        ],
        "samples": {
            "detail_enabled": True,
            "unattributed_charges": 0,
            "busy": [],
            "writes": {eff_log_id: 2100},
            "request_id_map": {bench_id: [eff_log_id]},
            "charges": {bench_id: [charge]},
            "cancelled": {bench_id: cancelled_entry} if cancelled_entry is not None else {},
        },
        "owners": [("u0", 101, "p0")],
        "before_counters": {},
        "after_counters": {
            ("user", "u0", day): (1, amt),
            ("key", "101", day): (1, amt),
            ("scope", "p0", f"d:{day}"): (1, amt),
            ("scope", "p0", f"m:{day[:7]}"): (1, amt),
        },
        "contract": eff_contract,
        "drain_state": _make_drain_ok(1),
    }


def _make_stub_probe_app(monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any], Any]:
    """Install benchmark probe (detail=False, skip_log=True) on a stub app with safe teardown."""
    monkeypatch.setattr(CompletionsLogger, "schedule_log", CompletionsLogger.schedule_log)
    monkeypatch.setattr(tokens, "_SAMPLE_PHASE", tokens._SAMPLE_PHASE)
    routes: dict[str, Any] = {}

    class _StubApp:
        def __init__(self) -> None:
            async def _noop_busy(_req: Any, _exc: Any) -> None:
                return None

            self.exception_handlers: dict[Any, Any] = {DatabaseBusyError: _noop_busy}

        def post(self, path: str) -> Any:
            return lambda fn: routes.setdefault(path, fn)

        def get(self, path: str) -> Any:
            return lambda fn: routes.setdefault(path, fn)

    bench_probe.install(_StubApp(), detail=False, skip_log=True)
    return routes, tokens._SAMPLE_PHASE


# ---------------------------------------------------------------------------
# 1. Config, CLI, presets, compare & input-profile smoke contracts
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_protocol_config_validation_and_responses_deferred(capsys: Any) -> None:
    """Chat & Messages are supported; Responses is explicitly deferred and rejected."""
    assert validate_protocol_name("chat") == "chat"
    assert validate_protocol_name("messages") == "messages"
    assert direct_calibration_protocol("messages") == "chat"
    assert expected_log_surface("messages") == "anthropic_messages"
    assert expected_log_surface("chat") is None

    with pytest.raises(ValueError, match="deferred"):
        validate_protocol_name("responses")
    with pytest.raises(ValueError, match="unsupported protocol"):
        validate_protocol_name("grpc")

    for prof in ("custom", "short_en_1k", "zh_multi_turn_100k", "long_tools_300k"):
        assert validate_input_profile_name(prof) == prof
    with pytest.raises(ValueError, match="unsupported input_profile"):
        validate_input_profile_name("unknown_profile")

    rc = bench_cli_main(["--scenario", "streaming", "--protocol", "responses", "--plan-only"])
    assert rc == 2
    assert "deferred" in capsys.readouterr().err.lower()

    rc_ok = bench_cli_main(["--suite", "protocol-smoke", "--plan-only"])
    assert rc_ok == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["protocol_checks"] is True
    assert plan["run_spec"]["traffic"]["protocol"] == "messages"
    assert plan["run_spec"]["traffic"]["input_profile"] == "short_en_1k"


@pytest.mark.unit
def test_compare_full_content_and_skip_direct_config_rules(capsys: Any) -> None:
    """--compare-full-content requires --protocol-checks; --protocol-checks rejects --skip-direct; non-protocol unchanged."""
    for argv in (
        ["--suite", "smoke", "--compare-full-content", "--plan-only"],
        ["--scenario", "streaming", "--compare-full-content", "--plan-only"],
    ):
        assert bench_cli_main(argv) == 2
        assert "--protocol-checks" in capsys.readouterr().err

    for argv in (
        ["--suite", "protocol-smoke", "--skip-direct", "--plan-only"],
        ["--scenario", "streaming", "--protocol-checks", "--skip-direct", "--plan-only"],
    ):
        assert bench_cli_main(argv) == 2
        assert "--skip-direct" in capsys.readouterr().err

    # Non-protocol legacy smoke usage with --skip-direct remains allowed.
    assert bench_cli_main(["--suite", "smoke", "--skip-direct", "--plan-only"]) == 0
    _ = capsys.readouterr()

    # Valid combination succeeds in --plan-only.
    assert (
        bench_cli_main(["--suite", "protocol-smoke", "--compare-full-content", "--plan-only"]) == 0
    )
    _ = capsys.readouterr()

    # Defense-in-depth runtime gate rejects skipped_uncalibrated calibration_status.
    assert (
        _protocol_run_passed(
            {"runtime": {}, "calibration_status": "skipped_uncalibrated"},
            {"valid": True, "delivery_pass": True, "accounted": True, "target_pass": None},
            {"all_passed": True, "cases": {}},
        )
        is False
    )


@pytest.mark.unit
def test_compare_rejects_mismatched_protocol_and_input_profile(tmp_path: Path) -> None:
    """benchmark.compare rejects different protocols or input profiles unless --allow-diff."""
    eng = _make_engine_info()

    def _write_run(name: str, *, protocol: str, input_profile: str) -> Path:
        spec, _ = parse_args_to_run_spec(
            [
                "--scenario",
                "streaming",
                "--protocol",
                protocol,
                "--input-profile",
                input_profile,
                "--concurrencies",
                "2",
                "--frames",
                "10",
                "--duration-sec",
                "2",
                "--ramp-sec",
                "0.5",
                "--output",
                str(tmp_path / name),
            ]
        )
        from benchmark.common.config import validate_run_spec

        alloc = validate_run_spec(spec)
        m = build_manifest(
            spec=spec,
            allocation=alloc,
            engine=eng,
            database={"mode": "private-tmpfs", "private_container": True},
        )
        t = build_streaming_trial_record(
            trial_id="c2-r1",
            repeat_index=1,
            load={
                "concurrency": 2,
                "avg_active_streams": 2.0,
                "delivered_frames_per_sec": 100.0,
                "target_frames_per_sec": 100.0,
                "requests_started": 4,
                "streams_completed": 4,
                "added_ttft_ms": {"count": 4, "p50": 1.0, "p95": 2.0, "p99": 3.0},
                "itl_ms": {"count": 40, "p50": 20.0, "p95": 21.0, "p99": 22.0},
                "error_rate": 0.0,
                "window_error_rate": 0.0,
                "valid_run": True,
                "measured_window_sec": 2.0,
                "integrity": {},
            },
            telemetry={
                "rusage": {"wall_sec": 2.0, "cpu_percent": 5.0},
                "log_queue": {"dropped_window": 0, "failed_window": 0},
            },
            rss={"peak_mb": 100.0, "steady_sample_count": 3},
            warmup_idle_rss_mb=95.0,
            configured_window_s=2.0,
            audit={"accounted": True, "issues": {}},
            request_probe="detail",
        )
        out = tmp_path / name
        write_run_bundle(out, m, [t], allow_existing=True)
        return out

    d_chat = _write_run("chat-1k", protocol="chat", input_profile="short_en_1k")
    d_msg = _write_run("msg-1k", protocol="messages", input_profile="short_en_1k")
    d_100k = _write_run("chat-100k", protocol="chat", input_profile="zh_multi_turn_100k")

    cmp_proto = compare_runs(d_chat, d_msg)
    assert cmp_proto["compatible"] is False
    assert any("protocol" in str(d) for d in cmp_proto["mismatches"])
    assert compare_runs(d_chat, d_msg, allow_diff={"git.commit", "protocol"})["compatible"] is True

    cmp_prof = compare_runs(d_chat, d_100k)
    assert cmp_prof["compatible"] is False
    assert any("input_profile" in str(d) for d in cmp_prof["mismatches"])


@pytest.mark.unit
def test_three_input_profiles_bytes_tokens_template_and_smoke_labels(tmp_path: Path) -> None:
    """All 3 profiles match UTF-8/serialized byte & token bounds; overhead summary is smoke-labeled."""
    bounds = {
        "short_en_1k": (900, 1_500, 0),
        "zh_multi_turn_100k": (95_000, 115_000, 0),
        "long_tools_300k": (290_000, 330_000, 12),
    }
    smoke_rows: list[dict[str, Any]] = []
    for proto in SUPPORTED_PROTOCOLS:
        for prof, (lo, hi, exp_tools) in bounds.items():
            m = measure_input_profile(prof, protocol=proto)
            assert lo <= m.content_utf8_bytes <= hi, (proto, prof, m.content_utf8_bytes)
            assert m.serialized_request_bytes >= m.content_utf8_bytes
            assert m.estimated_tokens > 0
            assert m.tool_count == exp_tools
            tmpl = tmp_path / f"{proto}_{prof}.json"
            tm = write_payload_template(
                tmpl, protocol=proto, model="bench-chat", input_profile=prof, stream=True, frames=4
            )
            assert "__BENCH_TAG__" in tmpl.read_text(encoding="utf-8")
            assert len(tmpl.read_bytes()) == tm.serialized_request_bytes
            smoke_rows.append(
                {
                    "protocol": proto,
                    "input_profile": prof,
                    "latency_ms": 12.5 if prof == "short_en_1k" else 25.0,
                    **m.to_dict(),
                }
            )

    summary = summarize_context_overhead(smoke_rows)
    assert summary["scope"] == "smoke_sample_not_overhead_benchmark"
    assert summary["total_samples"] == 6
    assert all(v == 1 for v in summary["sample_count_per_cell"].values())
    assert len(summary["profiles"]) == 6
    assert all(p["sample_count"] == 1 for p in summary["profiles"])


# ---------------------------------------------------------------------------
# 2. Unified SSE/JSON validators, parity, tools, reasoning & prefix tracker
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_sse_json_validators_parity_tools_reasoning_and_counterexamples() -> None:
    """Unified validator verifies parity, role exclusion, split/merge, tools, reasoning & faults."""
    # 1. Cross-protocol parity via real translator + role exclusion from first_valid_text_us
    oai_chunks = [
        (1_000, _oai_sse({"role": "assistant"})),
        (50_000, _oai_sse({"content": "[000000]"})),
        (60_000, _oai_sse({"content": "[000001]"})),
        (70_000, _oai_sse({"content": "[000002]"}, finish_reason="stop")),
        (75_000, _oai_usage_sse(16, 3)),
        (80_000, b"data: [DONE]\n\n"),
    ]
    ant_chunks = _translate_oai_chunks(oai_chunks)
    c_res = validate_sse_stream("chat", oai_chunks, expected_frames=3, expected_completion_tokens=3)
    m_res = validate_sse_stream(
        "messages", ant_chunks, expected_frames=3, expected_completion_tokens=3
    )
    assert c_res["ok"] is True and m_res["ok"] is True
    assert c_res["first_valid_text_us"] == 50_000 and m_res["first_valid_text_us"] == 50_000
    assert c_res["role_only_events"] == 1

    parity = compare_protocol_parity(
        chat_result=c_res,
        messages_result=m_res,
        chat_cost_micro_usd=19,
        messages_cost_micro_usd=19,
        messages_translation_verified=True,
    )
    assert parity["parity_pass"] is True
    assert (
        compare_protocol_parity(
            chat_result=c_res,
            messages_result=m_res,
            chat_cost_micro_usd=19,
            messages_cost_micro_usd=20,
            messages_translation_verified=True,
        )["parity_pass"]
        is False
    )
    assert (
        compare_protocol_parity(
            chat_result=c_res,
            messages_result=m_res,
            chat_cost_micro_usd=19,
            messages_cost_micro_usd=19,
            messages_translation_verified=False,
        )["parity_pass"]
        is False
    )

    # 2. Split/merge chunks preserve logical frame count
    split_oai = [
        (100, _oai_sse({"content": "[000"})),
        (200, _oai_sse({"content": "000][000001]"})),
        (300, _oai_sse({"content": "[000002][000003]"}, finish_reason="stop")),
        (400, _oai_usage_sse(16, 4)),
        (500, b"data: [DONE]\n\n"),
    ]
    assert (
        validate_sse_stream("chat", split_oai, expected_frames=4, expected_completion_tokens=4)[
            "ok"
        ]
        is True
    )
    assert (
        validate_sse_stream(
            "messages",
            _translate_oai_chunks(split_oai),
            expected_frames=4,
            expected_completion_tokens=4,
        )["ok"]
        is True
    )

    # 3. Missing terminal stop, trailing fulltext (NEVER double-counted!), trailing data after stop
    assert (
        "missing_done_marker"
        in validate_sse_stream(
            "chat", split_oai[:-1], expected_frames=4, expected_completion_tokens=4
        )["issues"]
    )
    ant_no_stop = [c for c in _translate_oai_chunks(split_oai) if b"message_stop" not in c[1]]
    assert (
        "missing_message_stop"
        in validate_sse_stream(
            "messages", ant_no_stop, expected_frames=4, expected_completion_tokens=4
        )["issues"]
    )

    dup_oai = [
        *split_oai[:3],
        (350, _oai_sse({"content": "[000000][000001][000002][000003]"})),
        *split_oai[3:],
    ]
    for proto, chs in (("chat", dup_oai), ("messages", _translate_oai_chunks(dup_oai))):
        vd = validate_sse_stream(proto, chs, expected_frames=4, expected_completion_tokens=4)
        assert vd["ok"] is False
        assert vd["logical_content_frames"] == 4
        assert vd["raw_markers_seen"] == 8

    trail_oai = [*split_oai, (600, _oai_sse({"content": "late"}))]
    assert (
        "trailing_data_after_done"
        in validate_sse_stream("chat", trail_oai, expected_frames=4, expected_completion_tokens=4)[
            "issues"
        ]
    )

    # 4. Misordered Messages message_delta before content_block_start + Chat stream error
    misordered = [
        (
            1,
            b'data: {"type":"message_start","message":{"id":"m1","usage":{"input_tokens":16}}}\n\n',
        ),
        (
            2,
            b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":1}}\n\n',
        ),
        (
            3,
            b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n',
        ),
        (
            4,
            b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"[000000]"}}\n\n',
        ),
        (5, b'data: {"type":"content_block_stop","index":0}\n\n'),
        (6, b'data: {"type":"message_stop"}\n\n'),
    ]
    vm_mis = validate_sse_stream(
        "messages", misordered, expected_frames=1, expected_completion_tokens=1
    )
    assert vm_mis["ok"] is False
    assert any("event_after_message_delta" in i for i in vm_mis["issues"])

    err_chat = [
        (1, _oai_sse({"content": "[000000]"})),
        (2, b'data: {"error":{"message":"upstream"}}\n\n'),
        (3, _oai_sse({}, finish_reason="stop")),
        (4, _oai_usage_sse(16, 1)),
        (5, b"data: [DONE]\n\n"),
    ]
    vc_err = validate_sse_stream("chat", err_chat, expected_frames=1, expected_completion_tokens=1)
    assert vc_err["ok"] is False and "stream_error_event:1" in vc_err["issues"]

    # Messages explicit SSE event: header must match JSON type (event: error + message_stop rejected)
    mismatched_stop = [
        *ant_chunks[:-1],
        (80_000, b'event: error\ndata: {"type":"message_stop"}\n\n'),
    ]
    vm_mismatch = validate_sse_stream(
        "messages", mismatched_stop, expected_frames=3, expected_completion_tokens=3
    )
    assert vm_mismatch["ok"] is False
    assert any(
        i.startswith("event_type_mismatch:error!=message_stop:") for i in vm_mismatch["issues"]
    )

    # Plain-text JSON responses must reject unexpected tool_calls / tool_use
    chat_json_tools = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "[000000]",
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "f", "arguments": "{}"},
                        }
                    ],
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 16, "completion_tokens": 1},
    }
    assert "unexpected_tool_calls" in validate_json_response("chat", chat_json_tools)["issues"]
    msg_json_tools = {
        "type": "message",
        "role": "assistant",
        "stop_reason": "end_turn",
        "content": [
            {"type": "text", "text": "[000000]"},
            {"type": "tool_use", "id": "t1", "name": "f", "input": {}},
        ],
        "usage": {"input_tokens": 16, "output_tokens": 1},
    }
    assert "unexpected_tool_use" in validate_json_response("messages", msg_json_tools)["issues"]

    # Chat tool delta index must reject bool (False is an int subclass in Python)
    bool_tool_idx = [
        (
            100,
            _oai_sse(
                {
                    "tool_calls": [
                        {
                            "index": False,
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "bench_lookup", "arguments": '{"path":"/a"}'},
                        }
                    ]
                },
                finish_reason="tool_calls",
            ),
        ),
        (200, _oai_usage_sse(16, 1)),
        (300, b"data: [DONE]\n\n"),
    ]
    vb_idx = validate_sse_stream(
        "chat",
        bool_tool_idx,
        expected_frames=0,
        expected_completion_tokens=1,
        expected_stop_reason="tool_calls",
        expect_tool_calls=True,
    )
    assert vb_idx["ok"] is False and "malformed_tool_delta:0" in vb_idx["issues"]

    # 5. Tool call fragmentation (complete + truncated counterexample) & reasoning block transition
    tool_oai = [
        (
            100,
            _oai_sse(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "bench_lookup", "arguments": '{"path":"/tmp/'},
                        }
                    ]
                }
            ),
        ),
        (
            200,
            _oai_sse(
                {"tool_calls": [{"index": 0, "function": {"arguments": 'bench.txt","lines":42}'}}]},
                finish_reason="tool_calls",
            ),
        ),
        (300, _oai_usage_sse(16, 2)),
        (400, b"data: [DONE]\n\n"),
    ]
    for proto, chs, sr in (
        ("chat", tool_oai, "tool_calls"),
        ("messages", _translate_oai_chunks(tool_oai), "tool_use"),
    ):
        vt = validate_sse_stream(
            proto,
            chs,
            expected_frames=0,
            expected_completion_tokens=2,
            expected_stop_reason=sr,
            expect_tool_calls=True,
            expected_tool_count=1,
            expected_tool_name="bench_lookup",
        )
        assert vt["ok"] is True, (proto, vt["issues"])
        assert vt["first_tool_delta_us"] is not None and vt["first_valid_text_us"] is None
        assert vt["tool_calls"][0]["parsed_arguments"] == {"path": "/tmp/bench.txt", "lines": 42}

    trunc_tool_oai = [
        (
            100,
            _oai_sse(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "bench_lookup", "arguments": '{"path":"/tmp/'},
                        }
                    ]
                },
                finish_reason="tool_calls",
            ),
        ),
        (200, _oai_usage_sse(16, 1)),
        (300, b"data: [DONE]\n\n"),
    ]
    for proto, chs, sr in (
        ("chat", trunc_tool_oai, "tool_calls"),
        ("messages", _translate_oai_chunks(trunc_tool_oai), "tool_use"),
    ):
        vtb = validate_sse_stream(
            proto,
            chs,
            expected_frames=0,
            expected_completion_tokens=1,
            expected_stop_reason=sr,
            expect_tool_calls=True,
            expected_tool_count=1,
            expected_tool_name="bench_lookup",
        )
        assert vtb["ok"] is False and "incomplete_tool_arguments:index=0" in vtb["issues"]

    reas_oai = [
        (100, _oai_sse({"reasoning_content": "[R000000]"})),
        (200, _oai_sse({"reasoning_content": "[R000001]"})),
        (300, _oai_sse({"content": "[000000]"})),
        (400, _oai_sse({"content": "[000001]"}, finish_reason="stop")),
        (500, _oai_usage_sse(16, 4)),
        (600, b"data: [DONE]\n\n"),
    ]
    for proto, chs in (("chat", reas_oai), ("messages", _translate_oai_chunks(reas_oai))):
        vr = validate_sse_stream(
            proto,
            chs,
            expected_frames=2,
            expected_completion_tokens=4,
            expected_reasoning_frames=2,
        )
        assert vr["ok"] is True, (proto, vr["issues"])
        assert vr["first_reasoning_us"] < vr["first_valid_text_us"]
        if proto == "messages":
            assert vr["block_order"] == ["thinking", "text"]


@pytest.mark.unit
def test_streaming_prefix_tracker_coalescing_stop_and_premature_finish() -> None:
    """StreamingPrefixTracker stops at target frame 3 (ignoring chunk tail) and rejects early finish."""
    # Single-delta coalesced [0,1] then [2,3] stops cleanly at 3
    tr_ok = StreamingPrefixTracker("chat", target_frames=3)
    assert tr_ok.feed(b'data: {"choices":[{"delta":{"content":"[000000][000001]"}}]}\n\n') is False
    assert tr_ok.feed(b'data: {"choices":[{"delta":{"content":"[000002][000003]"}}]}\n\n') is True
    assert tr_ok.reached_target is True and tr_ok.expected_next == 3
    assert tr_ok.frames_seen == [0, 1, 2] and tr_ok.errors == []

    # Multi-line coalesced chunk with error tail AFTER frame 2 stops at frame 2
    tr_coal = StreamingPrefixTracker("chat", target_frames=3)
    assert (
        tr_coal.feed(
            b'data: {"choices":[{"delta":{"content":"[000000]"}}]}\n\n'
            b'data: {"choices":[{"delta":{"content":"[000001]"}}]}\n\n'
        )
        is False
    )
    assert (
        tr_coal.feed(
            b'data: {"choices":[{"delta":{"content":"[000002]"}}]}\n\n'
            b'data: {"choices":[{"delta":{"content":"[000003]"}}]}\n\n'
            b'data: {"error":{"message":"tail_after_target"}}\n\n'
        )
        is True
    )
    assert tr_coal.reached_target is True and tr_coal.expected_next == 3 and tr_coal.errors == []

    # Gateway 1 frame ahead of client's prefix -> VALID in verify_disconnect_estimation
    body_c, _, _ = build_protocol_request(
        protocol="chat",
        model="bench-chat",
        input_profile="short_en_1k",
        bench_id="disc-coal",
        stream=True,
        frames=100,
    )
    assert (
        verify_disconnect_estimation(
            protocol="chat",
            sent_body=body_c,
            frames_total=100,
            client_frames_received=tr_ok.expected_next,
            mock_event={"outcome": "cancelled", "frames_sent": 5},
            probe_cancelled={"status": 499, "chars": 40, "estimated": True, "usage": True},
            min_frames_before_cancel=3,
            prefix_errors=tr_ok.errors,
        )["ok"]
        is True
    )

    # Out-of-order, error-before-target, Chat premature finish_reason (same & split chunks), Messages premature message_delta
    tr_ooo = StreamingPrefixTracker("chat", target_frames=3)
    assert tr_ooo.feed(b'data: {"choices":[{"delta":{"content":"[000002][000000]"}}]}\n\n') is True
    assert tr_ooo.reached_target is False and any("prefix_frame_order" in e for e in tr_ooo.errors)

    tr_err = StreamingPrefixTracker("chat", target_frames=3)
    assert tr_err.feed(b'data: {"choices":[{"delta":{"content":"[000000]"}}]}\n\n') is False
    assert tr_err.feed(b'data: {"error":{"message":"boom"}}\n\n') is True
    assert "prefix_error_event:1" in tr_err.errors

    tr_msg_mismatch = StreamingPrefixTracker("messages", target_frames=3)
    assert (
        tr_msg_mismatch.feed(
            b'event: message_start\ndata: {"type":"message_start","message":{"id":"m1"}}\n\n'
            b'event: error\ndata: {"type":"message_stop"}\n\n'
        )
        is True
    )
    assert tr_msg_mismatch.reached_target is False
    assert "event_type_mismatch:error!=message_stop:1" in tr_msg_mismatch.errors

    tr_early = StreamingPrefixTracker("chat", target_frames=3)
    assert (
        tr_early.feed(
            b'data: {"choices":[{"delta":{"content":"[000000]"}}]}\n\n'
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
            b'data: {"choices":[{"delta":{"content":"[000001][000002]"}}]}\n\n'
        )
        is True
    )
    assert tr_early.reached_target is False and tr_early.expected_next == 1
    assert any("premature_finish_reason:stop" in e for e in tr_early.errors)

    tr_split = StreamingPrefixTracker("chat", target_frames=3)
    assert (
        tr_split.feed(
            b'data: {"choices":[{"delta":{"content":"[000000]"},"finish_reason":"stop"}]}\n\n'
        )
        is True
    )
    assert (
        tr_split.feed(b'data: {"choices":[{"delta":{"content":"[000001][000002]"}}]}\n\n') is True
    )
    assert tr_split.reached_target is False and tr_split.expected_next == 1

    tr_m = StreamingPrefixTracker("messages", target_frames=3)
    assert (
        tr_m.feed(
            b'data: {"type":"message_start","message":{"id":"m1"}}\n\n'
            b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
            b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"[000000]"}}\n\n'
            b'data: {"type":"content_block_stop","index":0}\n\n'
            b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}\n\n'
            b'data: {"type":"content_block_start","index":1,"content_block":{"type":"text","text":""}}\n\n'
            b'data: {"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"[000001][000002]"}}\n\n'
        )
        is True
    )
    assert tr_m.reached_target is False and tr_m.expected_next == 1
    assert any("premature_message_delta" in e for e in tr_m.errors)


@pytest.mark.unit
def test_sse_parser_fails_closed_on_truncated_utf8_and_unterminated_frame() -> None:
    """Reused serving.servers.sse.SSEParser fails closed on EOF truncation instead of flushing."""
    # Unterminated SSE frame missing closing blank line
    unterm = [
        (100, _oai_sse({"content": "[000000]"})),
        (200, b'data: {"choices":[{"delta":{"content":"[000001]"},"finish_reason":"stop"}]}\n'),
    ]
    res_u = validate_sse_stream("chat", unterm, expected_frames=2, expected_completion_tokens=2)
    assert res_u["ok"] is False and "unterminated_sse_frame" in res_u["issues"]

    # Truncated multibyte UTF-8 sequence at EOF
    trunc_utf8 = [
        (100, _oai_sse({"content": "[000000]"})),
        (200, b'data: {"choices":[{"delta":{"content":"\xe4\xb8'),
    ]
    res_t = validate_sse_stream("chat", trunc_utf8, expected_frames=1, expected_completion_tokens=1)
    assert res_t["ok"] is False
    assert "truncated_utf8_eof" in res_t["issues"]
    assert "unterminated_sse_frame" in res_t["issues"]


# ---------------------------------------------------------------------------
# 3. Reconciliation: surface, amsg_* ID separation, strict new-format & custom cancel
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_reconcile_messages_surface_ids_strict_new_format_and_inflated_custom() -> None:
    """Reconciliation enforces surface, amsg_* vs bench_id separation, strict new probe IDs & 0-tolerance custom cancel."""
    # Positive Messages with amsg_* != bench_id
    ok_case = _make_reconcile_case(
        bench_id="bench-msg-1", log_id="amsg_deadbeef", protocol="messages"
    )
    assert reconcile_trial(**ok_case)["accounted"] is True

    # Bypass Messages (surface=None) -> protocol_surface_mismatch
    bypass = _make_reconcile_case(
        bench_id="bench-msg-1", log_id="amsg_deadbeef", protocol="messages", surface=None
    )
    res_bypass = reconcile_trial(**bypass)
    assert (
        res_bypass["accounted"] is False
        and res_bypass["issues"].get("protocol_surface_mismatch") == 1
    )

    # Forged Chat with surface="anthropic_messages" -> protocol_surface_mismatch
    forged = _make_reconcile_case(
        bench_id="bench-chat-1",
        log_id="bench-chat-1",
        protocol="chat",
        surface="anthropic_messages",
    )
    res_forged = reconcile_trial(**forged)
    assert (
        res_forged["accounted"] is False
        and res_forged["issues"].get("protocol_surface_mismatch") == 1
    )

    # Strict new-format Messages charge IDs: both set to amsg_* OR both None -> FAIL
    for bad_tid, bad_rid in (("amsg_deadbeef", "amsg_deadbeef"), (None, None)):
        bad_ch = _make_reconcile_case(
            bench_id="bench-msg-1",
            log_id="amsg_deadbeef",
            protocol="messages",
            charge_override={
                "user_id": "u0",
                "api_key_id": 101,
                "project_id": "p0",
                "day": "2026-12-27",
                "amount": 20,
                "request_id": bad_rid,
                "transport_request_id": bad_tid,
                "client_request_id": "bench-msg-1",
                "log_request_id": "amsg_deadbeef",
            },
        )
        res_bad = reconcile_trial(**bad_ch)
        assert res_bad["accounted"] is False
        assert res_bad["issues"].get("request_id_mismatch") == 1

    # Wrong log_request_id attribution -> FAIL
    wrong_link = _make_reconcile_case(
        bench_id="bench-msg-1",
        log_id="amsg_deadbeef",
        protocol="messages",
        charge_override={
            "user_id": "u0",
            "api_key_id": 101,
            "project_id": "p0",
            "day": "2026-12-27",
            "amount": 20,
            "request_id": "bench-msg-1",
            "transport_request_id": "bench-msg-1",
            "client_request_id": "bench-msg-1",
            "log_request_id": "amsg_wrong_other",
        },
    )
    assert reconcile_trial(**wrong_link)["accounted"] is False

    # Legacy compatibility: old charge dict WITHOUT transport_request_id/log_request_id -> PASS
    legacy = _make_reconcile_case(
        bench_id="bench-msg-1",
        log_id="amsg_deadbeef",
        protocol="messages",
        charge_override={
            "user_id": "u0",
            "api_key_id": 101,
            "project_id": "p0",
            "day": "2026-12-27",
            "amount": 20,
            "request_id": "amsg_deadbeef",
        },
    )
    assert reconcile_trial(**legacy)["accounted"] is True

    # Inflated custom cancel (+10% prompt + cost) MUST fail (no ±15% relaxation!)
    c_custom = UsageContract.standard_synthetic(
        frames=40,
        frame_interval_ms=20.0,
        padding_style="streaming",
        protocol="chat",
        input_profile="custom",
        expected_surface=None,
    )
    exp_p, exp_c = estimate_cancelled_usage("cust-disc-0", c_custom, 24)
    inflated_p = exp_p + max(2, exp_p // 10)
    inflated = _make_reconcile_case(
        bench_id="cust-disc-0",
        log_id="cust-disc-0",
        protocol="chat",
        status_code=499,
        result="read",
        frames_seen=3,
        prompt_tokens=inflated_p,
        completion_tokens=exp_c,
        estimated=True,
        cancelled_entry={"status": 499, "chars": 24, "estimated": True, "usage": True},
        contract=c_custom,
    )
    res_inf = reconcile_trial(**inflated)
    assert res_inf["accounted"] is False
    assert res_inf["issues"].get("usage_or_cost", 0) >= 1


# ---------------------------------------------------------------------------
# 4. Independent template-file cancelled-usage oracle & probe phase observer
# ---------------------------------------------------------------------------


def _render_template_file_like_go(
    tmp_path: Path,
    *,
    name: str,
    protocol: str,
    input_profile: str,
    frames: int,
    go_tag: str,
) -> dict[str, Any]:
    """Write a real template file via write_payload_template and replace __BENCH_TAG__ in-place as Go does."""
    tmpl_path = tmp_path / name
    write_payload_template(
        tmpl_path,
        protocol=protocol,
        model="bench-chat",
        input_profile=input_profile,
        stream=True,
        frames=frames,
    )
    raw_tmpl = tmpl_path.read_bytes()
    placeholder = b"__BENCH_TAG__"
    assert placeholder in raw_tmpl
    raw_tag = go_tag.encode("utf-8")
    rendered = raw_tmpl.replace(placeholder, raw_tag, 1)
    # Guard against pre-shrinking padding for the final tag: rendered bytes MUST shift by exact tag delta.
    assert len(rendered) == len(raw_tmpl) + len(raw_tag) - len(placeholder)
    return json.loads(rendered.decode("utf-8"))


@pytest.mark.unit
@pytest.mark.parametrize("protocol", SUPPORTED_PROTOCOLS)
@pytest.mark.parametrize(
    ("mode_name", "padding_style", "response_plan", "ttft_ms", "frames", "interval_ms", "tag_fmt"),
    [
        (
            "streaming",
            "streaming",
            None,
            None,
            40,
            20.0,
            "[bench_id:{bid}][frames:40][interval_ms:20.000]",
        ),
        ("throughput", "throughput", None, None, 4, 0.0, "[bench_id:{bid}]"),
        (
            "mixed-long",
            "streaming",
            "long",
            200.0,
            40,
            20.0,
            "[bench_id:{bid}][plan:long][ttft_ms:200.000][frames:40][interval_ms:20.000]",
        ),
        (
            "mixed-short",
            "throughput",
            "short",
            10.0,
            4,
            5.0,
            "[bench_id:{bid}][plan:short][ttft_ms:10.000][frames:4][interval_ms:5.000]",
        ),
    ],
)
def test_estimate_cancelled_usage_independent_template_file_oracle(
    tmp_path: Path,
    protocol: str,
    mode_name: str,
    padding_style: Any,
    response_plan: str | None,
    ttft_ms: float | None,
    frames: int,
    interval_ms: float,
    tag_fmt: str,
) -> None:
    """Independent template-file byte replacement matches estimate_cancelled_usage across all 4 Go tag shapes."""
    bid = f"ind-{protocol}-{mode_name}-001"
    go_tag = tag_fmt.format(bid=bid)
    rendered_body = _render_template_file_like_go(
        tmp_path,
        name=f"{protocol}_{mode_name}.json",
        protocol=protocol,
        input_profile="short_en_1k",
        frames=frames,
        go_tag=go_tag,
    )
    contract = UsageContract.standard_synthetic(
        frames=frames,
        frame_interval_ms=interval_ms,
        padding_style=padding_style,
        protocol=protocol,
        input_profile="short_en_1k",
        expected_surface=expected_log_surface(protocol),
        response_plan=response_plan,
        ttft_ms=ttft_ms,
    )
    est_p, est_c = estimate_cancelled_usage(bid, contract, 24)
    gw_p = (
        _estimate_request_input_tokens(rendered_body)
        if protocol == "messages"
        else tokens.estimate_prompt_tokens_bounded(rendered_body["messages"])
    )
    assert est_p == gw_p
    assert est_c > 0


@pytest.mark.unit
@pytest.mark.parametrize("profile", ("zh_multi_turn_100k", "long_tools_300k"))
def test_long_input_phase_observer_replays_exact_tokens_without_global_rng_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    """Live unseeded RNG on 100K/300K varies across 16 draws AND replays with 0 tolerance from template bytes."""
    orig_rng = getattr(tokens._SAMPLE_PHASE, "_orig_rng", tokens._SAMPLE_PHASE)
    obs = _SamplePhaseObserver(orig_rng)
    monkeypatch.setattr(tokens, "_SAMPLE_PHASE", obs)

    bid = f"v3-long-{profile}"
    rendered_body = _render_template_file_like_go(
        tmp_path,
        name=f"long_{profile}.json",
        protocol="messages",
        input_profile=profile,
        frames=40,
        go_tag=f"[bench_id:{bid}][frames:40][interval_ms:20.000]",
    )
    c_prof = UsageContract.standard_synthetic(
        frames=40,
        frame_interval_ms=20.0,
        padding_style="streaming",
        protocol="messages",
        input_profile=profile,
        expected_surface="anthropic_messages",
    )
    seen_vals: set[int] = set()
    for rep in range(16):
        with context.push(client_request_id=bid, **{context.REQUEST_RECEIVED: rep + 1}):
            gw_tok = _estimate_request_input_tokens(rendered_body)
        phases = obs.pop_for_request(bid, rep + 1)
        assert len(phases) == 1
        replayed_p, _ = estimate_cancelled_usage(bid, c_prof, 24, prompt_sample_phase=phases[0])
        assert replayed_p == gw_tok
        seen_vals.add(gw_tok)
    assert len(seen_vals) > 1, f"expected live unseeded RNG variance for {profile}"


@pytest.mark.unit
def test_probe_long_output_boundaries_short_chat_and_long_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real probe.install handles short-Chat long-output, long-Messages long-output, normal 200 pop, and missing phase."""
    routes, phase_obs = _make_stub_probe_app(monkeypatch)
    logger_stub = object()
    long_frames, disc_frames = 5000, 4097
    long_text = "".join(f"[{i:06d}]" for i in range(disc_frames))
    assert len(long_text) == 32776 > tokens.INLINE_ESTIMATE_MAX_CHARS

    # 1. Short-prompt Chat + long output (single draw -> output_sample_phase only)
    bid_c = "v4-chat-short-longout"
    chat_body = _render_template_file_like_go(
        tmp_path,
        name="chat_short.json",
        protocol="chat",
        input_profile="short_en_1k",
        frames=long_frames,
        go_tag=f"[bench_id:{bid_c}][frames:{long_frames}][interval_ms:1.000]",
    )
    c_chat = UsageContract.standard_synthetic(
        frames=long_frames,
        frame_interval_ms=1.0,
        padding_style="streaming",
        protocol="chat",
        input_profile="short_en_1k",
        expected_surface=None,
    )
    with context.push(client_request_id=bid_c, **{context.REQUEST_RECEIVED: 101}):
        chat_p = tokens.estimate_prompt_tokens_bounded(chat_body["messages"])
        chat_c = tokens.estimate_texts_tokens_bounded(
            [long_text], max_chars=tokens.INLINE_ESTIMATE_MAX_CHARS
        )
        CompletionsLogger.schedule_log(
            logger_stub,
            bid_c,
            {
                "status_code": 499,
                "usage": {"prompt_tokens": chat_p, "completion_tokens": chat_c},
                "response": {"choices": [{"message": {"content": long_text}}]},
                "metadata": {"client_request_id": bid_c, "usage_estimated": True},
            },
        )
    cancel_chat = json.loads(asyncio.run(routes["/__bench__/samples"]()).body)["cancelled"][bid_c]
    assert "prompt_sample_phase" not in cancel_chat and "output_sample_phase" in cancel_chat

    chat_ok = _make_reconcile_case(
        bench_id=bid_c,
        log_id=bid_c,
        protocol="chat",
        status_code=499,
        result="read",
        frames_seen=disc_frames,
        prompt_tokens=chat_p,
        completion_tokens=chat_c,
        estimated=True,
        cancelled_entry=cancel_chat,
        contract=c_chat,
    )
    assert reconcile_trial(**chat_ok)["accounted"] is True

    chat_plus1 = _make_reconcile_case(
        bench_id=bid_c,
        log_id=bid_c,
        protocol="chat",
        status_code=499,
        result="read",
        frames_seen=disc_frames,
        prompt_tokens=chat_p,
        completion_tokens=chat_c + 1,
        estimated=True,
        cancelled_entry=cancel_chat,
        contract=c_chat,
    )
    res_p1 = reconcile_trial(**chat_plus1)
    assert res_p1["accounted"] is False and res_p1["issues"].get("usage_or_cost", 0) >= 1

    # 2. Normal 200 Messages pops seed phase; cancelled long Messages + long output picks billing draw
    c_msg = UsageContract.standard_synthetic(
        frames=long_frames,
        frame_interval_ms=1.0,
        padding_style="streaming",
        protocol="messages",
        input_profile="zh_multi_turn_100k",
        expected_surface="anthropic_messages",
    )
    bid_m200 = "v4-msg-200"
    msg_body_200 = _render_template_file_like_go(
        tmp_path,
        name="msg_200.json",
        protocol="messages",
        input_profile="zh_multi_turn_100k",
        frames=long_frames,
        go_tag=f"[bench_id:{bid_m200}][frames:{long_frames}][interval_ms:1.000]",
    )
    with context.push(client_request_id=bid_m200, **{context.REQUEST_RECEIVED: 201}):
        _ = _estimate_request_input_tokens(msg_body_200)
        assert len(phase_obs.scope_phases[(bid_m200, 201)]) == 1
        CompletionsLogger.schedule_log(
            logger_stub,
            "amsg_200",
            {
                "status_code": 200,
                "usage": {"prompt_tokens": 100, "completion_tokens": 50},
                "response": {"content": [{"type": "text", "text": "ok"}]},
                "metadata": {"client_request_id": bid_m200, "surface": "anthropic_messages"},
            },
        )
    assert (bid_m200, 201) not in phase_obs.scope_phases

    bid_mdisc = "v4-msg-long-longout"
    msg_body_disc = _render_template_file_like_go(
        tmp_path,
        name="msg_disc.json",
        protocol="messages",
        input_profile="zh_multi_turn_100k",
        frames=long_frames,
        go_tag=f"[bench_id:{bid_mdisc}][frames:{long_frames}][interval_ms:1.000]",
    )
    with context.push(client_request_id=bid_mdisc, **{context.REQUEST_RECEIVED: 202}):
        _ = _estimate_request_input_tokens(msg_body_disc)  # Draw #1: translator message_start seed
        billing_p = _estimate_request_input_tokens(msg_body_disc)  # Draw #2: teardown billing
        expected_billing_phase = phase_obs.scope_phases[(bid_mdisc, 202)][1]
        billing_c = tokens.estimate_text_tokens(long_text)
        CompletionsLogger.schedule_log(
            logger_stub,
            "amsg_longdisc",
            {
                "status_code": 499,
                "usage": {"prompt_tokens": billing_p, "completion_tokens": billing_c},
                "response": {"content": [{"type": "text", "text": long_text}]},
                "metadata": {
                    "client_request_id": bid_mdisc,
                    "surface": "anthropic_messages",
                    "usage_estimated": True,
                },
            },
        )
    cancel_msg = json.loads(asyncio.run(routes["/__bench__/samples"]()).body)["cancelled"][
        bid_mdisc
    ]
    assert cancel_msg["prompt_sample_phase"] == expected_billing_phase
    assert "output_sample_phase" not in cancel_msg

    msg_ok = _make_reconcile_case(
        bench_id=bid_mdisc,
        log_id="amsg_longdisc",
        protocol="messages",
        status_code=499,
        result="read",
        frames_seen=disc_frames,
        prompt_tokens=billing_p,
        completion_tokens=billing_c,
        estimated=True,
        cancelled_entry=cancel_msg,
        contract=c_msg,
    )
    assert reconcile_trial(**msg_ok)["accounted"] is True

    # Missing prompt_sample_phase -> accounted=None + missing_cancel_sample_phase
    msg_missing = _make_reconcile_case(
        bench_id=bid_mdisc,
        log_id="amsg_longdisc",
        protocol="messages",
        status_code=499,
        result="read",
        frames_seen=disc_frames,
        prompt_tokens=billing_p,
        completion_tokens=billing_c,
        estimated=True,
        cancelled_entry={"status": 499, "chars": len(long_text), "estimated": True, "usage": True},
        contract=c_msg,
    )
    res_miss = reconcile_trial(**msg_missing)
    assert res_miss["accounted"] is None
    assert "missing_cancel_sample_phase" in res_miss["missing_evidence"]


# ---------------------------------------------------------------------------
# 5. protocol_suite audit helpers (duplicates, skew, truncation, disconnect, tools)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_protocol_suite_audits_truncation_disconnect_and_tools() -> None:
    """audit_protocol_case_records, verify_disconnect_estimation & verify_mock_received_tools catch every fault."""
    owners = [("u0", 101, "p0"), ("u1", 102, "p1")]
    day = "2026-12-27"
    exp_two = [
        {
            "bench_id": "c-0",
            "account_idx": 0,
            "protocol": "chat",
            "status_code": 200,
            "expected_prompt_tokens": 16,
            "expected_completion_tokens": 12,
            "expected_amount": 28,
        },
        {
            "bench_id": "m-1",
            "account_idx": 1,
            "protocol": "messages",
            "status_code": 200,
            "expected_prompt_tokens": 16,
            "expected_completion_tokens": 12,
            "expected_amount": 28,
        },
    ]

    def _base_audit_inputs() -> tuple[
        list[dict[str, Any]], dict[str, Any], dict[tuple[str, ...], tuple[int, int]]
    ]:
        logs = [
            {
                "request_id": "c-0",
                "user_id": "u0",
                "col_key_id": 101,
                "kid": "101",
                "col_project_id": "p0",
                "project_id": "p0",
                "surface": None,
                "client": "c-0",
                "status_code": 200,
                "amount": 28,
                "prompt_tokens": 16,
                "completion_tokens": 12,
                "estimated": False,
                "has_content": False,
                "spend_charged_days": [{"day": day, "amount": "0.000028", "requests": 1}],
                "logged_day": day,
            },
            {
                "request_id": "amsg_1",
                "user_id": "u1",
                "col_key_id": 102,
                "kid": "102",
                "col_project_id": "p1",
                "project_id": "p1",
                "surface": "anthropic_messages",
                "client": "m-1",
                "status_code": 200,
                "amount": 28,
                "prompt_tokens": 16,
                "completion_tokens": 12,
                "estimated": False,
                "has_content": False,
                "spend_charged_days": [{"day": day, "amount": "0.000028", "requests": 1}],
                "logged_day": day,
            },
        ]
        probe = {
            "unattributed_charges": 0,
            "writes": {"c-0": 100, "amsg_1": 101},
            "request_id_map": {"c-0": ["c-0"], "m-1": ["amsg_1"]},
            "charges": {
                "c-0": [
                    {
                        "user_id": "u0",
                        "api_key_id": 101,
                        "project_id": "p0",
                        "day": day,
                        "amount": 28,
                        "request_id": "c-0",
                        "transport_request_id": "c-0",
                        "client_request_id": "c-0",
                        "log_request_id": "c-0",
                    }
                ],
                "m-1": [
                    {
                        "user_id": "u1",
                        "api_key_id": 102,
                        "project_id": "p1",
                        "day": day,
                        "amount": 28,
                        "request_id": "m-1",
                        "transport_request_id": "m-1",
                        "client_request_id": "m-1",
                        "log_request_id": "amsg_1",
                    }
                ],
            },
        }
        after = {
            ("user", "u0", day): (1, 28),
            ("key", "101", day): (1, 28),
            ("scope", "p0", f"d:{day}"): (1, 28),
            ("scope", "p0", f"m:{day[:7]}"): (1, 28),
            ("user", "u1", day): (1, 28),
            ("key", "102", day): (1, 28),
            ("scope", "p1", f"d:{day}"): (1, 28),
            ("scope", "p1", f"m:{day[:7]}"): (1, 28),
        }
        return logs, probe, after

    def _audit(
        logs_in: list[dict[str, Any]],
        probe_in: dict[str, Any],
        after_in: dict[tuple[str, ...], tuple[int, int]],
        exp_in: list[dict[str, Any]] = exp_two,
    ) -> dict[str, Any]:
        return audit_protocol_case_records(
            expected_requests=exp_in,
            log_rows=logs_in,
            probe_samples=probe_in,
            owners=owners,
            counters_before={},
            counters_after=after_in,
            store_full_content=False,
        )

    # 1. Positive pass
    logs, probe, after = _base_audit_inputs()
    assert _audit(logs, probe, after)["accounted"] is True

    # 2. Duplicate log, 56+0 skew, missing charge, charge_day_mismatch, duplicate request_id_map
    logs_dup, probe_dup, after_dup = _base_audit_inputs()
    logs_dup.append(dict(logs_dup[0]))
    assert _audit(logs_dup, probe_dup, after_dup)["issues"].get("duplicate_log") == 1

    logs_sk, probe_sk, after_sk = _base_audit_inputs()
    after_sk[("user", "u0", day)] = (2, 56)
    after_sk[("user", "u1", day)] = (0, 0)
    assert _audit(logs_sk, probe_sk, after_sk)["issues"].get("user_counter_mismatch", 0) >= 1

    logs_nc, probe_nc, after_nc = _base_audit_inputs()
    probe_nc["charges"]["m-1"] = []
    assert _audit(logs_nc, probe_nc, after_nc)["issues"].get("missing_charge") == 1

    logs_day, probe_day, after_day = _base_audit_inputs()
    probe_day["charges"]["c-0"][0]["day"] = "2026-12-26"
    assert _audit(logs_day, probe_day, after_day)["issues"].get("charge_day_mismatch") == 1

    logs_dm, probe_dm, after_dm = _base_audit_inputs()
    probe_dm["request_id_map"]["m-1"] = ["amsg_1", "amsg_1"]
    assert _audit(logs_dm, probe_dm, after_dm)["issues"].get("duplicate_request_id_map") == 1

    # 3. Truncation 500/502 zero-billing positive pass vs unexpected charge failure
    trunc_exp = [
        {
            "bench_id": "tr-c",
            "account_idx": 0,
            "protocol": "chat",
            "status_code": 500,
            "expected_prompt_tokens": 0,
            "expected_completion_tokens": 0,
            "expected_amount": 0,
            "expect_billed": False,
        }
    ]
    trunc_log = [
        {
            "request_id": "tr-c",
            "user_id": "u0",
            "col_key_id": 101,
            "kid": "101",
            "col_project_id": "p0",
            "project_id": "p0",
            "surface": None,
            "client": "tr-c",
            "status_code": 500,
            "amount": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "estimated": False,
            "has_content": False,
            "logged_day": day,
        }
    ]
    trunc_probe = {
        "unattributed_charges": 0,
        "writes": {"tr-c": 100},
        "request_id_map": {"tr-c": ["tr-c"]},
        "charges": {},
    }
    assert (
        audit_protocol_case_records(
            expected_requests=trunc_exp,
            log_rows=trunc_log,
            probe_samples=trunc_probe,
            owners=owners,
            counters_before={},
            counters_after={},
            store_full_content=False,
        )["accounted"]
        is True
    )
    trunc_probe_bad = {**trunc_probe, "charges": {"tr-c": [{"user_id": "u0", "amount": 10}]}}
    assert (
        audit_protocol_case_records(
            expected_requests=trunc_exp,
            log_rows=trunc_log,
            probe_samples=trunc_probe_bad,
            owners=owners,
            counters_before={},
            counters_after={},
            store_full_content=False,
        )["issues"].get("unexpected_charge_for_unbilled_request")
        == 1
    )

    # 4. verify_disconnect_estimation positive & negative bounds
    body_m, _, _ = build_protocol_request(
        protocol="messages",
        model="bench-chat",
        input_profile="short_en_1k",
        bench_id="disc-m",
        stream=True,
        frames=100,
    )
    est_ok = verify_disconnect_estimation(
        protocol="messages",
        sent_body=body_m,
        frames_total=100,
        client_frames_received=3,
        mock_event={"outcome": "cancelled", "frames_sent": 4},
        probe_cancelled={"status": 499, "chars": 24, "estimated": True, "usage": True},
    )
    assert est_ok["ok"] is True and est_ok["expected_amount"] > 100
    assert (
        verify_disconnect_estimation(
            protocol="messages",
            sent_body=body_m,
            frames_total=100,
            client_frames_received=3,
            mock_event={"outcome": "cancelled", "frames_sent": 4},
            probe_cancelled={"status": 499, "chars": 800, "estimated": True, "usage": True},
        )["ok"]
        is False
    )
    assert (
        verify_disconnect_estimation(
            protocol="messages",
            sent_body=body_m,
            frames_total=100,
            client_frames_received=3,
            mock_event={"outcome": "cancelled", "frames_sent": 4},
            probe_cancelled={"status": 499, "chars": 24, "estimated": False, "usage": True},
        )["ok"]
        is False
    )


# ---------------------------------------------------------------------------
# 6. CLI exit gating, isolated single-gateway scope, multi-worker sweep & legacy entrypoint
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_cli_protocol_scope_isolation_multi_worker_gating_and_legacy_throughput(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Isolated single-gateway protocol_checks never pollutes main trial verdicts; sweep gates all workers."""
    # 1. Preset stability, compact UTF-8 bytes & reproduce command
    ps = preset_run_spec("protocol-smoke")
    assert (
        ps.traffic.frames,
        ps.traffic.ttft_ms,
        ps.traffic.frame_interval_ms,
        ps.experiment.duration_sec,
    ) == (
        100,
        10.0,
        20.0,
        6.0,
    )
    zh_body, _, zh_meta = build_protocol_request(
        protocol="messages",
        model="bench-chat",
        input_profile="zh_multi_turn_100k",
        bench_id="utf8-check",
        stream=True,
        frames=4,
    )
    assert len(serialize_protocol_body(zh_body)) == zh_meta.serialized_request_bytes
    assert len(json.dumps(zh_body).encode("utf-8")) > zh_meta.serialized_request_bytes * 1.5

    spec_custom, _ = parse_args_to_run_spec(
        [
            "--suite",
            "protocol-smoke",
            "--input-profile",
            "custom",
            "--compare-full-content",
            "--plan-only",
        ]
    )
    repro = build_reproduce_command(spec_custom)
    assert "--input-profile custom" in repro and "--compare-full-content" in repro

    # 2. _protocol_run_passed gate checks
    good_proto = {
        "all_passed": True,
        "execution_scope": {
            "topology": "single_gateway_isolated",
            "workers": 1,
            "shared_with_main_trial": False,
        },
        "protocols": ["chat", "messages"],
        "compare_full_content": True,
        "cases": {"input_profiles_and_context_overhead": {"passed": True}},
    }
    assert (
        _protocol_run_passed(
            {"runtime": {}},
            {"valid": True, "delivery_pass": True, "accounted": True, "target_pass": None},
            good_proto,
        )
        is True
    )
    assert (
        _protocol_run_passed(
            {"runtime": {}},
            {"valid": True, "delivery_pass": True, "accounted": False, "target_pass": None},
            good_proto,
        )
        is False
    )
    assert (
        _protocol_run_passed(
            {"runtime": {"abort_reason": "drain_timeout"}},
            {"valid": True, "delivery_pass": True, "accounted": True, "target_pass": None},
            good_proto,
        )
        is False
    )
    assert (
        _protocol_run_passed(
            {"runtime": {}, "calibration_status": "failed"},
            {"valid": True, "delivery_pass": True, "accounted": True, "target_pass": None},
            good_proto,
        )
        is False
    )

    # 3. Multi-worker sweep (--workers 1,2 --topology ports --protocol-checks):
    #    - protocol_checks.json written at sweep root with isolated single-gateway scope
    #    - NEITHER w1 NOR w2 trial.json verdict is polluted with protocol_checks / protocol_pass
    #    - Failing w1 (accounted=False) while w2 & protocol_checks pass -> rc == 1
    #    - Aborted bundle -> rc == 1 and trial.json stays valid=False
    #    - Failing protocol_checks while w1 & w2 pass -> rc == 1, while w2 trial.json stays pure
    eng = _make_engine_info()

    def _make_fake_runner(
        *, fail_workers: set[int] = frozenset(), abort_workers: set[int] = frozenset()
    ) -> Any:
        def _runner(spec: RunSpec, alloc: Any) -> None:
            assert spec.observability.output_dir is not None
            spec.observability.output_dir.mkdir(parents=True, exist_ok=True)
            w = spec.deployment.workers
            rt = {"abort_reason": "drain_timeout"} if w in abort_workers else {}
            m = build_manifest(
                spec=spec,
                allocation=alloc,
                engine=eng,
                database={"mode": "private-tmpfs", "private_container": True},
                runtime=rt,
            )
            t = build_streaming_trial_record(
                trial_id="c2-r1",
                repeat_index=1,
                load={
                    "concurrency": 2,
                    "avg_active_streams": 2.0,
                    "delivered_frames_per_sec": 100.0,
                    "target_frames_per_sec": 100.0,
                    "requests_started": 4,
                    "streams_completed": 4,
                    "added_ttft_ms": {"count": 4, "p50": 1.0, "p95": 2.0, "p99": 3.0},
                    "itl_ms": {"count": 100, "p50": 20.0, "p95": 21.0, "p99": 22.0},
                    "error_rate": 0.0,
                    "window_error_rate": 0.0,
                    "valid_run": True,
                    "measured_window_sec": 6.0,
                    "integrity": {},
                },
                telemetry={
                    "rusage": {"wall_sec": 6.0, "cpu_percent": 5.0},
                    "log_queue": {"dropped_window": 0, "failed_window": 0},
                },
                rss={"peak_mb": 100.0, "steady_sample_count": 3},
                warmup_idle_rss_mb=95.0,
                configured_window_s=6.0,
                audit={
                    "accounted": w not in fail_workers,
                    "issues": {"mismatch": 1} if w in fail_workers else {},
                },
                request_probe="detail",
            )
            write_run_bundle(spec.observability.output_dir, m, [t], allow_existing=True)

        return _runner

    def _stub_proto(all_passed: bool) -> Any:
        def _fn(**kwargs: Any) -> dict[str, Any]:
            res = {**good_proto, "all_passed": all_passed}
            out_p = kwargs.get("output_path")
            if out_p is not None:
                Path(out_p).parent.mkdir(parents=True, exist_ok=True)
                Path(out_p).write_text(json.dumps(res, indent=2), encoding="utf-8")
            return res

        return _fn

    # 3a. Both w1 & w2 pass, protocol_checks fails -> rc=1, w2 trial verdict NOT polluted!
    out_mw_pfail = tmp_path / "mw-proto-fail"
    monkeypatch.setattr("benchmark.streaming.run.run_from_spec", _make_fake_runner())
    monkeypatch.setattr("benchmark.common.protocol_suite.run_protocol_suite", _stub_proto(False))
    rc = bench_cli_main(
        [
            "--suite",
            "protocol-smoke",
            "--workers",
            "1,2",
            "--topology",
            "ports",
            "--output",
            str(out_mw_pfail),
        ]
    )
    assert rc == 1
    assert (out_mw_pfail / "protocol_checks.json").is_file()
    w2_trial = json.loads((out_mw_pfail / "w2" / "trial.json").read_text(encoding="utf-8"))
    assert "protocol_checks" not in w2_trial
    assert "protocol_pass" not in w2_trial["verdict"]
    assert w2_trial["verdict"]["valid"] is True and w2_trial["verdict"]["accounted"] is True

    # 3b. w1 fails accounted, w2 & protocol_checks pass -> rc=1
    out_mw_w1fail = tmp_path / "mw-w1-fail"
    monkeypatch.setattr(
        "benchmark.streaming.run.run_from_spec", _make_fake_runner(fail_workers={1})
    )
    monkeypatch.setattr("benchmark.common.protocol_suite.run_protocol_suite", _stub_proto(True))
    assert (
        bench_cli_main(
            [
                "--suite",
                "protocol-smoke",
                "--workers",
                "1,2",
                "--topology",
                "ports",
                "--output",
                str(out_mw_w1fail),
            ]
        )
        == 1
    )

    # 3c. Single-worker aborted run -> rc=1, trial.json stays valid=False, summary.md renders isolated scope & smoke label
    out_abort = tmp_path / "single-abort"
    monkeypatch.setattr(
        "benchmark.streaming.run.run_from_spec", _make_fake_runner(abort_workers={1})
    )
    monkeypatch.setattr("benchmark.common.protocol_suite.run_protocol_suite", _stub_proto(True))
    assert (
        bench_cli_main(
            ["--suite", "protocol-smoke", "--compare-full-content", "--output", str(out_abort)]
        )
        == 1
    )
    ab_trial = json.loads((out_abort / "trial.json").read_text(encoding="utf-8"))
    assert ab_trial["verdict"]["valid"] is False
    assert "protocol_pass" not in ab_trial["verdict"]
    summary_md = (out_abort / "summary.md").read_text(encoding="utf-8")
    assert "isolated single-gateway, separate from main trial verdict" in summary_md
    assert "smoke_sample_only(n=1/cell, not_overhead_benchmark)" in summary_md

    # Also verify direct render_summary_markdown preserves explicit scope
    ab_manifest = json.loads((out_abort / "manifest.json").read_text(encoding="utf-8"))
    rendered = render_summary_markdown(ab_manifest, ab_trial["trials"], ab_trial["verdict"])
    assert "topology=`single_gateway_isolated`, workers=1" in rendered

    # 4. Legacy benchmark.throughput.run.main --report-dir (SMT/cpuset-safe stub)
    from benchmark.throughput import run as tp_run

    out_tp, rep_tp = tmp_path / "legacy-tp-out", tmp_path / "legacy-tp-rep"
    block_stat = tmp_path / "stat"
    block_stat.write_text("0 0 0 0 0 0 0 0 0 0 0\n", encoding="utf-8")

    async def _fake_tp_run(args: Any, tmp_dir: Path) -> None:
        args._engine_info = _make_engine_info(tmp_dir / "engine")
        args._direct_report = None
        args._run_meta = {
            "runtime": {"event_loop_class": "uvloop"},
            "database_info": {"mode": "private-tmpfs", "private_container": True},
            "run_reports": [],
        }

    monkeypatch.setattr(tp_run, "run", _fake_tp_run)
    monkeypatch.setattr("benchmark.common.config.detect_allowed_cpus", lambda: tuple(range(16)))
    monkeypatch.setattr("benchmark.common.config._default_sibling_reader", lambda cpu: str(cpu))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "benchmark.throughput.run",
            "--rates",
            "10",
            "--warm",
            "1",
            "--seconds",
            "2",
            "--accounts",
            "8",
            "--cpus",
            "0,1,2,3,4,5,6",
            "--block",
            str(block_stat),
            "--output",
            str(out_tp),
            "--report-dir",
            str(rep_tp),
        ],
    )
    tp_run.main()
    assert (rep_tp / "manifest.json").is_file() and (rep_tp / "trial.json").is_file()


# ---------------------------------------------------------------------------
# 7. Go engine loopback tests (real translator proxy + Go Mock + strict fault checks)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def go_engine_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Compile benchmark/common/engine.go once for loopback protocol tests."""
    if shutil.which("go") is None:
        pytest.skip("go toolchain not available")
    return go_engine()


@contextlib.contextmanager
def _running_mock_and_messages_proxy(
    binary: Path,
    tmp_path: Path,
    *,
    ttft_ms: float = 15.0,
    interval_ms: float = 8.0,
    frames: int = 6,
) -> Iterator[tuple[str, str]]:
    """Start loopback Go OpenAI Mock + loopback proxy using the REAL gateway Anthropic translator."""
    addr_file = tmp_path / f"mock-{time.time_ns()}.addr"
    proc = subprocess.Popen(
        [
            str(binary),
            "mock",
            "--addr",
            "127.0.0.1:0",
            "--addr-file",
            str(addr_file),
            "--ttft-ms",
            str(ttft_ms),
            "--frame-interval-ms",
            str(interval_ms),
            "--frames",
            str(frames),
            "--expected-model",
            "bench-upstream",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    deadline = time.monotonic() + 10.0
    while not addr_file.exists() or not addr_file.read_text(encoding="utf-8").strip():
        assert proc.poll() is None and time.monotonic() < deadline
        time.sleep(0.05)
    mock_url = f"http://{addr_file.read_text(encoding='utf-8').strip()}"

    class _TranslatingHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            raw_body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            body = json.loads(raw_body.decode("utf-8"))
            if self.path == "/v1/chat/completions":
                req = urllib.request.Request(
                    f"{mock_url}/v1/chat/completions",
                    data=raw_body,
                    method="POST",
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=15.0) as up:
                    data = up.read()
                    self.send_response(up.status)
                    self.send_header(
                        "Content-Type", up.headers.get("Content-Type", "application/json")
                    )
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                return

            if self.path != "/v1/messages":
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            oai_msgs, oai_params = anthropic_request_to_openai(body)
            is_stream = bool(body.get("stream"))
            oai_body: dict[str, Any] = {
                "model": "bench-upstream",
                "messages": oai_msgs,
                "stream": is_stream,
            }
            if is_stream:
                oai_body["stream_options"] = {"include_usage": True}
            if "tools" in oai_params:
                oai_body["tools"] = oai_params["tools"]
            up_req = urllib.request.Request(
                f"{mock_url}/v1/chat/completions",
                data=json.dumps(oai_body).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            if not is_stream:
                with urllib.request.urlopen(up_req, timeout=15.0) as up:
                    oai_resp = json.loads(up.read().decode("utf-8"))
                out_bytes = json.dumps(
                    openai_response_to_anthropic(oai_resp, model=body.get("model", "bench-chat"))
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out_bytes)))
                self.end_headers()
                self.wfile.write(out_bytes)
                return

            translator = OpenAIToAnthropicStreamTranslator(
                model=body.get("model", "bench-chat"), input_tokens_estimate=16
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                with urllib.request.urlopen(up_req, timeout=15.0) as up:
                    for raw_line in up:
                        if not raw_line.startswith(b"data:"):
                            continue
                        trimmed = raw_line[5:].strip()
                        if trimmed == b"[DONE]":
                            for frame in translator.finalize():
                                self.wfile.write(frame)
                                self.wfile.flush()
                            break
                        for frame in translator.feed(json.loads(trimmed.decode("utf-8"))):
                            self.wfile.write(frame)
                            self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _TranslatingHandler)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        yield mock_url, f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()
        proc.terminate()
        proc.wait(timeout=5)


def _run_go_json(binary: Path, subcmd: str, **flags: Any) -> Any:
    cmd = [str(binary), subcmd]
    for k, v in flags.items():
        cmd.extend([f"--{k.replace('_', '-')}", str(v)])
    return json.loads(subprocess.run(cmd, capture_output=True, text=True, check=True).stdout)


@pytest.mark.unit
def test_go_engine_messages_load_requests_mixed_disconnect_and_direct_guard(
    go_engine_binary: Path, tmp_path: Path
) -> None:
    """Go load/requests/mixed/disconnect execute Messages through real translator + OpenAI Mock."""
    with _running_mock_and_messages_proxy(go_engine_binary, tmp_path, frames=4) as (
        mock_url,
        proxy_url,
    ):
        tmpl = tmp_path / "zh_100k_messages.json"
        write_payload_template(
            tmpl,
            protocol="messages",
            model="bench-chat",
            input_profile="zh_multi_turn_100k",
            stream=True,
            frames=6,
        )

        # 1. Go load --protocol messages (100 KiB ZH + slow-read-ms)
        ld = _run_go_json(
            go_engine_binary,
            "load",
            url=proxy_url,
            mock_url=mock_url,
            model="bench-chat",
            protocol="messages",
            payload_template=tmpl,
            concurrency=2,
            frames=6,
            frame_interval_ms=8,
            ramp_sec=0.2,
            duration_sec=1.5,
            slow_read_ms=2,
        )
        assert ld["valid_run"] is True and ld["protocol"] == "messages"
        assert ld["streams_completed"] >= 2 and ld["error_count"] == 0
        assert ld["wire_sse_events"] > ld["window_frames"] and ld["request_bytes_avg"] >= 95_000
        assert ld["integrity"]["block_protocol_errors"] == 0
        assert ld["integrity"]["stop_reason_mismatch_streams"] == 0

        with urllib.request.urlopen(f"{mock_url}/__mock__/events?after=0", timeout=5.0) as r:
            evs = json.loads(r.read().decode("utf-8"))["events"]
        assert evs and all(
            ev["request_path"] == "/v1/chat/completions" and ev["request_bytes"] >= 95_000
            for ev in evs
        )

        # 2. Direct guard: /v1/messages directly to OpenAI-only Mock gets 404
        ld_bad = _run_go_json(
            go_engine_binary,
            "load",
            url=mock_url,
            mock_url=mock_url,
            model="bench-upstream",
            protocol="messages",
            concurrency=1,
            frames=2,
            frame_interval_ms=5,
            ramp_sec=0,
            duration_sec=0.5,
        )
        assert ld_bad["valid_run"] is False and ld_bad["status_counts"].get("404", 0) >= 1

        # 3. Go requests --protocol messages (JSON & short stream)
        for frames_val in (0, 4):
            rows = _run_go_json(
                go_engine_binary,
                "requests",
                url=proxy_url,
                model="bench-chat",
                protocol="messages",
                prefix=f"mreq{frames_val}",
                rate=6,
                seconds=1,
                frames=frames_val,
                size=256,
            )
            assert len(rows) == 6
            assert all(
                r["Result"] == "ok"
                and r["Status"] == 200
                and r["UsagePrompt"] == 16
                and r["UsageCompletion"] == max(1, frames_val)
                and r["RequestBytes"] > 0
                and r["WireBytes"] > 0
                for r in rows
            )

        # 4. Go mixed --protocol messages
        mx = _run_go_json(
            go_engine_binary,
            "mixed",
            url=proxy_url,
            mock_url=mock_url,
            model="bench-chat",
            protocol="messages",
            prefix="mmix",
            ramp_sec=0.2,
            duration_sec=1.2,
            long_concurrency=2,
            long_frames=6,
            long_ttft_ms=20,
            long_frame_interval_ms=10,
            short_rate=5,
            short_frames=0,
            short_ttft_ms=5,
            short_prompt_bytes=256,
        )
        assert mx["valid_run"] is True, mx["invalid_reasons"]
        assert (
            mx["long"]["streams_completed"] >= 2 and mx["short"]["ok"] == mx["short"]["scheduled"]
        )
        assert mx["response_plan_audit"]["plan_mismatches"] == 0

        # 5. Go disconnect check with short_en_1k payload template actually sends >= 1 KiB
        disc_tmpl = tmp_path / "disc_1k_messages.json"
        write_payload_template(
            disc_tmpl,
            protocol="messages",
            model="bench-chat",
            input_profile="short_en_1k",
            stream=True,
            frames=40,
        )
        disc = _run_go_json(
            go_engine_binary,
            "load",
            url=proxy_url,
            mock_url=mock_url,
            model="bench-chat",
            protocol="messages",
            payload_template=disc_tmpl,
            frames=40,
            frame_interval_ms=20,
            disconnect_count=3,
        )
        assert disc["upstream_released"] is True and disc["reacquire_all_ok"] is True
        assert disc["request_bytes_avg"] >= 1000


@pytest.mark.unit
def test_go_mock_modes_faults_and_tool_schema_verification_loopback(
    go_engine_binary: Path, tmp_path: Path
) -> None:
    """Go Mock executes tool_call/truncated/reasoning/fault modes & verifies received tool schemas."""
    with _running_mock_and_messages_proxy(go_engine_binary, tmp_path, frames=4) as (
        mock_url,
        proxy_url,
    ):

        def _post(url: str, body: dict[str, Any], headers: dict[str, str]) -> bytes:
            req = urllib.request.Request(
                url, data=serialize_protocol_body(body), method="POST", headers=headers
            )
            with urllib.request.urlopen(req, timeout=15.0) as r:
                assert r.status == 200
                return r.read()

        # 1. Complete & truncated tool calls + reasoning through real Messages translator
        b_ok, h_ok, _ = build_protocol_request(
            protocol="messages",
            model="bench-chat",
            bench_id="mock-tool-ok",
            stream=True,
            frames=3,
            include_tools=True,
            extra_tags=("[mode:tool_call]",),
        )
        v_ok = validate_sse_stream(
            "messages",
            [(0, _post(f"{proxy_url}/v1/messages", b_ok, h_ok))],
            expected_frames=0,
            expected_completion_tokens=3,
            expected_stop_reason="tool_use",
            expect_tool_calls=True,
            expected_tool_count=1,
            expected_tool_name="bench_lookup",
        )
        assert v_ok["ok"] is True
        assert v_ok["tool_calls"][0]["parsed_arguments"] == {"path": "/tmp/bench.txt", "lines": 42}

        b_bad, h_bad, _ = build_protocol_request(
            protocol="messages",
            model="bench-chat",
            bench_id="mock-tool-bad",
            stream=True,
            frames=2,
            include_tools=True,
            extra_tags=("[mode:tool_call_truncated]",),
        )
        v_bad = validate_sse_stream(
            "messages",
            [(0, _post(f"{proxy_url}/v1/messages", b_bad, h_bad))],
            expected_frames=0,
            expected_completion_tokens=2,
            expected_stop_reason="tool_use",
            expect_tool_calls=True,
            expected_tool_count=1,
            expected_tool_name="bench_lookup",
        )
        assert v_bad["ok"] is False and "incomplete_tool_arguments:index=0" in v_bad["issues"]

        b_r, h_r, _ = build_protocol_request(
            protocol="messages",
            model="bench-chat",
            bench_id="mock-reas",
            stream=True,
            frames=3,
            extra_tags=("[mode:reasoning][reasoning_frames:2]",),
        )
        v_r = validate_sse_stream(
            "messages",
            [(0, _post(f"{proxy_url}/v1/messages", b_r, h_r))],
            expected_frames=3,
            expected_completion_tokens=5,
            expected_reasoning_frames=2,
        )
        assert v_r["ok"] is True and v_r["block_order"] == ["thinking", "text"]

        # 2. Fault tags: truncate_after:3 & trailing_fulltext
        for tag, exp_frames in (("[fault:truncate_after:3]", 6), ("[fault:trailing_fulltext]", 4)):
            bf, hf, _ = build_protocol_request(
                protocol="chat",
                model="bench-upstream",
                bench_id=f"mock-fault-{exp_frames}",
                stream=True,
                frames=exp_frames,
                extra_tags=(tag,),
            )
            vf = validate_sse_stream(
                "chat",
                [(0, _post(f"{mock_url}/v1/chat/completions", bf, hf))],
                expected_frames=exp_frames,
                expected_completion_tokens=exp_frames,
            )
            assert vf["ok"] is False

        # 3. Non-stream JSON parity (Chat vs Messages)
        bc, hc, _ = build_protocol_request(
            protocol="chat", model="bench-upstream", bench_id="j-c", stream=False, frames=0
        )
        bm, hm, _ = build_protocol_request(
            protocol="messages", model="bench-chat", bench_id="j-m", stream=False, frames=0
        )
        vc = validate_json_response(
            "chat", json.loads(_post(f"{mock_url}/v1/chat/completions", bc, hc))
        )
        vm = validate_json_response(
            "messages", json.loads(_post(f"{proxy_url}/v1/messages", bm, hm))
        )
        assert compare_protocol_parity(chat_result=vc, messages_result=vm)["parity_pass"] is True

        # 4. Tool schema verification: tools:[{}] marked valid=False; 12-tool long_tools_300k SHA256 matches!
        _post(
            f"{mock_url}/v1/chat/completions",
            {
                "model": "bench-upstream",
                "stream": False,
                "messages": [{"role": "user", "content": "[bench_id:bogus-tool] hi"}],
                "tools": [{}],
            },
            {"Content-Type": "application/json"},
        )
        b_300, h_300, _ = build_protocol_request(
            protocol="messages",
            model="bench-chat",
            input_profile="long_tools_300k",
            bench_id="real-tools-300k",
            stream=False,
            frames=0,
        )
        _post(f"{proxy_url}/v1/messages", b_300, h_300)

        with urllib.request.urlopen(f"{mock_url}/__mock__/events?after=0", timeout=5.0) as r_ev:
            evs_by_id = {
                e["bench_id"]: e for e in json.loads(r_ev.read().decode("utf-8"))["events"]
            }

        assert evs_by_id["bogus-tool"]["tools"][0]["valid"] is False
        chk_bogus = verify_mock_received_tools(
            evs_by_id["bogus-tool"], expected_mock_tool_summaries(b_ok, "messages")
        )
        assert chk_bogus["ok"] is False and "invalid_tool_schema" in str(chk_bogus["reason"])

        exp_300 = expected_mock_tool_summaries(b_300, "messages")
        assert len(exp_300) == 12
        assert verify_mock_received_tools(evs_by_id["real-tools-300k"], exp_300)["ok"] is True


@pytest.mark.unit
def test_go_engine_strict_stream_validation_and_disconnect_errors_loopback(
    go_engine_binary: Path,
) -> None:
    """Go engine rejects bad stop_reason, misordered Messages, duplicate fulltext, Chat error/bad JSON, block mismatch & disconnect errors."""
    mode = {"kind": "chat_bad_finish"}

    class _FaultHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/__mock__/stats":
                out = json.dumps({"active_streams": 0, "client_disconnects": 1}).encode()
            elif self.path.startswith("/__mock__/events"):
                out = json.dumps({"events": [], "next_seq": 0, "dropped_events": 0}).encode()
            else:
                out = b"{}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def do_POST(self) -> None:
            _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if self.path in ("/__mock__/drain", "/__mock__/reset"):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
                return

            k = mode["kind"]
            if k == "chat_json_bad_finish":
                out = json.dumps(
                    {
                        "id": "c1",
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "[000000]"},
                                "finish_reason": "length",
                            }
                        ],
                        "usage": {"prompt_tokens": 16, "completion_tokens": 1},
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
                return

            payloads = {
                "chat_bad_finish": (
                    b'data: {"choices":[{"delta":{"content":"[000000]"},"finish_reason":"length"}]}\n\n'
                    b'data: {"choices":[],"usage":{"prompt_tokens":16,"completion_tokens":1}}\n\n'
                    b"data: [DONE]\n\n"
                ),
                "chat_dup_fulltext": (
                    b'data: {"choices":[{"delta":{"content":"[000000][000001]"}}]}\n\n'
                    b'data: {"choices":[{"delta":{"content":"[000000][000001]"},"finish_reason":"stop"}]}\n\n'
                    b'data: {"choices":[],"usage":{"prompt_tokens":16,"completion_tokens":2}}\n\n'
                    b"data: [DONE]\n\n"
                ),
                "chat_mid_error": (
                    b'data: {"choices":[{"delta":{"content":"[000000]"}}]}\n\n'
                    b'data: {"error":{"message":"mid"}}\n\n'
                    b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                    b'data: {"choices":[],"usage":{"prompt_tokens":16,"completion_tokens":1}}\n\n'
                    b"data: [DONE]\n\n"
                ),
                "chat_bad_json": (
                    b'data: {"choices":[{"delta":{"content":"[000000]"}}]}\n\n'
                    b"data: {not-valid-json\n\n"
                    b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                    b'data: {"choices":[],"usage":{"prompt_tokens":16,"completion_tokens":1}}\n\n'
                    b"data: [DONE]\n\n"
                ),
                "msg_misordered": (
                    b'data: {"type":"message_start","message":{"id":"m1","usage":{"input_tokens":16}}}\n\n'
                    b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":1}}\n\n'
                    b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
                    b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"[000000]"}}\n\n'
                    b'data: {"type":"content_block_stop","index":0}\n\n'
                    b'data: {"type":"message_stop"}\n\n'
                ),
                "msg_block_mismatch": (
                    b'data: {"type":"message_start","message":{"id":"m1","usage":{"input_tokens":16}}}\n\n'
                    b'data: {"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":""}}\n\n'
                    b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"[000000]"}}\n\n'
                    b'data: {"type":"content_block_stop","index":0}\n\n'
                    b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":1}}\n\n'
                    b'data: {"type":"message_stop"}\n\n'
                ),
                "disc_ooo": b'data: {"choices":[{"delta":{"content":"[000002][000000][000001]"}}]}\n\n',
                "disc_err": (
                    b'data: {"choices":[{"delta":{"content":"[000000]"}}]}\n\n'
                    b'data: {"error":{"message":"disc_boom"}}\n\n'
                    b'data: {"choices":[{"delta":{"content":"[000001][000002]"}}]}\n\n'
                ),
            }
            out = payloads[k]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _FaultHandler)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        # 1. Chat JSON bad finish_reason -> Result != ok
        mode["kind"] = "chat_json_bad_finish"
        rows = _run_go_json(
            go_engine_binary,
            "requests",
            url=url,
            model="bench-chat",
            protocol="chat",
            rate=2,
            seconds=1,
            frames=0,
        )
        assert all(r["Result"] != "ok" for r in rows)

        # 2. Stream faults in Go load: every fault MUST yield valid_run=False and error_count > 0
        for kind, proto, frames_n in (
            ("chat_bad_finish", "chat", 1),
            ("chat_dup_fulltext", "chat", 2),
            ("chat_mid_error", "chat", 1),
            ("chat_bad_json", "chat", 1),
            ("msg_misordered", "messages", 1),
            ("msg_block_mismatch", "messages", 1),
        ):
            mode["kind"] = kind
            ld = _run_go_json(
                go_engine_binary,
                "load",
                url=url,
                mock_url=url,
                model="bench-chat",
                protocol=proto,
                concurrency=1,
                frames=frames_n,
                frame_interval_ms=5,
                ramp_sec=0,
                duration_sec=0.3,
            )
            assert ld["valid_run"] is False, (kind, ld)
            assert ld["error_count"] >= 1, (kind, ld)
            if kind == "chat_dup_fulltext":
                # Duplicate trailing [0,1] MUST NOT inflate window_frames!
                assert (
                    ld["integrity"]["out_of_order_frames"] >= 1
                    or ld["integrity"]["duplicate_frames"] >= 1
                )
                assert ld["window_frames"] <= 2 * ld["requests_started"]

        # 3. Go runDisconnectCheck rejects out-of-order & error-before-frame-2
        for dkind in ("disc_ooo", "disc_err"):
            mode["kind"] = dkind
            disc = _run_go_json(
                go_engine_binary,
                "load",
                url=url,
                mock_url=url,
                model="bench-chat",
                protocol="chat",
                frames=20,
                frame_interval_ms=5,
                disconnect_count=1,
            )
            assert disc["cancelled_after_frame_2"] == 0, (dkind, disc)
            assert disc["errors"], (dkind, disc)
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# Strict r3 anomaly, event-order reasoning, tool text, and transport-error tests
# ---------------------------------------------------------------------------


def _wire_for_protocol(
    protocol: str, oai_chunks: list[tuple[int, bytes]]
) -> list[tuple[int, bytes]]:
    return oai_chunks if protocol == "chat" else _translate_oai_chunks(oai_chunks)


@pytest.mark.parametrize("protocol", SUPPORTED_PROTOCOLS)
def test_truncation_verifier_rejects_wrong_sequence_and_arbitrary_errors(protocol: str) -> None:
    """Truncation passes ONLY for exact [0,1,2] + closed block (Messages) + valid terminal error."""
    err_ev = (
        b'data: {"error":{"message":"upstream truncated","type":"server_error","code":500}}\n\n'
        if protocol == "chat"
        else b'event: error\ndata: {"type":"error","error":{"type":"api_error","message":"upstream truncated"}}\n\n'
    )
    malformed_err = (
        b'data: {"error":{}}\n\n'
        if protocol == "chat"
        else b'event: error\ndata: {"type":"error"}\n\n'
    )
    oai_good = [(i * 100, _oai_sse({"content": f"[{i:06d}]"})) for i in range(3)]
    oai_bad_seq = [(i * 100, _oai_sse({"content": f"[{n:06d}]"})) for i, n in enumerate((0, 1, 4))]
    prefix_good = oai_good if protocol == "chat" else _translate_oai_chunks(oai_good, abort=True)
    prefix_bad_seq = (
        oai_bad_seq if protocol == "chat" else _translate_oai_chunks(oai_bad_seq, abort=True)
    )
    good_chunks = [*prefix_good, (400, err_ev)]
    raw_ok = {"status": 200, "error": None}
    mev_ok = {"outcome": "truncated", "frames_sent": 3}

    v_good = validate_sse_stream(
        protocol, good_chunks, expected_frames=10, expected_completion_tokens=10
    )
    assert verify_truncation_result(protocol, raw_ok, v_good, mev_ok) is True

    # Coalesced Chat (all 3 frames in 1 SSE event -> terminal error at ev_idx=1 < 3) MUST pass.
    if protocol == "chat":
        v_coal = validate_sse_stream(
            "chat",
            [(100, _oai_sse({"content": "[000000][000001][000002]"})), (200, err_ev)],
            expected_frames=10,
            expected_completion_tokens=10,
        )
        assert verify_truncation_result("chat", raw_ok, v_coal, mev_ok) is True
    else:
        # Messages without translator.abort() (unclosed content block) MUST fail.
        v_unclosed = validate_sse_stream(
            "messages",
            [*_translate_oai_chunks(oai_good, abort=False), (400, err_ev)],
            expected_frames=10,
            expected_completion_tokens=10,
        )
        assert verify_truncation_result("messages", raw_ok, v_unclosed, mev_ok) is False

    # Counterexamples that MUST fail: wrong sequence [0,1,4], corrupt JSON, early error, malformed error.
    for bad_chunks in (
        [*prefix_bad_seq, (400, err_ev)],
        [*prefix_good, (350, b"data: {corrupt\n\n"), (400, err_ev)],
        [(50, err_ev), *prefix_good],
        [(50, malformed_err), *prefix_good],
        [*prefix_good, (400, malformed_err)],
    ):
        v_bad = validate_sse_stream(
            protocol, bad_chunks, expected_frames=10, expected_completion_tokens=10
        )
        assert verify_truncation_result(protocol, raw_ok, v_bad, mev_ok) is False

    # Transport error after HTTP 200 MUST fail.
    assert (
        verify_truncation_result(
            protocol,
            {"status": 200, "error": "ClientPayloadError:missing chunk terminator"},
            v_good,
            mev_ok,
        )
        is False
    )


@pytest.mark.parametrize("protocol", SUPPORTED_PROTOCOLS)
def test_trailing_fulltext_verifier_requires_exact_two_rounds_and_terminal_stop(
    protocol: str,
) -> None:
    """Trailing full-text passes ONLY for exact [0,1,2,3,0,1,2,3] with valid stop and usage."""
    base = [(i * 100, _oai_sse({"content": f"[{i:06d}]"})) for i in range(4)]
    oai_exact = [
        *base,
        (400, _oai_sse({"content": "[000000][000001][000002][000003]"}, finish_reason="stop")),
        (500, _oai_usage_sse(16, 4)),
        (600, b"data: [DONE]\n\n"),
    ]
    oai_only_last = [
        *base,
        (400, _oai_sse({"content": "[000003]"}, finish_reason="stop")),
        (500, _oai_usage_sse(16, 4)),
        (600, b"data: [DONE]\n\n"),
    ]
    exact = _wire_for_protocol(protocol, oai_exact)
    only_last = _wire_for_protocol(protocol, oai_only_last)
    no_stop = exact[:-1]
    if protocol == "chat":
        no_usage = [*oai_exact[:-2], (600, b"data: [DONE]\n\n")]
    else:
        no_usage = [
            *exact[:-2],
            (
                500,
                b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}\n\n',
            ),
            (600, b'event: message_stop\ndata: {"type":"message_stop"}\n\n'),
        ]

    raw_ok = {"status": 200, "error": None}
    v_exact = validate_sse_stream(protocol, exact, expected_frames=4, expected_completion_tokens=4)
    assert verify_trailing_fulltext_result(protocol, raw_ok, v_exact, expected_frames=4) is True

    # [0,1,2,3,3] MUST fail (not the exact two-round Mock full-text sequence).
    v_last = validate_sse_stream(
        protocol, only_last, expected_frames=4, expected_completion_tokens=4
    )
    assert verify_trailing_fulltext_result(protocol, raw_ok, v_last, expected_frames=4) is False

    # Dropping usage or terminal stop MUST fail.
    v_no_usage = validate_sse_stream(
        protocol, no_usage, expected_frames=4, expected_completion_tokens=4
    )
    assert verify_trailing_fulltext_result(protocol, raw_ok, v_no_usage, expected_frames=4) is False

    v_no_stop = validate_sse_stream(
        protocol, no_stop, expected_frames=4, expected_completion_tokens=4
    )
    assert verify_trailing_fulltext_result(protocol, raw_ok, v_no_stop, expected_frames=4) is False

    # Post-stop transport error MUST fail.
    assert (
        verify_trailing_fulltext_result(
            protocol,
            {"status": 200, "error": "TimeoutError:read timed out"},
            v_exact,
            expected_frames=4,
        )
        is False
    )


@pytest.mark.parametrize("protocol", SUPPORTED_PROTOCOLS)
def test_reasoning_order_uses_event_order_not_chunk_timestamp(protocol: str) -> None:
    """Coalesced same-ts reasoning+text passes; Chat reasoning moved after text fails."""
    oai_good = [
        (1000, _oai_sse({"reasoning_content": "[R000000]"})),
        (1000, _oai_sse({"reasoning_content": "[R000001]"})),
        (1000, _oai_sse({"reasoning_content": "[R000002]"})),
        (1000, _oai_sse({"content": "[000000]"})),
        (1000, _oai_sse({"content": "[000001]"}, finish_reason="stop")),
        (1000, _oai_usage_sse(16, 5)),
        (1000, b"data: [DONE]\n\n"),
    ]
    coalesced = b"".join(raw for _, raw in _wire_for_protocol(protocol, oai_good))
    val = validate_sse_stream(
        protocol,
        [(1000, coalesced)],
        expected_frames=2,
        expected_completion_tokens=5,
        expected_reasoning_frames=3,
    )
    assert val["ok"] is True, val["issues"]
    assert val["first_reasoning_us"] == val["first_valid_text_us"] == 1000
    assert val["last_reasoning_event_idx"] < val["first_valid_text_event_idx"]
    assert verify_reasoning_result(protocol, {"status": 200, "error": None}, val) is True

    if protocol == "chat":
        # Reasoning frames [R000001][R000002] moved AFTER text MUST fail even though
        # first_reasoning_us (1000) < first_valid_text_us (2000).
        chat_reas_after_text = [
            (1000, _oai_sse({"reasoning_content": "[R000000]"})),
            (2000, _oai_sse({"content": "[000000]"})),
            (3000, _oai_sse({"reasoning_content": "[R000001]"})),
            (4000, _oai_sse({"reasoning_content": "[R000002]"})),
            (5000, _oai_sse({"content": "[000001]"}, finish_reason="stop")),
            (6000, _oai_usage_sse(16, 5)),
            (7000, b"data: [DONE]\n\n"),
        ]
        v_bad = validate_sse_stream(
            "chat",
            chat_reas_after_text,
            expected_frames=2,
            expected_completion_tokens=5,
            expected_reasoning_frames=3,
        )
        assert v_bad["ok"] is False
        assert any(x.startswith("reasoning_after_text:") for x in v_bad["issues"])
        assert verify_reasoning_result("chat", {"status": 200, "error": None}, v_bad) is False


@pytest.mark.parametrize("protocol", SUPPORTED_PROTOCOLS)
def test_tool_stream_rejects_unexpected_text_and_transport_error(protocol: str) -> None:
    """expected_frames=0 rejects stray text ('oops'); HTTP 200 + raw['error'] fails transport."""
    oai_tool_with_text = [
        (100, _oai_sse({"content": "oops"})),
        (
            200,
            _oai_sse(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "bench_lookup", "arguments": '{"path":"/a"}'},
                        }
                    ]
                },
                finish_reason="tool_calls",
            ),
        ),
        (300, _oai_usage_sse(16, 2)),
        (400, b"data: [DONE]\n\n"),
    ]
    chunks = _wire_for_protocol(protocol, oai_tool_with_text)
    val = validate_sse_stream(
        protocol,
        chunks,
        expected_frames=0,
        expected_completion_tokens=2,
        expected_stop_reason="tool_calls" if protocol == "chat" else "tool_use",
        expect_tool_calls=True,
        expected_tool_count=1,
        expected_tool_name="bench_lookup",
    )
    assert val["ok"] is False
    assert "unexpected_text_content" in val["issues"]
    assert val["full_text"] == "oops"

    assert _transport_ok({"status": 200, "error": None}) is True
    assert _transport_ok({"status": 200, "error": "ClientPayloadError:missing EOF chunk"}) is False
