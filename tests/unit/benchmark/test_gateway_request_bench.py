"""Request benchmark integrity and common false positives."""

import json
import shutil
import subprocess
from argparse import Namespace
from pathlib import Path

import pytest

from benchmark.throughput import run as bench


def test_schedule_and_cohort_are_distinct():
    """Count late completions, timeouts and shed slots even with no in-window success."""
    default = {"Active": 0, "Status": 0, "Sent": 0, "Dispatch": 0, "End": 0, "Plan": 0}
    rows = [
        default
        | {
            "ID": "a",
            "Status": 200,
            "Dispatch": 1000,
            "Sent": 2000,
            "End": 1010000,
            "Result": "ok",
            "Active": 2,
        },
        default | {"ID": "b", "Dispatch": 10, "Sent": 100, "End": 2000000, "Result": "timeout"},
        default | {"ID": "c", "Result": "dropped"},
    ]
    result = bench.load_stats(rows, {"timings_us": {"a": 10000}}, 1, 250)
    assert [
        result[k]
        for k in ("scheduled_rps", "sent_rps", "complete_rps", "cohort_rps", "goodput", "dropped")
    ] == [3, 2, 0, 1, 0, 1]
    assert result["added_ms"]["p99"] == 998
    assert result["e2e_ms"]["p999"] == 1010
    assert result["all_sent_ms"]["n"] == 2
    assert bench.distribution([])["p99"] is None


def test_per_request_reconciliation():
    """Identical aggregate totals must not conceal a swapped identity or duplicate charge."""
    rows = [{"ID": "a", "Account": 0, "Result": "ok", "Finish": 50, "Status": 200}]
    log = {
        "client": "a",
        "kid": "8",
        "user_id": "alice",
        "request_id": "x",
        "amount": 17,
        "status_code": 200,
        "prompt_tokens": 16,
        "completion_tokens": 1,
        "has_content": False,
    }
    samples = {"charges": {"a": [[8, 17]]}, "writes": {"x": 110}}
    settings = Namespace(frames=0, store_full_content=False, request_probe="detail")
    after = {
        ("user", "alice"): (1, 17),
        ("key", "8"): (1, 17),
        ("scope", "pd:"): (1, 17),
        ("scope", "pm:"): (1, 17),
    }

    def audit(logs):
        return bench.reconcile(rows, logs, samples, [("alice", 8, "p")], {}, after, settings)

    assert not audit([log])["issues"]
    assert audit([log])["client_end_to_commit_ack_ms"]["p50"] == 0.06
    assert audit([])["issues"] == {"missing": 1}
    samples["charges"]["a"].append([8, 17])
    assert audit([log, log | {"user_id": "bob"}])["issues"] == {
        "identity": 1,
        "duplicate": 1,
        "charge": 1,
    }
    after[("scope", "pd:")] = (2, 34)
    assert audit([log])["issues"]["scope_counter"] == 1


def test_database_deltas_never_export_query_text():
    """Reset commands, statements and host disk deltas are distinct quantities."""
    initial = {"blks_hit": 20, "blks_read": 1, "wal": 100}
    final = {"blks_hit": 29, "blks_read": 2, "wal": 105}
    query = {
        "query": "SELECT private FROM api_keys k",
        "calls": 8,
        "rows": 3,
        "total_exec_time": 3.2,
        "wal": 2,
    }
    got = bench.db_stats(
        (initial, {1: query}, [0] * 8),
        (final, {1: query | {"calls": 11, "total_exec_time": 5}}, [2, 0, 4, 5, 0, 0, 0, 0]),
        2,
    )
    assert got["hit_ratio"] == 0.9
    assert got["host_disk"]["read"] == {"iops": 1, "bytes_s": 1024, "await_ms": 2.5}
    assert got["sql"][0]["calls"] == 3
    assert "private" not in json.dumps(got)


@pytest.mark.skipif(shutil.which("go") is None, reason="Go toolchain required")
def test_open_loop_and_short_stream(tmp_path):
    """A full in-flight bound drops arrivals instead of becoming a closed loop."""
    base = bench.base
    binary = base.compile_go_engine(tmp_path)
    args = Namespace(ttft_ms=100, frames=4, frame_interval_ms=0)
    mock, url = base._start_mock(binary, tmp_path, args)
    try:
        cmd = [str(binary), "requests", "--seconds", "1", "--rate", "40", "--limit", "1", "--url"]
        for frames in [0, 4]:
            rows = json.loads(subprocess.check_output([*cmd, url, "--frames", str(frames)]))
            assert len(rows) == 40
            assert [r["Plan"] for r in rows] == list(range(0, 1000000, 25000))
            assert {r["Result"] for r in rows} == {"ok", "dropped"}
            assert max(r["Active"] for r in rows) == 1
        assert (
            subprocess.run([*cmd, "https://example.invalid"], capture_output=True).returncode != 0
        )
    finally:
        base._terminate(mock)


@pytest.mark.skipif(shutil.which("make") is None, reason="requires make")
def test_throughput_make_entrypoint():
    """List required host options when invoked without a workload."""
    result = subprocess.run(
        ["make", "bench-throughput", "UV_RUN=env", "ARGS="],
        cwd=Path(__file__).resolve().parents[3],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "--direct-rate" in result.stdout
