"""The quotas of an account that holds no live API key (``serving.servers.auth._account_quotas``).

Spending on an account's behalf (``X-On-Behalf-Of``) and in the console
playground reads the account's quotas from one of its live keys and, when it
holds none, from the quota the account records: the one its next key would
take. Losing its keys -- revoked, suspended, deleted or expired -- must never
lift a limit an administrator set. A daily quota the record leaves NULL on an
account that holds key rows, revoked ones included, is the store's $1000
default, as on its keys and on a key added now. Only an account with no daily
quota recorded and no key rows -- none ever created, or every one deleted
outright -- gets its role's default daily quota.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from serving import accounting
from serving.accounting import AccountingPolicy
from serving.servers.auth import _account_quotas, _daily_quota_usd
from serving.servers.routers import user_routes
from serving.user_tags import TAG_QUOTA_DAILY_KEY, TAG_QUOTA_MONTHLY_KEY

pytestmark = pytest.mark.asyncio

USER = {"id": "u-1", "role": "free"}

#: An administrator's cut: $1 a day, $5 a month.
CUT = {
    "quota_daily_cost_usd": Decimal("1.0000"),
    "quota_monthly_cost_usd": Decimal("5.0000"),
    "quota_daily_cost_amount": Decimal("1.0000"),
    "quota_monthly_cost_amount": Decimal("5.0000"),
    "has_key": True,
}


@pytest.fixture
def role_default(monkeypatch) -> list[str]:
    """Every role's default daily quota is $100; returns the roles it was asked for."""
    seen: list[str] = []

    async def default(role, runtime_settings):
        seen.append(role)
        return Decimal("100")

    monkeypatch.setattr(user_routes, "get_default_daily_quota_for_role", default)
    return seen


def _store(record: dict[str, Any] | None, *, scope: dict[str, Any] | None = None) -> MagicMock:
    """An account with no live key, the quota it records, and its organization (if any)."""
    store = MagicMock()
    store.get_quota_context_for_user = AsyncMock(return_value=[])
    store.get_account_quota = AsyncMock(return_value=record)
    store.get_organization_spend_scope = AsyncMock(return_value=scope)
    return store


async def test_an_account_whose_keys_are_gone_keeps_the_quota_it_records(role_default):
    store = _store(CUT)

    daily, monthly, daily_amount, monthly_amount, organization = await _account_quotas(store, USER)

    assert (daily, monthly) == (Decimal("1.0000"), Decimal("5.0000"))
    assert (daily_amount, monthly_amount) == (Decimal("1.0000"), Decimal("5.0000"))
    assert organization == {}
    assert role_default == []
    store.get_account_quota.assert_awaited_once_with("u-1")


async def test_a_zero_quota_outlives_the_keys(role_default):
    store = _store({**CUT, "quota_daily_cost_usd": Decimal("0"), "quota_daily_cost_amount": None})

    daily, _monthly, daily_amount, *_ = await _account_quotas(store, USER)

    assert (daily, daily_amount) == (Decimal("0"), Decimal("0"))
    assert role_default == []


async def test_an_account_that_never_held_a_key_gets_its_roles_default(role_default):
    daily, monthly, daily_amount, monthly_amount, _ = await _account_quotas(_store(None), USER)

    assert (daily, monthly) == (Decimal("100"), None)
    assert (daily_amount, monthly_amount) == (Decimal("100"), None)
    assert role_default == ["free"]


async def test_a_null_daily_quota_its_keys_carry_stays_the_keys_default(role_default):
    """As on the keys, and on a key added now: the gate reads NULL as the store's default.

    That is $1000 a day, above the role's default ($100 here) that such an
    account got before its record held it: its revoked keys carried no daily
    quota, and a key it adds now carries none either.
    """
    record = {**CUT, "quota_daily_cost_usd": None, "quota_daily_cost_amount": None}

    daily, monthly, daily_amount, *_ = await _account_quotas(_store(record), USER)

    assert (daily, daily_amount) == (None, None)
    assert _daily_quota_usd({"quota_daily_cost_usd": daily}) == 1000.0
    assert monthly == Decimal("5.0000")
    assert role_default == []


async def test_a_record_with_no_daily_quota_and_no_key_left_takes_the_roles_default_daily(
    role_default,
):
    """Its keys deleted outright: the monthly quota it records still holds, as on a new key."""
    record = {
        **CUT,
        "quota_daily_cost_usd": None,
        "quota_daily_cost_amount": None,
        "has_key": False,
    }

    daily, monthly, *_ = await _account_quotas(_store(record), USER)

    assert (daily, monthly) == (Decimal("100"), Decimal("5.0000"))
    assert role_default == ["free"]


@pytest.mark.parametrize(
    ("organization_quota", "held"),
    [(Decimal("20"), Decimal("5.0000")), (Decimal("3"), Decimal("3"))],
    ids=["own-is-lower", "organizations-is-lower"],
)
async def test_a_members_monthly_quota_is_the_lower_of_its_own_and_its_organizations(
    role_default, organization_quota, held
):
    scope = {
        "organization_id": "o-1",
        "organization_name": "Example University",
        "organization_limit_usd": Decimal("1000"),
        "organization_limit_amount": Decimal("1000"),
        "quota_monthly_cost_usd": organization_quota,
        "quota_monthly_cost_amount": organization_quota,
    }

    daily, monthly, _daily_amount, monthly_amount, organization = await _account_quotas(
        _store(CUT, scope=scope), USER
    )

    assert daily == Decimal("1.0000")
    assert (monthly, monthly_amount) == (held, held)
    assert organization["organization_id"] == "o-1"


async def test_a_tag_quota_below_the_record_still_holds(role_default):
    user = {**USER, TAG_QUOTA_DAILY_KEY: Decimal("0.5"), TAG_QUOTA_MONTHLY_KEY: Decimal("2")}

    daily, monthly, daily_amount, monthly_amount, _ = await _account_quotas(_store(CUT), user)

    assert (daily_amount, monthly_amount) == (Decimal("0.5"), Decimal("2"))
    assert (daily, monthly) == (Decimal("0.5"), Decimal("2"))


async def test_on_a_cny_ledger_the_recorded_native_amounts_hold_exactly(monkeypatch, role_default):
    policy = AccountingPolicy("CNY", Decimal("6.7180"), "2026-10-23", "https://example.test/rate")
    monkeypatch.setattr(accounting, "_policy", policy)
    record = {
        "quota_daily_cost_usd": Decimal("1.0000"),
        "quota_monthly_cost_usd": Decimal("5.0000"),
        "quota_daily_cost_amount": Decimal("6.718000000123"),
        "quota_monthly_cost_amount": Decimal("33.59"),
        "has_key": True,
    }

    daily, monthly, daily_amount, monthly_amount, _ = await _account_quotas(_store(record), USER)

    assert (daily_amount, monthly_amount) == (Decimal("6.718000000123"), Decimal("33.59"))
    assert (daily, monthly) == (Decimal("1.0000"), Decimal("5.0000"))
    assert role_default == []


async def test_an_account_with_a_live_key_is_answered_by_it_alone(role_default):
    store = _store(CUT)
    store.get_quota_context_for_user = AsyncMock(
        return_value=[{"quota_daily_cost_usd": Decimal("7"), "quota_monthly_cost_usd": None}]
    )

    daily, monthly, *_ = await _account_quotas(store, USER)

    assert (daily, monthly) == (Decimal("7"), None)
    store.get_account_quota.assert_not_awaited()
