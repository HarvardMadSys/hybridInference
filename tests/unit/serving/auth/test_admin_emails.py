"""Which accounts ``ADMIN_EMAILS`` makes administrators, and when (``serving.auth.admin_emails``).

It is a seed: only a listed account still at ``free``, whose address is
verified, is raised. For such an account, as it was read, ``seed_admin_role``
asks the store for one conditional write
(``OperationalStore.promote_listed_account``), saying whether an
authenticator is required (``ADMIN_TWO_FACTOR_REQUIRED``), what the token
is for and, for a password sign-in, the password hash it checked; it signs
the account in as an administrator when that write raised it. When it did not, the account is read again and signs in at the role it
holds then. Any other account is answered without the store. What the write
decides, the audit row it leaves and a role changed in between are covered
against PostgreSQL (``tests/integration/serving/storage/test_admin_emails_seed_postgres.py``).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.auth import admin_emails
from serving.config import settings as settings_module
from serving.config.settings import get_settings
from serving.storage.base import OperationalStore

LISTED = "ops-lead@example.edu"


@pytest.fixture
def deployment(monkeypatch):
    """``LISTED`` is on the list, in capitals; no second factor is required yet.

    Both settings objects, because ``is_admin_email`` reads the module's shared
    one and ``admin_two_factor_required`` reads ``get_settings()``.
    """
    shared = {id(s): s for s in (get_settings(), settings_module.settings)}.values()

    def configure(*, two_factor_required: bool) -> None:
        for settings in shared:
            monkeypatch.setattr(settings, "admin_emails", f"other@example.edu, {LISTED.upper()}")
            monkeypatch.setattr(settings, "admin_two_factor_required", two_factor_required)

    configure(two_factor_required=False)
    return configure


def _store(*, raised: bool = True, row: dict | None = None):
    """A store whose conditional write answers *raised* and whose account read gives *row*."""
    store = MagicMock(spec=OperationalStore)
    store.promote_listed_account = AsyncMock(return_value=raised)
    store.get_user_by_id = AsyncMock(return_value=row)
    return store


async def _seed(
    store, *, email=LISTED, role="free", email_verified=True, trigger="sign_in", **checked
):
    return await admin_emails.seed_admin_role(
        store,
        user_id="u-1",
        email=email,
        role=role,
        email_verified=email_verified,
        trigger=trigger,
        **checked,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("trigger", "checked"),
    [("sign_in", {"password_hash": "$argon2id$checked"}), ("token", {})],
    ids=["sign_in", "token"],
)
@pytest.mark.parametrize("two_factor_required", [False, True], ids=["optional", "required"])
async def test_a_listed_free_account_is_raised_by_one_conditional_write(
    deployment, two_factor_required, trigger, checked
):
    deployment(two_factor_required=two_factor_required)
    store = _store()

    assert await _seed(store, email=" Ops-Lead@Example.EDU ", trigger=trigger, **checked) == "admin"

    # The address as read, for the write to require it again; the write, not
    # this read, decides about the authenticator. A password sign-in's write
    # requires the hash it checked the password against: a sign-in refused
    # because the password changed meanwhile must raise nothing. A token has
    # no password to check.
    assert store.mock_calls == [
        (
            "promote_listed_account",
            ("u-1",),
            {
                "email": " Ops-Lead@Example.EDU ",
                "require_authenticator": two_factor_required,
                "trigger": trigger,
                "password_hash": checked.get("password_hash"),
            },
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({"role": "free"}, "free"),
        ({"role": "internal"}, "internal"),
        ({"role": "admin"}, "admin"),
        (None, "free"),
    ],
    ids=["not-raised", "given-another-role", "raised-elsewhere", "gone"],
)
@pytest.mark.parametrize("two_factor_required", [False, True], ids=["optional", "required"])
async def test_an_account_the_write_does_not_raise_signs_in_at_the_role_it_holds_now(
    deployment, two_factor_required, row, expected
):
    # No authenticator while one is required, or the account changed after it
    # was read: an administrator gave it another role, or another sign-in or
    # the start-up seed raised it first. Its token carries neither a role the
    # account does not hold nor the stale one read before the write.
    deployment(two_factor_required=two_factor_required)
    store = _store(raised=False, row=row)

    assert await _seed(store) == expected

    store.promote_listed_account.assert_awaited_once()
    store.get_user_by_id.assert_awaited_once_with("u-1")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("email", "role", "expected"),
    [
        ("nobody@example.edu", "free", "free"),
        (None, "free", "free"),
        ("", None, "free"),
        (LISTED, "pro", "pro"),
        (LISTED, "internal", "internal"),
        (LISTED, "admin", "admin"),
    ],
    ids=["unlisted", "no-email", "blank", "pro", "internal", "admin"],
)
@pytest.mark.parametrize("two_factor_required", [False, True], ids=["optional", "required"])
async def test_any_other_account_keeps_its_role_and_is_not_written(
    deployment, two_factor_required, email, role, expected
):
    deployment(two_factor_required=two_factor_required)
    store = _store()

    assert await _seed(store, email=email, role=role) == expected

    assert store.mock_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("email_verified", [False, None], ids=["unverified", "unset"])
@pytest.mark.parametrize("two_factor_required", [False, True], ids=["optional", "required"])
async def test_a_listed_account_whose_address_is_unproven_keeps_its_role(
    deployment, two_factor_required, email_verified
):
    # Whoever signs up types the address: the role waits for its owner to
    # prove it, whatever the account's authenticator.
    deployment(two_factor_required=two_factor_required)
    store = _store()

    assert await _seed(store, email_verified=email_verified) == "free"

    assert store.mock_calls == []


@pytest.mark.parametrize(
    ("email", "role", "email_verified", "expected"),
    [
        (LISTED.upper(), "free", True, True),
        (LISTED, None, True, True),
        (LISTED, "free", False, False),
        (LISTED, "free", None, False),
        (LISTED, "internal", True, False),
        (LISTED, "admin", True, False),
        ("nobody@example.edu", "free", True, False),
        (None, "free", True, False),
    ],
)
def test_awaits_promotion(deployment, email, role, email_verified, expected):
    assert admin_emails.awaits_promotion(email, role, email_verified) is expected
