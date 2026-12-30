"""Abstract base classes for the storage layer.

Two separate store contracts reflecting the gateway architecture:
- OperationalStore: users, api_keys, auth_sessions, tokens, audit
- LogStore: api_logs

No implementation details or SQL in this file — just the contracts.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
    from datetime import date, datetime
    from decimal import Decimal

    from serving.accounting import AccountingPolicy
    from serving.analytics.duplicate_accounts import AccountScan
    from serving.audit import AuditActor, AuditTarget
    from serving.storage.organizations import AccountsOf


@dataclass
class ProviderKeyRow:
    """Masked row for a runtime-managed upstream provider API key."""

    id: str
    provider: str
    key_prefix: str
    label: str | None
    status: str
    created_at: datetime
    # Lowest user role allowed to spend this key. ``"free"`` (the default) means
    # every tier shares it; anything higher reserves the key for that tier and up.
    min_role: str = "free"


@dataclass
class ProviderDefinitionRow:
    """Persisted upstream provider definition, override, or disabled marker.

    ``serves_without_key`` records that an administrator created the provider
    without a key, as a server that takes none. Adding a key row for the
    provider clears it (the ``provider_key_added`` trigger), so it never
    describes a provider that was given a key.
    """

    provider: str
    display_name: str
    adapter_kind: str
    default_base_url: str
    status: str
    created_at: datetime
    updated_at: datetime
    serves_without_key: bool = False


# ---------------------------------------------------------------------------
# Shared types
# ---------------------------------------------------------------------------

Row = dict[str, Any]
"""Generic row type returned by store methods (column-name → value)."""

USER_PREFERENCES_MAX_BYTES = 16 * 1024
"""More than an account's preferences take today, as JSON text.

The models an administrator disabled for the account, the largest entry, come
to a few KiB even listing every model of a deployment of dozens; the language
choice is under 100 bytes.
"""

ADMIN_EMAILS_PROMOTION = "admin_emails.promote"
"""The audit action of ``ADMIN_EMAILS`` raising an account to ``admin``.

Written by the system, in the transaction that raises it, with the account as
the target and the address and the trigger (:data:`PromotionTrigger`) in the
details; the administrator-activity monitor reports it
(``serving.admin.admin_activity_monitor``). Permanently deleting the account
keeps the row, with the trigger alone in its details
(:meth:`OperationalStore.hard_delete_user`).
"""

PromotionTrigger = Literal["sign_in", "token", "startup"]
"""What raised an account through ``ADMIN_EMAILS``: its sign-in, a later token
of a signed-in account (a refresh or an account switch), or a gateway start."""

SignupConsent = Literal["terms", "research", "none"]
"""What an account confirmed when it was created: ``users.signup_consent``.

``terms`` is the deployment's Terms of Service (age and terms). ``research`` is
those and consent to research participation and research data sharing, which
sign-up asks for while ``signup_research_consent`` is on. ``none`` is an
account created without a consent step: by single sign-on, by first-run setup
(the first administrator), or as a service account. NULL in the column is an
account created before the gateway recorded this.
"""

BrowserSignIn = Literal["signed_in", "retired", "changed"]
"""How :meth:`OperationalStore.sign_in_to_browser_session` ended.

``signed_in`` when the account was added and the cookie hash replaced;
otherwise nothing changed, because the browser session is ``retired`` or its
cookie hash ``changed`` since the sign-in read it.
"""


class AccountKeyDeleteResult(NamedTuple):
    """The outcome for one account key. Only a changed key names its owner."""

    status: Literal["revoked", "deleted", "not_found", "holds_account_limits", "invalid_status"]
    key_owner: str | None = None
    #: Whether revoking the key undid the account's binding to the application it was for.
    disconnected_application: bool = False


class AccountKeysNotFoundError(Exception):
    """The account has neither a key row nor a standing key suspension or expiry."""


class NoLiveKeyError(Exception):
    """The requested update needs an unrevoked key and the account has none."""


class CostIncrement(NamedTuple):
    """One addition to the cost counters (``user_daily_cost``, ``api_key_daily_cost``).

    *cost_usd* and *requests* are added to the user's counter for *day*, and
    to the key's when *api_key_id* is set. *requests* counts the requests the
    cost sums, so coalescing several into one increment keeps the counts.

    *cost_amount* is the exact native amount on a non-USD ledger, which the
    native counters (``cost_amount``) are written with; *cost_usd* is then its
    USD equivalent. None means the increment is USD only, and a non-USD store
    records it at the fixed policy rate.
    """

    user_id: str
    day: str
    api_key_id: int | None
    cost_usd: Decimal | float
    requests: int = 1
    project_id: str | None = None
    cost_amount: Decimal | None = None

    def ledger_amount(self, policy: AccountingPolicy) -> Any:
        """What this increment adds to the counters *policy*'s ledger keeps its record in.

        A USD ledger adds :attr:`cost_usd`, as it always has. A native one adds
        the exact :attr:`cost_amount`, or a USD-only increment at the fixed rate.
        """
        if not policy.native:
            return self.cost_usd
        if self.cost_amount is not None:
            return self.cost_amount
        return policy.from_usd(self.cost_usd)


class CostWriteOutcomeUnknown(Exception):
    """A write of cost increments may or may not have been applied.

    Raised when the connection failed after the transaction's COMMIT was sent
    and the database could not then say how that transaction ended. Retrying
    could count the costs twice; the caller decides.
    """

    def __init__(self, xid: int) -> None:
        """Record the transaction id whose outcome is unknown."""
        super().__init__(f"outcome of cost counter transaction {xid} is unknown")
        self.xid = xid


class SettingsLimitReached(Exception):
    """A new ``site_settings`` row would pass a limit on how many rows a key prefix holds.

    Raised by :meth:`OperationalStore.insert_setting_within_limits`, which then
    wrote nothing.
    """

    def __init__(self, prefix: str, most: int) -> None:
        """Record the limit the row would have passed."""
        super().__init__(f"at most {most} settings may start with {prefix!r}")
        self.prefix = prefix
        self.most = most


class ResetRedemption(NamedTuple):
    """How :meth:`OperationalStore.redeem_reset_token` ended.

    *outcome* is ``"reset"`` when the password was replaced, and otherwise why
    the link was refused: ``"invalid"`` (no such link, or no such account),
    ``"used"``, ``"expired"``, or ``"sso_only"`` (the account is a member of
    an organization, which has no password). *user_id* is the account reset,
    for ``"reset"`` only.
    """

    outcome: Literal["reset", "invalid", "used", "expired", "sso_only"]
    user_id: str | None = None


# ---------------------------------------------------------------------------
# Column allowlists for dynamic UPDATE methods
# ---------------------------------------------------------------------------
# Maps external field name → canonical DB column name.  Only these columns
# may be passed to update_user_fields / update_key.  The mapping is 1:1
# today but interpolating from .values() guarantees only known-safe
# identifiers ever reach SQL, even if external names diverge later.

USERS_MUTABLE_COLUMNS: dict[str, str] = {
    "email": "email",
    "password_hash": "password_hash",
    "user_name": "user_name",
    "preferences": "preferences",
    "role": "role",
    "email_verified": "email_verified",
    "status": "status",
    "approval_note": "approval_note",
    "reviewed_at": "reviewed_at",
    "reviewed_by": "reviewed_by",
    "last_login_at": "last_login_at",
    "max_concurrent_requests": "max_concurrent_requests",
    "admin_note": "admin_note",
    "suspension_message": "suspension_message",
}

API_KEYS_MUTABLE_COLUMNS: dict[str, str] = {
    "user_name": "user_name",
    "status": "status",
    "quota_daily_cost_usd": "quota_daily_cost_usd",
    "quota_monthly_cost_usd": "quota_monthly_cost_usd",
    "quota_daily_cost_amount": "quota_daily_cost_amount",
    "quota_monthly_cost_amount": "quota_monthly_cost_amount",
    "expires_at": "expires_at",
    "last_used_at": "last_used_at",
    "notes": "notes",
    "metadata": "metadata",
    "account_id": "account_id",
}

#: The fields of a key's ``metadata`` that only API key authorization writes,
#: naming the application that created the key
#: (``serving.utils.key_authorization.key_metadata``). A model reserved for an
#: application is served to that application's keys and to administrators
#: alone (``serving.reserved_models``), so no administrator's metadata may set them,
#: and an account-wide metadata write keeps each key's own.
KEY_APPLICATION_METADATA_FIELDS = ("created_by", "callback_host")


# ---------------------------------------------------------------------------
# OperationalStore — users, keys, sessions, tokens, audit
# ---------------------------------------------------------------------------


class OrganizationSuspendedError(RuntimeError):
    """A sign-in would make an account a member of a suspended organization.

    Raised by a store that was asked to create an account through a connection
    of such an organization. Nothing was written.
    """


class PasswordChangedError(Exception):
    """An account's password is no longer the one a caller checked.

    Raised by :meth:`OperationalStore.set_user_password` when asked to replace
    a password that a reset or another change has replaced since the caller
    checked it. Nothing was written.
    """


class OrganizationsUnavailableError(RuntimeError):
    """This store keeps no organizations.

    For a store that has none, to raise from its organization methods; the
    stores here all have them. A caller that treats such a store as one with
    no organization catches this and nothing wider: a :class:`RuntimeError` is
    also what a store raises when it cannot answer now
    (:class:`~serving.storage.pools.DatabaseBusyError`), and an account whose
    organization could not be read is not an account in none.
    """

    def __init__(self) -> None:
        super().__init__("Organizations are unavailable in this store")


class OperationalStore(ABC):
    """Abstract interface for operational data (users, keys, sessions, tokens, audit).

    Every method is async.  Implementations must never raise
    ``NotImplementedError`` — each store fully satisfies this contract.
    """

    # -- lifecycle -----------------------------------------------------------

    @abstractmethod
    async def initialize(self) -> None:
        """Create tables/indexes and run any idempotent migrations."""

    @abstractmethod
    async def cleanup(self) -> None:
        """Release connections / close pools."""

    @abstractmethod
    async def health_check(self) -> bool:
        """Return True if the store is reachable and healthy."""

    # -- phone authentication ------------------------------------------------

    @abstractmethod
    async def get_user_by_phone(self, phone: str) -> Row | None:
        """Fetch an account by its canonical phone number."""

    @abstractmethod
    async def create_phone_user(
        self,
        *,
        user_id: str,
        phone: str,
        user_name: str,
        status: str,
        signup_reason: str | None,
        signup_consent: SignupConsent | None = None,
    ) -> bool:
        """Create a verified phone-only identity, refusing duplicate identifiers."""

    @abstractmethod
    async def bind_user_phone(self, user_id: str, phone: str) -> bool:
        """Bind a verified phone atomically without replacing or merging identities."""

    @abstractmethod
    async def unbind_user_phone(self, user_id: str, phone: str, *, keep_last_sign_in: bool) -> str:
        """Remove *phone* from an account, optionally keeping its last way in."""

    @abstractmethod
    async def bind_user_email(self, user_id: str, email: str) -> bool:
        """Bind or update a verified email atomically without merging identities."""

    @abstractmethod
    async def reserve_phone_code(
        self,
        *,
        phone: str,
        purpose: str,
        user_id: str | None,
        challenge_id: str,
        code_hash: str,
        ip: str,
        limits: dict[str, int],
    ) -> int:
        """Reserve a send within shared quotas and install an inactive challenge."""

    @abstractmethod
    async def activate_phone_code(self, challenge_id: str) -> bool:
        """Activate only the challenge acknowledged by the SMS provider."""

    @abstractmethod
    async def invalidate_phone_code(self, challenge_id: str) -> None:
        """Remove a failed delivery without removing another concurrent challenge."""

    @abstractmethod
    async def consume_phone_code(
        self,
        *,
        phone: str,
        purpose: str,
        user_id: str | None,
        code_hash: str,
        ip: str | None,
        max_attempts: int,
        phone_limit: int,
        ip_limit: int,
    ) -> str:
        """Record bounded attempts and atomically consume a matching challenge once."""

    @abstractmethod
    async def create_phone_session(
        self,
        *,
        session_id: str,
        user_id: str,
        phone: str,
        sid: str,
        expires_at: datetime,
        ip: str,
        user_agent: str | None,
    ) -> bool:
        """Issue a session, timestamp, and success event under an active-owner lock."""

    @abstractmethod
    async def record_phone_login_event(
        self,
        *,
        phone: str,
        email: str | None,
        outcome: str,
        failure_reason: str | None,
        user_id: str | None,
        ip: str,
        user_agent: str | None,
    ) -> None:
        """Record phone login outcomes without fabricating an email."""

    # -- single sign-on ------------------------------------------------------

    @abstractmethod
    async def get_user_identity(self, issuer: str, subject: str) -> Row | None:
        """Fetch the identity an identity provider vouches for, if it is linked."""

    @abstractmethod
    async def list_user_identities(self, user_id: str) -> list[Row]:
        """List an account's linked identities, oldest first."""

    @abstractmethod
    async def link_user_identity(
        self,
        *,
        identity_id: str,
        user_id: str,
        provider_id: str,
        issuer: str,
        subject: str,
        email: str | None,
    ) -> str:
        """Link an identity to an active account; say why not when it cannot be."""

    @abstractmethod
    async def touch_user_identity(self, identity_id: str) -> None:
        """Record that an identity just signed in."""

    @abstractmethod
    async def unlink_user_identity(
        self, *, identity_id: str, user_id: str, keep_last_sign_in: bool
    ) -> str:
        """Remove one of an account's identities, optionally keeping its last way in."""

    @abstractmethod
    async def create_sso_user(
        self,
        *,
        user_id: str,
        email: str,
        user_name: str | None,
        role: str,
        status: str,
        identity_id: str,
        provider_id: str,
        issuer: str,
        subject: str,
    ) -> bool:
        """Create an account for a first single sign-on and link the identity to it."""

    @abstractmethod
    async def create_sso_flow(
        self,
        *,
        state_hash: str,
        binding_hash: str,
        provider_id: str,
        purpose: str,
        return_to: str,
        protocol_state: dict[str, Any],
        expires_at: datetime,
        user_id: str | None = None,
        sid: str | None = None,
        reauth_purpose: str | None = None,
    ) -> None:
        """Record one redirect to an identity provider."""

    @abstractmethod
    async def consume_sso_flow(
        self, state_hash: str, *, provider_id: str, binding_hashes: Sequence[str]
    ) -> Row | None:
        """Atomically claim an unused, unexpired flow for its provider and its browser."""

    @abstractmethod
    async def mark_sso_reauth_verified(self, state_hash: str) -> None:
        """Record that a claimed re-authentication flow ended in a fresh sign-in."""

    @abstractmethod
    async def consume_sso_reauth_proof(
        self, *, user_id: str, sid: str, purpose: str, max_age_seconds: int
    ) -> bool:
        """Spend a recent re-authentication for one account, session and purpose."""

    @abstractmethod
    async def create_sso_pending_link(
        self,
        *,
        token_hash: str,
        provider_id: str,
        issuer: str,
        subject: str,
        email: str,
        expires_at: datetime,
    ) -> None:
        """Hold an identity until the owner of the account it matched accepts it."""

    @abstractmethod
    async def get_sso_pending_link(self, token_hash: str) -> Row | None:
        """Read a pending link that is still waiting, without claiming it."""

    @abstractmethod
    async def consume_sso_pending_link(self, token_hash: str) -> Row | None:
        """Atomically claim a pending link."""

    @abstractmethod
    async def delete_sso_pending_link(self, token_hash: str) -> None:
        """Drop a pending link its browser declined."""

    # -- organizations -------------------------------------------------------

    @abstractmethod
    async def create_organization(
        self,
        *,
        organization_id: str,
        name: str,
        monthly_limit_usd: Any = None,
        monthly_limit_amount: Any = None,
        connections: Sequence[tuple[str, AccountsOf]] = (),
        actor: AuditActor,
    ) -> tuple[str, int]:
        """Create an organization with its SSO connections and their members."""

    @abstractmethod
    async def get_organization(self, organization_id: str) -> Row | None:
        """One organization with its member count and the ids of its SSO connections."""

    @abstractmethod
    async def list_organizations(
        self, *, first_day: date | None = None, last_day: date | None = None
    ) -> list[Row]:
        """Every organization, by name, with the usage of a span of UTC days when one is given."""

    @abstractmethod
    async def list_organization_names(self) -> list[Row]:
        """Every organization's id and name, by name."""

    @abstractmethod
    async def rename_organization(
        self, organization_id: str, name: str, *, actor: AuditActor
    ) -> str:
        """Give an organization another name."""

    @abstractmethod
    async def set_organization_limit(
        self,
        organization_id: str,
        limit: str,
        *,
        usd: Any = None,
        amount: Any = None,
        action: str,
        actor: AuditActor,
    ) -> tuple[str, Any, Any]:
        """Set or clear one of an organization's limits."""

    @abstractmethod
    async def set_organization_status(
        self, organization_id: str, status: str, *, actor: AuditActor
    ) -> str:
        """Suspend an organization, or restore it."""

    @abstractmethod
    async def get_suspended_organization(self, user_id: str, *, fresh: bool = False) -> Row | None:
        """The suspended organization that refuses an account; None when none does."""

    @abstractmethod
    async def delete_organization(
        self,
        organization_id: str,
        *,
        confirm_name: str,
        handled_connections: Sequence[str] | None = None,
        disabled_connections: Sequence[str] = (),
        suspension_message: str | None = None,
        actor: AuditActor,
    ) -> tuple[str, dict[str, Any]]:
        """Delete an organization and suspend the accounts of its members."""

    @abstractmethod
    async def get_provider_organization(self, provider_id: str) -> str | None:
        """The organization an ``SSO_PROVIDERS`` entry belongs to, if any."""

    @abstractmethod
    async def attach_organization_connection(
        self, organization_id: str, provider_id: str, *, accounts_of: AccountsOf, actor: AuditActor
    ) -> tuple[str, int]:
        """Attach a provider to an organization and make its accounts members."""

    @abstractmethod
    async def detach_organization_connection(
        self, organization_id: str, provider_id: str, *, actor: AuditActor
    ) -> bool:
        """Detach a provider from its organization; the members stay."""

    @abstractmethod
    async def get_organization_membership(self, user_id: str) -> Row | None:
        """The organization an account belongs to and its role there, if any."""

    @abstractmethod
    async def set_organization_member_models(
        self, organization_id: str, user_id: str, models: Sequence[str], *, actor: AuditActor
    ) -> tuple[str, list[str], list[str]]:
        """Replace the models an organization turned off for one member."""

    @abstractmethod
    async def get_organization_request_volume(self, organization_id: str) -> Row:
        """The requests of the members in the last hour, day, week and month."""

    @abstractmethod
    async def revoke_organization_member_key(
        self, organization_id: str, user_id: str, key_id: int, *, actor: AuditActor
    ) -> tuple[str, str | None]:
        """Revoke one API key of a member."""

    @abstractmethod
    async def list_organization_member_ids(self, organization_id: str) -> list[str]:
        """The account of every member of an organization, in no order."""

    @abstractmethod
    async def set_organization_member_role(
        self, organization_id: str, user_id: str, role: str, *, actor: AuditActor
    ) -> str:
        """Give a member the administrator role, or take it back."""

    @abstractmethod
    async def remove_organization_member(
        self,
        organization_id: str,
        user_id: str,
        *,
        suspension_message: str | None = None,
        actor: AuditActor,
    ) -> str:
        """Suspend a member's account for its organization."""

    @abstractmethod
    async def restore_organization_member(
        self,
        organization_id: str,
        user_id: str,
        *,
        actor: AuditActor,
        refuse: Callable[[Mapping[str, Any]], bool] | None = None,
    ) -> str:
        """Make a member the organization removed active again."""

    @abstractmethod
    async def set_organization_member_limit(
        self,
        organization_id: str,
        user_id: str,
        *,
        usd: Any = None,
        amount: Any = None,
        actor: AuditActor,
    ) -> tuple[str, Any, Any]:
        """Set or clear the monthly limit an organization has for one member."""

    @abstractmethod
    async def clear_organization_member_removal(self, user_id: str) -> None:
        """Forget that the organization removed an account."""

    @abstractmethod
    async def get_organization_spend_scope(self, user_id: str) -> Row | None:
        """The organization of an account as the request path checks it; None for none."""

    @abstractmethod
    async def list_organization_administrators(self, organization_id: str) -> list[Row]:
        """The members that have the administrator role, by email."""

    @abstractmethod
    async def get_organization_month_spend(self, organization_id: str) -> Row:
        """What the organization's counter holds for this UTC month."""

    @abstractmethod
    async def list_organization_members(
        self,
        organization_id: str,
        *,
        first_day: date | None,
        last_day: date | None,
        search: str | None = None,
        status: str | None = None,
        user_id: str | None = None,
        limit_state: str | None = None,
        min_today: Any = None,
        min_month: Any = None,
        spent_today: bool = False,
        sort_by: str = "name",
        descending: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[int, list[Row]]:
        """One page of members with their usage in a span of UTC days."""

    @abstractmethod
    async def get_organization_usage(
        self,
        organization_id: str,
        *,
        first_day: date,
        last_day: date,
        hourly: bool = False,
        user_id: str | None = None,
    ) -> Row:
        """The organization's totals, series and models in a span of UTC days."""

    @abstractmethod
    async def list_organization_requests(
        self,
        organization_id: str,
        *,
        first_day: date,
        last_day: date,
        search: str | None = None,
        model: str | None = None,
        errors: bool | None = None,
        user_id: str | None = None,
        before: tuple[datetime, int] | None = None,
        limit: int = 50,
    ) -> list[Row]:
        """Requests of the organization's members, newest first, without their content."""

    @abstractmethod
    async def list_organization_audit(
        self,
        organization_id: str,
        *,
        since: datetime | None = None,
        prefixes: Sequence[str] = (),
        search: str | None = None,
        member: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[int, list[Row]]:
        """One page of the audit rows that belong to an organization, newest first."""

    # -- users ---------------------------------------------------------------

    @abstractmethod
    async def get_user_by_id(self, user_id: str) -> Row | None:
        """Fetch a single user row by primary key.

        Returns columns: id, email, login_name, user_name, role, status,
        email_verified, created_at, last_login_at, password_hash, preferences.
        ``email`` is None for an account created without one (the first-run
        setup administrator), which signs in with ``login_name`` instead.

        ``preferences`` holds only the entries a request acts on
        (``disabled_models`` and ``locale``): every console request reads
        this row, so it does not carry the rest. The whole document is
        :meth:`get_user_preferences`.
        """

    @abstractmethod
    async def get_user_by_email(self, email: str) -> Row | None:
        """Fetch a single user row by (lowercased) email.

        Returns the same columns as ``get_user_by_id``.
        """

    @abstractmethod
    async def get_user_by_login_name(self, login_name: str) -> Row | None:
        """Fetch a single user row by login name, compared case-insensitively.

        Returns the same columns as ``get_user_by_id``.
        """

    @abstractmethod
    async def create_user(
        self,
        *,
        user_id: str,
        email: str | None,
        password_hash: str,
        user_name: str | None = None,
        email_verified: bool = False,
        status: str = "active",
        signup_reason: str | None = None,
        login_name: str | None = None,
        is_service_account: bool = False,
        signup_consent: SignupConsent | None = None,
        join_code_id: str | None = None,
    ) -> None:
        """Insert a new user row.

        ``signup_reason`` captures the free-text use case the user submitted at
        registration; surfaced in the admin user list to aid manual approval.
        ``email`` may be None only for an account that has a ``login_name``.
        ``is_service_account`` marks an admin-created, API-key-only account
        (no email, unknowable password); browser sign-in refuses those.
        ``signup_consent`` is what the account confirmed at sign-up
        (:data:`SignupConsent`); ``research`` also records its research
        consent, as of the insert.
        ``join_code_id`` takes one use of that join code and makes the account
        a member of its tag, both with the insert or neither.

        Raises:
            JoinCodeUnavailableError: the join code has no use left to take.
        """

    @abstractmethod
    async def create_service_account(
        self,
        *,
        user_id: str,
        login_name: str,
        password_hash: str,
        user_name: str,
        role: str,
        key_hash: str,
        key_prefix: str,
        quota_daily_cost_usd: Decimal | float = 1000.0,
        quota_monthly_cost_usd: Decimal | float | None = None,
        quota_daily_cost_amount: Decimal | float | None = None,
        quota_monthly_cost_amount: Decimal | float | None = None,
        expires_at: datetime | None = None,
        notes: str | None = None,
    ) -> Row:
        """Create an active service account and its first API key in one transaction.

        The account has no email, holds *role*, is flagged
        ``is_service_account``, confirmed nothing at sign-up
        (``signup_consent = 'none'``) and gets its Default project; the key is issued
        on that project with the given quota, which becomes the account's.
        Nothing is written unless all of it is. Returns the key row (at least
        ``id`` and ``created_at``).

        Raises:
            LoginNameTakenError: Another account holds *login_name*
                (case-insensitively), including one created concurrently.
        """

    @abstractmethod
    async def get_or_create_setup_code(
        self,
        *,
        marker_key: str,
        code_key: str,
        completed_at: str,
        candidate_code: str,
    ) -> str | None:
        """Return the code that completes first-run setup, or None once it is complete.

        Setup is complete when the ``site_settings`` marker *marker_key*
        exists. Without it, a users table that already has rows means the
        deployment predates first-run setup (or got an account another way):
        the marker is recorded with *completed_at*, any stored code is
        deleted, and the result is None. Otherwise setup is pending, and the
        code stored under *code_key* is returned, *candidate_code* being
        stored first when there is none, so every process and every restart
        uses the same code until setup completes. Serialized with
        :meth:`create_first_admin`, so a code is never stored once setup has
        completed.
        """

    @abstractmethod
    async def create_first_admin(
        self,
        *,
        user_id: str,
        login_name: str,
        password_hash: str,
        user_name: str,
        marker_key: str,
        marker_value: str,
        code_key: str,
        actor: AuditActor | None = None,
    ) -> bool:
        """Create the deployment's first administrator, at most once.

        In one transaction, serialized across processes: re-check that the
        users table is empty and the setup marker *marker_key* absent, insert
        an active, verified ``admin`` without an email address (and with
        ``signup_consent = 'none'``: setup asks for no terms), write the
        marker, delete the setup code stored under *code_key* and audit
        ``setup.admin_created`` by *actor* (a ``bootstrap`` actor: no account
        existed to act) with the new account as its user target. Returns
        False, writing nothing, when setup has already been completed.
        """

    @abstractmethod
    async def update_user_fields(
        self,
        user_id: str,
        *,
        from_status: str | None = None,
        **fields: Any,
    ) -> bool:
        """Update one or more columns on the users table for *user_id*.

        Accepted keyword arguments map directly to column names, e.g.
        ``update_user_fields(uid, role="admin", status="active")``.

        With *from_status*, nothing is written unless the account still has
        that status. Returns whether an account was updated.
        """

    @abstractmethod
    async def promote_listed_account(
        self,
        user_id: str,
        *,
        email: str,
        require_authenticator: bool,
        trigger: PromotionTrigger,
        password_hash: str | None = None,
    ) -> bool:
        """Give *user_id* the ``admin`` role for ``ADMIN_EMAILS``, if that still applies.

        The caller found *email* listed on the account as it read it. One
        write decides again, so that nothing changed in between is
        overwritten: the account must still hold *email* (compared as
        lowercase), verified, at the default role ``free``, and, with
        *require_authenticator*, have a confirmed authenticator. A role an
        administrator set meanwhile, a new or unverified address or a removed
        authenticator leaves it as it is. A password sign-in passes the
        *password_hash* it checked the password against: the account must
        still have it, as for the session it stores (:meth:`create_session`),
        so a sign-in whose password was reset or changed before this write
        raises nothing. When it is raised, an :data:`ADMIN_EMAILS_PROMOTION`
        audit row is written in the same transaction. Returns whether it was.
        """

    @abstractmethod
    async def suspend_user(
        self, user_id: str, *, from_status: str | None = None, **fields: Any
    ) -> bool:
        """Suspend *user_id*: status, *fields*, keys and sessions in one transaction.

        Sets ``status='suspended'`` together with any other users-table
        *fields* (``suspension_message``, ``admin_note``, ...), soft-revokes the
        account's keys and revokes every signed-in session. All or nothing: a
        suspension that committed its status but not the revocations could not
        be retried (suspended -> suspended is not a transition) and would leave
        the old sessions to come back on resume.

        With *from_status*, nothing is written unless the account still has
        that status, and the answer is then False.
        """

    @abstractmethod
    async def update_user_last_login(self, user_id: str) -> None:
        """Set ``last_login_at`` to the current timestamp."""

    @abstractmethod
    async def record_research_consent(self, user_id: str) -> datetime | None:
        """Record that *user_id* consents to research use of its requests, as of now.

        An earlier consent stands, with its time: a research export takes the
        requests sent since the first one. Returns the recorded time, or None
        when there is no such account.
        """

    @abstractmethod
    async def get_research_consent_at(self, user_id: str) -> datetime | None:
        """When *user_id* consented to research use of its requests; None if it has not.

        Read from the database every time, never from a cache: a cached user
        row can predate a consent another process recorded, and a stale "not
        yet" would ask the account again.
        """

    @abstractmethod
    async def delete_user(
        self,
        user_id: str,
        *,
        admin_id: str | None = None,
        reason: str | None = None,
        email: str | None = None,
        self_service: bool = False,
        actor: AuditActor | None = None,
    ) -> None:
        """Soft-delete: set status='deleted', revoke keys, purge sessions/tokens.

        All mutations and the audit-log insert must be atomic (single
        transaction). The audit row is attributed to *actor* (see
        ``log_admin_action``); *admin_id*, the actor's display identity, is
        kept in its details as ``admin_id`` like the resume and hard-delete
        rows. *self_service* marks the audit entry as the account
        owner's own deletion rather than an administrator's, and must raise
        ``SelfDeleteRefused`` without changing anything unless the account,
        read under the same transaction's row lock, is still active and not
        an administrator. The details also record the account's ``role``.
        """

    @abstractmethod
    async def begin_hard_delete_user(self, user_id: str) -> str:
        """Atomically claim a soft-deleted user for hard deletion.

        The durable operational-store marker serializes hard-delete with
        resume even when the LogStore uses a different database. Repeating
        the claim for an already-pending deleted user takes ownership with a
        fresh opaque token so a retry after a process failure can finish the
        purge without allowing an older attempt to release or complete it.
        The returned token must be supplied to release or finish the claim.
        """

    @abstractmethod
    async def release_hard_delete_user_claim(self, user_id: str, claim_token: str) -> None:
        """Release a claim installed by a failed pre-fence hard-delete.

        Implementations must clear the marker only while the account remains
        soft-deleted and claimed by ``claim_token``. Callers use this only
        after the LogStore confirms that no erasure fence was established, so
        a failed purge can be retried without clearing another attempt's
        claim.
        """

    @abstractmethod
    async def resume_user(
        self,
        user_id: str,
        *,
        admin_id: str | None = None,
        reason: str | None = None,
        email: str | None = None,
        actor: AuditActor | None = None,
    ) -> None:
        """Resume a soft-deleted user: set status='active' and audit it as *actor*.

        API keys remain ``revoked`` — the user must re-create one through
        the normal flow.  All mutations and the audit-log insert are atomic.
        The audit row's details record the account's ``role``.
        """

    @abstractmethod
    async def hard_delete_user(
        self,
        user_id: str,
        *,
        claim_token: str,
        admin_id: str | None = None,
        reason: str | None = None,
        email: str | None = None,
        actor: AuditActor | None = None,
    ) -> dict[str, int]:
        """Permanently delete a user row and all operationally-linked rows.

        Wipes (in one transaction):

        - ``api_keys`` (by ``account_id`` or ``user_id``)
        - ``auth_sessions``
        - ``login_events`` (by ``user_id``, and rows with none that name the
          account's current email, login name or phone)
        - ``agent_grants``
        - ``identity_auth_codes``
        - ``email_verification_tokens``
        - ``password_reset_tokens``
        - ``user_daily_cost``
        - ``admin_audit_log`` rows whose user target is this user (compliance
          loss accepted at the caller level); rows the account performed as
          an actor about other objects are kept, and so are the
          ``update_user`` rows that gave it the admin role or took it away,
          with their details reduced to that role change, and the
          :data:`ADMIN_EMAILS_PROMOTION` rows that gave it the role, with
          their details reduced to the trigger (the address goes)
        - ``users`` row itself
        - Inserts a NEW ``admin_audit_log`` row for the hard-delete itself,
          attributed to *actor*.

        ``api_logs`` and ``email_broadcast_recipients`` live in the LogStore,
        not this contract — the caller must purge them separately via
        ``LogStore.hard_delete_user_data``.

        Returns a ``{table_name: row_count}`` mapping for inclusion in the
        audit details.  Implementations that cannot determine row counts may
        return ``{}``.
        """

    @abstractmethod
    async def list_user_activity_providers(self, *, days: int = 30) -> list[str]:
        """Return the distinct ``api_logs.provider`` values seen in the last *days*.

        The same table and window ``list_users(provider=...)`` matches on, so
        the Users tab can offer every provider that filter can select —
        including one the routing table has since dropped or renamed.
        """

    @abstractmethod
    async def get_bulk_user_usage_totals(self, user_ids: list[str]) -> dict[str, Row]:
        """Return all-time logged request/token totals, including zero-cost calls."""

    @abstractmethod
    async def list_users(
        self,
        *,
        status: str | None = None,
        search: str | None = None,
        sort_by: Literal[
            "created",
            "cost_today",
            "cost_month",
            "cost_alltime",
            "last_login",
            "requests",
            "tokens",
        ] = "created",
        limit: int = 100,
        offset: int = 0,
        # Phase 1 admin Users redesign — additional filters
        min_cost_today: Decimal | None = None,
        min_cost_month: Decimal | None = None,
        quota_state: Literal["near", "over", "custom", "default"] | None = None,
        provider: str | None = None,
        active_within_hours: int | None = None,
        anomaly: bool | None = None,
        include_usage_totals: bool = True,
        organization_id: str | None = None,
        tag: str | None = None,
        role: str | None = None,
        service_account: bool | None = None,
    ) -> tuple[int, list[Row], Row]:
        """Return ``(total_count, user_rows, status_counts_row)``.

        *tag* keeps only the users that tag applies to.
        *role* keeps only accounts in that tier (``free``, ``pro``,
        ``internal``, ``admin``).
        *service_account* keeps only service accounts (``True``) or only the
        other accounts (``False``); ``status_counts["service_accounts"]``
        counts them, unfiltered.

        *sort_by* values that reference cost (``cost_today``, ``cost_month``,
        ``cost_alltime``) or usage (``requests``, ``tokens``) require joining
        against ``api_logs`` which lives in the **LogStore** — ``requests`` is
        a ``COUNT(*)`` of logged rows (not the billable-only
        ``user_daily_cost`` rollup).  Implementations that cannot access
        ``api_logs`` directly must accept an optional *usage_provider* callback
        or return those columns as zero and let the caller enrich them.

        ``include_usage_totals=False`` skips lifetime request/token enrichment;
        uncomputed metrics are ``None``. Sorting still computes its selected metric.

        ``status_counts_row`` is a dict with keys ``all``, ``pending_approval``,
        ``active``, ``suspended``, ``rejected``, ``deleted``, plus ``roles``:
        unfiltered counts for ``free``, ``pro``, ``internal`` and ``admin``.

        Additional kw-only filters (all default to ``None`` — no-op):
        - ``min_cost_today`` / ``min_cost_month``: filter to users whose
          today/month spend meets the threshold (USD).
        - ``organization_id``: keep the members of one organization, or with
          ``"none"`` the accounts in no organization. Each row has
          ``organization_id``, ``organization_name``, ``organization_status``
          and ``organization_role``, NULL for an account in none.
        - ``quota_state``: ``"default"``/``"custom"`` filter on the user's
          active key quota; ``"near"``/``"over"`` compare today's spend
          against quota.
        - ``provider``: keep only users who hit ``provider`` in api_logs in
          the last 30 days.
        - ``active_within_hours``: ``last_login_at`` within the window.
        - ``anomaly``: when ``True``, keep only users whose today's spend is
          anomalously high vs. their prior 7-day average. Uses the same rule
          as ``get_users_summary``: today >= $1, days_with_history >= 3,
          today >= 5x prior_7d_avg. Reads ``user_daily_cost``.
        """

    @abstractmethod
    async def approve_user(
        self,
        user_id: str,
        *,
        admin_id: str,
        note: str | None = None,
    ) -> bool:
        """Set status='active', record reviewer and note.

        Only a user whose status is ``pending_approval`` when the update runs
        is changed. False when there was none: someone else decided first.
        """

    @abstractmethod
    async def approve_users(
        self,
        user_ids: list[str],
        *,
        admin_id: str,
        note: str | None = None,
    ) -> list[Row]:
        """Approve each listed user that is still pending, in one statement.

        Records reviewer and note as :meth:`approve_user` does, but only on
        rows whose status is ``pending_approval`` when the update runs, so a
        user rejected, deleted or already approved meanwhile is left as it is,
        and never on an account approved with a role above ``free``: one that
        holds such a role, or whose address is in ``ADMIN_EMAILS``
        (:func:`serving.config.settings.admin_email_addresses`), which makes it
        an administrator. Approving one asks an administrator to confirm, one
        account at a time.
        Returns ``id``, ``email``, ``phone``, ``login_name`` and ``role`` of
        every user approved, in no particular order; an ID that names no such
        user is absent. An empty list writes nothing.
        """

    @abstractmethod
    async def reject_user(
        self,
        user_id: str,
        *,
        admin_id: str,
        reason: str,
    ) -> bool:
        """Set status='rejected', record reviewer and reason.

        Only a user whose status is ``pending_approval`` when the update runs
        is changed. False when there was none: someone else decided first.
        """

    # -- api keys ------------------------------------------------------------

    async def invalidate_auth_caches(self) -> None:  # noqa: B027
        """Evict all cached auth-context entries.

        The base implementation is a no-op — uncached stores have nothing
        to evict.  ``CachedOperationalStore`` overrides this to clear the
        in-memory (or Redis) auth cache so that key revocations take effect
        immediately without waiting for TTL expiry.
        """

    async def invalidate_user_auth_caches(self, user_id: str) -> None:
        """Evict the cached auth-context entries of *user_id*'s keys.

        For a write that changes one account. The base implementation evicts
        what :meth:`invalidate_auth_caches` does, which is always enough;
        ``CachedOperationalStore`` overrides it to evict that account's
        entries alone.
        """
        await self.invalidate_auth_caches()

    @abstractmethod
    async def get_auth_context_by_key_hash(self, key_hash: str) -> Row | None:
        """Materialized auth lookup for ``verify_api_key``.

        Returns the full projection needed in a **single** call:
        ``id, user_id, user_name, quota_daily_cost_usd, quota_monthly_cost_usd,
        email, role``.

        The query joins ``api_keys`` with ``users`` and filters on
        ``status='active'``, unexpired key, and active user.

        Do NOT split into narrower lookups — this is the hot-path method
        and must resolve in one round-trip.
        """

    @abstractmethod
    async def get_auth_context_with_spend(self, key_hash: str) -> Row | None:
        """Auth context plus today's spend, for one round-trip (issue #185).

        Same projection and the same active-key/active-user filters as
        :meth:`get_auth_context_by_key_hash`, plus legacy ``cost_usd`` and native ``cost_amount`` fields: the
        ``user_daily_cost`` counter for the key's owner, UTC-midnight day,
        ``0.0`` when no counter row exists. ``None`` means the key did not
        resolve, exactly like the identity-only lookup. When the account has a
        monthly quota, ``account_spent_month_usd`` is the owner's spend this
        UTC month (the sum :meth:`get_user_cost_period` returns); 0 otherwise.

        Not cached: the quota gate reads the live monetary counter on every request, and
        caching the merged row would stale the gate by the auth TTL. The
        identity-only lookup above keeps its cache; this one stays fresh.
        """

    @abstractmethod
    async def get_auth_context_lightweight(self, key_hash: str) -> Row | None:
        """Lightweight identity lookup (no quota check, no last_used write).

        Returns: ``user_id, email, role``.
        """

    @abstractmethod
    async def get_key_owner_for_audit(self, key_hash: str) -> Row | None:
        """Resolve who a presented key belongs to, *whatever state it is in*.

        **Never for authentication.** Unlike the two lookups above, this one
        applies no ``status``/expiry filter, so it answers for a revoked,
        expired or suspended credential — which is exactly why it must not
        gate access. Its only caller labels an audit row (the ``ip_blocked``
        rejection log in ``servers/auth.py``) with the identity behind the key.

        That gap is the whole point: the callers that trip the auth-failure
        blocklist are, by definition, the ones whose credential no longer
        resolves — a monitor or CI job whose key was rotated or revoked. The
        filtered lookups return ``None`` for precisely those, so the row an
        operator reads while diagnosing the block is the one row that names
        nobody.

        Returns ``user_id, role, key_status, key_expired, expires_in_sec,
        user_status`` — or ``None`` when no key with this hash was ever issued
        (a scanner's random token). ``user_status`` is ``None`` when the owning
        user row is gone. ``key_expired`` is evaluated by the store, against
        the same clock the auth lookups use, and ``expires_in_sec`` is measured
        against that same clock so a cache can stop serving that answer once
        the deadline passes — expiry being the one state change here that fires
        no write to invalidate on. ``expires_in_sec`` is ``None`` for a key
        with no deadline.
        """

    @abstractmethod
    async def update_key_last_used(self, key_id: int) -> None:
        """Set ``last_used_at = NOW()`` for the given key id. Fire-and-forget.

        A row already written within the last minute may be left as it is: the
        column is read at minute resolution, and a busy key must not turn it
        into a write per request.
        """

    @abstractmethod
    async def get_key_spend(self, key_id: int) -> tuple[float, float]:
        """What key *key_id* spent on the current UTC day and month, ``(today, month)``.

        For the paths that authenticate without the merged spend lookup; on the
        common path :meth:`get_auth_context_with_spend` already carries it.
        """

    @abstractmethod
    async def get_key_spend_amount(self, key_id: int) -> tuple[Decimal, Decimal]:
        """:meth:`get_key_spend` in the native ledger amount, ``(today, month)``."""

    @abstractmethod
    async def create_key(
        self,
        *,
        key_hash: str,
        key_prefix: str,
        user_id: str,
        user_name: str | None = None,
        quota_daily_cost_usd: Decimal | float = 1000.0,
        quota_monthly_cost_usd: Decimal | float | None = None,
        quota_daily_cost_amount: Decimal | float | None = None,
        quota_monthly_cost_amount: Decimal | float | None = None,
        expires_at: datetime | None = None,
        notes: str | None = None,
        api_key_encrypted: str | None = None,
        metadata: str | None = None,
        account_id: str | None = None,
        inherit_account_quota: bool = False,
        name: str | None = None,
        max_active_keys: int | None = None,
        project_id: str | None = None,
    ) -> Row:
        """Insert a new API key. Returns the inserted row (at least ``id``, ``created_at``).

        The daily and monthly quota belong to the **account**, though each key
        row stores them: an account may hold several keys, the auth lookup
        reads the quota from the presented key, and every unrevoked key of the
        account must therefore carry the same values. Implementations keep it
        that way:

        - ``inherit_account_quota=True`` (a user adding a key): the new key
          takes the account's quota and the given values are ignored; they
          only seed the account's first key. The account's quota is that of
          its unrevoked keys, or with none of those, of its most recently
          revoked key: revoking every key must not reset a limit an admin set.
        - ``inherit_account_quota=False`` (an admin setting one): the given
          values become the account's, written to every unrevoked key of the
          user in the same transaction.

        ``name`` labels the key for its owner. ``max_active_keys`` caps the
        account's active keys, checked atomically with the insert.

        The status and expiry :meth:`update_key` set on the account's keys are
        the account's, and bind the new key too, checked atomically with the
        insert: no key is made while they are suspended or once the soonest of
        their expiries has passed, and the new key expires no later than that,
        whatever ``expires_at`` asked. They stand when those keys are revoked,
        until :meth:`update_key` or :meth:`revoke_key` lifts them. The returned
        row carries the ``expires_at`` the key got.

        Raises:
            APIKeyLimitReachedError: The account already holds ``max_active_keys``.
            KeyOwnerSuspendedError: The account is suspended. A suspension
                revokes every active key, so none is made after it.
            KeyOwnerDeletedError: The account is deleted, likewise (a
                :class:`KeyOwnerSuspendedError`).
            AccountKeysSuspendedError: The account's keys are suspended (a
                :class:`KeyOwnerSuspendedError`).
            AccountKeysExpiredError: The soonest expiry set on the account's
                keys has passed.
        """

    @abstractmethod
    async def check_active_key_exists(self, user_id: str) -> bool:
        """Return True if *user_id* already has an active key."""

    @abstractmethod
    async def count_active_keys(self, user_id: str) -> int:
        """Return how many active keys *user_id* holds."""

    @abstractmethod
    async def has_suspended_key(self, user_id: str) -> bool:
        """Whether *user_id*'s keys are suspended, so the account gets no new key."""

    @abstractmethod
    async def has_expired_key(self, user_id: str) -> bool:
        """Whether the expiry of *user_id*'s keys has passed, so the account gets no new key."""

    @abstractmethod
    async def list_account_keys(self, account_id: str) -> list[Row]:
        """Every key the account owns, live first then newest.

        Rows carry ``id, key_prefix, name, created_at, last_used_at, status,
        api_key_encrypted, budget_daily_usd, budget_monthly_usd,
        allowed_models, spent_today_usd, spent_month_usd``; never the hash.
        The spend is the key's over the current UTC day and month.
        """

    # -- projects ------------------------------------------------------------
    #
    # A project belongs to one account. Its budgets are
    # sub-limits of the account ceiling, and its allowlist narrows the models
    # its keys may call. The Default project of each account is where keys go
    # when the caller names none.

    @abstractmethod
    async def create_project(
        self,
        *,
        project_id: str,
        user_id: str,
        name: str,
        description: str | None = None,
        budget_daily_usd: Decimal | float | None = None,
        budget_monthly_usd: Decimal | float | None = None,
        allowed_models: list[str] | None = None,
        max_concurrent_requests: int | None = None,
        budget_daily_amount: Decimal | None = None,
        budget_monthly_amount: Decimal | None = None,
        max_active_projects: int | None = None,
    ) -> Row:
        """Insert a project owned by the user.

        ``budget_*_amount`` are the exact native budgets on a non-USD ledger.
        ``max_active_projects`` caps the account's active projects, checked
        atomically with the insert.

        Raises:
            ProjectLimitReachedError: The account already holds ``max_active_projects``.
        """

    @abstractmethod
    async def list_projects(self, user_id: str) -> list[Row]:
        """Return the user's active projects, newest first."""

    @abstractmethod
    async def get_default_project(self, user_id: str) -> Row | None:
        """Return the user's Default project."""

    @abstractmethod
    async def get_project(self, user_id: str, project_id: str) -> Row | None:
        """Return one active project owned by *user_id*, or None."""

    @abstractmethod
    async def update_project(
        self, user_id: str, project_id: str, changes: dict[str, Any]
    ) -> Row | None:
        """Update named project columns; return the row, or None when absent."""

    @abstractmethod
    async def archive_project(self, user_id: str, project_id: str) -> int:
        """Archive a project and revoke its keys; return keys revoked.

        Raises:
            AccountKeysSuspendedError: The project holds a suspended key. Its
                suspension is the account's (:meth:`update_key`), and its owner
                does not lift it by revoking the key.
        """

    @abstractmethod
    async def get_project_spend(self, project_id: str) -> tuple[float, float]:
        """The project's spend on the current UTC day and month, ``(today, month)``."""

    @abstractmethod
    async def get_project_spend_amount(self, project_id: str) -> tuple[Decimal, Decimal]:
        """:meth:`get_project_spend` in the native ledger amount."""

    @abstractmethod
    async def get_account_budgets(self, user_id: str) -> tuple[float, float | None]:
        """Return ``(daily, monthly)`` ceilings for the account, monthly None when unset.

        The account quota is the one every key of the account carries, and the
        one its next key would inherit.
        """

    @abstractmethod
    async def get_account_budget_amounts(self, user_id: str) -> tuple[Decimal, Decimal | None]:
        """:meth:`get_account_budgets` in the native ledger amount."""

    @abstractmethod
    async def get_account_quota(self, user_id: str) -> Row | None:
        """The quota the account records, the one its next key takes; None for none.

        For spending on an account that holds no live key -- a request made on
        its behalf (``X-On-Behalf-Of``) or from the console playground -- which
        no key lookup answers for (:meth:`get_quota_context_for_user`): its
        recorded quota holds it all the same, so revoking, suspending or
        deleting its keys, or letting them expire, never lifts a limit an
        administrator set.

        The row has ``quota_daily_cost_usd`` and ``quota_monthly_cost_usd``
        with their native ``*_amount`` beside them (a NULL monthly quota is
        none), and ``has_key``: whether the account holds a key row at all,
        revoked ones included. A NULL daily quota with ``has_key`` is the one
        its keys carry, the store's default; without it nothing has set one.
        None for an account with no record and no key row, and from a store
        that keeps none.
        """

    @abstractmethod
    async def update_key_settings(
        self, account_id: str, key_prefix: str, changes: dict[str, Any]
    ) -> tuple[Row, Row] | None:
        """Change the owner's settings on the account's unrevoked key *key_prefix*.

        *changes* maps any of ``name``, ``budget_daily_usd``,
        ``budget_monthly_usd`` and ``allowed_models`` to a new value (None
        clears it); the rest are unchanged. Returns those four settings
        ``(before, after)``, or None when the account has no such key.

        Raises:
            ValueError: *changes* is empty or names another column.
        """

    @abstractmethod
    async def delete_account_key(
        self, account_id: str, key_prefix: str, *, new_key_daily_quota_usd: Decimal
    ) -> AccountKeyDeleteResult:
        """Revoke an active key or remove a revoked one under the account's key lock.

        Revoking the key an application received ends its binding to the account
        too, in the same transaction: the application's handle then stands for no
        account here, so it gets no further key on this one.

        Keep the last key if it alone holds stricter limits than a new key would
        inherit, or while the account's keys are suspended or have an expiry.
        """

    @abstractmethod
    async def rotate_key(
        self,
        account_id: str,
        key_prefix: str | None,
        *,
        new_key_hash: str,
        new_key_prefix: str,
        api_key_encrypted: str | None,
    ) -> Row | None:
        """Atomically give the account's active key *key_prefix* a new secret.

        It stays the same key (same row and id), so its name, limits, quota,
        expiry, spend and request history carry on; the old secret stops
        authenticating. A *key_prefix* of None means the account's only
        active key, chosen in the same transaction as the rotation. Returns
        ``{"id", "created_at", "old_key_prefix"}``, or None when the account
        has no such active key.

        A new secret is bound as a new key is (:meth:`create_key`): no key is
        rotated while the account's keys are suspended or once the soonest of
        their expiries has passed, and the rotated key takes that expiry when it comes before its own. Which key is meant is settled
        first, so an account without it gets None whatever its other keys are.

        Raises:
            AmbiguousAPIKeyError: *key_prefix* is None and the account holds
                several active keys.
            AccountKeysSuspendedError: The account's keys are suspended.
            AccountKeysExpiredError: The soonest expiry set on the account's
                keys has passed.
        """

    @abstractmethod
    async def list_keys(
        self,
        *,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[int, list[Row]]:
        """Return ``(total_count, key_rows)`` with optional filters."""

    @abstractmethod
    async def get_key_detail(self, user_id: str) -> Row | None:
        """Fetch full key row for a given *user_id* (admin detail view)."""

    @abstractmethod
    async def update_key(
        self, user_id: str, *, require_existing: bool = False, **fields: Any
    ) -> None:
        """Dynamically update key columns on every unrevoked key *user_id* holds.

        Account-level: the quota in particular must stay identical on each of
        the account's live keys (see :meth:`create_key`). The status and
        expiry written here bind the keys the account gets later as well
        (:meth:`create_key`, :meth:`rotate_key`), also once every key it holds
        now is revoked, and are written for an account with no unrevoked key.

        With ``require_existing``, check the administrator's target under the
        account lock. Raise :class:`AccountKeysNotFoundError` if neither keys
        nor restrictions remain. Without a live key only a change to existing
        key terms is allowed; otherwise raise :class:`NoLiveKeyError`.
        """

    @abstractmethod
    async def revoke_key(
        self, user_id: str, *, hard_delete: bool = False, require_existing: bool = False
    ) -> None:
        """Soft-revoke (status='revoked') or hard-delete the account's keys, as an administrator.

        Lifts the suspension and expiry :meth:`update_key` set on them. No other
        revoke does: not the owner's, nor an organization's. With
        ``require_existing``, raise :class:`AccountKeysNotFoundError` if neither
        keys nor restrictions remain when the account lock is taken.
        """

    @abstractmethod
    async def get_active_key_by_account(self, account_id: str) -> Row | None:
        """Fetch the newest active key of a self-registered user by account_id."""

    # -- auth sessions -------------------------------------------------------

    @abstractmethod
    async def create_session(
        self,
        *,
        session_id: str,
        user_id: str,
        sid: str,
        expires_at: datetime,
        password_hash: str | None = None,
    ) -> bool:
        """Insert a new auth session; False, with nothing stored, when it is refused.

        *password_hash*, for a sign-in with a password, is the hash the
        password was checked against. The session is then stored only while
        the account still has that hash, is active and does not sign in
        through single sign-on only, decided under the lock on the account's
        row that every write of a password takes: a sign-in whose check passed
        before a reset or a change committed stores no session after it, which
        would outlive the sessions the reset or change ended. Without it
        (single sign-on, first-run setup) the session is stored as asked.
        """

    @abstractmethod
    async def session_is_live(self, user_id: str, sid: str) -> bool:
        """Whether *user_id*'s auth session *sid* may still authorize a request.

        *sid* is the ``sid`` claim of an access token. False once the session
        is revoked (signing out, a password change or reset, signing out the
        other devices), deleted, expired, or when it never existed.
        """

    @abstractmethod
    async def touch_session(self, session_id: str) -> None:
        """Record that the session was used now."""

    @abstractmethod
    async def revoke_session(self, session_id: str) -> str | None:
        """Set ``revoked = TRUE`` on the session; return the account it belongs to.

        ``None`` when there is no such session. A caching layer forgets that
        account's cached session liveness, and no other account's.
        """

    @abstractmethod
    async def delete_user_sessions(self, user_id: str) -> None:
        """Delete all sessions for a user (used during user deletion)."""

    @abstractmethod
    async def revoke_user_sessions(self, user_id: str, *, except_sid: str | None = None) -> int:
        """Revoke every live session of *user_id* but the one whose sid is *except_sid*.

        Returns how many sessions were revoked.
        """

    @abstractmethod
    async def revoke_session_by_sid(self, user_id: str, sid: str) -> bool:
        """Revoke *user_id*'s session *sid*, the ``sid`` claim of an access token.

        Whichever browser holds it can no longer refresh it. Returns whether a
        session was still live to revoke.
        """

    # -- user tags -------------------------------------------------------------
    #
    # Named groups of accounts (``user_tags``) and which account carries which
    # (``user_tag_members``). See ``serving.user_tags`` for what a tag's limits
    # mean and ``serving.storage.user_tags`` for the rows.

    @abstractmethod
    async def list_user_tags(self) -> list[Row]:
        """Every tag with its limits, rule and member counts, built-in first.

        Each row: ``name, description, quota_daily_cost, quota_monthly_cost,
        accounting_currency, max_concurrent_requests, allowed_models,
        auto_enabled, auto_window_hours, auto_min_active_hours, system,
        created_at, updated_at, manual_members, auto_members,
        dismissed_members``.
        """

    @abstractmethod
    async def get_user_tag(self, name: str) -> Row | None:
        """One tag, shaped as :meth:`list_user_tags` rows are, or None."""

    @abstractmethod
    async def create_user_tag(self, name: str, fields: dict[str, Any]) -> Row | None:
        """Create a tag with *fields* set; None when one of that name exists."""

    @abstractmethod
    async def update_user_tag(self, name: str, fields: dict[str, Any]) -> Row | None:
        """Set *fields* on a tag and return it; None when there is none."""

    @abstractmethod
    async def delete_user_tag(self, name: str) -> bool:
        """Delete a tag that is not built in, and its memberships."""

    @abstractmethod
    async def list_user_tag_members(
        self,
        name: str,
        *,
        sources: Sequence[str] | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[int, list[Row]]:
        """``(total, rows)`` of a tag's memberships, applied ones first.

        Each row: ``user_id, source, assigned_at, assigned_by, email,
        login_name, phone, user_name, status``.
        """

    @abstractmethod
    async def add_user_tag_members(
        self, name: str, user_ids: Sequence[str], *, assigned_by: str | None
    ) -> tuple[list[str], list[str]]:
        """Make accounts manual members of a tag; return ``(changed, unknown)`` ids."""

    @abstractmethod
    async def remove_user_tag_member(
        self, name: str, user_id: str, *, removed_by: str | None
    ) -> str | None:
        """Take a tag away from an account; return the membership's source, or None.

        Under a tag with an automatic rule the membership is kept as
        ``dismissed``, so the rule counts only the account's later requests.
        """

    @abstractmethod
    async def get_user_tag_memberships(self, user_id: str) -> list[Row]:
        """An account's memberships, dismissed ones included, with each tag's limits."""

    @abstractmethod
    async def get_tags_for_users(self, user_ids: Sequence[str]) -> dict[str, list[str]]:
        """The tags that apply to each of *user_ids*; accounts with none are absent."""

    @abstractmethod
    async def preview_user_tag_members(
        self, name: str, *, window_hours: int, min_active_hours: int, limit: int = 200
    ) -> list[Row]:
        """The active accounts an automatic rule of these bounds matches now.

        Each row: ``user_id, active_hours, member_source`` and the account's
        ``email, login_name, phone, user_name, status``. Changes nothing.
        """

    @abstractmethod
    async def detect_user_tag_members(self, name: str) -> list[str] | None:
        """Apply a tag's saved automatic rule now; return the ids of the accounts that gained it.

        None when the tag is gone or its rule is off, as read under the tag's
        lock.
        """

    # -- join codes ------------------------------------------------------------
    #
    # Codes that let a class sign up without approval (``join_codes``) and the
    # accounts they made. ``create_user`` takes their uses. See
    # ``serving.auth.join_codes`` and ``serving.storage.join_codes``.

    @abstractmethod
    async def create_join_code(
        self,
        *,
        code_id: str,
        code_hash: str,
        label: str,
        tag: str,
        email_domain: str | None,
        max_uses: int,
        expires_at: datetime,
        created_by: str | None,
    ) -> Row | None:
        """Store a new code and return it; None when no tag of that name exists."""

    @abstractmethod
    async def list_join_codes(self) -> list[Row]:
        """Every code, live ones first, then the newest.

        Each row: ``id, label, tag, email_domain, max_uses, uses, expires_at,
        created_at, created_by, revoked_at, revoked_by, status``, where
        ``status`` is ``live``, ``revoked``, ``tag_deleted``, ``expired`` or
        ``used_up``. The hash is never returned.
        """

    @abstractmethod
    async def get_join_code(self, code_hash: str) -> Row | None:
        """The code of this hash, whatever its ``status``, or None."""

    @abstractmethod
    async def revoke_join_code(
        self, code_id: str, *, revoked_by: str | None
    ) -> tuple[Row, bool] | None:
        """Stop a code; ``(code, whether this call stopped it)``, or None when there is none."""

    @abstractmethod
    async def list_join_code_accounts(self, code_id: str) -> list[Row] | None:
        """The accounts a code made, the latest first; None when there is no such code.

        Each row: ``user_id, redeemed_at, email, user_name, status,
        email_verified``.
        """

    # -- second factor ---------------------------------------------------------
    #
    # An account's authenticator (``user_two_factor``), its recovery codes, and
    # what each of its sessions has proved (two columns of ``auth_sessions``).
    # See ``serving.auth.two_factor``.

    @abstractmethod
    async def get_two_factor(self, user_id: str) -> Row | None:
        """Fetch an account's second factor, or None when it has never started one.

        Returns: ``secret_encrypted, confirmed_at, last_used_step,
        failed_attempts, locked_until, recovery_codes_left`` and
        ``pending_session_id``, the session whose setup still waits for its
        first code (NULL when none does). ``confirmed_at`` is NULL until the
        account has given a first code.
        """

    @abstractmethod
    async def set_pending_two_factor(
        self,
        user_id: str,
        pending_secret_encrypted: str,
        *,
        sid: str,
        ttl_seconds: int,
        attempts: int,
    ) -> None:
        """Record a secret session *sid* has been shown and not yet proved.

        Replaces an earlier pending one, whoever started it. It waits
        *ttl_seconds* for its first code and allows *attempts* tries at it. A
        confirmed secret keeps working until :meth:`confirm_two_factor` swaps
        the pending one in.
        """

    @abstractmethod
    async def begin_two_factor_setup_attempt(self, user_id: str, sid: str) -> str | None:
        """Take one of the tries session *sid*'s pending setup has left; return its secret.

        None when that session has no setup waiting: none was started, it ran
        out of time or of tries, or another session's replaced it. Taking the
        try and deciding are one statement, so guesses sent together get no
        more tries than are left.
        """

    @abstractmethod
    async def cancel_pending_two_factor(self, user_id: str, sid: str) -> bool:
        """Drop the setup session *sid* started; False when it has none."""

    @abstractmethod
    async def confirm_two_factor(
        self,
        user_id: str,
        *,
        pending_secret_encrypted: str,
        step: int,
        recovery_code_hashes: Sequence[str],
        sid: str,
        environment: str,
    ) -> bool:
        """Make the pending secret the account's authenticator, in one transaction.

        *pending_secret_encrypted* must still be the pending value, so of two
        confirmations racing only one wins. Sets ``last_used_step`` to *step*,
        replaces every recovery code, forgets what the account's sessions
        proved with an earlier authenticator, and marks session *sid* verified
        from *environment*. Returns whether it did.
        """

    @abstractmethod
    async def begin_two_factor_attempt(
        self, user_id: str, *, lock_every: int, lock_seconds: int, max_lock_seconds: int
    ) -> datetime | None:
        """Count one attempt at the account's codes; return when it may next try, or None.

        None means the attempt was counted and may be checked. Every
        *lock_every*-th attempt in a row holds the account's codes off, for
        *lock_seconds* the first time and twice as long each time after, up to
        *max_lock_seconds*; an attempt made during a hold is not counted and
        gets the time it ends. Counting and deciding are one statement, so
        guesses sent together are let through one run at a time. A code that
        is accepted (:meth:`verify_session_two_factor`) ends the run.
        """

    @abstractmethod
    async def verify_session_two_factor(
        self,
        user_id: str,
        sid: str,
        environment: str,
        *,
        secret_encrypted: str | None = None,
        step: int | None = None,
        recovery_code_hash: str | None = None,
    ) -> str:
        """Accept a code and mark session *sid* verified by it, or do neither.

        For a code from the app give *secret_encrypted*, the stored secret
        the caller checked it against, and *step*, the time step it matched;
        for a recovery code give *recovery_code_hash*. One transaction under
        the lock every change of authenticator takes: a code is good once, and
        one accepted for an authenticator that has since been replaced or
        removed marks nothing.

        Returns ``"verified"``, ``"rejected"`` (no such authenticator any
        more, a step no newer than the last accepted, an unknown or spent
        recovery code), or ``"session_ended"`` (a good code, not spent,
        because no live session was there to mark).
        """

    @abstractmethod
    async def replace_recovery_codes(self, user_id: str, code_hashes: Sequence[str]) -> bool:
        """Replace a confirmed account's recovery codes; False when it has no authenticator."""

    @abstractmethod
    async def delete_two_factor(self, user_id: str) -> bool:
        """Remove an account's authenticator, its recovery codes and what its sessions proved.

        Returns whether there was one. The account's sessions stay signed in;
        none of them counts as verified any longer.
        """

    @abstractmethod
    async def get_session_two_factor(self, user_id: str, sid: str) -> Row | None:
        """Fetch what session *sid* of *user_id* has proved, or None for no such live session.

        Returns: ``enrolled`` (the account has a confirmed authenticator),
        ``verified_at``, ``environment``. Never cached: a code given, or an
        authenticator removed, counts on the very next request.
        """

    # -- browser sessions ----------------------------------------------------
    #
    # A browser holds one cookie naming one browser session, and that session
    # lists the accounts signed in there, each through its own auth session.

    @abstractmethod
    async def create_browser_session(
        self, *, browser_session_id: str, secret_hash: str, expires_at: datetime
    ) -> None:
        """Insert a browser session with no accounts yet."""

    @abstractmethod
    async def get_browser_session(self, secret_hash: str) -> Row | None:
        """Fetch a browser session by the hash of its cookie.

        Returns: ``id, active_user_id, expires_at, revoked``.
        """

    @abstractmethod
    async def rotate_browser_session(
        self,
        browser_session_id: str,
        *,
        current_secret_hash: str,
        new_secret_hash: str,
        expires_at: datetime | None = None,
    ) -> bool:
        """Replace the cookie hash if it is still *current_secret_hash*.

        Extends the expiry to *expires_at* when that is later. Returns False
        when another request rotated it first or the session is revoked.
        """

    @abstractmethod
    async def list_browser_session_accounts(self, browser_session_id: str) -> list[Row]:
        """Return the accounts signed in to a browser, oldest first.

        Each row carries the account's ``auth_session_id`` and that session's
        ``sid``, ``session_expires_at`` and ``session_revoked`` (all None once
        the session row is gone), and the user's profile columns (None once
        the user row is gone).
        """

    @abstractmethod
    async def attach_browser_session_account(
        self, browser_session_id: str, *, user_id: str, auth_session_id: str
    ) -> bool:
        """Make *auth_session_id* the browser's session for *user_id* and its active account.

        Revokes the session the browser held for that account before, if any.
        Returns False, changing nothing, when the browser session is retired.
        """

    @abstractmethod
    async def sign_in_to_browser_session(
        self,
        browser_session_id: str,
        *,
        user_id: str,
        auth_session_id: str,
        current_secret_hash: str,
        new_secret_hash: str,
        expires_at: datetime,
    ) -> BrowserSignIn:
        """Attach a sign-in to a browser and replace its cookie hash, as one change.

        What :meth:`attach_browser_session_account` and then
        :meth:`rotate_browser_session` do, but only while the cookie hash is
        still *current_secret_hash*, the one the sign-in's request presented:
        whoever rotated the cookie since holds a value the account must not be
        added to. Returns ``"signed_in"`` when done; otherwise changes nothing
        and returns ``"retired"`` (the browser session is retired) or
        ``"changed"`` (its cookie hash is no longer *current_secret_hash*).
        """

    @abstractmethod
    async def set_browser_session_active(
        self, browser_session_id: str, user_id: str | None
    ) -> None:
        """Choose the browser's active account, or none."""

    @abstractmethod
    async def detach_browser_session_account(self, browser_session_id: str, user_id: str) -> int:
        """Revoke and remove one account's session in a browser.

        Clears the active account when it was this one, and retires the
        browser session in the same transaction when no account remains, so a
        concurrent attach either precedes it or sees the browser retired.
        Returns how many accounts remain signed in to the browser.
        """

    @abstractmethod
    async def revoke_browser_session(self, browser_session_id: str) -> list[str]:
        """Revoke every account's session in a browser, and the browser session.

        Returns the accounts whose sessions were revoked, so a caching layer
        forgets their cached session liveness and no other account's.
        """

    # -- login events (audit) ------------------------------------------------

    @abstractmethod
    async def record_login_event(
        self,
        *,
        email: str,
        outcome: str,
        failure_reason: str | None,
        user_id: str | None,
        ip: str | None,
        user_agent: str | None,
    ) -> None:
        """Insert one row into ``login_events``.

        Best-effort for callers — callers may catch + log on exception so
        audit failures don't break login. ``outcome`` must be one of
        ``'success'`` | ``'failure'``. ``email`` is the identifier the client
        signed in with: an email address or, for an account without one, a
        login name.
        """

    @abstractmethod
    async def purge_login_events_older_than(self, days: int) -> int:
        """Delete ``login_events`` rows older than ``days``.

        Returns the deleted row count.
        """

    @abstractmethod
    async def purge_login_events_for_user(self, user_id: str) -> int:
        """Delete all ``login_events`` rows for ``user_id``.

        Returns the deleted row count.
        """

    # -- email verification tokens -------------------------------------------
    #
    # A verification or reset link is stored by the hash of its token
    # (serving.auth.mail_links), never by the token: a read of these tables
    # must not yield a link that works. Every method here takes that hash.

    @abstractmethod
    async def create_verification_token(
        self,
        *,
        token_hash: str,
        user_id: str,
        expires_at: datetime,
        pending_email: str | None = None,
    ) -> None:
        """Insert a new email verification link, by the hash of its token."""

    @abstractmethod
    async def get_verification_token(self, token_hash: str) -> Row | None:
        """Fetch the verification link whose token hashes to *token_hash*.

        Returns: ``user_id, created_at, expires_at, used_at, pending_email``.
        """

    @abstractmethod
    async def mark_verification_used(self, token_hash: str) -> None:
        """Set ``used_at = NOW()`` on the link whose token hashes to *token_hash*."""

    @abstractmethod
    async def mark_user_email_verified(self, user_id: str) -> None:
        """Set ``email_verified = TRUE`` on the user."""

    @abstractmethod
    async def delete_user_verification_tokens(self, user_id: str) -> None:
        """Delete all verification tokens for a user."""

    # -- password reset tokens -----------------------------------------------

    @abstractmethod
    async def create_reset_token(
        self,
        *,
        token_hash: str,
        user_id: str,
        expires_at: datetime,
    ) -> None:
        """Insert a new password reset link, by the hash of its token."""

    @abstractmethod
    async def get_reset_token(self, token_hash: str) -> Row | None:
        """Fetch the reset link whose token hashes to *token_hash*.

        Returns: ``user_id, created_at, expires_at, used_at``.
        """

    @abstractmethod
    async def delete_user_reset_tokens(self, user_id: str) -> None:
        """Delete all reset tokens for a user."""

    @abstractmethod
    async def set_user_password(
        self, user_id: str, password_hash: str, *, replacing: str | None = None
    ) -> bool:
        """Give an account a password, unless it signs in through single sign-on only.

        False, with nothing written, for a member of an organization that is
        not a platform administrator. A store that keeps no organizations
        writes the password as any other field.

        *replacing*, when the caller checked the account's current password,
        is the hash it was checked against: the new password is written only
        while the account still has that one, so a change that checked the old
        password cannot undo a reset or another change that committed since.
        False, with nothing written, when the account is gone by then.

        This default reads the account and then writes, so a reset that
        commits in between is not seen: a store that serves requests
        concurrently overrides it and compares under the lock on the
        account's row that its reset takes (``PostgresOperationalStore``).

        Raises:
            PasswordChangedError: When *replacing* is no longer the account's
                password. Nothing was written.
        """

    @abstractmethod
    async def redeem_reset_token(
        self, token_hash: str, *, password_hash: str, unopened: bool = False
    ) -> ResetRedemption:
        """Spend the reset link whose token hashes to *token_hash*, all in one transaction.

        When the link is live, the account's password becomes *password_hash*,
        every reset link the account holds is deleted, and so is every session
        it holds; otherwise nothing changes and the outcome says why the link
        was refused. Redemptions of one account's links take turns, so of any
        number of concurrent ones -- of the same link or of sibling links --
        exactly one resets the password, and a failure leaves the link, the
        password and the sessions as they were. A caching layer forgets the
        account's cached user row and session liveness after a reset.

        With *unopened*, only for an account nobody can sign in to yet, as
        :meth:`unopened_application_account` says; any other answers ``"invalid"``.
        """

    # -- identity authorization codes ----------------------------------------

    @abstractmethod
    async def create_identity_auth_code(
        self,
        *,
        code_hash: str,
        user_id: str,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        expires_at: datetime,
        scope: str | None = None,
    ) -> None:
        """Insert a one-time cross-service authorization code.

        *scope* is what the owner allowed beside the sign-in, if anything.
        The code is stored hashed: a read of this table must not yield codes
        that can be exchanged.
        """

    @abstractmethod
    async def consume_identity_auth_code(self, code_hash: str) -> Row | None:
        """Atomically claim an unused, unexpired authorization code.

        Returns ``client_id, redirect_uri, code_challenge, user_id, scope`` on a
        successful claim, or ``None`` when the code is unknown, expired, or
        already used — the caller cannot tell those apart, and should not.

        Must be a single statement. Reading the row and then marking it used is
        a race in which two concurrent exchanges both observe an unused code.
        """

    # -- API key authorization codes ----------------------------------------

    @abstractmethod
    async def create_api_key_authorization_code(
        self,
        *,
        code_hash: str,
        user_id: str,
        callback_url: str,
        code_challenge: str,
        expires_at: datetime,
    ) -> None:
        """Insert a one-time code a user approved for an application.

        The code is stored hashed: a read of this table must not yield codes
        that can be exchanged for an API key. *callback_url* is stored without
        its query string, which is the application's own state.
        """

    @abstractmethod
    async def consume_api_key_authorization_code(self, code_hash: str) -> Row | None:
        """Atomically claim an unused, unexpired API key authorization code.

        Returns ``user_id, callback_url, code_challenge`` on a successful
        claim, or ``None`` when the code is unknown, expired or already used;
        the caller cannot tell those apart, and should not.

        Must be a single statement, as for identity codes: reading the row and
        then marking it consumed lets two concurrent exchanges both find it
        unused, and each would create a key.
        """

    # -- application accounts ------------------------------------------------

    @abstractmethod
    async def application_account_user(self, *, application: str, handle_hash: str) -> str | None:
        """Return the account bound to *application*'s handle, or ``None`` before one is made."""

    @abstractmethod
    async def create_application_account(
        self,
        *,
        application: str,
        handle_hash: str,
        user_id: str,
        login_name: str,
        user_name: str,
        per_hour: int,
    ) -> tuple[str, bool]:
        """Make the account *application*'s handle stands for, unless one is bound already.

        Returns the bound account's id, and whether this call made it. One
        transaction under a lock per application: the binding is read again
        under it, so two requests for one new handle make one account, and no
        two requests both take the hour's last account. The account is active,
        with no email, password or phone, the given login name, ``signup_consent``
        ``none``, and its Default project.

        Raises:
            ApplicationAccountLimitReachedError: *application* made *per_hour*
                accounts in the last hour.
        """

    @abstractmethod
    async def unopened_application_account(
        self, *, application: str, handle_hash: str
    ) -> str | None:
        """The account *application* made for a handle, while nobody signs in to it.

        ``None`` once it has an email, a phone or an identity at a provider, and
        for a handle that stands for an account its owner linked.
        """

    @abstractmethod
    async def link_application_account(
        self, *, application: str, handle_hash: str, user_id: str
    ) -> str | None:
        """Bind *application*'s handle to an account its owner linked.

        The link replaces the handle's earlier one and the account's earlier one
        for the application, under the lock :meth:`create_application_account`
        takes, and comes before the account made for the handle, which stays.
        If the application had the account made for another handle, that handle
        no longer stands for it: an account has one handle in an application.
        Returns the account the handle stood for before, or ``None``.
        """

    @abstractmethod
    async def unlink_application_account(self, *, application: str, handle_hash: str) -> None:
        """Forget the account an owner linked to *application*'s handle, if any."""

    @abstractmethod
    async def revoke_older_application_keys(
        self, *, user_id: str, application: str, newer_than: int, oldest: int = 0
    ) -> int:
        """Revoke the account's active keys for *application* older than key *newer_than*, back to key *oldest*.

        A key is *application*'s when its metadata names it, as the auth
        lookups read ``key_application``. Under the account lock, so a key
        created meanwhile is either newer, and kept, or older, and revoked.
        Returns how many were revoked.
        """

    # -- inference grants ----------------------------------------------------

    @abstractmethod
    async def get_quota_context_for_user(self, user_id: str) -> list[Row]:
        """Return the account's quota-bearing row: at most one, none without a live key.

        A grant carries no API key, so the limit it must be metered against
        cannot be looked up the usual way (by key hash). This finds it by user
        instead, applying the same filters ``get_auth_context_by_key_hash``
        does: active key, unexpired, active user.

        An account may hold several active keys, and each carries the
        account's quota (see :meth:`create_key`), so one row answers for all
        of them. Returns a **list**: more than one row breaks this contract,
        and the caller refuses rather than pick between limits. An empty list
        means "no key", which is also a refusal: a user with no key has no
        configured limit, and absence of a limit must never be read as
        absence of a ceiling.
        """

    @abstractmethod
    async def upsert_agent_grant(
        self,
        *,
        grant_id: str,
        user_id: str,
        external_job_id: str,
        external_attempt_id: str,
        allowed_models: list[str],
        expires_at: datetime,
    ) -> Row:
        """Create a grant, or return the existing one for this attempt.

        Idempotent by ``(external_job_id, external_attempt_id)``: a control
        plane that retries after a timeout must get its grant back, not a
        second capability that nothing is tracking. The returned row is
        authoritative — on a retry it carries the **first** grant's id, scope
        and expiry, which is what the caller must use.
        """

    @abstractmethod
    async def get_agent_grant(self, grant_id: str) -> Row | None:
        """Fetch a grant row by id, live or not.

        Liveness is the caller's decision (``grants.is_live``): revoked and
        expired grants still need to be readable to answer accurately.
        """

    @abstractmethod
    async def renew_agent_grant(self, grant_id: str, *, expires_at: datetime) -> Row | None:
        """Extend a live grant's expiry, returning the updated row.

        A grant that already lives past *expires_at* keeps its expiry.

        Returns ``None`` when the grant is unknown, revoked, or already
        expired — a lapsed grant is not resurrected, because the control plane
        stopping and restarting is exactly the case the TTL exists to bound.
        """

    @abstractmethod
    async def revoke_agent_grant(self, grant_id: str) -> bool:
        """Mark a grant revoked. Returns whether this call did the revoking.

        Idempotent: revoking an already-revoked grant is a success, since the
        caller's intent already holds.
        """

    # -- admin audit log -----------------------------------------------------

    @abstractmethod
    async def log_admin_action(
        self,
        *,
        action: str,
        details: dict[str, Any] | None = None,
        success: bool = True,
        actor: AuditActor | None = None,
        target: AuditTarget | None = None,
        organization_id: str | None = None,
    ) -> None:
        """Insert a row into admin_audit_log.

        *actor* and *target* are the row's attribution (see
        :mod:`serving.audit`): ``actor_type`` / ``actor_id`` / ``source_ip``
        come from the actor, with ``admin_ip`` mirroring its address, and
        ``target_user_id`` is set only for a user target. *organization_id* is
        the organization the row belongs to, None for a row of none.
        """

    @abstractmethod
    async def list_audit_log(
        self,
        *,
        action: str | None = None,
        target_user_id: str | None = None,
        organization_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[int, list[Row]]:
        """Return ``(total_count, audit_rows)`` with optional filters.

        Each row has the legacy columns and the attribution columns
        (``actor_type``, ``actor_id``, ``target_type``, ``target_id``), NULL
        for a row written without them. *organization_id* keeps only the rows
        of that organization.
        """

    @abstractmethod
    async def list_audit_actions(self) -> list[str]:
        """Return every distinct ``action`` recorded in the audit log, sorted.

        The admin audit filter offers these, so an action can be filtered
        on as soon as it has been recorded, without a client-side list.
        """

    # -- cost counters (user_daily_cost table) ---------------------------------

    @abstractmethod
    async def increment_user_cost_amount(
        self,
        user_id: str,
        cost: Decimal | float,
        *,
        day: str | None = None,
        api_key_id: int | None = None,
        requests: int = 1,
        project_id: str | None = None,
    ) -> None:
        """Write native accounting money; implementations must persist it atomically.

        :meth:`increment_user_cost` in the ledger currency: the same counters,
        keys and scopes, written in their native columns.
        """

    @abstractmethod
    async def get_user_cost_today_amount(self, user_id: str) -> Decimal:
        """Read today's primary native accounting amount."""

    @abstractmethod
    async def get_user_cost_month_amount(self, user_id: str) -> Decimal:
        """Read this UTC month's primary native accounting amount."""

    @abstractmethod
    async def increment_user_cost(
        self,
        user_id: str,
        cost_usd: float,
        *,
        day: str | None = None,
        api_key_id: int | None = None,
        requests: int = 1,
        project_id: str | None = None,
    ) -> None:
        """Atomically increment the daily cost counter for *user_id*.

        Uses upsert: inserts a new row if none exists for (user_id, day),
        otherwise adds *cost_usd* to the existing total and *requests* to
        the request count.

        The key's counter is written with the account's, both or neither:
        the key's budgets read it, so it is a quota input too.

        Only call this for billed requests (successful responses where
        cost > 0), not for auth failures or 4xx errors. Request handlers do
        not call it: they record costs in :mod:`serving.spend_ledger`, which
        writes them.

        Args:
            project_id: Project attributed at request admission.
            user_id: The user whose cost to increment.
            cost_usd: Amount to add (must be >= 0).
            day: Date string (YYYY-MM-DD). Defaults to UTC today.
            api_key_id: The key the request was made with, whose own daily
                counter (``api_key_daily_cost``) is bumped as well; None for a
                request made without one of the account's keys.
            requests: How many requests *cost_usd* is the cost of.
        """

    @abstractmethod
    async def increment_user_costs(self, increments: Sequence[CostIncrement]) -> None:
        """Add every increment to its counters, in one transaction, exactly once.

        Raises :class:`CostWriteOutcomeUnknown` when it cannot tell whether
        that transaction committed.
        """

    @abstractmethod
    async def get_user_cost_today(self, user_id: str) -> float:
        """Return total cost_usd for *user_id* since UTC midnight today.

        Reads from the ``user_daily_cost`` counter table, not from logs.
        """

    @abstractmethod
    async def get_user_cost_period(
        self,
        user_id: str,
        period: Literal["today", "month"],
    ) -> float:
        """Return total cost_usd for *user_id* within the given period.

        Reads from the ``user_daily_cost`` counter table.
        ``today`` returns the current day's total.
        ``month`` sums all days in the current UTC month.
        """

    @abstractmethod
    async def get_user_cost_history(self, user_id: str, days: int = 7) -> list[Row]:
        """Return daily costs in ascending UTC date order, omitting days without activity."""

    @abstractmethod
    async def get_bulk_user_cost_history(
        self, user_ids: list[str], days: int = 7
    ) -> dict[str, list[Row]]:
        """Return daily cost histories grouped by user ID."""

    @abstractmethod
    async def get_users_summary(self) -> Row:
        """Summarize pending users, top spenders, spending anomalies and users near quota."""

    @abstractmethod
    async def query_users_at_daily_quota(
        self,
        *,
        limit: int = 500,
    ) -> list[tuple[str, str, float, float]]:
        """Return users whose UTC daily spend has consumed their own quota.

        Returns ``(user_id, role, spend_usd, quota_usd)`` tuples, largest
        overage (``spend - quota``) first. Reads today's row from the
        ``user_daily_cost`` counter table and the limit from the account's
        active API keys, which all carry the same account quota (one row per
        user, however many keys it holds), or from a tag of the account that
        sets a lower one.

        This replaced a per-*role* threshold query, which could not work: the
        enforced cap is ``api_keys.quota_daily_cost_usd``, the account's own
        number, and the gate stops spending at that cap. A role threshold
        above the cap is unreachable (the gate caps spend first), and one below
        it fires on users who were never refused anything. Only the account's
        own limit answers "did this user run out?".

        Implementations must use the enforcer's predicate verbatim — ``spend +
        ESTIMATED_REQUEST_COST_USD > quota`` — so a user appears here on the
        request the gate starts refusing, not one earlier or later. Take the
        two numbers from :mod:`serving.quota`
        (:data:`~serving.quota.ESTIMATED_REQUEST_COST_USD` and the NULL
        fallback :data:`~serving.quota.DEFAULT_DAILY_QUOTA_USD`).

        Args:
            limit: Most rows to return. Implementations log when the result is
                truncated, so a day that overflows it is visible rather than
                silently cut off.
        """

    @abstractmethod
    async def get_batch_usage_amount(
        self, user_ids: list[str], period: Literal["today", "month"]
    ) -> dict[str, Decimal]:
        """Return native monetary totals for a batch of users."""

    @abstractmethod
    async def get_batch_usage(
        self,
        user_ids: list[str],
        period: Literal["today", "month"],
    ) -> dict[str, float]:
        """Return ``{user_id: cost_usd}`` for a batch of users.

        Reads from the ``user_daily_cost`` counter table.
        Used by admin list endpoints to avoid N+1 queries.
        """

    # -- user preferences (JSONB on users table) -----------------------------

    @abstractmethod
    async def get_user_preferences(self, user_id: str) -> dict[str, Any]:
        """Return the preferences JSONB column for *user_id*, parsed as dict.

        A document stored far over :data:`USER_PREFERENCES_MAX_BYTES`, which
        only an older version can have written, reads as just the entries
        ``get_user_by_id`` carries: decoding it must not cost more than an
        ordinary one.
        """

    # Preferences are written one key at a time, in the database. A whole-column
    # write from a value read earlier loses whatever another request wrote to a
    # different key in between, so there is deliberately no such method.

    @abstractmethod
    async def set_user_preference(self, user_id: str, key: str, value: Any) -> bool:
        """Set one preference key atomically; return False when there is no such user."""

    @abstractmethod
    async def set_user_preference_if_newer(
        self,
        user_id: str,
        key: str,
        value: dict[str, Any],
        chosen_at: datetime,
    ) -> dict[str, Any] | None:
        """Set a timestamped preference unless the stored one is at least as recent.

        ``value`` carries its own ``chosen_at`` (ISO 8601). The comparison and
        the write are one statement, so of two overlapping requests the more
        recent choice is the one kept whichever lands last. Returns the value
        now stored — this one, or the newer one already there — or ``None``
        when there is no such user.
        """

    @abstractmethod
    async def get_user_avatar(self, user_id: str) -> str | None:
        """Return the user's portrait data URL, or None.

        Kept out of the user row the hot paths read, so a portrait never
        travels with an authentication lookup.
        """

    @abstractmethod
    async def set_user_avatar(self, user_id: str, avatar_data_url: str | None) -> None:
        """Replace the user's portrait; None removes it."""

    # -- signup domain allowlist --------------------------------------------

    @abstractmethod
    async def list_signup_allowed_domains(self) -> list[Row]:
        """Return all rows in ``signup_allowed_domains`` ordered by created_at DESC.

        Each row contains: ``domain``, ``is_wildcard``, ``created_at``,
        ``created_by`` (user id), and ``created_by_email`` (joined from users
        table; may be None when the creator was deleted or unknown).
        """

    @abstractmethod
    async def add_signup_allowed_domain(
        self,
        *,
        domain: str,
        is_wildcard: bool,
        created_by: str | None,
    ) -> Row:
        """Insert a new allowlist entry. Returns the inserted row.

        Implementations must raise an exception on duplicate composite key
        ``(domain, is_wildcard)``.
        """

    @abstractmethod
    async def remove_signup_allowed_domain(
        self,
        *,
        domain: str,
        is_wildcard: bool,
    ) -> bool:
        """Delete an allowlist entry. Returns True if a row was removed."""

    @abstractmethod
    async def signup_allowlist_is_empty(self) -> bool:
        """Return True when ``signup_allowed_domains`` has no rows.

        Hot-path read used during signup; callers should layer their own
        TTL cache for performance.
        """

    @abstractmethod
    async def is_signup_domain_allowed(self, email: str) -> bool:
        """Return True if *email*'s domain is on the signup allowlist.

        Match rules:
        - Exact match against rows where ``is_wildcard=FALSE``.
        - Suffix match against rows where ``is_wildcard=TRUE``: walks parent
          labels of the email's domain. ``*.example.com`` matches
          ``a.example.com`` and ``a.b.example.com`` but **not** the bare
          suffix ``example.com``.

        Returns False on malformed email (no ``@`` or empty domain) and on
        an empty allowlist (callers handle "empty allowlist = allow").
        """

    # -- site settings (runtime feature flags) --------------------------------

    @abstractmethod
    async def get_setting(self, key: str) -> Row | None:
        """Fetch a single site_settings row by key.

        Returns columns: key, value, value_type, updated_at, updated_by.
        """

    @abstractmethod
    async def set_setting(
        self, key: str, value: str, value_type: str, updated_by: str | None
    ) -> None:
        """Upsert a site_settings row."""

    @abstractmethod
    async def set_settings(
        self, rows: Sequence[tuple[str, str, str]], updated_by: str | None
    ) -> None:
        """Upsert several ``(key, value, value_type)`` site_settings rows: all of them or none."""

    @abstractmethod
    async def compare_and_set_setting(
        self,
        key: str,
        expected: str | None,
        value: str,
        value_type: str,
        updated_by: str | None,
    ) -> bool:
        """Publish only if the row still has *expected* (None means absent)."""

    @abstractmethod
    async def insert_setting_within_limits(
        self,
        key: str,
        value: str,
        value_type: str,
        updated_by: str | None,
        limits: Sequence[tuple[str, int]],
    ) -> bool:
        """Insert a new row unless *key* exists or the row would pass one of *limits*.

        Each limit is ``(prefix, most)``: at most *most* rows whose key starts
        with *prefix*, held when *key* starts with it too. The counts and the
        insert are one step against every other call: two inserts at once
        cannot both take the last place. Returns False when *key* already exists.

        Raises:
            SettingsLimitReached: The row would pass a limit; nothing was written.
        """

    @abstractmethod
    async def delete_setting(self, key: str) -> bool:
        """Delete a site_settings row by key. Returns True when removed."""

    @abstractmethod
    async def list_settings(self) -> list[Row]:
        """Return all site_settings rows."""

    @abstractmethod
    async def get_model_visibility_override(self, model_id: str) -> Row | None:
        """Fetch a single model visibility override row by model_id."""

    @abstractmethod
    async def set_model_visibility_override(
        self,
        model_id: str,
        required_role: str,
        updated_by: str | None,
    ) -> None:
        """Upsert a model visibility override row."""

    @abstractmethod
    async def delete_model_visibility_override(self, model_id: str) -> bool:
        """Delete a model visibility override row. Returns True if removed."""

    @abstractmethod
    async def list_model_visibility_overrides(self) -> list[Row]:
        """Return all model visibility override rows ordered by model_id."""

    @abstractmethod
    async def list_disabled_providers(self) -> list[Row]:
        """Return all disabled-provider rows ordered by provider."""

    @abstractmethod
    async def set_provider_disabled(self, provider: str, updated_by: str | None) -> None:
        """Mark an upstream provider disabled (upsert). Excludes it from routing."""

    @abstractmethod
    async def clear_provider_disabled(self, provider: str) -> bool:
        """Re-enable a provider by deleting its row. Returns True if removed."""

    @abstractmethod
    async def get_model_concurrency_exemption(self, model_id: str) -> Row | None:
        """Fetch a single model concurrency exemption row by model_id."""

    @abstractmethod
    async def set_model_concurrency_exemption(
        self,
        model_id: str,
        updated_by: str | None,
    ) -> None:
        """Upsert a model concurrency exemption row (presence of row = exempt)."""

    @abstractmethod
    async def delete_model_concurrency_exemption(self, model_id: str) -> bool:
        """Delete a model concurrency exemption row. Returns True if removed."""

    @abstractmethod
    async def list_model_concurrency_exemptions(self) -> list[Row]:
        """Return all model concurrency exemption rows ordered by model_id."""

    @abstractmethod
    async def list_weight_overrides_for_model(self, model_id: str) -> list[Row]:
        """Return provider weight overrides for a model ordered by endpoint_id."""

    @abstractmethod
    async def list_all_weight_overrides(self) -> list[Row]:
        """Return all provider weight override rows ordered by model_id and endpoint_id."""

    @abstractmethod
    async def upsert_weight_override(
        self,
        model_id: str,
        endpoint_id: str,
        weight: float,
        updated_by: str | None,
    ) -> None:
        """Upsert a provider weight override row."""

    @abstractmethod
    async def delete_weight_override(self, model_id: str, endpoint_id: str) -> bool:
        """Delete a provider weight override row. Returns True if removed."""

    @abstractmethod
    async def list_route_capability_overrides_for_model(self, model_id: str) -> list[Row]:
        """Return admin capability overrides for one model's routes, ordered by route_id."""

    @abstractmethod
    async def list_all_route_capability_overrides(self) -> list[Row]:
        """Return all admin capability override rows ordered by model_id and route_id."""

    @abstractmethod
    async def upsert_route_capability_override(
        self,
        model_id: str,
        route_id: str,
        capabilities: dict[str, Any],
        updated_by: str | None,
    ) -> None:
        """Upsert the capabilities an admin set for one route.

        The row overrides what the route was given by ``models.yaml`` or declared
        with when it was created; deleting it returns the route to that value.
        """

    @abstractmethod
    async def delete_route_capability_override(self, model_id: str, route_id: str) -> bool:
        """Delete one route's capability override. Returns True if removed."""

    @abstractmethod
    async def list_provider_route_configs_for_model(self, model_id: str) -> list[Row]:
        """Return provider route override rows for one model ordered by route_id."""

    @abstractmethod
    async def list_all_provider_route_configs(self) -> list[Row]:
        """Return all provider route override rows ordered by model_id and route_id."""

    @abstractmethod
    async def upsert_provider_route_config(
        self,
        model_id: str,
        route_id: str,
        provider: str,
        openrouter_sort: str | None,
        base_url: str,
        api_key_id: str | None,
        provider_model_id: str,
        quota_limit: int | None,
        concurrency_limit: int | None,
        updated_by: str | None,
        deployment_type: str | None = None,
        deployment_type_inferred: bool = False,
    ) -> None:
        """Upsert a runtime provider route override row."""

    @abstractmethod
    async def delete_provider_route_config(self, model_id: str, route_id: str) -> bool:
        """Delete a provider route override row. Returns True if removed."""

    @abstractmethod
    async def list_provider_route_candidates_for_model(self, model_id: str) -> list[Row]:
        """Return DB-backed runtime provider route candidates for one model."""

    @abstractmethod
    async def list_all_provider_route_candidates(self) -> list[Row]:
        """Return all DB-backed runtime provider route candidates."""

    @abstractmethod
    async def upsert_provider_route_candidate(
        self,
        model_id: str,
        route_id: str,
        route_type: str,
        provider: str,
        openrouter_sort: str | None,
        base_url: str,
        api_key_id: str | None,
        provider_model_id: str,
        quota_limit: int | None,
        concurrency_limit: int | None,
        weight: float,
        pricing: dict[str, str] | None,
        capabilities: dict[str, Any] | None,
        updated_by: str | None,
        deployment_type: str | None = None,
        endpoint_id: str | None = None,
        deployment_type_inferred: bool = False,
    ) -> None:
        """Upsert a DB-backed runtime provider route candidate.

        ``capabilities`` holds a runtime model's declared context window, output
        cap, input modalities and tool support. None declares nothing: a new
        row stores NULL and an existing row keeps what it has, so a stored
        declaration is never cleared by a write that did not carry one.
        ``endpoint_id`` is the route's endpoint id when an edit moved it away
        from ``route_id``; None means the two are the same.
        """

    @abstractmethod
    async def update_provider_route_candidate(
        self,
        model_id: str,
        route_id: str,
        *,
        expected_updated_at: datetime,
        provider: str,
        openrouter_sort: str | None,
        base_url: str,
        api_key_id: str | None,
        provider_model_id: str,
        quota_limit: int | None,
        concurrency_limit: int | None,
        pricing: dict[str, str] | None,
        deployment_type: str,
        endpoint_id: str | None,
        previous_endpoint_id: str,
        updated_by: str | None,
        deployment_type_inferred: bool = False,
    ) -> datetime | None:
        """Edit one runtime provider route candidate in place.

        The row is written only while its ``updated_at`` still equals
        ``expected_updated_at``, so an edit made from stale state matches
        nothing. ``endpoint_id`` None means the route's endpoint id is its
        ``route_id``. When the effective endpoint id differs from
        ``previous_endpoint_id``, the route's weight override moves with it in
        the same transaction, replacing any leftover row at the new id. Route
        type, weight and capabilities are left as stored.

        Returns the row's new ``updated_at``, or None when no row matched.
        """

    @abstractmethod
    async def list_all_provider_route_states(self) -> list[Row]:
        """Return every route's admin state: disabled and/or removed, by (model, route id)."""

    @abstractmethod
    async def list_provider_route_states_for_model(self, model_id: str) -> list[Row]:
        """Return stored admin route states for one model ordered by route id."""

    @abstractmethod
    async def set_provider_route_state(
        self,
        model_id: str,
        route_id: str,
        *,
        disabled: bool,
        removed: bool,
        updated_by: str | None,
        expected_disabled: bool | None = None,
        expected_removed: bool | None = None,
    ) -> bool:
        """Store one route's admin state; neither flag set deletes its row.

        ``disabled`` keeps the route configured but out of selection, retries,
        fallback and offload. ``removed`` takes a config (models.yaml) route out
        of this deployment without touching the file. Both are keyed by the
        route id, which survives edits that move the route's endpoint.

        ``expected_disabled`` and ``expected_removed`` (given together) make the
        write a compare-and-set: it happens only while the stored flags still
        equal them, a route without a row counting as neither flag set, so a
        write built from a stale snapshot cannot overwrite the other flag.
        Returns whether the state was written (always True without them).
        """

    @abstractmethod
    async def list_all_provider_route_batch_policies(self) -> list[Row]:
        """Return every route's stored batch choice (``batch_allowed``), by (model, route id)."""

    @abstractmethod
    async def set_provider_route_batch_policy(
        self,
        model_id: str,
        route_id: str,
        *,
        batch_allowed: bool | None,
        updated_by: str | None,
    ) -> None:
        """Store whether batch work may use one route; ``None`` deletes the choice.

        A route without a choice follows its locality (``serving.config.batch_routes``).
        Keyed by the model's canonical id and the route id, as the route states are.
        """

    @abstractmethod
    async def delete_provider_route_candidate(self, model_id: str, route_id: str) -> bool:
        """Delete a runtime provider route candidate row. Returns True if removed."""

    @abstractmethod
    async def delete_provider_route_candidate_with_config(
        self,
        model_id: str,
        route_id: str,
    ) -> bool:
        """Atomically delete a route candidate, its override row and its route state."""

    @abstractmethod
    async def delete_runtime_model_state(
        self,
        model_id: str,
        setting_keys: Sequence[str],
    ) -> bool:
        """Atomically delete all persisted state owned by a runtime model.

        ``setting_keys`` is supplied by the caller so the storage layer does not
        depend on serving-layer key conventions. Returns True when at least one
        provider route candidate was removed.
        """

    # -- routewise probes ----------------------------------------------------

    @abstractmethod
    async def insert_routewise_probe_sample(
        self,
        *,
        model_id: str,
        endpoint_id: str,
        ttft_ms: float | None,
        ok: bool,
        error: str | None,
        cost_usd: float | None,
        checked_at: datetime | None = None,
    ) -> int | None:
        """Persist one active RouteWise latency probe outcome and return its row id."""

    @abstractmethod
    async def list_routewise_probe_samples(
        self,
        *,
        model_id: str | None = None,
        endpoint_id: str | None = None,
        since: datetime | None = None,
        after_id: int | None = None,
        newest_first: bool = False,
        limit: int = 1000,
    ) -> list[Row]:
        """Return RouteWise probe samples, oldest-first by id unless newest_first is set."""

    @abstractmethod
    async def try_acquire_routewise_probe_lease(
        self,
        *,
        lease_key: str,
        holder_id: str,
        ttl_sec: float,
    ) -> bool:
        """Acquire or renew the active RouteWise probe lease for a router scope."""

    # -- role quota ----------------------------------------------------------

    @abstractmethod
    async def count_active_keys_for_role(self, role: str) -> tuple[int, int]:
        """Return ``(key_count, user_count)`` of unrevoked api_keys whose owner has this role.

        Used by the admin "apply role quota" preview; counts exactly the rows
        :meth:`apply_role_quota` writes.
        """

    @abstractmethod
    async def apply_role_quota(self, role: str, quota: Decimal) -> int:
        """Set ``quota_daily_cost_usd`` on every unrevoked api_key for this role.

        Every live key, suspended ones included, so an account's keys keep one
        quota (see :meth:`create_key`). Returns the number of rows updated.
        Atomic: a failure rolls back. Overwrites any per-account custom value.
        """

    # -- provider definitions -----------------------------------------------

    @abstractmethod
    async def list_provider_definitions(self) -> list[ProviderDefinitionRow]:
        """Return provider definitions, overrides, and disabled markers."""

    @abstractmethod
    async def get_provider_definition(self, provider: str) -> ProviderDefinitionRow | None:
        """Return one provider definition, override, or disabled marker if present."""

    @abstractmethod
    async def upsert_provider_definition(
        self,
        *,
        provider: str,
        display_name: str,
        adapter_kind: str,
        default_base_url: str,
        created_by: str | None,
        status: str = "active",
        serves_without_key: bool | None = None,
    ) -> ProviderDefinitionRow:
        """Create or update a provider definition or override.

        ``serves_without_key``: True records that the provider serves without a
        key, but only while it has no key row, in the same statement; False
        clears it; None leaves an existing row's value (a new row gets False).
        """

    @abstractmethod
    async def update_provider_definition(
        self,
        current: ProviderDefinitionRow,
        *,
        display_name: str,
        default_base_url: str,
        updated_by: str | None,
    ) -> ProviderDefinitionRow | None:
        """Update a definition only while it is still *current*, the row it was read as.

        Returns None, writing nothing, when it was changed or deleted since.
        """

    @abstractmethod
    async def delete_provider_definition(self, provider: str) -> bool:
        """Delete a provider definition row. Returns True if removed."""

    @abstractmethod
    async def delete_provider_keys_for_provider(self, provider: str) -> int:
        """Delete a provider's DB/env-key records and return the row count.

        Raises ``NimbusRouteConflict``, deleting nothing, while a Nimbus engine
        is bound to one of the keys.
        """

    # -- provider api keys ---------------------------------------------------

    @abstractmethod
    async def add_provider_key(
        self,
        *,
        provider: str,
        api_key: str,
        label: str | None,
        created_by: str | None,
        key_id: str | None = None,
        min_role: str = "free",
    ) -> str:
        """Insert a new upstream provider API key row.

        When ``key_id`` is supplied the caller-provided UUID is used instead
        of generating a new one. ``min_role`` reserves the key for that role and
        above (``"free"`` = shared by every tier). Returns the row id.

        The insert clears the provider definition's ``serves_without_key`` in
        the same transaction (the ``provider_key_added`` trigger): a provider
        given a key needs one from then on.
        """

    @abstractmethod
    async def get_provider_key_full(self, key_id: str) -> tuple[str, str] | None:
        """Return ``(provider, raw_key)`` for the row, or None if absent.

        Used by the admin delete endpoint to identify the raw key that was
        just removed without scanning every key for the provider.
        """

    @abstractmethod
    async def list_provider_keys(self, provider: str | None = None) -> list[ProviderKeyRow]:
        """Return masked rows for provider keys (both active and disabled).

        Filters by ``provider`` when supplied. The row ``status`` distinguishes
        active from disabled keys so the admin UI can render an enable/disable
        toggle. Raw secret material is never returned — see
        ``list_provider_keys_full`` for the boot-time loader.
        """

    @abstractmethod
    async def list_provider_keys_full(
        self,
        provider: str,
        *,
        exclude_ids: set[str] | None = None,
    ) -> list[str]:
        """Return raw active API keys for ``provider`` (boot-time only).

        Disabled keys are excluded so a disabled key is never re-seeded into a
        live pool at boot. ``exclude_ids`` omits DB rows that are bound to
        explicit provider-route configs/candidates, so route-scoped keys are not
        injected into a provider's global pool during boot.
        """

    @abstractmethod
    async def list_provider_key_values(self, provider: str) -> dict[str, str]:
        """Return ``{row_id: raw_key}`` for every provider key row, any status.

        Lets a caller holding masked rows work out which of them name the *same*
        credential — two rows can, and then the tier the pool enforces is the
        strictest of their declarations, not each row's own. Matching on the masked
        prefix instead would be ambiguous: keys shorter than 16 characters all mask
        to the same placeholder.
        """

    @abstractmethod
    async def list_provider_key_min_roles(
        self,
        provider: str,
        *,
        exclude_ids: set[str] | None = None,
    ) -> dict[str, str]:
        """Return ``{raw_key: min_role}`` for active keys of *provider*.

        The authority on DB-declared tiers: ``dynamic_keys`` caches this in memory
        and reconciles the live pools against it. Same filtering as
        ``list_provider_keys_full`` (active only, ``exclude_ids`` omitted).

        Keyed by raw value, because that is what a pool entry is keyed on and two
        rows may hold the same credential. Implementations must return the *most
        restrictive* tier when rows disagree — the pool enforces one tier, and
        widening it would hand reserved capacity to tiers it was withheld from.
        """

    @abstractmethod
    async def get_provider_key_min_role(self, key_id: str) -> str | None:
        """Return the row's ``min_role``, or None when the row is absent.

        Used by the admin enable path, which must re-inject a key at the tier it
        was reserved for rather than silently demoting it to shared.
        """

    @abstractmethod
    async def set_provider_key_min_role(self, key_id: str, min_role: str) -> bool:
        """Re-tier a provider key row. Returns True when a row was updated.

        Used by the admin min-role endpoint; the caller syncs the live key pools
        separately.
        """

    @abstractmethod
    async def set_provider_key_status(self, key_id: str, status: str) -> bool:
        """Set a provider key row's ``status`` (``"active"``/``"disabled"``).

        Returns True when a row was updated. Used by the admin enable/disable
        toggle; the caller syncs the live key pools separately.
        """

    @abstractmethod
    async def delete_provider_key(self, key_id: str) -> bool:
        """Hard-delete the provider key row. Returns True if a row was removed."""

    @abstractmethod
    async def disable_provider_env_key(
        self,
        *,
        provider: str,
        key_hash: str,
        key_prefix: str,
        disabled_by: str | None,
        removed: bool = False,
    ) -> None:
        """Persist a tombstone for an env-sourced provider API key.

        ``removed=False`` is a disable: the key stays listed and can be
        re-enabled. ``removed=True`` is a delete: workers still exclude the
        hash, and a later disable (``removed=False``) clears that flag.
        """

    @abstractmethod
    async def list_disabled_provider_env_key_hashes(self, provider: str) -> set[str]:
        """Return disabled env-sourced provider key hashes for ``provider``.

        Includes hashes an administrator removed. Pools exclude every tombstone,
        whether or not the admin list still shows it.
        """

    @abstractmethod
    async def list_removed_provider_env_key_hashes(self, provider: str) -> set[str]:
        """Return env-key hashes an administrator removed, not merely disabled."""

    @abstractmethod
    async def list_disabled_provider_env_keys(self, provider: str) -> list[tuple[str, str]]:
        """Return ``(key_hash, key_prefix)`` for disabled env keys of ``provider``.

        Unlike ``list_disabled_provider_env_key_hashes`` (boot-time hash set),
        this carries the masked prefix so the admin UI can display a disabled
        env key and offer to re-enable it. Removed hashes are included; the
        caller decides which of those to show.
        """

    @abstractmethod
    async def enable_provider_env_key(self, provider: str, key_hash: str) -> bool:
        """Remove an env-key tombstone so the key is used again.

        Returns True when a tombstone row was deleted.
        """

    @abstractmethod
    async def set_provider_env_key_min_role(
        self,
        *,
        provider: str,
        key_hash: str,
        key_prefix: str,
        min_role: str,
        updated_by: str | None,
    ) -> None:
        """Persist the tier reservation for an env-sourced provider key.

        Keyed by hash because an env credential has no row of its own — the same
        addressing the disable tombstone uses. ``min_role="free"`` clears the
        reservation.
        """

    @abstractmethod
    async def list_provider_env_key_min_roles(self, provider: str) -> dict[str, str]:
        """Return ``{key_hash: min_role}`` for reserved env keys of *provider*."""

    @abstractmethod
    async def list_provider_env_key_reservations(
        self,
        provider: str,
    ) -> list[tuple[str, str, str]]:
        """Return ``(key_hash, key_prefix, min_role)`` for reserved env keys.

        The prefix is what makes a reservation *presentable* when its credential is
        not currently configured anywhere — the raw value cannot be recovered then,
        so the admin view has nothing else to show. Without it such a row is both
        invisible and unclearable, while still applying the moment the credential
        returns.
        """

    @abstractmethod
    async def list_all_disabled_provider_env_keys(self) -> list[tuple[str, str, str]]:
        """Return ``(provider, key_hash, key_prefix)`` for all disabled env keys."""

    @abstractmethod
    async def list_all_provider_env_key_reservations(self) -> list[tuple[str, str, str, str]]:
        """Return ``(provider, key_hash, key_prefix, min_role)`` for all reserved env keys."""


# ---------------------------------------------------------------------------
# LogStore — api_logs
# ---------------------------------------------------------------------------


class LogStore(ABC):
    """Abstract interface for request logging and usage analytics.

    Implementations:
    - ``PostgresLogStore``: full rows in PostgreSQL (prompt/response content).
    """

    # -- lifecycle -----------------------------------------------------------

    @abstractmethod
    async def initialize(self) -> None:
        """Create tables/indexes and run any idempotent migrations."""

    @abstractmethod
    async def cleanup(self) -> None:
        """Release connections / close pools."""

    @abstractmethod
    async def health_check(self) -> bool:
        """Return True if the store is reachable and healthy."""

    # -- request logging -----------------------------------------------------

    @abstractmethod
    async def log_request(
        self,
        *,
        request_id: str,
        model_id: str,
        provider: str,
        prompt: list[dict[str, Any]] | str,
        response: dict[str, Any] | str | None,
        usage: dict[str, Any] | None,
        latency_ms: int,
        status_code: int,
        error: str | None = None,
        params: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        ttft_ms: int | None = None,
        pricing: dict[str, str] | None = None,
        upstream_cost_usd: float | None = None,
        request_payload: dict[str, Any] | None = None,
        served_model_id: str | None = None,
        unfiltered_response: dict[str, Any] | None = None,
    ) -> None:
        """Insert a single request log row. Idempotent (ON CONFLICT DO NOTHING)."""

    # -- usage / cost queries ------------------------------------------------

    @abstractmethod
    async def get_user_usage_detail(
        self,
        user_id: str,
        windows: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        """Return detailed usage stats for a user (today, week, month, all-time).

        Used by the user dashboard ``/user/usage`` endpoint.
        Returns dict with keys ``today``, ``week``, ``month``, ``alltime`` --
        only those named in *windows* when given -- each containing
        ``requests``, ``cost_usd``, ``prompt_tokens``,
        ``completion_tokens``, ``cache_read_tokens``, ``cache_write_tokens``,
        ``reasoning_tokens`` and ``reasoning_tokens_known_requests``.
        ``reasoning_tokens`` is summed over the rows that report it and is
        ``None`` when none does; ``reasoning_tokens_known_requests`` counts
        those rows. An implementation may answer from a cache a few seconds
        old.
        """

    @abstractmethod
    async def get_user_activity(self, user_id: str, days: int) -> dict[str, Any]:
        """Return a user's usage day by day over the last *days* UTC days, and a breakdown.

        Used by the user dashboard ``/user/usage/activity`` endpoint. Returns
        ``days``, one entry per UTC day of the period, today the last and quiet
        days included, each with ``day`` and the figures of a window of
        :meth:`get_user_usage_detail` plus ``cost_amount``; ``previous``, the
        same figures summed over the as many days before the period; and
        ``breakdown``, how the period's newest requests ended, how fast they
        were, and which models and API keys (``key_id``) they used. Either of
        the last two is ``None`` when it could not be read in time (see
        :mod:`serving.storage.user_activity`). An implementation may answer
        from a cache a minute old.
        """

    @abstractmethod
    async def get_user_active_hours(
        self, user_id: str, days: int, timezone: str = "UTC"
    ) -> dict[str, Any]:
        """Return a user's requests of the last *days* days by weekday and hour of the day.

        Used by the user dashboard ``/user/usage/active-hours`` and by Admin →
        Users ``/admin/users/{user_id}/active-hours``. The hours are those of
        *timezone*, an IANA name. Returns ``days``, ``timezone`` (the zone the
        hours were counted in), ``start``, ``end``, ``requests``,
        ``active_hours``, ``active_days`` and ``cells``, one per weekday and
        hour with requests; the figures are ``None`` when they could not be read
        in time (see :mod:`serving.storage.user_active_hours`). An
        implementation may answer from a cache a minute old.
        """

    @abstractmethod
    async def get_agent_grant_usage(
        self,
        *,
        agent_job_id: str,
        grant_id: str,
        since: datetime,
        until: datetime,
    ) -> dict[str, Any]:
        """Sum one grant's rows whose request started in ``[since, until)``.

        Rows are located by the indexed ``agent_job_id`` column and then
        matched on the exact grant recorded in ``metadata``, so two grants
        minted for one external job never read each other's spend. Each
        metric is summed over the rows that reported it; the rows that did
        not are counted separately rather than folded in as zero.

        Returns ``{"calls", "rows", "estimated_calls", "metrics": {name:
        {"value", "known_rows", "unknown_rows"}}}`` for the metrics
        ``tokens_in``, ``tokens_out``, ``cache_read``, ``cache_write``,
        ``reasoning`` and ``spent_usd``.
        """

    @abstractmethod
    async def list_agent_grant_requests(
        self,
        *,
        agent_job_id: str,
        grant_id: str,
        since: datetime,
        until: datetime,
        limit: int,
        after: tuple[datetime, str] | None = None,
        response_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Page through the same rows, ordered by start time then request id.

        ``after`` is the ``(request_started_at, request_id)`` of the last row
        already returned; rows sorting at or before it are skipped.
        ``response_id`` optionally matches the exact delivered response identity,
        within the same grant and window. It does not filter the window totals.
        """

    @abstractmethod
    async def get_user_detail_usage(
        self,
        user_id: str,
        *,
        include_activity_stats: bool = False,
    ) -> dict[str, Any]:
        """Return usage detail for admin user-detail view.

        Returns dict with keys: ``usage_today_usd``, ``usage_today_requests``,
        ``usage_month_usd``, ``usage_month_requests``, ``models_used``,
        ``models_used_capped``, ``last_request_at``, ``avg_turns``,
        ``avg_user_turns``, ``ask_question_fraction``. ``models_used`` names the
        models of the user's newest requests of the last 30 days, at most a
        bounded number of them; ``models_used_capped`` is true when the user made
        more requests than that in the 30 days. The two averages are the all-time mean
        message / user-message count across the user's chat-style requests
        (``None`` when they have none); ``ask_question_fraction`` is the share
        of the user's early-conversation requests (first few turns) whose
        ``tools`` offer an ask-the-user tool (``None`` when they have none).

        These three are computed only when ``include_activity_stats`` is set;
        otherwise those keys are ``None`` (the admin UI loads them on demand
        behind a button). The turn averages need full-history scans;
        ``ask_question_fraction`` scans only the early-conversation rows.
        """

    @abstractmethod
    async def get_bulk_user_turn_averages(
        self, user_ids: list[str]
    ) -> dict[str, dict[str, float | None]]:
        """Return per-user all-time average turn counts for a batch of users.

        Maps ``user_id`` → ``{"avg_turns", "avg_user_turns"}`` (each float or
        None). Users with no chat-style requests are omitted. Used by the admin
        list endpoint to avoid N+1 queries.
        """

    @abstractmethod
    async def get_bulk_user_ask_question_fractions(
        self, user_ids: list[str]
    ) -> dict[str, dict[str, float | int | None]]:
        """Return per-user share of early-conversation requests offering an ask tool.

        Maps ``user_id`` → ``{"ask_question_fraction", "n_requests",
        "n_ask_requests"}`` over each user's early-conversation ``api_logs`` rows
        (first few turns). Users with no early-conversation requests are omitted.
        Used by the admin list endpoint to avoid N+1 queries.
        """

    @abstractmethod
    async def get_user_activity_features(
        self, user_ids: list[str], *, days: int = 30
    ) -> list[dict[str, Any]]:
        """Return aggregate activity features, omitting users with no traffic."""

    @abstractmethod
    async def scan_duplicate_accounts(
        self, *, scan_factory: Callable[..., AccountScan], days: int, min_score: int, limit: int
    ) -> dict[str, Any]:
        """Gather account activity and return the registered scan's read-only report."""

    @abstractmethod
    async def get_key_detail_usage(
        self,
        user_id: str,
    ) -> dict[str, Any]:
        """Return usage detail for admin key-detail view.

        Returns dict with keys: ``today`` (cost_usd, requests),
        ``this_month`` (cost_usd, requests), ``models_used``,
        ``models_used_capped``, ``last_request_at``, as
        :meth:`get_user_detail_usage` reads them.
        """

    # -- analytics -----------------------------------------------------------

    @abstractmethod
    async def get_routewise_bootstrap_rows(
        self,
        *,
        model_ids: list[str],
        since: datetime,
        limit: int | None = None,
        include_metadata: bool = True,
    ) -> list[Row]:
        """Fetch recent request rows for RouteWise startup bootstrap.

        Rows must be returned in ascending timestamp order so RouteWise's
        in-memory rolling windows can replay them oldest-to-newest.  When
        ``limit`` is provided, implementations should return the most recent
        ``limit`` rows from the window, still ordered ascending for replay.

        ``include_metadata`` drives the per-row metadata JSON that only the
        latency replay reads (``endpoint_id``, ``failed_attempts`` and
        RouteWise's own ``attempt_ttft_ms``).  The
        envelope replay needs token counts alone, so it passes ``False`` and
        implementations may leave those fields unset rather than fetching and
        decoding a JSON document per row.
        """

    # -- admin: bulk delete --------------------------------------------------

    @abstractmethod
    async def delete_recent_error_requests(
        self,
        *,
        hours: int = 1,
        on_deleted: Callable[[Any, list[datetime]], Awaitable[None]] | None = None,
        batch: bool | None = None,
    ) -> int:
        """Hard-delete error requests logged within the last *hours* hours.

        An "error" row matches the same predicate the admin Recent Requests
        ``outcome=errors`` filter uses: ``error IS NOT NULL`` OR a status code
        that is missing or outside the 2xx/3xx success range — which includes
        client disconnects (status 499) — less the upstream's "model queued"
        answers (``error`` starting ``UpstreamModelQueued:``), which are a wait,
        not an error. Returns the number of deleted rows.

        *batch* narrows it by who ran the request, as the list's ``source``
        filter does: None deletes every source's errors, False only those of
        requests the batch worker did not run (no ``batch_job_id``), True only
        the batch worker's.

        *on_deleted*, when rows were deleted, is awaited inside the delete's
        transaction with its connection and the UTC hour starts the rows were
        stamped in, for rollups of those hours to drop them. If it raises, the
        delete rolls back with it.
        """

    # -- admin: hard-delete user-owned rows ---------------------------------

    @abstractmethod
    async def hard_delete_user_data(self, user_id: str) -> dict[str, int]:
        """Permanently delete LogStore-owned rows for a user.

        Wipes ``api_logs``, ``experiment_results`` and
        ``email_broadcast_recipients`` rows referencing *user_id*.  Returns
        ``{table_name: row_count}`` (implementations that cannot return
        per-statement counts may return ``{}``).

        Must establish the erasure fence (issue #1421) **before or atomically
        with** the destructive log purge, so once this method returns there is
        a durable fact saying that log rows identifying that account may no
        longer be created. A large account's rows may take several
        transactions to delete: commit the fence first, and let a call that
        follows a failed one finish the work.

        Called by the admin hard-delete endpoint BEFORE the OperationalStore
        wipe so that a LogStore failure leaves the user row + audit untouched
        and the admin can retry. Cross-pool failure semantics are documented
        at the endpoint.
        """

    @abstractmethod
    async def account_has_erasure_fence(self, user_id: str) -> bool:
        """Return True if an erasure fence exists for *user_id*.

        Used by the admin resume endpoint to refuse reactivation of a
        hard-deleted (fenced) account. A fenced account cannot be resumed
        because its erasure fence is permanent: the hard-delete has begun to
        purge its logs, and the fence prevents new identifying rows from
        being created. Reactivating it would produce an active account
        whose logs silently disappear.
        """
