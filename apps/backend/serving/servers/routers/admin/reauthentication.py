"""The administrator, asked again before a change no session should make alone.

A bearer token proves a session, not a person: a stolen console token holds
administrator access for its lifetime, and ``ADMIN_TOKEN`` for good. What would
outlive that session, or hand out what the deployment keeps secret, asks the
signed-in administrator to prove it is still them first: exporting secret
values, restoring security settings from a backup, changing a security-relevant
setting, raising an account's role, minting an API key for another account,
changing who may use a model.

How they prove it depends on what the account has. One with an authenticator
app gives a code from it (``serving.auth.two_factor``): the session must have
given one within the last few minutes, from the kind of client making this
request, and the console asks for six digits when it has not. One without
gives its password, which is all there is to ask it for -- and which whoever
copied the session may have copied too, so an administrator account is better
off with an authenticator. One that signs in only through an identity provider
(no password, no verified phone) signs in there again first
(``POST /auth/sso/reauth/start`` with purpose :data:`ADMIN_REAUTH_PURPOSE`),
which confirms one action of this session within five minutes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import HTTPException, Request

from serving.auth import sso_accounts
from serving.auth.two_factor import (
    read_session_two_factor,
    request_environment,
    step_up_window,
)
from serving.exceptions import AdminConfirmationRequiredError, TwoFactorRequiredError
from serving.servers.auth import log_admin_action
from serving.servers.deps import get_admin_session_id, get_admin_user_id
from serving.servers.routers.reauth import confirm_account_owner

if TYPE_CHECKING:
    from serving.audit import AuditTarget

#: What a fresh sign-in at an identity provider confirms for an administrator:
#: one guarded change of the session that made it.
ADMIN_REAUTH_PURPOSE = "admin_action"

#: The audit action of a refused confirmation. Its details say of what
#: (``action``) and with which HTTP ``status``.
CONFIRMATION_REFUSED = "confirmation.refused"


async def confirmed_by_two_factor(request: Request, op_store: Any, *, action: str) -> bool:
    """Whether the administrator behind this request has just given a code.

    False for a caller with no authenticator to ask: ``ADMIN_TOKEN``, and an
    account that has not added one. The caller decides what that means.

    Raises:
        TwoFactorRequiredError: 403 when the account has an authenticator and
            this session's code is missing, too old, or from another client.
    """
    user_id = get_admin_user_id(request)
    if user_id is None or op_store is None:
        return False
    state = await read_session_two_factor(op_store, user_id, get_admin_session_id(request))
    if not state.enrolled:
        return False
    reason = state.refusal(request_environment(request), within=step_up_window())
    if reason is not None:
        raise TwoFactorRequiredError(reason, action)
    return True


async def _has_identity(op_store: Any, user_id: str) -> bool:
    """Whether the account signs in through an identity provider at all."""
    try:
        return bool(await op_store.list_user_identities(user_id))
    except RuntimeError:
        # A store that keeps no identities has none.
        return False


async def confirm_administrator(
    request: Request,
    op_store: Any,
    password: str | None,
    *,
    action: str,
    target: AuditTarget | None = None,
    record_refusal: bool = True,
) -> None:
    """Raise unless the administrator behind this request proves it is still them.

    An account with an authenticator is confirmed by a recent code
    (:func:`confirmed_by_two_factor`) and *password* is not looked at. Any
    other account gives its password, checked by :func:`confirm_account_owner`,
    so every attempt counts against the sign-in limits. An account that signs
    in only through an identity provider is confirmed by a fresh sign-in there
    for :data:`ADMIN_REAUTH_PURPOSE` in this very session (the ``sid`` of the
    console token ``verify_admin_access`` admitted), spent once. An
    ``ADMIN_TOKEN`` caller has no account to confirm, and an account without a
    password but with a verified phone is refused: confirming by phone code
    would need a new code purpose.

    A refusal is audited (:data:`CONFIRMATION_REFUSED`), without the password.
    Asking for a code is not one: that is how the console gets a confirmation.

    Args:
        request: The admin request; ``verify_admin_access`` has run on it.
        op_store: The operational store, to read the account.
        password: What the administrator typed, if anything.
        action: What is being confirmed, as the start of a sentence
            ("Exporting secret values").
        target: The account *action* is about, if it is about one: a refusal is
            recorded against it, and so erased with it.
        record_refusal: False for a caller that audits a refusal itself.

    Raises:
        HTTPException: 403 for the admin token; 400 for an account without a
            password or a wrong or missing one, or a provider-only account
            that has not just signed in again; 429 when rate-limited.
        TwoFactorRequiredError: 403 when the account has an authenticator and
            the session owes a code.
    """
    try:
        await _confirm(request, op_store, password, action=action)
    except HTTPException as exc:
        if record_refusal:
            await log_admin_action(
                op_store,
                action=CONFIRMATION_REFUSED,
                actor=getattr(request.state, "audit_actor", None),
                target=target,
                details={"action": action, "status": exc.status_code},
                success=False,
            )
        raise


async def _confirm(request: Request, op_store: Any, password: str | None, *, action: str) -> None:
    """Do what :func:`confirm_administrator` says, but for the audit row of a refusal."""
    user_id = get_admin_user_id(request)
    if user_id is None:
        raise HTTPException(
            status_code=403,
            detail=f"{action} needs an administrator's password. Sign in to the console as an "
            "administrator: the admin token cannot confirm it.",
        )
    if await confirmed_by_two_factor(request, op_store, action=action):
        return
    user_row = await op_store.get_user_by_id(user_id) if op_store else None
    if not user_row:
        raise HTTPException(status_code=403, detail="Admin account not found.")
    if not user_row.get("password_hash"):
        if sso_accounts.confirms_through_provider(user_row) and await _has_identity(
            op_store, user_id
        ):
            await confirm_account_owner(
                request,
                op_store,
                user_row,
                password=None,
                phone_code=None,
                purpose=ADMIN_REAUTH_PURPOSE,
                sid=get_admin_session_id(request),
            )
            return
        raise HTTPException(
            status_code=400,
            detail=f"{action} needs your password, and this account has none. Set one in "
            "Settings first.",
        )
    await confirm_account_owner(
        request,
        op_store,
        user_row,
        password=password,
        phone_code=None,
        purpose="config_backup",
        sid=get_admin_session_id(request),
    )


async def ask_then_confirm_administrator(
    request: Request,
    op_store: Any,
    password: str | None,
    *,
    action: str,
    target: AuditTarget | None = None,
    record_refusal: bool = True,
) -> None:
    """Confirm *action* as :func:`confirm_administrator` does, asking for it first.

    For a change that needs confirming only sometimes, which the console cannot
    know before it sends it: a signed-in administrator whose request carries no
    ``password`` at all is answered 403 ``ADMIN_CONFIRMATION_REQUIRED`` before
    any proof is checked, so asking spends no sign-in attempt, and the console
    sends the request again with one. An empty ``password`` confirms with a
    recent authenticator code or a fresh single sign-on instead. ``ADMIN_TOKEN``
    has no account and is refused, as by :func:`confirm_administrator`. Asking
    is not audited; a refusal is, as there.

    Raises:
        AdminConfirmationRequiredError: 403, asking the signed-in administrator
            to confirm.
        HTTPException: 403 for the admin token; 400 or 429 for a refused
            confirmation.
        TwoFactorRequiredError: 403 when the session owes a code.
    """
    if password is None and get_admin_user_id(request) is not None:
        raise AdminConfirmationRequiredError(action)
    await confirm_administrator(
        request,
        op_store,
        password or None,
        action=action,
        target=target,
        record_refusal=record_refusal,
    )
