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


def _bucket_lower_bound_ms(idx: int) -> float:
    if idx < _HIST_B0_END:
        return idx * 0.1
    if idx < _HIST_B1_END:
        return 100.0 + (idx - _HIST_B0_END)
    return 1000.0 + (idx - _HIST_B1_END) * 10.0


def _validate_raw_histogram(hist: Any) -> tuple[bool, dict[int, int], int, float, str | None]:
    """Validate one ``piecewise-v1`` sparse histogram strictly; reject malformed inputs."""
    if not isinstance(hist, Mapping):
        return False, {}, 0, 0.0, "missing_raw_histogram"
    if hist.get("version") != _HIST_VERSION:
        return False, {}, 0, 0.0, f"invalid_histogram_version:{hist.get('version')!r}"
    if hist.get("unit") != "ms":
        return False, {}, 0, 0.0, f"invalid_histogram_unit:{hist.get('unit')!r}"
    raw_count = hist.get("count")
    if not isinstance(raw_count, int) or isinstance(raw_count, bool) or raw_count < 0:
        return False, {}, 0, 0.0, "invalid_histogram_count"
    raw_max = hist.get("max_ms") if "max_ms" in hist else hist.get("max")
    if (
        not isinstance(raw_max, (int, float))
        or isinstance(raw_max, bool)
        or not math.isfinite(float(raw_max))
        or float(raw_max) < 0.0
    ):
        return False, {}, 0, 0.0, "invalid_histogram_max"
    buckets_raw = hist.get("buckets")
    if not isinstance(buckets_raw, list):
        return False, {}, 0, 0.0, "invalid_histogram_buckets"

    parsed: dict[int, int] = {}
    bucket_sum = 0
    highest_idx = -1
    for pair in buckets_raw:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            return False, {}, 0, 0.0, "malformed_histogram_bucket_entry"
        idx_raw, cnt_raw = pair
        if (
            not isinstance(idx_raw, int)
            or isinstance(idx_raw, bool)
            or not isinstance(cnt_raw, int)
            or isinstance(cnt_raw, bool)
        ):
            return False, {}, 0, 0.0, "non_integer_histogram_bucket"
        if not (0 <= idx_raw < _HIST_LEN) or cnt_raw <= 0:
            return False, {}, 0, 0.0, f"out_of_range_histogram_bucket:{idx_raw}:{cnt_raw}"
        if idx_raw in parsed:
            return False, {}, 0, 0.0, f"duplicate_histogram_bucket:{idx_raw}"
        parsed[idx_raw] = cnt_raw
        bucket_sum += cnt_raw
        if idx_raw > highest_idx:
            highest_idx = idx_raw

    if bucket_sum != raw_count:
        return (
            False,
            {},
            0,
            0.0,
            f"histogram_count_mismatch(declared={raw_count},sum={bucket_sum})",
        )
    max_ms = float(raw_max)
    if highest_idx >= 0 and max_ms + 1e-6 < _bucket_lower_bound_ms(highest_idx):
        return False, {}, 0, 0.0, "histogram_max_below_bucket_lower_bound"
    return True, parsed, raw_count, max_ms, None


def merge_piecewise_histograms(
    histograms: Sequence[Mapping[str, Any] | None],
    *,
    fallback_summaries: Sequence[Mapping[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Merge raw ``piecewise-v1`` sparse histograms across workers before computing quantiles.

    Never averages per-worker P99 summaries and never silently ignores malformed buckets,
    mismatched counts, wrong units, or missing max values. When any worker's raw histogram
    is missing or invalid, degrades cleanly to ``merged_from_raw_buckets=False`` with
    ``p99=None`` plus per-worker and worst-worker summaries.
    """
    invalid_reasons: list[str] = []
    parsed_list: list[tuple[dict[int, int], int, float]] = []
    if len(histograms) > 0:
        for idx, h in enumerate(histograms):
            ok, buckets, cnt, h_max, reason = _validate_raw_histogram(h)
            if not ok:
                invalid_reasons.append(f"w{idx}:{reason}")
            else:
                parsed_list.append((buckets, cnt, h_max))
    else:
        invalid_reasons.append("no_histograms_provided")

    if not invalid_reasons and len(parsed_list) == len(histograms):
        merged_buckets: dict[int, int] = {}
        total = 0
        max_ms = 0.0
        for buckets, cnt, h_max in parsed_list:
            if h_max > max_ms:
                max_ms = h_max
            total += cnt
            for bidx, bcnt in buckets.items():
                merged_buckets[bidx] = merged_buckets.get(bidx, 0) + bcnt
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

    # Degraded summary-only fallback: NEVER average P99 and NEVER fill missing max with 0.0.
    summaries = [dict(s) for s in (fallback_summaries or ()) if isinstance(s, Mapping)]
    total_cnt = sum(
        int(s["count"])
        for s in summaries
        if isinstance(s.get("count"), int) and not isinstance(s.get("count"), bool)
    )
    p99s = [
        float(s["p99"])
        for s in summaries
        if isinstance(s.get("count"), int)
        and int(s["count"]) > 0
        and isinstance(s.get("p99"), (int, float))
        and not isinstance(s.get("p99"), bool)
    ]
    maxes = [
        float(s["max"])
        for s in summaries
        if isinstance(s.get("count"), int)
        and int(s["count"]) > 0
        and isinstance(s.get("max"), (int, float))
        and not isinstance(s.get("max"), bool)
    ]
    has_missing_raw_only = all(r.endswith("missing_raw_histogram") for r in invalid_reasons)
    return {
        "count": total_cnt,
        "p50": None,
        "p95": None,
        "p99": None,
        "p999": None,
        "worst_p99": round(max(p99s), 3) if p99s else None,
        "max": round(max(maxes), 3) if maxes else None,
        "per_worker": summaries,
        "merged_from_raw_buckets": False,
        "reason": "summary_only_no_merged_p99" if has_missing_raw_only else "invalid_raw_histogram",
        "invalid_histogram_reasons": invalid_reasons,
    }


def aggregate_synchronized_peaks(
    snapshots: Sequence[tuple[float, Mapping[str, float | int | None]]],
    *,
    expected_worker_ids: Sequence[str],
    win_start: float | None = None,
    win_end: float | None = None,
) -> dict[str, Any]:
    """Compute true concurrent cluster peaks from synchronized multi-worker tick snapshots.

    A snapshot tick contributes to cluster totals ONLY when every expected worker reported
    a valid numeric sample on that same tick; missing workers are NEVER zero-filled. When
    no complete synchronized tick exists, cluster peak/avg/end are ``None`` while per-worker
    peaks are still preserved.
    """
    wids = list(expected_worker_ids)
    per_worker_vals: dict[str, list[float]] = {wid: [] for wid in wids}
    timeline: list[dict[str, Any]] = []
    totals: list[float] = []
    incomplete_ticks = 0

    for ts, snap in snapshots:
        if win_start is not None and ts < win_start:
            continue
        if win_end is not None and ts >= win_end:
            continue
        tick_vals: dict[str, float] = {}
        missing_any = False
        for wid in wids:
            raw = snap.get(wid)
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                fval = float(raw)
                per_worker_vals[wid].append(fval)
                tick_vals[wid] = round(fval, 3)
            else:
                missing_any = True
        if missing_any or not wids:
            incomplete_ticks += 1
            continue
        total = round(sum(tick_vals.values()), 3)
        totals.append(total)
        timeline.append(
            {
                "elapsed_s": round(float(ts), 3),
                "total": total,
                "workers": tick_vals,
            }
        )

    per_worker_peaks = {
        wid: (round(max(vals), 3) if vals else None) for wid, vals in per_worker_vals.items()
    }
    if not totals:
        return {
            "cluster_peak": None,
            "cluster_avg": None,
            "cluster_end": None,
            "sample_buckets": 0,
            "complete_ticks": 0,
            "incomplete_ticks": incomplete_ticks,
            "per_worker_peaks": per_worker_peaks,
            "timeline": [],
            "reason": "no_synchronized_complete_samples",
        }
    return {
        "cluster_peak": round(max(totals), 3),
        "cluster_avg": round(sum(totals) / len(totals), 3),
        "cluster_end": round(totals[-1], 3),
        "sample_buckets": len(totals),
        "complete_ticks": len(totals),
        "incomplete_ticks": incomplete_ticks,
        "per_worker_peaks": per_worker_peaks,
        "timeline": timeline,
        "reason": None,
    }


def aggregate_concurrent_peaks(
    per_worker_series: Mapping[str, Sequence[tuple[float, float | int]]],
    *,
    bucket_sec: float = 0.1,
    expected_worker_ids: Sequence[str] | None = None,
    max_skew_sec: float | None = None,
    win_start: float | None = None,
    win_end: float | None = None,
) -> dict[str, Any]:
    """Align per-worker timestamped series without intra-bucket max-then-sum or zero-filling.

    Each tick is anchored at observed timestamps; a tick sums across workers ONLY when every
    expected worker has a sample within ``max_skew_sec`` (default ``min(0.05, bucket_sec/2)``).
    Never merges two different intra-second timestamps by taking per-worker max first, and
    never zero-fills a missing worker.
    """
    wids = (
        list(expected_worker_ids) if expected_worker_ids is not None else sorted(per_worker_series)
    )
    if not wids:
        return aggregate_synchronized_peaks([], expected_worker_ids=[])

    skew = (
        max(0.0, float(max_skew_sec))
        if max_skew_sec is not None
        else min(0.05, max(0.001, float(bucket_sec) / 2.0))
    )
    filtered: dict[str, list[tuple[float, float]]] = {}
    all_ts: set[float] = set()
    for wid in wids:
        pts: list[tuple[float, float]] = []
        for ts, val in per_worker_series.get(wid) or ():
            if win_start is not None and ts < win_start:
                continue
            if win_end is not None and ts >= win_end:
                continue
            fts = round(float(ts), 6)
            pts.append((fts, float(val)))
            all_ts.add(fts)
        pts.sort(key=lambda p: p[0])
        filtered[wid] = pts

    sorted_ts = sorted(all_ts)
    anchors: list[float] = []
    for ts in sorted_ts:
        if not anchors or (ts - anchors[-1]) > skew:
            anchors.append(ts)

    snapshots: list[tuple[float, dict[str, float | None]]] = []
    for anchor in anchors:
        snap: dict[str, float | None] = {}
        for wid in wids:
            best_dt: float | None = None
            best_val: float | None = None
            for ts, val in filtered[wid]:
                dt = abs(ts - anchor)
                if dt <= skew and (best_dt is None or dt < best_dt):
                    best_dt = dt
                    best_val = val
            snap[wid] = best_val
        snapshots.append((anchor, snap))

    return aggregate_synchronized_peaks(snapshots, expected_worker_ids=wids)


def validate_worker_snapshots(
    *,
    expected_workers: Sequence[Mapping[str, Any]],
    snapshots_by_worker: Mapping[str, Mapping[str, Any] | None],
    expected_accounting_mode: str | None = None,
    expected_config_version: str | None = None,
    expected_reset_seqs: Mapping[str, int] | None = None,
    stage: str | None = None,
    require_config_version: bool = False,
) -> dict[str, Any]:
    """Validate that every expected worker replied with distinct PID, right generation, and mode."""
    pfx = f"{stage}:" if stage else ""
    reasons: list[str] = []
    seen_pids: dict[int, str] = {}
    observed_workers: list[dict[str, Any]] = []
    expected_ids = {str(w["worker_id"]) for w in expected_workers}

    for extra_wid in sorted(set(snapshots_by_worker) - expected_ids):
        reasons.append(f"{pfx}unexpected_worker_snapshot:{extra_wid}")

    for exp in expected_workers:
        wid = str(exp["worker_id"])
        exp_pid = exp.get("pid")
        exp_gen = int(exp.get("generation", 1))
        exp_cfg = (
            expected_config_version
            if expected_config_version is not None
            else exp.get("config_version")
        )
        snap = snapshots_by_worker.get(wid)
        if not isinstance(snap, Mapping):
            reasons.append(f"{pfx}missing_worker_telemetry:{wid}")
            observed_workers.append(
                {
                    "worker_id": wid,
                    "expected_pid": exp_pid,
                    "observed_pid": None,
                    "expected_generation": exp_gen,
                    "observed_generation": None,
                    "accounting_mode": None,
                    "config_version": None,
                    "reset_seq": None,
                    "ok": False,
                }
            )
            continue

        ident = snap.get("worker") if isinstance(snap.get("worker"), Mapping) else None
        if ident is None:
            if any(k in snap for k in ("pid", "worker_id", "generation", "mode")):
                ident = snap
            else:
                reasons.append(f"{pfx}missing_worker_identity:{wid}")
                observed_workers.append(
                    {
                        "worker_id": wid,
                        "expected_pid": exp_pid,
                        "observed_pid": None,
                        "expected_generation": exp_gen,
                        "observed_generation": None,
                        "accounting_mode": None,
                        "config_version": None,
                        "reset_seq": None,
                        "ok": False,
                    }
                )
                continue

        obs_wid = ident.get("worker_id")
        obs_pid = ident.get("pid")
        obs_gen = ident.get("generation")
        obs_mode = ident.get("accounting_mode", ident.get("mode"))
        obs_cfg = ident.get("config_version")
        obs_reset_seq = ident.get("reset_seq")

        worker_ok = True
        if obs_wid is None or str(obs_wid) != wid:
            reasons.append(f"{pfx}worker_id_mismatch:{wid}(got={obs_wid})")
            worker_ok = False
        if not isinstance(obs_pid, int) or isinstance(obs_pid, bool) or obs_pid <= 0:
            reasons.append(f"{pfx}missing_worker_pid:{wid}")
            worker_ok = False
        else:
            if exp_pid is not None and obs_pid != int(exp_pid):
                reasons.append(f"{pfx}worker_pid_mismatch:{wid}(expected={exp_pid},got={obs_pid})")
                worker_ok = False
            if obs_pid in seen_pids:
                reasons.append(
                    f"{pfx}duplicate_worker_pid:{obs_pid}(workers={seen_pids[obs_pid]},{wid})"
                )
                worker_ok = False
            else:
                seen_pids[obs_pid] = wid
        if not isinstance(obs_gen, int) or isinstance(obs_gen, bool):
            reasons.append(f"{pfx}missing_worker_generation:{wid}")
            worker_ok = False
        elif obs_gen != exp_gen:
            reasons.append(
                f"{pfx}worker_generation_mismatch:{wid}(expected={exp_gen},got={obs_gen})"
            )
            worker_ok = False
        if expected_accounting_mode is not None:
            if not obs_mode:
                reasons.append(f"{pfx}missing_worker_accounting_mode:{wid}")
                worker_ok = False
            elif str(obs_mode) != expected_accounting_mode:
                reasons.append(
                    f"{pfx}worker_accounting_mode_mismatch:{wid}"
                    f"(expected={expected_accounting_mode},got={obs_mode})"
                )
                worker_ok = False
        if exp_cfg is not None:
            if obs_cfg is None:
                if require_config_version:
                    reasons.append(f"{pfx}missing_worker_config_version:{wid}")
                    worker_ok = False
            elif str(obs_cfg) != str(exp_cfg):
                reasons.append(
                    f"{pfx}worker_config_version_mismatch:{wid}(expected={exp_cfg},got={obs_cfg})"
                )
                worker_ok = False
        if expected_reset_seqs is not None:
            if wid not in expected_reset_seqs:
                reasons.append(f"{pfx}missing_expected_reset_seq:{wid}")
                worker_ok = False
            else:
                exp_seq = expected_reset_seqs[wid]
                if not isinstance(obs_reset_seq, int) or isinstance(obs_reset_seq, bool):
                    reasons.append(f"{pfx}missing_worker_reset_seq:{wid}")
                    worker_ok = False
                elif obs_reset_seq != exp_seq:
                    reasons.append(
                        f"{pfx}worker_reset_seq_mismatch:{wid}(expected={exp_seq},got={obs_reset_seq})"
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
                "reset_seq": obs_reset_seq,
                "allowed_cpus": ident.get("allowed_cpus"),
                "ok": worker_ok,
            }
        )

    return {
        "valid": len(reasons) == 0,
        "stage": stage,
        "reasons": reasons,
        "expected_count": len(expected_workers),
        "observed_count": sum(1 for w in observed_workers if w["observed_pid"] is not None),
        "distinct_pids": sorted(seen_pids),
        "workers": observed_workers,
    }


def validate_post_drain_snapshot_progression(
    *,
    expected_workers: Sequence[Mapping[str, Any]],
    window_snapshots_by_worker: Mapping[str, Mapping[str, Any] | None],
    post_drain_snapshots_by_worker: Mapping[str, Mapping[str, Any] | None],
) -> list[str]:
    """Verify every worker's post-drain snapshot is strictly newer than its window-end snapshot.

    Requires valid ``snapshot_seq`` on both snapshots with ``post_drain.snapshot_seq >
    window.snapshot_seq`` (does not require ``+1``), and checks that ``reset_seq``, ``pid``,
    ``generation``, ``accounting_mode``, and ``config_version`` did not drift between the two.
    """
    reasons: list[str] = []
    for exp in expected_workers:
        wid = str(exp["worker_id"])
        win_snap = window_snapshots_by_worker.get(wid)
        post_snap = post_drain_snapshots_by_worker.get(wid)
        win_ident = (
            win_snap.get("worker")
            if isinstance(win_snap, Mapping) and isinstance(win_snap.get("worker"), Mapping)
            else None
        )
        post_ident = (
            post_snap.get("worker")
            if isinstance(post_snap, Mapping) and isinstance(post_snap.get("worker"), Mapping)
            else None
        )
        if win_ident is None or post_ident is None:
            continue

        win_seq = win_ident.get("snapshot_seq")
        post_seq = post_ident.get("snapshot_seq")
        win_seq_ok = isinstance(win_seq, int) and not isinstance(win_seq, bool) and win_seq >= 1
        post_seq_ok = isinstance(post_seq, int) and not isinstance(post_seq, bool) and post_seq >= 1
        if not win_seq_ok:
            reasons.append(f"window:missing_worker_snapshot_seq:{wid}")
        if not post_seq_ok:
            reasons.append(f"post_drain:missing_worker_snapshot_seq:{wid}")
        if win_seq_ok and post_seq_ok:
            if post_seq == win_seq:
                reasons.append(
                    f"post_drain:duplicate_worker_snapshot_seq:{wid}"
                    f"(window={win_seq},post_drain={post_seq})"
                )
            elif post_seq < win_seq:
                reasons.append(
                    f"post_drain:regressed_worker_snapshot_seq:{wid}"
                    f"(window={win_seq},post_drain={post_seq})"
                )

        win_reset = win_ident.get("reset_seq")
        post_reset = post_ident.get("reset_seq")
        if (
            isinstance(win_reset, int)
            and not isinstance(win_reset, bool)
            and isinstance(post_reset, int)
            and not isinstance(post_reset, bool)
            and win_reset != post_reset
        ):
            reasons.append(
                f"post_drain:reset_seq_changed_since_window:{wid}"
                f"(window={win_reset},post_drain={post_reset})"
            )
        for field_name in ("pid", "generation", "accounting_mode", "config_version"):
            w_val = win_ident.get(field_name)
            p_val = post_ident.get(field_name)
            if w_val is not None and p_val is not None and w_val != p_val:
                reasons.append(
                    f"post_drain:{field_name}_changed_since_window:{wid}"
                    f"(window={w_val},post_drain={p_val})"
                )
    return reasons


def _sum_expected_worker_int(
    per_worker_telemetry: Mapping[str, Mapping[str, Any]],
    expected_worker_ids: Sequence[str],
    *path: str,
) -> int | None:
    """Sum an integer metric across ALL expected workers, returning ``None`` if any is missing."""
    if not expected_worker_ids:
        return None
    total = 0
    for wid in expected_worker_ids:
        cur: Any = per_worker_telemetry.get(wid)
        for key in path:
            if not isinstance(cur, Mapping):
                return None
            cur = cur.get(key)
        if not isinstance(cur, int) or isinstance(cur, bool):
            return None
        total += cur
    return total


def _empty_rss_summary() -> dict[str, Any]:
    return {
        "avg_mb": None,
        "peak_mb": None,
        "end_mb": None,
        "all_peak_mb": None,
        "steady_sample_count": 0,
        "sample_count": 0,
        "rss_shared_pages_note": RSS_SHARED_PAGES_NOTE,
    }


def aggregate_worker_telemetry(
    *,
    per_worker_telemetry: Mapping[str, Mapping[str, Any]],
    per_worker_rss: Mapping[str, Mapping[str, Any]] | None = None,
    per_worker_rss_timelines: Mapping[str, Sequence[tuple[float, float]]] | None = None,
    per_worker_queue_timelines: Mapping[str, Sequence[tuple[float, int]]] | None = None,
    synchronized_rss_snapshots: Sequence[tuple[float, Mapping[str, float | None]]] | None = None,
    synchronized_queue_snapshots: Sequence[tuple[float, Mapping[str, int | None]]] | None = None,
    expected_worker_ids: Sequence[str] | None = None,
    per_worker_warmup_idle_rss: Mapping[str, float | None] | None = None,
    win_start: float | None = None,
    win_end: float | None = None,
) -> dict[str, Any]:
    """Aggregate per-worker white-box telemetry using raw histograms and synchronized ticks."""
    wids = sorted(per_worker_telemetry.keys())
    exp_wids = list(expected_worker_ids) if expected_worker_ids is not None else wids
    if not wids:
        empty_rss = _empty_rss_summary()
        return {
            "cluster": {
                "worker_count": 0,
                "expected_worker_count": len(exp_wids),
                "total_cpu_sec": None,
                "cluster_cpu_percent": None,
                "avg_wall_sec": None,
                "min_wall_sec": None,
                "max_wall_sec": None,
                "merged_event_loop_lag_ms": None,
                "merged_request_pool_timings": None,
                "cluster_peak_log_qsize": None,
                "queue_depth_aligned": None,
                "cluster_warmup_idle_rss_mb": None,
                "cluster_rss": empty_rss,
                "rss_shared_pages_note": RSS_SHARED_PAGES_NOTE,
                "histograms": {},
            },
            "combined_telemetry": {},
            "cluster_rss": empty_rss,
            "cluster_warmup_idle_rss_mb": None,
        }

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
    req_max_sum = 0
    gen_max_sum = 0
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
        req_max_sum += int(rp.get("max_size", 0))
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

        uh = tel.get("upstream_http") or {}
        up_limit_sum += int(uh.get("limit", 0))

        gci = tel.get("gc") or {}
        if gci.get("enabled") is False:
            gc_enabled_all = False
        gc_pause_total += float(gci.get("pause_ms_total", 0.0))
        gc_pause_max = max(gc_pause_max, float(gci.get("pause_ms_max", 0.0)))
        if isinstance(gci.get("gen2"), Mapping):
            gc_gen2_runs += int(gci["gen2"].get("runs", 0))
            gc_gen2_max = max(gc_gen2_max, float(gci["gen2"].get("pause_ms_max", 0.0)))

    # Preserve None whenever any expected worker omits a gauge/counter (never zero-fill).
    req_in_use_sum = _sum_expected_worker_int(
        per_worker_telemetry, exp_wids, "db_pools", "request_pool", "in_use"
    )
    gen_in_use_sum = _sum_expected_worker_int(
        per_worker_telemetry, exp_wids, "db_pools", "general_pool", "in_use"
    )
    log_qsize_sum = _sum_expected_worker_int(per_worker_telemetry, exp_wids, "log_queue", "qsize")
    log_drops_win = _sum_expected_worker_int(
        per_worker_telemetry, exp_wids, "log_queue", "dropped_window"
    )
    log_failed_win = _sum_expected_worker_int(
        per_worker_telemetry, exp_wids, "log_queue", "failed_window"
    )
    log_drops_tot = _sum_expected_worker_int(
        per_worker_telemetry, exp_wids, "log_queue", "dropped_total"
    )
    log_failed_tot = _sum_expected_worker_int(
        per_worker_telemetry, exp_wids, "log_queue", "failed_total"
    )
    up_acq_sum = _sum_expected_worker_int(
        per_worker_telemetry, exp_wids, "upstream_http", "acquired"
    )

    merged_lag = merge_piecewise_histograms(lag_hists, fallback_summaries=lag_sums)
    merged_req_pool = {
        k: merge_piecewise_histograms(req_pool_hists[k], fallback_summaries=req_pool_sums[k])
        for k in ("acquire_wait_ms", "hold_time_ms", "sql_exec_ms")
    }
    merged_gen_pool = {
        k: merge_piecewise_histograms(gen_pool_hists[k], fallback_summaries=gen_pool_sums[k])
        for k in ("acquire_wait_ms", "hold_time_ms", "sql_exec_ms")
    }

    if synchronized_queue_snapshots is not None:
        q_peak_info = aggregate_synchronized_peaks(
            synchronized_queue_snapshots,
            expected_worker_ids=exp_wids,
            win_start=win_start,
            win_end=win_end,
        )
        cluster_peak_qsize: int | None = (
            round(q_peak_info["cluster_peak"]) if q_peak_info["cluster_peak"] is not None else None
        )
    elif per_worker_queue_timelines:
        q_peak_info = aggregate_concurrent_peaks(
            per_worker_queue_timelines,
            expected_worker_ids=exp_wids,
            win_start=win_start,
            win_end=win_end,
        )
        cluster_peak_qsize = (
            round(q_peak_info["cluster_peak"]) if q_peak_info["cluster_peak"] is not None else None
        )
    elif len(exp_wids) == 1 and len(wids) == 1:
        q_peak_info = None
        raw_pq = (per_worker_telemetry[wids[0]].get("log_queue") or {}).get("peak_qsize")
        cluster_peak_qsize = (
            raw_pq if isinstance(raw_pq, int) and not isinstance(raw_pq, bool) else log_qsize_sum
        )
    else:
        q_peak_info = None
        cluster_peak_qsize = None

    if synchronized_rss_snapshots is not None:
        steady_rss_info = aggregate_synchronized_peaks(
            synchronized_rss_snapshots,
            expected_worker_ids=exp_wids,
            win_start=win_start,
            win_end=win_end,
        )
        full_rss_info = aggregate_synchronized_peaks(
            synchronized_rss_snapshots,
            expected_worker_ids=exp_wids,
            win_start=None,
            win_end=None,
        )
    elif per_worker_rss_timelines:
        steady_rss_info = aggregate_concurrent_peaks(
            per_worker_rss_timelines,
            expected_worker_ids=exp_wids,
            win_start=win_start,
            win_end=win_end,
        )
        full_rss_info = aggregate_concurrent_peaks(
            per_worker_rss_timelines,
            expected_worker_ids=exp_wids,
            win_start=None,
            win_end=None,
        )
    else:
        steady_rss_info = None
        full_rss_info = None

    idle_vals = [
        float(v)
        for wid in exp_wids
        if isinstance((v := (per_worker_warmup_idle_rss or {}).get(wid)), (int, float)) and v > 0
    ]
    cluster_idle_rss = (
        round(sum(idle_vals), 2) if len(idle_vals) == len(exp_wids) and exp_wids else None
    )
    if full_rss_info is not None and full_rss_info["complete_ticks"] > 0:
        has_window_bounds = win_start is not None or win_end is not None
        has_steady = steady_rss_info is not None and steady_rss_info["complete_ticks"] > 0
        if has_window_bounds:
            # Never fall back to full-run peak when steady-window [T0, T1) has zero complete ticks.
            steady_avg = (
                round(float(steady_rss_info["cluster_avg"]), 2)
                if has_steady
                and steady_rss_info is not None
                and steady_rss_info["cluster_avg"] is not None
                else None
            )
            steady_peak = (
                round(float(steady_rss_info["cluster_peak"]), 2)
                if has_steady
                and steady_rss_info is not None
                and steady_rss_info["cluster_peak"] is not None
                else None
            )
        else:
            steady_avg = (
                round(float(full_rss_info["cluster_avg"]), 2)
                if full_rss_info["cluster_avg"] is not None
                else None
            )
            steady_peak = (
                round(float(full_rss_info["cluster_peak"]), 2)
                if full_rss_info["cluster_peak"] is not None
                else None
            )
        cluster_rss_summary: dict[str, Any] = {
            "avg_mb": steady_avg,
            "peak_mb": steady_peak,
            "end_mb": round(float(full_rss_info["cluster_end"]), 2)
            if full_rss_info["cluster_end"] is not None
            else None,
            "all_peak_mb": round(float(full_rss_info["cluster_peak"]), 2)
            if full_rss_info["cluster_peak"] is not None
            else None,
            "steady_sample_count": int(steady_rss_info["complete_ticks"])
            if steady_rss_info is not None
            else 0,
            "sample_count": int(full_rss_info["complete_ticks"]),
            "incomplete_ticks": int(full_rss_info["incomplete_ticks"]),
            "rss_shared_pages_note": RSS_SHARED_PAGES_NOTE,
        }
    elif per_worker_rss and len(exp_wids) == 1 and wids[0] in per_worker_rss:
        cluster_rss_summary = {
            **dict(per_worker_rss[wids[0]]),
            "rss_shared_pages_note": RSS_SHARED_PAGES_NOTE,
        }
    else:
        cluster_rss_summary = _empty_rss_summary()

    per_worker_peak_req = {
        w: int((per_worker_telemetry[w].get("db_pools") or {}).get("peak_request_in_use", 0))
        for w in wids
    }
    per_worker_peak_gen = {
        w: int((per_worker_telemetry[w].get("db_pools") or {}).get("peak_general_in_use", 0))
        for w in wids
    }
    single_exact = len(exp_wids) == 1 and len(wids) == 1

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
            "peak_request_in_use": per_worker_peak_req[wids[0]] if single_exact else None,
            "peak_general_in_use": per_worker_peak_gen[wids[0]] if single_exact else None,
            "per_worker_peak_request_in_use": per_worker_peak_req,
            "per_worker_peak_general_in_use": per_worker_peak_gen,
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
    window_ms: float | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Merge per-worker ``/__bench__/samples`` payloads with strict per-request PID attribution.

    Preserves exact ``elapsed_ms`` and phase boundaries (never overwriting steady-state
    samples with drain-phase points via coarse ``round(elapsed_ms / 1000)`` bucketing),
    and tracks exact per-request worker ownership for writes, charges, request_id mappings,
    and cancellations so split-brain or duplicate cross-worker writes fail accounting.
    """
    validation_reasons: list[str] = []
    if expected_workers is not None:
        val = validate_worker_snapshots(
            expected_workers=expected_workers,
            snapshots_by_worker=samples_by_worker,
            expected_accounting_mode=expected_accounting_mode,
            stage="samples",
        )
        validation_reasons.extend(val["reasons"])

    merged_us: dict[str, list[int]] = {}
    merged_writes: dict[str, int] = {}
    write_worker_by_rid: dict[str, str] = {}
    duplicate_worker_writes: list[str] = []
    merged_charges: dict[str, list[dict[str, Any]]] = {}
    charge_workers_by_cid: dict[str, set[str]] = {}
    merged_id_map: dict[str, list[str]] = {}
    map_workers_by_cid: dict[str, set[str]] = {}
    merged_busy: list[str] = []
    busy_workers_by_cid: dict[str, set[str]] = {}
    merged_cancelled: dict[str, dict[str, Any]] = {}
    cancel_workers_by_cid: dict[str, set[str]] = {}
    duplicate_worker_cancels: list[str] = []
    unattributed_charges = 0
    detail_enabled = True
    skip_log = False
    per_worker_summary: dict[str, dict[str, Any]] = {}
    per_worker_timelines: dict[str, list[dict[str, Any]]] = {}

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
                rid = str(req_id)
                if rid in merged_writes:
                    duplicate_worker_writes.append(rid)
                    validation_reasons.append(f"duplicate_worker_write:{rid}")
                merged_writes[rid] = int(ts)
                write_worker_by_rid[rid] = wid
        w_charges = sample.get("charges") or {}
        if isinstance(w_charges, Mapping):
            for cid_raw, entries in w_charges.items():
                cid = str(cid_raw)
                if isinstance(entries, list):
                    bucket = merged_charges.setdefault(cid, [])
                    for entry in entries:
                        if isinstance(entry, Mapping):
                            charge_workers_by_cid.setdefault(cid, set()).add(wid)
                            bucket.append(
                                {
                                    **dict(entry),
                                    "worker_id": wid,
                                    "worker_pid": sample.get("pid"),
                                }
                            )
        w_id_map = sample.get("request_id_map") or {}
        if isinstance(w_id_map, Mapping):
            for cid_raw, rids in w_id_map.items():
                cid = str(cid_raw)
                if isinstance(rids, list):
                    if rids:
                        map_workers_by_cid.setdefault(cid, set()).add(wid)
                    merged_id_map.setdefault(cid, []).extend(str(r) for r in rids)
        w_busy = sample.get("busy") or []
        if isinstance(w_busy, list):
            for b in w_busy:
                if b:
                    bs = str(b)
                    merged_busy.append(bs)
                    busy_workers_by_cid.setdefault(bs, set()).add(wid)
        w_cancelled = sample.get("cancelled") or {}
        if isinstance(w_cancelled, Mapping):
            for cid_raw, cinfo in w_cancelled.items():
                cid = str(cid_raw)
                if isinstance(cinfo, Mapping):
                    if cid in merged_cancelled:
                        duplicate_worker_cancels.append(cid)
                        validation_reasons.append(f"duplicate_worker_cancel:{cid}")
                    cancel_workers_by_cid.setdefault(cid, set()).add(wid)
                    merged_cancelled[cid] = {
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
            cleaned_pts: list[dict[str, Any]] = []
            for pt in w_tl:
                if not isinstance(pt, Mapping):
                    continue
                ems_raw = pt.get("elapsed_ms")
                if not isinstance(ems_raw, (int, float)) or isinstance(ems_raw, bool):
                    continue
                ems = int(ems_raw)
                phase_raw = pt.get("phase")
                if window_ms is not None:
                    # Enforce strict half-open [0, window_ms) steady boundary.
                    phase = "steady" if (0 <= ems < window_ms and phase_raw != "drain") else "drain"
                elif phase_raw in ("steady", "drain"):
                    phase = str(phase_raw)
                else:
                    phase = "steady"
                logs_obj = pt.get("logs")
                q_raw = logs_obj.get("queued") if isinstance(logs_obj, Mapping) else None
                queued_val = (
                    q_raw if isinstance(q_raw, int) and not isinstance(q_raw, bool) else None
                )
                persisted_raw = pt.get("persisted")
                scheduled_raw = pt.get("scheduled")
                reserved_raw = pt.get("reserved")
                cleaned_pts.append(
                    {
                        "elapsed_ms": ems,
                        "phase": phase,
                        "persisted": int(persisted_raw)
                        if isinstance(persisted_raw, int) and not isinstance(persisted_raw, bool)
                        else None,
                        "scheduled": int(scheduled_raw)
                        if isinstance(scheduled_raw, int) and not isinstance(scheduled_raw, bool)
                        else None,
                        "queued": queued_val,
                        "reserved": int(reserved_raw)
                        if isinstance(reserved_raw, int) and not isinstance(reserved_raw, bool)
                        else None,
                    }
                )
            per_worker_timelines[wid] = cleaned_pts

        per_worker_summary[wid] = {
            "worker_id": wid,
            "pid": sample.get("pid"),
            "generation": sample.get("generation"),
            "mode": sample.get("mode"),
            "writes_count": len(w_writes) if isinstance(w_writes, Mapping) else 0,
            "requests_mapped": len(w_id_map) if isinstance(w_id_map, Mapping) else 0,
            "charges_count": sum(len(v) for v in w_charges.values() if isinstance(v, list))
            if isinstance(w_charges, Mapping)
            else 0,
            "busy_count": len(w_busy) if isinstance(w_busy, list) else 0,
            "cancelled_count": len(w_cancelled) if isinstance(w_cancelled, Mapping) else 0,
        }

    # Align worker progress points on synchronized timestamps (never by list index or missing->0).
    expected_wids = (
        [str(w["worker_id"]) for w in expected_workers]
        if expected_workers is not None
        else sorted(per_worker_timelines)
    )
    merged_timeline: list[dict[str, Any]] = []
    if expected_wids and all(wid in per_worker_timelines for wid in expected_wids):
        max_tick_skew_ms = 250
        for phase in ("steady", "drain"):
            by_w_phase = {
                wid: sorted(
                    (p for p in per_worker_timelines[wid] if p["phase"] == phase),
                    key=lambda p: p["elapsed_ms"],
                )
                for wid in expected_wids
            }
            all_ems = sorted({p["elapsed_ms"] for pts in by_w_phase.values() for p in pts})
            anchors: list[int] = []
            for ems in all_ems:
                if not anchors or (ems - anchors[-1]) > max_tick_skew_ms:
                    anchors.append(ems)
            used_indices: dict[str, set[int]] = {wid: set() for wid in expected_wids}
            for ridx, anchor in enumerate(anchors):
                w_map: dict[str, dict[str, Any] | None] = {}
                complete_roster = True
                for wid in expected_wids:
                    best_i: int | None = None
                    best_dt: int | None = None
                    for idx, pt in enumerate(by_w_phase[wid]):
                        if idx in used_indices[wid]:
                            continue
                        dt = abs(pt["elapsed_ms"] - anchor)
                        if dt <= max_tick_skew_ms and (best_dt is None or dt < best_dt):
                            best_dt = dt
                            best_i = idx
                    if best_i is None:
                        w_map[wid] = None
                        complete_roster = False
                    else:
                        used_indices[wid].add(best_i)
                        w_map[wid] = by_w_phase[wid][best_i]

                present = [v for v in w_map.values() if v is not None]
                if not present:
                    continue
                if complete_roster and all(
                    v is not None and v["queued"] is not None for v in w_map.values()
                ):
                    queued_sum: int | None = sum(int(v["queued"]) for v in present)
                else:
                    queued_sum = None
                persisted_sum = (
                    sum(int(v["persisted"]) for v in present)
                    if complete_roster
                    and all(v is not None and v["persisted"] is not None for v in w_map.values())
                    else None
                )
                scheduled_sum = (
                    sum(int(v["scheduled"]) for v in present)
                    if complete_roster
                    and all(v is not None and v["scheduled"] is not None for v in w_map.values())
                    else None
                )
                reserved_sum = (
                    sum(int(v["reserved"]) for v in present)
                    if complete_roster
                    and all(v is not None and v["reserved"] is not None for v in w_map.values())
                    else None
                )
                merged_timeline.append(
                    {
                        "elapsed_ms": max(v["elapsed_ms"] for v in present),
                        "phase": phase,
                        "round_index": ridx,
                        "complete_roster": complete_roster,
                        "persisted": persisted_sum,
                        "scheduled": scheduled_sum,
                        "logs": {"queued": queued_sum},
                        "reserved": reserved_sum,
                        "workers": w_map,
                    }
                )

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
        "worker_attribution": {
            "write_worker_by_rid": write_worker_by_rid,
            "map_workers_by_cid": {k: sorted(v) for k, v in map_workers_by_cid.items()},
            "charge_workers_by_cid": {k: sorted(v) for k, v in charge_workers_by_cid.items()},
            "busy_workers_by_cid": {k: sorted(v) for k, v in busy_workers_by_cid.items()},
            "cancel_workers_by_cid": {k: sorted(v) for k, v in cancel_workers_by_cid.items()},
            "duplicate_worker_writes": duplicate_worker_writes,
            "duplicate_worker_cancels": duplicate_worker_cancels,
            "expected_worker_ids": expected_wids,
        },
    }
    return merged, validation_reasons


class MultiRssPoller:
    """Poll RSS (MiB) of multiple worker PIDs as synchronized tick snapshots on one clock."""

    def __init__(self, pids_by_worker: Mapping[str, int], interval_sec: float = 0.5) -> None:
        self._pids = dict(pids_by_worker)
        self._interval = max(0.05, float(interval_sec))
        self._stop = threading.Event()
        self._start_mono = 0.0
        self._samples: dict[str, list[tuple[float, float]]] = {wid: [] for wid in self._pids}
        self._snapshots: list[tuple[float, dict[str, float | None]]] = []
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _sample_once(self) -> None:
        ts = time.monotonic() - self._start_mono
        snap: dict[str, float | None] = {}
        for wid, pid in self._pids.items():
            val = harness._sample_rss_mb(pid)
            snap[wid] = val
            if val is not None:
                self._samples[wid].append((ts, val))
        self._snapshots.append((ts, snap))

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
                    "avg_mb": None,
                    "peak_mb": None,
                    "end_mb": None,
                    "all_peak_mb": None,
                    "steady_sample_count": 0,
                    "sample_count": 0,
                }
                continue
            all_v = [v for _, v in pts]
            has_bounds = win_start is not None and win_end is not None
            win_v = [v for ts, v in pts if win_start <= ts < win_end] if has_bounds else all_v
            summaries[wid] = {
                "avg_mb": round(sum(win_v) / len(win_v), 2) if win_v else None,
                "peak_mb": round(max(win_v), 2) if win_v else None,
                "end_mb": round(all_v[-1], 2),
                "all_peak_mb": round(max(all_v), 2),
                "steady_sample_count": len(win_v),
                "sample_count": len(all_v),
            }
        return summaries, {wid: list(pts) for wid, pts in self._samples.items()}

    def synchronized_snapshots(self) -> list[tuple[float, dict[str, float | None]]]:
        """Return synchronized per-tick RSS snapshots across all workers."""
        return list(self._snapshots)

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
                expected_gen = 1
                obs_wid = ident.get("worker_id")
                obs_pid = ident.get("pid")
                obs_gen = ident.get("generation")
                obs_mode = ident.get("accounting_mode")
                obs_cfg = ident.get("config_version")
                if obs_wid != wid:
                    raise RuntimeError(
                        f"worker {wid} worker_id mismatch at startup: got {obs_wid!r}"
                    )
                if obs_pid != proc.pid:
                    raise RuntimeError(
                        f"worker {wid} PID mismatch: spawned {proc.pid}, telemetry reported {obs_pid}"
                    )
                if proc.pid in seen_pids:
                    raise RuntimeError(f"duplicate worker PID detected across cluster: {proc.pid}")
                seen_pids.add(proc.pid)
                if obs_gen != expected_gen:
                    raise RuntimeError(
                        f"worker {wid} (pid={proc.pid}) generation mismatch at startup: "
                        f"expected {expected_gen}, got {obs_gen!r}"
                    )
                if str(obs_mode or "") != expected_accounting_mode:
                    raise RuntimeError(
                        f"worker {wid} (pid={proc.pid}) accounting mode mismatch: "
                        f"expected {expected_accounting_mode!r}, got {obs_mode!r}"
                    )
                if str(obs_cfg or "") != config_version:
                    raise RuntimeError(
                        f"worker {wid} (pid={proc.pid}) config_version mismatch at startup: "
                        f"expected {config_version!r}, got {obs_cfg!r}"
                    )
                port = int(url.rsplit(":", 1)[1])
                handles.append(
                    WorkerHandle(
                        worker_id=wid,
                        url=url,
                        port=port,
                        pid=proc.pid,
                        generation=expected_gen,
                        config_version=config_version,
                        accounting_mode=expected_accounting_mode,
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
            stage="begin",
        )
        if not val["valid"]:
            raise RuntimeError(f"worker begin_all validation failed: {val['reasons']}")
        return {k: v for k, v in res.items() if isinstance(v, dict)}

    def reset_all(
        self,
        *,
        expected_accounting_mode: str | None = None,
        expected_config_version: str | None = None,
    ) -> tuple[dict[str, dict[str, Any] | None], dict[str, str], float]:
        """Reset white-box telemetry across all workers concurrently and validate responses."""
        res, errs, skew = self._fanout("/__bench__/reset", method="POST", timeout=15.0)
        if not errs and (
            expected_accounting_mode is not None or expected_config_version is not None
        ):
            val = validate_worker_snapshots(
                expected_workers=self.expected_roster(),
                snapshots_by_worker=res,
                expected_accounting_mode=expected_accounting_mode,
                expected_config_version=expected_config_version,
                stage="reset",
                require_config_version=expected_config_version is not None,
            )
            if not val["valid"]:
                for r in val["reasons"]:
                    errs[r] = "reset_validation_failed"
        return res, errs, skew

    def telemetry_all(self) -> tuple[dict[str, dict[str, Any] | None], dict[str, str], float]:
        """Fetch white-box telemetry across all workers concurrently."""
        return self._fanout("/__bench__/telemetry", method="GET", timeout=15.0)

    def progress_all(
        self, *, phase: str = "steady"
    ) -> tuple[dict[str, dict[str, Any] | None], dict[str, str], float]:
        """Fetch log/ledger drain progress across all workers concurrently."""
        return self._fanout(f"/__bench__/progress?phase={phase}", method="GET", timeout=10.0)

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


class ClusterQueueDepthPoller:
    """Poll ``/__bench__/progress`` across all workers on one shared monotonic clock."""

    def __init__(
        self,
        cluster: WorkerCluster,
        *,
        interval_sec: float = 1.0,
        expected_accounting_mode: str | None = None,
        ramp_sec: float = 0.0,
        duration_sec: float | None = None,
    ) -> None:
        self._cluster = cluster
        self._interval_sec = max(0.05, float(interval_sec))
        self._expected_accounting_mode = expected_accounting_mode
        self._ramp_sec = max(0.0, float(ramp_sec))
        self._duration_sec = float(duration_sec) if duration_sec is not None else None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._t0 = 0.0
        self._start_unix_s = 0.0
        self._samples: dict[str, list[tuple[float, int]]] = {
            w.worker_id: [] for w in cluster.workers
        }
        self._snapshots: list[tuple[float, dict[str, int | None]]] = []
        self._validation_errors: list[str] = []

    def _phase_for_elapsed(self, elapsed: float) -> str:
        if elapsed < self._ramp_sec:
            return "ramp"
        if self._duration_sec is not None and elapsed >= (self._ramp_sec + self._duration_sec):
            return "drain"
        return "steady"

    def start(self) -> None:
        """Start polling in a daemon thread."""
        self._start_unix_s = time.time()
        self._t0 = time.monotonic()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    @property
    def start_unix_s(self) -> float:
        """Wall-clock time at which polling started."""
        return self._start_unix_s

    def _run(self) -> None:
        roster = self._cluster.expected_roster()
        while not self._stop.wait(self._interval_sec):
            elapsed = time.monotonic() - self._t0
            poll_phase = self._phase_for_elapsed(elapsed)
            progs, errs, _ = self._cluster.progress_all(phase=poll_phase)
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
        """Stop polling; return the window's cluster totals and per-worker samples."""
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
        """Return every tick with the queue depth each worker reported."""
        return list(self._snapshots)

    def validation_errors(self) -> list[str]:
        """Return the distinct worker and snapshot errors seen while polling."""
        return list(dict.fromkeys(self._validation_errors))
