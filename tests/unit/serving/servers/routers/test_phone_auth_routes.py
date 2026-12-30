"""Phone route policy, identity compatibility, and external-send failure boundaries."""

from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import BackgroundTasks, HTTPException, Request, Response
from pydantic import ValidationError

from serving.auth.mail_links import hash_link_token
from serving.schemas_auth import (
    BindEmailRequest,
    ConfirmEmailBindRequest,
    PhoneBindRequest,
    PhoneCodeRequest,
    PhoneSignupRequest,
    PhoneVerifyRequest,
)
from serving.servers.deps import get_current_user
from serving.servers.routers import auth_routes, phone_auth_routes as routes, reauth, user_routes
from serving.setup_state import init_setup_state
from serving.storage.phone_auth import OWNER_PURPOSES, UNRESOLVED_IP
from serving.utils import login_rate_limit
from serving.utils.jwt import create_access_token, verify_access_token
from serving.utils.phone_auth import hash_phone_code
from tests.fixtures import browser_sessions

PHONE = "+8613800138000"


def request(authorization=None, cookie=None, client="127.0.0.1"):
    headers = [(b"user-agent", b"phone-auth-test")]
    if authorization:
        headers.append((b"authorization", authorization.encode()))
    if cookie:
        headers.append((b"cookie", cookie.encode()))
    return Request(
        {
            "type": "http",
            "method": "POST",
            "scheme": "https",
            "path": "/auth/phone/code",
            "headers": headers,
            "client": (client, 1),
            "server": ("test", 443),
        }
    )


def issued_cookie(response):
    """The session cookie value a response set."""
    header = response.headers["set-cookie"]
    return header.split("refresh_token=", 1)[1].split(";", 1)[0]


def user(*, email=None, email_verified=False, status="active", phone_verified=True):
    return {
        "id": "existing-user",
        "email": email,
        "phone": PHONE,
        "phone_verified": phone_verified,
        "email_verified": email_verified,
        "password_hash": None,
        "user_name": "Phone User",
        "role": "free",
        "status": status,
        "created_at": datetime.now(UTC),
        "last_login_at": None,
    }


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(routes, "is_sms_enabled", lambda: True)
    monkeypatch.setattr(routes, "verify_turnstile_token", AsyncMock(return_value=True))
    monkeypatch.setattr(routes, "is_public_signup_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(routes, "allowlist_is_empty", AsyncMock(return_value=True))
    monkeypatch.setattr(routes, "check_and_record_signup", AsyncMock(return_value=(True, None)))
    from serving.config.settings import get_settings

    monkeypatch.setattr(
        get_settings(), "jwt_secret_key", "test-secret-for-phone-route-auth-long-enough"
    )
    monkeypatch.setattr(get_settings(), "signup_require_email_verification", True)
    monkeypatch.setattr(
        routes.settings, "jwt_secret_key", "test-secret-for-phone-route-auth-long-enough"
    )
    monkeypatch.setattr(routes.settings, "signup_require_email_verification", True)
    monkeypatch.setattr(routes.settings, "signup_admin_notify_enabled", False)
    import serving.config.runtime_settings as runtime

    monkeypatch.setattr(
        runtime,
        "get_runtime_settings_instance",
        lambda: (_ for _ in ()).throw(RuntimeError("not initialized")),
    )


class Store:
    def __init__(self, row=None):
        self.row = row
        self.get_user_by_phone = AsyncMock(return_value=row)
        self.get_user_by_id = AsyncMock(return_value=row)
        self.reserve_phone_code = AsyncMock(return_value=0)
        self.activate_phone_code = AsyncMock(return_value=True)
        self.invalidate_phone_code = AsyncMock()
        self.consume_phone_code = AsyncMock(return_value="ok")
        self.create_phone_user = AsyncMock(return_value=True)
        self.log_admin_action = AsyncMock()
        self.create_session = AsyncMock(return_value=True)
        self.create_phone_session = AsyncMock(return_value=True)
        self.update_user_last_login = AsyncMock()
        self.bind_user_phone = AsyncMock(return_value=True)
        self.bind_user_email = AsyncMock(return_value=True)
        self.get_user_avatar = AsyncMock(return_value=None)
        self.get_user_by_email = AsyncMock(return_value=None)
        self.delete_user_verification_tokens = AsyncMock()
        self.create_verification_token = AsyncMock()
        self.get_verification_token = AsyncMock()
        self.mark_verification_used = AsyncMock()
        self.delete_user_reset_tokens = AsyncMock()
        self.record_phone_login_event = AsyncMock()
        self.touch_session = AsyncMock()
        self.browser_sessions = browser_sessions.install(self)


@pytest.mark.parametrize("phone", ["13800138000", "+8613800138000", " 13800138000 "])
def test_canonical_mainland_phone(phone, monkeypatch):
    monkeypatch.setattr(routes.settings, "sms_default_country_code", "86")
    assert PhoneVerifyRequest(phone=phone, code="000012").phone == PHONE


@pytest.mark.parametrize(
    "phone",
    [
        "12800138000",
        "+016505551234",
        "8613800138000",
        "\uff11\uff13\uff18\uff10\uff10\uff11\uff13\uff18\uff10\uff10\uff10",
    ],
)
def test_invalid_phone(phone):
    with pytest.raises(ValidationError):
        PhoneVerifyRequest(phone=phone, code="000012")


def test_hash_is_secret_and_purpose_and_user_bound(enabled):
    assert hash_phone_code(PHONE, "signup", None, "123456") != hash_phone_code(
        PHONE, "login", None, "123456"
    )
    assert hash_phone_code(PHONE, "bind", "u1", "123456") != hash_phone_code(
        PHONE, "bind", "u2", "123456"
    )


@pytest.mark.asyncio
async def test_disabled_phone_feature_never_sends(enabled, monkeypatch):
    monkeypatch.setattr(routes, "is_sms_enabled", lambda: False)
    sender = AsyncMock()
    monkeypatch.setattr(routes, "run_in_threadpool", sender)
    store = Store()
    with pytest.raises(HTTPException) as exc:
        await routes.send_phone_code(
            request(), PhoneCodeRequest(phone=PHONE, purpose="signup"), BackgroundTasks(), store
        )
    assert exc.value.status_code == 503
    sender.assert_not_called()
    store.reserve_phone_code.assert_not_called()


@pytest.mark.asyncio
async def test_closed_signup_blocks_code_and_submit(enabled, monkeypatch):
    monkeypatch.setattr(routes, "is_public_signup_enabled", AsyncMock(return_value=False))
    store = Store()
    with pytest.raises(HTTPException) as exc:
        await routes.send_phone_code(
            request(), PhoneCodeRequest(phone=PHONE, purpose="signup"), BackgroundTasks(), store
        )
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        await routes.phone_signup(
            request(),
            PhoneSignupRequest(phone=PHONE, code="123456", user_name="Tester", accepted_tos=True),
            BackgroundTasks(),
            store,
        )
    assert exc.value.status_code == 403
    store.reserve_phone_code.assert_not_called()
    store.consume_phone_code.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason,status,retry_after",
    [
        ("hour", 429, "3600"),
        ("unresolved_hour", 429, "3600"),
        ("day", 429, "86400"),
        ("unresolved_day", 429, "86400"),
        ("unresolved", 503, None),
    ],
)
async def test_phone_signup_maps_unresolved_rate_limit_reasons(
    enabled, monkeypatch, reason, status, retry_after
):
    check_signup = AsyncMock(return_value=(False, reason))
    monkeypatch.setattr(routes, "check_and_record_signup", check_signup)
    store = Store()

    with pytest.raises(HTTPException) as exc:
        await routes.phone_signup(
            request(),
            PhoneSignupRequest(phone=PHONE, code="123456", user_name="Tester", accepted_tos=True),
            BackgroundTasks(),
            store,
        )

    assert exc.value.status_code == status
    assert (exc.value.headers or {}).get("Retry-After") == retry_after
    check_signup.assert_awaited_once_with("unknown")
    store.consume_phone_code.assert_not_called()


@pytest.fixture
async def setup_pending():
    """First-run setup is pending: no account exists and the setup code is stored."""
    setup_store = MagicMock()
    setup_store.get_or_create_setup_code = AsyncMock(return_value="ABCDEFGHJKLM")
    await init_setup_state(setup_store)


NOT_SET_UP = (503, "This deployment has not been set up yet.")


@pytest.mark.asyncio
async def test_signup_code_waits_for_first_run_setup(enabled, setup_pending, monkeypatch):
    # Any account completes setup, so a stranger's phone account would lock the
    # operator out of /auth/setup/admin. Refused before the captcha, the quota
    # reservation and the SMS, so the refusal costs nothing.
    sender = AsyncMock(return_value=True)
    monkeypatch.setattr(routes, "run_in_threadpool", sender)
    store = Store()
    with pytest.raises(HTTPException) as exc:
        await routes.send_phone_code(
            request(), PhoneCodeRequest(phone=PHONE, purpose="signup"), BackgroundTasks(), store
        )
    assert (exc.value.status_code, exc.value.detail) == NOT_SET_UP
    routes.verify_turnstile_token.assert_not_awaited()
    store.get_user_by_phone.assert_not_called()
    store.reserve_phone_code.assert_not_called()
    sender.assert_not_called()


@pytest.mark.asyncio
async def test_phone_signup_waits_for_first_run_setup(enabled, setup_pending):
    store = Store()
    with pytest.raises(HTTPException) as exc:
        await routes.phone_signup(
            request(),
            PhoneSignupRequest(phone=PHONE, code="123456", user_name="Stranger", accepted_tos=True),
            BackgroundTasks(),
            store,
        )
    assert (exc.value.status_code, exc.value.detail) == NOT_SET_UP
    routes.check_and_record_signup.assert_not_awaited()
    store.consume_phone_code.assert_not_called()
    store.create_phone_user.assert_not_called()


@pytest.mark.asyncio
async def test_failed_captcha_prevents_send(enabled, monkeypatch):
    monkeypatch.setattr(routes, "verify_turnstile_token", AsyncMock(return_value=False))
    store = Store()
    with pytest.raises(HTTPException) as exc:
        await routes.send_phone_code(
            request(), PhoneCodeRequest(phone=PHONE, purpose="signup"), BackgroundTasks(), store
        )
    assert exc.value.status_code == 400
    store.reserve_phone_code.assert_not_called()


@pytest.mark.asyncio
async def test_a_code_to_the_accounts_own_number_says_that_it_was_not_sent(enabled, monkeypatch):
    monkeypatch.setattr(routes, "run_in_threadpool", AsyncMock(return_value=False))
    store = Store(user())
    store.session_is_live = AsyncMock(return_value=True)
    token = create_access_token(user_id="existing-user", email=None)
    with pytest.raises(HTTPException) as exc:
        await routes.send_phone_code(
            request("Bearer " + token),
            PhoneCodeRequest(phone=PHONE, purpose=OWNER_PURPOSES[0]),
            BackgroundTasks(),
            store,
        )
    assert exc.value.status_code == 503
    store.reserve_phone_code.assert_awaited_once()
    store.invalidate_phone_code.assert_awaited_once()
    store.activate_phone_code.assert_not_called()
    assert "code_hash" in store.reserve_phone_code.call_args.kwargs
    assert "code" not in store.reserve_phone_code.call_args.kwargs


@pytest.mark.asyncio
async def test_a_code_works_only_once_the_provider_took_it(enabled, monkeypatch):
    store = Store()

    async def send(*args):
        store.activate_phone_code.assert_not_called()
        return True

    monkeypatch.setattr(routes, "run_in_threadpool", send)
    tasks = BackgroundTasks()
    result = await routes.send_phone_code(
        request(), PhoneCodeRequest(phone=PHONE, purpose="signup"), tasks, store
    )
    assert set(result.model_dump()) == {"message", "retry_after"}
    await tasks()
    store.activate_phone_code.assert_awaited_once()
    store.invalidate_phone_code.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, RuntimeError("provider detail")])
@pytest.mark.parametrize("purpose", ["login", "signup", "bind"])
async def test_every_number_is_answered_before_the_text_and_whatever_becomes_of_it(
    enabled, monkeypatch, purpose, failure
):
    """The number may be anyone's: the answer does not tell whether it has an account."""
    sender = AsyncMock(return_value=False, side_effect=failure)
    monkeypatch.setattr(routes, "run_in_threadpool", sender)
    token = create_access_token(user_id="existing-user", email=None)

    async def ask(holder):
        sender.reset_mock()
        store = Store(user())
        store.get_user_by_phone.return_value = holder
        store.session_is_live = AsyncMock(return_value=True)
        tasks = BackgroundTasks()
        answer = await routes.send_phone_code(
            request("Bearer " + token),
            PhoneCodeRequest(phone=PHONE, purpose=purpose),
            tasks,
            store,
        )
        sender.assert_not_awaited()
        store.reserve_phone_code.assert_awaited_once()
        await tasks()
        # Sent or not, the code of a text that nobody got is dropped.
        store.invalidate_phone_code.assert_awaited_once()
        store.activate_phone_code.assert_not_called()
        return answer, sender.await_count

    (taken, sent_to_taken), (free, sent_to_free) = [
        await ask(holder) for holder in ({**user(), "id": "someone-else"}, None)
    ]
    assert taken == free
    assert (sent_to_taken, sent_to_free) == ((1, 0) if purpose == "login" else (0, 1))


@pytest.mark.asyncio
async def test_a_deleted_accounts_number_is_answered_as_one_without_an_account(
    enabled, monkeypatch
):
    sender = AsyncMock(return_value=True)
    monkeypatch.setattr(routes, "run_in_threadpool", sender)

    async def answers(row):
        store = Store(row)
        # Asked about a deleted account, the store refuses before it counts.
        store.reserve_phone_code.side_effect = lambda **kw: 86400 if kw["user_id"] else 0
        store.consume_phone_code.side_effect = lambda **kw: (
            "invalid" if kw["user_id"] else "rate_limited"
        )
        tasks = BackgroundTasks()
        sent = await routes.send_phone_code(
            request(), PhoneCodeRequest(phone=PHONE, purpose="login"), tasks, store
        )
        await tasks()
        with pytest.raises(HTTPException) as exc:
            await routes.phone_login(
                request(), Response(), PhoneVerifyRequest(phone=PHONE, code="123456"), store
            )
        return sent, exc.value.status_code, exc.value.detail, exc.value.headers

    assert await answers(user(status="deleted")) == await answers(None)
    sender.assert_not_awaited()


@pytest.mark.asyncio
async def test_code_quotas_count_an_ipv6_client_by_its_slash_64(enabled, monkeypatch):
    """Counted by the raw address, rotating through a /64 escaped every quota."""
    monkeypatch.setattr(routes, "run_in_threadpool", AsyncMock(return_value=True))
    store = Store()
    for host in ("2001:4860:1:2::5", "2001:4860:1:2:aaaa::7"):
        await routes.send_phone_code(
            request(client=host),
            PhoneCodeRequest(phone=PHONE, purpose="signup"),
            BackgroundTasks(),
            store,
        )
        await routes.verify_phone_code(
            request(client=host), PhoneVerifyRequest(phone=PHONE, code="123456"), "signup", store
        )

    sends = {call.kwargs["ip"] for call in store.reserve_phone_code.await_args_list}
    checks = {call.kwargs["ip"] for call in store.consume_phone_code.await_args_list}
    assert sends == checks == {"2001:4860:1:2::/64"}


@pytest.mark.asyncio
async def test_unresolved_clients_share_a_budget_of_their_own_not_one_address(enabled, monkeypatch):
    """Behind an untrusted proxy every client reads "unknown"; none may use up the rest's quota."""
    monkeypatch.setattr(routes, "run_in_threadpool", AsyncMock(return_value=True))
    monkeypatch.setattr(routes.settings, "sms_otp_send_unresolved_per_hour", 200)
    monkeypatch.setattr(routes.settings, "sms_otp_send_unresolved_per_day", 1000)
    store = Store()

    await routes.send_phone_code(
        request(client="127.0.0.1"),
        PhoneCodeRequest(phone=PHONE, purpose="signup"),
        BackgroundTasks(),
        store,
    )
    await routes.verify_phone_code(
        request(client="127.0.0.1"), PhoneVerifyRequest(phone=PHONE, code="123456"), "signup", store
    )

    send = store.reserve_phone_code.await_args.kwargs
    assert send["ip"] == UNRESOLVED_IP != "unknown"
    assert (send["limits"]["ip_hour"], send["limits"]["ip_day"]) == (200, 1000)
    # Each number's own limits are untouched.
    assert send["limits"]["phone_hour"] == routes.settings.sms_otp_send_per_phone_hour
    # A verification is not counted per address at all.
    assert store.consume_phone_code.await_args.kwargs["ip"] is None


@pytest.mark.asyncio
async def test_a_public_ipv4_client_keeps_its_own_address_quota(enabled, monkeypatch):
    monkeypatch.setattr(routes, "run_in_threadpool", AsyncMock(return_value=True))
    store = Store()

    await routes.send_phone_code(
        request(client="8.8.8.8"),
        PhoneCodeRequest(phone=PHONE, purpose="signup"),
        BackgroundTasks(),
        store,
    )

    send = store.reserve_phone_code.await_args.kwargs
    assert send["ip"] == "8.8.8.8"
    assert send["limits"]["ip_hour"] == routes.settings.sms_otp_send_per_ip_hour
    assert send["limits"]["ip_day"] == routes.settings.sms_otp_send_per_ip_day


@pytest.mark.asyncio
async def test_bind_code_requires_authenticated_user(enabled):
    store = Store()
    with pytest.raises(HTTPException) as exc:
        await routes.send_phone_code(
            request(), PhoneCodeRequest(phone=PHONE, purpose="bind"), BackgroundTasks(), store
        )
    assert exc.value.status_code == 401
    store.reserve_phone_code.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("purpose", OWNER_PURPOSES)
async def test_a_confirmation_code_for_another_number_is_answered_but_not_counted(
    enabled, monkeypatch, purpose
):
    """A number's allowance is for its owner; the answer is the same for any number."""
    sender = AsyncMock(return_value=True)
    monkeypatch.setattr(routes, "run_in_threadpool", sender)
    store = Store(user())
    store.session_is_live = AsyncMock(return_value=True)
    token = create_access_token(user_id="existing-user", email=None)

    async def ask(holder):
        store.get_user_by_phone.return_value = holder
        return await routes.send_phone_code(
            request("Bearer " + token),
            PhoneCodeRequest(phone=PHONE, purpose=purpose),
            BackgroundTasks(),
            store,
        )

    others = [
        await ask({**user(), "id": "someone-else"}),
        await ask({**user(), "phone_verified": False}),
        await ask(None),
    ]
    store.reserve_phone_code.assert_not_called()
    sender.assert_not_called()

    own = await ask(user())
    assert others == [own] * 3
    reserved = store.reserve_phone_code.await_args.kwargs
    assert (reserved["user_id"], reserved["purpose"]) == ("existing-user", purpose)
    sender.assert_awaited_once()


@pytest.mark.asyncio
async def test_signup_phone_identity_without_fabricated_email(enabled):
    store = Store()
    result = await routes.phone_signup(
        request(),
        PhoneSignupRequest(phone=PHONE, code="123456", user_name="Tester", accepted_tos=True),
        BackgroundTasks(),
        store,
    )
    store.log_admin_action.assert_awaited_once()
    assert store.log_admin_action.await_args.kwargs["action"] == "create_user"
    assert result.email is None
    assert result.phone == PHONE
    assert store.consume_phone_code.call_args.kwargs["purpose"] == "signup"
    assert "email" not in store.create_phone_user.call_args.kwargs


@pytest.mark.asyncio
async def test_domain_allowlist_makes_phone_signup_pending(enabled, monkeypatch):
    monkeypatch.setattr(routes, "allowlist_is_empty", AsyncMock(return_value=False))
    store = Store()
    result = await routes.phone_signup(
        request(),
        PhoneSignupRequest(phone=PHONE, code="123456", user_name="Tester", accepted_tos=True),
        BackgroundTasks(),
        store,
    )
    assert result.requires_approval is True
    assert store.create_phone_user.call_args.kwargs["status"] == "pending_approval"


@pytest.mark.asyncio
async def test_phone_login_and_authenticated_profile_and_refresh(enabled):
    store = Store(user())
    response = Response()
    result = await routes.phone_login(
        request(), response, PhoneVerifyRequest(phone=PHONE, code="123456"), store
    )
    assert verify_access_token(result.access_token)["email"] == ""
    assert result.user.email is None
    assert result.user.email_verified is False
    assert result.user.phone_verified is True
    assert result.user.has_password is False
    assert "httponly" in response.headers["set-cookie"].lower()
    context = await get_current_user("Bearer " + result.access_token, store)
    assert context["user_id"] == "existing-user"
    assert context["phone"] == PHONE
    profile = await user_routes.get_current_user_info(context, store)
    assert profile.has_password is False
    refreshed = await auth_routes.refresh(
        request(cookie=f"refresh_token={issued_cookie(response)}"), Response(), store
    )
    assert verify_access_token(refreshed.access_token)["email"] == ""


@pytest.mark.asyncio
async def test_phone_login_starts_a_browser_session(enabled):
    store = Store(user())
    response = Response()
    await routes.phone_login(
        request(), response, PhoneVerifyRequest(phone=PHONE, code="123456"), store
    )
    [browser] = store.browser_sessions.browsers.values()
    assert browser["active_user_id"] == "existing-user"
    assert browser["secret_hash"] == auth_routes.hash_refresh_token(issued_cookie(response))


@pytest.mark.asyncio
async def test_phone_login_joins_the_browser_it_signs_in_on(enabled):
    store = Store(user())
    first = Response()
    await routes.phone_login(
        request(), first, PhoneVerifyRequest(phone=PHONE, code="123456"), store
    )
    [browser_id] = store.browser_sessions.browsers
    store.browser_sessions.members[(browser_id, "other-user")] = "other-session"

    again = Response()
    await routes.phone_login(
        request(cookie=f"refresh_token={issued_cookie(first)}"),
        again,
        PhoneVerifyRequest(phone=PHONE, code="123456"),
        store,
    )

    # The same browser, still holding the other account, with a new cookie.
    assert list(store.browser_sessions.browsers) == [browser_id]
    assert (browser_id, "other-user") in store.browser_sessions.members
    assert issued_cookie(again) != issued_cookie(first)


@pytest.mark.asyncio
async def test_phone_login_is_refused_when_the_browser_is_full(enabled):
    store = Store(user())
    first = Response()
    await routes.phone_login(
        request(), first, PhoneVerifyRequest(phone=PHONE, code="123456"), store
    )
    [browser_id] = store.browser_sessions.browsers
    del store.browser_sessions.members[(browser_id, "existing-user")]
    for index in range(5):
        store.browser_sessions.members[(browser_id, f"user-{index}")] = f"session-{index}"
    store.create_phone_session.reset_mock()

    with pytest.raises(HTTPException) as refused:
        await routes.phone_login(
            request(cookie=f"refresh_token={issued_cookie(first)}"),
            Response(),
            PhoneVerifyRequest(phone=PHONE, code="123456"),
            store,
        )
    assert refused.value.status_code == 409
    store.create_phone_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_phone_login_leaves_the_browser_alone(enabled):
    store = Store(user(status="pending_approval"))
    with pytest.raises(HTTPException):
        await routes.phone_login(
            request(cookie="refresh_token=previous-refresh"),
            Response(),
            PhoneVerifyRequest(phone=PHONE, code="123456"),
            store,
        )
    assert store.browser_sessions.browsers == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending_approval", "deleted", "suspended"])
async def test_phone_login_refuses_inactive_status(enabled, status):
    store = Store(user(status=status))
    with pytest.raises(Exception) as exc:
        await routes.phone_login(
            request(), Response(), PhoneVerifyRequest(phone=PHONE, code="123456"), store
        )
    assert getattr(exc.value, "status_code", 403) == 403
    store.create_phone_session.assert_not_called()
    assert store.record_phone_login_event.call_args.kwargs["outcome"] == "failure"


@pytest.mark.asyncio
async def test_a_code_does_not_sign_a_member_of_an_organization_in(enabled):
    """The identity provider of the organization decides who signs in to a member's account."""
    store = Store(user())
    store.get_organization_membership = AsyncMock(
        return_value={"organization_id": "o-1", "role": "member"}
    )
    with pytest.raises(HTTPException) as refused:
        await routes.phone_login(
            request(), Response(), PhoneVerifyRequest(phone=PHONE, code="123456"), store
        )
    assert refused.value.status_code == 403
    assert "single sign-on" in refused.value.detail
    store.create_phone_session.assert_not_called()
    assert store.browser_sessions.browsers == {}
    assert store.record_phone_login_event.call_args.kwargs["failure_reason"] == "sso_only"


@pytest.mark.asyncio
async def test_a_code_signs_a_platform_administrator_in_though_it_is_a_member(enabled):
    store = Store({**user(), "role": "admin"})
    store.get_organization_membership = AsyncMock(
        return_value={"organization_id": "o-1", "role": "member"}
    )
    signed_in = await routes.phone_login(
        request(), Response(), PhoneVerifyRequest(phone=PHONE, code="123456"), store
    )
    assert signed_in.user.role == "admin"
    store.create_phone_session.assert_called_once()


@pytest.mark.asyncio
async def test_phone_login_does_not_bypass_real_unverified_email(enabled):
    store = Store(user(email="admin@example.com", email_verified=False))
    with pytest.raises(HTTPException) as exc:
        await routes.phone_login(
            request(), Response(), PhoneVerifyRequest(phone=PHONE, code="123456"), store
        )
    assert exc.value.status_code == 403
    store.create_phone_session.assert_not_called()


@pytest.mark.asyncio
async def test_phone_only_unverified_identity_refused_even_when_email_gate_disabled(
    enabled, monkeypatch
):
    from serving.config.settings import get_settings

    monkeypatch.setattr(get_settings(), "signup_require_email_verification", False)
    monkeypatch.setattr(routes.settings, "signup_require_email_verification", False)
    store = Store(user(phone_verified=False))
    # A session the token names is live; only the identity check refuses it.
    store.session_is_live = AsyncMock(return_value=True)
    token = create_access_token(user_id="existing-user", email=None)
    with pytest.raises(HTTPException) as exc:
        await get_current_user("Bearer " + token, store)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_bind_scopes_code_to_authenticated_user_and_never_creates_user(enabled, monkeypatch):
    # The owner's confirmation is ``test_account_owner_changes``'s subject.
    confirm = AsyncMock()
    monkeypatch.setattr(reauth, "confirm_account_owner", confirm)
    store = Store(
        {
            **user(email="original@example.com", email_verified=True),
            "phone": None,
            "phone_verified": False,
        }
    )
    await routes.bind_phone(
        request(),
        PhoneBindRequest(phone=PHONE, code="123456", password="the-password"),
        BackgroundTasks(),
        {"user_id": "original-user", "sid": "sid"},
        store,
    )
    assert confirm.await_args.kwargs["purpose"] == "bind_phone"
    assert confirm.await_args.kwargs["password"] == "the-password"
    assert store.consume_phone_code.call_args.kwargs["user_id"] == "original-user"
    store.bind_user_phone.assert_awaited_once_with("original-user", PHONE)
    store.create_phone_user.assert_not_called()


@pytest.mark.asyncio
async def test_rate_limit_or_wrong_otp_never_creates_session(enabled):
    store = Store(user())
    for result, status in [("rate_limited", 429), ("invalid", 400)]:
        store.consume_phone_code.return_value = result
        with pytest.raises(HTTPException) as exc:
            await routes.phone_login(
                request(), Response(), PhoneVerifyRequest(phone=PHONE, code="123456"), store
            )
        assert exc.value.status_code == status
    store.create_phone_session.assert_not_called()


@pytest.mark.asyncio
async def test_a_rate_limited_address_is_recorded_once_a_minute(enabled, monkeypatch):
    monkeypatch.setattr(login_rate_limit, "_refusals_recorded", OrderedDict())
    store = Store(user())
    store.consume_phone_code.return_value = "rate_limited"
    for client in ("8.8.8.8", "8.8.8.8", "1.1.1.1"):
        with pytest.raises(HTTPException) as exc:
            await routes.phone_login(
                request(client=client),
                Response(),
                PhoneVerifyRequest(phone=PHONE, code="123456"),
                store,
            )
        assert exc.value.status_code == 429
    recorded = [call.kwargs for call in store.record_phone_login_event.await_args_list]
    assert [(r["ip"], r["failure_reason"]) for r in recorded] == [
        ("8.8.8.8", "rate_limited"),
        ("1.1.1.1", "rate_limited"),
    ]


@pytest.mark.asyncio
async def test_deleted_after_code_consumption_cannot_create_session_or_cookie(enabled):
    store = Store(user())
    store.create_phone_session.return_value = False
    response = Response()
    with pytest.raises(HTTPException) as exc:
        await routes.phone_login(
            request(), response, PhoneVerifyRequest(phone=PHONE, code="123456"), store
        )
    assert exc.value.status_code == 403
    assert "set-cookie" not in response.headers
    store.update_user_last_login.assert_not_called()
    assert store.record_phone_login_event.call_args.kwargs["outcome"] == "failure"


@pytest.mark.asyncio
async def test_bind_email_issues_pending_verification_and_completes_on_confirm(
    enabled, monkeypatch
):
    monkeypatch.setattr(auth_routes, "is_email_enabled", lambda: True)
    monkeypatch.setattr(reauth, "is_sms_enabled", lambda: True)
    store = Store(user())
    tasks = BackgroundTasks()
    res = await auth_routes.bind_email(
        request(),
        BindEmailRequest(email="NewUser@tencent.com", phone_code="123456"),
        tasks,
        {"user_id": "existing-user"},
        store,
    )
    assert res.email == "newuser@tencent.com"
    assert res.email_verified is False
    store.delete_user_verification_tokens.assert_awaited_once_with("existing-user")
    token_kwargs = store.create_verification_token.call_args.kwargs
    assert token_kwargs["user_id"] == "existing-user"
    assert token_kwargs["pending_email"] == "newuser@tencent.com"
    store.bind_user_email.assert_not_called()
    # The new address is mailed the token; the store keeps only its hash.
    [mail] = tasks.tasks
    assert mail.func is auth_routes.send_bind_email_verification
    assert mail.args[0] == "newuser@tencent.com"
    token = mail.args[1]
    assert token_kwargs["token_hash"] == hash_link_token(token) != token
    assert "token" not in token_kwargs

    store.get_verification_token.return_value = {
        "user_id": "existing-user",
        "created_at": datetime.now(UTC),
        "expires_at": datetime.now(UTC) + timedelta(hours=24),
        "used_at": None,
        "pending_email": "newuser@tencent.com",
    }
    # Opening the link adds nothing; the account confirms it, signed in.
    opened = await auth_routes.verify_email(token, store)
    assert opened.email_verified is False
    assert opened.bind.email == "newuser@tencent.com"
    store.bind_user_email.assert_not_called()
    confirmed = await auth_routes.confirm_email_bind(
        request(),
        ConfirmEmailBindRequest(token=token),
        BackgroundTasks(),
        {"user_id": "existing-user"},
        store,
    )
    assert confirmed.email_verified is True
    # Both find the link by the hash of its token: the store keeps no token.
    assert [c.args for c in store.get_verification_token.await_args_list] == [
        (hash_link_token(token),),
        (hash_link_token(token),),
    ]
    store.bind_user_email.assert_awaited_once_with("existing-user", "newuser@tencent.com")
    store.mark_verification_used.assert_awaited_once_with(hash_link_token(token))


@pytest.mark.asyncio
async def test_phone_login_hands_nothing_to_whoever_rotated_the_cookie_meanwhile(
    enabled, monkeypatch
):
    """The browser holds a value someone else holds too, and they refresh it first.

    Only they hold the value that names that browser session now, so the
    account is added nowhere and the session made for it is revoked.
    """
    store = Store(user())
    fake = store.browser_sessions
    held, rotated = "held-value", "rotated-value"
    await fake.create_browser_session(
        browser_session_id="their-browser",
        secret_hash=auth_routes.hash_refresh_token(held),
        expires_at=datetime.now(UTC) + timedelta(days=1),
    )
    fake.members[("their-browser", "their-account")] = "their-session"
    original = routes.complete_sign_in

    async def rotated_first(op_store, response, browser, **kwargs):
        assert await op_store.rotate_browser_session(
            browser.id,
            current_secret_hash=auth_routes.hash_refresh_token(held),
            new_secret_hash=auth_routes.hash_refresh_token(rotated),
        )
        return await original(op_store, response, browser, **kwargs)

    monkeypatch.setattr(routes, "complete_sign_in", rotated_first)
    response = Response()
    with pytest.raises(HTTPException) as refused:
        await routes.phone_login(
            request(cookie=f"refresh_token={held}"),
            response,
            PhoneVerifyRequest(phone=PHONE, code="123456"),
            store,
        )

    assert refused.value.status_code == 401
    assert "set-cookie" not in response.headers
    assert [key for key in fake.members if key[0] == "their-browser"] == [
        ("their-browser", "their-account")
    ]
    [created] = store.create_phone_session.await_args_list
    assert fake.sessions[created.kwargs["session_id"]]["revoked"] is True
