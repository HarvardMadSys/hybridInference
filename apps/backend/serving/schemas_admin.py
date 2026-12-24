"""Pydantic schemas for admin API endpoints."""

import math
from datetime import date, datetime
from decimal import Decimal
from typing import Any, ClassVar, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    SecretStr,
    StrictBool,
    StrictInt,
    field_serializer,
    field_validator,
    model_validator,
)

from serving.accounting import get_accounting_policy
from serving.accounting_api import (
    Currency,
    MoneyInput,
    MoneyResponse,
    NativeOnlyFields,
    accounting_currency,
    native_amount,
)
from serving.adapters.reasoning_effort import stored_effort_map, validate_effort_map
from serving.config.lab_machines import (
    MAX_LABEL_LENGTH as MAX_LAB_MACHINE_LABEL_LENGTH,
    MAX_STATUS_URL_LENGTH as MAX_LAB_MACHINE_STATUS_URL_LENGTH,
    validate_label as validate_lab_machine_label,
    validate_status_url as validate_lab_machine_status_url,
)
from serving.config.settings import ROUTE_TYPE_ORDER
from serving.schemas import CONTENT_BLOCK_MODALITY
from serving.schemas_auth import (
    MAX_CONCURRENT_REQUESTS_MAX,
    SsoIdentity,
    check_display_name,
    normalize_login_name,
)
from serving.schemas_organization import AccountOrganization
from serving.storage.base import KEY_APPLICATION_METADATA_FIELDS
from serving.user_tags import (
    MAX_WINDOW_HOURS as USER_TAG_MAX_WINDOW_HOURS,
    TAG_NAME_PATTERN as USER_TAG_NAME_PATTERN,
)


def _without_key_application(metadata: dict[str, Any] | None) -> dict[str, Any] | None:
    """Refuse key metadata that names the application that created a key.

    API key authorization writes those fields
    (``KEY_APPLICATION_METADATA_FIELDS``) into the keys an application creates,
    and a model reserved for the application is served to those keys alone. An
    administrator's metadata may hold anything else.
    """
    named = sorted(set(metadata or ()) & set(KEY_APPLICATION_METADATA_FIELDS))
    if named:
        raise ValueError(
            f"metadata may not set {', '.join(named)}: API key authorization sets "
            "them on the keys an application creates"
        )
    return metadata


class CreateAPIKeyRequest(MoneyInput):  # type: ignore[no-any-unimported]
    """Request payload for creating a new API key."""

    user_id: str = Field(..., min_length=1, max_length=255, description="Unique user identifier")
    user_name: str | None = Field(None, max_length=255, description="Display name for the user")
    quota_daily_cost_usd: Decimal = Field(
        Decimal("1000.00"),
        ge=0,
        description="Daily cost quota in USD",
    )
    quota_monthly_cost_usd: Decimal | None = Field(
        None,
        ge=0,
        description="Monthly cost quota in USD (optional)",
    )
    expires_at: datetime | None = Field(
        None,
        description="Expiration timestamp (optional)",
    )
    notes: str | None = Field(None, description="Admin notes")
    metadata: dict[str, Any] | None = Field(None, description="Custom metadata")
    password: str | None = Field(
        None,
        description="The signed-in administrator's password: needed for a key for any account "
        "other than the caller's own",
    )

    _metadata = field_validator("metadata")(_without_key_application)
    project_id: str | None = Field(
        None, description="Project to bind the key to; the user's Default when omitted"
    )

    @field_validator("user_id")
    @classmethod
    def validate_user_id(cls, v: str) -> str:
        """Ensure user_id contains only safe characters."""
        if not v.replace("_", "").replace("-", "").replace(".", "").isalnum():
            raise ValueError("user_id must contain only alphanumeric, dash, underscore, or dot")
        return v

    quota_daily_cost: Decimal | None = Field(default=None, ge=0, exclude=True)
    quota_monthly_cost: Decimal | None = Field(default=None, ge=0, exclude=True)


class CreateServiceAccountRequest(MoneyInput):  # type: ignore[no-any-unimported]
    """Request payload for creating a service account (admin only).

    A service account is a user row with no email and an unknowable
    password, used only through the API key this creation issues.
    """

    name: str = Field(
        ..., min_length=1, max_length=255, description="Display name, e.g. 'Nightly eval bot'"
    )
    login_name: str | None = Field(
        None,
        max_length=64,
        description="Unique login name (3-32 letters, digits, '.', '_' or '-', starting "
        "with a letter or digit; stored lowercased); derived from the name when omitted",
    )
    role: Literal["free", "pro", "internal"] = Field(
        "free", description="Account role; service accounts never hold the admin role"
    )
    quota_daily_cost_usd: Decimal = Field(
        Decimal("1000.00"), ge=0, description="Daily cost quota in USD"
    )
    quota_monthly_cost_usd: Decimal | None = Field(
        None, ge=0, description="Monthly cost quota in USD (optional)"
    )
    expires_at: datetime | None = Field(None, description="API key expiration timestamp (optional)")
    notes: str | None = Field(None, description="Admin notes stored on the issued key")
    password: str | None = Field(
        None,
        description="The signed-in administrator's password: creating an account "
        "with a live credential always needs it (403 for the admin token)",
    )

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        """Refuse what no display name may hold (``check_display_name``).

        The route trims the ends, so only the characters between them count.
        """
        check_display_name(value.strip())
        return value

    @field_validator("login_name")
    @classmethod
    def _check_login_name(cls, value: str | None) -> str | None:
        """The same rule as every other login name; blank means "derive it"."""
        if value is None or not value.strip():
            return None
        return normalize_login_name(value)


class CreateServiceAccountResponse(MoneyResponse):  # type: ignore[no-any-unimported]
    """Response payload for successful service-account creation."""

    user_id: str
    login_name: str
    name: str
    role: str
    api_key: str = Field(..., description="Plaintext API key (shown only once)")
    key_prefix: str = Field(..., description="First 12 characters for identification")
    warning: str = Field(
        default="⚠️ Save this API key now. It cannot be retrieved later.",
        description="Security warning",
    )


class RotateServiceAccountKeyRequest(BaseModel):  # type: ignore[no-any-unimported]
    """Request payload for rotating a service account's API key (admin only)."""

    key_prefix: str | None = Field(
        None,
        max_length=64,
        description="Prefix of the active key to rotate; omitted means the account's only "
        "active key (409 when it holds several)",
    )
    password: str | None = Field(
        None,
        description="The signed-in administrator's password: issuing a new credential "
        "always needs it (403 for the admin token)",
    )


class RotateServiceAccountKeyResponse(BaseModel):  # type: ignore[no-any-unimported]
    """Response payload for a rotated service-account key."""

    user_id: str
    api_key: str = Field(..., description="New plaintext API key (shown only once)")
    key_prefix: str = Field(..., description="First 12 characters of the new key")
    old_key_prefix: str = Field(..., description="Prefix of the secret that stopped working")
    warning: str = Field(
        default="⚠️ Save this API key now. It cannot be retrieved later.",
        description="Security warning",
    )


class CreateAPIKeyResponse(MoneyResponse):  # type: ignore[no-any-unimported]
    """Response payload for successful API key creation."""

    api_key: str = Field(..., description="Plaintext API key (shown only once)")
    user_id: str
    key_prefix: str = Field(..., description="First 12 characters for identification")
    quota_daily_cost_usd: Decimal
    quota_monthly_cost_usd: Decimal | None
    expires_at: datetime | None
    created_at: datetime
    project_id: str | None = None
    project_name: str | None = None
    warning: str = Field(
        default="⚠️ Save this API key now. It cannot be retrieved later.",
        description="Security warning",
    )

    quota_daily_cost: Decimal | None = None
    quota_monthly_cost: Decimal | None = None


class APIKeyListItem(MoneyResponse):  # type: ignore[no-any-unimported]
    """Single API key item in list view."""

    user_id: str
    user_name: str | None
    key_prefix: str
    status: str
    quota_daily_cost_usd: Decimal
    quota_monthly_cost_usd: Decimal | None
    created_at: datetime
    last_used_at: datetime | None
    expires_at: datetime | None
    usage_today_usd: Decimal = Field(default=Decimal("0"), description="Cost spent today")
    usage_month_usd: Decimal = Field(default=Decimal("0"), description="Cost spent this month")
    notes: str | None
    project_id: str | None = None
    project_name: str | None = None

    quota_daily_cost: Decimal | None = None
    quota_monthly_cost: Decimal | None = None
    usage_today: Decimal | None = None
    usage_month: Decimal | None = None


class ListAPIKeysResponse(BaseModel):  # type: ignore[no-any-unimported]
    """Response payload for listing API keys."""

    total: int
    keys: list[APIKeyListItem]


class APIKeyDetailUsage(MoneyResponse):  # type: ignore[no-any-unimported]
    """Detailed usage statistics for a user."""

    today: dict[str, Any] = Field(
        default_factory=dict,
        description="Today's usage: cost_usd, requests, quota_remaining_usd",
    )
    this_month: dict[str, Any] = Field(
        default_factory=dict,
        description="This month's usage: cost_usd, requests, quota_remaining_usd",
    )
    models_used: list[str] = Field(
        default_factory=list,
        description="The models of the user's newest requests of the last 30 days",
    )
    models_used_capped: bool = Field(
        False,
        description=(
            "The user made more requests in the 30 days than models_used reads: "
            "it names the models of the newest of them only"
        ),
    )
    last_request_at: datetime | None = Field(None, description="Timestamp of last request")


class APIKeyDetailResponse(MoneyResponse):  # type: ignore[no-any-unimported]
    """Response payload for detailed API key view."""

    user_id: str
    user_name: str | None
    key_prefix: str
    status: str
    quota_daily_cost_usd: Decimal
    quota_monthly_cost_usd: Decimal | None
    created_at: datetime
    last_used_at: datetime | None
    expires_at: datetime | None
    notes: str | None
    metadata: dict[str, Any] | None
    usage: APIKeyDetailUsage

    quota_daily_cost: Decimal | None = None
    quota_monthly_cost: Decimal | None = None


class UpdateAPIKeyRequest(MoneyInput):  # type: ignore[no-any-unimported]
    """Request payload for updating an API key."""

    user_name: str | None = Field(None, max_length=255)
    status: str | None = Field(None, pattern="^(active|suspended|revoked)$")
    quota_daily_cost_usd: Decimal | None = Field(None, ge=0)
    quota_monthly_cost_usd: Decimal | None = Field(None, ge=0)
    expires_at: datetime | None = None
    notes: str | None = None
    metadata: dict[str, Any] | None = None

    quota_daily_cost: Decimal | None = Field(default=None, ge=0, exclude=True)
    quota_monthly_cost: Decimal | None = Field(default=None, ge=0, exclude=True)

    _metadata = field_validator("metadata")(_without_key_application)


class UpdateAPIKeyResponse(MoneyResponse):  # type: ignore[no-any-unimported]
    """Response payload for successful update."""

    user_id: str
    updated_fields: list[str]
    new_values: dict[str, Any]


class RevokeAPIKeyResponse(BaseModel):  # type: ignore[no-any-unimported]
    """Response payload for successful revocation."""

    user_id: str
    action: str  # "revoked" or "deleted"
    message: str


# ========================================
# User Registration Management Schemas
# ========================================


class UserListItem(MoneyResponse):
    """Single user item in admin user list.

    Includes API key status and usage data via LEFT JOIN. ``email`` is None
    for the account created by first-run setup, which has a ``login_name``.
    """

    id: str
    email: str | None
    login_name: str | None = None
    phone: str | None = None
    user_name: str | None
    role: str = "free"
    status: str
    email_verified: bool
    phone_verified: bool = False
    approval_note: str | None = None
    reviewed_at: datetime | None = None
    reviewed_by: str | None = None
    # Free-text use case submitted at signup; helps admins review pending users.
    signup_reason: str | None = None
    # Admin-created API-key-only account (no email, no browser sign-in).
    is_service_account: bool = False
    # Free-text admin-only annotation about the user (any status).
    admin_note: str | None = None
    created_at: datetime
    last_login_at: datetime | None = None
    # API key info (populated via LEFT JOIN)
    has_key: bool = False
    key_prefix: str | None = None
    key_status: str | None = None
    #: The organization the account is a member of, its role there and the status of
    #: the organization, if any.
    organization: AccountOrganization | None = None
    usage_today_usd: Decimal = Field(default=Decimal("0"))
    usage_month_usd: Decimal = Field(default=Decimal("0"))
    usage_alltime_usd: Decimal = Field(default=Decimal("0"))
    # All-time request count and token total (back the requests/tokens sorts).
    usage_alltime_requests: int | None = 0
    usage_alltime_tokens: int | None = 0
    # All-time input, output and prompt-cache read token sums; None when the
    # list is asked for without its usage totals.
    usage_alltime_prompt_tokens: int | None = None
    usage_alltime_completion_tokens: int | None = None
    usage_alltime_cache_read_tokens: int | None = None
    # The user tags that apply to the account (serving.user_tags), by name.
    tags: list[str] = Field(default_factory=list)

    usage_today: Decimal | None = None
    usage_month: Decimal | None = None
    usage_alltime: Decimal | None = None


class StatusCounts(BaseModel):
    """Per-status user counts (always unfiltered)."""

    all: int = 0
    pending_approval: int = 0
    active: int = 0
    suspended: int = 0
    rejected: int = 0
    deleted: int = 0


class RoleCounts(BaseModel):
    """How many accounts are in each tier (always unfiltered)."""

    free: int = 0
    pro: int = 0
    internal: int = 0
    admin: int = 0


class ListUsersResponse(BaseModel):
    """Response payload for listing users."""

    total: int
    users: list[UserListItem]
    status_counts: StatusCounts = Field(default_factory=StatusCounts)
    role_counts: RoleCounts = Field(default_factory=RoleCounts)
    # Not a tier: each service account also holds one of the tiers above.
    service_account_count: int = 0


# ========================================
# User Cost History & Summary Schemas
# ========================================


class UserCostHistoryPoint(MoneyResponse):
    """One day of per-user cost data."""

    day: str  # "YYYY-MM-DD" UTC
    cost_usd: Decimal = Field(default=Decimal("0"))
    requests: int = 0

    cost: Decimal | None = None


class UserCostHistoryResponse(BaseModel):
    """Daily cost history for a single user."""

    user_id: str
    days: int
    points: list[UserCostHistoryPoint]


class BulkUserCostHistoryResponse(BaseModel):
    """Daily cost history for many users (one round-trip per page)."""

    days: int
    histories: dict[str, list[UserCostHistoryPoint]]  # keyed by user_id


class UserUsageTotals(BaseModel):
    """All logged requests and tokens, including free requests.

    ``cache_read_tokens`` is the part of ``prompt_tokens`` read from a prompt
    cache, so their ratio approximates the user's cache hit ratio. A request
    whose upstream reports no cache count adds no reads, so it can read low.
    The three token sums are None while the rollup is storing too many days
    again to read them (``serving.storage.user_usage_rollup.fetch_token_sums``).
    """

    requests: int = 0
    tokens: int = 0
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cache_read_tokens: int | None = None


class BulkUserUsageTotalsResponse(BaseModel):
    """Lifetime metrics fetched independently of the user-management list."""

    totals: dict[str, UserUsageTotals]


class UserTurnAverages(BaseModel):
    """Mean conversation depth across a user's chat requests (all-time).

    ``avg_turns`` is the average message count per chat request and
    ``avg_user_turns`` the average user-message count. Both are ``None`` when
    the user has no chat-style requests logged.
    """

    avg_turns: float | None = None
    avg_user_turns: float | None = None


class BulkUserTurnAveragesResponse(BaseModel):
    """Per-user average turn counts for many users (one round-trip per page)."""

    averages: dict[str, UserTurnAverages]  # keyed by user_id


class UserAskQuestionFraction(BaseModel):
    """Share of a user's early-conversation requests that offer an ask-the-user tool.

    ``ask_question_fraction`` is ``n_ask_requests / n_requests`` — the fraction
    of the user's early-conversation requests (first few turns) whose available
    ``tools`` include a clarifying ask-the-user tool. ``None`` when the user has
    no early-conversation requests.
    """

    ask_question_fraction: float | None = None
    n_requests: int = 0
    n_ask_requests: int = 0


class BulkUserAskQuestionFractionsResponse(BaseModel):
    """Per-user ask-question fractions for many users (one round-trip per page)."""

    fractions: dict[str, UserAskQuestionFraction]  # keyed by user_id


class AutomationSignal(BaseModel):
    """One signal's contribution to a user's automation score.

    ``sub`` is the signal's automation sub-score in ``[0, 1]`` (``None`` when the
    signal lacked enough data and was dropped); ``weight`` is its default weight;
    ``available`` is whether it contributed to the blended score.
    """

    sub: float | None = None
    weight: float
    available: bool


class UserAutomationScore(BaseModel):
    """Per-user human-vs-script automation score with its signal breakdown.

    ``score`` in ``[0, 1]``: HIGH means script/batch/cron-driven, LOW means an
    interactive human (incl. human-driven coding agents). ``confidence`` reflects
    how much data backed the verdict; ``insufficient_data`` flags low-volume
    users whose score is shrunk toward the neutral 0.5 prior. ``detail`` exposes
    the raw metrics behind the sub-scores so a verdict is auditable.
    """

    user_id: str
    days: int
    score: float
    confidence: float
    band: str
    insufficient_data: bool
    n_req: int
    agent_share: float
    signals: dict[str, AutomationSignal]
    detail: dict[str, float | None]


class BulkUserAutomationScoresResponse(BaseModel):
    """Per-user automation scores for many users (one round-trip per page)."""

    days: int
    scores: dict[str, UserAutomationScore]  # keyed by user_id


class DuplicateAccountEvidence(BaseModel):
    """One kind of evidence that two accounts may belong to one person.

    ``kind`` is one of :data:`serving.analytics.duplicate_accounts.SIGNAL_WEIGHTS`,
    counted once per pair at ``weight``. ``addresses`` are the IPv4 addresses
    or IPv6 /64s it was seen on, for the kinds drawn on an address (empty for
    the others); ``detail`` says what it shows, in one sentence.
    """

    kind: str
    weight: int
    addresses: list[str] = Field(default_factory=list)
    detail: str


class DuplicateAccountLink(BaseModel):
    """The evidence between one pair of accounts, and its total weight."""

    user_ids: list[str]
    weight: int
    evidence: list[DuplicateAccountEvidence]


class DuplicateAccountMember(BaseModel):
    """An account in a duplicate-account group, with its requests in the window."""

    user_id: str
    email: str | None = None
    login_name: str | None = None
    phone: str | None = None
    user_name: str | None = None
    role: str = "free"
    status: str = "active"
    created_at: datetime | None = None
    requests: int = 0


class DuplicateAccountGroup(BaseModel):
    """Accounts that may belong to one person, with every link between them.

    ``score`` is the sum of the weights of every linked pair in the group,
    including pairs too weak to have merged on their own; ``signals`` the kinds
    of evidence found, strongest first; ``address_only`` whether all of it is
    shared addresses, with no timing, identity or behaviour (as often a
    household or an office as one person);
    ``members`` oldest account first, and ``links`` heaviest first.
    """

    score: int
    user_ids: list[str]
    signals: list[str]
    address_only: bool = False
    members: list[DuplicateAccountMember]
    links: list[DuplicateAccountLink]


class OversizedAccountComponent(BaseModel):
    """Accounts linked into a component too large to be one person's.

    Shared infrastructure that slipped the per-address limits; listed so the
    limit is visible rather than silent.
    """

    user_ids: list[str]


class DuplicateAccountScanResponse(BaseModel):
    """The result of a duplicate-account scan over the last ``days`` days.

    ``accounts_scanned`` counts the accounts active in the window (operator,
    internal and service accounts aside). ``shared_addresses`` and
    ``shared_browsers`` count the addresses and browsers set aside as shared by
    too many accounts. ``total_groups`` is how many groups scored at least the
    requested minimum; ``groups`` lists the first ``limit`` of them, highest
    score first.
    """

    days: int
    since: datetime
    accounts_scanned: int
    shared_addresses: int
    shared_browsers: int
    total_groups: int
    groups: list[DuplicateAccountGroup]
    oversized: list[OversizedAccountComponent]


class SummaryUserItem(MoneyResponse):
    """User entry inside a summary card (sub-set of UserListItem)."""

    id: str
    email: str | None
    login_name: str | None = None
    phone: str | None = None
    user_name: str | None = None
    role: str = "free"
    today_cost_usd: Decimal = Field(default=Decimal("0"))
    avg_prior_7d_usd: Decimal = Field(default=Decimal("0"))
    quota_daily_usd: float | None = None
    multiplier: float | None = None  # today / avg, anomaly card only

    today_cost: Decimal | None = None
    avg_prior_7d: Decimal | None = None
    quota_daily: float | None = None


class SummaryCard(BaseModel):
    """A single summary-card payload: count + top examples."""

    count: int
    top: list[SummaryUserItem]


class UsersSummaryResponse(BaseModel):
    """Aggregated counts and exemplar users for the 4 dashboard cards."""

    pending: SummaryCard
    top_spenders_today: SummaryCard
    anomalies: SummaryCard
    near_quota: SummaryCard


class ApproveUserRequest(BaseModel):
    """Request payload for approving a user registration."""

    note: str | None = Field(None, max_length=500, description="Optional approval note")
    password: str | None = Field(
        None,
        max_length=1024,
        description="The signed-in administrator's password, when the account is approved with "
        "a role above free (an address in ADMIN_EMAILS is approved as an administrator): sent "
        "empty, a recent authenticator code or a fresh single sign-on confirms instead (403 "
        "for the admin token)",
    )


class ApproveUserResponse(BaseModel):
    """Response payload for successful user approval."""

    user_id: str
    email: str | None
    phone: str | None = None
    status: str
    message: str


#: Most users one batch approval takes: the Users tab's largest page.
BATCH_APPROVE_MAX_USERS = 500


class BatchApproveUsersRequest(BaseModel):
    """Request payload for approving several pending registrations at once."""

    user_ids: list[str] = Field(
        ...,
        min_length=1,
        max_length=BATCH_APPROVE_MAX_USERS,
        description="Users to approve, in the order to report them; duplicates are ignored",
    )
    note: str | None = Field(None, max_length=500, description="Optional approval note")

    @field_validator("user_ids")
    @classmethod
    def _distinct_and_not_blank(cls, user_ids: list[str]) -> list[str]:
        cleaned = [user_id.strip() for user_id in user_ids]
        if not all(cleaned):
            raise ValueError("user_ids must not contain blank IDs")
        return list(dict.fromkeys(cleaned))


class BatchApprovedUser(BaseModel):
    """One account a batch approval activated."""

    user_id: str
    email: str | None
    phone: str | None = None


class BatchApproveSkippedUser(BaseModel):
    """One requested account a batch approval left unchanged, and why.

    ``needs_confirmation``: approving the account gives it a role above
    ``free`` (its own, or ``admin`` for an address in ``ADMIN_EMAILS``), which
    a batch never does; approving it on its own asks the administrator to
    confirm.
    """

    user_id: str
    reason: Literal["not_found", "not_pending", "needs_confirmation"]
    status: str | None = Field(
        None, description="The account's status now; null when there is no such account"
    )


class BatchApproveUsersResponse(BaseModel):
    """What a batch approval did with each requested user, in request order."""

    approved: list[BatchApprovedUser]
    skipped: list[BatchApproveSkippedUser]
    message: str


class RejectUserRequest(BaseModel):
    """Request payload for rejecting a user registration."""

    reason: str = Field(
        ..., min_length=1, max_length=500, description="Reason for rejection (sent to user)"
    )
    password: str | None = Field(
        None,
        max_length=1024,
        description="The signed-in administrator's password, when the account rejected is an "
        "administrator: sent empty, a recent authenticator code or a fresh single sign-on "
        "confirms instead (403 for the admin token)",
    )


class RejectUserResponse(BaseModel):
    """Response payload for successful user rejection."""

    user_id: str
    email: str | None
    phone: str | None = None
    status: str
    message: str


class UserTagMembership(BaseModel):
    """One of an account's user-tag memberships, for its detail view."""

    tag: str
    source: Literal["manual", "auto", "dismissed"]
    assigned_at: datetime
    assigned_by: str | None = None
    system: bool = False


class UserTagLimits(BaseModel):
    """The limits the account's applied user tags hold it to, combined (strictest wins).

    Amounts are in ``currency``; null where no tag sets the limit.
    """

    quota_daily_cost: Decimal | None = None
    quota_monthly_cost: Decimal | None = None
    max_concurrent_requests: int | None = None
    allowed_models: list[str] | None = None
    currency: str = "USD"


class UserDetailResponse(MoneyResponse):
    """Detailed user info including usage analytics.

    ``email`` is None for the account created by first-run setup, which has a
    ``login_name``.
    """

    id: str
    email: str | None
    login_name: str | None = None
    phone: str | None = None
    user_name: str | None
    role: str = "free"
    status: str
    email_verified: bool
    phone_verified: bool = False
    created_at: datetime
    last_login_at: datetime | None = None
    two_factor_enabled: bool = Field(
        False, description="The account has an authenticator app (see /auth/two-factor)"
    )
    # Key info
    has_key: bool = False
    key_prefix: str | None = None
    quota_daily_usd: float | None = None
    quota_monthly_usd: float | None = None
    # Usage
    usage_today_usd: float = 0.0
    usage_today_requests: int = 0
    usage_month_usd: float = 0.0
    usage_month_requests: int = 0
    # The models of the account's newest requests of the last 30 days, at most
    # a bounded number of them; ``models_used_capped`` says it made more.
    models_used: list[str] = Field(default_factory=list)
    models_used_capped: bool = False
    disabled_models: list[str] = Field(default_factory=list)
    last_request_at: datetime | None = None
    max_concurrent_requests: int | None = None
    # Free-text admin-only annotation about the user (any status).
    admin_note: str | None = None
    # Admin-authored message shown to the user on login while suspended.
    suspension_message: str | None = None
    # The single sign-on identities linked to the account.
    sso_identities: list[SsoIdentity] = Field(default_factory=list)
    #: The organization the account is a member of, its role there and the status of
    #: the organization, if any.
    organization: AccountOrganization | None = None
    # The account's user-tag memberships (dismissed ones included) and the
    # limits the applied ones set.
    tag_memberships: list[UserTagMembership] = Field(default_factory=list)
    tag_limits: UserTagLimits = Field(default_factory=UserTagLimits)
    # Mean conversation depth across this user's chat requests (all-time).
    # ``avg_turns`` is the average message count, ``avg_user_turns`` the average
    # user-message count; both None when the user has no chat-style requests.
    # These three activity stats require full-history log scans, so they are
    # computed only when the request opts in via ``include_activity_stats``;
    # otherwise they are None (the admin UI loads them on demand behind a button).
    avg_turns: float | None = None
    avg_user_turns: float | None = None
    # Share of this user's early-conversation requests (first few turns) whose
    # available ``tools`` offer an ask-the-user clarifying tool; None when the
    # user has none (or when activity stats were not requested — see
    # ``avg_turns`` above).
    ask_question_fraction: float | None = None

    quota_daily: float | None = None
    quota_monthly: float | None = None
    usage_today: float | None = None
    usage_month: float | None = None


class ResetUserTwoFactorRequest(BaseModel):
    """Remove another account's authenticator."""

    password: str | None = Field(
        None,
        max_length=1024,
        description="The signed-in administrator's password, when their own account has "
        "no authenticator to confirm with",
    )


class ResetUserTwoFactorResponse(BaseModel):
    """What removing the authenticator did."""

    user_id: str
    removed: bool = Field(description="False when the account had none")


class RemoveUserPhoneRequest(BaseModel):
    """Remove another account's phone number."""

    password: str | None = Field(
        None,
        max_length=1024,
        description="The signed-in administrator's password, when their own account has "
        "no authenticator to confirm with",
    )


class RemoveUserPhoneResponse(BaseModel):
    """What removing the phone number did."""

    user_id: str
    message: str


class UpdateUserRequest(MoneyInput):
    """Request payload for updating user/key settings."""

    role: str | None = Field(
        None,
        pattern="^(free|pro|internal|admin)$",
        description="One of: free, pro, internal, admin",
    )
    status: str | None = Field(None, pattern="^(active|suspended)$")
    quota_daily_cost_usd: Decimal | None = Field(None, ge=0)
    quota_monthly_cost_usd: Decimal | None = Field(None, ge=0)
    disabled_models: list[str] | None = None
    max_concurrent_requests: int | None = Field(None, ge=1, le=MAX_CONCURRENT_REQUESTS_MAX)
    # Free-text admin-only note. Send "" or null to clear it.
    admin_note: str | None = Field(None, max_length=2000)
    # Admin-authored message shown to the user on login while suspended.
    # Send "" or null to clear it.
    suspension_message: str | None = Field(None, max_length=2000)
    password: str | None = Field(
        None,
        description="The signed-in administrator's password: needed to raise the role, to "
        "lower the role of or suspend an administrator, and to reactivate an account with a "
        "role above free (where it may be sent empty, for a recent authenticator code or a "
        "fresh single sign-on to confirm)",
    )

    quota_daily_cost: Decimal | None = Field(default=None, ge=0, exclude=True)
    quota_monthly_cost: Decimal | None = Field(default=None, ge=0, exclude=True)


class UpdateUserResponse(MoneyResponse):
    """Response payload for successful user update."""

    user_id: str
    updated_fields: list[str]
    message: str


# ========================================
# Audit Log Schemas
# ========================================


class AuditLogEntry(BaseModel):
    """Single entry from the audit log (see ``serving.audit``).

    ``admin_ip`` and ``target_user_id`` are returned exactly as stored: on a
    legacy row ``admin_ip`` may hold an address, an email or a login name,
    and ``target_user_id`` may hold a provider or model name. The
    attribution fields are null on such a row ("not recorded"); on a row
    that has them, ``source_ip`` is the trusted client address (null when
    there was none) and ``target_user_id`` is set only for a ``user`` target.
    """

    id: int
    timestamp: datetime
    admin_ip: str
    action: str
    target_user_id: str | None = None
    details: dict[str, Any] | None = None
    success: bool = True
    actor_type: str | None = None
    actor_id: str | None = None
    source_ip: str | None = None
    target_type: str | None = None
    target_id: str | None = None
    #: The organization the row belongs to; null for a row of none.
    organization_id: str | None = None


class ListAuditLogResponse(BaseModel):
    """Response payload for listing audit log entries."""

    total: int
    entries: list[AuditLogEntry]


class ListAuditActionsResponse(BaseModel):
    """Every distinct action recorded in the audit log, sorted."""

    actions: list[str]


# ========================================
# Delete User Schemas
# ========================================


class DeleteUserRequest(BaseModel):
    """Request payload for soft-deleting a user."""

    reason: str = Field(
        ..., min_length=1, max_length=500, description="Reason for deletion (audit trail)"
    )
    password: str | None = Field(
        None,
        max_length=1024,
        description="The signed-in administrator's password, when the account deleted is an "
        "administrator: sent empty, a recent authenticator code or a fresh single sign-on "
        "confirms instead (403 for the admin token)",
    )

    @field_validator("reason")
    @classmethod
    def reason_not_blank(cls, v: str) -> str:
        """Strip whitespace and reject blank reasons."""
        v = v.strip()
        if not v:
            raise ValueError("Reason must not be blank")
        return v


class DeleteUserResponse(BaseModel):
    """Response payload for successful user deletion."""

    user_id: str
    email: str | None
    phone: str | None = None
    status: str
    message: str


class ResumeUserRequest(BaseModel):
    """Request payload for resuming a soft-deleted user."""

    reason: str | None = Field(None, max_length=500, description="Optional reason (audit trail)")
    password: str | None = Field(
        None,
        max_length=1024,
        description="The signed-in administrator's password, when the account resumed has a "
        "role above free (an address in ADMIN_EMAILS comes back as an administrator): sent "
        "empty, a recent authenticator code or a fresh single sign-on confirms instead (403 "
        "for the admin token)",
    )


class ResumeUserResponse(BaseModel):
    """Response payload for successful user resume."""

    user_id: str
    email: str | None
    phone: str | None = None
    status: str
    message: str


class HardDeleteUserRequest(BaseModel):
    """Request payload for permanently deleting a user.

    Requires explicit ``confirm=True``.  Defense-in-depth — the API still
    rejects requests where the value is missing or false even though the
    UI always sends ``true``.
    """

    confirm: bool = Field(..., description="Must be true to proceed")
    reason: str | None = Field(None, max_length=500, description="Optional reason (audit trail)")
    password: str | None = Field(
        None,
        max_length=1024,
        description="The signed-in administrator's password, when the account deleted is an "
        "administrator: sent empty, a recent authenticator code or a fresh single sign-on "
        "confirms instead (403 for the admin token)",
    )


class HardDeleteUserResponse(BaseModel):
    """Response payload for successful permanent deletion."""

    user_id: str
    email: str | None
    phone: str | None = None
    message: str


# ========================================
# Admin Recent Requests Schemas
# ========================================


class AdminRequestMetricsBucket(BaseModel):
    """A single request-count bucket for admin traffic charts.

    A client disconnect (status 499) is counted in ``client_disconnect_count``
    and never in ``error_count`` or ``success_count``; the two error/disconnect
    counts are disjoint by construction.

    The counts are of the requests the response's ``source`` names. The
    ``batch_*`` counts are the batch worker's requests in the bucket whatever
    ``source`` is, so a chart of the interactive counts can stack them on top.
    """

    start_time: datetime
    request_count: int
    success_count: int
    error_count: int
    # Defaulted so a client reading an older cached response still validates.
    client_disconnect_count: int = 0
    avg_latency_ms: float | None = None
    batch_request_count: int = 0
    # Of ``batch_request_count``, the failures (as ``error_count`` counts them).
    batch_error_count: int = 0


class AdminRequestMetricsWindow(BaseModel):
    """Request metrics for a fixed lookback window.

    Outcome totals are the sums of the window's buckets and split the same way —
    see :class:`AdminRequestMetricsBucket`.
    """

    key: str
    label: str
    window_minutes: int
    bucket_minutes: int
    total_requests: int
    success_requests: int
    error_requests: int
    client_disconnect_requests: int = 0
    avg_latency_ms: float | None = None
    batch_requests: int = 0
    batch_error_requests: int = 0
    buckets: list[AdminRequestMetricsBucket]


class AdminRequestMetricsResponse(BaseModel):
    """Request metrics for multiple admin dashboard lookback windows."""

    generated_at: datetime
    # Whose requests the counts count: ``all``, ``interactive`` or ``batch``.
    source: str = "all"
    windows: list[AdminRequestMetricsWindow]


class AdminHistogramBucket(BaseModel):
    """A single histogram bucket for a metric distribution."""

    lower_bound: float
    upper_bound: float | None = None
    count: int


class AdminMetricDistribution(BaseModel):
    """Distribution summary (count, percentiles, histogram) for a single metric."""

    count: int
    mean: float | None = None
    min: float | None = None
    max: float | None = None
    p50: float | None = None
    p90: float | None = None
    p95: float | None = None
    p99: float | None = None
    histogram: list[AdminHistogramBucket] = Field(default_factory=list)


class AdminPerformanceMetricsWindow(BaseModel):
    """Performance metric distributions for a single lookback window."""

    key: str
    label: str
    window_minutes: int
    prompt_tokens: AdminMetricDistribution
    completion_tokens: AdminMetricDistribution
    ttft_ms: AdminMetricDistribution
    throughput_tps: AdminMetricDistribution


class AdminPerformanceMetricsResponse(BaseModel):
    """Performance metric distributions across admin dashboard lookback windows.

    ``generated_at`` is when the server computed it, or ``None`` while the
    first computation is still running (and the list is empty). ``refreshing``
    says a computation is running now; the console polls until it is not.
    ``refresh_error`` is why the last computation failed, if it did and none
    has succeeded since: what is shown is then older than intended.
    """

    generated_at: datetime | None
    windows: list[AdminPerformanceMetricsWindow]
    refreshing: bool = False
    refresh_error: str | None = None


class AdminTtftScatterPoint(BaseModel):
    """Single point on the TTFT-vs-input-length scatter plot."""

    prompt_tokens: int
    ttft_ms: int
    #: True = measured hit; False = measured miss; null = provider did not say.
    cache_hit: bool | None
    timestamp: datetime


class AdminTtftScatterModel(BaseModel):
    """Scatter points for one (model_id, provider) pair.

    Models with fallbacks are routed across multiple upstream providers,
    each with its own TTFT profile, so we keep them as separate series.
    """

    model_id: str
    provider: str
    points: list[AdminTtftScatterPoint]


class AdminTtftScatterResponse(BaseModel):
    """TTFT vs input length scatter data, grouped by (model_id, provider).

    ``generated_at`` is when the server computed it, or ``None`` while the
    first computation is still running (and the list is empty). ``refreshing``
    says a computation is running now; the console polls until it is not.
    ``refresh_error`` is why the last computation failed, if it did and none
    has succeeded since: what is shown is then older than intended.
    """

    generated_at: datetime | None
    models: list[AdminTtftScatterModel]
    refreshing: bool = False
    refresh_error: str | None = None


class AdminRequestPerfDistribution(BaseModel):
    """Mean / median / P10 / P90 summary for one metric of a served route.

    ``count`` is how many requests the metric was defined on, which can be
    lower than the group's ``request_count``: TTFT needs a recorded first-token
    timestamp, and decode throughput additionally needs a decode window long
    enough to measure (see ``_decode_throughput_tps``).
    """

    count: int
    mean: float | None = None
    p10: float | None = None
    p50: float | None = None
    p90: float | None = None


class AdminRequestPerfGroup(BaseModel):
    """TTFT + decode-throughput summary for one served (model, endpoint) pair.

    ``model_id`` / ``endpoint_id`` are the *served* route
    (``api_logs.served_model_id`` / ``served_endpoint_id``), falling back to the
    requested model and the provider label for rows logged before those columns
    existed. Endpoints of the same model are kept apart so a local server and a
    remote API serving one model can be compared directly.

    ``request_count`` counts the successful *streamed* requests in the group —
    the rows this view is scoped to, not all traffic on the route.
    """

    model_id: str
    endpoint_id: str
    request_count: int
    ttft_ms: AdminRequestPerfDistribution
    decode_throughput_tps: AdminRequestPerfDistribution
    # The shape of the same requests, in tokens per request: what each asked the
    # route to read and write, which is what its TTFT and decode rate answer to.
    # ``prompt_tokens`` is the whole input, cached tokens included, and
    # ``cache_read_tokens`` the part of it read from cache. Input and output are
    # defined on requests whose usage was reported (a positive prompt count);
    # the cached part only where the provider also said how much it reused, so
    # an endpoint that never reports caching shows no figure instead of zeros.
    prompt_tokens: AdminRequestPerfDistribution = Field(
        default_factory=lambda: AdminRequestPerfDistribution(count=0)
    )
    cache_read_tokens: AdminRequestPerfDistribution = Field(
        default_factory=lambda: AdminRequestPerfDistribution(count=0)
    )
    completion_tokens: AdminRequestPerfDistribution = Field(
        default_factory=lambda: AdminRequestPerfDistribution(count=0)
    )


class AdminRequestPerfBreakdownResponse(BaseModel):
    """Per-(model, endpoint) TTFT and decode-throughput summary."""

    generated_at: datetime
    days: int
    # The sub-day window in hours when one was asked for; ``days`` is then 1.
    hours: int | None = None
    groups: list[AdminRequestPerfGroup]
    # True when more (model, endpoint) pairs matched than the response caps at,
    # so the UI can say the tail was dropped instead of implying full coverage.
    truncated: bool = False


class AdminRequestOffloadGroup(BaseModel):
    """Requests one model sent to its offload route (``routing.offload``).

    ``model_id`` is the served model, as in :class:`AdminRequestPerfGroup`.
    ``endpoint_id`` is the offload route the requests were sent to: the served
    endpoint of the ones it served, and the logged ``offload_endpoint_id`` of the
    ones it failed, whether a later route served them or they failed. A model
    whose offload route moved during the window has one group per route.

    ``reasons`` counts the offloaded requests by the ``offload`` value their log
    carries: ``queue_wait`` and ``engine_wait`` when an earlier attempt waited
    too long, ``last_resort`` when no other route could serve.
    ``request_count`` is their sum, and ``failed_count`` how many of them failed
    anyway (client disconnects are not counted as failures).
    ``model_request_count`` is every request the model had in the window, under
    the same filters, so the share offloaded can be read against it.
    """

    model_id: str
    endpoint_id: str
    request_count: int
    failed_count: int
    reasons: dict[str, int]
    model_request_count: int


class AdminRequestOffloadsResponse(BaseModel):
    """Offloaded requests over the window, per (model, offload route).

    ``total_offloaded`` counts every offloaded request in the window, including
    any in groups past the cap that ``truncated`` reports.
    """

    generated_at: datetime
    days: int
    total_offloaded: int
    groups: list[AdminRequestOffloadGroup]
    truncated: bool = False


class AdminRequestPerfTrendBucket(BaseModel):
    """One time bucket of a served route's TTFT / decode-throughput trend.

    Emitted for every bucket in the window, including quiet ones: a gap in
    traffic is information, and the chart needs a continuous axis. A bucket with
    no measurable sample carries ``request_count`` (possibly 0) and ``None``
    statistics rather than zeros.
    """

    start_time: datetime
    request_count: int
    ttft_ms_mean: float | None = None
    ttft_ms_p50: float | None = None
    ttft_ms_p90: float | None = None
    decode_throughput_tps_mean: float | None = None
    decode_throughput_tps_p50: float | None = None
    decode_throughput_tps_p90: float | None = None


class AdminRequestPerfTrendSeries(BaseModel):
    """One served (model, endpoint) pair's trend across the window.

    ``buckets`` is always the full, evenly spaced grid, oldest first, so two
    series can be read against the same x axis without the client aligning them.
    """

    model_id: str
    endpoint_id: str
    request_count: int
    buckets: list[AdminRequestPerfTrendBucket]


class AdminRequestPerfTrendResponse(BaseModel):
    """Per-(model, endpoint) TTFT and decode-throughput trend over time."""

    generated_at: datetime
    days: int
    # The sub-day window in hours when one was asked for; ``days`` is then 1.
    hours: int | None = None
    bucket_minutes: int
    series: list[AdminRequestPerfTrendSeries]
    # True when busier routes crowded others out of the response.
    truncated: bool = False


class AdminRecentRequestItem(MoneyResponse):
    """A single API request log entry (admin view, includes user identity)."""

    request_id: str
    user_id: str | None = None
    user_name: str | None = None
    user_email: str | None = None
    user_ip: str | None = None
    peer_ip: str | None = None
    ip_source: str | None = None
    x_forwarded_for: str | None = None
    user_agent: str | None = None
    # Inbound HTTP Referer header (metadata->>'referer'), e.g. which site/app
    # origin drove the request. None when the client sent no Referer.
    referer: str | None = None
    # Calling agent's self-declared identity, parsed from the opening "You are
    # <Name>" line of the system prompt (e.g. "Claude" from Claude Code). None
    # when no such opener is present; the dashboard then falls back to deriving
    # a client label from user_agent.
    agent: str | None = None
    session_id: str | None = None
    # Where the session id was read from ("x-session-id", "session-id",
    # "metadata.session_id", "metadata.user_id", ...). A value derived from a
    # client's composite id is a weaker claim than one declared under the
    # gateway's own header, and the dashboard says which it is.
    session_id_source: str | None = None
    request_surface: str | None = None
    model_id: str
    provider: str
    timestamp: datetime
    status_code: int | None = None
    latency_ms: int | None = None
    ttft_ms: int | None = None
    decode_throughput_tps: float | None = None
    stream: bool | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    reasoning_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    total_tokens: int | None = None
    cost_usd: float | None = None
    error: str | None = None
    routewise: dict[str, Any] | None = None
    # "embedding" for /v1/embeddings traffic; None (legacy) implies a
    # chat/completion request.
    request_type: str | None = None
    # State of the credential a caller presented on a row where the gateway
    # identified them but never authenticated them — an ``ip_blocked``
    # rejection, where the blocklist refuses the source ahead of the key check.
    # "active" means a live key was presented; "revoked" / "expired" /
    # "user_suspended" (and the other ``user_<status>`` values) mean a dead one
    # was, and the block will outlive repairing it. None on every row whose
    # caller authenticated normally, which is all of them but these.
    credential_state: str | None = None
    # The account that key belongs to, when the caller was identified without
    # being authenticated. Deliberately not ``user_id``: that column means "this
    # account made this request" to every other consumer, and a dead key proves
    # only whose key it was. None whenever ``user_id`` itself is populated.
    credential_owner_id: str | None = None
    # How the gateway ended the stream, from metadata->>'terminal_state'.
    # "client_disconnect" (the caller hung up) or "request_timeout" (the gateway
    # deadline fired) — set only by ``completions_stream._finalize_cancelled``,
    # so it is what distinguishes a real disconnect from an upstream that
    # answered 499. None on every other row, legacy 499s included.
    terminal_state: str | None = None
    # Conversation shape derived from the stored request payload's messages
    # array. None when the payload is absent (e.g. legacy rows) or not a chat
    # request. num_turns counts all messages; num_user_turns counts user-role
    # messages; num_tool_calls sums tool_calls across assistant messages.
    num_turns: int | None = None
    num_user_turns: int | None = None
    num_tool_calls: int | None = None
    # The batch whose worker ran this request (``api_logs.batch_job_id``); None
    # for every request a caller made directly.
    batch_job_id: str | None = None

    cost: float | None = None


class AdminRecentRequestsResponse(BaseModel):
    """Paginated list of recent requests across all users (admin view)."""

    requests: list[AdminRecentRequestItem]
    # Every matching row when ``total_exact``. Otherwise counting them took too
    # long, and this is the rows through this page: a lower bound.
    total: int
    total_exact: bool = True
    # Whether a row exists past this page, whatever ``total`` says.
    has_more: bool = False
    limit: int
    offset: int


class AdminRecentRequestContentResponse(BaseModel):
    """Prompt/response payload for a single api_logs row (admin on-demand fetch)."""

    prompt: str | None = None
    response: str | None = None
    reasoning_content: str | None = None


class AdminClearErrorRequestsResponse(BaseModel):
    """Result of clearing recent error requests from api_logs."""

    deleted_count: int
    hours: int
    message: str


# ── Analytics Dashboard ──────────────────────────────────────────────────────


class SparklineBucket(BaseModel):
    """One time bucket for the active-users sparkline."""

    start_time: datetime
    request_count: int


class AnalyticsUserEntry(BaseModel):
    """One row in the top-users horizontal bar chart.

    ``email`` is a display label: the email, else the login name, else the
    user id (a hard-deleted account), so in practice never None.
    """

    email: str | None
    user_id: str
    requests: int
    fraction: float  # share of user-attributed requests in the period (0.0-1.0)


class AnalyticsBreakdownEntry(BaseModel):
    """One slice in a model or provider donut chart."""

    name: str  # model_id / provider name; "others" for the collapsed remainder
    requests: int
    fraction: float  # share of total requests in the period


class AnalyticsModelUserEntry(BaseModel):
    """One user's usage of a single model in the period.

    ``email`` is a display label, as in :class:`AnalyticsUserEntry`.
    """

    email: str | None
    user_id: str
    requests: int
    tokens: int  # prompt + completion tokens attributed to this user + model
    prompt_tokens: int  # prefill tokens, cached ones included
    cache_read_tokens: int  # prefill tokens served from the prompt cache
    completion_tokens: int  # output tokens, reasoning included


class AnalyticsModelUsers(BaseModel):
    """Top users for one model, with the model's period totals.

    Totals and ranking cover signed-in-user requests only (``user_id`` is not
    NULL), so they intentionally differ from the ``by_model`` donut, which
    counts all requests including anonymous / system traffic.
    """

    model: str  # model_id
    requests: int  # total user-attributed requests for this model
    tokens: int  # total user-attributed tokens for this model
    prompt_tokens: int
    cache_read_tokens: int
    completion_tokens: int
    users: list[AnalyticsModelUserEntry]


class AdminAnalyticsResponse(BaseModel):
    """Response for GET /admin/analytics."""

    period: str = Field(..., pattern="^(hour|day|week|month)$")
    active_users: int
    # Mean conversation depth per chat request in the period. ``avg_turns`` is
    # the average message count and ``avg_user_turns`` the average user-message
    # count; both are None when the period has no chat-style requests (non-chat
    # requests such as embeddings have NULL turn columns and are excluded).
    avg_turns: float | None = None
    avg_user_turns: float | None = None
    sparkline: list[SparklineBucket]
    top_users: list[AnalyticsUserEntry]
    by_model: list[AnalyticsBreakdownEntry]
    by_provider: list[AnalyticsBreakdownEntry]
    by_model_top_users: list[AnalyticsModelUsers]
    generated_at: datetime


class GrowthPoint(BaseModel):
    """One UTC day in the growth series."""

    day: datetime  # UTC midnight opening the day
    active_users: int  # distinct signed-in users that day (DAU)
    # First request *within the requested range* fell on this day. Range-scoped,
    # so someone active before the range counts as new on their first day inside
    # it; running-summing this gives cumulative reach.
    new_users: int
    tokens: int  # prompt + completion tokens, all traffic
    requests: int
    # Today, still accumulating. Trends exclude it — a half-finished day would
    # drag the fitted slope down on its own.
    partial: bool = False


class GrowthTrend(BaseModel):
    """Fitted trend for one daily series over the range's complete days."""

    slope_per_day: float  # OLS slope, series units per day
    recent_avg: float  # mean over the recent half of the range
    previous_avg: float  # mean over the older half
    change_pct: float | None  # (recent - previous) / previous; None if previous is 0
    compare_days: int  # days per half, for labelling the comparison


class AdminGrowthResponse(BaseModel):
    """Response for GET /admin/analytics/growth."""

    days: int
    points: list[GrowthPoint]
    users_trend: GrowthTrend  # over active_users (DAU)
    tokens_trend: GrowthTrend
    generated_at: datetime


# ========================================
# Usage Insights (LLM-powered request analysis)
# ========================================


class UsageInsightsRequest(BaseModel):
    """Request body for POST /admin/usage-insights/analyze and /samples.

    The analysis provider (gateway API key + model) is configured once
    in Admin → Settings and read server-side; the request only chooses the scope
    and sample size. Optionally analyze a single user (by id or email).
    ``/samples`` returns the same draw without calling the analysis model.
    """

    user_id: str | None = Field(None, description="Limit the sample to this user id")
    user_email: str | None = Field(None, description="Limit the sample to this user's email")
    limit: int = Field(40, ge=1, le=200, description="Number of requests to randomly sample")
    max_chars: int = Field(
        800, ge=100, le=4000, description="Truncate each sampled message to this many characters"
    )


class UsageInsightsSettings(BaseModel):
    """Stored analysis-provider configuration (GET /admin/usage-insights/settings).

    The raw API key is never returned; ``api_key_hint`` is a masked tail shown for
    recognition only and ``configured`` reports whether a key is set. ``engine``
    says what runs every Usage Insights analysis: ``gateway`` (this gateway's API,
    with the key and ``model``) or ``agent`` (``agent`` with ``agent_model``,
    '' for its default, through the host's agent bridge). ``effective`` names the
    engine as results record it; ``problem`` says why it cannot run, if it cannot.
    """

    configured: bool
    api_key_hint: str | None = None
    model: str
    engine: Literal["gateway", "agent"] = "gateway"
    agent: str | None = None
    agent_model: str | None = None
    #: Whether this deployment has an agent bridge (its URL and token are set).
    agents_configured: bool = False
    effective: str = ""
    problem: str | None = None


class UsageInsightsSettingsUpdate(BaseModel):
    """Body for PUT /admin/usage-insights/settings.

    ``api_key`` semantics: ``None`` (omitted) keeps the stored key, an empty
    string clears it, any other value replaces it. ``model`` updates the analysis
    model when provided.
    """

    api_key: str | None = Field(None, description="New API key; '' clears it, omit to keep current")
    model: str | None = Field(None, min_length=1, max_length=200, description="Analysis model id")
    engine: Literal["gateway", "agent"] | None = Field(
        None, description="What runs the analyses: this gateway's API or an external agent"
    )
    agent: str | None = Field(None, max_length=32, description="Agent id; '' clears it")
    agent_model: str | None = Field(
        None, max_length=200, description="The agent's model; '' uses its default"
    )


class UsageInsightsAgent(BaseModel):
    """An agent CLI the host's agent bridge knows, and whether it can run."""

    id: str
    label: str | None = None
    installed: bool = False
    signed_in: bool = False
    version: str | None = None
    models: list[str] = Field(default_factory=list)
    default_model: str | None = None
    #: Why it cannot run, when it cannot.
    detail: str | None = None


class UsageInsightsAgents(BaseModel):
    """GET /admin/usage-insights/agents: the agents detected on the host.

    ``configured`` is false when this deployment has no agent bridge.
    """

    configured: bool
    agents: list[UsageInsightsAgent] = Field(default_factory=list)
    checked_at: str | None = None


class UsageInsightsAgentTestRequest(BaseModel):
    """Body for POST /admin/usage-insights/agents/test: the agents to test, else all."""

    agents: list[str] | None = Field(None, max_length=20)


class UsageInsightsAgentTestResult(BaseModel):
    """One agent's connectivity test: a one-word prompt through the bridge."""

    agent: str
    model: str | None = None
    ok: bool
    latency_ms: int | None = None
    reply: str | None = None
    error: str | None = None


class UsageInsightsAgentTestResponse(BaseModel):
    results: list[UsageInsightsAgentTestResult]


class UsageInsightsResponse(BaseModel):
    """Response for POST /admin/usage-insights/analyze."""

    analysis: str  # Markdown narrative produced by the model
    model: str
    sampled_requests: int
    scope: str  # "all users" or the resolved user email/id
    generated_at: datetime


class UsageInsightsSample(BaseModel):
    """One sampled request's user-turn text, as Analyze usage would see it."""

    timestamp: str | None = None
    model_id: str | None = None
    provider: str | None = None
    user_agent: str | None = None
    referer: str | None = None
    system_opener: str | None = None
    user_messages: list[str] = Field(default_factory=list)


class UsageInsightsSamplesResponse(BaseModel):
    """Response for POST /admin/usage-insights/samples."""

    samples: list[UsageInsightsSample]
    sampled_requests: int
    scope: str


class UserPortraitSettings(BaseModel):
    """The user-portrait sweep's settings (GET /admin/user-portraits/settings)."""

    enabled: bool
    #: An account is portrayed once its spend for the UTC day reaches this (USD).
    min_daily_cost: float
    #: The most accounts portrayed per day.
    max_users: int
    model_override: str | None = None
    #: What writes the portraits, as results record it: the override, else the
    #: Usage Insights model, or ``agent:model`` when an external agent does.
    effective_model: str
    #: Whether the Usage Insights engine can run (its key, or its agent, is set).
    api_key_configured: bool
    #: The Usage Insights engine: this gateway's API or an external agent.
    engine: Literal["gateway", "agent"] = "gateway"
    #: Why the engine cannot run, when it cannot.
    engine_problem: str | None = None


class UserPortraitSettingsUpdate(BaseModel):
    """Body for PUT /admin/user-portraits/settings; an omitted field is kept.

    ``model_override``: an empty string clears it (the Usage Insights model is used).
    """

    enabled: bool | None = None
    min_daily_cost: float | None = Field(None, ge=0.01, le=10_000)
    max_users: int | None = Field(None, ge=1, le=1_000)
    model_override: str | None = Field(None, max_length=200)


class UserPortraitRun(BaseModel):
    """The latest sweep of one day, as ``user_portrait_runs`` records it.

    ``users_total``: accounts over the spend line that day (within the daily
    cap); ``users_done``: those portrayed; ``users_failed``: those whose latest
    attempt failed.
    """

    day: date
    started_at: datetime | None = None
    finished_at: datetime | None = None
    users_total: int = 0
    users_done: int = 0
    users_failed: int = 0
    triggered_by: str | None = None
    error: str | None = None


class UserPortrait(BaseModel):
    """One account's portrait for one UTC day."""

    user_id: str
    email: str | None = None
    user_name: str | None = None
    day: date
    status: str  # ok | no_content | error
    stats: dict[str, Any] = Field(default_factory=dict)
    portrait: str | None = None
    summary: str | None = None
    topics: list[str] = Field(default_factory=list)
    #: The model's labels for the account itself (not user tags).
    labels: list[str] = Field(default_factory=list)
    risk: str | None = None
    concerns: str | None = None
    model: str | None = None
    sampled_requests: int = 0
    error: str | None = None
    generated_at: datetime | None = None


class UserPortraitDaySummary(BaseModel):
    """One day of an account's portraits, in brief (its detail panel's day list)."""

    day: date
    status: str  # ok | no_content | error
    risk: str | None = None
    topics: list[str] = Field(default_factory=list)
    requests: int = 0
    cost_usd: float = 0.0


class UserPortraitTopicDays(BaseModel):
    """A topic of an account's daily portraits, and on how many days it came up."""

    topic: str
    days: int


class UserPortraitModelRequests(BaseModel):
    """A model an account used on its portrayed days, and how many requests."""

    model: str
    requests: int


class UserPortraitMonthStats(BaseModel):
    """An account's numbers for the past 30 UTC days.

    ``active_days``, ``cost_usd`` and ``requests`` cover every day (from
    ``user_daily_cost``); the rest come from the days with a portrait.
    ``risk_days`` counts the portraits with content at each risk level.
    """

    active_days: int = 0
    cost_usd: float = 0.0
    requests: int = 0
    portrayed_days: int = 0
    risk_days: dict[str, int] = Field(default_factory=dict)
    topics: list[UserPortraitTopicDays] = Field(default_factory=list)
    models: list[UserPortraitModelRequests] = Field(default_factory=list)


class UserPortraitMonthSummary(BaseModel):
    """The model-written summary of an account's month, as last written."""

    period_start: date
    period_end: date
    #: The daily portraits the model read.
    days: int
    overview: str
    summary: str | None = None
    risk: str | None = None
    concerns: str | None = None
    model: str | None = None
    #: The administrator who asked for it.
    generated_by: str | None = None
    generated_at: datetime


class UserPortraitMonth(BaseModel):
    """GET/POST /admin/user-portraits/users/{user_id}/month.

    ``newer_days``: the period's portraits written after the summary, so an
    administrator can tell when it is out of date.
    """

    period_start: date
    period_end: date
    stats: UserPortraitMonthStats
    summary: UserPortraitMonthSummary | None = None
    newer_days: int = 0


class UserLabels(BaseModel):
    """One account's current labels: those of its latest portrait."""

    labels: list[str]
    day: date


class UserLabelsResponse(BaseModel):
    """GET /admin/user-portraits/labels: current labels by account id.

    An account without a portrait is left out.
    """

    labels: dict[str, UserLabels]


class UserPortraitDay(BaseModel):
    """GET /admin/user-portraits: every portrait of one day, and its run."""

    day: date
    run: UserPortraitRun | None = None
    portraits: list[UserPortrait]


class UserPortraitRunRequest(BaseModel):
    """Body for POST /admin/user-portraits/run.

    ``day`` defaults to today (UTC). The accounts over the spend line that day
    without a portrait, or whose attempts failed, are portrayed; ``force``
    writes the portrayed ones again too.
    """

    day: date | None = None
    force: bool = False


class UserPortraitRunStarted(BaseModel):
    """Response for POST /admin/user-portraits/run: the sweep runs in the background."""

    day: date
    started: bool


# ========================================
# Provider Quotas (Admin Dashboard)
# ========================================


class ProviderQuotaUsage(BaseModel):
    """A single usage measurement for a provider (e.g. monthly cost, request count)."""

    label: str = Field(..., description="Human-readable label, e.g. 'Monthly', '4-hour window'")
    used: float | None = Field(None, description="Amount consumed (None if unknown)")
    limit: float | None = Field(
        None, description="Total quota limit (None if unlimited or unknown)"
    )
    unit: str = Field(..., description="Unit string, e.g. 'USD', 'tokens', 'requests'")
    display_label: str | None = Field(None, description="Admin label, independent of quota_source")
    display_unit: str | None = Field(None, description="Admin unit for the same numeric values")
    reset_at: datetime | None = Field(None, description="When this usage window resets (UTC)")


class ProviderQuotaResult(BaseModel):
    """Result of querying a single upstream provider's quota."""

    name: str = Field(
        ...,
        description="Deployment-defined provider identifier, also used by quota_source.provider",
    )
    display_name: str = Field(..., description="Human-readable name")
    key_index: int | None = Field(
        None,
        description="1-based key index when provider has multiple keys; None for single-key providers",
    )
    key_configured: bool = Field(..., description="True if credentials are present in env")
    key_masked: str | None = Field(None, description="Masked key/cookie (None if not configured)")
    fetched_at: datetime | None = Field(None, description="When the quota was fetched (UTC)")
    ok: bool = Field(..., description="True if quota fetch succeeded")
    error: str | None = Field(
        None,
        description="Short reason code if !ok: 'auth_failed' | 'plan_api_disabled' | 'timeout' | 'not_configured' | 'probe_unavailable' | 'parse_error' | 'unexpected' | 'key_disabled'",
    )
    usages: list[ProviderQuotaUsage] = Field(default_factory=list)
    disabled: bool = Field(
        False,
        description="True if an admin has disabled this provider (excluded from routing)",
    )
    key_ref: str | None = Field(
        None,
        description=(
            "Opaque handle for this individual API key, accepted by "
            "/admin/provider-keys/by-ref/disable and /enable. None for cookie-based "
            "credentials and unconfigured providers, which have no per-key toggle."
        ),
    )
    key_disabled: bool = Field(
        False,
        description="True if an admin has disabled this individual key",
    )


class AdminProviderQuotasResponse(BaseModel):
    """Aggregated response for the admin provider-quotas endpoint."""

    generated_at: datetime
    providers: list[ProviderQuotaResult]


class RoutableProvider(BaseModel):
    """A distinct provider label present in the live routing table."""

    provider: str = Field(..., description="Provider label, e.g. 'openrouter'")
    display_name: str = Field(
        ...,
        description="Human-readable provider name; the label itself when none is configured",
    )
    model_count: int = Field(..., description="Number of models with at least one route to it")
    endpoint_count: int = Field(..., description="Number of distinct endpoints for this provider")
    disabled: bool = Field(..., description="True if an admin has disabled this provider")


class UserFilterProvider(BaseModel):
    """A provider the Users tab's provider filter can select."""

    provider: str = Field(..., description="Provider label as recorded in api_logs")
    display_name: str = Field(..., description="Human-readable name; the label when none is known")
    in_logs: bool = Field(..., description="Seen in api_logs within the filter's 30-day window")
    routable: bool = Field(..., description="Present in the live routing table")


class ListUserFilterProvidersResponse(BaseModel):
    """Union of providers seen in the filter window and providers routed today."""

    providers: list[UserFilterProvider]


class ListRoutableProvidersResponse(BaseModel):
    """All distinct providers in the routing table with their disabled state."""

    providers: list[RoutableProvider]


class SetProviderDisabledRequest(BaseModel):
    """Toggle whether a provider is disabled (excluded from routing)."""

    disabled: bool = Field(..., description="True to disable the provider, False to re-enable")


class SetProviderDisabledResponse(BaseModel):
    """Result of toggling a provider's disabled state."""

    provider: str
    disabled: bool
    affected_model_count: int = Field(
        ...,
        description="Models routing to this provider (informational; disabling may reduce their routes)",
    )


class RuntimeSettingItem(NativeOnlyFields):
    """A single runtime setting with current value and metadata.

    A role's daily quota (``user_daily_quota_*``) is stored in USD; on a
    non-USD ledger it is also shown in the ledger currency (``amount`` and its
    bounds, with ``currency``).
    """

    native_fields: ClassVar[tuple[str, ...]] = (
        "currency",
        "amount",
        "default_amount",
        "min_amount",
        "max_amount",
    )

    key: str
    value: Any
    value_type: str
    default_value: Any
    description: str
    min: float | None = None
    max: float | None = None
    #: Changing it needs the signed-in administrator's confirmation: a recent
    #: authenticator code, the account's password, or a fresh single sign-on.
    security_relevant: bool = False

    currency: Currency | None = None
    amount: float | None = None
    default_amount: float | None = None
    min_amount: float | None = None
    max_amount: float | None = None

    @model_validator(mode="after")
    def native_quota_setting(self) -> "RuntimeSettingItem":
        """Expose role quotas and bounds in the deployment accounting unit."""
        if self.key.startswith("user_daily_quota_") and get_accounting_policy().native:
            self.currency = accounting_currency()
            for source, target in (
                ("value", "amount"),
                ("default_value", "default_amount"),
                ("min", "min_amount"),
                ("max", "max_amount"),
            ):
                try:
                    converted = native_amount(getattr(self, source))
                except (ValueError, ArithmeticError):  # a stored value that is no amount
                    converted = None
                setattr(self, target, None if converted is None else float(converted))
            self.description = self.description.replace("USD", self.currency)
        return self


class ListSettingsResponse(BaseModel):
    """Response payload for listing runtime settings."""

    settings: list[RuntimeSettingItem]


class UpdateSettingRequest(BaseModel):
    """Request payload for updating a runtime setting."""

    value: Any
    currency: Currency | None = None
    password: str | None = Field(
        None,
        max_length=1024,
        description="The signed-in administrator's password: needed to change a "
        "security-relevant setting (security_relevant on its item) when the account has "
        "no authenticator app",
    )


class UpdateSettingsRequest(BaseModel):
    """Several runtime settings written together, confirmed once."""

    values: dict[str, Any] = Field(min_length=1, max_length=64)
    #: The accounting unit role quotas among *values* are given in.
    currency: Currency | None = None
    password: str | None = Field(
        None,
        max_length=1024,
        description="The signed-in administrator's password: needed when values change a "
        "security-relevant setting and the account has no authenticator app",
    )


class TestAlertRequest(BaseModel):
    """Test the selected saved channel, or an unsaved webhook draft."""

    channel: Literal["slack", "wecom"]
    webhook_url: SecretStr | None = Field(
        None,
        max_length=4096,
        description="Omit to test the latest saved webhook, including pending restart changes.",
    )


class TestAlertResponse(BaseModel):
    """A channel accepted a test message; no alert incident was created."""

    channel: Literal["slack", "wecom"]
    sent: Literal[True] = True
    test_id: str


class TestEmailRequest(BaseModel):
    """Send a fixed test message through the saved email settings."""

    to: EmailStr | None = Field(
        None,
        description="Where to send the test. Omit it to send the test to your own account's address.",
    )


class TestEmailResponse(BaseModel):
    """The selected transport accepted the test message."""

    sent: Literal[True] = True
    #: The address the test went to.
    to: str
    #: The transport that carried it: ``smtp``, ``cloudflare`` or an extension's name.
    provider: str


class SnoozeAlertsRequest(BaseModel):
    """Request payload for snoozing alerts for a duration."""

    duration_seconds: int = Field(
        ...,
        gt=0,
        le=7 * 24 * 60 * 60,
        description=(
            "How long to suppress alerts, in seconds (max 7 days). The administrator-activity "
            "alerts are not suppressed: only their own mute holds them."
        ),
    )


class AlertSnoozeStatus(BaseModel):
    """Current alert snooze state."""

    snoozed: bool
    snooze_until: float | None = None
    seconds_remaining: int = 0


class MuteAlertTypeRequest(BaseModel):
    """Request payload for muting one alert type's notifications."""

    duration_seconds: int | None = Field(
        None,
        gt=0,
        le=30 * 24 * 60 * 60,
        description=(
            "How long to mute this alert type, in seconds (max 30 days). "
            "Omit or send null to mute it until it is unmuted. The administrator-activity "
            "types take at most 24 hours and no open-ended mute."
        ),
    )
    password: str | None = Field(
        None,
        max_length=1024,
        description="The signed-in administrator's password, confirming a mute of an "
        "administrator-activity type; empty when an authenticator code or a fresh single "
        "sign-on confirms instead",
    )


class AlertTypeMuteStatus(BaseModel):
    """One alert type from the catalog, and whether its notifications are muted."""

    alert_type: str
    label: str
    description: str
    group: str
    key_pattern: str
    muted: bool
    #: Epoch seconds. None while ``muted`` means the mute lasts until lifted.
    muted_until: float | None = None
    muted_by: str | None = None
    #: Epoch seconds the mute was set, when known.
    muted_at: float | None = None
    #: The longest mute the type takes, in seconds; None for no limit, in which
    #: case a mute may also last until lifted. Absent from an older gateway.
    max_mute_seconds: int | None = None
    #: Whether muting the type needs the signed-in administrator's confirmation
    #: (password, authenticator code or fresh single sign-on).
    mute_needs_confirmation: bool = False


class AlertMuteListResponse(BaseModel):
    """Every alert type the gateway can send, in catalog order."""

    types: list[AlertTypeMuteStatus]


class RoutewiseSettingItem(BaseModel):
    """A curated Routewise runtime setting with current value and metadata."""

    key: Literal[
        "routewise_budget_alpha",
        "routewise_latency_slo_sec",
        "routewise_probe_enabled",
        "routewise_probe_interval_sec",
    ]
    value: Any
    value_type: Literal["str", "int", "float", "bool"]
    default_value: Any
    source: Literal["runtime_override", "model_config", "global_default"] = "global_default"
    overridden: bool = False
    description: str
    min: int | float | None = None
    max: int | float | None = None


class ListRoutewiseSettingsResponse(BaseModel):
    """Response payload for listing Routewise runtime settings."""

    settings: list[RoutewiseSettingItem]


class ListRoutewiseModelSettingsResponse(BaseModel):
    """Effective RouteWise settings for one canonical model."""

    model_id: str
    settings: list[RoutewiseSettingItem]


class RoutewiseProbeSampleItem(BaseModel):
    """Persisted RouteWise active-probe sample."""

    model_id: str
    endpoint_id: str
    ttft_ms: float | None = None
    ok: bool
    error: str | None = None
    checked_at: datetime


class ListRoutewiseProbeSamplesResponse(BaseModel):
    """Response payload for listing recent RouteWise probe samples."""

    samples: list[RoutewiseProbeSampleItem]


class RunRoutewiseProbeRequest(BaseModel):
    """Request payload for manually running RouteWise probes."""

    model_id: str | None = None
    endpoint_id: str | None = None
    idle_only: bool = False


class RoutewiseProbeRunResult(BaseModel):
    """Result of one manually triggered RouteWise probe."""

    model_id: str
    endpoint_id: str
    ok: bool
    ttft_ms: float | None = None
    error: str | None = None


class RunRoutewiseProbeResponse(BaseModel):
    """Response payload for a manual RouteWise probe run."""

    results: list[RoutewiseProbeRunResult]


class RoutewiseSelectionShareItem(BaseModel):
    """Selection count for one final RouteWise endpoint within the window."""

    endpoint: str
    provider_type: str | None = None
    count: int


class RoutewiseHedgeSummary(BaseModel):
    """Window-level hedge KPIs for a model's RouteWise decisions.

    ``hedged`` counts routewise rows whose decision blob has ``hedged`` true;
    ``hedge_rate`` is that count over ``total_requests`` (0.0 when there are no
    requests). ``backup_won`` counts hedged rows the backup leg won and
    ``backup_win_rate`` is that count over ``hedged`` (0.0 when nothing hedged).
    ``median_hedge_delay_ms`` is the median hedge delay across hedged rows with a
    non-null delay, or ``None`` when there are no such samples.
    """

    hedged: int
    hedge_rate: float
    backup_won: int
    backup_win_rate: float
    median_hedge_delay_ms: float | None = None


class NimbusDecisionBucket(BaseModel):
    """Successful Nimbus requests by final destination in one time bucket."""

    bucket_start: datetime
    local: int
    remote: int


class NimbusDecisionsResponse(BaseModel):
    """Final destinations for one model, with empty time buckets omitted."""

    model_id: str
    range: Literal["24h", "7d", "30d"]
    bucket_seconds: int
    local: int
    remote: int
    buckets: list[NimbusDecisionBucket]


class RoutewiseDecisionBucketHedge(BaseModel):
    """Hedge outcome counts over all routewise rows in one time bucket.

    The three counts partition every routewise row in the bucket:
    ``not_hedged`` rows were served without a hedge, ``hedged_backup_won`` rows
    hedged and the backup leg won, and ``hedged_primary_won`` covers all other
    hedged rows.
    """

    not_hedged: int
    hedged_primary_won: int
    hedged_backup_won: int


class RoutewiseDecisionBucket(BaseModel):
    """Per-endpoint selection counts and hedge outcomes within a time bucket.

    ``counts`` is computed over attributed rows only and may be empty; ``hedge``
    is computed over every routewise row in the bucket.
    """

    bucket_start: str
    counts: dict[str, int]
    hedge: RoutewiseDecisionBucketHedge


class RoutewiseDecisionsResponse(BaseModel):
    """Aggregated RouteWise routing decisions for a model over a time window."""

    model_id: str
    range: str
    bucket_seconds: int
    total_requests: int
    unattributed_requests: int
    lp_status_counts: dict[str, int]
    selection_share: list[RoutewiseSelectionShareItem]
    hedge_summary: RoutewiseHedgeSummary
    buckets: list[RoutewiseDecisionBucket]


class ModelVisibilityItem(BaseModel):
    """Current visibility requirements for a canonical model."""

    model_id: str
    baseline_required_role: str
    override_required_role: str | None = None
    effective_required_role: str
    #: The applications the model is reserved for (``API_KEY_AUTHORIZATION_RESERVED_MODELS``):
    #: only their requests reach it. Empty when it is not reserved.
    reserved_for: list[str] = Field(default_factory=list)


class ReservationApplication(BaseModel):
    """An application a model can be reserved for, as Admin lists it."""

    #: Its callback's host, as the consent page names it.
    application: str
    #: Whether it has a secret. Without one it reaches no reserved model.
    secret_configured: bool
    #: Whether API key authorization still lists it. One taken off the list can
    #: be removed from a reservation but not added to one.
    listed: bool = True


class ListModelVisibilityResponse(BaseModel):
    """Response payload for listing model visibility."""

    models: list[ModelVisibilityItem]
    #: Every application a reservation names or may name.
    applications: list[ReservationApplication] = Field(default_factory=list)


class UpdateModelReservationRequest(BaseModel):
    """Which applications a model is reserved for; empty removes the reservation."""

    applications: list[str] = Field(default_factory=list, max_length=32)
    #: The signed-in administrator's password: the reservation is a security setting.
    password: str | None = Field(None, max_length=1024)


class UpdateModelVisibilityRequest(BaseModel):
    """Request payload for updating a model visibility override."""

    required_role: Literal["free", "pro", "internal", "admin"] | None
    #: The signed-in administrator's password: who may use a model is confirmed.
    password: str | None = Field(None, max_length=1024)


class ModelConcurrencyItem(BaseModel):
    """Current per-user concurrency-limit exemption state for a canonical model."""

    model_id: str
    exempt: bool


class ListModelConcurrencyResponse(BaseModel):
    """Response payload for listing model concurrency exemptions."""

    models: list[ModelConcurrencyItem]


class UpdateModelConcurrencyRequest(BaseModel):
    """Request payload for updating a model concurrency exemption."""

    exempt: bool


#: Highest per-model batch concurrency cap an administrator may set.
MAX_BATCH_MODEL_CONCURRENCY = 10_000


class BatchModelLimitItem(BaseModel):
    """A model's batch concurrency cap and the batch requests it holds now."""

    model_id: str
    max_concurrency: int | None = Field(
        None, description="The model's own cap; null when it takes the default."
    )
    effective_concurrency: int = Field(
        ...,
        description="The cap in force, across every gateway process. 0 pauses batch work.",
    )
    running: int = Field(0, description="Batch requests of the model running now.")
    queued: int = Field(0, description="Batch requests of the model waiting to run.")


class ListBatchModelLimitsResponse(BaseModel):
    """Response payload for listing per-model batch concurrency caps."""

    default_concurrency: int = Field(
        ..., description="BATCH_MODEL_CONCURRENCY: the cap of a model without its own."
    )
    models: list[BatchModelLimitItem]


class UpdateBatchModelLimitRequest(BaseModel):
    """Request payload for setting a model's batch concurrency cap, or clearing it with null."""

    # Strict, so ``true`` or ``"4"`` is rejected instead of read as 1 or a number.
    max_concurrency: StrictInt | None = Field(..., ge=0, le=MAX_BATCH_MODEL_CONCURRENCY)


class ModelQueueJob(BaseModel):
    """One scheduler job serving, or waiting to serve, a model. Times are epoch seconds."""

    job_id: str | None = None
    state: str = Field(..., description="The scheduler's state, e.g. PENDING or RUNNING.")
    reason: str | None = Field(None, description="Why a pending job waits, as the scheduler says.")
    partition: str | None = None
    nodes: str | None = Field(None, description="The node(s) a running job holds.")
    submitted_at: float | None = None
    started_at: float | None = None
    expected_start_at: float | None = Field(
        None, description="The scheduler's estimate of when a pending job starts."
    )
    ends_at: float | None = Field(None, description="When a running job's walltime ends.")


class ModelQueueModel(BaseModel):
    """One model on an on-demand host, its jobs, and the batch requests waiting for it."""

    model: str = Field(..., description="The name the host serves the model under.")
    state: str = Field(..., description="serving, loading, queued or idle.")
    job_name: str | None = None
    last_request_at: float | None = Field(None, description="The host's last request for it.")
    walltime_seconds: float | None = None
    startup_estimate_seconds: float | None = None
    partitions: str | None = None
    constraint: str | None = None
    avoided_nodes: list[str] = Field(
        default_factory=list, description="Nodes its next job keeps off, after failures there."
    )
    jobs: list[ModelQueueJob] = Field(default_factory=list)
    gateway_models: list[str] = Field(
        default_factory=list,
        description="This gateway's models with a route to it on the host, by canonical id.",
    )
    batch_queued: int | None = Field(
        None, description="Batch requests of those models waiting to run; null when unknown."
    )
    batch_running: int | None = Field(
        None, description="Batch requests of those models running now; null when unknown."
    )


class ModelQueueFailedNode(BaseModel):
    """A node jobs keep off for a while, because a job failed there."""

    node: str
    jobs: list[str] = Field(default_factory=list, description="The jobs that failed there.")
    last_failed_at: float | None = None
    avoided_until: float | None = None
    avoided_by_all: bool = Field(False, description="Every model's jobs avoid it, not only theirs.")


class ModelQueuePolicy(BaseModel):
    """How long the host keeps jobs nobody asks for, and avoids failed nodes, in seconds."""

    pending_idle_cancel_seconds: float | None = None
    running_idle_stop_seconds: float | None = None
    renew_before_seconds: float | None = None
    node_avoid_seconds: float | None = None


class ModelQueueResponse(BaseModel):
    """An on-demand model host's queue, as its status address reports it, for Admin -> Batches."""

    configured: bool = Field(..., description="Whether MODEL_QUEUE_STATUS_URL is set.")
    error: str | None = Field(None, description="Why the host's status could not be read.")
    cluster: str | None = Field(None, description="The host's name for itself, e.g. a cluster.")
    scheduler: str | None = None
    generated_at: float | None = None
    refreshed_at: float | None = Field(
        None, description="When the host last read its scheduler's queue; null if never."
    )
    started_at: float | None = None
    poll_interval_seconds: float | None = None
    policy: ModelQueuePolicy | None = None
    models: list[ModelQueueModel] = Field(default_factory=list)
    failed_nodes: list[ModelQueueFailedNode] = Field(default_factory=list)


class LabProxyGpu(BaseModel):
    """One GPU of a lab machine, as its proxy reports it: counts, never whose processes."""

    index: int | None = None
    memory_used_mib: float | None = None
    memory_total_mib: float | None = None
    foreign_processes: int | None = Field(
        None, description="Compute processes on it that are not the proxy's own engines."
    )
    held: bool | None = Field(None, description="Whether a lab member's hold file holds it.")
    clean_since: str | float | None = Field(
        None, description="Since when the proxy has seen it free of foreign processes and holds."
    )


class LabProxyPreempted(BaseModel):
    """Why and when a lab machine's proxy took an engine's GPUs back."""

    reason: str | None = None
    at: str | float | None = None


class LabProxyBackend(BaseModel):
    """One engine a lab machine's proxy runs or can run."""

    model: str | None = None
    preemptible: bool | None = None
    state: str | None = None
    gpus: list[int] | None = None
    in_flight: int | None = None
    last_activity: str | float | None = None
    preempted: LabProxyPreempted | None = None


class LabProxyStatus(BaseModel):
    """A lab machine's proxy status (``GET /admin/status``), the fields this gateway reads.

    Any other field the proxy sends is dropped, so nothing it adds reaches the page.
    """

    proxy: str | None = None
    preemptible_enabled: bool | None = Field(
        None, description="Whether the proxy starts preemptible (batch) engines at all."
    )
    time: str | float | None = None
    gpus: list[LabProxyGpu] = Field(default_factory=list)
    backends: list[LabProxyBackend] = Field(default_factory=list)


class LabMachineRouteItem(BaseModel):
    """One lab route on a machine, and whether batch work may use it now."""

    model_id: str = Field(..., description="The model's canonical id.")
    route_id: str
    base_url: str | None = None
    batch_allowed: bool = Field(
        ..., description="Whether batch work may use it now: both switches on, then its choice."
    )
    batch_choice: bool | None = Field(
        None, description="The route's stored batch choice; null when it has none (allowed)."
    )


class LabMachineBatchItem(BaseModel):
    """Batch requests of one model with a route on a lab machine."""

    model_id: str
    queued: int | None = Field(None, description="Waiting to run; null when unknown.")
    running: int | None = Field(None, description="Running now, on any route; null when unknown.")


class LabMachineItem(BaseModel):
    """One lab machine: its switch, its lab routes, its batch work and its proxy's status."""

    id: str
    label: str | None = None
    enabled: bool = Field(..., description="The machine's own switch; false when not configured.")
    configured: bool = Field(..., description="Whether the switches hold an entry for it.")
    status_url: str | None = None
    routes: list[LabMachineRouteItem] = Field(default_factory=list)
    batch: list[LabMachineBatchItem] = Field(default_factory=list)
    status: LabProxyStatus | None = None
    status_error: str | None = Field(None, description="Why the proxy's status could not be read.")


class LabMachineSyncResult(BaseModel):
    """Whether a lab machine's proxy took a switch change (``POST /admin/preemptible``)."""

    machine: str
    ok: bool
    error: str | None = None


class LabMachinesResponse(BaseModel):
    """The lab machines batch work may use, for Admin -> Batches -> Lab machines."""

    enabled: bool = Field(
        ..., description="The global switch: off, no lab machine runs batch work."
    )
    ready: bool = Field(
        ..., description="Whether the switches were read; false, every machine counts as off."
    )
    machines: list[LabMachineItem] = Field(default_factory=list)
    proxy_sync: list[LabMachineSyncResult] = Field(
        default_factory=list,
        description="After a write: each proxy told of its machine's new state, and how it went.",
    )


class UpdateLabMachinesRequest(BaseModel):
    """Turn every lab machine's batch work on or off."""

    enabled: StrictBool


class PutLabMachineRequest(BaseModel):
    """Configure one lab machine: its switch, label and proxy status address."""

    enabled: StrictBool
    label: str | None = Field(
        None, description=f"At most {MAX_LAB_MACHINE_LABEL_LENGTH} characters."
    )
    status_url: str | None = Field(
        None,
        description=(
            f"The proxy's http(s) status address, at most {MAX_LAB_MACHINE_STATUS_URL_LENGTH} "
            "characters, with no user name or password."
        ),
    )

    @field_validator("label")
    @classmethod
    def _label(cls, value: str | None) -> str | None:
        return validate_lab_machine_label(value)

    @field_validator("status_url")
    @classmethod
    def _status_url(cls, value: str | None) -> str | None:
        return validate_lab_machine_status_url(value)


class NimbusInstanceSpec(BaseModel):
    """Launch settings for one managed SGLang admission process."""

    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool = False
    label: str = ""
    engine_url: str
    kv_events_endpoint: str | None = None
    policy: str = "certified_commit"
    base_profile_json: str
    slo_override: dict[str, Any] | None = None


class SaveNimbusInstanceRequest(NimbusInstanceSpec):
    """Update a catalog-bound process without moving its engine."""

    expected_epoch: str
    expected_revision: StrictInt
    password: str | None = Field(default=None, exclude=True, repr=False)


class NimbusEngineInput(BaseModel):
    """A local route and, when creating or editing a managed process, its settings."""

    model_config = ConfigDict(extra="forbid")
    route_id: str | None = None
    instance_id: str | None = None
    base_url: str
    admission_lease_socket: str | None = None
    provider_model_id: str = Field(min_length=1, max_length=512)
    api_key_id: str | None = Field(default=None, min_length=1, max_length=128)
    weight: float = Field(default=1, ge=0, strict=True, allow_inf_nan=False)
    disabled: StrictBool = False
    spec: NimbusInstanceSpec | None = None


class SaveNimbusModelRequest(BaseModel):
    """Replace one model's local routes and remote admission settings together."""

    model_config = ConfigDict(extra="forbid")
    expected_epoch: str
    expected_revision: StrictInt
    expected_strategy: Literal["fixed", "routewise", "nimbus"]
    strategy: Literal["fixed", "routewise", "nimbus"]
    remote_strategy: Literal["fixed", "routewise"]
    cloud_ttft: dict[str, Any] | None = None
    cloud_max_input_tokens: StrictInt | None = Field(default=None, ge=1)
    engines: list[NimbusEngineInput] = Field(max_length=1)
    password: str | None = Field(default=None, exclude=True, repr=False)


class RouteWeightItem(BaseModel):
    """Current route weight state for one model endpoint."""

    model_id: str
    strategy: str
    endpoint_id: str
    provider: str
    base_url: str | None = None
    yaml_weight: float
    override_weight: float | None = None
    effective_weight: float


class ListRouteWeightsResponse(BaseModel):
    """Response payload for listing route weights for a model."""

    model_id: str
    routes: list[RouteWeightItem]


class ListAllRouteWeightsResponse(BaseModel):
    """Response payload for listing route weights across canonical models."""

    routes: list[RouteWeightItem]


class UpdateRouteWeightRequest(BaseModel):
    """Request payload for upserting a route weight override."""

    weight: float


class ProviderRouteApiKeyRef(BaseModel):
    """Masked API key reference used by provider route overrides.

    ``source`` is ``"none"`` for a route bound to no key whose adapter holds no
    key at all, such as a route to a custom provider that serves without one:
    it sends no ``Authorization`` header.
    """

    id: str | None = None
    provider: str
    label: str | None = None
    key_prefix: str | None = None
    source: Literal["default", "db", "env", "missing", "none"]


class ProviderRouteOption(BaseModel):
    """Provider target available for route override selection."""

    provider: str
    label: str
    kind: str
    key_provider: str
    default_base_url: str
    # Route types this deployment allows the target to be added as, in display
    # order; the deployment's PROVIDER_ROUTE_TYPES policy narrows the default.
    route_types: list[str] = Field(default_factory=lambda: list(ROUTE_TYPE_ORDER))
    # A custom provider recorded as taking no API key, which has none now: a
    # route to it is saved with no key and sends none. False for every other
    # target, and for a custom provider once it has a key.
    serves_without_key: bool = False


class OpenRouterProviderOption(BaseModel):
    """OpenRouter backend provider pin available for OpenRouter targets."""

    provider: str
    label: str


class ListOpenRouterProviderOptionsResponse(BaseModel):
    """Response payload for OpenRouter backend providers available for one model."""

    provider_model_id: str
    providers: list[OpenRouterProviderOption]


class RouteCapabilitiesItem(BaseModel):
    """A route's context window, output cap, input modalities, tool support and effort map."""

    context_length: int
    max_output_length: int
    input_modalities: list[str]
    supports_tools: bool
    # Public level -> the value the upstream receives as ``reasoning_effort``;
    # ``None`` when the route has no map (its legacy behavior applies).
    reasoning_effort_map: dict[str, str] | None = None

    @field_validator("reasoning_effort_map", mode="before")
    @classmethod
    def read_reasoning_effort_map(cls, value: Any) -> Any:
        """Accept the stored list-of-pairs form too, keeping its order."""
        return None if not value else validate_effort_map(value)


class RouteEffortPresetTarget(BaseModel):
    """Upstream identity to look up without making a provider request."""

    provider: str
    provider_model_id: str
    base_url: str
    openrouter_provider: str | None = None
    model_route_path: str | None = None


class RouteEffortPresetItem(BaseModel):
    """The verified effort default for one selected upstream target."""

    label: str
    reasoning_effort_map: dict[str, str]


class RouteLegacyEffortItem(BaseModel):
    """The catalog's legacy effort declaration when the edit returns to its target."""

    reasoning_efforts_published: list[str] | None


class ProviderRouteItem(BaseModel):
    """Runtime provider target for one model route candidate."""

    model_id: str
    strategy: str
    configured_strategy: str | None = None
    remote_strategy: Literal["fixed", "routewise"] | None = None
    route_id: str
    route_type: str
    provider: str
    upstream_provider: str
    openrouter_provider: str | None = None
    openrouter_sort: Literal["price", "throughput", "latency"] | None = None
    key_provider: str
    base_url: str
    deployment_type: Literal["self_hosted", "provider_api"] = "provider_api"
    self_hosted: bool = False
    admission: Literal["nimbus"] | None = None
    admission_lease_socket: str | None = None
    nimbus_instance_id: str | None = None
    api_key_id: str | None = None
    api_key: ProviderRouteApiKeyRef
    provider_model_id: str | None = None
    quota_limit: int | None = Field(None, ge=1)
    concurrency_limit: int | None = Field(None, ge=1)
    quota_current_limit: int | None = Field(None, ge=1)
    quota_used: float | None = Field(None, ge=0)
    quota_remaining: int | None = Field(None, ge=0)
    quota_reset_at: datetime | None = None
    endpoint_id: str
    yaml_weight: float
    effective_weight: float
    source: Literal["yaml", "override", "runtime"]
    # False when a saved override exists but its endpoint is not the one
    # serving (it failed to apply at boot); the other fields show the live route.
    override_applied: bool = True
    # Disabled by an admin: configured and weighted as shown, selected by nothing.
    disabled: bool = False
    # A config route removed from this deployment; listed so it can be restored.
    removed: bool = False
    # Whether batch work may use the route: the admin's choice
    # (``batch_allowed_choice``) or, without one, its locality
    # (``batch_allowed_default``: true for a server this gateway runs itself).
    batch_allowed: bool = False
    batch_allowed_default: bool = False
    batch_allowed_choice: bool | None = None
    updated_at: datetime | None = None
    updated_by: str | None = None
    # What the route serves with now, and what it had from models.yaml or its
    # creation; they differ only while an admin capability override is set.
    capabilities: RouteCapabilitiesItem
    capabilities_baseline: RouteCapabilitiesItem
    capabilities_overridden: bool = False
    # Whether this route's adapter sends ``reasoning_effort`` at all, so a
    # ``reasoning_effort_map`` can apply to it.
    reasoning_effort_mappable: bool = False
    # The public levels this route delivers, as the model listings read it from
    # the live route: a list (maybe empty), or ``None`` when it is unknown.
    reasoning_efforts_published: list[str] | None = None
    # The public levels the model listings publish for the whole model now
    # (``model_effort_domain`` over its live routes): only the levels every
    # route delivers, or ``None`` when any route's are unknown.
    model_reasoning_efforts_published: list[str] | None = None
    reasoning_effort_source: Literal["preset", "override", "configured", "unknown"] = "unknown"
    reasoning_effort_preset_label: str | None = None


class ListProviderRoutesResponse(BaseModel):
    """Response payload for listing provider routes for one model."""

    model_id: str
    strategy: str
    configured_strategy: str | None = None
    remote_strategy: Literal["fixed", "routewise"] | None = None
    provider_options: list[ProviderRouteOption]
    openrouter_provider_options: list[OpenRouterProviderOption] = Field(default_factory=list)
    routes: list[ProviderRouteItem]


class ListAllProviderRoutesResponse(BaseModel):
    """Response payload for listing provider routes across canonical models."""

    provider_options: list[ProviderRouteOption]
    openrouter_provider_options: list[OpenRouterProviderOption] = Field(default_factory=list)
    routes: list[ProviderRouteItem]


class UpdateProviderRouteStrategyRequest(BaseModel):
    """Request payload for updating one model's router strategy."""

    strategy: Literal["fixed", "routewise", "nimbus"]


# Text, then each modality the request gate holds media to (image, audio,
# video). The console sets image; a route's others come from models.yaml or the
# API, and the console keeps them as they are when it saves.
RUNTIME_MODEL_INPUT_MODALITIES = ("text", *dict.fromkeys(CONTENT_BLOCK_MODALITY.values()))
# The largest window a model ships with today (10M tokens). A larger value is a
# typo, and an unbounded one could exceed what JSON clients read exactly.
RUNTIME_MODEL_MAX_TOKENS = 10_000_000


class RuntimeModelCapabilities(BaseModel):
    """What a route accepts, stated by the admin who creates or edits it.

    Each value changes what a request does: tool definitions reach the upstream
    only when ``supports_tools`` is set, ``max_tokens`` is clamped to
    ``max_output_length``, image, audio and video blocks reach the upstream
    only on a route that lists their modality, and Auto and the
    context-overflow fallback both read ``context_length``. ``ModelConfig``'s
    defaults for them (an 8,192-token window, 4,096 output tokens, text only,
    no tools) are not facts about any upstream, so none of them may stand in
    for a value nobody declared.
    """

    # Strict, so ``true`` or ``"131072"`` is rejected instead of read as 1 or a number.
    context_length: StrictInt = Field(..., ge=1, le=RUNTIME_MODEL_MAX_TOKENS)
    max_output_length: StrictInt = Field(..., ge=1, le=RUNTIME_MODEL_MAX_TOKENS)
    input_modalities: list[str] = Field(..., min_length=1)
    supports_tools: StrictBool
    # Optional, unlike the four above: ``None`` (or absent, as in every row
    # stored before it existed) keeps the route's own map from models.yaml or
    # its creation; a map replaces it. Keys are the public levels clients send
    # and the listings publish, in this order; values are what the upstream
    # receives as ``reasoning_effort``. See ``serving.adapters.reasoning_effort``.
    reasoning_effort_map: dict[str, str] | None = None

    @field_validator("reasoning_effort_map", mode="before")
    @classmethod
    def validate_reasoning_effort_map(cls, value: Any) -> Any:
        """Refuse a malformed map; keep its order (an object, or stored pairs)."""
        return None if value is None else validate_effort_map(value)

    @field_serializer("reasoning_effort_map")
    def store_reasoning_effort_map(self, value: dict[str, str] | None) -> list[list[str]] | None:
        """Dump the map as ordered ``[public, upstream]`` pairs: the form that is stored.

        A JSONB object does not keep key order, and the order is the order the
        levels are offered in.
        """
        return stored_effort_map(value)

    @field_validator("input_modalities")
    @classmethod
    def validate_input_modalities(cls, value: list[str]) -> list[str]:
        """Require text, refuse unknown modalities, and store each once, in a fixed order."""
        if any(modality not in RUNTIME_MODEL_INPUT_MODALITIES for modality in value):
            raise ValueError(
                f"input_modalities may only list {', '.join(RUNTIME_MODEL_INPUT_MODALITIES)}"
            )
        if "text" not in value:
            raise ValueError("input_modalities must include text")
        return [modality for modality in RUNTIME_MODEL_INPUT_MODALITIES if modality in value]

    @model_validator(mode="after")
    def validate_output_fits_context(self) -> "RuntimeModelCapabilities":
        """Reject an output cap the context window could never hold."""
        if self.max_output_length > self.context_length:
            raise ValueError("max_output_length must not exceed context_length")
        return self


#: What ``password`` is on a route save (see ``provider_routes._verify_for_save``).
_ROUTE_SAVE_PASSWORD = (
    "The signed-in administrator's confirmation, needed only when the route would send the "
    "provider's stored API keys to a scheme, host and port none of its routes uses: their "
    "password, or an empty string when the account confirms with an authenticator code or a "
    "fresh single sign-on instead. Verify ignores it"
)


class CreateProviderRouteRequest(MoneyInput):
    """Request payload for adding one runtime provider route candidate."""

    route_type: Literal["quota", "concurrency", "on_demand"]
    upstream_provider: str = Field(..., min_length=1, max_length=64)
    openrouter_provider: str | None = Field(None, min_length=1, max_length=64)
    openrouter_sort: Literal["price", "throughput", "latency"] | None = None
    base_url: str = Field(..., min_length=1, max_length=2048)
    deployment_type: Literal["self_hosted", "provider_api"] | None = None
    api_key_id: str | None = Field(None, min_length=1, max_length=128)
    provider_model_id: str = Field(..., min_length=1, max_length=512)
    quota_limit: int | None = Field(None, ge=1)
    concurrency_limit: int | None = Field(None, ge=1)
    weight: float = Field(1.0, gt=0)
    # Each route declares its own: routes of one model can differ, so a new
    # route never takes the first route's values without the admin saying so.
    capabilities: RuntimeModelCapabilities
    password: str | None = Field(
        None,
        max_length=1024,
        description=_ROUTE_SAVE_PASSWORD,
    )


class RemoveProviderRouteRequest(BaseModel):  # type: ignore[no-any-unimported]
    """Optional request body for deleting a route of a model.

    Deleting a catalog model's last route removes the model from the model
    catalog, with its overrides, which the signed-in administrator confirms.
    """

    #: The signed-in administrator's password, confirming that removal; empty
    #: when an authenticator code or a fresh single sign-on confirms instead.
    #: Deleting any other route needs none.
    password: str | None = Field(None, max_length=1024)


class CreateProviderRouteModelRequest(CreateProviderRouteRequest):
    """Request payload for creating a runtime model with its first provider route."""

    model_id: str = Field(..., min_length=1, max_length=255)
    strategy: Literal["fixed", "routewise"] = "fixed"
    required_role: Literal["free", "pro", "internal", "admin"] = "admin"
    password: str | None = Field(
        None,
        max_length=1024,
        description=(
            "The signed-in administrator's confirmation, needed when the model's required_role "
            "lets accounts other than administrators use it, when "
            "API_KEY_AUTHORIZATION_RESERVED_MODELS reserves its id for an application, whose "
            "users reach it whatever its role, or when the route would send the "
            "provider's stored API keys to a scheme, host and port none of its routes uses: "
            "their password, or an empty string when the account confirms with an authenticator "
            "code or a fresh single sign-on instead. Verify ignores it"
        ),
    )
    pricing: dict[str, str] = Field(..., min_length=1)
    prices: dict[str, str] | None = Field(default=None, exclude=True)

    @field_validator("model_id")
    @classmethod
    def validate_model_id(cls, value: str) -> str:
        """Reject blank or control-character model identifiers."""
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("model_id must not be blank")
        if any(ord(ch) < 32 or ch == "\x7f" for ch in cleaned):
            raise ValueError("model_id must not contain control characters")
        if cleaned in {"@providers", "@routewise_defaults"}:
            raise ValueError(f"model_id {cleaned!r} is reserved")
        return cleaned

    @field_validator("pricing")
    @classmethod
    def validate_pricing(cls, value: dict[str, str]) -> dict[str, str]:
        """Require explicit, numeric pricing for runtime-created models."""
        required_keys = ("prompt", "completion")
        missing = [key for key in required_keys if key not in value]
        if missing:
            raise ValueError(f"pricing must include {', '.join(missing)}")
        cleaned: dict[str, str] = {}
        for key, raw in value.items():
            key_text = str(key).strip()
            raw_text = str(raw).strip()
            if not key_text:
                raise ValueError("pricing keys must not be blank")
            try:
                parsed = float(raw_text)
            except ValueError as exc:
                raise ValueError(f"pricing.{key_text} must be numeric") from exc
            if not math.isfinite(parsed) or parsed < 0:
                raise ValueError(f"pricing.{key_text} must be a non-negative finite number")
            cleaned[key_text] = raw_text
        return cleaned


class RouteCapabilityEdit(BaseModel):
    """A route edit's optional capability change, saved with the route's other fields.

    Leave both out to keep the route's capabilities as they are. ``capabilities``
    sets them for this route, as the capabilities endpoint's PUT does;
    ``reset_capabilities`` clears that setting, as its DELETE does, so the route
    follows its models.yaml or creation values again.
    """

    capabilities: RuntimeModelCapabilities | None = None
    reset_capabilities: StrictBool = False

    @model_validator(mode="after")
    def validate_one_capability_change(self) -> "RouteCapabilityEdit":
        """Refuse a body that both sets and clears the capabilities."""
        if self.reset_capabilities and self.capabilities is not None:
            raise ValueError("send capabilities or reset_capabilities, not both")
        return self


class UpdateProviderRouteCandidateRequest(RouteCapabilityEdit):
    """Request payload for editing one runtime provider route candidate in place.

    A field left out keeps the route's current value, so ``{"concurrency_limit":
    4}`` changes only the limit. Sending any target field (provider, base URL,
    key, provider model ID) replaces the whole target: ``upstream_provider``,
    ``base_url`` and ``provider_model_id`` are then required, and an omitted
    ``openrouter_provider``, ``openrouter_sort`` or ``api_key_id`` means none
    (OpenRouter auto routing, the provider's default key). An omitted
    ``deployment_type`` keeps the route's declaration while it stays on the
    same endpoint, and infers an explicit classification from the new host when
    it moves. The route type and weight are not edited here.
    """

    upstream_provider: str | None = Field(None, min_length=1, max_length=64)
    openrouter_provider: str | None = Field(None, min_length=1, max_length=64)
    openrouter_sort: Literal["price", "throughput", "latency"] | None = None
    base_url: str | None = Field(None, min_length=1, max_length=2048)
    deployment_type: Literal["self_hosted", "provider_api"] | None = None
    api_key_id: str | None = Field(None, min_length=1, max_length=128)
    provider_model_id: str | None = Field(None, min_length=1, max_length=512)
    quota_limit: int | None = Field(None, ge=1)
    concurrency_limit: int | None = Field(None, ge=1)
    password: str | None = Field(
        None,
        max_length=1024,
        description=_ROUTE_SAVE_PASSWORD,
    )


class UpdateProviderRouteStateRequest(BaseModel):
    """Request payload for disabling or enabling one provider route."""

    disabled: bool


class UpdateProviderRouteBatchRequest(BaseModel):
    """Request payload for allowing or forbidding batch work on one provider route.

    ``null`` clears the choice: the route follows its locality again (batch work
    on the gateway's own servers only).
    """

    batch_allowed: bool | None


class UpdateProviderRouteRequest(RouteCapabilityEdit):
    """Request payload for updating one provider route target.

    Verifying an edit reads the same body and ignores its capability fields and
    ``password``.
    """

    provider: str | None = Field(None, min_length=1, max_length=64)
    upstream_provider: str | None = Field(None, min_length=1, max_length=64)
    openrouter_provider: str | None = Field(None, min_length=1, max_length=64)
    openrouter_sort: Literal["price", "throughput", "latency"] | None = None
    base_url: str = Field(..., min_length=1, max_length=2048)
    deployment_type: Literal["self_hosted", "provider_api"] | None = None
    api_key_id: str | None = Field(None, min_length=1, max_length=128)
    provider_model_id: str | None = Field(None, min_length=1, max_length=512)
    quota_limit: int | None = Field(None, ge=1)
    concurrency_limit: int | None = Field(None, ge=1)
    password: str | None = Field(
        None,
        max_length=1024,
        description=_ROUTE_SAVE_PASSWORD,
    )


class VerifyProviderRouteResponse(BaseModel):
    """Response payload for a provider route verification dry run."""

    ok: bool = True


class UpstreamConcurrencyBucket(BaseModel):
    """Live AIMD state of one outbound concurrency bucket.

    A bucket is one (provider label, API key) pair — the grain a vendor actually
    meters. ``key_fingerprint`` is the truncated SHA-256 the limiter buckets by;
    the credential itself is never held on a bucket and never leaves the process.

    ``successes_since_probe`` counts HTTP 200s toward ``probe_success_interval``,
    at which point ``limit`` rises by one and ``probing`` goes true until the
    next 429 or probe.
    """

    provider: str
    key_fingerprint: str
    limit: int
    in_flight: int
    waiting: int
    successes_since_probe: int
    probing: bool


class UpstreamConcurrencyConfig(BaseModel):
    """Resolved ``UPSTREAM_CONCURRENCY_*`` tunables the controller is enforcing.

    Already clamped by the limiter, so these are the values in force rather than
    the ones the environment asked for.
    """

    enabled: bool
    initial_limit: int
    max_limit: int
    probe_success_interval: int
    acquire_timeout_sec: float


class UpstreamConcurrencyResponse(BaseModel):
    """Every outbound concurrency bucket plus the config they are tuned against.

    ``buckets`` is empty until traffic creates one, which is the ordinary state
    of an idle gateway rather than a fault.
    """

    config: UpstreamConcurrencyConfig
    buckets: list[UpstreamConcurrencyBucket]


class OffloadRouteItem(BaseModel):
    """One model's queue-offload route, as stored and as routing applies it.

    ``active`` is whether ``FixedRouter`` honors the policy right now. A stored
    policy can outlive the conditions it needs -- the model switched to another
    routing policy, the route was removed or weighted to zero -- and
    ``inactive_reason`` then says which.

    ``engine_queue_limit`` is how many streaming requests a local engine of the
    model may have been sent without a first token before the gateway holds the
    rest, or ``None`` when every request goes straight to the engine.

    ``max_input_tokens`` is the largest estimated prompt the offload route may be
    sent, or ``None`` for no limit; a longer request is served only by the
    model's other routes.
    """

    model_id: str
    route_id: str
    wait_seconds: float
    engine_queue_limit: int | None = None
    max_input_tokens: int | None = None
    endpoint_id: str | None = None
    active: bool
    inactive_reason: str | None = None
    updated_at: datetime | None = None
    updated_by: str | None = None


class ModelOffloadRouteResponse(BaseModel):
    """One model's offload route, or ``offload: null`` when it has none."""

    model_id: str
    offload: OffloadRouteItem | None = None


class ListOffloadRoutesResponse(BaseModel):
    """Every stored offload route plus the queue they are measured against.

    ``queue_enabled`` is false while ``UPSTREAM_CONCURRENCY_ENABLED`` is off: no
    request then waits for an outbound slot on a remote endpoint, so none is
    offloaded by waiting there. A request held for a local engine under an
    engine queue limit still is, and so is one whose engine sends no first token
    in time.
    ``max_wait_seconds`` is the limiter's acquire timeout, the longest wait a
    request can spend in that queue before it fails over anyway.
    """

    queue_enabled: bool
    max_wait_seconds: float
    offload_routes: list[OffloadRouteItem]


class UpdateOffloadRouteRequest(BaseModel):
    """Request payload for designating one model's offload route.

    The whole policy is replaced: leaving ``engine_queue_limit`` or
    ``max_input_tokens`` out clears it. Both are strict integers, so neither
    ``true`` nor ``"4"`` passes for one.
    """

    route_id: str = Field(..., min_length=1, max_length=512)
    wait_seconds: float = Field(..., gt=0, allow_inf_nan=False)
    engine_queue_limit: StrictInt | None = Field(default=None, ge=1)
    max_input_tokens: StrictInt | None = Field(default=None, ge=1)


# -- experiments (serving.config.experiments) ---------------------------------
#
# The models below carry types only. Each range, length and rule lives once, in
# the experiment's own dataclasses, and a value they refuse answers 400 with
# their reason.

#: The APIs an experiment can take requests from, as ``filters.surfaces`` names them.
ExperimentSurface = Literal["chat", "completions", "responses", "messages"]


class ExperimentTargetSpec(BaseModel):
    """Where an engine or a prompt variant sends the shadow.

    ``route``: the route ``route_id`` of ``model``, whatever its weight. Without
    a ``route_id`` (for an engine variant, only for a model other than the
    source), each shadow takes a weighted pick among that model's routes with a
    weight above 0. ``router``: ``model``'s own router picks, as for that
    model's own traffic; ``model`` must then be another model, one only
    administrators may use, whose routes share no endpoint id with a route
    users reach. A router target takes no Messages requests: that API is served
    without a router.
    """

    model_config = ConfigDict(extra="forbid")

    mode: Literal["route", "router"]
    model: str
    route_id: str | None = None


class ExperimentPromptEditSpec(BaseModel):
    """Text a prompt variant adds to one part of the shadow's prompt.

    ``at``: ``start`` or ``end`` of what that part already says. ``text``: 1 to
    2,000 characters, not only whitespace, added as written.
    """

    model_config = ConfigDict(extra="forbid")

    at: Literal["start", "end"]
    text: str


class ExperimentVariantSpec(BaseModel):
    """What the shadow changes: a kind, and that kind's fields.

    ``engine`` sends the shadow to ``target``; everything before the upstream
    call runs as it did for the user's request. ``prompt`` also adds text to
    the shadow's prompt: ``system`` to its system prompt, ``user`` to its last
    user message, at least one of them; an ``engine`` variant sets neither.
    Where each API keeps those parts is in ``docs/operator/experiments.md``.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal["engine", "prompt"]
    target: ExperimentTargetSpec
    system: ExperimentPromptEditSpec | None = None
    user: ExperimentPromptEditSpec | None = None


class ExperimentFiltersSpec(BaseModel):
    """Which sampled requests an experiment may run in shadow.

    ``surfaces`` names the APIs whose requests may: ``chat``, ``completions``,
    ``responses`` and ``messages``. Left out, it is every API the variant can
    serve: all four, or all but ``messages`` for a router target. An empty
    ``include_roles`` takes every role. ``research_consent_only`` takes only
    requests made after their user consented to research use. ``source``
    ``interactive`` leaves batch requests out.
    """

    model_config = ConfigDict(extra="forbid")

    include_roles: list[str] = Field(default_factory=list)
    exclude_roles: list[str] = Field(default_factory=list)
    exclude_users: list[str] = Field(default_factory=list)
    exclude_projects: list[str] = Field(default_factory=list)
    exclude_organizations: list[str] = Field(default_factory=list)
    research_consent_only: StrictBool = False
    stream: Literal["any", "stream", "non_stream"] = "any"
    source: Literal["interactive", "batch", "any"] = "interactive"
    max_prompt_chars: StrictInt | None = None
    surfaces: list[ExperimentSurface] | None = None


class ExperimentCapsSpec(BaseModel):
    """How much an experiment may run in shadow; ``null`` is no cap.

    ``max_in_flight`` counts the shadows one process runs at once. The daily
    caps count the shadows of the current UTC day across processes.
    """

    model_config = ConfigDict(extra="forbid")

    max_in_flight: StrictInt = 4
    daily_budget_usd: float | None = Field(default=10.0, allow_inf_nan=False)
    daily_requests: StrictInt | None = None
    timeout_s: float = Field(default=300.0, allow_inf_nan=False)


class SaveExperimentRequest(BaseModel):
    """Create or replace one experiment.

    ``expected_version`` is the version the edit started from, or ``null`` to
    create an experiment that does not exist yet; a save that lost a race
    answers 409. A ``null`` ``salt`` keeps the stored one (a new experiment gets
    a fresh one), and so does a ``null`` ``expires_at`` (a new experiment runs
    for 7 days). A save that runs more, or something else, than the stored
    experiment asks the signed-in administrator to confirm with ``password``.
    """

    model_config = ConfigDict(extra="forbid")

    expected_version: StrictInt | None = None
    name: str
    notes: str = ""
    source_model: str
    variant: ExperimentVariantSpec
    rate: float = Field(..., allow_inf_nan=False)
    sample_by: Literal["conversation", "caller", "request"] = "conversation"
    salt: str | None = None
    filters: ExperimentFiltersSpec = Field(default_factory=ExperimentFiltersSpec)
    caps: ExperimentCapsSpec = Field(default_factory=ExperimentCapsSpec)
    priority: Literal["lowest", "faithful"] = "lowest"
    store_text: StrictBool = False
    state: Literal["running", "stopped"] = "stopped"
    expires_at: datetime | None = None
    allow_shared_capacity: StrictBool = False
    password: str | None = None


class ExperimentSpend(BaseModel):
    """An experiment's shadows since the start of the current UTC day."""

    cost_usd: float
    copied: int


class ExperimentItem(BaseModel):
    """One experiment as stored, and what the gateway does with it now.

    ``active`` is whether this process runs the experiment's samples in shadow
    now; when it does not, ``inactive_reason`` says why: ``stopped``,
    ``expired``, ``experiments_disabled`` (the kill switch is off),
    ``variant_unavailable`` (``variant_problem`` says what is wrong with the
    variant) or ``snapshot_stale`` (this process has not read the experiments
    for a minute). ``shadow_endpoints`` are the endpoint ids a shadow may be
    sent to. ``applied_here`` is whether this process runs the stored version:
    another process's save reaches it within seconds. ``warnings`` name what an
    administrator should know before running it: ``new_upstream``,
    ``staging_target``, ``text_not_stored``, ``circuit_open`` and
    ``unpriced_target``. ``isolation_breaches`` counts, by kind, the writes of
    the experiment's shadows that this process's isolation guards stopped
    since it started (``api_log``, ``spend``, ``shared_spend``,
    ``response_save``, ``rejection``): a wiring fault to report, which each
    process also logs once per kind as ``experiment_isolation_breach``.
    """

    experiment_id: str
    name: str
    notes: str
    source_model: str
    variant: ExperimentVariantSpec
    rate: float
    sample_by: str
    salt: str
    filters: ExperimentFiltersSpec
    caps: ExperimentCapsSpec
    priority: str
    store_text: bool
    state: str
    expires_at: datetime
    allow_shared_capacity: bool
    version: int
    created_at: datetime | None = None
    created_by: str | None = None
    updated_at: datetime | None = None
    updated_by: str | None = None
    active: bool
    inactive_reason: str | None = None
    variant_problem: str | None = None
    warnings: list[str] = Field(default_factory=list)
    shadow_endpoints: list[str] = Field(default_factory=list)
    effective_max_in_flight: int
    applied_here: bool
    isolation_breaches: dict[str, int] = Field(default_factory=dict)
    spend_today: ExperimentSpend | None = None


class UnreadableExperiment(BaseModel):
    """A stored experiment this release cannot read. It never runs; delete it."""

    experiment_id: str
    reason: str
    updated_at: datetime | None = None
    updated_by: str | None = None


class ExperimentSettings(BaseModel):
    """The global experiment settings: the kill switch and two limits."""

    enabled: bool
    max_in_flight: int
    retention_days: int


class UpdateExperimentSettingsRequest(BaseModel):
    """Change some of the global experiment settings; a ``null`` one is left as it is.

    Turning experiments on, or raising a limit, asks the signed-in administrator
    to confirm with ``password``; turning them off or lowering one never does.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool | None = None
    max_in_flight: StrictInt | None = None
    retention_days: StrictInt | None = None
    password: str | None = None


class ExperimentLimits(BaseModel):
    """What an experiment may be set to, for the console's form."""

    max_experiments: int
    max_running_per_source: int
    default_expiry_days: int
    max_expiry_days: int
    max_in_flight: int
    shared_capacity_max_in_flight: int
    max_timeout_s: float
    text_storage_available: bool


class ListExperimentsResponse(BaseModel):
    """Every experiment, the global settings, and the experiments that cannot be read."""

    settings: ExperimentSettings
    snapshot_fresh: bool
    experiments: list[ExperimentItem]
    unreadable: list[UnreadableExperiment] = Field(default_factory=list)
    limits: ExperimentLimits


class DeleteExperimentResponse(BaseModel):
    """What a delete removed.

    ``results_deleted`` is false when the experiment had more results than one
    request deletes in time; the hourly retention job removes the rest.
    """

    experiment_id: str
    deleted: bool
    results_deleted: bool


class ExperimentArmStats(BaseModel):
    """One arm's distribution of a measurement."""

    n: int
    mean: float | None = None
    p50: float | None = None
    p90: float | None = None
    p99: float | None = None


class ExperimentDeltaStats(BaseModel):
    """The paired difference, shadow minus primary, over the samples both served."""

    n: int
    mean: float | None = None
    median: float | None = None
    ci95_low: float | None = None
    ci95_high: float | None = None


class ExperimentMetric(BaseModel):
    """One measurement compared arm against arm."""

    primary: ExperimentArmStats
    shadow: ExperimentArmStats
    delta: ExperimentDeltaStats


class ExperimentCounts(BaseModel):
    """How many samples the window holds, how many ran in shadow, and how many lack an arm."""

    sampled: int
    declined: int
    copied: int
    primary_missing: int
    shadow_missing: int


class ExperimentOutcomes(BaseModel):
    """The two-by-two table of the arms' outcomes, plus the aborted samples."""

    both_ok: int
    primary_ok_shadow_failed: int
    primary_failed_shadow_ok: int
    both_failed: int
    aborted: int


class ExperimentSuccess(BaseModel):
    """Each arm's success rate over the comparable samples, and the paired difference."""

    n: int
    primary_rate: float | None = None
    shadow_rate: float | None = None
    delta: float | None = None
    ci95_low: float | None = None
    ci95_high: float | None = None


class ExperimentAnswers(BaseModel):
    """How often the two answers were the same text, of the samples both served."""

    compared: int
    identical: int
    finish_reasons_differ: int


class ExperimentCost(BaseModel):
    """What each arm cost over the window (the shadows' cost was never charged)."""

    shadow_usd: float
    primary_usd: float


class ExperimentDeclineCount(BaseModel):
    """How many samples did not run in shadow for one reason."""

    reason: str | None = None
    count: int


class ExperimentStatusCount(BaseModel):
    """How many shadows ended one way."""

    status: str | None = None
    error_class: str | None = None
    count: int


class ExperimentBreakdownRow(BaseModel):
    """The samples of one value of a breakdown dimension."""

    key: str | None = None
    samples: int
    both_ok: int
    primary_failed: int
    shadow_failed: int
    declined: int
    latency_delta_ms: float | None = None
    ttft_delta_ms: float | None = None


class ExperimentBucket(BaseModel):
    """The samples of one time bucket."""

    start: datetime
    samples: int
    declined: int
    shadow_ok: int
    shadow_failed: int
    primary_failed: int
    both_ok: int
    primary_latency_p50: float | None = None
    shadow_latency_p50: float | None = None
    primary_ttft_p50: float | None = None
    shadow_ttft_p50: float | None = None


class ExperimentVersionCount(BaseModel):
    """How many samples of a window one version of the experiment took."""

    version: int
    samples: int
    first_at: datetime
    last_at: datetime


class ExperimentSummaryResponse(BaseModel):
    """The comparison of one experiment's two arms over a window.

    The window starts ``hours`` ago, or when the experiment was created if that
    is later, so an experiment id used again never shows an earlier
    experiment's samples. With ``version``, only the samples taken under that
    version count; ``versions`` lists every version the window holds samples
    of, newest first, whatever ``version`` is. ``generated_at`` says how old a
    cached summary is.
    """

    experiment_id: str
    version: int | None = None
    versions: list[ExperimentVersionCount] = Field(default_factory=list)
    hours: int
    since: datetime
    until: datetime
    bucket_seconds: int
    generated_at: datetime
    counts: ExperimentCounts
    outcomes: ExperimentOutcomes
    success: ExperimentSuccess
    metrics: dict[str, ExperimentMetric]
    answers: ExperimentAnswers
    cost: ExperimentCost
    declines: list[ExperimentDeclineCount]
    shadow_statuses: list[ExperimentStatusCount]
    breakdowns: dict[str, list[ExperimentBreakdownRow]]
    buckets: list[ExperimentBucket]


class ExperimentPrimaryArm(BaseModel):
    """What the primary did for one sample: the answer the user got."""

    status_code: int | None = None
    endpoint_id: str | None = None
    served_model_id: str | None = None
    latency_ms: int | None = None
    ttft_ms: int | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    reasoning_tokens: int | None = None
    cache_read_tokens: int | None = None
    cost_usd: float | None = None
    finish_reason: str | None = None
    error: str | None = None
    response_chars: int | None = None


class ExperimentShadowArm(ExperimentPrimaryArm):
    """What the shadow did for one sample; ``status`` is how it ended."""

    status: str | None = None
    error_class: str | None = None
    started_after_ms: int | None = None


class ExperimentSampleText(BaseModel):
    """The prompt and both answers, where the experiment and the deployment kept them."""

    prompt: str | None = None
    primary_response: str | None = None
    shadow_response: str | None = None


class ExperimentSample(BaseModel):
    """One sampled request, both arms side by side.

    ``shadow_request_id`` names the sample; ``primary_request_id`` is the id of
    the user's request in the request log, null until it is known.
    ``answers_identical`` compares the two answers' keyed hashes; it is null
    unless both arms answered. ``text`` is returned only by the single-sample
    endpoint; ``has_text`` says whether there is any.
    """

    id: int
    created_at: datetime
    experiment_version: int
    variant_kind: str
    shadow_request_id: str
    primary_request_id: str | None = None
    source_model: str
    surface: str
    stream: bool
    request_source: str | None = None
    user_id: str | None = None
    credential_owner_id: str | None = None
    role: str | None = None
    prompt_chars: int | None = None
    decline_reason: str | None = None
    target_mode: str | None = None
    target_model: str | None = None
    target_route_id: str | None = None
    primary: ExperimentPrimaryArm
    shadow: ExperimentShadowArm
    answers_identical: bool | None = None
    has_text: bool = False
    text: ExperimentSampleText | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ExperimentSamplesResponse(BaseModel):
    """A page of an experiment's samples, newest first; ``next_cursor`` fetches the next."""

    experiment_id: str
    samples: list[ExperimentSample]
    next_cursor: str | None = None


# Rebuild models to ensure forward references are resolved when imported via FastAPI
__all__ = [
    "APIKeyDetailResponse",
    "APIKeyDetailUsage",
    "APIKeyListItem",
    "AdminAnalyticsResponse",
    "AdminHistogramBucket",
    "AdminMetricDistribution",
    "AdminPerformanceMetricsResponse",
    "AdminPerformanceMetricsWindow",
    "AdminProviderQuotasResponse",
    "AdminRecentRequestContentResponse",
    "AdminRecentRequestItem",
    "AdminRecentRequestsResponse",
    "AdminRequestMetricsBucket",
    "AdminRequestMetricsResponse",
    "AdminRequestMetricsWindow",
    "AdminRequestOffloadGroup",
    "AdminRequestOffloadsResponse",
    "AdminRequestPerfBreakdownResponse",
    "AdminRequestPerfDistribution",
    "AdminRequestPerfGroup",
    "AdminRequestPerfTrendBucket",
    "AdminRequestPerfTrendResponse",
    "AdminRequestPerfTrendSeries",
    "AdminTtftScatterModel",
    "AdminTtftScatterPoint",
    "AdminTtftScatterResponse",
    "AnalyticsBreakdownEntry",
    "AnalyticsUserEntry",
    "ApproveUserRequest",
    "ApproveUserResponse",
    "AuditLogEntry",
    "BatchApproveSkippedUser",
    "BatchApproveUsersRequest",
    "BatchApproveUsersResponse",
    "BatchApprovedUser",
    "BatchModelLimitItem",
    "BulkUserCostHistoryResponse",
    "CreateAPIKeyRequest",
    "CreateAPIKeyResponse",
    "CreateProviderDefinitionRequest",
    "CreateProviderRouteModelRequest",
    "CreateProviderRouteRequest",
    "DeleteExperimentResponse",
    "DeleteProviderDefinitionResponse",
    "DeleteUserRequest",
    "DeleteUserResponse",
    "ExperimentAnswers",
    "ExperimentArmStats",
    "ExperimentBreakdownRow",
    "ExperimentBucket",
    "ExperimentCapsSpec",
    "ExperimentCost",
    "ExperimentCounts",
    "ExperimentDeclineCount",
    "ExperimentDeltaStats",
    "ExperimentFiltersSpec",
    "ExperimentItem",
    "ExperimentLimits",
    "ExperimentMetric",
    "ExperimentOutcomes",
    "ExperimentPrimaryArm",
    "ExperimentPromptEditSpec",
    "ExperimentSample",
    "ExperimentSampleText",
    "ExperimentSamplesResponse",
    "ExperimentSettings",
    "ExperimentShadowArm",
    "ExperimentSpend",
    "ExperimentStatusCount",
    "ExperimentSuccess",
    "ExperimentTargetSpec",
    "ExperimentVariantSpec",
    "ExperimentVersionCount",
    "HardDeleteUserRequest",
    "HardDeleteUserResponse",
    "ListAPIKeysResponse",
    "ListAllProviderRoutesResponse",
    "ListAllRouteWeightsResponse",
    "ListAuditActionsResponse",
    "ListAuditLogResponse",
    "ListBatchModelLimitsResponse",
    "ListExperimentsResponse",
    "ListModelVisibilityResponse",
    "ListOffloadRoutesResponse",
    "ListOpenRouterProviderOptionsResponse",
    "ListProviderApiKeyProvidersResponse",
    "ListProviderDefinitionsResponse",
    "ListProviderRoutesResponse",
    "ListRouteWeightsResponse",
    "ListRoutewiseModelSettingsResponse",
    "ListRoutewiseProbeSamplesResponse",
    "ListRoutewiseSettingsResponse",
    "ListSettingsResponse",
    "ListSignupAllowedDomainsResponse",
    "ListUsersResponse",
    "ModelOffloadRouteResponse",
    "ModelVisibilityItem",
    "NimbusDecisionBucket",
    "NimbusDecisionsResponse",
    "OffloadRouteItem",
    "OpenRouterProviderOption",
    "ProbeProviderDefinitionRequest",
    "ProbeProviderDefinitionResponse",
    "ProviderDefinitionItem",
    "ProviderErrorTypeRow",
    "ProviderObservabilityBucket",
    "ProviderObservabilityResponse",
    "ProviderObservabilityTotals",
    "ProviderObservabilityWindow",
    "ProviderQuotaResult",
    "ProviderQuotaUsage",
    "ProviderRouteApiKeyRef",
    "ProviderRouteItem",
    "ProviderRouteOption",
    "RejectUserRequest",
    "RejectUserResponse",
    "ResumeUserRequest",
    "ResumeUserResponse",
    "RevokeAPIKeyResponse",
    "RouteWeightItem",
    "RoutewiseDecisionBucket",
    "RoutewiseDecisionBucketHedge",
    "RoutewiseDecisionsResponse",
    "RoutewiseHedgeSummary",
    "RoutewiseProbeRunResult",
    "RoutewiseProbeSampleItem",
    "RoutewiseSelectionShareItem",
    "RoutewiseSettingItem",
    "RunRoutewiseProbeRequest",
    "RunRoutewiseProbeResponse",
    "RuntimeSettingItem",
    "SaveExperimentRequest",
    "SparklineBucket",
    "StatusCounts",
    "SummaryCard",
    "SummaryUserItem",
    "UnreadableExperiment",
    "UpdateAPIKeyRequest",
    "UpdateAPIKeyResponse",
    "UpdateBatchModelLimitRequest",
    "UpdateExperimentSettingsRequest",
    "UpdateModelVisibilityRequest",
    "UpdateOffloadRouteRequest",
    "UpdateProviderDefinitionRequest",
    "UpdateProviderRouteRequest",
    "UpdateProviderRouteStrategyRequest",
    "UpdateRouteWeightRequest",
    "UpdateSettingRequest",
    "UpdateUserRequest",
    "UpdateUserResponse",
    "UpstreamConcurrencyBucket",
    "UpstreamConcurrencyConfig",
    "UpstreamConcurrencyResponse",
    "UserCostHistoryPoint",
    "UserCostHistoryResponse",
    "UserDetailResponse",
    "UserListItem",
    "UsersSummaryResponse",
    "VerifyProviderApiKeyRequest",
    "VerifyProviderApiKeyResponse",
    "VerifyProviderRouteResponse",
]


# ── Broadcast Email Schemas ────────────────────────────────────────────────


class BroadcastPreviewRequest(MoneyInput):
    template_key: str | None = None
    template_vars: dict = Field(default_factory=dict)
    subject: str = Field("", description="Required when template_key is None")
    body_html: str = Field("", description="Required when template_key is None")
    body_text: str = Field("", description="Required when template_key is None")
    body_markdown: str = Field(
        "",
        description=(
            "Markdown source for custom body; rendered to HTML server-side. "
            "Takes precedence over body_html when set."
        ),
    )
    # Empty arrays would silently match zero users (postgres ANY('{}') is always
    # false), which is confusing for admins. Require at least one role and one
    # status — admin must opt in to who receives the broadcast.
    target_roles: list[str] = Field(..., min_length=1)
    target_statuses: list[str] = Field(..., min_length=1)
    # Optional spend gate: when set, restrict recipients to users whose total
    # cost today (UTC) is strictly greater than this many USD. None means no
    # spend filter (the default).
    min_spend_today_usd: Decimal | None = Field(
        None,
        ge=0,
        description="Only include users who have spent more than this many USD today (UTC).",
    )

    min_spend_today: Decimal | None = Field(default=None, ge=0, exclude=True)


class BroadcastPreviewResponse(BaseModel):
    recipient_count: int
    rendered_subject: str
    rendered_body_html: str
    rendered_body_text: str


class CreateBroadcastRequest(BroadcastPreviewRequest):
    scheduled_at: datetime | None = None


class CreateBroadcastResponse(BaseModel):
    id: str
    status: str
    recipient_count: int
    scheduled_at: datetime | None


class BroadcastListItem(BaseModel):
    id: str
    subject: str
    status: str
    recipient_count: int
    scheduled_at: datetime | None
    sent_at: datetime | None
    created_by: str
    created_at: datetime


class ListBroadcastsResponse(BaseModel):
    total: int
    broadcasts: list[BroadcastListItem]


class BroadcastRecipientItem(BaseModel):
    user_id: str
    email: str | None
    status: str
    error: str | None
    sent_at: datetime | None


class BroadcastDetailResponse(BaseModel):
    broadcast: BroadcastListItem
    recipients: list[BroadcastRecipientItem]
    total_recipients: int


# ============================================================
# Provider Performance (admin /admin/api/provider-stats)
# ============================================================


class ProviderStatsRow(BaseModel):
    hour_bucket: datetime
    provider: str
    model_id: str

    request_count: int
    error_count: int
    stream_count: int

    ttft_p50_ms: int | None = None
    ttft_p95_ms: int | None = None
    ttft_p99_ms: int | None = None

    latency_p50_ms: int | None = None
    latency_p95_ms: int | None = None
    latency_p99_ms: int | None = None

    throughput_avg_tps: float | None = None
    throughput_p50_tps: float | None = None
    throughput_p95_tps: float | None = None

    prompt_tokens_avg: float | None = None
    completion_tokens_avg: float | None = None
    total_completion_tokens: int
    total_prompt_tokens: int | None = None
    total_reasoning_tokens: int | None = None


class ProviderModelPair(BaseModel):
    provider: str
    model_id: str


class ProviderStatsResponse(BaseModel):
    rows: list[ProviderStatsRow]
    # `providers`/`models`/`pairs` span the full retained table (last 30
    # days), so the dropdowns stay populated even when the selected range
    # has no rows.
    providers: list[str]
    models: list[str]
    pairs: list[ProviderModelPair]
    # Providers that actually have rows inside the selected [from, to)
    # window. The UI prefers one of these as the default selection so the
    # tab doesn't render empty on load when a retention-only provider sorts
    # first.
    window_providers: list[str]
    # Provider label -> human-readable name, for labels the gateway can name.
    # Sparse: historical labels no longer in models.yaml are absent, and the
    # UI shows the raw label for those.
    provider_display_names: dict[str, str] = Field(default_factory=dict)


class ProviderObservabilityWindow(BaseModel):
    """Time window for provider-scoped error/cache stats."""

    from_: datetime = Field(alias="from")
    to: datetime

    model_config = {"populate_by_name": True}


class ProviderObservabilityTotals(BaseModel):
    """Provider-scoped request, error, and prompt-cache totals."""

    request_count: int
    error_count: int
    rate_limited_count: int
    timeout_count: int
    server_error_count: int
    cache_eligible_count: int
    cache_hit_count: int
    input_tokens: int
    cache_eligible_input_tokens: int = 0
    cache_read_tokens: int
    cache_write_tokens: int


class ProviderObservabilityBucket(BaseModel):
    """One time bucket for provider observability trends."""

    start_time: datetime
    request_count: int
    error_count: int
    cache_eligible_count: int
    cache_hit_count: int
    cache_read_tokens: int
    input_tokens: int
    cache_eligible_input_tokens: int = 0


class ProviderErrorTypeRow(BaseModel):
    """Count of one derived error type."""

    error_type: str
    count: int
    fraction: float


class ProviderObservabilityResponse(BaseModel):
    """Provider-scoped error and prompt-cache stats from api_logs."""

    provider: str
    provider_display_name: str | None = None
    window: ProviderObservabilityWindow
    bucket_minutes: int
    totals: ProviderObservabilityTotals
    buckets: list[ProviderObservabilityBucket]
    error_types: list[ProviderErrorTypeRow]


# ============================================================
# Provider Token Usage (per-provider, per-model token totals over a
# selectable hourly window). Powers the admin "Token Usage" tab.
# ============================================================


class ProviderTokenUsageRow(MoneyResponse):  # type: ignore[no-any-unimported]
    provider: str
    provider_display_name: str | None = None
    model_id: str
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    reasoning_tokens: int
    cost_usd: float
    request_count: int

    cost: float | None = None


class ProviderTokenUsageTotals(MoneyResponse):  # type: ignore[no-any-unimported]
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    reasoning_tokens: int
    cost_usd: float
    request_count: int

    cost: float | None = None


class ProviderTokenUsageWindow(BaseModel):  # type: ignore[no-any-unimported]
    from_: datetime = Field(alias="from")
    to: datetime

    model_config = {"populate_by_name": True}


class ProviderTokenUsageResponse(BaseModel):  # type: ignore[no-any-unimported]
    range: Literal["1h", "24h", "7d", "30d"]
    window: ProviderTokenUsageWindow
    refreshed_at: datetime
    rows: list[ProviderTokenUsageRow]
    totals: ProviderTokenUsageTotals


# ---------------------------------------------------------------------------
# Signup domain allowlist
# ---------------------------------------------------------------------------


class SignupAllowedDomain(BaseModel):  # type: ignore[no-any-unimported]
    """Single allowlist entry returned by the admin API."""

    domain: str
    is_wildcard: bool
    created_at: datetime | None = None
    created_by: str | None = None
    created_by_email: str | None = None


class ListSignupAllowedDomainsResponse(BaseModel):  # type: ignore[no-any-unimported]
    """List response for ``GET /admin/signup-domains``."""

    domains: list[SignupAllowedDomain]


class AddSignupAllowedDomainRequest(BaseModel):  # type: ignore[no-any-unimported]
    """Request body for ``POST /admin/signup-domains``."""

    domain: str = Field(..., min_length=1, max_length=255)
    #: The signed-in administrator's password: the allowlist decides who signs up.
    password: str | None = Field(None, max_length=1024)


class RemoveSignupAllowedDomainRequest(BaseModel):  # type: ignore[no-any-unimported]
    """Optional request body for ``DELETE /admin/signup-domains/{domain}``."""

    #: The signed-in administrator's password: the allowlist decides who signs up.
    password: str | None = Field(None, max_length=1024)


# ---------------------------------------------------------------------------
# Provider API keys (admin-managed runtime credentials)
# ---------------------------------------------------------------------------


#: The longest name a provider can be given in the registry, built-in or custom.
PROVIDER_DISPLAY_NAME_MAX_LENGTH = 120


class ProviderDefinitionItem(BaseModel):  # type: ignore[no-any-unimported]
    """Provider registry row for the admin Providers overview.

    ``serves_without_key`` is true for a custom provider created without a key
    and never given one since, whose routes are built without a key and send
    no ``Authorization`` header.
    """

    provider: str
    display_name: str
    adapter_kind: str
    default_base_url: str
    source: Literal["built_in", "custom"]
    status: str = "active"
    keys_count: int = 0
    models_count: int = 0
    serves_without_key: bool = False
    created_at: datetime | None = None
    updated_at: datetime | None = None


class ListProviderDefinitionsResponse(BaseModel):  # type: ignore[no-any-unimported]
    """Response for ``GET /admin/provider-definitions``."""

    providers: list[ProviderDefinitionItem]
    adapter_kinds: list[str] = ["openai_compat"]


class ProbeProviderDefinitionRequest(BaseModel):  # type: ignore[no-any-unimported]
    """Request body for probing a custom OpenAI-compatible provider.

    ``api_key`` is optional: a self-hosted engine started without one (vLLM or
    SGLang without ``--api-key``, Ollama) is probed without an
    ``Authorization`` header.
    """

    default_base_url: str = Field(..., min_length=1, max_length=2048)
    api_key: str | None = Field(None, max_length=4096)
    probe_model_id: str = Field(..., min_length=1, max_length=512)


class ProbeProviderDefinitionResponse(BaseModel):  # type: ignore[no-any-unimported]
    """Response for provider compatibility probe."""

    ok: bool = True
    streaming: bool = True
    first_event_ttft_ms: float | None = None
    first_content_ttft_ms: float | None = None
    preview: str | None = None


class DiscoverProviderModelsRequest(BaseModel):  # type: ignore[no-any-unimported]
    """Request body for ``POST /admin/provider-definitions/discover``.

    The server's Base URL and the key the administrator typed for it, if it
    takes one. No stored key is ever sent with it.
    """

    default_base_url: str = Field(..., min_length=1, max_length=2048)
    api_key: str | None = Field(None, max_length=4096)


class DiscoveredProviderModel(BaseModel):  # type: ignore[no-any-unimported]
    """One model a server lists at ``GET <Base URL>/models``.

    ``context_length`` is the context window the server reports for it (vLLM
    and SGLang's ``max_model_len``, llama-server's ``meta.n_ctx``; a LoRA
    adapter listed without one takes its base model's), or None when it
    reports none.
    """

    id: str
    owned_by: str | None = None
    context_length: int | None = None


class DiscoverProviderModelsResponse(BaseModel):  # type: ignore[no-any-unimported]
    """The models a server serves, as its model list names them.

    ``base_url`` is the Base URL as the gateway read it (a scheme added when it
    had none). ``truncated`` says the list held more models than are returned.
    """

    base_url: str
    models: list[DiscoveredProviderModel]
    truncated: bool = False


class CreateProviderDefinitionRequest(BaseModel):  # type: ignore[no-any-unimported]
    """Request body for creating an admin-managed custom provider.

    Without an ``api_key`` (absent, null or blank) the provider is stored with
    no key: a server that takes none, whose routes send no ``Authorization``
    header until a key is added on the Keys tab.
    """

    provider: str = Field(..., min_length=1, max_length=64)
    display_name: str = Field(..., min_length=1, max_length=PROVIDER_DISPLAY_NAME_MAX_LENGTH)
    adapter_kind: Literal["openai_compat"] = "openai_compat"
    default_base_url: str = Field(..., min_length=1, max_length=2048)
    api_key: str | None = Field(None, max_length=4096)
    api_key_label: str | None = Field(None, max_length=255)
    probe_model_id: str = Field(..., min_length=1, max_length=512)
    #: The signed-in administrator's password, confirming the new provider: its
    #: Base URL receives the requests routed to it and the key stored for it.
    #: Empty when an authenticator code or a fresh single sign-on confirms
    #: instead.
    password: str | None = Field(None, max_length=1024)


class UpdateProviderDefinitionRequest(BaseModel):  # type: ignore[no-any-unimported]
    """Request body for updating an admin-managed provider definition."""

    display_name: str | None = Field(
        None, min_length=1, max_length=PROVIDER_DISPLAY_NAME_MAX_LENGTH
    )
    default_base_url: str | None = Field(None, min_length=1, max_length=2048)
    #: The key a new Base URL is probed with, and ``probe_model_id`` the model;
    #: neither is stored. A server that takes no key is probed without one.
    api_key: str | None = Field(None, min_length=1, max_length=4096)
    probe_model_id: str | None = Field(None, min_length=1, max_length=512)
    #: The signed-in administrator's password, confirming a new Base URL; empty
    #: when an authenticator code or a fresh single sign-on confirms instead.
    password: str | None = Field(None, max_length=1024)


class DeleteProviderDefinitionRequest(BaseModel):  # type: ignore[no-any-unimported]
    """Optional request body for ``DELETE /admin/provider-definitions/{provider}``."""

    #: The signed-in administrator's password, confirming that a built-in
    #: provider leaves the model catalog; empty when an authenticator code or a
    #: fresh single sign-on confirms instead. Deleting a custom provider needs
    #: none.
    password: str | None = Field(None, max_length=1024)


class DeleteProviderDefinitionResponse(BaseModel):  # type: ignore[no-any-unimported]
    """Response for deleting or disabling a provider definition."""

    provider: str
    deleted_keys: int
    # Catalog entries a built-in provider's deletion removed; always zero for
    # a custom provider, whose deletion touches no catalog.
    removed_routes: int = 0
    removed_models: int = 0


class ProviderApiKeyItem(BaseModel):  # type: ignore[no-any-unimported]
    """Single masked provider API key row in the admin list view."""

    id: str | None = Field(
        None,
        description="Row id (None for env-var-sourced entries)",
    )
    provider: str
    key_prefix: str
    label: str | None = None
    source: Literal["env", "db"]
    status: str = "active"
    created_at: datetime | None = None
    min_role: Literal["free", "pro", "internal", "admin"] = Field(
        "free",
        description=(
            "Lowest user role allowed to spend this key, as currently enforced. "
            "'free' means every tier shares it; anything higher reserves it for that "
            "tier and above. When two sources declare tiers for the same credential "
            "the strictest one is reported, because that is the one in force."
        ),
    )
    declared_min_role: Literal["free", "pro", "internal", "admin"] = Field(
        "free",
        description=(
            "The tier *this record* declares, which is what editing it changes. "
            "Differs from 'min_role' only when another record declares a stricter "
            "tier for the same credential — another row with the same key, or an env "
            "reservation for it — since the pool holds one entry per credential and "
            "enforces the strictest declaration."
        ),
    )
    reservation_only: bool = Field(
        False,
        description=(
            "True for an env entry listed solely to expose its tier reservation, "
            "because an active DB row holds the same credential. Only the tier is "
            "editable on such an entry: the DB row is what enables, disables or "
            "deletes the key, and disabling the env side would tombstone a hash "
            "while the key kept serving from that row."
        ),
    )


class ListProviderApiKeysResponse(BaseModel):  # type: ignore[no-any-unimported]
    """Response for ``GET /admin/provider-keys``."""

    provider: str | None = None
    keys: list[ProviderApiKeyItem]


class ListProviderApiKeyProvidersResponse(BaseModel):  # type: ignore[no-any-unimported]
    """Response for listing providers that can accept runtime API keys."""

    providers: list[str]
    # Those of ``providers`` that serve without a key now: custom providers
    # recorded as taking none, which have no key. Adding one ends that for good.
    serves_without_key: list[str] = Field(default_factory=list)


class AddProviderApiKeyRequest(BaseModel):  # type: ignore[no-any-unimported]
    """Request body for ``POST /admin/provider-keys``."""

    provider: str = Field(..., min_length=1, max_length=64)
    api_key: str = Field(..., min_length=1, max_length=4096)
    label: str | None = Field(None, max_length=255)
    min_role: Literal["free", "pro", "internal", "admin"] = Field(
        "free",
        description=(
            "Reserve this key for the given role and above. Default 'free' keeps "
            "it shared by every tier."
        ),
    )


class VerifyProviderApiKeyRequest(BaseModel):  # type: ignore[no-any-unimported]
    """Request body for dry-run provider API key verification."""

    provider: str = Field(..., min_length=1, max_length=64)
    api_key: str = Field(..., min_length=1, max_length=4096)


class DisableProviderEnvKeyRequest(BaseModel):  # type: ignore[no-any-unimported]
    """Request body for disabling an env-sourced provider API key."""

    provider: str = Field(..., min_length=1, max_length=64)
    env_key_id: str = Field(..., min_length=1, max_length=128)


class AddProviderApiKeyResponse(BaseModel):  # type: ignore[no-any-unimported]
    """Response for ``POST /admin/provider-keys``."""

    key: ProviderApiKeyItem
    pools_updated: int = Field(
        ...,
        description="Number of in-process key pools the new key was injected into",
    )


class DeleteProviderApiKeyResponse(BaseModel):  # type: ignore[no-any-unimported]
    """Response for ``DELETE /admin/provider-keys/{id}``."""

    id: str
    provider: str
    pools_updated: int


class DisableProviderEnvKeyResponse(BaseModel):  # type: ignore[no-any-unimported]
    """Response for ``POST /admin/provider-keys/disable-env``."""

    id: str
    provider: str
    pools_updated: int


class EnableProviderEnvKeyRequest(BaseModel):  # type: ignore[no-any-unimported]
    """Request body for re-enabling a disabled env-sourced provider API key."""

    provider: str = Field(..., min_length=1, max_length=64)
    env_key_id: str = Field(..., min_length=1, max_length=128)


class EnableProviderEnvKeyResponse(BaseModel):  # type: ignore[no-any-unimported]
    """Response for ``POST /admin/provider-keys/enable-env``."""

    id: str
    provider: str
    pools_updated: int


class RemoveProviderEnvKeyRequest(BaseModel):  # type: ignore[no-any-unimported]
    """Request body for removing an env-sourced provider API key.

    Same addressing as disable: the key has no row id of its own.
    """

    provider: str = Field(..., min_length=1, max_length=64)
    env_key_id: str = Field(..., min_length=1, max_length=128)


class RemoveProviderEnvKeyResponse(BaseModel):  # type: ignore[no-any-unimported]
    """Response for ``POST /admin/provider-keys/remove-env``."""

    id: str
    provider: str
    pools_updated: int
    cleared_settings: list[str] = Field(
        default_factory=list,
        description=("Setting names whose saved value was cleared. Never includes secret values."),
    )


class SetProviderApiKeyStatusResponse(BaseModel):  # type: ignore[no-any-unimported]
    """Response for enabling/disabling a DB-sourced provider API key."""

    id: str
    provider: str
    status: Literal["active", "disabled"]
    pools_updated: int


class SetProviderApiKeyMinRoleRequest(BaseModel):  # type: ignore[no-any-unimported]
    """Request body for ``POST /admin/provider-keys/{id}/min-role``."""

    min_role: Literal["free", "pro", "internal", "admin"]
    #: The signed-in administrator's password: which roles a key serves is confirmed.
    password: str | None = Field(None, max_length=1024)


class SetProviderEnvKeyMinRoleRequest(BaseModel):  # type: ignore[no-any-unimported]
    """Request body for ``POST /admin/provider-keys/min-role-env``.

    Env keys are addressed by ``provider`` + ``env_key_id`` (as with the
    disable/enable-env endpoints) because they have no row id of their own.
    """

    provider: str = Field(..., min_length=1, max_length=64)
    env_key_id: str = Field(..., min_length=1, max_length=128)
    min_role: Literal["free", "pro", "internal", "admin"]
    #: The signed-in administrator's password: which roles a key serves is confirmed.
    password: str | None = Field(None, max_length=1024)


class SetProviderApiKeyMinRoleResponse(BaseModel):  # type: ignore[no-any-unimported]
    """Response for re-tiering a DB-sourced provider API key."""

    id: str
    provider: str
    min_role: Literal["free", "pro", "internal", "admin"]
    pools_updated: int = Field(
        ...,
        description=(
            "Number of in-process key pools holding this key, each of which now "
            "enforces the resolved tier. 0 means the key is not in rotation right "
            "now (disabled, or its env var is gone) — the reservation is stored and "
            "applies when it returns. Deliberately not a count of pools whose tier "
            "*changed*: re-applying the tier a key already has is a no-op, and "
            "reporting 0 for it would read as 'not in rotation'."
        ),
    )


class ProviderKeyByRefRequest(BaseModel):  # type: ignore[no-any-unimported]
    """Request body for the by-ref provider key enable/disable endpoints.

    ``key_ref`` is the opaque handle carried on ``ProviderQuotaResult.key_ref``
    so the quota dashboard can toggle one key without knowing whether it came
    from the DB or the environment.
    """

    provider: str = Field(..., min_length=1, max_length=64)
    key_ref: str = Field(..., min_length=1, max_length=128)


class ProviderKeyByRefResponse(BaseModel):  # type: ignore[no-any-unimported]
    """Response for ``POST /admin/provider-keys/by-ref/{disable,enable}``."""

    provider: str
    key_ref: str
    source: Literal["db", "env"]
    status: Literal["active", "disabled"]
    pools_updated: int


class VerifyProviderApiKeyResponse(BaseModel):  # type: ignore[no-any-unimported]
    """Response for ``POST /admin/provider-keys/verify``."""

    ok: bool = True


# ============================================================
# Site Updates (homepage announcements / banner)
# ============================================================

# Where an update renders on the public homepage. ``feed`` entries appear in
# the chronological "Updates" section; ``banner`` entries surface as the single
# dismissible notice at the top of the page (only the newest published one).
SiteUpdatePlacement = Literal["feed", "banner"]


def _validate_link_url(v: str | None) -> str | None:
    """Restrict ``link_url`` to http(s) so it is safe to render as an href.

    The homepage renders ``link_url`` directly inside ``<a href=...>`` on a
    public, unauthenticated page, bypassing react-markdown's URL sanitization.
    Enforcing the scheme here blocks stored-XSS vectors such as
    ``javascript:`` and ``data:`` regardless of which client renders the value.
    Empty/whitespace-only strings normalize to ``None``.
    """
    if v is None:
        return None
    cleaned = v.strip()
    if not cleaned:
        return None
    if not (cleaned.lower().startswith("http://") or cleaned.lower().startswith("https://")):
        raise ValueError("link_url must start with http:// or https://")
    return cleaned


class SiteUpdateItem(BaseModel):  # type: ignore[no-any-unimported]
    """A single site update as returned by the admin endpoints."""

    id: str
    title: str
    body: str
    placement: SiteUpdatePlacement
    published: bool
    link_url: str | None
    link_label: str | None
    created_by: str
    created_at: datetime
    updated_at: datetime


class ListSiteUpdatesResponse(BaseModel):  # type: ignore[no-any-unimported]
    """Response for ``GET /admin/site-updates``."""

    total: int
    updates: list[SiteUpdateItem]


class CreateSiteUpdateRequest(BaseModel):  # type: ignore[no-any-unimported]
    """Request payload for ``POST /admin/site-updates``."""

    title: str = Field(..., min_length=1, max_length=200)
    body: str = Field("", description="Markdown body rendered on the homepage")
    placement: SiteUpdatePlacement = "feed"
    published: bool = True
    link_url: str | None = Field(None, max_length=2000)
    link_label: str | None = Field(None, max_length=80)

    @field_validator("link_url")
    @classmethod
    def _check_link_url(cls, v: str | None) -> str | None:
        return _validate_link_url(v)


class UpdateSiteUpdateRequest(BaseModel):  # type: ignore[no-any-unimported]
    """Request payload for ``PATCH /admin/site-updates/{id}`` (all optional)."""

    title: str | None = Field(None, min_length=1, max_length=200)
    body: str | None = None
    placement: SiteUpdatePlacement | None = None
    published: bool | None = None
    link_url: str | None = Field(None, max_length=2000)
    link_label: str | None = Field(None, max_length=80)

    # NOT NULL columns: reject an explicit ``null`` (only runs when the field is
    # present in the payload, so omitting it for a partial update is still fine).
    # Without this, ``{"body": null}`` would pass validation and then violate the
    # NOT NULL constraint at write time (500 instead of 422).
    @field_validator("title", "body", "placement", "published")
    @classmethod
    def _reject_null(cls, v: Any) -> Any:
        if v is None:
            raise ValueError("value cannot be null")
        return v

    @field_validator("link_url")
    @classmethod
    def _check_link_url(cls, v: str | None) -> str | None:
        return _validate_link_url(v)


class PublicSiteUpdate(BaseModel):  # type: ignore[no-any-unimported]
    """A published update as exposed on the public homepage endpoint."""

    id: str
    title: str
    body: str
    link_url: str | None
    link_label: str | None
    created_at: datetime


class PublicSiteUpdatesResponse(BaseModel):  # type: ignore[no-any-unimported]
    """Response for the public ``GET /site-updates`` endpoint."""

    banner: PublicSiteUpdate | None
    updates: list[PublicSiteUpdate]


class AuthBlockItem(BaseModel):  # type: ignore[no-any-unimported]
    """One source bucket the auth-failure blocklist is currently refusing."""

    ip_bucket: str = Field(
        ...,
        description=(
            "The bucket being refused: a full IPv4 address, or the /64 network an "
            "IPv6 source was collapsed onto."
        ),
    )
    blocked_until: datetime = Field(..., description="When the block lapses (UTC).")
    retry_after_sec: int = Field(
        ...,
        description="Seconds until it lapses -- the same value sent as Retry-After.",
    )


class ListAuthBlocksResponse(BaseModel):  # type: ignore[no-any-unimported]
    """Response payload for listing active auth-failure blocks."""

    blocks: list[AuthBlockItem]
    enabled: bool = Field(
        ...,
        description=(
            "Whether auth-failure blocking is on. When false, `blocks` is empty "
            "because nothing is being enforced."
        ),
    )
    process_scoped: bool = Field(
        True,
        description=(
            "Always true: the blocklist is per-process in-memory state, so this is "
            "the answering worker's view. On a multi-worker deployment other "
            "workers hold their own counts and blocks."
        ),
    )


class ClearAuthBlockRequest(BaseModel):  # type: ignore[no-any-unimported]
    """Ask the answering worker to lift one active auth-failure block."""

    ip: str = Field(
        ...,
        min_length=1,
        max_length=64,
        description=(
            "A raw client address, or a bucket key exactly as a listing or an "
            "`auth_ip_blocked` log record showed it (e.g. `2001:db8::/64`)."
        ),
    )


class ClearAuthBlockResponse(BaseModel):  # type: ignore[no-any-unimported]
    """Outcome of a clear request."""

    ip_bucket: str = Field(..., description="The bucket the request resolved to.")
    cleared: bool = Field(
        ...,
        description=(
            "True when an active block was lifted. False when there was nothing to "
            "lift -- already lapsed, never blocked, or blocking is disabled. Any "
            "counted-but-not-yet-blocking failure history for the bucket is "
            "discarded either way."
        ),
    )


class UnlinkSsoIdentityRequest(BaseModel):
    """Remove a single sign-on identity from a user's account.

    ``password`` is the signed-in administrator's own.
    """

    password: str | None = Field(default=None, max_length=1024)


class UnlinkSsoIdentityResponse(BaseModel):
    """Result of removing a single sign-on identity from a user's account."""

    user_id: str
    message: str


# ========================================
# User tags (serving.user_tags)
# ========================================

#: The most an amount may be: NUMERIC(20, 8) holds twelve integer digits.
_USER_TAG_MAX_AMOUNT = Decimal("999999999999")

#: The most model ids one allowlist holds.
_USER_TAG_MAX_ALLOWED_MODELS = 1000

#: The most accounts one request adds.
_USER_TAG_MAX_MEMBERS_PER_ADD = 1000

UserTagMemberSource = Literal["manual", "auto", "dismissed"]


# ── schemas ──────────────────────────────────────────────────────────────────


class UserTagItem(BaseModel):
    """One tag: what it is, the limits it holds its members to, its rule, its members."""

    name: str
    description: str
    system: bool = Field(description="Shipped with the gateway; cannot be deleted")
    quota_daily_cost: Decimal | None = Field(
        None, description="Daily cost quota for each member, in `currency`; null sets none"
    )
    quota_monthly_cost: Decimal | None = Field(
        None, description="Monthly cost quota for each member, in `currency`; null sets none"
    )
    currency: Currency
    max_concurrent_requests: int | None = Field(
        None, description="Concurrent requests each member may have in flight; null sets none"
    )
    allowed_models: list[str] | None = Field(
        None, description="The only models members may use; null allows every model"
    )
    auto_enabled: bool
    auto_window_hours: int
    auto_min_active_hours: int
    amounts_need_review: bool = Field(
        False,
        description="An amount was saved in a currency the ledger has no rate for; "
        "it is enforced as 0 until re-entered",
    )
    manual_members: int = 0
    auto_members: int = 0
    dismissed_members: int = 0
    created_at: datetime
    updated_at: datetime


class ListUserTagsResponse(BaseModel):
    """Every tag, built-in first."""

    tags: list[UserTagItem]
    currency: Currency


class UserTagWriteFields(BaseModel):
    """What an administrator may set on a tag. On an update, only what is sent changes."""

    description: str | None = Field(None, max_length=500)
    quota_daily_cost: Decimal | None = Field(None, ge=0, le=_USER_TAG_MAX_AMOUNT)
    quota_monthly_cost: Decimal | None = Field(None, ge=0, le=_USER_TAG_MAX_AMOUNT)
    currency: Currency | None = Field(
        None, description="The currency the amounts were read in; required with an amount"
    )
    max_concurrent_requests: int | None = Field(None, ge=1, le=100_000)
    allowed_models: list[str] | None = Field(
        None, min_length=1, max_length=_USER_TAG_MAX_ALLOWED_MODELS
    )
    auto_enabled: bool | None = None
    auto_window_hours: int | None = Field(None, ge=1, le=USER_TAG_MAX_WINDOW_HOURS)
    auto_min_active_hours: int | None = Field(None, ge=1, le=USER_TAG_MAX_WINDOW_HOURS)


class CreateUserTagRequest(UserTagWriteFields):
    """A new tag. Unset limits set none; the rule is off unless enabled."""

    name: str = Field(..., pattern=USER_TAG_NAME_PATTERN.pattern)


class UpdateUserTagRequest(UserTagWriteFields):
    """Changes to a tag. ``null`` clears a limit; the other fields cannot be null."""


class UserTagMember(BaseModel):
    """An account's membership of a tag."""

    user_id: str
    email: str | None = None
    login_name: str | None = None
    phone: str | None = None
    user_name: str | None = None
    status: str | None = None
    source: UserTagMemberSource
    assigned_at: datetime
    assigned_by: str | None = Field(
        None, description="The administrator's user id; null for the automatic rule"
    )


class ListUserTagMembersResponse(BaseModel):
    """A page of a tag's memberships, applied ones first."""

    total: int
    members: list[UserTagMember]


class AddUserTagMembersRequest(BaseModel):
    """Accounts to give the tag to by hand."""

    user_ids: list[str] = Field(..., min_length=1, max_length=_USER_TAG_MAX_MEMBERS_PER_ADD)


class AddUserTagMembersResponse(BaseModel):
    """What adding did: who gained the tag (or now holds it by hand), who already did."""

    added: list[str]
    unchanged: list[str]
    unknown: list[str]


class RemoveUserTagMemberResponse(BaseModel):
    """What taking the tag away did."""

    user_id: str
    previous_source: UserTagMemberSource
    dismissed: bool = Field(
        description="Kept as dismissed, so the automatic rule counts only later requests"
    )


class UserTagMatch(BaseModel):
    """An account an automatic rule matches now."""

    user_id: str
    email: str | None = None
    login_name: str | None = None
    phone: str | None = None
    user_name: str | None = None
    status: str | None = None
    active_hours: int
    member_source: UserTagMemberSource | None = None


class UserTagPreviewResponse(BaseModel):
    """The accounts a rule of these bounds matches now."""

    window_hours: int
    min_active_hours: int
    matched: list[UserTagMatch]
    truncated: bool = False


class UserTagDetectResponse(BaseModel):
    """What running a tag's rule now did."""

    added: list[str]
