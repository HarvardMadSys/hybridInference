"""Admin endpoints for mirror tests (``serving.config.traffic_mirrors``).

A mirror test copies a sampled share of one model's requests to a second
target and records both outcomes side by side
(``serving.storage.traffic_mirror_store``). These endpoints list, save, stop and
delete tests, edit the three global settings, and read the results.

Every save is optimistic: it names the version it edits (``expected_version``,
none for a new test), and one that lost a race answers 409, so the console can
reload instead of overwriting another administrator's edit. A save that copies
more, or elsewhere, than the stored test did
(:func:`~serving.config.traffic_mirrors.widens`) asks the signed-in
administrator to confirm, and so does turning the kill switch on or raising a
global limit. Stopping, deleting, narrowing and switching off never ask, so
``ADMIN_TOKEN`` automation can always stop mirroring and never start it.

A running test needs a usable target: the route exists and is in service, and
unless the test sets ``allow_shared_capacity``, neither it nor the provider key
or engine it reaches already serves users' requests, since a copy competes with
whatever shares its capacity. A router target must be a model only
administrators may use, because its router learns from the copies. A save
applies in this process at once and in the others within the resolver's
reload interval.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import dataclasses
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Query, Request

from routing.endpoints import endpoint_id_for_adapter, route_id_for_adapter
from routing.routers import EXCLUSION_PROVIDER_DISABLED
from serving.adapters.upstream_limiter import engine_address, is_local_endpoint, key_fingerprint
from serving.audit import AuditActor, AuditTarget
from serving.config.runtime_settings import RUNTIME_SETTINGS_REGISTRY, get_runtime_settings
from serving.config.settings import VALID_ROLES, get_settings
from serving.config.traffic_mirrors import (
    DEFAULT_EXPIRY,
    MAX_EXPIRY,
    MAX_ID_CHARS,
    MAX_IN_FLIGHT_KEY,
    MAX_IN_FLIGHT_RANGE,
    MAX_RUNNING_PER_SOURCE,
    MAX_TESTS,
    MIRRORING_ENABLED_KEY,
    RESERVED_TEST_IDS,
    RETENTION_DAYS_KEY,
    SHARED_CAPACITY_MAX_IN_FLIGHT,
    TEST_ID_RE,
    TIMEOUT_RANGE,
    TRAFFIC_MIRROR_VALUE_TYPE,
    MirrorCaps,
    MirrorFilters,
    MirrorTarget,
    TrafficMirrorResolver,
    TrafficMirrorTest,
    decode_test,
    encode_test,
    id_from_setting_key,
    inactive_reason,
    new_salt,
    running_tests_by_source,
    setting_key,
    validate_for_save,
    widens,
)
from serving.exceptions import AdminConfirmationRequiredError
from serving.model_access import baseline_required_role
from serving.pricing import PricingUnavailableError, effective_pricing
from serving.reserved_models import reserved_models
from serving.schemas_admin import (
    DeleteTrafficMirrorResponse,
    ListTrafficMirrorsResponse,
    SaveTrafficMirrorRequest,
    TrafficMirrorCaps,
    TrafficMirrorCopyArm,
    TrafficMirrorFilters,
    TrafficMirrorLimits,
    TrafficMirrorPrimaryArm,
    TrafficMirrorSample,
    TrafficMirrorSamplesResponse,
    TrafficMirrorSampleText,
    TrafficMirrorSettings,
    TrafficMirrorSpend,
    TrafficMirrorSummaryResponse,
    TrafficMirrorTarget,
    TrafficMirrorTestItem,
    UnreadableTrafficMirror,
    UpdateTrafficMirrorSettingsRequest,
)
from serving.servers.auth import log_admin_action
from serving.servers.deps import (
    get_admin_audit_actor,
    get_admin_user_id,
    get_operational_store,
    get_services,
    verify_admin_access,
)
from serving.servers.routers.admin.reauthentication import confirm_administrator
from serving.storage.traffic_mirror_store import MAX_PAGE_SIZE, OUTCOME_FILTERS
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from serving.storage.traffic_mirror_store import TrafficMirrorStore

logger = get_logger(__name__)

router = APIRouter(prefix="/admin")

_PATH = "/routing/traffic-mirrors"

#: The windows a summary covers, in hours, and each one's bucket length in
#: seconds: a dozen to a few dozen points whatever the window.
SUMMARY_WINDOWS: dict[int, int] = {1: 300, 6: 900, 24: 3600, 168: 21600, 720: 86400}
#: How long a summary is reused before it is read again.
SUMMARY_CACHE_SECONDS = 20.0
_SUMMARY_CACHE_MAX = 32
#: How many times a stop retries a write that lost a race to another save.
_STOP_ATTEMPTS = 5
#: The highest id a result row can have (BIGSERIAL).
_MAX_ROW_ID = 2**63 - 1
#: The longest id DELETE accepts for a stored row it cannot read.
_MAX_STORED_ID_CHARS = 256

#: The global settings, by their name in the API.
_SETTING_KEYS: dict[str, str] = {
    "enabled": MIRRORING_ENABLED_KEY,
    "max_in_flight": MAX_IN_FLIGHT_KEY,
    "retention_days": RETENTION_DAYS_KEY,
}

#: The columns each arm of a sample shares, by their name in the API.
_ARM_FIELDS = (
    "status_code",
    "endpoint_id",
    "served_model_id",
    "latency_ms",
    "ttft_ms",
    "prompt_tokens",
    "completion_tokens",
    "reasoning_tokens",
    "cache_read_tokens",
    "cost_usd",
    "finish_reason",
    "error",
    "response_chars",
)
_COPY_FIELDS = (*_ARM_FIELDS, "status", "error_class", "started_after_ms")
_TEXT_COLUMNS = ("prompt", "primary_response", "mirror_response")


# -- stored tests -------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Stored:
    """One stored row: its raw value, and the test in it or why there is none."""

    raw: str
    test: TrafficMirrorTest | None
    reason: str | None = None
    updated_at: datetime | None = None
    updated_by: str | None = None


def _decode_row(test_id: str, row: Mapping[str, Any]) -> _Stored:
    raw = row.get("value")
    test: TrafficMirrorTest | None = None
    reason: str | None = None
    try:
        test = decode_test(raw)
        if test.test_id != test_id:
            raise ValueError(f"the row holds test {test.test_id!r}")
    except ValueError as exc:
        test, reason = None, str(exc)
    return _Stored(
        raw=raw if isinstance(raw, str) else "",
        test=test,
        reason=reason,
        updated_at=row.get("updated_at"),
        updated_by=row.get("updated_by"),
    )


def _is_test_id(test_id: str) -> bool:
    return bool(TEST_ID_RE.fullmatch(test_id)) and test_id not in RESERVED_TEST_IDS


def _is_stored_id(test_id: str) -> bool:
    """Whether *test_id* could name a stored row, even one no save could write."""
    return 0 < len(test_id) <= _MAX_STORED_ID_CHARS and test_id.isprintable()


async def _read_stored(op_store: Any, test_id: str) -> _Stored | None:
    row = await op_store.get_setting(setting_key(test_id))
    return None if row is None else _decode_row(test_id, row)


def _tests_from_rows(rows: Iterable[Mapping[str, Any]]) -> dict[str, _Stored]:
    stored: dict[str, _Stored] = {}
    for row in rows:
        test_id = id_from_setting_key(str(row["key"]))
        if test_id is not None:
            stored[test_id] = _decode_row(test_id, row)
    return stored


def _unreadable(test_id: str, stored: _Stored) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail=(
            f"The stored test {test_id!r} cannot be read ({stored.reason}), so it never runs; "
            "delete it"
        ),
    )


async def _require_test(op_store: Any, test_id: str) -> TrafficMirrorTest:
    stored = await _read_stored(op_store, test_id) if _is_test_id(test_id) else None
    if stored is None:
        raise HTTPException(status_code=404, detail=f"Unknown mirror test: {test_id}")
    if stored.test is None:
        raise _unreadable(test_id, stored)
    return stored.test


def _require_db(op_store: Any) -> None:
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")


def _require_mirrors(services: Any) -> tuple[TrafficMirrorResolver, TrafficMirrorStore]:
    resolver = getattr(services, "traffic_mirror_resolver", None)
    store = getattr(services, "traffic_mirror_store", None)
    if resolver is None or store is None:
        raise HTTPException(status_code=500, detail="Traffic mirroring is not configured")
    return resolver, store


# -- the global settings ------------------------------------------------------


def _setting_value(name: str, row: Mapping[str, Any] | None) -> Any:
    """What a global setting holds: its row, else the environment's value or the default."""
    key = _SETTING_KEYS[name]
    entry = RUNTIME_SETTINGS_REGISTRY[key]
    if row is None or row.get("value") is None:
        return getattr(get_settings(), key, entry["default"])
    raw = str(row["value"]).strip()
    if entry["type"] == "bool":
        return raw.lower() in {"true", "1", "yes", "on"}
    try:
        return int(raw)
    except ValueError:
        # An unreadable row reads as the default, as RuntimeSettings reads it.
        return entry["default"]


def _settings_from_rows(rows: Mapping[str, Mapping[str, Any]]) -> TrafficMirrorSettings:
    return TrafficMirrorSettings(
        **{name: _setting_value(name, rows.get(key)) for name, key in _SETTING_KEYS.items()}
    )


async def _stored_setting_rows(op_store: Any) -> dict[str, Mapping[str, Any]]:
    rows = {key: await op_store.get_setting(key) for key in _SETTING_KEYS.values()}
    return {key: row for key, row in rows.items() if row is not None}


async def _stored_settings(op_store: Any) -> TrafficMirrorSettings:
    return _settings_from_rows(await _stored_setting_rows(op_store))


# -- what a target reaches ----------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Route:
    """One route of a model as routing sees it now."""

    model_id: str
    route_id: str
    endpoint_id: str
    adapter: Any
    #: Effective: weight overrides applied, and 0 while an administrator has
    #: taken the route out of service.
    weight: float
    #: Why an administrator took it out of service, or None.
    exclusion: str | None


@dataclass(frozen=True, slots=True)
class _Inventory:
    """The route table, the models that serve users, and the upstreams they use."""

    routes: Mapping[str, list[_Route]]
    #: The models users' requests reach: every one but those only administrators
    #: may use, and any of those reserved for an application, which serves
    #: that application's users whatever role the model requires.
    serves_users: frozenset[str]
    #: Each upstream (engine or provider key) to the routes serving users through it.
    user_upstreams: Mapping[str, frozenset[int]]


def _is_composite(adapter: Any) -> bool:
    # Read as the literal True, as LeafBackend reads it: a test double answers
    # any attribute with a truthy Mock.
    return getattr(adapter, "reports_leg_outcomes", False) is True


def _route_keys(adapter: Any) -> list[str]:
    """The provider keys a route sends, as its key pool holds them now."""
    pool = getattr(adapter, "_key_pool", None)
    snapshot = getattr(pool, "snapshot_keys", None)
    if callable(snapshot):
        keys: list[Any] = list(snapshot())
    else:
        config = adapter.config
        keys = [*(getattr(config, "api_keys", None) or []), getattr(config, "api_key", None)]
    return [key.strip() for key in keys if isinstance(key, str) and key.strip()]


def _upstreams(adapter: Any) -> frozenset[str]:
    """The capacity a route draws on, as labels two routes share when they share it.

    A self-hosted engine is one server however many routes reach it, known by
    host and port as the upstream limiter knows it. A provider's capacity is
    metered per key; a route without a key shares its origin's.
    """
    config = adapter.config
    base_url = getattr(config, "base_url", None)
    deployment_type = getattr(config, "deployment_type", "auto")
    try:
        local = is_local_endpoint(base_url, deployment_type=deployment_type)
    except ValueError:
        local = False
    if local:
        return frozenset({f"engine:{engine_address(base_url)}"})
    keys = _route_keys(adapter)
    if keys:
        return frozenset(f"key:{key_fingerprint(key)}" for key in keys)
    return frozenset({f"origin:{engine_address(base_url)}"})


def _host(adapter: Any) -> str:
    try:
        return (urlsplit(getattr(adapter.config, "base_url", "") or "").hostname or "").lower()
    except ValueError:
        return ""


def _unpriced(adapter: Any) -> bool:
    """Whether a route's price is missing or zero, so no budget can count its copies."""
    try:
        prices = effective_pricing(adapter.config)
    except PricingUnavailableError:
        return False  # Priced from a source that is not loaded yet.
    except Exception:
        return False
    if not prices:
        return True
    for value in prices.values():
        try:
            if float(value) > 0:
                return False
        except (TypeError, ValueError):
            continue
    return True


def _route_table(services: Any) -> dict[str, list[_Route]]:
    """Every published model's routes, by canonical model id."""
    router_ = services.router
    exclusion_of = getattr(router_, "route_admin_exclusion", None)
    table: dict[str, list[_Route]] = {}
    for route in router_.iter_effective_routes():
        model_id = route.canonical_model_id
        table[model_id] = [
            _Route(
                model_id=model_id,
                route_id=route_id_for_adapter(adapter),
                endpoint_id=endpoint_id_for_adapter(adapter),
                adapter=adapter,
                weight=float(weight),
                exclusion=exclusion_of(model_id, adapter) if callable(exclusion_of) else None,
            )
            for adapter, weight in route.adapters
        ]
    return table


async def _inventory(services: Any, op_store: Any) -> _Inventory:
    table = _route_table(services)
    overrides = {
        str(row["model_id"]): row["required_role"]
        for row in await op_store.list_model_visibility_overrides()
    }
    route_configs = getattr(services.router, "routes", {})
    reserved = reserved_models()
    serves_users: set[str] = set()
    for model_id in table:
        config = route_configs.get(model_id)
        role = baseline_required_role(config) if config is not None else "free"
        override = overrides.get(model_id)
        if override is not None:
            # An unknown stored role fails closed, as the visibility resolver reads it.
            role = override if override in VALID_ROLES else "admin"
        # A request from an application a model is reserved for is not held to
        # the model's role (serving.model_access), so such a model serves users.
        if role != "admin" or reserved.get(model_id):
            serves_users.add(model_id)
    user_upstreams: dict[str, set[int]] = {}
    for model_id, routes in table.items():
        if model_id not in serves_users:
            continue
        for route in routes:
            if route.weight > 0:
                for upstream in _upstreams(route.adapter):
                    user_upstreams.setdefault(upstream, set()).add(id(route.adapter))
    return _Inventory(
        routes=table,
        serves_users=frozenset(serves_users),
        user_upstreams={k: frozenset(v) for k, v in user_upstreams.items()},
    )


@dataclass(frozen=True, slots=True)
class _TargetCheck:
    """Whether a test's target is usable, what it reaches, and what to know about it."""

    problem: str | None = None
    endpoints: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


def _reached_routes(
    test: TrafficMirrorTest, routes: list[_Route], serves_users: frozenset[str]
) -> tuple[list[_Route], str | None]:
    """The routes copies may reach, and why they cannot, if they cannot."""
    target = test.target
    if target.mode == "router":
        if target.model in serves_users:
            return [], (
                "A router target must be a model only administrators may use, and not one "
                "reserved for an application: its router learns from the copies, and must "
                "not route anyone's requests on that"
            )
        live = [route for route in routes if route.weight > 0]
        if not live:
            return [], "The target model has no route with a weight above 0"
        return live, None
    if target.route_id is None:
        live = [route for route in routes if route.weight > 0 and not _is_composite(route.adapter)]
        if not live:
            return [], "The target model has no route with a weight above 0 to copy to"
        return live, None
    matches = [route for route in routes if route.route_id == target.route_id]
    if not matches:
        return [], f"The target model has no route {target.route_id!r}"
    if len(matches) > 1:
        return [], (
            f"Several of the target model's routes are named {target.route_id!r}; "
            "give them unique endpoint ids first"
        )
    route = matches[0]
    if route.exclusion == EXCLUSION_PROVIDER_DISABLED:
        return matches, "The target route's provider is disabled"
    if route.exclusion is not None:
        return matches, "The target route is disabled"
    if _is_composite(route.adapter):
        return matches, (
            "The target route sends each request to several endpoints; copy to one of them instead"
        )
    return matches, None


def _shared_capacity(reached: list[_Route], inventory: _Inventory) -> str | None:
    """Why copies to *reached* would compete with users' requests, or None."""
    if any(route.weight > 0 and route.model_id in inventory.serves_users for route in reached):
        return (
            "The target already serves users' requests, so copies would compete with them; "
            "give it weight 0, or set allow_shared_capacity to accept that"
        )
    own = {id(route.adapter) for route in reached}
    for route in reached:
        for upstream in _upstreams(route.adapter):
            if inventory.user_upstreams.get(upstream, frozenset()) - own:
                return (
                    "The target shares a provider key or an engine with routes that serve "
                    "users' requests, so copies would compete with them; give it its own, "
                    "or set allow_shared_capacity to accept that"
                )
    return None


def _warnings(
    services: Any,
    test: TrafficMirrorTest,
    source: list[_Route],
    reached: list[_Route],
    *,
    text_storage: bool,
) -> tuple[str, ...]:
    warnings: list[str] = []
    source_hosts = {_host(route.adapter) for route in source if route.weight > 0}
    if any(_host(route.adapter) not in source_hosts for route in reached):
        warnings.append("new_upstream")
    if any(getattr(route.adapter, "registered_kind", None) == "staging" for route in reached):
        warnings.append("staging_target")
    if test.store_text and not text_storage:
        warnings.append("text_not_stored")
    registry = getattr(services.router, "endpoint_health_registry", None)
    circuit_state = getattr(registry, "circuit_state", None)
    if callable(circuit_state) and any(
        circuit_state(route.endpoint_id) == "open" for route in reached
    ):
        warnings.append("circuit_open")
    if test.caps.daily_budget_usd is not None and any(
        _unpriced(route.adapter) for route in reached
    ):
        warnings.append("unpriced_target")
    return tuple(warnings)


def _check_target(
    services: Any, test: TrafficMirrorTest, inventory: _Inventory, *, text_storage: bool
) -> _TargetCheck:
    source = inventory.routes.get(test.source_model)
    if source is None:
        return _TargetCheck(problem=f"The source model {test.source_model!r} does not exist")
    routes = inventory.routes.get(test.target.model)
    if routes is None:
        return _TargetCheck(problem=f"The target model {test.target.model!r} does not exist")
    reached, problem = _reached_routes(test, routes, inventory.serves_users)
    if problem is None and not test.allow_shared_capacity:
        problem = _shared_capacity(reached, inventory)
    return _TargetCheck(
        problem=problem,
        endpoints=tuple(sorted({route.endpoint_id for route in reached})),
        warnings=_warnings(services, test, source, reached, text_storage=text_storage),
    )


def _canonical_problem(services: Any, model_id: str, label: str) -> str | None:
    """Why *model_id* cannot name a model here (an alias), or None."""
    canonical_id = getattr(services.router, "canonical_id", None)
    if not callable(canonical_id):
        return None
    try:
        canonical = canonical_id(model_id)
    except Exception:
        return None
    if canonical and canonical != model_id:
        return f"{label} {model_id!r} is an alias; name the model by its id, {canonical!r}"
    return None


# -- items --------------------------------------------------------------------


def _limits(store: TrafficMirrorStore) -> TrafficMirrorLimits:
    return TrafficMirrorLimits(
        max_tests=MAX_TESTS,
        max_running_per_source=MAX_RUNNING_PER_SOURCE,
        default_expiry_days=DEFAULT_EXPIRY.days,
        max_expiry_days=MAX_EXPIRY.days,
        max_in_flight=MAX_IN_FLIGHT_RANGE[1],
        shared_capacity_max_in_flight=SHARED_CAPACITY_MAX_IN_FLIGHT,
        max_timeout_s=TIMEOUT_RANGE[1],
        text_storage_available=store.persist_text,
    )


async def _spend(
    store: TrafficMirrorStore, tests: Iterable[TrafficMirrorTest], *, now: datetime
) -> dict[str, TrafficMirrorSpend] | None:
    """Each test's copies today; None when they cannot be read."""
    epochs = {test.test_id: test.results_since(now) for test in tests}
    try:
        spent = await store.spend_today(epochs)
    except Exception:
        logger.warning("Could not read the mirror tests' spend today", exc_info=True)
        return None
    return {
        test_id: TrafficMirrorSpend(cost_usd=float(day.cost_usd), mirrored=day.mirrored)
        for test_id, day in spent.items()
    }


def _item(
    test: TrafficMirrorTest,
    *,
    check: _TargetCheck,
    resolver: TrafficMirrorResolver,
    enabled: bool,
    spend: Mapping[str, TrafficMirrorSpend] | None,
    now: datetime,
) -> TrafficMirrorTestItem:
    reason = inactive_reason(test, now)
    if reason is None and not enabled:
        reason = "mirroring_disabled"
    if reason is None and check.problem is not None:
        reason = "target_unavailable"
    if reason is None and not resolver.ready():
        reason = "snapshot_stale"
    record = resolver.get_record(test.test_id)
    return TrafficMirrorTestItem(
        test_id=test.test_id,
        name=test.name,
        notes=test.notes,
        source_model=test.source_model,
        target=TrafficMirrorTarget(
            mode=test.target.mode, model=test.target.model, route_id=test.target.route_id
        ),
        rate=test.rate,
        sample_by=test.sample_by,
        salt=test.salt,
        filters=TrafficMirrorFilters(
            include_roles=list(test.filters.include_roles),
            exclude_roles=list(test.filters.exclude_roles),
            exclude_users=list(test.filters.exclude_users),
            exclude_projects=list(test.filters.exclude_projects),
            exclude_organizations=list(test.filters.exclude_organizations),
            research_consent_only=test.filters.research_consent_only,
            stream=test.filters.stream,
            source=test.filters.source,
            max_prompt_chars=test.filters.max_prompt_chars,
        ),
        caps=TrafficMirrorCaps(
            max_in_flight=test.caps.max_in_flight,
            daily_budget_usd=test.caps.daily_budget_usd,
            daily_requests=test.caps.daily_requests,
            timeout_s=test.caps.timeout_s,
        ),
        priority=test.priority,
        store_text=test.store_text,
        state=test.state,
        expires_at=test.expires_at,
        allow_shared_capacity=test.allow_shared_capacity,
        version=test.version,
        created_at=test.created_at,
        created_by=test.created_by,
        updated_at=test.updated_at,
        updated_by=test.updated_by,
        active=reason is None,
        inactive_reason=reason,
        target_problem=check.problem,
        warnings=list(check.warnings),
        target_endpoints=list(check.endpoints),
        effective_max_in_flight=test.effective_max_in_flight,
        applied_here=record is not None and record.test == test,
        spend_today=(
            None
            if spend is None
            else spend.get(test.test_id, TrafficMirrorSpend(cost_usd=0.0, mirrored=0))
        ),
    )


async def _describe(services: Any, op_store: Any, test: TrafficMirrorTest) -> TrafficMirrorTestItem:
    """One test's item, read fresh."""
    resolver, store = _require_mirrors(services)
    inventory = await _inventory(services, op_store)
    settings = await _stored_settings(op_store)
    now = datetime.now(UTC)
    return _item(
        test,
        check=_check_target(services, test, inventory, text_storage=store.persist_text),
        resolver=resolver,
        enabled=settings.enabled,
        spend=await _spend(store, [test], now=now),
        now=now,
    )


# -- confirmation and audit ---------------------------------------------------


async def _confirm(request: Request, op_store: Any, password: str | None, *, action: str) -> None:
    """Ask the signed-in administrator to confirm, before any proof is checked.

    Raises:
        AdminConfirmationRequiredError: 403, when a signed-in administrator sent
            no ``password``: the console asks for it and sends the request again.
        HTTPException: 403 for ``ADMIN_TOKEN``, which has no account to confirm;
            400 or 429 for a refused confirmation.
    """
    if password is None and get_admin_user_id(request) is not None:
        raise AdminConfirmationRequiredError(action)
    await confirm_administrator(request, op_store, password or None, action=action)


def _audit_fields(test: TrafficMirrorTest | None) -> dict[str, Any]:
    if test is None:
        return {}
    return {
        "state": test.state,
        "source_model": test.source_model,
        "target": {
            "mode": test.target.mode,
            "model": test.target.model,
            "route_id": test.target.route_id,
        },
        "rate": test.rate,
        "store_text": test.store_text,
        "allow_shared_capacity": test.allow_shared_capacity,
        "expires_at": test.expires_at.isoformat(),
        "version": test.version,
    }


def _widens_setting(old: TrafficMirrorSettings, name: str, value: Any) -> bool:
    """Whether setting *name* to *value* copies more: switching on, or a higher limit."""
    if name == "enabled":
        return value is True and not old.enabled
    return value > getattr(old, name)


# -- endpoints: the list and the global settings ------------------------------


@router.get(_PATH, response_model=ListTrafficMirrorsResponse)
async def list_traffic_mirrors(
    _admin_id: str = Depends(verify_admin_access),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ListTrafficMirrorsResponse:
    """List every mirror test, whether it runs now and why not, and its spend today."""
    _require_db(op_store)
    resolver, store = _require_mirrors(services)
    rows = await op_store.list_settings()
    stored = _tests_from_rows(rows)
    settings = _settings_from_rows(
        {str(row["key"]): row for row in rows if str(row["key"]) in _SETTING_KEYS.values()}
    )
    tests = [entry.test for _, entry in sorted(stored.items()) if entry.test is not None]
    inventory = await _inventory(services, op_store)
    now = datetime.now(UTC)
    spend = await _spend(store, tests, now=now)
    return ListTrafficMirrorsResponse(
        settings=settings,
        snapshot_fresh=resolver.ready(),
        tests=[
            _item(
                test,
                check=_check_target(services, test, inventory, text_storage=store.persist_text),
                resolver=resolver,
                enabled=settings.enabled,
                spend=spend,
                now=now,
            )
            for test in tests
        ],
        unreadable=[
            UnreadableTrafficMirror(
                test_id=test_id,
                reason=entry.reason or "unreadable",
                updated_at=entry.updated_at,
                updated_by=entry.updated_by,
            )
            for test_id, entry in sorted(stored.items())
            if entry.test is None
        ],
        limits=_limits(store),
    )


@router.get(f"{_PATH}/settings", response_model=TrafficMirrorSettings)
async def get_traffic_mirror_settings(
    _admin_id: str = Depends(verify_admin_access),
    op_store=Depends(get_operational_store),
) -> TrafficMirrorSettings:
    """Return the kill switch, the in-flight cap per process and the retention."""
    _require_db(op_store)
    return await _stored_settings(op_store)


@router.patch(f"{_PATH}/settings", response_model=TrafficMirrorSettings)
async def update_traffic_mirror_settings(
    payload: UpdateTrafficMirrorSettingsRequest,
    request: Request,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
    rt=Depends(get_runtime_settings),
) -> TrafficMirrorSettings:
    """Change the global mirroring settings.

    Turning mirroring on, or raising a limit, asks the signed-in administrator
    to confirm (``ADMIN_TOKEN`` cannot); turning it off or lowering a limit
    never does. Every process applies a change within seconds.

    Each value is written only over the one this request read, so a change
    judged against a value someone else has since replaced (a "lower" that
    would now raise) is never written: 409, with the values written before it
    kept.
    """
    _require_db(op_store)
    if rt is None:
        raise HTTPException(status_code=500, detail="Runtime settings are not available")
    rows = await _stored_setting_rows(op_store)
    old = _settings_from_rows(rows)
    changes: dict[str, Any] = {}
    for name, key in _SETTING_KEYS.items():
        value = getattr(payload, name)
        if value is None or value == getattr(old, name):
            continue
        entry = RUNTIME_SETTINGS_REGISTRY[key]
        low, high = entry.get("min"), entry.get("max")
        if (low is not None and value < low) or (high is not None and value > high):
            raise HTTPException(status_code=400, detail=f"{name} must be between {low} and {high}")
        changes[name] = value
    if not changes:
        return old
    widened = sorted(name for name, value in changes.items() if _widens_setting(old, name, value))
    if widened:
        action = (
            "Turning traffic mirroring on"
            if "enabled" in widened
            else "Raising the traffic mirroring limits"
        )
        await _confirm(request, op_store, payload.password, action=action)
    written: dict[str, Any] = {}
    for name, value in changes.items():
        key = _SETTING_KEYS[name]
        row = rows.get(key)
        if not await op_store.compare_and_set_setting(
            key,
            None if row is None else str(row["value"]),
            str(value),
            RUNTIME_SETTINGS_REGISTRY[key]["type"],
            admin_id,
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"{name} changed while the settings were saved; reload them"
                    + (f" ({', '.join(sorted(written))} saved)" if written else "")
                ),
            )
        written[name] = value
        rt.set_cached(key, value)
        await log_admin_action(
            op_store,
            action="routing.traffic_mirrors.settings",
            actor=actor,
            target=AuditTarget("setting", _SETTING_KEYS[name]),
            details={
                "key": _SETTING_KEYS[name],
                "old_value": getattr(old, name),
                "new_value": value,
                "widened": name in widened,
            },
        )
    return old.model_copy(update=written)


# -- endpoints: one test ------------------------------------------------------


@router.get(f"{_PATH}/{{test_id}}", response_model=TrafficMirrorTestItem)
async def get_traffic_mirror(
    test_id: str,
    _admin_id: str = Depends(verify_admin_access),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> TrafficMirrorTestItem:
    """Return one test as stored, and whether it runs now."""
    _require_db(op_store)
    _require_mirrors(services)
    return await _describe(services, op_store, await _require_test(op_store, test_id))


def _build_test(
    test_id: str,
    payload: SaveTrafficMirrorRequest,
    old: TrafficMirrorTest | None,
    *,
    admin: str,
    now: datetime,
) -> TrafficMirrorTest:
    """The test a save stores.

    Raises:
        ValueError: A field is out of range, or the test breaks a rule.
    """
    filters = payload.filters
    caps = payload.caps
    test = TrafficMirrorTest(
        test_id=test_id,
        name=payload.name,
        notes=payload.notes,
        source_model=payload.source_model,
        target=MirrorTarget(
            mode=payload.target.mode, model=payload.target.model, route_id=payload.target.route_id
        ),
        rate=payload.rate,
        salt=payload.salt or (old.salt if old is not None else new_salt()),
        expires_at=payload.expires_at
        or (old.expires_at if old is not None else now + DEFAULT_EXPIRY),
        sample_by=payload.sample_by,
        filters=MirrorFilters(
            include_roles=tuple(filters.include_roles),
            exclude_roles=tuple(filters.exclude_roles),
            exclude_users=tuple(filters.exclude_users),
            exclude_projects=tuple(filters.exclude_projects),
            exclude_organizations=tuple(filters.exclude_organizations),
            research_consent_only=filters.research_consent_only,
            stream=filters.stream,
            source=filters.source,
            max_prompt_chars=filters.max_prompt_chars,
        ),
        caps=MirrorCaps(
            max_in_flight=caps.max_in_flight,
            daily_budget_usd=caps.daily_budget_usd,
            daily_requests=caps.daily_requests,
            timeout_s=caps.timeout_s,
        ),
        priority=payload.priority,
        store_text=payload.store_text,
        state=payload.state,
        allow_shared_capacity=payload.allow_shared_capacity,
        version=old.version + 1 if old is not None else 1,
        created_at=old.created_at if old is not None else now,
        created_by=old.created_by if old is not None else admin,
        updated_at=now,
        updated_by=admin,
    )
    validate_for_save(test, now=now)
    return test


@router.put(f"{_PATH}/{{test_id}}", response_model=TrafficMirrorTestItem)
async def save_traffic_mirror(
    test_id: str,
    payload: SaveTrafficMirrorRequest,
    request: Request,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> TrafficMirrorTestItem:
    """Create a test, or replace the version ``expected_version`` names.

    Everything is checked before any confirmation is asked for, so a save that
    would be refused never spends a password attempt: the fields (400), and for
    a test that runs, its target and the limits on how many tests run (422).
    A save that copies more or elsewhere than the stored test asks the
    signed-in administrator to confirm. 409 when the stored test changed since
    ``expected_version`` was read, or cannot be read.
    """
    _require_db(op_store)
    resolver, store = _require_mirrors(services)
    if not _is_test_id(test_id):
        raise HTTPException(
            status_code=400,
            detail=(
                "A test id is 1-48 lowercase letters, digits or hyphens, starting and ending "
                "with a letter or digit, and not 'settings'"
            ),
        )
    rows = await op_store.list_settings()
    stored_tests = _tests_from_rows(rows)
    stored = stored_tests.get(test_id)
    if stored is not None and stored.test is None:
        raise _unreadable(test_id, stored)
    old = stored.test if stored is not None else None
    if payload.expected_version is None and old is not None:
        raise HTTPException(
            status_code=409, detail=f"A test {test_id!r} already exists; load it to edit it"
        )
    if payload.expected_version is not None and (
        old is None or old.version != payload.expected_version
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                f"The test {test_id!r} was deleted"
                if old is None
                else f"The test {test_id!r} changed since it was loaded; reload it"
            ),
        )
    if old is None and len(stored_tests) >= MAX_TESTS:
        raise HTTPException(
            status_code=422, detail=f"There are already {MAX_TESTS} tests; delete one first"
        )

    now = datetime.now(UTC)
    admin = admin_id[:MAX_ID_CHARS]
    try:
        test = _build_test(test_id, payload, old, admin=admin, now=now)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    for model_id, label in (
        (test.source_model, "The source model"),
        (test.target.model, "The target model"),
    ):
        problem = _canonical_problem(services, model_id, label)
        if problem is not None:
            raise HTTPException(status_code=400, detail=problem)

    if inactive_reason(test, now) is None:
        inventory = await _inventory(services, op_store)
        check = _check_target(services, test, inventory, text_storage=store.persist_text)
        if check.problem is not None:
            raise HTTPException(status_code=422, detail=check.problem)
        others = (
            entry.test
            for other_id, entry in stored_tests.items()
            if other_id != test_id and entry.test is not None
        )
        running = sorted(running_tests_by_source(others, now=now).get(test.source_model, ()))
        if len(running) >= MAX_RUNNING_PER_SOURCE:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"{len(running)} tests already copy {test.source_model!r} "
                    f"({', '.join(running)}); stop one first"
                ),
            )

    widened = widens(old, test, now=now)
    if widened:
        action = (
            f"Starting mirror test {test_id}"
            if widened == ("start",)
            else f"Widening mirror test {test_id}"
        )
        await _confirm(request, op_store, payload.password, action=action)

    token = resolver.write_token()
    try:
        written = await op_store.compare_and_set_setting(
            setting_key(test_id),
            stored.raw if stored is not None else None,
            encode_test(test),
            TRAFFIC_MIRROR_VALUE_TYPE,
            admin,
        )
    except BaseException:
        # The write may have committed before the transport failed. Copy
        # nothing for the test until the next reload reads the durable value.
        resolver.clear_test(test_id)
        raise
    if not written:
        raise HTTPException(
            status_code=409, detail=f"The test {test_id!r} changed while it was saved; reload it"
        )
    resolver.set_test(test, updated_at=now, updated_by=admin, token=token)
    await log_admin_action(
        op_store,
        action="routing.traffic_mirrors.create"
        if old is None
        else "routing.traffic_mirrors.update",
        actor=actor,
        target=AuditTarget.traffic_mirror(test_id),
        details={
            "test_id": test_id,
            **_audit_fields(test),
            "widened": list(widened),
            "old": _audit_fields(old) or None,
        },
    )
    return await _describe(services, op_store, test)


@router.post(f"{_PATH}/{{test_id}}/stop", response_model=TrafficMirrorTestItem)
async def stop_traffic_mirror(
    test_id: str,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> TrafficMirrorTestItem:
    """Stop a test. Never asks for confirmation, and retries a save that raced it."""
    _require_db(op_store)
    resolver, _store = _require_mirrors(services)
    if not _is_test_id(test_id):
        raise HTTPException(status_code=404, detail=f"Unknown mirror test: {test_id}")
    admin = admin_id[:MAX_ID_CHARS]
    for _attempt in range(_STOP_ATTEMPTS):
        token = resolver.write_token()
        stored = await _read_stored(op_store, test_id)
        if stored is None:
            raise HTTPException(status_code=404, detail=f"Unknown mirror test: {test_id}")
        if stored.test is None:
            raise _unreadable(test_id, stored)
        old = stored.test
        if old.state == "stopped":
            # What this process runs follows the store at once.
            resolver.set_test(
                old, updated_at=stored.updated_at, updated_by=stored.updated_by, token=token
            )
            return await _describe(services, op_store, old)
        now = datetime.now(UTC)
        test = dataclasses.replace(
            old, state="stopped", version=old.version + 1, updated_at=now, updated_by=admin
        )
        try:
            written = await op_store.compare_and_set_setting(
                setting_key(test_id),
                stored.raw,
                encode_test(test),
                TRAFFIC_MIRROR_VALUE_TYPE,
                admin,
            )
        except BaseException:
            resolver.clear_test(test_id)
            raise
        if not written:
            continue
        resolver.set_test(test, updated_at=now, updated_by=admin, token=token)
        await log_admin_action(
            op_store,
            action="routing.traffic_mirrors.stop",
            actor=actor,
            target=AuditTarget.traffic_mirror(test_id),
            details={"test_id": test_id, "version": test.version},
        )
        return await _describe(services, op_store, test)
    raise HTTPException(
        status_code=409, detail=f"The test {test_id!r} kept changing while it was stopped; retry"
    )


@router.delete(f"{_PATH}/{{test_id}}", response_model=DeleteTrafficMirrorResponse)
async def delete_traffic_mirror(
    test_id: str,
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> DeleteTrafficMirrorResponse:
    """Delete a test and its results; idempotent, and never asks for confirmation.

    Deletes an unreadable test too. Results the request cannot delete in time
    are removed by the hourly retention job, once the test has been gone for an
    hour.
    """
    _require_db(op_store)
    resolver, store = _require_mirrors(services)
    if not _is_stored_id(test_id):
        raise HTTPException(status_code=404, detail=f"Unknown mirror test: {test_id}")
    previous = await _read_stored(op_store, test_id)
    if previous is None and not _is_test_id(test_id):
        # Only a row the list reported (one written by hand or by another
        # release) is deleted under an id no save could have given it.
        raise HTTPException(status_code=404, detail=f"Unknown mirror test: {test_id}")
    try:
        removed = await op_store.delete_setting(setting_key(test_id))
    except BaseException:
        resolver.clear_test(test_id)
        raise
    resolver.clear_test(test_id)
    try:
        results_deleted = await store.delete_test_results(test_id)
    except Exception:
        logger.warning("Could not delete the results of mirror test %s", test_id, exc_info=True)
        results_deleted = False
    if removed or previous is not None:
        await log_admin_action(
            op_store,
            action="routing.traffic_mirrors.delete",
            actor=actor,
            target=AuditTarget.traffic_mirror(test_id),
            details={
                "test_id": test_id,
                "results_deleted": results_deleted,
                "old": _audit_fields(previous.test if previous is not None else None) or None,
            },
        )
    return DeleteTrafficMirrorResponse(
        test_id=test_id, deleted=removed, results_deleted=results_deleted
    )


# -- endpoints: results -------------------------------------------------------


_SUMMARY_CACHE: dict[tuple[Any, ...], tuple[float, TrafficMirrorSummaryResponse]] = {}
_SUMMARY_LOCK: asyncio.Lock | None = None
_SUMMARY_LOCK_LOOP: asyncio.AbstractEventLoop | None = None


def _summary_lock() -> asyncio.Lock:
    """The lock that runs one summary query at a time, bound to the running loop."""
    global _SUMMARY_LOCK, _SUMMARY_LOCK_LOOP
    loop = asyncio.get_running_loop()
    if _SUMMARY_LOCK is None or _SUMMARY_LOCK_LOOP is not loop:
        _SUMMARY_LOCK = asyncio.Lock()
        _SUMMARY_LOCK_LOOP = loop
    return _SUMMARY_LOCK


def _cached_summary(key: tuple[Any, ...]) -> TrafficMirrorSummaryResponse | None:
    entry = _SUMMARY_CACHE.get(key)
    if entry is None:
        return None
    if time.monotonic() - entry[0] >= SUMMARY_CACHE_SECONDS:
        _SUMMARY_CACHE.pop(key, None)
        return None
    return entry[1]


def _window_start(test: TrafficMirrorTest, now: datetime, hours: int | None) -> datetime:
    """Where a test's window starts: *hours* ago, but never before the test was created."""
    created = test.results_since(now)
    if hours is None:
        return created
    return max(now - timedelta(hours=hours), created)


@router.get(f"{_PATH}/{{test_id}}/summary", response_model=TrafficMirrorSummaryResponse)
async def traffic_mirror_summary(
    test_id: str,
    hours: int = Query(24, description="1, 6, 24, 168 or 720"),
    refresh: bool = False,
    _admin_id: str = Depends(verify_admin_access),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> TrafficMirrorSummaryResponse:
    """Compare a test's two arms over the last ``hours``.

    Reused for 20 seconds unless ``refresh`` is set, and read one at a time
    per process, each statement bounded by the store's statement timeout.
    """
    _require_db(op_store)
    _resolver, store = _require_mirrors(services)
    if hours not in SUMMARY_WINDOWS:
        raise HTTPException(
            status_code=400,
            detail=f"hours must be one of {', '.join(str(h) for h in SUMMARY_WINDOWS)}",
        )
    test = await _require_test(op_store, test_id)
    key = (id(store), test_id, test.created_at, hours)
    if not refresh and (cached := _cached_summary(key)) is not None:
        return cached
    async with _summary_lock():
        # A request that queued behind the same miss takes its result.
        if not refresh and (cached := _cached_summary(key)) is not None:
            return cached
        now = datetime.now(UTC)
        try:
            summary = await store.summary(
                test_id,
                since=_window_start(test, now, hours),
                until=now,
                bucket_seconds=SUMMARY_WINDOWS[hours],
            )
        except asyncpg.QueryCanceledError as exc:
            raise HTTPException(
                status_code=503, detail="The summary took too long; try a shorter window"
            ) from exc
        response = TrafficMirrorSummaryResponse(
            test_id=test_id, hours=hours, generated_at=now, **summary
        )
        _SUMMARY_CACHE.pop(key, None)
        _SUMMARY_CACHE[key] = (time.monotonic(), response)
        while len(_SUMMARY_CACHE) > _SUMMARY_CACHE_MAX:
            _SUMMARY_CACHE.pop(next(iter(_SUMMARY_CACHE)))
        return response


def _encode_cursor(cursor: tuple[datetime, int] | None) -> str | None:
    if cursor is None:
        return None
    text = f"{cursor[0].isoformat()}|{cursor[1]}"
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str | None) -> tuple[datetime, int] | None:
    if not cursor:
        return None
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        moment, _, row_id = base64.urlsafe_b64decode(padded).decode().rpartition("|")
        created_at = datetime.fromisoformat(moment)
        if created_at.tzinfo is None:
            raise ValueError("naive")
        number = int(row_id)
        if not 0 < number <= _MAX_ROW_ID:
            raise ValueError("row id out of range")
        # Converted here, where an offset past the range of datetime is a bad
        # cursor, rather than where asyncpg binds it.
        return created_at.astimezone(UTC), number
    except (ValueError, OverflowError, binascii.Error, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid cursor") from exc


def _sample_item(row: Mapping[str, Any], *, with_text: bool) -> TrafficMirrorSample:
    primary_hash = row.get("primary_response_hash")
    mirror_hash = row.get("mirror_response_hash")
    has_text = (
        bool(row["has_text"])
        if "has_text" in row
        else any(row.get(column) is not None for column in _TEXT_COLUMNS)
    )
    text = None
    if with_text and has_text:
        text = TrafficMirrorSampleText(**{column: row.get(column) for column in _TEXT_COLUMNS})
    return TrafficMirrorSample(
        id=row["id"],
        created_at=row["created_at"],
        primary_request_id=row["primary_request_id"],
        mirror_request_id=row.get("mirror_request_id"),
        source_model=row["source_model"],
        surface=row["surface"],
        stream=bool(row.get("stream")),
        request_source=row.get("request_source"),
        user_id=row.get("user_id"),
        credential_owner_id=row.get("credential_owner_id"),
        role=row.get("role"),
        prompt_chars=row.get("prompt_chars"),
        decline_reason=row.get("decline_reason"),
        mirror_mode=row["mirror_mode"],
        mirror_target_model=row["mirror_target_model"],
        mirror_route_id=row.get("mirror_route_id"),
        primary=TrafficMirrorPrimaryArm(
            **{name: row.get(f"primary_{name}") for name in _ARM_FIELDS}
        ),
        mirror=TrafficMirrorCopyArm(**{name: row.get(f"mirror_{name}") for name in _COPY_FIELDS}),
        answers_identical=(
            None if primary_hash is None or mirror_hash is None else primary_hash == mirror_hash
        ),
        has_text=has_text,
        text=text,
        metadata=row.get("metadata") or {},
    )


@router.get(f"{_PATH}/{{test_id}}/pairs", response_model=TrafficMirrorSamplesResponse)
async def list_traffic_mirror_pairs(
    test_id: str,
    outcome: str = "all",
    limit: int = Query(50, ge=1, le=MAX_PAGE_SIZE),
    cursor: str | None = None,
    hours: int | None = Query(None, ge=1, le=24 * 365),
    _admin_id: str = Depends(verify_admin_access),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> TrafficMirrorSamplesResponse:
    """A page of a test's samples, newest first, without their text.

    ``outcome`` filters them (``all``, ``both_ok``, ``mirror_failed``,
    ``primary_failed``, ``both_failed``, ``declined``, ``aborted``,
    ``incomplete``, ``answers_differ``); ``hours`` keeps the last hours only.
    """
    _require_db(op_store)
    _resolver, store = _require_mirrors(services)
    if outcome not in OUTCOME_FILTERS:
        raise HTTPException(
            status_code=400, detail=f"outcome must be one of {', '.join(OUTCOME_FILTERS)}"
        )
    before = _decode_cursor(cursor)
    test = await _require_test(op_store, test_id)
    page, next_cursor = await store.list_samples(
        test_id,
        since=_window_start(test, datetime.now(UTC), hours),
        outcome=outcome,
        limit=limit,
        before=before,
    )
    return TrafficMirrorSamplesResponse(
        test_id=test_id,
        samples=[_sample_item(row, with_text=False) for row in page],
        next_cursor=_encode_cursor(next_cursor),
    )


@router.get(f"{_PATH}/{{test_id}}/pair", response_model=TrafficMirrorSample)
async def get_traffic_mirror_pair(
    test_id: str,
    request_id: str = Query(..., min_length=1, max_length=256),
    _admin_id: str = Depends(verify_admin_access),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> TrafficMirrorSample:
    """One sample of a test, by the primary's request id, with its text if any was kept."""
    _require_db(op_store)
    _resolver, store = _require_mirrors(services)
    if "\x00" in request_id:
        raise HTTPException(status_code=400, detail="Invalid request id")
    test = await _require_test(op_store, test_id)
    row = await store.get_sample(test_id, request_id, since=test.results_since(datetime.now(UTC)))
    if row is None:
        raise HTTPException(status_code=404, detail=f"No sample of {test_id} for {request_id}")
    return _sample_item(row, with_text=True)
