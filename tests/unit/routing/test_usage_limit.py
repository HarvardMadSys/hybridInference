"""Tests for routing.usage_limit.detect_usage_limit."""

from datetime import UTC, datetime, timedelta

from routing.usage_limit import MIN_ALERT_GAP, detect_usage_limit

NOW = datetime(2026, 7, 30, 20, 0, 0, tzinfo=UTC)


def test_reset_phrase_without_rate_limit_is_a_usage_limit():
    # A bare reset phrase with no "rate limit" qualifier is treated as a usage
    # limit (default window, since no named period is present).
    limit = detect_usage_limit("Your limit will reset at 2026-07-30 22:45:10", now=NOW)
    assert limit is not None
    assert limit.reset_at == datetime(2026, 7, 30, 22, 45, 10, tzinfo=UTC)
    # Declared 2h45m out, so the 4h floor governs how long we stay quiet.
    assert limit.suppress_until == NOW + MIN_ALERT_GAP


def test_explicit_reset_timestamp_with_zone_normalized_to_utc():
    detail = "usage limit reached. limit will reset at 2026-07-30T22:45:10+02:00"
    limit = detect_usage_limit(detail, now=NOW)
    assert limit is not None
    assert limit.reset_at == datetime(2026, 7, 30, 20, 45, 10, tzinfo=UTC)
    assert limit.suppress_until == NOW + MIN_ALERT_GAP


def test_explicit_reset_timestamp_in_utc_however_spelled():
    for stamp in ("2026-07-30T22:45:10Z", "2026-07-30 22:45:10z", "2026-07-30t22:45:10.5Z"):
        limit = detect_usage_limit(f"usage limit reached. limit will reset at {stamp}", now=NOW)
        assert limit is not None, stamp
        assert limit.reset_at is not None, stamp
        assert limit.reset_at.replace(microsecond=0) == datetime(
            2026, 7, 30, 22, 45, 10, tzinfo=UTC
        ), stamp


def test_past_explicit_timestamp_falls_back_to_named_window():
    # Clock skew or a wrong zone: a reset "in the past" is ignored so we don't
    # mute for only the min floor; the named window drives suppression instead.
    detail = "Usage limit reached for 5 hour. Your limit will reset at 2020-01-01 00:00:00"
    limit = detect_usage_limit(detail, now=NOW)
    assert limit is not None
    assert limit.reset_at == NOW + timedelta(hours=5)
    assert limit.suppress_until == NOW + timedelta(hours=5)
