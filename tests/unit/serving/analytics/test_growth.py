"""Tests for the growth-card trend arithmetic."""

from __future__ import annotations

import pytest

from serving.analytics.growth import linear_slope, summarize


class TestLinearSlope:
    @pytest.mark.parametrize(
        ("values", "slope"),
        [
            # +3 per bucket, so the fitted slope is exactly 3.
            pytest.param([10, 13, 16, 19, 22], 3.0, id="ramp"),
            pytest.param([7, 7, 7, 7], 0.0, id="flat"),
            pytest.param([20, 15, 10, 5], -5.0, id="decline"),
            pytest.param([], 0.0, id="empty"),
            pytest.param([42], 0.0, id="one-value"),
        ],
    )
    def test_slope(self, values, slope):
        assert linear_slope(values) == pytest.approx(slope)

    def test_fit_ignores_a_single_spike(self):
        # A lone outlier moves the fit but must not define it: the underlying
        # ramp is +1/day, and one 100 on day 3 should not read as +25/day.
        slope = linear_slope([1, 2, 3, 100, 5, 6, 7])
        assert 0 < slope < 6


class TestSummarize:
    def test_splits_into_equal_halves(self):
        summary = summarize([10, 10, 20, 20])
        assert summary.compare_days == 2
        assert summary.previous_avg == pytest.approx(10.0)
        assert summary.recent_avg == pytest.approx(20.0)
        assert summary.change_pct == pytest.approx(1.0)

    def test_odd_length_drops_the_middle_day(self):
        # 5 days -> 2 per half; the middle 999 belongs to neither, so it cannot
        # tilt the comparison by landing in whichever half is longer.
        summary = summarize([10, 10, 999, 20, 20])
        assert summary.compare_days == 2
        assert summary.previous_avg == pytest.approx(10.0)
        assert summary.recent_avg == pytest.approx(20.0)

    def test_growth_from_zero_has_no_percentage(self):
        summary = summarize([0, 0, 5, 9])
        assert summary.previous_avg == 0.0
        assert summary.recent_avg == pytest.approx(7.0)
        assert summary.change_pct is None

    def test_decline_reports_negative_change(self):
        summary = summarize([100, 100, 75, 75])
        assert summary.change_pct == pytest.approx(-0.25)

    def test_single_day_reports_itself_without_a_trend(self):
        summary = summarize([12.0])
        assert summary.slope_per_day == 0.0
        assert summary.recent_avg == pytest.approx(12.0)
        assert summary.previous_avg == 0.0
        assert summary.change_pct is None
        assert summary.compare_days == 0

    def test_empty_series_is_all_zero(self):
        summary = summarize([])
        assert summary.slope_per_day == 0.0
        assert summary.recent_avg == 0.0
        assert summary.change_pct is None
