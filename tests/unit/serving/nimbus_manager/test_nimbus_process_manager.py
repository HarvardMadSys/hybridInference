"""Manager contract, concurrent gateway updates and worker lifetime fences."""

from __future__ import annotations

import asyncio
import json
import socket
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
from aiohttp import web
from llm_nimbus import SLO

from serving.adapters import nimbus_lease
from serving.adapters.upstream_limiter import EngineDeclined
from serving.nimbus_manager import contract, daemon
from tests.fixtures.nimbus import NIMBUS_PROFILE_JSON as PROFILE

ENGINE = "http://sglang:30000"
SPEC = {"base_profile_json": PROFILE, "engine_url": ENGINE}
EMPTY = {"waiting": 0, "in_flight": 0, "residents": 0, "leases": 0}


def document(revision, **changes):
    return {"epoch": "0", "revision": revision, "instances": {"gpu": SPEC | changes}}


def test_profile_overrides_and_addresses():
    spec = contract.validate_instance(
        "gpu",
        SPEC
        | {
            "engine_url": ENGINE + "/v1/",
            "kv_events_endpoint": "tcp://[::1]:5557",
            "slo_override": {"tpot_ms": 50, "ttft_threshold_tokens": 32},
        },
    )
    assert spec["engine_url"] == ENGINE
    assert spec["base_profile_json"] == PROFILE
    assert contract.effective_profile(spec).slo == SLO(1000, 0, 32, 50)
    doc = document(1)
    doc["instances"]["second"] = SPEC | {"engine_url": "https://SGLANG:30000/v1"}
    with pytest.raises(ValueError, match="Duplicate"):
        contract.validate_document(doc)


@pytest.mark.parametrize(
    "change",
    [
        {"policy": "other"},
        {"enabled": 1},
        {"restart_generation": -1},
        {"args": "--shell"},
        {"base_profile_json": "{}"},
        {"base_profile_json": PROFILE.replace("org/model", "/etc/private")},
        {"base_profile_json": PROFILE.replace("65536", "-1")},
        {"slo_override": {"tpot_ms": float("nan")}},
        {"slo_override": {"ttft_threshold_tokens": True}},
        {"slo_override": {"ttft_fixed_ms": 0}},
        {"slo_override": {"output_allowance_tokens": 0}},
        {"slo_override": {"fake": 1}},
        {"engine_url": "http://foo@bar"},
        {"engine_url": "http://host?token=1"},
        {"engine_url": "http://host:1/path"},
        {"kv_events_endpoint": "file:///tmp/private"},
        {"kv_events_endpoint": "tcp://host"},
    ],
)
def test_invalid_spec(change):
    with pytest.raises(ValueError):
        contract.validate_document(document(1, **change))


def test_identifier_and_external_sockets(monkeypatch, tmp_path):
    monkeypatch.setenv("NIMBUS_RUNTIME_DIR", str(tmp_path))
    assert contract.managed_id(contract.lease_path("a-b_1")) == "a-b_1"
    assert contract.managed_id(str(tmp_path / "lease.sock")) is None
    (tmp_path / "alias").symlink_to(tmp_path, target_is_directory=True)
    assert contract.managed_id(str(tmp_path / "alias" / "gpu" / "lease.sock")) == "gpu"
    assert contract.managed_id("/tmp/external/lease.sock") is None
    for key in ("..", "", "../model", "m" * 33, "a/a"):
        with pytest.raises(ValueError):
            contract.lease_path(key)


def test_only_unlink_abandoned_unix_sockets(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    path = Path("lease.sock")
    path.write_text("")
    with pytest.raises(FileExistsError):
        daemon._cleanup_stale_socket(path)
    path.unlink()
    path.symlink_to("missing")
    with pytest.raises(FileExistsError):
        daemon._cleanup_stale_socket(path)
    assert path.is_symlink()
    path.unlink()
    with socket.socket(socket.AF_UNIX) as live:
        live.bind(str(path))
        live.listen()
        with pytest.raises(FileExistsError):
            daemon._cleanup_stale_socket(path)
        assert path.is_socket()
    daemon._cleanup_stale_socket(path)
    assert not path.exists()


async def test_recovery_fences_old_workers_and_never_saves_secrets(tmp_path):
    manager = daemon.Manager(tmp_path)
    manager.apply(document(7), token="hf_secret")
    child = manager.instances["gpu"]
    await child.task
    assert child.state == "stopped"
    assert child.bypass.read_text() == "nimbus_disabled"
    manager.apply(document(6, enabled=True))
    assert manager.document["revision"] == 7
    with pytest.raises(web.HTTPConflict):
        manager.apply(document(7, enabled=True))
    manager.apply(document(1, label="restored") | {"epoch": "10"}, token="hf_secret")
    await manager.instances["gpu"].task
    assert "hf_secret" not in manager.snapshot.read_text()
    assert "hf_secret" not in json.dumps(child.status())
    restored = daemon.Manager(tmp_path)
    await restored._start(restored.app())
    restored.apply(document(80, enabled=True) | {"epoch": "9"})
    assert restored.document == manager.document
    assert restored.instances["gpu"].wanted is None
    await restored._shutdown(restored.app())


async def test_managed_gate_fences_prelease_and_rejects_wrong_engine(monkeypatch, tmp_path):
    monkeypatch.setenv("NIMBUS_RUNTIME_DIR", str(tmp_path))
    manager = daemon.Manager(tmp_path)
    manager.apply(document(1))
    child = manager.instances["gpu"]
    await child.task
    lease = contract.lease_path("gpu")
    mock_client = AsyncMock()
    monkeypatch.setattr(nimbus_lease, "_client", mock_client)

    async def enter(url=ENGINE):
        async with nimbus_lease.engine_lease(lease, {}, url + "/v1/chat/completions", timeout=1):
            pytest.fail("must not call the engine")

    with pytest.raises(EngineDeclined, match="nimbus_disabled"):
        await enter()
    child.bypass.unlink()
    with pytest.raises(aiohttp.ClientConnectionError, match="unavailable"):
        await enter()
    (child.directory / "binding").write_text(f"boot-1\n{ENGINE}")
    with pytest.raises(aiohttp.ClientConnectionError, match="mismatch"):
        await enter("http://other:30000")
    monkeypatch.setattr(child, "_probe", AsyncMock(return_value=EMPTY))
    # This worker already entered, but the server has not recorded a lease.
    with nimbus_lease._managed_gate(lease, ENGINE):
        child.bypass.write_text("nimbus_draining")
        with pytest.raises(EngineDeclined, match="nimbus_draining"):
            await enter()
        assert not await child._idle()
    assert await child._idle()
    child._probe.return_value = None
    assert not await child._idle()
    child._probe.return_value = EMPTY | {"residents": 2}
    assert not await child._idle()
    assert child.draining == 2
    mock_client.assert_not_called()
    child.bypass.unlink()
    mock_client.return_value.hello.boot_id = "boot-2"
    with pytest.raises(aiohttp.ClientConnectionError, match="process changed"):
        await enter()
    mock_client.return_value.acquire.assert_not_awaited()


async def test_child_logs_drain_oversized_lines_and_redact_the_next_error(tmp_path, caplog):
    child = daemon._Instance(tmp_path / "gpu", daemon.Manager(tmp_path))
    child.state = "starting"
    stderr = asyncio.StreamReader(limit=2**20)
    with caplog.at_level("INFO", logger=daemon.__name__):
        logs = asyncio.create_task(child._logs(SimpleNamespace(stderr=stderr), "hf_secret"))
        # The child may fill the pipe several times before the first newline.
        stderr.feed_data(b"x" * (2**20 + 1) + b"hf_")
        await asyncio.sleep(0)
        stderr.feed_data(b"secret tail\nready \xff\nConnectError hf_secret")
        stderr.feed_eof()
        await asyncio.wait_for(logs, 2)
    assert stderr.at_eof()
    assert "secret" not in caplog.text
    assert "[gpu] ready \ufffd" in caplog.messages
    assert "[gpu] ConnectError [redacted]" in caplog.messages
    assert child.error == "engine_unreachable"


async def test_child_logs_skip_only_successful_load_polls(tmp_path, caplog):
    child = daemon._Instance(tmp_path / "gpu", daemon.Manager(tmp_path))
    stderr = asyncio.StreamReader()
    stderr.feed_data(
        b'2026-01-01 00:00:00,000 httpx HTTP Request: GET http://sglang/v1/loads "HTTP/1.1 200 OK"\n'
        b'httpx HTTP Request: GET http://sglang/v1/loads "HTTP/1.1 503 Service Unavailable"\n'
        b'httpx HTTP Request: GET http://sglang/server_info "HTTP/1.1 200 OK"\n'
    )
    stderr.feed_eof()
    with caplog.at_level("INFO", logger=daemon.__name__):
        await child._logs(SimpleNamespace(stderr=stderr), None)
    output = "\n".join(caplog.messages)
    assert '/v1/loads "HTTP/1.1 200 OK"' not in output
    assert '/v1/loads "HTTP/1.1 503 Service Unavailable"' in output
    assert '/server_info "HTTP/1.1 200 OK"' in output


async def test_running_child_is_idempotent_and_force_does_not_replay(tmp_path, monkeypatch):
    manager = daemon.Manager(tmp_path)
    boots = asyncio.Queue()

    class Process:
        pid = 42
        returncode = None

        def __init__(self):
            self.exit = asyncio.Event()
            self.stderr = asyncio.StreamReader()
            self.stderr.feed_eof()

        async def wait(self):
            await self.exit.wait()
            return self.returncode

        def terminate(self):
            self.returncode = 0
            self.exit.set()

    async def spawn(*args, **kwargs):
        assert args[args.index("--kv-events-endpoint") + 1] == "tcp://sglang:5557"
        assert "hf_secret" not in args
        assert kwargs["env"]["HF_TOKEN"] == "hf_secret"
        process = Process()
        boots.put_nowait(process)
        return process

    async def probe(self, *, startup=False):
        return EMPTY | {"leases": 1}

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(daemon._Instance, "_probe", probe)
    async with asyncio.timeout(5):
        initial = document(1, enabled=True)
        manager.apply(initial, token="hf_secret")
        proc = await boots.get()
        child = manager.instances["gpu"]
        assert child.state == "running"
        manager.apply(initial, token="hf_secret")
        manager.apply(document(2, enabled=True, label="rename"), token="hf_secret")
        assert child.state == "running"
        assert not child.changed.is_set()
        update = document(3, enabled=True, restart_generation=1)
        manager.apply(update, token="hf_secret")
        while not child.draining:
            await asyncio.sleep(0)
        assert child.state == "draining" and not proc.exit.is_set()
        manager.apply(update, force_id="gpu", token="hf_secret")
        assert not child.force
        manager.apply(update, force_id="gpu", force_pid=99, token="hf_secret")
        assert not child.force
        manager.apply(update, force_id="gpu", force_pid=42, token="hf_secret")
        await boots.get()
        assert proc.exit.is_set() and child.status()["restart_count"] == 1
        manager.apply(update, force_id="gpu", token="hf_secret")
        assert not child.changed.is_set()
        manager.apply(document(4), force_id="gpu", force_pid=42)
        await child.task
        assert child.state == "stopped"
        manager.apply(document(5) | {"instances": {}})
        await child.task
        assert not manager.instances


async def test_reconcile_recovers_if_publishing_a_gate_failed(tmp_path, monkeypatch):
    manager = daemon.Manager(tmp_path)
    doc = document(1)
    with monkeypatch.context() as patch:

        def fail(*args):
            raise OSError("cannot publish gate")

        patch.setattr(daemon._Instance, "configure", fail)
        with pytest.raises(OSError, match="publish"):
            manager.apply(doc)
    assert not manager.applied
    manager.apply(doc)
    assert manager.applied
    child = manager.instances["gpu"]
    await child.task
    assert child.bypass.read_text() == "nimbus_disabled"


async def test_failed_start_cannot_admit_using_previous_engine(tmp_path, monkeypatch):
    monkeypatch.setenv("NIMBUS_RUNTIME_DIR", str(tmp_path))
    manager = daemon.Manager(tmp_path)
    directory = tmp_path / "gpu"
    directory.mkdir()
    old = directory / "binding"
    old.write_text(ENGINE)
    path = directory / "lease.sock"
    path.write_text("owned by another process")
    manager.apply(document(1, enabled=True, engine_url="http://new"))
    child = manager.instances["gpu"]
    async with asyncio.timeout(2):
        while child.state != "backoff":
            await asyncio.sleep(0)
        assert child.error == "socket_in_use"
        assert path.is_file() and not old.exists() and not child.bypass.exists()
        with (
            pytest.raises(aiohttp.ClientConnectionError, match="unavailable"),
            nimbus_lease._managed_gate(str(path), ENGINE),
        ):
            pytest.fail("unexpected gate admission")
        await manager._shutdown(manager.app())
