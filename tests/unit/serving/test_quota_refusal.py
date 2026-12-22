"""``quota.first_refusal`` and ``refusal_payload``: which limit ran out, and the 429 for it."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from serving import quota


def test_the_month_starts_again_on_the_first_including_in_december():
    assert quota.next_utc_month_start(datetime(2026, 11, 30, 23, 59, tzinfo=UTC)) == datetime(
        2026, 12, 1, tzinfo=UTC
    )
    assert quota.next_utc_month_start(datetime(2026, 12, 31, 12, tzinfo=UTC)) == datetime(
        2027, 1, 1, tzinfo=UTC
    )


def test_a_key_refusal_names_the_key_by_its_label_or_prefix():
    named, _ = quota.refusal_payload(
        quota.BudgetRefusal("key", "day", 5, 5, key_prefix="hyi-abc", key_label='"ci"')
    )
    unnamed, _ = quota.refusal_payload(
        quota.BudgetRefusal("key", "month", 5, 5, key_prefix="hyi-abc")
    )

    assert named["message"].startswith('API key "ci" reached its daily budget of $5.00')
    assert unnamed["message"].startswith("API key hyi-abc reached its monthly budget")
    assert unnamed["key_prefix"] == "hyi-abc"


def test_quota_help_names_the_note_then_the_address_then_the_operator():
    assert quota.quota_help(contact_email="a@b.test", quota_note="Ask nicely.") == "Ask nicely."
    assert quota.quota_help(contact_email="a@b.test") == (
        "Need more quota? Email a@b.test and explain your use case."
    )
    assert "operator of this deployment" in quota.quota_help()


@pytest.mark.parametrize(
    ("spent_today", "spent_month", "expected"),
    [
        (4.99, 49.99, None),
        (5, 0, ("project", "day")),
        (1, 50, ("project", "month")),
    ],
)
def test_a_project_budget_is_checked_after_the_key_and_before_the_account(
    spent_today, spent_month, expected
):
    refusal = quota.first_refusal(
        account_quota_usd=100,
        account_spent_usd=1,
        project_budget_daily_usd=5,
        project_budget_monthly_usd=50,
        project_spent_today_usd=spent_today,
        project_spent_month_usd=spent_month,
    )

    assert (None if refusal is None else (refusal.scope, refusal.window)) == expected
