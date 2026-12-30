"""Routing evaluation suite (Fixed, Composable Hybrid, RouteWise, Nimbus UDS) for benchmarks."""

from __future__ import annotations

from benchmark.routing.assertions import (
    evaluate_routing_case,
    summarize_routing_suite,
)
from benchmark.routing.specs import (
    EndpointFixture,
    NimbusMode,
    RoutingCaseSpec,
    RoutingProfile,
    RoutingStrategy,
    build_fixed_baseline_case,
    build_fixed_paired_case,
    build_hybrid_paired_case,
    build_nimbus_case,
    build_routewise_case,
    build_routing_case_for_strategy,
    build_routing_smoke_cases,
)

__all__ = [
    "EndpointFixture",
    "NimbusMode",
    "RoutingCaseSpec",
    "RoutingProfile",
    "RoutingStrategy",
    "build_fixed_baseline_case",
    "build_fixed_paired_case",
    "build_hybrid_paired_case",
    "build_nimbus_case",
    "build_routewise_case",
    "build_routing_case_for_strategy",
    "build_routing_smoke_cases",
    "evaluate_routing_case",
    "summarize_routing_suite",
]
