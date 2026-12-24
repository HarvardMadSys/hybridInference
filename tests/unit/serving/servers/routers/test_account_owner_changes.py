"""Changing how an account signs in needs its owner.

Changing its sign-in email, giving it a first password, and binding or removing
a phone number, which signs it in with a code alone.
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import BackgroundTasks, HTTPException, Request

from serving.auth.mail_links import hash_link_token
from serving.schemas_auth import (
    BindEmailRequest,
    ChangePasswordRequest,
    ConfirmEmailBindRequest,
    EmailBindAccount,
    PhoneBindRequest,
    PhoneCodeRequest,
    PhoneUnbindRequest,
)
from serving.servers.routers import auth_routes, phone_auth_routes, reauth, user_routes
from serving.storage.base import PasswordChangedError
from serving.utils import password as password_utils
from serving.utils.mail_rate_limit import (
    MAIL_REQUESTS_PER_ACCOUNT_PER_HOUR,
    MAIL_REQUESTS_PER_ADDRESS_PER_HOUR,
)

PHONE = "+8613800138000"
PASSWORD = "Correct-Horse-1"
PASSWORD_HASH = password_utils.hash_password(PASSWORD)


def request(authorization=None, client="127.0.0.1"):
    # 127.0.0.1 is a client whose address is never resolved, as a browser
    # behind the console's proxy is; a public address such as 8.8.4.4 is.
    headers = [(b"user-agent", b"owner-change-test")]
    if authorization:
        headers.append((b"authorization", authorization.encode()))
    return Request(
        {
            "type": "http",
            "method": "POST",
            "scheme": "https",
            "path": "/",
            "headers": headers,
            "client": (client, 1),
            "server": ("test", 443),
        }
    )


def account(**overrides):
    row = {
        "id": "owner",
        "email": "owner@e2e-mail.org",
        "login_name": None,
        "phone": None,
        "phone_verified": False,
        "email_verified": True,
        "password_hash": PASSWORD_HASH,
        "user_name": "Owner",
        "role": "free",
        "status": "active",
        "created_at": datetime.now(UTC),
    }
    row.update(overrides)
    return row


def phone_account(**overrides):
    return account(
        **{"email": None, "password_hash": None, "phone": PHONE, "phone_verified": True} | overrides
    )


class Store:
    def __init__(self, row, *, taken_by=None):
        self.row = row
        self.get_user_by_id = AsyncMock(return_value=row)
        self.get_user_by_phone = AsyncMock(return_value=row)
        # The account columns are in place (no upgrade pending).
        self.require_phone_accounts = AsyncMock()
        self.get_user_by_email = AsyncMock(return_value=taken_by)
        self.consume_phone_code = AsyncMock(return_value="ok")
        self.reserve_phone_code = AsyncMock(return_value=0)
        self.activate_phone_code = AsyncMock(return_value=True)
        self.invalidate_phone_code = AsyncMock()
        self.delete_user_verification_tokens = AsyncMock()
        self.create_verification_token = AsyncMock()
        self.get_verification_token = AsyncMock()
        self.mark_verification_used = AsyncMock()
        self.mark_user_email_verified = AsyncMock()
        self.bind_user_email = AsyncMock(return_value=True)
        self.update_user_fields = AsyncMock()
        # The password is written by a method of its own, which refuses an
        # account that signs in through single sign-on only.
        self.set_user_password = AsyncMock(return_value=True)
        self.revoke_user_sessions = AsyncMock(return_value=0)
        self.delete_user_reset_tokens = AsyncMock()
        self.bind_user_phone = AsyncMock(return_value=True)
        self.unbind_user_phone = AsyncMock(return_value="unbound")
        # An account that confirms at its identity provider: no confirmation
        # made yet, and no identity, until a test says otherwise.
        self.consume_sso_reauth_proof = AsyncMock(return_value=False)
        self.list_user_identities = AsyncMock(return_value=[])


@pytest.fixture
def setup(monkeypatch):
    from serving.config.settings import get_settings

    secret = "test-secret-for-owner-change-routes-long-enough"
    monkeypatch.setattr(get_settings(), "jwt_secret_key", secret)
    monkeypatch.setattr(phone_auth_routes.settings, "jwt_secret_key", secret)
    monkeypatch.setattr(get_settings(), "signup_require_email_verification", False)
    monkeypatch.setattr(reauth, "check_and_record_login", AsyncMock(return_value=(True, None)))
    monkeypatch.setattr(reauth, "is_sms_enabled", lambda: True)
    monkeypatch.setattr(auth_routes, "is_email_enabled", lambda: True)
    monkeypatch.setattr(auth_routes, "log_admin_action", AsyncMock())
    monkeypatch.setattr(phone_auth_routes, "is_sms_enabled", lambda: True)
    monkeypatch.setattr(phone_auth_routes, "verify_turnstile_token", AsyncMock(return_value=True))
    import serving.config.runtime_settings as runtime

    monkeypatch.setattr(
        runtime,
        "get_runtime_settings_instance",
        lambda: (_ for _ in ()).throw(RuntimeError("not initialized")),
    )


async def bind(store, body, tasks=None, client="127.0.0.1"):
    return await auth_routes.bind_email(
        request(client=client),
        body,
        tasks or BackgroundTasks(),
        {"user_id": store.row["id"]},
        store,
    )


# -- binding or changing the email --------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("password", ["", "Wrong-Horse-1"])
async def test_changing_email_without_the_password_changes_nothing(setup, password):
    store = Store(account())
    with pytest.raises(HTTPException) as exc:
        await bind(store, BindEmailRequest(email="new@e2e-mail.org", password=password))
    assert exc.value.status_code == 400
    store.create_verification_token.assert_not_awaited()
    store.bind_user_email.assert_not_awaited()


@pytest.mark.asyncio
async def test_changing_email_with_the_password_sends_a_link_to_the_new_address(setup):
    store = Store(account())
    tasks = BackgroundTasks()
    result = await bind(
        store, BindEmailRequest(email="New@E2e-mail.org", password=PASSWORD), tasks=tasks
    )
    assert result.email_verified is False
    assert store.create_verification_token.call_args.kwargs["pending_email"] == "new@e2e-mail.org"
    [task] = tasks.tasks
    # Not the sign-up mail: it names the account that asked for the address.
    assert task.func is auth_routes.send_bind_email_verification
    assert task.args[0] == "new@e2e-mail.org"
    assert task.kwargs == {
        "account_email": "owner@e2e-mail.org",
        "account_login_name": None,
        "account_phone": None,
    }
    store.bind_user_email.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("email", ["new@yopmail.com", "new@inbox.yopmail.com"])
async def test_a_disposable_domain_or_its_subdomain_is_never_bound(setup, email):
    store = Store(account())
    tasks = BackgroundTasks()
    with pytest.raises(HTTPException) as exc:
        await bind(store, BindEmailRequest(email=email, password=PASSWORD), tasks=tasks)
    assert exc.value.status_code == 400
    assert exc.value.detail == "This email domain is not allowed"
    store.create_verification_token.assert_not_awaited()
    store.bind_user_email.assert_not_awaited()
    assert tasks.tasks == []


@pytest.mark.asyncio
async def test_a_phone_account_is_named_by_its_number_in_the_bind_mail(setup):
    store = Store(phone_account())
    tasks = BackgroundTasks()
    await bind(store, BindEmailRequest(email="new@e2e-mail.org", phone_code="123456"), tasks)
    [task] = tasks.tasks
    assert task.func is auth_routes.send_bind_email_verification
    assert task.kwargs == {
        "account_email": None,
        "account_login_name": None,
        "account_phone": PHONE,
    }


@pytest.mark.asyncio
async def test_phone_account_binds_email_with_a_bind_email_code(setup):
    store = Store(phone_account())
    with pytest.raises(HTTPException) as exc:
        await bind(store, BindEmailRequest(email="new@e2e-mail.org"))
    assert exc.value.status_code == 400
    store.consume_phone_code.assert_not_awaited()

    await bind(store, BindEmailRequest(email="new@e2e-mail.org", phone_code="123456"))
    kwargs = store.consume_phone_code.call_args.kwargs
    assert (kwargs["phone"], kwargs["purpose"], kwargs["user_id"]) == (
        PHONE,
        "bind_email",
        "owner",
    )
    store.create_verification_token.assert_awaited_once()


@pytest.mark.asyncio
async def test_login_name_account_binds_a_first_email_with_its_password(setup, monkeypatch):
    # The first-run administrator has a login name and no address. Its
    # password guesses count against the name it signs in with.
    limiter = AsyncMock(return_value=(True, None))
    monkeypatch.setattr(reauth, "check_and_record_login", limiter)
    store = Store(account(email=None, login_name="admin", role="admin"))
    with pytest.raises(HTTPException) as exc:
        await bind(store, BindEmailRequest(email="admin@e2e-mail.org", password="Wrong-Horse-1"))
    assert exc.value.status_code == 400
    store.create_verification_token.assert_not_awaited()
    assert limiter.await_args.args[0] == "admin"

    tasks = BackgroundTasks()
    result = await bind(
        store, BindEmailRequest(email="admin@e2e-mail.org", password=PASSWORD), tasks
    )
    assert result.email_verified is False
    assert store.create_verification_token.call_args.kwargs["pending_email"] == "admin@e2e-mail.org"
    store.bind_user_email.assert_not_awaited()
    # The mail names the account by the name it signs in with: it has nothing else.
    [task] = tasks.tasks
    assert task.kwargs == {
        "account_email": None,
        "account_login_name": "admin",
        "account_phone": None,
    }

    # Confirming the link binds it; there is no replaced address to tell.
    store.get_verification_token.return_value = token_row(pending_email="admin@e2e-mail.org")
    tasks = BackgroundTasks()
    await confirm(store, tasks)
    store.bind_user_email.assert_awaited_once_with("owner", "admin@e2e-mail.org")
    assert tasks.tasks == []


@pytest.mark.asyncio
async def test_unconfirmed_session_cannot_learn_whether_an_address_is_taken(setup):
    store = Store(account(), taken_by={"id": "someone-else"})
    with pytest.raises(HTTPException) as exc:
        await bind(store, BindEmailRequest(email="taken@e2e-mail.org", password="Wrong-Horse-1"))
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        await bind(store, BindEmailRequest(email="taken@e2e-mail.org", password=PASSWORD))
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_an_address_is_never_bound_unproven_even_with_signup_verification_off(
    setup, monkeypatch
):
    # Signup verification is off in this fixture. Binding still waits for the
    # link, so an ADMIN_EMAILS address nobody owns cannot be claimed.
    monkeypatch.setattr(auth_routes, "is_email_enabled", lambda: False)
    store = Store(account())
    with pytest.raises(HTTPException) as exc:
        await bind(store, BindEmailRequest(email="admin@e2e-mail.org", password=PASSWORD))
    assert exc.value.status_code == 503
    store.bind_user_email.assert_not_awaited()


LISTED = "boss@e2e-mail.org"


@pytest.fixture
def listed(monkeypatch):
    """``ADMIN_EMAILS`` names an address nobody has an account with yet."""
    from serving.config import settings as settings_module

    monkeypatch.setattr(settings_module.settings, "admin_emails", f"other@e2e-mail.org, {LISTED}")


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["free", "pro", "internal"])
async def test_a_listed_address_is_never_bound_to_an_account_that_is_not_an_administrator(
    setup, listed, role
):
    # Binding it would promote the account on its next token: an account
    # whose password the address's owner never chose.
    store = Store(account(role=role))
    tasks = BackgroundTasks()
    with pytest.raises(HTTPException) as exc:
        await bind(store, BindEmailRequest(email="Boss@E2e-mail.org", password=PASSWORD), tasks)
    # The answer an address another account holds gets: it does not say the
    # address is listed.
    assert (exc.value.status_code, exc.value.detail) == (
        409,
        "Email address cannot be bound to this account.",
    )
    store.create_verification_token.assert_not_awaited()
    store.delete_user_verification_tokens.assert_not_awaited()
    assert tasks.tasks == []


@pytest.mark.asyncio
async def test_an_unconfirmed_session_cannot_learn_whether_an_address_is_listed(setup, listed):
    store = Store(account())
    with pytest.raises(HTTPException) as exc:
        await bind(store, BindEmailRequest(email=LISTED, password="Wrong-Horse-1"))
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_an_administrator_binds_a_listed_address(setup, listed):
    # The first-run administrator adding the address it is listed under.
    store = Store(account(email=None, login_name="admin", role="admin"))
    tasks = BackgroundTasks()
    result = await bind(store, BindEmailRequest(email=LISTED, password=PASSWORD), tasks)
    assert result.email_verified is False
    assert store.create_verification_token.call_args.kwargs["pending_email"] == LISTED
    [task] = tasks.tasks
    assert task.args[0] == LISTED

    store.get_verification_token.return_value = token_row(pending_email=LISTED)
    await confirm(store)
    store.bind_user_email.assert_awaited_once_with("owner", LISTED)


# -- how often a bind mails ---------------------------------------------------


def sender(n):
    return Store(account(id=f"sender-{n}", email=f"sender{n}@e2e-mail.org"))


@pytest.mark.asyncio
async def test_an_address_receives_at_most_three_bind_links_an_hour_from_any_accounts(setup):
    # The owner's confirmation bounds how often one account asks, never how
    # often one inbox is mailed: any account may name any address.
    tasks = BackgroundTasks()
    for n in range(MAIL_REQUESTS_PER_ADDRESS_PER_HOUR):
        body = BindEmailRequest(email="victim@e2e-mail.org", password=PASSWORD)
        await bind(sender(n), body, tasks, client=f"8.8.{n}.4")
    assert [task.args[0] for task in tasks.tasks] == [
        "victim@e2e-mail.org"
    ] * MAIL_REQUESTS_PER_ADDRESS_PER_HOUR

    late = sender(9)
    for client in ("8.8.9.4", "127.0.0.1"):
        with pytest.raises(HTTPException) as exc:
            await bind(
                late,
                BindEmailRequest(email="Victim@E2E-mail.org", password=PASSWORD),
                client=client,
            )
        assert exc.value.status_code == 429
    # Refused before the address is looked up, so it says nothing about
    # whether it is taken, and before a link is made.
    late.get_user_by_email.assert_not_awaited()
    late.create_verification_token.assert_not_awaited()


@pytest.mark.asyncio
async def test_one_account_asks_for_at_most_five_bind_links_an_hour(setup):
    # Whatever the addresses, and from a client that is never resolved, where
    # no window per client applies.
    store = Store(account())
    tasks = BackgroundTasks()
    for n in range(MAIL_REQUESTS_PER_ACCOUNT_PER_HOUR):
        await bind(store, BindEmailRequest(email=f"new{n}@e2e-mail.org", password=PASSWORD), tasks)
    with pytest.raises(HTTPException) as exc:
        await bind(store, BindEmailRequest(email="another@e2e-mail.org", password=PASSWORD))
    assert exc.value.status_code == 429
    assert len(tasks.tasks) == MAIL_REQUESTS_PER_ACCOUNT_PER_HOUR

    # Another account is not held back.
    other = sender(1)
    await bind(other, BindEmailRequest(email="another@e2e-mail.org", password=PASSWORD))
    other.create_verification_token.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_bind_without_the_password_spends_no_window(setup):
    # Otherwise a session without the password could use up an address's
    # window and hold back its owner's own bind.
    store = Store(account())
    for _ in range(MAIL_REQUESTS_PER_ACCOUNT_PER_HOUR + 1):
        with pytest.raises(HTTPException) as exc:
            await bind(store, BindEmailRequest(email="new@e2e-mail.org", password="Wrong-Horse-1"))
        assert exc.value.status_code == 400
    tasks = BackgroundTasks()
    for _ in range(MAIL_REQUESTS_PER_ADDRESS_PER_HOUR):
        await bind(store, BindEmailRequest(email="new@e2e-mail.org", password=PASSWORD), tasks)
    assert len(tasks.tasks) == MAIL_REQUESTS_PER_ADDRESS_PER_HOUR


@pytest.mark.asyncio
async def test_the_account_s_own_address_costs_no_mail_and_no_window(setup):
    store = Store(account())
    for _ in range(MAIL_REQUESTS_PER_ACCOUNT_PER_HOUR + 1):
        result = await bind(store, BindEmailRequest(email="Owner@e2e-mail.org", password=PASSWORD))
        assert result.email_verified is True
    tasks = BackgroundTasks()
    for n in range(MAIL_REQUESTS_PER_ACCOUNT_PER_HOUR):
        await bind(store, BindEmailRequest(email=f"new{n}@e2e-mail.org", password=PASSWORD), tasks)
    assert len(tasks.tasks) == MAIL_REQUESTS_PER_ACCOUNT_PER_HOUR


# -- the link -----------------------------------------------------------------
#
# Opening it adds nothing: a mail scanner opens it, and so does the address's
# owner when someone else's account asked. The account that asked adds the
# address, signed in.


def token_row(**overrides):
    row = {
        "user_id": "owner",
        "created_at": datetime.now(UTC),
        "expires_at": datetime.now(UTC) + timedelta(hours=1),
        "used_at": None,
        "pending_email": "new@e2e-mail.org",
    }
    row.update(overrides)
    return row


async def confirm(store, tasks=None, *, user_id="owner"):
    return await auth_routes.confirm_email_bind(
        request(),
        ConfirmEmailBindRequest(token="link"),
        tasks or BackgroundTasks(),
        {"user_id": user_id},
        store,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("row", "named"),
    [
        (account(), EmailBindAccount(kind="email", value="owner@e2e-mail.org")),
        (
            account(email=None, login_name="admin"),
            EmailBindAccount(kind="login_name", value="admin"),
        ),
        (phone_account(), EmailBindAccount(kind="phone", value="8000")),
        # A number nobody proved names nothing.
        (phone_account(phone_verified=False), None),
    ],
)
async def test_opening_the_link_adds_nothing_and_says_which_account_asked(setup, row, named):
    store = Store(row)
    store.get_verification_token.return_value = token_row()
    result = await auth_routes.verify_email("link", store)
    assert result.email_verified is False
    assert result.bind.email == "new@e2e-mail.org"
    assert result.bind.account == named
    store.bind_user_email.assert_not_awaited()
    store.mark_user_email_verified.assert_not_awaited()
    store.mark_verification_used.assert_not_awaited()
    store.delete_user_reset_tokens.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_account_that_asked_adds_the_address_and_the_replaced_one_is_told(setup):
    store = Store(account())
    store.get_verification_token.return_value = token_row()
    tasks = BackgroundTasks()
    result = await confirm(store, tasks)
    assert (result.email, result.email_verified) == ("new@e2e-mail.org", True)
    # The link is found, and spent, by the hash of its token: the store keeps no token.
    store.get_verification_token.assert_awaited_once_with(hash_link_token("link"))
    store.bind_user_email.assert_awaited_once_with("owner", "new@e2e-mail.org")
    store.mark_verification_used.assert_awaited_once_with(hash_link_token("link"))
    [task] = tasks.tasks
    assert task.func is auth_routes.send_email_changed_email
    assert task.args == ("owner@e2e-mail.org", "new@e2e-mail.org")
    # Recorded, and reported when it is an administrator's sign-in email.
    audit = auth_routes.log_admin_action.await_args.kwargs
    assert (audit["action"], audit["details"]) == ("bind_email", {"email": "new@e2e-mail.org"})


@pytest.mark.asyncio
async def test_another_account_signed_in_adds_nothing(setup):
    # The address's owner, signed in to an account of their own, following a
    # link that someone else's account asked for: the link proves the
    # address, and the session another account.
    store = Store(account())
    store.get_verification_token.return_value = token_row()
    tasks = BackgroundTasks()
    with pytest.raises(HTTPException) as exc:
        await confirm(store, tasks, user_id="address-owner")
    assert exc.value.status_code == 409
    assert exc.value.detail.startswith("This link adds the address to another account.")
    store.bind_user_email.assert_not_awaited()
    store.mark_verification_used.assert_not_awaited()
    store.delete_user_reset_tokens.assert_not_awaited()
    assert tasks.tasks == []
    auth_routes.log_admin_action.assert_not_awaited()

    # The link stays good for the account that asked.
    await confirm(store)
    store.bind_user_email.assert_awaited_once_with("owner", "new@e2e-mail.org")


@pytest.mark.asyncio
@pytest.mark.parametrize("row", [None, token_row(pending_email=None)])
async def test_only_a_link_that_adds_an_address_is_confirmed(setup, row):
    # An unknown link, or a sign-up link, which proves the account's own address.
    store = Store(account())
    store.get_verification_token.return_value = row
    with pytest.raises(HTTPException) as exc:
        await confirm(store)
    assert exc.value.status_code == 400
    store.bind_user_email.assert_not_awaited()
    store.mark_user_email_verified.assert_not_awaited()
    store.mark_verification_used.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_expired_link_adds_nothing(setup):
    store = Store(account())
    store.get_verification_token.return_value = token_row(
        expires_at=datetime.now(UTC) - timedelta(minutes=1)
    )
    with pytest.raises(HTTPException) as exc:
        await confirm(store)
    assert exc.value.status_code == 400
    store.bind_user_email.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_bound_address_retires_the_reset_links_sent_to_the_old_one(setup):
    # The notice tells the old address it no longer receives the account's
    # resets; a link it already holds must not outlive that either.
    store = Store(account())
    store.get_verification_token.return_value = token_row()
    await confirm(store)
    store.delete_user_reset_tokens.assert_awaited_once_with("owner")


@pytest.mark.asyncio
async def test_a_used_link_never_binds_again(setup):
    # The account moved on to another address after this link added one.
    store = Store(account(email="later@e2e-mail.org"))
    store.get_verification_token.return_value = token_row(used_at=datetime.now(UTC))
    with pytest.raises(HTTPException) as exc:
        await confirm(store)
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        await auth_routes.verify_email("link", store)
    assert exc.value.status_code == 400
    store.bind_user_email.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_used_link_reports_the_address_it_added(setup):
    store = Store(account(email="new@e2e-mail.org"))
    store.get_verification_token.return_value = token_row(used_at=datetime.now(UTC))
    result = await confirm(store)
    assert (result.email, result.email_verified) == ("new@e2e-mail.org", True)
    store.bind_user_email.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_link_to_an_address_listed_since_it_was_sent_binds_nothing(setup, listed):
    # Asked for while the address was not listed, or while the account was an
    # administrator: the link is decided against the list and role it meets.
    store = Store(account())
    store.get_verification_token.return_value = token_row(pending_email=LISTED)
    tasks = BackgroundTasks()
    with pytest.raises(HTTPException) as exc:
        await confirm(store, tasks)
    assert (exc.value.status_code, exc.value.detail) == (
        409,
        "Email address cannot be bound to this account.",
    )
    store.bind_user_email.assert_not_awaited()
    store.mark_verification_used.assert_not_awaited()
    store.delete_user_reset_tokens.assert_not_awaited()
    assert tasks.tasks == []


@pytest.mark.asyncio
async def test_an_account_that_signs_in_through_its_organization_adds_no_address(
    setup, monkeypatch
):
    # Asked for before the account joined an organization that signs its
    # members in through single sign-on; its email cannot change now.
    monkeypatch.setattr(
        auth_routes.organizations, "signs_in_through_sso_only", AsyncMock(return_value=True)
    )
    store = Store(account())
    store.get_verification_token.return_value = token_row()
    with pytest.raises(HTTPException) as exc:
        await confirm(store)
    assert exc.value.status_code == 403
    store.bind_user_email.assert_not_awaited()
    store.mark_verification_used.assert_not_awaited()


# -- a first password ---------------------------------------------------------


async def change(store, body, tasks=None):
    return await user_routes.change_password(
        request(), body, tasks or BackgroundTasks(), {"user_id": "owner", "sid": "here"}, store
    )


@pytest.mark.asyncio
async def test_phone_account_needs_a_set_password_code_for_a_first_password(setup):
    store = Store(phone_account())
    with pytest.raises(HTTPException) as exc:
        await change(store, ChangePasswordRequest(new_password="Brand-New-Pass-1"))
    assert exc.value.status_code == 400
    store.set_user_password.assert_not_awaited()

    await change(store, ChangePasswordRequest(new_password="Brand-New-Pass-1", phone_code="123456"))
    assert store.consume_phone_code.call_args.kwargs["purpose"] == "set_password"
    store.set_user_password.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_failed_code_sets_no_password(setup):
    store = Store(phone_account())
    store.consume_phone_code.return_value = "invalid"
    with pytest.raises(HTTPException) as exc:
        await change(
            store, ChangePasswordRequest(new_password="Brand-New-Pass-1", phone_code="123456")
        )
    assert exc.value.status_code == 400
    store.set_user_password.assert_not_awaited()


# -- changing the password ----------------------------------------------------


@pytest.mark.asyncio
async def test_guessing_the_current_password_counts_against_the_login_limit(setup, monkeypatch):
    limiter = AsyncMock(return_value=(False, "email"))
    monkeypatch.setattr(reauth, "check_and_record_login", limiter)
    store = Store(account())
    with pytest.raises(HTTPException) as exc:
        await change(
            store, ChangePasswordRequest(old_password=PASSWORD, new_password="Brand-New-Pass-1")
        )
    assert exc.value.status_code == 429
    assert limiter.await_args.args[0] == "owner@e2e-mail.org"
    store.set_user_password.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("old_password", ["", "Wrong-Horse-1"])
async def test_a_wrong_current_password_changes_nothing(setup, old_password):
    store = Store(account())
    with pytest.raises(HTTPException) as exc:
        await change(
            store,
            ChangePasswordRequest(old_password=old_password, new_password="Brand-New-Pass-1"),
        )
    assert exc.value.status_code == 400
    store.set_user_password.assert_not_awaited()
    store.revoke_user_sessions.assert_not_awaited()


@pytest.mark.asyncio
async def test_changing_the_password_signs_other_sessions_out_and_tells_the_owner(
    setup, monkeypatch
):
    monkeypatch.setattr(user_routes, "is_email_enabled", lambda: True)
    store = Store(account())
    tasks = BackgroundTasks()
    result = await change(
        store,
        ChangePasswordRequest(old_password=PASSWORD, new_password="Brand-New-Pass-1"),
        tasks=tasks,
    )
    assert "signed out" in result.message
    store.revoke_user_sessions.assert_awaited_once_with("owner", except_sid="here")
    [task] = tasks.tasks
    assert task.func is user_routes.send_password_changed_email
    assert task.args == ("owner@e2e-mail.org",)
    assert task.kwargs == {"first_password": False}


@pytest.mark.asyncio
async def test_changing_the_password_retires_outstanding_reset_links(setup):
    # Like the other sessions it signs out, a reset link someone else holds is
    # a way back in that must not survive the change.
    store = Store(account())
    await change(
        store, ChangePasswordRequest(old_password=PASSWORD, new_password="Brand-New-Pass-1")
    )
    store.delete_user_reset_tokens.assert_awaited_once_with("owner")


@pytest.mark.asyncio
async def test_a_change_writes_only_over_the_password_it_checked(setup, monkeypatch):
    # A reset link redeemed, or another change made, after the current password
    # was checked: written over it, the old password's holder would undo that.
    # The store refuses the write, and the old password is answered as wrong.
    monkeypatch.setattr(user_routes, "is_email_enabled", lambda: True)
    store = Store(account())
    store.set_user_password.side_effect = PasswordChangedError
    tasks = BackgroundTasks()
    with pytest.raises(HTTPException) as exc:
        await change(
            store,
            ChangePasswordRequest(old_password=PASSWORD, new_password="Brand-New-Pass-1"),
            tasks=tasks,
        )
    assert exc.value.status_code == 400
    assert exc.value.detail == "Current password is incorrect."
    assert store.set_user_password.await_args.kwargs == {"replacing": PASSWORD_HASH}
    store.revoke_user_sessions.assert_not_awaited()
    store.delete_user_reset_tokens.assert_not_awaited()
    assert tasks.tasks == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row", [phone_account(), account(email_verified=False)], ids=["no-email", "unverified"]
)
async def test_no_notice_goes_to_an_address_the_owner_never_proved(setup, monkeypatch, row):
    monkeypatch.setattr(user_routes, "is_email_enabled", lambda: True)
    store = Store(row)
    tasks = BackgroundTasks()
    await change(
        store,
        ChangePasswordRequest(
            old_password=PASSWORD, new_password="Brand-New-Pass-1", phone_code="123456"
        ),
        tasks=tasks,
    )
    store.revoke_user_sessions.assert_awaited_once_with("owner", except_sid="here")
    assert tasks.tasks == []


@pytest.mark.asyncio
async def test_a_first_password_on_an_account_with_an_email_says_set(setup, monkeypatch):
    monkeypatch.setattr(user_routes, "is_email_enabled", lambda: True)
    store = Store(phone_account(email="owner@e2e-mail.org"))
    tasks = BackgroundTasks()
    await change(
        store,
        ChangePasswordRequest(new_password="Brand-New-Pass-1", phone_code="123456"),
        tasks=tasks,
    )
    [task] = tasks.tasks
    assert task.kwargs == {"first_password": True}


# -- sending the codes --------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("purpose", ["bind_email", "set_password"])
@pytest.mark.parametrize(
    ("owner", "sent"),
    [(phone_account(), True), (phone_account(id="someone-else"), False)],
)
async def test_owner_codes_go_only_to_the_accounts_own_number(
    setup, monkeypatch, purpose, owner, sent
):
    from serving.utils.jwt import create_access_token

    sender = AsyncMock(return_value=True)
    monkeypatch.setattr(phone_auth_routes, "run_in_threadpool", sender)
    store = Store(phone_account())
    store.get_user_by_phone.return_value = owner
    store.session_is_live = AsyncMock(return_value=True)
    token = create_access_token(user_id="owner", email=None)
    await phone_auth_routes.send_phone_code(
        request(authorization=f"Bearer {token}"),
        PhoneCodeRequest(phone=PHONE, purpose=purpose),
        BackgroundTasks(),
        store,
    )
    # Any other number is sent nothing, and nothing is counted against it.
    reserved = [call.kwargs["user_id"] for call in store.reserve_phone_code.await_args_list]
    assert reserved == (["owner"] if sent else [])
    assert sender.await_count == (1 if sent else 0)


# -- binding a phone ----------------------------------------------------------

NEW_PHONE = "+8613900139000"
SESSION = {"user_id": "owner", "sid": "sid-1"}


@pytest.fixture
def phone_audit(setup, monkeypatch):
    """The phone routes' audit record, with mail on."""
    audit = AsyncMock()
    monkeypatch.setattr(phone_auth_routes, "log_admin_action", audit)
    monkeypatch.setattr(phone_auth_routes, "is_email_enabled", lambda: True)
    return audit


async def bind_phone(store, password=None, tasks=None):
    return await phone_auth_routes.bind_phone(
        request(),
        PhoneBindRequest(phone=NEW_PHONE, code="123456", password=password),
        tasks or BackgroundTasks(),
        SESSION,
        store,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("password", ["", "Wrong-Horse-1"])
async def test_binding_a_phone_without_the_password_spends_no_code_and_binds_nothing(
    phone_audit, password
):
    store = Store(account())
    with pytest.raises(HTTPException) as exc:
        await bind_phone(store, password)
    assert exc.value.status_code == 400
    store.consume_phone_code.assert_not_awaited()
    store.bind_user_phone.assert_not_awaited()
    phone_audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_binding_a_phone_with_the_password_binds_it_and_tells_the_account(phone_audit):
    store = Store(account())
    tasks = BackgroundTasks()
    result = await bind_phone(store, PASSWORD, tasks)

    assert result == {"message": "Phone number bound successfully."}
    kwargs = store.consume_phone_code.call_args.kwargs
    assert (kwargs["phone"], kwargs["purpose"], kwargs["user_id"]) == (NEW_PHONE, "bind", "owner")
    store.bind_user_phone.assert_awaited_once_with("owner", NEW_PHONE)
    [task] = tasks.tasks
    assert task.func is phone_auth_routes.send_phone_bound_email
    assert task.args == ("owner@e2e-mail.org", NEW_PHONE)
    assert phone_audit.await_args.kwargs["action"] == "bind_phone"


@pytest.mark.asyncio
async def test_guessing_the_password_to_bind_a_phone_counts_against_the_login_limit(
    phone_audit, monkeypatch
):
    limiter = AsyncMock(return_value=(False, "account"))
    monkeypatch.setattr(reauth, "check_and_record_login", limiter)
    store = Store(account())
    with pytest.raises(HTTPException) as exc:
        await bind_phone(store, PASSWORD)
    assert exc.value.status_code == 429
    assert limiter.await_args.args[0] == "owner@e2e-mail.org"
    assert limiter.await_args.kwargs["session_id"] == "sid-1"
    store.consume_phone_code.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_wrong_code_after_the_password_binds_nothing(phone_audit):
    store = Store(account())
    store.consume_phone_code.return_value = "invalid"
    with pytest.raises(HTTPException) as exc:
        await bind_phone(store, PASSWORD)
    assert exc.value.status_code == 400
    store.bind_user_phone.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_notice_of_a_bound_phone_goes_to_an_unproven_address(phone_audit):
    store = Store(account(email_verified=False))
    tasks = BackgroundTasks()
    await bind_phone(store, PASSWORD, tasks)
    store.bind_user_phone.assert_awaited_once()
    assert tasks.tasks == []


@pytest.mark.asyncio
async def test_an_account_with_a_verified_phone_binds_no_other(phone_audit, monkeypatch):
    limiter = AsyncMock(return_value=(True, None))
    monkeypatch.setattr(reauth, "check_and_record_login", limiter)
    store = Store(account(phone=PHONE, phone_verified=True))
    with pytest.raises(HTTPException) as exc:
        await bind_phone(store, PASSWORD)
    assert exc.value.status_code == 409
    limiter.assert_not_awaited()
    store.consume_phone_code.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_account_without_a_password_binds_once_its_identity_provider_confirms(
    phone_audit,
):
    store = Store(account(password_hash=None))
    store.list_user_identities.return_value = [{"id": "identity-1"}]
    with pytest.raises(HTTPException) as exc:
        await bind_phone(store)
    assert exc.value.status_code == 400
    assert "organization's sign-in" in exc.value.detail
    store.consume_phone_code.assert_not_awaited()

    store.consume_sso_reauth_proof.return_value = True
    await bind_phone(store)
    proof = store.consume_sso_reauth_proof.await_args.kwargs
    assert (proof["user_id"], proof["sid"], proof["purpose"]) == ("owner", "sid-1", "bind_phone")
    store.bind_user_phone.assert_awaited_once_with("owner", NEW_PHONE)


# -- removing a phone ---------------------------------------------------------


async def unbind_phone(store, password=None):
    return await phone_auth_routes.unbind_phone(
        request(), PhoneUnbindRequest(password=password), SESSION, store
    )


def with_phone(**overrides):
    return account(**{"phone": PHONE, "phone_verified": True} | overrides)


@pytest.mark.asyncio
@pytest.mark.parametrize("password", ["", "Wrong-Horse-1"])
async def test_removing_a_phone_needs_the_password_and_never_takes_a_code(phone_audit, password):
    store = Store(with_phone())
    with pytest.raises(HTTPException) as exc:
        await unbind_phone(store, password)
    assert exc.value.status_code == 400
    store.consume_phone_code.assert_not_awaited()
    store.unbind_user_phone.assert_not_awaited()
    store.revoke_user_sessions.assert_not_awaited()


@pytest.mark.asyncio
async def test_removing_a_phone_signs_every_other_session_out(phone_audit, monkeypatch):
    # With SMS off the number signs nothing in, and it can still be removed.
    monkeypatch.setattr(phone_auth_routes, "is_sms_enabled", lambda: False)
    store = Store(with_phone())
    store.revoke_user_sessions.return_value = 2
    result = await unbind_phone(store, PASSWORD)

    assert result == {"message": "Phone number removed."}
    store.unbind_user_phone.assert_awaited_once_with("owner", PHONE, keep_last_sign_in=True)
    store.revoke_user_sessions.assert_awaited_once_with("owner", except_sid="sid-1")
    audit = phone_audit.await_args.kwargs
    assert audit["action"] == "unbind_phone"
    assert audit["details"] == {"phone": PHONE, "sessions_revoked": 2}


@pytest.mark.asyncio
async def test_an_account_whose_only_proof_is_its_phone_sets_a_password_first(
    phone_audit, monkeypatch
):
    limiter = AsyncMock(return_value=(True, None))
    monkeypatch.setattr(reauth, "check_and_record_login", limiter)
    store = Store(phone_account())
    with pytest.raises(HTTPException) as exc:
        await unbind_phone(store)
    assert exc.value.status_code == 400
    assert exc.value.detail == "Set a password before removing your phone number."
    store.consume_phone_code.assert_not_awaited()
    store.unbind_user_phone.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_number_that_is_the_last_way_in_stays(phone_audit):
    # A phone account that set a password but has no email or login name: the
    # password signs nobody in, so the store finds the number its only way in.
    store = Store(phone_account(password_hash=PASSWORD_HASH))
    store.unbind_user_phone.return_value = "last_sign_in"
    with pytest.raises(HTTPException) as exc:
        await unbind_phone(store, PASSWORD)
    assert exc.value.status_code == 409
    assert exc.value.detail == phone_auth_routes.ONLY_WAY_IN
    store.unbind_user_phone.assert_awaited_once_with("owner", PHONE, keep_last_sign_in=True)
    store.revoke_user_sessions.assert_not_awaited()
    phone_audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_member_confirms_the_removal_at_its_identity_provider(phone_audit):
    # Its old password and its phone sign it in nowhere: its provider confirms.
    store = Store(with_phone())
    store.get_organization_membership = AsyncMock(return_value={"organization_id": "org-1"})
    store.list_user_identities.return_value = [{"id": "identity-1"}]
    with pytest.raises(HTTPException) as exc:
        await unbind_phone(store, PASSWORD)
    assert exc.value.status_code == 400
    store.unbind_user_phone.assert_not_awaited()

    store.consume_sso_reauth_proof.return_value = True
    await unbind_phone(store)
    assert store.consume_sso_reauth_proof.await_args.kwargs["purpose"] == "unbind_phone"
    store.unbind_user_phone.assert_awaited_once_with("owner", PHONE, keep_last_sign_in=True)


@pytest.mark.asyncio
async def test_an_account_with_no_phone_has_nothing_to_remove(phone_audit):
    store = Store(account())
    with pytest.raises(HTTPException) as exc:
        await unbind_phone(store, PASSWORD)
    assert exc.value.status_code == 404
