"""``ADMIN_EMAILS`` while administrators need a second factor: the real app and PostgreSQL.

With ``ADMIN_TWO_FACTOR_REQUIRED`` on, **Admin → Users** gives the admin role
only to an account that has an authenticator. ``ADMIN_EMAILS`` follows the same
rule wherever it raises an account -- at sign-in and at every later token
(refresh, account switch) here, at a gateway start in
``tests/integration/serving/storage/test_admin_emails_seed_postgres.py``. A
listed account signs in at its own role until it has an authenticator; the next
token after that is an administrator's. The rule cannot tell whose
authenticator it is: whoever signs in with the account's password and adds one
is raised as well, which is why deployment.md asks the owner to add one before
the address is listed.

Run with: make test-db-local ARGS="tests/integration/serving/servers/routers/test_admin_emails_two_factor_postgres.py"
"""

from __future__ import annotations

import secrets

import pytest

from serving.auth import two_factor as tf
from serving.config import settings as settings_module
from serving.config.settings import get_settings
from serving.utils.login_rate_limit import reset_login_rate_limit_state
from tests.fixtures.auth_helpers import seed_test_user

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

CHROME = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)


@pytest.fixture
def listed(auth_app, monkeypatch):
    """An address of its own on ``ADMIN_EMAILS``, and administrators need a second factor.

    Its own, because this app's database keeps the accounts of earlier tests.
    Both settings objects, because ``is_admin_email`` reads the module's shared
    one and ``admin_two_factor_required`` reads ``get_settings()``.
    """
    address = f"ops-lead-{secrets.token_hex(6)}@example.edu"
    for settings in {id(s): s for s in (get_settings(), settings_module.settings)}.values():
        monkeypatch.setattr(settings, "admin_emails", address.upper())
        monkeypatch.setattr(settings, "admin_two_factor_required", True)
    reset_login_rate_limit_state()
    yield address
    reset_login_rate_limit_state()


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "User-Agent": CHROME}


async def _sign_in(client, user: dict) -> dict:
    response = await client.post(
        "/auth/login",
        json={"email": user["email"], "password": user["password"]},
        headers={"User-Agent": CHROME},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _refresh(client) -> str:
    response = await client.post("/auth/refresh", headers={"User-Agent": CHROME})
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


async def _role(op_store, user_id: str) -> str:
    return (await op_store.get_user_by_id(user_id))["role"]


async def _admin(client, token: str):
    return await client.get("/admin/audit-log/actions", headers=_headers(token))


async def _enroll(op_store, user_id: str) -> None:
    """Give *user_id* a confirmed authenticator, as ``/auth/two-factor/confirm`` leaves one."""
    encrypted = tf.encrypt_secret(tf.generate_secret())
    await op_store.set_pending_two_factor(
        user_id, encrypted, sid="enrolling", ttl_seconds=600, attempts=5
    )
    assert await op_store.confirm_two_factor(
        user_id,
        pending_secret_encrypted=encrypted,
        step=tf.current_step(),
        recovery_code_hashes=[],
        sid="enrolling",
        environment="browser",
    )


async def test_a_listed_account_without_an_authenticator_signs_in_at_its_own_role(
    auth_client, require_db, listed
):
    user = await seed_test_user(require_db, email=listed)

    signed_in = await _sign_in(auth_client, user)

    assert (signed_in["user"]["role"], signed_in["user"]["is_admin"]) == ("free", False)
    assert await _role(require_db, user["id"]) == "free"
    token = signed_in["access_token"]
    # Its settings say what administrator access waits for.
    status = await auth_client.get("/auth/two-factor", headers=_headers(token))
    assert status.status_code == 200, status.text
    assert (status.json()["enabled"], status.json()["required"]) == (False, True)

    # A setup started and never confirmed is no authenticator: a refresh
    # leaves the account where it was.
    setup = await auth_client.post(
        "/auth/two-factor/setup", headers=_headers(token), json={"password": user["password"]}
    )
    assert setup.status_code == 200, setup.text
    token = await _refresh(auth_client)

    assert await _role(require_db, user["id"]) == "free"
    me = await auth_client.get("/user/me", headers=_headers(token))
    assert (me.json()["role"], me.json()["is_admin"]) == ("free", False)
    refused = await _admin(auth_client, token)
    assert refused.status_code == 403
    assert refused.json()["error"]["message"] == "Admin access required."


async def test_a_listed_account_is_an_administrator_from_the_token_after_its_authenticator(
    auth_client, require_db, listed
):
    user = await seed_test_user(require_db, email=listed)
    token = (await _sign_in(auth_client, user))["access_token"]
    setup = await auth_client.post(
        "/auth/two-factor/setup", headers=_headers(token), json={"password": user["password"]}
    )
    assert setup.status_code == 200, setup.text
    confirmed = await auth_client.post(
        "/auth/two-factor/confirm",
        headers=_headers(token),
        json={"code": tf.totp_at(setup.json()["secret"], tf.current_step())},
    )
    assert confirmed.status_code == 200, confirmed.text
    assert await _role(require_db, user["id"]) == "free"

    token = await _refresh(auth_client)

    assert await _role(require_db, user["id"]) == "admin"
    # The session that gave the first code is verified, so it reaches the
    # Admin API at once.
    assert (await _admin(auth_client, token)).status_code == 200


async def test_sign_in_raises_a_listed_account_that_has_an_authenticator(
    auth_client, require_db, listed
):
    user = await seed_test_user(require_db, email=listed)
    await _enroll(require_db, user["id"])

    signed_in = await _sign_in(auth_client, user)

    assert (signed_in["user"]["role"], signed_in["user"]["is_admin"]) == ("admin", True)
    assert await _role(require_db, user["id"]) == "admin"
    # A new session still owes a code before it acts as an administrator.
    owed = await _admin(auth_client, signed_in["access_token"])
    assert (owed.status_code, owed.json()["error_code"]) == (403, "TWO_FACTOR_REQUIRED")


async def test_an_authenticator_does_not_raise_a_listed_account_whose_address_is_unproven(
    auth_client, require_db, listed
):
    # Whoever signed up typed the address, and with verification off nothing
    # proved it: the role waits for its owner, whoever added the authenticator.
    user = await seed_test_user(require_db, email=listed, email_verified=False)
    await _enroll(require_db, user["id"])

    signed_in = await _sign_in(auth_client, user)

    assert (signed_in["user"]["role"], signed_in["user"]["is_admin"]) == ("free", False)
    await _refresh(auth_client)
    assert await _role(require_db, user["id"]) == "free"


async def test_switching_to_a_listed_account_without_an_authenticator_keeps_its_role(
    auth_client, require_db, listed
):
    listed_user = await seed_test_user(require_db, email=listed)
    other = await seed_test_user(require_db)
    await _sign_in(auth_client, listed_user)
    await _sign_in(auth_client, other)

    switched = await auth_client.post(
        "/auth/switch", json={"user_id": listed_user["id"]}, headers={"User-Agent": CHROME}
    )

    assert switched.status_code == 200, switched.text
    assert switched.json()["user"]["role"] == "free"
    assert await _role(require_db, listed_user["id"]) == "free"
    me = await auth_client.get("/user/me", headers=_headers(switched.json()["access_token"]))
    assert (me.json()["id"], me.json()["is_admin"]) == (listed_user["id"], False)
