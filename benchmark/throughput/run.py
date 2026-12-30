"""Fixed-arrival request benchmark. Run on Linux with a private disposable PostgreSQL.

Example: uv run python -m benchmark.throughput.run --output reports --block /sys/block/vda/stat --cpus 2,4,6,8,10,12,14
CPU order: gateway, mock pair, generator pair, PostgreSQL pair. Use distinct physical cores.
"""

import argparse
import asyncio
import json
import math
import os
import platform
import secrets
import subprocess
import tempfile
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import asyncpg

from benchmark.common import harness as base
from benchmark.common.cluster import (
    MultiRssPoller,
    ResourceScope,
    WorkerCluster,
    aggregate_worker_telemetry,
    merge_worker_probe_samples,
    resolve_go_engine,
    sample_idle_rss_mb,
    validate_worker_snapshots,
)
from benchmark.common.config import (
    ConfigError,
    CpuAllocation,
    DataSpec,
    DeploymentSpec,
    ExperimentSpec,
    ObservabilitySpec,
    RoutingSpec,
    RunSpec,
    TrafficSpec,
    cpu_plan_from_legacy_seven,
    load_cpu_plan,
    validate_db_name,
    validate_run_spec,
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
    build_drain_state,
    reconcile_trial,
    snapshot_counters,
)
from benchmark.common.report import (
    build_manifest,
    build_throughput_trial_record,
    write_run_bundle,
)


def distribution(values):
    """Nearest rank in milliseconds from integer microseconds."""
    ordered = sorted(values)
    return {
        "n": len(ordered),
        **{
            k: round(ordered[math.ceil(q * len(ordered)) - 1] / 1000, 4) if ordered else None
            for k, q in [("p50", 0.5), ("p95", 0.95), ("p99", 0.99), ("p999", 0.999), ("max", 1)]
        },
    }


def load_stats(rows, mock, seconds, deadline, *, meta=None):
    """Summarize dispatch, completion, strict half-open window rates, and paired latencies."""
    sent = [r for r in rows if r["Sent"]]
    ok = [r for r in sent if r["Result"] == "ok"]
    measured_us_raw = meta.get("measured_window_us") if isinstance(meta, dict) else None
    has_exact_us = (
        isinstance(measured_us_raw, int)
        and not isinstance(measured_us_raw, bool)
        and measured_us_raw > 0
    )
    measured_sec_raw = meta.get("measured_window_sec") if isinstance(meta, dict) else None
    has_window_evidence = has_exact_us or (
        isinstance(measured_sec_raw, (int, float)) and measured_sec_raw > 0
    )
    if has_exact_us:
        window = int(measured_us_raw)
        denom_sec = window / 1_000_000.0
    elif isinstance(measured_sec_raw, (int, float)) and measured_sec_raw > 0:
        denom_sec = float(measured_sec_raw)
        window = round(denom_sec * 1_000_000)
    else:
        denom_sec = float(seconds)
        window = round(denom_sec * 1_000_000)
    timings = mock.get("timings_us") or {}

    events_list = mock.get("events") if isinstance(mock.get("events"), list) else None
    events_by_id: dict[str, list[dict]] = {}
    if events_list is not None:
        for ev in events_list:
            if isinstance(ev, dict) and ev.get("bench_id"):
                events_by_id.setdefault(str(ev["bench_id"]), []).append(ev)

    client_ttft_samples: list[int] = []
    added_ttft_samples: list[int] = []
    added_e2e_samples: list[int] = []
    paired_ok = 0
    unpaired_ok = 0
    multi_attempt_excluded = 0
    invalid_pairing = 0
    neg_ttft_count = 0
    min_neg_ttft_us: int | None = None
    neg_e2e_count = 0
    min_neg_e2e_us: int | None = None

    for r in ok:
        first_c = r.get("FirstContent") or r["End"]
        client_ttft_us = first_c - r["Sent"]
        if client_ttft_us >= 0:
            client_ttft_samples.append(client_ttft_us)
        if events_list is not None:
            evs = events_by_id.get(r["ID"], [])
            if not evs:
                unpaired_ok += 1
                continue
            if len(evs) > 1:
                multi_attempt_excluded += 1
                continue
            ev = evs[0]
            first_us = ev.get("first_content_us")
            end_us = ev.get("end_us")
            if (
                ev.get("status") != 200
                or ev.get("outcome") != "ok"
                or not isinstance(first_us, (int, float))
                or first_us < 0
                or not isinstance(end_us, (int, float))
                or end_us < 0
            ):
                invalid_pairing += 1
                continue
            paired_ok += 1
            added_ttft_us = int(first_c - r["Sent"] - first_us)
            if added_ttft_us < 0:
                neg_ttft_count += 1
                if min_neg_ttft_us is None or added_ttft_us < min_neg_ttft_us:
                    min_neg_ttft_us = added_ttft_us
            else:
                added_ttft_samples.append(added_ttft_us)

            added_e2e_us = int(r["End"] - r["Sent"] - end_us)
            if added_e2e_us < 0:
                neg_e2e_count += 1
                if min_neg_e2e_us is None or added_e2e_us < min_neg_e2e_us:
                    min_neg_e2e_us = added_e2e_us
            else:
                added_e2e_samples.append(added_e2e_us)

    sent_in_window = sum(0 <= r["Sent"] < window for r in sent)
    completed_in_window = sum(0 <= r["End"] < window for r in ok)

    wire_sse_events = sum(int(r.get("WireSSEEvents") or 0) for r in rows)
    wire_bytes = sum(int(r.get("WireBytes") or 0) for r in rows)
    req_byte_vals = [int(r["RequestBytes"]) for r in rows if int(r.get("RequestBytes") or 0) > 0]
    req_bytes_avg = (
        round(sum(req_byte_vals) / len(req_byte_vals), 3)
        if req_byte_vals
        else (meta.get("request_bytes_avg") if isinstance(meta, dict) else None)
    )
    req_bytes_max = (
        max(req_byte_vals)
        if req_byte_vals
        else (meta.get("request_bytes_max") if isinstance(meta, dict) else None)
    )

    return {
        "scheduled_rps": len(rows) / denom_sec,
        "sent_rps": sent_in_window / denom_sec,
        "complete_rps": completed_in_window / denom_sec,
        "cohort_rps": len(ok) / denom_sec,
        "goodput": sum(r["End"] - r["Plan"] <= deadline * 1000 for r in ok) / denom_sec,
        "sent_in_window": sent_in_window,
        "completed_in_window": completed_in_window,
        "measured_window_us": window if has_window_evidence else None,
        "measured_window_sec": denom_sec if has_window_evidence else None,
        "has_window_time_evidence": has_window_evidence,
        "scheduled": len(rows),
        "sent": len(sent),
        "ok": len(ok),
        "dropped": sum(r["Result"] == "dropped" for r in rows),
        "outcomes": Counter(f"{r['Status']}/{r['Result']}" for r in rows),
        "peak": max((r["Active"] for r in rows), default=0),
        "late_writes": sum(r["Sent"] >= window for r in sent),
        "wire_sse_events": wire_sse_events,
        "wire_bytes": wire_bytes,
        "request_bytes_avg": req_bytes_avg,
        "request_bytes_max": req_bytes_max,
        "scheduler_ms": distribution(r["Dispatch"] - r["Plan"] for r in rows if r["Dispatch"]),
        "client_queue_ms": distribution(r["Sent"] - r["Dispatch"] for r in sent),
        "client_ttft_ms": distribution(client_ttft_samples),
        "e2e_ms": distribution(r["End"] - r["Plan"] for r in ok),
        "all_sent_ms": distribution(r["End"] - r["Plan"] for r in sent),
        "added_ms": distribution(
            r["End"] - r["Sent"] - timings[r["ID"]] for r in ok if r["ID"] in timings
        ),
        "added_ttft_ms": distribution(added_ttft_samples) if events_list is not None else None,
        "added_e2e_ms": distribution(added_e2e_samples) if events_list is not None else None,
        "paired_ok_count": paired_ok if events_list is not None else None,
        "unpaired_ok_count": unpaired_ok if events_list is not None else None,
        "multi_attempt_excluded": multi_attempt_excluded if events_list is not None else None,
        "invalid_pairing_count": invalid_pairing if events_list is not None else None,
        "negative_added_ttft_count": neg_ttft_count if events_list is not None else None,
        "min_added_ttft_ms": round(min_neg_ttft_us / 1000.0, 4)
        if min_neg_ttft_us is not None
        else None,
        "negative_added_e2e_count": neg_e2e_count if events_list is not None else None,
        "min_added_e2e_ms": round(min_neg_e2e_us / 1000.0, 4)
        if min_neg_e2e_us is not None
        else None,
        "mock_dropped_events": mock.get("dropped_events"),
        "mock_dropped_timings": mock.get("dropped_timings"),
        "tail_ms": max(0, max((r["End"] for r in rows), default=0) - window) / 1000,
        "mock": {
            **{k: v for k, v in mock.items() if k not in ("timings_us", "events")},
            "events_count": len(events_list) if events_list is not None else None,
        },
    }


def docker(*args):
    """Run the Docker CLI and return its output."""
    return subprocess.check_output(["docker", *args], text=True).strip()


def _parse_cpu_csv(raw: str | None) -> tuple[int, ...]:
    if not raw:
        return ()
    return tuple(int(part.strip()) for part in raw.split(",") if part.strip())


@contextmanager
def private_db(args):
    """Provision a disposable private PostgreSQL container via ``common.database.managed_database``."""
    db_mode = "private-disk" if args.disk else "private-tmpfs"
    with managed_database(
        db_mode,
        db_name=getattr(args, "db_name", None),
        pg_cpus=_parse_cpu_csv(getattr(args, "pg_cpu", None)),
        block_device=getattr(args, "block", None),
        shared_cpus=bool(getattr(args, "shared_cpus", False)),
    ) as handle:
        args._db_handle = handle
        if handle.block_device is not None:
            args.block = handle.block_device
        args.sampled_device = handle.sampled_device
        try:
            yield handle.db_name
        finally:
            args._db_handle = None


async def connect(name, handle: DatabaseHandle | None = None):
    """Connect to the private benchmark database without relying on mutated globals."""
    return await asyncpg.connect(
        user=handle.user if handle is not None else base.BENCH_DB_USER,
        password=handle.password if handle is not None else base.BENCH_DB_PASSWORD,
        host=handle.host if handle is not None else base.BENCH_DB_HOST,
        port=handle.port if handle is not None else base.BENCH_DB_PORT,
        database=name,
    )


async def inspect_auth(name, db, handle: DatabaseHandle | None = None):
    """Run the actual store lookup; export only plan structure, never predicates or args."""
    from serving.storage.postgres_operational import PostgresOperationalStore
    from tests.fixtures.postgres import FENCE_SECRET

    events = []

    async def init(conn):
        conn.add_query_logger(events.append)

    async with asyncpg.create_pool(
        host=handle.host if handle is not None else base.BENCH_DB_HOST,
        port=handle.port if handle is not None else base.BENCH_DB_PORT,
        user=handle.user if handle is not None else base.BENCH_DB_USER,
        password=handle.password if handle is not None else base.BENCH_DB_PASSWORD,
        database=name,
        min_size=1,
        max_size=1,
        init=init,
    ) as pool:
        store = PostgresOperationalStore(pool, fence_secret=FENCE_SECRET)
        await store.get_auth_context_with_spend(
            await db.fetchval("SELECT key_hash FROM api_keys ORDER BY id LIMIT 1")
        )
        await asyncio.sleep(0)
    lookup = next(e for e in events if "FROM api_keys k" in e.query)
    plan = json.loads(
        await db.fetchval("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + lookup.query, *lookup.args)
    )[0]

    def trim(node):
        return {
            k: node[k]
            for k in (
                "Node Type",
                "Relation Name",
                "Index Name",
                "Actual Rows",
                "Actual Loops",
                "Shared Hit Blocks",
                "Shared Read Blocks",
                "Actual Total Time",
            )
            if k in node
        } | {"children": [trim(c) for c in node.get("Plans", [])]}

    return {
        "plan": trim(plan["Plan"]),
        "planning_ms": plan["Planning Time"],
        "execution_ms": plan["Execution Time"],
        "log_indexes": await db.fetchval(
            "SELECT count(*) FROM pg_indexes WHERE tablename='api_logs'"
        ),
    }


async def snapshot(mon, name):
    """Read PostgreSQL counters at a trial boundary."""
    stats = dict(
        await mon.fetchrow(
            """SELECT xact_commit,xact_rollback,tup_inserted,tup_updated,tup_deleted,
          blks_hit,blks_read,deadlocks,blk_read_time,blk_write_time,
          pg_wal_lsn_diff(pg_current_wal_insert_lsn(),'0/0')::bigint AS wal
          FROM pg_stat_database WHERE datname=$1""",
            name,
        )
    )
    sql = await mon.fetch(
        """SELECT queryid,query,calls,total_exec_time,rows,wal_bytes::bigint AS wal
        FROM pg_stat_statements WHERE dbid=(SELECT oid FROM pg_database WHERE datname=$1)""",
        name,
    )
    return stats, {r["queryid"]: r for r in sql}


def _disk_sample(block):
    if block is None or not block.is_file():
        return None, time.monotonic()
    return list(map(int, block.read_text().split())), time.monotonic()


def db_stats(before, after, seconds):
    """Calculate database and disk deltas for a trial."""
    a, b, x = before
    c, d, y = after
    delta = {k: c[k] - v for k, v in a.items()}
    delta["hit_ratio"] = delta["blks_hit"] / max(1, delta["blks_hit"] + delta["blks_read"])
    queries = []
    for key, row in d.items():
        diff = {
            k: row[k] - b.get(key, {}).get(k, 0)
            for k in ("calls", "total_exec_time", "rows", "wal")
        }
        if diff["calls"] > 0:
            # Never export raw statements (including SET values and comments).
            words = " ".join(row["query"].lower().split())
            label = next(
                (
                    t
                    for t in (
                        "from api_keys k",
                        "insert into api_logs",
                        "insert into user_daily_cost",
                        "update api_keys",
                        "insert into spend_reservations",
                        "delete from spend_reservations",
                        "spend_settlements",
                        "spend_settlement_members",
                        "pg_advisory_xact",
                        "spend_reservations",
                        "reset all",
                        "pg_advisory_unlock_all",
                        "unlisten",
                        "close all",
                        "set local",
                        "begin",
                        "commit",
                        "rollback",
                    )
                    if t in words
                ),
                "other",
            )
            queries.append(dict(label=label, id=str(key), **diff))
    io = None
    if x is not None and y is not None:
        io = {}
        for i, op in ((0, "read"), (4, "write")):
            count = y[i] - x[i]
            io[op] = {
                "iops": count / seconds,
                "bytes_s": (y[i + 2] - x[i + 2]) * 512 / seconds,
                "await_ms": (y[i + 3] - x[i + 3]) / count if count else None,
            }
    return dict(**delta, host_disk=io, sql=sorted(queries, key=lambda q: -q["total_exec_time"]))


async def counters(db):
    """Read per-owner request and cost totals for reconciliation (2-tuple legacy format)."""
    return await snapshot_counters(db, bucketed=False)


def reconcile(
    rows,
    logs,
    samples,
    owners,
    before,
    after,
    args,
    *,
    upstream=None,
    drain_state=None,
    require_drain_evidence=False,
):
    """Audit settlement independently of whether the client received the reply."""
    contract = UsageContract.standard_synthetic(
        frames=int(getattr(args, "frames", 0)),
        price_per_million=str(getattr(args, "price_per_million", "1")),
        store_full_content=bool(getattr(args, "store_full_content", False)),
        prompt_bytes=int(getattr(args, "size", 1024)),
        padding_style="throughput",
        protocol=str(getattr(args, "protocol", "chat")),
        input_profile=str(getattr(args, "input_profile", "custom")),
        expected_surface=expected_log_surface(str(getattr(args, "protocol", "chat"))),
    )
    res = reconcile_trial(
        requests=rows,
        logs=logs,
        samples=samples,
        owners=owners,
        before_counters=before,
        after_counters=after,
        contract=contract,
        request_probe=getattr(args, "request_probe", "detail"),
        upstream=upstream,
        drain_state=drain_state,
        require_drain_evidence=require_drain_evidence,
        require_upstream_evidence=require_drain_evidence,
        require_probe_evidence=require_drain_evidence,
    )
    res["issues"] = Counter(res["issues"])
    return res


def _compute_throughput_rates(
    *,
    db_stats: dict[str, Any],
    seconds: float,
    logs_count: int,
    progress: dict[str, Any],
    samples: dict[str, Any] | None,
    request_probe: str,
) -> dict[str, Any]:
    """Compute DB and steady-window timeline rates while preserving unknown (None) values."""
    rates: dict[str, Any] = {
        k: db_stats[k] / seconds for k in ("xact_commit", "tup_inserted", "tup_updated", "wal")
    }
    raw_timeline = (samples.get("timeline") or []) if isinstance(samples, dict) else []
    points = [
        p
        for p in raw_timeline
        if isinstance(p, dict)
        and p.get("phase") != "drain"
        and isinstance(p.get("elapsed_ms"), (int, float))
        and not isinstance(p.get("elapsed_ms"), bool)
        and float(p["elapsed_ms"]) < seconds * 1000.0
    ]
    missing_reasons: list[str] = []
    queue_growth: float | None = None
    persisted_in_window: float | None = None

    if points:
        last_pt = points[-1]
        elapsed_ms = float(last_pt["elapsed_ms"])
        complete_roster = last_pt.get("complete_roster", True) is not False
        logs_obj = last_pt.get("logs") if isinstance(last_pt.get("logs"), dict) else {}
        queued_val = logs_obj.get("queued")
        persisted_val = last_pt.get("persisted")
        has_valid_elapsed = elapsed_ms > 0
        has_valid_queued = (
            complete_roster
            and has_valid_elapsed
            and isinstance(queued_val, (int, float))
            and not isinstance(queued_val, bool)
        )
        has_valid_persisted = (
            complete_roster
            and has_valid_elapsed
            and isinstance(persisted_val, (int, float))
            and not isinstance(persisted_val, bool)
        )
        if has_valid_queued:
            queue_growth = float(queued_val) * 1000.0 / elapsed_ms
        elif request_probe != "no-log":
            missing_reasons.append(
                "incomplete_steady_timeline_tail"
                if not complete_roster
                else "missing_steady_timeline_queued"
            )
        if request_probe != "light":
            if has_valid_persisted:
                persisted_in_window = float(persisted_val) * 1000.0 / elapsed_ms
            elif request_probe != "no-log":
                missing_reasons.append(
                    "incomplete_steady_timeline_tail"
                    if not complete_roster
                    else "missing_steady_timeline_persisted"
                )
        if any(p.get("complete_roster") is False for p in points) and request_probe != "no-log":
            missing_reasons.append("incomplete_steady_timeline_roster")

    rates["enqueue"] = (
        progress["scheduled"] / seconds
        if request_probe != "light" and "scheduled" in progress
        else None
    )
    rates["persisted"] = logs_count / seconds
    rates["queue_growth"] = queue_growth
    rates["persisted_in_window"] = persisted_in_window
    if missing_reasons:
        rates["steady_timeline_missing_reasons"] = list(dict.fromkeys(missing_reasons))
    return rates


async def get(url, method="GET"):
    """Call a local benchmark endpoint without blocking the event loop."""
    return await asyncio.to_thread(base._http_json, url, method=method, timeout=30)


async def trial(
    args,
    engine,
    mock,
    rate,
    seconds,
    prefix,
    gw=None,
    db=None,
    mon=None,
    owners=None,
    *,
    cluster: WorkerCluster | None = None,
):
    """Run one fixed-rate benchmark trial and save its report."""
    report = {"target": rate, "seconds": seconds, "prefix": prefix}
    has_gw = cluster is not None or gw is not None
    if has_gw:
        prior = await snapshot_counters(db, bucketed=True)
        last_id = await db.fetchval("SELECT coalesce(max(id), 0) FROM api_logs")
        before = await snapshot(mon, args.db)
    await get(mock + "/__mock__/drain")
    expected_reset_seqs: dict[str, int] | None = None
    reset_val_errors: list[str] = []
    if cluster is not None:
        await asyncio.to_thread(cluster.begin_all, expected_accounting_mode=args.mode)
        reset_res, reset_errs, _ = await asyncio.to_thread(
            cluster.reset_all,
            expected_accounting_mode=args.mode,
            expected_config_version=getattr(args, "config_version", "v1"),
        )
        if reset_errs:
            raise RuntimeError(f"worker reset_all failed: {reset_errs}")
        expected_reset_seqs = {}
        for w in cluster.workers:
            r = reset_res.get(w.worker_id)
            seq_val = (
                r["worker"].get("reset_seq")
                if isinstance(r, dict) and isinstance(r.get("worker"), dict)
                else None
            )
            if isinstance(seq_val, int) and not isinstance(seq_val, bool):
                expected_reset_seqs[w.worker_id] = seq_val
            else:
                reset_val_errors.append(f"reset:missing_worker_reset_seq:{w.worker_id}")
        rss_multi = MultiRssPoller(
            cluster.pids_by_worker,
            interval_sec=float(getattr(args, "sample_interval_sec", 0.5)),
        )
        rss_multi.start()
        rss_single = None
    elif gw is not None:
        probe = gw + "/__bench__/"
        if (await get(probe + "begin", "POST"))["mode"] != args.mode:
            raise RuntimeError("accounting mode mismatch")
        await get(probe + "reset", "POST")
        rss_single = base._RssPoller(args.pid)
        rss_single.start()
        rss_multi = None
    else:
        rss_single = None
        rss_multi = None

    cmd = []
    if (
        getattr(args, "load_cpu", None)
        and not getattr(args, "shared_cpus", False)
        and platform.system() == "Linux"
    ):
        cmd.extend(["taskset", "-c", args.load_cpu])
    cmd.extend([str(engine), "requests"])
    if cluster is not None:
        if len(cluster.urls) == 1:
            cmd.extend(["--url", cluster.urls[0]])
        else:
            cmd.extend(["--urls", ",".join(cluster.urls)])
    else:
        cmd.extend(["--url", gw or mock])
    req_protocol = (
        str(getattr(args, "protocol", "chat"))
        if has_gw
        else direct_calibration_protocol(str(getattr(args, "protocol", "chat")))
    )
    req_tmpl = (
        getattr(args, "_gw_payload_template", None)
        if has_gw
        else getattr(args, "_direct_payload_template", None)
    )
    cmd.extend(
        [
            "--model",
            base.BENCH_MODEL_ID if has_gw else base.BENCH_UPSTREAM_MODEL,
            "--prefix",
            prefix,
            "--rate",
            str(rate),
            "--seconds",
            str(seconds),
            "--size",
            str(args.size),
            "--frames",
            str(args.frames),
            "--limit",
            str(args.limit),
            "--protocol",
            req_protocol,
        ]
    )
    if req_tmpl:
        cmd.extend(["--payload-template", str(req_tmpl)])
    with tempfile.TemporaryDirectory(prefix="bench_req_meta_") as meta_dir:
        meta_path = Path(meta_dir) / f"{prefix}_meta.json"
        cmd.extend(["--meta-file", str(meta_path)])
        if has_gw:
            cmd.extend(["--keys", str(args.keys)])
            disk_start, start = _disk_sample(getattr(args, "block", None))
        pg = []
        analytics = []
        window_gateway = None
        window_tels_by_worker: dict[str, dict[str, Any] | None] | None = None
        barrier_skew_ms: float | None = None
        worker_val_errors: list[str] = list(reset_val_errors)
        queue_series_by_worker: dict[str, list[tuple[float, int]]] = (
            {w.worker_id: [] for w in cluster.workers} if cluster is not None else {}
        )
        synchronized_queue_snapshots: list[tuple[float, dict[str, int | None]]] = []
        rss_win_end = None
        go_meta: dict | None = None
        with tempfile.TemporaryFile() as output:
            proc = await asyncio.create_subprocess_exec(*cmd, stdout=output)
            try:
                if has_gw:
                    while proc.returncode is None:
                        now = time.monotonic()
                        if window_gateway is None and now - start >= seconds:
                            if cluster is not None:
                                win_tels, tel_errs, barrier_skew_ms = await asyncio.to_thread(
                                    cluster.telemetry_all
                                )
                                window_tels_by_worker = win_tels
                                for wid, err in tel_errs.items():
                                    worker_val_errors.append(f"worker_telemetry_error:{wid}({err})")
                                valid_tels = {
                                    k: v for k, v in win_tels.items() if isinstance(v, dict)
                                }
                                window_gateway = (
                                    valid_tels["w0"]
                                    if len(cluster.workers) == 1 and "w0" in valid_tels
                                    else aggregate_worker_telemetry(
                                        per_worker_telemetry=valid_tels,
                                        expected_worker_ids=[w.worker_id for w in cluster.workers],
                                    )["combined_telemetry"]
                                )
                            else:
                                window_gateway = await get(probe + "telemetry")
                            rss_win_end = time.monotonic() - start
                        wait_s = 0.5
                        if window_gateway is None:
                            rem = (start + seconds) - time.monotonic()
                            wait_s = min(0.5, max(0.01, rem))
                        try:
                            await asyncio.wait_for(proc.wait(), wait_s)
                        except TimeoutError:
                            now = time.monotonic()
                            if window_gateway is None and now - start >= seconds:
                                if cluster is not None:
                                    win_tels, tel_errs, barrier_skew_ms = await asyncio.to_thread(
                                        cluster.telemetry_all
                                    )
                                    window_tels_by_worker = win_tels
                                    for wid, err in tel_errs.items():
                                        worker_val_errors.append(
                                            f"worker_telemetry_error:{wid}({err})"
                                        )
                                    valid_tels = {
                                        k: v for k, v in win_tels.items() if isinstance(v, dict)
                                    }
                                    window_gateway = (
                                        valid_tels["w0"]
                                        if len(cluster.workers) == 1 and "w0" in valid_tels
                                        else aggregate_worker_telemetry(
                                            per_worker_telemetry=valid_tels
                                        )["combined_telemetry"]
                                    )
                                else:
                                    window_gateway = await get(probe + "telemetry")
                                rss_win_end = time.monotonic() - start
                                continue
                            pg.append(
                                dict(
                                    await mon.fetchrow(
                                        """SELECT count(*) connections,
                           count(*) FILTER (WHERE state='active') active,
                           count(*) FILTER (WHERE wait_event_type='Lock') locks,
                           count(*) FILTER (WHERE wait_event='advisory') advisory,
                           count(*) FILTER (WHERE wait_event='transactionid') row_locks
                           FROM pg_stat_activity WHERE datname=$1""",
                                        args.db,
                                    )
                                )
                            )
                            if len(pg) % 2 == 0:
                                if cluster is not None:
                                    progs_tick, p_tick_errs, _ = await asyncio.to_thread(
                                        cluster.progress_all, phase="steady"
                                    )
                                    elapsed_q = time.monotonic() - start
                                    for wid, err in p_tick_errs.items():
                                        worker_val_errors.append(
                                            f"progress:worker_error:{wid}({err})"
                                        )
                                    p_tick_val = validate_worker_snapshots(
                                        expected_workers=cluster.expected_roster(),
                                        snapshots_by_worker=progs_tick,
                                        expected_accounting_mode=args.mode,
                                        stage="progress",
                                    )
                                    worker_val_errors.extend(p_tick_val["reasons"])
                                    q_snap: dict[str, int | None] = {}
                                    for w in cluster.workers:
                                        pt = progs_tick.get(w.worker_id)
                                        if isinstance(pt, dict):
                                            q = (pt.get("logs") or {}).get("queued")
                                            if isinstance(q, int) and not isinstance(q, bool):
                                                queue_series_by_worker[w.worker_id].append(
                                                    (elapsed_q, q)
                                                )
                                                q_snap[w.worker_id] = q
                                            else:
                                                q_snap[w.worker_id] = None
                                        else:
                                            q_snap[w.worker_id] = None
                                    synchronized_queue_snapshots.append((elapsed_q, q_snap))
                                else:
                                    await get(probe + "progress")
                                if args.analytics:
                                    t = time.monotonic()
                                    await db.fetch("""SELECT provider, sum(cost_usd) FROM api_logs
                                        WHERE timestamp>=now()-interval '1 hour' GROUP BY provider""")
                                    analytics.append((time.monotonic() - t) * 1e6)
                if await proc.wait():
                    raise RuntimeError("load failed")
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
            if meta_path.is_file():
                go_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if has_gw:
                t_load_done = time.monotonic()
                drain_error: str | None = None
                backend_drain_timed_out = False
                post_drain_gateway = None
                post_tels_by_worker: dict[str, dict[str, Any] | None] | None = None
                progress: dict = {}
                progs_by_worker: dict[str, dict[str, Any] | None] | None = None
                try:
                    if window_gateway is None:
                        if cluster is not None:
                            win_tels, tel_errs, barrier_skew_ms = await asyncio.to_thread(
                                cluster.telemetry_all
                            )
                            window_tels_by_worker = win_tels
                            for wid, err in tel_errs.items():
                                worker_val_errors.append(f"worker_telemetry_error:{wid}({err})")
                            valid_tels = {k: v for k, v in win_tels.items() if isinstance(v, dict)}
                            window_gateway = (
                                valid_tels["w0"]
                                if len(cluster.workers) == 1 and "w0" in valid_tels
                                else aggregate_worker_telemetry(per_worker_telemetry=valid_tels)[
                                    "combined_telemetry"
                                ]
                            )
                        else:
                            window_gateway = await get(probe + "telemetry")
                        rss_win_end = t_load_done - start
                    until = time.monotonic() + 45
                    sticky_drain_val_errs: list[str] = []
                    while True:
                        if cluster is not None:
                            progs_by_worker, p_errs, _ = await asyncio.to_thread(
                                cluster.progress_all, phase="drain"
                            )
                            p_drain_val = validate_worker_snapshots(
                                expected_workers=cluster.expected_roster(),
                                snapshots_by_worker=progs_by_worker,
                                expected_accounting_mode=args.mode,
                                stage="progress_drain",
                            )
                            if p_drain_val["reasons"]:
                                sticky_drain_val_errs.extend(p_drain_val["reasons"])
                            if not p_errs and p_drain_val["valid"]:
                                all_progs_done = True
                                for w in cluster.workers:
                                    p = progs_by_worker.get(w.worker_id) or {}
                                    logs_obj = p.get("logs")
                                    logs_done = (
                                        isinstance(logs_obj, dict)
                                        and logs_obj.get("finished") is True
                                    )
                                    ledgers = p.get("ledgers")
                                    ledgers_done = isinstance(ledgers, list) and all(
                                        isinstance(lg, dict) and lg.get("finished") is True
                                        for lg in ledgers
                                    )
                                    if not (logs_done and p.get("reserved") == 0 and ledgers_done):
                                        all_progs_done = False
                                        break
                                if all_progs_done:
                                    post_tels_by_worker, t_errs, _ = await asyncio.to_thread(
                                        cluster.telemetry_all
                                    )
                                    t_post_val = validate_worker_snapshots(
                                        expected_workers=cluster.expected_roster(),
                                        snapshots_by_worker=post_tels_by_worker,
                                        expected_accounting_mode=args.mode,
                                        expected_config_version=getattr(
                                            args, "config_version", "v1"
                                        ),
                                        expected_reset_seqs=expected_reset_seqs,
                                        stage="post_drain",
                                        require_config_version=True,
                                    )
                                    if t_post_val["reasons"]:
                                        sticky_drain_val_errs.extend(t_post_val["reasons"])
                                    if not t_errs and t_post_val["valid"]:
                                        all_tels_done = True
                                        for w in cluster.workers:
                                            pt = post_tels_by_worker.get(w.worker_id) or {}
                                            up_acq = (pt.get("upstream_http") or {}).get("acquired")
                                            req_in = (
                                                (pt.get("db_pools") or {}).get("request_pool") or {}
                                            ).get("in_use")
                                            lq = (pt.get("log_queue") or {}).get("qsize")
                                            if not (up_acq == 0 and req_in == 0 and lq == 0):
                                                all_tels_done = False
                                                break
                                        if all_tels_done:
                                            valid_post = {
                                                k: v
                                                for k, v in post_tels_by_worker.items()
                                                if isinstance(v, dict)
                                            }
                                            post_drain_gateway = (
                                                valid_post["w0"]
                                                if len(cluster.workers) == 1 and "w0" in valid_post
                                                else aggregate_worker_telemetry(
                                                    per_worker_telemetry=valid_post,
                                                    expected_worker_ids=[
                                                        w.worker_id for w in cluster.workers
                                                    ],
                                                )["combined_telemetry"]
                                            )
                                            progress = (
                                                progs_by_worker.get("w0") or {}
                                                if len(cluster.workers) == 1
                                                else {
                                                    "scheduled": sum(
                                                        int((p or {}).get("scheduled", 0))
                                                        for p in progs_by_worker.values()
                                                    ),
                                                    "persisted": sum(
                                                        int((p or {}).get("persisted", 0))
                                                        for p in progs_by_worker.values()
                                                    ),
                                                    "reserved": sum(
                                                        int((p or {}).get("reserved", 0))
                                                        for p in progs_by_worker.values()
                                                    ),
                                                    "workers": progs_by_worker,
                                                }
                                            )
                                            break
                        else:
                            progress = await get(probe + "progress")
                            logs_obj = progress.get("logs")
                            logs_done = (
                                isinstance(logs_obj, dict) and logs_obj.get("finished") is True
                            )
                            ledgers = progress.get("ledgers")
                            ledgers_done = isinstance(ledgers, list) and all(
                                isinstance(ledger, dict) and ledger.get("finished") is True
                                for ledger in ledgers
                            )
                            if logs_done and progress.get("reserved") == 0 and ledgers_done:
                                post_drain_gateway = await get(probe + "telemetry")
                                upstream_acq = (post_drain_gateway.get("upstream_http") or {}).get(
                                    "acquired"
                                )
                                req_pool_in_use = (
                                    (post_drain_gateway.get("db_pools") or {}).get("request_pool")
                                    or {}
                                ).get("in_use")
                                log_qsize = (post_drain_gateway.get("log_queue") or {}).get("qsize")
                                if (
                                    upstream_acq in (0, None)
                                    and req_pool_in_use in (0, None)
                                    and log_qsize in (0, None)
                                ):
                                    break
                        if time.monotonic() > until:
                            backend_drain_timed_out = True
                            if cluster is not None and post_tels_by_worker is None:
                                post_tels_by_worker, _, _ = await asyncio.to_thread(
                                    cluster.telemetry_all
                                )
                                valid_post = {
                                    k: v
                                    for k, v in post_tels_by_worker.items()
                                    if isinstance(v, dict)
                                }
                                post_drain_gateway = (
                                    aggregate_worker_telemetry(per_worker_telemetry=valid_post)[
                                        "combined_telemetry"
                                    ]
                                    if valid_post
                                    else None
                                )
                            elif post_drain_gateway is None and gw is not None:
                                post_drain_gateway = await get(probe + "telemetry")
                            break
                        await asyncio.sleep(0.05)
                    if sticky_drain_val_errs:
                        worker_val_errors.extend(sticky_drain_val_errs)
                except Exception as exc:
                    drain_error = repr(exc)
                    backend_drain_timed_out = True
                disk_end, stop = _disk_sample(getattr(args, "block", None))
                elapsed = stop - start
                if go_meta and isinstance(go_meta.get("network_drain_sec"), (int, float)):
                    network_drain_s = round(max(0.0, float(go_meta["network_drain_sec"])), 4)
                else:
                    network_drain_s = round(max(0.0, t_load_done - (start + seconds)), 4)
                backend_drain_s = round(max(0.0, stop - t_load_done), 4)
                pg_stats_flush_s = 1.1
                if rss_multi is not None:
                    rss_by_worker, rss_series_by_worker = rss_multi.stop(
                        win_start=0.0, win_end=rss_win_end
                    )
                    sync_rss_snaps = rss_multi.synchronized_snapshots()
                    rss_timeline = rss_multi.timeline()
                    agg_rss = (
                        rss_by_worker["w0"]
                        if len(cluster.workers) == 1 and "w0" in rss_by_worker
                        else aggregate_worker_telemetry(
                            per_worker_telemetry={
                                k: v
                                for k, v in (window_tels_by_worker or {}).items()
                                if isinstance(v, dict)
                            },
                            per_worker_rss=rss_by_worker,
                            per_worker_rss_timelines=rss_series_by_worker,
                            synchronized_rss_snapshots=sync_rss_snaps,
                            expected_worker_ids=[w.worker_id for w in cluster.workers],
                            win_start=0.0,
                            win_end=rss_win_end,
                        )["cluster_rss"]
                    )
                else:
                    assert rss_single is not None
                    agg_rss = rss_single.stop(win_start=0.0, win_end=rss_win_end)
                    rss_timeline = rss_single.timeline()
                    rss_by_worker = None
                    rss_series_by_worker = None
                    sync_rss_snaps = None

                if cluster is not None and window_tels_by_worker is not None:
                    snap_val = validate_worker_snapshots(
                        expected_workers=cluster.expected_roster(),
                        snapshots_by_worker=window_tels_by_worker,
                        expected_accounting_mode=args.mode,
                        expected_config_version=getattr(args, "config_version", "v1"),
                        expected_reset_seqs=expected_reset_seqs,
                        stage="window",
                        require_config_version=True,
                    )
                    worker_val_errors.extend(snap_val["reasons"])
                    if post_tels_by_worker is not None:
                        post_val = validate_worker_snapshots(
                            expected_workers=cluster.expected_roster(),
                            snapshots_by_worker=post_tels_by_worker,
                            expected_accounting_mode=args.mode,
                            expected_config_version=getattr(args, "config_version", "v1"),
                            expected_reset_seqs=expected_reset_seqs,
                            stage="post_drain",
                            require_config_version=True,
                        )
                        worker_val_errors.extend(post_val["reasons"])

                report.update(
                    analytics_ms=distribution(analytics),
                    drain_s=max(0, elapsed - seconds),
                    network_drain_s=network_drain_s,
                    backend_drain_s=backend_drain_s,
                    pg_stats_flush_s=pg_stats_flush_s,
                    disk_sample_s=elapsed,
                    pg_samples=pg,
                    rss=agg_rss,
                    rss_timeline=rss_timeline,
                    gateway=window_gateway,
                    post_drain_gateway=post_drain_gateway,
                    final=progress,
                    meta=go_meta,
                )
                if cluster is not None:
                    report["gateway_by_worker"] = window_tels_by_worker
                    report["post_drain_gateway_by_worker"] = post_tels_by_worker
                    report["rss_by_worker"] = rss_by_worker
                    report["rss_series_by_worker"] = rss_series_by_worker
                    report["queue_series_by_worker"] = queue_series_by_worker
                    report["synchronized_rss_snapshots"] = sync_rss_snaps
                    report["synchronized_queue_snapshots"] = synchronized_queue_snapshots
                    report["expected_reset_seqs"] = expected_reset_seqs
                    report["warmup_idle_rss_by_worker"] = getattr(
                        args, "_warmup_idle_rss_by_worker", None
                    )
                    report["telemetry_barrier_skew_ms"] = barrier_skew_ms
                if drain_error is not None:
                    report["drain_error"] = drain_error
                    report["backend_drain_timed_out"] = True
                await asyncio.sleep(
                    pg_stats_flush_s
                )  # PG15 cumulative stats flush, outside load window
                after = await snapshot(mon, args.db)
                report["db"] = db_stats((*before, disk_start), (*after, disk_end), elapsed)
                if drain_error is None:
                    try:
                        if cluster is not None:
                            s_by_w, s_errs, _ = await asyncio.to_thread(cluster.samples_all)
                            for wid, err in s_errs.items():
                                worker_val_errors.append(f"worker_samples_error:{wid}({err})")
                            samples, p_val_errs = merge_worker_probe_samples(
                                s_by_w,
                                expected_workers=cluster.expected_roster(),
                                expected_accounting_mode=args.mode,
                                window_ms=seconds * 1000.0,
                            )
                            worker_val_errors.extend(p_val_errs)
                        else:
                            samples = await get(probe + "samples")
                    except Exception as exc:
                        drain_error = repr(exc)
                        report["drain_error"] = drain_error
                        samples = None
                else:
                    samples = None
                if worker_val_errors:
                    report["worker_validation_errors"] = list(dict.fromkeys(worker_val_errors))
                if isinstance(samples, dict):
                    report.update(
                        timeline=samples.get("timeline") or [],
                        timings_ms={
                            k: distribution(v) for k, v in (samples.get("us") or {}).items()
                        },
                    )
                else:
                    report.update(timeline=[], timings_ms={})
            elif go_meta is not None:
                report["meta"] = go_meta
            output.seek(0)
            rows = json.load(output)
    drained = await get(mock + "/__mock__/drain")
    report["load"] = load_stats(rows, drained, seconds, args.slo_ms, meta=go_meta)
    if has_gw and isinstance(drained.get("events"), list):
        ev_name = f"{prefix}_mock_events.json"
        (args.output / ev_name).write_text(json.dumps(drained["events"]))
        report["evidence"] = {"mock_events_file": ev_name, "events_count": len(drained["events"])}
    if has_gw:
        logs = await db.fetch(
            """SELECT request_id, user_id,
             key_id AS col_key_id,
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
            last_id,
        )
        reservations_after = await db.fetchval("SELECT count(*) FROM spend_reservations")
        if cluster is not None:
            drain_state = build_cluster_drain_state(
                expected_worker_ids=[w.worker_id for w in cluster.workers],
                window_telemetry_by_worker=window_tels_by_worker or {},
                post_drain_telemetry_by_worker=post_tels_by_worker or {},
                progress_by_worker=progs_by_worker or {},
                mock_stats=drained,
                reservations_after=reservations_after,
                backend_drain_timed_out=backend_drain_timed_out,
                mock_dropped_timings=drained.get("dropped_timings"),
                mock_dropped_events=drained.get("dropped_events"),
                mock_total_requests=drained.get("total_requests"),
            )
        else:
            drain_state = build_drain_state(
                window_telemetry=report.get("gateway"),
                post_drain_telemetry=report.get("post_drain_gateway"),
                progress=progress,
                mock_stats=drained,
                reservations_after=reservations_after,
                backend_drain_timed_out=backend_drain_timed_out,
                mock_dropped_timings=drained.get("dropped_timings"),
                mock_dropped_events=drained.get("dropped_events"),
                mock_total_requests=drained.get("total_requests"),
            )
        upstream_evidence = drained.get("events")
        report["audit"] = reconcile(
            rows,
            logs,
            samples,
            owners,
            prior,
            await snapshot_counters(db, bucketed=True),
            args,
            upstream=upstream_evidence,
            drain_state=drain_state,
            require_drain_evidence=True,
        )
        report["reservations"] = reservations_after
        report["relations"] = [
            dict(r)
            for r in await db.fetch("""SELECT relname,n_live_tup,n_dead_tup,
            autovacuum_count,autoanalyze_count,pg_table_size(relid) heap_bytes,pg_indexes_size(relid) index_bytes
            FROM pg_stat_user_tables WHERE relname IN ('api_logs','user_daily_cost','api_key_daily_cost','spend_counters','spend_reservations')""")
        ]
        report["rates"] = _compute_throughput_rates(
            db_stats=report["db"],
            seconds=seconds,
            logs_count=len(logs),
            progress=progress,
            samples=samples,
            request_probe=args.request_probe,
        )
        if report["rates"].get("steady_timeline_missing_reasons"):
            report.setdefault("worker_validation_errors", []).extend(
                report["rates"]["steady_timeline_missing_reasons"]
            )
            report["worker_validation_errors"] = list(
                dict.fromkeys(report["worker_validation_errors"])
            )
        report["db"]["wal_per_success"] = (
            report["db"]["wal"] / report["load"]["ok"] if report["load"]["ok"] else None
        )
        report["accounted"] = (
            False
            if report.get("drain_error") or report.get("worker_validation_errors")
            else report["audit"]["accounted"]
        )
        report["complete"] = (
            not report.get("drain_error")
            and not report.get("worker_validation_errors")
            and report["accounted"] is True
            and args.request_probe != "no-log"
            and report["load"]["ok"] == report["load"]["scheduled"]
            and report["load"]["ok"] == report["audit"]["rows"]
            and report["load"]["added_ms"]["n"] == report["load"]["ok"]
        )
    # Keep raw run JSON compact (strip large series arrays already written to timeline.ndjson).
    disk_report = {
        k: v
        for k, v in report.items()
        if k
        not in (
            "rss_series_by_worker",
            "queue_series_by_worker",
            "synchronized_rss_snapshots",
            "synchronized_queue_snapshots",
        )
    }
    (args.output / f"{prefix}.json").write_text(json.dumps(disk_report, indent=1))
    print(
        prefix,
        report["load"]["outcomes"],
        report["load"]["e2e_ms"],
        report.get("audit", ""),
        flush=True,
    )
    return report


async def run(args, tmp):
    """Measure the direct baseline and gateway trials with isolated resources."""
    engine_bin = getattr(args, "engine_bin", None)
    engine_info = None
    if (
        engine_bin is not None
        or os.environ.get("BENCH_ENGINE_BIN")
        or getattr(args, "_capture_engine_info", False)
    ):
        engine_info = resolve_go_engine(
            tmp,
            engine_bin=engine_bin,
            allow_stale=bool(getattr(args, "allow_stale_engine", False)),
        )
        engine = engine_info.binary_path
    else:
        engine = base.compile_go_engine(tmp)
    args._engine_info = engine_info
    mock_proc, mock = base._start_mock(engine, tmp, args)
    try:
        # Set affinity on all Go threads (the runtime creates them at startup).
        if (
            getattr(args, "mock_cpu", None)
            and not getattr(args, "shared_cpus", False)
            and platform.system() == "Linux"
        ):
            subprocess.run(
                ["taskset", "-apc", args.mock_cpu, str(mock_proc.pid)],
                check=True,
                stdout=subprocess.DEVNULL,
            )
        rate = max(args.direct_rate, math.ceil(max(args.rates) * 1.25))
        await trial(args, engine, mock, rate, min(args.warm, args.direct_seconds), "preheat")
        direct = await trial(
            args, engine, mock, rate, min(args.seconds, args.direct_seconds), "direct"
        )
        args._direct_report = direct
        load = direct["load"]
        if (
            load["ok"] != load["scheduled"]
            or load["sent_rps"] < rate * 0.995
            or load["scheduler_ms"]["p99"] > 5
        ):
            raise RuntimeError("insufficient direct headroom")
        if args.cases:
            await _gateway_trials(args, tmp, engine, mock, faults=True)
        await _gateway_trials(args, tmp, engine, mock, faults=False)
    finally:
        base._terminate(mock_proc)


async def _gateway_trials(args, tmp, engine, mock, *, faults):
    # A separate disposable database keeps the fault-only timeout, model
    # catalog, quota edits and request history out of the measured workload.
    with private_db(args) as name:
        handle = getattr(args, "_db_handle", None)
        args.db = name
        args.keys = tmp / "synthetic"
        api, jwt = secrets.token_hex(32), secrets.token_hex(32)
        seed_kwargs = (
            {
                "db_host": handle.host,
                "db_port": handle.port,
                "db_user": handle.user,
                "db_password": handle.password,
            }
            if handle is not None
            else {}
        )
        await base._seed_db(
            db_name=name,
            mock_url=mock,
            num_accounts=args.accounts,
            api_key_secret=api,
            jwt_secret=jwt,
            keys_path=args.keys,
            price_per_million="1",
            fault_models=faults,
            stream_usage=bool(args.frames),
            single_project=args.single_project,
            secondary_mock_url=getattr(args, "_mock_secondary_url", None),
            **seed_kwargs,
        )
        if handle is not None:
            db, mon = await connect(name, handle), await connect("postgres", handle)
        else:
            db, mon = await connect(name), await connect("postgres")
        try:
            await mon.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
            await db.execute("UPDATE spend_accounting SET mode=$1 WHERE id", args.mode)
            settings = dict(
                await db.fetch(
                    "SELECT name,setting FROM pg_settings WHERE name=ANY($1)",
                    [
                        "fsync",
                        "full_page_writes",
                        "synchronous_commit",
                        "server_version",
                        "shared_buffers",
                        "max_connections",
                    ],
                )
            )
            if any(
                settings[k] != "on" for k in ("fsync", "full_page_writes", "synchronous_commit")
            ):
                raise RuntimeError("durability disabled")
            owners = await db.fetch("SELECT user_id,id,project_id FROM api_keys ORDER BY id")
            if len(owners) != args.accounts:
                raise RuntimeError("seed mismatch")
            if args.prefill and not faults:
                await db.execute(
                    """INSERT INTO api_logs (request_id,model_id,provider,user_id,status_code,cost_usd,prompt_tokens,completion_tokens)
                    SELECT 'synthetic-'||i,'bench-chat','mock','user-'||(i%1000),200,0.000017,16,1
                    FROM generate_series(1,$1::int) i""",
                    args.prefill,
                )
                await db.execute("ANALYZE api_logs")
            worker_count = 1 if faults else max(1, int(getattr(args, "workers", 1)))
            use_cluster = (not faults) and (
                worker_count > 1 or getattr(args, "topology", "single") == "ports"
            )
            if use_cluster:
                gw_cpus = _parse_cpu_csv(getattr(args, "gateway_cpu", None))
                with ResourceScope() as scope:
                    cluster = WorkerCluster.start(
                        tmpdir=tmp,
                        db_name=name,
                        api_key_secret=api,
                        jwt_secret=jwt,
                        gw_args=args,
                        worker_count=worker_count,
                        gw_cpus=gw_cpus,
                        shared_cpus=bool(getattr(args, "shared_cpus", False)),
                        expected_accounting_mode=args.mode,
                        config_version=getattr(args, "config_version", "v1"),
                        scope=scope,
                        **seed_kwargs,
                    )
                    w0 = cluster.workers[0]
                    args.pid = w0.pid
                    runtime = w0.runtime
                    (args.output / "config.json").write_text(
                        json.dumps(
                            dict(
                                settings=settings,
                                runtime=runtime,
                                workers_roster=cluster.expected_roster(),
                                **{
                                    k: (str(v) if isinstance(v, Path) else v)
                                    for k, v in vars(args).items()
                                    if k not in {"keys", "output", "pid", "db", "block"}
                                    and not k.startswith("_")
                                },
                            ),
                            indent=1,
                        )
                    )
                    run_reports = []
                    warmup_idle_rss_mb = None
                    repeats = int(getattr(args, "repeats", 1))
                    for i, rate in enumerate(args.rates):
                        for rep in range(repeats):
                            sfx = f"{i}" if repeats == 1 else f"{i}_r{rep + 1}"
                            warm_res = await trial(
                                args,
                                engine,
                                mock,
                                rate,
                                args.warm,
                                f"warm{sfx}",
                                None,
                                db,
                                mon,
                                owners,
                                cluster=cluster,
                            )
                            if warm_res.get("drain_error") or (
                                (warm_res.get("audit") or {}).get("issues") or {}
                            ).get("drain_timeout"):
                                raise RuntimeError(
                                    f"warmup warm{sfx} failed to drain cleanly (see warm{sfx}.json)"
                                )
                            if warmup_idle_rss_mb is None:
                                idle_map = await asyncio.to_thread(cluster.sample_idle_rss_all)
                                args._warmup_idle_rss_by_worker = idle_map
                                valid_idles = [
                                    v for v in idle_map.values() if isinstance(v, (int, float))
                                ]
                                warmup_idle_rss_mb = (
                                    round(sum(valid_idles), 2)
                                    if len(valid_idles) == len(cluster.workers)
                                    else None
                                )
                            res = await trial(
                                args,
                                engine,
                                mock,
                                rate,
                                args.seconds,
                                f"run{sfx}",
                                None,
                                db,
                                mon,
                                owners,
                                cluster=cluster,
                            )
                            run_reports.append((f"rps{rate}-r{rep + 1}", rep + 1, res))
                    args._run_meta = {
                        "settings": settings,
                        "runtime": runtime,
                        "workers_roster": cluster.expected_roster(),
                        "warmup_idle_rss_mb": warmup_idle_rss_mb,
                        "worker_pid": w0.pid,
                        "run_reports": run_reports,
                        "sampled_device": getattr(args, "sampled_device", None),
                        "io_available": bool(
                            getattr(args, "block", None) is not None and args.block.is_file()
                        ),
                        "database_info": handle.to_sanitized_dict() if handle is not None else None,
                    }
                    (args.output / "auth-plan.json").write_text(
                        json.dumps(
                            await (
                                inspect_auth(name, db, handle)
                                if handle is not None
                                else inspect_auth(name, db)
                            ),
                            indent=1,
                        )
                    )
            else:
                gw_proc, gw, runtime = base._start_gateway(tmp, name, api, jwt, args, **seed_kwargs)
                try:
                    args.pid = gw_proc.pid
                    if (
                        getattr(args, "gateway_cpu", None)
                        and not getattr(args, "shared_cpus", False)
                        and platform.system() == "Linux"
                    ):
                        subprocess.run(
                            ["taskset", "-apc", args.gateway_cpu, str(args.pid)],
                            check=True,
                            stdout=subprocess.DEVNULL,
                        )
                    if faults:
                        from benchmark.throughput.cases import exercise

                        cases = await exercise(
                            db,
                            gw,
                            mock,
                            args.keys.read_text().splitlines(),
                            list(owners),
                            gw_proc,
                            get,
                            counters,
                        )
                        (args.output / "cases.json").write_text(json.dumps(cases, indent=1))
                        return
                    (args.output / "config.json").write_text(
                        json.dumps(
                            dict(
                                settings=settings,
                                runtime=runtime,
                                **{
                                    k: (str(v) if isinstance(v, Path) else v)
                                    for k, v in vars(args).items()
                                    if k not in {"keys", "output", "pid", "db", "block"}
                                    and not k.startswith("_")
                                },
                            ),
                            indent=1,
                        )
                    )
                    run_reports = []
                    warmup_idle_rss_mb = None
                    repeats = int(getattr(args, "repeats", 1))
                    for i, rate in enumerate(args.rates):
                        for rep in range(repeats):
                            sfx = f"{i}" if repeats == 1 else f"{i}_r{rep + 1}"
                            warm_res = await trial(
                                args,
                                engine,
                                mock,
                                rate,
                                args.warm,
                                f"warm{sfx}",
                                gw,
                                db,
                                mon,
                                owners,
                            )
                            if warm_res.get("drain_error") or (
                                (warm_res.get("audit") or {}).get("issues") or {}
                            ).get("drain_timeout"):
                                raise RuntimeError(
                                    f"warmup warm{sfx} failed to drain cleanly (see warm{sfx}.json)"
                                )
                            if warmup_idle_rss_mb is None:
                                warmup_idle_rss_mb = sample_idle_rss_mb(args.pid)
                            res = await trial(
                                args,
                                engine,
                                mock,
                                rate,
                                args.seconds,
                                f"run{sfx}",
                                gw,
                                db,
                                mon,
                                owners,
                            )
                            run_reports.append((f"rps{rate}-r{rep + 1}", rep + 1, res))
                    args._run_meta = {
                        "settings": settings,
                        "runtime": runtime,
                        "warmup_idle_rss_mb": warmup_idle_rss_mb,
                        "worker_pid": args.pid,
                        "run_reports": run_reports,
                        "sampled_device": getattr(args, "sampled_device", None),
                        "io_available": bool(
                            getattr(args, "block", None) is not None and args.block.is_file()
                        ),
                        "database_info": handle.to_sanitized_dict() if handle is not None else None,
                    }
                    (args.output / "auth-plan.json").write_text(
                        json.dumps(
                            await (
                                inspect_auth(name, db, handle)
                                if handle is not None
                                else inspect_auth(name, db)
                            ),
                            indent=1,
                        )
                    )
                finally:
                    base._terminate(gw_proc)
        finally:
            await db.close()
            await mon.close()


def run_from_spec(spec: RunSpec, allocation: CpuAllocation) -> dict[str, Any]:
    """Execute a validated throughput ``RunSpec`` and emit the unified versioned report bundle."""
    exp, dep, traf, data, obs = (
        spec.experiment,
        spec.deployment,
        spec.traffic,
        spec.data,
        spec.observability,
    )
    if obs.output_dir is None:
        raise ValueError("throughput run_from_spec requires observability.output_dir")
    if data.db_name is not None:
        validate_db_name(data.db_name)
    if obs.output_dir.exists() and (obs.output_dir.is_file() or any(obs.output_dir.iterdir())):
        raise ConfigError(
            f"output directory already exists and must not be reused: {obs.output_dir}"
        )
    obs.output_dir.mkdir(parents=True, exist_ok=True)

    gw_cpus = allocation.active_roles.get("gateway", ())
    mock_cpus = allocation.active_roles.get("mock", ())
    load_cpus = allocation.active_roles.get("load", ())
    pg_cpus = allocation.active_roles.get("postgres", ())

    args = argparse.Namespace(
        rates=list(traf.rates),
        block=data.block_device,
        output=obs.output_dir,
        mode=data.accounting_mode,
        request_probe=obs.request_probe or "detail",
        disk=data.db_mode == "private-disk",
        db_name=data.db_name,
        prefill=data.prefill_rows,
        analytics=data.analytics,
        single_project=data.single_project,
        cases=data.cases,
        direct_rate=traf.direct_rate,
        direct_seconds=traf.direct_seconds,
        store_full_content=data.store_full_content,
        size=traf.prompt_bytes,
        warm=int(exp.warm_sec),
        seconds=int(exp.duration_sec),
        repeats=exp.repeats,
        accounts=data.accounts,
        request_pool=dep.request_pool,
        workers=dep.workers,
        topology=dep.topology,
        config_version=spec.routing.config_version,
        sample_interval_sec=obs.sample_interval_sec,
        limit=traf.in_flight_limit,
        slo_ms=traf.slo_ms,
        frames=traf.frames,
        gateway_cpu=",".join(str(c) for c in gw_cpus),
        mock_cpu=",".join(str(c) for c in mock_cpus),
        load_cpu=",".join(str(c) for c in load_cpus),
        pg_cpu=",".join(str(c) for c in pg_cpus),
        shared_cpus=allocation.shared,
        loop=dep.loop,
        http=dep.http,
        disable_gc=dep.disable_gc,
        ttft_ms=traf.ttft_ms,
        frame_interval_ms=traf.frame_interval_ms,
        protocol=traf.protocol,
        input_profile=traf.input_profile,
        engine_bin=dep.engine_bin,
        allow_stale_engine=dep.allow_stale_engine,
        _capture_engine_info=True,
    )
    nofile = base.raise_nofile_limit(dep.nofile_target)
    os.environ["GOMAXPROCS"] = str(max(2, len(load_cpus) or 2))
    os.environ["NO_PROXY"] = "127.0.0.1"
    with tempfile.TemporaryDirectory(prefix="hi-req-bench-") as path:
        tmp_dir = Path(path)
        direct_proto = direct_calibration_protocol(traf.protocol)
        if traf.input_profile != "custom":
            gw_tmpl = tmp_dir / f"payload_{traf.protocol}_{traf.input_profile}.json"
            input_profile_metrics = write_payload_template(
                gw_tmpl,
                protocol=traf.protocol,
                model=base.BENCH_MODEL_ID,
                input_profile=traf.input_profile,
                stream=traf.frames > 0,
                frames=traf.frames,
                prompt_bytes=traf.prompt_bytes,
            ).to_dict()
            direct_tmpl = tmp_dir / f"payload_direct_{direct_proto}_{traf.input_profile}.json"
            write_payload_template(
                direct_tmpl,
                protocol=direct_proto,
                model=base.BENCH_UPSTREAM_MODEL,
                input_profile=traf.input_profile,
                stream=traf.frames > 0,
                frames=traf.frames,
                prompt_bytes=traf.prompt_bytes,
            )
            args._gw_payload_template = gw_tmpl
            args._direct_payload_template = direct_tmpl
        else:
            input_profile_metrics = measure_input_profile(
                "custom",
                protocol=traf.protocol,
                model=base.BENCH_MODEL_ID,
                stream=traf.frames > 0,
                frames=traf.frames,
                prompt_bytes=traf.prompt_bytes,
            ).to_dict()
            args._gw_payload_template = None
            args._direct_payload_template = None
        asyncio.run(run(args, tmp_dir))

    meta = getattr(args, "_run_meta", {})
    engine_info = getattr(args, "_engine_info", None)
    assert engine_info is not None
    warmup_idle_rss_mb = meta.get("warmup_idle_rss_mb")
    worker_pid = meta.get("worker_pid")
    workers_roster = meta.get("workers_roster")
    unified_trials = []
    timelines = {}
    for trial_id, rep_idx, rep_data in meta.get("run_reports", []):
        unified_trials.append(
            build_throughput_trial_record(
                trial_id=trial_id,
                repeat_index=rep_idx,
                raw_report=rep_data,
                warmup_idle_rss_mb=warmup_idle_rss_mb,
                worker_pid=worker_pid,
                request_probe=args.request_probe,
                frames=args.frames,
                window_tolerance_pct=exp.window_tolerance_pct,
                check_mode=exp.check_mode,
                expected_workers=workers_roster,
                expected_accounting_mode=data.accounting_mode,
                expected_config_version=spec.routing.config_version,
            )
        )
        t_rows = [{"stage": "rss", **pt} for pt in (rep_data.get("rss_timeline") or [])]
        t_rows.extend({"stage": "probe", **pt} for pt in (rep_data.get("timeline") or []))
        timelines[trial_id] = t_rows

    obs_req_avgs = [
        float(t["short"]["request_bytes_avg"])
        for t in unified_trials
        if isinstance((t.get("short") or {}).get("request_bytes_avg"), (int, float))
        and float(t["short"]["request_bytes_avg"]) > 0
    ]
    obs_req_maxes = [
        int(t["short"]["request_bytes_max"])
        for t in unified_trials
        if isinstance((t.get("short") or {}).get("request_bytes_max"), int)
        and int(t["short"]["request_bytes_max"]) > 0
    ]
    if obs_req_avgs:
        input_profile_metrics = {
            **input_profile_metrics,
            "observed_request_bytes_avg": round(sum(obs_req_avgs) / len(obs_req_avgs), 3),
            "observed_request_bytes_max": max(obs_req_maxes) if obs_req_maxes else None,
        }

    direct_rep = getattr(args, "_direct_report", None)
    db_info_raw = meta.get("database_info") if isinstance(meta.get("database_info"), dict) else None
    manifest_db = (
        {
            **db_info_raw,
            "durability": meta.get("settings") or db_info_raw.get("durability") or {},
            "sampled_device": meta.get("sampled_device", db_info_raw.get("sampled_device")),
            "io_available": meta.get("io_available", db_info_raw.get("io_available", False)),
        }
        if db_info_raw is not None
        else {
            "mode": data.db_mode,
            "db_name": getattr(args, "db", None),
            "private_container": False,
            "durability": meta.get("settings") or {},
            "sampled_device": meta.get("sampled_device"),
            "io_available": meta.get("io_available", False),
            "volume_info": {"backing": "unknown"},
        }
    )
    manifest = build_manifest(
        spec=spec,
        allocation=allocation,
        engine=engine_info,
        database=manifest_db,
        runtime={
            **dict(meta.get("runtime") or {}),
            "protocol": traf.protocol,
            "direct_calibration_protocol": direct_proto,
            "input_profile_metrics": input_profile_metrics,
        },
        calibration=direct_rep.get("load") if isinstance(direct_rep, dict) else None,
        workers_roster=workers_roster,
        rlimit_nofile=nofile,
    )
    return write_run_bundle(
        obs.output_dir,
        manifest,
        unified_trials,
        timelines=timelines,
        allow_existing=True,
    )


def _validate_legacy_output_dirs(output_dir: Path, report_dir: Path | None) -> bool:
    """Validate legacy ``--output`` and ``--report-dir`` upfront; return True if they share one dir."""
    if output_dir.exists():
        raise ConfigError(f"output directory already exists and must not be reused: {output_dir}")
    if report_dir is None:
        return False
    out_res = output_dir.resolve()
    rep_res = report_dir.resolve()
    if out_res == rep_res:
        return True
    if rep_res in out_res.parents or out_res in rep_res.parents:
        raise ConfigError(
            "--output and --report-dir must be either the same directory or non-overlapping paths"
        )
    if report_dir.exists() and (report_dir.is_file() or any(report_dir.iterdir())):
        raise ConfigError(f"report directory already exists and must not be reused: {report_dir}")
    return False


def main():
    """Validate the workload and CPU placement before starting any services."""
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--rates",
        type=lambda x: list(map(int, x.split(","))),
        default="10,25,50,100,200,500,1000,2000",
    )
    p.add_argument("--cpus", required=False, default=None)
    p.add_argument("--cpu-plan", type=Path, default=None)
    p.add_argument("--block", type=Path, required=True, help="host device /sys/block/.../stat")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--mode", choices=["local", "shared"], default="local")
    p.add_argument("--request-probe", choices=["detail", "light", "no-log"], default="detail")
    p.add_argument("--disk", action="store_true")
    p.add_argument("--prefill", type=int, choices=[0, 1000000, 10000000], default=0)
    p.add_argument(
        "--analytics", action="store_true", help="run a provider spend aggregation once per second"
    )
    p.add_argument("--single-project", action="store_true")
    p.add_argument(
        "--cases",
        action="store_true",
        help="exercise synthetic failures, graceful stop and restart",
    )
    p.add_argument("--direct-rate", type=int, default=2500)
    p.add_argument("--direct-seconds", type=int, default=60)
    p.add_argument("--store-full-content", action="store_true")
    p.add_argument("--engine-bin", type=Path, default=None)
    p.add_argument("--allow-stale-engine", action="store_true")
    p.add_argument("--report-dir", type=Path, default=None)
    for name, value in [
        ("size", 1024),
        ("warm", 15),
        ("seconds", 60),
        ("accounts", 1024),
        ("request-pool", 4),
        ("limit", 1024),
        ("slo-ms", 250),
        ("frames", 0),
    ]:
        p.add_argument("--" + name, type=int, default=value)
    args = p.parse_args()
    if bool(args.cpus) == bool(args.cpu_plan):
        p.error("pass exactly one of --cpus or --cpu-plan")
    if args.prefill == 10000000 and not args.disk:
        p.error("10M rows require disk mode")
    if args.cases and (args.accounts < 24 or args.single_project or args.request_probe != "detail"):
        p.error("--cases requires >=24 independent accounts with detailed tracing")
    if (
        min(args.direct_seconds, args.direct_rate, args.limit, args.slo_ms) < 1
        or args.request_pool < 2
    ):
        p.error("numeric bounds must be positive, pool must fit two connections")
    if not args.block.is_file():
        p.error("pass a readable block device stat file")
    if min(args.warm, args.seconds, args.accounts, *args.rates) < 1:
        p.error("use positive durations, rates and account count")

    if args.cpu_plan is not None:
        plan = load_cpu_plan(args.cpu_plan)
    else:
        plan = cpu_plan_from_legacy_seven(args.cpus)
    resolved_engine_bin = (
        args.engine_bin.expanduser().resolve() if args.engine_bin is not None else None
    )
    args.engine_bin = resolved_engine_bin
    try:
        share_report_dir = _validate_legacy_output_dirs(args.output, args.report_dir)
        spec = RunSpec(
            experiment=ExperimentSpec(
                scenario="throughput",
                warm_sec=float(args.warm),
                duration_sec=float(args.seconds),
            ),
            deployment=DeploymentSpec(
                workers=1,
                topology="single",
                cpu_plan=plan,
                request_pool=args.request_pool,
                engine_bin=resolved_engine_bin,
                allow_stale_engine=args.allow_stale_engine,
            ),
            traffic=TrafficSpec(
                rates=tuple(args.rates),
                in_flight_limit=args.limit,
                prompt_bytes=args.size,
                frames=args.frames,
                ttft_ms=10.0,
                frame_interval_ms=0.0,
                slo_ms=args.slo_ms,
                direct_rate=args.direct_rate,
                direct_seconds=args.direct_seconds,
            ),
            data=DataSpec(
                db_mode="private-disk" if args.disk else "private-tmpfs",
                block_device=args.block,
                prefill_rows=args.prefill,
                store_full_content=args.store_full_content,
                accounting_mode=args.mode,
                accounts=args.accounts,
                single_project=args.single_project,
                analytics=args.analytics,
                cases=args.cases,
                price_per_million="1",
            ),
            routing=RoutingSpec(router="fixed"),
            observability=ObservabilitySpec(
                request_probe=args.request_probe,
                output_dir=args.report_dir or args.output,
            ),
        )
        allocation = validate_run_spec(spec, allow_existing_output=False)
    except ConfigError as exc:
        p.error(str(exc))
    args.gateway_cpu = ",".join(str(c) for c in allocation.active_roles["gateway"])
    args.mock_cpu = ",".join(str(c) for c in allocation.active_roles["mock"])
    args.load_cpu = ",".join(str(c) for c in allocation.active_roles["load"])
    args.pg_cpu = ",".join(str(c) for c in allocation.active_roles["postgres"])
    args.shared_cpus = allocation.shared
    args.loop, args.http, args.disable_gc = "uvloop", "httptools", False
    args.ttft_ms, args.frame_interval_ms = 10, 0
    args._capture_engine_info = args.report_dir is not None
    args.output.mkdir(parents=True)
    nofile = base.raise_nofile_limit()
    os.environ["GOMAXPROCS"] = "2"
    os.environ["NO_PROXY"] = "127.0.0.1"
    with tempfile.TemporaryDirectory() as path:
        asyncio.run(run(args, Path(path)))

    if args.report_dir is not None:
        meta = getattr(args, "_run_meta", {})
        engine_info = getattr(args, "_engine_info", None)
        assert engine_info is not None
        unified_trials = []
        timelines: dict[str, list[dict[str, Any]]] = {}
        for tid, rep_idx, rep_data in meta.get("run_reports", []):
            unified_trials.append(
                build_throughput_trial_record(
                    trial_id=tid,
                    repeat_index=rep_idx,
                    raw_report=rep_data,
                    warmup_idle_rss_mb=meta.get("warmup_idle_rss_mb"),
                    worker_pid=meta.get("worker_pid"),
                    request_probe=args.request_probe,
                    frames=args.frames,
                    window_tolerance_pct=spec.experiment.window_tolerance_pct,
                )
            )
            t_rows = [{"stage": "rss", **pt} for pt in (rep_data.get("rss_timeline") or [])]
            t_rows.extend({"stage": "probe", **pt} for pt in (rep_data.get("timeline") or []))
            timelines[tid] = t_rows
        direct_rep = getattr(args, "_direct_report", None)
        db_info_raw = (
            meta.get("database_info") if isinstance(meta.get("database_info"), dict) else None
        )
        manifest_db = (
            {
                **db_info_raw,
                "durability": meta.get("settings") or db_info_raw.get("durability") or {},
                "sampled_device": meta.get("sampled_device", db_info_raw.get("sampled_device")),
                "io_available": meta.get("io_available", db_info_raw.get("io_available", False)),
            }
            if db_info_raw is not None
            else {
                "mode": "private-disk" if args.disk else "private-tmpfs",
                "db_name": getattr(args, "db", None),
                "private_container": False,
                "durability": meta.get("settings") or {},
                "sampled_device": meta.get("sampled_device"),
                "io_available": meta.get("io_available", False),
                "volume_info": {"backing": "unknown"},
            }
        )
        manifest = build_manifest(
            spec=spec,
            allocation=allocation,
            engine=engine_info,
            database=manifest_db,
            runtime=meta.get("runtime") or {},
            calibration=direct_rep.get("load") if isinstance(direct_rep, dict) else None,
            rlimit_nofile=nofile,
        )
        write_run_bundle(
            args.report_dir,
            manifest,
            unified_trials,
            timelines=timelines,
            allow_existing=share_report_dir,
        )


if __name__ == "__main__":
    main()
