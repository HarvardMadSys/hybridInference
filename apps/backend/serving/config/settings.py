"""Application settings using Pydantic.

This module provides type-safe, validated configuration management.
All environment variables are centralized here for easy tracking and testing.
"""

import ipaddress
import logging
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    AliasChoices,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

logger = logging.getLogger(__name__)

# Resource models a provider route can be added under. ``quota`` and
# ``concurrency`` are the stateful kinds RouteWise accounts for; ``on_demand``
# is plain pay-as-you-go.
ROUTE_TYPE_ORDER: tuple[str, ...] = ("on_demand", "quota", "concurrency")
ROUTE_TYPES: frozenset[str] = frozenset(ROUTE_TYPE_ORDER)


def parse_provider_route_types(raw: str) -> dict[str, frozenset[str]]:
    """Parse ``PROVIDER_ROUTE_TYPES`` into ``{provider: allowed route types}``.

    The value is a comma-separated list of ``provider=type[|type]`` entries. A
    malformed entry or an unknown route type raises ``ValueError`` naming it,
    so a typo fails startup instead of silently leaving that provider
    unrestricted.
    """
    policy: dict[str, frozenset[str]] = {}
    for entry in (raw or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        provider, sep, types = entry.partition("=")
        provider = provider.strip()
        allowed = frozenset(kind.strip() for kind in types.split("|") if kind.strip())
        if not sep or not provider or not allowed:
            raise ValueError(
                f"PROVIDER_ROUTE_TYPES entry {entry!r} must look like "
                "provider=type or provider=type|type"
            )
        unknown = sorted(allowed - ROUTE_TYPES)
        if unknown:
            raise ValueError(
                f"PROVIDER_ROUTE_TYPES entry {entry!r}: unknown route type "
                f"{', '.join(unknown)}; expected one of {', '.join(ROUTE_TYPE_ORDER)}"
            )
        policy[provider] = allowed
    return policy


def _parse_networks(
    raw: str, name: str
) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Parse comma-separated CIDR ranges; an invalid entry raises, naming *name*."""
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            networks.append(ipaddress.ip_network(entry, strict=True))
        except ValueError as exc:
            raise ValueError(f"{name} entry {entry!r} is not a valid CIDR range: {exc}") from exc
    return tuple(networks)


def cors_origin_problem(origin: str) -> str | None:
    """Return why *origin* may not be a ``CORS_ALLOWED_ORIGINS`` entry, or ``None``.

    The API allows credentials (``serving.servers.app.CORS_OPTIONS``), so each
    entry must name one origin. ``*`` admits every site: Starlette then echoes
    whatever ``Origin`` a request carries, with
    ``Access-Control-Allow-Credentials: true``. ``null`` does too: any page can
    send that origin, from a sandboxed frame or a ``data:`` URL. Either would
    let another site read what a signed-in browser is sent.
    """
    entry = origin.strip()
    if entry == "*":
        admits = "'*' admits every site"
    elif entry.lower() == "null":
        admits = "'null' admits every site, as any page can send that origin"
    else:
        return None
    return (
        f"{admits}, and the API allows credentials, so any site could read what a "
        "signed-in browser is sent; list each origin instead"
    )


def _database_password(value: str) -> str:
    """Read the standalone stack's mounted secret for all database clients."""
    path = os.environ.get("DB_PASSWORD_FILE")
    if value or not path:
        return value
    password = Path(path).read_text(encoding="utf-8").rstrip("\n")
    if not password:
        raise ValueError("Empty DB_PASSWORD_FILE")
    return password


_DatabasePassword = Annotated[str, AfterValidator(_database_password)]


class Settings(BaseSettings):
    """Application settings with validation and type safety."""

    # Database
    db_host: str = "localhost"
    db_port: int = 5432
    db_name: str = "hybridinference"
    db_user: str = "postgres"
    db_password: _DatabasePassword = ""

    # Database privacy settings
    # Default False: prompt, response and request payload are not stored at all
    # (their api_logs columns are written as NULL). Operators can opt in to
    # full-content logging by setting DB_STORE_FULL_CONTENT=true after weighing
    # the privacy impact.
    db_store_full_content: bool = False

    # Admin
    admin_token: str = ""
    admin_emails: str = ""
    # Recipients for signup/registration approval notifications. Comma-separated.
    # When empty, falls back to admin_emails so existing deployments are
    # unaffected. Set this to notify a subset of admins (or a shared inbox)
    # without changing who holds the admin role.
    signup_notify_emails: str = ""
    # Give administrator access only to a console session that has given a code
    # from the account's authenticator app, and again from wherever the session
    # turns up next (serving/auth/two_factor.py). Off by default so an upgrade
    # changes nothing: turn it on once the administrators can enroll, and they
    # are asked to on their next visit. While it is on, ADMIN_TOKEN, which no
    # second factor can protect, is answered for reads only. Read from the
    # environment alone, so a session that holds administrator access cannot
    # switch it off.
    admin_two_factor_required: bool = False
    # How long a code keeps answering for changes that outlast the session
    # (raising a role, minting a key for another account, exporting secrets,
    # changing who sees a model) before the console asks for a new one.
    two_factor_step_up_minutes: int = Field(default=10, ge=1, le=120)
    # Playground MCP: hostnames explicitly allowed to reach private or loopback
    # destinations. Empty (the default) permits only globally routable hosts;
    # cloud metadata endpoints are always refused.
    playground_mcp_allowed_hosts: str = ""
    user_auth_enabled: bool = True
    api_key_secret: str = ""

    # Erasure fence (issue #1421): dedicated, stable secret used to derive
    # non-reversible erasure-fence digests. MUST NOT be changed after
    # hard-delete operations have been performed: changing it invalidates
    # existing fences, which would allow a previously-erased account's logs
    # to be written again (a privacy regression). Set this to a long-term
    # stable value; if unset, API_KEY_SECRET is used as a fallback (with a
    # startup warning) so single-secret deployments still get fence coverage.
    erasure_fence_secret: str = ""
    # Keep hard-delete disabled until every api_logs writer in the deployment
    # participates in the fence protocol. This is intentionally opt-in for
    # the release that introduces the application-level fence: an older worker
    # can still insert directly and bypass an advisory-lock convention.
    erasure_fence_protocol_ready: bool = False

    # JWT (required in production)
    jwt_secret_key: str = ""
    jwt_algorithm: str = "HS256"
    jwt_access_token_expire_minutes: int = 15
    jwt_refresh_token_expire_days: int = 30

    # Cookie
    cookie_secure: bool = True
    cookie_domain: str | None = None
    cookie_samesite: str = "lax"
    # The session cookie's stem. The gateway adds the strongest prefix the
    # deployment allows (serving.auth.cookies.session_cookie_name): __Host-
    # behind HTTPS without COOKIE_DOMAIN, which no other host of the site can
    # set, __Secure- with COOKIE_DOMAIN, none over plain http. Host-only
    # cookies are still shared by every port on the same hostname, so a second
    # local deployment chooses a stem of its own (docs/operator/deployment.md).
    refresh_token_cookie_name: str = "refresh_token"

    # Signup
    signup_enabled: bool = True
    # Environment only: the gateway decides which admin routes to mount at boot.
    join_codes_disabled: bool = Field(default=False, validation_alias="HI_JOIN_CODES_DISABLED")
    signup_require_email_verification: bool = True
    # Email the configured recipients when a new user registers and needs
    # approval. Set SIGNUP_ADMIN_NOTIFY_ENABLED=false to suppress these.
    signup_admin_notify_enabled: bool = True
    # Request consent collection through the registered deployment policy.
    # Without a policy, enabling this closes public registration.
    signup_research_consent: bool = False

    # Rate limiting
    signup_rate_limit_per_hour: int = 5
    signup_rate_limit_per_day: int = 10
    # Public signups without established client provenance share coarse
    # process-local budgets; deployments can fail closed instead.
    signup_require_resolved_client_ip: bool = False
    unresolved_signup_rate_limit_per_hour: int = 5
    unresolved_signup_rate_limit_per_day: int = 10
    # Sign-in windows. Per account per client address (default 5 attempts /
    # 15 min, IPv6 bucketed to /64): whoever guesses from their own address
    # cannot lock the owner out of the account from another. Per account from
    # every address together (default 50 / 15 min): bounds guessing spread
    # across many addresses, counting only attempts that are let through, so
    # filling it takes ten addresses at the defaults.
    # Per IP across every account (default 20 attempts / hour). The login
    # limiter records attempts on entry so probing varied passwords cannot
    # bypass the limit.
    login_rate_limit_per_15min: int = 5
    login_account_rate_limit_per_15min: int = Field(default=50, ge=1)
    login_rate_limit_per_hour_per_ip: int = 20
    # Auto-block a source IP at the API-key auth layer after repeated auth
    # failures. Once an IP (IPv6 bucketed to /64) reaches
    # auth_failure_block_threshold failures within auth_failure_block_window_sec,
    # it is refused for auth_failure_block_duration_sec. In-memory and
    # per-process, like the login/signup limiters above. Defaults: 200 failures
    # in a day → blocked for a day.
    auth_failure_block_enabled: bool = True
    auth_failure_block_threshold: int = 200
    auth_failure_block_window_sec: int = 86400
    auth_failure_block_duration_sec: int = 86400
    # When client provenance is unresolved, use one coarse process-local
    # circuit breaker. It sheds anonymous failure floods without attributing
    # them to the transport peer; every unresolved client shares its brief
    # block, so a trusted proxy configuration is still needed to isolate users.
    unresolved_auth_failure_block_threshold: int = 200
    unresolved_auth_failure_block_window_sec: int = 60
    unresolved_auth_failure_block_duration_sec: int = 60
    # Comma-separated IPs or CIDR ranges (e.g. "140.247.173.97,128.103.0.0/16")
    # that are exempt from auth-failure blocking: their failures are never
    # counted and an existing block never applies to them. For trusted shared
    # egress points (campus NAT, office gateways) where one client's stale key
    # would otherwise take every user behind the IP offline. Entries that fail
    # to parse are logged and skipped.
    auth_failure_block_exempt_ips: str = ""
    # Resolve who a rejected API key belongs to when auth fails, so the
    # ``auth_failure`` log record (and any alert built from it) can name the
    # account instead of only a count and an address. Worth having because the
    # keys that fail here are either nobody's -- a scanner's random token -- or a
    # deployment's own monitor, CI job or service account whose credential was
    # rotated, revoked or expired, and only the second is something to go and
    # fix. Costs one indexed lookup per failure, under the shared rejection
    # enrichment budget (REJECTED_ENRICHMENT_MAX_CONCURRENT), so a flood sheds it
    # instantly rather than queueing; the unbounded key lookup that already runs
    # on this path is the larger cost of the two. Set false to spend nothing.
    auth_failure_identify_caller: bool = True

    # Cloudflare Turnstile, the captcha of email sign-up and of each request for
    # an SMS code. The console has its own site key.
    turnstile_secret_key: str = ""

    # Email (optional). Provider names are validated against the built-in
    # transports (smtp, cloudflare) and the extensions registered before
    # app_config loads, not a distribution-specific enum. No mail service is
    # assumed: a deployment names its own SMTP server or Cloudflare account.
    email_provider: str = "smtp"
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    # The sender of every built-in transport, SMTP and Cloudflare alike.
    smtp_from_email: str = "noreply@localhost"
    smtp_from_name: str = "HybridInference"
    # Cloudflare Email Sending (EMAIL_PROVIDER=cloudflare).
    cloudflare_account_id: str = ""
    cloudflare_email_api_token: str = ""

    sms_auth_enabled: bool = False
    sms_provider: str = "none"
    sms_default_country_code: str = Field(default="", pattern=r"^(?:[1-9][0-9]{0,2})?$")
    sms_allowed_prefixes: str = ""
    sms_otp_expire_seconds: int = Field(default=300, ge=60, le=600)
    sms_otp_send_cooldown_seconds: int = Field(default=60, ge=60)
    sms_otp_send_per_phone_hour: int = Field(default=5, ge=1)
    sms_otp_send_per_phone_day: int = Field(default=10, ge=1)
    sms_otp_send_per_ip_hour: int = Field(default=20, ge=1)
    sms_otp_send_per_ip_day: int = Field(default=100, ge=1)
    # Codes sent to clients whose address could not be resolved share one
    # budget of their own instead of the per-address one, so one such client
    # cannot use up every other one's allowance; it still caps what an
    # unresolved flood costs. Each number's own limits apply as ever.
    sms_otp_send_unresolved_per_hour: int = Field(default=200, ge=1)
    sms_otp_send_unresolved_per_day: int = Field(default=1000, ge=1)
    sms_otp_max_attempts: int = Field(default=5, ge=1, le=10)
    sms_otp_verify_per_phone_15min: int = Field(default=10, ge=1)
    sms_otp_verify_per_ip_hour: int = Field(default=30, ge=1)

    # Public base URL of this gateway. Empty by default: an unconfigured
    # deployment has none, and the two consumers already handle that —
    # auth derives it from the request, and alerts treat an unset value as a
    # local run rather than claiming an environment.
    base_url: str = ""

    # Frontend URL (for email links). Must be absolute to be clickable in an
    # email, so the default points at a local console rather than being empty.
    frontend_url: str = "http://localhost:3001"

    # Qdrant (shared vector database for codebase indexing)
    qdrant_base_url: str = "http://localhost:6333"
    qdrant_api_key: str = ""

    # CORS: the browser origins that may call the API with credentials, each
    # one origin; an entry that admits every site is refused
    # (cors_origin_problem).
    cors_allowed_origins: Annotated[list[str], NoDecode] = [
        "http://localhost:3000",
        "http://localhost:3001",
        "http://localhost:3002",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:3001",
        "http://127.0.0.1:3002",
        "https://localhost:8443",
        "https://127.0.0.1:8443",
    ]

    # Trusted proxies (for real IP detection). Comma-separated CIDR ranges
    # (e.g. "172.16.0.0/12,10.0.0.0/8") authorized to assert forwarding
    # provenance via X-Forwarded-For / X-Real-IP. When empty (the default),
    # forwarding headers are never trusted. Invalid CIDRs fail startup.
    # NoDecode ensures pydantic-settings does NOT JSON-decode this value,
    # which would fail before our custom parser could split it.
    trusted_proxies: Annotated[str, NoDecode] = ""
    # Private client networks may be authorized separately for direct
    # connections. They are never accepted as forwarded client identities;
    # this opt-in only covers deployments where the socket peer is the client
    # on an RFC1918 or ULA network rather than a shared container proxy.
    trusted_direct_client_networks: Annotated[str, NoDecode] = ""
    # Master switch for forwarding-header interpretation. This is deliberately
    # a validated setting rather than a request-time environment lookup so the
    # trust decision has one immutable configuration source.
    trust_proxy_headers: bool = Field(
        default=False,
        validation_alias=AliasChoices("TRUST_PROXY_HEADERS", "trust_proxy_headers"),
    )
    # Deployment wiring, never a database-backed setting: the API target and
    # projected service-account credentials must come from the same operator.
    # Discovery is opt-in and identifies one Service and one owning workload.
    # TRUST_PROXY_HEADERS remains an independent emergency kill switch.
    trust_kubernetes_proxy_discovery: bool = False
    kubernetes_proxy_namespace: str = ""
    kubernetes_proxy_service_name: str = ""
    kubernetes_proxy_service_uid: str = ""
    kubernetes_proxy_workload_uid: str = ""
    kubernetes_proxy_api_url: str = "https://kubernetes.default.svc"
    kubernetes_proxy_ca_file: str = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
    kubernetes_proxy_token_file: str = "/var/run/secrets/kubernetes.io/serviceaccount/token"
    kubernetes_proxy_max_age_seconds: float = Field(default=1.0, gt=0, le=5, allow_inf_nan=False)
    # Networks explicitly authorized to assert Cloudflare-derived provenance
    # (CF-Connecting-IP). A generic trusted proxy does NOT automatically
    # make a client-supplied CF-Connecting-IP safe — only operators who
    # front this service with Cloudflare should populate this. When empty,
    # CF-Connecting-IP is never trusted regardless of TRUST_CLOUDFLARE_HEADERS.
    trusted_cloudflare_networks: Annotated[str, NoDecode] = ""
    # Additional authority for CF-Connecting-* headers. This never overrides
    # the master trust switch above.
    trust_cloudflare_headers: bool = Field(
        default=False,
        validation_alias=AliasChoices("TRUST_CLOUDFLARE_HEADERS", "trust_cloudflare_headers"),
    )
    # X-Real-IP is a separate, opt-in assertion scheme. X-Forwarded-For is
    # authoritative whenever it is present, even if its chain is unusable.
    trust_x_real_ip: bool = Field(
        default=False,
        validation_alias=AliasChoices("TRUST_X_REAL_IP", "trust_x_real_ip"),
    )
    # Parsed forms of the above, validated at startup. Consumers read these
    # rather than re-parsing on every request.
    trusted_proxies_parsed: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()
    trusted_direct_client_parsed: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()
    trusted_cloudflare_parsed: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()

    # Route types the admin console may add per provider, as comma-separated
    # "provider=type[|type]" entries, e.g.
    # "chutes=quota,featherless=concurrency,openrouter=concurrency|on_demand".
    # This is a deployment's contract with its vendors — a request-quota plan
    # here, a concurrency plan there — so it lives here rather than in the
    # code. A provider that is not listed, or an empty value (the default),
    # may be added as any route type.
    provider_route_types: str = ""

    # Make RouteWise the default router of every model that names none.
    enable_routewise: bool = False

    # Adaptive cap on the gateway's own outbound concurrency against one remote
    # account (serving.adapters.upstream_limiter). One bucket per
    # (provider label, API key); local inference servers are never limited.
    # The limit starts at _initial, drops by one on every upstream 429, and
    # probes upward by one every _probe_success_interval *successful (HTTP 200)
    # responses*, staying within [1, _max]. Only a 200 advances that counter —
    # an error is not evidence the provider has headroom. A request that finds
    # its bucket full waits up to _acquire_timeout_sec for a slot before failing
    # over to another endpoint, so the value should stay well under the
    # client-facing request timeout.
    upstream_concurrency_enabled: bool = True
    upstream_concurrency_initial_limit: int = Field(default=8, ge=1)
    upstream_concurrency_max_limit: int = Field(default=64, ge=1)
    upstream_concurrency_probe_success_interval: int = Field(default=100, ge=1)
    upstream_concurrency_acquire_timeout_sec: float = Field(default=30.0, gt=0.0)

    # Slack alerting (optional). Empty SLACK_WEBHOOK_URL disables the feature
    # entirely — no scheduler job is registered and no errors are raised.
    slack_webhook_url: str = ""
    failed_request_alert_threshold: int = Field(default=200, ge=0)
    failed_request_alert_window_minutes: int = Field(default=5, ge=1)
    failed_request_alert_cooldown_minutes: int = Field(default=5, ge=0)
    # Failing fraction of a window that alerts on its own, independent of the
    # absolute threshold above. That threshold is ~57,600 failures/day at its
    # defaults, so a sustained low-rate defect never reaches it -- the routing
    # IndexError in #1361 ran at ~1% of all traffic for 18 days and never fired.
    # 0.0 disables the rate rule. The default is deliberately well above the
    # current production baseline so merging this pages nobody; tighten it (0.02
    # is a reasonable target) once the standing failure sources are cleared.
    failed_request_alert_rate: float = Field(default=0.10, ge=0.0, le=1.0)
    failed_request_alert_rate_min_count: int = Field(default=10, ge=0)

    # Alerting framework
    alerts_enabled: bool = Field(default=False, alias="ALERTS_ENABLED")
    slack_alerts_webhook_url: str = Field(default="", alias="SLACK_ALERTS_WEBHOOK_URL")
    # WeCom group-bot webhook, an alternative to Slack: one deployment alerts
    # through one channel, and an empty value disables WeCom.
    wecom_alerts_webhook_url: str = Field(default="", alias="WECOM_ALERTS_WEBHOOK_URL")

    @field_validator(
        "trusted_proxies", "trusted_cloudflare_networks", "trusted_direct_client_networks"
    )
    @classmethod
    def _check_networks(cls, value: str, info: ValidationInfo) -> str:
        """Refuse an entry that is not a CIDR range, as an error of its own field.

        Each field accepts comma-separated CIDR strings; an empty string is
        valid (nothing trusted). An invalid entry raises so the operator is
        notified at startup rather than silently weakening identity resolution,
        and naming the field lets a valid stored value stand in for it (see
        :func:`get_settings`).
        """
        _parse_networks(value, info.field_name or "network")
        return value

    @field_validator("cloudflare_account_id")
    @classmethod
    def _check_cloudflare_account_id(cls, value: str) -> str:
        """Refuse anything but an account id: it is a segment of every Cloudflare API path.

        Surrounding whitespace, as a pasted id often has, is dropped.
        """
        value = value.strip()
        if value and not re.fullmatch(r"[0-9a-fA-F]{32}", value):
            raise ValueError("must be the 32 hexadecimal digits Cloudflare shows as the Account ID")
        return value

    @field_validator("kubernetes_proxy_namespace", "kubernetes_proxy_service_name")
    @classmethod
    def _check_kubernetes_proxy_name(cls, value: str) -> str:
        if value and not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", value):
            raise ValueError("Kubernetes proxy namespace and service must be DNS labels")
        return value

    @field_validator("kubernetes_proxy_service_uid", "kubernetes_proxy_workload_uid")
    @classmethod
    def _check_kubernetes_proxy_uid(cls, value: str) -> str:
        if value and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", value):
            raise ValueError("Kubernetes proxy UIDs must be bounded non-whitespace identifiers")
        return value

    @field_validator("kubernetes_proxy_api_url")
    @classmethod
    def _check_kubernetes_proxy_api_url(cls, value: str) -> str:
        try:
            parsed = urlsplit(value)
            valid = (
                not any(char.isspace() for char in value)
                and not any(char in value for char in "?#\\")
                and parsed.scheme == "https"
                and bool(parsed.hostname)
                and parsed.username is None
                and parsed.password is None
                and parsed.path in ("", "/")
                and not parsed.query
                and not parsed.fragment
                and (parsed.port is None or 1 <= parsed.port <= 65535)
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("Kubernetes proxy API URL must be an HTTPS origin without credentials")
        return value.rstrip("/")

    @model_validator(mode="after")
    def _require_kubernetes_proxy_identity(self) -> "Settings":
        if self.trust_kubernetes_proxy_discovery:
            for name in (
                "kubernetes_proxy_namespace",
                "kubernetes_proxy_service_name",
                "kubernetes_proxy_service_uid",
                "kubernetes_proxy_workload_uid",
                "kubernetes_proxy_ca_file",
                "kubernetes_proxy_token_file",
            ):
                if not getattr(self, name).strip():
                    raise ValueError(f"{name.upper()} is required for Kubernetes proxy discovery")
        return self

    @model_validator(mode="after")
    def _parse_trusted_proxies(self) -> "Settings":
        """Parse trusted client, proxy, and Cloudflare network CIDRs.

        Every entry has passed :meth:`_check_networks`. The rules between
        settings (:meth:`broken_rules`) also apply here, except inside
        :func:`rules_deferred`: the database may still replace either side of
        a rule, so the configuration in force is judged once it is known.
        """
        proxy_networks = _parse_networks(self.trusted_proxies, "trusted_proxies")
        cf_networks = _parse_networks(
            self.trusted_cloudflare_networks, "trusted_cloudflare_networks"
        )
        direct_networks = _parse_networks(
            self.trusted_direct_client_networks, "trusted_direct_client_networks"
        )
        object.__setattr__(self, "trusted_proxies_parsed", proxy_networks)
        object.__setattr__(self, "trusted_direct_client_parsed", direct_networks)
        object.__setattr__(self, "trusted_cloudflare_parsed", cf_networks)
        broken = self.broken_rules()
        if broken and not _deferring_rules.get():
            raise ValueError(next(iter(broken)))
        return self

    def broken_rules(self) -> dict[str, tuple[str, ...]]:
        """Return each rule between settings these values break, with the fields it ties.

        Keyed by the rule's message. Empty when the values satisfy every rule.
        """
        broken: dict[str, tuple[str, ...]] = {}
        if self.trust_cloudflare_headers and not self.trust_proxy_headers:
            broken["TRUST_CLOUDFLARE_HEADERS requires TRUST_PROXY_HEADERS"] = (
                "trust_cloudflare_headers",
                "trust_proxy_headers",
            )
        if self.trust_cloudflare_headers and not self.trusted_cloudflare_parsed:
            broken["TRUST_CLOUDFLARE_HEADERS requires TRUSTED_CLOUDFLARE_NETWORKS"] = (
                "trust_cloudflare_headers",
                "trusted_cloudflare_networks",
            )
        if self.trust_x_real_ip and not self.trust_proxy_headers:
            broken["TRUST_X_REAL_IP requires TRUST_PROXY_HEADERS"] = (
                "trust_x_real_ip",
                "trust_proxy_headers",
            )
        # The gateway gives the session cookie its prefix itself
        # (serving.auth.cookies.session_cookie_name). One written here asks
        # for at least its protection, so one the deployment cannot give is
        # refused rather than dropped: a browser keeps a cookie named with
        # either prefix only when it is Secure, and a __Host- one only without
        # a Domain. Browsers match the prefixes without regard to case.
        session_cookie = self.refresh_token_cookie_name.lower()
        if session_cookie.startswith(("__host-", "__secure-")) and not self.cookie_secure:
            broken["A __Host- or __Secure- REFRESH_TOKEN_COOKIE_NAME requires COOKIE_SECURE"] = (
                "refresh_token_cookie_name",
                "cookie_secure",
            )
        if session_cookie.startswith("__host-") and self.cookie_domain:
            broken["A __Host- REFRESH_TOKEN_COOKIE_NAME requires an empty COOKIE_DOMAIN"] = (
                "refresh_token_cookie_name",
                "cookie_domain",
            )
        # One deployment alerts through one channel. The legacy Slack name is
        # part of the same channel, so either Slack spelling conflicts with
        # WeCom; the fallback validator copies it into the canonical field.
        # Compared stripped, the same way the senders and the failed-request
        # alerter decide whether a channel is configured: a variable set to
        # spaces is unset there, so it must not be a conflict here either.
        if (
            self.slack_alerts_webhook_url.strip() or self.slack_webhook_url.strip()
        ) and self.wecom_alerts_webhook_url.strip():
            broken[
                "Slack webhooks (SLACK_ALERTS_WEBHOOK_URL or SLACK_WEBHOOK_URL) and "
                "WECOM_ALERTS_WEBHOOK_URL are mutually exclusive"
            ] = (
                "slack_alerts_webhook_url",
                "slack_webhook_url",
                "wecom_alerts_webhook_url",
            )
        return broken

    @model_validator(mode="after")
    def _alerts_webhook_fallback(self) -> "Settings":
        """Fall back to existing SLACK_WEBHOOK_URL when SLACK_ALERTS_WEBHOOK_URL unset."""
        if not self.slack_alerts_webhook_url and self.slack_webhook_url:
            object.__setattr__(self, "slack_alerts_webhook_url", self.slack_webhook_url)
        return self

    # Debug: when True, log full request payloads (including user prompts) at
    # DEBUG level in the OpenAI-compatible adapter. Defaults to False to avoid
    # leaking user content into logs in production.
    log_full_payload: bool = False

    class Config:
        """Pydantic configuration for Settings class."""

        env_file = ".env"
        case_sensitive = False
        # Allow extra fields for forward compatibility
        extra = "ignore"
        # An error between settings would quote part of all their values, secrets included.
        hide_input_in_errors = True

    @field_validator("cors_allowed_origins", mode="before")
    @classmethod
    def parse_cors_allowed_origins(cls, value):
        """Accept either a list or a comma-separated env var for CORS origins."""
        if isinstance(value, str):
            return [origin.strip() for origin in value.split(",") if origin.strip()]
        return value

    @field_validator("cors_allowed_origins")
    @classmethod
    def _refuse_every_origin(cls, value: list[str]) -> list[str]:
        """Refuse an entry that admits every site (:func:`cors_origin_problem`).

        As an error of this field, so a value from the environment is set aside
        and a stored one refused like any other invalid setting
        (:func:`get_settings`).
        """
        for origin in value:
            problem = cors_origin_problem(origin)
            if problem is not None:
                raise ValueError(problem)
        return value

    @field_validator("provider_route_types")
    @classmethod
    def validate_provider_route_types(cls, value: str) -> str:
        """Reject a route-type policy the admin console could not enforce."""
        parse_provider_route_types(value)
        return value

    def validate_auth_secrets(
        self, *, database_enabled: bool, user_auth_enabled: bool | None = None
    ) -> None:
        """Reject missing secrets before starting or enabling authentication.

        Database-backed deployments expose login and API-key management even
        when inference API-key authentication is disabled. Only a database-free,
        explicitly auth-disabled gateway can run without either secret.

        Raises:
            ValueError: If a required secret is empty or whitespace-only. The
                message names missing settings, never their values.
        """
        auth_enabled = self.user_auth_enabled if user_auth_enabled is None else user_auth_enabled
        if not database_enabled and not auth_enabled:
            return

        missing = [
            name
            for name, value in (
                ("JWT_SECRET_KEY", self.jwt_secret_key),
                ("API_KEY_SECRET", self.api_key_secret),
            )
            if not value.strip()
        ]
        if missing:
            raise ValueError(
                "Authentication configuration incomplete: set "
                + ", ".join(missing)
                + " to non-blank values before starting the gateway or enabling user authentication."
            )


def _declared_alias(field_name: str) -> str | None:
    """Return a field's ``alias``, or the first spelling of its validation alias."""
    info = Settings.model_fields[field_name]
    if info.alias:
        return info.alias
    alias = info.validation_alias
    if isinstance(alias, AliasChoices):
        first = alias.choices[0]
        return first if isinstance(first, str) else None
    return alias if isinstance(alias, str) else None


def settings_env_name(field_name: str) -> str:
    """Return the canonical environment-variable name of a ``Settings`` field."""
    return _declared_alias(field_name) or field_name.upper()


def settings_init_name(field_name: str) -> str:
    """Return the keyword ``Settings(...)`` accepts for a field.

    A field declared with ``alias=`` takes only its alias, and an ``AliasChoices``
    field its canonical spelling; every other field takes its own name, because
    the environment's case-insensitive matching does not extend to init kwargs.
    """
    return _declared_alias(field_name) or field_name


def _field_named(location: object) -> str | None:
    """Return the field a validation error's location names, by name or by alias."""
    if not isinstance(location, str):
        return None
    if location in Settings.model_fields:
        return location
    folded = location.lower()
    for name, info in Settings.model_fields.items():
        spellings: list[object] = [name, info.alias]
        alias = info.validation_alias
        spellings.extend(alias.choices if isinstance(alias, AliasChoices) else [alias])
        if any(isinstance(spelling, str) and spelling.lower() == folded for spelling in spellings):
            return name
    return None


def invalid_fields(error: ValidationError) -> dict[str, str]:
    """Return each field *error* blames, with its message.

    Empty when any part of the error names no single field: a rule between
    settings, which no one value can be blamed for.
    """
    blamed: dict[str, str] = {}
    for item in error.errors():
        location = item.get("loc") or ()
        name = _field_named(location[0]) if location else None
        if name is None:
            return {}
        message = str(item.get("msg") or "invalid value").removeprefix("Value error, ")
        blamed.setdefault(name, message)
    return blamed


#: The settings that reach the database. A valid value for any other setting
#: may be stored there; these can never be replaced from it, so an invalid one
#: always stops whoever reads the settings.
CONNECTION_FIELDS = frozenset({"db_host", "db_port", "db_name", "db_user", "db_password"})

# These values also cannot be repaired by the application database. Falling
# back to defaults could silently disable discovery or change its API target.
KUBERNETES_PROXY_WIRING_FIELDS = frozenset(
    {"trust_kubernetes_proxy_discovery"}
    | {name for name in Settings.model_fields if name.startswith("kubernetes_proxy_")}
)

#: What :func:`get_settings` set aside: field name -> why its value is not valid.
_invalid_environment: dict[str, str] = {}

#: True inside :func:`rules_deferred`: rules between settings wait.
_deferring_rules: ContextVar[bool] = ContextVar("_deferring_rules", default=False)


@contextmanager
def rules_deferred() -> Iterator[None]:
    """Build ``Settings`` without judging the rules between settings.

    For a caller that judges them itself, with :meth:`Settings.broken_rules`,
    once it knows the configuration in force: the database may replace either
    side of a rule. Every other build applies them.
    """
    deferring = _deferring_rules.set(True)
    try:
        yield
    finally:
        _deferring_rules.reset(deferring)


@lru_cache
def get_settings() -> Settings:
    """Get settings instance.

    This function is cached to return the same instance across the application.
    For testing, use pytest's monkeypatch or clear the cache with get_settings.cache_clear().

    A setting whose environment value is not valid on its own -- a CIDR range
    that does not parse, a number that is not one -- is left at its default and
    logged, not raised: the database-backed configuration may hold a valid
    value for it, and only the gateway's startup can tell, once it has read the
    database. Startup refuses to continue unless it does
    (``app_config.require_valid_environment``); :func:`invalid_environment`
    lists what was set aside. The database connection settings, Kubernetes
    proxy discovery wiring and join-code switch are never set aside.

    A rule between settings (``Settings.broken_rules``) is not judged here
    either: the database may replace either side of it, so startup judges it
    against the configuration in force once the database has been read, and
    refuses to continue if that still breaks it. The environment alone breaking
    one says nothing until then.

    Returns:
        Settings: Validated settings object.

    Raises:
        ValidationError: If the environment does not validate even with the
            invalid settings at their defaults.
    """
    _invalid_environment.clear()
    with rules_deferred():
        return _settings_without_invalid_environment()


def _settings_without_invalid_environment() -> Settings:
    """Build ``Settings``, setting aside each environment value that fails on its own."""
    try:
        return Settings()
    except ValidationError as exc:
        error = exc
    set_aside: dict[str, str] = {}
    current = error
    while True:
        blamed = invalid_fields(current)
        if not blamed or not blamed.keys().isdisjoint(
            set_aside.keys()
            | CONNECTION_FIELDS
            | KUBERNETES_PROXY_WIRING_FIELDS
            | {"join_codes_disabled"}
        ):
            raise error
        if any(Settings.model_fields[name].is_required() for name in blamed):
            raise error
        set_aside.update(blamed)
        defaults = {
            settings_init_name(name): Settings.model_fields[name].get_default(
                call_default_factory=True
            )
            for name in set_aside
        }
        try:
            settings = Settings(**defaults)
        except ValidationError as again:
            current = again
            continue
        break
    # The defaults stand in for values nobody chose; they were not explicitly set.
    object.__setattr__(
        settings, "__pydantic_fields_set__", set(settings.model_fields_set) - set(set_aside)
    )
    _invalid_environment.update(set_aside)
    for name, problem in set_aside.items():
        logger.warning(
            "%s in the environment is not valid (%s); its default applies unless the "
            "database holds a valid value",
            settings_env_name(name),
            problem,
        )
    return settings


def invalid_environment() -> dict[str, str]:
    """Return the settings :func:`get_settings` left at their default, with the reason.

    Keyed by field name; empty when the environment validated as it is.
    """
    get_settings()
    return dict(_invalid_environment)


# The shared ``Settings`` instance, as ``from serving.config.settings import
# settings``. Created on first use rather than when this module is imported, so
# importing it never validates the environment: the command-line recovery tools
# (``serving.auth.reset_password``, ``serving.config.manage``) import it and must
# still reach the database when an unrelated setting in the environment is
# invalid. Otherwise it is what it was: the ``get_settings()`` instance, created
# once and kept for the life of the process, and an invalid environment raises
# for whoever reads it first.
settings: Settings


def _shared_settings() -> Settings:
    """Return ``settings``, creating it on first use."""
    shared = globals().get("settings")
    if shared is None:
        shared = globals()["settings"] = get_settings()
    return shared


def __getattr__(name: str) -> Settings:
    if name == "settings":
        return _shared_settings()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class DatabaseSettings(BaseSettings):
    """The database connection settings alone, read the way ``Settings`` reads them.

    For the command-line recovery tools: they connect with these and nothing
    else, so a setting that keeps the gateway from validating its configuration
    cannot keep them from repairing it.
    """

    db_host: str = Settings.model_fields["db_host"].default
    db_port: int = Settings.model_fields["db_port"].default
    db_name: str = Settings.model_fields["db_name"].default
    db_user: str = Settings.model_fields["db_user"].default
    db_password: _DatabasePassword = Settings.model_fields["db_password"].default

    # Read like ``Settings``: the same ``.env`` file and case rules.
    model_config = SettingsConfigDict(env_file=".env", case_sensitive=False, extra="ignore")


def _split_email_list(raw: str) -> list[str]:
    """Split a comma-separated email string, trimming whitespace and blanks.

    Case is preserved: email local-parts may be case-sensitive, so callers that
    deliver mail must not lowercase. Membership checks should lowercase
    separately via :func:`_parse_admin_emails`.
    """
    if not raw:
        return []
    return [e.strip() for e in raw.split(",") if e.strip()]


def _parse_admin_emails(raw: str) -> list[str]:
    """Parse comma-separated admin emails string into a lowercase list."""
    return [e.lower() for e in _split_email_list(raw)]


def admin_email_addresses() -> list[str]:
    """The addresses in ``ADMIN_EMAILS``, trimmed and lowercased, as :func:`is_admin_email` reads them."""
    return _parse_admin_emails(_shared_settings().admin_emails)


def is_admin_email(email: str | None) -> bool:
    """Check if the given email is in the admin list.

    An account without an email address (the first-run setup administrator
    signs in with a login name) is never on it.
    """
    if not email or not email.strip():
        return False
    return email.strip().lower() in admin_email_addresses()


def get_signup_notify_emails() -> list[str]:
    """Return recipients for signup approval notifications.

    Uses ``signup_notify_emails`` when set, otherwise falls back to
    ``admin_emails`` so that recipients can be narrowed without altering who
    holds the admin role. Recipient casing is preserved for SMTP delivery.
    """
    current = _shared_settings()
    notify = _split_email_list(current.signup_notify_emails)
    if notify:
        return notify
    return _split_email_list(current.admin_emails)


ROLE_RANK: dict[str, int] = {"free": 0, "pro": 1, "internal": 2, "admin": 3}

VALID_ROLES = frozenset(ROLE_RANK)


def has_role(user_role: str, required: str) -> bool:
    """Check if user_role meets or exceeds the required role level.

    Fail-closed: unknown *required* role is treated as rank infinity (never passes).
    Unknown *user_role* is treated as rank 0 (free).
    """
    if required not in ROLE_RANK:
        return False
    return ROLE_RANK.get(user_role, 0) >= ROLE_RANK[required]
