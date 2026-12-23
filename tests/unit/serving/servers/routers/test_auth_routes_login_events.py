"""Tests verifying /login writes a login_events row at every outcome path."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from serving.auth.browser_sessions import SESSION_CHANGED
from serving.config import settings as settings_module
from serving.config.settings import get_settings
from serving.servers.deps import get_operational_store
from serving.servers.middleware.exception_handler import install_exception_handlers
from serving.servers.routers.auth_routes import router as auth_router
from serving.utils import login_rate_limit
from serving.utils.device_cookie import device_cookie_name
from serving.utils.password import hash_password
from tests.fixtures import browser_sessions


@pytest.fixture
def fake_op_store() -> MagicMock:
    op = MagicMock()
    op.get_user_by_email = AsyncMock(return_value=None)
    op.update_user_last_login = AsyncMock()
    op.update_user_fields = AsyncMock()
    op.create_session = AsyncMock(return_value=True)
    op.record_login_event = AsyncMock()
    browser_sessions.install(op)
    return op


@pytest.fixture
def app(fake_op_store, monkeypatch) -> FastAPI:
    app = FastAPI()
    app.include_router(auth_router)
    # Register domain-exception handlers so typed exceptions (e.g.
    # AccountSuspendedError) map to their HTTP responses instead of surfacing
    # as unhandled 500s.
    install_exception_handlers(app)
    app.dependency_overrides[get_operational_store] = lambda: fake_op_store

    # Patch rate-limit so it doesn't reject in tests by default.
    async def _allow(email, ip, *, device=None):
        return True, None

    monkeypatch.setattr(
        "serving.servers.routers.auth_routes.check_and_record_login",
        _allow,
    )
    monkeypatch.setenv("API_KEY_SECRET", "unit-test-secret")
    return app


async def _post_login(app, email="x@y.com", password="pw", client_ip="127.0.0.1"):
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False, client=(client_ip, 123)),
        base_url="http://test",
    ) as client:
        return await client.post(
            "/auth/login",
            json={"email": email, "password": password},
        )


@pytest.mark.asyncio
async def test_login_records_user_not_found(app, fake_op_store):
    fake_op_store.get_user_by_email.return_value = None
    resp = await _post_login(app, email="ghost@example.com")
    assert resp.status_code == 401
    fake_op_store.record_login_event.assert_awaited_once()
    kw = fake_op_store.record_login_event.await_args.kwargs
    assert kw["email"] == "ghost@example.com"
    assert kw["outcome"] == "failure"
    assert kw["failure_reason"] == "user_not_found"
    assert kw["user_id"] is None


@pytest.mark.asyncio
async def test_login_records_invalid_password(app, fake_op_store, monkeypatch):
    fake_op_store.get_user_by_email.return_value = {
        "id": "u1",
        "email": "a@b.com",
        "user_name": "A",
        "password_hash": "$2b$12$NOTUSED",
        "role": "free",
        "status": "active",
        "email_verified": True,
        "created_at": datetime(2025, 1, 1, tzinfo=UTC),
        "last_login_at": None,
    }
    monkeypatch.setattr(
        "serving.utils.password.verify_password",
        lambda a, b: False,
    )
    resp = await _post_login(app, email="a@b.com")
    assert resp.status_code == 401
    fake_op_store.record_login_event.assert_awaited_once()
    kw = fake_op_store.record_login_event.await_args.kwargs
    assert kw["failure_reason"] == "invalid_password"
    assert kw["user_id"] == "u1"


@pytest.mark.asyncio
async def test_an_overlong_password_is_refused_alike_for_every_name(app, fake_op_store):
    answers = []
    for account in (None, {"id": "u1", "password_hash": hash_password("Correct-pw-1")}):
        fake_op_store.get_user_by_email.return_value = account
        resp = await _post_login(app, email="a@b.com", password="a" * 4097)
        answers.append((resp.status_code, resp.json()))

    assert answers[0][0] == 401
    assert answers[0] == answers[1]
    assert fake_op_store.record_login_event.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "email_verified", "require_verification", "failure_reason"),
    [
        pytest.param("active", False, True, "email_unverified", id="email-unverified"),
        pytest.param(
            "pending_approval", True, False, "account_pending_approval", id="pending-approval"
        ),
        pytest.param("rejected", True, False, "account_rejected", id="rejected"),
    ],
)
async def test_login_records_a_refused_account(
    app, fake_op_store, monkeypatch, status, email_verified, require_verification, failure_reason
):
    fake_op_store.get_user_by_email.return_value = {
        "id": "u1",
        "email": "a@b.com",
        "user_name": "A",
        "password_hash": "$2b$12$NOTUSED",
        "role": "free",
        "status": status,
        "email_verified": email_verified,
        "created_at": datetime(2025, 1, 1, tzinfo=UTC),
        "last_login_at": None,
    }
    monkeypatch.setattr("serving.utils.password.verify_password", lambda a, b: True)
    monkeypatch.setattr(
        "serving.config.settings.settings.signup_require_email_verification",
        require_verification,
        raising=False,
    )
    resp = await _post_login(app, email="a@b.com")
    assert resp.status_code == 403
    kw = fake_op_store.record_login_event.await_args.kwargs
    assert kw["failure_reason"] == failure_reason


@pytest.mark.asyncio
async def test_login_suspended_takes_precedence_over_unverified(app, fake_op_store, monkeypatch):
    """A suspended account is reported as suspended, not "email not verified".

    Regression: login used to check email verification before account status, so
    a suspended user who was also unverified (``email_verified=False`` while
    verification is required) was rejected with "Email not verified" and shown
    the resend-verification flow instead of being told the account is suspended.
    """
    fake_op_store.get_user_by_email.return_value = {
        "id": "u1",
        "email": "a@b.com",
        "user_name": "A",
        "password_hash": "$2b$12$NOTUSED",
        "role": "free",
        "status": "suspended",
        "email_verified": False,
        "created_at": datetime(2025, 1, 1, tzinfo=UTC),
        "last_login_at": None,
    }
    monkeypatch.setattr("serving.utils.password.verify_password", lambda a, b: True)
    # Require verification: the pre-fix ordering would short-circuit into the
    # "email not verified" branch here before ever checking the status.
    monkeypatch.setattr(
        "serving.config.settings.settings.signup_require_email_verification",
        True,
        raising=False,
    )
    resp = await _post_login(app, email="a@b.com")
    assert resp.status_code == 403
    # The account-status branch must win over the email-verification branch, and
    # it returns the typed ACCOUNT_SUSPENDED code (not an EMAIL_NOT_VERIFIED /
    # unknown error) so the client can render a dedicated "suspended" message.
    data = resp.json()
    assert data["error_code"] == "ACCOUNT_SUSPENDED"
    assert data["status"] == "suspended"
    assert "not verified" not in resp.text.lower()
    kw = fake_op_store.record_login_event.await_args.kwargs
    assert kw["failure_reason"] == "account_inactive"


@pytest.mark.asyncio
async def test_login_suspended_returns_admin_message(app, fake_op_store, monkeypatch):
    """A suspended login surfaces the admin-authored suspension_message.

    When set, the ACCOUNT_SUSPENDED 403 carries the admin's message so the login
    page can show it in place of the generic text; when unset it is null.
    """
    base_row = {
        "id": "u1",
        "email": "a@b.com",
        "user_name": "A",
        "password_hash": "$2b$12$NOTUSED",
        "role": "free",
        "status": "suspended",
        "email_verified": True,
        "created_at": datetime(2025, 1, 1, tzinfo=UTC),
        "last_login_at": None,
    }
    monkeypatch.setattr("serving.utils.password.verify_password", lambda a, b: True)
    monkeypatch.setattr(
        "serving.config.settings.settings.signup_require_email_verification",
        False,
        raising=False,
    )

    # With a message set, it is echoed back verbatim.
    fake_op_store.get_user_by_email.return_value = {
        **base_row,
        "suspension_message": "Contact support@example.com to appeal.",
    }
    resp = await _post_login(app, email="a@b.com")
    assert resp.status_code == 403
    data = resp.json()
    assert data["error_code"] == "ACCOUNT_SUSPENDED"
    assert data["suspension_message"] == "Contact support@example.com to appeal."

    # With no message, the field is present and null (generic client fallback).
    fake_op_store.get_user_by_email.return_value = dict(base_row)
    resp = await _post_login(app, email="a@b.com")
    assert resp.status_code == 403
    assert resp.json()["suspension_message"] is None


@pytest.mark.asyncio
async def test_login_records_rate_limited(app, fake_op_store, monkeypatch):
    async def _deny(email, ip, *, device=None):
        return False, "ip"

    monkeypatch.setattr(
        "serving.servers.routers.auth_routes.check_and_record_login",
        _deny,
    )
    resp = await _post_login(app, email="x@y.com")
    assert resp.status_code == 429
    fake_op_store.record_login_event.assert_awaited_once()
    kw = fake_op_store.record_login_event.await_args.kwargs
    assert kw["failure_reason"] == "rate_limited"
    assert kw["user_id"] is None


@pytest.mark.asyncio
async def test_a_source_that_keeps_trying_is_recorded_once_a_minute(
    app, fake_op_store, monkeypatch
):
    """Every refusal used to be a database write: one row now stands for a minute's."""

    async def _deny(email, ip, *, device=None):
        return False, "ip"

    monkeypatch.setattr(
        "serving.servers.routers.auth_routes.check_and_record_login",
        _deny,
    )
    for n in range(30):
        assert (await _post_login(app, email=f"x{n}@y.com")).status_code == 429

    fake_op_store.record_login_event.assert_awaited_once()
    fake_op_store.get_user_by_email.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "retry_after", "wait"),
    [
        ("ip", "3600", "an hour"),
        ("email", "900", "15 minutes"),
        ("account", "900", "15 minutes"),
        ("device", "900", "15 minutes"),
    ],
)
async def test_login_rate_limited_retry_after_is_the_tripped_window(
    app, fake_op_store, monkeypatch, reason, retry_after, wait
):
    async def _deny(email, ip, *, device=None):
        return False, reason

    monkeypatch.setattr(
        "serving.servers.routers.auth_routes.check_and_record_login",
        _deny,
    )
    resp = await _post_login(app, email="x@y.com")
    assert resp.status_code == 429
    assert resp.headers["Retry-After"] == retry_after
    # The person refused is told how long to wait, not just "later".
    assert resp.json()["detail"] == f"Too many login attempts. Try again in {wait}."
    assert fake_op_store.record_login_event.await_args.kwargs["failure_reason"] == "rate_limited"
    fake_op_store.get_user_by_email.assert_not_awaited()


@pytest.mark.asyncio
async def test_guessing_from_one_address_leaves_the_owner_able_to_sign_in(
    app, fake_op_store, monkeypatch
):
    """With the real limiter, an account's attempts run out only at the guessing address."""
    monkeypatch.setattr(
        "serving.servers.routers.auth_routes.check_and_record_login",
        login_rate_limit.check_and_record_login,
    )
    monkeypatch.setattr("serving.config.settings.settings.login_rate_limit_per_15min", 5)
    fake_op_store.get_user_by_email.return_value = {
        "id": "u1",
        "email": "a@b.com",
        "user_name": "A",
        "password_hash": "$2b$12$NOTUSED",
        "role": "free",
        "status": "active",
        "email_verified": True,
        "created_at": datetime(2025, 1, 1, tzinfo=UTC),
        "last_login_at": None,
    }
    monkeypatch.setattr(
        "serving.utils.password.verify_password",
        lambda plain, _hash: plain == "right",
    )
    monkeypatch.setattr(
        "serving.config.settings.settings.signup_require_email_verification",
        False,
        raising=False,
    )

    guesses = [
        await _post_login(app, email="a@b.com", password="guess", client_ip="1.2.3.4")
        for _ in range(6)
    ]
    assert [resp.status_code for resp in guesses] == [401] * 5 + [429]
    assert guesses[-1].headers["Retry-After"] == "900"
    # Failures leave the browser unrecognized: only a sign-in earns a device cookie.
    device = f"{device_cookie_name()}="
    assert not any(
        header.startswith(device)
        for resp in guesses
        for header in resp.headers.get_list("set-cookie")
    )

    resp = await _post_login(app, email="a@b.com", password="right", client_ip="5.6.7.8")
    assert resp.status_code == 200
    assert any(header.startswith(device) for header in resp.headers.get_list("set-cookie"))


@pytest.mark.asyncio
async def test_login_records_success(app, fake_op_store, monkeypatch):
    fake_op_store.get_user_by_email.return_value = {
        "id": "u1",
        "email": "a@b.com",
        "user_name": "A",
        "password_hash": "$2b$12$NOTUSED",
        "role": "free",
        "status": "active",
        "email_verified": True,
        "created_at": datetime(2025, 1, 1, tzinfo=UTC),
        "last_login_at": None,
    }
    monkeypatch.setattr("serving.utils.password.verify_password", lambda a, b: True)
    monkeypatch.setattr(
        "serving.config.settings.settings.signup_require_email_verification",
        False,
        raising=False,
    )
    resp = await _post_login(app, email="a@b.com")
    assert resp.status_code == 200
    fake_op_store.record_login_event.assert_awaited_once()
    kw = fake_op_store.record_login_event.await_args.kwargs
    assert kw["outcome"] == "success"
    assert kw["failure_reason"] is None
    assert kw["user_id"] == "u1"
    # The session is stored only while the account still has the password checked.
    assert fake_op_store.create_session.await_args.kwargs["password_hash"] == "$2b$12$NOTUSED"


@pytest.mark.asyncio
async def test_a_password_replaced_before_the_session_is_stored_signs_nobody_in(
    app, fake_op_store, monkeypatch
):
    """A reset or change that commits after the password check leaves this sign-in refused.

    The store finds the account's password no longer the one checked and stores
    no session (``create_session`` returns False): the sign-in is answered, and
    recorded, as a wrong password, and the browser is given nothing.
    """
    fake_op_store.get_user_by_email.return_value = {
        "id": "u1",
        "email": "a@b.com",
        "user_name": "A",
        "password_hash": "$argon2id$checked",
        "role": "free",
        "status": "active",
        "email_verified": True,
        "created_at": datetime(2025, 1, 1, tzinfo=UTC),
        "last_login_at": None,
    }
    monkeypatch.setattr("serving.utils.password.verify_password", lambda a, b: True)
    monkeypatch.setattr(
        "serving.config.settings.settings.signup_require_email_verification",
        False,
        raising=False,
    )
    fake_op_store.create_session.return_value = False

    resp = await _post_login(app, email="a@b.com")

    assert resp.status_code == 401
    assert resp.json()["detail"] == "Invalid email or password"
    assert resp.headers.get_list("set-cookie") == []
    assert fake_op_store.create_session.await_args.kwargs["password_hash"] == "$argon2id$checked"
    fake_op_store.record_login_event.assert_awaited_once()
    kw = fake_op_store.record_login_event.await_args.kwargs
    assert (kw["outcome"], kw["failure_reason"], kw["user_id"]) == (
        "failure",
        "invalid_password",
        "u1",
    )
    fake_op_store.update_user_last_login.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [True, False], ids=["signed-in", "password-replaced"])
async def test_a_listed_account_is_raised_only_while_it_has_the_password_checked(
    app, fake_op_store, monkeypatch, stored
):
    """``ADMIN_EMAILS`` raises the account by a write that requires the hash checked.

    As storing the session does: a reset or change that commits after the
    check and before the write leaves the account as it was (the write
    declines) and the sign-in refused, recorded as a wrong password.
    """
    account = {
        "id": "u1",
        "email": "a@b.com",
        "user_name": "A",
        "password_hash": "$argon2id$checked",
        "role": "free",
        "status": "active",
        "email_verified": True,
        "created_at": datetime(2025, 1, 1, tzinfo=UTC),
        "last_login_at": None,
    }
    fake_op_store.get_user_by_email.return_value = account
    fake_op_store.promote_listed_account = AsyncMock(return_value=stored)
    fake_op_store.get_user_by_id = AsyncMock(return_value=account)
    fake_op_store.create_session.return_value = stored
    monkeypatch.setattr("serving.utils.password.verify_password", lambda a, b: True)
    for settings in {id(s): s for s in (get_settings(), settings_module.settings)}.values():
        monkeypatch.setattr(settings, "signup_require_email_verification", False)
        monkeypatch.setattr(settings, "admin_emails", "A@B.com")
        monkeypatch.setattr(settings, "admin_two_factor_required", False)

    resp = await _post_login(app, email="a@b.com")

    fake_op_store.promote_listed_account.assert_awaited_once_with(
        "u1",
        email="a@b.com",
        require_authenticator=False,
        trigger="sign_in",
        password_hash="$argon2id$checked",
    )
    kw = fake_op_store.record_login_event.await_args.kwargs
    if stored:
        assert resp.status_code == 200, resp.text
        assert resp.json()["user"]["role"] == "admin"
        assert (kw["outcome"], kw["failure_reason"]) == ("success", None)
    else:
        assert resp.status_code == 401, resp.text
        assert (kw["outcome"], kw["failure_reason"]) == ("failure", "invalid_password")


@pytest.mark.asyncio
async def test_a_sign_in_refused_because_the_cookie_changed_is_recorded_as_refused(
    app, fake_op_store, monkeypatch
):
    """Another request rotated the browser's cookie after this one read it.

    The account was added nowhere (``complete_sign_in`` answers 401), so the
    sign-in is recorded as a failure that names the cause, and the account's
    last sign-in is not stamped.
    """
    fake_op_store.get_user_by_email.return_value = {
        "id": "u1",
        "email": "a@b.com",
        "user_name": "A",
        "password_hash": "$argon2id$checked",
        "role": "free",
        "status": "active",
        "email_verified": True,
        "created_at": datetime(2025, 1, 1, tzinfo=UTC),
        "last_login_at": None,
    }
    monkeypatch.setattr("serving.utils.password.verify_password", lambda a, b: True)
    monkeypatch.setattr(
        "serving.config.settings.settings.signup_require_email_verification",
        False,
        raising=False,
    )

    async def rotated_meanwhile(*args, **kwargs):
        raise HTTPException(status_code=401, detail=SESSION_CHANGED)

    monkeypatch.setattr("serving.servers.routers.auth_routes.complete_sign_in", rotated_meanwhile)

    resp = await _post_login(app, email="a@b.com")

    assert resp.status_code == 401
    assert resp.json()["detail"] == SESSION_CHANGED
    fake_op_store.record_login_event.assert_awaited_once()
    kw = fake_op_store.record_login_event.await_args.kwargs
    assert (kw["outcome"], kw["failure_reason"], kw["user_id"]) == (
        "failure",
        "browser_session_changed",
        "u1",
    )
    fake_op_store.update_user_last_login.assert_not_awaited()


@pytest.mark.asyncio
async def test_login_succeeds_when_audit_write_fails(app, fake_op_store, monkeypatch):
    """If record_login_event raises, login still returns the right status."""
    fake_op_store.record_login_event = AsyncMock(side_effect=RuntimeError("db down"))
    fake_op_store.get_user_by_email.return_value = None
    resp = await _post_login(app, email="ghost@example.com")
    assert resp.status_code == 401  # not 500


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "account",
    [
        pytest.param(None, id="no-such-account"),
        pytest.param(
            {
                "id": "u-phone",
                "email": None,
                "phone": "+12025550123",
                "phone_verified": True,
                "user_name": "P",
                "password_hash": None,
                "role": "free",
                "status": "active",
                "email_verified": False,
                "created_at": datetime(2025, 1, 1, tzinfo=UTC),
                "last_login_at": None,
            },
            id="account-without-password",
        ),
        pytest.param(
            {
                "id": "u1",
                "email": "a@b.com",
                "user_name": "A",
                "password_hash": "$argon2id$stored",
                "role": "free",
                "status": "active",
                "email_verified": True,
                "created_at": datetime(2025, 1, 1, tzinfo=UTC),
                "last_login_at": None,
            },
            id="wrong-password",
        ),
    ],
)
async def test_every_refused_password_costs_one_verification(
    app, fake_op_store, monkeypatch, account
):
    """An unknown name is answered after the same Argon2id work as a wrong password.

    Returning before the hash ran, as an unknown name did, made the response
    faster exactly when no account existed: a timing oracle for who has one.
    """
    verified: list[tuple[str, str]] = []

    def spy(plain: str, hashed: str) -> bool:
        verified.append((plain, hashed))
        return False

    monkeypatch.setattr("serving.utils.password.verify_password", spy)
    fake_op_store.get_user_by_email.return_value = account

    resp = await _post_login(app, email="a@b.com", password="guess")

    assert resp.status_code == 401
    assert resp.json()["detail"] == "Invalid email or password"
    assert len(verified) == 1
    assert verified[0][0] == "guess"
    assert verified[0][1].startswith("$argon2id$")
