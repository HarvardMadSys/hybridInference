"""API key authentication and quota enforcement."""

import hashlib
import hmac
import secrets
import time
import weakref
from base64 import urlsafe_b64encode
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from cryptography.fernet import Fernet
from fastapi import Depends, Header, HTTPException, Request

from serving import grants, organizations, quota
from serving.accounting import get_accounting_policy, money_decimal
from serving.audit import AuditActor, AuditTarget, audit_columns
from serving.auth import on_behalf
from serving.config.app_config import config_value
from serving.config.settings import get_settings, has_role
from serving.config.site_identity import get_site_identity
from serving.grant_auth import (
    AgentModelAuthError,
    AgentOrganizationSuspended,
    AgentQuotaExceeded,
    authenticate_grant_model_call,
)
from serving.model_access import (
    KEY_ALLOWED_MODELS_KEY,
    ORGANIZATION_DISABLED_MODELS_KEY,
    PROJECT_ALLOWED_MODELS_KEY,
    disabled_models_of,
)
from serving.observability import detached_tasks
from serving.observability.rejection_log import (
    bounded_enrichment,
    capture_rejected_prompt,
    log_rejection,
    queue_rejection_log,
    rejection_logging_enabled,
    release_cached_body,
)
from serving.observability.tracked_tasks import tracked_task
from serving.reserved_models import KEY_APPLICATION_KEY, requesting_application
from serving.servers.deps import (
    auth_database_detail,
    get_log_store,
    get_operational_store,
    refuse_suspended_organization,
)
from serving.spend_ledger import SPEND_CHECK_KEY, SpendCheck, ledger_for
from serving.storage.base import OperationalStore
from serving.storage.pools import DatabaseBusyError
from serving.user_tags import (
    TAG_ALLOWED_MODELS_KEY,
    TAG_MAX_CONCURRENT_KEY,
    TAG_QUOTA_DAILY_KEY,
    TAG_QUOTA_MONTHLY_KEY,
    USER_TAGS_KEY,
    apply_tag_quotas,
    tag_context,
)
from serving.utils import context as req_ctx
from serving.utils.auth_failure_blocklist import is_ip_blocked, record_auth_failure
from serving.utils.logging import get_logger
from serving.utils.phone_auth import phone_identity_unverified
from serving.utils.request_ip import get_client_ip_info

logger = get_logger(__name__)

# Quota of a key whose ``quota_daily_cost_usd`` is NULL (rows from before the
# column existed).
_DEFAULT_DAILY_QUOTA_USD = 1000.0

#: Seconds after one ``last_used_at`` write for a key during which this process
#: writes no other. The store's UPDATE carries the same window as a guard, so a
#: key used from several processes is still written about once a minute.
LAST_USED_DEBOUNCE_SECONDS = 60.0

#: Past this many keys remembered for one store, expired ones are swept out.
_LAST_USED_SWEEP_AT = 4096

# When this process last scheduled a ``last_used_at`` write, per store and key
# id. Per store rather than per process so two stores (tests build one each)
# never debounce each other.
_last_used_written: weakref.WeakKeyDictionary[Any, dict[int, float]] = weakref.WeakKeyDictionary()


def touch_key_last_used(op_store: Any, key_id: int) -> None:
    """Schedule the ``last_used_at`` write for *key_id*, at most once a minute per process.

    Every authenticated request used to fire one: an unconditional UPDATE of
    the key's row as an unbounded background task, contending on that one row
    for a busy key and piling up ahead of the auth lookups on the shared pool
    while the database was slow. The column is informational (the console's
    "last used"), so minute resolution is all it needs: a write is skipped when
    this process scheduled one for the key within
    :data:`LAST_USED_DEBOUNCE_SECONDS`, and the store skips the row when any
    process wrote it within the same window.

    The time is noted when the write is scheduled, not when it lands, so a slow
    database sees at most one pending write per key, never a queue of them.
    """
    now = time.monotonic()
    try:
        written = _last_used_written.setdefault(op_store, {})
    except TypeError:
        # A store that cannot be weakly referenced: no debounce, as before.
        written = None
    if written is not None:
        last = written.get(key_id)
        if last is not None and now - last < LAST_USED_DEBOUNCE_SECONDS:
            return
        if len(written) >= _LAST_USED_SWEEP_AT:
            for stale in [k for k, at in written.items() if now - at >= LAST_USED_DEBOUNCE_SECONDS]:
                del written[stale]
        written[key_id] = now
    tracked_task(op_store.update_key_last_used(key_id), name="key_last_used")


class StoredKeyRejected(Exception):
    """A stored API key no longer authenticates its owner.

    Raised by :func:`authenticate_stored_key`. ``reason`` says why, in words fit
    for the owner: the key was revoked or has expired, the account is not
    active or not verified, or the work was stored without a key and user
    authentication is now on.
    """

    def __init__(self, reason: str) -> None:
        """Record why the key was refused."""
        super().__init__(reason)
        self.reason = reason


class StoredKeyOrganizationSuspended(Exception):
    """The owner of a stored API key is a member of a suspended organization.

    Raised by :func:`authenticate_stored_key`, and not as
    :class:`StoredKeyRejected`: that one says the key will never work again,
    and work stored under it is failed. A suspension is undone by a restore,
    so the work waits. ``organization`` is the organization, as
    :func:`serving.organizations.suspended_in` gives it.
    """

    def __init__(self, organization: dict[str, Any]) -> None:
        """Record the organization that refuses the owner."""
        super().__init__(organizations.suspended_message(organization))
        self.organization = organization


class StoredKeyQuotaExceeded(Exception):
    """The stored API key, or its owner's account, has spent its cost limit.

    Raised by :func:`authenticate_stored_key`. ``scope`` says whose limit ran
    out: the account's quota (``"account"``) or the key's own budget
    (``"key"``); ``window`` is ``"day"`` or ``"month"``, and ``reset_at`` is
    when that window renews. ``check`` is the gate's reading the refusal was
    made on, when there was one: it tells a limit the database shows spent
    from one taken only by requests still in flight.
    """

    def __init__(
        self,
        *,
        quota_usd: float,
        spent_usd: float,
        reset_at: datetime,
        scope: quota.Scope = "account",
        window: quota.Window = "day",
        check: SpendCheck | None = None,
    ) -> None:
        """Record the limit, the spend, and when and for whom it renews."""
        super().__init__(
            f"{scope} {window} cost limit exceeded "
            f"(quota_usd={quota_usd:.4f} spent_usd={spent_usd:.4f})"
        )
        self.quota_usd = quota_usd
        self.spent_usd = spent_usd
        self.reset_at = reset_at
        self.scope = scope
        self.window = window
        self.check = check


def _quota_contact() -> str:
    """Support address for quota messages, or empty when none is configured."""
    return get_site_identity().support_email


def _quota_note() -> str:
    """The deployment's ``SITE_QUOTA_NOTE`` for quota messages, or empty."""
    return get_site_identity().quota_note


def is_user_auth_enabled() -> bool:
    """Return whether API-key user auth is enabled.

    Fail-closed by default: auth is enabled unless ``USER_AUTH_ENABLED``
    is explicitly set to a falsy value (parsed by Pydantic).
    """
    try:
        from serving.config.runtime_settings import get_runtime_settings_instance

        rs = get_runtime_settings_instance()
        found, value = rs.get_cached("user_auth_enabled")
        if found:
            return bool(value)
    except (RuntimeError, KeyError):
        pass
    return get_settings().user_auth_enabled


def generate_api_key() -> str:
    """Generate a new API key with format: hyi-{32 random bytes}."""
    random_part = secrets.token_urlsafe(32)
    return f"hyi-{random_part}"


def hash_api_key(plaintext_key: str) -> str:
    """Hash an API key using HMAC-SHA256 keyed by ``API_KEY_SECRET``."""
    secret = get_settings().api_key_secret.encode()
    if not secret:
        raise ValueError("API_KEY_SECRET must be set in environment")
    return hmac.new(secret, plaintext_key.encode(), hashlib.sha256).hexdigest()


def _api_key_cipher() -> Fernet:
    secret = get_settings().api_key_secret.encode()
    if not secret:
        raise ValueError("API_KEY_SECRET must be set in environment")
    key = urlsafe_b64encode(hashlib.sha256(secret).digest())
    return Fernet(key)


def encrypt_api_key(plaintext_key: str) -> str:
    """Encrypt an API key for user-facing display later."""
    return _api_key_cipher().encrypt(plaintext_key.encode()).decode()


def decrypt_api_key(encrypted_key: str | None) -> str | None:
    """Decrypt a stored API key, returning None for legacy rows."""
    if not encrypted_key:
        return None
    return _api_key_cipher().decrypt(encrypted_key.encode()).decode()


def _extract_api_key(authorization: str | None, x_api_key: str | None) -> str | None:
    """Return the presented credential from either accepted header."""
    if authorization and authorization.startswith("Bearer "):
        return authorization[7:]
    return x_api_key or None


#: Keys of internal and administrator accounts that authenticated in this
#: process, by hash, with when they last did. A source blocked for repeated
#: auth failures is refused before its key is looked up, which is the block's
#: point: brute force costs no database work. One of these keys is still
#: looked up, so the deployment's own monitor keeps reaching the gateway from
#: an address it shares with whoever got that address blocked (a Cloudflare
#: Worker's, say). Nothing enters this set but a key that already proved
#: itself here, so the block is no weaker for a guesser.
_PRIVILEGED_KEY_TTL_SEC = 24 * 3600
_PRIVILEGED_KEYS_MAX = 256
_privileged_keys: OrderedDict[str, float] = OrderedDict()


def _remember_key_privilege(key_hash: str, role: str | None) -> None:
    """Record whether *key_hash* just authenticated an internal or admin account."""
    if not has_role(role or "free", "internal"):
        _privileged_keys.pop(key_hash, None)
        return
    _privileged_keys[key_hash] = time.monotonic()
    _privileged_keys.move_to_end(key_hash)
    while len(_privileged_keys) > _PRIVILEGED_KEYS_MAX:
        _privileged_keys.popitem(last=False)


def _passes_ip_block(authorization: str | None, x_api_key: str | None) -> bool:
    """Whether the presented key is a recently proven internal or admin key.

    Costs a keyed hash of the presented value and no lookup, so a blocked
    source sending guesses is still refused for almost nothing.
    """
    if not _privileged_keys:
        return False
    api_key = _extract_api_key(authorization, x_api_key)
    if not api_key:
        return False
    try:
        key_hash = hash_api_key(api_key)
    except ValueError:
        return False
    seen = _privileged_keys.get(key_hash)
    return seen is not None and time.monotonic() - seen <= _PRIVILEGED_KEY_TTL_SEC


def _credential_state(row: dict[str, Any]) -> str:
    """Classify a presented key from an audit lookup row.

    One short string for the rejection log: ``"user_<status>"`` when the
    account itself is not active, otherwise the key's own status when it is not
    active (``"revoked"``), ``"expired"`` past its deadline,
    ``"organization_suspended"`` for a live key of a member of a suspended
    organization, or ``"active"``.
    Single-valued on purpose, so an operator can query these rows by equality;
    what it names is the blocker to clear first.

    The account outranks the key, and that ordering is the substance of it:
    suspending a user *also* revokes their key (``admin/users.py``), so the
    overlap is the ordinary case rather than an edge. Reporting "revoked" there
    would send an operator to rotate a credential, which cannot help while the
    account itself is refused.

    Anything the row does not state counts as not-live (``"unknown"``,
    ``"user_missing"``), never as active — the flag derived from this decides
    whether a caller is trusted, so absence of evidence must not read as
    evidence of a live key.
    """
    key_status = str(row.get("key_status") or "").lower()
    user_status = str(row.get("user_status") or "").lower()
    if not key_status and not user_status:
        return "unknown"
    if user_status != "active":
        return f"user_{user_status}" if user_status else "user_missing"
    if key_status != "active":
        return key_status or "unknown"
    if row.get("key_expired"):
        return "expired"
    if row.get("organization_suspended"):
        # The key and its account are live, and the organization of the
        # account is suspended for it: the blocker to clear is the suspension.
        return organizations.SUSPENDED_CODE
    return "active"


async def _identify_rejected_caller(
    authorization: str | None,
    x_api_key: str | None,
    op_store: Any,
) -> dict[str, Any] | None:
    """Resolve who a *rejected* request belongs to, for the rejection log only.

    Read-only and side-effect free: no ``last_used_at`` write, no quota gate, no
    email-verification check. The caller is being refused either way; this only
    labels the log row so an operator can distinguish a real account caught in
    an IP block from an anonymous scanner.

    Deliberately resolves the key through
    :meth:`OperationalStore.get_key_owner_for_audit`, which applies no status or
    expiry filter, rather than through the auth lookups, which do. The filtered
    ones answer "may this key in?" — and on this path the answer is already no.
    The question here is "whose key is this?", and the callers that reach it are
    overwhelmingly the ones a filtered lookup cannot answer for: a monitor, CI
    job or service account whose key was rotated or revoked is what accumulates
    the auth failures that trip the blocklist in the first place. Filtering
    those out left the one row an operator reads while diagnosing a block
    naming nobody, indistinguishable from an anonymous scanner — the exact
    distinction this function exists to draw.

    A resolved dead credential is reported *as* dead: ``credential_state`` says
    which way (``revoked`` / ``expired`` / ``user_suspended`` / ...) and
    ``authenticated`` stays False, so nothing downstream mistakes it for a live
    key. That flag is load-bearing rather than cosmetic — ``log_rejection``
    feeds it to the probe-trust check, and a revoked internal key must not be
    able to suppress its own rejection rows with an ``X-Probe`` header.

    Runs under :func:`bounded_enrichment`, which matters more here than the name
    suggests: ``CachedOperationalStore`` caches only *successful* lookups, so a
    source spraying fresh random tokens misses the cache on every request and
    reaches the shared Postgres pool. Unbounded, that would restore per request
    exactly the database cost the IP block exists to eliminate, and could starve
    real traffic of pool connections. Past the budget this returns ``None``
    instantly instead. One query either way — a fallback lookup after a filtered
    miss would have doubled that flood's cost, which is why the audit lookup
    replaces the filtered one here rather than backing it up.

    Returns the ``{user_id, role}`` shape :func:`log_rejection` consumes, or
    ``None`` when no key was presented, the key was never issued by this
    deployment, or the lookup is skipped/times out/fails — which is also exactly
    what a credential-less scanner produces. Never raises.
    """
    api_key = _extract_api_key(authorization, x_api_key)
    if not api_key or not op_store:
        return None
    try:
        # Both cheap and local: an unset API_KEY_SECRET raises, and a store that
        # doesn't offer the lookup would raise before any coroutine exists to
        # hand to the budget.
        work = op_store.get_key_owner_for_audit(hash_api_key(api_key))
    except Exception:
        return None
    row = await bounded_enrichment(work)
    # A row with no user_id is not an identity. Returning one would write a
    # ``{"user_id": None, "role": "free"}`` row that reads as a resolved free
    # account rather than the unresolved caller it actually is.
    if not isinstance(row, dict) or not row.get("user_id"):
        return None
    state = _credential_state(row)
    return {
        "user_id": row["user_id"],
        "role": row.get("role") or "free",
        # ``authenticated``: a *live* key resolved, which is the same fact the
        # normal auth path asserts with this flag — the rejection log's
        # probe-trust check relies on it, so a dead credential must not set it.
        "authenticated": state == "active",
        "credential_state": state,
    }


def _refuse_suspended_organization(request: Request, identity: dict[str, Any]) -> None:
    """Refuse a key whose account its suspended organization refuses.

    *identity* is the row a key lookup returned, or the identity a request is
    charged to. Returns when it names no suspended organization
    (:func:`serving.organizations.suspended_in`); otherwise the refusal is
    written to the rejection log and the 403 every surface gives is raised
    (:func:`serving.servers.deps.refuse_suspended_organization`).

    Not an authentication failure: the key is a live key of its account, so the
    refusal does not count toward the IP block. A member that keeps calling
    with a good key must not get the address of its institution blocked.
    """
    organization = organizations.suspended_in(identity)
    if organization is None:
        return
    detached_tasks.rejection_log(  # its row is written after the 4xx is sent
        log_rejection(
            request=request,
            status_code=403,
            error_code=organizations.SUSPENDED_CODE,
            reason=f"organization_id={organization['organization_id']}",
            user={
                "user_id": identity.get("user_id"),
                "role": identity.get("role") or "free",
                # A live key of this account made the request.
                "authenticated": True,
                "credential_state": organizations.SUSPENDED_CODE,
                # Made on the account's behalf: its probe marker is not honoured.
                **on_behalf.acting_key(identity),
            },
        )
    )
    refuse_suspended_organization(organization)


async def _auth_context_with_spend(
    op_store: Any, key_hash: str, *, want_spend: bool
) -> tuple[dict[str, Any] | None, float | None]:
    """Resolve the caller's auth context, and today's spend with it when asked.

    Real stores implement :meth:`OperationalStore.get_auth_context_with_spend`
    (issue #185): the key-identity join and the ``user_daily_cost`` read the
    quota gate needs travel in a single query. With ``want_spend=False`` the
    identity-only lookup runs instead — the shape the impersonation path wants,
    where the caller's spend is not the identity the gate reads. Test doubles
    and any store predating the merged lookup keep the two-query path, which
    answers the same. ``spend`` is ``None`` when it was not fetched.
    """
    if isinstance(op_store, OperationalStore):
        if want_spend:
            row = await op_store.get_auth_context_with_spend(key_hash)
            if row is None:
                return None, 0.0
            return row, float(row.get("cost_usd") or 0.0)
        row = await op_store.get_auth_context_by_key_hash(key_hash)
        return row, (None if row is not None else 0.0)
    user = await op_store.get_auth_context_by_key_hash(key_hash)
    if user is None:
        return None, 0.0
    if want_spend and op_store and not get_accounting_policy().native:
        return user, float(await op_store.get_user_cost_today(user["user_id"]))
    return user, None


async def _verification_pending(user: dict[str, Any]) -> bool:
    """Whether the account behind an auth-context row must still verify itself.

    An email account must have verified its address while the
    ``signup_require_email_verification`` runtime setting is on (the
    environment value stands in when the runtime settings cannot be read); a
    phone-only account must have verified its phone whatever that setting says.
    """
    require_verification = get_settings().signup_require_email_verification
    try:
        from serving.config.runtime_settings import get_runtime_settings_instance

        rs = get_runtime_settings_instance()
        require_verification = await rs.get_bool("signup_require_email_verification")
    except Exception as exc:
        logger.warning(
            "RuntimeSettings lookup for signup_require_email_verification failed; "
            f"falling back to env: {exc}"
        )
    return bool(
        (require_verification and user.get("email") and not user.get("email_verified"))
        or phone_identity_unverified(user)
    )


def _daily_quota_usd(identity: dict[str, Any]) -> float:
    """Return the identity's daily cost quota, the default when the row has none."""
    quota = identity.get("quota_daily_cost_usd")
    return _DEFAULT_DAILY_QUOTA_USD if quota is None else float(quota)


def _key_label(identity: dict[str, Any]) -> str | None:
    """How a refusal names the presented key: its name in quotes, else its prefix."""
    name = identity.get("key_name")
    return f'"{name}"' if name else identity.get("key_prefix")


def _optional_usd(value: Any) -> float | None:
    return None if value is None else float(value)


async def _spend_check(
    identity: dict[str, Any],
    *,
    api_key_id: int | None,
    op_store: Any,
    quota_daily_cost_usd: float,
    spent_today_usd: float,
    read_at: float,
) -> SpendCheck:
    """Read what the request is checked against: the key's budgets, then the account's.

    A key's budgets apply exactly when the request is attributed to the key
    (``api_key_id`` set); a request on behalf of another user spends that
    user's money, not the key's. The key's spend normally arrives with the
    auth lookup (``get_auth_context_with_spend``); a path without it reads the
    key's counter here, and only for a key that has a budget.

    The account's monthly quota is read the same way: the month's spend
    arrives with the lookup (``account_spent_month_usd``), or is read here, and
    only for an account that has one. An identity resolved by user rather than
    by key (``X-On-Behalf-Of``) carries its account's quotas
    (:func:`_account_quotas`), and its month's spend is read here.

    The organization the account is a member of comes last, and its month's
    spend likewise: with the lookup, or read for an identity that came without
    (:func:`serving.organizations.check_fields`).

    ``read_at`` is when the first of these reads began
    (:attr:`~serving.spend_ledger.SpendCheck.read_at`). The check counts, on
    top of what was read, what the spend ledger knows and the counters do not
    show yet: requests in flight and costs not yet written.
    """
    counters = await _quota_counters(
        identity,
        api_key_id=api_key_id,
        op_store=op_store,
        quota_daily_cost_usd=quota_daily_cost_usd,
        spent_today_usd=spent_today_usd,
    )
    return SpendCheck(
        ledger=ledger_for(op_store),
        user_id=identity["user_id"],
        key_id=api_key_id,
        read_at=read_at,
        **counters,
        **await organizations.check_fields(op_store, identity, native=False),
    )


async def _quota_counters(
    identity: dict[str, Any],
    *,
    api_key_id: int | None,
    op_store: Any,
    quota_daily_cost_usd: float,
    spent_today_usd: float,
) -> dict[str, Any]:
    """Return the limit and counter fields a :class:`SpendCheck` is built from.

    The same dict is what a balance poll reports. In-flight reservations are
    not part of it: the gate adds those on top, and they live on the worker
    that admitted the request.
    """
    daily = monthly = None
    project_daily = project_monthly = None
    if api_key_id is not None:
        daily = _optional_usd(identity.get("budget_daily_usd"))
        monthly = _optional_usd(identity.get("budget_monthly_usd"))
        project_daily = _optional_usd(identity.get("project_budget_daily_usd"))
        project_monthly = _optional_usd(identity.get("project_budget_monthly_usd"))
    key_today = key_month = 0.0
    if daily is not None or monthly is not None:
        if identity.get("key_spent_today_usd") is not None:
            key_today = float(identity["key_spent_today_usd"])
            key_month = float(identity.get("key_spent_month_usd") or 0.0)
        elif op_store:
            key_today, key_month = await op_store.get_key_spend(api_key_id)
    monthly_quota = _optional_usd(identity.get("quota_monthly_cost_usd"))
    account_month = 0.0
    if monthly_quota is not None:
        if identity.get("account_spent_month_usd") is not None:
            account_month = float(identity["account_spent_month_usd"])
        elif op_store:
            account_month = await op_store.get_user_cost_period(identity["user_id"], "month")
    project_today = float(identity.get("project_spent_today_usd") or 0.0)
    project_month = float(identity.get("project_spent_month_usd") or 0.0)
    if (
        (project_daily is not None or project_monthly is not None)
        and identity.get("project_spent_today_usd") is None
        and identity.get("project_id")
        and op_store
    ):
        # The identity-only lookup (the one a request carrying X-On-Behalf-Of
        # authenticates through) has the project's budgets but not its spend.
        # Read it as the key's and the account's are read above: taken as $0,
        # any such header admitted a key whose project had spent its budget.
        project_today, project_month = await op_store.get_project_spend(identity["project_id"])
    return {
        "account_quota_usd": quota_daily_cost_usd,
        "account_spent_usd": spent_today_usd,
        "account_quota_monthly_usd": monthly_quota,
        "account_spent_month_usd": account_month,
        "key_budget_daily_usd": daily,
        "key_budget_monthly_usd": monthly,
        "key_spent_today_usd": key_today,
        "key_spent_month_usd": key_month,
        "key_prefix": identity.get("key_prefix"),
        "key_label": _key_label(identity),
        "project_budget_daily_usd": project_daily,
        "project_budget_monthly_usd": project_monthly,
        "project_spent_today_usd": project_today,
        "project_spent_month_usd": project_month,
        "project_id": identity.get("project_id"),
        "project_name": identity.get("project_name"),
    }


async def _native_spend_check(
    identity: dict[str, Any],
    *,
    user_id: str,
    api_key_id: int | None,
    op_store: Any,
    spent_usd: float | None,
    read_at: float,
) -> tuple[SpendCheck, Decimal, Decimal]:
    """:func:`_spend_check` in the native ledger, for a non-USD deployment.

    The same limits, spends and conditions, read from the primary native
    columns (``budget_*_amount``, the organization's or the key's
    ``quota_*_cost_amount``, the project's ``budget_*_amount``) and counters
    (``api_key_daily_cost``, ``user_daily_cost`` and ``spend_counters``
    ``cost_amount``) as exact decimals, so a native limit is never judged
    through its rounded USD equivalent. Returns the check with the account's
    daily limit and today's spend, which the context reports.
    """
    limit_amount, spent_amount = await quota.daily_amounts(
        op_store, user_id, identity, spent_usd=spent_usd
    )
    daily = monthly = project_daily = project_monthly = None
    if api_key_id is not None:
        daily = quota.native_limit(identity, "budget_daily_amount", "budget_daily_usd")
        monthly = quota.native_limit(identity, "budget_monthly_amount", "budget_monthly_usd")
        project_daily = quota.native_limit(
            identity, "project_budget_daily_amount", "project_budget_daily_usd"
        )
        project_monthly = quota.native_limit(
            identity, "project_budget_monthly_amount", "project_budget_monthly_usd"
        )
    key_today = key_month = Decimal(0)
    if daily is not None or monthly is not None:
        if identity.get("key_spent_today_amount") is not None:
            key_today = money_decimal(identity["key_spent_today_amount"])
            key_month = money_decimal(identity.get("key_spent_month_amount") or 0)
        elif op_store:
            key_today, key_month = await op_store.get_key_spend_amount(api_key_id)
    monthly_quota = quota.native_limit(
        identity, "quota_monthly_cost_amount", "quota_monthly_cost_usd"
    )
    account_month = Decimal(0)
    if monthly_quota is not None:
        if identity.get("account_spent_month_amount") is not None:
            account_month = money_decimal(identity["account_spent_month_amount"])
        elif op_store:
            account_month = await op_store.get_user_cost_month_amount(identity["user_id"])
    project_today = project_month = Decimal(0)
    if project_daily is not None or project_monthly is not None:
        if identity.get("project_spent_today_amount") is not None:
            project_today = money_decimal(identity["project_spent_today_amount"])
            project_month = money_decimal(identity.get("project_spent_month_amount") or 0)
        elif op_store and identity.get("project_id"):
            project_today, project_month = await op_store.get_project_spend_amount(
                identity["project_id"]
            )
    check = SpendCheck(
        ledger=ledger_for(op_store),
        user_id=identity["user_id"],
        key_id=api_key_id,
        read_at=read_at,
        account_quota_usd=limit_amount,
        account_spent_usd=spent_amount,
        account_quota_monthly_usd=monthly_quota,
        account_spent_month_usd=money_decimal(account_month),
        key_budget_daily_usd=daily,
        key_budget_monthly_usd=monthly,
        key_spent_today_usd=money_decimal(key_today),
        key_spent_month_usd=money_decimal(key_month),
        key_prefix=identity.get("key_prefix"),
        key_label=_key_label(identity),
        project_budget_daily_usd=project_daily,
        project_budget_monthly_usd=project_monthly,
        project_spent_today_usd=money_decimal(project_today),
        project_spent_month_usd=money_decimal(project_month),
        project_id=identity.get("project_id"),
        project_name=identity.get("project_name"),
        **await organizations.check_fields(op_store, identity, native=True),
    )
    return check, limit_amount, spent_amount


async def _gate(
    identity: dict[str, Any],
    *,
    api_key_id: int | None,
    op_store: Any,
    spent_usd: float | None,
    read_at: float,
) -> tuple[SpendCheck, float, float, Decimal, Decimal]:
    """The check a request is admitted on, in the ledger currency, and the account's day.

    Returns ``(check, quota_daily_cost_usd, spent_today_usd, quota_daily_cost,
    spent_today)``: the account's daily limit and today's spend in USD, which
    the context's ``*_usd`` fields keep, and in the ledger currency. A USD
    ledger reads exactly what it always has; a non-USD one compares the native
    amounts (:func:`_native_spend_check`), and the USD values are their
    equivalents at the fixed policy rate. ``spent_usd`` is today's spend when
    the auth lookup carried it, else None and it is read here.

    The check also carries the organization the account is a member of, with
    its monthly limit and what its counter held: the last of the levels a
    request is checked against. An identity resolved by key has it from its
    lookup; one resolved by account has it from the read of its account's
    quotas (:func:`_account_quotas`).
    """
    policy = get_accounting_policy()
    user_id = identity["user_id"]
    if policy.native:
        check, limit_amount, spent_amount = await _native_spend_check(
            identity,
            user_id=user_id,
            api_key_id=api_key_id,
            op_store=op_store,
            spent_usd=spent_usd,
            read_at=read_at,
        )
        return (
            check,
            float(policy.to_usd(limit_amount)),
            float(policy.to_usd(spent_amount)),
            limit_amount,
            spent_amount,
        )
    cost_spent = 0.0
    if op_store:
        cost_spent = (
            spent_usd if spent_usd is not None else await op_store.get_user_cost_today(user_id)
        )
    quota_daily_cost_usd = _daily_quota_usd(identity)
    check = await _spend_check(
        identity,
        api_key_id=api_key_id,
        op_store=op_store,
        quota_daily_cost_usd=quota_daily_cost_usd,
        spent_today_usd=cost_spent,
        read_at=read_at,
    )
    return (
        check,
        quota_daily_cost_usd,
        cost_spent,
        policy.from_usd(quota_daily_cost_usd),
        policy.from_usd(cost_spent),
    )


def _anonymous_context() -> dict[str, Any]:
    """Return the user context of every caller while user auth is disabled.

    The admin role opens the API, but ``authenticated`` stays False on purpose:
    the synthetic-probe trust check (serving/utils/synthetic_probe.py) requires
    a *presented, resolved* key, so on an auth-disabled deployment no caller's
    X-Probe marker is honoured. Nor does the role open other owners' stored
    work: see :func:`reads_every_owner`.
    """
    return {
        "user_id": "anonymous",
        "role": "admin",
        "authenticated": False,
        "is_admin": True,
    }


def reads_every_owner(user_ctx: dict[str, Any]) -> bool:
    """Whether a caller may reach stored work (batches, files) of every owner by id.

    Only an administrator who authenticated as one. While user auth is
    disabled every caller is the anonymous context, whose admin role opens the
    API -- every model, the batch surface -- for whoever reaches it; it must not
    also hand them the batches and files stored under real accounts (before
    auth was turned off, say) to anyone who has an id. Those callers reach
    what was stored as ``anonymous``, which is everything stored while auth is
    off.
    """
    return bool(user_ctx.get("authenticated")) and has_role(user_ctx.get("role") or "free", "admin")


def _user_context(
    identity: dict[str, Any],
    *,
    key_hash: str,
    api_key_id: int | None,
    quota_daily_cost_usd: float,
    spent_today_usd: float,
) -> dict[str, Any]:
    """Return the user context an authenticated API key resolves to.

    One builder for every path that authenticates an ``hyi-`` key, so they all
    hand the handlers the same shape. ``identity`` is the auth-context row the
    request is attributed to (or the impersonated user's equivalent, see
    :func:`_resolve_effective_identity`); ``key_hash`` is the key that
    authenticated, which stays the presented one under impersonation.

    ``api_key_id`` is the ``api_keys.id`` the request's usage is attributed to:
    the presented key, or None when the request is attributed to someone other
    than the key's owner (``X-On-Behalf-Of``), whose spend no key of theirs made.
    The key's model allowlist, when it has one, applies on the same condition
    (``key_allowed_models``, see :func:`serving.model_access.model_access_denial`).
    Such an identity carries its capped role and the key that made the request
    (:data:`serving.auth.on_behalf.ON_BEHALF_KEY_ID`), and so does the context.

    The account's user tags ride along (:func:`serving.user_tags.tag_context`):
    the concurrency cap and model allowlist they set apply to the attributed
    account whichever key it is reached through. Their quotas are already the
    identity's (:func:`serving.user_tags.tighten_identity`).
    """
    user_role = identity.get("role") or "free"
    context = {
        "user_id": identity["user_id"],
        "user_name": identity.get("user_name"),
        "role": user_role,
        "authenticated": True,
        "quota_daily_cost_usd": quota_daily_cost_usd,
        "spent_today_usd": spent_today_usd,
        "quota_remaining_cost_usd": quota_daily_cost_usd - spent_today_usd,
        "is_admin": user_role == "admin",
        "disabled_models": disabled_models_of(identity),
        "max_concurrent_requests": identity.get("max_concurrent_requests"),
        # When the account consented to research use, or None: an experiment
        # may copy only the requests of accounts that had (serving/experiments/).
        "research_consent_at": identity.get("research_consent_at"),
        # key_hash identifies the specific hyi-xxx key in use (a user may
        # have multiple). Used as the affinity key for multi-key API rotation;
        # stays the presented key even when acting on behalf of another user.
        "auth_key_hash": key_hash,
        "api_key_id": api_key_id,
        "key_prefix": identity.get("key_prefix"),
        "budget_daily_usd": identity.get("budget_daily_usd"),
        "budget_monthly_usd": identity.get("budget_monthly_usd"),
        "key_spent_today_usd": identity.get("key_spent_today_usd"),
        "key_spent_month_usd": identity.get("key_spent_month_usd"),
        "project_id": identity.get("project_id"),
        "project_name": identity.get("project_name"),
        "project_max_concurrent_requests": identity.get("project_max_concurrent_requests"),
        "project_budget_daily_usd": identity.get("project_budget_daily_usd"),
        "project_budget_monthly_usd": identity.get("project_budget_monthly_usd"),
        "project_spent_today_usd": identity.get("project_spent_today_usd"),
        "project_spent_month_usd": identity.get("project_spent_month_usd"),
        "quota_monthly_cost_usd": identity.get("quota_monthly_cost_usd"),
        "account_spent_month_usd": identity.get("account_spent_month_usd"),
        **tag_context(identity),
    }
    if get_accounting_policy().native:
        # The same limits and spends in the ledger currency, exact (a limit
        # whose native column predates it reads its USD value at the rate);
        # None where the lookup carried no spend.
        for name, amount, usd in (
            ("budget_daily", "budget_daily_amount", "budget_daily_usd"),
            ("budget_monthly", "budget_monthly_amount", "budget_monthly_usd"),
            ("project_budget_daily", "project_budget_daily_amount", "project_budget_daily_usd"),
            (
                "project_budget_monthly",
                "project_budget_monthly_amount",
                "project_budget_monthly_usd",
            ),
            ("quota_monthly_cost", "quota_monthly_cost_amount", "quota_monthly_cost_usd"),
        ):
            context[name] = quota.native_limit(identity, amount, usd)
        for name in (
            "key_spent_today",
            "key_spent_month",
            "project_spent_today",
            "project_spent_month",
            "account_spent_month",
        ):
            context[name] = identity.get(f"{name}_amount")
    allowed = identity.get("allowed_models")
    if api_key_id is not None and allowed is not None:
        context[KEY_ALLOWED_MODELS_KEY] = list(allowed)
    project_allowed = identity.get("project_allowed_models")
    if api_key_id is not None and project_allowed is not None:
        context[PROJECT_ALLOWED_MODELS_KEY] = list(project_allowed)
    context.update(on_behalf.acting_key(identity))
    return context


async def _authenticate_by_api_key(
    request: Request,
    authorization: str | None,
    x_api_key: str | None,
    op_store: Any,
    *,
    want_spend: bool = False,
) -> tuple[dict[str, Any], str, float | None]:
    """Resolve and validate the caller's API key against the database.

    Shared by :func:`verify_api_key` and :func:`verify_api_key_for_balance` --
    both need the same identity/email-verification checks, but only
    ``verify_api_key`` additionally enforces the daily cost quota gate.

    Returns ``(user_row, key_hash, spend_today)``. ``spend_today`` is the
    caller's daily spend when ``want_spend`` was set (the quota gate reads it
    when the attributed identity is the caller) and ``None`` otherwise. Raises
    ``HTTPException(401)`` for a
    missing/invalid key and ``HTTPException(403)`` for an unverified email, and
    for an account whose organization is suspended
    (:func:`_refuse_suspended_organization`).
    """
    # Refuse sources already blocked for repeated auth failures. The *decision*
    # costs no key extraction and no DB lookup, so a flood is shed cheaply.
    # ``ip_info`` is computed once here and reused by the failure logs below.
    # Block only on resolved client IPs (never on proxy address).
    ip_info = get_client_ip_info(request)
    blocked, retry_after = await is_ip_blocked(ip_info)
    if blocked and not _passes_ip_block(authorization, x_api_key):
        # Only once the refusal is settled — and only when the rejection log is
        # actually on — spend anything on making the row useful in the admin
        # dashboard. Without this, every ip_blocked row lands with a null prompt
        # and a null user, which says nothing about what was blocked or whether
        # a real account was caught in someone else's block. Both lookups are
        # bounded (see ``capture_rejected_prompt``) and strictly diagnostic: any
        # failure here leaves the 429 below exactly as it was.
        blocked_prompt: list[dict[str, Any]] | str = ""
        blocked_user: dict[str, Any] | None = None
        try:
            # The gate read goes through the budget too. It looks free, but
            # ``RuntimeSettings._get`` has no single-flight: when its 30 s TTL
            # lapses, every request arriving before the first refresh returns
            # issues its own query, so a flood turns one expiry into a herd
            # against the shared pool — the same cost this whole path is trying
            # not to reintroduce.
            # No ``user`` yet — the caller is identified only below, and only
            # when this says the row would be kept. Passing None means a
            # probe-marked request is treated as loggable here; the definitive
            # probe-trust decision happens in log_rejection with the resolved
            # caller, so the marker still cannot suppress a scanner's row.
            enabled = await bounded_enrichment(
                rejection_logging_enabled(request, status_code=429), default=False
            )
            if enabled:
                blocked_prompt = await capture_rejected_prompt(request)
                blocked_user = await _identify_rejected_caller(authorization, x_api_key, op_store)
        except Exception:
            logger.exception(
                "ip_blocked_enrichment_failed",
                extra={"event": "ip_blocked_enrichment_failed", "remote_ip": ip_info.client_ip},
            )
        # Release the body before queueing. The task below retains the request,
        # so a cached body would outlive the response and make the prompt cap
        # above meaningless — it would free one of two references to the same
        # megabyte. Safe here precisely because the handler never runs.
        release_cached_body(request)
        # Via queue_rejection_log, not log_rejection directly: the write is
        # fire-and-forget, so without a bound on how many captured prompts sit
        # queued behind it, a flood would grow worker memory by up to a megabyte
        # per rejection while rows drain.
        detached_tasks.rejection_log(  # its row is written after the 4xx is sent
            queue_rejection_log(
                request=request,
                status_code=429,
                error_code="ip_blocked",
                reason="auth_failures_exceeded",
                user=blocked_user,
                prompt=blocked_prompt,
            )
        )
        detail = (
            "Too many authentication failures from this IP. Temporarily blocked."
            if ip_info.resolved
            else "Too many unresolved authentication failures. Temporarily blocked."
        )
        raise HTTPException(
            status_code=429,
            detail=detail,
            headers={"Retry-After": str(retry_after)},
        )

    # Extract API key from headers
    api_key = _extract_api_key(authorization, x_api_key)

    if not api_key:
        logger.warning(
            "auth_failure",
            extra={
                "event": "auth_failure",
                "remote_ip": ip_info.client_ip,
                "peer_ip": ip_info.peer_ip,
                "ip_source": ip_info.source,
                "path": request.url.path,
                "key_prefix": None,
                "reason": "missing_api_key",
            },
        )
        await record_auth_failure(ip_info)
        detached_tasks.rejection_log(  # its row is written after the 4xx is sent
            log_rejection(
                request=request,
                status_code=401,
                error_code="auth_missing",
                reason="missing_api_key",
                user=None,
            )
        )
        raise HTTPException(
            status_code=401,
            detail="Missing API key. Use 'Authorization: Bearer hyi-xxx' or 'X-API-Key: hyi-xxx'",
        )

    # Validate key against database
    if not op_store:
        # A configuration state, not a server fault: 503 tells the caller the
        # deployment cannot authenticate anyone right now, and the detail says
        # which of the two supported setups is missing.
        raise HTTPException(status_code=503, detail=auth_database_detail())

    key_hash = hash_api_key(api_key)

    user, spend_today = await _auth_context_with_spend(op_store, key_hash, want_spend=want_spend)

    if not user:
        # Revoked or expired since it proved itself: it no longer passes a block.
        _privileged_keys.pop(key_hash, None)
        # Resolve who the key belongs to, through the same bounded lookup the
        # ip_blocked path above uses. Not gated on ``rejection_logging_enabled``
        # the way that path is: it answers False for every 401 by construction
        # (#1370 excluded auth rejections from the rejection log), so gating on
        # it here would mean never resolving anyone. The switch is
        # ``auth_failure_identify_caller``, which says what this costs.
        #
        # Worth spending because a key that fails here is either nobody's or a
        # deployment's own caller whose credential was rotated, revoked or
        # expired, and only the second is something to go and fix. Unresolved,
        # the two are the same anonymous 401 and the same auth-failure count --
        # which is what left an operator reading a spike alert unable to tell a
        # scanner from their own broken monitor. The lookup itself is sheddable
        # (``_identify_rejected_caller`` runs under the enrichment budget), so
        # this is *the* flood path and stays cheap under one.
        rejected_caller: dict[str, Any] | None = None
        try:
            if get_settings().auth_failure_identify_caller:
                rejected_caller = await _identify_rejected_caller(
                    authorization, x_api_key, op_store
                )
        except Exception:
            logger.exception(
                "auth_failure_enrichment_failed",
                extra={
                    "event": "auth_failure_enrichment_failed",
                    "remote_ip": ip_info.client_ip,
                },
            )
        logger.warning(
            "auth_failure",
            extra={
                "event": "auth_failure",
                "remote_ip": ip_info.client_ip,
                "peer_ip": ip_info.peer_ip,
                "ip_source": ip_info.source,
                "path": request.url.path,
                "key_prefix": api_key[:6] if api_key else None,
                "reason": "invalid_api_key",
                # Both absent for a key this deployment never issued, which is
                # the common case and is itself the signal. ``credential_state``
                # is why it was refused (revoked / expired / user_suspended);
                # the caller is never authenticated here either way.
                "user_id": (rejected_caller or {}).get("user_id"),
                "credential_state": (rejected_caller or {}).get("credential_state"),
            },
        )
        await record_auth_failure(ip_info)
        detached_tasks.rejection_log(  # its row is written after the 4xx is sent
            log_rejection(
                request=request,
                status_code=401,
                error_code="auth_invalid",
                reason=f"key_prefix={api_key[:6] if api_key else None}",
                # Same shape the ip_blocked row uses: carries
                # ``credential_state``, so a row records what state the
                # credential was in and keeps the owner out of ``user_id`` --
                # see ``log_rejection``. ``None`` for an unresolved key.
                user=rejected_caller,
            )
        )
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired API key",
        )

    # Before anything is done for the account: every route that takes a key
    # comes through here, also the ones that spend nothing.
    _refuse_suspended_organization(request, user)

    if await _verification_pending(user):
        raise HTTPException(
            status_code=403,
            detail="Email not verified. Please verify your email to continue.",
        )
    _remember_key_privilege(key_hash, user.get("role"))
    return user, key_hash, spend_today


def _impersonation_service_key_hashes() -> frozenset[str]:
    """Key hashes permitted to act on behalf of another user via ``X-On-Behalf-Of``.

    Currently only the RAG doc-assistant service account (``RAG_API_KEY``): the
    ``/v1/rag/chat`` handler authenticates the real end user by JWT (and
    ``/v1/rag/mcp`` by API key), then embeds the query and generates the answer
    via gateway self-calls under this single key. Honoring the header for that
    key lets those self-calls attribute logs, cost, quota, and per-user
    concurrency to the real end user instead of the shared service account.

    The key alone is not enough: each self-call also carries the assertion the
    gateway signed for it (:mod:`serving.auth.on_behalf`), which
    :func:`_resolve_effective_identity` checks.

    Fails closed: an unset/blank ``RAG_API_KEY`` (or an unset ``API_KEY_SECRET``)
    yields an empty set, disabling impersonation entirely. Recomputed per call (a
    cheap HMAC) so key rotation / env changes take effect without a restart.
    """
    rag_key = (config_value("RAG_API_KEY") or "").strip()
    if not rag_key:
        return frozenset()
    try:
        return frozenset({hash_api_key(rag_key)})
    except ValueError:
        return frozenset()


async def _requested_model(request: Request) -> Any:
    """Return the model a request's JSON body names, or None when it cannot be read.

    Decoded once here and kept by the request (``Request.json``): the route
    reads the same object.
    """
    try:
        body = await request.json()
    except Exception:
        return None
    return body.get("model") if isinstance(body, dict) else None


def _on_behalf_route(request: Request, on_behalf_of: str | None) -> str | None:
    """Return the name a request carrying ``X-On-Behalf-Of`` is asserted by on its route.

    None for a request without the header. A route that takes no request made
    on a user's behalf (:data:`serving.auth.on_behalf.ROUTES`) refuses one with 400,
    whatever key sent it, as the batch routes do: a request that asked to be
    someone else's is served neither as theirs nor as its caller's.
    """
    if not on_behalf_of:
        return None
    route = on_behalf.route_name(request.method, request.url.path)
    if route is None:
        raise HTTPException(
            status_code=400,
            detail=f"X-On-Behalf-Of is not supported on {request.method} {request.url.path}",
        )
    return route


async def _resolve_effective_identity(
    caller: dict[str, Any],
    caller_key_hash: str,
    on_behalf_of: str | None,
    op_store: Any,
    *,
    request: Request,
    route: str | None,
) -> dict[str, Any]:
    """Return the identity a request is attributed to (caller, or an impersonated user).

    Normally the caller. When the *trusted* service account (see
    :func:`_impersonation_service_key_hashes`) sends
    ``X-On-Behalf-Of: <user_id>`` for an existing active user, on *route*
    (:func:`_on_behalf_route`), with the assertion the gateway signed for that
    user and that route (:data:`serving.auth.on_behalf.ASSERTION_HEADER`,
    :func:`serving.auth.on_behalf.asserted_model`), and the request's body names the
    model it asserts, returns that user's identity instead, so the request
    attributes to the real end user.

    That identity is the user's in quotas, organization, disabled models and
    tags, but its role is capped (:func:`serving.auth.on_behalf.capped_role`): never
    above the role of the service account, never admin. It also names the key
    that made the request (:data:`serving.auth.on_behalf.ON_BEHALF_KEY_ID`), so its
    probe marker is never honoured.

    The service account's request is refused (403) when the assertion does not
    hold, and when the user it names is unknown or not active (an account
    deactivated since the assistant signed for it): the key alone names
    nobody, and a request that asked to be someone else's is never served as
    the service account's instead. Another key's header is ignored, and the
    request is that caller's own; so is a blank one. A bad header never turns
    auth into a 500.

    A target whose organization is suspended is not such a case: its identity
    is returned with ``organization_suspended`` set, as a key lookup's row
    carries it, and :func:`verify_api_key` refuses the request.

    The returned dict is shaped like the ``get_auth_context_by_key_hash`` row
    that :func:`verify_api_key` consumes downstream: ``user_id``, ``user_name``,
    ``role``, ``quota_daily_cost_usd``, ``quota_monthly_cost_usd``,
    ``preferences``, ``max_concurrent_requests``.
    """
    if not on_behalf_of:
        return caller
    if caller_key_hash not in _impersonation_service_key_hashes():
        logger.warning(
            "Ignoring X-On-Behalf-Of from non-service caller (user_id=%s)",
            caller.get("user_id"),
        )
        return caller
    asserted_model = (
        None
        if route is None
        else on_behalf.asserted_model(
            request.headers.get(on_behalf.ASSERTION_HEADER), user_id=on_behalf_of, route=route
        )
    )
    # The body is read only once the assertion is known to be this gateway's:
    # a made-up one is refused first, so holding the key does not let anyone
    # have a body read and decoded outside the intake budget that bounds this
    # before admission (serving/servers/concurrency.py).
    if asserted_model is None or await _requested_model(request) != asserted_model:
        logger.warning(
            "Refusing X-On-Behalf-Of %r from the service account (user_id=%s): "
            "no assertion of this gateway's holds for it",
            on_behalf_of,
            caller.get("user_id"),
        )
        raise HTTPException(
            status_code=403,
            detail=(
                "X-On-Behalf-Of is honoured only with this gateway's own assertion "
                "for that user, route and model"
            ),
        )
    target = await op_store.get_user_by_id(on_behalf_of) if op_store else None
    if not target or target.get("status") != "active":
        logger.warning(
            "Refusing X-On-Behalf-Of %r from the service account: no active user by that id",
            on_behalf_of,
        )
        raise HTTPException(
            status_code=403,
            detail="X-On-Behalf-Of names no active user",
        )
    # The end user's own quotas, daily and monthly, gate what is spent on their
    # behalf; their spend counters are keyed by user_id, so they meet the same
    # limits as their own key would.
    # And the organization the end user is a member of: what is spent on their
    # behalf counts against its limit as their own requests do.
    daily, monthly, daily_amount, monthly_amount, organization = await _account_quotas(
        op_store, target
    )
    return {
        "user_id": target["id"],
        "user_name": target.get("user_name"),
        # The service account's role at most, and never admin: the request
        # reaches no model, route pin or admin limit its own key could not.
        "role": on_behalf.capped_role(target.get("role"), caller.get("role")),
        "quota_daily_cost_usd": daily,
        "quota_monthly_cost_usd": monthly,
        "quota_daily_cost_amount": daily_amount,
        "quota_monthly_cost_amount": monthly_amount,
        "preferences": target.get("preferences"),
        # With the models its organization turned off for it: on behalf of an
        # account, a model is refused as it is for the account's own key.
        ORGANIZATION_DISABLED_MODELS_KEY: target.get(ORGANIZATION_DISABLED_MODELS_KEY),
        "max_concurrent_requests": target.get("max_concurrent_requests"),
        **organization,
        # The end user's tags: their concurrency cap and model allowlist.
        **{
            key: target.get(key)
            for key in (USER_TAGS_KEY, TAG_MAX_CONCURRENT_KEY, TAG_ALLOWED_MODELS_KEY)
        },
        # The key that made the request: its probe marker is not honoured.
        on_behalf.ON_BEHALF_KEY_ID: caller["id"],
    }


async def _account_quotas(
    op_store: Any, user: dict[str, Any]
) -> tuple[Any, Any, Any, Any, dict[str, Any]]:
    """The daily and monthly cost quotas of *user*'s account, for spending on their behalf.

    The account's quotas are stored on each of its API keys (any live one
    answers, :meth:`get_quota_context_for_user`). An account with no live key
    -- its owner revoked them, an administrator revoked, suspended or deleted
    them, or they expired -- is held to the quota the account records, the
    one its next key would take
    (:meth:`~serving.storage.base.OperationalStore.get_account_quota`):
    losing its keys never lifts a limit an administrator set. A daily quota
    the record leaves NULL is read as its keys read it, the store's default
    (``_DEFAULT_DAILY_QUOTA_USD``, $1000 a day), while the account holds key
    rows, revoked ones included: a key added now would carry NULL too. Only
    an account with no daily quota recorded and no key rows -- none ever
    created, or every one deleted outright -- gets what its first key would:
    its role's default daily quota, not the far larger default that a key
    row with no quota stands for. Either way its user tags' quotas hold it
    (:func:`serving.user_tags.apply_tag_quotas`): the lookup folds them in,
    and the recorded quota or the role default is held to the ones *user*'s
    row carries.

    The last element is the organization the account is a member of, as the
    columns an identity carries it in (:data:`serving.organizations.ORGANIZATION_COLUMNS`),
    empty for an account in none. The monthly quota is the account's own --
    the recorded one, for an account with no live key -- and for a member the
    lower of that and what its organization has for it (the limit it set for
    the member, else its default): from the same row for an account with a
    key, read on its own for one without -- an administrator of the
    organization sets a limit for a member that has no key too.
    """
    rows = await op_store.get_quota_context_for_user(user["id"])
    if rows:
        row = rows[0]
        return (
            row.get("quota_daily_cost_usd"),
            row.get("quota_monthly_cost_usd"),
            quota.native_limit(row, "quota_daily_cost_amount", "quota_daily_cost_usd"),
            quota.native_limit(row, "quota_monthly_cost_amount", "quota_monthly_cost_usd"),
            organizations.columns_of(row),
        )
    record = await op_store.get_account_quota(user["id"])
    scope = await organizations.spend_scope_of(op_store, user["id"]) or {}
    if record is not None and (
        record.get("quota_daily_cost_usd") is not None or record.get("has_key")
    ):
        # The daily quota a key added now would take (``create_key`` with
        # ``inherit_account_quota``): NULL, the store's default, when the
        # account's keys carry no quota.
        daily = record.get("quota_daily_cost_usd")
        daily_amount = quota.native_limit(record, "quota_daily_cost_amount", "quota_daily_cost_usd")
    else:
        # Imported here: the router imports this module.
        from serving.config.runtime_settings import get_runtime_settings_instance
        from serving.servers.routers.user_routes import get_default_daily_quota_for_role

        try:
            runtime_settings = get_runtime_settings_instance()
        except RuntimeError:
            runtime_settings = None
        role = user.get("role") or "free"
        daily = await get_default_daily_quota_for_role(role, runtime_settings)
        daily_amount = get_accounting_policy().from_usd(daily)
    # The account's own monthly quota, and for a member its organization's
    # limit (which already counts the record, but not a revoked key's copy):
    # the lower holds.
    monthly, monthly_amount = _lowest_monthly_quota(record or {}, scope)
    held = apply_tag_quotas(
        {
            "quota_daily_cost_usd": daily,
            "quota_daily_cost_amount": daily_amount,
            "quota_monthly_cost_usd": monthly,
            "quota_monthly_cost_amount": monthly_amount,
            TAG_QUOTA_DAILY_KEY: user.get(TAG_QUOTA_DAILY_KEY),
            TAG_QUOTA_MONTHLY_KEY: user.get(TAG_QUOTA_MONTHLY_KEY),
        }
    )
    return (
        held["quota_daily_cost_usd"],
        held["quota_monthly_cost_usd"],
        held["quota_daily_cost_amount"],
        held["quota_monthly_cost_amount"],
        organizations.columns_of(scope),
    )


def _lowest_monthly_quota(*rows: dict[str, Any]) -> tuple[Any, Decimal | None]:
    """The lowest monthly quota *rows* hold, ``(usd, native amount)``; ``(None, None)`` for none.

    Compared in the ledger currency, a row without its native amount read at
    the fixed rate (:func:`serving.quota.native_limit`); a row whose quota is
    NULL sets none.
    """
    lowest: tuple[Any, Decimal | None] = (None, None)
    for row in rows:
        amount = quota.native_limit(row, "quota_monthly_cost_amount", "quota_monthly_cost_usd")
        if amount is None or (lowest[1] is not None and lowest[1] <= amount):
            continue
        usd = row.get("quota_monthly_cost_usd")
        lowest = (get_accounting_policy().to_usd(amount) if usd is None else usd, amount)
    return lowest


# The only routes an agent-job token may reach. An allowlist rather than a
# denylist: a new control-plane route must not silently become reachable by a
# sandbox credential just because nobody remembered to exclude it.
#
# **Whole paths, not prefixes.** A prefix match extends the grant to every
# route that happens to live under one — which is how `/v1/responses/{id}`
# became reachable: a sandbox could read, and delete, responses its owner
# stored from anywhere. Sub-paths that belong here are named, so adding one is
# a decision rather than a side effect of a route's URL.
#
# `count_tokens` is included deliberately: agents call it before a request, it
# bills nothing, and refusing it breaks the flow it belongs to.
_AGENT_TOKEN_PATHS = frozenset(
    {
        "/v1/chat/completions",
        "/v1/completions",
        "/v1/messages",
        "/v1/messages/count_tokens",
        "/v1/responses",
        "/anthropic/v1/messages",
        "/anthropic/v1/messages/count_tokens",
    }
)

# `/v1/embeddings` is deliberately absent. A grant's `allowed_models` come from
# the chat catalog, so it names no embedding model at all — and the scope check
# runs in the two chat routers, not there. Admitting the route would have meant
# an agent credential reaching an inference surface with no model scope applied
# to it whatsoever.


def _is_inference_path(request: Request) -> bool:
    """Return whether this request targets a route a sandbox credential may use."""
    return request.url.path.rstrip("/") in _AGENT_TOKEN_PATHS


def publish_caller_role(user_ctx: dict[str, Any]) -> dict[str, Any]:
    """Expose the authenticated caller's role on the request context.

    The multi-key pool reads it to skip upstream provider keys reserved for a
    higher tier (see ``serving.adapters.key_pool``). Published here rather than
    per-router so every authenticated inference surface — chat completions,
    ``/v1/messages``, responses, embeddings — is covered by one hop; work run
    outside an HTTP request on a user's behalf (the batch worker) publishes it
    through here too. Returns *user_ctx* unchanged so call sites can wrap their
    ``return``.
    """
    req_ctx.update(
        {
            req_ctx.USER_ROLE: user_ctx.get("role") or "free",
            req_ctx.PROJECT_ID: user_ctx.get("project_id") or "",
        }
    )
    return user_ctx


def _quota_exceeded(
    request: Request,
    *,
    user_id: str,
    role: str,
    refusal: quota.BudgetRefusal,
    context: dict[str, Any] | None = None,
) -> HTTPException:
    """Log the budget rejection and return the 429 every quota-gated route answers.

    The refusal's ``*_usd`` values keep their USD meaning; a refusal decided in
    the native ledger also carries the exact native amounts, which the shared
    builder reports with the ``X-Accounting-Currency`` header.

    *context*, the identity the request was authenticated as, carries the key
    that made a request on the user's behalf
    (:data:`serving.auth.on_behalf.ON_BEHALF_KEY_ID`) into the rejection log, so its
    probe marker is not honoured and the rejection is logged.
    """
    error_code = (
        "quota_exceeded" if refusal.scope == "account" else f"{refusal.scope}_budget_exceeded"
    )
    native = (
        f" quota={refusal.limit_amount} spent={refusal.spent_amount} "
        f"currency={get_accounting_policy().currency}"
        if refusal.limit_amount is not None
        else ""
    )
    detached_tasks.rejection_log(  # its row is written after the 4xx is sent
        log_rejection(
            request=request,
            status_code=429,
            error_code=error_code,
            reason=(
                f"scope={refusal.scope} window={refusal.window} "
                f"quota_usd={refusal.limit_usd:.4f} spent_usd={refusal.spent_usd:.4f}{native}"
            ),
            user={
                "user_id": user_id,
                "role": role,
                # The caller passed key auth to reach the quota gate, so
                # the rejection log's probe-trust check sees a real key.
                "authenticated": True,
                **on_behalf.acting_key(context),
            },
        )
    )
    body, headers = quota.refusal_payload(
        refusal, contact_email=_quota_contact(), quota_note=_quota_note()
    )
    return HTTPException(status_code=429, detail=body, headers=headers)


async def verify_api_key(
    request: Request,
    authorization: str | None = Header(None),
    x_api_key: str | None = Header(None, alias="X-API-Key"),
    x_on_behalf_of: str | None = Header(None, alias="X-On-Behalf-Of"),
    op_store=Depends(get_operational_store),
    log_store=Depends(get_log_store),
) -> dict[str, Any]:
    """Verify API key and enforce quotas.

    Returns user context dict with user_id, role, etc.
    Raises HTTPException(400/401/403/429) on auth/quota failures.

    The docs assistant's service account may present ``X-On-Behalf-Of:
    <user_id>``, with the assertion the gateway signed for that user, route and
    model, to attribute the request (logs, cost, quota, concurrency) to that end
    user instead of to itself; see :func:`_resolve_effective_identity`. Only
    the routes in :data:`serving.auth.on_behalf.ROUTES` take the header; every other
    route refuses it with 400. The presented key is still what is authenticated
    and rate-limited at the transport layer.
    """
    # A header parameter left out of a direct call is its FastAPI default.
    on_behalf_of = x_on_behalf_of if isinstance(x_on_behalf_of, str) else None
    on_behalf_route = _on_behalf_route(request, on_behalf_of)
    # Agent-sandbox capability tokens (issue #1041) are a distinct credential
    # namespace (``ajt.`` vs ``hyi-``) resolved against the job fence rather
    # than the api_keys table, so the sandbox never needs a second credential
    # and revocation is automatic. Checked before the auth-disabled shortcut:
    # a job's budget and cost attribution are cost controls, not authn, and
    # must hold in every deployment. Ordinary keys pay one prefix comparison.
    presented_key = _extract_api_key(authorization, x_api_key)
    if grants.looks_like_grant_token(presented_key):
        # An agent token buys inference and nothing else. This dependency is
        # shared with the owner-facing control plane (/v1/agent/jobs), so
        # resolving one here as its owner's normal context would let a sandbox
        # enumerate, cancel, or create that owner's other jobs — the exact
        # authority the model scope exists to withhold.
        if not _is_inference_path(request):
            raise HTTPException(
                status_code=403,
                detail={
                    "error": {
                        "type": "insufficient_scope",
                        "message": ("This credential may only be used for model inference."),
                    }
                },
            )
        try:
            if grants.looks_like_grant_token(presented_key):
                # The grant path meters against the account's quotas, which
                # the legacy branch below this return never reached.
                return publish_caller_role(
                    await authenticate_grant_model_call(presented_key, op_store=op_store)
                )
        except AgentQuotaExceeded as exc:
            # Same body and headers as the direct path's 429, from the same
            # builder: a caller must not be able to tell which door it used.
            body, headers = quota.refusal_payload(
                exc.refusal,
                contact_email=_quota_contact(),
                quota_note=_quota_note(),
            )
            raise HTTPException(status_code=429, detail=body, headers=headers) from exc
        except AgentOrganizationSuspended as exc:
            # The refusal a key of the same account gets.
            _refuse_suspended_organization(
                request,
                {
                    **exc.organization,
                    "organization_suspended": True,
                    "user_id": exc.user_id,
                    "role": exc.role,
                },
            )
            raise  # not reached: the line above raises
        except AgentModelAuthError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"error": {"type": "agent_job_auth", "message": exc.message}},
            ) from exc

    # Check if auth is enabled
    if not is_user_auth_enabled():
        # Auth disabled - allow all, mark as anonymous.
        return publish_caller_role(_anonymous_context())

    # Before the first read of the spend counters: see SpendCheck.read_at.
    spend_read_at = time.monotonic()
    caller, key_hash, caller_spend = await _authenticate_by_api_key(
        request, authorization, x_api_key, op_store, want_spend=not on_behalf_of
    )
    # The presented key is always the one whose last_used we touch, even when the
    # request is attributed to another user via X-On-Behalf-Of.
    caller_key_id = caller["id"]

    # Resolve who this request is attributed to: normally the caller, or an end
    # user when a trusted service account (the RAG doc-assistant) acts on their
    # behalf. Everything below — quota gate, cost counter, returned context —
    # keys off this identity, so log attribution and per-user concurrency follow.
    identity = await _resolve_effective_identity(
        caller,
        key_hash,
        on_behalf_of,
        op_store,
        request=request,
        route=on_behalf_route,
    )
    effective_user_id = identity["user_id"]
    if identity is not caller:
        # The account the request is charged to is refused like its own key
        # would be. It is not served as the service account instead: that
        # would spend for a member of a suspended organization.
        _refuse_suspended_organization(request, identity)

    # Pre-check daily cost quota via operational store counter table. On the
    # common path (no X-On-Behalf-Of) the spend arrived with the auth lookup in
    # one round-trip (issue #185); an impersonated identity reads its own
    # counter, since the key lookup joined the caller's spend.
    api_key_id = caller_key_id if identity is caller else None

    # Check the key's budgets, then the project's and the account's quota,
    # counting requests in flight and costs not yet written as well. This
    # refuses early; the request's admission (enforce_user_concurrency) checks
    # again and reserves its estimate in one step, against the check carried
    # in the context. A non-USD ledger compares the native limits and counters;
    # the USD values in the context are their exact equivalents at the rate.
    check, quota_daily_cost_usd, cost_spent, limit_amount, spent_amount = await _gate(
        identity,
        api_key_id=api_key_id,
        op_store=op_store,
        spent_usd=caller_spend,
        read_at=spend_read_at,
    )
    refusal = check.refusal()
    if refusal is not None:
        raise _quota_exceeded(
            request,
            user_id=effective_user_id,
            role=identity.get("role") or "free",
            refusal=refusal,
            context=identity,
        )

    # Update last_used timestamp on the presented key — fire-and-forget
    # (issue #185): telemetry, not a gate, so the response no longer waits on
    # the write, and debounced to once a minute per key. Failures surface
    # through the tracked-task alert rule.
    touch_key_last_used(op_store, caller_key_id)

    # Return user context for the attributed identity. The native amounts ride
    # along so surfaces that need exact ledger precision (the Anthropic balance
    # endpoint) do not have to round-trip the USD compatibility fields.
    context = _user_context(
        identity,
        key_hash=key_hash,
        api_key_id=api_key_id,
        quota_daily_cost_usd=quota_daily_cost_usd,
        spent_today_usd=cost_spent,
    )
    # The application the request comes from: the one that created the
    # presented key, proven by its secret (serving.reserved_models). On the
    # allowlists' condition: a model reserved for it is reached with its own
    # key, not on behalf of someone else.
    application = requesting_application(caller, request.headers)
    if api_key_id is not None and application is not None:
        context[KEY_APPLICATION_KEY] = application
    context[SPEND_CHECK_KEY] = check
    context["quota_daily_cost"] = limit_amount
    context["spent_today"] = spent_amount
    return publish_caller_role(context)


async def authenticate_stored_key(
    key_hash: str | None, op_store: Any, *, check_quota: bool = True
) -> dict[str, Any]:
    """Authenticate, as of now, the owner of work stored under an API key.

    For work that runs after the request that stored it has gone -- a batch
    item -- and has to stop wherever a live request presenting the same key
    would be refused. Applies what :func:`verify_api_key` applies to an
    ``hyi-`` key: key status and expiry, account status, email/phone
    verification and the cost quotas, read uncached
    (:func:`_auth_context_with_spend`), and returns the same user context --
    role, disabled models, per-user concurrency override -- from the same
    builder.

    It is not a request, so none of the request side effects happen: no
    ``last_used_at`` write, no IP block consulted or recorded, no rejection
    logged, and the caller role is not published. Whoever opens a request scope
    for the work publishes it there (:func:`publish_caller_role`).

    Args:
        key_hash: ``api_keys.key_hash`` of the key the work was stored under,
            or ``None`` when it was stored while user auth was disabled.
        op_store: The operational store.

    Returns:
        The user context :func:`verify_api_key` would return for the key now.
        While user auth is disabled that is its anonymous context, whatever the
        key, as it is for a live request.

    Raises:
        StoredKeyRejected: The key no longer authenticates its owner.
        StoredKeyOrganizationSuspended: The owner's organization is suspended.
            The key works again after a restore, so the work must wait and
            not fail.
        StoredKeyQuotaExceeded: The key has spent its budget, or the owner's
            account its daily or monthly cost quota.
        Exception: Whatever the store raised, unchanged: the answer is unknown,
            not no. Also raised without an operational store to ask.

    ``check_quota`` False skips the cost quotas, for work that spends
    nothing (validating a batch's input).
    """
    if not is_user_auth_enabled():
        return _anonymous_context()
    if key_hash is None:
        raise StoredKeyRejected(
            "user authentication is now enabled and the work was stored without an API key"
        )
    if not op_store:
        raise RuntimeError(auth_database_detail())

    spend_read_at = time.monotonic()
    user, spend_today = await _auth_context_with_spend(op_store, key_hash, want_spend=True)
    if not user:
        raise StoredKeyRejected(
            "the API key was revoked or has expired, or the account is inactive"
        )
    organization = organizations.suspended_in(user)
    if organization is not None:
        raise StoredKeyOrganizationSuspended(organization)
    if await _verification_pending(user):
        raise StoredKeyRejected("the account's email or phone is not verified")

    check: SpendCheck | None = None
    if check_quota:
        check, quota_daily_cost_usd, cost_spent, limit_amount, spent_amount = await _gate(
            user,
            api_key_id=user.get("id"),
            op_store=op_store,
            spent_usd=spend_today,
            read_at=spend_read_at,
        )
        refusal = check.refusal()
        if refusal is not None:
            raise stored_key_quota_exceeded(refusal, check=check)
    else:
        policy = get_accounting_policy()
        limit_amount, spent_amount = await quota.daily_amounts(
            op_store, user["user_id"], user, spent_usd=spend_today
        )
        if not policy.native:
            quota_daily_cost_usd = _daily_quota_usd(user)
            cost_spent = spend_today or 0.0
        else:
            quota_daily_cost_usd = float(policy.to_usd(limit_amount))
            cost_spent = float(policy.to_usd(spent_amount))
    context = _user_context(
        user,
        key_hash=key_hash,
        api_key_id=user.get("id"),
        quota_daily_cost_usd=quota_daily_cost_usd,
        spent_today_usd=cost_spent,
    )
    if check is not None:
        # The worker admits the work against it (SpendCheck.admit).
        context[SPEND_CHECK_KEY] = check
    context["quota_daily_cost"] = limit_amount
    context["spent_today"] = spent_amount
    return context


def stored_key_quota_exceeded(
    refusal: quota.BudgetRefusal, *, check: SpendCheck | None = None
) -> StoredKeyQuotaExceeded:
    """The :class:`StoredKeyQuotaExceeded` that reports *refusal*, made on *check*."""
    return StoredKeyQuotaExceeded(
        quota_usd=refusal.limit_usd,
        spent_usd=refusal.spent_usd,
        reset_at=refusal.reset_at(),
        scope=refusal.scope,
        window=refusal.window,
        check=check,
    )


async def verify_batch_management_identity(
    request: Request,
    authorization: str | None = Header(None),
    x_api_key: str | None = Header(None, alias="X-API-Key"),
    x_on_behalf_of: str | None = Header(None, alias="X-On-Behalf-Of"),
    op_store=Depends(get_operational_store),
) -> dict[str, Any]:
    """Authenticate a caller managing batches and files, without the daily quota gate.

    Everything :func:`verify_api_key` checks about the key and the account
    still applies -- a revoked or expired key, a suspended, deleted or
    unverified account, a blocked IP -- and the same user context comes back,
    role and admin flag included. Only the cost quotas are left out:
    listing, reading, downloading, cancelling and deleting what one already
    submitted spends nothing, and must keep working exactly when the quota is
    spent. The context carries ``quota_exceeded`` (and the refusal itself) so a
    route that does create work enforces the key's budgets and the account's
    quota itself (:func:`enforce_daily_quota`), after its idempotency check.

    Agent-sandbox grant tokens and ``X-On-Behalf-Of`` are refused: batch work
    runs later under the key that created it, which neither of those is.
    """
    presented_key = _extract_api_key(authorization, x_api_key)
    if grants.looks_like_grant_token(presented_key):
        raise HTTPException(
            status_code=403,
            detail={
                "error": {
                    "type": "insufficient_scope",
                    "message": "This credential may only be used for model inference.",
                }
            },
        )
    if x_on_behalf_of:
        raise HTTPException(
            400,
            "X-On-Behalf-Of is not supported for batches: a batch belongs to the key that "
            "creates it",
        )
    if not is_user_auth_enabled():
        return publish_caller_role({**_anonymous_context(), "quota_exceeded": False})

    spend_read_at = time.monotonic()
    user, key_hash, spend_today = await _authenticate_by_api_key(
        request, authorization, x_api_key, op_store, want_spend=True
    )
    touch_key_last_used(op_store, user["id"])
    check, quota_daily_cost_usd, cost_spent, limit_amount, spent_amount = await _gate(
        user,
        api_key_id=user["id"],
        op_store=op_store,
        spent_usd=spend_today,
        read_at=spend_read_at,
    )
    refusal = check.refusal()
    context = _user_context(
        user,
        key_hash=key_hash,
        api_key_id=user["id"],
        quota_daily_cost_usd=quota_daily_cost_usd,
        spent_today_usd=cost_spent,
    )
    # Carry the native amounts too so the route-level gate below reports the
    # ledger currency without a lossy USD round trip.
    context["quota_daily_cost"] = limit_amount
    context["spent_today"] = spent_amount
    context["quota_exceeded"] = refusal is not None
    context[_BUDGET_REFUSAL_KEY] = refusal
    return publish_caller_role(context)


#: Where a management identity carries the limit it has spent, if any.
_BUDGET_REFUSAL_KEY = "budget_refusal"


def _daily_refusal_from_context(user_ctx: dict[str, Any]) -> quota.BudgetRefusal:
    """The account's daily refusal for a context that did not record its refusal.

    On a non-USD ledger the context's native ``quota_daily_cost`` and
    ``spent_today`` are the amounts reported; their USD equivalents follow.
    """
    policy = get_accounting_policy()
    limit_amount = user_ctx.get("quota_daily_cost")
    spent_amount = user_ctx.get("spent_today")
    if not policy.native or limit_amount is None or spent_amount is None:
        return quota.BudgetRefusal(
            "account",
            "day",
            float(user_ctx.get("quota_daily_cost_usd") or 0.0),
            float(user_ctx.get("spent_today_usd") or 0.0),
        )
    limit_amount, spent_amount = money_decimal(limit_amount), money_decimal(spent_amount)
    return quota.BudgetRefusal(
        "account",
        "day",
        float(policy.to_usd(limit_amount)),
        float(policy.to_usd(spent_amount)),
        limit_amount=limit_amount,
        spent_amount=spent_amount,
    )


def enforce_daily_quota(request: Request, user_ctx: dict[str, Any]) -> None:
    """Refuse with the budget 429 when a management identity has spent a limit."""
    if not user_ctx.get("quota_exceeded"):
        return
    refusal = user_ctx.get(_BUDGET_REFUSAL_KEY) or _daily_refusal_from_context(user_ctx)
    raise _quota_exceeded(
        request,
        user_id=user_ctx.get("user_id") or "anonymous",
        role=user_ctx.get("role") or "free",
        refusal=refusal,
    )


async def verify_api_key_for_balance(
    request: Request,
    authorization: str | None = Header(None),
    x_api_key: str | None = Header(None, alias="X-API-Key"),
    op_store=Depends(get_operational_store),
) -> dict[str, Any]:
    """Authenticate an API key for a balance check, without the quota gate.

    Unlike :func:`verify_api_key`, this never raises 429 for an exhausted
    quota -- checking remaining balance must keep working exactly when the
    balance is low or zero. Read-only: does not update ``last_used_at``.
    """
    if not is_user_auth_enabled():
        return {"user_id": "anonymous", "authenticated": False}

    user, key_hash, caller_spend = await _authenticate_by_api_key(
        request, authorization, x_api_key, op_store, want_spend=True
    )

    limit_amount, spent_amount = await quota.daily_amounts(
        op_store, user["user_id"], user, spent_usd=caller_spend
    )
    policy = get_accounting_policy()

    if not policy.native:
        quota_daily_cost_usd = _daily_quota_usd(user)
        cost_spent = caller_spend
    else:
        quota_daily_cost_usd = float(policy.to_usd(limit_amount))
        cost_spent = float(policy.to_usd(spent_amount))
    context = _user_context(
        user,
        key_hash=key_hash,
        api_key_id=user.get("id"),
        quota_daily_cost_usd=quota_daily_cost_usd,
        spent_today_usd=cost_spent,
    )
    # The balance in the ledger currency, exact, beside its USD equivalents.
    context["currency"] = policy.currency
    context["quota_daily_cost"] = limit_amount
    context["spent_today"] = spent_amount
    return context


async def read_balance_limits(
    request: Request,
    authorization: str | None,
    x_api_key: str | None,
    op_store: Any,
) -> dict[str, Any] | None:
    """Authenticate a balance poll and return the counters it should display.

    ``None`` means user auth is disabled, so there is no quota. Otherwise the
    dict is :func:`_quota_counters` plus ``user_id``. A missing or invalid key
    is a 401, the same as :func:`verify_api_key_for_balance`. An exhausted
    quota is not a 429, and ``last_used_at`` is not updated: reading the
    balance must keep working when nothing is left to spend.
    """
    if not is_user_auth_enabled():
        return None
    user, _key_hash, cost_spent = await _authenticate_by_api_key(
        request, authorization, x_api_key, op_store, want_spend=True
    )
    limits = await _quota_counters(
        user,
        api_key_id=user.get("id"),
        op_store=op_store,
        quota_daily_cost_usd=_daily_quota_usd(user),
        spent_today_usd=float(cost_spent or 0.0),
    )
    limits["user_id"] = user["user_id"]
    return limits


async def optional_verify_api_key(
    request: Request,
    authorization: str | None = Header(None),
    x_api_key: str | None = Header(None, alias="X-API-Key"),
    op_store=Depends(get_operational_store),
) -> dict[str, Any] | None:
    """Lightweight identity lookup — no quota check, no last_used_at write.

    Returns a minimal user context (with ``is_admin``) when a valid API key is
    present, or ``None`` when the key is missing/invalid.  Designed for
    read-only endpoints like ``/v1/models`` that need admin visibility without
    side-effects. A valid key of an account whose organization is suspended is
    refused with the 403 of :func:`_refuse_suspended_organization`.
    """
    # Auth disabled — treat caller as anonymous admin
    if not is_user_auth_enabled():
        return {"user_id": "anonymous", "role": "admin", "authenticated": False, "is_admin": True}

    # Extract API key from headers
    api_key = None
    if authorization and authorization.startswith("Bearer "):
        api_key = authorization[7:]
    elif x_api_key:
        api_key = x_api_key

    if not api_key:
        return None  # No key supplied — anonymous

    if not op_store:
        logger.warning("optional_verify_api_key: DB unavailable, cannot resolve identity")
        raise HTTPException(status_code=503, detail=auth_database_detail())

    try:
        key_hash = hash_api_key(api_key)
    except ValueError as exc:
        logger.error("optional_verify_api_key: API_KEY_SECRET not set")
        raise HTTPException(
            status_code=500, detail="Server authentication misconfiguration"
        ) from exc

    try:
        row = await op_store.get_auth_context_lightweight(key_hash)
    except DatabaseBusyError:
        # The app's 503 with Retry-After: busy, not broken.
        raise
    except Exception as exc:
        logger.exception("optional_verify_api_key: DB query failed")
        raise HTTPException(status_code=500, detail="Database error during authentication") from exc

    if not row:
        return None  # Key invalid or expired — treat as anonymous

    # A live key of a member of a suspended organization is not anonymous: it
    # is refused, here as on every other route that takes a key.
    _refuse_suspended_organization(request, row)

    require_verification = get_settings().signup_require_email_verification
    try:
        from serving.config.runtime_settings import get_runtime_settings_instance

        rs = get_runtime_settings_instance()
        require_verification = await rs.get_bool("signup_require_email_verification")
    except Exception as exc:
        logger.warning(
            "RuntimeSettings lookup for signup_require_email_verification failed; "
            f"falling back to env: {exc}"
        )
    if (
        require_verification and row["email"] and not row["email_verified"]
    ) or phone_identity_unverified(row):
        return None

    user_role = row["role"] or "free"
    application = requesting_application(row, request.headers)
    return {
        "user_id": row["user_id"],
        "role": user_role,
        "authenticated": True,
        "is_admin": user_role == "admin",
        "disabled_models": disabled_models_of(row),
        "max_concurrent_requests": row.get("max_concurrent_requests"),
        # key_hash identifies the specific hyi-xxx key in use (a user may
        # have multiple). Used as the affinity key for multi-key API rotation.
        "auth_key_hash": key_hash,
        **(
            {PROJECT_ALLOWED_MODELS_KEY: list(row["project_allowed_models"])}
            if row.get("project_allowed_models") is not None
            else {}
        ),
        # The key's allowlist narrows the listings this context is for.
        **(
            {KEY_ALLOWED_MODELS_KEY: list(row["allowed_models"])}
            if row.get("allowed_models") is not None
            else {}
        ),
        # So do the account's user tags' (serving.user_tags).
        **tag_context(row),
        # A model reserved for an application is listed for the requests that
        # come from it: its key, with its secret (serving.reserved_models).
        **({KEY_APPLICATION_KEY: application} if application is not None else {}),
    }


def _next_utc_midnight() -> datetime:
    """Return the next UTC midnight timestamp."""
    now = datetime.now(UTC)
    return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


async def log_admin_action(
    db_logger,
    admin_ip: str | None = None,
    action: str | None = None,
    target_user_id: str | None = None,
    details: dict[str, Any] | None = None,
    success: bool = True,
    *,
    actor: AuditActor | None = None,
    target: AuditTarget | None = None,
    organization_id: str | None = None,
) -> None:
    """Log an action to the audit trail.

    Accepts either an OperationalStore or a legacy DatabaseLogger. Callers
    are migrating to pass the store directly; during transition both are
    supported, and both write the same row (``serving.storage.audit_schema``).

    New writers pass *actor* and *target* (see :mod:`serving.audit`) and no
    *admin_ip* / *target_user_id*: the row's source address comes from the
    actor, and ``target_user_id`` is set only for a user target. The
    positional legacy form still works and writes a row whose actor is "not
    recorded".

    Args:
        db_logger: OperationalStore or DatabaseLogger instance
        admin_ip: Legacy: the value to store raw in ``admin_ip``
        action: Action type (e.g., 'create_key', 'revoke_key')
        target_user_id: Legacy: the value to store raw in ``target_user_id``
        details: Additional context (will be stored as JSONB)
        success: Whether the action succeeded
        actor: Who acted
        target: What was acted on
        organization_id: The organization the row belongs to, if any
    """
    if not action:
        raise ValueError("log_admin_action needs an action")
    if not db_logger:
        return  # Silently skip if logging not configured

    # Use store method if available (new path)
    if hasattr(db_logger, "log_admin_action"):
        # Named only for a row that has one, so a store written before
        # organizations existed keeps receiving the call it knows.
        scope = {"organization_id": organization_id} if organization_id is not None else {}
        await db_logger.log_admin_action(
            admin_ip=admin_ip,
            action=action,
            target_user_id=target_user_id,
            details=details,
            success=success,
            actor=actor,
            target=target,
            **scope,
        )
        return

    # Legacy path: raw pool access (will be removed after full migration)
    if not getattr(db_logger, "pool", None):
        return

    from serving.storage.audit_schema import insert_audit_row

    columns = audit_columns(
        admin_ip=admin_ip,
        target_user_id=target_user_id,
        actor=actor,
        target=target,
        organization_id=organization_id,
    )
    async with db_logger.pool.acquire() as conn:
        await insert_audit_row(
            conn, columns=columns, action=action, details=details, success=success
        )
