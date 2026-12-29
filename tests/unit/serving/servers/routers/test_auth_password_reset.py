"""Tests for password reset functionality."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

from serving.auth.mail_links import hash_link_token, hash_opening_token
from serving.storage.base import ResetRedemption
from serving.utils import password as password_utils


@pytest.mark.asyncio
async def test_forgot_password_nonexistent_email(test_app, test_client, mock_operational_store):
    """Test password reset for non-existent email (should still return success)."""
    mock_operational_store.get_user_by_email.return_value = None

    response = await test_client.post(
        "/auth/forgot-password", json={"email": "nonexistent@example.com"}
    )

    # Should still return success to prevent email enumeration
    assert response.status_code == 200
    data = response.json()
    assert "password reset link has been sent" in data["message"].lower()


def _live_link() -> dict:
    return {
        "user_id": "user123",
        "expires_at": datetime.now(UTC) + timedelta(hours=1),
        "used_at": None,
    }


@pytest.mark.asyncio
async def test_reset_password_spends_the_link_in_one_redemption(
    test_app, test_client, mock_operational_store
):
    """The new password, the retired links and the ended sessions are one store call.

    Separate writes could be interleaved by a second request with the same
    link, or with another link of the account; the redemption is atomic.
    """
    mock_operational_store.get_reset_token.return_value = _live_link()
    mock_operational_store.redeem_reset_token.return_value = ResetRedemption("reset", "user123")

    response = await test_client.post(
        "/auth/reset-password", json={"token": "valid_token_123", "new_password": "NewPassword123"}
    )

    assert response.status_code == 200
    mock_operational_store.redeem_reset_token.assert_awaited_once()
    call = mock_operational_store.redeem_reset_token.await_args
    assert call.args == (hash_link_token("valid_token_123"),)
    assert password_utils.verify_password("NewPassword123", call.kwargs["password_hash"])
    mock_operational_store.update_user_fields.assert_not_awaited()
    mock_operational_store.delete_user_reset_tokens.assert_not_awaited()
    mock_operational_store.delete_user_sessions.assert_not_awaited()


@pytest.mark.asyncio
async def test_reset_password_looks_the_link_up_by_the_hash_of_its_token(
    test_app, test_client, mock_operational_store
):
    """The store holds hashes: the token a link presents is hashed before every lookup."""
    mock_operational_store.get_reset_token.return_value = _live_link()
    mock_operational_store.redeem_reset_token.return_value = ResetRedemption("reset", "user123")

    response = await test_client.post(
        "/auth/reset-password", json={"token": "emailed-token", "new_password": "NewPassword123"}
    )

    assert response.status_code == 200
    mock_operational_store.get_reset_token.assert_awaited_once_with(
        hash_link_token("emailed-token")
    )
    assert mock_operational_store.redeem_reset_token.await_args.args == (
        hash_link_token("emailed-token"),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "detail"),
    [
        ("invalid", "invalid or expired reset token."),
        ("used", "this reset link has already been used."),
        ("expired", "reset link has expired. please request a new one."),
    ],
)
async def test_reset_password_refused_where_the_link_is_spent(
    test_app, test_client, mock_operational_store, outcome, detail
):
    """A link that passed the first check but is refused when spent is a 400, not a reset.

    Another request may have spent it, or a sibling link, in the meantime.
    """
    mock_operational_store.get_reset_token.return_value = _live_link()
    mock_operational_store.redeem_reset_token.return_value = ResetRedemption(outcome)

    response = await test_client.post(
        "/auth/reset-password", json={"token": "valid_token_123", "new_password": "NewPassword123"}
    )

    assert response.status_code == 400
    assert response.json()["detail"].lower() == detail


@pytest.mark.asyncio
async def test_reset_password_invalid_token(test_app, test_client, mock_operational_store):
    """Test password reset with invalid token."""
    mock_operational_store.get_reset_token.return_value = None

    response = await test_client.post(
        "/auth/reset-password", json={"token": "invalid_token", "new_password": "NewPassword123"}
    )

    assert response.status_code == 400
    assert "invalid" in response.json()["detail"].lower()
    mock_operational_store.redeem_reset_token.assert_not_awaited()


@pytest.mark.asyncio
async def test_reset_password_expired_token(test_app, test_client, mock_operational_store):
    """Test password reset with expired token."""
    mock_operational_store.get_reset_token.return_value = {
        "user_id": "user123",
        "expires_at": datetime.now(UTC) - timedelta(hours=1),  # Expired
        "used_at": None,
    }

    response = await test_client.post(
        "/auth/reset-password", json={"token": "expired_token", "new_password": "NewPassword123"}
    )

    assert response.status_code == 400
    assert "expired" in response.json()["detail"].lower()
    mock_operational_store.redeem_reset_token.assert_not_awaited()


@pytest.mark.asyncio
async def test_reset_password_already_used_token(test_app, test_client, mock_operational_store):
    """Test password reset with already used token."""
    mock_operational_store.get_reset_token.return_value = {
        "user_id": "user123",
        "expires_at": datetime.now(UTC) + timedelta(hours=1),
        "used_at": datetime.now(UTC) - timedelta(minutes=10),  # Already used
    }

    response = await test_client.post(
        "/auth/reset-password", json={"token": "used_token", "new_password": "NewPassword123"}
    )

    assert response.status_code == 400
    assert "already been used" in response.json()["detail"].lower()
    mock_operational_store.redeem_reset_token.assert_not_awaited()


@pytest.mark.asyncio
async def test_reset_password_weak_password(test_app, test_client, mock_operational_store):
    """Test password reset with weak password."""
    # The password validation happens before token lookup in reset_password
    response = await test_client.post(
        "/auth/reset-password",
        json={
            "token": "valid_token",
            "new_password": "weak",  # Too short, no uppercase, no numbers
        },
    )

    assert response.status_code == 400
    assert "password" in response.json()["detail"].lower()


@pytest.mark.asyncio
async def test_resend_verification_success(test_app, test_client, mock_operational_store):
    """Test successful resend of verification email."""
    with (
        patch("serving.utils.email.is_email_enabled", return_value=True),
        patch("serving.utils.email.send_verification_email", return_value=True),
    ):
        mock_operational_store.get_user_by_email.return_value = {
            "id": "user123",
            "email": "test@example.com",
            "email_verified": False,
        }
        mock_operational_store.create_verification_token.return_value = None

        response = await test_client.post(
            "/auth/resend-verification", json={"email": "test@example.com"}
        )

    assert response.status_code == 200
    data = response.json()
    assert "verification email has been sent" in data["message"].lower()


@pytest.mark.asyncio
async def test_resend_verification_already_verified(test_app, test_client, mock_operational_store):
    """Test resend verification for already verified email."""
    mock_operational_store.get_user_by_email.return_value = {
        "id": "user123",
        "email": "test@example.com",
        "email_verified": True,  # Already verified
    }

    response = await test_client.post(
        "/auth/resend-verification", json={"email": "test@example.com"}
    )

    assert response.status_code == 200
    assert "verification email has been sent" in response.json()["message"].lower()


@pytest.mark.asyncio
async def test_resend_verification_user_not_found(test_app, test_client, mock_operational_store):
    """Test resend verification for non-existent user."""
    mock_operational_store.get_user_by_email.return_value = None

    response = await test_client.post(
        "/auth/resend-verification", json={"email": "nonexistent@example.com"}
    )

    assert response.status_code == 200
    assert "verification email has been sent" in response.json()["message"].lower()


# -- mail floods (#16) ---------------------------------------------------------

_LIMITED = {"detail": "Too many requests. Please try again later."}


def _account(**overrides):
    return {"id": "user123", "email": "test@example.com", "email_verified": False, **overrides}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "kind"),
    [("/auth/forgot-password", "reset"), ("/auth/resend-verification", "verification")],
)
async def test_mail_routes_refuse_an_address_alike_whether_or_not_it_has_an_account(
    test_app, test_client, mock_operational_store, path, kind
):
    """Three an hour per address, then the same 429 for a held and a free one."""
    answers = {}
    for email, account in (
        ("held@example.com", _account(email="held@example.com")),
        ("free@example.com", None),
    ):
        mock_operational_store.get_user_by_email.return_value = account
        for _ in range(3):
            response = await test_client.post(path, json={"email": email})
            assert response.status_code == 200
        lookups = mock_operational_store.get_user_by_email.await_count
        refused = await test_client.post(path, json={"email": email.upper()})
        answers[email] = (refused.status_code, refused.json(), refused.headers["Retry-After"])
        # Refused before the account is looked up.
        assert mock_operational_store.get_user_by_email.await_count == lookups

    assert answers["held@example.com"] == answers["free@example.com"] == (429, _LIMITED, "3600")


def _client_at(app, address: str) -> AsyncClient:
    transport = ASGITransport(app=app, client=(address, 123))
    return AsyncClient(transport=transport, base_url="http://test")


@pytest.mark.asyncio
async def test_mail_routes_share_a_window_per_client(test_app, mock_operational_store):
    mock_operational_store.get_user_by_email.return_value = None
    async with _client_at(test_app, "5.6.7.8") as client:
        for n in range(10):
            path = "/auth/forgot-password" if n % 2 else "/auth/resend-verification"
            response = await client.post(path, json={"email": f"user{n}@example.com"})
            assert response.status_code == 200

        refused = await client.post("/auth/forgot-password", json={"email": "new@example.com"})

    assert (refused.status_code, refused.json()) == (429, _LIMITED)


@pytest.mark.asyncio
async def test_clients_the_backend_cannot_tell_apart_do_not_share_one_window(
    test_app, test_client, mock_operational_store
):
    """Loopback is unresolved, as is every browser behind an untrusted proxy.

    One window for all of them was a cap on the deployment: ten requests an
    hour from anyone stopped every password reset.
    """
    mock_operational_store.get_user_by_email.return_value = None
    for n in range(30):
        response = await test_client.post("/auth/forgot-password", json={"email": f"x{n}@e.com"})
        assert response.status_code == 200

    owner = await test_client.post("/auth/forgot-password", json={"email": "owner@example.com"})
    assert owner.status_code == 200


# -- links stored by the hash of their token ------------------------------------


def _capture_reset_mail(monkeypatch) -> list[tuple[str, str]]:
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr("serving.servers.routers.auth_routes.is_email_enabled", lambda: True)
    monkeypatch.setattr(
        "serving.utils.email.send_password_reset_email",
        lambda email, token: sent.append((email, token)),
    )
    return sent


def _capture_verification_mail(monkeypatch) -> list[tuple[str, str]]:
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr("serving.servers.routers.auth_routes.is_email_enabled", lambda: True)
    monkeypatch.setattr(
        "serving.servers.routers.auth_routes.send_verification_email",
        lambda email, token: sent.append((email, token)),
    )
    return sent


@pytest.mark.asyncio
async def test_forgot_password_stores_only_the_hash_of_the_link_it_mails(
    test_app, test_client, mock_operational_store, monkeypatch
):
    """A read of ``password_reset_tokens`` must not yield the token the link carries."""
    sent = _capture_reset_mail(monkeypatch)
    mock_operational_store.get_user_by_email.return_value = _account()

    response = await test_client.post("/auth/forgot-password", json={"email": "test@example.com"})

    assert response.status_code == 200
    [(email, token)] = sent
    assert email == "test@example.com"
    created = mock_operational_store.create_reset_token.await_args.kwargs
    assert created.keys() == {"token_hash", "user_id", "expires_at"}
    assert created["token_hash"] == hash_link_token(token) != token
    assert created["user_id"] == "user123"
    assert created["expires_at"] - datetime.now(UTC) > timedelta(minutes=59)


@pytest.mark.asyncio
async def test_forgot_password_mints_a_link_per_request_and_retires_none(
    test_app, test_client, mock_operational_store, monkeypatch
):
    """Only a hash is kept, so no link can be mailed twice: each request mints its own.

    The links mailed before stay good, so someone asking for another person's
    reset only sends that person working links; the mail limiter bounds how
    many.
    """
    sent = _capture_reset_mail(monkeypatch)
    mock_operational_store.get_user_by_email.return_value = _account()

    for _ in range(2):
        response = await test_client.post(
            "/auth/forgot-password", json={"email": "test@example.com"}
        )
        assert response.status_code == 200

    first, second = (token for _email, token in sent)
    assert first != second
    assert [
        call.kwargs["token_hash"]
        for call in mock_operational_store.create_reset_token.await_args_list
    ] == [hash_link_token(first), hash_link_token(second)]
    mock_operational_store.delete_user_reset_tokens.assert_not_awaited()


@pytest.mark.asyncio
async def test_resend_verification_mints_a_link_per_request_and_stores_only_its_hash(
    test_app, test_client, mock_operational_store, monkeypatch
):
    sent = _capture_verification_mail(monkeypatch)
    mock_operational_store.get_user_by_email.return_value = _account()

    for _ in range(2):
        response = await test_client.post(
            "/auth/resend-verification", json={"email": "test@example.com"}
        )
        assert response.status_code == 200

    first, second = (token for _email, token in sent)
    assert first != second
    created = [
        call.kwargs for call in mock_operational_store.create_verification_token.await_args_list
    ]
    assert [kwargs["token_hash"] for kwargs in created] == [
        hash_link_token(first),
        hash_link_token(second),
    ]
    assert all(kwargs.keys() == {"token_hash", "user_id", "expires_at"} for kwargs in created)
    assert created[-1]["expires_at"] - datetime.now(UTC) > timedelta(hours=23)
    mock_operational_store.delete_user_verification_tokens.assert_not_awaited()


MADE_ACCOUNT = {"id": "user123", "email": None, "login_name": "app-1", "status": "active"}


async def _open(test_client, **overrides):
    body = {"token": "one-time", "password": "NewPassword123", "accepted_tos": True, **overrides}
    return await test_client.post("/auth/open-account", json=body)


@pytest.mark.asyncio
async def test_an_account_an_application_made_gets_its_first_password(
    test_app, test_client, mock_operational_store
):
    mock_operational_store.get_reset_token.return_value = _live_link()
    mock_operational_store.get_user_by_id.return_value = MADE_ACCOUNT
    mock_operational_store.redeem_reset_token.return_value = ResetRedemption("reset", "user123")

    response = await _open(test_client)

    assert response.status_code == 200
    assert response.json() == {"login_name": "app-1"}
    call = mock_operational_store.redeem_reset_token.await_args
    assert call.args == (hash_opening_token("one-time"),)
    assert call.kwargs["unopened"] is True
    assert password_utils.verify_password("NewPassword123", call.kwargs["password_hash"])


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides", [{"accepted_tos": False}, {"password": "short"}])
async def test_nothing_is_opened_without_the_terms_or_a_strong_password(
    test_app, test_client, mock_operational_store, overrides
):
    mock_operational_store.get_reset_token.return_value = _live_link()
    assert (await _open(test_client, **overrides)).status_code == 400
    mock_operational_store.redeem_reset_token.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_refused_opening_says_to_start_from_the_application(
    test_app, test_client, mock_operational_store
):
    mock_operational_store.get_reset_token.return_value = _live_link()
    mock_operational_store.redeem_reset_token.return_value = ResetRedemption("invalid")
    refused = await _open(test_client)
    assert refused.status_code == 400
    assert "from the application again" in refused.text


@pytest.mark.asyncio
async def test_an_opening_token_resets_no_password(test_app, test_client, mock_operational_store):
    """An application holds these: the reset route must not find one, however it is written."""
    stored = hash_opening_token("one-time")
    mock_operational_store.get_reset_token.side_effect = lambda token_hash: (
        _live_link() if token_hash == stored else None
    )
    for token in ("one-time", "\u00ffopen-account\u00ffone-time"):
        response = await test_client.post(
            "/auth/reset-password", json={"token": token, "new_password": "NewPassword123"}
        )
        assert response.status_code == 400
    mock_operational_store.redeem_reset_token.assert_not_awaited()
