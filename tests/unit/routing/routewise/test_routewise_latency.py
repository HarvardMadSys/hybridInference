"""Tests for RouteWise latency profiling."""

from __future__ import annotations

import pytest

from routing.routewise.latency import ProviderProfile

# ---------------------------------------------------------------------------
# ProviderProfile tests
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestProviderProfile:
    def test_untimed_successes_without_a_timed_one_use_the_callers_prior(self):
        profile = ProviderProfile(endpoint_id="ep1", window_sec=1000.0)
        now = 100.0
        profile.record(now, -1.0, error_type="timeout")
        for _ in range(3):
            profile.record(now, -1.0)

        assert profile.mean_with_errors_sec(
            now, error_penalty_ms=60_000.0, untimed_success_ms=800.0
        ) == pytest.approx((3 * 800.0 + 60_000.0) / 4 / 1000.0)
        # No prior: the untimed successes are left out, as they always were.
        assert profile.mean_with_errors_sec(now, error_penalty_ms=60_000.0) == pytest.approx(60.0)

    def test_max_samples_bounds_successes_and_errors_together(self):
        """Success and error accounting use the same bounded outcome window."""
        profile = ProviderProfile(endpoint_id="ep1", window_sec=1000.0, max_samples=4)
        now = 100.0

        profile.record(now + 0, 100.0)
        profile.record(now + 1, -1.0, error_type="timeout")
        profile.record(now + 2, 200.0)
        profile.record(now + 3, -1.0, error_type="rate_limit")
        profile.record(now + 4, 300.0)

        assert len(profile._events) == 4
        assert profile.sample_count(now + 4) == 2
        assert profile.total_count(now + 4) == 4


@pytest.mark.unit
class TestProviderProfileRunningAggregates:
    """The summaries on the routing path are running totals, not window scans.

    ``_latency_estimate`` asks every candidate endpoint for its mean on every
    decision, so these must stay O(1) *and* agree exactly with what a scan of
    the retained window would have produced.
    """

    def test_aggregates_reset_once_the_window_empties(self):
        profile = ProviderProfile(endpoint_id="ep1", window_sec=5.0)
        profile.record(0.0, 250.0)
        assert profile.mean_ttft_sec(0.0) == pytest.approx(0.25)

        assert profile.mean_with_errors_sec(1000.0, error_penalty_ms=60_000.0) is None
        assert profile.mean_ttft_sec(1000.0) == float("inf")
        assert profile.sample_count(1000.0) == 0
        assert profile.total_count(1000.0) == 0
        assert profile._success_sum_ms == 0.0
