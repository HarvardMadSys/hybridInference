"""Evidence-based routing assertions and counterexample detection for PR 6.

Every assertion relies strictly on runtime evidence from live gateway ``/__bench__/routing``
snapshots, Go Mock ``/__mock__/events`` + ``/__mock__/stats``, Go/HTTP client provenance &
worker attribution records, PostgreSQL ``api_logs``, and the Nimbus UDS simulator.
Missing evidence sets ``verified=None`` (never inferred from config); violations set ``False``.
"""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

    from benchmark.routing.specs import RoutingCaseSpec

_RW_AGG_INT_KEYS = (
    "solves",
    "re_solves",
    "reservations",
    "commits",
    "terminal_releases",
    "active_reservations",
    "unmatched_releases",
    "stale_epoch_releases",
    "hand_offs",
    "hedge_plans",
    "hedge_dispatches",
    "hedge_triggered",
    "hedge_backup_won",
    "hedge_primary_won",
    "probe_attempts",
    "probe_ok",
    "probe_errors",
)

_NIMBUS_REQUIRED_INT_STATS = (
    "acquires_total",
    "admitted_total",
    "declined_total",
    "completed_total",
    "released_total",
    "active_leases",
    "disconnected_leaked_leases",
    "dropped_events",
)


def _parse_json_maybe(val: Any) -> Any:
    if isinstance(val, str):
        try:
            return json.loads(val)
        except json.JSONDecodeError:
            return val
    return val


def _int_field(mapping: Mapping[str, Any], key: str) -> int | None:
    val = mapping.get(key)
    return val if isinstance(val, int) and not isinstance(val, bool) else None


def _float_field(mapping: Mapping[str, Any], key: str) -> float | None:
    val = mapping.get(key)
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
        return float(val)
    return None


def _leg_timing_invalid(ev: Mapping[str, Any]) -> bool:
    """Return True when present leg timing fields violate causal or non-negative bounds."""
    has_r, has_fc, has_end = "received_unix_us" in ev, "first_content_us" in ev, "end_us" in ev
    r = _int_field(ev, "received_unix_us")
    fc = _int_field(ev, "first_content_us")
    end = _int_field(ev, "end_us")
    if has_r and (r is None or r <= 0):
        return True
    if has_end and (end is None or end < 0):
        return True
    if _is_ok_event(ev):
        if has_fc and (fc is None or fc < 0):
            return True
        if has_fc and has_end and (fc is None or end is None or fc > end):
            return True
    elif has_fc:
        if fc is None or fc < -1:
            return True
        if fc >= 0 and has_end and (end is None or fc > end):
            return True
    return False


def _leg_timing_missing(ev: Mapping[str, Any]) -> bool:
    """Return True when a multi-attempt leg omits required timing evidence."""
    if _int_field(ev, "received_unix_us") is None or _int_field(ev, "end_us") is None:
        return True
    return _is_ok_event(ev) and _int_field(ev, "first_content_us") is None


def _extract_failed_attempts(
    row: Mapping[str, Any] | None, *, strategy: str
) -> list[Mapping[str, Any]]:
    """Return parsed ``failed_attempts`` records for a log row (including RouteWise fallback)."""
    if row is None:
        return []
    raw = _parse_json_maybe(row.get("failed_attempts"))
    if isinstance(raw, list) and raw:
        return [item for item in raw if isinstance(item, Mapping)]
    if strategy == "routewise":
        rm = _parse_json_maybe(row.get("routewise_meta"))
        if isinstance(rm, Mapping):
            rm_fa = _parse_json_maybe(rm.get("failed_attempts"))
            if isinstance(rm_fa, list) and rm_fa:
                return [item for item in rm_fa if isinstance(item, Mapping)]
    return []


def _is_ok_event(ev: Mapping[str, Any]) -> bool:
    return int(ev.get("status", 0) or 0) == 200 and ev.get("outcome") == "ok"


def _is_cancelled_event(ev: Mapping[str, Any]) -> bool:
    return str(ev.get("outcome") or "") == "cancelled" or int(ev.get("status", 0) or 0) == 499


def _norm_client(rec: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize Go long (snake_case) and short (PascalCase) client record fields."""
    raw_tags = rec.get("source_tags") if "source_tags" in rec else rec.get("SourceTags")
    raw_widx = rec.get("worker_index") if "worker_index" in rec else rec.get("WorkerIndex")
    wid: str | None = None
    if isinstance(raw_widx, int) and not isinstance(raw_widx, bool) and raw_widx >= 0:
        wid = f"w{raw_widx}"
    elif isinstance(rec.get("worker_id"), str) and rec["worker_id"]:
        wid = rec["worker_id"]
    return {
        "id": str((rec.get("ID") if "ID" in rec else rec.get("id", "")) or ""),
        "result": str((rec.get("Result") if "Result" in rec else rec.get("result", "")) or ""),
        "status": int((rec.get("Status") if "Status" in rec else rec.get("status", 0)) or 0),
        "winner_source": str(
            (rec.get("winner_source") if "winner_source" in rec else rec.get("WinnerSource", ""))
            or ""
        ).strip(),
        "source_tags": (
            [str(x) for x in raw_tags if isinstance(x, str) and x]
            if isinstance(raw_tags, (list, tuple))
            else []
        ),
        "spliced": bool(rec.get("spliced") if "spliced" in rec else rec.get("Spliced", False)),
        "worker_id": wid,
    }


def _append_counts(failures: list[str], pairs: Sequence[tuple[int, str]]) -> None:
    failures.extend(f"{label}={cnt}" for cnt, label in pairs if cnt > 0)


@dataclass
class _EvalCtx:
    """Shared read-only inputs and mutable verdict accumulators for one routing case."""

    case: RoutingCaseSpec
    model_id: str
    endpoint_id_to_alias: Mapping[str, str]
    alias_to_deployment_type: Mapping[str, str]
    expected_worker_ids: Sequence[str]
    expected_roster: Mapping[str, Mapping[str, Any]]
    expected_endpoints: Mapping[str, str]
    routing_probes: Mapping[str, Mapping[str, Any] | None] | None
    probe_fetch_errors: Mapping[str, str] | None
    mock_events: Sequence[Mapping[str, Any]] | None
    mock_stats: Mapping[str, Any] | None
    logs: Sequence[Mapping[str, Any]] | None
    client_records: Sequence[Mapping[str, Any]] | None
    window_bounds_unix_us: tuple[int, int] | None
    failures: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)


def _validate_probe_cycle_results(
    cycle_name: str,
    results_by_worker: Mapping[str, Sequence[Mapping[str, Any]]] | None,
    ctx: _EvalCtx,
) -> dict[str, dict[str, Any]] | None:
    """Validate per-worker, per-endpoint results from one ``run_probe_once`` cycle."""
    if results_by_worker is None:
        ctx.missing.append(f"missing_{cycle_name}_probe_results")
        return None
    summary: dict[str, dict[str, Any]] = {}
    expected_eps = set(ctx.expected_endpoints)
    for wid in ctx.expected_worker_ids:
        raw_rows = results_by_worker.get(wid)
        if not isinstance(raw_rows, (list, tuple)):
            ctx.missing.append(f"missing_{cycle_name}_probe_results:{wid}")
            continue
        ok_eps: set[str] = set()
        failed_eps: list[str] = []
        matched = 0
        for item in raw_rows:
            if not isinstance(item, Mapping):
                continue
            item_mid = item.get("model_id")
            if item_mid is not None and str(item_mid) != ctx.model_id:
                continue
            matched += 1
            eid = str(item.get("endpoint_id") or "")
            if not eid:
                failed_eps.append("<missing_endpoint_id>")
            elif item.get("ok") is True:
                ok_eps.add(eid)
            else:
                failed_eps.append(f"{eid}({item.get('error') or 'probe_failed'})")
        if failed_eps:
            ctx.failures.append(
                f"routewise_{cycle_name}_probe_failed:{wid}({','.join(sorted(failed_eps))})"
            )
        if expected_eps and (missing_eps := expected_eps - ok_eps):
            ctx.failures.append(
                f"routewise_{cycle_name}_probe_missing_ok_endpoints:{wid}"
                f"({','.join(sorted(missing_eps))})"
            )
        elif not expected_eps and not ok_eps:
            ctx.failures.append(f"routewise_{cycle_name}_probe_zero_ok:{wid}")
        summary[wid] = {
            "total": matched,
            "ok_endpoints": sorted(ok_eps),
            "failed_endpoints": sorted(failed_eps),
            "all_ok": not failed_eps
            and (expected_eps.issubset(ok_eps) if expected_eps else bool(ok_eps)),
        }
    return summary


def _check_multi_attempt_timings(
    attempts_by_id: Mapping[str, list[dict[str, Any]]],
    *,
    max_allowed_legs: int | None,
    client_winner_by_id: Mapping[str, str],
) -> dict[str, Any]:
    """Analyze leg timing validity and multi-attempt cancel latency (preserving valid 0 us)."""
    invalid_timings = sum(
        1 for evs in attempts_by_id.values() for ev in evs if _leg_timing_invalid(ev)
    )
    multi_ids = [bid for bid, evs in attempts_by_id.items() if len(evs) > 1]
    missing_timings = sum(
        1 for bid in multi_ids for ev in attempts_by_id[bid] if _leg_timing_missing(ev)
    )
    overwritten = excess_legs = overlapping = ambiguous = dup_ok_same_ep = 0
    backup_waits_ms: list[float] = []
    loser_cancel_ms: list[float] = []
    winner_counts: Counter[str] = Counter()

    for bid in sorted(multi_ids):
        evs = sorted(attempts_by_id[bid], key=lambda e: _int_field(e, "attempt_seq") or 0)
        seqs = [_int_field(e, "attempt_seq") for e in evs]
        recv_ts = [_int_field(e, "received_unix_us") for e in evs]
        end_ts = [_int_field(e, "end_us") for e in evs]
        dup_seq = any(s is None for s in seqs) or len(set(seqs)) != len(seqs)
        bad_recv = any(r is None or r <= 0 for r in recv_ts)
        out_of_order_recv = not bad_recv and any(
            recv_ts[i] > recv_ts[i + 1]  # type: ignore[operator]
            for i in range(len(recv_ts) - 1)
        )
        dup_timing_pair = any(
            recv_ts[i] is not None
            and recv_ts[j] is not None
            and end_ts[i] is not None
            and end_ts[j] is not None
            and recv_ts[i] == recv_ts[j]
            and end_ts[i] == end_ts[j]
            for i in range(len(evs))
            for j in range(i + 1, len(evs))
        )
        if dup_seq or bad_recv or out_of_order_recv or dup_timing_pair:
            overwritten += 1
        if max_allowed_legs is not None and len(evs) > max_allowed_legs:
            excess_legs += 1

        req_overlapped = False
        for i in range(len(evs)):
            r0, e0 = recv_ts[i], end_ts[i]
            if r0 is None or r0 <= 0 or e0 is None or e0 < 0:
                continue
            for j in range(i + 1, len(evs)):
                r1 = recv_ts[j]
                if r1 is not None and r1 > r0 and r1 < r0 + e0:
                    req_overlapped = True
                    backup_waits_ms.append(round((r1 - r0) / 1000.0, 3))
        if req_overlapped:
            overlapping += 1

        ok_evs = [e for e in evs if _is_ok_event(e)]
        ok_aliases = [str(e.get("endpoint_alias") or "") for e in ok_evs]
        if len(ok_aliases) != len(set(ok_aliases)):
            dup_ok_same_ep += 1

        client_win = client_winner_by_id.get(bid)
        winner_ev: dict[str, Any] | None = None
        if client_win:
            matches = [e for e in ok_evs if str(e.get("endpoint_alias") or "") == client_win]
            if len(matches) == 1:
                winner_ev = matches[0]
            elif len(matches) > 1 or ok_evs:
                ambiguous += 1
        elif len(ok_evs) == 1:
            winner_ev = ok_evs[0]
        elif len(ok_evs) > 1:
            ambiguous += 1

        if winner_ev is not None:
            winner_counts[str(winner_ev.get("endpoint_alias", ""))] += 1
            win_r = _int_field(winner_ev, "received_unix_us")
            win_fc = _int_field(winner_ev, "first_content_us")
            win_first_abs_us = (
                (win_r + win_fc)
                if (
                    not _leg_timing_invalid(winner_ev)
                    and win_r is not None
                    and win_r > 0
                    and win_fc is not None
                    and win_fc >= 0
                )
                else None
            )
            for lev in evs:
                if lev is winner_ev or not _is_cancelled_event(lev) or _leg_timing_invalid(lev):
                    continue
                lr = _int_field(lev, "received_unix_us")
                lend = _int_field(lev, "end_us")
                if (
                    win_first_abs_us is not None
                    and lr is not None
                    and lr > 0
                    and lend is not None
                    and lend >= 0
                ):
                    delta_us = (lr + lend) - win_first_abs_us
                    if delta_us < 0:
                        invalid_timings += 1
                    else:
                        loser_cancel_ms.append(round(delta_us / 1000.0, 3))

    avg = lambda vals: round(sum(vals) / len(vals), 3) if vals else None  # noqa: E731
    return {
        "multi_attempt_requests": len(multi_ids),
        "overlapping_multi_leg_requests": overlapping,
        "invalid_leg_timings": invalid_timings,
        "missing_leg_timings": missing_timings,
        "timing_overwrite_errors": overwritten,
        "excess_attempt_legs": excess_legs,
        "ambiguous_winner_requests": ambiguous,
        "duplicate_ok_same_endpoint_requests": dup_ok_same_ep,
        "winner_by_alias": dict(winner_counts),
        "backup_wait_ms_avg": avg(backup_waits_ms),
        "loser_cancel_ms_avg": avg(loser_cancel_ms),
    }


def _check_worker_identity(
    wid: str, snap: Mapping[str, Any], seen_pids: dict[int, str], ctx: _EvalCtx
) -> None:
    if snap.get("worker_id") != wid:
        ctx.failures.append(
            f"routing_probe_worker_id_mismatch:{wid}(actual={snap.get('worker_id')})"
        )
    snap_pid = _int_field(snap, "pid")
    if snap_pid is None or snap_pid <= 0:
        ctx.missing.append(f"missing_routing_probe_pid:{wid}")
        return
    if snap_pid in seen_pids and seen_pids[snap_pid] != wid:
        ctx.failures.append(
            f"routing_probe_duplicate_pid:{wid}(pid={snap_pid},other={seen_pids[snap_pid]})"
        )
    seen_pids[snap_pid] = wid
    if (roster := ctx.expected_roster.get(wid)) is not None:
        if (exp_pid := _int_field(roster, "pid")) is not None and snap_pid != exp_pid:
            ctx.failures.append(
                f"routing_probe_pid_mismatch:{wid}(expected={exp_pid},actual={snap_pid})"
            )
        exp_gen, snap_gen = _int_field(roster, "generation"), _int_field(snap, "generation")
        if exp_gen is not None and snap_gen != exp_gen:
            ctx.failures.append(
                f"routing_probe_generation_mismatch:{wid}(expected={exp_gen},actual={snap_gen})"
            )


def _uses_cloud_routewise(case: RoutingCaseSpec) -> bool:
    return case.strategy == "nimbus" and case.router_params_dict().get("routewise") is not None


def _check_worker_probes(ctx: _EvalCtx) -> dict[str, Any]:
    """Validate per-worker live probe snapshots, router classes, candidate sets, and counters."""
    agg: dict[str, Any] = {
        "fixed_selection_calls": 0,
        "hybrid_decisions": 0,
        "hybrid_backend_counts": Counter(),
        **{f"routewise_{k}": 0 for k in _RW_AGG_INT_KEYS},
        "nimbus_plans": 0,
        "nimbus_unsupported_local": 0,
        "nimbus_cloud_steps": 0,
        "nimbus_offload_reasons": Counter(),
    }
    ws: dict[str, Any] = {
        "worker_router_classes": {},
        "worker_candidate_counts": {},
        "worker_activity_counts": {},
        "worker_routewise_commits": {},
        "worker_routewise_solves": {},
        "worker_probe_ok_by_endpoint": {},
        "worker_normalized_weights": {},
        "worker_domain_scopes": {},
        "routing_overhead_ms_by_worker": {},
        "total_active_bundle_leases": 0,
        "total_active_concurrency_slots": 0,
        "missing_concurrency_slots": False,
        "hybrid_scopes_checked": False,
        "nimbus_route_problems": [],
        "agg_counters": agg,
    }
    if not ctx.routing_probes:
        ctx.missing.append("missing_routing_probe_snapshots")
        return ws

    case = ctx.case
    exp_raw_weights = {ep.alias: float(ep.weight) for ep in case.endpoints}
    exp_weight_sum = sum(exp_raw_weights.values())
    expected_norm_weights = (
        {al: w / exp_weight_sum for al, w in exp_raw_weights.items()} if exp_weight_sum > 0 else {}
    )
    expected_local_aliases = sorted(
        ep.alias for ep in case.endpoints if ep.deployment_type == "self_hosted"
    )
    expected_cloud_aliases = sorted(
        ep.alias for ep in case.endpoints if ep.deployment_type == "provider_api"
    )
    seen_pids: dict[int, str] = {}
    for wid in ctx.expected_worker_ids:
        snap = ctx.routing_probes.get(wid)
        if not isinstance(snap, Mapping):
            if not ctx.probe_fetch_errors or wid not in ctx.probe_fetch_errors:
                ctx.missing.append(f"missing_routing_probe:{wid}")
            continue
        _check_worker_identity(wid, snap, seen_pids, ctx)
        if not snap.get("live_routing_table_present"):
            ctx.missing.append(f"missing_live_routing_table:{wid}")
            continue
        models_map = snap.get("models")
        model_info = models_map.get(ctx.model_id) if isinstance(models_map, Mapping) else None
        if not isinstance(model_info, Mapping):
            ctx.failures.append(f"model_missing_from_live_routing_table:{wid}:{ctx.model_id}")
            continue

        actual_cls = model_info.get("actual_router_class")
        ws["worker_router_classes"][wid] = str(actual_cls) if actual_cls is not None else None
        if actual_cls != case.expected_router_class:
            ctx.failures.append(
                f"router_class_mismatch:{wid}(expected={case.expected_router_class},actual={actual_cls})"
            )

        if (leases := _int_field(model_info, "active_bundle_leases")) is not None:
            ws["total_active_bundle_leases"] += leases
        else:
            ctx.missing.append(f"missing_active_bundle_leases:{wid}")

        if ctx.expected_endpoints:
            raw_eps = model_info.get("endpoints")
            if not isinstance(raw_eps, list):
                ctx.missing.append(f"missing_model_endpoints:{wid}")
            else:
                actual_ep_map = {
                    str(ep.get("endpoint_id")): str(ep.get("deployment_type"))
                    for ep in raw_eps
                    if isinstance(ep, Mapping) and ep.get("endpoint_id")
                }
                if actual_ep_map != ctx.expected_endpoints:
                    ctx.failures.append(
                        f"endpoint_set_mismatch:{wid}"
                        f"(expected={sorted(ctx.expected_endpoints.items())},"
                        f"actual={sorted(actual_ep_map.items())})"
                    )
                if case.strategy in ("fixed", "hybrid") and expected_norm_weights:
                    raw_w_by_alias: dict[str, float] = {}
                    missing_w = invalid_w = False
                    for ep in raw_eps:
                        if not isinstance(ep, Mapping) or not ep.get("endpoint_id"):
                            continue
                        w_val = _float_field(ep, "weight")
                        if w_val is None:
                            missing_w = True
                        elif w_val <= 0.0:
                            invalid_w = True
                        else:
                            eid = str(ep["endpoint_id"])
                            al = ctx.endpoint_id_to_alias.get(eid, eid)
                            raw_w_by_alias[al] = w_val
                    if missing_w or len(raw_w_by_alias) + int(invalid_w) < len(actual_ep_map):
                        ctx.missing.append(f"missing_endpoint_weights:{wid}")
                    elif invalid_w or sum(raw_w_by_alias.values()) <= 0.0:
                        ctx.failures.append(f"endpoint_weight_invalid:{wid}")
                    else:
                        w_sum = sum(raw_w_by_alias.values())
                        norm_w = {
                            al: round(v / w_sum, 6) for al, v in sorted(raw_w_by_alias.items())
                        }
                        ws["worker_normalized_weights"][wid] = norm_w
                        if set(norm_w) != set(expected_norm_weights) or any(
                            abs(norm_w[al] - expected_norm_weights[al]) > 1e-4
                            for al in expected_norm_weights
                        ):
                            ctx.failures.append(
                                f"endpoint_weight_mismatch:{wid}"
                                f"(expected={sorted((k, round(v, 4)) for k, v in expected_norm_weights.items())},"
                                f"actual={sorted((k, round(v, 4)) for k, v in norm_w.items())})"
                            )

        if actual_cls == "RouteWiseRouter":
            rw_info = model_info.get("routewise") or {}
            rw_cands = _int_field(rw_info, "candidate_count")
            ws["worker_candidate_counts"][wid] = rw_cands
            if rw_cands != case.expected_candidate_count:
                ctx.failures.append(
                    f"routewise_candidate_count_mismatch:{wid}"
                    f"(expected={case.expected_candidate_count},actual={rw_cands})"
                )
            if ctx.expected_endpoints:
                raw_rw = rw_info.get("candidate_endpoints")
                if not isinstance(raw_rw, list):
                    ctx.missing.append(f"missing_routewise_candidate_endpoints:{wid}")
                elif {str(x) for x in raw_rw} != set(ctx.expected_endpoints):
                    ctx.failures.append(
                        f"routewise_candidate_set_mismatch:{wid}"
                        f"(expected={sorted(ctx.expected_endpoints)},actual={sorted(str(x) for x in raw_rw)})"
                    )
            if (act_conc := _int_field(rw_info, "active_concurrency_slots")) is not None:
                ws["total_active_concurrency_slots"] += act_conc
            else:
                ws["missing_concurrency_slots"] = True
                ctx.missing.append(f"missing_active_concurrency_slots:{wid}")
            exp_hm = (
                "probability_target"
                if case.expect_hedge
                else ("disabled" if case.expect_hedge_disabled else None)
            )
            if exp_hm is not None and rw_info.get("latency_hedge_mode") != exp_hm:
                ctx.failures.append(
                    f"routewise_hedge_mode_mismatch:{wid}"
                    f"(expected={exp_hm},actual={rw_info.get('latency_hedge_mode')})"
                )
        else:
            ep_count = _int_field(model_info, "endpoint_count")
            ws["worker_candidate_counts"][wid] = ep_count
            if ep_count != case.expected_candidate_count:
                ctx.failures.append(
                    f"endpoint_count_mismatch:{wid}(expected={case.expected_candidate_count},actual={ep_count})"
                )

        if actual_cls in ("HybridRouter", "NimbusRouter"):
            prefix = "hybrid" if actual_cls == "HybridRouter" else "nimbus"
            d_info = model_info.get(prefix)
            if prefix == "hybrid":
                ws["hybrid_scopes_checked"] = True
            if not isinstance(d_info, Mapping):
                ctx.missing.append(f"missing_{prefix}_domain_scope:{wid}")
            else:
                if prefix == "nimbus" and (probs := list(d_info.get("route_problems") or ())):
                    ws["nimbus_route_problems"].extend(f"{wid}:{p}" for p in probs)
                    ctx.failures.append(f"nimbus_route_problems:{wid}({';'.join(probs)})")
                if _uses_cloud_routewise(case):
                    cloud = d_info.get("cloud_routewise")
                    if not d_info.get("uses_cloud_routewise") or not isinstance(cloud, Mapping):
                        ctx.failures.append(f"missing_nimbus_cloud_routewise:{wid}")
                    elif (
                        cloud.get("candidate_endpoints") != sorted(d_info.get("cloud_scope") or [])
                        or cloud.get("active_concurrency_slots") != 0
                    ):
                        ctx.failures.append(f"invalid_nimbus_cloud_routewise_pool:{wid}")
                raw_local = d_info.get("local_scope")
                raw_cloud = d_info.get("cloud_scope")
                if not isinstance(raw_local, list) or not isinstance(raw_cloud, list):
                    ctx.missing.append(f"missing_{prefix}_domain_scope:{wid}")
                else:
                    if not raw_local or not raw_cloud:
                        ctx.failures.append(f"{prefix}_empty_domain_scope:{wid}")
                    if (prefix == "hybrid" and d_info.get("scopes_disjoint") is not True) or not {
                        str(x) for x in raw_local
                    }.isdisjoint({str(x) for x in raw_cloud}):
                        ctx.failures.append(f"{prefix}_overlapping_domain_scopes:{wid}")
                    act_local = sorted(
                        ctx.endpoint_id_to_alias.get(str(eid), str(eid)) for eid in raw_local
                    )
                    act_cloud = sorted(
                        ctx.endpoint_id_to_alias.get(str(eid), str(eid)) for eid in raw_cloud
                    )
                    ws["worker_domain_scopes"][wid] = {"local": act_local, "cloud": act_cloud}
                    if expected_local_aliases and act_local != expected_local_aliases:
                        ctx.failures.append(
                            f"{prefix}_local_scope_mismatch:{wid}"
                            f"(expected={expected_local_aliases},actual={act_local})"
                        )
                    if expected_cloud_aliases and act_cloud != expected_cloud_aliases:
                        ctx.failures.append(
                            f"{prefix}_cloud_scope_mismatch:{wid}"
                            f"(expected={expected_cloud_aliases},actual={act_cloud})"
                        )

        counters = snap.get("counters") if isinstance(snap.get("counters"), Mapping) else {}
        fx, hy, rwc, nb = (
            counters.get(k) or {} for k in ("fixed", "hybrid", "routewise", "nimbus")
        )
        agg["fixed_selection_calls"] += int(fx.get("selection_calls") or 0)
        agg["hybrid_decisions"] += int(hy.get("decisions") or 0)
        agg["hybrid_backend_counts"].update(
            {str(k): int(v) for k, v in (hy.get("backend_counts") or {}).items()}
        )
        for k in _RW_AGG_INT_KEYS:
            agg[f"routewise_{k}"] += int(rwc.get(k) or 0)
        agg["nimbus_plans"] += int(nb.get("plans") or 0)
        agg["nimbus_unsupported_local"] += int(nb.get("unsupported_local") or 0)
        agg["nimbus_cloud_steps"] += int(nb.get("cloud_steps") or 0)
        agg["nimbus_offload_reasons"].update(
            {str(k): int(v) for k, v in (nb.get("offload_reasons") or {}).items()}
        )

        if case.strategy != "routewise":
            grp, ms_k, act_k = {
                "fixed": (fx, "selection_ms", "selection_calls"),
                "hybrid": (hy, "decision_ms", "decisions"),
                "nimbus": (nb, "plan_ms", "plans"),
            }[case.strategy]
            ws["routing_overhead_ms_by_worker"][wid] = grp.get(ms_k)
            ws["worker_activity_counts"][wid] = int(grp.get(act_k) or 0)
            if not _uses_cloud_routewise(case):
                continue
        else:
            ws["routing_overhead_ms_by_worker"][wid] = rwc.get("solve_ms")
        w_vals = {
            k: _int_field(rwc, k)
            for k in (
                "solves",
                "commits",
                "terminal_releases",
                "active_reservations",
                "unmatched_releases",
            )
        }
        for k, v in w_vals.items():
            if v is None:
                ctx.missing.append(f"missing_routewise_counter:{wid}:{k}")
        w_solves, w_commits, w_rel, w_act, w_unmatched = (
            w_vals["solves"],
            w_vals["commits"],
            w_vals["terminal_releases"],
            w_vals["active_reservations"],
            w_vals["unmatched_releases"],
        )
        if case.strategy == "routewise":
            ws["worker_activity_counts"][wid] = w_solves or 0
        if w_commits is not None:
            ws["worker_routewise_commits"][wid] = w_commits
        if w_solves is not None:
            ws["worker_routewise_solves"][wid] = w_solves
        if w_act is not None and w_act != 0:
            ctx.failures.append(f"routewise_leaked_reservations:{wid}={w_act}")
        if w_unmatched is not None and w_unmatched != 0:
            ctx.failures.append(f"routewise_unmatched_releases:{wid}={w_unmatched}")
        w_stale = _int_field(rwc, "stale_epoch_releases")
        if w_stale is not None and w_stale != 0:
            ctx.failures.append(f"routewise_stale_epoch_releases:{wid}={w_stale}")
        if w_commits is not None and w_rel is not None and w_rel != w_commits:
            ctx.failures.append(
                f"routewise_reservation_release_mismatch:{wid}(commits={w_commits},releases={w_rel})"
            )
        if w_solves is not None and w_commits is not None and w_solves > 0 and w_commits <= 0:
            ctx.failures.append(f"routewise_zero_commits_with_solves:{wid}(solves={w_solves})")
        if case.expect_probes:
            w_pa, w_po = _int_field(rwc, "probe_attempts"), _int_field(rwc, "probe_ok")
            if w_pa is None:
                ctx.missing.append(f"missing_routewise_counter:{wid}:probe_attempts")
            elif w_pa <= 0:
                ctx.failures.append(f"routewise_expected_active_probes_zero_in_gateway:{wid}")
            if w_po is None:
                ctx.missing.append(f"missing_routewise_counter:{wid}:probe_ok")
            elif w_po <= 0:
                ctx.failures.append(f"routewise_zero_successful_probes_in_gateway:{wid}")
            elif ctx.expected_endpoints and w_po < len(ctx.expected_endpoints):
                ctx.failures.append(
                    f"routewise_incomplete_probe_ok_count:{wid}"
                    f"(expected>={len(ctx.expected_endpoints)},actual={w_po})"
                )
            if ctx.expected_endpoints:
                w_ok_by_ep = rwc.get("probe_ok_by_endpoint")
                if not isinstance(w_ok_by_ep, Mapping):
                    ctx.missing.append(f"missing_routewise_probe_ok_by_endpoint:{wid}")
                else:
                    ws["worker_probe_ok_by_endpoint"][wid] = {
                        str(k): int(v or 0) for k, v in sorted(w_ok_by_ep.items())
                    }
                    missing_eps = set(ctx.expected_endpoints) - {
                        str(k) for k, v in w_ok_by_ep.items() if int(v or 0) > 0
                    }
                    if missing_eps:
                        ctx.failures.append(
                            f"routewise_probe_missing_endpoints:{wid}({','.join(sorted(missing_eps))})"
                        )

    _append_counts(
        ctx.failures,
        [
            (ws["total_active_bundle_leases"], "leaked_bundle_leases"),
            (ws["total_active_concurrency_slots"], "leaked_routewise_concurrency_slots"),
        ],
    )
    return ws


def _analyze_mock_and_logs(ctx: _EvalCtx) -> dict[str, Any]:
    """Partition Mock events (probes vs business attempts) and summarize api_logs attribution."""
    endpoint_hits: Counter[str] = Counter()
    endpoint_err_hits: Counter[str] = Counter()
    endpoint_cancel_hits: Counter[str] = Counter()
    endpoint_rid_hits: Counter[str] = Counter()
    domain_hits: Counter[str] = Counter()
    probe_ok_by_ep: Counter[str] = Counter()
    probe_in_win = probe_out_win = unlabeled = biz_total = probe_total = 0
    biz_by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)

    if ctx.mock_events is None:
        ctx.missing.append("missing_mock_events")
    else:
        win_lo, win_hi = (
            (int(ctx.window_bounds_unix_us[0]), int(ctx.window_bounds_unix_us[1]))
            if ctx.window_bounds_unix_us is not None
            else (None, None)
        )
        for ev in ctx.mock_events:
            if not isinstance(ev, Mapping):
                continue
            alias = str(ev.get("endpoint_alias") or "unknown")
            if ev.get("is_probe") is True:
                probe_total += 1
                if _is_ok_event(ev):
                    probe_ok_by_ep[alias] += 1
                recv_us = _int_field(ev, "received_unix_us")
                if win_lo is not None and win_hi is not None and recv_us is not None:
                    if win_lo <= recv_us < win_hi:
                        probe_in_win += 1
                    else:
                        probe_out_win += 1
                continue
            bid = str(ev.get("bench_id") or "")
            if not bid:
                unlabeled += 1
                continue
            biz_total += 1
            endpoint_hits[alias] += 1
            domain_hits[ctx.alias_to_deployment_type.get(alias, "unknown")] += 1
            if _is_cancelled_event(ev):
                endpoint_cancel_hits[alias] += 1
            elif not _is_ok_event(ev):
                endpoint_err_hits[alias] += 1
            if ev.get("rid_present"):
                endpoint_rid_hits[alias] += 1
            biz_by_id[bid].append(dict(ev))

    _append_counts(ctx.failures, [(unlabeled, "mock_unlabeled_non_probe_requests")])
    if ctx.mock_stats is None:
        ctx.missing.append("missing_mock_stats")
    else:
        _append_counts(
            ctx.failures,
            [
                (int(ctx.mock_stats.get("active_streams") or 0), "mock_active_streams_leaked"),
                (int(ctx.mock_stats.get("in_flight") or 0), "mock_in_flight_leaked"),
            ],
        )

    log_endpoints: Counter[str] = Counter()
    log_offload: Counter[str] = Counter()
    log_hedge_winners: Counter[str] = Counter()
    log_nimbus_dests: Counter[str] = Counter()
    log_hybrid_backends: Counter[str] = Counter()
    log_fb = log_fa_rows = log_hedge_rows = 0
    logs_by_client: dict[str, Mapping[str, Any]] = {}

    if ctx.logs is None:
        ctx.missing.append("missing_api_logs")
    else:
        for row in ctx.logs:
            if cid := str(row.get("client") or ""):
                logs_by_client[cid] = row
            if ep_id := row.get("endpoint_id"):
                log_endpoints[ctx.endpoint_id_to_alias.get(str(ep_id), str(ep_id))] += 1
            if offload := row.get("offload"):
                log_offload[str(offload)] += 1
            if row.get("fallback") is True or str(row.get("fallback")).lower() == "true":
                log_fb += 1
            if _extract_failed_attempts(row, strategy=ctx.case.strategy):
                log_fa_rows += 1
            if isinstance(
                (rw_m := _parse_json_maybe(row.get("routewise_meta"))), Mapping
            ) and rw_m.get("hedge_triggered"):
                log_hedge_rows += 1
                if hw := rw_m.get("hedge_winner"):
                    log_hedge_winners[str(hw)] += 1
            if isinstance(
                (nb_m := _parse_json_maybe(row.get("nimbus_meta"))), Mapping
            ) and nb_m.get("destination"):
                log_nimbus_dests[str(nb_m["destination"])] += 1
            if rb := row.get("routing_backend"):
                log_hybrid_backends[str(rb)] += 1

    return {
        "endpoint_hits": endpoint_hits,
        "endpoint_err_hits": endpoint_err_hits,
        "endpoint_cancel_hits": endpoint_cancel_hits,
        "endpoint_rid_hits": endpoint_rid_hits,
        "domain_hits": domain_hits,
        "probe_ok_hits_by_endpoint": probe_ok_by_ep,
        "probe_attempts_in_window": probe_in_win,
        "probe_attempts_out_of_window": probe_out_win,
        "unlabeled_non_probe_requests": unlabeled,
        "business_attempts_by_id": biz_by_id,
        "business_attempts_total": biz_total,
        "probe_attempts_total": probe_total,
        "logs_by_client": logs_by_client,
        "log_endpoints": log_endpoints,
        "log_offload_reasons": log_offload,
        "log_fallback_count": log_fb,
        "log_failed_attempts_rows": log_fa_rows,
        "log_hedge_triggered_rows": log_hedge_rows,
        "log_hedge_winner_counts": log_hedge_winners,
        "log_nimbus_dest_counts": log_nimbus_dests,
        "log_hybrid_backend_counts": log_hybrid_backends,
    }


def _check_client_and_attempts(ctx: _EvalCtx, ml: Mapping[str, Any]) -> dict[str, Any]:
    """Validate client provenance, multi-attempt timings, non-hedge terminal leg, & worker bounds."""
    biz_by_id, logs_by_client = ml["business_attempts_by_id"], ml["logs_by_client"]
    client_winner_by_id: dict[str, str] = {}
    client_worker_by_id: dict[str, str] = {}
    routed_client_ids: set[str] = set()
    client_ok_ids: set[str] = set()
    spliced_cnt = win_mock_mm = win_log_mm = missing_win_prov = 0

    for rec in ctx.client_records or ():
        c = _norm_client(rec)
        cid = c["id"]
        if not cid:
            continue
        if c["worker_id"] is not None:
            client_worker_by_id[cid] = c["worker_id"]
        res, st = c["result"], c["status"]
        if res in ("dropped", "late_cutoff"):
            continue
        if cid in biz_by_id or cid in logs_by_client or st not in (401, 429, 503):
            routed_client_ids.add(cid)
        if c["spliced"] or len(c["source_tags"]) > 1:
            spliced_cnt += 1
        win_src = c["winner_source"]
        if win_src:
            client_winner_by_id[cid] = win_src
        if res == "ok" and st == 200:
            client_ok_ids.add(cid)
            evs = biz_by_id.get(cid, [])
            if not win_src and len(evs) > 1:
                missing_win_prov += 1
            if win_src:
                if ctx.mock_events is not None and not any(
                    _is_ok_event(e) and str(e.get("endpoint_alias") or "") == win_src for e in evs
                ):
                    win_mock_mm += 1
                if ctx.logs is not None and cid in logs_by_client:
                    ep = logs_by_client[cid].get("endpoint_id")
                    logged_alias = ctx.endpoint_id_to_alias.get(str(ep), str(ep)) if ep else ""
                    if logged_alias != win_src:
                        win_log_mm += 1

    multi_stats = _check_multi_attempt_timings(
        biz_by_id,
        max_allowed_legs=(2 if ctx.case.expect_hedge else ctx.case.expected_candidate_count),
        client_winner_by_id=client_winner_by_id,
    )
    _append_counts(
        ctx.failures,
        [
            (spliced_cnt, "spliced_client_responses"),
            (missing_win_prov, "missing_winner_source_on_multi_attempt"),
            (win_mock_mm, "winner_source_mock_mismatch"),
            (win_log_mm, "winner_source_log_mismatch"),
            (multi_stats["invalid_leg_timings"], "mock_invalid_leg_timings"),
            (multi_stats["timing_overwrite_errors"], "mock_multi_attempt_timing_overwritten"),
            (multi_stats["excess_attempt_legs"], "mock_unexpected_excess_attempt_legs"),
            (multi_stats["ambiguous_winner_requests"], "ambiguous_multi_ok_without_winner_source"),
            (multi_stats["duplicate_ok_same_endpoint_requests"], "mock_duplicate_ok_same_endpoint"),
        ],
    )
    if multi_stats["missing_leg_timings"] > 0:
        ctx.missing.append(
            f"missing_mock_multi_attempt_leg_timings={multi_stats['missing_leg_timings']}"
        )

    biz_by_worker: Counter[str] = Counter()
    unknown_worker_biz: Counter[str] = Counter()
    unattributed_biz = non_hedge_multi_ok = non_hedge_bad_terminal = 0
    expected_worker_set = set(ctx.expected_worker_ids)
    if ctx.mock_events is not None:
        for bid, evs in biz_by_id.items():
            wid = client_worker_by_id.get(bid)
            if wid is None:
                if len(ctx.expected_worker_ids) == 1:
                    biz_by_worker[ctx.expected_worker_ids[0]] += len(evs)
                else:
                    unattributed_biz += len(evs)
            elif wid not in expected_worker_set:
                unknown_worker_biz[wid] += len(evs)
            else:
                biz_by_worker[wid] += len(evs)

            if not ctx.case.expect_hedge and len(evs) > 1:
                ordered = sorted(evs, key=lambda e: int(e.get("attempt_seq", 0)))
                ok_legs = [e for e in ordered if _is_ok_event(e)]
                if len(ok_legs) > 1:
                    non_hedge_multi_ok += 1
                if ok_legs and (
                    not _is_ok_event(ordered[-1])
                    or (
                        bid in client_winner_by_id
                        and str(ordered[-1].get("endpoint_alias") or "") != client_winner_by_id[bid]
                    )
                ):
                    non_hedge_bad_terminal += 1

    _append_counts(
        ctx.failures,
        [
            (non_hedge_multi_ok, "non_hedge_unexpected_multi_ok"),
            (non_hedge_bad_terminal, "non_hedge_terminal_attempt_not_ok"),
        ],
    )
    return {
        "client_winner_by_id": client_winner_by_id,
        "client_worker_by_id": client_worker_by_id,
        "routed_client_ids": routed_client_ids,
        "client_ok_ids": client_ok_ids,
        "multi_stats": multi_stats,
        "biz_by_worker": biz_by_worker,
        "unattributed_biz": unattributed_biz,
        "unknown_worker_biz": unknown_worker_biz,
    }


def _check_routewise_evidence(
    ctx: _EvalCtx,
    ws: Mapping[str, Any],
    ml: Mapping[str, Any],
    ca: Mapping[str, Any],
    *,
    pre_window_probe_results: Mapping[str, Sequence[Mapping[str, Any]]] | None,
    post_window_probe_results: Mapping[str, Sequence[Mapping[str, Any]]] | None,
    frame_integrity_errors: int,
) -> tuple[dict[str, dict[str, Any]] | None, dict[str, dict[str, Any]] | None, int]:
    """Validate RouteWise commits/bounds, pre/post probe cycles, and per-ID 2-leg hedging."""
    case, agg = ctx.case, ws["agg_counters"]
    biz_total, biz_by_id, logs_by_client = (
        ml["business_attempts_total"],
        ml["business_attempts_by_id"],
        ml["logs_by_client"],
    )

    if ctx.routing_probes:
        if agg["routewise_solves"] <= 0:
            ctx.failures.append("routewise_zero_solves_recorded")
        if agg["routewise_commits"] <= 0:
            ctx.failures.append("routewise_zero_commits_recorded")
        if case.expect_fallback and agg["routewise_re_solves"] <= 0:
            ctx.failures.append("routewise_expected_fallback_re_solves_zero")
        if ctx.mock_events is not None and biz_total > 0:
            if agg["routewise_commits"] < biz_total:
                ctx.failures.append(
                    f"routewise_commits_below_business_attempts"
                    f"(commits={agg['routewise_commits']},business_attempts={biz_total})"
                )
            if ca["unknown_worker_biz"]:
                unk = ",".join(f"{k}={v}" for k, v in sorted(ca["unknown_worker_biz"].items()))
                ctx.failures.append(f"routewise_business_attempts_unknown_worker({unk})")
            if len(ctx.expected_worker_ids) > 1 and ca["unattributed_biz"] > 0:
                ctx.missing.append(
                    f"missing_client_worker_attribution_for_business_attempts={ca['unattributed_biz']}"
                )
            for wid in ctx.expected_worker_ids:
                w_biz = ca["biz_by_worker"].get(wid, 0)
                w_commits = ws["worker_routewise_commits"].get(wid)
                if w_biz > 0 and w_commits is not None and w_commits < w_biz:
                    ctx.failures.append(
                        f"routewise_worker_commits_below_business_attempts:{wid}"
                        f"(commits={w_commits},business_attempts={w_biz})"
                    )

    pre_summary: dict[str, dict[str, Any]] | None = None
    post_summary: dict[str, dict[str, Any]] | None = None
    if case.expect_probes:
        if pre_window_probe_results is not None or case.trigger_active_probe:
            pre_summary = _validate_probe_cycle_results("pre_window", pre_window_probe_results, ctx)
        if post_window_probe_results is not None:
            post_summary = _validate_probe_cycle_results(
                "post_window", post_window_probe_results, ctx
            )
        if ctx.mock_events is not None:
            probe_ok_by_ep = ml["probe_ok_hits_by_endpoint"]
            if ml["probe_attempts_total"] <= 0:
                ctx.failures.append("routewise_expected_active_probes_zero_on_mock")
            elif sum(probe_ok_by_ep.values()) <= 0:
                ctx.failures.append("routewise_zero_successful_probes_on_mock")
            else:
                expected_aliases = sorted(
                    {
                        ctx.endpoint_id_to_alias[eid]
                        for eid in ctx.expected_endpoints
                        if eid in ctx.endpoint_id_to_alias
                    }
                )
                min_per_alias = max(1, len(ctx.expected_worker_ids))
                missing_aliases = [
                    al for al in expected_aliases if probe_ok_by_ep.get(al, 0) < min_per_alias
                ]
                if missing_aliases:
                    ctx.failures.append(
                        f"mock_probe_ok_incomplete_by_endpoint"
                        f"(min_per_alias={min_per_alias},missing={','.join(missing_aliases)})"
                    )

    if case.expect_hedge_disabled and (
        agg["routewise_hedge_triggered"] > 0 or ml["log_hedge_triggered_rows"] > 0
    ):
        ctx.failures.append(
            f"routewise_unexpected_hedge_when_disabled"
            f"(probe={agg['routewise_hedge_triggered']},logs={ml['log_hedge_triggered_rows']})"
        )

    corroborated = 0
    if case.expect_hedge:
        if agg["routewise_hedge_triggered"] <= 0 and agg["routewise_hedge_dispatches"] <= 0:
            ctx.failures.append("routewise_hedge_enabled_but_never_triggered_in_gateway")
        if ctx.logs is not None and ml["log_hedge_triggered_rows"] <= 0:
            ctx.failures.append("routewise_hedge_enabled_but_zero_hedged_api_logs")
        if ctx.mock_events is not None:
            if ca["multi_stats"]["multi_attempt_requests"] <= 0:
                ctx.failures.append("routewise_hedge_enabled_but_zero_multi_attempt_mock_events")
            if ca["multi_stats"]["overlapping_multi_leg_requests"] <= 0:
                ctx.failures.append("routewise_hedge_enabled_but_no_overlapping_backup_leg_on_mock")
        if ctx.mock_events is not None and ctx.logs is not None:
            hedged_ids = {bid for bid, evs in biz_by_id.items() if len(evs) > 1} | {
                cid
                for cid, row in logs_by_client.items()
                if isinstance((rm := _parse_json_maybe(row.get("routewise_meta"))), Mapping)
                and rm.get("hedge_triggered")
            }
            mismatches = 0
            missing_hedge_timings = 0
            for bid in sorted(hedged_ids):
                evs = sorted(biz_by_id.get(bid, ()), key=lambda e: int(e.get("attempt_seq", 0)))
                row = logs_by_client.get(bid)
                rw_meta = _parse_json_maybe(row.get("routewise_meta")) if row else None
                if (
                    len(evs) != 2
                    or not isinstance(rw_meta, Mapping)
                    or not rw_meta.get("hedge_triggered")
                ):
                    mismatches += 1
                    continue
                e_a, e_b = evs
                a0, a1 = str(e_a.get("endpoint_alias") or ""), str(e_b.get("endpoint_alias") or "")
                r0, r1 = _int_field(e_a, "received_unix_us"), _int_field(e_b, "received_unix_us")
                end0, end1 = _int_field(e_a, "end_us"), _int_field(e_b, "end_us")
                p_ep, b_ep, h_win = (
                    rw_meta.get("primary_provider"),
                    rw_meta.get("backup_provider"),
                    str(rw_meta.get("hedge_winner") or ""),
                )
                p_al = ctx.endpoint_id_to_alias.get(str(p_ep), str(p_ep)) if p_ep else ""
                b_al = ctx.endpoint_id_to_alias.get(str(b_ep), str(b_ep)) if b_ep else ""
                exp_win = p_al if h_win == "primary" else b_al
                logged_ep = row.get("endpoint_id") if row else None
                logged_al = (
                    ctx.endpoint_id_to_alias.get(str(logged_ep), str(logged_ep))
                    if logged_ep
                    else ""
                )
                win_ev = e_a if a0 == exp_win else e_b
                los_ev = e_b if win_ev is e_a else e_a
                win_r = _int_field(win_ev, "received_unix_us")
                win_fc = _int_field(win_ev, "first_content_us")
                los_r = _int_field(los_ev, "received_unix_us")
                los_end = _int_field(los_ev, "end_us")
                if _leg_timing_invalid(e_a) or _leg_timing_invalid(e_b):
                    mismatches += 1
                    continue
                if _leg_timing_missing(e_a) or _leg_timing_missing(e_b):
                    missing_hedge_timings += 1
                    continue
                assert (
                    r0 is not None
                    and r1 is not None
                    and end0 is not None
                    and end1 is not None
                    and win_r is not None
                    and los_r is not None
                    and los_end is not None
                )
                bad_cancel_order = (
                    _is_cancelled_event(los_ev)
                    and win_fc is not None
                    and (los_r + los_end) < (win_r + win_fc)
                )
                if (
                    not a0
                    or not a1
                    or a0 == a1
                    or bad_cancel_order
                    or not (r0 > 0 and r1 > r0 and end0 >= 0 and r1 < r0 + end0)
                    or not p_al
                    or not b_al
                    or p_ep == b_ep
                    or h_win not in ("primary", "backup")
                    or {p_al, b_al} != {a0, a1}
                    or p_al != a0
                    or (logged_al and logged_al != exp_win)
                    or (
                        ctx.client_records is not None
                        and ca["client_winner_by_id"].get(bid) != exp_win
                    )
                    or not _is_ok_event(win_ev)
                    or win_fc is None
                    or end1 < 0
                    or str(los_ev.get("outcome") or "") not in ("cancelled", "ok", "http_error")
                ):
                    mismatches += 1
                    continue
                corroborated += 1
            _append_counts(ctx.failures, [(mismatches, "routewise_hedge_per_id_mismatch")])
            if missing_hedge_timings > 0:
                ctx.missing.append(f"missing_routewise_hedge_leg_timings={missing_hedge_timings}")
            if corroborated <= 0 and missing_hedge_timings == 0:
                ctx.failures.append("routewise_hedge_zero_corroborated_requests")
        _append_counts(
            ctx.failures,
            [(frame_integrity_errors, "routewise_hedge_frame_splicing_or_integrity_errors")],
        )
    return pre_summary, post_summary, corroborated


def _check_nimbus_evidence(
    ctx: _EvalCtx,
    ws: Mapping[str, Any],
    ml: Mapping[str, Any],
    ca: Mapping[str, Any],
    *,
    nimbus_stats: Mapping[str, Any] | None,
    nimbus_events: Sequence[Mapping[str, Any]] | None,
    bypass_results: Sequence[Mapping[str, Any]] | None,
) -> dict[str, Any] | None:
    """Validate Nimbus UDS simulator stats, 1-to-1 per-request leases/RIDs, and tool_bypass."""
    if nimbus_stats is None:
        ctx.missing.append("missing_nimbus_simulator_stats")
        return None
    parsed: dict[str, int] = {}
    for fld in _NIMBUS_REQUIRED_INT_STATS:
        if (v := _int_field(nimbus_stats, fld)) is None:
            ctx.missing.append(f"missing_nimbus_stat:{fld}")
        else:
            parsed[fld] = v
    if len(parsed) != len(_NIMBUS_REQUIRED_INT_STATS):
        return None

    acquires, admitted, declined, completed, released = (
        parsed["acquires_total"],
        parsed["admitted_total"],
        parsed["declined_total"],
        parsed["completed_total"],
        parsed["released_total"],
    )
    _append_counts(
        ctx.failures,
        [
            (parsed["active_leases"], "nimbus_leaked_active_leases"),
            (parsed["disconnected_leaked_leases"], "nimbus_disconnected_leaked_leases"),
            (parsed["dropped_events"], "nimbus_dropped_events"),
            (
                _int_field(nimbus_stats, "missing_bench_id_acquires") or 0,
                "nimbus_missing_bench_id_acquires",
            ),
        ],
    )

    via_routewise = _uses_cloud_routewise(ctx.case)
    if via_routewise:
        counters = ws["agg_counters"]
        if counters["routewise_solves"] < declined or counters["routewise_commits"] != declined:
            ctx.failures.append("nimbus_cloud_routewise_decision_count_mismatch")

    biz_by_id, logs_by_client = ml["business_attempts_by_id"], ml["logs_by_client"]
    local_hits = int(ml["domain_hits"].get("self_hosted", 0))
    dom_map = ctx.alias_to_deployment_type
    client_worker_by_id = ca["client_worker_by_id"]
    worker_workload_route_counts: dict[str, dict[str, dict[str, int]]] = {
        wid: {"long": {"local": 0, "cloud": 0}, "short": {"local": 0, "cloud": 0}}
        for wid in ctx.expected_worker_ids
    }

    if nimbus_events is None:
        ctx.missing.append("missing_nimbus_simulator_events")
    else:
        ev_by_bid: dict[str, dict[str, Any]] = {}
        dup_bids = empty_bids = 0
        for nev in nimbus_events:
            if not isinstance(nev, Mapping):
                continue
            bid = str(nev.get("bench_id") or "")
            if not bid:
                empty_bids += 1
            elif bid in ev_by_bid:
                dup_bids += 1
            else:
                ev_by_bid[bid] = dict(nev)
        _append_counts(
            ctx.failures,
            [
                (empty_bids, "nimbus_events_missing_bench_id"),
                (dup_bids, "nimbus_duplicate_acquire_bench_ids"),
            ],
        )

        # Cross-tabulate worker x workload (long/short) x route (local/cloud) and enforce
        # per-worker RouteWise cloud commit/solve alignment when client worker IDs are available.
        declined_by_worker: Counter[str] = Counter()
        unattributed_declined = 0
        for bid, nev in ev_by_bid.items():
            wid = client_worker_by_id.get(bid)
            if wid is None and len(ctx.expected_worker_ids) == 1:
                wid = ctx.expected_worker_ids[0]
            admitted_flag = nev.get("admitted")
            if admitted_flag is False:
                if wid is None:
                    unattributed_declined += 1
                else:
                    declined_by_worker[wid] += 1
            if wid is not None and isinstance(admitted_flag, bool):
                bucket = worker_workload_route_counts.setdefault(
                    wid,
                    {"long": {"local": 0, "cloud": 0}, "short": {"local": 0, "cloud": 0}},
                )
                wl_kind = "long" if "-L-" in bid else "short"
                bucket[wl_kind]["local" if admitted_flag else "cloud"] += 1

        if via_routewise and ctx.client_records is not None and ev_by_bid:
            if len(ctx.expected_worker_ids) > 1 and unattributed_declined > 0:
                ctx.missing.append(
                    f"missing_client_worker_attribution_for_nimbus_declined={unattributed_declined}"
                )
            elif unattributed_declined == 0:
                w_commits_map = ws["worker_routewise_commits"]
                w_solves_map = ws["worker_routewise_solves"]
                for wid in ctx.expected_worker_ids:
                    if wid not in w_commits_map and wid not in w_solves_map:
                        continue
                    exp_dec = declined_by_worker.get(wid, 0)
                    w_c = w_commits_map.get(wid)
                    w_s = w_solves_map.get(wid)
                    if (w_c is not None and w_c != exp_dec) or (w_s is not None and w_s < exp_dec):
                        ctx.failures.append(
                            f"nimbus_worker_cloud_routewise_commit_mismatch:{wid}"
                            f"(expected_declined={exp_dec},commits={w_c},solves={w_s})"
                        )

        expected_ids = (
            ca["routed_client_ids"]
            if (ctx.client_records is not None and ca["routed_client_ids"])
            else set(biz_by_id)
        )
        mode = ctx.case.nimbus_mode
        if mode in ("admit_all", "decline_50"):
            if mode == "admit_all":
                if acquires <= 0:
                    ctx.failures.append("nimbus_admit_all_zero_acquires")
                if declined != 0:
                    ctx.failures.append(f"nimbus_admit_all_unexpected_declines={declined}")
                if admitted != acquires:
                    ctx.failures.append(
                        f"nimbus_admit_all_mismatch(admitted={admitted},acquires={acquires})"
                    )
                if expected_ids and len(ev_by_bid) != len(expected_ids):
                    ctx.failures.append(
                        f"nimbus_admit_all_event_count_mismatch(expected={len(expected_ids)},events={len(ev_by_bid)})"
                    )
                if ctx.mock_events is not None:
                    local_rids = sum(
                        cnt
                        for a, cnt in ml["endpoint_rid_hits"].items()
                        if dom_map.get(a) == "self_hosted"
                    )
                    if local_hits <= 0 or local_rids != local_hits:
                        ctx.failures.append(
                            f"nimbus_admit_all_missing_rid_on_local_engine"
                            f"(local_hits={local_hits},rid_present={local_rids})"
                        )
            else:
                if acquires < 2:
                    ctx.failures.append(f"nimbus_decline_50_insufficient_acquires={acquires}")
                if admitted + declined != acquires:
                    ctx.failures.append(
                        f"nimbus_decline_50_sum_mismatch(acquires={acquires},admitted={admitted},declined={declined})"
                    )
                if admitted <= 0 or declined <= 0:
                    ctx.failures.append(
                        f"nimbus_decline_50_missing_split(admitted={admitted},declined={declined})"
                    )
                elif not (0.25 <= (declined / acquires) <= 0.75):
                    ctx.failures.append(
                        f"nimbus_decline_50_ratio_out_of_range({declined / acquires:.3f})"
                    )
                if len(ev_by_bid) != acquires:
                    ctx.failures.append(
                        f"nimbus_decline_50_events_mismatch(acquires={acquires},events={len(ev_by_bid)})"
                    )

            if expected_ids and acquires != len(expected_ids):
                ctx.failures.append(
                    f"nimbus_{mode}_acquires_mismatch(expected={len(expected_ids)},acquires={acquires})"
                )
            if completed + released != admitted:
                ctx.failures.append(
                    f"nimbus_{mode}_lease_release_mismatch"
                    f"(admitted={admitted},completed={completed},released={released})"
                )
            if missing_align := expected_ids - set(ev_by_bid):
                ctx.failures.append(f"nimbus_{mode}_missing_acquire_ids={len(missing_align)}")

            seen_leases: set[str] = set()
            seen_rids: set[str] = set()
            bc: Counter[str] = Counter()
            events_completed = 0
            events_released = 0
            for bid, nev in ev_by_bid.items():
                evs = biz_by_id.get(bid, [])
                loc = [e for e in evs if dom_map.get(str(e.get("endpoint_alias"))) == "self_hosted"]
                cld = [
                    e for e in evs if dom_map.get(str(e.get("endpoint_alias"))) == "provider_api"
                ]
                if nev.get("admitted") is True:
                    lid, rid = str(nev.get("lease_id") or ""), str(nev.get("rid") or "")
                    if not lid or not rid:
                        bc["nimbus_admitted_missing_lease_or_rid"] += 1
                    else:
                        if lid in seen_leases:
                            bc["nimbus_duplicate_lease_id"] += 1
                        if rid in seen_rids:
                            bc["nimbus_duplicate_rid"] += 1
                        seen_leases.add(lid)
                        seen_rids.add(rid)
                    is_comp, is_rel, is_abort = (
                        bool(nev.get("completed")),
                        bool(nev.get("released")),
                        bool(nev.get("aborted")),
                    )
                    if is_comp:
                        events_completed += 1
                    if is_rel:
                        events_released += 1
                    if is_comp == is_rel:
                        bc["nimbus_invalid_lease_terminal_state"] += 1
                    if (
                        (bid in ca["client_ok_ids"]) or (len(loc) == 1 and _is_ok_event(loc[0]))
                    ) and (not is_comp or is_abort):
                        bc["nimbus_ok_requests_ended_without_complete"] += 1
                    if ctx.mock_events is not None:
                        if len(loc) != 1:
                            bc["nimbus_admitted_requests_missing_local_attempt"] += 1
                        else:
                            mock_rid = str(loc[0].get("rid") or "")
                            if not loc[0].get("rid_present") or not mock_rid:
                                bc["nimbus_admitted_requests_missing_rid"] += 1
                            elif rid and mock_rid != rid:
                                bc["nimbus_admitted_rid_mismatch"] += 1
                        if cld:
                            bc["nimbus_admitted_requests_hit_cloud"] += 1
                    if ctx.logs is not None:
                        row = logs_by_client.get(bid) or {}
                        if row.get("offload"):
                            bc["nimbus_admitted_requests_unexpected_offload_reason"] += 1
                elif nev.get("admitted") is False:
                    if nev.get("lease_id") is not None:
                        bc["nimbus_declined_minted_lease"] += 1
                    dec_reason = str(nev.get("decision") or "")
                    if not dec_reason.startswith("declined"):
                        bc["nimbus_declined_missing_reason"] += 1
                    if ctx.mock_events is not None:
                        if loc:
                            bc["nimbus_declined_requests_hit_local_engine"] += 1
                        if len(cld) != 1:
                            bc["nimbus_declined_requests_missing_cloud_attempt"] += 1
                    if ctx.logs is not None:
                        row = logs_by_client.get(bid) or {}
                        if via_routewise:
                            decision = _parse_json_maybe(row.get("routewise_meta"))
                            if (
                                not isinstance(decision, Mapping)
                                or not row.get("endpoint_id")
                                or (decision.get("final_endpoint") != row["endpoint_id"])
                            ):
                                bc["nimbus_cloud_routewise_endpoint_mismatch"] += 1
                        off = row.get("offload")
                        if (
                            not off
                            or not str(off).startswith("declined")
                            or (dec_reason and str(off) != dec_reason)
                        ):
                            bc["nimbus_declined_requests_missing_offload_reason"] += 1
                else:
                    bc["nimbus_invalid_lease_terminal_state"] += 1
            if completed != events_completed or released != events_released:
                ctx.failures.append(
                    f"nimbus_{mode}_lease_terminal_summary_mismatch"
                    f"(stats_completed={completed},events_completed={events_completed},"
                    f"stats_released={released},events_released={events_released})"
                )
            ctx.failures.extend(f"{k}={v}" for k, v in sorted(bc.items()))

        elif mode == "tool_bypass":
            _append_counts(
                ctx.failures,
                [
                    (acquires, "nimbus_tool_bypass_unexpected_acquires"),
                    (len(nimbus_events), "nimbus_tool_bypass_unexpected_events"),
                    (local_hits, "nimbus_tool_bypass_unexpected_local_hits"),
                ],
            )
            if bypass_results is None:
                ctx.missing.append("missing_nimbus_tool_bypass_results")
            elif not bypass_results:
                ctx.failures.append("nimbus_tool_bypass_zero_requests_sent")
            else:
                bad_st = miss_tc = miss_off = 0
                stream_modes: set[bool] = set()
                for rec in bypass_results:
                    c = _norm_client(rec)
                    bid = c["id"]
                    if c["status"] != 200 or c["result"] != "ok":
                        bad_st += 1
                    if isinstance(rec.get("stream"), bool):
                        stream_modes.add(rec["stream"])
                    if (wid := c["worker_id"]) is None and len(ctx.expected_worker_ids) == 1:
                        wid = ctx.expected_worker_ids[0]
                    if wid is not None:
                        worker_workload_route_counts.setdefault(
                            wid,
                            {"long": {"local": 0, "cloud": 0}, "short": {"local": 0, "cloud": 0}},
                        )["short"]["cloud"] += 1
                    if ctx.mock_events is not None:
                        evs = biz_by_id.get(bid, [])
                        if len(evs) != 1 or not (
                            dom_map.get(str(evs[0].get("endpoint_alias"))) == "provider_api"
                            and evs[0].get("tool_choice_present") is True
                        ):
                            miss_tc += 1
                    if (
                        ctx.logs is not None
                        and str((logs_by_client.get(bid) or {}).get("offload") or "")
                        != "unsupported_local"
                    ):
                        miss_off += 1
                _append_counts(
                    ctx.failures,
                    [
                        (bad_st, "nimbus_tool_bypass_http_errors"),
                        (miss_tc, "nimbus_tool_bypass_missing_forced_tool_choice_per_request"),
                        (miss_off, "nimbus_tool_bypass_missing_unsupported_local_per_request"),
                    ],
                )
                if len(bypass_results) >= 2 and stream_modes and stream_modes != {False, True}:
                    ctx.failures.append(
                        f"nimbus_tool_bypass_missing_stream_coverage({sorted(stream_modes)})"
                    )

    return {
        **{
            k: nimbus_stats.get(k)
            for k in (
                "mode",
                "tokenizer_mode",
                "is_real_tokenizer",
                "tokenizer_capacity_valid",
                "connected_clients",
                "connections_total",
                "ipc_ms",
                "tokenize_ms",
            )
        },
        **parsed,
        "route_problems": ws["nimbus_route_problems"],
        "worker_workload_route_counts": worker_workload_route_counts,
    }


def evaluate_routing_case(
    *,
    case: RoutingCaseSpec,
    model_id: str,
    endpoint_id_to_alias: Mapping[str, str],
    alias_to_deployment_type: Mapping[str, str],
    expected_worker_ids: Sequence[str],
    routing_probes_by_worker: Mapping[str, Mapping[str, Any] | None] | None,
    mock_events: Sequence[Mapping[str, Any]] | None,
    mock_stats: Mapping[str, Any] | None,
    logs: Sequence[Mapping[str, Any]] | None,
    routed_logical_requests: int | None,
    audit: Mapping[str, Any] | None = None,
    frame_integrity_errors: int = 0,
    nimbus_stats: Mapping[str, Any] | None = None,
    nimbus_events: Sequence[Mapping[str, Any]] | None = None,
    bypass_results: Sequence[Mapping[str, Any]] | None = None,
    expected_workers: Sequence[Mapping[str, Any]] | None = None,
    expected_endpoint_ids: Mapping[str, str] | None = None,
    client_records: Sequence[Mapping[str, Any]] | None = None,
    probe_fetch_errors: Mapping[str, str] | None = None,
    window_bounds_unix_us: tuple[int, int] | None = None,
    pre_window_probe_results: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    post_window_probe_results: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    trial_context: Mapping[str, Any] | None = None,
    frames_per_flush: int = 1,
    profile_cpu: bool = False,
) -> dict[str, Any]:
    """Strictly verify all Section 7 & Section 9 routing invariants from runtime evidence."""
    ctx = _EvalCtx(
        case=case,
        model_id=model_id,
        endpoint_id_to_alias=endpoint_id_to_alias,
        alias_to_deployment_type=alias_to_deployment_type,
        expected_worker_ids=expected_worker_ids,
        expected_roster={
            str(item["worker_id"]): item
            for item in (expected_workers or ())
            if isinstance(item, Mapping) and item.get("worker_id")
        },
        expected_endpoints=(
            {str(k): str(v) for k, v in expected_endpoint_ids.items()}
            if expected_endpoint_ids is not None
            else {
                str(eid): str(alias_to_deployment_type[alias])
                for eid, alias in endpoint_id_to_alias.items()
                if alias in alias_to_deployment_type
            }
        ),
        routing_probes=routing_probes_by_worker,
        probe_fetch_errors=probe_fetch_errors,
        mock_events=mock_events,
        mock_stats=mock_stats,
        logs=logs,
        client_records=client_records,
        window_bounds_unix_us=window_bounds_unix_us,
    )
    if probe_fetch_errors:
        ctx.failures.extend(
            f"routing_probe_fetch_failed:{wid}({err})"
            for wid, err in sorted(probe_fetch_errors.items())
        )

    ws = _check_worker_probes(ctx)
    ml = _analyze_mock_and_logs(ctx)
    ca = _check_client_and_attempts(ctx, ml)

    biz_total, biz_by_id, logs_by_client = (
        ml["business_attempts_total"],
        ml["business_attempts_by_id"],
        ml["logs_by_client"],
    )
    eff_routed = (
        len(ca["routed_client_ids"])
        if (client_records is not None and ca["routed_client_ids"])
        else (
            int(routed_logical_requests) if routed_logical_requests is not None else len(biz_by_id)
        )
    )
    amplification = round(biz_total / eff_routed, 4) if eff_routed > 0 else None

    if (
        routing_probes_by_worker
        and len(expected_worker_ids) > 1
        and eff_routed >= len(expected_worker_ids)
    ):
        for wid in expected_worker_ids:
            if wid in ws["worker_activity_counts"] and ws["worker_activity_counts"][wid] <= 0:
                ctx.failures.append(f"worker_zero_routing_activity:{wid}")

    local_hits, cloud_hits = (
        int(ml["domain_hits"].get("self_hosted", 0)),
        int(ml["domain_hits"].get("provider_api", 0)),
    )
    if mock_events is not None:
        if (
            not case.expect_local_hits
            and not case.expect_cloud_hits
            and not case.run_tool_bypass_probes
            and biz_total <= 0
        ):
            ctx.failures.append("expected_business_attempts_zero")
        if case.expect_local_hits and local_hits <= 0:
            ctx.failures.append("expected_local_path_not_hit(self_hosted_hits=0)")
        if case.expect_cloud_hits and cloud_hits <= 0:
            ctx.failures.append("expected_cloud_path_not_hit(provider_api_hits=0)")
        if case.expect_zero_local_hits and local_hits > 0:
            ctx.failures.append(f"unexpected_local_path_hits(self_hosted_hits={local_hits})")
        if case.expect_zero_cloud_hits and cloud_hits > 0:
            ctx.failures.append(f"unexpected_cloud_path_hits(provider_api_hits={cloud_hits})")

    corroborated_fallbacks = 0
    hybrid_fallbacks = 0
    if case.expect_fallback:
        if mock_events is not None and logs is not None:
            fb_mismatch = spurious_fb = 0
            for bid in sorted(set(biz_by_id) | set(logs_by_client)):
                evs = biz_by_id.get(bid, [])
                row = logs_by_client.get(bid)
                mock_err_evs = [
                    e
                    for e in evs
                    if str(e.get("outcome") or "") == "http_error"
                    or int(e.get("status", 0) or 0) >= 500
                ]
                ok_evs = [e for e in evs if _is_ok_event(e)]
                fa_list = _extract_failed_attempts(row, strategy=case.strategy)
                charged_fa = [item for item in fa_list if not item.get("uncharged")]
                is_fb_flag = bool(
                    row
                    and (row.get("fallback") is True or str(row.get("fallback")).lower() == "true")
                )
                if not mock_err_evs:
                    if row is not None and (charged_fa or (is_fb_flag and not fa_list)):
                        spurious_fb += 1
                    continue
                mock_err_pairs = {
                    (str(e.get("endpoint_alias") or ""), int(e.get("status", 0) or 0))
                    for e in mock_err_evs
                }
                parsed_pairs: set[tuple[str, int]] = set()
                malformed_fa = False
                for item in charged_fa:
                    fa_eid = str(item.get("endpoint_id") or "")
                    fa_st = _int_field(item, "status_code")
                    if not fa_eid or fa_st is None:
                        malformed_fa = True
                        break
                    parsed_pairs.add((endpoint_id_to_alias.get(fa_eid, fa_eid), fa_st))
                if ok_evs:
                    win_aliases = {str(e.get("endpoint_alias") or "") for e in ok_evs}
                    logged_ep = str(row.get("endpoint_id") or "") if row else ""
                    logged_al = endpoint_id_to_alias.get(logged_ep, logged_ep) if logged_ep else ""
                    if (
                        row is None
                        or malformed_fa
                        or not charged_fa
                        or parsed_pairs != mock_err_pairs
                        or (logged_al and logged_al not in win_aliases)
                    ):
                        fb_mismatch += 1
                        continue
                    corroborated_fallbacks += 1
                    if (
                        case.strategy == "hybrid"
                        and any(
                            alias_to_deployment_type.get(al) == "self_hosted" and st >= 500
                            for al, st in parsed_pairs
                        )
                        and any(
                            alias_to_deployment_type.get(al) == "provider_api" for al in win_aliases
                        )
                        and str(row.get("routing_backend") or "") == "cloud"
                    ):
                        hybrid_fallbacks += 1
                elif row is not None and charged_fa:
                    if malformed_fa or not parsed_pairs.issubset(mock_err_pairs):
                        fb_mismatch += 1
            _append_counts(
                ctx.failures,
                [
                    (fb_mismatch, "fallback_failed_attempts_mismatch"),
                    (spurious_fb, "fallback_spurious_log_attribution"),
                ],
            )
            if corroborated_fallbacks <= 0:
                ctx.failures.append("expected_fallback_zero_corroborated_requests")
        elif mock_events is not None and (
            ca["multi_stats"]["multi_attempt_requests"] <= 0
            or sum(ml["endpoint_err_hits"].values()) <= 0
        ):
            ctx.failures.append("expected_fallback_not_observed_on_mock")
        elif logs is not None and ml["log_failed_attempts_rows"] <= 0:
            ctx.failures.append("expected_fallback_metadata_missing_in_api_logs")

    agg = ws["agg_counters"]
    if case.strategy == "hybrid":
        if routing_probes_by_worker and not ws["hybrid_scopes_checked"]:
            ctx.failures.append("hybrid_router_not_instantiated_on_any_worker")
        if routing_probes_by_worker and agg["hybrid_decisions"] <= 0:
            ctx.failures.append("hybrid_router_zero_decisions_recorded")
        if logs is not None:
            if case.expect_local_hits and ml["log_hybrid_backend_counts"].get("local", 0) <= 0:
                ctx.failures.append("hybrid_api_logs_missing_local_backend")
            if case.expect_cloud_hits and ml["log_hybrid_backend_counts"].get("cloud", 0) <= 0:
                ctx.failures.append("hybrid_api_logs_missing_cloud_backend")
        if (
            case.expect_fallback
            and mock_events is not None
            and logs is not None
            and hybrid_fallbacks <= 0
        ):
            ctx.failures.append("hybrid_cross_domain_fallback_not_exercised")

    pre_probe_summary = post_probe_summary = None
    corroborated_hedged = 0
    if case.strategy == "routewise":
        pre_probe_summary, post_probe_summary, corroborated_hedged = _check_routewise_evidence(
            ctx,
            ws,
            ml,
            ca,
            pre_window_probe_results=pre_window_probe_results,
            post_window_probe_results=post_window_probe_results,
            frame_integrity_errors=frame_integrity_errors,
        )

    nimbus_summary = (
        _check_nimbus_evidence(
            ctx,
            ws,
            ml,
            ca,
            nimbus_stats=nimbus_stats,
            nimbus_events=nimbus_events,
            bypass_results=bypass_results,
        )
        if case.strategy == "nimbus"
        else None
    )

    audit_accounted: bool | None = None
    if audit is None:
        ctx.missing.append("missing_reconciliation_audit")
    elif (
        audit.get("accounted") is True
        and not audit.get("issues")
        and not audit.get("missing_evidence")
    ):
        audit_accounted = True
    elif audit.get("accounted") is False or audit.get("issues"):
        audit_accounted = False
        issue_str = ",".join(f"{k}={v}" for k, v in sorted((audit.get("issues") or {}).items()))
        ctx.failures.append(f"billing_reconciliation_failed({issue_str or 'unknown'})")
    else:
        ctx.missing.append("reconciliation_missing_evidence")

    diagnostics: dict[str, Any] = {}
    if profile_cpu:
        profiles = {}
        for wid in expected_worker_ids:
            profile = ((routing_probes_by_worker or {}).get(wid) or {}).get("cpu_profile")
            if (
                not isinstance(profile, Mapping)
                or not profile.get("top_self_time")
                or not ((_float_field(profile, "thread_cpu_ms") or 0) > 0)
            ):
                ctx.missing.append(f"missing_cpu_profile:{wid}")
            else:
                profiles[wid] = profile
        diagnostics["cpu_profile_by_worker"] = profiles
    if frames_per_flush > 1:
        frames = flushes = 0
        for event in mock_events or ():
            count = _int_field(event, "frames_sent") or 0
            if count < 2 or event.get("is_probe") or not _is_ok_event(event):
                continue
            actual = _int_field(event, "content_flushes")
            if actual != 2 + (count - 2) // frames_per_flush:
                ctx.failures.append("incorrect_content_flush_count")
            frames += count
            flushes += actual or 0
        if frames <= flushes:
            ctx.missing.append("missing_grouped_sse_events")
        diagnostics["sse_writes"] = {"content_events": frames, "flushes": flushes}

    dedup_failures, dedup_missing = (
        list(dict.fromkeys(ctx.failures)),
        list(dict.fromkeys(ctx.missing)),
    )
    verified: bool | None = False if dedup_failures else (None if dedup_missing else True)
    total_hits = sum(ml["endpoint_hits"].values())
    wl_ctx = dict(trial_context) if isinstance(trial_context, Mapping) else {}
    return {
        **diagnostics,
        "case_id": case.case_id,
        "strategy": case.strategy,
        "profile": case.profile,
        "is_equalized_overhead": (
            case.profile == "equalized"
            and not case.expect_fallback
            and not case.expect_hedge
            and case.nimbus_mode in (None, "admit_all")
        ),
        "workload": {
            "trial_id": wl_ctx.get("trial_id"),
            "streams": wl_ctx.get("streams"),
            "target_rps": wl_ctx.get("target_rps"),
            "repeat_index": wl_ctx.get("repeat_index", 1),
        },
        "expected_router_class": case.expected_router_class,
        "actual_router_classes_by_worker": ws["worker_router_classes"],
        "expected_candidate_count": case.expected_candidate_count,
        "actual_candidate_counts_by_worker": ws["worker_candidate_counts"],
        "endpoint_weights_by_worker": ws["worker_normalized_weights"],
        "domain_scopes_by_worker": ws["worker_domain_scopes"],
        "verified": verified,
        "failures": dedup_failures,
        "missing_evidence": dedup_missing,
        "accounted": audit_accounted,
        "traffic": {
            "routed_logical_requests": eff_routed,
            "business_upstream_attempts": biz_total,
            "business_attempts_by_worker": dict(sorted(ca["biz_by_worker"].items())),
            "probe_upstream_attempts": ml["probe_attempts_total"],
            "unlabeled_non_probe_requests": ml["unlabeled_non_probe_requests"],
            "upstream_amplification": amplification,
            "endpoint_hits": dict(sorted(ml["endpoint_hits"].items())),
            "endpoint_ratios": (
                {a: round(c / total_hits, 4) for a, c in sorted(ml["endpoint_hits"].items())}
                if total_hits > 0
                else {}
            ),
            "endpoint_cancel_hits": dict(sorted(ml["endpoint_cancel_hits"].items())),
            "domain_hits": dict(sorted(ml["domain_hits"].items())),
            "domain_ratios": (
                {d: round(c / total_hits, 4) for d, c in sorted(ml["domain_hits"].items())}
                if total_hits > 0
                else {}
            ),
        },
        "probe_coverage": {
            "pre_window": pre_probe_summary,
            "post_window": {
                "probe_once_results": post_probe_summary,
                "gateway_probe_ok_by_worker": dict(
                    sorted(ws["worker_probe_ok_by_endpoint"].items())
                ),
                "mock_probe_ok_by_endpoint": dict(sorted(ml["probe_ok_hits_by_endpoint"].items())),
                "probe_attempts_in_window": ml["probe_attempts_in_window"],
                "probe_attempts_out_of_window": ml["probe_attempts_out_of_window"],
            },
        },
        "multi_attempt": {**ca["multi_stats"], "corroborated_hedged_requests": corroborated_hedged},
        "gateway_routing_counters": {
            **{k: (dict(v) if isinstance(v, Counter) else v) for k, v in agg.items()},
            "routing_overhead_ms_by_worker": ws["routing_overhead_ms_by_worker"],
        },
        "log_attribution": {
            "logged_endpoints": dict(sorted(ml["log_endpoints"].items())),
            "offload_reasons": dict(sorted(ml["log_offload_reasons"].items())),
            "fallback_rows": ml["log_fallback_count"],
            "failed_attempts_rows": ml["log_failed_attempts_rows"],
            "hedge_triggered_rows": ml["log_hedge_triggered_rows"],
            "hedge_winner_counts": dict(sorted(ml["log_hedge_winner_counts"].items())),
            "nimbus_destinations": dict(sorted(ml["log_nimbus_dest_counts"].items())),
            "hybrid_backends": dict(sorted(ml["log_hybrid_backend_counts"].items())),
            "hybrid_cross_domain_fallbacks": hybrid_fallbacks,
        },
        "resource_release": {
            "active_bundle_leases": ws["total_active_bundle_leases"],
            "active_routewise_concurrency_slots": (
                None if ws["missing_concurrency_slots"] else ws["total_active_concurrency_slots"]
            ),
            "active_routewise_reservations": agg["routewise_active_reservations"],
            "unmatched_routewise_releases": agg["routewise_unmatched_releases"],
            "stale_epoch_routewise_releases": agg["routewise_stale_epoch_releases"],
            "mock_active_streams": mock_stats.get("active_streams")
            if isinstance(mock_stats, Mapping)
            else None,
            "mock_in_flight": mock_stats.get("in_flight")
            if isinstance(mock_stats, Mapping)
            else None,
            "nimbus_active_leases": nimbus_summary.get("active_leases")
            if nimbus_summary is not None
            else None,
        },
        "nimbus": nimbus_summary,
        "notes": list(case.notes),
    }


def summarize_routing_suite(case_results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Build cross-case routing comparison preserving every (C, R, repeat) workload slice."""
    by_slice: dict[tuple[Any, Any, Any], dict[str, Mapping[str, Any]]] = defaultdict(dict)
    slice_order: list[tuple[Any, Any, Any]] = []
    for r in case_results:
        if not isinstance(r, Mapping):
            continue
        wl = r.get("workload") if isinstance(r.get("workload"), Mapping) else {}
        sk = (wl.get("streams"), wl.get("target_rps"), wl.get("repeat_index", 1))
        if sk not in by_slice:
            slice_order.append(sk)
        by_slice[sk][str(r.get("case_id"))] = r

    def _uniform_weights(rec: Mapping[str, Any]) -> dict[str, float] | None:
        wmap = rec.get("endpoint_weights_by_worker")
        if not isinstance(wmap, Mapping) or not wmap:
            return None
        vals = [v for v in wmap.values() if isinstance(v, Mapping) and v]
        if len(vals) != len(wmap):
            return None
        ref = {str(k): float(v) for k, v in vals[0].items()}
        for other in vals[1:]:
            if set(other) != set(ref) or any(abs(float(other[k]) - ref[k]) > 1e-4 for k in ref):
                return None
        return ref

    paired: list[dict[str, Any]] = []
    for sk in slice_order:
        smap = by_slice[sk]
        for base_id, cand_id, label in (
            ("fixed_paired_equalized", "hybrid_paired_equalized", "Fixed vs Hybrid (equalized)"),
            (
                "fixed_paired_differentiated",
                "hybrid_paired_differentiated",
                "Fixed vs Hybrid (differentiated + fallback)",
            ),
        ):
            if base_id not in smap or cand_id not in smap:
                continue
            b_rec, c_rec = smap[base_id], smap[cand_id]
            b_w, c_w = _uniform_weights(b_rec), _uniform_weights(c_rec)
            weights_match = (
                b_w is not None
                and c_w is not None
                and set(b_w) == set(c_w)
                and all(abs(b_w[k] - c_w[k]) <= 1e-4 for k in b_w)
            )
            paired.append(
                {
                    "label": label,
                    "streams": sk[0],
                    "target_rps": sk[1],
                    "repeat_index": sk[2],
                    "base_case_id": base_id,
                    "candidate_case_id": cand_id,
                    "base_router_classes": b_rec.get("actual_router_classes_by_worker"),
                    "candidate_router_classes": c_rec.get("actual_router_classes_by_worker"),
                    "base_amplification": (b_rec.get("traffic") or {}).get(
                        "upstream_amplification"
                    ),
                    "candidate_amplification": (c_rec.get("traffic") or {}).get(
                        "upstream_amplification"
                    ),
                    "base_verified": b_rec.get("verified"),
                    "candidate_verified": c_rec.get("verified"),
                    "weights_match": weights_match,
                    "pairing_comparable": (
                        b_rec.get("verified") is True
                        and c_rec.get("verified") is True
                        and weights_match
                    ),
                }
            )
    equalized = [
        {
            "case_id": r.get("case_id"),
            "strategy": r.get("strategy"),
            "streams": (r.get("workload") or {}).get("streams"),
            "target_rps": (r.get("workload") or {}).get("target_rps"),
            "repeat_index": (r.get("workload") or {}).get("repeat_index", 1),
            "actual_router_classes": r.get("actual_router_classes_by_worker"),
            "candidate_count": r.get("expected_candidate_count"),
            "routing_overhead_ms_by_worker": (r.get("gateway_routing_counters") or {}).get(
                "routing_overhead_ms_by_worker"
            ),
            "upstream_amplification": (r.get("traffic") or {}).get("upstream_amplification"),
            "verified": r.get("verified"),
        }
        for r in case_results
        if isinstance(r, Mapping) and r.get("is_equalized_overhead") is True
    ]
    any_failed = any(r.get("verified") is False for r in case_results)
    any_missing = any(r.get("verified") is None for r in case_results)
    return {
        "schema_version": 1,
        "total_cases": len(case_results),
        "verified_cases": sum(1 for r in case_results if r.get("verified") is True),
        "failed_cases": sum(1 for r in case_results if r.get("verified") is False),
        "missing_evidence_cases": sum(1 for r in case_results if r.get("verified") is None),
        "suite_verified": False if any_failed else (None if any_missing else bool(case_results)),
        "equalized_overhead": equalized,
        "paired_comparisons": paired,
    }
