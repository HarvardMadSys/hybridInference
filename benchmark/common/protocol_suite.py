"""Real-gateway end-to-end protocol parity, input-profile, tool, reasoning, and anomaly suite.

Exercises an unmodified local gateway worker (``gateway_runner.py``) against an
isolated PostgreSQL database and an OpenAI-only loopback Go mock upstream
(``/v1/chat/completions`` only, proving ``/v1/messages`` executes the real
Anthropic-to-OpenAI translation path).

Run standalone on Linux:

    uv run python -m benchmark.common.protocol_suite --output /tmp/proto/protocol_checks.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import tempfile
import time
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import aiohttp
import asyncpg

from benchmark.common import harness
from benchmark.common.cluster import ResourceScope, apply_cpu_affinity, resolve_go_engine
from benchmark.common.config import (
    ConfigError,
    CpuPlan,
    auto_shared_cpu_plan,
    load_cpu_plan,
    validate_cpu_plan,
)
from benchmark.common.database import managed_database
from benchmark.common.protocols import (
    SUPPORTED_PROTOCOLS,
    StreamingPrefixTracker,
    attach_auth_headers,
    build_protocol_request,
    compare_protocol_parity,
    expected_log_surface,
    expected_mock_tool_summaries,
    protocol_endpoint_path,
    serialize_protocol_body,
    summarize_context_overhead,
    validate_json_response,
    validate_sse_stream,
)
from benchmark.common.reconcile import (
    _is_iso_day,
    _is_valid_sample_phase,
    _parse_charge_entry,
    _parse_spend_charged_days,
    estimate_body_prompt_tokens,
    snapshot_counters,
)


async def _wait_gateway_idle(
    session: aiohttp.ClientSession,
    gw_url: str,
    mock_url: str,
    *,
    timeout_sec: float = 15.0,
) -> tuple[bool, dict[str, Any]]:
    """Wait until mock streams, gateway log queue, ledgers, reservations, and pools drain."""
    deadline = time.monotonic() + timeout_sec
    last_state: dict[str, Any] = {}
    while time.monotonic() < deadline:
        async with session.get(f"{mock_url}/__mock__/stats") as r_m:
            mock_stats = await r_m.json()
        async with session.get(f"{gw_url}/__bench__/progress") as r_p:
            prog = await r_p.json()
        async with session.get(f"{gw_url}/__bench__/telemetry") as r_t:
            tel = await r_t.json()
        last_state = {"mock": mock_stats, "progress": prog, "telemetry": tel}
        logs_done = isinstance(prog.get("logs"), dict) and prog["logs"].get("finished") is True
        ledgers_done = isinstance(prog.get("ledgers"), list) and all(
            isinstance(x, dict) and x.get("finished") is True for x in prog["ledgers"]
        )
        qsize = (tel.get("log_queue") or {}).get("qsize")
        up_acq = (tel.get("upstream_http") or {}).get("acquired")
        req_in_use = ((tel.get("db_pools") or {}).get("request_pool") or {}).get("in_use")
        if (
            mock_stats.get("active_streams") == 0
            and mock_stats.get("in_flight", 0) == 0
            and logs_done
            and prog.get("reserved") == 0
            and ledgers_done
            and qsize == 0
            and up_acq == 0
            and req_in_use == 0
        ):
            return True, last_state
        await asyncio.sleep(0.05)
    return False, last_state


async def _send_stream_request(
    session: aiohttp.ClientSession,
    *,
    gw_url: str,
    protocol: str,
    api_key: str,
    body: dict[str, Any],
    headers: dict[str, str],
    slow_read_ms: float = 0.0,
    disconnect_after_frames: int | None = None,
    timeout_sec: float = 30.0,
) -> dict[str, Any]:
    """Send one streaming HTTP request using exact UTF-8 compact JSON bytes.

    When *disconnect_after_frames* is set, closes the stream immediately after receiving
    that many semantic numbered content frames (not arbitrary TCP read chunks).
    """
    url = f"{gw_url}{protocol_endpoint_path(protocol)}"
    req_headers = attach_auth_headers(headers, protocol=protocol, api_key=api_key)
    raw_body = serialize_protocol_body(body)
    t0 = time.perf_counter_ns()
    chunks: list[tuple[int, bytes]] = []
    status = 0
    cancelled_early = False
    error: str | None = None
    tracker = (
        StreamingPrefixTracker(protocol, target_frames=disconnect_after_frames)
        if disconnect_after_frames is not None
        else None
    )

    try:
        async with session.post(
            url,
            data=raw_body,
            headers=req_headers,
            timeout=aiohttp.ClientTimeout(total=timeout_sec),
        ) as resp:
            status = resp.status
            if status != 200:
                err_raw = await resp.read()
                error = err_raw.decode("utf-8", errors="replace")[:300]
            else:
                async for raw in resp.content.iter_any():
                    if not raw:
                        continue
                    ts_us = (time.perf_counter_ns() - t0) // 1000
                    chunks.append((ts_us, raw))
                    if tracker is not None and tracker.feed(raw):
                        cancelled_early = tracker.reached_target and not tracker.errors
                        resp.close()
                        break
                    if slow_read_ms > 0:
                        await asyncio.sleep(slow_read_ms / 1000.0)
    except Exception as exc:
        error = f"{type(exc).__name__}:{exc}"
    elapsed_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)
    return {
        "status": status,
        "chunks": chunks,
        "sent_bytes": len(raw_body),
        "elapsed_ms": elapsed_ms,
        "cancelled_early": cancelled_early,
        "frames_received_before_cancel": tracker.expected_next if tracker is not None else 0,
        "prefix_errors": list(tracker.errors) if tracker is not None else [],
        "error": error,
    }


async def _send_json_request(
    session: aiohttp.ClientSession,
    *,
    gw_url: str,
    protocol: str,
    api_key: str,
    body: dict[str, Any],
    headers: dict[str, str],
    timeout_sec: float = 30.0,
) -> dict[str, Any]:
    """Send one non-streaming HTTP request using exact UTF-8 compact JSON bytes."""
    url = f"{gw_url}{protocol_endpoint_path(protocol)}"
    req_headers = attach_auth_headers(headers, protocol=protocol, api_key=api_key)
    raw_body = serialize_protocol_body(body)
    t0 = time.perf_counter_ns()
    status = 0
    payload: dict[str, Any] | None = None
    response_bytes = 0
    error: str | None = None
    try:
        async with session.post(
            url,
            data=raw_body,
            headers=req_headers,
            timeout=aiohttp.ClientTimeout(total=timeout_sec),
        ) as resp:
            status = resp.status
            raw = await resp.read()
            response_bytes = len(raw)
            if status == 200:
                payload = json.loads(raw.decode("utf-8"))
            else:
                error = raw.decode("utf-8", errors="replace")[:300]
    except Exception as exc:
        error = f"{type(exc).__name__}:{exc}"
    elapsed_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)
    return {
        "status": status,
        "payload": payload,
        "sent_bytes": len(raw_body),
        "response_bytes": response_bytes,
        "elapsed_ms": elapsed_ms,
        "error": error,
    }


async def _fetch_owners(db: asyncpg.Connection) -> list[tuple[str, int, str]]:
    """Fetch seeded ``(user_id, api_key_id, project_id)`` tuples in key-file order."""
    rows = await db.fetch("SELECT user_id, id, project_id FROM api_keys ORDER BY id")
    return [(str(r[0]), int(r[1]), str(r[2])) for r in rows]


async def _fetch_logs_since(db: asyncpg.Connection, last_log_id: int) -> list[dict[str, Any]]:
    """Fetch every ``api_logs`` row written since *last_log_id* without collapsing duplicates."""
    rows = await db.fetch(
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
        WHERE id > $1
        ORDER BY id""",
        last_log_id,
    )
    return [dict(r) for r in rows]


async def _fetch_probe_samples(session: aiohttp.ClientSession, gw_url: str) -> dict[str, Any]:
    async with session.get(f"{gw_url}/__bench__/samples") as resp:
        data = await resp.json()
    return dict(data) if isinstance(data, dict) else {}


async def _fetch_mock_events(session: aiohttp.ClientSession, mock_url: str) -> list[dict[str, Any]]:
    async with session.get(f"{mock_url}/__mock__/events?after=0") as resp:
        data = await resp.json()
    evs = data.get("events")
    return list(evs) if isinstance(evs, list) else []


async def _reset_case(
    session: aiohttp.ClientSession, gw_url: str, mock_url: str, db: asyncpg.Connection
) -> tuple[dict[tuple[str, ...], tuple[int, int]], int]:
    async with session.post(f"{mock_url}/__mock__/reset") as resp:
        await resp.read()
    async with session.post(f"{gw_url}/__bench__/begin") as resp:
        await resp.read()
    async with session.post(f"{gw_url}/__bench__/reset") as resp:
        await resp.read()
    before = await snapshot_counters(db, bucketed=True)
    last_log_id = int(await db.fetchval("SELECT coalesce(max(id), 0) FROM api_logs"))
    return before, last_log_id


def verify_mock_received_tools(
    mock_event: Mapping[str, Any] | None,
    expected_tools: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Verify Mock upstream actually received valid tool definitions matching expected schemas."""
    exp_list = [dict(t) for t in expected_tools]
    if not isinstance(mock_event, Mapping):
        return {
            "ok": False,
            "reason": "missing_mock_event",
            "expected_count": len(exp_list),
            "observed_count": 0,
        }
    obs_count = int(mock_event.get("tools_count") or 0)
    obs_tools_raw = mock_event.get("tools")
    obs_tools = list(obs_tools_raw) if isinstance(obs_tools_raw, list) else []
    if not exp_list:
        ok = obs_count == 0 and len(obs_tools) == 0
        return {
            "ok": ok,
            "reason": None if ok else f"unexpected_tools:count={obs_count}",
            "expected_count": 0,
            "observed_count": obs_count,
        }
    if obs_count != len(exp_list) or len(obs_tools) != len(exp_list):
        return {
            "ok": False,
            "reason": f"tools_count_mismatch:expected={len(exp_list)},observed={obs_count}",
            "expected_count": len(exp_list),
            "observed_count": obs_count,
        }
    mismatches: list[str] = []
    for idx, (exp, obs) in enumerate(zip(exp_list, obs_tools, strict=True)):
        if not isinstance(obs, Mapping) or obs.get("valid") is not True:
            mismatches.append(f"invalid_tool_schema:index={idx}")
            continue
        if (
            obs.get("type") != exp.get("type")
            or obs.get("name") != exp.get("name")
            or obs.get("schema_sha256") != exp.get("schema_sha256")
        ):
            mismatches.append(
                f"tool_mismatch:index={idx},exp_name={exp.get('name')},obs_name={obs.get('name')}"
            )
    return {
        "ok": len(mismatches) == 0,
        "reason": ";".join(mismatches) if mismatches else None,
        "expected_count": len(exp_list),
        "observed_count": obs_count,
    }


def verify_disconnect_estimation(
    *,
    protocol: str,
    sent_body: Mapping[str, Any],
    frames_total: int,
    client_frames_received: int,
    mock_event: Mapping[str, Any] | None,
    probe_cancelled: Mapping[str, Any] | None,
    min_frames_before_cancel: int = 3,
    prefix_errors: Sequence[str] = (),
) -> dict[str, Any]:
    """Independently compute & validate expected prompt/completion tokens for a mid-stream 499.

    Uses the exact sent request body, ordered client prefix, Mock upstream ``frames_sent``,
    gateway probe ``cancelled`` prefix ``chars`` and optional ``prompt_sample_phase``, and the
    real production token estimators so neither a full-stream charge (e.g. 116) nor an
    arbitrary ``1+0`` charge can pass, while tolerating coalesced TCP reads (>= 3 frames).
    """
    from serving.utils.tokens import (
        INLINE_ESTIMATE_MAX_CHARS,
        estimate_text_tokens,
        estimate_texts_tokens_bounded,
    )

    reasons: list[str] = []
    if prefix_errors:
        reasons.extend(f"prefix:{err}" for err in prefix_errors)
    if client_frames_received < min_frames_before_cancel or client_frames_received >= frames_total:
        reasons.append(
            f"client_frames_out_of_bounds:seen={client_frames_received},min={min_frames_before_cancel},total={frames_total}"
        )

    raw_p_phase = (
        probe_cancelled.get("prompt_sample_phase") if isinstance(probe_cancelled, Mapping) else None
    )
    p_phase: float | None = None
    if raw_p_phase is not None:
        if _is_valid_sample_phase(raw_p_phase):
            p_phase = float(raw_p_phase)
        else:
            reasons.append(f"invalid_cancel_sample_phase:{raw_p_phase!r}")

    exp_prompt, prompt_sampled = estimate_body_prompt_tokens(
        sent_body, protocol, prompt_sample_phase=p_phase
    )
    if prompt_sampled and p_phase is None:
        reasons.append("missing_cancel_sample_phase")

    if not isinstance(mock_event, Mapping) or mock_event.get("outcome") != "cancelled":
        reasons.append("mock_not_cancelled")
        mock_frames = 0
    else:
        mock_frames = int(mock_event.get("frames_sent") or 0)
        if mock_frames < client_frames_received or mock_frames >= frames_total:
            reasons.append(
                f"mock_frames_out_of_bounds:client={client_frames_received},mock={mock_frames},total={frames_total}"
            )

    if not isinstance(probe_cancelled, Mapping):
        reasons.append("missing_probe_cancelled_record")
        return {
            "ok": False,
            "reasons": reasons,
            "expected_prompt_tokens": exp_prompt
            if not (prompt_sampled and p_phase is None)
            else None,
            "expected_completion_tokens": None,
            "expected_amount": None,
            "cancelled_chars": None,
        }

    if int(probe_cancelled.get("status") or 0) != 499:
        reasons.append(f"probe_cancelled_status:{probe_cancelled.get('status')}")
    if probe_cancelled.get("estimated") is not True:
        reasons.append("probe_cancelled_not_estimated")
    if probe_cancelled.get("usage") is not True:
        reasons.append("probe_cancelled_missing_usage")

    chars_raw = probe_cancelled.get("chars")
    if isinstance(chars_raw, bool) or not isinstance(chars_raw, int):
        reasons.append(f"invalid_cancelled_chars:{chars_raw!r}")
        chars = 0
    else:
        chars = chars_raw
        min_chars = client_frames_received * 8
        max_chars = mock_frames * 8 if mock_frames > 0 else (frames_total - 1) * 8
        if chars < min_chars or chars > max_chars or chars >= frames_total * 8 or chars % 8 != 0:
            reasons.append(
                f"cancelled_chars_out_of_bounds:chars={chars},min={min_chars},max={max_chars}"
            )

    partial_text = "".join(f"[{i:06d}]" for i in range(frames_total))[:chars]
    if protocol == "messages":
        exp_comp = (
            max(1, len(partial_text) // 4)
            if len(partial_text) > 400_000
            else estimate_text_tokens(partial_text)
        )
    else:
        exp_comp = estimate_texts_tokens_bounded(
            [partial_text], max_chars=INLINE_ESTIMATE_MAX_CHARS
        )

    eff_prompt = None if (prompt_sampled and p_phase is None) else int(exp_prompt)
    return {
        "ok": len(reasons) == 0,
        "reasons": reasons,
        "expected_prompt_tokens": eff_prompt,
        "expected_completion_tokens": int(exp_comp),
        "expected_amount": (eff_prompt + int(exp_comp)) if eff_prompt is not None else None,
        "cancelled_chars": chars,
    }


def audit_protocol_case_records(
    *,
    expected_requests: Sequence[Mapping[str, Any]],
    log_rows: Sequence[Mapping[str, Any]],
    probe_samples: Mapping[str, Any],
    owners: Sequence[tuple[str, int, str]],
    counters_before: Mapping[tuple[str, ...], tuple[int, int]],
    counters_after: Mapping[tuple[str, ...], tuple[int, int]],
    store_full_content: bool,
    reservations_after: int = 0,
) -> dict[str, Any]:
    """Strict per-request log, ledger, identity, and 4-scope DB counter reconciliation."""
    issues: Counter[str] = Counter()
    if reservations_after != 0:
        issues["unsettled_reservations"] += int(reservations_after)
    if int(probe_samples.get("unattributed_charges") or 0) > 0:
        issues["unattributed_charges"] += int(probe_samples["unattributed_charges"])

    def _probe_map(key: str) -> Mapping[str, Any]:
        val = probe_samples.get(key)
        if not isinstance(val, Mapping):
            issues[f"missing_probe_{key}"] += 1
            return {}
        return val

    charges_map = _probe_map("charges")
    writes_map = _probe_map("writes")
    req_id_map = _probe_map("request_id_map")

    logs_by_client: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in log_rows:
        logs_by_client[str(row.get("client") or "")].append(row)

    exp_counts: Counter[tuple[str, ...]] = Counter()
    exp_amounts: Counter[tuple[str, ...]] = Counter()
    seen_clients, seen_writes, seen_charges = set(), set(), set()
    per_request: dict[str, dict[str, Any]] = {}
    exp_micro_total = logged_micro_total = 0

    for spec in expected_requests:
        cid, acc_idx, proto = str(spec["bench_id"]), int(spec["account_idx"]), str(spec["protocol"])
        if not (0 <= acc_idx < len(owners)):
            issues["invalid_account_index"] += 1
            continue
        uid, kid, pid = owners[acc_idx]
        seen_clients.add(cid)

        matches = logs_by_client.get(cid, [])
        if len(matches) != 1:
            issues["missing_log" if not matches else "duplicate_log"] += max(1, len(matches) - 1)
            per_request[cid] = {
                "ok": False,
                "error": "missing_log" if not matches else f"duplicate_log:{len(matches)}",
            }
            continue

        row = matches[0]
        req_id = str(row.get("request_id") or "")
        amount = int(row.get("amount") or 0)
        p_tok, c_tok = int(row.get("prompt_tokens") or 0), int(row.get("completion_tokens") or 0)
        logged_micro_total += amount

        if row.get("user_id") != uid:
            issues["user_mismatch"] += 1
        if str(row.get("col_key_id")) != str(kid) or str(row.get("kid")) != str(kid):
            issues["key_mismatch"] += 1
        if str(row.get("col_project_id")) != str(pid) or str(row.get("project_id")) != str(pid):
            issues["project_mismatch"] += 1
        if row.get("surface") != expected_log_surface(proto):
            issues["surface_mismatch"] += 1
        if bool(row.get("has_content")) != store_full_content:
            issues["full_content_flag_mismatch"] += 1
        if spec.get("status_code", 200) is not None and row.get("status_code") != int(
            spec.get("status_code", 200)
        ):
            issues["status_mismatch"] += 1
        if spec.get("expected_estimated") is not None and bool(row.get("estimated")) != bool(
            spec["expected_estimated"]
        ):
            issues["estimated_flag_mismatch"] += 1
        if spec.get("expected_prompt_tokens") is not None and p_tok != int(
            spec["expected_prompt_tokens"]
        ):
            issues["prompt_tokens_mismatch"] += 1
        if spec.get("expected_completion_tokens") is not None and c_tok != int(
            spec["expected_completion_tokens"]
        ):
            issues["completion_tokens_mismatch"] += 1
        exp_amt = spec.get("expected_amount")
        if exp_amt is not None and amount != int(exp_amt):
            issues["amount_mismatch"] += 1
        elif (
            exp_amt is None
            and spec.get("require_positive_billing")
            and (p_tok <= 0 or c_tok < 0 or amount <= 0 or amount != p_tok + c_tok)
        ):
            issues["disconnect_usage_or_cost_invalid"] += 1

        raw_mapped = req_id_map.get(cid)
        mapped = [str(x) for x in raw_mapped] if isinstance(raw_mapped, (list, tuple)) else []
        mapped_id: str | None = None
        if len(mapped) == 1:
            mapped_id = mapped[0]
            if not req_id or req_id != mapped_id:
                issues["request_id_map_mismatch"] += 1
        else:
            issues["missing_request_id_map" if not mapped else "duplicate_request_id_map"] += max(
                1, len(mapped) - 1
            )
        if not req_id or req_id not in writes_map:
            issues["missing_probe_write"] += 1
        else:
            seen_writes.add(req_id)

        parsed_charges = [
            p
            for p in (_parse_charge_entry(c) for c in (charges_map.get(cid) or ()))
            if p is not None
        ]
        seen_charges.add(cid)
        billed_amt = int(exp_amt) if exp_amt is not None else amount
        if bool(spec.get("expect_billed", True)) and billed_amt > 0:
            exp_micro_total += billed_amt
            if len(parsed_charges) != 1:
                issues["missing_charge" if not parsed_charges else "duplicate_charge"] += max(
                    1, len(parsed_charges) - 1
                )
            else:
                ch = parsed_charges[0]
                if not ch["rich"]:
                    issues["non_rich_charge"] += 1
                if ch["amount"] != billed_amt:
                    issues["charge_amount_mismatch"] += 1
                if ch["user_id"] != uid:
                    issues["charge_user_mismatch"] += 1
                if str(ch["api_key_id"]) != str(kid):
                    issues["charge_key_mismatch"] += 1
                if str(ch["project_id"]) != str(pid):
                    issues["charge_project_mismatch"] += 1
                if ch.get("client_request_id") is not None and str(ch["client_request_id"]) != cid:
                    issues["charge_client_id_mismatch"] += 1
                ch_req = str(ch["request_id"]) if ch.get("request_id") is not None else None
                ch_trans = (
                    str(ch["transport_request_id"])
                    if ch.get("transport_request_id") is not None
                    else None
                )
                ch_log = str(ch["log_request_id"]) if ch.get("log_request_id") is not None else None
                if proto == "messages":
                    if not (ch_trans == cid and mapped_id is not None and ch_log == mapped_id):
                        issues["charge_request_id_mismatch"] += 1
                elif (
                    mapped_id is None
                    or ch_req != mapped_id
                    or (ch_log is not None and ch_log != mapped_id)
                ):
                    issues["charge_request_id_mismatch"] += 1

                spend_days, spend_invalid = _parse_spend_charged_days(
                    row.get("spend_charged_days"), billed_amt
                )
                if spend_invalid:
                    issues["invalid_spend_charged_days"] += 1
                probe_days = (
                    [(str(ch["day"]), int(ch["amount"]), 1)] if _is_iso_day(ch.get("day")) else None
                )
                if (
                    spend_days
                    and probe_days
                    and Counter({d: a for d, a, _ in spend_days})
                    != Counter({d: a for d, a, _ in probe_days})
                ):
                    issues["charge_day_mismatch"] += 1
                resolved_days = spend_days or probe_days
                if resolved_days is None:
                    issues["missing_charge_day"] += 1
                else:
                    for bday, day_amt, day_reqs in resolved_days:
                        for bkey in (
                            ("user", uid, bday),
                            ("key", str(kid), bday),
                            ("scope", pid, f"d:{bday}"),
                            ("scope", pid, f"m:{bday[:7]}"),
                        ):
                            exp_counts[bkey] += day_reqs
                            exp_amounts[bkey] += day_amt
        elif parsed_charges:
            issues["unexpected_charge_for_unbilled_request"] += len(parsed_charges)

        per_request[cid] = {
            "request_id": req_id,
            "protocol": proto,
            "status_code": row.get("status_code"),
            "amount": amount,
            "prompt_tokens": p_tok,
            "completion_tokens": c_tok,
            "estimated": bool(row.get("estimated")),
            "surface": row.get("surface"),
            "has_content": bool(row.get("has_content")),
            "charges_count": len(parsed_charges),
        }

    for cid, rows_c in logs_by_client.items():
        if cid not in seen_clients:
            issues["unexpected_extra_log"] += len(rows_c)
    for cid, mv in req_id_map.items():
        if str(cid) not in seen_clients and mv:
            issues["unexpected_request_id_map"] += len(mv) if isinstance(mv, (list, tuple)) else 1
    for rid in writes_map:
        if str(rid) not in seen_writes:
            issues["unexpected_probe_write"] += 1
    for cid, chs in charges_map.items():
        if str(cid) not in seen_charges and chs:
            issues["unexpected_probe_charge"] += len(chs) if isinstance(chs, (list, tuple)) else 1

    charged_micro_total = 0
    for bkey in set(counters_before) | set(counters_after) | set(exp_counts):
        n0, c0 = counters_before.get(bkey, (0, 0))
        n1, c1 = counters_after.get(bkey, (0, 0))
        dn, dc = n1 - n0, c1 - c0
        if bkey[0] == "user":
            charged_micro_total += dc
        if dn < 0 or dc < 0:
            issues["negative_counter_delta"] += 1
        if (dn, dc) != (exp_counts.get(bkey, 0), exp_amounts.get(bkey, 0)):
            issues[f"{bkey[0]}_counter_mismatch"] += 1

    return {
        "accounted": not issues,
        "issues": dict(issues),
        "rows": len(log_rows),
        "expected_logs": len(expected_requests),
        "expected_micro_usd": exp_micro_total,
        "logged_micro_usd": logged_micro_total,
        "charged_micro_usd": charged_micro_total,
        "reservations_after": int(reservations_after),
        "per_request": per_request,
    }


_SMOKE_SAMPLE_SCOPE = "smoke_sample_not_overhead_benchmark"
_SMOKE_SAMPLE_NOTE = (
    "Single smoke sample per (protocol, input_profile); verifies wire bytes, token estimates, "
    "tool schemas, and store_full_content logging flags, not a statistical overhead benchmark."
)


def _ms(us: int | None) -> float | None:
    return round(us / 1000.0, 3) if isinstance(us, int) else None


def _transport_ok(raw: Mapping[str, Any]) -> bool:
    """Normal HTTP 200 responses must complete without a client/chunk transport error."""
    return raw.get("status") == 200 and raw.get("error") is None


def verify_reasoning_result(
    protocol: str,
    raw: Mapping[str, Any],
    val: Mapping[str, Any],
) -> bool:
    """Verify reasoning-before-text by SSE event order (immune to same-chunk timestamps)."""
    first_r_idx = val.get("first_reasoning_event_idx")
    last_r_idx = val.get("last_reasoning_event_idx")
    first_t_idx = val.get("first_valid_text_event_idx")
    first_r_us = val.get("first_reasoning_us")
    first_t_us = val.get("first_valid_text_us")
    return (
        _transport_ok(raw)
        and bool(val.get("ok"))
        and isinstance(first_r_idx, int)
        and isinstance(last_r_idx, int)
        and isinstance(first_t_idx, int)
        and first_r_idx <= last_r_idx < first_t_idx
        and isinstance(first_r_us, int)
        and isinstance(first_t_us, int)
        and first_r_us <= first_t_us
        and (protocol == "chat" or val.get("block_order") == ["thinking", "text"])
    )


def verify_truncation_result(
    protocol: str,
    raw: Mapping[str, Any],
    val: Mapping[str, Any],
    mock_event: Mapping[str, Any] | None,
    *,
    expected_prefix_frames: int = 3,
    total_frames: int = 10,
    require_error_event: bool = True,
) -> bool:
    """Verify upstream truncation fails with exact prefix [0..k-1] and expected issues only."""
    if not _transport_ok(raw) or val.get("ok") is not False:
        return False
    saw_stop = bool(val.get("saw_done") if protocol == "chat" else val.get("saw_message_stop"))
    stop_reason = val.get("finish_reason") if protocol == "chat" else val.get("stop_reason")
    if (
        val.get("frames_seen") != list(range(expected_prefix_frames))
        or val.get("logical_content_frames") != expected_prefix_frames
        or val.get("duplicate_frames") != 0
        or val.get("out_of_order_frames") != 0
        or saw_stop
        or val.get("saw_usage") is not False
        or stop_reason is not None
    ):
        return False
    if not isinstance(mock_event, Mapping) or (
        mock_event.get("outcome") != "truncated"
        or mock_event.get("frames_sent") != expected_prefix_frames
    ):
        return False

    issues = list(val.get("issues") or [])
    err_issues = [
        x for x in issues if x.startswith("stream_error_event:") and x.split(":", 1)[1].isdigit()
    ]
    other_issues = [x for x in issues if x not in err_issues]
    if require_error_event:
        if len(err_issues) != 1:
            return False
    elif len(err_issues) > 1:
        return False
    wire_events = int(val.get("wire_sse_events", 0))
    for ei in err_issues:
        err_idx = int(ei.split(":", 1)[1])
        if wire_events < 2 or err_idx != wire_events - 1:
            return False

    frame_issue = (
        f"frame_count_mismatch:seen={expected_prefix_frames},"
        f"next={expected_prefix_frames},expected={total_frames}"
    )
    if protocol == "chat":
        expected_other = [
            "missing_done_marker",
            frame_issue,
            "stop_reason_mismatch:expected=stop,got=None",
            "missing_usage",
        ]
    else:
        # Real OpenAIToAnthropicStreamTranslator.abort() closes open visible blocks
        # via content_block_stop without emitting message_delta or message_stop.
        if val.get("block_order") != ["text"]:
            return False
        expected_other = [
            "missing_message_delta",
            "missing_message_stop",
            frame_issue,
            "stop_reason_mismatch:expected=end_turn,got=None",
            "missing_usage",
        ]
    return Counter(other_issues) == Counter(expected_other)


def verify_trailing_fulltext_result(
    protocol: str,
    raw: Mapping[str, Any],
    val: Mapping[str, Any],
    *,
    expected_frames: int = 4,
) -> bool:
    """Verify trailing full-text repetition matches exact two-round Mock output with stop+usage."""
    if not _transport_ok(raw) or val.get("ok") is not False:
        return False
    saw_stop = bool(val.get("saw_done") if protocol == "chat" else val.get("saw_message_stop"))
    stop_reason = val.get("finish_reason") if protocol == "chat" else val.get("stop_reason")
    expected_stop = "stop" if protocol == "chat" else "end_turn"
    expected_issues = ["duplicate_frames:1"]
    if expected_frames > 1:
        expected_issues.append(f"out_of_order_frames:{expected_frames - 1}")
    return (
        val.get("frames_seen") == list(range(expected_frames)) * 2
        and val.get("logical_content_frames") == expected_frames
        and val.get("raw_markers_seen") == expected_frames * 2
        and saw_stop
        and val.get("saw_usage") is True
        and stop_reason == expected_stop
        and Counter(val.get("issues") or []) == Counter(expected_issues)
    )


def _req_spec(
    bench_id: str,
    account_idx: int,
    protocol: str,
    *,
    prompt_tokens: int | None = 16,
    completion_tokens: int | None = None,
    amount: int | None = None,
    status_code: int = 200,
    estimated: bool | None = None,
    expect_billed: bool = True,
) -> dict[str, Any]:
    if amount is None and prompt_tokens is not None and completion_tokens is not None:
        amount = prompt_tokens + completion_tokens
    spec: dict[str, Any] = {
        "bench_id": bench_id,
        "account_idx": account_idx,
        "protocol": protocol,
        "status_code": status_code,
        "expected_prompt_tokens": prompt_tokens,
        "expected_completion_tokens": completion_tokens,
        "expected_amount": amount,
        "expect_billed": expect_billed,
    }
    if estimated is not None:
        spec["expected_estimated"] = estimated
    return spec


class _CaseHarness:
    """Shared per-case reset, dispatch, idle-wait, and DB/probe/mock audit helper."""

    def __init__(
        self,
        *,
        session: aiohttp.ClientSession,
        gw_url: str,
        mock_url: str,
        db: asyncpg.Connection,
        keys: list[str],
        owners: list[tuple[str, int, str]],
        run_tag: str,
        store_full_content: bool,
    ) -> None:
        self.session = session
        self.gw_url = gw_url
        self.mock_url = mock_url
        self.db = db
        self.keys = keys
        self.owners = owners
        self.run_tag = run_tag
        self.store_full_content = store_full_content

    def prefix(self, label: str) -> str:
        return f"p5-{label}-{self.run_tag}-"

    async def reset(self) -> tuple[dict[tuple[str, ...], tuple[int, int]], int]:
        return await _reset_case(self.session, self.gw_url, self.mock_url, self.db)

    async def send_stream(
        self,
        protocol: str,
        acc_idx: int,
        bench_id: str,
        *,
        input_profile: str = "short_en_1k",
        frames: int = 4,
        interval_ms: float = 5.0,
        ttft_ms: float = 5.0,
        include_tools: bool = False,
        extra_tags: Sequence[str] = (),
        slow_read_ms: float = 0.0,
        disconnect_after_frames: int | None = None,
    ) -> tuple[dict[str, Any], Any, dict[str, Any]]:
        body, hdrs, meta = build_protocol_request(
            protocol=protocol,
            model=harness.BENCH_MODEL_ID,
            input_profile=input_profile,
            bench_id=bench_id,
            stream=True,
            frames=frames,
            interval_ms=interval_ms,
            ttft_ms=ttft_ms,
            include_tools=include_tools,
            extra_tags=extra_tags,
        )
        raw = await _send_stream_request(
            self.session,
            gw_url=self.gw_url,
            protocol=protocol,
            api_key=self.keys[acc_idx],
            body=body,
            headers=hdrs,
            slow_read_ms=slow_read_ms,
            disconnect_after_frames=disconnect_after_frames,
        )
        return body, meta, raw

    async def send_json(
        self,
        protocol: str,
        acc_idx: int,
        bench_id: str,
        *,
        ttft_ms: float = 10.0,
    ) -> tuple[dict[str, Any], Any, dict[str, Any]]:
        body, hdrs, meta = build_protocol_request(
            protocol=protocol,
            model=harness.BENCH_MODEL_ID,
            input_profile="short_en_1k",
            bench_id=bench_id,
            stream=False,
            frames=0,
            ttft_ms=ttft_ms,
        )
        raw = await _send_json_request(
            self.session,
            gw_url=self.gw_url,
            protocol=protocol,
            api_key=self.keys[acc_idx],
            body=body,
            headers=hdrs,
        )
        return body, meta, raw

    async def fetch_evidence(
        self,
        last_log_id: int,
        *,
        fetch_mock: bool = False,
        wait_idle: bool = True,
    ) -> dict[str, Any]:
        """Collect post-case idle status, counters, DB logs, probe samples, mock events, and reservations."""
        idle_ok = True
        if wait_idle:
            idle_ok, _ = await _wait_gateway_idle(self.session, self.gw_url, self.mock_url)
        return {
            "idle_ok": idle_ok,
            "counters_after": await snapshot_counters(self.db, bucketed=True),
            "log_rows": await _fetch_logs_since(self.db, last_log_id),
            "probe": await _fetch_probe_samples(self.session, self.gw_url),
            "mock_evs": (
                {e["bench_id"]: e for e in await _fetch_mock_events(self.session, self.mock_url)}
                if fetch_mock
                else {}
            ),
            "reservations_after": int(
                await self.db.fetchval("SELECT count(*) FROM spend_reservations")
            ),
        }

    async def collect_audit(
        self,
        before: Mapping[tuple[str, ...], tuple[int, int]],
        last_log_id: int,
        expected_reqs: Sequence[Mapping[str, Any]],
        *,
        fetch_mock: bool = False,
    ) -> tuple[bool, dict[str, Any], dict[str, dict[str, Any]], dict[str, Any], int]:
        ev = await self.fetch_evidence(last_log_id, fetch_mock=fetch_mock, wait_idle=True)
        audit = audit_protocol_case_records(
            expected_requests=expected_reqs,
            log_rows=ev["log_rows"],
            probe_samples=ev["probe"],
            owners=self.owners,
            counters_before=before,
            counters_after=ev["counters_after"],
            store_full_content=self.store_full_content,
            reservations_after=ev["reservations_after"],
        )
        return ev["idle_ok"], audit, ev["mock_evs"], ev["probe"], ev["reservations_after"]


async def _case_input_profiles(h: _CaseHarness) -> dict[str, Any]:
    """Run all 3 representative input profiles across both protocols (1 smoke sample per cell)."""
    entries: list[dict[str, Any]] = []
    expected_reqs: list[dict[str, Any]] = []
    expected_tools: dict[str, list[dict[str, Any]]] = {}
    pfx = h.prefix("prof")
    before, last_log_id = await h.reset()
    acc_i = 0
    for proto in SUPPORTED_PROTOCOLS:
        for prof in ("short_en_1k", "zh_multi_turn_100k", "long_tools_300k"):
            rid = f"{pfx}{proto}-{prof}"
            acc_idx = acc_i % len(h.keys)
            acc_i += 1
            body, meta, raw = await h.send_stream(
                proto, acc_idx, rid, input_profile=prof, frames=4, interval_ms=5.0, ttft_ms=10.0
            )
            expected_tools[rid] = expected_mock_tool_summaries(body, proto)
            val = validate_sse_stream(
                proto, raw["chunks"], expected_frames=4, expected_completion_tokens=4
            )
            entry_issues = list(val["issues"])
            if raw["error"] is not None:
                entry_issues.append(f"transport_error:{raw['error']}")
            expected_reqs.append(_req_spec(rid, acc_idx, proto, completion_tokens=4))
            entries.append(
                {
                    "bench_id": rid,
                    "protocol": proto,
                    "input_profile": prof,
                    "sample_count": 1,
                    "status": raw["status"],
                    "ok": (
                        _transport_ok(raw)
                        and val["ok"]
                        and raw["sent_bytes"] == meta.serialized_request_bytes
                    ),
                    "issues": entry_issues,
                    "sent_request_bytes": raw["sent_bytes"],
                    "latency_ms": raw["elapsed_ms"],
                    "first_valid_text_ms": _ms(val["first_valid_text_us"]),
                    "wire_sse_events": val["wire_sse_events"],
                    "wire_bytes": val["wire_bytes"],
                    "store_full_content": h.store_full_content,
                    **meta.to_dict(),
                }
            )
    idle_ok, audit, mock_evs, _, _ = await h.collect_audit(
        before, last_log_id, expected_reqs, fetch_mock=True
    )
    for item in entries:
        pr = audit["per_request"].get(item["bench_id"]) or {}
        tc = verify_mock_received_tools(
            mock_evs.get(item["bench_id"]), expected_tools[item["bench_id"]]
        )
        item.update(
            {
                "mock_tools_count": tc["observed_count"],
                "mock_tools_verified": tc["ok"],
                "mock_tools_reason": tc["reason"],
                "ok": bool(item["ok"]) and tc["ok"],
                "logged_micro_usd": pr.get("amount"),
                "logged_has_content": pr.get("has_content"),
                "reconciled": audit["accounted"],
            }
        )
    return {
        "passed": idle_ok and audit["accounted"] and all(e["ok"] for e in entries),
        "scope": _SMOKE_SAMPLE_SCOPE,
        "sample_count_per_cell": 1,
        "note": _SMOKE_SAMPLE_NOTE,
        "reconciliation": audit,
        "entries": entries,
        "context_overhead_summary": summarize_context_overhead(entries),
    }


async def _case_protocol_parity(h: _CaseHarness) -> dict[str, Any]:
    """Verify Chat vs Messages stream + JSON parity, real translation path, and role-delay exclusion."""
    pfx = h.prefix("par")
    before, last_log_id = await h.reset()
    c_sid, m_sid = f"{pfx}sc", f"{pfx}sm"
    c_jid, m_jid = f"{pfx}jc", f"{pfx}jm"
    c_rid, m_rid = f"{pfx}rc", f"{pfx}rm"

    _, c_meta, c_raw = await h.send_stream(
        "chat", 0, c_sid, frames=12, interval_ms=8.0, ttft_ms=15.0
    )
    _, m_meta, m_raw = await h.send_stream(
        "messages", 1, m_sid, frames=12, interval_ms=8.0, ttft_ms=15.0
    )
    _, _, c_jraw = await h.send_json("chat", 2, c_jid)
    _, _, m_jraw = await h.send_json("messages", 3, m_jid)
    _, _, c_rraw = await h.send_stream(
        "chat", 4, c_rid, frames=4, extra_tags=("[role_delay_ms:120]",)
    )
    _, _, m_rraw = await h.send_stream(
        "messages", 5, m_rid, frames=4, extra_tags=("[role_delay_ms:120]",)
    )

    idle_ok, audit, mock_evs, _, res_after = await h.collect_audit(
        before,
        last_log_id,
        [
            _req_spec(c_sid, 0, "chat", completion_tokens=12),
            _req_spec(m_sid, 1, "messages", completion_tokens=12),
            _req_spec(c_jid, 2, "chat", completion_tokens=1),
            _req_spec(m_jid, 3, "messages", completion_tokens=1),
            _req_spec(c_rid, 4, "chat", completion_tokens=4),
            _req_spec(m_rid, 5, "messages", completion_tokens=4),
        ],
        fetch_mock=True,
    )

    def _parity_pair(
        chat_res: dict[str, Any],
        msg_res: dict[str, Any],
        c_id: str,
        m_id: str,
    ) -> dict[str, Any]:
        trans_ok = (audit["per_request"].get(m_id) or {}).get("surface") == expected_log_surface(
            "messages"
        ) and (mock_evs.get(m_id) or {}).get("request_path") == "/v1/chat/completions"
        return compare_protocol_parity(
            chat_result=chat_res,
            messages_result=msg_res,
            chat_cost_micro_usd=(audit["per_request"].get(c_id) or {}).get("amount"),
            messages_cost_micro_usd=(audit["per_request"].get(m_id) or {}).get("amount"),
            messages_translation_verified=trans_ok,
        )

    stream_parity = _parity_pair(
        validate_sse_stream(
            "chat", c_raw["chunks"], expected_frames=12, expected_completion_tokens=12
        ),
        validate_sse_stream(
            "messages", m_raw["chunks"], expected_frames=12, expected_completion_tokens=12
        ),
        c_sid,
        m_sid,
    )
    json_parity = _parity_pair(
        validate_json_response("chat", c_jraw["payload"] or {}),
        validate_json_response("messages", m_jraw["payload"] or {}),
        c_jid,
        m_jid,
    )
    role_checks = {}
    for proto, raw_r in (("chat", c_rraw), ("messages", m_rraw)):
        vr = validate_sse_stream(
            proto, raw_r["chunks"], expected_frames=4, expected_completion_tokens=4
        )
        first_ms = _ms(vr["first_valid_text_us"])
        role_checks[proto] = {
            "role_delay_ok": _transport_ok(raw_r)
            and vr["ok"]
            and first_ms is not None
            and first_ms >= 100.0,
            "first_valid_text_ms": first_ms,
        }

    return {
        "passed": (
            idle_ok
            and audit["accounted"]
            and all(_transport_ok(r) for r in (c_raw, m_raw, c_jraw, m_jraw))
            and c_raw["sent_bytes"] == c_meta.serialized_request_bytes
            and m_raw["sent_bytes"] == m_meta.serialized_request_bytes
            and stream_parity["parity_pass"]
            and json_parity["parity_pass"]
            and all(v["role_delay_ok"] for v in role_checks.values())
        ),
        "stream_parity": stream_parity,
        "json_parity": json_parity,
        "role_exclusion": role_checks,
        "reconciliation": audit,
        "reservations_after": res_after,
    }


async def _case_tools_and_reasoning(h: _CaseHarness) -> dict[str, Any]:
    """Verify real-gateway tool schemas, complete/truncated tool args, reasoning blocks, and split frames."""
    per_proto: dict[str, Any] = {}
    expected: list[dict[str, Any]] = []
    expected_tools: dict[str, list[dict[str, Any]]] = {}
    pfx = h.prefix("tr")
    before, last_log_id = await h.reset()
    for idx, proto in enumerate(SUPPORTED_PROTOCOLS):
        stop_r = "tool_calls" if proto == "chat" else "tool_use"
        rid_ok, rid_bad, rid_reas, rid_sp = (
            f"{pfx}tok-{proto}",
            f"{pfx}tbad-{proto}",
            f"{pfx}reas-{proto}",
            f"{pfx}sp-{proto}",
        )
        b_ok, _, r_ok = await h.send_stream(
            proto,
            idx,
            rid_ok,
            frames=3,
            ttft_ms=10.0,
            include_tools=True,
            extra_tags=("[mode:tool_call]",),
        )
        b_bad, _, r_bad = await h.send_stream(
            proto,
            idx + 2,
            rid_bad,
            frames=2,
            include_tools=True,
            extra_tags=("[mode:tool_call_truncated]",),
        )
        _, _, r_reas = await h.send_stream(
            proto,
            idx + 4,
            rid_reas,
            frames=4,
            interval_ms=8.0,
            ttft_ms=10.0,
            extra_tags=("[mode:reasoning][reasoning_frames:3]",),
        )
        _, _, r_sp = await h.send_stream(
            proto, idx + 6, rid_sp, frames=6, extra_tags=("[split_frames:1]",)
        )
        expected_tools[rid_ok] = expected_mock_tool_summaries(b_ok, proto)
        expected_tools[rid_bad] = expected_mock_tool_summaries(b_bad, proto)
        expected.extend(
            [
                _req_spec(rid_ok, idx, proto, completion_tokens=3),
                _req_spec(rid_bad, idx + 2, proto, completion_tokens=2),
                _req_spec(rid_reas, idx + 4, proto, completion_tokens=7),
                _req_spec(rid_sp, idx + 6, proto, completion_tokens=6),
            ]
        )
        v_ok = validate_sse_stream(
            proto,
            r_ok["chunks"],
            expected_frames=0,
            expected_completion_tokens=3,
            expected_stop_reason=stop_r,
            expect_tool_calls=True,
            expected_tool_count=1,
            expected_tool_name="bench_lookup",
        )
        v_bad = validate_sse_stream(
            proto,
            r_bad["chunks"],
            expected_frames=0,
            expected_completion_tokens=2,
            expected_stop_reason=stop_r,
            expect_tool_calls=True,
            expected_tool_count=1,
            expected_tool_name="bench_lookup",
        )
        v_reas = validate_sse_stream(
            proto,
            r_reas["chunks"],
            expected_frames=4,
            expected_completion_tokens=7,
            expected_reasoning_frames=3,
        )
        v_sp = validate_sse_stream(
            proto, r_sp["chunks"], expected_frames=6, expected_completion_tokens=6
        )

        ok_tcs, bad_tcs = v_ok.get("tool_calls") or [], v_bad.get("tool_calls") or []
        bad_raw = str(bad_tcs[0].get("raw_arguments") or "") if len(bad_tcs) == 1 else ""
        per_proto[proto] = {
            "ok_bench_id": rid_ok,
            "bad_bench_id": rid_bad,
            "tool_complete_ok": (
                _transport_ok(r_ok)
                and v_ok["ok"]
                and len(ok_tcs) == 1
                and bool(ok_tcs[0].get("id"))
                and v_ok["first_tool_delta_us"] is not None
                and v_ok["first_valid_text_us"] is None
                and v_ok["full_text"] == ""
                and ok_tcs[0].get("parsed_arguments") == {"path": "/tmp/bench.txt", "lines": 42}
            ),
            "tool_truncated_caught": (
                _transport_ok(r_bad)
                and len(bad_tcs) == 1
                and bool(bad_tcs[0].get("id"))
                and bad_raw.startswith('{"path":"/tmp/bench.txt"')
                and bad_tcs[0].get("arguments_complete") is False
                and v_bad["full_text"] == ""
                and (not v_bad["ok"])
                and v_bad["issues"] == ["incomplete_tool_arguments:index=0"]
            ),
            "reasoning_ok": verify_reasoning_result(proto, r_reas, v_reas),
            "split_merge_ok": _transport_ok(r_sp)
            and v_sp["ok"]
            and v_sp["logical_content_frames"] == 6,
            "first_tool_delta_ms": _ms(v_ok["first_tool_delta_us"]),
            "first_reasoning_ms": _ms(v_reas["first_reasoning_us"]),
            "first_valid_text_ms": _ms(v_reas["first_valid_text_us"]),
            "block_order": v_reas.get("block_order"),
        }

    idle_ok, audit, mock_evs, _, _ = await h.collect_audit(
        before, last_log_id, expected, fetch_mock=True
    )
    for rec in per_proto.values():
        ok_tc = verify_mock_received_tools(
            mock_evs.get(rec["ok_bench_id"]), expected_tools[rec["ok_bench_id"]]
        )
        bad_tc = verify_mock_received_tools(
            mock_evs.get(rec["bad_bench_id"]), expected_tools[rec["bad_bench_id"]]
        )
        rec["mock_tools_verified"] = ok_tc["ok"] and bad_tc["ok"]
        rec["tool_complete_ok"] = bool(rec["tool_complete_ok"]) and ok_tc["ok"]
        rec["tool_truncated_caught"] = bool(rec["tool_truncated_caught"]) and bad_tc["ok"]

    return {
        "passed": (
            idle_ok
            and audit["accounted"]
            and all(
                r["tool_complete_ok"]
                and r["tool_truncated_caught"]
                and r["reasoning_ok"]
                and r["split_merge_ok"]
                for r in per_proto.values()
            )
        ),
        "reconciliation": audit,
        "per_protocol": per_proto,
    }


async def _case_truncation_and_fulltext(h: _CaseHarness) -> dict[str, Any]:
    # Upstream truncation -> client 200 / exact prefix [0,1,2] / mock truncated / gateway 500(chat)|502(messages) zero billing
    trunc_res: dict[str, Any] = {}
    trunc_raws: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    trunc_exp: list[dict[str, Any]] = []
    before_tr, last_tr = await h.reset()
    for idx, proto in enumerate(SUPPORTED_PROTOCOLS):
        rid = f"{h.prefix('trunc')}{proto}"
        _, _, raw = await h.send_stream(
            proto, idx, rid, frames=10, extra_tags=("[fault:truncate_after:3]",)
        )
        val = validate_sse_stream(
            proto, raw["chunks"], expected_frames=10, expected_completion_tokens=10
        )
        trunc_raws[proto] = (raw, val)
        trunc_exp.append(
            _req_spec(
                rid,
                idx,
                proto,
                prompt_tokens=0,
                completion_tokens=0,
                amount=0,
                status_code=500 if proto == "chat" else 502,
                expect_billed=False,
            )
        )
        trunc_res[proto] = {
            "bench_id": rid,
            "status": raw["status"],
            "logical_content_frames": val["logical_content_frames"],
            "saw_terminal_stop": bool(
                val.get("saw_done") if proto == "chat" else val.get("saw_message_stop")
            ),
            "ok_validator": val["ok"],
            "issues": val["issues"],
        }
    idle_tr, trunc_audit, mock_tr, _, res_tr = await h.collect_audit(
        before_tr, last_tr, trunc_exp, fetch_mock=True
    )
    for proto, rec in trunc_res.items():
        raw_t, val_t = trunc_raws[proto]
        mev = mock_tr.get(rec["bench_id"]) or {}
        rec["mock_outcome"], rec["mock_frames_sent"] = mev.get("outcome"), mev.get("frames_sent")
        rec["truncation_caught"] = verify_truncation_result(
            proto,
            raw_t,
            val_t,
            mev,
            expected_prefix_frames=3,
            total_frames=10,
            require_error_event=True,
        )

    # Trailing full-text repetition -> exact two rounds [0,1,2,3,0,1,2,3] with stop+usage, no double-count
    dup_res: dict[str, Any] = {}
    dup_exp: list[dict[str, Any]] = []
    before_dup, last_dup = await h.reset()
    for idx, proto in enumerate(SUPPORTED_PROTOCOLS):
        rid = f"{h.prefix('dup')}{proto}"
        _, _, raw = await h.send_stream(
            proto, idx + 2, rid, frames=4, extra_tags=("[fault:trailing_fulltext]",)
        )
        val = validate_sse_stream(
            proto, raw["chunks"], expected_frames=4, expected_completion_tokens=4
        )
        dup_exp.append(_req_spec(rid, idx + 2, proto, completion_tokens=4))
        dup_res[proto] = {
            "bench_id": rid,
            "status": raw["status"],
            "logical_content_frames": val["logical_content_frames"],
            "raw_markers_seen": val["raw_markers_seen"],
            "trailing_fulltext_caught": verify_trailing_fulltext_result(
                proto, raw, val, expected_frames=4
            ),
            "trailing_fulltext_issues": val["issues"],
        }
    idle_dup, dup_audit, _, _, res_dup = await h.collect_audit(before_dup, last_dup, dup_exp)
    return {
        "passed": (
            idle_tr
            and idle_dup
            and trunc_audit["accounted"]
            and dup_audit["accounted"]
            and all(r["truncation_caught"] for r in trunc_res.values())
            and all(r["trailing_fulltext_caught"] for r in dup_res.values())
        ),
        "reservations_after": max(res_tr, res_dup),
        "truncation_reconciliation": trunc_audit,
        "trailing_fulltext_reconciliation": dup_audit,
        "per_protocol": {
            p: {"truncation": trunc_res[p], "trailing_fulltext": dup_res[p]}
            for p in SUPPORTED_PROTOCOLS
        },
    }


async def _case_disconnect(h: _CaseHarness) -> dict[str, Any]:
    per_proto: dict[str, Any] = {}
    sent_bodies: dict[str, dict[str, Any]] = {}
    reacq_exp: list[dict[str, Any]] = []
    pfx = h.prefix("disc")
    before, last_log_id = await h.reset()
    for idx, proto in enumerate(SUPPORTED_PROTOCOLS):
        rid = f"{pfx}{proto}"
        body_d, _, r_d = await h.send_stream(
            proto, idx, rid, frames=100, interval_ms=25.0, ttft_ms=10.0, disconnect_after_frames=3
        )
        sent_bodies[proto] = body_d
        idle_d, st_d = await _wait_gateway_idle(h.session, h.gw_url, h.mock_url)
        rid_re = f"{pfx}reacq-{proto}"
        _, _, r_re = await h.send_stream(proto, idx, rid_re, frames=2)
        v_re = validate_sse_stream(
            proto, r_re["chunks"], expected_frames=2, expected_completion_tokens=2
        )
        idle_re, _ = await _wait_gateway_idle(h.session, h.gw_url, h.mock_url)
        reacq_exp.append(_req_spec(rid_re, idx, proto, completion_tokens=2, estimated=False))
        per_proto[proto] = {
            "bench_id": rid,
            "account_idx": idx,
            "cancelled_early": r_d["cancelled_early"] and _transport_ok(r_d),
            "frames_received_before_cancel": r_d["frames_received_before_cancel"],
            "prefix_errors": r_d["prefix_errors"],
            "upstream_released": idle_d and st_d["mock"].get("active_streams") == 0,
            "reacquire_ok": idle_re and _transport_ok(r_re) and v_re["ok"],
        }

    ev = await h.fetch_evidence(last_log_id, fetch_mock=True, wait_idle=False)
    after, log_rows, probe = ev["counters_after"], ev["log_rows"], ev["probe"]
    mock_evs, res_after = ev["mock_evs"], ev["reservations_after"]
    cancelled_map = probe.get("cancelled") if isinstance(probe.get("cancelled"), Mapping) else {}

    disc_exp: list[dict[str, Any]] = []
    for proto, dr in per_proto.items():
        mev = mock_evs.get(dr["bench_id"])
        est = verify_disconnect_estimation(
            protocol=proto,
            sent_body=sent_bodies[proto],
            frames_total=100,
            client_frames_received=int(dr["frames_received_before_cancel"]),
            mock_event=mev,
            probe_cancelled=cancelled_map.get(dr["bench_id"]),
            min_frames_before_cancel=3,
            prefix_errors=dr["prefix_errors"],
        )
        dr.update(
            {
                "estimation": est,
                "mock_outcome": mev.get("outcome") if isinstance(mev, Mapping) else None,
                "mock_frames_sent": mev.get("frames_sent") if isinstance(mev, Mapping) else None,
            }
        )
        disc_exp.append(
            _req_spec(
                dr["bench_id"],
                dr["account_idx"],
                proto,
                prompt_tokens=est["expected_prompt_tokens"],
                completion_tokens=est["expected_completion_tokens"],
                amount=est["expected_amount"],
                status_code=499,
                estimated=True,
            )
        )
    disc_exp.extend(reacq_exp)
    audit = audit_protocol_case_records(
        expected_requests=disc_exp,
        log_rows=log_rows,
        probe_samples=probe,
        owners=h.owners,
        counters_before=before,
        counters_after=after,
        store_full_content=h.store_full_content,
        reservations_after=res_after,
    )
    for dr in per_proto.values():
        pr = audit["per_request"].get(dr["bench_id"]) or {}
        dr.update(
            {
                "logged_status": pr.get("status_code"),
                "logged_micro_usd": pr.get("amount"),
                "logged_estimated": pr.get("estimated"),
            }
        )
    return {
        "passed": (
            audit["accounted"]
            and all(
                r["cancelled_early"]
                and not r["prefix_errors"]
                and r["frames_received_before_cancel"] >= 3
                and r["upstream_released"]
                and r["estimation"]["ok"]
                and r["logged_status"] == 499
                and r["logged_estimated"] is True
                and r["mock_outcome"] == "cancelled"
                and r["reacquire_ok"]
                for r in per_proto.values()
            )
        ),
        "reconciliation": audit,
        "reservations_after": res_after,
        "per_protocol": per_proto,
    }


async def _case_slow_reader_and_burst(h: _CaseHarness) -> dict[str, Any]:
    """Verify slow-reader backpressure and concurrent mixed-protocol burst arrival in one pass."""
    pfx = h.prefix("sb")
    before, last_log_id = await h.reset()
    meta: list[tuple[str, str, int, int]] = []
    expected: list[dict[str, Any]] = []
    tasks = []
    # 2 slow-reader streams (chat + messages) + 8 concurrent burst streams (4 chat + 4 messages)
    for idx, proto in enumerate(SUPPORTED_PROTOCOLS):
        rid = f"{pfx}slow-{proto}"
        meta.append((rid, proto, idx, 8))
        expected.append(_req_spec(rid, idx, proto, completion_tokens=8))
        tasks.append(
            asyncio.create_task(h.send_stream(proto, idx, rid, frames=8, slow_read_ms=15.0))
        )
    for idx in range(8):
        proto = "chat" if idx % 2 == 0 else "messages"
        acc_idx = (idx + 2) % len(h.keys)
        rid = f"{pfx}burst-{idx:02d}-{proto}"
        meta.append((rid, proto, acc_idx, 6))
        expected.append(_req_spec(rid, acc_idx, proto, completion_tokens=6))
        tasks.append(
            asyncio.create_task(
                h.send_stream(proto, acc_idx, rid, frames=6, interval_ms=5.0, ttft_ms=10.0)
            )
        )
    raws = [res[2] for res in await asyncio.gather(*tasks)]
    idle_ok, audit, _, _, res_after = await h.collect_audit(before, last_log_id, expected)
    ok_count = msg_surface_ok = 0
    for (rid, proto, _, n_frames), raw in zip(meta, raws, strict=True):
        val = validate_sse_stream(
            proto, raw["chunks"], expected_frames=n_frames, expected_completion_tokens=n_frames
        )
        if _transport_ok(raw) and val["ok"]:
            ok_count += 1
        if proto == "messages" and (audit["per_request"].get(rid) or {}).get(
            "surface"
        ) == expected_log_surface("messages"):
            msg_surface_ok += 1
    return {
        "passed": idle_ok and audit["accounted"] and ok_count == len(meta) and msg_surface_ok == 5,
        "reconciliation": audit,
        "completed_ok": ok_count,
        "expected": len(meta),
        "messages_surface_verified": msg_surface_ok,
        "reservations_after": res_after,
    }


async def _run_cases_against_gateway(
    *,
    gw_url: str,
    mock_url: str,
    db: asyncpg.Connection,
    keys: list[str],
    store_full_content: bool = False,
    input_profiles_only: bool = False,
) -> dict[str, Any]:
    """Execute the streamlined PR 5 real-gateway E2E protocol, input-profile, and anomaly suite."""
    owners = await _fetch_owners(db)
    async with aiohttp.ClientSession() as session:
        h = _CaseHarness(
            session=session,
            gw_url=gw_url,
            mock_url=mock_url,
            db=db,
            keys=keys,
            owners=owners,
            run_tag=secrets.token_hex(3),
            store_full_content=store_full_content,
        )
        if input_profiles_only:
            return {"input_profiles_and_context_overhead": await _case_input_profiles(h)}
        return {
            "protocol_parity_chat_vs_messages": await _case_protocol_parity(h),
            "tools_and_reasoning": await _case_tools_and_reasoning(h),
            "input_profiles_and_context_overhead": await _case_input_profiles(h),
            "anomaly_truncation_and_trailing_fulltext": await _case_truncation_and_fulltext(h),
            "anomaly_midstream_disconnect": await _case_disconnect(h),
            "anomaly_slow_reader_and_burst": await _case_slow_reader_and_burst(h),
        }


def run_protocol_suite(
    *,
    db_mode: str = "private-tmpfs",
    accounting_mode: str = "local",
    cpu_plan: CpuPlan | None = None,
    engine_bin: Path | None = None,
    allow_stale_engine: bool = False,
    compare_full_content: bool = False,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """Run the PR 5 protocol suite against an isolated single-worker gateway and private PostgreSQL."""
    if db_mode not in ("private-tmpfs", "private-disk"):
        raise ConfigError(f"protocol suite requires private-tmpfs or private-disk, got {db_mode!r}")
    if accounting_mode not in ("local", "shared"):
        raise ConfigError(f"unsupported accounting_mode {accounting_mode!r}")

    plan = cpu_plan or auto_shared_cpu_plan()
    allocation = validate_cpu_plan(plan, workers=1, db_mode=db_mode, topology="single")  # type: ignore[arg-type]
    gw_cpus = allocation.active_roles.get("gateway", ())
    mock_cpus = allocation.active_roles.get("mock", ())
    pg_cpus = allocation.active_roles.get("postgres", ())

    api_key_secret, jwt_secret = secrets.token_hex(24), secrets.token_hex(24)
    mock_ns = argparse.Namespace(ttft_ms=15.0, frame_interval_ms=8.0, frames=12)

    def _run_pass(*, store_full: bool, input_profiles_only: bool = False) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="hi-proto-suite-") as tmp_str:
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

                keys_path = tmpdir / "keys.txt"
                asyncio.run(
                    harness._seed_db(
                        db_name=db_handle.db_name,
                        mock_url=mock_url,
                        num_accounts=16,
                        api_key_secret=api_key_secret,
                        jwt_secret=jwt_secret,
                        keys_path=keys_path,
                        price_per_million="1",
                        stream_usage=True,
                        accounting_mode=accounting_mode,
                        db_host=db_handle.host,
                        db_port=db_handle.port,
                        db_user=db_handle.user,
                        db_password=db_handle.password,
                    )
                )
                keys = [
                    ln.strip()
                    for ln in keys_path.read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
                gw_ns = argparse.Namespace(
                    store_full_content=store_full,
                    loop="uvloop",
                    http="httptools",
                    disable_gc=False,
                    request_probe="detail",
                    request_pool=4,
                )
                gw_proc, gw_url, gw_rt = harness._start_gateway(
                    tmpdir,
                    db_handle.db_name,
                    api_key_secret,
                    jwt_secret,
                    gw_ns,
                    db_host=db_handle.host,
                    db_port=db_handle.port,
                    db_user=db_handle.user,
                    db_password=db_handle.password,
                )
                scope.register("gateway", gw_proc)
                apply_cpu_affinity(gw_proc.pid, gw_cpus, shared=allocation.shared)

                async def _exec() -> dict[str, Any]:
                    conn = await asyncpg.connect(
                        host=db_handle.host,
                        port=db_handle.port,
                        user=db_handle.user,
                        password=db_handle.password,
                        database=db_handle.db_name,
                    )
                    try:
                        return await _run_cases_against_gateway(
                            gw_url=gw_url,
                            mock_url=mock_url,
                            db=conn,
                            keys=keys,
                            store_full_content=store_full,
                            input_profiles_only=input_profiles_only,
                        )
                    finally:
                        await conn.close()

                return {
                    "cases": asyncio.run(_exec()),
                    "runtime": gw_rt,
                    "engine": engine_info.to_sanitized_dict(),
                }

    meta_pass = _run_pass(store_full=False, input_profiles_only=False)
    all_cases = dict(meta_pass["cases"])

    if compare_full_content:
        full_pass = _run_pass(store_full=True, input_profiles_only=True)
        full_case = full_pass["cases"]["input_profiles_and_context_overhead"]
        meta_entries = all_cases["input_profiles_and_context_overhead"]["entries"]
        full_entries = full_case["entries"]
        by_key_meta = {(e["protocol"], e["input_profile"]): e for e in meta_entries}
        by_key_full = {(e["protocol"], e["input_profile"]): e for e in full_entries}
        diffs = [
            {
                "protocol": key[0],
                "input_profile": key[1],
                "sample_count": 1,
                "metadata_latency_ms": by_key_meta[key]["latency_ms"],
                "full_content_latency_ms": by_key_full[key]["latency_ms"],
                "delta_ms": round(
                    float(by_key_full[key]["latency_ms"]) - float(by_key_meta[key]["latency_ms"]), 3
                ),
                "metadata_has_content": by_key_meta[key].get("logged_has_content"),
                "full_content_has_content": by_key_full[key].get("logged_has_content"),
            }
            for key in sorted(by_key_meta.keys() & by_key_full.keys())
        ]
        all_cases["full_content_vs_metadata_overhead"] = {
            "passed": bool(full_case["passed"]),
            "scope": _SMOKE_SAMPLE_SCOPE,
            "sample_count_per_cell": 1,
            "note": _SMOKE_SAMPLE_NOTE,
            "reconciliation": full_case["reconciliation"],
            "full_content_entries": full_entries,
            "comparisons": diffs,
        }

    all_passed = all(bool(v.get("passed", False)) for v in all_cases.values())
    result = {
        "schema_version": 1,
        "execution_scope": {
            "topology": "single_gateway_isolated",
            "workers": 1,
            "shared_with_main_trial": False,
            "accounting_mode": accounting_mode,
            "db_mode": db_mode,
            "note": (
                "Protocol suite runs against an isolated single-worker gateway and private "
                "PostgreSQL instance, independent of the main benchmark trial verdict."
            ),
        },
        "protocols": list(SUPPORTED_PROTOCOLS),
        "deferred_protocols": ["responses"],
        "accounting_mode": accounting_mode,
        "db_mode": db_mode,
        "compare_full_content": compare_full_content,
        "all_passed": all_passed,
        "engine": meta_pass["engine"],
        "cases": all_cases,
    }
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for ``python -m benchmark.common.protocol_suite``."""
    p = argparse.ArgumentParser(
        prog="python -m benchmark.common.protocol_suite",
        description="Run Chat vs Messages translation, input-profile, tool, reasoning, and fault checks",
    )
    p.add_argument(
        "--db", dest="db_mode", choices=("private-tmpfs", "private-disk"), default="private-tmpfs"
    )
    p.add_argument("--accounting", choices=("local", "shared"), default="local")
    p.add_argument("--cpu-plan", type=Path, default=None)
    p.add_argument("--engine-bin", type=Path, default=None)
    p.add_argument("--allow-stale-engine", action="store_true")
    p.add_argument("--compare-full-content", action="store_true")
    p.add_argument("--output", type=Path, default=None)
    args = p.parse_args(argv)

    plan = load_cpu_plan(args.cpu_plan) if args.cpu_plan is not None else None
    res = run_protocol_suite(
        db_mode=args.db_mode,
        accounting_mode=args.accounting,
        cpu_plan=plan,
        engine_bin=args.engine_bin,
        allow_stale_engine=args.allow_stale_engine,
        compare_full_content=args.compare_full_content,
        output_path=args.output,
    )
    print(json.dumps(res, indent=2))
    return 0 if res["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
