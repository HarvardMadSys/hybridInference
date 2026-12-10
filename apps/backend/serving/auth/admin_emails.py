"""When ``ADMIN_EMAILS`` makes an account an administrator: the one rule every path applies.

``ADMIN_EMAILS`` names addresses whose accounts become administrators without
anyone giving them the role. It is a seed, not a grant: it raises only an
account still at the default role ``free``, so a role given or taken away in
**Admin → Users** stays as it was. And it raises one only once its address is
verified (``email_verified``): the role is for the owner of the address, and
an address nobody proved is only what someone typed at sign-up. It runs
wherever a token is minted -- sign-in (``POST /auth/login``) and every later
token of a signed-in account
(:func:`serving.auth.browser_sessions.issue_account_token`: a refresh, an
account switch, and so the first refresh after a single sign-on or phone
sign-in) -- through :func:`seed_admin_role`, and at every gateway start, where
``PostgresOperationalStore.initialize`` applies the same rule in one statement.

While ``ADMIN_TWO_FACTOR_REQUIRED`` is on, an account is raised only once it
has a confirmed authenticator, as **Admin → Users** gives the role only then
(``serving.servers.routers.admin.users``). Until then it signs in at its own
role, and its two-factor status tells it that administrator access waits for
an authenticator (:func:`awaits_promotion`); the first token after one is
added is an administrator's. Whoever adds it: someone else with the account's
password can add theirs first, so the owner should add one before the address
is listed.
"""

from __future__ import annotations

from typing import Any

from serving.auth.two_factor import admin_two_factor_required, has_authenticator
from serving.config.settings import is_admin_email
from serving.utils.logging import get_logger

logger = get_logger(__name__)


def awaits_promotion(email: str | None, role: str | None, email_verified: bool | None) -> bool:
    """Whether ``ADMIN_EMAILS`` raises an account with *email*, *role* and *email_verified*.

    True for a listed, verified address on an account still at ``free``. An
    account without an email never matches, nor does one whose address is
    unverified or one given any other role.
    """
    return bool(email_verified) and (role or "free") == "free" and is_admin_email(email)


async def seed_admin_role(
    op_store: Any,
    *,
    user_id: str,
    email: str | None,
    role: str | None,
    email_verified: bool | None,
) -> str:
    """Return the role to sign *user_id* in with, raising it to ``admin`` first if listed.

    The answer is *role* (``free`` when unset), unless :func:`awaits_promotion`
    holds and, while administrators need a second factor, the account has a
    confirmed authenticator: then the stored role becomes ``admin``, and so is
    the answer. The authenticator is read only for a listed, verified ``free``
    account while the requirement is on.
    """
    user_role = role or "free"
    if not awaits_promotion(email, user_role, email_verified):
        return user_role
    if admin_two_factor_required() and not has_authenticator(
        await op_store.get_two_factor(user_id)
    ):
        # Administrator access needs a code from an authenticator, so the
        # role waits for the account to have one. Whose it is, this cannot
        # tell: anyone with the account's password who adds theirs is raised
        # too, which is why deployment.md asks the owner to add one before
        # the address is listed. Debug: it is decided again at every sign-in
        # and token refresh of the account.
        logger.debug(
            "ADMIN_EMAILS account %s stays %s until it has an authenticator "
            "(ADMIN_TWO_FACTOR_REQUIRED)",
            user_id,
            user_role,
        )
        return user_role
    await op_store.update_user_fields(user_id, role="admin")
    logger.info(f"Bootstrap-seeded user {user_id} to admin (ADMIN_EMAILS)")
    return "admin"
