"""Which account an identity from an identity provider signs in to.

Works from a protocol-neutral :class:`~serving.auth.oidc.ExternalIdentity` and
the provider's shared settings; nothing here knows how the identity was
obtained. The decisions, in order:

1. An identity that is already linked signs in to its account, through the
   provider it was linked through and no other.
2. Otherwise the provider's email must be trusted: verified, and in a domain
   this provider answers for. A provider vouches only for its own domains.
3. An account with that email, if not active, refuses the sign-in.
4. An active one is linked without asking only when every condition of
   automatic linking holds; otherwise the identity waits for the account's
   owner to sign in and accept it (a pending link).
5. With no such account, one is created when the provider allows it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from serving import organizations
from serving.auth.browser_sessions import email_verification_required
from serving.config import sso as sso_config
from serving.config.settings import is_admin_email
from serving.schemas_auth import SsoIdentity, SsoProviderRef, display_name_from_provider
from serving.setup_state import refresh_setup_state
from serving.storage import sso as sso_store
from serving.storage.base import OrganizationSuspendedError
from serving.utils.email_blocklist import is_email_domain_blocked
from serving.utils.jwt import generate_ulid
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Collection

    from serving.auth.oidc import ExternalIdentity
    from serving.config.sso import SsoProvider

logger = get_logger(__name__)

#: Why a sign-in was refused, as the sign-in page is told.
RefusalCode = Literal[
    "email_untrusted",
    "identity_conflict",
    "identity_in_use",
    "no_account",
    "pending",
    "suspended",
    "organization_suspended",
    "inactive",
    "unavailable",
    "organization_connection",
    "failed",
]


@dataclass(frozen=True)
class Resolution:
    """What a completed sign-in at an identity provider leads to.

    Exactly one of three: ``user`` to sign in (with ``identity_id``, the
    identity that did), ``pending_link`` when the identity must wait for an
    existing account's owner, or ``refused`` with the reason. ``created`` marks
    an account this sign-in created, also when it then waits for approval.
    """

    user: dict[str, Any] | None = None
    identity_id: str | None = None
    pending_link: bool = False
    refused: RefusalCode | None = None
    created: dict[str, Any] | None = None
    #: The organization this sign-in made the account a member of, if it did.
    joined_organization: str | None = None


def page_code(refusal: RefusalCode) -> str:
    """The code the sign-in page is told for *refusal*.

    A member of a suspended organization is told what a suspended account is
    told. The page has a message for that, and a code of its own would be a
    change of what the page must know. The login event keeps the two apart.
    """
    return "suspended" if refusal == "organization_suspended" else refusal


async def organization_refusal(op_store: Any, user: dict[str, Any]) -> RefusalCode | None:
    """The refusal for an account whose organization is suspended; None when none is.

    Read without the cache: a sign-in starts a session, and it must not start
    one on an answer up to a minute old.
    """
    suspended = await organizations.suspended_organization_of(op_store, user["id"], fresh=True)
    return "organization_suspended" if suspended is not None else None


def status_refusal(status: str | None) -> RefusalCode | None:
    """The refusal an account's status calls for; None when it may sign in."""
    if status == "active":
        return None
    if status == "pending_approval":
        return "pending"
    if status == "suspended":
        return "suspended"
    return "inactive"


def email_trusted(provider: SsoProvider, identity: ExternalIdentity) -> bool:
    """Whether the provider's email for this identity may be acted on.

    It must be in a domain the provider answers for, and verified -- by the
    provider's own word, or by the deployment's when the provider never says.
    Trusting ``email_verified`` from any provider for any domain is what lets
    an identity at one organization claim an account that belongs to another.
    """
    if not identity.email or not provider.answers_for(identity.email):
        return False
    return identity.email_verified is True or provider.assume_email_verified


def is_administrator(user: dict[str, Any]) -> bool:
    """Whether an account is an administrator, or has an ``ADMIN_EMAILS`` address.

    Such an address makes the account one on its next token once the address
    is verified (:mod:`serving.auth.admin_emails`).
    """
    return user.get("role") == "admin" or is_admin_email(user.get("email"))


async def may_auto_link(provider: SsoProvider, user: dict[str, Any]) -> bool:
    """Whether an identity may be linked to *user* without its owner accepting.

    The account's ``email_verified`` flag alone is not proof: sign-up used to
    mark every new address verified while the deployment did not require
    verification, and older accounts keep that mark. So the deployment must
    require verification now, and an administrator is never linked without
    accepting.
    """
    return bool(
        provider.auto_link
        and user.get("email_verified")
        and not is_administrator(user)
        and await email_verification_required()
    )


def serves(provider: SsoProvider, link: dict[str, Any]) -> bool:
    """Whether the linked identity *link* signs in and confirms through *provider*."""
    return sso_config.serves_identity(
        provider, link["provider_id"], link["issuer"], link.get("email")
    )


def _provider_of(link: dict[str, Any]) -> SsoProvider | None:
    return sso_config.provider_for_identity(link["provider_id"], link["issuer"], link.get("email"))


def identity_summary(row: dict[str, Any]) -> SsoIdentity:
    """Describe a linked identity, naming its provider as it is configured now."""
    provider = _provider_of(row)
    return SsoIdentity(
        id=row["id"],
        provider_id=provider.id if provider else row["provider_id"],
        provider_name=provider.display_name if provider else row["provider_id"],
        email=row.get("email"),
        linked_at=row["created_at"],
        last_login_at=row.get("last_login_at"),
        available=provider is not None,
    )


async def identity_summaries(op_store: Any, user_id: str) -> list[SsoIdentity]:
    """Describe an account's linked identities; none from a store that keeps none."""
    try:
        rows = list(await op_store.list_user_identities(user_id))
    except RuntimeError:
        return []
    return [identity_summary(row) for row in rows]


def provider_ref(provider: SsoProvider | None) -> SsoProviderRef | None:
    """A provider as an account's own pages may show it."""
    return SsoProviderRef(id=provider.id, name=provider.display_name) if provider else None


def confirms_through_provider(user: dict[str, Any]) -> bool:
    """Whether an account has neither a password nor a verified phone to confirm with."""
    return not user.get("password_hash") and not (user.get("phone") and user.get("phone_verified"))


async def loses_sign_in(op_store: Any, user: dict[str, Any], switched_off: Collection[str]) -> bool:
    """Whether switching ``SSO_PROVIDERS`` entries off leaves an account no way to sign in.

    True when an identity of the account signs in through one of the entries
    *switched_off*, and the account has no password, no verified phone, and no
    identity that an entry which stays on serves. "Serves" is
    :func:`serving.config.sso.provider_for_identity`: an identity follows an
    entry whose id changed, so the ids alone do not say.

    Stricter than the disconnect of an identity
    (``unlink_user_identity``), which counts any other identity, also one
    whose entry is switched off already: here that would let the account
    pass and then lose its sign-in.
    """
    if not switched_off or not confirms_through_provider(user):
        return False
    touched = stays = False
    for row in await op_store.list_user_identities(user["id"]):
        provider = sso_config.provider_for_identity(
            row["provider_id"], row["issuer"], row.get("email")
        )
        if provider is None:
            continue  # it signs in through no entry today
        if provider.id in switched_off:
            touched = True
        else:
            stays = True
    return touched and not stays


async def account_provider(op_store: Any, user_id: str) -> SsoProvider | None:
    """The offered provider an account most recently signed in through, if any."""
    try:
        identities = list(await op_store.list_user_identities(user_id))
    except RuntimeError:
        # A store that does not keep identities has none to offer.
        return None
    identities.sort(key=lambda row: row.get("last_login_at") or row["created_at"], reverse=True)
    membership = await organizations.membership_of(op_store, user_id)
    user = (await op_store.get_user_by_id(user_id) or {}) if membership else {}
    for identity in identities:
        provider = _provider_of(identity)
        if provider is None:
            continue
        # A member signs in, and confirms, only through its organization's
        # connections; an identity it linked before it joined is not one.
        if await organizations.refuses_connection(op_store, user, provider.id, membership):
            continue
        return provider
    return None


async def resolve_sign_in(
    op_store: Any, provider: SsoProvider, identity: ExternalIdentity
) -> Resolution:
    """Decide what a completed sign-in at *provider* leads to.

    Writes at most one of: a link to an existing account, or a new account
    with its identity. A pending link is the caller's to record, because it is
    bound to the caller's browser.
    """
    resolution = await _resolve(op_store, provider, identity)
    if resolution is None:
        # The email or the identity was taken between the lookups and the
        # write; a second pass sees whoever took it.
        resolution = await _resolve(op_store, provider, identity)
    return resolution or Resolution(refused="failed")


async def _resolve(
    op_store: Any, provider: SsoProvider, identity: ExternalIdentity
) -> Resolution | None:
    linked = await op_store.get_user_identity(identity.issuer, identity.subject)
    if linked is not None:
        if not serves(provider, linked):
            # Linked through another provider with the same issuer. That one's
            # required claims and its switch decide for this identity, and a
            # sign-in through this provider answers to neither.
            logger.warning(
                f"Single sign-on at {provider.id} refused identity {linked['id']}: "
                f"it signs in through provider {linked['provider_id']}"
            )
            return Resolution(refused="failed")
        user = await op_store.get_user_by_id(linked["user_id"])
        if user is None:
            return Resolution(refused="failed")
        refusal = status_refusal(user.get("status")) or await organization_refusal(op_store, user)
        if refusal is not None:
            return Resolution(refused=refusal)
        membership = await organizations.membership_of(op_store, user["id"])
        if await organizations.refuses_connection(op_store, user, provider.id, membership):
            # The account is a member, and this provider is not one of its
            # organization's connections: only those sign a member in.
            logger.warning(
                f"Single sign-on at {provider.id} refused member {user['id']}: "
                "the provider is not a connection of its organization"
            )
            return Resolution(refused="organization_connection")
        return Resolution(user=user, identity_id=linked["id"])

    if not email_trusted(provider, identity):
        return Resolution(refused="email_untrusted")
    email = identity.email or ""

    user = await op_store.get_user_by_email(email)
    if user is not None:
        refusal = status_refusal(user.get("status")) or await organization_refusal(op_store, user)
        if refusal is not None:
            # Also an account that was deleted: its email stays taken, as it
            # does for signup.
            return Resolution(refused=refusal)
        held = await op_store.list_user_identities(user["id"])
        if any(row["issuer"] == identity.issuer for row in held):
            # The provider recreated the user, or gave the address to someone
            # else. The gateway cannot tell which, so it replaces nothing.
            return Resolution(refused="identity_conflict")
        membership = await organizations.membership_of(op_store, user["id"])
        if await organizations.refuses_connection(op_store, user, provider.id, membership):
            # Linked, this identity would sign the member in through a provider
            # its organization does not hold. Before the pending link too:
            # accepting one would link it.
            return Resolution(refused="organization_connection")
        if not await may_auto_link(provider, user):
            return Resolution(pending_link=True)
        identity_id = generate_ulid()
        outcome = await op_store.link_user_identity(
            identity_id=identity_id,
            user_id=user["id"],
            provider_id=provider.id,
            issuer=identity.issuer,
            subject=identity.subject,
            email=email,
        )
        if outcome == sso_store.LINKED:
            linked = await op_store.get_user_identity(identity.issuer, identity.subject)
            return Resolution(
                user=user,
                identity_id=linked["id"] if linked else identity_id,
                joined_organization=await organizations.joined_organization(
                    op_store, user["id"], membership
                ),
            )
        if outcome == sso_store.ISSUER_CONFLICT:
            return Resolution(refused="identity_conflict")
        if outcome == sso_store.ACCOUNT_INACTIVE:
            return Resolution(refused="inactive")
        if outcome == sso_store.OTHER_ORGANIZATION:
            # The account is a member of another organization than this
            # provider's: an account belongs to one.
            return Resolution(refused="failed")
        return None

    if not provider.auto_create:
        return Resolution(refused="no_account")
    if is_admin_email(email) or is_email_domain_blocked(email):
        # An ADMIN_EMAILS address becomes an administrator on its next token:
        # such an account is made the existing way and then linked by its
        # owner, never created from a provider's assertion.
        return Resolution(refused="no_account")
    if await refresh_setup_state():
        # First-run setup has not created the administrator yet.
        return Resolution(refused="unavailable")

    user_id, identity_id = generate_ulid(), generate_ulid()
    status = "pending_approval" if provider.require_approval else "active"
    try:
        created = await op_store.create_sso_user(
            user_id=user_id,
            email=email,
            # Cleaned rather than refused: a name the provider holds must not
            # keep its member from signing in.
            user_name=display_name_from_provider(identity.name),
            role=provider.default_role,
            status=status,
            identity_id=identity_id,
            provider_id=provider.id,
            issuer=identity.issuer,
            subject=identity.subject,
        )
    except OrganizationSuspendedError:
        # The provider belongs to a suspended organization: no account is made.
        return Resolution(refused="organization_suspended")
    if not created:
        return None
    user = await op_store.get_user_by_id(user_id)
    if user is None:
        return Resolution(refused="failed")
    logger.info(f"Single sign-on created user {user_id} via {provider.id} [status={status}]")
    joined = await organizations.joined_organization(op_store, user_id, None)
    if status != "active":
        return Resolution(refused="pending", created=user, joined_organization=joined)
    return Resolution(user=user, identity_id=identity_id, created=user, joined_organization=joined)
