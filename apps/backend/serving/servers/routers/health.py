"""Health, root, and routing info endpoints."""

from __future__ import annotations

import asyncio
import copy
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status

from serving.config.settings import get_settings, has_role
from serving.observability import detached_tasks
from serving.observability.alert_history import hooks as alert_history
from serving.observability.alerts import AlertSeverity, alert_on_transition
from serving.observability.state_alert_policy import db_disconnect_policy
from serving.servers import handoff, restart
from serving.servers.auth import is_user_auth_enabled, optional_verify_api_key
from serving.servers.deps import (
    database_enabled,
    get_log_store,
    get_operational_store,
    get_router,
    get_services,
    verify_admin_access,
)
from serving.servers.middleware.proxy_trust import (
    proxy_discovery_ready,
    proxy_discovery_required,
)
from serving.utils.single_flight import SingleFlightCache

if TYPE_CHECKING:
    from collections.abc import Coroutine

router = APIRouter()


#: Detached alert deliveries. Held so the loop cannot garbage-collect a task
#: mid-send, which would drop the report silently.
_ALERT_TASKS: set[asyncio.Task[Any]] = set()

#: How long the anonymous health endpoints (``/health``, ``/health/ready``,
#: ``/health/deep``) answer from their last store probe. The probe is a
#: ``SELECT 1`` per store plus the outage/recovery alert bookkeeping; any caller
#: can ask for it, as often as it likes, and the container probe, load
#: balancers, readiness checks and monitors all poll it. Two seconds keeps it
#: current for every one of them and bounds the database work to one probe per
#: window, however many callers there are and whichever endpoint they ask.
HEALTH_PROBE_TTL_SEC = 2.0

#: The last probe, keyed by the stores it probed. Concurrent callers share the
#: probe in flight rather than each starting one.
_HEALTH_PROBES: SingleFlightCache[dict[str, Any]] = SingleFlightCache(
    HEALTH_PROBE_TTL_SEC, max_entries=1
)


def _report_in_background(coro: Coroutine[Any, Any, bool]) -> None:
    """Deliver an alert without holding up the health response."""
    try:
        task = asyncio.ensure_future(coro)
    except RuntimeError:
        # No running loop. Nothing to detach onto, and the caller is a request
        # handler, so this cannot happen in practice.
        coro.close()
        return
    _ALERT_TASKS.add(task)
    task.add_done_callback(_ALERT_TASKS.discard)
    detached_tasks.track(task, name="alert_send")


def _route_is_published(route: Any) -> bool:
    """Return whether a route may be exposed by serving discovery endpoints."""
    return bool(getattr(route, "published", True))


async def _admin_caller(
    request: Request,
    authorization: str | None = Header(None),
    op_store=Depends(get_operational_store),
) -> bool:
    """Whether the caller presented an administrator's credential; never a refusal.

    For the public status endpoints, which show an administrator where the
    gateway sends requests and show everyone else the rest. A missing, invalid
    or non-administrator credential, or one that cannot be checked right now,
    reads as anonymous rather than as an error, so the public answer and its
    status code stay what monitors expect. The credentials are
    :func:`~serving.servers.deps.verify_admin_access`'s: an administrator's
    console token or ``ADMIN_TOKEN``.
    """
    if not authorization:
        return False
    try:
        await verify_admin_access(request, authorization, op_store)
    except Exception:
        # Refused, or not checkable here: no JWT secret on a gateway without
        # authentication, a database that is down. Either way, not an admin.
        return False
    return True


#: What an anonymous caller is not shown of a route: where it sends requests.
_ADDRESS_FIELDS = frozenset({"base_url"})


def _without_addresses(fact: dict[str, Any]) -> dict[str, Any]:
    """*fact* less the upstream address an anonymous caller is not shown."""
    return {key: value for key, value in fact.items() if key not in _ADDRESS_FIELDS}


def _endpoint_is_degraded(endpoint_status: dict[str, Any]) -> bool:
    """Return whether one endpoint's health snapshot should degrade /health/deep.

    An open circuit or sagging availability are the aggregate signals. The
    auth-rejection run is reported separately and deliberately at a threshold of
    one: an upstream refusing the gateway's credential fails 100% of requests
    from the first one, and reporting only the aggregates let exactly that
    outage serve HTTP 200 "healthy" for an hour — availability had not decayed
    yet and the breaker had not tripped. Only an accepted request clears that
    run, so the endpoint keeps reporting degraded until it actually serves one:
    no other failure is evidence the credential works, least of all the pool
    exhaustion the rejections themselves cause.

    Known coverage limit — this verdict is only as wide as the traffic that
    reaches ``EndpointHealthRegistry``, which today means the router-driven
    surfaces (``/v1/...``). The Anthropic-native surface
    (``/anthropic/v1/messages``) picks ``route.adapters[0]`` and calls the adapter
    directly, so it records neither success nor failure and never consults
    ``allow_request``: a model whose traffic is entirely Anthropic-native can be
    fully broken while every endpoint here still reads healthy, and once /v1
    traffic does open the circuit that surface keeps hitting the dead endpoint.
    Pre-existing (this function only reports what the registry knows); wiring it
    up is a routing change, not a reporting one, and recording only its failures
    would skew availability rather than fix it.
    """
    availability = endpoint_status.get("availability")
    if endpoint_status.get("circuit_state") == "open":
        return True
    if availability is not None and availability < 0.9:
        return True
    return bool(endpoint_status.get("consecutive_auth_rejections"))


async def _test_store_health(op_store: Any, log_store: Any) -> dict[str, Any]:
    """Actively test database connection via store health checks.

    Returns:
        Dict with per-store status:
        ``{"operational_store": {...}, "log_store": {...}, "healthy": bool}``
    """
    from serving.storage.cache import CachedOperationalStore
    from serving.storage.postgres_log import PostgresLogStore
    from serving.storage.postgres_operational import PostgresOperationalStore

    result: dict[str, Any] = {"healthy": False, "database_configured": False}

    # Operational store
    op_status: dict[str, Any] = {"status": "unavailable", "backend": "none"}
    op_error: str | None = None
    if op_store:
        result["database_configured"] = True
        # Resolve the underlying backend through CachedOperationalStore
        inner = getattr(op_store, "_store", op_store)
        if isinstance(inner, PostgresOperationalStore):
            op_status["backend"] = "postgres"
        try:
            op_status["status"] = "ok" if await op_store.health_check() else "error"
        except Exception as exc:
            op_status["status"] = "error"
            op_error = str(exc)
        if isinstance(op_store, CachedOperationalStore):
            op_status["cache"] = "in_memory"
    result["operational_store"] = op_status

    # Log store
    log_status: dict[str, Any] = {"status": "unavailable", "backend": "none"}
    log_error: str | None = None
    if log_store:
        result["database_configured"] = True
        log_status["backend"] = "postgres" if isinstance(log_store, PostgresLogStore) else "unknown"
        try:
            log_status["status"] = "ok" if await log_store.health_check() else "error"
        except Exception as exc:
            log_status["status"] = "error"
            log_error = str(exc)
    result["log_store"] = log_status

    # Track both OR (any store up) and AND (all configured stores up).
    # `healthy` (OR) preserves backward-compatible /health behavior so the
    # Docker HEALTHCHECK probe in Dockerfile.backend doesn't restart the
    # container on transient log_store hiccups while the operational store
    # is still serving auth.
    # `all_healthy` (AND) is exposed for stricter readiness probes
    # (see /health/ready).
    if not result["database_configured"]:
        result["healthy"] = True
        result["all_healthy"] = True
    else:
        configured_statuses = [
            s["status"] for s in (op_status, log_status) if s["status"] != "unavailable"
        ]
        result["healthy"] = any(s == "ok" for s in configured_statuses)
        result["all_healthy"] = bool(configured_statuses) and all(
            s == "ok" for s in configured_statuses
        )
    # Health is polled, so both the outage and the recovery are observable here.
    # Reporting only the outage is what left every gateway alert fire-only, and
    # under the control plane an unreported recovery leaves the incident open.
    #
    # Detached from the response: the container probe allows this endpoint five
    # seconds and fails the container after three misses, while a send with both
    # sinks unreachable spends their timeouts in sequence and a recovery may
    # additionally wait out an in-flight one. Awaiting that here would let an
    # alerting outage restart a healthy gateway.
    db_policy = db_disconnect_policy()
    # ``state_changes.db_disconnect.enabled: false`` skips the report entirely
    # rather than sending and letting the sink drop it: a fresh process has no
    # open incident to close, so nothing is stranded by not reporting.
    if op_store and db_policy.enabled:
        _report_in_background(
            alert_on_transition(
                key=f"db_disconnect:{op_status.get('backend', 'operational')}",
                breached=op_status["status"] == "error",
                severity=AlertSeverity.CRITICAL,
                title="Database disconnected",
                context=lambda: {
                    "db_kind": op_status.get("backend", "operational"),
                    "store": "operational_store",
                    "error": (op_error or "health_check returned False")[:500],
                },
                cooldown_sec=db_policy.cooldown_sec,
                kind="state",
            )
        )
    if not db_policy.enabled:
        # Not reported, by policy; alert history still records the breach
        # with the reason it went unannounced. Nothing for a healthy store.
        for store, status, kind in (
            (op_store, op_status, op_status.get("backend", "operational")),
            (log_store, log_status, f"{log_status.get('backend', 'log')}_log"),
        ):
            if store and status["status"] == "ok":
                alert_history.observed_healthy(f"db_disconnect:{kind}")
            elif store and status["status"] == "error":
                alert_history.external_decision(
                    f"db_disconnect:{kind}",
                    reason="policy_disabled",
                    severity=AlertSeverity.CRITICAL,
                    title="Database disconnected",
                    kind="state",
                    context={"store": "operational_store" if store is op_store else "log_store"},
                )
    if log_store and db_policy.enabled:
        _report_in_background(
            alert_on_transition(
                key=f"db_disconnect:{log_status.get('backend', 'log')}_log",
                breached=log_status["status"] == "error",
                severity=AlertSeverity.CRITICAL,
                title="Database disconnected",
                context=lambda: {
                    "db_kind": log_status.get("backend", "log"),
                    "store": "log_store",
                    "error": (log_error or "health_check returned False")[:500],
                },
                cooldown_sec=db_policy.cooldown_sec,
                kind="state",
            )
        )

    return result


async def _cached_store_health(op_store: Any, log_store: Any) -> dict[str, Any]:
    """:func:`_test_store_health` for the health endpoints: shared for a moment, run once at a time.

    The alert transitions it reports are evaluated by the probe itself, so they
    fire once per probe rather than once per caller. Each caller gets its own
    copy of the result.
    """
    result = await _HEALTH_PROBES.get(
        (op_store, log_store), lambda: _test_store_health(op_store, log_store)
    )
    return copy.deepcopy(result)


@router.get("/")
async def root() -> dict[str, Any]:
    """Root endpoint showing API information and static metadata."""
    return {
        "message": "OpenRouter-Compatible API Server",
        "version": "2.0.0",
        "features": [
            "Load balancing",
            "Automatic fallback",
            "Database logging",
        ],
        "endpoints": {
            "/v1/chat/completions": "Chat completions endpoint",
            "/completion": "Single-shot completion endpoint (alias)",
            "/models": "List available models (OpenRouter schema)",
            "/v1/models": "List available models",
            "/openrouter/models": "OpenRouter format models list",
            "/routing": "Show routing configuration",
            "/health": "Health check",
        },
    }


def _database_failed_at_startup(store_health: dict[str, Any]) -> bool:
    """Whether no store was built although this deployment wants a database.

    A deployment that asked for no database is healthy without one. One whose
    database failed to come up at startup reaches the identical state --
    :func:`_test_store_health` cannot tell them apart -- and reporting it
    healthy or ready is how an outage looks fine to a load balancer.
    """
    return not store_health["database_configured"] and database_enabled()


def _for_caller(body: dict[str, Any], admin: bool) -> dict[str, Any]:
    """*body* for an administrator; for anyone else, only its ``status``.

    The liveness and readiness probes are anonymous, and what they need is the
    status code and ``status``. The rest names this process (``instance``), the
    number of routes and how the stores are built (``postgres``, an in-memory
    cache): an outline of the deployment that only an administrator
    (:func:`_admin_caller`) is shown. ``admin`` counts only when it is ``True``,
    so a direct call that leaves out the dependency gets the public answer.
    """
    if admin is True:
        return body
    return {"status": body["status"]}


@router.get("/health")
async def health(
    response: Response,
    router_exec=Depends(get_router),
    op_store=Depends(get_operational_store),
    log_store=Depends(get_log_store),
    admin: bool = Depends(_admin_caller),
) -> dict[str, Any]:
    """Liveness check endpoint with active database connection test.

    Returns 200 when at least one configured store is reachable; surfaces
    ``status: "degraded"`` in the body when a configured store is down but
    the service can still serve traffic. Returns 503 only when every
    configured store is unreachable (full DB outage).

    The 200-with-degraded-body shape is intentional: the Docker
    HEALTHCHECK in Dockerfile.backend uses ``curl -f /health`` and the
    frontend's docker-compose ``depends_on.backend.condition:
    service_healthy`` would tear down healthy backends on transient
    log_store hiccups if we returned 503 for partial degradation. Strict
    readiness consumers should use ``/health/ready`` instead, which does
    AND-logic and returns 503 unless every configured store is up.

    The store probe behind it is shared: one probe answers every caller for
    :data:`HEALTH_PROBE_TTL_SEC`, and callers arriving while it runs wait for
    it rather than starting their own.

    Anyone is answered ``{"status": ...}`` with the status code; only an
    administrator is also shown the reason, this process's ``instance``, the
    route count and each store's state (:func:`_for_caller`).
    """
    body = await _health_body(response, router_exec, op_store, log_store)
    return _for_caller(body, admin)


async def _health_body(
    response: Response, router_exec: Any, op_store: Any, log_store: Any
) -> dict[str, Any]:
    """The full ``/health`` answer, setting the status code on *response*."""
    routes_count = sum(_route_is_published(route) for route in router_exec.routes.values())

    store_health = await _cached_store_health(op_store, log_store)
    db_connected = store_health["healthy"]

    if not store_health["database_configured"]:
        # Checked before `db_connected` because _test_store_health reports an
        # unconfigured database as healthy; reading `healthy` first made this
        # branch unreachable and claimed a connected database that never
        # existed.
        if _database_failed_at_startup(store_health):
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
            return {
                "status": "unhealthy",
                "reason": "database_unavailable_at_startup",
                "routes_configured": routes_count,
                "instance": restart.INSTANCE_ID,
                "database_configured": True,
                "database_connected": False,
            }
        return {
            "status": "healthy",
            "routes_configured": routes_count,
            "instance": restart.INSTANCE_ID,
            "database_configured": False,
            "database_connected": False,
        }

    if not db_connected:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {
            "status": "unhealthy",
            "reason": "database_disconnected",
            "routes_configured": routes_count,
            "instance": restart.INSTANCE_ID,
            "database_configured": True,
            "database_connected": False,
            "stores": {
                "operational_store": store_health["operational_store"],
                "log_store": store_health["log_store"],
            },
        }

    # At least one store is up. If any configured store is down, surface
    # `degraded` in the body without flipping the status code.
    body_status = "healthy" if store_health["all_healthy"] else "degraded"
    return {
        "status": body_status,
        "routes_configured": routes_count,
        "instance": restart.INSTANCE_ID,
        "database_configured": True,
        "database_connected": True,
        "stores": {
            "operational_store": store_health["operational_store"],
            "log_store": store_health["log_store"],
        },
    }


@router.get("/health/ready")
async def health_ready(
    request: Request,
    response: Response,
    op_store=Depends(get_operational_store),
    log_store=Depends(get_log_store),
    admin: bool = Depends(_admin_caller),
) -> dict[str, Any]:
    """Strict readiness probe: every configured store must be reachable.

    Returns 200 only when all configured stores pass health_check();
    returns 503 if any configured store is unreachable. Intended for
    alertmanager / kubelet readiness consumers that want to drain the
    instance from a load balancer on partial-DB degradation. Distinct
    from ``/health`` (liveness), which stays 200 with ``status:
    "degraded"`` to avoid container restart loops.

    Like ``/health``, anyone is answered ``{"status": ...}``; an administrator
    is also shown the reason and the stores (:func:`_for_caller`).
    """
    return _for_caller(await _ready_body(request, response, op_store, log_store), admin)


async def _ready_body(
    request: Request, response: Response, op_store: Any, log_store: Any
) -> dict[str, Any]:
    """The full ``/health/ready`` answer, setting the status code on *response*."""
    # A process handing its traffic to another one (serving/servers/handoff.py)
    # still serves what reaches it, but should be given nothing more.
    if handoff.HANDOFF.state is not handoff.State.SERVING:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "not_ready", "reason": handoff.HANDOFF.state.value}

    # Membership gates readiness only while it gates identity: with the master
    # TRUST_PROXY_HEADERS switch off, discovery is skipped and identities stay
    # unknown, so the store checks below decide alone.
    if proxy_discovery_required(get_settings()) and not proxy_discovery_ready(request):
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "not_ready", "reason": "proxy_discovery_unavailable"}

    # The probe /health shares: at most HEALTH_PROBE_TTL_SEC old.
    store_health = await _cached_store_health(op_store, log_store)

    if _database_failed_at_startup(store_health):
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "not_ready", "reason": "database_unavailable_at_startup"}

    if store_health["all_healthy"]:
        return {
            "status": "ready",
            "database_configured": store_health["database_configured"],
            "stores": {
                "operational_store": store_health["operational_store"],
                "log_store": store_health["log_store"],
            },
        }

    response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return {
        "status": "not_ready",
        "reason": "store_degraded",
        "database_configured": store_health["database_configured"],
        "stores": {
            "operational_store": store_health["operational_store"],
            "log_store": store_health["log_store"],
        },
    }


@router.get("/health/deep")
async def deep_health(
    response: Response,
    router_exec=Depends(get_router),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
    log_store=Depends(get_log_store),
    admin: bool = Depends(_admin_caller),
) -> dict[str, Any]:
    """Deep health check with provider/circuit info.

    Performs active database connection test and returns detailed system status.
    Anyone may ask; only an administrator (:func:`_admin_caller`) is shown each
    excluded route's upstream ``base_url``. ``admin`` counts only when it is
    ``True``, so a direct call that leaves out the dependency gets the public
    answer.
    """
    routes_count = sum(_route_is_published(route) for route in router_exec.routes.values())

    # The probe /health shares: at most HEALTH_PROBE_TTL_SEC old.
    store_health = await _cached_store_health(op_store, log_store)
    db_connected = store_health["healthy"] and not _database_failed_at_startup(store_health)

    provider_status = (
        router_exec.get_provider_status() if hasattr(router_exec, "get_provider_status") else {}
    )

    overall = "healthy"
    if not db_connected:
        overall = "unhealthy"
    else:
        for _p, s in provider_status.items():
            if _endpoint_is_degraded(s):
                overall = "degraded"
                break

    if overall == "unhealthy":
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    # Routes automatic selection can never pick, with the mechanism that
    # zeroed each one. Reported alongside `providers` rather than folded into
    # it because the exclusion is per (model, endpoint) -- one endpoint can be
    # live for one model and overridden to zero for another -- and because the
    # remediation differs per cause. Deliberately does NOT feed `overall`: an
    # operator zeroing a route is a decision, not an outage, and degrading the
    # deployment's health on it would page for a working gateway.
    route_exclusions = (
        router_exec.get_route_exclusions() if hasattr(router_exec, "get_route_exclusions") else []
    )
    if admin is not True:
        route_exclusions = [_without_addresses(fact) for fact in route_exclusions]

    # Live configuration groups, alerting first among them. Like the route
    # exclusions, deliberately not part of `overall`: a group that failed to
    # apply keeps its previous state, and alerting is degradable -- its own
    # state says so, without taking inference out of a load balancer.
    from serving.config import live

    config_groups = {
        name: {
            "state": group.status.state,
            "reconciled_revision": group.status.reconciled_revision,
            "error_code": group.status.error_code,
        }
        for name, group in live.COORDINATOR.groups.items()
    }

    return {
        "status": overall,
        "routes_configured": routes_count,
        "database_connected": db_connected,
        "stores": {
            "operational_store": store_health["operational_store"],
            "log_store": store_health["log_store"],
        },
        "providers": provider_status,
        "route_exclusions": route_exclusions,
        "config_groups": config_groups,
        "spend_accounting": _spend_accounting(admin is True),
    }


def _spend_accounting(admin: bool) -> dict[str, Any]:
    """The spend accounting mode this process runs in and, for an administrator, its numbers.

    In the shared mode each ledger of this process reports what it observed
    since it started and what it holds
    (:meth:`serving.shared_spend.ledger.SharedSpendLedger.stats`): admission
    latency and outcomes, what is held and for how long, how settlements are
    going, and its last hourly survey of what every process holds. They name
    no account, but they are operating figures, so only an administrator is
    shown them. Like the route exclusions, they do not feed ``status``: a
    stalled settlement is alerted on its own and is not a reason to take a
    serving gateway out of a load balancer.
    """
    from serving.shared_spend import ledger as shared_ledger, mode as spend_mode

    report: dict[str, Any] = {"mode": spend_mode.current()}
    if admin and spend_mode.is_shared():
        report["ledgers"] = [ledger.stats() for ledger in shared_ledger.all_ledgers()]
    return report


@router.get("/health/model-activity")
async def model_activity(
    window: int = Query(default=10, ge=1, le=60),
    user_ctx: dict[str, Any] | None = Depends(optional_verify_api_key),
    log_store=Depends(get_log_store),
) -> dict[str, Any]:
    """Per-model, per-provider traffic activity over a recent window.

    Internal+ endpoint used by the prober to decide whether to skip
    synthetic probes when real user traffic provides sufficient signal.
    Requires USER_AUTH_ENABLED=1 — always returns 403 in auth-disabled
    deployments to prevent unintentional exposure of traffic stats.
    """
    if not is_user_auth_enabled():
        raise HTTPException(status_code=403, detail="Requires USER_AUTH_ENABLED=1")

    user_role = (user_ctx or {}).get("role", "free")
    if not user_ctx or not has_role(user_role, "internal"):
        raise HTTPException(status_code=403, detail="Internal access required")
    if not log_store:
        raise HTTPException(status_code=503, detail="Database not available")
    routes = await log_store.get_model_activity(window_minutes=window)
    return {"window_minutes": window, "routes": routes}


@router.get("/routing")
async def get_routing(
    router_exec=Depends(get_router),
    services=Depends(get_services),
    admin: bool = Depends(_admin_caller),
) -> dict[str, Any]:
    """Show current routing configuration and manager status if present.

    Anyone sees each published route's provider and weight. Only an
    administrator (:func:`_admin_caller`) also sees its upstream ``base_url``
    and the routing file's probe results, which are keyed by endpoint URL;
    ``GET /admin/routing`` adds the unpublished routes.
    """
    show_addresses = admin is True
    routing_info: dict[str, Any] = {}
    for model_id, route in router_exec.routes.items():
        if not _route_is_published(route):
            continue
        entries: list[dict[str, Any]] = []
        for adapter, weight in route.adapters:
            entry: dict[str, Any] = {"provider": adapter.config.provider}
            if show_addresses:
                entry["base_url"] = adapter.config.base_url
            entry["weight"] = f"{weight * 100:.0f}%"
            entries.append(entry)
        routing_info[model_id] = entries

    response: dict[str, Any] = {
        "routes": routing_info,
        "description": "Weight distribution for each model. Requests are randomly distributed based on weights.",
    }

    if services.routing_manager:
        manager_status = services.routing_manager.get_status()
        if not show_addresses:
            # Its probe results are keyed by each local endpoint's URL.
            manager_status = {
                key: value for key, value in manager_status.items() if key != "endpoint_health"
            }
        response["manager_status"] = manager_status

    return response
