"""Own one child per configured instance and expose state over a local socket."""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import re
import socket
import stat
import sys
import time
from contextlib import suppress
from dataclasses import dataclass
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING

import aiohttp
from aiohttp import web
from llm_nimbus.server.leases import LeaseClient
from yarl import URL

from .contract import effective_profile, validate_document

if TYPE_CHECKING:
    from pathlib import Path

_LOG = logging.getLogger(__name__)
_LOAD_POLL = re.compile(r'httpx HTTP Request: GET https?://[^/\s]+/v1/loads "HTTP/\S+ 200 OK"$')
# Keep deployment and gateway secrets out of children. HF_TOKEN is supplied
# by the gateway's secret resolver and never copied to the desired state.
_CHILD_ENV = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "HF_HOME",
    "HF_HUB_CACHE",
    "HF_HUB_OFFLINE",
    "HF_ENDPOINT",
    "TOKENIZERS_PARALLELISM",
    "OMP_NUM_THREADS",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "HTTPS_PROXY",
    "NO_PROXY",
)
_ERRORS = {
    "socket_in_use": "A live listener or an unexpected file occupies a Nimbus socket.",
    "startup_timeout": "Nimbus did not become ready before the startup deadline.",
    "tokenizer_load_failed": "Check the model ID, tokenizer cache and access token.",
    "engine_unreachable": "Check the SGLang address, engine configuration and connectivity.",
    "startup_failed": "Nimbus failed to start. Check the manager logs.",
    "child_exited": "Nimbus exited unexpectedly. The manager will retry.",
}


def _write(path: Path, data: str) -> None:
    """Publish one complete, owner-only file on the shared filesystem."""
    with NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as tmp:
        tmp.write(data)
    os.replace(tmp.name, path)


def _cleanup_stale_socket(path: Path) -> None:
    """Remove only a refused Unix socket whose inode hasn't changed."""
    with suppress(FileNotFoundError):
        before = path.lstat()
        if stat.S_ISSOCK(before.st_mode):
            with socket.socket(socket.AF_UNIX) as probe:
                probe.setblocking(False)
                try:
                    probe.connect(str(path))
                except ConnectionRefusedError:
                    if os.path.samestat(before, path.lstat()):
                        path.unlink()
                        return
                except OSError:
                    pass
        raise FileExistsError(f"Nimbus socket path already occupied: {path}")


@dataclass(frozen=True)
class _Launch:
    """Only a change in these fields requires replacing a running server."""

    engine: str
    policy: str
    kv: str
    profile: str
    generation: int

    @classmethod
    def from_spec(cls, spec: dict) -> _Launch:
        return cls(
            spec["engine_url"],
            spec["policy"],
            # Never let /server_info choose a new host or a local IPC socket.
            spec["kv_events_endpoint"]
            or str(URL(spec["engine_url"]).with_scheme("tcp").with_port(5557)),
            effective_profile(spec).to_json(),
            spec["restart_generation"],
        )

    @property
    def address(self) -> tuple:
        url = URL(self.engine)
        return url.host, url.port


class _Instance:
    def __init__(self, directory: Path, manager: Manager) -> None:
        self.directory = directory
        self.manager = manager
        self.bypass = directory / "bypass"
        self.lock = directory / "gate.lock"
        self.process: asyncio.subprocess.Process | None = None
        self.boot_id = ""
        self.task: asyncio.Task | None = None
        self.changed = asyncio.Event()
        self.wanted: _Launch | None = None
        self.active: _Launch | None = None
        self.force = False
        self.state = "stopped"
        self.starts = 0
        self.started = 0.0
        self.error: str | None = None
        self.router: dict | None = None
        self.draining = 0

    def configure(self, target: _Launch | None, force: bool) -> None:
        self.directory.mkdir(mode=0o700, exist_ok=True)
        if self.directory.is_symlink():
            raise ValueError("Refusing a symlinked Nimbus instance directory")
        if not self.lock.exists():
            self.lock.touch(mode=0o600, exist_ok=False)
        if self.wanted == target and self.task and not self.task.done() and not force:
            return
        if self.active is not None and (self.active != target or force):
            _write(self.bypass, "nimbus_draining")
            self.state = "draining"
        elif target is None:
            _write(self.bypass, "nimbus_disabled")
        elif self.active is None:
            # Do not accept a request using a previous generation's origin
            # before both the new endpoint and the Hello handshake are ready.
            _write(self.bypass, "nimbus_draining")
            self.state = "starting"
        self.wanted = target
        self.force |= force and self.active is not None
        self.changed.set()
        if not self.task or self.task.done():
            self.task = asyncio.create_task(self._run(), name=f"nimbus-{self.directory.name}")

    def status(self) -> dict:
        return {
            "state": self.state,
            "pid": self.process.pid if self.process and self.process.returncode is None else None,
            "uptime_sec": int(time.monotonic() - self.started) if self.process else 0,
            "restart_count": max(0, self.starts - 1),
            "draining_requests": self.draining,
            "error_code": self.error,
            "error_summary": _ERRORS.get(self.error),
            "router_state": self.router,
        }

    async def _probe(self, *, startup: bool = False) -> dict | None:
        if not self.process or self.process.returncode is not None:
            return None
        try:
            async with (
                asyncio.timeout(1),
                aiohttp.ClientSession(
                    connector=aiohttp.UnixConnector(path=str(self.directory / "admin.sock")),
                    base_url="http://localhost",
                    raise_for_status=True,
                ) as session,
            ):
                if startup:
                    async with session.get("/health") as health:
                        if health.status != 200:
                            return None
                    async with LeaseClient(self.directory / "lease.sock") as client:
                        if client.hello.engine != "sglang" or not client.hello.boot_id:
                            return None
                        self.boot_id = client.hello.boot_id
                async with session.get("/router/state") as response:
                    return await response.json()
        except (aiohttp.ClientError, OSError, ValueError):
            return None

    async def refresh(self) -> None:
        if self.state == "running":
            process = self.process
            snapshot = await self._probe()
            if self.process is process and self.state == "running":
                self.router = snapshot

    async def _idle(self) -> bool:
        # The gateway takes a shared lock *before* checking bypass. An empty
        # /router/state alone misses requests still tokenizing or connecting.
        self.router = await self._probe()
        if self.router is None:
            return False
        self.draining = max(
            self.router["leases"],
            sum(self.router[key] for key in ("in_flight", "waiting", "residents")),
        )
        if self.draining:
            return False
        with self.lock.open("rb") as gate:
            try:
                fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self.draining = 1
                return False
        return True

    async def _wait(self, seconds: float) -> None:
        with suppress(TimeoutError):
            await asyncio.wait_for(self.changed.wait(), seconds)
        self.changed.clear()

    async def _stop(self) -> None:
        proc = self.process
        if proc and proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 5)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
        self.process = None
        self.active = self.router = None
        self.force = False
        self.draining = 0

    async def _logs(self, proc: asyncio.subprocess.Process, token: str | None) -> None:
        # Nothing from a traceback, request body or environment reaches the UI.
        stream = proc.stderr
        assert stream
        skipping = False
        while not stream.at_eof():
            try:
                line = await stream.readuntil()
            except asyncio.LimitOverrunError as exc:
                # Drain through the newline. A partial line could expose a split token.
                await stream.readexactly(exc.consumed)
                if not skipping:
                    _LOG.warning("[%s] Dropping oversized stderr line", self.directory.name)
                skipping = True
                continue
            except asyncio.IncompleteReadError as exc:
                line = exc.partial
                if not line:
                    break
            if skipping:
                skipping = False
                continue
            text = line.decode(errors="replace").rstrip()
            if _LOAD_POLL.search(text):
                continue
            if token:
                text = text.replace(token, "[redacted]")
            _LOG.info("[%s] %s", self.directory.name, text)
            if self.state == "starting":
                if "AutoTokenizer" in text or "tokenizer.py" in text:
                    self.error = "tokenizer_load_failed"
                elif "upstream.py" in text or "ConnectError" in text:
                    self.error = "engine_unreachable"

    async def _serve(self, launch: _Launch) -> None:
        # Never let a stale worker pair the previous engine with a new
        # listener (including an unrelated process occupying the socket).
        (self.directory / "binding").unlink(missing_ok=True)
        for name in ("lease.sock", "admin.sock"):
            _cleanup_stale_socket(self.directory / name)
        profile = self.directory / "profile.json"
        _write(profile, launch.profile)
        args = [
            sys.executable,
            "-m",
            "llm_nimbus.server",
            "--quiet-requests",
            "--engine",
            "sglang",
            "--engine-url",
            launch.engine,
            "--policy",
            launch.policy,
            "--profile",
            str(profile),
            "--listen",
            f"unix://{self.directory}/admin.sock",
            "--lease-socket",
            str(self.directory / "lease.sock"),
            "--kv-events-endpoint",
            launch.kv,
        ]
        env = {key: value for key in _CHILD_ENV if (value := os.getenv(key)) is not None}
        if self.manager.token:
            env["HF_TOKEN"] = self.manager.token
        self.process = proc = await asyncio.create_subprocess_exec(
            *args,
            env=env,
            stderr=asyncio.subprocess.PIPE,
            limit=2**20,
        )
        self.starts += 1
        self.started = time.monotonic()
        logs = asyncio.create_task(self._logs(proc, env.get("HF_TOKEN")))
        try:
            while proc.returncode is None and launch == self.wanted and not self.force:
                self.router = await self._probe(startup=True)
                if self.router is not None:
                    if self.wanted != launch or self.force:
                        return
                    _write(self.directory / "binding", f"{self.boot_id}\n{launch.engine}")
                    self.bypass.unlink(missing_ok=True)
                    self.state, self.error = "running", None
                    break
                if time.monotonic() - self.started > 180:
                    self.error = "startup_timeout"
                    return
                await self._wait(0.15)
            if self.state == "running":
                self.changed.clear()
                proc_exit = asyncio.create_task(proc.wait())
                change = asyncio.create_task(self.changed.wait())
                try:
                    await asyncio.wait((proc_exit, change), return_when=asyncio.FIRST_COMPLETED)
                finally:
                    proc_exit.cancel()
                    change.cancel()
                if proc.returncode is not None:
                    self.error = "child_exited"
                    return
                # A last complete frame may still be buffered when a worker
                # drops its shared lock. Confirm a second empty snapshot.
                self.changed.clear()
                idle = False
                while proc.returncode is None and not self.force:
                    empty = await self._idle()
                    if idle and empty:
                        break
                    idle = empty
                    await self._wait(0.25)
        finally:
            await self._stop()
            await logs

    async def _run(self) -> None:
        delay = 1
        while self.wanted is not None:
            launch = self.wanted
            self.changed.clear()
            self.state = "starting"
            # During a delete/recreate or an engine swap, another old generation
            # can still be draining on this host and port.
            if any(
                other.active and other.active.address == launch.address
                for other in self.manager.instances.values()
                if other is not self
            ):
                await self._wait(0.25)
                continue
            self.active = launch
            try:
                await self._serve(launch)
            except FileExistsError:
                self.error = "socket_in_use"
            except OSError:
                self.error = "startup_failed"
                _LOG.exception("Could not start Nimbus %s", self.directory.name)
            finally:
                await self._stop()
            if self.wanted != launch or self.state == "draining":
                # A stop followed immediately by start can restore the same
                # spec while its previous generation is still draining.
                delay = 1
                continue
            self.error = self.error or "startup_failed"
            self.state = "backoff"
            # A crash must surface as an engine failure, never a planned stop.
            (self.directory / "binding").unlink(missing_ok=True)
            self.bypass.unlink(missing_ok=True)
            if self.started and time.monotonic() - self.started > 60:
                delay = 1
            await self._wait(delay)
            delay = min(30, delay * 2)
        _write(self.bypass, "nimbus_disabled")
        self.state, self.error = "stopped", None
        if self.directory.name not in self.manager.document["instances"]:
            for name in ("profile.json", "binding"):
                (self.directory / name).unlink(missing_ok=True)
            self.manager.instances.pop(self.directory.name, None)


class Manager:
    """Serialize complete snapshots on one event loop and supervise their children."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.snapshot = directory / "state.json"
        self.document = {"epoch": "0", "revision": 0, "instances": {}}
        self.instances: dict[str, _Instance] = {}
        self.token: str | None = None
        self.applied = True

    def apply(
        self,
        doc: dict,
        *,
        force_id: str | None = None,
        force_pid: int | None = None,
        token: str | None = None,
        restoring: bool = False,
    ) -> None:
        """Fence stale gateway workers, including those predating a backup restore."""
        doc = validate_document(doc)
        version = int(doc["epoch"]), doc["revision"]
        current = int(self.document["epoch"]), self.document["revision"]
        if not restoring and version < current:
            return
        child = self.instances.get(force_id) if force_id else None
        if not child or not child.process or child.process.pid != force_pid:
            force_id = None
        repeated = not restoring and version == current and self.snapshot.exists()
        if repeated:
            if self.document != doc:
                raise web.HTTPConflict(text="Conflicting Nimbus configuration revision")
            self.token = token
            # Another worker may already have delivered this revision without
            # the one-shot force flag. Never replay it on the replacement.
            if force_id and child and child.state == "draining":
                child.force = True
                child.changed.set()
            if self.applied and all(
                item.task and (not item.task.done() or item.state == "stopped")
                for item in self.instances.values()
            ):
                return
            force_id = None
        if force_id is not None and force_id not in doc["instances"]:
            raise ValueError("Invalid force target")
        for key in doc["instances"]:
            folder = self.directory / key
            if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
                raise ValueError("Unsafe Nimbus instance directory")
        if not restoring and not repeated:
            _write(self.snapshot, json.dumps(doc, allow_nan=False))
        # Fence the revision as soon as it is durable, but retry the same
        # snapshot if an I/O error prevents publishing one of its gates.
        self.applied = False
        self.document, self.token = doc, token
        for key in self.instances.keys() | doc["instances"].keys():
            spec = doc["instances"].get(key)
            target = _Launch.from_spec(spec) if spec and spec["enabled"] else None
            if key not in self.instances:
                self.instances[key] = _Instance(self.directory / key, self)
            self.instances[key].configure(target, force_id == key)
        self.applied = True

    async def _start(self, app: web.Application) -> None:
        if self.snapshot.exists():
            self.apply(json.loads(self.snapshot.read_text()), restoring=True)

    async def _shutdown(self, app: web.Application) -> None:
        children = list(self.instances.values())
        for child in children:
            child.configure(None, False)
        await asyncio.gather(*(child.task for child in children if child.task))

    async def _handle(self, request: web.Request) -> web.Response:
        if request.method == "PUT":
            try:
                self.apply(
                    await request.json(),
                    force_id=request.query.get("force_id"),
                    force_pid=int(request.query["force_pid"])
                    if "force_pid" in request.query
                    else None,
                    token=request.headers.get("X-HF-Token"),
                )
            except ValueError as exc:
                raise web.HTTPUnprocessableEntity(text="Invalid Nimbus configuration") from exc
        else:
            await asyncio.gather(*(child.refresh() for child in self.instances.values()))
        return web.json_response(
            {
                "epoch": self.document["epoch"],
                "revision": self.document["revision"] if self.applied else None,
                "instances": {key: child.status() for key, child in self.instances.items()},
            }
        )

    def app(self) -> web.Application:
        """Build the UDS-only control API without database or gateway imports."""
        app = web.Application(client_max_size=16 * 1024 * 1024)
        app.router.add_get("/v1/state", self._handle)
        app.router.add_put("/v1/reconcile", self._handle)
        app.on_startup.append(self._start)
        app.on_cleanup.append(self._shutdown)
        return app
