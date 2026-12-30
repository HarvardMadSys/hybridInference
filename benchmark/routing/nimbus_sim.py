#!/usr/bin/env python3
"""Standalone independent-process Nimbus UDS lease simulator for routing benchmarks.

Speaks the production ``llm_nimbus.server.leases`` Unix-domain-socket wire protocol
so real gateway workers (W=1 or W=2+) connect over ``admission_lease_socket`` without
modifying production code. Uses an explicit synthetic tokenizer (``chars``,
``tokenizer_capacity_valid=False``) so tokenizer capacity is never misclaimed.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import re
import signal
import socket
import subprocess
import sys
import time
import uuid
import zlib
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any

import msgspec
from aiohttp import web
from llm_nimbus.server.leases import (
    EVENTS,
    VERSION,
    Acquire,
    Admitted,
    CancelAcquire,
    Complete,
    DeclinedFrame,
    FirstToken,
    Heartbeat,
    Hello,
    Progress,
    Release,
    Renewed,
    Sent,
    encode,
    read_payload,
)

if TYPE_CHECKING:
    from benchmark.common.cluster import ResourceScope

REPO_ROOT = Path(__file__).resolve().parents[2]
_BENCH_ID_RE = re.compile(r"\[bench_id:([^\]]{1,128})\]")
_INT_TOKEN_RE = re.compile(r"\d+")
_LEASE_ID_EPOCH_RE = re.compile(r"^sim-lease-(\d+)-\d+$")
TOKENIZER_MODE = "chars"
MAX_STORED_EVENTS = 200_000
_VALID_MODES = ("admit_all", "decline_50", "decline_all", "tool_bypass")
_STAT_COUNTER_KEYS = (
    "acquires_total",
    "admitted_total",
    "declined_total",
    "cancel_acquires_total",
    "sent_total",
    "first_token_total",
    "progress_total",
    "heartbeats_total",
    "completed_total",
    "released_total",
    "aborted_total",
    "disconnected_leaked_leases",
    "missing_bench_id_acquires",
    "dropped_events",
)


def _lease_id_epoch(lease_id: str) -> int | None:
    """Extract the reset epoch encoded in a simulator-minted ``lease_id``, if present."""
    match = _LEASE_ID_EPOCH_RE.match(lease_id)
    return int(match.group(1)) if match is not None else None


def _stable_request_ordinal(bench_id: str, fallback_ordinal: int) -> int:
    """Derive a deterministic integer sequence from ``bench_id`` independent of arrival order.

    Applies a Gray-code / half-rate bit mix on extracted integer tokens so
    ``decline_50`` stays balanced within each worker even when loadgen assigns
    workers by ``(slot + seq - 1) % 2`` or ``(seq + (seq // keys) * stride) % 2``.
    """
    if not bench_id:
        return fallback_ordinal
    _, sep, tail = bench_id.partition("-")
    nums = [int(tok) for tok in _INT_TOKEN_RE.findall(tail if sep else bench_id)]
    if len(nums) >= 2:
        return (nums[0] ^ (nums[0] >> 1)) + (nums[1] >> 1) + sum(nums[2:])
    if len(nums) == 1:
        return nums[0] ^ (nums[0] >> 1)
    return zlib.crc32(bench_id.encode("utf-8")) & 0xFFFFFFFF


def _extract_bench_id_from_messages(messages: list[dict[str, Any]] | None) -> str:
    for msg in reversed(messages or ()):
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, str):
            m = _BENCH_ID_RE.search(content)
            if m:
                return m.group(1)
    return ""


def _synthetic_tokenize(messages: list[dict[str, Any]] | None, prompt: str | None) -> int:
    """Deterministic synthetic token count (explicitly NOT a real model tokenizer)."""
    total_chars = len(prompt) if isinstance(prompt, str) else 0
    for msg in messages or ():
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, str):
            total_chars += len(content)
        elif isinstance(content, list):
            total_chars += sum(
                len(p["text"])
                for p in content
                if isinstance(p, dict) and isinstance(p.get("text"), str)
            )
    return max(1, (total_chars + 3) // 4)


def _dist_ms(values_us: list[int]) -> dict[str, Any]:
    if not values_us:
        return {"n": 0, "p50": None, "p95": None, "p99": None, "max": None}
    ordered = sorted(values_us)
    n = len(ordered)

    def _pct(q: float) -> float:
        return round(ordered[max(0, min(n - 1, int((q * n) + 0.999999999) - 1))] / 1000.0, 4)

    return {
        "n": n,
        "p50": _pct(0.50),
        "p95": _pct(0.95),
        "p99": _pct(0.99),
        "max": round(ordered[-1] / 1000.0, 4),
    }


class NimbusLeaseSimulator:
    """In-memory deterministic UDS lease server with HTTP stats/events control plane."""

    def __init__(
        self,
        *,
        mode: str = "admit_all",
        decline_reason: str = "declined_at_arrival",
        decline_every: int = 2,
        engine: str = "sglang",
    ) -> None:
        self.boot_id = f"bench-nimbus-{uuid.uuid4().hex[:10]}"
        self.engine = engine
        self.mode = mode
        self.decline_reason = decline_reason
        self.decline_every = max(2, int(decline_every))
        self._connections_total = 0
        self._connected_clients = 0
        self._epoch = 0
        self.reset()

    def reset(self) -> None:
        """Reset per-trial counters and decision history while keeping active UDS connections."""
        self._epoch += 1
        self._ordinal = 0
        self._counts: Counter[str] = Counter()
        self._disconnected_leaked_lease_ids: list[str] = []
        self._active_leases: dict[str, dict[str, Any]] = {}
        self._events: list[dict[str, Any]] = []
        self._events_by_lease: dict[str, dict[str, Any]] = {}
        self._ipc_us: list[int] = []
        self._tokenize_us: list[int] = []

    def configure(
        self,
        *,
        mode: str | None = None,
        decline_reason: str | None = None,
        decline_every: int | None = None,
    ) -> None:
        """Update deterministic admission mode between benchmark sub-cases."""
        if mode is not None:
            if mode not in _VALID_MODES:
                raise ValueError(f"unsupported simulator mode {mode!r}")
            self.mode = mode
        if decline_reason is not None:
            self.decline_reason = decline_reason
        if decline_every is not None:
            self.decline_every = max(2, int(decline_every))

    def _should_decline(self, ordinal: int) -> bool:
        return self.mode == "decline_all" or (
            self.mode == "decline_50" and (ordinal % self.decline_every) == 1
        )

    def _is_stale_lease(self, lease_id: str, conn_leases: set[tuple[int, str]]) -> bool:
        """Return True when ``lease_id`` belongs to an earlier reset epoch."""
        lease_epoch = _lease_id_epoch(lease_id)
        if lease_epoch is not None:
            return lease_epoch != self._epoch
        return any(ep != self._epoch and lid == lease_id for ep, lid in conn_leases)

    def _record_event(self, ev: dict[str, Any]) -> None:
        if len(self._events) < MAX_STORED_EVENTS:
            self._events.append(ev)
        else:
            self._counts["dropped_events"] += 1

    def stats(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of simulator counters and latencies."""
        return {
            "pid": os.getpid(),
            "boot_id": self.boot_id,
            "engine": self.engine,
            "mode": self.mode,
            "decline_reason": self.decline_reason,
            "tokenizer_mode": TOKENIZER_MODE,
            "is_real_tokenizer": False,
            "tokenizer_capacity_valid": False,
            "connections_total": self._connections_total,
            "connected_clients": self._connected_clients,
            **{k: int(self._counts[k]) for k in _STAT_COUNTER_KEYS},
            "active_leases": len(self._active_leases),
            "active_lease_ids": sorted(self._active_leases),
            "disconnected_leaked_lease_ids": list(self._disconnected_leaked_lease_ids),
            "ipc_ms": _dist_ms(self._ipc_us),
            "tokenize_ms": _dist_ms(self._tokenize_us),
        }

    def events_snapshot(self) -> dict[str, Any]:
        """Return all recorded Acquire/lease decision events for per-request verification."""
        return {
            "mode": self.mode,
            "tokenizer_mode": TOKENIZER_MODE,
            "tokenizer_capacity_valid": False,
            "dropped_events": int(self._counts["dropped_events"]),
            "events": list(self._events),
        }

    async def handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Handle one persistent multiplexed gateway worker UDS connection."""
        self._connections_total += 1
        self._connected_clients += 1
        conn_leases: set[tuple[int, str]] = set()
        try:
            writer.write(encode(Hello(VERSION, self.boot_id, self.engine)))
            await writer.drain()
            while not writer.is_closing():
                raw = await read_payload(reader)
                t_recv_ns = time.monotonic_ns()
                frame = EVENTS.decode(raw)
                if isinstance(frame, Acquire):
                    self._handle_acquire(frame, writer, conn_leases, t_recv_ns)
                elif isinstance(frame, CancelAcquire):
                    self._counts["cancel_acquires_total"] += 1
                elif isinstance(frame, (Sent, FirstToken)):
                    if self._is_stale_lease(frame.lease_id, conn_leases):
                        await writer.drain()
                        continue
                    fld = "sent" if isinstance(frame, Sent) else "first_token"
                    self._counts[f"{fld}_total"] += 1
                    if (rec := self._events_by_lease.get(frame.lease_id)) is not None:
                        rec[fld] = True
                elif isinstance(frame, Progress):
                    current_items = sum(
                        1 for lid, _ in frame.items if not self._is_stale_lease(lid, conn_leases)
                    )
                    self._counts["progress_total"] += current_items
                elif isinstance(frame, Heartbeat):
                    if not frame.lease_ids or any(
                        not self._is_stale_lease(lid, conn_leases) for lid in frame.lease_ids
                    ):
                        self._counts["heartbeats_total"] += 1
                    if frame.lease_ids:
                        writer.write(
                            encode(
                                Renewed(
                                    lease_ids=list(frame.lease_ids),
                                    expires_mono_ns=time.monotonic_ns() + 300_000_000_000,
                                )
                            )
                        )
                elif isinstance(frame, (Complete, Release)):
                    matched = [entry for entry in conn_leases if entry[1] == frame.lease_id]
                    stale = self._is_stale_lease(frame.lease_id, conn_leases)
                    for entry in matched:
                        conn_leases.discard(entry)
                        if entry[0] != self._epoch:
                            stale = True
                    if stale:
                        await writer.drain()
                        continue
                    self._active_leases.pop(frame.lease_id, None)
                    rec = self._events_by_lease.get(frame.lease_id)
                    if isinstance(frame, Complete):
                        self._counts["completed_total"] += 1
                        if rec is not None:
                            rec.update(
                                completed=True,
                                output_tokens=frame.output_tokens,
                                cached_tokens_reported=frame.cached_tokens_reported,
                            )
                    else:
                        self._counts["released_total"] += 1
                        if frame.abort:
                            self._counts["aborted_total"] += 1
                        if rec is not None:
                            rec.update(released=True, aborted=bool(frame.abort), ended=frame.ended)
                await writer.drain()
        except (asyncio.IncompleteReadError, OSError, ValueError, msgspec.MsgspecError):
            pass
        finally:
            self._connected_clients = max(0, self._connected_clients - 1)
            for ep, lid in sorted(conn_leases):
                if ep != self._epoch:
                    continue
                ev = self._active_leases.pop(lid, None)
                if ev is None:
                    continue
                self._counts["disconnected_leaked_leases"] += 1
                self._disconnected_leaked_lease_ids.append(lid)
                ev["disconnected_before_release"] = True
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()

    def _handle_acquire(
        self,
        frame: Acquire,
        writer: asyncio.StreamWriter,
        conn_leases: set[tuple[int, str]],
        t_recv_ns: int,
    ) -> None:
        self._counts["acquires_total"] += 1
        epoch = self._epoch
        ordinal = self._ordinal
        self._ordinal += 1

        t_tok0 = time.monotonic_ns()
        prompt_tokens = (
            int(frame.prompt_tokens)
            if isinstance(frame.prompt_tokens, int) and frame.prompt_tokens > 0
            else _synthetic_tokenize(frame.messages, frame.prompt)
        )
        t_tok1 = time.monotonic_ns()
        tok_us = max(0, (t_tok1 - t_tok0) // 1000)
        ipc_us = (
            (t_recv_ns - frame.sent_mono_ns) // 1000
            if frame.sent_mono_ns > 0 and t_recv_ns >= frame.sent_mono_ns
            else max(0, (t_tok1 - t_recv_ns) // 1000)
        )
        self._tokenize_us.append(tok_us)
        self._ipc_us.append(ipc_us)

        bench_id = _extract_bench_id_from_messages(frame.messages)
        if not bench_id:
            self._counts["missing_bench_id_acquires"] += 1
        decision_ordinal = _stable_request_ordinal(bench_id, ordinal)
        req_id = f"sim-req-{epoch:03d}-{ordinal:06d}"

        ev: dict[str, Any] = {
            "ordinal": ordinal,
            "stable_ordinal": decision_ordinal,
            "seq": frame.seq,
            "bench_id": bench_id,
            "caller_request_id": frame.caller_request_id,
            "request_id": req_id,
            "lease_id": None,
            "prompt_tokens": prompt_tokens,
            "elapsed_ms": frame.elapsed_ms,
            "remote_ttft_ms": frame.remote_ttft_ms,
            "tokenize_us": tok_us,
            "ipc_us": ipc_us,
            "sent": False,
            "completed": False,
            "released": False,
            "aborted": False,
        }
        if self._should_decline(decision_ordinal):
            self._counts["declined_total"] += 1
            ev.update({"decision": self.decline_reason, "admitted": False})
            self._record_event(ev)
            writer.write(
                encode(
                    DeclinedFrame(
                        seq=frame.seq,
                        request_id=req_id,
                        decision=self.decline_reason,
                        ttft_left_ms=50.0,
                        deadline_mono_ns=0,
                    )
                )
            )
            return

        self._counts["admitted_total"] += 1
        lease_id = f"sim-lease-{epoch:03d}-{ordinal:06d}"
        rid = f"sim-rid-{epoch:03d}-{ordinal:06d}"
        ev.update(
            {
                "lease_id": lease_id,
                "rid": rid,
                "decision": "admitted",
                "admitted": True,
                "first_token": False,
            }
        )
        self._active_leases[lease_id] = ev
        self._events_by_lease[lease_id] = ev
        conn_leases.add((epoch, lease_id))
        self._record_event(ev)
        writer.write(
            encode(
                Admitted(
                    seq=frame.seq,
                    lease_id=lease_id,
                    request_id=req_id,
                    decision="admitted",
                    prompt_tokens=prompt_tokens,
                    cached_tokens_estimated=0,
                    ttft_left_ms=5000.0,
                    engine_fields={"rid": rid},
                    expires_mono_ns=time.monotonic_ns() + 300_000_000_000,
                )
            )
        )


def _build_control_app(sim: NimbusLeaseSimulator) -> web.Application:
    app = web.Application()

    async def health(_req: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "pid": os.getpid(), "mode": sim.mode})

    async def stats(_req: web.Request) -> web.Response:
        return web.json_response(sim.stats())

    async def events(_req: web.Request) -> web.Response:
        return web.json_response(sim.events_snapshot())

    async def reset(_req: web.Request) -> web.Response:
        sim.reset()
        return web.json_response({"ok": True, "mode": sim.mode})

    async def configure(req: web.Request) -> web.Response:
        body = await req.json()
        try:
            sim.configure(
                mode=body.get("mode"),
                decline_reason=body.get("decline_reason"),
                decline_every=body.get("decline_every"),
            )
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"ok": True, "mode": sim.mode})

    app.router.add_get("/health", health)
    app.router.add_get("/__nimbus__/stats", stats)
    app.router.add_get("/__nimbus__/events", events)
    app.router.add_post("/__nimbus__/reset", reset)
    app.router.add_post("/__nimbus__/config", configure)
    return app


async def _serve_async(
    *,
    socket_path: Path,
    control_host: str,
    control_port: int,
    control_addr_file: Path | None,
    mode: str,
    decline_reason: str,
    decline_every: int,
) -> None:
    if socket_path.exists():
        socket_path.unlink()
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    sim = NimbusLeaseSimulator(
        mode=mode, decline_reason=decline_reason, decline_every=decline_every
    )
    uds_server = await asyncio.start_unix_server(sim.handle_client, path=str(socket_path))

    ctrl_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    ctrl_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    ctrl_sock.bind((control_host, control_port))
    ctrl_sock.listen(128)
    bound_host, bound_port = ctrl_sock.getsockname()[:2]

    runner = web.AppRunner(_build_control_app(sim), access_log=None)
    await runner.setup()
    await web.SockSite(runner, ctrl_sock).start()

    if control_addr_file is not None:
        tmp_file = control_addr_file.with_suffix(".tmp")
        tmp_file.write_text(f"{bound_host}:{bound_port}\n", encoding="utf-8")
        os.replace(tmp_file, control_addr_file)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)
    try:
        await stop_event.wait()
    finally:
        uds_server.close()
        await uds_server.wait_closed()
        await runner.cleanup()
        with contextlib.suppress(OSError):
            socket_path.unlink(missing_ok=True)


def start_nimbus_simulator(
    *,
    tmpdir: Path,
    mode: str = "admit_all",
    decline_reason: str = "declined_at_arrival",
    decline_every: int = 2,
    scope: ResourceScope | None = None,
) -> tuple[subprocess.Popen[Any], Path, str]:
    """Launch the standalone Nimbus UDS simulator subprocess and wait until ready."""
    from benchmark.common import harness

    sock_path = tmpdir / "nimbus.sock"
    ctrl_addr_file = tmpdir / "nimbus_ctrl.addr"
    log_path = tmpdir / "nimbus_sim.log"
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--socket",
        str(sock_path),
        "--control-host",
        "127.0.0.1",
        "--control-port",
        "0",
        "--control-addr-file",
        str(ctrl_addr_file),
        "--mode",
        mode,
        "--decline-reason",
        decline_reason,
        "--decline-every",
        str(decline_every),
    ]
    with log_path.open("w", encoding="utf-8") as fh:
        proc = subprocess.Popen(cmd, cwd=str(REPO_ROOT), stdout=fh, stderr=subprocess.STDOUT)
    if scope is not None:
        scope.register("nimbus_sim", proc)
    try:
        deadline = time.monotonic() + 15.0
        while (
            not ctrl_addr_file.is_file()
            or not ctrl_addr_file.read_text(encoding="utf-8").strip()
            or not sock_path.exists()
        ):
            if proc.poll() is not None:
                tail = log_path.read_text(encoding="utf-8")[-2000:] if log_path.exists() else ""
                raise RuntimeError(f"nimbus simulator exited early (rc={proc.returncode}):\n{tail}")
            if time.monotonic() > deadline:
                raise TimeoutError("timed out waiting for nimbus simulator socket and control port")
            time.sleep(0.05)
        ctrl_url = f"http://{ctrl_addr_file.read_text(encoding='utf-8').strip()}"
        harness._wait_http_ok(f"{ctrl_url}/health", timeout_sec=10.0, proc=proc)
    except BaseException:
        harness._terminate(proc)
        raise
    return proc, sock_path, ctrl_url


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for launching the standalone Nimbus UDS simulator process."""
    p = argparse.ArgumentParser(description="Standalone Nimbus UDS Lease simulator for benchmarks")
    p.add_argument("--socket", type=Path, required=True)
    p.add_argument("--control-host", default="127.0.0.1")
    p.add_argument("--control-port", type=int, default=0)
    p.add_argument("--control-addr-file", type=Path, default=None)
    p.add_argument("--mode", choices=_VALID_MODES, default="admit_all")
    p.add_argument("--decline-reason", default="declined_at_arrival")
    p.add_argument("--decline-every", type=int, default=2)
    args = p.parse_args(argv)
    asyncio.run(
        _serve_async(
            socket_path=args.socket,
            control_host=args.control_host,
            control_port=args.control_port,
            control_addr_file=args.control_addr_file,
            mode=args.mode,
            decline_reason=args.decline_reason,
            decline_every=args.decline_every,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
