"""Application bootstrap utilities.

This module centralizes initialization and shutdown of core services such as
the routing executor, model registry, and database pools. It is intentionally
free of HTTP concerns so it can be imported from multiple entry points
(e.g., CLI tools, tests, or the FastAPI app factory).
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import functools
import gc
import os
from typing import TYPE_CHECKING, Any

from dotenv import load_dotenv

from migrations.compat import SchemaNotReady, require_schema
from routing.dependencies import RouterBuildDependencies
from routing.endpoint_health import EndpointHealthRegistry
from routing.manager import RoutingManager
from routing.model_router_registry import ModelRouterRegistry
from routing.nimbus import NimbusRoutingError
from routing.routers import FixedRouter, ManagedRouter
from serving import spend_ledger
from serving.adapters.nimbus_lease import close_nimbus_lease_clients
from serving.admin.provider_quotas import resolve_serving_quota_fetcher
from serving.auto_mode import (
    AutoMode,
    auto_mode_from_document,
    auto_mode_from_readonly_snapshot,
)
from serving.batch.model_limits import BatchModelLimits
from serving.config import app_config, live as live_config
from serving.config.app_config_store import AppConfigStore, connect as connect_app_config
from serving.config.batch_routes import BatchRouteResolver
from serving.config.disabled_providers import DisabledProviderResolver
from serving.config.documents import (
    catalog_entry_problem,
    check as check_document,
    describe_validation_error,
    get as get_document,
)
from serving.config.experiments import RETENTION_DAYS_KEY, ExperimentResolver
from serving.config.lab_machines import LabMachineResolver
from serving.config.model_concurrency import ModelConcurrencyResolver
from serving.config.model_visibility import ModelVisibilityResolver
from serving.config.nimbus_instances import reconcile_manager
from serving.config.offload_routes import AppliedOffloadPolicies, OffloadRouteResolver
from serving.config.route_states import RouteStateResolver
from serving.config.settings import get_settings
from serving.config.weight_overrides import WeightOverrideResolver
from serving.extensions import load_backend_extensions
from serving.http import AsyncHTTPClient
from serving.observability import alert_runtime, detached_tasks
from serving.observability.alert_history import runtime as alert_history_runtime
from serving.observability.alerts import flush_settling, redact_webhook_urls
from serving.observability.routing_sink import ServingHealthAlertSink
from serving.servers.routewise_compat import (
    ROUTEWISE_AVAILABLE,
    EnvelopeNotCalibratedError,
    RouteWiseRouter,
    RouteWiseSettingsResolver,
    apply_routewise_settings_to_router,
    routewise_router_for,
)
from serving.setup_state import init_setup_state
from serving.storage.accounting_schema import (
    AccountingSchemaUnavailable,
    require_accounting_schema,
)
from serving.storage.batch_file_store import BatchFileStore
from serving.storage.batch_store import BatchStore
from serving.storage.batch_webhook_store import BatchWebhookStore
from serving.storage.cache import CachedOperationalStore
from serving.storage.cache_backend import InMemoryCache
from serving.storage.erasure_fence import ErasureFenceUnavailable
from serving.storage.experiment_store import (
    ExperimentStore,
    register_retention_job as register_experiment_retention_job,
)
from serving.storage.pools import DatabasePools
from serving.storage.postgres_log import PostgresLogStore
from serving.storage.postgres_operational import PostgresOperationalStore
from serving.storage.responses_store import ResponseStore
from serving.utils import email_scheduler
from serving.utils.logging import get_logger, setup_logging
from serving.utils.workers import configured_worker_count

from .concurrency import UserConcurrencyLimiter
from .deps import AppServices, database_enabled
from .model_availability import record_skipped_model, record_skipped_models
from .registry import (
    ModelLoadReport,
    ModelRegistrationInfo,
    register_from_models_document,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

logger = get_logger(__name__)

# Strong references to fire-and-forget background tasks created at startup.
# asyncio holds only weak refs to running tasks, so without this set the
# garbage collector can cancel mid-flight tasks.
_BACKGROUND_TASKS: set = set()

# The boot-time configuration load uses the same retry policy as pool initialization.
_CONFIG_LOAD_ATTEMPTS = 3
_CONFIG_LOAD_RETRY_DELAY = 2  # seconds

# How long shutdown waits to announce circuits still settling their recovery:
# one webhook post each, sent concurrently, under the sink's own 5 s timeout.
_SETTLE_FLUSH_BUDGET_SEC = 10.0

# How long shutdown waits for the background tasks it cancelled.
_BACKGROUND_STOP_SECONDS = 5.0

# Environment variables controlling opt-in startup GC freeze and threshold tuning.
#
# ``app.py:lifespan()`` already freezes the ~500k module, schema and route
# objects loaded before ``bootstrap.initialize()``. Both hooks below are
# opt-in (default disabled) so out-of-the-box serving runs with unmodified
# Python GC (zero extra ``gc.collect()``, ``gc.freeze()``, or
# ``gc.set_threshold()`` calls during bootstrap). When explicitly enabled via
# ``HI_GC_FREEZE=1`` and/or ``HI_GC_THRESHOLDS=t0,t1,t2`` (for example
# ``50000,20,20`` on dedicated single-worker streaming deployments), bootstrap
# freezes post-extension startup modules before replaceable routers/services are
# instantiated and applies the requested thresholds. GC is never disabled: zero
# or negative thresholds are rejected.
GC_FREEZE_ENV = "HI_GC_FREEZE"
GC_THRESHOLDS_ENV = "HI_GC_THRESHOLDS"
_MAX_GC_THRESHOLD0 = 1_000_000
_MAX_GC_THRESHOLD_OLDER = 10_000
_FALSE_ENV_VALUES = frozenset({"0", "false", "no", "off"})
_TRUE_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_DEFAULT_GC_THRESHOLD_SENTINELS = frozenset({"default", "python", "none", "off"})

_SAVED_GC_THRESHOLDS: tuple[int, int, int] | None = None
_BOOTSTRAP_FROZE_GC = False


def _gc_freeze_enabled(raw: str | None) -> bool:
    """Return whether bootstrap's opt-in post-extension ``gc.freeze()`` hook is enabled."""
    if raw is None:
        return False
    normalized = raw.strip().lower()
    if not normalized or normalized in _FALSE_ENV_VALUES:
        return False
    if normalized in _TRUE_ENV_VALUES:
        return True
    logger.warning(
        "Ignoring invalid %s=%r (expected boolean 1/0/true/false); defaulting to disabled",
        GC_FREEZE_ENV,
        raw,
    )
    return False


def _parse_gc_thresholds(raw: str | None) -> tuple[int, int, int] | None:
    """Parse opt-in ``HI_GC_THRESHOLDS`` into a positive 3-tuple, or ``None`` to leave GC untouched."""
    if raw is None or not raw.strip():
        return None
    normalized = raw.strip().lower()
    if normalized in _DEFAULT_GC_THRESHOLD_SENTINELS:
        return None
    parts = [part.strip() for part in raw.split(",")]
    if len(parts) != 3:
        logger.warning(
            "Ignoring invalid %s=%r (expected 't0,t1,t2' or 'default'); keeping current GC thresholds",
            GC_THRESHOLDS_ENV,
            raw,
        )
        return None
    try:
        t0, t1, t2 = (int(part) for part in parts)
    except ValueError:
        logger.warning(
            "Ignoring non-integer %s=%r; keeping current GC thresholds",
            GC_THRESHOLDS_ENV,
            raw,
        )
        return None
    if not (
        1 <= t0 <= _MAX_GC_THRESHOLD0
        and 1 <= t1 <= _MAX_GC_THRESHOLD_OLDER
        and 1 <= t2 <= _MAX_GC_THRESHOLD_OLDER
    ):
        logger.warning(
            "Ignoring out-of-range %s=%r (every generation threshold must be >= 1; GC cannot be "
            "disabled); keeping current GC thresholds",
            GC_THRESHOLDS_ENV,
            raw,
        )
        return None
    return (t0, t1, t2)


def configure_serving_gc() -> None:
    """Apply opt-in post-extension ``gc.freeze()`` and GC thresholds when configured.

    Called during :func:`initialize` after extension and runtime-module imports
    and before replaceable services/routers are created. When ``HI_GC_FREEZE``
    and ``HI_GC_THRESHOLDS`` are unset, this function is a strict no-op and
    leaves Python's existing GC state untouched. Threshold overrides are
    restored cleanly by :func:`restore_serving_gc` on shutdown or startup
    failure.
    """
    global _SAVED_GC_THRESHOLDS, _BOOTSTRAP_FROZE_GC

    if _gc_freeze_enabled(os.environ.get(GC_FREEZE_ENV)):
        gc.collect()
        gc.freeze()
        _BOOTSTRAP_FROZE_GC = True

    thresholds = _parse_gc_thresholds(os.environ.get(GC_THRESHOLDS_ENV))
    if thresholds is not None:
        if _SAVED_GC_THRESHOLDS is None:
            _SAVED_GC_THRESHOLDS = gc.get_threshold()
        gc.set_threshold(*thresholds)
        logger.info(
            "Configured serving GC (freeze=%s, frozen_objects=%d, thresholds=%s)",
            _BOOTSTRAP_FROZE_GC,
            gc.get_freeze_count(),
            gc.get_threshold(),
        )


def restore_serving_gc() -> None:
    """Restore GC thresholds changed by :func:`configure_serving_gc`.

    Intentionally avoids calling process-global ``gc.unfreeze()`` so objects
    frozen by unrelated startup code remain undisturbed.
    """
    global _SAVED_GC_THRESHOLDS, _BOOTSTRAP_FROZE_GC

    if _SAVED_GC_THRESHOLDS is not None:
        saved, _SAVED_GC_THRESHOLDS = _SAVED_GC_THRESHOLDS, None
        gc.set_threshold(*saved)
    _BOOTSTRAP_FROZE_GC = False


def _describe_exc(exc: BaseException) -> str:
    """Render *exc* so the type survives even when the message is empty.

    ``asyncio.TimeoutError`` — the shape a lock-blocked migration used to take —
    stringifies to the empty string, so plain ``f"{exc}"`` logged
    ``initialization failed: .`` and hid the cause of a production outage.
    """
    return repr(exc)


class _RouteWiseRouterTypeError(TypeError):
    """Signal that a declared RouteWise strategy returned the wrong type."""


def _collect_routewise_routers(
    model_router_registry: ModelRouterRegistry,
    model_infos: list[ModelRegistrationInfo],
    managed_routers: list[ManagedRouter],
) -> tuple[list[RouteWiseRouter], dict[int, set[str]], dict[int, dict[str, str]]]:
    """Collect RouteWise routers and their model aliases for lifecycle/bootstrap."""
    routewise_routers: list[RouteWiseRouter] = []
    model_ids_by_router: dict[int, set[str]] = {}
    donor_overrides_by_router: dict[int, dict[str, str]] = {}
    aliases_by_model = {info.model_id: list(info.aliases or ()) for info in model_infos}
    managed_ids = {id(existing) for existing in managed_routers}
    for info in model_infos:
        strategy = model_router_registry.get_router_name(info.model_id)
        if strategy not in ("routewise", "nimbus"):
            continue
        owner = model_router_registry.get_router(info.model_id)
        routewise_router = routewise_router_for(owner)
        if not isinstance(owner, ManagedRouter) or (
            routewise_router is None
            and (strategy == "routewise" or getattr(owner, "uses_cloud_routewise", False))
        ):
            raise _RouteWiseRouterTypeError(
                f"{strategy} strategy returned {type(owner).__name__} for model {info.model_id!r}"
            )
        if id(owner) not in managed_ids:
            managed_routers.append(owner)
            managed_ids.add(id(owner))
        if routewise_router is None:
            continue
        model_ids_by_router.setdefault(id(routewise_router), set()).update(
            [info.model_id, *(info.aliases or ())]
        )
        donors = routewise_router.config.envelope_bootstrap_donor_models or []
        for donor in donors:
            if donor == info.model_id:
                continue
            overrides = donor_overrides_by_router.setdefault(id(routewise_router), {})
            for donor_id in (donor, *aliases_by_model.get(donor, [])):
                overrides[donor_id] = info.model_id
        if all(id(existing) != id(routewise_router) for existing in routewise_routers):
            routewise_routers.append(routewise_router)
    return routewise_routers, model_ids_by_router, donor_overrides_by_router


def _is_live_routing_table_active(live_routing_table: Any | None) -> bool:
    """Return whether *live_routing_table* has completed seeding or holds publication state."""
    return live_routing_table is not None and (
        bool(getattr(live_routing_table, "initial_seed_completed", False))
        or live_routing_table.has_published_history
        or live_routing_table.has_any_bundle()
    )


def _collect_routewise_from_published(
    live_routing_table: Any,
    model_router_registry: ModelRouterRegistry,
    model_infos: list[ModelRegistrationInfo],
    managed_routers: list[ManagedRouter],
) -> tuple[list[RouteWiseRouter], dict[int, set[str]], dict[int, dict[str, str]]]:
    """Collect active RouteWise routers after cold-start reconciliation without resurrecting retired models."""
    live_table_active = _is_live_routing_table_active(live_routing_table)
    published_bundles = live_routing_table.all_bundles()
    routewise_routers: list[RouteWiseRouter] = []
    routewise_ids: set[int] = set()
    model_ids_by_router: dict[int, set[str]] = {}
    donor_overrides_by_router: dict[int, dict[str, str]] = {}

    aliases_by_model: dict[str, list[str]] = {
        info.model_id: list(info.aliases or ()) for info in model_infos
    }
    for bundle in published_bundles.values():
        aliases_by_model[bundle.model_id] = list(bundle.aliases)

    if live_table_active:
        # Once seeding has completed, managed_routers is derived solely from active
        # published bundles so unserved zero-weight catalog models, staged routes,
        # and unbundled registry-only instances are never replayed or started.
        managed_routers.clear()
        managed_ids: set[int] = set()
    else:
        # Unseeded static-injection fallback: keep non-retired pre-collected routers
        # while dropping any belonging to embedding, retired, or staged bundles.
        inactive_bundle_routers = {
            id(bundle.router)
            for bundle in published_bundles.values()
            if bundle.model_type == "embedding"
            or live_routing_table.is_model_retired(bundle.model_id)
            or not getattr(bundle.route, "published", True)
        }
        managed_routers[:] = [
            r
            for r in managed_routers
            if not live_routing_table.is_router_retired(r) and id(r) not in inactive_bundle_routers
        ]
        managed_ids = {id(existing) for existing in managed_routers}

    for bundle in published_bundles.values():
        if (
            bundle.model_type == "embedding"
            or live_routing_table.is_model_retired(bundle.model_id)
            or not getattr(bundle.route, "published", True)
        ):
            continue
        owner = bundle.router
        if live_routing_table.is_router_retired(owner):
            continue
        routewise_router = routewise_router_for(owner)
        if (bundle.strategy in ("routewise", "nimbus") or routewise_router is not None) and (
            not isinstance(owner, ManagedRouter)
            or (
                routewise_router is None
                and (
                    bundle.strategy == "routewise" or getattr(owner, "uses_cloud_routewise", False)
                )
            )
        ):
            raise _RouteWiseRouterTypeError(
                f"{bundle.strategy} strategy returned {type(owner).__name__} "
                f"for model {bundle.model_id!r}"
            )
        if isinstance(owner, ManagedRouter) and id(owner) not in managed_ids:
            managed_routers.append(owner)
            managed_ids.add(id(owner))
        if routewise_router is None:
            continue
        rw_id = id(routewise_router)
        model_ids_by_router.setdefault(rw_id, set()).update([bundle.model_id, *bundle.aliases])
        donors = routewise_router.config.envelope_bootstrap_donor_models or []
        for donor in donors:
            if donor == bundle.model_id:
                continue
            overrides = donor_overrides_by_router.setdefault(rw_id, {})
            for donor_id in (donor, *aliases_by_model.get(donor, [])):
                overrides[donor_id] = bundle.model_id
        if rw_id not in routewise_ids:
            routewise_routers.append(routewise_router)
            routewise_ids.add(rw_id)

    if not live_table_active:
        # Fallback ONLY for unseeded static injection (before initial seeding);
        # never collect registry-only models once live_routing_table is active.
        unseeded_infos = [
            info
            for info in model_infos
            if info.model_id not in published_bundles
            and not live_routing_table.is_model_retired(info.model_id)
            and live_routing_table.model_generation(info.model_id) == 0
        ]
        if unseeded_infos:
            (
                extra_routers,
                extra_model_ids,
                extra_donors,
            ) = _collect_routewise_routers(model_router_registry, unseeded_infos, managed_routers)
            for rw in extra_routers:
                if id(rw) not in routewise_ids:
                    routewise_routers.append(rw)
                    routewise_ids.add(id(rw))
            for rw_id, mids in extra_model_ids.items():
                model_ids_by_router.setdefault(rw_id, set()).update(mids)
            for rw_id, overrides in extra_donors.items():
                donor_overrides_by_router.setdefault(rw_id, {}).update(overrides)

        configured_ids = set(model_router_registry.configured_model_ids())
        unseeded_runtime_ids: set[str] = set()
        for candidate_mid in set(model_router_registry.registered_models()) - configured_ids:
            if (
                candidate_mid in published_bundles
                or live_routing_table.is_model_retired(candidate_mid)
                or live_routing_table.model_generation(candidate_mid) > 0
            ):
                continue
            strat_name = model_router_registry.get_router_name(candidate_mid)
            if strat_name == "routewise":
                unseeded_runtime_ids.add(candidate_mid)
                continue
            cand_owner = model_router_registry.get_router(candidate_mid)
            if routewise_router_for(cand_owner) is not None or (
                getattr(cand_owner, "uses_cloud_routewise", False) is True
            ):
                unseeded_runtime_ids.add(candidate_mid)
        if unseeded_runtime_ids:
            (
                runtime_routewise_routers,
                runtime_routewise_model_ids_by_router,
            ) = _collect_routewise_runtime_routers(
                model_router_registry,
                unseeded_runtime_ids,
                managed_routers,
            )
            for router_obj in runtime_routewise_routers:
                if id(router_obj) not in routewise_ids:
                    routewise_routers.append(router_obj)
                    routewise_ids.add(id(router_obj))
            for router_id, model_ids in runtime_routewise_model_ids_by_router.items():
                model_ids_by_router.setdefault(router_id, set()).update(model_ids)

    return routewise_routers, model_ids_by_router, donor_overrides_by_router


def _collect_routewise_runtime_routers(
    model_router_registry: ModelRouterRegistry,
    model_ids: set[str],
    managed_routers: list[ManagedRouter],
) -> tuple[list[RouteWiseRouter], dict[int, set[str]]]:
    """Collect DB-restored runtime RouteWise routers by their runtime model ids."""
    routewise_routers: list[RouteWiseRouter] = []
    routewise_router_ids: set[int] = set()
    model_ids_by_router: dict[int, set[str]] = {}
    managed_ids = {id(existing) for existing in managed_routers}
    for model_id in sorted(model_ids):
        owner = model_router_registry.get_router(model_id)
        routewise_router = routewise_router_for(owner)
        if routewise_router is None or not isinstance(owner, ManagedRouter):
            raise _RouteWiseRouterTypeError(
                "restored routewise strategy returned "
                f"{type(owner).__name__} for model {model_id!r}"
            )
        router_id = id(routewise_router)
        model_ids_by_router.setdefault(router_id, set()).add(model_id)
        if router_id not in routewise_router_ids:
            routewise_routers.append(routewise_router)
            routewise_router_ids.add(router_id)
        if id(owner) not in managed_ids:
            managed_routers.append(owner)
            managed_ids.add(id(owner))
    return routewise_routers, model_ids_by_router


def _report_route_weight_divergence(
    router: Any | None,
    *,
    live_routing_table: Any | None = None,
) -> None:
    """Announce routes whose runtime weight no longer matches their config.

    Never lets a diagnostic abort the caller: this runs in bootstrap and inside
    the routing refresh, and losing route weights over a logging fault would be a
    strictly worse outcome than losing the log line.
    """
    from serving.routing_runtime.view import log_published_route_weight_divergence

    if router is None and live_routing_table is None:
        return
    try:
        log_published_route_weight_divergence(router, live_table=live_routing_table)
    except Exception:
        logger.warning("Route weight divergence report failed", exc_info=True)


def _spawn_background_task(coro: Awaitable[Any]) -> asyncio.Task[Any]:
    """Schedule *coro* on the running loop and keep a strong reference until done."""
    task = asyncio.create_task(coro)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return task


def _spawn_nonfatal_backfill(label: str, action: Callable[[], Awaitable[Any]]) -> asyncio.Task[Any]:
    """Run a startup backfill in the background, logging failures as non-fatal warnings."""

    async def _run() -> None:
        try:
            await action()
        except Exception as bf_exc:
            logger.warning(f"{label} backfill failed (non-fatal): {bf_exc}")

    return _spawn_background_task(_run())


async def _run_periodic_refresh(
    action: Callable[[], Awaitable[Any]],
    *,
    interval_seconds: float,
    failure_message: str,
) -> None:
    """Sleep *interval_seconds* then run *action* forever, logging non-fatal errors."""
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            await action()
        except Exception:
            logger.warning(failure_message, exc_info=True)


async def _attach_route_states(router: Any, store: Any) -> RouteStateResolver:
    """Attach the per-route admin state resolver to the shared router, loaded if it can be.

    Attached even when the first load fails, as the offload resolver is: the
    refresh loop retries the read, and until it lands routing sees no route
    states while the admin state endpoints refuse to write (``ready``).
    """
    resolver = RouteStateResolver(store)
    try:
        await resolver.load_all()
    except Exception:
        logger.warning(
            "Route state snapshot load failed; retrying in the background",
            exc_info=True,
        )
    router.route_state_resolver = resolver
    return resolver


async def _apply_route_removals_after_boot(services: AppServices) -> None:
    """Reconcile models with deleted config routes once the states load after boot."""
    resolver = services.route_state_resolver
    if resolver is None:
        return
    for model_id in sorted({model_id for model_id, _route_id in resolver.removed_routes()}):
        await services.routing_reconciler.reconcile_model(
            model_id,
            op_store=services.operational_store,
            raise_on_unresolved=False,
        )


async def _refresh_batch_route_snapshots(
    resolver: BatchRouteResolver,
    *,
    interval_seconds: float = 10.0,
) -> None:
    """Periodically reload the per-route batch choices so workers converge after admin edits.

    No RouteWise rebuild follows a change: a batch request's routes are worked
    out from the snapshot when it is dispatched.
    """
    await _run_periodic_refresh(
        resolver.load_all,
        interval_seconds=interval_seconds,
        failure_message="Batch route snapshot refresh failed",
    )


async def _refresh_lab_machine_snapshots(
    resolver: LabMachineResolver,
    *,
    interval_seconds: float = 10.0,
) -> None:
    """Periodically reload the lab machine switches so workers converge after admin edits."""
    await _run_periodic_refresh(
        resolver.load_all,
        interval_seconds=interval_seconds,
        failure_message="Lab machine switch refresh failed",
    )


async def _load_lab_machines(store: Any) -> LabMachineResolver:
    """Return the lab machine switches, loaded if they can be.

    Returned even when the first load fails: until the refresh loop's read
    lands, every lab machine is off and the admin view reports ``ready`` false.
    """
    resolver = LabMachineResolver(store)
    try:
        await resolver.load_all()
    except Exception:
        logger.warning(
            "Lab machine switch load failed; every lab machine is off until a reload succeeds",
            exc_info=True,
        )
    return resolver


async def _attach_batch_routes(
    router: Any, store: Any, lab_machines: LabMachineResolver | None = None
) -> BatchRouteResolver:
    """Attach the per-route batch choices to the shared router, loaded if they can be.

    Attached even when the first load fails: until the refresh loop's read
    lands, every route follows its locality, and the admin batch endpoint
    refuses to write (``ready``). *lab_machines* holds the switches lab routes
    need; without them every lab route is off.
    """
    resolver = BatchRouteResolver(store, lab_machines=lab_machines)
    try:
        await resolver.load_all()
    except Exception:
        logger.warning(
            "Batch route snapshot load failed; retrying in the background",
            exc_info=True,
        )
    router.batch_route_resolver = resolver
    return resolver


async def _refresh_experiment_snapshots(
    resolver: ExperimentResolver,
    *,
    interval_seconds: float = 10.0,
) -> None:
    """Periodically reload the experiments so workers converge after admin edits.

    A process whose reloads keep failing runs nothing once its snapshot is a
    minute old (``ExperimentResolver.ready``), so an experiment stopped through
    another process is not left running here.
    """
    await _run_periodic_refresh(
        resolver.load_all,
        interval_seconds=interval_seconds,
        failure_message="Experiment snapshot refresh failed",
    )


def _experiments_retention_days(runtime_settings: Any) -> Callable[[], int | None]:
    """Read ``experiments_retention_days`` for the retention job, as last loaded.

    None until the setting has loaded: the job then deletes nothing by age,
    rather than apply the default to rows a longer stored retention keeps.
    """

    def read() -> int | None:
        if runtime_settings is None:
            return None
        found, value = runtime_settings.get_cached(RETENTION_DAYS_KEY)
        if not found or value is None:
            return None
        try:
            days = int(value)
        except (TypeError, ValueError):
            return None
        return max(1, days)

    return read


async def _apply_cached_routewise_model_settings(
    resolver: RouteWiseSettingsResolver,
    registry: ModelRouterRegistry,
    transition_locks: dict[str, asyncio.Lock],
    *,
    live_routing_table: Any | None = None,
) -> None:
    """Apply effective settings to each active canonical RouteWise router."""
    seen_models: set[str] = set()
    first_error: Exception | None = None
    if live_routing_table is not None:
        if getattr(resolver, "_live_table", None) is None and hasattr(
            resolver, "attach_live_table"
        ):
            resolver.attach_live_table(live_routing_table)
        for bundle in live_routing_table.all_bundles().values():
            canonical_model_id = bundle.model_id
            if (
                canonical_model_id in seen_models
                or bundle.model_type == "embedding"
                or live_routing_table.is_model_retired(canonical_model_id)
                or not getattr(bundle.route, "published", True)
                or live_routing_table.is_router_retired(bundle.router)
            ):
                continue
            seen_models.add(canonical_model_id)
            router_obj = routewise_router_for(bundle.router)
            if router_obj is None:
                continue
            try:
                async with transition_locks.setdefault(canonical_model_id, asyncio.Lock()):
                    await apply_routewise_settings_to_router(
                        resolver,
                        registry,
                        canonical_model_id,
                        router_obj,
                    )
            except Exception as exc:
                if first_error is None:
                    first_error = exc
                logger.warning(
                    "Failed to apply per-model RouteWise settings model=%s",
                    canonical_model_id,
                    exc_info=True,
                )

    live_table_active = _is_live_routing_table_active(live_routing_table)
    if not live_table_active:
        model_ids = [*registry.configured_model_ids(), *registry.registered_models()]
        for model_id in model_ids:
            canonical_model_id = registry.canonical_model_id(model_id)
            if canonical_model_id in seen_models:
                continue
            if live_routing_table is not None and (
                live_routing_table.is_model_retired(canonical_model_id)
                or live_routing_table.model_generation(canonical_model_id) > 0
            ):
                continue
            seen_models.add(canonical_model_id)
            try:
                async with transition_locks.setdefault(canonical_model_id, asyncio.Lock()):
                    router_obj = routewise_router_for(
                        registry.get_cached_router(canonical_model_id)
                    )
                    if router_obj is None:
                        continue
                    await apply_routewise_settings_to_router(
                        resolver,
                        registry,
                        canonical_model_id,
                        router_obj,
                    )
            except Exception as exc:
                # One unhealthy router must not prevent other models from
                # converging. Re-raise after the batch so the caller still knows
                # that not every router has its settings.
                if first_error is None:
                    first_error = exc
                logger.warning(
                    "Failed to apply per-model RouteWise settings model=%s",
                    canonical_model_id,
                    exc_info=True,
                )
    if first_error is not None:
        raise first_error


async def _bootstrap_routewise_from_logs(
    log_store: Any,
    routewise_routers: list[RouteWiseRouter],
    model_ids_by_router: dict[int, set[str]],
    donor_overrides_by_router: dict[int, dict[str, str]] | None = None,
) -> None:
    """Best-effort warmup of RouteWise in-memory state from recent api_logs.

    ``donor_overrides_by_router`` maps donor model ids (and their aliases) to
    the router's own model so the envelope can cold-start from a sibling
    model's traffic (``envelope_bootstrap_donor_models``). Donor rows feed the
    envelope only; latency profiles stay keyed to the router's own endpoints.
    """
    if log_store is None:
        return
    now = dt.datetime.now(dt.UTC)
    for rw in routewise_routers:
        if not rw.config.db_bootstrap_enabled:
            continue
        model_ids = sorted(model_ids_by_router.get(id(rw), set()))
        max_rows = max(int(rw.config.db_bootstrap_max_rows), 0)
        if not model_ids or max_rows <= 0:
            continue
        latency_window_sec = max(float(rw.config.latency_window_sec), 1.0)
        latency_history_sec = max(
            float(rw.config.latency_history_prior_window_sec),
            latency_window_sec,
        )
        envelope_window_sec = max(
            float(rw.config.envelope_window_hours) * 3600.0,
            1.0,
        )
        try:
            latency_rows = await log_store.get_routewise_bootstrap_rows(
                model_ids=model_ids,
                since=now - dt.timedelta(seconds=latency_history_sec),
                limit=max_rows,
            )
            latency_counts = rw.bootstrap_from_log_rows(
                latency_rows,
                include_latency=True,
                include_envelope=False,
            )
            donor_overrides = (donor_overrides_by_router or {}).get(id(rw), {})
            # Bounded like the latency pass. An unbounded fetch reads every
            # api_logs row in the envelope window at each boot, and anything past
            # the estimator's own envelope_max_samples cap is dropped on arrival.
            # include_metadata=False keeps the widest column out of the result:
            # this pass replays token counts only.
            #
            # The bound never drops below envelope_min_samples, mirroring
            # CostEnvelopeEstimator._window_maxlen. The envelope stays
            # uncalibrated until it holds that many samples, and a quota-only
            # model that cannot reach it is refused by RouteWiseRouter.start():
            # the gateway would fail to boot, so it would never serve the very
            # traffic that fills the window. A cap here has to bound the replay,
            # not gate calibration. db_bootstrap_max_rows <= 0 still disables
            # the replay outright -- that path returns above.
            envelope_limit = max(max_rows, max(int(rw.config.envelope_min_samples), 1))
            envelope_rows = await log_store.get_routewise_bootstrap_rows(
                model_ids=sorted({*model_ids, *donor_overrides}),
                since=now - dt.timedelta(seconds=envelope_window_sec),
                limit=envelope_limit,
                include_metadata=False,
            )
            envelope_counts = rw.bootstrap_from_log_rows(
                envelope_rows,
                include_latency=False,
                include_envelope=True,
                envelope_model_overrides=donor_overrides,
            )
            logger.info(
                "RouteWise DB bootstrap replayed latency_rows=%d envelope_rows=%d: "
                "latency_events=%d failed_attempts=%d envelope_samples=%d model_ids=%s",
                latency_counts["rows"],
                envelope_counts["rows"],
                latency_counts["latency_events"],
                latency_counts["failed_attempts"],
                envelope_counts["envelope_samples"],
                model_ids,
            )
        except Exception:
            logger.warning(
                "RouteWise DB bootstrap failed for models %s",
                model_ids,
                exc_info=True,
            )


async def _bootstrap_routewise_from_probe_samples(
    operational_store: Any,
    routewise_routers: list[RouteWiseRouter],
    model_ids_by_router: dict[int, set[str]],
) -> None:
    """Best-effort warmup of RouteWise latency state from persisted probes."""
    if operational_store is None:
        return
    now = dt.datetime.now(dt.UTC)
    for rw in routewise_routers:
        if not rw.config.db_bootstrap_enabled:
            continue
        model_ids = sorted(model_ids_by_router.get(id(rw), set()))
        max_rows = max(int(rw.config.db_bootstrap_max_rows), 0)
        if not model_ids or max_rows <= 0:
            continue
        latency_window_sec = max(float(rw.config.latency_window_sec), 1.0)
        history_sec = max(
            float(rw.config.latency_history_prior_window_sec),
            latency_window_sec,
        )
        try:
            rows = []
            per_model_limit = max(max_rows // max(len(model_ids), 1), 1)
            for model_id in model_ids:
                rows.extend(
                    await operational_store.list_routewise_probe_samples(
                        model_id=model_id,
                        since=now - dt.timedelta(seconds=history_sec),
                        newest_first=True,
                        limit=per_model_limit,
                    )
                )
            rows.sort(key=lambda row: row.get("checked_at") or now)
            counts = rw.bootstrap_from_probe_rows(rows[-max_rows:])
            max_probe_id = max(
                (int(row["id"]) for row in rows if row.get("id") is not None),
                default=0,
            )
            rw.set_probe_sample_watermark(max_probe_id)
            logger.info(
                "RouteWise probe bootstrap replayed rows=%d latency_events=%d "
                "latency_prior_samples=%d model_ids=%s",
                counts["rows"],
                counts["latency_events"],
                counts["latency_prior_samples"],
                model_ids,
            )
        except Exception:
            logger.warning(
                "RouteWise probe bootstrap failed for models %s",
                model_ids,
                exc_info=True,
            )


async def _load_app_config() -> None:
    """Load the database-backed configuration before anything reads a setting.

    Use a short-lived connection because the pools need the erasure-fence
    secret at startup and the log store reads ``DB_STORE_FULL_CONTENT``.
    This uses the same retry policy as pool initialization. If the database
    stays unreachable, the gateway falls back to its environment settings.

    Raises:
        app_config.ConfigBootstrapError: The stored configuration cannot be
            made safe to start on.
    """
    if not database_enabled():
        app_config.use_environment(database_enabled=False)
        return

    settings = get_settings()
    max_retries = _CONFIG_LOAD_ATTEMPTS
    retry_delay = _CONFIG_LOAD_RETRY_DELAY
    for attempt in range(max_retries):
        try:
            conn = await connect_app_config(settings)
            try:
                # Before anything reads a table: a database the migrations
                # have not brought to this code's schema stops startup here.
                await require_schema(conn)
                await app_config.load(AppConfigStore(conn))
            finally:
                await conn.close()
            logger.info("Configuration loaded from the database")
            return
        except (app_config.ConfigBootstrapError, SchemaNotReady):
            raise
        except Exception as exc:
            if attempt < max_retries - 1:
                logger.warning(
                    f"Configuration load failed (attempt {attempt + 1}/{max_retries}): "
                    f"{_describe_exc(exc)}. Retrying in {retry_delay}s..."
                )
                await asyncio.sleep(retry_delay)
            else:
                logger.error(
                    f"Configuration load failed after {max_retries} attempts: "
                    f"{_describe_exc(exc)}. Continuing on environment values."
                )
    app_config.use_environment(database_enabled=True)


#: The share of the shutdown the live configuration groups may take.
_LIVE_CONFIG_STOP_SECONDS = 10.0

#: How long shutdown waits for the spend ledger's last cost-counter writes.
_COST_COUNTER_FLUSH_SECONDS = 10.0


def _start_live_config(pool: Any) -> None:
    """Publish every live group's boot baseline, register this process, and apply.

    The baseline is the configuration the process booted with, so a group
    whose contract is not active behaves exactly as before. With a database,
    this process registers in ``config_instances`` and the snapshot the boot
    read is applied at once; later snapshots come from ``app_config``'s
    refresh. A group that fails to apply never stops the gateway: alerting is
    degradable, and its failure is reported as the group's state.
    """
    live_config.COORDINATOR.install_baselines()
    if pool is None:
        return
    from serving.config import instances
    from serving.servers import restart
    from serving.shared_spend import mode as spend_mode

    reporter = instances.InstanceReporter(
        pool=pool,
        instance_id=restart.INSTANCE_ID,
        started_at=dt.datetime.now(dt.UTC),
        capabilities={
            **live_config.COORDINATOR.capabilities(),
            "groups": {**live_config.COORDINATOR.capabilities()["groups"], "routing.runtime": [1]},
            "details": instances.default_details(),
            spend_mode.CAPABILITY: spend_mode.capability(),
        },
    )
    live_config.COORDINATOR.start(reporter)
    snapshot = app_config.last_snapshot()
    if snapshot is not None:
        live_config.COORDINATOR.submit(snapshot)


def _init_db_pools() -> DatabasePools | None:
    """Build the PostgreSQL pool owner unless the database is disabled."""
    # Allow explicit opt-out via DB_ENABLED=false. The predicate lives in deps
    # because the 503 an operator sees when auth has no store depends on the
    # same answer, and two spellings of it would eventually disagree.
    if not database_enabled():
        logger.info("Database disabled via DB_ENABLED=false")
        return None

    try:
        # Get settings dynamically to support test environment overrides
        settings = get_settings()

        # Use centralized settings instead of get_db_config()
        db_config = {
            "host": settings.db_host,
            "port": settings.db_port,
            "database": settings.db_name,
            "user": settings.db_user,
            "password": settings.db_password,
        }
        logger.debug(
            f"Initializing PostgreSQL pools: "
            f"{db_config['user']}@{db_config['host']}:{db_config['port']}/{db_config['database']}"
        )
        logger.info(f"Database privacy: store_full_content={settings.db_store_full_content}")
        from serving.storage.erasure_fence import resolve_fence_secret

        return DatabasePools(
            db_config,
            fence_secret=resolve_fence_secret(settings.erasure_fence_secret),
        )
    except ErasureFenceUnavailable:
        # Missing or invalid fence-secret configuration is a privacy-boundary
        # failure. It must not be converted into missing pools, because an
        # auth-disabled process would otherwise continue without protected
        # persistence and an auth-enabled process would fail later in less
        # obvious ways.
        raise
    except Exception as exc:
        logger.warning(f"Failed to create database pools: {exc}")
        return None


async def _shared_db_key_providers(pool: Any) -> frozenset[str] | None:
    """Return the providers whose Keys-tab keys boot will inject, read ahead of the catalog.

    Without a database there are no Keys-tab keys. ``None`` when the read
    fails: the registry then keeps a route its cleared key setting left without
    a key, for :func:`dynamic_keys.apply_db_keys_at_boot` to fill, rather than
    drop a model on a transient error.
    """
    if pool is None:
        return frozenset()
    from serving.adapters.dynamic_keys import providers_with_shared_db_keys

    try:
        return await providers_with_shared_db_keys(PostgresOperationalStore(pool))
    except Exception:
        logger.warning(
            "Could not read which providers have Keys-tab keys before registering the "
            "model catalog; routes whose key setting was cleared are kept for the boot "
            "key injection",
            exc_info=True,
        )
        return None


async def _init_router_and_models(
    router: FixedRouter,
    *,
    shared_db_key_providers: frozenset[str] | None = None,
) -> tuple[dict, list[ModelRegistrationInfo]]:
    """Register the valid models of the Admin/database catalog without failing startup.

    Supports hybrid mode where a single model can have multiple adapters
    (e.g., local VLLM and remote API) for failover and load balancing.

    A stored catalog never stops startup: Admin, where it is corrected, runs
    in this process, so a catalog every worker refused to start on would lock
    the administrator out with it. A catalog whose top-level JSON or credential
    rules fail registers nothing; individual invalid model entries are logged
    and skipped so every remaining valid model and its router settings keep
    serving while an administrator fixes or removes the broken entry.

    *shared_db_key_providers* is :func:`_shared_db_key_providers`, passed to
    the registry so a route left with no key at all is not registered.

    Returns:
        Tuple of (embedding adapters dict, list of ModelRegistrationInfo).
    """
    embedding_adapters: dict = {}
    load_report = ModelLoadReport()
    try:
        # Empty configuration registers no models; Admin runtime models load below.
        stored_models = get_document("models")
        # Admin's check, for a catalog that did not pass through Admin: one
        # that holds an inline credential, say, is not served either. A cookie
        # typed inline before cookies counted as credentials still is; Admin
        # refuses to save one. Individual invalid model entries are isolated
        # per model by register_from_models_document below.
        check_document("models", stored_models, in_force=True)
        registered, model_infos = register_from_models_document(
            router,
            stored_models,
            embedding_adapters=embedding_adapters,
            continue_on_missing_env=True,
            skip_invalid_entries=True,
            report=load_report,
            shared_db_key_providers=shared_db_key_providers,
        )
    except Exception as exc:
        logger.error(
            "The model catalog (MODEL_CATALOG in Admin > Routing > Models) was not registered: "
            f"{str(exc) or repr(exc)}. No model from it is served until an administrator "
            "corrects it; the console asks one to configure the deployment meanwhile."
        )
        return {}, []
    record_skipped_models(load_report)
    if registered:
        logger.info(f"Registered {registered} routes from the database route catalog")
    elif not load_report.skipped_models:
        problem = app_config.validation_problem("MODEL_CATALOG") or catalog_entry_problem(
            "MODEL_CATALOG", app_config.config_value("MODEL_CATALOG")
        )
        logger.error(
            "The database route catalog has no models"
            + (f" (the stored one cannot be used: {problem})" if problem else "")
            + ", so no models are available: /v1/models will be empty and every "
            "request will report the model as not found."
        )
    if embedding_adapters:
        logger.info(
            f"Registered {len(embedding_adapters)} embedding adapter(s): "
            f"{list(embedding_adapters.keys())}"
        )
    return embedding_adapters, model_infos


def _load_auto_mode(
    router: FixedRouter,
    *,
    live_routing_table: Any | None = None,
    routing_reconciler: Any | None = None,
) -> AutoMode | None:
    """Load the ``auto:`` section of the models registry, or ``None`` to leave auto off.

    Called once the route table is complete -- the registry's models and the
    runtime models restored from the database -- so the section is checked
    against every model the gateway starts with. A problem with the section
    turns auto off and nothing else.
    """
    try:
        stored_models = get_document("models")
        if stored_models is None:
            return None
        table = (
            live_routing_table
            if live_routing_table is not None
            else getattr(routing_reconciler, "live_table", None)
        )
        if _is_live_routing_table_active(table):
            snapshot = (
                routing_reconciler.readonly_snapshot()
                if routing_reconciler is not None
                and callable(getattr(routing_reconciler, "readonly_snapshot", None))
                else table.readonly_snapshot()
            )
            return auto_mode_from_readonly_snapshot(stored_models, snapshot)
        return auto_mode_from_document(stored_models, router.routes)
    except Exception as exc:
        logger.warning(f"Auto mode is off: failed to load the auto section: {exc}")
        return None


def _build_model_router_registry(
    *,
    models_config: dict[str, Any],
    default_router_name: str,
    alias_to_model: dict[str, str],
    router_dependencies: Any,
    shared_router: Any,
) -> ModelRouterRegistry:
    """Build the per-model router registry with its composition hooks attached.

    Building and attaching live in one call on purpose. The hybrid factory is
    consulted only while a router is being built, and
    ``set_hybrid_router_factory`` refuses to attach once anything is cached -- so
    a caller that builds the registry first and attaches later leaves every model
    on the plain shared router without an error to show for it. Keeping the two
    steps inseparable makes that ordering impossible to get wrong, and gives the
    wiring a production-shaped entry point to test.
    """
    registry = ModelRouterRegistry(
        models_config=models_config,
        default_router_name=default_router_name,
        alias_to_model=alias_to_model,
        dependencies=router_dependencies,
        shared_fixed_router=shared_router,
    )
    _attach_hybrid_router_factory(registry, router_dependencies)
    return registry


def _attach_hybrid_router_factory(
    model_router_registry: ModelRouterRegistry,
    router_dependencies: Any,
) -> None:
    """Attach the hybrid composition hook, or leave the shared router in place.

    Failure to attach is not fatal: a deployment whose routes are all remote has
    no local/cloud split to express, and the shared ``FixedRouter`` already
    serves it correctly. The reason is logged so the absence is visible rather
    than silent.
    """
    try:
        from serving.servers.hybrid_composition import HybridFixedRouterFactory

        factory = HybridFixedRouterFactory(
            registry=model_router_registry,
            health_registry=router_dependencies.health_registry,
        )
        model_router_registry.set_hybrid_router_factory(factory)
    except Exception as exc:
        logger.warning(f"Hybrid router composition not enabled: {exc}")


def _apply_routing_manager(router: FixedRouter) -> RoutingManager | None:
    """Optionally load the routing manager and apply the database policy's weights.

    Returns:
        Optional[RoutingManager]: The active manager when configuration exists,
        otherwise None.
    """
    try:
        stored_routing = get_document("routing")
        if stored_routing:
            manager = RoutingManager(router)
            manager.load_config(app_config.routing_config_from_serving_data(stored_routing))
            updated = manager.apply()
            if updated:
                logger.info(
                    f"RoutingManager applied weights to {updated} routes "
                    "from the database route catalog"
                )
            else:
                logger.info("RoutingManager loaded the database route catalog; no routes updated")
            return manager

    except Exception as exc:
        logger.warning(f"RoutingManager failed to initialize: {exc}")
    return None


def _alert_history_db_config() -> dict[str, Any] | None:
    """The database alert history writes to: the gateway's own, or none."""
    if not database_enabled():
        return None
    settings = get_settings()
    return {
        "host": settings.db_host,
        "port": settings.db_port,
        "database": settings.db_name,
        "user": settings.db_user,
        "password": settings.db_password,
    }


def _alert_history_fence_secret() -> str | None:
    """The erasure-fence secret, or ``None``: history then keeps no subject digests."""
    from serving.storage.erasure_fence import resolve_fence_secret

    try:
        return resolve_fence_secret(get_settings().erasure_fence_secret)
    except ErasureFenceUnavailable:
        return None


async def _bind_accounting_policy(operational_store: Any) -> None:
    """Validate and bind the native unit before registering or starting monetary work."""
    from serving.accounting import bind_accounting_policy, load_accounting_policy
    from serving.config.distribution import (
        DistributionConfigError,
        get_active_distribution_config,
    )

    # The ledger's currency is the persisted policy; the site configuration
    # (SITE_CONFIGURATION, ``accounting.currency``, USD when absent) declares
    # the one this deployment expects. They must agree: a database migrated
    # to CNY never serves as USD, nor the reverse.
    accounting_policy = await load_accounting_policy(operational_store)
    try:
        distribution = get_active_distribution_config()
    except DistributionConfigError as exc:
        raise RuntimeError(
            "SITE_CONFIGURATION does not validate, so the accounting currency it declares "
            "cannot be checked against the database's; correct it with "
            "`python -m serving.config.manage set SITE_CONFIGURATION <json>` before starting"
        ) from exc
    expected_currency = distribution.accounting.currency if distribution is not None else "USD"
    if accounting_policy.currency != expected_currency:
        raise RuntimeError(
            f"The database's accounting currency is {accounting_policy.currency} but "
            f"SITE_CONFIGURATION declares {expected_currency}: set its "
            f'"accounting": {{"currency": "{accounting_policy.currency}"}} '
            "(`python -m serving.config.manage set SITE_CONFIGURATION <json>`), or run the "
            "offline currency migration first"
        )
    bind_accounting_policy(accounting_policy)


async def initialize() -> AppServices:
    """Initialize application services.

    Loads environment variables, sets up logging, constructs the router,
    registers models, optionally applies routing weights, and initializes
    database pools and stores.

    Returns:
        AppServices: A typed container with initialized services.
    """
    # Load environment first so logging picks up LOG_FORMAT/LOG_LEVEL.
    load_dotenv()
    setup_logging()
    load_backend_extensions()

    # The database-backed configuration comes before everything that reads a
    # setting, and it re-applies LOG_LEVEL/LOG_FORMAT from what it loaded.
    await _load_app_config()
    # A setting whose environment value is not valid was left at its default
    # rather than failing before the database could be read; with the stored
    # configuration in force, startup can tell whether a valid value replaces it.
    app_config.require_valid_environment()
    # Checked only now: the secrets may come from the database (or have just
    # been generated into it). Still before any store opens or task starts.
    try:
        get_settings().validate_auth_secrets(database_enabled=database_enabled())
    except ValueError as exc:
        if database_enabled() and not app_config.loaded_from_database():
            # "Set JWT_SECRET_KEY" would send the operator to the wrong place.
            raise ValueError(
                f"{exc} The database could not be reached, and these secrets are kept "
                "there: start the gateway once the database is available."
            ) from exc
        raise

    # Alert history goes in before anything that can raise an alert, so the
    # first breach of this process is recorded. On whenever there is a database,
    # unless ALERT_HISTORY_ENABLED turns it off; it never stops startup, and a
    # database that is down only delays its writes.
    alert_history_runtime.start_runtime(
        db_config=_alert_history_db_config(),
        fence_secret=_alert_history_fence_secret(),
    )

    from serving.routing_runtime.bundle import LiveRoutingTable
    from serving.routing_runtime.fence import RoutingSecurityGate
    from serving.routing_runtime.reconciler import RoutingReconciler

    # Freeze extension/runtime modules loaded since app.py's lifespan freeze
    # and apply serving GC thresholds *before* constructing replaceable
    # routers/services so Admin router replacements stay collectable.
    try:
        configure_serving_gc()
        return await _initialize_services(
            LiveRoutingTable=LiveRoutingTable,
            RoutingSecurityGate=RoutingSecurityGate,
            RoutingReconciler=RoutingReconciler,
        )
    except BaseException:
        restore_serving_gc()
        raise


async def _initialize_services(
    *,
    LiveRoutingTable: Any,
    RoutingSecurityGate: Any,
    RoutingReconciler: Any,
) -> AppServices:
    """Construct and start all runtime services after startup validation and GC tuning."""
    endpoint_health_registry = EndpointHealthRegistry(
        alert_sink=ServingHealthAlertSink(),
        task_tracker=detached_tasks.track,
    )

    security_gate = RoutingSecurityGate()
    live_routing_table = LiveRoutingTable(security_gate=security_gate)
    router_dependencies = RouterBuildDependencies(
        health_registry=endpoint_health_registry,
        dispatch_gate=security_gate,
        quota_fetcher_resolver=resolve_serving_quota_fetcher,
        task_tracker=detached_tasks.track,
        worker_count=configured_worker_count() or 1,
    )
    router = FixedRouter(
        health_registry=endpoint_health_registry,
        dispatch_gate=security_gate,
    )
    boot_staging_router = FixedRouter(
        health_registry=endpoint_health_registry,
        dispatch_gate=security_gate,
    )

    settings = get_settings()
    db_pools = _init_db_pools()
    pool = None
    if db_pools:
        max_retries = 3
        retry_delay = 2  # seconds
        for attempt in range(max_retries):
            try:
                await db_pools.initialize()
                pool = db_pools.pool
                # Checked again on the pool everything else uses: the
                # configuration load may have run without the database.
                await require_schema(pool)
                # The native accounting columns and triggers come from their own
                # revision; verify them read-only so a database that reached a
                # head this code does not know cannot start without a ledger.
                await require_accounting_schema(pool)
                # Bind the policy before any scheduler, router warm-up or instance
                # capability snapshot can observe the process default (USD).
                policy_reader = CachedOperationalStore(
                    PostgresOperationalStore(pool), InMemoryCache()
                )
                try:
                    await _bind_accounting_policy(policy_reader)
                except (ValueError, RuntimeError) as exc:
                    raise AccountingSchemaUnavailable(str(exc)) from exc
                # The spend accounting mode, once, for this process's life.
                from serving.shared_spend import mode as spend_mode

                await spend_mode.load(pool)
                logger.info(
                    "Spend accounting mode: %s",
                    spend_mode.current(),
                    extra={"event": "spend_accounting_mode", "mode": spend_mode.current()},
                )
                logger.info("Database pools initialized successfully")
                # Start broadcast email scheduler. Tear it down if rehydration
                # fails to avoid a half-initialized scheduler running in background.
                if pool:
                    try:
                        email_scheduler.start_scheduler(pool)
                        await email_scheduler.rehydrate_scheduled_broadcasts()
                        # Provider-stats hourly rollup
                        from serving.admin.geo_demand_rollup import (
                            backfill_missing as backfill_geo_demand,
                            register_rollup_job as register_geo_rollup_job,
                        )
                        from serving.admin.provider_stats_rollup import (
                            backfill_missing as backfill_provider_stats,
                            backfill_token_columns,
                            register_rollup_job,
                        )
                        from serving.servers.routers.admin.request_volume import (
                            backfill_missing as backfill_request_volume,
                            register_rollup_job as register_request_volume_job,
                        )
                        from serving.storage import (
                            daily_activity_rollup,
                            session_retention,
                            user_usage_rollup,
                        )
                        from serving.storage.responses_store import (
                            register_retention_job as register_responses_retention_job,
                        )

                        sched = email_scheduler.get_scheduler()
                        if sched is not None:
                            register_rollup_job(sched, pool)
                            register_geo_rollup_job(sched, pool)
                            register_request_volume_job(sched, pool)
                            user_usage_rollup.register_rollup_job(sched, pool)
                            daily_activity_rollup.register_rollup_job(sched, pool)
                            # Stored Responses past their retention, hourly.
                            register_responses_retention_job(sched, pool)
                            # The rows of ended console sessions, hourly.
                            session_retention.register_retention_job(sched, pool)
                            # The user tags' automatic rules (``unattended``),
                            # every ten minutes.
                            from serving.admin.user_tag_detector import (
                                register_detector_job,
                            )

                            register_detector_job(sched, pool)

                            # Administrators' new sign-in addresses and
                            # dangerous actions, reported hourly through the
                            # alert channel (paused while there is none).
                            from serving.admin.admin_activity_monitor import (
                                register_monitor_job,
                            )

                            register_monitor_job(sched, pool)

                            # The daily alert report, with the alerts held
                            # for it (concurrency limits, rejected
                            # credentials), from alert history.
                            from serving.admin.daily_alert_report import (
                                register_report_job,
                            )

                            register_report_job(sched, pool)

                            from serving.analytics.site_reports import schedule_reports

                            schedule_reports(sched, pool)

                            # The OpenInfra rollups, weekly archives and
                            # retention, every five minutes.
                            from serving.openinfra.maintenance import (
                                register_maintenance_job,
                            )

                            register_maintenance_job(sched, pool)

                            # Failed-request alerter: one job, paused while
                            # neither SLACK_WEBHOOK_URL nor
                            # WECOM_ALERTS_WEBHOOK_URL is set.
                            from serving.admin.failed_request_alerter import (
                                register_alerter_job,
                            )

                            register_alerter_job(pool)
                        else:
                            if alert_runtime.current().detector_enabled:
                                logger.warning(
                                    "Failed-request alerter not registered: "
                                    "APScheduler did not start"
                                )
                            alert_runtime.set_detector_state("unavailable")

                        # Roll up the hours of the last 30 days that
                        # provider_hourly_stats has not covered -- every hour on a
                        # new table, otherwise those that came due while no
                        # hourly job ran -- and fill the token totals that rows
                        # from before those columns lack. Both are cheap no-ops on
                        # a complete table. Run in the background so a slow 30-day
                        # aggregation on a large api_logs table cannot block
                        # server startup or trip readiness checks.
                        async def _run_provider_stats_backfill(p=pool):
                            try:
                                await backfill_provider_stats(p, days=30)
                            except Exception as bf_exc:
                                logger.warning(
                                    f"provider-stats backfill failed (non-fatal): {bf_exc}"
                                )
                            try:
                                await backfill_token_columns(p, days=30)
                            except Exception as bf_exc:
                                logger.warning(
                                    f"provider-stats token backfill failed (non-fatal): {bf_exc}"
                                )

                        _spawn_background_task(_run_provider_stats_backfill())

                        # Geo coverage backfills in its own task, independently
                        # of the provider-stats backfill above.
                        _spawn_nonfatal_backfill(
                            "geo-demand", lambda p=pool: backfill_geo_demand(p, days=90)
                        )

                        # Store the completed hours the admin Request volume
                        # cards read and the table lacks: a month of them on the
                        # first start with the table or after what an hour
                        # counts changes, otherwise those that ended while the
                        # server was down. Counting them here keeps that work
                        # out of an admin's page load.
                        _spawn_nonfatal_backfill(
                            "request-volume", lambda p=pool: backfill_request_volume(p)
                        )

                        # The days of the Analytics growth series (the last 95) the
                        # rollup lacks, the same way.
                        _spawn_nonfatal_backfill(
                            "daily-activity",
                            lambda p=pool: daily_activity_rollup.backfill_missing(p),
                        )

                        # Store the completed days the Users table's all-time
                        # request and token totals read and the table lacks: the
                        # whole history on the first start with the table,
                        # otherwise the days that ended while the server was
                        # down. Until then the totals count those days live.
                        _spawn_nonfatal_backfill(
                            "user-usage", lambda p=pool: user_usage_rollup.backfill_missing(p)
                        )

                        # Routing → Performance's percentile and TTFT-scatter views
                        # take seconds to minutes over a large api_logs and are
                        # served from their last stored result; build any
                        # missing admin indexes, then refresh both views, so
                        # the first admin to open the tab sees fresh numbers.
                        from serving.servers.routers.admin.metrics import (
                            warm_performance_caches,
                        )

                        _spawn_background_task(warm_performance_caches(pool))
                    except Exception as sched_exc:
                        logger.error(f"Email scheduler startup failed: {sched_exc}")
                        try:
                            email_scheduler.stop_scheduler()
                        except Exception as stop_exc:
                            logger.error(
                                f"Email scheduler teardown after startup failure also failed: "
                                f"{stop_exc}"
                            )
                break
            except (ErasureFenceUnavailable, SchemaNotReady, AccountingSchemaUnavailable):
                # A pinned secret mismatch is a privacy-boundary violation, and
                # a schema this code cannot run on needs the migrations: neither
                # is transient. Nor is a ledger without its native accounting
                # columns: serving would degrade to an unusable ledger.
                # Propagate instead of retrying and eventually starting without
                # a working database.
                await db_pools.cleanup()
                raise
            except Exception as exc:
                # A check after initialize() may fail with both pools open.
                await db_pools.cleanup()
                pool = None
                if attempt < max_retries - 1:
                    logger.warning(
                        f"Database initialization failed (attempt {attempt + 1}/{max_retries}): "
                        f"{_describe_exc(exc)}. Retrying in {retry_delay}s..."
                    )
                    await asyncio.sleep(retry_delay)
                else:
                    logger.error(
                        f"Database pools failed to initialize after {max_retries} attempts: "
                        f"{_describe_exc(exc)}. Service will start without a database."
                    )
                    db_pools = None

    if db_pools is None:
        await _bind_accounting_policy(None)

    # Administrator writes and the refresh loop use the general pool.
    if pool is not None:
        app_config.attach(AppConfigStore(pool))
    _start_live_config(pool)

    # Models into temporary boot staging router so services.router stays free of
    # legacy mirror entries while LiveRoutingTable owns published state. Which
    # providers hold Keys-tab keys is read first: a catalog route whose key
    # setting an administrator cleared serves on them, and one that would get
    # none is not registered at all.
    boot_embedding_adapters, model_infos = await _init_router_and_models(
        boot_staging_router,
        shared_db_key_providers=await _shared_db_key_providers(pool),
    )

    # Routing manager (optional)
    routing_manager = _apply_routing_manager(boot_staging_router)

    # Per-model router registry — config-driven from the model catalog.
    # Each model's `router:` field selects a strategy from the registry in
    # routing.strategies; `router_params:` is validated by the strategy's
    # Pydantic model.  Models that omit `router:` fall back to
    # the routing policy's `default_router`.
    settings = get_settings()
    models_config: dict[str, dict[str, Any]] = {}
    # alias -> canonical model_id.  Without this, ModelRouterRegistry cannot
    # collapse an aliased request onto the canonical model's router, so a
    # request addressed by alias to a stateful router (RouteWise) would build a
    # *separate*, un-bootstrapped router instance instead of sharing the
    # canonical one (split session/latency state, no donor overrides or log
    # warmup).  It also lets admin router-strategy overrides addressed by
    # canonical id invalidate the alias's cached router.
    alias_to_model: dict[str, str] = {}
    for info in model_infos:
        entry: dict[str, Any] = {}
        if info.router is not None:
            entry["router"] = info.router
        if info.router_params is not None:
            entry["router_params"] = info.router_params
        # Aliases share the canonical model's config.
        models_config[info.model_id] = entry
        for alias in info.aliases:
            models_config[alias] = entry
            alias_to_model[alias] = info.model_id

    # Read on its own, not from RoutingManager: weights that fail to apply
    # there must not change the default router.
    default_router_name = "fixed"
    try:
        stored_routing = get_document("routing")
        if stored_routing is not None:
            default_router_name = app_config.routing_config_from_serving_data(
                stored_routing
            ).default_router

    except Exception as exc:
        logger.warning(
            f"Failed to read default_router from the routing catalog: {exc}; using 'fixed'."
        )

    # ENABLE_ROUTEWISE legacy: opts every model into routewise as the default.
    if settings.enable_routewise and default_router_name == "fixed":
        default_router_name = "routewise"

    model_router_registry = _build_model_router_registry(
        models_config=models_config,
        default_router_name=default_router_name,
        alias_to_model=alias_to_model,
        router_dependencies=router_dependencies,
        shared_router=boot_staging_router,
    )
    model_router_transition_locks: dict[str, asyncio.Lock] = {}

    # Eagerly construct routers for every known model so config errors
    # (bad strategy name, bad router_params, missing required routes after env
    # expansion) surface at boot, not on the first request. Isolate per-model
    # configuration errors so one broken model cannot take down the gateway or
    # fall back to FixedRouter: unregister that model and record it as skipped.
    from pydantic import ValidationError

    valid_model_infos: list[ModelRegistrationInfo] = []
    for info in model_infos:
        try:
            model_router_registry.get_router(info.model_id)
            for alias in info.aliases:
                model_router_registry.get_router(alias)
        except (ValueError, NimbusRoutingError) as exc:
            reason = (
                describe_validation_error(exc)
                if isinstance(exc, ValidationError)
                else app_config._validator_problem(exc)
            )
            logger.error(
                "Skipping model %r because its router could not be initialized: %s",
                info.model_id,
                reason,
            )
            # Embeddings dispatch outside the chat route table. Remove both
            # the adapter and its gate, respecting aliases owned by a sibling.
            for name in (info.model_id, *info.aliases):
                if (
                    chat := boot_staging_router.routes.get(name)
                ) and chat.canonical_model_id == info.model_id:
                    boot_staging_router.routes.pop(name)
                if (
                    gate := boot_staging_router.embedding_routes.get(name)
                ) and gate.canonical_model_id == info.model_id:
                    boot_staging_router.embedding_routes.pop(name)
                    boot_embedding_adapters.pop(name, None)
            models_config.pop(info.model_id, None)
            for alias in info.aliases:
                if alias_to_model.get(alias) == info.model_id:
                    models_config.pop(alias, None)
                    alias_to_model.pop(alias, None)
            unregister = getattr(model_router_registry, "unregister_model", None)
            if callable(unregister):
                unregister(info.model_id)
            record_skipped_model(info.model_id, info.aliases)
            app_config.record_router_failure(
                info.model_id, nimbus=isinstance(exc, NimbusRoutingError)
            )
            continue
        except Exception as exc:
            logger.error(
                f"ModelRouterRegistry initialization failed for model '{info.model_id}': {exc}"
            )
            raise
        valid_model_infos.append(info)
    model_infos = valid_model_infos
    rw_models = [
        i.model_id
        for i in model_infos
        if routewise_router_for(model_router_registry.get_router(i.model_id)) is not None
    ]
    if rw_models:
        logger.info(f"RouteWise initialized for {len(rw_models)} model(s): {rw_models}")

    managed_routers = list(model_router_registry.managed_routers())
    (
        routewise_routers,
        routewise_model_ids_by_router,
        routewise_donor_overrides_by_router,
    ) = _collect_routewise_routers(model_router_registry, model_infos, managed_routers)

    # Build store abstractions
    operational_store = None
    log_store = None
    responses_store = None
    experiment_store = None
    batch_store = None
    batch_model_limits = None

    if db_pools is not None and pool is not None:
        # Use the very same secret whose fingerprint was verified at startup.
        fence_secret = db_pools.fence_secret

        # Keep authentication and budget checks off the general pool, where
        # slow background work could otherwise delay incoming requests.
        pg_operational = PostgresOperationalStore(
            pool,
            request_pool=db_pools.request_pool,
            fence_secret=fence_secret,
        )
        await pg_operational.initialize()
        operational_store = CachedOperationalStore(pg_operational, InMemoryCache())
        from serving.shared_spend import ledger as shared_ledger, mode as spend_mode

        if spend_mode.is_shared():
            # Fail closed at startup: every admission and cost reaches one
            # ledger through this store, or the process does not start.
            shared_ledger.ledger_for(operational_store)
        log_store = PostgresLogStore(
            pool,
            store_full_prompts=settings.db_store_full_content,
            fence_secret=fence_secret,
        )
        logger.info("Operational store initialized (Postgres + in-memory cache)")
        logger.info("Log store initialized (Postgres)")

        from serving.storage.postgres_operational import reconcile_key_quota_copies
        from serving.storage.project_backfill import backfill_projects

        async def _run_project_backfill() -> None:
            try:
                async with pool.acquire() as conn:
                    accounts = await backfill_projects(conn)
                    key_quotas = await reconcile_key_quota_copies(conn)
                logger.info(
                    "project_backfill_complete",
                    extra={
                        "event": "project_backfill_complete",
                        "accounts": accounts,
                        "key_quotas_reconciled": key_quotas,
                    },
                )
            except Exception:
                logger.warning("Project backfill failed", exc_info=True)

        _spawn_background_task(_run_project_backfill())
        # The Responses store is always constructed so reads, deletes and the
        # hard-delete purge work on any pre-existing rows. *Writing* new
        # responses is gated on the same privacy switch as prompt/response
        # logging: in privacy mode (the default) ``persist_enabled`` is False, so
        # ``save`` no-ops and stateful /v1/responses degrades gracefully while
        # existing data stays purgeable.
        # Its saves check the erasure fence, as the log store's writes do: a
        # stream that outlives its account's hard delete stores nothing.
        responses_store = ResponseStore(
            pool,
            persist_enabled=settings.db_store_full_content,
            fence_secret=fence_secret,
        )
        logger.info(
            "Responses store initialized (Postgres; persist_enabled=%s)",
            settings.db_store_full_content,
        )
        # Experiment results, built whenever there is a database so the Admin
        # API can read and delete them, and the hard-delete purge and retention
        # reach them, whatever runs. Text follows the same privacy switch as the
        # request log; its writes check the erasure fence.
        experiment_store = ExperimentStore(
            pool,
            persist_text=settings.db_store_full_content,
            fence_secret=fence_secret,
        )
        # The batch store is built whenever there is a database, whatever
        # BATCH_ENABLED says, so the surface can be turned on at runtime and the
        # hard-delete purge reaches stored batches. The per-model caps an
        # administrator sets are read through a short-lived cache in front of it.
        batch_store = BatchStore(pool)
        batch_model_limits = BatchModelLimits(batch_store)
        logger.info("Batch store initialized (Postgres)")
    for rw in routewise_routers:
        rw.attach_operational_store(operational_store)

    # Wire the operational store into the global Slack-alert snooze and the
    # per-type mutes so admins can silence alerting from the dashboard. Safe
    # with a None store (no-op).
    from serving.observability.alert_mutes import init_alert_mutes
    from serving.observability.alert_snooze import init_alert_snooze

    init_alert_snooze(operational_store)
    init_alert_mutes(operational_store)

    # Ensure a shared HTTP client is created lazily; no-op here.
    _ = AsyncHTTPClient.shared()

    # Both state alerts — the breaker's ``circuit_open`` and the health route's
    # ``db_disconnect`` — page ``alert_slack`` directly, gated on the
    # webhook/relay env vars and not on ALERTS_ENABLED. Their policy therefore
    # has to be applied outside the alert-engine block below, or every knob in
    # ``state_changes`` would be ignored by exactly the deployments still being
    # paged. Best-effort: a deployment with no alert rules keeps the defaults
    # (page once per outage, 300s apart).
    from serving.observability.alert_config import (
        AlertConfig as _AlertConfig,
        alert_config_from_data,
    )

    _rules_in_force = _AlertConfig()
    try:
        from serving.observability.state_alert_policy import apply_state_change_policy

        _rules_in_force = alert_config_from_data(get_document("alerts"))
        apply_state_change_policy(_rules_in_force.state_changes)
    except Exception:
        logger.debug("state-change alert policy unavailable; keeping defaults", exc_info=True)
    # Which alerts the daily report takes over from paging. Applied with the
    # defaults when the rules are unreadable, like the state-change policy; the
    # report itself is registered with the scheduler jobs, and nothing is held
    # unless alert history is captured.
    from serving.observability.report_only import apply_report_only_policy

    apply_report_only_policy(
        enabled=_rules_in_force.daily_report.enabled,
        categories=_rules_in_force.daily_report.report_only,
    )
    # Alert history stamps every record with the hash of the rules in force
    # (thresholds and switches only; the file holds no credentials).
    _history_runtime = alert_history_runtime.get_runtime()
    if _history_runtime is not None:
        with contextlib.suppress(Exception):
            _history_runtime.set_rules(_rules_in_force.model_dump(mode="json"))

    # In-process alerting framework. Defaults to disabled. Operators flip the
    # ALERTS_ENABLED env var (or set SLACK_ALERTS_WEBHOOK_URL) to turn it on.
    alert_engine = None
    if settings.alerts_enabled:
        alert_handler = None
        try:
            from serving.observability.alert_rules import AlertEngine
            from serving.observability.log_handler import (
                AlertingLogHandler,
                install_alert_log_handler,
                uninstall_alert_log_handler,
            )

            alert_handler = AlertingLogHandler(maxsize=10_000)
            install_alert_log_handler(alert_handler)

            alert_cfg = alert_config_from_data(get_document("alerts"))
            alert_engine = AlertEngine(
                handler=alert_handler,
                config=alert_cfg,
                scheduler=email_scheduler.get_scheduler(),
                op_store=operational_store,
                log_store=log_store,
            )
            await alert_engine.start()
            logger.info("alert engine started")
        except Exception:
            logger.exception("Alert engine startup failed")
            alert_engine = None
            if alert_handler is not None:
                # Nothing will drain it.
                uninstall_alert_log_handler(alert_handler)
    else:
        logger.info("alerts disabled (ALERTS_ENABLED=false)")

    # Seed dynamic provider keys from the operational store into the
    # adapter key pools registered during model loading. Best-effort —
    # a failure here should not prevent the server from starting.
    route_state_resolver: RouteStateResolver | None = None
    # Set when boot could not read route states yet, so RoutingSynchronizer
    # reconciles removed config routes once the states can be read.
    late_route_removals: Callable[[], Awaitable[None]] | None = None
    if operational_store is not None:
        try:
            from serving.adapters.provider_registry import apply_provider_definitions_at_boot
            from serving.routing_runtime.provider_specs import (
                config_managed_provider_names,
                config_route_provider_labels,
                configured_provider_specs,
                warn_of_custom_providers_under_reserved_names,
            )

            config_specs = configured_provider_specs()
            await apply_provider_definitions_at_boot(
                operational_store,
                reserved_providers=config_managed_provider_names(config_specs),
                config_label_providers=config_route_provider_labels(config_specs),
                remove_missing=True,
            )
            warn_of_custom_providers_under_reserved_names()
        except Exception as exc:
            logger.warning(f"Failed to apply DB-backed provider definitions at boot: {exc}")
        try:
            from serving.adapters.dynamic_keys import apply_db_keys_at_boot

            await apply_db_keys_at_boot(operational_store)
        except Exception as exc:
            logger.warning(f"Failed to apply DB-backed provider keys at boot: {exc}")
        try:
            # Loaded before any route is restored, so a disabled or removed
            # route is never selectable, not even while boot is still running.
            route_state_resolver = await _attach_route_states(router, operational_store)
            boot_staging_router.route_state_resolver = route_state_resolver
        except Exception as exc:
            logger.warning(f"Failed to attach route state resolver at boot: {exc}")

    # Runtime settings (DB-backed feature flags with an in-memory cache)
    runtime_settings = None
    if operational_store:
        try:
            from serving.config.runtime_settings import (
                import_environment_values,
                init_runtime_settings,
            )

            if pool is not None:
                try:
                    await import_environment_values(pool)
                except Exception:
                    logger.warning("Runtime settings environment import failed", exc_info=True)
            runtime_settings = init_runtime_settings(operational_store)
            logger.info("Runtime settings initialized")

            try:
                await runtime_settings.refresh()
            except Exception:
                logger.warning("Runtime settings cache warmup failed", exc_info=True)
        except Exception as exc:
            logger.warning(f"Runtime settings initialization failed: {exc}")

    # First-run setup; a database-free deployment (no store) has none.
    try:
        await init_setup_state(operational_store)
    except Exception:
        logger.exception("First-run setup state could not be initialized")

    # The required-settings rules read runtime settings, now loaded.
    app_config.refresh_health()

    model_visibility_resolver = None
    model_concurrency_resolver = None
    routewise_settings_resolver = None
    weight_override_resolver = None
    disabled_provider_resolver = None
    offload_route_resolver = None
    batch_route_resolver: BatchRouteResolver | None = None
    lab_machine_resolver: LabMachineResolver | None = None
    experiment_resolver: ExperimentResolver | None = None
    experiment_refresh_task = None
    lab_machine_refresh_task = None
    batch_route_refresh_task = None
    if operational_store is not None and ROUTEWISE_AVAILABLE:
        try:
            routewise_settings_resolver = RouteWiseSettingsResolver(
                operational_store,
                runtime_settings,
                model_router_registry,
            )
            await routewise_settings_resolver.load_all()
            logger.info("Per-model RouteWise settings resolver initialized")
        except Exception as exc:
            logger.warning(f"Per-model RouteWise settings initialization failed: {exc}")
    if operational_store is not None:
        try:
            model_visibility_resolver = ModelVisibilityResolver(operational_store)
            logger.info("Model visibility resolver initialized")
        except Exception as exc:
            logger.warning(f"Model visibility resolver initialization failed: {exc}")
        try:
            model_concurrency_resolver = ModelConcurrencyResolver(operational_store)
            logger.info("Model concurrency resolver initialized")
        except Exception as exc:
            logger.warning(f"Model concurrency resolver initialization failed: {exc}")
        try:
            weight_override_resolver = WeightOverrideResolver(operational_store)
            router.weight_override_resolver = weight_override_resolver
            boot_staging_router.weight_override_resolver = weight_override_resolver
            try:
                await weight_override_resolver.load_all()
            except Exception:
                logger.warning(
                    "Weight override snapshot load failed; RoutingSynchronizer will retry",
                    exc_info=True,
                )
            # RouteWise routers were constructed before the operational store
            # and must ingest persisted effective weights once the resolver is
            # attached to the shared FixedRouter. Cross-worker convergence now
            # runs through the unified RoutingSynchronizer loop.
            try:
                model_router_registry.refresh_route_tables()
            except Exception:
                logger.warning(
                    "Initial RouteWise weight snapshot rebuild failed; RoutingSynchronizer will retry",
                    exc_info=True,
                )
            logger.info("Route weight override resolver initialized")
        except Exception as exc:
            logger.warning(f"Route weight override resolver initialization failed: {exc}")
        try:
            disabled_provider_resolver = DisabledProviderResolver(operational_store)
            router.disabled_provider_resolver = disabled_provider_resolver
            boot_staging_router.disabled_provider_resolver = disabled_provider_resolver
            try:
                await disabled_provider_resolver.load_all()
            except Exception:
                logger.warning(
                    "Disabled provider snapshot load failed; RoutingSynchronizer will retry",
                    exc_info=True,
                )
            security_gate.commit_disabled_providers(disabled_provider_resolver._disabled)
            try:
                model_router_registry.refresh_route_tables()
            except Exception:
                logger.warning(
                    "Initial RouteWise disabled-provider rebuild failed; RoutingSynchronizer will retry",
                    exc_info=True,
                )
            logger.info("Disabled provider resolver initialized")
        except Exception as exc:
            logger.warning(f"Disabled provider resolver initialization failed: {exc}")
        # Attached even when the first load fails: an empty snapshot routes
        # exactly as a gateway without offload routes does, and
        # RoutingSynchronizer picks stored policies up on its next pass.
        offload_route_resolver = OffloadRouteResolver(operational_store)
        try:
            await offload_route_resolver.load_all()
        except Exception:
            logger.warning(
                "Offload route snapshot load failed; retrying in the background",
                exc_info=True,
            )
        # Routing applies a policy only where the admin list reports it can: a
        # model routed by RouteWise or by the hybrid composition ignores one
        # stored before it was.
        router.offload_policy_resolver = AppliedOffloadPolicies(
            offload_route_resolver, model_router_registry, boot_staging_router
        )
        boot_staging_router.offload_policy_resolver = router.offload_policy_resolver
        logger.info("Offload route resolver initialized")

        # Experiments (serving/config/experiments.py). Attached even when the
        # first load fails: the resolver offers no experiment until a load succeeds,
        # and the refresh loop keeps trying.
        experiment_resolver = ExperimentResolver(operational_store)
        try:
            await experiment_resolver.load_all()
        except Exception:
            logger.warning(
                "Experiment snapshot load failed; retrying in the background",
                exc_info=True,
            )
        experiment_refresh_task = _spawn_background_task(
            _refresh_experiment_snapshots(experiment_resolver)
        )
        # Their results past the retention, and those of deleted experiments, hourly.
        experiment_scheduler = email_scheduler.get_scheduler()
        if experiment_store is not None and pool is not None and experiment_scheduler is not None:
            register_experiment_retention_job(
                experiment_scheduler,
                pool,
                retention_days=_experiments_retention_days(runtime_settings),
                live_experiment_ids=experiment_resolver.stored_experiment_ids,
            )
        logger.info("Experiment resolver initialized")

        # Which routes batch work may use (serving/config/batch_routes.py), and
        # the switches lab routes need (serving/config/lab_machines.py).
        lab_machine_resolver = await _load_lab_machines(operational_store)
        lab_machine_refresh_task = _spawn_background_task(
            _refresh_lab_machine_snapshots(lab_machine_resolver)
        )
        batch_route_resolver = await _attach_batch_routes(
            router, operational_store, lab_machine_resolver
        )
        boot_staging_router.batch_route_resolver = batch_route_resolver
        batch_route_refresh_task = _spawn_background_task(
            _refresh_batch_route_snapshots(batch_route_resolver)
        )

    # Final weight divergence is reported after cold-start RoutingReconciler finishes below.

    # Per-user concurrency limiter — reads live caps from RuntimeSettings so
    # operators can tune them at runtime. Falls back to registry defaults
    # when runtime_settings is unavailable (e.g., DB not configured).
    from serving.servers.concurrency import _FALLBACK_LIMITS, static_limits_provider

    if runtime_settings is not None:
        rt = runtime_settings  # capture for closure

        async def _read_concurrency_limits() -> dict[str, int]:
            return {
                "free": await rt.get_int("user_concurrency_free"),
                "pro": await rt.get_int("user_concurrency_pro"),
                "internal": await rt.get_int("user_concurrency_internal"),
                "admin": await rt.get_int("user_concurrency_admin"),
            }

        user_concurrency_limiter = UserConcurrencyLimiter(_read_concurrency_limits)
        logger.info("User concurrency limiter initialized (runtime-tunable)")
    else:
        user_concurrency_limiter = UserConcurrencyLimiter(static_limits_provider(_FALLBACK_LIMITS))
        logger.warning(
            "User concurrency limiter initialized with static defaults "
            "(runtime_settings unavailable)"
        )

    # CompletionsLogger — encapsulates DB-log scheduling and RouteWise
    # observation forwarding for /v1/chat/completions. Always constructed
    # (it tolerates ``log_store=None``); the handler depends on a live
    # instance via ``deps.get_completions_logger``.
    from serving.servers.routers.completions_logging import CompletionsLogger

    completions_logger = CompletionsLogger(log_store=log_store)

    # PricingLookup + CostTracker — look up a chat request's price and charge
    # it. Both tolerate ``op_store=None``, so this is always safe to construct
    # even when the operational store is offline.
    from serving.servers.routers.completions_cost import CostTracker, PricingLookup

    pricing_lookup = PricingLookup(router=router, live_table=live_routing_table)
    cost_tracker = CostTracker(op_store=operational_store, pricing=pricing_lookup)
    if routewise_settings_resolver is not None and hasattr(
        routewise_settings_resolver, "attach_live_table"
    ):
        routewise_settings_resolver.attach_live_table(live_routing_table)

    services = AppServices(
        router=router,
        embedding_adapters={},
        db_pools=db_pools,
        operational_store=operational_store,
        log_store=log_store,
        routing_manager=routing_manager,
        model_router_registry=model_router_registry,
        managed_routers=managed_routers,
        model_router_transition_locks=model_router_transition_locks,
        model_visibility_resolver=model_visibility_resolver,
        model_concurrency_resolver=model_concurrency_resolver,
        routewise_settings_resolver=routewise_settings_resolver,
        weight_override_resolver=weight_override_resolver,
        disabled_provider_resolver=disabled_provider_resolver,
        route_state_resolver=route_state_resolver,
        offload_route_resolver=offload_route_resolver,
        experiment_resolver=experiment_resolver,
        experiment_store=experiment_store,
        batch_route_resolver=batch_route_resolver,
        lab_machine_resolver=lab_machine_resolver,
        user_concurrency_limiter=user_concurrency_limiter,
        alert_engine=alert_engine,
        runtime_settings=runtime_settings,
        completions_logger=completions_logger,
        pricing_lookup=pricing_lookup,
        pricing_sync=None,
        cost_tracker=cost_tracker,
        responses_store=responses_store,
        auto_mode=None,
        batch_store=batch_store,
        batch_model_limits=batch_model_limits,
        batch_file_store=BatchFileStore(batch_store.pool) if batch_store is not None else None,
        batch_webhook_store=(
            BatchWebhookStore(batch_store.pool) if batch_store is not None else None
        ),
        experiment_refresh_task=experiment_refresh_task,
        lab_machine_refresh_task=lab_machine_refresh_task,
        batch_route_refresh_task=batch_route_refresh_task,
        live_routing_table=live_routing_table,
    )
    from serving.routing_runtime.seeding import capture_catalog_inputs

    catalog_inputs = capture_catalog_inputs(
        boot_staging_router,
        embedding_adapters=boot_embedding_adapters,
        model_router_registry=model_router_registry,
        model_infos=model_infos,
    )
    services.routing_reconciler = RoutingReconciler(
        services,
        live_table=live_routing_table,
        catalog_inputs=catalog_inputs,
        seed=True,
    )
    if operational_store is not None:
        if route_state_resolver is not None and not route_state_resolver.ready:
            late_route_removals = functools.partial(_apply_route_removals_after_boot, services)
        try:
            await services.routing_reconciler.reconcile_all(
                op_store=operational_store,
                start_managed=False,
                is_cold_start=True,
            )
        except _RouteWiseRouterTypeError:
            raise
        except Exception as exc:
            logger.warning(f"Failed to reconcile DB-backed routing bundles at boot: {exc}")

    # Collect and warm the final RouteWise graph after cold-start reconciliation
    # and BEFORE managed_routers.start() so envelope calibration [L, U] and
    # runtime settings overrides are in place before startup checks run.
    (
        routewise_routers,
        routewise_model_ids_by_router,
        routewise_donor_overrides_by_router,
    ) = _collect_routewise_from_published(
        live_routing_table,
        model_router_registry,
        model_infos,
        managed_routers,
    )
    for rw in routewise_routers:
        rw.attach_operational_store(operational_store)
    await _bootstrap_routewise_from_logs(
        log_store,
        routewise_routers,
        routewise_model_ids_by_router,
        routewise_donor_overrides_by_router,
    )
    await _bootstrap_routewise_from_probe_samples(
        operational_store,
        routewise_routers,
        routewise_model_ids_by_router,
    )
    if routewise_settings_resolver is not None:
        try:
            await _apply_cached_routewise_model_settings(
                routewise_settings_resolver,
                model_router_registry,
                model_router_transition_locks,
                live_routing_table=live_routing_table,
            )
        except Exception as exc:
            logger.warning(f"Per-model RouteWise settings application failed: {exc}")

    _report_route_weight_divergence(router, live_routing_table=live_routing_table)
    services.auto_mode = _load_auto_mode(
        router,
        live_routing_table=live_routing_table,
        routing_reconciler=services.routing_reconciler,
    )

    from serving.pricing import bind_pricing_snapshot_provider
    from serving.pricing_sources.sync import PricingSyncService, configured_source_models

    pricing_sync = None
    boot_snapshot = (
        services.routing_reconciler.readonly_snapshot()
        if _is_live_routing_table_active(live_routing_table)
        else None
    )
    source_models = (
        configured_source_models(router, {}, routing_snapshot=boot_snapshot)
        if boot_snapshot is not None
        else configured_source_models(boot_staging_router, boot_embedding_adapters)
    )
    bind_pricing_snapshot_provider(None)
    if source_models:
        from serving.accounting import get_accounting_policy

        pricing_sync = PricingSyncService(
            operational_store, source_models, currency=get_accounting_policy().currency
        )
        await pricing_sync.initialize()
        bind_pricing_snapshot_provider(pricing_sync.snapshot)
    services.pricing_sync = pricing_sync

    # Start managed router lifecycle hooks only after the rest of bootstrap has
    # succeeded, so a later startup failure cannot leave background tasks
    # running without a matching shutdown. Collect active published managed
    # routers alongside any unbundled startup routers, skipping any retired
    # instances replaced during cold-start reconciliation.
    startup_managed: list[ManagedRouter] = []
    seen_managed_ids: set[int] = set()
    for bundle in live_routing_table.all_bundles().values():
        if (
            bundle.model_type == "embedding"
            or live_routing_table.is_model_retired(bundle.model_id)
            or not getattr(bundle.route, "published", True)
        ):
            continue
        bundle_router = bundle.router
        if (
            isinstance(bundle_router, ManagedRouter)
            and id(bundle_router) not in seen_managed_ids
            and not live_routing_table.is_router_retired(bundle_router)
        ):
            seen_managed_ids.add(id(bundle_router))
            startup_managed.append(bundle_router)
    if not _is_live_routing_table_active(live_routing_table):
        for extra_router in managed_routers:
            if id(
                extra_router
            ) not in seen_managed_ids and not live_routing_table.is_router_retired(extra_router):
                seen_managed_ids.add(id(extra_router))
                startup_managed.append(extra_router)
    services.managed_routers = startup_managed

    for managed_router in list(startup_managed):
        try:
            await managed_router.start()
        except EnvelopeNotCalibratedError:
            try:
                override = model_router_registry.runtime_override_for_router(managed_router)
            except Exception:
                override = None
                logger.debug(
                    "Failed to resolve runtime override for uncalibrated router",
                    exc_info=True,
                )
            if override is None:
                from routing.model_router_registry import RouterRuntimeOverride

                for published_bundle in live_routing_table.all_bundles().values():
                    if published_bundle.router is managed_router:
                        configured_strategy = model_router_registry.get_configured_router_name(
                            published_bundle.model_id
                        )
                        if published_bundle.strategy != configured_strategy:
                            override = RouterRuntimeOverride(
                                canonical_model_id=published_bundle.model_id,
                                strategy=published_bundle.strategy,
                                configured_strategy=configured_strategy,
                            )
                            break
            if override is not None:
                logger.error(
                    "Runtime RouteWise override failed envelope calibration for "
                    "model=%s; refusing unsafe fallback to strategy=%s",
                    override.canonical_model_id,
                    override.configured_strategy,
                )
            # Quota-only RouteWise pools require workload-derived [L, U]. A
            # FixedRouter fallback would bypass their resource accounting, so
            # both configured and runtime strategies fail closed.
            raise
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(f"Managed router start() failed: {exc}")

    # Every worker re-reads the stored configuration and the runtime settings,
    # so a write made through one of them reaches the others. RouteWise runtime
    # settings now converge through the unified RoutingSynchronizer loop via
    # migration 0046_routewise_revisions.
    app_config.start_refresh()
    if live_config.COORDINATOR.reporter is not None:
        live_config.COORDINATOR.reporter.set_lifecycle("running")
    if pricing_sync is not None:
        pricing_sync.start()
    if runtime_settings is not None:
        runtime_settings.start_refresh()

    if operational_store is not None and pool is not None:
        from serving.config.routing_sync import RoutingSynchronizer
        from serving.servers.routers.admin.provider_routes import (
            retire_models_removed_from_catalog,
        )

        services.routing_sync = RoutingSynchronizer(
            services,
            pool,
            late_route_removals=late_route_removals,
            retire_catalog_models=retire_models_removed_from_catalog,
            report_weight_divergence=functools.partial(
                _report_route_weight_divergence,
                live_routing_table=live_routing_table,
            ),
        )
        await services.routing_sync.start()
    await _start_experiments(services)
    if operational_store is not None:
        await reconcile_manager(operational_store)
        services.nimbus_refresh_task = _spawn_background_task(
            _run_periodic_refresh(
                functools.partial(reconcile_manager, operational_store),
                interval_seconds=10,
                failure_message="Nimbus manager refresh failed",
            )
        )
    return services


async def _start_experiments(services: AppServices) -> None:
    """Start the experiments' copies of this process's requests (serving/experiments/).

    Last, once routing is complete: a shadow replays its request through the
    same execution as the user's, over the live route table. Without the
    results store and the experiments there is nothing to copy for. A runner
    that fails to start is logged and left out; it never holds the gateway up.
    """
    resolver = services.experiment_resolver
    store = services.experiment_store
    if resolver is None or store is None:
        return
    from serving.experiments.runner import ExperimentRunner
    from serving.experiments.shadow import LiveServices
    from serving.servers.routers.completions_cost import PricingLookup

    runner = ExperimentRunner(
        resolver=resolver,
        store=store,
        runtime_settings=services.runtime_settings,
        live=LiveServices(
            router=services.router,
            visibility=services.model_visibility_resolver,
            pricing_lookup=services.pricing_lookup
            or PricingLookup(
                router=services.router,
                live_table=getattr(services, "live_routing_table", None),
            ),
            runtime_settings=services.runtime_settings,
            response_store=services.responses_store,
            live_routing_table=services.live_routing_table,
        ),
        model_router_registry=services.model_router_registry,
        op_store=services.operational_store,
    )
    try:
        await runner.start()
    except Exception:
        logger.exception("Experiments failed to start; requests will not be copied")
        return
    services.experiment_runner = runner
    if services.completions_logger is not None:
        services.completions_logger.set_log_observer(runner.observe_log)


async def _stop_experiments(services: AppServices) -> None:
    """Stop copying, let the shadows in flight end or cancel them, and store their rows."""
    runner = services.experiment_runner
    if runner is None:
        return
    if services.completions_logger is not None:
        services.completions_logger.set_log_observer(None)
    try:
        await runner.stop()
    except Exception:
        logger.exception("Experiments shutdown failed")
    services.experiment_runner = None


def start_batch_scheduler(app: Any, services: AppServices) -> None:
    """Start the in-process batch worker when there is a batch store.

    Called from the app lifespan once ``app.state.services`` is set: the worker
    runs each batch request through the protocol execution of its target, which
    reads services off the live app as the routes do. It starts whether or not
    ``BATCH_ENABLED`` is on, reads the setting every round and claims nothing
    while it is off, so turning batches on needs no restart.

    A worker that fails to start is logged and left out rather than taking the
    gateway down; stored batches wait for a process whose worker runs.

    Args:
        app: The FastAPI application the worker dispatches through.
        services: The services container returned by :func:`initialize`.
    """
    current = getattr(services, "batch_scheduler", None)
    store = getattr(services, "batch_store", None)
    if store is None or current is not None:
        return
    try:
        # Imported here, like the admin routers in initialize(): the worker
        # imports the chat-completions handler, and this module stays
        # importable without the HTTP layer.
        from serving.batch.scheduler import BatchScheduler
        from serving.servers.auth import decrypt_api_key

        if services.batch_model_limits is None:
            services.batch_model_limits = BatchModelLimits(store)
        scheduler = BatchScheduler(
            app=app,
            services=services,
            store=store,
            limits=services.batch_model_limits,
            # Every process publishes its interactive load and yields to all of
            # them (serving/batch/interactive_load.py).
            share_interactive_load=True,
            file_store=getattr(services, "batch_file_store", None),
            webhook_store=getattr(services, "batch_webhook_store", None),
            decrypt_secret=decrypt_api_key,
        )
        scheduler.start()
    except Exception:
        logger.exception("Batch scheduler failed to start; this process will not run batches")
        return
    services.batch_scheduler = scheduler
    logger.info("Batch scheduler started")


async def _stop_batch_scheduler(services: AppServices) -> None:
    """Stop the batch worker, handing its unfinished requests back to the queue."""
    scheduler = getattr(services, "batch_scheduler", None)
    if scheduler is None:
        return
    try:
        await scheduler.stop()
    except Exception:
        logger.exception("Batch scheduler shutdown failed")
    services.batch_scheduler = None


async def _stop_refresh_tasks(services: AppServices) -> None:
    """Cancel and await the refreshes and startup's other work, while their stores are open.

    Closing a pool waits for the connections in use, so a task still reading,
    or a startup backfill or index build, would hold the shutdown up for as
    long as its statement may take.
    """
    loop = asyncio.get_running_loop()
    tasks = {
        task
        for task in (
            services.nimbus_refresh_task,
            services.experiment_refresh_task,
            services.lab_machine_refresh_task,
            services.batch_route_refresh_task,
        )
        if task is not None
    }
    tasks.update(task for task in _BACKGROUND_TASKS if task.get_loop() is loop)
    if not tasks:
        return
    for task in tasks:
        task.cancel()
    _, pending = await asyncio.wait(tasks, timeout=_BACKGROUND_STOP_SECONDS)
    if pending:
        logger.warning("%d background tasks did not stop in time", len(pending))


async def shutdown(services: AppServices) -> None:
    """Gracefully shutdown resources initialized in :func:`initialize`.

    Args:
        services: The services container returned by :func:`initialize`.
    """
    try:
        await _shutdown_services(services)
    finally:
        restore_serving_gc()


async def _shutdown_services(services: AppServices) -> None:
    # Where a release handoff stood, for its record: a process sealed before
    # its stop has nothing in flight (serving/servers/handoff.py).
    from serving.servers import handoff

    handoff.log_at_shutdown()

    # The batch worker first: its in-flight requests run through the whole
    # serving stack (router, pricing, stores), so it stops before any of that
    # is torn down.
    if services.routing_sync is not None:
        await services.routing_sync.stop()
    await _stop_batch_scheduler(services)
    # The experiments' shadows next, for the same reason; their rows are
    # written while the results store can still take them.
    await _stop_experiments(services)

    if services.pricing_sync is not None:
        await services.pricing_sync.stop()
        from serving.pricing import bind_pricing_snapshot_provider

        bind_pricing_snapshot_provider(None)

    await _stop_refresh_tasks(services)
    await app_config.stop_refresh()
    # No snapshot arrives any more: stop applying, retire what was replaced
    # and report this process stopped. The state in use stays published for
    # whatever still runs below.
    try:
        await live_config.COORDINATOR.stop(timeout=_LIVE_CONFIG_STOP_SECONDS)
    except Exception as exc:
        # The class only: a component's exception text can quote a credential.
        logger.error("Live configuration shutdown failed (%s)", type(exc).__name__)
    if services.runtime_settings is not None:
        with contextlib.suppress(Exception):
            await services.runtime_settings.stop_refresh()

    # Alert engine — stop drain task and remove scheduled jobs first so they
    # don't fire while we're tearing down stores below.
    if services.alert_engine is not None:
        try:
            await services.alert_engine.stop()
        except Exception:
            logger.exception("Alert engine shutdown failed")
        handler = getattr(services.alert_engine, "_handler", None)
        if handler is not None:
            from serving.observability.log_handler import uninstall_alert_log_handler

            uninstall_alert_log_handler(handler)

    # Broadcast email scheduler
    try:
        email_scheduler.stop_scheduler()
    except Exception as exc:
        logger.error(f"Email scheduler shutdown failed: {exc}")

    # Routing manager health monitor (Phase 1: before draining requests / closing stores)
    if services.routing_manager:
        try:
            await services.routing_manager.shutdown()
        except Exception as exc:
            logger.error(f"Routing manager shutdown failed: {exc}")

    # Phase 1: pause active router background maintenance loops (probe / quota)
    # without stopping routers prematurely, then wait for in-flight bundle leases
    # and derived child tasks to drain while stores are still open. If the drain
    # budget expires with leases still held, abort remaining in-flight tasks and
    # streams within a bounded grace window so their finally blocks record final
    # request logs and spend before Phase 2 stops loggers and ledgers.
    live_table = getattr(services, "live_routing_table", None)
    if live_table is not None:
        try:
            await live_table.pause_active_maintenance(extra_routers=services.managed_routers)
        except Exception as exc:
            logger.error(f"Routing runtime maintenance pause failed: {exc}")
        drained = True
        try:
            drained = await live_table.await_inflight_leases(timeout=_LIVE_CONFIG_STOP_SECONDS)
        except Exception as exc:
            logger.error(f"Routing runtime lease drain failed: {exc}")
        if not drained:
            # Bounded post-drain shutdown budgets:
            # 1. abort_timeout: cooperative owner cancel + initial upstream close grace.
            # 2. late_close_timeout: keep CompletionsLogger and SpendLedger open while
            #    cancelled SSE streams finish a delayed upstream aclose() (bounded by
            #    streaming_response.CLOSE_TIMEOUT_SECONDS) before running
            #    StreamSession._finalize_cancelled().
            # 3. finalize_timeout: after interrupting any still-hung aclose() or
            #    derived cleanup task, let synchronous logging/billing and lease release
            #    settle without ever hanging shutdown indefinitely.
            # Boundary: in-loop shutdown guarantees finalization up to these budgets;
            # an external OS SIGKILL / supervisor hard-kill bypasses Python finalizers
            # and relies on shared-spend reservation reconciliation for unsettled holds.
            from serving.servers import streaming_response

            abort_timeout = min(float(_LIVE_CONFIG_STOP_SECONDS), 5.0)
            late_close_cap = max(
                0.0, float(streaming_response.CLOSE_TIMEOUT_SECONDS) - abort_timeout
            )
            late_close_timeout = min(
                late_close_cap, max(float(_LIVE_CONFIG_STOP_SECONDS) * 8.0, 0.25)
            )
            finalize_timeout = min(1.0, max(abort_timeout, 0.1))
            try:
                aborted = await live_table.abort_inflight_for_shutdown(
                    timeout=abort_timeout,
                    late_close_timeout=late_close_timeout,
                    finalize_timeout=finalize_timeout,
                )
                if not aborted:
                    logger.warning(
                        "Proceeding with logger/ledger teardown after bounded shutdown abort "
                        "window; remaining leases: %s",
                        live_table.inflight_bundle_leases(),
                    )
            except Exception as exc:
                logger.error(f"Routing runtime in-flight abort failed: {exc}")

    # Phase 2: drain queued request-log rows and cost counters while stores can
    # still write them (issue #133: billing rows must survive shutdown).
    if services.completions_logger is not None:
        try:
            await services.completions_logger.stop()
        except Exception as exc:
            logger.error(f"Completions logger shutdown failed: {exc}")

    try:
        await spend_ledger.flush_all(timeout=_COST_COUNTER_FLUSH_SECONDS)
    except Exception as exc:
        logger.error(f"Cost counter flush failed: {exc}")

    # Drain detached DB persistence tasks (interrupted /v1/responses saves and
    # rejection logs) before closing stores and database pools.
    from serving.observability import detached_tasks

    try:
        drained_detached = await detached_tasks.drain(
            names=("responses_save", "rejection_log"),
            timeout=_COST_COUNTER_FLUSH_SECONDS,
        )
        if not drained_detached:
            logger.warning(
                "Proceeding with pool teardown after bounded detached-task drain; remaining: %s",
                detached_tasks.pending(),
            )
    except Exception as exc:
        logger.error(f"Detached persistence tasks drain failed: {exc}")

    # Phase 2 (continued): release catalog seed strong references, retire idle
    # bundles, stop idle routers (deduplicating published and startup-unbundled
    # routers), and await all router stop and exclusive adapter close tasks
    # BEFORE closing stores and DB pools.
    reconciler = getattr(services, "routing_reconciler", None)
    if reconciler is not None:
        release_seeds = getattr(reconciler, "release_catalog_seeds_for_shutdown", None)
        if callable(release_seeds):
            with contextlib.suppress(Exception):
                release_seeds()
    shared_router = getattr(services, "router", None)
    if shared_router is not None:
        routes_map = getattr(shared_router, "routes", None)
        if type(routes_map) is dict:
            routes_map.clear()
        emb_routes_map = getattr(shared_router, "embedding_routes", None)
        if type(emb_routes_map) is dict:
            emb_routes_map.clear()
    emb_adapters_map = getattr(services, "embedding_adapters", None)
    if type(emb_adapters_map) is dict:
        emb_adapters_map.clear()
    if live_table is not None:
        try:
            live_table.retire_idle_routers_for_shutdown(extra_routers=services.managed_routers)
        except Exception as exc:
            logger.error(f"Routing runtime router retirement failed: {exc}")
        try:
            await live_table.await_drain_tasks()
        except Exception as exc:
            logger.error(f"Routing runtime drain tasks shutdown failed: {exc}")
    else:
        for managed_router in services.managed_routers:
            try:
                await managed_router.stop()
            except Exception as exc:
                logger.error(f"Managed router shutdown failed: {exc}")

    # Log store
    if services.log_store:
        try:
            await services.log_store.cleanup()
        except Exception as exc:
            logger.error(f"Log store cleanup failed: {exc}")

    # Operational store
    if services.operational_store:
        try:
            await services.operational_store.cleanup()
        except Exception as exc:
            logger.error(f"Operational store cleanup failed: {exc}")

    # Database pools
    if services.db_pools:
        try:
            await services.db_pools.cleanup()
        except Exception as exc:
            logger.error(f"DB cleanup failed: {exc}")

    # A circuit that closed within its settle period is waiting on a timer that
    # dies with this process, and the next process knows nothing of the
    # incident. Announce those closes now, while the channel and alert history
    # are still up; each one still checks that its circuit is closed. Bounded,
    # so a sink that hangs cannot hold up the rest of the shutdown.
    try:
        await asyncio.wait_for(flush_settling(), timeout=_SETTLE_FLUSH_BUDGET_SEC)
    except Exception as exc:
        # Scrubbed: an exception raised by a post can quote its webhook URL,
        # which is the credential (an aiohttp ClientResponseError's repr does).
        logger.warning(
            "Settling circuit recoveries were not all announced: %s",
            redact_webhook_urls(_describe_exc(exc)),
        )

    # Alert history last among the alert producers' dependents: every producer
    # above has stopped, so it waits for sends still in flight, writes its open
    # buckets and drains within its budget. Its pool is its own.
    await alert_history_runtime.stop_runtime()

    with contextlib.suppress(Exception):
        await close_nimbus_lease_clients()

    # Close shared HTTP client
    with contextlib.suppress(Exception):
        await AsyncHTTPClient.shared().close()
