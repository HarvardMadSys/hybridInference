"""``0029_orgs``: organizations, their connections and members, the audit column."""

from __future__ import annotations

from decimal import Decimal

import pytest

from ops.accounting_currency import migrate_currency
from serving.accounting import AccountingPolicy, bind_accounting_policy
from serving.storage.accounting_schema import accounting_schema_problems
from tests.fixtures import migrations as mig

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

POLICY = AccountingPolicy("CNY", Decimal("6.7180"), "2026-11-05", "synthetic fixed rate")


@pytest.fixture
async def scratch():
    async with mig.scratch_database() as name:
        yield name


async def test_a_limit_written_in_usd_gets_its_native_amount(scratch):
    await mig.upgrade(scratch)
    async with mig.connected(scratch) as conn:
        await conn.execute(
            "INSERT INTO orgs (id, name, monthly_limit_usd) VALUES ('o-1', 'Example One', 1000)"
        )
        created = await conn.fetchrow(
            "SELECT monthly_limit_amount, default_member_monthly_limit_amount, "
            "accounting_currency FROM orgs WHERE id = 'o-1'"
        )
        await conn.execute("UPDATE orgs SET default_member_monthly_limit_usd = 20 WHERE id = 'o-1'")
        updated = await conn.fetchval(
            "SELECT default_member_monthly_limit_amount FROM orgs WHERE id = 'o-1'"
        )
        # The limit an organization sets for one member is a pair on its membership.
        await conn.execute("INSERT INTO users (id, email) VALUES ('u-1', 'a@example.edu')")
        await conn.execute(
            "INSERT INTO org_memberships (user_id, organization_id) VALUES ('u-1', 'o-1')"
        )
        member = "SELECT monthly_limit_usd, monthly_limit_amount, accounting_currency "
        member += "FROM org_memberships WHERE user_id = 'u-1'"
        joined = await conn.fetchrow(member)
        await conn.execute(
            "UPDATE org_memberships SET monthly_limit_usd = 30 WHERE user_id = 'u-1'"
        )
        limited = await conn.fetchrow(member)
        # A write that names neither column leaves the pair as it is.
        await conn.execute("UPDATE org_memberships SET role = 'admin'")
        after_role = await conn.fetchrow(member)
        await conn.execute(
            "UPDATE org_memberships SET monthly_limit_usd = NULL WHERE user_id = 'u-1'"
        )
        cleared = await conn.fetchrow(member)

    # A USD ledger: the native amount is the USD amount, and no limit stays no limit.
    assert created["monthly_limit_amount"] == Decimal(1000)
    assert created["default_member_monthly_limit_amount"] is None
    assert created["accounting_currency"] == "USD"
    assert updated == Decimal(20)
    assert tuple(joined) == (None, None, "USD")
    assert tuple(limited) == (Decimal(30), Decimal(30), "USD")
    assert tuple(after_role) == tuple(limited)
    assert tuple(cleared) == (None, None, "USD")


async def test_the_startup_check_of_the_ledger_covers_the_limits(scratch):
    await mig.upgrade(scratch)
    async with mig.connected(scratch) as conn:
        complete = await accounting_schema_problems(conn)
        await conn.execute("DROP TRIGGER orgs_accounting_amounts ON orgs")
        await conn.execute("DROP TRIGGER org_memberships_accounting_amounts ON org_memberships")
        without_triggers = await accounting_schema_problems(conn)

    assert complete == []
    assert without_triggers == [
        "trigger orgs_accounting_amounts is missing",
        "trigger org_memberships_accounting_amounts is missing",
    ]


async def test_the_offline_currency_migration_converts_the_limits_of_an_organization(
    scratch, monkeypatch
):
    """A USD deployment that has organizations moves its ledger to CNY."""

    async def offline(_conn):
        return None

    monkeypatch.setattr("ops.accounting_currency._require_offline", offline)
    await mig.upgrade(scratch)
    async with mig.connected(scratch) as conn:
        await conn.execute(
            "INSERT INTO orgs "
            "(id, name, monthly_limit_usd, default_member_monthly_limit_usd) "
            "VALUES ('o-1', 'Example One', 1000, 20)"
        )
        await conn.execute("INSERT INTO orgs (id, name) VALUES ('o-2', 'Example Two')")
        await conn.execute(
            "INSERT INTO spend_counters (scope_id, period, cost_usd, requests) "
            "VALUES ('o:o-1', 'm:2026-11', 12.5, 4)"
        )
        await conn.execute("INSERT INTO users (id, email) VALUES ('u-1', 'a@example.edu')")
        await conn.execute("INSERT INTO users (id, email) VALUES ('u-2', 'b@example.edu')")
        await conn.execute(
            "INSERT INTO org_memberships (user_id, organization_id, monthly_limit_usd) "
            "VALUES ('u-1', 'o-1', 30), ('u-2', 'o-1', NULL)"
        )
        try:
            result = await migrate_currency(conn, POLICY, apply=True)
            one = await conn.fetchrow(
                "SELECT monthly_limit_usd, monthly_limit_amount, "
                "default_member_monthly_limit_usd, default_member_monthly_limit_amount, "
                "accounting_currency FROM orgs WHERE id = 'o-1'"
            )
            two = await conn.fetchrow(
                "SELECT monthly_limit_amount, default_member_monthly_limit_amount, "
                "accounting_currency FROM orgs WHERE id = 'o-2'"
            )
            counter = await conn.fetchrow(
                "SELECT cost_usd, cost_amount, accounting_currency FROM spend_counters "
                "WHERE scope_id = 'o:o-1'"
            )
            members = await conn.fetch(
                "SELECT monthly_limit_usd, monthly_limit_amount, accounting_currency "
                "FROM org_memberships ORDER BY user_id"
            )
            # A converted row takes the writes of the native ledger: a rename,
            # and a limit written in the native unit, whose USD equivalent follows.
            await conn.execute("UPDATE orgs SET name = 'Renamed' WHERE id = 'o-1'")
            await conn.execute("UPDATE orgs SET monthly_limit_amount = 7000 WHERE id = 'o-1'")
            rewritten = await conn.fetchval("SELECT monthly_limit_usd FROM orgs WHERE id = 'o-1'")
        finally:
            bind_accounting_policy(None)

    assert result["applied"] is True
    converted = result["tables"]["orgs"]
    assert Decimal(converted["monthly_limit_amount"]["native_total"]) == Decimal("6718")
    assert Decimal(converted["default_member_monthly_limit_amount"]["native_total"]) == (
        Decimal("134.36")
    )
    # The USD values stay as they were; the native ones are the USD ones at the rate.
    assert (one["monthly_limit_usd"], one["monthly_limit_amount"]) == (
        Decimal("1000"),
        Decimal("6718"),
    )
    assert (
        one["default_member_monthly_limit_usd"],
        one["default_member_monthly_limit_amount"],
    ) == (Decimal("20"), Decimal("134.36"))
    assert one["accounting_currency"] == "CNY"
    # No limit stays no limit, and the row is tagged all the same.
    assert tuple(two) == (None, None, "CNY")
    assert (counter["cost_usd"], counter["cost_amount"], counter["accounting_currency"]) == (
        Decimal("12.5"),
        Decimal("83.975"),
        "CNY",
    )
    assert rewritten == (Decimal(7000) / POLICY.usd_to_currency_rate).quantize(Decimal("0.0001"))
    # The limit of a member converts as the limits of its organization do.
    converted = result["tables"]["org_memberships"]
    assert Decimal(converted["monthly_limit_amount"]["native_total"]) == Decimal("201.54")
    assert [tuple(row) for row in members] == [
        (Decimal("30"), Decimal("201.54"), "CNY"),
        (None, None, "CNY"),
    ]
