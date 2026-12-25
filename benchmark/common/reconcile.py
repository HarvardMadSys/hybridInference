"""Shared per-request billing, log, counter, and resource reconciliation for benchmarks.

Covers single-worker long streaming, short JSON, and short streaming workloads without
assuming ``frames == completion_tokens`` globally or treating client timeouts as free.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

_CLIENT_REQUEST_ID_RE = re.compile(r"[\x21-\x7e]{1,128}")
_INTERRUPTED_RESULTS = frozenset(
    {"timeout", "read", "transport", "truncated", "corrupt", "drain_timeout", "stream_err"}
)


@dataclass(frozen=True)
class UsageContract:
    """Fixture-specific token and pricing contract for deterministic reconciliation."""

    prompt_tokens: int = 16
    completion_tokens: int = 1
    price_per_million_prompt: Decimal = Decimal("1")
    price_per_million_completion: Decimal = Decimal("1")
    store_full_content: bool = False
    frames: int = 0
    prompt_bytes: int = 1024
    frame_interval_ms: float = 0.0
    padding_style: Literal["throughput", "streaming"] = "throughput"

    @classmethod
    def standard_synthetic(
        cls,
        *,
        frames: int,
        price_per_million: str | Decimal = "1",
        store_full_content: bool = False,
        prompt_bytes: int = 1024,
        frame_interval_ms: float = 0.0,
        padding_style: Literal["throughput", "streaming"] = "throughput",
        prompt_tokens: int = 16,
        completion_tokens: int | None = None,
    ) -> UsageContract:
        """Build the standard synthetic fixture contract (16 prompt, max(1, frames) completion)."""
        price = Decimal(str(price_per_million))
        comp = max(1, frames) if completion_tokens is None else completion_tokens
        return cls(
            prompt_tokens=prompt_tokens,
            completion_tokens=comp,
            price_per_million_prompt=price,
            price_per_million_completion=price,
            store_full_content=store_full_content,
            frames=frames,
            prompt_bytes=prompt_bytes,
            frame_interval_ms=frame_interval_ms,
            padding_style=padding_style,
        )

    def expected_micro_usd(self, prompt_tokens: int, completion_tokens: int) -> int:
        """Compute expected integer micro-USD cost from token counts and configured prices."""
        micro_usd = (
            Decimal(prompt_tokens) * self.price_per_million_prompt
            + Decimal(completion_tokens) * self.price_per_million_completion
        )
        return int(micro_usd.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def distribution_ms(values_us: Iterable[int | float]) -> dict[str, float | int | None]:
    """Nearest-rank percentiles in milliseconds from microsecond samples."""
    ordered = sorted(values_us)
    return {
        "n": len(ordered),
        **{
            k: round(ordered[math.ceil(q * len(ordered)) - 1] / 1000, 4) if ordered else None
            for k, q in [("p50", 0.5), ("p95", 0.95), ("p99", 0.99), ("p999", 0.999), ("max", 1)]
        },
    }


def _build_streaming_padding(target_bytes: int) -> str:
    if target_bytes <= 64:
        return ""
    unit = "HybridInference高并发流式压测上下文填充数据 benchmark padding text. "
    chunks: list[str] = []
    byte_len = 0
    limit = target_bytes - 64
    unit_bytes = len(unit.encode("utf-8"))
    while byte_len < limit:
        chunks.append(unit)
        byte_len += unit_bytes
    raw = "".join(chunks).encode("utf-8")
    if len(raw) > limit:
        raw = raw[:limit]
        while raw and (raw[-1] & 0xC0) == 0x80:
            raw = raw[:-1]
        if raw and raw[-1] >= 0x80:
            raw = raw[:-1]
    return raw.decode("utf-8", errors="ignore")


def estimate_cancelled_usage(bench_id: str, contract: UsageContract, chars: int) -> tuple[int, int]:
    """Recompute gateway estimated usage independently of observed database charges."""
    from serving.utils.tokens import (
        INLINE_ESTIMATE_MAX_CHARS,
        estimate_prompt_tokens_bounded,
        estimate_texts_tokens_bounded,
    )

    if contract.padding_style == "streaming":
        padding = _build_streaming_padding(contract.prompt_bytes)
        content = (
            f"[bench_id:{bench_id}][frames:{contract.frames}]"
            f"[interval_ms:{contract.frame_interval_ms:.3f}] {padding}"
        )
    else:
        tag = f"[bench_id:{bench_id}]"
        pad_len = max(0, contract.prompt_bytes - len(tag))
        content = tag + ("bench text " * (contract.prompt_bytes // 11 + 1))[:pad_len]
    prompt = estimate_prompt_tokens_bounded([{"role": "user", "content": content}])
    frames_text = "".join(f"[{i:06d}]" for i in range(contract.frames))
    output = estimate_texts_tokens_bounded(
        [frames_text[:chars]], max_chars=INLINE_ESTIMATE_MAX_CHARS
    )
    return prompt, output


async def snapshot_counters(
    db: Any, *, bucketed: bool = True
) -> dict[tuple[str, ...], tuple[int, int]]:
    """Read per-user, per-key, and per-scope billing counters from PostgreSQL.

    When *bucketed* is True (default), keys include the accounting period/day
    ``(kind, entity_id, period)`` so runs crossing UTC day or month boundaries
    never subtract counters across different accounting periods.
    """
    if bucketed:
        rows = await db.fetch(
            """
            SELECT 'user' AS kind, user_id AS entity, day AS bucket,
                   requests::bigint AS reqs, round(cost_usd * 1000000)::bigint AS micro
            FROM user_daily_cost
            UNION ALL
            SELECT 'key' AS kind, key_id::text AS entity, day AS bucket,
                   requests::bigint AS reqs, round(cost_usd * 1000000)::bigint AS micro
            FROM api_key_daily_cost
            UNION ALL
            SELECT 'scope' AS kind, scope_id AS entity, period AS bucket,
                   requests::bigint AS reqs, round(cost_usd * 1000000)::bigint AS micro
            FROM spend_counters
            """
        )
        return {(r[0], r[1], r[2]): (int(r[3]), int(r[4])) for r in rows}
    rows = await db.fetch(
        """
        SELECT 'user', user_id, sum(requests), round(sum(cost_usd) * 1000000)::bigint
        FROM user_daily_cost GROUP BY 2
        UNION ALL
        SELECT 'key', key_id::text, sum(requests), round(sum(cost_usd) * 1000000)::bigint
        FROM api_key_daily_cost GROUP BY 2
        UNION ALL
        SELECT 'scope', scope_id || left(period, 2), sum(requests),
               round(sum(cost_usd) * 1000000)::bigint
        FROM spend_counters GROUP BY 2
        """
    )
    return {(r[0], r[1]): (int(r[2]), int(r[3])) for r in rows}


def _normalize_upstream(
    upstream: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> tuple[dict[str, list[dict[str, Any]]], int, int]:
    """Normalize mock upstream records (either per-attempt event list or legacy timings dict)."""
    by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if upstream is None:
        return by_id, 0, 0
    if isinstance(upstream, Mapping):
        for bench_id, timing_us in upstream.items():
            if not bench_id:
                continue
            by_id[str(bench_id)].append(
                {
                    "bench_id": str(bench_id),
                    "endpoint_alias": "primary",
                    "attempt_seq": 1,
                    "first_content_us": int(timing_us)
                    if isinstance(timing_us, (int, float))
                    else -1,
                    "status": 200,
                    "outcome": "ok",
                }
            )
    else:
        for ev in upstream:
            if not isinstance(ev, Mapping):
                continue
            bench_id = str(ev.get("bench_id") or "")
            if not bench_id:
                continue
            by_id[bench_id].append(dict(ev))
    total_attempts = sum(len(evs) for evs in by_id.values())
    multi_attempt = sum(1 for evs in by_id.values() if len(evs) > 1)
    return by_id, total_attempts, multi_attempt


def _normalize_request_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize Go ``requests`` arrival rows and Go ``load`` streamRecord rows."""
    bench_id = str(row.get("ID") if "ID" in row else row.get("id", ""))
    account = int(row.get("Account") if "Account" in row else row.get("account", 0))
    result = str(row.get("Result") if "Result" in row else row.get("result", ""))
    status = int(row.get("Status") if "Status" in row else row.get("status", 0))
    finish = int(row.get("Finish") if "Finish" in row else row.get("finish_unix_us", 0))
    phase = str(row.get("phase") or row.get("Phase") or "window")
    frames_seen = row.get("frames_seen") if "frames_seen" in row else row.get("FramesSeen")
    expected_frames = (
        row.get("expected_frames") if "expected_frames" in row else row.get("ExpectedFrames")
    )
    saw_done = row.get("saw_done") if "saw_done" in row else row.get("SawDone")
    saw_usage = row.get("saw_usage") if "saw_usage" in row else row.get("SawUsage")
    return {
        "bench_id": bench_id,
        "account": account,
        "result": result,
        "status": status,
        "finish_unix_us": finish,
        "phase": phase,
        "frames_seen": int(frames_seen) if isinstance(frames_seen, int) else None,
        "expected_frames": int(expected_frames) if isinstance(expected_frames, int) else None,
        "saw_done": bool(saw_done) if isinstance(saw_done, bool) else None,
        "saw_usage": bool(saw_usage) if isinstance(saw_usage, bool) else None,
    }


def _is_bucketed_counters(
    before: Mapping[tuple[str, ...], tuple[int, int]],
    after: Mapping[tuple[str, ...], tuple[int, int]],
) -> bool:
    for key in before:
        return len(key) == 3
    for key in after:
        return len(key) == 3
    return False


def _counter_summary_by_kind(
    before: Mapping[tuple[str, ...], tuple[int, int]],
    after: Mapping[tuple[str, ...], tuple[int, int]],
    *,
    bucketed: bool,
) -> tuple[dict[tuple[str, str], tuple[int, int]], int]:
    """Collapse period-bucketed deltas to ``(kind, entity_scope)`` while checking negative buckets."""
    collapsed: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    negative_buckets = 0
    for key in before.keys() | after.keys():
        n1, c1 = after.get(key, (0, 0))
        n0, c0 = before.get(key, (0, 0))
        dn, dc = n1 - n0, c1 - c0
        if dn < 0 or dc < 0:
            negative_buckets += 1
        if bucketed:
            kind, entity, bucket = key[0], key[1], key[2]
            target = ("scope", entity + bucket[:2]) if kind == "scope" else (kind, entity)
        else:
            target = (key[0], key[1])
        collapsed[target][0] += dn
        collapsed[target][1] += dc
    return {k: (v[0], v[1]) for k, v in collapsed.items()}, negative_buckets


def reconcile_trial(
    *,
    requests: Sequence[Mapping[str, Any]] | None,
    logs: Sequence[Mapping[str, Any]] | None,
    samples: Mapping[str, Any] | None,
    owners: Sequence[tuple[str, int, str]] | None,
    before_counters: Mapping[tuple[str, ...], tuple[int, int]] | None,
    after_counters: Mapping[tuple[str, ...], tuple[int, int]] | None,
    contract: UsageContract,
    request_probe: str | None = "detail",
    upstream: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    drain_state: Mapping[str, Any] | None = None,
    require_drain_evidence: bool = True,
) -> dict[str, Any]:
    """Audit per-request delivery, upstream attempts, logs, charges, counters, and resource release.

    Returns a structured reconciliation report where ``accounted`` is ``True`` only when
    all required evidence is present and zero discrepancies exist. Missing evidence yields
    ``accounted=None`` (never ``True``); concrete discrepancies yield ``accounted=False``.
    """
    issues: Counter[str] = Counter()
    missing_evidence: list[str] = []

    if request_probe == "no-log":
        missing_evidence.append("no_log_mode_unaccounted")
    if requests is None:
        missing_evidence.append("missing_client_requests")
    if logs is None:
        missing_evidence.append("missing_api_logs")
    if owners is None or len(owners) == 0:
        missing_evidence.append("missing_account_owners")
    if before_counters is None or after_counters is None:
        missing_evidence.append("missing_account_counters")
    if samples is None:
        missing_evidence.append("missing_probe_samples")

    if require_drain_evidence:
        if drain_state is None:
            missing_evidence.append("missing_drain_state")
        else:
            if drain_state.get("reservations_after") is None:
                missing_evidence.append("missing_reservations_count")
            if drain_state.get("ledgers") is None:
                missing_evidence.append("missing_ledger_handoff_state")
            if drain_state.get("log_queue") is None and request_probe != "no-log":
                missing_evidence.append("missing_log_queue_state")

    norm_requests = [_normalize_request_row(r) for r in (requests or ())]
    raw_logs = list(logs or ())
    sample_map = dict(samples or {})
    owner_list = list(owners or ())
    before_map = dict(before_counters or {})
    after_map = dict(after_counters or {})

    upstream_by_id, upstream_attempts, multi_attempt = _normalize_upstream(upstream)
    busy_ids = set(sample_map.get("busy") or ())
    cancelled_map = sample_map.get("cancelled") or {}
    charges_map = sample_map.get("charges") or {}
    writes_map = sample_map.get("writes") or {}
    req_id_map = sample_map.get("request_id_map") or {}

    persisted: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for log in raw_logs:
        uid = str(log.get("client") or "")
        if uid in persisted:
            issues["duplicate"] += 1
        persisted[uid].append(log)

    seen_bench_ids: set[str] = set()
    expected_counts: Counter[tuple[str, str]] = Counter()
    expected_amounts: Counter[tuple[str, str]] = Counter()
    expected_bucket_counts: Counter[tuple[str, str, str]] = Counter()
    expected_bucket_amounts: Counter[tuple[str, str, str]] = Counter()
    bucketed = _is_bucketed_counters(before_map, after_map)
    has_billing_day = bool(raw_logs) and all(log.get("billing_day") for log in raw_logs)

    phase_counts: Counter[str] = Counter()
    commit_lags_us: list[int] = []
    client_ok = 0
    routed_requests = 0
    expected_logs = 0
    logged_micro_usd = sum(int(log.get("amount") or 0) for log in raw_logs)

    for req in norm_requests:
        uid = req["bench_id"]
        phase_counts[req["phase"]] += 1
        if not uid or not _CLIENT_REQUEST_ID_RE.fullmatch(uid):
            issues["invalid_bench_id"] += 1
        elif uid in seen_bench_ids:
            issues["duplicate_bench_id"] += 1
        else:
            seen_bench_ids.add(uid)

        matches = persisted.pop(uid, [])
        if not owner_list or req["account"] < 0 or req["account"] >= len(owner_list):
            issues["invalid_account_index"] += 1
            continue
        owner, key, project = owner_list[req["account"]]
        attempts = upstream_by_id.get(uid, [])
        has_upstream = bool(attempts)
        cancellation = cancelled_map.get(uid)
        observed_charges = charges_map.get(uid, [])
        mapped_server_ids = req_id_map.get(uid)

        result = req["result"]
        status = req["status"]
        if result != "dropped":
            routed_requests += 1

        if result == "dropped":
            if has_upstream or matches or observed_charges:
                issues["dropped_request_activity"] += 1
            continue

        success = result == "ok"
        interrupted = result in _INTERRUPTED_RESULTS
        usage: tuple[int, int] | None = None
        estimated = False

        if success:
            client_ok += 1
            if cancellation:
                issues["unexpected_cancellation"] += 1
            if contract.frames > 0:
                if req["frames_seen"] is not None and req["frames_seen"] != contract.frames:
                    issues["incomplete_stream_delivery"] += 1
                if req["saw_done"] is False:
                    issues["missing_stream_done"] += 1
            usage = (contract.prompt_tokens, contract.completion_tokens)
        elif cancellation and (interrupted or status in (499, 504)):
            if not interrupted and status != cancellation["status"]:
                issues["status"] += 1
            status = cancellation["status"]
            estimated = bool(cancellation["estimated"])
            if estimated:
                chars = int(cancellation["chars"])
                if chars > contract.frames * 8 or chars % 8:
                    issues["invalid_prefix"] += 1
                if not cancellation["usage"]:
                    issues["missing_usage"] += 1
                usage = estimate_cancelled_usage(uid, contract, chars)
            elif cancellation["usage"]:
                usage = (contract.prompt_tokens, contract.completion_tokens)
                if not has_upstream:
                    issues["missing_upstream"] += 1
            elif has_upstream:
                issues["missing_usage"] += 1
        elif interrupted:
            status = int(matches[0]["status_code"]) if matches else 0
            if status == 200 or (status == 0 and has_upstream):
                usage = (contract.prompt_tokens, contract.completion_tokens)
                if not has_upstream:
                    issues["missing_upstream"] += 1
            elif status in (499, 504):
                issues["missing_cancellation"] += 1

        amount = contract.expected_micro_usd(*usage) if usage else 0

        for log in matches:
            if log.get("user_id") != owner or str(log.get("kid")) != str(key):
                issues["identity"] += 1
            if int(log.get("status_code") or 0) != status:
                issues["status"] += 1
            if mapped_server_ids and log.get("request_id") not in mapped_server_ids:
                issues["request_id_mismatch"] += 1
            if usage:
                if (
                    int(log.get("amount") or 0) != amount
                    or (
                        int(log.get("prompt_tokens") or 0),
                        int(log.get("completion_tokens") or 0),
                    )
                    != usage
                    or bool(log.get("estimated")) != estimated
                ):
                    issues["usage_or_cost"] += 1
            elif int(log.get("amount") or 0) != 0:
                issues["error_cost"] += 1
            if success:
                if bool(log.get("has_content")) != contract.store_full_content:
                    issues["content_mode"] += 1
                req_id = log.get("request_id")
                if req_id in writes_map and req["finish_unix_us"] > 0:
                    commit_lags_us.append(int(writes_map[req_id]) - req["finish_unix_us"])

        is_pre_upstream_refusal = (status == 503 and uid in busy_ids and not has_upstream) or (
            status in (401, 429) and not has_upstream
        )
        should_be_logged = request_probe != "no-log" and (
            bool(usage)
            or bool(cancellation)
            or bool(observed_charges)
            or (status >= 500 and not is_pre_upstream_refusal)
            or (has_upstream and not is_pre_upstream_refusal)
        )
        if should_be_logged:
            expected_logs += 1
        if not matches and request_probe != "no-log":
            if usage or cancellation or observed_charges:
                issues["missing"] += 1
            elif status >= 500 and not is_pre_upstream_refusal:
                issues["unlogged_5xx"] += 1
            elif has_upstream and not is_pre_upstream_refusal:
                issues["unlogged_upstream_attempt"] += 1

        if usage:
            for scope_key in (
                ("user", owner),
                ("key", str(key)),
                ("scope", project + "d:"),
                ("scope", project + "m:"),
            ):
                expected_counts[scope_key] += 1
                expected_amounts[scope_key] += amount
            if bucketed and has_billing_day and matches:
                bday = str(matches[0]["billing_day"])
                bmonth = bday[:7]
                for bkey in (
                    ("user", owner, bday),
                    ("key", str(key), bday),
                    ("scope", project, f"d:{bday}"),
                    ("scope", project, f"m:{bmonth}"),
                ):
                    expected_bucket_counts[bkey] += 1
                    expected_bucket_amounts[bkey] += amount

        if request_probe not in ("light", None) and observed_charges != (
            [[key, amount]] if usage else []
        ):
            issues["charge"] += 1

    if persisted:
        issues["unexpected"] += sum(len(v) for v in persisted.values())

    # Compare account / key / project counter deltas.
    collapsed_deltas, neg_buckets = _counter_summary_by_kind(
        before_map, after_map, bucketed=bucketed
    )
    if neg_buckets > 0:
        issues["negative_counter_delta"] += neg_buckets

    if bucketed and has_billing_day and not issues["missing"]:
        for bkey in before_map.keys() | after_map.keys() | expected_bucket_counts.keys():
            n1, c1 = after_map.get(bkey, (0, 0))
            n0, c0 = before_map.get(bkey, (0, 0))
            if (n1 - n0, c1 - c0) != (
                expected_bucket_counts[bkey],
                expected_bucket_amounts[bkey],
            ):
                issues[bkey[0] + "_counter"] += 1
    else:
        for key in collapsed_deltas.keys() | expected_counts.keys():
            dn, dc = collapsed_deltas.get(key, (0, 0))
            if (dn, dc) != (expected_counts[key], expected_amounts[key]):
                issues[key[0] + "_counter"] += 1

    # Check post-drain resource release and queue/ledger health.
    reservations_after: int | None = None
    mock_active_after: int | None = None
    if drain_state is not None:
        res_val = drain_state.get("reservations_after")
        if res_val is not None:
            reservations_after = int(res_val)
            if reservations_after != 0:
                issues["unsettled_reservations"] += reservations_after
        mock_act = drain_state.get("mock_active_streams")
        if mock_act is not None:
            mock_active_after = int(mock_act)
            if mock_active_after != 0:
                issues["leaked_upstream_streams"] += mock_active_after
        if drain_state.get("backend_drain_timed_out"):
            issues["drain_timeout"] += 1
        if drain_state.get("logs_finished") is False and request_probe != "no-log":
            issues["unflushed_logs"] += 1
        ledgers = drain_state.get("ledgers")
        if isinstance(ledgers, list):
            for ledger in ledgers:
                if not (ledger.get("confirmed") and ledger.get("finished")):
                    issues["unconfirmed_ledger"] += 1
        log_q = drain_state.get("log_queue")
        if isinstance(log_q, Mapping) and request_probe != "no-log":
            dropped_n = max(
                int(log_q.get("dropped_window", 0)),
                int(log_q.get("post_drain_dropped_window", 0)),
            )
            failed_n = max(
                int(log_q.get("failed_window", 0)),
                int(log_q.get("post_drain_failed_window", 0)),
            )
            if dropped_n > 0:
                issues["log_queue_dropped"] += dropped_n
            if failed_n > 0:
                issues["log_queue_failed"] += failed_n
            if int(log_q.get("qsize", 0)) > 0:
                issues["unflushed_logs"] += int(log_q.get("qsize", 0))

    def _delta_sum(kind: str, suffix: str | None = None) -> int:
        return sum(
            dc
            for (k, entity), (_, dc) in collapsed_deltas.items()
            if k == kind and (suffix is None or entity.endswith(suffix))
        )

    expected_micro_usd = sum(expected_amounts.values()) // 4
    charged_micro_usd = _delta_sum("user")

    if issues:
        accounted: bool | None = False
    elif missing_evidence:
        accounted = None
    else:
        accounted = True

    return {
        "accounted": accounted,
        "missing_evidence": missing_evidence,
        "issues": dict(issues),
        "rows": len(raw_logs),
        "expected_logs": expected_logs,
        "client_requests": len(norm_requests),
        "client_ok": client_ok,
        "phase_counts": dict(phase_counts),
        "upstream_attempts": upstream_attempts,
        "upstream_unique_requests": len(upstream_by_id),
        "multi_attempt_requests": multi_attempt,
        "upstream_amplification": (
            round(upstream_attempts / routed_requests, 4) if routed_requests > 0 else None
        ),
        "expected_micro_usd": expected_micro_usd,
        "logged_micro_usd": logged_micro_usd,
        "charged_micro_usd": charged_micro_usd,
        "key_delta_micro_usd": _delta_sum("key"),
        "scope_daily_delta_micro_usd": _delta_sum("scope", "d:"),
        "scope_monthly_delta_micro_usd": _delta_sum("scope", "m:"),
        "reservations_after": reservations_after,
        "mock_active_after": mock_active_after,
        "client_end_to_commit_ack_ms": distribution_ms(commit_lags_us),
    }
