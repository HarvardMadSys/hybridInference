"""Synchronize committed Admin routing edits across backend processes.

The database records only changed model identifiers and counters. Each changed
model is brought to its stored rows on its own, keeping what already matches:
unrelated models, unchanged routes and unchanged strategies keep their router
instances, learned state and requests in flight. A model that cannot be applied
is retried without holding back the others or the credential state, which every
refresh publishes last. The existing instance reporter records whether this
process applied its observed counters, and which models it could not.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from serving.config import live, revisions
from serving.routing_runtime.errors import RoutesNotResolvedError
from serving.routing_runtime.refresh import (
    model_router_transition_lock,
    reload_effective_route_resolvers,
)
from serving.routing_runtime.snapshot import PROVIDERS_SCOPE
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from serving.routing_runtime.refresh import ReconcileModelFn
    from serving.routing_runtime.snapshot import StoredModelRoutes

logger = get_logger(__name__)
GROUP = "routing.runtime"
#: The counter that provider definitions, provider keys and env-key state share.
PROVIDERS = PROVIDERS_SCOPE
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
    # used them: each refresh that applies a change unregisters those no route
    # uses any more.
    undefined_providers: set[str] = field(default_factory=set)
    # Failed models whose traceback is logged: until one applies, each further
    # failure is logged in one line.
    _reported: set[str] = field(default_factory=set)
    reconcile_model: ReconcileModelFn | None = None
    reload_resolvers: Callable[[Any], Awaitable[None]] | None = None
    read_routes: Callable[[Any], Awaitable[dict[str, StoredModelRoutes]]] | None = None
    _task: asyncio.Task | None = None
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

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

    def _scope(self, observed: dict[str, int]) -> set[str]:
        """Return what this refresh reconciles: changed counters and earlier failures."""
        scope = {
            key
            for key in observed.keys() | self.applied.keys()
            if observed.get(key) != self.applied.get(key)
        }
        scope |= self.failed
        if self.version is None:
            # Boot restored this state from the store a moment ago. Every model
            # the store names is checked against it; what matches is kept.
            scope |= observed.keys() | {PROVIDERS}
        elif self.checked is not None and self.version.epoch != self.checked.epoch:
            # A restored database may have the same counters for different
            # values. Reconcile every local model as well, so a model removed
            # by the restore is retired too.
            scope |= observed.keys() | self.applied.keys() | {PROVIDERS}
            scope |= set(self.services.router.routes)
        elif PROVIDERS in scope:
            # A key or provider change can make a route that could not be
            # built buildable (a re-enabled key), or the reverse.
            scope |= observed.keys()
        return scope

    async def refresh(self, *, model_id: str | None = None) -> bool:
        """Apply a snapshot and report whether this pass synchronized the requested model.

        A previous version says nothing about a failed read or an edit deferred
        during this pass.
        """
        from serving.adapters import dynamic_keys

        async with self._lock:
            # What start could not build for a fault that can pass is retried
            # like a failure, whether or not the store has a counter for it.
            retry = getattr(self.services, "routing_retry_models", None)
            if isinstance(retry, set) and retry:
                self.failed |= retry
                retry.clear()
            try:
                # Taken before the snapshot's first read: a key-less route
                # registered after it may be of a provider the snapshot does not
                # show yet, and is judged by the next refresh instead.
                keyless_mark = dynamic_keys.keyless_registration_mark()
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
                    if not scope:
                        self.version = checked
                        self._report("applied")
                        return True
                    self._report("applying")
                    store = self.services.operational_store.on_connection(conn)
                    failed, deferred, unresolved = await self._apply(
                        store, observed, scope, keyless_registered_by=keyless_mark
                    )
            except Exception:
                self._report("failed", error="routing_apply_failed")
                logger.warning("Routing configuration refresh failed; retrying", exc_info=True)
                return False
            for key in scope - failed - deferred:
                if key in observed:
                    self.applied[key] = observed[key]
                else:
                    self.applied.pop(key, None)
            self.failed = failed
            self.unresolved = unresolved
            self._reported &= failed
            self.version = checked
            if failed:
                self._report("failed", error="routing_apply_failed")
            else:
                self._report("applying" if deferred else "applied")
            if model_id is None:
                return not failed and not deferred
            if PROVIDERS in failed or model_id in deferred:
                return False
            return model_id not in failed

    async def _apply(
        self,
        store: Any,
        observed: dict[str, int],
        scope: set[str],
        *,
        keyless_registered_by: int | None = None,
    ) -> tuple[set[str], set[str], set[str]]:
        """Apply provider definitions, each model in *scope* on its own, then credentials.

        Providers whose definitions went are unregistered once the models are
        reconciled, before the credentials (:meth:`_forget_undefined_providers`).

        *keyless_registered_by* is the key-less registration mark taken before
        this snapshot (``dynamic_keys.keyless_registration_mark``).

        Returns the keys that failed, to retry, the models left to the next
        refresh because they changed after this snapshot was taken, and the
        subset of failed models waiting only on local Nimbus DNS.
        """
        from serving.adapters import dynamic_keys, provider_registry
        from serving.routing_runtime import (
            provider_specs as runtime_provider_specs,
            snapshot as runtime_snapshot,
        )

        reconcile_fn = self.reconcile_model
        reload_fn = self.reload_resolvers or reload_effective_route_resolvers
        read_fn = self.read_routes or runtime_snapshot.read_stored_model_routes

        failed: set[str] = set()
        deferred: set[str] = set()
        unresolved: set[str] = set()
        models = sorted(scope - {PROVIDERS})
        undefined: set[str] = set()
        if PROVIDERS in scope:
            defined = {row.provider for row in provider_registry.list_provider_definitions()}
            try:
                specs = runtime_provider_specs.configured_provider_specs()
                await provider_registry.apply_provider_definitions_at_boot(
                    store,
                    reserved_providers=runtime_provider_specs.config_managed_provider_names(specs),
                    config_label_providers=runtime_provider_specs.config_route_provider_labels(
                        specs
                    ),
                    remove_missing=True,
                )
            except Exception:
                failed.add(PROVIDERS)
                logger.warning("Provider definitions refresh failed; retrying", exc_info=True)
            undefined = defined - {
                row.provider for row in provider_registry.list_provider_definitions()
            }
            self.undefined_providers |= undefined
        stored = None
        if models and PROVIDERS not in failed:
            try:
                # A new strategy must not overtake the exclusions that
                # allowed it. Failure defers the models but not key revocation.
                await reload_fn(self.services)
                stored = await read_fn(store)
            except Exception:
                logger.warning("Routing rows could not be read; retrying", exc_info=True)
        if stored is None:
            # Without the providers or the rows, a route could look unbuildable
            # and be dropped; every model waits for the next refresh instead.
            failed.update(models)
            models = []
        if models and reconcile_fn is None:
            # Mark models failed without aborting before dynamic_keys.reconcile_db_keys,
            # preserving the invariant that model failures never delay key revocation.
            failed.update(models)
            logger.error(
                "RoutingSynchronizer requires an explicit reconcile_model callback; "
                "marking models failed while still reconciling credentials: %s",
                models,
            )
            models = []
        for model_id in models:
            try:
                async with model_router_transition_lock(self.services, model_id):
                    if await self._changed_since(model_id, observed):
                        deferred.add(model_id)
                        continue
                    await reconcile_fn(self.services, store, model_id, stored.get(model_id))
            except Exception as exc:
                failed.add(model_id)
                if isinstance(exc, RoutesNotResolvedError) and exc.nimbus_only:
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
        try:
            self._forget_undefined_providers(undefined)
        except Exception:
            failed.add(PROVIDERS)
            logger.warning("Removed providers could not be unregistered; retrying", exc_info=True)
        # Credential state last, and whatever failed above: a route rebuilt from
        # this snapshot cannot outlive a revocation in it, and no model that
        # cannot be applied holds a revocation back.
        try:
            await dynamic_keys.reconcile_db_keys(store, keyless_registered_by=keyless_registered_by)
        except Exception:
            failed.add(PROVIDERS)
            logger.warning("Provider key refresh failed; retrying", exc_info=True)
        return failed, deferred, unresolved

    def _forget_undefined_providers(self, undefined: set[str]) -> None:
        """Unregister the providers whose definitions went, once no route here uses them.

        Removing a definition unregisters its provider unless an adapter still
        pools keys under it (``dynamic_keys.unregister_known_provider``): a
        route to the provider, or a catalog route whose
        ``route_metadata.key_provider`` names it. When another process deletes
        a provider's last route and then the provider, this process sees both
        in one snapshot, and the route goes only with the models reconciled
        after the definitions. A provider left known would keep its name from a
        new provider here, and its place on the Keys tab, until a restart. So
        each is tried again by the same rule once the models are reconciled,
        and by each later refresh that applies a change while a route still
        uses it: a model that could not be applied now may be later. One
        defined again meanwhile is known for that definition, and stays.

        *undefined* names the providers whose definitions this refresh removed;
        one a route still uses is logged.
        """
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
        """Whether *model_id* changed after this refresh's snapshot was taken.

        Read outside the snapshot, under the model's transition lock. An edit
        made through this process has by then installed what it committed, and
        applying the older rows would undo it until the next refresh, which
        applies the newer ones instead.
        """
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
