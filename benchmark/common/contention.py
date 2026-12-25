"""Multi-worker shared-state contention, overlap proof, and slot-release verification suite.

Exercises real multi-process gateway clusters (``topology="ports"``) against an isolated
PostgreSQL database and loopback Go mock upstream to verify:

1. Every worker PID reports the configured accounting mode (``shared`` or ``local``).
2. Under ``shared`` accounting, global budget/quota reservations (user daily quota,
   project daily budget, key daily budget) enforce limits across distinct worker PIDs
   with mathematically verified simultaneous overlap at the Mock upstream, zero oversell,
   zero leaked reservations, and post-release re-admission on every PID.
3. Under ``local`` accounting, limits are explicitly reported as ``process_local`` rather
   than misrepresented as global guarantees.
4. User-level and project-level concurrency limits (``UserConcurrencyLimiter``) are
   separately isolated so neither masks the other, explicitly reported as ``process_local``
   (matching ``serving/servers/concurrency.py``), and verified to release cleanly after
   completion and after mid-stream client disconnect so the exact same account can
   re-acquire a slot on the exact same worker PID.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiohttp
import asyncpg

from benchmark.common import harness
from benchmark.common.cluster import (
    ResourceScope,
    WorkerCluster,
    apply_cpu_affinity,
    resolve_go_engine,
    validate_worker_snapshots,
)
from benchmark.common.config import (
    ConfigError,
    auto_shared_cpu_plan,
    load_cpu_plan,
    validate_cpu_plan,
)
from benchmark.common.database import managed_database
from benchmark.common.reconcile import snapshot_counters

if TYPE_CHECKING:
    from collections.abc import Sequence


def compute_interval_overlap(
    events: Sequence[Mapping[str, Any]],
    request_worker_map: Mapping[str, tuple[str, int]],
) -> dict[str, Any]:
    """Compute exact sweep-line overlap count and simultaneous distinct-PID overlap from Mock events.

    Each Mock event spans ``[received_unix_us, received_unix_us + max(1, end_us)]`` on one
    host monotonic/wall clock inside the single Mock process. A positive simultaneous
    overlap across ``>= 2`` distinct worker PIDs proves that requests admitted on different
    processes overlapped in-flight rather than executing serially or pinning to one PID.
    """
    sweep: list[tuple[int, int, str, int | None]] = []
    admitted_by_worker: Counter[str] = Counter()
    admitted_pids: set[int] = set()
    event_count = 0

    for ev in events:
        if not isinstance(ev, Mapping):
            continue
        bid = str(ev.get("bench_id") or "")
        if not bid or bid not in request_worker_map:
            continue
        start_us = ev.get("received_unix_us")
        dur_us = ev.get("end_us")
        if not isinstance(start_us, int) or isinstance(start_us, bool):
            continue
        end_us = start_us + max(1, int(dur_us) if isinstance(dur_us, (int, float)) else 1)
        wid, pid = request_worker_map[bid]
        event_count += 1
        admitted_by_worker[wid] += 1
        admitted_pids.add(pid)
        # Process departures (-1) before arrivals (+1) at the same timestamp so touching
        # sequential intervals are NOT counted as overlapping.
        sweep.append((start_us, 1, wid, pid))
        sweep.append((end_us, -1, wid, pid))

    sweep.sort(key=lambda item: (item[0], item[1]))
    cur_count = 0
    cur_pid_counts: Counter[int] = Counter()
    max_overlap = 0
    max_distinct_pids = 0

    for _ts, delta, _wid, pid in sweep:
        cur_count += delta
        if pid is not None:
            cur_pid_counts[pid] += delta
            if cur_pid_counts[pid] <= 0:
                cur_pid_counts.pop(pid, None)
        if cur_count > max_overlap:
            max_overlap = cur_count
        if len(cur_pid_counts) > max_distinct_pids:
            max_distinct_pids = len(cur_pid_counts)

    return {
        "matched_events": event_count,
        "max_overlap_count": max_overlap,
        "max_overlap_distinct_pids": max_distinct_pids,
        "admitted_distinct_pids": sorted(admitted_pids),
        "admitted_by_worker": dict(sorted(admitted_by_worker.items())),
    }


def evaluate_shared_budget_case(
    *,
    name: str,
    accounting_mode: str,
    expected_global_cap: int,
    limit_micro_usd: int,
    replies: Sequence[Mapping[str, Any]],
    overlap: Mapping[str, Any],
    spent_delta_micro_usd: int,
    reservations_after: int,
    reacquire_results: Sequence[Mapping[str, Any]],
    worker_count: int,
) -> dict[str, Any]:
    """Evaluate a multi-worker user/project/key budget contention scenario."""
    status_counts = Counter(int(r.get("status", 0)) for r in replies)
    admitted = status_counts.get(200, 0)
    rejected_429 = status_counts.get(429, 0)
    other_errors = sum(c for code, c in status_counts.items() if code not in (200, 429))
    issues: dict[str, Any] = {}

    if other_errors > 0:
        issues["unexpected_http_status"] = {
            str(k): v for k, v in sorted(status_counts.items()) if k not in (200, 429)
        }
    if reservations_after != 0:
        issues["leaked_reservations"] = reservations_after
    reacquire_ok = bool(reacquire_results) and all(
        int(r.get("status", 0)) == 200 for r in reacquire_results
    )
    if not reacquire_ok:
        issues["post_release_reacquire_failed"] = list(reacquire_results)

    if accounting_mode == "shared":
        scope = "global_shared_reservation"
        if admitted > expected_global_cap:
            issues["budget_oversell_admissions"] = {
                "admitted": admitted,
                "expected_max": expected_global_cap,
            }
        if admitted != expected_global_cap:
            issues["unexpected_admitted_count"] = {
                "admitted": admitted,
                "expected": expected_global_cap,
            }
        if rejected_429 != len(replies) - admitted:
            issues["unexpected_rejection_count"] = {
                "rejected_429": rejected_429,
                "expected": len(replies) - admitted,
            }
        if spent_delta_micro_usd > limit_micro_usd:
            issues["spent_exceeds_limit_micro_usd"] = {
                "spent": spent_delta_micro_usd,
                "limit": limit_micro_usd,
            }
        if worker_count >= 2 and expected_global_cap >= 2:
            if int(overlap.get("max_overlap_count", 0)) < 2:
                issues["insufficient_in_flight_overlap"] = dict(overlap)
            if int(overlap.get("max_overlap_distinct_pids", 0)) < 2:
                issues["no_cross_pid_overlap"] = dict(overlap)
    else:
        # Local accounting enforces per-process reservations only; never claim global guarantee.
        scope = "process_local"
        if admitted <= 0:
            issues["zero_admissions"] = 0

    return {
        "case": name,
        "accounting_mode": accounting_mode,
        "enforcement_scope": scope,
        "expected_global_cap": expected_global_cap if accounting_mode == "shared" else None,
        "limit_micro_usd": limit_micro_usd,
        "total_sent": len(replies),
        "admitted": admitted,
        "rejected_429": rejected_429,
        "status_counts": {str(k): v for k, v in sorted(status_counts.items())},
        "overlap": dict(overlap),
        "spent_delta_micro_usd": spent_delta_micro_usd,
        "reservations_after": reservations_after,
        "reacquire_all_ok": reacquire_ok,
        "reacquire_results": list(reacquire_results),
        "passed": len(issues) == 0,
        "issues": issues,
    }


def evaluate_process_local_concurrency_case(
    *,
    name: str,
    dimension: str,
    per_worker_cap: int,
    replies: Sequence[Mapping[str, Any]],
    overlap: Mapping[str, Any],
    reservations_after: int,
    reacquire_results: Sequence[Mapping[str, Any]],
    expected_worker_ids: Sequence[str],
) -> dict[str, Any]:
    """Evaluate a process-local user or project concurrency cap across W worker PIDs."""
    admitted_per_worker: dict[str, int] = dict.fromkeys(expected_worker_ids, 0)
    rejected_per_worker: dict[str, int] = dict.fromkeys(expected_worker_ids, 0)
    other_errors = 0

    for r in replies:
        wid = str(r.get("worker_id", ""))
        status = int(r.get("status", 0))
        if status == 200:
            admitted_per_worker[wid] = admitted_per_worker.get(wid, 0) + 1
        elif status == 429:
            rejected_per_worker[wid] = rejected_per_worker.get(wid, 0) + 1
        else:
            other_errors += 1

    issues: dict[str, Any] = {}
    if other_errors > 0:
        issues["unexpected_http_errors"] = other_errors
    for wid in expected_worker_ids:
        if admitted_per_worker[wid] > per_worker_cap:
            issues[f"concurrency_cap_exceeded:{wid}"] = {
                "admitted": admitted_per_worker[wid],
                "cap": per_worker_cap,
            }
        elif admitted_per_worker[wid] != per_worker_cap:
            issues[f"unexpected_admitted:{wid}"] = {
                "admitted": admitted_per_worker[wid],
                "expected": per_worker_cap,
            }
        if rejected_per_worker[wid] < 1:
            issues[f"missing_429_rejection:{wid}"] = rejected_per_worker[wid]
    if len(expected_worker_ids) >= 2 and int(overlap.get("max_overlap_distinct_pids", 0)) < 2:
        issues["no_cross_pid_overlap"] = dict(overlap)
    if reservations_after != 0:
        issues["leaked_reservations"] = reservations_after
    reacquire_ok = bool(reacquire_results) and all(
        int(r.get("status", 0)) == 200 for r in reacquire_results
    )
    if not reacquire_ok:
        issues["post_release_reacquire_failed"] = list(reacquire_results)

    return {
        "case": name,
        "dimension": dimension,
        "enforcement_scope": "process_local",
        "per_worker_cap": per_worker_cap,
        "admitted_per_worker": admitted_per_worker,
        "rejected_429_per_worker": rejected_per_worker,
        "overlap": dict(overlap),
        "reservations_after": reservations_after,
        "reacquire_all_ok": reacquire_ok,
        "reacquire_results": list(reacquire_results),
        "passed": len(issues) == 0,
        "issues": issues,
    }


async def _wait_cluster_settled(
    cluster: WorkerCluster, mock_url: str, timeout_s: float = 20.0
) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        mock_st = await asyncio.to_thread(
            harness._http_json, f"{mock_url}/__mock__/stats", timeout=5.0
        )
        if mock_st.get("active_streams") == 0 and mock_st.get("in_flight", 0) == 0:
            progs, errs, _ = await asyncio.to_thread(cluster.progress_all)
            if not errs and all(
                isinstance(p, dict)
                and p.get("reserved") == 0
                and (p.get("logs") or {}).get("finished") is True
                and all(
                    isinstance(lg, dict) and lg.get("finished") is True
                    for lg in (p.get("ledgers") or [])
                )
                for p in progs.values()
            ):
                return True
        await asyncio.sleep(0.05)
    return False


async def _send_chat_request(
    session: aiohttp.ClientSession,
    *,
    worker_id: str,
    worker_pid: int,
    worker_url: str,
    api_key: str,
    bench_id: str,
    tags: str = "",
    stream: bool = False,
) -> dict[str, Any]:
    content = f"[bench_id:{bench_id}]{tags} contention test"
    body: dict[str, Any] = {
        "model": harness.BENCH_MODEL_ID,
        "stream": stream,
        "max_tokens": 8,
        "messages": [{"role": "user", "content": content}],
    }
    if stream:
        body["stream_options"] = {"include_usage": True}
    try:
        async with session.post(
            f"{worker_url}/v1/chat/completions",
            json=body,
            headers={
                "Authorization": f"Bearer {api_key}",
                "X-Request-ID": bench_id,
                "User-Agent": bench_id,
            },
            timeout=aiohttp.ClientTimeout(total=15.0),
        ) as resp:
            raw = await resp.text()
            return {
                "bench_id": bench_id,
                "worker_id": worker_id,
                "worker_pid": worker_pid,
                "status": resp.status,
                "body_snippet": raw[:160] if resp.status != 200 else "",
            }
    except Exception as exc:
        return {
            "bench_id": bench_id,
            "worker_id": worker_id,
            "worker_pid": worker_pid,
            "status": -1,
            "error": repr(exc),
        }


async def _exercise_contention_cases(
    *,
    db_handle: Any,
    cluster: WorkerCluster,
    mock_url: str,
    accounting_mode: str,
    api_key_secret: str,
    jwt_secret: str,
) -> dict[str, Any]:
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
        host=db_handle.host,
        port=db_handle.port,
        user=db_handle.user,
        password=db_handle.password,
        database=db_handle.db_name,
        min_size=1,
        max_size=4,
    )
    op_store = PostgresOperationalStore(pool, fence_secret=FENCE_SECRET)
    dummy_pw = "$2b$04$benchmarkplaceholderhashvalue000000000000000000000000"
    workers = cluster.workers
    w_count = len(workers)

    async def _create_user_and_key(
        tag: str,
        *,
        quota_daily_usd: float = 1000.0,
        max_concurrent: int | None = 50,
        key_budget_daily_usd: float | None = None,
        project_id: str | None = None,
        existing_uid: str | None = None,
    ) -> tuple[str, int, str, str]:
        if existing_uid is None:
            uid = generate_ulid()
            await op_store.create_user(
                user_id=uid,
                email=f"cont-{tag}-{uid[-6:]}@bench.local",
                password_hash=dummy_pw,
                user_name=f"cont-{tag}",
                email_verified=True,
                status="active",
            )
            async with pool.acquire() as conn:
                await conn.execute(
                    "UPDATE users SET max_concurrent_requests = $1, quota_daily_cost_usd = $2 WHERE id = $3",
                    max_concurrent,
                    quota_daily_usd,
                    uid,
                )
        else:
            uid = existing_uid
        raw_key = generate_api_key()
        await op_store.create_key(
            key_hash=hash_api_key(raw_key),
            key_prefix=raw_key[:12],
            user_id=uid,
            user_name=f"cont-{tag}",
            quota_daily_cost_usd=quota_daily_usd,
            api_key_encrypted=encrypt_api_key(raw_key),
            name=f"cont-key-{tag}",
            project_id=project_id,
        )
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id, project_id FROM api_keys WHERE key_hash = $1",
                hash_api_key(raw_key),
            )
            kid = int(row["id"])
            pid_str = str(row["project_id"])
            if key_budget_daily_usd is not None:
                await conn.execute(
                    "UPDATE api_keys SET budget_daily_usd = $1 WHERE id = $2",
                    key_budget_daily_usd,
                    kid,
                )
        return uid, kid, pid_str, raw_key

    results: dict[str, Any] = {}
    try:
        # 0. Verify per-PID accounting mode and distinct PIDs upfront.
        tels, tel_errs, _ = await asyncio.to_thread(cluster.telemetry_all)
        roster_val = validate_worker_snapshots(
            expected_workers=cluster.expected_roster(),
            snapshots_by_worker=tels,
            expected_accounting_mode=accounting_mode,
        )
        results["worker_accounting_mode_check"] = {
            "passed": roster_val["valid"] and not tel_errs,
            "expected_accounting_mode": accounting_mode,
            "distinct_pids": roster_val["distinct_pids"],
            "workers": roster_val["workers"],
            "errors": tel_errs,
            "reasons": roster_val["reasons"],
        }

        async with aiohttp.ClientSession() as session:
            # ------------------------------------------------------------------
            # 1. User daily quota contention across distinct PIDs (Global in shared)
            # ------------------------------------------------------------------
            u1_uid, _u1_kid, _u1_proj, u1_key = await _create_user_and_key(
                "user-quota", quota_daily_usd=0.03, max_concurrent=50
            )
            await asyncio.to_thread(harness._http_json, f"{mock_url}/__mock__/reset", method="POST")
            await asyncio.to_thread(cluster.begin_all, expected_accounting_mode=accounting_mode)
            async with pool.acquire() as conn:
                before_c = await snapshot_counters(conn, bucketed=False)
            req_map: dict[str, tuple[str, int]] = {}
            tasks = []
            total_reqs = max(8, w_count * 4)
            # Cap = 3 ($0.03 / $0.01 min reservation). Use barrier(3) + hold_ms so admitted
            # requests across distinct PIDs overlap simultaneously at Mock.
            tags = "[barrier:uq3:3:900][hold_ms:300]"
            for idx in range(total_reqs):
                w = workers[idx % w_count]
                bid = f"cont-uq-{idx}"
                req_map[bid] = (w.worker_id, w.pid)
                tasks.append(
                    _send_chat_request(
                        session,
                        worker_id=w.worker_id,
                        worker_pid=w.pid,
                        worker_url=w.url,
                        api_key=u1_key,
                        bench_id=bid,
                        tags=tags,
                    )
                )
            replies = await asyncio.gather(*tasks)
            await _wait_cluster_settled(cluster, mock_url)
            drained = await asyncio.to_thread(harness._http_json, f"{mock_url}/__mock__/drain")
            overlap = compute_interval_overlap(drained.get("events") or [], req_map)
            async with pool.acquire() as conn:
                after_c = await snapshot_counters(conn, bucketed=False)
                res_after = int(await conn.fetchval("SELECT count(*) FROM spend_reservations"))
            spent_delta = (
                after_c.get(("user", u1_uid), (0, 0))[1] - before_c.get(("user", u1_uid), (0, 0))[1]
            )
            # Post-release re-acquire on EVERY worker PID (actual cost ~51 micro_usd << $0.03).
            reacq = [
                await _send_chat_request(
                    session,
                    worker_id=w.worker_id,
                    worker_pid=w.pid,
                    worker_url=w.url,
                    api_key=u1_key,
                    bench_id=f"cont-uq-reacq-{w.worker_id}",
                )
                for w in workers
            ]
            await _wait_cluster_settled(cluster, mock_url)
            results["user_daily_quota"] = evaluate_shared_budget_case(
                name="user_daily_quota",
                accounting_mode=accounting_mode,
                expected_global_cap=3,
                limit_micro_usd=30_000,
                replies=replies,
                overlap=overlap,
                spent_delta_micro_usd=spent_delta,
                reservations_after=res_after,
                reacquire_results=reacq,
                worker_count=w_count,
            )

            # ------------------------------------------------------------------
            # 2. Project daily budget contention (distinct keys sharing one project,
            #    generous user quota/concurrency so user limits never mask project)
            # ------------------------------------------------------------------
            p_owner_uid = generate_ulid()
            await op_store.create_user(
                user_id=p_owner_uid,
                email=f"cont-proj-budget-{p_owner_uid[-6:]}@bench.local",
                password_hash=dummy_pw,
                user_name="cont-proj-budget",
                email_verified=True,
                status="active",
            )
            async with pool.acquire() as conn:
                await conn.execute(
                    "UPDATE users SET max_concurrent_requests = 50, quota_daily_cost_usd = 100000 WHERE id = $1",
                    p_owner_uid,
                )
            proj_id = f"proj_b_{secrets.token_hex(4)}"
            await op_store.create_project(
                project_id=proj_id,
                user_id=p_owner_uid,
                name="Contention Project Budget",
                budget_daily_usd=0.03,
            )
            proj_keys: list[str] = []
            for k_idx in range(max(4, w_count * 2)):
                _, _, _, k_raw = await _create_user_and_key(
                    f"proj-b-k{k_idx}",
                    existing_uid=p_owner_uid,
                    project_id=proj_id,
                )
                proj_keys.append(k_raw)

            await asyncio.to_thread(harness._http_json, f"{mock_url}/__mock__/reset", method="POST")
            await asyncio.to_thread(cluster.begin_all, expected_accounting_mode=accounting_mode)
            async with pool.acquire() as conn:
                before_c = await snapshot_counters(conn, bucketed=False)
            req_map = {}
            tasks = []
            tags = "[barrier:pb3:3:900][hold_ms:300]"
            for idx in range(total_reqs):
                w = workers[idx % w_count]
                # Anti-aliased key rotation so every key hits multiple PIDs.
                k_raw = proj_keys[(idx // w_count + idx % w_count) % len(proj_keys)]
                bid = f"cont-pb-{idx}"
                req_map[bid] = (w.worker_id, w.pid)
                tasks.append(
                    _send_chat_request(
                        session,
                        worker_id=w.worker_id,
                        worker_pid=w.pid,
                        worker_url=w.url,
                        api_key=k_raw,
                        bench_id=bid,
                        tags=tags,
                    )
                )
            replies = await asyncio.gather(*tasks)
            await _wait_cluster_settled(cluster, mock_url)
            drained = await asyncio.to_thread(harness._http_json, f"{mock_url}/__mock__/drain")
            overlap = compute_interval_overlap(drained.get("events") or [], req_map)
            async with pool.acquire() as conn:
                after_c = await snapshot_counters(conn, bucketed=False)
                res_after = int(await conn.fetchval("SELECT count(*) FROM spend_reservations"))
            spent_delta = (
                after_c.get(("scope", f"{proj_id}d:"), (0, 0))[1]
                - before_c.get(("scope", f"{proj_id}d:"), (0, 0))[1]
            )
            reacq = [
                await _send_chat_request(
                    session,
                    worker_id=w.worker_id,
                    worker_pid=w.pid,
                    worker_url=w.url,
                    api_key=proj_keys[idx % len(proj_keys)],
                    bench_id=f"cont-pb-reacq-{w.worker_id}",
                )
                for idx, w in enumerate(workers)
            ]
            await _wait_cluster_settled(cluster, mock_url)
            results["project_daily_budget"] = evaluate_shared_budget_case(
                name="project_daily_budget",
                accounting_mode=accounting_mode,
                expected_global_cap=3,
                limit_micro_usd=30_000,
                replies=replies,
                overlap=overlap,
                spent_delta_micro_usd=spent_delta,
                reservations_after=res_after,
                reacquire_results=reacq,
                worker_count=w_count,
            )

            # ------------------------------------------------------------------
            # 3. Key daily budget contention across distinct PIDs (Global in shared)
            # ------------------------------------------------------------------
            _k_uid, k_kid, _k_proj, k_raw = await _create_user_and_key(
                "key-budget",
                quota_daily_usd=100000.0,
                max_concurrent=50,
                key_budget_daily_usd=0.02,
            )
            await asyncio.to_thread(harness._http_json, f"{mock_url}/__mock__/reset", method="POST")
            await asyncio.to_thread(cluster.begin_all, expected_accounting_mode=accounting_mode)
            async with pool.acquire() as conn:
                before_c = await snapshot_counters(conn, bucketed=False)
            req_map = {}
            tasks = []
            tags = "[barrier:kb2:2:900][hold_ms:300]"
            for idx in range(max(6, w_count * 3)):
                w = workers[idx % w_count]
                bid = f"cont-kb-{idx}"
                req_map[bid] = (w.worker_id, w.pid)
                tasks.append(
                    _send_chat_request(
                        session,
                        worker_id=w.worker_id,
                        worker_pid=w.pid,
                        worker_url=w.url,
                        api_key=k_raw,
                        bench_id=bid,
                        tags=tags,
                    )
                )
            replies = await asyncio.gather(*tasks)
            await _wait_cluster_settled(cluster, mock_url)
            drained = await asyncio.to_thread(harness._http_json, f"{mock_url}/__mock__/drain")
            overlap = compute_interval_overlap(drained.get("events") or [], req_map)
            async with pool.acquire() as conn:
                after_c = await snapshot_counters(conn, bucketed=False)
                res_after = int(await conn.fetchval("SELECT count(*) FROM spend_reservations"))
            spent_delta = (
                after_c.get(("key", str(k_kid)), (0, 0))[1]
                - before_c.get(("key", str(k_kid)), (0, 0))[1]
            )
            reacq = [
                await _send_chat_request(
                    session,
                    worker_id=w.worker_id,
                    worker_pid=w.pid,
                    worker_url=w.url,
                    api_key=k_raw,
                    bench_id=f"cont-kb-reacq-{w.worker_id}",
                )
                for w in workers
            ]
            await _wait_cluster_settled(cluster, mock_url)
            results["key_daily_budget"] = evaluate_shared_budget_case(
                name="key_daily_budget",
                accounting_mode=accounting_mode,
                expected_global_cap=2,
                limit_micro_usd=20_000,
                replies=replies,
                overlap=overlap,
                spent_delta_micro_usd=spent_delta,
                reservations_after=res_after,
                reacquire_results=reacq,
                worker_count=w_count,
            )

            # ------------------------------------------------------------------
            # 4. User concurrency cap (explicitly process_local per serving contract)
            # ------------------------------------------------------------------
            _uc_uid, _uc_kid, _uc_proj, uc_key = await _create_user_and_key(
                "user-conc", quota_daily_usd=100000.0, max_concurrent=2
            )
            await asyncio.to_thread(harness._http_json, f"{mock_url}/__mock__/reset", method="POST")
            await asyncio.to_thread(cluster.begin_all, expected_accounting_mode=accounting_mode)
            req_map = {}
            tasks = []
            # Send 3 concurrent requests to EACH worker PID (2 admitted + 1 rejected per PID).
            tags = f"[barrier:uc_all:{2 * w_count}:900][hold_ms:350]"
            for w in workers:
                for slot in range(3):
                    bid = f"cont-uc-{w.worker_id}-{slot}"
                    req_map[bid] = (w.worker_id, w.pid)
                    tasks.append(
                        _send_chat_request(
                            session,
                            worker_id=w.worker_id,
                            worker_pid=w.pid,
                            worker_url=w.url,
                            api_key=uc_key,
                            bench_id=bid,
                            tags=tags,
                        )
                    )
            replies = await asyncio.gather(*tasks)
            await _wait_cluster_settled(cluster, mock_url)
            drained = await asyncio.to_thread(harness._http_json, f"{mock_url}/__mock__/drain")
            overlap = compute_interval_overlap(drained.get("events") or [], req_map)
            async with pool.acquire() as conn:
                res_after = int(await conn.fetchval("SELECT count(*) FROM spend_reservations"))
            reacq = [
                await _send_chat_request(
                    session,
                    worker_id=w.worker_id,
                    worker_pid=w.pid,
                    worker_url=w.url,
                    api_key=uc_key,
                    bench_id=f"cont-uc-reacq-{w.worker_id}",
                )
                for w in workers
            ]
            await _wait_cluster_settled(cluster, mock_url)
            results["user_concurrency"] = evaluate_process_local_concurrency_case(
                name="user_concurrency",
                dimension="user",
                per_worker_cap=2,
                replies=replies,
                overlap=overlap,
                reservations_after=res_after,
                reacquire_results=reacq,
                expected_worker_ids=[w.worker_id for w in workers],
            )

            # ------------------------------------------------------------------
            # 5. Project concurrency cap (explicitly process_local, generous user cap)
            # ------------------------------------------------------------------
            pc_owner_uid = generate_ulid()
            await op_store.create_user(
                user_id=pc_owner_uid,
                email=f"cont-proj-conc-{pc_owner_uid[-6:]}@bench.local",
                password_hash=dummy_pw,
                user_name="cont-proj-conc",
                email_verified=True,
                status="active",
            )
            async with pool.acquire() as conn:
                await conn.execute(
                    "UPDATE users SET max_concurrent_requests = 50, quota_daily_cost_usd = 100000 WHERE id = $1",
                    pc_owner_uid,
                )
            pc_proj_id = f"proj_c_{secrets.token_hex(4)}"
            await op_store.create_project(
                project_id=pc_proj_id,
                user_id=pc_owner_uid,
                name="Contention Project Concurrency",
                max_concurrent_requests=2,
            )
            pc_keys: list[str] = []
            for k_idx in range(3 * w_count):
                _, _, _, k_raw = await _create_user_and_key(
                    f"proj-c-k{k_idx}",
                    existing_uid=pc_owner_uid,
                    project_id=pc_proj_id,
                )
                pc_keys.append(k_raw)

            await asyncio.to_thread(harness._http_json, f"{mock_url}/__mock__/reset", method="POST")
            await asyncio.to_thread(cluster.begin_all, expected_accounting_mode=accounting_mode)
            req_map = {}
            tasks = []
            tags = f"[barrier:pc_all:{2 * w_count}:900][hold_ms:350]"
            k_cursor = 0
            for w in workers:
                for slot in range(3):
                    bid = f"cont-pc-{w.worker_id}-{slot}"
                    req_map[bid] = (w.worker_id, w.pid)
                    tasks.append(
                        _send_chat_request(
                            session,
                            worker_id=w.worker_id,
                            worker_pid=w.pid,
                            worker_url=w.url,
                            api_key=pc_keys[k_cursor],
                            bench_id=bid,
                            tags=tags,
                        )
                    )
                    k_cursor += 1
            replies = await asyncio.gather(*tasks)
            await _wait_cluster_settled(cluster, mock_url)
            drained = await asyncio.to_thread(harness._http_json, f"{mock_url}/__mock__/drain")
            overlap = compute_interval_overlap(drained.get("events") or [], req_map)
            async with pool.acquire() as conn:
                res_after = int(await conn.fetchval("SELECT count(*) FROM spend_reservations"))
            reacq = [
                await _send_chat_request(
                    session,
                    worker_id=w.worker_id,
                    worker_pid=w.pid,
                    worker_url=w.url,
                    api_key=pc_keys[idx],
                    bench_id=f"cont-pc-reacq-{w.worker_id}",
                )
                for idx, w in enumerate(workers)
            ]
            await _wait_cluster_settled(cluster, mock_url)
            results["project_concurrency"] = evaluate_process_local_concurrency_case(
                name="project_concurrency",
                dimension="project",
                per_worker_cap=2,
                replies=replies,
                overlap=overlap,
                reservations_after=res_after,
                reacquire_results=reacq,
                expected_worker_ids=[w.worker_id for w in workers],
            )

            # ------------------------------------------------------------------
            # 6. Mid-stream disconnect -> same account re-acquires cap=1 slot on same PID
            # ------------------------------------------------------------------
            _dc_uid, _dc_kid, _dc_proj, dc_key = await _create_user_and_key(
                "disc-slot", quota_daily_usd=100000.0, max_concurrent=1
            )
            await asyncio.to_thread(harness._http_json, f"{mock_url}/__mock__/reset", method="POST")
            await asyncio.to_thread(cluster.begin_all, expected_accounting_mode=accounting_mode)
            disc_checks: list[dict[str, Any]] = []
            disc_issues: dict[str, Any] = {}
            for w in workers:
                bid = f"cont-disc-{w.worker_id}"
                body = {
                    "model": harness.BENCH_MODEL_ID,
                    "stream": True,
                    "stream_options": {"include_usage": True},
                    "messages": [
                        {
                            "role": "user",
                            "content": f"[bench_id:{bid}][frames:200][interval_ms:20.0] disconnect slot release",
                        }
                    ],
                }
                frames_read = 0
                disc_status = 0
                async with session.post(
                    f"{w.url}/v1/chat/completions",
                    json=body,
                    headers={
                        "Authorization": f"Bearer {dc_key}",
                        "X-Request-ID": bid,
                        "User-Agent": bid,
                    },
                    timeout=aiohttp.ClientTimeout(total=15.0),
                ) as resp:
                    disc_status = resp.status
                    async for raw_line in resp.content:
                        if raw_line.startswith(b"data:") and b"[000" in raw_line:
                            frames_read += 1
                            if frames_read >= 2:
                                resp.close()
                                break
                settled = await _wait_cluster_settled(cluster, mock_url, timeout_s=10.0)
                reacq_resp = await _send_chat_request(
                    session,
                    worker_id=w.worker_id,
                    worker_pid=w.pid,
                    worker_url=w.url,
                    api_key=dc_key,
                    bench_id=f"cont-disc-reacq-{w.worker_id}",
                )
                await _wait_cluster_settled(cluster, mock_url, timeout_s=10.0)
                ok_entry = (
                    disc_status == 200
                    and frames_read >= 2
                    and settled
                    and reacq_resp.get("status") == 200
                )
                if not ok_entry:
                    disc_issues[w.worker_id] = {
                        "disc_status": disc_status,
                        "frames_read": frames_read,
                        "settled": settled,
                        "reacquire": reacq_resp,
                    }
                disc_checks.append(
                    {
                        "worker_id": w.worker_id,
                        "worker_pid": w.pid,
                        "disconnect_http_status": disc_status,
                        "frames_before_cancel": frames_read,
                        "settled": settled,
                        "reacquire_status": reacq_resp.get("status"),
                        "passed": ok_entry,
                    }
                )
            drained_dc = await asyncio.to_thread(harness._http_json, f"{mock_url}/__mock__/drain")
            async with pool.acquire() as conn:
                dc_res_after = int(await conn.fetchval("SELECT count(*) FROM spend_reservations"))
            if dc_res_after != 0:
                disc_issues["leaked_reservations"] = dc_res_after
            if int(drained_dc.get("active_streams", 0)) != 0:
                disc_issues["mock_active_streams_after"] = drained_dc.get("active_streams")
            if int(drained_dc.get("client_disconnects", 0)) < w_count:
                disc_issues["insufficient_mock_disconnects"] = drained_dc.get("client_disconnects")
            results["disconnect_slot_release_same_pid"] = {
                "case": "disconnect_slot_release_same_pid",
                "enforcement_scope": "process_local_slot_release",
                "user_max_concurrent_requests": 1,
                "workers": disc_checks,
                "mock_active_after": drained_dc.get("active_streams"),
                "mock_client_disconnects": drained_dc.get("client_disconnects"),
                "reservations_after": dc_res_after,
                "passed": len(disc_issues) == 0,
                "issues": disc_issues,
            }
    finally:
        await pool.close()

    all_passed = all(bool(v.get("passed")) for v in results.values())
    return {
        "schema_version": 1,
        "workers": w_count,
        "accounting_mode": accounting_mode,
        "roster": cluster.expected_roster(),
        "all_passed": all_passed,
        "cases": results,
    }


def run_contention_suite(
    *,
    workers: int = 2,
    accounting_mode: str = "shared",
    db_mode: str = "private-tmpfs",
    cpu_plan: Any | None = None,
    cpu_plan_path: Path | None = None,
    engine_bin: Path | None = None,
    allow_stale_engine: bool = False,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """Run the end-to-end multi-worker shared-state contention suite in an isolated PG15 DB."""
    if workers < 2:
        raise ConfigError(f"contention suite requires workers >= 2 (got {workers})")
    if accounting_mode not in ("local", "shared"):
        raise ConfigError(f"unsupported accounting_mode {accounting_mode!r}")

    plan = (
        cpu_plan
        if cpu_plan is not None
        else (load_cpu_plan(cpu_plan_path) if cpu_plan_path is not None else auto_shared_cpu_plan())
    )
    allocation = validate_cpu_plan(
        plan,
        workers=workers,
        db_mode=db_mode,  # type: ignore[arg-type]
        topology="ports",
    )
    gw_cpus = allocation.active_roles.get("gateway", ())
    mock_cpus = allocation.active_roles.get("mock", ())
    pg_cpus = allocation.active_roles.get("postgres", ())
    api_key_secret, jwt_secret = secrets.token_hex(24), secrets.token_hex(24)

    mock_ns = argparse.Namespace(ttft_ms=10.0, frame_interval_ms=20.0, frames=4)
    gw_ns = argparse.Namespace(
        store_full_content=False,
        loop="uvloop",
        http="httptools",
        disable_gc=False,
        request_probe="detail",
        request_pool=4,
    )

    with tempfile.TemporaryDirectory(prefix="hi-contention-") as tmp_str:
        tmpdir = Path(tmp_str)
        engine_info = resolve_go_engine(
            tmpdir, engine_bin=engine_bin, allow_stale=allow_stale_engine
        )
        with (
            managed_database(
                db_mode,  # type: ignore[arg-type]
                pg_cpus=pg_cpus,
                shared_cpus=allocation.shared,
            ) as db_handle,
            ResourceScope() as scope,
        ):
            mock_proc, mock_url = harness._start_mock(engine_info.binary_path, tmpdir, mock_ns)
            scope.register("mock", mock_proc)
            apply_cpu_affinity(mock_proc.pid, mock_cpus, shared=allocation.shared)

            keys_file = tmpdir / "seed_keys.txt"
            asyncio.run(
                harness._seed_db(
                    db_name=db_handle.db_name,
                    mock_url=mock_url,
                    num_accounts=4,
                    api_key_secret=api_key_secret,
                    jwt_secret=jwt_secret,
                    keys_path=keys_file,
                    price_per_million="1",
                    stream_usage=True,
                    accounting_mode=accounting_mode,
                    db_host=db_handle.host,
                    db_port=db_handle.port,
                    db_user=db_handle.user,
                    db_password=db_handle.password,
                )
            )
            cluster = WorkerCluster.start(
                tmpdir=tmpdir,
                db_name=db_handle.db_name,
                api_key_secret=api_key_secret,
                jwt_secret=jwt_secret,
                gw_args=gw_ns,
                worker_count=workers,
                gw_cpus=gw_cpus,
                shared_cpus=allocation.shared,
                expected_accounting_mode=accounting_mode,
                scope=scope,
                db_host=db_handle.host,
                db_port=db_handle.port,
                db_user=db_handle.user,
                db_password=db_handle.password,
            )
            report = asyncio.run(
                _exercise_contention_cases(
                    db_handle=db_handle,
                    cluster=cluster,
                    mock_url=mock_url,
                    accounting_mode=accounting_mode,
                    api_key_secret=api_key_secret,
                    jwt_secret=jwt_secret,
                )
            )
            report["engine"] = engine_info.to_sanitized_dict()
            report["cpu_allocation"] = allocation.to_dict()
            if output_path is not None:
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
            return report


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for ``python -m benchmark.common.contention``."""
    p = argparse.ArgumentParser(
        description="Run multi-worker shared-state contention and overlap verification"
    )
    p.add_argument("--workers", type=int, default=2)
    p.add_argument("--accounting", choices=("shared", "local"), default="shared")
    p.add_argument(
        "--db", dest="db_mode", choices=("private-tmpfs", "private-disk"), default="private-tmpfs"
    )
    p.add_argument("--cpu-plan", type=Path, default=None)
    p.add_argument("--engine-bin", type=Path, default=None)
    p.add_argument("--allow-stale-engine", action="store_true")
    p.add_argument("--output", type=Path, default=None)
    args = p.parse_args(argv)
    try:
        report = run_contention_suite(
            workers=args.workers,
            accounting_mode=args.accounting,
            db_mode=args.db_mode,
            cpu_plan_path=args.cpu_plan,
            engine_bin=args.engine_bin,
            allow_stale_engine=args.allow_stale_engine,
            output_path=args.output,
        )
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
