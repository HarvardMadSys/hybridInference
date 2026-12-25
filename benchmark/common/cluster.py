"""Process lifecycle management, Go engine resolution/verification, CPU pinning, and RSS metrics."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import statistics
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from benchmark.common import harness
from benchmark.common.config import ConfigError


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
