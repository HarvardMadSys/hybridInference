"""Public signup availability and domain-based approval policy.

The site configuration (``SITE_CONFIGURATION``) can disable public signup.
Otherwise the runtime ``signup_enabled`` setting (falling back to the
environment) decides whether registration is available. The API and console
share this decision.

``/site-config`` is unauthenticated and read while rendering every console
page, so that runtime read is coalesced: concurrent callers that miss the
settings TTL share one store round-trip, and a read that fails or hangs is
remembered for ``_SIGNUP_POLICY_FAILURE_TTL_SECONDS`` so a database incident
costs one timeout per window instead of one per request.

The allowlist is stored in ``signup_allowed_domains``. Match rules:

- Exact rows match the email's domain case-insensitively after trim.
- Wildcard rows (``is_wildcard=TRUE``, stored without the ``*.`` prefix)
  match any subdomain of the stored suffix but **not** the bare suffix.

Empty allowlist semantics (``signup_allowlist_is_empty``) is the hot path
during signup: when no rows exist, every signup auto-approves and we want
to avoid the round-trip on each request. This module wraps the call in a
small in-process TTL cache. Mutating endpoints (admin add/remove) call
``invalidate_allowlist_cache`` to ensure the next signup observes the
change.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import TYPE_CHECKING

from serving.config.distribution import DistributionConfigError, get_active_distribution_config
from serving.config.runtime_settings import RuntimeSettings, get_runtime_settings_instance
from serving.config.settings import get_settings, get_signup_notify_emails
from serving.utils.email import is_email_enabled, send_new_registration_admin_email
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from fastapi import BackgroundTasks

    from serving.storage.base import OperationalStore

# In-process cache for ``signup_allowlist_is_empty`` so the hot signup path
# avoids a DB round-trip when the feature is unused. ~30s TTL keeps
# stale-window short while still cushioning bursty signup traffic.
_ALLOWLIST_EMPTY_TTL_SECONDS: float = 30.0
_ALLOWLIST_EMPTY_MAX_READS = 3
_ALLOWLIST_EMPTY_GENERATION = 0
_ALLOWLIST_EMPTY_CACHE: dict[str, tuple[float, bool]] = {}
_ALLOWLIST_EMPTY_LOCK = asyncio.Lock()
_SIGNUP_POLICY_TIMEOUT_SECONDS = 1.0
_SIGNUP_POLICY_MAX_READS = 3
_SIGNUP_POLICY_GENERATION = 0
# A failed or timed-out policy read is remembered this long. Coalescing alone
# would only serialize the waits: during a database incident each queued
# ``/site-config`` request would pay its own timeout in turn. Keep the window
# short so a recovered store reopens signup without operator action.
_SIGNUP_POLICY_FAILURE_TTL_SECONDS: float = 5.0
_SIGNUP_POLICY_FAILURE_CACHE: dict[str, float] = {}
_SIGNUP_POLICY_LOCK: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None
logger = get_logger(__name__)


def distribution_allows_public_signup() -> bool:
    """Check the site configuration's restriction before the operational toggle.

    Invalid distribution selections raise ``DistributionConfigError`` so
    callers can distinguish invalid configuration from an explicit closure.
    """
    distribution = get_active_distribution_config()
    return distribution is None or distribution.features.public_signup is not False


async def is_public_signup_enabled() -> bool:
    """Resolve signup availability for both registration and public site config.

    An explicit ``public_signup: false`` in the site configuration is a hard
    restriction; runtime or environment settings cannot reopen registration.
    No site configuration, and true/null feature values, preserve the existing
    runtime-over-environment signup policy.
    """
    try:
        if not distribution_allows_public_signup():
            return False
    except DistributionConfigError:
        # Every registration attempt arrives here. The distribution module has
        # already logged it, once per configuration change, saying signup is closed.
        return False

    try:
        runtime_settings = get_runtime_settings_instance()
    except RuntimeError:
        # Database-free deployments do not initialize the runtime store.
        return get_settings().signup_enabled
    return await _runtime_signup_enabled(runtime_settings)


def research_consent_required() -> bool:
    """Whether the deployment asks for consent to research use: ``signup_research_consent``.

    It decides which terms ``/site-config`` tells the console to show, and the
    same value decides what the gateway holds clients to
    (:mod:`serving.auth.research_consent`): whether sign-up requires research
    consent, and which accounts the console asks at sign-in. ``/site-config``
    is rendered on every console page, so this never reads the store: it takes
    the runtime cache, which :meth:`RuntimeSettings.refresh` reloads for every
    setting with one query, and the environment's value until the first load.
    A deployment that sets ``SIGNUP_RESEARCH_CONSENT`` therefore gets its
    research terms from the first request.
    """
    fallback = get_settings().signup_research_consent
    try:
        runtime_settings = get_runtime_settings_instance()
    except RuntimeError:
        # Database-free deployments do not initialize the runtime store.
        return fallback
    cached, value = runtime_settings.get_cached("signup_research_consent")
    return bool(value) if cached else fallback


def _signup_policy_lock() -> asyncio.Lock:
    """Return a lock owned by the running loop, replacing one from a dead loop.

    A module-level lock would raise once a second event loop contends it,
    which is what a test suite does between cases.
    """
    global _SIGNUP_POLICY_LOCK
    loop = asyncio.get_running_loop()
    if _SIGNUP_POLICY_LOCK is None or _SIGNUP_POLICY_LOCK[0] is not loop:
        _SIGNUP_POLICY_LOCK = (loop, asyncio.Lock())
    return _SIGNUP_POLICY_LOCK[1]


def _policy_read_failed_recently() -> bool:
    """True while a recent failed read still stands in for the store."""
    failed_at = _SIGNUP_POLICY_FAILURE_CACHE.get("v")
    if failed_at is None:
        return False
    return (time.monotonic() - failed_at) < _SIGNUP_POLICY_FAILURE_TTL_SECONDS


def invalidate_signup_policy_cache() -> None:
    """Invalidate policy reads and drop the fail-closed window.

    Called after an administrator writes ``signup_enabled``: that write
    proves the store answers, so a remembered failure is already stale. A
    generation change also prevents a read started before the write from
    publishing its stale result afterward.
    """
    global _SIGNUP_POLICY_GENERATION
    _SIGNUP_POLICY_GENERATION += 1
    _SIGNUP_POLICY_FAILURE_CACHE.clear()


async def _runtime_signup_enabled(runtime_settings: RuntimeSettings) -> bool:
    """Resolve ``signup_enabled``, reading the store at most once per window.

    ``/site-config`` is unauthenticated and rendered on every console page,
    so an expired TTL must not turn one read into one read per in-flight
    request, and a store that is down or hung must not charge every request
    the full timeout.
    """
    if _policy_read_failed_recently():
        return False
    cached, value = runtime_settings.get_cached("signup_enabled")
    if cached:
        return bool(value)

    async with _signup_policy_lock():
        # Whoever held the lock has since filled the cache or recorded a
        # failure; either way this caller must not repeat the read.
        if _policy_read_failed_recently():
            return False
        cached, value = runtime_settings.get_cached("signup_enabled")
        if cached:
            return bool(value)
        for _ in range(_SIGNUP_POLICY_MAX_READS):
            generation = _SIGNUP_POLICY_GENERATION
            try:
                # Stay within the console's three-second configuration deadline
                # even when the database accepts a connection but never answers
                # the query.
                value = await asyncio.wait_for(
                    runtime_settings.get_bool("signup_enabled"),
                    timeout=_SIGNUP_POLICY_TIMEOUT_SECONDS,
                )
            except Exception:
                if generation != _SIGNUP_POLICY_GENERATION:
                    runtime_settings.invalidate_key("signup_enabled")
                    continue
                # An unknown runtime override may be false even if the environment
                # is true. Close registration, preserve the rest of /site-config,
                # and do not leak raw driver exceptions or connection details into
                # logs.
                _SIGNUP_POLICY_FAILURE_CACHE["v"] = time.monotonic()
                logger.warning(
                    "Runtime signup policy could not be read; public signup is disabled."
                )
                return False
            if generation == _SIGNUP_POLICY_GENERATION:
                return value
            # An administrator completed a write while this read was pending.
            # RuntimeSettings may have cached the pre-write value after its
            # cache was cleared, so discard it before retrying.
            runtime_settings.invalidate_key("signup_enabled")

        # Bound lock occupancy during rapid administrator updates. Do not leave
        # a value from an invalidated read in RuntimeSettings' longer-lived cache.
        runtime_settings.invalidate_key("signup_enabled")
        return False


def invalidate_allowlist_cache() -> None:
    """Drop the cached emptiness flag.

    Called by admin endpoints after a successful add/remove so the next
    signup observes the new state immediately in this process. In-flight
    reads must retry rather than publish a snapshot taken before the edit.
    Other worker processes still rely on the TTL to refresh their caches.
    """
    global _ALLOWLIST_EMPTY_GENERATION
    _ALLOWLIST_EMPTY_GENERATION += 1
    _ALLOWLIST_EMPTY_CACHE.clear()


async def allowlist_is_empty(op_store: OperationalStore) -> bool:
    """Return True when no rows exist in ``signup_allowed_domains``.

    Cached in-process for ``_ALLOWLIST_EMPTY_TTL_SECONDS`` to keep the
    signup hot path off the DB when the allowlist is unused. After repeated
    concurrent edits, return an uncached False so the caller checks the
    email's current domain eligibility instead of assuming auto-approval.
    """
    now = time.monotonic()
    cached = _ALLOWLIST_EMPTY_CACHE.get("v")
    if cached is not None and (now - cached[0]) < _ALLOWLIST_EMPTY_TTL_SECONDS:
        return cached[1]

    async with _ALLOWLIST_EMPTY_LOCK:
        # Re-check after acquiring the lock to coalesce concurrent callers.
        now = time.monotonic()
        cached = _ALLOWLIST_EMPTY_CACHE.get("v")
        if cached is not None and (now - cached[0]) < _ALLOWLIST_EMPTY_TTL_SECONDS:
            return cached[1]
        for _ in range(_ALLOWLIST_EMPTY_MAX_READS):
            generation = _ALLOWLIST_EMPTY_GENERATION
            is_empty = await op_store.signup_allowlist_is_empty()
            if generation != _ALLOWLIST_EMPTY_GENERATION:
                # An admin mutation completed while the DB read was pending.
                # Neither the caller nor the cache may use that old snapshot.
                continue
            _ALLOWLIST_EMPTY_CACHE["v"] = (time.monotonic(), is_empty)
            return is_empty
        # Bound lock occupancy during bulk edits. An invalidated True is not
        # evidence that the list is empty, even if we avoid caching it.
        return False


async def is_domain_allowed(email: str, op_store: OperationalStore) -> bool:
    """True if *email*'s domain is on the allowlist (exact or wildcard).

    Wildcard rows match any subdomain of the stored suffix but not the
    bare suffix. Empty input or malformed email returns False.
    """
    return await op_store.is_signup_domain_allowed(email)


async def notify_admins_of_signup(
    background_tasks: BackgroundTasks,
    *,
    user_email: str,
    user_name: str | None,
    user_id: str,
    use_case: str | None,
) -> None:
    """Mail the configured recipients that a new account waits for approval.

    They are ``SIGNUP_NOTIFY_EMAILS`` when set, otherwise ``ADMIN_EMAILS``, so
    they may be a subset of the administrators or a shared inbox. The
    ``signup_admin_notify_enabled`` setting turns the mail off.
    """
    enabled = get_settings().signup_admin_notify_enabled
    with contextlib.suppress(RuntimeError, KeyError):
        enabled = await get_runtime_settings_instance().get_bool("signup_admin_notify_enabled")
    if not enabled or not is_email_enabled():
        return
    for notify_email in get_signup_notify_emails():
        background_tasks.add_task(
            send_new_registration_admin_email,
            to_email=notify_email,
            user_email=user_email,
            user_name=user_name,
            user_id=user_id,
            use_case=use_case,
        )
