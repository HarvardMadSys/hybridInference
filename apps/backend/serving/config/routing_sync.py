"""Synchronize committed Admin routing edits across backend processes.

The database records only changed model identifiers and counters. Each changed
model is brought to its stored rows on its own through ``RoutingReconciler``,
keeping what already matches: unrelated models, unchanged routes and unchanged
strategies keep their router instances, learned state and requests in flight.
When provider credentials or disabled-provider flags change, tightening
(revocations, disables, stricter key tiers) is enforced immediately inside the
short snapshot read before per-model builds start. A model that cannot be
applied is retried without holding back the others or credential tightening.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from serving.config import live, nimbus_routes, revisions
from serving.routing_runtime.errors import (
    EpochChangedError,
    RoutesNotResolvedError,
    RoutingBuildRacedError,
)
from serving.routing_runtime.provider_specs import (
    config_managed_provider_names,
    config_route_provider_labels,
    configured_provider_specs,
)
from serving.routing_runtime.refresh import reload_effective_route_resolvers
from serving.routing_runtime.snapshot import (
    PROVIDERS_SCOPE,
    ROUTEWISE_DEFAULTS_SCOPE,
)
from serving.routing_runtime.view import resolve_active_live_routing_table
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

logger = get_logger(__name__)
GROUP = "routing.runtime"
#: The counter that provider definitions, provider keys and env-key state share.
PROVIDERS = PROVIDERS_SCOPE
#: The counter that global RouteWise runtime defaults share.
ROUTEWISE_DEFAULTS = ROUTEWISE_DEFAULTS_SCOPE
_META_SCOPES = frozenset({PROVIDERS, ROUTEWISE_DEFAULTS})
_REVISIONS_SQL = "SELECT model_id, revision FROM routing_config_revisions"
_MODEL_REVISION_SQL = "SELECT revision FROM routing_config_revisions WHERE model_id = $1"


@dataclass
class RoutingSynchronizer:
    """One serialized routing refresh loop per backend process."""

    services: Any
    pool: Any
    interval: float = 10.0
    applied: dict[str, int] = field(default_factory=dict)
    state: str = "applying"
    version: revisions.SourceVersion | None = None
    checked: revisions.SourceVersion | None = None
    # Models (and PROVIDERS) the last refresh could not apply: retried by the next.
    failed: set[str] = field(default_factory=set)
    # Only local Nimbus DNS is pending. The entire cloud pool was reconciled.
    unresolved: set[str] = field(default_factory=set)
    # Providers whose definitions a refresh removed while a route here still
    # used them: retried as adapters drain and during periodic housekeeping.
    undefined_providers: set[str] = field(default_factory=set)
    deferred: set[str] = field(default_factory=set)
    # Failed models whose traceback is logged: until one applies, each further
    # failure is logged in one line.
    _reported: set[str] = field(default_factory=set)
    reload_exclusions: Callable[[Any], Awaitable[None]] | None = None
    late_route_removals: Callable[[], Awaitable[None]] | None = None
    retire_catalog_models: Callable[[Any], Awaitable[None]] | None = None
    report_weight_divergence: Callable[[Any], None] | None = None
    _task: asyncio.Task | None = None
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def __post_init__(self) -> None:
        live_table = getattr(self.services, "live_routing_table", None)
        if live_table is not None and hasattr(live_table, "on_adapter_unregistered"):
            previous = live_table.on_adapter_unregistered

            def _on_unregistered(provider: str) -> None:
                if callable(previous):
                    with contextlib.suppress(Exception):
                        previous(provider)
                if self.undefined_providers:
                    with contextlib.suppress(Exception):
                        self._forget_undefined_providers(set())

            live_table.on_adapter_unregistered = _on_unregistered

    async def start(self) -> None:
        """Check what boot restored against the store before admitting requests, then poll."""
        await self.refresh()
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """Stop refreshing before the routing lifecycle shuts down."""
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    def _report(self, state: str, *, error: str | None = None) -> None:
        self.state = state
        reporter = live.COORDINATOR.reporter
        if reporter is not None:
            reporter.set_group(
                GROUP,
                {
                    "state": state,
                    "source": "routing_config_revisions",
                    "applied_models": len(self.applied),
                    "epoch": self.checked.epoch if self.checked else None,
                    "checked_revision": self.checked.revision if self.checked else None,
                    "reconciled_revision": self.version.revision if self.version else None,
                    "error_code": error,
                    # Identifiers only, as the counters record them.
                    "error_keys": sorted(self.failed),
                },
            )

    def _known_canonical_models(self) -> set[str]:
        reconciler = self.services.routing_reconciler
        known_fn = getattr(reconciler, "known_canonical_models", None)
        if callable(known_fn):
            return set(known_fn())
        return set(reconciler.live_table.all_bundles()) | set(reconciler.catalog_seeds)

    def _scope(self, observed: dict[str, int]) -> set[str]:
        """Return what this refresh reconciles: changed counters and earlier failures."""
        scope = {
            key
            for key in observed.keys() | self.applied.keys()
            if observed.get(key) != self.applied.get(key)
        }
        scope |= self.failed | self.deferred
        if self.version is None:
            # Boot restored this state from the store a moment ago. Every model
            # the store names plus every seeded catalog model is checked against it.
            scope |= observed.keys() | {PROVIDERS} | self._known_canonical_models()
            if ROUTEWISE_DEFAULTS in observed:
                scope.add(ROUTEWISE_DEFAULTS)
        elif self.checked is not None and self.version.epoch != self.checked.epoch:
            # A restored database may have the same counters for different
            # values. Reconcile every local model as well, so a model removed
            # by the restore is retired too.
            scope |= observed.keys() | self.applied.keys() | {PROVIDERS}
            scope |= self._known_canonical_models()
            reconciler = getattr(self.services, "routing_reconciler", None)
            live_table = getattr(reconciler, "live_table", None)
            has_any_bundle = getattr(live_table, "has_any_bundle", None)
            live_active = resolve_active_live_routing_table(self.services) is not None or (
                live_table is not None
                and (
                    bool(getattr(reconciler, "_initial_seed_completed", False))
                    or bool(getattr(live_table, "has_published_history", False))
                    or bool(callable(has_any_bundle) and has_any_bundle())
                )
            )
            if not live_active:
                routes = getattr(getattr(self.services, "router", None), "routes", None)
                if isinstance(routes, dict):
                    is_retired = getattr(live_table, "is_model_retired", None)
                    scope |= {
                        mid for mid in routes if not (callable(is_retired) and is_retired(mid))
                    }
        else:
            if PROVIDERS in scope:
                # A key or provider change can make a route that could not be
                # built buildable (a re-enabled key), or the reverse.
                scope |= observed.keys() | self._known_canonical_models()
            if ROUTEWISE_DEFAULTS in scope:
                scope |= (observed.keys() - _META_SCOPES) | self._known_canonical_models()
        return scope

    async def refresh(self, *, model_id: str | None = None) -> bool:
        """Apply a snapshot and report whether this pass synchronized the requested model.

        A previous version says nothing about a failed read or an edit deferred
        during this pass.
        """
        from serving.adapters import dynamic_keys

        reconciler = self.services.routing_reconciler
        async with self._lock:
            # What start could not build for a fault that can pass is retried
            # like a failure, whether or not the store has a counter for it.
            retry = getattr(self.services, "routing_retry_models", None)
            if isinstance(retry, set) and retry:
                self.failed |= retry
                retry.clear()
            is_initial_pass = self.version is None
            idle_noop = False
            literal_meta_models: set[str] = set()
            pre_failed: set[str] = set()
            undefined: set[str] = set()
            db_keys_snap: Any | None = None
            try:
                # Taken before the snapshot's first read: a key-less route
                # registered after it may be of a provider the snapshot does not
                # show yet, and is judged by the next refresh instead.
                keyless_mark = dynamic_keys.keyless_registration_mark()
                key_changes = dynamic_keys.admin_key_change_marks()
                provider_fence_mark = reconciler.security_gate.provider_fence_mark()
                async with (
                    self.pool.acquire() as conn,
                    conn.transaction(isolation="repeatable_read"),
                ):
                    checked, _ = await revisions.read_version(conn, "routing")
                    if checked is None:
                        raise RuntimeError("Routing source version is missing")
                    self.checked = checked
                    observed = {
                        row["model_id"]: int(row["revision"])
                        for row in await conn.fetch(_REVISIONS_SQL)
                    }
                    scope = self._scope(observed)
                    if not scope and self.late_route_removals is None:
                        self.version = checked
                        idle_noop = True
                    else:
                        self._report("applying")
                        bound_store = self.services.operational_store.on_connection(conn)
                        pre_failed, undefined, db_keys_snap = await self._prepare_providers_in_tx(
                            bound_store,
                            observed,
                            scope,
                            epoch=checked.epoch,
                            read_fence_mark=provider_fence_mark,
                            keyless_registered_by=keyless_mark,
                            admin_key_changes=key_changes,
                        )
                        if ROUTEWISE_DEFAULTS in scope:
                            if ROUTEWISE_DEFAULTS in self._known_canonical_models():
                                literal_meta_models.add(ROUTEWISE_DEFAULTS)
                            elif hasattr(bound_store, "get_setting"):
                                with contextlib.suppress(Exception):
                                    rw_literal_role = await bound_store.get_setting(
                                        f"model_required_role:{ROUTEWISE_DEFAULTS}"
                                    )
                                    if rw_literal_role is not None:
                                        literal_meta_models.add(ROUTEWISE_DEFAULTS)
                        if is_initial_pass or PROVIDERS in scope:
                            with contextlib.suppress(Exception):
                                nimbus_row = await bound_store.get_setting(
                                    nimbus_routes.SETTING_KEY
                                )
                                if nimbus_row and nimbus_row.get("value"):
                                    nimbus_keys = set(
                                        nimbus_routes.decode(str(nimbus_row["value"])).keys()
                                    )
                                    scope |= nimbus_keys
                                    if ROUTEWISE_DEFAULTS in nimbus_keys:
                                        literal_meta_models.add(ROUTEWISE_DEFAULTS)
                if idle_noop:
                    # Run periodic housekeeping strictly outside the DB transaction.
                    await self._run_periodic_housekeeping(changed=False)
                    self._report("applied")
                    return True
                failed, deferred, unresolved = await self._apply_with_reconciler(
                    observed,
                    scope,
                    pre_failed=pre_failed,
                    undefined=undefined,
                    db_keys_snap=db_keys_snap,
                    keyless_registered_by=keyless_mark,
                    literal_meta_models=frozenset(literal_meta_models),
                )
            except Exception:
                if is_initial_pass:
                    known = sorted(self._known_canonical_models())
                    if known:
                        reconciler.security_gate.install_startup_fence(tuple(known))
                self._report("failed", error="routing_apply_failed")
                logger.warning("Routing configuration refresh failed; retrying", exc_info=True)
                return False
            if is_initial_pass and failed:
                # A model that published, now or while boot restored it, serves
                # under its stored policy and is only tried again.
                gate = reconciler.security_gate
                fenced = (
                    sorted(self._known_canonical_models())
                    if PROVIDERS in failed
                    else sorted(
                        mid
                        for mid in failed
                        if mid not in _META_SCOPES and not gate.has_stored_policy(mid)
                    )
                )
                if fenced:
                    reconciler.security_gate.install_startup_fence(tuple(fenced))
            for key in scope - failed - deferred:
                if key in observed:
                    self.applied[key] = observed[key]
                else:
                    self.applied.pop(key, None)
            self.failed = failed
            self.deferred = deferred
            self.unresolved = unresolved
            self._reported &= failed
            self.version = checked
            await self._run_periodic_housekeeping(changed=bool(scope - failed - deferred))
            if failed:
                self._report("failed", error="routing_apply_failed")
            else:
                self._report("applying" if deferred else "applied")
            if model_id is None:
                return not failed and not deferred
            if PROVIDERS in failed or model_id in deferred:
                return False
            return model_id not in failed

    async def _run_periodic_housekeeping(self, *, changed: bool) -> None:
        """Run post-refresh late route removals, catalog retirement, and divergence logging."""
        if self.late_route_removals is not None:
            state_res = getattr(self.services, "route_state_resolver", None)
            try:
                if state_res is not None and not state_res.ready:
                    await state_res.load_all()
                if state_res is None or state_res.ready:
                    await self.late_route_removals()
                    self.late_route_removals = None
            except Exception:
                logger.warning("Late route removal recovery failed; retrying", exc_info=True)

        if self.retire_catalog_models is not None:
            try:
                await self.retire_catalog_models(self.services)
            except Exception:
                logger.warning("Catalog model retirement failed", exc_info=True)

        if not changed and self.undefined_providers:
            try:
                self._forget_undefined_providers(set())
            except Exception:
                logger.warning(
                    "Pending removed providers could not be unregistered during housekeeping",
                    exc_info=True,
                )

        if changed and self.report_weight_divergence is not None:
            with contextlib.suppress(Exception):
                self.report_weight_divergence(getattr(self.services, "router", None))

    async def _prepare_providers_in_tx(
        self,
        bound_store: Any,
        observed: dict[str, int],
        scope: set[str],
        *,
        epoch: str,
        read_fence_mark: int = 0,
        keyless_registered_by: int | None = None,
        admin_key_changes: dict[str, int] | None = None,
    ) -> tuple[set[str], set[str], Any | None]:
        """Read provider definitions, disabled providers, and tighten keys inside the snapshot tx."""
        from serving.adapters import dynamic_keys, provider_registry

        failed: set[str] = set()
        undefined: set[str] = set()
        db_keys_snap: Any | None = None
        reconciler = self.services.routing_reconciler
        if PROVIDERS in scope:
            defined = {row.provider for row in provider_registry.list_provider_definitions()}
            try:
                specs = configured_provider_specs()
                await provider_registry.apply_provider_definitions_at_boot(
                    bound_store,
                    reserved_providers=config_managed_provider_names(specs),
                    config_label_providers=config_route_provider_labels(specs),
                    remove_missing=True,
                )
            except Exception:
                failed.add(PROVIDERS)
                logger.warning("Provider definitions refresh failed; retrying", exc_info=True)
            undefined = defined - {
                row.provider for row in provider_registry.list_provider_definitions()
            }
            self.undefined_providers |= undefined

            provider_rev = observed.get(PROVIDERS, 0)
            try:
                raw_disabled = await bound_store.list_disabled_providers()
                disabled_set = frozenset(
                    str(
                        item["provider"]
                        if isinstance(item, dict)
                        or (hasattr(item, "__getitem__") and not isinstance(item, str))
                        else item
                    )
                    for item in raw_disabled
                )
                reconciler.security_gate.observe_disabled_providers(disabled_set)
                reconciler.security_gate.commit_disabled_providers(
                    disabled_set,
                    epoch=epoch,
                    provider_revision=provider_rev,
                    read_fence_mark=read_fence_mark,
                )
            except Exception:
                failed.add(PROVIDERS)
                logger.warning("Disabled providers refresh failed; retrying", exc_info=True)

            try:
                db_keys_snap = await dynamic_keys.read_db_keys_snapshot(
                    bound_store,
                    keyless_registered_by=keyless_registered_by,
                    epoch=epoch,
                    provider_revision=provider_rev,
                    admin_key_changes=admin_key_changes,
                )
                cache_bound = getattr(reconciler, "cache_bound_db_keys", None)
                if callable(cache_bound):
                    cache_bound(epoch, provider_rev, db_keys_snap.bound_key_ids)
                # Enforce revocations, disables, and stricter key tiers immediately
                # before slow out-of-transaction model builds begin.
                dynamic_keys.apply_db_keys_tightening(db_keys_snap)
            except Exception:
                failed.add(PROVIDERS)
                db_keys_snap = None
                logger.warning("Provider key tightening snapshot failed; retrying", exc_info=True)
        return failed, undefined, db_keys_snap

    async def _apply_with_reconciler(
        self,
        observed: dict[str, int],
        scope: set[str],
        *,
        pre_failed: set[str],
        undefined: set[str],
        db_keys_snap: Any | None = None,
        keyless_registered_by: int | None = None,
        literal_meta_models: frozenset[str] = frozenset(),
    ) -> tuple[set[str], set[str], set[str]]:
        """Reconcile models outside any DB transaction using ``RoutingReconciler``."""
        from serving.adapters import dynamic_keys

        reconciler = self.services.routing_reconciler
        op_store = self.services.operational_store
        failed = set(pre_failed)
        deferred: set[str] = set()
        unresolved: set[str] = set()

        if self.retire_catalog_models is not None:
            try:
                await self.retire_catalog_models(self.services)
            except Exception:
                logger.warning("Catalog model retirement failed", exc_info=True)

        raw_models = sorted((scope - _META_SCOPES) | (scope & set(literal_meta_models)))
        seen_canonical: set[str] = set()
        models: list[str] = []
        aliased_raw: list[str] = []
        for mid in raw_models:
            canonical = reconciler.canonical_model_id(mid)
            if canonical != mid:
                aliased_raw.append(mid)
            if canonical not in seen_canonical:
                seen_canonical.add(canonical)
                models.append(canonical)

        if PROVIDERS in failed:
            failed.update(models)
            models = []

        if models:
            reload_fn = self.reload_exclusions or reload_effective_route_resolvers
            try:
                await reload_fn(self.services)
            except Exception:
                logger.warning("Effective route exclusions reload failed; retrying", exc_info=True)
                failed.update(models)
                models = []

        epoch_aborted = False
        idx = 0
        while idx < len(models):
            model_id = models[idx]
            idx += 1
            try:
                if model_id in observed and await self._changed_since(model_id, observed):
                    deferred.add(model_id)
                    continue
                await reconciler.reconcile_model(model_id, op_store=op_store)
            except EpochChangedError:
                deferred.update(models[idx - 1 :])
                epoch_aborted = True
                break
            except RoutingBuildRacedError:
                deferred.add(model_id)
            except Exception as exc:
                failed.add(model_id)
                if isinstance(exc, RoutesNotResolvedError) and getattr(exc, "nimbus_only", False):
                    unresolved.add(model_id)
                if model_id in self._reported:
                    logger.warning(
                        "Routing configuration for model=%s still could not be applied; "
                        "retrying: %s",
                        model_id,
                        exc,
                    )
                else:
                    self._reported.add(model_id)
                    logger.warning(
                        "Routing configuration for model=%s could not be applied; retrying",
                        model_id,
                        exc_info=True,
                    )
            if not epoch_aborted and aliased_raw:
                remaining_aliases: list[str] = []
                for alias_id in aliased_raw:
                    if (
                        reconciler.canonical_model_id(alias_id) == alias_id
                        and alias_id not in seen_canonical
                    ):
                        seen_canonical.add(alias_id)
                        models.append(alias_id)
                    else:
                        remaining_aliases.append(alias_id)
                aliased_raw = remaining_aliases

        try:
            self._forget_undefined_providers(undefined)
        except Exception:
            failed.add(PROVIDERS)
            logger.warning("Removed providers could not be unregistered; retrying", exc_info=True)

        # Commit additive keys and tier relaxations after model builds complete;
        # revocations were already enforced before builds began.
        try:
            if db_keys_snap is not None:
                dynamic_keys.commit_db_keys_snapshot(db_keys_snap)
                missing_provs = dynamic_keys.get_known_providers() - set(db_keys_snap.snapshots)
                if missing_provs:
                    await dynamic_keys.reconcile_db_keys(
                        op_store, keyless_registered_by=keyless_registered_by
                    )
            elif PROVIDERS not in failed:
                await dynamic_keys.reconcile_db_keys(
                    op_store, keyless_registered_by=keyless_registered_by
                )
        except dynamic_keys.ProviderKeysChangedError as exc:
            # Read again whatever the counters say: the ones this refresh read
            # may include the change already.
            deferred.add(PROVIDERS)
            logger.info("%s; the next refresh applies them", exc)
        except Exception:
            failed.add(PROVIDERS)
            logger.warning("Provider key refresh failed; retrying", exc_info=True)
        return failed, deferred, unresolved

    def _forget_undefined_providers(self, undefined: set[str]) -> None:
        """Unregister providers whose definitions went, once no route here uses them."""
        from serving.adapters import dynamic_keys, provider_registry

        for provider in sorted(self.undefined_providers):
            if (
                provider_registry.get_provider_definition(provider) is not None
                or provider not in dynamic_keys.get_known_providers()
                or dynamic_keys.unregister_known_provider(provider)
            ):
                self.undefined_providers.discard(provider)
            elif provider in undefined:
                logger.info(
                    "Provider %s was removed, but a route this process serves still uses "
                    "it; it stays known until no route does",
                    provider,
                )

    async def _changed_since(self, model_id: str, observed: dict[str, int]) -> bool:
        """Whether *model_id* changed after this refresh's snapshot was taken."""
        async with self.pool.acquire() as conn:
            revision = await conn.fetchval(_MODEL_REVISION_SQL, model_id)
        return revision is not None and int(revision) != observed.get(model_id)

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self.interval)
            await self.refresh()


async def status_group(store: Any) -> dict[str, Any]:
    """Return the routing source's version and registered-process acknowledgements."""
    from serving.config import instances

    async with (
        store.connection() as conn,
        conn.transaction(isolation="repeatable_read", readonly=True),
    ):
        version, _ = await revisions.read_version(conn, "routing")
        found = await instances.fetch_instances(conn)
    return {
        "name": GROUP,
        "keys": [],
        "schema_version": 1,
        "source": "routing",
        "version": version.as_dict() if version else None,
        "contract": {"active": True, "schema_version": 1},
        "coverage": instances.coverage(
            found,
            group=GROUP,
            schema_version=1,
            epoch=version.epoch if version else None,
            revision=version.revision if version else None,
        ),
        "instances": [
            {
                "instance_id": item["instance_id"],
                "build": item["build"],
                "lifecycle": item["lifecycle"],
                "started_at": item["started_at"],
                "heartbeat_age_seconds": item["heartbeat_age_seconds"],
                "stale": item["stale"],
                "supports": instances.supports(item["capabilities"], GROUP, 1),
                "status": (item["groups"] or {}).get(GROUP),
            }
            for item in found
        ],
    }
