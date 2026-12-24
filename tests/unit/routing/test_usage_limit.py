"""Tests for routing.usage_limit.detect_usage_limit."""

from datetime import UTC, datetime, timedelta

import pytest

from routing.usage_limit import MIN_ALERT_GAP, detect_usage_limit

NOW = datetime(2026, 7, 30, 20, 0, 0, tzinfo=UTC)


def test_hyphenated_usage_limit_marker_is_detected():
    # Separator variants of the usage-limit marker are still classified.
    limit = detect_usage_limit("weekly usage-limit reached", now=NOW)
    assert limit is not None
    assert limit.window == "weekly"


def test_reset_phrase_without_rate_limit_is_a_usage_limit():
    # A bare reset phrase with no "rate limit" qualifier is treated as a usage
    # limit (default window, since no named period is present).
    limit = detect_usage_limit("Your limit will reset at 2026-07-30 22:45:10", now=NOW)
    assert limit is not None
    assert limit.reset_at == datetime(2026, 7, 30, 22, 45, 10, tzinfo=UTC)
    # Declared 2h45m out, so the 4h floor governs how long we stay quiet.
    assert limit.suppress_until == NOW + MIN_ALERT_GAP


def test_explicit_reset_timestamp_wins_over_window():
    detail = (
        '{"error":{"code":"1308","message":"Usage limit reached for 5 hour. '
        'Your limit will reset at 2026-07-30 22:45:10"}}'
    )
    limit = detect_usage_limit(detail, now=NOW)
    assert limit is not None
    assert limit.reset_at == datetime(2026, 7, 30, 22, 45, 10, tzinfo=UTC)
    # The named window still supplies a human label.
    assert limit.window == "5 hour"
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


def test_weekly_window_without_timestamp():
    detail = (
        "you (example-user) have reached your weekly usage limit, upgrade for higher "
        "limits: or add extra usage: (ref: 514ea676-b534-4bb3-92ee-6f2198bb645d)"
    )
    limit = detect_usage_limit(detail, now=NOW)
    assert limit is not None
    assert limit.window == "weekly"
    assert limit.reset_at == NOW + timedelta(weeks=1)
    # Comfortably past the floor, so the window itself drives the mute.
    assert limit.suppress_until == NOW + timedelta(weeks=1)


def test_past_explicit_timestamp_falls_back_to_named_window():
    # Clock skew or a wrong zone: a reset "in the past" is ignored so we don't
    # mute for only the min floor; the named window drives suppression instead.
    detail = "Usage limit reached for 5 hour. Your limit will reset at 2020-01-01 00:00:00"
    limit = detect_usage_limit(detail, now=NOW)
    assert limit is not None
    assert limit.reset_at == NOW + timedelta(hours=5)
    assert limit.suppress_until == NOW + timedelta(hours=5)


def test_suppression_capped_to_max_window():
    # A monthly window (~31d) is capped to the 8-day suppression ceiling, while
    # the reported reset stays the raw estimate rather than a capped fiction.
    limit = detect_usage_limit("reached your monthly usage limit", now=NOW)
    assert limit is not None
    assert limit.suppress_until == NOW + timedelta(days=8)
    assert limit.reset_at == NOW + timedelta(days=31)


@pytest.mark.parametrize(
    ("detail", "window", "length"),
    [
        ("You have reached your daily usage limit.", "daily", timedelta(days=1)),
        ("usage limit reached for 5h window", "5 hour", timedelta(hours=5)),
        ("usage limit reached: 5hour", "5 hour", timedelta(hours=5)),
        ("5-hr usage limit reached", "5 hour", timedelta(hours=5)),
        ("daily usage limit reached; upgrade for $20/month", "daily", timedelta(days=1)),
        ("usage limit reached on the $20/month plan, resets weekly", "weekly", timedelta(weeks=1)),
    ],
)
def test_window_spellings(detail, window, length):
    limit = detect_usage_limit(detail, now=NOW)
    assert limit is not None
    assert (limit.window, limit.reset_at) == (window, NOW + length)


@pytest.mark.parametrize(
    "detail",
    [
        "usage limit reached, upgrade to the $20/month plan",
        "usage limit reached, upgrade for $1,200.50 per month",
        # No number of its own: part of an identifier, or a word.
        "usage limit reached (ref: req_a5h)",
        "usage limit reached today, h",
    ],
)
def test_text_that_names_no_window_claims_none(detail):
    limit = detect_usage_limit(detail, now=NOW)
    assert limit is not None
    assert (limit.window, limit.reset_at) == ("unspecified", None)
    assert limit.suppress_until == NOW + MIN_ALERT_GAP


@pytest.mark.parametrize(
    ("left", "expected"),
    [
        ("40min", timedelta(minutes=40)),
        ("2 hours 15 minutes", timedelta(hours=2, minutes=15)),
        ("1h30m", timedelta(hours=1, minutes=30)),
        ("3 days, 4 hours and 5 mins", timedelta(days=3, hours=4, minutes=5)),
    ],
)
def test_time_left_wins_over_the_named_window(left: str, expected: timedelta):
    # OpenCode Go: a 429 of type GoUsageLimitError.
    limit = detect_usage_limit(f"5-hour usage limit reached. Resets in {left}. More", now=NOW)
    assert limit is not None
    assert limit.reset_at == NOW + expected
    assert limit.window == "5 hour"


@pytest.mark.parametrize("left", ["a while", "5 models", "99999999999999999999 days", "0 min"])
def test_unreadable_time_left_falls_back_to_the_window(left: str):
    limit = detect_usage_limit(f"5-hour usage limit reached. Resets in {left}.", now=NOW)
    assert limit is not None
    assert limit.reset_at == NOW + timedelta(hours=5)
