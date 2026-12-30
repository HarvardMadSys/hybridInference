"""Frozen benchmark RunSpec, presets, CPU topology plan, and preflight validation."""

from __future__ import annotations

import json
import math
import os
import platform
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from benchmark.common.protocols import (
    VALID_INPUT_PROFILES,
    InputProfileName,
    validate_input_profile_name,
    validate_protocol_name,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

ScenarioName = Literal["streaming", "throughput", "mixed"]
CheckMode = Literal["regression", "acceptance"]
AccountingMode = Literal["local", "shared"]
DbMode = Literal["shared-local", "private-tmpfs", "private-disk"]
TopologyMode = Literal["single", "ports", "proxy"]
RequestProbeMode = Literal["detail", "light", "no-log"]
MixedMode = Literal["sweep", "burst-compare", "recovery"]
LongPattern = Literal["smooth", "burst"]
SweepDirection = Literal["grid", "streams-fixed", "rates-fixed", "bidirectional"]
AccountContentionMode = Literal["disjoint", "same-project", "same-account"]

CPU_PLAN_VERSION = 1
_CPU_PLAN_ALLOWED_KEYS = frozenset(
    {"version", "gateway", "load", "mock", "postgres", "proxy", "nimbus"}
)
_VALID_SCENARIOS = frozenset({"streaming", "throughput", "mixed"})
_VALID_DB_MODES = frozenset({"shared-local", "private-tmpfs", "private-disk"})
_VALID_CHECK_MODES = frozenset({"regression", "acceptance"})
_VALID_ACCOUNTING_MODES = frozenset({"local", "shared"})
_VALID_TOPOLOGIES = frozenset({"single", "ports", "proxy"})
_VALID_LOOPS = frozenset({"uvloop", "asyncio", "auto"})
_VALID_HTTPS = frozenset({"httptools", "h11", "auto"})
_VALID_PROBES = frozenset({"detail", "light", "no-log"})
_VALID_PREFILL = frozenset({0, 1_000_000, 10_000_000})
_VALID_MIXED_MODES = frozenset({"sweep", "burst-compare", "recovery"})
_VALID_LONG_PATTERNS = frozenset({"smooth", "burst"})
_VALID_SWEEP_DIRECTIONS = frozenset({"grid", "streams-fixed", "rates-fixed", "bidirectional"})
_VALID_ACCOUNT_CONTENTION = frozenset({"disjoint", "same-project", "same-account"})


class ConfigError(ValueError):
    """Raised when benchmark configuration, CPU topology, or preflight checks fail."""


@dataclass(frozen=True)
class CpuPlan:
    """Role-partitioned CPU assignment for benchmark processes."""

    version: int = CPU_PLAN_VERSION
    gateway: tuple[int, ...] = ()
    load: tuple[int, ...] = ()
    mock: tuple[int, ...] = ()
    postgres: tuple[int, ...] = ()
    proxy: tuple[int, ...] = ()
    nimbus: tuple[int, ...] = ()
    shared: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize the CPU plan into a JSON-safe mapping."""
        return {
            "version": self.version,
            "gateway": list(self.gateway),
            "load": list(self.load),
            "mock": list(self.mock),
            "postgres": list(self.postgres),
            "proxy": list(self.proxy),
            "nimbus": list(self.nimbus),
            "shared": self.shared,
        }


@dataclass(frozen=True)
class CpuAllocation:
    """Validated per-role CPU allocation for a concrete run."""

    active_roles: dict[str, tuple[int, ...]]
    unused_gateway_cpus: tuple[int, ...]
    shared: bool
    topology_checked: bool
    allowed_cpus: tuple[int, ...] | None
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize the resolved CPU allocation."""
        return {
            "active_roles": {role: list(cpus) for role, cpus in self.active_roles.items()},
            "unused_gateway_cpus": list(self.unused_gateway_cpus),
            "shared": self.shared,
            "topology_checked": self.topology_checked,
            "allowed_cpus": list(self.allowed_cpus) if self.allowed_cpus is not None else None,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class ExperimentSpec:
    """Experiment identity, timing windows, and acceptance thresholds."""

    scenario: ScenarioName = "streaming"
    suite: str | None = None
    seed: int = 1
    profile: str = "custom"
    check_mode: CheckMode = "regression"
    repeats: int = 1
    warm_sec: float = 15.0
    ramp_sec: float = 15.0
    duration_sec: float = 60.0
    drain_timeout_sec: float = 0.0
    window_tolerance_pct: float = 1.0
    ttft_p99_budget_ms: float = 50.0
    error_rate_budget: float = 0.001
    interference_tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class DeploymentSpec:
    """Gateway process topology, runtime, CPU plan, and Go engine settings."""

    workers: int = 1
    topology: TopologyMode = "single"
    cpu_plan: CpuPlan | None = None
    loop: str = "uvloop"
    http: str = "httptools"
    disable_gc: bool = False
    request_pool: int = 4
    nofile_target: int = 65536
    engine_bin: Path | None = None
    allow_stale_engine: bool = False


@dataclass(frozen=True)
class ShortStageSpec:
    """One contiguous open-loop short-request stage in segmented/recovery mixed runs."""

    name: str
    rate: int
    duration_sec: float


@dataclass(frozen=True)
class MixedSpec:
    """Independent long-stream and short-request workload settings for ``scenario='mixed'``."""

    mode: MixedMode = "sweep"
    streams: tuple[int, ...] = (4,)
    rates: tuple[int, ...] = (0, 10)
    long_prompt_bytes: int = 256
    long_input_profile: InputProfileName = "custom"
    long_frames: int = 400
    long_ttft_ms: float = 200.0
    long_frame_interval_ms: float = 25.0
    long_pattern: LongPattern = "smooth"
    short_prompt_bytes: int = 1024
    short_input_profile: InputProfileName = "custom"
    short_frames: int = 0
    short_ttft_ms: float = 10.0
    short_frame_interval_ms: float = 0.0
    short_in_flight_limit: int = 1024
    short_slo_ms: int = 250
    short_warm_sec: float = 0.0
    include_single_controls: bool = True
    sweep_direction: SweepDirection = "grid"
    account_contention: AccountContentionMode = "disjoint"
    short_stages: tuple[ShortStageSpec, ...] = ()
    long_itl_p99_budget_ms: float | None = None
    long_ttft_p99_budget_ms: float | None = None
    short_e2e_p99_budget_ms: float | None = None
    short_goodput_ratio_budget: float | None = None


def parse_short_stages_spec(raw: str) -> tuple[ShortStageSpec, ...]:
    """Parse ``name:rate:sec,...`` into validated frozen ``ShortStageSpec`` entries."""
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        raise ConfigError("--short-stages must specify at least one name:rate:sec entry")
    stages: list[ShortStageSpec] = []
    seen: set[str] = set()
    for part in parts:
        fields = [f.strip() for f in part.split(":")]
        if len(fields) != 3:
            raise ConfigError(f"invalid --short-stages entry {part!r} (expected name:rate:sec)")
        name, rate_raw, dur_raw = fields
        if not name or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", name):
            raise ConfigError(f"invalid stage name {name!r} in --short-stages")
        if name in seen:
            raise ConfigError(f"duplicate stage name {name!r} in --short-stages")
        seen.add(name)
        try:
            rate = int(rate_raw)
            dur = float(dur_raw)
        except ValueError as exc:
            raise ConfigError(f"invalid numeric stage values in {part!r}") from exc
        if rate < 0 or rate > 100_000 or not math.isfinite(dur) or dur <= 0 or dur > 3600:
            raise ConfigError(f"out-of-range stage values in {part!r}")
        stages.append(ShortStageSpec(name=name, rate=rate, duration_sec=dur))
    return tuple(stages)


def format_short_stages_spec(stages: tuple[ShortStageSpec, ...] | list[ShortStageSpec]) -> str:
    """Serialize ``ShortStageSpec`` entries to CLI / Go ``name:rate:sec,...`` format."""
    return ",".join(f"{s.name}:{s.rate}:{s.duration_sec:g}" for s in stages)


def build_bidirectional_sweep_grid(
    sustainable_streams: int,
    sustainable_rps: int,
    *,
    fixed_fractions: tuple[float, ...] = (0.5, 0.8),
    sweep_fractions: tuple[float, ...] = (0.0, 0.25, 0.5, 0.75, 1.0),
) -> list[dict[str, Any]]:
    """Freeze baseline-scaled absolute ``(streams, rate)`` pairs for Section 6.2 bidirectional sweep."""
    if sustainable_streams < 1 or sustainable_rps < 1:
        raise ConfigError("sustainable_streams and sustainable_rps must be >= 1")
    grid: list[dict[str, Any]] = []
    seen: set[tuple[int, int]] = set()

    def _add(streams: int, rate: int, direction: str) -> None:
        key = (streams, rate)
        if streams == 0 and rate == 0:
            return
        if key not in seen:
            seen.add(key)
            grid.append(
                {
                    "streams": streams,
                    "rate": rate,
                    "direction": direction,
                    "is_single_control": streams == 0 or rate == 0,
                }
            )

    # Direction 1: Long-stream affected (fix C at 50%, 80%; sweep short RPS 0%..100%)
    for f_fix in fixed_fractions:
        fixed_c = max(1, round(sustainable_streams * f_fix))
        for f_sw in sweep_fractions:
            sw_r = 0 if f_sw == 0.0 else max(1, round(sustainable_rps * f_sw))
            _add(fixed_c, sw_r, "long_affected")

    # Direction 2: Short-request affected (fix RPS at 50%, 80%; sweep long C 0%..100%)
    for f_fix in fixed_fractions:
        fixed_r = max(1, round(sustainable_rps * f_fix))
        for f_sw in sweep_fractions:
            sw_c = 0 if f_sw == 0.0 else max(1, round(sustainable_streams * f_sw))
            _add(sw_c, fixed_r, "short_affected")

    return grid


@dataclass(frozen=True)
class TrafficSpec:
    """Streaming, short-request, and mixed workload shape."""

    concurrencies: tuple[int, ...] = (64,)
    rates: tuple[int, ...] = (10, 25)
    in_flight_limit: int = 1024
    prompt_bytes: int = 256
    frames: int = 400
    ttft_ms: float = 200.0
    frame_interval_ms: float = 25.0
    slo_ms: int = 250
    direct_rate: int = 2500
    direct_seconds: int = 60
    skip_direct: bool = False
    skip_disconnect: bool = False
    protocol: str = "chat"
    input_profile: InputProfileName = "custom"
    mixed: MixedSpec | None = None


@dataclass(frozen=True)
class DataSpec:
    """Database isolation, durability, accounting, and synthetic account setup."""

    db_mode: DbMode = "private-tmpfs"
    db_name: str | None = None
    block_device: Path | None = None
    prefill_rows: int = 0
    store_full_content: bool = False
    accounting_mode: AccountingMode = "local"
    accounts: int = 512
    single_project: bool = False
    analytics: bool = False
    cases: bool = False
    contention_checks: bool = False
    protocol_checks: bool = False
    compare_full_content: bool = False
    price_per_million: str = "1"


_VALID_ROUTERS = frozenset({"fixed", "hybrid", "routewise", "nimbus"})
_VALID_ROUTING_PROFILES = frozenset({"equalized", "differentiated"})
_VALID_NIMBUS_MODES = frozenset({"admit_all", "decline_50", "tool_bypass"})


@dataclass(frozen=True)
class RoutingSpec:
    """Router strategy selection and routing benchmark configuration."""

    router: str = "fixed"
    profile: Literal["equalized", "differentiated"] = "differentiated"
    routewise_candidates: int = 2
    routewise_hedge: bool = False
    nimbus_mode: str | None = None
    nimbus_cloud: Literal["fixed", "routewise"] = "fixed"
    frames_per_flush: int = 1
    profile_cpu: bool = False
    explicit_routing: bool = False
    config_version: str = "v1"


def is_routing_run(spec: RunSpec) -> bool:
    """Return True when *spec* should execute via the multi-endpoint routing harness."""
    return (
        spec.experiment.suite == "routing-smoke"
        or spec.routing.router != "fixed"
        or bool(spec.routing.explicit_routing)
    )


@dataclass(frozen=True)
class ObservabilitySpec:
    """Probe level, sampling interval, histogram schema, and output path."""

    request_probe: RequestProbeMode | None = None
    sample_interval_sec: float = 0.5
    histogram_version: str = "piecewise-v1"
    output_dir: Path | None = None


@dataclass(frozen=True)
class RunSpec:
    """Frozen, validated specification for one benchmark invocation."""

    experiment: ExperimentSpec = field(default_factory=ExperimentSpec)
    deployment: DeploymentSpec = field(default_factory=DeploymentSpec)
    traffic: TrafficSpec = field(default_factory=TrafficSpec)
    data: DataSpec = field(default_factory=DataSpec)
    routing: RoutingSpec = field(default_factory=RoutingSpec)
    observability: ObservabilitySpec = field(default_factory=ObservabilitySpec)

    def to_sanitized_dict(self) -> dict[str, Any]:
        """Serialize RunSpec with host-specific paths redacted."""
        raw = asdict(self)
        dep = raw["deployment"]
        if dep.get("engine_bin") is not None:
            dep["engine_bin"] = Path(dep["engine_bin"]).name
        data = raw["data"]
        if data.get("block_device") is not None:
            data["block_device"] = Path(data["block_device"]).name
        obs = raw["observability"]
        if obs.get("output_dir") is not None:
            obs["output_dir"] = Path(obs["output_dir"]).name
        return raw


def _parse_cpu_list_field(name: str, value: Any) -> tuple[int, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(
        isinstance(item, int) and not isinstance(item, bool) and item >= 0 for item in value
    ):
        raise ConfigError(f"cpu plan field {name!r} must be a list of non-negative integers")
    if len(set(value)) != len(value):
        raise ConfigError(f"cpu plan field {name!r} contains duplicate CPU IDs: {value}")
    return tuple(value)


def load_cpu_plan(path: Path) -> CpuPlan:
    """Load and validate the structure of a JSON CPU plan file."""
    if not path.is_file():
        raise ConfigError(f"CPU plan file does not exist: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"failed to parse CPU plan {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ConfigError("CPU plan JSON must be an object")
    unknown = sorted(set(payload) - _CPU_PLAN_ALLOWED_KEYS)
    if unknown:
        raise ConfigError(f"unknown keys in CPU plan: {', '.join(unknown)}")
    version = payload.get("version")
    if version != CPU_PLAN_VERSION:
        raise ConfigError(f"unsupported CPU plan version {version!r} (expected {CPU_PLAN_VERSION})")
    return CpuPlan(
        version=version,
        gateway=_parse_cpu_list_field("gateway", payload.get("gateway")),
        load=_parse_cpu_list_field("load", payload.get("load")),
        mock=_parse_cpu_list_field("mock", payload.get("mock")),
        postgres=_parse_cpu_list_field("postgres", payload.get("postgres")),
        proxy=_parse_cpu_list_field("proxy", payload.get("proxy")),
        nimbus=_parse_cpu_list_field("nimbus", payload.get("nimbus")),
        shared=False,
    )


def cpu_plan_from_legacy_seven(cpus_csv: str) -> CpuPlan:
    """Build a CpuPlan from throughput's legacy 7-CPU comma list."""
    parts = [p.strip() for p in cpus_csv.split(",") if p.strip()]
    if len(parts) != 7:
        raise ConfigError(f"legacy --cpus expects 7 distinct CPU IDs, got {len(parts)}")
    try:
        cores = [int(p) for p in parts]
    except ValueError as exc:
        raise ConfigError(f"legacy --cpus must contain integers: {cpus_csv!r}") from exc
    if any(c < 0 for c in cores) or len(set(cores)) != 7:
        raise ConfigError("legacy --cpus requires 7 distinct non-negative CPU IDs")
    return CpuPlan(
        version=CPU_PLAN_VERSION,
        gateway=(cores[0],),
        mock=(cores[1], cores[2]),
        load=(cores[3], cores[4]),
        postgres=(cores[5], cores[6]),
        shared=False,
    )


def auto_shared_cpu_plan() -> CpuPlan:
    """Create a shared (unpinned) CPU plan for smoke runs on the allowed cpuset."""
    allowed = detect_allowed_cpus()
    cpus = allowed if allowed else tuple(range(max(1, os.cpu_count() or 1)))
    return CpuPlan(
        version=CPU_PLAN_VERSION,
        gateway=(cpus[0],),
        load=cpus,
        mock=cpus,
        postgres=cpus,
        nimbus=cpus,
        shared=True,
    )


def detect_allowed_cpus() -> tuple[int, ...] | None:
    """Return the process's currently allowed logical CPU IDs when supported."""
    if hasattr(os, "sched_getaffinity"):
        try:
            return tuple(sorted(os.sched_getaffinity(0)))
        except OSError:
            return None
    return None


def _default_sibling_reader(cpu_id: int) -> str | None:
    path = Path(f"/sys/devices/system/cpu/cpu{cpu_id}/topology/thread_siblings_list")
    if not path.is_file():
        return None
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def validate_cpu_plan(
    plan: CpuPlan | None,
    *,
    workers: int,
    db_mode: DbMode,
    topology: TopologyMode = "single",
    use_nimbus: bool = False,
    allowed_cpus: tuple[int, ...] | None = None,
    sibling_reader: Callable[[int], str | None] | None = None,
) -> CpuAllocation:
    """Validate role budgets, overlap, allowed cpuset, and SMT sibling isolation."""
    if allowed_cpus is None:
        allowed_cpus = detect_allowed_cpus()
    if sibling_reader is None:
        sibling_reader = _default_sibling_reader

    if plan is None:
        return CpuAllocation(
            active_roles={},
            unused_gateway_cpus=(),
            shared=True,
            topology_checked=False,
            allowed_cpus=allowed_cpus,
            warnings=("no_cpu_plan_unpinned",),
        )

    if plan.version != CPU_PLAN_VERSION:
        raise ConfigError(f"unsupported CPU plan version {plan.version}")

    if plan.shared:
        gw_slice = (
            plan.gateway[:workers]
            if len(plan.gateway) >= workers
            else (
                tuple(plan.gateway[i % len(plan.gateway)] for i in range(workers))
                if plan.gateway
                else ()
            )
        )
        active = {
            "gateway": gw_slice,
            "load": plan.load,
            "mock": plan.mock,
        }
        if db_mode != "shared-local":
            active["postgres"] = plan.postgres
        return CpuAllocation(
            active_roles=active,
            unused_gateway_cpus=plan.gateway[workers:] if len(plan.gateway) > workers else (),
            shared=True,
            topology_checked=False,
            allowed_cpus=allowed_cpus,
            warnings=("shared_cpu_mode_smoke_only",),
        )

    if len(plan.gateway) < workers:
        raise ConfigError(
            f"CPU plan provides {len(plan.gateway)} gateway core(s), fewer than workers={workers}"
        )
    if not plan.load:
        raise ConfigError("CPU plan must assign at least one CPU to 'load'")
    if not plan.mock:
        raise ConfigError("CPU plan must assign at least one CPU to 'mock'")
    if db_mode != "shared-local" and not plan.postgres:
        raise ConfigError(
            f"CPU plan must assign at least one CPU to 'postgres' for db_mode={db_mode!r}"
        )
    if topology == "proxy" and not plan.proxy:
        raise ConfigError("CPU plan must assign at least one CPU to 'proxy' for proxy topology")
    if use_nimbus and not plan.nimbus:
        raise ConfigError("CPU plan must assign at least one CPU to 'nimbus'")

    active_roles: dict[str, tuple[int, ...]] = {
        "gateway": plan.gateway[:workers],
        "load": plan.load,
        "mock": plan.mock,
    }
    if db_mode != "shared-local":
        active_roles["postgres"] = plan.postgres
    if topology == "proxy":
        active_roles["proxy"] = plan.proxy
    if use_nimbus:
        active_roles["nimbus"] = plan.nimbus

    unused_gateway = plan.gateway[workers:]

    seen_cpu: dict[int, str] = {}
    for role, cpus in active_roles.items():
        for cpu in cpus:
            if cpu in seen_cpu:
                raise ConfigError(
                    f"CPU {cpu} overlaps between roles {seen_cpu[cpu]!r} and {role!r}"
                )
            seen_cpu[cpu] = role

    if allowed_cpus is not None:
        allowed_set = set(allowed_cpus)
        disallowed = sorted(cpu for cpu in seen_cpu if cpu not in allowed_set)
        if disallowed:
            raise ConfigError(
                f"CPU plan references CPUs outside allowed cpuset: {disallowed} "
                f"(allowed={list(allowed_cpus)})"
            )

    seen_siblings: dict[str, tuple[int, str]] = {}
    topology_checked = False
    warnings: list[str] = []
    for role, cpus in active_roles.items():
        for cpu in cpus:
            sig = sibling_reader(cpu)
            if sig is None:
                continue
            topology_checked = True
            if sig in seen_siblings:
                prev_cpu, prev_role = seen_siblings[sig]
                raise ConfigError(
                    f"CPUs {prev_cpu} ({prev_role}) and {cpu} ({role}) share SMT siblings ({sig}); "
                    "assign distinct physical cores"
                )
            seen_siblings[sig] = (cpu, role)

    if not topology_checked and platform.system() != "Linux":
        warnings.append("smt_topology_unavailable_non_linux")

    return CpuAllocation(
        active_roles=active_roles,
        unused_gateway_cpus=unused_gateway,
        shared=False,
        topology_checked=topology_checked,
        allowed_cpus=allowed_cpus,
        warnings=tuple(warnings),
    )


def validate_db_name(db_name: str) -> str:
    """Validate a disposable benchmark PostgreSQL database name."""
    if not re.fullmatch(r"[A-Za-z0-9_]+", db_name) or "_test_" not in db_name:
        raise ConfigError(
            f"benchmark DB name {db_name!r} must use [A-Za-z0-9_] and contain '_test_'"
        )
    return db_name


def validate_run_spec(
    spec: RunSpec,
    *,
    allow_existing_output: bool = False,
    allowed_cpus: tuple[int, ...] | None = None,
    sibling_reader: Callable[[int], str | None] | None = None,
) -> CpuAllocation:
    """Validate all RunSpec fields before starting any external resources."""
    exp, dep, traf, data, rout, obs = (
        spec.experiment,
        spec.deployment,
        spec.traffic,
        spec.data,
        spec.routing,
        spec.observability,
    )

    if exp.scenario not in _VALID_SCENARIOS:
        raise ConfigError(f"unsupported scenario {exp.scenario!r}")
    if exp.check_mode not in _VALID_CHECK_MODES:
        raise ConfigError(f"unsupported check mode {exp.check_mode!r}")
    if exp.repeats < 1:
        raise ConfigError("repeats must be >= 1")
    for fname, fval in (
        ("duration_sec", exp.duration_sec),
        ("ramp_sec", exp.ramp_sec),
        ("warm_sec", exp.warm_sec),
        ("drain_timeout_sec", exp.drain_timeout_sec),
        ("window_tolerance_pct", exp.window_tolerance_pct),
        ("sample_interval_sec", obs.sample_interval_sec),
        ("ttft_ms", traf.ttft_ms),
        ("frame_interval_ms", traf.frame_interval_ms),
    ):
        if not isinstance(fval, (int, float)) or isinstance(fval, bool) or not math.isfinite(fval):
            raise ConfigError(f"{fname} must be a finite number (got {fval!r})")
    if exp.duration_sec <= 0:
        raise ConfigError("duration_sec must be > 0")
    if exp.ramp_sec < 0 or exp.warm_sec < 0 or exp.drain_timeout_sec < 0:
        raise ConfigError("ramp_sec, warm_sec, and drain_timeout_sec must be >= 0")
    if exp.scenario == "throughput" and exp.warm_sec < 1:
        raise ConfigError("throughput warm_sec must be >= 1")

    if dep.workers < 1:
        raise ConfigError("workers must be >= 1")
    if dep.topology not in _VALID_TOPOLOGIES:
        raise ConfigError(f"unsupported topology {dep.topology!r}")
    if dep.topology == "proxy":
        raise ConfigError(
            "topology 'proxy' is not supported yet; use topology='ports' for multi-worker runs "
            "or topology='single' for single-worker runs"
        )
    if dep.workers > 1 and dep.topology != "ports":
        raise ConfigError(
            f"multi-worker execution (workers={dep.workers}) requires topology='ports' "
            f"(got topology={dep.topology!r})"
        )
    if dep.loop not in _VALID_LOOPS:
        raise ConfigError(f"unsupported loop {dep.loop!r}")
    if dep.http not in _VALID_HTTPS:
        raise ConfigError(f"unsupported http {dep.http!r}")
    if dep.request_pool < 2:
        raise ConfigError("request_pool must be >= 2")
    if dep.engine_bin is not None and not dep.engine_bin.is_file():
        raise ConfigError(f"prebuilt Go engine binary does not exist: {dep.engine_bin}")

    if rout.router not in _VALID_ROUTERS:
        raise ConfigError(
            f"unsupported router {rout.router!r}; expected one of {sorted(_VALID_ROUTERS)}"
        )
    if rout.profile not in _VALID_ROUTING_PROFILES:
        raise ConfigError(
            f"unsupported routing profile {rout.profile!r}; "
            f"expected one of {sorted(_VALID_ROUTING_PROFILES)}"
        )
    if rout.routewise_candidates < 2 or rout.routewise_candidates > 32:
        raise ConfigError(
            f"routewise_candidates must be in 2..32 (got {rout.routewise_candidates})"
        )
    if rout.nimbus_mode is not None and rout.nimbus_mode not in _VALID_NIMBUS_MODES:
        raise ConfigError(
            f"unsupported nimbus_mode {rout.nimbus_mode!r}; "
            f"expected one of {sorted(_VALID_NIMBUS_MODES)}"
        )
    if (rout.router != "fixed" or rout.explicit_routing) and exp.scenario != "mixed":
        raise ConfigError(
            f"only router='fixed' is supported for scenario={exp.scenario!r}; "
            f"routing evaluation requires --scenario mixed or --suite routing-smoke"
        )
    if rout.routewise_hedge:
        if rout.profile == "equalized":
            raise ConfigError(
                "conflicting flags: --routewise-hedge cannot be combined with "
                "--routing-profile equalized (hedging requires differentiated latency fixtures)"
            )
        if exp.suite == "routing-smoke":
            raise ConfigError(
                "conflicting flags: --routewise-hedge cannot be combined with "
                "--suite routing-smoke (routing-smoke already runs hedge-disabled and hedge-enabled cases)"
            )
        if rout.router != "routewise":
            raise ConfigError(
                f"conflicting flags: --routewise-hedge requires --router routewise "
                f"(got router={rout.router!r})"
            )
    if rout.nimbus_cloud not in ("fixed", "routewise"):
        raise ConfigError("invalid --nimbus-cloud")
    if rout.nimbus_cloud == "routewise" and (
        rout.router != "nimbus" or rout.nimbus_mode != "decline_50"
    ):
        raise ConfigError(
            "--nimbus-cloud routewise requires --router nimbus --nimbus-mode decline_50"
        )
    if not 1 <= rout.frames_per_flush <= 64:
        raise ConfigError("--frames-per-flush must be in 1..64")
    if (rout.frames_per_flush > 1 or rout.profile_cpu) and not is_routing_run(spec):
        raise ConfigError("--frames-per-flush and --profile-cpu require routing evaluation")
    if rout.nimbus_mode is not None:
        if exp.suite == "routing-smoke":
            raise ConfigError(
                "conflicting flags: --nimbus-mode cannot be combined with "
                "--suite routing-smoke (routing-smoke already runs admit_all, decline_50, and tool_bypass)"
            )
        if rout.router != "nimbus":
            raise ConfigError(
                f"conflicting flags: --nimbus-mode requires --router nimbus "
                f"(got router={rout.router!r})"
            )
    if rout.routewise_candidates != 2 and (
        not is_routing_run(spec) or (exp.suite != "routing-smoke" and rout.router != "routewise")
    ):
        raise ConfigError(
            "conflicting flags: --routewise-candidates requires --router routewise "
            "or --suite routing-smoke"
        )
    try:
        validate_protocol_name(traf.protocol)
        validate_input_profile_name(traf.input_profile)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    if data.compare_full_content and not data.protocol_checks:
        raise ConfigError(
            "--compare-full-content requires --protocol-checks (or --suite protocol-smoke)"
        )
    if data.protocol_checks and traf.skip_direct:
        raise ConfigError(
            "--protocol-checks / --suite protocol-smoke requires direct calibration "
            "and cannot be combined with --skip-direct"
        )

    if data.db_mode not in _VALID_DB_MODES:
        raise ConfigError(f"unsupported db_mode {data.db_mode!r}")
    if data.accounting_mode not in _VALID_ACCOUNTING_MODES:
        raise ConfigError(f"unsupported accounting_mode {data.accounting_mode!r}")
    if data.prefill_rows not in _VALID_PREFILL:
        raise ConfigError(f"prefill_rows must be one of {sorted(_VALID_PREFILL)}")
    if data.prefill_rows == 10_000_000 and data.db_mode != "private-disk":
        raise ConfigError("10M prefill rows require db_mode='private-disk'")
    if data.accounts < 1:
        raise ConfigError("accounts must be >= 1")
    if data.db_name is not None:
        validate_db_name(data.db_name)
    if data.block_device is not None and not data.block_device.is_file():
        raise ConfigError(f"block device stat file is not readable: {data.block_device}")

    if obs.request_probe is not None and obs.request_probe not in _VALID_PROBES:
        raise ConfigError(f"unsupported request_probe {obs.request_probe!r}")
    if obs.sample_interval_sec <= 0:
        raise ConfigError("sample_interval_sec must be > 0")
    if (
        obs.output_dir is not None
        and not allow_existing_output
        and obs.output_dir.exists()
        and (obs.output_dir.is_file() or any(obs.output_dir.iterdir()))
    ):
        raise ConfigError(
            f"output directory already exists and must not be reused: {obs.output_dir}"
        )

    if exp.scenario == "streaming":
        if not traf.concurrencies or any(c <= 0 for c in traf.concurrencies):
            raise ConfigError("concurrencies must be non-empty positive integers")
        if len(set(traf.concurrencies)) != len(traf.concurrencies):
            raise ConfigError(
                "duplicate values in concurrencies are not allowed; use --repeats for repeated trials"
            )
        if traf.frames < 1 or traf.ttft_ms < 0 or traf.frame_interval_ms < 0:
            raise ConfigError("streaming frames must be >= 1 and latencies >= 0")
        if traf.prompt_bytes < 1:
            raise ConfigError("prompt_bytes must be >= 1")
        if data.prefill_rows != 0:
            raise ConfigError("streaming does not support --prefill yet")
        if data.analytics:
            raise ConfigError("streaming does not support --analytics yet")
        if data.cases:
            raise ConfigError("streaming does not support --cases yet")
    elif exp.scenario == "throughput":
        if not traf.rates or any(r <= 0 for r in traf.rates):
            raise ConfigError("rates must be non-empty positive integers")
        if len(set(traf.rates)) != len(traf.rates):
            raise ConfigError(
                "duplicate values in rates are not allowed; use --repeats for repeated trials"
            )
        if min(traf.direct_rate, traf.direct_seconds, traf.in_flight_limit, traf.slo_ms) < 1:
            raise ConfigError("direct_rate, direct_seconds, in_flight_limit, slo_ms must be >= 1")
        if not float(exp.duration_sec).is_integer() or not float(exp.warm_sec).is_integer():
            raise ConfigError(
                "throughput warm_sec and duration_sec must be whole integers (no fractional seconds)"
            )
        warm_i, dur_i = int(exp.warm_sec), int(exp.duration_sec)
        if warm_i > 3600 or dur_i > 3600 or traf.direct_seconds > 3600:
            raise ConfigError("throughput window durations must be <= 3600 seconds")
        if traf.frames < 0 or traf.frames > 4:
            raise ConfigError(
                f"throughput frames must be in 0..4 (got {traf.frames}); Go engine rejects frames > 4"
            )
        if traf.prompt_bytes < 64 or traf.prompt_bytes > 1_048_576:
            raise ConfigError("throughput prompt_bytes must be in 64..1048576")
        if any(r > 100_000 for r in traf.rates) or traf.direct_rate > 100_000:
            raise ConfigError("throughput rates and direct_rate must be <= 100000 RPS")
        for r in traf.rates:
            if r * dur_i > 2_000_000 or r * warm_i > 2_000_000:
                raise ConfigError(
                    f"throughput planned requests (rate={r} * seconds) exceed Go engine cap of 2,000,000"
                )
        eff_direct_rate = max(traf.direct_rate, math.ceil(max(traf.rates) * 1.25))
        if eff_direct_rate > 100_000:
            raise ConfigError(f"effective direct calibration rate {eff_direct_rate} exceeds 100000")
        if (
            eff_direct_rate * min(dur_i, traf.direct_seconds) > 2_000_000
            or eff_direct_rate * min(warm_i, traf.direct_seconds) > 2_000_000
        ):
            raise ConfigError(
                "direct calibration planned requests exceed Go engine cap of 2,000,000"
            )
        if data.cases and dep.workers > 1:
            raise ConfigError(
                "throughput --cases is single-worker only; use --contention-checks or "
                "python -m benchmark.common.contention for multi-worker shared-state checks"
            )
        if data.cases and (
            data.accounts < 24 or data.single_project or obs.request_probe != "detail"
        ):
            raise ConfigError("cases requires >=24 independent accounts with detail probe")
        if data.db_mode == "shared-local":
            raise ConfigError(
                "throughput requires an isolated private PostgreSQL database "
                "(private-tmpfs or private-disk)"
            )
        if traf.skip_direct:
            raise ConfigError(
                "throughput does not support --skip-direct; direct headroom calibration is required"
            )
        if traf.skip_disconnect:
            raise ConfigError(
                "throughput does not support --skip-disconnect (streaming-only option)"
            )
    elif exp.scenario == "mixed":
        mx = traf.mixed
        if mx is None:
            raise ConfigError("scenario 'mixed' requires TrafficSpec.mixed configuration")
        if mx.mode not in _VALID_MIXED_MODES:
            raise ConfigError(f"unsupported mixed mode {mx.mode!r}")
        if mx.long_pattern not in _VALID_LONG_PATTERNS:
            raise ConfigError(f"unsupported long_pattern {mx.long_pattern!r}")
        if mx.sweep_direction not in _VALID_SWEEP_DIRECTIONS:
            raise ConfigError(f"unsupported sweep_direction {mx.sweep_direction!r}")
        if mx.account_contention not in _VALID_ACCOUNT_CONTENTION:
            raise ConfigError(f"unsupported account_contention {mx.account_contention!r}")
        if mx.long_input_profile not in VALID_INPUT_PROFILES:
            raise ConfigError(f"unsupported mixed long_input_profile {mx.long_input_profile!r}")
        if mx.short_input_profile not in VALID_INPUT_PROFILES:
            raise ConfigError(f"unsupported mixed short_input_profile {mx.short_input_profile!r}")
        if not mx.streams or any(c < 0 for c in mx.streams):
            raise ConfigError("mixed streams must be non-empty non-negative integers")
        if len(set(mx.streams)) != len(mx.streams):
            raise ConfigError("duplicate values in mixed streams are not allowed")
        if not mx.rates or any(r < 0 for r in mx.rates):
            raise ConfigError("mixed rates must be non-empty non-negative integers")
        if len(set(mx.rates)) != len(mx.rates):
            raise ConfigError("duplicate values in mixed rates are not allowed")
        for fname, fval in (
            ("long_ttft_ms", mx.long_ttft_ms),
            ("long_frame_interval_ms", mx.long_frame_interval_ms),
            ("short_ttft_ms", mx.short_ttft_ms),
            ("short_frame_interval_ms", mx.short_frame_interval_ms),
            ("short_warm_sec", mx.short_warm_sec),
        ):
            if (
                not isinstance(fval, (int, float))
                or isinstance(fval, bool)
                or not math.isfinite(fval)
            ):
                raise ConfigError(f"mixed {fname} must be a finite number (got {fval!r})")
        for bname, bval in (
            ("long_itl_p99_budget_ms", mx.long_itl_p99_budget_ms),
            ("long_ttft_p99_budget_ms", mx.long_ttft_p99_budget_ms),
            ("short_e2e_p99_budget_ms", mx.short_e2e_p99_budget_ms),
        ):
            if bval is not None and (
                not isinstance(bval, (int, float))
                or isinstance(bval, bool)
                or not math.isfinite(bval)
                or float(bval) <= 0.0
            ):
                raise ConfigError(f"mixed {bname} must be a finite number > 0 (got {bval!r})")
        if mx.short_goodput_ratio_budget is not None:
            grb = mx.short_goodput_ratio_budget
            if (
                not isinstance(grb, (int, float))
                or isinstance(grb, bool)
                or not math.isfinite(grb)
                or not (0.0 < float(grb) <= 1.0)
            ):
                raise ConfigError(
                    f"mixed short_goodput_ratio_budget must be finite in (0, 1] (got {grb!r})"
                )
        for stg in mx.short_stages:
            if (
                not isinstance(stg.duration_sec, (int, float))
                or isinstance(stg.duration_sec, bool)
                or not math.isfinite(stg.duration_sec)
                or stg.duration_sec <= 0.0
            ):
                raise ConfigError(
                    f"mixed stage {stg.name!r} duration_sec must be finite and > 0 "
                    f"(got {stg.duration_sec!r})"
                )
        if mx.long_frames < 1 or mx.long_ttft_ms < 0 or mx.long_frame_interval_ms < 0:
            raise ConfigError("mixed long_frames must be >= 1 and latencies >= 0")
        if mx.long_prompt_bytes < 1:
            raise ConfigError("mixed long_prompt_bytes must be >= 1")
        if mx.short_frames < 0 or mx.short_frames > 4:
            raise ConfigError(f"mixed short_frames must be in 0..4 (got {mx.short_frames})")
        if mx.short_ttft_ms < 0 or mx.short_frame_interval_ms < 0:
            raise ConfigError("mixed short latencies must be >= 0")
        if mx.short_prompt_bytes < 64 or mx.short_prompt_bytes > 1_048_576:
            raise ConfigError("mixed short_prompt_bytes must be in 64..1048576")
        if mx.short_in_flight_limit < 1 or mx.short_slo_ms < 1 or mx.short_warm_sec < 0:
            raise ConfigError("mixed short_in_flight_limit/short_slo_ms must be >= 1 and warm >= 0")
        if any(r > 100_000 for r in mx.rates):
            raise ConfigError("mixed rates must be <= 100000 RPS")
        for r in mx.rates:
            if round(r * exp.duration_sec) > 2_000_000:
                raise ConfigError(
                    f"mixed short planned requests (rate={r} * duration={exp.duration_sec}) "
                    "exceed Go engine cap of 2,000,000"
                )
        if mx.mode == "burst-compare":
            if not any(c > 0 for c in mx.streams):
                raise ConfigError("mixed mode 'burst-compare' requires at least one streams > 0")
        elif mx.mode == "recovery":
            if not any(c > 0 for c in mx.streams):
                raise ConfigError("mixed mode 'recovery' requires at least one streams > 0")
            if len(mx.short_stages) < 3:
                raise ConfigError(
                    "mixed mode 'recovery' requires >= 3 short_stages (e.g. low, overload, recovery)"
                )
            stage_rates = [s.rate for s in mx.short_stages]
            peak_rate = max(stage_rates)
            if peak_rate <= stage_rates[0] or stage_rates[-1] >= peak_rate:
                raise ConfigError(
                    "mixed recovery stages must rise to an overload peak above the initial rate "
                    "and fall back below peak in the final recovery stage"
                )
            total_stage_planned = sum(round(s.rate * s.duration_sec) for s in mx.short_stages)
            if total_stage_planned <= 0 or total_stage_planned > 2_000_000:
                raise ConfigError("mixed recovery planned short requests must be in 1..2000000")
        else:
            if not any(c > 0 or r > 0 for c in mx.streams for r in mx.rates):
                raise ConfigError("mixed requires at least one non-zero streams or rates workload")
            if mx.short_stages:
                total_stage_planned = sum(round(s.rate * s.duration_sec) for s in mx.short_stages)
                if total_stage_planned > 2_000_000:
                    raise ConfigError("mixed short_stages exceed Go engine cap of 2,000,000")
        both_active = any(c > 0 for c in mx.streams) and (
            any(r > 0 for r in mx.rates) or any(s.rate > 0 for s in mx.short_stages)
        )
        if data.single_project and mx.account_contention == "disjoint":
            raise ConfigError(
                "conflicting flags: --single-project cannot be combined with "
                "account_contention='disjoint'"
            )
        if (
            mx.account_contention in ("disjoint", "same-project")
            and data.accounts < 2
            and both_active
        ):
            raise ConfigError(
                f"mixed account_contention={mx.account_contention!r} requires accounts >= 2 "
                "so long and short workloads use distinct keys"
            )
        if any(c > 0 for c in mx.streams) and exp.ramp_sec > 0:
            long_nom_sec = (
                mx.long_ttft_ms + max(0, mx.long_frames - 1) * mx.long_frame_interval_ms
            ) / 1000.0
            eff_win_sec = (
                sum(s.duration_sec for s in mx.short_stages)
                if mx.mode == "recovery" or mx.short_stages
                else exp.duration_sec
            )
            if exp.ramp_sec + eff_win_sec <= long_nom_sec:
                raise ConfigError(
                    f"mixed ramp_sec ({exp.ramp_sec:g}s) + duration_sec ({eff_win_sec:g}s) "
                    f"must exceed one long stream cycle ({long_nom_sec:.2f}s) so in-window "
                    "long streams can start and produce paired TTFT samples"
                )
        if data.db_mode == "shared-local":
            raise ConfigError(
                "mixed requires an isolated private PostgreSQL database "
                "(private-tmpfs or private-disk)"
            )
        if data.prefill_rows != 0:
            raise ConfigError("mixed does not support --prefill yet")
        if data.analytics:
            raise ConfigError("mixed does not support --analytics yet")
        if data.cases:
            raise ConfigError("mixed does not support --cases yet")
        if traf.skip_disconnect:
            raise ConfigError("mixed does not support --skip-disconnect (streaming-only option)")
        if is_routing_run(spec):
            if rout.frames_per_flush > 1 and (
                exp.suite == "routing-smoke"
                or rout.nimbus_mode == "tool_bypass"
                or mx.long_frames < 3
                or 0 in mx.streams
            ):
                raise ConfigError(
                    "--frames-per-flush requires a single routing strategy with long streams of at least three frames"
                )
            if traf.protocol != "chat" and not (
                traf.protocol == "messages"
                and rout.router == "nimbus"
                and exp.suite != "routing-smoke"
                and rout.nimbus_mode != "tool_bypass"
            ):
                raise ConfigError(
                    f"routing evaluation supports protocol='chat' only outside Nimbus admission trials "
                    f"(got protocol={traf.protocol!r})"
                )
            if (
                traf.input_profile != "custom"
                or mx.long_input_profile != "custom"
                or mx.short_input_profile != "custom"
            ):
                raise ConfigError(
                    "routing evaluation currently supports input_profile='custom' only "
                    f"(got input_profile={traf.input_profile!r}, "
                    f"long_input_profile={mx.long_input_profile!r}, "
                    f"short_input_profile={mx.short_input_profile!r})"
                )
            if data.protocol_checks or data.compare_full_content:
                raise ConfigError(
                    "routing evaluation cannot be combined with --protocol-checks "
                    "or --compare-full-content yet"
                )
            if mx.mode != "sweep":
                raise ConfigError(
                    f"routing evaluation only supports --mixed-mode sweep (got {mx.mode!r})"
                )
            if mx.short_stages:
                raise ConfigError(
                    "routing evaluation does not support --short-stages; use --rates instead"
                )
            if any(
                b is not None
                for b in (
                    mx.long_itl_p99_budget_ms,
                    mx.long_ttft_p99_budget_ms,
                    mx.short_e2e_p99_budget_ms,
                    mx.short_goodput_ratio_budget,
                )
            ):
                raise ConfigError(
                    "routing evaluation does not support mixed SLO target budgets "
                    "(--long-itl-p99-budget-ms / --long-ttft-p99-budget-ms / "
                    "--short-e2e-p99-budget-ms / --short-goodput-ratio-budget)"
                )

    return validate_cpu_plan(
        dep.cpu_plan,
        workers=dep.workers,
        db_mode=data.db_mode,
        topology=dep.topology,
        use_nimbus=(rout.router == "nimbus" or exp.suite == "routing-smoke"),
        allowed_cpus=allowed_cpus,
        sibling_reader=sibling_reader,
    )


def preset_run_spec(
    suite: str,
    *,
    output_dir: Path | None = None,
    cpu_plan: CpuPlan | None = None,
    db_mode: DbMode | None = None,
    engine_bin: Path | None = None,
    allow_stale_engine: bool = False,
) -> RunSpec:
    """Build a versioned preset RunSpec by suite name."""
    if suite == "smoke":
        return RunSpec(
            experiment=ExperimentSpec(
                scenario="streaming",
                suite="smoke",
                profile="smoke",
                check_mode="regression",
                repeats=1,
                ramp_sec=1.0,
                duration_sec=6.0,
                drain_timeout_sec=10.0,
            ),
            deployment=DeploymentSpec(
                workers=1,
                topology="single",
                cpu_plan=cpu_plan or auto_shared_cpu_plan(),
                engine_bin=engine_bin,
                allow_stale_engine=allow_stale_engine,
            ),
            traffic=TrafficSpec(
                concurrencies=(2,),
                prompt_bytes=256,
                frames=100,
                ttft_ms=10.0,
                frame_interval_ms=20.0,
                skip_direct=False,
                skip_disconnect=False,
            ),
            data=DataSpec(
                db_mode=db_mode or "private-tmpfs",
                accounts=16,
                accounting_mode="local",
                price_per_million="1",
            ),
            observability=ObservabilitySpec(request_probe="detail", output_dir=output_dir),
        )
    if suite == "throughput-smoke":
        return RunSpec(
            experiment=ExperimentSpec(
                scenario="throughput",
                suite="throughput-smoke",
                profile="throughput-smoke",
                repeats=1,
                warm_sec=1.0,
                duration_sec=3.0,
            ),
            deployment=DeploymentSpec(
                workers=1,
                topology="single",
                cpu_plan=cpu_plan or auto_shared_cpu_plan(),
                request_pool=4,
                engine_bin=engine_bin,
                allow_stale_engine=allow_stale_engine,
            ),
            traffic=TrafficSpec(
                rates=(10, 25),
                prompt_bytes=1024,
                frames=0,
                ttft_ms=10.0,
                frame_interval_ms=0.0,
                direct_rate=50,
                direct_seconds=2,
                in_flight_limit=128,
                slo_ms=250,
            ),
            data=DataSpec(
                db_mode=db_mode or "private-tmpfs",
                accounts=24,
                accounting_mode="local",
                price_per_million="1",
            ),
            observability=ObservabilitySpec(request_probe="detail", output_dir=output_dir),
        )
    if suite == "mixed-smoke":
        return RunSpec(
            experiment=ExperimentSpec(
                scenario="mixed",
                suite="mixed-smoke",
                profile="mixed-smoke",
                check_mode="regression",
                repeats=1,
                ramp_sec=1.0,
                duration_sec=4.0,
                drain_timeout_sec=15.0,
            ),
            deployment=DeploymentSpec(
                workers=2,
                topology="ports",
                cpu_plan=cpu_plan or auto_shared_cpu_plan(),
                request_pool=4,
                engine_bin=engine_bin,
                allow_stale_engine=allow_stale_engine,
            ),
            traffic=TrafficSpec(
                concurrencies=(2,),
                rates=(10,),
                prompt_bytes=256,
                frames=40,
                ttft_ms=80.0,
                frame_interval_ms=25.0,
                slo_ms=250,
                in_flight_limit=128,
                skip_direct=False,
                skip_disconnect=False,
                mixed=MixedSpec(
                    mode="sweep",
                    streams=(2,),
                    rates=(10,),
                    long_prompt_bytes=256,
                    long_frames=40,
                    long_ttft_ms=80.0,
                    long_frame_interval_ms=25.0,
                    long_pattern="smooth",
                    short_prompt_bytes=512,
                    short_frames=0,
                    short_ttft_ms=10.0,
                    short_frame_interval_ms=0.0,
                    short_in_flight_limit=128,
                    short_slo_ms=250,
                    include_single_controls=True,
                    sweep_direction="grid",
                    account_contention="disjoint",
                ),
            ),
            data=DataSpec(
                db_mode=db_mode or "private-tmpfs",
                accounts=24,
                accounting_mode="shared",
                price_per_million="1",
            ),
            observability=ObservabilitySpec(request_probe="detail", output_dir=output_dir),
        )
    if suite == "protocol-smoke":
        return RunSpec(
            experiment=ExperimentSpec(
                scenario="streaming",
                suite="protocol-smoke",
                profile="protocol-smoke",
                check_mode="regression",
                repeats=1,
                ramp_sec=1.0,
                duration_sec=6.0,
                drain_timeout_sec=15.0,
            ),
            deployment=DeploymentSpec(
                workers=1,
                topology="single",
                cpu_plan=cpu_plan or auto_shared_cpu_plan(),
                engine_bin=engine_bin,
                allow_stale_engine=allow_stale_engine,
            ),
            traffic=TrafficSpec(
                concurrencies=(2,),
                prompt_bytes=1024,
                frames=100,
                ttft_ms=10.0,
                frame_interval_ms=20.0,
                skip_direct=False,
                skip_disconnect=False,
                protocol="messages",
                input_profile="short_en_1k",
            ),
            data=DataSpec(
                db_mode=db_mode or "private-tmpfs",
                accounts=16,
                accounting_mode="local",
                protocol_checks=True,
                price_per_million="1",
            ),
            observability=ObservabilitySpec(request_probe="detail", output_dir=output_dir),
        )
    if suite == "routing-smoke":
        return RunSpec(
            experiment=ExperimentSpec(
                scenario="mixed",
                suite="routing-smoke",
                profile="routing-smoke",
                check_mode="regression",
                repeats=1,
                ramp_sec=1.0,
                duration_sec=3.0,
                drain_timeout_sec=20.0,
            ),
            deployment=DeploymentSpec(
                workers=1,
                topology="ports",
                cpu_plan=cpu_plan or auto_shared_cpu_plan(),
                request_pool=4,
                engine_bin=engine_bin,
                allow_stale_engine=allow_stale_engine,
            ),
            traffic=TrafficSpec(
                concurrencies=(2,),
                rates=(6,),
                prompt_bytes=256,
                frames=20,
                ttft_ms=60.0,
                frame_interval_ms=25.0,
                slo_ms=500,
                in_flight_limit=128,
                skip_direct=True,
                skip_disconnect=False,
                mixed=MixedSpec(
                    mode="sweep",
                    streams=(2,),
                    rates=(6,),
                    long_prompt_bytes=256,
                    long_frames=20,
                    long_ttft_ms=60.0,
                    long_frame_interval_ms=25.0,
                    long_pattern="smooth",
                    short_prompt_bytes=256,
                    short_frames=0,
                    short_ttft_ms=10.0,
                    short_frame_interval_ms=0.0,
                    short_in_flight_limit=128,
                    short_slo_ms=500,
                    include_single_controls=False,
                    sweep_direction="grid",
                    account_contention="disjoint",
                ),
            ),
            data=DataSpec(
                db_mode=db_mode or "private-tmpfs",
                accounts=16,
                accounting_mode="shared",
                price_per_million="1",
            ),
            routing=RoutingSpec(
                router="fixed",
                profile="differentiated",
                routewise_candidates=2,
                routewise_hedge=False,
            ),
            observability=ObservabilitySpec(request_probe="detail", output_dir=output_dir),
        )
    raise ConfigError(
        f"unknown benchmark suite {suite!r} "
        "(available: smoke, throughput-smoke, mixed-smoke, protocol-smoke, routing-smoke)"
    )


def expand_mixed_combinations(spec: RunSpec) -> list[dict[str, Any]]:
    """Expand a validated mixed ``RunSpec`` into ordered, deduplicated trial definitions."""
    exp, traf = spec.experiment, spec.traffic
    mx = traf.mixed
    if mx is None:
        raise ConfigError("expand_mixed_combinations requires TrafficSpec.mixed")

    combos: list[dict[str, Any]] = []
    seen_keys: set[tuple[Any, ...]] = set()

    def _add_trial(
        *,
        streams: int,
        rate: int,
        pattern: LongPattern,
        role: str,
        stages: tuple[ShortStageSpec, ...] = (),
        duration_override_sec: float | None = None,
    ) -> None:
        if streams == 0 and rate == 0 and not stages:
            return
        stages_key = tuple((s.name, s.rate, s.duration_sec) for s in stages)
        dur = (
            duration_override_sec
            if duration_override_sec is not None
            else (sum(s.duration_sec for s in stages) if stages else exp.duration_sec)
        )
        dedup = (streams, rate, pattern, stages_key, dur)
        if dedup in seen_keys:
            return
        seen_keys.add(dedup)
        combos.append(
            {
                "phase": "gateway_mixed",
                "role": role,
                "streams": streams,
                "rate": rate,
                "long_pattern": pattern,
                "account_contention": mx.account_contention,
                "short_stages": [asdict(s) for s in stages],
                "is_single_control": (streams == 0) or (rate == 0 and not stages),
                "ramp_sec": exp.ramp_sec,
                "duration_sec": dur,
            }
        )

    if mx.mode == "recovery":
        rec_total_dur = sum(s.duration_sec for s in mx.short_stages)
        for conc in mx.streams:
            if conc <= 0:
                continue
            if mx.include_single_controls:
                _add_trial(
                    streams=conc,
                    rate=0,
                    pattern=mx.long_pattern,
                    role="single_long_control",
                    duration_override_sec=rec_total_dur,
                )
                _add_trial(
                    streams=0,
                    rate=0,
                    pattern="smooth",
                    role="single_short_control",
                    stages=mx.short_stages,
                )
            _add_trial(
                streams=conc,
                rate=0,
                pattern=mx.long_pattern,
                role="recovery",
                stages=mx.short_stages,
            )
        return combos

    if mx.mode == "burst-compare":
        pos_streams = [c for c in mx.streams if c > 0]
        pos_rates = [r for r in mx.rates if r > 0]
        target_rates = pos_rates or [0]
        for conc in pos_streams:
            for rate in target_rates:
                if mx.include_single_controls and rate > 0:
                    _add_trial(streams=conc, rate=0, pattern="smooth", role="single_long_control")
                    _add_trial(streams=conc, rate=0, pattern="burst", role="single_long_control")
                    _add_trial(streams=0, rate=rate, pattern="smooth", role="single_short_control")
                _add_trial(streams=conc, rate=rate, pattern="smooth", role="smooth_compare")
                _add_trial(streams=conc, rate=rate, pattern="burst", role="burst_compare")
        return combos

    # mode == "sweep"
    mixed_pairs: list[tuple[int, int, str]] = []
    if mx.sweep_direction == "bidirectional":
        # Direction 1: fix each C>0, sweep all R; Direction 2: fix each R>0, sweep all C.
        for conc in mx.streams:
            if conc > 0:
                for rate in mx.rates:
                    mixed_pairs.append((conc, rate, "long_affected"))
        for rate in mx.rates:
            if rate > 0:
                for conc in mx.streams:
                    mixed_pairs.append((conc, rate, "short_affected"))
    elif mx.sweep_direction == "streams-fixed":
        for conc in mx.streams:
            for rate in mx.rates:
                mixed_pairs.append((conc, rate, "long_affected"))
    elif mx.sweep_direction == "rates-fixed":
        for rate in mx.rates:
            for conc in mx.streams:
                mixed_pairs.append((conc, rate, "short_affected"))
    else:
        for conc in mx.streams:
            for rate in mx.rates:
                mixed_pairs.append((conc, rate, "grid"))

    if mx.include_single_controls:
        for conc, rate, _dir in mixed_pairs:
            if conc > 0 and rate > 0:
                _add_trial(
                    streams=conc, rate=0, pattern=mx.long_pattern, role="single_long_control"
                )
                _add_trial(
                    streams=0, rate=rate, pattern=mx.long_pattern, role="single_short_control"
                )

    for conc, rate, role in mixed_pairs:
        eff_role = (
            "single_long_control"
            if (conc > 0 and rate == 0)
            else ("single_short_control" if (conc == 0 and rate > 0) else role)
        )
        _add_trial(streams=conc, rate=rate, pattern=mx.long_pattern, role=eff_role)

    return combos


def mixed_calibration_window(spec: RunSpec) -> tuple[float, float]:
    """Compute direct-calibration ``(ramp_sec, duration_sec)`` that guarantees in-window samples."""
    exp, mx = spec.experiment, spec.traffic.mixed
    if mx is None:
        return exp.ramp_sec, exp.duration_sec
    eff_win_sec = (
        sum(s.duration_sec for s in mx.short_stages)
        if mx.mode == "recovery" or mx.short_stages
        else exp.duration_sec
    )
    max_c = max(mx.streams) if mx.streams else 0
    if max_c <= 0:
        return 0.0, min(eff_win_sec, 3.0)
    long_nom_sec = (
        mx.long_ttft_ms + max(0, mx.long_frames - 1) * mx.long_frame_interval_ms
    ) / 1000.0
    if exp.ramp_sec <= 0:
        return 0.0, min(eff_win_sec, max(3.0, round(long_nom_sec + 1.5, 3)))
    cal_ramp = round(min(exp.ramp_sec, max(1.0, long_nom_sec * 0.5)), 3)
    min_needed_dur = max(3.0, (long_nom_sec - cal_ramp) + 2.5)
    cal_dur = round(min(eff_win_sec, min_needed_dur), 3)
    if cal_ramp + cal_dur <= long_nom_sec:
        cal_ramp = exp.ramp_sec
        cal_dur = eff_win_sec
    return cal_ramp, cal_dur


def build_execution_plan(
    spec: RunSpec,
    allocation: CpuAllocation,
    *,
    engine_plan: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a read-only execution plan for ``--plan-only`` without starting services."""
    exp, dep, traf, data = spec.experiment, spec.deployment, spec.traffic, spec.data
    combinations: list[dict[str, Any]] = []
    skipped_reasons: list[str] = []

    if exp.scenario == "streaming":
        if not traf.skip_direct:
            combinations.append(
                {
                    "phase": "calibration_direct",
                    "concurrency": max(traf.concurrencies),
                    "duration_sec": exp.ramp_sec + exp.duration_sec,
                }
            )
        else:
            skipped_reasons.append("direct_calibration_skipped_by_flag")
        for conc in traf.concurrencies:
            for rep in range(1, exp.repeats + 1):
                combinations.append(
                    {
                        "phase": "gateway_streaming",
                        "concurrency": conc,
                        "repeat": rep,
                        "ramp_sec": exp.ramp_sec,
                        "duration_sec": exp.duration_sec,
                    }
                )
        if not traf.skip_disconnect:
            combinations.append({"phase": "disconnect_check", "concurrency": 16, "duration_sec": 5})
        else:
            skipped_reasons.append("disconnect_check_skipped_by_flag")
        est_sec = (
            sum(
                float(c.get("duration_sec", 0.0)) + float(c.get("ramp_sec", 0.0))
                for c in combinations
            )
            + 15.0
        )
        est_fd = max(256, max(traf.concurrencies) * 2 + 256)
    elif exp.scenario == "mixed":
        mx = traf.mixed
        assert mx is not None
        max_c = max(mx.streams) if mx.streams else 0
        max_r = max(
            [*(mx.rates or (0,)), *(s.rate for s in mx.short_stages)],
            default=0,
        )
        if is_routing_run(spec):
            from benchmark.routing.specs import resolve_cases_for_spec, routing_trials

            for case, streams, rate, rep in routing_trials(spec, resolve_cases_for_spec(spec)):
                combinations.append(
                    {
                        "phase": "routing_case",
                        "case_id": case.case_id,
                        "strategy": case.strategy,
                        "profile": case.profile,
                        "expected_router_class": case.expected_router_class,
                        "expected_candidate_count": case.expected_candidate_count,
                        "streams": streams,
                        "rate": rate,
                        "repeat": rep,
                        "ramp_sec": 0.0 if case.run_tool_bypass_probes else exp.ramp_sec,
                        "duration_sec": 2.0 if case.run_tool_bypass_probes else exp.duration_sec,
                        "nimbus_mode": case.nimbus_mode,
                        "expect_hedge": case.expect_hedge,
                        "expect_fallback": case.expect_fallback,
                        "frames_per_flush": spec.routing.frames_per_flush,
                        "profile_cpu": spec.routing.profile_cpu,
                    }
                )
            est_sec = (
                sum(
                    float(c.get("duration_sec", 0.0)) + float(c.get("ramp_sec", 0.0)) + 8.0
                    for c in combinations
                )
                + 15.0
            )
            est_fd = max(256, (max_c + mx.short_in_flight_limit) * 2 + 256)
        else:
            if not traf.skip_direct:
                cal_ramp, cal_dur = mixed_calibration_window(spec)
                combinations.append(
                    {
                        "phase": "calibration_direct_mixed",
                        "streams": max_c,
                        "rate": max_r,
                        "long_pattern": mx.long_pattern,
                        "ramp_sec": cal_ramp,
                        "duration_sec": cal_dur,
                    }
                )
            else:
                skipped_reasons.append("direct_calibration_skipped_by_flag")
            expanded = expand_mixed_combinations(spec)
            for item in expanded:
                for rep in range(1, exp.repeats + 1):
                    combinations.append({**item, "repeat": rep})
            est_sec = (
                sum(
                    float(c.get("duration_sec", 0.0)) + float(c.get("ramp_sec", 0.0))
                    for c in combinations
                )
                + 20.0
            )
            est_fd = max(256, (max_c + mx.short_in_flight_limit) * 2 + 256)
    else:
        combinations.append(
            {
                "phase": "calibration_direct",
                "rate": max(traf.direct_rate, int(max(traf.rates) * 1.25 + 0.9999)),
                "duration_sec": min(exp.duration_sec, traf.direct_seconds)
                + min(exp.warm_sec, traf.direct_seconds),
            }
        )
        if data.cases:
            combinations.append({"phase": "fault_cases", "duration_sec": 15.0})
        for rate in traf.rates:
            for rep in range(1, exp.repeats + 1):
                combinations.append(
                    {
                        "phase": "gateway_throughput",
                        "rate": rate,
                        "repeat": rep,
                        "warm_sec": exp.warm_sec,
                        "duration_sec": exp.duration_sec,
                    }
                )
        est_sec = (
            sum(
                float(c.get("duration_sec", 0.0)) + float(c.get("warm_sec", 0.0))
                for c in combinations
            )
            + 20.0
        )
        est_fd = max(256, traf.in_flight_limit * 2 + 256)

    return {
        "schema_version": 1,
        "plan_only": True,
        "run_spec": spec.to_sanitized_dict(),
        "cpu_allocation": allocation.to_dict(),
        "combinations": combinations,
        "trial_count": len(combinations),
        "estimated_duration_sec": round(est_sec, 1),
        "resource_budget": {
            "workers": dep.workers,
            "db_mode": data.db_mode,
            "min_nofile": est_fd,
            "pg_request_pool_per_worker": dep.request_pool,
            "pg_request_pool_total": dep.request_pool * dep.workers,
            "accounts": data.accounts,
        },
        "engine": dict(engine_plan)
        if engine_plan is not None
        else {
            "mode": "prebuilt" if dep.engine_bin is not None else "source",
            "binary_name": dep.engine_bin.name
            if dep.engine_bin is not None
            else "gateway_bench_engine",
        },
        "skipped_reasons": skipped_reasons,
    }
