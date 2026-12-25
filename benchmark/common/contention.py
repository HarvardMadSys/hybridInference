"""Multi-worker shared-state contention, overlap proof, and slot-release verification suite.

Exercises real multi-process gateway clusters (``topology="ports"``) against an isolated
PostgreSQL database and loopback Go mock upstream to verify:

1. Every worker PID reports the configured accounting mode (``shared`` or ``local``),
   distinct PID, generation, and config version across startup, begin, progress, and drain.
2. Official ``PostgresOperationalStore`` APIs configure user daily quota (``account_quotas``),
   key daily budget (``api_keys.budget_daily_usd``), project daily budget, and user/project
   concurrency caps, verified via ``get_auth_context_with_spend`` before traffic starts.
3. Under ``shared`` accounting, global budget/quota reservations enforce limits across
   distinct worker PIDs with deterministic two-phase simultaneous overlap at Mock + DB,
   exact 429 error code/scope validation, zero oversell, full per-ID/per-PID log/charge/
   counter reconciliation, zero leaked reservations, and post-release re-acquire on every PID.
4. Under ``local`` accounting, each PID enforces its own process-local budget cap while
   aggregate admitted count across W PIDs explicitly reports ``process_local`` scope.
5. User-level and project-level concurrency limits (``UserConcurrencyLimiter``) are
   independently isolated so neither masks the other, explicitly reported as ``process_local``,
   and verified with exact 429 error code/scope, full per-ID reconciliation, and post-release
   re-acquire.
6. Mid-stream client disconnect under ``max_concurrent_requests=1`` proves the held stream
   actively blocks a same-PID challenger with 429 ``concurrency_limit_exceeded`` (zero
   upstream/charge), then verifies cancel, upstream close, 499 estimated billing/log,
   reservation release, same-PID re-acquire, and final slot release.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import tempfile
import time
from collections import Counter
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiohttp
import asyncpg

from benchmark.common import harness
from benchmark.common.cluster import (
    ResourceScope,
    WorkerCluster,
    apply_cpu_affinity,
    merge_worker_probe_samples,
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

# Standard non-streaming synthetic request cost at price_per_million="1":
# 16 prompt tokens + 1 completion token = 17 tokens -> 17 micro_usd.
STANDARD_CHAT_COST_MICRO_USD = 17


def parse_429_reason(body: str | Mapping[str, Any] | None) -> dict[str, Any]:
    """Parse a gateway HTTP 429 JSON response into normalized ``(code, scope, window)``."""
    parsed: Any = body
    if isinstance(body, str):
        try:
            parsed = json.loads(body) if body.strip() else None
        except json.JSONDecodeError:
            parsed = None
    if not isinstance(parsed, Mapping):
        return {"code": None, "scope": None, "window": None, "raw_valid_json": False}

    detail = parsed.get("detail")
    if isinstance(detail, Mapping):
        if detail.get("code") == "budget_exceeded":
            return {
                "code": "budget_exceeded",
                "scope": detail.get("scope"),
                "window": detail.get("window"),
                "raw_valid_json": True,
            }
        err = detail.get("error")
        if isinstance(err, Mapping) and err.get("code") == "concurrency_limit_exceeded":
            return {
                "code": "concurrency_limit_exceeded",
                "scope": err.get("scope") or "user",
                "window": None,
                "raw_valid_json": True,
            }
    if parsed.get("code") == "budget_exceeded":
        return {
            "code": "budget_exceeded",
            "scope": parsed.get("scope"),
            "window": parsed.get("window"),
            "raw_valid_json": True,
        }
    err_top = parsed.get("error")
    if isinstance(err_top, Mapping) and err_top.get("code") == "concurrency_limit_exceeded":
        return {
            "code": "concurrency_limit_exceeded",
            "scope": err_top.get("scope") or "user",
            "window": None,
            "raw_valid_json": True,
        }
    return {"code": None, "scope": None, "window": None, "raw_valid_json": True}


def matches_expected_429(
    reply: Mapping[str, Any],
    *,
    expected_code: str,
    expected_scope: str,
    expected_window: str | None = None,
) -> bool:
    """Return True only when a 429 reply carries the exact expected code, scope, and window."""
    if int(reply.get("status", 0)) != 429:
        return False
    parsed = reply.get("parsed_429")
    if not isinstance(parsed, Mapping):
        parsed = parse_429_reason(reply.get("body_json") or reply.get("body"))
    if parsed.get("code") != expected_code:
        return False
    if parsed.get("scope") != expected_scope:
        return False
    return not (expected_window is not None and parsed.get("window") != expected_window)


def compute_interval_overlap(
    events: Sequence[Mapping[str, Any]],
    request_worker_map: Mapping[str, tuple[str, int]],
    *,
    holder_bids: Sequence[str] | None = None,
    challenge_sent_unix_us: Sequence[int] | None = None,
) -> dict[str, Any]:
    """Compute sweep-line overlap, N-way simultaneous holder overlap, and challenge-in-hold proof."""
    sweep: list[tuple[int, int, str, int | None]] = []
    admitted_by_worker: Counter[str] = Counter()
    admitted_pids: set[int] = set()
    event_count = 0
    holder_set = set(holder_bids) if holder_bids is not None else None
    holder_intervals: list[tuple[int, int, str, int]] = []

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
        sweep.append((start_us, 1, wid, pid))
        sweep.append((end_us, -1, wid, pid))
        if holder_set is None or bid in holder_set:
            holder_intervals.append((start_us, end_us, wid, pid))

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

    expected_holders = len(holder_set) if holder_set is not None else len(holder_intervals)
    holder_overlap_start_us: int | None = None
    holder_overlap_end_us: int | None = None
    all_holders_overlap_us: int | None = None
    all_holders_simultaneous: bool | None = None
    if expected_holders > 0:
        if len(holder_intervals) == expected_holders:
            holder_overlap_start_us = max(s for s, _, _, _ in holder_intervals)
            holder_overlap_end_us = min(e for _, e, _, _ in holder_intervals)
            all_holders_overlap_us = holder_overlap_end_us - holder_overlap_start_us
            all_holders_simultaneous = holder_overlap_start_us < holder_overlap_end_us
        else:
            all_holders_simultaneous = False

    challenges_during_hold_overlap: bool | None = None
    if challenge_sent_unix_us is not None:
        if (
            all_holders_simultaneous is True
            and holder_overlap_start_us is not None
            and holder_overlap_end_us is not None
            and len(challenge_sent_unix_us) > 0
        ):
            challenges_during_hold_overlap = all(
                holder_overlap_start_us <= int(ts) <= holder_overlap_end_us
                for ts in challenge_sent_unix_us
            )
        else:
            challenges_during_hold_overlap = False

    return {
        "matched_events": event_count,
        "max_overlap_count": max_overlap,
        "max_overlap_distinct_pids": max_distinct_pids,
        "admitted_distinct_pids": sorted(admitted_pids),
        "admitted_by_worker": dict(sorted(admitted_by_worker.items())),
        "expected_holders": expected_holders,
        "matched_holders": len(holder_intervals),
        "all_holders_simultaneous": all_holders_simultaneous,
        "all_holders_overlap_us": all_holders_overlap_us,
        "holder_overlap_start_us": holder_overlap_start_us,
        "holder_overlap_end_us": holder_overlap_end_us,
        "challenges_during_hold_overlap": challenges_during_hold_overlap,
    }


def audit_contention_wave(
    *,
    replies: Sequence[Mapping[str, Any]],
    mock_events: Sequence[Mapping[str, Any]],
    logs: Sequence[Mapping[str, Any]],
    samples: Mapping[str, Any] | None,
    before_counters: Mapping[tuple[str, ...], tuple[int, int]],
    after_counters: Mapping[tuple[str, ...], tuple[int, int]],
    entity_by_bid: Mapping[str, tuple[str, int, str]],
    expected_429_code: str | None = None,
    expected_429_scope: str | None = None,
    expected_429_window: str | None = None,
    expected_cost_by_bid: Mapping[str, int] | None = None,
    default_cost_micro_usd: int = STANDARD_CHAT_COST_MICRO_USD,
    probe_validation_errors: Sequence[str] = (),
) -> dict[str, Any]:
    """Reconcile every logical request ID across HTTP, Mock, api_logs, probe PID, and DB counters."""
    issues: Counter[str] = Counter()
    for err in probe_validation_errors:
        issues[f"probe:{err}"] += 1

    mock_by_bid: dict[str, list[Mapping[str, Any]]] = {}
    for ev in mock_events:
        if not isinstance(ev, Mapping):
            continue
        bid = str(ev.get("bench_id") or "")
        mock_by_bid.setdefault(bid, []).append(ev)

    logs_by_bid: dict[str, list[Mapping[str, Any]]] = {}
    for row in logs:
        if not isinstance(row, Mapping):
            continue
        bid = str(row.get("client") or "")
        logs_by_bid.setdefault(bid, []).append(row)

    sample_map = dict(samples or {})
    writes_map = sample_map.get("writes") if isinstance(sample_map.get("writes"), Mapping) else {}
    charges_map = (
        sample_map.get("charges") if isinstance(sample_map.get("charges"), Mapping) else {}
    )
    id_map = (
        sample_map.get("request_id_map")
        if isinstance(sample_map.get("request_id_map"), Mapping)
        else {}
    )
    worker_attr = (
        sample_map.get("worker_attribution")
        if isinstance(sample_map.get("worker_attribution"), Mapping)
        else {}
    )
    write_worker_by_rid = (
        worker_attr.get("write_worker_by_rid")
        if isinstance(worker_attr.get("write_worker_by_rid"), Mapping)
        else {}
    )
    map_workers_by_cid = (
        worker_attr.get("map_workers_by_cid")
        if isinstance(worker_attr.get("map_workers_by_cid"), Mapping)
        else {}
    )
    charge_workers_by_cid = (
        worker_attr.get("charge_workers_by_cid")
        if isinstance(worker_attr.get("charge_workers_by_cid"), Mapping)
        else {}
    )
    if worker_attr.get("duplicate_worker_writes"):
        issues["duplicate_worker_write"] += len(worker_attr["duplicate_worker_writes"])
    if worker_attr.get("duplicate_worker_cancels"):
        issues["duplicate_worker_cancel"] += len(worker_attr["duplicate_worker_cancels"])
    unattr_raw = sample_map.get("unattributed_charges")
    if isinstance(unattr_raw, int) and not isinstance(unattr_raw, bool) and unattr_raw > 0:
        issues["unattributed_charges"] += unattr_raw

    expected_counts: Counter[tuple[str, str]] = Counter()
    expected_amounts: Counter[tuple[str, str]] = Counter()
    per_worker_admitted: Counter[str] = Counter()
    per_worker_rejected_429: Counter[str] = Counter()
    seen_bids: set[str] = set()
    consumed_writes: set[str] = set()
    consumed_charge_bids: set[str] = set()
    wrong_429_samples: list[dict[str, Any]] = []

    for r in replies:
        bid = str(r.get("bench_id") or "")
        wid = str(r.get("worker_id") or "")
        wpid = r.get("worker_pid")
        status = int(r.get("status", 0))
        if not bid or bid in seen_bids:
            issues["invalid_or_duplicate_bench_id"] += 1
            continue
        seen_bids.add(bid)

        evs = mock_by_bid.pop(bid, [])
        lrows = logs_by_bid.pop(bid, [])
        obs_charges = charges_map.get(bid) or []
        consumed_charge_bids.add(bid)
        mapped_rids = id_map.get(bid) or []
        entity = entity_by_bid.get(bid)

        if status == 200:
            per_worker_admitted[wid] += 1
            exp_cost = (
                int(expected_cost_by_bid[bid])
                if expected_cost_by_bid is not None and bid in expected_cost_by_bid
                else default_cost_micro_usd
            )
            if len(evs) != 1:
                issues["admitted_upstream_attempt_count"] += 1
            elif int(evs[0].get("status", 0)) != 200 or evs[0].get("outcome") != "ok":
                issues["admitted_upstream_status"] += 1

            logged_rid: str | None = None
            if len(lrows) != 1:
                issues["admitted_missing_or_dup_log"] += 1
            else:
                row = lrows[0]
                if int(row.get("status_code") or 0) != 200:
                    issues["admitted_log_status"] += 1
                if int(row.get("amount") or 0) != exp_cost:
                    issues["admitted_log_cost_mismatch"] += 1
                if entity is not None:
                    uid, kid, proj = entity
                    col_kid = row.get("col_key_id")
                    col_proj = row.get("col_project_id")
                    if (
                        str(row.get("user_id") or "") != uid
                        or str(row.get("kid") or "") != str(kid)
                        or (proj and str(row.get("project_id") or "") != proj)
                        or ("col_key_id" in row and (col_kid is None or str(col_kid) != str(kid)))
                        or (
                            proj
                            and "col_project_id" in row
                            and (col_proj is None or str(col_proj) != proj)
                        )
                    ):
                        issues["admitted_log_identity_mismatch"] += 1
                rid = str(row.get("request_id") or "")
                logged_rid = rid or None
                if not rid or rid not in writes_map:
                    issues["admitted_missing_write_ack"] += 1
                else:
                    consumed_writes.add(rid)
                    if write_worker_by_rid.get(rid) and write_worker_by_rid.get(rid) != wid:
                        issues["admitted_write_worker_mismatch"] += 1
                if mapped_rids and rid not in mapped_rids:
                    issues["admitted_request_id_mismatch"] += 1

            if not mapped_rids or len(mapped_rids) != 1:
                issues["admitted_missing_request_id_map"] += 1
            map_ws = set(map_workers_by_cid.get(bid) or ())
            if map_ws and map_ws != {wid}:
                issues["admitted_map_worker_mismatch"] += 1

            if len(obs_charges) != 1:
                issues["admitted_missing_or_dup_charge"] += 1
            else:
                ch = obs_charges[0]
                ch_amt = int(ch.get("amount") or 0) if isinstance(ch, Mapping) else -1
                if ch_amt != exp_cost:
                    issues["admitted_charge_amount_mismatch"] += 1
                if isinstance(ch, Mapping) and entity is not None:
                    uid, kid, proj = entity
                    if str(ch.get("user_id") or "") != uid or str(
                        ch.get("api_key_id") or ""
                    ) != str(kid):
                        issues["admitted_charge_identity_mismatch"] += 1
                    if proj and str(ch.get("project_id") or "") != proj:
                        issues["admitted_charge_identity_mismatch"] += 1
                    if ch.get("worker_id") is not None and str(ch.get("worker_id")) != wid:
                        issues["admitted_charge_worker_mismatch"] += 1
                    if wpid is not None and ch.get("worker_pid") not in (None, wpid):
                        issues["admitted_charge_pid_mismatch"] += 1
                    ch_rid = ch.get("request_id")
                    if ch_rid is not None and (
                        (logged_rid is not None and str(ch_rid) != logged_rid)
                        or (mapped_rids and str(ch_rid) not in mapped_rids)
                    ):
                        issues["admitted_charge_request_id_mismatch"] += 1
            charge_ws = set(charge_workers_by_cid.get(bid) or ())
            if charge_ws and charge_ws != {wid}:
                issues["admitted_charge_worker_mismatch"] += 1

            if entity is not None:
                uid, kid, proj = entity
                for scope_key in (
                    ("user", uid),
                    ("key", str(kid)),
                    ("scope", f"{proj}d:"),
                    ("scope", f"{proj}m:"),
                ):
                    expected_counts[scope_key] += 1
                    expected_amounts[scope_key] += exp_cost

        elif status == 429:
            per_worker_rejected_429[wid] += 1
            if (
                expected_429_code is not None
                and expected_429_scope is not None
                and not matches_expected_429(
                    r,
                    expected_code=expected_429_code,
                    expected_scope=expected_429_scope,
                    expected_window=expected_429_window,
                )
            ):
                issues["wrong_429_reason"] += 1
                wrong_429_samples.append(
                    {
                        "bench_id": bid,
                        "worker_id": wid,
                        "expected": {
                            "code": expected_429_code,
                            "scope": expected_429_scope,
                            "window": expected_429_window,
                        },
                        "observed": r.get("parsed_429")
                        or parse_429_reason(r.get("body_json") or r.get("body")),
                    }
                )
            if evs:
                issues["rejected_reached_upstream"] += len(evs)
            if obs_charges:
                issues["rejected_charged"] += len(obs_charges)
            if len(lrows) > 1:
                issues["duplicate_rejection_log"] += len(lrows) - 1
            for row in lrows:
                if int(row.get("status_code") or 0) != 429 or int(row.get("amount") or 0) != 0:
                    issues["rejected_billed_or_wrong_log_status"] += 1
                if entity is not None:
                    uid, kid, proj = entity
                    col_kid = row.get("col_key_id")
                    col_proj = row.get("col_project_id")
                    if (
                        str(row.get("user_id") or "") != uid
                        or str(row.get("kid") or "") != str(kid)
                        or (proj and str(row.get("project_id") or "") != proj)
                        or ("col_key_id" in row and (col_kid is None or str(col_kid) != str(kid)))
                        or (
                            proj
                            and "col_project_id" in row
                            and (col_proj is None or str(col_proj) != proj)
                        )
                    ):
                        issues["rejected_log_identity_mismatch"] += 1
                rid = str(row.get("request_id") or "")
                if rid and rid in writes_map:
                    consumed_writes.add(rid)
                    if write_worker_by_rid.get(rid) and write_worker_by_rid.get(rid) != wid:
                        issues["rejected_write_worker_mismatch"] += 1
        else:
            issues["unexpected_http_status"] += 1
            if evs:
                issues["unexpected_status_upstream"] += len(evs)

    if mock_by_bid:
        issues["unexpected_upstream_attempt"] += sum(len(v) for v in mock_by_bid.values())
    for leftover_bid, leftover_rows in logs_by_bid.items():
        if any(
            int(row.get("status_code") or 0) == 200 or int(row.get("amount") or 0) != 0
            for row in leftover_rows
        ):
            issues["unexpected_billed_log"] += len(leftover_rows)
        elif leftover_bid:
            issues["unexpected_log_row"] += len(leftover_rows)
    for extra_rid in writes_map:
        if str(extra_rid) not in consumed_writes:
            issues["unexpected_write"] += 1
    for extra_cid, extra_ch_list in charges_map.items():
        if (
            str(extra_cid) not in consumed_charge_bids
            and isinstance(extra_ch_list, list)
            and extra_ch_list
        ):
            issues["unexpected_charge"] += len(extra_ch_list)

    # Exact DB counter delta check across user, key, and project day/month scopes.
    observed_deltas: dict[tuple[str, str], tuple[int, int]] = {}
    for k in before_counters.keys() | after_counters.keys():
        n1, c1 = after_counters.get(k, (0, 0))
        n0, c0 = before_counters.get(k, (0, 0))
        dn, dc = n1 - n0, c1 - c0
        if dn < 0 or dc < 0:
            issues["negative_counter_delta"] += 1
        if dn != 0 or dc != 0:
            observed_deltas[(k[0], k[1])] = (dn, dc)

    for k in observed_deltas.keys() | expected_counts.keys():
        obs = observed_deltas.get(k, (0, 0))
        exp = (expected_counts[k], expected_amounts[k])
        if obs != exp:
            issues[f"{k[0]}_counter_mismatch"] += 1

    expected_total_micro_usd = sum(v for k, v in expected_amounts.items() if k[0] == "user")
    charged_total_micro_usd = sum(c for k, (_, c) in observed_deltas.items() if k[0] == "user")
    key_delta_micro_usd = sum(c for k, (_, c) in observed_deltas.items() if k[0] == "key")
    project_daily_delta_micro_usd = sum(
        c for k, (_, c) in observed_deltas.items() if k[0] == "scope" and k[1].endswith("d:")
    )

    return {
        "passed": len(issues) == 0,
        "issues": dict(issues),
        "wrong_429_samples": wrong_429_samples[:5],
        "expected_micro_usd": expected_total_micro_usd,
        "charged_micro_usd": charged_total_micro_usd,
        "key_delta_micro_usd": key_delta_micro_usd,
        "project_daily_delta_micro_usd": project_daily_delta_micro_usd,
        "per_worker_admitted": dict(sorted(per_worker_admitted.items())),
        "per_worker_rejected_429": dict(sorted(per_worker_rejected_429.items())),
        "upstream_events": len(mock_events),
        "logs_count": len(logs),
    }


def estimate_disconnect_usage_and_cost(
    hold_prompt_content: str,
    chars: int,
    *,
    max_frames: int = 400,
    price_per_million: str | Decimal = "1",
) -> tuple[int, int, int]:
    """Independently compute expected (prompt_tokens, completion_tokens, micro_usd) for a 499 SSE cancel."""
    from benchmark.common.reconcile import UsageContract
    from serving.utils.tokens import (
        INLINE_ESTIMATE_MAX_CHARS,
        estimate_prompt_tokens_bounded,
        estimate_texts_tokens_bounded,
    )

    prompt_tokens = estimate_prompt_tokens_bounded(
        [{"role": "user", "content": hold_prompt_content}]
    )
    needed_frames = max(int(max_frames), (int(chars) // 8) + 2, 1)
    frames_text = "".join(f"[{i:06d}]" for i in range(needed_frames))
    completion_tokens = estimate_texts_tokens_bounded(
        [frames_text[: int(chars)]], max_chars=INLINE_ESTIMATE_MAX_CHARS
    )
    contract = UsageContract.standard_synthetic(
        frames=needed_frames,
        price_per_million=price_per_million,
    )
    expected_micro_usd = contract.expected_micro_usd(prompt_tokens, completion_tokens)
    return prompt_tokens, completion_tokens, expected_micro_usd


def audit_disconnect_wave(
    *,
    worker_id: str,
    worker_pid: int,
    hold_bench_id: str,
    blocked_bench_id: str,
    entity: tuple[str, int, str],
    inflight_block_reply: Mapping[str, Any],
    frames_before_cancel: int,
    mock_drained: Mapping[str, Any],
    logs: Sequence[Mapping[str, Any]],
    samples: Mapping[str, Any] | None,
    before_counters: Mapping[tuple[str, ...], tuple[int, int]],
    after_counters: Mapping[tuple[str, ...], tuple[int, int]],
    reservations_after: int,
    settled_ok: bool,
    probe_validation_errors: Sequence[str] = (),
    hold_prompt_content: str | None = None,
    max_frames: int = 400,
    price_per_million: str | Decimal = "1",
) -> dict[str, Any]:
    """Reconcile a mid-stream disconnect wave strictly by hold/blocked bench_id and worker PID."""
    issues: Counter[str] = Counter()
    uid, kid, proj = entity
    for err in probe_validation_errors:
        issues[f"probe:{err}"] += 1
    if not settled_ok:
        issues["disconnect_settle_failed"] += 1
    if reservations_after != 0:
        issues["disconnect_leaked_reservations"] += reservations_after
    if frames_before_cancel < 2:
        issues["insufficient_frames_before_cancel"] += 1

    # 1. Verify blocked same-PID challenger got exact 429 on this worker/PID.
    if not matches_expected_429(
        inflight_block_reply,
        expected_code="concurrency_limit_exceeded",
        expected_scope="user",
    ):
        issues["inflight_cap1_not_enforced"] += 1
    if inflight_block_reply.get("worker_id") not in (None, worker_id):
        issues["inflight_block_worker_mismatch"] += 1
    if inflight_block_reply.get("worker_pid") not in (None, worker_pid):
        issues["inflight_block_pid_mismatch"] += 1

    # 2. Verify Mock drained state & per-ID upstream events (never global counts alone).
    mock_active = mock_drained.get("active_streams")
    if not isinstance(mock_active, int) or isinstance(mock_active, bool) or mock_active != 0:
        issues["mock_active_missing_or_nonzero"] += 1
    mock_disc_cnt = mock_drained.get("client_disconnects")
    if not isinstance(mock_disc_cnt, int) or isinstance(mock_disc_cnt, bool) or mock_disc_cnt < 1:
        issues["missing_mock_disconnect"] += 1

    mock_events = mock_drained.get("events")
    if not isinstance(mock_events, (list, tuple)):
        issues["missing_mock_events"] += 1
        mock_events = []
    mock_by_bid: dict[str, list[Mapping[str, Any]]] = {}
    for ev in mock_events:
        if isinstance(ev, Mapping):
            mock_by_bid.setdefault(str(ev.get("bench_id") or ""), []).append(ev)

    hold_evs = mock_by_bid.pop(hold_bench_id, [])
    block_evs = mock_by_bid.pop(blocked_bench_id, [])
    hold_mock_frames_sent: int | None = None
    if len(hold_evs) != 1:
        issues["hold_upstream_event_count"] += 1
    else:
        hev = hold_evs[0]
        hev_status = hev.get("status")
        if not isinstance(hev_status, int) or isinstance(hev_status, bool) or hev_status != 200:
            issues["hold_upstream_wrong_status"] += 1
        if hev.get("outcome") != "cancelled":
            issues["hold_upstream_not_cancelled"] += 1
        if hev.get("stream") is not True:
            issues["hold_upstream_not_stream"] += 1
        frames_sent = hev.get("frames_sent")
        if not isinstance(frames_sent, int) or isinstance(frames_sent, bool) or frames_sent < 1:
            issues["hold_upstream_missing_or_zero_frames"] += 1
        else:
            hold_mock_frames_sent = frames_sent
        first_us = hev.get("first_content_us")
        if not isinstance(first_us, int) or isinstance(first_us, bool) or first_us < 0:
            issues["hold_upstream_missing_first_content"] += 1
    if block_evs:
        issues["blocked_reached_upstream"] += len(block_evs)
    if mock_by_bid:
        issues["unexpected_upstream_attempt"] += sum(len(v) for v in mock_by_bid.values())

    # 3. Verify probe evidence (cancelled, request_id_map, writes, charges, PID & worker_id).
    sample_map = dict(samples or {})
    writes_map = sample_map.get("writes") if isinstance(sample_map.get("writes"), Mapping) else {}
    charges_map = (
        sample_map.get("charges") if isinstance(sample_map.get("charges"), Mapping) else {}
    )
    id_map = (
        sample_map.get("request_id_map")
        if isinstance(sample_map.get("request_id_map"), Mapping)
        else {}
    )
    cancelled_map = (
        sample_map.get("cancelled") if isinstance(sample_map.get("cancelled"), Mapping) else {}
    )
    worker_attr = (
        sample_map.get("worker_attribution")
        if isinstance(sample_map.get("worker_attribution"), Mapping)
        else {}
    )
    write_worker_by_rid = (
        worker_attr.get("write_worker_by_rid")
        if isinstance(worker_attr.get("write_worker_by_rid"), Mapping)
        else {}
    )
    map_workers_by_cid = (
        worker_attr.get("map_workers_by_cid")
        if isinstance(worker_attr.get("map_workers_by_cid"), Mapping)
        else {}
    )
    charge_workers_by_cid = (
        worker_attr.get("charge_workers_by_cid")
        if isinstance(worker_attr.get("charge_workers_by_cid"), Mapping)
        else {}
    )
    cancel_workers_by_cid = (
        worker_attr.get("cancel_workers_by_cid")
        if isinstance(worker_attr.get("cancel_workers_by_cid"), Mapping)
        else {}
    )
    unattr_raw = sample_map.get("unattributed_charges")
    if isinstance(unattr_raw, int) and not isinstance(unattr_raw, bool) and unattr_raw > 0:
        issues["unattributed_charges"] += unattr_raw
    if worker_attr.get("duplicate_worker_writes"):
        issues["duplicate_worker_write"] += len(worker_attr["duplicate_worker_writes"])
    if worker_attr.get("duplicate_worker_cancels"):
        issues["duplicate_worker_cancel"] += len(worker_attr["duplicate_worker_cancels"])

    cancel_rec = cancelled_map.get(hold_bench_id)
    observed_cancel_chars: int | None = None
    if not isinstance(cancel_rec, Mapping):
        issues["missing_cancel_evidence"] += 1
    else:
        if int(cancel_rec.get("status") or 0) != 499:
            issues["cancel_wrong_status"] += 1
        if cancel_rec.get("estimated") is not True:
            issues["cancel_not_estimated"] += 1
        if cancel_rec.get("usage") is not True:
            issues["cancel_missing_usage_flag"] += 1
        chars_raw = cancel_rec.get("chars")
        if not isinstance(chars_raw, int) or isinstance(chars_raw, bool) or chars_raw <= 0:
            issues["missing_cancel_chars"] += 1
        else:
            observed_cancel_chars = chars_raw
            if hold_mock_frames_sent is not None and chars_raw > hold_mock_frames_sent * 8:
                issues["cancel_chars_exceed_mock_frames"] += 1
        if cancel_rec.get("worker_id") != worker_id:
            issues["cancel_worker_mismatch"] += 1
        if cancel_rec.get("worker_pid") != worker_pid:
            issues["cancel_pid_mismatch"] += 1

    resolved_prompt = (
        hold_prompt_content
        if hold_prompt_content is not None
        else f"[bench_id:{hold_bench_id}] disconnect cap1 slot test"
    )
    expected_prompt_tokens: int | None = None
    expected_completion_tokens: int | None = None
    expected_amount: int | None = None
    if observed_cancel_chars is not None:
        (
            expected_prompt_tokens,
            expected_completion_tokens,
            expected_amount,
        ) = estimate_disconnect_usage_and_cost(
            resolved_prompt,
            observed_cancel_chars,
            max_frames=max_frames,
            price_per_million=price_per_million,
        )
    cancel_ws = set(cancel_workers_by_cid.get(hold_bench_id) or ())
    if cancel_ws != {worker_id}:
        issues["cancel_attr_worker_mismatch"] += 1
    if blocked_bench_id in cancelled_map:
        issues["blocked_unexpected_cancel"] += 1
    for extra_cancel_cid in cancelled_map:
        if str(extra_cancel_cid) != hold_bench_id:
            issues["unexpected_cancel_evidence"] += 1

    mapped_rids = id_map.get(hold_bench_id) or []
    if not isinstance(mapped_rids, list) or len(mapped_rids) != 1:
        issues["hold_missing_request_id_map"] += 1
    map_ws = set(map_workers_by_cid.get(hold_bench_id) or ())
    if map_ws != {worker_id}:
        issues["hold_map_worker_mismatch"] += 1

    # 4. Verify DB api_logs paired by bench_id, PID, request_id, user, key, project.
    logs_by_bid: dict[str, list[Mapping[str, Any]]] = {}
    for row in logs:
        if isinstance(row, Mapping):
            logs_by_bid.setdefault(str(row.get("client") or ""), []).append(row)
    hold_logs = logs_by_bid.pop(hold_bench_id, [])
    block_logs = logs_by_bid.pop(blocked_bench_id, [])
    if logs_by_bid:
        issues["unexpected_log_row"] += sum(len(v) for v in logs_by_bid.values())

    consumed_writes: set[str] = set()
    hold_amount = 0
    hold_rid: str | None = None
    if len(hold_logs) != 1:
        issues["hold_missing_or_dup_log"] += 1
    else:
        row = hold_logs[0]
        if int(row.get("status_code") or 0) != 499:
            issues["hold_log_wrong_status"] += 1
        if row.get("estimated") is not True:
            issues["hold_log_not_estimated"] += 1
        hold_amount = int(row.get("amount") or 0)
        if hold_amount <= 0:
            issues["hold_log_nonpositive_amount"] += 1
        if expected_amount is not None:
            if hold_amount != expected_amount:
                issues["hold_log_amount_mismatch"] += 1
            raw_pt = row.get("prompt_tokens")
            raw_ct = row.get("completion_tokens")
            if (
                not isinstance(raw_pt, int)
                or isinstance(raw_pt, bool)
                or raw_pt != expected_prompt_tokens
            ):
                issues["hold_log_prompt_tokens_mismatch"] += 1
            if (
                not isinstance(raw_ct, int)
                or isinstance(raw_ct, bool)
                or raw_ct != expected_completion_tokens
            ):
                issues["hold_log_completion_tokens_mismatch"] += 1
        col_kid = row.get("col_key_id")
        col_proj = row.get("col_project_id")
        if (
            str(row.get("user_id") or "") != uid
            or str(row.get("kid") or "") != str(kid)
            or (proj and str(row.get("project_id") or "") != proj)
            or ("col_key_id" in row and (col_kid is None or str(col_kid) != str(kid)))
            or (proj and "col_project_id" in row and (col_proj is None or str(col_proj) != proj))
        ):
            issues["hold_log_identity_mismatch"] += 1
        rid = str(row.get("request_id") or "")
        hold_rid = rid or None
        if not rid or rid not in writes_map:
            issues["hold_missing_write_ack"] += 1
        else:
            consumed_writes.add(rid)
            if write_worker_by_rid.get(rid) != worker_id:
                issues["hold_write_worker_mismatch"] += 1
        if mapped_rids and rid not in mapped_rids:
            issues["hold_request_id_mismatch"] += 1

    if len(block_logs) > 1:
        issues["blocked_duplicate_log"] += len(block_logs) - 1
    for brow in block_logs:
        if int(brow.get("status_code") or 0) != 429 or int(brow.get("amount") or 0) != 0:
            issues["blocked_billed_or_wrong_log_status"] += 1
        brid = str(brow.get("request_id") or "")
        if brid and brid in writes_map:
            consumed_writes.add(brid)
            if write_worker_by_rid.get(brid) and write_worker_by_rid.get(brid) != worker_id:
                issues["blocked_write_worker_mismatch"] += 1

    for extra_rid in writes_map:
        if str(extra_rid) not in consumed_writes:
            issues["unexpected_write"] += 1

    # 5. Verify probe charges for hold_bench_id (and zero for blocked or unknown).
    hold_charges = charges_map.get(hold_bench_id) or []
    block_charges = charges_map.get(blocked_bench_id) or []
    if block_charges:
        issues["blocked_charged"] += len(block_charges)
    for extra_cid, extra_chs in charges_map.items():
        if (
            str(extra_cid) not in (hold_bench_id, blocked_bench_id)
            and isinstance(extra_chs, list)
            and extra_chs
        ):
            issues["unexpected_charge"] += len(extra_chs)

    if len(hold_charges) != 1:
        issues["hold_missing_or_dup_charge"] += 1
    else:
        ch = hold_charges[0]
        if not isinstance(ch, Mapping):
            issues["hold_charge_invalid"] += 1
        else:
            ch_amt = int(ch.get("amount") or 0)
            if expected_amount is not None:
                if ch_amt != expected_amount:
                    issues["hold_charge_amount_mismatch"] += 1
            elif hold_amount > 0 and ch_amt != hold_amount:
                issues["hold_charge_amount_mismatch"] += 1
            if (
                str(ch.get("user_id") or "") != uid
                or str(ch.get("api_key_id") or "") != str(kid)
                or (proj and str(ch.get("project_id") or "") != proj)
            ):
                issues["hold_charge_identity_mismatch"] += 1
            if ch.get("worker_id") != worker_id:
                issues["hold_charge_worker_mismatch"] += 1
            if ch.get("worker_pid") != worker_pid:
                issues["hold_charge_pid_mismatch"] += 1
            ch_rid = ch.get("request_id")
            if ch_rid is not None and hold_rid is not None and str(ch_rid) != hold_rid:
                issues["hold_charge_request_id_mismatch"] += 1
    charge_ws = set(charge_workers_by_cid.get(hold_bench_id) or ())
    if charge_ws != {worker_id}:
        issues["hold_charge_attr_worker_mismatch"] += 1

    # 6. Exact DB counter delta match against independently computed expected amount.
    observed_deltas: dict[tuple[str, str], tuple[int, int]] = {}
    for k in before_counters.keys() | after_counters.keys():
        n1, c1 = after_counters.get(k, (0, 0))
        n0, c0 = before_counters.get(k, (0, 0))
        dn, dc = n1 - n0, c1 - c0
        if dn < 0 or dc < 0:
            issues["negative_counter_delta"] += 1
        if dn != 0 or dc != 0:
            observed_deltas[(k[0], k[1])] = (dn, dc)

    expected_deltas: dict[tuple[str, str], tuple[int, int]] = {}
    if expected_amount is not None and expected_amount > 0:
        expected_deltas[("user", uid)] = (1, expected_amount)
        expected_deltas[("key", str(kid))] = (1, expected_amount)
        if proj:
            expected_deltas[("scope", f"{proj}d:")] = (1, expected_amount)
            expected_deltas[("scope", f"{proj}m:")] = (1, expected_amount)
        for k in observed_deltas.keys() | expected_deltas.keys():
            if observed_deltas.get(k, (0, 0)) != expected_deltas.get(k, (0, 0)):
                issues[f"{k[0]}_counter_mismatch"] += 1
    else:
        issues["billing_expected_amount_unknown"] += 1

    billing_mismatch_keys = {
        "hold_log_amount_mismatch",
        "hold_log_prompt_tokens_mismatch",
        "hold_log_completion_tokens_mismatch",
        "hold_log_nonpositive_amount",
        "hold_charge_amount_mismatch",
        "user_counter_mismatch",
        "key_counter_mismatch",
        "scope_counter_mismatch",
        "negative_counter_delta",
        "blocked_charged",
        "unexpected_charge",
    }
    billing_unknown_keys = {
        "billing_expected_amount_unknown",
        "missing_cancel_evidence",
        "missing_cancel_chars",
        "cancel_missing_usage_flag",
        "cancel_chars_exceed_mock_frames",
        "hold_missing_or_dup_log",
        "hold_log_identity_mismatch",
        "hold_missing_or_dup_charge",
        "hold_charge_invalid",
        "hold_charge_identity_mismatch",
        "hold_charge_worker_mismatch",
        "hold_charge_pid_mismatch",
        "hold_charge_request_id_mismatch",
        "hold_charge_attr_worker_mismatch",
        "unattributed_charges",
    }
    if any(k in issues for k in billing_mismatch_keys):
        billing_verification_status = "mismatch"
    elif expected_amount is None or any(k in issues for k in billing_unknown_keys):
        billing_verification_status = "unknown"
    else:
        billing_verification_status = "verified"

    return {
        "passed": len(issues) == 0,
        "issues": dict(issues),
        "worker_id": worker_id,
        "worker_pid": worker_pid,
        "hold_bench_id": hold_bench_id,
        "blocked_bench_id": blocked_bench_id,
        "hold_billed_micro_usd": hold_amount,
        "expected_billed_micro_usd": expected_amount,
        "expected_prompt_tokens": expected_prompt_tokens,
        "expected_completion_tokens": expected_completion_tokens,
        "observed_cancel_chars": observed_cancel_chars,
        "billing_verification_status": billing_verification_status,
        "observed_deltas": {f"{k[0]}:{k[1]}": list(v) for k, v in sorted(observed_deltas.items())},
        "reservations_after": reservations_after,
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
    expected_429_scope: str = "account",
    expected_429_window: str = "day",
    wave_audit: Mapping[str, Any] | None = None,
    reacquire_audit: Mapping[str, Any] | None = None,
    settled_ok: bool = True,
    reacquire_settled_ok: bool = True,
    reacquire_reservations_after: int = 0,
    expected_worker_ids: Sequence[str] | None = None,
    barrier: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate a multi-worker user/project/key budget contention scenario with strict evidence."""
    status_counts = Counter(int(r.get("status", 0)) for r in replies)
    admitted = status_counts.get(200, 0)
    rejected_429 = status_counts.get(429, 0)
    other_errors = sum(c for code, c in status_counts.items() if code not in (200, 429))
    issues: dict[str, Any] = {}

    if not settled_ok:
        issues["main_wave_settle_failed"] = True
    if not reacquire_settled_ok:
        issues["reacquire_wave_settle_failed"] = True
    if other_errors > 0:
        issues["unexpected_http_status"] = {
            str(k): v for k, v in sorted(status_counts.items()) if k not in (200, 429)
        }
    if reservations_after != 0:
        issues["leaked_reservations"] = reservations_after
    if reacquire_reservations_after != 0:
        issues["leaked_reacquire_reservations"] = reacquire_reservations_after

    # Verify exact 429 reason on every rejected reply even if caller did not pass wave_audit.
    bad_429 = [
        r.get("bench_id")
        for r in replies
        if int(r.get("status", 0)) == 429
        and not matches_expected_429(
            r,
            expected_code="budget_exceeded",
            expected_scope=expected_429_scope,
            expected_window=expected_429_window,
        )
    ]
    if bad_429:
        issues["wrong_429_reason"] = len(bad_429)

    # Verify post-release re-acquire succeeded on EVERY worker PID.
    reacq_wids = {
        str(r.get("worker_id")) for r in reacquire_results if int(r.get("status", 0)) == 200
    }
    reacquire_ok = bool(reacquire_results) and all(
        int(r.get("status", 0)) == 200 for r in reacquire_results
    )
    if expected_worker_ids is not None and not all(w in reacq_wids for w in expected_worker_ids):
        reacquire_ok = False
    if not reacquire_ok:
        issues["post_release_reacquire_failed"] = list(reacquire_results)

    if wave_audit is not None:
        if not wave_audit.get("passed"):
            issues["wave_audit_failed"] = dict(wave_audit.get("issues") or {})
        if admitted > 0 and int(wave_audit.get("charged_micro_usd", 0)) <= 0:
            issues["zero_charged_for_admitted"] = int(wave_audit.get("charged_micro_usd", 0))
    if reacquire_audit is not None and not reacquire_audit.get("passed"):
        issues["reacquire_audit_failed"] = dict(reacquire_audit.get("issues") or {})

    if barrier is not None:
        if barrier.get("reached") is not True:
            issues["holder_barrier_not_reached"] = dict(barrier)
        if accounting_mode == "shared":
            obs_res = barrier.get("observed_db_reservations")
            if not isinstance(obs_res, int) or obs_res < expected_global_cap:
                issues["shared_barrier_db_reservations_insufficient"] = dict(barrier)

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
        if rejected_429 != len(replies) - admitted or rejected_429 < 1:
            issues["unexpected_rejection_count"] = {
                "rejected_429": rejected_429,
                "expected": len(replies) - admitted,
            }
        if spent_delta_micro_usd <= 0 or spent_delta_micro_usd > limit_micro_usd:
            issues["spent_out_of_bounds_micro_usd"] = {
                "spent": spent_delta_micro_usd,
                "limit": limit_micro_usd,
            }
        if int(overlap.get("matched_events", 0)) != admitted:
            issues["upstream_admitted_count_mismatch"] = {
                "matched_events": overlap.get("matched_events"),
                "admitted": admitted,
            }
        if worker_count >= 2 and expected_global_cap >= 2:
            if int(overlap.get("max_overlap_count", 0)) < expected_global_cap:
                issues["insufficient_in_flight_overlap"] = dict(overlap)
            req_pids = min(expected_global_cap, worker_count)
            if int(overlap.get("max_overlap_distinct_pids", 0)) < req_pids:
                issues["no_cross_pid_overlap"] = dict(overlap)
            if overlap.get("all_holders_simultaneous") is False:
                issues["holders_not_simultaneously_overlapping"] = dict(overlap)
            if overlap.get("challenges_during_hold_overlap") is False:
                issues["challenge_outside_hold_overlap"] = dict(overlap)
    else:
        # Local accounting enforces per-process cap independently on each PID.
        scope = "process_local"
        exp_wids = (
            list(expected_worker_ids)
            if expected_worker_ids is not None
            else sorted({str(r.get("worker_id")) for r in replies if r.get("worker_id")})
        )
        adm_by_w: dict[str, int] = dict.fromkeys(exp_wids, 0)
        rej_by_w: dict[str, int] = dict.fromkeys(exp_wids, 0)
        for r in replies:
            wid = str(r.get("worker_id", ""))
            st = int(r.get("status", 0))
            if st == 200:
                adm_by_w[wid] = adm_by_w.get(wid, 0) + 1
            elif st == 429:
                rej_by_w[wid] = rej_by_w.get(wid, 0) + 1
        for wid in exp_wids:
            if adm_by_w.get(wid, 0) != expected_global_cap:
                issues[f"local_per_worker_admitted_mismatch:{wid}"] = {
                    "admitted": adm_by_w.get(wid, 0),
                    "expected": expected_global_cap,
                }
            if rej_by_w.get(wid, 0) < 1:
                issues[f"local_missing_429:{wid}"] = rej_by_w.get(wid, 0)
        if int(overlap.get("matched_events", 0)) != admitted:
            issues["upstream_admitted_count_mismatch"] = {
                "matched_events": overlap.get("matched_events"),
                "admitted": admitted,
            }
        expected_local_overlap = expected_global_cap * len(exp_wids)
        if len(exp_wids) >= 2:
            if int(overlap.get("max_overlap_count", 0)) < expected_local_overlap:
                issues["insufficient_in_flight_overlap"] = dict(overlap)
            if int(overlap.get("max_overlap_distinct_pids", 0)) < len(exp_wids):
                issues["no_cross_pid_overlap"] = dict(overlap)
            if overlap.get("all_holders_simultaneous") is False:
                issues["holders_not_simultaneously_overlapping"] = dict(overlap)
            if overlap.get("challenges_during_hold_overlap") is False:
                issues["challenge_outside_hold_overlap"] = dict(overlap)
        if spent_delta_micro_usd <= 0:
            issues["zero_spent_delta"] = spent_delta_micro_usd

    return {
        "case": name,
        "accounting_mode": accounting_mode,
        "enforcement_scope": scope,
        "expected_global_cap": expected_global_cap if accounting_mode == "shared" else None,
        "expected_per_worker_cap": expected_global_cap if accounting_mode != "shared" else None,
        "expected_429": {
            "code": "budget_exceeded",
            "scope": expected_429_scope,
            "window": expected_429_window,
        },
        "limit_micro_usd": limit_micro_usd,
        "total_sent": len(replies),
        "admitted": admitted,
        "rejected_429": rejected_429,
        "status_counts": {str(k): v for k, v in sorted(status_counts.items())},
        "overlap": dict(overlap),
        "barrier": dict(barrier) if barrier is not None else None,
        "spent_delta_micro_usd": spent_delta_micro_usd,
        "reservations_after": reservations_after,
        "reacquire_reservations_after": reacquire_reservations_after,
        "settled_ok": settled_ok,
        "reacquire_settled_ok": reacquire_settled_ok,
        "reacquire_all_ok": reacquire_ok,
        "reacquire_results": list(reacquire_results),
        "wave_audit": dict(wave_audit) if wave_audit is not None else None,
        "reacquire_audit": dict(reacquire_audit) if reacquire_audit is not None else None,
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
    wave_audit: Mapping[str, Any] | None = None,
    reacquire_audit: Mapping[str, Any] | None = None,
    settled_ok: bool = True,
    reacquire_settled_ok: bool = True,
    reacquire_reservations_after: int = 0,
    barrier: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate a process-local user or project concurrency cap across W worker PIDs."""
    admitted_per_worker: dict[str, int] = dict.fromkeys(expected_worker_ids, 0)
    rejected_per_worker: dict[str, int] = dict.fromkeys(expected_worker_ids, 0)
    other_errors = 0
    bad_429 = 0

    for r in replies:
        wid = str(r.get("worker_id", ""))
        status = int(r.get("status", 0))
        if status == 200:
            admitted_per_worker[wid] = admitted_per_worker.get(wid, 0) + 1
        elif status == 429:
            rejected_per_worker[wid] = rejected_per_worker.get(wid, 0) + 1
            if not matches_expected_429(
                r,
                expected_code="concurrency_limit_exceeded",
                expected_scope=dimension,
            ):
                bad_429 += 1
        else:
            other_errors += 1

    issues: dict[str, Any] = {}
    if not settled_ok:
        issues["main_wave_settle_failed"] = True
    if not reacquire_settled_ok:
        issues["reacquire_wave_settle_failed"] = True
    if other_errors > 0:
        issues["unexpected_http_errors"] = other_errors
    if bad_429 > 0:
        issues["wrong_429_reason"] = bad_429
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

    if barrier is not None and barrier.get("reached") is not True:
        issues["holder_barrier_not_reached"] = dict(barrier)

    total_admitted = sum(admitted_per_worker.values())
    if int(overlap.get("matched_events", 0)) != total_admitted:
        issues["upstream_admitted_count_mismatch"] = {
            "matched_events": overlap.get("matched_events"),
            "admitted": total_admitted,
        }
    expected_total_overlap = per_worker_cap * len(expected_worker_ids)
    if len(expected_worker_ids) >= 2:
        if int(overlap.get("max_overlap_count", 0)) < expected_total_overlap:
            issues["insufficient_in_flight_overlap"] = dict(overlap)
        if int(overlap.get("max_overlap_distinct_pids", 0)) < len(expected_worker_ids):
            issues["no_cross_pid_overlap"] = dict(overlap)
        if overlap.get("all_holders_simultaneous") is False:
            issues["holders_not_simultaneously_overlapping"] = dict(overlap)
        if overlap.get("challenges_during_hold_overlap") is False:
            issues["challenge_outside_hold_overlap"] = dict(overlap)
    if reservations_after != 0:
        issues["leaked_reservations"] = reservations_after
    if reacquire_reservations_after != 0:
        issues["leaked_reacquire_reservations"] = reacquire_reservations_after

    reacq_wids = {
        str(r.get("worker_id")) for r in reacquire_results if int(r.get("status", 0)) == 200
    }
    reacquire_ok = (
        bool(reacquire_results)
        and all(int(r.get("status", 0)) == 200 for r in reacquire_results)
        and all(w in reacq_wids for w in expected_worker_ids)
    )
    if not reacquire_ok:
        issues["post_release_reacquire_failed"] = list(reacquire_results)

    if wave_audit is not None and not wave_audit.get("passed"):
        issues["wave_audit_failed"] = dict(wave_audit.get("issues") or {})
    if reacquire_audit is not None and not reacquire_audit.get("passed"):
        issues["reacquire_audit_failed"] = dict(reacquire_audit.get("issues") or {})

    return {
        "case": name,
        "dimension": dimension,
        "enforcement_scope": "process_local",
        "expected_429": {"code": "concurrency_limit_exceeded", "scope": dimension},
        "per_worker_cap": per_worker_cap,
        "admitted_per_worker": admitted_per_worker,
        "rejected_429_per_worker": rejected_per_worker,
        "overlap": dict(overlap),
        "barrier": dict(barrier) if barrier is not None else None,
        "reservations_after": reservations_after,
        "reacquire_reservations_after": reacquire_reservations_after,
        "settled_ok": settled_ok,
        "reacquire_settled_ok": reacquire_settled_ok,
        "reacquire_all_ok": reacquire_ok,
        "reacquire_results": list(reacquire_results),
        "wave_audit": dict(wave_audit) if wave_audit is not None else None,
        "reacquire_audit": dict(reacquire_audit) if reacquire_audit is not None else None,
        "passed": len(issues) == 0,
        "issues": issues,
    }


def evaluate_disconnect_slot_release_case(
    *,
    per_worker_results: Sequence[Mapping[str, Any]],
    expected_worker_ids: Sequence[str],
) -> dict[str, Any]:
    """Evaluate per-PID cap=1 in-flight block, mid-stream cancel, slot release, and re-acquire."""
    issues: dict[str, Any] = {}
    by_wid = {str(r.get("worker_id")): dict(r) for r in per_worker_results}
    for wid in expected_worker_ids:
        rec = by_wid.get(wid)
        if rec is None:
            issues[f"missing_worker_disconnect_check:{wid}"] = True
            continue
        w_issues: list[str] = []
        if int(rec.get("frames_before_cancel", 0)) < 2:
            w_issues.append(f"frames_before_cancel={rec.get('frames_before_cancel')}")
        blocked = rec.get("inflight_block_reply") or {}
        if not matches_expected_429(
            blocked,
            expected_code="concurrency_limit_exceeded",
            expected_scope="user",
        ):
            w_issues.append(
                f"inflight_cap1_not_enforced(status={blocked.get('status')},parsed={blocked.get('parsed_429')})"
            )
        if int(rec.get("inflight_block_upstream_events", 0)) != 0:
            w_issues.append("inflight_block_reached_upstream")
        if int(rec.get("inflight_block_charges", 0)) != 0:
            w_issues.append("inflight_block_charged")
        if not rec.get("disconnect_settled_ok"):
            w_issues.append("disconnect_settle_failed")
        disc_audit = rec.get("disconnect_audit")
        if not isinstance(disc_audit, Mapping):
            w_issues.append("missing_disconnect_audit")
        elif not disc_audit.get("passed"):
            w_issues.append(f"disconnect_audit_failed({dict(disc_audit.get('issues') or {})})")
        reacq = rec.get("reacquire_reply") or {}
        if int(reacq.get("status", 0)) != 200:
            w_issues.append(f"reacquire_status={reacq.get('status')}")
        if not rec.get("reacquire_settled_ok"):
            w_issues.append("reacquire_settle_failed")
        if int(rec.get("reacquire_reservations_after", -1)) != 0:
            w_issues.append(
                f"reacquire_reservations_after={rec.get('reacquire_reservations_after')}"
            )
        if not (rec.get("reacquire_audit") or {}).get("passed"):
            w_issues.append("reacquire_audit_failed")
        post = rec.get("post_reacquire_probe_reply") or {}
        if int(post.get("status", 0)) != 200:
            w_issues.append(f"post_reacquire_slot_leaked(status={post.get('status')})")
        if not rec.get("post_reacquire_settled_ok"):
            w_issues.append("post_reacquire_settle_failed")
        if int(rec.get("post_reacquire_reservations_after", -1)) != 0:
            w_issues.append(
                f"post_reacquire_reservations_after={rec.get('post_reacquire_reservations_after')}"
            )
        if not (rec.get("post_reacquire_audit") or {}).get("passed"):
            w_issues.append("post_reacquire_audit_failed")
        if w_issues:
            issues[wid] = w_issues
            rec["passed"] = False
        else:
            rec["passed"] = True

    return {
        "case": "disconnect_slot_release_per_worker",
        "dimension": "user_concurrency_and_stream_cancel",
        "enforcement_scope": "process_local",
        "per_worker": [by_wid[w] for w in expected_worker_ids if w in by_wid],
        "passed": len(issues) == 0,
        "issues": issues,
    }


async def _wait_cluster_settled(
    cluster: WorkerCluster,
    mock_url: str,
    *,
    expected_accounting_mode: str,
    expected_config_version: str = "v1",
    expect_ledger_activity: bool = False,
    active_billing_worker_ids: Sequence[str] | None = None,
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    """Wait until Mock and EVERY worker PID pass strict drain, ledger, pool, and identity checks."""
    t0 = time.monotonic()
    deadline = t0 + timeout_s
    roster = cluster.expected_roster()
    billing_wids = (
        list(dict.fromkeys(str(w) for w in active_billing_worker_ids))
        if active_billing_worker_ids is not None
        else None
    )
    sticky_val_errs: list[str] = []
    last_errors: list[str] = []
    last_progs: dict[str, Any] = {}
    last_tels: dict[str, Any] = {}
    last_mock: dict[str, Any] = {}

    while time.monotonic() < deadline:
        errors: list[str] = []
        last_mock = await asyncio.to_thread(
            harness._http_json, f"{mock_url}/__mock__/stats", timeout=5.0
        )
        m_act = last_mock.get("active_streams")
        m_inf = last_mock.get("in_flight")
        if not (isinstance(m_act, int) and not isinstance(m_act, bool)):
            errors.append("mock_missing_active_streams")
        elif m_act != 0:
            errors.append(f"mock_not_idle(active={m_act})")
        if not (isinstance(m_inf, int) and not isinstance(m_inf, bool)):
            errors.append("mock_missing_in_flight")
        elif m_inf != 0:
            errors.append(f"mock_not_idle(in_flight={m_inf})")

        if not errors:
            last_progs, p_errs, _ = await asyncio.to_thread(cluster.progress_all, phase="drain")
            for wid, err in p_errs.items():
                errors.append(f"progress_error:{wid}({err})")
            p_val = validate_worker_snapshots(
                expected_workers=roster,
                snapshots_by_worker=last_progs,
                expected_accounting_mode=expected_accounting_mode,
                stage="settle_progress",
            )
            if p_val["reasons"]:
                sticky_val_errs.extend(p_val["reasons"])
            errors.extend(p_val["reasons"])
            if not errors:
                for w in cluster.workers:
                    p = last_progs.get(w.worker_id) or {}
                    logs_obj = p.get("logs")
                    if not (isinstance(logs_obj, dict) and logs_obj.get("finished") is True):
                        errors.append(f"logs_not_finished:{w.worker_id}")
                    res_val = p.get("reserved")
                    if not (isinstance(res_val, int) and not isinstance(res_val, bool)):
                        errors.append(f"missing_reserved:{w.worker_id}")
                    elif res_val != 0:
                        errors.append(f"reserved_nonzero:{w.worker_id}={res_val}")
                    ledgers = p.get("ledgers")
                    if not isinstance(ledgers, list):
                        errors.append(f"missing_ledgers:{w.worker_id}")
                    else:
                        if billing_wids is not None and w.worker_id in billing_wids and not ledgers:
                            errors.append(f"missing_active_ledger:{w.worker_id}")
                        for lg in ledgers:
                            if not (
                                isinstance(lg, dict)
                                and lg.get("finished") is True
                                and lg.get("confirmed") is True
                            ):
                                errors.append(f"ledger_unconfirmed:{w.worker_id}")
                if expect_ledger_activity and billing_wids is None:
                    total_ledgers = sum(
                        len((last_progs.get(w.worker_id) or {}).get("ledgers") or [])
                        for w in cluster.workers
                    )
                    if total_ledgers == 0:
                        errors.append("no_active_ledgers")

            if not errors:
                last_tels, t_errs, _ = await asyncio.to_thread(cluster.telemetry_all)
                for wid, err in t_errs.items():
                    errors.append(f"telemetry_error:{wid}({err})")
                t_val = validate_worker_snapshots(
                    expected_workers=roster,
                    snapshots_by_worker=last_tels,
                    expected_accounting_mode=expected_accounting_mode,
                    expected_config_version=expected_config_version,
                    stage="settle_telemetry",
                    require_config_version=True,
                )
                if t_val["reasons"]:
                    sticky_val_errs.extend(t_val["reasons"])
                errors.extend(t_val["reasons"])
                if not errors:
                    for w in cluster.workers:
                        tel = last_tels.get(w.worker_id) or {}
                        lq = tel.get("log_queue")
                        if not isinstance(lq, Mapping):
                            errors.append(f"missing_log_queue:{w.worker_id}")
                        else:
                            qsize = lq.get("qsize")
                            if not (isinstance(qsize, int) and not isinstance(qsize, bool)):
                                errors.append(f"missing_log_qsize:{w.worker_id}")
                            elif qsize != 0:
                                errors.append(f"log_qsize_nonzero:{w.worker_id}={qsize}")
                            if (
                                int(lq.get("dropped_window", 0)) > 0
                                or int(lq.get("failed_window", 0)) > 0
                            ):
                                errors.append(f"log_queue_drop_or_fail:{w.worker_id}")
                        up_acq = (tel.get("upstream_http") or {}).get("acquired")
                        if not (isinstance(up_acq, int) and not isinstance(up_acq, bool)):
                            errors.append(f"missing_upstream_http_acquired:{w.worker_id}")
                        elif up_acq != 0:
                            errors.append(f"upstream_http_leaked:{w.worker_id}={up_acq}")
                        req_in = ((tel.get("db_pools") or {}).get("request_pool") or {}).get(
                            "in_use"
                        )
                        if not (isinstance(req_in, int) and not isinstance(req_in, bool)):
                            errors.append(f"missing_request_pool_in_use:{w.worker_id}")
                        elif req_in != 0:
                            errors.append(f"request_pool_leaked:{w.worker_id}={req_in}")

        if not errors:
            all_errs = list(dict.fromkeys(sticky_val_errs))
            return {
                "settled": len(all_errs) == 0,
                "elapsed_s": round(time.monotonic() - t0, 4),
                "errors": all_errs,
                "mock_stats": last_mock,
            }
        last_errors = errors
        await asyncio.sleep(0.05)

    return {
        "settled": False,
        "elapsed_s": round(time.monotonic() - t0, 4),
        "errors": list(dict.fromkeys([*sticky_val_errs, *last_errors])),
        "mock_stats": last_mock,
    }


async def _wait_for_active_holders(
    *,
    mock_url: str,
    pool: asyncpg.Pool,
    expected_in_flight: int,
    check_db_reservations: bool = False,
    expected_db_reservations: int = 0,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Wait until holders are actively held at Mock (and in DB spend_reservations when shared)."""
    t0 = time.monotonic()
    deadline = t0 + timeout_s
    max_in_flight = 0
    max_db_res: int | None = 0 if check_db_reservations else None
    while time.monotonic() < deadline:
        st = await asyncio.to_thread(harness._http_json, f"{mock_url}/__mock__/stats", timeout=2.0)
        inf_raw = st.get("in_flight")
        inf = int(inf_raw) if isinstance(inf_raw, int) and not isinstance(inf_raw, bool) else 0
        if inf > max_in_flight:
            max_in_flight = inf
        if inf >= expected_in_flight:
            if not check_db_reservations:
                return {
                    "reached": True,
                    "expected_in_flight": expected_in_flight,
                    "observed_in_flight": max_in_flight,
                    "check_db_reservations": False,
                    "expected_db_reservations": 0,
                    "observed_db_reservations": None,
                    "elapsed_s": round(time.monotonic() - t0, 4),
                }
            async with pool.acquire() as conn:
                res_cnt = int(await conn.fetchval("SELECT count(*) FROM spend_reservations"))
            if max_db_res is None or res_cnt > max_db_res:
                max_db_res = res_cnt
            if res_cnt >= expected_db_reservations:
                return {
                    "reached": True,
                    "expected_in_flight": expected_in_flight,
                    "observed_in_flight": max_in_flight,
                    "check_db_reservations": True,
                    "expected_db_reservations": expected_db_reservations,
                    "observed_db_reservations": max_db_res,
                    "elapsed_s": round(time.monotonic() - t0, 4),
                }
        await asyncio.sleep(0.02)
    return {
        "reached": False,
        "expected_in_flight": expected_in_flight,
        "observed_in_flight": max_in_flight,
        "check_db_reservations": check_db_reservations,
        "expected_db_reservations": expected_db_reservations,
        "observed_db_reservations": max_db_res,
        "elapsed_s": round(time.monotonic() - t0, 4),
    }


async def _fetch_logs_since(pool: asyncpg.Pool, last_log_id: int) -> list[dict[str, Any]]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT request_id, user_id,
            key_id AS col_key_id,
            project_id AS col_project_id,
            metadata->>'api_key_id' AS kid,
            metadata->>'project_id' AS project_id,
            coalesce(metadata->>'client_request_id', metadata->>'user_agent') AS client,
            status_code, round(cost_usd * 1000000)::bigint AS amount,
            prompt_tokens, completion_tokens,
            coalesce((metadata->>'usage_estimated')::boolean, false) AS estimated
            FROM api_logs
            WHERE id > $1""",
            last_log_id,
        )
        return [dict(r) for r in rows]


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
    sent_unix_us = time.time_ns() // 1000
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
            parsed_429 = parse_429_reason(raw) if resp.status == 429 else None
            return {
                "bench_id": bench_id,
                "worker_id": worker_id,
                "worker_pid": worker_pid,
                "sent_unix_us": sent_unix_us,
                "status": resp.status,
                "parsed_429": parsed_429,
                "body_snippet": raw[:240] if resp.status != 200 else "",
            }
    except Exception as exc:
        return {
            "bench_id": bench_id,
            "worker_id": worker_id,
            "worker_pid": worker_pid,
            "sent_unix_us": sent_unix_us,
            "status": -1,
            "error": repr(exc),
        }


async def _run_and_audit_reacquire(
    *,
    session: aiohttp.ClientSession,
    pool: asyncpg.Pool,
    cluster: WorkerCluster,
    mock_url: str,
    accounting_mode: str,
    prefix: str,
    key_by_worker: Sequence[tuple[Any, str, tuple[str, int, str]]],
) -> tuple[list[dict[str, Any]], dict[str, Any], bool, int]:
    """Run one post-release re-acquire request per worker PID and fully audit it."""
    await asyncio.to_thread(harness._http_json, f"{mock_url}/__mock__/reset", method="POST")
    await asyncio.to_thread(cluster.begin_all, expected_accounting_mode=accounting_mode)
    async with pool.acquire() as conn:
        before_c = await snapshot_counters(conn, bucketed=False)
        last_id = int(await conn.fetchval("SELECT coalesce(max(id), 0) FROM api_logs"))

    replies: list[dict[str, Any]] = []
    entity_by_bid: dict[str, tuple[str, int, str]] = {}
    for w, raw_key, entity in key_by_worker:
        bid = f"{prefix}-{w.worker_id}"
        entity_by_bid[bid] = entity
        replies.append(
            await _send_chat_request(
                session,
                worker_id=w.worker_id,
                worker_pid=w.pid,
                worker_url=w.url,
                api_key=raw_key,
                bench_id=bid,
            )
        )
        # FastAPI runs reservation.release() in its dependency finally-block right after sending
        # the HTTP response; wait briefly for that release so sequential per-PID re-acquire
        # probes do not race each other when remaining budget is just above 1x min reservation.
        rel_deadline = time.monotonic() + 3.0
        while time.monotonic() < rel_deadline:
            async with pool.acquire() as conn:
                if int(await conn.fetchval("SELECT count(*) FROM spend_reservations")) == 0:
                    break
            await asyncio.sleep(0.01)
    active_billing_wids = [
        str(r["worker_id"])
        for r in replies
        if int(r.get("status", 0)) == 200 and r.get("worker_id")
    ]
    settle = await _wait_cluster_settled(
        cluster,
        mock_url,
        expected_accounting_mode=accounting_mode,
        expect_ledger_activity=True,
        active_billing_worker_ids=active_billing_wids,
    )
    drained = await asyncio.to_thread(harness._http_json, f"{mock_url}/__mock__/drain")
    s_by_w, s_errs, _ = await asyncio.to_thread(cluster.samples_all)
    merged_samples, probe_errs = merge_worker_probe_samples(
        s_by_w,
        expected_workers=cluster.expected_roster(),
        expected_accounting_mode=accounting_mode,
    )
    all_probe_errs = [*(f"samples_err:{k}({v})" for k, v in s_errs.items()), *probe_errs]
    logs = await _fetch_logs_since(pool, last_id)
    async with pool.acquire() as conn:
        after_c = await snapshot_counters(conn, bucketed=False)
        res_after = int(await conn.fetchval("SELECT count(*) FROM spend_reservations"))

    audit = audit_contention_wave(
        replies=replies,
        mock_events=drained.get("events") or [],
        logs=logs,
        samples=merged_samples,
        before_counters=before_c,
        after_counters=after_c,
        entity_by_bid=entity_by_bid,
        probe_validation_errors=all_probe_errs,
    )
    return replies, audit, bool(settle["settled"]), res_after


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
    expected_wids = [w.worker_id for w in workers]

    async def _create_user_and_key(
        tag: str,
        *,
        quota_daily_usd: float = 1000.0,
        max_concurrent: int | None = 50,
        key_budget_daily_usd: float | None = None,
        project_id: str | None = None,
        existing_uid: str | None = None,
        expected_project_budget_daily_usd: float | None = None,
        expected_project_max_concurrent: int | None = None,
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
            await op_store.update_user_fields(uid, max_concurrent_requests=max_concurrent)
        else:
            uid = existing_uid

        raw_key = generate_api_key()
        k_hash = hash_api_key(raw_key)
        k_prefix = raw_key[:12]
        await op_store.create_key(
            key_hash=k_hash,
            key_prefix=k_prefix,
            user_id=uid,
            account_id=uid,
            user_name=f"cont-{tag}",
            quota_daily_cost_usd=Decimal(str(quota_daily_usd)),
            api_key_encrypted=encrypt_api_key(raw_key),
            name=f"cont-key-{tag}",
            project_id=project_id,
            inherit_account_quota=(existing_uid is not None),
        )
        if key_budget_daily_usd is not None:
            updated = await op_store.update_key_settings(
                uid, k_prefix, {"budget_daily_usd": Decimal(str(key_budget_daily_usd))}
            )
            if updated is None:
                raise RuntimeError(f"failed to apply key budget_daily_usd for {k_prefix}")

        # Verify effective limits through the exact production auth-context lookup.
        ctx = await op_store.get_auth_context_with_spend(k_hash)
        if ctx is None:
            raise RuntimeError(
                f"created key {k_prefix} not visible via get_auth_context_with_spend"
            )
        kid = int(ctx["id"])
        pid_str = str(ctx["project_id"])
        if existing_uid is None:
            eff_daily = float(ctx["quota_daily_cost_usd"])
            if abs(eff_daily - quota_daily_usd) > 1e-6:
                raise RuntimeError(
                    f"effective account quota_daily_cost_usd mismatch for {tag}: "
                    f"expected {quota_daily_usd}, got {eff_daily}"
                )
            if max_concurrent is not None and ctx["max_concurrent_requests"] != max_concurrent:
                raise RuntimeError(
                    f"effective max_concurrent_requests mismatch for {tag}: "
                    f"expected {max_concurrent}, got {ctx['max_concurrent_requests']}"
                )
        if key_budget_daily_usd is not None:
            eff_kb = float(ctx["budget_daily_usd"])
            if abs(eff_kb - key_budget_daily_usd) > 1e-6:
                raise RuntimeError(
                    f"effective key budget_daily_usd mismatch for {tag}: "
                    f"expected {key_budget_daily_usd}, got {eff_kb}"
                )
        if expected_project_budget_daily_usd is not None:
            eff_pb = float(ctx["project_budget_daily_usd"])
            if abs(eff_pb - expected_project_budget_daily_usd) > 1e-6:
                raise RuntimeError(
                    f"effective project_budget_daily_usd mismatch for {tag}: "
                    f"expected {expected_project_budget_daily_usd}, got {eff_pb}"
                )
        if (
            expected_project_max_concurrent is not None
            and ctx["project_max_concurrent_requests"] != expected_project_max_concurrent
        ):
            raise RuntimeError(
                f"effective project_max_concurrent_requests mismatch for {tag}: "
                f"expected {expected_project_max_concurrent}, got {ctx['project_max_concurrent_requests']}"
            )
        return uid, kid, pid_str, raw_key

    async def _run_budget_case(
        *,
        case_name: str,
        cap: int,
        limit_micro_usd: int,
        expected_429_scope: str,
        spent_counter_key: tuple[str, str],
        holder_plan: list[tuple[Any, str, tuple[str, int, str]]],
        challenger_plan: list[tuple[Any, str, tuple[str, int, str]]],
        reacquire_plan: list[tuple[Any, str, tuple[str, int, str]]],
        session: aiohttp.ClientSession,
    ) -> dict[str, Any]:
        await asyncio.to_thread(harness._http_json, f"{mock_url}/__mock__/reset", method="POST")
        await asyncio.to_thread(cluster.begin_all, expected_accounting_mode=accounting_mode)
        async with pool.acquire() as conn:
            before_c = await snapshot_counters(conn, bucketed=False)
            last_id = int(await conn.fetchval("SELECT coalesce(max(id), 0) FROM api_logs"))

        req_map: dict[str, tuple[str, int]] = {}
        entity_by_bid: dict[str, tuple[str, int, str]] = {}

        # Phase A: Launch deterministic holders pinned across distinct PIDs and wait until all
        # holders are actively held at Mock (and in DB spend_reservations for shared mode).
        holder_tasks = []
        holder_bids: list[str] = []
        for idx, (w, raw_key, entity) in enumerate(holder_plan):
            bid = f"cont-{case_name}-h{idx}"
            holder_bids.append(bid)
            req_map[bid] = (w.worker_id, w.pid)
            entity_by_bid[bid] = entity
            holder_tasks.append(
                asyncio.create_task(
                    _send_chat_request(
                        session,
                        worker_id=w.worker_id,
                        worker_pid=w.pid,
                        worker_url=w.url,
                        api_key=raw_key,
                        bench_id=bid,
                        tags="[hold_ms:1000]",
                    )
                )
            )
        barrier_info = await _wait_for_active_holders(
            mock_url=mock_url,
            pool=pool,
            expected_in_flight=len(holder_plan),
            check_db_reservations=(accounting_mode == "shared"),
            expected_db_reservations=len(holder_plan),
            timeout_s=5.0,
        )

        # Phase B: Fire challengers across ALL worker PIDs while holders hold overlapping slots.
        challenger_tasks = []
        challenger_bids: list[str] = []
        for idx, (w, raw_key, entity) in enumerate(challenger_plan):
            bid = f"cont-{case_name}-c{idx}"
            challenger_bids.append(bid)
            req_map[bid] = (w.worker_id, w.pid)
            entity_by_bid[bid] = entity
            challenger_tasks.append(
                asyncio.create_task(
                    _send_chat_request(
                        session,
                        worker_id=w.worker_id,
                        worker_pid=w.pid,
                        worker_url=w.url,
                        api_key=raw_key,
                        bench_id=bid,
                    )
                )
            )

        replies = list(await asyncio.gather(*holder_tasks, *challenger_tasks))
        billing_wids = [
            str(r["worker_id"])
            for r in replies
            if int(r.get("status", 0)) == 200 and r.get("worker_id")
        ]
        settle = await _wait_cluster_settled(
            cluster,
            mock_url,
            expected_accounting_mode=accounting_mode,
            expect_ledger_activity=True,
            active_billing_worker_ids=billing_wids,
        )
        drained = await asyncio.to_thread(harness._http_json, f"{mock_url}/__mock__/drain")
        s_by_w, s_errs, _ = await asyncio.to_thread(cluster.samples_all)
        merged_samples, probe_errs = merge_worker_probe_samples(
            s_by_w,
            expected_workers=cluster.expected_roster(),
            expected_accounting_mode=accounting_mode,
        )
        all_probe_errs = [*(f"samples_err:{k}({v})" for k, v in s_errs.items()), *probe_errs]
        logs = await _fetch_logs_since(pool, last_id)
        async with pool.acquire() as conn:
            after_c = await snapshot_counters(conn, bucketed=False)
            res_after = int(await conn.fetchval("SELECT count(*) FROM spend_reservations"))

        challenger_bid_set = set(challenger_bids)
        challenge_ts = [
            int(r["sent_unix_us"])
            for r in replies
            if r.get("bench_id") in challenger_bid_set and isinstance(r.get("sent_unix_us"), int)
        ]
        overlap = compute_interval_overlap(
            drained.get("events") or [],
            req_map,
            holder_bids=holder_bids,
            challenge_sent_unix_us=challenge_ts,
        )
        spent_delta = (
            after_c.get(spent_counter_key, (0, 0))[1] - before_c.get(spent_counter_key, (0, 0))[1]
        )
        wave_audit = audit_contention_wave(
            replies=replies,
            mock_events=drained.get("events") or [],
            logs=logs,
            samples=merged_samples,
            before_counters=before_c,
            after_counters=after_c,
            entity_by_bid=entity_by_bid,
            expected_429_code="budget_exceeded",
            expected_429_scope=expected_429_scope,
            expected_429_window="day",
            probe_validation_errors=all_probe_errs,
        )

        # Phase C: Post-release re-acquire on EVERY worker PID + full reconciliation.
        reacq_replies, reacq_audit, reacq_settled, reacq_res_after = await _run_and_audit_reacquire(
            session=session,
            pool=pool,
            cluster=cluster,
            mock_url=mock_url,
            accounting_mode=accounting_mode,
            prefix=f"cont-{case_name}-reacq",
            key_by_worker=reacquire_plan,
        )
        return evaluate_shared_budget_case(
            name=case_name,
            accounting_mode=accounting_mode,
            expected_global_cap=cap,
            limit_micro_usd=limit_micro_usd,
            replies=replies,
            overlap=overlap,
            spent_delta_micro_usd=spent_delta,
            reservations_after=res_after,
            reacquire_results=reacq_replies,
            worker_count=w_count,
            expected_429_scope=expected_429_scope,
            expected_429_window="day",
            wave_audit=wave_audit,
            reacquire_audit=reacq_audit,
            settled_ok=bool(settle["settled"]),
            reacquire_settled_ok=reacq_settled,
            reacquire_reservations_after=reacq_res_after,
            expected_worker_ids=expected_wids,
            barrier=barrier_info,
        )

    results: dict[str, Any] = {}
    try:
        # 0. Verify per-PID accounting mode, distinct PIDs, generation, and config_version.
        tels, tel_errs, _ = await asyncio.to_thread(cluster.telemetry_all)
        roster_val = validate_worker_snapshots(
            expected_workers=cluster.expected_roster(),
            snapshots_by_worker=tels,
            expected_accounting_mode=accounting_mode,
            expected_config_version="v1",
            stage="startup_check",
            require_config_version=True,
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
            # 1. User daily quota contention (cap=3, $0.03 daily quota)
            # ------------------------------------------------------------------
            u1_uid, u1_kid, u1_proj, u1_key = await _create_user_and_key(
                "user-quota", quota_daily_usd=0.03, max_concurrent=50
            )
            u1_entity = (u1_uid, u1_kid, u1_proj)
            u1_holders = (
                [(workers[i % w_count], u1_key, u1_entity) for i in range(3)]
                if accounting_mode == "shared"
                else [(w, u1_key, u1_entity) for w in workers for _ in range(3)]
            )
            u1_challengers = [(w, u1_key, u1_entity) for w in workers for _ in range(2)]
            u1_reacq = [(w, u1_key, u1_entity) for w in workers]
            results["user_daily_quota"] = await _run_budget_case(
                case_name="user_daily_quota",
                cap=3,
                limit_micro_usd=30_000,
                expected_429_scope="account",
                spent_counter_key=("user", u1_uid),
                holder_plan=u1_holders,
                challenger_plan=u1_challengers,
                reacquire_plan=u1_reacq,
                session=session,
            )

            # ------------------------------------------------------------------
            # 2. Project daily budget contention (cap=3, $0.03 project daily budget,
            #    distinct keys sharing one project, generous user quota & concurrency)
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
            await op_store.update_user_fields(p_owner_uid, max_concurrent_requests=50)
            proj_id = f"proj_b_{secrets.token_hex(4)}"
            await op_store.create_project(
                project_id=proj_id,
                user_id=p_owner_uid,
                name="Contention Project Budget",
                budget_daily_usd=Decimal("0.03"),
            )
            proj_keys: list[tuple[str, tuple[str, int, str]]] = []
            for k_idx in range(max(4, w_count * 2)):
                uid_k, kid_k, pid_k, k_raw = await _create_user_and_key(
                    f"proj-b-k{k_idx}",
                    existing_uid=p_owner_uid,
                    quota_daily_usd=100000.0,
                    project_id=proj_id,
                    expected_project_budget_daily_usd=0.03,
                )
                if k_idx == 0:
                    # Explicitly set account daily quota to 100000 so user quota never masks project.
                    await op_store.update_key(p_owner_uid, quota_daily_cost_usd=Decimal("100000"))
                proj_keys.append((k_raw, (uid_k, kid_k, pid_k)))

            pb_holders = (
                [
                    (
                        workers[i % w_count],
                        proj_keys[i % len(proj_keys)][0],
                        proj_keys[i % len(proj_keys)][1],
                    )
                    for i in range(3)
                ]
                if accounting_mode == "shared"
                else [
                    (
                        w,
                        proj_keys[(wi * 3 + s) % len(proj_keys)][0],
                        proj_keys[(wi * 3 + s) % len(proj_keys)][1],
                    )
                    for wi, w in enumerate(workers)
                    for s in range(3)
                ]
            )
            pb_challengers = [
                (
                    w,
                    proj_keys[(wi + s) % len(proj_keys)][0],
                    proj_keys[(wi + s) % len(proj_keys)][1],
                )
                for wi, w in enumerate(workers)
                for s in range(2)
            ]
            pb_reacq = [
                (w, proj_keys[wi % len(proj_keys)][0], proj_keys[wi % len(proj_keys)][1])
                for wi, w in enumerate(workers)
            ]
            results["project_daily_budget"] = await _run_budget_case(
                case_name="project_daily_budget",
                cap=3,
                limit_micro_usd=30_000,
                expected_429_scope="project",
                spent_counter_key=("scope", f"{proj_id}d:"),
                holder_plan=pb_holders,
                challenger_plan=pb_challengers,
                reacquire_plan=pb_reacq,
                session=session,
            )

            # ------------------------------------------------------------------
            # 3. Key daily budget contention (cap=2, $0.02 key daily budget)
            # ------------------------------------------------------------------
            k_uid, k_kid, k_proj, k_raw = await _create_user_and_key(
                "key-budget",
                quota_daily_usd=100000.0,
                max_concurrent=50,
                key_budget_daily_usd=0.02,
            )
            k_entity = (k_uid, k_kid, k_proj)
            kb_holders = (
                [(workers[i % w_count], k_raw, k_entity) for i in range(2)]
                if accounting_mode == "shared"
                else [(w, k_raw, k_entity) for w in workers for _ in range(2)]
            )
            kb_challengers = [(w, k_raw, k_entity) for w in workers for _ in range(2)]
            kb_reacq = [(w, k_raw, k_entity) for w in workers]
            results["key_daily_budget"] = await _run_budget_case(
                case_name="key_daily_budget",
                cap=2,
                limit_micro_usd=20_000,
                expected_429_scope="key",
                spent_counter_key=("key", str(k_kid)),
                holder_plan=kb_holders,
                challenger_plan=kb_challengers,
                reacquire_plan=kb_reacq,
                session=session,
            )

            # ------------------------------------------------------------------
            # 4 & 5. Process-local concurrency caps (user cap=2, project cap=2)
            # ------------------------------------------------------------------
            async def _run_concurrency_case(
                *,
                case_name: str,
                dimension: str,
                per_worker_cap: int,
                holder_plan: list[tuple[Any, str, tuple[str, int, str]]],
                challenger_plan: list[tuple[Any, str, tuple[str, int, str]]],
                reacquire_plan: list[tuple[Any, str, tuple[str, int, str]]],
            ) -> dict[str, Any]:
                await asyncio.to_thread(
                    harness._http_json, f"{mock_url}/__mock__/reset", method="POST"
                )
                await asyncio.to_thread(cluster.begin_all, expected_accounting_mode=accounting_mode)
                async with pool.acquire() as conn:
                    before_c = await snapshot_counters(conn, bucketed=False)
                    last_id = int(await conn.fetchval("SELECT coalesce(max(id), 0) FROM api_logs"))

                req_map: dict[str, tuple[str, int]] = {}
                entity_by_bid: dict[str, tuple[str, int, str]] = {}
                h_tasks = []
                h_bids: list[str] = []
                for idx, (w, raw_key, entity) in enumerate(holder_plan):
                    bid = f"cont-{case_name}-h{idx}"
                    h_bids.append(bid)
                    req_map[bid] = (w.worker_id, w.pid)
                    entity_by_bid[bid] = entity
                    h_tasks.append(
                        asyncio.create_task(
                            _send_chat_request(
                                session,
                                worker_id=w.worker_id,
                                worker_pid=w.pid,
                                worker_url=w.url,
                                api_key=raw_key,
                                bench_id=bid,
                                tags="[hold_ms:1000]",
                            )
                        )
                    )
                barrier_info = await _wait_for_active_holders(
                    mock_url=mock_url,
                    pool=pool,
                    expected_in_flight=len(holder_plan),
                    check_db_reservations=False,
                    timeout_s=5.0,
                )
                c_tasks = []
                c_bids: list[str] = []
                for idx, (w, raw_key, entity) in enumerate(challenger_plan):
                    bid = f"cont-{case_name}-c{idx}"
                    c_bids.append(bid)
                    req_map[bid] = (w.worker_id, w.pid)
                    entity_by_bid[bid] = entity
                    c_tasks.append(
                        asyncio.create_task(
                            _send_chat_request(
                                session,
                                worker_id=w.worker_id,
                                worker_pid=w.pid,
                                worker_url=w.url,
                                api_key=raw_key,
                                bench_id=bid,
                            )
                        )
                    )
                replies = list(await asyncio.gather(*h_tasks, *c_tasks))
                billing_wids = [
                    str(r["worker_id"])
                    for r in replies
                    if int(r.get("status", 0)) == 200 and r.get("worker_id")
                ]
                settle = await _wait_cluster_settled(
                    cluster,
                    mock_url,
                    expected_accounting_mode=accounting_mode,
                    expect_ledger_activity=True,
                    active_billing_worker_ids=billing_wids,
                )
                drained = await asyncio.to_thread(harness._http_json, f"{mock_url}/__mock__/drain")
                s_by_w, s_errs, _ = await asyncio.to_thread(cluster.samples_all)
                merged_samples, probe_errs = merge_worker_probe_samples(
                    s_by_w,
                    expected_workers=cluster.expected_roster(),
                    expected_accounting_mode=accounting_mode,
                )
                all_probe_errs = [
                    *(f"samples_err:{k}({v})" for k, v in s_errs.items()),
                    *probe_errs,
                ]
                logs = await _fetch_logs_since(pool, last_id)
                async with pool.acquire() as conn:
                    after_c = await snapshot_counters(conn, bucketed=False)
                    res_after = int(await conn.fetchval("SELECT count(*) FROM spend_reservations"))

                c_bid_set = set(c_bids)
                c_ts = [
                    int(r["sent_unix_us"])
                    for r in replies
                    if r.get("bench_id") in c_bid_set and isinstance(r.get("sent_unix_us"), int)
                ]
                overlap = compute_interval_overlap(
                    drained.get("events") or [],
                    req_map,
                    holder_bids=h_bids,
                    challenge_sent_unix_us=c_ts,
                )
                wave_audit = audit_contention_wave(
                    replies=replies,
                    mock_events=drained.get("events") or [],
                    logs=logs,
                    samples=merged_samples,
                    before_counters=before_c,
                    after_counters=after_c,
                    entity_by_bid=entity_by_bid,
                    expected_429_code="concurrency_limit_exceeded",
                    expected_429_scope=dimension,
                    probe_validation_errors=all_probe_errs,
                )
                (
                    reacq_replies,
                    reacq_audit,
                    reacq_settled,
                    reacq_res_after,
                ) = await _run_and_audit_reacquire(
                    session=session,
                    pool=pool,
                    cluster=cluster,
                    mock_url=mock_url,
                    accounting_mode=accounting_mode,
                    prefix=f"cont-{case_name}-reacq",
                    key_by_worker=reacquire_plan,
                )
                return evaluate_process_local_concurrency_case(
                    name=case_name,
                    dimension=dimension,
                    per_worker_cap=per_worker_cap,
                    replies=replies,
                    overlap=overlap,
                    reservations_after=res_after,
                    reacquire_results=reacq_replies,
                    expected_worker_ids=expected_wids,
                    wave_audit=wave_audit,
                    reacquire_audit=reacq_audit,
                    settled_ok=bool(settle["settled"]),
                    reacquire_settled_ok=reacq_settled,
                    reacquire_reservations_after=reacq_res_after,
                    barrier=barrier_info,
                )

            # 4. User concurrency cap=2 per worker
            uc_uid, uc_kid, uc_proj, uc_key = await _create_user_and_key(
                "user-conc", quota_daily_usd=100000.0, max_concurrent=2
            )
            uc_entity = (uc_uid, uc_kid, uc_proj)
            results["user_concurrency"] = await _run_concurrency_case(
                case_name="user_concurrency",
                dimension="user",
                per_worker_cap=2,
                holder_plan=[(w, uc_key, uc_entity) for w in workers for _ in range(2)],
                challenger_plan=[(w, uc_key, uc_entity) for w in workers],
                reacquire_plan=[(w, uc_key, uc_entity) for w in workers],
            )

            # 5. Project concurrency cap=2 per worker (user cap=50 so user never masks project)
            pc_owner_uid = generate_ulid()
            await op_store.create_user(
                user_id=pc_owner_uid,
                email=f"cont-proj-conc-{pc_owner_uid[-6:]}@bench.local",
                password_hash=dummy_pw,
                user_name="cont-proj-conc",
                email_verified=True,
                status="active",
            )
            await op_store.update_user_fields(pc_owner_uid, max_concurrent_requests=50)
            pc_proj_id = f"proj_c_{secrets.token_hex(4)}"
            await op_store.create_project(
                project_id=pc_proj_id,
                user_id=pc_owner_uid,
                name="Contention Project Concurrency",
                max_concurrent_requests=2,
            )
            pc_keys: list[tuple[str, tuple[str, int, str]]] = []
            for k_idx in range(3 * w_count):
                uid_k, kid_k, pid_k, k_raw = await _create_user_and_key(
                    f"proj-c-k{k_idx}",
                    existing_uid=pc_owner_uid,
                    quota_daily_usd=100000.0,
                    project_id=pc_proj_id,
                    expected_project_max_concurrent=2,
                )
                if k_idx == 0:
                    await op_store.update_key(pc_owner_uid, quota_daily_cost_usd=Decimal("100000"))
                pc_keys.append((k_raw, (uid_k, kid_k, pid_k)))
            results["project_concurrency"] = await _run_concurrency_case(
                case_name="project_concurrency",
                dimension="project",
                per_worker_cap=2,
                holder_plan=[
                    (w, pc_keys[wi * 3 + s][0], pc_keys[wi * 3 + s][1])
                    for wi, w in enumerate(workers)
                    for s in range(2)
                ],
                challenger_plan=[
                    (w, pc_keys[wi * 3 + 2][0], pc_keys[wi * 3 + 2][1])
                    for wi, w in enumerate(workers)
                ],
                reacquire_plan=[
                    (w, pc_keys[wi * 3][0], pc_keys[wi * 3][1]) for wi, w in enumerate(workers)
                ],
            )

            # ------------------------------------------------------------------
            # 6. Disconnect slot-release proof (cap=1 per PID):
            #    hold stream -> verify same-PID 429 block -> cancel stream ->
            #    verify upstream close + 499 billing/log + release ->
            #    re-acquire on same PID -> verify final slot release with 2nd probe!
            # ------------------------------------------------------------------
            dc_uid, dc_kid, dc_proj, dc_key = await _create_user_and_key(
                "disc-cap1", quota_daily_usd=100000.0, max_concurrent=1
            )
            dc_entity = (dc_uid, dc_kid, dc_proj)
            per_worker_disc: list[dict[str, Any]] = []
            for w in workers:
                await asyncio.to_thread(
                    harness._http_json, f"{mock_url}/__mock__/reset", method="POST"
                )
                await asyncio.to_thread(cluster.begin_all, expected_accounting_mode=accounting_mode)
                async with pool.acquire() as conn:
                    before_c = await snapshot_counters(conn, bucketed=False)
                    last_id = int(await conn.fetchval("SELECT coalesce(max(id), 0) FROM api_logs"))

                bid_hold = f"cont-disc-hold-{w.worker_id}"
                bid_blocked = f"cont-disc-block-{w.worker_id}"
                hold_prompt_content = f"[bench_id:{bid_hold}] disconnect cap1 slot test"
                frames_seen = 0
                inflight_block_reply: dict[str, Any] = {}
                try:
                    async with session.post(
                        f"{w.url}/v1/chat/completions",
                        json={
                            "model": harness.BENCH_MODEL_ID,
                            "stream": True,
                            "stream_options": {"include_usage": True},
                            "max_tokens": 64,
                            "messages": [
                                {
                                    "role": "user",
                                    "content": hold_prompt_content,
                                }
                            ],
                        },
                        headers={
                            "Authorization": f"Bearer {dc_key}",
                            "X-Request-ID": bid_hold,
                            "User-Agent": bid_hold,
                        },
                        timeout=aiohttp.ClientTimeout(total=15.0),
                    ) as resp:
                        if resp.status == 200:
                            async for raw_line in resp.content:
                                line = raw_line.decode("utf-8", errors="ignore").strip()
                                if line.startswith("data:") and "[DONE]" not in line:
                                    frames_seen += 1
                                    if frames_seen == 1:
                                        # While bid_hold actively holds the cap=1 slot on PID w,
                                        # send bid_blocked to the SAME PID w -> must get 429!
                                        inflight_block_reply = await _send_chat_request(
                                            session,
                                            worker_id=w.worker_id,
                                            worker_pid=w.pid,
                                            worker_url=w.url,
                                            api_key=dc_key,
                                            bench_id=bid_blocked,
                                        )
                                    if frames_seen >= 2:
                                        resp.close()
                                        break
                except Exception:
                    pass

                disc_settle = await _wait_cluster_settled(
                    cluster,
                    mock_url,
                    expected_accounting_mode=accounting_mode,
                    expect_ledger_activity=True,
                    active_billing_worker_ids=[w.worker_id],
                )
                drained_disc = await asyncio.to_thread(
                    harness._http_json, f"{mock_url}/__mock__/drain"
                )
                s_by_w, s_errs, _ = await asyncio.to_thread(cluster.samples_all)
                merged_disc, probe_errs = merge_worker_probe_samples(
                    s_by_w,
                    expected_workers=cluster.expected_roster(),
                    expected_accounting_mode=accounting_mode,
                )
                all_disc_probe_errs = [
                    *(f"samples_err:{k}({v})" for k, v in s_errs.items()),
                    *probe_errs,
                ]
                logs_disc = await _fetch_logs_since(pool, last_id)
                async with pool.acquire() as conn:
                    after_c = await snapshot_counters(conn, bucketed=False)
                    disc_res_after = int(
                        await conn.fetchval("SELECT count(*) FROM spend_reservations")
                    )

                mock_evs_disc = drained_disc.get("events") or []
                block_evs = [e for e in mock_evs_disc if e.get("bench_id") == bid_blocked]
                block_charges = (merged_disc.get("charges") or {}).get(bid_blocked) or []
                disc_audit = audit_disconnect_wave(
                    worker_id=w.worker_id,
                    worker_pid=w.pid,
                    hold_bench_id=bid_hold,
                    blocked_bench_id=bid_blocked,
                    entity=dc_entity,
                    inflight_block_reply=inflight_block_reply,
                    frames_before_cancel=frames_seen,
                    mock_drained=drained_disc,
                    logs=logs_disc,
                    samples=merged_disc,
                    before_counters=before_c,
                    after_counters=after_c,
                    reservations_after=disc_res_after,
                    settled_ok=bool(disc_settle["settled"]),
                    probe_validation_errors=all_disc_probe_errs,
                    hold_prompt_content=hold_prompt_content,
                    max_frames=400,
                    price_per_million="1",
                )

                # Step 2: Re-acquire slot on the SAME PID w + full audit.
                (
                    reacq_replies,
                    reacq_audit,
                    reacq_settled,
                    reacq_res_after,
                ) = await _run_and_audit_reacquire(
                    session=session,
                    pool=pool,
                    cluster=cluster,
                    mock_url=mock_url,
                    accounting_mode=accounting_mode,
                    prefix=f"cont-disc-reacq-{w.worker_id}",
                    key_by_worker=[(w, dc_key, dc_entity)],
                )
                # Step 3: Post-reacquire probe on the SAME PID w to prove re-acquired slot released.
                (
                    post_replies,
                    post_audit,
                    post_settled,
                    post_res_after,
                ) = await _run_and_audit_reacquire(
                    session=session,
                    pool=pool,
                    cluster=cluster,
                    mock_url=mock_url,
                    accounting_mode=accounting_mode,
                    prefix=f"cont-disc-post-{w.worker_id}",
                    key_by_worker=[(w, dc_key, dc_entity)],
                )
                per_worker_disc.append(
                    {
                        "worker_id": w.worker_id,
                        "worker_pid": w.pid,
                        "frames_before_cancel": frames_seen,
                        "inflight_block_reply": inflight_block_reply,
                        "inflight_block_upstream_events": len(block_evs),
                        "inflight_block_charges": len(block_charges),
                        "disconnect_settled_ok": bool(disc_settle["settled"]),
                        "mock_disconnects": int(drained_disc.get("client_disconnects", 0)),
                        "mock_active_after": int(drained_disc.get("active_streams", -1)),
                        "disconnect_reservations_after": disc_res_after,
                        "disconnect_audit": disc_audit,
                        "disconnect_billed_micro_usd": disc_audit["hold_billed_micro_usd"],
                        "reacquire_reply": reacq_replies[0] if reacq_replies else {},
                        "reacquire_settled_ok": reacq_settled,
                        "reacquire_reservations_after": reacq_res_after,
                        "reacquire_audit": reacq_audit,
                        "post_reacquire_probe_reply": post_replies[0] if post_replies else {},
                        "post_reacquire_settled_ok": post_settled,
                        "post_reacquire_reservations_after": post_res_after,
                        "post_reacquire_audit": post_audit,
                    }
                )

            results["disconnect_slot_release_per_worker"] = evaluate_disconnect_slot_release_case(
                per_worker_results=per_worker_disc,
                expected_worker_ids=expected_wids,
            )
    finally:
        await pool.close()

    all_passed = all(bool(case.get("passed")) for case in results.values())
    return {
        "schema_version": 1,
        "workers": w_count,
        "accounting_mode": accounting_mode,
        "workers_roster": cluster.expected_roster(),
        "all_passed": all_passed,
        "cases": results,
    }


def run_contention_suite(
    *,
    workers: int = 2,
    accounting_mode: str = "shared",
    db_mode: str = "private-tmpfs",
    cpu_plan: Any = None,
    engine_bin: Path | None = None,
    allow_stale_engine: bool = False,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """Boot an isolated multi-worker cluster + private PG + Go Mock and run all contention checks."""
    if workers < 2:
        raise ConfigError("contention suite requires workers >= 2")
    if accounting_mode not in ("shared", "local"):
        raise ConfigError(f"unsupported accounting_mode {accounting_mode!r}")

    plan = cpu_plan if cpu_plan is not None else auto_shared_cpu_plan()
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
    mock_ns = argparse.Namespace(ttft_ms=5.0, frame_interval_ms=25.0, frames=400)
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
                config_version="v1",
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

    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for ``python -m benchmark.common.contention``."""
    p = argparse.ArgumentParser(
        description="Run multi-worker shared-state contention and slot-release checks"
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

    plan = load_cpu_plan(args.cpu_plan) if args.cpu_plan is not None else None
    report = run_contention_suite(
        workers=args.workers,
        accounting_mode=args.accounting,
        db_mode=args.db_mode,
        cpu_plan=plan,
        engine_bin=args.engine_bin,
        allow_stale_engine=args.allow_stale_engine,
        output_path=args.output,
    )
    print(json.dumps(report, indent=2))
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
