from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from serving.auth.browser_sessions import hash_refresh_token
from serving.utils.jwt import generate_ulid
from tests.fixtures.auth_factories import create_test_user
from tests.fixtures.postgres import (
    ALLOWED_TEST_DB_PATTERN,
    assert_test_db_from_pool,
    assert_test_db_name,
    target,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from httpx import AsyncClient

__all__ = [
    "ALLOWED_TEST_DB_PATTERN",
    "assert_test_db_from_pool",
    "assert_test_db_name",
    "build_auth_test_env_defaults",
    "cleanup_auth_tables",
    "login_and_get_auth_headers",
    "seed_test_user",
    "sign_in_on_new_browser",
]


def build_auth_test_env_defaults(overrides: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {
        "DB_ENABLED": "true",
        # The database this worker uses, from TEST_DB_* (tests/fixtures/postgres.py).
        **target().app_env(),
        "JWT_SECRET_KEY": "test-secret-key-for-testing-only-do-not-use-in-production",
        "JWT_ALGORITHM": "HS256",
        "JWT_ACCESS_TOKEN_EXPIRE_MINUTES": "15",
        "JWT_REFRESH_TOKEN_EXPIRE_DAYS": "30",
        "API_KEY_SECRET": "test-api-key-secret-for-testing-only",
        "COOKIE_SECURE": "false",
        "COOKIE_SAMESITE": "lax",
        "SIGNUP_ENABLED": "1",
        "SIGNUP_REQUIRE_EMAIL_VERIFICATION": "0",
        "SMTP_HOST": "",
        "SMTP_USER": "",
        "SMTP_PASSWORD": "",
        "BASE_URL": "http://localhost:8000",
        "SITE_SUPPORT_EMAIL": "",
        "SITE_QUOTA_NOTE": "",
    }
    if overrides:
        env.update(dict(overrides))
    return env


async def cleanup_auth_tables(pool) -> None:
    async with pool.acquire() as conn:
        db_name = await conn.fetchval("SELECT current_database()")
        assert_test_db_name(db_name)
        async with conn.transaction():
            await conn.execute("DELETE FROM email_verification_tokens")
            await conn.execute("DELETE FROM password_reset_tokens")
            await conn.execute("DELETE FROM sso_pending_links")
            await conn.execute("DELETE FROM sso_flows")
            await conn.execute("DELETE FROM user_identities")
            await conn.execute("DELETE FROM auth_sessions")
            await conn.execute("DELETE FROM browser_session_accounts")
            await conn.execute("DELETE FROM browser_sessions")
            await conn.execute("DELETE FROM api_keys WHERE account_id IS NOT NULL")
            await conn.execute("DELETE FROM signup_allowed_domains")
            await conn.execute("DELETE FROM users")


async def seed_test_user(operational_store, **overrides: Any) -> dict[str, Any]:
    user_data = create_test_user(**overrides)
    await operational_store.create_user(
        user_id=user_data["id"],
        email=user_data["email"],
        password_hash=user_data["password_hash"],
        user_name=user_data["user_name"],
        email_verified=user_data["email_verified"],
        status=user_data["status"],
    )
    return user_data


async def sign_in_on_new_browser(
    operational_store, user_id: str, *, expires_in: timedelta = timedelta(days=1)
) -> tuple[str, str]:
    """Sign *user_id* in on a browser of its own; return the browser's cookie and the sid.

    *expires_in* is the account's own session's; the browser's lasts a day.
    """
    cookie, session_id, sid = f"test-browser-{uuid4()}", str(uuid4()), str(uuid4())
    await operational_store.create_session(
        session_id=session_id,
        user_id=user_id,
        refresh_token_hash=hash_refresh_token(f"unused-{uuid4()}"),
        jti=str(uuid4()),
        sid=sid,
        expires_at=datetime.now(UTC) + expires_in,
    )
    browser_session_id = generate_ulid()
    await operational_store.create_browser_session(
        browser_session_id=browser_session_id,
        secret_hash=hash_refresh_token(cookie),
        expires_at=datetime.now(UTC) + timedelta(days=1),
    )
    assert await operational_store.attach_browser_session_account(
        browser_session_id, user_id=user_id, auth_session_id=session_id
    )
    return cookie, sid


async def login_and_get_auth_headers(
    client: AsyncClient,
    *,
    email: str,
    password: str,
) -> dict[str, str]:
    response = await client.post(
        "/auth/login",
        json={"email": email, "password": password},
    )
    assert response.status_code == 200, f"Login failed ({response.status_code}): {response.text}"
    response_data = response.json()
    assert "access_token" in response_data, (
        f"Login response missing access_token: got keys {sorted(response_data.keys())}"
    )
    access_token = response_data["access_token"]
    return {"Authorization": f"Bearer {access_token}"}
