"""Runtime registry of provider adapters with key pools.

Each adapter that supports multi-key rotation registers itself here at boot
so the admin endpoints can look up every ``KeyPool`` for a given upstream
provider and add or remove keys at runtime without restarting the process.

This module is also the single authority on which *tier* each pooled key is
reserved for. Pools are built from adapter config, which carries no tier, and are
rebuilt whenever a route is installed or a single-key adapter is promoted — so a
reservation attached at one call site is a reservation that silently disappears at
the next. Instead the declarations live here (``_env_key_min_roles`` /
``_db_key_min_roles``), ``_resolve_min_role_locked`` derives the tier a pool entry
must enforce, and ``_apply_min_roles_locked`` reconciles the live pools. Every
path that can create a pool or change a declaration ends in that sweep.
"""

from __future__ import annotations

import contextlib
import hashlib
import secrets
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from serving.adapters.key_pool import DEFAULT_MIN_ROLE, normalize_min_role
from serving.config.app_config import config_value
from serving.config.provider_names import assigned_kinds, current_provider_name
from serving.config.settings import ROLE_RANK
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterable

    from serving.adapters.key_pool import KeyPool
    from serving.storage.base import OperationalStore, ProviderKeyState

logger = get_logger(__name__)

_lock = threading.RLock()
_adapters_by_provider: dict[str, list] = {}
_db_injection_disabled_adapter_ids: dict[str, set[int]] = {}
_known_providers: set[str] = set()
# Tracks raw key values that were injected from the DB (per provider).
# Used by ``remove_key_from_provider`` to ensure we never tombstone an
# env-configured key that happens to share its raw value with a deleted DB row.
_db_injected_keys: dict[str, set[str]] = {}
_disabled_env_key_hashes: dict[str, set[str]] = {}
# Tier declarations, mirrored in memory so a pool can be tiered without a DB read
# (pools are created inside locks, and runtime route installs create them from a
# provider's whole key set). Env keys have no row of their own, so — like the
# disable tombstones above — theirs are addressed by hash; DB rows are addressed
# by raw value, because that is what a pool entry is keyed on. Absent means "no
# reservation declared". ``_resolve_min_role_locked`` combines them into the one
# tier a pool entry enforces; ``_apply_min_roles_locked`` writes it.
_env_key_min_roles: dict[str, dict[str, str]] = {}
_db_key_min_roles: dict[str, dict[str, str]] = {}


@dataclass(frozen=True)
class _AdapterKeySources:
    env: frozenset[str]
    bound_db: frozenset[str]
    bound_key_ids: frozenset[str] = frozenset()


# Source ownership must survive pool mutation. Runtime adapters carry DB keys in
# config.api_keys too; treating every configured key as an environment source
# would resurrect a revoked DB credential during a later refresh.
_adapter_key_sources: dict[str, dict[int, _AdapterKeySources]] = {}
# Adapters registered as sending no key: routes to a custom provider recorded as
# taking none (``provider_definitions.serves_without_key``), by adapter id under
# their provider, each with the number of its registration. ``reconcile_db_keys``
# gives each an empty pool, so it refuses every request, once its provider no
# longer serves without a key. The number tells the registrations a database
# snapshot can judge from those made after it (``keyless_registration_mark``); a
# registered adapter stays referenced, so its id is not reused while it is here.
_keyless_adapter_ids: dict[str, dict[int, int]] = {}
# The number of the latest key-less registration; never reset, so a mark taken
# before a reset never covers a registration made after it.
_keyless_registrations = 0
# Monotonic counter incremented on every in-process credential or tier mutation,
# used to fence offline route builds so an older snapshot can never resurrect a
# concurrently revoked key or overwrite newer tiers.
_credential_mutation_seq = 0
# Administrators' key changes made in this process, counted by provider: a key
# added, removed, disabled or enabled, or given a tier. Refreshes do not move it,
# unlike ``_credential_mutation_seq``, so a refresh can tell that its database
# snapshot is older than a change made here (``commit_db_keys_snapshot``).
_admin_key_changes: dict[str, int] = {}
# Latest committed (epoch, provider_revision) from a database snapshot so an
# out-of-order stale refresh can never re-activate a revoked credential.
_provider_commit_stamp: tuple[str, int] | None = None
_retired_credential_epochs: set[str] = set()
_MAX_NUMBERED_ENV_KEYS = 20
# How often ``reconcile_db_keys`` reads keys that keep changing here.
_RECONCILE_READS = 3
_PROVIDER_ENV_KEY_VARS: dict[str, tuple[str, str]] = {
    "chutes": ("CHUTES_API_KEY", "CHUTES_API_KEY"),
    "deepseek": ("DEEPSEEK_API_KEY", "DEEPSEEK_API_KEY"),
    "featherless": ("FEATHERLESS_API_KEY", "FEATHERLESS_API_KEY"),
    "kimi": ("MOONSHOT_API_KEY", "MOONSHOT_API_KEY"),
    "minimax": ("MINIMAX_API_KEY", "MINIMAX_API_KEY"),
    "ollama": ("OLLAMA_API_KEY", "OLLAMA_API_KEY"),
    "opencode_go": ("OPENCODE_GO_API_KEY", "OPENCODE_GO_API_KEY"),
    "openrouter": ("OPENROUTER_API_KEY", "OPENROUTER_API_KEY"),
    "staging": ("STAGING_API_KEY", "STAGING_API_KEY"),
    "zai": ("ZAI_API_KEY", "ZAI_API_KEY"),
}
_KEY_PROVIDER_ALIASES: dict[str, str] = {}


def reset() -> None:
    """Clear the registry. Test helper — not used in production paths."""
    global _provider_commit_stamp
    with _lock:
        _adapters_by_provider.clear()
        _db_injection_disabled_adapter_ids.clear()
        _known_providers.clear()
        _db_injected_keys.clear()
        _disabled_env_key_hashes.clear()
        _env_key_min_roles.clear()
        _db_key_min_roles.clear()
        _adapter_key_sources.clear()
        _keyless_adapter_ids.clear()
        _admin_key_changes.clear()
        _provider_commit_stamp = None
        _retired_credential_epochs.clear()


def credential_mutation_mark() -> int:
    """Return the current in-process credential/tier mutation counter."""
    with _lock:
        return _credential_mutation_seq


def _count_admin_key_change_locked(provider: str) -> None:
    """Count one administrator's change to *provider*'s keys or their tiers."""
    global _credential_mutation_seq
    _credential_mutation_seq += 1
    _admin_key_changes[provider] = _admin_key_changes.get(provider, 0) + 1


def count_admin_key_change(provider: str) -> None:
    """Count an administrator's change to *provider*'s stored keys that no function here made."""
    with _lock:
        _count_admin_key_change_locked(provider)


def _admin_changed_since_locked(snapshot: DbKeysSnapshot, provider: str) -> bool:
    """Whether an administrator changed *provider*'s keys here since *snapshot* was taken."""
    return _admin_key_changes.get(provider, 0) != snapshot.admin_key_changes.get(provider, 0)


def admin_key_change_marks() -> dict[str, int]:
    """The administrators' key changes counted so far, to pass to ``read_db_keys_snapshot``.

    Taken before a database snapshot's first read: a change counted later may
    not be in that snapshot.
    """
    with _lock:
        return dict(_admin_key_changes)


def register_adapter_for_provider(
    provider: str,
    adapter: object,
    *,
    allow_db_key_injection: bool = True,
    api_key_id: str | None = None,
    serves_without_key: bool = False,
    owned_env_keys: Iterable[str] | None = None,
) -> None:
    """Register an adapter under *provider* so its KeyPool can be located later.

    Adapters without a key pool (single-key configurations) may still be
    registered: the admin endpoint will skip them when no pool is present.

    *serves_without_key* registers a route that holds no key because its
    custom provider is recorded as taking none, with the next registration
    number (:func:`keyless_registration_mark`). A key added for the provider
    joins it like any other; and ``reconcile_db_keys`` stops it sending
    requests without a key once the provider no longer serves without one. A
    key-less route of any other provider (a catalog route to a local engine,
    say) is registered without it and left alone.

    Registration is where stored tier reservations are applied, because it is the
    one point every adapter passes through — the boot registry load and each
    runtime route install (``_install_route_update``, ``_install_route_candidate``,
    ``_install_provider_route_model``). A runtime route with no pinned key builds
    its pool from the provider's whole key set, all of it untiered, so without this
    a newly created or replaced route would serve every reserved key to every tier
    until the next restart.
    """
    global _keyless_registrations
    with _lock:
        bucket = _adapters_by_provider.setdefault(provider, [])
        if adapter not in bucket:
            bucket.append(adapter)
        sources = _adapter_key_sources.setdefault(provider, {})
        statics = set(_gather_static_keys(adapter))
        pool = getattr(adapter, "_key_pool", None)
        if pool is not None:
            statics.update(pool.snapshot_keys())
        explicit_env = (
            {k.strip() for k in owned_env_keys if isinstance(k, str) and k.strip()}
            if owned_env_keys is not None
            else None
        )
        bound_id_set = (
            frozenset({api_key_id})
            if api_key_id is not None and not api_key_id.startswith("env:")
            else frozenset()
        )
        if id(adapter) not in sources:
            if api_key_id is not None:
                if api_key_id.startswith("env:"):
                    env_keys = explicit_env if explicit_env is not None else statics
                else:
                    env_keys = set()
                bound_db = statics - env_keys
            else:
                database_keys = statics & _db_injected_keys.get(provider, set())
                inferred_env = statics - database_keys
                env_keys = (
                    (inferred_env | explicit_env) if explicit_env is not None else inferred_env
                )
                bound_db = database_keys if not allow_db_key_injection else set()
            sources[id(adapter)] = _AdapterKeySources(
                frozenset(env_keys),
                frozenset(bound_db),
                bound_id_set,
            )
        elif api_key_id is not None and not api_key_id.startswith("env:"):
            prev_src = sources[id(adapter)]
            new_bound = statics - prev_src.env
            new_ids = prev_src.bound_key_ids | bound_id_set
            if new_bound != prev_src.bound_db or new_ids != prev_src.bound_key_ids:
                sources[id(adapter)] = _AdapterKeySources(
                    prev_src.env,
                    frozenset(new_bound),
                    new_ids,
                )
        elif api_key_id is not None and api_key_id.startswith("env:") and explicit_env is not None:
            prev_src = sources[id(adapter)]
            merged_env = prev_src.env | explicit_env
            if merged_env != prev_src.env:
                sources[id(adapter)] = _AdapterKeySources(
                    frozenset(merged_env),
                    prev_src.bound_db,
                    prev_src.bound_key_ids,
                )
        elif allow_db_key_injection:
            prev_src = sources[id(adapter)]
            merged_env = (prev_src.env | explicit_env) if explicit_env is not None else prev_src.env
            if prev_src.bound_db or prev_src.bound_key_ids or merged_env != prev_src.env:
                sources[id(adapter)] = _AdapterKeySources(
                    frozenset(merged_env),
                    frozenset(),
                    frozenset(),
                )
        disabled = _db_injection_disabled_adapter_ids.setdefault(provider, set())
        if allow_db_key_injection:
            disabled.discard(id(adapter))
        else:
            disabled.add(id(adapter))
        if serves_without_key and getattr(adapter, "_key_pool", None) is None:
            # Kept, with its first number, through a later registration of the
            # same adapter, which may find it holding a pool by then: a key
            # added since, or the empty pool reconcile_db_keys gave it.
            tracked = _keyless_adapter_ids.setdefault(provider, {})
            if id(adapter) not in tracked:
                _keyless_registrations += 1
                tracked[id(adapter)] = _keyless_registrations
        # Route-bound adapters are excluded from global DB *key injection*, not
        # from tiering: the credential they hold is the same secret, and skipping
        # it would leave a reserved key spendable by anyone on that route.
        _apply_min_roles_locked(provider)
        _known_providers.add(provider)


def unregister_adapter_for_provider(provider: str, adapter: object) -> None:
    """Remove one adapter registration for rollback paths."""
    with _lock:
        bucket = _adapters_by_provider.get(provider)
        if bucket is not None:
            with contextlib.suppress(ValueError):
                bucket.remove(adapter)
            if not bucket:
                _adapters_by_provider.pop(provider, None)
        disabled = _db_injection_disabled_adapter_ids.get(provider)
        if disabled is not None:
            disabled.discard(id(adapter))
            if not disabled:
                _db_injection_disabled_adapter_ids.pop(provider, None)
        sources = _adapter_key_sources.get(provider)
        if sources is not None:
            sources.pop(id(adapter), None)
            if not sources:
                _adapter_key_sources.pop(provider, None)
        keyless = _keyless_adapter_ids.get(provider)
        if keyless is not None:
            keyless.pop(id(adapter), None)
            if not keyless:
                _keyless_adapter_ids.pop(provider, None)


def register_known_provider(provider: str) -> None:
    """Mark *provider* as a valid whitelist entry without an adapter."""
    with _lock:
        _known_providers.add(provider)


def unregister_known_provider(provider: str) -> bool:
    """Remove a whitelist-only provider.

    Providers with live adapters are left registered because model routes still
    depend on them. Returns True when the provider was removed from the known
    provider set. Not counted as an administrator's key change, since refreshes
    call this too; deleting the provider's keys is (:func:`count_admin_key_change`).
    """
    global _credential_mutation_seq
    with _lock:
        if _adapters_by_provider.get(provider):
            return False
        before = provider in _known_providers
        _known_providers.discard(provider)
        _db_injected_keys.pop(provider, None)
        _disabled_env_key_hashes.pop(provider, None)
        # Tier declarations go too. Deleting a custom provider deletes its rows, so
        # a cache that outlived them would re-reserve a credential on the next
        # registration — recreate the same slug with the same key and a freshly
        # shared key would come back restricted until a restart.
        _env_key_min_roles.pop(provider, None)
        _db_key_min_roles.pop(provider, None)
        _adapter_key_sources.pop(provider, None)
        _keyless_adapter_ids.pop(provider, None)
        if before:
            _credential_mutation_seq += 1
        return before


def get_known_providers() -> set[str]:
    """Return the set of providers seen during model registration."""
    with _lock:
        return set(_known_providers)


def snapshot_adapter_key_providers() -> dict[int, set[str]]:
    """Return live key-pool bindings keyed by adapter identity."""
    with _lock:
        providers: dict[int, set[str]] = {}
        for provider, adapters in _adapters_by_provider.items():
            for adapter in adapters:
                providers.setdefault(id(adapter), set()).add(provider)
        return providers


def get_registered_base_urls(provider: str) -> list[str]:
    """Return base URLs observed on live adapters for *provider*."""
    with _lock:
        urls: list[str] = []
        for adapter in _adapters_by_provider.get(provider, []):
            cfg = getattr(adapter, "config", None)
            base_url = str(getattr(cfg, "base_url", "") or "").strip()
            if base_url and base_url not in urls:
                urls.append(base_url)
        return urls


def get_registered_base_urls_sending(provider: str, key: str) -> list[str]:
    """Return base URLs of the live adapters for *provider* that send *key* now.

    An adapter sends the keys in its pool, or its static keys while it has none.
    """
    with _lock:
        urls: list[str] = []
        for adapter in _adapters_by_provider.get(provider, []):
            pool = getattr(adapter, "_key_pool", None)
            keys = pool.snapshot_keys() if pool is not None else _gather_static_keys(adapter)
            if key not in keys:
                continue
            cfg = getattr(adapter, "config", None)
            base_url = str(getattr(cfg, "base_url", "") or "").strip()
            if base_url and base_url not in urls:
                urls.append(base_url)
        return urls


def _pools_for_provider_locked(
    provider: str,
    *,
    include_db_injection_disabled: bool = True,
) -> list[KeyPool]:
    pools: list[KeyPool] = []
    disabled_ids = _db_injection_disabled_adapter_ids.get(provider, set())
    for adapter in _adapters_by_provider.get(provider, []):
        if not include_db_injection_disabled and id(adapter) in disabled_ids:
            continue
        pool = getattr(adapter, "_key_pool", None)
        if pool is not None:
            pools.append(pool)
    return pools


def get_pools_for_provider(
    provider: str,
    *,
    include_db_injection_disabled: bool = True,
) -> list[KeyPool]:
    """Return the live KeyPool instances configured for *provider*."""
    with _lock:
        return _pools_for_provider_locked(
            provider,
            include_db_injection_disabled=include_db_injection_disabled,
        )


def is_env_key_disabled(provider: str, key_hash: str) -> bool:
    """Return True when an env-sourced key hash has been disabled."""
    with _lock:
        return key_hash in _disabled_env_key_hashes.get(provider, set())


def _resolve_min_role_locked(provider: str, raw_key: str) -> str:
    """Return the tier the pool must enforce for *raw_key*.

    A pool holds one ``_KeyState`` per raw value, but the same credential can be
    declared twice — an env var plus a DB row, or two DB rows — so the tier has to
    be *derived* from every declaration rather than written by whichever code path
    touched the pool last. This is that single derivation.

    ``"free"`` is the absence of a declaration, not an assertion that everyone may
    spend the key, so unreserved sources contribute nothing. Among real
    declarations the most restrictive wins: reservation exists to hold capacity
    back, so a conflict resolves in favor of protecting it, and the answer does not
    depend on the order the sources were configured. Releasing a key back to every
    tier means clearing its declaration, which is exactly what the min-role
    endpoints do.
    """
    declared = [
        role
        for role in (
            _db_key_min_roles.get(provider, {}).get(raw_key),
            _env_key_min_roles.get(provider, {}).get(env_key_hash(raw_key)),
        )
        if role is not None and role != DEFAULT_MIN_ROLE
    ]
    if not declared:
        return DEFAULT_MIN_ROLE
    return max(declared, key=lambda role: ROLE_RANK.get(role, 0))


def resolve_key_min_role(provider: str, raw_key: str) -> str:
    """Return the tier the live pools enforce for *raw_key* (``"free"`` if none).

    The admin list view reports this for env keys so the displayed tier is the one
    actually enforced, even when a duplicate DB row declares something else.
    """
    with _lock:
        return _resolve_min_role_locked(provider, raw_key)


def _apply_min_roles_locked(provider: str) -> int:
    """Reconcile every live pool of *provider* with the resolved tiers.

    Called from every path that can create a pool or change a declaration —
    adapter registration, key add/remove, a re-tier, boot seeding — because a pool
    is seeded from adapter config (which carries no tier) and re-seeded on every
    promotion. Anything that attaches a key and forgets to reconcile leaves a
    reserved credential serving every tier until the next restart.

    A pool-less single-``api_key`` adapter is promoted first when a reservation
    applies to its static key: it otherwise serves that credential through the
    legacy request path, which never consults a pool, so the reservation would be
    silently ignored. Promotion is skipped when nothing is reserved, leaving the
    cheaper legacy path in place for the overwhelmingly common case. (Same move
    the disable-env path makes for tombstoned keys.)

    Returns the number of pool entries whose tier changed.
    """
    updated = 0
    for adapter in _adapters_by_provider.get(provider, []):
        pool = getattr(adapter, "_key_pool", None)
        if pool is None:
            statics = _gather_static_keys(adapter)
            if not any(_resolve_min_role_locked(provider, k) != DEFAULT_MIN_ROLE for k in statics):
                continue
            ensure = getattr(adapter, "ensure_key_pool", None)
            if not callable(ensure):
                logger.warning(
                    "dynamic_keys: provider=%s has a reserved static key on an adapter that "
                    "cannot be promoted to a key pool; the reservation is NOT enforced there",
                    provider,
                )
                continue
            pool = ensure()
            if pool is None:
                continue
        current = pool.snapshot_min_roles()
        for raw, role in current.items():
            resolved = _resolve_min_role_locked(provider, raw)
            if resolved != role and pool.set_key_min_role(raw, resolved):
                updated += 1
    return updated


def _pools_holding_hash_locked(provider: str, key_hash: str) -> int:
    """Count live pools holding a key whose hash is *key_hash*."""
    return sum(
        1
        for pool in _pools_for_provider_locked(provider)
        if any(env_key_hash(raw) == key_hash for raw in pool.snapshot_keys())
    )


def set_env_key_min_role(provider: str, key_hash: str, min_role: str) -> int:
    """Record an env key's reservation and reconcile the live pools.

    Tracked by hash so the reservation survives the raw key leaving the pool
    (disabled, or its env var removed) and is re-applied when it comes back.
    Returns the number of live pools holding that key — 0 is normal for a key that
    is currently disabled or served by an adapter that has no pool yet.
    """
    with _lock:
        _count_admin_key_change_locked(provider)
        _record_declaration_locked(_env_key_min_roles, provider, key_hash, min_role)
        _apply_min_roles_locked(provider)
        return _pools_holding_hash_locked(provider, key_hash)


def declare_db_key_min_role_no_relax(provider: str, raw_key: str, min_role: str) -> str:
    """Merge one DB declaration into the cache without ever relaxing it.

    Fallback for when the authoritative re-read of ``provider_api_keys`` fails after
    a write: the tier just persisted is known exactly, so it can be applied without
    the DB. Merging is not the same as the authoritative read, though — the cache
    holds one entry per raw value, so it cannot represent a *second* row that
    declares a stricter tier for the same credential. Lowering the cached tier on
    that incomplete picture could hand a reserved credential to a tier it was
    withheld from, so a relaxation is refused here and left for the next successful
    read (a later mutation, or the next restart). Tightening always applies.

    Returns the tier now cached for *raw_key*.
    """
    requested = normalize_min_role(min_role)
    with _lock:
        _count_admin_key_change_locked(provider)
        cached = _db_key_min_roles.get(provider, {}).get(raw_key, DEFAULT_MIN_ROLE)
        effective = max((cached, requested), key=lambda role: ROLE_RANK.get(role, 0))
        _record_declaration_locked(_db_key_min_roles, provider, raw_key, effective)
        _apply_min_roles_locked(provider)
        return effective


def pools_holding_key(provider: str, raw_key: str) -> int:
    """Count live pools of *provider* holding *raw_key*."""
    with _lock:
        return sum(
            1 for pool in _pools_for_provider_locked(provider) if raw_key in pool.snapshot_keys()
        )


def _record_declaration_locked(
    store: dict[str, dict[str, str]],
    provider: str,
    key: str,
    min_role: str,
) -> None:
    """Set or clear one tier declaration. ``"free"`` clears it (see the resolver)."""
    bucket = store.setdefault(provider, {})
    if min_role == DEFAULT_MIN_ROLE:
        bucket.pop(key, None)
    else:
        bucket[key] = min_role
    if not bucket:
        store.pop(provider, None)


def load_env_key_min_roles(provider: str, roles: dict[str, str]) -> None:
    """Seed the in-memory env reservations for *provider* from persisted rows."""
    with _lock:
        _count_admin_key_change_locked(provider)
        if roles:
            _env_key_min_roles[provider] = dict(roles)
        else:
            _env_key_min_roles.pop(provider, None)
        _apply_min_roles_locked(provider)


def load_db_key_min_roles(provider: str, roles: dict[str, str]) -> None:
    """Replace the cached DB-row declarations (``{raw_key: min_role}``) and reconcile.

    The ``provider_api_keys`` table is the authority; this is its in-process cache,
    refreshed from ``list_provider_key_min_roles`` at boot and after every admin
    mutation. Caching matters because a pool can be created without a DB read in
    reach — a runtime route install builds one from the provider's whole key set
    inside the registry lock — and because two rows can declare tiers for the same
    raw value, which only the store can collapse correctly.

    Whole-map replacement, not a merge: a row that stopped declaring a tier (or
    stopped existing) has to disappear from the cache, or its reservation would
    outlive it.
    """
    with _lock:
        _count_admin_key_change_locked(provider)
        declared = {k: v for k, v in roles.items() if v and v != DEFAULT_MIN_ROLE}
        if declared:
            _db_key_min_roles[provider] = declared
        else:
            _db_key_min_roles.pop(provider, None)
        _apply_min_roles_locked(provider)


def _evict_bound_db_keys_from_non_owners_locked(
    provider: str,
    bound_raw_keys: set[str] | frozenset[str] | tuple[str, ...],
) -> int:
    """Strip route-bound DB credentials from every non-owning live or draining pool."""
    keys_to_evict = {k for k in bound_raw_keys if isinstance(k, str) and k}
    if not keys_to_evict:
        return 0
    evicted = 0
    sources = _adapter_key_sources.get(provider, {})
    disabled_ids = _db_injection_disabled_adapter_ids.get(provider, set())
    db_injected = _db_injected_keys.get(provider, set())
    for adapter in _adapters_by_provider.get(provider, []):
        owned = sources.get(id(adapter))
        for raw_key in keys_to_evict:
            if owned is not None:
                if raw_key in owned.env or raw_key in owned.bound_db:
                    continue
            else:
                if id(adapter) in disabled_ids:
                    continue
                if raw_key not in db_injected and raw_key in _gather_static_keys(adapter):
                    continue
            pool = getattr(adapter, "_key_pool", None)
            if pool is None:
                if raw_key not in _gather_static_keys(adapter):
                    continue
                ensure = getattr(adapter, "ensure_key_pool", None)
                pool = ensure() if callable(ensure) else None
                if pool is None:
                    _refuse_without_key_locked(adapter)
                    pool = getattr(adapter, "_key_pool", None)
            if pool is not None and pool.remove_key(raw_key):
                evicted += 1
    if evicted:
        _apply_min_roles_locked(provider)
    return evicted


def _reconcile_provider_pools_from_staged_locked(
    provider: str,
    *,
    active_db_keys: frozenset[str],
    shared_db_keys: frozenset[str],
    disabled_env_hashes: frozenset[str] | None,
    serves_without_key: bool | None = None,
) -> None:
    """Synchronously apply authoritative DB revocations and restorations to all pools."""
    if disabled_env_hashes is not None:
        _disabled_env_key_hashes[provider] = set(disabled_env_hashes)
    cur_disabled = _disabled_env_key_hashes.get(provider, set())
    injection_disabled = _db_injection_disabled_adapter_ids.get(provider, set())
    keyless_tracked = set(_keyless_adapter_ids.get(provider, {}).keys())
    sends_none = bool(serves_without_key) and not cur_disabled
    sources_map = _adapter_key_sources.get(provider, {})
    for adapter in _adapters_by_provider.get(provider, []):
        sources = sources_map.get(id(adapter))
        if sources is None:
            continue
        desired = {key for key in sources.env if env_key_hash(key) not in cur_disabled}
        desired |= sources.bound_db & active_db_keys
        if id(adapter) not in injection_disabled:
            desired |= shared_db_keys
        pool_obj = getattr(adapter, "_key_pool", None)
        found_empty = pool_obj is not None and not pool_obj.snapshot_keys()
        if pool_obj is None:
            current = set(_gather_static_keys(adapter))
            if current == desired:
                if (
                    not desired
                    and id(adapter) in keyless_tracked
                    and serves_without_key is not None
                    and not sends_none
                ):
                    _refuse_without_key_locked(adapter)
                continue
            ensure = getattr(adapter, "ensure_key_pool", None)
            pool_obj = ensure() if callable(ensure) else None
            if pool_obj is None and desired:
                for key in desired:
                    _attach_key_to_adapter_locked(adapter, key, cur_disabled)
                pool_obj = getattr(adapter, "_key_pool", None)
            if pool_obj is None and not desired:
                _refuse_without_key_locked(adapter)
                pool_obj = getattr(adapter, "_key_pool", None)
            if pool_obj is None:
                continue
        present = set(pool_obj.snapshot_keys())
        for key in present - desired:
            pool_obj.remove_key(key)
        for key in sorted(desired - present):
            pool_obj.add_key(key)
        if (
            found_empty
            and not desired
            and id(adapter) in keyless_tracked
            and serves_without_key is True
            and sends_none
        ):
            adapter._key_pool = None
    _db_injected_keys[provider] = set(active_db_keys)
    _apply_min_roles_locked(provider)


def _stamp_is_stale_locked(epoch: str | None, provider_revision: int | None) -> bool:
    if epoch is None or epoch == "boot" or provider_revision is None:
        return False
    if epoch in _retired_credential_epochs:
        return True
    if _provider_commit_stamp is None:
        return False
    committed_epoch, committed_rev = _provider_commit_stamp
    return committed_epoch == epoch and provider_revision < committed_rev


def _advance_commit_stamp_locked(epoch: str | None, provider_revision: int | None) -> None:
    global _provider_commit_stamp
    if epoch is None or epoch == "boot" or provider_revision is None:
        return
    if _provider_commit_stamp is None:
        _provider_commit_stamp = (epoch, provider_revision)
        return
    committed_epoch, committed_rev = _provider_commit_stamp
    if committed_epoch != epoch:
        _retired_credential_epochs.add(committed_epoch)
        _provider_commit_stamp = (epoch, provider_revision)
    else:
        _provider_commit_stamp = (epoch, max(committed_rev, provider_revision))


def can_commit_staged_bundle_credentials(
    *,
    expected_mutation_mark: int | None = None,
    epoch: str | None = None,
    provider_revision: int = 0,
) -> bool:
    """Return whether staged bundle credentials can still commit under current version fences."""
    with _lock:
        if (
            expected_mutation_mark is not None
            and _credential_mutation_seq != expected_mutation_mark
        ):
            return False
        return not _stamp_is_stale_locked(epoch, provider_revision)


def commit_staged_bundle_credentials(
    *,
    staged_items: list[tuple[str, tuple[str, ...], dict[str, str] | None, dict[str, str] | None]],
    adapter_registrations: list[tuple[str, object, bool, str | None, bool]],
    known_providers: list[str],
    adapter_owned_env_keys: dict[int, tuple[str, ...]] | None = None,
    staged_bound_db_keys: dict[str, set[str]] | None = None,
    staged_provider_snapshots: (
        dict[
            str,
            tuple[
                frozenset[str],
                frozenset[str],
                frozenset[str] | None,
                bool | None,
            ],
        ]
        | None
    ) = None,
    expected_mutation_mark: int | None = None,
    epoch: str | None = None,
    provider_revision: int = 0,
) -> bool:
    """Atomically validate version/sequence, apply staged tiers, and register bundle adapters."""
    global _credential_mutation_seq
    with _lock:
        if not can_commit_staged_bundle_credentials(
            expected_mutation_mark=expected_mutation_mark,
            epoch=epoch,
            provider_revision=provider_revision,
        ):
            return False
        for prov, db_keys_to_mark, staged_env_tiers, staged_db_tiers in staged_items:
            if db_keys_to_mark:
                _db_injected_keys.setdefault(prov, set()).update(db_keys_to_mark)
            if staged_env_tiers is not None:
                if staged_env_tiers:
                    _env_key_min_roles[prov] = dict(staged_env_tiers)
                else:
                    _env_key_min_roles.pop(prov, None)
            if staged_db_tiers is not None:
                declared = {k: v for k, v in staged_db_tiers.items() if v and v != DEFAULT_MIN_ROLE}
                if declared:
                    _db_key_min_roles[prov] = declared
                else:
                    _db_key_min_roles.pop(prov, None)
            _apply_min_roles_locked(prov)
        for prov in known_providers:
            _known_providers.add(prov)
        for prov, adapter, allow_inj, api_key_id, serves_without_key in adapter_registrations:
            register_adapter_for_provider(
                prov,
                adapter,
                allow_db_key_injection=allow_inj,
                api_key_id=api_key_id,
                serves_without_key=serves_without_key,
                owned_env_keys=(
                    adapter_owned_env_keys.get(id(adapter))
                    if adapter_owned_env_keys is not None
                    else None
                ),
            )
        if staged_provider_snapshots:
            for prov, (
                active_db_keys,
                shared_db_keys,
                disabled_env_hashes,
                prov_serves_without_key,
            ) in staged_provider_snapshots.items():
                _reconcile_provider_pools_from_staged_locked(
                    prov,
                    active_db_keys=active_db_keys,
                    shared_db_keys=shared_db_keys,
                    disabled_env_hashes=disabled_env_hashes,
                    serves_without_key=prov_serves_without_key,
                )
        if staged_bound_db_keys:
            for prov, bound_keys in staged_bound_db_keys.items():
                if bound_keys:
                    _evict_bound_db_keys_from_non_owners_locked(prov, bound_keys)
        _advance_commit_stamp_locked(epoch, provider_revision)
        _credential_mutation_seq += 1
        return True


def list_candidate_env_keys(provider: str) -> list[str]:
    """Return raw keys that are env-sourced and manageable for *provider*.

    Uses recorded adapter key provenance so DB-pinned and DB-injected
    credentials registered on live adapters never leak into environment-key
    discovery.
    """
    with _lock:
        out: list[str] = []
        sources = _adapter_key_sources.get(provider, {})
        db_injected = _db_injected_keys.get(provider, set())
        disabled_hashes = _disabled_env_key_hashes.get(provider, set())
        all_bound_db: set[str] = set()
        for src in sources.values():
            all_bound_db.update(src.bound_db)
        for adapter in _adapters_by_provider.get(provider, []):
            owned = sources.get(id(adapter))
            pool = getattr(adapter, "_key_pool", None)
            if owned is not None:
                if pool is not None:
                    for k in pool.snapshot_keys():
                        if k in owned.env and k not in out:
                            out.append(k)
                else:
                    for k in owned.env:
                        if env_key_hash(k) not in disabled_hashes and k not in out:
                            out.append(k)
                continue
            raw_keys = pool.snapshot_keys() if pool is not None else _gather_static_keys(adapter)
            for k in raw_keys:
                if (
                    k not in db_injected
                    and k not in all_bound_db
                    and (pool is not None or env_key_hash(k) not in disabled_hashes)
                    and k not in out
                ):
                    out.append(k)
        return out


def env_key_candidates(provider: str) -> list[str]:
    """Return every env-sourced key of *provider*, in the order a default pool takes them."""
    with _lock:
        sources = _adapter_key_sources.get(provider, {})
        db_injected = set(_db_injected_keys.get(provider, set()))
        all_bound_db: set[str] = set()
        pool_owned_env: dict[int, frozenset[str]] = {}
        for src in sources.values():
            all_bound_db.update(src.bound_db)
        for adapter in _adapters_by_provider.get(provider, []):
            owned = sources.get(id(adapter))
            pool = getattr(adapter, "_key_pool", None)
            if owned is not None and pool is not None:
                prev = pool_owned_env.get(id(pool), frozenset())
                pool_owned_env[id(pool)] = prev | owned.env
    keys: list[str] = []
    for pool in get_pools_for_provider(provider):
        owned_env = pool_owned_env.get(id(pool))
        for k in pool.snapshot_keys():
            if owned_env is not None:
                if k in owned_env:
                    keys.append(k)
            elif k not in db_injected and k not in all_bound_db:
                keys.append(k)
    keys.extend(configured_env_keys_for_provider(provider))
    keys.extend(list_candidate_env_keys(provider))
    return [key for key in dict.fromkeys(keys) if key.strip()]


def is_active_env_static_key(provider: str, key: str) -> bool:
    """Return True when *key* is an env-configured static key still in use.

    Used to avoid evicting a raw value from the pool when disabling a DB row
    that happens to share its value with a (non-disabled) env-sourced key.
    Judged by each adapter's recorded key sources: a runtime route pinned to a
    DB key carries it in its config too, and counting that as an env copy kept
    a disabled or deleted key in the route's pool.
    """
    with _lock:
        if env_key_hash(key) in _disabled_env_key_hashes.get(provider, set()):
            return False
        sources = _adapter_key_sources.get(provider, {})
        for adapter in _adapters_by_provider.get(provider, []):
            owned = sources.get(id(adapter))
            if key in (owned.env if owned is not None else _gather_static_keys(adapter)):
                return True
        return False


def env_key_hash(key: str) -> str:
    """Return the stable hash used to identify env-sourced provider keys."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def env_key_id(key: str) -> str:
    """Return the ``env:{hash32}`` id the admin API uses for an env-sourced key."""
    return f"env:{env_key_hash(key)[:32]}"


def normalize_key_provider(provider: str) -> str:
    """Return the provider name used for shared API-key management."""
    current = current_provider_name(provider)
    return _KEY_PROVIDER_ALIASES.get(provider, _KEY_PROVIDER_ALIASES.get(current, current))


def aliased_key_providers() -> frozenset[str]:
    """Return the provider names that normalize to a different provider.

    These are reserved: a custom provider by such a name would have its keys
    and routes grouped under the alias target everywhere else.
    """
    return frozenset(_KEY_PROVIDER_ALIASES) | assigned_kinds()


def provider_env_key_setting_names(provider: str) -> list[str]:
    """Return the base setting and numbered extras that pool keys for *provider*.

    The base name, then ``1`` through :data:`_MAX_NUMBERED_ENV_KEYS`. Empty when
    *provider* has no environment key settings. Callers decide which resolver
    reads each name, so a boot snapshot and a value saved since boot cannot drift
    onto different name lists.
    """
    spec = _PROVIDER_ENV_KEY_VARS.get(provider)
    if spec is None:
        return []
    base_var, numbered_prefix = spec
    return [base_var] + [
        f"{numbered_prefix}{index}" for index in range(1, _MAX_NUMBERED_ENV_KEYS + 1)
    ]


def configured_env_keys_for_provider(provider: str) -> list[str]:
    """Return provider keys configured through base + numbered settings.

    "Env" keys are the ones configured as settings rather than added on the Keys
    tab: each resolves through ``config_value``, the value this process booted
    with. A restart-required edit is not visible here until that restart.

    A blank setting is skipped rather than ending the scan, so a key cleared
    from the middle does not drop the ones after it, and a value already listed
    is not listed twice.
    """
    keys: list[str] = []
    for name in provider_env_key_setting_names(provider):
        value = config_value(name, "") or ""
        if value.strip() and value not in keys:
            keys.append(value)
    return keys


def configured_env_key_hashes(provider: str) -> set[str]:
    """Return hashes of *provider*'s keys as configuration has them now.

    Unlike :func:`configured_env_keys_for_provider`, this reads
    ``configured_value``: a setting an administrator just cleared is absent,
    and one they just saved is present, before the restart that changes what
    the process booted with.
    """
    # Imported here: ``app_config`` builds its registry from this module.
    from serving.config.app_config import configured_value

    hashes: set[str] = set()
    for name in provider_env_key_setting_names(provider):
        value = configured_value(name, "") or ""
        if value.strip():
            hashes.add(env_key_hash(value))
    return hashes


def provider_settings_holding_key(provider: str, key_hash: str) -> list[str]:
    """Return setting names whose latest configured value hashes to *key_hash*.

    Names only. The values stay with the caller, which is what blanks them.
    """
    from serving.config.app_config import configured_value

    names: list[str] = []
    for name in provider_env_key_setting_names(provider):
        value = configured_value(name, "") or ""
        if value.strip() and env_key_hash(value) == key_hash:
            names.append(name)
    return names


def disable_env_key_for_provider(provider: str, key: str, key_hash: str) -> int:
    """Disable an env-sourced key for *provider* and remove it from rotation.

    The hash is tracked so the admin list view can continue filtering the key
    after the raw key has been removed from the pools. Pool-less single-key
    adapters whose static key is being disabled are promoted to a pool first,
    otherwise the legacy single-key request path would keep serving the
    disabled key. Returns the number of pools the key was removed from.
    """
    with _lock:
        _count_admin_key_change_locked(provider)
        _disabled_env_key_hashes.setdefault(provider, set()).add(key_hash)
        updated = 0
        for adapter in _adapters_by_provider.get(provider, []):
            pool = getattr(adapter, "_key_pool", None)
            if pool is None:
                if key not in _gather_static_keys(adapter):
                    continue
                ensure = getattr(adapter, "ensure_key_pool", None)
                if not callable(ensure):
                    continue
                pool = ensure()
                if pool is None:
                    continue
            if pool.remove_key(key):
                updated += 1
        # Promotion above re-seeds the adapter's other statics as unreserved.
        _apply_min_roles_locked(provider)
        return updated


def _attach_key_to_adapter_locked(
    adapter: object,
    key: str,
    disabled_hashes: set[str],
) -> bool:
    """Attach *key* to a single adapter, promoting it to a pool if needed.

    Pool-capable adapters (``add_runtime_key``) lazily create a ``KeyPool``
    seeded with their original static key, so a runtime key is used even when
    the route was configured with a single ``api_key``. Adapters that already
    expose a pool but predate ``add_runtime_key`` fall back to ``add_key``.
    Returns True when the key was attached.

    Deliberately tier-blind: the key lands unreserved and the caller's
    ``_apply_min_roles_locked`` sweep sets the resolved tier. Writing a tier here
    as well made the outcome depend on write order — attaching a DB key whose
    value duplicates a reserved env key applied the row's tier and then had the
    env reservation overwrite it, so the API reported one tier while the pool
    enforced another.

    Promotion re-seeds the adapter's static ``api_key`` into the new pool. If
    an admin has disabled that env key (tracked by hash), it must not silently
    come back into rotation — so any disabled env key is dropped from the pool
    afterwards. The key being added is never dropped, even if its hash matches.
    """
    pool = getattr(adapter, "_key_pool", None)
    if pool is not None:
        pool.add_key(key)
        attached = True
    else:
        attach = getattr(adapter, "add_runtime_key", None)
        if not callable(attach):
            return False
        attached = bool(attach(key))
        pool = getattr(adapter, "_key_pool", None)
    if attached and pool is not None and disabled_hashes:
        for existing in pool.snapshot_keys():
            if existing != key and env_key_hash(existing) in disabled_hashes:
                pool.remove_key(existing)
    return attached


def remove_key_from_pools(provider: str, key: str) -> int:
    """Remove *key* from every live pool for *provider*, regardless of source.

    Used by the DB-key disable toggle: the DB row's ``status`` is the source of
    truth for whether the key is enabled, so (unlike the env-key path) no hash
    tombstone is recorded here. Returns the number of pools the key left.
    """
    with _lock:
        _count_admin_key_change_locked(provider)
        # Or the next added key would keep its disabled env copy (``add_key_to_provider``).
        _db_injected_keys.get(provider, set()).discard(key)
        pools = _pools_for_provider_locked(provider)
        return sum(1 for pool in pools if pool.remove_key(key))


def _gather_static_keys(adapter: object) -> list[str]:
    """Return the env-sourced static keys an adapter was configured with."""
    cfg = getattr(adapter, "config", None)
    if cfg is None:
        return []
    out: list[str] = []
    ak = getattr(cfg, "api_key", None)
    if isinstance(ak, str) and ak.strip():
        out.append(ak.strip())
    aks = getattr(cfg, "api_keys", None)
    if aks:
        out.extend(k.strip() for k in aks if isinstance(k, str) and k.strip())
    return out


def _find_env_key_by_hash_locked(provider: str, key_hash: str) -> str | None:
    """Recover a raw env-sourced key for *provider* whose hash matches.

    Env keys are not stored in the DB (only a tombstone hash + prefix), so to
    re-enable one we recover the raw value from a registered adapter's recorded
    env provenance (or static config when no provenance was recorded).
    """
    sources = _adapter_key_sources.get(provider, {})
    for adapter in _adapters_by_provider.get(provider, []):
        owned = sources.get(id(adapter))
        candidates = owned.env if owned is not None else _gather_static_keys(adapter)
        for raw in candidates:
            if env_key_hash(raw) == key_hash:
                return raw
    return None


def find_env_key_by_hash(provider: str, key_hash: str) -> str | None:
    """Return the raw env key of *provider* whose full hash matches, if known.

    Env keys live only in adapter config, so this is the one way back from a
    stored hash to the value a pool holds. None when the value is no longer
    recoverable (e.g. the env var was removed since the hash was recorded).
    """
    with _lock:
        return _find_env_key_by_hash_locked(provider, key_hash)


def enforce_disabled_static_keys(provider: str, disabled_hashes: set[str]) -> None:
    """Ensure disabled env keys are never served via the legacy single-key path.

    A single-``api_key`` adapter with no pool serves ``config.api_key``
    directly, bypassing tombstones. When *provider* has disabled-env-key
    hashes, promote any such adapter whose static key is disabled to a pool and
    drop the disabled key — so e.g. an add-key → disable-env → delete-key
    history cannot resurrect the disabled env key after a restart. Adapters
    that already have a pool simply have their disabled keys removed.
    """
    if not disabled_hashes:
        return
    with _lock:
        for adapter in _adapters_by_provider.get(provider, []):
            pool = getattr(adapter, "_key_pool", None)
            if pool is None:
                statics = _gather_static_keys(adapter)
                if not any(env_key_hash(k) in disabled_hashes for k in statics):
                    continue
                ensure = getattr(adapter, "ensure_key_pool", None)
                if not callable(ensure):
                    continue
                pool = ensure()
                if pool is None:
                    continue
            for existing in pool.snapshot_keys():
                if env_key_hash(existing) in disabled_hashes:
                    pool.remove_key(existing)
        # Any pool created above starts unreserved; restore stored reservations.
        _apply_min_roles_locked(provider)


def enable_env_key_for_provider(provider: str, key_hash: str) -> int:
    """Re-enable a disabled env key: clear the tombstone and re-add to pools.

    Clears the in-memory disabled-hash set and re-injects the raw key
    (recovered from adapter config) into the pools of the adapters that were
    actually configured with it. Re-adding only to *owning* adapters avoids
    leaking a model-scoped credential into unrelated routes/models under the
    same provider (which could fail auth or mix quotas). Returns the number of
    pools updated; 0 when the raw key can no longer be recovered (e.g. the env
    var was removed since it was disabled).
    """
    with _lock:
        _count_admin_key_change_locked(provider)
        disabled = _disabled_env_key_hashes.get(provider)
        if disabled is not None:
            disabled.discard(key_hash)
        raw = _find_env_key_by_hash_locked(provider, key_hash)
        if raw is None:
            return 0
        updated = 0
        for adapter in _adapters_by_provider.get(provider, []):
            if raw not in _gather_static_keys(adapter):
                continue
            pool = getattr(adapter, "_key_pool", None)
            if pool is None:
                ensure = getattr(adapter, "ensure_key_pool", None)
                if not callable(ensure):
                    continue
                pool = ensure()
                if pool is None:
                    continue
            pool.add_key(raw)
            updated += 1
        # The sweep restores the tier this key was reserved for: the reservation is
        # tracked by hash precisely so a disable/enable cycle cannot demote it.
        _apply_min_roles_locked(provider)
        return updated


def add_key_to_provider(provider: str, key: str, min_role: str | None = None) -> int:
    """Attach *key* to every pool-capable adapter registered for *provider*.

    Returns the number of adapters the key was attached to. A return value of
    0 means *provider* has no multi-key-capable adapters — the caller should
    treat this as a configuration error and surface it to the admin, since the
    key has been persisted but will never be used for inference.

    Adapters configured with a single ``api_key`` are promoted to a pool on
    first runtime key (seeded with the original key), so dashboard-added keys
    are used without requiring the route to pre-declare ``api_keys``.

    ``min_role`` records the DB row's tier declaration for *key*; None leaves any
    existing declaration alone (a re-add). The tier the pool ends up enforcing is
    always the resolved one — another source declaring a stricter tier for the same
    raw value wins, so a duplicate cannot be quietly widened.

    The key is tracked as DB-injected so a future ``remove_key_from_provider``
    call can distinguish it from env-configured keys that happen to share
    the same raw value.

    A route that pins *key* gets it back too: re-enabling the key it is bound
    to restores the route at once, as disabling took the key out of it at once,
    instead of at the next routing refresh (``reconcile_db_keys``).
    """
    with _lock:
        _count_admin_key_change_locked(provider)
        if min_role is not None:
            _record_declaration_locked(_db_key_min_roles, provider, key, min_role)
        adapters = _adapters_by_provider.get(provider, [])
        # Route-bound adapters opt out of global DB-key injection — a DB key
        # added for the whole provider must not land on a route reserved for a
        # specific key (mirrors ``_pools_for_provider_locked(..., False)``) —
        # except the key that route is bound to, which ``reconcile_db_keys``
        # would also put back (``sources.bound_db & active``).
        disabled_ids = _db_injection_disabled_adapter_ids.get(provider, set())
        # An env key is disabled by the hash of its value, which a DB key can
        # share: attaching another key leaves that DB key in the pools.
        disabled = _disabled_env_key_hashes.get(provider, set()) - {
            env_key_hash(injected) for injected in _db_injected_keys.get(provider, ())
        }
        sources = _adapter_key_sources.get(provider, {})

        def receives(adapter: object) -> bool:
            if id(adapter) not in disabled_ids:
                return True
            bound = sources.get(id(adapter))
            return bound is not None and key in bound.bound_db

        attached = sum(
            1
            for adapter in adapters
            if receives(adapter) and _attach_key_to_adapter_locked(adapter, key, disabled)
        )
        _db_injected_keys.setdefault(provider, set()).add(key)
        # Attaching leaves keys untiered and may have promoted a single-``api_key``
        # adapter to a pool, re-seeding its static as untiered too. One sweep sets
        # every entry to its resolved tier.
        _apply_min_roles_locked(provider)
        return attached


def remove_key_from_provider(provider: str, key: str) -> int:
    """Remove *key* from every KeyPool registered for *provider*.

    Only removes the key when it was previously injected via
    ``add_key_to_provider``. Env-configured keys with the same raw value are
    left in place so deleting a DB row that duplicates an env key does not
    tombstone the env key.

    Returns the number of pools that actually held the key.
    """
    with _lock:
        _count_admin_key_change_locked(provider)
        injected = _db_injected_keys.get(provider, set())
        if key not in injected:
            return 0
        injected.discard(key)
        if not injected:
            _db_injected_keys.pop(provider, None)
        pools = _pools_for_provider_locked(provider)
        return sum(1 for pool in pools if pool.remove_key(key))


def _is_db_provider_key_id(key_id: object) -> bool:
    return isinstance(key_id, str) and bool(key_id) and not key_id.startswith("env:")


async def _list_route_bound_db_key_ids(operational_store: OperationalStore) -> set[str]:
    """Return DB provider-key ids reserved by provider route configs."""
    key_ids: set[str] = set()
    for rows in (
        await operational_store.list_all_provider_route_configs(),
        await operational_store.list_all_provider_route_candidates(),
    ):
        for row in rows:
            key_id = row.get("api_key_id")
            if _is_db_provider_key_id(key_id):
                key_ids.add(key_id)
    # Local engines do not have candidate rows. A key pinned to one
    # must not be injected into unrelated adapters on the next refresh.
    from serving.config import nimbus_routes

    if hasattr(operational_store, "get_setting"):
        row = await operational_store.get_setting(nimbus_routes.SETTING_KEY)
        if row is not None and isinstance(row["value"], str):
            key_ids.update(nimbus_routes.pinned_keys(nimbus_routes.decode(row["value"])))
    return key_ids


async def providers_with_shared_db_keys(operational_store: OperationalStore) -> frozenset[str]:
    """Return the providers whose active Keys-tab keys boot injects into catalog routes.

    The keys :func:`apply_db_keys_at_boot` seeds into every adapter not bound to
    a route key: active rows that no provider route config or candidate pins.
    Read before the catalog registers, so a route left without a key of its
    own can be judged before anything is built from it. Store errors propagate.
    """
    bound = await _list_route_bound_db_key_ids(operational_store)
    rows = await operational_store.list_provider_keys(None)
    return frozenset(
        normalize_key_provider(row.provider)
        for row in rows
        if row.status == "active" and row.id not in bound
    )


async def load_min_role_declarations(operational_store: OperationalStore) -> None:
    """Load every known provider's tier declarations and reconcile the live pools.

    Idempotent by construction — each provider's map is replaced wholesale and the
    sweep re-derives every pool entry — so it is safe (and necessary) to call more
    than once per boot. ``_known_providers`` grows as adapters register, and a
    provider can first become known *after* ``apply_db_keys_at_boot`` has run: a
    built-in provider with no YAML route and no provider-definition row is
    registered only when its persisted runtime route is restored, which bootstrap
    does afterwards. Loading once would leave every key on that restored route at
    ``free`` after every restart.

    Failures are per provider and non-fatal: the keys keep their current tiers, and
    the next call (a later mutation, or the next restart) applies the stored ones.
    """
    with _lock:
        providers = list(_known_providers)

    for provider in providers:
        await load_min_role_declarations_for_provider(operational_store, provider)


async def load_min_role_declarations_for_provider(
    operational_store: OperationalStore,
    provider: str,
) -> None:
    """Load one provider's tier declarations and reconcile its live pools.

    Called for a provider that is about to become known — a live admin route
    install can be the first time the gateway ever hears of it, long after boot,
    and registration can only reconcile against what is cached. Without this, a
    built-in provider with reserved DB keys but no YAML or persisted route would
    hand those keys to every tier until the next restart.
    """
    try:
        env_min_roles = await operational_store.list_provider_env_key_min_roles(provider)
    except Exception as exc:
        logger.warning(
            "dynamic_keys: failed to load env key tier reservations for provider=%s; "
            "env keys stay unreserved: %s",
            provider,
            exc,
        )
    else:
        # Load unconditionally, including an empty map: the loaders replace the
        # provider's declarations, so skipping the empty case would keep a stale
        # reservation alive after the last row for it was deleted.
        load_env_key_min_roles(provider, env_min_roles)
        if env_min_roles:
            logger.info(
                "dynamic_keys: applied %d env key tier reservation(s) for provider=%s",
                len(env_min_roles),
                provider,
            )
    try:
        db_min_roles = await operational_store.list_provider_key_min_roles(provider)
    except Exception as exc:
        logger.warning(
            "dynamic_keys: failed to load DB key tier reservations for provider=%s; "
            "those keys stay unreserved: %s",
            provider,
            exc,
        )
        return
    reserved = {k: v for k, v in db_min_roles.items() if v and v != DEFAULT_MIN_ROLE}
    load_db_key_min_roles(provider, reserved)
    if reserved:
        logger.info(
            "dynamic_keys: applied %d DB key tier reservation(s) for provider=%s",
            len(reserved),
            provider,
        )


async def apply_db_keys_at_boot(operational_store: OperationalStore) -> None:
    """Pull persisted provider keys and seed each registered adapter's pool.

    Called once during application bootstrap after the model registry has
    been loaded. Failures for one provider do not affect the others.
    """
    # Tier declarations first, and outside the route-bound guard below: pools were
    # already seeded from adapter config at registry load, so a DB fault that skips
    # DB-key seeding must not also leave a reserved key serving every tier. Loading
    # them here also means a route installed later — which builds its pool from the
    # provider's whole key set — can be tiered from memory, with no DB read inside
    # the registry lock. Bootstrap calls ``load_min_role_declarations`` again once
    # persisted routes are restored, for providers only those routes make known.
    await load_min_role_declarations(operational_store)

    with _lock:
        providers = list(_known_providers)

    try:
        route_bound_key_ids = await _list_route_bound_db_key_ids(operational_store)
    except Exception as exc:
        logger.warning(
            "dynamic_keys: failed to load route-bound provider key ids; "
            "skipping DB key boot seeding to avoid global key leakage: %s",
            exc,
        )
        return

    for provider in providers:
        try:
            disabled_hashes = await operational_store.list_disabled_provider_env_key_hashes(
                provider
            )
        except Exception as exc:
            logger.warning(
                "dynamic_keys: failed to load disabled env keys for provider=%s: %s",
                provider,
                exc,
            )
            disabled_hashes = set()
        if disabled_hashes:
            with _lock:
                _disabled_env_key_hashes[provider] = set(disabled_hashes)
            # Promote pool-less single-key adapters whose static key is disabled
            # and strip disabled keys from every pool, so the legacy single-key
            # path can never serve a tombstoned env key after a restart.
            enforce_disabled_static_keys(provider, set(disabled_hashes))

        try:
            keys = await operational_store.list_provider_keys_full(
                provider,
                exclude_ids=route_bound_key_ids,
            )
        except Exception as exc:
            logger.warning(
                "dynamic_keys: failed to load DB keys for provider=%s: %s",
                provider,
                exc,
            )
            continue
        if not keys:
            continue
        # No tier argument: the declarations were loaded above, and every
        # ``add_key_to_provider`` ends in the reconciliation sweep that applies them.
        added = 0
        for key in keys:
            added += add_key_to_provider(provider, key)
        if added:
            logger.info(
                "dynamic_keys: seeded %d DB key(s) into provider=%s pools",
                len(keys),
                provider,
            )


def keyless_registration_mark() -> int:
    """The number of the latest key-less registration, to pass to ``reconcile_db_keys``.

    Taken before a database snapshot's first read, it parts the routes that
    snapshot can judge from those registered since: a route registered later
    may be of a provider created after the snapshot, which it does not show.
    """
    with _lock:
        return _keyless_registrations


def _judged_keyless_locked(registered_by: int | None) -> dict[str, set[int]]:
    """The key-less adapters registered at or before *registered_by* (all for None), by provider."""
    judged: dict[str, set[int]] = {}
    for provider, tracked in _keyless_adapter_ids.items():
        ids = {
            adapter_id
            for adapter_id, number in tracked.items()
            if registered_by is None or number <= registered_by
        }
        if ids:
            judged[provider] = ids
    return judged


async def _providers_recorded_without_key(operational_store: OperationalStore) -> set[str]:
    """The custom providers recorded as serving without a key, and active."""
    return {
        row.provider
        for row in await operational_store.list_provider_definitions()
        if row.status == "active" and getattr(row, "serves_without_key", False) is True
    }


def _refuse_without_key_locked(adapter: object) -> bool:
    """Give a key-less *adapter* an empty key pool, so it refuses every request; whether it could.

    The adapter's own way to a pool seeds it with a key, so it is seeded with a
    random stand-in that is taken out again at once: nothing awaits in between,
    so no request can be sent with it. A key added later joins the pool.
    """
    attach = getattr(adapter, "add_runtime_key", None)
    if not callable(attach):
        return False
    stand_in = f"unused-{secrets.token_hex(16)}"
    if not attach(stand_in):
        return False
    pool = getattr(adapter, "_key_pool", None)
    if pool is None:
        return False
    pool.remove_key(stand_in)
    return True


class ProviderKeysChangedError(RuntimeError):
    """An administrator changed a provider's keys here after the snapshot's reads began.

    That provider keeps its keys; every other one in the snapshot was applied.
    """


@dataclass(frozen=True)
class DbKeysSnapshot:
    """Consistent provider credential snapshot split into fast tightening and full commit."""

    snapshots: dict[str, ProviderKeyState]
    judge_keyless: bool
    serving_without_key: set[str]
    unread: Exception | None
    keyless_registered_by: int | None
    epoch: str | None = None
    provider_revision: int | None = None
    emptied_adapter_ids: set[int] = field(default_factory=set)
    bound_key_ids: frozenset[str] = frozenset()
    # ``admin_key_change_marks`` before the first read.
    admin_key_changes: dict[str, int] = field(default_factory=dict)


def _is_stale_provider_snapshot_locked(snapshot: DbKeysSnapshot) -> bool:
    return _stamp_is_stale_locked(snapshot.epoch, snapshot.provider_revision)


async def read_db_keys_snapshot(
    operational_store: OperationalStore,
    *,
    keyless_registered_by: int | None = None,
    epoch: str | None = None,
    provider_revision: int | None = None,
    admin_key_changes: dict[str, int] | None = None,
) -> DbKeysSnapshot:
    """Read every known provider's credential state from one consistent store view.

    *admin_key_changes* (:func:`admin_key_change_marks`) must be given when
    *operational_store* reads a transaction whose snapshot is already taken.
    """
    if admin_key_changes is None:
        admin_key_changes = admin_key_change_marks()
    providers = sorted(get_known_providers())
    bound_ids = await _list_route_bound_db_key_ids(operational_store)
    snapshots = await operational_store.list_provider_key_states(providers, bound_ids=bound_ids)
    # Read last: a failed read can leave the store's transaction unusable.
    with _lock:
        judge_keyless = bool(_judged_keyless_locked(keyless_registered_by))
    serving_without_key: set[str] = set()
    unread: Exception | None = None
    if judge_keyless:
        try:
            serving_without_key = await _providers_recorded_without_key(operational_store)
        except Exception as exc:
            unread = exc
    return DbKeysSnapshot(
        snapshots=snapshots,
        judge_keyless=judge_keyless,
        serving_without_key=serving_without_key,
        unread=unread,
        keyless_registered_by=keyless_registered_by,
        epoch=epoch,
        provider_revision=provider_revision,
        bound_key_ids=frozenset(bound_ids),
        admin_key_changes=admin_key_changes,
    )


def apply_db_keys_tightening(snapshot: DbKeysSnapshot) -> None:
    """Immediately enforce revocations, disables, and stricter key tiers before slow builds.

    Never adds new or re-enabled keys, lowers a min-role tier, or releases an
    empty pool back to keyless mode; relaxations wait for :func:`commit_db_keys_snapshot`.
    A provider whose keys an administrator changed here since the snapshot was
    taken is left as it is: the commit reports it, and the next read applies it.
    """
    global _credential_mutation_seq
    with _lock:
        if _is_stale_provider_snapshot_locked(snapshot):
            return
        _credential_mutation_seq += 1
        judged = (
            _judged_keyless_locked(snapshot.keyless_registered_by) if snapshot.judge_keyless else {}
        )
        for provider, (active, shared, disabled, env_roles, db_roles) in snapshot.snapshots.items():
            if _admin_changed_since_locked(snapshot, provider):
                continue
            if disabled:
                _disabled_env_key_hashes.setdefault(provider, set()).update(disabled)
            if env_roles:
                env_bucket = _env_key_min_roles.setdefault(provider, {})
                for key_hash, role in env_roles.items():
                    if role and role != DEFAULT_MIN_ROLE:
                        prev = env_bucket.get(key_hash, DEFAULT_MIN_ROLE)
                        if ROLE_RANK.get(role, 0) > ROLE_RANK.get(prev, 0):
                            env_bucket[key_hash] = role
            if db_roles:
                db_bucket = _db_key_min_roles.setdefault(provider, {})
                for raw_key, role in db_roles.items():
                    if role and role != DEFAULT_MIN_ROLE:
                        prev = db_bucket.get(raw_key, DEFAULT_MIN_ROLE)
                        if ROLE_RANK.get(role, 0) > ROLE_RANK.get(prev, 0):
                            db_bucket[raw_key] = role

            effective_disabled = _disabled_env_key_hashes.get(provider, set())
            injection_disabled = _db_injection_disabled_adapter_ids.get(provider, set())
            keyless = judged.get(provider, set())
            sends_none = provider in snapshot.serving_without_key and not effective_disabled
            for adapter in _adapters_by_provider.get(provider, []):
                sources = _adapter_key_sources[provider][id(adapter)]
                allowed = {
                    key for key in sources.env if env_key_hash(key) not in effective_disabled
                }
                allowed |= sources.bound_db & active
                if id(adapter) not in injection_disabled:
                    allowed |= shared
                pool = getattr(adapter, "_key_pool", None)
                if pool is None:
                    current = set(_gather_static_keys(adapter))
                    if current - allowed:
                        ensure = getattr(adapter, "ensure_key_pool", None)
                        pool = ensure() if callable(ensure) else None
                    elif not current and id(adapter) in keyless and not sends_none:
                        _refuse_without_key_locked(adapter)
                        continue
                    if pool is None:
                        continue
                present = set(pool.snapshot_keys())
                to_remove = present - allowed
                if to_remove:
                    for key in to_remove:
                        pool.remove_key(key)
                    if not pool.snapshot_keys():
                        snapshot.emptied_adapter_ids.add(id(adapter))
            _apply_min_roles_locked(provider)


def commit_db_keys_snapshot(snapshot: DbKeysSnapshot) -> None:
    """Publish the full credential snapshot (including additions and relaxations) after builds.

    A provider whose keys an administrator changed here since the snapshot was
    taken is left as it is: publishing the older state would undo the change.

    Raises:
        ProviderKeysChangedError: There was such a provider. The snapshot must be
            read again, even if no database revision moves after it.
    """
    global _credential_mutation_seq
    unstopped: set[str] = set()
    changed: list[str] = []
    unrevoked: set[str] = set()
    with _lock:
        if _is_stale_provider_snapshot_locked(snapshot):
            return
        judged = (
            _judged_keyless_locked(snapshot.keyless_registered_by) if snapshot.judge_keyless else {}
        )
        for provider, (active, shared, disabled, env_roles, db_roles) in snapshot.snapshots.items():
            if _admin_changed_since_locked(snapshot, provider):
                changed.append(provider)
                continue
            _disabled_env_key_hashes[provider] = set(disabled)
            _env_key_min_roles[provider] = dict(env_roles)
            _db_key_min_roles[provider] = {
                key: role for key, role in db_roles.items() if role and role != DEFAULT_MIN_ROLE
            }
            injection_disabled = _db_injection_disabled_adapter_ids.get(provider, set())
            keyless = judged.get(provider, set())
            sends_none = provider in snapshot.serving_without_key and not disabled
            for adapter in _adapters_by_provider.get(provider, []):
                sources = _adapter_key_sources[provider][id(adapter)]
                desired = {key for key in sources.env if env_key_hash(key) not in disabled}
                desired |= sources.bound_db & active
                if id(adapter) not in injection_disabled:
                    desired |= shared
                pool = getattr(adapter, "_key_pool", None)
                found_empty = pool is not None and not pool.snapshot_keys()
                if pool is None:
                    current = set(_gather_static_keys(adapter))
                    if current == desired:
                        if (
                            not desired
                            and id(adapter) in keyless
                            and not sends_none
                            and not _refuse_without_key_locked(adapter)
                        ):
                            unstopped.add(provider)
                        continue
                    ensure = getattr(adapter, "ensure_key_pool", None)
                    pool = ensure() if callable(ensure) else None
                    if pool is None and desired:
                        for key in desired:
                            _attach_key_to_adapter_locked(adapter, key, disabled)
                        pool = getattr(adapter, "_key_pool", None)
                    if pool is None:
                        # An adapter kind without a key pool keeps the key it was
                        # built with. Reported once every other provider has its keys.
                        if current - desired:
                            unrevoked.add(provider)
                        continue
                present = set(pool.snapshot_keys())
                for key in present - desired:
                    pool.remove_key(key)
                for key in sorted(desired - present):
                    pool.add_key(key)
                if (
                    found_empty
                    and id(adapter) not in snapshot.emptied_adapter_ids
                    and not desired
                    and id(adapter) in keyless
                    and sends_none
                ):
                    # Recorded as taking no key again, with none to hold: the
                    # empty pool goes, and the route sends none again.
                    adapter._key_pool = None
            _db_injected_keys[provider] = set(active)
            _apply_min_roles_locked(provider)
        _advance_commit_stamp_locked(snapshot.epoch, snapshot.provider_revision)
        _credential_mutation_seq += 1
    if unrevoked:
        raise RuntimeError(
            "Provider adapter cannot stop using a revoked key: " + ", ".join(sorted(unrevoked))
        ) from snapshot.unread
    if unstopped:
        raise RuntimeError(
            "Provider adapter cannot stop sending requests without a key: "
            + ", ".join(sorted(unstopped))
        ) from snapshot.unread
    if snapshot.unread is not None:
        raise RuntimeError(
            "Could not read which providers serve without a key; their routes refuse "
            "requests until it can be read"
        ) from snapshot.unread
    if changed:
        raise ProviderKeysChangedError(
            "Provider keys changed while their snapshot was applied: " + ", ".join(changed)
        )


async def reconcile_db_keys(
    operational_store: OperationalStore, *, keyless_registered_by: int | None = None
) -> None:
    """Publish a strict database snapshot, including revocations and empty sets.

    Read every provider before changing a pool. Failures propagate to the
    routing synchronizer so an incomplete read is never acknowledged. Only
    provider-wide DB keys enter unbound adapters; pinned DB keys stay with their
    owning adapters, and environment keys stay with their configured owners.
    Keys an administrator changes here meanwhile are read again.

    Raises:
        ProviderKeysChangedError: They changed during every read.
    """
    for attempt in range(_RECONCILE_READS):
        snapshot = await read_db_keys_snapshot(
            operational_store,
            keyless_registered_by=keyless_registered_by,
        )
        apply_db_keys_tightening(snapshot)
        try:
            commit_db_keys_snapshot(snapshot)
            return
        except ProviderKeysChangedError:
            if attempt == _RECONCILE_READS - 1:
                raise
