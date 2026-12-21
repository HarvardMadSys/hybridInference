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


class TestSummarize:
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
