"""The charge and the quota a response's usage block states (serving.servers.usage_billing)."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from serving import accounting, spend_ledger
from serving.accounting import AccountingPolicy
from serving.servers.usage_billing import (
    billing_fields,
    counted_charge,
    spent_now,
    with_billing,
    without_billing,
)
from serving.spend_ledger import MAX_REQUEST_COST_USD, SpendCheck, SpendLedger

NOW = datetime(2026, 11, 30, 15, 30, tzinfo=UTC)
MIDNIGHT = "2026-12-01T00:00:00+00:00"
NEXT_MONTH = "2026-12-01T00:00:00+00:00"
TOKENS = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}


def _check(**overrides: Any) -> SpendCheck:
    fields: dict[str, Any] = {
        "ledger": None,
        "user_id": "u1",
        "key_id": None,
        "read_at": time.monotonic(),
        "account_quota_usd": 10.0,
        "account_spent_usd": 2.5,
    }
    fields.update(overrides)
    return SpendCheck(**fields)


@pytest.fixture
def cny(monkeypatch: pytest.MonkeyPatch) -> AccountingPolicy:
    policy = AccountingPolicy(
        currency="CNY",
        usd_to_currency_rate=Decimal("7.2"),
        rate_date="2026-11-05",
        rate_source="https://example.test/synthetic-fixed-rate",
    )
    monkeypatch.setattr(accounting, "_policy", policy)
    return policy


# -- the charge -----------------------------------------------------------------


def test_the_charge_is_stated_in_usd_beside_the_token_counts():
    usage = with_billing(TOKENS, cost=0.000123, check=None, now=NOW)

    assert usage == {**TOKENS, "cost_usd": 0.000123}


def test_the_charge_is_rounded_as_the_request_log_keeps_it():
    # 3 x 0.000041 is 0.00012300000000000001 in binary floats.
    usage = with_billing(TOKENS, cost=3 * 0.000041, check=None, now=NOW)

    assert usage["cost_usd"] == 0.000123


def test_a_free_model_is_charged_nothing_and_says_so():
    assert with_billing(TOKENS, cost=0.0, check=None)["cost_usd"] == 0.0


def test_an_unknown_price_states_no_charge():
    assert "cost_usd" not in with_billing(TOKENS, cost=None, check=None)


def test_a_charge_is_never_negative():
    assert counted_charge(-0.5) == 0.0
    assert with_billing(TOKENS, cost=-0.5, check=None)["cost_usd"] == 0.0


def test_a_charge_beyond_the_per_request_ceiling_is_stated_as_the_ceiling():
    # The spend ledger records the ceiling for such a cost (capped_cost).
    assert counted_charge(MAX_REQUEST_COST_USD * 3) == MAX_REQUEST_COST_USD
    usage = with_billing(TOKENS, cost=MAX_REQUEST_COST_USD * 3, check=None)

    assert usage["cost_usd"] == MAX_REQUEST_COST_USD


# -- the quota ------------------------------------------------------------------


def test_the_account_quota_is_stated_with_this_charge_counted():
    usage = with_billing(TOKENS, cost=0.25, check=_check(), now=NOW)

    assert usage["quota"] == {
        "scope": "account",
        "window": "day",
        "quota_usd": 10.0,
        "spent_usd": 2.75,
        "remaining_usd": 7.25,
        "reset_at": MIDNIGHT,
    }


def test_the_quota_is_stated_without_a_charge_too():
    usage = with_billing(TOKENS, cost=None, check=_check(), now=NOW)

    assert "cost_usd" not in usage
    assert usage["quota"]["spent_usd"] == 2.5
    assert usage["quota"]["remaining_usd"] == 7.5


def test_no_quota_without_a_gate_reading():
    assert "quota" not in with_billing(TOKENS, cost=0.25, check=None)


def test_the_tightest_limit_is_the_one_with_the_least_left():
    check = _check(
        key_id=7,
        key_budget_daily_usd=1.0,
        key_spent_today_usd=0.75,
        account_quota_monthly_usd=100.0,
        account_spent_month_usd=20.0,
    )

    quota = with_billing(TOKENS, cost=0.05, check=check, now=NOW)["quota"]

    assert (quota["scope"], quota["window"]) == ("key", "day")
    assert quota["quota_usd"] == 1.0
    assert quota["spent_usd"] == 0.8
    assert quota["remaining_usd"] == 0.2


def test_a_monthly_limit_resets_at_the_start_of_the_next_month():
    check = _check(
        project_id="p1",
        project_budget_monthly_usd=5.0,
        project_spent_month_usd=4.0,
    )

    quota = with_billing(TOKENS, cost=0.5, check=check, now=NOW)["quota"]

    assert (quota["scope"], quota["window"]) == ("project", "month")
    assert quota["remaining_usd"] == 0.5
    assert quota["reset_at"] == NEXT_MONTH


def test_a_tie_goes_to_the_limit_the_gate_checks_first():
    # The key's and the account's day both have 7.5 left: the gate names the
    # key's first, and so does the report.
    check = _check(key_id=7, key_budget_daily_usd=7.5, key_spent_today_usd=0.0)

    quota = with_billing(TOKENS, cost=None, check=check, now=NOW)["quota"]

    assert quota["scope"] == "key"


def test_an_organization_limit_is_never_stated():
    # Tighter than the account's quota, but its amounts are for the
    # organization's administrators to see.
    check = _check(
        organization_id="org1",
        organization_name="Lab",
        organization_limit_usd=3.0,
        organization_spent_month_usd=2.9,
    )

    quota = with_billing(TOKENS, cost=None, check=check, now=NOW)["quota"]

    assert quota["scope"] == "account"
    assert "organization" not in str(quota)


def test_nothing_is_left_once_the_spend_passes_the_limit():
    check = _check(account_spent_usd=9.99)

    quota = with_billing(TOKENS, cost=0.5, check=check, now=NOW)["quota"]

    assert quota["spent_usd"] == 10.49
    assert quota["remaining_usd"] == 0.0


def test_limits_read_as_decimals_on_a_usd_ledger_are_counted_as_floats():
    # asyncpg returns NUMERIC columns as Decimal; the grant door passes some on.
    check = _check(project_budget_daily_usd=Decimal("2.000000"), project_spent_today_usd=1.0)

    quota = with_billing(TOKENS, cost=0.1, check=check, now=NOW)["quota"]

    assert quota["scope"] == "project"
    assert quota["remaining_usd"] == 0.9


def test_the_usd_amounts_add_up():
    check = _check(account_quota_usd=10.0, account_spent_usd=0.0)

    quota = with_billing(TOKENS, cost=0.01, check=check, now=NOW)["quota"]

    # 10 - 0.01 is 9.99 to the counters' six places, not 9.989999999999998.
    assert quota["remaining_usd"] == 9.99
    assert quota["quota_usd"] - quota["spent_usd"] == pytest.approx(quota["remaining_usd"])


# -- a non-USD ledger -------------------------------------------------------------


def test_a_native_ledger_adds_its_exact_amounts_and_their_currency(cny):
    check = _check(account_quota_usd=Decimal("72"), account_spent_usd=Decimal("7.2"))

    usage = with_billing(TOKENS, cost=Decimal("0.72"), check=check, now=NOW)

    assert usage["cost_usd"] == 0.1
    assert usage["cost"] == 0.72
    assert usage["currency"] == "CNY"
    assert usage["quota"] == {
        "scope": "account",
        "window": "day",
        "quota_usd": 10.0,
        "spent_usd": 1.1,
        "remaining_usd": 8.9,
        "reset_at": MIDNIGHT,
        "quota": 72.0,
        "spent": 7.92,
        "remaining": 64.08,
        "currency": "CNY",
    }


def test_a_usd_ledger_adds_no_native_amount_and_no_currency():
    usage = with_billing(TOKENS, cost=0.1, check=_check(), now=NOW)

    assert "cost" not in usage
    assert "currency" not in usage
    assert not {"quota", "spent", "remaining", "currency"} & set(usage["quota"])


# -- an upstream's accounting -------------------------------------------------------


UPSTREAM_ACCOUNTING = {
    # OpenRouter's
    "cost": 0.5,
    "cost_details": {"upstream_inference_cost": 0.4},
    "is_byok": False,
    # another gateway's
    "cost_usd": 0.5,
    "currency": "USD",
    "quota": {"scope": "account", "remaining_usd": 1.0},
}


def test_an_upstreams_accounting_is_replaced_by_the_gateways():
    usage = with_billing({**TOKENS, **UPSTREAM_ACCOUNTING}, cost=0.01, check=_check(), now=NOW)

    assert usage["cost_usd"] == 0.01
    assert usage["quota"]["remaining_usd"] == 7.49
    assert not {"cost", "cost_details", "is_byok", "currency"} & set(usage)


def test_an_upstreams_accounting_is_dropped_even_with_nothing_to_add():
    assert with_billing({**TOKENS, **UPSTREAM_ACCOUNTING}, cost=None, check=None) == TOKENS
    assert without_billing({**TOKENS, **UPSTREAM_ACCOUNTING}) == TOKENS


def test_the_usage_given_is_not_changed():
    usage = {**TOKENS, "cost": 0.5}

    with_billing(usage, cost=0.01, check=_check())

    assert usage == {**TOKENS, "cost": 0.5}


def test_a_report_that_cannot_be_made_is_left_out_not_raised(caplog):
    broken = _check(account_quota_usd="not a number")

    with caplog.at_level(logging.WARNING):
        usage = with_billing({**TOKENS, "quota": {"x": 1}}, cost=0.01, check=broken)

    assert usage == TOKENS
    assert any(record.__dict__.get("event") == "usage_billing_failed" for record in caplog.records)


def test_billing_fields_alone_are_empty_without_a_charge_or_a_check():
    assert billing_fields(cost=None, check=None) == {}


# -- the spend the counters do not show yet -------------------------------------------


class _BlockedStore:
    """Counters whose writes never land while the test runs."""

    def __init__(self) -> None:
        self.gate = asyncio.Event()

    async def increment_user_cost(self, *args: Any, **kwargs: Any) -> None:
        await self.gate.wait()


async def test_spent_now_adds_the_costs_recorded_but_not_yet_written():
    store = _BlockedStore()
    ledger = SpendLedger(store)
    ledger.record("u1", 0.5, api_key_id=7)
    await asyncio.sleep(0)

    check = _check(
        ledger=ledger,
        key_id=7,
        key_budget_daily_usd=5.0,
        key_spent_today_usd=1.0,
        account_quota_monthly_usd=100.0,
        account_spent_month_usd=20.0,
    )
    now = spent_now(check)

    assert (now.account_spent_usd, now.account_spent_month_usd) == (3.0, 20.5)
    assert (now.key_spent_today_usd, now.key_spent_month_usd) == (1.5, 0.5)
    # The limits and what identifies the check are the gate's.
    assert (now.account_quota_usd, now.key_budget_daily_usd, now.read_at) == (
        10.0,
        5.0,
        check.read_at,
    )
    quota = with_billing(TOKENS, cost=0.25, check=now, now=NOW)["quota"]
    assert (quota["scope"], quota["spent_usd"], quota["remaining_usd"]) == ("key", 1.75, 3.25)
    store.gate.set()
    assert await ledger.flush()


def test_spent_now_without_a_per_process_ledger_is_the_check_as_read():
    assert spent_now(None) is None
    no_store = _check()
    assert spent_now(no_store) is no_store

    class _SharedLedger:
        shared = True

    shared = _check(ledger=_SharedLedger())
    assert spent_now(shared) is shared


def test_spent_now_reports_the_counters_as_read_when_the_ledger_fails(caplog):
    class _FailingLedger(SpendLedger):
        def recorded_costs(self, check):
            raise RuntimeError("ledger broke")

    check = _check(ledger=_FailingLedger(object()))

    with caplog.at_level(logging.WARNING):
        assert spent_now(check) is check

    assert any(record.__dict__.get("event") == "usage_billing_failed" for record in caplog.records)


# -- a spend read on an earlier UTC day ---------------------------------------------


def _read_an_hour_ago(**overrides: Any) -> SpendCheck:
    return _check(read_at=time.monotonic() - 3600, **overrides)


def test_a_spend_read_before_midnight_is_not_counted_for_the_new_day():
    # Admitted at 23:30 UTC, reporting at 00:30: the day counters it read were
    # yesterday's. The month is the same.
    check = _read_an_hour_ago(
        account_spent_usd=9.0, account_quota_monthly_usd=100.0, account_spent_month_usd=50.0
    )

    now = spent_now(check, now=datetime(2026, 12, 2, 0, 30, tzinfo=UTC))

    assert (now.account_spent_usd, now.account_spent_month_usd) == (0.0, 50.0)
    quota = with_billing(TOKENS, cost=0.1, check=now, now=datetime(2026, 12, 2, 0, 30, tzinfo=UTC))
    assert (quota["quota"]["window"], quota["quota"]["spent_usd"]) == ("day", 0.1)
    assert quota["quota"]["reset_at"] == "2026-12-03T00:00:00+00:00"


def test_a_spend_read_in_the_last_month_is_not_counted_for_the_new_one():
    check = _read_an_hour_ago(
        account_spent_usd=9.0,
        account_quota_monthly_usd=100.0,
        account_spent_month_usd=50.0,
        key_id=7,
        key_budget_monthly_usd=20.0,
        key_spent_month_usd=19.0,
    )

    now = spent_now(check, now=datetime(2026, 12, 1, 0, 30, tzinfo=UTC))

    assert (now.account_spent_usd, now.account_spent_month_usd, now.key_spent_month_usd) == (
        0.0,
        0.0,
        0.0,
    )


def test_a_spend_read_the_same_day_is_kept_as_read():
    check = _check(account_spent_usd=9.0)

    assert spent_now(check, now=datetime.now(UTC)) is check


async def test_after_midnight_the_day_counts_the_costs_recorded_since(monkeypatch):
    # The ledger counts a cost on the day it is recorded.
    monkeypatch.setattr(
        spend_ledger,
        "utc_day",
        lambda now=None: "2026-12-02" if now is None else now.strftime("%Y-%m-%d"),
    )
    store = _BlockedStore()
    ledger = SpendLedger(store)
    ledger.record("u1", 0.5)
    await asyncio.sleep(0)
    check = _read_an_hour_ago(ledger=ledger, account_spent_usd=9.0)

    now = spent_now(check, now=datetime(2026, 12, 2, 0, 30, tzinfo=UTC))

    assert now.account_spent_usd == 0.5
    store.gate.set()
    assert await ledger.flush()
