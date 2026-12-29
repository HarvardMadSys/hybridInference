"""Frozen routing benchmark fixture specifications for Fixed, Hybrid, RouteWise, and Nimbus."""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import product
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from benchmark.common.config import RunSpec

RoutingStrategy = Literal["fixed", "hybrid", "routewise", "nimbus"]
RoutingProfile = Literal["equalized", "differentiated"]
NimbusMode = Literal["admit_all", "decline_50", "tool_bypass"]

VALID_ROUTING_STRATEGIES = frozenset({"fixed", "hybrid", "routewise", "nimbus"})
VALID_ROUTING_PROFILES = frozenset({"equalized", "differentiated"})
VALID_NIMBUS_MODES = frozenset({"admit_all", "decline_50", "tool_bypass"})
VALID_ROUTEWISE_CANDIDATE_COUNTS = frozenset({2, 8, 16})

HYBRID_FIXED_BEHAVIOR_NOTE = (
    "HybridRouter and shared FixedRouter still differ in affinity updates, primary-claim "
    "re-selection, and fallback circuit timing (see AGENTS.md section 6.2 and composable "
    "hybrid routing design section 6.1); benchmark results do not authorize changing defaults."
)

_NIMBUS_TOKENIZER_NOTE = (
    "Nimbus UDS lease simulator uses a synthetic character-based tokenizer "
    "(tokenizer_capacity_valid=false); do not use for real tokenizer capacity claims."
)

_NIMBUS_MODE_FLAGS: dict[NimbusMode, tuple[str, bool, bool, bool, bool, bool]] = {
    "admit_all": (
        "NimbusRouter UDS lease simulator: 100% local admission",
        True,
        False,
        False,
        True,
        False,
    ),
    "decline_50": (
        "NimbusRouter UDS lease simulator: deterministic ~50% EngineDeclined -> cloud",
        True,
        True,
        False,
        False,
        False,
    ),
    "tool_bypass": (
        "NimbusRouter UDS lease simulator: forced tool_choice direct-to-cloud (0 Acquire)",
        False,
        True,
        True,
        False,
        True,
    ),
}


@dataclass(frozen=True)
class EndpointFixture:
    """Declarative specification for one alias-identified loopback Mock endpoint."""

    alias: str
    deployment_type: Literal["self_hosted", "provider_api"]
    weight: float = 1.0
    price_per_million: str = "1"
    kind: Literal["openai_compat", "sglang"] = "openai_compat"
    provider_label: str | None = None
    provider_type: Literal["on_demand", "concurrency"] = "on_demand"
    admission: Literal["nimbus"] | None = None
    ttft_ms: float | None = None
    long_ttft_ms: float | None = None
    short_ttft_ms: float | None = None
    fail_status: int = 0
    fail_every: int = 0

    def to_mock_spec(self, *, short_stream_single_frame: bool = False) -> dict[str, Any]:
        """Serialize to a ``gateway_bench_engine mock --endpoints-file`` entry."""
        doc: dict[str, Any] = {
            "alias": self.alias,
            "addr": "127.0.0.1:0",
            "frame_source_tag": self.alias,
        }
        if self.admission == "nimbus":
            doc["nimbus_local"] = True
        if short_stream_single_frame:
            doc["short_stream_single_frame"] = True
        for key in ("ttft_ms", "long_ttft_ms", "short_ttft_ms"):
            val = getattr(self, key)
            if val is not None:
                doc[key] = float(val)
        if self.fail_status >= 400:
            doc["fail_status"] = int(self.fail_status)
            if self.fail_every > 0:
                doc["fail_every"] = int(self.fail_every)
        return doc


@dataclass(frozen=True)
class RoutingCaseSpec:
    """Frozen end-to-end routing benchmark case with explicit behavioral assertions."""

    case_id: str
    strategy: RoutingStrategy
    profile: RoutingProfile
    description: str
    catalog_router: Literal["fixed", "routewise", "nimbus"]
    expected_router_class: Literal["FixedRouter", "HybridRouter", "RouteWiseRouter", "NimbusRouter"]
    endpoints: tuple[EndpointFixture, ...]
    router_params: tuple[tuple[str, Any], ...] = ()
    expected_candidate_count: int = 1
    expect_local_hits: bool = False
    expect_cloud_hits: bool = False
    expect_zero_local_hits: bool = False
    expect_zero_cloud_hits: bool = False
    expect_fallback: bool = False
    expect_hedge: bool = False
    expect_hedge_disabled: bool = False
    expect_probes: bool = False
    trigger_active_probe: bool = False
    nimbus_mode: NimbusMode | None = None
    run_tool_bypass_probes: bool = False
    allow_diff_endpoint_ttft: bool = False
    paired_with: str | None = None
    notes: tuple[str, ...] = field(default_factory=tuple)

    def router_params_dict(self) -> dict[str, Any]:
        """Return a fresh JSON-serializable ``router_params`` dict for ``MODEL_CATALOG``."""
        return dict(self.router_params)

    def to_summary_dict(self) -> dict[str, Any]:
        """Return a sanitized summary suitable for ``manifest.json`` and ``--plan-only``."""
        return {
            "case_id": self.case_id,
            "strategy": self.strategy,
            "profile": self.profile,
            "description": self.description,
            "catalog_router": self.catalog_router,
            "expected_router_class": self.expected_router_class,
            "expected_candidate_count": self.expected_candidate_count,
            "endpoint_aliases": [ep.alias for ep in self.endpoints],
            "local_aliases": [
                ep.alias for ep in self.endpoints if ep.deployment_type == "self_hosted"
            ],
            "cloud_aliases": [
                ep.alias for ep in self.endpoints if ep.deployment_type == "provider_api"
            ],
            "router_params": self.router_params_dict(),
            "expect_fallback": self.expect_fallback,
            "expect_hedge": self.expect_hedge,
            "expect_probes": self.expect_probes,
            "nimbus_mode": self.nimbus_mode,
            "paired_with": self.paired_with,
            "notes": list(self.notes),
        }


def build_fixed_baseline_case(profile: RoutingProfile = "equalized") -> RoutingCaseSpec:
    """Single-endpoint FixedRouter baseline for throughput/overhead anchoring."""
    return RoutingCaseSpec(
        case_id=f"fixed_single_{profile}",
        strategy="fixed",
        profile=profile,
        description="Single-endpoint FixedRouter baseline",
        catalog_router="fixed",
        expected_router_class="FixedRouter",
        endpoints=(
            EndpointFixture(
                alias="fixed-local-0",
                deployment_type="self_hosted",
                weight=1.0,
                price_per_million="1",
                provider_label="bench-fixed-local",
            ),
        ),
        expected_candidate_count=1,
        expect_local_hits=True,
        expect_zero_cloud_hits=True,
    )


def build_fixed_paired_case(
    profile: RoutingProfile = "differentiated",
    *,
    with_fallback: bool = True,
) -> RoutingCaseSpec:
    """Paired local + cloud FixedRouter case matching the HybridRouter endpoint set."""
    diff = profile == "differentiated"
    return RoutingCaseSpec(
        case_id=f"fixed_paired_{profile}",
        strategy="fixed",
        profile=profile,
        description=(
            "FixedRouter over paired self_hosted + provider_api endpoints"
            + (" with primary fallback" if with_fallback else "")
        ),
        catalog_router="fixed",
        expected_router_class="FixedRouter",
        endpoints=(
            EndpointFixture(
                alias="pair-local-0",
                deployment_type="self_hosted",
                weight=0.5,
                price_per_million="1",
                provider_label="bench-pair-local",
                fail_status=503 if with_fallback else 0,
                fail_every=4 if with_fallback else 0,
            ),
            EndpointFixture(
                alias="pair-cloud-0",
                deployment_type="provider_api",
                weight=0.5,
                price_per_million="3" if diff else "1",
                provider_label="bench-pair-cloud",
            ),
        ),
        expected_candidate_count=2,
        expect_local_hits=True,
        expect_cloud_hits=True,
        expect_fallback=with_fallback,
    )


def build_hybrid_paired_case(
    profile: RoutingProfile = "differentiated",
    *,
    with_fallback: bool = True,
) -> RoutingCaseSpec:
    """Composable HybridRouter case using the exact same endpoints & weights as Fixed paired."""
    fixed_ref = build_fixed_paired_case(profile, with_fallback=with_fallback)
    return RoutingCaseSpec(
        case_id=f"hybrid_paired_{profile}",
        strategy="hybrid",
        profile=profile,
        description=(
            "Composable HybridRouter (router=fixed, hybrid_composition=true) over paired "
            "self_hosted + provider_api endpoints"
            + (" with cross-domain fallback" if with_fallback else "")
        ),
        catalog_router="fixed",
        expected_router_class="HybridRouter",
        endpoints=fixed_ref.endpoints,
        router_params=(("hybrid_composition", True),),
        expected_candidate_count=2,
        expect_local_hits=True,
        expect_cloud_hits=True,
        expect_fallback=with_fallback,
        paired_with=fixed_ref.case_id,
        notes=(HYBRID_FIXED_BEHAVIOR_NOTE,),
    )


def _rw_endpoint(
    alias: str,
    dep_type: Literal["self_hosted", "provider_api"],
    price: str,
    label: str,
    ttft_ms: float | None,
    *,
    fail_status: int = 0,
    fail_every: int = 0,
) -> EndpointFixture:
    return EndpointFixture(
        alias=alias,
        deployment_type=dep_type,
        weight=1.0,
        price_per_million=price,
        provider_label=label,
        ttft_ms=ttft_ms,
        long_ttft_ms=ttft_ms,
        short_ttft_ms=ttft_ms,
        fail_status=fail_status,
        fail_every=fail_every,
    )


def build_routewise_case(
    profile: RoutingProfile = "differentiated",
    *,
    candidate_count: int = 2,
    hedge: bool = False,
    with_fallback: bool = False,
    trigger_probe: bool = True,
) -> RoutingCaseSpec:
    """Build a RouteWiseRouter fixture supporting 2/8/16 candidates, probes, retries, and hedging."""
    if candidate_count < 2 or candidate_count > 32:
        raise ValueError(f"RouteWise candidate_count must be in 2..32, got {candidate_count}")

    base_params: list[tuple[str, Any]] = [
        ("fallback_mode", "policy"),
        ("routewise_probe_enabled", False),
        ("db_bootstrap_enabled", False),
        ("random_seed", 7),
    ]
    if hedge:
        endpoints = [
            _rw_endpoint("rw-primary-slow", "self_hosted", "1", "bench-rw-primary", 520.0),
            _rw_endpoint("rw-backup-fast", "provider_api", "4", "bench-rw-backup", 15.0),
            *[
                _rw_endpoint(
                    f"rw-extra-{i}",
                    "provider_api",
                    str(4 + i),
                    f"bench-rw-extra-{i}",
                    80.0 + i * 10.0,
                )
                for i in range(2, candidate_count)
            ],
        ]
        return RoutingCaseSpec(
            case_id=f"routewise_c{candidate_count}_hedge",
            strategy="routewise",
            profile="differentiated",
            description=(
                f"RouteWiseRouter ({candidate_count} candidates) with probability_target hedging "
                "over slow primary + fast backup"
            ),
            catalog_router="routewise",
            expected_router_class="RouteWiseRouter",
            endpoints=tuple(endpoints),
            router_params=(
                ("budget_alpha", 0.0),
                ("latency_slo_sec", 0.30),
                ("latency_hedge_mode", "probability_target"),
                *base_params,
            ),
            expected_candidate_count=candidate_count,
            expect_local_hits=True,
            expect_cloud_hits=True,
            expect_hedge=True,
            expect_probes=trigger_probe,
            trigger_active_probe=trigger_probe,
            allow_diff_endpoint_ttft=True,
        )

    diff = profile == "differentiated"
    # Integer USD/1M prices avoid binary-float half-micro-USD quantization drift vs SQL round().
    endpoints = []
    for i in range(candidate_count):
        ep_ttft = (
            (35.0 if i == 0 else 20.0 + i * 10.0)
            if (diff and with_fallback)
            else ((45.0 + i * 15.0) if diff else None)
        )
        endpoints.append(
            _rw_endpoint(
                f"rw-ep-{i}",
                "self_hosted" if i == 0 else "provider_api",
                str(i + 1) if diff else "1",
                f"bench-rw-ep-{i}",
                ep_ttft,
                fail_status=503 if (with_fallback and i == 0) else 0,
                fail_every=3 if (with_fallback and i == 0) else 0,
            )
        )

    suffix = "fallback" if with_fallback else profile
    return RoutingCaseSpec(
        case_id=f"routewise_c{candidate_count}_{suffix}",
        strategy="routewise",
        profile=profile,
        description=(
            f"RouteWiseRouter ({candidate_count} candidates, hedge disabled)"
            + (" with primary failure re-solve/retry" if with_fallback else f" ({profile})")
        ),
        catalog_router="routewise",
        expected_router_class="RouteWiseRouter",
        endpoints=tuple(endpoints),
        router_params=(
            ("budget_alpha", 0.0 if with_fallback else 0.5),
            ("latency_slo_sec", 3.0),
            ("latency_hedge_mode", "disabled"),
            *base_params,
        ),
        expected_candidate_count=candidate_count,
        # Equalized candidates share price/latency, so LP may legitimately select cloud or local.
        expect_local_hits=(diff or with_fallback),
        expect_cloud_hits=with_fallback,
        expect_fallback=with_fallback,
        expect_hedge_disabled=True,
        expect_probes=trigger_probe,
        trigger_active_probe=trigger_probe,
        allow_diff_endpoint_ttft=diff,
    )


def build_nimbus_case(
    profile: RoutingProfile = "differentiated",
    *,
    mode: NimbusMode = "admit_all",
    use_cloud_routewise: bool = False,
) -> RoutingCaseSpec:
    """Build a NimbusRouter fixture with standalone UDS lease simulator, local SGLang, and cloud pool."""
    if mode not in VALID_NIMBUS_MODES:
        raise ValueError(f"unsupported Nimbus mode {mode!r}")
    diff = profile == "differentiated"
    endpoints = (
        EndpointFixture(
            alias="nimbus-local-sglang",
            deployment_type="self_hosted",
            weight=1.0,
            price_per_million="1",
            provider_label="bench-nimbus-local",
            admission="nimbus",
        ),
        EndpointFixture(
            alias="nimbus-cloud-0",
            deployment_type="provider_api",
            weight=0.5,
            price_per_million="3" if diff else "1",
            provider_label="bench-nimbus-cloud-0",
        ),
        EndpointFixture(
            alias="nimbus-cloud-1",
            deployment_type="provider_api",
            weight=0.5,
            price_per_million="4" if diff else "1",
            provider_label="bench-nimbus-cloud-1",
        ),
    )

    params_items: list[tuple[str, Any]] = [
        ("cloud_ttft", {"fixed_ms": 100.0, "per_input_token_ms": 0.0}),
    ]
    if use_cloud_routewise:
        params_items.append(
            (
                "routewise",
                {
                    "budget_alpha": 0.5,
                    "latency_hedge_mode": "disabled",
                    "routewise_probe_enabled": False,
                    "db_bootstrap_enabled": False,
                    "random_seed": 7,
                },
            )
        )

    desc, exp_local, exp_cloud, zero_local, zero_cloud, bypass = _NIMBUS_MODE_FLAGS[mode]
    return RoutingCaseSpec(
        case_id=f"nimbus_{mode}_{profile}" + ("_routewise" if use_cloud_routewise else ""),
        strategy="nimbus",
        profile=profile,
        description=desc,
        catalog_router="nimbus",
        expected_router_class="NimbusRouter",
        endpoints=endpoints,
        router_params=tuple(params_items),
        expected_candidate_count=len(endpoints),
        expect_local_hits=exp_local,
        expect_cloud_hits=exp_cloud,
        expect_zero_local_hits=zero_local,
        expect_zero_cloud_hits=zero_cloud,
        nimbus_mode=mode,
        run_tool_bypass_probes=bypass,
        notes=(_NIMBUS_TOKENIZER_NOTE,),
    )


def build_routing_smoke_cases(
    *,
    profile: RoutingProfile = "differentiated",
    routewise_candidates: int = 2,
    include_equalized_overhead: bool = True,
) -> list[RoutingCaseSpec]:
    """Build the ``routing-smoke`` case list covering Section 7 & Section 9 without duplicates."""
    equalized_cases = [
        build_fixed_baseline_case("equalized"),
        build_fixed_paired_case("equalized", with_fallback=False),
        build_hybrid_paired_case("equalized", with_fallback=False),
        build_routewise_case(
            "equalized",
            candidate_count=routewise_candidates,
            hedge=False,
            with_fallback=False,
            trigger_probe=True,
        ),
        build_nimbus_case("equalized", mode="admit_all"),
    ]
    if profile == "equalized":
        return equalized_cases

    cases: list[RoutingCaseSpec] = list(equalized_cases) if include_equalized_overhead else []
    # Differentiated behavioral cases: fallback, cross-domain hybrid, RouteWise fallback + hedge,
    # and Nimbus decline_50 + tool_bypass (admit_all is already covered by equalized Stage 1 when
    # include_equalized_overhead=True since admit_all hits only the local endpoint).
    cases.extend(
        [
            build_fixed_paired_case(profile, with_fallback=True),
            build_hybrid_paired_case(profile, with_fallback=True),
            build_routewise_case(
                profile,
                candidate_count=routewise_candidates,
                hedge=False,
                with_fallback=True,
                trigger_probe=True,
            ),
            build_routewise_case(
                "differentiated",
                candidate_count=routewise_candidates,
                hedge=True,
                with_fallback=False,
                trigger_probe=True,
            ),
            *([] if include_equalized_overhead else [build_nimbus_case(profile, mode="admit_all")]),
            build_nimbus_case(profile, mode="decline_50"),
            build_nimbus_case(profile, mode="tool_bypass"),
        ]
    )
    return cases


def build_routing_case_for_strategy(
    *,
    strategy: RoutingStrategy,
    profile: RoutingProfile = "differentiated",
    routewise_candidates: int = 2,
    routewise_hedge: bool = False,
    nimbus_mode: NimbusMode = "admit_all",
    use_cloud_routewise: bool = False,
    with_fallback: bool = False,
    single_baseline: bool = False,
) -> RoutingCaseSpec:
    """Build a single ``RoutingCaseSpec`` for ``--scenario mixed --router <strategy>``."""
    if strategy == "fixed":
        return (
            build_fixed_baseline_case(profile)
            if single_baseline
            else build_fixed_paired_case(profile, with_fallback=with_fallback)
        )
    if strategy == "hybrid":
        return build_hybrid_paired_case(profile, with_fallback=with_fallback)
    if strategy == "routewise":
        return build_routewise_case(
            profile,
            candidate_count=routewise_candidates,
            hedge=routewise_hedge,
            with_fallback=with_fallback and not routewise_hedge,
            trigger_probe=True,
        )
    if strategy == "nimbus":
        return build_nimbus_case(profile, mode=nimbus_mode, use_cloud_routewise=use_cloud_routewise)
    raise ValueError(f"unsupported routing strategy {strategy!r}")


def resolve_cases_for_spec(spec: RunSpec) -> list[RoutingCaseSpec]:
    """Resolve the ordered ``RoutingCaseSpec`` list for a routing ``RunSpec``."""
    rout = spec.routing
    if spec.experiment.suite == "routing-smoke":
        return build_routing_smoke_cases(
            profile=rout.profile,
            routewise_candidates=rout.routewise_candidates,
            include_equalized_overhead=True,
        )
    return [
        build_routing_case_for_strategy(
            strategy=rout.router,  # type: ignore[arg-type]
            profile=rout.profile,
            routewise_candidates=rout.routewise_candidates,
            routewise_hedge=bool(rout.routewise_hedge),
            nimbus_mode=rout.nimbus_mode or "admit_all",
            use_cloud_routewise=rout.nimbus_cloud == "routewise",
            with_fallback=(rout.profile == "differentiated" and not rout.routewise_hedge),
        )
    ]


def routing_trials(
    spec: RunSpec, cases: list[RoutingCaseSpec]
) -> list[tuple[RoutingCaseSpec, int, int, int]]:
    """Expand the same case order for dry runs and execution."""
    mixed = spec.traffic.mixed
    assert mixed is not None
    return [
        (case, streams, rate, repeat)
        for case in cases
        for streams, rate in (
            [(0, 0)] if case.run_tool_bypass_probes else product(mixed.streams, mixed.rates)
        )
        if case.run_tool_bypass_probes or streams or rate
        for repeat in range(1, spec.experiment.repeats + 1)
    ]
