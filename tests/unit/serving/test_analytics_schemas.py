"""Unit tests for AdminAnalyticsResponse schema."""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from serving.schemas_admin import (
    AdminAnalyticsResponse,
)


def _now() -> datetime:
    return datetime.now(UTC)


def test_admin_analytics_response_turn_averages_default_to_none():
    # Averages are optional so a period with no chat requests still validates.
    resp = AdminAnalyticsResponse(
        period="day",
        active_users=0,
        sparkline=[],
        top_users=[],
        by_model=[],
        by_provider=[],
        by_model_top_users=[],
        generated_at=_now(),
    )
    assert resp.avg_turns is None
    assert resp.avg_user_turns is None


def test_admin_analytics_response_invalid_period():
    with pytest.raises(ValidationError):
        AdminAnalyticsResponse(
            period="invalid",
            active_users=0,
            sparkline=[],
            top_users=[],
            by_model=[],
            by_provider=[],
            by_model_top_users=[],
            generated_at=_now(),
        )
