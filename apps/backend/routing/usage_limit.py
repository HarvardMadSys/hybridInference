"""Detect subscription usage-limit errors and when their limit resets.

Subscription-based upstreams — coding-plan / usage-plan APIs such as Z.AI GLM,
Kimi, MiniMax, or an Anthropic subscription — reject requests once a usage
window is spent, for example::

    {"error": {"code": "1308", "message":
      "Usage limit reached for 5 hour. Your limit will reset at 2026-07-30 22:45:10"}}
    {"error": "you (example-user) have reached your weekly usage limit, upgrade ..."}
    {"error": {"code": "1313", "message":
      "Your account's current usage pattern does not comply with the Fair Usage
       Policy, and your request frequency has been limited. ..."}}

These are *expected* exhaustions that only clear when the window resets, so the
circuit breaker uses this module to fire a single "Provider circuit opened"
alert per outage and stay quiet until the reset time — or for ``MIN_ALERT_GAP``,
whichever is longer (see ``routing.endpoint_health``) — rather than re-paging
every half-open probe for hours.

A provider may also give the time left instead of a timestamp, as OpenCode Go
does ("5-hour usage limit reached. Resets in 40min.").

The parser is intentionally conservative. It classifies only clear
"usage limit" phrasing, or a named subscription plan policy — never a transient
per-minute ``rate limit``, which recovers on its own and must keep alerting
normally — and prefers the provider-declared reset timestamp, falling back to
the named window ("weekly", "5 hour", ...) when no timestamp is given.

A provider that gives neither — MiniMax answers a bare "Token Plan usage limit
reached: Upgrade your Token Plan or purchase Credits for more usage." — used to
fall back to a one-hour guess and so re-paged about five times across its actual
(5-hour) window. What the upstream *claims* and how long we stay quiet are
therefore two separate values now: every suppression deadline is floored to
``MIN_ALERT_GAP``, while ``UsageLimit.reset_at`` still reports the provider's own
claim unfloored, or None when it made none.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

__all__ = ["MIN_ALERT_GAP", "UsageLimit", "detect_usage_limit"]

# A usage-limit error must clearly name a *usage/subscription* limit. "usage
# limit" / "subscription limit" are unambiguous, and so is a named subscription
# plan policy: Z.AI's code 1313 says only that an account's "usage pattern does
# not comply with the Fair Usage Policy, and your request frequency has been
# limited", never "usage limit", yet it throttles the plan for hours rather than
# seconds — unclassified, it tripped one endpoint's breaker 111 times in 7.5
# hours of production traffic. A bare reset phrase counts only when the text is
# not a transient "rate limit" — a rate limit also "resets", but within seconds,
# and must keep paging normally.
_USAGE_MARKERS = ("usage limit", "subscription limit", "fair usage policy")
_RESET_MARKERS = ("limit will reset", "limit resets")

# Collapse whitespace/underscore/hyphen runs so "usage-limit", "usage_limit" and
# "rate-limit" read like their space-separated spellings before marker matching.
_SEPARATORS_RE = re.compile(r"[\s_-]+")
# Matches every common transient rate-limit spelling: "rate limit", "rate-limit",
# "rate_limit" (via separator collapse), and "ratelimit" (optional space).
_RATE_LIMIT_RE = re.compile(r"rate ?limit")


def _is_usage_limit(low: str) -> bool:
    """Return whether ``low`` (a lower-cased error) names a subscription usage limit."""
    normalized = _SEPARATORS_RE.sub(" ", low)
    if any(marker in normalized for marker in _USAGE_MARKERS):
        return True
    if any(marker in normalized for marker in _RESET_MARKERS):
        # A transient rate limit also "resets" — in seconds — and must keep
        # paging; exclude it in any spelling.
        return _RATE_LIMIT_RE.search(normalized) is None
    return False


# Floor on every suppression deadline, and so the minimum spacing between an
# endpoint's plan-usage pages. A spent subscription window is expected and stays
# spent: one page tells an operator the model is degraded, and repeating it
# before the window turns over adds nothing they can act on. Four hours is the
# operator-set cadence — long enough that a provider naming no window cannot page
# hourly for the rest of its window, short enough that a limit which really does
# reset sooner is still reported several times a day.
MIN_ALERT_GAP = timedelta(hours=4)

# Ceiling on the suppression deadline, so a mis-parsed or clock-skewed timestamp
# cannot mute an endpoint for an unbounded stretch. Comfortably covers a weekly
# window; a monthly limit is capped to it (it re-alerts at most a few times per
# month rather than staying muted on a single parse).
_MAX_SUPPRESS = timedelta(days=8)

# "... reset at 2026-07-30 22:45:10", "resets at 2026-07-30T22:45:10Z",
# "will reset on 2026-07-30 22:45:10+08:00". Captures an ISO-8601-ish timestamp.
_RESET_AT_RE = re.compile(
    r"reset(?:s|ting)?\s+(?:at|on)\s+"
    r"(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?"
    r"(?:\s?(?:Z|[+-]\d{2}:?\d{2}))?)",
    re.IGNORECASE,
)

# "Resets in 40min", "will reset in 2 hours 15 minutes", "resets in 1h30m": the
# time left. The captured run is read unit by unit with _DURATION_PART_RE.
_DURATION_PART = (
    r"\d+(?:\.\d+)?\s*(?:d(?:ays?)?|h(?:ours?|rs?)?|m(?:in(?:ute)?s?)?|s(?:ec(?:ond)?s?)?)(?![a-z])"
)
_RESET_IN_RE = re.compile(
    rf"\breset(?:s|ting)?\s+in\s+({_DURATION_PART}(?:(?:\s|,|\band\b)*{_DURATION_PART})*)",
    re.IGNORECASE,
)
_DURATION_PART_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([dhms])", re.IGNORECASE)
_DURATION_UNIT = {
    "d": timedelta(days=1),
    "h": timedelta(hours=1),
    "m": timedelta(minutes=1),
    "s": timedelta(seconds=1),
}

# A named window ("5 hour", "5-hours", "5hour", "hourly", "daily", "per day", ...).
# The leading count is optional; without one, ``\b`` keeps "day" out of "today".
# ``unit`` drives the window length; ``suffix`` is kept only to render the label.
# The short "5h" / "5 hr" needs its count, and one that is not the tail of an
# identifier.
_WINDOW_RE = re.compile(
    r"(?:(?P<num>\d+(?:\.\d+)?)[\s-]*|\b)"
    r"(?P<unit>hour|day|dai(?=ly)|week|month)(?P<suffix>ly|s)?\b"
    r"|(?<![\w.])(?P<short_num>\d+(?:\.\d+)?)[\s-]?(?:hrs?|h)\b",
    re.IGNORECASE,
)

# A plan's price ("$20/month", "$20 per month"): its unit is a billing period,
# not the window of the limit that was reached.
_PRICE_RE = re.compile(
    r"\$\s?\d+(?:[.,]\d+)*\s*(?:/|per\b)\s*(?:hour|day|week|month)\b", re.IGNORECASE
)

_UNIT_LENGTH = {
    "hour": timedelta(hours=1),
    "day": timedelta(days=1),
    "dai": timedelta(days=1),
    "week": timedelta(weeks=1),
    "month": timedelta(days=31),
}


@dataclass(frozen=True)
class UsageLimit:
    """A detected subscription usage-limit error, when it resets, and how long to stay quiet.

    Attributes:
        suppress_until: Timezone-aware UTC deadline until which repeat
            circuit-open alerts for the endpoint are suppressed. Always at least
            ``MIN_ALERT_GAP`` out and never beyond ``_MAX_SUPPRESS``, so callers
            can use it directly.
        window: Human label for the limit period (``"5 hour"``, ``"weekly"``,
            ``"explicit"``, or ``"unspecified"``) for logs and alert context.
        reset_at: When the provider said — or its named window implies — the limit
            turns over, or None when the error named neither. Reported to
            operators as the upstream's own claim, so it is deliberately *not*
            floored to ``MIN_ALERT_GAP``: a card that reads "resets in 30 min"
            while we stay quiet for four hours is telling the truth about the
            provider, and ``suppress_until`` says the rest.
    """

    suppress_until: datetime
    window: str
    reset_at: datetime | None = None


def _parse_reset_timestamp(raw: str) -> datetime | None:
    """Parse a captured ISO-8601-ish reset timestamp to UTC; None on failure.

    A trailing lower-case ``z`` is read as ``Z``, which is the only spelling of
    UTC :func:`datetime.fromisoformat` accepts. A naive timestamp (no offset) is
    assumed to be UTC: providers rarely declare a zone, and assuming UTC keeps
    the suppression window a slight over- rather than under-estimate for zones
    east of UTC.
    """
    text = raw.strip()
    if text.endswith("z"):
        text = text[:-1] + "Z"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _parse_time_left(detail: str) -> timedelta | None:
    """Return the time left before the reset, when *detail* gives one in range."""
    match = _RESET_IN_RE.search(detail)
    if match is None:
        return None
    left = timedelta()
    try:
        for amount, unit in _DURATION_PART_RE.findall(match.group(1)):
            left += _DURATION_UNIT[unit.lower()] * float(amount)
    except OverflowError:
        return None
    return left if timedelta() < left <= _UNIT_LENGTH["month"] else None


def _estimate_window(detail: str) -> tuple[timedelta, str] | None:
    """Return ``(length, label)`` for the first named usage window, or None."""
    match = _WINDOW_RE.search(_PRICE_RE.sub(" ", detail))
    if match is None:
        return None
    unit = (match.group("unit") or "hour").lower()
    num_raw = match.group("num") or match.group("short_num")
    if num_raw is not None:
        try:
            count = float(num_raw)
        except ValueError:
            count = 0.0
        if count > 0:
            return _UNIT_LENGTH[unit] * count, f"{num_raw} {unit}"
    suffix = match.group("suffix") or ""
    return _UNIT_LENGTH[unit], f"{unit}{suffix.lower()}"


def _suppression_deadline(reset_at: datetime | None, now: datetime) -> datetime:
    """Return when repeat alerts may resume: ``reset_at``, floored and capped.

    Floored to ``now + MIN_ALERT_GAP`` so a limit that resets in minutes — or one
    that names no reset at all — still cannot page more often than the operator
    cadence, and capped to ``now + _MAX_SUPPRESS`` so a mis-parsed or
    clock-skewed timestamp cannot mute an endpoint indefinitely.
    """
    floor = now + MIN_ALERT_GAP
    if reset_at is None or reset_at < floor:
        return floor
    ceiling = now + _MAX_SUPPRESS
    return ceiling if reset_at > ceiling else reset_at


def detect_usage_limit(detail: str | None, *, now: datetime) -> UsageLimit | None:
    """Classify ``detail`` as a subscription usage-limit error with a reset time.

    Returns ``None`` when the text is not a usage-limit error, so the caller
    alerts normally. Otherwise returns how long to stay quiet
    (``suppress_until``, floored and capped, UTC), a window label, and the
    provider's own reset claim (``reset_at``, or None when it made none),
    preferring a declared timestamp or time left over the named window.

    Args:
        detail: Operator-facing upstream error text (already secret-scrubbed).
        now: Timezone-aware UTC reference time.
    """
    if not detail:
        return None
    if not _is_usage_limit(detail.lower()):
        return None

    window_est = _estimate_window(detail)

    # A provider-declared explicit reset timestamp wins, but only if it is still
    # in the future — a past time means clock skew or a wrong zone, so fall back.
    reset_at: datetime | None = None
    match = _RESET_AT_RE.search(detail)
    if match is not None:
        parsed = _parse_reset_timestamp(match.group(1))
        if parsed is not None and parsed > now:
            reset_at = parsed
    elif (left := _parse_time_left(detail)) is not None:
        reset_at = now + left

    if reset_at is not None:
        window = window_est[1] if window_est is not None else "explicit"
    elif window_est is not None:
        length, window = window_est
        reset_at = now + length
    else:
        # Neither a timestamp nor a window: the limit is real but we cannot say
        # when it turns over, so claim nothing and let the floor decide.
        window = "unspecified"

    return UsageLimit(
        suppress_until=_suppression_deadline(reset_at, now),
        window=window,
        reset_at=reset_at,
    )
