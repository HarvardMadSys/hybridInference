"""A reset or verification link read from the database does not work (Postgres).

Someone who can only read the operational database -- a replica, a dump, a
reporting role -- must find no working link in ``password_reset_tokens`` or
``email_verification_tokens``. Every route that issues a link (forgot-password,
signup, resend-verification, email bind) stores the hash of its token, so the
value read from the table is refused where links are followed, while the token
mailed in the link works. A link an earlier release stored as the token itself
keeps working until it expires.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from serving.auth.mail_links import hash_link_token
from serving.config.settings import get_settings
from serving.servers.routers import auth_routes
from serving.utils import email as email_utils, password as password_utils
from tests.fixtures.auth_factories import create_signup_request

pytest_plugins = ["tests.fixtures.auth_backend"]
pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

NEW_PASSWORD = "A-new-passw0rd-of-mine"


@pytest.fixture
def mailed(monkeypatch):
    """Turn mail on and keep the token of every link the routes send, by kind."""
    sent: dict[str, list[str]] = {"reset": [], "verify": [], "bind": []}
    monkeypatch.setattr(auth_routes, "is_email_enabled", lambda: True)
    monkeypatch.setattr(
        auth_routes,
        "send_verification_email",
        MagicMock(side_effect=lambda _to, token: sent["verify"].append(token)),
    )
    monkeypatch.setattr(
        auth_routes,
        "send_bind_email_verification",
        MagicMock(side_effect=lambda _to, token, **_asker: sent["bind"].append(token)),
    )
    monkeypatch.setattr(
        email_utils,
        "send_password_reset_email",
        MagicMock(side_effect=lambda _to, token: sent["reset"].append(token)),
    )
    return sent


async def _read(db_pools, table: str, user_id: str) -> list[str]:
    """What a read-only reader finds in *table* for *user_id*'s unused links."""
    async with db_pools.pool.acquire() as conn, conn.transaction(readonly=True):
        rows = await conn.fetch(
            f"SELECT token FROM {table} WHERE user_id = $1 AND used_at IS NULL", user_id
        )
    return [row["token"] for row in rows]


async def _password_hash(db_pools, user_id: str) -> str:
    async with db_pools.pool.acquire() as conn:
        return await conn.fetchval("SELECT password_hash FROM users WHERE id = $1", user_id)


async def test_a_reset_link_read_from_the_table_resets_nothing(
    auth_app_client, auth_backend, test_user, mailed
):
    _, _, db_pools, _ = auth_backend
    before = await _password_hash(db_pools, test_user["id"])

    asked = await auth_app_client.post("/auth/forgot-password", json={"email": test_user["email"]})

    assert asked.status_code == 200
    [stored] = await _read(db_pools, "password_reset_tokens", test_user["id"])

    refused = await auth_app_client.post(
        "/auth/reset-password", json={"token": stored, "new_password": NEW_PASSWORD}
    )

    assert refused.status_code == 400
    assert refused.json()["detail"] == "Invalid or expired reset token."
    assert await _password_hash(db_pools, test_user["id"]) == before
    [token] = mailed["reset"]
    assert stored == hash_link_token(token) != token

    reset = await auth_app_client.post(
        "/auth/reset-password", json={"token": token, "new_password": NEW_PASSWORD}
    )

    assert reset.status_code == 200, reset.text
    assert password_utils.verify_password(
        NEW_PASSWORD, await _password_hash(db_pools, test_user["id"])
    )


async def test_each_reset_request_mails_a_new_link_and_the_earlier_one_still_works(
    auth_app_client, auth_backend, test_user, mailed
):
    """No link can be sent twice, and asking again retires none sent before."""
    _, _, db_pools, _ = auth_backend

    for _ in range(2):
        asked = await auth_app_client.post(
            "/auth/forgot-password", json={"email": test_user["email"]}
        )
        assert asked.status_code == 200

    first, second = mailed["reset"]
    assert first != second
    assert sorted(await _read(db_pools, "password_reset_tokens", test_user["id"])) == sorted(
        [hash_link_token(first), hash_link_token(second)]
    )
    reset = await auth_app_client.post(
        "/auth/reset-password", json={"token": first, "new_password": NEW_PASSWORD}
    )
    assert reset.status_code == 200, reset.text
    # Spending one link retires its siblings.
    again = await auth_app_client.post(
        "/auth/reset-password", json={"token": second, "new_password": NEW_PASSWORD + "2"}
    )
    assert again.status_code == 400


async def test_a_signup_verification_link_read_from_the_table_verifies_nothing(
    auth_app_client, auth_backend, clean_auth_tables, mailed, monkeypatch
):
    """Proving an address one does not own would make it an ``ADMIN_EMAILS`` administrator."""
    operational_store, _, db_pools, _ = auth_backend
    monkeypatch.setattr(get_settings(), "signup_require_email_verification", True)

    signup = await auth_app_client.post("/auth/signup", json=create_signup_request())

    assert signup.status_code == 201, signup.text
    user_id = signup.json()["user_id"]
    [stored] = await _read(db_pools, "email_verification_tokens", user_id)

    refused = await auth_app_client.get("/auth/verify-email", params={"token": stored})

    assert refused.status_code == 400
    assert (await operational_store.get_user_by_id(user_id))["email_verified"] is False
    [token] = mailed["verify"]
    assert stored == hash_link_token(token) != token

    verified = await auth_app_client.get("/auth/verify-email", params={"token": token})

    assert verified.status_code == 200, verified.text
    assert (await operational_store.get_user_by_id(user_id))["email_verified"] is True


async def test_a_resent_verification_link_read_from_the_table_verifies_nothing(
    auth_app_client, auth_backend, test_user, mailed
):
    operational_store, _, db_pools, _ = auth_backend
    await operational_store.update_user_fields(test_user["id"], email_verified=False)

    for _ in range(2):
        asked = await auth_app_client.post(
            "/auth/resend-verification", json={"email": test_user["email"]}
        )
        assert asked.status_code == 200

    stored = await _read(db_pools, "email_verification_tokens", test_user["id"])

    for value in stored:
        refused = await auth_app_client.get("/auth/verify-email", params={"token": value})
        assert refused.status_code == 400
    assert (await operational_store.get_user_by_id(test_user["id"]))["email_verified"] is False
    first, second = mailed["verify"]
    assert first != second
    assert sorted(stored) == sorted([hash_link_token(first), hash_link_token(second)])

    # The link mailed first still works after another was asked for.
    verified = await auth_app_client.get("/auth/verify-email", params={"token": first})

    assert verified.status_code == 200, verified.text
    assert (await operational_store.get_user_by_id(test_user["id"]))["email_verified"] is True


async def test_an_email_change_link_read_from_the_table_binds_nothing(
    auth_app_client, auth_backend, test_user, auth_headers, mailed
):
    operational_store, _, db_pools, _ = auth_backend
    old_email = (await operational_store.get_user_by_id(test_user["id"]))["email"]
    new_email = f"moved-{secrets.token_hex(4)}@signuptest.dev"

    asked = await auth_app_client.post(
        "/auth/email/bind",
        json={"email": new_email, "password": test_user["password"]},
        headers=auth_headers,
    )

    assert asked.status_code == 200, asked.text
    [stored] = await _read(db_pools, "email_verification_tokens", test_user["id"])

    opened = await auth_app_client.get("/auth/verify-email", params={"token": stored})
    refused = await auth_app_client.post(
        "/auth/email/bind/confirm", json={"token": stored}, headers=auth_headers
    )

    assert (opened.status_code, refused.status_code) == (400, 400)
    assert (await operational_store.get_user_by_id(test_user["id"]))["email"] == old_email
    [token] = mailed["bind"]
    assert stored == hash_link_token(token) != token

    # The account that asked adds the address with the token that was mailed.
    bound = await auth_app_client.post(
        "/auth/email/bind/confirm", json={"token": token}, headers=auth_headers
    )

    assert bound.status_code == 200, bound.text
    assert (await operational_store.get_user_by_id(test_user["id"]))["email"] == new_email


async def test_links_mailed_before_links_were_hashed_work_until_they_expire(
    auth_app_client, auth_backend, test_user
):
    """An earlier release stored the token itself; the links it mailed still work."""
    operational_store, _, db_pools, _ = auth_backend
    await operational_store.update_user_fields(test_user["id"], email_verified=False)
    verify_token, reset_token, dead_token = (secrets.token_urlsafe(32) for _ in range(3))
    now = datetime.now(UTC)
    async with db_pools.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO email_verification_tokens (token, user_id, expires_at) "
            "VALUES ($1, $2, $3)",
            verify_token,
            test_user["id"],
            now + timedelta(hours=23),
        )
        await conn.executemany(
            "INSERT INTO password_reset_tokens (token, user_id, expires_at) VALUES ($1, $2, $3)",
            [
                (reset_token, test_user["id"], now + timedelta(minutes=50)),
                (dead_token, test_user["id"], now - timedelta(minutes=10)),
            ],
        )

    verified = await auth_app_client.get("/auth/verify-email", params={"token": verify_token})
    expired = await auth_app_client.post(
        "/auth/reset-password", json={"token": dead_token, "new_password": NEW_PASSWORD}
    )
    reset = await auth_app_client.post(
        "/auth/reset-password", json={"token": reset_token, "new_password": NEW_PASSWORD}
    )

    assert verified.status_code == 200, verified.text
    assert (await operational_store.get_user_by_id(test_user["id"]))["email_verified"] is True
    assert (expired.status_code, expired.json()["detail"]) == (
        400,
        "Reset link has expired. Please request a new one.",
    )
    assert reset.status_code == 200, reset.text
    assert password_utils.verify_password(
        NEW_PASSWORD, await _password_hash(db_pools, test_user["id"])
    )
