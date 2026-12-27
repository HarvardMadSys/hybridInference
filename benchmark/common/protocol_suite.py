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
    validate_chat_json_response,
    validate_chat_sse_stream,
    validate_messages_json_response,
    validate_messages_sse_stream,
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
    """Perform strict per-request log, ledger, identity, and 4-scope DB counter reconciliation.

    Rejects duplicate logs, unexpected extra logs, missing or duplicate ledger charges,
    wrong ``user_id``/``api_key_id``/``project_id`` attribution, surface mismatches,
    cross-request ID mismatches (distinguishing Chat ``req_*`` from Messages ``amsg_*``),
    and per-entity counter skew (e.g. ``56 + 0`` instead of ``28 + 28``).
    """
    issues: Counter[str] = Counter()
    if reservations_after != 0:
        issues["unsettled_reservations"] += int(reservations_after)

    unattr = int(probe_samples.get("unattributed_charges") or 0)
    if unattr > 0:
        issues["unattributed_charges"] += unattr

    charges_map = probe_samples.get("charges")
    writes_map = probe_samples.get("writes")
    req_id_map = probe_samples.get("request_id_map")
    if not isinstance(charges_map, Mapping):
        issues["missing_probe_charges"] += 1
        charges_map = {}
    if not isinstance(writes_map, Mapping):
        issues["missing_probe_writes"] += 1
        writes_map = {}
    if not isinstance(req_id_map, Mapping):
        issues["missing_probe_request_id_map"] += 1
        req_id_map = {}

    logs_by_client: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in log_rows:
        logs_by_client[str(row.get("client") or "")].append(row)

    expected_bucket_counts: Counter[tuple[str, ...]] = Counter()
    expected_bucket_amounts: Counter[tuple[str, ...]] = Counter()
    consumed_clients: set[str] = set()
    consumed_writes: set[str] = set()
    consumed_charges: set[str] = set()
    per_request: dict[str, dict[str, Any]] = {}
    expected_micro_total = 0
    logged_micro_total = 0

    for spec in expected_requests:
        cid = str(spec["bench_id"])
        acc_idx = int(spec["account_idx"])
        proto = str(spec["protocol"])
        exp_status = spec.get("status_code", 200)
        exp_amount = spec.get("expected_amount")
        exp_prompt = spec.get("expected_prompt_tokens")
        exp_comp = spec.get("expected_completion_tokens")
        exp_estimated = spec.get("expected_estimated")
        expect_billed = bool(spec.get("expect_billed", True))
        require_positive_billing = bool(spec.get("require_positive_billing", False))

        if acc_idx < 0 or acc_idx >= len(owners):
            issues["invalid_account_index"] += 1
            continue
        owner_uid, owner_kid, owner_pid = owners[acc_idx]
        consumed_clients.add(cid)

        matches = logs_by_client.get(cid, [])
        if not matches:
            issues["missing_log"] += 1
            per_request[cid] = {"ok": False, "error": "missing_log"}
            continue
        if len(matches) > 1:
            issues["duplicate_log"] += len(matches) - 1
            per_request[cid] = {"ok": False, "error": f"duplicate_log:{len(matches)}"}
            continue

        row = matches[0]
        req_id = str(row.get("request_id") or "")
        log_uid = row.get("user_id")
        col_kid = row.get("col_key_id")
        meta_kid = row.get("kid")
        col_pid = row.get("col_project_id")
        meta_pid = row.get("project_id")
        surface = row.get("surface")
        status_code = row.get("status_code")
        amount = int(row.get("amount") or 0)
        prompt_tok = int(row.get("prompt_tokens") or 0)
        comp_tok = int(row.get("completion_tokens") or 0)
        estimated_flag = bool(row.get("estimated"))
        has_content = bool(row.get("has_content"))

        logged_micro_total += amount
        if log_uid != owner_uid:
            issues["user_mismatch"] += 1
        if str(col_kid) != str(owner_kid) or str(meta_kid) != str(owner_kid):
            issues["key_mismatch"] += 1
        if str(col_pid) != str(owner_pid) or str(meta_pid) != str(owner_pid):
            issues["project_mismatch"] += 1
        if surface != expected_log_surface(proto):
            issues["surface_mismatch"] += 1
        if has_content != store_full_content:
            issues["full_content_flag_mismatch"] += 1
        if exp_status is not None and status_code != int(exp_status):
            issues["status_mismatch"] += 1
        if exp_estimated is not None and estimated_flag != bool(exp_estimated):
            issues["estimated_flag_mismatch"] += 1
        if exp_prompt is not None and prompt_tok != int(exp_prompt):
            issues["prompt_tokens_mismatch"] += 1
        if exp_comp is not None and comp_tok != int(exp_comp):
            issues["completion_tokens_mismatch"] += 1
        if exp_amount is not None:
            if amount != int(exp_amount):
                issues["amount_mismatch"] += 1
        elif require_positive_billing and (
            prompt_tok <= 0 or comp_tok < 0 or amount <= 0 or amount != prompt_tok + comp_tok
        ):
            issues["disconnect_usage_or_cost_invalid"] += 1

        raw_mapped = req_id_map.get(cid)
        mapped_list = [str(x) for x in raw_mapped] if isinstance(raw_mapped, (list, tuple)) else []
        single_mapped_id: str | None = None
        if len(mapped_list) == 0:
            issues["missing_request_id_map"] += 1
        elif len(mapped_list) > 1:
            issues["duplicate_request_id_map"] += len(mapped_list) - 1
        else:
            single_mapped_id = mapped_list[0]
            if not req_id or req_id != single_mapped_id:
                issues["request_id_map_mismatch"] += 1
        if not req_id or req_id not in writes_map:
            issues["missing_probe_write"] += 1
        else:
            consumed_writes.add(req_id)

        raw_charges = charges_map.get(cid) or ()
        parsed_charges = [p for p in (_parse_charge_entry(c) for c in raw_charges) if p is not None]
        consumed_charges.add(cid)

        billed_amount = int(exp_amount) if exp_amount is not None else amount
        if expect_billed and billed_amount > 0:
            expected_micro_total += billed_amount
            if len(parsed_charges) == 0:
                issues["missing_charge"] += 1
            elif len(parsed_charges) > 1:
                issues["duplicate_charge"] += len(parsed_charges) - 1
            else:
                ch = parsed_charges[0]
                if not ch["rich"]:
                    issues["non_rich_charge"] += 1
                if ch["amount"] != billed_amount:
                    issues["charge_amount_mismatch"] += 1
                if ch["user_id"] != owner_uid:
                    issues["charge_user_mismatch"] += 1
                if str(ch["api_key_id"]) != str(owner_kid):
                    issues["charge_key_mismatch"] += 1
                if str(ch["project_id"]) != str(owner_pid):
                    issues["charge_project_mismatch"] += 1
                if ch.get("client_request_id") is not None and str(ch["client_request_id"]) != cid:
                    issues["charge_client_id_mismatch"] += 1

                ch_req_id = str(ch["request_id"]) if ch.get("request_id") is not None else None
                ch_trans_id = (
                    str(ch["transport_request_id"])
                    if ch.get("transport_request_id") is not None
                    else None
                )
                ch_log_id = (
                    str(ch["log_request_id"]) if ch.get("log_request_id") is not None else None
                )
                if proto == "messages":
                    # Messages uses amsg_* in api_logs while ctx.request_id stays client bench_id.
                    transport_ok = ch_trans_id == cid
                    log_link_ok = (
                        single_mapped_id is not None
                        and ch_log_id is not None
                        and ch_log_id == single_mapped_id
                    )
                    if not (transport_ok and log_link_ok):
                        issues["charge_request_id_mismatch"] += 1
                else:
                    if (
                        single_mapped_id is None
                        or ch_req_id != single_mapped_id
                        or (ch_log_id is not None and ch_log_id != single_mapped_id)
                    ):
                        issues["charge_request_id_mismatch"] += 1

                spend_days, spend_invalid = _parse_spend_charged_days(
                    row.get("spend_charged_days"), billed_amount
                )
                if spend_invalid:
                    issues["invalid_spend_charged_days"] += 1
                probe_days: list[tuple[str, int, int]] | None = None
                if _is_iso_day(ch.get("day")):
                    probe_days = [(str(ch["day"]), int(ch["amount"]), 1)]
                if spend_days is not None and probe_days is not None:
                    spend_by_day = Counter({d: amt for d, amt, _ in spend_days})
                    probe_by_day = Counter({d: amt for d, amt, _ in probe_days})
                    if spend_by_day != probe_by_day:
                        issues["charge_day_mismatch"] += 1
                resolved_days = spend_days or probe_days
                if resolved_days is None:
                    issues["missing_charge_day"] += 1
                else:
                    for bday, day_amt, day_reqs in resolved_days:
                        bmonth = bday[:7]
                        for bkey in (
                            ("user", owner_uid, bday),
                            ("key", str(owner_kid), bday),
                            ("scope", owner_pid, f"d:{bday}"),
                            ("scope", owner_pid, f"m:{bmonth}"),
                        ):
                            expected_bucket_counts[bkey] += day_reqs
                            expected_bucket_amounts[bkey] += day_amt
        elif parsed_charges:
            issues["unexpected_charge_for_unbilled_request"] += len(parsed_charges)

        per_request[cid] = {
            "request_id": req_id,
            "protocol": proto,
            "status_code": status_code,
            "amount": amount,
            "prompt_tokens": prompt_tok,
            "completion_tokens": comp_tok,
            "estimated": estimated_flag,
            "surface": surface,
            "has_content": has_content,
            "charges_count": len(parsed_charges),
        }

    # Check for unexpected extra logs, request_id_map entries, writes, or charges.
    for cid, rows_for_cid in logs_by_client.items():
        if cid not in consumed_clients:
            issues["unexpected_extra_log"] += len(rows_for_cid)
    for cid, mapped_vals in req_id_map.items():
        if str(cid) not in consumed_clients and mapped_vals:
            issues["unexpected_request_id_map"] += (
                len(mapped_vals) if isinstance(mapped_vals, (list, tuple)) else 1
            )
    for rid in writes_map:
        if str(rid) not in consumed_writes:
            issues["unexpected_probe_write"] += 1
    for cid, chs in charges_map.items():
        if str(cid) not in consumed_charges and chs:
            issues["unexpected_probe_charge"] += len(chs) if isinstance(chs, (list, tuple)) else 1

    # Strict per-entity 4-scope DB counter comparison (catches 56+0 vs 28+28, missing/extra writes).
    all_bkeys = (
        set(counters_before.keys())
        | set(counters_after.keys())
        | set(expected_bucket_counts.keys())
    )
    charged_micro_total = 0
    for bkey in all_bkeys:
        n0, c0 = counters_before.get(bkey, (0, 0))
        n1, c1 = counters_after.get(bkey, (0, 0))
        dn, dc = n1 - n0, c1 - c0
        if bkey[0] == "user":
            charged_micro_total += dc
        if dn < 0 or dc < 0:
            issues["negative_counter_delta"] += 1
        exp_dn = expected_bucket_counts.get(bkey, 0)
        exp_dc = expected_bucket_amounts.get(bkey, 0)
        if (dn, dc) != (exp_dn, exp_dc):
            issues[f"{bkey[0]}_counter_mismatch"] += 1

    return {
        "accounted": len(issues) == 0,
        "issues": dict(issues),
        "rows": len(log_rows),
        "expected_logs": len(expected_requests),
        "expected_micro_usd": expected_micro_total,
        "logged_micro_usd": logged_micro_total,
        "charged_micro_usd": charged_micro_total,
        "reservations_after": int(reservations_after),
        "per_request": per_request,
    }


async def _run_input_profiles_case(
    *,
    session: aiohttp.ClientSession,
    gw_url: str,
    mock_url: str,
    db: asyncpg.Connection,
    keys: list[str],
    owners: list[tuple[str, int, str]],
    run_tag: str,
    store_full_content: bool,
) -> dict[str, Any]:
    """Run all 3 representative input profiles across both protocols with full per-request audit."""
    profile_entries: list[dict[str, Any]] = []
    expected_reqs: list[dict[str, Any]] = []
    expected_tools_by_rid: dict[str, list[dict[str, Any]]] = {}
    c_pfx = f"p5-prof-{run_tag}-"
    before, last_log_id = await _reset_case(session, gw_url, mock_url, db)
    acc_i = 0
    for proto in SUPPORTED_PROTOCOLS:
        for prof in ("short_en_1k", "zh_multi_turn_100k", "long_tools_300k"):
            rid = f"{c_pfx}{proto}-{prof}"
            acc_idx = acc_i % len(keys)
            acc_i += 1
            b_p, h_p, p_meta = build_protocol_request(
                protocol=proto,
                model=harness.BENCH_MODEL_ID,
                input_profile=prof,
                bench_id=rid,
                stream=True,
                frames=4,
                interval_ms=5.0,
                ttft_ms=10.0,
            )
            expected_tools_by_rid[rid] = expected_mock_tool_summaries(b_p, proto)
            raw_p = await _send_stream_request(
                session,
                gw_url=gw_url,
                protocol=proto,
                api_key=keys[acc_idx],
                body=b_p,
                headers=h_p,
            )
            val_p = (
                validate_chat_sse_stream(
                    raw_p["chunks"], expected_frames=4, expected_completion_tokens=4
                )
                if proto == "chat"
                else validate_messages_sse_stream(
                    raw_p["chunks"], expected_frames=4, expected_output_tokens=4
                )
            )
            expected_reqs.append(
                {
                    "bench_id": rid,
                    "account_idx": acc_idx,
                    "protocol": proto,
                    "status_code": 200,
                    "expected_prompt_tokens": 16,
                    "expected_completion_tokens": 4,
                    "expected_amount": 20,
                }
            )
            profile_entries.append(
                {
                    "bench_id": rid,
                    "protocol": proto,
                    "input_profile": prof,
                    "status": raw_p["status"],
                    "ok": (
                        raw_p["status"] == 200
                        and val_p["ok"]
                        and raw_p["sent_bytes"] == p_meta.serialized_request_bytes
                    ),
                    "issues": val_p["issues"],
                    "sent_request_bytes": raw_p["sent_bytes"],
                    "latency_ms": raw_p["elapsed_ms"],
                    "first_valid_text_ms": (
                        round(val_p["first_valid_text_us"] / 1000.0, 3)
                        if isinstance(val_p["first_valid_text_us"], int)
                        else None
                    ),
                    "wire_sse_events": val_p["wire_sse_events"],
                    "wire_bytes": val_p["wire_bytes"],
                    "store_full_content": store_full_content,
                    **p_meta.to_dict(),
                }
            )
    idle_ok, _ = await _wait_gateway_idle(session, gw_url, mock_url)
    after = await snapshot_counters(db, bucketed=True)
    log_rows = await _fetch_logs_since(db, last_log_id)
    probe = await _fetch_probe_samples(session, gw_url)
    mock_evs_prof = {e["bench_id"]: e for e in await _fetch_mock_events(session, mock_url)}
    res_after = int(await db.fetchval("SELECT count(*) FROM spend_reservations"))
    audit = audit_protocol_case_records(
        expected_requests=expected_reqs,
        log_rows=log_rows,
        probe_samples=probe,
        owners=owners,
        counters_before=before,
        counters_after=after,
        store_full_content=store_full_content,
        reservations_after=res_after,
    )
    for item in profile_entries:
        pr = audit["per_request"].get(item["bench_id"]) or {}
        mev = mock_evs_prof.get(item["bench_id"])
        tools_check = verify_mock_received_tools(mev, expected_tools_by_rid[item["bench_id"]])
        item["mock_tools_count"] = tools_check["observed_count"]
        item["mock_tools_verified"] = tools_check["ok"]
        item["mock_tools_reason"] = tools_check["reason"]
        item["ok"] = bool(item["ok"]) and tools_check["ok"]
        item["logged_micro_usd"] = pr.get("amount")
        item["logged_has_content"] = pr.get("has_content")
        item["reconciled"] = audit["accounted"]
    return {
        "passed": idle_ok and audit["accounted"] and all(e["ok"] for e in profile_entries),
        "reconciliation": audit,
        "entries": profile_entries,
        "context_overhead_summary": summarize_context_overhead(profile_entries),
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
    """Execute the full PR 5 protocol, input-profile, tool, reasoning, and anomaly suite."""
    cases: dict[str, Any] = {}
    run_tag = secrets.token_hex(3)
    owners = await _fetch_owners(db)

    async with aiohttp.ClientSession() as session:
        if input_profiles_only:
            cases["input_profiles_and_context_overhead"] = await _run_input_profiles_case(
                session=session,
                gw_url=gw_url,
                mock_url=mock_url,
                db=db,
                keys=keys,
                owners=owners,
                run_tag=run_tag,
                store_full_content=store_full_content,
            )
            return cases

        # 1. Cross-protocol streaming parity (Chat vs Messages on identical content)
        c_pfx = f"p5-sp-{run_tag}-"
        before, last_log_id = await _reset_case(session, gw_url, mock_url, db)
        chat_id, msg_id = f"{c_pfx}chat", f"{c_pfx}messages"
        c_body, c_hdrs, c_meta = build_protocol_request(
            protocol="chat",
            model=harness.BENCH_MODEL_ID,
            input_profile="short_en_1k",
            bench_id=chat_id,
            stream=True,
            frames=12,
            interval_ms=8.0,
            ttft_ms=15.0,
        )
        m_body, m_hdrs, m_meta = build_protocol_request(
            protocol="messages",
            model=harness.BENCH_MODEL_ID,
            input_profile="short_en_1k",
            bench_id=msg_id,
            stream=True,
            frames=12,
            interval_ms=8.0,
            ttft_ms=15.0,
        )
        c_raw = await _send_stream_request(
            session, gw_url=gw_url, protocol="chat", api_key=keys[0], body=c_body, headers=c_hdrs
        )
        m_raw = await _send_stream_request(
            session,
            gw_url=gw_url,
            protocol="messages",
            api_key=keys[1],
            body=m_body,
            headers=m_hdrs,
        )
        idle_ok, _ = await _wait_gateway_idle(session, gw_url, mock_url)
        after = await snapshot_counters(db, bucketed=True)
        log_rows = await _fetch_logs_since(db, last_log_id)
        probe = await _fetch_probe_samples(session, gw_url)
        mock_evs = {e["bench_id"]: e for e in await _fetch_mock_events(session, mock_url)}
        res_after = int(await db.fetchval("SELECT count(*) FROM spend_reservations"))

        audit = audit_protocol_case_records(
            expected_requests=[
                {
                    "bench_id": chat_id,
                    "account_idx": 0,
                    "protocol": "chat",
                    "status_code": 200,
                    "expected_prompt_tokens": 16,
                    "expected_completion_tokens": 12,
                    "expected_amount": 28,
                },
                {
                    "bench_id": msg_id,
                    "account_idx": 1,
                    "protocol": "messages",
                    "status_code": 200,
                    "expected_prompt_tokens": 16,
                    "expected_completion_tokens": 12,
                    "expected_amount": 28,
                },
            ],
            log_rows=log_rows,
            probe_samples=probe,
            owners=owners,
            counters_before=before,
            counters_after=after,
            store_full_content=store_full_content,
            reservations_after=res_after,
        )
        c_val = validate_chat_sse_stream(
            c_raw["chunks"],
            expected_frames=12,
            expected_prompt_tokens=16,
            expected_completion_tokens=12,
        )
        m_val = validate_messages_sse_stream(
            m_raw["chunks"], expected_frames=12, expected_input_tokens=16, expected_output_tokens=12
        )
        c_pr = audit["per_request"].get(chat_id) or {}
        m_pr = audit["per_request"].get(msg_id) or {}
        m_mock = mock_evs.get(msg_id) or {}
        translation_verified = (
            m_pr.get("surface") == expected_log_surface("messages")
            and m_mock.get("request_path") == "/v1/chat/completions"
        )
        parity = compare_protocol_parity(
            chat_result=c_val,
            messages_result=m_val,
            chat_cost_micro_usd=c_pr.get("amount"),
            messages_cost_micro_usd=m_pr.get("amount"),
            messages_translation_verified=translation_verified,
        )
        cases["stream_parity_chat_vs_messages"] = {
            "passed": (
                idle_ok
                and audit["accounted"]
                and c_raw["status"] == 200
                and m_raw["status"] == 200
                and c_raw["sent_bytes"] == c_meta.serialized_request_bytes
                and m_raw["sent_bytes"] == m_meta.serialized_request_bytes
                and parity["parity_pass"]
            ),
            "parity": parity,
            "reconciliation": audit,
            "chat_elapsed_ms": c_raw["elapsed_ms"],
            "messages_elapsed_ms": m_raw["elapsed_ms"],
            "chat_input_metrics": c_meta.to_dict(),
            "messages_input_metrics": m_meta.to_dict(),
            "messages_log_surface": m_pr.get("surface"),
            "messages_mock_request_path": m_mock.get("request_path"),
            "reservations_after": res_after,
        }

        # 2. Cross-protocol non-streaming parity (Chat vs Messages)
        c_pfx = f"p5-nsp-{run_tag}-"
        before, last_log_id = await _reset_case(session, gw_url, mock_url, db)
        chat_id, msg_id = f"{c_pfx}chat", f"{c_pfx}messages"
        c_body, c_hdrs, _ = build_protocol_request(
            protocol="chat",
            model=harness.BENCH_MODEL_ID,
            input_profile="short_en_1k",
            bench_id=chat_id,
            stream=False,
            frames=0,
            ttft_ms=10.0,
        )
        m_body, m_hdrs, _ = build_protocol_request(
            protocol="messages",
            model=harness.BENCH_MODEL_ID,
            input_profile="short_en_1k",
            bench_id=msg_id,
            stream=False,
            frames=0,
            ttft_ms=10.0,
        )
        c_jraw = await _send_json_request(
            session, gw_url=gw_url, protocol="chat", api_key=keys[0], body=c_body, headers=c_hdrs
        )
        m_jraw = await _send_json_request(
            session,
            gw_url=gw_url,
            protocol="messages",
            api_key=keys[1],
            body=m_body,
            headers=m_hdrs,
        )
        idle_ok, _ = await _wait_gateway_idle(session, gw_url, mock_url)
        after = await snapshot_counters(db, bucketed=True)
        log_rows = await _fetch_logs_since(db, last_log_id)
        probe = await _fetch_probe_samples(session, gw_url)
        mock_evs = {e["bench_id"]: e for e in await _fetch_mock_events(session, mock_url)}
        res_after = int(await db.fetchval("SELECT count(*) FROM spend_reservations"))

        audit = audit_protocol_case_records(
            expected_requests=[
                {
                    "bench_id": chat_id,
                    "account_idx": 0,
                    "protocol": "chat",
                    "status_code": 200,
                    "expected_prompt_tokens": 16,
                    "expected_completion_tokens": 1,
                    "expected_amount": 17,
                },
                {
                    "bench_id": msg_id,
                    "account_idx": 1,
                    "protocol": "messages",
                    "status_code": 200,
                    "expected_prompt_tokens": 16,
                    "expected_completion_tokens": 1,
                    "expected_amount": 17,
                },
            ],
            log_rows=log_rows,
            probe_samples=probe,
            owners=owners,
            counters_before=before,
            counters_after=after,
            store_full_content=store_full_content,
            reservations_after=res_after,
        )
        c_jval = validate_chat_json_response(c_jraw["payload"] or {})
        m_jval = validate_messages_json_response(m_jraw["payload"] or {})
        c_pr, m_pr = (
            audit["per_request"].get(chat_id) or {},
            audit["per_request"].get(msg_id) or {},
        )
        m_mock = mock_evs.get(msg_id) or {}
        j_parity = compare_protocol_parity(
            chat_result=c_jval,
            messages_result=m_jval,
            chat_cost_micro_usd=c_pr.get("amount"),
            messages_cost_micro_usd=m_pr.get("amount"),
            messages_translation_verified=(
                m_pr.get("surface") == expected_log_surface("messages")
                and m_mock.get("request_path") == "/v1/chat/completions"
            ),
        )
        cases["non_stream_parity_chat_vs_messages"] = {
            "passed": (
                idle_ok
                and audit["accounted"]
                and c_jraw["status"] == 200
                and m_jraw["status"] == 200
                and j_parity["parity_pass"]
            ),
            "parity": j_parity,
            "reconciliation": audit,
            "chat_elapsed_ms": c_jraw["elapsed_ms"],
            "messages_elapsed_ms": m_jraw["elapsed_ms"],
        }

        # 3. Role-as-first-frame exclusion & chunk split/merge integrity
        role_split_results: dict[str, Any] = {}
        rs_expected: list[dict[str, Any]] = []
        c_pfx = f"p5-rs-{run_tag}-"
        before, last_log_id = await _reset_case(session, gw_url, mock_url, db)
        for idx, proto in enumerate(SUPPORTED_PROTOCOLS):
            rid_role = f"{c_pfx}role-{proto}"
            b_role, h_role, _ = build_protocol_request(
                protocol=proto,
                model=harness.BENCH_MODEL_ID,
                input_profile="short_en_1k",
                bench_id=rid_role,
                stream=True,
                frames=4,
                interval_ms=5.0,
                ttft_ms=5.0,
                extra_tags=("[role_delay_ms:120]",),
            )
            r_role = await _send_stream_request(
                session,
                gw_url=gw_url,
                protocol=proto,
                api_key=keys[idx],
                body=b_role,
                headers=h_role,
            )
            v_role = (
                validate_chat_sse_stream(
                    r_role["chunks"], expected_frames=4, expected_completion_tokens=4
                )
                if proto == "chat"
                else validate_messages_sse_stream(
                    r_role["chunks"], expected_frames=4, expected_output_tokens=4
                )
            )
            rs_expected.append(
                {
                    "bench_id": rid_role,
                    "account_idx": idx,
                    "protocol": proto,
                    "status_code": 200,
                    "expected_prompt_tokens": 16,
                    "expected_completion_tokens": 4,
                    "expected_amount": 20,
                }
            )

            rid_split = f"{c_pfx}split-{proto}"
            b_split, h_split, _ = build_protocol_request(
                protocol=proto,
                model=harness.BENCH_MODEL_ID,
                input_profile="short_en_1k",
                bench_id=rid_split,
                stream=True,
                frames=6,
                interval_ms=5.0,
                ttft_ms=5.0,
                extra_tags=("[split_frames:1]",),
            )
            r_split = await _send_stream_request(
                session,
                gw_url=gw_url,
                protocol=proto,
                api_key=keys[idx + 2],
                body=b_split,
                headers=h_split,
            )
            v_split = (
                validate_chat_sse_stream(
                    r_split["chunks"], expected_frames=6, expected_completion_tokens=6
                )
                if proto == "chat"
                else validate_messages_sse_stream(
                    r_split["chunks"], expected_frames=6, expected_output_tokens=6
                )
            )
            rs_expected.append(
                {
                    "bench_id": rid_split,
                    "account_idx": idx + 2,
                    "protocol": proto,
                    "status_code": 200,
                    "expected_prompt_tokens": 16,
                    "expected_completion_tokens": 6,
                    "expected_amount": 22,
                }
            )
            role_first_ms = (
                round(v_role["first_valid_text_us"] / 1000.0, 3)
                if isinstance(v_role["first_valid_text_us"], int)
                else None
            )
            role_split_results[proto] = {
                "role_delay_ok": (
                    r_role["status"] == 200
                    and v_role["ok"]
                    and role_first_ms is not None
                    and role_first_ms >= 100.0
                ),
                "role_first_valid_text_ms": role_first_ms,
                "split_merge_ok": (
                    r_split["status"] == 200
                    and v_split["ok"]
                    and v_split["logical_content_frames"] == 6
                ),
                "split_wire_sse_events": v_split["wire_sse_events"],
                "split_logical_frames": v_split["logical_content_frames"],
            }
        idle_ok, _ = await _wait_gateway_idle(session, gw_url, mock_url)
        after = await snapshot_counters(db, bucketed=True)
        log_rows = await _fetch_logs_since(db, last_log_id)
        probe = await _fetch_probe_samples(session, gw_url)
        res_after = int(await db.fetchval("SELECT count(*) FROM spend_reservations"))
        rs_audit = audit_protocol_case_records(
            expected_requests=rs_expected,
            log_rows=log_rows,
            probe_samples=probe,
            owners=owners,
            counters_before=before,
            counters_after=after,
            store_full_content=store_full_content,
            reservations_after=res_after,
        )
        cases["role_exclusion_and_chunk_split_merge"] = {
            "passed": (
                idle_ok
                and rs_audit["accounted"]
                and all(
                    r["role_delay_ok"] and r["split_merge_ok"] for r in role_split_results.values()
                )
            ),
            "reconciliation": rs_audit,
            "per_protocol": role_split_results,
        }

        # 4. Tool-call argument fragmentation & completeness (+ truncated counterexample)
        tool_results: dict[str, Any] = {}
        tool_expected: list[dict[str, Any]] = []
        c_pfx = f"p5-tool-{run_tag}-"
        before, last_log_id = await _reset_case(session, gw_url, mock_url, db)
        for idx, proto in enumerate(SUPPORTED_PROTOCOLS):
            rid_ok = f"{c_pfx}ok-{proto}"
            b_ok, h_ok, _ = build_protocol_request(
                protocol=proto,
                model=harness.BENCH_MODEL_ID,
                input_profile="short_en_1k",
                bench_id=rid_ok,
                stream=True,
                frames=3,
                interval_ms=5.0,
                ttft_ms=10.0,
                include_tools=True,
                extra_tags=("[mode:tool_call]",),
            )
            r_ok = await _send_stream_request(
                session, gw_url=gw_url, protocol=proto, api_key=keys[idx], body=b_ok, headers=h_ok
            )
            v_ok = (
                validate_chat_sse_stream(
                    r_ok["chunks"],
                    expected_frames=0,
                    expected_completion_tokens=3,
                    expected_finish_reason="tool_calls",
                    expect_tool_calls=True,
                    expected_tool_count=1,
                    expected_tool_name="bench_lookup",
                )
                if proto == "chat"
                else validate_messages_sse_stream(
                    r_ok["chunks"],
                    expected_frames=0,
                    expected_output_tokens=3,
                    expected_stop_reason="tool_use",
                    expect_tool_calls=True,
                    expected_tool_count=1,
                    expected_tool_name="bench_lookup",
                )
            )
            tool_expected.append(
                {
                    "bench_id": rid_ok,
                    "account_idx": idx,
                    "protocol": proto,
                    "status_code": 200,
                    "expected_prompt_tokens": 16,
                    "expected_completion_tokens": 3,
                    "expected_amount": 19,
                }
            )

            rid_bad = f"{c_pfx}trunc-{proto}"
            b_bad, h_bad, _ = build_protocol_request(
                protocol=proto,
                model=harness.BENCH_MODEL_ID,
                input_profile="short_en_1k",
                bench_id=rid_bad,
                stream=True,
                frames=2,
                interval_ms=5.0,
                ttft_ms=5.0,
                include_tools=True,
                extra_tags=("[mode:tool_call_truncated]",),
            )
            r_bad = await _send_stream_request(
                session,
                gw_url=gw_url,
                protocol=proto,
                api_key=keys[idx + 2],
                body=b_bad,
                headers=h_bad,
            )
            v_bad = (
                validate_chat_sse_stream(
                    r_bad["chunks"],
                    expected_frames=0,
                    expected_completion_tokens=2,
                    expected_finish_reason="tool_calls",
                    expect_tool_calls=True,
                    expected_tool_count=1,
                    expected_tool_name="bench_lookup",
                )
                if proto == "chat"
                else validate_messages_sse_stream(
                    r_bad["chunks"],
                    expected_frames=0,
                    expected_output_tokens=2,
                    expected_stop_reason="tool_use",
                    expect_tool_calls=True,
                    expected_tool_count=1,
                    expected_tool_name="bench_lookup",
                )
            )
            tool_expected.append(
                {
                    "bench_id": rid_bad,
                    "account_idx": idx + 2,
                    "protocol": proto,
                    "status_code": 200,
                    "expected_prompt_tokens": 16,
                    "expected_completion_tokens": 2,
                    "expected_amount": 18,
                }
            )
            ok_tcs = v_ok.get("tool_calls") or []
            parsed_args = ok_tcs[0].get("parsed_arguments") if len(ok_tcs) == 1 else None
            bad_tcs = v_bad.get("tool_calls") or []
            bad_raw_args = str(bad_tcs[0].get("raw_arguments") or "") if len(bad_tcs) == 1 else ""
            trunc_caught = (
                r_bad["status"] == 200
                and len(bad_tcs) == 1
                and bool(bad_tcs[0].get("id"))
                and bad_tcs[0].get("name") == "bench_lookup"
                and bad_raw_args.startswith('{"path":"/tmp/bench.txt"')
                and bad_tcs[0].get("arguments_complete") is False
                and (not v_bad["ok"])
                and v_bad["issues"] == ["incomplete_tool_arguments:index=0"]
            )
            tool_results[proto] = {
                "ok_bench_id": rid_ok,
                "bad_bench_id": rid_bad,
                "expected_tools_ok": expected_mock_tool_summaries(b_ok, proto),
                "expected_tools_bad": expected_mock_tool_summaries(b_bad, proto),
                "complete_ok": (
                    r_ok["status"] == 200
                    and v_ok["ok"]
                    and len(ok_tcs) == 1
                    and bool(ok_tcs[0].get("id"))
                    and ok_tcs[0].get("name") == "bench_lookup"
                    and v_ok["first_tool_delta_us"] is not None
                    and v_ok["first_valid_text_us"] is None
                    and parsed_args == {"path": "/tmp/bench.txt", "lines": 42}
                ),
                "first_tool_delta_ms": (
                    round(v_ok["first_tool_delta_us"] / 1000.0, 3)
                    if isinstance(v_ok["first_tool_delta_us"], int)
                    else None
                ),
                "first_valid_text_us": v_ok["first_valid_text_us"],
                "parsed_arguments": parsed_args,
                "truncated_status": r_bad["status"],
                "truncated_raw_arguments": bad_raw_args,
                "truncated_counterexample_caught": trunc_caught,
                "truncated_issues": v_bad["issues"],
            }
        idle_ok, _ = await _wait_gateway_idle(session, gw_url, mock_url)
        after = await snapshot_counters(db, bucketed=True)
        log_rows = await _fetch_logs_since(db, last_log_id)
        probe = await _fetch_probe_samples(session, gw_url)
        mock_evs_tool = {e["bench_id"]: e for e in await _fetch_mock_events(session, mock_url)}
        res_after = int(await db.fetchval("SELECT count(*) FROM spend_reservations"))
        for tr in tool_results.values():
            ok_tc = verify_mock_received_tools(
                mock_evs_tool.get(tr["ok_bench_id"]), tr.pop("expected_tools_ok")
            )
            bad_tc = verify_mock_received_tools(
                mock_evs_tool.get(tr["bad_bench_id"]), tr.pop("expected_tools_bad")
            )
            tr["mock_tools_count_ok"] = ok_tc["observed_count"]
            tr["mock_tools_verified_ok"] = ok_tc["ok"]
            tr["mock_tools_count_truncated"] = bad_tc["observed_count"]
            tr["mock_tools_verified_truncated"] = bad_tc["ok"]
            tr["complete_ok"] = bool(tr["complete_ok"]) and ok_tc["ok"]
            tr["truncated_counterexample_caught"] = (
                bool(tr["truncated_counterexample_caught"]) and bad_tc["ok"]
            )
        tool_audit = audit_protocol_case_records(
            expected_requests=tool_expected,
            log_rows=log_rows,
            probe_samples=probe,
            owners=owners,
            counters_before=before,
            counters_after=after,
            store_full_content=store_full_content,
            reservations_after=res_after,
        )
        cases["tool_call_fragmentation_and_completeness"] = {
            "passed": (
                idle_ok
                and tool_audit["accounted"]
                and all(
                    r["complete_ok"] and r["truncated_counterexample_caught"]
                    for r in tool_results.values()
                )
            ),
            "reconciliation": tool_audit,
            "per_protocol": tool_results,
        }

        # 5. Reasoning / thinking frames + block transition
        reasoning_results: dict[str, Any] = {}
        reas_expected: list[dict[str, Any]] = []
        c_pfx = f"p5-reas-{run_tag}-"
        before, last_log_id = await _reset_case(session, gw_url, mock_url, db)
        for idx, proto in enumerate(SUPPORTED_PROTOCOLS):
            rid = f"{c_pfx}{proto}"
            b_r, h_r, _ = build_protocol_request(
                protocol=proto,
                model=harness.BENCH_MODEL_ID,
                input_profile="short_en_1k",
                bench_id=rid,
                stream=True,
                frames=4,
                interval_ms=8.0,
                ttft_ms=10.0,
                extra_tags=("[mode:reasoning][reasoning_frames:3]",),
            )
            raw_r = await _send_stream_request(
                session, gw_url=gw_url, protocol=proto, api_key=keys[idx], body=b_r, headers=h_r
            )
            val_r = (
                validate_chat_sse_stream(
                    raw_r["chunks"],
                    expected_frames=4,
                    expected_completion_tokens=7,
                    expected_reasoning_frames=3,
                )
                if proto == "chat"
                else validate_messages_sse_stream(
                    raw_r["chunks"],
                    expected_frames=4,
                    expected_output_tokens=7,
                    expected_reasoning_frames=3,
                )
            )
            reas_expected.append(
                {
                    "bench_id": rid,
                    "account_idx": idx,
                    "protocol": proto,
                    "status_code": 200,
                    "expected_prompt_tokens": 16,
                    "expected_completion_tokens": 7,
                    "expected_amount": 23,
                }
            )
            order_ok = (
                isinstance(val_r["first_reasoning_us"], int)
                and isinstance(val_r["first_valid_text_us"], int)
                and val_r["first_reasoning_us"] < val_r["first_valid_text_us"]
            )
            block_ok = (
                True if proto == "chat" else (val_r.get("block_order") == ["thinking", "text"])
            )
            reasoning_results[proto] = {
                "ok": raw_r["status"] == 200 and val_r["ok"] and order_ok and block_ok,
                "issues": val_r["issues"],
                "reasoning_frames": val_r["reasoning_frames"],
                "logical_content_frames": val_r["logical_content_frames"],
                "first_reasoning_ms": (
                    round(val_r["first_reasoning_us"] / 1000.0, 3)
                    if isinstance(val_r["first_reasoning_us"], int)
                    else None
                ),
                "first_valid_text_ms": (
                    round(val_r["first_valid_text_us"] / 1000.0, 3)
                    if isinstance(val_r["first_valid_text_us"], int)
                    else None
                ),
                "block_order": val_r.get("block_order"),
            }
        idle_ok, _ = await _wait_gateway_idle(session, gw_url, mock_url)
        after = await snapshot_counters(db, bucketed=True)
        log_rows = await _fetch_logs_since(db, last_log_id)
        probe = await _fetch_probe_samples(session, gw_url)
        res_after = int(await db.fetchval("SELECT count(*) FROM spend_reservations"))
        reas_audit = audit_protocol_case_records(
            expected_requests=reas_expected,
            log_rows=log_rows,
            probe_samples=probe,
            owners=owners,
            counters_before=before,
            counters_after=after,
            store_full_content=store_full_content,
            reservations_after=res_after,
        )
        cases["reasoning_frames_and_block_transition"] = {
            "passed": (
                idle_ok
                and reas_audit["accounted"]
                and all(r["ok"] for r in reasoning_results.values())
            ),
            "reconciliation": reas_audit,
            "per_protocol": reasoning_results,
        }

        # 6. Three minimum input profiles (1 KiB EN, 100 KiB ZH multi-turn, 300 KiB long+tools)
        cases["input_profiles_and_context_overhead"] = await _run_input_profiles_case(
            session=session,
            gw_url=gw_url,
            mock_url=mock_url,
            db=db,
            keys=keys,
            owners=owners,
            run_tag=run_tag,
            store_full_content=store_full_content,
        )

        # 7a. Anomaly: mid-stream upstream truncation (HTTP 200 to client, 3 frames, mock truncated,
        # independent failure logs 500/502 with zero billing, zero counter deltas, zero reservations)
        trunc_results: dict[str, Any] = {}
        trunc_expected: list[dict[str, Any]] = []
        c_pfx = f"p5-trunc-{run_tag}-"
        before_tr, last_log_tr = await _reset_case(session, gw_url, mock_url, db)
        for idx, proto in enumerate(SUPPORTED_PROTOCOLS):
            rid_tr = f"{c_pfx}{proto}"
            b_tr, h_tr, _ = build_protocol_request(
                protocol=proto,
                model=harness.BENCH_MODEL_ID,
                input_profile="short_en_1k",
                bench_id=rid_tr,
                stream=True,
                frames=10,
                interval_ms=5.0,
                ttft_ms=5.0,
                extra_tags=("[fault:truncate_after:3]",),
            )
            r_tr = await _send_stream_request(
                session, gw_url=gw_url, protocol=proto, api_key=keys[idx], body=b_tr, headers=h_tr
            )
            v_tr = (
                validate_chat_sse_stream(
                    r_tr["chunks"], expected_frames=10, expected_completion_tokens=10
                )
                if proto == "chat"
                else validate_messages_sse_stream(
                    r_tr["chunks"], expected_frames=10, expected_output_tokens=10
                )
            )
            # Production gateway logs failure with zero billing: Chat 500 (routing_info fallback),
            # Messages 502 (anthropic_messages stream error handler).
            trunc_expected.append(
                {
                    "bench_id": rid_tr,
                    "account_idx": idx,
                    "protocol": proto,
                    "status_code": 500 if proto == "chat" else 502,
                    "expected_prompt_tokens": 0,
                    "expected_completion_tokens": 0,
                    "expected_amount": 0,
                    "expect_billed": False,
                }
            )
            trunc_results[proto] = {
                "bench_id": rid_tr,
                "status": r_tr["status"],
                "logical_content_frames": v_tr["logical_content_frames"],
                "saw_terminal_stop": (
                    bool(v_tr.get("saw_done"))
                    if proto == "chat"
                    else bool(v_tr.get("saw_message_stop"))
                ),
                "ok_validator": v_tr["ok"],
                "issues": v_tr["issues"],
            }
        idle_tr, _ = await _wait_gateway_idle(session, gw_url, mock_url)
        after_tr = await snapshot_counters(db, bucketed=True)
        logs_tr = await _fetch_logs_since(db, last_log_tr)
        mock_evs_tr = {e["bench_id"]: e for e in await _fetch_mock_events(session, mock_url)}
        probe_tr = await _fetch_probe_samples(session, gw_url)
        res_tr = int(await db.fetchval("SELECT count(*) FROM spend_reservations"))
        trunc_audit = audit_protocol_case_records(
            expected_requests=trunc_expected,
            log_rows=logs_tr,
            probe_samples=probe_tr,
            owners=owners,
            counters_before=before_tr,
            counters_after=after_tr,
            store_full_content=store_full_content,
            reservations_after=res_tr,
        )
        for tr_rec in trunc_results.values():
            mev = mock_evs_tr.get(tr_rec["bench_id"]) or {}
            tr_rec["mock_outcome"] = mev.get("outcome")
            tr_rec["mock_frames_sent"] = mev.get("frames_sent")
            tr_rec["truncation_caught"] = (
                tr_rec["status"] == 200
                and tr_rec["logical_content_frames"] == 3
                and (not tr_rec["ok_validator"])
                and (not tr_rec["saw_terminal_stop"])
                and mev.get("outcome") == "truncated"
                and mev.get("frames_sent") == 3
            )

        # 7b. Anomaly: trailing full-text repetition (must NOT double-count logical_content_frames, must fail validation & reconcile billing)
        dup_results: dict[str, Any] = {}
        dup_expected: list[dict[str, Any]] = []
        c_pfx = f"p5-dup-{run_tag}-"
        before_dup, last_log_dup = await _reset_case(session, gw_url, mock_url, db)
        for idx, proto in enumerate(SUPPORTED_PROTOCOLS):
            rid_dup = f"{c_pfx}{proto}"
            b_dup, h_dup, _ = build_protocol_request(
                protocol=proto,
                model=harness.BENCH_MODEL_ID,
                input_profile="short_en_1k",
                bench_id=rid_dup,
                stream=True,
                frames=4,
                interval_ms=5.0,
                ttft_ms=5.0,
                extra_tags=("[fault:trailing_fulltext]",),
            )
            r_dup = await _send_stream_request(
                session,
                gw_url=gw_url,
                protocol=proto,
                api_key=keys[idx + 2],
                body=b_dup,
                headers=h_dup,
            )
            v_dup = (
                validate_chat_sse_stream(
                    r_dup["chunks"], expected_frames=4, expected_completion_tokens=4
                )
                if proto == "chat"
                else validate_messages_sse_stream(
                    r_dup["chunks"], expected_frames=4, expected_output_tokens=4
                )
            )
            dup_expected.append(
                {
                    "bench_id": rid_dup,
                    "account_idx": idx + 2,
                    "protocol": proto,
                    "status_code": 200,
                    "expected_prompt_tokens": 16,
                    "expected_completion_tokens": 4,
                    "expected_amount": 20,
                }
            )
            dup_results[proto] = {
                "bench_id": rid_dup,
                "status": r_dup["status"],
                "logical_content_frames": v_dup["logical_content_frames"],
                "raw_markers_seen": v_dup["raw_markers_seen"],
                "trailing_fulltext_caught": (
                    r_dup["status"] == 200
                    and (not v_dup["ok"])
                    and v_dup["logical_content_frames"] == 4
                    and v_dup["raw_markers_seen"] > 4
                    and (v_dup["duplicate_frames"] > 0 or v_dup["out_of_order_frames"] > 0)
                ),
                "trailing_fulltext_issues": v_dup["issues"],
            }
        idle_dup, _ = await _wait_gateway_idle(session, gw_url, mock_url)
        after_dup = await snapshot_counters(db, bucketed=True)
        logs_dup = await _fetch_logs_since(db, last_log_dup)
        probe_dup = await _fetch_probe_samples(session, gw_url)
        res_dup = int(await db.fetchval("SELECT count(*) FROM spend_reservations"))
        dup_audit = audit_protocol_case_records(
            expected_requests=dup_expected,
            log_rows=logs_dup,
            probe_samples=probe_dup,
            owners=owners,
            counters_before=before_dup,
            counters_after=after_dup,
            store_full_content=store_full_content,
            reservations_after=res_dup,
        )
        cases["anomaly_truncation_and_trailing_fulltext"] = {
            "passed": (
                idle_tr
                and idle_dup
                and trunc_audit["accounted"]
                and dup_audit["accounted"]
                and all(r["truncation_caught"] for r in trunc_results.values())
                and all(r["trailing_fulltext_caught"] for r in dup_results.values())
            ),
            "reservations_after": max(res_tr, res_dup),
            "truncation_reconciliation": trunc_audit,
            "trailing_fulltext_reconciliation": dup_audit,
            "per_protocol": {
                proto: {
                    "truncation": trunc_results[proto],
                    "trailing_fulltext": dup_results[proto],
                }
                for proto in SUPPORTED_PROTOCOLS
            },
        }

        # 8. Anomaly: slow reader backpressure
        slow_results: dict[str, Any] = {}
        slow_expected: list[dict[str, Any]] = []
        c_pfx = f"p5-slow-{run_tag}-"
        before, last_log_id = await _reset_case(session, gw_url, mock_url, db)
        for idx, proto in enumerate(SUPPORTED_PROTOCOLS):
            rid = f"{c_pfx}{proto}"
            b_s, h_s, _ = build_protocol_request(
                protocol=proto,
                model=harness.BENCH_MODEL_ID,
                input_profile="short_en_1k",
                bench_id=rid,
                stream=True,
                frames=8,
                interval_ms=5.0,
                ttft_ms=5.0,
            )
            r_s = await _send_stream_request(
                session,
                gw_url=gw_url,
                protocol=proto,
                api_key=keys[idx],
                body=b_s,
                headers=h_s,
                slow_read_ms=15.0,
            )
            v_s = (
                validate_chat_sse_stream(
                    r_s["chunks"], expected_frames=8, expected_completion_tokens=8
                )
                if proto == "chat"
                else validate_messages_sse_stream(
                    r_s["chunks"], expected_frames=8, expected_output_tokens=8
                )
            )
            slow_expected.append(
                {
                    "bench_id": rid,
                    "account_idx": idx,
                    "protocol": proto,
                    "status_code": 200,
                    "expected_prompt_tokens": 16,
                    "expected_completion_tokens": 8,
                    "expected_amount": 24,
                }
            )
            slow_results[proto] = {
                "ok": r_s["status"] == 200 and v_s["ok"],
                "elapsed_ms": r_s["elapsed_ms"],
                "logical_content_frames": v_s["logical_content_frames"],
                "issues": v_s["issues"],
            }
        idle_ok, _ = await _wait_gateway_idle(session, gw_url, mock_url)
        after = await snapshot_counters(db, bucketed=True)
        log_rows = await _fetch_logs_since(db, last_log_id)
        probe = await _fetch_probe_samples(session, gw_url)
        res_after = int(await db.fetchval("SELECT count(*) FROM spend_reservations"))
        slow_audit = audit_protocol_case_records(
            expected_requests=slow_expected,
            log_rows=log_rows,
            probe_samples=probe,
            owners=owners,
            counters_before=before,
            counters_after=after,
            store_full_content=store_full_content,
            reservations_after=res_after,
        )
        cases["anomaly_slow_reader"] = {
            "passed": (
                idle_ok and slow_audit["accounted"] and all(r["ok"] for r in slow_results.values())
            ),
            "reconciliation": slow_audit,
            "reservations_after": res_after,
            "per_protocol": slow_results,
        }

        # 9. Anomaly: mid-stream client disconnect (semantic frame boundary + independent
        # estimated usage verification + upstream release + re-acquire + full billing audit)
        disc_results: dict[str, Any] = {}
        disc_sent_bodies: dict[str, dict[str, Any]] = {}
        disc_reacq_expected: list[dict[str, Any]] = []
        c_pfx = f"p5-disc-{run_tag}-"
        before, last_log_id = await _reset_case(session, gw_url, mock_url, db)
        for idx, proto in enumerate(SUPPORTED_PROTOCOLS):
            rid = f"{c_pfx}{proto}"
            b_d, h_d, _ = build_protocol_request(
                protocol=proto,
                model=harness.BENCH_MODEL_ID,
                input_profile="short_en_1k",
                bench_id=rid,
                stream=True,
                frames=100,
                interval_ms=25.0,
                ttft_ms=10.0,
            )
            disc_sent_bodies[proto] = b_d
            r_d = await _send_stream_request(
                session,
                gw_url=gw_url,
                protocol=proto,
                api_key=keys[idx],
                body=b_d,
                headers=h_d,
                disconnect_after_frames=3,
            )
            idle_d, st_d = await _wait_gateway_idle(session, gw_url, mock_url)
            # Re-acquire with same key & protocol
            rid_re = f"{c_pfx}reacq-{proto}"
            b_re, h_re, _ = build_protocol_request(
                protocol=proto,
                model=harness.BENCH_MODEL_ID,
                input_profile="short_en_1k",
                bench_id=rid_re,
                stream=True,
                frames=2,
                interval_ms=5.0,
                ttft_ms=5.0,
            )
            r_re = await _send_stream_request(
                session,
                gw_url=gw_url,
                protocol=proto,
                api_key=keys[idx],
                body=b_re,
                headers=h_re,
            )
            v_re = (
                validate_chat_sse_stream(
                    r_re["chunks"], expected_frames=2, expected_completion_tokens=2
                )
                if proto == "chat"
                else validate_messages_sse_stream(
                    r_re["chunks"], expected_frames=2, expected_output_tokens=2
                )
            )
            idle_re, _ = await _wait_gateway_idle(session, gw_url, mock_url)
            disc_reacq_expected.append(
                {
                    "bench_id": rid_re,
                    "account_idx": idx,
                    "protocol": proto,
                    "status_code": 200,
                    "expected_prompt_tokens": 16,
                    "expected_completion_tokens": 2,
                    "expected_amount": 18,
                    "expected_estimated": False,
                }
            )
            disc_results[proto] = {
                "bench_id": rid,
                "account_idx": idx,
                "cancelled_early": r_d["cancelled_early"],
                "frames_received_before_cancel": r_d["frames_received_before_cancel"],
                "prefix_errors": r_d["prefix_errors"],
                "upstream_released": idle_d and st_d["mock"].get("active_streams") == 0,
                "reacquire_ok": idle_re and r_re["status"] == 200 and v_re["ok"],
            }
        after = await snapshot_counters(db, bucketed=True)
        log_rows = await _fetch_logs_since(db, last_log_id)
        probe = await _fetch_probe_samples(session, gw_url)
        mock_evs_d = {e["bench_id"]: e for e in await _fetch_mock_events(session, mock_url)}
        res_after = int(await db.fetchval("SELECT count(*) FROM spend_reservations"))

        disc_expected: list[dict[str, Any]] = []
        cancelled_map = (
            probe.get("cancelled") if isinstance(probe.get("cancelled"), Mapping) else {}
        )
        for proto, dr in disc_results.items():
            rid = dr["bench_id"]
            mev = mock_evs_d.get(rid)
            est = verify_disconnect_estimation(
                protocol=proto,
                sent_body=disc_sent_bodies[proto],
                frames_total=100,
                client_frames_received=int(dr["frames_received_before_cancel"]),
                mock_event=mev,
                probe_cancelled=cancelled_map.get(rid),
                min_frames_before_cancel=3,
                prefix_errors=dr["prefix_errors"],
            )
            dr["estimation"] = est
            dr["mock_outcome"] = mev.get("outcome") if isinstance(mev, Mapping) else None
            dr["mock_frames_sent"] = mev.get("frames_sent") if isinstance(mev, Mapping) else None
            disc_expected.append(
                {
                    "bench_id": rid,
                    "account_idx": dr["account_idx"],
                    "protocol": proto,
                    "status_code": 499,
                    "expected_prompt_tokens": est["expected_prompt_tokens"],
                    "expected_completion_tokens": est["expected_completion_tokens"],
                    "expected_amount": est["expected_amount"],
                    "expected_estimated": True,
                }
            )
        disc_expected.extend(disc_reacq_expected)

        disc_audit = audit_protocol_case_records(
            expected_requests=disc_expected,
            log_rows=log_rows,
            probe_samples=probe,
            owners=owners,
            counters_before=before,
            counters_after=after,
            store_full_content=store_full_content,
            reservations_after=res_after,
        )
        for dr in disc_results.values():
            pr = disc_audit["per_request"].get(dr["bench_id"]) or {}
            dr["logged_status"] = pr.get("status_code")
            dr["logged_micro_usd"] = pr.get("amount")
            dr["logged_estimated"] = pr.get("estimated")
        cases["anomaly_midstream_disconnect"] = {
            "passed": (
                disc_audit["accounted"]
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
                    for r in disc_results.values()
                )
            ),
            "reconciliation": disc_audit,
            "reservations_after": res_after,
            "per_protocol": disc_results,
        }

        # 10. Anomaly: burst arrival across both Chat & Messages simultaneously
        c_pfx = f"p5-burst-{run_tag}-"
        before, last_log_id = await _reset_case(session, gw_url, mock_url, db)
        burst_tasks = []
        burst_meta: list[tuple[str, str, int]] = []
        burst_expected: list[dict[str, Any]] = []
        for idx in range(12):
            proto = "chat" if idx % 2 == 0 else "messages"
            acc_idx = idx % len(keys)
            rid = f"{c_pfx}{idx:02d}-{proto}"
            b_b, h_b, _ = build_protocol_request(
                protocol=proto,
                model=harness.BENCH_MODEL_ID,
                input_profile="short_en_1k",
                bench_id=rid,
                stream=True,
                frames=6,
                interval_ms=5.0,
                ttft_ms=10.0,
            )
            burst_meta.append((rid, proto, acc_idx))
            burst_expected.append(
                {
                    "bench_id": rid,
                    "account_idx": acc_idx,
                    "protocol": proto,
                    "status_code": 200,
                    "expected_prompt_tokens": 16,
                    "expected_completion_tokens": 6,
                    "expected_amount": 22,
                }
            )
            burst_tasks.append(
                asyncio.create_task(
                    _send_stream_request(
                        session,
                        gw_url=gw_url,
                        protocol=proto,
                        api_key=keys[acc_idx],
                        body=b_b,
                        headers=h_b,
                    )
                )
            )
        burst_raws = await asyncio.gather(*burst_tasks)
        idle_ok, _ = await _wait_gateway_idle(session, gw_url, mock_url)
        after = await snapshot_counters(db, bucketed=True)
        log_rows = await _fetch_logs_since(db, last_log_id)
        probe = await _fetch_probe_samples(session, gw_url)
        res_after = int(await db.fetchval("SELECT count(*) FROM spend_reservations"))
        burst_audit = audit_protocol_case_records(
            expected_requests=burst_expected,
            log_rows=log_rows,
            probe_samples=probe,
            owners=owners,
            counters_before=before,
            counters_after=after,
            store_full_content=store_full_content,
            reservations_after=res_after,
        )

        burst_ok = 0
        messages_surface_ok = 0
        for (rid, proto, _acc_idx), raw_b in zip(burst_meta, burst_raws, strict=True):
            v_b = (
                validate_chat_sse_stream(
                    raw_b["chunks"], expected_frames=6, expected_completion_tokens=6
                )
                if proto == "chat"
                else validate_messages_sse_stream(
                    raw_b["chunks"], expected_frames=6, expected_output_tokens=6
                )
            )
            if raw_b["status"] == 200 and v_b["ok"]:
                burst_ok += 1
            pr = burst_audit["per_request"].get(rid) or {}
            if proto == "messages" and pr.get("surface") == expected_log_surface("messages"):
                messages_surface_ok += 1
        cases["anomaly_burst_arrival"] = {
            "passed": (
                idle_ok and burst_audit["accounted"] and burst_ok == 12 and messages_surface_ok == 6
            ),
            "reconciliation": burst_audit,
            "completed_ok": burst_ok,
            "expected": 12,
            "messages_surface_verified": messages_surface_ok,
            "reservations_after": res_after,
        }

    return cases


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
    """Run the full PR 5 protocol verification suite against a real local gateway and PG15."""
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
        # Only re-run the 3 input profiles with full-content logging enabled (metadata vs full-content).
        full_pass = _run_pass(store_full=True, input_profiles_only=True)
        full_case = full_pass["cases"]["input_profiles_and_context_overhead"]
        meta_entries = all_cases["input_profiles_and_context_overhead"]["entries"]
        full_entries = full_case["entries"]
        by_key_meta = {(e["protocol"], e["input_profile"]): e for e in meta_entries}
        by_key_full = {(e["protocol"], e["input_profile"]): e for e in full_entries}
        diffs: list[dict[str, Any]] = []
        for key in sorted(by_key_meta.keys() & by_key_full.keys()):
            m_e, f_e = by_key_meta[key], by_key_full[key]
            diffs.append(
                {
                    "protocol": key[0],
                    "input_profile": key[1],
                    "metadata_latency_ms": m_e["latency_ms"],
                    "full_content_latency_ms": f_e["latency_ms"],
                    "delta_ms": round(float(f_e["latency_ms"]) - float(m_e["latency_ms"]), 3),
                    "metadata_has_content": m_e.get("logged_has_content"),
                    "full_content_has_content": f_e.get("logged_has_content"),
                }
            )
        all_cases["full_content_vs_metadata_overhead"] = {
            "passed": bool(full_case["passed"]),
            "reconciliation": full_case["reconciliation"],
            "full_content_entries": full_entries,
            "comparisons": diffs,
        }

    all_passed = all(bool(v.get("passed", False)) for v in all_cases.values())
    result = {
        "schema_version": 1,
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
