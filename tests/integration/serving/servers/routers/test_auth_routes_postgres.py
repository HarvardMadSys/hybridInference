"""Integration tests for authentication routes.

Run with: make test-db
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import AsyncClient

import serving.config.settings as settings_module
from serving.auth.mail_links import hash_link_token
from serving.servers.routers import auth_routes
from serving.storage.base import ADMIN_EMAILS_PROMOTION
from serving.utils.jwt import verify_access_token
from tests.fixtures.auth_factories import create_signup_request, create_test_user
from tests.fixtures.auth_helpers import sign_in_on_new_browser

# Import fixtures from conftest_auth
pytest_plugins = ["tests.fixtures.auth_backend"]

pytestmark = pytest.mark.dbtest


# ---------------------------------------------------------------------------
# Helpers — use the store abstraction, not raw SQL
# ---------------------------------------------------------------------------


async def _set_user_role(op_store, user_id: str, role: str) -> None:
    """Update the user's role for a test scenario."""
    await op_store.update_user_fields(user_id, role=role)


async def _get_user_role(op_store, user_id: str) -> str:
    """Fetch the current role for a user."""
    user = await op_store.get_user_by_id(user_id)
    return user["role"]


async def _promotions(op_store, user_id: str) -> list[tuple]:
    """The ``ADMIN_EMAILS`` promotions of *user_id*, as Admin's audit log lists them.

    Each as (actor type, actor id, source address, target type, target id, details).
    """
    _total, rows = await op_store.list_audit_log(
        action=ADMIN_EMAILS_PROMOTION, target_user_id=user_id
    )
    return [
        (
            row["actor_type"],
            row["actor_id"],
            row["source_ip"],
            row["target_type"],
            row["target_id"],
            json.loads(row["details"]),
        )
        for row in rows
    ]


def _promotion(user: dict, trigger: str) -> tuple:
    """The row an ``ADMIN_EMAILS`` promotion of *user* by *trigger* leaves.

    Recorded as the system's doing, for the administrator-activity monitor,
    with the address as the account holds it (stored in lowercase).
    """
    return (
        "system",
        None,
        None,
        "user",
        user["id"],
        {"email": user["email"].lower(), "trigger": trigger},
    )


@pytest_asyncio.fixture
async def auth_test_user(auth_backend, clean_auth_tables):
    """Create a user backed by the auth-specific DB fixtures."""
    operational_store, _, _, _ = auth_backend
    user_data = create_test_user()

    await operational_store.create_user(
        user_id=user_data["id"],
        email=user_data["email"],
        password_hash=user_data["password_hash"],
        user_name=user_data["user_name"],
        email_verified=user_data["email_verified"],
        status=user_data["status"],
    )

    yield user_data


class TestSignup:
    """Test user signup endpoint."""

    @pytest.mark.asyncio
    async def test_signup_success(
        self, auth_app_client: AsyncClient, mock_email_service, auth_db_pools
    ):
        """Test successful user signup."""
        signup_data = create_signup_request()

        response = await auth_app_client.post("/auth/signup", json=signup_data)

        assert response.status_code == 201
        data = response.json()
        assert data["email"] == signup_data["email"].lower()
        assert "password" not in data

        async with auth_db_pools.pool.acquire() as conn:
            audit_row = await conn.fetchrow(
                """
                SELECT action, target_user_id, details, success,
                       actor_type, actor_id, target_type, target_id
                FROM admin_audit_log
                WHERE target_user_id = $1 AND action = 'create_user'
                ORDER BY timestamp DESC
                LIMIT 1
                """,
                data["user_id"],
            )
        assert audit_row is not None
        assert audit_row["success"] is True
        details = audit_row["details"]
        if isinstance(details, str):
            details = json.loads(details)
        assert details["email"] == signup_data["email"].lower()
        assert "password" not in details
        # Registration is unauthenticated: the actor is anonymous, with no
        # account id (not the account it was creating), and the new account
        # is the typed target.
        assert (audit_row["actor_type"], audit_row["actor_id"]) == ("anonymous", None)
        assert (audit_row["target_type"], audit_row["target_id"]) == ("user", data["user_id"])

    @pytest.mark.asyncio
    async def test_signup_duplicate_email(
        self, auth_app_client: AsyncClient, test_user, mock_email_service
    ):
        """Test signup with existing email fails."""
        response = await auth_app_client.post(
            "/auth/signup",
            json={
                "email": test_user["email"],
                "password": "SecurePass123!",
                "user_name": "Duplicate User",
                "accepted_tos": True,
            },
        )

        assert response.status_code == 409  # Conflict

    @pytest.mark.asyncio
    async def test_two_signups_at_once_with_one_email(
        self, auth_app_client: AsyncClient, mock_email_service, monkeypatch
    ):
        """Both pass the lookup before either writes: the second is a 409, not a 500."""
        hash_password = auth_routes.password_utils.hash_password_async
        both_looked_up = asyncio.Barrier(2)

        async def hash_once_both_looked_up(password):
            async with asyncio.timeout(10):
                await both_looked_up.wait()
            return await hash_password(password)

        monkeypatch.setattr(
            auth_routes.password_utils, "hash_password_async", hash_once_both_looked_up
        )
        signup_data = create_signup_request()

        responses = await asyncio.gather(
            *(auth_app_client.post("/auth/signup", json=signup_data) for _ in range(2))
        )

        assert sorted(response.status_code for response in responses) == [201, 409]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "user_name",
        ["Mal\x00lory", "Mallory\nUser ID: 01TRUSTED", "Mallory\tadmin", "Mal\u202elory"],
        ids=["nul", "line feed", "tab", "right-to-left override"],
    )
    async def test_signup_username_with_a_control_character(
        self, auth_app_client: AsyncClient, auth_app_services, mock_email_service, user_name
    ):
        """A name with a control character is refused on its field and creates nothing.

        A NUL used to reach PostgreSQL, which cannot store it: a 500.
        """
        signup_data = create_signup_request(user_name=user_name)

        response = await auth_app_client.post("/auth/signup", json=signup_data)

        assert response.status_code == 422, response.text
        assert response.json()["detail"][0]["loc"] == ["body", "user_name"]
        op_store = auth_app_services.operational_store
        assert await op_store.get_user_by_email(signup_data["email"]) is None

    @pytest.mark.asyncio
    async def test_signup_use_case_the_database_cannot_store(
        self, auth_app_client: AsyncClient, auth_app_services, mock_email_service
    ):
        """A NUL in the use case is a 400 that says why, and creates nothing.

        PostgreSQL cannot store a NUL in text; the use case keeps any other
        character, so it reached the database and failed there, a 500.
        """
        signup_data = create_signup_request(use_case="Research\x00 sk-secret-value")

        response = await auth_app_client.post("/auth/signup", json=signup_data)

        assert response.status_code == 400, response.text
        assert "cannot be stored" in response.json()["detail"]
        assert "sk-secret-value" not in response.text
        op_store = auth_app_services.operational_store
        assert await op_store.get_user_by_email(signup_data["email"]) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "changes",
        [
            pytest.param({"password": "123"}, id="weak-password"),
            pytest.param({"email": "not-an-email"}, id="invalid-email"),
            pytest.param({"user_name": None}, id="missing-username"),
            pytest.param({"user_name": "  "}, id="blank-username"),
            pytest.param({"accepted_tos": None}, id="missing-tos-acceptance"),
        ],
    )
    async def test_signup_refuses_an_invalid_request(
        self, auth_app_client: AsyncClient, changes: dict
    ):
        """A field that fails validation, or is missing (None here), is a 422."""
        signup_data = {
            key: value
            for key, value in {**create_signup_request(), **changes}.items()
            if value is not None
        }

        response = await auth_app_client.post("/auth/signup", json=signup_data)

        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_signup_rejects_false_tos_acceptance(self, auth_app_client: AsyncClient):
        signup_data = create_signup_request(accepted_tos=False)

        response = await auth_app_client.post("/auth/signup", json=signup_data)

        assert response.status_code == 400
        assert (
            response.json()["detail"]
            == "You must agree to the Terms of Service to create an account"
        )

    @pytest.mark.asyncio
    async def test_signup_rejects_false_tos_after_rate_limit_recording(
        self, auth_app_client: AsyncClient
    ):
        signup_data = create_signup_request(accepted_tos=False)

        response = await auth_app_client.post("/auth/signup", json=signup_data)
        assert response.status_code == 400

        for _ in range(4):
            response = await auth_app_client.post("/auth/signup", json=create_signup_request())
            assert response.status_code in (201, 409)

        response = await auth_app_client.post("/auth/signup", json=create_signup_request())

        assert response.status_code == 429
        assert "Retry-After" in response.headers


class TestSignupAbuseProtection:
    """Rate limit, captcha, and email-domain blocklist on /auth/signup."""

    @pytest.mark.asyncio
    async def test_signup_rate_limited_per_hour(
        self, auth_app_client: AsyncClient, mock_email_service
    ):
        for _ in range(5):
            response = await auth_app_client.post("/auth/signup", json=create_signup_request())
            assert response.status_code in (201, 409)

        response = await auth_app_client.post("/auth/signup", json=create_signup_request())
        assert response.status_code == 429
        assert "Retry-After" in response.headers

    @pytest.mark.asyncio
    async def test_signup_rate_limited_per_day(
        self, auth_app_client: AsyncClient, mock_email_service, monkeypatch
    ):
        from serving.utils import signup_rate_limit

        # Space attempts 1000s apart: that's > 3600s / per_hour (720s for a
        # 5/hour budget), so each rolling hour window holds < per_hour
        # attempts and the per-day limit is what eventually trips.
        base = signup_rate_limit._now()
        spacing = 1000
        offsets = iter([base + i * spacing for i in range(20)])
        monkeypatch.setattr(signup_rate_limit, "_now", lambda: next(offsets))

        for _ in range(10):
            response = await auth_app_client.post("/auth/signup", json=create_signup_request())
            assert response.status_code in (201, 409)

        response = await auth_app_client.post("/auth/signup", json=create_signup_request())
        assert response.status_code == 429
        assert response.headers.get("Retry-After") == "86400"

    @pytest.mark.asyncio
    async def test_signup_blocked_domain_example_com(self, auth_app_client: AsyncClient):
        signup_data = create_signup_request(email="someone@example.com")
        response = await auth_app_client.post("/auth/signup", json=signup_data)
        assert response.status_code == 400
        detail = response.json()["detail"].lower()
        assert "domain" in detail
        assert "example.com" not in detail

    @pytest.mark.asyncio
    async def test_signup_blocked_reserved_tld_test(self, auth_app_client: AsyncClient):
        # Pydantic's EmailStr already rejects RFC-2606 reserved TLDs at the
        # validation layer (HTTP 422). The blocklist is defense-in-depth: even
        # if Pydantic relaxes, the helper must reject these directly.
        from serving.utils.email_blocklist import is_email_domain_blocked

        assert is_email_domain_blocked("foo@bar.test")
        assert is_email_domain_blocked("foo@bar.example")
        assert is_email_domain_blocked("foo@bar.invalid")
        assert is_email_domain_blocked("foo@bar.localhost")

        signup_data = create_signup_request(email="foo@bar.test")
        response = await auth_app_client.post("/auth/signup", json=signup_data)
        assert response.status_code in (400, 422)

    @pytest.mark.asyncio
    async def test_signup_turnstile_missing_when_required(
        self, auth_app_client: AsyncClient, monkeypatch
    ):
        monkeypatch.setenv("TURNSTILE_SECRET_KEY", "test-secret")
        signup_data = create_signup_request()
        response = await auth_app_client.post("/auth/signup", json=signup_data)
        assert response.status_code == 400
        assert "captcha" in response.json()["detail"].lower()

    @pytest.mark.asyncio
    async def test_signup_turnstile_valid(
        self,
        auth_app_client: AsyncClient,
        mock_email_service,
        monkeypatch,
    ):
        monkeypatch.setenv("TURNSTILE_SECRET_KEY", "test-secret")

        async def fake_verify(token, remote_ip):
            return token == "valid-token"

        monkeypatch.setattr(
            "serving.servers.routers.auth_routes.verify_turnstile_token", fake_verify
        )

        signup_data = create_signup_request()
        signup_data["turnstile_token"] = "valid-token"
        response = await auth_app_client.post("/auth/signup", json=signup_data)
        assert response.status_code == 201


class TestLogin:
    """Test user login endpoint."""

    @pytest.mark.asyncio
    async def test_login_success(self, auth_app_client: AsyncClient, test_user):
        """Test successful login."""
        response = await auth_app_client.post(
            "/auth/login",
            json={
                "email": test_user["email"],
                "password": test_user["password"],
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert "access_token" in data
        assert data["user"]["email"] == test_user["email"].lower()

    @pytest.mark.asyncio
    async def test_login_revokes_the_session_its_cookie_replaces(
        self, auth_app_client: AsyncClient, test_user
    ):
        """Signing in again overwrites the refresh cookie; the old session must die with it."""
        credentials = {"email": test_user["email"], "password": test_user["password"]}
        first = await auth_app_client.post("/auth/login", json=credentials)
        first_refresh = first.cookies.get("refresh_token")
        assert first_refresh

        # One copy of the cookie, as a browser sends it: the client's jar keeps
        # another, and a session cookie sent twice is refused.
        auth_app_client.cookies.clear()
        second = await auth_app_client.post(
            "/auth/login", json=credentials, cookies={"refresh_token": first_refresh}
        )
        assert second.status_code == 200
        second_refresh = second.cookies.get("refresh_token")
        assert second_refresh and second_refresh != first_refresh

        auth_app_client.cookies.clear()
        stale = await auth_app_client.post(
            "/auth/refresh", cookies={"refresh_token": first_refresh}
        )
        assert stale.status_code == 401
        auth_app_client.cookies.clear()
        current = await auth_app_client.post(
            "/auth/refresh", cookies={"refresh_token": second_refresh}
        )
        assert current.status_code == 200

    @pytest.mark.asyncio
    async def test_failed_login_keeps_the_previous_session(
        self, auth_app_client: AsyncClient, test_user
    ):
        """A sign-in that fails sets no cookie, so it must not revoke the one in place."""
        first = await auth_app_client.post(
            "/auth/login",
            json={"email": test_user["email"], "password": test_user["password"]},
        )
        first_refresh = first.cookies.get("refresh_token")

        # One copy of the cookie, as a browser sends it: the client's jar keeps
        # another, and a session cookie sent twice is refused.
        auth_app_client.cookies.clear()
        failed = await auth_app_client.post(
            "/auth/login",
            json={"email": test_user["email"], "password": "WrongPassword123!"},
            cookies={"refresh_token": first_refresh},
        )
        assert failed.status_code == 401

        still_valid = await auth_app_client.post(
            "/auth/refresh", cookies={"refresh_token": first_refresh}
        )
        assert still_valid.status_code == 200

    @pytest.mark.asyncio
    async def test_login_wrong_password(self, auth_app_client: AsyncClient, test_user):
        """Test login with wrong password fails."""
        response = await auth_app_client.post(
            "/auth/login",
            json={
                "email": test_user["email"],
                "password": "WrongPassword123!",
            },
        )

        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_login_nonexistent_user(self, auth_app_client: AsyncClient):
        """Test login with nonexistent user fails."""
        response = await auth_app_client.post(
            "/auth/login",
            json={
                "email": "nonexistent@example.com",
                "password": "SomePassword123!",
            },
        )

        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_login_inactive_user(self, auth_app_client: AsyncClient, auth_backend, test_user):
        """Test login with inactive user fails."""
        operational_store, _, _, _ = auth_backend
        await operational_store.update_user_fields(test_user["id"], status="suspended")

        response = await auth_app_client.post(
            "/auth/login",
            json={
                "email": test_user["email"],
                "password": test_user["password"],
            },
        )

        assert response.status_code == 403  # Forbidden for suspended account


class TestLoginAbuseProtection:
    """Per-account and per-IP rate limits on /auth/login."""

    @pytest.mark.asyncio
    async def test_login_rate_limited_per_email(self, auth_app_client: AsyncClient, test_user):
        """The per-account-per-address bucket trips after `login_rate_limit_per_15min`.

        Default is 5: after 5 wrong-password attempts within 15 minutes, a
        6th attempt against the same email from the same address (every
        request here comes from the test client's) returns 429 with
        Retry-After.
        """
        for _ in range(5):
            response = await auth_app_client.post(
                "/auth/login",
                json={"email": test_user["email"], "password": "WrongPassword123!"},
            )
            assert response.status_code == 401

        response = await auth_app_client.post(
            "/auth/login",
            json={"email": test_user["email"], "password": "WrongPassword123!"},
        )
        assert response.status_code == 429
        assert "Retry-After" in response.headers

    @pytest.mark.asyncio
    async def test_login_rate_limited_per_ip(self, auth_test_app):
        """Per-IP bucket trips at `login_rate_limit_per_hour_per_ip`.

        Vary the email each attempt so neither per-account bucket can trip;
        the per-IP limit (default 20) must be the gating factor. The client
        connects from a public address: only a resolved one is counted per IP.
        """
        from httpx import ASGITransport

        transport = ASGITransport(app=auth_test_app, client=("8.8.8.8", 1234))
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            for i in range(20):
                response = await client.post(
                    "/auth/login",
                    json={
                        "email": f"unique-{i}@example.com",
                        "password": "AnyPassword123!",
                    },
                )
                assert response.status_code in (401, 403)

            response = await client.post(
                "/auth/login",
                json={"email": "next@example.com", "password": "AnyPassword123!"},
            )
        assert response.status_code == 429
        assert response.headers.get("Retry-After") == "3600"

    @pytest.mark.asyncio
    async def test_unresolved_clients_are_not_limited_as_one_address(
        self, auth_app_client: AsyncClient, test_user
    ):
        """The test client connects from loopback, which reads as "unknown"."""
        for i in range(25):
            response = await auth_app_client.post(
                "/auth/login",
                json={"email": f"unique-{i}@example.com", "password": "AnyPassword123!"},
            )
            assert response.status_code in (401, 403)

        response = await auth_app_client.post(
            "/auth/login",
            json={"email": test_user["email"], "password": test_user["password"]},
        )
        assert response.status_code == 200, response.text


class TestLogout:
    """Test user logout endpoint."""

    @pytest.mark.asyncio
    async def test_logout_success(self, auth_app_client: AsyncClient, test_user):
        """Test successful logout."""
        # Sign in for the session cookie and an access token of that session.
        login_response = await auth_app_client.post(
            "/auth/login",
            json={
                "email": test_user["email"],
                "password": test_user["password"],
            },
        )
        refresh_token = login_response.cookies.get("refresh_token")
        headers = {"Authorization": f"Bearer {login_response.json()['access_token']}"}

        # One copy of the cookie, as a browser sends it: the client's jar keeps
        # another, and a session cookie sent twice is refused.
        auth_app_client.cookies.clear()
        # Logout
        response = await auth_app_client.post(
            "/auth/logout", headers=headers, cookies={"refresh_token": refresh_token}
        )

        assert response.status_code == 200
        data = response.json()
        assert "logged out" in data["message"].lower()

    @pytest.mark.asyncio
    async def test_the_tokens_of_an_ended_session_are_refused(
        self, auth_app_client: AsyncClient, test_user, auth_headers
    ):
        """A session's access tokens stop with the session, not when they expire.

        Signing in again on the same browser (this client keeps its cookie)
        replaces the session ``auth_headers`` came from, and revokes it; signing
        out ends the new one.
        """
        login_response = await auth_app_client.post(
            "/auth/login",
            json={"email": test_user["email"], "password": test_user["password"]},
        )
        assert login_response.status_code == 200
        current = {"Authorization": f"Bearer {login_response.json()['access_token']}"}

        replaced = await auth_app_client.get("/user/me", headers=auth_headers)
        assert replaced.status_code == 401
        assert replaced.json()["detail"] == "This session has ended. Please login again."
        assert (await auth_app_client.get("/user/me", headers=current)).status_code == 200

        assert (await auth_app_client.post("/auth/logout", headers=current)).status_code == 200
        assert (await auth_app_client.get("/user/me", headers=current)).status_code == 401

    @pytest.mark.asyncio
    async def test_logout_without_auth(self, auth_app_client: AsyncClient):
        """Test logout without authentication fails."""
        response = await auth_app_client.post("/auth/logout")

        assert response.status_code == 401


class TestRefreshToken:
    """Test token refresh endpoint."""

    @pytest.mark.asyncio
    async def test_refresh_success(self, auth_app_client: AsyncClient, test_user):
        """Test successful token refresh."""
        # Login to get refresh token
        login_response = await auth_app_client.post(
            "/auth/login",
            json={
                "email": test_user["email"],
                "password": test_user["password"],
            },
        )
        refresh_token = login_response.cookies.get("refresh_token")

        # One copy of the cookie, as a browser sends it: the client's jar keeps
        # another, and a session cookie sent twice is refused.
        auth_app_client.cookies.clear()
        # Refresh
        response = await auth_app_client.post(
            "/auth/refresh", cookies={"refresh_token": refresh_token}
        )

        assert response.status_code == 200
        data = response.json()
        assert "access_token" in data

    @pytest.mark.asyncio
    async def test_deployment_scoped_refresh_cookie_name(
        self,
        auth_app_client: AsyncClient,
        test_user,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """A side-by-side localhost deployment can isolate its session cookie."""
        cookie_name = "hybridinference_example_refresh"
        monkeypatch.setattr(
            settings_module.settings,
            "refresh_token_cookie_name",
            cookie_name,
        )
        login_response = await auth_app_client.post(
            "/auth/login",
            json={
                "email": test_user["email"],
                "password": test_user["password"],
            },
        )
        refresh_token = login_response.cookies.get(cookie_name)
        assert refresh_token
        assert login_response.cookies.get("refresh_token") is None

        auth_app_client.cookies.clear()
        wrong_name = await auth_app_client.post(
            "/auth/refresh",
            cookies={"refresh_token": refresh_token},
        )
        assert wrong_name.status_code == 401

        response = await auth_app_client.post(
            "/auth/refresh",
            cookies={cookie_name: refresh_token},
        )
        assert response.status_code == 200
        assert response.cookies.get(cookie_name)

    @pytest.mark.asyncio
    async def test_refresh_rotates_cookie(self, auth_app_client: AsyncClient, test_user):
        """Refresh must mint a NEW refresh-token cookie and invalidate the old.

        Token rotation is the mitigation against a stolen refresh token:
        once the legitimate client refreshes, the attacker's copy stops
        working (because the stored hash has changed in op_store).
        """
        login_response = await auth_app_client.post(
            "/auth/login",
            json={"email": test_user["email"], "password": test_user["password"]},
        )
        original_refresh = login_response.cookies.get("refresh_token")
        assert original_refresh

        # One copy of the cookie, as a browser sends it: the client's jar keeps
        # another, and a session cookie sent twice is refused.
        auth_app_client.cookies.clear()
        # First refresh: should rotate.
        first_refresh_response = await auth_app_client.post(
            "/auth/refresh", cookies={"refresh_token": original_refresh}
        )
        assert first_refresh_response.status_code == 200
        rotated_refresh = first_refresh_response.cookies.get("refresh_token")
        assert rotated_refresh, "expected new refresh_token cookie on /auth/refresh"
        assert rotated_refresh != original_refresh, "refresh token was not rotated"

        # Original refresh token must no longer be accepted.
        auth_app_client.cookies.clear()
        replay_response = await auth_app_client.post(
            "/auth/refresh", cookies={"refresh_token": original_refresh}
        )
        assert replay_response.status_code == 401

        # New refresh token still works.
        auth_app_client.cookies.clear()
        followup_response = await auth_app_client.post(
            "/auth/refresh", cookies={"refresh_token": rotated_refresh}
        )
        assert followup_response.status_code == 200

    @pytest.mark.asyncio
    async def test_refresh_without_token(self, auth_app_client: AsyncClient):
        """Test refresh without token fails."""
        response = await auth_app_client.post("/auth/refresh")

        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_refresh_invalid_token(self, auth_app_client: AsyncClient):
        """Test refresh with invalid token fails."""
        response = await auth_app_client.post(
            "/auth/refresh", cookies={"refresh_token": "invalid-token"}
        )

        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_refresh_revoked_session(
        self, auth_app_client: AsyncClient, test_user, auth_backend
    ):
        """Test refresh with revoked session fails."""
        operational_store, _, _, _ = auth_backend

        # Login
        login_response = await auth_app_client.post(
            "/auth/login",
            json={
                "email": test_user["email"],
                "password": test_user["password"],
            },
        )
        refresh_token = login_response.cookies.get("refresh_token")

        # Revoke all sessions for the user
        await operational_store.delete_user_sessions(test_user["id"])

        # One copy of the cookie, as a browser sends it: the client's jar keeps
        # another, and a session cookie sent twice is refused.
        auth_app_client.cookies.clear()
        # Try to refresh
        response = await auth_app_client.post(
            "/auth/refresh", cookies={"refresh_token": refresh_token}
        )

        assert response.status_code == 401


class TestRoleBootstrap:
    """Test bootstrap promotion from ADMIN_EMAILS."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("role", "role_after"),
        [
            pytest.param("free", "admin", id="promotes-a-free-user-to-admin"),
            # An explicitly assigned non-free role is not overwritten.
            pytest.param("internal", "internal", id="does-not-repromote-a-non-free-user"),
        ],
    )
    async def test_login_bootstrap(
        self,
        auth_app_client: AsyncClient,
        auth_backend,
        auth_test_user,
        monkeypatch,
        role: str,
        role_after: str,
    ) -> None:
        operational_store, _, _, _ = auth_backend
        monkeypatch.setattr(settings_module.settings, "admin_emails", auth_test_user["email"])
        await _set_user_role(operational_store, auth_test_user["id"], role)

        response = await auth_app_client.post(
            "/auth/login",
            json={
                "email": auth_test_user["email"],
                "password": auth_test_user["password"],
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["user"]["role"] == role_after
        assert data["user"]["is_admin"] is (role_after == "admin")
        assert await _get_user_role(operational_store, auth_test_user["id"]) == role_after
        assert await _promotions(operational_store, auth_test_user["id"]) == (
            [_promotion(auth_test_user, "sign_in")] if role_after == "admin" else []
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("role", "role_after"),
        [
            pytest.param("free", "admin", id="promotes-a-free-user-to-admin"),
            # An explicitly assigned non-free role is not overwritten.
            pytest.param("internal", "internal", id="does-not-repromote-a-non-free-user"),
        ],
    )
    async def test_refresh_bootstrap(
        self,
        auth_app_client: AsyncClient,
        auth_backend,
        auth_test_user,
        monkeypatch,
        role: str,
        role_after: str,
    ) -> None:
        operational_store, _, _, _ = auth_backend
        monkeypatch.setattr(settings_module.settings, "admin_emails", auth_test_user["email"])
        await _set_user_role(operational_store, auth_test_user["id"], role)
        refresh_token, _sid = await sign_in_on_new_browser(operational_store, auth_test_user["id"])

        response = await auth_app_client.post(
            "/auth/refresh",
            cookies={"refresh_token": refresh_token},
        )

        assert response.status_code == 200
        assert await _get_user_role(operational_store, auth_test_user["id"]) == role_after
        assert await _promotions(operational_store, auth_test_user["id"]) == (
            [_promotion(auth_test_user, "token")] if role_after == "admin" else []
        )

        me_response = await auth_app_client.get(
            "/user/me",
            headers={"Authorization": f"Bearer {response.json()['access_token']}"},
        )
        assert me_response.status_code == 200
        assert me_response.json()["role"] == role_after
        assert me_response.json()["is_admin"] is (role_after == "admin")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["sign-in", "refresh"])
    async def test_bootstrap_leaves_a_role_given_after_the_account_was_read(
        self,
        auth_app_client: AsyncClient,
        auth_backend,
        auth_test_user,
        monkeypatch,
        path,
    ) -> None:
        """A role an administrator gives between the read and the write stays.

        The route read the account listed and at ``free``; the write decides
        again, so it neither overwrites the role nor records a promotion.
        """
        operational_store, _, _, _ = auth_backend
        user_id = auth_test_user["id"]
        monkeypatch.setattr(settings_module.settings, "admin_emails", auth_test_user["email"])
        await _set_user_role(operational_store, user_id, "free")
        write = operational_store.promote_listed_account

        async def an_administrator_acts_first(*args, **kwargs):
            await _set_user_role(operational_store, user_id, "internal")
            return await write(*args, **kwargs)

        monkeypatch.setattr(
            operational_store, "promote_listed_account", an_administrator_acts_first
        )

        if path == "sign-in":
            response = await auth_app_client.post(
                "/auth/login",
                json={"email": auth_test_user["email"], "password": auth_test_user["password"]},
            )
        else:
            refresh_token, _sid = await sign_in_on_new_browser(operational_store, user_id)
            response = await auth_app_client.post(
                "/auth/refresh", cookies={"refresh_token": refresh_token}
            )

        assert response.status_code == 200, response.text
        # The token is not an administrator's: it carries the role given, which stays.
        claims = verify_access_token(response.json()["access_token"])
        assert (claims["role"], claims.get("is_admin", False)) == ("internal", False)
        assert await _get_user_role(operational_store, user_id) == "internal"
        assert await _promotions(operational_store, user_id) == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["sign-in", "refresh"])
    async def test_bootstrap_signs_in_an_account_another_request_raised_first_as_admin(
        self,
        auth_app_client: AsyncClient,
        auth_backend,
        auth_test_user,
        monkeypatch,
        path,
    ) -> None:
        """A promotion that lands between the read and the write is the one recorded.

        The route read the account listed and at ``free``, and another sign-in
        raised it before this write: this write finds nothing to raise and
        records nothing, and the token carries the role the account holds.
        """
        operational_store, _, _, _ = auth_backend
        user_id = auth_test_user["id"]
        monkeypatch.setattr(settings_module.settings, "admin_emails", auth_test_user["email"])
        await _set_user_role(operational_store, user_id, "free")
        write = operational_store.promote_listed_account

        async def another_sign_in_raises_it_first(*args, **kwargs):
            assert await write(*args, **{**kwargs, "trigger": "startup"})
            return await write(*args, **kwargs)

        monkeypatch.setattr(
            operational_store, "promote_listed_account", another_sign_in_raises_it_first
        )

        if path == "sign-in":
            response = await auth_app_client.post(
                "/auth/login",
                json={"email": auth_test_user["email"], "password": auth_test_user["password"]},
            )
        else:
            refresh_token, _sid = await sign_in_on_new_browser(operational_store, user_id)
            response = await auth_app_client.post(
                "/auth/refresh", cookies={"refresh_token": refresh_token}
            )

        assert response.status_code == 200, response.text
        claims = verify_access_token(response.json()["access_token"])
        assert (claims["role"], claims.get("is_admin", False)) == ("admin", True)
        assert await _get_user_role(operational_store, user_id) == "admin"
        # One promotion, the other request's: this one recorded none.
        promotions = await _promotions(operational_store, user_id)
        assert [details["trigger"] for *_, details in promotions] == ["startup"]


class TestEmailVerification:
    """Test email verification endpoint."""

    @pytest.mark.asyncio
    async def test_verify_email_success(
        self, auth_app_client: AsyncClient, test_user, auth_backend
    ):
        """Test successful email verification."""
        import secrets

        operational_store, _, _, _ = auth_backend

        token = secrets.token_urlsafe(32)
        expires_at = datetime.now(UTC) + timedelta(hours=24)

        # Mark user as unverified
        await operational_store.update_user_fields(test_user["id"], email_verified=False)

        # Insert verification token
        await operational_store.create_verification_token(
            token_hash=hash_link_token(token),
            user_id=test_user["id"],
            expires_at=expires_at,
        )

        # Verify email
        response = await auth_app_client.get(f"/auth/verify-email?token={token}")

        assert response.status_code == 200

        # Check user is verified
        user = await operational_store.get_user_by_id(test_user["id"])
        assert user["email_verified"] is True or user["email_verified"] == 1

    @pytest.mark.asyncio
    async def test_confirming_a_pending_email_binds_it_through_the_cached_store(
        self, auth_app_client: AsyncClient, test_user, auth_headers, auth_backend, monkeypatch
    ):
        """Confirming an email change binds it, uses the token and tells the old address.

        Opening the link changes nothing; the account confirms it, signed in.
        Through ``CachedOperationalStore``, as in production: the route tests
        mock the store, and the cache layer's bind once raised after the
        database had already changed, so the link answered 500, stayed unused
        and the old address was never told.
        """
        import secrets

        from serving.servers.routers import auth_routes

        operational_store, _, _, _ = auth_backend
        notices: list[tuple[str, str]] = []

        async def _notice(previous: str, current: str) -> None:
            notices.append((previous, current))

        monkeypatch.setattr(auth_routes, "send_email_changed_email", _notice)
        previous_email = (await operational_store.get_user_by_id(test_user["id"]))["email"]
        new_email = f"moved-{secrets.token_hex(4)}@example.com"
        token = secrets.token_urlsafe(32)
        await operational_store.create_verification_token(
            token_hash=hash_link_token(token),
            user_id=test_user["id"],
            expires_at=datetime.now(UTC) + timedelta(hours=24),
            pending_email=new_email,
        )

        opened = await auth_app_client.get(f"/auth/verify-email?token={token}")
        assert opened.status_code == 200, opened.text
        assert (opened.json()["email_verified"], opened.json()["bind"]["email"]) == (
            False,
            new_email,
        )
        assert (await operational_store.get_user_by_id(test_user["id"]))["email"] == previous_email

        response = await auth_app_client.post(
            "/auth/email/bind/confirm", json={"token": token}, headers=auth_headers
        )

        assert response.status_code == 200, response.text
        user = await operational_store.get_user_by_id(test_user["id"])
        assert user["email"] == new_email
        assert notices == [(previous_email, new_email)]
        # The link is spent: opened again, it is the "already verified" answer.
        again = await auth_app_client.get(f"/auth/verify-email?token={token}")
        assert again.status_code == 200
        assert "already been verified" in again.json()["message"]

    @pytest.mark.asyncio
    async def test_verify_email_invalid_token(self, auth_app_client: AsyncClient):
        """Test email verification with invalid token fails."""
        response = await auth_app_client.get("/auth/verify-email?token=invalid-token")

        assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_verify_email_expired_token(
        self, auth_app_client: AsyncClient, test_user, auth_backend
    ):
        """Test email verification with expired token fails."""
        import secrets

        operational_store, _, _, _ = auth_backend

        token = secrets.token_urlsafe(32)
        expires_at = datetime.now(UTC) - timedelta(hours=1)  # Expired

        await operational_store.create_verification_token(
            token_hash=hash_link_token(token),
            user_id=test_user["id"],
            expires_at=expires_at,
        )

        response = await auth_app_client.get(f"/auth/verify-email?token={token}")

        assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_verify_email_used_token_is_idempotent(
        self, auth_app_client: AsyncClient, test_user, auth_backend
    ):
        """Test email verification with already used token succeeds."""
        import secrets

        operational_store, _, _, _ = auth_backend

        token = secrets.token_urlsafe(32)
        expires_at = datetime.now(UTC) + timedelta(hours=24)

        await operational_store.create_verification_token(
            token_hash=hash_link_token(token),
            user_id=test_user["id"],
            expires_at=expires_at,
        )

        # Mark as used
        await operational_store.mark_verification_used(hash_link_token(token))

        response = await auth_app_client.get(f"/auth/verify-email?token={token}")

        assert response.status_code == 200
        assert response.json()["email_verified"] is True

    @pytest.mark.asyncio
    async def test_verify_email_used_token_repairs_unverified_user(
        self, auth_app_client: AsyncClient, test_user, auth_backend
    ):
        """Regression: a used token should not leave the user stuck unverified."""
        import secrets

        operational_store, _, _, _ = auth_backend

        token = secrets.token_urlsafe(32)
        expires_at = datetime.now(UTC) + timedelta(hours=24)

        await operational_store.update_user_fields(test_user["id"], email_verified=False)
        await operational_store.create_verification_token(
            token_hash=hash_link_token(token),
            user_id=test_user["id"],
            expires_at=expires_at,
        )
        await operational_store.mark_verification_used(hash_link_token(token))

        response = await auth_app_client.get(f"/auth/verify-email?token={token}")

        assert response.status_code == 200
        assert response.json()["email_verified"] is True
        user = await operational_store.get_user_by_id(test_user["id"])
        assert user["email_verified"] is True or user["email_verified"] == 1


class TestAuthFlow:
    """Test complete authentication flows."""

    @pytest.mark.asyncio
    async def test_complete_signup_login_flow(
        self, auth_app_client: AsyncClient, mock_email_service
    ):
        """Test complete signup -> login flow."""
        signup_data = create_signup_request()

        # Signup
        signup_response = await auth_app_client.post("/auth/signup", json=signup_data)
        assert signup_response.status_code == 201

        # Login
        login_response = await auth_app_client.post(
            "/auth/login",
            json={
                "email": signup_data["email"],
                "password": signup_data["password"],
            },
        )
        assert login_response.status_code == 200
        data = login_response.json()
        assert "access_token" in data

    @pytest.mark.asyncio
    async def test_login_refresh_flow(self, auth_app_client: AsyncClient, test_user):
        """Test login -> refresh -> access flow."""
        # Login
        login_response = await auth_app_client.post(
            "/auth/login",
            json={
                "email": test_user["email"],
                "password": test_user["password"],
            },
        )
        assert login_response.status_code == 200
        refresh_token = login_response.cookies.get("refresh_token")

        # One copy of the cookie, as a browser sends it: the client's jar keeps
        # another, and a session cookie sent twice is refused.
        auth_app_client.cookies.clear()
        # Refresh
        refresh_response = await auth_app_client.post(
            "/auth/refresh", cookies={"refresh_token": refresh_token}
        )
        assert refresh_response.status_code == 200

        # Access protected endpoint with new token
        new_token = refresh_response.json()["access_token"]
        me_response = await auth_app_client.get(
            "/user/me", headers={"Authorization": f"Bearer {new_token}"}
        )
        assert me_response.status_code == 200
