"""Integration tests for the signup flow with domain allowlist and join codes.

Covers the four spec scenarios plus disposable-domain precedence:

- Empty allowlist → ``active``.
- Allowlisted exact domain → ``active``.
- Allowlisted wildcard match → ``active``.
- Non-listed domain → ``pending_approval`` and admin notify email sent.
- Disposable-domain blocklist precedes allowlist.

And, for a sign-up with a join code: what it opens (approval, the per-client
limit) and what it does not.
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from httpx import AsyncClient

from serving.auth.join_codes import generate_join_code, hash_join_code
from serving.auth.signup_policy import invalidate_allowlist_cache
from serving.config.settings import get_settings
from serving.utils.signup_rate_limit import JOIN_CODE_GUESSES_PER_HOUR
from tests.fixtures.auth_factories import create_signup_request

pytest_plugins = ["tests.fixtures.auth_backend"]
pytestmark = pytest.mark.dbtest


@pytest.fixture(autouse=True)
def _reset_allowlist_cache():
    invalidate_allowlist_cache()
    yield
    invalidate_allowlist_cache()


async def _add_domain(op_store, domain: str, *, is_wildcard: bool = False) -> None:
    """Insert an allowlist row directly via the store."""
    await op_store.add_signup_allowed_domain(
        domain=domain,
        is_wildcard=is_wildcard,
        created_by=None,
    )


async def _user_status(op_store, email: str) -> str:
    user = await op_store.get_user_by_email(email)
    assert user is not None, f"user {email} not created"
    return user["status"]


class TestSignupAllowlist:
    """Validate that signup status reflects the allowlist policy."""

    @pytest.mark.asyncio
    async def test_empty_allowlist_auto_approves(
        self,
        auth_app_client: AsyncClient,
        auth_app_services,
        clean_auth_tables,
        mock_email_service,
    ):
        # Use a non-blocklisted domain (RFC-2606 reserves .example, .test,
        # .invalid, .localhost). anything-domain.io is safe.
        signup_data = create_signup_request(email="alice@anything-domain.io")
        response = await auth_app_client.post("/auth/signup", json=signup_data)
        assert response.status_code == 201
        op_store = auth_app_services.operational_store
        assert await _user_status(op_store, signup_data["email"]) == "active"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("is_wildcard", "email"),
        [
            pytest.param(False, "bob@trusted-corp.io", id="exact-match"),
            pytest.param(True, "carol@team.trusted-corp.io", id="wildcard-match"),
        ],
    )
    async def test_a_listed_domain_auto_approves(
        self,
        auth_app_client: AsyncClient,
        auth_app_services,
        clean_auth_tables,
        mock_email_service,
        is_wildcard: bool,
        email: str,
    ):
        op_store = auth_app_services.operational_store
        await _add_domain(op_store, "trusted-corp.io", is_wildcard=is_wildcard)
        invalidate_allowlist_cache()

        signup_data = create_signup_request(email=email)
        response = await auth_app_client.post("/auth/signup", json=signup_data)
        assert response.status_code == 201
        assert await _user_status(op_store, email) == "active"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("settings", "sent_to"),
        [
            pytest.param(
                {"admin_emails": "admin@trusted-corp.io"},
                ["admin@trusted-corp.io"],
                id="emails-the-admin",
            ),
            # The runtime settings singleton is reset to None between tests
            # (tests/conftest.py) and auth_app_services never initializes it,
            # so signup() falls back to settings.signup_admin_notify_enabled.
            pytest.param(
                {"admin_emails": "admin@trusted-corp.io", "signup_admin_notify_enabled": False},
                [],
                id="admin-notify-disabled-suppresses-email",
            ),
            # admin_emails still controls who is an admin, but the notification
            # recipient list is narrowed via signup_notify_emails.
            pytest.param(
                {
                    "admin_emails": "murphy@trusted-corp.io,haoran@trusted-corp.io,peter@trusted-corp.io",
                    "signup_notify_emails": "peter@trusted-corp.io",
                },
                ["peter@trusted-corp.io"],
                id="signup-notify-emails-overrides-admin-emails",
            ),
        ],
    )
    async def test_non_listed_domain_is_pending_and_notifies(
        self,
        auth_app_client: AsyncClient,
        auth_app_services,
        clean_auth_tables,
        monkeypatch,
        settings: dict,
        sent_to: list[str],
    ):
        op_store = auth_app_services.operational_store
        await _add_domain(op_store, "trusted-corp.io", is_wildcard=False)
        invalidate_allowlist_cache()

        # Pydantic settings cache env at import time, so patching env vars here
        # has no effect; patch the resolved values instead.
        from serving.config.settings import get_settings

        for name, value in settings.items():
            monkeypatch.setattr(get_settings(), name, value)

        notified: list[str] = []

        def _capture(to_email, user_email, user_name, user_id, use_case=None):
            notified.append(to_email)
            return True

        # Patch the import site used by signup_policy (function reference,
        # not the source module) and force is_email_enabled() to True.
        with (
            patch(
                "serving.auth.signup_policy.send_new_registration_admin_email",
                side_effect=_capture,
            ),
            patch("serving.auth.signup_policy.is_email_enabled", return_value=True),
        ):
            signup_data = create_signup_request(email="dan@outside-vendor.net")
            response = await auth_app_client.post("/auth/signup", json=signup_data)
            assert response.status_code == 201

        assert await _user_status(op_store, "dan@outside-vendor.net") == "pending_approval"
        # BackgroundTasks runs synchronously when no real ASGI worker is in
        # play (httpx test client awaits them after response).
        assert notified == sent_to

    @pytest.mark.asyncio
    async def test_pending_user_persists_signup_reason(
        self,
        auth_app_client: AsyncClient,
        auth_app_services,
        clean_auth_tables,
        mock_email_service,
    ):
        """The submitted use case is stored so admins can review pending users."""
        op_store = auth_app_services.operational_store
        await _add_domain(op_store, "trusted-corp.io", is_wildcard=False)
        invalidate_allowlist_cache()

        reason = "Research project on retrieval-augmented generation."
        signup_data = create_signup_request(email="erin@outside-vendor.net", use_case=reason)
        response = await auth_app_client.post("/auth/signup", json=signup_data)
        assert response.status_code == 201

        user = await op_store.get_user_by_email("erin@outside-vendor.net")
        assert user is not None
        assert user["status"] == "pending_approval"
        assert user["signup_reason"] == reason

    @pytest.mark.asyncio
    async def test_disposable_blocklist_precedes_allowlist(
        self,
        auth_app_client: AsyncClient,
        auth_app_services,
        clean_auth_tables,
        mock_email_service,
    ):
        op_store = auth_app_services.operational_store
        # Even if an admin foot-guns example.com onto the allowlist, the
        # blocklist runs first and rejects with 400.
        await _add_domain(op_store, "example.com", is_wildcard=False)
        invalidate_allowlist_cache()

        signup_data = create_signup_request(email="eve@example.com")
        response = await auth_app_client.post("/auth/signup", json=signup_data)
        assert response.status_code == 400
        # User must not have been created.
        user = await op_store.get_user_by_email("eve@example.com")
        assert user is None


CLASS_TAG = "signup-class"


@pytest.fixture
async def join_store(auth_app_services, clean_auth_tables, mock_email_service):
    """The store, with a tag for a class and an allowlist that sends others to approval."""
    op_store = auth_app_services.operational_store
    await op_store.delete_user_tag(CLASS_TAG)
    await op_store.create_user_tag(CLASS_TAG, {"max_concurrent_requests": 2})
    await _add_domain(op_store, "trusted-corp.io")
    invalidate_allowlist_cache()
    yield op_store
    await op_store.delete_user_tag(CLASS_TAG)


async def _make_code(op_store, **fields) -> str:
    code = generate_join_code()
    values = {
        "label": "CS 101",
        "tag": CLASS_TAG,
        "email_domain": None,
        "max_uses": 5,
        "expires_at": datetime.now(UTC) + timedelta(days=1),
        "created_by": None,
        **fields,
    }
    await op_store.create_join_code(
        code_id=hash_join_code(code)[:26], code_hash=hash_join_code(code), **values
    )
    return code


async def _sign_up(client: AsyncClient, code: str | None, **fields):
    return await client.post("/auth/signup", json=create_signup_request(join_code=code, **fields))


@pytest.mark.asyncio
class TestSignupJoinCode:
    """A code an administrator made is a second way past approval."""

    async def test_a_code_approves_and_tags(self, auth_app_client, join_store):
        code = await _make_code(join_store)
        email = "ann@outside-vendor.net"

        # As a person types it: no case, no dashes.
        response = await _sign_up(auth_app_client, code.lower().replace("-", " "), email=email)

        assert response.status_code == 201, response.text
        assert response.json()["requires_approval"] is False
        user = await join_store.get_user_by_email(email)
        assert user["status"] == "active"
        assert user["role"] == "free"
        assert not user["email_verified"]
        assert await join_store.get_tags_for_users([user["id"]]) == {user["id"]: [CLASS_TAG]}
        (row,) = await join_store.list_join_codes()
        assert row["uses"] == 1
        _total, entries = await join_store.list_audit_log(target_user_id=user["id"])
        details = json.loads(next(e["details"] for e in entries if e["action"] == "create_user"))
        assert details["join_code"] == row["id"]
        assert details["tag"] == CLASS_TAG
        assert code not in str(entries)

    async def test_the_address_is_still_verified(self, auth_app_client, join_store, monkeypatch):
        monkeypatch.setattr(get_settings(), "signup_require_email_verification", True)
        code = await _make_code(join_store)
        signup = create_signup_request(join_code=code)
        with patch("serving.servers.routers.auth_routes.is_email_enabled", return_value=True):
            response = await auth_app_client.post("/auth/signup", json=signup)
        assert response.status_code == 201, response.text
        credentials = {"email": signup["email"], "password": signup["password"]}

        refused = await auth_app_client.post("/auth/login", json=credentials)
        assert refused.status_code == 403, refused.text

        user = await join_store.get_user_by_email(signup["email"])
        await join_store.mark_user_email_verified(user["id"])
        assert (await auth_app_client.post("/auth/login", json=credentials)).status_code == 200

    @pytest.mark.parametrize("why", ["unknown", "expired", "revoked", "used up"])
    async def test_a_code_that_does_not_work_refuses_the_sign_up(
        self, auth_app_client, join_store, why
    ):
        code = await _make_code(
            join_store,
            max_uses=1,
            expires_at=datetime.now(UTC) + timedelta(days=-1 if why == "expired" else 1),
        )
        if why == "unknown":
            code = generate_join_code()
        elif why == "revoked":
            await join_store.revoke_join_code(hash_join_code(code)[:26], revoked_by=None)
        elif why == "used up":
            assert (await _sign_up(auth_app_client, code)).status_code == 201

        response = await _sign_up(auth_app_client, code, email="late@trusted-corp.io")

        # One answer for them all, and no account waiting for approval instead.
        assert response.status_code == 400
        assert "join code does not work" in response.json()["detail"]
        assert await join_store.get_user_by_email("late@trusted-corp.io") is None

    async def test_two_sign_ups_racing_for_the_last_use(self, auth_app_client, join_store):
        code = await _make_code(join_store, max_uses=1)

        responses = await asyncio.gather(*(_sign_up(auth_app_client, code) for _ in range(4)))

        assert sorted(r.status_code for r in responses) == [201, 400, 400, 400]
        (row,) = await join_store.list_join_codes()
        assert row["uses"] == 1

    async def test_a_taken_address_uses_nothing_up(self, auth_app_client, join_store):
        code = await _make_code(join_store)
        email = "twice@outside-vendor.net"
        assert (await _sign_up(auth_app_client, code, email=email)).status_code == 201

        assert (await _sign_up(auth_app_client, code, email=email)).status_code == 409

        (row,) = await join_store.list_join_codes()
        assert row["uses"] == 1

    @pytest.mark.parametrize(
        ("rule", "email", "status"),
        [
            ("campus.edu", "a@campus.edu", 201),
            ("campus.edu", "a@cs.campus.edu", 400),
            ("*.campus.edu", "a@cs.campus.edu", 201),
            ("*.campus.edu", "a@campus.edu", 400),
            ("*.campus.edu", "a@not-campus.edu", 400),
        ],
    )
    async def test_a_code_may_take_one_domain_only(
        self, auth_app_client, join_store, rule, email, status
    ):
        code = await _make_code(join_store, email_domain=rule)
        response = await _sign_up(auth_app_client, code, email=email)
        assert response.status_code == status, response.text
        if status == 400:
            assert rule in response.json()["detail"]

    async def test_a_code_opens_neither_a_disposable_domain_nor_an_admin_address(
        self, auth_app_client, join_store, monkeypatch
    ):
        monkeypatch.setattr(get_settings(), "admin_emails", "boss@outside-vendor.net")
        code = await _make_code(join_store)

        disposable = await _sign_up(auth_app_client, code, email="eve@example.com")
        admin = await _sign_up(auth_app_client, code, email="boss@outside-vendor.net")

        assert (disposable.status_code, admin.status_code) == (400, 409)
        (row,) = await join_store.list_join_codes()
        assert row["uses"] == 0

    async def test_a_code_does_not_open_a_closed_sign_up(
        self, auth_app_client, join_store, monkeypatch
    ):
        monkeypatch.setattr(get_settings(), "signup_enabled", False)
        response = await _sign_up(auth_app_client, await _make_code(join_store))
        assert response.status_code == 403

    async def test_a_whole_class_signs_up_from_one_address(self, auth_app_client, join_store):
        """The per-client limit, five an hour by default, would stop a classroom."""
        code = await _make_code(join_store, max_uses=12)

        with_code = [(await _sign_up(auth_app_client, code)).status_code for _ in range(12)]
        # Nor does the class spend what the address may do without a code.
        without = [(await _sign_up(auth_app_client, None)).status_code for _ in range(6)]

        assert with_code == [201] * 12
        assert without == [201] * 5 + [429]

    async def test_wrong_codes_are_limited(self, auth_app_client, join_store):
        code = await _make_code(join_store)
        for _ in range(JOIN_CODE_GUESSES_PER_HOUR):
            wrong = await _sign_up(auth_app_client, generate_join_code())
            assert wrong.status_code == 400

        # Then even the right one is not looked up, so a guess learns nothing.
        refused = await _sign_up(auth_app_client, code)
        assert refused.status_code == 429
        assert refused.headers["Retry-After"] == "3600"
        assert (await _sign_up(auth_app_client, "  ")).status_code == 201

    async def test_an_ended_code_does_not_lock_the_class_out_of_the_next(
        self, auth_app_client, join_store
    ):
        """A room of students behind one address, still trying the code that ran out."""
        old = await _make_code(join_store, max_uses=1)
        assert (await _sign_up(auth_app_client, old)).status_code == 201
        for _ in range(JOIN_CODE_GUESSES_PER_HOUR + 1):
            assert (await _sign_up(auth_app_client, old)).status_code == 400

        new = await _make_code(join_store)
        assert (await _sign_up(auth_app_client, new)).status_code == 201

    async def test_an_entry_that_is_no_code_is_refused(self, auth_app_client, join_store):
        assert (await _sign_up(auth_app_client, "----")).status_code == 400
