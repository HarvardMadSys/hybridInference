"""RoutingReconciler: sole publisher of live routing bundles across all runtime triggers."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from types import MappingProxyType
from typing import Any

from routing.dependencies import RouterBuildDependencies
from routing.observability import noop_task_tracker
from routing.routers import FixedRouter, ManagedRouter
from serving.adapters import dynamic_keys, provider_registry
from serving.admin.provider_quotas import resolve_serving_quota_fetcher
from serving.config import app_config, nimbus_routes, revisions
from serving.config.offload_routes import offload_route_setting_key
from serving.config.settings import VALID_ROLES
from serving.observability import detached_tasks
from serving.servers.registry import _make_adapter
from serving.servers.routewise_compat import routewise_router_for
from serving.utils.logging import get_logger
from serving.utils.workers import configured_worker_count

from .bundle import (
    LiveRoutingTable,
    PublishedModelBundle,
)
from .compiler import (
    compile_candidate_bundle_with_creds,
    compile_validation_table,
    discard_unused_adapters,
    preflight_proposed_snapshot,
    without_unusable_strategy,
)
from .credentials import (
    ProviderKeyRows,
    ResolvedCredentials,
    commit_bundle_key_pools,
    load_unsynced_provider,
    resolve_route_credentials,
    serves_without_keys,
)
from .errors import (
    EpochChangedError,
    RoutesNotResolvedError,
    RoutingConflictError,
    RoutingUnavailableError,
)
from .fence import RoutingSecurityGate
from .provider_specs import (
    config_managed_provider_names,
    config_route_provider_labels,
    configured_provider_specs,
    warn_of_custom_providers_under_reserved_names,
)
from .refresh import model_router_transition_lock, reload_effective_route_resolvers
from .seeding import (
    CatalogModelInput,
    CatalogModelSeed,
    seed_from_catalog_inputs,
    seed_from_services,
)
from .snapshot import (
    PROVIDERS_SCOPE,
    ROUTEWISE_DEFAULTS_SCOPE,
    RoutingModelSnapshot,
    SnapshotStamp,
    _read_scope,
    model_required_role_setting_key,
)
from .view import (
    CatalogModelBaselineView,
    CatalogRouteBaselineView,
    ReadOnlyRoutingSnapshot,
    build_catalog_baseline_view,
)

logger = get_logger(__name__)

__all__ = [
    "RoutingReconciler",
]


class RoutingReconciler:
    """Sole publisher of runtime routing bundles across startup, sync, restore and Admin writes."""

    def __init__(
        self,
        services: Any,
        *,
        live_table: LiveRoutingTable | None = None,
        adapter_factory: Callable[[str, dict[str, Any]], Any] = _make_adapter,
        catalog_inputs: Sequence[CatalogModelInput] | None = None,
        seed: bool = True,
    ) -> None:
        """Bind *services* to a single ``LiveRoutingTable`` and seed initial catalog routes."""
        self.services = services
        shared_router = getattr(services, "router", None)
        if live_table is None:
            existing_gate = (
                shared_router.dispatch_gate if isinstance(shared_router, FixedRouter) else None
            )
            gate = (
                existing_gate
                if isinstance(existing_gate, RoutingSecurityGate)
                else RoutingSecurityGate()
            )
            live_table = LiveRoutingTable(security_gate=gate)
        self.live_table = live_table
        self.security_gate = live_table.security_gate
        self._adapter_factory = adapter_factory
        if isinstance(shared_router, FixedRouter):
            shared_router.dispatch_gate = self.security_gate
        registry = getattr(services, "model_router_registry", None)
        if registry is not None and getattr(registry, "_dependencies", None) is not None:
            deps = registry._dependencies
            existing_worker_count = getattr(deps, "worker_count", None)
            worker_count = (
                existing_worker_count
                if isinstance(existing_worker_count, int)
                and not isinstance(existing_worker_count, bool)
                else configured_worker_count() or 1
            )
            if (
                getattr(deps, "dispatch_gate", None) is not self.security_gate
                or existing_worker_count != worker_count
            ):
                if isinstance(deps, RouterBuildDependencies):
                    task_tracker = (
                        deps.task_tracker
                        if deps.task_tracker is not noop_task_tracker
                        else detached_tasks.track
                    )
                    registry._dependencies = replace(
                        deps,
                        dispatch_gate=self.security_gate,
                        quota_fetcher_resolver=(
                            deps.quota_fetcher_resolver or resolve_serving_quota_fetcher
                        ),
                        task_tracker=task_tracker,
                        worker_count=worker_count,
                    )
                else:
                    raw_tracker = getattr(deps, "task_tracker", noop_task_tracker)
                    task_tracker = (
                        raw_tracker
                        if callable(raw_tracker) and raw_tracker is not noop_task_tracker
                        else detached_tasks.track
                    )
                    registry._dependencies = RouterBuildDependencies(
                        health_registry=deps.health_registry,
                        dispatch_gate=self.security_gate,
                        quota_fetcher_resolver=(
                            getattr(deps, "quota_fetcher_resolver", None)
                            or resolve_serving_quota_fetcher
                        ),
                        task_tracker=task_tracker,
                        worker_count=worker_count,
                    )
        self._catalog_seeds: dict[str, CatalogModelSeed] = {}
        self._alias_to_catalog: dict[str, str] = {}
        self._explicit_catalog_inputs: dict[str, CatalogModelInput] | None = None
        self._explicit_alias_to_catalog: dict[str, str] = {}
        if catalog_inputs is not None:
            self._explicit_catalog_inputs = {item.model_id: item for item in catalog_inputs}
            for item in catalog_inputs:
                for alias in item.aliases:
                    if alias != item.model_id and alias not in self._explicit_catalog_inputs:
                        self._explicit_alias_to_catalog[alias] = item.model_id
        self._retired_catalog_models: set[str] = set()
        self._retired_catalog_aliases: set[str] = set()
        self._initial_seed_completed: bool = bool(
            getattr(self.live_table, "initial_seed_completed", False)
        )
        self._bound_db_keys_lock = threading.Lock()
        self._bound_db_keys_cache: tuple[str, int, frozenset[str]] | None = None
        if seed:
            self.seed_from_services()

    def cache_bound_db_keys(
        self,
        epoch: str,
        provider_revision: int,
        bound_db_key_ids: frozenset[str],
    ) -> None:
        """Cache global DB key bindings for one ``(epoch, @providers revision)`` pair."""
        with self._bound_db_keys_lock:
            self._bound_db_keys_cache = (epoch, int(provider_revision), frozenset(bound_db_key_ids))

    def get_cached_bound_db_keys(self) -> tuple[str, int, frozenset[str]] | None:
        """Return the cached ``(epoch, provider_revision, bound_db_key_ids)`` tuple, if any."""
        with self._bound_db_keys_lock:
            return self._bound_db_keys_cache

    @property
    def catalog_seeds(self) -> Mapping[str, CatalogModelSeed]:
        """Return immutable catalog boot seeds keyed by canonical model id."""
        return self._catalog_seeds

    def readonly_snapshot(self) -> ReadOnlyRoutingSnapshot:
        """Return an adapter-free immutable snapshot of live bundles and catalog baselines."""
        return self.live_table.readonly_snapshot(catalog_seeds=dict(self._catalog_seeds))

    def catalog_baseline_views(self) -> Mapping[str, CatalogModelBaselineView]:
        """Return adapter-free immutable catalog baseline views keyed by canonical model id."""
        return MappingProxyType(
            {
                mid: build_catalog_baseline_view(seed)
                for mid, seed in list(self._catalog_seeds.items())
            }
        )

    def release_catalog_seeds_for_shutdown(self) -> None:
        """Drop strong references to catalog baseline seeds and inputs during process shutdown."""
        self._catalog_seeds.clear()
        self._alias_to_catalog.clear()
        self._explicit_alias_to_catalog.clear()
        if self._explicit_catalog_inputs is not None:
            self._explicit_catalog_inputs.clear()

    def catalog_route_baseline(
        self, model_id: str, route_id: str
    ) -> CatalogRouteBaselineView | None:
        """Return the immutable boot baseline view for one catalog route, if present."""
        seed = self._catalog_seeds.get(model_id)
        if seed is None:
            return None
        model_view = build_catalog_baseline_view(seed)
        for route_view in model_view.routes:
            if route_view.route_id == route_id:
                return route_view
        return None

    def known_canonical_models(self) -> set[str]:
        """Return all published, seeded, and unretired explicit-catalog canonical model ids."""
        known = set(self.live_table.all_bundles()) | set(self._catalog_seeds)
        if self._explicit_catalog_inputs is not None:
            for mid in self._explicit_catalog_inputs:
                if mid not in self._retired_catalog_models and not self.live_table.is_model_retired(
                    mid
                ):
                    known.add(mid)
        return known

    def seed_from_services(self) -> None:
        """Capture initial boot catalog routes and publish boot bundles into ``LiveRoutingTable``."""
        self._initial_seed_completed = True
        self.live_table.mark_initial_seed_completed()
        if self._explicit_catalog_inputs is not None:
            shared_router = getattr(self.services, "router", None)
            emb_map = getattr(self.services, "embedding_adapters", None)
            seed_from_catalog_inputs(
                list(self._explicit_catalog_inputs.values()),
                shared_router=shared_router if isinstance(shared_router, FixedRouter) else None,
                live_table=self.live_table,
                security_gate=self.security_gate,
                catalog_seeds=self._catalog_seeds,
                alias_to_catalog=self._alias_to_catalog,
                retired_models=self._retired_catalog_models,
                retired_aliases=self._retired_catalog_aliases,
                embedding_adapters=emb_map if isinstance(emb_map, dict) else None,
            )
            return
        seed_from_services(
            self.services,
            live_table=self.live_table,
            security_gate=self.security_gate,
            catalog_seeds=self._catalog_seeds,
            alias_to_catalog=self._alias_to_catalog,
            retired_models=self._retired_catalog_models,
            retired_aliases=self._retired_catalog_aliases,
        )

    def _ensure_catalog_seed(self, model_id: str) -> None:
        """Capture an unseeded catalog route lazily from explicit inputs or legacy services."""
        if self._explicit_catalog_inputs is not None:
            canonical = (
                model_id
                if model_id in self._explicit_catalog_inputs
                else self._explicit_alias_to_catalog.get(model_id, model_id)
            )
            with self.live_table._lock:
                already_published_canonical = canonical in self.live_table._bundles
            if (
                canonical in self._catalog_seeds
                or canonical in self._retired_catalog_models
                or model_id in self._retired_catalog_aliases
                or already_published_canonical
                or self.live_table.is_model_retired(canonical)
                or self.security_gate.is_model_retired(canonical)
            ):
                return
            item = self._explicit_catalog_inputs.get(canonical)
            if item is None:
                return
            shared_router = getattr(self.services, "router", None)
            emb_map = getattr(self.services, "embedding_adapters", None)
            reserved_canonicals = frozenset(
                mid
                for mid in self._explicit_catalog_inputs
                if mid not in self._retired_catalog_models
                and not self.live_table.is_model_retired(mid)
            )
            seed_from_catalog_inputs(
                (item,),
                shared_router=shared_router if isinstance(shared_router, FixedRouter) else None,
                live_table=self.live_table,
                security_gate=self.security_gate,
                catalog_seeds=self._catalog_seeds,
                alias_to_catalog=self._alias_to_catalog,
                retired_models=self._retired_catalog_models,
                retired_aliases=self._retired_catalog_aliases,
                embedding_adapters=emb_map if isinstance(emb_map, dict) else None,
                extra_reserved_canonicals=reserved_canonicals,
            )
            return
        if (
            not self._initial_seed_completed
            and not bool(getattr(self.live_table, "initial_seed_completed", False))
            and not self.live_table.has_published_history
        ):
            self.seed_from_services()

    def _resolve_alias_owner(self, model_id: str) -> str:
        """Resolve a non-canonical alias using active live ownership before static boot seeds."""
        with self.live_table._lock:
            live_owner = self.live_table._alias_to_canonical.get(model_id)
        if live_owner is not None:
            return live_owner
        gate_owner = self.security_gate.alias_owner(model_id)
        if gate_owner is not None:
            return gate_owner
        if model_id in self._alias_to_catalog:
            return self._alias_to_catalog[model_id]
        return self.live_table.canonical_model_id(model_id)

    def canonical_model_id(self, model_id: str) -> str:
        """Resolve *model_id* through canonical models first, then active live and catalog aliases."""
        self._ensure_catalog_seed(model_id)
        with self.live_table._lock:
            if model_id in self.live_table._bundles or model_id in self.live_table._retired_models:
                return model_id
        if (
            model_id in self._catalog_seeds
            or model_id in self._retired_catalog_models
            or (
                self._explicit_catalog_inputs is not None
                and model_id in self._explicit_catalog_inputs
            )
        ):
            return model_id
        return self._resolve_alias_owner(model_id)

    @staticmethod
    def _connected_store(config_store: Any | None) -> Any:
        """Return the configuration store whose connections routing is read on."""
        store = config_store if config_store is not None else app_config.attached_store()
        if store is None:
            raise RoutingUnavailableError(
                "Configuration storage is unavailable: the database is not connected."
            )
        return store

    async def read_snapshot(
        self,
        model_id: str,
        *,
        config_store: Any | None = None,
        op_store: Any | None = None,
    ) -> RoutingModelSnapshot:
        """Read a detached ``RoutingModelSnapshot`` in one ``REPEATABLE READ`` transaction."""
        canonical_id = self.canonical_model_id(model_id)
        operational = (
            op_store if op_store is not None else getattr(self.services, "operational_store", None)
        )
        if operational is None:
            raise RoutingUnavailableError("Operational store is not configured")
        snap = await RoutingModelSnapshot.read(
            self._connected_store(config_store),
            operational,
            canonical_id,
            cached_bound_db_keys=self.get_cached_bound_db_keys(),
        )
        if snap.bound_db_key_ids is not None:
            self.cache_bound_db_keys(
                snap.stamp.epoch,
                snap.stamp.provider_revision,
                snap.bound_db_key_ids,
            )
        return snap

    async def check_stamp_fresh(
        self,
        built_stamp: SnapshotStamp,
        model_id: str,
        *,
        config_store: Any | None = None,
        op_store: Any | None = None,
        expected_bound_db_key_ids: frozenset[str] | None = None,
    ) -> tuple[bool, bool]:
        """Return ``(is_fresh, epoch_changed)`` against PostgreSQL right before publishing."""
        store = self._connected_store(config_store)
        async with (
            store.connection() as conn,
            conn.transaction(isolation="repeatable_read", readonly=True),
        ):
            version, _ = await revisions.read_version(conn, "routing")
            if version is None:
                raise RoutingUnavailableError("Missing routing revision")
            scope_dict = await _read_scope(conn, model_id)
        observed = SnapshotStamp(
            epoch=version.epoch,
            model_revision=scope_dict.get(model_id, 0),
            provider_revision=scope_dict.get(PROVIDERS_SCOPE, 0),
            routewise_defaults_revision=scope_dict.get(ROUTEWISE_DEFAULTS_SCOPE, 0),
        )
        if not built_stamp.same_epoch(observed):
            return False, True
        if not built_stamp.matches_observed(observed):
            return False, False
        return True, False

    async def _serves_without_keys(self, op_store: Any, key_provider: str) -> bool:
        return await serves_without_keys(op_store, key_provider)

    async def _load_unsynced_provider(self, op_store: Any, provider: str) -> None:
        await load_unsynced_provider(op_store, provider)

    async def resolve_route_credentials(
        self,
        op_store: Any,
        *,
        key_provider: str,
        api_key_id: str | None,
        restoring: bool = True,
        nimbus_keyless: bool = False,
        bound_db_key_ids: frozenset[str] | set[str] | None = None,
        key_rows: dict[str, ProviderKeyRows] | None = None,
    ) -> ResolvedCredentials:
        """Resolve credential material privately without mutating live pools pre-publish."""
        return await resolve_route_credentials(
            op_store,
            key_provider=key_provider,
            api_key_id=api_key_id,
            restoring=restoring,
            nimbus_keyless=nimbus_keyless,
            bound_db_key_ids=bound_db_key_ids,
            key_rows=key_rows,
        )

    async def compile_validation_table(
        self,
        snapshot: RoutingModelSnapshot,
        *,
        op_store: Any | None = None,
        strict: bool = True,
        openrouter_payload_fetcher: Any | None = None,
    ) -> tuple[FixedRouter | None, list[tuple[Any, str]]]:
        """Compile an isolated cloud validation route table without mutating live state.

        Caller is responsible for discarding the returned ``created_adapters`` via
        :meth:`_discard_unused_adapters` after validation finishes.
        """
        self._ensure_catalog_seed(snapshot.model_id)
        return await compile_validation_table(
            snapshot,
            services=self.services,
            live_table=self.live_table,
            security_gate=self.security_gate,
            catalog_seeds=self._catalog_seeds,
            op_store=op_store,
            strict=strict,
            openrouter_payload_fetcher=openrouter_payload_fetcher,
            compile_bundle_fn=self._compile_candidate_bundle_with_creds,
        )

    async def preflight_proposed_snapshot(
        self,
        snapshot: RoutingModelSnapshot,
        *,
        op_store: Any | None = None,
        strict: bool = True,
        required_route_ids: Sequence[str] = (),
        validate_calibration: bool = True,
        openrouter_payload_fetcher: Any | None = None,
    ) -> None:
        """Validate a proposed ``RoutingModelSnapshot`` offline with zero live side effects."""
        self._ensure_catalog_seed(snapshot.model_id)
        await preflight_proposed_snapshot(
            snapshot,
            services=self.services,
            live_table=self.live_table,
            security_gate=self.security_gate,
            catalog_seeds=self._catalog_seeds,
            op_store=op_store,
            strict=strict,
            required_route_ids=required_route_ids,
            validate_calibration=validate_calibration,
            openrouter_payload_fetcher=openrouter_payload_fetcher,
            compile_bundle_fn=self._compile_candidate_bundle_with_creds,
        )

    async def _compile_candidate_bundle_with_creds(
        self,
        snapshot: RoutingModelSnapshot,
        *,
        op_store: Any,
        strict: bool = False,
        required_route_ids: Sequence[str] = (),
        validate_calibration: bool = True,
        openrouter_payload_fetcher: Any | None = None,
    ) -> tuple[
        PublishedModelBundle | None,
        list[tuple[str, Any]],
        list[tuple[Any, str]],
        list[ResolvedCredentials],
        list[Any],
    ]:
        """Compile a candidate bundle and return privately staged credentials alongside it."""
        return await compile_candidate_bundle_with_creds(
            snapshot,
            services=self.services,
            live_table=self.live_table,
            security_gate=self.security_gate,
            catalog_seeds=self._catalog_seeds,
            op_store=op_store,
            strict=strict,
            required_route_ids=required_route_ids,
            validate_calibration=validate_calibration,
            openrouter_payload_fetcher=openrouter_payload_fetcher,
            adapter_factory=self._adapter_factory,
            load_provider_fn=self._load_unsynced_provider,
            resolve_credentials_fn=self.resolve_route_credentials,
        )

    def _discard_unused_adapters(self, created: Sequence[tuple[Any, str]]) -> None:
        discard_unused_adapters(created, live_table=self.live_table)

    def _sync_shared_resolvers_from_snapshot(self, snapshot: RoutingModelSnapshot) -> None:
        model_id = snapshot.model_id
        weight_res = getattr(self.services, "weight_override_resolver", None)
        if weight_res is not None:
            clear_model = getattr(weight_res, "clear_model", None)
            if callable(clear_model):
                clear_model(model_id)
            if hasattr(weight_res, "set_override"):
                for ep_id, w in snapshot.weight_overrides.items():
                    weight_res.set_override(model_id, ep_id, w)

        state_res = getattr(self.services, "route_state_resolver", None)
        if state_res is not None and hasattr(state_res, "_states"):
            kept = {
                key: st
                for key, st in state_res._states.items()
                if isinstance(key, tuple) and len(key) == 2 and key[0] != model_id
            }
            for key, st in snapshot.route_states.items():
                if key[0] == model_id:
                    kept[key] = st
            state_res._states = kept
            state_res._load_state = "loaded"

        disabled_res = getattr(self.services, "disabled_provider_resolver", None)
        if disabled_res is not None and hasattr(disabled_res, "_disabled"):
            disabled_res._disabled = set(self.security_gate.disabled_providers)

        offload_res = getattr(self.services, "offload_route_resolver", None)
        if offload_res is not None:
            policy = snapshot.resolve_offload_policy()
            if policy is None and hasattr(offload_res, "clear_model"):
                offload_res.clear_model(model_id)
            elif policy is not None and hasattr(offload_res, "set_policy"):
                offload_key = offload_route_setting_key(model_id)
                updated_by, updated_at = snapshot.settings_audit.get(offload_key, (None, None))
                offload_res.set_policy(
                    model_id,
                    policy,
                    updated_by=updated_by,
                    updated_at=updated_at,
                )

        rw_res = getattr(self.services, "routewise_settings_resolver", None)
        if rw_res is not None and hasattr(rw_res, "_lock") and hasattr(rw_res, "_snapshots"):
            from .snapshot import (
                ROUTEWISE_SETTING_KEYS,
                _coerce_setting_value,
                model_routewise_setting_key,
            )

            model_overrides: dict[str, bool | int | float] = {}
            global_updates: dict[str, bool | int | float] = {}
            for key in ROUTEWISE_SETTING_KEYS:
                per_model_key = model_routewise_setting_key(key, model_id)
                if per_model_key in snapshot.settings:
                    with contextlib.suppress(TypeError, ValueError):
                        model_overrides[key] = _coerce_setting_value(
                            key, snapshot.settings[per_model_key]
                        )
                if key in snapshot.settings:
                    with contextlib.suppress(TypeError, ValueError):
                        global_updates[key] = _coerce_setting_value(key, snapshot.settings[key])
            with rw_res._lock:
                if model_overrides:
                    rw_res._snapshots[model_id] = model_overrides
                else:
                    rw_res._snapshots.pop(model_id, None)
                if hasattr(rw_res, "_snapshot_generation"):
                    rw_res._snapshot_generation += 1
                if hasattr(rw_res, "_global_lkg"):
                    from serving.config.runtime_settings import RUNTIME_SETTINGS_REGISTRY
                    from serving.config.settings import get_settings

                    for key in ROUTEWISE_SETTING_KEYS:
                        if key in global_updates:
                            rw_res._global_lkg[key] = global_updates[key]
                        else:
                            entry = RUNTIME_SETTINGS_REGISTRY.get(key, {})
                            raw_val = getattr(get_settings(), key, entry.get("default"))
                            with contextlib.suppress(TypeError, ValueError):
                                rw_res._global_lkg[key] = _coerce_setting_value(key, raw_val)
                    if hasattr(rw_res, "_global_refresh_generation"):
                        rw_res._global_refresh_generation += 1

    async def refresh_disabled_providers(
        self,
        op_store: Any | None = None,
        *,
        config_store: Any | None = None,
    ) -> frozenset[str]:
        """Read and version-commit the authoritative disabled-provider set without swallowing errors."""
        operational = (
            op_store if op_store is not None else getattr(self.services, "operational_store", None)
        )
        if operational is None:
            raise RoutingUnavailableError("Operational store is not configured")
        prov_fence_mark = self.security_gate.provider_fence_mark()
        store = self._connected_store(config_store)
        async with (
            store.connection() as conn,
            conn.transaction(isolation="repeatable_read", readonly=True),
        ):
            version, _ = await revisions.read_version(conn, "routing")
            if version is None:
                raise RoutingUnavailableError("Missing routing revision")
            scope_dict = await _read_scope(conn, PROVIDERS_SCOPE)
            bound_op = operational.on_connection(conn)
            raw_disabled = await bound_op.list_disabled_providers()
        disabled_set = frozenset(
            str(item["provider"] if isinstance(item, Mapping) else item)
            for item in raw_disabled
            if str(item["provider"] if isinstance(item, Mapping) else item)
        )
        self.security_gate.commit_disabled_providers(
            disabled_set,
            epoch=version.epoch,
            provider_revision=scope_dict.get(PROVIDERS_SCOPE, 0),
            read_fence_mark=prov_fence_mark,
        )
        disabled_res = getattr(self.services, "disabled_provider_resolver", None)
        if disabled_res is not None and hasattr(disabled_res, "_disabled"):
            disabled_res._disabled = set(self.security_gate.disabled_providers)
        return self.security_gate.disabled_providers

    def tombstone_model_fail_closed(
        self,
        model_id: str,
        *,
        drop_catalog_seed: bool = False,
        schedule_recovery: bool = False,
    ) -> PublishedModelBundle | None:
        """Retire *model_id* fail-closed through the sole publisher/retirer.

        Engages ``security_gate.mark_model_retired`` immediately so any in-flight
        request holding a prior ``BundleLease`` is refused before initiating new
        upstream I/O, drains leases before unregistering adapters from
        ``dynamic_keys``, and optionally schedules authoritative recovery via
        ``services.routing_retry_models``.
        """
        if (
            model_id in self._retired_catalog_models
            or model_id in self._retired_catalog_aliases
            or self.live_table.is_model_retired(model_id)
        ):
            with self.live_table._lock:
                is_canonical = (
                    model_id in self.live_table._bundles
                    or model_id in self.live_table._retired_models
                )
            if (
                is_canonical
                or model_id in self._catalog_seeds
                or model_id in self._retired_catalog_models
                or (
                    self._explicit_catalog_inputs is not None
                    and model_id in self._explicit_catalog_inputs
                )
            ):
                canonical_id = model_id
            else:
                canonical_id = self._resolve_alias_owner(model_id)
        else:
            canonical_id = self.canonical_model_id(model_id)
        seed = (
            self._catalog_seeds.pop(canonical_id, None)
            if drop_catalog_seed
            else self._catalog_seeds.get(canonical_id)
        )
        explicit_item = (
            self._explicit_catalog_inputs.pop(canonical_id, None)
            if (drop_catalog_seed and self._explicit_catalog_inputs is not None)
            else None
        )
        prior_bundle = self.live_table.resolve(canonical_id)
        aliases = tuple(
            dict.fromkeys(
                (
                    *(prior_bundle.aliases if prior_bundle is not None else ()),
                    *(seed.aliases if seed is not None else ()),
                    *(explicit_item.aliases if explicit_item is not None else ()),
                )
            )
        )
        with self.live_table._lock:
            active_canonicals = set(self.live_table._bundles)
            live_alias_owners = dict(self.live_table._alias_to_canonical)
        owned_aliases = tuple(
            alias
            for alias in aliases
            if alias != canonical_id
            and alias not in active_canonicals
            and alias not in self._catalog_seeds
            and (
                self._explicit_catalog_inputs is None or alias not in self._explicit_catalog_inputs
            )
            and (
                live_alias_owners.get(alias) == canonical_id
                or (
                    prior_bundle is None
                    and live_alias_owners.get(alias) is None
                    and self._alias_to_catalog.get(alias) in (None, canonical_id)
                    and self._explicit_alias_to_catalog.get(alias) in (None, canonical_id)
                )
            )
        )
        if drop_catalog_seed:
            self._retired_catalog_models.add(canonical_id)
            for alias in owned_aliases:
                if self._alias_to_catalog.get(alias) == canonical_id:
                    self._alias_to_catalog.pop(alias, None)
                if self._explicit_alias_to_catalog.get(alias) == canonical_id:
                    self._explicit_alias_to_catalog.pop(alias, None)
                self._retired_catalog_aliases.add(alias)
            if seed is not None:
                self.live_table.unregister_baseline_adapters([s.adapter for s in seed.routes])
            elif explicit_item is not None and explicit_item.baseline_entries:
                self.live_table.unregister_baseline_adapters(
                    [adapter for adapter, _w, _eid in explicit_item.baseline_entries]
                )
            registry = getattr(self.services, "model_router_registry", None)
            if registry is not None and hasattr(registry, "unregister_model"):
                registry.unregister_model(canonical_id)
        self.security_gate.mark_model_retired(canonical_id, aliases=owned_aliases)
        retired = self.live_table.retire(canonical_id, services=self.services)
        if drop_catalog_seed and seed is not None:
            self._close_detached_seed_adapters(seed, retired)
        for resolver_attr in (
            "route_state_resolver",
            "weight_override_resolver",
            "offload_route_resolver",
            "routewise_settings_resolver",
            "batch_route_resolver",
        ):
            res = getattr(self.services, resolver_attr, None)
            clear_fn = getattr(res, "clear_model", None) if res is not None else None
            if callable(clear_fn):
                with contextlib.suppress(Exception):
                    clear_fn(canonical_id)
        self._invalidate_visibility_cache(canonical_id)
        if schedule_recovery:
            pending = getattr(self.services, "routing_retry_models", None)
            if isinstance(pending, set):
                pending.add(canonical_id)
        return retired

    async def _cleanup_removed_catalog_visibility_override(
        self,
        canonical_id: str,
        base_role: str | None,
        operational: Any | None,
    ) -> None:
        from serving.config.settings import ROLE_RANK

        if operational is None or base_role is None:
            return
        try:
            row = await operational.get_model_visibility_override(canonical_id)
            if row is not None:
                override = row.get("required_role")
                override_rank = (
                    ROLE_RANK.get(override, len(ROLE_RANK))
                    if isinstance(override, str) and override in VALID_ROLES
                    else ROLE_RANK["admin"]
                )
                base_rank = ROLE_RANK.get(base_role, len(ROLE_RANK))
                if (
                    override_rank < base_rank
                    and await operational.get_setting(model_required_role_setting_key(canonical_id))
                    is None
                ):
                    await operational.delete_model_visibility_override(canonical_id)
                    logger.info(
                        "Deleted the visibility override that opened removed catalog model=%s to role=%s",
                        canonical_id,
                        override,
                    )
        except Exception:
            logger.warning(
                "Failed to delete the visibility override of removed catalog model=%s",
                canonical_id,
                exc_info=True,
            )
        finally:
            self._invalidate_visibility_cache(canonical_id)

    def _close_detached_seed_adapters(
        self,
        seed: CatalogModelSeed,
        retired: PublishedModelBundle | None,
    ) -> None:
        """Close and unregister baseline adapters no longer referenced by any live or retiring bundle."""
        retired_endpoint_ids = (
            {id(ep.adapter) for ep in retired.endpoints} if retired is not None else set()
        )
        still_live = self.live_table.live_adapter_ids()
        for retiring in self.live_table._retiring_bundles:
            for ep in retiring.endpoints:
                still_live.add(id(ep.adapter))
        for r_seed in seed.routes:
            if (
                id(r_seed.adapter) not in still_live
                and id(r_seed.adapter) not in retired_endpoint_ids
            ):
                base_meta = getattr(r_seed.adapter.config, "route_metadata", None) or {}
                key_prov = str(
                    base_meta.get("key_provider")
                    or base_meta.get("upstream_provider")
                    or r_seed.adapter.config.provider
                )
                self.live_table.close_adapter(r_seed.adapter, key_prov)

    async def retire_catalog_model_and_cleanup_visibility(
        self,
        model_id: str,
        *,
        op_store: Any | None = None,
    ) -> PublishedModelBundle | None:
        """Retire a removed catalog model and delete any permissive visibility override."""
        from serving.model_access import baseline_required_role

        canonical_id = self.canonical_model_id(model_id)
        seed = self._catalog_seeds.get(canonical_id)
        prior_bundle = self.live_table.resolve(canonical_id)

        base_role: str | None = None
        if seed is not None:
            base_role = seed.required_role
        elif prior_bundle is not None:
            route_obj = prior_bundle.route
            raw_base = getattr(route_obj, "_catalog_or_runtime_baseline_role", None)
            base_role = (
                raw_base
                if isinstance(raw_base, str) and raw_base
                else baseline_required_role(route_obj)
            )

        retired = self.tombstone_model_fail_closed(
            canonical_id,
            drop_catalog_seed=True,
            schedule_recovery=False,
        )
        operational = (
            op_store if op_store is not None else getattr(self.services, "operational_store", None)
        )
        await self._cleanup_removed_catalog_visibility_override(
            canonical_id,
            base_role,
            operational,
        )
        if (
            operational is not None
            and await operational.get_setting(model_required_role_setting_key(canonical_id))
            is not None
        ):
            replacement = await self.reconcile_model_locked(canonical_id, op_store=operational)
            if replacement is not None:
                return replacement
        return retired

    def _invalidate_visibility_cache(self, canonical_id: str) -> None:
        vis = getattr(self.services, "model_visibility_resolver", None)
        if vis is not None:
            inv_model = getattr(vis, "invalidate_model", None)
            if callable(inv_model):
                inv_model(canonical_id)
                return
            inv = getattr(vis, "invalidate_cache", None)
            if callable(inv):
                inv()

    async def reconcile_after_committed_write(
        self,
        model_id: str,
        *,
        config_store: Any | None = None,
        op_store: Any | None = None,
        already_locked: bool = False,
    ) -> PublishedModelBundle | None:
        """Best-effort post-commit reconciliation that never aborts an already-committed write."""
        canonical_id = self.canonical_model_id(model_id)
        try:
            if already_locked:
                return await self.reconcile_model_locked(
                    canonical_id,
                    config_store=config_store,
                    op_store=op_store,
                    raise_on_unresolved=False,
                )
            return await self.reconcile_model(
                canonical_id,
                config_store=config_store,
                op_store=op_store,
                raise_on_unresolved=False,
            )
        except asyncio.CancelledError:
            pending = getattr(self.services, "routing_retry_models", None)
            if isinstance(pending, set):
                pending.add(canonical_id)
            raise
        except Exception:
            operational = (
                op_store
                if op_store is not None
                else getattr(self.services, "operational_store", None)
            )
            if operational is not None:
                with contextlib.suppress(Exception):
                    await dynamic_keys.reconcile_db_keys(operational)
            pending = getattr(self.services, "routing_retry_models", None)
            if isinstance(pending, set):
                pending.add(canonical_id)
            logger.warning(
                "Post-commit reconciliation deferred for model=%s; background sync will retry",
                canonical_id,
                exc_info=True,
            )
            return None

    async def reconcile_model(
        self,
        model_id: str,
        *,
        config_store: Any | None = None,
        op_store: Any | None = None,
        strict: bool = False,
        required_route_ids: Sequence[str] = (),
        max_retries: int = 4,
        start_managed: bool = True,
        raise_on_unresolved: bool = True,
        openrouter_payload_fetcher: Any | None = None,
    ) -> PublishedModelBundle | None:
        """Acquire the model transition lock, reconcile *model_id*, and publish atomically."""
        canonical_id = self.canonical_model_id(model_id)
        async with model_router_transition_lock(self.services, canonical_id):
            return await self.reconcile_model_locked(
                canonical_id,
                config_store=config_store,
                op_store=op_store,
                strict=strict,
                required_route_ids=required_route_ids,
                max_retries=max_retries,
                start_managed=start_managed,
                raise_on_unresolved=raise_on_unresolved,
                openrouter_payload_fetcher=openrouter_payload_fetcher,
            )

    async def reconcile_model_locked(
        self,
        model_id: str,
        *,
        config_store: Any | None = None,
        op_store: Any | None = None,
        strict: bool = False,
        required_route_ids: Sequence[str] = (),
        max_retries: int = 4,
        start_managed: bool = True,
        raise_on_unresolved: bool = True,
        openrouter_payload_fetcher: Any | None = None,
    ) -> PublishedModelBundle | None:
        """Reconcile *model_id* assuming the caller already holds ``model_router_transition_lock``."""
        canonical_id = self.canonical_model_id(model_id)
        operational = (
            op_store if op_store is not None else getattr(self.services, "operational_store", None)
        )
        if operational is None:
            raise RoutingUnavailableError("Operational store is not configured")

        for attempt in range(max(1, max_retries)):
            model_gen = self.live_table.model_generation(canonical_id)
            cred_mark = dynamic_keys.credential_mutation_mark()
            prov_fence_mark = self.security_gate.provider_fence_mark()
            role_fence_mark = self.security_gate.role_fence_mark()
            weight_fence_mark = self.security_gate.weight_fence_mark()
            snapshot = await self.read_snapshot(
                canonical_id,
                config_store=config_store,
                op_store=operational,
            )
            baseline_model = self._catalog_seeds.get(canonical_id)
            snapshot = without_unusable_strategy(snapshot, baseline_model)
            target_policy = self.security_gate.observe_snapshot(snapshot, baseline_model)

            (
                bundle,
                unresolved,
                newly_created,
                staged_creds,
                empty_pool_on_commit,
            ) = await self._compile_candidate_bundle_with_creds(
                snapshot,
                op_store=operational,
                strict=strict,
                required_route_ids=required_route_ids,
                validate_calibration=start_managed,
                openrouter_payload_fetcher=openrouter_payload_fetcher,
            )

            published = False
            router_started = False
            try:
                is_fresh, epoch_changed = await self.check_stamp_fresh(
                    snapshot.stamp,
                    canonical_id,
                    config_store=config_store,
                    op_store=operational,
                    expected_bound_db_key_ids=snapshot.bound_db_key_ids,
                )
                if epoch_changed:
                    raise EpochChangedError(snapshot.stamp.epoch, "changed")
                if (
                    not is_fresh
                    or dynamic_keys.credential_mutation_mark() != cred_mark
                    or self.live_table.model_generation(canonical_id) != model_gen
                ):
                    self._discard_unused_adapters(newly_created)
                    newly_created = []
                    if attempt + 1 < max(1, max_retries):
                        continue
                    raise RoutingConflictError(
                        f"Routing snapshot for model {canonical_id!r} changed concurrently during build"
                    )

                previous_bundle = self.live_table.resolve(canonical_id)
                registry_for_pre = getattr(self.services, "model_router_registry", None)
                if (
                    previous_bundle is None
                    and registry_for_pre is not None
                    and self.live_table.model_generation(canonical_id) == 0
                    and not self.live_table.is_model_retired(canonical_id)
                ):
                    reg_cache = getattr(registry_for_pre, "_cache", None)
                    if isinstance(reg_cache, Mapping):
                        pre_existing_managed = reg_cache.get(canonical_id)
                    else:
                        pre_existing_managed = registry_for_pre.get_cached_router(canonical_id)
                else:
                    pre_existing_managed = None
                if bundle is None:
                    self._discard_unused_adapters(newly_created)
                    newly_created = []
                    retired_bundle = self.live_table.retire(
                        canonical_id,
                        services=self.services,
                        unbundled_prior_router=pre_existing_managed,
                    )
                    await self.live_table.await_registered_router_stops(
                        (
                            retired_bundle.router if retired_bundle is not None else None,
                            pre_existing_managed,
                        )
                    )
                    self.security_gate.commit_published(
                        target_policy,
                        snapshot.stamp,
                        disabled_providers=snapshot.disabled_providers,
                        read_fence_mark=prov_fence_mark,
                        read_role_fence_mark=role_fence_mark,
                        read_weight_fence_mark=weight_fence_mark,
                    )
                    self._sync_shared_resolvers_from_snapshot(snapshot)
                    if previous_bundle is not None:
                        self._invalidate_visibility_cache(canonical_id)
                    published = True
                    if unresolved:
                        if raise_on_unresolved:
                            raise RoutesNotResolvedError(canonical_id, unresolved)
                        pending = getattr(self.services, "routing_retry_models", None)
                        if isinstance(pending, set):
                            pending.add(canonical_id)
                    return None

                rw_candidate = routewise_router_for(bundle.router)
                was_staged = bool(
                    rw_candidate is not None
                    and getattr(rw_candidate, "_staged_runtime_state", False)
                )
                if (
                    self.live_table.model_generation(canonical_id) != model_gen
                    or self.live_table.is_router_retired(bundle.router)
                    or (
                        rw_candidate is not None and self.live_table.is_router_retired(rw_candidate)
                    )
                    or self.live_table.bundle_has_closed_adapter(bundle)
                ):
                    self._discard_unused_adapters(newly_created)
                    newly_created = []
                    if attempt + 1 < max(1, max_retries):
                        continue
                    raise RoutingConflictError(
                        f"Routing state for model {canonical_id!r} changed concurrently before start"
                    )
                if (
                    start_managed
                    and isinstance(bundle.router, ManagedRouter)
                    and (previous_bundle is None or bundle.router is not previous_bundle.router)
                ):
                    started_result = await bundle.router.start()
                    router_started = started_result is not False

                cred_contended = False
                state_contended = False
                with self.live_table._lock, dynamic_keys._lock:
                    if (
                        self.live_table.model_generation(canonical_id) != model_gen
                        or self.live_table.is_router_retired(bundle.router)
                        or (
                            rw_candidate is not None
                            and self.live_table.is_router_retired(rw_candidate)
                        )
                        or self.live_table.bundle_has_closed_adapter(bundle)
                    ):
                        state_contended = True
                    elif not dynamic_keys.can_commit_staged_bundle_credentials(
                        expected_mutation_mark=cred_mark,
                        epoch=snapshot.stamp.epoch,
                        provider_revision=snapshot.stamp.provider_revision,
                    ):
                        cred_contended = True
                    else:

                        def _commit_creds_and_empty_pools(
                            b: PublishedModelBundle = bundle,
                            sc: list[ResolvedCredentials] = staged_creds,
                            st: SnapshotStamp = snapshot.stamp,
                            cm: int = cred_mark,
                            emp: list[Any] = empty_pool_on_commit,
                        ) -> None:
                            commit_bundle_key_pools(
                                b,
                                staged_creds=sc,
                                stamp=st,
                                expected_mutation_mark=cm,
                            )
                            for empty_adapter in emp:
                                ensure = getattr(empty_adapter, "ensure_key_pool", None)
                                pool = getattr(empty_adapter, "_key_pool", None) or (
                                    ensure() if callable(ensure) else None
                                )
                                if pool is not None:
                                    for stale_key in list(pool.snapshot_keys()):
                                        pool.remove_key(stale_key)

                        self.live_table.publish(
                            bundle,
                            services=self.services,
                            before_visible_commit=_commit_creds_and_empty_pools,
                            unbundled_prior_router=pre_existing_managed,
                            expected_generation=model_gen,
                        )
                        if bundle.model_id in self._catalog_seeds:
                            for alias in bundle.aliases:
                                if (
                                    self.live_table._alias_to_canonical.get(alias)
                                    == bundle.model_id
                                ):
                                    self._alias_to_catalog[alias] = bundle.model_id
                        published = True

                if state_contended or cred_contended:
                    if (
                        router_started
                        and isinstance(bundle.router, ManagedRouter)
                        and not self.live_table.is_router_retired(bundle.router)
                    ):
                        with contextlib.suppress(Exception):
                            await bundle.router.stop()
                        router_started = False
                    self._discard_unused_adapters(newly_created)
                    newly_created = []
                    if attempt + 1 < max(1, max_retries):
                        continue
                    if state_contended:
                        raise RoutingConflictError(
                            f"Routing state for model {canonical_id!r} changed concurrently before commit"
                        )
                    raise RoutingConflictError(
                        f"Provider credentials for model {canonical_id!r} changed concurrently before commit"
                    )
            except BaseException:
                if not published:
                    if (
                        router_started
                        and bundle is not None
                        and isinstance(bundle.router, ManagedRouter)
                    ):
                        with contextlib.suppress(Exception):
                            await bundle.router.stop()
                    self._discard_unused_adapters(newly_created)
                raise
            if start_managed and was_staged and rw_candidate is not None:
                rw_candidate._ensure_quota_refresh_task()
                await rw_candidate.refresh_probe_task()
            await self.live_table.await_registered_router_stops(
                (
                    previous_bundle.router if previous_bundle is not None else None,
                    pre_existing_managed,
                )
            )

            with self.live_table._lock:
                committed_aliases = tuple(
                    alias
                    for alias in bundle.aliases
                    if self.live_table._alias_to_canonical.get(alias) == bundle.model_id
                )
            self.security_gate.commit_published(
                target_policy,
                snapshot.stamp,
                aliases=committed_aliases,
                disabled_providers=snapshot.disabled_providers,
                read_fence_mark=prov_fence_mark,
                read_role_fence_mark=role_fence_mark,
                read_weight_fence_mark=weight_fence_mark,
            )
            self._sync_shared_resolvers_from_snapshot(snapshot)
            if previous_bundle is None or previous_bundle.required_role != bundle.required_role:
                self._invalidate_visibility_cache(canonical_id)

            if unresolved:
                nimbus_only = all(rid.startswith("nimbus-") for rid, _exc in unresolved)
                if raise_on_unresolved:
                    raise RoutesNotResolvedError(
                        canonical_id,
                        unresolved,
                        nimbus_only=nimbus_only,
                    )
                pending = getattr(self.services, "routing_retry_models", None)
                if isinstance(pending, set):
                    pending.add(canonical_id)
            return bundle
        return None

    async def reconcile_all(
        self,
        *,
        config_store: Any | None = None,
        op_store: Any | None = None,
        strict: bool = False,
        start_managed: bool = True,
        is_cold_start: bool = False,
        raise_on_error: bool = False,
    ) -> set[str]:
        """Reconcile provider definitions, all catalog/live/stored models, and credentials."""
        operational = (
            op_store if op_store is not None else getattr(self.services, "operational_store", None)
        )
        if operational is None:
            return set()

        if not self._catalog_seeds and not self._initial_seed_completed:
            self.seed_from_services()

        failed: set[str] = set()
        first_error: BaseException | None = None
        keyless_mark = dynamic_keys.keyless_registration_mark()

        defined_before = {row.provider for row in provider_registry.list_provider_definitions()}
        try:
            specs = configured_provider_specs()
            await provider_registry.apply_provider_definitions_at_boot(
                operational,
                reserved_providers=config_managed_provider_names(specs),
                config_label_providers=config_route_provider_labels(specs),
                remove_missing=True,
            )
            warn_of_custom_providers_under_reserved_names()
        except Exception as exc:
            failed.add(PROVIDERS_SCOPE)
            if first_error is None:
                first_error = exc
            logger.warning(
                "Provider definitions refresh failed during reconcile_all", exc_info=True
            )
        undefined = defined_before - {
            row.provider for row in provider_registry.list_provider_definitions()
        }

        with contextlib.suppress(Exception):
            await reload_effective_route_resolvers(self.services)
        rw_res = getattr(self.services, "routewise_settings_resolver", None)
        if rw_res is not None and callable(getattr(rw_res, "load_all", None)):
            with contextlib.suppress(Exception):
                await rw_res.load_all()

        model_ids: set[str] = set(self._catalog_seeds) | set(self.live_table.all_bundles())
        try:
            for row in await operational.list_all_provider_route_candidates():
                model_ids.add(str(row["model_id"]))
            for row in await operational.list_all_provider_route_configs():
                model_ids.add(str(row["model_id"]))
            settings_rows = await operational.list_settings()
            for row in settings_rows:
                if str(row["key"]) == nimbus_routes.SETTING_KEY and row.get("value"):
                    model_ids.update(nimbus_routes.decode(str(row["value"])).keys())
        except Exception as exc:
            logger.warning("Failed listing stored route models during reconcile_all", exc_info=True)
            if first_error is None:
                first_error = exc
            failed.update(model_ids or {"_store"})
            model_ids = set()

        for mid in sorted(model_ids):
            canonical = self.canonical_model_id(mid)
            if canonical != mid:
                continue
            try:
                await self.reconcile_model(
                    canonical,
                    config_store=config_store,
                    op_store=operational,
                    strict=strict,
                    start_managed=start_managed,
                )
            except EpochChangedError:
                try:
                    await self.reconcile_model(
                        canonical,
                        config_store=config_store,
                        op_store=operational,
                        strict=strict,
                        start_managed=start_managed,
                    )
                except Exception as exc:
                    failed.add(canonical)
                    if first_error is None:
                        first_error = exc
                    logger.warning(
                        "Model %s failed reconciliation after epoch rotation",
                        canonical,
                        exc_info=True,
                    )
            except Exception as exc:
                if type(exc).__name__ == "_RouteWiseRouterTypeError":
                    raise
                failed.add(canonical)
                if first_error is None:
                    first_error = exc
                logger.warning("Model %s failed reconciliation", canonical, exc_info=True)

        for prov in sorted(undefined):
            with contextlib.suppress(Exception):
                if provider_registry.get_provider_definition(prov) is None:
                    dynamic_keys.unregister_known_provider(prov)

        try:
            await dynamic_keys.reconcile_db_keys(operational, keyless_registered_by=keyless_mark)
        except Exception as exc:
            failed.add(PROVIDERS_SCOPE)
            if first_error is None:
                first_error = exc
            logger.warning("Credential reconciliation failed during reconcile_all", exc_info=True)

        if is_cold_start and failed:
            pending = getattr(self.services, "routing_retry_models", None)
            if isinstance(pending, set):
                pending.update(failed)
            # A model that published serves under its stored policy. What failed is a
            # route whose host does not resolve, and the next pass tries it again.
            fenced_models = (
                sorted(set(self._catalog_seeds) | set(self.live_table.all_bundles()))
                if PROVIDERS_SCOPE in failed
                else sorted(mid for mid in failed if not self.security_gate.has_stored_policy(mid))
            )
            if fenced_models:
                self.security_gate.install_startup_fence(tuple(fenced_models))

        if raise_on_error and failed:
            if first_error is not None:
                raise RuntimeError(
                    f"Some restored routes could not be applied: {first_error}"
                ) from first_error
            raise RuntimeError("Some restored routes could not be applied")

        return failed
