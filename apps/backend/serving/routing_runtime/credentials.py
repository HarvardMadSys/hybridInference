"""Credential resolution, provider loading, and atomic key-pool staging for routing bundles."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from serving.adapters import OpenAICompatAdapter, dynamic_keys, provider_registry

from .errors import (
    RoutingBadRequestError,
    RoutingConflictError,
    RoutingUnavailableError,
    RoutingValidationError,
)
from .provider_specs import (
    OPENROUTER_PROVIDER_RE,
    PROVIDER_TARGETS,
    config_managed_provider_names,
    config_route_provider_labels,
    configured_provider_specs,
)
from .snapshot import SnapshotStamp, has_async_store_method

if TYPE_CHECKING:
    from collections.abc import Sequence

    from .bundle import PublishedModelBundle

__all__ = [
    "ResolvedCredentials",
    "adapter_sends_no_key",
    "commit_bundle_key_pools",
    "load_unsynced_provider",
    "resolve_route_credentials",
    "serves_without_keys",
    "stage_provider_credential_state",
]


@dataclass(frozen=True, slots=True)
class ResolvedCredentials:
    """Staged credential material resolved offline before bundle publication."""

    api_key: str | None
    api_keys: list[str] | None
    active_keys_for_fp: list[str] | None
    withhold_inactive_from: set[str] | frozenset[str] | None = None
    serves_without_key: bool = False
    key_provider: str = ""
    db_keys_to_mark: tuple[str, ...] = ()
    bound_db_keys: tuple[str, ...] = ()
    owned_env_keys: tuple[str, ...] = ()
    active_db_keys: frozenset[str] | None = None
    shared_db_keys: frozenset[str] | None = None
    disabled_env_hashes: frozenset[str] | None = None
    provider_serves_without_key: bool | None = None
    staged_env_tiers: dict[str, str] | None = None
    staged_db_tiers: dict[str, str] | None = None


def _unique_strings(values: Sequence[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for val in values:
        if val in seen:
            continue
        seen.add(val)
        out.append(val)
    return out


def adapter_sends_no_key(adapter: Any) -> bool:
    """Return whether *adapter* has no key pool and no configured API keys."""
    cfg = getattr(adapter, "config", None)
    pool = getattr(adapter, "_key_pool", None)
    return bool(
        pool is None and not getattr(cfg, "api_key", None) and not getattr(cfg, "api_keys", None)
    )


def _joins_provider_keys(adapter: Any) -> bool:
    return isinstance(adapter, OpenAICompatAdapter) or hasattr(adapter, "_key_pool")


async def serves_without_keys(op_store: Any, key_provider: str) -> bool:
    """Return whether an active custom provider serves without any configured API keys."""
    if provider_registry.get_provider_definition(key_provider) is None:
        return False
    if dynamic_keys.env_key_candidates(key_provider):
        return False
    try:
        definition = await op_store.get_provider_definition(key_provider)
        if (
            definition is None
            or definition.status != "active"
            or getattr(definition, "serves_without_key", None) is not True
        ):
            return False
        if await op_store.list_provider_keys(key_provider):
            return False
        disabled_env = await op_store.list_disabled_provider_env_key_hashes(key_provider)
    except Exception as exc:
        raise RoutingUnavailableError(
            f"Failed to load provider keys for {key_provider}: {exc}"
        ) from exc
    return not disabled_env


async def load_unsynced_provider(op_store: Any, provider: str) -> None:
    """Load an active custom provider definition from *op_store* if not yet registered locally."""
    if (
        op_store is None
        or not provider
        or provider_registry.get_provider_definition(provider) is not None
        or provider in PROVIDER_TARGETS
        or provider in dynamic_keys.get_known_providers()
        or OPENROUTER_PROVIDER_RE.fullmatch(provider) is None
    ):
        return
    try:
        row = await op_store.get_provider_definition(provider)
    except Exception as exc:
        raise RoutingUnavailableError(
            f"Failed to load the definition of provider {provider}: {exc}"
        ) from exc
    if row is None or getattr(row, "status", "active") != "active":
        return
    specs = configured_provider_specs()
    if provider in config_managed_provider_names(
        specs
    ) and provider not in config_route_provider_labels(specs):
        return
    provider_registry.register_provider_definition(row)


async def resolve_route_credentials(
    op_store: Any,
    *,
    key_provider: str,
    api_key_id: str | None,
    restoring: bool = True,
    nimbus_keyless: bool = False,
    bound_db_key_ids: frozenset[str] | set[str] | None = None,
    respect_live_disabled_cache: bool = False,
) -> ResolvedCredentials:
    """Resolve credential material privately without mutating live pools pre-publish."""
    if nimbus_keyless and api_key_id is None:
        return ResolvedCredentials(
            api_key=None,
            api_keys=None,
            active_keys_for_fp=None,
            serves_without_key=False,
            key_provider=key_provider,
        )

    env_min_roles: dict[str, str] | None = None
    db_min_roles: dict[str, str] | None = None
    if has_async_store_method(op_store, "list_provider_env_key_min_roles"):
        try:
            env_min_roles = dict(await op_store.list_provider_env_key_min_roles(key_provider))
        except Exception as exc:
            raise RoutingUnavailableError(
                f"Failed to read env key tier reservations for {key_provider}: {exc}"
            ) from exc
    if has_async_store_method(op_store, "list_provider_key_min_roles"):
        try:
            db_min_roles = dict(await op_store.list_provider_key_min_roles(key_provider))
        except Exception as exc:
            raise RoutingUnavailableError(
                f"Failed to read DB key tier reservations for {key_provider}: {exc}"
            ) from exc

    has_disabled_env_api = has_async_store_method(op_store, "list_disabled_provider_env_key_hashes")
    try:
        disabled_hashes = (
            set(await op_store.list_disabled_provider_env_key_hashes(key_provider))
            if has_disabled_env_api
            else set()
        )
    except Exception as exc:
        raise RoutingUnavailableError(
            f"Failed to load disabled env keys for {key_provider}: {exc}"
        ) from exc
    try:
        active_db_list = list(await op_store.list_provider_keys_full(key_provider))
        if bound_db_key_ids is not None:
            bound_ids = set(bound_db_key_ids)
        elif has_async_store_method(
            op_store, "list_all_provider_route_configs"
        ) and has_async_store_method(op_store, "list_all_provider_route_candidates"):
            bound_ids = set(await dynamic_keys._list_route_bound_db_key_ids(op_store))
        else:
            bound_ids = set()
        excluded_key_ids = bound_ids
        try:
            shared_db_list = list(
                await op_store.list_provider_keys_full(
                    key_provider,
                    exclude_ids=excluded_key_ids,
                )
            )
        except TypeError:
            if bound_ids and api_key_id is None:
                raise
            shared_db_list = list(active_db_list)
    except Exception as exc:
        raise RoutingUnavailableError(
            f"Failed to load provider keys for {key_provider}: {exc}"
        ) from exc

    active_db_set = frozenset(active_db_list)
    shared_db_set = frozenset(shared_db_list)
    authoritative_disabled_hashes = frozenset(disabled_hashes) if has_disabled_env_api else None
    configured_provider_env = tuple(
        _unique_strings(
            [k for k in dynamic_keys.configured_env_keys_for_provider(key_provider) if k.strip()]
        )
    )
    all_env_candidates = _unique_strings(
        [k for k in dynamic_keys.env_key_candidates(key_provider) if k.strip()]
    )
    active_env: list[str] = []
    for raw in all_env_candidates:
        h = dynamic_keys.env_key_hash(raw)
        if h in disabled_hashes or (
            (respect_live_disabled_cache or not has_disabled_env_api)
            and dynamic_keys.is_env_key_disabled(key_provider, h)
        ):
            continue
        active_env.append(raw)

    if api_key_id is None:
        staged_db_keys = tuple(shared_db_list)
        combined = _unique_strings([k for k in [*active_env, *shared_db_list] if k.strip()])
        if not combined:
            if await serves_without_keys(op_store, key_provider):
                return ResolvedCredentials(
                    api_key=None,
                    api_keys=None,
                    active_keys_for_fp=None,
                    serves_without_key=True,
                    key_provider=key_provider,
                    db_keys_to_mark=staged_db_keys,
                    owned_env_keys=configured_provider_env,
                    active_db_keys=active_db_set,
                    shared_db_keys=shared_db_set,
                    disabled_env_hashes=authoritative_disabled_hashes,
                    provider_serves_without_key=True,
                    staged_env_tiers=env_min_roles,
                    staged_db_tiers=db_min_roles,
                )
            if restoring:
                return ResolvedCredentials(
                    api_key=None,
                    api_keys=[],
                    active_keys_for_fp=[],
                    key_provider=key_provider,
                    db_keys_to_mark=staged_db_keys,
                    owned_env_keys=configured_provider_env,
                    active_db_keys=active_db_set,
                    shared_db_keys=shared_db_set,
                    disabled_env_hashes=authoritative_disabled_hashes,
                    provider_serves_without_key=False,
                    staged_env_tiers=env_min_roles,
                    staged_db_tiers=db_min_roles,
                )
            raise RoutingBadRequestError(f"No API keys configured for provider {key_provider!r}")
        return ResolvedCredentials(
            api_key=None,
            api_keys=combined,
            active_keys_for_fp=combined,
            key_provider=key_provider,
            db_keys_to_mark=staged_db_keys,
            owned_env_keys=configured_provider_env,
            active_db_keys=active_db_set,
            shared_db_keys=shared_db_set,
            disabled_env_hashes=authoritative_disabled_hashes,
            staged_env_tiers=env_min_roles,
            staged_db_tiers=db_min_roles,
        )

    if api_key_id.startswith("env:"):
        for raw in active_env:
            if dynamic_keys.env_key_id(raw) == api_key_id:
                return ResolvedCredentials(
                    api_key=None,
                    api_keys=[raw],
                    active_keys_for_fp=[raw],
                    key_provider=key_provider,
                    owned_env_keys=(raw,),
                    active_db_keys=active_db_set,
                    shared_db_keys=shared_db_set,
                    disabled_env_hashes=authoritative_disabled_hashes,
                    staged_env_tiers=env_min_roles,
                    staged_db_tiers=db_min_roles,
                )
        if restoring:
            for raw in all_env_candidates:
                if dynamic_keys.env_key_id(raw) == api_key_id:
                    return ResolvedCredentials(
                        api_key=None,
                        api_keys=[raw],
                        active_keys_for_fp=[],
                        withhold_inactive_from=frozenset(active_env),
                        key_provider=key_provider,
                        owned_env_keys=(raw,),
                        active_db_keys=active_db_set,
                        shared_db_keys=shared_db_set,
                        disabled_env_hashes=authoritative_disabled_hashes,
                        staged_env_tiers=env_min_roles,
                        staged_db_tiers=db_min_roles,
                    )
        raise RoutingValidationError("Env provider key not found")

    row = await op_store.get_provider_key_full(api_key_id)
    if row is None:
        raise RoutingValidationError("Provider key not found")
    row_provider, raw_key = row
    if row_provider != key_provider:
        raise RoutingBadRequestError(
            f"Provider key belongs to {row_provider!r}, expected {key_provider!r}"
        )
    if raw_key not in active_db_set:
        if not restoring:
            raise RoutingConflictError("Provider key is disabled")
        return ResolvedCredentials(
            api_key=None,
            api_keys=[raw_key],
            active_keys_for_fp=[],
            withhold_inactive_from=set(active_db_set),
            key_provider=key_provider,
            db_keys_to_mark=(raw_key,),
            bound_db_keys=(raw_key,),
            active_db_keys=active_db_set,
            shared_db_keys=shared_db_set,
            disabled_env_hashes=authoritative_disabled_hashes,
            staged_env_tiers=env_min_roles,
            staged_db_tiers=db_min_roles,
        )
    return ResolvedCredentials(
        api_key=None,
        api_keys=[raw_key],
        active_keys_for_fp=[raw_key],
        key_provider=key_provider,
        db_keys_to_mark=(raw_key,),
        bound_db_keys=(raw_key,),
        active_db_keys=active_db_set,
        shared_db_keys=shared_db_set,
        disabled_env_hashes=authoritative_disabled_hashes,
        staged_env_tiers=env_min_roles,
        staged_db_tiers=db_min_roles,
    )


async def stage_provider_credential_state(
    op_store: Any,
    *,
    key_provider: str,
    bound_db_key_ids: frozenset[str] | None,
) -> ResolvedCredentials | None:
    """Stage authoritative DB credential revocations/restorations for catalog endpoints."""
    if (
        op_store is None
        or not key_provider
        or not has_async_store_method(op_store, "list_provider_keys_full")
        or not has_async_store_method(op_store, "list_disabled_provider_env_key_hashes")
    ):
        return None
    env_min_roles: dict[str, str] | None = None
    db_min_roles: dict[str, str] | None = None
    if has_async_store_method(op_store, "list_provider_env_key_min_roles"):
        env_min_roles = dict(await op_store.list_provider_env_key_min_roles(key_provider))
    if has_async_store_method(op_store, "list_provider_key_min_roles"):
        db_min_roles = dict(await op_store.list_provider_key_min_roles(key_provider))
    disabled_hashes = frozenset(await op_store.list_disabled_provider_env_key_hashes(key_provider))
    active_db_list = list(await op_store.list_provider_keys_full(key_provider))
    if bound_db_key_ids is not None:
        bound_ids = set(bound_db_key_ids)
    elif has_async_store_method(
        op_store, "list_all_provider_route_configs"
    ) and has_async_store_method(op_store, "list_all_provider_route_candidates"):
        bound_ids = set(await dynamic_keys._list_route_bound_db_key_ids(op_store))
    else:
        bound_ids = set()
    excluded_key_ids = bound_ids
    try:
        shared_db_list = list(
            await op_store.list_provider_keys_full(
                key_provider,
                exclude_ids=excluded_key_ids,
            )
        )
    except TypeError:
        shared_db_list = list(active_db_list)
    configured_provider_env = tuple(
        _unique_strings(
            [k for k in dynamic_keys.configured_env_keys_for_provider(key_provider) if k.strip()]
        )
    )
    return ResolvedCredentials(
        api_key=None,
        api_keys=None,
        active_keys_for_fp=None,
        key_provider=key_provider,
        db_keys_to_mark=tuple(shared_db_list),
        owned_env_keys=configured_provider_env,
        active_db_keys=frozenset(active_db_list),
        shared_db_keys=frozenset(shared_db_list),
        disabled_env_hashes=disabled_hashes,
        staged_env_tiers=env_min_roles,
        staged_db_tiers=db_min_roles,
    )


def commit_bundle_key_pools(
    bundle: PublishedModelBundle,
    *,
    staged_creds: Sequence[ResolvedCredentials] = (),
    stamp: SnapshotStamp | None = None,
    expected_mutation_mark: int | None = None,
) -> bool:
    """Commit staged key pools and adapter registrations atomically with *bundle*."""
    staged_items: list[
        tuple[str, tuple[str, ...], dict[str, str] | None, dict[str, str] | None]
    ] = []
    staged_bound_db_keys: dict[str, set[str]] = {}
    staged_provider_snapshots: dict[
        str,
        tuple[
            frozenset[str],
            frozenset[str],
            frozenset[str] | None,
            bool | None,
        ],
    ] = {}
    unpinned_env_by_provider: dict[str, tuple[str, ...]] = {}
    pinned_env_by_key_id: dict[str, tuple[str, ...]] = {}
    for cred in staged_creds:
        if cred.key_provider:
            staged_items.append(
                (
                    cred.key_provider,
                    cred.db_keys_to_mark,
                    cred.staged_env_tiers,
                    cred.staged_db_tiers,
                )
            )
            if cred.bound_db_keys:
                staged_bound_db_keys.setdefault(cred.key_provider, set()).update(cred.bound_db_keys)
            if cred.owned_env_keys:
                if len(cred.owned_env_keys) == 1:
                    pinned_env_by_key_id[dynamic_keys.env_key_id(cred.owned_env_keys[0])] = (
                        cred.owned_env_keys
                    )
                prev_unpinned = unpinned_env_by_provider.get(cred.key_provider, ())
                if len(cred.owned_env_keys) >= len(prev_unpinned):
                    unpinned_env_by_provider[cred.key_provider] = cred.owned_env_keys
            if cred.active_db_keys is not None and cred.shared_db_keys is not None:
                prev_snap = staged_provider_snapshots.get(cred.key_provider)
                prov_keyless = cred.provider_serves_without_key
                if prov_keyless is None and prev_snap is not None:
                    prov_keyless = prev_snap[3]
                staged_provider_snapshots[cred.key_provider] = (
                    cred.active_db_keys,
                    cred.shared_db_keys,
                    cred.disabled_env_hashes,
                    prov_keyless,
                )
    known_providers: list[str] = []
    adapter_registrations: list[tuple[str, object, bool, str | None, bool]] = []
    adapter_owned_env_keys: dict[int, tuple[str, ...]] = {}
    for ep in bundle.endpoints:
        if ep.spec.origin == "nimbus_local" and ep.spec.api_key_id is None:
            continue
        known_providers.append(ep.spec.key_provider)
        if _joins_provider_keys(ep.adapter):
            serves_without_key = bool(
                ep.spec.origin in ("runtime_candidate", "catalog_override")
                and ep.spec.api_key_id is None
                and adapter_sends_no_key(ep.adapter)
            )
            if (
                ep.spec.origin in ("runtime_candidate", "catalog_override")
                and ep.spec.api_key_id is None
            ):
                prov_env = unpinned_env_by_provider.get(ep.spec.key_provider)
                if prov_env:
                    adapter_owned_env_keys[id(ep.adapter)] = prov_env
            elif ep.spec.api_key_id is not None and ep.spec.api_key_id.startswith("env:"):
                pin_env = pinned_env_by_key_id.get(ep.spec.api_key_id)
                if pin_env:
                    adapter_owned_env_keys[id(ep.adapter)] = pin_env
            adapter_registrations.append(
                (
                    ep.spec.key_provider,
                    ep.adapter,
                    ep.spec.api_key_id is None,
                    ep.spec.api_key_id,
                    serves_without_key,
                )
            )
    return dynamic_keys.commit_staged_bundle_credentials(
        staged_items=staged_items,
        adapter_registrations=adapter_registrations,
        known_providers=known_providers,
        adapter_owned_env_keys=adapter_owned_env_keys,
        staged_bound_db_keys=staged_bound_db_keys,
        staged_provider_snapshots=staged_provider_snapshots,
        expected_mutation_mark=expected_mutation_mark,
        epoch=stamp.epoch if stamp is not None else None,
        provider_revision=stamp.provider_revision if stamp is not None else 0,
    )
