"""Pydantic schemas for authentication and user management."""

import re
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, ClassVar, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    EmailStr,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from pydantic.networks import validate_email

from serving.accounting_api import MoneyInput, MoneyResponse
from serving.config.site_identity import get_site_identity
from serving.quota import quota_help
from serving.schemas_organization import OrganizationRef
from serving.utils.password import validate_password_strength
from serving.utils.phone_auth import normalize_phone

#: Shortest and longest display name (``users.user_name``), counted after the
#: ends are trimmed.
DISPLAY_NAME_MIN_LENGTH = 2
DISPLAY_NAME_MAX_LENGTH = 50

# What no display name may hold: the control characters (category Cc: tab, line
# feed, carriage return, NUL, ESC, DEL and the C1 controls), the line and
# paragraph separators, and the bidirectional embedding, override and isolate
# controls, which reorder the text shown around them. A name is copied into
# line-based reports, plain-text mail and admin pages, where any of these can
# forge a line or hide text. Not ``str.isprintable``: that would also refuse
# the full-width and no-break spaces and the zero-width non-joiner and joiner
# (U+200C, U+200D) that real names and emoji sequences hold.
_DISPLAY_NAME_REFUSED = r"\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069"
_REFUSED_CHARACTER = re.compile(f"[{_DISPLAY_NAME_REFUSED}]")
#: Lone surrogates (U+D800-U+DFFF): what a JSON ``\ud800`` escape decodes to,
#: half of a UTF-16 pair. No UTF-8 text holds one, so PostgreSQL cannot store a
#: name with one. A name a person sends never gets that far: the gateway
#: refuses the request body first (a 400 from ``RequestBodyUnicodeMiddleware``),
#: and pydantic, checking the name's length, refuses it too (``string_unicode``).
_LONE_SURROGATES = r"\ud800-\udfff"
#: A run of refused characters, lone surrogates and spaces (U+0020), matched
#: whole, so a search never starts inside one and takes time linear in the
#: name's length. Not `` *[...]+ *``: a search for that restarts at each space
#: of a long run that no refused character follows and rescans the rest of the
#: run, in time quadratic in its length.
_REFUSED_OR_SPACE_RUN = re.compile(f"[ {_DISPLAY_NAME_REFUSED}{_LONE_SURROGATES}]+")
#: How many characters of a provider's name are read. A display name keeps
#: ``DISPLAY_NAME_MAX_LENGTH``, far fewer; reading no further bounds the time
#: a name of any length takes to clean.
_PROVIDER_NAME_READ_LENGTH = 1_000


def check_display_name(value: str) -> str:
    """Return *value*, a display name, if it holds no character a name may not.

    Raises:
        ValueError: It holds a control character, a line or paragraph
            separator, or a bidirectional embedding, override or isolate
            control.
    """
    if _REFUSED_CHARACTER.search(value):
        raise ValueError(
            "Name must not contain control characters, line breaks or text-direction controls"
        )
    return value


#: A display name a person chooses: trimmed, 2-50 characters, and refused
#: (422) when it holds a character :func:`check_display_name` refuses.
UserName = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=DISPLAY_NAME_MIN_LENGTH,
        max_length=DISPLAY_NAME_MAX_LENGTH,
    ),
    AfterValidator(check_display_name),
]


def _clean_run(run: re.Match[str]) -> str:
    # Spaces alone are the name's own. A run with a refused character or a
    # lone surrogate in it becomes one space when it holds whitespace, so the
    # words it separated stay apart, and nothing otherwise.
    text = run.group()
    if not text.strip(" "):
        return text
    return " " if any(char.isspace() for char in text) else ""


def display_name_from_provider(value: str | None) -> str | None:
    """Return *value*, a name an identity provider sent, made fit to be a display name.

    Cleaned, never refused, so a sign-in does not fail over the provider's
    data. Only the first ``_PROVIDER_NAME_READ_LENGTH`` characters are read:
    this runs on the event loop of a sign-in, in time linear in what it reads.
    A run of the characters :func:`check_display_name` refuses and of lone
    surrogates (U+D800-U+DFFF, which no database can store), together with
    the spaces around it, becomes one space when it holds whitespace (a space,
    a tab, a line break or another separator) and is dropped otherwise; runs
    with only spaces between them count as one. The result is trimmed and cut
    to ``DISPLAY_NAME_MAX_LENGTH`` characters; None when fewer than
    ``DISPLAY_NAME_MIN_LENGTH`` remain.
    """
    if not value:
        return None
    name = _REFUSED_OR_SPACE_RUN.sub(_clean_run, value[:_PROVIDER_NAME_READ_LENGTH])
    name = name.strip()[:DISPLAY_NAME_MAX_LENGTH].rstrip()
    return name if len(name) >= DISPLAY_NAME_MIN_LENGTH else None


# The sign-in name of an account created without an email address (the
# first-run setup administrator). Stored lowercased; it can never contain
# ``@``, which is how sign-in tells it from an email address.
LOGIN_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_.-]{2,31}$")


def normalize_login_name(value: str) -> str:
    """Return *value* as a login name: trimmed, lowercased and checked.

    Raises:
        ValueError: If it is not 3-32 letters, digits, ``.``, ``_`` or ``-``,
            starting with a letter or digit (``@`` is never allowed).
    """
    name = value.strip().lower()
    if not LOGIN_NAME_PATTERN.fullmatch(name):
        raise ValueError(
            "Username must be 3-32 characters of letters, digits, '.', '_' or '-', "
            "starting with a letter or digit"
        )
    return name


class PhoneRequest(BaseModel):
    """Canonical international phone identifier."""

    phone: str = Field(max_length=32)

    @field_validator("phone")
    @classmethod
    def canonical_phone(cls, value: str) -> str:
        """Validate and normalize the mainland mobile number."""
        return normalize_phone(value)


class PhoneCodeRequest(PhoneRequest):
    """Issue a code scoped to registration, login, binding, or confirming the owner."""

    purpose: Literal["signup", "login", "bind", "delete_account", "bind_email", "set_password"]
    turnstile_token: str | None = None


class PhoneCodeResponse(BaseModel):
    """Delivery result without exposing a verification code."""

    message: str
    retry_after: int


class PhoneVerifyRequest(PhoneRequest):
    """Six-digit verification code and canonical recipient."""

    code: str = Field(pattern=r"^[0-9]{6}$")


class PhoneBindRequest(PhoneVerifyRequest):
    """Bind a verified phone to the signed-in account.

    The owner confirms with ``password``; an account without one confirms by
    signing in at its identity provider again (purpose ``bind_phone``).
    """

    password: str | None = Field(default=None, max_length=1024)


class PhoneUnbindRequest(BaseModel):
    """Remove the signed-in account's phone.

    The owner confirms with ``password``; a member of an organization confirms
    by signing in at its identity provider again (purpose ``unbind_phone``).
    """

    password: str | None = Field(default=None, max_length=1024)


class PhoneSignupRequest(PhoneVerifyRequest):
    """Phone registration with profile and terms acceptance.

    ``research_consent`` is as for :class:`SignupRequest`.
    """

    user_name: UserName
    use_case: str | None = Field(default=None, max_length=2000)
    accepted_tos: bool
    research_consent: bool = False


class PhoneSignupResponse(BaseModel):
    """Registration result for a user with no email identity."""

    message: str
    user_id: str
    email: None = None
    phone: str
    requires_approval: bool = False


class BindEmailRequest(BaseModel):
    """Bind or update the email address on an authenticated account.

    The owner confirms with ``password``, or with ``phone_code`` (a
    ``bind_email`` code) when the account has no password.
    """

    email: EmailStr
    password: str | None = Field(default=None, max_length=1024)
    phone_code: str | None = Field(default=None, pattern=r"^[0-9]{6}$")


class BindEmailResponse(BaseModel):
    """Result of requesting or completing email binding."""

    message: str
    email: str
    email_verified: bool


class ConfirmEmailBindRequest(BaseModel):
    """Add the address of a link ``POST /auth/email/bind`` sent to the account that asked.

    ``token`` is the link's; the account that asked confirms, signed in.
    """

    token: str = Field(..., min_length=1, max_length=256)


class EmailBindAccount(BaseModel):
    """The account that asked for an address, named by what it signs in with.

    ``kind`` says which: its ``email``, else its ``login_name``, else its
    verified ``phone``, of which ``value`` holds only the last four digits. The
    bind mail names it the same way.
    """

    kind: Literal["email", "login_name", "phone"]
    value: str


class EmailBindLink(BaseModel):
    """What a link ``POST /auth/email/bind`` sent asks: the address, and for which account."""

    email: str
    account: EmailBindAccount | None = None


# Authentication request/response schemas
class SignupRequest(BaseModel):
    """User signup request.

    ``accepted_tos`` is the confirmation of age and the Terms of Service.
    ``research_consent`` is consent to research participation and research data
    sharing: required while the deployment asks for it (the ``research_consent``
    feature of ``/site-config``), and recorded with the account then.
    """

    email: EmailStr
    password: str = Field(..., min_length=8)
    user_name: UserName
    use_case: str | None = Field(default=None, max_length=2000)
    accepted_tos: bool
    research_consent: bool = False
    turnstile_token: str | None = None


class SignupResponse(BaseModel):
    """User signup response."""

    message: str
    email: str
    user_id: str
    requires_approval: bool = False


class LoginRequest(BaseModel):
    """User login request.

    ``email`` keeps its name for compatibility but takes either an email
    address or, for an account created without one, a login name. A value
    containing ``@`` is validated and normalized exactly as an ``EmailStr``;
    anything else must be a valid login name and is lowercased.
    """

    email: str
    password: str

    @field_validator("email")
    @classmethod
    def _email_or_login_name(cls, value: str) -> str:
        value = value.strip()
        if "@" in value:
            return validate_email(value)[1]
        return normalize_login_name(value)


class LoginResponse(BaseModel):
    """User login response."""

    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user: "UserInfo"


class RefreshResponse(BaseModel):
    """Token refresh response."""

    access_token: str
    token_type: str = "bearer"
    expires_in: int


class LogoutResponse(BaseModel):
    """Logout response."""

    message: str


class VerifyEmailRequest(BaseModel):
    """A verification link's token, sent in the body rather than the address."""

    token: str = Field(..., min_length=1, max_length=256)


class VerifyEmailResponse(BaseModel):
    """Email verification response.

    ``bind`` is set for a link that adds an address to an existing account
    (``POST /auth/email/bind``): opening it changes nothing, ``email_verified``
    is false, and the account that asked adds the address signed in, with
    ``POST /auth/email/bind/confirm``.

    ``email`` is set, with ``email_verified`` false, when
    ``POST /auth/verify-email/preview`` describes a sign-up link not yet
    followed: the address it verifies once its owner asks, with
    ``POST /auth/verify-email``.
    """

    message: str
    email_verified: bool
    bind: EmailBindLink | None = None
    email: str | None = None


# User info schemas
# The console's interface languages. Kept in step with SUPPORTED_LOCALES in
# apps/frontend/src/lib/i18n/locales.ts: a language the console cannot render
# is refused here rather than stored and then ignored.
ConsoleLocale = Literal["en", "zh-CN"]


class LocalePreference(BaseModel):
    """The interface language an account last chose, and when.

    ``chosen_at`` is what lets the most recent choice win when the browser and
    the account disagree.
    """

    value: ConsoleLocale
    chosen_at: datetime


class LocalePreferenceUpdate(BaseModel):
    """Choose the account's interface language.

    ``chosen_at`` is sent only for a choice made earlier, signed out, that the
    console is carrying into the account; it is otherwise the server's time.
    """

    locale: ConsoleLocale
    chosen_at: datetime | None = None


class SsoProviderRef(BaseModel):
    """An identity provider, as much of it as an account's own pages may show."""

    id: str
    name: str


class UserInfo(BaseModel):
    """User information (public).

    ``email`` is None for an account created without one (the first-run setup
    administrator), which has a ``login_name`` instead.
    """

    id: str
    email: str | None = None
    login_name: str | None = None
    phone: str | None = None
    phone_verified: bool = False
    has_password: bool = True
    #: The provider an account with no password and no verified phone confirms
    #: sensitive actions through; None for every other account.
    sso_reauth_provider: SsoProviderRef | None = None
    user_name: str | None = None
    avatar_url: str | None = None
    role: str = "free"
    status: str = "active"
    email_verified: bool = False
    is_admin: bool = False
    created_at: datetime
    last_login_at: datetime | None = None
    locale: LocalePreference | None = None
    #: The organization the account is a member of and its role there; None
    #: for an account in no organization.
    organization: OrganizationRef | None = None
    #: A member of an organization that is not a platform administrator: it
    #: signs in through single sign-on only, and cannot have a password.
    sso_only: bool = False
    #: The deployment asks for research consent and this account has not given
    #: it: the console shows the research terms before its pages (Admin
    #: excepted) until the account accepts (``POST /user/research-consent``)
    #: or signs out. Always false while the deployment does not ask.
    research_consent_required: bool = False


class ResearchConsentResponse(BaseModel):
    """The account's research consent, as recorded."""

    research_consent_at: datetime = Field(
        description="When the account consented: the first time, if it already had."
    )


# Accounts signed in on one browser
class AccountSummary(BaseModel):
    """One account in a browser's account chooser."""

    id: str
    email: str | None = None
    login_name: str | None = None
    phone: str | None = None
    user_name: str | None = None
    role: str = "free"
    active: bool = Field(description="The account the browser is currently using.")
    signed_in: bool = Field(
        description="False once its session has ended; the chooser then asks to sign in again."
    )
    agent_access: bool | None = Field(
        default=None,
        description="Whether it may use the Cloud Agent; None when signed out or unknown.",
    )
    sso_provider: SsoProviderRef | None = Field(
        default=None,
        description="The provider an account without a password signs in through.",
    )


class AccountsResponse(BaseModel):
    """The accounts signed in on the calling browser."""

    active_user_id: str | None = None
    accounts: list[AccountSummary]
    max_accounts: int


class SwitchAccountRequest(BaseModel):
    """Request a token for another account signed in on this browser."""

    user_id: str = Field(min_length=1, max_length=64)
    activate: bool = Field(
        default=True,
        description=(
            "Make it the browser's active account. False only mints a token for it, "
            "which is how the consent page signs the Cloud Agent in as another account."
        ),
    )


# First-run setup schemas
class SetupStatusResponse(BaseModel):
    """Whether the console should show the first-run setup page."""

    setup_required: bool
    database_enabled: bool


class SetupAdminRequest(BaseModel):
    """First-run setup: the one-time code and the administrator to create.

    Field problems are 422s attributed to their field, so the setup page can
    show each next to its input.
    """

    setup_code: str = Field(..., max_length=64)
    login_name: str = Field(..., max_length=64)
    password: str
    display_name: str | None = Field(default=None, max_length=200)

    @field_validator("login_name")
    @classmethod
    def _check_login_name(cls, value: str) -> str:
        if not LOGIN_NAME_PATTERN.fullmatch(value.strip()):
            raise ValueError(
                "Login name must be 3-32 characters of lowercase letters, digits, '.', '_' or '-', "
                "starting with a lowercase letter or digit"
            )
        return normalize_login_name(value)

    @field_validator("password")
    @classmethod
    def _check_password(cls, value: str) -> str:
        is_valid, error_msg = validate_password_strength(value)
        if not is_valid:
            raise ValueError(error_msg or "Password does not meet security requirements")
        return value

    @field_validator("display_name")
    @classmethod
    def _check_display_name(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        value = value.strip()
        if not DISPLAY_NAME_MIN_LENGTH <= len(value) <= DISPLAY_NAME_MAX_LENGTH:
            raise ValueError("Display name must be 2-50 characters")
        return check_display_name(value)


AVATAR_URL_PATTERN = re.compile(r"^data:image/(?:webp|png|jpeg);base64,[A-Za-z0-9+/=]+$")


class UserProfileUpdate(BaseModel):
    """User profile update request."""

    user_name: UserName | None = None
    avatar_url: str | None = Field(default=None, max_length=65536)

    @field_validator("avatar_url")
    @classmethod
    def _check_avatar_url(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        value = value.strip()
        if not AVATAR_URL_PATTERN.fullmatch(value):
            raise ValueError("Portrait must be a PNG, JPEG, or WebP data URL")
        return value


#: Most models one section of a saved llm-prober layout may list (the same
#: bound as a key's model allowlist).
LLM_PROBER_LAYOUT_MAX_MODELS = 200
#: Most providers a layout may pin for one model.
LLM_PROBER_LAYOUT_MAX_PROVIDERS = 32
#: Longest model or provider name a layout may hold.
LLM_PROBER_LAYOUT_NAME_MAX_LENGTH = 256

_LayoutName = Annotated[str, Field(max_length=LLM_PROBER_LAYOUT_NAME_MAX_LENGTH)]


class LLMProberLayoutState(BaseModel):
    """Persisted llm-prober layout for one user account.

    Every list and name is bounded, and the saved document as a whole is
    bounded by ``USER_PREFERENCES_MAX_BYTES`` when it is written.
    """

    direct_models: list[_LayoutName] = Field(
        default_factory=list, max_length=LLM_PROBER_LAYOUT_MAX_MODELS
    )
    direct_providers: dict[
        _LayoutName,
        Annotated[list[_LayoutName], Field(max_length=LLM_PROBER_LAYOUT_MAX_PROVIDERS)],
    ] = Field(default_factory=dict, max_length=LLM_PROBER_LAYOUT_MAX_MODELS)
    e2e_models: list[_LayoutName] = Field(
        default_factory=list, max_length=LLM_PROBER_LAYOUT_MAX_MODELS
    )


class LLMProberLayoutResponse(BaseModel):
    """Current llm-prober layout response."""

    layout: LLMProberLayoutState


# API key schemas
#: Longest label an owner may give a key.
API_KEY_NAME_MAX_LENGTH = 64


class APIKeyCreateRequest(BaseModel):
    """Optional settings for a new API key."""

    name: str | None = Field(default=None, max_length=API_KEY_NAME_MAX_LENGTH)
    project_id: str | None = None


#: Highest budget an owner may give a key, per day or per month: far above any
#: real quota, it only keeps a typo from becoming a twelve-digit number.
API_KEY_BUDGET_MAX_USD = Decimal("1000000")
#: Most models a key's allowlist may name.
API_KEY_ALLOWED_MODELS_MAX = 200
#: Project and account concurrency caps are stored as PostgreSQL integers.
MAX_CONCURRENT_REQUESTS_MAX = 2_147_483_647


class APIKeyUpdateRequest(MoneyInput):
    """Settings to change on one of the owner's API keys.

    A field that is not sent stays as it is; ``null`` clears it. A cleared
    budget is no limit at the key (the account's quota still applies); a
    cleared allowlist is every model the account may use. A budget of 0 pauses
    the key without revoking it.

    A budget is either the USD ``budget_*_usd`` or the native ``budget_*``
    with the accounting ``currency``, never both; the native amount is stored
    exactly and its USD equivalent beside it.
    """

    usd_places: ClassVar[dict[str, int]] = {"budget_daily_usd": 4, "budget_monthly_usd": 4}

    name: str | None = Field(default=None, max_length=API_KEY_NAME_MAX_LENGTH)
    budget_daily_usd: Decimal | None = Field(
        default=None, ge=0, le=API_KEY_BUDGET_MAX_USD, decimal_places=4
    )
    budget_monthly_usd: Decimal | None = Field(
        default=None, ge=0, le=API_KEY_BUDGET_MAX_USD, decimal_places=4
    )
    allowed_models: list[Annotated[str, Field(min_length=1, max_length=256)]] | None = Field(
        default=None, min_length=1, max_length=API_KEY_ALLOWED_MODELS_MAX
    )

    budget_daily: Decimal | None = Field(default=None, ge=0, decimal_places=4, exclude=True)
    budget_monthly: Decimal | None = Field(default=None, ge=0, decimal_places=4, exclude=True)


class APIKeyResponse(BaseModel):
    """API key creation response."""

    api_key: str
    key_prefix: str
    name: str | None = None
    project_id: str | None = None
    project_name: str | None = None
    warning: str = "Save this API key now. It will not be shown again."
    created_at: datetime


class APIKeyListItem(MoneyResponse):
    """Single API key record for the current user."""

    key_prefix: str
    key_masked: str
    #: Whether the key's full value is saved, so that its owner can reveal it.
    revealable: bool = False
    name: str | None = None
    created_at: datetime
    last_used_at: datetime | None = None
    status: str
    #: What requests made with this key cost on the current UTC day and month.
    #: Counted since the gateway began attributing usage to keys; requests
    #: from before then are in the account's totals only.
    spent_today_usd: float = 0.0
    spent_month_usd: float = 0.0
    project_id: str | None = None
    project_name: str | None = None
    #: The key's own limits; null is no limit at the key.
    budget_daily_usd: float | None = None
    budget_monthly_usd: float | None = None
    allowed_models: list[str] | None = None

    #: The same spend and limits in the accounting ``currency``.
    spent_today: float | None = None
    spent_month: float | None = None
    budget_daily: float | None = None
    budget_monthly: float | None = None


class APIKeyListResponse(BaseModel):
    """All API keys owned by the current user."""

    keys: list[APIKeyListItem]


class APIKeyRevealResponse(BaseModel):
    """One of the current user's API keys, in full."""

    key_prefix: str
    api_key: str


class APIKeyUpdateResponse(MoneyResponse):
    """The owner's settings on an API key after a change."""

    key_prefix: str
    name: str | None = None
    budget_daily_usd: float | None = None
    budget_monthly_usd: float | None = None
    allowed_models: list[str] | None = None

    #: The budgets in the accounting ``currency``.
    budget_daily: float | None = None
    budget_monthly: float | None = None


class APIKeyDeleteResponse(BaseModel):
    """Response returned after revoking an API key."""

    key_prefix: str
    status: str
    message: str


class APIKeyRegenerateResponse(BaseModel):
    """API key regeneration response."""

    api_key: str
    key_prefix: str
    warning: str = "Save this API key now. It will not be shown again."
    old_key_prefix: str


# Usage statistics schemas
class QuotaInfo(MoneyResponse):
    """User quota information."""

    has_key: bool
    daily_limit_usd: float | None = None
    monthly_limit_usd: float | None = None
    spent_today_usd: float | None = None
    spent_month_usd: float | None = None
    remaining_today_usd: float | None = None
    max_concurrency: int | None = None
    reset_at: datetime | None = None
    reset_timezone: str = "UTC"
    #: The three below come from one site-identity read (:meth:`_quota_help`).
    contact_email: str = ""
    #: The deployment's ``SITE_QUOTA_NOTE``, empty when it has none: the console
    #: shows it as written, and otherwise its own translated invitation to email.
    quota_note: str = ""
    increase_request_message: str = ""

    daily_limit: float | None = None
    monthly_limit: float | None = None
    spent_today: float | None = None
    spent_month: float | None = None
    remaining_today: float | None = None

    @model_validator(mode="before")
    @classmethod
    def _quota_help(cls, value: Any) -> Any:
        """Fill the contact, the note and the message from one site-identity read.

        One read keeps the three from one snapshot of the settings, and the
        message follows the contact and note this response carries.
        """
        keys = ("contact_email", "quota_note", "increase_request_message")
        if not isinstance(value, dict) or all(key in value for key in keys):
            return value
        result = dict(value)
        identity = get_site_identity()
        result.setdefault("contact_email", identity.support_email)
        result.setdefault("quota_note", identity.quota_note)
        result.setdefault(
            "increase_request_message",
            quota_help(contact_email=result["contact_email"], quota_note=result["quota_note"]),
        )
        return result


class UsageStats(MoneyResponse):
    """User usage statistics."""

    requests: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cache_read_tokens: int = Field(
        default=0, description="Input tokens served from the prompt cache; part of prompt_tokens"
    )
    cache_write_tokens: int = Field(
        default=0, description="Input tokens written to the prompt cache; part of prompt_tokens"
    )
    reasoning_tokens: int | None = Field(
        default=None,
        description=(
            "Tokens the model spent reasoning, summed over the requests whose "
            "upstream reported a count; null when none did. Depending on the "
            "provider, these may already be counted in completion_tokens"
        ),
    )
    reasoning_tokens_known_requests: int = Field(
        default=0,
        description=(
            "How many of the requests reported a reasoning count; fewer than "
            "requests means reasoning_tokens is a partial sum"
        ),
    )
    cost_usd: float = 0.0

    cost: float | None = None


class UsageResponse(BaseModel):
    """User usage response."""

    period: str
    quota: QuotaInfo
    usage: UsageStats


class UsageActivityDay(UsageStats):
    """One UTC day of the account's usage, with the figures ``/user/usage`` reports."""

    bucket: datetime = Field(description="The UTC midnight that starts the day")


class UsageActivityUsage(MoneyResponse):
    """One group of the breakdown's requests: how they ended, and their tokens and cost."""

    requests: int = 0
    ok: int = Field(default=0, description="Requests that ended below status 400")
    failed: int = Field(
        default=0, description="Requests that ended at status 400 or above, waits excluded"
    )
    queued: int = Field(
        default=0,
        description="Requests the model could not take: it waited for capacity and nothing ran",
    )
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = Field(
        default=0, description="Input tokens served from the prompt cache; part of prompt_tokens"
    )
    cost_usd: float = 0.0

    cost: float | None = None


class UsageActivityModel(UsageActivityUsage):
    """One model of the breakdown: the requests that asked for it, and how they ended."""

    model_id: str
    avg_latency_ms: float | None = Field(
        default=None, description="Mean latency of the OK requests; null when none recorded one"
    )
    avg_ttft_ms: float | None = Field(
        default=None,
        description="Mean time to first token of the OK requests that streamed; null for none",
    )
    p50_latency_ms: float | None = Field(
        default=None, description="Median latency of the OK requests; null when none recorded one"
    )
    output_tokens_per_sec: float | None = Field(
        default=None,
        description=(
            "Median output speed of the OK streams, in tokens a second after the first; "
            "null when none decoded long enough to measure one"
        ),
    )


class UsageActivityKey(UsageActivityUsage):
    """The requests made with one API key, or without any."""

    source: Literal["key", "no_key", "other"] = Field(
        description=(
            "key: one of the account's API keys; no_key: requests made without an API "
            "key, such as the console's; other: keys the account no longer has"
        )
    )
    key_prefix: str | None = Field(default=None, description="The key's prefix, for source key")
    name: str | None = Field(default=None, description="The key's name, if it has one")
    active: bool | None = Field(
        default=None, description="Whether the key is still active; null unless source is key"
    )


class UsageActivityFailure(BaseModel):
    """How many of the breakdown's failed requests ended with one status."""

    status_code: int
    requests: int


class UsageActivityBreakdown(BaseModel):
    """How the period's newest requests ended, their speed, and what they used."""

    requests: int = Field(description="Requests covered: ok, failed and queued add up to it")
    ok: int
    failed: int
    queued: int
    window: int = Field(description="The most requests a breakdown covers: the newest")
    capped: bool = Field(
        description=(
            "True when the period had more requests than window: the breakdown "
            "covers only its newest ones"
        )
    )
    avg_latency_ms: float | None = None
    avg_ttft_ms: float | None = None
    p50_latency_ms: float | None = Field(
        default=None, description="Median latency of the OK requests"
    )
    p95_latency_ms: float | None = Field(
        default=None, description="95th percentile latency of the OK requests"
    )
    p50_ttft_ms: float | None = Field(
        default=None, description="Median time to first token of the OK streams"
    )
    p95_ttft_ms: float | None = Field(
        default=None, description="95th percentile time to first token of the OK streams"
    )
    models: list[UsageActivityModel] = Field(
        description="One entry per model, the highest cost first, then the most requests"
    )
    keys: list[UsageActivityKey] = Field(
        default_factory=list,
        description="One entry per API key, the highest cost first, then the most requests",
    )
    failures: list[UsageActivityFailure] = Field(
        default_factory=list,
        description="The failed requests by status, the commonest first; model-queued excluded",
    )


class UsageActivityResponse(BaseModel):
    """The account's usage day by day over a period, and a breakdown of its requests."""

    period: Literal["7d", "30d"]
    days: list[UsageActivityDay] = Field(
        description="Every UTC day of the period, oldest first, today the last"
    )
    previous: UsageStats | None = Field(
        default=None,
        description=(
            "The totals of the as many UTC days before the period, to compare with; "
            "null when they could not be read in time"
        ),
    )
    breakdown: UsageActivityBreakdown | None = Field(
        default=None,
        description="Null when it could not be read in time; the days are answered all the same",
    )


class ActiveHoursCell(BaseModel):
    """One hour of the week: the requests made at that weekday and hour of the day."""

    weekday: int = Field(ge=0, le=6, description="0 for Monday to 6 for Sunday")
    hour: int = Field(ge=0, le=23, description="The hour of the day, 0 to 23")
    requests: int
    active_hours: int = Field(
        description="How many of the window's clock hours at this time of the week had requests"
    )


class ActiveHoursResponse(BaseModel):
    """An account's requests by weekday and hour of the day, in one time zone."""

    days: int = Field(description="How many local dates the window covers, today the last")
    timezone: str = Field(
        description=(
            "The IANA time zone the hours were counted in: the one asked for, or UTC "
            "when none was asked for or the gateway could not use it"
        )
    )
    start: datetime = Field(description="The local midnight that starts the window")
    end: datetime = Field(description="When the window ends: the time of the read")
    window_hours: int = Field(
        description="The clock hours the window touches: the most active hours it can have"
    )
    requests: int | None = Field(
        default=None, description="The window's requests; null when they could not be read in time"
    )
    active_hours: int | None = Field(
        default=None,
        description="The window's clock hours with at least one request; null when not read",
    )
    active_days: int | None = Field(
        default=None, description="The window's local dates with at least one request"
    )
    cells: list[ActiveHoursCell] | None = Field(
        default=None,
        description=(
            "The hours of the week that had requests, by weekday then hour; "
            "null when they could not be read in time"
        ),
    )


# Password reset schemas (optional, for future)
class ForgotPasswordRequest(BaseModel):
    """Forgot password request."""

    email: EmailStr


class ResetPasswordRequest(BaseModel):
    """Reset password request."""

    token: str
    new_password: str  # Validate strength in handler to return 400


class PasswordResetResponse(BaseModel):
    """Password reset response."""

    message: str


class ResendVerificationRequest(BaseModel):
    """Resend email verification request."""

    email: EmailStr


class ResendVerificationResponse(BaseModel):
    """Resend verification response."""

    message: str


class ChangePasswordRequest(BaseModel):
    """Change or set password request (for logged-in users).

    An account with a password gives ``old_password``; one without (a phone
    account) gives ``phone_code``, a ``set_password`` code sent to its phone.
    """

    old_password: str = ""
    new_password: str  # Validate strength in handler to return 400
    phone_code: str | None = Field(default=None, pattern=r"^[0-9]{6}$")


class ChangePasswordResponse(BaseModel):
    """Change password response."""

    message: str


class DeleteAccountRequest(BaseModel):
    """Delete the signed-in account, confirmed the way that account signs in.

    ``confirm`` is the account's sign-in identifier (see
    ``account_identifier``), typed by its owner. An account with a password
    confirms with it; a phone-only account with a ``delete_account`` code
    sent to its verified number.
    """

    confirm: str = Field(max_length=320)
    password: str | None = Field(default=None, max_length=1024)
    phone_code: str | None = Field(default=None, pattern=r"^[0-9]{6}$")


class DeleteAccountResponse(BaseModel):
    """Self-service account deletion result."""

    message: str


# Recent requests schemas
#: The kinds of provider RouteWise chooses among (``routing.routewise.candidates.ProviderType``).
RouteWiseProviderType = Literal["on_demand", "quota", "concurrency"]


class RecentRequestRouteWise(BaseModel):
    """What a user's request log shows of the RouteWise decision that served a request.

    RouteWise stores its whole decision with the request: each candidate
    endpoint with its cost and expected latency, the provider accounts' quota
    and concurrency state, and each failed attempt with its error. An endpoint
    id names where the endpoint is (``local-12003``, ``12-api``), and an error
    can quote an internal address. The console shows the kind of provider that
    served the request and whether a hedge's backup won; the provider is the
    row's own.
    """

    selected_provider_type: RouteWiseProviderType | None = None
    backup_won: bool | None = None


class RecentRequestItem(MoneyResponse):
    """A single API request log entry (user-facing)."""

    request_id: str
    model_id: str
    provider: str
    timestamp: datetime
    status_code: int | None = None
    latency_ms: int | None = None
    ttft_ms: int | None = None
    stream: bool | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    reasoning_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    total_tokens: int | None = None
    cost_usd: float | None = None
    error: str | None = None
    # The upstream answered "model queued" (a 503): the model waited for
    # capacity and nothing ran. ``error`` is the scrubbed text, which does not
    # say so; the dashboard shows the row as a wait, not as a failed request.
    model_queued: bool = False
    routewise: RecentRequestRouteWise | None = None
    # "embedding" for /v1/embeddings traffic; None (legacy) implies a
    # chat/completion request.
    request_type: str | None = None
    # The account's key the request was made with; None for requests from
    # before usage was attributed to keys, or made without one of its keys.
    key_prefix: str | None = None

    cost: float | None = None


class RecentRequestsResponse(BaseModel):
    """Paginated list of recent requests for the current user."""

    requests: list[RecentRequestItem]
    total: int
    #: True when the account has requests older than the ones the list reaches
    #: back over, so ``total`` is a lower bound ("10,000+").
    total_capped: bool = False
    limit: int
    offset: int


class ProjectResponse(MoneyResponse):
    """A project with its budgets, keys and current spend.

    On a USD deployment exactly its USD fields; on another, the native budgets
    and spend with the accounting ``currency`` beside them.
    """

    id: str
    name: str
    description: str | None = None
    is_default: bool
    budget_daily_usd: float | None = None
    budget_monthly_usd: float | None = None
    allowed_models: list[str] | None = None
    max_concurrent_requests: int | None = None
    spent_today_usd: float = 0.0
    spent_month_usd: float = 0.0
    key_count: int = 0
    created_at: datetime

    #: The same budgets and spend in the accounting ``currency``.
    budget_daily: Decimal | None = None
    budget_monthly: Decimal | None = None
    spent_today: Decimal | None = None
    spent_month: Decimal | None = None


class ProjectCreateRequest(MoneyInput):
    """Create a project owned by the caller.

    A budget is either the USD ``budget_*_usd`` or the native ``budget_*``
    with the accounting ``currency``, never both, as for an API key.
    """

    usd_places: ClassVar[dict[str, int]] = {"budget_daily_usd": 4, "budget_monthly_usd": 4}

    name: str = Field(..., min_length=1, max_length=80)
    description: str | None = Field(default=None, max_length=500)
    budget_daily_usd: Decimal | None = Field(
        default=None, ge=0, le=API_KEY_BUDGET_MAX_USD, decimal_places=4
    )
    budget_monthly_usd: Decimal | None = Field(
        default=None, ge=0, le=API_KEY_BUDGET_MAX_USD, decimal_places=4
    )
    allowed_models: list[Annotated[str, Field(min_length=1, max_length=256)]] | None = Field(
        default=None, min_length=1, max_length=API_KEY_ALLOWED_MODELS_MAX
    )
    max_concurrent_requests: int | None = Field(default=None, ge=1, le=MAX_CONCURRENT_REQUESTS_MAX)

    budget_daily: Decimal | None = Field(default=None, ge=0, decimal_places=4, exclude=True)
    budget_monthly: Decimal | None = Field(default=None, ge=0, decimal_places=4, exclude=True)


class ProjectUpdateRequest(MoneyInput):
    """Patch a project; omitted fields are unchanged. Budgets as :class:`ProjectCreateRequest`."""

    usd_places: ClassVar[dict[str, int]] = {"budget_daily_usd": 4, "budget_monthly_usd": 4}

    name: str | None = Field(default=None, min_length=1, max_length=80)
    description: str | None = Field(default=None, max_length=500)
    budget_daily_usd: Decimal | None = Field(
        default=None, ge=0, le=API_KEY_BUDGET_MAX_USD, decimal_places=4
    )
    budget_monthly_usd: Decimal | None = Field(
        default=None, ge=0, le=API_KEY_BUDGET_MAX_USD, decimal_places=4
    )
    allowed_models: list[Annotated[str, Field(min_length=1, max_length=256)]] | None = Field(
        default=None, min_length=1, max_length=API_KEY_ALLOWED_MODELS_MAX
    )
    max_concurrent_requests: int | None = Field(default=None, ge=1, le=MAX_CONCURRENT_REQUESTS_MAX)

    budget_daily: Decimal | None = Field(default=None, ge=0, decimal_places=4, exclude=True)
    budget_monthly: Decimal | None = Field(default=None, ge=0, decimal_places=4, exclude=True)


# Single sign-on schemas
class SsoDiscoverRequest(BaseModel):
    """Find the identity provider for an email and start a sign-in there."""

    email: EmailStr
    return_to: str | None = Field(default=None, max_length=2048)


class SsoStartResponse(BaseModel):
    """Where to send the browser to sign in at an identity provider.

    ``available`` is False, with no URL, when no provider answers for the
    email. It says nothing about whether an account exists.
    """

    available: bool = True
    authorization_url: str | None = None


class SsoPendingLinkResponse(BaseModel):
    """An identity waiting for the owner of the account it matched to accept it."""

    provider_id: str
    provider_name: str
    email: str
    #: Whether the provider is the connection of an organization: the link
    #: makes the account a member, which signs in through this provider only
    #: and loses its password. Decided by the provider alone, because this is
    #: read before the owner of the account signs in. A platform administrator
    #: keeps its password; the console knows that once the owner is signed in.
    sso_only_after_link: bool = False


class SsoMessageResponse(BaseModel):
    """Result of a single sign-on account operation."""

    message: str


class SsoReauthStartRequest(BaseModel):
    """Confirm a sensitive action by signing in at the account's identity provider again."""

    #: ``admin_action``: one guarded administrator change
    #: (``serving.servers.routers.admin.reauthentication``).
    purpose: Literal[
        "set_password",
        "delete_account",
        "bind_email",
        "bind_phone",
        "unbind_phone",
        "link_sso",
        "unlink_sso",
        "admin_action",
    ]
    return_to: str | None = Field(default=None, max_length=2048)


class SsoIdentity(BaseModel):
    """One identity linked to an account."""

    id: str
    provider_id: str
    provider_name: str
    email: str | None = None
    linked_at: datetime
    last_login_at: datetime | None = None
    available: bool = Field(description="False when its provider is no longer offered.")


class SsoIdentitiesResponse(BaseModel):
    """The identities linked to the signed-in account.

    ``sso_only_provider`` is the connection of an organization that answers
    for the email of the account, when linking it would make the account a
    member: the account then signs in through it only and loses its password.
    None for an account that is a member already, for a platform
    administrator, and when no such connection answers for the address.
    It is the one provider this account can link: a provider links only an
    account whose email it answers for, and one domain has one provider.
    """

    identities: list[SsoIdentity]
    sso_only_provider: SsoProviderRef | None = None


class SsoLinkIdentityRequest(BaseModel):
    """Link an identity to the signed-in account, confirmed by its owner.

    An account with a password confirms with it; one that signs in only
    through an identity provider confirms there first (purpose ``link_sso``).
    """

    email: EmailStr
    return_to: str | None = Field(default=None, max_length=2048)
    password: str | None = Field(default=None, max_length=1024)


class SsoUnlinkIdentityRequest(BaseModel):
    """Remove an identity from the signed-in account, confirmed by its owner."""

    password: str | None = Field(default=None, max_length=1024)


# -- second factor (serving.auth.two_factor) ----------------------------------


class TwoFactorStatusResponse(BaseModel):
    """An account's second factor, and what the asking session has proved."""

    enabled: bool = Field(description="The account has an authenticator app")
    pending: bool = Field(description="A secret was shown and awaits its first code")
    required: bool = Field(
        description="This account has administrator access only from a verified session"
    )
    session_verified: bool = Field(
        description="This session has given a code, from the client it is used from now"
    )
    recovery_codes_left: int = Field(description="Unspent recovery codes")


class TwoFactorSetupRequest(BaseModel):
    """Start adding an authenticator app."""

    password: str | None = Field(
        None,
        max_length=1024,
        description="The account's password; not needed to replace an authenticator, "
        "which a recent code confirms instead",
    )


class TwoFactorSetupResponse(BaseModel):
    """The secret to put into an authenticator app, shown once."""

    secret: str = Field(description="Base32 secret, for typing in by hand")
    otpauth_uri: str = Field(description="The same as a link, for a QR code")


class TwoFactorCodeRequest(BaseModel):
    """A code from the authenticator app, or a recovery code."""

    code: str = Field(min_length=6, max_length=32)


class TwoFactorRecoveryCodesResponse(BaseModel):
    """A new set of recovery codes, shown once; every earlier one stops working."""

    recovery_codes: list[str]


class TwoFactorVerifyResponse(BaseModel):
    """The session is verified."""

    verified: bool = True
    recovery_codes_left: int
