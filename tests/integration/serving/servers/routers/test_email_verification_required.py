"""Test that email verification is required for login.

This test ensures that users with unverified emails cannot login,
fixing the security vulnerability where unverified users could access the system.

Run with: make test-db
"""

import os

import pytest
import pytest_asyncio

pytestmark = pytest.mark.dbtest


@pytest_asyncio.fixture
async def email_verification_flag(auth_app, require_db):
    """Temporarily set the persisted email-verification runtime setting."""

    runtime_settings = auth_app.state.services.runtime_settings
    setting_key = "signup_require_email_verification"
    previous_setting = await require_db.get_setting(setting_key)

    async def _setter(enabled: bool) -> None:
        await require_db.set_setting(setting_key, str(enabled), "bool", "email-verification-test")
        runtime_settings.invalidate_key(setting_key)

    try:
        yield _setter
    finally:
        if previous_setting is None:
            await require_db.delete_setting(setting_key)
        else:
            await require_db.set_setting(
                setting_key,
                previous_setting["value"],
                previous_setting["value_type"],
                previous_setting["updated_by"],
            )
        runtime_settings.invalidate_key(setting_key)


async def set_email_verified(op_store, user_id: str, verified: bool) -> None:
    """Set user's email_verified flag via the operational store.

    Args:
      op_store: Operational store (from require_db fixture).
      user_id: Target user ID.
      verified: Desired verification state.
    """
    await op_store.update_user_fields(user_id, email_verified=verified)


@pytest.mark.asyncio
async def test_auth_client_fixture_can_signup_and_login(auth_client):
    signup_data = {
        "email": f"fixture-login-{os.urandom(4).hex()}@signuptest.dev",
        "password": "SecurePass123!",
        "user_name": "Fixture Login",
        "accepted_tos": True,
    }

    signup_response = await auth_client.post("/auth/signup", json=signup_data)
    assert signup_response.status_code == 201

    login_response = await auth_client.post(
        "/auth/login",
        json={"email": signup_data["email"], "password": signup_data["password"]},
    )
    assert login_response.status_code == 200
    assert "access_token" in login_response.json()


async def test_unverified_user_cannot_login(auth_client, require_db, email_verification_flag):
    """Test that users with unverified emails cannot login.

    This test verifies the security fix that prevents unverified users
    from logging in when SIGNUP_REQUIRE_EMAIL_VERIFICATION is enabled.
    """
    # Enable email verification for this test
    await email_verification_flag(True)

    # Sign up a new user
    signup_data = {
        "email": f"unverified_{os.urandom(4).hex()}@signuptest.dev",
        "password": "SecurePass123!",
        "user_name": "Unverified User",
        "accepted_tos": True,
    }

    response = await auth_client.post("/auth/signup", json=signup_data)
    assert response.status_code == 201

    # Try to login without verifying email
    login_data = {
        "email": signup_data["email"],
        "password": signup_data["password"],
    }

    response = await auth_client.post("/auth/login", json=login_data)
    assert response.status_code == 403
    assert "Email not verified" in response.text


async def test_verified_user_can_login(auth_client, require_db, email_verification_flag):
    """Test that users with verified emails can login.

    This test ensures that the email verification check doesn't break
    normal login flow for verified users.
    """
    # Enable email verification for this test
    await email_verification_flag(True)

    # Sign up a new user
    signup_data = {
        "email": f"verified_{os.urandom(4).hex()}@signuptest.dev",
        "password": "SecurePass123!",
        "user_name": "Verified User",
        "accepted_tos": True,
    }

    response = await auth_client.post("/auth/signup", json=signup_data)
    assert response.status_code == 201
    user_id = response.json()["user_id"]

    # Manually verify the user's email (simulating email verification)
    await set_email_verified(require_db, user_id, True)

    # Try to login after verifying email
    login_data = {
        "email": signup_data["email"],
        "password": signup_data["password"],
    }

    response = await auth_client.post("/auth/login", json=login_data)
    assert response.status_code == 200
    assert "access_token" in response.json()


async def test_unverified_user_cannot_refresh_token(
    auth_client, require_db, email_verification_flag
):
    """Test that unverified users cannot refresh their tokens.

    This test ensures that if a user's email becomes unverified
    (e.g., after changing email), they cannot refresh their tokens.
    """
    # Enable email verification for this test
    await email_verification_flag(True)

    # Sign up a new user
    signup_data = {
        "email": f"unverified2_{os.urandom(4).hex()}@signuptest.dev",
        "password": "SecurePass123!",
        "user_name": "Unverified User 2",
        "accepted_tos": True,
    }

    response = await auth_client.post("/auth/signup", json=signup_data)
    assert response.status_code == 201
    user_id = response.json()["user_id"]

    # Manually verify email to allow initial login
    await set_email_verified(require_db, user_id, True)

    # Login to get tokens
    login_data = {
        "email": signup_data["email"],
        "password": signup_data["password"],
    }

    response = await auth_client.post("/auth/login", json=login_data)
    assert response.status_code == 200

    # Now unverify the email (simulating email change without verification)
    await set_email_verified(require_db, user_id, False)

    # Try to refresh token with unverified email
    response = await auth_client.post("/auth/refresh")
    assert response.status_code == 403
    assert "Email not verified" in response.text


async def test_email_verification_can_be_disabled(auth_client, require_db, email_verification_flag):
    """Test that email verification requirement can be disabled via env var.

    This test ensures backward compatibility - when email verification
    is disabled, users can login without verifying their email.
    """
    # Disable email verification for this test
    await email_verification_flag(False)

    # Sign up a new user
    signup_data = {
        "email": f"noverify_{os.urandom(4).hex()}@signuptest.dev",
        "password": "SecurePass123!",
        "user_name": "No Verify User",
        "accepted_tos": True,
    }

    response = await auth_client.post("/auth/signup", json=signup_data)
    assert response.status_code == 201

    # Try to login without verifying email (should work when verification is disabled)
    login_data = {
        "email": signup_data["email"],
        "password": signup_data["password"],
    }

    response = await auth_client.post("/auth/login", json=login_data)
    assert response.status_code == 200
    assert "access_token" in response.json()
    # It signs in at once, but its address stays unproven until the link is followed.
    assert response.json()["user"]["email_verified"] is False


@pytest.mark.parametrize(
    "required",
    [
        pytest.param(False, id="verification-off"),
        pytest.param(True, id="verification-required"),
    ],
)
async def test_a_new_user_is_stored_unverified_whatever_the_setting(
    auth_client, require_db, email_verification_flag, required
):
    """A new address stays unproven until its owner follows the link.

    Whoever signs up types the address. Marking it verified would hand what
    trusts a proven address (``ADMIN_EMAILS``, application keys, identity
    tokens, account notices) to an address nobody proved.
    """
    await email_verification_flag(required)

    signup_data = {
        "email": f"verifyflag_{os.urandom(4).hex()}@signuptest.dev",
        "password": "SecurePass123!",
        "user_name": "Verify Flag User",
        "accepted_tos": True,
    }

    response = await auth_client.post("/auth/signup", json=signup_data)
    assert response.status_code == 201

    user_row = await require_db.get_user_by_email(signup_data["email"])
    assert user_row is not None
    assert user_row["email_verified"] is False


async def test_turning_verification_on_asks_an_earlier_account_for_its_link(
    auth_client, require_db, email_verification_flag, monkeypatch
):
    """An account made while verification was off proves its address the usual way."""
    from unittest.mock import MagicMock

    from serving.servers.routers import auth_routes

    sent = MagicMock(return_value=True)
    monkeypatch.setattr(auth_routes, "is_email_enabled", lambda: True)
    monkeypatch.setattr("serving.utils.email.send_email", sent)
    await email_verification_flag(False)
    credentials = {
        "email": f"earlier_{os.urandom(4).hex()}@signuptest.dev",
        "password": "SecurePass123!",
    }
    response = await auth_client.post(
        "/auth/signup",
        json={**credentials, "user_name": "Earlier User", "accepted_tos": True},
    )
    assert response.status_code == 201

    await email_verification_flag(True)
    refused = await auth_client.post("/auth/login", json=credentials)
    assert refused.status_code == 403
    assert "Email not verified" in refused.text

    resent = await auth_client.post(
        "/auth/resend-verification", json={"email": credentials["email"]}
    )
    assert resent.status_code == 200
    [text] = [c.args[3] for c in sent.call_args_list if c.args[0] == credentials["email"]]
    token = text.split("/verify-email?token=", 1)[1].split()[0]
    opened = await auth_client.get("/auth/verify-email", params={"token": token})
    assert opened.status_code == 200, opened.text

    signed_in = await auth_client.post("/auth/login", json=credentials)
    assert signed_in.status_code == 200, signed_in.text


async def test_unverified_user_cannot_access_protected_endpoint(
    auth_client, require_db, email_verification_flag
):
    """Test that unverified users cannot call protected user endpoints."""
    await email_verification_flag(True)

    signup_data = {
        "email": f"protected_{os.urandom(4).hex()}@signuptest.dev",
        "password": "SecurePass123!",
        "user_name": "Protected User",
        "accepted_tos": True,
    }
    response = await auth_client.post("/auth/signup", json=signup_data)
    assert response.status_code == 201
    user_id = response.json()["user_id"]

    await set_email_verified(require_db, user_id, True)

    login_data = {
        "email": signup_data["email"],
        "password": signup_data["password"],
    }
    response = await auth_client.post("/auth/login", json=login_data)
    assert response.status_code == 200
    access_token = response.json()["access_token"]

    await set_email_verified(require_db, user_id, False)

    response = await auth_client.get(
        "/user/me",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    assert response.status_code == 403
    assert "Email not verified" in response.text
