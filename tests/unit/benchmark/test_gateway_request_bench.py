"""Request benchmark integrity and common false positives."""

import json
import shutil
import subprocess
from argparse import Namespace
from pathlib import Path

import pytest

from benchmark.throughput import run as bench
from tests.fixtures.go_engine import go_engine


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
    binary = go_engine()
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


def _audit_one(
    result,
    status,
    *,
    logged=None,
    amount=0,
    prompt=16,
    completion=1,
    mode="detail",
    upstream=False,
    estimated=False,
    busy=False,
    charges=None,
    frames=0,
    cancelled=None,
):
    row = {
        "ID": "run0-0",
        "Account": 0,
        "Result": result,
        "Status": status,
        "Sent": 1,
        "Finish": 100,
    }
    logs = (
        []
        if logged is None
        else [
            {
                "client": "run0-0",
                "request_id": "x",
                "status_code": logged,
                "amount": amount,
                "user_id": "alice",
                "kid": "8",
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "has_content": False,
                "estimated": estimated,
            }
        ]
    )
    samples = {
        "writes": {},
        "charges": {
            "run0-0": charges if charges is not None else ([[8, amount]] if amount else [])
        },
        "busy": ["run0-0"] if busy else [],
        "cancelled": {"run0-0": cancelled} if cancelled else {},
    }
    after = (
        dict.fromkeys(
            [("user", "alice"), ("key", "8"), ("scope", "pd:"), ("scope", "pm:")], (1, amount)
        )
        if amount
        else {}
    )
    args = Namespace(request_probe=mode, store_full_content=False, frames=frames, size=64)
    return bench.reconcile(
        [row],
        logs,
        samples,
        [("alice", 8, "p")],
        {},
        after,
        args,
        upstream={"run0-0": 10} if upstream else {},
    )


@pytest.mark.parametrize(("result", "status"), [("timeout", 0), ("read", 200), ("transport", 0)])
def test_client_interruption_after_gateway_success(result, status):
    """A client failure can still have one full upstream charge and log."""
    kwargs = {"logged": 200, "amount": 17, "upstream": True}
    audit = _audit_one(result, status, **kwargs)
    assert not audit["issues"]
    assert audit["expected_micro_usd"] == audit["charged_micro_usd"] == 17
    for bad in ([], [[8, 17], [8, 17]], [[9, 17]]):
        assert _audit_one(result, status, charges=bad, **kwargs)["issues"]["charge"]
    assert _audit_one(result, status, logged=200, amount=18, upstream=True)["issues"][
        "usage_or_cost"
    ]
    assert _audit_one(result, status, amount=17, upstream=True)["issues"]["missing"]
    assert not _audit_one(result, status, amount=17, upstream=True, mode="no-log")["issues"]


@pytest.mark.parametrize(
    ("result", "status", "logged", "frames"),
    [("timeout", 0, 499, 0), ("read", 200, 499, 4), ("http", 504, 504, 0)],
)
def test_estimated_cancellations_have_an_independent_budget(result, status, logged, frames):
    """Recompute usage for the synthetic prompt and relayed frame prefix."""
    from serving.utils.tokens import estimate_prompt_tokens_bounded, estimate_texts_tokens_bounded

    tag = "[bench_id:run0-0]"
    prompt = estimate_prompt_tokens_bounded(
        [{"role": "user", "content": tag + ("bench text " * 6)[: 64 - len(tag)]}]
    )
    content = "[000000]" if frames else ""
    output = estimate_texts_tokens_bounded([content], max_chars=32768)
    event = {"status": logged, "estimated": True, "usage": True, "chars": len(content)}
    args = {
        "logged": logged,
        "amount": prompt + output,
        "prompt": prompt,
        "completion": output,
        "frames": frames,
        "estimated": True,
        "cancelled": event,
        "upstream": bool(frames),
    }
    assert not _audit_one(result, status, **args)["issues"]
    for override in (
        {"amount": 17 + prompt + output},
        {"estimated": False},
        {"completion": output + 1},
        {"prompt": prompt + 1},
        {"charges": []},
    ):
        assert _audit_one(result, status, **(args | override))["issues"]
    assert not _audit_one(result, status, **(args | {"mode": "no-log", "logged": None}))["issues"]


def test_rejections_and_missing_logs():
    """Only confirmed pre-admission refusals can explain an absent 503 row."""
    assert not _audit_one("service is busy", 503, busy=True)["issues"]
    assert _audit_one("service is busy", 503, busy=True, upstream=True)["issues"]["unlogged_5xx"]
    assert _audit_one("service is busy", 503)["issues"]["unlogged_5xx"]
    assert _audit_one("http", 500)["issues"]["unlogged_5xx"]
    assert not _audit_one("http", 500, mode="no-log")["issues"]
    assert _audit_one("service is busy", 503, busy=True, charges=[[8, 17]])["issues"]["charge"]
    assert _audit_one("http", 500, logged=500, amount=17)["issues"]["error_cost"]


@pytest.mark.asyncio
async def test_graceful_stop_needs_all_requests_in_flight():
    """One arrival cannot trigger shutdown and an early completion invalidates the case."""
    from benchmark.throughput.cases import _wait_for_close

    observations = iter([(1, 0), (2, 0), (2, 1)])

    async def stats(_url):
        total, completed = next(observations)
        return {"total_requests": total, "completed_streams": completed, "client_disconnects": 0}

    assert await _wait_for_close(stats, "mock", 2)
    assert not await _wait_for_close(stats, "mock", 2)


def test_cancelled_before_dispatch_or_after_reported_usage():
    """Keep a free pre-dispatch cancellation distinct from a billed post-usage cut."""
    event = {"status": 499, "estimated": False, "usage": False, "chars": 0}
    assert not _audit_one("timeout", 0, logged=499, cancelled=event, prompt=0, completion=0)[
        "issues"
    ]
    assert _audit_one("timeout", 0, logged=499, cancelled=event, upstream=True)["issues"][
        "missing_usage"
    ]
    assert not _audit_one(
        "read",
        200,
        frames=1,
        logged=499,
        cancelled=event | {"usage": True},
        upstream=True,
        amount=17,
    )["issues"]


@pytest.mark.asyncio
async def test_fault_profile_isolated_from_rate_ladder(monkeypatch, tmp_path):
    """Only the first disposable database should get the fault catalog and timeout."""
    from contextlib import contextmanager
    from unittest.mock import AsyncMock

    databases = []

    @contextmanager
    def private_db(_args):
        databases.append("db" + str(len(databases)))
        yield databases[-1]

    async def trial(*_args):
        return {"load": {"ok": 10, "scheduled": 10, "sent_rps": 10, "scheduler_ms": {"p99": 1}}}

    db = AsyncMock()
    settings = [(k, "on") for k in ("fsync", "full_page_writes", "synchronous_commit")]
    db.fetch.side_effect = [settings, [("alice", 8, "p")]] * 2
    seed = AsyncMock()
    monkeypatch.setattr(bench, "private_db", private_db)
    monkeypatch.setattr(bench, "trial", trial)
    monkeypatch.setattr(bench, "connect", AsyncMock(return_value=db))
    monkeypatch.setattr(bench, "inspect_auth", AsyncMock(return_value={}))
    monkeypatch.setattr(bench.base, "_seed_db", seed)
    monkeypatch.setattr(bench.base, "compile_go_engine", lambda _: "go")
    monkeypatch.setattr(bench.base, "_start_mock", lambda *_: (Namespace(pid=1), "mock"))
    monkeypatch.setattr(bench.base, "_start_gateway", lambda *_: (Namespace(pid=2), "gw", {}))
    monkeypatch.setattr(bench.base, "_terminate", lambda _: None)
    monkeypatch.setattr(bench.subprocess, "run", lambda *a, **kw: None)
    monkeypatch.setattr("benchmark.throughput.cases.exercise", AsyncMock(return_value={}))
    (tmp_path / "synthetic").write_text("synthetic")
    args = Namespace(
        cases=True,
        mock_cpu="0",
        gateway_cpu="1",
        direct_rate=10,
        direct_seconds=1,
        rates=[1],
        warm=1,
        seconds=1,
        accounts=1,
        frames=0,
        single_project=False,
        mode="local",
        prefill=0,
        output=tmp_path,
    )
    await bench.run(args, tmp_path)
    assert [
        (call.kwargs["db_name"], call.kwargs["fault_models"]) for call in seed.await_args_list
    ] == [("db0", True), ("db1", False)]
