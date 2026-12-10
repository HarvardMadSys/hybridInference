"""Tests for routing.usage_limit.detect_usage_limit."""

from datetime import UTC, datetime, timedelta

import pytest

from routing.usage_limit import MIN_ALERT_GAP, detect_usage_limit

NOW = datetime(2026, 7, 30, 20, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "detail",
    [
        pytest.param(None, id="no-detail"),
        pytest.param("HTTP 502 from upstream: bad gateway", id="other-error"),
        # A per-minute rate limit recovers on its own and must keep alerting, even
        # when it phrases its recovery with a reset marker, however it is spelled.
        pytest.param("429 Too Many Requests: rate limit exceeded", id="rate-limit"),
        pytest.param("rate limit will reset in 60 seconds", id="rate-limit-reset-phrase"),
        pytest.param(
            "429 rate limit exceeded; your limit will reset at 2026-07-30 22:00:00",
            id="rate-limit-reset-timestamp",
        ),
        pytest.param(
            "rate-limit hit; your limit will reset at 2026-07-30 22:00:00", id="rate-hyphen-limit"
        ),
        pytest.param("rate_limit exceeded, limit will reset in 30s", id="rate-underscore-limit"),
        pytest.param("ratelimit exceeded; limit will reset in 30s", id="ratelimit"),
        # The fair-usage marker is the policy name, not the word "usage": a plain
        # per-minute rate limit that merely mentions usage must still page normally.
        pytest.param(
            "429: request rate limit exceeded, usage is high", id="rate-limit-mentioning-usage"
        ),
    ],
)
def test_not_a_usage_limit(detail):
    assert detect_usage_limit(detail, now=NOW) is None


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


def test_hour_window_count_without_timestamp():
    limit = detect_usage_limit("Usage limit reached for 5 hours.", now=NOW)
    assert limit is not None
    assert limit.reset_at == NOW + timedelta(hours=5)
    assert limit.suppress_until == NOW + timedelta(hours=5)
    assert limit.window == "5 hour"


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


def test_suppression_floored_to_min_alert_gap():
    soon = (NOW + timedelta(seconds=30)).strftime("%Y-%m-%d %H:%M:%S")
    limit = detect_usage_limit(f"usage limit reached; limit will reset at {soon}", now=NOW)
    assert limit is not None
    # A near-immediate reset is floored so re-alerts don't thrash, but the
    # provider's own claim is still reported unfloored.
    assert limit.suppress_until == NOW + MIN_ALERT_GAP
    assert limit.reset_at == NOW + timedelta(seconds=30)


@pytest.mark.parametrize(
    "detail",
    [
        pytest.param("Your subscription limit has been reached.", id="subscription-limit"),
        # "today" embeds "day" but must not read as a daily window (\b guards it).
        pytest.param("usage limit reached, try again today", id="today-is-not-a-daily-window"),
        # The production text behind the alert storm the floor exists for: it used
        # to fall back to one hour and re-page ~5x across MiniMax's real 5h window.
        # "rate_limit_error" must not disqualify it -- the usage marker wins.
        pytest.param(
            '{"type":"error","error":{"type":"rate_limit_error","message":'
            '"Token Plan usage limit reached: Upgrade your Token Plan or purchase '
            'Credits for more usage. (2056)","http_code":"429"}}',
            id="minimax-token-plan",
        ),
        # The production text behind the glm-*:zai-api storm: Z.AI's code 1313 names
        # its plan policy but never says "usage limit", so it went unclassified and
        # paged on every trip -- 111 in 7.5 hours for one endpoint alone.
        pytest.param(
            '{"error":{"code":"1313","message":"Your account\'s current usage pattern '
            "does not comply with the Fair Usage Policy, and your request frequency "
            "has been limited. For details, please refer to the Subscription Service "
            'Agreement. To restore access, please submit a request."}}',
            id="zai-fair-usage-policy",
        ),
    ],
)
def test_usage_limit_naming_no_window_claims_no_reset_and_holds_the_floor(detail):
    limit = detect_usage_limit(detail, now=NOW)
    assert limit is not None
    assert limit.window == "unspecified"
    # Nothing to report as the provider's own reset — we do not invent one.
    assert limit.reset_at is None
    assert limit.suppress_until == NOW + MIN_ALERT_GAP
