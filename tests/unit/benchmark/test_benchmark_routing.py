"""Unit, real-loopback router/UDS/Go-mock, and counterexample tests for PR 6 routing benchmarks."""

from __future__ import annotations

import asyncio
import contextlib
import json
import shlex
import shutil
import subprocess
import tempfile
import threading
import urllib.request
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from benchmark.cli import main as bench_cli_main, parse_args_to_run_spec, parse_args_to_run_specs
from benchmark.common.cluster import EngineInfo, ResourceScope
from benchmark.common.config import (
    ConfigError,
    CpuPlan,
    DataSpec,
    DeploymentSpec,
    ExperimentSpec,
    MixedSpec,
    RoutingSpec,
    RunSpec,
    TrafficSpec,
    build_execution_plan,
    is_routing_run,
    validate_run_spec,
)
from benchmark.common.gateway_runner import _BenchTelemetry, resolve_stream_codec_runtime
from benchmark.common.harness import BENCH_MODEL_ID
from benchmark.common.reconcile import UsageContract, reconcile_mixed_trial, reconcile_trial
from benchmark.common.report import (
    _aggregate_run_verdict,
    build_manifest,
    build_mixed_trial_record,
    build_reproduce_command,
    render_summary_markdown,
    write_run_bundle,
)
from benchmark.compare import _diff_paired_ttft, compare_runs
from benchmark.routing.assertions import evaluate_routing_case, summarize_routing_suite
from benchmark.routing.catalog import build_routing_catalog
from benchmark.routing.nimbus_sim import (
    TOKENIZER_MODE,
    NimbusLeaseSimulator,
    _stable_request_ordinal,
    start_nimbus_simulator,
)
from benchmark.routing.probe import install_routing_probe, uninstall_routing_probe
from benchmark.routing.run import _start_multi_endpoint_mock, render_routing_summary_markdown
from benchmark.routing.specs import (
    build_fixed_paired_case,
    build_hybrid_paired_case,
    build_nimbus_case,
    build_routewise_case,
    build_routing_smoke_cases,
)
from tests.fixtures.go_engine import go_engine

if TYPE_CHECKING:
    from collections.abc import Iterator

DAY = "2026-12-27"


@pytest.fixture(autouse=True)
def _isolate_routing_probe_wrappers() -> Iterator[None]:
    """Always restore global router class wrappers after every test."""
    try:
        yield
    finally:
        uninstall_routing_probe()


def _http_json(url: str, *, method: str = "GET", body: dict[str, Any] | None = None) -> Any:
    raw = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if raw is not None else {}
    req = urllib.request.Request(url, data=raw, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=10.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


@contextlib.contextmanager
def _compiled_engine(tmp_path: Path) -> Iterator[Path]:
    if shutil.which("go") is None:
        pytest.skip("go toolchain unavailable")
    yield go_engine()


def _fake_engine_info() -> EngineInfo:
    return EngineInfo(
        mode="source",
        binary_path=Path("/tmp/fake/gateway_bench_engine"),
        binary_sha256="a" * 64,
        build_version="abc1234+bbbbbbbbbbbb",
        built_source_sha256="b" * 64,
        built_git_commit="abc1234",
        current_source_sha256="b" * 64,
        current_git_commit="abc1234",
        source_matches=True,
        go_version="go1.25.4",
        goos="linux",
        goarch="amd64",
    )


def _clean_drain_state(*, mock_total_requests: int) -> dict[str, Any]:
    return {
        "reservations_after": 0,
        "progress_reserved": 0,
        "ledgers": [{"confirmed": True, "finished": True}],
        "log_queue": {
            "qsize": 0,
            "dropped_window": 0,
            "failed_window": 0,
            "post_drain_dropped_window": 0,
            "post_drain_failed_window": 0,
        },
        "mock_active_streams": 0,
        "mock_total_requests": mock_total_requests,
        "upstream_http_acquired": 0,
        "request_pool_in_use": 0,
        "logs_finished": True,
        "backend_drain_timed_out": False,
        "mock_dropped_timings": 0,
        "mock_dropped_events": 0,
    }


def _endpoints_payload(
    ep_map: dict[str, str],
    dom_map: dict[str, str],
    *,
    weights: dict[str, float] | None = None,
) -> list[dict[str, Any]]:
    return [
        {
            "endpoint_id": eid,
            "deployment_type": dom_map[al],
            **(
                {}
                if weights is not None and al not in weights
                else {"weight": float(weights[al]) if weights is not None else 1.0}
            ),
        }
        for eid, al in sorted(ep_map.items())
    ]


def _worker_probe(
    wid: str,
    pid: int,
    router_cls: str,
    ep_map: dict[str, str],
    dom_map: dict[str, str],
    *,
    counters: dict[str, Any] | None = None,
    extra_model: dict[str, Any] | None = None,
    weights: dict[str, float] | None = None,
    leases: int = 0,
    generation: int = 1,
) -> dict[str, Any]:
    model_doc: dict[str, Any] = {
        "actual_router_class": router_cls,
        "active_bundle_leases": leases,
        "endpoint_count": len(ep_map),
        "endpoints": _endpoints_payload(ep_map, dom_map, weights=weights),
        **(extra_model or {}),
    }
    return {
        "worker_id": wid,
        "pid": pid,
        "generation": generation,
        "live_routing_table_present": True,
        "models": {BENCH_MODEL_ID: model_doc},
        "counters": counters or {},
    }


def _mock_ev(
    bid: str,
    alias: str,
    *,
    seq: int = 1,
    status: int = 200,
    outcome: str = "ok",
    is_probe: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "bench_id": bid,
        "endpoint_alias": alias,
        "status": status,
        "outcome": outcome,
    }
    if is_probe:
        ev["is_probe"] = True
    else:
        ev["attempt_seq"] = seq
    ev.update(extra)
    return ev


def _probe_rows(ep_ids: list[str]) -> list[dict[str, Any]]:
    return [
        {"model_id": BENCH_MODEL_ID, "endpoint_id": e, "ok": True, "ttft_ms": 10.0} for e in ep_ids
    ]


def _clean_w2_hedge_inputs() -> dict[str, Any]:
    """Build a valid W2 RouteWise 2-leg hedge baseline with full worker/probe attribution."""
    case = build_routewise_case("differentiated", candidate_count=2, hedge=True)
    ep_map = {"m:0": "rw-primary-slow", "m:1": "rw-backup-fast"}
    dom_map = {"rw-primary-slow": "self_hosted", "rw-backup-fast": "provider_api"}

    def _rw_w(wid: str, pid: int) -> dict[str, Any]:
        return _worker_probe(
            wid,
            pid,
            "RouteWiseRouter",
            ep_map,
            dom_map,
            extra_model={
                "routewise": {
                    "candidate_count": 2,
                    "candidate_endpoints": sorted(ep_map),
                    "latency_hedge_mode": "probability_target",
                    "active_concurrency_slots": 0,
                }
            },
            counters={
                "routewise": {
                    "solves": 1,
                    "commits": 2,
                    "terminal_releases": 2,
                    "active_reservations": 0,
                    "unmatched_releases": 0,
                    "hedge_dispatches": 1,
                    "hedge_triggered": 1,
                    "hedge_backup_won": 1,
                    "probe_attempts": 2,
                    "probe_ok": 2,
                    "probe_ok_by_endpoint": {"m:0": 1, "m:1": 1},
                }
            },
        )

    return {
        "case": case,
        "model_id": BENCH_MODEL_ID,
        "endpoint_id_to_alias": ep_map,
        "alias_to_deployment_type": dom_map,
        "expected_worker_ids": ["w0", "w1"],
        "routing_probes_by_worker": {"w0": _rw_w("w0", 1001), "w1": _rw_w("w1", 1002)},
        "mock_events": [
            _mock_ev("", "rw-primary-slow", is_probe=True),
            _mock_ev("", "rw-primary-slow", is_probe=True),
            _mock_ev("", "rw-backup-fast", is_probe=True),
            _mock_ev("", "rw-backup-fast", is_probe=True),
            _mock_ev(
                "h1",
                "rw-primary-slow",
                seq=1,
                status=499,
                outcome="cancelled",
                received_unix_us=100_000,
                first_content_us=-1,
                end_us=60_000,
            ),
            _mock_ev(
                "h1",
                "rw-backup-fast",
                seq=2,
                received_unix_us=120_000,
                first_content_us=5_000,
                end_us=15_000,
            ),
            _mock_ev(
                "h2",
                "rw-primary-slow",
                seq=1,
                status=499,
                outcome="cancelled",
                received_unix_us=200_000,
                first_content_us=-1,
                end_us=60_000,
            ),
            _mock_ev(
                "h2",
                "rw-backup-fast",
                seq=2,
                received_unix_us=220_000,
                first_content_us=5_000,
                end_us=15_000,
            ),
        ],
        "mock_stats": {"active_streams": 0, "in_flight": 0},
        "logs": [
            {
                "client": bid,
                "endpoint_id": "m:1",
                "routewise_meta": {
                    "hedge_triggered": True,
                    "primary_provider": "m:0",
                    "backup_provider": "m:1",
                    "hedge_winner": "backup",
                },
            }
            for bid in ("h1", "h2")
        ],
        "client_records": [
            {
                "id": "h1",
                "worker_index": 0,
                "status": 200,
                "result": "ok",
                "winner_source": "rw-backup-fast",
                "source_tags": ["rw-backup-fast"],
            },
            {
                "ID": "h2",
                "WorkerIndex": 1,
                "Status": 200,
                "Result": "ok",
                "WinnerSource": "rw-backup-fast",
                "SourceTags": ["rw-backup-fast"],
            },
        ],
        "pre_window_probe_results": {
            "w0": _probe_rows(["m:0", "m:1"]),
            "w1": _probe_rows(["m:0", "m:1"]),
        },
        "post_window_probe_results": {
            "w0": _probe_rows(["m:0", "m:1"]),
            "w1": _probe_rows(["m:0", "m:1"]),
        },
        "routed_logical_requests": 2,
        "audit": {"accounted": True, "issues": {}, "missing_evidence": []},
    }


def _clean_nimbus_admit_inputs() -> dict[str, Any]:
    """Build a valid W1 Nimbus admit_all baseline with 2 requests."""
    case = build_nimbus_case("differentiated", mode="admit_all")
    ep_map = {"m:0": "nimbus-local-sglang", "m:1": "nimbus-cloud-0", "m:2": "nimbus-cloud-1"}
    dom_map = {
        "nimbus-local-sglang": "self_hosted",
        "nimbus-cloud-0": "provider_api",
        "nimbus-cloud-1": "provider_api",
    }
    return {
        "case": case,
        "model_id": BENCH_MODEL_ID,
        "endpoint_id_to_alias": ep_map,
        "alias_to_deployment_type": dom_map,
        "expected_worker_ids": ["w0"],
        "routing_probes_by_worker": {
            "w0": _worker_probe(
                "w0",
                1101,
                "NimbusRouter",
                ep_map,
                dom_map,
                counters={"nimbus": {"plans": 2}},
                extra_model={
                    "nimbus": {
                        "local_scope": ["m:0"],
                        "cloud_scope": ["m:1", "m:2"],
                        "route_problems": [],
                    }
                },
            )
        },
        "mock_events": [
            {
                "bench_id": "n1",
                "endpoint_alias": "nimbus-local-sglang",
                "attempt_seq": 1,
                "status": 200,
                "outcome": "ok",
                "rid_present": True,
                "rid": "sim-rid-1",
            },
            {
                "bench_id": "n2",
                "endpoint_alias": "nimbus-local-sglang",
                "attempt_seq": 1,
                "status": 200,
                "outcome": "ok",
                "rid_present": True,
                "rid": "sim-rid-2",
            },
        ],
        "mock_stats": {"active_streams": 0, "in_flight": 0},
        "logs": [],
        "client_records": [
            {"id": "n1", "status": 200, "result": "ok", "winner_source": "nimbus-local-sglang"},
            {"id": "n2", "status": 200, "result": "ok", "winner_source": "nimbus-local-sglang"},
        ],
        "routed_logical_requests": 2,
        "audit": {"accounted": True, "issues": {}, "missing_evidence": []},
        "nimbus_stats": {
            "acquires_total": 2,
            "admitted_total": 2,
            "declined_total": 0,
            "completed_total": 2,
            "released_total": 0,
            "active_leases": 0,
            "disconnected_leaked_leases": 0,
            "dropped_events": 0,
        },
        "nimbus_events": [
            {
                "bench_id": "n1",
                "admitted": True,
                "lease_id": "l-1",
                "rid": "sim-rid-1",
                "completed": True,
                "released": False,
                "aborted": False,
            },
            {
                "bench_id": "n2",
                "admitted": True,
                "lease_id": "l-2",
                "rid": "sim-rid-2",
                "completed": True,
                "released": False,
                "aborted": False,
            },
        ],
    }


def _reconcile_single(
    *,
    upstream: list[dict[str, Any]],
    amount: int,
    endpoint_id: str | None = "m:0",
    winner_source: str = "ep-0",
    spliced: bool = False,
    allow_hedge_winner: bool = False,
    endpoint_contracts: dict[str, UsageContract] | None = None,
    alias_to_endpoint_id: dict[str, str] | None = None,
    price_per_million: str = "1",
    ledger_amount: int | None = None,
) -> dict[str, Any]:
    """Run ``reconcile_trial`` on a minimal single-request synthetic fixture."""
    charged = amount if ledger_amount is None else ledger_amount
    c0 = UsageContract.standard_synthetic(frames=0, price_per_million=price_per_million)
    return reconcile_trial(
        requests=[
            {
                "id": "r1",
                "account": 0,
                "result": "ok",
                "status": 200,
                "finish_unix_us": 1000,
                "saw_usage": True,
                "usage_prompt": 16,
                "usage_completion": 1,
                "winner_source": winner_source,
                "source_tags": [winner_source] if winner_source else [],
                "spliced": spliced,
            }
        ],
        logs=[
            {
                "request_id": "srv-r1",
                "user_id": "u0",
                "kid": "1",
                "project_id": "p0",
                "client": "r1",
                "endpoint_id": endpoint_id,
                "status_code": 200,
                "amount": amount,
                "prompt_tokens": 16,
                "completion_tokens": 1,
                "estimated": False,
                "has_content": False,
                "logged_day": DAY,
            }
        ],
        samples={
            "detail_enabled": True,
            "writes": {"srv-r1": 1100},
            "request_id_map": {"r1": ["srv-r1"]},
            "charges": {
                "r1": [
                    {
                        "user_id": "u0",
                        "api_key_id": 1,
                        "project_id": "p0",
                        "day": DAY,
                        "amount": charged,
                        "request_id": "srv-r1",
                    }
                ]
            },
            "busy": [],
            "cancelled": {},
        },
        owners=[("u0", 1, "p0")],
        before_counters={},
        after_counters={
            ("user", "u0", DAY): (1, charged),
            ("key", "1", DAY): (1, charged),
            ("scope", "p0", f"d:{DAY}"): (1, charged),
            ("scope", "p0", f"m:{DAY[:7]}"): (1, charged),
        },
        contract=c0,
        endpoint_contracts=endpoint_contracts,
        alias_to_endpoint_id=alias_to_endpoint_id,
        allow_hedge_winner=allow_hedge_winner,
        upstream=upstream,
        drain_state=_clean_drain_state(mock_total_requests=len(upstream)),
    )


def _build_production_router_for_case(
    case: Any,
    *,
    endpoint_urls: dict[str, str],
    nimbus_socket_path: Path | None = None,
) -> tuple[Any, Any, Any]:
    """Build a real production router via ``register_from_models_document`` and ``ModelRouterRegistry``."""
    from routing.dependencies import RouterBuildDependencies
    from routing.endpoint_health import EndpointHealthRegistry
    from routing.model_router_registry import ModelRouterRegistry
    from routing.routers import FixedRouter
    from serving.servers.hybrid_composition import HybridFixedRouterFactory
    from serving.servers.registry import register_from_models_document

    seeded = build_routing_catalog(
        case,
        endpoint_urls=endpoint_urls,
        model_id=BENCH_MODEL_ID,
        nimbus_socket_path=nimbus_socket_path,
    )
    health = EndpointHealthRegistry()
    fixed_router = FixedRouter(health_registry=health)
    count, infos = register_from_models_document(fixed_router, seeded.catalog_doc)
    assert count >= 1 and infos
    models_config = {
        info.model_id: {"router": info.router, "router_params": info.router_params}
        for info in infos
    }
    registry = ModelRouterRegistry(
        models_config,
        dependencies=RouterBuildDependencies(health_registry=health),
        shared_fixed_router=fixed_router,
    )
    registry.set_hybrid_router_factory(
        HybridFixedRouterFactory(registry=registry, health_registry=health)
    )
    return registry.get_router(BENCH_MODEL_ID), fixed_router, seeded


def _live_probe_client(router: Any, route_table: Any, strategy: str) -> TestClient:
    """Publish *router* into a real ``LiveRoutingTable`` and attach ``install_routing_probe``."""
    from serving.routing_runtime.bundle import LiveRoutingTable, PublishedModelBundle
    from serving.routing_runtime.snapshot import SnapshotStamp

    bundle = PublishedModelBundle(
        model_id=BENCH_MODEL_ID,
        model_type="chat",
        origin="catalog",
        aliases=(),
        required_role="user",
        strategy=strategy,
        stamp=SnapshotStamp(epoch=f"{strategy}-epoch"),
        endpoints=(),
        route=route_table.routes[BENCH_MODEL_ID],
        route_table=route_table,
        router=router,
    )
    live_table = LiveRoutingTable()
    live_table.publish(bundle)
    app = FastAPI()
    app.state.services = SimpleNamespace(live_routing_table=live_table)
    install_routing_probe(app, worker_id="w0", generation=1)
    return TestClient(app)


# ---------------------------------------------------------------------------
# 1. CLI, Planning, Reproduce, Conflict Rejection, Compare, Report & Exit Code
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_routing_cli_plan_equalized_purity_and_reproduce(capsys: Any, tmp_path: Path) -> None:
    """Verify 11-case routing-smoke plan, equalized purity, (0,0) filtering, and reproduce round-trip."""
    assert bench_cli_main(["--suite", "routing-smoke", "--workers", "1,2", "--plan-only"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["worker_sweep"] == [1, 2] and len(plan["plans"]) == 2
    for w_plan, expected_w in zip(plan["plans"], (1, 2), strict=True):
        assert w_plan["run_spec"]["deployment"]["workers"] == expected_w
        assert w_plan["run_spec"]["deployment"]["topology"] == "ports"
        case_ids = [c["case_id"] for c in w_plan["combinations"]]
        assert {c["strategy"] for c in w_plan["combinations"]} == {
            "fixed",
            "hybrid",
            "routewise",
            "nimbus",
        }
        assert len(case_ids) == 11
        assert "nimbus_admit_all_equalized" in case_ids
        assert "nimbus_admit_all_differentiated" not in case_ids
        assert "routewise_c2_hedge" in case_ids and "nimbus_tool_bypass_differentiated" in case_ids

    eq_cases = build_routing_smoke_cases(profile="equalized", routewise_candidates=2)
    assert [c.case_id for c in eq_cases] == [
        "fixed_single_equalized",
        "fixed_paired_equalized",
        "hybrid_paired_equalized",
        "routewise_c2_equalized",
        "nimbus_admit_all_equalized",
    ]
    assert all(not c.expect_fallback and not c.expect_hedge for c in eq_cases)

    specs, plan_only, _ = parse_args_to_run_specs(["--suite", "routing-smoke", "--plan-only"])
    assert plan_only is True and [s.deployment.workers for s in specs] == [1, 2]
    repro_smoke = build_reproduce_command(specs[0])
    assert "--suite routing-smoke" in repro_smoke and "--router fixed" not in repro_smoke
    inner = repro_smoke.split('ARGS="', 1)[1].rstrip('"').replace("$OUT", str(tmp_path / "r"))
    assert (
        parse_args_to_run_specs([*shlex.split(inner), "--plan-only"])[0][0].experiment.suite
        == "routing-smoke"
    )

    # Explicit --scenario mixed --router fixed --routing-profile equalized enters routing harness.
    fx_spec, _ = parse_args_to_run_spec(
        [
            "--scenario",
            "mixed",
            "--router",
            "fixed",
            "--routing-profile",
            "equalized",
            "--streams",
            "2",
            "--rates",
            "6",
            "--long-frames",
            "20",
            "--ramp-sec",
            "1",
            "--duration-sec",
            "3",
            "--plan-only",
        ]
    )
    assert is_routing_run(fx_spec) is True
    assert (
        build_execution_plan(fx_spec, validate_run_spec(fx_spec))["combinations"][0]["case_id"]
        == "fixed_paired_equalized"
    )

    # (0,0) filtered out of C x R for non-tool_bypass cases, preserved for tool_bypass.
    zero_spec, _ = parse_args_to_run_spec(
        [
            "--suite",
            "routing-smoke",
            "--streams",
            "0,2",
            "--rates",
            "0,6",
            "--workers",
            "1",
            "--plan-only",
        ]
    )
    zero_plan = build_execution_plan(zero_spec, validate_run_spec(zero_spec))
    non_bypass = [c for c in zero_plan["combinations"] if c["nimbus_mode"] != "tool_bypass"]
    bypass = [c for c in zero_plan["combinations"] if c["nimbus_mode"] == "tool_bypass"]
    assert non_bypass and all(not (c["streams"] == 0 and c["rate"] == 0) for c in non_bypass)
    assert len(bypass) == 1 and bypass[0]["streams"] == 0 and bypass[0]["rate"] == 0

    # 16-candidate RouteWise hedge reproduce round-trip + invalid legacy scenario / missing nimbus CPU.
    rw_spec, _ = parse_args_to_run_spec(
        [
            "--scenario",
            "mixed",
            "--router",
            "routewise",
            "--routewise-candidates",
            "16",
            "--routewise-hedge",
            "--routing-profile",
            "differentiated",
            "--streams",
            "2",
            "--rates",
            "6",
            "--long-frames",
            "20",
            "--ramp-sec",
            "1",
            "--duration-sec",
            "3",
            "--plan-only",
        ]
    )
    validate_run_spec(rw_spec)
    repro_rw = build_reproduce_command(rw_spec)
    assert (
        "--router routewise" in repro_rw
        and "--routewise-candidates 16" in repro_rw
        and "--routewise-hedge" in repro_rw
    )
    with pytest.raises(ConfigError, match="only router='fixed'"):
        validate_run_spec(
            RunSpec(
                experiment=ExperimentSpec(scenario="streaming", duration_sec=5.0, ramp_sec=1.0),
                routing=RoutingSpec(router="routewise"),
            )
        )
    no_nb_spec = RunSpec(
        experiment=ExperimentSpec(scenario="mixed", ramp_sec=1.0, duration_sec=3.0),
        deployment=DeploymentSpec(
            workers=1,
            topology="single",
            cpu_plan=CpuPlan(gateway=(0,), load=(2,), mock=(4,), postgres=(6,), shared=False),
        ),
        traffic=TrafficSpec(
            concurrencies=(2,),
            rates=(4,),
            mixed=MixedSpec(streams=(2,), rates=(4,), long_frames=20, long_ttft_ms=50.0),
        ),
        data=DataSpec(db_mode="private-tmpfs", accounts=16),
        routing=RoutingSpec(router="nimbus", nimbus_mode="admit_all"),
    )
    with pytest.raises(ConfigError, match="assign at least one CPU to 'nimbus'"):
        validate_run_spec(no_nb_spec, allowed_cpus=(0, 2, 4, 6), sibling_reader=lambda c: str(c))


@pytest.mark.unit
def test_messages_cloud_routewise_plan_and_evidence() -> None:
    args = (
        "--suite mixed-smoke --router nimbus --protocol messages --nimbus-mode decline_50 "
        "--nimbus-cloud routewise --frames-per-flush 4 --profile-cpu"
    )
    spec, _ = parse_args_to_run_spec(args.split())
    [plan] = build_execution_plan(spec, validate_run_spec(spec))["combinations"]
    assert plan["case_id"] == "nimbus_decline_50_differentiated_routewise"
    assert plan["frames_per_flush"] == 4 and plan["profile_cpu"]
    replay = build_reproduce_command(spec)
    for option in (
        "--nimbus-cloud routewise",
        "--protocol messages",
        "--frames-per-flush 4",
        "--profile-cpu",
    ):
        assert option in replay

    trial = _clean_nimbus_admit_inputs()
    trial.update(
        case=build_nimbus_case(mode="decline_50", use_cloud_routewise=True),
        frames_per_flush=4,
        profile_cpu=True,
    )
    worker = trial["routing_probes_by_worker"]["w0"]
    worker["models"][BENCH_MODEL_ID]["nimbus"].update(
        uses_cloud_routewise=True,
        cloud_routewise={"candidate_endpoints": ["m:1", "m:2"], "active_concurrency_slots": 0},
    )
    worker["counters"]["routewise"] = {
        "solves": 1,
        "commits": 1,
        "terminal_releases": 1,
        "active_reservations": 0,
        "unmatched_releases": 0,
    }
    trial["mock_events"][0].update(frames_sent=10, content_flushes=4)
    trial["mock_events"][1] = _mock_ev("n2", "nimbus-cloud-0")
    trial["client_records"][1]["winner_source"] = "nimbus-cloud-0"
    trial["nimbus_stats"].update(admitted_total=1, declined_total=1, completed_total=1)
    trial["nimbus_events"][1] = {
        "bench_id": "n2",
        "admitted": False,
        "decision": "declined_at_arrival",
    }
    trial["logs"] = [
        {"client": "n1", "endpoint_id": "m:0"},
        {
            "client": "n2",
            "endpoint_id": "m:1",
            "offload": "declined_at_arrival",
            "routewise_meta": {"final_endpoint": "m:1"},
        },
    ]
    assert "missing_cpu_profile:w0" in evaluate_routing_case(**trial)["missing_evidence"]
    worker["cpu_profile"] = {"thread_cpu_ms": 1, "top_self_time": [{"function": "decode"}]}
    result = evaluate_routing_case(**trial)
    assert result["verified"] is True, result
    assert result["sse_writes"] == {"content_events": 10, "flushes": 4}

    trial["logs"][1]["routewise_meta"]["final_endpoint"] = "m:2"
    trial["mock_events"][0]["content_flushes"] = 10
    worker["counters"]["routewise"]["terminal_releases"] = 0
    failures = evaluate_routing_case(**trial)["failures"]
    assert "nimbus_cloud_routewise_endpoint_mismatch=1" in failures
    assert "incorrect_content_flush_count" in failures
    assert any("routewise_reservation_release_mismatch" in failure for failure in failures)


@pytest.mark.unit
def test_routing_compare_verdict_and_unpaired_ttft_reporting(tmp_path: Path) -> None:
    """Verify multi-slice summary, unpaired Added TTFT reporting, verdict gating, and compare_runs."""

    def _sl(cid: str, st: str, c: int, r: int, rep: int, *, eq: bool = True) -> dict[str, Any]:
        return {
            "case_id": cid,
            "strategy": st,
            "is_equalized_overhead": eq,
            "workload": {"streams": c, "target_rps": r, "repeat_index": rep},
            "actual_router_classes_by_worker": {
                "w0": "FixedRouter" if st == "fixed" else "HybridRouter"
            },
            "expected_candidate_count": 2,
            "gateway_routing_counters": {"routing_overhead_ms_by_worker": {}},
            "traffic": {"upstream_amplification": 1.0},
            "verified": True,
        }

    msum = summarize_routing_suite(
        [
            _sl("fixed_paired_equalized", "fixed", 2, 6, 1),
            _sl("hybrid_paired_equalized", "hybrid", 2, 6, 1),
            _sl("fixed_paired_equalized", "fixed", 4, 12, 2),
            _sl("hybrid_paired_equalized", "hybrid", 4, 12, 2),
            _sl("fixed_paired_fault", "fixed", 2, 6, 1, eq=False),
        ]
    )
    assert {
        (p["streams"], p["target_rps"], p["repeat_index"]) for p in msum["paired_comparisons"]
    } == {(2, 6, 1), (4, 12, 2)}
    assert all(e["case_id"] != "fixed_paired_fault" for e in msum["equalized_overhead"])

    rec_unpaired = build_mixed_trial_record(
        trial_id="rw-hedge-w1",
        repeat_index=1,
        role="routing:routewise_c2_hedge",
        mixed_load={
            "valid_run": True,
            "measured_window_sec": 3.0,
            "actual_drain_sec": 0.1,
            "long": {
                "active": True,
                "concurrency": 2,
                "frames_per_stream": 20,
                "started": 4,
                "completed": 4,
                "errors": 0,
                "window_started": 4,
                "window_completed": 4,
                "delivered_frames": 80,
                "delivered_frames_per_sec": 26.6,
                "avg_active_streams": 2.0,
                "client_ttft_ms": {"count": 4, "p50": 20.0, "p95": 25.0, "p99": 25.0, "max": 25.0},
                "added_ttft_ms": {"count": 0, "p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0},
                "multi_attempt_excluded": 4,
                "itl_ms": {"count": 76, "p99": 12.0},
                "max_silence_ms": 15.0,
                "integrity": {},
            },
            "short": {
                "active": True,
                "target_rps": 6,
                "scheduled": 18,
                "sent": 18,
                "ok": 18,
                "dropped": 0,
                "policy_refused": 0,
                "complete_rps": 6.0,
                "goodput": 6.0,
                "slo_ms": 2000.0,
                "e2e_ms": {"count": 18, "p99": 30.0},
                "ttft_ms": {"count": 18, "p99": 25.0},
                "added_ttft_ms": {"count": 0, "p99": 0.0},
            },
        },
        telemetry={"window_ms": 3000.0},
        rss={},
        warmup_idle_rss_mb=100.0,
        account_contention="disjoint",
        configured_window_s=3.0,
        window_tolerance_pct=15.0,
        audit={"accounted": True, "issues": {}, "missing_evidence": []},
        request_probe="detail",
    )
    assert rec_unpaired["streaming"]["added_ttft_ms"]["unpaired"] is True
    assert rec_unpaired["streaming"]["added_ttft_ms"]["p99"] is None
    rec_unpaired["key"]["strategy"] = "routewise"
    rec_unpaired["verdict"] = {
        "valid": True,
        "delivery_pass": True,
        "accounted": True,
        "routing_verified": True,
        "target_pass": None,
        "reasons": [],
    }

    def _write_bundle(dst: Path, rout_spec: RoutingSpec, *, trial: dict[str, Any]) -> None:
        s = RunSpec(
            experiment=ExperimentSpec(scenario="mixed", ramp_sec=1.0, duration_sec=3.0),
            deployment=DeploymentSpec(workers=1, topology="single"),
            traffic=TrafficSpec(
                concurrencies=(2,),
                rates=(6,),
                mixed=MixedSpec(streams=(2,), rates=(6,), long_frames=20, long_ttft_ms=50.0),
            ),
            data=DataSpec(db_mode="private-tmpfs", accounts=16),
            routing=rout_spec,
        )
        mf = build_manifest(
            spec=s,
            allocation=validate_run_spec(s),
            engine=_fake_engine_info(),
            database={"db_mode": "private-tmpfs", "durability": {}},
        )
        write_run_bundle(dst, mf, [trial])

    b_dir, c_dir, u_dir = tmp_path / "b", tmp_path / "c", tmp_path / "u"
    _write_bundle(
        b_dir, RoutingSpec(router="routewise", routewise_candidates=2), trial=rec_unpaired
    )
    _write_bundle(
        c_dir, RoutingSpec(router="routewise", routewise_candidates=2), trial=rec_unpaired
    )
    cmp_unpaired = compare_runs(b_dir, c_dir)
    assert cmp_unpaired["compatible"] is True
    ttft_diff = cmp_unpaired["pairs"][0]["metrics"]["long_added_ttft_p99_ms"]
    assert ttft_diff["unpaired"] is True and ttft_diff["abs_diff"] is None

    unv_trial = {
        **rec_unpaired,
        "verdict": {**rec_unpaired["verdict"], "routing_verified": None, "delivery_pass": False},
    }
    _write_bundle(u_dir, RoutingSpec(router="routewise", routewise_candidates=2), trial=unv_trial)
    assert compare_runs(b_dir, u_dir)["compatible"] is False

    agg_none = _aggregate_run_verdict(
        [
            {
                "trial_id": "t1",
                "verdict": {
                    "valid": True,
                    "delivery_pass": True,
                    "accounted": True,
                    "target_pass": None,
                    "routing_verified": None,
                    "reasons": [],
                },
            }
        ],
        scenario="mixed",
    )
    assert agg_none["routing_verified"] is None and agg_none["delivery_pass"] is False

    md_summary = render_summary_markdown(
        json.loads((b_dir / "manifest.json").read_text()),
        [rec_unpaired],
        {
            "valid": True,
            "delivery_pass": True,
            "accounted": True,
            "target_pass": None,
            "reasons": [],
        },
    )
    assert "W=1 / routewise / chat" in md_summary and "unpaired / 12.00" in md_summary
    rt_md = render_routing_summary_markdown(
        workers=1,
        routing_summary=msum,
        trials=[{"trial_id": "t1", "routing": _sl("fixed_paired_equalized", "fixed", 2, 6, 1)}],
    )
    assert "Routing Evaluation Summary (W=1)" in rt_md


@pytest.mark.unit
def test_routing_cli_exits_nonzero_on_unverified_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI MUST return exit code 1 whenever routing verification fails."""
    import benchmark.routing.run as rt_run_mod

    monkeypatch.setattr(
        rt_run_mod,
        "run_from_spec",
        lambda _s, _a: {
            "verdict": {
                "valid": True,
                "delivery_pass": False,
                "accounted": True,
                "routing_verified": False,
            }
        },
    )
    assert (
        bench_cli_main(
            ["--suite", "routing-smoke", "--workers", "1", "--output", str(tmp_path / "fail")]
        )
        == 1
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("bad_argv", "pattern"),
    [
        (["--suite", "mixed-smoke", "--profile-cpu"], "require routing evaluation"),
        (["--suite", "routing-smoke", "--workers", "1", "--frames-per-flush", "0"], "1..64"),
        (
            ["--suite", "mixed-smoke", "--router", "nimbus", "--nimbus-cloud", "routewise"],
            "requires --router nimbus",
        ),
        (
            ["--suite", "routing-smoke", "--workers", "1", "--protocol", "messages"],
            "protocol='chat' only",
        ),
        (
            [
                "--suite",
                "routing-smoke",
                "--workers",
                "1",
                "--short-stages",
                "low:4:2,high:10:2,rec:4:2",
                "--plan-only",
            ],
            "does not support --short-stages",
        ),
        (
            [
                "--suite",
                "routing-smoke",
                "--workers",
                "1",
                "--long-itl-p99-budget-ms",
                "50",
                "--plan-only",
            ],
            "does not support mixed SLO target budgets",
        ),
        (
            [
                "--scenario",
                "mixed",
                "--router",
                "routewise",
                "--routing-profile",
                "equalized",
                "--routewise-hedge",
                "--streams",
                "2",
                "--rates",
                "6",
                "--long-frames",
                "20",
                "--ramp-sec",
                "1",
                "--duration-sec",
                "3",
                "--plan-only",
            ],
            "cannot be combined with --routing-profile equalized",
        ),
        (
            [
                "--suite",
                "routing-smoke",
                "--routing-profile",
                "equalized",
                "--routewise-hedge",
                "--workers",
                "1",
                "--plan-only",
            ],
            "cannot be combined with --routing-profile equalized",
        ),
        (
            ["--suite", "routing-smoke", "--routewise-hedge", "--workers", "1", "--plan-only"],
            "cannot be combined with --suite routing-smoke",
        ),
        (
            [
                "--suite",
                "routing-smoke",
                "--nimbus-mode",
                "decline_50",
                "--workers",
                "1",
                "--plan-only",
            ],
            "cannot be combined with --suite routing-smoke",
        ),
    ],
)
def test_routing_cli_rejects_conflicting_or_unsupported_flags(
    bad_argv: list[str], pattern: str
) -> None:
    """Preflight MUST reject conflicting or unsupported routing CLI flags instead of ignoring them."""
    with pytest.raises(ConfigError, match=pattern):
        s_bad, _ = parse_args_to_run_spec(bad_argv)
        validate_run_spec(s_bad)


# ---------------------------------------------------------------------------
# 2. Real Production Router Instantiation & Live Probe Introspection / Probe-Once
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_catalog_8cand_routewise_and_probe_once_failure_wrapper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify 8-candidate RouteWise catalog build + /__bench__/routing/probe-once outer ok=False."""
    from routing.routewise.router import RouteWiseRouter as ProdRouteWiseRouter

    monkeypatch.setenv("BENCH_UPSTREAM_API_KEY", "bench-test-key")
    case = build_routewise_case("differentiated", candidate_count=8, hedge=False)
    urls = {ep.alias: f"http://127.0.0.1:{29100 + i}" for i, ep in enumerate(case.endpoints)}
    router, route_table, seeded = _build_production_router_for_case(case, endpoint_urls=urls)
    assert isinstance(router, ProdRouteWiseRouter)
    snap = _live_probe_client(router, route_table, "routewise").get("/__bench__/routing").json()
    m_info = snap["models"][BENCH_MODEL_ID]
    assert m_info["actual_router_class"] == "RouteWiseRouter"
    assert m_info["routewise"]["candidate_count"] == 8
    assert m_info["routewise"]["active_concurrency_slots"] == 0
    assert {e["endpoint_id"]: e["deployment_type"] for e in m_info["endpoints"]} == {
        eid: seeded.alias_to_deployment_type[al] for eid, al in seeded.endpoint_id_to_alias.items()
    }
    uninstall_routing_probe()

    # HTTP wrapper /__bench__/routing/probe-once MUST set outer ok=False when any endpoint fails.
    class RouteWiseRouter:
        async def run_probe_once(
            self, *, model_id: str, idle_only: bool = False
        ) -> list[SimpleNamespace]:
            assert model_id == BENCH_MODEL_ID and idle_only is False
            return [
                SimpleNamespace(
                    model_id=model_id, endpoint_id="m:0", ok=False, ttft_ms=None, error="503"
                ),
                SimpleNamespace(
                    model_id=model_id, endpoint_id="m:1", ok=True, ttft_ms=8.5, error=None
                ),
            ]

    probe_app = FastAPI()
    probe_app.state.services = SimpleNamespace(
        live_routing_table=SimpleNamespace(
            all_bundles=lambda: {BENCH_MODEL_ID: SimpleNamespace(router=RouteWiseRouter())}
        )
    )
    install_routing_probe(probe_app, worker_id="w0", generation=1)
    body = (
        TestClient(probe_app).post(f"/__bench__/routing/probe-once?model={BENCH_MODEL_ID}").json()
    )
    assert body["ok"] is False and len(body["results"]) == 2
    assert body["results"][0]["ok"] is False and body["results"][1]["ok"] is True


# ---------------------------------------------------------------------------
# 3. Independent Winner Pricing, Splicing, Non-Hedge Terminal & Float Quantization
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_reconcile_winner_pricing_splicing_non_hedge_terminal_and_float_quantization() -> None:
    """Verify independent winner pricing, spliced rejection, non-hedge terminal checks, and float drift."""
    from serving.accounting import AccountingPolicy
    from serving.storage.utils import calculate_cost

    # 3a. Production binary-float quantization anomaly (0.5 USD/1M @ 17 tokens -> 8u ledger vs 9u log).
    policy = AccountingPolicy()
    raw_cost = calculate_cost(
        {"prompt_tokens": 16, "completion_tokens": 1}, {"prompt": "0.5", "completion": "0.5"}
    )
    ledger_u = int(policy.quantize(Decimal(raw_cost)) * Decimal(1_000_000))
    c_half = UsageContract.standard_synthetic(frames=0, price_per_million="0.5")
    expected_u = c_half.expected_micro_usd(16, 1)
    assert (ledger_u, expected_u) == (8, 9)
    half_audit = _reconcile_single(
        upstream=[
            {
                "seq": 1,
                "bench_id": "r1",
                "endpoint_alias": "ep-0",
                "attempt_seq": 1,
                "status": 200,
                "outcome": "ok",
                "frames_sent": 1,
                "prompt_tokens": 16,
                "completion_tokens": 1,
                "usage_reported": True,
            }
        ],
        amount=expected_u,
        ledger_amount=ledger_u,
        price_per_million="0.5",
        endpoint_contracts={"m:0": c_half},
        alias_to_endpoint_id={"ep-0": "m:0"},
    )
    assert half_audit["accounted"] is False and half_audit["issues"].get("charge", 0) >= 1

    # Integer prices have zero drift.
    c3 = UsageContract.standard_synthetic(frames=0, price_per_million="3")
    int_cost = calculate_cost(
        {"prompt_tokens": 16, "completion_tokens": 1}, {"prompt": "3", "completion": "3"}
    )
    assert int(policy.quantize(Decimal(int_cost)) * Decimal(1_000_000)) == c3.expected_micro_usd(
        16, 1
    )

    # 3b. Independent winning-leg pricing in reconcile_mixed_trial + spoofed log endpoint_id.
    ep_c_long = {
        "m:0": UsageContract.standard_synthetic(frames=4, price_per_million="1"),
        "m:1": UsageContract.standard_synthetic(frames=4, price_per_million="3"),
    }
    ep_c_short = {
        "m:0": UsageContract.standard_synthetic(frames=0, price_per_million="1"),
        "m:1": UsageContract.standard_synthetic(frames=0, price_per_million="3"),
    }
    alias_to_ep = {"ep-0": "m:0", "ep-1": "m:1"}
    up_hedge = [
        {
            "seq": 1,
            "bench_id": "m-L-1",
            "endpoint_alias": "ep-0",
            "attempt_seq": 1,
            "status": 499,
            "outcome": "cancelled",
        },
        {
            "seq": 2,
            "bench_id": "m-L-1",
            "endpoint_alias": "ep-1",
            "attempt_seq": 2,
            "status": 200,
            "outcome": "ok",
            "frames_sent": 4,
            "prompt_tokens": 16,
            "completion_tokens": 4,
            "usage_reported": True,
        },
        {
            "seq": 3,
            "bench_id": "m-S-1",
            "endpoint_alias": "ep-0",
            "attempt_seq": 1,
            "status": 200,
            "outcome": "ok",
            "frames_sent": 1,
            "prompt_tokens": 16,
            "completion_tokens": 1,
            "usage_reported": True,
        },
    ]
    long_reqs = [
        {
            "id": "m-L-1",
            "account": 0,
            "result": "ok",
            "status": 200,
            "finish_unix_us": 1000,
            "frames_seen": 4,
            "saw_done": True,
            "saw_usage": True,
            "usage_prompt": 16,
            "usage_completion": 4,
            "winner_source": "ep-1",
            "source_tags": ["ep-1"],
            "spliced": False,
        }
    ]
    short_reqs = [
        {
            "id": "m-S-1",
            "account": 1,
            "result": "ok",
            "status": 200,
            "finish_unix_us": 1000,
            "saw_usage": True,
            "usage_prompt": 16,
            "usage_completion": 1,
            "winner_source": "ep-0",
            "source_tags": ["ep-0"],
            "spliced": False,
        }
    ]
    logs_ok = [
        {
            "request_id": "srv-L1",
            "user_id": "u0",
            "kid": "1",
            "project_id": "p0",
            "client": "m-L-1",
            "endpoint_id": "m:1",
            "status_code": 200,
            "amount": 60,
            "prompt_tokens": 16,
            "completion_tokens": 4,
            "estimated": False,
            "has_content": False,
            "logged_day": DAY,
        },
        {
            "request_id": "srv-S1",
            "user_id": "u1",
            "kid": "2",
            "project_id": "p1",
            "client": "m-S-1",
            "endpoint_id": "m:0",
            "status_code": 200,
            "amount": 17,
            "prompt_tokens": 16,
            "completion_tokens": 1,
            "estimated": False,
            "has_content": False,
            "logged_day": DAY,
        },
    ]
    samples_ok = {
        "detail_enabled": True,
        "writes": {"srv-L1": 1100, "srv-S1": 1100},
        "request_id_map": {"m-L-1": ["srv-L1"], "m-S-1": ["srv-S1"]},
        "charges": {
            "m-L-1": [
                {
                    "user_id": "u0",
                    "api_key_id": 1,
                    "project_id": "p0",
                    "day": DAY,
                    "amount": 60,
                    "request_id": "srv-L1",
                }
            ],
            "m-S-1": [
                {
                    "user_id": "u1",
                    "api_key_id": 2,
                    "project_id": "p1",
                    "day": DAY,
                    "amount": 17,
                    "request_id": "srv-S1",
                }
            ],
        },
        "busy": [],
        "cancelled": {},
    }
    after_ok = {
        ("user", "u0", DAY): (1, 60),
        ("key", "1", DAY): (1, 60),
        ("scope", "p0", f"d:{DAY}"): (1, 60),
        ("scope", "p0", f"m:{DAY[:7]}"): (1, 60),
        ("user", "u1", DAY): (1, 17),
        ("key", "2", DAY): (1, 17),
        ("scope", "p1", f"d:{DAY}"): (1, 17),
        ("scope", "p1", f"m:{DAY[:7]}"): (1, 17),
    }

    def _run_mixed(logs_rows: list[dict[str, Any]]) -> dict[str, Any]:
        return reconcile_mixed_trial(
            long_requests=long_reqs,
            short_requests=short_reqs,
            logs=logs_rows,
            samples=samples_ok,
            owners=[("u0", 1, "p0"), ("u1", 2, "p1")],
            before_counters={},
            after_counters=after_ok,
            long_contract=ep_c_long["m:0"],
            short_contract=ep_c_short["m:0"],
            long_endpoint_contracts=ep_c_long,
            short_endpoint_contracts=ep_c_short,
            alias_to_endpoint_id=alias_to_ep,
            allow_hedge_winner=True,
            long_prefix="m-L-",
            short_prefixes=("m-S-",),
            upstream=up_hedge,
            drain_state=_clean_drain_state(mock_total_requests=3),
            require_response_plans=False,
        )

    assert _run_mixed(logs_ok)["accounted"] is True

    # Spoofing api_logs.endpoint_id to cheaper m:0 MUST fail attribution & usage/cost!
    spoof_mixed = _run_mixed([{**logs_ok[0], "endpoint_id": "m:0", "amount": 20}, logs_ok[1]])
    assert spoof_mixed["accounted"] is False
    assert spoof_mixed["issues"].get("long:endpoint_attribution_mismatch", 0) == 1
    assert spoof_mixed["issues"].get("long:usage_or_cost", 0) == 1


@pytest.mark.unit
@pytest.mark.parametrize(
    ("variant", "expected_issue"),
    [
        ("ambiguous_dual_ok", "ambiguous_winning_attempt"),
        ("spliced_stream", "spliced_stream"),
        ("legacy_non_routing_a200_b503", "upstream_attempt_status"),
        ("non_hedge_routing_a200_b503", "upstream_attempt_status"),
        ("multi_attempt_missing_provenance", "missing_winner_source"),
        ("duplicate_ok_same_alias", "duplicate_ok_same_endpoint"),
    ],
)
def test_reconcile_non_hedge_terminal_and_provenance_counterexamples(
    variant: str, expected_issue: str
) -> None:
    """Single-request reconciliation counterexamples for provenance, splicing, and non-hedge legs."""
    alias_to_ep = {"ep-0": "m:0", "ep-1": "m:1"}
    ep_pair = {
        "m:0": UsageContract.standard_synthetic(frames=0, price_per_million="1"),
        "m:1": UsageContract.standard_synthetic(frames=0, price_per_million="3"),
    }
    ok0 = {
        "seq": 1,
        "bench_id": "r1",
        "endpoint_alias": "ep-0",
        "attempt_seq": 1,
        "status": 200,
        "outcome": "ok",
        "frames_sent": 1,
        "prompt_tokens": 16,
        "completion_tokens": 1,
        "usage_reported": True,
    }
    ok1 = {**ok0, "seq": 2, "endpoint_alias": "ep-1", "attempt_seq": 2}
    err1 = {
        "seq": 2,
        "bench_id": "r1",
        "endpoint_alias": "ep-1",
        "attempt_seq": 2,
        "status": 503,
        "outcome": "http_error",
    }
    can1 = {
        "seq": 2,
        "bench_id": "r1",
        "endpoint_alias": "ep-1",
        "attempt_seq": 2,
        "status": 499,
        "outcome": "cancelled",
    }
    kwargs: dict[str, Any] = {
        "amount": 17,
        "endpoint_contracts": ep_pair,
        "alias_to_endpoint_id": alias_to_ep,
        "allow_hedge_winner": True,
    }
    if variant == "ambiguous_dual_ok":
        kwargs.update(upstream=[ok0, ok1], amount=51, endpoint_id="m:1", winner_source="")
    elif variant == "spliced_stream":
        kwargs.update(upstream=[ok0], spliced=True)
    elif variant == "legacy_non_routing_a200_b503":
        kwargs.update(
            upstream=[ok0, err1],
            allow_hedge_winner=False,
            endpoint_contracts=None,
            alias_to_endpoint_id=None,
        )
    elif variant == "non_hedge_routing_a200_b503":
        kwargs.update(upstream=[ok0, err1], allow_hedge_winner=False)
    elif variant == "multi_attempt_missing_provenance":
        kwargs.update(upstream=[ok0, can1], winner_source="")
    elif variant == "duplicate_ok_same_alias":
        kwargs.update(upstream=[ok0, {**ok0, "seq": 2, "attempt_seq": 2}])
    res = _reconcile_single(**kwargs)
    assert res["accounted"] is False and res["issues"].get(expected_issue, 0) == 1


def _fixed_503_retry_eval(
    bid: str,
    ev1_kw: dict[str, Any],
    ev2_kw: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate a minimal FixedRouter 503 -> 200 retry fixture with customizable leg timings."""
    fx_case = build_fixed_paired_case("differentiated", with_fallback=True)
    fx_ep = {"m:0": "pair-local-0", "m:1": "pair-cloud-0"}
    fx_dom = {"pair-local-0": "self_hosted", "pair-cloud-0": "provider_api"}
    return evaluate_routing_case(
        case=fx_case,
        model_id=BENCH_MODEL_ID,
        endpoint_id_to_alias=fx_ep,
        alias_to_deployment_type=fx_dom,
        expected_worker_ids=["w0"],
        routing_probes_by_worker={
            "w0": _worker_probe(
                "w0", 1301, "FixedRouter", fx_ep, fx_dom, counters={"fixed": {"selection_calls": 1}}
            )
        },
        mock_events=[
            _mock_ev(bid, "pair-local-0", seq=1, status=503, outcome="http_error", **ev1_kw),
            _mock_ev(bid, "pair-cloud-0", seq=2, status=200, outcome="ok", **ev2_kw),
        ],
        mock_stats={"active_streams": 0, "in_flight": 0},
        logs=[
            {
                "client": bid,
                "endpoint_id": "m:1",
                "fallback": True,
                "failed_attempts": [{"endpoint_id": "m:0", "status_code": 503}],
            }
        ],
        client_records=[
            {
                "id": bid,
                "worker_index": 0,
                "status": 200,
                "result": "ok",
                "winner_source": "pair-cloud-0",
            }
        ],
        routed_logical_requests=1,
        audit={"accounted": True, "issues": {}, "missing_evidence": []},
    )


@pytest.mark.unit
def test_loser_cancel_metrics_only_count_actual_cancellations() -> None:
    """Normal 503 fallback and dual natural 200/ok MUST yield loser_cancel_ms_avg=None & 0 cancel hits;
    only truly cancelled losers with complete timing evidence record cancel delay & per-alias count.
    """
    # 1. Normal Fixed 503 -> 200 fallback: no cancellation!
    fb_res = _fixed_503_retry_eval(
        "fb1",
        {"received_unix_us": 100_000, "first_content_us": -1, "end_us": 5_000},
        {"received_unix_us": 110_000, "first_content_us": 5_000, "end_us": 15_000},
    )
    assert fb_res["verified"] is True, fb_res
    assert fb_res["multi_attempt"]["loser_cancel_ms_avg"] is None
    assert fb_res["traffic"]["endpoint_cancel_hits"] == {}

    # 2. Dual naturally completing hedge legs (both 200/ok): no cancellation!
    nat_inp = _clean_w2_hedge_inputs()
    for ev in nat_inp["mock_events"]:
        if ev.get("bench_id") in ("h1", "h2") and ev.get("endpoint_alias") == "rw-primary-slow":
            ev.update(status=200, outcome="ok", first_content_us=45_000, end_us=60_000)
    nat_res = evaluate_routing_case(**nat_inp)
    assert nat_res["verified"] is True, nat_res
    assert nat_res["multi_attempt"]["loser_cancel_ms_avg"] is None
    assert nat_res["traffic"]["endpoint_cancel_hits"] == {}

    # 3. Truly cancelled hedge losers (499/cancelled ending at 160ms vs winner first_content at 125ms = 35.0ms).
    can_res = evaluate_routing_case(**_clean_w2_hedge_inputs())
    assert can_res["verified"] is True, can_res
    assert can_res["multi_attempt"]["loser_cancel_ms_avg"] == 35.0
    assert can_res["traffic"]["endpoint_cancel_hits"] == {"rw-primary-slow": 2}

    # 4. Cancelled loser lacking winner first_content timing -> count recorded, delay remains None.
    no_fc_inp = _clean_w2_hedge_inputs()
    for ev in no_fc_inp["mock_events"]:
        if ev.get("endpoint_alias") == "rw-backup-fast" and not ev.get("is_probe"):
            ev["first_content_us"] = -1
    no_fc_res = evaluate_routing_case(**no_fc_inp)
    assert no_fc_res["multi_attempt"]["loser_cancel_ms_avg"] is None
    assert no_fc_res["traffic"]["endpoint_cancel_hits"] == {"rw-primary-slow": 2}


# ---------------------------------------------------------------------------
# 4. Parametrized Single-Variable Counterexamples & Positive Edge Cases
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "variant",
    [
        "baseline_w2_ok",
        "baseline_w2_extra_commit_ok",
        "baseline_w1_ok",
        "sv1_w1_missing_fields",
        "sv2_mock_incomplete_probes",
        "sv3_primary_only_commits",
        "sv4_swap_primary_backup",
        "sv5_backup_reservation_leak",
        "sv10_w2_per_worker_leg_masking",
        "sv10_w2_missing_worker_index",
        "sv11_pre_window_probe_failed",
        "sv11_missing_pre_window_probes",
        "sv12_missing_winner_first_content",
        "sv13_missing_loser_end_us",
    ],
)
def test_routewise_hedge_single_variable_matrix(variant: str) -> None:
    """Single-variable RouteWise W1/W2 hedge, probe, and per-worker leg attribution matrix."""
    inp = _clean_w2_hedge_inputs()
    if variant == "baseline_w2_ok":
        res = evaluate_routing_case(**inp)
        assert res["verified"] is True, res
        assert res["traffic"]["business_attempts_by_worker"] == {"w0": 2, "w1": 2}
        assert res["probe_coverage"]["pre_window"]["w0"]["all_ok"] is True
        assert res["probe_coverage"]["post_window"]["probe_once_results"]["w1"]["all_ok"] is True
    elif variant == "baseline_w2_extra_commit_ok":
        inp["routing_probes_by_worker"]["w0"]["counters"]["routewise"].update(
            {"commits": 3, "terminal_releases": 3}
        )
        assert evaluate_routing_case(**inp)["verified"] is True
    elif variant == "baseline_w1_ok":
        inp["expected_worker_ids"] = ["w0"]
        inp["routing_probes_by_worker"] = {"w0": inp["routing_probes_by_worker"]["w0"]}
        inp["mock_events"] = [inp["mock_events"][i] for i in (0, 2, 4, 5)]
        inp["logs"] = [inp["logs"][0]]
        inp["client_records"] = [inp["client_records"][0]]
        inp["pre_window_probe_results"] = {"w0": inp["pre_window_probe_results"]["w0"]}
        inp["post_window_probe_results"] = {"w0": inp["post_window_probe_results"]["w0"]}
        inp["routed_logical_requests"] = 1
        res = evaluate_routing_case(**inp)
        assert res["verified"] is True and res["traffic"]["business_attempts_by_worker"] == {
            "w0": 2
        }
    elif variant == "sv1_w1_missing_fields":
        w1 = inp["routing_probes_by_worker"]["w1"]
        del w1["models"][BENCH_MODEL_ID]["endpoints"]
        del w1["models"][BENCH_MODEL_ID]["routewise"]["candidate_endpoints"]
        del w1["counters"]["routewise"]["probe_ok_by_endpoint"]
        w1["counters"]["routewise"]["probe_ok"] = 1
        for k in ("commits", "terminal_releases", "active_reservations"):
            del w1["counters"]["routewise"][k]
        res = evaluate_routing_case(**inp)
        assert res["verified"] is False
        for miss in (
            "missing_model_endpoints:w1",
            "missing_routewise_candidate_endpoints:w1",
            "missing_routewise_probe_ok_by_endpoint:w1",
            "missing_routewise_counter:w1:commits",
        ):
            assert miss in res["missing_evidence"]
        assert any("routewise_incomplete_probe_ok_count:w1" in f for f in res["failures"])
    elif variant == "sv2_mock_incomplete_probes":
        inp["mock_events"] = [inp["mock_events"][0], *inp["mock_events"][4:]]
        res = evaluate_routing_case(**inp)
        assert res["verified"] is False and any(
            "mock_probe_ok_incomplete_by_endpoint" in f for f in res["failures"]
        )
    elif variant == "sv3_primary_only_commits":
        for wid in ("w0", "w1"):
            inp["routing_probes_by_worker"][wid]["counters"]["routewise"].update(
                {"commits": 1, "terminal_releases": 1}
            )
        res = evaluate_routing_case(**inp)
        assert res["verified"] is False and any(
            "routewise_commits_below_business_attempts" in f for f in res["failures"]
        )
    elif variant == "sv4_swap_primary_backup":
        inp["logs"][0]["routewise_meta"].update(
            {"primary_provider": "m:1", "backup_provider": "m:0"}
        )
        res = evaluate_routing_case(**inp)
        assert res["verified"] is False and "routewise_hedge_per_id_mismatch=1" in res["failures"]
    elif variant == "sv5_backup_reservation_leak":
        inp["routing_probes_by_worker"]["w1"]["counters"]["routewise"].update(
            {"terminal_releases": 1, "active_reservations": 1}
        )
        res = evaluate_routing_case(**inp)
        assert res["verified"] is False and "routewise_leaked_reservations:w1=1" in res["failures"]
    elif variant == "sv10_w2_per_worker_leg_masking":
        inp["routing_probes_by_worker"]["w0"]["counters"]["routewise"].update(
            {"commits": 3, "terminal_releases": 3}
        )
        inp["routing_probes_by_worker"]["w1"]["counters"]["routewise"].update(
            {"commits": 1, "terminal_releases": 1}
        )
        res = evaluate_routing_case(**inp)
        assert res["verified"] is False
        assert (
            "routewise_worker_commits_below_business_attempts:w1(commits=1,business_attempts=2)"
            in res["failures"]
        )
    elif variant == "sv10_w2_missing_worker_index":
        del inp["client_records"][0]["worker_index"]
        del inp["client_records"][1]["WorkerIndex"]
        res = evaluate_routing_case(**inp)
        assert res["verified"] is None
        assert (
            "missing_client_worker_attribution_for_business_attempts=4" in res["missing_evidence"]
        )
    elif variant == "sv11_pre_window_probe_failed":
        inp["pre_window_probe_results"]["w1"][0] = {
            "model_id": BENCH_MODEL_ID,
            "endpoint_id": "m:0",
            "ok": False,
            "ttft_ms": None,
            "error": "timeout",
        }
        res = evaluate_routing_case(**inp)
        assert res["verified"] is False
        assert "routewise_pre_window_probe_failed:w1(m:0(timeout))" in res["failures"]
        assert "routewise_pre_window_probe_missing_ok_endpoints:w1(m:0)" in res["failures"]
        assert res["probe_coverage"]["pre_window"]["w1"]["all_ok"] is False
        assert res["probe_coverage"]["post_window"]["probe_once_results"]["w1"]["all_ok"] is True
    elif variant == "sv11_missing_pre_window_probes":
        inp["pre_window_probe_results"] = None
        res = evaluate_routing_case(**inp)
        assert (
            res["verified"] is None
            and "missing_pre_window_probe_results" in res["missing_evidence"]
        )
    elif variant == "sv12_missing_winner_first_content":
        del inp["mock_events"][5]["first_content_us"]
        res = evaluate_routing_case(**inp)
        assert res["verified"] is None
        assert res["multi_attempt"]["corroborated_hedged_requests"] == 1
        assert "missing_mock_multi_attempt_leg_timings=1" in res["missing_evidence"]
        assert "missing_routewise_hedge_leg_timings=1" in res["missing_evidence"]
    elif variant == "sv13_missing_loser_end_us":
        del inp["mock_events"][4]["end_us"]
        res = evaluate_routing_case(**inp)
        assert res["verified"] is None
        assert res["multi_attempt"]["corroborated_hedged_requests"] == 1
        assert "missing_mock_multi_attempt_leg_timings=1" in res["missing_evidence"]
        assert "missing_routewise_hedge_leg_timings=1" in res["missing_evidence"]


@pytest.mark.unit
@pytest.mark.parametrize(
    "variant",
    [
        "missing_rid_string",
        "swapped_rids_and_abort_release",
        "missing_stats_and_dropped_events",
        "tool_bypass_single_stream_mode",
    ],
)
def test_nimbus_assertion_counterexamples(variant: str) -> None:
    """Single-variable Nimbus UDS admission, RID binding, release, and tool_bypass counterexamples."""
    inp = _clean_nimbus_admit_inputs()
    if variant == "missing_rid_string":
        del inp["mock_events"][0]["rid"]
        res = evaluate_routing_case(**inp)
        assert (
            res["verified"] is False and "nimbus_admitted_requests_missing_rid=1" in res["failures"]
        )
    elif variant == "swapped_rids_and_abort_release":
        inp["mock_events"][0]["rid"], inp["mock_events"][1]["rid"] = "sim-rid-2", "sim-rid-1"
        inp["nimbus_events"][0].update({"completed": False, "released": True, "aborted": True})
        inp["nimbus_stats"].update({"completed_total": 1, "released_total": 1})
        res = evaluate_routing_case(**inp)
        assert res["verified"] is False
        assert "nimbus_admitted_rid_mismatch=2" in res["failures"]
        assert "nimbus_ok_requests_ended_without_complete=1" in res["failures"]
    elif variant == "missing_stats_and_dropped_events":
        inp["nimbus_stats"] = {"active_leases": 0}
        res_miss = evaluate_routing_case(**inp)
        assert (
            res_miss["verified"] is None
            and "missing_nimbus_stat:acquires_total" in res_miss["missing_evidence"]
        )
        inp2 = _clean_nimbus_admit_inputs()
        inp2["nimbus_stats"]["dropped_events"] = 1
        res_drop = evaluate_routing_case(**inp2)
        assert res_drop["verified"] is False and "nimbus_dropped_events=1" in res_drop["failures"]
    elif variant == "tool_bypass_single_stream_mode":
        inp["case"] = build_nimbus_case("differentiated", mode="tool_bypass")
        inp["nimbus_stats"].update({"acquires_total": 0, "admitted_total": 0, "completed_total": 0})
        inp["nimbus_events"] = []
        inp["mock_events"] = [
            {
                "bench_id": "tb1",
                "endpoint_alias": "nimbus-cloud-0",
                "attempt_seq": 1,
                "status": 200,
                "outcome": "ok",
                "tool_choice_present": True,
            },
            {
                "bench_id": "tb2",
                "endpoint_alias": "nimbus-cloud-0",
                "attempt_seq": 1,
                "status": 200,
                "outcome": "ok",
                "tool_choice_present": True,
            },
        ]
        inp["logs"] = [
            {"client": "tb1", "endpoint_id": "m:1", "offload": "unsupported_local"},
            {"client": "tb2", "endpoint_id": "m:1", "offload": "unsupported_local"},
        ]
        inp["bypass_results"] = [
            {
                "id": "tb1",
                "status": 200,
                "result": "ok",
                "stream": False,
                "winner_source": "nimbus-cloud-0",
            },
            {
                "id": "tb2",
                "status": 200,
                "result": "ok",
                "stream": False,
                "winner_source": "nimbus-cloud-0",
            },
        ]
        inp["client_records"] = inp["bypass_results"]
        res = evaluate_routing_case(**inp)
        assert res["verified"] is False and any(
            "nimbus_tool_bypass_missing_stream_coverage" in f for f in res["failures"]
        )


@pytest.mark.unit
def test_routing_assertions_spoofing_missing_evidence_non_hedge_and_equalized_cloud_only() -> None:
    """Verify snapshot spoofing, missing evidence (verified=None), 3rd-leg cap, non-hedge, & equalized RW."""
    # 1. Spoofing w0 snapshot onto w1 + swapped candidate set with same count + silent FixedRouter fallback.
    hy_case = build_hybrid_paired_case("differentiated", with_fallback=True)
    ep_map = {"m:local": "pair-local-0", "m:cloud": "pair-cloud-0"}
    dom_map = {"pair-local-0": "self_hosted", "pair-cloud-0": "provider_api"}
    w0_bad = _worker_probe(
        "w0",
        5555,
        "FixedRouter",
        {"m:local": "pair-local-0", "m:wrong": "pair-cloud-0"},
        dom_map,
        counters={"fixed": {"selection_calls": 2}},
    )
    ce_spoof = evaluate_routing_case(
        case=hy_case,
        model_id=BENCH_MODEL_ID,
        endpoint_id_to_alias=ep_map,
        alias_to_deployment_type=dom_map,
        expected_worker_ids=["w0", "w1"],
        expected_workers=[
            {"worker_id": "w0", "pid": 5555, "generation": 1},
            {"worker_id": "w1", "pid": 5556, "generation": 1},
        ],
        routing_probes_by_worker={"w0": w0_bad, "w1": dict(w0_bad)},
        mock_events=[
            {
                "bench_id": "r1",
                "endpoint_alias": "pair-local-0",
                "attempt_seq": 1,
                "status": 200,
                "outcome": "ok",
            }
        ],
        mock_stats={"active_streams": 0, "in_flight": 0},
        logs=[],
        routed_logical_requests=1,
        audit={"accounted": True, "issues": {}, "missing_evidence": []},
    )
    assert ce_spoof["verified"] is False
    assert any("router_class_mismatch:w0" in f for f in ce_spoof["failures"])
    assert any("routing_probe_worker_id_mismatch:w1" in f for f in ce_spoof["failures"])
    assert any("routing_probe_duplicate_pid:w1" in f for f in ce_spoof["failures"])
    assert any("endpoint_set_mismatch:w0" in f for f in ce_spoof["failures"])

    # 2. Missing evidence MUST NEVER be inferred from config (verified=None).
    ce_miss = evaluate_routing_case(
        case=hy_case,
        model_id=BENCH_MODEL_ID,
        endpoint_id_to_alias={},
        alias_to_deployment_type={},
        expected_worker_ids=["w0"],
        routing_probes_by_worker=None,
        mock_events=None,
        mock_stats=None,
        logs=None,
        routed_logical_requests=None,
        audit=None,
    )
    assert ce_miss["verified"] is None
    assert {
        "missing_routing_probe_snapshots",
        "missing_mock_events",
        "missing_api_logs",
        "missing_reconciliation_audit",
    } <= set(ce_miss["missing_evidence"])

    # 3. 8-candidate RouteWise hedge caps legs at 2, rejects unlabeled non-probe Mock traffic, and rejects inactive w1.
    rw8 = build_routewise_case("differentiated", candidate_count=8, hedge=True)
    ep8 = {f"m:{i}": ep.alias for i, ep in enumerate(rw8.endpoints)}
    dom8 = {ep.alias: ep.deployment_type for ep in rw8.endpoints}
    rw8_extra = {
        "routewise": {
            "candidate_count": 8,
            "candidate_endpoints": sorted(ep8),
            "latency_hedge_mode": "probability_target",
            "active_concurrency_slots": 0,
        }
    }
    ce_rw8 = evaluate_routing_case(
        case=rw8,
        model_id=BENCH_MODEL_ID,
        endpoint_id_to_alias=ep8,
        alias_to_deployment_type=dom8,
        expected_worker_ids=["w0", "w1"],
        routing_probes_by_worker={
            "w0": _worker_probe(
                "w0",
                9001,
                "RouteWiseRouter",
                ep8,
                dom8,
                extra_model=rw8_extra,
                counters={
                    "routewise": {
                        "solves": 2,
                        "commits": 3,
                        "terminal_releases": 3,
                        "active_reservations": 0,
                        "unmatched_releases": 0,
                        "hedge_triggered": 1,
                        "probe_attempts": 8,
                        "probe_ok": 8,
                        "probe_ok_by_endpoint": dict.fromkeys(ep8, 1),
                    }
                },
            ),
            "w1": _worker_probe(
                "w1",
                9002,
                "RouteWiseRouter",
                ep8,
                dom8,
                extra_model=rw8_extra,
                counters={
                    "routewise": {
                        "solves": 0,
                        "commits": 0,
                        "terminal_releases": 0,
                        "active_reservations": 0,
                        "unmatched_releases": 0,
                        "hedge_triggered": 0,
                        "probe_attempts": 0,
                        "probe_ok": 0,
                        "probe_ok_by_endpoint": {},
                    }
                },
            ),
        },
        mock_events=[
            _mock_ev("", "rw-primary-slow", is_probe=False),
            _mock_ev(
                "h1",
                "rw-primary-slow",
                seq=1,
                status=499,
                outcome="cancelled",
                received_unix_us=100,
                end_us=60,
            ),
            _mock_ev("h1", "rw-backup-fast", seq=2, received_unix_us=120, end_us=10),
            _mock_ev(
                "h1",
                "rw-extra-2",
                seq=3,
                status=499,
                outcome="cancelled",
                received_unix_us=125,
                end_us=10,
            ),
        ],
        mock_stats={"active_streams": 0, "in_flight": 0},
        logs=[],
        routed_logical_requests=2,
        audit={"accounted": True, "issues": {}, "missing_evidence": []},
    )
    assert ce_rw8["verified"] is False
    assert "mock_unlabeled_non_probe_requests=1" in ce_rw8["failures"]
    assert "mock_unexpected_excess_attempt_legs=1" in ce_rw8["failures"]
    assert "worker_zero_routing_activity:w1" in ce_rw8["failures"]

    # 4. Non-hedge Fixed routing rejects A 200 -> B 503 AND extra double 200/ok.
    fx_case = build_fixed_paired_case("differentiated", with_fallback=True)
    fx_ep, fx_dom = (
        {"m:0": "pair-local-0", "m:1": "pair-cloud-0"},
        {"pair-local-0": "self_hosted", "pair-cloud-0": "provider_api"},
    )
    ce_non_hedge = evaluate_routing_case(
        case=fx_case,
        model_id=BENCH_MODEL_ID,
        endpoint_id_to_alias=fx_ep,
        alias_to_deployment_type=fx_dom,
        expected_worker_ids=["w0"],
        routing_probes_by_worker={
            "w0": _worker_probe(
                "w0", 1201, "FixedRouter", fx_ep, fx_dom, counters={"fixed": {"selection_calls": 2}}
            )
        },
        mock_events=[
            _mock_ev("f1", "pair-local-0", seq=1, received_unix_us=100, end_us=10),
            _mock_ev(
                "f1",
                "pair-cloud-0",
                seq=2,
                status=503,
                outcome="http_error",
                received_unix_us=200,
                end_us=10,
            ),
            _mock_ev("f2", "pair-local-0", seq=1, received_unix_us=300, end_us=10),
            _mock_ev("f2", "pair-cloud-0", seq=2, received_unix_us=400, end_us=10),
        ],
        mock_stats={"active_streams": 0, "in_flight": 0},
        logs=[
            {
                "client": "f1",
                "endpoint_id": "m:0",
                "fallback": True,
                "failed_attempts": [{"e": "x"}],
            },
            {"client": "f2", "endpoint_id": "m:1"},
        ],
        client_records=[
            {"id": "f1", "status": 200, "result": "ok", "winner_source": "pair-local-0"},
            {"id": "f2", "status": 200, "result": "ok", "winner_source": "pair-cloud-0"},
        ],
        routed_logical_requests=2,
        audit={"accounted": True, "issues": {}, "missing_evidence": []},
    )
    assert ce_non_hedge["verified"] is False
    assert "non_hedge_terminal_attempt_not_ok=1" in ce_non_hedge["failures"]
    assert "non_hedge_unexpected_multi_ok=1" in ce_non_hedge["failures"]

    # 5. Equalized RouteWise legitimately allows cloud-only selection after probes (no policy conflict).
    rw_eq = build_routewise_case("equalized", candidate_count=2, hedge=False, with_fallback=False)
    rw_ep, rw_dom = (
        {"m:1": "rw-ep-0", "m:2": "rw-ep-1"},
        {"rw-ep-0": "self_hosted", "rw-ep-1": "provider_api"},
    )
    eq_ok = evaluate_routing_case(
        case=rw_eq,
        model_id=BENCH_MODEL_ID,
        endpoint_id_to_alias=rw_ep,
        alias_to_deployment_type=rw_dom,
        expected_worker_ids=["w0"],
        routing_probes_by_worker={
            "w0": _worker_probe(
                "w0",
                8001,
                "RouteWiseRouter",
                rw_ep,
                rw_dom,
                extra_model={
                    "routewise": {
                        "candidate_count": 2,
                        "candidate_endpoints": sorted(rw_ep),
                        "latency_hedge_mode": "disabled",
                        "active_concurrency_slots": 0,
                    }
                },
                counters={
                    "routewise": {
                        "solves": 2,
                        "commits": 2,
                        "terminal_releases": 2,
                        "active_reservations": 0,
                        "unmatched_releases": 0,
                        "probe_attempts": 2,
                        "probe_ok": 2,
                        "probe_ok_by_endpoint": {"m:1": 1, "m:2": 1},
                    }
                },
            )
        },
        mock_events=[
            _mock_ev("", "rw-ep-0", is_probe=True),
            _mock_ev("", "rw-ep-1", is_probe=True),
            _mock_ev("r1", "rw-ep-1"),
            _mock_ev("r2", "rw-ep-1"),
        ],
        mock_stats={"active_streams": 0, "in_flight": 0},
        logs=[{"client": "r1", "endpoint_id": "m:2"}, {"client": "r2", "endpoint_id": "m:2"}],
        pre_window_probe_results={"w0": _probe_rows(["m:1", "m:2"])},
        routed_logical_requests=2,
        audit={"accounted": True, "issues": {}, "missing_evidence": []},
    )
    assert eq_ok["verified"] is True, eq_ok


# ---------------------------------------------------------------------------
# 5. Real Loopback Go Mock, RouteWise (Hedge + 503 Re-solve), Fixed/Hybrid, & Nimbus UDS
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_go_engine_catches_spliced_stream_across_endpoints(tmp_path: Path) -> None:
    """Go mixed client MUST reject contiguous 0..5 frames spliced from two distinct source tags."""

    class _SplicingHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            _ = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.end_headers()
            for idx in range(6):
                src = "ep-primary" if idx < 3 else "ep-backup"
                chunk = {
                    "id": "s",
                    "object": "chat.completion.chunk",
                    "created": 0,
                    "model": BENCH_MODEL_ID,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": f"{{src:{src}}}[{idx:06d}]"},
                            "finish_reason": None,
                        }
                    ],
                }
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(
                f"data: {json.dumps({'id': 's', 'object': 'chat.completion.chunk', 'created': 0, 'model': BENCH_MODEL_ID, 'choices': [], 'usage': {'prompt_tokens': 16, 'completion_tokens': 6, 'total_tokens': 22}})}\n\n".encode()
            )
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _SplicingHandler)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        with _compiled_engine(tmp_path) as engine_bin:
            long_rec = tmp_path / "splice-long.json"
            proc = subprocess.run(
                [
                    str(engine_bin),
                    "mixed",
                    "--url",
                    f"http://127.0.0.1:{srv.server_address[1]}",
                    "--model",
                    BENCH_MODEL_ID,
                    "--prefix",
                    "sp1",
                    "--long-concurrency",
                    "1",
                    "--long-frames",
                    "6",
                    "--long-ttft-ms",
                    "5",
                    "--long-frame-interval-ms",
                    "0",
                    "--short-rate",
                    "0",
                    "--ramp-sec",
                    "0",
                    "--duration-sec",
                    "0.2",
                    "--drain-timeout-sec",
                    "5",
                    "--long-records-file",
                    str(long_rec),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            rep = json.loads(proc.stdout)
            assert rep["long"]["integrity"]["spliced_streams"] >= 1
            recs = json.loads(long_rec.read_text(encoding="utf-8"))
            assert recs and all(
                r["spliced"] is True
                and r["result"] == "corrupt"
                and r["source_tags"] == ["ep-backup", "ep-primary"]
                for r in recs
            )
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.unit
def test_real_fixed_and_hybrid_paired_fallback_against_go_multi_endpoint_mock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real FixedRouter and HybridRouter prove reachability and actual cross-domain fallback."""
    from routing.hybrid import HybridRouter
    from routing.routers import FixedRouter
    from serving.http import AsyncHTTPClient

    monkeypatch.setenv("BENCH_UPSTREAM_API_KEY", "bench-test-key")
    fx_case = build_fixed_paired_case("differentiated", with_fallback=True)
    hy_case = build_hybrid_paired_case("differentiated", with_fallback=True)

    with _compiled_engine(tmp_path) as engine_bin, ResourceScope() as scope:
        _, mock_ctrl_url, bound_urls = _start_multi_endpoint_mock(
            engine_bin,
            tmp_path,
            fx_case,
            default_ttft_ms=5.0,
            default_interval_ms=5.0,
            default_frames=2,
            scope=scope,
        )

        async def _drive(
            case: Any, expected_type: type[Any]
        ) -> tuple[dict[str, Any], dict[str, Any]]:
            router, route_table, seeded = _build_production_router_for_case(
                case, endpoint_urls=bound_urls
            )
            assert isinstance(router, expected_type)
            client = _live_probe_client(router, route_table, case.strategy)
            _http_json(f"{mock_ctrl_url}/__mock__/reset", method="POST")
            logs: list[dict[str, Any]] = []
            try:
                for idx in range(16):
                    bid = f"{case.strategy}-pair-{idx}"
                    resp = await router.chat_completion(
                        BENCH_MODEL_ID,
                        [
                            {
                                "role": "user",
                                "content": f"[bench_id:{bid}][plan:short][ttft_ms:5.000] pair",
                            }
                        ],
                        request_id=f"srv-{bid}",
                    )
                    rt = resp.get("_routing") or {}
                    logs.append(
                        {
                            "client": bid,
                            "endpoint_id": rt.get("endpoint_id"),
                            "fallback": rt.get("fallback"),
                            "failed_attempts": rt.get("failed_attempts"),
                            "routing_backend": rt.get("backend"),
                        }
                    )
            finally:
                await AsyncHTTPClient.shared().close()
            snap = client.get("/__bench__/routing").json()
            uninstall_routing_probe()
            ev = evaluate_routing_case(
                case=case,
                model_id=BENCH_MODEL_ID,
                endpoint_id_to_alias=seeded.endpoint_id_to_alias,
                alias_to_deployment_type=seeded.alias_to_deployment_type,
                expected_worker_ids=["w0"],
                routing_probes_by_worker={"w0": snap},
                mock_events=_http_json(f"{mock_ctrl_url}/__mock__/events?after=0")["events"],
                mock_stats=_http_json(f"{mock_ctrl_url}/__mock__/stats"),
                logs=logs,
                routed_logical_requests=16,
                audit={"accounted": True, "issues": {}, "missing_evidence": []},
            )
            return ev, snap

        fx_ev, _ = asyncio.run(_drive(fx_case, FixedRouter))
        assert fx_ev["verified"] is True and fx_ev["traffic"]["upstream_amplification"] > 1.0
        hy_ev, _ = asyncio.run(_drive(hy_case, HybridRouter))
        assert hy_ev["verified"] is True
        assert hy_ev["log_attribution"]["hybrid_cross_domain_fallbacks"] >= 1
        assert hy_ev["log_attribution"]["hybrid_backends"].get("local", 0) >= 1
        assert hy_ev["log_attribution"]["hybrid_backends"].get("cloud", 0) >= 1


@pytest.mark.unit
def test_real_routewise_hedge_and_active_probes_against_go_multi_endpoint_mock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real RouteWiseRouter + live probe + Go multi-endpoint Mock proves probes, 2-leg hedge & release."""
    from serving.http import AsyncHTTPClient

    monkeypatch.setenv("BENCH_UPSTREAM_API_KEY", "bench-test-key")
    case = build_routewise_case("differentiated", candidate_count=2, hedge=True, trigger_probe=True)

    with _compiled_engine(tmp_path) as engine_bin, ResourceScope() as scope:
        _, mock_ctrl_url, bound_urls = _start_multi_endpoint_mock(
            engine_bin,
            tmp_path,
            case,
            default_ttft_ms=50.0,
            default_interval_ms=10.0,
            default_frames=4,
            scope=scope,
        )
        rw_router, rw_table, seeded = _build_production_router_for_case(
            case, endpoint_urls=bound_urls
        )
        client = _live_probe_client(rw_router, rw_table, "routewise")

        async def _drive() -> dict[str, Any]:
            await rw_router.start()
            try:
                probe_res = await rw_router.run_probe_once(model_id=BENCH_MODEL_ID, idle_only=False)
                assert len(probe_res) == 2 and all(r.ok for r in probe_res)
                pre_probe = [
                    {
                        "model_id": r.model_id,
                        "endpoint_id": r.endpoint_id,
                        "ok": bool(r.ok),
                        "ttft_ms": r.ttft_ms,
                        "error": r.error,
                    }
                    for r in probe_res
                ]
                chunks_text: list[str] = []
                routing_meta: dict[str, Any] = {}
                async for ch in rw_router.stream_chat_completion(
                    BENCH_MODEL_ID,
                    [
                        {
                            "role": "user",
                            "content": "[bench_id:rw-hedge-stream-1][plan:long][frames:4][interval_ms:10.000] hedge",
                        }
                    ],
                    request_id="srv-hedge-1",
                ):
                    if isinstance(ch, dict):
                        if isinstance(ch.get("_routing"), dict):
                            routing_meta.update(ch["_routing"])
                        for c in ch.get("choices") or ():
                            if (c.get("delta") or {}).get("content"):
                                chunks_text.append(c["delta"]["content"])
                await asyncio.sleep(0.15)
                return {
                    "text": "".join(chunks_text),
                    "routing": routing_meta,
                    "pre_probe": pre_probe,
                }
            finally:
                await rw_router.stop()
                await AsyncHTTPClient.shared().close()

        res = asyncio.run(_drive())
        assert res["text"] == "".join(f"{{src:rw-backup-fast}}[{i:06d}]" for i in range(4))
        rw_meta = res["routing"].get("routewise") or {}
        assert rw_meta.get("hedge_triggered") is True and rw_meta.get("hedge_winner") == "backup"

        snap = client.get("/__bench__/routing").json()
        rw_cnt = snap["counters"]["routewise"]
        assert (
            rw_cnt["commits"] == 2
            and rw_cnt["terminal_releases"] == 2
            and rw_cnt["active_reservations"] == 0
        )
        assert rw_cnt["probe_ok"] == 2 and set(rw_cnt["probe_ok_by_endpoint"]) == set(
            seeded.endpoint_id_to_alias
        )

        ev_res = evaluate_routing_case(
            case=case,
            model_id=BENCH_MODEL_ID,
            endpoint_id_to_alias=seeded.endpoint_id_to_alias,
            alias_to_deployment_type=seeded.alias_to_deployment_type,
            expected_worker_ids=["w0"],
            expected_workers=[{"worker_id": "w0", "pid": snap["pid"], "generation": 1}],
            routing_probes_by_worker={"w0": snap},
            mock_events=_http_json(f"{mock_ctrl_url}/__mock__/events?after=0")["events"],
            mock_stats=_http_json(f"{mock_ctrl_url}/__mock__/stats"),
            logs=[
                {
                    "client": "rw-hedge-stream-1",
                    "endpoint_id": seeded.alias_to_endpoint_id["rw-backup-fast"],
                    "routewise_meta": rw_meta,
                }
            ],
            client_records=[
                {
                    "id": "rw-hedge-stream-1",
                    "worker_index": 0,
                    "status": 200,
                    "result": "ok",
                    "winner_source": "rw-backup-fast",
                    "source_tags": ["rw-backup-fast"],
                    "spliced": False,
                }
            ],
            pre_window_probe_results={"w0": res["pre_probe"]},
            routed_logical_requests=1,
            audit={"accounted": True, "issues": {}, "missing_evidence": []},
        )
        assert ev_res["verified"] is True and ev_res["traffic"]["upstream_amplification"] == 2.0


@pytest.mark.unit
def test_real_routewise_503_fallback_records_re_solves_via_live_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real RouteWiseRouter 503 primary failure triggers _select_decision(model, ctx, trace) -> re_solves >= 1."""
    from serving.http import AsyncHTTPClient

    monkeypatch.setenv("BENCH_UPSTREAM_API_KEY", "bench-test-key")
    case = build_routewise_case(
        "differentiated", candidate_count=2, hedge=False, with_fallback=True, trigger_probe=True
    )

    with _compiled_engine(tmp_path) as engine_bin, ResourceScope() as scope:
        _, mock_ctrl_url, bound_urls = _start_multi_endpoint_mock(
            engine_bin,
            tmp_path,
            case,
            default_ttft_ms=10.0,
            default_interval_ms=5.0,
            default_frames=2,
            scope=scope,
        )
        rw_router, rw_table, seeded = _build_production_router_for_case(
            case, endpoint_urls=bound_urls
        )
        client = _live_probe_client(rw_router, rw_table, "routewise")

        async def _drive() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
            await rw_router.start()
            try:
                probe_res = await rw_router.run_probe_once(model_id=BENCH_MODEL_ID, idle_only=False)
                pre_probe = [
                    {
                        "model_id": r.model_id,
                        "endpoint_id": r.endpoint_id,
                        "ok": bool(r.ok),
                        "ttft_ms": r.ttft_ms,
                        "error": r.error,
                    }
                    for r in probe_res
                ]
                logs = []
                for idx in range(6):
                    bid = f"rw-fb-{idx}"
                    resp = await rw_router.chat_completion(
                        BENCH_MODEL_ID,
                        [
                            {
                                "role": "user",
                                "content": f"[bench_id:{bid}][plan:short][ttft_ms:5.000] fb",
                            }
                        ],
                        request_id=f"srv-{bid}",
                    )
                    rt = resp.get("_routing") or {}
                    logs.append(
                        {
                            "client": bid,
                            "endpoint_id": rt.get("endpoint_id"),
                            "fallback": rt.get("fallback"),
                            "failed_attempts": rt.get("failed_attempts"),
                        }
                    )
                return logs, pre_probe
            finally:
                await rw_router.stop()
                await AsyncHTTPClient.shared().close()

        logs, pre_probe = asyncio.run(_drive())
        snap = client.get("/__bench__/routing").json()
        rw_cnt = snap["counters"]["routewise"]
        assert (
            rw_cnt["re_solves"] >= 1
            and rw_cnt["terminal_releases"] == rw_cnt["commits"]
            and rw_cnt["active_reservations"] == 0
        )
        ev_res = evaluate_routing_case(
            case=case,
            model_id=BENCH_MODEL_ID,
            endpoint_id_to_alias=seeded.endpoint_id_to_alias,
            alias_to_deployment_type=seeded.alias_to_deployment_type,
            expected_worker_ids=["w0"],
            routing_probes_by_worker={"w0": snap},
            mock_events=_http_json(f"{mock_ctrl_url}/__mock__/events?after=0")["events"],
            mock_stats=_http_json(f"{mock_ctrl_url}/__mock__/stats"),
            logs=logs,
            pre_window_probe_results={"w0": pre_probe},
            routed_logical_requests=6,
            audit={"accounted": True, "issues": {}, "missing_evidence": []},
        )
        assert ev_res["verified"] is True, ev_res


@pytest.mark.unit
def test_real_nimbus_uds_three_paths_and_order_independence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real independent Nimbus UDS process proves admit_all, W2-stable decline_50, tool_bypass & disconnect leaks."""
    from llm_nimbus.server.leases import Acquire, encode, read_payload

    from serving.adapters.nimbus_lease import close_nimbus_lease_clients
    from serving.http import AsyncHTTPClient

    monkeypatch.setenv("BENCH_UPSTREAM_API_KEY", "bench-test-key")

    # Deterministic decline_50 independent of W=2 arrival order.
    sim_a, sim_b = NimbusLeaseSimulator(mode="decline_50"), NimbusLeaseSimulator(mode="decline_50")
    ids = ["rt1-S-0-0", "rt1-S-0-1", "rt1-S-0-2", "rt1-S-0-3", "rt1-L-s0-1", "rt1-L-s1-1"]
    dec_fwd = {b: sim_a._should_decline(_stable_request_ordinal(b, i)) for i, b in enumerate(ids)}
    dec_rev = {
        b: sim_b._should_decline(_stable_request_ordinal(b, i)) for i, b in enumerate(reversed(ids))
    }
    assert dec_fwd == dec_rev and sum(dec_fwd.values()) == 3

    case_admit = build_nimbus_case("differentiated", mode="admit_all")
    case_decline = build_nimbus_case("differentiated", mode="decline_50")
    case_bypass = build_nimbus_case("differentiated", mode="tool_bypass")

    with (
        _compiled_engine(tmp_path) as engine_bin,
        tempfile.TemporaryDirectory(prefix="hi-nb-") as uds_dir_str,
        ResourceScope() as scope,
    ):
        _, mock_ctrl_url, bound_urls = _start_multi_endpoint_mock(
            engine_bin,
            tmp_path,
            case_admit,
            default_ttft_ms=10.0,
            default_interval_ms=5.0,
            default_frames=3,
            scope=scope,
        )
        _, nimbus_sock, nimbus_ctrl_url = start_nimbus_simulator(
            tmpdir=Path(uds_dir_str),
            mode="admit_all",
            decline_reason="declined_at_arrival",
            decline_every=2,
            scope=scope,
        )
        nb_router, nb_table, seeded = _build_production_router_for_case(
            case_admit, endpoint_urls=bound_urls, nimbus_socket_path=nimbus_sock
        )
        client = _live_probe_client(nb_router, nb_table, "nimbus")

        def _snap_pair() -> dict[str, Any]:
            return {
                "nimbus_stats": _http_json(f"{nimbus_ctrl_url}/__nimbus__/stats"),
                "nimbus_events": _http_json(f"{nimbus_ctrl_url}/__nimbus__/events")["events"],
                "mock_stats": _http_json(f"{mock_ctrl_url}/__mock__/stats"),
                "mock_events": _http_json(f"{mock_ctrl_url}/__mock__/events?after=0")["events"],
                "probe": client.get("/__bench__/routing").json(),
            }

        def _reset_mode(mode: str) -> None:
            _http_json(f"{mock_ctrl_url}/__mock__/reset", method="POST")
            _http_json(f"{nimbus_ctrl_url}/__nimbus__/config", method="POST", body={"mode": mode})
            _http_json(f"{nimbus_ctrl_url}/__nimbus__/reset", method="POST")
            client.post("/__bench__/routing/reset")

        async def _drive_all() -> dict[str, Any]:
            await nb_router.start()
            try:
                out: dict[str, Any] = {}
                # Path 1: admit_all (stream + short JSON)
                _reset_mode("admit_all")
                chunks: list[str] = []
                async for ch in nb_router.stream_chat_completion(
                    BENCH_MODEL_ID,
                    [
                        {
                            "role": "user",
                            "content": "[bench_id:nb-s1][plan:long][frames:3][interval_ms:5.000] hi",
                        }
                    ],
                    request_id="req-s1",
                ):
                    if isinstance(ch, dict):
                        chunks.extend(
                            (c.get("delta") or {}).get("content", "")
                            for c in (ch.get("choices") or ())
                        )
                assert "".join(chunks) == "".join(
                    f"{{src:nimbus-local-sglang}}[{i:06d}]" for i in range(3)
                )
                short_resp = await nb_router.chat_completion(
                    BENCH_MODEL_ID,
                    [{"role": "user", "content": "[bench_id:nb-j1][plan:short][ttft_ms:5.000] hi"}],
                    request_id="req-j1",
                )
                assert (
                    short_resp["choices"][0]["message"]["content"]
                    == "{src:nimbus-local-sglang}[000000]"
                )
                await asyncio.sleep(0.05)
                out["admit_all"] = _snap_pair()

                # Path 2: decline_50 -> cloud offload
                _reset_mode("decline_50")
                dec_logs = []
                for idx in range(6):
                    bid = f"nb-dec-{idx}"
                    resp = await nb_router.chat_completion(
                        BENCH_MODEL_ID,
                        [
                            {
                                "role": "user",
                                "content": f"[bench_id:{bid}][plan:short][ttft_ms:5.000] dec",
                            }
                        ],
                        request_id=f"req-d-{idx}",
                    )
                    rt = resp.get("_routing") or {}
                    dec_logs.append(
                        {
                            "client": bid,
                            "endpoint_id": rt.get("endpoint_id"),
                            "offload": rt.get("offload"),
                            "nimbus_meta": rt.get("nimbus"),
                        }
                    )
                await asyncio.sleep(0.05)
                out["decline_50"] = {**_snap_pair(), "logs": dec_logs}

                # Path 3: forced tool_choice bypass (stream + non-stream, Acquire==0)
                _reset_mode("tool_bypass")
                tools = [
                    {
                        "type": "function",
                        "function": {
                            "name": "bench_lookup",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                ]
                forced_tc = {"type": "function", "function": {"name": "bench_lookup"}}
                bp_logs, bp_recs = [], []
                for idx in range(4):
                    bid, use_stream = f"nb-tc-{idx}", (idx % 2) == 1
                    rt: dict[str, Any] = {}
                    if use_stream:
                        async for ch in nb_router.stream_chat_completion(
                            BENCH_MODEL_ID,
                            [
                                {
                                    "role": "user",
                                    "content": f"[bench_id:{bid}][plan:short][frames:1][interval_ms:0.000] tc",
                                }
                            ],
                            request_id=f"req-tc-{idx}",
                            tools=tools,
                            tool_choice=forced_tc,
                        ):
                            if isinstance(ch, dict) and isinstance(ch.get("_routing"), dict):
                                rt.update(ch["_routing"])
                    else:
                        rt = (
                            await nb_router.chat_completion(
                                BENCH_MODEL_ID,
                                [
                                    {
                                        "role": "user",
                                        "content": f"[bench_id:{bid}][plan:short][ttft_ms:5.000] tc",
                                    }
                                ],
                                request_id=f"req-tc-{idx}",
                                tools=tools,
                                tool_choice=forced_tc,
                            )
                        ).get("_routing") or {}
                    ep_al = seeded.endpoint_id_to_alias[str(rt.get("endpoint_id"))]
                    bp_logs.append(
                        {
                            "client": bid,
                            "endpoint_id": rt.get("endpoint_id"),
                            "offload": rt.get("offload"),
                            "nimbus_meta": rt.get("nimbus"),
                        }
                    )
                    bp_recs.append(
                        {
                            "id": bid,
                            "status": 200,
                            "result": "ok",
                            "stream": use_stream,
                            "winner_source": ep_al,
                            "source_tags": [ep_al],
                            "spliced": False,
                        }
                    )
                await asyncio.sleep(0.05)
                out["tool_bypass"] = {**_snap_pair(), "logs": bp_logs, "records": bp_recs}

                # Path 4: disconnect without Complete/Release -> explicit disconnected_leaked_leases == 1
                _reset_mode("admit_all")
                reader, writer = await asyncio.open_unix_connection(str(nimbus_sock))
                _ = await read_payload(reader)
                writer.write(
                    encode(
                        Acquire(
                            seq=1,
                            caller_request_id="leak-1",
                            messages=[{"role": "user", "content": "[bench_id:nb-leak-1] hi"}],
                            max_tokens=16,
                            elapsed_ms=1.0,
                            remote_ttft_ms=50.0,
                        )
                    )
                )
                await writer.drain()
                _ = await read_payload(reader)
                writer.close()
                await writer.wait_closed()
                await asyncio.sleep(0.05)
                out["leak_stats"] = _http_json(f"{nimbus_ctrl_url}/__nimbus__/stats")
                return out
            finally:
                await nb_router.stop()
                await close_nimbus_lease_clients()
                await AsyncHTTPClient.shared().close()

        out = asyncio.run(_drive_all())
        assert out["leak_stats"]["disconnected_leaked_leases"] == 1

        for case_obj, key, n_req in (
            (case_admit, "admit_all", 2),
            (case_decline, "decline_50", 6),
            (case_bypass, "tool_bypass", 4),
        ):
            p = out[key]
            ev = evaluate_routing_case(
                case=case_obj,
                model_id=BENCH_MODEL_ID,
                endpoint_id_to_alias=seeded.endpoint_id_to_alias,
                alias_to_deployment_type=seeded.alias_to_deployment_type,
                expected_worker_ids=["w0"],
                routing_probes_by_worker={"w0": p["probe"]},
                mock_events=p["mock_events"],
                mock_stats=p["mock_stats"],
                logs=p.get("logs", []),
                client_records=p.get("records"),
                routed_logical_requests=n_req,
                audit={"accounted": True, "issues": {}, "missing_evidence": []},
                nimbus_stats=p["nimbus_stats"],
                nimbus_events=p["nimbus_events"],
                bypass_results=p.get("records"),
            )
            assert ev["verified"] is True, (key, ev)
        assert out["decline_50"]["nimbus_stats"]["admitted_total"] == 3
        assert out["decline_50"]["nimbus_stats"]["declined_total"] == 3
        assert out["tool_bypass"]["nimbus_stats"]["acquires_total"] == 0


@pytest.mark.unit
def test_leg_timing_bounds_valid_zero_and_cross_leg_order() -> None:
    """Winner legs MUST satisfy 0 <= first_content_us <= end_us, preserve valid 0 us, and never clamp impossible cancel order to 0."""
    # 1. Counterexample: first_content_us (60_000) > end_us (15_000) on both winners MUST fail and yield None cancel delay.
    bad_fc = _clean_w2_hedge_inputs()
    bad_fc["mock_events"][5]["first_content_us"] = 60_000
    bad_fc["mock_events"][7]["first_content_us"] = 60_000
    r_bad_fc = evaluate_routing_case(**bad_fc)
    assert r_bad_fc["verified"] is False
    assert "mock_invalid_leg_timings=2" in r_bad_fc["failures"]
    assert "routewise_hedge_per_id_mismatch=2" in r_bad_fc["failures"]
    assert r_bad_fc["multi_attempt"]["loser_cancel_ms_avg"] is None

    # 2. Counterexample: cross-leg impossible cancel order (loser ends at 125_000 < winner first_content at 130_000).
    bad_order = _clean_w2_hedge_inputs()
    bad_order["mock_events"][4]["end_us"] = 25_000
    bad_order["mock_events"][5]["first_content_us"] = 10_000
    bad_order["mock_events"][5]["end_us"] = 15_000
    r_bad_order = evaluate_routing_case(**bad_order)
    assert r_bad_order["verified"] is False
    assert "mock_invalid_leg_timings=1" in r_bad_order["failures"]
    assert "routewise_hedge_per_id_mismatch=1" in r_bad_order["failures"]

    # 3. Positive: legitimate 0 us (first_content_us=0, end_us=0) MUST NOT be dropped by `or -1`.
    zero_ok = _clean_w2_hedge_inputs()
    for idx in (5, 7):
        zero_ok["mock_events"][idx]["first_content_us"] = 0
        zero_ok["mock_events"][idx]["end_us"] = 0
    for idx in (4, 6):
        zero_ok["mock_events"][idx]["end_us"] = 25_000
    r_zero = evaluate_routing_case(**zero_ok)
    assert r_zero["verified"] is True, r_zero
    assert r_zero["multi_attempt"]["loser_cancel_ms_avg"] == 5.0


@pytest.mark.unit
def test_non_hedge_retry_timing_overwrite_regression() -> None:
    """Non-hedge 503 -> 200 retry needs no overlap, but missing received_unix_us=0 or duplicate (received, end) MUST fail."""
    ok_res = _fixed_503_retry_eval(
        "r1",
        {"received_unix_us": 100_000, "first_content_us": -1, "end_us": 5_000},
        {"received_unix_us": 110_000, "first_content_us": 2_000, "end_us": 15_000},
    )
    assert ok_res["verified"] is True, ok_res
    assert ok_res["multi_attempt"]["overlapping_multi_leg_requests"] == 0
    assert ok_res["multi_attempt"]["timing_overwrite_errors"] == 0

    bad_zero_recv = _fixed_503_retry_eval(
        "r1",
        {"received_unix_us": 100_000, "first_content_us": -1, "end_us": 5_000},
        {"received_unix_us": 0, "first_content_us": 2_000, "end_us": 15_000},
    )
    assert bad_zero_recv["verified"] is False
    assert "mock_multi_attempt_timing_overwritten=1" in bad_zero_recv["failures"]

    bad_cloned = _fixed_503_retry_eval(
        "r1",
        {"received_unix_us": 100_000, "first_content_us": -1, "end_us": 5_000},
        {"received_unix_us": 100_000, "first_content_us": 2_000, "end_us": 5_000},
    )
    assert bad_cloned["verified"] is False
    assert "mock_multi_attempt_timing_overwritten=1" in bad_cloned["failures"]


@pytest.mark.unit
def test_paired_worker_weights_and_domain_scopes_verified_by_alias() -> None:
    """Verify per-worker normalized weights and expected domain scopes by alias across ephemeral ports."""
    dom_map = {"pair-local-0": "self_hosted", "pair-cloud-0": "provider_api"}
    fx_case = build_fixed_paired_case("equalized", with_fallback=False)
    hy_case = build_hybrid_paired_case("equalized", with_fallback=False)
    fx_ep = {"bench-model:local-41001": "pair-local-0", "bench-model:cloud-41002": "pair-cloud-0"}
    hy_ep = {"bench-model:local-52001": "pair-local-0", "bench-model:cloud-52002": "pair-cloud-0"}

    def _eval_pair(
        case_obj: Any,
        router_cls: str,
        ep_map: dict[str, str],
        *,
        w0_weights: dict[str, float] | None = None,
        w1_weights: dict[str, float] | None = None,
        swap_w1_scope: bool = False,
    ) -> dict[str, Any]:
        loc_eid = next(k for k, v in ep_map.items() if v == "pair-local-0")
        cld_eid = next(k for k, v in ep_map.items() if v == "pair-cloud-0")

        def _hy_extra(swap: bool) -> dict[str, Any]:
            if router_cls != "HybridRouter":
                return {}
            return {
                "hybrid": {
                    "local_scope": [cld_eid] if swap else [loc_eid],
                    "cloud_scope": [loc_eid] if swap else [cld_eid],
                    "scopes_disjoint": True,
                }
            }

        cnt = (
            {"fixed": {"selection_calls": 2}}
            if router_cls == "FixedRouter"
            else {"hybrid": {"decisions": 2, "backend_counts": {"local": 1, "cloud": 1}}}
        )
        return evaluate_routing_case(
            case=case_obj,
            model_id=BENCH_MODEL_ID,
            endpoint_id_to_alias=ep_map,
            alias_to_deployment_type=dom_map,
            expected_worker_ids=["w0", "w1"],
            routing_probes_by_worker={
                "w0": _worker_probe(
                    "w0",
                    1501,
                    router_cls,
                    ep_map,
                    dom_map,
                    weights=w0_weights,
                    counters=cnt,
                    extra_model=_hy_extra(False),
                ),
                "w1": _worker_probe(
                    "w1",
                    1502,
                    router_cls,
                    ep_map,
                    dom_map,
                    weights=w1_weights,
                    counters=cnt,
                    extra_model=_hy_extra(swap_w1_scope),
                ),
            },
            mock_events=[
                _mock_ev(
                    "p1",
                    "pair-local-0",
                    received_unix_us=100_000,
                    first_content_us=5_000,
                    end_us=10_000,
                ),
                _mock_ev(
                    "p2",
                    "pair-cloud-0",
                    received_unix_us=120_000,
                    first_content_us=5_000,
                    end_us=10_000,
                ),
            ],
            mock_stats={"active_streams": 0, "in_flight": 0},
            logs=[
                {"client": "p1", "endpoint_id": loc_eid, "routing_backend": "local"},
                {"client": "p2", "endpoint_id": cld_eid, "routing_backend": "cloud"},
            ],
            client_records=[
                {
                    "id": "p1",
                    "worker_index": 0,
                    "status": 200,
                    "result": "ok",
                    "winner_source": "pair-local-0",
                },
                {
                    "id": "p2",
                    "worker_index": 1,
                    "status": 200,
                    "result": "ok",
                    "winner_source": "pair-cloud-0",
                },
            ],
            routed_logical_requests=2,
            audit={"accounted": True, "issues": {}, "missing_evidence": []},
            trial_context={
                "trial_id": case_obj.case_id,
                "streams": 2,
                "target_rps": 6,
                "repeat_index": 1,
            },
        )

    # Positive: unnormalized 1.0/1.0 matches 0.5/0.5 across different ephemeral ports!
    fx_ok = _eval_pair(
        fx_case,
        "FixedRouter",
        fx_ep,
        w0_weights={"pair-local-0": 1.0, "pair-cloud-0": 1.0},
        w1_weights={"pair-local-0": 1.0, "pair-cloud-0": 1.0},
    )
    hy_ok = _eval_pair(
        hy_case,
        "HybridRouter",
        hy_ep,
        w0_weights={"pair-local-0": 0.5, "pair-cloud-0": 0.5},
        w1_weights={"pair-local-0": 0.5, "pair-cloud-0": 0.5},
    )
    assert fx_ok["verified"] is True, fx_ok
    assert hy_ok["verified"] is True, hy_ok
    suite_ok = summarize_routing_suite([fx_ok, hy_ok])
    assert suite_ok["suite_verified"] is True
    assert suite_ok["paired_comparisons"][0]["pairing_comparable"] is True

    # Counterexample A: w1 weights drifted to 0.9 / 0.1 -> verified=False & not comparable!
    hy_drift = _eval_pair(
        hy_case,
        "HybridRouter",
        hy_ep,
        w0_weights={"pair-local-0": 0.5, "pair-cloud-0": 0.5},
        w1_weights={"pair-local-0": 0.9, "pair-cloud-0": 0.1},
    )
    assert hy_drift["verified"] is False
    assert any(f.startswith("endpoint_weight_mismatch:w1") for f in hy_drift["failures"])
    assert (
        summarize_routing_suite([fx_ok, hy_drift])["paired_comparisons"][0]["pairing_comparable"]
        is False
    )

    # Counterexample B: missing weights on w1 -> missing evidence (verified=None), never verified=True!
    hy_missing_w = _eval_pair(
        hy_case,
        "HybridRouter",
        hy_ep,
        w0_weights={"pair-local-0": 0.5, "pair-cloud-0": 0.5},
        w1_weights={},
    )
    assert hy_missing_w["verified"] is None
    assert "missing_endpoint_weights:w1" in hy_missing_w["missing_evidence"]
    assert (
        summarize_routing_suite([fx_ok, hy_missing_w])["paired_comparisons"][0][
            "pairing_comparable"
        ]
        is False
    )

    # Counterexample C: swapped local_scope/cloud_scope on HybridRouter w1 -> fails both scope assertions!
    hy_swapped = _eval_pair(
        hy_case,
        "HybridRouter",
        hy_ep,
        w0_weights={"pair-local-0": 0.5, "pair-cloud-0": 0.5},
        w1_weights={"pair-local-0": 0.5, "pair-cloud-0": 0.5},
        swap_w1_scope=True,
    )
    assert hy_swapped["verified"] is False
    assert any(f.startswith("hybrid_local_scope_mismatch:w1") for f in hy_swapped["failures"])
    assert any(f.startswith("hybrid_cloud_scope_mismatch:w1") for f in hy_swapped["failures"])
    assert (
        summarize_routing_suite([fx_ok, hy_swapped])["paired_comparisons"][0]["pairing_comparable"]
        is False
    )

    # Counterexample D: swapped local_scope/cloud_scope on NimbusRouter -> fails both scope assertions!
    nb_case = build_nimbus_case("equalized", mode="admit_all")
    nb_ep = {"m:loc": "nimbus-local-sglang", "m:c0": "nimbus-cloud-0", "m:c1": "nimbus-cloud-1"}
    nb_dom = {
        "nimbus-local-sglang": "self_hosted",
        "nimbus-cloud-0": "provider_api",
        "nimbus-cloud-1": "provider_api",
    }
    nb_swapped = evaluate_routing_case(
        case=nb_case,
        model_id=BENCH_MODEL_ID,
        endpoint_id_to_alias=nb_ep,
        alias_to_deployment_type=nb_dom,
        expected_worker_ids=["w0"],
        routing_probes_by_worker={
            "w0": _worker_probe(
                "w0",
                1601,
                "NimbusRouter",
                nb_ep,
                nb_dom,
                counters={"nimbus": {"plans": 1}},
                extra_model={
                    "nimbus": {
                        "local_scope": ["m:c0", "m:c1"],
                        "cloud_scope": ["m:loc"],
                        "scopes_disjoint": True,
                        "route_problems": [],
                    }
                },
            )
        },
        mock_events=[
            _mock_ev(
                "nb1",
                "nimbus-local-sglang",
                rid_present=True,
                rid="r1",
                received_unix_us=100_000,
                first_content_us=5_000,
                end_us=10_000,
            )
        ],
        mock_stats={"active_streams": 0, "in_flight": 0},
        logs=[{"client": "nb1", "endpoint_id": "m:loc"}],
        client_records=[
            {
                "id": "nb1",
                "worker_index": 0,
                "status": 200,
                "result": "ok",
                "winner_source": "nimbus-local-sglang",
            }
        ],
        routed_logical_requests=1,
        audit={"accounted": True, "issues": {}, "missing_evidence": []},
        nimbus_stats={
            "acquires_total": 1,
            "admitted_total": 1,
            "declined_total": 0,
            "completed_total": 1,
            "released_total": 0,
            "active_leases": 0,
            "disconnected_leaked_leases": 0,
            "dropped_events": 0,
        },
        nimbus_events=[
            {
                "bench_id": "nb1",
                "admitted": True,
                "lease_id": "l1",
                "rid": "r1",
                "completed": True,
                "released": False,
                "aborted": False,
            }
        ],
    )
    assert nb_swapped["verified"] is False
    assert any(f.startswith("nimbus_local_scope_mismatch:w0") for f in nb_swapped["failures"])
    assert any(f.startswith("nimbus_cloud_scope_mismatch:w0") for f in nb_swapped["failures"])


@pytest.mark.unit
@pytest.mark.parametrize("strategy", ["fixed", "hybrid"])
def test_fallback_failed_attempts_attribution_by_bench_id(strategy: str) -> None:
    """Per-bench_id fallback checks catch misattributed winner errors, fallback-only logs, and moved failures."""
    case = (
        build_fixed_paired_case("differentiated", with_fallback=True)
        if strategy == "fixed"
        else build_hybrid_paired_case("differentiated", with_fallback=True)
    )
    router_cls = "FixedRouter" if strategy == "fixed" else "HybridRouter"
    ep_map = {"m:0": "pair-local-0", "m:1": "pair-cloud-0"}
    dom_map = {"pair-local-0": "self_hosted", "pair-cloud-0": "provider_api"}
    extra_m = (
        {"hybrid": {"local_scope": ["m:0"], "cloud_scope": ["m:1"], "scopes_disjoint": True}}
        if strategy == "hybrid"
        else {}
    )
    cnt = (
        {"fixed": {"selection_calls": 2}}
        if strategy == "fixed"
        else {"hybrid": {"decisions": 2, "backend_counts": {"local": 1, "cloud": 1}}}
    )
    events = [
        _mock_ev(
            "a",
            "pair-local-0",
            seq=1,
            status=503,
            outcome="http_error",
            received_unix_us=100_000,
            first_content_us=-1,
            end_us=5_000,
        ),
        _mock_ev(
            "a",
            "pair-cloud-0",
            seq=2,
            received_unix_us=110_000,
            first_content_us=3_000,
            end_us=12_000,
        ),
        _mock_ev(
            "b",
            "pair-cloud-0",
            seq=1,
            received_unix_us=150_000,
            first_content_us=3_000,
            end_us=10_000,
        ),
        _mock_ev(
            "c",
            "pair-local-0",
            seq=1,
            received_unix_us=180_000,
            first_content_us=3_000,
            end_us=10_000,
        ),
    ]
    clients = [
        {
            "id": "a",
            "worker_index": 0,
            "status": 200,
            "result": "ok",
            "winner_source": "pair-cloud-0",
        },
        {
            "id": "b",
            "worker_index": 0,
            "status": 200,
            "result": "ok",
            "winner_source": "pair-cloud-0",
        },
        {
            "id": "c",
            "worker_index": 0,
            "status": 200,
            "result": "ok",
            "winner_source": "pair-local-0",
        },
    ]

    def _run(logs: list[dict[str, Any]]) -> dict[str, Any]:
        return evaluate_routing_case(
            case=case,
            model_id=BENCH_MODEL_ID,
            endpoint_id_to_alias=ep_map,
            alias_to_deployment_type=dom_map,
            expected_worker_ids=["w0"],
            routing_probes_by_worker={
                "w0": _worker_probe(
                    "w0", 1701, router_cls, ep_map, dom_map, counters=cnt, extra_model=extra_m
                )
            },
            mock_events=events,
            mock_stats={"active_streams": 0, "in_flight": 0},
            logs=logs,
            client_records=clients,
            routed_logical_requests=3,
            audit={"accounted": True, "issues": {}, "missing_evidence": []},
        )

    base_logs: list[dict[str, Any]] = [
        {
            "client": "a",
            "endpoint_id": "m:1",
            "fallback": True,
            "failed_attempts": [{"endpoint_id": "m:0", "status_code": 503}],
            "routing_backend": "cloud",
        },
        {"client": "b", "endpoint_id": "m:1", "routing_backend": "cloud"},
        {"client": "c", "endpoint_id": "m:0", "routing_backend": "local"},
    ]
    cases: list[tuple[str, list[dict[str, Any]], bool, tuple[str, ...]]] = [
        ("ok", base_logs, True, ()),
        (
            "blame_winner",
            [
                {**base_logs[0], "failed_attempts": [{"endpoint_id": "m:1", "status_code": 503}]},
                base_logs[1],
                base_logs[2],
            ],
            False,
            ("fallback_failed_attempts_mismatch=1",),
        ),
        (
            "moved_to_cloud_only",
            [
                {"client": "a", "endpoint_id": "m:1", "routing_backend": "cloud"},
                {
                    **base_logs[1],
                    "fallback": True,
                    "failed_attempts": [{"endpoint_id": "m:0", "status_code": 503}],
                },
                base_logs[2],
            ],
            False,
            (
                "fallback_failed_attempts_mismatch=1",
                "fallback_spurious_log_attribution=1",
                *(("hybrid_cross_domain_fallback_not_exercised",) if strategy == "hybrid" else ()),
            ),
        ),
        (
            "fallback_flag_only",
            [
                {"client": "a", "endpoint_id": "m:1", "fallback": True, "routing_backend": "cloud"},
                base_logs[1],
                base_logs[2],
            ],
            False,
            ("fallback_failed_attempts_mismatch=1",),
        ),
    ]
    for label, logs, exp_ok, exp_failures in cases:
        res = _run(logs)
        assert res["verified"] is exp_ok, (strategy, label, res)
        for fail in exp_failures:
            assert fail in res["failures"], (strategy, label, res["failures"])


@pytest.mark.unit
@pytest.mark.parametrize(
    ("variant", "log_patch", "exp_ok", "exp_fa_rows"),
    [
        (
            "top_level_ok",
            {
                "failed_attempts": [
                    {"endpoint_id": "m:0", "status_code": 503},
                    {"endpoint_id": "m:1", "status_code": 503},
                ]
            },
            True,
            1,
        ),
        (
            "nested_routewise_meta_ok",
            {
                "routewise_meta": {
                    "failed_attempts": [
                        {"endpoint_id": "m:0", "status_code": 503},
                        {"endpoint_id": "m:1", "status_code": 503},
                    ]
                }
            },
            True,
            1,
        ),
        (
            "partial_missing_one",
            {"failed_attempts": [{"endpoint_id": "m:0", "status_code": 503}]},
            False,
            1,
        ),
    ],
)
def test_routewise_multi_failure_attribution_without_fallback_flag(
    variant: str,
    log_patch: dict[str, Any],
    exp_ok: bool,
    exp_fa_rows: int,
) -> None:
    """RouteWise verifies multiple 503 attempts (top-level or nested routewise_meta) without fallback=True."""
    case = build_routewise_case(
        "differentiated", candidate_count=8, hedge=False, with_fallback=True
    )
    ep_map = {f"m:{i}": ep.alias for i, ep in enumerate(case.endpoints)}
    dom_map = {ep.alias: ep.deployment_type for ep in case.endpoints}
    probe = _worker_probe(
        "w0",
        1801,
        "RouteWiseRouter",
        ep_map,
        dom_map,
        extra_model={
            "routewise": {
                "candidate_count": 8,
                "candidate_endpoints": sorted(ep_map),
                "latency_hedge_mode": "disabled",
                "active_concurrency_slots": 0,
            }
        },
        counters={
            "routewise": {
                "solves": 3,
                "re_solves": 2,
                "commits": 3,
                "terminal_releases": 3,
                "active_reservations": 0,
                "unmatched_releases": 0,
                "probe_attempts": 8,
                "probe_ok": 8,
                "probe_ok_by_endpoint": dict.fromkeys(ep_map, 1),
            }
        },
    )
    mock_evs = [
        *[_mock_ev("", ep.alias, is_probe=True) for ep in case.endpoints],
        _mock_ev(
            "rw1",
            ep_map["m:0"],
            seq=1,
            status=503,
            outcome="http_error",
            received_unix_us=100_000,
            first_content_us=-1,
            end_us=5_000,
        ),
        _mock_ev(
            "rw1",
            ep_map["m:1"],
            seq=2,
            status=503,
            outcome="http_error",
            received_unix_us=110_000,
            first_content_us=-1,
            end_us=5_000,
        ),
        _mock_ev(
            "rw1",
            ep_map["m:2"],
            seq=3,
            received_unix_us=120_000,
            first_content_us=4_000,
            end_us=10_000,
        ),
    ]
    res = evaluate_routing_case(
        case=case,
        model_id=BENCH_MODEL_ID,
        endpoint_id_to_alias=ep_map,
        alias_to_deployment_type=dom_map,
        expected_worker_ids=["w0"],
        routing_probes_by_worker={"w0": probe},
        mock_events=mock_evs,
        mock_stats={"active_streams": 0, "in_flight": 0},
        logs=[{"client": "rw1", "endpoint_id": "m:2", **log_patch}],
        client_records=[
            {
                "id": "rw1",
                "worker_index": 0,
                "status": 200,
                "result": "ok",
                "winner_source": ep_map["m:2"],
            }
        ],
        pre_window_probe_results={"w0": _probe_rows(sorted(ep_map))},
        routed_logical_requests=1,
        audit={"accounted": True, "issues": {}, "missing_evidence": []},
    )
    assert res["verified"] is exp_ok, (variant, res)
    assert res["log_attribution"]["failed_attempts_rows"] == exp_fa_rows
    if not exp_ok:
        assert "fallback_failed_attempts_mismatch=1" in res["failures"]


@pytest.mark.unit
def test_nimbus_sim_tokenizer_mode_and_reset_epoch_isolation() -> None:
    """Verify gitleaks-safe tokenizer_mode and epoch-isolated lease IDs/teardown across reset()."""
    from llm_nimbus.server.leases import (
        Acquire,
        Complete,
        FirstToken,
        Heartbeat,
        Progress,
        Release,
        Sent,
        encode,
        read_payload,
    )

    assert TOKENIZER_MODE == "chars"

    async def _exercise() -> None:
        sim = NimbusLeaseSimulator()
        assert sim.stats()["tokenizer_mode"] == "chars"
        assert sim.events_snapshot()["tokenizer_mode"] == "chars"
        with tempfile.TemporaryDirectory(prefix="nb-") as sock_dir:
            sock_path = str(Path(sock_dir) / "s.sock")
            async with await asyncio.start_unix_server(sim.handle_client, path=sock_path):

                async def _acquire(seq: int) -> tuple[Any, Any, dict[str, Any]]:
                    reader, writer = await asyncio.open_unix_connection(sock_path)
                    await read_payload(reader)  # Hello
                    writer.write(
                        encode(
                            Acquire(
                                seq=seq,
                                caller_request_id=f"req-{seq}",
                                messages=[
                                    {"role": "user", "content": f"[bench_id:trial-{seq}] hi"}
                                ],
                                max_tokens=16,
                                elapsed_ms=1.0,
                                remote_ttft_ms=50.0,
                            )
                        )
                    )
                    await writer.drain()
                    await read_payload(reader)  # Admitted
                    return reader, writer, dict(sim.events_snapshot()["events"][-1])

                old_r, old_w, old_ev = await _acquire(1)
                sim.reset()
                new_r, new_w, new_ev = await _acquire(2)

                assert old_ev["lease_id"] != new_ev["lease_id"]
                assert old_ev["rid"] != new_ev["rid"]
                assert old_ev["lease_id"].startswith("sim-lease-001-")
                assert new_ev["lease_id"].startswith("sim-lease-002-")
                assert old_ev["rid"].startswith("sim-rid-001-")
                assert new_ev["rid"].startswith("sim-rid-002-")
                assert list(sim._active_leases) == [new_ev["lease_id"]]

                # Closing pre-reset connection must NOT pop post-reset lease or mark it leaked.
                old_w.close()
                await old_w.wait_closed()
                for _ in range(100):
                    if sim._connected_clients == 1:
                        break
                    await asyncio.sleep(0.005)
                assert list(sim._active_leases) == [new_ev["lease_id"]]
                assert sim.stats()["disconnected_leaked_leases"] == 0
                assert (
                    sim.events_snapshot()["events"][-1].get("disconnected_before_release") is None
                )

                # Stale frames after another reset must NOT pollute new epoch counters,
                # even if an old lease completed BEFORE reset (removing it from conn_leases)
                # or late frames arrive on a different UDS connection.
                pre_done_r, pre_done_w, pre_done_ev = await _acquire(20)
                pre_done_w.write(
                    encode(
                        Complete(
                            lease_id=pre_done_ev["lease_id"],
                            output_tokens=2,
                            cached_tokens_reported=0,
                        )
                    )
                )
                await pre_done_w.drain()
                await asyncio.sleep(0.02)
                assert sim.stats()["completed_total"] == 1

                sim.reset()
                cur_r, cur_w, cur_ev = await _acquire(3)
                assert cur_ev["lease_id"].startswith("sim-lease-003-")
                new_w.write(encode(Sent(lease_id=new_ev["lease_id"])))
                new_w.write(
                    encode(
                        Complete(
                            lease_id=new_ev["lease_id"],
                            output_tokens=4,
                            cached_tokens_reported=0,
                        )
                    )
                )
                # Late frames for already-completed pre-reset lease & cross-connection lease IDs:
                for writer_conn in (pre_done_w, cur_w):
                    writer_conn.write(encode(Sent(lease_id=pre_done_ev["lease_id"])))
                    writer_conn.write(
                        encode(FirstToken(lease_id=pre_done_ev["lease_id"], total_tokens=1))
                    )
                    writer_conn.write(encode(Progress(items=[(pre_done_ev["lease_id"], 3)])))
                    writer_conn.write(encode(Heartbeat(lease_ids=[pre_done_ev["lease_id"]])))
                    writer_conn.write(
                        encode(
                            Complete(
                                lease_id=pre_done_ev["lease_id"],
                                output_tokens=3,
                                cached_tokens_reported=0,
                            )
                        )
                    )
                    writer_conn.write(
                        encode(
                            Release(lease_id=pre_done_ev["lease_id"], ended="cancelled", abort=True)
                        )
                    )
                    await writer_conn.drain()
                await new_w.drain()
                await asyncio.sleep(0.02)
                st_after_stale = sim.stats()
                assert st_after_stale["sent_total"] == 0
                assert st_after_stale["first_token_total"] == 0
                assert st_after_stale["progress_total"] == 0
                assert st_after_stale["heartbeats_total"] == 0
                assert st_after_stale["completed_total"] == 0
                assert st_after_stale["released_total"] == 0
                assert st_after_stale["aborted_total"] == 0
                assert list(sim._active_leases) == [cur_ev["lease_id"]]

                pre_done_w.close()
                await pre_done_w.wait_closed()
                _ = pre_done_r

                # Genuine same-epoch disconnect without release MUST still record a leaked lease.
                cur_w.close()
                await cur_w.wait_closed()
                for _ in range(100):
                    if sim._connected_clients == 1:
                        break
                    await asyncio.sleep(0.005)
                assert sim.stats()["active_leases"] == 0
                assert sim.stats()["disconnected_leaked_leases"] == 1
                assert sim.stats()["disconnected_leaked_lease_ids"] == [cur_ev["lease_id"]]
                assert sim.events_snapshot()["events"][-1]["disconnected_before_release"] is True

                new_w.close()
                await new_w.wait_closed()
                _ = (old_r, new_r, cur_r)

    asyncio.run(_exercise())


@pytest.mark.unit
def test_compare_diff_paired_ttft_disjoint_partial_and_positional() -> None:
    """Verify _diff_paired_ttft pairs strictly by repeat_index and marks disjoint/partial drops."""

    def _trial(
        repeat: int | None, p99: float | None, *, count: int | None = None
    ) -> dict[str, Any]:
        att: dict[str, Any] = {
            "count": (int(p99 is not None) if count is None else count),
            "p99": p99,
        }
        doc: dict[str, Any] = {"streaming": {"added_ttft_ms": att}}
        if repeat is not None:
            doc["repeat_index"] = repeat
        return doc

    disjoint = _diff_paired_ttft(
        [_trial(1, 80.0), _trial(2, None)],
        [_trial(1, None), _trial(2, 10.0)],
    )
    assert disjoint["unpaired"] is True
    assert disjoint["status"] == "unpaired"
    assert disjoint["abs_diff"] is None and disjoint["rel_diff_pct"] is None
    assert disjoint["base"]["n"] == 0 and disjoint["candidate"]["n"] == 0
    assert disjoint["excluded_base"] == 2 and disjoint["excluded_candidate"] == 2

    partial = _diff_paired_ttft(
        [_trial(1, 80.0), _trial(2, 60.0)],
        [_trial(1, 40.0), _trial(2, None)],
    )
    assert partial["partially_unpaired"] is True
    assert partial["status"] == "partially_unpaired"
    assert "unpaired" not in partial
    assert partial["base"]["n"] == 1 and partial["candidate"]["n"] == 1
    assert partial["abs_diff"] == -40.0 and partial["rel_diff_pct"] == -50.0
    assert partial["excluded_base"] == 1 and partial["excluded_candidate"] == 1

    paired = _diff_paired_ttft(
        [_trial(1, 80.0), _trial(2, 60.0)],
        [_trial(1, 40.0), _trial(2, 30.0)],
    )
    assert paired["abs_diff"] == -35.0 and paired["rel_diff_pct"] == -50.0
    assert paired["excluded_base"] == 0 and paired["excluded_candidate"] == 0
    assert "unpaired" not in paired and "partially_unpaired" not in paired

    # Positional fallback applies only when repeat_index is absent on all trials.
    pos_disjoint = _diff_paired_ttft(
        [_trial(None, 80.0), _trial(None, None)],
        [_trial(None, None), _trial(None, 10.0)],
    )
    assert pos_disjoint["unpaired"] is True and pos_disjoint["abs_diff"] is None

    pos_partial = _diff_paired_ttft(
        [_trial(None, 80.0), _trial(None, None)],
        [_trial(None, 40.0), _trial(None, 10.0)],
    )
    assert pos_partial["partially_unpaired"] is True
    assert pos_partial["abs_diff"] == -40.0
    assert pos_partial["excluded_base"] == 1 and pos_partial["excluded_candidate"] == 1

    # Mixed repeat_index presence does not fall back to positional pairing.
    mixed_missing = _diff_paired_ttft(
        [_trial(1, 80.0)],
        [_trial(None, 40.0)],
    )
    assert mixed_missing["unpaired"] is True and mixed_missing["abs_diff"] is None


@pytest.mark.unit
def test_probe_unmatched_releases_and_provider_reservation_released_attr() -> None:
    """Verify ProviderReservation.released pin, unmatched release tracking, and assertion failure."""
    from routing.routewise.decisions import ProviderReservation
    from routing.routewise.router import RouteWiseRouter

    assert hasattr(ProviderReservation, "released")
    assert hasattr(ProviderReservation(), "released")

    app = FastAPI()
    app.state.services = SimpleNamespace(live_routing_table=None)
    install_routing_probe(app, worker_id="w0", generation=1)
    client = TestClient(app)

    # Hand-off counts only when reservation is not yet released.
    res_obj = ProviderReservation(_release_callback=lambda: None)
    handed = res_obj.hand_off()
    assert res_obj.released is True
    res_obj.hand_off()  # already released -> must not double count
    snap0 = client.get("/__bench__/routing").json()
    assert snap0["counters"]["routewise"]["hand_offs"] == 1
    handed()

    # Commit a reservation via the real _commit_candidate, reset probe counters, then release:
    # releasing a pre-reset reservation records a stale-epoch release without corrupting new counters.
    dummy_router = object.__new__(RouteWiseRouter)
    dummy_router._health_registry = SimpleNamespace(  # type: ignore[assignment]
        begin_dispatch=lambda _ep: object(),
        end_dispatch=lambda _claim: None,
    )
    committed = dummy_router._commit_candidate(
        SimpleNamespace(endpoint_id="m:0", provider_type="on_demand")  # type: ignore[arg-type]
    )
    assert committed is not None

    assert (
        client.get("/__bench__/routing").json()["counters"]["routewise"]["active_reservations"] == 1
    )
    assert client.post("/__bench__/routing/reset").status_code == 200
    committed.release()
    snap1 = client.get("/__bench__/routing").json()
    rw_cnt = snap1["counters"]["routewise"]
    assert snap1["reset_epoch"] == 1
    assert snap1["routewise_stale_epoch_releases"] == 1
    assert rw_cnt["active_reservations"] == 0
    assert rw_cnt["terminal_releases"] == 0
    assert rw_cnt["unmatched_releases"] == 0
    assert rw_cnt["stale_epoch_releases"] == 1

    # Same-epoch release when active_reservations <= 0 records unmatched_releases instead of clamping.
    from benchmark.routing import probe as probe_mod

    same_epoch_res = dummy_router._commit_candidate(
        SimpleNamespace(endpoint_id="m:0", provider_type="on_demand")  # type: ignore[arg-type]
    )
    assert same_epoch_res is not None
    probe_mod._ACTIVE_STATE["routewise_active_reservations"] = 0
    same_epoch_res.release()
    snap2 = client.get("/__bench__/routing").json()
    rw_cnt2 = snap2["counters"]["routewise"]
    assert rw_cnt2["active_reservations"] == 0
    assert rw_cnt2["terminal_releases"] == 1
    assert rw_cnt2["unmatched_releases"] == 1
    assert rw_cnt2["stale_epoch_releases"] == 1

    # Assertions fail on unmatched_releases > 0, stale_epoch_releases > 0, and flag missing unmatched_releases.
    inp = _clean_w2_hedge_inputs()
    inp["routing_probes_by_worker"]["w0"]["counters"]["routewise"]["unmatched_releases"] = 1
    bad_res = evaluate_routing_case(**inp)
    assert bad_res["verified"] is False
    assert "routewise_unmatched_releases:w0=1" in bad_res["failures"]
    assert bad_res["resource_release"]["unmatched_routewise_releases"] == 1

    inp_stale = _clean_w2_hedge_inputs()
    inp_stale["routing_probes_by_worker"]["w0"]["counters"]["routewise"]["stale_epoch_releases"] = 2
    stale_res = evaluate_routing_case(**inp_stale)
    assert stale_res["verified"] is False
    assert "routewise_stale_epoch_releases:w0=2" in stale_res["failures"]
    assert stale_res["resource_release"]["stale_epoch_routewise_releases"] == 2

    inp_missing = _clean_w2_hedge_inputs()
    del inp_missing["routing_probes_by_worker"]["w0"]["counters"]["routewise"]["unmatched_releases"]
    miss_res = evaluate_routing_case(**inp_missing)
    assert miss_res["verified"] is None
    assert "missing_routewise_counter:w0:unmatched_releases" in miss_res["missing_evidence"]


@pytest.mark.unit
def test_stream_codec_runtime_telemetry_in_probe_and_gateway_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify active stream codec resolution and exposure in probe snapshot and runner runtime."""
    import sys
    import types

    # Baseline without stream_codec or json_codec reports stdlib + disabled.
    monkeypatch.setitem(sys.modules, "serving.protocols.stream_codec", None)
    monkeypatch.setitem(sys.modules, "serving.protocols.json_codec", None)
    assert resolve_stream_codec_runtime() == {
        "batch_codec_enabled": False,
        "active_stream_codec_backend": "stdlib",
        "msgspec_json_enabled": None,
    }

    # Stateless json_codec fallback (when stream_codec is absent) proves msgspec vs stdlib.
    fake_jc = types.ModuleType("serving.protocols.json_codec")
    fake_jc.is_stream_msgspec_enabled = lambda: True  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "serving.protocols.json_codec", fake_jc)
    assert resolve_stream_codec_runtime() == {
        "batch_codec_enabled": False,
        "active_stream_codec_backend": "msgspec",
        "msgspec_json_enabled": True,
    }
    fake_jc.is_stream_msgspec_enabled = lambda: False  # type: ignore[attr-defined]
    assert resolve_stream_codec_runtime() == {
        "batch_codec_enabled": False,
        "active_stream_codec_backend": "stdlib",
        "msgspec_json_enabled": False,
    }

    monkeypatch.setitem(sys.modules, "serving.protocols.json_codec", None)
    fake_mod = types.ModuleType("serving.protocols.stream_codec")
    fake_mod.get_stream_codec_backend = lambda: "msgspec"  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "serving.protocols.stream_codec", fake_mod)
    # Without a callable is_stream_batch_codec_enabled(), raw env vars must NOT be trusted.
    monkeypatch.setenv("HI_STREAM_BATCH_CODEC", "1")
    monkeypatch.setenv("HI_STREAM_CODEC_BACKEND", "rust")
    assert resolve_stream_codec_runtime() == {
        "batch_codec_enabled": False,
        "active_stream_codec_backend": "stdlib",
        "msgspec_json_enabled": None,
    }

    # With batch codec enabled but missing get_stream_codec_backend(), report "unknown" (never env or "stdlib").
    delattr(fake_mod, "get_stream_codec_backend")
    fake_mod.is_stream_batch_codec_enabled = lambda: True  # type: ignore[attr-defined]
    assert resolve_stream_codec_runtime() == {
        "batch_codec_enabled": True,
        "active_stream_codec_backend": "unknown",
        "msgspec_json_enabled": None,
    }

    # Unrecognized backend names must surface explicitly as "unknown:<name>", never silently as "stdlib".
    fake_mod.get_stream_codec_backend = lambda: "pyo3"  # type: ignore[attr-defined]
    assert resolve_stream_codec_runtime() == {
        "batch_codec_enabled": True,
        "active_stream_codec_backend": "unknown:pyo3",
        "msgspec_json_enabled": None,
    }

    fake_mod.get_stream_codec_backend = lambda: "msgspec"  # type: ignore[attr-defined]
    assert resolve_stream_codec_runtime() == {
        "batch_codec_enabled": True,
        "active_stream_codec_backend": "msgspec",
        "msgspec_json_enabled": None,
    }

    fake_mod.get_stream_codec_backend = lambda: "python"  # type: ignore[attr-defined]
    assert resolve_stream_codec_runtime() == {
        "batch_codec_enabled": True,
        "active_stream_codec_backend": "stdlib",
        "msgspec_json_enabled": None,
    }

    fake_mod.get_stream_codec_backend = lambda: "rust"  # type: ignore[attr-defined]
    assert resolve_stream_codec_runtime() == {
        "batch_codec_enabled": True,
        "active_stream_codec_backend": "rust",
        "msgspec_json_enabled": None,
    }

    fake_mod.is_stream_batch_codec_enabled = lambda: False  # type: ignore[attr-defined]
    assert resolve_stream_codec_runtime() == {
        "batch_codec_enabled": False,
        "active_stream_codec_backend": "stdlib",
        "msgspec_json_enabled": None,
    }

    fake_mod.is_stream_batch_codec_enabled = lambda: True  # type: ignore[attr-defined]
    fake_mod.get_stream_codec_backend = lambda: "msgspec"  # type: ignore[attr-defined]

    app = FastAPI()
    app.state.services = SimpleNamespace(live_routing_table=None)
    install_routing_probe(app, worker_id="w0", generation=1)
    probe_snap = TestClient(app).get("/__bench__/routing").json()
    assert probe_snap["batch_codec_enabled"] is True
    assert probe_snap["active_stream_codec_backend"] == "msgspec"
    assert probe_snap["msgspec_json_enabled"] is None

    tel = _BenchTelemetry(configured_loop="asyncio", configured_http="h11")

    async def _snap_runtime() -> dict[str, Any]:
        return tel.snapshot(app)["runtime"]

    rt_snap = asyncio.run(_snap_runtime())
    assert rt_snap["batch_codec_enabled"] is True
    assert rt_snap["active_stream_codec_backend"] == "msgspec"
    assert rt_snap["msgspec_json_enabled"] is None


@pytest.mark.unit
def test_go_mock_probe_prompt_pin_and_short_stream_nimbus_scoping(tmp_path: Path) -> None:
    """Pin RouteWise probe prompt in engine.go and verify short-stream 1-frame Nimbus scoping."""
    from benchmark.routing.specs import EndpointFixture, RoutingCaseSpec
    from routing.routewise.router import RouteWiseRouter

    captured_messages: list[Any] = []

    class _FakeProbeAdapter:
        async def stream_chat_completion(self, messages: Any, **_kwargs: Any) -> Any:
            captured_messages.append(messages)
            yield {"choices": [{"delta": {"content": "Hello!"}}]}

    ttft = asyncio.run(RouteWiseRouter._measure_probe_ttft_ms(_FakeProbeAdapter()))  # type: ignore[arg-type]
    assert ttft >= 0.0 and len(captured_messages) == 1
    probe_prompt = captured_messages[0][0]["content"]
    assert probe_prompt == "Write a one-sentence greeting."

    engine_src = (
        Path(__file__).resolve().parents[3] / "benchmark" / "common" / "engine.go"
    ).read_text(encoding="utf-8")
    assert probe_prompt in engine_src

    nimbus_ep = EndpointFixture(
        alias="nimbus-local-sglang",
        deployment_type="self_hosted",
        admission="nimbus",
    )
    plain_ep = EndpointFixture(alias="fixed-local-0", deployment_type="self_hosted")
    assert nimbus_ep.to_mock_spec().get("nimbus_local") is True
    assert "nimbus_local" not in plain_ep.to_mock_spec()
    assert "short_stream_single_frame" not in plain_ep.to_mock_spec()
    assert (
        plain_ep.to_mock_spec(short_stream_single_frame=True)["short_stream_single_frame"] is True
    )

    if shutil.which("go") is None:
        pytest.skip("go toolchain not in PATH")

    engine_bin = go_engine()
    case = RoutingCaseSpec(
        case_id="short_stream_scoping_test",
        strategy="fixed",
        profile="equalized",
        description="Verify Go mock probe prompt and Nimbus short-stream scoping",
        catalog_router="fixed",
        expected_router_class="FixedRouter",
        endpoints=(plain_ep, nimbus_ep),
        expected_candidate_count=2,
    )

    def _post_sse(url: str, payload: dict[str, Any]) -> int:
        req = urllib.request.Request(
            f"{url}/v1/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            raw = resp.read().decode("utf-8")
        content_frames = 0
        for ln in raw.splitlines():
            if not ln.startswith("data:"):
                continue
            body = ln[5:].strip()
            if not body or body == "[DONE]":
                continue
            choices = json.loads(body).get("choices") or []
            if choices and (choices[0].get("delta") or {}).get("content"):
                content_frames += 1
        return content_frames

    with ResourceScope() as scope:
        _, ctrl_url, bound = _start_multi_endpoint_mock(
            engine_bin,
            tmp_path,
            case,
            default_ttft_ms=0.0,
            default_interval_ms=0.0,
            default_frames=5,
            scope=scope,
        )
        # 1. RouteWise probe prompt is recognized as probe with 1 frame.
        assert (
            _post_sse(
                bound["fixed-local-0"],
                {
                    "model": "bench-upstream",
                    "stream": True,
                    "messages": [{"role": "user", "content": probe_prompt}],
                },
            )
            == 1
        )
        # 2. Non-Nimbus short stream without explicit frames keeps defaultFrames (5).
        assert (
            _post_sse(
                bound["fixed-local-0"],
                {
                    "model": "bench-upstream",
                    "stream": True,
                    "messages": [
                        {"role": "user", "content": "[bench_id:non-nimbus-short][plan:short] hi"}
                    ],
                },
            )
            == 5
        )
        # 3. Nimbus local endpoint (nimbus_local=True) collapses short stream to 1 frame.
        assert (
            _post_sse(
                bound["nimbus-local-sglang"],
                {
                    "model": "bench-upstream",
                    "stream": True,
                    "messages": [
                        {"role": "user", "content": "[bench_id:nimbus-ep-short][plan:short] hi"}
                    ],
                },
            )
            == 1
        )
        # 4. Request with rid present collapses short stream to 1 frame even on non-nimbus_local ep.
        assert (
            _post_sse(
                bound["fixed-local-0"],
                {
                    "model": "bench-upstream",
                    "stream": True,
                    "rid": "sim-rid-001-000001",
                    "messages": [
                        {"role": "user", "content": "[bench_id:nimbus-rid-short][plan:short] hi"}
                    ],
                },
            )
            == 1
        )
        # 5. Explicit [frames:3] still takes precedence on Nimbus local endpoint.
        assert (
            _post_sse(
                bound["nimbus-local-sglang"],
                {
                    "model": "bench-upstream",
                    "stream": True,
                    "rid": "sim-rid-001-000002",
                    "messages": [
                        {
                            "role": "user",
                            "content": "[bench_id:nimbus-explicit-short][plan:short][frames:3] hi",
                        }
                    ],
                },
            )
            == 3
        )
        events = _http_json(f"{ctrl_url}/__mock__/events?after=0")["events"]
        by_bid = {ev.get("bench_id", ""): ev for ev in events}
        assert by_bid[""]["is_probe"] is True and by_bid[""]["frames_sent"] == 1
        assert by_bid["non-nimbus-short"]["frames_sent"] == 5
        assert by_bid["nimbus-ep-short"]["frames_sent"] == 1
        assert by_bid["nimbus-rid-short"]["frames_sent"] == 1
        assert by_bid["nimbus-explicit-short"]["frames_sent"] == 3


@pytest.mark.unit
def test_nimbus_decline_50_gray_code_decorrelates_w2_workers() -> None:
    """Gray-code ordinal decorrelates decline_50 from W=2 Go loadgen worker assignment."""
    sim = NimbusLeaseSimulator(mode="decline_50")

    def _go_worker_idx(seq: int, workers: int, keys: int) -> int:
        # Mirrors engine.go targetWorkerIndex with cycleStrideForWorkers(2, 128) == 1.
        return (seq + (seq // keys)) % workers

    # 1. Long streams: 64 slots x 4 sequences under W=2, 128 long keys.
    long_counts: dict[tuple[int, str], int] = {
        (0, "local"): 0,
        (0, "cloud"): 0,
        (1, "local"): 0,
        (1, "cloud"): 0,
    }
    long_ids: list[str] = []
    for slot in range(64):
        base_w = _go_worker_idx(slot, 2, 128)
        for seq in range(1, 5):
            wid = (base_w + (seq - 1)) % 2
            bid = f"rt1-L-w{slot}-s{seq}"
            long_ids.append(bid)
            declined = sim._should_decline(_stable_request_ordinal(bid, 0))
            long_counts[(wid, "cloud" if declined else "local")] += 1
    assert long_counts[(0, "local")] == 64 and long_counts[(0, "cloud")] == 64
    assert long_counts[(1, "local")] == 64 and long_counts[(1, "cloud")] == 64

    # 2. Short requests: both 40-req small window and 1600-req high-load window (128 keys).
    for total in (40, 1600):
        short_counts: dict[tuple[int, str], int] = {
            (0, "local"): 0,
            (0, "cloud"): 0,
            (1, "local"): 0,
            (1, "cloud"): 0,
        }
        for j in range(total):
            wid = _go_worker_idx(j, 2, 128)
            bid = f"rt1-S-0-{j}"
            declined = sim._should_decline(_stable_request_ordinal(bid, 0))
            short_counts[(wid, "cloud" if declined else "local")] += 1
        quarter = total // 4
        assert short_counts == {
            (0, "local"): quarter,
            (0, "cloud"): quarter,
            (1, "local"): quarter,
            (1, "cloud"): quarter,
        }

    # 3. Single-integer IDs split 50/50 on every aligned pair and both even/odd subsequences.
    single_decs = [
        sim._should_decline(_stable_request_ordinal(f"rt1-S-{i}", 999)) for i in range(256)
    ]
    assert sum(single_decs[0::2]) == 64 and sum(single_decs[1::2]) == 64
    assert all(single_decs[2 * k] != single_decs[2 * k + 1] for k in range(128))

    # 4. Deterministic regardless of arrival order.
    fwd = {b: sim._should_decline(_stable_request_ordinal(b, i)) for i, b in enumerate(long_ids)}
    rev = {
        b: sim._should_decline(_stable_request_ordinal(b, i))
        for i, b in enumerate(reversed(long_ids))
    }
    assert fwd == rev


@pytest.mark.unit
def test_tool_bypass_decorrelates_stream_mode_across_even_workers() -> None:
    """Forced tool_choice batch covers both JSON and SSE on every worker when W is even."""
    from benchmark.routing.run import _run_forced_tool_choice_batch

    seen_by_worker: dict[int, list[bool]] = {0: [], 1: []}

    def _make_server(worker_idx: int) -> ThreadingHTTPServer:
        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                is_stream = bool(body.get("stream"))
                seen_by_worker[worker_idx].append(is_stream)
                if is_stream:
                    payload = (
                        b'data: {"choices":[{"delta":{"content":"{src:cloud}[000000]"}}]}\n\n'
                        b'data: {"choices":[],"usage":{"prompt_tokens":16,"completion_tokens":1}}\n\n'
                        b"data: [DONE]\n\n"
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                else:
                    payload = json.dumps(
                        {
                            "choices": [{"message": {"content": "{src:cloud}[000000]"}}],
                            "usage": {"prompt_tokens": 16, "completion_tokens": 1},
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: Any) -> None:
                return

        return ThreadingHTTPServer(("127.0.0.1", 0), _Handler)

    s0, s1 = _make_server(0), _make_server(1)
    t0 = threading.Thread(target=s0.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    t1 = threading.Thread(target=s1.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    t0.start()
    t1.start()
    try:
        u0 = f"http://127.0.0.1:{s0.server_address[1]}"
        u1 = f"http://127.0.0.1:{s1.server_address[1]}"
        recs = _run_forced_tool_choice_batch(
            worker_urls=[u0, u1],
            api_keys=["k0", "k1"],
            model_id=BENCH_MODEL_ID,
            prefix="tb-w2",
            count=12,
        )
        assert len(recs) == 12 and all(r["result"] == "ok" for r in recs)
        assert seen_by_worker[0].count(False) == 3 and seen_by_worker[0].count(True) == 3
        assert seen_by_worker[1].count(False) == 3 and seen_by_worker[1].count(True) == 3
    finally:
        s0.shutdown()
        s1.shutdown()
        s0.server_close()
        s1.server_close()


@pytest.mark.unit
def test_nimbus_assertions_close_blind_spots_and_crosstab() -> None:
    """Verify per-worker RouteWise commit check, terminal summary parity, local offload rejection, and crosstab."""
    import copy

    case = build_nimbus_case("differentiated", mode="decline_50", use_cloud_routewise=True)
    ep_map = {"m:0": "nimbus-local-sglang", "m:1": "nimbus-cloud-0", "m:2": "nimbus-cloud-1"}
    dom_map = {
        "nimbus-local-sglang": "self_hosted",
        "nimbus-cloud-0": "provider_api",
        "nimbus-cloud-1": "provider_api",
    }

    def _w_probe(wid: str, pid: int, *, rw_commits: int, nb_plans: int) -> dict[str, Any]:
        return _worker_probe(
            wid,
            pid,
            "NimbusRouter",
            ep_map,
            dom_map,
            extra_model={
                "nimbus": {
                    "local_scope": ["m:0"],
                    "cloud_scope": ["m:1", "m:2"],
                    "scopes_disjoint": True,
                    "uses_cloud_routewise": True,
                    "route_problems": [],
                    "cloud_routewise": {
                        "candidate_endpoints": ["m:1", "m:2"],
                        "active_concurrency_slots": 0,
                    },
                }
            },
            counters={
                "nimbus": {
                    "plans": nb_plans,
                    "cloud_steps": rw_commits,
                    "offload_reasons": {"declined_at_arrival": rw_commits},
                },
                "routewise": {
                    "solves": rw_commits,
                    "commits": rw_commits,
                    "terminal_releases": rw_commits,
                    "active_reservations": 0,
                    "unmatched_releases": 0,
                },
            },
        )

    # w0: 5 reqs (1L local, 2L cloud, 1S local, 1S cloud -> 3 declined)
    # w1: 5 reqs (2L local, 1L cloud, 1S local, 1S cloud -> 2 declined)
    spec_rows = [
        ("rt-L-w0-s1", 0, True),
        ("rt-L-w0-s2", 0, False),
        ("rt-L-w2-s1", 0, False),
        ("rt-S-0-0", 0, True),
        ("rt-S-0-2", 0, False),
        ("rt-L-w1-s1", 1, True),
        ("rt-L-w3-s1", 1, True),
        ("rt-L-w1-s2", 1, False),
        ("rt-S-0-1", 1, True),
        ("rt-S-0-3", 1, False),
    ]
    nimbus_events: list[dict[str, Any]] = []
    mock_events: list[dict[str, Any]] = []
    logs: list[dict[str, Any]] = []
    client_records: list[dict[str, Any]] = []
    for idx, (bid, w_idx, admitted) in enumerate(spec_rows):
        if admitted:
            rid = f"sim-rid-001-{idx:06d}"
            nimbus_events.append(
                {
                    "bench_id": bid,
                    "admitted": True,
                    "lease_id": f"sim-lease-001-{idx:06d}",
                    "rid": rid,
                    "completed": True,
                    "released": False,
                    "aborted": False,
                }
            )
            mock_events.append(_mock_ev(bid, "nimbus-local-sglang", rid_present=True, rid=rid))
            logs.append({"client": bid, "endpoint_id": "m:0", "offload": None})
            winner = "nimbus-local-sglang"
        else:
            nimbus_events.append(
                {"bench_id": bid, "admitted": False, "decision": "declined_at_arrival"}
            )
            mock_events.append(_mock_ev(bid, "nimbus-cloud-0"))
            logs.append(
                {
                    "client": bid,
                    "endpoint_id": "m:1",
                    "offload": "declined_at_arrival",
                    "routewise_meta": {"final_endpoint": "m:1"},
                }
            )
            winner = "nimbus-cloud-0"
        client_records.append(
            {
                "id": bid,
                "worker_index": w_idx,
                "status": 200,
                "result": "ok",
                "winner_source": winner,
            }
        )

    base_inp: dict[str, Any] = {
        "case": case,
        "model_id": BENCH_MODEL_ID,
        "endpoint_id_to_alias": ep_map,
        "alias_to_deployment_type": dom_map,
        "expected_worker_ids": ["w0", "w1"],
        "routing_probes_by_worker": {
            "w0": _w_probe("w0", 2001, rw_commits=3, nb_plans=5),
            "w1": _w_probe("w1", 2002, rw_commits=2, nb_plans=5),
        },
        "mock_events": mock_events,
        "mock_stats": {"active_streams": 0, "in_flight": 0},
        "logs": logs,
        "client_records": client_records,
        "routed_logical_requests": 10,
        "audit": {"accounted": True, "issues": {}, "missing_evidence": []},
        "nimbus_stats": {
            "mode": "decline_50",
            "tokenizer_mode": "chars",
            "is_real_tokenizer": False,
            "tokenizer_capacity_valid": False,
            "acquires_total": 10,
            "admitted_total": 5,
            "declined_total": 5,
            "completed_total": 5,
            "released_total": 0,
            "active_leases": 0,
            "disconnected_leaked_leases": 0,
            "dropped_events": 0,
        },
        "nimbus_events": nimbus_events,
    }

    ctl = evaluate_routing_case(**base_inp)
    assert ctl["verified"] is True, ctl
    assert ctl["nimbus"]["worker_workload_route_counts"] == {
        "w0": {"long": {"local": 1, "cloud": 2}, "short": {"local": 1, "cloud": 1}},
        "w1": {"long": {"local": 2, "cloud": 1}, "short": {"local": 1, "cloud": 1}},
    }

    # 1. Swapping w0/w1 RouteWise counters (same cluster sum) must fail per-worker check.
    swapped = copy.deepcopy(base_inp)
    (
        swapped["routing_probes_by_worker"]["w0"]["counters"]["routewise"],
        swapped["routing_probes_by_worker"]["w1"]["counters"]["routewise"],
    ) = (
        swapped["routing_probes_by_worker"]["w1"]["counters"]["routewise"],
        swapped["routing_probes_by_worker"]["w0"]["counters"]["routewise"],
    )
    res_swap = evaluate_routing_case(**swapped)
    assert res_swap["verified"] is False
    assert any(
        "nimbus_worker_cloud_routewise_commit_mismatch:w0" in f for f in res_swap["failures"]
    )
    assert any(
        "nimbus_worker_cloud_routewise_commit_mismatch:w1" in f for f in res_swap["failures"]
    )

    # 2. All-released stats contradicting all-complete events must fail terminal summary check.
    rel_mismatch = copy.deepcopy(base_inp)
    rel_mismatch["nimbus_stats"].update(completed_total=0, released_total=5)
    res_term = evaluate_routing_case(**rel_mismatch)
    assert res_term["verified"] is False
    assert any(
        "nimbus_decline_50_lease_terminal_summary_mismatch" in f for f in res_term["failures"]
    )

    # 3. Non-empty offload on a locally admitted request must fail.
    bad_offload = copy.deepcopy(base_inp)
    bad_offload["logs"][0]["offload"] = "declined_at_arrival"
    res_off = evaluate_routing_case(**bad_offload)
    assert res_off["verified"] is False
    assert "nimbus_admitted_requests_unexpected_offload_reason=1" in res_off["failures"]


@pytest.mark.unit
def test_gateway_runner_runtime_repro_fields_and_compare_detects_diffs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify runtime reproducibility metadata in gateway_runner and comparability gating in compare_runs."""
    import gc

    monkeypatch.setenv("UPSTREAM_CONCURRENCY_INITIAL_LIMIT", "256")
    monkeypatch.setenv("UPSTREAM_CONCURRENCY_MAX_LIMIT", "512")
    monkeypatch.setenv("HI_GC_FREEZE", "1")
    monkeypatch.setenv("HI_GC_THRESHOLDS", "50000,20,20")

    app = FastAPI()
    app.state.services = SimpleNamespace(live_routing_table=None)
    tel = _BenchTelemetry(configured_loop="asyncio", configured_http="h11")

    async def _snap_rt() -> dict[str, Any]:
        return tel.snapshot(app)["runtime"]

    rt = asyncio.run(_snap_rt())
    assert rt["upstream_concurrency_initial_limit"] == 256
    assert rt["upstream_concurrency_max_limit"] == 512
    assert rt["gc_freeze_env"] == "1"
    assert rt["gc_thresholds_env"] == "50000,20,20"
    assert rt["gc_thresholds"] == list(gc.get_threshold())

    def _write_rt_bundle(dst: Path, runtime_patch: dict[str, Any]) -> None:
        s = RunSpec(
            experiment=ExperimentSpec(scenario="mixed", ramp_sec=1.0, duration_sec=3.0),
            deployment=DeploymentSpec(workers=1, topology="single"),
            traffic=TrafficSpec(
                concurrencies=(2,),
                rates=(6,),
                mixed=MixedSpec(streams=(2,), rates=(6,), long_frames=20, long_ttft_ms=50.0),
            ),
            data=DataSpec(db_mode="private-tmpfs", accounts=16),
            routing=RoutingSpec(router="nimbus", nimbus_mode="decline_50"),
        )
        mf = build_manifest(
            spec=s,
            allocation=validate_run_spec(s),
            engine=_fake_engine_info(),
            database={"db_mode": "private-tmpfs", "durability": {}},
            runtime={
                "event_loop_class": "uvloop.Loop",
                "configured_http": "httptools",
                "gc_enabled": True,
                "upstream_concurrency_initial_limit": 8,
                "upstream_concurrency_max_limit": 64,
                "gc_freeze_env": "0",
                "gc_thresholds_env": "default",
                "gc_thresholds": [700, 10, 10],
                **runtime_patch,
            },
        )
        trial = {
            "trial_id": "t1",
            "repeat_index": 1,
            "scenario": "mixed",
            "key": {"streams": 2, "target_rps": 6, "long_pattern": "smooth", "role": "mixed"},
            "streaming": {
                "active": True,
                "delivered_frames_per_sec": 20.0,
                "added_ttft_ms": {"count": 4, "p99": 10.0},
                "itl_ms": {"p99": 12.0},
                "max_silence_ms": 15.0,
            },
            "short": {
                "active": True,
                "complete_rps": 6.0,
                "goodput": 6.0,
                "e2e_ms": {"p99": 25.0},
            },
            "verdict": {
                "valid": True,
                "delivery_pass": True,
                "accounted": True,
                "routing_verified": True,
                "target_pass": None,
                "reasons": [],
            },
        }
        write_run_bundle(dst, mf, [trial])

    b_dir, lim_dir, gc_dir = tmp_path / "base", tmp_path / "lim512", tmp_path / "gc_tuned"
    _write_rt_bundle(b_dir, {})
    _write_rt_bundle(
        lim_dir,
        {"upstream_concurrency_initial_limit": 512, "upstream_concurrency_max_limit": 512},
    )
    _write_rt_bundle(
        gc_dir,
        {
            "gc_freeze_env": "1",
            "gc_thresholds_env": "50000,20,20",
            "gc_thresholds": [50000, 20, 20],
        },
    )

    cmp_lim = compare_runs(b_dir, lim_dir)
    assert cmp_lim["compatible"] is False
    assert {m["field"] for m in cmp_lim["mismatches"]} == {
        "runtime.upstream_concurrency_initial_limit",
        "runtime.upstream_concurrency_max_limit",
    }
    assert (
        compare_runs(
            b_dir,
            lim_dir,
            allow_diff={
                "git.commit",
                "runtime.upstream_concurrency_initial_limit",
                "runtime.upstream_concurrency_max_limit",
            },
        )["compatible"]
        is True
    )

    cmp_gc = compare_runs(b_dir, gc_dir)
    assert cmp_gc["compatible"] is False
    assert {m["field"] for m in cmp_gc["mismatches"]} == {
        "runtime.gc_freeze_env",
        "runtime.gc_thresholds_env",
        "runtime.gc_thresholds",
    }
    assert (
        compare_runs(
            b_dir,
            gc_dir,
            allow_diff={
                "git.commit",
                "runtime.gc_freeze_env",
                "runtime.gc_thresholds_env",
                "runtime.gc_thresholds",
            },
        )["compatible"]
        is True
    )
