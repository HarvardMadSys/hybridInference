"""Unit tests for verify_api_key authentication and quota logic."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException, Request

from serving.servers.auth import (
    decrypt_api_key,
    encrypt_api_key,
    hash_api_key,
    optional_verify_api_key,
    verify_api_key,
    verify_api_key_for_balance,
)


@pytest.fixture
def mock_request() -> Request:
    """Return a Request-like mock; verify_api_key does not inspect the object."""
    return MagicMock(spec=Request)


@pytest.fixture
def mock_op_store():
    """Create a mock OperationalStore for verify_api_key tests."""
    store = MagicMock()
    store.get_auth_context_by_key_hash = AsyncMock()
    store.update_key_last_used = AsyncMock()
    store.get_user_cost_today = AsyncMock(return_value=0.0)
    return store


@pytest.fixture
def mock_ls():
    """Create a mock LogStore for verify_api_key tests."""
    store = MagicMock()
    store.get_user_cost_today = AsyncMock(return_value=0.0)
    return store


def _hashed_key(monkeypatch, plaintext: str) -> str:
    monkeypatch.setenv("API_KEY_SECRET", "test-secret")
    return hash_api_key(plaintext)


async def _settle_last_used_write() -> None:
    """Give the scheduled (fire-and-forget) last_used write its loop ticks."""
    for _ in range(3):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_auth_disabled_returns_anonymous(monkeypatch, mock_request):
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    result = await verify_api_key(request=mock_request, authorization=None, x_api_key=None)
    assert result == {
        "user_id": "anonymous",
        "role": "admin",
        # ``authenticated`` stays False: the synthetic-probe trust check
        # requires a presented, resolved key, so this context's admin role
        # opens the API without granting the probe marker.
        "authenticated": False,
        "is_admin": True,
    }


@pytest.mark.asyncio
async def test_auth_defaults_enabled(monkeypatch, mock_request, mock_op_store, mock_ls):
    """Missing USER_AUTH_ENABLED fails closed instead of granting anonymous admin."""
    monkeypatch.delenv("USER_AUTH_ENABLED", raising=False)
    monkeypatch.setenv("API_KEY_SECRET", "test-secret")

    with pytest.raises(HTTPException) as exc:
        await verify_api_key(
            request=mock_request,
            authorization=None,
            x_api_key=None,
            op_store=mock_op_store,
            log_store=mock_ls,
        )

    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_auth_missing_headers_returns_401(monkeypatch, mock_request, mock_op_store, mock_ls):
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    monkeypatch.setenv("API_KEY_SECRET", "test-secret")

    with pytest.raises(HTTPException) as exc:
        await verify_api_key(
            request=mock_request,
            authorization=None,
            x_api_key=None,
            op_store=mock_op_store,
            log_store=mock_ls,
        )

    assert exc.value.status_code == 401
    assert "Missing API key" in str(exc.value.detail)


def test_api_key_encryption_round_trip(monkeypatch):
    monkeypatch.setenv("API_KEY_SECRET", "test-secret")
    plaintext_key = "hyi-valid-key"

    encrypted_key = encrypt_api_key(plaintext_key)

    assert encrypted_key != plaintext_key
    assert decrypt_api_key(encrypted_key) == plaintext_key


@pytest.mark.asyncio
async def test_auth_authorization_bearer_valid(monkeypatch, mock_request, mock_op_store, mock_ls):
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    plaintext_key = "hyi-valid-key"
    hashed_key = _hashed_key(monkeypatch, plaintext_key)

    mock_op_store.get_auth_context_by_key_hash.return_value = {
        "id": 1,
        "user_id": "user123",
        "user_name": "Test User",
        "quota_daily_cost_usd": 1000.0,
        "role": "free",
        "email": "test@example.com",
    }
    mock_op_store.get_user_cost_today.return_value = 10.0

    result = await verify_api_key(
        request=mock_request,
        authorization=f"Bearer {plaintext_key}",
        op_store=mock_op_store,
        log_store=mock_ls,
    )

    assert result["user_id"] == "user123"
    assert result["authenticated"] is True
    assert pytest.approx(result["quota_remaining_cost_usd"], rel=1e-6) == 990.0
    mock_op_store.get_auth_context_by_key_hash.assert_awaited_once_with(hashed_key)
    mock_op_store.get_user_cost_today.assert_awaited_once_with("user123")
    await _settle_last_used_write()
    mock_op_store.update_key_last_used.assert_awaited_once_with(1)


@pytest.mark.asyncio
async def test_auth_x_api_key_header_valid(monkeypatch, mock_request, mock_op_store, mock_ls):
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    plaintext_key = "hyi-x-header"
    _hashed_key(monkeypatch, plaintext_key)

    mock_op_store.get_auth_context_by_key_hash.return_value = {
        "id": 2,
        "user_id": "user456",
        "user_name": "X Header",
        "quota_daily_cost_usd": 500.0,
        "role": "free",
        "email": "x@example.com",
    }
    mock_op_store.get_user_cost_today.return_value = 100.0

    result = await verify_api_key(
        request=mock_request,
        authorization=None,
        x_api_key=plaintext_key,
        op_store=mock_op_store,
        log_store=mock_ls,
    )

    assert result["user_id"] == "user456"
    assert result["authenticated"] is True
    assert pytest.approx(result["quota_remaining_cost_usd"], rel=1e-6) == 400.0


@pytest.mark.asyncio
async def test_auth_unverified_user_key_returns_403(
    monkeypatch, mock_request, mock_op_store, mock_ls
):
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    monkeypatch.setenv("SIGNUP_REQUIRE_EMAIL_VERIFICATION", "1")
    plaintext_key = "hyi-unverified"
    _hashed_key(monkeypatch, plaintext_key)

    mock_op_store.get_auth_context_by_key_hash.return_value = {
        "id": 7,
        "user_id": "unverified-user",
        "user_name": "Unverified",
        "quota_daily_cost_usd": 1000.0,
        "email": "unverified@test.example.com",
        "email_verified": False,
    }

    with pytest.raises(HTTPException) as exc:
        await verify_api_key(
            request=mock_request,
            authorization=f"Bearer {plaintext_key}",
            op_store=mock_op_store,
            log_store=mock_ls,
        )

    assert exc.value.status_code == 403
    mock_op_store.get_auth_context_by_key_hash.assert_awaited_once()


@pytest.mark.asyncio
async def test_auth_invalid_key_hash_returns_401(monkeypatch, mock_request, mock_op_store, mock_ls):
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    plaintext_key = "hyi-invalid"
    _hashed_key(monkeypatch, plaintext_key)

    mock_op_store.get_auth_context_by_key_hash.return_value = None

    with pytest.raises(HTTPException) as exc:
        await verify_api_key(
            request=mock_request,
            authorization=f"Bearer {plaintext_key}",
            op_store=mock_op_store,
            log_store=mock_ls,
        )

    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_auth_quota_exceeded_returns_429(monkeypatch, mock_request, mock_op_store, mock_ls):
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    plaintext_key = "hyi-over-quota"
    _hashed_key(monkeypatch, plaintext_key)

    mock_op_store.get_auth_context_by_key_hash.return_value = {
        "id": 3,
        "user_id": "heavy-user",
        "user_name": "Over Quota",
        "quota_daily_cost_usd": 1000.0,
        "role": "free",
        "email": "heavy@example.com",
    }
    mock_op_store.get_user_cost_today.return_value = 1000.0

    with pytest.raises(HTTPException) as exc:
        await verify_api_key(
            request=mock_request,
            authorization=f"Bearer {plaintext_key}",
            op_store=mock_op_store,
            log_store=mock_ls,
        )

    assert exc.value.status_code == 429
    assert exc.value.headers["Retry-After"]
    assert exc.value.headers["X-RateLimit-Limit-Cost"] == "1000.0"
    assert exc.value.headers["X-RateLimit-Reset"]
    assert exc.value.detail["remaining_usd"] == 0
    assert exc.value.detail["reset_at"]
    # The support address follows the site identity; unconfigured means none,
    # and the message says who to ask instead of naming a stranger's inbox.
    assert exc.value.detail["contact_email"] == ""
    assert "operator of this deployment" in exc.value.detail["message"]
    assert "resets at 00:00 UTC" in exc.value.detail["message"]


@pytest.mark.asyncio
async def test_auth_quota_null_uses_default_1000(monkeypatch, mock_request, mock_op_store, mock_ls):
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    plaintext_key = "hyi-null-quota"
    _hashed_key(monkeypatch, plaintext_key)

    mock_op_store.get_auth_context_by_key_hash.return_value = {
        "id": 4,
        "user_id": "user-null-quota",
        "user_name": "Null Quota",
        "quota_daily_cost_usd": None,
        "role": "free",
        "email": "null@example.com",
    }
    mock_op_store.get_user_cost_today.return_value = 0.5

    result = await verify_api_key(
        request=mock_request,
        authorization=f"Bearer {plaintext_key}",
        op_store=mock_op_store,
        log_store=mock_ls,
    )

    assert result["user_id"] == "user-null-quota"
    assert pytest.approx(result["quota_remaining_cost_usd"], rel=1e-6) == 999.5


@pytest.mark.asyncio
async def test_auth_missing_secret_raises_error(monkeypatch, mock_request, mock_op_store, mock_ls):
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    monkeypatch.setenv("API_KEY_SECRET", "")
    plaintext_key = "hyi-no-secret"

    with pytest.raises(ValueError):
        await verify_api_key(
            request=mock_request,
            authorization=f"Bearer {plaintext_key}",
            op_store=mock_op_store,
            log_store=mock_ls,
        )


@pytest.mark.asyncio
async def test_auth_updates_last_used_at(monkeypatch, mock_request, mock_op_store, mock_ls):
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    plaintext_key = "hyi-update-last-used"
    _hashed_key(monkeypatch, plaintext_key)

    mock_op_store.get_auth_context_by_key_hash.return_value = {
        "id": 6,
        "user_id": "user-updated",
        "user_name": "Updated",
        "quota_daily_cost_usd": 200.0,
        "role": "free",
        "email": "updated@example.com",
    }
    mock_op_store.get_user_cost_today.return_value = 50.0

    await verify_api_key(
        request=mock_request,
        authorization=f"Bearer {plaintext_key}",
        op_store=mock_op_store,
        log_store=mock_ls,
    )
    await _settle_last_used_write()

    mock_op_store.update_key_last_used.assert_awaited_once_with(6)


# ---------------------------------------------------------------------------
# RuntimeSettings wiring: signup_require_email_verification
# ---------------------------------------------------------------------------


@pytest.fixture
def _rt_store():
    store = MagicMock()
    store.get_setting = AsyncMock(return_value=None)
    return store


async def test_verify_api_key_respects_runtime_flag_disabled(
    monkeypatch, mock_request, mock_op_store, mock_ls, _rt_store
):
    """verify_api_key passes an unverified user when the flag is off via RuntimeSettings."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    monkeypatch.setenv("SIGNUP_REQUIRE_EMAIL_VERIFICATION", "1")
    plaintext_key = "hyi-rt-flag-off"
    _hashed_key(monkeypatch, plaintext_key)

    mock_op_store.get_auth_context_by_key_hash.return_value = {
        "id": 10,
        "user_id": "unverified-rt",
        "user_name": "RT Test",
        "quota_daily_cost_usd": 1000.0,
        "role": "free",
        "email": "rt@test.example.com",
        "email_verified": False,
    }
    mock_op_store.get_user_cost_today.return_value = 0.0

    import serving.config.runtime_settings as _mod
    from serving.config.runtime_settings import RuntimeSettings

    rt = RuntimeSettings(_rt_store, ttl=30.0)
    rt._cache["signup_require_email_verification"] = (
        __import__("time").monotonic(),
        False,
    )
    old = _mod._runtime_settings
    try:
        _mod._runtime_settings = rt
        result = await verify_api_key(
            request=mock_request,
            authorization=f"Bearer {plaintext_key}",
            op_store=mock_op_store,
            log_store=mock_ls,
        )
    finally:
        _mod._runtime_settings = old

    assert result["user_id"] == "unverified-rt"
    assert result["authenticated"] is True


async def test_verify_api_key_respects_runtime_flag_enabled(
    monkeypatch, mock_request, mock_op_store, mock_ls, _rt_store
):
    """verify_api_key blocks an unverified user when the flag is on via RuntimeSettings."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    monkeypatch.delenv("SIGNUP_REQUIRE_EMAIL_VERIFICATION", raising=False)
    plaintext_key = "hyi-rt-flag-on"
    _hashed_key(monkeypatch, plaintext_key)

    mock_op_store.get_auth_context_by_key_hash.return_value = {
        "id": 11,
        "user_id": "unverified-rt2",
        "user_name": "RT Test2",
        "quota_daily_cost_usd": 1000.0,
        "role": "free",
        "email": "rt2@test.example.com",
        "email_verified": False,
    }
    mock_op_store.get_user_cost_today.return_value = 0.0

    import serving.config.runtime_settings as _mod
    from serving.config.runtime_settings import RuntimeSettings

    rt = RuntimeSettings(_rt_store, ttl=30.0)
    rt._cache["signup_require_email_verification"] = (
        __import__("time").monotonic(),
        True,
    )
    old = _mod._runtime_settings
    try:
        _mod._runtime_settings = rt
        with pytest.raises(HTTPException) as exc:
            await verify_api_key(
                request=mock_request,
                authorization=f"Bearer {plaintext_key}",
                op_store=mock_op_store,
                log_store=mock_ls,
            )
    finally:
        _mod._runtime_settings = old

    assert exc.value.status_code == 403


async def test_optional_verify_api_key_respects_runtime_flag_disabled(
    monkeypatch, mock_request, mock_op_store, _rt_store
):
    """optional_verify_api_key passes an unverified user when the flag is off via RuntimeSettings."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    monkeypatch.setenv("SIGNUP_REQUIRE_EMAIL_VERIFICATION", "1")
    plaintext_key = "hyi-opt-rt-off"
    _hashed_key(monkeypatch, plaintext_key)

    mock_op_store.get_auth_context_lightweight = AsyncMock(
        return_value={
            "user_id": "opt-unverified",
            "role": "free",
            "email": "opt@test.example.com",
            "email_verified": False,
        }
    )

    import serving.config.runtime_settings as _mod
    from serving.config.runtime_settings import RuntimeSettings

    rt = RuntimeSettings(_rt_store, ttl=30.0)
    rt._cache["signup_require_email_verification"] = (
        __import__("time").monotonic(),
        False,
    )
    old = _mod._runtime_settings
    try:
        _mod._runtime_settings = rt
        result = await optional_verify_api_key(
            request=mock_request,
            authorization=f"Bearer {plaintext_key}",
            op_store=mock_op_store,
        )
    finally:
        _mod._runtime_settings = old

    assert result is not None
    assert result["user_id"] == "opt-unverified"


async def test_optional_verify_api_key_respects_runtime_flag_enabled(
    monkeypatch, mock_request, mock_op_store, _rt_store
):
    """optional_verify_api_key returns None for unverified user when flag is on via RuntimeSettings."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    monkeypatch.delenv("SIGNUP_REQUIRE_EMAIL_VERIFICATION", raising=False)
    plaintext_key = "hyi-opt-rt-on"
    _hashed_key(monkeypatch, plaintext_key)

    mock_op_store.get_auth_context_lightweight = AsyncMock(
        return_value={
            "user_id": "opt-unverified2",
            "role": "free",
            "email": "opt2@test.example.com",
            "email_verified": False,
        }
    )

    import serving.config.runtime_settings as _mod
    from serving.config.runtime_settings import RuntimeSettings

    rt = RuntimeSettings(_rt_store, ttl=30.0)
    rt._cache["signup_require_email_verification"] = (
        __import__("time").monotonic(),
        True,
    )
    old = _mod._runtime_settings
    try:
        _mod._runtime_settings = rt
        result = await optional_verify_api_key(
            request=mock_request,
            authorization=f"Bearer {plaintext_key}",
            op_store=mock_op_store,
        )
    finally:
        _mod._runtime_settings = old

    assert result is None


@pytest.mark.asyncio
async def test_balance_auth_disabled_returns_anonymous(monkeypatch, mock_request):
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    result = await verify_api_key_for_balance(request=mock_request)
    assert result == {"user_id": "anonymous", "authenticated": False}


@pytest.mark.asyncio
async def test_balance_missing_headers_returns_401(monkeypatch, mock_request, mock_op_store):
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    monkeypatch.setenv("API_KEY_SECRET", "test-secret")

    with pytest.raises(HTTPException) as exc:
        await verify_api_key_for_balance(
            request=mock_request, authorization=None, x_api_key=None, op_store=mock_op_store
        )

    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_balance_invalid_key_returns_401(monkeypatch, mock_request, mock_op_store):
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    monkeypatch.setenv("API_KEY_SECRET", "test-secret")
    mock_op_store.get_auth_context_by_key_hash.return_value = None

    with pytest.raises(HTTPException) as exc:
        await verify_api_key_for_balance(
            request=mock_request,
            authorization="Bearer hyi-does-not-exist",
            op_store=mock_op_store,
        )

    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_balance_returns_quota_and_spend_without_gating(
    monkeypatch, mock_request, mock_op_store
):
    """Unlike verify_api_key, a balance check must succeed even over quota."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    plaintext_key = "hyi-over-quota-balance"
    _hashed_key(monkeypatch, plaintext_key)

    mock_op_store.get_auth_context_by_key_hash.return_value = {
        "id": 9,
        "user_id": "heavy-user",
        "user_name": "Over Quota",
        "quota_daily_cost_usd": 10.0,
        "role": "free",
        "email": "heavy@example.com",
    }
    mock_op_store.get_user_cost_today.return_value = 12.5

    result = await verify_api_key_for_balance(
        request=mock_request,
        authorization=f"Bearer {plaintext_key}",
        op_store=mock_op_store,
    )

    assert result["user_id"] == "heavy-user"
    assert result["authenticated"] is True
    assert result["quota_daily_cost_usd"] == 10.0
    assert result["spent_today_usd"] == 12.5
    mock_op_store.update_key_last_used.assert_not_awaited()


@pytest.mark.asyncio
async def test_balance_quota_null_uses_default_1000(monkeypatch, mock_request, mock_op_store):
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    plaintext_key = "hyi-null-quota-balance"
    _hashed_key(monkeypatch, plaintext_key)

    mock_op_store.get_auth_context_by_key_hash.return_value = {
        "id": 10,
        "user_id": "user-null-quota",
        "user_name": "Null Quota",
        "quota_daily_cost_usd": None,
        "role": "free",
        "email": "null@example.com",
    }
    mock_op_store.get_user_cost_today.return_value = 0.5

    result = await verify_api_key_for_balance(
        request=mock_request,
        authorization=f"Bearer {plaintext_key}",
        op_store=mock_op_store,
    )

    assert result["quota_daily_cost_usd"] == 1000.0
    assert result["spent_today_usd"] == 0.5


# ---------------------------------------------------------------------------
# X-On-Behalf-Of (trusted service-account impersonation, used by RAG)
# ---------------------------------------------------------------------------


def _service_account_ctx() -> dict:
    """Auth-context row for the RAG service account (the trusted impersonator)."""
    return {
        "id": 7,
        "user_id": "rag-account",
        "user_name": "RAG Service",
        "quota_daily_cost_usd": 1000.0,
        "role": "internal",
        "email": "rag@example.com",
    }


@pytest.mark.asyncio
async def test_on_behalf_of_trusted_service_key_attributes_to_target(
    monkeypatch, mock_request, mock_op_store, mock_ls
):
    """The RAG service key may attribute a request to the real end user."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    service_key = "hyi-rag-service"
    _hashed_key(monkeypatch, service_key)  # also sets API_KEY_SECRET
    # The presented key IS the configured RAG service account => trusted.
    monkeypatch.setenv("RAG_API_KEY", service_key)

    mock_op_store.get_auth_context_by_key_hash.return_value = _service_account_ctx()
    mock_op_store.get_user_by_id = AsyncMock(
        return_value={
            "id": "end-user-1",
            "user_name": "End User",
            "role": "free",
            "status": "active",
            "preferences": None,
            "max_concurrent_requests": None,
        }
    )
    mock_op_store.get_user_cost_today.return_value = 2.5
    mock_op_store.get_quota_context_for_user = AsyncMock(
        return_value=[{"quota_daily_cost_usd": 5.0, "quota_monthly_cost_usd": None}]
    )

    result = await verify_api_key(
        request=mock_request,
        authorization=f"Bearer {service_key}",
        x_on_behalf_of="end-user-1",
        op_store=mock_op_store,
        log_store=mock_ls,
    )

    # Identity, role, and quota all follow the end user — not the service account.
    assert result["user_id"] == "end-user-1"
    assert result["role"] == "free"
    assert result["is_admin"] is False
    assert result["quota_daily_cost_usd"] == 5.0
    mock_op_store.get_user_by_id.assert_awaited_once_with("end-user-1")
    # Cost/quota are checked against the end user.
    mock_op_store.get_user_cost_today.assert_awaited_once_with("end-user-1")
    # last_used is still bumped on the *presented* (service) key.
    await _settle_last_used_write()
    mock_op_store.update_key_last_used.assert_awaited_once_with(7)
    # Its usage is the end user's, not the service key's: no key is charged.
    assert result["api_key_id"] is None


def _on_behalf_store(mock_op_store, *, quota_rows, spent_today=0.0, spent_month=0.0):
    mock_op_store.get_auth_context_by_key_hash.return_value = _service_account_ctx()
    mock_op_store.get_user_by_id = AsyncMock(
        return_value={
            "id": "end-user-1",
            "user_name": "End User",
            "role": "free",
            "status": "active",
            "preferences": None,
            "max_concurrent_requests": None,
        }
    )
    mock_op_store.get_quota_context_for_user = AsyncMock(return_value=quota_rows)
    mock_op_store.get_user_cost_today = AsyncMock(return_value=spent_today)
    mock_op_store.get_user_cost_period = AsyncMock(return_value=spent_month)
    return mock_op_store


async def _on_behalf(monkeypatch, mock_request, store, mock_ls) -> dict:
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    service_key = "hyi-rag-service"
    _hashed_key(monkeypatch, service_key)
    monkeypatch.setenv("RAG_API_KEY", service_key)
    return await verify_api_key(
        request=mock_request,
        authorization=f"Bearer {service_key}",
        x_on_behalf_of="end-user-1",
        op_store=store,
        log_store=mock_ls,
    )


@pytest.mark.asyncio
async def test_on_behalf_of_stops_at_the_end_users_daily_quota(
    monkeypatch, mock_request, mock_op_store, mock_ls
):
    """A request made for a user spends that user's quota, not the $1000 default."""
    store = _on_behalf_store(
        mock_op_store,
        quota_rows=[{"quota_daily_cost_usd": 2.0, "quota_monthly_cost_usd": None}],
        spent_today=2.0,
    )
    with pytest.raises(HTTPException) as exc:
        await _on_behalf(monkeypatch, mock_request, store, mock_ls)
    assert exc.value.status_code == 429
    store.get_quota_context_for_user.assert_awaited_once_with("end-user-1")


@pytest.mark.asyncio
async def test_a_keys_context_carries_its_accounts_research_consent(
    monkeypatch, mock_request, mock_op_store, mock_ls
):
    """A mirror test limited to consenting accounts reads it (serving/mirroring/filters.py)."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    plaintext_key = "hyi-consenting-key"
    _hashed_key(monkeypatch, plaintext_key)
    consented = datetime(2026, 11, 1, tzinfo=UTC)
    mock_op_store.get_auth_context_by_key_hash.return_value = {
        "id": 1,
        "user_id": "user123",
        "user_name": "Test User",
        "quota_daily_cost_usd": 1000.0,
        "role": "free",
        "email": "test@example.com",
        "research_consent_at": consented,
    }

    result = await verify_api_key(
        request=mock_request,
        authorization=f"Bearer {plaintext_key}",
        op_store=mock_op_store,
        log_store=mock_ls,
    )

    assert result["research_consent_at"] == consented


@pytest.mark.asyncio
async def test_a_request_on_behalf_of_an_account_carries_no_research_consent(
    monkeypatch, mock_request, mock_op_store, mock_ls
):
    """Read as never given: a test limited to consenting accounts copies none of these."""
    store = _on_behalf_store(
        mock_op_store,
        quota_rows=[{"quota_daily_cost_usd": 100.0, "quota_monthly_cost_usd": None}],
    )
    end_user = await store.get_user_by_id("end-user-1")
    store.get_user_by_id = AsyncMock(
        return_value={**end_user, "research_consent_at": datetime(2026, 11, 1, tzinfo=UTC)}
    )

    result = await _on_behalf(monkeypatch, mock_request, store, mock_ls)

    assert result["user_id"] == "end-user-1"
    assert result["research_consent_at"] is None


@pytest.mark.asyncio
async def test_on_behalf_of_stops_at_the_end_users_monthly_quota(
    monkeypatch, mock_request, mock_op_store, mock_ls
):
    store = _on_behalf_store(
        mock_op_store,
        quota_rows=[{"quota_daily_cost_usd": 100.0, "quota_monthly_cost_usd": 30.0}],
        spent_today=1.0,
        spent_month=30.0,
    )
    with pytest.raises(HTTPException) as exc:
        await _on_behalf(monkeypatch, mock_request, store, mock_ls)
    assert exc.value.status_code == 429
    store.get_user_cost_period.assert_awaited_once_with("end-user-1", "month")


@pytest.mark.asyncio
async def test_on_behalf_of_a_keyless_account_gets_its_roles_default_quota(
    monkeypatch, mock_request, mock_op_store, mock_ls
):
    """No key, so no stored quota: the one its first key would get, not $1000."""
    from serving.servers.routers import user_routes

    seen: list[str] = []

    async def role_default(role, runtime_settings):
        seen.append(role)
        return 3

    monkeypatch.setattr(user_routes, "get_default_daily_quota_for_role", role_default)
    store = _on_behalf_store(mock_op_store, quota_rows=[], spent_today=1.0)

    result = await _on_behalf(monkeypatch, mock_request, store, mock_ls)

    assert seen == ["free"]
    assert result["quota_daily_cost_usd"] == 3.0
    assert result["quota_remaining_cost_usd"] == 2.0


@pytest.mark.asyncio
async def test_on_behalf_of_from_untrusted_key_is_ignored(
    monkeypatch, mock_request, mock_op_store, mock_ls
):
    """A normal user key cannot impersonate: the header is ignored, not honored."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    caller_key = "hyi-normal-user"
    _hashed_key(monkeypatch, caller_key)
    # A *different* key is the trusted service account.
    monkeypatch.setenv("RAG_API_KEY", "hyi-some-other-service")

    mock_op_store.get_auth_context_by_key_hash.return_value = {
        "id": 3,
        "user_id": "normal-user",
        "user_name": "Normal",
        "quota_daily_cost_usd": 1000.0,
        "role": "free",
        "email": "n@example.com",
    }
    mock_op_store.get_user_by_id = AsyncMock()

    result = await verify_api_key(
        request=mock_request,
        authorization=f"Bearer {caller_key}",
        x_on_behalf_of="victim-user",
        op_store=mock_op_store,
        log_store=mock_ls,
    )

    # Fail safe: the request attributes to the caller, never the named target.
    assert result["user_id"] == "normal-user"
    # ...and so does its usage, to the key it presented.
    assert result["api_key_id"] == 3
    mock_op_store.get_user_by_id.assert_not_awaited()
    mock_op_store.get_user_cost_today.assert_awaited_once_with("normal-user")


@pytest.mark.asyncio
async def test_on_behalf_of_unknown_target_falls_back_to_caller(
    monkeypatch, mock_request, mock_op_store, mock_ls
):
    """A trusted caller naming an unknown/inactive user falls back to itself."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    service_key = "hyi-rag-service"
    _hashed_key(monkeypatch, service_key)
    monkeypatch.setenv("RAG_API_KEY", service_key)

    mock_op_store.get_auth_context_by_key_hash.return_value = _service_account_ctx()
    mock_op_store.get_user_by_id = AsyncMock(return_value=None)

    result = await verify_api_key(
        request=mock_request,
        authorization=f"Bearer {service_key}",
        x_on_behalf_of="ghost",
        op_store=mock_op_store,
        log_store=mock_ls,
    )

    assert result["user_id"] == "rag-account"
    mock_op_store.get_user_cost_today.assert_awaited_once_with("rag-account")


@pytest.mark.asyncio
async def test_on_behalf_of_ignored_when_rag_key_unset(
    monkeypatch, mock_request, mock_op_store, mock_ls
):
    """Impersonation fails closed when no service account is configured."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    caller_key = "hyi-rag-service"
    _hashed_key(monkeypatch, caller_key)
    monkeypatch.delenv("RAG_API_KEY", raising=False)

    mock_op_store.get_auth_context_by_key_hash.return_value = _service_account_ctx()
    mock_op_store.get_user_by_id = AsyncMock()

    result = await verify_api_key(
        request=mock_request,
        authorization=f"Bearer {caller_key}",
        x_on_behalf_of="end-user-1",
        op_store=mock_op_store,
        log_store=mock_ls,
    )

    assert result["user_id"] == "rag-account"
    mock_op_store.get_user_by_id.assert_not_awaited()
