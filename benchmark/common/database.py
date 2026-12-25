"""Isolated PostgreSQL lifecycle management for shared-local and private PG15 runs."""

from __future__ import annotations

import os
import pwd
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from benchmark.common import harness
from benchmark.common.config import ConfigError, DbMode, validate_db_name

if TYPE_CHECKING:
    from collections.abc import Iterator


@dataclass(frozen=True)
class DatabaseHandle:
    """Connection and isolation metadata for one benchmark database."""

    mode: DbMode
    host: str
    port: int
    user: str
    password: str
    db_name: str
    container_id: str | None = None
    durability: dict[str, str] = field(default_factory=dict)
    block_device: Path | None = None
    sampled_device: str | None = None
    io_available: bool = False
    volume_info: dict[str, Any] = field(default_factory=dict)

    def to_sanitized_dict(self) -> dict[str, Any]:
        """Serialize database metadata without credentials or host paths."""
        return {
            "mode": self.mode,
            "db_name": self.db_name,
            "private_container": self.container_id is not None,
            "durability": dict(self.durability),
            "sampled_device": self.sampled_device,
            "io_available": self.io_available,
            "volume_info": dict(self.volume_info),
        }


def _docker(*args: str) -> str:
    return subprocess.check_output(["docker", *args], text=True).strip()


def _migrate_database(handle: DatabaseHandle) -> None:
    from tests.fixtures.postgres import FENCE_SECRET

    validate_db_name(handle.db_name)
    env = {
        **os.environ,
        "TEST_DB_HOST": handle.host,
        "TEST_DB_PORT": str(handle.port),
        "TEST_DB_USER": handle.user,
        "TEST_DB_PASSWORD": handle.password,
        "TEST_DB_NAME": handle.db_name,
        "TEST_DB_REQUIRED": "1",
        "ERASURE_FENCE_SECRET": FENCE_SECRET,
    }
    subprocess.run(
        [sys.executable, "-m", "tests.fixtures.postgres", "prepare", "--workers", "1"],
        check=True,
        cwd=str(harness.REPO_ROOT),
        env=env,
    )


def _resolve_disk_block_device(explicit_block: Path | None) -> tuple[Path | None, str | None, bool]:
    """Attempt to resolve a readable Linux block-device stat file."""
    if explicit_block is not None and explicit_block.is_file():
        return explicit_block, explicit_block.parent.name, True
    try:
        root = _docker("info", "--format", "{{.DockerRootDir}}")
        device = subprocess.check_output(
            ["findmnt", "-no", "SOURCE", "-T", root],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        if device:
            stat = Path("/sys/class/block") / Path(device).name / "stat"
            if stat.is_file():
                return stat, stat.parent.name, True
    except (OSError, subprocess.SubprocessError):
        pass
    return None, None, False


def _read_pg_durability(container_id: str) -> dict[str, str]:
    """Query PostgreSQL durability and memory parameters from a private container."""
    query = (
        "SELECT name || '=' || setting FROM pg_settings "
        "WHERE name IN ('fsync','full_page_writes','synchronous_commit',"
        "'server_version','shared_buffers','max_connections') ORDER BY name;"
    )
    try:
        out = _docker(
            "exec",
            container_id,
            "psql",
            "-U",
            "postgres",
            "-tAc",
            query,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    result: dict[str, str] = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            result[k.strip()] = v.strip()
    return result


@contextmanager
def managed_database(
    db_mode: DbMode,
    *,
    db_name: str | None = None,
    pg_cpus: tuple[int, ...] = (),
    block_device: Path | None = None,
    shared_cpus: bool = False,
) -> Iterator[DatabaseHandle]:
    """Provision and tear down an isolated benchmark PostgreSQL instance.

    Only stops a container created by this invocation. Never calls
    ``make test-db-local-down`` or stops shared containers.
    """
    resolved_name = validate_db_name(
        db_name if db_name is not None else harness.default_bench_db_name()
    )

    if db_mode == "shared-local":
        harness.prepare_benchmark_database(resolved_name)
        yield DatabaseHandle(
            mode="shared-local",
            host=harness.BENCH_DB_HOST,
            port=harness.BENCH_DB_PORT,
            user=harness.BENCH_DB_USER,
            password=harness.BENCH_DB_PASSWORD,
            db_name=resolved_name,
            container_id=None,
            durability={"storage": "shared-local-tmpfs"},
            block_device=block_device if (block_device and block_device.is_file()) else None,
            sampled_device=block_device.parent.name
            if (block_device and block_device.is_file())
            else None,
            io_available=bool(block_device and block_device.is_file()),
            volume_info={"backing": "shared_local_container"},
        )
        return

    if db_mode not in ("private-tmpfs", "private-disk"):
        raise ConfigError(f"unsupported db_mode: {db_mode!r}")

    if shutil.which("docker") is None:
        if shutil.which("initdb") is None or shutil.which("pg_ctl") is None:
            raise ConfigError(
                "neither 'docker' nor native PostgreSQL ('initdb'/'pg_ctl') is available"
            )
        with _managed_native_postgres(
            db_mode=db_mode,
            resolved_name=resolved_name,
            pg_cpus=pg_cpus,
            block_device=block_device,
            shared_cpus=shared_cpus,
        ) as handle:
            yield handle
        return

    password = secrets.token_hex(24)
    env = {**os.environ, "POSTGRES_PASSWORD": password}
    docker_cmd = ["docker", "run", "--rm", "-d"]
    if pg_cpus and not shared_cpus:
        docker_cmd.extend(["--cpuset-cpus", ",".join(str(c) for c in pg_cpus)])
    docker_cmd.extend(
        [
            "-e",
            "POSTGRES_PASSWORD",
            "-p",
            "127.0.0.1::5432",
        ]
    )
    if db_mode == "private-tmpfs":
        docker_cmd.extend(["--tmpfs", "/var/lib/postgresql/data:rw,size=4g"])
    docker_cmd.extend(
        [
            "postgres:15",
            "-c",
            "shared_preload_libraries=pg_stat_statements",
            "-c",
            "track_io_timing=on",
            "-c",
            "shared_buffers=512MB",
        ]
    )
    cid = subprocess.check_output(docker_cmd, text=True, env=env).strip()
    try:
        port = int(_docker("port", cid, "5432/tcp").rsplit(":", 1)[1])
        for _ in range(100):
            ready = subprocess.run(
                ["docker", "exec", cid, "pg_isready", "-q", "-h", "127.0.0.1", "-U", "postgres"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if ready.returncode == 0:
                break
            time.sleep(0.2)
        else:
            raise TimeoutError(f"private postgres container {cid[:12]} did not become ready")

        if db_mode == "private-disk":
            resolved_block, sampled_dev, io_avail = _resolve_disk_block_device(block_device)
        else:
            if block_device is not None and block_device.is_file():
                resolved_block, sampled_dev, io_avail = (
                    block_device,
                    block_device.parent.name,
                    True,
                )
            else:
                resolved_block, sampled_dev, io_avail = None, None, False

        durability = _read_pg_durability(cid)
        handle = DatabaseHandle(
            mode=db_mode,
            host="127.0.0.1",
            port=port,
            user="postgres",
            password=password,
            db_name=resolved_name,
            container_id=cid,
            durability=durability,
            block_device=resolved_block,
            sampled_device=sampled_dev,
            io_available=io_avail,
            volume_info={
                "runtime": "docker",
                "backing": "docker_tmpfs" if db_mode == "private-tmpfs" else "docker_disk",
            },
        )
        _migrate_database(handle)
        yield handle
    finally:
        subprocess.run(
            ["docker", "stop", "-t", "8", cid],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


def _run_as_pg_user(
    cmd: list[str], *, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a PostgreSQL utility as non-root ``postgres`` when invoked as root."""
    if os.geteuid() == 0:
        quoted = " ".join(shlex.quote(c) for c in cmd)
        return subprocess.run(
            ["su", "-s", "/bin/sh", "postgres", "-c", quoted],
            check=True,
            text=True,
            capture_output=True,
            env=env,
        )
    return subprocess.run(cmd, check=True, text=True, capture_output=True, env=env)


def _read_native_pg_durability(host: str, port: int, user: str, password: str) -> dict[str, str]:
    query = (
        "SELECT name || '=' || setting FROM pg_settings "
        "WHERE name IN ('fsync','full_page_writes','synchronous_commit',"
        "'server_version','shared_buffers','max_connections') ORDER BY name;"
    )
    try:
        out = subprocess.check_output(
            ["psql", "-h", host, "-p", str(port), "-U", user, "-d", "postgres", "-tAc", query],
            text=True,
            env={**os.environ, "PGPASSWORD": password},
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    result: dict[str, str] = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            result[k.strip()] = v.strip()
    return result


_TMPFS_FSTYPES = frozenset({"tmpfs", "ramfs"})


def _inspect_mount_info(path: Path) -> dict[str, str]:
    """Return ``{fstype, source, target, options}`` for *path*'s filesystem mount, or ``{}``."""
    resolved = path.resolve()
    if shutil.which("findmnt") is not None:
        try:
            raw = subprocess.check_output(
                ["findmnt", "-no", "FSTYPE,SOURCE,TARGET,OPTIONS", "-T", str(resolved)],
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()
            parts = raw.split(None, 3)
            if len(parts) >= 3:
                return {
                    "fstype": parts[0],
                    "source": parts[1],
                    "target": parts[2],
                    "options": parts[3] if len(parts) > 3 else "",
                }
        except (OSError, subprocess.SubprocessError):
            pass

    proc_mounts = Path("/proc/mounts")
    if proc_mounts.is_file():
        try:
            resolved_str = str(resolved)
            best: tuple[int, dict[str, str]] | None = None
            for line in proc_mounts.read_text(encoding="utf-8").splitlines():
                parts = line.split()
                if len(parts) < 4:
                    continue
                src, target, fstype, opts = parts[0], parts[1], parts[2], parts[3]
                if (
                    resolved_str == target or resolved_str.startswith(target.rstrip("/") + "/")
                ) and (best is None or len(target) > best[0]):
                    best = (
                        len(target),
                        {
                            "fstype": fstype,
                            "source": src,
                            "target": target,
                            "options": opts,
                        },
                    )
            if best is not None:
                return best[1]
        except OSError:
            pass
    return {}


def _resolve_native_pg_parent(db_mode: DbMode) -> tuple[Path, dict[str, str], bool]:
    """Select and verify a writable directory whose mount strictly matches *db_mode*."""
    base_root = os.environ.get("BENCH_PG_DATA_ROOT")
    if base_root:
        candidate = Path(base_root)
        candidate.mkdir(parents=True, exist_ok=True)
        mount = _inspect_mount_info(candidate)
        fstype = mount.get("fstype", "")
        if not fstype:
            raise ConfigError(
                f"cannot verify filesystem mount for BENCH_PG_DATA_ROOT={candidate} (mode={db_mode})"
            )
        is_tmpfs = fstype in _TMPFS_FSTYPES
        if db_mode == "private-tmpfs" and not is_tmpfs:
            raise ConfigError(
                f"db_mode='private-tmpfs' requires tmpfs, but BENCH_PG_DATA_ROOT={candidate} "
                f"is mounted on fstype={fstype!r}"
            )
        if db_mode == "private-disk" and is_tmpfs:
            raise ConfigError(
                f"db_mode='private-disk' requires persistent disk, but BENCH_PG_DATA_ROOT={candidate} "
                f"is mounted on fstype={fstype!r}"
            )
        return candidate, mount, True

    candidates = (
        [Path("/dev/shm"), Path(tempfile.gettempdir())]
        if db_mode == "private-tmpfs"
        else [Path(tempfile.gettempdir()), Path("/var/tmp")]
    )
    seen: list[str] = []
    for cand in candidates:
        if not cand.is_dir() or not os.access(cand, os.W_OK | os.X_OK):
            continue
        mount = _inspect_mount_info(cand)
        fstype = mount.get("fstype", "")
        seen.append(f"{cand}:{fstype or 'unknown'}")
        if not fstype:
            continue
        is_tmpfs = fstype in _TMPFS_FSTYPES
        if (db_mode == "private-tmpfs" and is_tmpfs) or (
            db_mode == "private-disk" and not is_tmpfs
        ):
            return cand, mount, False
    raise ConfigError(
        f"cannot provision native PostgreSQL for db_mode={db_mode!r}: no writable directory "
        f"matching requested storage type found (checked {', '.join(seen) or 'none'}; "
        "set BENCH_PG_DATA_ROOT to a verified mount)"
    )


def _read_postmaster_pid(pgdata: Path) -> int | None:
    pid_file = pgdata / "postmaster.pid"
    try:
        first = pid_file.read_text(encoding="utf-8").splitlines()[0].strip()
        pid = int(first)
        return pid if pid > 0 else None
    except (OSError, ValueError, IndexError):
        return None


def _is_own_postmaster_alive(pgdata: Path, pid: int | None) -> bool:
    if pid is None or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    cmdline_path = Path(f"/proc/{pid}/cmdline")
    if cmdline_path.is_file():
        try:
            cmdline = cmdline_path.read_bytes().decode("utf-8", errors="ignore")
            if str(pgdata) not in cmdline and "postgres" not in cmdline:
                return False
        except OSError:
            pass
    return True


def _stop_native_pg_safely(pgdata: Path, known_pid: int | None) -> list[str]:
    """Stop ONLY this instance's PostgreSQL process and return any remaining stop errors."""
    errors: list[str] = []
    pid = _read_postmaster_pid(pgdata) or known_pid
    if pid is None and not (pgdata / "postmaster.pid").exists():
        return []

    for mode in ("fast", "immediate"):
        try:
            _run_as_pg_user(["pg_ctl", "-D", str(pgdata), "-m", mode, "stop"])
        except Exception as exc:
            errors.append(f"pg_ctl_{mode}_stop:{exc}")
        pid = _read_postmaster_pid(pgdata) or pid
        if not _is_own_postmaster_alive(pgdata, pid):
            return []

    if pid is not None and _is_own_postmaster_alive(pgdata, pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            return []
        except OSError as exc:
            errors.append(f"sigkill_pid_{pid}:{exc}")
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if not _is_own_postmaster_alive(pgdata, pid):
                return []
            time.sleep(0.1)

    if _is_own_postmaster_alive(pgdata, pid):
        errors.append(f"postmaster_still_running:pid={pid}")
        return errors
    return []


@contextmanager
def _managed_native_postgres(
    *,
    db_mode: DbMode,
    resolved_name: str,
    pg_cpus: tuple[int, ...],
    block_device: Path | None,
    shared_cpus: bool,
) -> Iterator[DatabaseHandle]:
    """Provision an isolated native PostgreSQL instance (non-root ``postgres`` when uid==0)."""
    parent_dir, mount_info, data_root_set = _resolve_native_pg_parent(db_mode)
    root = Path(tempfile.mkdtemp(prefix="hi-native-pg-", dir=str(parent_dir)))
    pgdata = root / "pgdata"
    sock_dir = root / "sock"
    log_file = root / "postgres.log"
    pw_file = root / "pgpass"
    pg_started = False
    postmaster_pid: int | None = None
    active_exc = False

    try:
        pgdata.mkdir(mode=0o700)
        sock_dir.mkdir(mode=0o755)
        password = secrets.token_hex(24)
        pw_file.write_text(password + "\n", encoding="utf-8")

        pg_user = "postgres" if os.geteuid() == 0 else pwd.getpwuid(os.geteuid()).pw_name
        if os.geteuid() == 0:
            pw_ent = pwd.getpwnam("postgres")
            log_file.touch()
            os.chmod(root, 0o755)
            for p in (root, pgdata, sock_dir, pw_file, log_file):
                os.chown(p, pw_ent.pw_uid, pw_ent.pw_gid)
            os.chmod(pw_file, 0o600)

        port = harness._find_free_port()
        _run_as_pg_user(
            [
                "initdb",
                "-D",
                str(pgdata),
                "-U",
                pg_user,
                "--auth-host=scram-sha-256",
                "--auth-local=trust",
                f"--pwfile={pw_file}",
                "--encoding=UTF8",
            ]
        )
        pg_opts = (
            f"-h 127.0.0.1 -p {port} -k {sock_dir} "
            "-c shared_preload_libraries=pg_stat_statements "
            "-c track_io_timing=on "
            "-c shared_buffers=256MB "
            "-c max_connections=200"
        )
        start_cmd = ["pg_ctl", "-D", str(pgdata), "-l", str(log_file), "-o", pg_opts, "start"]
        if pg_cpus and not shared_cpus and shutil.which("taskset") is not None:
            start_cmd = ["taskset", "-c", ",".join(str(c) for c in pg_cpus), *start_cmd]
        pg_started = True
        _run_as_pg_user(start_cmd)
        postmaster_pid = _read_postmaster_pid(pgdata)

        for _ in range(100):
            ready = subprocess.run(
                ["pg_isready", "-q", "-h", "127.0.0.1", "-p", str(port), "-U", pg_user],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if ready.returncode == 0:
                break
            postmaster_pid = postmaster_pid or _read_postmaster_pid(pgdata)
            time.sleep(0.2)
        else:
            log_tail = ""
            if log_file.is_file():
                try:
                    log_tail = log_file.read_text(encoding="utf-8", errors="replace")[-600:]
                except OSError:
                    log_tail = ""
            raise TimeoutError(
                f"native postgres on port {port} did not become ready"
                + (f": {log_tail}" if log_tail else "")
            )

        durability = _read_native_pg_durability("127.0.0.1", port, pg_user, password)
        resolved_block = (
            block_device if (block_device is not None and block_device.is_file()) else None
        )
        handle = DatabaseHandle(
            mode=db_mode,
            host="127.0.0.1",
            port=port,
            user=pg_user,
            password=password,
            db_name=resolved_name,
            container_id=None,
            durability=durability,
            block_device=resolved_block,
            sampled_device=resolved_block.parent.name if resolved_block is not None else None,
            io_available=resolved_block is not None,
            volume_info={
                "runtime": "native",
                "backing": "native_tmpfs" if db_mode == "private-tmpfs" else "native_disk",
                "filesystem": mount_info.get("fstype"),
                "mount_source": mount_info.get("source"),
                "mount_target": mount_info.get("target"),
                "mount_options": mount_info.get("options"),
                "data_root_set": data_root_set,
            },
        )
        _migrate_database(handle)
        yield handle
    except BaseException:
        active_exc = True
        raise
    finally:
        stop_errors: list[str] = []
        if pg_started:
            stop_errors = _stop_native_pg_safely(pgdata, postmaster_pid)
        if stop_errors:
            # Never delete pgdata while PostgreSQL may still be running; preserve error.
            if not active_exc:
                raise RuntimeError(
                    f"failed to stop native postgres at {pgdata}; directory preserved: "
                    + "; ".join(stop_errors)
                )
        else:
            shutil.rmtree(root, ignore_errors=True)
