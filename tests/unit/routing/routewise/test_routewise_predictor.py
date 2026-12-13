"""Tests for RouteWise bucket-mean output-token predictor."""

from __future__ import annotations

import pytest

from routing.routewise.predictor import BucketMeanOutputPredictor, BucketMeanState


@pytest.mark.unit
class TestBucketMeanState:
    def test_mean_tracks_positive_values(self):
        state = BucketMeanState()
        assert state.mean == 0.0

        state.update(100.0)
        state.update(300.0)
        state.update(0.0)
        state.update(-10.0)

        assert state.count == 2
        assert state.mean == pytest.approx(200.0)


@pytest.mark.unit
class TestBucketMeanOutputPredictor:
    def test_global_fallback_when_model_is_cold(self):
        predictor = BucketMeanOutputPredictor(
            default_output=500.0,
            min_bucket_samples=10,
            min_model_samples=10,
            min_global_samples=2,
        )

        predictor.update("model-a", prompt_tokens=512, output_tokens=100)
        predictor.update("model-b", prompt_tokens=512, output_tokens=300)

        pred = predictor.predict("model-c", prompt_tokens=512)

        assert pred.tokens == pytest.approx(200.0)
        assert pred.source == "global"
        assert pred.sample_count == 2
