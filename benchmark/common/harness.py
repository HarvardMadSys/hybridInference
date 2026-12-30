"""Build and run an isolated gateway, mock upstream and database for local benchmarks."""

from __future__ import annotations

import hashlib
import json
import os
import re
import resource
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import argparse

REPO_ROOT = Path(__file__).resolve().parents[2]
for candidate in (str(REPO_ROOT / "apps" / "backend"), str(REPO_ROOT)):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

BENCH_DB_HOST = "127.0.0.1"
BENCH_DB_PORT = int(os.environ.get("TEST_DB_LOCAL_PORT") or "54330")
BENCH_DB_USER, BENCH_DB_PASSWORD = "postgres", "postgres"
BENCH_MODEL_ID, BENCH_UPSTREAM_MODEL = "bench-chat", "bench-upstream"
BENCH_UPSTREAM_KEY = "bench-upstream-local-key"

GO_ENGINE_SRC = Path(__file__).with_name("engine.go")
GATEWAY_RUNNER_SRC = Path(__file__).with_name("gateway_runner.py")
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
    except (AttributeError, OSError, ValueError, subprocess.SubprocessError):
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
    ) -> dict[str, float | int]:
        self._stop.set()
        self._thread.join(timeout=2.0)
        if (val := _sample_rss_mb(self._pid)) is not None:
            self._samples.append((time.monotonic() - self._start_mono, val))
        if not self._samples:
            return {
                "avg_mb": 0.0,
                "peak_mb": 0.0,
                "end_mb": 0.0,
                "all_peak_mb": 0.0,
                "steady_sample_count": 0,
                "sample_count": 0,
            }
        all_v = [v for _, v in self._samples]
        win_v = (
            [v for ts, v in self._samples if win_start <= ts <= win_end]
            if (win_start is not None and win_end is not None)
            else all_v
        )
        steady_count = len(win_v)
        effective_v = win_v or all_v
        return {
            "avg_mb": round(sum(effective_v) / len(effective_v), 2),
            "peak_mb": round(max(effective_v), 2),
            "end_mb": round(all_v[-1], 2),
            "all_peak_mb": round(max(all_v), 2),
            "steady_sample_count": steady_count,
            "sample_count": len(all_v),
        }

    def timeline(self) -> list[dict[str, float]]:
        """Return timestamped RSS samples captured while polling."""
        return [{"elapsed_s": round(ts, 3), "rss_mb": val} for ts, val in self._samples]


def _engine_build_ldflags(engine_src: Path = GO_ENGINE_SRC, repo_root: Path = REPO_ROOT) -> str:
    h = hashlib.sha256()
    with engine_src.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    src_sha = h.hexdigest()
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], cwd=str(repo_root), text=True
        ).strip()
        dirty = bool(
            subprocess.check_output(
                ["git", "status", "--porcelain"], cwd=str(repo_root), text=True
            ).strip()
        )
        git_commit = f"{commit}{'-dirty' if dirty else ''}"
    except (OSError, subprocess.SubprocessError):
        git_commit = "unknown"
    build_ver = f"{git_commit}+{src_sha[:12]}"
    return (
        f"-X main.engineBuildVersion={build_ver} "
        f"-X main.engineSourceSHA256={src_sha} "
        f"-X main.engineGitCommit={git_commit}"
    )


def compile_go_engine(dst_dir: Path) -> Path:
    """Compile the self-contained Go mock+load engine into *dst_dir* with provenance ldflags."""
    binary = dst_dir / "gateway_bench_engine"
    ldflags = _engine_build_ldflags()
    subprocess.run(
        ["go", "build", "-ldflags", ldflags, "-o", str(binary), str(GO_ENGINE_SRC)],
        check=True,
        cwd=str(REPO_ROOT),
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
    price_per_million: str = "1",
    fault_models: bool = False,
    stream_usage: bool = False,
    single_project: bool = False,
    accounting_mode: str | None = None,
    secondary_mock_url: str | None = None,
    db_host: str | None = None,
    db_port: int | None = None,
    db_user: str | None = None,
    db_password: str | None = None,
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
        host=db_host or BENCH_DB_HOST,
        port=BENCH_DB_PORT if db_port is None else db_port,
        user=db_user or BENCH_DB_USER,
        password=BENCH_DB_PASSWORD if db_password is None else db_password,
        database=db_name,
        min_size=1,
        max_size=4,
    )
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                "TRUNCATE TABLE api_logs, user_daily_cost, api_keys, users RESTART IDENTITY CASCADE"
            )
            if accounting_mode is not None:
                await conn.execute("UPDATE spend_accounting SET mode=$1 WHERE id", accounting_mode)
        catalog = {
            "models": [
                {
                    "id": BENCH_MODEL_ID,
                    "name": "Benchmark Streaming Chat",
                    "provider": "openai_compat",
                    "required_role": "free",
                    "context_length": 262144,
                    "max_output_length": 16384,
                    "supports_tools": True,
                    "supports_structured_output": True,
                    "supported_params": [
                        "temperature",
                        "top_p",
                        "max_tokens",
                        "stop",
                        "stream_options",
                        "tool_choice",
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
                            "base_url": secondary_mock_url or (mock_url + "/secondary"),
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
    sec_addr_file = tmpdir / "mock_secondary.addr"
    cmd = [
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
    ]
    if getattr(args, "cases", False):
        cmd.extend(
            [
                "--secondary-addr",
                "127.0.0.1:0",
                "--secondary-addr-file",
                str(sec_addr_file),
            ]
        )
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=sys.stderr,
    )
    try:
        deadline = time.monotonic() + 15.0
        while not addr_file.exists() or not addr_file.read_text(encoding="utf-8").strip():
            if proc.poll() is not None:
                raise RuntimeError(f"mock provider exited early ({proc.returncode})")
            if time.monotonic() > deadline:
                raise TimeoutError("mock provider did not write addr-file")
            time.sleep(0.05)
        url = f"http://{addr_file.read_text(encoding='utf-8').strip()}"
        _wait_http_ok(f"{url}/health", proc=proc)
        if getattr(args, "cases", False):
            while (
                not sec_addr_file.exists() or not sec_addr_file.read_text(encoding="utf-8").strip()
            ):
                if proc.poll() is not None:
                    raise RuntimeError(f"mock provider exited early ({proc.returncode})")
                if time.monotonic() > deadline:
                    raise TimeoutError("mock provider did not write secondary-addr-file")
                time.sleep(0.05)
            sec_url = f"http://{sec_addr_file.read_text(encoding='utf-8').strip()}"
            _wait_http_ok(f"{sec_url}/health", proc=proc)
            args._mock_secondary_url = sec_url
    except BaseException:
        _terminate(proc)
        raise
    return proc, url


def _start_gateway(
    tmpdir: Path,
    db_name: str,
    api_key_secret: str,
    jwt_secret: str,
    args: argparse.Namespace,
    *,
    db_host: str | None = None,
    db_port: int | None = None,
    db_user: str | None = None,
    db_password: str | None = None,
    worker_id: str = "w0",
    generation: int = 1,
    config_version: str = "v1",
) -> tuple[subprocess.Popen[Any], str, dict[str, Any]]:
    from tests.fixtures.postgres import FENCE_SECRET

    gw_port = _find_free_port()
    gw_url = f"http://127.0.0.1:{gw_port}"
    gw_env = {
        **os.environ,
        "DB_ENABLED": "true",
        "DB_HOST": db_host or BENCH_DB_HOST,
        "DB_PORT": str(BENCH_DB_PORT if db_port is None else db_port),
        "DB_NAME": db_name,
        "DB_USER": db_user or BENCH_DB_USER,
        "DB_PASSWORD": BENCH_DB_PASSWORD if db_password is None else db_password,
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
        "--worker-id",
        worker_id,
        "--generation",
        str(int(generation)),
        "--config-version",
        config_version,
        *(["--disable-gc"] if args.disable_gc else []),
    ]
    if getattr(args, "request_pool", None):
        cmd.extend(["--request-pool", str(args.request_pool)])
    if getattr(args, "request_probe", None):
        cmd.extend(["--request-probe", args.request_probe])
    if getattr(args, "routing_probe", False):
        cmd.append("--routing-probe")
    log_name = "gateway.log" if worker_id == "w0" else f"gateway_{worker_id}.log"
    log_path = tmpdir / log_name
    with log_path.open("w", encoding="utf-8") as fh:
        proc = subprocess.Popen(
            cmd, cwd=str(REPO_ROOT), env=gw_env, stdout=fh, stderr=subprocess.STDOUT
        )
        try:
            _wait_http_ok(f"{gw_url}/health", timeout_sec=60.0, proc=proc)
            tel = _http_json(f"{gw_url}/__bench__/telemetry")
            runtime = tel.get("runtime") or {}
            if isinstance(tel.get("worker"), dict):
                runtime = {**runtime, "worker": tel["worker"]}
        except BaseException:
            _terminate(proc)
            fh.flush()
            tail = log_path.read_text(encoding="utf-8")[-2000:] if log_path.exists() else ""
            raise RuntimeError(f"gateway failed to boot ({worker_id}):\n{tail}") from None
    return proc, gw_url, runtime
