"""Tests for RouteWise cost-layer primitives (effective cost, envelope, LP)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from routing.routewise.envelope import CostEnvelopeEstimator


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
