"""The settings that database-backed configuration manages.

One :class:`ConfigEntry` per setting, keyed by its canonical environment-variable
name. Entries come from four places:

1. **Static** — every :class:`~serving.config.settings.Settings` field and every
   variable the backend reads directly, except the environment-only names in
   :data:`ENVIRONMENT_ONLY` and the runtime settings, which live in
   ``site_settings`` and have their own admin tab.
2. **Discovered** — every ``${VAR}`` reference in the stored model catalog,
   routing policy, alert rules and single sign-on providers
   (:func:`discover_documents`).
3. **Numbered provider keys** — ``<KEY>1`` … ``<KEY>20`` beside each provider
   key the key pools scan, listed when the database or the environment has one.
4. **Custom** — any other well-formed name an administrator adds for a
   reference the registry cannot see.

``tests/unit/serving/config/test_app_config_registry.py`` fails when a ``Settings``
field is in none of the static entries, :data:`ENVIRONMENT_ONLY`, the runtime
settings or :data:`UNREGISTERED_SETTINGS_FIELDS`.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Literal

from serving.config.revisions import GroupContract
from serving.config.runtime_settings import RUNTIME_SETTINGS_REGISTRY

# settings_init_name is re-exported: callers map a registry entry's field to
# its Settings keyword through this module.
from serving.config.settings import (
    Settings,
    settings_env_name,
    settings_init_name as settings_init_name,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

ValueType = Literal["str", "text", "int", "float", "bool", "list"]
Origin = Literal["static", "discovered", "numbered", "custom"]


@dataclass(frozen=True)
class Category:
    """A group of entries in the admin console.

    Each is a section of the Settings tab, except the model catalog, which the
    Routing tab's Models section shows with the per-model overrides.
    """

    id: str
    label: str
    description: str
    #: Whether its settings can take effect in this deployment; the console
    #: offers none of them while it returns false. ``None`` is always.
    in_effect: Callable[[], bool] | None = None
    #: Every setting in it is usually set once (:attr:`ConfigEntry.one_time`).
    one_time: bool = False


def _sms_provider_registered() -> bool:
    # Phone sign-in needs a provider an extension registers; "none" is always listed.
    from serving.utils.delivery import sms_provider_names

    return len(sms_provider_names()) > 1


CATEGORIES: tuple[Category, ...] = (
    Category(
        "models",
        "Model catalog",
        "Model metadata, aliases, router parameters and base routes.",
    ),
    Category(
        "application",
        "Application",
        "Routing policy, alert rules, public site configuration and single sign-on.",
    ),
    Category("general", "General", "Public addresses, site identity and logging."),
    Category(
        "security",
        "Security",
        "Signing secrets, administrator access, sessions and abuse protection.",
    ),
    Category(
        "signup",
        "Sign-up",
        "Who hears about new accounts, how fast they may register, and the signup captcha.",
    ),
    Category(
        "email",
        "Email",
        "Outgoing mail for verification, password reset and notifications.",
        one_time=True,
    ),
    Category(
        "phone",
        "Phone authentication",
        "Optional phone sign-in and SMS delivery.",
        in_effect=_sms_provider_registered,
    ),
    Category(
        "providers",
        "Providers",
        "Credentials and endpoints for upstream model providers, including the variables "
        "the model registry references.",
    ),
    Category(
        "routing",
        "Routing",
        "Route selection, endpoint health, timeouts and outbound concurrency.",
    ),
    Category(
        "batch",
        "Batch inference",
        "Who may submit batches, how much of each model they may use, and how long jobs "
        "and results are kept.",
    ),
    Category(
        "network",
        "Network",
        "Browser origins and which proxies may report client addresses.",
        one_time=True,
    ),
    Category("alerts", "Alerts", "Backend alert notifications."),
    Category(
        "integrations",
        "Integrations",
        "Cloud agent identity, API key authorization for applications, the documentation "
        "assistant, Qdrant and OpenInfra collection.",
        one_time=True,
    ),
    Category("privacy", "Privacy", "Request content storage and account deletion."),
)

CATEGORY_IDS: frozenset[str] = frozenset(category.id for category in CATEGORIES)
_CATEGORY_BY_ID: dict[str, Category] = {category.id: category for category in CATEGORIES}


@dataclass(frozen=True)
class RequirementContext:
    """What a ``required`` predicate may consult about the effective configuration."""

    database_enabled: bool
    user_auth_enabled: bool
    #: Public signup is open and new accounts must verify their email.
    email_verification_needed: bool
    #: Configured value of a key — database row, environment, default — or "".
    value: Callable[[str], str]
    #: The active transport can send mail, including one installed by an extension.
    email_enabled: bool = False


Requirement = bool | Callable[[RequirementContext], bool]


@dataclass(frozen=True)
class AppliesWhen:
    """The setting does something only while the setting *key* holds one of *values*.

    The console shows it beside that choice and hides it while another is
    selected: the SMTP settings while Cloudflare carries the mail, for example.
    Whether the setting is required is its own ``required`` rule.
    """

    key: str
    values: tuple[str, ...]


@dataclass(frozen=True)
class ConfigEntry:
    """One setting the database-backed configuration manages."""

    key: str
    category: str
    description: str
    type: ValueType = "str"
    #: The ``Settings`` attribute this entry overlays; ``None`` for values read
    #: through ``config_value()``.
    field: str | None = None
    #: Built-in default in environment-string form; ``None`` when there is none.
    default: str | None = None
    secret: bool = False
    required: Requirement = False
    #: Captured at startup, so a change applies after a restart.
    restart_required: bool = False
    #: Shown on the first-run configuration step.
    setup: bool = False
    #: Usually set once, when the gateway is deployed, and seldom changed
    #: afterwards: the console lists it after the settings changed more often.
    #: A category can say this of all its settings (:attr:`Category.one_time`).
    one_time: bool = False
    #: Cannot be changed once set.
    immutable: bool = False
    #: Generated on first boot when neither the database nor the environment has it.
    generated: bool = False
    origin: Origin = "static"
    #: Model ids whose configuration references the variable (discovered entries).
    used_by: tuple[str, ...] = ()
    #: Accepted values, compared case-insensitively unless ``case_sensitive``.
    #: An entry with choices cannot be stored empty.
    choices: tuple[str, ...] = ()
    #: Compare ``choices`` exactly, for a value passed on without folding case.
    case_sensitive: bool = False
    minimum: float | None = None
    maximum: float | None = None
    #: A switch read as ``value != "0"``: stored as ``1``/``0``, not ``true``/``false``.
    #: Values from elsewhere (the environment) are read through :func:`flag_form`.
    flag: bool = False
    #: The key whose value applies while this one is empty.
    fallback_key: str | None = None
    validator: Callable[[str], None] | None = None
    #: Applies only while another setting has one of some values (:class:`AppliesWhen`).
    applies_when: AppliesWhen | None = None

    def is_required(self, context: RequirementContext) -> bool:
        """Evaluate ``required`` against the effective configuration."""
        if callable(self.required):
            return bool(self.required(context))
        return self.required


#: Spellings ``Settings`` reads as true and as false.
TRUE_WORDS = frozenset({"1", "on", "t", "true", "y", "yes"})
FALSE_WORDS = frozenset({"0", "off", "f", "false", "n", "no"})


def parse_bool(raw: str) -> bool:
    """Parse a boolean the way ``Settings`` does.

    Raises:
        ValueError: *raw* is not a boolean spelling.
    """
    word = raw.strip().lower()
    if word in TRUE_WORDS:
        return True
    if word in FALSE_WORDS:
        return False
    raise ValueError(raw)


def flag_form(raw: str) -> str:
    """Return a switch's value as its readers compare it, ``value != "0"``.

    A switch (``ConfigEntry.flag``) is stored as ``1``/``0``, but a value from
    the environment, and the row imported from it, is spelled as the operator
    wrote it: compared with ``"0"``, ``false``, ``off`` or ``no`` turned the
    switch on. A boolean spelling becomes ``1`` or ``0``; any other value is
    returned unchanged.
    """
    word = raw.strip().lower()
    if word in FALSE_WORDS:
        return "0"
    if word in TRUE_WORDS:
        return "1"
    return raw


def _auth_secret_required(context: RequirementContext) -> bool:
    # Mirrors Settings.validate_auth_secrets: only a database-free gateway with
    # user authentication off runs without these.
    return context.database_enabled or context.user_auth_enabled


def _smtp_required(context: RequirementContext) -> bool:
    # Without mail, a new account can never verify its address. No value means
    # the default, smtp, as the console also reads it when showing _WITH_SMTP.
    return (
        context.value("EMAIL_PROVIDER") in ("", "smtp")
        and context.email_verification_needed
        and not context.email_enabled
    )


def _cloudflare_email_required(context: RequirementContext) -> bool:
    return (
        context.value("EMAIL_PROVIDER") == "cloudflare"
        and context.email_verification_needed
        and not context.email_enabled
    )


#: The settings that apply while each built-in transport carries the mail.
_WITH_SMTP = AppliesWhen("EMAIL_PROVIDER", ("smtp",))
_WITH_CLOUDFLARE = AppliesWhen("EMAIL_PROVIDER", ("cloudflare",))


def _env_string(value: Any) -> str | None:
    """Render a Python default in the form the environment variable would take."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return ",".join(str(item) for item in value)
    return str(value)


def _setting(
    field_name: str,
    category: str,
    description: str,
    type: ValueType,
    **options: Any,
) -> ConfigEntry:
    """Build the entry for a ``Settings`` field, defaulting to the field's own default."""
    info = Settings.model_fields[field_name]
    return ConfigEntry(
        key=settings_env_name(field_name),
        category=category,
        description=description,
        type=type,
        field=field_name,
        default=_env_string(info.get_default(call_default_factory=True)),
        **options,
    )


# Static entries, grouped by category in the order the console lists them.
# Descriptions are operator-facing; they come from the comments in settings.py
# and .env.example.
def _document_validator(key: str) -> Callable[[str], None]:
    """Hold a document to the rules of one in force, stored or from the environment.

    Those let through a cookie typed inline, which a document could hold before
    cookies counted as credentials, so it keeps serving; ``app_config`` refuses
    to store one (``documents.inline_cookies``) and never shows it.
    """

    def validate(text: str) -> None:
        from serving.config.documents import validate as validate_document

        validate_document(key, text, in_force=True)

    return validate


def _callbacks_validator(text: str) -> None:
    """Refuse an API key authorization callback that could never match a request."""
    from serving.utils.key_authorization import validate_callbacks_setting

    validate_callbacks_setting(text)


def _reserved_models_validator(text: str) -> None:
    """Refuse a reserved-model entry that names no application or no model."""
    from serving.reserved_models import validate_reserved_models_setting

    validate_reserved_models_setting(text)


def _account_applications_validator(text: str) -> None:
    """Refuse an application that may have accounts made but is not named by a callback host."""
    from serving.utils.application_accounts import validate_account_applications_setting

    validate_account_applications_setting(text)


def _application_secrets_validator(text: str) -> None:
    """Refuse an application secret that is too short or names no application."""
    from serving.reserved_models import validate_application_secrets_setting

    validate_application_secrets_setting(text)


def _research_credentials_validator(text: str) -> None:
    """Refuse a research platform credential list the research API could not read."""
    from serving.servers.routers.research_auth import parse_credentials

    parse_credentials(text)


def _history_readers_validator(text: str) -> None:
    """Refuse a reader list the alert-history API could not read."""
    from serving.servers.routers.alert_history_auth import parse_readers

    parse_readers(text)


def _history_writers_validator(text: str) -> None:
    """Refuse a writer list the alert-history API could not read."""
    from serving.servers.routers.alert_history_auth import parse_writers

    parse_writers(text)


def _shared_secret_validator(text: str) -> None:
    """Refuse a shared token that is too short or cannot travel in a header."""
    from serving.utils.shared_secrets import validate_shared_secret

    validate_shared_secret(text)


_STATIC_ENTRIES: tuple[ConfigEntry, ...] = (
    *(
        ConfigEntry(
            key,
            category,
            description,
            type="text",
            setup=True,
            one_time=True,
            restart_required=restart,
            validator=_document_validator(key),
        )
        for key, category, description, restart in (
            (
                "MODEL_CATALOG",
                "models",
                "Model catalog as JSON. Add models and routes here or in Admin Routing. Credentials reference separate secret settings as ${NAME}.",
                True,
            ),
            (
                "ROUTING_POLICY",
                "application",
                "Optional routing policy as JSON. Omit to use the default Fixed router.",
                True,
            ),
            (
                "ALERT_RULES",
                "application",
                "Alert thresholds and rule switches as JSON. Omit to use built-in thresholds.",
                True,
            ),
            (
                "SITE_CONFIGURATION",
                "application",
                "Public site identity and feature policy as JSON. No file paths are accepted.",
                False,
            ),
            (
                "SITE_BRANDING",
                "application",
                "Public branding as JSON. Only validated public branding fields are accepted.",
                False,
            ),
        )
    ),
    ConfigEntry(
        "SSO_PROVIDERS",
        "application",
        "Single sign-on identity providers as JSON. Omit to offer no single sign-on. "
        "Each client secret references a separate secret setting as ${NAME}.",
        type="text",
        one_time=True,
        validator=_document_validator("SSO_PROVIDERS"),
    ),
    # --- general -----------------------------------------------------------
    _setting(
        "base_url",
        "general",
        "Public URL of this backend API: an origin trusted for sign-in requests and "
        "the default issuer of identity tokens. Links in emails use the frontend URL.",
        "str",
        setup=True,
        one_time=True,
    ),
    _setting(
        "frontend_url",
        "general",
        "Public URL of the console, used in email links (verification, password reset, "
        "approval). Must be absolute and reachable by your users.",
        "str",
        setup=True,
        one_time=True,
    ),
    ConfigEntry(
        "SITE_NAME",
        "general",
        "Name rendered into emails, broadcast templates and the docs assistant. Falls "
        "back to the active distribution manifest, then to HybridInference.",
        setup=True,
        one_time=True,
    ),
    ConfigEntry(
        "SITE_PUBLIC_BASE_URL",
        "general",
        "Public site URL rendered into backend-produced content. Falls back to the "
        "active distribution manifest.",
        one_time=True,
    ),
    ConfigEntry(
        "SITE_SUPPORT_EMAIL",
        "general",
        "Support address rendered into emails and help text. Falls back to the active "
        "distribution manifest.",
        setup=True,
        one_time=True,
    ),
    ConfigEntry(
        "SITE_QUOTA_NOTE",
        "general",
        "What users who run out of quota or ask for more are told, for example that "
        "quotas adjust with usage and load. Empty: they are told to email the support "
        "address.",
        one_time=True,
    ),
    ConfigEntry(
        "SITE_DOCS_URL",
        "general",
        "HTTPS documentation URL rendered into backend-produced content. Overrides the "
        "manifest's branding.",
        one_time=True,
    ),
    ConfigEntry(
        "LOG_LEVEL",
        "general",
        "Log level. DEBUG also shows every access-log line.",
        default="INFO",
        choices=("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"),
    ),
    ConfigEntry(
        "LOG_FORMAT",
        "general",
        "Log line format: json writes one JSON object per line; plain (or text) writes plain text.",
        default="plain",
        # The logger treats every value but "json" as plain text; "text" is
        # the spelling older deployments and the installation guide use.
        choices=("plain", "text", "json"),
        one_time=True,
    ),
    # --- security ----------------------------------------------------------
    _setting(
        "jwt_secret_key",
        "security",
        "Signs console session tokens. Generated on first boot; changing it signs every user out.",
        "str",
        secret=True,
        required=_auth_secret_required,
        generated=True,
        one_time=True,
    ),
    _setting(
        "api_key_secret",
        "security",
        "Hashes and encrypts user API keys. Generated on first boot. It cannot be "
        "changed: a new value would invalidate every API key.",
        "str",
        secret=True,
        required=_auth_secret_required,
        generated=True,
        immutable=True,
        one_time=True,
    ),
    _setting(
        "admin_token",
        "security",
        "Optional legacy bearer token for the admin API: at least 32 printable characters "
        "without spaces. Blank disables only this login path.",
        "str",
        secret=True,
        one_time=True,
        validator=_shared_secret_validator,
    ),
    _setting(
        "admin_emails",
        "security",
        "Comma-separated addresses whose accounts are made administrators when they sign "
        "in, at a token refresh or at a restart, while they keep the default role and "
        "their address is verified. With ADMIN_TWO_FACTOR_REQUIRED on, only once they "
        "have an authenticator. Each promotion is recorded in the audit log. Public "
        "sign-up refuses a listed address.",
        "list",
    ),
    # The bounds below keep one stored value from signing every user out: the
    # tokens are HMAC-signed with JWT_SECRET_KEY, and a lifetime past what a
    # timedelta holds fails every sign-in.
    _setting(
        "jwt_algorithm",
        "security",
        "HMAC algorithm that signs session tokens.",
        "str",
        choices=("HS256", "HS384", "HS512"),
        case_sensitive=True,
        one_time=True,
    ),
    _setting(
        "jwt_access_token_expire_minutes",
        "security",
        "Lifetime of a console access token, in minutes (at most 30 days).",
        "int",
        minimum=1,
        maximum=43_200,
        one_time=True,
    ),
    _setting(
        "jwt_refresh_token_expire_days",
        "security",
        "Lifetime of a console refresh token, in days (at most ten years).",
        "int",
        minimum=1,
        maximum=3650,
        one_time=True,
    ),
    _setting(
        "cookie_secure",
        "security",
        "Mark the refresh-token cookie Secure (sent over HTTPS only). Turn it off only "
        "for a plain-http local run. It also sets the prefix of the cookie's name: __Host- "
        "(__Secure- with a cookie domain) while it is on, none while it is off. Changing it "
        "renames the cookie, which signs every browser out once.",
        "bool",
        one_time=True,
    ),
    _setting(
        "cookie_domain",
        "security",
        "Domain attribute of the refresh-token cookie. Empty for a host-only cookie. While "
        "the cookie is Secure it also sets the prefix of the cookie's name: __Host- while "
        "this is empty, __Secure- once it is set. Changing it renames or moves the cookie, "
        "which signs every browser out once.",
        "str",
        one_time=True,
    ),
    _setting(
        "cookie_samesite",
        "security",
        "SameSite attribute of the refresh-token cookie.",
        "str",
        choices=("lax", "strict", "none"),
        one_time=True,
    ),
    _setting(
        "login_rate_limit_per_15min",
        "security",
        "Sign-in attempts allowed per email address or username from one client address in "
        "15 minutes (IPv6 is bucketed to /64).",
        "int",
        minimum=1,
    ),
    _setting(
        "login_account_rate_limit_per_15min",
        "security",
        "Sign-in attempts allowed per email address or username from all client addresses "
        "together in 15 minutes, bounding password guessing spread across many addresses. "
        "Only attempts that are let through count, so each address adds at most its "
        "per-address allowance.",
        "int",
        minimum=1,
    ),
    _setting(
        "login_rate_limit_per_hour_per_ip",
        "security",
        "Sign-in attempts allowed per client address in an hour.",
        "int",
        minimum=1,
    ),
    _setting(
        "auth_failure_block_enabled",
        "security",
        "Block a client address after repeated API-key authentication failures.",
        "bool",
    ),
    _setting(
        "auth_failure_block_threshold",
        "security",
        "Failures within the window that block an address (IPv6 is bucketed to /64).",
        "int",
        minimum=1,
    ),
    _setting(
        "auth_failure_block_window_sec",
        "security",
        "Window, in seconds, over which authentication failures are counted.",
        "int",
        minimum=1,
    ),
    _setting(
        "auth_failure_block_duration_sec",
        "security",
        "How long, in seconds, a blocked address stays blocked.",
        "int",
        minimum=1,
    ),
    _setting(
        "unresolved_auth_failure_block_threshold",
        "security",
        "Unresolved authentication failures within the window that block unresolved traffic.",
        "int",
        minimum=1,
    ),
    _setting(
        "unresolved_auth_failure_block_window_sec",
        "security",
        "Window, in seconds, over which unresolved authentication failures are counted.",
        "int",
        minimum=1,
    ),
    _setting(
        "unresolved_auth_failure_block_duration_sec",
        "security",
        "How long, in seconds, unresolved traffic stays blocked.",
        "int",
        minimum=1,
    ),
    _setting(
        "auth_failure_block_exempt_ips",
        "security",
        "Comma-separated addresses or CIDR ranges never blocked, such as a campus NAT "
        "or office gateway shared by many clients.",
        "list",
    ),
    _setting(
        "auth_failure_identify_caller",
        "security",
        "Look up whose API key was rejected, so authentication-failure logs and alerts "
        "can name the account. Costs one indexed query per failure.",
        "bool",
    ),
    # --- signup ------------------------------------------------------------
    _setting(
        "signup_notify_emails",
        "signup",
        "Comma-separated recipients of new-registration approval emails. Empty sends "
        "them to ADMIN_EMAILS.",
        "list",
    ),
    _setting(
        "signup_rate_limit_per_hour",
        "signup",
        "Signups allowed per client address in an hour.",
        "int",
        minimum=1,
    ),
    _setting(
        "signup_rate_limit_per_day",
        "signup",
        "Signups allowed per client address in a day.",
        "int",
        minimum=1,
    ),
    _setting(
        "signup_require_resolved_client_ip",
        "signup",
        "Reject signup when no client address can be resolved.",
        "bool",
    ),
    _setting(
        "unresolved_signup_rate_limit_per_hour",
        "signup",
        "Signups allowed per hour when no client address can be resolved.",
        "int",
        minimum=1,
    ),
    _setting(
        "unresolved_signup_rate_limit_per_day",
        "signup",
        "Signups allowed per day when no client address can be resolved.",
        "int",
        minimum=1,
    ),
    _setting(
        "turnstile_secret_key",
        "signup",
        "Cloudflare Turnstile secret key. Sign-up by email and every request for an SMS code then need a captcha; set the site key in the site branding first. Empty turns the captcha off.",
        "str",
        secret=True,
        one_time=True,
    ),
    # --- phone authentication -----------------------------------------------
    _setting(
        "sms_auth_enabled",
        "phone",
        "Enable phone registration, login and binding when SMS delivery is configured.",
        "bool",
    ),
    _setting(
        "sms_provider",
        "phone",
        "SMS verification provider. None disables delivery.",
        "str",
        choices=("none",),
        case_sensitive=True,
        one_time=True,
    ),
    _setting(
        "sms_default_country_code",
        "phone",
        "Optional country calling code for local input, without +; empty requires international format.",
        "str",
        one_time=True,
    ),
    _setting(
        "sms_allowed_prefixes",
        "phone",
        "Comma-separated allowed international prefixes, such as +86. Empty permits any prefix supported by the provider.",
        "str",
    ),
    _setting(
        "sms_otp_expire_seconds",
        "phone",
        "Verification code lifetime in seconds.",
        "int",
        minimum=60,
        maximum=600,
    ),
    _setting(
        "sms_otp_send_cooldown_seconds",
        "phone",
        "Minimum seconds between messages to one phone for the same kind of code.",
        "int",
        minimum=60,
    ),
    _setting(
        "sms_otp_send_per_phone_hour",
        "phone",
        "Messages to one phone per hour for each kind of code: signing in, signing up or binding, and confirming an account change.",
        "int",
        minimum=1,
    ),
    _setting(
        "sms_otp_send_per_phone_day",
        "phone",
        "Messages to one phone per day for each kind of code: signing in, signing up or binding, and confirming an account change.",
        "int",
        minimum=1,
    ),
    _setting(
        "sms_otp_send_per_ip_hour",
        "phone",
        "Messages requested by one client address per hour.",
        "int",
        minimum=1,
    ),
    _setting(
        "sms_otp_send_per_ip_day",
        "phone",
        "Messages requested by one client address per day.",
        "int",
        minimum=1,
    ),
    _setting(
        "sms_otp_send_unresolved_per_hour",
        "phone",
        "Messages requested per hour by all clients whose address could not be resolved, together.",
        "int",
        minimum=1,
    ),
    _setting(
        "sms_otp_send_unresolved_per_day",
        "phone",
        "Messages requested per day by all clients whose address could not be resolved, together.",
        "int",
        minimum=1,
    ),
    _setting(
        "sms_otp_max_attempts",
        "phone",
        "Maximum guesses for a verification code.",
        "int",
        minimum=1,
        maximum=10,
    ),
    _setting(
        "sms_otp_verify_per_phone_15min",
        "phone",
        "Guesses at the codes sent to one phone per fifteen minutes.",
        "int",
        minimum=1,
    ),
    _setting(
        "sms_otp_verify_per_ip_hour",
        "phone",
        "Verification attempts from one client address per hour.",
        "int",
        minimum=1,
    ),
    # --- email -------------------------------------------------------------
    _setting(
        "email_provider",
        "email",
        "Outgoing email transport: smtp, or cloudflare for Cloudflare Email Sending. Only "
        "the selected transport's settings apply; a loaded extension can offer others.",
        "str",
        # static_entries() lists every built-in and registered transport here.
        choices=("smtp",),
        case_sensitive=True,
        setup=True,
    ),
    _setting(
        "smtp_host",
        "email",
        "SMTP server host. Required while public signup requires email verification. "
        "The server's TLS certificate must be valid for this name.",
        "str",
        setup=True,
        required=_smtp_required,
        applies_when=_WITH_SMTP,
    ),
    _setting(
        "smtp_port",
        "email",
        "SMTP server port. Port 465 uses TLS from the start; any other port must offer STARTTLS.",
        "int",
        setup=True,
        minimum=1,
        maximum=65_535,
        applies_when=_WITH_SMTP,
    ),
    _setting(
        "smtp_user",
        "email",
        "SMTP user name. Required while public signup requires email verification.",
        "str",
        setup=True,
        required=_smtp_required,
        applies_when=_WITH_SMTP,
    ),
    _setting(
        "smtp_password",
        "email",
        "SMTP password. Required while public signup requires email verification.",
        "str",
        secret=True,
        setup=True,
        required=_smtp_required,
        applies_when=_WITH_SMTP,
    ),
    _setting(
        "cloudflare_account_id",
        "email",
        "Cloudflare account id (32 hexadecimal digits) whose Email Sending carries the mail. "
        "Required while public signup requires email verification.",
        "str",
        setup=True,
        required=_cloudflare_email_required,
        applies_when=_WITH_CLOUDFLARE,
    ),
    _setting(
        "cloudflare_email_api_token",
        "email",
        "Cloudflare API token with the Email Sending: Edit permission on that account. "
        "Required while public signup requires email verification.",
        "str",
        secret=True,
        setup=True,
        required=_cloudflare_email_required,
        applies_when=_WITH_CLOUDFLARE,
    ),
    _setting(
        "smtp_from_email",
        "email",
        "Sender address of outgoing mail, over SMTP or Cloudflare. With Cloudflare, its "
        "domain must be onboarded for Email Sending.",
        "str",
        setup=True,
    ),
    _setting(
        "smtp_from_name",
        "email",
        "Sender name of outgoing mail, over SMTP or Cloudflare.",
        "str",
        setup=True,
    ),
    # --- providers ---------------------------------------------------------
    _setting(
        "provider_route_types",
        "providers",
        "Route types the admin console may add per provider, as comma-separated "
        "provider=type[|type] entries (for example chutes=quota,openrouter=concurrency|"
        "on_demand). Unlisted providers may use any type.",
        "str",
        one_time=True,
    ),
    ConfigEntry(
        "CHUTES_BASE_URL",
        "providers",
        "Default base URL offered for new Chutes routes.",
        default="https://llm.chutes.ai/v1",
        one_time=True,
    ),
    ConfigEntry(
        "FEATHERLESS_BASE_URL",
        "providers",
        "Default base URL offered for new Featherless routes.",
        default="https://api.featherless.ai/v1",
        one_time=True,
    ),
    ConfigEntry(
        "MINIMAX_BASE_URL",
        "providers",
        "Default base URL offered for new MiniMax routes.",
        default="https://api.minimax.io/v1",
        one_time=True,
    ),
    ConfigEntry(
        "HF_TOKEN",
        "providers",
        "Hugging Face token for gated tokenizers on managed Nimbus instances.",
        secret=True,
    ),
    ConfigEntry(
        "LOCAL_API_KEY",
        "providers",
        "Shared secret for the local inference proxies. Also the documentation "
        "assistant's ingest key when RAG_GATEWAY_API_KEY is empty.",
        secret=True,
        restart_required=True,
        one_time=True,
    ),
    ConfigEntry(
        "MODEL_QUEUE_STATUS_URL",
        "providers",
        "Queue status address of an on-demand model host, as this backend reaches it "
        "(for example an HPC on-demand proxy's /status). Admin -> Batches -> Models "
        "shows the jobs it reports and the batch requests waiting for each model. Empty "
        "shows no queue.",
    ),
    ConfigEntry(
        "MODEL_QUEUE_STATUS_API_KEY",
        "providers",
        "Bearer key the queue status address requires. Empty uses LOCAL_API_KEY.",
        secret=True,
        fallback_key="LOCAL_API_KEY",
    ),
    # --- routing -----------------------------------------------------------
    _setting(
        "enable_routewise",
        "routing",
        "Make RouteWise the default router for every model that does not name one.",
        "bool",
        restart_required=True,
    ),
    _setting(
        "upstream_concurrency_enabled",
        "routing",
        "Cap this gateway's outbound concurrency per remote account, lowering it on "
        "every upstream 429 and probing back up after successes.",
        "bool",
        restart_required=True,
    ),
    _setting(
        "upstream_concurrency_initial_limit",
        "routing",
        "Starting outbound concurrency per remote account.",
        "int",
        restart_required=True,
    ),
    _setting(
        "upstream_concurrency_max_limit",
        "routing",
        "Highest outbound concurrency per remote account.",
        "int",
        restart_required=True,
    ),
    _setting(
        "upstream_concurrency_probe_success_interval",
        "routing",
        "Successful (HTTP 200) responses between upward probes of the limit.",
        "int",
        restart_required=True,
    ),
    _setting(
        "upstream_concurrency_acquire_timeout_sec",
        "routing",
        "Seconds a request waits for an outbound slot before failing over. Keep it well "
        "under the client request timeout.",
        "float",
        restart_required=True,
    ),
    ConfigEntry(
        "ROUTER_HEALTH_EWMA_ALPHA",
        "routing",
        "Smoothing factor of each endpoint's availability average.",
        type="float",
        default="0.1",
        restart_required=True,
        minimum=0,
        maximum=1,
    ),
    ConfigEntry(
        "CIRCUIT_FAILURE_THRESHOLD",
        "routing",
        "Consecutive failures that open an endpoint's circuit breaker.",
        type="int",
        default="3",
        restart_required=True,
        minimum=1,
    ),
    ConfigEntry(
        "CIRCUIT_COOLDOWN_SECONDS",
        "routing",
        "Seconds an open circuit waits before letting a probe through.",
        type="float",
        default="30",
        restart_required=True,
        minimum=0,
    ),
    ConfigEntry(
        "CIRCUIT_MIN_AVAILABILITY",
        "routing",
        "Availability below which an endpoint's circuit opens.",
        type="float",
        default="0.7",
        restart_required=True,
        minimum=0,
        maximum=1,
    ),
    ConfigEntry(
        "CIRCUIT_CALLER_WINDOW_SECONDS",
        "routing",
        "Seconds after one caller's counted failure on an endpoint during which its "
        "repeat failures there do not count toward opening the circuit, if the "
        "endpoint has served another caller since. Also how recent another "
        "caller's failure must be, unless it is part of the current run of "
        "failures, for one caller's failures to open the circuit. 0 stops telling "
        "callers apart: every failure counts and can open the circuit.",
        type="float",
        default="60",
        restart_required=True,
        minimum=0,
    ),
    ConfigEntry(
        "ROUTING_AFFINITY_ENABLED",
        "routing",
        "Keep a caller on the endpoint that already holds its prompt cache.",
        type="bool",
        default="1",
        flag=True,
    ),
    ConfigEntry(
        "ROUTING_AFFINITY_MAX_AGE_SEC",
        "routing",
        "Longest a caller stays pinned to one endpoint, in seconds. 0 removes the cap.",
        type="int",
        default="86400",
        minimum=0,
    ),
    ConfigEntry(
        "ROUTING_PREFILL_AWARE_ENABLED",
        "routing",
        "Steer requests away from endpoints busy with large prompt prefills.",
        type="bool",
        default="1",
        flag=True,
    ),
    ConfigEntry(
        "ROUTING_PREFILL_ELEPHANT_TOKENS",
        "routing",
        "Un-cached prompt tokens at which a request counts as a very large prefill.",
        type="int",
        default="200000",
        minimum=0,
    ),
    ConfigEntry(
        "ROUTING_PREFILL_ELEPHANT_LIMIT",
        "routing",
        "Very large prefills one endpoint may run at once.",
        type="int",
        default="1",
        minimum=0,
    ),
    ConfigEntry(
        "ROUTING_PREFILL_INTERVENE_TOKENS",
        "routing",
        "In-flight prefill backlog at which load starts overriding the weighted choice.",
        type="int",
        default="50000",
        minimum=0,
    ),
    ConfigEntry(
        "ROUTING_PREFILL_AFFINITY_CEILING",
        "routing",
        "Backlog above which a caller's endpoint pin is ignored for one request.",
        type="int",
        default="150000",
        minimum=0,
    ),
    ConfigEntry(
        "ROUTING_PREFILL_HINT_TTL_SEC",
        "routing",
        "Seconds a remembered prompt size discounts a warm continuation. Keep it below "
        "the local backends' idle stop.",
        type="int",
        default="1200",
        minimum=0,
    ),
    ConfigEntry(
        "ROUTING_PRIORITY_INTERACTIVE",
        "routing",
        "sglang scheduling priority of ordinary requests.",
        type="int",
        default="20",
        minimum=0,
    ),
    ConfigEntry(
        "ROUTING_PRIORITY_LARGE",
        "routing",
        "sglang scheduling priority of large prompts.",
        type="int",
        default="15",
        minimum=0,
    ),
    ConfigEntry(
        "ROUTING_PRIORITY_ELEPHANT",
        "routing",
        "sglang scheduling priority of very large prompts.",
        type="int",
        default="0",
        minimum=0,
    ),
    ConfigEntry(
        "UPSTREAM_COMPLETION_TIMEOUT_S",
        "routing",
        "Total seconds allowed for a non-streaming upstream completion.",
        type="float",
        default="600",
        minimum=1,
    ),
    ConfigEntry(
        "STREAM_IDLE_TIMEOUT_SECONDS",
        "routing",
        "Seconds an upstream stream may stay silent after its first frame. 0 or less "
        "turns the check off.",
        type="float",
        default="180",
    ),
    ConfigEntry(
        "STREAM_FIRST_BYTE_TIMEOUT_SECONDS",
        "routing",
        "Seconds to wait for an upstream stream's first frame. Empty or 0 waits without a limit.",
        type="float",
    ),
    ConfigEntry(
        "STREAM_MAX_IDLE_S",
        "routing",
        "Seconds the Anthropic Messages endpoint waits between upstream frames.",
        type="int",
        default="240",
        minimum=1,
    ),
    ConfigEntry(
        "STREAM_MAX_FIRST_FRAME_IDLE_S",
        "routing",
        "Seconds the Anthropic Messages endpoint waits for the first upstream frame. "
        "Never less than STREAM_MAX_IDLE_S.",
        type="int",
        default="300",
        minimum=1,
    ),
    ConfigEntry(
        "SMALL_MAXTOK_REASONING_TARGET",
        "routing",
        "Model that serves tiny-max_tokens Messages calls aimed at a reasoning model, "
        "when that reroute is switched on.",
        default="qwen3.6-35b",
    ),
    ConfigEntry(
        "SMALL_MAXTOK_REASONING_THRESHOLD",
        "routing",
        "max_tokens at or below which a Messages call counts as tiny. 0 turns the reroute off.",
        type="int",
        default="64",
        minimum=0,
    ),
    ConfigEntry(
        "SMALL_MAXTOK_REASONING_FLOOR",
        "routing",
        "Output budget a rerouted tiny call receives.",
        type="int",
        default="512",
        minimum=1,
    ),
    ConfigEntry(
        "HTTP_IDLE_TIMEOUT_SECONDS",
        "routing",
        "Close an accepted connection after this many seconds with no bytes in either "
        "direction, including one whose next request never finishes arriving. Uvicorn's "
        "keep-alive timer stops on the first byte and does not start again until the "
        "response completes. 0 disables it. Kept above the request and stream-idle "
        "clocks so a slow prefill still gets a 504 instead of a dropped connection.",
        type="float",
        default="600",
        minimum=0,
    ),
    ConfigEntry(
        "REQUEST_TIMEOUT_SECONDS",
        "routing",
        "Seconds before a request that has not started responding gets a 504.",
        type="float",
        default="120",
        minimum=1,
    ),
    ConfigEntry(
        "STREAM_REQUEST_TIMEOUT_SECONDS",
        "routing",
        "Total seconds a streaming response may run. 0 or less removes the cap.",
        type="float",
        default="3600",
    ),
    # Read per request by serving.servers.middleware.body_limit, which falls
    # back to the same default for a missing or invalid value and holds a
    # larger one to the same maximum.
    ConfigEntry(
        "REQUEST_MAX_BODY_MB",
        "routing",
        "Largest request body, in MiB, the gateway reads; a larger one gets 413 before "
        "it is parsed. Raise it for requests that carry many images or long media, up "
        "to 256. Batch uploads keep their own limit, BATCH_MAX_BODY_MB.",
        type="int",
        default="32",
        minimum=1,
        maximum=256,
    ),
    # Read each time a cut-off stream is billed, by
    # serving.adapters.dispatch_watch.hidden_reasoning_rate, which falls back to
    # the same default for a missing or invalid value.
    ConfigEntry(
        "HIDDEN_REASONING_TOKENS_PER_SECOND",
        "routing",
        "Fastest an upstream is taken to generate reasoning it does not show, in tokens "
        "per second. A stream the client cuts off after such reasoning, before the "
        "upstream reported its usage, is billed at least this many output tokens for "
        "each second since the request was sent, up to the output cap it was sent "
        "with. Keep it at or above the fastest such route: below a route's real speed, "
        "a cut stream there is billed less than the upstream charges.",
        type="int",
        default="2000",
        minimum=1,
    ),
    # --- batch inference ---------------------------------------------------
    # Read through serving.batch.config, which falls back to the same defaults
    # and bounds; tests/unit/serving/config/test_app_config_registry.py holds the two
    # to each other.
    ConfigEntry(
        "BATCH_ENABLED",
        "batch",
        "Serve batch inference (/v1/batches) and run its worker, and offer the console's "
        "Batches page. Off, user/API batch data and write routes answer 404, the dashboard "
        "hides the entry and no queued request starts; stored batches are kept. Capability "
        "discovery and administrator operational controls remain available.",
        type="bool",
        default="1",
        flag=True,
    ),
    ConfigEntry(
        "BATCH_MIN_ROLE",
        "batch",
        "Lowest role that may submit batches and change a batch webhook. A queued request "
        "starts only while its owner still holds this role. While Batch is enabled, owners below it can "
        "read, download, cancel and delete their own batches and read or remove their "
        "webhook; they keep the dashboard's Batches entry while they have any.",
        default="internal",
        choices=("free", "pro", "internal", "admin"),
    ),
    ConfigEntry(
        "BATCH_MODEL_CONCURRENCY",
        "batch",
        "Batch requests a model runs at once, across the whole deployment, when it has "
        "no cap of its own. Per-model caps are set on the admin Settings page, under "
        "Batch Concurrency; this is only the default. 0 pauses batch work on every "
        "model without a cap.",
        type="int",
        default="64",
        minimum=0,
    ),
    ConfigEntry(
        "BATCH_YIELD_TO_INTERACTIVE",
        "batch",
        "Count interactive requests in flight on a model against its batch cap, so "
        "batch work backs off while the model is busy.",
        type="bool",
        default="1",
        flag=True,
    ),
    ConfigEntry(
        "BATCH_MAX_REQUESTS",
        "batch",
        "Requests one batch may hold.",
        type="int",
        default="50000",
        minimum=1,
    ),
    ConfigEntry(
        "BATCH_MAX_BODY_MB",
        "batch",
        "Largest batch submission, in MiB. A larger request body is refused.",
        type="int",
        default="32",
        minimum=1,
    ),
    ConfigEntry(
        "BATCH_MAX_ACTIVE_PER_USER",
        "batch",
        "Batches one user may have queued or running at once. Another is refused until "
        "one finishes.",
        type="int",
        default="10",
        minimum=1,
    ),
    ConfigEntry(
        "BATCH_COMPLETION_WINDOW_HOURS",
        "batch",
        "Hours a new batch has to finish, at most a week. Requests not started by then "
        "expire; those already running finish. 0 means no limit: new batches, inline "
        "and from a file, never expire and run until every request is done, however "
        "long upstream capacity takes. A change applies to batches created afterwards.",
        type="int",
        default="24",
        minimum=0,
        maximum=168,
    ),
    ConfigEntry(
        "BATCH_RETENTION_DAYS",
        "batch",
        "Days a finished batch and its results are kept before they are deleted. A "
        "change applies to batches created afterwards.",
        type="int",
        default="7",
        minimum=1,
    ),
    ConfigEntry(
        "BATCH_SHARED_INTERACTIVE_LOAD",
        "batch",
        "Count the interactive requests in flight on every gateway process, not only "
        "this one, when batch work yields to interactive traffic. If that shared count "
        "cannot be read, no new batch request starts until it can.",
        type="bool",
        default="1",
        flag=True,
        one_time=True,
    ),
    ConfigEntry(
        "BATCH_MAX_QUEUED_REQUESTS_PER_USER",
        "batch",
        "Unfinished batch requests one user may have across all their batches. A batch "
        "that would go past it is refused, however it is split.",
        type="int",
        default="100000",
        minimum=1,
    ),
    ConfigEntry(
        "BATCH_MAX_CREATES_PER_HOUR",
        "batch",
        "Batches one user may create in any hour, finished, cancelled and failed ones "
        "included: a finished batch stops counting toward the other caps, but its "
        "requests and results are kept for BATCH_RETENTION_DAYS. Another is refused "
        "until the hour has passed.",
        type="int",
        default="60",
        minimum=1,
    ),
    *(
        ConfigEntry(
            f"BATCH_ROLE_CONCURRENCY_{role.upper()}",
            "batch",
            f"Batch requests one {role} user may have running at once, across every "
            "model (counted per gateway process). Separate from the role's interactive concurrency limit: batch work "
            "neither waits on nor takes the slots of the user's own interactive requests. "
            "0 removes this cap (the per-model batch limits still apply).",
            type="int",
            default=str(default),
            minimum=0,
        )
        for role, default in (("free", 8), ("pro", 16), ("internal", 64), ("admin", 64))
    ),
    ConfigEntry(
        "BATCH_INTERACTIVE_RESERVE",
        "batch",
        "Slots of every model's batch cap always left free for interactive requests, on "
        "top of those interactive requests already in flight take (while batch work "
        "yields to interactive traffic). 0 keeps no extra room.",
        type="int",
        default="0",
        minimum=0,
    ),
    ConfigEntry(
        "BATCH_QUEUED_ALERT_HOURS",
        "batch",
        "Hours a model may answer batch requests with 'waiting for capacity' (an "
        "on-demand model whose GPU job is queued) before one alert says so; it resolves "
        "when the model next serves a batch request. Shorter waits alert nothing. 0 "
        "never alerts.",
        type="int",
        default="6",
        minimum=0,
    ),
    ConfigEntry(
        "BATCH_MAX_LINE_KB",
        "batch",
        "Largest line of an uploaded batch input file, in KiB.",
        type="int",
        default="4096",
        minimum=1,
    ),
    ConfigEntry(
        "BATCH_MAX_RESULT_KB",
        "batch",
        "Largest response one batch request may store, in KiB. A larger response fails "
        "the request with result_too_large.",
        type="int",
        default="4096",
        minimum=1,
    ),
    ConfigEntry(
        "BATCH_MAX_RESULTS_MB_PER_BATCH",
        "batch",
        "Responses one batch may store in all, in MiB (counted by each gateway process "
        "from the results it records). Once a batch's results reach it, a response that "
        "does not fit fails with result_too_large, and so does every request of that "
        "batch still to run, without running. 0 removes the limit.",
        type="int",
        default="8192",
        minimum=0,
    ),
    ConfigEntry(
        "BATCH_FILES_MAX_TOTAL_MB_PER_USER",
        "batch",
        "Uploaded batch input files one user may keep at once, in MiB.",
        type="int",
        default="512",
        minimum=1,
    ),
    ConfigEntry(
        "BATCH_FILE_UPLOADS_PER_HOUR",
        "batch",
        "Batch input files one user may upload per hour, uploads that failed included.",
        type="int",
        default="60",
        minimum=1,
    ),
    ConfigEntry(
        "BATCH_FILE_RETENTION_DAYS",
        "batch",
        "Days an uploaded batch input file is kept before it is deleted.",
        type="int",
        default="30",
        minimum=1,
    ),
    ConfigEntry(
        "BATCH_ANTHROPIC_VERSIONS",
        "batch",
        "Comma-separated anthropic-version values a new /v1/messages batch may name. "
        "Known versions: 2023-06-01, 2026-10-21. A batch with any other version is "
        "refused.",
        default="2023-06-01,2026-10-21",
        one_time=True,
    ),
    ConfigEntry(
        "BATCH_WEBHOOK_ALLOW_PRIVATE_TARGETS",
        "batch",
        "Let batch webhooks reach private, loopback and link-local addresses. For "
        "isolated test deployments only: on, a user can make the gateway send requests "
        "into its own network. Cloud metadata addresses stay refused.",
        type="bool",
        default="0",
        flag=True,
        one_time=True,
    ),
    # --- network -----------------------------------------------------------
    _setting(
        "cors_allowed_origins",
        "network",
        "Comma-separated browser origins allowed to call this API with credentials, each "
        "one origin such as https://console.example.com. '*' and 'null' are refused: "
        "either would let any site read what a signed-in browser is sent.",
        "list",
    ),
    _setting(
        "trusted_proxies",
        "network",
        "Comma-separated CIDR ranges of the proxies allowed to assert the client "
        "address through X-Forwarded-For or X-Real-IP. Use the narrowest ranges "
        "possible, such as one reverse proxy's /32.",
        "list",
    ),
    _setting(
        "trusted_direct_client_networks",
        "network",
        "Comma-separated private networks whose direct connections are individual "
        "clients rather than shared proxies.",
        "list",
    ),
    _setting(
        "trust_proxy_headers",
        "network",
        "Interpret forwarding headers from TRUSTED_PROXIES at all.",
        "bool",
    ),
    _setting(
        "trusted_cloudflare_networks",
        "network",
        "Comma-separated CIDR ranges of the peers allowed to assert CF-Connecting-IP.",
        "list",
    ),
    _setting(
        "trust_cloudflare_headers",
        "network",
        "Prefer CF-Connecting-IP from TRUSTED_CLOUDFLARE_NETWORKS. Requires TRUST_PROXY_HEADERS.",
        "bool",
    ),
    _setting(
        "trust_x_real_ip",
        "network",
        "Accept X-Real-IP from trusted proxies. Requires TRUST_PROXY_HEADERS.",
        "bool",
    ),
    ConfigEntry(
        "ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS",
        "network",
        "Let administrators save and probe provider Base URLs, and the model queue status "
        "address, on private, loopback and link-local addresses (self-hosted engines), and "
        "let single sign-on reach an identity provider there. Off refuses them when saved "
        "or probed and at connect time, for a gateway kept apart from its own network; "
        "routes saved earlier keep serving. Cloud metadata addresses are always refused.",
        type="bool",
        default="1",
        flag=True,
    ),
    # --- alerts ------------------------------------------------------------
    _setting(
        "alerts_enabled",
        "alerts",
        "Run the in-process alert engine.",
        "bool",
        restart_required=True,
    ),
    _setting(
        "slack_alerts_webhook_url",
        "alerts",
        "Slack webhook for alerts. Empty uses SLACK_WEBHOOK_URL. Saved together with the "
        "WeCom channel it alternates with. Part of the alerts.runtime group: applies without "
        "a restart once the group is activated, after a restart until then.",
        "str",
        secret=True,
        fallback_key="SLACK_WEBHOOK_URL",
        restart_required=True,
        one_time=True,
    ),
    _setting(
        "wecom_alerts_webhook_url",
        "alerts",
        "WeCom group-bot webhook for alerts. Empty disables the WeCom channel; setting it also "
        "runs the failed-request detector. Part of the alerts.runtime group.",
        "str",
        secret=True,
        restart_required=True,
        one_time=True,
    ),
    _setting(
        "slack_webhook_url",
        "alerts",
        "Slack webhook for the failed-request alerter, and for alerts when "
        "SLACK_ALERTS_WEBHOOK_URL is empty. Empty, with WECOM_ALERTS_WEBHOOK_URL empty too, "
        "pauses the failed-request alerter. Part of the alerts.runtime group.",
        "str",
        secret=True,
        restart_required=True,
        one_time=True,
    ),
    _setting(
        "failed_request_alert_threshold",
        "alerts",
        "Failed requests within the window that page.",
        "int",
        restart_required=True,
    ),
    _setting(
        "failed_request_alert_window_minutes",
        "alerts",
        "Window, in minutes, over which failed requests are counted.",
        "int",
        restart_required=True,
    ),
    _setting(
        "failed_request_alert_cooldown_minutes",
        "alerts",
        "Minutes between repeated failed-request pages.",
        "int",
        restart_required=True,
    ),
    _setting(
        "failed_request_alert_rate",
        "alerts",
        "Failing fraction of a window that pages on its own. 0 turns the rate rule off.",
        "float",
        restart_required=True,
    ),
    _setting(
        "failed_request_alert_rate_min_count",
        "alerts",
        "Requests a window needs before the rate rule applies.",
        "int",
        restart_required=True,
    ),
    ConfigEntry(
        "DEPLOYMENT_ENV",
        "alerts",
        "Environment name shown on alerts, such as production or staging. Empty infers "
        "it from BASE_URL.",
        one_time=True,
    ),
    ConfigEntry(
        "ENVIRONMENT",
        "alerts",
        "Older name of DEPLOYMENT_ENV, used while DEPLOYMENT_ENV is empty.",
        one_time=True,
    ),
    ConfigEntry(
        "ALERT_HISTORY_ENABLED",
        "alerts",
        "Keep a history of every backend alert, suppression and delivery result in the "
        "gateway database, and accept history from sources with a writer credential. On "
        "whenever the gateway has a database; false turns capture off, and history already "
        "stored stays readable. Nothing is deleted automatically.",
        type="bool",
        default="true",
        restart_required=True,
        one_time=True,
    ),
    ConfigEntry(
        "ALERT_HISTORY_DEPLOYMENT_ID",
        "alerts",
        "Deployment id written on this gateway's alert history and matched by reader "
        "credentials. Empty is 'default'.",
        restart_required=True,
        one_time=True,
    ),
    ConfigEntry(
        "ALERT_HISTORY_READ_CREDENTIALS",
        "alerts",
        "JSON list of read-only alert-history credentials: SHA-256 of each token, the "
        "deployments and environments it may read, and its expiry. Tokens themselves are "
        "never stored.",
        type="text",
        secret=True,
        one_time=True,
        validator=_history_readers_validator,
    ),
    ConfigEntry(
        "ALERT_HISTORY_WRITER_CREDENTIALS",
        "alerts",
        "JSON list of alert-history source credentials: SHA-256 of each token and the "
        "source, namespace, deployment and environments it may write, and its expiry.",
        type="text",
        secret=True,
        one_time=True,
        validator=_history_writers_validator,
    ),
    # --- integrations ------------------------------------------------------
    ConfigEntry(
        "IDENTITY_JWT_PRIVATE_KEY",
        "integrations",
        "Unencrypted RSA private key (PEM, 2048 bits or more) that signs identity tokens "
        "for the cloud agent and the research platform. Empty means this gateway issues none.",
        type="text",
        secret=True,
    ),
    ConfigEntry(
        "IDENTITY_JWT_RETIRING_PUBLIC_KEYS",
        "integrations",
        "Public keys still published while a key rotation drains, as concatenated PEMs.",
        type="text",
    ),
    ConfigEntry(
        "IDENTITY_ISSUER",
        "integrations",
        "Issuer stamped on identity tokens: this gateway's public origin, no trailing "
        "slash. Empty uses BASE_URL.",
    ),
    ConfigEntry(
        "IDENTITY_ALLOWED_REDIRECTS",
        "integrations",
        "Comma-separated callback URLs of the cloud agent (identity client cloud-agent) an "
        "authorization code may be delivered to, matched exactly.",
        type="list",
    ),
    ConfigEntry(
        "IDENTITY_OPENEVAL_REDIRECTS",
        "integrations",
        "Comma-separated callback URLs of the research platform (identity client openeval) an "
        "authorization code may be delivered to, matched exactly, such as "
        "https://research.example.org/auth/callback. Empty means researchers cannot sign in "
        "to it with their accounts here.",
        type="list",
    ),
    ConfigEntry(
        "API_KEY_AUTHORIZATION_CALLBACKS",
        "integrations",
        "Comma-separated callback URLs of the applications that may ask a signed-in user to "
        "create an API key on their account, such as https://app.example.org/callback. A "
        "callback must match one in scheme, host, port and path; its query string is the "
        "application's own. https only, http for localhost and 127.0.0.1. Empty turns API key "
        "authorization off.",
        type="list",
        validator=_callbacks_validator,
    ),
    ConfigEntry(
        "API_KEY_AUTHORIZATION_RESERVED_MODELS",
        "integrations",
        "Comma-separated <application>=<model> pairs, such as agent.example.org=model-a. The "
        "application is the host of its API key authorization callback, as the consent page "
        "shows it; the model is a canonical model id. A model listed here is listed for and "
        "served to requests that carry an API key that application created through API key "
        "authorization and the application's secret, whatever the user's role, to "
        "administrators, and to no other caller. Every other limit still applies. Empty "
        "reserves no model.",
        type="list",
        validator=_reserved_models_validator,
    ),
    ConfigEntry(
        "API_KEY_AUTHORIZATION_APPLICATION_SECRETS",
        "integrations",
        "Comma-separated <application>=<secret> pairs: the secret each application sends in "
        "the X-Application-Secret header to reach the models reserved for it. The application "
        "is the host of its API key authorization callback; a secret is at least 32 printable "
        "characters without spaces or commas. To replace a secret, list the new one beside the "
        "old, change the application, then remove the old. An application without a secret "
        "reaches no reserved model.",
        secret=True,
        validator=_application_secrets_validator,
    ),
    ConfigEntry(
        "API_KEY_AUTHORIZATION_ACCOUNT_APPLICATIONS",
        "integrations",
        "Comma-separated applications, each named by the host of its API key authorization "
        "callback, that may have this gateway make accounts for their own users: its server "
        "sends POST /v1/auth/application-accounts with its secret and a random handle per user, "
        "and gets an API key on the account that handle stands for, made the first time. Such "
        "an account has no email, password or phone, and is reached only through its handle, "
        "never matched by email. The application needs a secret in "
        "API_KEY_AUTHORIZATION_APPLICATION_SECRETS. Empty turns this off.",
        type="list",
        validator=_account_applications_validator,
    ),
    ConfigEntry(
        "API_KEY_AUTHORIZATION_ACCOUNTS_PER_HOUR",
        "integrations",
        "How many accounts each application listed in "
        "API_KEY_AUTHORIZATION_ACCOUNT_APPLICATIONS may have made in an hour. Accounts it "
        "already made still get keys past it. 0 makes no new account.",
        type="int",
        default="60",
        minimum=0,
    ),
    ConfigEntry(
        "GATEWAY_GRANT_DISPATCH_TOKEN",
        "integrations",
        "Shared secret the cloud agent's control plane presents to mint inference grants "
        "and read the internal API: at least 32 printable characters without spaces. Empty "
        "turns the internal API off.",
        secret=True,
        validator=_shared_secret_validator,
    ),
    ConfigEntry(
        "RESEARCH_PLATFORM_CREDENTIALS",
        "integrations",
        "JSON list of the research platform's credentials for the research API "
        "(/internal/research): the id, the SHA-256 of each token and its expiry, such as "
        '[{"id": "openeval-1", "sha256": "<64 hex>", "expires_at": "2027-06-30T00:00:00Z"}]. '
        "Tokens themselves are never stored. A credential proposes stopped research "
        "experiments, stops and deletes them, and reads their metrics; only an administrator "
        "starts one. Empty turns the research API off.",
        type="text",
        secret=True,
        one_time=True,
        validator=_research_credentials_validator,
    ),
    ConfigEntry(
        "OPENINFRA_INGEST_TOKEN",
        "integrations",
        "Bearer token the OpenInfra reporters on GPU hosts present to POST "
        "/internal/openinfra/ingest: at least 32 printable characters without spaces. Empty "
        "turns ingestion off. Publishing what they collect at /openinfra is the site "
        "configuration's features.openinfra.",
        secret=True,
        validator=_shared_secret_validator,
    ),
    ConfigEntry(
        "OPENINFRA_ENGINE_ORDER",
        "integrations",
        "Engine names, comma-separated, in the order the /openinfra page shows their tabs. "
        "Engines not listed follow, the one that served the most tokens in the last day first.",
        type="list",
    ),
    ConfigEntry(
        "OPENINFRA_RETIRED_ENGINES",
        "integrations",
        "Engine ids, comma-separated, left out of the /openinfra page, its served totals, "
        "history and exports. What they reported stays stored.",
        type="list",
    ),
    ConfigEntry(
        "OPENINFRA_HISTORY_PASSWORD",
        "integrations",
        "Password a reader of the /openinfra page gives to draw more than 7,200 points a "
        "line, such as five-second points over more than ten hours. Empty, the page serves "
        "no history that fine.",
        secret=True,
    ),
    ConfigEntry(
        "OPENINFRA_RETENTION_DAYS",
        "integrations",
        "Days the per-second OpenInfra samples and request events stay in the database "
        "once their week is archived to OPENINFRA_ARCHIVE_DIR. Rollups are kept. 0 keeps "
        "everything.",
        type="int",
        default="7",
        minimum=0,
    ),
    ConfigEntry(
        "OPENINFRA_DELETE_UNARCHIVED",
        "integrations",
        "Delete OpenInfra samples and request events past OPENINFRA_RETENTION_DAYS even "
        "while OPENINFRA_ARCHIVE_DIR is unset, so they are never archived. Off, a gateway "
        "without an archive directory keeps them all.",
        type="bool",
        default="0",
        flag=True,
    ),
    ConfigEntry(
        "RAG_API_KEY",
        "integrations",
        "API key the documentation assistant uses for its own gateway calls. Empty "
        "disables the assistant.",
        secret=True,
    ),
    ConfigEntry(
        "RAG_API_BASE_URL",
        "integrations",
        "This gateway's own OpenAI-compatible address, as the documentation assistant reaches it.",
        default="http://localhost:8080/v1",
    ),
    ConfigEntry(
        "RAG_EMBEDDER",
        "integrations",
        "How the documentation assistant embeds text: gateway, or the offline hash fallback.",
        default="gateway",
        choices=("gateway", "hash"),
    ),
    ConfigEntry("RAG_EMBED_MODEL", "integrations", "Embedding model.", default="bge-m3"),
    ConfigEntry(
        "RAG_CHAT_MODEL",
        "integrations",
        "Model that writes the documentation assistant's answers.",
        default="qwen3.6-35b",
    ),
    ConfigEntry(
        "RAG_TOP_K",
        "integrations",
        "Passages retrieved per question.",
        type="int",
        default="4",
        minimum=1,
    ),
    ConfigEntry(
        "RAG_MAX_TOKENS",
        "integrations",
        "Output budget of an answer.",
        type="int",
        default="1024",
        minimum=1,
    ),
    ConfigEntry(
        "RAG_TEMPERATURE",
        "integrations",
        "Sampling temperature of an answer.",
        type="float",
        default="0.3",
        minimum=0,
    ),
    ConfigEntry(
        "RAG_INDEX_PATH",
        "integrations",
        "Prebuilt documentation index. Empty uses the distribution overlay's.",
    ),
    ConfigEntry(
        "RAG_CORPUS_DIR",
        "integrations",
        "Documentation source the ingest tool reads. Empty uses the distribution overlay's.",
    ),
    ConfigEntry(
        "RAG_CHUNK_MAX_CHARS",
        "integrations",
        "Largest chunk the ingest tool cuts, in characters.",
        type="int",
        default="1200",
        minimum=1,
    ),
    ConfigEntry(
        "RAG_CHUNK_OVERLAP_CHARS",
        "integrations",
        "Characters shared by neighboring chunks.",
        type="int",
        default="150",
        minimum=0,
    ),
    ConfigEntry(
        "RAG_GATEWAY_BASE_URL",
        "integrations",
        "Gateway the ingest tool embeds through.",
        default="http://localhost:8080/v1",
    ),
    ConfigEntry(
        "RAG_GATEWAY_API_KEY",
        "integrations",
        "API key the ingest tool embeds with. Empty uses LOCAL_API_KEY.",
        secret=True,
        fallback_key="LOCAL_API_KEY",
    ),
    _setting("qdrant_base_url", "integrations", "Qdrant vector database URL.", "str"),
    _setting("qdrant_api_key", "integrations", "Qdrant API key.", "str", secret=True),
    # --- privacy -----------------------------------------------------------
    _setting(
        "db_store_full_content",
        "privacy",
        "Store prompts and responses verbatim in the request log. Off, they are never "
        "written. Weigh your users' expectations before turning it on.",
        "bool",
        restart_required=True,
        one_time=True,
    ),
    _setting(
        "erasure_fence_secret",
        "privacy",
        "Key for the records that keep deleted accounts deleted. Empty uses "
        "API_KEY_SECRET. It cannot be changed once the gateway has started with either: "
        "the deletion records are tied to it.",
        "str",
        secret=True,
        restart_required=True,
        immutable=True,
        fallback_key="API_KEY_SECRET",
        one_time=True,
    ),
    _setting(
        "erasure_fence_protocol_ready",
        "privacy",
        "Allow permanent account deletion. Leave it off until every process that writes "
        "the request log checks the erasure fence.",
        "bool",
        one_time=True,
    ),
)

#: Names that stay in the environment: needed before the database is reachable,
#: or describing the container and network rather than the application.
ENVIRONMENT_ONLY: Mapping[str, str] = {
    "DB_HOST": "database connection",
    "DB_PORT": "database connection",
    "DB_NAME": "database connection",
    "DB_USER": "database connection",
    "DB_PASSWORD": "database connection",
    "DB_PASSWORD_FILE": "database connection",
    "DB_ENABLED": "database connection",
    "LOG_FILE": "process wiring",
    "BACKEND_EXTENSIONS": "process wiring: imports code at boot",
    "GEOIP_COUNTRY_DB": "process wiring",
    "GEOIP_COUNTRY_PROVIDER": "process wiring",
    "OPENINFRA_ARCHIVE_DIR": "process wiring: a directory on the gateway's filesystem",
    "NIMBUS_RUNTIME_DIR": "process wiring: a directory on the gateway's filesystem",
    "NIMBUS_TOKENIZER_ROOT": "process wiring: a directory on the gateway's filesystem",
    "WEB_CONCURRENCY": "process wiring",
    "UVICORN_WORKERS": "process wiring",
    "GUNICORN_WORKERS": "process wiring",
    "SUPERVISOR_RESTARTS_BACKEND": "process wiring: declares the supervisor's restart policy",
    "HANDOFF_TOKEN": "process wiring: the release's credential for draining and sealing "
    "this process",
    "REFRESH_TOKEN_COOKIE_NAME": "process wiring: the console container reads the same name",
    "ADMIN_TWO_FACTOR_REQUIRED": "security: a session holding administrator access must not "
    "be able to switch its own second factor off",
    "TWO_FACTOR_STEP_UP_MINUTES": "security: belongs with ADMIN_TWO_FACTOR_REQUIRED",
    "PLAYGROUND_MCP_ALLOWED_HOSTS": "network wiring: which internal MCP servers the gateway "
    "may reach",
    "TRUST_KUBERNETES_PROXY_DISCOVERY": "network wiring: opt-in authenticated proxy discovery",
    "KUBERNETES_PROXY_NAMESPACE": "network wiring: namespace containing the proxy Service",
    "KUBERNETES_PROXY_SERVICE_NAME": "network wiring: exact proxy Service identity",
    "KUBERNETES_PROXY_SERVICE_UID": "network wiring: pins the proxy Service across replacement",
    "KUBERNETES_PROXY_WORKLOAD_UID": "network wiring: pins the controller owning proxy Pods",
    "KUBERNETES_PROXY_API_URL": "network wiring: trusted Kubernetes API origin",
    "KUBERNETES_PROXY_CA_FILE": "network wiring: Kubernetes API TLS trust root",
    "KUBERNETES_PROXY_TOKEN_FILE": "network wiring: projected read-only service-account token",
    "KUBERNETES_PROXY_MAX_AGE_SECONDS": "network wiring: maximum lifetime of a proxy snapshot",
}

#: Settings an earlier version read that no longer control anything, with what
#: replaced each. A row or environment value left behind is kept as it is -- a
#: rollback to that version reads it again -- but it is neither listed, imported
#: nor written here, and every boot that finds one warns about it once. An
#: administrator may still delete the row.
RETIRED_SETTINGS: Mapping[str, str] = {
    "MODELS_CONFIG_PATH": "the model catalog is configured in Admin > Routing > Models",
    "MODELS_CONFIG": "the model catalog is configured in Admin > Routing > Models",
    "ROUTING_CONFIG_PATH": "application documents are configured in Admin Settings",
    "ROUTING_CONFIG": "application documents are configured in Admin Settings",
    "ALERTS_CONFIG_PATH": "application documents are configured in Admin Settings",
    "DISTRIBUTION_CONFIG_PATH": "application documents are configured in Admin Settings",
    "DISTRIBUTION_CONFIG_MODE": "application documents are configured in Admin Settings",
    "BATCH_EXPANSION_ENABLED": "every batch kind is available whenever BATCH_ENABLED is on",
    "SIGNUP_DEFAULT_DAILY_QUOTA_USD": "a new key takes its role's daily quota, "
    "user_daily_quota_<role> in Admin > Settings",
}

#: ``Settings`` fields deliberately left out of the registry, and why.
UNREGISTERED_SETTINGS_FIELDS: Mapping[str, str] = {
    "trusted_proxies_parsed": "Derived from TRUSTED_PROXIES.",
    "trusted_direct_client_parsed": "Derived from TRUSTED_DIRECT_CLIENT_NETWORKS.",
    "trusted_cloudflare_parsed": "Derived from TRUSTED_CLOUDFLARE_NETWORKS.",
}

#: Settings fields a validator derives from registered ones. The overlay copies
#: them along with the fields they are derived from.
DERIVED_SETTINGS_FIELDS: tuple[str, ...] = (
    "trusted_proxies_parsed",
    "trusted_direct_client_parsed",
    "trusted_cloudflare_parsed",
)

#: The first live configuration group (:mod:`serving.config.live`).
ALERTS_RUNTIME_GROUP = "alerts.runtime"

#: Live configuration groups and the keys each one owns. A key belongs to at
#: most one group. Every owned key stays ``restart_required`` here: that is how
#: it behaves until an operator activates the group's persisted contract
#: (``python -m serving.config.manage live activate``), and again after one
#: deactivates it in a process that never applied it. A key moves into a group
#: only once its adapter, every reader on its execution path and the tests
#: are in place; ``tests/unit/serving/config/test_live_groups.py`` holds the list to
#: the readers.
MANAGED_GROUPS: Mapping[str, GroupContract] = {
    ALERTS_RUNTIME_GROUP: GroupContract(
        ALERTS_RUNTIME_GROUP,
        schema_version=1,
        keys=(
            "SLACK_ALERTS_WEBHOOK_URL",
            "SLACK_WEBHOOK_URL",
            "WECOM_ALERTS_WEBHOOK_URL",
            "FAILED_REQUEST_ALERT_THRESHOLD",
            "FAILED_REQUEST_ALERT_WINDOW_MINUTES",
            "FAILED_REQUEST_ALERT_COOLDOWN_MINUTES",
            "FAILED_REQUEST_ALERT_RATE",
            "FAILED_REQUEST_ALERT_RATE_MIN_COUNT",
        ),
    ),
}

_GROUP_OF_KEY: dict[str, str] = {
    key: name for name, contract in MANAGED_GROUPS.items() for key in contract.keys
}

#: How a change to a setting reaches the code that reads it.
ApplyMode = Literal["live", "managed", "restart", "immutable"]


def managed_group(key: str) -> str | None:
    """Return the live configuration group that owns *key*, if one does."""
    return _GROUP_OF_KEY.get(key)


def apply_mode(entry: ConfigEntry, *, group_managed: bool = False) -> ApplyMode:
    """Return how a change to *entry* applies.

    ``live`` is the older in-place apply (the overlay and :func:`on_change`
    listeners, read at use), ``managed`` a group the live protocol applies and
    acknowledges, ``restart`` a value captured at startup and ``immutable`` a
    value that cannot change once set.

    Args:
        entry: The setting.
        group_managed: Whether this process applies *entry*'s group through
            the live protocol now (its contract is active). Otherwise an owned
            key is restart-required, as declared.
    """
    if entry.immutable:
        return "immutable"
    if group_managed and managed_group(entry.key) is not None:
        return "managed"
    if entry.restart_required:
        return "restart"
    return "live"


#: Environment-variable spellings of the runtime settings, which ``site_settings``
#: holds and the Settings tab edits.
RUNTIME_SETTING_NAMES: frozenset[str] = frozenset(key.upper() for key in RUNTIME_SETTINGS_REGISTRY)

CUSTOM_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,127}$")

#: Highest numbered suffix the provider key pools scan (``dynamic_keys``).
MAX_NUMBERED_KEY = 20

#: A name inside a ``${VAR}`` or ``${VAR:-default}`` reference.
_REFERENCE_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-[^}]*)?\}")
#: Words that mark a name as a credential's (:func:`is_secret_name`), matched
#: anywhere in the upper-cased name. The console's add-variable form mirrors
#: this list; keep the two in step.
SECRET_NAME_WORDS: tuple[str, ...] = (
    "KEY",
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASS",
    "PWD",
    "WEBHOOK",
    "PRIVATE",
    "AUTH",
    "CREDENTIAL",
    "BEARER",
    "CERT",
    "DSN",
    "SA_JSON",
    "COOKIE",
)


def _provider_key_vars() -> dict[str, tuple[str, str]]:
    # Imported lazily: the adapters package imports this configuration.
    from serving.adapters.dynamic_keys import _PROVIDER_ENV_KEY_VARS

    return dict(_PROVIDER_ENV_KEY_VARS)


_EXTENSION_ENTRIES: dict[str, ConfigEntry] = {}


def invalidate_config_registry() -> None:
    """Refresh cached metadata after startup extension/provider registration."""
    static_entries.cache_clear()
    _static_by_key.cache_clear()


def register_config_entries(entries: Iterable[ConfigEntry]) -> None:
    """Register an extension's own settings before application configuration loads.

    Extensions use ``field=None`` and read through ``config_value``. Their
    settings receive the same validation, persistence, secret masking and live
    refresh as built-ins. Registration is atomic and cannot replace existing
    entries. Extensions must use existing categories.
    """
    additions: dict[str, ConfigEntry] = {}
    existing = {entry.key for entry in static_entries()}
    for entry in entries:
        if not CUSTOM_KEY_RE.fullmatch(entry.key):
            raise ValueError(f"Invalid extension configuration key: {entry.key!r}")
        if entry.key in existing or entry.key in additions:
            raise ValueError(f"Configuration key already registered: {entry.key}")
        if is_environment_only(entry.key) or is_runtime_setting_name(entry.key):
            raise ValueError(f"Configuration key is reserved: {entry.key}")
        if entry.field is not None or entry.origin != "static":
            raise ValueError("Extension settings must have field=None and origin=static")
        if entry.category not in CATEGORY_IDS or not entry.description.strip():
            raise ValueError(f"Invalid extension configuration metadata: {entry.key}")
        additions[entry.key] = entry
    _EXTENSION_ENTRIES.update(additions)
    invalidate_config_registry()


def extension_entry(key: str) -> ConfigEntry | None:
    """Read an extension declaration without importing providers or configuration."""
    return _EXTENSION_ENTRIES.get(key)


_STATIC_SWITCHES = frozenset(entry.key for entry in _STATIC_ENTRIES if entry.flag)


def is_switch(key: str) -> bool:
    """Return whether *key* is a switch (``ConfigEntry.flag``), without building the registry.

    Every setting read asks this, including the ones read while modules are still
    importing: logging reads ``LOG_LEVEL`` and ``LOG_FORMAT`` when the first module
    asks for a logger. :func:`static_entries` imports the provider adapters, which
    ask for a logger themselves, so building it then left
    ``serving.adapters.dynamic_keys`` half imported and the gateway did not start.
    A switch is a built-in entry or an extension's. The provider key entries
    :func:`static_entries` adds are never switches, and an extension cannot take a
    built-in key.
    """
    entry = _EXTENSION_ENTRIES.get(key)
    return entry.flag if entry is not None else key in _STATIC_SWITCHES


@lru_cache(maxsize=1)
def static_entries() -> tuple[ConfigEntry, ...]:
    """Return built-in and explicitly registered extension configuration."""
    from serving.utils.delivery import email_provider_names, sms_provider_names

    choices = {
        "EMAIL_PROVIDER": email_provider_names(),
        "SMS_PROVIDER": sms_provider_names(),
    }
    base_entries = tuple(
        replace(entry, choices=choices[entry.key]) if entry.key in choices else entry
        for entry in _STATIC_ENTRIES
    )
    by_key = {entry.key: entry for entry in (*base_entries, *_EXTENSION_ENTRIES.values())}
    provider_keys: list[ConfigEntry] = []
    for provider, (base_var, _numbered_prefix) in sorted(_provider_key_vars().items()):
        if base_var in by_key:
            continue
        provider_keys.append(
            ConfigEntry(
                base_var,
                "providers",
                f"API key for {provider}. Numbered extras ({base_var}2, {base_var}3, ...) "
                "join the same key pool.",
                secret=True,
                restart_required=True,
            )
        )
    # Provider keys sit before the routing entries, after the other providers.
    index = next(i for i, entry in enumerate(base_entries) if entry.category == "routing")
    return (
        *base_entries[:index],
        *provider_keys,
        *base_entries[index:],
        *_EXTENSION_ENTRIES.values(),
    )


def static_entry(key: str) -> ConfigEntry | None:
    """Return the static entry for *key*, if there is one."""
    return _static_by_key().get(key)


@lru_cache(maxsize=1)
def _static_by_key() -> dict[str, ConfigEntry]:
    return {entry.key: entry for entry in static_entries()}


def is_offered(entry: ConfigEntry) -> bool:
    """Return whether the admin console offers *entry* for editing.

    It offers neither a setting with a single accepted value, which leaves
    nothing to choose, nor the settings of a category that cannot take effect
    here: the phone settings do nothing until an extension registers an SMS
    provider.
    """
    if len(entry.choices) == 1:
        return False
    category = _CATEGORY_BY_ID.get(entry.category)
    return category is None or category.in_effect is None or category.in_effect()


def is_one_time(entry: ConfigEntry) -> bool:
    """Return whether *entry* is usually set once, by its own flag or its category's."""
    category = _CATEGORY_BY_ID.get(entry.category)
    return entry.one_time or (category is not None and category.one_time)


def is_environment_only(key: str) -> bool:
    """Return whether *key* stays in the environment."""
    return key in ENVIRONMENT_ONLY


def is_retired(key: str) -> bool:
    """Return whether *key* is a setting no code reads any more (:data:`RETIRED_SETTINGS`)."""
    return key in RETIRED_SETTINGS


def is_runtime_setting_name(key: str) -> bool:
    """Return whether *key* is the environment spelling of a runtime setting."""
    return key in RUNTIME_SETTING_NAMES


def numbered_key_entry(key: str) -> ConfigEntry | None:
    """Return the entry for a numbered provider key such as ``MINIMAX_API_KEY2``."""
    for provider, (base_var, numbered_prefix) in _provider_key_vars().items():
        if not key.startswith(numbered_prefix):
            continue
        suffix = key[len(numbered_prefix) :]
        if not suffix.isdigit() or suffix.startswith("0"):
            continue
        if not 1 <= int(suffix) <= MAX_NUMBERED_KEY:
            continue
        return ConfigEntry(
            key,
            "providers",
            f"Additional API key for {provider}, pooled with {base_var}.",
            secret=True,
            restart_required=True,
            origin="numbered",
        )
    return None


def custom_entry(key: str, *, secret: bool = False) -> ConfigEntry:
    """Return the entry for an administrator-added variable.

    It is secret when *secret* says so or when its name looks like a
    credential's (:func:`is_secret_name`); a flag can add secrecy, never take
    the name's away.
    """
    return ConfigEntry(
        key,
        "providers",
        "Added by an administrator for a reference in the model registry.",
        secret=secret or is_secret_name(key),
        restart_required=True,
        origin="custom",
    )


def is_secret_name(name: str) -> bool:
    """Return whether *name* looks like a credential's: a variable's, or a field's.

    True when the upper-cased name contains any of :data:`SECRET_NAME_WORDS`.
    It decides the secrecy of discovered and custom variables, and which
    configuration-file fields carry credentials (``api_key``, ``token``,
    ``Authorization``).
    """
    upper = name.upper()
    return any(word in upper for word in SECRET_NAME_WORDS)


@dataclass
class DiscoveredReference:
    """A ``${VAR}`` reference found in the active configuration files."""

    key: str
    category: str
    used_by: set[str]
    #: Referenced from a field that carries a credential (``api_key``,
    #: ``api_keys``, any field whose name looks like a credential's), so it is
    #: secret whatever its own name.
    credential: bool = False
    #: Only the single sign-on providers reference it.
    single_sign_on: bool = False


def _references(value: Any) -> set[str]:
    """Return every variable name referenced anywhere inside *value*."""
    names: set[str] = set()
    if isinstance(value, str):
        names.update(_REFERENCE_RE.findall(value))
    elif isinstance(value, dict):
        for item in value.values():
            names.update(_references(item))
    elif isinstance(value, list):
        for item in value:
            names.update(_references(item))
    return names


def _credential_references(value: Any) -> set[str]:
    """Return every variable referenced under a field that carries a credential.

    Such a field is named like a credential (:func:`is_secret_name`): ``api_key``
    and ``api_keys`` in the model registry, ``token``, ``password``, an
    ``Authorization`` header. Whatever a variable is called, the value it lends
    that field is a secret.
    """
    names: set[str] = set()
    if isinstance(value, dict):
        for field_name, item in value.items():
            if is_secret_name(str(field_name)):
                names.update(_references(item))
            else:
                names.update(_credential_references(item))
    elif isinstance(value, list):
        for item in value:
            names.update(_credential_references(item))
    return names


def _discovered_description(reference: DiscoveredReference) -> str:
    if reference.category == "providers":
        return "Referenced by the model registry."
    if reference.single_sign_on:
        return "Referenced by the single sign-on providers."
    return "Referenced by the alert rules."


def _note(
    found: dict[str, DiscoveredReference],
    key: str,
    category: str,
    used_by: Iterable[str] = (),
) -> DiscoveredReference:
    reference = found.get(key)
    if reference is None:
        reference = found[key] = DiscoveredReference(key, category, set())
    reference.used_by.update(model_id for model_id in used_by if model_id)
    return reference


def _discover_models(data: Any, found: dict[str, DiscoveredReference]) -> None:
    """Record the model registry's references and the models that use them.

    None of them is required. A provider key or URL may be left unset on
    purpose -- a provider the deployment has no account with, a key not entered
    yet -- and the registry already handles that when it loads: a route marked
    ``optional: true`` is skipped on its own, any other route drops its model,
    and both are logged. Counting the variable as a missing setting too would
    mark the whole deployment incomplete for every provider it does not use,
    and the only way out, ``optional: true``, changes routing rather than
    reporting: a model then runs on its remaining routes, which can hand a
    canary or a fallback all of the model's traffic.
    """
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return
    for model in models:
        if not isinstance(model, dict):
            continue
        model_id = str(model.get("id") or "")
        for key in _references(model):
            _note(found, key, "providers", [model_id])


def _discover_routing(data: Any, found: dict[str, DiscoveredReference]) -> None:
    if not isinstance(data, dict):
        return
    for section in ("local_deployment", "remote_deployment"):
        deployments = data.get(section)
        if not isinstance(deployments, list):
            continue
        for deployment in deployments:
            models = deployment.get("models") if isinstance(deployment, dict) else None
            model_ids = [str(model) for model in models] if isinstance(models, list) else []
            for key in _references(deployment):
                _note(found, key, "providers", model_ids)
    for key in _references(data):
        _note(found, key, "providers")


def _discover_alerts(data: Any, found: dict[str, DiscoveredReference]) -> None:
    for key in _references(data):
        _note(found, key, "alerts")


def _discover_sso(data: Any, found: dict[str, DiscoveredReference]) -> None:
    for key in _references(data):
        # Read last: a name already found belongs to another document too.
        if key not in found:
            _note(found, key, "security").single_sign_on = True


def discover_documents(
    models: Any, routing: Any, alerts: Any, sso: Any = None
) -> dict[str, DiscoveredReference]:
    """Discover settings referenced by parsed database application documents."""
    found: dict[str, DiscoveredReference] = {}
    _discover_models(models, found)
    _discover_routing(routing, found)
    _discover_alerts(alerts, found)
    _discover_sso(sso, found)
    for data in (models, routing, alerts, sso):
        for key in _credential_references(data):
            if key in found:
                found[key].credential = True
    return found


def build_entries(
    discovered: Mapping[str, DiscoveredReference],
    stored: Mapping[str, bool],
    environ: Mapping[str, str],
    reset: Mapping[str, bool] | None = None,
) -> dict[str, ConfigEntry]:
    """Assemble every entry, in the order the console lists them.

    A row's secret flag is one-way: an entry whose row (a value or a reset
    marker) is marked secret is secret, whatever the registry, the reference
    or the name would make it.

    Args:
        discovered: References found by :func:`discover_documents`.
        stored: Keys that have a database row, mapped to the row's secret flag.
        environ: The process environment, for numbered provider keys.
        reset: Keys an administrator reset, mapped to the reset row's secret
            flag. They keep it, but a reset row lists no entry of its own.

    Returns:
        Entries keyed by name: static, then discovered, numbered and custom.
    """
    entries: dict[str, ConfigEntry] = {entry.key: entry for entry in static_entries()}

    for key, reference in discovered.items():
        if is_environment_only(key) or is_runtime_setting_name(key) or is_retired(key):
            continue
        # A reference adds no requirement; see _discover_models.
        used_by = tuple(sorted(reference.used_by))
        existing = entries.get(key)
        if existing is not None:
            entries[key] = replace(
                existing,
                secret=existing.secret or reference.credential,
                restart_required=True,
                used_by=used_by,
            )
            continue
        numbered = numbered_key_entry(key)
        if numbered is not None:
            entries[key] = replace(numbered, used_by=used_by)
            continue
        entries[key] = ConfigEntry(
            key,
            reference.category,
            _discovered_description(reference),
            secret=reference.credential or is_secret_name(key),
            restart_required=True,
            origin="discovered",
            used_by=used_by,
        )

    present = {key for key, value in environ.items() if value} | set(stored)
    for key in sorted(present):
        if key in entries:
            continue
        numbered = numbered_key_entry(key)
        if numbered is not None:
            entries[key] = numbered

    for key in sorted(stored):
        if (
            key in entries
            or is_environment_only(key)
            or is_runtime_setting_name(key)
            or is_retired(key)
        ):
            continue
        entries[key] = custom_entry(key)

    for flags in (stored, reset or {}):
        for key, secret in flags.items():
            entry = entries.get(key)
            if secret and entry is not None and not entry.secret:
                entries[key] = replace(entry, secret=True)
    return entries
