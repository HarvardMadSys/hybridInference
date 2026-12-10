"""When ``ADMIN_EMAILS`` makes an account an administrator: the one rule every path applies.

``ADMIN_EMAILS`` names addresses whose accounts become administrators without
anyone giving them the role. It is a seed, not a grant: it raises only an
account still at the default role ``free``, so a role given in
**Admin → Users** stays as it was. And it raises one only once its address is
verified (``email_verified``): the role is for the owner of the address, and
an address nobody proved is only what someone typed at sign-up. It runs
wherever a token is minted -- sign-in (``POST /auth/login``) and every later
token of a signed-in account
(:func:`serving.auth.browser_sessions.issue_account_token`: a refresh, an
account switch, and so the first refresh after a single sign-on or phone
sign-in) -- through :func:`seed_admin_role`, and at every gateway start, where
``PostgresOperationalStore.initialize`` applies the same rule in one statement.

Either way the role is written by one conditional statement that decides the
rule again where it writes, so a role an administrator gives or takes in the
meantime is never overwritten, and with an audit row in the same transaction
(``admin_emails.promote``, by the system, the account its target), which the
administrator-activity monitor reports
(``serving.admin.admin_activity_monitor``).

Taking the role away is the exception: a listed account lowered to ``free``
would be raised once it qualifies. So the gateway refuses to lower a listed
account to ``free`` (409, before it checks any confirmation or writes
anything, so a suspension sent with it is refused too:
``serving.servers.routers.admin.users``). The address comes out of
``ADMIN_EMAILS`` first, and the role changes once that has applied, or the
account is suspended on its own, which revokes its sessions. Any other role
an administrator gives it stays.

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

from typing import TYPE_CHECKING, Any

from serving.auth.two_factor import admin_two_factor_required
from serving.config.settings import is_admin_email
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from serving.storage.base import PromotionTrigger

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
    trigger: PromotionTrigger,
    password_hash: str | None = None,
) -> str:
    """Return the role to sign *user_id* in with, raising it to ``admin`` first if listed.

    The answer is *role* (``free`` when unset), unless :func:`awaits_promotion`
    holds. Then the store tries to raise the account
    (:meth:`~serving.storage.base.OperationalStore.promote_listed_account`,
    told what *trigger* it is for the audit row): a write that requires again
    the address, its verification, the default role and, while administrators
    need a second factor, a confirmed authenticator. A password sign-in passes
    the *password_hash* it checked the password against, and the write
    requires that too, as storing the sign-in's session does: a sign-in whose
    password was reset or changed before this write raises nothing. One
    refused only after it, for a password changed since or a browser cookie
    rotated meanwhile, has raised the account already. If it raised the
    account the answer is ``admin``; if not, the account is read again and the
    answer is the role it holds now, which another sign-in or the start-up seed
    may have raised, or an administrator changed, since *role* was read.
    Nothing is read or written for any other account.
    """
    user_role = role or "free"
    if not awaits_promotion(email, user_role, email_verified):
        return user_role
    require_authenticator = admin_two_factor_required()
    if await op_store.promote_listed_account(
        user_id,
        email=email or "",
        require_authenticator=require_authenticator,
        trigger=trigger,
        password_hash=password_hash,
    ):
        logger.info(f"Bootstrap-seeded user {user_id} to admin (ADMIN_EMAILS)")
        return "admin"
    # Not raised: the account has no authenticator while administrators need
    # one, or it changed after it was read (another role, another address, or
    # raised already by another sign-in or the start-up seed). Administrator
    # access needs a code from an authenticator, so the role waits for the
    # account to have one. Whose it is, this cannot tell: anyone with the
    # account's password who adds theirs is raised too, which is why
    # deployment.md asks the owner to add one before the address is listed.
    # The token carries the role the account holds now, not the one read
    # before the write. Debug: it is decided again at every sign-in and token
    # refresh.
    current = await op_store.get_user_by_id(user_id)
    current_role = (current or {}).get("role") or user_role
    logger.debug(
        "ADMIN_EMAILS account %s not raised here; it holds %s (no authenticator while one "
        "is required, or the account changed)",
        user_id,
        current_role,
    )
    return current_role
