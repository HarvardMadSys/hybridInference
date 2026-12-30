"""Runtime settings with an in-memory cache and database-backed overrides.

Provides a registry of feature flags / operational knobs that can be toggled
at runtime through the admin API without restarting the server.  Each setting
has a type, a default value, and a human-readable description.

Values are resolved in this order:
1. In-memory cache, reloaded for every setting by :meth:`RuntimeSettings.refresh`
   (one query, every :data:`REFRESH_INTERVAL_SECONDS`)
2. ``site_settings`` table via the OperationalStore
3. ``Settings`` (Pydantic env-var settings) attribute as fallback
4. Registry default

On boot, :func:`import_environment_values` copies a setting's environment
variable (the upper-cased key, or any capitalization for a setting ``Settings``
also reads) into ``site_settings`` when it has no row yet, so the variable can
then be deleted from ``.env``.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import os
import time
from typing import Any

from fastapi import Request  # noqa: TC002 — required at runtime for FastAPI Depends
from pydantic import FiniteFloat, TypeAdapter, ValidationError

from serving.utils.logging import get_logger

logger = get_logger(__name__)

#: How often every process reloads the runtime settings, so a write made by one
#: worker reaches the others.
REFRESH_INTERVAL_SECONDS = 10.0

#: How long the last value read stands in after a read of the store fails,
#: before the store is asked again.
FAILED_READ_RETRY_SECONDS = 5.0

#: An entry marked ``"security_relevant": True`` decides who may sign in,
#: register or use the Playground, whether inference needs a key, what is logged
#: of a request, or how much each account may spend and run at once. A stolen
#: console session or ``ADMIN_TOKEN`` must not change one on its own:
#: ``PATCH /admin/settings`` asks the signed-in administrator to confirm it first
#: (:func:`serving.servers.routers.admin.reauthentication.confirm_administrator`).
#: The rest -- analytics sections, routing behaviour -- change as they always
#: have.
#:
#: An entry marked ``"fail_closed": True`` lets someone in, or is copied onto API
#: keys: once its cached value has expired, a read the store does not answer
#: raises. Any other setting then keeps its last value.
RUNTIME_SETTINGS_REGISTRY: dict[str, dict[str, Any]] = {
    "analytics_token_usage_enabled": {
        "type": "bool",
        "default": True,
        "description": "Show Token Usage on Admin Analytics for all administrators.",
    },
    "analytics_users_and_requests_enabled": {
        "type": "bool",
        "default": True,
        "description": "Show Users and Requests on Admin Analytics for all administrators.",
    },
    "analytics_performance_metrics_enabled": {
        "type": "bool",
        "default": True,
        "description": "Show Performance Metrics on Admin Analytics for all administrators.",
    },
    "analytics_growth_rate_enabled": {
        "type": "bool",
        "default": False,
        "description": "Show the Growth Rate card on Admin Analytics for all administrators.",
    },
    "user_auth_enabled": {
        "type": "bool",
        "security_relevant": True,
        "default": True,
        "description": "Require user API keys for inference requests (does not disable account login)",
    },
    # Read through ``get_choice``. The Playground's MCP proxy does not read it:
    # that stays with the internal role (servers/routers/playground_mcp.py).
    "playground_min_role": {
        "type": "str",
        "security_relevant": True,
        "fail_closed": True,
        "default": "internal",
        "choices": ("free", "pro", "internal"),
        "description": (
            "Lowest role that may use the Playground (Chat in the console). With free, "
            "every active account may: with the models it may already call, within its "
            "own quota and concurrency limit. MCP tools stay with internal users."
        ),
    },
    "signup_enabled": {
        "type": "bool",
        "security_relevant": True,
        "default": True,
        "description": "Allow new user signups",
    },
    "signup_require_email_verification": {
        "type": "bool",
        "security_relevant": True,
        "default": True,
        "description": "Require email verification for new signups",
    },
    "signup_admin_notify_enabled": {
        "type": "bool",
        "security_relevant": True,
        "default": True,
        "description": (
            "Email the configured recipients (SIGNUP_NOTIFY_EMAILS, else "
            "ADMIN_EMAILS) when a new user registers and needs approval. "
            "Disable to stop sending new-user approval notification emails."
        ),
    },
    "signup_research_consent": {
        "type": "bool",
        "security_relevant": True,
        "default": False,
        "description": (
            "Require the consent policy registered by a deployment extension. "
            "Without a policy, enabling this blocks new registrations. Turning it "
            "off stops collection and preserves previous consent timestamps."
        ),
    },
    "log_full_payload": {
        "type": "bool",
        "security_relevant": True,
        "default": False,
        "description": "Log full request payloads at DEBUG level",
    },
    "log_rejected_requests": {
        "type": "bool",
        "security_relevant": True,
        "default": False,
        "description": (
            "Persist rejected inference requests (rate-limit, quota, auth, "
            "model-not-found) to api_logs with metadata.rejection=true."
        ),
    },
    "log_synthetic_probes": {
        "type": "bool",
        "default": False,
        "description": (
            "Persist synthetic probe requests (X-Probe: synthetic, honoured "
            "only from authenticated internal/admin keys) to api_logs so they "
            "— and their real usage/cost — appear in the requests dashboard, "
            "which is useful for tracking monitoring cost. They stay excluded "
            "from the request metrics; quota/cost increments always apply."
        ),
    },
    "force_chat_completions_streaming": {
        "type": "bool",
        "default": False,
        "description": (
            "Send non-streaming chat completions upstream as streaming requests, "
            "then buffer and return a normal non-streaming response to clients."
        ),
    },
    "reasoning_small_call_reroute_enabled": {
        "type": "bool",
        "default": False,
        "description": (
            "Reroute tiny-max_tokens Anthropic Messages calls aimed at a reasoning "
            "model to a fast non-reasoning model (qwen3.6-35b) with a larger output "
            "budget. These calls (e.g. agent title/summary helpers) otherwise burn "
            "the whole budget on hidden reasoning and return empty content. "
            "Tool-permission/safety-check calls are never rerouted regardless of "
            "this setting. Off by default."
        ),
    },
    "auto_mode_enabled": {
        "type": "bool",
        "default": False,
        "description": (
            "Serve the auto models (auto, auto-<tier>) defined in the auto: section "
            "of the model catalog: each request is sent to a model the tier chooses for it. "
            "With this off, or with no auto: section, the auto models do not exist "
            "and requests naming them get 404. Requests naming a model are never "
            "affected. Off by default."
        ),
    },
    "user_concurrency_free": {
        "type": "int",
        "security_relevant": True,
        "default": 3,
        "min": 1,
        "description": "Per-user concurrency cap for free-tier users",
    },
    "user_concurrency_pro": {
        "type": "int",
        "security_relevant": True,
        "default": 3,
        "min": 1,
        "description": "Per-user concurrency cap for pro-tier users",
    },
    "user_concurrency_internal": {
        "type": "int",
        "security_relevant": True,
        "default": 10,
        "min": 1,
        "description": "Per-user concurrency cap for internal users",
    },
    "user_concurrency_admin": {
        "type": "int",
        "security_relevant": True,
        "default": 0,
        "min": 0,
        "description": "Per-user concurrency cap for admin users (0 = unlimited)",
    },
    "user_daily_quota_free": {
        "type": "float",
        "security_relevant": True,
        "fail_closed": True,
        "default": 100.00,
        "min": 0.0,
        "description": (
            "Default daily USD spend quota seeded onto a free-tier user's active API key at signup."
        ),
    },
    "user_daily_quota_pro": {
        "type": "float",
        "security_relevant": True,
        "fail_closed": True,
        "default": 100.00,
        "min": 0.0,
        "description": (
            "Default daily USD spend quota seeded onto a pro-tier user's active API key at signup."
        ),
    },
    "user_daily_quota_internal": {
        "type": "float",
        "security_relevant": True,
        "fail_closed": True,
        "default": 1000.00,
        "min": 0.0,
        "description": (
            "Default daily USD spend quota seeded onto an internal user's active API key at signup."
        ),
    },
    "user_daily_quota_admin": {
        "type": "float",
        "security_relevant": True,
        "fail_closed": True,
        "default": 1000.00,
        "min": 0.0,
        "description": (
            "Default daily USD spend quota seeded onto an admin user's active API key at signup."
        ),
    },
    "routewise_budget_alpha": {
        "type": "float",
        "default": 0.75,
        "min": 0.0,
        "max": 1.0,
        "description": (
            "RouteWise LP cost budget interpolation: 0 favors cheapest feasible routes, "
            "1 allows the full effective-cost range."
        ),
    },
    "routewise_latency_slo_sec": {
        "type": "float",
        "default": 3.0,
        "min": 0.1,
        "description": "Target TTFT SLO in seconds for RouteWise hedging checkpoints",
    },
    "routewise_probe_enabled": {
        "type": "bool",
        "default": False,
        "description": "Enable RouteWise background active latency probes",
    },
    "routewise_probe_interval_sec": {
        "type": "float",
        "default": 300.0,
        "min": 10.0,
        "description": "Seconds between RouteWise background probe cycles",
    },
    # Experiments (serving.config.experiments). Edited through the Experiments
    # API, which asks the administrator to confirm turning the switch on, and
    # kept off the general Settings page.
    "experiments_enabled": {
        "type": "bool",
        "default": False,
        "description": (
            "Run the sampled requests of running experiments again in shadow. "
            "Off stops every shadow within seconds; the experiments and their results "
            "are kept."
        ),
    },
    "experiments_max_in_flight": {
        "type": "int",
        "default": 8,
        "min": 1,
        "max": 256,
        "description": "Shadows one process runs at once, across every experiment",
    },
    "experiments_retention_days": {
        "type": "int",
        "default": 30,
        "min": 1,
        "max": 365,
        "description": "Days an experiment result is kept",
    },
}


def runtime_setting_security_relevant(key: str) -> bool:
    """Whether changing the runtime setting *key* needs the administrator's confirmation."""
    entry = RUNTIME_SETTINGS_REGISTRY.get(key)
    return bool(entry and entry.get("security_relevant"))


_SENTINEL = object()


_PARSERS: dict[str, TypeAdapter[Any]] = {
    "bool": TypeAdapter(bool),
    "int": TypeAdapter(int),
    "float": TypeAdapter(FiniteFloat),
}

_TYPES: dict[str, tuple[Any, str]] = {
    "bool": (bool, "a boolean"),
    "int": (int, "an integer"),
    "float": ((int, float), "a numeric"),
    "str": (str, "a string"),
}


def decode_setting(raw: str, value_type: str) -> Any:
    """Read a setting's text: a ``site_settings`` row, a backup's or the environment's.

    Parsed as ``Settings`` parses the variable, but NaN and infinity do not read.
    ``ValueError`` when it is not a *value_type*.
    """
    parser = _PARSERS.get(value_type)
    return raw if parser is None else parser.validate_python(raw.strip())


def check_setting(key: str, value: Any) -> None:
    """Raise ``ValueError`` unless *value* has setting *key*'s type and is within its bounds."""
    entry = RUNTIME_SETTINGS_REGISTRY[key]
    allowed, words = _TYPES[entry["type"]]
    # ``bool`` is a subclass of ``int``: a JSON ``true`` would be stored as
    # ``"True"``, which then fails to read back as a number.
    if not isinstance(value, allowed) or (isinstance(value, bool) and allowed is not bool):
        raise ValueError(f"Setting '{key}' expects {words} value")
    choices = entry.get("choices")
    if choices is not None and value not in choices:
        raise ValueError(f"Setting '{key}' expects one of: {', '.join(choices)}")
    if entry["type"] not in ("int", "float"):
        return
    try:
        finite = math.isfinite(value)
    except OverflowError:  # an integer no float holds
        finite = False
    # Before the bounds: NaN compares false to both of them.
    if not finite:
        raise ValueError(f"Setting '{key}' expects a finite numeric value")
    low, high = entry.get("min"), entry.get("max")
    if low is not None and value < low:
        raise ValueError(f"Setting '{key}' value {value} is below min ({low})")
    if high is not None and value > high:
        raise ValueError(f"Setting '{key}' value {value} is above max ({high})")


def read_setting(key: str, raw: str) -> Any:
    """Decode *raw* as setting *key* and check it. ``ValueError`` names the setting."""
    try:
        value = decode_setting(raw, RUNTIME_SETTINGS_REGISTRY[key]["type"])
    except ValidationError:
        value = None  # Of no setting's type, so refused below in the words a save uses.
    check_setting(key, value)
    return value


class RuntimeSettings:
    """Cached reader for runtime settings backed by the operational store."""

    def __init__(self, store: Any, ttl: float = 30.0) -> None:
        self._store = store
        self._ttl = ttl
        self._cache: dict[str, tuple[float, Any]] = {}
        # Bumped whenever this process writes or drops a cached value, so a
        # read or refresh whose query was already in flight cannot put back the
        # value an administrator just replaced.
        self._versions: dict[str, int] = {}
        self._refresh_task: asyncio.Task[None] | None = None
        #: ``time.monotonic()`` of the last successful :meth:`refresh` (or
        #: :meth:`start_refresh` before the first loop tick).
        self._last_refresh_at: float | None = None

    def _coerce(self, raw: str | None, value_type: str) -> Any:
        if raw is None:
            return None
        try:
            return decode_setting(raw, value_type)
        except ValidationError:
            if value_type == "bool":  # A word no write accepts reads false.
                return False
            raise

    async def _read_from_db(self, key: str) -> Any:
        entry = RUNTIME_SETTINGS_REGISTRY.get(key)
        if entry is None:
            raise KeyError(f"Unknown runtime setting: {key}")
        row = await self._store.get_setting(key)
        if row is not None:
            return self._coerce(row.get("value"), row.get("value_type", entry["type"]))
        return None

    async def stored_value(self, key: str) -> Any:
        """What *key* holds now, uncached: its row (as text if unreadable), else the fallback."""
        return self._row_value(key, await self._store.get_setting(key))

    def _row_value(self, key: str, row: dict[str, Any] | None) -> Any:
        """What *row* holds for *key*: its text if unreadable, the fallback without one."""
        entry = RUNTIME_SETTINGS_REGISTRY[key]
        if row is None or row.get("value") is None:
            return self._fallback(key, entry)
        try:
            return self._coerce(row["value"], entry["type"])
        except ValueError:
            return row["value"]

    async def get_bool(self, key: str) -> bool:
        """Return the setting value as a bool."""
        val = await self._get(key)
        return bool(val)

    async def get_int(self, key: str) -> int:
        """Return the setting value as an int."""
        val = await self._get(key)
        return int(val) if val is not None else 0

    async def get_float(self, key: str) -> float:
        """Return the setting value as a float."""
        val = await self._get(key)
        return float(val) if val is not None else 0.0

    async def get_choice(self, key: str) -> str:
        """Return the setting value, or its default when the stored one is no choice of it."""
        entry = RUNTIME_SETTINGS_REGISTRY[key]
        try:
            val = await self._get(key)
        except ValueError:  # A row stored under another type, which only a hand edit makes.
            return entry["default"]
        return val if val in entry["choices"] else entry["default"]

    async def _get(self, key: str) -> Any:
        entry = RUNTIME_SETTINGS_REGISTRY.get(key)
        if entry is None:
            raise KeyError(f"Unknown runtime setting: {key}")

        now = time.monotonic()
        cached = self._cache.get(key)
        if cached is not None and (now - cached[0]) < self._ttl:
            return cached[1]

        version = self._versions.get(key)
        try:
            value = await self._read_from_db(key)
        except ValueError:  # The store answered, with a row that does not parse.
            raise
        except Exception:
            # Looked up again: the value may have been replaced or dropped meanwhile.
            cached = self._cache.get(key)
            if cached is None or entry.get("fail_closed"):
                raise
            retry_in = min(FAILED_READ_RETRY_SECONDS, self._ttl)
            self._cache[key] = (time.monotonic() - self._ttl + retry_in, cached[1])
            return cached[1]
        if value is None:
            value = self._fallback(key, entry)
        if self._versions.get(key) != version:
            # Written while the query ran; that write is newer. A dropped
            # value leaves nothing newer to serve, and this one uncached.
            found, written = self.get_cached(key)
            return written if found else value
        self._cache[key] = (now, value)
        return value

    @staticmethod
    def _fallback(key: str, entry: dict[str, Any]) -> Any:
        """Return the value a setting without a ``site_settings`` row resolves to."""
        from serving.config.settings import get_settings

        attr_val = getattr(get_settings(), key, _SENTINEL)
        return attr_val if attr_val is not _SENTINEL else entry["default"]

    def seconds_since_refresh(self) -> float | None:
        """Seconds since the last successful :meth:`refresh`, or ``None`` if refresh has not run."""
        if self._last_refresh_at is None:
            return None
        return time.monotonic() - self._last_refresh_at

    async def refresh(self) -> None:
        """Reload every registered setting with one query.

        A row that does not parse keeps the setting's previous cached value, and
        is logged rather than raised so it cannot stall the other settings.
        """
        read_started = time.monotonic()
        versions = dict(self._versions)
        rows = await self._store.list_settings()
        by_key = {row.get("key"): row for row in rows}
        now = time.monotonic()
        for key, entry in RUNTIME_SETTINGS_REGISTRY.items():
            if self._versions.get(key) != versions.get(key):
                continue  # Written while the query ran; that write is newer.
            row = by_key.get(key)
            if row is None:
                self._cache[key] = (now, self._fallback(key, entry))
                continue
            try:
                value = self._coerce(row.get("value"), row.get("value_type") or entry["type"])
            except (TypeError, ValueError):
                logger.warning(
                    f"Runtime setting {key!r} has an unreadable stored value; ignoring it"
                )
                continue
            self._cache[key] = (now, value)
        self._last_refresh_at = read_started

    async def _refresh_loop(self, interval_seconds: float) -> None:
        while True:
            await asyncio.sleep(interval_seconds)
            try:
                await self.refresh()
            except Exception:
                logger.warning("Runtime settings refresh failed", exc_info=True)

    def start_refresh(self, interval_seconds: float = REFRESH_INTERVAL_SECONDS) -> None:
        """Reload every setting every *interval_seconds* until :meth:`stop_refresh`."""
        if self._refresh_task is not None and not self._refresh_task.done():
            return
        if self._last_refresh_at is None:
            self._last_refresh_at = time.monotonic()
        self._refresh_task = asyncio.create_task(self._refresh_loop(interval_seconds))

    async def stop_refresh(self) -> None:
        """Stop the loop started by :meth:`start_refresh`."""
        task, self._refresh_task = self._refresh_task, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    def get_cached(self, key: str) -> tuple[bool, Any]:
        """Return ``(found, value)`` for the last value loaded for *key*.

        Synchronous; does **not** touch the database. Use only on hot
        synchronous paths where awaiting :meth:`get_bool` (or peers) is
        impossible. The value does not expire: :meth:`refresh` replaces it,
        and an expiry with nothing to re-populate the cache would silently
        hand callers their environment fallback instead of the stored value.
        Returns ``(False, None)`` only before the first load (or after
        :meth:`invalidate_key`), when the caller should fall back to its
        environment-variable / default behaviour.
        """
        cached = self._cache.get(key)
        if cached is None:
            return False, None
        return True, cached[1]

    def set_cached(self, key: str, value: Any) -> None:
        """Record a value this process just stored, so readers see it at once."""
        self._versions[key] = self._versions.get(key, 0) + 1
        self._cache[key] = (time.monotonic(), value)

    def invalidate_cache(self) -> None:
        """Clear all cached setting values."""
        for key in self._cache:
            self._versions[key] = self._versions.get(key, 0) + 1
        self._cache.clear()

    def invalidate_key(self, key: str) -> None:
        """Remove a single key from the cache."""
        self._versions[key] = self._versions.get(key, 0) + 1
        self._cache.pop(key, None)

    async def list_all(self) -> list[dict[str, Any]]:
        """Return metadata for every registered setting."""
        rows = {row.get("key"): row for row in await self._store.list_settings()}
        results: list[dict[str, Any]] = []
        for key, entry in RUNTIME_SETTINGS_REGISTRY.items():
            results.append(
                {
                    "key": key,
                    "value": self._row_value(key, rows.get(key)),
                    "value_type": entry["type"],
                    "default_value": entry["default"],
                    "description": entry["description"],
                    "min": entry.get("min"),
                    "max": entry.get("max"),
                    "choices": entry.get("choices"),
                    "security_relevant": bool(entry.get("security_relevant")),
                }
            )
        return results


# Written only where the key has no row: several workers boot at once, and an
# administrator's value must never be replaced by an environment one.
_IMPORT_SQL = """
INSERT INTO site_settings (key, value, value_type, updated_at, updated_by)
SELECT key, value, value_type, NOW(), 'env-import'
FROM unnest($1::text[], $2::text[], $3::text[]) AS imported(key, value, value_type)
ON CONFLICT (key) DO NOTHING
RETURNING key
"""


def _environment_raw(key: str) -> str:
    """Return the environment value a setting is read from, or ``""``.

    The upper-cased name, as for every runtime setting. A setting ``Settings``
    also defines is read by ``Settings`` with any capitalization — a lower-case
    ``signup_enabled=false`` line has always turned signup off — so for those
    another spelling counts too, the exact upper-case name winning, as
    ``app_config`` reads ``Settings``-backed variables.
    """
    from serving.config.settings import Settings

    name = key.upper()
    raw = os.environ.get(name)
    if raw is not None:
        return raw
    if key in Settings.model_fields:
        for candidate, value in os.environ.items():
            if candidate.upper() == name:
                return value
    return ""


def _environment_value(key: str, entry: dict[str, Any]) -> str | None:
    """Return a setting's environment value in the form ``site_settings`` stores.

    Parsed the way ``Settings`` parses the same variable, then written the way
    the admin API writes it (``str(value)``), so ``USER_AUTH_ENABLED=on`` is
    stored as ``True`` rather than a word the cache would read as false. The
    variable is found as ``Settings`` finds it (:func:`_environment_raw`), so
    what is imported is what was in force.
    """
    raw = _environment_raw(key)
    if not raw.strip():
        return None
    try:
        return str(read_setting(key, raw))
    except ValueError as exc:
        logger.warning(f"Not importing {key.upper()}: {exc}")
        return None


async def import_environment_values(pool: Any) -> list[str]:
    """Copy runtime-setting environment variables into ``site_settings``.

    A setting is imported when its environment variable has a non-empty value
    and ``site_settings`` has no row for it. The variable is the upper-cased
    name; for a setting ``Settings`` also reads, any capitalization, as
    ``Settings`` matches it. Rows are marked ``updated_by='env-import'``.

    Returns:
        The keys this call imported.
    """
    keys: list[str] = []
    values: list[str] = []
    types: list[str] = []
    for key, entry in RUNTIME_SETTINGS_REGISTRY.items():
        value = _environment_value(key, entry)
        if value is not None:
            keys.append(key)
            values.append(value)
            types.append(entry["type"])
    if not keys:
        return []
    async with pool.acquire() as conn:
        records = await conn.fetch(_IMPORT_SQL, keys, values, types)
    imported = [record["key"] for record in records]
    if imported:
        logger.info(
            f"Imported {len(imported)} runtime setting(s) from the environment: "
            f"{', '.join(sorted(imported))}"
        )
    return imported


_runtime_settings: RuntimeSettings | None = None


def init_runtime_settings(store: Any) -> RuntimeSettings:
    """Create and register the global RuntimeSettings singleton."""
    global _runtime_settings
    _runtime_settings = RuntimeSettings(store)
    return _runtime_settings


def get_runtime_settings_instance() -> RuntimeSettings:
    """Return the global RuntimeSettings singleton or raise if not initialized."""
    if _runtime_settings is None:
        raise RuntimeError("RuntimeSettings not initialized")
    return _runtime_settings


async def get_runtime_settings(request: Request) -> RuntimeSettings | None:
    """Return the RuntimeSettings from app state (FastAPI dependency).

    May be ``None`` early in startup before bootstrap initializes services.
    Callers that require a non-``None`` instance should raise an HTTP 503
    when they receive ``None``.
    """
    services = getattr(request.app.state, "services", None)
    if services is None:
        return None
    return getattr(services, "runtime_settings", None)
