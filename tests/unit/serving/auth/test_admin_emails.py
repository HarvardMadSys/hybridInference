"""Which accounts ``ADMIN_EMAILS`` makes administrators, and when (``serving.auth.admin_emails``).

It is a seed: only a listed account still at ``free``, whose address is
verified, is raised. While ``ADMIN_TWO_FACTOR_REQUIRED`` is on, it is raised
only once it has a confirmed authenticator, as **Admin → Users** gives the role
only then; the authenticator is read only when that is the question.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.auth import admin_emails
from serving.config import settings as settings_module
from serving.config.settings import get_settings

LISTED = "ops-lead@example.edu"
CONFIRMED = {"confirmed_at": datetime(2026, 12, 1, tzinfo=UTC), "pending_session_id": None}
SHOWN_ONLY = {"confirmed_at": None, "pending_session_id": "sess-1"}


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


def _store(two_factor=None):
    store = MagicMock()
    store.get_two_factor = AsyncMock(return_value=two_factor)
    store.update_user_fields = AsyncMock()
    return store


async def _seed(store, *, email=LISTED, role="free", email_verified=True):
    return await admin_emails.seed_admin_role(
        store, user_id="u-1", email=email, role=role, email_verified=email_verified
    )


@pytest.mark.asyncio
async def test_a_listed_free_account_is_raised(deployment):
    store = _store()

    assert await _seed(store, email=" Ops-Lead@Example.EDU ") == "admin"

    store.update_user_fields.assert_awaited_once_with("u-1", role="admin")
    # Nothing to ask of a second factor while none is required.
    store.get_two_factor.assert_not_awaited()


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
async def test_any_other_account_keeps_its_role_and_is_not_read(
    deployment, two_factor_required, email, role, expected
):
    deployment(two_factor_required=two_factor_required)
    store = _store(CONFIRMED)

    assert await _seed(store, email=email, role=role) == expected

    store.update_user_fields.assert_not_awaited()
    store.get_two_factor.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("email_verified", [False, None], ids=["unverified", "unset"])
@pytest.mark.parametrize("two_factor_required", [False, True], ids=["optional", "required"])
async def test_a_listed_account_whose_address_is_unproven_keeps_its_role(
    deployment, two_factor_required, email_verified
):
    # Whoever signs up types the address: the role waits for its owner to
    # prove it, whatever the account's authenticator.
    deployment(two_factor_required=two_factor_required)
    store = _store(CONFIRMED)

    assert await _seed(store, email_verified=email_verified) == "free"

    store.update_user_fields.assert_not_awaited()
    store.get_two_factor.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("row", "expected"),
    [(None, "free"), (SHOWN_ONLY, "free"), (CONFIRMED, "admin")],
    ids=["no-authenticator", "setup-never-confirmed", "authenticator"],
)
async def test_with_a_second_factor_required_only_an_authenticator_raises_it(
    deployment, row, expected
):
    deployment(two_factor_required=True)
    store = _store(row)

    assert await _seed(store) == expected

    store.get_two_factor.assert_awaited_once_with("u-1")
    if expected == "admin":
        store.update_user_fields.assert_awaited_once_with("u-1", role="admin")
    else:
        store.update_user_fields.assert_not_awaited()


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
