#!/usr/bin/env python3
"""Mixed-workload (long streaming + short open-loop requests) benchmark orchestrator.

Executes a single Go coordinator (``gateway_bench_engine mixed``) with one monotonic
clock, independent long/short connection pools and Mock response plans, multi-worker
``ports`` cluster telemetry, post-drain Mock event catch-up, independent & combined
per-request reconciliation, same-config single-side controls, smooth vs burst
comparison, segmented recovery analysis, and Section 6.2 capacity reporting.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import platform
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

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
    validate_worker_snapshots,
)
from benchmark.common.config import (
    ConfigError,
    CpuAllocation,
    RunSpec,
    ShortStageSpec,
    expand_mixed_combinations,
    format_short_stages_spec,
    mixed_calibration_window,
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
    reconcile_mixed_trial,
    snapshot_counters,
)
from benchmark.common.report import (
    attach_mixed_baselines,
    build_manifest,
    build_mixed_trial_record,
    write_run_bundle,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence


class _ClusterQueueDepthPoller:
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
        self._start_unix_s = time.time()
        self._t0 = time.monotonic()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    @property
    def start_unix_s(self) -> float:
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


def _wait_cluster_drain(
    cluster: WorkerCluster,
    mock_url: str,
    *,
    expected_accounting_mode: str,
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
    """Wait until every worker's logs, ledgers, reservations, pools, and Mock converge."""
    t0 = time.monotonic()
    deadline = t0 + timeout_sec
    roster = cluster.expected_roster()
    last_progs: dict[str, dict[str, Any] | None] = {}
    last_mock: dict[str, Any] = {}
    last_tels: dict[str, dict[str, Any] | None] = {}
    sticky_errs: list[str] = []
    last_errs: list[str] = []

    while True:
        last_errs = []
        last_progs, p_errs, _ = cluster.progress_all(phase="drain")
        last_mock = harness._http_json(f"{mock_url}/__mock__/stats", timeout=5.0)
        p_val = validate_worker_snapshots(
            expected_workers=roster,
            snapshots_by_worker=last_progs,
            expected_accounting_mode=expected_accounting_mode,
            stage="drain_progress",
        )
        for wid, err in p_errs.items():
            last_errs.append(f"drain_progress:worker_error:{wid}({err})")
        if not p_val["valid"]:
            sticky_errs.extend(p_val["reasons"])
            last_errs.extend(p_val["reasons"])

        mock_idle = last_mock.get("active_streams") == 0 and int(last_mock.get("in_flight", 0)) == 0
        if not p_errs and p_val["valid"] and mock_idle:
            progs_ready = True
            for w in cluster.workers:
                prog = last_progs.get(w.worker_id) or {}
                logs_obj = prog.get("logs")
                logs_done = isinstance(logs_obj, dict) and logs_obj.get("finished") is True
                reserved = prog.get("reserved")
                ledgers = prog.get("ledgers")
                ledgers_done = isinstance(ledgers, list) and all(
                    isinstance(x, dict) and x.get("finished") is True for x in ledgers
                )
                if not (logs_done and reserved == 0 and ledgers_done):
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
                for wid, err in t_errs.items():
                    last_errs.append(f"post_drain:worker_error:{wid}({err})")
                if not t_val["valid"]:
                    sticky_errs.extend(t_val["reasons"])
                    last_errs.extend(t_val["reasons"])
                if not t_errs and t_val["valid"]:
                    tels_ready = True
                    for w in cluster.workers:
                        tel = last_tels.get(w.worker_id) or {}
                        qsize = (tel.get("log_queue") or {}).get("qsize")
                        req_in_use = ((tel.get("db_pools") or {}).get("request_pool") or {}).get(
                            "in_use"
                        )
                        up_acq = (tel.get("upstream_http") or {}).get("acquired")
                        if qsize != 0 or req_in_use != 0 or up_acq != 0:
                            tels_ready = False
                            break
                    if tels_ready:
                        return (
                            last_progs,
                            last_mock,
                            last_tels,
                            round(time.monotonic() - t0, 4),
                            False,
                            list(dict.fromkeys(sticky_errs)),
                        )

        if time.monotonic() >= deadline:
            if not last_tels:
                last_tels, t_errs, _ = cluster.telemetry_all()
                for wid, err in t_errs.items():
                    last_errs.append(f"post_drain:worker_error:{wid}({err})")
            elapsed_to = round(time.monotonic() - t0, 4)
            pending_parts: list[str] = []
            if last_mock.get("active_streams", 0) != 0 or int(last_mock.get("in_flight", 0)) != 0:
                pending_parts.append(
                    f"mock(active={last_mock.get('active_streams')},in_flight={last_mock.get('in_flight', 0)})"
                )
            for w in cluster.workers:
                prog = last_progs.get(w.worker_id) or {}
                tel = last_tels.get(w.worker_id) or {}
                w_notes: list[str] = []
                if isinstance(prog.get("logs"), dict) and prog["logs"].get("finished") is not True:
                    w_notes.append(f"logs_queued={prog['logs'].get('queued')}")
                if prog.get("reserved", 0) != 0:
                    w_notes.append(f"reserved={prog.get('reserved')}")
                qsize = (tel.get("log_queue") or {}).get("qsize")
                if qsize not in (None, 0):
                    w_notes.append(f"qsize={qsize}")
                req_in_use = ((tel.get("db_pools") or {}).get("request_pool") or {}).get("in_use")
                if req_in_use not in (None, 0):
                    w_notes.append(f"req_pool_in_use={req_in_use}")
                up_acq = (tel.get("upstream_http") or {}).get("acquired")
                if up_acq not in (None, 0):
                    w_notes.append(f"upstream_acquired={up_acq}")
                if w_notes:
                    pending_parts.append(f"{w.worker_id}({','.join(w_notes)})")
            detail = f":{';'.join(pending_parts)}" if pending_parts else ""
            last_errs.append(f"backend_drain_timed_out(elapsed={elapsed_to}s{detail})")
            return (
                last_progs,
                last_mock,
                last_tels,
                elapsed_to,
                True,
                list(dict.fromkeys([*sticky_errs, *last_errs])),
            )
        time.sleep(0.05)


def catchup_mock_events_after_drain(
    mock_url: str,
    mock_events: list[dict[str, Any]] | None,
    *,
    initial_dropped_events: int | None = None,
) -> tuple[list[dict[str, Any]] | None, int | None]:
    """Fetch any late-arriving Mock attempt events after drain, deduplicating by ``seq``.

    Always propagates the high-water mark of ``dropped_events`` so late Mock drops never
    escape reconciliation or trial validity.
    """
    if not isinstance(mock_events, list):
        return mock_events, initial_dropped_events
    seen_seqs: set[int] = set()
    for ev in mock_events:
        if isinstance(ev, dict):
            seq = ev.get("seq")
            if isinstance(seq, int) and not isinstance(seq, bool):
                seen_seqs.add(seq)
    last_seq = max(seen_seqs, default=0)
    ev_resp = harness._http_json(f"{mock_url}/__mock__/events?after={last_seq}", timeout=10.0)
    merged = list(mock_events)
    dropped_out = initial_dropped_events
    if isinstance(ev_resp, dict):
        new_events = ev_resp.get("events")
        if isinstance(new_events, list):
            for ev in new_events:
                if not isinstance(ev, dict):
                    continue
                seq = ev.get("seq")
                if isinstance(seq, int) and not isinstance(seq, bool):
                    if seq in seen_seqs:
                        continue
                    seen_seqs.add(seq)
                merged.append(ev)
        dropped_after = ev_resp.get("dropped_events")
        if isinstance(dropped_after, int) and not isinstance(dropped_after, bool):
            dropped_out = max(int(dropped_out or 0), dropped_after)
    return merged, dropped_out


async def _fetch_owners_async(db_handle: DatabaseHandle) -> list[tuple[str, int, str]]:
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


async def _snapshot_pre_trial_async(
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


async def _snapshot_post_trial_async(
    db_handle: DatabaseHandle,
    last_log_id: int,
    *,
    include_routing_cols: bool = False,
) -> tuple[dict[tuple[str, ...], tuple[int, int]], list[dict[str, Any]], int]:
    import asyncpg

    conn = await asyncpg.connect(
        host=db_handle.host,
        port=db_handle.port,
        user=db_handle.user,
        password=db_handle.password,
        database=db_handle.db_name,
    )
    routing_select = (
        """provider,
                metadata->>'endpoint_id' AS endpoint_id,
                metadata->>'offload' AS offload,
                metadata->>'fallback' AS fallback,
                metadata->'failed_attempts' AS failed_attempts,
                metadata->'routewise' AS routewise_meta,
                metadata->'nimbus' AS nimbus_meta,
                metadata->>'backend' AS routing_backend,
                """
        if include_routing_cols
        else ""
    )
    try:
        after = await snapshot_counters(conn, bucketed=True)
        logs = [
            dict(r)
            for r in await conn.fetch(
                f"""SELECT request_id, user_id,
                {routing_select}key_id AS col_key_id,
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


def _partition_keys_for_contention(
    keys: Sequence[str],
    contention: str,
    tmpdir: Path,
) -> tuple[Path, int, Path, int]:
    """Write long/short key slices according to account contention mode."""
    if not keys:
        raise ConfigError("at least 1 synthetic API key is required for mixed runs")
    long_path = tmpdir / "keys_long.txt"
    short_path = tmpdir / "keys_short.txt"
    if contention == "same-account":
        shared_slice = list(keys[:1])
        long_keys, long_base = shared_slice, 0
        short_keys, short_base = shared_slice, 0
    else:
        if len(keys) < 2:
            raise ConfigError(
                f"account_contention={contention!r} requires at least 2 distinct API keys, "
                f"got {len(keys)}"
            )
        split = len(keys) // 2
        long_keys, long_base = list(keys[:split]), 0
        short_keys, short_base = list(keys[split:]), split
    long_path.write_text("\n".join(long_keys) + "\n", encoding="utf-8")
    short_path.write_text("\n".join(short_keys) + "\n", encoding="utf-8")
    return long_path, long_base, short_path, short_base


def verify_account_contention_owners(
    owners: Sequence[tuple[str, int, str]],
    long_indices: Sequence[int],
    short_indices: Sequence[int],
    contention: str,
) -> dict[str, Any]:
    """Verify seeded DB ``(user_id, key_id, project_id)`` slices match requested contention mode."""
    if not long_indices or not short_indices:
        raise ConfigError("both long and short owner index slices must be non-empty")
    try:
        l_owners = [owners[i] for i in long_indices]
        s_owners = [owners[i] for i in short_indices]
    except IndexError as exc:
        raise ConfigError(f"owner slice index out of range for {len(owners)} seeded keys") from exc

    l_users = {u for u, _, _ in l_owners}
    s_users = {u for u, _, _ in s_owners}
    l_keys = {k for _, k, _ in l_owners}
    s_keys = {k for _, k, _ in s_owners}
    l_projs = {p for _, _, p in l_owners}
    s_projs = {p for _, _, p in s_owners}

    users_disjoint = l_users.isdisjoint(s_users)
    keys_disjoint = l_keys.isdisjoint(s_keys)
    projects_disjoint = l_projs.isdisjoint(s_projs)
    all_projs = l_projs | s_projs

    if contention == "disjoint":
        if not (users_disjoint and keys_disjoint and projects_disjoint):
            raise ConfigError(
                "account_contention='disjoint' violated by seeded owners "
                f"(users_disjoint={users_disjoint}, keys_disjoint={keys_disjoint}, "
                f"projects_disjoint={projects_disjoint})"
            )
        effective_scope = "distinct_users_projects_keys"
    elif contention == "same-project":
        if len(all_projs) != 1 or not keys_disjoint:
            raise ConfigError(
                "account_contention='same-project' requires 1 shared project and disjoint API keys "
                f"(distinct_projects={len(all_projs)}, keys_disjoint={keys_disjoint})"
            )
        effective_scope = (
            "distinct_users_same_project"
            if users_disjoint
            else "distinct_keys_same_project_and_owner"
        )
    elif contention == "same-account":
        if not (
            l_users == s_users
            and len(l_users) == 1
            and l_keys == s_keys
            and len(l_keys) == 1
            and l_projs == s_projs
            and len(l_projs) == 1
        ):
            raise ConfigError(
                "account_contention='same-account' requires 1 shared (user_id, key_id, project_id)"
            )
        effective_scope = "same_key_and_account"
    else:
        raise ConfigError(f"unsupported account_contention mode: {contention!r}")

    return {
        "requested_mode": contention,
        "effective_scope": effective_scope,
        "users_disjoint": users_disjoint,
        "keys_disjoint": keys_disjoint,
        "projects_disjoint": projects_disjoint,
        "long_key_count": len(l_keys),
        "short_key_count": len(s_keys),
        "distinct_user_count": len(l_users | s_users),
        "distinct_project_count": len(all_projs),
    }


def _phase_for_t0_offset(elapsed_s: float, window_dur_s: float) -> str:
    if elapsed_s < 0.0:
        return "ramp"
    if elapsed_s < window_dur_s:
        return "steady"
    return "drain"


def rebase_mixed_timelines(
    *,
    load_timeline: Sequence[dict[str, Any]],
    rss_timeline: Sequence[dict[str, Any]],
    probe_timeline: Sequence[dict[str, Any]],
    window_start_unix_us: int | None,
    window_end_unix_us: int | None,
    poller_start_unix_s: float,
    begin_unix_s: float,
    fallback_ramp_sec: float,
    fallback_duration_sec: float,
) -> tuple[list[dict[str, Any]], float, float]:
    """Rebase ``mixed_load``, ``rss``, and ``probe`` timelines onto Go's exact ``T0 = 0.0s`` anchor."""
    if isinstance(window_start_unix_us, int) and window_start_unix_us > 0:
        t0_unix_s = window_start_unix_us / 1_000_000.0
        rss_t0_offset = max(0.0, t0_unix_s - poller_start_unix_s)
        probe_t0_offset = max(0.0, t0_unix_s - begin_unix_s)
        if isinstance(window_end_unix_us, int) and window_end_unix_us > window_start_unix_us:
            win_dur_s = (window_end_unix_us - window_start_unix_us) / 1_000_000.0
        else:
            win_dur_s = fallback_duration_sec
    else:
        rss_t0_offset = max(0.0, fallback_ramp_sec)
        probe_t0_offset = max(0.0, fallback_ramp_sec)
        win_dur_s = fallback_duration_sec

    rows: list[dict[str, Any]] = []
    for pt in load_timeline:
        el = float(pt.get("elapsed_s", 0.0))
        rows.append({"stage": "mixed_load", "phase": "steady", **pt, "elapsed_s": round(el, 3)})

    for pt in rss_timeline:
        raw_s = float(pt.get("elapsed_s", 0.0))
        rebased_s = round(raw_s - rss_t0_offset, 3)
        rows.append(
            {
                "stage": "rss",
                "phase": _phase_for_t0_offset(rebased_s, win_dur_s),
                **pt,
                "elapsed_s": rebased_s,
                "raw_elapsed_s": round(raw_s, 3),
            }
        )

    for pt in probe_timeline:
        raw_ms = float(pt.get("elapsed_ms", 0.0))
        rebased_s = round((raw_ms / 1000.0) - probe_t0_offset, 3)
        rows.append(
            {
                "stage": "probe",
                **pt,
                "phase": _phase_for_t0_offset(rebased_s, win_dur_s),
                "elapsed_s": rebased_s,
                "raw_elapsed_ms": round(raw_ms, 1),
            }
        )

    rows.sort(key=lambda r: (float(r.get("elapsed_s", 0.0)), str(r.get("stage", ""))))
    return rows, rss_t0_offset, win_dur_s


def _run_mixed_engine(
    engine_bin: Path,
    target_urls: list[str],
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
    cmd.extend([str(engine_bin), "mixed"])
    if len(target_urls) == 1:
        cmd.extend(["--url", target_urls[0]])
    else:
        cmd.extend(["--urls", ",".join(target_urls)])
    cmd.extend(["--mock-url", mock_url, "--model", model])
    for key, val in flags.items():
        if val is None or val == "":
            continue
        if isinstance(val, bool):
            cmd.append(f"--{key.replace('_', '-')}={'true' if val else 'false'}")
            continue
        if isinstance(val, list):
            if not val:
                continue
            val = ",".join(str(v) for v in val)
        cmd.extend([f"--{key.replace('_', '-')}", str(val)])
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"Go engine mixed failed (rc={proc.returncode}): {proc.stderr.strip() or proc.stdout[:500]}"
        )
    return json.loads(proc.stdout)


def _trial_id_for_combo(combo: dict[str, Any], repeat_index: int) -> str:
    c_val = int(combo["streams"])
    r_val = int(combo["rate"])
    pat = str(combo["long_pattern"])
    role = str(combo["role"])
    if role == "recovery" or (combo.get("short_stages") and len(combo["short_stages"]) >= 2):
        return f"c{c_val}-recovery-r{repeat_index}"
    if pat != "smooth" or role in ("smooth_compare", "burst_compare"):
        return f"c{c_val}-rps{r_val}-{pat}-r{repeat_index}"
    return f"c{c_val}-rps{r_val}-r{repeat_index}"


def _stop_and_rebase_poller(
    poller: Any, t0_off: float, exact_dur: float
) -> tuple[Any, list[Any], dict[str, list[Any]]]:
    """Stop a cluster poller and rebase its window & timeline timestamps to ``t0_off``."""
    vals, series_raw = poller.stop(win_start=t0_off, win_end=t0_off + exact_dur)
    sync_snaps = [(round(ts - t0_off, 4), snap) for ts, snap in poller.synchronized_snapshots()]
    series = {wid: [(round(ts - t0_off, 4), v) for ts, v in pts] for wid, pts in series_raw.items()}
    return vals, sync_snaps, series


def execute_mixed_trial_cycle(
    *,
    spec: RunSpec,
    allocation: CpuAllocation,
    engine_bin: Path,
    cluster: WorkerCluster,
    mock_url: str,
    active_db: DatabaseHandle,
    tmpdir: Path,
    trial_id: str,
    trial_prefix: str,
    repeat_index: int,
    role: str,
    long_keys_path: Path,
    short_keys_path: Path,
    long_acc_base: int,
    short_acc_base: int,
    owners: list[tuple[str, int, str]],
    long_contract: UsageContract,
    short_contract: UsageContract,
    warmup_idle_rss_mb: float | None,
    idle_rss_by_worker: dict[str, float | None],
    streams: int,
    short_rate: int,
    long_pattern: str,
    duration_sec: float,
    effective_probe: str,
    begin_unix_s: float,
    before_counters: dict[tuple[str, ...], tuple[int, int]],
    last_log_id: int,
    protocol: str | None = None,
    long_payload_template: Path | None = None,
    short_payload_template: Path | None = None,
    short_stages: str | None = None,
    drain_timeout_sec: float | None = None,
    allow_short_upstream_stream: bool = False,
    long_endpoint_contracts: Mapping[str, UsageContract] | None = None,
    short_endpoint_contracts: Mapping[str, UsageContract] | None = None,
    alias_to_endpoint_id: Mapping[str, str] | None = None,
    allow_hedge_winner: bool = False,
    require_response_plans: bool = True,
    include_routing_cols: bool = False,
    use_mock_business_total: bool = False,
    mixed_budgets: dict[str, Any] | None = None,
    on_after_engine: Callable[[], Any] | None = None,
    on_after_drain: Callable[[], tuple[Any, Sequence[str]]] | None = None,
) -> dict[str, Any]:
    """Execute one shared Chat Mixed trial: pollers, Go engine, drain, audit, record & timelines."""
    exp, data, obs = spec.experiment, spec.data, spec.observability
    mx = spec.traffic.mixed
    assert mx is not None

    long_rec_path = tmpdir / f"{trial_prefix}-long.json"
    short_rec_path = tmpdir / f"{trial_prefix}-short.json"
    mock_ev_path = tmpdir / f"{trial_prefix}-mock.json"

    poller = MultiRssPoller(cluster.pids_by_worker, interval_sec=obs.sample_interval_sec)
    poller_start_unix_s = time.time()
    poller.start()
    q_poller = _ClusterQueueDepthPoller(
        cluster,
        interval_sec=obs.sample_interval_sec,
        expected_accounting_mode=data.accounting_mode,
        ramp_sec=exp.ramp_sec,
        duration_sec=duration_sec,
    )
    q_poller.start()

    tel_flags: dict[str, Any] = (
        {"telemetry_url": cluster.urls[0]}
        if len(cluster.urls) == 1
        else {"telemetry_urls": cluster.urls}
    )
    go_rep = _run_mixed_engine(
        engine_bin,
        cluster.urls,
        mock_url,
        harness.BENCH_MODEL_ID,
        load_cpus=allocation.active_roles.get("load", ()),
        shared_cpus=allocation.shared,
        protocol=protocol if protocol is not None else spec.traffic.protocol,
        long_payload_template=long_payload_template,
        short_payload_template=short_payload_template,
        long_keys_file=long_keys_path,
        short_keys_file=short_keys_path,
        long_account_base=long_acc_base,
        short_account_base=short_acc_base,
        prefix=trial_prefix,
        long_records_file=long_rec_path,
        short_records_file=short_rec_path,
        mock_events_file=mock_ev_path,
        ramp_sec=exp.ramp_sec,
        duration_sec=duration_sec,
        drain_timeout_sec=drain_timeout_sec,
        long_concurrency=streams,
        long_frames=mx.long_frames,
        long_ttft_ms=mx.long_ttft_ms,
        long_frame_interval_ms=mx.long_frame_interval_ms,
        long_prompt_bytes=mx.long_prompt_bytes,
        long_pattern=long_pattern,
        short_rate=short_rate if short_stages is None else 0,
        short_stages=short_stages,
        short_frames=mx.short_frames,
        short_ttft_ms=mx.short_ttft_ms,
        short_frame_interval_ms=mx.short_frame_interval_ms,
        short_prompt_bytes=mx.short_prompt_bytes,
        short_limit=mx.short_in_flight_limit,
        short_slo_ms=mx.short_slo_ms,
        short_warm_sec=mx.short_warm_sec if mx.short_warm_sec > 0 else None,
        allow_short_upstream_stream=True if allow_short_upstream_stream else None,
        **tel_flags,
    )
    after_engine_result = on_after_engine() if on_after_engine is not None else None

    win_start_us = go_rep.get("window_start_unix_us")
    win_end_us = go_rep.get("window_end_unix_us")
    if isinstance(win_start_us, int) and win_start_us > 0:
        t0_unix_s = win_start_us / 1_000_000.0
        rss_t0_off = max(0.0, t0_unix_s - poller_start_unix_s)
        q_t0_off = max(0.0, t0_unix_s - q_poller.start_unix_s)
        exact_win_dur = (
            (win_end_us - win_start_us) / 1_000_000.0
            if isinstance(win_end_us, int) and win_end_us > win_start_us
            else duration_sec
        )
    else:
        rss_t0_off = exp.ramp_sec
        q_t0_off = exp.ramp_sec
        exact_win_dur = duration_sec

    rss_by_worker, sync_rss_snaps, rss_series_by_worker = _stop_and_rebase_poller(
        poller, rss_t0_off, exact_win_dur
    )
    queue_samples, sync_q_snaps, queue_series_by_worker = _stop_and_rebase_poller(
        q_poller, q_t0_off, exact_win_dur
    )

    reset_tel_by_worker = go_rep.pop("reset_telemetry_by_worker", None)
    win_tel_by_worker_raw = go_rep.pop("window_telemetry_by_worker", None)
    for k in ("window_telemetry", "post_drain_telemetry", "post_drain_telemetry_by_worker"):
        go_rep.pop(k, None)
    load_timeline = list(go_rep.get("timeline") or [])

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
            r_doc = reset_tel_by_worker.get(w.worker_id)
            seq_val = (
                r_doc["worker"].get("reset_seq")
                if isinstance(r_doc, dict) and isinstance(r_doc.get("worker"), dict)
                else None
            )
            if isinstance(seq_val, int) and not isinstance(seq_val, bool):
                expected_reset_seqs[w.worker_id] = seq_val
            else:
                stage_val_errs.append(f"reset:missing_worker_reset_seq:{w.worker_id}")
    else:
        stage_val_errs.append("reset:missing_reset_telemetry_by_worker")

    win_tels: dict[str, dict[str, Any] | None] = {
        w.worker_id: (
            win_tel_by_worker_raw.get(w.worker_id)
            if isinstance(win_tel_by_worker_raw, dict)
            and isinstance(win_tel_by_worker_raw.get(w.worker_id), dict)
            else None
        )
        for w in cluster.workers
    }

    progs, mock_stats, post_tels, backend_drain_s, drain_timed_out, drain_errs = (
        _wait_cluster_drain(
            cluster,
            mock_url,
            expected_accounting_mode=data.accounting_mode,
            expected_config_version=spec.routing.config_version,
            expected_reset_seqs=expected_reset_seqs or None,
            timeout_sec=45.0,
        )
    )
    stage_val_errs.extend(drain_errs)
    if drain_timed_out and not any(r.startswith("backend_drain_timed_out") for r in stage_val_errs):
        stage_val_errs.append(f"backend_drain_timed_out(elapsed={backend_drain_s}s)")

    after_drain_result: Any = None
    if on_after_drain is not None:
        after_drain_result, extra_errs = on_after_drain()
        stage_val_errs.extend(extra_errs)

    samples_by_worker, sample_errs, _ = cluster.samples_all()
    for wid, err in sample_errs.items():
        stage_val_errs.append(f"worker_samples_error:{wid}({err})")
    merged_samples, probe_val_errs = merge_worker_probe_samples(
        samples_by_worker,
        expected_workers=cluster.expected_roster(),
        expected_accounting_mode=data.accounting_mode,
        window_ms=duration_sec * 1000.0,
    )
    stage_val_errs.extend(probe_val_errs)

    after_counters, logs, reservations_after = asyncio.run(
        _snapshot_post_trial_async(
            active_db, last_log_id, include_routing_cols=include_routing_cols
        )
    )
    long_rows = (
        json.loads(long_rec_path.read_text(encoding="utf-8")) if long_rec_path.is_file() else None
    )
    short_rows = (
        json.loads(short_rec_path.read_text(encoding="utf-8")) if short_rec_path.is_file() else None
    )
    mock_events_raw = (
        json.loads(mock_ev_path.read_text(encoding="utf-8")) if mock_ev_path.is_file() else None
    )
    mock_events, eff_dropped_events = catchup_mock_events_after_drain(
        mock_url,
        mock_events_raw,
        initial_dropped_events=int(go_rep.get("mock_dropped_events") or 0),
    )
    mock_total_override = (
        int(mock_stats.get("business_requests", mock_stats.get("total_requests", 0)))
        if use_mock_business_total
        else None
    )
    drain_state = build_cluster_drain_state(
        expected_worker_ids=[w.worker_id for w in cluster.workers],
        window_telemetry_by_worker=win_tels,
        post_drain_telemetry_by_worker=post_tels,
        progress_by_worker=progs,
        mock_stats=mock_stats,
        reservations_after=reservations_after,
        backend_drain_timed_out=drain_timed_out,
        mock_dropped_timings=int(go_rep.get("mock_dropped_timings") or 0),
        mock_dropped_events=eff_dropped_events,
        mock_total_requests=mock_total_override,
    )

    audit = reconcile_mixed_trial(
        long_requests=long_rows,
        short_requests=short_rows,
        logs=logs,
        samples=merged_samples,
        owners=owners,
        before_counters=before_counters,
        after_counters=after_counters,
        long_contract=long_contract,
        short_contract=short_contract,
        long_endpoint_contracts=long_endpoint_contracts,
        short_endpoint_contracts=short_endpoint_contracts,
        alias_to_endpoint_id=alias_to_endpoint_id,
        allow_hedge_winner=allow_hedge_winner,
        long_prefix=f"{trial_prefix}-L-",
        short_prefixes=(f"{trial_prefix}-S-", f"{trial_prefix}-SW-"),
        request_probe=effective_probe,
        upstream=mock_events,
        drain_state=drain_state,
        long_target_ttft_ms=mx.long_ttft_ms,
        short_target_ttft_ms=mx.short_ttft_ms,
        require_drain_evidence=True,
        require_upstream_evidence=True,
        require_probe_evidence=True,
        require_response_plans=require_response_plans,
    )

    worker_ids = [w.worker_id for w in cluster.workers]
    valid_win_tels = {k: v for k, v in win_tels.items() if isinstance(v, dict)}
    valid_post_tels = {k: v for k, v in post_tels.items() if isinstance(v, dict)}
    agg_win = aggregate_worker_telemetry(
        per_worker_telemetry=valid_win_tels, expected_worker_ids=worker_ids
    )["combined_telemetry"]
    agg_post = aggregate_worker_telemetry(
        per_worker_telemetry=valid_post_tels, expected_worker_ids=worker_ids
    )["combined_telemetry"]

    trial_rec = build_mixed_trial_record(
        trial_id=trial_id,
        repeat_index=repeat_index,
        role=role,
        mixed_load=go_rep,
        telemetry=agg_win,
        rss={},
        warmup_idle_rss_mb=warmup_idle_rss_mb,
        account_contention=mx.account_contention,
        configured_window_s=duration_sec,
        window_tolerance_pct=exp.window_tolerance_pct,
        audit=audit,
        request_probe=effective_probe,
        network_drain_s=float(go_rep.get("actual_drain_sec", 0.0)),
        backend_drain_s=backend_drain_s,
        post_drain_telemetry=agg_post,
        queue_depth_samples=queue_samples,
        workers_telemetry=valid_win_tels,
        workers_rss=rss_by_worker,
        workers_rss_timelines=rss_series_by_worker,
        workers_queue_timelines=queue_series_by_worker,
        workers_warmup_idle_rss=idle_rss_by_worker,
        expected_workers=cluster.expected_roster(),
        expected_accounting_mode=data.accounting_mode,
        expected_config_version=spec.routing.config_version,
        worker_validation_errors=list(dict.fromkeys(stage_val_errs)),
        telemetry_barrier_skew_ms=go_rep.get("telemetry_barrier_skew_ms"),
        win_start=0.0,
        win_end=exact_win_dur,
        synchronized_rss_snapshots=sync_rss_snaps,
        synchronized_queue_snapshots=sync_q_snaps,
        expected_reset_seqs=expected_reset_seqs or None,
        post_drain_workers_telemetry=post_tels,
        mixed_budgets=mixed_budgets,
        mock_dropped_events_override=eff_dropped_events,
    )
    t_rows, _, _ = rebase_mixed_timelines(
        load_timeline=load_timeline,
        rss_timeline=poller.timeline(),
        probe_timeline=merged_samples.get("timeline") or [],
        window_start_unix_us=win_start_us if isinstance(win_start_us, int) else None,
        window_end_unix_us=win_end_us if isinstance(win_end_us, int) else None,
        poller_start_unix_s=poller_start_unix_s,
        begin_unix_s=begin_unix_s,
        fallback_ramp_sec=exp.ramp_sec,
        fallback_duration_sec=duration_sec,
    )
    return {
        "trial_rec": trial_rec,
        "timeline_rows": t_rows,
        "go_rep": go_rep,
        "audit": audit,
        "logs": logs,
        "mock_events": mock_events,
        "mock_stats": mock_stats,
        "long_rows": long_rows,
        "short_rows": short_rows,
        "win_start_us": win_start_us,
        "win_end_us": win_end_us,
        "drain_timed_out": drain_timed_out,
        "after_engine_result": after_engine_result,
        "after_drain_result": after_drain_result,
    }


def run_from_spec(
    spec: RunSpec,
    allocation: CpuAllocation,
    *,
    db_handle: DatabaseHandle | None = None,
) -> dict[str, Any]:
    """Execute a validated mixed-workload ``RunSpec`` and write the versioned report bundle."""
    exp, dep, traf, data, obs = (
        spec.experiment,
        spec.deployment,
        spec.traffic,
        spec.data,
        spec.observability,
    )
    mx = traf.mixed
    if mx is None:
        raise ConfigError("mixed run_from_spec requires TrafficSpec.mixed")
    if obs.output_dir is None:
        raise ConfigError("mixed run_from_spec requires observability.output_dir")

    max_c = max(mx.streams) if mx.streams else 0
    nofile = harness.raise_nofile_limit(dep.nofile_target)
    if nofile[0] < max(256, (max_c + mx.short_in_flight_limit) * 2 + 256):
        raise SystemExit(f"RLIMIT_NOFILE soft={nofile[0]} hard={nofile[1]} too low for mixed run")

    api_key_secret, jwt_secret = secrets.token_hex(24), secrets.token_hex(24)
    effective_probe = obs.request_probe or "detail"
    mock_ns = argparse.Namespace(
        ttft_ms=mx.long_ttft_ms,
        frame_interval_ms=mx.long_frame_interval_ms,
        frames=mx.long_frames,
    )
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

    @contextlib.contextmanager
    def _db_context() -> Any:
        if db_handle is not None:
            yield db_handle
        else:
            with managed_database(
                data.db_mode,
                db_name=data.db_name,
                pg_cpus=pg_cpus,
                block_device=data.block_device,
                shared_cpus=allocation.shared,
            ) as managed_handle:
                yield managed_handle

    with tempfile.TemporaryDirectory(prefix="hi-mixed-bench-") as tmp_str:
        tmpdir = Path(tmp_str)
        engine_info = resolve_go_engine(
            tmpdir,
            engine_bin=dep.engine_bin,
            allow_stale=dep.allow_stale_engine,
        )
        engine_bin = engine_info.binary_path

        with _db_context() as active_db, ResourceScope() as scope:
            mock_proc, mock_url = harness._start_mock(engine_bin, tmpdir, mock_ns)
            scope.register("mock", mock_proc)
            apply_cpu_affinity(mock_proc.pid, mock_cpus, shared=allocation.shared)

            keys_file = tmpdir / "keys.txt"
            asyncio.run(
                harness._seed_db(
                    db_name=active_db.db_name,
                    mock_url=mock_url,
                    num_accounts=data.accounts,
                    api_key_secret=api_key_secret,
                    jwt_secret=jwt_secret,
                    keys_path=keys_file,
                    price_per_million=data.price_per_million,
                    stream_usage=True,
                    single_project=(mx.account_contention == "same-project") or data.single_project,
                    accounting_mode=data.accounting_mode,
                    db_host=active_db.host,
                    db_port=active_db.port,
                    db_user=active_db.user,
                    db_password=active_db.password,
                )
            )
            all_keys = [
                k.strip() for k in keys_file.read_text(encoding="utf-8").splitlines() if k.strip()
            ]
            long_keys_path, long_acc_base, short_keys_path, short_acc_base = (
                _partition_keys_for_contention(all_keys, mx.account_contention, tmpdir)
            )
            owners = asyncio.run(_fetch_owners_async(active_db))
            long_key_count = len(
                [ln for ln in long_keys_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            )
            short_key_count = len(
                [
                    ln
                    for ln in short_keys_path.read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
            )
            contention_meta = verify_account_contention_owners(
                owners,
                list(range(long_acc_base, long_acc_base + long_key_count)),
                list(range(short_acc_base, short_acc_base + short_key_count)),
                mx.account_contention,
            )

            long_contract = UsageContract.standard_synthetic(
                frames=mx.long_frames,
                price_per_million=data.price_per_million,
                store_full_content=data.store_full_content,
                prompt_bytes=mx.long_prompt_bytes,
                frame_interval_ms=mx.long_frame_interval_ms,
                padding_style="streaming",
                protocol=traf.protocol,
                input_profile=mx.long_input_profile,
                expected_surface=expected_log_surface(traf.protocol),
                response_plan="long",
                ttft_ms=mx.long_ttft_ms,
            )
            short_contract = UsageContract.standard_synthetic(
                frames=mx.short_frames,
                price_per_million=data.price_per_million,
                store_full_content=data.store_full_content,
                prompt_bytes=mx.short_prompt_bytes,
                frame_interval_ms=mx.short_frame_interval_ms,
                padding_style="throughput",
                protocol=traf.protocol,
                input_profile=mx.short_input_profile,
                expected_surface=expected_log_surface(traf.protocol),
                response_plan="short",
                ttft_ms=mx.short_ttft_ms,
            )

            direct_proto = direct_calibration_protocol(traf.protocol)
            gw_long_tmpl: Path | None = None
            direct_long_tmpl: Path | None = None
            gw_short_tmpl: Path | None = None
            direct_short_tmpl: Path | None = None
            if mx.long_input_profile != "custom":
                gw_long_tmpl = tmpdir / f"mixed_long_{traf.protocol}_{mx.long_input_profile}.json"
                long_profile_metrics = write_payload_template(
                    gw_long_tmpl,
                    protocol=traf.protocol,
                    model=harness.BENCH_MODEL_ID,
                    input_profile=mx.long_input_profile,
                    stream=True,
                    frames=mx.long_frames,
                    prompt_bytes=mx.long_prompt_bytes,
                ).to_dict()
                direct_long_tmpl = (
                    tmpdir / f"mixed_long_direct_{direct_proto}_{mx.long_input_profile}.json"
                )
                write_payload_template(
                    direct_long_tmpl,
                    protocol=direct_proto,
                    model=harness.BENCH_UPSTREAM_MODEL,
                    input_profile=mx.long_input_profile,
                    stream=True,
                    frames=mx.long_frames,
                    prompt_bytes=mx.long_prompt_bytes,
                )
            else:
                long_profile_metrics = measure_input_profile(
                    "custom",
                    protocol=traf.protocol,
                    model=harness.BENCH_MODEL_ID,
                    stream=True,
                    frames=mx.long_frames,
                    prompt_bytes=mx.long_prompt_bytes,
                ).to_dict()
            if mx.short_input_profile != "custom":
                gw_short_tmpl = (
                    tmpdir / f"mixed_short_{traf.protocol}_{mx.short_input_profile}.json"
                )
                short_profile_metrics = write_payload_template(
                    gw_short_tmpl,
                    protocol=traf.protocol,
                    model=harness.BENCH_MODEL_ID,
                    input_profile=mx.short_input_profile,
                    stream=mx.short_frames > 0,
                    frames=mx.short_frames,
                    prompt_bytes=mx.short_prompt_bytes,
                ).to_dict()
                direct_short_tmpl = (
                    tmpdir / f"mixed_short_direct_{direct_proto}_{mx.short_input_profile}.json"
                )
                write_payload_template(
                    direct_short_tmpl,
                    protocol=direct_proto,
                    model=harness.BENCH_UPSTREAM_MODEL,
                    input_profile=mx.short_input_profile,
                    stream=mx.short_frames > 0,
                    frames=mx.short_frames,
                    prompt_bytes=mx.short_prompt_bytes,
                )
            else:
                short_profile_metrics = measure_input_profile(
                    "custom",
                    protocol=traf.protocol,
                    model=harness.BENCH_MODEL_ID,
                    stream=mx.short_frames > 0,
                    frames=mx.short_frames,
                    prompt_bytes=mx.short_prompt_bytes,
                ).to_dict()

            # Direct mixed calibration (verifies independent long TTFT & short TTFT simultaneously on one Mock)
            direct_cal: dict[str, Any] | None = None
            if not traf.skip_direct:
                cal_c = max(mx.streams) if mx.streams else 0
                cal_r = max([*(mx.rates or (0,)), *(s.rate for s in mx.short_stages)], default=0)
                cal_ramp, cal_dur = mixed_calibration_window(spec)
                direct_cal = _run_mixed_engine(
                    engine_bin,
                    [mock_url],
                    mock_url,
                    harness.BENCH_UPSTREAM_MODEL,
                    load_cpus=load_cpus,
                    shared_cpus=allocation.shared,
                    protocol=direct_proto,
                    long_payload_template=direct_long_tmpl,
                    short_payload_template=direct_short_tmpl,
                    prefix="calmix",
                    ramp_sec=cal_ramp,
                    duration_sec=cal_dur,
                    long_concurrency=cal_c,
                    long_frames=mx.long_frames,
                    long_ttft_ms=mx.long_ttft_ms,
                    long_frame_interval_ms=mx.long_frame_interval_ms,
                    long_prompt_bytes=mx.long_prompt_bytes,
                    long_pattern=mx.long_pattern,
                    short_rate=cal_r,
                    short_frames=mx.short_frames,
                    short_ttft_ms=mx.short_ttft_ms,
                    short_frame_interval_ms=mx.short_frame_interval_ms,
                    short_prompt_bytes=mx.short_prompt_bytes,
                    short_limit=mx.short_in_flight_limit,
                    short_slo_ms=mx.short_slo_ms,
                )
                if isinstance(direct_cal, dict):
                    direct_cal["direct_calibration_protocol"] = direct_proto

            cluster = WorkerCluster.start(
                tmpdir=tmpdir,
                db_name=active_db.db_name,
                api_key_secret=api_key_secret,
                jwt_secret=jwt_secret,
                gw_args=gw_ns,
                worker_count=dep.workers,
                gw_cpus=gw_cpus,
                shared_cpus=allocation.shared,
                expected_accounting_mode=data.accounting_mode,
                config_version=spec.routing.config_version,
                scope=scope,
                db_host=active_db.host,
                db_port=active_db.port,
                db_user=active_db.user,
                db_password=active_db.password,
            )
            print(
                f"[mixed] cluster ready: W={len(cluster.workers)} topology={dep.topology} "
                f"pids={cluster.pids_by_worker} accounting={data.accounting_mode}",
                file=sys.stderr,
            )

            # Warmup both paths briefly through the gateway cluster, then wait for complete drain.
            _run_mixed_engine(
                engine_bin,
                cluster.urls,
                mock_url,
                harness.BENCH_MODEL_ID,
                load_cpus=load_cpus,
                shared_cpus=allocation.shared,
                protocol=traf.protocol,
                long_payload_template=gw_long_tmpl,
                short_payload_template=gw_short_tmpl,
                long_keys_file=long_keys_path,
                short_keys_file=short_keys_path,
                long_account_base=long_acc_base,
                short_account_base=short_acc_base,
                prefix="warmmix",
                ramp_sec=0.0,
                duration_sec=1.5,
                drain_timeout_sec=10.0,
                long_concurrency=max(1, dep.workers),
                long_frames=min(10, mx.long_frames),
                long_ttft_ms=min(20.0, mx.long_ttft_ms),
                long_frame_interval_ms=min(10.0, mx.long_frame_interval_ms),
                long_prompt_bytes=mx.long_prompt_bytes,
                short_rate=max(4, dep.workers * 2),
                short_frames=mx.short_frames,
                short_ttft_ms=mx.short_ttft_ms,
                short_frame_interval_ms=mx.short_frame_interval_ms,
                short_prompt_bytes=mx.short_prompt_bytes,
                short_limit=mx.short_in_flight_limit,
                short_slo_ms=mx.short_slo_ms,
            )
            _, _, _, _, warm_to, warm_errs = _wait_cluster_drain(
                cluster,
                mock_url,
                expected_accounting_mode=data.accounting_mode,
                expected_config_version=spec.routing.config_version,
                timeout_sec=20.0,
            )
            if warm_to or warm_errs:
                raise RuntimeError(
                    f"mixed warmup failed to drain cleanly: timed_out={warm_to}, errs={warm_errs}"
                )
            idle_rss_by_worker = cluster.sample_idle_rss_all()
            valid_idles = [v for v in idle_rss_by_worker.values() if isinstance(v, (int, float))]
            warmup_idle_rss_mb = (
                round(sum(valid_idles), 2) if len(valid_idles) == len(cluster.workers) else None
            )

            combos = expand_mixed_combinations(spec)
            run_tag = secrets.token_hex(3)
            mixed_budgets = {
                "long_itl_p99_budget_ms": mx.long_itl_p99_budget_ms,
                "long_ttft_p99_budget_ms": mx.long_ttft_p99_budget_ms,
                "short_e2e_p99_budget_ms": mx.short_e2e_p99_budget_ms,
                "short_goodput_ratio_budget": mx.short_goodput_ratio_budget,
            }

            unified_trials: list[dict[str, Any]] = []
            timelines: dict[str, list[dict[str, Any]]] = {}
            abort_reason: str | None = None

            for c_idx, combo in enumerate(combos):
                if abort_reason is not None:
                    break
                for rep in range(1, exp.repeats + 1):
                    trial_id = _trial_id_for_combo(combo, rep)
                    trial_prefix = f"m{run_tag}t{c_idx}r{rep}"
                    trial_dur = float(combo["duration_sec"])
                    before_counters, last_log_id = asyncio.run(_snapshot_pre_trial_async(active_db))
                    t_begin_pre = time.time()
                    cluster.begin_all(expected_accounting_mode=data.accounting_mode)
                    begin_unix_s = (t_begin_pre + time.time()) / 2.0

                    stages_objs = [
                        ShortStageSpec(
                            name=str(s["name"]),
                            rate=int(s["rate"]),
                            duration_sec=float(s["duration_sec"]),
                        )
                        for s in (combo.get("short_stages") or ())
                    ]
                    cycle = execute_mixed_trial_cycle(
                        spec=spec,
                        allocation=allocation,
                        engine_bin=engine_bin,
                        cluster=cluster,
                        mock_url=mock_url,
                        active_db=active_db,
                        tmpdir=tmpdir,
                        trial_id=trial_id,
                        trial_prefix=trial_prefix,
                        repeat_index=rep,
                        role=str(combo["role"]),
                        long_keys_path=long_keys_path,
                        short_keys_path=short_keys_path,
                        long_acc_base=long_acc_base,
                        short_acc_base=short_acc_base,
                        owners=owners,
                        long_contract=long_contract,
                        short_contract=short_contract,
                        warmup_idle_rss_mb=warmup_idle_rss_mb,
                        idle_rss_by_worker=idle_rss_by_worker,
                        streams=int(combo["streams"]),
                        short_rate=int(combo["rate"]),
                        long_pattern=str(combo["long_pattern"]),
                        duration_sec=trial_dur,
                        effective_probe=effective_probe,
                        begin_unix_s=begin_unix_s,
                        before_counters=before_counters,
                        last_log_id=last_log_id,
                        protocol=traf.protocol,
                        long_payload_template=gw_long_tmpl,
                        short_payload_template=gw_short_tmpl,
                        short_stages=format_short_stages_spec(stages_objs) if stages_objs else None,
                        drain_timeout_sec=exp.drain_timeout_sec
                        if exp.drain_timeout_sec > 0
                        else None,
                        mixed_budgets=mixed_budgets,
                    )
                    trial_rec = cycle["trial_rec"]
                    trial_rec["mixed"]["account_contention_verified"] = contention_meta
                    unified_trials.append(trial_rec)
                    timelines[trial_id] = cycle["timeline_rows"]

                    # Finding #8: never run subsequent trials on an undrained cluster.
                    go_rep = cycle["go_rep"]
                    any_drain_timeout = (
                        bool(cycle["drain_timed_out"])
                        or int((go_rep.get("long") or {}).get("drain_timed_out", 0)) > 0
                        or int((go_rep.get("short") or {}).get("drain_timed_out", 0)) > 0
                    )
                    if any_drain_timeout:
                        abort_reason = f"drain_timeout_after_trial:{trial_id}"
                        break

            attach_mixed_baselines(unified_trials)

            long_obs_avgs = [
                float((t.get("streaming") or {}).get("request_bytes_avg") or 0.0)
                for t in unified_trials
                if isinstance((t.get("streaming") or {}).get("request_bytes_avg"), (int, float))
                and float(t["streaming"]["request_bytes_avg"]) > 0
            ]
            long_obs_maxes = [
                int(t["streaming"]["request_bytes_max"])
                for t in unified_trials
                if isinstance((t.get("streaming") or {}).get("request_bytes_max"), int)
                and int(t["streaming"]["request_bytes_max"]) > 0
            ]
            short_obs_avgs = [
                float((t.get("short") or {}).get("request_bytes_avg") or 0.0)
                for t in unified_trials
                if isinstance((t.get("short") or {}).get("request_bytes_avg"), (int, float))
                and float(t["short"]["request_bytes_avg"]) > 0
            ]
            short_obs_maxes = [
                int(t["short"]["request_bytes_max"])
                for t in unified_trials
                if isinstance((t.get("short") or {}).get("request_bytes_max"), int)
                and int(t["short"]["request_bytes_max"]) > 0
            ]
            final_long_metrics = dict(long_profile_metrics)
            if long_obs_avgs:
                final_long_metrics["observed_request_bytes_avg"] = round(
                    sum(long_obs_avgs) / len(long_obs_avgs), 3
                )
                final_long_metrics["observed_request_bytes_max"] = (
                    max(long_obs_maxes) if long_obs_maxes else None
                )
            final_short_metrics = dict(short_profile_metrics)
            if short_obs_avgs:
                final_short_metrics["observed_request_bytes_avg"] = round(
                    sum(short_obs_avgs) / len(short_obs_avgs), 3
                )
                final_short_metrics["observed_request_bytes_max"] = (
                    max(short_obs_maxes) if short_obs_maxes else None
                )

            runtime_meta = {
                **dict(cluster.workers[0].runtime),
                "protocol": traf.protocol,
                "direct_calibration_protocol": direct_proto,
                "input_profile_metrics": {
                    "long": final_long_metrics,
                    "short": final_short_metrics,
                },
                "account_contention_verified": contention_meta,
            }
            if abort_reason is not None:
                runtime_meta["abort_reason"] = abort_reason
                runtime_meta["aborted_remaining_trials"] = True

            manifest = build_manifest(
                spec=spec,
                allocation=allocation,
                engine=engine_info,
                database=active_db,
                runtime=runtime_meta,
                calibration=direct_cal,
                workers_roster=cluster.expected_roster(),
                rlimit_nofile=nofile,
            )
            return write_run_bundle(
                obs.output_dir,
                manifest,
                unified_trials,
                timelines=timelines,
            )


def main(argv: list[str] | None = None) -> int:
    """Delegate ``python -m benchmark.mixed.run`` to the unified benchmark CLI."""
    from benchmark.cli import main as cli_main

    raw = list(argv) if argv is not None else sys.argv[1:]
    if "--scenario" not in raw and "--suite" not in raw:
        raw = ["--scenario", "mixed", *raw]
    return cli_main(raw)


if __name__ == "__main__":
    raise SystemExit(main())
