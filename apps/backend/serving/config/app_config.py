"""Database-backed application configuration.

Settings are resolved **database row → environment → built-in default**, and a
row wins even when its value is empty. A stored row is never overridden by an
environment value, not even through a rule between settings: an environment
value that breaks one with a stored value counts as unset (:func:`_in_force`).
The registry of settings lives in :mod:`serving.config.app_config_registry`,
the table in :mod:`serving.config.app_config_store`.

How values reach the code that reads them:

- :func:`config_value` is the one synchronous resolver, for everything read
  outside ``Settings``.
- Entries backed by a ``Settings`` field are overlaid **in place** on the
  ``get_settings()`` object, which several modules hold a reference to: a
  candidate ``Settings`` is built with the database values as init kwargs, so
  every validator and derived field recomputes, and its values are copied onto
  the live object. A value that fails validation is skipped and reported as
  invalid rather than stopping the gateway.
- Modules that keep a setting in a module-level constant register with
  :func:`on_change` and recompute it after every change.

A setting marked ``restart_required`` is captured at startup, so the process
keeps serving the value it booted with — from :func:`config_value` and the
overlay alike — and :func:`get_config_health` lists it as pending a restart
until then. Every other setting applies as soon as it is stored: at once in the
process that served the write, and within :data:`REFRESH_INTERVAL_SECONDS` in
every other one.

A key a live configuration group owns
(:data:`~serving.config.app_config_registry.MANAGED_GROUPS`) is applied by
:mod:`serving.config.live` instead, once its group's contract is active: the
group validates and prepares the whole group and then publishes it at once.
For such a key :func:`configured_value` is the saved target and
:func:`config_value` the value the group published; ``Settings`` mirrors the
published value only after the publication, and the group's own readers never
read ``Settings``. :func:`refresh` is the one reader of the table: every read is
one snapshot of the rows with their source version
(:mod:`serving.config.revisions`), handed to the groups as well as applied here.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import os
import secrets
import sys
import time
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, TypeVar

import asyncpg
from pydantic import ValidationError

from serving.config import app_config_registry as registry, live, revisions
from serving.config.app_config_store import RESET_SOURCE, AppConfigStore, ConfigRow, connect
from serving.config.settings import (
    CONNECTION_FIELDS,
    DatabaseSettings,
    Settings,
    get_settings,
    invalid_environment,
    invalid_fields,
    rules_deferred,
)
from serving.utils import logging as logging_utils

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence

    from routing.config import RoutingConfig
    from serving.config.app_config_registry import ConfigEntry, DiscoveredReference

logger = logging_utils.get_logger(__name__)

_T = TypeVar("_T")

#: How often every process re-reads ``app_config``, so workers converge after an
#: administrator's write.
REFRESH_INTERVAL_SECONDS = 10.0

#: Length of a generated secret, in bytes of randomness.
_GENERATED_SECRET_BYTES = 48

#: Attempts for a write that the database aborted as a deadlock or a
#: serialization failure; the whole transaction is retried.
_WRITE_ATTEMPTS = 3


@dataclass(frozen=True)
class ConfigHealth:
    """Configuration problems an administrator needs to act on."""

    missing: tuple[str, ...] = ()
    pending_restart: tuple[str, ...] = ()

    @property
    def incomplete(self) -> bool:
        """Return whether a required setting has no value."""
        return bool(self.missing)


class ConfigBootstrapError(RuntimeError):
    """The stored configuration cannot be made safe to start on."""


class ConfigUpdateError(Exception):
    """An administrator's change was refused.

    Attributes:
        status_code: The HTTP status the admin API answers with.
        detail: Operator-facing reason; never contains a secret's value.
        current_version: For a version conflict (409), the version now
            stored, so the caller can reload; ``None`` otherwise.
    """

    def __init__(
        self,
        status_code: int,
        detail: str,
        *,
        current_version: revisions.SourceVersion | None = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.current_version = current_version


@dataclass(frozen=True)
class ConfigChange:
    """One stored change, described for the admin audit log."""

    key: str
    secret: bool
    old_value: Any = None
    new_value: Any = None
    #: The change made the setting secret.
    marked_secret: bool = False
    #: Only the secret flag changed; the value did not.
    flag_only: bool = False
    #: The source version the write committed; not part of the audit record.
    version: revisions.SourceVersion | None = None

    def audit_details(self) -> dict[str, Any]:
        """Return the audit record; a secret's values are never part of it."""
        if self.flag_only:
            return {"key": self.key, "marked_secret": True}
        if self.secret:
            details: dict[str, Any] = {"key": self.key, "changed": True}
            if self.marked_secret:
                details["marked_secret"] = True
            return details
        return {"key": self.key, "old_value": self.old_value, "new_value": self.new_value}


@dataclass
class _State:
    """Everything loaded, replaced wholesale by :func:`reset_state`."""

    #: ``app_config`` as last read: the rows that store a value.
    rows: dict[str, ConfigRow] = field(default_factory=dict)
    #: The reset rows, which store no value but keep the setting's secret flag.
    resets: dict[str, ConfigRow] = field(default_factory=dict)
    #: The rows this process booted with; restart-required settings keep them.
    boot_rows: dict[str, ConfigRow] = field(default_factory=dict)
    #: The rows :func:`config_value` serves: current for live settings, boot
    #: rows for the rest.
    effective: dict[str, ConfigRow] = field(default_factory=dict)
    #: Settings whose changes apply without a restart.
    live_keys: frozenset[str] = frozenset()
    entries: dict[str, ConfigEntry] = field(default_factory=dict)
    discovered: dict[str, DiscoveredReference] = field(default_factory=dict)
    #: Stored values that could not be applied, with the reason.
    invalid: dict[str, str] = field(default_factory=dict)
    #: Safe diagnostics from constructing routers against the boot catalog.
    router_failures: dict[str, str] = field(default_factory=dict)
    #: Environment values that break a rule with a stored value, with the rule.
    #: The stored value wins, so their default applies instead.
    environment_aside: dict[str, str] = field(default_factory=dict)
    health: ConfigHealth = field(default_factory=ConfigHealth)
    database_enabled: bool = False
    #: Rows have been read from the database at least once.
    loaded: bool = False
    #: A database value has been overlaid on ``Settings`` at least once.
    overlaid: bool = False
    #: Stored ``Settings``-backed values the boot-time overlay put in force.
    applied_at_boot: frozenset[str] = frozenset()
    #: Bumped by every apply.
    generation: int = 0
    #: Held by every read of the table that is applied (:func:`refresh`,
    #: :func:`_reload`) from its snapshot to its apply, so reads apply in the
    #: order their snapshots were taken: a snapshot is taken at the read's
    #: first query, after the previous read has returned, so it is never
    #: older than the one applied before it. The order of the calls proves
    #: nothing — one can wait for a connection while a later one reads. A
    #: legitimately older state the database returns (a restore) is still the
    #: newest snapshot, and is applied.
    read_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    store: AppConfigStore | None = None
    refresh_task: asyncio.Task[None] | None = None
    #: ``time.monotonic()`` of the last successful read of the table.
    read_at: float | None = None
    #: The source version and contracts of the rows in force, and the
    #: snapshot they came from.
    snapshot: revisions.SourceSnapshot | None = None
    version: revisions.SourceVersion | None = None
    contracts: revisions.Contracts = field(default_factory=revisions.Contracts)
    #: Raw values a live group published for its keys, which
    #: :func:`config_value` serves in place of the boot rows. ``None`` for a
    #: key the published target leaves unset (no row, no environment value):
    #: the caller's default applies to it, as it did before the group applied.
    managed: dict[str, str | None] = field(default_factory=dict)


_STATE = _State()
_LISTENERS: list[Callable[[], None]] = []


def config_value(key: str, default: str | None = None) -> str | None:
    """Resolve a setting: database row, then environment, then *default*.

    Registered extension settings also supply their declared default, including
    before the database loads. Invalid environment values never reach a delivery
    adapter; startup reports them unless a valid database row takes precedence.
    """
    if key in _STATE.managed:
        # A live group's publication, never the boot rows or the latest read.
        # A key it leaves unset resolves to *default*, as before it applied.
        managed = _STATE.managed[key]
        return _switch(key, managed) if managed is not None else default
    return boot_value(key, default)


def _switch(key: str, value: str) -> str:
    """Return *value* as the readers of *key* compare it, when *key* is a switch.

    Every reader of a switch compares it with ``"0"``. The Settings tab stores
    ``1``/``0``, but the environment, and rows imported from it, hold what the
    operator wrote: ``BATCH_WEBHOOK_ALLOW_PRIVATE_TARGETS=false`` let webhooks
    reach the gateway's own network, and ``BATCH_ENABLED=off`` left batches on.
    Every setting read comes through here, so it never builds the registry
    (:func:`registry.is_switch`).
    """
    return registry.flag_form(value) if registry.is_switch(key) else value


def boot_raw(key: str) -> str | None:
    """Return *key*'s raw value as the process booted with it: row, then environment.

    ``None`` when neither sets it, so its default applies. Resolved like
    :func:`project_settings` resolves a live group's target, so a group's
    baseline and its first projection compare equal when nothing changed.
    """
    entry = registry.static_entry(key)
    row = _STATE.effective.get(key)
    if row is not None:
        return row.value
    if key in _STATE.environment_aside:
        return None
    return _environ_value(key, entry)


def boot_value(key: str, default: str | None = None) -> str | None:
    """Resolve *key* as :func:`config_value` does, without a live group's publication.

    For a live group's baseline: the value the process booted with for a
    restart-required key, the current value for any other.
    """
    row = _STATE.effective.get(key)
    if row is not None:
        return _switch(key, row.value)
    entry = registry.extension_entry(key)
    fallback = default if default is not None else (entry.default if entry is not None else None)
    value = _environ_value(key, entry)
    # An application document from the environment that its validator refuses
    # counts as unset, as a stored one does (:func:`_apply`): served, it would
    # bypass the checks every write makes, inline credentials included.
    checked = entry if entry is not None else _document_entry(key)
    if checked is not None and _value_problem(checked, value):
        return fallback
    return _switch(key, value) if value is not None else fallback


def cleared_by_admin(key: str) -> bool:
    """Whether *key* resolves blank because a stored row empties it.

    An administrator cleared the setting (on the Settings tab, or by removing a
    provider key), as opposed to never setting it: an empty environment value
    is never imported into a row (:func:`_import_environment`), so a blank that
    comes from the environment, or from nothing at all, does not count. Judged
    on the rows :func:`config_value` serves.
    """
    if key in _STATE.managed:
        return False
    row = _STATE.effective.get(key)
    return row is not None and not row.value.strip()


def _document_entry(key: str) -> ConfigEntry | None:
    """Return *key*'s entry when it is an application document, else ``None``.

    Every other key is answered without the registry, which settings read
    while modules are still importing must not build.
    """
    from serving.config.documents import KEY_KINDS

    if key not in KEY_KINDS:
        return None
    entry = _STATE.entries.get(key) or registry.static_entry(key)
    return entry if entry is not None and entry.validator is not None else None


def _inline_cookies(key: str, raw: str | None) -> tuple[str, ...]:
    """Where the document *raw*, set as *key*, holds a cookie inline; empty for any other value.

    A document saved before cookies counted as credentials. It stays in force
    (its validator lets the cookie through), but no write stores one
    (:func:`_cookie_problem`), and the Settings tab, backups and the audit log
    never show it.
    """
    from serving.config.documents import inline_cookies

    return inline_cookies(key, raw)


def _cookie_problem(key: str, raw: str | None) -> str | None:
    """Why a write cannot store *raw* as *key*: a document holding a cookie inline."""
    from serving.config.documents import inline_cookie_problem

    return inline_cookie_problem(key, raw)


def _registered_static_default(key: str) -> str | None:
    """Return the registered default of a static setting, or None when unset."""
    entry = registry.static_entry(key)
    return entry.default if entry is not None and entry.default else None


def routing_config_from_serving_data(raw: Any) -> RoutingConfig:
    """Validate a routing document using database-backed settings and static defaults."""
    from routing.config import routing_config_from_data

    return routing_config_from_data(
        raw,
        resolve_var=config_value,
        resolve_default=_registered_static_default,
    )


def _catalog_default_router(rows: Mapping[str, ConfigRow]) -> str:
    """Mirror bootstrap using the proposed settings, including pending restarts."""
    from serving.config.documents import parse

    raw = _resolve(rows, "ROUTING_POLICY", _document_entry("ROUTING_POLICY"))
    try:
        name = routing_config_from_serving_data(parse(raw or "")).default_router
    except ValueError:
        # An invalid policy has its own diagnostic and falls back at boot.
        name = "fixed"
    flag = registry.static_entry("ENABLE_ROUTEWISE")
    if name == "fixed" and flag and _typed(flag, _resolve(rows, flag.key, flag)) is True:
        return "routewise"
    return name


def _catalog_entry_problem(
    key: str, raw: str | None, rows: Mapping[str, ConfigRow] | None = None
) -> str | None:
    """Why a write cannot store *raw* as *key*: invalid model entries in ``MODEL_CATALOG``.

    An already-stored catalog with an invalid entry stays in force so its valid
    models keep serving and Admin still shows the full catalog for repair, while
    reporting the invalid entry and refusing any write that leaves one behind.
    """
    from serving.config.documents import catalog_entry_problem

    if key != "MODEL_CATALOG" or not raw:
        return None
    default = _catalog_default_router(rows) if rows is not None else None
    return catalog_entry_problem(key, raw, default_router=default)


def record_router_failure(model_id: str, *, nimbus: bool) -> None:
    """Keep boot-only problems visible without exposing expanded values or exceptions."""
    reason = (
        "Nimbus could not initialize. Check the admission and cloud routes after key resolution"
        if nimbus
        else "Router initialization failed. Check router parameters and backend logs"
    )
    _STATE.router_failures[model_id] = f"{reason} (model {model_id!r})"


# LOG_LEVEL and LOG_FORMAT are database-backed too. Logging cannot import this
# module (everything imports logging), so hand it the resolver instead.
logging_utils.use_setting_resolver(config_value)


def get_config_health() -> ConfigHealth:
    """Return the cached configuration health (synchronous)."""
    return _STATE.health


def seconds_since_read() -> float | None:
    """Age of the stored configuration this process serves, in seconds.

    ``None`` when the process reads no table (environment-only configuration,
    which cannot go stale); infinity when a table is attached but has never
    been read. For a caller that must not act on a configuration it cannot
    confirm is current — a credential check that fails closed.
    """
    if _STATE.store is None:
        return None
    if _STATE.read_at is None:
        return math.inf
    return time.monotonic() - _STATE.read_at


def loaded_from_database() -> bool:
    """Return whether stored settings have been read from the database."""
    return _STATE.loaded


def on_change(listener: Callable[[], None]) -> Callable[[], None]:
    """Call *listener* after every configuration change, and return it.

    For modules that keep a setting in a module-level constant: the listener
    re-reads it through :func:`config_value`. A listener that raises is logged
    and skipped; the others still run.
    """
    _LISTENERS.append(listener)
    return listener


def _notify() -> None:
    for listener in list(_LISTENERS):
        try:
            listener()
        except Exception:
            logger.warning("Configuration listener %r failed", listener, exc_info=True)


def _stored_effective_value(key: str) -> str | None:
    """Return the active database-backed value for *key*, or None when unset in DB."""
    row = _STATE.effective.get(key)
    return row.value if row is not None else None


def _sync_routing_settings() -> None:
    """Push current configuration values downward into ``routing.*`` modules.

    ``routing`` cannot import ``serving.config.app_config``, so ``app_config``
    owns the downward sync on every ``_apply()`` and ``reset_state()``.
    """
    if _STATE.generation > 0:
        from routing import endpoint_health, prefill_load, routers

        prefill_load.apply_prefill_settings(
            prefill_load.load_prefill_settings_from_lookup(config_value)
        )
        routers.apply_affinity_settings(routers.load_affinity_settings_from_lookup(config_value))
        endpoint_health.apply_endpoint_health_settings(
            endpoint_health.load_endpoint_health_settings_from_lookup(_stored_effective_value)
        )
        return

    prefill_mod = sys.modules.get("routing.prefill_load")
    if prefill_mod is not None:
        prefill_mod.apply_prefill_settings(
            prefill_mod.load_prefill_settings_from_lookup(config_value)
        )
    routers_mod = sys.modules.get("routing.routers")
    if routers_mod is not None:
        routers_mod.apply_affinity_settings(
            routers_mod.load_affinity_settings_from_lookup(config_value)
        )
    health_mod = sys.modules.get("routing.endpoint_health")
    if health_mod is not None:
        health_mod.apply_endpoint_health_settings(None)


on_change(_sync_routing_settings)


# --- values ------------------------------------------------------------------

_parse_bool = registry.parse_bool


def _typed(entry: ConfigEntry, raw: str | None) -> Any:
    """Return *raw* in the entry's typed form, or *raw* itself when it does not parse."""
    if raw is None:
        return None
    if entry.type in ("str", "text", "list"):
        return raw
    if not raw.strip():
        return None
    try:
        if entry.type == "bool":
            return registry.flag_form(raw) != "0" if entry.flag else _parse_bool(raw)
        if entry.type == "int":
            return int(raw.strip())
        return float(raw.strip())
    except ValueError:
        return raw


def _comparable(entry: ConfigEntry, raw: str | None) -> Any:
    """Normalize a value so two spellings of the same setting compare equal."""
    if raw is None:
        return None
    if entry.type == "list":
        return tuple(item.strip() for item in raw.split(",") if item.strip())
    return _typed(entry, raw)


def _value_problem(entry: ConfigEntry, raw: str | None) -> str | None:
    """Return why *raw* is not a valid value for *entry*, if it is not.

    Beyond the type, this enforces the registry's own limits — the choices,
    bounds and non-blank secrets that keep one stored value from breaking sign-in
    or every request. ``Settings`` validation is checked separately.
    """
    if raw is None:
        return None
    if not raw.strip():
        if entry.generated:
            return "must not be blank"
        if entry.choices:
            return "must be one of " + ", ".join(entry.choices)
        return None
    if entry.validator is not None:
        try:
            entry.validator(raw)
        except (ValueError, TypeError) as exc:
            return _validator_problem(exc)
    typed = _typed(entry, raw)
    if entry.type in ("bool", "int", "float") and isinstance(typed, str):
        return {
            "bool": "must be true or false",
            "int": "must be an integer",
            "float": "must be a number",
        }[entry.type]
    if entry.type in ("int", "float"):
        if not math.isfinite(typed):
            return "must be a finite number"
        if entry.minimum is not None and typed < entry.minimum:
            return f"must be at least {entry.minimum:g}"
        if entry.maximum is not None and typed > entry.maximum:
            return f"must be at most {entry.maximum:g}"
    if entry.choices:
        # Compared as stored, without trimming: the value is used as stored.
        if entry.case_sensitive:
            allowed = raw in entry.choices
        else:
            allowed = raw.lower() in {choice.lower() for choice in entry.choices}
        if not allowed:
            return "must be one of " + ", ".join(entry.choices)
    return None


#: Said of a document whose validator gave no reason that is safe to repeat.
_DOCUMENT_PROBLEM = (
    "must be a valid application document; check its JSON fields and secret references"
)

#: How many of a validation error's reasons :func:`_validator_problem` names.
_REASONS_SHOWN = 3


def _validator_problem(exc: BaseException) -> str:
    """Return why a validator refused a document, naming fields and types, never a value.

    The reason is shown in Admin and logged, and a document can carry a
    credential, or a reference the validator has already expanded into one.
    A pydantic error, raised or wrapped (``raise ... from``), prints its input,
    so its reason is rebuilt from each error's location and message; any other
    reason that still names an input is replaced with a generic one.
    """
    cause: BaseException | None = exc
    while cause is not None and not isinstance(cause, ValidationError):
        cause = cause.__cause__
    if isinstance(cause, ValidationError):
        errors = cause.errors(include_url=False, include_context=False, include_input=False)
        reasons = []
        for error in errors[:_REASONS_SHOWN]:
            location = "/".join(str(part) for part in error.get("loc") or ())
            message = _error_message(error)
            reasons.append(f"/{location} {message}" if location else message)
        if len(errors) > _REASONS_SHOWN:
            reasons.append(f"{len(errors) - _REASONS_SHOWN} more")
        reason = "; ".join(reasons)
    else:
        reason = str(exc)
    if not reason.strip() or "input_value" in reason:
        return _DOCUMENT_PROBLEM
    return reason


def _folded_environ() -> dict[str, str]:
    """Snapshot case-folded environment variables once for bulk reads; first match wins."""
    folded: dict[str, str] = {}
    for name, candidate in os.environ.items():
        folded.setdefault(name.lower(), candidate)
    return folded


def _environ_value(
    key: str, entry: ConfigEntry | None, *, folded_env: Mapping[str, str] | None = None
) -> str | None:
    """Return *key*'s environment value as the code that reads it would find it.

    ``Settings`` matches variable names case-insensitively, so a lower-case
    ``api_key_secret=`` line has always configured ``API_KEY_SECRET``; the exact
    upper-case name wins when both are present. Every other setting is read
    with the exact name.
    """
    value = os.environ.get(key)
    if value is not None or entry is None or entry.field is None:
        return value
    folded = key.lower()
    if folded_env is not None:
        return folded_env.get(folded)
    for name, candidate in os.environ.items():
        if name.lower() == folded:
            return candidate
    return None


def _resolve(
    rows: Mapping[str, ConfigRow],
    key: str,
    entry: ConfigEntry | None,
    *,
    folded_env: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve *key* against *rows*, then the environment, then the default."""
    row = rows.get(key)
    if row is not None:
        return row.value
    value = _environ_value(key, entry, folded_env=folded_env)
    if value is not None:
        return value
    return entry.default if entry is not None else None


def _refusal(key: str, entry: ConfigEntry | None) -> str | None:
    """Return why *key*'s stored row is not in force, when it has one that is not."""
    row = _STATE.rows.get(key)
    if row is None:
        return None
    problem = _STATE.invalid.get(key)
    if problem is None and entry is not None:
        problem = _value_problem(entry, row.value)
    return problem


_UNSET = object()


def _in_force_raw(
    key: str,
    entry: ConfigEntry | None,
    *,
    refusal: object = _UNSET,
    folded_env: Mapping[str, str] | None = None,
) -> tuple[str | None, str]:
    """Return the value configured for *key* and its source: database, environment or default.

    A stored row that cannot apply is passed over, and so is an environment
    value that breaks a rule with a stored value, which wins. (One not valid on
    its own is reported as it is: the gateway does not start on it.)
    """
    row = _STATE.rows.get(key)
    row_refusal = _refusal(key, entry) if refusal is _UNSET else refusal
    if row is not None and row_refusal is None:
        return row.value, "database"
    value = _environ_value(key, entry, folded_env=folded_env)
    if (
        value is not None
        and key not in _STATE.environment_aside
        and (entry is None or entry.validator is None or _value_problem(entry, value) is None)
    ):
        return value, "environment"
    return (entry.default if entry is not None else None), "default"


def validation_problem(key: str) -> str | None:
    """Return a configured value's validation problem without exposing its value."""
    # A document is judged before anything is loaded too: config_value counts
    # an invalid one from the environment as unset, and a caller that must
    # fail closed on it (the public site policy) asks here.
    setting = entry(key) or _document_entry(key)
    row = _STATE.rows.get(key)
    raw = row.value if row is not None else _environ_value(key, setting)
    return _value_problem(setting, raw) if setting is not None else None


def configured_value(key: str, default: str | None = None) -> str | None:
    """Resolve the latest valid configured value for an admin preview.

    Includes saved changes pending a restart. Runtime consumers must keep using
    :func:`config_value`, which preserves the boot value until that restart.
    The returned value may be a secret and must never be sent to the browser.
    """
    entry = _STATE.entries.get(key) or registry.static_entry(key) or registry.extension_entry(key)
    value, _ = _in_force_raw(key, entry)
    if entry is not None and _value_problem(entry, value):
        return default
    return value if value is not None else default


async def transaction_document(transaction: AppConfigStore, key: str) -> str:
    """Resolve a document inside a write transaction, including an environment seed."""
    return _resolve(await transaction.fetch_all(), key, _document_entry(key)) or ""


def _configured(key: str) -> str:
    """Return the value currently configured for *key*, or ""."""
    return _in_force_raw(key, _STATE.entries.get(key))[0] or ""


# --- Settings overlay --------------------------------------------------------


def _init_kwargs(values: Mapping[str, str]) -> dict[str, str]:
    kwargs: dict[str, str] = {}
    for key, raw in values.items():
        entry = registry.static_entry(key)
        if entry is not None and entry.field is not None:
            kwargs[registry.settings_init_name(entry.field)] = raw
    return kwargs


def _error_message(error: Mapping[str, Any]) -> str:
    message = str(error.get("msg") or "invalid value")
    return message.removeprefix("Value error, ")


def _blame(exc: ValidationError, candidates: Iterable[str]) -> dict[str, str]:
    """Map field-level validation errors back to the keys that caused them."""
    owners: dict[str, str] = {}
    for key in candidates:
        entry = registry.static_entry(key)
        if entry is not None and entry.field is not None:
            owners[entry.field] = key
            owners[registry.settings_init_name(entry.field)] = key
    blamed: dict[str, str] = {}
    for error in exc.errors():
        location = error.get("loc") or ()
        key = owners.get(str(location[0])) if location else None
        if key is not None and key not in blamed:
            blamed[key] = _error_message(error)
    return blamed


@dataclass(frozen=True)
class _InForce:
    """What a set of stored values puts in force over the environment.

    Built by :func:`_in_force`, which is how the overlay applies stored values,
    so the overlay, the boot-time import and every write judge a configuration
    the same way.
    """

    #: The settings in force; ``None`` when the environment does not validate
    #: whatever is stored (an error no stored value is to blame for).
    settings: Settings | None
    #: Stored values that cannot apply, with the reason.
    refused: dict[str, str]
    #: Environment values not valid on their own that no applied stored value
    #: replaces, with the reason. Their default applies instead.
    set_aside: dict[str, str]
    #: Environment values that break a rule with an applied stored value, with
    #: the rule. A stored value wins over the environment, so their default
    #: applies instead.
    overridden: dict[str, str]
    #: The rules between settings the configuration in force still breaks, with
    #: the settings each one ties. Only the environment breaks one here: a
    #: stored value that would is refused, or wins over the environment's side.
    broken: dict[str, tuple[str, ...]]
    #: The settings each rule named in ``refused``, ``overridden`` or ``broken`` ties.
    rules: dict[str, tuple[str, ...]]


def _rule_keys(fields: Iterable[str]) -> tuple[str, ...]:
    return tuple(registry.settings_env_name(name) for name in fields)


def _field_default(name: str) -> Any:
    return Settings.model_fields[name].get_default(call_default_factory=True)


def _in_force(stored: Mapping[str, str]) -> _InForce:
    """Judge stored ``Settings``-backed values over the environment, as the overlay applies them.

    A stored value is never overridden by an environment value:

    - A stored value that is not valid on its own is refused.
    - An environment value that is not valid on its own is set aside, and its
      default applies, unless an applied stored value replaces it.
    - Then the rules between settings. Where a stored value and an environment
      value break one together, the environment's side is set aside: it counts
      as unset, and its default applies. A stored value is refused only when
      it breaks a rule all the same, with other stored values or with
      defaults. The stored values are taken in the order given, and one is
      refused when it breaks a rule that holds without it. A refused value is
      tried again after each acceptance, so it is not refused merely because
      the value it needs comes later.
    - A rule the result still breaks is one the environment alone breaks and no
      stored value repairs. Startup refuses it (:func:`require_valid_environment`).

    Args:
        stored: ``Settings``-backed keys and their stored values, in registry
            order (:func:`_stored_settings`).
    """
    refused: dict[str, str] = {}
    rules: dict[str, tuple[str, ...]] = {}
    # Setting -> why its environment value is not valid, found as builds fail.
    unusable: dict[str, str] = {}
    # Setting -> the rule its environment value breaks with an accepted stored value.
    overridden: dict[str, str] = {}

    def build(values: Mapping[str, str], aside: Iterable[str] = ()) -> Settings:
        """Build *values* over the environment, its invalid values set aside.

        Args:
            values: Stored values, by key.
            aside: Further settings whose environment value counts as unset.

        Raises:
            ValidationError: A value in *values* is not valid, or the
                environment fails in a way that cannot be set aside.
        """
        unset = tuple(aside)
        while True:
            defaults = {
                registry.settings_init_name(name): _field_default(name)
                for name in (*unusable, *overridden, *unset)
                if registry.settings_env_name(name) not in values
            }
            try:
                with rules_deferred():
                    return Settings(**{**defaults, **_init_kwargs(values)})
            except ValidationError as exc:
                found = {
                    name: problem
                    for name, problem in invalid_fields(exc).items()
                    if registry.settings_env_name(name) not in values
                    and name not in unusable
                    and name not in CONNECTION_FIELDS
                    and not Settings.model_fields[name].is_required()
                }
                if not found:
                    raise
                unusable.update(found)

    def broken_by(settings: Settings) -> dict[str, tuple[str, ...]]:
        broken = {rule: _rule_keys(fields) for rule, fields in settings.broken_rules().items()}
        rules.update(broken)
        return broken

    def settle(
        trial: Mapping[str, str],
    ) -> tuple[Settings, dict[str, tuple[str, ...]], dict[str, str]]:
        """Build *trial*, the environment's side of each rule it breaks with a stored value set aside.

        Returns:
            The settings, the rules they still break, and the settings whose
            environment value was set aside, each with the rule it broke.

        Raises:
            ValidationError: As :func:`build`.
        """
        aside: dict[str, str] = {}
        built = build(trial)
        while True:
            broken = broken_by(built)
            more: dict[str, str] = {}
            for rule, fields in built.broken_rules().items():
                if not any(registry.settings_env_name(name) in trial for name in fields):
                    continue  # The environment alone breaks it.
                for name in fields:
                    if (
                        registry.settings_env_name(name) not in trial
                        and name not in aside
                        and name not in overridden
                        and name not in unusable
                        # At its default already, it is not the environment's.
                        and getattr(built, name) != _field_default(name)
                    ):
                        more.setdefault(name, rule)
            if not more:
                return built, broken, aside
            aside.update(more)
            built = build(trial, aside)

    def result(settings: Settings | None, accepted: Mapping[str, str]) -> _InForce:
        set_aside = {
            key: problem
            for name, problem in unusable.items()
            if (key := registry.settings_env_name(name)) not in accepted
        }
        conflicts = {
            key: rule
            for name, rule in overridden.items()
            if (key := registry.settings_env_name(name)) not in accepted
        }
        broken = broken_by(settings) if settings is not None else {}
        return _InForce(settings, refused, set_aside, conflicts, broken, rules)

    # Field-level errors name their value: refuse it and try again.
    values = dict(stored)
    while True:
        try:
            candidate, broken, aside = settle(values)
            break
        except ValidationError as exc:
            blamed = _blame(exc, values)
            if not blamed:
                return result(None, values)
            for key, message in blamed.items():
                refused[key] = message
                del values[key]
    if not broken:
        overridden.update(aside)
        return result(candidate, values)
    # A rule between settings is broken, and it names no single value: take the
    # stored values one at a time.
    try:
        accepted: dict[str, str] = {}
        candidate = build(accepted)
    except ValidationError:
        return result(None, values)
    broken = broken_by(candidate)
    waiting = dict(values)
    reasons: dict[str, str] = {}
    progress = True
    while progress and waiting:
        progress = False
        for key, value in list(waiting.items()):
            trial = {**accepted, key: value}
            try:
                built, trial_broken, aside = settle(trial)
            except ValidationError as exc:
                errors = exc.errors()
                reasons[key] = _error_message(errors[0]) if errors else "invalid value"
                continue
            added = [rule for rule in trial_broken if rule not in broken]
            if added:
                reasons[key] = added[0]
                continue
            accepted, candidate, broken = trial, built, trial_broken
            overridden.update(aside)
            del waiting[key]
            progress = True
    for key in waiting:
        refused[key] = reasons[key]
    return result(candidate, accepted)


def _stored_settings(
    rows: Mapping[str, ConfigRow], entries: Mapping[str, ConfigEntry]
) -> dict[str, str]:
    """Return the stored ``Settings``-backed values the registry accepts, in its order."""
    return {
        key: rows[key].value
        for key, entry in entries.items()
        if entry.field is not None
        and key in rows
        and _value_problem(entry, rows[key].value) is None
    }


def _copy_settings(candidate: Settings, field_names: Iterable[str]) -> None:
    """Copy *field_names* from *candidate* onto the live settings object."""
    live = get_settings()
    fields_set = set(live.model_fields_set)
    for name in field_names:
        object.__setattr__(live, name, getattr(candidate, name))
        if name in candidate.model_fields_set:
            fields_set.add(name)
        else:
            fields_set.discard(name)
    object.__setattr__(live, "__pydantic_fields_set__", fields_set)


def _overlay_settings(
    *, boot: bool, refused: Mapping[str, str]
) -> tuple[dict[str, str], dict[str, str]]:
    """Apply stored values of ``Settings``-backed entries.

    Args:
        boot: Whether this is the load the process starts on.
        refused: Stored values the registry already refused, left out here.

    Returns:
        The stored values that failed, with the reason, and the environment
        values a stored value wins over (:attr:`_InForce.overridden`), with
        the rule.
    """
    state = _STATE
    backed = [entry for entry in state.entries.values() if entry.field is not None]
    stored = {
        entry.key: state.rows[entry.key].value
        for entry in backed
        if entry.key in state.rows and entry.key not in refused
    }
    if not stored and not state.overlaid:
        # Nothing stored has ever been applied: the live object already holds
        # the environment's values, and rebuilding it would only discard any
        # adjustment made to it in-process.
        return {}, {}
    in_force = _in_force(stored)
    candidate, invalid = in_force.settings, dict(in_force.refused)
    if candidate is None:
        logger.error("Configuration overlay skipped: the environment itself does not validate")
        return invalid, state.environment_aside
    if not boot:
        frozen = [entry.key for entry in backed if entry.key not in state.live_keys]
        if any(state.rows.get(key) != state.boot_rows.get(key) for key in frozen):
            # A restart-required value changed: the live object keeps the booted
            # one, and cross-field rules must be judged against that.
            booted = {
                entry.key: state.effective[entry.key].value
                for entry in backed
                if entry.key in state.effective
            }
            effective_candidate = _in_force(booted).settings
            if effective_candidate is not None:
                candidate = effective_candidate
        broken = candidate.broken_rules()
        if broken:
            # Every write made here is refused when it would break a rule, so
            # only a row changed some other way gets here. Startup would refuse
            # this configuration; keep the one in force.
            logger.error(
                "Stored configuration not applied: it breaks a rule between settings (%s); "
                "keeping the values in force",
                "; ".join(broken),
            )
            return invalid, state.environment_aside
        # At boot, the import has already named each of these.
        for key, rule in in_force.overridden.items():
            if key not in state.environment_aside:
                logger.warning(
                    "Ignoring %s from the environment: it breaks a rule with a value stored in "
                    "the database (%s), and the stored value wins",
                    key,
                    rule,
                )
    targets = [
        entry.field
        for entry in backed
        if entry.field is not None and (boot or entry.key in state.live_keys)
    ]
    _copy_settings(candidate, [*targets, *registry.DERIVED_SETTINGS_FIELDS])
    state.overlaid = True
    if boot:
        state.applied_at_boot = frozenset(key for key in stored if key not in invalid)
    for key, message in invalid.items():
        logger.warning("Ignoring stored %s: %s", key, message)
    return invalid, in_force.overridden


# --- health ------------------------------------------------------------------


def _runtime_flag(key: str, fallback: bool) -> bool:
    """Read a boolean runtime setting from its in-memory cache, else *fallback*."""
    from serving.config.runtime_settings import get_runtime_settings_instance

    try:
        found, value = get_runtime_settings_instance().get_cached(key)
    except (RuntimeError, KeyError):
        return fallback
    return bool(value) if found else fallback


def _manifest_allows_signup() -> bool:
    from serving.auth.signup_policy import distribution_allows_public_signup
    from serving.config.distribution import DistributionConfigError

    try:
        return distribution_allows_public_signup()
    except (DistributionConfigError, ValidationError):
        # No manifest to read: a broken one, or an environment that does not
        # validate (a command-line tool can run on one).
        return False


def _current_settings() -> Settings:
    """Return the live settings, or the built-in defaults when the environment is invalid.

    Only a command-line tool runs on an environment that does not validate (the
    gateway does not start on one), and it must still list and change the
    stored settings; which settings are required then follows the defaults.
    """
    try:
        return get_settings()
    except ValidationError:
        return Settings.model_construct()


def _requirement_context() -> registry.RequirementContext:
    from serving.utils import email

    settings = _current_settings()
    try:
        email_enabled = email.is_email_enabled()
    except ValidationError:
        # The recovery CLI must also work before Settings can be constructed.
        email_enabled = False
    signup_open = _manifest_allows_signup() and _runtime_flag(
        "signup_enabled", settings.signup_enabled
    )
    return registry.RequirementContext(
        database_enabled=_STATE.database_enabled,
        user_auth_enabled=_runtime_flag("user_auth_enabled", settings.user_auth_enabled),
        email_verification_needed=signup_open
        and _runtime_flag(
            "signup_require_email_verification", settings.signup_require_email_verification
        ),
        value=_configured,
        email_enabled=email_enabled,
    )


def _group_managed(key: str) -> bool:
    """Whether *key*'s live group applies it in this process now.

    That is decided by the contract in force, active with a schema this build
    supports, not by whether a publication has succeeded: once activated, a
    target that fails to apply is retried when it is corrected and saved
    again, without a restart, and the group's status reports the failure.
    """
    name = registry.managed_group(key)
    group = live.COORDINATOR.groups.get(name) if name is not None else None
    return group is not None and group.owns(_STATE.contracts)


def _restart_pending(
    key: str, entry: ConfigEntry, *, folded_env: Mapping[str, str] | None = None
) -> bool:
    if _group_managed(key):
        # Applied live; the group's own status says whether it has.
        return False
    # A group that published and was then deactivated keeps what it published
    # (dormant-frozen) until the restart.
    if key in _STATE.managed:
        published = _STATE.managed[key]
        booted = published if published is not None else entry.default
        booted_set = published is not None
    else:
        booted = _resolve(_STATE.boot_rows, key, entry, folded_env=folded_env)
        booted_set = (
            key in _STATE.boot_rows or _environ_value(key, entry, folded_env=folded_env) is not None
        )
    current = _resolve(_STATE.rows, key, entry, folded_env=folded_env)
    if _comparable(entry, booted) != _comparable(entry, current):
        return True
    if registry.managed_group(key) is None:
        return False
    # A group's key serves its caller's default while unset (config_value), so
    # setting it to the registered default, or resetting it, changes what a
    # restart serves even though the typed value is the same.
    current_set = (
        key in _STATE.rows or _environ_value(key, entry, folded_env=folded_env) is not None
    )
    return booted_set != current_set


def _compute_health(*, folded_env: Mapping[str, str] | None = None) -> ConfigHealth:
    folded = _folded_environ() if folded_env is None else folded_env
    context = _requirement_context()
    missing: list[str] = []
    pending: list[str] = []
    for key, entry in _STATE.entries.items():
        if (
            entry.is_required(context)
            and not (_in_force_raw(key, entry, folded_env=folded)[0] or "").strip()
        ):
            missing.append(key)
        if entry.restart_required and _restart_pending(key, entry, folded_env=folded):
            pending.append(key)
    return ConfigHealth(missing=tuple(missing), pending_restart=tuple(pending))


def refresh_health(*, folded_env: Mapping[str, str] | None = None) -> ConfigHealth:
    """Recompute :func:`get_config_health`, e.g. after a runtime setting changed."""
    try:
        _STATE.health = _compute_health(folded_env=folded_env)
    except Exception:
        logger.warning("Configuration health check failed", exc_info=True)
    return _STATE.health


# --- loading -----------------------------------------------------------------


def _discover(rows: Mapping[str, ConfigRow] | None = None) -> dict[str, DiscoveredReference]:
    """Discover references from database documents, never configuration files."""
    from serving.config.documents import DOCUMENT_KEYS

    available = rows if rows is not None else _STATE.rows

    def text(kind: str) -> str:
        row = available.get(DOCUMENT_KEYS[kind])
        return row.value if row is not None else os.environ.get(DOCUMENT_KEYS[kind], "{}")

    from serving.config.documents import parse

    def document(kind: str) -> dict[str, Any]:
        try:
            return parse(text(kind))
        except ValueError:
            return {}

    return registry.discover_documents(
        document("models"), document("routing"), document("alerts"), document("sso")
    )


def _build_entries(
    rows: Mapping[str, ConfigRow], resets: Mapping[str, ConfigRow] | None = None
) -> dict[str, ConfigEntry]:
    return registry.build_entries(
        _STATE.discovered,
        {key: row.secret for key, row in rows.items()},
        os.environ,
        {key: row.secret for key, row in (resets or {}).items()},
    )


async def _read(store: AppConfigStore) -> tuple[dict[str, ConfigRow], dict[str, ConfigRow]]:
    """Return the rows that store a value and the reset rows, each keyed by name."""
    return _split(await store.fetch_all(include_reset=True))


def _split(
    fetched: Mapping[str, ConfigRow],
) -> tuple[dict[str, ConfigRow], dict[str, ConfigRow]]:
    rows = {key: row for key, row in fetched.items() if row.source != RESET_SOURCE}
    resets = {key: row for key, row in fetched.items() if row.source == RESET_SOURCE}
    return rows, resets


def is_reset_row(row: ConfigRow) -> bool:
    """Whether *row* records a reset rather than storing a value."""
    return row.source == RESET_SOURCE


def _remember(snapshot: revisions.SourceSnapshot) -> None:
    _STATE.version = snapshot.version
    _STATE.contracts = snapshot.contracts
    _STATE.snapshot = snapshot


def project_settings(
    stored: Mapping[str, str], keys: Sequence[str]
) -> tuple[Settings, dict[str, str | None]]:
    """Judge a live group's stored values over the environment, as the overlay would.

    The whole group is judged at once: a stored value of one of *keys* that
    the overlay would refuse, or a rule between settings they break, makes
    the target invalid instead of quietly applying the environment's value in
    its place.

    Args:
        stored: The group's stored ``Settings``-backed values, by key.
        keys: Every key the group owns.

    Returns:
        The validated settings, and each key's raw value: the stored one, else
        the environment's, else ``None`` where the default applies (nothing
        sets it, or the environment's value is set aside).

    Raises:
        live.InvalidConfig: Naming the keys, never their values.
    """
    for key, value in stored.items():
        entry = registry.static_entry(key)
        if entry is None or entry.field is None:
            raise live.InvalidConfig("unknown_key", (key,))
        if _value_problem(entry, value):
            raise live.InvalidConfig("value_invalid", (key,))
    ordered = {
        entry.key: stored[entry.key] for entry in registry.static_entries() if entry.key in stored
    }
    in_force = _in_force(ordered)
    if in_force.settings is None:
        raise live.InvalidConfig("environment_invalid", ())
    refused = tuple(key for key in keys if key in in_force.refused)
    if refused:
        raise live.InvalidConfig("value_refused", refused)
    for rule_keys in in_force.broken.values():
        involved = tuple(key for key in rule_keys if key in keys)
        if involved:
            raise live.InvalidConfig("rule_broken", involved)
    raw: dict[str, str | None] = {}
    for key in keys:
        if key in stored:
            raw[key] = stored[key]
        elif key in in_force.overridden or key in in_force.set_aside:
            raw[key] = None
        else:
            raw[key] = _environ_value(key, registry.static_entry(key))
    return in_force.settings, raw


def _on_group_published(
    group: live.LiveGroup[Any, Any], published: live.Published[Any, Any]
) -> None:
    """Mirror a live group's publication for the readers outside the group.

    Runs synchronously right after the reference swap: :func:`config_value`
    serves the published raw values, and the matching ``Settings`` attributes
    are updated for any older reader. Neither is what the group's own readers
    use; they hold the published view.
    """
    raw = group.component.mirror(published.desired)
    for key in group.keys:
        _STATE.managed[key] = raw.get(key)
    settings_fields = getattr(group.component, "settings_fields", None)
    if settings_fields is not None:
        try:
            current = get_settings()
        except ValidationError:
            current = None
        if current is not None:
            for name, value in settings_fields(published.view).items():
                object.__setattr__(current, name, value)
    refresh_health()


live.COORDINATOR.on_publish(_on_group_published)


def _row_problem(key: str, row: ConfigRow) -> str | None:
    """Return why the registry refuses a stored row, if it does."""
    entry = _STATE.entries.get(key)
    return _value_problem(entry, row.value) if entry is not None else None


def _apply(
    rows: dict[str, ConfigRow], *, boot: bool, resets: Mapping[str, ConfigRow] | None = None
) -> None:
    """Make *rows* the configuration in force, and tell everything that reads it.

    Args:
        rows: The rows that store a value.
        boot: Whether this is the load the process starts on.
        resets: The reset rows, for the secret flag they keep.
    """
    state = _STATE
    state.generation += 1
    if boot:
        state.boot_rows = dict(rows)
        state.router_failures.clear()
    state.rows = rows
    state.discovered = _discover(rows)
    state.resets = dict(resets or {})
    state.entries = _build_entries(rows, state.resets)
    state.live_keys = frozenset(
        key
        for key, entry in state.entries.items()
        if entry.origin == "static" and not entry.restart_required
    )
    effective = {key: row for key, row in rows.items() if key in state.live_keys}
    effective.update(
        (key, row) for key, row in state.boot_rows.items() if key not in state.live_keys
    )
    # A stored value the registry refuses (an environment import from before a
    # bound existed, a hand-edited row) is reported and left out, so the
    # environment or the default applies as if it had never been stored.
    refused = {key: problem for key, row in rows.items() if (problem := _row_problem(key, row))}
    state.effective = {key: row for key, row in effective.items() if not _row_problem(key, row)}
    try:
        overlay_refused, environment_aside = _overlay_settings(boot=boot, refused=refused)
        state.invalid = {**refused, **overlay_refused}
        state.environment_aside = environment_aside
    except Exception:
        state.invalid = refused
        logger.exception("Applying stored settings failed; keeping the previous values")
    for key, problem in refused.items():
        logger.warning("Ignoring stored %s: %s", key, problem)
    for key, row in rows.items():
        cookies = () if key in refused else _inline_cookies(key, row.value)
        if cookies:
            logger.warning(
                "Stored %s holds a cookie inline at %s: it is served, but kept off the Settings "
                "tab, backups and the audit log, and no save stores it again. Move each cookie "
                "to a secret setting and write ${NAME} in its place.",
                key,
                ", ".join(cookies),
            )
        entry_problem = None if key in refused else _catalog_entry_problem(key, row.value, rows)
        if entry_problem is not None:
            logger.warning(
                "Stored %s has invalid model entries (%s): valid models remain in force, and "
                "invalid entries are skipped until corrected in Admin.",
                key,
                entry_problem,
            )
        if key == "MODEL_CATALOG" and key not in refused:
            from serving.config.documents import catalog_price_problem

            if price_problem := catalog_price_problem(row.value):
                logger.warning(
                    "Stored %s has unusable prices (%s): requests are served but not "
                    "charged at them until they are corrected in Admin.",
                    key,
                    price_problem,
                )
    logging_utils.setup_logging()
    _notify()
    refresh_health()


async def load(
    store: AppConfigStore, *, database_enabled: bool = True, bootstrap: bool = True
) -> None:
    """Load the configuration, on a connection the caller owns.

    Creates the table and applies what is stored. At boot it first imports
    every registered setting that has a non-empty environment value and no row,
    generates the secrets the deployment cannot start without, and marks secret
    the stored rows of secret settings (:func:`_record_secrets`).

    Args:
        store: The table, on the caller's connection.
        database_enabled: Whether the deployment has a database (it does here).
        bootstrap: Import the environment and generate secrets first. A
            command-line tool passes False: it reads and changes only what it
            is asked to, and must work where startup refuses to.

    Raises:
        ConfigBootstrapError: ``API_KEY_SECRET`` would have to be generated
            although API keys hashed with an earlier secret exist.
    """
    _STATE.database_enabled = database_enabled
    _STATE.discovered = _discover()
    read_started = time.monotonic()
    if bootstrap:
        async with store.transaction() as transaction:
            rows = await transaction.fetch_all()
            _STATE.discovered = _discover(rows)
            rows = await _import_environment(transaction, rows)
            await _generate_secrets(transaction, rows)
            await _record_secrets(transaction)
            # Read inside the transaction: its locks hold every writer off, so
            # the rows and the version are one consistent state.
            snapshot = await transaction.fetch_snapshot()
    else:
        snapshot = await store.fetch_snapshot()
    rows, resets = _split(snapshot.rows)
    _STATE.loaded = True
    _remember(snapshot)
    _apply(rows, boot=True, resets=resets)
    _STATE.read_at = read_started
    _warn_retired(rows)


def _warn_retired(rows: Mapping[str, ConfigRow]) -> None:
    """Say once, at boot, which retired settings are still stored or set, and that they do nothing."""
    for key, replacement in registry.RETIRED_SETTINGS.items():
        where = [
            name
            for name, present in (
                ("the database", key in rows),
                ("the environment", bool((os.environ.get(key) or "").strip())),
            )
            if present
        ]
        if where:
            logger.warning(
                "%s is set in %s but no longer controls anything: %s. It is left as it is "
                "for a rollback; remove it once no earlier version will run.",
                key,
                " and ".join(where),
                replacement,
            )


async def _import_environment(
    store: AppConfigStore, rows: dict[str, ConfigRow]
) -> dict[str, ConfigRow]:
    """Store every registered setting the environment sets and the table lacks.

    A setting an administrator reset is left out by the store: it keeps
    following the environment instead of taking today's value for good. So is
    a value ``Settings`` cannot accept at all: stored, it would win over the
    environment once that was corrected, and could only ever be refused.

    The rules between settings are judged on the configuration in force, the
    table's values over the environment, not on the environment alone: a value
    whose rule a stored value satisfies is imported like any other. Importing
    a value changes nothing in force (it applies already, from the
    environment); it only keeps it once the variable is gone. Left out, each
    with a warning:

    - A value that breaks a rule with a stored value. The stored value wins,
      so this one does not apply; stored, it would break the rule for good.
    - The value of an immutable setting the table already settles: the fence
      secret, say, once the gateway uses ``API_KEY_SECRET`` in its place.
      Stored, it could never be taken back; left in the environment, removing
      the variable does.
    """
    entries = _build_entries(rows)
    unusable = {registry.settings_env_name(name) for name in invalid_environment()}
    # Neither side of a rule the configuration in force breaks: startup refuses
    # it, which side is wrong is the operator's call, and a stored side would
    # outlive the correction.
    in_force = _in_force(_stored_settings(rows, entries))
    unusable.update(key for keys in in_force.broken.values() for key in keys)
    imports = []
    for key, entry in entries.items():
        value = _environ_value(key, entry)
        if entry.origin == "custom" or key in rows or key in unusable or not (value or "").strip():
            continue
        if (
            registry.extension_entry(key) is not None
            or key in ("EMAIL_PROVIDER", "SMS_PROVIDER")
            or entry.validator is not None
        ):
            # Outside Settings' schema. An application document is judged by
            # its own validator: a seed every write would refuse is never stored.
            problem = _value_problem(entry, value)
            if problem is not None:
                logger.warning("Not importing invalid %s from the environment: %s", key, problem)
                continue
            # Nor one that holds a cookie inline or an invalid catalog entry,
            # which still applies its valid models from the environment.
            problem = _cookie_problem(key, value)
            if problem is not None:
                logger.warning(
                    "Not importing %s from the environment: %s. It applies from the environment "
                    "until the cookie moves to a secret setting.",
                    key,
                    problem,
                )
                continue
            problem = _catalog_entry_problem(key, value, rows)
            if problem is not None:
                logger.warning(
                    "Not importing %s from the environment: %s. Valid models still apply from "
                    "the environment until the catalog is corrected.",
                    key,
                    problem,
                )
                continue
        rule = in_force.overridden.get(key)
        if rule is not None:
            logger.warning(
                "Not importing %s from the environment: it breaks a rule with a value stored "
                "in the database (%s), and the stored value wins, so %s keeps its default. "
                "Change both on the Settings tab (or with `python -m "
                "serving.config.manage set`), or remove the variable.",
                key,
                rule,
                key,
            )
            continue
        reason = _immutable_reason(entry, rows, environment=False)
        if reason is not None:
            logger.warning(
                "Not importing %s from the environment: %s Remove the variable; until then "
                "it applies from the environment only.",
                key,
                reason,
            )
            continue
        imports.append(
            ConfigRow(key, value, secret=entry.secret, source="env_import", updated_by="env-import")
        )
    imported = await store.insert_missing(imports)
    if not imported:
        return rows
    logger.info(
        "Imported %d setting(s) from the environment into the database: %s",
        len(imported),
        ", ".join(sorted(imported)),
    )
    return await store.fetch_all()


def _set_command(key: str, *, secret: bool) -> str:
    """The recovery command that stores *key*: a secret's value on standard input.

    An argument is visible in the process list and kept in shell history. The
    secret is typed into ``VALUE`` first, unseen, so the command pasted as
    shown asks for it instead of sending an unset variable.
    """
    if secret:
        return (
            f"read -rs VALUE; printf '%s' \"$VALUE\" | python -m serving.config.manage set {key} "
            "--value-file -"
        )
    return f"python -m serving.config.manage set {key} VALUE"


async def _generate_secrets(
    store: AppConfigStore, rows: dict[str, ConfigRow]
) -> dict[str, ConfigRow]:
    """Generate the secrets nothing has set: neither a row nor the environment.

    A secret an administrator reset to its environment value is generated
    again only once the environment no longer has one, and then replaces the
    reset row.

    Raises:
        ConfigBootstrapError: ``API_KEY_SECRET`` would have to be generated
            although API keys hashed with an earlier secret exist.
    """
    entries = _build_entries(rows)
    generated: list[ConfigRow] = []
    for key, entry in entries.items():
        if not entry.generated or key in rows or (_environ_value(key, entry) or "").strip():
            continue
        if key == "API_KEY_SECRET" and await store.api_keys_exist():
            raise ConfigBootstrapError(
                "API_KEY_SECRET is set neither in the database nor in the environment, but "
                "API keys issued under an earlier value exist; a new secret would invalidate "
                "every one of them. Restore the previous API_KEY_SECRET in the environment, or "
                f"with `{_set_command('API_KEY_SECRET', secret=True)}`, and restart."
            )
        generated.append(
            ConfigRow(
                key,
                secrets.token_urlsafe(_GENERATED_SECRET_BYTES),
                secret=True,
                source="generated",
            )
        )
    if not generated:
        return rows
    added = await store.insert_missing(generated, replace_reset=True)
    if added:
        logger.info("Generated %s into the database", ", ".join(sorted(added)))
    # Another worker may have won the race; re-read whichever value stuck.
    return await store.fetch_all()


async def _record_secrets(
    store: AppConfigStore,
) -> tuple[dict[str, ConfigRow], dict[str, ConfigRow]]:
    """Mark secret each stored row of a secret setting; return the rows and reset rows.

    The flag is one-way, so a setting that is secret today stays secret if what
    makes it one goes away: a row stored before its reference or its name
    counted as a credential's, whose reference is later dropped from the model
    registry, is never shown again.
    """
    rows, resets = await _read(store)
    entries = _build_entries(rows, resets)
    unmarked = sorted(
        key
        for key, stored in {**resets, **rows}.items()
        if not stored.secret and (entry := entries.get(key)) is not None and entry.secret
    )
    if not unmarked or not await store.mark_secret(unmarked):
        return rows, resets
    logger.info("Marked %s secret in the database", ", ".join(unmarked))
    return await _read(store)


def require_valid_environment() -> None:
    """Refuse to start on a configuration that is not valid once the database has been read.

    :func:`~serving.config.settings.get_settings` judges two things only here,
    called once the stored configuration is in force, instead of failing before
    the database could be read:

    - An environment value that is not valid on its own, left at its default,
      an application document its validator refuses included: a valid stored
      value for the setting applies, and the gateway starts with a warning;
      without one it must not.
    - The rules between settings: the configuration in force, stored values
      over the environment, must satisfy every one.

    Raises:
        ConfigBootstrapError: Naming each such setting or broken rule, what is
            wrong, and how to fix it.
    """
    unavailable_providers = {
        key: problem
        for key in ("EMAIL_PROVIDER", "SMS_PROVIDER")
        if (row := _STATE.rows.get(key)) is not None
        and (problem := _row_problem(key, row)) is not None
    }
    if unavailable_providers:
        listed = "; ".join(f"{key}: {problem}" for key, problem in unavailable_providers.items())
        raise ConfigBootstrapError(
            f"Stored delivery provider selection is not available ({listed}). "
            "Load its owning BACKEND_EXTENSIONS module, or correct the stored selection "
            "with `python -m serving.config.manage set`. The gateway will not switch "
            "delivery providers automatically."
        )
    unresolved: dict[str, str] = {}
    for name, problem in invalid_environment().items():
        key = registry.settings_env_name(name)
        if key in _STATE.applied_at_boot:
            logger.warning(
                "Ignoring %s from the environment, which is not valid (%s): the value "
                "stored in the database applies",
                key,
                problem,
            )
        else:
            unresolved[key] = problem
    # Extension fields, dynamically registered provider names and application
    # documents are outside Settings' schema. Apply the same DB-over-env rule to
    # their registry bounds and document validators.
    for key, entry in _STATE.entries.items():
        if (
            registry.extension_entry(key) is None
            and key not in ("EMAIL_PROVIDER", "SMS_PROVIDER")
            and entry.validator is None
        ):
            continue
        problem = _value_problem(entry, _environ_value(key, entry))
        if problem is None:
            continue
        if key in _STATE.effective and key not in _STATE.invalid:
            logger.warning(
                "Ignoring invalid %s from the environment (%s): the stored value applies",
                key,
                problem,
            )
        else:
            unresolved[key] = problem
    if not unresolved:
        _require_rules()
        return
    listed = "; ".join(f"{key}: {problem}" for key, problem in unresolved.items())
    remedy = "Fix or remove the variable"
    # Only a registered setting can be stored here; a runtime switch
    # (USER_AUTH_ENABLED, say) belongs to the Settings tab instead.
    storable = [key for key in unresolved if key in _STATE.entries]
    if _STATE.database_enabled and storable:
        first = storable[0]
        command = _set_command(first, secret=_STATE.entries[first].secret)
        remedy += f", or store a valid value with `{command}`"
        if not _STATE.loaded:
            remedy += " once the database can be reached"
    raise ConfigBootstrapError(
        "The environment holds settings that are not valid, and the database has no "
        f"valid value in their place ({listed}). {remedy}, then start the gateway again."
    )


def _require_rules() -> None:
    """Refuse to start on a configuration in force that breaks a rule between settings."""
    broken = get_settings().broken_rules()
    if not broken:
        return
    keys = sorted(
        {registry.settings_env_name(name) for fields in broken.values() for name in fields}
    )
    remedy = "Correct " + ", ".join(keys)
    storable = [key for key in keys if key in _STATE.entries]
    if _STATE.database_enabled and storable:
        remedy += (
            " (a value stored in the database wins over the environment; change it with "
            "`python -m serving.config.manage set`"
        )
        remedy += " once the database can be reached)" if not _STATE.loaded else ")"
    raise ConfigBootstrapError(
        "The configuration in force, from the database and the environment together, "
        f"breaks a rule between settings ({'; '.join(broken)}). {remedy}, then start the "
        "gateway again."
    )


def use_environment(*, database_enabled: bool) -> None:
    """Run on the environment alone: database-free, or the database was unreachable."""
    _STATE.database_enabled = database_enabled
    _STATE.discovered = _discover()
    _apply({}, boot=True)


def attach(store: AppConfigStore) -> None:
    """Use *store* (pool-backed) for refreshes and administrator writes."""
    _STATE.store = store


def attached_store() -> AppConfigStore | None:
    """Return the store :func:`attach` set, or ``None`` without a database."""
    return _STATE.store


async def refresh() -> None:
    """Re-read ``app_config`` and apply it when it changed."""
    store = _STATE.store
    if store is None:
        return
    async with _STATE.read_lock:
        read_started = time.monotonic()
        try:
            snapshot = await store.fetch_snapshot()
        except Exception:
            # Every live group keeps what it published; its currency is unknown.
            live.COORDINATOR.read_failed()
            raise
        rows, resets = _split(snapshot.rows)
        if not _STATE.loaded or rows != _STATE.rows or resets != _STATE.resets:
            _STATE.loaded = True
            _apply(rows, boot=False, resets=resets)
        else:
            # Runtime settings (signup, verification) feed the required rules.
            refresh_health()
        _remember(snapshot)
        # The snapshot in force is now confirmed current as of when this read
        # began.
        _STATE.read_at = read_started
        live.COORDINATOR.submit(snapshot)


async def _refresh_loop(interval_seconds: float) -> None:
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            await refresh()
        except Exception:
            logger.warning("Configuration refresh failed", exc_info=True)


def start_refresh(interval_seconds: float = REFRESH_INTERVAL_SECONDS) -> None:
    """Start re-reading ``app_config`` every *interval_seconds* (needs :func:`attach`)."""
    if _STATE.store is None:
        return
    task = _STATE.refresh_task
    if task is not None and not task.done():
        return
    _STATE.refresh_task = asyncio.create_task(_refresh_loop(interval_seconds))


async def stop_refresh() -> None:
    """Stop the refresh loop started by :func:`start_refresh`."""
    task, _STATE.refresh_task = _STATE.refresh_task, None
    if task is None:
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def _reload(store: AppConfigStore) -> None:
    """Re-read and apply, so a write takes effect in this process at once.

    Serialized with :func:`refresh` (``read_lock``): the snapshot is taken
    after the write committed and after any read applied before it, so it
    includes the write and undoes nothing newer.
    """
    async with _STATE.read_lock:
        read_started = time.monotonic()
        snapshot = await store.fetch_snapshot()
        rows, resets = _split(snapshot.rows)
        _STATE.loaded = True
        _apply(rows, boot=False, resets=resets)
        _remember(snapshot)
        _STATE.read_at = read_started
        # The write's own process applies it at once, groups included.
        live.COORDINATOR.submit(snapshot)


@contextlib.asynccontextmanager
async def command_line_session() -> AsyncIterator[None]:
    """Load the stored configuration for a command-line tool, on its own connection.

    Connects with the ``DB_*`` settings alone and loads read-only
    (``bootstrap=False``: no environment import, no generated secrets), so it
    works where startup refuses to, an invalid setting in the environment
    included. The connection serves :func:`update` and :func:`delete` until the
    block ends; what was loaded stays applied afterwards.
    """
    from serving.extensions import load_backend_extensions

    load_backend_extensions()
    connection = await connect(DatabaseSettings())
    try:
        store = AppConfigStore(connection)
        await load(store, bootstrap=False)
        attach(store)
        yield
    finally:
        _STATE.store = None
        await connection.close()


def reset_state() -> None:
    """Forget everything loaded and return to the environment (tests)."""
    global _STATE
    live.COORDINATOR.reset()
    # A test can publish a group's compatibility values without loading a store.
    if _STATE.generation == 0 and _STATE.store is None and not _STATE.managed:
        return
    task = _STATE.refresh_task
    if task is not None:
        # The loop the task ran on may already be closed.
        with contextlib.suppress(RuntimeError):
            task.cancel()
    _STATE = _State()
    logging_utils.setup_logging()
    _notify()


# --- administration ----------------------------------------------------------


def _entry_for(
    key: str, rows: Mapping[str, ConfigRow], resets: Mapping[str, ConfigRow] | None = None
) -> ConfigEntry | None:
    entry = _build_entries(rows, resets).get(key)
    return entry if entry is not None else registry.numbered_key_entry(key)


def _writable_entry(
    key: str, rows: Mapping[str, ConfigRow], resets: Mapping[str, ConfigRow]
) -> ConfigEntry:
    """Return the entry an administrator's write to *key* stores, a custom one for a new name.

    Raises:
        ConfigUpdateError: 403 for an environment-only name, 400 for a runtime
            setting or a name that is not well formed.
    """
    if registry.is_environment_only(key):
        raise ConfigUpdateError(
            403,
            f"{key} stays in the environment ({registry.ENVIRONMENT_ONLY[key]}) and cannot "
            "be set here.",
        )
    if registry.is_runtime_setting_name(key):
        raise ConfigUpdateError(400, f"{key}: change it on the Settings tab.")
    if registry.is_retired(key):
        raise ConfigUpdateError(
            400,
            f"{key} no longer controls anything ({registry.RETIRED_SETTINGS[key]}); "
            "it cannot be set.",
        )
    entry = _entry_for(key, rows, resets)
    if entry is not None:
        return entry
    if not registry.CUSTOM_KEY_RE.fullmatch(key):
        raise ConfigUpdateError(
            400, f"{key}: a name is an uppercase letter followed by A-Z, 0-9 or _."
        )
    reset = resets.get(key)
    return registry.custom_entry(key, secret=reset is not None and reset.secret)


def _immutable_reason(
    entry: ConfigEntry, rows: Mapping[str, ConfigRow], *, environment: bool = True
) -> str | None:
    """Return why an immutable entry can no longer change, if it cannot.

    Args:
        entry: The entry.
        rows: The stored values.
        environment: Count values from the environment, as a write must. The
            boot import judges the table alone: whether it already settles
            the entry, so that storing the environment's value would pin
            another one.
    """
    if not entry.immutable:
        return None

    def configured(key: str, key_entry: ConfigEntry | None) -> str:
        if environment:
            return _resolve(rows, key, key_entry) or ""
        row = rows.get(key)
        return row.value if row is not None else ""

    if configured(entry.key, entry).strip():
        return f"{entry.key} is already set and cannot be changed."
    fallback = entry.fallback_key
    if fallback and configured(fallback, registry.static_entry(fallback)).strip():
        return (
            f"{entry.key} cannot be set: the gateway already uses {fallback} in its place, "
            "and records depend on that value."
        )
    return None


def parse_text_value(key: str, text: str) -> Any:
    """Convert command-line text to the JSON value :func:`update` takes for *key*.

    A boolean is spelled as ``Settings`` spells one (``true``/``false``,
    ``1``/``0``, ``yes``/``no``, ``on``/``off``); a number as a number; anything
    else, including a name the registry does not know, stays text.

    Raises:
        ConfigUpdateError: 400 when *text* is not of the setting's type.
    """
    entry = _STATE.entries.get(key) or registry.numbered_key_entry(key)
    if entry is None or entry.type in ("str", "text", "list"):
        return text
    try:
        if entry.type == "bool":
            return _parse_bool(text)
        if entry.type == "int":
            return int(text.strip())
        return float(text.strip())
    except ValueError:
        noun = {"bool": "true or false", "int": "an integer", "float": "a number"}[entry.type]
        raise ConfigUpdateError(400, f"{key}: must be {noun}.") from None


def _stored_form(entry: ConfigEntry, value: Any) -> str:
    """Convert a JSON value from the admin API to the stored string form."""
    key = entry.key
    if value is None:
        raise ConfigUpdateError(400, f"{key}: a value is required; reset the setting to clear it.")
    if entry.type == "bool":
        if not isinstance(value, bool):
            raise ConfigUpdateError(400, f"{key}: must be true or false.")
        if entry.flag:
            return "1" if value else "0"
        return "true" if value else "false"
    if entry.type in ("int", "float"):
        # bool is an int to Python, and must not pass as one here.
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            noun = "an integer" if entry.type == "int" else "a number"
            raise ConfigUpdateError(400, f"{key}: must be {noun}.")
        if not math.isfinite(value):
            raise ConfigUpdateError(400, f"{key}: must be a finite number.")
        if entry.type == "int":
            if isinstance(value, float) and not value.is_integer():
                raise ConfigUpdateError(400, f"{key}: must be an integer.")
            value = int(value)
        raw = str(value)
    elif isinstance(value, str):
        raw = value
    else:
        raise ConfigUpdateError(400, f"{key}: must be a string.")
    problem = (
        _value_problem(entry, raw) or _cookie_problem(key, raw) or _catalog_entry_problem(key, raw)
    )
    if problem:
        raise ConfigUpdateError(400, f"{key}: {problem}.")
    return raw


@dataclass(frozen=True)
class _Damage:
    """How a write would leave the configuration in force worse than it is."""

    #: The written setting to name.
    key: str
    #: What would go wrong.
    reasons: tuple[str, ...]
    #: The other settings to change with it, if that is the remedy.
    others: tuple[str, ...] = ()

    def saving(self) -> str:
        """Describe it for a save: ``KEY: reason``, the admin API's form."""
        detail = f"{self.key}: {'; '.join(self.reasons)}"
        if self.others:
            detail += f"; change {', '.join(self.others)} in the same save"
        return detail

    def resetting(self) -> str:
        """Describe it for a reset of :attr:`key`."""
        detail = f"{self.key} cannot be reset: {'; '.join(self.reasons)}"
        if self.others:
            detail += f"; change {', '.join(self.others)} first"
        return detail


#: The alert-history API reads these two lists together.
_HISTORY_LISTS = ("ALERT_HISTORY_READ_CREDENTIALS", "ALERT_HISTORY_WRITER_CREDENTIALS")


def _history_lists_clash(rows: Mapping[str, ConfigRow]) -> bool:
    """Whether the alert-history lists, each valid by itself, share an id or a hash."""
    from serving.servers.routers.alert_history_auth import parse_readers, parse_writers
    from serving.servers.routers.digest_credentials import require_distinct

    readers, writers = (
        _resolve(rows, key, registry.static_entry(key)) or "" for key in _HISTORY_LISTS
    )
    try:
        credentials = (*parse_readers(readers), *parse_writers(writers))
    except ValueError:
        return False  # The list that does not parse is judged by itself.
    try:
        require_distinct(credentials)
    except ValueError:
        return True
    return False


def _damage(
    rows: Mapping[str, ConfigRow], after: Mapping[str, ConfigRow], written: Sequence[str]
) -> _Damage | None:
    """Return how replacing *rows* with *after* would leave the configuration in force worse.

    Both are judged as the overlay applies them (:func:`_in_force`), so a write
    is refused exactly when what it puts in force would be worse than what is
    in force now, and a value or rule that is already wrong never blocks an
    unrelated change. Worse is any of:

    - a written value that cannot apply;
    - a written alert-history list with an id or a hash of the other list, which
      would refuse every token of both;
    - a stored value that applies now and would not;
    - an environment value that applies now and would be set aside, because
      it breaks a rule with a written value;
    - a rule between settings broken that holds now;
    - an environment value that is not valid back in force (a reset of the
      stored value that replaces it).

    Args:
        rows: The table as it is.
        after: The table as the write would leave it.
        written: The keys the write stores or resets, in the request's order.
    """
    entries = _build_entries(rows)
    for key in written:
        entry = entries.get(key)
        if entry is None or (
            registry.extension_entry(key) is None
            and key not in ("EMAIL_PROVIDER", "SMS_PROVIDER")
            and entry.validator is None
        ):
            continue
        problem = _value_problem(entry, _resolve(after, key, entry))
        if problem and not _value_problem(entry, _resolve(rows, key, entry)):
            if entry.validator is not None and key not in after:
                # A reset puts the environment's document back in force, which
                # startup refuses (require_valid_environment).
                problem = (
                    f"its environment value is not valid ({problem}); correct or remove the "
                    "variable first"
                )
            return _Damage(key, (problem,))
    for key, other in (_HISTORY_LISTS, _HISTORY_LISTS[::-1]):
        if key in written and _history_lists_clash(after):
            return _Damage(
                key,
                (f"an id or hash in it is also in {other}, so every token would be refused",),
            )
    # Only the complete proposed snapshot can decide which strategy owns
    # inherited router_params. This covers saves, resets and backup restores.
    if {"MODEL_CATALOG", "ROUTING_POLICY", "ENABLE_ROUTEWISE"}.intersection(written):
        catalog = _document_entry("MODEL_CATALOG")
        raw = _resolve(after, "MODEL_CATALOG", catalog)
        problem = _catalog_entry_problem("MODEL_CATALOG", raw, after)
        if problem and (
            "MODEL_CATALOG" in written
            or problem != _catalog_entry_problem("MODEL_CATALOG", raw, rows)
        ):
            return _Damage("MODEL_CATALOG", (problem,))
        if "MODEL_CATALOG" in written:
            from serving.config.documents import catalog_price_problem

            # A bad price already stored keeps serving and may stay; no write adds one.
            problem = catalog_price_problem(raw, _resolve(rows, "MODEL_CATALOG", catalog))
            if problem:
                return _Damage("MODEL_CATALOG", (problem,))
    if not any(
        (entry := registry.static_entry(key)) is not None and entry.field is not None
        for key in written
    ):
        return None
    stored_now = _stored_settings(rows, _build_entries(rows))
    now = _in_force(stored_now)
    then = _in_force(_stored_settings(after, _build_entries(after)))

    def involved(keys: Iterable[str]) -> str:
        """The written key a rule ties, else the first written key."""
        return next((key for key in written if key in keys), written[0])

    for key in written:
        if key in then.refused:
            return _Damage(key, (then.refused[key],))
    if then.settings is None:
        if now.settings is None:
            return None
        return _Damage(written[0], ("the environment does not validate without it",))
    blamed: str | None = None
    reasons: list[str] = []
    others: list[str] = []
    knocked_out = [
        key
        for key in then.refused
        if key in stored_now and key not in now.refused and key not in written
    ]
    for key in knocked_out:
        reason = then.refused[key]
        blamed = blamed or involved(then.rules.get(reason, ()))
        reasons.append(reason)
        others.append(key)
    for key, rule in then.overridden.items():
        if key in now.overridden:
            continue
        blamed = blamed or involved(then.rules.get(rule, ()))
        reasons.append(rule)
        others.append(key)
    for rule, keys in then.broken.items():
        if rule in now.broken:
            continue
        blamed = blamed or involved(keys)
        reasons.append(rule)
        others.extend(key for key in keys if key not in written)
    if blamed is not None:
        return _Damage(blamed, tuple(dict.fromkeys(reasons)), tuple(dict.fromkeys(others)))
    for key, problem in then.set_aside.items():
        if key not in now.set_aside:
            return _Damage(
                key,
                (
                    f"its environment value is not valid ({problem}); correct or remove the "
                    "variable first",
                ),
            )
    return None


async def _writable_store() -> AppConfigStore:
    store = _STATE.store
    if store is None:
        raise ConfigUpdateError(
            503, "Configuration storage is unavailable: the database is not connected."
        )
    return store


#: Database errors after which the whole write transaction is safe to retry.
_RETRYABLE_WRITE_ERRORS = (
    asyncpg.exceptions.DeadlockDetectedError,
    asyncpg.exceptions.SerializationError,
)


def _conflict(exc: revisions.VersionConflict) -> ConfigUpdateError:
    current = exc.current
    where = f" (now {current.epoch}, revision {current.revision})" if current else ""
    return ConfigUpdateError(
        409,
        f"The configuration changed since it was loaded{where}. Reload it and apply your "
        "change again.",
        current_version=current,
    )


async def _transact(
    store: AppConfigStore,
    expected: revisions.SourceVersion | None,
    body: Callable[[AppConfigStore], Awaitable[_T]],
) -> tuple[_T, revisions.SourceVersion | None]:
    """Run *body* in a write transaction, retried on a deadlock; return its result and version.

    A version conflict is never retried: the caller's change was made against
    a configuration that has moved on, and overwriting it is the caller's
    decision. Neither is a refusal from *body*.
    """
    for attempt in range(_WRITE_ATTEMPTS):
        try:
            async with store.transaction(expected=expected) as transaction:
                result = await body(transaction)
                version = await transaction.current_version()
            return result, version
        except revisions.VersionConflict as exc:
            raise _conflict(exc) from None
        except _RETRYABLE_WRITE_ERRORS as exc:
            if attempt == _WRITE_ATTEMPTS - 1:
                raise
            logger.warning(
                "Configuration write aborted by the database (%s); retrying (%d/%d)",
                type(exc).__name__,
                attempt + 2,
                _WRITE_ATTEMPTS,
            )
            await asyncio.sleep(0.05 * (attempt + 1))
    raise AssertionError("unreachable")


async def _validate_managed_targets(
    transaction: AppConfigStore,
    target: Mapping[str, ConfigRow],
    changed: Iterable[str],
    updated_by: str,
) -> None:
    # A catalog destination may be a whole-value ${SETTING} reference. Check
    # the proposed snapshot even when only the referenced URL has changed.
    raw = _resolve(target, "MODEL_CATALOG", _document_entry("MODEL_CATALOG")) or ""
    if not any(key == "MODEL_CATALOG" or "${" + key + "}" in raw for key in changed):
        return
    from serving.config.nimbus_catalog import validate_catalog_write

    try:
        await validate_catalog_write(transaction, raw, updated_by=updated_by, target=target)
    except ValueError as exc:
        raise ConfigUpdateError(422, str(exc)) from exc


async def update(
    values: Mapping[str, Any],
    new_secrets: Mapping[str, bool] | None = None,
    *,
    updated_by: str,
    expected_version: revisions.SourceVersion | None = None,
    before_commit: Callable[[AppConfigStore], Awaitable[None]] | None = None,
    on_commit: Callable[[], None] | None = None,
) -> list[ConfigChange]:
    """Validate and store a batch of values and secret flags, then apply it.

    Args:
        values: Setting name to its JSON value: a boolean for ``bool``, a number
            for ``int``/``float``, a string otherwise.
        new_secrets: Keys to mark secret. Only ``True`` counts: a secret is
            never made public again, so ``False`` changes nothing. Honored for
            custom, discovered and numbered keys; a built-in setting keeps the
            registry's flag. A key named here but not in *values* keeps its
            value and has only its flag set, which needs a stored row (a value
            or a reset). A custom variable is secret anyway when its name
            looks like a credential's.
        updated_by: Identity of the administrator.
        expected_version: Store nothing unless the source is still at this
            version (the console's ``If-Match``). ``None``, the older
            clients' form, keeps last-write-wins.
        before_commit: Awaited inside the transaction, after the writes; an
            error rolls them back.
        on_commit: Called once the transaction has committed.

    Returns:
        One change per stored value or flag, for the audit log, each carrying
        the version the write committed.

    Raises:
        ConfigUpdateError: 400 for an invalid value, for a batch that would
            leave the configuration in force worse (another stored value that
            could no longer apply, a rule between settings broken), or for a
            flag alone on a key with no stored row or on a built-in setting
            the registry keeps public; 403 for an environment-only name, 409
            for an immutable setting already set or a version conflict, 503
            without a database. Nothing is stored when any of it fails.
    """
    flags = new_secrets or {}
    marking = [key for key, flag in flags.items() if flag]
    if not values and not marking:
        return []
    store = await _writable_store()

    async def body(transaction: AppConfigStore) -> list[ConfigChange]:
        rows, resets = await _read(transaction)
        pending: list[ConfigRow] = []
        changes: list[ConfigChange] = []
        for key, value in values.items():
            entry = _writable_entry(key, rows, resets)
            reason = _immutable_reason(entry, rows)
            if reason is not None:
                raise ConfigUpdateError(409, reason)
            raw = _stored_form(entry, value)
            # entry.secret already holds the stored flag; a write only adds one.
            marked = key in marking and not entry.secret and entry.origin != "static"
            secret = entry.secret or marked
            pending.append(
                ConfigRow(key, raw, secret=secret, source="admin", updated_by=updated_by)
            )
            old_raw = _resolve(rows, key, entry)
            # The audit log withholds what a backup withholds (_is_secret_row):
            # a row marked secret, and a document its validator refuses, which
            # can carry a credential inline (a hand-edited row, one stored
            # before the validator existed, or the environment's in its place).
            withheld = (
                secret or (key in rows and rows[key].secret) or _invalid_document(entry, old_raw)
            )
            changes.append(
                ConfigChange(
                    key,
                    withheld,
                    old_value=None if withheld else _typed(entry, old_raw),
                    new_value=None if withheld else _typed(entry, raw),
                    marked_secret=marked,
                )
            )
        flagged: list[str] = []
        for key in marking:
            if key in values:
                continue
            entry = _writable_entry(key, rows, resets)
            if entry.secret:
                continue
            if entry.origin == "static":
                raise ConfigUpdateError(
                    400, f"{key}: a built-in setting keeps the registry's secret flag."
                )
            if key not in rows and key not in resets:
                raise ConfigUpdateError(
                    400,
                    f"{key} has no stored value to protect yet: set a value and mark it secret "
                    "in the same save.",
                )
            flagged.append(key)
            changes.append(ConfigChange(key, True, marked_secret=True, flag_only=True))
        target = {**rows, **{row.key: row for row in pending}}
        damage = _damage(rows, target, list(values))
        if damage is not None:
            raise ConfigUpdateError(400, damage.saving())
        if pending:
            await _validate_managed_targets(transaction, target, values, updated_by)
            await transaction.write(pending)
        if flagged:
            await transaction.mark_secret(flagged)
        if before_commit is not None:
            await before_commit(transaction)
        return changes

    changes, version = await _transact(store, expected_version, body)
    if on_commit is not None:
        on_commit()
    await _reload(store)
    return [replace(change, version=version) for change in changes]


async def delete(
    key: str,
    *,
    updated_by: str,
    expected_version: revisions.SourceVersion | None = None,
) -> ConfigChange:
    """Reset *key*: it follows the environment, then its default, from now on.

    The stored value is replaced by a reset row, which keeps the next boot from
    importing the environment value as if it had been set here, so a later
    change to the environment still applies. A custom variable is removed, and
    so is the row of a retired setting (``RETIRED_SETTINGS``).

    Raises:
        ConfigUpdateError: 403 for an environment-only name, 409 for an
            immutable setting, a generated secret with nothing to fall back
            to, or a reset that would leave the configuration in force worse
            (a stored value that depends on this one, an environment value that
            is not valid) or a version conflict (*expected_version*, as for
            :func:`update`), 404 when nothing is stored, 503 without a
            database.
    """
    if registry.is_environment_only(key):
        raise ConfigUpdateError(
            403, f"{key} stays in the environment ({registry.ENVIRONMENT_ONLY[key]})."
        )
    store = await _writable_store()

    async def body(transaction: AppConfigStore) -> ConfigChange:
        rows, resets = await _read(transaction)
        entries = _build_entries(rows, resets)
        if registry.is_retired(key):
            # Nothing reads it any more; only an administrator removes what an
            # earlier version stored.
            row, reset = rows.get(key), resets.get(key)
            if row is None and reset is None:
                raise ConfigUpdateError(404, f"{key} has no stored value.")
            secret = (row is not None and _is_secret_row(key, row, entries)) or (
                reset is not None and reset.secret
            )
            change = ConfigChange(
                key, secret, old_value=None if secret or row is None else row.value
            )
            await transaction.delete(key)
        else:
            entry = _entry_for(key, rows, resets)
            if entry is not None and entry.immutable:
                raise ConfigUpdateError(409, f"{key} cannot be changed.")
            row = rows.get(key)
            if row is None or entry is None:
                raise ConfigUpdateError(404, f"{key} has no stored value.")
            if entry.generated and not (_environ_value(key, entry) or "").strip():
                raise ConfigUpdateError(
                    409, f"{key} has no environment value to fall back to; replace it instead."
                )
            secret = entry.secret or row.secret
            remaining = {name: stored for name, stored in rows.items() if name != key}
            damage = _damage(rows, remaining, [key])
            if damage is not None:
                raise ConfigUpdateError(409, damage.resetting())
            new_raw = _resolve(remaining, key, entry)
            await _validate_managed_targets(transaction, remaining, [key], updated_by)
            # As for update: neither a secret row's value nor a document its
            # validator refuses (the stored one, or the environment's that the
            # reset puts back) reaches the audit log.
            withheld = _is_secret_row(key, row, entries) or _invalid_document(entry, new_raw)
            change = ConfigChange(
                key,
                withheld,
                old_value=None if withheld else _typed(entry, row.value),
                new_value=None if withheld else _typed(entry, new_raw),
            )
            if entry.origin == "custom":
                await transaction.delete(key)
            else:
                await transaction.reset(key, secret=secret, updated_by=updated_by)
        return change

    change, version = await _transact(store, expected_version, body)
    await _reload(store)
    logger.info("Configuration %s reset by %s", key, updated_by)
    return replace(change, version=version)


def describe(*, offered_only: bool = False) -> dict[str, Any]:
    """Return every entry as the admin API shows it; secrets carry no value.

    ``offered_only`` leaves out the entries the console does not offer
    (:func:`~serving.config.app_config_registry.is_offered`), except one that
    needs the administrator: missing, refused, or waiting for a restart.
    """
    from serving.config.documents import KEY_KINDS, withhold_inline_cookies

    state = _STATE
    folded_env = _folded_environ()
    health = refresh_health(folded_env=folded_env)
    context = _requirement_context()
    missing = set(health.missing)
    pending = set(health.pending_restart)
    entries: list[dict[str, Any]] = []
    for key, entry in state.entries.items():
        row = state.rows.get(key)
        refusal = _refusal(key, entry)
        raw, source = _in_force_raw(key, entry, refusal=refusal, folded_env=folded_env)
        invalid = refusal or (
            _catalog_entry_problem(key, raw, state.rows) if source != "default" else None
        )
        if (
            key == "MODEL_CATALOG"
            and source != "default"
            and state.router_failures
            and not pending.intersection({"MODEL_CATALOG", "ROUTING_POLICY", "ENABLE_ROUTEWISE"})
        ):
            failures = [
                message
                for model_id, message in state.router_failures.items()
                if f"model {model_id!r}" not in (invalid or "")
            ]
            invalid = "; ".join(filter(None, [invalid, *failures[:_REASONS_SHOWN]]))
        if offered_only and not (
            registry.is_offered(entry) or invalid or key in missing or key in pending
        ):
            continue
        # A reset row stores no value but still records who reset the setting
        # and when; the console offers "Mark as secret" on it by that stamp.
        stamped = row if row is not None else state.resets.get(key)
        environ_value = _environ_value(key, entry, folded_env=folded_env)
        secret = entry.secret or (row is not None and row.secret)
        # A cookie a document holds inline is a credential the page never gets.
        shown = withhold_inline_cookies(key, raw) if raw and key in KEY_KINDS else raw
        entries.append(
            {
                "key": key,
                "category": entry.category,
                "description": entry.description,
                "type": entry.type,
                "secret": secret,
                "required": entry.is_required(context),
                "missing": key in missing,
                "is_set": bool(raw and raw.strip()),
                "value": None if secret else _typed(entry, shown),
                "default": None if secret else _typed(entry, entry.default),
                "source": source,
                "restart_required": entry.restart_required,
                "pending_restart": key in pending,
                # Only a stored row in force overrides the environment. Compared
                # as typed values: an environment "1" and a stored "true" are
                # the same setting, not one overriding the other.
                "environment_ignored": source == "database"
                and bool(environ_value and environ_value.strip())
                and _comparable(entry, environ_value) != _comparable(entry, raw),
                "immutable": entry.immutable,
                # Immutable and already settled: no value can be stored now.
                "locked": _immutable_reason(entry, state.rows) is not None,
                "setup": entry.setup,
                "choices": list(entry.choices),
                "case_sensitive": entry.case_sensitive,
                "applies_when": (
                    {"key": entry.applies_when.key, "values": list(entry.applies_when.values)}
                    if entry.applies_when is not None
                    else None
                ),
                "one_time": registry.is_one_time(entry),
                "origin": entry.origin,
                "custom": entry.origin == "custom",
                "invalid": invalid,
                "used_by": list(entry.used_by),
                "security_relevant": _security_relevant_entry(key, entry),
                # A JSON object, which the console edits one value at a time.
                "document": key in KEY_KINDS,
                "updated_at": stamped.updated_at if stamped is not None else None,
                "updated_by": stamped.updated_by if stamped is not None else None,
                "group": registry.managed_group(key),
                "apply_mode": registry.apply_mode(entry, group_managed=_group_managed(key)),
            }
        )
    return {
        "categories": [
            {"id": category.id, "label": category.label, "description": category.description}
            for category in registry.CATEGORIES
        ],
        "entries": entries,
        "missing": list(health.missing),
        "pending_restart": list(health.pending_restart),
        "source_version": state.version.as_dict() if state.version is not None else None,
        "groups": [
            {
                "name": name,
                "state": group.status.state,
                "managed": group.owns(state.contracts),
            }
            for name, group in live.COORDINATOR.groups.items()
        ],
    }


def entry(key: str) -> ConfigEntry | None:
    """Return *key*'s entry as this process last read the configuration, if it has one."""
    return _STATE.entries.get(key) or registry.numbered_key_entry(key)


#: Categories every setting of which is security-relevant (:func:`security_relevant`).
#: The two that hold the application documents are among them: the model catalog
#: and the routing policy say where requests go, the single sign-on providers who
#: may sign in. So is sign-up: who hears about new accounts, and the per-address
#: limits and captcha that hold back mass registration.
SECURITY_CATEGORIES: frozenset[str] = frozenset(
    {"security", "network", "phone", "privacy", "models", "application", "signup"}
)

#: Security-relevant settings outside :data:`SECURITY_CATEGORIES`: where mail goes
#: and where users are told to write, the identity issuer's keys and redirects,
#: which applications may be handed an API key on a user's account and which
#: models are reserved for them, private batch webhook targets and who may
#: submit batches, request content storage, whether alerts are sent at all, and
#: the request body limit.
SECURITY_SETTING_KEYS: frozenset[str] = frozenset(
    {
        "EMAIL_PROVIDER",
        "SMTP_HOST",
        "SMTP_PORT",
        "SMTP_USER",
        "CLOUDFLARE_ACCOUNT_ID",
        "SMTP_FROM_EMAIL",
        "SITE_SUPPORT_EMAIL",
        "IDENTITY_ISSUER",
        "IDENTITY_ALLOWED_REDIRECTS",
        "API_KEY_AUTHORIZATION_CALLBACKS",
        "API_KEY_AUTHORIZATION_RESERVED_MODELS",
        "API_KEY_AUTHORIZATION_APPLICATION_SECRETS",
        "API_KEY_AUTHORIZATION_ACCOUNT_APPLICATIONS",
        "API_KEY_AUTHORIZATION_ACCOUNTS_PER_HOUR",
        "IDENTITY_JWT_RETIRING_PUBLIC_KEYS",
        "BATCH_WEBHOOK_ALLOW_PRIVATE_TARGETS",
        "BATCH_MIN_ROLE",
        "DB_STORE_FULL_CONTENT",
        "ALERTS_ENABLED",
        "REQUEST_MAX_BODY_MB",
    }
)


def security_relevant(key: str) -> bool:
    """Whether changing *key* needs the signed-in administrator's confirmation and password.

    What signs and encrypts, who administers and who may sign in, how fast
    accounts may be registered, which networks are trusted, where the gateway
    sends requests, credentials, mail and users, what it stores and whether it
    reports trouble: every secret, every setting of
    :data:`SECURITY_CATEGORIES`, every variable a configuration file
    references or an administrator adds, every ``*_URL`` setting and the keys in
    :data:`SECURITY_SETTING_KEYS`. A name with no entry is a variable a change
    would add, which a configuration file reads. A configuration restore lists
    a change to any of them for confirmation, and ``PATCH /admin/config`` and
    ``DELETE /admin/config/{key}`` ask for the password before they store one.
    """
    return _security_relevant_entry(key, entry(key))


def _security_relevant_entry(key: str, setting: ConfigEntry | None) -> bool:
    if setting is None:
        return True
    return (
        setting.secret
        or setting.category in SECURITY_CATEGORIES
        or setting.origin != "static"
        or key in SECURITY_SETTING_KEYS
        or (key.startswith("IDENTITY_") and key.endswith("_REDIRECTS"))
        or key.endswith("_URL")
    )


def source_version() -> revisions.SourceVersion | None:
    """Return the source version of the configuration this process last read."""
    return _STATE.version


def last_snapshot() -> revisions.SourceSnapshot | None:
    """Return the snapshot this process last read, for a live group starting up."""
    return _STATE.snapshot


_VALID_ROW_SOURCES = frozenset({"admin", "setup", "env_import", "generated", RESET_SOURCE})


def _is_secret_row(key: str, row: ConfigRow, entries: Mapping[str, ConfigEntry]) -> bool:
    """Whether *row*'s value is a secret: as :func:`describe` decides, or by its name."""
    entry = entries.get(key) or registry.numbered_key_entry(key)
    if entry is not None:
        return entry.secret or row.secret or _invalid_document(entry, row.value)
    # A retired setting has no entry; its row's flag and its name decide.
    return row.secret or registry.is_secret_name(key)


def _invalid_document(entry: ConfigEntry, raw: str | None) -> bool:
    """Whether *raw* is a document no write would store, which may carry a credential inline.

    One its validator refuses, one that holds a cookie inline
    (:func:`_inline_cookies`), or a catalog with an invalid model entry.
    """
    return entry.validator is not None and (
        _value_problem(entry, raw) is not None
        or bool(_inline_cookies(entry.key, raw))
        or _catalog_entry_problem(entry.key, raw) is not None
    )


async def export_rows(*, include_secret_values: bool = False) -> list[dict[str, Any]]:
    """Return every stored ``app_config`` row, reset rows included.

    A secret's value -- a row marked secret, or a setting its entry or its name
    makes one -- is ``None`` unless *include_secret_values*, so a backup names
    the secret without carrying it; ``is_set`` says whether a value is stored
    either way. A reset row stores no value, so it has none to withhold.
    """
    store = await _writable_store()
    fetched = await store.fetch_all(include_reset=True)
    rows, resets = _split(fetched)
    entries = _build_entries(rows, resets)
    exported: list[dict[str, Any]] = []
    for key, row in sorted(fetched.items()):
        reset = row.source == RESET_SOURCE
        value = "" if reset else row.value
        secret = _is_secret_row(key, row, entries)
        withheld = secret and not reset and not include_secret_values
        exported.append(
            {
                "key": key,
                "value": None if withheld else value,
                "secret": secret,
                "source": row.source if row.source in _VALID_ROW_SOURCES else "admin",
                "is_set": bool(value.strip()),
            }
        )
    return exported


@dataclass(frozen=True)
class RestoreSummary:
    """What restoring a backup's ``app_config`` rows does, key by key; never a value."""

    #: Keys whose stored value the restore changes, adds, resets or removes.
    changed: tuple[str, ...] = ()
    #: Immutable keys whose existing value was kept over the backup's.
    preserved_immutable: tuple[str, ...] = ()
    #: Secrets the backup withheld that this deployment has no value for: they
    #: stay unset, following the environment or their default.
    not_restored: tuple[str, ...] = ()


class RestoreNotLoaded(Exception):
    """A restore committed, but this process could not read the configuration back.

    The restored rows are stored: the next periodic refresh (within
    :data:`REFRESH_INTERVAL_SECONDS`), or a restart, applies them here; every
    other process applies them on its own refresh as usual.
    """

    def __init__(self, summary: RestoreSummary, cause: Exception) -> None:
        super().__init__(f"the restore committed; reading it back failed ({type(cause).__name__})")
        #: What the committed restore changed, kept and could not restore.
        self.summary = summary
        self.cause = cause


@dataclass(frozen=True)
class _RestorePlan:
    target_rows: dict[str, ConfigRow]
    target_resets: dict[str, ConfigRow]
    to_delete: frozenset[str]
    summary: RestoreSummary
    #: Rows in force after the restore that it leaves exactly as they are.
    untouched: frozenset[str] = frozenset()


def _kept_unless_named(key: str) -> bool:
    """Whether a restore keeps *key*'s stored row when the backup does not name it.

    The application documents, and the ``CATALOG_SECRET_*`` credentials the
    upgrade lifted out of the catalog: a backup taken before the upgrade has
    neither, and restoring it must not delete the catalog. Removing one is an
    administrator's explicit reset, never a side effect of a restore.
    """
    from serving.config.documents import KEY_KINDS

    return key in KEY_KINDS or key.startswith("CATALOG_SECRET_")


def _plan_restore(
    items: Sequence[Mapping[str, Any]],
    current_rows: Mapping[str, ConfigRow],
    current_resets: Mapping[str, ConfigRow],
    *,
    api_keys_exist: bool,
    updated_by: str,
) -> _RestorePlan:
    """Decide what restoring *items* over the stored rows writes, and check it.

    An application document or a ``CATALOG_SECRET_*`` setting the backup does
    not name is kept as it is (:func:`_kept_unless_named`).

    Raises:
        ConfigUpdateError: 400 for an invalid entry, or for a result that would
            leave the configuration in force worse; 403 for an
            environment-only name.
    """
    from serving.config.documents import KEY_KINDS

    preserved_immutable: set[str] = set()
    not_restored: set[str] = set()
    seen_keys: set[str] = set()
    target_rows: dict[str, ConfigRow] = {}
    target_resets: dict[str, ConfigRow] = {}

    for item in items:
        key = str(item.get("key") or "").strip()
        if not key:
            raise ConfigUpdateError(400, "app_config entry key must not be blank.")
        if key in seen_keys:
            raise ConfigUpdateError(400, f"{key}: duplicate entry in backup.")
        seen_keys.add(key)
        if registry.is_retired(key):
            # Nothing reads it; the deployment's own row or reset marker
            # is left exactly as it is (see ``to_delete`` below).
            continue

        entry = _writable_entry(key, current_rows, current_resets)
        raw_source = str(item.get("source") or "admin").strip()
        if raw_source not in _VALID_ROW_SOURCES:
            raise ConfigUpdateError(400, f"{key}: invalid source {raw_source!r}.")
        raw_val = item.get("value")
        secret_flag = bool(item.get("secret", False))
        if raw_val is None and raw_source != RESET_SOURCE:
            if not (secret_flag or entry.secret):
                raise ConfigUpdateError(400, f"{key}: value must be a string.")
            # A backup taken without secret values names the secret only:
            # keep whatever this deployment has, never blank it.
            if key in current_rows:
                target_rows[key] = current_rows[key]
            elif key in current_resets:
                target_resets[key] = current_resets[key]
            else:
                not_restored.add(key)
            continue
        raw = "" if raw_val is None else str(raw_val)
        if key in KEY_KINDS:
            # A backup marks a document secret only to withhold a credential
            # it held inline (_is_secret_row): no document is a secret setting.
            # The value restored here holds none, or the check below refuses
            # it, and a row's flag is one-way: carried over, the mark would keep
            # the document off the Settings tab and every later ordinary backup
            # for good. A row already marked here stays marked.
            secret_flag = False
        prior_secret = (key in current_rows and current_rows[key].secret) or (
            key in current_resets and current_resets[key].secret
        )
        effective_secret = entry.secret or secret_flag or prior_secret

        if raw_source == RESET_SOURCE:
            if entry.origin == "custom":
                continue
            if entry.immutable:
                existing = current_rows.get(key)
                if existing is not None:
                    target_rows[key] = existing
                    preserved_immutable.add(key)
                continue
            if entry.generated and not (_environ_value(key, entry) or "").strip():
                existing = current_rows.get(key)
                if existing is not None:
                    target_rows[key] = existing
                continue
            target_resets[key] = ConfigRow(
                key,
                "",
                secret=effective_secret,
                source=RESET_SOURCE,
                updated_by=updated_by,
            )
            continue

        if entry.type in ("bool", "int", "float"):
            parsed = parse_text_value(key, raw)
            raw = _stored_form(entry, parsed)
        else:
            problem = (
                _value_problem(entry, raw)
                or _cookie_problem(key, raw)
                or _catalog_entry_problem(key, raw)
            )
            if problem:
                raise ConfigUpdateError(400, f"{key}: {problem}.")

        if entry.immutable:
            current_effective = (_resolve(current_rows, key, entry) or "").strip()
            existing_row = current_rows.get(key)
            if current_effective and current_effective == raw.strip():
                if existing_row is not None:
                    target_rows[key] = existing_row
                else:
                    target_rows[key] = ConfigRow(
                        key,
                        raw,
                        secret=True,
                        source=raw_source,
                        updated_by=updated_by,
                    )
                continue
            if _immutable_reason(entry, current_rows) is not None:
                can_replace_fresh_generated = (
                    key == "API_KEY_SECRET"
                    and existing_row is not None
                    and existing_row.source == "generated"
                    and not (_environ_value(key, entry) or "").strip()
                    and not api_keys_exist
                )
                if not can_replace_fresh_generated:
                    if existing_row is not None:
                        target_rows[key] = existing_row
                    preserved_immutable.add(key)
                    continue

        target_rows[key] = ConfigRow(
            key,
            raw,
            secret=effective_secret,
            source=raw_source,
            updated_by=updated_by,
        )

    # Never drop an already-settled immutable row or a generated secret that
    # has no environment fallback when the backup omitted it, nor what a backup
    # from before the application documents could not name (_kept_unless_named).
    all_entries = _build_entries(current_rows, current_resets)
    untouched = frozenset(
        key
        for key in (*current_rows, *current_resets)
        if key not in seen_keys and _kept_unless_named(key)
    )
    target_rows.update((key, current_rows[key]) for key in untouched if key in current_rows)
    target_resets.update((key, current_resets[key]) for key in untouched if key in current_resets)
    for key, existing_row in current_rows.items():
        if key in target_rows or key in target_resets:
            continue
        entry = all_entries.get(key)
        if entry is None:
            continue
        if entry.immutable and (existing_row.value or "").strip():
            target_rows[key] = existing_row
            preserved_immutable.add(key)
        elif entry.generated and not (_environ_value(key, entry) or "").strip():
            target_rows[key] = existing_row

    # A row kept as it is was not written: a problem it already has does not
    # refuse the rest of the backup.
    written_keys = [
        key
        for key in dict.fromkeys([*target_rows, *target_resets, *current_rows])
        if key not in current_rows or target_rows.get(key) is not current_rows[key]
    ]
    if written_keys:
        damage = _damage(current_rows, target_rows, written_keys)
        if damage is not None:
            raise ConfigUpdateError(400, damage.saving())

    # A retired setting's row or reset marker (with its secret flag) is
    # never touched: a rollback to the version that reads it depends on
    # it, and a lost reset marker would let that version's boot import the
    # environment value and freeze it.
    to_delete = frozenset(
        key
        for key in (set(current_rows) | set(current_resets))
        - (set(target_rows) | set(target_resets))
        if not registry.is_retired(key)
    )
    changed = set(to_delete)
    for key, target in target_rows.items():
        current = current_rows.get(key)
        if current is None:
            changed.add(key)
            continue
        entry = all_entries.get(key) or registry.numbered_key_entry(key)
        # Two spellings of one value ("0" and "false") are not a change.
        if entry is None:
            if current.value != target.value:
                changed.add(key)
        elif _comparable(entry, current.value) != _comparable(entry, target.value):
            changed.add(key)
    changed.update(key for key in target_resets if key not in current_resets)
    return _RestorePlan(
        target_rows=target_rows,
        target_resets=target_resets,
        to_delete=to_delete,
        summary=RestoreSummary(
            changed=tuple(sorted(changed)),
            preserved_immutable=tuple(sorted(preserved_immutable)),
            not_restored=tuple(sorted(not_restored)),
        ),
        untouched=untouched,
    )


async def preview_restore_rows(items: Sequence[Mapping[str, Any]]) -> RestoreSummary:
    """Return what :func:`restore_rows` would do with *items* now, writing nothing.

    Raises:
        ConfigUpdateError: as :func:`restore_rows`, for the same backup.
    """
    store = await _writable_store()
    current_rows, current_resets = await _read(store)
    plan = _plan_restore(
        items,
        current_rows,
        current_resets,
        api_keys_exist=await store.api_keys_exist(),
        updated_by="preview",
    )
    return plan.summary


async def restore_rows(
    items: Sequence[Mapping[str, Any]],
    *,
    updated_by: str,
    check_plan: Callable[[AppConfigStore, RestoreSummary], Awaitable[None]] | None = None,
    before_commit: Callable[[AppConfigStore], Awaitable[None]] | None = None,
) -> RestoreSummary:
    """Replace ``app_config`` with *items* in one transaction, then reload.

    Immutable settings (``API_KEY_SECRET``, ``ERASURE_FENCE_SECRET``) that are
    already locked on the target deployment with a different value are preserved
    whenever user API keys exist (or an environment/admin secret is already in
    force), so restoring a backup can never invalidate existing API keys. On a
    fresh deployment whose only ``API_KEY_SECRET`` is auto-generated and has no
    issued API keys, the backup's secret replaces the generated one.

    A secret whose value the backup withholds (``value`` is ``None``) keeps the
    value this deployment has; with none here it stays unset, and the summary
    names it in ``not_restored``. An application document or a
    ``CATALOG_SECRET_*`` setting the backup does not name at all keeps its
    stored row too: a backup taken before the upgrade that introduced them
    names none of them.

    Args:
        items: Stored row dicts (``key``, ``value``, ``secret``, ``source``).
        updated_by: Identity of the administrator performing the restore.
        check_plan: Optional async hook run inside the transaction, under its
            write lock, once the restore is planned against the rows as they
            are now and before anything is written, given the transaction's
            store and the plan's summary: the place to refuse a restore whose
            effect differs from what was confirmed before the transaction
            began. If it raises, nothing is written.
        before_commit: Optional async hook run inside the ``app_config``
            transaction after validation and table writes, given the
            transaction's store, whose connection other stores can write on
            to commit or roll back with it; if it raises, the ``app_config``
            transaction rolls back as well.

    Returns:
        What the restore changed, kept and could not restore, by key.

    Raises:
        RestoreNotLoaded: The restore committed, but reading it back into this
            process failed; it carries the summary.
    """
    store = await _writable_store()
    async with store.transaction() as transaction:
        current_rows, current_resets = await _read(transaction)
        plan = _plan_restore(
            items,
            current_rows,
            current_resets,
            api_keys_exist=await transaction.api_keys_exist(),
            updated_by=updated_by,
        )
        if check_plan is not None:
            await check_plan(transaction, plan.summary)
        for key in sorted(plan.to_delete):
            await transaction.delete(key)
        # A row the restore keeps is not rewritten.
        written = [row for key, row in plan.target_rows.items() if key not in plan.untouched]
        if written:
            await transaction.write(written)
        for key, reset_row in sorted(plan.target_resets.items()):
            if key not in plan.untouched:
                await transaction.reset(key, secret=reset_row.secret, updated_by=updated_by)

        if before_commit is not None:
            await before_commit(transaction)

    # Committed: from here on nothing may report the restore as not made.
    try:
        await _reload(store)
    except Exception as exc:
        logger.error(
            "A configuration restore committed, but reading it back failed (%s); the next "
            "refresh applies it",
            type(exc).__name__,
        )
        raise RestoreNotLoaded(plan.summary, exc) from exc
    return plan.summary
