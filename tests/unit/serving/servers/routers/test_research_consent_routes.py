"""Research consent through the API: sign-up refuses without it, sign-in asks for it.

While ``signup_research_consent`` is on, both ways to sign up refuse a request
without ``research_consent`` and record it with the account; ``/user/me`` tells
the console to ask an account that has not consented; and
``POST /user/research-consent`` records the consent.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient

from serving.auth import research_consent
from serving.auth.signup_policy import invalidate_allowlist_cache, invalidate_signup_policy_cache
from serving.config.distribution import get_distribution_config
from serving.config.runtime_settings import init_runtime_settings
from serving.config.settings import get_settings
from serving.schemas_auth import PhoneSignupRequest
from serving.servers.deps import get_current_user, get_operational_store
from serving.servers.middleware.exception_handler import install_exception_handlers
from serving.servers.routers import auth_routes, phone_auth_routes, site_config, user_routes
from tests.fixtures.auth_factories import create_signup_request

USER_ID = "u-1"
CONSENTED = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
CREATED = datetime(2026, 6, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _environment(monkeypatch, consent_policy):
    monkeypatch.setenv("SIGNUP_ENABLED", "true")
    monkeypatch.delenv("SIGNUP_RESEARCH_CONSENT", raising=False)
    get_settings.cache_clear()
    get_distribution_config.cache_clear()
    invalidate_allowlist_cache()
    invalidate_signup_policy_cache()
    yield
    invalidate_allowlist_cache()
    invalidate_signup_policy_cache()
    get_settings.cache_clear()


@pytest.fixture
def store() -> AsyncMock:
    store = AsyncMock()
    store.get_setting.return_value = None
    store.get_user_by_email.return_value = None
    store.signup_allowlist_is_empty.return_value = True
    return store


def _deployment_asks(store: AsyncMock, asks: bool) -> None:
    """Load the setting as an administrator's write in this process would."""
    init_runtime_settings(store).set_cached("signup_research_consent", asks)


# -- sign-up by email ------------------------------------------------------------


@pytest.fixture
async def signup_client(monkeypatch, store):
    monkeypatch.setattr(auth_routes, "is_email_enabled", lambda: False)
    monkeypatch.setattr(auth_routes, "log_admin_action", AsyncMock())
    monkeypatch.setattr(
        auth_routes, "check_and_record_signup", AsyncMock(return_value=(True, None))
    )
    monkeypatch.setattr(auth_routes, "verify_turnstile_token", AsyncMock(return_value=True))
    app = FastAPI()
    app.include_router(auth_routes.router)
    app.include_router(site_config.router)
    app.dependency_overrides[get_operational_store] = lambda: store
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def test_a_sign_up_without_research_consent_is_refused_while_it_is_asked(
    signup_client, store
):
    _deployment_asks(store, True)

    # The console is told to ask, and the server holds every client to it.
    features = (await signup_client.get("/site-config")).json()["features"]
    response = await signup_client.post("/auth/signup", json=create_signup_request())

    assert features["research_consent"] is True
    assert response.status_code == 400
    assert response.json()["detail"] == research_consent.signup_refusal()
    store.create_user.assert_not_awaited()


async def test_a_sign_up_with_research_consent_records_it(signup_client, store):
    _deployment_asks(store, True)

    response = await signup_client.post(
        "/auth/signup", json=create_signup_request(research_consent=True)
    )

    assert response.status_code == 201, response.text
    assert store.create_user.await_args.kwargs["signup_consent"] == "research"
    audit = auth_routes.log_admin_action.await_args.kwargs
    assert audit["details"]["signup_consent"] == "research"


@pytest.mark.parametrize("given", [True, False])
async def test_a_sign_up_records_the_terms_while_research_consent_is_not_asked(
    signup_client, store, given
):
    _deployment_asks(store, False)

    response = await signup_client.post(
        "/auth/signup", json=create_signup_request(research_consent=given)
    )

    assert response.status_code == 201, response.text
    assert store.create_user.await_args.kwargs["signup_consent"] == "terms"


async def test_the_terms_are_still_required_first(signup_client, store):
    _deployment_asks(store, True)

    response = await signup_client.post(
        "/auth/signup", json=create_signup_request(accepted_tos=False, research_consent=True)
    )

    assert response.status_code == 400
    assert "Terms of Service" in response.json()["detail"]
    store.create_user.assert_not_awaited()


# -- sign-up by phone ------------------------------------------------------------


@pytest.fixture
def phone_signup(monkeypatch, store):
    """``phone_auth_routes.phone_signup`` with SMS and every gate before consent open."""
    monkeypatch.setattr(phone_auth_routes, "is_sms_enabled", lambda: True)
    monkeypatch.setattr(phone_auth_routes, "is_public_signup_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(phone_auth_routes, "allowlist_is_empty", AsyncMock(return_value=True))
    monkeypatch.setattr(
        phone_auth_routes, "check_and_record_signup", AsyncMock(return_value=(True, None))
    )
    monkeypatch.setattr(phone_auth_routes, "log_admin_action", AsyncMock())
    monkeypatch.setattr(phone_auth_routes.settings, "signup_admin_notify_enabled", False)
    store.consume_phone_code.return_value = "ok"
    store.create_phone_user.return_value = True
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/auth/phone/signup",
            "headers": [],
            "client": ("127.0.0.1", 1),
        }
    )

    async def sign_up(**fields: Any):
        body = PhoneSignupRequest(
            phone="+8613800138000", code="123456", user_name="Tester", accepted_tos=True, **fields
        )
        return await phone_auth_routes.phone_signup(request, body, BackgroundTasks(), store)

    return sign_up


async def test_a_phone_sign_up_without_research_consent_is_refused_before_the_code_is_spent(
    phone_signup, store
):
    _deployment_asks(store, True)

    with pytest.raises(HTTPException) as refused:
        await phone_signup()

    assert refused.value.status_code == 400
    assert refused.value.detail == research_consent.signup_refusal()
    store.consume_phone_code.assert_not_awaited()
    store.create_phone_user.assert_not_awaited()


async def test_a_phone_sign_up_with_research_consent_records_it(phone_signup, store):
    _deployment_asks(store, True)

    await phone_signup(research_consent=True)

    assert store.create_phone_user.await_args.kwargs["signup_consent"] == "research"
    audit = phone_auth_routes.log_admin_action.await_args.kwargs
    assert audit["details"]["signup_consent"] == "research"


async def test_a_phone_sign_up_records_the_terms_while_research_consent_is_not_asked(
    phone_signup, store
):
    _deployment_asks(store, False)

    await phone_signup()

    assert store.create_phone_user.await_args.kwargs["signup_consent"] == "terms"


# -- signed in ------------------------------------------------------------------------


def _row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": USER_ID,
        "email": "a@example.edu",
        "login_name": None,
        "phone": None,
        "phone_verified": False,
        "password_hash": "hash",
        "user_name": "Ada",
        "role": "free",
        "status": "active",
        "email_verified": True,
        "created_at": CREATED,
        "last_login_at": None,
        "preferences": {},
        "signup_consent": None,
        "research_consent_at": None,
    }
    row.update(overrides)
    return row


@pytest.fixture
async def user_client(store):
    store.get_organization_membership.return_value = None
    store.get_user_avatar.return_value = None
    app = FastAPI()
    install_exception_handlers(app)
    app.include_router(user_routes.router)
    app.dependency_overrides[get_operational_store] = lambda: store
    app.dependency_overrides[get_current_user] = lambda: {
        "user_id": USER_ID,
        "email": "a@example.edu",
        "role": "free",
        "is_admin": False,
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def test_the_console_is_told_to_ask_an_account_without_consent(user_client, store):
    _deployment_asks(store, True)
    store.get_user_by_id.return_value = _row(signup_consent="terms")
    store.get_research_consent_at.return_value = None

    me = (await user_client.get("/user/me")).json()

    assert me["research_consent_required"] is True


async def test_an_account_that_consented_is_not_asked(user_client, store):
    _deployment_asks(store, True)
    store.get_user_by_id.return_value = _row(
        signup_consent="research", research_consent_at=CONSENTED
    )

    me = (await user_client.get("/user/me")).json()

    assert me["research_consent_required"] is False
    store.get_research_consent_at.assert_not_awaited()


async def test_no_account_is_asked_while_the_deployment_does_not_ask(user_client, store):
    _deployment_asks(store, False)
    store.get_user_by_id.return_value = _row()

    me = (await user_client.get("/user/me")).json()

    assert me["research_consent_required"] is False
    store.get_research_consent_at.assert_not_awaited()


async def test_accepting_records_the_consent_and_audits_it(user_client, store):
    _deployment_asks(store, True)
    store.record_research_consent.return_value = CONSENTED

    response = await user_client.post("/user/research-consent")

    assert response.status_code == 200, response.text
    assert response.json() == {"research_consent_at": "2026-12-02T10:00:00Z"}
    store.record_research_consent.assert_awaited_once_with(USER_ID)
    store.log_admin_action.assert_awaited_once()
    audit = store.log_admin_action.await_args.kwargs
    assert audit["action"] == "give_research_consent"
    assert audit["target"].id == USER_ID


async def test_consent_is_not_recorded_while_the_deployment_does_not_ask(user_client, store):
    _deployment_asks(store, False)

    response = await user_client.post("/user/research-consent")

    assert response.status_code == 409
    store.record_research_consent.assert_not_awaited()


async def test_consent_for_an_account_that_is_gone_is_refused(user_client, store):
    _deployment_asks(store, True)
    store.record_research_consent.return_value = None

    response = await user_client.post("/user/research-consent")

    assert response.status_code == 404


async def test_a_legacy_switch_alone_never_records_consent(
    signup_client, user_client, store, monkeypatch
):
    monkeypatch.setattr(research_consent, "_policy", None)
    _deployment_asks(store, True)
    site = (await signup_client.get("/site-config")).json()
    assert "consent_terms" not in site
    assert "research_consent" not in site["features"]
    assert not site["features"]["public_signup"]
    signup = await signup_client.post(
        "/auth/signup", json=create_signup_request(research_consent=True)
    )
    assert signup.status_code == 400
    store.create_user.assert_not_awaited()
    assert (await user_client.post("/user/research-consent")).status_code == 409
    store.record_research_consent.assert_not_awaited()
