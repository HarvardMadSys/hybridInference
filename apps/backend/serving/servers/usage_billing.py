"""The request's charge and the caller's quota, in the usage block of a response.

A client should not have to poll a balance endpoint after every call to learn
what the call cost or how much it may still spend. Each OpenAI-compatible
inference response says both in the ``usage`` block it ends with -- the Chat
Completions body and the usage chunk of its stream, the Responses object, the
embeddings body:

``cost_usd``
    What the request is charged: its usage at its route's prices, as the spend
    ledger counts it against the caller's limits. That is the cost its request
    log shows, up to the per-request ceiling, which only a malformed usage
    report or price exceeds and which the ledger records instead
    (:func:`serving.spend_ledger.capped_cost`). A free model's is 0. Absent
    when the route's price is unknown. It covers every upstream call the
    request made, such as a structured-output re-ask, even where the token
    counts beside it describe only the reply returned.

``quota``
    The caller's tightest limit once this charge is counted, in the fields a
    429 for that limit carries (:func:`serving.quota.refusal_payload`):
    ``scope`` (``key``, ``project`` or ``account``), ``window`` (``day`` or
    ``month``), ``quota_usd``, ``spent_usd``, ``remaining_usd`` and
    ``reset_at``. The tightest limit is the one with the least left; on a tie,
    the first in the order the gate checks them (key, project, account, day
    before month). The spend is counted as the gate counts it, without the
    estimates of requests still running (:func:`spent_now`), plus this charge:
    the counters as the gate read them, and the costs this process recorded
    that the read may not show. So, like the gate, it errs towards counting a
    cost twice rather than missing it: a cost whose write reached the counters
    while the request was admitted may be in both, which happens when requests
    follow each other closely. Another process's cost not yet written is not
    known here; in the shared spend mode (:mod:`serving.shared_spend`) the
    spend is the counters as read. An organization's monthly limit is never
    reported, because its amounts are for its administrators to see (an
    organization's 429 states none either). Absent when the request passed no
    quota gate (user authentication off).

Money follows ``docs/operator/accounting.md``: every ``*_usd`` amount is USD
on every ledger. A non-USD ledger adds the exact native amounts beside them --
``cost``, and ``quota``, ``spent`` and ``remaining`` in the quota -- with their
``currency``. A USD ledger adds neither.

An upstream's own accounting in the usage block it returned (another gateway's
``cost_usd`` and ``quota``, OpenRouter's ``cost``) is what this gateway was
charged, not the caller: :func:`with_billing` drops it before it adds its own,
whether or not it has anything to add.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from serving import quota
from serving.accounting import Money, get_accounting_policy
from serving.spend_ledger import SpendCheck, SpendLedger, max_request_cost, utc_day
from serving.utils.logging import get_logger
from serving.utils.token_utils import BILLING_USAGE_FIELDS

if TYPE_CHECKING:
    from collections.abc import Mapping

logger = get_logger(__name__)

_REAL_DATETIME = datetime
_wall_time = time.time
_RESET_ISO_CACHE: tuple[int, str, str] | None = None


def _cached_reset_iso(window: str) -> str:
    """Return cached ISO reset timestamp for ``day`` or ``month`` on the current UTC day."""
    global _RESET_ISO_CACHE
    day_idx = int(_wall_time()) // 86400
    cached = _RESET_ISO_CACHE
    if cached is not None and cached[0] == day_idx:
        return cached[1] if window == "day" else cached[2]
    current = datetime.fromtimestamp(day_idx * 86400, tz=UTC)
    day_iso = quota.next_utc_midnight(current).isoformat()
    month_iso = quota.next_utc_month_start(current).isoformat()
    _RESET_ISO_CACHE = (day_idx, day_iso, month_iso)
    return day_iso if window == "day" else month_iso


#: Usage fields about money that an upstream's billing may have put in a usage
#: block: the gateway's own names, and OpenRouter's ``cost_details`` and
#: ``is_byok``.
_UPSTREAM_BILLING_FIELDS = frozenset({*BILLING_USAGE_FIELDS, "cost_details", "is_byok"})

#: Decimal places of a reported USD charge: the request log's ``cost_usd``
#: (``DECIMAL(12, 8)``), so a response and its log row state the same amount --
#: below the per-request ceiling, where the charge reported is the ledger's
#: (:func:`counted_charge`).
_COST_PLACES = 8

#: Decimal places of a reported USD limit and spend: the counters'
#: (``DECIMAL(12, 6)``), as the balance endpoints report them.
_QUOTA_PLACES = 6


def with_billing(
    usage: Mapping[str, Any],
    *,
    cost: Money | None,
    check: SpendCheck | None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return a copy of *usage* with the gateway's charge and quota, and no upstream's.

    Args:
        usage: The usage block about to be returned to the client.
        cost: The request's charge in the ledger currency, as the request's
            billing point computed it, or None when its price is unknown.
        check: :func:`spent_now` of the gate's reading the request was
            admitted on (:func:`serving.spend_ledger.spend_check_of`), taken
            before the request's own charge was recorded, which is added here;
            None when the request passed no quota gate.
        now: When the report is made; the current time when None.

    Returns:
        The usage block to return. A report that cannot be made is left out:
        it never turns a request that was served and billed into an error.
    """
    result = without_billing(usage)
    try:
        result.update(billing_fields(cost=cost, check=check, now=now))
    except Exception:
        logger.warning(
            "The usage block's cost and quota could not be computed; left out",
            exc_info=True,
            extra={"event": "usage_billing_failed"},
        )
    return result


def spent_now(check: SpendCheck | None, *, now: datetime | None = None) -> SpendCheck | None:
    """Return *check* with the costs its read may not show added to its spends.

    The spend ledger writes a request's cost to the counters in the background
    (:meth:`serving.spend_ledger.SpendLedger.record`), so a request admitted
    right after the caller's previous one may read counters without that cost.
    The gate counts what the ledger holds that its read may not show, and so
    does this (:meth:`~serving.spend_ledger.SpendLedger.recorded_costs`), less
    the estimates of requests in flight. Take it before the request's own
    charge is recorded, or that charge is counted twice. Without a per-process
    ledger (no store, or the shared spend mode) there is nothing to add.

    A spend read on an earlier UTC day is not today's. A request admitted
    before midnight that reports after it keeps, for its daily limits, only
    the costs recorded since, which the ledger counts on the current day; the
    same holds for its monthly limits across the start of a month.

    Never raises: it runs before a request is charged and in the middle of a
    stream, which a report must not cost their charge or their answer. On a
    failure, *check* as it is.
    """
    if check is None:
        return None
    try:
        if now is None and datetime is _REAL_DATETIME:
            ts = _wall_time()
            elapsed = time.monotonic() - check.read_at
            if elapsed < 0.0:
                elapsed = 0.0
            today_idx = int(ts) // 86400
            read_idx = int(ts - elapsed) // 86400
            if today_idx == read_idx:
                new_day = False
                new_month = False
            else:
                current = datetime.fromtimestamp(ts, tz=UTC)
                read = datetime.fromtimestamp(ts - elapsed, tz=UTC)
                today, read_day = utc_day(current), utc_day(read)
                new_day, new_month = read_day != today, read_day[:7] != today[:7]
        else:
            current = now or datetime.now(UTC)
            read = current - timedelta(seconds=max(time.monotonic() - check.read_at, 0.0))
            today, read_day = utc_day(current), utc_day(read)
            new_day, new_month = read_day != today, read_day[:7] != today[:7]
        policy = get_accounting_policy()
        if isinstance(check.ledger, SpendLedger):
            costs = check.ledger.recorded_costs(check)
        elif new_day:
            costs = (policy.zero,) * 6
        else:
            return check
        day, month, key_day, key_month, project_day, project_month = costs
        zero = policy.zero
        number = policy.number

        return SpendCheck(
            ledger=check.ledger,
            user_id=check.user_id,
            key_id=check.key_id,
            read_at=check.read_at,
            account_quota_usd=check.account_quota_usd,
            account_spent_usd=(zero if new_day else number(check.account_spent_usd)) + day,
            account_quota_monthly_usd=check.account_quota_monthly_usd,
            account_spent_month_usd=(zero if new_month else number(check.account_spent_month_usd))
            + month,
            key_budget_daily_usd=check.key_budget_daily_usd,
            key_budget_monthly_usd=check.key_budget_monthly_usd,
            key_spent_today_usd=(zero if new_day else number(check.key_spent_today_usd)) + key_day,
            key_spent_month_usd=(zero if new_month else number(check.key_spent_month_usd))
            + key_month,
            key_prefix=check.key_prefix,
            key_label=check.key_label,
            project_id=check.project_id,
            project_name=check.project_name,
            project_budget_daily_usd=check.project_budget_daily_usd,
            project_budget_monthly_usd=check.project_budget_monthly_usd,
            project_spent_today_usd=(zero if new_day else number(check.project_spent_today_usd))
            + project_day,
            project_spent_month_usd=(zero if new_month else number(check.project_spent_month_usd))
            + project_month,
            organization_id=check.organization_id,
            organization_name=check.organization_name,
            organization_limit_usd=check.organization_limit_usd,
            organization_spent_month_usd=check.organization_spent_month_usd,
        )
    except Exception:
        logger.warning(
            "The spend not yet in the counters could not be read for the usage block; "
            "reporting the counters as read",
            exc_info=True,
            extra={"event": "usage_billing_failed"},
        )
        return check


def without_billing(usage: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of *usage* without an upstream's accounting.

    For an upstream answer about to be validated against the gateway's own
    response schema, whose money fields an upstream's need not fit.
    """
    return {key: value for key, value in usage.items() if key not in _UPSTREAM_BILLING_FIELDS}


def billing_fields(
    *,
    cost: Money | None,
    check: SpendCheck | None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return the usage fields stating the charge *cost* and the quota *check* leaves.

    See :func:`with_billing` for the arguments. Empty when there is neither.
    """
    policy = get_accounting_policy()
    charged = None if cost is None else counted_charge(cost)
    fields: dict[str, Any] = {}
    if charged is not None:
        fields["cost_usd"] = round(policy.usd_value(charged), _COST_PLACES)
        if policy.native:
            fields["cost"] = float(charged)
            fields["currency"] = policy.currency
    report = quota_report(check, charged=charged, now=now)
    if report is not None:
        fields["quota"] = report
    return fields


def counted_charge(cost: Money) -> Money:
    """Return what the spend ledger counts for a computed charge of *cost*.

    Nothing unless it is positive, and at most the per-request ceiling
    (:func:`serving.spend_ledger.capped_cost` records the ceiling for more).
    """
    policy = get_accounting_policy()
    amount = policy.number(cost)
    if not amount > 0:
        return policy.zero
    return min(amount, max_request_cost())


def quota_report(
    check: SpendCheck | None,
    *,
    charged: Money | None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Return the tightest limit *check* holds the request to, once *charged* is counted.

    None without a check. ``charged`` is a counted charge
    (:func:`counted_charge`) in the ledger currency, None for none.
    """
    if check is None:
        return None
    policy = get_accounting_policy()
    number = policy.number
    charge = policy.zero if charged is None else number(charged)
    binding: tuple[str, str, Money, Money, Money] | None = None
    for scope, window, limit, spent in _limits(check):
        limit_amount = number(limit)
        spent_amount = number(spent) + charge
        left = max(limit_amount - spent_amount, policy.zero)
        if binding is None or left < binding[4]:
            binding = (scope, window, limit_amount, spent_amount, left)
    if binding is None:
        return None
    scope, window, limit_amount, spent_amount, left = binding
    if now is None and datetime is _REAL_DATETIME:
        reset_at_iso = _cached_reset_iso(window)
    else:
        current = now or datetime.now(UTC)
        reset_at = (
            quota.next_utc_midnight(current)
            if window == "day"
            else quota.next_utc_month_start(current)
        )
        reset_at_iso = reset_at.isoformat()
    quota_usd = round(policy.usd_value(limit_amount), _QUOTA_PLACES)
    spent_usd = round(policy.usd_value(spent_amount), _QUOTA_PLACES)
    report: dict[str, Any] = {
        "scope": scope,
        "window": window,
        "quota_usd": quota_usd,
        "spent_usd": spent_usd,
        "remaining_usd": round(max(quota_usd - spent_usd, 0.0), _QUOTA_PLACES),
        "reset_at": reset_at_iso,
    }
    if policy.native:
        report.update(
            {
                "quota": float(limit_amount),
                "spent": float(spent_amount),
                "remaining": float(left),
                "currency": policy.currency,
            }
        )
    return report


def _limits(check: SpendCheck) -> list[tuple[str, str, Money, Money]]:
    """The limits *check* holds the request to, in the gate's order, with their spends.

    The organization's monthly limit is left out (see the module docstring).
    """
    candidates = (
        ("key", "day", check.key_budget_daily_usd, check.key_spent_today_usd),
        ("key", "month", check.key_budget_monthly_usd, check.key_spent_month_usd),
        ("project", "day", check.project_budget_daily_usd, check.project_spent_today_usd),
        ("project", "month", check.project_budget_monthly_usd, check.project_spent_month_usd),
        ("account", "day", check.account_quota_usd, check.account_spent_usd),
        ("account", "month", check.account_quota_monthly_usd, check.account_spent_month_usd),
    )
    return [
        (scope, window, limit, spent)
        for scope, window, limit, spent in candidates
        if limit is not None
    ]
