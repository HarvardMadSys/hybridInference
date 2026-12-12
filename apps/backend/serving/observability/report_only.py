"""Which alerts are held for the daily report instead of being paged.

Two families of alert name something an operator fixes on a provider's side, on
their own schedule, and that no amount of paging makes more urgent: an upstream
refusing the gateway for too many concurrent requests, and an upstream refusing
the gateway's credential or account (a wrong, expired or revoked key, a balance
that ran out). Paged one by one, they were most of the channel: a dry account
re-trips its circuit every few minutes for hours. A third is mostly the callers'
doing: a burst of client errors an upstream relayed back (malformed requests,
which bypass the breaker), worth a look in the day's summary but not a page.
They are now *report-only*:
:func:`serving.observability.alerts.alert_slack` records them in alert history
with a ``report_only_<category>`` decision and posts nothing, and the daily
report (:mod:`serving.admin.daily_alert_report`) summarizes them.

The categories, decided from the dedupe key's type and, for a circuit page,
from the upstream error it carries:

* ``credential``: every ``upstream_auth`` page (the upstream challenged the
  gateway's credential); every ``key_pool_exhaustion_burst`` page (a pool's
  keys are muted only by 402/403 refusals and 429 backoff, or the route has no
  key left); and a
  ``circuit_open`` page whose upstream error says the key was rejected or the
  account ran out of balance.
* ``concurrency``: a ``circuit_open`` page whose upstream error says the
  upstream refused the request for too many concurrent requests.
* ``client_error``: every ``client_error_burst`` page (client errors relayed
  from upstreams piled up within the window).

Every other circuit page is paged as before, as is every other alert type.

The policy is applied once at startup from the ``daily_report`` section of the
alert rules. Until then, and whenever the report is off, nothing is held: an
alert held with no report to carry it would simply disappear.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Literal

from serving.observability.alert_types import alert_type_of

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

Category = Literal["client_error", "concurrency", "credential"]

#: The history decision reason each category is recorded under.
DECISION_REASONS: dict[str, str] = {
    "client_error": "report_only_client_error",
    "concurrency": "report_only_concurrency",
    "credential": "report_only_credential",
}

#: Alert types that are held whatever their context says.
_CREDENTIAL_TYPES = frozenset({"upstream_auth", "key_pool_exhaustion_burst"})
_CLIENT_ERROR_TYPES = frozenset({"client_error_burst"})

#: Alert types whose category depends on the upstream error they carry.
_CONTEXT_TYPES = frozenset({"circuit_open"})

#: An upstream that refused the gateway for its number of concurrent requests:
#: ``concurrency_limit_exceeded``, "Too many concurrent requests", "max
#: concurrency reached".
_CONCURRENCY = re.compile(r"concurren(?:cy|t)", re.IGNORECASE)

#: An upstream that refused the gateway's key or account. Deliberately specific:
#: a bare 401 is already ``upstream_auth``, and a bare "quota" is a subscription
#: window running out, which the circuit's own usage-limit policy handles.
_CREDENTIAL = re.compile(
    r"(?:invalid|incorrect|missing|expired|revoked|disabled)[\s_-]+(?:or[\s_-]+\w+[\s_-]+)?"
    r"(?:api[\s_-]*)?(?:key|token|credential)s?"
    r"|invalid_api_key|api[\s_-]*key[\s_-]+(?:is[\s_-]+)?(?:invalid|expired|revoked|disabled)"
    r"|unauthori[sz]ed|authentication[\s_-]*(?:failed|error|required)"
    r"|insufficient[\s_-]*(?:balance|credits?|funds|quota)|recharge|payment[\s_-]*required"
    r"|credit[\s_-]*balance|account[\s_-]*(?:balance|suspended|disabled|deactivated)"
    r"|billing",
    re.IGNORECASE,
)

_HELD: frozenset[str] = frozenset()


def apply_report_only_policy(*, enabled: bool, categories: Iterable[str]) -> None:
    """Install the categories held for the report; none while the report is off."""
    global _HELD
    _HELD = frozenset(c for c in categories if c in DECISION_REASONS) if enabled else frozenset()


def reset_report_only_policy() -> None:
    """Hold nothing. For tests and repeated app startups."""
    apply_report_only_policy(enabled=False, categories=())


def held_categories() -> frozenset[str]:
    """The categories held for the report now."""
    return _HELD


def needs_context(key: str) -> bool:
    """Whether :func:`category_of` must see the alert's context to judge ``key``."""
    return bool(_HELD) and alert_type_of(key) in _CONTEXT_TYPES


def category_of(key: str, context: Mapping[str, Any] | None = None) -> Category | None:
    """The report-only category of a firing on ``key``, whether held or not.

    Never raises: an alert it cannot judge is not report-only, so it pages.
    """
    alert_type = alert_type_of(key)
    if alert_type in _CREDENTIAL_TYPES:
        return "credential"
    if alert_type in _CLIENT_ERROR_TYPES:
        return "client_error"
    if alert_type not in _CONTEXT_TYPES or not context:
        return None
    try:
        text = " ".join(str(context.get(field) or "") for field in ("upstream_error", "reason"))
    except Exception:
        return None
    if _CONCURRENCY.search(text):
        return "concurrency"
    if _CREDENTIAL.search(text):
        return "credential"
    return None


def held_category(key: str, context: Mapping[str, Any] | None = None) -> Category | None:
    """The category a firing on ``key`` is held under, or None when it pages."""
    if not _HELD:
        return None
    category = category_of(key, context)
    return category if category in _HELD else None
