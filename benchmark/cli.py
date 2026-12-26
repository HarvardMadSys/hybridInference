"""Unified benchmark CLI and preset executor (``make bench`` / ``python -m benchmark``)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

from benchmark.common import harness
from benchmark.common.cluster import file_sha256, probe_engine_version
from benchmark.common.config import (
    ConfigError,
    DataSpec,
    DeploymentSpec,
    ExperimentSpec,
    ObservabilitySpec,
    RoutingSpec,
    RunSpec,
    TrafficSpec,
    auto_shared_cpu_plan,
    build_execution_plan,
    load_cpu_plan,
    preset_run_spec,
    validate_run_spec,
)


def _parse_int_csv(raw: str, name: str) -> tuple[int, ...]:
    items = [p.strip() for p in raw.split(",") if p.strip()]
    if not items:
        raise ConfigError(f"{name} must be a non-empty comma-separated list of integers")
    try:
        return tuple(int(p) for p in items)
    except ValueError as exc:
        raise ConfigError(f"{name} must contain integers: {raw!r}") from exc


def build_parser() -> argparse.ArgumentParser:
    """Create the argument parser for ``python -m benchmark``."""
    p = argparse.ArgumentParser(
        prog="python -m benchmark",
        description="Unified HybridInference gateway benchmark runner and planner",
    )
    p.add_argument("--suite", choices=("smoke", "throughput-smoke"), help="Run a versioned preset")
    p.add_argument("--scenario", choices=("streaming", "throughput", "mixed"))
    p.add_argument("--plan-only", action="store_true", help="Print validated plan and exit")
    p.add_argument("--output", type=Path, help="New output directory for versioned report bundle")

    p.add_argument(
        "--workers",
        default="1",
        help="Worker process count or comma-separated sweep (e.g. 2 or 1,2,4 with --topology ports)",
    )
    p.add_argument("--topology", choices=("single", "ports", "proxy"), default="single")
    p.add_argument("--cpu-plan", type=Path, help="Path to role-based JSON CPU plan (version 1)")
    p.add_argument(
        "--db", dest="db_mode", choices=("shared-local", "private-tmpfs", "private-disk")
    )
    p.add_argument("--db-name", default=None)
    p.add_argument("--block", type=Path, default=None, help="Optional Linux /sys/block/.../stat")

    p.add_argument("--check", choices=("regression", "acceptance"), default=None)
    p.add_argument("--accounting", choices=("local", "shared"), default=None)
    p.add_argument(
        "--mode",
        default=None,
        help="Legacy compatibility alias (maps to --check for streaming or --accounting for throughput)",
    )
    p.add_argument("--router", default="fixed")
    p.add_argument("--protocol", default="chat")

    p.add_argument("--concurrencies", default=None)
    p.add_argument("--rates", default=None)
    p.add_argument("--repeats", type=int, default=None)
    p.add_argument("--warm-sec", type=float, default=None)
    p.add_argument("--ramp-sec", type=float, default=None)
    p.add_argument("--duration-sec", type=float, default=None)
    p.add_argument("--drain-timeout-sec", type=float, default=None)
    p.add_argument("--accounts", type=int, default=None)
    p.add_argument("--prompt-bytes", type=int, default=None)
    p.add_argument("--frames", type=int, default=None)
    p.add_argument("--ttft-ms", type=float, default=None)
    p.add_argument("--frame-interval-ms", type=float, default=None)
    p.add_argument("--direct-rate", type=int, default=None)
    p.add_argument("--direct-seconds", type=int, default=None)
    p.add_argument("--in-flight-limit", type=int, default=None)
    p.add_argument("--slo-ms", type=int, default=None)

    p.add_argument("--loop", choices=("uvloop", "asyncio", "auto"), default="uvloop")
    p.add_argument("--http", choices=("httptools", "h11", "auto"), default="httptools")
    p.add_argument("--disable-gc", action="store_true")
    p.add_argument("--request-pool", type=int, default=4)
    p.add_argument("--request-probe", choices=("detail", "light", "no-log"), default=None)
    p.add_argument("--prefill", type=int, default=0)
    p.add_argument("--store-full-content", action="store_true")
    p.add_argument("--single-project", action="store_true")
    p.add_argument("--analytics", action="store_true")
    p.add_argument("--cases", action="store_true")
    p.add_argument(
        "--contention-checks",
        action="store_true",
        help="Run contention, cross-PID overlap and slot-release checks at the largest worker count",
    )
    p.add_argument("--skip-direct", action="store_true")
    p.add_argument("--skip-disconnect", action="store_true")

    p.add_argument(
        "--engine-bin",
        type=Path,
        default=None,
        help="Optional prebuilt Go benchmark engine binary (verified against engine.go SHA256)",
    )
    p.add_argument(
        "--allow-stale-engine",
        action="store_true",
        help="Diagnostic override allowing a prebuilt Go engine with mismatched source SHA256",
    )
    return p


def _parse_workers_list(raw: Any) -> tuple[int, ...]:
    vals = (raw,) if isinstance(raw, int) else _parse_int_csv(str(raw), "--workers")
    if any(w < 1 for w in vals):
        raise ConfigError(f"--workers must contain positive integers: {raw!r}")
    if len(set(vals)) != len(vals):
        raise ConfigError(
            "duplicate values in --workers are not allowed; use --repeats for repeated trials"
        )
    return vals


def parse_args_to_run_specs(argv: list[str] | None = None) -> tuple[list[RunSpec], bool, bool]:
    """Parse CLI arguments into one or more frozen ``RunSpec`` objects (for ``--workers 1,2``)."""
    parser = build_parser()
    args = parser.parse_args(argv)
    workers_list = _parse_workers_list(args.workers)
    if len(workers_list) > 1 and args.topology != "ports":
        raise ConfigError(
            f"multi-worker sweep --workers {args.workers!r} requires --topology ports"
        )
    specs: list[RunSpec] = []
    for w in workers_list:
        sub_argv = list(argv) if argv is not None else sys.argv[1:]
        # Replace --workers value with single integer w for clean per-W RunSpec construction.
        single_args = _replace_flag(sub_argv, "--workers", str(w))
        if len(workers_list) > 1 and args.output is not None:
            single_args = _replace_flag(single_args, "--output", str(args.output / f"w{w}"))
        spec, _ = _parse_single_run_spec(single_args)
        if args.contention_checks and w != max(workers_list):
            spec = replace(spec, data=replace(spec.data, contention_checks=False))
        specs.append(spec)
    return specs, bool(args.plan_only), bool(args.contention_checks)


def _replace_flag(argv: list[str], flag: str, new_value: str) -> list[str]:
    out: list[str] = []
    replaced = False
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == flag and i + 1 < len(argv):
            out.extend([flag, new_value])
            replaced = True
            i += 2
            continue
        if tok.startswith(f"{flag}="):
            out.append(f"{flag}={new_value}")
            replaced = True
            i += 1
            continue
        out.append(tok)
        i += 1
    if not replaced:
        out.extend([flag, new_value])
    return out


def parse_args_to_run_spec(argv: list[str] | None = None) -> tuple[RunSpec, bool]:
    """Parse CLI arguments into a single frozen ``RunSpec`` plus ``plan_only`` flag."""
    specs, plan_only, _ = parse_args_to_run_specs(argv)
    if len(specs) != 1:
        raise ConfigError(
            f"expected a single --workers value, got {len(specs)}; use parse_args_to_run_specs for sweeps"
        )
    return specs[0], plan_only


def _parse_single_run_spec(argv: list[str] | None = None) -> tuple[RunSpec, bool]:
    """Parse CLI arguments with a single integer ``--workers`` into a frozen ``RunSpec``."""
    parser = build_parser()
    args = parser.parse_args(argv)
    workers_val = _parse_workers_list(args.workers)[0]

    if args.suite and args.scenario:
        raise ConfigError("specify either --suite or --scenario, not both")
    if not args.suite and not args.scenario:
        raise ConfigError("either --suite or --scenario is required")

    cpu_plan = load_cpu_plan(args.cpu_plan) if args.cpu_plan is not None else None
    resolved_engine_bin = (
        args.engine_bin.expanduser().resolve() if args.engine_bin is not None else None
    )

    if args.suite:
        if args.mode is not None:
            raise ConfigError("--mode cannot be combined with --suite; use --check or --accounting")
        base = preset_run_spec(
            args.suite,
            output_dir=args.output,
            cpu_plan=cpu_plan,
            db_mode=args.db_mode,
            engine_bin=resolved_engine_bin,
            allow_stale_engine=args.allow_stale_engine,
        )
        # Apply explicit CLI overrides cleanly while keeping RunSpec frozen.
        exp = ExperimentSpec(
            scenario=base.experiment.scenario,
            suite=base.experiment.suite,
            seed=base.experiment.seed,
            profile=base.experiment.profile,
            check_mode=args.check or base.experiment.check_mode,
            repeats=args.repeats if args.repeats is not None else base.experiment.repeats,
            warm_sec=args.warm_sec if args.warm_sec is not None else base.experiment.warm_sec,
            ramp_sec=args.ramp_sec if args.ramp_sec is not None else base.experiment.ramp_sec,
            duration_sec=args.duration_sec
            if args.duration_sec is not None
            else base.experiment.duration_sec,
            drain_timeout_sec=args.drain_timeout_sec
            if args.drain_timeout_sec is not None
            else base.experiment.drain_timeout_sec,
        )
        dep = DeploymentSpec(
            workers=workers_val,
            topology=args.topology,
            cpu_plan=cpu_plan or base.deployment.cpu_plan,
            loop=args.loop,
            http=args.http,
            disable_gc=args.disable_gc,
            request_pool=args.request_pool,
            engine_bin=resolved_engine_bin,
            allow_stale_engine=args.allow_stale_engine,
        )
        traf = TrafficSpec(
            concurrencies=_parse_int_csv(args.concurrencies, "--concurrencies")
            if args.concurrencies is not None
            else base.traffic.concurrencies,
            rates=_parse_int_csv(args.rates, "--rates")
            if args.rates is not None
            else base.traffic.rates,
            in_flight_limit=args.in_flight_limit
            if args.in_flight_limit is not None
            else base.traffic.in_flight_limit,
            prompt_bytes=args.prompt_bytes
            if args.prompt_bytes is not None
            else base.traffic.prompt_bytes,
            frames=args.frames if args.frames is not None else base.traffic.frames,
            ttft_ms=args.ttft_ms if args.ttft_ms is not None else base.traffic.ttft_ms,
            frame_interval_ms=args.frame_interval_ms
            if args.frame_interval_ms is not None
            else base.traffic.frame_interval_ms,
            slo_ms=args.slo_ms if args.slo_ms is not None else base.traffic.slo_ms,
            direct_rate=args.direct_rate
            if args.direct_rate is not None
            else base.traffic.direct_rate,
            direct_seconds=args.direct_seconds
            if args.direct_seconds is not None
            else base.traffic.direct_seconds,
            skip_direct=args.skip_direct or base.traffic.skip_direct,
            skip_disconnect=args.skip_disconnect or base.traffic.skip_disconnect,
            protocol=args.protocol,
        )
        data = DataSpec(
            db_mode=args.db_mode or base.data.db_mode,
            db_name=args.db_name if args.db_name is not None else base.data.db_name,
            block_device=args.block if args.block is not None else base.data.block_device,
            prefill_rows=args.prefill,
            store_full_content=args.store_full_content,
            accounting_mode=args.accounting or base.data.accounting_mode,
            accounts=args.accounts if args.accounts is not None else base.data.accounts,
            single_project=args.single_project,
            analytics=args.analytics,
            cases=args.cases,
            contention_checks=args.contention_checks,
            price_per_million=base.data.price_per_million,
        )
        return (
            RunSpec(
                experiment=exp,
                deployment=dep,
                traffic=traf,
                data=data,
                routing=RoutingSpec(router=args.router),
                observability=ObservabilitySpec(
                    request_probe=args.request_probe or base.observability.request_probe,
                    output_dir=args.output,
                ),
            ),
            bool(args.plan_only),
        )

    scenario = args.scenario
    check_mode = args.check
    accounting_mode = args.accounting
    if args.mode is not None:
        if scenario == "streaming":
            if args.mode not in ("regression", "acceptance"):
                raise ConfigError(
                    f"legacy --mode {args.mode!r} is invalid for streaming "
                    "(expected regression/acceptance; use --accounting for local/shared)"
                )
            if check_mode is not None and check_mode != args.mode:
                raise ConfigError(
                    f"conflicting flags: --mode={args.mode!r} conflicts with --check={check_mode!r}"
                )
            check_mode = args.mode
        elif scenario == "throughput":
            if args.mode not in ("local", "shared"):
                raise ConfigError(
                    f"legacy --mode {args.mode!r} is invalid for throughput "
                    "(expected local/shared; use --check for regression/acceptance)"
                )
            if accounting_mode is not None and accounting_mode != args.mode:
                raise ConfigError(
                    f"conflicting flags: --mode={args.mode!r} conflicts with "
                    f"--accounting={accounting_mode!r}"
                )
            accounting_mode = args.mode
        else:
            raise ConfigError(
                "do not use ambiguous --mode with mixed; use --check and --accounting"
            )

    is_throughput = scenario == "throughput"
    concurrencies = (
        _parse_int_csv(args.concurrencies, "--concurrencies")
        if args.concurrencies is not None
        else (64, 96, 128, 192, 256)
    )
    default_accounts = 1024 if is_throughput else max(512, (max(concurrencies) // 2) + 32)
    spec = RunSpec(
        experiment=ExperimentSpec(
            scenario=scenario,
            suite=None,
            profile="custom",
            check_mode=check_mode or "regression",
            repeats=args.repeats if args.repeats is not None else 1,
            warm_sec=args.warm_sec if args.warm_sec is not None else 15.0,
            ramp_sec=args.ramp_sec if args.ramp_sec is not None else 15.0,
            duration_sec=args.duration_sec if args.duration_sec is not None else 60.0,
            drain_timeout_sec=args.drain_timeout_sec if args.drain_timeout_sec is not None else 0.0,
        ),
        deployment=DeploymentSpec(
            workers=workers_val,
            topology=args.topology,
            cpu_plan=cpu_plan or auto_shared_cpu_plan(),
            loop=args.loop,
            http=args.http,
            disable_gc=args.disable_gc,
            request_pool=args.request_pool,
            engine_bin=resolved_engine_bin,
            allow_stale_engine=args.allow_stale_engine,
        ),
        traffic=TrafficSpec(
            concurrencies=concurrencies,
            rates=_parse_int_csv(args.rates, "--rates")
            if args.rates is not None
            else (10, 25, 50, 100, 200, 500, 1000, 2000),
            in_flight_limit=args.in_flight_limit if args.in_flight_limit is not None else 1024,
            prompt_bytes=args.prompt_bytes
            if args.prompt_bytes is not None
            else (1024 if is_throughput else 256),
            frames=args.frames if args.frames is not None else (0 if is_throughput else 400),
            ttft_ms=args.ttft_ms
            if args.ttft_ms is not None
            else (10.0 if is_throughput else 200.0),
            frame_interval_ms=args.frame_interval_ms
            if args.frame_interval_ms is not None
            else (0.0 if is_throughput else 25.0),
            slo_ms=args.slo_ms if args.slo_ms is not None else 250,
            direct_rate=args.direct_rate if args.direct_rate is not None else 2500,
            direct_seconds=args.direct_seconds if args.direct_seconds is not None else 60,
            skip_direct=args.skip_direct,
            skip_disconnect=args.skip_disconnect,
            protocol=args.protocol,
        ),
        data=DataSpec(
            db_mode=args.db_mode or "private-tmpfs",
            db_name=args.db_name,
            block_device=args.block,
            prefill_rows=args.prefill,
            store_full_content=args.store_full_content,
            accounting_mode=accounting_mode or "local",
            accounts=args.accounts if args.accounts is not None else default_accounts,
            single_project=args.single_project,
            analytics=args.analytics,
            cases=args.cases,
            contention_checks=args.contention_checks,
            price_per_million="1",
        ),
        routing=RoutingSpec(router=args.router),
        observability=ObservabilitySpec(
            request_probe=args.request_probe or "detail",
            output_dir=args.output,
        ),
    )
    return spec, bool(args.plan_only)


def _inspect_engine_plan(spec: RunSpec) -> dict[str, Any]:
    cur_sha = file_sha256(harness.GO_ENGINE_SRC)
    env_bin = os.environ.get("BENCH_ENGINE_BIN")
    raw_bin = spec.deployment.engine_bin or (Path(env_bin) if env_bin else None)
    if raw_bin is None:
        return {
            "mode": "source",
            "current_source_sha256": cur_sha,
            "prebuilt_checked": False,
        }
    engine_bin = raw_bin.expanduser().resolve()
    if not engine_bin.is_file():
        raise ConfigError(f"prebuilt Go engine binary not found: {engine_bin}")
    if not os.access(engine_bin, os.X_OK):
        raise ConfigError(f"prebuilt Go engine binary is not executable: {engine_bin}")
    meta = probe_engine_version(engine_bin)
    built_sha = meta.get("source_sha256", "")
    matches = bool(built_sha) and built_sha == cur_sha
    if not matches and not spec.deployment.allow_stale_engine:
        raise ConfigError(
            f"prebuilt Go engine source SHA256 mismatch: binary={built_sha or '<missing>'!r}, "
            f"current={cur_sha!r}"
        )
    return {
        "mode": "prebuilt",
        "binary_name": engine_bin.name,
        "binary_sha256": file_sha256(engine_bin),
        "build_version": meta.get("build_version", "unknown"),
        "built_source_sha256": built_sha,
        "current_source_sha256": cur_sha,
        "source_matches": matches,
        "prebuilt_checked": True,
    }


def main(argv: list[str] | None = None) -> int:
    """Execute ``python -m benchmark``."""
    try:
        specs, plan_only, run_contention = parse_args_to_run_specs(argv)
        allocations = [validate_run_spec(s) for s in specs]
        top_spec = max(specs, key=lambda spec: spec.deployment.workers)
        if run_contention and top_spec.deployment.workers < 2:
            raise ConfigError("--contention-checks requires --workers >= 2 with --topology ports")
        engine_plan = _inspect_engine_plan(specs[0])
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    if plan_only:
        if len(specs) == 1:
            plan = build_execution_plan(specs[0], allocations[0], engine_plan=engine_plan)
            if run_contention:
                plan["contention_checks"] = True
            print(json.dumps(plan, indent=2))
        else:
            plans = [
                build_execution_plan(s, a, engine_plan=engine_plan)
                for s, a in zip(specs, allocations, strict=True)
            ]
            print(
                json.dumps(
                    {
                        "schema_version": 1,
                        "plan_only": True,
                        "worker_sweep": [s.deployment.workers for s in specs],
                        "contention_checks": run_contention,
                        "plans": plans,
                    },
                    indent=2,
                )
            )
        return 0

    if any(s.observability.output_dir is None for s in specs):
        print("config error: --output <dir> is required unless --plan-only is set", file=sys.stderr)
        return 2

    for spec, allocation in zip(specs, allocations, strict=True):
        if spec.experiment.scenario == "streaming":
            from benchmark.streaming.run import run_from_spec

            run_from_spec(spec, allocation)
        elif spec.experiment.scenario == "throughput":
            from benchmark.throughput.run import run_from_spec

            run_from_spec(spec, allocation)
        else:
            print(
                f"config error: unsupported scenario {spec.experiment.scenario!r}", file=sys.stderr
            )
            return 2

    if run_contention:
        from benchmark.common.contention import run_contention_suite
        from benchmark.common.report import (
            _aggregate_run_verdict,
            _atomic_write_json,
            _atomic_write_text,
            render_summary_markdown,
        )

        assert top_spec.observability.output_dir is not None
        out_root = (
            top_spec.observability.output_dir.parent
            if len(specs) > 1
            else top_spec.observability.output_dir
        )
        cont_res = run_contention_suite(
            workers=top_spec.deployment.workers,
            accounting_mode=top_spec.data.accounting_mode,
            db_mode="private-disk" if top_spec.data.db_mode == "private-disk" else "private-tmpfs",
            cpu_plan=top_spec.deployment.cpu_plan,
            engine_bin=top_spec.deployment.engine_bin,
            allow_stale_engine=top_spec.deployment.allow_stale_engine,
            output_path=out_root / "contention_checks.json",
        )
        # Fold contention_checks into manifest.json, trial.json, and summary.md without clobbering
        # already-written timeline.ndjson or histograms.json.
        target_bundle_dir = top_spec.observability.output_dir
        manifest_path = target_bundle_dir / "manifest.json"
        trial_path = target_bundle_dir / "trial.json"
        if manifest_path.is_file() and trial_path.is_file():
            manifest_doc = json.loads(manifest_path.read_text(encoding="utf-8"))
            trial_doc = json.loads(trial_path.read_text(encoding="utf-8"))
            manifest_doc["contention_checks"] = cont_res
            trials_list = list(trial_doc.get("trials") or [])
            overall_verdict = _aggregate_run_verdict(
                trials_list,
                scenario=str(manifest_doc.get("scenario", "streaming")),
                calibration=manifest_doc.get("calibration"),
                calibration_status=manifest_doc.get("calibration_status"),
                disconnect_check=manifest_doc.get("disconnect_check"),
                contention_checks=cont_res,
            )
            trial_doc["verdict"] = overall_verdict
            trial_doc["contention_checks"] = cont_res
            _atomic_write_json(manifest_path, manifest_doc)
            _atomic_write_json(trial_path, trial_doc)
            _atomic_write_text(
                target_bundle_dir / "summary.md",
                render_summary_markdown(
                    manifest_doc,
                    trials_list,
                    overall_verdict,
                    disconnect_check=manifest_doc.get("disconnect_check"),
                ),
            )
        if not cont_res["all_passed"]:
            return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
