"""Tests for RouteWise cost-layer primitives (effective cost, envelope, LP)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from routing.routewise.envelope import CostEnvelopeEstimator
from routing.routewise.lp import LPCandidate, solve_cost_budgeted_mean_ttft


@pytest.mark.unit
def test_envelope_returns_observed_percentiles_once_calibrated():
    """Any pool past the min-sample gate reports observed P_lower / P_upper."""
    estimator = CostEnvelopeEstimator(lower_percentile=0, upper_percentile=100, min_samples=1)

    estimator.observe("m", 0.02, now=1.0)
    estimator.observe("m", 0.10, now=2.0)
    estimator.observe("m", 0.50, now=3.0)
    snap = estimator.snapshot("m", now=3.0)

    assert snap is not None
    assert snap.sample_count == 3
    assert snap.lower == pytest.approx(0.02)
    assert snap.upper == pytest.approx(0.50)


@pytest.mark.unit
def test_envelope_returns_none_after_window_evicts_all_samples():
    """Once the rolling window prunes every sample, snapshot returns ``None``."""
    estimator = CostEnvelopeEstimator(
        lower_percentile=10,
        upper_percentile=90,
        window_sec=10.0,
        min_samples=1,
    )

    estimator.observe("m", 0.05, now=0.0)
    estimator.observe("m", 0.20, now=1.0)
    assert estimator.snapshot("m", now=2.0) is not None

    # Advance past the window: all samples drop and the pool is uncalibrated.
    assert estimator.snapshot("m", now=100.0) is None


@pytest.mark.unit
def test_envelope_floor_fallback_keeps_bounded_ratio():
    """Degenerate windows (all-equal samples) fall back to L = U * 1e-3.

    Without the paper's floor fallback, P10 == P90 would collapse the quota
    shadow-price curve into a constant (no rationing).
    """
    estimator = CostEnvelopeEstimator(min_samples=1)
    for i in range(40):
        estimator.observe("m", 0.002, now=float(i))
    snap = estimator.snapshot("m", now=40.0)
    assert snap is not None
    assert snap.upper == pytest.approx(0.002)
    assert snap.lower == pytest.approx(0.002 * 1e-3)


@pytest.mark.unit
def test_envelope_sample_cap_never_starves_calibration():
    """A cap below ``min_samples`` is raised to it, not honored literally.

    ``snapshot`` reports uncalibrated until the window holds ``min_samples``
    entries, so a smaller cap would be a permanent floor on calibration rather
    than a bound on cost: the pool could never calibrate however much traffic
    arrived, failing a quota-only model's startup validation outright and
    masking a mixed model's quota leg forever.
    """
    estimator = CostEnvelopeEstimator(
        lower_percentile=0,
        upper_percentile=100,
        min_samples=50,
        max_samples=10,
        window_sec=10_000.0,
    )

    for i in range(500):
        estimator.observe("m", 0.001 * (i % 7 + 1), now=float(i))

    snap = estimator.snapshot("m", now=500.0)
    assert snap is not None
    assert snap.sample_count == 50


@pytest.mark.unit
def test_envelope_sample_cap_is_honored_when_it_clears_min_samples():
    """The ordinary case still retains exactly ``max_samples``."""
    estimator = CostEnvelopeEstimator(min_samples=1, max_samples=10, window_sec=10_000.0)

    for i in range(500):
        estimator.observe("m", 0.001 * (i % 7 + 1), now=float(i))

    assert estimator.sample_count("m", now=500.0) == 10


@pytest.mark.unit
def test_envelope_reuses_a_calibrated_snapshot_within_the_cache_ttl():
    """L/U describes hours of workload, so it is not re-derived per request."""
    estimator = CostEnvelopeEstimator(
        lower_percentile=0,
        upper_percentile=100,
        min_samples=1,
        cache_ttl_sec=5.0,
    )
    estimator.observe("m", 0.01, now=0.0)
    first = estimator.snapshot("m", now=0.0)
    assert first is not None
    assert first.upper == pytest.approx(0.01)

    # A far pricier sample lands inside the TTL: the cached answer still stands.
    estimator.observe("m", 10.0, now=1.0)
    assert estimator.snapshot("m", now=1.0) is first

    # Past the TTL the new sample is priced in.
    refreshed = estimator.snapshot("m", now=6.0)
    assert refreshed is not None
    assert refreshed.upper == pytest.approx(10.0)


@pytest.mark.unit
def test_envelope_cache_never_delays_a_cold_pool_calibration():
    """A cached ``None`` is dropped on the next sample, not held for the TTL."""
    estimator = CostEnvelopeEstimator(min_samples=1, cache_ttl_sec=300.0)

    assert estimator.snapshot("m", now=0.0) is None

    estimator.observe("m", 0.01, now=1.0)

    assert estimator.snapshot("m", now=1.0) is not None


@pytest.mark.unit
def test_envelope_supports_concurrent_observe_and_snapshot():
    estimator = CostEnvelopeEstimator(
        lower_percentile=0,
        upper_percentile=100,
        window_sec=10_000.0,
    )

    def observe_worker(offset: int) -> None:
        for idx in range(200):
            estimator.observe("m", 0.01 + ((offset + idx) % 50) * 0.001, now=float(offset + idx))

    def snapshot_worker() -> None:
        for _ in range(200):
            snap = estimator.snapshot("m", now=500.0)
            if snap is not None:
                assert snap.lower <= snap.upper
                assert snap.sample_count > 0

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [
            *(pool.submit(observe_worker, worker * 1000) for worker in range(4)),
            *(pool.submit(snapshot_worker) for _ in range(4)),
        ]
        for future in futures:
            future.result()

    snap = estimator.snapshot("m", now=500.0)
    assert snap is not None
    assert snap.sample_count == 800


@pytest.mark.unit
def test_body_lp_mixes_fast_expensive_with_slow_cheap_at_budget():
    solution = solve_cost_budgeted_mean_ttft(
        [
            LPCandidate("slow-cheap", cost_usd=1.0, mean_ttft_sec=10.0),
            LPCandidate("fast-expensive", cost_usd=3.0, mean_ttft_sec=1.0),
        ],
        alpha=0.5,
    )

    assert solution.status == "optimal"
    assert solution.budget_usd == pytest.approx(2.0)
    assert solution.weights["fast-expensive"] == pytest.approx(0.5)
    assert solution.weights["slow-cheap"] == pytest.approx(0.5)


@pytest.mark.unit
def test_body_lp_uses_simulator_cost_tiebreak_for_near_equal_latency():
    solution = solve_cost_budgeted_mean_ttft(
        [
            LPCandidate("slow-cheap", cost_usd=1.0, mean_ttft_sec=1.0000005),
            LPCandidate("fast-expensive", cost_usd=3.0, mean_ttft_sec=1.0),
        ],
        alpha=1.0,
    )

    assert solution.status == "optimal"
    assert solution.weights == {"slow-cheap": 1.0}
