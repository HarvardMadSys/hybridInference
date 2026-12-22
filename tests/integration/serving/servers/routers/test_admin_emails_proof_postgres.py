"""``ADMIN_EMAILS`` raises only an account whose owner proved its address: the real routes (Postgres).

Whoever signs up types the address, and while the deployment does not require
verification (``SIGNUP_REQUIRE_EMAIL_VERIFICATION`` off) the account signs in
without anyone proving it. Sign-up stores such an address unverified, and
``ADMIN_EMAILS`` raises an account only once its address is verified
(``serving.auth.admin_emails``), at sign-in and at every token as at a gateway
start (``tests/integration/serving/storage/test_admin_emails_seed_postgres.py``).
The owner proves it with the link ``POST /auth/resend-verification`` mails.

Nor does public sign-up take a listed address, whether or not verification is
required: whoever signs up chooses the password, and the owner's click on the
verification link would then raise an account someone else holds. It answers
as it answers an address another account holds.

Run with: make test-db-local ARGS="tests/integration/serving/servers/routers/test_admin_emails_proof_postgres.py"
"""

from __future__ import annotations

import re
from unittest.mock import MagicMock

import pytest

from serving.config.settings import get_settings
from serving.servers.routers import auth_routes
from tests.fixtures.auth_factories import create_signup_request
from tests.fixtures.auth_helpers import seed_test_user

pytest_plugins = ["tests.fixtures.auth_backend"]
pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

LISTED = "ops-lead@example.edu"
TAKEN = "someone@example.edu"
PASSWORD = "Owner-Pass-12345"
ATTACKER_PASSWORD = "Attacker-Pass-12345"
_LINK = re.compile(r"/verify-email\?token=([A-Za-z0-9_\-]+)")


def _settings_alone():
    """No runtime settings: the gateway reads the verification switch from ``Settings``."""
    raise RuntimeError("RuntimeSettings not initialized")


@pytest.fixture
def deployment(auth_env, monkeypatch):
    """Open sign-up without verification, nothing listed yet, no second factor required."""
    settings = get_settings()
    monkeypatch.setattr(
        "serving.config.runtime_settings.get_runtime_settings_instance", _settings_alone
    )
    monkeypatch.setattr(settings, "signup_require_email_verification", False)
    monkeypatch.setattr(settings, "admin_emails", "")
    monkeypatch.setattr(settings, "admin_two_factor_required", False)
    return settings


@pytest.fixture
def mailbox(monkeypatch):
    """Every mail the gateway sends, as ``send_email`` was called."""
    sent = MagicMock(return_value=True)
    monkeypatch.setattr(auth_routes, "is_email_enabled", lambda: True)
    monkeypatch.setattr("serving.utils.email.send_email", sent)
    return sent


def _link_token(mailbox: MagicMock, address: str) -> str:
    [text] = [call.args[3] for call in mailbox.call_args_list if call.args[0] == address]
    return _LINK.search(text).group(1)


async def _role(op_store, user_id: str) -> str:
    return (await op_store.get_user_by_id(user_id))["role"]


def _answer(response) -> tuple[int, dict]:
    """What a refusal says, without the moment it was made."""
    body = dict(response.json())
    body.pop("timestamp", None)
    if isinstance(body.get("error"), dict):
        body["error"] = {k: v for k, v in body["error"].items() if k != "timestamp"}
    return response.status_code, body


async def test_a_listed_address_signed_up_without_verification_waits_for_its_owner(
    auth_app_client, auth_backend, clean_auth_tables, deployment, mailbox
):
    op_store = auth_backend[0]
    signup = await auth_app_client.post(
        "/auth/signup", json=create_signup_request(email=LISTED, password=PASSWORD)
    )
    assert signup.status_code == 201, signup.text
    user_id = signup.json()["user_id"]
    # Nothing proved the address: sign-up did not mail it, and stored it unverified.
    assert mailbox.call_count == 0
    assert (await op_store.get_user_by_id(user_id))["email_verified"] is False

    # The address is listed afterwards. The account signs in, at its own role,
    # at sign-in and at a token refresh alike.
    deployment.admin_emails = LISTED.upper()
    signed_in = await auth_app_client.post(
        "/auth/login", json={"email": LISTED, "password": PASSWORD}
    )
    assert signed_in.status_code == 200, signed_in.text
    user = signed_in.json()["user"]
    assert (user["role"], user["is_admin"], user["email_verified"]) == ("free", False, False)
    refreshed = await auth_app_client.post("/auth/refresh")
    assert refreshed.status_code == 200, refreshed.text
    assert await _role(op_store, user_id) == "free"

    # Its owner proves the address with the link a resend mails to it; the
    # next token is an administrator's.
    resent = await auth_app_client.post("/auth/resend-verification", json={"email": LISTED})
    assert resent.status_code == 200, resent.text
    opened = await auth_app_client.get(
        "/auth/verify-email", params={"token": _link_token(mailbox, LISTED)}
    )
    assert (opened.status_code, opened.json()["email_verified"]) == (200, True)
    refreshed = await auth_app_client.post("/auth/refresh")
    assert refreshed.status_code == 200, refreshed.text
    assert await _role(op_store, user_id) == "admin"


@pytest.mark.parametrize("verification", [True, False], ids=["required", "not-required"])
@pytest.mark.parametrize("two_factor", [False, True], ids=["one-factor", "two-factor"])
async def test_sign_up_refuses_a_listed_address_as_it_refuses_a_taken_one(
    auth_app_client, auth_backend, clean_auth_tables, deployment, mailbox, verification, two_factor
):
    op_store = auth_backend[0]
    deployment.signup_require_email_verification = verification
    deployment.admin_two_factor_required = two_factor
    deployment.admin_emails = f"other@example.edu, {LISTED.upper()}"
    await seed_test_user(op_store, email=TAKEN)

    listed = await auth_app_client.post(
        "/auth/signup", json=create_signup_request(email=LISTED, password=ATTACKER_PASSWORD)
    )
    taken = await auth_app_client.post(
        "/auth/signup", json=create_signup_request(email=TAKEN, password=ATTACKER_PASSWORD)
    )

    assert _answer(listed) == _answer(taken)
    assert listed.status_code == 409
    # No account to raise, and no mail for the owner to click.
    assert await op_store.get_user_by_email(LISTED) is None
    assert mailbox.call_count == 0
