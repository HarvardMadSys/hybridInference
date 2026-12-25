"""Process lifecycle management, Go engine resolution/verification, CPU pinning, and RSS metrics."""

from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import statistics
import subprocess
import threading
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from benchmark.common import harness
from benchmark.common.config import ConfigError

if TYPE_CHECKING:
    from collections.abc import Sequence


@dataclass(frozen=True)
class EngineInfo:
    """Provenance metadata for the Go benchmark engine binary."""

    mode: str  # "source" | "prebuilt"
    binary_path: Path
    binary_sha256: str
    build_version: str
    built_source_sha256: str
    built_git_commit: str
    current_source_sha256: str
    current_git_commit: str
    source_matches: bool
    go_version: str
    goos: str
    goarch: str

    def to_sanitized_dict(self) -> dict[str, Any]:
        """Return manifest-safe engine metadata without host directory paths."""
        return {
            "mode": self.mode,
            "binary_name": self.binary_path.name,
            "binary_sha256": self.binary_sha256,
            "build_version": self.build_version,
            "built_source_sha256": self.built_source_sha256,
            "built_git_commit": self.built_git_commit,
            "current_source_sha256": self.current_source_sha256,
            "current_git_commit": self.current_git_commit,
            "source_matches": self.source_matches,
            "go_version": self.go_version,
            "goos": self.goos,
            "goarch": self.goarch,
        }


def file_sha256(path: Path) -> str:
    """Compute the SHA-256 hex digest of a file."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def current_git_info(repo_root: Path = harness.REPO_ROOT) -> dict[str, Any]:
    """Read current git commit SHA, dirty state, and diff-stat digest."""
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], cwd=str(repo_root), text=True
        ).strip()
        full_sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=str(repo_root), text=True
        ).strip()
        status = subprocess.check_output(
            ["git", "status", "--porcelain"], cwd=str(repo_root), text=True
        )
        dirty = bool(status.strip())
        diff_digest = hashlib.sha256(status.encode("utf-8")).hexdigest()[:16] if dirty else None
        return {
            "commit": commit,
            "full_sha": full_sha,
            "dirty": dirty,
            "dirty_status_sha256": diff_digest,
        }
    except (OSError, subprocess.SubprocessError):
        return {
            "commit": "unknown",
            "full_sha": "unknown",
            "dirty": False,
            "dirty_status_sha256": None,
        }


def engine_ldflags(
    *,
    engine_src: Path = harness.GO_ENGINE_SRC,
    repo_root: Path = harness.REPO_ROOT,
) -> tuple[str, str, str, str]:
    """Compute Go ``-ldflags`` and provenance fields for compiling ``engine.go``."""
    src_sha = file_sha256(engine_src)
    git = current_git_info(repo_root)
    git_commit = f"{git['commit']}{'-dirty' if git['dirty'] else ''}"
    build_ver = f"{git_commit}+{src_sha[:12]}"
    ldflags = (
        f"-X main.engineBuildVersion={build_ver} "
        f"-X main.engineSourceSHA256={src_sha} "
        f"-X main.engineGitCommit={git_commit}"
    )
    return ldflags, build_ver, src_sha, git_commit


def probe_engine_version(binary: Path) -> dict[str, str]:
    """Run ``<engine> version`` and parse its JSON metadata."""
    resolved = binary.expanduser().resolve()
    try:
        proc = subprocess.run(
            [str(resolved), "version"],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ConfigError(f"failed to execute Go engine binary {resolved}: {exc}") from exc
    if proc.returncode != 0:
        raise ConfigError(
            f"Go engine binary {resolved.name} does not support 'version' subcommand "
            f"(exit={proc.returncode}, stderr={proc.stderr.strip()!r}); rebuild from current engine.go"
        )
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"Go engine {resolved.name} returned invalid version JSON: {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise ConfigError(f"Go engine {resolved.name} returned non-object version metadata")
    return {str(k): str(v) for k, v in data.items()}


def resolve_go_engine(
    dst_dir: Path,
    *,
    engine_bin: Path | None = None,
    allow_stale: bool = False,
    engine_src: Path = harness.GO_ENGINE_SRC,
    repo_root: Path = harness.REPO_ROOT,
) -> EngineInfo:
    """Resolve the Go benchmark engine by compiling from source or verifying a prebuilt binary.

    Defaults to compiling from ``engine.go`` with embedded provenance ldflags.
    When an explicit prebuilt binary is provided (via ``engine_bin`` or env
    ``BENCH_ENGINE_BIN``), resolves it to an absolute path and verifies its
    ``version`` metadata against the current ``engine.go`` SHA-256 to prevent
    accidentally running a stale binary or losing relative path prefixes.
    """
    env_bin = os.environ.get("BENCH_ENGINE_BIN")
    raw_bin = engine_bin or (Path(env_bin) if env_bin else None)
    _, _, cur_src_sha, cur_git_commit = engine_ldflags(engine_src=engine_src, repo_root=repo_root)

    if raw_bin is None:
        binary = harness.compile_go_engine(dst_dir).resolve()
        meta = probe_engine_version(binary)
        built_sha = meta.get("source_sha256", "")
        return EngineInfo(
            mode="source",
            binary_path=binary,
            binary_sha256=file_sha256(binary),
            build_version=meta.get("build_version", "dev"),
            built_source_sha256=built_sha,
            built_git_commit=meta.get("git_commit", cur_git_commit),
            current_source_sha256=cur_src_sha,
            current_git_commit=cur_git_commit,
            source_matches=(built_sha == cur_src_sha),
            go_version=meta.get("go_version", "unknown"),
            goos=meta.get("goos", "unknown"),
            goarch=meta.get("goarch", "unknown"),
        )

    chosen_bin = raw_bin.expanduser().resolve()
    if not chosen_bin.is_file():
        raise ConfigError(f"prebuilt Go engine binary not found: {chosen_bin}")
    if not os.access(chosen_bin, os.X_OK):
        raise ConfigError(f"prebuilt Go engine binary is not executable: {chosen_bin}")

    meta = probe_engine_version(chosen_bin)
    built_sha = meta.get("source_sha256", "")
    matches = bool(built_sha) and built_sha == cur_src_sha
    if not matches and not allow_stale:
        raise ConfigError(
            "prebuilt Go engine source SHA256 mismatch (refusing stale binary): "
            f"binary built from {built_sha or '<missing>'!r}, "
            f"current engine.go is {cur_src_sha!r}. "
            "Rebuild with matching ldflags or pass --allow-stale-engine only for explicit diagnostics."
        )

    return EngineInfo(
        mode="prebuilt",
        binary_path=chosen_bin,
        binary_sha256=file_sha256(chosen_bin),
        build_version=meta.get("build_version", "unknown"),
        built_source_sha256=built_sha,
        built_git_commit=meta.get("git_commit", "unknown"),
        current_source_sha256=cur_src_sha,
        current_git_commit=cur_git_commit,
        source_matches=matches,
        go_version=meta.get("go_version", "unknown"),
        goos=meta.get("goos", "unknown"),
        goarch=meta.get("goarch", "unknown"),
    )


def apply_cpu_affinity(pid: int, cpus: tuple[int, ...], *, shared: bool = False) -> dict[str, Any]:
    """Pin a process (and its threads on Linux) to *cpus* when not in shared mode."""
    if not cpus or shared:
        return {"pinned": False, "cpus": list(cpus), "reason": "shared_or_unpinned"}
    if platform.system() != "Linux":
        return {"pinned": False, "cpus": list(cpus), "reason": "non_linux_host"}
    cpu_csv = ",".join(str(c) for c in cpus)
    subprocess.run(
        ["taskset", "-apc", cpu_csv, str(pid)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return {"pinned": True, "cpus": list(cpus), "reason": None}


def sample_idle_rss_mb(pid: int, *, samples: int = 3, interval_sec: float = 0.05) -> float | None:
    """Take a median baseline RSS (MiB) sample of an idle warmed-up worker."""
    vals: list[float] = []
    for idx in range(max(1, samples)):
        val = harness._sample_rss_mb(pid)
        if val is not None and val > 0:
            vals.append(val)
        if idx + 1 < samples:
            time.sleep(interval_sec)
    if not vals:
        return None
    return round(float(statistics.median(vals)), 2)


def compute_rss_memory_metrics(
    *,
    warmup_idle_rss_mb: float | None,
    rss_summary: dict[str, Any] | None,
    avg_active_streams: float | None,
    min_active_streams: float = 1.0,
) -> dict[str, Any]:
    """Compute warmup idle RSS, steady-state RSS, and incremental RSS per active stream.

    Returns ``None`` for incremental per-active-stream metrics whenever sampling
    conditions are insufficient (missing idle baseline, missing steady-state samples,
    or fewer than ``min_active_streams`` average active streams).
    """
    rss = rss_summary or {}
    steady_avg = rss.get("avg_mb")
    steady_peak = rss.get("peak_mb")
    end_mb = rss.get("end_mb")
    all_peak = rss.get("all_peak_mb")
    sample_count = int(rss.get("steady_sample_count", rss.get("sample_count", 0)))

    # Fall back gracefully for legacy _RssPoller dicts that have positive avg_mb without count.
    has_steady = (
        isinstance(steady_avg, (int, float))
        and steady_avg > 0
        and (sample_count > 0 or "steady_sample_count" not in rss)
    )
    has_idle = isinstance(warmup_idle_rss_mb, (int, float)) and warmup_idle_rss_mb > 0
    has_streams = (
        isinstance(avg_active_streams, (int, float)) and avg_active_streams >= min_active_streams
    )

    missing_reasons: list[str] = []
    if not has_idle:
        missing_reasons.append("warmup_idle_rss_unavailable")
    if not has_steady:
        missing_reasons.append("steady_rss_samples_insufficient")
    if not has_streams:
        missing_reasons.append("active_streams_below_threshold")

    inc_avg_kb: float | None = None
    inc_peak_kb: float | None = None
    if has_idle and has_steady and has_streams:
        assert warmup_idle_rss_mb is not None
        assert avg_active_streams is not None
        inc_avg_kb = round(
            (float(steady_avg) - float(warmup_idle_rss_mb)) * 1024.0 / float(avg_active_streams), 2
        )
        if isinstance(steady_peak, (int, float)) and steady_peak > 0:
            inc_peak_kb = round(
                (float(steady_peak) - float(warmup_idle_rss_mb))
                * 1024.0
                / float(avg_active_streams),
                2,
            )

    return {
        "warmup_idle_rss_mb": round(float(warmup_idle_rss_mb), 2) if has_idle else None,
        "steady_rss_avg_mb": round(float(steady_avg), 2) if has_steady else None,
        "steady_rss_peak_mb": round(float(steady_peak), 2)
        if isinstance(steady_peak, (int, float)) and steady_peak > 0
        else None,
        "end_rss_mb": round(float(end_mb), 2)
        if isinstance(end_mb, (int, float)) and end_mb > 0
        else None,
        "all_peak_rss_mb": round(float(all_peak), 2)
        if isinstance(all_peak, (int, float)) and all_peak > 0
        else None,
        "steady_sample_count": sample_count
        if "steady_sample_count" in rss
        else (1 if has_steady else 0),
        "incremental_rss_per_active_stream_kb": inc_avg_kb,
        "incremental_peak_rss_per_active_stream_kb": inc_peak_kb,
        "missing_reasons": missing_reasons,
    }


class ResourceScope:
    """Own and deterministically clean up processes created during one benchmark run."""

    def __init__(self) -> None:
        self._procs: list[tuple[str, subprocess.Popen[Any]]] = []

    def register(self, label: str, proc: subprocess.Popen[Any]) -> subprocess.Popen[Any]:
        """Track a subprocess so it is terminated when the scope exits."""
        self._procs.append((label, proc))
        return proc

    def active_pids(self) -> dict[str, int]:
        """Return labels and PIDs of currently live owned subprocesses."""
        return {label: proc.pid for label, proc in self._procs if proc.poll() is None}

    def close(self) -> list[str]:
        """Terminate all owned subprocesses in reverse order and return any straggler labels."""
        stragglers: list[str] = []
        for label, proc in reversed(self._procs):
            harness._terminate(proc)
            if proc.poll() is None:
                stragglers.append(label)
        self._procs.clear()
        return stragglers

    def __enter__(self) -> ResourceScope:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Multi-worker histogram merging, aligned peak aggregation, validation & cluster
# ---------------------------------------------------------------------------

_HIST_B0_END = 1000
_HIST_B1_END = 1900
_HIST_LEN = 7800
_HIST_VERSION = "piecewise-v1"
RSS_SHARED_PAGES_NOTE = "sum_of_process_rss_may_double_count_shared_pages"


def _bucket_midpoint_ms(idx: int) -> float:
    if idx < _HIST_B0_END:
        return (idx + 0.5) * 0.1
    if idx < _HIST_B1_END:
        return 100.5 + (idx - _HIST_B0_END)
    return 1000.0 + (idx - _HIST_B1_END + 0.5) * 10.0


def merge_piecewise_histograms(
    histograms: Sequence[Mapping[str, Any] | None],
    *,
    fallback_summaries: Sequence[Mapping[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Merge raw ``piecewise-v1`` sparse histograms across workers before computing quantiles.

    Never averages per-worker P99 summaries. When raw buckets are missing from any worker
    with samples, returns ``merged_from_raw_buckets=False`` with ``p99=None`` and explicit
    per-worker + worst-worker summaries instead of fabricating an averaged quantile.
    """
    valid_hists = [
        h
        for h in histograms
        if isinstance(h, Mapping)
        and h.get("version") == _HIST_VERSION
        and isinstance(h.get("buckets"), list)
    ]
    if len(valid_hists) == len(histograms) and len(valid_hists) > 0:
        merged_buckets: dict[int, int] = {}
        total = 0
        max_ms = 0.0
        for h in valid_hists:
            h_max = h.get("max_ms", h.get("max", 0.0))
            if isinstance(h_max, (int, float)) and float(h_max) > max_ms:
                max_ms = float(h_max)
            for pair in h["buckets"]:
                if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                    continue
                idx, cnt = int(pair[0]), int(pair[1])
                if 0 <= idx < _HIST_LEN and cnt > 0:
                    merged_buckets[idx] = merged_buckets.get(idx, 0) + cnt
                    total += cnt
        if total == 0:
            return {
                "count": 0,
                "p50": 0.0,
                "p95": 0.0,
                "p99": 0.0,
                "p999": 0.0,
                "max": 0.0,
                "merged_from_raw_buckets": True,
                "histogram": {
                    "version": _HIST_VERSION,
                    "unit": "ms",
                    "count": 0,
                    "max_ms": 0.0,
                    "buckets": [],
                },
            }
        targets = tuple(max(1, math.ceil(q * total)) for q in (0.50, 0.95, 0.99, 0.999))
        found = [max_ms] * len(targets)
        acc = 0
        ti = 0
        sorted_buckets = sorted(merged_buckets.items())
        for idx, cnt in sorted_buckets:
            acc += cnt
            while ti < len(targets) and acc >= targets[ti]:
                found[ti] = min(max_ms, _bucket_midpoint_ms(idx))
                ti += 1
            if ti == len(targets):
                break
        return {
            "count": total,
            "p50": round(found[0], 3),
            "p95": round(found[1], 3),
            "p99": round(found[2], 3),
            "p999": round(found[3], 3),
            "max": round(max_ms, 3),
            "merged_from_raw_buckets": True,
            "histogram": {
                "version": _HIST_VERSION,
                "unit": "ms",
                "count": total,
                "max_ms": round(max_ms, 3),
                "buckets": [[idx, cnt] for idx, cnt in sorted_buckets],
            },
        }

    # Summary-only fallback: NEVER average P99; emit per-worker summaries + worst value.
    summaries = [dict(s) for s in (fallback_summaries or ()) if isinstance(s, Mapping)]
    total_cnt = sum(int(s.get("count", 0)) for s in summaries)
    p99s = [
        float(s["p99"])
        for s in summaries
        if int(s.get("count", 0)) > 0 and isinstance(s.get("p99"), (int, float))
    ]
    maxes = [
        float(s["max"])
        for s in summaries
        if int(s.get("count", 0)) > 0 and isinstance(s.get("max"), (int, float))
    ]
    return {
        "count": total_cnt,
        "p50": None,
        "p95": None,
        "p99": None,
        "p999": None,
        "worst_p99": round(max(p99s), 3) if p99s else None,
        "max": round(max(maxes), 3) if maxes else 0.0,
        "per_worker": summaries,
        "merged_from_raw_buckets": False,
        "reason": "summary_only_no_merged_p99",
    }


def aggregate_concurrent_peaks(
    per_worker_series: Mapping[str, Sequence[tuple[float, float | int]]],
    *,
    bucket_sec: float = 1.0,
    win_start: float | None = None,
    win_end: float | None = None,
) -> dict[str, Any]:
    """Align per-worker timestamped series onto one shared clock before taking cluster peak.

    Summing each worker's independent peak overcounts peaks that occurred at different times.
    Instead, buckets each worker's samples by ``round(elapsed_s / bucket_sec)``, sums across
    workers at the same bucket timestamp, and reports the true concurrent cluster peak.
    """
    step = max(0.05, float(bucket_sec))
    by_bucket: dict[int, dict[str, float]] = {}
    per_worker_peaks: dict[str, float] = {}
    for wid, points in per_worker_series.items():
        w_vals: list[float] = []
        for ts, val in points:
            if win_start is not None and ts < win_start:
                continue
            if win_end is not None and ts > win_end:
                continue
            fval = float(val)
            w_vals.append(fval)
            bidx = round(ts / step)
            slot = by_bucket.setdefault(bidx, {})
            slot[wid] = max(slot.get(wid, 0.0), fval)
        per_worker_peaks[wid] = round(max(w_vals), 3) if w_vals else 0.0

    if not by_bucket:
        return {
            "cluster_peak": 0.0,
            "cluster_avg": 0.0,
            "cluster_end": 0.0,
            "sample_buckets": 0,
            "per_worker_peaks": per_worker_peaks,
            "timeline": [],
        }

    timeline: list[dict[str, Any]] = []
    totals: list[float] = []
    for bidx in sorted(by_bucket):
        workers_at_t = by_bucket[bidx]
        total = round(sum(workers_at_t.values()), 3)
        totals.append(total)
        timeline.append(
            {
                "elapsed_s": round(bidx * step, 3),
                "total": total,
                "workers": {k: round(v, 3) for k, v in sorted(workers_at_t.items())},
            }
        )
    return {
        "cluster_peak": round(max(totals), 3),
        "cluster_avg": round(sum(totals) / len(totals), 3),
        "cluster_end": round(totals[-1], 3),
        "sample_buckets": len(totals),
        "per_worker_peaks": per_worker_peaks,
        "timeline": timeline,
    }


def validate_worker_snapshots(
    *,
    expected_workers: Sequence[Mapping[str, Any]],
    snapshots_by_worker: Mapping[str, Mapping[str, Any] | None],
    expected_accounting_mode: str | None = None,
    expected_config_version: str | None = None,
) -> dict[str, Any]:
    """Validate that every expected worker replied with distinct PID, right generation, and mode."""
    reasons: list[str] = []
    seen_pids: dict[int, str] = {}
    observed_workers: list[dict[str, Any]] = []
    expected_ids = {str(w["worker_id"]) for w in expected_workers}

    for extra_wid in sorted(set(snapshots_by_worker) - expected_ids):
        reasons.append(f"unexpected_worker_snapshot:{extra_wid}")

    for exp in expected_workers:
        wid = str(exp["worker_id"])
        exp_pid = exp.get("pid")
        exp_gen = int(exp.get("generation", 1))
        snap = snapshots_by_worker.get(wid)
        if not isinstance(snap, Mapping):
            reasons.append(f"missing_worker_telemetry:{wid}")
            observed_workers.append(
                {
                    "worker_id": wid,
                    "expected_pid": exp_pid,
                    "observed_pid": None,
                    "expected_generation": exp_gen,
                    "observed_generation": None,
                    "accounting_mode": None,
                    "ok": False,
                }
            )
            continue

        ident = snap.get("worker") if isinstance(snap.get("worker"), Mapping) else None
        if ident is None:
            # Allow probe payloads that place identity fields at top level.
            if any(k in snap for k in ("pid", "worker_id", "generation", "mode")):
                ident = snap
            else:
                reasons.append(f"missing_worker_identity:{wid}")
                observed_workers.append(
                    {
                        "worker_id": wid,
                        "expected_pid": exp_pid,
                        "observed_pid": None,
                        "expected_generation": exp_gen,
                        "observed_generation": None,
                        "accounting_mode": None,
                        "ok": False,
                    }
                )
                continue

        obs_wid = ident.get("worker_id")
        obs_pid = ident.get("pid")
        obs_gen = ident.get("generation")
        obs_mode = ident.get("accounting_mode", ident.get("mode"))
        obs_cfg = ident.get("config_version")

        worker_ok = True
        if obs_wid is not None and str(obs_wid) != wid:
            reasons.append(f"worker_id_mismatch:{wid}(got={obs_wid})")
            worker_ok = False
        if not isinstance(obs_pid, int) or isinstance(obs_pid, bool) or obs_pid <= 0:
            reasons.append(f"missing_worker_pid:{wid}")
            worker_ok = False
        else:
            if exp_pid is not None and obs_pid != int(exp_pid):
                reasons.append(f"worker_pid_mismatch:{wid}(expected={exp_pid},got={obs_pid})")
                worker_ok = False
            if obs_pid in seen_pids:
                reasons.append(
                    f"duplicate_worker_pid:{obs_pid}(workers={seen_pids[obs_pid]},{wid})"
                )
                worker_ok = False
            else:
                seen_pids[obs_pid] = wid
        if not isinstance(obs_gen, int) or isinstance(obs_gen, bool):
            reasons.append(f"missing_worker_generation:{wid}")
            worker_ok = False
        elif obs_gen != exp_gen:
            reasons.append(f"worker_generation_mismatch:{wid}(expected={exp_gen},got={obs_gen})")
            worker_ok = False
        if expected_accounting_mode is not None:
            if not obs_mode:
                reasons.append(f"missing_worker_accounting_mode:{wid}")
                worker_ok = False
            elif str(obs_mode) != expected_accounting_mode:
                reasons.append(
                    f"worker_accounting_mode_mismatch:{wid}"
                    f"(expected={expected_accounting_mode},got={obs_mode})"
                )
                worker_ok = False
        if (
            expected_config_version is not None
            and obs_cfg is not None
            and str(obs_cfg) != expected_config_version
        ):
            reasons.append(
                f"worker_config_version_mismatch:{wid}"
                f"(expected={expected_config_version},got={obs_cfg})"
            )
            worker_ok = False

        observed_workers.append(
            {
                "worker_id": wid,
                "expected_pid": exp_pid,
                "observed_pid": obs_pid,
                "expected_generation": exp_gen,
                "observed_generation": obs_gen,
                "accounting_mode": obs_mode,
                "config_version": obs_cfg,
                "allowed_cpus": ident.get("allowed_cpus"),
                "ok": worker_ok,
            }
        )

    return {
        "valid": len(reasons) == 0,
        "reasons": reasons,
        "expected_count": len(expected_workers),
        "observed_count": sum(1 for w in observed_workers if w["observed_pid"] is not None),
        "distinct_pids": sorted(seen_pids),
        "workers": observed_workers,
    }


def aggregate_worker_telemetry(
    *,
    per_worker_telemetry: Mapping[str, Mapping[str, Any]],
    per_worker_rss: Mapping[str, Mapping[str, Any]] | None = None,
    per_worker_rss_timelines: Mapping[str, Sequence[tuple[float, float]]] | None = None,
    per_worker_queue_timelines: Mapping[str, Sequence[tuple[float, int]]] | None = None,
    per_worker_warmup_idle_rss: Mapping[str, float | None] | None = None,
    win_start: float | None = None,
    win_end: float | None = None,
) -> dict[str, Any]:
    """Aggregate per-worker white-box telemetry using raw histograms and aligned timelines."""
    wids = sorted(per_worker_telemetry.keys())
    if not wids:
        return {"cluster": {}, "combined_telemetry": {}, "workers": []}

    user_sec = 0.0
    sys_sec = 0.0
    cpu_pct_sum = 0.0
    wall_secs: list[float] = []
    lag_hists: list[Mapping[str, Any] | None] = []
    lag_sums: list[Mapping[str, Any] | None] = []

    req_pool_hists: dict[str, list[Mapping[str, Any] | None]] = {
        "acquire_wait_ms": [],
        "hold_time_ms": [],
        "sql_exec_ms": [],
    }
    req_pool_sums: dict[str, list[Mapping[str, Any] | None]] = {
        "acquire_wait_ms": [],
        "hold_time_ms": [],
        "sql_exec_ms": [],
    }
    gen_pool_hists: dict[str, list[Mapping[str, Any] | None]] = {
        "acquire_wait_ms": [],
        "hold_time_ms": [],
        "sql_exec_ms": [],
    }
    gen_pool_sums: dict[str, list[Mapping[str, Any] | None]] = {
        "acquire_wait_ms": [],
        "hold_time_ms": [],
        "sql_exec_ms": [],
    }

    db_busy_sum = 0
    req_in_use_sum = 0
    req_max_sum = 0
    gen_in_use_sum = 0
    gen_max_sum = 0
    log_qsize_sum = 0
    log_drops_win = 0
    log_failed_win = 0
    log_drops_tot = 0
    log_failed_tot = 0
    up_acq_sum = 0
    up_limit_sum = 0
    gc_pause_total = 0.0
    gc_pause_max = 0.0
    gc_gen2_runs = 0
    gc_gen2_max = 0.0
    gc_enabled_all = True
    runtime_sample: dict[str, Any] = {}

    for wid in wids:
        tel = per_worker_telemetry[wid]
        if not runtime_sample and isinstance(tel.get("runtime"), Mapping):
            runtime_sample = dict(tel["runtime"])
        ru = tel.get("rusage") or {}
        u_s = float(ru.get("user_sec", 0.0))
        s_s = float(ru.get("sys_sec", 0.0))
        w_s = float(ru.get("wall_sec", 0.0))
        user_sec += u_s
        sys_sec += s_s
        cpu_pct_sum += float(ru.get("cpu_percent", 0.0))
        if w_s > 0:
            wall_secs.append(w_s)

        lag_hists.append(tel.get("event_loop_lag_histogram"))
        lag_sums.append(tel.get("event_loop_lag_ms"))

        dbp = tel.get("db_pools") or {}
        db_busy_sum += int(dbp.get("database_busy_errors", 0))
        rp = dbp.get("request_pool") or {}
        gp = dbp.get("general_pool") or {}
        req_in_use_sum += int(rp.get("in_use", 0))
        req_max_sum += int(rp.get("max_size", 0))
        gen_in_use_sum += int(gp.get("in_use", 0))
        gen_max_sum += int(gp.get("max_size", 0))

        rpt = dbp.get("request_pool_timings") or {}
        rpt_h = rpt.get("histograms") if isinstance(rpt.get("histograms"), Mapping) else {}
        gpt = dbp.get("general_pool_timings") or {}
        gpt_h = gpt.get("histograms") if isinstance(gpt.get("histograms"), Mapping) else {}
        for k in ("acquire_wait_ms", "hold_time_ms", "sql_exec_ms"):
            req_pool_hists[k].append(rpt_h.get(k) if isinstance(rpt_h, Mapping) else None)
            req_pool_sums[k].append(rpt.get(k) if isinstance(rpt, Mapping) else None)
            gen_pool_hists[k].append(gpt_h.get(k) if isinstance(gpt_h, Mapping) else None)
            gen_pool_sums[k].append(gpt.get(k) if isinstance(gpt, Mapping) else None)

        lq = tel.get("log_queue") or {}
        log_qsize_sum += int(lq.get("qsize", 0))
        log_drops_win += int(lq.get("dropped_window", 0))
        log_failed_win += int(lq.get("failed_window", 0))
        log_drops_tot += int(lq.get("dropped_total", 0))
        log_failed_tot += int(lq.get("failed_total", 0))

        uh = tel.get("upstream_http") or {}
        up_acq_sum += int(uh.get("acquired", 0))
        up_limit_sum += int(uh.get("limit", 0))

        gci = tel.get("gc") or {}
        if gci.get("enabled") is False:
            gc_enabled_all = False
        gc_pause_total += float(gci.get("pause_ms_total", 0.0))
        gc_pause_max = max(gc_pause_max, float(gci.get("pause_ms_max", 0.0)))
        if isinstance(gci.get("gen2"), Mapping):
            gc_gen2_runs += int(gci["gen2"].get("runs", 0))
            gc_gen2_max = max(gc_gen2_max, float(gci["gen2"].get("pause_ms_max", 0.0)))

    merged_lag = merge_piecewise_histograms(lag_hists, fallback_summaries=lag_sums)
    merged_req_pool = {
        k: merge_piecewise_histograms(req_pool_hists[k], fallback_summaries=req_pool_sums[k])
        for k in ("acquire_wait_ms", "hold_time_ms", "sql_exec_ms")
    }
    merged_gen_pool = {
        k: merge_piecewise_histograms(gen_pool_hists[k], fallback_summaries=gen_pool_sums[k])
        for k in ("acquire_wait_ms", "hold_time_ms", "sql_exec_ms")
    }

    if per_worker_queue_timelines:
        q_peak_info = aggregate_concurrent_peaks(
            per_worker_queue_timelines, bucket_sec=1.0, win_start=win_start, win_end=win_end
        )
        cluster_peak_qsize = round(q_peak_info["cluster_peak"])
    else:
        q_peak_info = None
        cluster_peak_qsize = log_qsize_sum

    rss_peak_info = (
        aggregate_concurrent_peaks(
            per_worker_rss_timelines, bucket_sec=0.5, win_start=win_start, win_end=win_end
        )
        if per_worker_rss_timelines
        else None
    )
    idle_vals = [
        float(v)
        for v in (per_worker_warmup_idle_rss or {}).values()
        if isinstance(v, (int, float)) and v > 0
    ]
    cluster_idle_rss = round(sum(idle_vals), 2) if len(idle_vals) == len(wids) and wids else None
    if rss_peak_info is not None and rss_peak_info["sample_buckets"] > 0:
        cluster_rss_summary: dict[str, Any] = {
            "avg_mb": round(float(rss_peak_info["cluster_avg"]), 2),
            "peak_mb": round(float(rss_peak_info["cluster_peak"]), 2),
            "end_mb": round(float(rss_peak_info["cluster_end"]), 2),
            "all_peak_mb": round(float(rss_peak_info["cluster_peak"]), 2),
            "steady_sample_count": int(rss_peak_info["sample_buckets"]),
            "sample_count": int(rss_peak_info["sample_buckets"]),
            "rss_shared_pages_note": RSS_SHARED_PAGES_NOTE,
        }
    elif per_worker_rss and len(wids) == 1:
        cluster_rss_summary = {
            **dict(per_worker_rss[wids[0]]),
            "rss_shared_pages_note": RSS_SHARED_PAGES_NOTE,
        }
    else:
        cluster_rss_summary = {
            "avg_mb": 0.0,
            "peak_mb": 0.0,
            "end_mb": 0.0,
            "all_peak_mb": 0.0,
            "steady_sample_count": 0,
            "sample_count": 0,
            "rss_shared_pages_note": RSS_SHARED_PAGES_NOTE,
        }

    avg_wall = round(sum(wall_secs) / len(wall_secs), 4) if wall_secs else 0.0
    total_cpu_sec = round(user_sec + sys_sec, 4)
    combined_telemetry = {
        "runtime": runtime_sample,
        "rusage": {
            "user_sec": round(user_sec, 4),
            "sys_sec": round(sys_sec, 4),
            "total_cpu_sec": total_cpu_sec,
            "wall_sec": avg_wall,
            "min_wall_sec": round(min(wall_secs), 4) if wall_secs else 0.0,
            "max_wall_sec": round(max(wall_secs), 4) if wall_secs else 0.0,
            "cpu_percent": round(cpu_pct_sum, 2),
        },
        "event_loop_lag_ms": {k: v for k, v in merged_lag.items() if k != "histogram"},
        "event_loop_lag_histogram": merged_lag.get("histogram"),
        "gc": {
            "enabled": gc_enabled_all,
            "pause_ms_total": round(gc_pause_total, 3),
            "pause_ms_max": round(gc_pause_max, 3),
            "gen2": {"runs": gc_gen2_runs, "pause_ms_max": round(gc_gen2_max, 3)},
        },
        "db_pools": {
            "request_pool": {"in_use": req_in_use_sum, "max_size": req_max_sum},
            "general_pool": {"in_use": gen_in_use_sum, "max_size": gen_max_sum},
            "peak_request_in_use": sum(
                int((per_worker_telemetry[w].get("db_pools") or {}).get("peak_request_in_use", 0))
                for w in wids
            ),
            "peak_general_in_use": sum(
                int((per_worker_telemetry[w].get("db_pools") or {}).get("peak_general_in_use", 0))
                for w in wids
            ),
            "database_busy_errors": db_busy_sum,
            "request_pool_timings": {
                k: {sk: sv for sk, sv in v.items() if sk != "histogram"}
                for k, v in merged_req_pool.items()
            },
            "general_pool_timings": {
                k: {sk: sv for sk, sv in v.items() if sk != "histogram"}
                for k, v in merged_gen_pool.items()
            },
        },
        "log_queue": {
            "qsize": log_qsize_sum,
            "peak_qsize": cluster_peak_qsize,
            "dropped_window": log_drops_win,
            "failed_window": log_failed_win,
            "dropped_total": log_drops_tot,
            "failed_total": log_failed_tot,
        },
        "upstream_http": {
            "acquired": up_acq_sum,
            "limit": up_limit_sum,
        },
    }

    cluster_summary = {
        "worker_count": len(wids),
        "total_cpu_sec": total_cpu_sec,
        "cluster_cpu_percent": round(cpu_pct_sum, 2),
        "avg_wall_sec": avg_wall,
        "min_wall_sec": round(min(wall_secs), 4) if wall_secs else 0.0,
        "max_wall_sec": round(max(wall_secs), 4) if wall_secs else 0.0,
        "merged_event_loop_lag_ms": {k: v for k, v in merged_lag.items() if k != "histogram"},
        "merged_request_pool_timings": {
            k: {sk: sv for sk, sv in v.items() if sk != "histogram"}
            for k, v in merged_req_pool.items()
        },
        "cluster_peak_log_qsize": cluster_peak_qsize,
        "queue_depth_aligned": q_peak_info,
        "cluster_warmup_idle_rss_mb": cluster_idle_rss,
        "cluster_rss": cluster_rss_summary,
        "rss_shared_pages_note": RSS_SHARED_PAGES_NOTE,
        "histograms": {
            "event_loop_lag_ms": merged_lag.get("histogram"),
            "request_pool_acquire_wait_ms": merged_req_pool["acquire_wait_ms"].get("histogram"),
            "request_pool_hold_time_ms": merged_req_pool["hold_time_ms"].get("histogram"),
            "request_pool_sql_exec_ms": merged_req_pool["sql_exec_ms"].get("histogram"),
        },
    }
    return {
        "cluster": cluster_summary,
        "combined_telemetry": combined_telemetry,
        "cluster_rss": cluster_rss_summary,
        "cluster_warmup_idle_rss_mb": cluster_idle_rss,
    }


def merge_worker_probe_samples(
    samples_by_worker: Mapping[str, Mapping[str, Any] | None],
    *,
    expected_workers: Sequence[Mapping[str, Any]] | None = None,
    expected_accounting_mode: str | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Merge per-worker ``/__bench__/samples`` payloads while validating worker identities."""
    validation_reasons: list[str] = []
    if expected_workers is not None:
        val = validate_worker_snapshots(
            expected_workers=expected_workers,
            snapshots_by_worker=samples_by_worker,
            expected_accounting_mode=expected_accounting_mode,
        )
        validation_reasons.extend(val["reasons"])

    merged_us: dict[str, list[int]] = {}
    merged_writes: dict[str, int] = {}
    merged_charges: dict[str, list[dict[str, Any]]] = {}
    merged_id_map: dict[str, list[str]] = {}
    merged_busy: list[str] = []
    merged_cancelled: dict[str, dict[str, Any]] = {}
    unattributed_charges = 0
    detail_enabled = True
    skip_log = False
    per_worker_summary: dict[str, dict[str, Any]] = {}
    timeline_by_sec: dict[int, dict[str, Any]] = {}

    for wid in sorted(samples_by_worker.keys()):
        sample = samples_by_worker[wid]
        if not isinstance(sample, Mapping):
            continue
        if sample.get("detail_enabled") is False:
            detail_enabled = False
        if sample.get("skip_log") is True:
            skip_log = True
        unattributed_charges += int(sample.get("unattributed_charges", 0))
        w_writes = sample.get("writes") or {}
        if isinstance(w_writes, Mapping):
            for req_id, ts in w_writes.items():
                if req_id in merged_writes:
                    validation_reasons.append(f"duplicate_worker_write:{req_id}")
                merged_writes[str(req_id)] = int(ts)
        w_charges = sample.get("charges") or {}
        if isinstance(w_charges, Mapping):
            for cid, entries in w_charges.items():
                if isinstance(entries, list):
                    bucket = merged_charges.setdefault(str(cid), [])
                    for entry in entries:
                        if isinstance(entry, Mapping):
                            bucket.append(
                                {
                                    **dict(entry),
                                    "worker_id": wid,
                                    "worker_pid": sample.get("pid"),
                                }
                            )
        w_id_map = sample.get("request_id_map") or {}
        if isinstance(w_id_map, Mapping):
            for cid, rids in w_id_map.items():
                if isinstance(rids, list):
                    merged_id_map.setdefault(str(cid), []).extend(str(r) for r in rids)
        w_busy = sample.get("busy") or []
        if isinstance(w_busy, list):
            merged_busy.extend(str(b) for b in w_busy if b)
        w_cancelled = sample.get("cancelled") or {}
        if isinstance(w_cancelled, Mapping):
            for cid, cinfo in w_cancelled.items():
                if isinstance(cinfo, Mapping):
                    merged_cancelled[str(cid)] = {
                        **dict(cinfo),
                        "worker_id": wid,
                        "worker_pid": sample.get("pid"),
                    }
        w_us = sample.get("us") or {}
        if isinstance(w_us, Mapping):
            for label, vals in w_us.items():
                if isinstance(vals, list):
                    merged_us.setdefault(str(label), []).extend(int(v) for v in vals)
        w_tl = sample.get("timeline") or []
        if isinstance(w_tl, list):
            for pt in w_tl:
                if not isinstance(pt, Mapping):
                    continue
                sec_key = round(float(pt.get("elapsed_ms", 0)) / 1000.0)
                slot = timeline_by_sec.setdefault(
                    sec_key,
                    {
                        "elapsed_ms": sec_key * 1000,
                        "persisted": 0,
                        "scheduled": 0,
                        "logs": {"queued": 0},
                        "reserved": 0,
                        "workers": {},
                    },
                )
                w_queued = int((pt.get("logs") or {}).get("queued", 0))
                slot["workers"][wid] = {
                    "persisted": int(pt.get("persisted", 0)),
                    "scheduled": int(pt.get("scheduled", 0)),
                    "queued": w_queued,
                    "reserved": int(pt.get("reserved", 0)),
                }

        per_worker_summary[wid] = {
            "worker_id": wid,
            "pid": sample.get("pid"),
            "generation": sample.get("generation"),
            "mode": sample.get("mode"),
            "writes_count": len(w_writes) if isinstance(w_writes, Mapping) else 0,
            "requests_mapped": len(w_id_map) if isinstance(w_id_map, Mapping) else 0,
            "busy_count": len(w_busy) if isinstance(w_busy, list) else 0,
        }

    merged_timeline: list[dict[str, Any]] = []
    for sec_key in sorted(timeline_by_sec):
        slot = timeline_by_sec[sec_key]
        w_map = slot["workers"]
        slot["persisted"] = sum(v["persisted"] for v in w_map.values())
        slot["scheduled"] = sum(v["scheduled"] for v in w_map.values())
        slot["logs"] = {"queued": sum(v["queued"] for v in w_map.values())}
        slot["reserved"] = sum(v["reserved"] for v in w_map.values())
        merged_timeline.append(slot)

    merged = {
        "detail_enabled": detail_enabled,
        "skip_log": skip_log,
        "us": merged_us,
        "writes": merged_writes,
        "charges": merged_charges,
        "unattributed_charges": unattributed_charges,
        "request_id_map": merged_id_map,
        "timeline": merged_timeline,
        "busy": merged_busy,
        "cancelled": merged_cancelled,
        "per_worker": per_worker_summary,
    }
    return merged, validation_reasons


class MultiRssPoller:
    """Poll RSS (MiB) of multiple worker PIDs on one shared monotonic clock."""

    def __init__(self, pids_by_worker: Mapping[str, int], interval_sec: float = 0.5) -> None:
        self._pids = dict(pids_by_worker)
        self._interval = max(0.1, float(interval_sec))
        self._stop = threading.Event()
        self._start_mono = 0.0
        self._samples: dict[str, list[tuple[float, float]]] = {wid: [] for wid in self._pids}
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _sample_once(self) -> None:
        ts = time.monotonic() - self._start_mono
        for wid, pid in self._pids.items():
            if (val := harness._sample_rss_mb(pid)) is not None:
                self._samples[wid].append((ts, val))

    def _run(self) -> None:
        while not self._stop.is_set():
            self._sample_once()
            self._stop.wait(self._interval)

    def start(self) -> None:
        """Start background RSS sampling across all worker PIDs."""
        self._start_mono = time.monotonic()
        self._thread.start()

    def stop(
        self, *, win_start: float | None = None, win_end: float | None = None
    ) -> tuple[dict[str, dict[str, float | int]], dict[str, list[tuple[float, float]]]]:
        """Stop polling and return per-worker summaries plus aligned raw timestamp series."""
        self._stop.set()
        self._thread.join(timeout=2.0)
        self._sample_once()
        summaries: dict[str, dict[str, float | int]] = {}
        for wid, pts in self._samples.items():
            if not pts:
                summaries[wid] = {
                    "avg_mb": 0.0,
                    "peak_mb": 0.0,
                    "end_mb": 0.0,
                    "all_peak_mb": 0.0,
                    "steady_sample_count": 0,
                    "sample_count": 0,
                }
                continue
            all_v = [v for _, v in pts]
            win_v = (
                [v for ts, v in pts if win_start <= ts <= win_end]
                if (win_start is not None and win_end is not None)
                else all_v
            )
            eff = win_v or all_v
            summaries[wid] = {
                "avg_mb": round(sum(eff) / len(eff), 2),
                "peak_mb": round(max(eff), 2),
                "end_mb": round(all_v[-1], 2),
                "all_peak_mb": round(max(all_v), 2),
                "steady_sample_count": len(win_v),
                "sample_count": len(all_v),
            }
        return summaries, {wid: list(pts) for wid, pts in self._samples.items()}

    def timeline(self) -> list[dict[str, Any]]:
        """Return flattened timestamped RSS records with worker IDs."""
        out: list[dict[str, Any]] = []
        for wid, pts in sorted(self._samples.items()):
            for ts, val in pts:
                out.append({"elapsed_s": round(ts, 3), "worker_id": wid, "rss_mb": val})
        out.sort(key=lambda r: (r["elapsed_s"], r["worker_id"]))
        return out


@dataclass
class WorkerHandle:
    """Runtime metadata and process handle for one independent benchmark worker."""

    worker_id: str
    url: str
    port: int
    pid: int
    generation: int
    config_version: str
    accounting_mode: str
    proc: subprocess.Popen[Any]
    assigned_cpus: tuple[int, ...]
    affinity: dict[str, Any]
    runtime: dict[str, Any]
    ready_at_unix_ms: int | None = None
    warmup_idle_rss_mb: float | None = None

    def roster_entry(self) -> dict[str, Any]:
        """Return sanitized worker roster identity without host paths."""
        return {
            "worker_id": self.worker_id,
            "port": self.port,
            "pid": self.pid,
            "generation": self.generation,
            "config_version": self.config_version,
            "accounting_mode": self.accounting_mode,
            "assigned_cpus": list(self.assigned_cpus),
            "affinity": dict(self.affinity),
            "ready_at_unix_ms": self.ready_at_unix_ms,
            "warmup_idle_rss_mb": self.warmup_idle_rss_mb,
        }


class WorkerCluster:
    """Manage W independent loopback gateway processes with per-worker control planes."""

    def __init__(self, workers: list[WorkerHandle]) -> None:
        if not workers:
            raise ValueError("WorkerCluster requires at least one worker")
        self.workers = workers
        self.by_id = {w.worker_id: w for w in workers}

    @classmethod
    def start(
        cls,
        *,
        tmpdir: Path,
        db_name: str,
        api_key_secret: str,
        jwt_secret: str,
        gw_args: Any,
        worker_count: int,
        gw_cpus: tuple[int, ...] = (),
        shared_cpus: bool = True,
        expected_accounting_mode: str = "local",
        config_version: str = "v1",
        scope: ResourceScope | None = None,
        db_host: str | None = None,
        db_port: int | None = None,
        db_user: str | None = None,
        db_password: str | None = None,
    ) -> WorkerCluster:
        """Boot W independent single-worker processes, pin CPUs, and verify distinct PIDs."""
        handles: list[WorkerHandle] = []
        seen_pids: set[int] = set()
        try:
            for idx in range(worker_count):
                wid = f"w{idx}"
                proc, url, runtime = harness._start_gateway(
                    tmpdir,
                    db_name,
                    api_key_secret,
                    jwt_secret,
                    gw_args,
                    db_host=db_host,
                    db_port=db_port,
                    db_user=db_user,
                    db_password=db_password,
                    worker_id=wid,
                    generation=1,
                    config_version=config_version,
                )
                if scope is not None:
                    scope.register(f"gateway-{wid}", proc)
                w_cpus = (gw_cpus[idx],) if idx < len(gw_cpus) else ()
                affinity = apply_cpu_affinity(proc.pid, w_cpus, shared=shared_cpus)
                tel = harness._http_json(f"{url}/__bench__/telemetry", timeout=10.0)
                ident = tel.get("worker") if isinstance(tel.get("worker"), Mapping) else {}
                obs_pid = ident.get("pid")
                if obs_pid != proc.pid:
                    raise RuntimeError(
                        f"worker {wid} PID mismatch: spawned {proc.pid}, telemetry reported {obs_pid}"
                    )
                if proc.pid in seen_pids:
                    raise RuntimeError(f"duplicate worker PID detected across cluster: {proc.pid}")
                seen_pids.add(proc.pid)
                obs_mode = str(ident.get("accounting_mode") or "unknown")
                if obs_mode != expected_accounting_mode:
                    raise RuntimeError(
                        f"worker {wid} (pid={proc.pid}) accounting mode mismatch: "
                        f"expected {expected_accounting_mode!r}, got {obs_mode!r}"
                    )
                port = int(url.rsplit(":", 1)[1])
                handles.append(
                    WorkerHandle(
                        worker_id=wid,
                        url=url,
                        port=port,
                        pid=proc.pid,
                        generation=int(ident.get("generation", 1)),
                        config_version=str(ident.get("config_version") or config_version),
                        accounting_mode=obs_mode,
                        proc=proc,
                        assigned_cpus=w_cpus,
                        affinity=affinity,
                        runtime=dict(tel.get("runtime") or runtime),
                        ready_at_unix_ms=ident.get("ready_at_unix_ms"),
                    )
                )
        except BaseException:
            if scope is None:
                for h in reversed(handles):
                    harness._terminate(h.proc)
            raise
        return cls(handles)

    @property
    def urls(self) -> list[str]:
        """Return ordered base URLs for all workers."""
        return [w.url for w in self.workers]

    @property
    def pids_by_worker(self) -> dict[str, int]:
        """Return ``worker_id -> pid`` mapping."""
        return {w.worker_id: w.pid for w in self.workers}

    def expected_roster(self) -> list[dict[str, Any]]:
        """Return expected worker identity descriptors for snapshot validation."""
        return [w.roster_entry() for w in self.workers]

    def _fanout(
        self, path: str, *, method: str = "GET", timeout: float = 15.0
    ) -> tuple[dict[str, dict[str, Any] | None], dict[str, str], float]:
        t0 = time.monotonic()
        results: dict[str, dict[str, Any] | None] = {}
        errors: dict[str, str] = {}

        def _call(w: WorkerHandle) -> tuple[str, dict[str, Any] | None, str | None]:
            try:
                return (
                    w.worker_id,
                    harness._http_json(f"{w.url}{path}", method=method, timeout=timeout),
                    None,
                )
            except Exception as exc:
                return w.worker_id, None, repr(exc)

        with ThreadPoolExecutor(max_workers=len(self.workers)) as pool:
            for wid, payload, err in pool.map(_call, self.workers):
                results[wid] = payload
                if err is not None:
                    errors[wid] = err
        return results, errors, round((time.monotonic() - t0) * 1000.0, 3)

    def begin_all(self, *, expected_accounting_mode: str) -> dict[str, dict[str, Any]]:
        """Reset per-trial probes on every worker and assert every PID reports the expected mode."""
        res, errs, _ = self._fanout("/__bench__/begin", method="POST", timeout=15.0)
        if errs:
            raise RuntimeError(f"worker begin_all failed: {errs}")
        val = validate_worker_snapshots(
            expected_workers=self.expected_roster(),
            snapshots_by_worker=res,
            expected_accounting_mode=expected_accounting_mode,
        )
        if not val["valid"]:
            raise RuntimeError(f"worker begin_all validation failed: {val['reasons']}")
        return {k: v for k, v in res.items() if isinstance(v, dict)}

    def reset_all(self) -> tuple[dict[str, dict[str, Any] | None], dict[str, str], float]:
        """Reset white-box telemetry across all workers concurrently."""
        return self._fanout("/__bench__/reset", method="POST", timeout=15.0)

    def telemetry_all(self) -> tuple[dict[str, dict[str, Any] | None], dict[str, str], float]:
        """Fetch white-box telemetry across all workers concurrently."""
        return self._fanout("/__bench__/telemetry", method="GET", timeout=15.0)

    def progress_all(self) -> tuple[dict[str, dict[str, Any] | None], dict[str, str], float]:
        """Fetch log/ledger drain progress across all workers concurrently."""
        return self._fanout("/__bench__/progress", method="GET", timeout=10.0)

    def samples_all(self) -> tuple[dict[str, dict[str, Any] | None], dict[str, str], float]:
        """Fetch per-trial probe samples across all workers concurrently."""
        return self._fanout("/__bench__/samples", method="GET", timeout=30.0)

    def sample_idle_rss_all(self) -> dict[str, float | None]:
        """Measure warmed-up idle RSS for every worker PID."""
        out: dict[str, float | None] = {}
        for w in self.workers:
            val = sample_idle_rss_mb(w.pid)
            w.warmup_idle_rss_mb = val
            out[w.worker_id] = val
        return out

    def terminate_all(self) -> None:
        """Terminate all worker processes owned by this cluster."""
        for w in reversed(self.workers):
            harness._terminate(w.proc)
