"""Unit, counterexample, and loopback Go-engine tests for PR 5 protocols, input sets, and anomalies."""

from __future__ import annotations

import contextlib
import json
import shutil
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from benchmark.cli import (
    _protocol_run_passed,
    main as bench_cli_main,
    parse_args_to_run_spec,
)
from benchmark.common.cluster import EngineInfo
from benchmark.common.config import (
    RunSpec,
    TrafficSpec,
    preset_run_spec,
    validate_run_spec,
)
from benchmark.common.harness import compile_go_engine
from benchmark.common.probe import _SamplePhaseObserver
from benchmark.common.protocol_suite import (
    audit_protocol_case_records,
    verify_disconnect_estimation,
    verify_mock_received_tools,
)
from benchmark.common.protocols import (
    StreamingPrefixTracker,
    build_protocol_request,
    compare_protocol_parity,
    direct_calibration_protocol,
    expected_log_surface,
    expected_mock_tool_summaries,
    format_go_bench_tag,
    measure_input_profile,
    serialize_protocol_body,
    summarize_context_overhead,
    validate_chat_json_response,
    validate_chat_sse_stream,
    validate_messages_json_response,
    validate_messages_sse_stream,
    validate_protocol_name,
    write_payload_template,
)
from benchmark.common.reconcile import UsageContract, estimate_cancelled_usage, reconcile_trial
from benchmark.common.report import (
    build_manifest,
    build_reproduce_command,
    build_streaming_trial_record,
    write_run_bundle,
)
from benchmark.compare import compare_runs
from serving.adapters.anthropic_translator import (
    OpenAIToAnthropicStreamTranslator,
    anthropic_request_to_openai,
    openai_response_to_anthropic,
)

if TYPE_CHECKING:
    from collections.abc import Iterator


def _translate_openai_sse_chunks_with_real_translator(
    oai_chunks: list[tuple[int, bytes]], *, model: str = "bench-chat"
) -> list[tuple[int, bytes]]:
    """Run raw OpenAI SSE chunks through the real gateway ``OpenAIToAnthropicStreamTranslator``."""
    translator = OpenAIToAnthropicStreamTranslator(model=model, input_tokens_estimate=999)
    out: list[tuple[int, bytes]] = []
    saw_done = False
    for ts_us, raw in oai_chunks:
        for line in raw.decode("utf-8").splitlines():
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                saw_done = True
                for frame in translator.finalize():
                    out.append((ts_us, frame))
                continue
            obj = json.loads(payload)
            for frame in translator.feed(obj):
                out.append((ts_us, frame))
    if not saw_done:
        for frame in translator.abort():
            out.append((oai_chunks[-1][0] if oai_chunks else 0, frame))
    return out


def _oai_sse(delta: dict[str, Any], *, finish_reason: str | None = None) -> bytes:
    obj = {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "bench-upstream",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    return f"data: {json.dumps(obj)}\n\n".encode()


def _oai_usage_sse(prompt: int, completion: int) -> bytes:
    obj = {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "bench-upstream",
        "choices": [],
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
        },
    }
    return f"data: {json.dumps(obj)}\n\n".encode()


# ---------------------------------------------------------------------------
# 1. Config, CLI, presets, and comparability
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_protocol_config_validation_and_responses_deferred(capsys: Any) -> None:
    """Chat and Messages validate cleanly; Responses is explicitly deferred."""
    assert validate_protocol_name("chat") == "chat"
    assert validate_protocol_name("messages") == "messages"
    assert direct_calibration_protocol("messages") == "chat"
    assert expected_log_surface("messages") == "anthropic_messages"
    assert expected_log_surface("chat") is None

    with pytest.raises(ValueError, match="deferred"):
        validate_protocol_name("responses")

    spec_msg, plan_only = parse_args_to_run_spec(
        [
            "--scenario",
            "streaming",
            "--protocol",
            "messages",
            "--input-profile",
            "zh_multi_turn_100k",
            "--concurrencies",
            "2",
            "--frames",
            "20",
            "--duration-sec",
            "4",
            "--plan-only",
        ]
    )
    assert plan_only is True
    assert spec_msg.traffic.protocol == "messages"
    assert spec_msg.traffic.input_profile == "zh_multi_turn_100k"
    validate_run_spec(spec_msg)
    repro = build_reproduce_command(spec_msg)
    assert "--protocol messages" in repro
    assert "--input-profile zh_multi_turn_100k" in repro

    # Deferred Responses fails preflight via CLI with exit code 2.
    rc = bench_cli_main(["--scenario", "streaming", "--protocol", "responses", "--plan-only"])
    assert rc == 2
    assert "deferred" in capsys.readouterr().err

    # Preset protocol-smoke emits valid dry-run plan.
    rc_smoke = bench_cli_main(["--suite", "protocol-smoke", "--plan-only"])
    assert rc_smoke == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["run_spec"]["traffic"]["protocol"] == "messages"
    assert plan["run_spec"]["traffic"]["input_profile"] == "short_en_1k"
    assert plan["protocol_checks"] is True


@pytest.mark.unit
def test_compare_rejects_mismatched_protocol_and_input_profile(tmp_path: Path) -> None:
    """``compare_runs`` refuses mixing protocols or input profiles unless explicitly allowed."""
    fake_engine = EngineInfo(
        mode="source",
        binary_path=Path("/tmp/fake/gateway_bench_engine"),
        binary_sha256="a" * 64,
        build_version="abc+111",
        built_source_sha256="b" * 64,
        built_git_commit="abc",
        current_source_sha256="b" * 64,
        current_git_commit="abc",
        source_matches=True,
        go_version="go1.25",
        goos="linux",
        goarch="amd64",
    )

    def _write_bundle(dst: Path, *, protocol: str, input_profile: str) -> None:
        spec = preset_run_spec("smoke", output_dir=dst)
        spec = RunSpec(
            experiment=spec.experiment,
            deployment=spec.deployment,
            traffic=TrafficSpec(
                concurrencies=spec.traffic.concurrencies,
                frames=20,
                ttft_ms=10.0,
                frame_interval_ms=20.0,
                protocol=protocol,
                input_profile=input_profile,  # type: ignore[arg-type]
            ),
            data=spec.data,
            routing=spec.routing,
            observability=spec.observability,
        )
        alloc = validate_run_spec(spec)
        mf = build_manifest(
            spec=spec,
            allocation=alloc,
            engine=fake_engine,
            database={"mode": "private-tmpfs", "durability": {}},
            calibration={"valid_run": True, "added_ttft_ms": {"count": 4, "p99": 1.0}},
            git_info={"commit": "abc", "dirty": False},
        )
        trial = build_streaming_trial_record(
            trial_id="c2-r1",
            repeat_index=1,
            load={
                "concurrency": 2,
                "valid_run": True,
                "invalid_reasons": [],
                "requests_started": 4,
                "streams_completed": 4,
                "window_requests_started": 4,
                "window_streams_completed": 4,
                "error_count": 0,
                "error_rate": 0.0,
                "window_error_count": 0,
                "window_error_rate": 0.0,
                "avg_active_streams": 2.0,
                "exact_avg_active_streams": 2.0,
                "active_stream_ns": 12_000_000_000,
                "measured_window_ns": 6_000_000_000,
                "measured_window_sec": 6.0,
                "duration_sec": 6.0,
                "window_frames": 600,
                "delivered_frames_per_sec": 100.0,
                "target_frames_per_sec": 100.0,
                "client_ttft_ms": {"count": 4, "p50": 11.0, "p95": 12.0, "p99": 12.0, "max": 12.0},
                "added_ttft_ms": {"count": 4, "p50": 1.0, "p95": 2.0, "p99": 2.0, "max": 2.0},
                "itl_ms": {"count": 100, "p50": 20.0, "p95": 21.0, "p99": 22.0, "max": 23.0},
                "integrity": {},
                "drain_timed_out": 0,
            },
            telemetry={
                "rusage": {"wall_sec": 6.0, "cpu_percent": 10.0},
                "event_loop_lag_ms": {"p99": 1.0},
                "log_queue": {"qsize": 0, "dropped_window": 0, "failed_window": 0},
            },
            rss={"avg_mb": 120.0, "peak_mb": 125.0, "steady_sample_count": 5},
            warmup_idle_rss_mb=100.0,
            worker_pid=101,
            check_mode="regression",
            configured_window_s=6.0,
            audit={"accounted": True, "issues": {}, "missing_evidence": []},
            request_probe="detail",
            queue_depth_samples=[0, 0, 0],
        )
        write_run_bundle(dst, mf, [trial])

    d_chat = tmp_path / "chat_1k"
    d_msg = tmp_path / "msg_1k"
    d_long = tmp_path / "chat_300k"
    _write_bundle(d_chat, protocol="chat", input_profile="short_en_1k")
    _write_bundle(d_msg, protocol="messages", input_profile="short_en_1k")
    _write_bundle(d_long, protocol="chat", input_profile="long_tools_300k")

    cmp_proto = compare_runs(d_chat, d_msg)
    assert cmp_proto["compatible"] is False
    assert any(m["field"] == "protocol" for m in cmp_proto["mismatches"])
    assert compare_runs(d_chat, d_msg, allow_diff={"git.commit", "protocol"})["compatible"] is True

    cmp_prof = compare_runs(d_chat, d_long)
    assert cmp_prof["compatible"] is False
    assert any(m["field"] == "input_profile" for m in cmp_prof["mismatches"])


# ---------------------------------------------------------------------------
# 2. Three minimum input profiles & size/token measurement
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_three_input_profiles_bytes_tokens_and_template_parity(tmp_path: Path) -> None:
    """1 KiB EN, 100 KiB ZH multi-turn, and 300 KiB long+tools carry identical content across protocols."""
    expected_ranges = {
        "short_en_1k": (900, 1400, 2, 0),
        "zh_multi_turn_100k": (98_000, 108_000, 18, 0),
        "long_tools_300k": (295_000, 320_000, 26, 12),
    }
    overhead_rows: list[dict[str, Any]] = []
    for prof, (lo_b, hi_b, exp_msgs, exp_tools) in expected_ranges.items():
        m_chat = measure_input_profile(prof, protocol="chat")
        m_msg = measure_input_profile(prof, protocol="messages")

        assert lo_b <= m_chat.content_utf8_bytes <= hi_b
        assert m_chat.content_utf8_bytes == m_msg.content_utf8_bytes
        assert m_chat.estimated_tokens == m_msg.estimated_tokens > 0
        assert m_chat.message_count == m_msg.message_count == exp_msgs
        assert m_chat.tool_count == m_msg.tool_count == exp_tools
        assert m_chat.serialized_request_bytes >= m_chat.content_utf8_bytes
        assert m_msg.serialized_request_bytes >= m_msg.content_utf8_bytes

        # Messages body translates cleanly via real anthropic_request_to_openai without error.
        msg_body, msg_hdrs, _ = build_protocol_request(
            protocol="messages", model="bench-chat", input_profile=prof, bench_id="t-0"
        )
        assert msg_hdrs["anthropic-version"] == "2023-06-01"
        oai_msgs, oai_params = anthropic_request_to_openai(msg_body)
        assert len(oai_msgs) == exp_msgs
        assert len(oai_params.get("tools") or []) == exp_tools

        # Template file carries __BENCH_TAG__ placeholder for Go engine.
        tmpl_path = tmp_path / f"{prof}.json"
        written = write_payload_template(
            tmpl_path,
            protocol="messages",
            model="bench-chat",
            input_profile=prof,
            stream=True,
            frames=4,
        )
        assert "__BENCH_TAG__" in tmpl_path.read_text(encoding="utf-8")
        assert written.tool_count == exp_tools
        overhead_rows.append(
            {**m_chat.to_dict(), "latency_ms": 10.0 if prof == "short_en_1k" else 35.0}
        )

    summary = summarize_context_overhead(overhead_rows)
    assert len(summary["profiles"]) == 3
    by_prof = {p["input_profile"]: p for p in summary["profiles"]}
    assert by_prof["long_tools_300k"]["vs_short_en_1k_delta_ms"] == 25.0


# ---------------------------------------------------------------------------
# 3. Positive parity & Section 9 counterexamples (with real gateway translator)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_cross_protocol_parity_and_role_exclusion_counterexample() -> None:
    """Role-only chunks & message_start MUST NOT count as first valid content; parity matches."""
    oai_chunks = [
        (1_000, _oai_sse({"role": "assistant", "content": ""})),
        (150_000, _oai_sse({"content": "[000000]"})),
        (170_000, _oai_sse({"content": "[000001]"})),
        (190_000, _oai_sse({"content": "[000002]"})),
        (200_000, _oai_sse({}, finish_reason="stop")),
        (205_000, _oai_usage_sse(16, 3)),
        (210_000, b"data: [DONE]\n\n"),
    ]
    ant_chunks = _translate_openai_sse_chunks_with_real_translator(oai_chunks)

    c_res = validate_chat_sse_stream(oai_chunks, expected_frames=3, expected_completion_tokens=3)
    m_res = validate_messages_sse_stream(ant_chunks, expected_frames=3, expected_output_tokens=3)

    assert c_res["ok"] is True
    assert m_res["ok"] is True
    # Counterexample: role chunk at 1ms / message_start at 1ms MUST NOT set first_valid_text_us!
    assert c_res["role_only_events"] == 1
    assert c_res["first_valid_text_us"] == 150_000
    assert m_res["first_valid_text_us"] == 150_000
    # Terminal message_delta usage (16) MUST override message_start seed (999)!
    assert m_res["start_input_tokens_seed"] == 999
    assert m_res["usage"]["input_tokens"] == 16
    assert m_res["usage"]["output_tokens"] == 3

    parity = compare_protocol_parity(
        chat_result=c_res,
        messages_result=m_res,
        chat_cost_micro_usd=19,
        messages_cost_micro_usd=19,
        messages_translation_verified=True,
    )
    assert parity["parity_pass"] is True
    assert (
        parity["wire_overhead"]["messages_sse_events"] > parity["wire_overhead"]["chat_sse_events"]
    )

    # Negative parity checks: cost mismatch and unverified translation MUST fail!
    bad_cost = compare_protocol_parity(
        chat_result=c_res,
        messages_result=m_res,
        chat_cost_micro_usd=19,
        messages_cost_micro_usd=20,
        messages_translation_verified=True,
    )
    assert bad_cost["parity_pass"] is False
    assert any("cost_parity_mismatch" in d for d in bad_cost["discrepancies"])

    bad_trans = compare_protocol_parity(
        chat_result=c_res,
        messages_result=m_res,
        chat_cost_micro_usd=19,
        messages_cost_micro_usd=19,
        messages_translation_verified=False,
    )
    assert bad_trans["parity_pass"] is False


@pytest.mark.unit
def test_counterexample_chunk_split_merge_and_trailing_fulltext_and_missing_stop() -> None:
    """Split/merged chunks keep exact logical frame count; missing stop & trailing fulltext fail."""
    # Split "[000" + "000]" and merged "[000001][000002]" -> exact 4 logical frames.
    split_oai = [
        (1_000, _oai_sse({"role": "assistant", "content": ""})),
        (10_000, _oai_sse({"content": "[000"})),
        (20_000, _oai_sse({"content": "000]"})),
        (30_000, _oai_sse({"content": "[000001][000002]"})),
        (40_000, _oai_sse({"content": "[000003]"})),
        (50_000, _oai_sse({}, finish_reason="stop")),
        (55_000, _oai_usage_sse(16, 4)),
        (60_000, b"data: [DONE]\n\n"),
    ]
    split_ant = _translate_openai_sse_chunks_with_real_translator(split_oai)
    c_sp = validate_chat_sse_stream(split_oai, expected_frames=4, expected_completion_tokens=4)
    m_sp = validate_messages_sse_stream(split_ant, expected_frames=4, expected_output_tokens=4)
    assert c_sp["ok"] is True and c_sp["logical_content_frames"] == 4
    assert m_sp["ok"] is True and m_sp["logical_content_frames"] == 4
    assert c_sp["first_valid_text_us"] == 20_000  # completed only on second half of [000000]
    assert m_sp["first_valid_text_us"] == 20_000

    # Counterexample: missing [DONE] (Chat) and missing message_stop (Messages)
    no_done_oai = split_oai[:-1]
    c_nodone = validate_chat_sse_stream(
        no_done_oai, expected_frames=4, expected_completion_tokens=4
    )
    assert c_nodone["ok"] is False and "missing_done_marker" in c_nodone["issues"]

    no_stop_ant = [c for c in split_ant if b'"message_stop"' not in c[1]]
    m_nostop = validate_messages_sse_stream(
        no_stop_ant, expected_frames=4, expected_output_tokens=4
    )
    assert m_nostop["ok"] is False and "missing_message_stop" in m_nostop["issues"]

    # Counterexample: end-of-stream duplicate full-text MUST NOT double-count or pass!
    dup_oai = [
        *split_oai[:-3],
        (45_000, _oai_sse({"content": "[000000][000001][000002][000003]"})),
        *split_oai[-3:],
    ]
    dup_ant = _translate_openai_sse_chunks_with_real_translator(dup_oai)
    c_dup = validate_chat_sse_stream(dup_oai, expected_frames=4, expected_completion_tokens=4)
    m_dup = validate_messages_sse_stream(dup_ant, expected_frames=4, expected_output_tokens=4)
    assert c_dup["ok"] is False and c_dup["out_of_order_frames"] > 0
    assert m_dup["ok"] is False and m_dup["out_of_order_frames"] > 0

    # Counterexample: trailing SSE event after [DONE] / message_stop MUST fail!
    trail_oai = [*split_oai, (65_000, _oai_sse({"content": "[000004]"}))]
    c_tr = validate_chat_sse_stream(trail_oai, expected_frames=4, expected_completion_tokens=4)
    assert c_tr["ok"] is False and c_tr["trailing_after_stop"] is True

    trail_ant = [*split_ant, (65_000, b'event: ping\ndata: {"type":"ping"}\n\n')]
    m_tr = validate_messages_sse_stream(trail_ant, expected_frames=4, expected_output_tokens=4)
    assert m_tr["ok"] is False and m_tr["trailing_after_stop"] is True


@pytest.mark.unit
def test_tool_call_fragmentation_truncated_counterexample_and_reasoning_blocks() -> None:
    """Fragmented tool calls separate tool TTFT from text TTFT; half-JSON fails; reasoning transitions cleanly."""
    # Complete fragmented tool call
    tool_oai = [
        (1_000, _oai_sse({"role": "assistant", "content": ""})),
        (
            25_000,
            _oai_sse(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_0",
                            "type": "function",
                            "function": {"name": "bench_lookup", "arguments": '{"path":'},
                        }
                    ]
                }
            ),
        ),
        (
            35_000,
            _oai_sse({"tool_calls": [{"index": 0, "function": {"arguments": '"/tmp/a.txt",'}}]}),
        ),
        (
            45_000,
            _oai_sse({"tool_calls": [{"index": 0, "function": {"arguments": '"lines":42}'}}]}),
        ),
        (50_000, _oai_sse({}, finish_reason="tool_calls")),
        (55_000, _oai_usage_sse(16, 3)),
        (60_000, b"data: [DONE]\n\n"),
    ]
    tool_ant = _translate_openai_sse_chunks_with_real_translator(tool_oai)
    c_tool = validate_chat_sse_stream(
        tool_oai,
        expected_frames=0,
        expected_completion_tokens=3,
        expected_finish_reason="tool_calls",
        expect_tool_calls=True,
        expected_tool_name="bench_lookup",
    )
    m_tool = validate_messages_sse_stream(
        tool_ant,
        expected_frames=0,
        expected_output_tokens=3,
        expected_stop_reason="tool_use",
        expect_tool_calls=True,
        expected_tool_name="bench_lookup",
    )
    assert c_tool["ok"] is True and c_tool["first_valid_text_us"] is None
    assert c_tool["first_tool_delta_us"] == 25_000
    assert c_tool["tool_calls"][0]["parsed_arguments"] == {"path": "/tmp/a.txt", "lines": 42}
    assert m_tool["ok"] is True and m_tool["first_valid_text_us"] is None
    assert m_tool["first_tool_delta_us"] == 25_000
    assert m_tool["tool_calls"][0]["parsed_arguments"] == {"path": "/tmp/a.txt", "lines": 42}

    # Counterexample: half-truncated tool JSON arguments MUST fail on both protocols!
    trunc_tool_oai = [
        tool_oai[0],
        tool_oai[1],
        (
            35_000,
            _oai_sse(
                {"tool_calls": [{"index": 0, "function": {"arguments": '"/tmp/a.txt","lines":'}}]}
            ),
        ),
        (40_000, _oai_sse({}, finish_reason="tool_calls")),
        (45_000, _oai_usage_sse(16, 2)),
        (50_000, b"data: [DONE]\n\n"),
    ]
    trunc_tool_ant = _translate_openai_sse_chunks_with_real_translator(trunc_tool_oai)
    c_tbad = validate_chat_sse_stream(
        trunc_tool_oai,
        expected_frames=0,
        expected_completion_tokens=2,
        expected_finish_reason="tool_calls",
        expect_tool_calls=True,
    )
    m_tbad = validate_messages_sse_stream(
        trunc_tool_ant,
        expected_frames=0,
        expected_output_tokens=2,
        expected_stop_reason="tool_use",
        expect_tool_calls=True,
    )
    assert c_tbad["ok"] is False and "incomplete_tool_arguments:index=0" in c_tbad["issues"]
    assert m_tbad["ok"] is False and "incomplete_tool_arguments:index=0" in m_tbad["issues"]

    # Reasoning / thinking frames transition cleanly into text block
    reas_oai = [
        (1_000, _oai_sse({"role": "assistant", "content": ""})),
        (20_000, _oai_sse({"reasoning_content": "[R000000]"})),
        (30_000, _oai_sse({"reasoning_content": "[R000001]"})),
        (50_000, _oai_sse({"content": "[000000]"})),
        (60_000, _oai_sse({"content": "[000001]"})),
        (70_000, _oai_sse({}, finish_reason="stop")),
        (75_000, _oai_usage_sse(16, 4)),
        (80_000, b"data: [DONE]\n\n"),
    ]
    reas_ant = _translate_openai_sse_chunks_with_real_translator(reas_oai)
    c_r = validate_chat_sse_stream(
        reas_oai, expected_frames=2, expected_completion_tokens=4, expected_reasoning_frames=2
    )
    m_r = validate_messages_sse_stream(
        reas_ant, expected_frames=2, expected_output_tokens=4, expected_reasoning_frames=2
    )
    assert (
        c_r["ok"] is True
        and c_r["first_reasoning_us"] == 20_000 < c_r["first_valid_text_us"] == 50_000
    )
    assert m_r["ok"] is True and m_r["block_order"] == ["thinking", "text"]
    assert m_r["first_reasoning_us"] == 20_000 < m_r["first_valid_text_us"] == 50_000


@pytest.mark.unit
def test_reconcile_verifies_messages_surface_and_catches_bypass() -> None:
    """``reconcile_trial`` enforces ``expected_surface`` so Messages cannot silently bypass translation."""
    contract = UsageContract.standard_synthetic(
        frames=4,
        price_per_million="1",
        protocol="messages",
        expected_surface="anthropic_messages",
    )
    owners = [("u0", 101, "p0")]
    reqs = [
        {
            "id": "m-1",
            "account": 0,
            "result": "ok",
            "status": 200,
            "finish_unix_us": 1000,
            "frames_seen": 4,
            "saw_done": True,
            "saw_usage": True,
            "usage_prompt": 16,
            "usage_completion": 4,
        }
    ]
    base_log = {
        "request_id": "srv-1",
        "user_id": "u0",
        "kid": "101",
        "col_key_id": 101,
        "project_id": "p0",
        "col_project_id": "p0",
        "client": "m-1",
        "surface": "anthropic_messages",
        "status_code": 200,
        "amount": 20,
        "prompt_tokens": 16,
        "completion_tokens": 4,
        "estimated": False,
        "has_content": False,
        "logged_day": "2026-12-27",
    }
    samples = {
        "detail_enabled": True,
        "charges": {
            "m-1": [
                {
                    "user_id": "u0",
                    "api_key_id": 101,
                    "project_id": "p0",
                    "day": "2026-12-27",
                    "amount": 20,
                    "request_id": "srv-1",
                }
            ]
        },
        "writes": {"srv-1": 1500},
        "request_id_map": {"m-1": ["srv-1"]},
    }
    upstream = [
        {
            "bench_id": "m-1",
            "endpoint_alias": "primary",
            "attempt_seq": 1,
            "status": 200,
            "outcome": "ok",
            "first_content_us": 500,
            "frames_sent": 4,
            "prompt_tokens": 16,
            "completion_tokens": 4,
            "usage_reported": True,
        }
    ]
    drain_state = {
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
        "mock_total_requests": 1,
        "mock_dropped_timings": 0,
        "mock_dropped_events": 0,
    }
    after = {
        ("user", "u0", "2026-12-27"): (1, 20),
        ("key", "101", "2026-12-27"): (1, 20),
        ("scope", "p0", "d:2026-12-27"): (1, 20),
        ("scope", "p0", "m:2026-12"): (1, 20),
    }
    ok_res = reconcile_trial(
        requests=reqs,
        logs=[base_log],
        samples=samples,
        owners=owners,
        before_counters={},
        after_counters=after,
        contract=contract,
        upstream=upstream,
        drain_state=drain_state,
    )
    assert ok_res["accounted"] is True

    # Counterexample: log row has surface=None (bypassed /v1/messages) -> MUST fail!
    bad_log = {**base_log, "surface": None}
    bad_res = reconcile_trial(
        requests=reqs,
        logs=[bad_log],
        samples=samples,
        owners=owners,
        before_counters={},
        after_counters=after,
        contract=contract,
        upstream=upstream,
        drain_state=drain_state,
    )
    assert bad_res["accounted"] is False
    assert bad_res["issues"].get("protocol_surface_mismatch") == 1


# ---------------------------------------------------------------------------
# 4. Loopback Go engine + real Anthropic translator proxy tests (no Docker)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def go_engine_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Compile benchmark/common/engine.go once for loopback protocol tests."""
    if shutil.which("go") is None:
        pytest.skip("go toolchain not available")
    return compile_go_engine(tmp_path_factory.mktemp("go_proto_bin"))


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
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length)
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
                    ct = up.headers.get("Content-Type", "application/json")
                    self.send_response(up.status)
                    self.send_header("Content-Type", ct)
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
                ant_resp = openai_response_to_anthropic(
                    oai_resp, model=body.get("model", "bench-chat")
                )
                out_bytes = json.dumps(ant_resp).encode("utf-8")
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
                        obj = json.loads(trimmed.decode("utf-8"))
                        for frame in translator.feed(obj):
                            self.wfile.write(frame)
                            self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _TranslatingHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    proxy_url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        yield mock_url, proxy_url
    finally:
        srv.shutdown()
        srv.server_close()
        proc.terminate()
        proc.wait(timeout=5)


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

        # 1. Go load --protocol messages with 100 KiB ZH payload template + slow-read-ms
        res_load = subprocess.run(
            [
                str(go_engine_binary),
                "load",
                "--url",
                proxy_url,
                "--mock-url",
                mock_url,
                "--model",
                "bench-chat",
                "--protocol",
                "messages",
                "--payload-template",
                str(tmpl),
                "--concurrency",
                "2",
                "--frames",
                "6",
                "--frame-interval-ms",
                "8",
                "--ramp-sec",
                "0.2",
                "--duration-sec",
                "1.5",
                "--slow-read-ms",
                "2",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        ld = json.loads(res_load.stdout)
        assert ld["valid_run"] is True
        assert ld["protocol"] == "messages"
        assert ld["streams_completed"] >= 2
        assert ld["error_count"] == 0
        assert ld["wire_sse_events"] > ld["window_frames"]
        assert ld["wire_bytes"] > 0
        assert ld["request_bytes_avg"] >= 95_000
        assert ld["request_bytes_max"] >= ld["request_bytes_avg"]
        assert ld["integrity"]["block_protocol_errors"] == 0
        assert ld["integrity"]["stop_reason_mismatch_streams"] == 0

        # Confirm Mock received translated /v1/chat/completions requests!
        with urllib.request.urlopen(f"{mock_url}/__mock__/events?after=0", timeout=5.0) as r:
            evs = json.loads(r.read().decode("utf-8"))["events"]
        assert len(evs) > 0
        assert all(ev["request_path"] == "/v1/chat/completions" for ev in evs)
        assert all(ev["request_bytes"] >= 95_000 for ev in evs)

        # 2. Direct guard: sending --protocol messages directly to OpenAI-only Mock gets 404!
        res_direct_msg = subprocess.run(
            [
                str(go_engine_binary),
                "load",
                "--url",
                mock_url,
                "--mock-url",
                mock_url,
                "--model",
                "bench-upstream",
                "--protocol",
                "messages",
                "--concurrency",
                "1",
                "--frames",
                "2",
                "--frame-interval-ms",
                "5",
                "--ramp-sec",
                "0",
                "--duration-sec",
                "0.5",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        ld_bad = json.loads(res_direct_msg.stdout)
        assert ld_bad["valid_run"] is False
        assert ld_bad["status_counts"].get("404", 0) >= 1

        # 3. Go requests --protocol messages (non-streaming JSON & short stream matching mock frames=4)
        for frames_val in (0, 4):
            res_req = subprocess.run(
                [
                    str(go_engine_binary),
                    "requests",
                    "--url",
                    proxy_url,
                    "--model",
                    "bench-chat",
                    "--protocol",
                    "messages",
                    "--prefix",
                    f"mreq{frames_val}",
                    "--rate",
                    "6",
                    "--seconds",
                    "1",
                    "--frames",
                    str(frames_val),
                    "--size",
                    "256",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            rows = json.loads(res_req.stdout)
            assert len(rows) == 6
            assert all(r["Result"] == "ok" and r["Status"] == 200 for r in rows)
            assert all(
                r["UsagePrompt"] == 16 and r["UsageCompletion"] == max(1, frames_val) for r in rows
            )
            assert all(r["RequestBytes"] > 0 and r["WireBytes"] > 0 for r in rows)
            if frames_val > 0:
                assert all(r["WireSSEEvents"] > 0 for r in rows)

        # 4. Go mixed --protocol messages (long streams + short JSON simultaneously)
        res_mix = subprocess.run(
            [
                str(go_engine_binary),
                "mixed",
                "--url",
                proxy_url,
                "--mock-url",
                mock_url,
                "--model",
                "bench-chat",
                "--protocol",
                "messages",
                "--prefix",
                "mmix",
                "--ramp-sec",
                "0.2",
                "--duration-sec",
                "1.2",
                "--long-concurrency",
                "2",
                "--long-frames",
                "6",
                "--long-ttft-ms",
                "20",
                "--long-frame-interval-ms",
                "10",
                "--short-rate",
                "5",
                "--short-frames",
                "0",
                "--short-ttft-ms",
                "5",
                "--short-prompt-bytes",
                "256",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        mx = json.loads(res_mix.stdout)
        assert mx["valid_run"] is True, mx["invalid_reasons"]
        assert mx["long"]["streams_completed"] >= 2
        assert mx["long"]["request_bytes_avg"] > 0
        assert mx["long"]["wire_sse_events"] > 0
        assert mx["short"]["ok"] == 6 or mx["short"]["ok"] == mx["short"]["scheduled"]
        assert mx["short"]["request_bytes_avg"] > 0
        assert mx["short"]["wire_bytes"] > 0
        assert mx["response_plan_audit"]["plan_mismatches"] == 0

        # 5. Go disconnect check --protocol messages WITH short_en_1k payload template
        # actually sends >= 1 KiB payload (not 12-byte "cancel check"), releases upstream, and re-acquires
        disc_tmpl = tmp_path / "disc_1k_messages.json"
        write_payload_template(
            disc_tmpl,
            protocol="messages",
            model="bench-chat",
            input_profile="short_en_1k",
            stream=True,
            frames=40,
        )
        res_disc = subprocess.run(
            [
                str(go_engine_binary),
                "load",
                "--url",
                proxy_url,
                "--mock-url",
                mock_url,
                "--model",
                "bench-chat",
                "--protocol",
                "messages",
                "--payload-template",
                str(disc_tmpl),
                "--frames",
                "40",
                "--frame-interval-ms",
                "20",
                "--disconnect-count",
                "3",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        disc = json.loads(res_disc.stdout)
        assert disc["protocol"] == "messages"
        assert disc["upstream_released"] is True
        assert disc["reacquire_all_ok"] is True
        assert disc["request_bytes_avg"] >= 1000
        assert disc["request_bytes_max"] >= 1000
        with urllib.request.urlopen(f"{mock_url}/__mock__/events?after=0", timeout=5.0) as r:
            disc_evs = [
                ev
                for ev in json.loads(r.read().decode("utf-8"))["events"]
                if str(ev.get("bench_id", "")).startswith("disc-")
            ]
        assert len(disc_evs) >= 3
        assert all(int(ev.get("request_bytes") or 0) >= 900 for ev in disc_evs)


@pytest.mark.unit
def test_go_mock_protocol_modes_and_fault_tags_loopback(
    go_engine_binary: Path, tmp_path: Path
) -> None:
    """Loopback Go Mock produces accurate tool-call, truncated-tool, reasoning, split, and fault streams."""
    with _running_mock_and_messages_proxy(
        go_engine_binary, tmp_path, ttft_ms=5.0, interval_ms=5.0, frames=4
    ) as (
        mock_url,
        proxy_url,
    ):

        def _post_stream(
            url: str, body: dict[str, Any], headers: dict[str, str]
        ) -> list[tuple[int, bytes]]:
            req = urllib.request.Request(
                url,
                data=json.dumps(body).encode("utf-8"),
                method="POST",
                headers=headers,
            )
            t0 = time.perf_counter_ns()
            chunks: list[tuple[int, bytes]] = []
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                for line in resp:
                    ts = (time.perf_counter_ns() - t0) // 1000
                    chunks.append((ts, line))
            return chunks

        # Tool-call complete & truncated through Messages translator proxy
        b_ok, h_ok, _ = build_protocol_request(
            protocol="messages",
            model="bench-chat",
            bench_id="loop-tool-ok",
            stream=True,
            frames=3,
            include_tools=True,
            extra_tags=("[mode:tool_call]",),
        )
        v_ok = validate_messages_sse_stream(
            _post_stream(f"{proxy_url}/v1/messages", b_ok, h_ok),
            expected_frames=0,
            expected_output_tokens=3,
            expected_stop_reason="tool_use",
            expect_tool_calls=True,
            expected_tool_count=1,
            expected_tool_name="bench_lookup",
        )
        assert v_ok["ok"] is True
        assert len(v_ok["tool_calls"]) == 1
        assert bool(v_ok["tool_calls"][0]["id"])
        assert v_ok["tool_calls"][0]["parsed_arguments"] == {"path": "/tmp/bench.txt", "lines": 42}
        with urllib.request.urlopen(f"{mock_url}/__mock__/events?after=0", timeout=5.0) as r_ev:
            tool_evs = {
                ev["bench_id"]: ev for ev in json.loads(r_ev.read().decode("utf-8"))["events"]
            }
        assert tool_evs["loop-tool-ok"]["tools_count"] == 1

        b_bad, h_bad, _ = build_protocol_request(
            protocol="messages",
            model="bench-chat",
            bench_id="loop-tool-bad",
            stream=True,
            frames=2,
            include_tools=True,
            extra_tags=("[mode:tool_call_truncated]",),
        )
        v_bad = validate_messages_sse_stream(
            _post_stream(f"{proxy_url}/v1/messages", b_bad, h_bad),
            expected_frames=0,
            expected_output_tokens=2,
            expected_stop_reason="tool_use",
            expect_tool_calls=True,
        )
        assert v_bad["ok"] is False and "incomplete_tool_arguments:index=0" in v_bad["issues"]

        # Reasoning + split frames + role_delay on real Go Mock -> Messages proxy
        b_r, h_r, _ = build_protocol_request(
            protocol="messages",
            model="bench-chat",
            bench_id="loop-reas",
            stream=True,
            frames=4,
            extra_tags=("[mode:reasoning][reasoning_frames:2][split_frames:1]",),
        )
        v_r = validate_messages_sse_stream(
            _post_stream(f"{proxy_url}/v1/messages", b_r, h_r),
            expected_frames=4,
            expected_output_tokens=6,
            expected_reasoning_frames=2,
        )
        assert v_r["ok"] is True and v_r["block_order"] == ["thinking", "text"]

        # Faults: truncate_after, omit_done, trailing_fulltext, trailing_after_done on Chat Mock
        for fault_tag, expect_issue in (
            ("[fault:truncate_after:2]", "missing_done_marker"),
            ("[fault:omit_done]", "missing_done_marker"),
            ("[fault:trailing_fulltext]", "out_of_order_frames"),
            ("[fault:trailing_after_done]", "trailing_data_after_done"),
        ):
            bf, hf, _ = build_protocol_request(
                protocol="chat",
                model="bench-upstream",
                bench_id=f"loop-f-{expect_issue[:8]}",
                stream=True,
                frames=4,
                extra_tags=(fault_tag,),
            )
            vf = validate_chat_sse_stream(
                _post_stream(f"{mock_url}/v1/chat/completions", bf, hf),
                expected_frames=4,
                expected_completion_tokens=4,
            )
            assert vf["ok"] is False
            assert any(expect_issue in iss for iss in vf["issues"]), vf["issues"]

        # Non-streaming JSON parity (Chat vs Messages)
        bc_j, hc_j, _ = build_protocol_request(
            protocol="chat", model="bench-chat", bench_id="loop-json-c", stream=False, frames=0
        )
        bm_j, hm_j, _ = build_protocol_request(
            protocol="messages", model="bench-chat", bench_id="loop-json-m", stream=False, frames=0
        )
        with urllib.request.urlopen(
            urllib.request.Request(
                f"{proxy_url}/v1/chat/completions", data=json.dumps(bc_j).encode(), headers=hc_j
            ),
            timeout=10.0,
        ) as rc:
            vc = validate_chat_json_response(json.loads(rc.read().decode()))
        with urllib.request.urlopen(
            urllib.request.Request(
                f"{proxy_url}/v1/messages", data=json.dumps(bm_j).encode(), headers=hm_j
            ),
            timeout=10.0,
        ) as rm:
            vm = validate_messages_json_response(json.loads(rm.read().decode()))
        assert compare_protocol_parity(chat_result=vc, messages_result=vm)["parity_pass"] is True


# ---------------------------------------------------------------------------
# 5. Round-1 review regression tests (ID separation, Go/Py stop & order, audit,
#    UTF-8 bytes, legacy throughput --report-dir, cancel estimation, CLI gating)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_reconcile_messages_amsg_id_separation_and_negative_attribution() -> None:
    """Messages amsg_* != bench_id reconciles strictly while rejecting wrong links & Chat mismatches."""
    owners = [("u0", 101, "p0")]
    msg_contract = UsageContract.standard_synthetic(
        frames=4,
        protocol="messages",
        input_profile="short_en_1k",
        expected_surface="anthropic_messages",
    )
    drain_ok = {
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
        "mock_total_requests": 1,
        "mock_dropped_timings": 0,
        "mock_dropped_events": 0,
    }
    reqs = [
        {
            "id": "bench-msg-1",
            "account": 0,
            "result": "ok",
            "status": 200,
            "finish_unix_us": 1000,
            "frames_seen": 4,
            "saw_done": True,
            "saw_usage": True,
            "usage_prompt": 16,
            "usage_completion": 4,
        }
    ]
    log_row = {
        "request_id": "amsg_deadbeef",
        "user_id": "u0",
        "kid": "101",
        "col_key_id": 101,
        "project_id": "p0",
        "col_project_id": "p0",
        "client": "bench-msg-1",
        "surface": "anthropic_messages",
        "status_code": 200,
        "amount": 20,
        "prompt_tokens": 16,
        "completion_tokens": 4,
        "estimated": False,
        "has_content": False,
        "logged_day": "2026-12-27",
    }
    good_samples = {
        "detail_enabled": True,
        "charges": {
            "bench-msg-1": [
                {
                    "user_id": "u0",
                    "api_key_id": 101,
                    "project_id": "p0",
                    "day": "2026-12-27",
                    "amount": 20,
                    "request_id": "bench-msg-1",
                    "transport_request_id": "bench-msg-1",
                    "client_request_id": "bench-msg-1",
                    "log_request_id": "amsg_deadbeef",
                }
            ]
        },
        "writes": {"amsg_deadbeef": 1500},
        "request_id_map": {"bench-msg-1": ["amsg_deadbeef"]},
    }
    upstream = [
        {
            "bench_id": "bench-msg-1",
            "endpoint_alias": "primary",
            "attempt_seq": 1,
            "status": 200,
            "outcome": "ok",
            "first_content_us": 500,
            "frames_sent": 4,
            "prompt_tokens": 16,
            "completion_tokens": 4,
            "usage_reported": True,
        }
    ]
    after = {
        ("user", "u0", "2026-12-27"): (1, 20),
        ("key", "101", "2026-12-27"): (1, 20),
        ("scope", "p0", "d:2026-12-27"): (1, 20),
        ("scope", "p0", "m:2026-12"): (1, 20),
    }

    # Positive: Messages amsg_* != bench_id with matched transport + log_request_id -> PASS
    ok = reconcile_trial(
        requests=reqs,
        logs=[log_row],
        samples=good_samples,
        owners=owners,
        before_counters={},
        after_counters=after,
        contract=msg_contract,
        upstream=upstream,
        drain_state=drain_ok,
    )
    assert ok["accounted"] is True, ok

    # Negative 1: Messages charge linked to wrong amsg_* log_request_id -> FAIL
    bad_log_link = {
        **good_samples,
        "charges": {
            "bench-msg-1": [
                {**good_samples["charges"]["bench-msg-1"][0], "log_request_id": "amsg_wrong"}
            ]
        },
    }
    res_bad_link = reconcile_trial(
        requests=reqs,
        logs=[log_row],
        samples=bad_log_link,
        owners=owners,
        before_counters={},
        after_counters=after,
        contract=msg_contract,
        upstream=upstream,
        drain_state=drain_ok,
    )
    assert res_bad_link["accounted"] is False
    assert res_bad_link["issues"].get("request_id_mismatch") == 1

    # Negative 2: Messages charge missing log_request_id -> FAIL
    bad_no_link = {
        **good_samples,
        "charges": {
            "bench-msg-1": [{**good_samples["charges"]["bench-msg-1"][0], "log_request_id": None}]
        },
    }
    res_no_link = reconcile_trial(
        requests=reqs,
        logs=[log_row],
        samples=bad_no_link,
        owners=owners,
        before_counters={},
        after_counters=after,
        contract=msg_contract,
        upstream=upstream,
        drain_state=drain_ok,
    )
    assert res_no_link["accounted"] is False
    assert res_no_link["issues"].get("request_id_mismatch") == 1

    # Negative 3: Messages charge with wrong transport_request_id -> FAIL
    bad_trans = {
        **good_samples,
        "charges": {
            "bench-msg-1": [
                {
                    **good_samples["charges"]["bench-msg-1"][0],
                    "transport_request_id": "bench-other-99",
                }
            ]
        },
    }
    res_bad_trans = reconcile_trial(
        requests=reqs,
        logs=[log_row],
        samples=bad_trans,
        owners=owners,
        before_counters={},
        after_counters=after,
        contract=msg_contract,
        upstream=upstream,
        drain_state=drain_ok,
    )
    assert res_bad_trans["accounted"] is False
    assert res_bad_trans["issues"].get("request_id_mismatch") == 1

    # Negative 4: Chat surface still requires charge.request_id == mapped server req_* ID!
    chat_contract = UsageContract.standard_synthetic(
        frames=4, protocol="chat", expected_surface=None
    )
    chat_log = {**log_row, "request_id": "req_1111", "surface": None}
    chat_samples = {
        "detail_enabled": True,
        "charges": {
            "bench-msg-1": [
                {
                    "user_id": "u0",
                    "api_key_id": 101,
                    "project_id": "p0",
                    "day": "2026-12-27",
                    "amount": 20,
                    "request_id": "bench-msg-1",
                    "transport_request_id": "bench-msg-1",
                    "client_request_id": "bench-msg-1",
                    "log_request_id": "req_1111",
                }
            ]
        },
        "writes": {"req_1111": 1500},
        "request_id_map": {"bench-msg-1": ["req_1111"]},
    }
    res_chat_bad = reconcile_trial(
        requests=reqs,
        logs=[chat_log],
        samples=chat_samples,
        owners=owners,
        before_counters={},
        after_counters=after,
        contract=chat_contract,
        upstream=upstream,
        drain_state=drain_ok,
    )
    assert res_chat_bad["accounted"] is False
    assert res_chat_bad["issues"].get("request_id_mismatch") == 1


@pytest.mark.unit
def test_estimate_cancelled_usage_matches_gateway_messages_and_profiles(tmp_path: Path) -> None:
    """Disconnect usage estimation matches real Go template-replaced payloads across all runners."""
    from serving.servers.routers.anthropic_messages import _estimate_request_input_tokens
    from serving.utils.tokens import estimate_text_tokens

    # 1. Build REAL __BENCH_TAG__ template files via write_payload_template and perform Go's
    # literal bytes.Replace for streaming, throughput, mixed-long, and mixed-short!
    for label, contract, bench_id, padding_style, plan, ttft_ms in (
        (
            "streaming",
            UsageContract.standard_synthetic(
                frames=40,
                frame_interval_ms=20.0,
                padding_style="streaming",
                protocol="messages",
                input_profile="short_en_1k",
                expected_surface="anthropic_messages",
            ),
            "disc-1k-stream",
            "streaming",
            None,
            None,
        ),
        (
            "throughput",
            UsageContract.standard_synthetic(
                frames=4,
                frame_interval_ms=0.0,
                padding_style="throughput",
                protocol="messages",
                input_profile="short_en_1k",
                expected_surface="anthropic_messages",
            ),
            "tp-1k-0",
            "throughput",
            None,
            None,
        ),
        (
            "mixed_long",
            UsageContract.standard_synthetic(
                frames=40,
                frame_interval_ms=25.0,
                padding_style="streaming",
                protocol="messages",
                input_profile="short_en_1k",
                expected_surface="anthropic_messages",
                response_plan="long",
                ttft_ms=200.0,
            ),
            "mx-L-w0-s1",
            "streaming",
            "long",
            200.0,
        ),
        (
            "mixed_short",
            UsageContract.standard_synthetic(
                frames=0,
                frame_interval_ms=0.0,
                padding_style="throughput",
                protocol="messages",
                input_profile="short_en_1k",
                expected_surface="anthropic_messages",
                response_plan="short",
                ttft_ms=10.0,
            ),
            "mx-S-0-1",
            "throughput",
            "short",
            10.0,
        ),
    ):
        tmpl_path = tmp_path / f"tmpl_{label}.json"
        write_payload_template(
            tmpl_path,
            protocol="messages",
            model="bench-chat",
            input_profile="short_en_1k",
            stream=contract.frames > 0,
            frames=contract.frames,
        )
        go_tag = format_go_bench_tag(
            bench_id=bench_id,
            padding_style=padding_style,
            frames=contract.frames,
            interval_ms=contract.frame_interval_ms,
            plan=plan,
            ttft_ms=ttft_ms,
        )
        raw_tmpl = tmpl_path.read_bytes()
        go_sent_bytes = raw_tmpl.replace(b"__BENCH_TAG__", go_tag.encode("utf-8"), 1)
        go_sent_body = json.loads(go_sent_bytes.decode("utf-8"))

        # Prove Go template replacement is strictly longer than direct build_protocol_request padding
        direct_body, _, _ = build_protocol_request(
            protocol="messages",
            model="bench-chat",
            input_profile="short_en_1k",
            bench_id=bench_id,
            stream=contract.frames > 0,
            frames=contract.frames,
            interval_ms=contract.frame_interval_ms,
            plan=plan,
            ttft_ms=ttft_ms,
        )
        assert len(go_sent_bytes) > len(serialize_protocol_body(direct_body)), label

        gw_prompt = _estimate_request_input_tokens(go_sent_body)
        est_p, est_c = estimate_cancelled_usage(bench_id, contract, 24 if contract.frames else 0)
        assert est_p == gw_prompt, label
        if contract.frames:
            assert est_c == estimate_text_tokens("[000000][000001][000002]"), label

    # 2. long_tools_300k on Messages: includes system + multi-turn + 12 tools (far above 1 KiB)
    c_300k = UsageContract.standard_synthetic(
        frames=40,
        frame_interval_ms=20.0,
        padding_style="streaming",
        protocol="messages",
        input_profile="long_tools_300k",
        expected_surface="anthropic_messages",
    )
    est_p_300k, est_c_300k = estimate_cancelled_usage("disc-300k", c_300k, 16)
    assert est_p_300k > 30_000
    assert est_c_300k == estimate_text_tokens("[000000][000001]")

    # 3. Full reconcile_trial on mid-stream cancelled Messages short_en_1k request (amsg_* != bench_id)
    c_1k = UsageContract.standard_synthetic(
        frames=40,
        frame_interval_ms=20.0,
        padding_style="streaming",
        protocol="messages",
        input_profile="short_en_1k",
        expected_surface="anthropic_messages",
    )
    est_p_1k, est_c_1k = estimate_cancelled_usage("disc-1k", c_1k, 24)
    owners = [("u0", 101, "p0")]
    amt = est_p_1k + est_c_1k
    disc_res = reconcile_trial(
        requests=[
            {
                "id": "disc-1k",
                "account": 0,
                "result": "read",
                "status": 200,
                "finish_unix_us": 2000,
                "frames_seen": 3,
                "saw_done": False,
                "saw_usage": False,
            }
        ],
        logs=[
            {
                "request_id": "amsg_cancel_1",
                "user_id": "u0",
                "kid": "101",
                "col_key_id": 101,
                "project_id": "p0",
                "col_project_id": "p0",
                "client": "disc-1k",
                "surface": "anthropic_messages",
                "status_code": 499,
                "amount": amt,
                "prompt_tokens": est_p_1k,
                "completion_tokens": est_c_1k,
                "estimated": True,
                "has_content": False,
                "logged_day": "2026-12-27",
            }
        ],
        samples={
            "detail_enabled": True,
            "charges": {
                "disc-1k": [
                    {
                        "user_id": "u0",
                        "api_key_id": 101,
                        "project_id": "p0",
                        "day": "2026-12-27",
                        "amount": amt,
                        "request_id": "disc-1k",
                        "transport_request_id": "disc-1k",
                        "client_request_id": "disc-1k",
                        "log_request_id": "amsg_cancel_1",
                    }
                ]
            },
            "writes": {"amsg_cancel_1": 2100},
            "request_id_map": {"disc-1k": ["amsg_cancel_1"]},
            "cancelled": {
                "disc-1k": {"status": 499, "chars": 24, "estimated": True, "usage": True}
            },
        },
        owners=owners,
        before_counters={},
        after_counters={
            ("user", "u0", "2026-12-27"): (1, amt),
            ("key", "101", "2026-12-27"): (1, amt),
            ("scope", "p0", "d:2026-12-27"): (1, amt),
            ("scope", "p0", "m:2026-12"): (1, amt),
        },
        contract=c_1k,
        upstream=[
            {
                "bench_id": "disc-1k",
                "endpoint_alias": "primary",
                "attempt_seq": 1,
                "status": 200,
                "outcome": "cancelled",
                "first_content_us": 200,
                "frames_sent": 3,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "usage_reported": False,
            }
        ],
        drain_state={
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
            "mock_total_requests": 1,
            "mock_dropped_timings": 0,
            "mock_dropped_events": 0,
        },
    )
    assert disc_res["accounted"] is True, disc_res


@pytest.mark.unit
def test_audit_protocol_case_records_positive_and_negative_counterexamples() -> None:
    """protocol_suite per-request audit rejects duplicates, 56+0 skew, missing charges & 499 gaps."""
    owners = [("u0", 101, "p0"), ("u1", 102, "p1")]
    expected = [
        {
            "bench_id": "c-1",
            "account_idx": 0,
            "protocol": "chat",
            "status_code": 200,
            "expected_prompt_tokens": 16,
            "expected_completion_tokens": 12,
            "expected_amount": 28,
        },
        {
            "bench_id": "m-2",
            "account_idx": 1,
            "protocol": "messages",
            "status_code": 200,
            "expected_prompt_tokens": 16,
            "expected_completion_tokens": 12,
            "expected_amount": 28,
        },
    ]
    logs = [
        {
            "request_id": "req_1",
            "user_id": "u0",
            "col_key_id": 101,
            "kid": "101",
            "col_project_id": "p0",
            "project_id": "p0",
            "surface": None,
            "client": "c-1",
            "status_code": 200,
            "amount": 28,
            "prompt_tokens": 16,
            "completion_tokens": 12,
            "has_content": False,
        },
        {
            "request_id": "amsg_2",
            "user_id": "u1",
            "col_key_id": 102,
            "kid": "102",
            "col_project_id": "p1",
            "project_id": "p1",
            "surface": "anthropic_messages",
            "client": "m-2",
            "status_code": 200,
            "amount": 28,
            "prompt_tokens": 16,
            "completion_tokens": 12,
            "has_content": False,
        },
    ]
    probe = {
        "unattributed_charges": 0,
        "writes": {"req_1": 100, "amsg_2": 200},
        "request_id_map": {"c-1": ["req_1"], "m-2": ["amsg_2"]},
        "charges": {
            "c-1": [
                {
                    "user_id": "u0",
                    "api_key_id": 101,
                    "project_id": "p0",
                    "day": "2026-12-27",
                    "amount": 28,
                    "request_id": "req_1",
                    "transport_request_id": "req_1",
                    "client_request_id": "c-1",
                    "log_request_id": "req_1",
                }
            ],
            "m-2": [
                {
                    "user_id": "u1",
                    "api_key_id": 102,
                    "project_id": "p1",
                    "day": "2026-12-27",
                    "amount": 28,
                    "request_id": "m-2",
                    "transport_request_id": "m-2",
                    "client_request_id": "m-2",
                    "log_request_id": "amsg_2",
                }
            ],
        },
    }
    good_after = {
        ("user", "u0", "2026-12-27"): (1, 28),
        ("key", "101", "2026-12-27"): (1, 28),
        ("scope", "p0", "d:2026-12-27"): (1, 28),
        ("scope", "p0", "m:2026-12"): (1, 28),
        ("user", "u1", "2026-12-27"): (1, 28),
        ("key", "102", "2026-12-27"): (1, 28),
        ("scope", "p1", "d:2026-12-27"): (1, 28),
        ("scope", "p1", "m:2026-12"): (1, 28),
    }

    ok = audit_protocol_case_records(
        expected_requests=expected,
        log_rows=logs,
        probe_samples=probe,
        owners=owners,
        counters_before={},
        counters_after=good_after,
        store_full_content=False,
    )
    assert ok["accounted"] is True, ok

    # Negative 1: duplicate log row for c-1 (previously masked by dict collapse) -> FAIL
    dup = audit_protocol_case_records(
        expected_requests=expected,
        log_rows=[*logs, logs[0]],
        probe_samples=probe,
        owners=owners,
        counters_before={},
        counters_after=good_after,
        store_full_content=False,
    )
    assert dup["accounted"] is False
    assert dup["issues"].get("duplicate_log") == 1

    # Negative 2: skewed 56 + 0 instead of 28 + 28 across u0 & u1 -> FAIL
    skewed_after = {
        **good_after,
        ("user", "u0", "2026-12-27"): (2, 56),
        ("user", "u1", "2026-12-27"): (0, 0),
    }
    skew = audit_protocol_case_records(
        expected_requests=expected,
        log_rows=logs,
        probe_samples=probe,
        owners=owners,
        counters_before={},
        counters_after=skewed_after,
        store_full_content=False,
    )
    assert skew["accounted"] is False
    assert skew["issues"].get("user_counter_mismatch") == 2

    # Negative 3: missing ledger charge (logged in api_logs, never charged) -> FAIL
    no_charge_probe = {**probe, "charges": {"c-1": probe["charges"]["c-1"]}}
    no_ch = audit_protocol_case_records(
        expected_requests=expected,
        log_rows=logs,
        probe_samples=no_charge_probe,
        owners=owners,
        counters_before={},
        counters_after=good_after,
        store_full_content=False,
    )
    assert no_ch["accounted"] is False
    assert no_ch["issues"].get("missing_charge") == 1


@pytest.mark.unit
def test_protocol_smoke_cli_exit_gating_reproduce_cmd_and_utf8_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """protocol-smoke CLI fails on accounted=False/delivery=False/abort_reason; UTF-8 bytes exact."""
    # 1. Preset uses stable 100-frame/20ms cycle without relaxing 95% threshold
    ps = preset_run_spec("protocol-smoke")
    assert ps.traffic.frames == 100
    assert ps.traffic.ttft_ms == 10.0
    assert ps.traffic.frame_interval_ms == 20.0
    assert ps.experiment.duration_sec == 6.0

    # 2. Exact compact UTF-8 wire bytes for zh_multi_turn_100k (no ASCII escaping bloat)
    zh_body, _, zh_meta = build_protocol_request(
        protocol="messages",
        model="bench-chat",
        input_profile="zh_multi_turn_100k",
        bench_id="utf8-check",
        stream=True,
        frames=4,
    )
    compact_wire = serialize_protocol_body(zh_body)
    ascii_escaped_wire = json.dumps(zh_body).encode("utf-8")
    assert len(compact_wire) == zh_meta.serialized_request_bytes
    assert len(ascii_escaped_wire) > len(compact_wire) * 1.5

    # 3. Reproduce command preserves --compare-full-content and explicit --input-profile custom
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
    assert "--input-profile custom" in repro
    assert "--compare-full-content" in repro

    # 4. _protocol_run_passed & CLI exit code gating (target_pass=None allowed, accounted=False fails!)
    base_manifest = {"runtime": {}}
    good_proto = {"all_passed": True, "cases": {}}
    assert (
        _protocol_run_passed(
            base_manifest,
            {"valid": True, "delivery_pass": True, "accounted": True, "target_pass": None},
            good_proto,
        )
        is True
    )
    assert (
        _protocol_run_passed(
            base_manifest,
            {"valid": True, "delivery_pass": True, "accounted": False, "target_pass": None},
            good_proto,
        )
        is False
    )
    assert (
        _protocol_run_passed(
            base_manifest,
            {"valid": True, "delivery_pass": False, "accounted": True, "target_pass": None},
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

    # End-to-end CLI test: protocol_checks passes, main trial accounted=False -> rc == 1
    out_fail = tmp_path / "cli-proto-fail"

    def _fake_run_from_spec_fail(spec: RunSpec, alloc: Any) -> None:
        assert spec.observability.output_dir is not None
        spec.observability.output_dir.mkdir(parents=True, exist_ok=True)
        m = build_manifest(
            spec=spec,
            allocation=alloc,
            engine=EngineInfo(
                mode="source",
                binary_path=Path("/tmp/e"),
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
            ),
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
            audit={"accounted": False, "issues": {"request_id_mismatch": 4}},
            request_probe="detail",
        )
        write_run_bundle(spec.observability.output_dir, m, [t], allow_existing=True)

    monkeypatch.setattr("benchmark.streaming.run.run_from_spec", _fake_run_from_spec_fail)
    monkeypatch.setattr(
        "benchmark.common.protocol_suite.run_protocol_suite",
        lambda **kwargs: {"all_passed": True, "cases": {}},
    )
    rc_fail = bench_cli_main(["--suite", "protocol-smoke", "--output", str(out_fail)])
    assert rc_fail == 1


@pytest.mark.unit
def test_legacy_throughput_main_with_report_dir_no_nameerror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Legacy benchmark.throughput.run.main --report-dir works without NameError."""
    import sys

    from benchmark.throughput import run as tp_run

    out_dir = tmp_path / "legacy-tp-out"
    rep_dir = tmp_path / "legacy-tp-rep"
    block_stat = tmp_path / "stat"
    block_stat.write_text("0 0 0 0 0 0 0 0 0 0 0\n", encoding="utf-8")

    async def _fake_run(args: Any, tmp_dir: Path) -> None:
        args._engine_info = EngineInfo(
            mode="source",
            binary_path=tmp_dir / "engine",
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
        args._direct_report = None
        args._run_meta = {
            "runtime": {"event_loop_class": "uvloop"},
            "database_info": {"mode": "private-tmpfs", "private_container": True},
            "run_reports": [],
        }

    monkeypatch.setattr(tp_run, "run", _fake_run)
    # Isolate from host cpuset / SMT sibling topology (e.g. Linux EPYC 0-1 sibling pairs)
    # while keeping real legacy --cpus argument parsing and validate_run_spec execution.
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
            str(out_dir),
            "--report-dir",
            str(rep_dir),
        ],
    )
    tp_run.main()
    assert (rep_dir / "manifest.json").is_file()
    assert (rep_dir / "trial.json").is_file()


@pytest.mark.unit
def test_python_validators_reject_misordered_message_delta_and_never_double_count_fulltext() -> (
    None
):
    """Messages rejects message_delta before content_block_start; trailing fulltext never inflates frames."""
    # Messages with message_delta BEFORE content_block_start -> MUST fail!
    misordered = [
        (
            100,
            b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":16}}}\n\n',
        ),
        (
            200,
            b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":1}}\n\n',
        ),
        (
            300,
            b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n',
        ),
        (
            400,
            b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"[000000]"}}\n\n',
        ),
        (500, b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'),
        (600, b'event: message_stop\ndata: {"type":"message_stop"}\n\n'),
    ]
    res_mis = validate_messages_sse_stream(misordered, expected_frames=1, expected_output_tokens=1)
    assert res_mis["ok"] is False
    assert "event_after_message_delta:content_block_start" in res_mis["issues"]

    # Trailing duplicate full-text must NOT double-count logical_content_frames!
    dup_chat = [
        (100, b'data: {"choices":[{"delta":{"content":"[000000][000001]"}}]}\n\n'),
        (200, b'data: {"choices":[{"delta":{"content":"[000000][000001]"}}]}\n\n'),
        (300, b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'),
        (400, b'data: {"choices":[],"usage":{"prompt_tokens":16,"completion_tokens":2}}\n\n'),
        (500, b"data: [DONE]\n\n"),
    ]
    res_dup = validate_chat_sse_stream(dup_chat, expected_frames=2, expected_completion_tokens=2)
    assert res_dup["ok"] is False
    assert res_dup["logical_content_frames"] == 2
    assert res_dup["raw_markers_seen"] == 4


@pytest.mark.unit
def test_go_engine_rejects_bad_stop_reason_and_misordered_messages_loopback(
    go_engine_binary: Path,
) -> None:
    """Go load and requests strictly reject missing/wrong stop_reason and misordered Messages events."""
    state: dict[str, Any] = {"mode": "chat_missing_finish"}

    class _FaultHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            mode = state["mode"]
            if mode == "chat_json_length":
                payload = json.dumps(
                    {
                        "choices": [
                            {"message": {"content": "[000000]"}, "finish_reason": "length"}
                        ],
                        "usage": {"prompt_tokens": 16, "completion_tokens": 1},
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            if mode == "chat_missing_finish":
                sse = (
                    b'data: {"choices":[{"delta":{"content":"[000000][000001]"}}]}\n\n'
                    b'data: {"choices":[],"usage":{"prompt_tokens":16,"completion_tokens":2}}\n\n'
                    b"data: [DONE]\n\n"
                )
            elif mode == "chat_finish_length":
                sse = (
                    b'data: {"choices":[{"delta":{"content":"[000000][000001]"}}]}\n\n'
                    b'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n\n'
                    b'data: {"choices":[],"usage":{"prompt_tokens":16,"completion_tokens":2}}\n\n'
                    b"data: [DONE]\n\n"
                )
            elif mode == "messages_max_tokens":
                sse = (
                    b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":16}}}\n\n'
                    b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
                    b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"[000000][000001]"}}\n\n'
                    b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
                    b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"max_tokens"},"usage":{"output_tokens":2}}\n\n'
                    b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
                )
            else:  # messages_delta_before_block
                sse = (
                    b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":16}}}\n\n'
                    b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}\n\n'
                    b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
                    b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"[000000][000001]"}}\n\n'
                    b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
                    b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
                )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            self.wfile.write(sse)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _FaultHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        # 1. Chat SSE missing finish_reason & finish_reason=length -> stop_reason_mismatch_streams > 0
        for bad_mode in ("chat_missing_finish", "chat_finish_length"):
            state["mode"] = bad_mode
            out = subprocess.run(
                [
                    str(go_engine_binary),
                    "load",
                    "--url",
                    url,
                    "--model",
                    "bench-chat",
                    "--protocol",
                    "chat",
                    "--concurrency",
                    "1",
                    "--frames",
                    "2",
                    "--frame-interval-ms",
                    "1",
                    "--ramp-sec",
                    "0",
                    "--duration-sec",
                    "0.2",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            ld = json.loads(out.stdout)
            assert ld["streams_completed"] == 0, bad_mode
            assert ld["integrity"]["stop_reason_mismatch_streams"] >= 1, bad_mode

        # 2. Chat JSON finish_reason="length" -> Go requests rejects!
        state["mode"] = "chat_json_length"
        out_req = subprocess.run(
            [
                str(go_engine_binary),
                "requests",
                "--url",
                url,
                "--model",
                "bench-chat",
                "--protocol",
                "chat",
                "--prefix",
                "badfin",
                "--rate",
                "2",
                "--seconds",
                "1",
                "--frames",
                "0",
                "--size",
                "128",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        rows = json.loads(out_req.stdout)
        assert len(rows) == 2
        assert all(r["Result"] == "invalid_body" for r in rows)

        # 3. Messages stop_reason="max_tokens" -> Go load rejects!
        state["mode"] = "messages_max_tokens"
        out_m1 = subprocess.run(
            [
                str(go_engine_binary),
                "load",
                "--url",
                url,
                "--model",
                "bench-chat",
                "--protocol",
                "messages",
                "--concurrency",
                "1",
                "--frames",
                "2",
                "--frame-interval-ms",
                "1",
                "--ramp-sec",
                "0",
                "--duration-sec",
                "0.2",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        ld_m1 = json.loads(out_m1.stdout)
        assert ld_m1["streams_completed"] == 0
        assert ld_m1["integrity"]["stop_reason_mismatch_streams"] >= 1

        # 4. Messages message_delta before content_block_start -> Go load rejects!
        state["mode"] = "messages_delta_before_block"
        out_m2 = subprocess.run(
            [
                str(go_engine_binary),
                "load",
                "--url",
                url,
                "--model",
                "bench-chat",
                "--protocol",
                "messages",
                "--concurrency",
                "1",
                "--frames",
                "2",
                "--frame-interval-ms",
                "1",
                "--ramp-sec",
                "0",
                "--duration-sec",
                "0.2",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        ld_m2 = json.loads(out_m2.stdout)
        assert ld_m2["streams_completed"] == 0
        assert ld_m2["integrity"]["block_protocol_errors"] >= 1
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# 6. Round-2 review regression tests (v2 findings 1..8)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_v2_reconcile_rejects_inflated_custom_cancel_and_forged_chat_surface() -> None:
    """Finding 3 & 7b: no +/-15% relaxation on cancelled prompts; forged chat surface fails."""
    owners = [("u0", 101, "p0")]
    drain_ok = {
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
        "mock_total_requests": 1,
        "mock_dropped_timings": 0,
        "mock_dropped_events": 0,
    }

    # 1. Cancelled custom request with +10% inflated prompt tokens & matching inflated charge -> MUST FAIL
    c_custom = UsageContract.standard_synthetic(
        frames=40, frame_interval_ms=20.0, prompt_bytes=1024, padding_style="streaming"
    )
    exact_p, exact_c = estimate_cancelled_usage("cust-disc-1", c_custom, 24)
    inflated_p = int(exact_p * 1.10) + 1
    inflated_amt = inflated_p + exact_c
    res_inf = reconcile_trial(
        requests=[
            {
                "id": "cust-disc-1",
                "account": 0,
                "result": "read",
                "status": 200,
                "finish_unix_us": 2000,
                "frames_seen": 3,
                "saw_done": False,
                "saw_usage": False,
            }
        ],
        logs=[
            {
                "request_id": "req_cust_1",
                "user_id": "u0",
                "kid": "101",
                "col_key_id": 101,
                "project_id": "p0",
                "col_project_id": "p0",
                "client": "cust-disc-1",
                "surface": None,
                "status_code": 499,
                "amount": inflated_amt,
                "prompt_tokens": inflated_p,
                "completion_tokens": exact_c,
                "estimated": True,
                "has_content": False,
                "logged_day": "2026-12-27",
            }
        ],
        samples={
            "detail_enabled": True,
            "charges": {
                "cust-disc-1": [
                    {
                        "user_id": "u0",
                        "api_key_id": 101,
                        "project_id": "p0",
                        "day": "2026-12-27",
                        "amount": inflated_amt,
                        "request_id": "req_cust_1",
                    }
                ]
            },
            "writes": {"req_cust_1": 2100},
            "request_id_map": {"cust-disc-1": ["req_cust_1"]},
            "cancelled": {
                "cust-disc-1": {"status": 499, "chars": 24, "estimated": True, "usage": True}
            },
        },
        owners=owners,
        before_counters={},
        after_counters={
            ("user", "u0", "2026-12-27"): (1, inflated_amt),
            ("key", "101", "2026-12-27"): (1, inflated_amt),
            ("scope", "p0", "d:2026-12-27"): (1, inflated_amt),
            ("scope", "p0", "m:2026-12"): (1, inflated_amt),
        },
        contract=c_custom,
        upstream=[
            {
                "bench_id": "cust-disc-1",
                "endpoint_alias": "primary",
                "attempt_seq": 1,
                "status": 200,
                "outcome": "cancelled",
                "first_content_us": 200,
                "frames_sent": 3,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "usage_reported": False,
            }
        ],
        drain_state=drain_ok,
    )
    assert res_inf["accounted"] is False
    assert res_inf["issues"].get("usage_or_cost") == 1
    assert res_inf["issues"].get("charge") == 1

    # 2. Forging surface="anthropic_messages" on a Chat log row MUST NOT unlock bench_id mismatch!
    chat_contract = UsageContract.standard_synthetic(
        frames=4, protocol="chat", expected_surface=None
    )
    res_forged = reconcile_trial(
        requests=[
            {
                "id": "chat-forge-1",
                "account": 0,
                "result": "ok",
                "status": 200,
                "finish_unix_us": 1000,
                "frames_seen": 4,
                "saw_done": True,
                "saw_usage": True,
                "usage_prompt": 16,
                "usage_completion": 4,
            }
        ],
        logs=[
            {
                "request_id": "req_real_1",
                "user_id": "u0",
                "kid": "101",
                "col_key_id": 101,
                "project_id": "p0",
                "col_project_id": "p0",
                "client": "chat-forge-1",
                "surface": "anthropic_messages",
                "status_code": 200,
                "amount": 20,
                "prompt_tokens": 16,
                "completion_tokens": 4,
                "estimated": False,
                "has_content": False,
                "logged_day": "2026-12-27",
            }
        ],
        samples={
            "detail_enabled": True,
            "charges": {
                "chat-forge-1": [
                    {
                        "user_id": "u0",
                        "api_key_id": 101,
                        "project_id": "p0",
                        "day": "2026-12-27",
                        "amount": 20,
                        "request_id": "chat-forge-1",
                        "transport_request_id": "chat-forge-1",
                        "client_request_id": "chat-forge-1",
                        "log_request_id": "req_real_1",
                    }
                ]
            },
            "writes": {"req_real_1": 1100},
            "request_id_map": {"chat-forge-1": ["req_real_1"]},
        },
        owners=owners,
        before_counters={},
        after_counters={
            ("user", "u0", "2026-12-27"): (1, 20),
            ("key", "101", "2026-12-27"): (1, 20),
            ("scope", "p0", "d:2026-12-27"): (1, 20),
            ("scope", "p0", "m:2026-12"): (1, 20),
        },
        contract=chat_contract,
        upstream=[
            {
                "bench_id": "chat-forge-1",
                "endpoint_alias": "primary",
                "attempt_seq": 1,
                "status": 200,
                "outcome": "ok",
                "first_content_us": 100,
                "frames_sent": 4,
                "prompt_tokens": 16,
                "completion_tokens": 4,
                "usage_reported": True,
            }
        ],
        drain_state=drain_ok,
    )
    assert res_forged["accounted"] is False
    assert res_forged["issues"].get("protocol_surface_mismatch") == 1
    assert res_forged["issues"].get("request_id_mismatch") == 1


@pytest.mark.unit
def test_v2_protocol_suite_truncation_disconnect_req_id_dup_and_charge_day_audits() -> None:
    """Findings 1, 2, 3b, 7a, 7c: failure-log zero-billing, disconnect estimation, dup req_id_map, day mismatch."""
    owners = [("u0", 101, "p0"), ("u1", 102, "p1")]

    # 1. Truncation failure logs (Chat 500 + Messages 502): zero billing & zero counters pass; any charge fails
    trunc_expected = [
        {
            "bench_id": "tr-chat",
            "account_idx": 0,
            "protocol": "chat",
            "status_code": 500,
            "expected_prompt_tokens": 0,
            "expected_completion_tokens": 0,
            "expected_amount": 0,
            "expect_billed": False,
        },
        {
            "bench_id": "tr-msg",
            "account_idx": 1,
            "protocol": "messages",
            "status_code": 502,
            "expected_prompt_tokens": 0,
            "expected_completion_tokens": 0,
            "expected_amount": 0,
            "expect_billed": False,
        },
    ]
    trunc_logs = [
        {
            "request_id": "req_tr_1",
            "user_id": "u0",
            "col_key_id": 101,
            "kid": "101",
            "col_project_id": "p0",
            "project_id": "p0",
            "surface": None,
            "client": "tr-chat",
            "status_code": 500,
            "amount": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "estimated": False,
            "has_content": False,
        },
        {
            "request_id": "amsg_tr_2",
            "user_id": "u1",
            "col_key_id": 102,
            "kid": "102",
            "col_project_id": "p1",
            "project_id": "p1",
            "surface": "anthropic_messages",
            "client": "tr-msg",
            "status_code": 502,
            "amount": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "estimated": False,
            "has_content": False,
        },
    ]
    trunc_probe = {
        "unattributed_charges": 0,
        "writes": {"req_tr_1": 100, "amsg_tr_2": 200},
        "request_id_map": {"tr-chat": ["req_tr_1"], "tr-msg": ["amsg_tr_2"]},
        "charges": {},
    }
    tr_ok = audit_protocol_case_records(
        expected_requests=trunc_expected,
        log_rows=trunc_logs,
        probe_samples=trunc_probe,
        owners=owners,
        counters_before={},
        counters_after={},
        store_full_content=False,
    )
    assert tr_ok["accounted"] is True, tr_ok

    # Negative: truncation unexpectedly billed a charge -> MUST FAIL
    tr_bad_charge = audit_protocol_case_records(
        expected_requests=trunc_expected,
        log_rows=trunc_logs,
        probe_samples={
            **trunc_probe,
            "charges": {
                "tr-chat": [
                    {
                        "user_id": "u0",
                        "api_key_id": 101,
                        "project_id": "p0",
                        "day": "2026-12-27",
                        "amount": 19,
                        "request_id": "req_tr_1",
                    }
                ]
            },
        },
        owners=owners,
        counters_before={},
        counters_after={},
        store_full_content=False,
    )
    assert tr_bad_charge["accounted"] is False
    assert tr_bad_charge["issues"].get("unexpected_charge_for_unbilled_request") == 1

    # 2. Independent mid-stream disconnect estimation rejects full-116, arbitrary 1+0, and estimated=False
    body_m, _, _ = build_protocol_request(
        protocol="messages",
        model="bench-chat",
        input_profile="short_en_1k",
        bench_id="disc-m",
        stream=True,
        frames=100,
        interval_ms=25.0,
        ttft_ms=10.0,
    )
    est_good = verify_disconnect_estimation(
        protocol="messages",
        sent_body=body_m,
        frames_total=100,
        client_frames_received=3,
        mock_event={"outcome": "cancelled", "frames_sent": 4},
        probe_cancelled={"status": 499, "chars": 24, "estimated": True, "usage": True},
    )
    assert est_good["ok"] is True
    assert est_good["expected_prompt_tokens"] > 100
    assert est_good["expected_completion_tokens"] > 0

    # Negative: chars exceeds mock_frames_sent*8 or estimated=False -> MUST FAIL
    est_bad_bounds = verify_disconnect_estimation(
        protocol="messages",
        sent_body=body_m,
        frames_total=100,
        client_frames_received=3,
        mock_event={"outcome": "cancelled", "frames_sent": 4},
        probe_cancelled={"status": 499, "chars": 800, "estimated": True, "usage": True},
    )
    assert est_bad_bounds["ok"] is False
    est_bad_flag = verify_disconnect_estimation(
        protocol="messages",
        sent_body=body_m,
        frames_total=100,
        client_frames_received=3,
        mock_event={"outcome": "cancelled", "frames_sent": 4},
        probe_cancelled={"status": 499, "chars": 24, "estimated": False, "usage": True},
    )
    assert est_bad_flag["ok"] is False

    # Synchronized bogus 1+0 across log, charge, and counters -> MUST FAIL against independent expected!
    bogus_disc = audit_protocol_case_records(
        expected_requests=[
            {
                "bench_id": "disc-m",
                "account_idx": 0,
                "protocol": "messages",
                "status_code": 499,
                "expected_prompt_tokens": est_good["expected_prompt_tokens"],
                "expected_completion_tokens": est_good["expected_completion_tokens"],
                "expected_amount": est_good["expected_amount"],
                "expected_estimated": True,
            }
        ],
        log_rows=[
            {
                "request_id": "amsg_d1",
                "user_id": "u0",
                "col_key_id": 101,
                "kid": "101",
                "col_project_id": "p0",
                "project_id": "p0",
                "surface": "anthropic_messages",
                "client": "disc-m",
                "status_code": 499,
                "amount": 1,
                "prompt_tokens": 1,
                "completion_tokens": 0,
                "estimated": True,
                "has_content": False,
            }
        ],
        probe_samples={
            "unattributed_charges": 0,
            "writes": {"amsg_d1": 100},
            "request_id_map": {"disc-m": ["amsg_d1"]},
            "charges": {
                "disc-m": [
                    {
                        "user_id": "u0",
                        "api_key_id": 101,
                        "project_id": "p0",
                        "day": "2026-12-27",
                        "amount": 1,
                        "request_id": "disc-m",
                        "transport_request_id": "disc-m",
                        "client_request_id": "disc-m",
                        "log_request_id": "amsg_d1",
                    }
                ]
            },
        },
        owners=owners,
        counters_before={},
        counters_after={
            ("user", "u0", "2026-12-27"): (1, 1),
            ("key", "101", "2026-12-27"): (1, 1),
            ("scope", "p0", "d:2026-12-27"): (1, 1),
            ("scope", "p0", "m:2026-12"): (1, 1),
        },
        store_full_content=False,
    )
    assert bogus_disc["accounted"] is False
    assert bogus_disc["issues"].get("amount_mismatch") == 1
    assert bogus_disc["issues"].get("charge_amount_mismatch") == 1

    # 3. Duplicate req_id_map (same ID enqueued twice) & spend_charged_days day mismatch -> MUST FAIL
    dup_map_res = audit_protocol_case_records(
        expected_requests=[
            {
                "bench_id": "m-dup",
                "account_idx": 0,
                "protocol": "messages",
                "status_code": 200,
                "expected_prompt_tokens": 16,
                "expected_completion_tokens": 4,
                "expected_amount": 20,
            }
        ],
        log_rows=[
            {
                "request_id": "amsg_x",
                "user_id": "u0",
                "col_key_id": 101,
                "kid": "101",
                "col_project_id": "p0",
                "project_id": "p0",
                "surface": "anthropic_messages",
                "client": "m-dup",
                "status_code": 200,
                "amount": 20,
                "prompt_tokens": 16,
                "completion_tokens": 4,
                "estimated": False,
                "has_content": False,
                "spend_charged_days": [{"day": "2026-12-26", "amount": "0.000020", "requests": 1}],
            }
        ],
        probe_samples={
            "unattributed_charges": 0,
            "writes": {"amsg_x": 100},
            "request_id_map": {"m-dup": ["amsg_x", "amsg_x"]},
            "charges": {
                "m-dup": [
                    {
                        "user_id": "u0",
                        "api_key_id": 101,
                        "project_id": "p0",
                        "day": "2026-12-27",
                        "amount": 20,
                        "request_id": "m-dup",
                        "transport_request_id": "m-dup",
                        "client_request_id": "m-dup",
                        "log_request_id": "amsg_x",
                    }
                ]
            },
        },
        owners=owners,
        counters_before={},
        counters_after={
            ("user", "u0", "2026-12-26"): (1, 20),
            ("key", "101", "2026-12-26"): (1, 20),
            ("scope", "p0", "d:2026-12-26"): (1, 20),
            ("scope", "p0", "m:2026-12"): (1, 20),
        },
        store_full_content=False,
    )
    assert dup_map_res["accounted"] is False
    assert dup_map_res["issues"].get("duplicate_request_id_map") == 1
    assert dup_map_res["issues"].get("charge_day_mismatch") == 1


@pytest.mark.unit
def test_v2_cli_multi_worker_protocol_checks_all_bundles_and_preserves_abort_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 6: --workers 1,2 checks w1 & w2 bundles and preserves runtime.abort_reason on re-aggregate."""
    fake_engine = EngineInfo(
        mode="source",
        binary_path=Path("/tmp/e"),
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

    def _make_trial(accounted_ok: bool) -> dict[str, Any]:
        return build_streaming_trial_record(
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
            audit=(
                {"accounted": True, "issues": {}, "missing_evidence": []}
                if accounted_ok
                else {"accounted": False, "issues": {"request_id_mismatch": 2}}
            ),
            request_probe="detail",
        )

    # Case A: w1 accounted=False while w2 accounted=True -> CLI MUST return 1!
    out_a = tmp_path / "sweep-w1-bad"

    def _fake_run_w1_bad(spec: RunSpec, alloc: Any) -> None:
        assert spec.observability.output_dir is not None
        spec.observability.output_dir.mkdir(parents=True, exist_ok=True)
        m = build_manifest(
            spec=spec,
            allocation=alloc,
            engine=fake_engine,
            database={"mode": "private-tmpfs", "private_container": True},
        )
        t = _make_trial(accounted_ok=(spec.deployment.workers == 2))
        write_run_bundle(spec.observability.output_dir, m, [t], allow_existing=True)

    monkeypatch.setattr("benchmark.streaming.run.run_from_spec", _fake_run_w1_bad)
    monkeypatch.setattr(
        "benchmark.common.protocol_suite.run_protocol_suite",
        lambda **kwargs: {"all_passed": True, "cases": {}},
    )
    rc_a = bench_cli_main(
        [
            "--suite",
            "protocol-smoke",
            "--workers",
            "1,2",
            "--topology",
            "ports",
            "--output",
            str(out_a),
        ]
    )
    assert rc_a == 1

    # Case B: top bundle has runtime.abort_reason -> re-aggregated trial.json MUST remain valid=False!
    out_b = tmp_path / "sweep-aborted"

    def _fake_run_aborted(spec: RunSpec, alloc: Any) -> None:
        assert spec.observability.output_dir is not None
        spec.observability.output_dir.mkdir(parents=True, exist_ok=True)
        rt = (
            {"abort_reason": "drain_timeout_after_trial:c2-r1"}
            if spec.deployment.workers == 2
            else {}
        )
        m = build_manifest(
            spec=spec,
            allocation=alloc,
            engine=fake_engine,
            database={"mode": "private-tmpfs", "private_container": True},
            runtime=rt,
        )
        t = _make_trial(accounted_ok=True)
        write_run_bundle(spec.observability.output_dir, m, [t], allow_existing=True)

    monkeypatch.setattr("benchmark.streaming.run.run_from_spec", _fake_run_aborted)
    rc_b = bench_cli_main(
        [
            "--suite",
            "protocol-smoke",
            "--workers",
            "1,2",
            "--topology",
            "ports",
            "--output",
            str(out_b),
        ]
    )
    assert rc_b == 1
    w2_trial = json.loads((out_b / "w2" / "trial.json").read_text(encoding="utf-8"))
    assert w2_trial["verdict"]["valid"] is False
    assert "run_aborted:drain_timeout_after_trial:c2-r1" in w2_trial["verdict"]["reasons"]


@pytest.mark.unit
def test_v2_go_engine_winframes_dedup_chat_error_invalid_json_and_messages_block_type_loopback(
    go_engine_binary: Path,
) -> None:
    """Finding 5: Go excludes dup frames from winFrames; rejects Chat error/bad JSON & Messages type mismatch."""
    state: dict[str, str] = {"mode": "dup_trailing"}

    class _EdgeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            mode = state["mode"]
            if mode == "dup_trailing":
                sse = (
                    b'data: {"choices":[{"delta":{"content":"[000000][000001][000000][000001]"}}]}\n\n'
                    b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                    b'data: {"choices":[],"usage":{"prompt_tokens":16,"completion_tokens":2}}\n\n'
                    b"data: [DONE]\n\n"
                )
            elif mode == "chat_error_chunk":
                sse = (
                    b'data: {"choices":[{"delta":{"content":"[000000]"}}]}\n\n'
                    b'data: {"error":{"message":"synthetic upstream failure"}}\n\n'
                    b'data: {"choices":[{"delta":{"content":"[000001]"}}]}\n\n'
                    b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                    b'data: {"choices":[],"usage":{"prompt_tokens":16,"completion_tokens":2}}\n\n'
                    b"data: [DONE]\n\n"
                )
            elif mode == "chat_bad_json":
                sse = (
                    b'data: {"choices":[{"delta":{"content":"[000000]"}}]}\n\n'
                    b"data: {not-valid-json\n\n"
                    b'data: {"choices":[{"delta":{"content":"[000001]"}}]}\n\n'
                    b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                    b'data: {"choices":[],"usage":{"prompt_tokens":16,"completion_tokens":2}}\n\n'
                    b"data: [DONE]\n\n"
                )
            else:  # messages_block_type_mismatch
                sse = (
                    b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":16}}}\n\n'
                    b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":""}}\n\n'
                    b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"[000000][000001]"}}\n\n'
                    b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
                    b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}\n\n'
                    b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
                )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            self.wfile.write(sse)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _EdgeHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        # 1. Duplicate trailing [0,1,0,1]: window_frames MUST count ONLY 2 per stream (not 4!)
        state["mode"] = "dup_trailing"
        out_dup = subprocess.run(
            [
                str(go_engine_binary),
                "load",
                "--url",
                url,
                "--model",
                "bench-chat",
                "--protocol",
                "chat",
                "--concurrency",
                "1",
                "--frames",
                "2",
                "--frame-interval-ms",
                "1",
                "--ramp-sec",
                "0",
                "--duration-sec",
                "0.15",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        ld_dup = json.loads(out_dup.stdout)
        assert ld_dup["streams_completed"] == 0
        assert ld_dup["integrity"]["out_of_order_frames"] >= 2
        assert ld_dup["window_frames"] <= ld_dup["requests_started"] * 2

        # 2. Chat {"error": ...} and malformed JSON between valid frames -> block_protocol_errors >= 1
        for bad_mode in ("chat_error_chunk", "chat_bad_json"):
            state["mode"] = bad_mode
            out_c = subprocess.run(
                [
                    str(go_engine_binary),
                    "load",
                    "--url",
                    url,
                    "--model",
                    "bench-chat",
                    "--protocol",
                    "chat",
                    "--concurrency",
                    "1",
                    "--frames",
                    "2",
                    "--frame-interval-ms",
                    "1",
                    "--ramp-sec",
                    "0",
                    "--duration-sec",
                    "0.15",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            ld_c = json.loads(out_c.stdout)
            assert ld_c["streams_completed"] == 0, bad_mode
            assert ld_c["integrity"]["block_protocol_errors"] >= 1, bad_mode

        # 3. Messages thinking block receiving text_delta -> block_protocol_errors >= 1
        state["mode"] = "messages_block_type_mismatch"
        out_m = subprocess.run(
            [
                str(go_engine_binary),
                "load",
                "--url",
                url,
                "--model",
                "bench-chat",
                "--protocol",
                "messages",
                "--concurrency",
                "1",
                "--frames",
                "2",
                "--frame-interval-ms",
                "1",
                "--ramp-sec",
                "0",
                "--duration-sec",
                "0.15",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        ld_m = json.loads(out_m.stdout)
        assert ld_m["streams_completed"] == 0
        assert ld_m["integrity"]["block_protocol_errors"] >= 1
    finally:
        srv.shutdown()
        srv.server_close()

    # 4. Python validator rejects missing tool ID & Chat {"error": ...} chunk
    bad_tool_chunks = [
        (
            100,
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"bench_lookup","arguments":"{\\"path\\":\\"/a\\"}"}}]}}]}\n\n',
        ),
        (200, b'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}\n\n'),
        (300, b'data: {"choices":[],"usage":{"prompt_tokens":16,"completion_tokens":1}}\n\n'),
        (400, b"data: [DONE]\n\n"),
    ]
    vt = validate_chat_sse_stream(
        bad_tool_chunks,
        expected_frames=0,
        expected_completion_tokens=1,
        expected_finish_reason="tool_calls",
        expect_tool_calls=True,
        expected_tool_count=1,
        expected_tool_name="bench_lookup",
    )
    assert vt["ok"] is False
    assert "missing_tool_id:index=0" in vt["issues"]

    err_chat_chunks = [
        (100, b'data: {"choices":[{"delta":{"content":"[000000]"}}]}\n\n'),
        (150, b'data: {"error":{"message":"boom"}}\n\n'),
        (200, b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'),
        (300, b'data: {"choices":[],"usage":{"prompt_tokens":16,"completion_tokens":1}}\n\n'),
        (400, b"data: [DONE]\n\n"),
    ]
    ve = validate_chat_sse_stream(err_chat_chunks, expected_frames=1, expected_completion_tokens=1)
    assert ve["ok"] is False
    assert any("stream_error_event" in i for i in ve["issues"])


# ---------------------------------------------------------------------------
# 7. Round-3 review regression tests (v3 findings 1..5)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_v3_long_input_phase_observer_replays_exact_tokens_without_global_rng_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 1: probe observes per-request sample phase for exact 0-tolerance replay on 100K/300K."""
    from serving.servers.routers.anthropic_messages import _estimate_request_input_tokens
    from serving.utils import context, tokens

    orig_rng = getattr(tokens._SAMPLE_PHASE, "_orig_rng", tokens._SAMPLE_PHASE)
    observer = _SamplePhaseObserver(orig_rng)
    monkeypatch.setattr(tokens, "_SAMPLE_PHASE", observer)

    for profile in ("zh_multi_turn_100k", "long_tools_300k"):
        contract = UsageContract.standard_synthetic(
            frames=40,
            frame_interval_ms=20.0,
            padding_style="streaming",
            protocol="messages",
            input_profile=profile,
            expected_surface="anthropic_messages",
        )
        tmpl_path = tmp_path / f"v3_{profile}.json"
        write_payload_template(
            tmpl_path,
            protocol="messages",
            model="bench-chat",
            input_profile=profile,
            stream=True,
            frames=40,
        )
        bench_id = f"v3-long-{profile}"
        go_tag = format_go_bench_tag(
            bench_id=bench_id, padding_style="streaming", frames=40, interval_ms=20.0
        )
        go_body = json.loads(
            tmpl_path.read_bytes()
            .replace(b"__BENCH_TAG__", go_tag.encode("utf-8"), 1)
            .decode("utf-8")
        )

        # Draw 16 real unseeded estimates: confirm production RNG still varies AND every
        # single estimate replays to the EXACT integer token count with its observed phase!
        observed_values: set[int] = set()
        last_phase = 0.0
        last_gw_tokens = 0
        for rep in range(16):
            with context.push(client_request_id=bench_id, **{context.REQUEST_RECEIVED: rep + 1}):
                gw_tok = _estimate_request_input_tokens(go_body)
            phases = observer.pop_for_request(bench_id, rep + 1)
            assert len(phases) == 1
            replayed_p, _ = estimate_cancelled_usage(
                bench_id, contract, 24, prompt_sample_phase=phases[0]
            )
            assert replayed_p == gw_tok, f"{profile} rep={rep}"
            observed_values.add(gw_tok)
            last_phase = phases[0]
            last_gw_tokens = gw_tok

        assert len(observed_values) > 1, f"expected live unseeded RNG variation for {profile}"

    # Verify reconcile_trial on real zh_multi_turn_100k cancelled request:
    # (a) with observed phase -> exact match accounted=True
    # (b) +1 token tampering -> accounted=False
    # (c) missing prompt_sample_phase -> accounted=None + missing_cancel_sample_phase
    c_100k = UsageContract.standard_synthetic(
        frames=40,
        frame_interval_ms=20.0,
        padding_style="streaming",
        protocol="messages",
        input_profile="zh_multi_turn_100k",
        expected_surface="anthropic_messages",
    )
    bid = "v3-long-zh_multi_turn_100k"
    tmpl_100k = tmp_path / "v3_zh_multi_turn_100k.json"
    go_tag_100k = format_go_bench_tag(
        bench_id=bid, padding_style="streaming", frames=40, interval_ms=20.0
    )
    go_body_100k = json.loads(
        tmpl_100k.read_bytes()
        .replace(b"__BENCH_TAG__", go_tag_100k.encode("utf-8"), 1)
        .decode("utf-8")
    )
    with context.push(client_request_id=bid, **{context.REQUEST_RECEIVED: 999}):
        real_gw_p = _estimate_request_input_tokens(go_body_100k)
    real_phase = observer.pop_for_request(bid, 999)[-1]
    _, real_c = estimate_cancelled_usage(bid, c_100k, 24, prompt_sample_phase=real_phase)
    real_amt = real_gw_p + real_c
    assert last_phase >= 0.0 and last_gw_tokens > 0

    owners = [("u0", 101, "p0")]
    drain_ok = {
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
        "mock_total_requests": 1,
        "mock_dropped_timings": 0,
        "mock_dropped_events": 0,
    }
    base_req = [
        {
            "id": bid,
            "account": 0,
            "result": "read",
            "status": 200,
            "finish_unix_us": 2000,
            "frames_seen": 3,
            "saw_done": False,
            "saw_usage": False,
        }
    ]
    base_up = [
        {
            "bench_id": bid,
            "endpoint_alias": "primary",
            "attempt_seq": 1,
            "status": 200,
            "outcome": "cancelled",
            "first_content_us": 200,
            "frames_sent": 4,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "usage_reported": False,
        }
    ]

    def _run_reconcile(prompt_val: int, cancel_entry: dict[str, Any]) -> dict[str, Any]:
        amt_val = prompt_val + real_c
        return reconcile_trial(
            requests=base_req,
            logs=[
                {
                    "request_id": "amsg_100k_1",
                    "user_id": "u0",
                    "kid": "101",
                    "col_key_id": 101,
                    "project_id": "p0",
                    "col_project_id": "p0",
                    "client": bid,
                    "surface": "anthropic_messages",
                    "status_code": 499,
                    "amount": amt_val,
                    "prompt_tokens": prompt_val,
                    "completion_tokens": real_c,
                    "estimated": True,
                    "has_content": False,
                    "logged_day": "2026-12-27",
                }
            ],
            samples={
                "detail_enabled": True,
                "charges": {
                    bid: [
                        {
                            "user_id": "u0",
                            "api_key_id": 101,
                            "project_id": "p0",
                            "day": "2026-12-27",
                            "amount": amt_val,
                            "request_id": bid,
                            "transport_request_id": bid,
                            "client_request_id": bid,
                            "log_request_id": "amsg_100k_1",
                        }
                    ]
                },
                "writes": {"amsg_100k_1": 2100},
                "request_id_map": {bid: ["amsg_100k_1"]},
                "cancelled": {bid: cancel_entry},
            },
            owners=owners,
            before_counters={},
            after_counters={
                ("user", "u0", "2026-12-27"): (1, amt_val),
                ("key", "101", "2026-12-27"): (1, amt_val),
                ("scope", "p0", "d:2026-12-27"): (1, amt_val),
                ("scope", "p0", "m:2026-12"): (1, amt_val),
            },
            contract=c_100k,
            upstream=base_up,
            drain_state=drain_ok,
        )

    res_exact = _run_reconcile(
        real_gw_p,
        {
            "status": 499,
            "chars": 24,
            "estimated": True,
            "usage": True,
            "prompt_sample_phase": real_phase,
        },
    )
    assert res_exact["accounted"] is True, res_exact
    assert res_exact["expected_micro_usd"] == real_amt

    # +1 token tampering MUST fail even on 100 KiB sampled input!
    res_plus1 = _run_reconcile(
        real_gw_p + 1,
        {
            "status": 499,
            "chars": 24,
            "estimated": True,
            "usage": True,
            "prompt_sample_phase": real_phase,
        },
    )
    assert res_plus1["accounted"] is False
    assert res_plus1["issues"].get("usage_or_cost") == 1

    # Missing prompt_sample_phase MUST report missing_evidence (accounted=None, never True)!
    res_missing_phase = _run_reconcile(
        real_gw_p, {"status": 499, "chars": 24, "estimated": True, "usage": True}
    )
    assert res_missing_phase["accounted"] is None
    assert "missing_cancel_sample_phase" in res_missing_phase["missing_evidence"]


@pytest.mark.unit
def test_v3_reconcile_messages_strict_new_format_transport_id_rejects_amsg_and_none() -> None:
    """Finding 2: new-format Messages charge rejects transport/request_id==amsg_* or None."""
    owners = [("u0", 101, "p0")]
    msg_contract = UsageContract.standard_synthetic(
        frames=4,
        protocol="messages",
        input_profile="short_en_1k",
        expected_surface="anthropic_messages",
    )
    drain_ok = {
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
        "mock_total_requests": 1,
        "mock_dropped_timings": 0,
        "mock_dropped_events": 0,
    }
    reqs = [
        {
            "id": "bench-msg-v3",
            "account": 0,
            "result": "ok",
            "status": 200,
            "finish_unix_us": 1000,
            "frames_seen": 4,
            "saw_done": True,
            "saw_usage": True,
            "usage_prompt": 16,
            "usage_completion": 4,
        }
    ]
    log_row = {
        "request_id": "amsg_deadbeef",
        "user_id": "u0",
        "kid": "101",
        "col_key_id": 101,
        "project_id": "p0",
        "col_project_id": "p0",
        "client": "bench-msg-v3",
        "surface": "anthropic_messages",
        "status_code": 200,
        "amount": 20,
        "prompt_tokens": 16,
        "completion_tokens": 4,
        "estimated": False,
        "has_content": False,
        "logged_day": "2026-12-27",
    }
    upstream = [
        {
            "bench_id": "bench-msg-v3",
            "endpoint_alias": "primary",
            "attempt_seq": 1,
            "status": 200,
            "outcome": "ok",
            "first_content_us": 500,
            "frames_sent": 4,
            "prompt_tokens": 16,
            "completion_tokens": 4,
            "usage_reported": True,
        }
    ]
    after = {
        ("user", "u0", "2026-12-27"): (1, 20),
        ("key", "101", "2026-12-27"): (1, 20),
        ("scope", "p0", "d:2026-12-27"): (1, 20),
        ("scope", "p0", "m:2026-12"): (1, 20),
    }

    def _run_with_charge(charge_entry: dict[str, Any]) -> dict[str, Any]:
        return reconcile_trial(
            requests=reqs,
            logs=[log_row],
            samples={
                "detail_enabled": True,
                "charges": {"bench-msg-v3": [charge_entry]},
                "writes": {"amsg_deadbeef": 1500},
                "request_id_map": {"bench-msg-v3": ["amsg_deadbeef"]},
            },
            owners=owners,
            before_counters={},
            after_counters=after,
            contract=msg_contract,
            upstream=upstream,
            drain_state=drain_ok,
        )

    # Counterexample A: both request_id & transport_request_id set to amsg_deadbeef (new format) -> FAIL!
    res_amsg = _run_with_charge(
        {
            "user_id": "u0",
            "api_key_id": 101,
            "project_id": "p0",
            "day": "2026-12-27",
            "amount": 20,
            "request_id": "amsg_deadbeef",
            "transport_request_id": "amsg_deadbeef",
            "client_request_id": "bench-msg-v3",
            "log_request_id": "amsg_deadbeef",
        }
    )
    assert res_amsg["accounted"] is False
    assert res_amsg["issues"].get("request_id_mismatch") == 1

    # Counterexample B: both request_id & transport_request_id set to None (new format) -> FAIL!
    res_none = _run_with_charge(
        {
            "user_id": "u0",
            "api_key_id": 101,
            "project_id": "p0",
            "day": "2026-12-27",
            "amount": 20,
            "request_id": None,
            "transport_request_id": None,
            "client_request_id": "bench-msg-v3",
            "log_request_id": "amsg_deadbeef",
        }
    )
    assert res_none["accounted"] is False
    assert res_none["issues"].get("request_id_mismatch") == 1

    # Legacy compatibility: old charge dict WITHOUT transport_request_id/log_request_id keys -> PASS
    res_legacy = _run_with_charge(
        {
            "user_id": "u0",
            "api_key_id": 101,
            "project_id": "p0",
            "day": "2026-12-27",
            "amount": 20,
            "request_id": "amsg_deadbeef",
        }
    )
    assert res_legacy["accounted"] is True


@pytest.mark.unit
def test_v3_ordered_disconnect_prefix_coalesced_chunks_and_go_disconnect_errors_loopback(
    go_engine_binary: Path, tmp_path: Path
) -> None:
    """Finding 4 & 5: ordered disconnect prefix tolerates coalesced [0,1]+[2,3], rejects errors/ooo, and Mock rejects tools:[{}]."""
    # 1. Python StreamingPrefixTracker: coalesced [0,1] then [2,3] stops cleanly at target frame 3!
    tr_ok = StreamingPrefixTracker("chat", target_frames=3)
    assert tr_ok.feed(b'data: {"choices":[{"delta":{"content":"[000000][000001]"}}]}\n\n') is False
    assert tr_ok.feed(b'data: {"choices":[{"delta":{"content":"[000002][000003]"}}]}\n\n') is True
    assert tr_ok.reached_target is True
    assert tr_ok.expected_next == 3
    assert tr_ok.frames_seen == [0, 1, 2]
    assert tr_ok.errors == []

    body_c, _, _ = build_protocol_request(
        protocol="chat",
        model="bench-chat",
        input_profile="short_en_1k",
        bench_id="disc-coal",
        stream=True,
        frames=100,
    )
    # Gateway processed 5 frames (1 ahead of client's 4 coalesced frames) -> VALID!
    est_coal = verify_disconnect_estimation(
        protocol="chat",
        sent_body=body_c,
        frames_total=100,
        client_frames_received=tr_ok.expected_next,
        mock_event={"outcome": "cancelled", "frames_sent": 5},
        probe_cancelled={"status": 499, "chars": 40, "estimated": True, "usage": True},
        min_frames_before_cancel=3,
        prefix_errors=tr_ok.errors,
    )
    assert est_coal["ok"] is True

    # Out-of-order prefix [2, 0, 1] -> REJECTED!
    tr_ooo = StreamingPrefixTracker("chat", target_frames=3)
    assert (
        tr_ooo.feed(b'data: {"choices":[{"delta":{"content":"[000002][000000][000001]"}}]}\n\n')
        is True
    )
    assert tr_ooo.errors and any("prefix_frame_order" in e for e in tr_ooo.errors)

    # Error chunk before frame 2 -> REJECTED!
    tr_err = StreamingPrefixTracker("chat", target_frames=3)
    assert tr_err.feed(b'data: {"choices":[{"delta":{"content":"[000000]"}}]}\n\n') is False
    assert tr_err.feed(b'data: {"error":{"message":"boom"}}\n\n') is True
    assert "prefix_error_event" in tr_err.errors

    # 2. Go runDisconnectCheck loopback: out-of-order and error-before-frame-2 MUST fail!
    fault_mode = {"kind": "ooo"}

    class _DiscFaultHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/__mock__/stats":
                out = json.dumps({"active_streams": 0, "client_disconnects": 1}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            if self.path == "/__mock__/drain":
                out = b"{}"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
                return
            if fault_mode["kind"] == "ooo":
                sse = b'data: {"choices":[{"delta":{"content":"[000002][000000][000001]"}}]}\n\n'
            else:
                sse = (
                    b'data: {"choices":[{"delta":{"content":"[000000]"}}]}\n\n'
                    b'data: {"error":{"message":"upstream error"}}\n\n'
                    b'data: {"choices":[{"delta":{"content":"[000001][000002]"}}]}\n\n'
                )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            self.wfile.write(sse)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _DiscFaultHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    f_url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        for kind in ("ooo", "err"):
            fault_mode["kind"] = kind
            res_d = subprocess.run(
                [
                    str(go_engine_binary),
                    "load",
                    "--url",
                    f_url,
                    "--mock-url",
                    f_url,
                    "--model",
                    "bench-chat",
                    "--protocol",
                    "chat",
                    "--frames",
                    "20",
                    "--frame-interval-ms",
                    "5",
                    "--disconnect-count",
                    "1",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            d_obj = json.loads(res_d.stdout)
            assert d_obj["cancelled_after_frame_2"] == 0, kind
            assert d_obj["upstream_released"] is False, kind
            assert len(d_obj["errors"]) >= 1, kind
    finally:
        srv.shutdown()
        srv.server_close()

    # 3. Finding 5: Mock semantic tool verification rejects tools:[{}] and validates real schemas!
    with _running_mock_and_messages_proxy(
        go_engine_binary, tmp_path, ttft_ms=5.0, interval_ms=5.0, frames=2
    ) as (mock_url, proxy_url):
        # Empty/malformed tool object tools:[{}] -> Mock marks valid=False, verify_mock_received_tools FAILS!
        bogus_payload = json.dumps(
            {
                "model": "bench-upstream",
                "stream": False,
                "messages": [{"role": "user", "content": "[bench_id:bogus-tool] hi"}],
                "tools": [{}],
            }
        ).encode("utf-8")
        with urllib.request.urlopen(
            urllib.request.Request(
                f"{mock_url}/v1/chat/completions",
                data=bogus_payload,
                method="POST",
                headers={"Content-Type": "application/json"},
            ),
            timeout=10.0,
        ) as resp:
            assert resp.status == 200
            _ = resp.read()

        # Real 12-tool long_tools_300k through Messages translator proxy -> exact schema_sha256 match!
        b_300, h_300, _ = build_protocol_request(
            protocol="messages",
            model="bench-chat",
            input_profile="long_tools_300k",
            bench_id="real-tools-300k",
            stream=False,
            frames=0,
        )
        with urllib.request.urlopen(
            urllib.request.Request(
                f"{proxy_url}/v1/messages",
                data=serialize_protocol_body(b_300),
                method="POST",
                headers=h_300,
            ),
            timeout=15.0,
        ) as resp:
            assert resp.status == 200
            _ = resp.read()

        with urllib.request.urlopen(f"{mock_url}/__mock__/events?after=0", timeout=5.0) as r_ev:
            evs_by_id = {
                e["bench_id"]: e for e in json.loads(r_ev.read().decode("utf-8"))["events"]
            }

        bogus_ev = evs_by_id["bogus-tool"]
        assert bogus_ev["tools_count"] == 1
        assert bogus_ev["tools"][0]["valid"] is False
        exp_one_tool = expected_mock_tool_summaries(
            build_protocol_request(
                protocol="chat",
                model="bench-chat",
                bench_id="ref",
                stream=False,
                frames=0,
                include_tools=True,
            )[0],
            "chat",
        )
        chk_bogus = verify_mock_received_tools(bogus_ev, exp_one_tool)
        assert chk_bogus["ok"] is False
        assert "invalid_tool_schema" in str(chk_bogus["reason"])

        real_ev = evs_by_id["real-tools-300k"]
        exp_300_tools = expected_mock_tool_summaries(b_300, "messages")
        assert len(exp_300_tools) == 12
        chk_real = verify_mock_received_tools(real_ev, exp_300_tools)
        assert chk_real["ok"] is True, chk_real


@pytest.mark.unit
def test_v4_probe_short_chat_long_output_and_long_messages_long_output_and_prefix_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """v4 regressions:
    1. Short-prompt Chat + long output (4097 frames, chars=32776): single drawn phase lands in
       output_sample_phase (not prompt_sample_phase) and reconciles with 0 tolerance.
    2. Long-prompt Messages + long output (zh_multi_turn_100k, chars=32776): translator seed draw
       + teardown billing draw -> prompt_sample_phase takes the billing draw (drawn_phases[-1]),
       output_sample_phase is absent; normal 200 Messages pops seed phase with zero residue.
    3. StreamingPrefixTracker stops at target frame 3 (does not parse chunk tail) and rejects
       premature Chat finish_reason=stop or Messages message_delta followed by frames 1, 2.
    """
    import asyncio

    from benchmark.common import probe as bench_probe
    from serving.servers.routers.anthropic_messages import _estimate_request_input_tokens
    from serving.servers.routers.completions_logging import CompletionsLogger
    from serving.storage.pools import DatabaseBusyError
    from serving.utils import context, tokens

    # Preserve global class/module state after installing the probe on a stub FastAPI-like app.
    monkeypatch.setattr(CompletionsLogger, "schedule_log", CompletionsLogger.schedule_log)
    monkeypatch.setattr(tokens, "_SAMPLE_PHASE", tokens._SAMPLE_PHASE)

    routes: dict[str, Any] = {}

    class _StubApp:
        def __init__(self) -> None:
            async def _noop_busy(_req: Any, _exc: Any) -> None:
                return None

            self.exception_handlers: dict[Any, Any] = {DatabaseBusyError: _noop_busy}

        def post(self, path: str) -> Any:
            def _dec(fn: Any) -> Any:
                routes[path] = fn
                return fn

            return _dec

        def get(self, path: str) -> Any:
            def _dec(fn: Any) -> Any:
                routes[path] = fn
                return fn

            return _dec

    stub_app = _StubApp()
    bench_probe.install(stub_app, detail=False, skip_log=True)
    observer = tokens._SAMPLE_PHASE
    logger_stub = object()

    long_frames_total = 5000
    disconnect_frames = 4097
    long_text = "".join(f"[{i:06d}]" for i in range(disconnect_frames))
    assert len(long_text) == 32776
    assert len(long_text) > tokens.INLINE_ESTIMATE_MAX_CHARS

    # --- Case A: Short-prompt Chat + long output (chars=32776) ---
    c_chat_short = UsageContract.standard_synthetic(
        frames=long_frames_total,
        frame_interval_ms=1.0,
        padding_style="streaming",
        protocol="chat",
        input_profile="short_en_1k",
        expected_surface=None,
    )
    bid_chat = "v4-chat-short-longout"
    tmpl_chat = tmp_path / "v4_chat_short.json"
    write_payload_template(
        tmpl_chat,
        protocol="chat",
        model="bench-chat",
        input_profile="short_en_1k",
        stream=True,
        frames=long_frames_total,
    )
    go_tag_chat = format_go_bench_tag(
        bench_id=bid_chat,
        padding_style="streaming",
        frames=long_frames_total,
        interval_ms=1.0,
    )
    chat_body = json.loads(
        tmpl_chat.read_bytes()
        .replace(b"__BENCH_TAG__", go_tag_chat.encode("utf-8"), 1)
        .decode("utf-8")
    )
    with context.push(client_request_id=bid_chat, **{context.REQUEST_RECEIVED: 101}):
        # Mirrors completions_stream._cancelled_usage: prompt <= 32768 (no draw), output > 32768 (1 draw).
        chat_p = tokens.estimate_prompt_tokens_bounded(chat_body["messages"])
        chat_c = tokens.estimate_texts_tokens_bounded(
            [long_text], max_chars=tokens.INLINE_ESTIMATE_MAX_CHARS
        )
        CompletionsLogger.schedule_log(
            logger_stub,
            bid_chat,
            {
                "status_code": 499,
                "usage": {"prompt_tokens": chat_p, "completion_tokens": chat_c},
                "response": {"choices": [{"message": {"content": long_text}}]},
                "metadata": {"client_request_id": bid_chat, "usage_estimated": True},
            },
        )

    snap_a = json.loads(asyncio.run(routes["/__bench__/samples"]()).body)
    cancel_chat = snap_a["cancelled"][bid_chat]
    assert "prompt_sample_phase" not in cancel_chat
    assert "output_sample_phase" in cancel_chat

    # Reconcile short-prompt Chat + long-output with 0 tolerance (exact pass, +1 token fails).
    owners = [("u0", 101, "p0")]
    drain_ok = {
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
        "mock_total_requests": 1,
        "mock_dropped_timings": 0,
        "mock_dropped_events": 0,
    }
    chat_amt = chat_p + chat_c
    res_chat_ok = reconcile_trial(
        requests=[
            {
                "id": bid_chat,
                "account": 0,
                "result": "read",
                "status": 200,
                "finish_unix_us": 2000,
                "frames_seen": disconnect_frames,
                "saw_done": False,
                "saw_usage": False,
            }
        ],
        upstream=[
            {
                "bench_id": bid_chat,
                "endpoint_alias": "primary",
                "attempt_seq": 1,
                "status": 200,
                "outcome": "cancelled",
                "first_content_us": 200,
                "frames_sent": disconnect_frames,
                "usage_sent": False,
            }
        ],
        logs=[
            {
                "request_id": bid_chat,
                "client": bid_chat,
                "user_id": "u0",
                "kid": "101",
                "col_key_id": 101,
                "project_id": "p0",
                "col_project_id": "p0",
                "status_code": 499,
                "amount": chat_amt,
                "prompt_tokens": chat_p,
                "completion_tokens": chat_c,
                "estimated": True,
                "has_content": False,
                "surface": None,
                "logged_day": "2026-12-27",
            }
        ],
        samples={
            "detail_enabled": True,
            "unattributed_charges": 0,
            "busy": [],
            "writes": {bid_chat: 2100},
            "request_id_map": {bid_chat: [bid_chat]},
            "charges": {
                bid_chat: [
                    {
                        "user_id": "u0",
                        "api_key_id": 101,
                        "project_id": "p0",
                        "day": "2026-12-27",
                        "amount": chat_amt,
                        "request_id": bid_chat,
                        "transport_request_id": bid_chat,
                        "client_request_id": bid_chat,
                        "log_request_id": bid_chat,
                    }
                ]
            },
            "cancelled": {bid_chat: cancel_chat},
        },
        drain_state=drain_ok,
        before_counters={},
        after_counters={
            ("user", "u0", "2026-12-27"): (1, chat_amt),
            ("key", "101", "2026-12-27"): (1, chat_amt),
            ("scope", "p0", "d:2026-12-27"): (1, chat_amt),
            ("scope", "p0", "m:2026-12"): (1, chat_amt),
        },
        owners=owners,
        contract=c_chat_short,
    )
    assert res_chat_ok["accounted"] is True, (
        res_chat_ok["issues"],
        res_chat_ok["missing_evidence"],
        res_chat_ok["expected_micro_usd"],
        res_chat_ok["charged_micro_usd"],
    )
    assert res_chat_ok["missing_evidence"] == []

    # +1 completion token tampering MUST fail!
    res_chat_bad = reconcile_trial(
        requests=[
            {
                "id": bid_chat,
                "account": 0,
                "result": "read",
                "status": 200,
                "finish_unix_us": 2000,
                "frames_seen": disconnect_frames,
                "saw_done": False,
                "saw_usage": False,
            }
        ],
        upstream=[
            {
                "bench_id": bid_chat,
                "endpoint_alias": "primary",
                "attempt_seq": 1,
                "status": 200,
                "outcome": "cancelled",
                "first_content_us": 200,
                "frames_sent": disconnect_frames,
                "usage_sent": False,
            }
        ],
        logs=[
            {
                "request_id": bid_chat,
                "client": bid_chat,
                "user_id": "u0",
                "kid": "101",
                "col_key_id": 101,
                "project_id": "p0",
                "col_project_id": "p0",
                "status_code": 499,
                "amount": chat_amt + 1,
                "prompt_tokens": chat_p,
                "completion_tokens": chat_c + 1,
                "estimated": True,
                "has_content": False,
                "surface": None,
                "logged_day": "2026-12-27",
            }
        ],
        samples={
            "detail_enabled": True,
            "unattributed_charges": 0,
            "busy": [],
            "writes": {bid_chat: 2100},
            "request_id_map": {bid_chat: [bid_chat]},
            "charges": {
                bid_chat: [
                    {
                        "user_id": "u0",
                        "api_key_id": 101,
                        "project_id": "p0",
                        "day": "2026-12-27",
                        "amount": chat_amt + 1,
                        "request_id": bid_chat,
                        "transport_request_id": bid_chat,
                        "client_request_id": bid_chat,
                        "log_request_id": bid_chat,
                    }
                ]
            },
            "cancelled": {bid_chat: cancel_chat},
        },
        drain_state=drain_ok,
        before_counters={},
        after_counters={
            ("user", "u0", "2026-12-27"): (1, chat_amt + 1),
            ("key", "101", "2026-12-27"): (1, chat_amt + 1),
            ("scope", "p0", "d:2026-12-27"): (1, chat_amt + 1),
            ("scope", "p0", "m:2026-12"): (1, chat_amt + 1),
        },
        owners=owners,
        contract=c_chat_short,
    )
    assert res_chat_bad["accounted"] is False
    assert res_chat_bad["issues"].get("usage_or_cost", 0) >= 1
    assert res_chat_bad["issues"].get("charge", 0) >= 1

    # --- Case B: Long-prompt Messages + long output (translator seed + billing draw) & normal 200 pop ---
    c_msg_long = UsageContract.standard_synthetic(
        frames=long_frames_total,
        frame_interval_ms=1.0,
        padding_style="streaming",
        protocol="messages",
        input_profile="zh_multi_turn_100k",
        expected_surface="anthropic_messages",
    )
    tmpl_msg = tmp_path / "v4_msg_100k.json"
    write_payload_template(
        tmpl_msg,
        protocol="messages",
        model="bench-chat",
        input_profile="zh_multi_turn_100k",
        stream=True,
        frames=long_frames_total,
    )
    bid_msg_ok = "v4-msg-200-normal"
    go_tag_ok = format_go_bench_tag(
        bench_id=bid_msg_ok,
        padding_style="streaming",
        frames=long_frames_total,
        interval_ms=1.0,
    )
    msg_body_ok = json.loads(
        tmpl_msg.read_bytes()
        .replace(b"__BENCH_TAG__", go_tag_ok.encode("utf-8"), 1)
        .decode("utf-8")
    )
    # Normal 200 Messages request draws translator seed phase; enqueue MUST pop it (no residue).
    with context.push(client_request_id=bid_msg_ok, **{context.REQUEST_RECEIVED: 201}):
        _ = _estimate_request_input_tokens(msg_body_ok)
        assert len(observer.scope_phases[(bid_msg_ok, 201)]) == 1
        CompletionsLogger.schedule_log(
            logger_stub,
            "amsg_normal200",
            {
                "status_code": 200,
                "usage": {"prompt_tokens": 100, "completion_tokens": 50},
                "response": {"content": [{"type": "text", "text": "ok"}]},
                "metadata": {
                    "client_request_id": bid_msg_ok,
                    "surface": "anthropic_messages",
                },
            },
        )
    assert (bid_msg_ok, 201) not in observer.scope_phases

    # Cancelled long-prompt Messages with >32768 chars output:
    # Draw #1 = translator message_start seed; Draw #2 = teardown _estimate_request_input_tokens.
    # Output uses _bounded_text_tokens (NO sampling draw). Probe MUST record Draw #2 as prompt_sample_phase!
    bid_msg_disc = "v4-msg-long-longout"
    go_tag_disc = format_go_bench_tag(
        bench_id=bid_msg_disc,
        padding_style="streaming",
        frames=long_frames_total,
        interval_ms=1.0,
    )
    msg_body_disc = json.loads(
        tmpl_msg.read_bytes()
        .replace(b"__BENCH_TAG__", go_tag_disc.encode("utf-8"), 1)
        .decode("utf-8")
    )
    with context.push(client_request_id=bid_msg_disc, **{context.REQUEST_RECEIVED: 202}):
        _seed_tok = _estimate_request_input_tokens(msg_body_disc)
        billing_msg_p = _estimate_request_input_tokens(msg_body_disc)
        assert len(observer.scope_phases[(bid_msg_disc, 202)]) == 2
        expected_billing_phase = observer.scope_phases[(bid_msg_disc, 202)][1]
        billing_msg_c = tokens.estimate_text_tokens(long_text)
        CompletionsLogger.schedule_log(
            logger_stub,
            "amsg_longdisc",
            {
                "status_code": 499,
                "usage": {"prompt_tokens": billing_msg_p, "completion_tokens": billing_msg_c},
                "response": {"content": [{"type": "text", "text": long_text}]},
                "metadata": {
                    "client_request_id": bid_msg_disc,
                    "surface": "anthropic_messages",
                    "usage_estimated": True,
                },
            },
        )

    snap_b = json.loads(asyncio.run(routes["/__bench__/samples"]()).body)
    cancel_msg = snap_b["cancelled"][bid_msg_disc]
    assert cancel_msg["prompt_sample_phase"] == expected_billing_phase
    assert "output_sample_phase" not in cancel_msg

    msg_amt = billing_msg_p + billing_msg_c
    res_msg_ok = reconcile_trial(
        requests=[
            {
                "id": bid_msg_disc,
                "account": 0,
                "result": "read",
                "status": 200,
                "finish_unix_us": 2000,
                "frames_seen": disconnect_frames,
                "saw_done": False,
                "saw_usage": False,
            }
        ],
        upstream=[
            {
                "bench_id": bid_msg_disc,
                "endpoint_alias": "primary",
                "attempt_seq": 1,
                "status": 200,
                "outcome": "cancelled",
                "first_content_us": 200,
                "frames_sent": disconnect_frames,
                "usage_sent": False,
            }
        ],
        logs=[
            {
                "request_id": "amsg_longdisc",
                "client": bid_msg_disc,
                "user_id": "u0",
                "kid": "101",
                "col_key_id": 101,
                "project_id": "p0",
                "col_project_id": "p0",
                "status_code": 499,
                "amount": msg_amt,
                "prompt_tokens": billing_msg_p,
                "completion_tokens": billing_msg_c,
                "estimated": True,
                "has_content": False,
                "surface": "anthropic_messages",
                "logged_day": "2026-12-27",
            }
        ],
        samples={
            "detail_enabled": True,
            "unattributed_charges": 0,
            "busy": [],
            "writes": {"amsg_longdisc": 2100},
            "request_id_map": {bid_msg_disc: ["amsg_longdisc"]},
            "charges": {
                bid_msg_disc: [
                    {
                        "user_id": "u0",
                        "api_key_id": 101,
                        "project_id": "p0",
                        "day": "2026-12-27",
                        "amount": msg_amt,
                        "request_id": bid_msg_disc,
                        "transport_request_id": bid_msg_disc,
                        "client_request_id": bid_msg_disc,
                        "log_request_id": "amsg_longdisc",
                    }
                ]
            },
            "cancelled": {bid_msg_disc: cancel_msg},
        },
        drain_state=drain_ok,
        before_counters={},
        after_counters={
            ("user", "u0", "2026-12-27"): (1, msg_amt),
            ("key", "101", "2026-12-27"): (1, msg_amt),
            ("scope", "p0", "d:2026-12-27"): (1, msg_amt),
            ("scope", "p0", "m:2026-12"): (1, msg_amt),
        },
        owners=owners,
        contract=c_msg_long,
    )
    assert res_msg_ok["accounted"] is True, (
        res_msg_ok["issues"],
        res_msg_ok["missing_evidence"],
        res_msg_ok["expected_micro_usd"],
        res_msg_ok["charged_micro_usd"],
    )
    assert res_msg_ok["missing_evidence"] == []

    # --- Case C: StreamingPrefixTracker prefix stop & premature finish rejection ---
    # C1. Coalesced multi-line chunk: [0,1] then [2] + trailing line in same chunk stops right at 3!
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
    assert tr_coal.reached_target is True
    assert tr_coal.expected_next == 3
    assert tr_coal.frames_seen == [0, 1, 2]
    assert tr_coal.errors == []

    # C2. Chat premature finish_reason=stop before target_frames followed by frames 1, 2 -> REJECTED!
    tr_early_chat = StreamingPrefixTracker("chat", target_frames=3)
    assert (
        tr_early_chat.feed(
            b'data: {"choices":[{"delta":{"content":"[000000]"}}]}\n\n'
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
            b'data: {"choices":[{"delta":{"content":"[000001]"}}]}\n\n'
            b'data: {"choices":[{"delta":{"content":"[000002]"}}]}\n\n'
        )
        is True
    )
    assert tr_early_chat.reached_target is False
    assert tr_early_chat.expected_next == 1
    assert any("premature_finish_reason:stop" in e for e in tr_early_chat.errors)

    # C3. Same premature finish across separate chunks -> later frames 1, 2 cannot recover it!
    tr_early_split = StreamingPrefixTracker("chat", target_frames=3)
    assert (
        tr_early_split.feed(
            b'data: {"choices":[{"delta":{"content":"[000000]"},"finish_reason":"stop"}]}\n\n'
        )
        is True
    )
    assert tr_early_split.reached_target is False
    assert (
        tr_early_split.feed(b'data: {"choices":[{"delta":{"content":"[000001][000002]"}}]}\n\n')
        is True
    )
    assert tr_early_split.reached_target is False
    assert tr_early_split.expected_next == 1
    assert any("premature_finish_reason:stop" in e for e in tr_early_split.errors)

    # C4. Messages premature message_delta before target_frames followed by more blocks -> REJECTED!
    tr_early_msg = StreamingPrefixTracker("messages", target_frames=3)
    assert (
        tr_early_msg.feed(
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
    assert tr_early_msg.reached_target is False
    assert tr_early_msg.expected_next == 1
    assert any("premature_message_delta" in e for e in tr_early_msg.errors)
