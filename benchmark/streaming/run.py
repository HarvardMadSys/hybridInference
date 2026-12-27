#!/usr/bin/env python3
"""Issue #2118 Phase 1 streaming capacity benchmark orchestrator for HybridInference.

Runs a reproducible single-worker streaming concurrency ladder against a local
paced Go mock upstream and a worktree-isolated PostgreSQL database (auth,
accounting, and request logging all enabled):

    uv run python -m benchmark.streaming.run \
        --mode regression --loop uvloop --http httptools \
        --concurrencies 64,96,128,192,256 --ttft-ms 200 --frame-interval-ms 25 \
        --frames 400 --ramp-sec 15 --duration-sec 60 --repeats 3
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import secrets
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Literal

from benchmark.common import harness
from benchmark.common.cluster import (
    MultiRssPoller,
    ResourceScope,
    WorkerCluster,
    aggregate_synchronized_peaks,
    aggregate_worker_telemetry,
    apply_cpu_affinity,
    merge_worker_probe_samples,
    resolve_go_engine,
    sample_idle_rss_mb,
    validate_worker_snapshots,
)
from benchmark.common.config import (
    ConfigError,
    CpuAllocation,
    DataSpec,
    DeploymentSpec,
    ExperimentSpec,
    ObservabilitySpec,
    RoutingSpec,
    RunSpec,
    TrafficSpec,
    auto_shared_cpu_plan,
    load_cpu_plan,
    validate_run_spec,
)
from benchmark.common.database import DatabaseHandle, managed_database
from benchmark.common.protocols import (
    direct_calibration_protocol,
    expected_log_surface,
    measure_input_profile,
    write_payload_template,
)
from benchmark.common.reconcile import (
    UsageContract,
    build_cluster_drain_state,
    build_drain_state,
    reconcile_trial,
    snapshot_counters,
)
from benchmark.common.report import (
    build_manifest,
    build_streaming_trial_record,
    write_run_bundle,
)


class _QueueDepthPoller:
    """Poll gateway ``/__bench__/progress`` during a streaming trial to observe steady-state queue depth."""

    def __init__(self, gw_url: str, *, interval_sec: float = 1.0) -> None:
        self._gw_url = gw_url
        self._interval_sec = max(0.25, interval_sec)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._t0 = 0.0
        self._samples: list[tuple[float, int]] = []

    def start(self) -> None:
        self._t0 = time.monotonic()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self._interval_sec):
            try:
                prog = harness._http_json(f"{self._gw_url}/__bench__/progress", timeout=2.0)
                queued = (prog.get("logs") or {}).get("queued")
                if isinstance(queued, int) and not isinstance(queued, bool):
                    self._samples.append((time.monotonic() - self._t0, queued))
            except OSError:
                continue

    def stop(self, *, win_start: float, win_end: float) -> list[int]:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        return [q for elapsed, q in self._samples if win_start <= elapsed < win_end]


def _wait_idle(
    mock_url: str, gw_url: str | None = None, timeout_sec: float = 15.0
) -> dict[str, Any]:
    """Wait until mock streams, gateway in-flight log writes, ledgers, reservations, and pools drain.

    Returns an auditable status dict rather than silently continuing on timeout.
    """
    t0 = time.monotonic()
    deadline = t0 + timeout_sec
    last_mock: dict[str, Any] = {}
    last_progress: dict[str, Any] = {}
    last_tel: dict[str, Any] = {}
    last_err: str | None = None
    while True:
        try:
            last_mock = harness._http_json(f"{mock_url}/__mock__/stats", timeout=2.0)
            mock_active = last_mock.get("active_streams")
            if mock_active != 0:
                last_err = None
            elif gw_url is None:
                return {
                    "idle": True,
                    "timed_out": False,
                    "elapsed_s": round(time.monotonic() - t0, 4),
                    "last_mock": last_mock,
                    "last_progress": None,
                    "last_telemetry": None,
                    "error": None,
                }
            else:
                last_progress = harness._http_json(f"{gw_url}/__bench__/progress", timeout=3.0)
                last_tel = harness._http_json(f"{gw_url}/__bench__/telemetry", timeout=3.0)
                logs_obj = last_progress.get("logs")
                logs_done = isinstance(logs_obj, dict) and logs_obj.get("finished") is True
                reserved = last_progress.get("reserved")
                ledgers = last_progress.get("ledgers")
                ledgers_done = isinstance(ledgers, list) and all(
                    isinstance(x, dict) and x.get("finished") is True for x in ledgers
                )
                qsize = (last_tel.get("log_queue") or {}).get("qsize")
                req_in_use = ((last_tel.get("db_pools") or {}).get("request_pool") or {}).get(
                    "in_use"
                )
                up_acq = (last_tel.get("upstream_http") or {}).get("acquired")
                if (
                    logs_done
                    and reserved == 0
                    and ledgers_done
                    and qsize == 0
                    and req_in_use == 0
                    and up_acq == 0
                ):
                    return {
                        "idle": True,
                        "timed_out": False,
                        "elapsed_s": round(time.monotonic() - t0, 4),
                        "last_mock": last_mock,
                        "last_progress": last_progress,
                        "last_telemetry": last_tel,
                        "error": None,
                    }
                last_err = None
        except OSError as exc:
            last_err = repr(exc)
        if time.monotonic() >= deadline:
            return {
                "idle": False,
                "timed_out": True,
                "elapsed_s": round(time.monotonic() - t0, 4),
                "last_mock": last_mock,
                "last_progress": last_progress,
                "last_telemetry": last_tel,
                "error": last_err,
            }
        time.sleep(0.1)


def _require_idle_or_record(
    mock_url: str,
    gw_url: str | None,
    *,
    stage: str,
    output_dir: Path | None,
    timeout_sec: float = 15.0,
) -> dict[str, Any]:
    """Ensure mock and gateway are completely drained before measurement, saving auditable failure state."""
    res = _wait_idle(mock_url, gw_url, timeout_sec=timeout_sec)
    if res is None:
        return {"idle": True, "timed_out": False}
    if not res["idle"]:
        failure_record = {"stage": stage, **res}
        if output_dir is not None:
            output_dir.mkdir(parents=True, exist_ok=True)
            (output_dir / f"{stage}_drain_failure.json").write_text(
                json.dumps(failure_record, indent=2), encoding="utf-8"
            )
        raise RuntimeError(f"{stage} failed to reach idle state within {timeout_sec}s: {res}")
    return res


_OMIT_ZERO_LOAD_FLAGS = frozenset({"drain_timeout_sec", "disconnect_count"})


class _ClusterQueueDepthPoller:
    """Poll ``/__bench__/progress`` across all workers as synchronized ticks on one clock."""

    def __init__(
        self,
        cluster: WorkerCluster,
        *,
        interval_sec: float = 1.0,
        expected_accounting_mode: str | None = None,
    ) -> None:
        self._cluster = cluster
        self._interval_sec = max(0.05, interval_sec)
        self._expected_accounting_mode = expected_accounting_mode
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._t0 = 0.0
        self._samples: dict[str, list[tuple[float, int]]] = {
            w.worker_id: [] for w in cluster.workers
        }
        self._snapshots: list[tuple[float, dict[str, int | None]]] = []
        self._validation_errors: list[str] = []

    def start(self) -> None:
        self._t0 = time.monotonic()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        roster = self._cluster.expected_roster()
        while not self._stop.wait(self._interval_sec):
            elapsed = time.monotonic() - self._t0
            progs, errs, _skew = self._cluster.progress_all(phase="steady")
            for wid, err in errs.items():
                self._validation_errors.append(f"progress:worker_error:{wid}({err})")
            val = validate_worker_snapshots(
                expected_workers=roster,
                snapshots_by_worker=progs,
                expected_accounting_mode=self._expected_accounting_mode,
                stage="progress",
            )
            if not val["valid"]:
                self._validation_errors.extend(val["reasons"])
            snap: dict[str, int | None] = {}
            for w in self._cluster.workers:
                prog = progs.get(w.worker_id)
                if not isinstance(prog, dict):
                    snap[w.worker_id] = None
                    continue
                queued = (prog.get("logs") or {}).get("queued")
                if isinstance(queued, int) and not isinstance(queued, bool):
                    self._samples[w.worker_id].append((elapsed, queued))
                    snap[w.worker_id] = queued
                else:
                    snap[w.worker_id] = None
            self._snapshots.append((elapsed, snap))

    def stop(
        self, *, win_start: float, win_end: float
    ) -> tuple[list[int], dict[str, list[tuple[float, int]]]]:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        in_win = {
            wid: [(ts, q) for ts, q in pts if win_start <= ts < win_end]
            for wid, pts in self._samples.items()
        }
        aligned = aggregate_synchronized_peaks(
            self._snapshots,
            expected_worker_ids=[w.worker_id for w in self._cluster.workers],
            win_start=win_start,
            win_end=win_end,
        )
        totals = [round(pt["total"]) for pt in aligned["timeline"]]
        return totals, in_win

    def synchronized_snapshots(self) -> list[tuple[float, dict[str, int | None]]]:
        return list(self._snapshots)

    def validation_errors(self) -> list[str]:
        return list(dict.fromkeys(self._validation_errors))


def _wait_idle_cluster(
    mock_url: str, cluster: WorkerCluster | None = None, timeout_sec: float = 15.0
) -> dict[str, Any]:
    """Wait until mock streams and every worker in *cluster* are completely drained."""
    if cluster is None:
        return _wait_idle(mock_url, None, timeout_sec=timeout_sec)
    if len(cluster.workers) == 1:
        return _wait_idle(mock_url, cluster.workers[0].url, timeout_sec=timeout_sec)
    t0 = time.monotonic()
    deadline = t0 + timeout_sec
    last_mock: dict[str, Any] = {}
    last_progs: dict[str, Any] = {}
    last_tels: dict[str, Any] = {}
    last_err: str | None = None
    roster = cluster.expected_roster()
    while True:
        try:
            last_mock = harness._http_json(f"{mock_url}/__mock__/stats", timeout=2.0)
            if last_mock.get("active_streams") == 0:
                last_progs, p_errs, _ = cluster.progress_all(phase="drain")
                last_tels, t_errs, _ = cluster.telemetry_all()
                p_val = validate_worker_snapshots(
                    expected_workers=roster,
                    snapshots_by_worker=last_progs,
                    stage="idle_progress",
                )
                t_val = validate_worker_snapshots(
                    expected_workers=roster,
                    snapshots_by_worker=last_tels,
                    stage="idle_telemetry",
                )
                if not p_errs and not t_errs and p_val["valid"] and t_val["valid"]:
                    all_ready = True
                    for w in cluster.workers:
                        prog = last_progs.get(w.worker_id) or {}
                        tel = last_tels.get(w.worker_id) or {}
                        logs_obj = prog.get("logs")
                        logs_done = isinstance(logs_obj, dict) and logs_obj.get("finished") is True
                        reserved = prog.get("reserved")
                        ledgers = prog.get("ledgers")
                        ledgers_done = isinstance(ledgers, list) and all(
                            isinstance(x, dict) and x.get("finished") is True for x in ledgers
                        )
                        qsize = (tel.get("log_queue") or {}).get("qsize")
                        req_in_use = ((tel.get("db_pools") or {}).get("request_pool") or {}).get(
                            "in_use"
                        )
                        up_acq = (tel.get("upstream_http") or {}).get("acquired")
                        if not (
                            logs_done
                            and reserved == 0
                            and ledgers_done
                            and qsize == 0
                            and req_in_use == 0
                            and up_acq == 0
                        ):
                            all_ready = False
                            break
                    if all_ready:
                        return {
                            "idle": True,
                            "timed_out": False,
                            "elapsed_s": round(time.monotonic() - t0, 4),
                            "last_mock": last_mock,
                            "last_progress": last_progs,
                            "last_telemetry": last_tels,
                            "error": None,
                        }
                    last_err = None
                else:
                    last_err = (
                        f"progress_errs={p_errs}, tel_errs={t_errs}, "
                        f"p_val={p_val['reasons']}, t_val={t_val['reasons']}"
                    )
            else:
                last_err = None
        except OSError as exc:
            last_err = repr(exc)
        if time.monotonic() >= deadline:
            return {
                "idle": False,
                "timed_out": True,
                "elapsed_s": round(time.monotonic() - t0, 4),
                "last_mock": last_mock,
                "last_progress": last_progs,
                "last_telemetry": last_tels,
                "error": last_err,
            }
        time.sleep(0.1)


def _require_idle_cluster_or_record(
    mock_url: str,
    cluster: WorkerCluster | None,
    *,
    stage: str,
    output_dir: Path | None,
    timeout_sec: float = 15.0,
) -> dict[str, Any]:
    res = _wait_idle_cluster(mock_url, cluster, timeout_sec=timeout_sec)
    if not res["idle"]:
        failure_record = {"stage": stage, **res}
        if output_dir is not None:
            output_dir.mkdir(parents=True, exist_ok=True)
            (output_dir / f"{stage}_drain_failure.json").write_text(
                json.dumps(failure_record, indent=2), encoding="utf-8"
            )
        raise RuntimeError(f"{stage} failed to reach idle state within {timeout_sec}s: {res}")
    return res


def _run_load(
    engine_bin: Path,
    target_url: str | list[str],
    mock_url: str,
    model: str,
    *,
    load_cpus: tuple[int, ...] = (),
    shared_cpus: bool = True,
    **flags: Any,
) -> dict[str, Any]:
    cmd: list[str] = []
    if load_cpus and not shared_cpus and platform.system() == "Linux":
        cmd.extend(["taskset", "-c", ",".join(str(c) for c in load_cpus)])
    cmd.extend([str(engine_bin), "load"])
    if isinstance(target_url, list):
        if len(target_url) == 1:
            cmd.extend(["--url", target_url[0]])
        else:
            cmd.extend(["--urls", ",".join(target_url)])
    else:
        cmd.extend(["--url", target_url])
    cmd.extend(["--mock-url", mock_url, "--model", model])
    for key, val in flags.items():
        if val is None or val == "":
            continue
        if key in _OMIT_ZERO_LOAD_FLAGS and val == 0:
            continue
        if isinstance(val, list):
            if not val:
                continue
            val = ",".join(str(v) for v in val)
        cmd.extend([f"--{key.replace('_', '-')}", str(val)])
    return json.loads(subprocess.run(cmd, capture_output=True, text=True, check=True).stdout)


def _median_tree(items: list[Any]) -> Any:
    """Recursively compute true per-metric medians across trial dictionaries."""
    if len(items) == 1:
        return items[0]
    if isinstance(items[0], dict) and all(isinstance(x, dict) for x in items):
        keys = list(dict.fromkeys(k for d in items for k in d))
        return {k: _median_tree([d[k] for d in items if k in d]) for k in keys}
    if all(isinstance(x, bool) for x in items):
        return all(items)
    if all(isinstance(x, int) and not isinstance(x, bool) for x in items):
        return round(float(statistics.median(items)))
    if all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in items):
        return round(float(statistics.median(items)), 4)
    return items[0]


def _spread(vals: list[float]) -> dict[str, float]:
    return (
        {
            "median": round(float(statistics.median(vals)), 4),
            "min": round(float(min(vals)), 4),
            "max": round(float(max(vals)), 4),
        }
        if vals
        else {"median": 0.0, "min": 0.0, "max": 0.0}
    )


def _aggregate_trials(
    trials: list[dict[str, Any]], *, mode: Literal["regression", "acceptance"] = "regression"
) -> dict[str, Any]:
    """Compute true per-metric medians while preserving worst-case safety/error fields."""
    if not trials:
        raise ValueError("trials must be non-empty")
    agg_load = _median_tree([t["load"] for t in trials])
    agg_tel = _median_tree([t["telemetry"] for t in trials])
    agg_rss = _median_tree([t["rss"] for t in trials])
    if len(trials) > 1:
        agg_load["valid_run"] = all(bool(t["load"].get("valid_run", True)) for t in trials)
        agg_load["invalid_reasons"] = list(
            dict.fromkeys(r for t in trials for r in (t["load"].get("invalid_reasons") or []))
        )
        merged_err: dict[str, int] = {}
        for t in trials:
            for k, v in (t["load"].get("error_reasons") or {}).items():
                merged_err[k] = merged_err.get(k, 0) + int(v)
        agg_load["error_reasons"] = merged_err
        for k in ("drain_timed_out", "error_count", "window_error_count"):
            if any(k in t["load"] for t in trials):
                agg_load[k] = max(int(t["load"].get(k, 0)) for t in trials)
        for k in ("error_rate", "window_error_rate"):
            if any(k in t["load"] for t in trials):
                agg_load[k] = max(float(t["load"].get(k, 0.0)) for t in trials)
        if isinstance(agg_load.get("integrity"), dict):
            agg_load["integrity"] = {
                k: max(int(t["load"].get("integrity", {}).get(k, 0)) for t in trials)
                for k in agg_load["integrity"]
            }
        if isinstance(agg_tel.get("db_pools"), dict):
            agg_tel["db_pools"]["database_busy_errors"] = max(
                int(t["telemetry"].get("db_pools", {}).get("database_busy_errors", 0))
                for t in trials
            )
        if isinstance(agg_tel.get("log_queue"), dict):
            for k in ("dropped_window", "failed_window"):
                if k in agg_tel["log_queue"]:
                    vals = [
                        v
                        for t in trials
                        if isinstance((v := t["telemetry"].get("log_queue", {}).get(k)), int)
                        and not isinstance(v, bool)
                    ]
                    agg_tel["log_queue"][k] = max(vals) if len(vals) == len(trials) else None

    ratio = 0.98 if mode == "acceptance" else 0.95
    passed = sum(
        1
        for t in trials
        if not _evaluate_trial(t["load"], t["telemetry"], 50.0, 0.001, ratio, ratio)[0]
    )
    summary = {
        "repeats": len(trials),
        "passed_trials": passed,
        "all_valid_runs": all(bool(t["load"].get("valid_run", True)) for t in trials),
        "added_ttft_p99_ms": _spread([float(t["load"]["added_ttft_ms"]["p99"]) for t in trials]),
        "delivered_frames_per_sec": _spread(
            [float(t["load"]["delivered_frames_per_sec"]) for t in trials]
        ),
        "cpu_percent": _spread(
            [
                float(v)
                for t in trials
                if isinstance(
                    (v := t["telemetry"].get("rusage", {}).get("cpu_percent")), (int, float)
                )
            ]
        ),
        "loop_lag_p99_ms": _spread(
            [
                float(v)
                for t in trials
                if isinstance(
                    (v := t["telemetry"].get("event_loop_lag_ms", {}).get("p99")), (int, float)
                )
            ]
        ),
        "error_rate": _spread([float(t["load"]["error_rate"]) for t in trials]),
    }
    return {
        "load": agg_load,
        "telemetry": agg_tel,
        "rss": agg_rss,
        "trials": trials,
        "repeat_summary": summary,
    }


def _evaluate_trial(
    load: dict[str, Any],
    tel: dict[str, Any],
    ttft_budget: float,
    err_budget: float,
    active_ratio: float,
    frame_ratio: float,
) -> tuple[list[str], list[str]]:
    reasons: list[str] = []
    invalid = list(load.get("invalid_reasons") or [])
    ttft_cnt = int(load["added_ttft_ms"].get("count", 0))
    if not bool(load.get("valid_run", True)):
        reasons.append(f"invalid_run({','.join(invalid) if invalid else 'invalid_run'})")
    if int(load.get("streams_completed", 0)) <= 0 and "zero_completed_streams" not in invalid:
        reasons.append("streams_completed=0")
    if ttft_cnt <= 0 and "zero_window_ttft_samples" not in invalid:
        reasons.append("window_ttft_samples=0")
    if (drain_to := int(load.get("drain_timed_out", 0))) > 0 and not any(
        r.startswith("drain_timed_out") for r in invalid
    ):
        reasons.append(f"drain_timed_out={drain_to}")

    conc, avg_active = int(load["concurrency"]), float(load["avg_active_streams"])
    added_p99 = float(load["added_ttft_ms"]["p99"])
    eff_err = max(float(load["error_rate"]), float(load.get("window_error_rate", 0.0)))
    target_fps, delivered_fps = (
        float(load["target_frames_per_sec"]),
        float(load["delivered_frames_per_sec"]),
    )
    log_q = tel.get("log_queue") if isinstance(tel.get("log_queue"), dict) else {}
    raw_drops = log_q.get("dropped_window")
    if not isinstance(raw_drops, int) or isinstance(raw_drops, bool):
        raw_drops = log_q.get("dropped_total")
    raw_failed = log_q.get("failed_window")
    if not isinstance(raw_failed, int) or isinstance(raw_failed, bool):
        raw_failed = log_q.get("failed_total")
    log_drops = raw_drops if isinstance(raw_drops, int) and not isinstance(raw_drops, bool) else 0
    log_failed = (
        raw_failed if isinstance(raw_failed, int) and not isinstance(raw_failed, bool) else 0
    )
    bad_frames = sum(
        int(load["integrity"].get(k, 0))
        for k in (
            "missing_frames",
            "duplicate_frames",
            "out_of_order_frames",
            "truncated_streams",
            "stream_read_errors",
        )
    )

    if conc > 0 and avg_active < conc * active_ratio:
        reasons.append(f"avg_active_streams={avg_active:.1f} < {active_ratio * 100:.0f}% of {conc}")
    if ttft_cnt > 0 and added_p99 >= ttft_budget:
        reasons.append(f"added_ttft_p99={added_p99:.2f}ms >= {ttft_budget:.0f}ms")
    if eff_err >= err_budget:
        reasons.append(f"error_rate={eff_err * 100:.2f}% >= {err_budget * 100:.2f}%")
    if target_fps > 0 and delivered_fps < target_fps * frame_ratio:
        reasons.append(
            f"delivered_fps={delivered_fps:.1f} < {frame_ratio * 100:.0f}% of {target_fps:.1f}"
        )
    if bad_frames > 0:
        reasons.append(f"integrity_errors={bad_frames}")
    if log_drops > 0:
        reasons.append(f"log_drops={log_drops}")
    if log_failed > 0:
        reasons.append(f"log_write_failures={log_failed}")

    hints: list[str] = []
    if reasons:
        cpu_raw = tel.get("rusage", {}).get("cpu_percent")
        cpu_pct = float(cpu_raw) if isinstance(cpu_raw, (int, float)) else None
        lag_raw = tel.get("event_loop_lag_ms", {}).get("p99")
        lag_p99 = float(lag_raw) if isinstance(lag_raw, (int, float)) else None
        db = tel.get("db_pools", {})
        peak_req_raw = db.get("peak_request_in_use")
        req_in = int(peak_req_raw) if isinstance(peak_req_raw, (int, float)) else None
        req_max = int((db.get("request_pool") or {}).get("max_size", 0))
        busy_503 = int(db.get("database_busy_errors", 0))
        rt = db.get("request_pool_timings") or {}

        def _opt_p99(k: str) -> float:
            raw = (rt.get(k) or {}).get("p99")
            return float(raw) if isinstance(raw, (int, float)) else 0.0

        w, h, rtt = (_opt_p99(k) for k in ("acquire_wait_ms", "hold_time_ms", "sql_exec_ms"))
        gc_info = tel.get("gc", {})
        gc_max = float(gc_info.get("pause_ms_max", 0.0) or 0.0)
        g2_max = (
            float(gc_info["gen2"].get("pause_ms_max", 0.0) or 0.0)
            if isinstance(gc_info.get("gen2"), dict)
            else 0.0
        )
        per_w_peaks = db.get("per_worker_peak_request_in_use")
        is_multi = isinstance(per_w_peaks, dict) and len(per_w_peaks) > 1
        if cpu_pct is not None:
            if is_multi:
                w_cnt = len(per_w_peaks)
                if cpu_pct >= 85.0 * w_cnt:
                    hints.append(
                        f"multi-worker cluster CPU saturated ({cpu_pct:.1f}% across {w_cnt} workers)"
                    )
            elif cpu_pct >= 85.0:
                hints.append(f"single-worker CPU saturated ({cpu_pct:.1f}%)")
        if lag_p99 is not None and lag_p99 >= 20.0:
            hints.append(f"event-loop lag elevated (P99={lag_p99:.1f}ms)")
        if busy_503 > 0:
            hints.append(
                f"DatabaseBusyError 503s={busy_503} (client-observed PG req_pool wait={w:.1f}ms, hold={h:.1f}ms, query_rtt={rtt:.1f}ms)"
            )
        elif req_in is not None and req_max > 0 and req_in >= req_max and w >= 20.0:
            hints.append(
                f"PG request_pool saturated ({req_in}/{req_max}, client-observed wait={w:.1f}ms, hold={h:.1f}ms, query_rtt={rtt:.1f}ms)"
            )
        elif req_in is not None and req_max > 0 and req_in >= req_max:
            hints.append(f"PG request_pool hit max ({req_in}/{req_max})")
        if gc_max >= 20.0:
            hints.append(f"GC pause spike (max={gc_max:.1f}ms, gen2_max={g2_max:.1f}ms)")
        if log_drops > 0:
            hints.append(f"request-log queue overflowed ({log_drops} dropped)")
        if log_failed > 0:
            hints.append(f"request-log DB writes failed ({log_failed} failed)")
    return reasons, hints


def diagnose_first_bottleneck(
    rungs: list[dict[str, Any]],
    *,
    mode: Literal["regression", "acceptance"] = "regression",
    ttft_p99_budget_ms: float = 50.0,
    error_rate_budget: float = 0.001,
    min_active_ratio: float | None = None,
    min_frame_ratio: float | None = None,
    acceptance_min_concurrency: int = 1000,
    acceptance_min_duration_sec: float = 3600.0,
) -> dict[str, Any]:
    """Identify the lowest concurrency rung breaching targets (regression or #2118 acceptance)."""
    active_r = (
        (0.98 if mode == "acceptance" else 0.95) if min_active_ratio is None else min_active_ratio
    )
    frame_r = (
        (0.98 if mode == "acceptance" else 0.95) if min_frame_ratio is None else min_frame_ratio
    )

    for rung in rungs:
        trials = rung.get("trials") or [
            {"load": rung["load"], "telemetry": rung.get("telemetry") or {}}
        ]
        reasons, hints = [], []
        for idx, cand in enumerate(trials):
            rl, hl = _evaluate_trial(
                cand["load"],
                cand.get("telemetry") or {},
                ttft_p99_budget_ms,
                error_rate_budget,
                active_r,
                frame_r,
            )
            pfx = f"repeat#{idx + 1}:" if len(trials) > 1 else ""
            reasons.extend(t for r in rl if (t := f"{pfx}{r}") not in reasons)
            hints.extend(h for h in hl if h not in hints)
        if reasons:
            return {
                "mode": mode,
                "passed_all": False,
                "first_breach_concurrency": int(rung["load"]["concurrency"]),
                "reasons": reasons,
                "limiting_resource_hints": hints,
            }

    max_c = int(rungs[-1]["load"]["concurrency"]) if rungs else 0
    if mode == "acceptance":
        gaps = []
        if max_c < acceptance_min_concurrency:
            gaps.append(f"max_concurrency={max_c} < {acceptance_min_concurrency}")
        top_dur = float(rungs[-1]["load"].get("duration_sec", 0.0)) if rungs else 0.0
        if top_dur < acceptance_min_duration_sec:
            gaps.append(f"duration_sec={top_dur:.0f}s < {acceptance_min_duration_sec:.0f}s")
        if gaps:
            return {
                "mode": mode,
                "passed_all": False,
                "first_breach_concurrency": max_c,
                "reasons": gaps,
                "limiting_resource_hints": [
                    "formal #2118 acceptance requires >=1000 streams for >=3600s"
                ],
            }

    return {
        "mode": mode,
        "passed_all": True,
        "first_breach_concurrency": None,
        "max_passed_concurrency": max_c,
        "reasons": [],
        "limiting_resource_hints": [],
    }


def format_markdown_report(report: dict[str, Any]) -> str:
    """Format benchmark results into a Markdown table matching Issue #2118."""
    meta = report["meta"]
    cfg, rt = meta.get("config") or {}, meta.get("runtime") or {}
    mode = (report.get("diagnosis") or {}).get("mode") or cfg.get("mode") or "regression"
    repeats = int(cfg.get("repeats", 1))
    lines = [
        f"### HybridInference Streaming Capacity ({mode}, `{meta['git_commit']}`, Python {meta['python_version']}, "
        f"{meta['cpu_count']} CPUs, loop=`{rt.get('event_loop_class') or cfg.get('loop', 'unknown')}`, "
        f"http=`{rt.get('configured_http') or cfg.get('http', 'unknown')}`, "
        f"gc=`{'off' if rt.get('gc_enabled') is False else 'on'}`"
        f"{f', per-metric median of {repeats} repeats' if repeats > 1 else ''})",
        "",
    ]
    if (d := report.get("direct_baseline")) is not None:
        lines.extend(
            [
                f"**Direct Baseline (C={d['concurrency']})**: `{d['delivered_frames_per_sec']:.1f}`/{d['target_frames_per_sec']:.1f} fps, "
                f"Done `{d.get('streams_completed', 0)}/{d.get('requests_started', 0)}`, Added TTFT P99 `{d['added_ttft_ms']['p99']:.2f} ms`, "
                f"ITL P99 `{d['itl_ms']['p99']:.2f} ms`, Err `{d['error_rate'] * 100:.3f}%`, Valid `{d.get('valid_run', True)}`.",
                "",
            ]
        )

    p_col, p_sep = (" Pass |", "---:|") if repeats > 1 else ("", "")
    lines.extend(
        [
            f"| Concurrency |{p_col} Active (avg/pk) | Done/Start | Added TTFT P50/P99 (ms) | ITL P99 (ms) | Frames/s | CPU% | Peak RSS (MiB) | LoopLag P99 (ms) | PG Req W/H/RTT P99 (ms) | GC Max/G2 (ms) | Busy503/Err% |",
            f"|---:|{p_sep}---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    notes: list[str] = []
    for rung in report["rungs"]:
        ld, tel, rss = rung["load"], rung["telemetry"], rung["rss"]
        c = ld["concurrency"]
        rs = rung.get("repeat_summary") or {}
        pv = f" {rs.get('passed_trials', 0)}/{rs.get('repeats', repeats)} |" if repeats > 1 else ""
        ttft = (
            f"{ld['added_ttft_ms']['p50']:.2f}/{ld['added_ttft_ms']['p99']:.2f}"
            if ld["added_ttft_ms"].get("count", 0) > 0
            else "n/a (0)"
        )
        pt = (tel.get("db_pools") or {}).get("request_pool_timings")

        def _fmt_num(val: Any, fmt: str = ".1f", default: str = "n/a") -> str:
            return format(float(val), fmt) if isinstance(val, (int, float)) else default

        pg_cell = (
            "/".join(
                _fmt_num((pt.get(k) or {}).get("p99"), ".1f")
                for k in ("acquire_wait_ms", "hold_time_ms", "sql_exec_ms")
            )
            if isinstance(pt, dict)
            else "-"
        )
        gci = tel.get("gc") or {}
        if not gci:
            gc_cell = "-"
        elif gci.get("enabled") is False:
            gc_cell = "off"
        elif isinstance(gci.get("gen2"), dict):
            gc_cell = f"{_fmt_num(gci.get('pause_ms_max'), '.1f')}/{_fmt_num(gci['gen2'].get('pause_ms_max'), '.1f')} (g2={int(gci['gen2'].get('runs', 0))})"
        else:
            gc_cell = _fmt_num(gci.get("pause_ms_max"), ".1f")
        busy = int((tel.get("db_pools") or {}).get("database_busy_errors", 0))
        cpu_str = _fmt_num((tel.get("rusage") or {}).get("cpu_percent"), ".1f")
        cpu_disp = f"{cpu_str}%" if cpu_str != "n/a" else "n/a"
        rss_peak_str = _fmt_num(rss.get("peak_mb"), ".1f")
        lag_p99_str = _fmt_num((tel.get("event_loop_lag_ms") or {}).get("p99"), ".2f")
        lines.append(
            f"| {c} |{pv} {ld['avg_active_streams']:.1f}/{ld['peak_active_streams']} | {ld.get('streams_completed', 0)}/{ld.get('requests_started', 0)} | "
            f"{ttft} | {ld['itl_ms']['p99']:.2f} | {ld['delivered_frames_per_sec']:,.1f} | {cpu_disp} | "
            f"{rss_peak_str} | {lag_p99_str} | {pg_cell} | {gc_cell} | {busy}/{ld['error_rate'] * 100:.2f}% |"
        )
        errs, inv, dto = (
            ld.get("error_reasons") or {},
            ld.get("invalid_reasons") or [],
            int(ld.get("drain_timed_out", 0)),
        )
        if errs or inv or dto > 0:
            parts = ([f"invalid={','.join(inv)}"] if inv else []) + (
                [f"drain_timed_out={dto}"] if dto > 0 else []
            )
            if errs:
                parts.append(
                    "errors={"
                    + ", ".join(
                        f"{k!r}: {v}" for k, v in sorted(errs.items(), key=lambda kv: -kv[1])[:5]
                    )
                    + "}"
                )
            notes.append(f"- `C={c}`: " + "; ".join(parts))

    if notes:
        lines.extend(["", "**Error & Validity Breakdown**:", *notes])
    if (dc := report.get("disconnect_check")) is not None:
        lines.extend(
            [
                "",
                f"**Mid-Stream Disconnect Check ({dc['requested']} streams)**: **{'PASS' if dc['upstream_released'] else 'FAIL'}** (cancelled={dc['cancelled_after_frame_2']}, mock_disconnects={dc['mock_stats']['client_disconnects']}, mock_active_after={dc['mock_stats']['active_streams']}, drain={dc['drain_elapsed_ms']:.1f}ms)",
            ]
        )
    if (diag := report.get("diagnosis")) is not None:
        lines.append("")
        if diag["passed_all"]:
            lines.append(
                f"**Diagnosis ({diag.get('mode', mode)})**: All rungs up to `C={diag['max_passed_concurrency']}` passed."
            )
        else:
            lines.append(
                f"**Diagnosis ({diag.get('mode', mode)})**: First breach at `C={diag['first_breach_concurrency']}` ({'; '.join(diag['reasons'])}). Hints: {'; '.join(diag['limiting_resource_hints']) or 'inspect CPU/event-loop profile'}."
            )
    return "\n".join(lines)


def _wait_backend_drain_cluster(
    cluster: WorkerCluster,
    mock_url: str,
    *,
    expected_accounting_mode: str | None = None,
    expected_config_version: str | None = None,
    expected_reset_seqs: dict[str, int] | None = None,
    timeout_sec: float = 45.0,
) -> tuple[
    dict[str, dict[str, Any] | None],
    dict[str, Any],
    dict[str, dict[str, Any] | None],
    float,
    bool,
    list[str],
]:
    """Wait until all workers' logs, ledgers, reservations, HTTP/DB pools, and mock streams converge."""
    t0 = time.monotonic()
    deadline = t0 + timeout_sec
    last_progs: dict[str, dict[str, Any] | None] = {}
    last_mock: dict[str, Any] = {}
    last_tels: dict[str, dict[str, Any] | None] = {}
    roster = cluster.expected_roster()
    last_val_errs: list[str] = []
    sticky_val_errs: list[str] = []
    while True:
        last_progs, p_errs, _ = cluster.progress_all(phase="drain")
        last_mock = harness._http_json(f"{mock_url}/__mock__/stats", timeout=5.0)
        p_val = validate_worker_snapshots(
            expected_workers=roster,
            snapshots_by_worker=last_progs,
            expected_accounting_mode=expected_accounting_mode,
            stage="progress_drain",
        )
        if p_val["reasons"]:
            sticky_val_errs.extend(p_val["reasons"])
        last_val_errs = [
            *(f"progress_drain:worker_error:{wid}({err})" for wid, err in p_errs.items()),
            *p_val["reasons"],
        ]
        if not p_errs and p_val["valid"] and last_mock.get("active_streams") == 0:
            progs_ready = True
            for w in cluster.workers:
                p = last_progs.get(w.worker_id) or {}
                logs_obj = p.get("logs")
                logs_done = isinstance(logs_obj, dict) and logs_obj.get("finished") is True
                ledgers = p.get("ledgers")
                ledgers_done = isinstance(ledgers, list) and all(
                    isinstance(x, dict) and x.get("finished") is True for x in ledgers
                )
                if not (logs_done and p.get("reserved") == 0 and ledgers_done):
                    progs_ready = False
                    break
            if progs_ready:
                last_tels, t_errs, _ = cluster.telemetry_all()
                t_val = validate_worker_snapshots(
                    expected_workers=roster,
                    snapshots_by_worker=last_tels,
                    expected_accounting_mode=expected_accounting_mode,
                    expected_config_version=expected_config_version,
                    expected_reset_seqs=expected_reset_seqs,
                    stage="post_drain",
                    require_config_version=expected_config_version is not None,
                )
                if t_val["reasons"]:
                    sticky_val_errs.extend(t_val["reasons"])
                last_val_errs = [
                    *(f"post_drain:worker_error:{wid}({err})" for wid, err in t_errs.items()),
                    *t_val["reasons"],
                ]
                if not t_errs and t_val["valid"]:
                    tels_ready = True
                    for w in cluster.workers:
                        tel = last_tels.get(w.worker_id) or {}
                        up_acq = (tel.get("upstream_http") or {}).get("acquired")
                        req_in_use = ((tel.get("db_pools") or {}).get("request_pool") or {}).get(
                            "in_use"
                        )
                        qsize = (tel.get("log_queue") or {}).get("qsize")
                        if not (up_acq == 0 and req_in_use == 0 and qsize == 0):
                            tels_ready = False
                            break
                    if tels_ready:
                        return (
                            last_progs,
                            last_mock,
                            last_tels,
                            round(time.monotonic() - t0, 4),
                            False,
                            list(dict.fromkeys(sticky_val_errs)),
                        )
        if time.monotonic() >= deadline:
            if not last_tels:
                last_tels, t_errs, _ = cluster.telemetry_all()
                t_val = validate_worker_snapshots(
                    expected_workers=roster,
                    snapshots_by_worker=last_tels,
                    expected_accounting_mode=expected_accounting_mode,
                    expected_config_version=expected_config_version,
                    expected_reset_seqs=expected_reset_seqs,
                    stage="post_drain",
                    require_config_version=expected_config_version is not None,
                )
                if t_val["reasons"]:
                    sticky_val_errs.extend(t_val["reasons"])
                last_val_errs.extend(
                    [
                        *(f"post_drain:worker_error:{wid}({err})" for wid, err in t_errs.items()),
                        *t_val["reasons"],
                    ]
                )
            return (
                last_progs,
                last_mock,
                last_tels,
                round(time.monotonic() - t0, 4),
                True,
                list(dict.fromkeys([*sticky_val_errs, *last_val_errs])),
            )
        time.sleep(0.05)


def _begin_streaming_trial_audit_cluster(
    db_handle: DatabaseHandle, cluster: WorkerCluster, accounting_mode: str
) -> tuple[dict[tuple[str, ...], tuple[int, int]], int]:
    """Snapshot shared DB billing counters once and reset probes on every worker PID."""
    before, last_id = asyncio.run(_snapshot_streaming_pre_trial_async(db_handle))
    cluster.begin_all(expected_accounting_mode=accounting_mode)
    return before, last_id


def _post_drain_mock_events(
    mock_events_path: Path, mock_url: str, mock_dropped_events: int | None
) -> tuple[list[dict[str, Any]] | None, int | None]:
    """Include attempts completed after the Go client stopped polling the mock."""
    mock_events = (
        json.loads(mock_events_path.read_text(encoding="utf-8"))
        if mock_events_path.is_file()
        else None
    )
    if isinstance(mock_events, list):
        seen_seqs = {
            int(ev["seq"])
            for ev in mock_events
            if isinstance(ev, dict)
            and isinstance(ev.get("seq"), int)
            and not isinstance(ev.get("seq"), bool)
        }
        last_seq = max(seen_seqs, default=0)
        ev_resp = harness._http_json(f"{mock_url}/__mock__/events?after={last_seq}", timeout=10.0)
        if isinstance(ev_resp, dict) and isinstance(ev_resp.get("events"), list):
            for ev in ev_resp["events"]:
                seq = ev.get("seq") if isinstance(ev, dict) else None
                if isinstance(seq, int) and not isinstance(seq, bool):
                    if seq in seen_seqs:
                        continue
                    seen_seqs.add(seq)
                mock_events.append(ev)
            dropped_after = ev_resp.get("dropped_events")
            if isinstance(dropped_after, int) and not isinstance(dropped_after, bool):
                mock_dropped_events = max(mock_dropped_events or 0, dropped_after)
    return mock_events, mock_dropped_events


def _finish_streaming_trial_audit_cluster(
    *,
    db_handle: DatabaseHandle,
    cluster: WorkerCluster,
    mock_url: str,
    last_log_id: int,
    before_counters: dict[tuple[str, ...], tuple[int, int]],
    owners: list[tuple[str, int, str]],
    records_path: Path,
    mock_events_path: Path,
    contract: UsageContract,
    request_probe: str | None,
    window_tel_by_worker: dict[str, dict[str, Any] | None],
    expected_accounting_mode: str,
    expected_config_version: str | None = None,
    expected_reset_seqs: dict[str, int] | None = None,
    window_ms: float | None = None,
    mock_dropped_timings: int | None = None,
    mock_dropped_events: int | None = None,
) -> tuple[dict[str, Any], float, dict[str, dict[str, Any] | None], list[str]]:
    """Drain all workers, read single shared DB snapshot, merge probe samples, and reconcile."""
    progs, mock_stats, post_tels, backend_drain_s, timed_out, drain_val_errs = (
        _wait_backend_drain_cluster(
            cluster,
            mock_url,
            expected_accounting_mode=expected_accounting_mode,
            expected_config_version=expected_config_version,
            expected_reset_seqs=expected_reset_seqs,
        )
    )
    samples_by_worker, sample_errs, _ = cluster.samples_all()
    val_errs: list[str] = [
        *drain_val_errs,
        *(f"worker_samples_error:{wid}({err})" for wid, err in sample_errs.items()),
    ]
    merged_samples, probe_val_errs = merge_worker_probe_samples(
        samples_by_worker,
        expected_workers=cluster.expected_roster(),
        expected_accounting_mode=expected_accounting_mode,
        window_ms=window_ms,
    )
    val_errs.extend(probe_val_errs)

    after_counters, logs, reservations_after = asyncio.run(
        _snapshot_streaming_post_trial_async(db_handle, last_log_id)
    )
    req_rows = (
        json.loads(records_path.read_text(encoding="utf-8")) if records_path.is_file() else None
    )
    mock_events, mock_dropped_events = _post_drain_mock_events(
        mock_events_path, mock_url, mock_dropped_events
    )
    drain_state = build_cluster_drain_state(
        expected_worker_ids=[w.worker_id for w in cluster.workers],
        window_telemetry_by_worker=window_tel_by_worker,
        post_drain_telemetry_by_worker=post_tels,
        progress_by_worker=progs,
        mock_stats=mock_stats,
        reservations_after=reservations_after,
        backend_drain_timed_out=timed_out,
        mock_dropped_timings=mock_dropped_timings,
        mock_dropped_events=mock_dropped_events,
    )
    audit = reconcile_trial(
        requests=req_rows,
        logs=logs,
        samples=merged_samples,
        owners=owners,
        before_counters=before_counters,
        after_counters=after_counters,
        contract=contract,
        request_probe=request_probe,
        upstream=mock_events,
        drain_state=drain_state,
        require_drain_evidence=True,
        require_upstream_evidence=True,
        require_probe_evidence=True,
    )
    return audit, backend_drain_s, post_tels, list(dict.fromkeys(val_errs))


def _wait_backend_drain(
    gw_url: str, mock_url: str, *, timeout_sec: float = 45.0
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], float, bool]:
    """Wait until gateway logs, ledgers, reservations, HTTP/DB pools, and mock streams converge."""
    t0 = time.monotonic()
    deadline = t0 + timeout_sec
    last_progress: dict[str, Any] = {}
    last_mock: dict[str, Any] = {}
    last_tel: dict[str, Any] = {}
    while True:
        last_progress = harness._http_json(f"{gw_url}/__bench__/progress", timeout=10.0)
        last_mock = harness._http_json(f"{mock_url}/__mock__/stats", timeout=5.0)
        logs_obj = last_progress.get("logs")
        logs_done = isinstance(logs_obj, dict) and logs_obj.get("finished") is True
        reserved = last_progress.get("reserved")
        ledgers = last_progress.get("ledgers")
        ledgers_done = isinstance(ledgers, list) and all(
            isinstance(x, dict) and x.get("finished") is True for x in ledgers
        )
        mock_active = last_mock.get("active_streams")
        if logs_done and reserved == 0 and ledgers_done and mock_active == 0:
            last_tel = harness._http_json(f"{gw_url}/__bench__/telemetry", timeout=10.0)
            upstream_acq = (last_tel.get("upstream_http") or {}).get("acquired")
            req_pool_in_use = ((last_tel.get("db_pools") or {}).get("request_pool") or {}).get(
                "in_use"
            )
            log_qsize = (last_tel.get("log_queue") or {}).get("qsize")
            if (
                upstream_acq in (0, None)
                and req_pool_in_use in (0, None)
                and log_qsize in (0, None)
            ):
                return last_progress, last_mock, last_tel, round(time.monotonic() - t0, 4), False
        if time.monotonic() >= deadline:
            if not last_tel:
                last_tel = harness._http_json(f"{gw_url}/__bench__/telemetry", timeout=10.0)
            return last_progress, last_mock, last_tel, round(time.monotonic() - t0, 4), True
        time.sleep(0.05)


async def _fetch_streaming_owners_async(db_handle: DatabaseHandle) -> list[tuple[str, int, str]]:
    import asyncpg

    conn = await asyncpg.connect(
        host=db_handle.host,
        port=db_handle.port,
        user=db_handle.user,
        password=db_handle.password,
        database=db_handle.db_name,
    )
    try:
        rows = await conn.fetch("SELECT user_id, id, project_id FROM api_keys ORDER BY id")
        return [(str(r[0]), int(r[1]), str(r[2])) for r in rows]
    finally:
        await conn.close()


def _fetch_streaming_owners(db_handle: DatabaseHandle) -> list[tuple[str, int, str]]:
    """Load seeded ``(user_id, key_id, project_id)`` tuples in key-file order."""
    return asyncio.run(_fetch_streaming_owners_async(db_handle))


async def _snapshot_streaming_pre_trial_async(
    db_handle: DatabaseHandle,
) -> tuple[dict[tuple[str, ...], tuple[int, int]], int]:
    import asyncpg

    conn = await asyncpg.connect(
        host=db_handle.host,
        port=db_handle.port,
        user=db_handle.user,
        password=db_handle.password,
        database=db_handle.db_name,
    )
    try:
        before = await snapshot_counters(conn, bucketed=True)
        last_id = int(await conn.fetchval("SELECT coalesce(max(id), 0) FROM api_logs"))
        return before, last_id
    finally:
        await conn.close()


def _begin_streaming_trial_audit(
    db_handle: DatabaseHandle, gw_url: str, accounting_mode: str
) -> tuple[dict[tuple[str, ...], tuple[int, int]], int]:
    """Snapshot pre-trial billing counters and reset the gateway per-trial probe."""
    before, last_id = asyncio.run(_snapshot_streaming_pre_trial_async(db_handle))
    begin_resp = harness._http_json(f"{gw_url}/__bench__/begin", method="POST", timeout=10.0)
    if begin_resp.get("mode") != accounting_mode:
        raise RuntimeError(
            f"accounting mode mismatch: expected {accounting_mode!r}, got {begin_resp.get('mode')!r}"
        )
    return before, last_id


async def _snapshot_streaming_post_trial_async(
    db_handle: DatabaseHandle, last_log_id: int
) -> tuple[dict[tuple[str, ...], tuple[int, int]], list[dict[str, Any]], int]:
    import asyncpg

    conn = await asyncpg.connect(
        host=db_handle.host,
        port=db_handle.port,
        user=db_handle.user,
        password=db_handle.password,
        database=db_handle.db_name,
    )
    try:
        after = await snapshot_counters(conn, bucketed=True)
        logs = [
            dict(r)
            for r in await conn.fetch(
                """SELECT request_id, user_id,
                key_id AS col_key_id,
                project_id AS col_project_id,
                metadata->>'api_key_id' AS kid,
                metadata->>'project_id' AS project_id,
                metadata->>'surface' AS surface,
                coalesce(metadata->>'client_request_id', metadata->>'user_agent') AS client,
                status_code, round(cost_usd * 1000000)::bigint AS amount,
                prompt_tokens, completion_tokens,
                coalesce((metadata->>'usage_estimated')::boolean, false) AS estimated,
                prompt IS NOT NULL AS has_content,
                metadata->'spend_charged_days' AS spend_charged_days,
                to_char(timestamp AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS logged_day
                FROM api_logs
                WHERE id > $1""",
                last_log_id,
            )
        ]
        reservations = int(await conn.fetchval("SELECT count(*) FROM spend_reservations"))
        return after, logs, reservations
    finally:
        await conn.close()


def _finish_streaming_trial_audit(
    *,
    db_handle: DatabaseHandle,
    gw_url: str,
    mock_url: str,
    last_log_id: int,
    before_counters: dict[tuple[str, ...], tuple[int, int]],
    owners: list[tuple[str, int, str]],
    records_path: Path,
    mock_events_path: Path,
    contract: UsageContract,
    request_probe: str | None,
    window_tel: dict[str, Any],
    mock_dropped_timings: int | None = None,
    mock_dropped_events: int | None = None,
) -> tuple[dict[str, Any], float, dict[str, Any]]:
    """Drain backend writers, read DB/probe/mock evidence, and reconcile every request."""
    progress, mock_stats, post_tel, backend_drain_s, timed_out = _wait_backend_drain(
        gw_url, mock_url
    )
    samples = harness._http_json(f"{gw_url}/__bench__/samples", timeout=15.0)
    after_counters, logs, reservations_after = asyncio.run(
        _snapshot_streaming_post_trial_async(db_handle, last_log_id)
    )
    req_rows = (
        json.loads(records_path.read_text(encoding="utf-8")) if records_path.is_file() else None
    )
    mock_events, mock_dropped_events = _post_drain_mock_events(
        mock_events_path, mock_url, mock_dropped_events
    )
    drain_state = build_drain_state(
        window_telemetry=window_tel,
        post_drain_telemetry=post_tel,
        progress=progress,
        mock_stats=mock_stats,
        reservations_after=reservations_after,
        backend_drain_timed_out=timed_out,
        mock_dropped_timings=mock_dropped_timings,
        mock_dropped_events=mock_dropped_events,
    )
    audit = reconcile_trial(
        requests=req_rows,
        logs=logs,
        samples=samples,
        owners=owners,
        before_counters=before_counters,
        after_counters=after_counters,
        contract=contract,
        request_probe=request_probe,
        upstream=mock_events,
        drain_state=drain_state,
        require_drain_evidence=True,
        require_upstream_evidence=True,
        require_probe_evidence=True,
    )
    return audit, backend_drain_s, post_tel


def run_from_spec(
    spec: RunSpec,
    allocation: CpuAllocation,
    *,
    legacy_output: Path | None = None,
) -> dict[str, Any]:
    """Execute a validated streaming ``RunSpec`` with isolated resources and unified reporting."""
    exp, dep, traf, data, obs = (
        spec.experiment,
        spec.deployment,
        spec.traffic,
        spec.data,
        spec.observability,
    )
    concurrencies = list(traf.concurrencies)
    soft_fd, hard_fd = harness.raise_nofile_limit(dep.nofile_target)
    max_c = max(concurrencies)
    if soft_fd < max(256, max_c * 2 + 256):
        raise SystemExit(f"RLIMIT_NOFILE soft={soft_fd} hard={hard_fd} too low for C={max_c}")

    num_accounts = data.accounts
    api_key_secret, jwt_secret = secrets.token_hex(24), secrets.token_hex(24)
    common = {
        "frames": traf.frames,
        "frame_interval_ms": traf.frame_interval_ms,
        "ramp_sec": exp.ramp_sec,
        "duration_sec": exp.duration_sec,
        "drain_timeout_sec": exp.drain_timeout_sec,
        "prompt_bytes": traf.prompt_bytes,
    }
    mock_ns = argparse.Namespace(
        ttft_ms=traf.ttft_ms,
        frame_interval_ms=traf.frame_interval_ms,
        frames=traf.frames,
    )
    effective_probe = obs.request_probe or "detail"
    gw_ns = argparse.Namespace(
        store_full_content=data.store_full_content,
        loop=dep.loop,
        http=dep.http,
        disable_gc=dep.disable_gc,
        request_probe=effective_probe,
        request_pool=dep.request_pool,
    )
    load_cpus = allocation.active_roles.get("load", ())
    mock_cpus = allocation.active_roles.get("mock", ())
    gw_cpus = allocation.active_roles.get("gateway", ())
    pg_cpus = allocation.active_roles.get("postgres", ())

    with tempfile.TemporaryDirectory(prefix="hi-stream-bench-") as tmp_str:
        tmpdir = Path(tmp_str)
        engine_info = resolve_go_engine(
            tmpdir,
            engine_bin=dep.engine_bin,
            allow_stale=dep.allow_stale_engine,
        )
        engine_bin = engine_info.binary_path

        with (
            managed_database(
                data.db_mode,
                db_name=data.db_name,
                pg_cpus=pg_cpus,
                block_device=data.block_device,
                shared_cpus=allocation.shared,
            ) as db_handle,
            ResourceScope() as scope,
        ):
            mock_proc, mock_url = harness._start_mock(engine_bin, tmpdir, mock_ns)
            scope.register("mock", mock_proc)
            apply_cpu_affinity(mock_proc.pid, mock_cpus, shared=allocation.shared)

            keys_file = tmpdir / "keys.txt"
            asyncio.run(
                harness._seed_db(
                    db_name=db_handle.db_name,
                    mock_url=mock_url,
                    num_accounts=num_accounts,
                    api_key_secret=api_key_secret,
                    jwt_secret=jwt_secret,
                    keys_path=keys_file,
                    price_per_million=data.price_per_million,
                    stream_usage=True,
                    single_project=data.single_project,
                    accounting_mode=data.accounting_mode,
                    db_host=db_handle.host,
                    db_port=db_handle.port,
                    db_user=db_handle.user,
                    db_password=db_handle.password,
                )
            )
            owners = _fetch_streaming_owners(db_handle)
            contract = UsageContract.standard_synthetic(
                frames=traf.frames,
                price_per_million=data.price_per_million,
                store_full_content=data.store_full_content,
                prompt_bytes=traf.prompt_bytes,
                frame_interval_ms=traf.frame_interval_ms,
                padding_style="streaming",
                protocol=traf.protocol,
                input_profile=traf.input_profile,
                expected_surface=expected_log_surface(traf.protocol),
            )

            direct_proto = direct_calibration_protocol(traf.protocol)
            gw_payload_tmpl: Path | None = None
            direct_payload_tmpl: Path | None = None
            if traf.input_profile != "custom":
                gw_payload_tmpl = tmpdir / f"payload_{traf.protocol}_{traf.input_profile}.json"
                input_profile_metrics = write_payload_template(
                    gw_payload_tmpl,
                    protocol=traf.protocol,
                    model=harness.BENCH_MODEL_ID,
                    input_profile=traf.input_profile,
                    stream=True,
                    frames=traf.frames,
                    prompt_bytes=traf.prompt_bytes,
                ).to_dict()
                direct_payload_tmpl = (
                    tmpdir / f"payload_direct_{direct_proto}_{traf.input_profile}.json"
                )
                write_payload_template(
                    direct_payload_tmpl,
                    protocol=direct_proto,
                    model=harness.BENCH_UPSTREAM_MODEL,
                    input_profile=traf.input_profile,
                    stream=True,
                    frames=traf.frames,
                    prompt_bytes=traf.prompt_bytes,
                )
            else:
                input_profile_metrics = measure_input_profile(
                    "custom",
                    protocol=traf.protocol,
                    model=harness.BENCH_MODEL_ID,
                    stream=True,
                    frames=traf.frames,
                    prompt_bytes=traf.prompt_bytes,
                ).to_dict()

            direct = None
            if not traf.skip_direct:
                direct = _run_load(
                    engine_bin,
                    mock_url,
                    mock_url,
                    harness.BENCH_UPSTREAM_MODEL,
                    load_cpus=load_cpus,
                    shared_cpus=allocation.shared,
                    concurrency=max_c,
                    protocol=direct_proto,
                    payload_template=direct_payload_tmpl,
                    **common,
                )
                if isinstance(direct, dict):
                    direct["direct_calibration_protocol"] = direct_proto
                _wait_idle(mock_url)

            use_cluster = dep.workers > 1 or dep.topology == "ports"
            if use_cluster:
                cluster = WorkerCluster.start(
                    tmpdir=tmpdir,
                    db_name=db_handle.db_name,
                    api_key_secret=api_key_secret,
                    jwt_secret=jwt_secret,
                    gw_args=gw_ns,
                    worker_count=dep.workers,
                    gw_cpus=gw_cpus,
                    shared_cpus=allocation.shared,
                    expected_accounting_mode=data.accounting_mode,
                    config_version=spec.routing.config_version,
                    scope=scope,
                    db_host=db_handle.host,
                    db_port=db_handle.port,
                    db_user=db_handle.user,
                    db_password=db_handle.password,
                )
                gw_proc = cluster.workers[0].proc
                gw_url = cluster.workers[0].url
                gw_rt = cluster.workers[0].runtime
                print(
                    f"[bench] cluster ready: W={len(cluster.workers)} topology={dep.topology} "
                    f"pids={cluster.pids_by_worker} accounting={data.accounting_mode} "
                    f"(loop={gw_rt.get('event_loop_class')}, gc={gw_rt.get('gc_enabled')})",
                    file=sys.stderr,
                )
            else:
                cluster = None
                gw_proc, gw_url, gw_rt = harness._start_gateway(
                    tmpdir,
                    db_handle.db_name,
                    api_key_secret,
                    jwt_secret,
                    gw_ns,
                    db_host=db_handle.host,
                    db_port=db_handle.port,
                    db_user=db_handle.user,
                    db_password=db_handle.password,
                )
                scope.register("gateway", gw_proc)
                apply_cpu_affinity(gw_proc.pid, gw_cpus, shared=allocation.shared)
                print(
                    f"[bench] gateway ready at {gw_url} (loop={gw_rt.get('event_loop_class')}, gc={gw_rt.get('gc_enabled')})",
                    file=sys.stderr,
                )
            target_arg: str | list[str] = (
                cluster.urls
                if (cluster is not None and len(cluster.urls) > 1)
                else (cluster.urls[0] if cluster is not None else gw_url)
            )
            _run_load(
                engine_bin,
                target_arg,
                mock_url,
                harness.BENCH_MODEL_ID,
                load_cpus=load_cpus,
                shared_cpus=allocation.shared,
                keys_file=keys_file,
                prefix="warm",
                concurrency=max(4, dep.workers * 2),
                frames=20,
                frame_interval_ms=10.0,
                ramp_sec=0,
                duration_sec=2.0,
                drain_timeout_sec=10.0,
                prompt_bytes=traf.prompt_bytes,
                protocol=traf.protocol,
                payload_template=gw_payload_tmpl,
            )
            if cluster is not None:
                _require_idle_cluster_or_record(
                    mock_url, cluster, stage="warmup", output_dir=obs.output_dir, timeout_sec=15.0
                )
                idle_rss_by_worker = cluster.sample_idle_rss_all()
                valid_idles = [
                    v for v in idle_rss_by_worker.values() if isinstance(v, (int, float))
                ]
                warmup_idle_rss_mb = (
                    round(sum(valid_idles), 2) if len(valid_idles) == len(cluster.workers) else None
                )
            else:
                _require_idle_or_record(
                    mock_url, gw_url, stage="warmup", output_dir=obs.output_dir, timeout_sec=15.0
                )
                warmup_idle_rss_mb = sample_idle_rss_mb(gw_proc.pid)
                idle_rss_by_worker = {"w0": warmup_idle_rss_mb}

            run_tag = secrets.token_hex(3)
            rungs: list[dict[str, Any]] = []
            unified_trials: list[dict[str, Any]] = []
            timelines: dict[str, list[dict[str, Any]]] = {}
            for conc in concurrencies:
                trials: list[dict[str, Any]] = []
                for rep in range(exp.repeats):
                    tag = f" [{rep + 1}/{exp.repeats}]" if exp.repeats > 1 else ""
                    trial_id = f"c{conc}-r{rep + 1}"
                    trial_prefix = f"s{run_tag}-c{conc}-r{rep + 1}"
                    records_path = tmpdir / f"{trial_prefix}-records.json"
                    mock_events_path = tmpdir / f"{trial_prefix}-mock-events.json"

                    if cluster is not None:
                        _require_idle_cluster_or_record(
                            mock_url,
                            cluster,
                            stage=f"pre_c{conc}_r{rep + 1}",
                            output_dir=obs.output_dir,
                            timeout_sec=15.0,
                        )
                        before_counters, last_log_id = _begin_streaming_trial_audit_cluster(
                            db_handle, cluster, data.accounting_mode
                        )
                        poller = MultiRssPoller(
                            cluster.pids_by_worker, interval_sec=obs.sample_interval_sec
                        )
                        poller.start()
                        q_poller = _ClusterQueueDepthPoller(
                            cluster,
                            interval_sec=obs.sample_interval_sec,
                            expected_accounting_mode=data.accounting_mode,
                        )
                        q_poller.start()
                        tel_flag_kwargs: dict[str, Any] = (
                            {"telemetry_url": cluster.urls[0]}
                            if len(cluster.urls) == 1
                            else {"telemetry_urls": cluster.urls}
                        )
                        ld = _run_load(
                            engine_bin,
                            target_arg,
                            mock_url,
                            harness.BENCH_MODEL_ID,
                            load_cpus=load_cpus,
                            shared_cpus=allocation.shared,
                            keys_file=keys_file,
                            prefix=trial_prefix,
                            records_file=records_path,
                            mock_events_file=mock_events_path,
                            concurrency=conc,
                            protocol=traf.protocol,
                            payload_template=gw_payload_tmpl,
                            **tel_flag_kwargs,
                            **common,
                        )
                        rss_by_worker, rss_series_by_worker = poller.stop(
                            win_start=exp.ramp_sec, win_end=exp.ramp_sec + exp.duration_sec
                        )
                        sync_rss_snaps = poller.synchronized_snapshots()
                        queue_samples, queue_series_by_worker = q_poller.stop(
                            win_start=exp.ramp_sec, win_end=exp.ramp_sec + exp.duration_sec
                        )
                        sync_q_snaps = q_poller.synchronized_snapshots()
                        reset_tel_by_worker = ld.pop("reset_telemetry_by_worker", None)
                        tel_single = ld.pop("window_telemetry", None)
                        tel_by_worker_raw = ld.pop("window_telemetry_by_worker", None)
                        post_tel_single = ld.pop("post_drain_telemetry", None)
                        _ = ld.pop("post_drain_telemetry_by_worker", None)
                        load_timeline = ld.pop("timeline", None) or []

                        stage_val_errs: list[str] = list(q_poller.validation_errors())
                        expected_reset_seqs: dict[str, int] = {}
                        if isinstance(reset_tel_by_worker, dict) and reset_tel_by_worker:
                            reset_val = validate_worker_snapshots(
                                expected_workers=cluster.expected_roster(),
                                snapshots_by_worker=reset_tel_by_worker,
                                expected_accounting_mode=data.accounting_mode,
                                expected_config_version=spec.routing.config_version,
                                stage="reset",
                                require_config_version=True,
                            )
                            stage_val_errs.extend(reset_val["reasons"])
                            for w in cluster.workers:
                                r = reset_tel_by_worker.get(w.worker_id)
                                seq_val = (
                                    r["worker"].get("reset_seq")
                                    if isinstance(r, dict) and isinstance(r.get("worker"), dict)
                                    else None
                                )
                                if isinstance(seq_val, int) and not isinstance(seq_val, bool):
                                    expected_reset_seqs[w.worker_id] = seq_val
                                else:
                                    stage_val_errs.append(
                                        f"reset:missing_worker_reset_seq:{w.worker_id}"
                                    )
                        else:
                            stage_val_errs.append("reset:missing_reset_telemetry_by_worker")

                        win_tels: dict[str, dict[str, Any] | None] = {}
                        if isinstance(tel_by_worker_raw, dict) and tel_by_worker_raw:
                            for w in cluster.workers:
                                v = tel_by_worker_raw.get(w.worker_id)
                                win_tels[w.worker_id] = v if isinstance(v, dict) else None
                        elif len(cluster.workers) == 1 and isinstance(tel_single, dict):
                            win_tels["w0"] = tel_single
                        else:
                            ld["valid_run"] = False
                            invalid = list(ld.get("invalid_reasons") or [])
                            if not any(r.startswith("telemetry_snapshot_") for r in invalid):
                                invalid.append("telemetry_snapshot_missing")
                            ld["invalid_reasons"] = invalid
                            fallback_tels, _, _ = cluster.telemetry_all()
                            win_tels = fallback_tels

                        snap_val = validate_worker_snapshots(
                            expected_workers=cluster.expected_roster(),
                            snapshots_by_worker=win_tels,
                            expected_accounting_mode=data.accounting_mode,
                            expected_config_version=spec.routing.config_version,
                            expected_reset_seqs=expected_reset_seqs,
                            stage="window",
                            require_config_version=True,
                        )
                        valid_win_tels = {k: v for k, v in win_tels.items() if isinstance(v, dict)}
                        agg_win = aggregate_worker_telemetry(
                            per_worker_telemetry=valid_win_tels,
                            per_worker_rss=rss_by_worker,
                            per_worker_rss_timelines=rss_series_by_worker,
                            per_worker_queue_timelines=queue_series_by_worker,
                            synchronized_rss_snapshots=sync_rss_snaps,
                            synchronized_queue_snapshots=sync_q_snaps,
                            expected_worker_ids=[w.worker_id for w in cluster.workers],
                            per_worker_warmup_idle_rss=idle_rss_by_worker,
                            win_start=exp.ramp_sec,
                            win_end=exp.ramp_sec + exp.duration_sec,
                        )
                        tel = (
                            valid_win_tels["w0"]
                            if len(cluster.workers) == 1 and "w0" in valid_win_tels
                            else agg_win["combined_telemetry"]
                        )
                        rss = (
                            rss_by_worker["w0"]
                            if len(cluster.workers) == 1 and "w0" in rss_by_worker
                            else agg_win["cluster_rss"]
                        )

                        audit_res, backend_drain_s, final_post_tels, probe_val_errs = (
                            _finish_streaming_trial_audit_cluster(
                                db_handle=db_handle,
                                cluster=cluster,
                                mock_url=mock_url,
                                last_log_id=last_log_id,
                                before_counters=before_counters,
                                owners=owners,
                                records_path=records_path,
                                mock_events_path=mock_events_path,
                                contract=contract,
                                request_probe=effective_probe,
                                window_tel_by_worker=win_tels,
                                expected_accounting_mode=data.accounting_mode,
                                expected_config_version=spec.routing.config_version,
                                expected_reset_seqs=expected_reset_seqs,
                                window_ms=exp.duration_sec * 1000.0,
                                mock_dropped_timings=ld.get("mock_dropped_timings"),
                                mock_dropped_events=ld.get("mock_dropped_events"),
                            )
                        )
                        all_stage_errs = list(dict.fromkeys([*stage_val_errs, *probe_val_errs]))
                        valid_post_tels = {
                            k: v for k, v in final_post_tels.items() if isinstance(v, dict)
                        }
                        agg_post = (
                            aggregate_worker_telemetry(
                                per_worker_telemetry=valid_post_tels,
                                expected_worker_ids=[w.worker_id for w in cluster.workers],
                            )["combined_telemetry"]
                            if valid_post_tels
                            else (post_tel_single if isinstance(post_tel_single, dict) else None)
                        )
                        if not snap_val["valid"] or all_stage_errs:
                            ld["valid_run"] = False
                            ld["invalid_reasons"] = list(
                                dict.fromkeys(
                                    [
                                        *(ld.get("invalid_reasons") or []),
                                        *snap_val["reasons"],
                                        *all_stage_errs,
                                    ]
                                )
                            )
                        trials.append(
                            {
                                "load": ld,
                                "telemetry": tel,
                                "post_drain_telemetry": agg_post,
                                "rss": rss,
                                "audit": audit_res,
                                "workers_telemetry": valid_win_tels,
                                "workers_rss": rss_by_worker,
                            }
                        )
                        unified_trials.append(
                            build_streaming_trial_record(
                                trial_id=trial_id,
                                repeat_index=rep + 1,
                                load=ld,
                                telemetry=tel,
                                rss=rss,
                                warmup_idle_rss_mb=warmup_idle_rss_mb,
                                worker_pid=cluster.workers[0].pid,
                                check_mode=exp.check_mode,
                                configured_window_s=exp.duration_sec,
                                window_tolerance_pct=exp.window_tolerance_pct,
                                audit=audit_res,
                                request_probe=effective_probe,
                                network_drain_s=ld.get("actual_drain_sec"),
                                backend_drain_s=backend_drain_s,
                                post_drain_telemetry=agg_post,
                                queue_depth_samples=queue_samples,
                                workers_telemetry=win_tels,
                                workers_rss=rss_by_worker,
                                workers_rss_timelines=rss_series_by_worker,
                                workers_queue_timelines=queue_series_by_worker,
                                workers_warmup_idle_rss=idle_rss_by_worker,
                                expected_workers=cluster.expected_roster(),
                                expected_accounting_mode=data.accounting_mode,
                                expected_config_version=spec.routing.config_version,
                                per_worker_load=ld.get("per_worker"),
                                worker_validation_errors=all_stage_errs,
                                telemetry_barrier_skew_ms=ld.get("telemetry_barrier_skew_ms"),
                                win_start=exp.ramp_sec,
                                win_end=exp.ramp_sec + exp.duration_sec,
                                synchronized_rss_snapshots=sync_rss_snaps,
                                synchronized_queue_snapshots=sync_q_snaps,
                                expected_reset_seqs=expected_reset_seqs,
                                post_drain_workers_telemetry=final_post_tels,
                            )
                        )
                        t_rows = [{"stage": "rss", **pt} for pt in poller.timeline()]
                        t_rows.extend({"stage": "load", **pt} for pt in load_timeline)
                        timelines[trial_id] = t_rows
                    else:
                        _require_idle_or_record(
                            mock_url,
                            gw_url,
                            stage=f"pre_c{conc}_r{rep + 1}",
                            output_dir=obs.output_dir,
                            timeout_sec=15.0,
                        )
                        before_counters, last_log_id = _begin_streaming_trial_audit(
                            db_handle, gw_url, data.accounting_mode
                        )
                        s_poller = harness._RssPoller(
                            gw_proc.pid, interval_sec=obs.sample_interval_sec
                        )
                        s_poller.start()
                        sq_poller = _QueueDepthPoller(gw_url, interval_sec=1.0)
                        sq_poller.start()
                        ld = _run_load(
                            engine_bin,
                            gw_url,
                            mock_url,
                            harness.BENCH_MODEL_ID,
                            load_cpus=load_cpus,
                            shared_cpus=allocation.shared,
                            keys_file=keys_file,
                            prefix=trial_prefix,
                            records_file=records_path,
                            mock_events_file=mock_events_path,
                            concurrency=conc,
                            telemetry_url=gw_url,
                            protocol=traf.protocol,
                            payload_template=gw_payload_tmpl,
                            **common,
                        )
                        rss = s_poller.stop(
                            win_start=exp.ramp_sec, win_end=exp.ramp_sec + exp.duration_sec
                        )
                        queue_samples = sq_poller.stop(
                            win_start=exp.ramp_sec, win_end=exp.ramp_sec + exp.duration_sec
                        )
                        tel = ld.pop("window_telemetry", None)
                        post_tel = ld.pop("post_drain_telemetry", None)
                        ld.pop("window_telemetry_by_worker", None)
                        ld.pop("post_drain_telemetry_by_worker", None)
                        load_timeline = ld.pop("timeline", None) or []
                        if not isinstance(tel, dict):
                            ld["valid_run"] = False
                            invalid = list(ld.get("invalid_reasons") or [])
                            if not any(r.startswith("telemetry_snapshot_") for r in invalid):
                                invalid.append("telemetry_snapshot_missing")
                            ld["invalid_reasons"] = invalid
                            tel = harness._http_json(f"{gw_url}/__bench__/telemetry")
                        audit_res, backend_drain_s, final_post_tel = _finish_streaming_trial_audit(
                            db_handle=db_handle,
                            gw_url=gw_url,
                            mock_url=mock_url,
                            last_log_id=last_log_id,
                            before_counters=before_counters,
                            owners=owners,
                            records_path=records_path,
                            mock_events_path=mock_events_path,
                            contract=contract,
                            request_probe=effective_probe,
                            window_tel=tel,
                            mock_dropped_timings=ld.get("mock_dropped_timings"),
                            mock_dropped_events=ld.get("mock_dropped_events"),
                        )
                        trials.append(
                            {
                                "load": ld,
                                "telemetry": tel,
                                "post_drain_telemetry": final_post_tel or post_tel,
                                "rss": rss,
                                "audit": audit_res,
                            }
                        )
                        unified_trials.append(
                            build_streaming_trial_record(
                                trial_id=trial_id,
                                repeat_index=rep + 1,
                                load=ld,
                                telemetry=tel,
                                rss=rss,
                                warmup_idle_rss_mb=warmup_idle_rss_mb,
                                worker_pid=gw_proc.pid,
                                check_mode=exp.check_mode,
                                configured_window_s=exp.duration_sec,
                                window_tolerance_pct=exp.window_tolerance_pct,
                                audit=audit_res,
                                request_probe=effective_probe,
                                network_drain_s=ld.get("actual_drain_sec"),
                                backend_drain_s=backend_drain_s,
                                post_drain_telemetry=final_post_tel or post_tel,
                                queue_depth_samples=queue_samples,
                            )
                        )
                        t_rows = [{"stage": "rss", **pt} for pt in s_poller.timeline()]
                        t_rows.extend({"stage": "load", **pt} for pt in load_timeline)
                        timelines[trial_id] = t_rows
                    cpu_raw = (tel.get("rusage") or {}).get("cpu_percent")
                    cpu_disp = (
                        f"{float(cpu_raw):.1f}%"
                        if isinstance(cpu_raw, (int, float)) and not isinstance(cpu_raw, bool)
                        else "n/a"
                    )
                    ttft_raw = (ld.get("added_ttft_ms") or {}).get("p99")
                    ttft_disp = (
                        f"{float(ttft_raw):.2f}ms"
                        if isinstance(ttft_raw, (int, float)) and not isinstance(ttft_raw, bool)
                        else "n/a"
                    )
                    print(
                        f"[bench] C={conc}{tag} (W={dep.workers}): done={ld['streams_completed']}/{ld['requests_started']}, fps={ld['delivered_frames_per_sec']:.1f}, ttft_p99={ttft_disp}, cpu={cpu_disp}, err={ld['error_count']}, valid={ld['valid_run']}, accounted={audit_res['accounted']}",
                        file=sys.stderr,
                    )
                rungs.append(_aggregate_trials(trials, mode=exp.check_mode))

            disc = None
            if not traf.skip_disconnect:
                if cluster is not None:
                    _wait_idle_cluster(mock_url, cluster)
                else:
                    _wait_idle(mock_url, gw_url)
                disc_count = max(16, dep.workers * 4)
                disc_frames = max(traf.frames, 200)
                disc_payload_tmpl: Path | None = None
                if traf.input_profile != "custom":
                    disc_payload_tmpl = (
                        tmpdir / f"payload_disc_{traf.protocol}_{traf.input_profile}.json"
                    )
                    write_payload_template(
                        disc_payload_tmpl,
                        protocol=traf.protocol,
                        model=harness.BENCH_MODEL_ID,
                        input_profile=traf.input_profile,
                        stream=True,
                        frames=disc_frames,
                        prompt_bytes=traf.prompt_bytes,
                    )
                disc = _run_load(
                    engine_bin,
                    target_arg,
                    mock_url,
                    harness.BENCH_MODEL_ID,
                    load_cpus=load_cpus,
                    shared_cpus=allocation.shared,
                    keys_file=keys_file,
                    concurrency=disc_count,
                    frames=disc_frames,
                    frame_interval_ms=traf.frame_interval_ms,
                    ramp_sec=0,
                    duration_sec=5.0,
                    prompt_bytes=traf.prompt_bytes,
                    protocol=traf.protocol,
                    payload_template=disc_payload_tmpl,
                    disconnect_count=disc_count,
                )
                if (
                    cluster is not None
                    and isinstance(disc, dict)
                    and isinstance(disc.get("reacquire_checks"), list)
                ):
                    for rc in disc["reacquire_checks"]:
                        widx = rc.get("worker_index")
                        if isinstance(widx, int) and 0 <= widx < len(cluster.workers):
                            rc["worker_id"] = cluster.workers[widx].worker_id
                            rc["worker_pid"] = cluster.workers[widx].pid

            try:
                commit = subprocess.check_output(
                    ["git", "rev-parse", "--short", "HEAD"], cwd=str(harness.REPO_ROOT), text=True
                ).strip()
            except subprocess.SubprocessError:
                commit = "unknown"
            workers_roster = cluster.expected_roster() if cluster is not None else None
            report = {
                "meta": {
                    "git_commit": commit,
                    "platform": platform.platform(),
                    "python_version": platform.python_version(),
                    "cpu_count": os.cpu_count() or 1,
                    "rlimit_nofile": {"soft": soft_fd, "hard": hard_fd},
                    "db_name": db_handle.db_name,
                    "db_mode": db_handle.mode,
                    "engine": engine_info.to_sanitized_dict(),
                    "warmup_idle_rss_mb": warmup_idle_rss_mb,
                    "runtime": gw_rt,
                    "workers": workers_roster,
                    "config": {
                        "mode": exp.check_mode,
                        "concurrencies": concurrencies,
                        "ttft_ms": traf.ttft_ms,
                        "frame_interval_ms": traf.frame_interval_ms,
                        "frames": traf.frames,
                        "ramp_sec": exp.ramp_sec,
                        "duration_sec": exp.duration_sec,
                        "drain_timeout_sec": exp.drain_timeout_sec,
                        "repeats": exp.repeats,
                        "accounts": num_accounts,
                        "prompt_bytes": traf.prompt_bytes,
                        "loop": dep.loop,
                        "http": dep.http,
                        "disable_gc": dep.disable_gc,
                        "db_name": db_handle.db_name,
                        "db_mode": db_handle.mode,
                        "accounting_mode": data.accounting_mode,
                        "store_full_content": data.store_full_content,
                        "skip_direct": traf.skip_direct,
                        "skip_disconnect": traf.skip_disconnect,
                        "router": spec.routing.router,
                        "workers": dep.workers,
                        "topology": dep.topology,
                    },
                },
                "direct_baseline": direct,
                "rungs": rungs,
                "disconnect_check": disc,
                "diagnosis": diagnose_first_bottleneck(rungs, mode=exp.check_mode),
            }
            if obs.output_dir is not None:
                obs_avgs = [
                    float((t.get("streaming") or {}).get("request_bytes_avg") or 0.0)
                    for t in unified_trials
                    if isinstance((t.get("streaming") or {}).get("request_bytes_avg"), (int, float))
                    and float(t["streaming"]["request_bytes_avg"]) > 0
                ]
                obs_maxes = [
                    int(t["streaming"]["request_bytes_max"])
                    for t in unified_trials
                    if isinstance((t.get("streaming") or {}).get("request_bytes_max"), int)
                    and int(t["streaming"]["request_bytes_max"]) > 0
                ]
                final_profile_metrics = dict(input_profile_metrics)
                if obs_avgs:
                    final_profile_metrics["observed_request_bytes_avg"] = round(
                        sum(obs_avgs) / len(obs_avgs), 3
                    )
                    final_profile_metrics["observed_request_bytes_max"] = (
                        max(obs_maxes) if obs_maxes else None
                    )
                manifest = build_manifest(
                    spec=spec,
                    allocation=allocation,
                    engine=engine_info,
                    database=db_handle,
                    runtime={
                        **dict(gw_rt),
                        "protocol": traf.protocol,
                        "direct_calibration_protocol": direct_proto,
                        "input_profile_metrics": final_profile_metrics,
                    },
                    calibration=direct,
                    disconnect_check=disc,
                    workers_roster=workers_roster,
                    rlimit_nofile=(soft_fd, hard_fd),
                )
                write_run_bundle(
                    obs.output_dir,
                    manifest,
                    unified_trials,
                    timelines=timelines,
                )
                (obs.output_dir / "legacy_streaming_report.json").write_text(
                    json.dumps(report, indent=2) + "\n", encoding="utf-8"
                )
            if legacy_output is not None:
                legacy_output.parent.mkdir(parents=True, exist_ok=True)
                legacy_output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
            print(format_markdown_report(report))
            return report


def main() -> None:
    """Orchestrate the end-to-end streaming capacity benchmark."""
    p = argparse.ArgumentParser(
        description="Issue #2118 Phase 1 single-worker streaming capacity benchmark"
    )
    p.add_argument("--mode", choices=("regression", "acceptance"), default="regression")
    p.add_argument("--concurrencies", default="64,96,128,192,256")
    p.add_argument("--ttft-ms", type=float, default=200.0)
    p.add_argument("--frame-interval-ms", type=float, default=25.0)
    p.add_argument("--frames", type=int, default=400)
    p.add_argument("--ramp-sec", type=float, default=15.0)
    p.add_argument("--duration-sec", type=float, default=60.0)
    p.add_argument("--drain-timeout-sec", type=float, default=0.0)
    p.add_argument("--repeats", type=int, default=1)
    p.add_argument("--accounts", type=int, default=None)
    p.add_argument("--prompt-bytes", type=int, default=256)
    p.add_argument("--loop", choices=("uvloop", "asyncio", "auto"), default="uvloop")
    p.add_argument("--http", choices=("httptools", "h11", "auto"), default="httptools")
    p.add_argument("--disable-gc", action="store_true")
    p.add_argument("--db-name", default=None)
    p.add_argument(
        "--db-mode",
        choices=("shared-local", "private-tmpfs", "private-disk"),
        default="shared-local",
    )
    p.add_argument("--cpu-plan", type=Path, default=None)
    p.add_argument("--engine-bin", type=Path, default=None)
    p.add_argument("--allow-stale-engine", action="store_true")
    p.add_argument("--store-full-content", action="store_true")
    p.add_argument("--request-probe", choices=("detail", "light", "no-log"), default="detail")
    p.add_argument("--skip-direct", action="store_true")
    p.add_argument("--skip-disconnect", action="store_true")
    p.add_argument("--output", type=Path)
    p.add_argument(
        "--report-dir",
        type=Path,
        default=None,
        help="Optional directory to also emit the unified versioned report bundle",
    )
    args = p.parse_args()

    concurrencies = [int(x.strip()) for x in args.concurrencies.split(",") if x.strip()]
    if not concurrencies or any(c <= 0 for c in concurrencies) or args.repeats < 1:
        raise SystemExit("--concurrencies must be positive ints and --repeats >= 1")
    effective_accounts = (
        args.accounts if args.accounts is not None else max(512, (max(concurrencies) // 2) + 32)
    )
    try:
        cpu_plan = (
            load_cpu_plan(args.cpu_plan) if args.cpu_plan is not None else auto_shared_cpu_plan()
        )
        resolved_engine_bin = (
            args.engine_bin.expanduser().resolve() if args.engine_bin is not None else None
        )
        spec = RunSpec(
            experiment=ExperimentSpec(
                scenario="streaming",
                check_mode=args.mode,
                repeats=args.repeats,
                ramp_sec=args.ramp_sec,
                duration_sec=args.duration_sec,
                drain_timeout_sec=args.drain_timeout_sec,
            ),
            deployment=DeploymentSpec(
                workers=1,
                topology="single",
                cpu_plan=cpu_plan,
                loop=args.loop,
                http=args.http,
                disable_gc=args.disable_gc,
                engine_bin=resolved_engine_bin,
                allow_stale_engine=args.allow_stale_engine,
            ),
            traffic=TrafficSpec(
                concurrencies=tuple(concurrencies),
                prompt_bytes=args.prompt_bytes,
                frames=args.frames,
                ttft_ms=args.ttft_ms,
                frame_interval_ms=args.frame_interval_ms,
                skip_direct=args.skip_direct,
                skip_disconnect=args.skip_disconnect,
            ),
            data=DataSpec(
                db_mode=args.db_mode,
                db_name=args.db_name,
                store_full_content=args.store_full_content,
                accounts=effective_accounts,
                price_per_million="1",
            ),
            routing=RoutingSpec(router="fixed"),
            observability=ObservabilitySpec(
                request_probe=args.request_probe, output_dir=args.report_dir
            ),
        )
        allocation = validate_run_spec(spec)
    except ConfigError as exc:
        raise SystemExit(str(exc)) from exc

    run_from_spec(spec, allocation, legacy_output=args.output)


if __name__ == "__main__":
    main()
