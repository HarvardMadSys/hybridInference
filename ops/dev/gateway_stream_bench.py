#!/usr/bin/env python3
"""Issue #2118 Phase 1 streaming capacity benchmark orchestrator for HybridInference.

Runs a reproducible single-worker streaming concurrency ladder against a local
paced Go mock upstream and a worktree-isolated PostgreSQL database (auth,
accounting, and request logging all enabled):

    uv run python ops/dev/gateway_stream_bench.py \
        --mode regression --loop uvloop --http httptools \
        --concurrencies 64,96,128,192,256 --ttft-ms 200 --frame-interval-ms 25 \
        --frames 400 --ramp-sec 15 --duration-sec 60 --repeats 3
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import platform
import re
import resource
import secrets
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Literal

REPO_ROOT = Path(__file__).resolve().parents[2]
for candidate in (str(REPO_ROOT / "apps" / "backend"), str(REPO_ROOT)):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

BENCH_DB_HOST, BENCH_DB_PORT = "127.0.0.1", 54329
BENCH_DB_USER, BENCH_DB_PASSWORD = "postgres", "postgres"
BENCH_MODEL_ID, BENCH_UPSTREAM_MODEL = "bench-chat", "bench-upstream"
BENCH_UPSTREAM_KEY = "bench-upstream-local-key"

GO_ENGINE_SRC = REPO_ROOT / "ops" / "dev" / "gateway_stream_bench_engine.go"
GATEWAY_RUNNER_SRC = REPO_ROOT / "ops" / "dev" / "bench_gateway_runner.py"
TEST_DB_LOCAL_SH = REPO_ROOT / "ops" / "dev" / "test-db-local.sh"


def default_bench_db_name(repo_root: Path = REPO_ROOT) -> str:
    """Derive a worktree-unique PostgreSQL database name containing ``_test_``."""
    return f"hi_bench_{hashlib.sha1(str(repo_root.resolve()).encode()).hexdigest()[:10]}_test_db"


def _validate_db_name(db_name: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_]+", db_name) or "_test_" not in db_name:
        raise ValueError(
            f"benchmark DB name {db_name!r} must use [A-Za-z0-9_] and contain '_test_'"
        )
    return db_name


def raise_nofile_limit(target: int = 65536) -> tuple[int, int]:
    """Raise RLIMIT_NOFILE soft limit so 1K+ dual-sided sockets fit."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    new_soft = max(soft, target) if hard == resource.RLIM_INFINITY else min(hard, max(soft, target))
    if new_soft > soft:
        resource.setrlimit(resource.RLIMIT_NOFILE, (new_soft, hard))
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    return soft, hard


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http_json(url: str, *, method: str = "GET", timeout: float = 15.0) -> dict[str, Any]:
    with urllib.request.urlopen(
        urllib.request.Request(url, method=method), timeout=timeout
    ) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _wait_http_ok(
    url: str, *, timeout_sec: float = 45.0, proc: subprocess.Popen[Any] | None = None
) -> None:
    deadline, last_err = time.monotonic() + timeout_sec, None
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"subprocess exited early ({proc.returncode}) waiting for {url}")
        try:
            with urllib.request.urlopen(url, timeout=2.0) as resp:
                if resp.status == 200:
                    return
        except (OSError, urllib.error.URLError) as exc:
            last_err = exc
        time.sleep(0.15)
    raise TimeoutError(f"timed out waiting for {url}: {last_err}")


def _sample_rss_mb(pid: int) -> float | None:
    try:
        out = subprocess.check_output(
            ["ps", "-o", "rss=", "-p", str(pid)], stderr=subprocess.DEVNULL, text=True
        ).strip()
        return round(int(out) / 1024.0, 2) if out else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


class _RssPoller:
    """Poll timestamped RSS (MiB) of a child PID aligned to the steady-state window."""

    def __init__(self, pid: int, interval_sec: float = 0.5) -> None:
        self._pid, self._interval, self._stop = pid, interval_sec, threading.Event()
        self._start_mono, self._samples = 0.0, []
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            if (val := _sample_rss_mb(self._pid)) is not None:
                self._samples.append((time.monotonic() - self._start_mono, val))
            self._stop.wait(self._interval)

    def start(self) -> None:
        self._start_mono = time.monotonic()
        self._thread.start()

    def stop(
        self, *, win_start: float | None = None, win_end: float | None = None
    ) -> dict[str, float]:
        self._stop.set()
        self._thread.join(timeout=2.0)
        if (val := _sample_rss_mb(self._pid)) is not None:
            self._samples.append((time.monotonic() - self._start_mono, val))
        if not self._samples:
            return {"avg_mb": 0.0, "peak_mb": 0.0, "end_mb": 0.0, "all_peak_mb": 0.0}
        all_v = [v for _, v in self._samples]
        win_v = (
            [v for ts, v in self._samples if win_start <= ts <= win_end]
            if (win_start is not None and win_end is not None)
            else all_v
        )
        win_v = win_v or all_v
        return {
            "avg_mb": round(sum(win_v) / len(win_v), 2),
            "peak_mb": round(max(win_v), 2),
            "end_mb": round(all_v[-1], 2),
            "all_peak_mb": round(max(all_v), 2),
        }


def compile_go_engine(dst_dir: Path) -> Path:
    """Compile the self-contained Go mock+load engine into *dst_dir*."""
    binary = dst_dir / "gateway_stream_bench_engine"
    subprocess.run(
        ["go", "build", "-o", str(binary), str(GO_ENGINE_SRC)], check=True, cwd=str(REPO_ROOT)
    )
    return binary


def prepare_benchmark_database(db_name: str) -> None:
    """Ensure local test Postgres is up and migrate the isolated benchmark DB."""
    _validate_db_name(db_name)
    subprocess.run(["bash", str(TEST_DB_LOCAL_SH), "up"], check=True, cwd=str(REPO_ROOT))
    _migrate_db(db_name)


def _migrate_db(db_name: str) -> None:
    from tests.fixtures.postgres import FENCE_SECRET

    _validate_db_name(db_name)
    env = {
        **os.environ,
        "TEST_DB_HOST": BENCH_DB_HOST,
        "TEST_DB_PORT": str(BENCH_DB_PORT),
        "TEST_DB_USER": BENCH_DB_USER,
        "TEST_DB_PASSWORD": BENCH_DB_PASSWORD,
        "TEST_DB_NAME": db_name,
        "TEST_DB_REQUIRED": "1",
        "ERASURE_FENCE_SECRET": FENCE_SECRET,
    }
    subprocess.run(
        [sys.executable, "-m", "tests.fixtures.postgres", "prepare", "--workers", "1"],
        check=True,
        cwd=str(REPO_ROOT),
        env=env,
    )


async def _seed_db(
    *,
    db_name: str,
    mock_url: str,
    num_accounts: int,
    api_key_secret: str,
    jwt_secret: str,
    keys_path: Path,
    price_per_million: str = "0.000001",
    fault_models: bool = False,
    stream_usage: bool = False,
    single_project: bool = False,
) -> None:
    import asyncpg

    from serving.config.app_config_store import AppConfigStore, ConfigRow
    from serving.config.settings import get_settings
    from serving.servers.auth import encrypt_api_key, generate_api_key, hash_api_key
    from serving.storage.postgres_operational import PostgresOperationalStore
    from serving.utils.jwt import generate_ulid
    from tests.fixtures.postgres import FENCE_SECRET

    os.environ.update(
        {
            "API_KEY_SECRET": api_key_secret,
            "JWT_SECRET_KEY": jwt_secret,
            "ERASURE_FENCE_SECRET": FENCE_SECRET,
        }
    )
    get_settings.cache_clear()
    _ = get_settings()

    pool = await asyncpg.create_pool(
        host=BENCH_DB_HOST,
        port=BENCH_DB_PORT,
        user=BENCH_DB_USER,
        password=BENCH_DB_PASSWORD,
        database=db_name,
        min_size=1,
        max_size=4,
    )
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                "TRUNCATE TABLE api_logs, user_daily_cost, api_keys, users RESTART IDENTITY CASCADE"
            )
        catalog = {
            "models": [
                {
                    "id": BENCH_MODEL_ID,
                    "name": "Benchmark Streaming Chat",
                    "provider": "openai_compat",
                    "required_role": "free",
                    "context_length": 131072,
                    "max_output_length": 16384,
                    "supports_tools": True,
                    "supports_structured_output": True,
                    "supported_params": [
                        "temperature",
                        "top_p",
                        "max_tokens",
                        "stop",
                        "stream_options",
                    ],
                    "input_modalities": ["text"],
                    "output_modalities": ["text"],
                    "pricing": {
                        "prompt": price_per_million,
                        "completion": price_per_million,
                        "image": "0",
                        "request": "0",
                    },
                    "route": [
                        {
                            "kind": "openai_compat",
                            "weight": 1.0,
                            "base_url": mock_url,
                            "api_key": "${BENCH_UPSTREAM_API_KEY}",
                            "provider_model_id": BENCH_UPSTREAM_MODEL,
                            "deployment_type": "self_hosted",
                        }
                    ],
                }
            ]
        }
        if stream_usage:
            catalog["models"][0]["route"][0]["include_usage_in_stream"] = True
        if fault_models:
            model = catalog["models"][0]
            model["supported_params"].append("response_format")
            route = model["route"][0]
            catalog["models"].append(
                {
                    **model,
                    "id": "bench-fallback",
                    "route": [
                        {**route, "provider_model_id": "bench-primary", "weight": 0.999999},
                        {
                            **route,
                            "base_url": mock_url + "/secondary",
                            "provider_model_id": "bench-secondary",
                            "weight": 0.000001,
                        },
                    ],
                }
            )
        policy = {
            "default_router": "fixed",
            "timeout": 120,
            "health_check": 300,
            "local_deployment": [],
            "remote_deployment": [],
        }
        await AppConfigStore(pool).write(
            [
                ConfigRow(key="MODEL_CATALOG", value=json.dumps(catalog), source="admin"),
                ConfigRow(key="ROUTING_POLICY", value=json.dumps(policy), source="admin"),
                ConfigRow(
                    key="BENCH_UPSTREAM_API_KEY",
                    value=BENCH_UPSTREAM_KEY,
                    secret=True,
                    source="admin",
                ),
                ConfigRow(key="API_KEY_SECRET", value=api_key_secret, secret=True, source="admin"),
                ConfigRow(key="JWT_SECRET_KEY", value=jwt_secret, secret=True, source="admin"),
            ]
        )

        if fault_models:
            await AppConfigStore(pool).write(
                [ConfigRow(key="UPSTREAM_COMPLETION_TIMEOUT_S", value="1", source="admin")]
            )
        op_store = PostgresOperationalStore(pool, fence_secret=FENCE_SECRET)
        dummy_pw = "$2b$04$benchmarkplaceholderhashvalue000000000000000000000000"
        keys: list[str] = []
        for idx in range(num_accounts):
            if not single_project or idx == 0:
                uid = generate_ulid()
                await op_store.create_user(
                    user_id=uid,
                    email=f"bench-user-{idx:04d}@bench.local",
                    password_hash=dummy_pw,
                    user_name=f"bench-{idx:04d}",
                    email_verified=True,
                    status="active",
                )
            raw_key = generate_api_key()
            await op_store.create_key(
                key_hash=hash_api_key(raw_key),
                key_prefix=raw_key[:12],
                user_id=uid,
                user_name=f"bench-{idx:04d}",
                quota_daily_cost_usd=100_000.0,
                api_key_encrypted=encrypt_api_key(raw_key),
                name=f"bench-key-{idx:04d}",
            )
            keys.append(raw_key)
        with os.fdopen(
            os.open(str(keys_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
            "w",
            encoding="utf-8",
        ) as fh:
            fh.write("\n".join(keys) + "\n")
    finally:
        await pool.close()


def _wait_idle(mock_url: str, gw_url: str | None = None, timeout_sec: float = 15.0) -> None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        try:
            if (
                int(_http_json(f"{mock_url}/__mock__/stats", timeout=2.0).get("active_streams", 0))
                != 0
            ):
                time.sleep(0.1)
                continue
            if gw_url is None:
                return
            tel = _http_json(f"{gw_url}/__bench__/telemetry", timeout=3.0)
            if (
                int(tel.get("log_queue", {}).get("qsize", 0)) == 0
                and int((tel.get("db_pools", {}).get("request_pool") or {}).get("in_use", 0)) == 0
                and int(tel.get("upstream_http", {}).get("acquired", 0)) == 0
            ):
                return
        except OSError:
            pass
        time.sleep(0.15)


def _run_load(
    engine_bin: Path, target_url: str, mock_url: str, model: str, **flags: Any
) -> dict[str, Any]:
    cmd = [str(engine_bin), "load", "--url", target_url, "--mock-url", mock_url, "--model", model]
    for key, val in flags.items():
        if val is not None and val != 0 and val != "":
            cmd.extend([f"--{key.replace('_', '-')}", str(val)])
        elif key in ("ramp_sec",) and val == 0:
            cmd.extend(["--ramp-sec", "0"])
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
        if isinstance(agg_tel.get("log_queue"), dict) and "dropped_window" in agg_tel["log_queue"]:
            agg_tel["log_queue"]["dropped_window"] = max(
                int(t["telemetry"].get("log_queue", {}).get("dropped_window", 0)) for t in trials
            )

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
            [float(t["telemetry"].get("rusage", {}).get("cpu_percent", 0.0)) for t in trials]
        ),
        "loop_lag_p99_ms": _spread(
            [float(t["telemetry"].get("event_loop_lag_ms", {}).get("p99", 0.0)) for t in trials]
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
    log_q = tel.get("log_queue", {})
    log_drops = int(log_q.get("dropped_window", log_q.get("dropped_total", 0)))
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

    hints: list[str] = []
    if reasons:
        cpu_pct = float(tel.get("rusage", {}).get("cpu_percent", 0.0))
        lag_p99 = float(tel.get("event_loop_lag_ms", {}).get("p99", 0.0))
        db = tel.get("db_pools", {})
        req_in, req_max = (
            int(db.get("peak_request_in_use", 0)),
            int((db.get("request_pool") or {}).get("max_size", 0)),
        )
        busy_503 = int(db.get("database_busy_errors", 0))
        rt = db.get("request_pool_timings") or {}
        w, h, rtt = (
            float((rt.get(k) or {}).get("p99", 0.0))
            for k in ("acquire_wait_ms", "hold_time_ms", "sql_exec_ms")
        )
        gc_info = tel.get("gc", {})
        gc_max = float(gc_info.get("pause_ms_max", 0.0))
        g2_max = (
            float(gc_info["gen2"].get("pause_ms_max", 0.0))
            if isinstance(gc_info.get("gen2"), dict)
            else 0.0
        )
        if cpu_pct >= 85.0:
            hints.append(f"single-worker CPU saturated ({cpu_pct:.1f}%)")
        if lag_p99 >= 20.0:
            hints.append(f"event-loop lag elevated (P99={lag_p99:.1f}ms)")
        if busy_503 > 0:
            hints.append(
                f"DatabaseBusyError 503s={busy_503} (client-observed PG req_pool wait={w:.1f}ms, hold={h:.1f}ms, query_rtt={rtt:.1f}ms)"
            )
        elif req_max > 0 and req_in >= req_max and w >= 20.0:
            hints.append(
                f"PG request_pool saturated ({req_in}/{req_max}, client-observed wait={w:.1f}ms, hold={h:.1f}ms, query_rtt={rtt:.1f}ms)"
            )
        elif req_max > 0 and req_in >= req_max:
            hints.append(f"PG request_pool hit max ({req_in}/{req_max})")
        if gc_max >= 20.0:
            hints.append(f"GC pause spike (max={gc_max:.1f}ms, gen2_max={g2_max:.1f}ms)")
        if log_drops > 0:
            hints.append(f"request-log queue overflowed ({log_drops} dropped)")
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
        pg_cell = (
            "/".join(
                f"{float((pt.get(k) or {}).get('p99', 0.0)):.1f}"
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
            gc_cell = f"{float(gci.get('pause_ms_max', 0.0)):.1f}/{float(gci['gen2'].get('pause_ms_max', 0.0)):.1f} (g2={int(gci['gen2'].get('runs', 0))})"
        else:
            gc_cell = f"{float(gci.get('pause_ms_max', 0.0)):.1f}"
        busy = int((tel.get("db_pools") or {}).get("database_busy_errors", 0))
        lines.append(
            f"| {c} |{pv} {ld['avg_active_streams']:.1f}/{ld['peak_active_streams']} | {ld.get('streams_completed', 0)}/{ld.get('requests_started', 0)} | "
            f"{ttft} | {ld['itl_ms']['p99']:.2f} | {ld['delivered_frames_per_sec']:,.1f} | {tel['rusage']['cpu_percent']:.1f}% | "
            f"{rss['peak_mb']:.1f} | {tel['event_loop_lag_ms']['p99']:.2f} | {pg_cell} | {gc_cell} | {busy}/{ld['error_rate'] * 100:.2f}% |"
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


def _terminate(proc: subprocess.Popen[Any] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def _start_mock(
    engine_bin: Path, tmpdir: Path, args: argparse.Namespace
) -> tuple[subprocess.Popen[Any], str]:
    addr_file = tmpdir / "mock.addr"
    proc = subprocess.Popen(
        [
            str(engine_bin),
            "mock",
            "--addr",
            "127.0.0.1:0",
            "--addr-file",
            str(addr_file),
            "--ttft-ms",
            str(args.ttft_ms),
            "--frame-interval-ms",
            str(args.frame_interval_ms),
            "--frames",
            str(args.frames),
            "--expected-model",
            BENCH_UPSTREAM_MODEL,
        ],
        stdout=subprocess.DEVNULL,
        stderr=sys.stderr,
    )
    deadline = time.monotonic() + 15.0
    while not addr_file.exists() or not addr_file.read_text(encoding="utf-8").strip():
        if proc.poll() is not None:
            raise RuntimeError(f"mock provider exited early ({proc.returncode})")
        if time.monotonic() > deadline:
            raise TimeoutError("mock provider did not write addr-file")
        time.sleep(0.05)
    url = f"http://{addr_file.read_text(encoding='utf-8').strip()}"
    _wait_http_ok(f"{url}/health", proc=proc)
    return proc, url


def _start_gateway(
    tmpdir: Path, db_name: str, api_key_secret: str, jwt_secret: str, args: argparse.Namespace
) -> tuple[subprocess.Popen[Any], str, dict[str, Any]]:
    from tests.fixtures.postgres import FENCE_SECRET

    gw_port = _find_free_port()
    gw_url = f"http://127.0.0.1:{gw_port}"
    gw_env = {
        **os.environ,
        "DB_ENABLED": "true",
        "DB_HOST": BENCH_DB_HOST,
        "DB_PORT": str(BENCH_DB_PORT),
        "DB_NAME": db_name,
        "DB_USER": BENCH_DB_USER,
        "DB_PASSWORD": BENCH_DB_PASSWORD,
        "USER_AUTH_ENABLED": "true",
        "API_KEY_SECRET": api_key_secret,
        "JWT_SECRET_KEY": jwt_secret,
        "ERASURE_FENCE_SECRET": FENCE_SECRET,
        "DB_STORE_FULL_CONTENT": "true" if args.store_full_content else "false",
        "LOG_LEVEL": "WARNING",
    }
    cmd = [
        sys.executable,
        str(GATEWAY_RUNNER_SRC),
        "--host",
        "127.0.0.1",
        "--port",
        str(gw_port),
        "--backlog",
        "4096",
        "--loop",
        args.loop,
        "--http",
        args.http,
        *(["--disable-gc"] if args.disable_gc else []),
    ]
    if getattr(args, "request_probe", None):
        cmd.extend(
            ["--request-probe", args.request_probe, "--request-pool", str(args.request_pool)]
        )
    log_path = tmpdir / "gateway.log"
    with log_path.open("w", encoding="utf-8") as fh:
        proc = subprocess.Popen(
            cmd, cwd=str(REPO_ROOT), env=gw_env, stdout=fh, stderr=subprocess.STDOUT
        )
        try:
            _wait_http_ok(f"{gw_url}/health", timeout_sec=60.0, proc=proc)
        except Exception:
            fh.flush()
            raise RuntimeError(
                f"gateway failed to boot:\n{log_path.read_text(encoding='utf-8')[-2000:]}"
            ) from None
    return proc, gw_url, (_http_json(f"{gw_url}/__bench__/telemetry").get("runtime") or {})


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
    p.add_argument("--accounts", type=int, default=512)
    p.add_argument("--prompt-bytes", type=int, default=256)
    p.add_argument("--loop", choices=("uvloop", "asyncio", "auto"), default="uvloop")
    p.add_argument("--http", choices=("httptools", "h11", "auto"), default="httptools")
    p.add_argument("--disable-gc", action="store_true")
    p.add_argument("--db-name", default=None)
    p.add_argument("--store-full-content", action="store_true")
    p.add_argument("--skip-direct", action="store_true")
    p.add_argument("--skip-disconnect", action="store_true")
    p.add_argument("--output", type=Path)
    args = p.parse_args()

    concurrencies = [int(x.strip()) for x in args.concurrencies.split(",") if x.strip()]
    if not concurrencies or any(c <= 0 for c in concurrencies) or args.repeats < 1:
        raise SystemExit("--concurrencies must be positive ints and --repeats >= 1")
    db_name = _validate_db_name(args.db_name or default_bench_db_name())
    soft_fd, hard_fd = raise_nofile_limit(65536)
    max_c = max(concurrencies)
    if soft_fd < max(256, max_c * 2 + 256):
        raise SystemExit(f"RLIMIT_NOFILE soft={soft_fd} hard={hard_fd} too low for C={max_c}")

    num_accounts = max(args.accounts, (max_c // 2) + 32)
    api_key_secret, jwt_secret = secrets.token_hex(24), secrets.token_hex(24)
    common = {
        "frames": args.frames,
        "frame_interval_ms": args.frame_interval_ms,
        "ramp_sec": args.ramp_sec,
        "duration_sec": args.duration_sec,
        "drain_timeout_sec": args.drain_timeout_sec,
        "prompt_bytes": args.prompt_bytes,
    }

    with tempfile.TemporaryDirectory(prefix="hi-stream-bench-") as tmp_str:
        tmpdir = Path(tmp_str)
        engine_bin = compile_go_engine(tmpdir)
        prepare_benchmark_database(db_name)
        mock_proc = gw_proc = None
        try:
            mock_proc, mock_url = _start_mock(engine_bin, tmpdir, args)
            keys_file = tmpdir / "keys.txt"
            asyncio.run(
                _seed_db(
                    db_name=db_name,
                    mock_url=mock_url,
                    num_accounts=num_accounts,
                    api_key_secret=api_key_secret,
                    jwt_secret=jwt_secret,
                    keys_path=keys_file,
                )
            )

            direct = None
            if not args.skip_direct:
                direct = _run_load(
                    engine_bin,
                    mock_url,
                    mock_url,
                    BENCH_UPSTREAM_MODEL,
                    concurrency=max_c,
                    **common,
                )
                _wait_idle(mock_url)

            gw_proc, gw_url, gw_rt = _start_gateway(
                tmpdir, db_name, api_key_secret, jwt_secret, args
            )
            print(
                f"[bench] gateway ready at {gw_url} (loop={gw_rt.get('event_loop_class')}, gc={gw_rt.get('gc_enabled')})",
                file=sys.stderr,
            )
            _run_load(
                engine_bin,
                gw_url,
                mock_url,
                BENCH_MODEL_ID,
                keys_file=keys_file,
                concurrency=4,
                frames=20,
                frame_interval_ms=10.0,
                ramp_sec=0,
                duration_sec=2.0,
                drain_timeout_sec=10.0,
                prompt_bytes=args.prompt_bytes,
            )
            _wait_idle(mock_url, gw_url)

            rungs: list[dict[str, Any]] = []
            for conc in concurrencies:
                trials: list[dict[str, Any]] = []
                for rep in range(args.repeats):
                    _wait_idle(mock_url, gw_url)
                    tag = f" [{rep + 1}/{args.repeats}]" if args.repeats > 1 else ""
                    poller = _RssPoller(gw_proc.pid)
                    poller.start()
                    ld = _run_load(
                        engine_bin,
                        gw_url,
                        mock_url,
                        BENCH_MODEL_ID,
                        keys_file=keys_file,
                        concurrency=conc,
                        telemetry_url=gw_url,
                        **common,
                    )
                    rss = poller.stop(
                        win_start=args.ramp_sec, win_end=args.ramp_sec + args.duration_sec
                    )
                    tel = ld.pop("window_telemetry", None)
                    post_tel = ld.pop("post_drain_telemetry", None)
                    if not isinstance(tel, dict):
                        tel = _http_json(f"{gw_url}/__bench__/telemetry")
                    trials.append(
                        {"load": ld, "telemetry": tel, "post_drain_telemetry": post_tel, "rss": rss}
                    )
                    print(
                        f"[bench] C={conc}{tag}: done={ld['streams_completed']}/{ld['requests_started']}, fps={ld['delivered_frames_per_sec']:.1f}, ttft_p99={ld['added_ttft_ms']['p99']:.2f}ms, cpu={tel['rusage']['cpu_percent']:.1f}%, err={ld['error_count']}, valid={ld['valid_run']}",
                        file=sys.stderr,
                    )
                rungs.append(_aggregate_trials(trials, mode=args.mode))

            disc = None
            if not args.skip_disconnect:
                _wait_idle(mock_url, gw_url)
                disc = _run_load(
                    engine_bin,
                    gw_url,
                    mock_url,
                    BENCH_MODEL_ID,
                    keys_file=keys_file,
                    concurrency=16,
                    frames=max(args.frames, 200),
                    frame_interval_ms=args.frame_interval_ms,
                    ramp_sec=0,
                    duration_sec=5.0,
                    prompt_bytes=args.prompt_bytes,
                    disconnect_count=16,
                )

            try:
                commit = subprocess.check_output(
                    ["git", "rev-parse", "--short", "HEAD"], cwd=str(REPO_ROOT), text=True
                ).strip()
            except subprocess.SubprocessError:
                commit = "unknown"
            report = {
                "meta": {
                    "git_commit": commit,
                    "platform": platform.platform(),
                    "python_version": platform.python_version(),
                    "cpu_count": os.cpu_count() or 1,
                    "rlimit_nofile": {"soft": soft_fd, "hard": hard_fd},
                    "db_name": db_name,
                    "runtime": gw_rt,
                    "config": {
                        **{
                            k: v
                            for k, v in vars(args).items()
                            if k not in ("output", "concurrencies")
                        },
                        "concurrencies": concurrencies,
                        "accounts": num_accounts,
                        "router": "fixed",
                        "workers": 1,
                    },
                },
                "direct_baseline": direct,
                "rungs": rungs,
                "disconnect_check": disc,
                "diagnosis": diagnose_first_bottleneck(rungs, mode=args.mode),
            }
            if args.output is not None:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
            print(format_markdown_report(report))
        finally:
            _terminate(gw_proc)
            _terminate(mock_proc)


if __name__ == "__main__":
    main()
