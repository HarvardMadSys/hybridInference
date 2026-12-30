#!/usr/bin/env python3
"""End-to-end real-HTTP routing benchmark orchestrator (PR 6).

Runs real Chat or Messages mixed (and forced ``tool_choice`` capability-bypass) traffic through
multi-worker FastAPI gateway processes, real auth, real spend ledgers, isolated
PostgreSQL, multi-endpoint Go Mock, and standalone Nimbus UDS lease simulator
processes. Every case verifies actual router classes, path attribution, probes,
retries/hedging, upstream amplification, billing reconciliation, and resource release.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import re
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any

from benchmark.common import harness
from benchmark.common.cluster import (
    ResourceScope,
    WorkerCluster,
    apply_cpu_affinity,
    merge_worker_probe_samples,
    resolve_go_engine,
)
from benchmark.common.config import ConfigError, CpuAllocation, RunSpec
from benchmark.common.database import DatabaseHandle, managed_database
from benchmark.common.reconcile import (
    UsageContract,
    build_cluster_drain_state,
    reconcile_trial,
)
from benchmark.common.report import (
    _atomic_write_json,
    _atomic_write_text,
    build_manifest,
    write_run_bundle,
)
from benchmark.mixed.run import (
    _fetch_owners_async,
    _partition_keys_for_contention,
    _snapshot_post_trial_async,
    _snapshot_pre_trial_async,
    _wait_cluster_drain,
    execute_mixed_trial_cycle,
    verify_account_contention_owners,
)
from benchmark.routing.assertions import evaluate_routing_case, summarize_routing_suite
from benchmark.routing.catalog import build_routing_catalog, seed_routing_database
from benchmark.routing.nimbus_sim import start_nimbus_simulator
from benchmark.routing.specs import (
    RoutingCaseSpec,
    resolve_cases_for_spec,
    routing_trials,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

_FRAME_MARKER_RE = re.compile(r"(?:\{src:([A-Za-z0-9._:-]{1,64})\})?\[(\d{6})\]")
_INTEGRITY_ERROR_KEYS = (
    "missing_frames",
    "duplicate_frames",
    "out_of_order_frames",
    "truncated_streams",
    "stream_read_errors",
    "trailing_after_done_streams",
    "block_protocol_errors",
    "stop_reason_mismatch_streams",
    "spliced_streams",
)


def _start_multi_endpoint_mock(
    engine_bin: Path,
    tmpdir: Path,
    case: RoutingCaseSpec,
    *,
    default_ttft_ms: float,
    default_interval_ms: float,
    default_frames: int,
    frames_per_flush: int = 1,
    scope: ResourceScope,
) -> tuple[subprocess.Popen[Any], str, dict[str, str]]:
    """Launch one Go Mock process serving all alias-identified endpoints on distinct loopback ports."""
    addr_file = tmpdir / "mock_ctrl.addr"
    ep_spec_file = tmpdir / "mock_endpoints.json"
    ep_out_file = tmpdir / "mock_bound_endpoints.json"
    # Nimbus models buffer non-streaming Chat requests as upstream streams across all
    # routes (local SGLang and cloud offload targets) via _buffers_for_admission().
    buffered_short = case.strategy == "nimbus"
    ep_spec_file.write_text(
        json.dumps(
            [ep.to_mock_spec(short_stream_single_frame=buffered_short) for ep in case.endpoints],
            indent=2,
        ),
        encoding="utf-8",
    )
    cmd = [
        str(engine_bin),
        "mock",
        "--addr",
        "127.0.0.1:0",
        "--addr-file",
        str(addr_file),
        "--endpoints-file",
        str(ep_spec_file),
        "--endpoints-out",
        str(ep_out_file),
        "--ttft-ms",
        str(default_ttft_ms),
        "--frame-interval-ms",
        str(default_interval_ms),
        "--frames",
        str(default_frames),
        "--frames-per-flush",
        str(frames_per_flush),
        "--expected-model",
        harness.BENCH_UPSTREAM_MODEL,
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=sys.stderr)
    scope.register(f"mock:{case.case_id}", proc)
    try:
        deadline = time.monotonic() + 15.0
        while not (
            addr_file.is_file()
            and addr_file.read_text(encoding="utf-8").strip()
            and ep_out_file.is_file()
            and ep_out_file.read_text(encoding="utf-8").strip()
        ):
            if proc.poll() is not None:
                raise RuntimeError(f"multi-endpoint mock exited early (rc={proc.returncode})")
            if time.monotonic() > deadline:
                raise TimeoutError("timed out waiting for multi-endpoint mock address files")
            time.sleep(0.05)
        ctrl_url = f"http://{addr_file.read_text(encoding='utf-8').strip()}"
        harness._wait_http_ok(f"{ctrl_url}/health", timeout_sec=10.0, proc=proc)
        bound_urls = {
            str(k): str(v) for k, v in json.loads(ep_out_file.read_text(encoding="utf-8")).items()
        }
        for ep_url in bound_urls.values():
            harness._wait_http_ok(f"{ep_url}/health", timeout_sec=10.0, proc=proc)
        return proc, ctrl_url, bound_urls
    except BaseException:
        harness._terminate(proc)
        raise


def _cluster_routing_probes(
    cluster: WorkerCluster,
) -> tuple[dict[str, dict[str, Any] | None], dict[str, str]]:
    """Fetch ``GET /__bench__/routing`` from every live worker without swallowing errors."""
    out: dict[str, dict[str, Any] | None] = {}
    errors: dict[str, str] = {}
    for w in cluster.workers:
        try:
            out[w.worker_id] = harness._http_json(f"{w.url}/__bench__/routing", timeout=10.0)
        except Exception as exc:
            out[w.worker_id] = None
            errors[w.worker_id] = f"{type(exc).__name__}:{exc}"
    return out, errors


def _cluster_routing_reset(cluster: WorkerCluster, *, profile_cpu: bool = False) -> None:
    """Reset in-process routing counters across all workers."""
    suffix = "?profile_cpu=true" if profile_cpu else ""
    for w in cluster.workers:
        harness._http_json(f"{w.url}/__bench__/routing/reset{suffix}", method="POST", timeout=10.0)


def _cluster_trigger_routewise_probes(
    cluster: WorkerCluster, *, model_id: str
) -> dict[str, list[dict[str, Any]]]:
    """Trigger real ``RouteWiseRouter.run_probe_once(idle_only=False)`` on every worker."""
    return {
        w.worker_id: list(
            harness._http_json(
                f"{w.url}/__bench__/routing/probe-once?model={model_id}",
                method="POST",
                timeout=30.0,
            ).get("results")
            or []
        )
        for w in cluster.workers
    }


def _collect_routing_only_evidence(
    cluster: WorkerCluster,
    nimbus_ctrl_url: str | None,
) -> tuple[dict[str, Any], list[str]]:
    """Fetch per-worker ``/__bench__/routing`` snapshots and optional Nimbus simulator evidence."""
    routing_probes, probe_errors = _cluster_routing_probes(cluster)
    nimbus_stats = (
        harness._http_json(f"{nimbus_ctrl_url}/__nimbus__/stats", timeout=5.0)
        if nimbus_ctrl_url is not None
        else None
    )
    nimbus_events = (
        list(
            (harness._http_json(f"{nimbus_ctrl_url}/__nimbus__/events", timeout=5.0) or {}).get(
                "events"
            )
            or []
        )
        if nimbus_ctrl_url is not None
        else None
    )
    err_list = [f"routing_probe_error:{w}({e})" for w, e in probe_errors.items()]
    return (
        {
            "routing_probes": routing_probes,
            "probe_errors": probe_errors,
            "nimbus_stats": nimbus_stats,
            "nimbus_events": nimbus_events,
        },
        err_list,
    )


def _parse_tool_choice_body(raw_resp: str, *, use_stream: bool) -> dict[str, Any]:
    """Parse SSE or JSON response body for forced ``tool_choice`` provenance & usage."""
    saw_done: bool | None = False if use_stream else None
    saw_usage, prompt_tok, comp_tok = False, None, None
    if use_stream:
        parts: list[str] = []
        for line in raw_resp.splitlines():
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if data_str == "[DONE]":
                saw_done = True
            elif data_str:
                chunk = json.loads(data_str)
                if isinstance((u := chunk.get("usage")), dict):
                    saw_usage, prompt_tok, comp_tok = (
                        True,
                        u.get("prompt_tokens"),
                        u.get("completion_tokens"),
                    )
                choices = chunk.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    content = (choices[0].get("delta") or {}).get("content")
                    if isinstance(content, str):
                        parts.append(content)
        text = "".join(parts)
    else:
        body = json.loads(raw_resp)
        if isinstance((u := body.get("usage")), dict):
            saw_usage, prompt_tok, comp_tok = (
                True,
                u.get("prompt_tokens"),
                u.get("completion_tokens"),
            )
        choices = body.get("choices") or []
        text = str(
            choices[0].get("message", {}).get("content", "")
            if choices and isinstance(choices[0], dict)
            else ""
        )

    markers = [(int(m.group(2)), m.group(1) or "") for m in _FRAME_MARKER_RE.finditer(text)]
    distinct_tags = sorted({src for _i, src in markers if src})
    spliced = len(distinct_tags) > 1 or (bool(distinct_tags) and any(not src for _, src in markers))
    winner_source = distinct_tags[0] if len(distinct_tags) == 1 and not spliced else ""
    result = (
        "corrupt"
        if spliced
        else (
            "ok"
            if len(markers) == 1
            and markers[0][0] == 0
            and (not use_stream or (saw_done and saw_usage))
            else "invalid_body"
        )
    )
    return {
        "result": result,
        "frames_seen": len(markers),
        "saw_done": saw_done,
        "saw_usage": saw_usage,
        "usage_prompt": prompt_tok,
        "usage_completion": comp_tok,
        "winner_source": winner_source,
        "source_tags": distinct_tags,
        "spliced": spliced,
    }


def _run_forced_tool_choice_batch(
    *,
    worker_urls: Sequence[str],
    api_keys: Sequence[str],
    model_id: str,
    prefix: str,
    count: int = 12,
) -> list[dict[str, Any]]:
    """Send real HTTP forced ``tool_choice`` chat completions (50/50 JSON & SSE) across workers."""
    tools = [
        {
            "type": "function",
            "function": {
                "name": "bench_lookup",
                "description": "Synthetic routing capability bypass check",
                "parameters": {
                    "type": "object",
                    "properties": {"q": {"type": "string"}},
                    "required": ["q"],
                },
            },
        }
    ]
    tool_choice = {"type": "function", "function": {"name": "bench_lookup"}}
    records: list[dict[str, Any]] = []
    empty_parsed: dict[str, Any] = {
        "result": "transport",
        "frames_seen": None,
        "saw_done": None,
        "saw_usage": False,
        "usage_prompt": None,
        "usage_completion": None,
        "winner_source": "",
        "source_tags": [],
        "spliced": False,
    }
    num_workers = len(worker_urls)
    for idx in range(count):
        w_idx, acc_idx = idx % num_workers, idx % len(api_keys)
        use_stream = (
            ((idx // num_workers) % 2) == 1
            if (num_workers % 2 == 0 and count >= 2 * num_workers)
            else ((idx % 2) == 1)
        )
        bid = f"{prefix}-TB-{idx}"
        payload: dict[str, Any] = {
            "model": model_id,
            "stream": use_stream,
            "messages": [
                {
                    "role": "user",
                    "content": (
                        f"[bench_id:{bid}][plan:short][ttft_ms:10.000]"
                        + ("[frames:1][interval_ms:0.000]" if use_stream else "")
                        + " forced tool choice bypass check"
                    ),
                }
            ],
            "tools": tools,
            "tool_choice": tool_choice,
            **({"stream_options": {"include_usage": True}} if use_stream else {}),
        }
        req = urllib.request.Request(
            f"{worker_urls[w_idx]}/v1/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_keys[acc_idx]}",
                "X-Request-ID": bid,
                "User-Agent": bid,
            },
        )
        t0, status, parsed = time.monotonic(), 0, dict(empty_parsed)
        try:
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                status = int(resp.status)
                parsed = (
                    _parse_tool_choice_body(resp.read().decode("utf-8"), use_stream=use_stream)
                    if status == 200
                    else {**empty_parsed, "result": "http"}
                )
        except urllib.error.HTTPError as exc:
            status, parsed["result"] = int(exc.code), "http"
        except Exception:
            status = 0
        records.append(
            {
                "id": bid,
                "account": acc_idx,
                "worker_index": w_idx,
                "phase": "window",
                "stream": use_stream,
                "status": status,
                "finish_unix_us": int(time.time() * 1_000_000),
                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 3),
                **parsed,
            }
        )
    return records


def _build_tool_bypass_trial_record(
    *,
    case: RoutingCaseSpec,
    trial_id: str,
    repeat_index: int,
    dur_s: float,
    backend_drain_s: float,
    bypass_rows: list[dict[str, Any]],
    short_slo_ms: float,
    account_contention: str,
    audit: dict[str, Any],
    valid_infra: bool,
    infra_reasons: list[str],
) -> dict[str, Any]:
    ok_cnt = sum(1 for r in bypass_rows if r["result"] == "ok")
    goodput_cnt = sum(
        1
        for r in bypass_rows
        if r["result"] == "ok" and float(r.get("elapsed_ms", 0.0)) <= float(short_slo_ms)
    )
    return {
        "schema_version": 1,
        "trial_id": trial_id,
        "repeat_index": repeat_index,
        "scenario": "mixed",
        "key": {
            "streams": 0,
            "target_rps": 0,
            "long_pattern": "none",
            "role": "routing_tool_bypass",
        },
        "window": {
            "configured_sec": dur_s,
            "measured_sec": dur_s,
            "ramp_sec": 0.0,
            "network_drain_sec": 0.0,
            "backend_drain_sec": backend_drain_s,
        },
        "streaming": {"active": False},
        "short": {
            "active": True,
            "scheduled": len(bypass_rows),
            "sent": len(bypass_rows),
            "ok": ok_cnt,
            "complete_rps": round(ok_cnt / dur_s, 4),
            "goodput": round(goodput_cnt / dur_s, 4),
            "slo_ms": short_slo_ms,
            "e2e_ms": {"n": ok_cnt},
        },
        "mixed": {"role": "routing_tool_bypass", "account_contention": account_contention},
        "audit": audit,
        "verdict": {
            "valid": valid_infra,
            "delivery_pass": ok_cnt == len(bypass_rows) and valid_infra,
            "accounted": audit.get("accounted"),
            "target_pass": None,
            "reasons": list(infra_reasons),
        },
    }


def _run_single_routing_case(
    *,
    case: RoutingCaseSpec,
    spec: RunSpec,
    allocation: CpuAllocation,
    engine_bin: Path,
    active_db: DatabaseHandle,
    run_tag: str,
    case_index: int,
    streams_c: int,
    short_r: int,
    repeat_index: int = 1,
    multi_point: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """Execute one ``RoutingCaseSpec`` end-to-end against real gateway workers and DB."""
    exp, dep, traf, data, obs = (
        spec.experiment,
        spec.deployment,
        spec.traffic,
        spec.data,
        spec.observability,
    )
    mx = traf.mixed
    assert mx is not None

    api_key_secret, jwt_secret = secrets.token_hex(24), secrets.token_hex(24)
    effective_probe = obs.request_probe or "detail"
    gw_ns = argparse.Namespace(
        store_full_content=data.store_full_content,
        loop=dep.loop,
        http=dep.http,
        disable_gc=dep.disable_gc,
        request_probe=effective_probe,
        request_pool=dep.request_pool,
        routing_probe=True,
    )
    roles = allocation.active_roles

    with tempfile.TemporaryDirectory(prefix="hi-rt-") as tmp_str, ResourceScope() as scope:
        tmpdir = Path(tmp_str)
        mock_proc, mock_ctrl_url, bound_ep_urls = _start_multi_endpoint_mock(
            engine_bin,
            tmpdir,
            case,
            default_ttft_ms=mx.long_ttft_ms,
            default_interval_ms=mx.long_frame_interval_ms,
            default_frames=mx.long_frames,
            frames_per_flush=spec.routing.frames_per_flush,
            scope=scope,
        )
        apply_cpu_affinity(mock_proc.pid, roles.get("mock", ()), shared=allocation.shared)

        nimbus_sock: Path | None = None
        nimbus_ctrl_url: str | None = None
        if case.strategy == "nimbus":
            nimbus_proc, nimbus_sock, nimbus_ctrl_url = start_nimbus_simulator(
                tmpdir=tmpdir,
                mode=case.nimbus_mode or "admit_all",
                decline_reason="declined_at_arrival",
                decline_every=2,
                scope=scope,
            )
            apply_cpu_affinity(nimbus_proc.pid, roles.get("nimbus", ()), shared=allocation.shared)

        seeded_catalog = build_routing_catalog(
            case,
            endpoint_urls=bound_ep_urls,
            model_id=harness.BENCH_MODEL_ID,
            nimbus_socket_path=nimbus_sock,
        )
        keys_file = tmpdir / "keys.txt"
        asyncio.run(
            seed_routing_database(
                db_name=active_db.db_name,
                seeded_catalog=seeded_catalog,
                num_accounts=data.accounts,
                api_key_secret=api_key_secret,
                jwt_secret=jwt_secret,
                keys_path=keys_file,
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
        long_key_cnt = sum(
            1 for ln in long_keys_path.read_text(encoding="utf-8").splitlines() if ln.strip()
        )
        short_key_cnt = sum(
            1 for ln in short_keys_path.read_text(encoding="utf-8").splitlines() if ln.strip()
        )
        contention_meta = verify_account_contention_owners(
            owners,
            list(range(long_acc_base, long_acc_base + long_key_cnt)),
            list(range(short_acc_base, short_acc_base + short_key_cnt)),
            mx.account_contention,
        )
        long_ep_contracts = seeded_catalog.build_endpoint_contracts(
            frames=mx.long_frames,
            store_full_content=data.store_full_content,
            prompt_bytes=mx.long_prompt_bytes,
            frame_interval_ms=mx.long_frame_interval_ms,
            protocol=traf.protocol,
            padding_style="streaming",
        )
        short_ep_contracts = seeded_catalog.build_endpoint_contracts(
            frames=mx.short_frames,
            store_full_content=data.store_full_content,
            prompt_bytes=mx.short_prompt_bytes,
            frame_interval_ms=mx.short_frame_interval_ms,
            protocol=traf.protocol,
            padding_style="throughput",
        )

        cluster = WorkerCluster.start(
            tmpdir=tmpdir,
            db_name=active_db.db_name,
            api_key_secret=api_key_secret,
            jwt_secret=jwt_secret,
            gw_args=gw_ns,
            worker_count=dep.workers,
            gw_cpus=roles.get("gateway", ()),
            shared_cpus=allocation.shared,
            expected_accounting_mode=data.accounting_mode,
            config_version=spec.routing.config_version,
            scope=scope,
            db_host=active_db.host,
            db_port=active_db.port,
            db_user=active_db.user,
            db_password=active_db.password,
        )
        pre_window_probe_results = (
            _cluster_trigger_routewise_probes(cluster, model_id=harness.BENCH_MODEL_ID)
            if case.trigger_active_probe
            else None
        )
        idle_rss_by_worker = cluster.sample_idle_rss_all()
        valid_idles = [v for v in idle_rss_by_worker.values() if isinstance(v, (int, float))]
        warmup_idle_rss_mb = (
            round(sum(valid_idles), 2) if len(valid_idles) == len(cluster.workers) else None
        )

        trial_prefix = f"rt{run_tag}c{case_index}r{repeat_index}"
        trial_id = (
            f"{case.case_id}-c{streams_c}-rps{short_r}-r{repeat_index}-w{dep.workers}"
            if multi_point
            else f"{case.case_id}-w{dep.workers}"
        )
        expected_ep_ids = {
            eid: seeded_catalog.alias_to_deployment_type[alias]
            for eid, alias in seeded_catalog.endpoint_id_to_alias.items()
        }
        worker_ids = [w.worker_id for w in cluster.workers]

        before_counters, last_log_id = asyncio.run(_snapshot_pre_trial_async(active_db))
        t_begin_pre = time.time()
        cluster.begin_all(expected_accounting_mode=data.accounting_mode)
        _cluster_routing_reset(cluster, profile_cpu=spec.routing.profile_cpu)
        if nimbus_ctrl_url is not None:
            harness._http_json(f"{nimbus_ctrl_url}/__nimbus__/reset", method="POST", timeout=5.0)
        begin_unix_s = (t_begin_pre + time.time()) / 2.0

        # 1. Execute traffic, drain, reconcile, and build base trial record.
        bypass_rows: list[dict[str, Any]] | None = None
        if case.run_tool_bypass_probes:
            harness._http_json(f"{mock_ctrl_url}/__mock__/reset", method="POST", timeout=5.0)
            t0 = time.monotonic()
            bypass_rows = _run_forced_tool_choice_batch(
                worker_urls=cluster.urls,
                api_keys=all_keys,
                model_id=harness.BENCH_MODEL_ID,
                prefix=trial_prefix,
                count=max(8, dep.workers * 6),
            )
            dur_s = round(max(0.01, time.monotonic() - t0), 4)
            progs, mock_stats, post_tels, backend_drain_s, drain_timed_out, drain_errs = (
                _wait_cluster_drain(
                    cluster,
                    mock_ctrl_url,
                    expected_accounting_mode=data.accounting_mode,
                    expected_config_version=spec.routing.config_version,
                    timeout_sec=30.0,
                )
            )
            mock_ev_resp = harness._http_json(
                f"{mock_ctrl_url}/__mock__/events?after=0", timeout=10.0
            )
            mock_events = list(mock_ev_resp.get("events") or [])
            rt_ev, probe_err_strs = _collect_routing_only_evidence(cluster, nimbus_ctrl_url)
            samples_by_w, sample_errs, _ = cluster.samples_all()
            merged_samples, probe_val_errs = merge_worker_probe_samples(
                samples_by_w,
                expected_workers=cluster.expected_roster(),
                expected_accounting_mode=data.accounting_mode,
                window_ms=dur_s * 1000.0,
            )
            after_counters, logs, reservations_after = asyncio.run(
                _snapshot_post_trial_async(active_db, last_log_id, include_routing_cols=True)
            )
            stage_errs = [
                *drain_errs,
                *probe_err_strs,
                *(f"worker_samples_error:{w}({e})" for w, e in sample_errs.items()),
                *probe_val_errs,
            ]
            drain_state = build_cluster_drain_state(
                expected_worker_ids=worker_ids,
                window_telemetry_by_worker=post_tels,
                post_drain_telemetry_by_worker=post_tels,
                progress_by_worker=progs,
                mock_stats=mock_stats,
                reservations_after=reservations_after,
                backend_drain_timed_out=drain_timed_out,
                mock_dropped_timings=0,
                mock_dropped_events=int(mock_ev_resp.get("dropped_events") or 0),
                mock_total_requests=int(
                    mock_stats.get("business_requests", mock_stats.get("total_requests", 0))
                ),
            )
            audit = reconcile_trial(
                requests=bypass_rows,
                logs=logs,
                samples=merged_samples,
                owners=owners,
                before_counters=before_counters,
                after_counters=after_counters,
                contract=UsageContract.standard_synthetic(
                    frames=0,
                    price_per_million=case.endpoints[0].price_per_million,
                    store_full_content=data.store_full_content,
                    prompt_bytes=64,
                    padding_style="throughput",
                ),
                endpoint_contracts=short_ep_contracts,
                alias_to_endpoint_id=seeded_catalog.alias_to_endpoint_id,
                allow_hedge_winner=False,
                request_probe=effective_probe,
                upstream=mock_events,
                drain_state=drain_state,
                require_drain_evidence=True,
                require_upstream_evidence=True,
                require_probe_evidence=True,
            )
            trial_rec = _build_tool_bypass_trial_record(
                case=case,
                trial_id=trial_id,
                repeat_index=repeat_index,
                dur_s=dur_s,
                backend_drain_s=backend_drain_s,
                bypass_rows=bypass_rows,
                short_slo_ms=mx.short_slo_ms,
                account_contention=mx.account_contention,
                audit=audit,
                valid_infra=not drain_timed_out and not stage_errs,
                infra_reasons=list(dict.fromkeys(stage_errs)),
            )
            t_rows: list[dict[str, Any]] = []
            client_records: list[dict[str, Any]] = bypass_rows
            routed_override: int | None = len(bypass_rows)
            frame_integrity_errs = 0
            win_bounds = None
            post_probe_res = None
            trial_ctx = {
                "trial_id": trial_id,
                "streams": 0,
                "target_rps": 0,
                "repeat_index": repeat_index,
            }
        else:
            cycle = execute_mixed_trial_cycle(
                spec=spec,
                allocation=allocation,
                engine_bin=engine_bin,
                cluster=cluster,
                mock_url=mock_ctrl_url,
                active_db=active_db,
                tmpdir=tmpdir,
                trial_id=trial_id,
                trial_prefix=trial_prefix,
                repeat_index=repeat_index,
                role=f"routing:{case.case_id}",
                long_keys_path=long_keys_path,
                short_keys_path=short_keys_path,
                long_acc_base=long_acc_base,
                short_acc_base=short_acc_base,
                owners=owners,
                long_contract=next(iter(long_ep_contracts.values())),
                short_contract=next(iter(short_ep_contracts.values())),
                warmup_idle_rss_mb=warmup_idle_rss_mb,
                idle_rss_by_worker=idle_rss_by_worker,
                streams=streams_c,
                short_rate=short_r,
                long_pattern=mx.long_pattern,
                duration_sec=exp.duration_sec,
                effective_probe=effective_probe,
                begin_unix_s=begin_unix_s,
                before_counters=before_counters,
                last_log_id=last_log_id,
                drain_timeout_sec=exp.drain_timeout_sec if exp.drain_timeout_sec > 0 else 20.0,
                allow_short_upstream_stream=(case.strategy == "nimbus"),
                long_endpoint_contracts=long_ep_contracts,
                short_endpoint_contracts=short_ep_contracts,
                alias_to_endpoint_id=seeded_catalog.alias_to_endpoint_id,
                allow_hedge_winner=case.expect_hedge,
                require_response_plans=(
                    case.profile == "equalized"
                    and not case.allow_diff_endpoint_ttft
                    and case.strategy != "nimbus"
                ),
                include_routing_cols=True,
                use_mock_business_total=True,
                on_after_engine=(
                    (
                        lambda: _cluster_trigger_routewise_probes(
                            cluster, model_id=harness.BENCH_MODEL_ID
                        )
                    )
                    if case.trigger_active_probe
                    else None
                ),
                on_after_drain=lambda: _collect_routing_only_evidence(cluster, nimbus_ctrl_url),
            )
            trial_rec = cycle["trial_rec"]
            t_rows = cycle["timeline_rows"]
            rt_ev = cycle["after_drain_result"]
            audit = cycle["audit"]
            logs = cycle["logs"]
            mock_events = cycle["mock_events"]
            mock_stats = cycle["mock_stats"]
            client_records = [*(cycle["long_rows"] or ()), *(cycle["short_rows"] or ())]
            routed_override = None
            long_int = (cycle["go_rep"].get("long") or {}).get("integrity") or {}
            frame_integrity_errs = sum(int(long_int.get(k, 0) or 0) for k in _INTEGRITY_ERROR_KEYS)
            ws_us, we_us = cycle["win_start_us"], cycle["win_end_us"]
            win_bounds = (
                (int(ws_us), int(we_us))
                if isinstance(ws_us, int) and isinstance(we_us, int)
                else None
            )
            post_probe_res = cycle["after_engine_result"]
            trial_ctx = {
                "trial_id": trial_id,
                "streams": streams_c,
                "target_rps": short_r,
                "repeat_index": repeat_index,
            }

        # 2. Unified evidence-only routing evaluation & fail-closed verdict.
        routing_eval = evaluate_routing_case(
            case=case,
            model_id=harness.BENCH_MODEL_ID,
            endpoint_id_to_alias=seeded_catalog.endpoint_id_to_alias,
            alias_to_deployment_type=seeded_catalog.alias_to_deployment_type,
            expected_worker_ids=worker_ids,
            expected_workers=cluster.expected_roster(),
            expected_endpoint_ids=expected_ep_ids,
            routing_probes_by_worker=rt_ev["routing_probes"],
            probe_fetch_errors=rt_ev["probe_errors"],
            mock_events=mock_events,
            mock_stats=mock_stats,
            logs=logs,
            client_records=client_records,
            routed_logical_requests=routed_override,
            audit=audit,
            frame_integrity_errors=frame_integrity_errs,
            nimbus_stats=rt_ev["nimbus_stats"],
            nimbus_events=rt_ev["nimbus_events"],
            bypass_results=bypass_rows,
            window_bounds_unix_us=win_bounds,
            pre_window_probe_results=pre_window_probe_results,
            post_window_probe_results=post_probe_res,
            trial_context=trial_ctx,
            frames_per_flush=spec.routing.frames_per_flush,
            profile_cpu=spec.routing.profile_cpu,
        )

        trial_rec["key"]["case_id"] = case.case_id
        trial_rec["key"]["strategy"] = case.strategy
        trial_rec["mixed"]["account_contention_verified"] = contention_meta
        trial_rec["routing"] = routing_eval
        trial_rec["verdict"]["routing_verified"] = routing_eval["verified"]
        if routing_eval["verified"] is not True:
            trial_rec["verdict"]["delivery_pass"] = False
            extra = (
                routing_eval["failures"]
                if routing_eval["verified"] is False
                else routing_eval["missing_evidence"]
            )
            trial_rec["verdict"]["reasons"] = list(
                dict.fromkeys([*trial_rec["verdict"]["reasons"], *extra])
            )
        return trial_rec, t_rows, dict(cluster.workers[0].runtime)


def render_routing_summary_markdown(
    *,
    workers: int,
    routing_summary: dict[str, Any],
    trials: Sequence[dict[str, Any]],
) -> str:
    """Render a Section 7 routing evaluation Markdown summary section."""

    def _amp(v: Any) -> str:
        return f"{v:.3f}x" if isinstance(v, (int, float)) else "—"

    lines = [
        f"## Routing Evaluation Summary (W={workers})",
        "",
        f"- **Suite verified**: `{routing_summary.get('suite_verified')}` "
        f"({routing_summary.get('verified_cases')}/{routing_summary.get('total_cases')} verified, "
        f"{routing_summary.get('failed_cases')} failed, "
        f"{routing_summary.get('missing_evidence_cases')} missing evidence)",
        "",
        "| Case | C / R / Rep | Strategy | Actual Router(s) | Cands | Local / Cloud Hits | Probes | Amp | Accounted | Verified | Notes / Issues |",
        "|---|---|---|---|---:|---|---:|---:|---|---|---|",
    ]
    for t in trials:
        rt, key_obj = t.get("routing") or {}, t.get("key") or {}
        tr, wl = rt.get("traffic") or {}, rt.get("workload") or {}
        dom = tr.get("domain_hits") or {}
        c_v = wl.get("streams") if wl.get("streams") is not None else key_obj.get("streams", 0)
        r_v = (
            wl.get("target_rps")
            if wl.get("target_rps") is not None
            else key_obj.get("target_rps", 0)
        )
        rep_v = wl.get("repeat_index", t.get("repeat_index", 1))
        cls_str = (
            ",".join(
                sorted({str(c) for c in (rt.get("actual_router_classes_by_worker") or {}).values()})
            )
            or "—"
        )
        issues = [*list(rt.get("failures") or ()), *list(rt.get("missing_evidence") or ())]
        lines.append(
            f"| `{rt.get('case_id', t.get('trial_id'))}` | `C={c_v},R={r_v},r{rep_v}` "
            f"| `{rt.get('strategy', '')}` | `{cls_str}` | {rt.get('expected_candidate_count', '')} "
            f"| {dom.get('self_hosted', 0)} / {dom.get('provider_api', 0)} "
            f"| {tr.get('probe_upstream_attempts', 0)} | {_amp(tr.get('upstream_amplification'))} "
            f"| `{rt.get('accounted')}` | `{rt.get('verified')}` | {'; '.join(issues[:3]) if issues else 'ok'} |"
        )

    if eq_rows := (routing_summary.get("equalized_overhead") or []):
        eq_names = ", ".join(f"`{eq['case_id']}`" for eq in eq_rows)
        lines.extend(
            [
                "",
                f"- **Equalized overhead cases**: {eq_names} (details in `routing_summary.json`).",
            ]
        )

    if paired := (routing_summary.get("paired_comparisons") or []):
        lines.extend(
            [
                "",
                "### Paired Fixed vs Composable Hybrid Comparisons",
                "",
                "| Comparison | C / R / Rep | Base Router | Candidate Router | Base Amp | Cand Amp | Verified |",
                "|---|---|---|---|---:|---:|---|",
                *(
                    f"| {p['label']} | `C={p.get('streams')},R={p.get('target_rps')},r{p.get('repeat_index', 1)}` "
                    f"| `{p['base_router_classes']}` | `{p['candidate_router_classes']}` "
                    f"| {p['base_amplification']} | {p['candidate_amplification']} "
                    f"| `{p['base_verified']}` / `{p['candidate_verified']}` |"
                    for p in paired
                ),
            ]
        )

    lines.extend(
        [
            "",
            "> **Methodology notes**: RouteWise active probes (`is_probe=true`) are excluded from "
            "business request counts and upstream amplification. HybridRouter vs FixedRouter "
            "behavioral differences remain open and benchmark data does not authorize default changes. "
            "Nimbus UDS simulator uses a synthetic tokenizer (`tokenizer_capacity_valid=false`).",
            "",
        ]
    )
    return "\n".join(lines)


def run_from_spec(
    spec: RunSpec,
    allocation: CpuAllocation,
    *,
    db_handle: DatabaseHandle | None = None,
) -> dict[str, Any]:
    """Execute routing benchmark cases for one worker count and write versioned report bundle."""
    dep, data, obs = spec.deployment, spec.data, spec.observability
    if obs.output_dir is None:
        raise ConfigError("routing run_from_spec requires observability.output_dir")

    nofile = harness.raise_nofile_limit(dep.nofile_target)
    cases = resolve_cases_for_spec(spec)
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

    with tempfile.TemporaryDirectory(prefix="hi-rt-engine-") as eng_tmp:
        engine_info = resolve_go_engine(
            Path(eng_tmp),
            engine_bin=dep.engine_bin,
            allow_stale=dep.allow_stale_engine,
        )
        with _db_context() as active_db:
            run_tag = secrets.token_hex(3)
            trials: list[dict[str, Any]] = []
            timelines: dict[str, list[dict[str, Any]]] = {}
            runtime_meta: dict[str, Any] = {}
            mx = spec.traffic.mixed
            assert mx is not None
            multi_point = len(mx.streams) > 1 or len(mx.rates) > 1 or spec.experiment.repeats > 1
            run_plan = routing_trials(spec, cases)
            for idx, (case, s_val, r_val, rep) in enumerate(run_plan):
                print(
                    f"[routing] running case {idx + 1}/{len(run_plan)}: {case.case_id} "
                    f"(strategy={case.strategy}, C={s_val}, R={r_val}, rep={rep}, W={dep.workers})",
                    file=sys.stderr,
                )
                trial_rec, t_rows, runtime_meta = _run_single_routing_case(
                    case=case,
                    spec=spec,
                    allocation=allocation,
                    engine_bin=engine_info.binary_path,
                    active_db=active_db,
                    run_tag=run_tag,
                    case_index=idx,
                    streams_c=s_val,
                    short_r=r_val,
                    repeat_index=rep,
                    multi_point=multi_point,
                )
                trials.append(trial_rec)
                timelines[str(trial_rec["trial_id"])] = t_rows

            routing_summary = summarize_routing_suite(
                [t["routing"] for t in trials if isinstance(t.get("routing"), dict)]
            )
            manifest = build_manifest(
                spec=spec,
                allocation=allocation,
                engine=engine_info,
                database=active_db,
                runtime=runtime_meta,
                rlimit_nofile=nofile,
            )
            manifest["routing_cases"] = [c.to_summary_dict() for c in cases]
            manifest["routing_summary"] = routing_summary

            bundle = write_run_bundle(obs.output_dir, manifest, trials, timelines=timelines)
            _atomic_write_json(obs.output_dir / "routing_summary.json", routing_summary)
            summary_path = obs.output_dir / "summary.md"
            existing_md = summary_path.read_text(encoding="utf-8") if summary_path.is_file() else ""
            _atomic_write_text(
                summary_path,
                existing_md
                + "\n"
                + render_routing_summary_markdown(
                    workers=dep.workers, routing_summary=routing_summary, trials=trials
                ),
            )
            return {**bundle, "routing_summary": routing_summary}
