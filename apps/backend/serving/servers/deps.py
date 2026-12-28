"""FastAPI dependency helpers for application services.

This module exposes small dependency functions that retrieve shared services
from ``app.state``. Keeping these helpers thin makes route handlers easy to
test and avoids hidden global state.
"""

from __future__ import annotations

import contextlib
import inspect
import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import jwt
from fastapi import Depends, Header, HTTPException, Request

from serving import organizations
from serving.audit import AuditActor
from serving.auth.browser_sessions import email_verification_required, identity_unverified
from serving.auth.two_factor import admin_two_factor_required, require_session_two_factor
from serving.config.settings import get_settings
from serving.config.site_identity import get_site_identity
from serving.routing_runtime.refresh import (
    model_router_transition_lock as _runtime_model_router_transition_lock,
)
from serving.user_tags import tag_context
from serving.utils import shared_secrets
from serving.utils.bearer import bearer_token
from serving.utils.logging import get_logger
from serving.utils.request_ip import get_client_ip

logger = get_logger(__name__)


# Raised when user auth is on and there is no operational store to authenticate
# against. Two different situations reach this point and they need different
# remedies, so they get different messages: a deployment that never configured
# a database (the state a first-time local run lands in) is told how to, while
# one whose database is configured but unreachable is told to look at the
# database rather than at its own settings. Both are configuration or
# environment states rather than server faults, hence 503 rather than 500.
NO_AUTH_DATABASE_DETAIL = (
    "Authentication requires a database, but none is configured. "
    "Configure Postgres (DB_ENABLED=true), or set USER_AUTH_ENABLED=false "
    "to run this gateway without user accounts."
)

AUTH_DATABASE_UNAVAILABLE_DETAIL = (
    "Authentication requires a database. This deployment has one configured, "
    "but it could not be reached at startup — check the database and the "
    "connection settings, then restart the gateway."
)


def database_enabled() -> bool:
    """Whether the deployment asked for a database at all.

    One definition, because two would drift: bootstrap decides whether to build
    the pools on this, and the messages below decide what to tell an operator
    on the same answer.
    """
    return os.getenv("DB_ENABLED", "true").lower() not in ("false", "0", "no")


def auth_database_detail() -> str:
    """Say which of the two states this is, since the remedy differs."""
    return AUTH_DATABASE_UNAVAILABLE_DETAIL if database_enabled() else NO_AUTH_DATABASE_DETAIL


if TYPE_CHECKING:
    import asyncio
    from collections.abc import Callable, Mapping

    import asyncpg

    from routing.manager import RoutingManager
    from routing.model_router_registry import ModelRouterRegistry
    from routing.routers import FixedRouter, ManagedRouter
    from serving.auto_mode import AutoMode
    from serving.batch.model_limits import BatchModelLimits
    from serving.batch.scheduler import BatchScheduler
    from serving.config.batch_routes import BatchRouteResolver
    from serving.config.disabled_providers import DisabledProviderResolver
    from serving.config.experiments import ExperimentResolver
    from serving.config.lab_machines import LabMachineResolver
    from serving.config.model_concurrency import ModelConcurrencyResolver
    from serving.config.model_visibility import ModelVisibilityResolver
    from serving.config.offload_routes import OffloadRouteResolver
    from serving.config.route_states import RouteStateResolver
    from serving.config.routewise_model_settings import RouteWiseSettingsResolver
    from serving.config.weight_overrides import WeightOverrideResolver
    from serving.experiments.runner import ExperimentRunner
    from serving.observability.alert_rules import AlertEngine
    from serving.pricing_sources.sync import PricingSyncService
    from serving.routing_runtime.bundle import LiveRoutingTable
    from serving.routing_runtime.fence import RoutingSecurityGate
    from serving.routing_runtime.reconciler import RoutingReconciler
    from serving.servers.routers.completions_cost import CostTracker, PricingLookup
    from serving.servers.routers.completions_logging import CompletionsLogger
    from serving.storage.base import LogStore, OperationalStore
    from serving.storage.batch_file_store import BatchFileStore
    from serving.storage.batch_store import BatchStore
    from serving.storage.batch_webhook_store import BatchWebhookStore
    from serving.storage.experiment_store import ExperimentStore
    from serving.storage.pools import DatabasePools
    from serving.storage.responses_store import ResponseStore

    from .concurrency import UserConcurrencyLimiter


@dataclass
class AppServices:
    """Typed container for application-wide services.

    Using a dataclass improves discoverability and avoids fragile string keys
    when accessing ``app.state``.
    """

    router: FixedRouter
    embedding_adapters: dict[str, Any] | None = None
    db_pools: DatabasePools | None = None
    operational_store: OperationalStore | None = None
    log_store: LogStore | None = None
    routing_manager: RoutingManager | None = None
    model_router_registry: ModelRouterRegistry | None = None
    managed_routers: list[ManagedRouter] = field(default_factory=list)
    model_router_transition_locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    model_visibility_resolver: ModelVisibilityResolver | None = None
    model_concurrency_resolver: ModelConcurrencyResolver | None = None
    weight_override_resolver: WeightOverrideResolver | None = None
    routewise_settings_resolver: RouteWiseSettingsResolver | None = None
    disabled_provider_resolver: DisabledProviderResolver | None = None
    route_state_resolver: RouteStateResolver | None = None
    offload_route_resolver: OffloadRouteResolver | None = None
    # Experiments (serving/config/experiments.py) and their results
    # (serving/storage/experiment_store.py); both absent without a database.
    experiment_resolver: ExperimentResolver | None = None
    experiment_store: ExperimentStore | None = None
    # The experiments' shadows of this process's sampled requests
    # (serving/experiments/), started once the services are built; absent
    # without a database.
    experiment_runner: ExperimentRunner | None = None
    batch_route_resolver: BatchRouteResolver | None = None
    # The lab machine switches lab routes need for batch work (also held by
    # ``batch_route_resolver``, which applies them).
    lab_machine_resolver: LabMachineResolver | None = None
    user_concurrency_limiter: UserConcurrencyLimiter | None = None
    alert_engine: AlertEngine | None = None
    runtime_settings: Any | None = None
    completions_logger: CompletionsLogger | None = None
    pricing_lookup: PricingLookup | None = None
    pricing_sync: PricingSyncService | None = None
    cost_tracker: CostTracker | None = None
    responses_store: ResponseStore | None = None
    # The ``auto:`` section of models.yaml, when it loaded cleanly. Served only
    # while the ``auto_mode_enabled`` runtime setting is on (serving/auto_mode.py).
    auto_mode: AutoMode | None = None
    # Batch inference (serving/batch/): the job store, the per-model caps an
    # administrator sets on it, and the in-process worker draining it. All
    # three are absent without a database, where /v1/batches answers 404.
    batch_store: BatchStore | None = None
    batch_model_limits: BatchModelLimits | None = None
    batch_scheduler: BatchScheduler | None = None
    # Batch input/output files and webhooks, over the batch store's pool.
    batch_file_store: BatchFileStore | None = None
    batch_webhook_store: BatchWebhookStore | None = None
    experiment_refresh_task: Any | None = None
    lab_machine_refresh_task: Any | None = None
    batch_route_refresh_task: Any | None = None
    nimbus_refresh_task: Any | None = None
    routing_sync: Any | None = None
    live_routing_table: LiveRoutingTable = field(default=None)  # type: ignore[assignment]
    routing_reconciler: RoutingReconciler = field(default=None)  # type: ignore[assignment]
    # Models whose stored routes start could not build for a fault that can pass;
    # the routing refresh (``routing_sync``) takes them and tries them again.
    routing_retry_models: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        from routing.routers import FixedRouter
        from serving.routing_runtime.bundle import LiveRoutingTable
        from serving.routing_runtime.fence import RoutingSecurityGate
        from serving.routing_runtime.reconciler import RoutingReconciler

        if self.live_routing_table is None:
            existing_gate = (
                self.router.dispatch_gate if isinstance(self.router, FixedRouter) else None
            )
            gate = (
                existing_gate
                if isinstance(existing_gate, RoutingSecurityGate)
                else RoutingSecurityGate()
            )
            self.live_routing_table = LiveRoutingTable(security_gate=gate)
        if self.routing_reconciler is None:
            self.routing_reconciler = RoutingReconciler(
                self,
                live_table=self.live_routing_table,
                seed=False,
            )
        if isinstance(self.router, FixedRouter):
            self.router.dispatch_gate = self.live_routing_table.security_gate
        if self.routewise_settings_resolver is not None and hasattr(
            self.routewise_settings_resolver, "attach_live_table"
        ):
            existing_table = getattr(self.routewise_settings_resolver, "_live_table", None)
            if existing_table is None:
                self.routewise_settings_resolver.attach_live_table(
                    self.live_routing_table,
                    app_services=self,
                )
            elif getattr(self.routewise_settings_resolver, "_app_services", None) is None:
                self.routewise_settings_resolver.attach_live_table(
                    existing_table,
                    app_services=self,
                )

    @property
    def security_gate(self) -> RoutingSecurityGate:
        """Return the process-wide outbound security gate owned by ``live_routing_table``."""
        return self.live_routing_table.security_gate


def model_router_transition_lock(
    services: AppServices,
    canonical_model_id: str,
) -> asyncio.Lock:
    """Return the process-local mutation lock for one canonical model."""
    return _runtime_model_router_transition_lock(services, canonical_model_id)


async def get_services(request: Request) -> AppServices:
    """Return the shared services object from the application state."""
    return request.app.state.services  # type: ignore[attr-defined]


async def resolve_dependency(request: Request, dep: Callable[..., Any]) -> Any:
    """Resolve a request-taking FastAPI dependency, honoring ``app.dependency_overrides``."""
    overrides = getattr(getattr(request, "app", None), "dependency_overrides", None)
    override = overrides.get(dep) if overrides else None
    if override is None:
        return await dep(request)
    sig = inspect.signature(override)
    if not sig.parameters or all(
        param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        for param in sig.parameters.values()
    ):
        result = override()
        return await result if inspect.isawaitable(result) else result
    from fastapi.dependencies.utils import get_dependant, solve_dependencies

    dependant = get_dependant(path=request.url.path, call=override)
    async_exit_stack = request.scope.get("fastapi_inner_astack")
    if async_exit_stack is None:
        async with contextlib.AsyncExitStack() as stack:
            solved = await solve_dependencies(
                request=request,
                dependant=dependant,
                dependency_overrides_provider=request.app,
                async_exit_stack=stack,
                embed_body_fields=False,
            )
            result = override(**solved.values)
            return await result if inspect.isawaitable(result) else result
    solved = await solve_dependencies(
        request=request,
        dependant=dependant,
        dependency_overrides_provider=request.app,
        async_exit_stack=async_exit_stack,
        embed_body_fields=False,
    )
    result = override(**solved.values)
    return await result if inspect.isawaitable(result) else result


async def _services_for_request(request: Request) -> AppServices:
    """Return ``AppServices`` for *request*, honoring ``get_services`` overrides."""
    overrides = getattr(getattr(request, "app", None), "dependency_overrides", None)
    if overrides and get_services in overrides:
        return await resolve_dependency(request, get_services)
    return request.app.state.services  # type: ignore[attr-defined]


async def get_router(request: Request) -> FixedRouter:
    """Dependency to obtain the FixedRouter."""
    return (await _services_for_request(request)).router


async def get_embedding_adapters(
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    """Dependency to obtain the embedding adapters dict."""
    from serving.routing_runtime.view import resolve_active_live_routing_table

    if resolve_active_live_routing_table(services, getattr(services, "router", None)) is not None:
        return {}
    return services.embedding_adapters or {}


async def get_db_pool(
    services: AppServices = Depends(get_services),
) -> asyncpg.Pool | None:
    """Return the general pool, leaving each route's no-database response intact."""
    return services.db_pools.pool if services.db_pools is not None else None


async def get_operational_store(request: Request) -> OperationalStore | None:
    """Dependency to obtain the operational store (if configured)."""
    return (await _services_for_request(request)).operational_store


async def get_log_store(request: Request) -> LogStore | None:
    """Dependency to obtain the log store (if configured)."""
    return (await _services_for_request(request)).log_store


async def get_response_store(
    services: AppServices = Depends(get_services),
) -> ResponseStore | None:
    """Dependency to obtain the Responses API store (if configured)."""
    return getattr(services, "responses_store", None)


async def get_batch_store(
    services: AppServices = Depends(get_services),
) -> BatchStore | None:
    """Dependency to obtain the batch job store, whatever ``BATCH_ENABLED`` says."""
    return getattr(services, "batch_store", None)


async def get_batch_file_store(
    services: AppServices = Depends(get_services),
) -> BatchFileStore | None:
    """Dependency to obtain the batch file store (if configured)."""
    return getattr(services, "batch_file_store", None)


async def get_batch_webhook_store(
    services: AppServices = Depends(get_services),
) -> BatchWebhookStore | None:
    """Dependency to obtain the batch webhook store (if configured)."""
    return getattr(services, "batch_webhook_store", None)


async def get_batch_model_limits(
    services: AppServices = Depends(get_services),
) -> BatchModelLimits | None:
    """Dependency to obtain the per-model batch concurrency caps (if configured)."""
    return getattr(services, "batch_model_limits", None)


async def get_user_concurrency_limiter(request: Request) -> UserConcurrencyLimiter | None:
    """Dependency to obtain the per-user concurrency limiter."""
    return (await _services_for_request(request)).user_concurrency_limiter


async def get_model_router_registry(
    services: AppServices = Depends(get_services),
) -> ModelRouterRegistry | None:
    """Dependency to obtain the ModelRouterRegistry (if configured)."""
    return services.model_router_registry


async def get_model_visibility_resolver(
    services: AppServices = Depends(get_services),
) -> ModelVisibilityResolver | None:
    """Dependency to obtain the ModelVisibilityResolver (if configured)."""
    return getattr(services, "model_visibility_resolver", None)


async def get_auto_mode(
    services: AppServices = Depends(get_services),
) -> AutoMode | None:
    """Dependency to obtain the loaded auto mode (if configured)."""
    return getattr(services, "auto_mode", None)


async def get_model_concurrency_resolver(request: Request) -> ModelConcurrencyResolver | None:
    """Dependency to obtain the ModelConcurrencyResolver (if configured)."""
    return getattr(await _services_for_request(request), "model_concurrency_resolver", None)


async def get_completions_logger(
    services: AppServices = Depends(get_services),
) -> CompletionsLogger:
    """Dependency to obtain the ``CompletionsLogger``.

    Lazily constructs a logger if bootstrap didn't initialize one (e.g., in
    tests that build ``AppServices`` directly without going through
    ``bootstrap.initialize``), memoizing the instance on ``services`` so
    subsequent requests reuse it. Returning a ready-to-use instance keeps
    the handler free of None checks.
    """
    if services.completions_logger is None:
        from serving.servers.routers.completions_logging import CompletionsLogger as _CL

        services.completions_logger = _CL(log_store=services.log_store)
    return services.completions_logger


async def get_pricing_lookup(
    services: AppServices = Depends(get_services),
) -> PricingLookup:
    """Dependency to obtain the shared ``PricingLookup``.

    Lazily constructs an instance if bootstrap didn't initialize one (mirrors
    the ``get_completions_logger`` pattern so tests that build
    ``AppServices`` directly stay simple).
    """
    if services.pricing_lookup is not None:
        return services.pricing_lookup
    from serving.servers.routers.completions_cost import PricingLookup as _PL

    return _PL(router=services.router, live_table=getattr(services, "live_routing_table", None))


async def get_cost_tracker(
    services: AppServices = Depends(get_services),
) -> CostTracker:
    """Dependency to obtain the shared ``CostTracker``.

    Lazily constructs an instance (with a freshly built ``PricingLookup``)
    if bootstrap didn't initialize one. The tracker tolerates
    ``op_store=None`` so the cost-math pathway still runs in tests that
    don't wire up a database.
    """
    if services.cost_tracker is not None:
        return services.cost_tracker
    from serving.servers.routers.completions_cost import (
        CostTracker as _CT,
        PricingLookup as _PL,
    )

    pricing = services.pricing_lookup or _PL(
        router=services.router, live_table=getattr(services, "live_routing_table", None)
    )
    return _CT(op_store=services.operational_store, pricing=pricing)


async def require_live_session(op_store: Any, payload: dict[str, Any]) -> None:
    """Refuse an access token whose session has ended.

    A token is good until it expires, but its session can end first: signing
    out, a password change or reset, signing out the other devices, a
    suspension or deletion all revoke or delete the ``auth_sessions`` row its
    ``sid`` names. The store answers from a cache of a few seconds that every
    such revocation in this process clears
    (:meth:`serving.storage.cache.CachedOperationalStore.session_is_live`).
    Every token this gateway mints carries a ``sid``; one without is refused.

    Raises:
        HTTPException: 401 when the session is not live; the console then
            refreshes, which fails the same way for an ended session.
    """
    sid = payload.get("sid")
    if not isinstance(sid, str) or not sid:
        raise HTTPException(status_code=401, detail="Invalid token payload.")
    if not await op_store.session_is_live(payload["sub"], sid):
        raise HTTPException(
            status_code=401,
            detail="This session has ended. Please login again.",
        )


def refuse_suspended_organization(
    organization: Mapping[str, Any] | None, *, plain: bool = False
) -> None:
    """Refuse an account that its suspended organization refuses; return for None.

    Every place that authenticates an account calls this with what its lookup
    said -- :func:`serving.organizations.suspended_in` for the row of a key
    lookup, :func:`serving.organizations.suspended_organization_of` for an
    account -- before it does anything for the account. One function, so that
    every surface gives the same answer.

    Args:
        organization: The suspended organization, or None for an account no
            suspension refuses.
        plain: Give the detail as one sentence, the form of the answer for an
            account that is not active, which the console reads. Otherwise the
            body has the organization and a code in fields a client can read.

    Raises:
        HTTPException: 403 when *organization* is not None.
    """
    if organization is None:
        return
    if plain:
        raise HTTPException(status_code=403, detail=organizations.suspended_message(organization))
    raise HTTPException(
        status_code=403,
        detail=organizations.suspended_payload(
            organization, contact_email=get_site_identity().support_email
        ),
    )


async def get_current_user(
    authorization: str | None = Header(None),
    op_store=Depends(get_operational_store),
) -> dict[str, Any]:
    """Verify JWT token and return current user context.

    This dependency is used for user dashboard endpoints that require authentication.

    Args:
        authorization: Authorization header with Bearer token.
        op_store: Operational store instance.

    Returns:
        User context dictionary with user_id, email, login_name, role, etc.
        ``email`` is None for an account created without one (the first-run
        setup administrator), whose token carries an empty ``email`` claim.

    Raises:
        HTTPException: 401 if token is missing, invalid, or expired, or its
            session has ended (see :func:`require_live_session`); 403 for an
            account that is not active, or whose organization is suspended
            (:func:`refuse_suspended_organization`).
    """
    return await _session_account(authorization, op_store, check_organization=True)


async def get_current_user_if_signed_in(
    authorization: str | None = Header(None),
    op_store=Depends(get_operational_store),
) -> dict[str, Any] | None:
    """The signed-in account, or None for a request with no ``Authorization`` header.

    For a route that also serves callers without an account. A header that is
    sent must still pass :func:`get_current_user`: an expired token is a 401 the
    console answers by refreshing it, never a silent drop to the anonymous case.
    """
    if authorization is None:
        return None
    return await get_current_user(authorization, op_store)


async def get_current_user_to_sign_out(
    authorization: str | None = Header(None),
    op_store=Depends(get_operational_store),
) -> dict[str, Any]:
    """The signed-in account, for the route that ends its session.

    :func:`get_current_user` without the check of the organization. A suspend
    of an organization ends no session, so a member is refused on every route
    and must still be able to sign out.
    """
    return await _session_account(authorization, op_store, check_organization=False)


async def _session_account(
    authorization: str | None, op_store: Any, *, check_organization: bool
) -> dict[str, Any]:
    """Verify a console token and return the context of its account."""
    from serving.utils.jwt import verify_access_token

    token = bearer_token(authorization)
    if token is None:
        raise HTTPException(
            status_code=401,
            detail="Missing authentication token. Use 'Authorization: Bearer {token}' header.",
        )

    try:
        payload = verify_access_token(token)
    except jwt.ExpiredSignatureError:
        raise HTTPException(
            status_code=401,
            detail="Token has expired. Please refresh your token or login again.",
        ) from None
    except jwt.InvalidTokenError:
        raise HTTPException(
            status_code=401,
            detail="Invalid authentication token.",
        ) from None

    # Only the subject is needed: the email and role come from the database
    # below, and an account without an email has an empty ``email`` claim.
    user_id = payload.get("sub")

    if not user_id:
        raise HTTPException(
            status_code=401,
            detail="Invalid token payload.",
        )

    # Verify user still exists and is active in database
    if not op_store:
        raise HTTPException(
            status_code=503,
            detail=auth_database_detail(),
        )

    await require_live_session(op_store, payload)

    user_row = await op_store.get_user_by_id(user_id)

    if not user_row:
        raise HTTPException(
            status_code=401,
            detail="User not found.",
        )

    if user_row["status"] != "active":
        raise HTTPException(
            status_code=403,
            detail=f"Account is {user_row['status']}. Please contact support.",
        )

    if check_organization:
        refuse_suspended_organization(
            await organizations.suspended_organization_of(op_store, user_id), plain=True
        )

    if identity_unverified(user_row, require_verification=await email_verification_required()):
        raise HTTPException(
            status_code=403,
            detail="Email not verified. Please check your email for the verification link.",
        )

    # Return user context — use DB email and role (authoritative) instead of JWT claims.
    user_role = user_row["role"] or "free"
    return {
        "user_id": user_id,
        "email": user_row["email"],
        "login_name": user_row.get("login_name"),
        "role": user_role,
        "is_admin": user_role == "admin",
        "email_verified": user_row["email_verified"],
        "phone": user_row.get("phone"),
        "phone_verified": user_row.get("phone_verified", False),
        "status": user_row["status"],
        # Per-user override of the role's concurrency cap (None: the role's).
        "max_concurrent_requests": user_row.get("max_concurrent_requests"),
        # When the account consented to research use, or None.
        "research_consent_at": user_row.get("research_consent_at"),
        # The auth session this token was issued for; ``auth_sessions.sid``.
        "sid": payload.get("sid"),
        # The account's user tags, with the concurrency cap and model
        # allowlist they set (serving.user_tags): the console's model lists
        # and its report of the cap read them.
        **tag_context(user_row),
    }


def require_role(min_role: str):
    """Dependency factory: require a minimum role level.

    Usage: ``Depends(require_role("internal"))``
    """

    async def _check(
        current_user: dict[str, Any] = Depends(get_current_user),
    ) -> dict[str, Any]:
        from serving.config.settings import has_role

        if not has_role(current_user.get("role", "free"), min_role):
            raise HTTPException(status_code=403, detail=f"Requires role '{min_role}' or higher.")
        return current_user

    return _check


#: Methods that change nothing, which is all ADMIN_TOKEN may use while the
#: deployment requires a second factor of its administrators.
_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


async def admit_admin_session(request: Request, op_store: Any, payload: dict[str, Any]) -> str:
    """Admit the admin account a session token names, or refuse it.

    The checks :func:`verify_admin_access` makes of a JWT once its signature
    is good: the session is live, and the account is active, verified and an
    admin. Each is read from the database, so it holds at the moment of the
    request, not when the token was issued. A caller that carries a session's
    ``sub`` and ``sid`` some other way -- an export download link -- makes the
    same checks with this. Records the account on the request as
    ``verify_admin_access`` does.

    Returns:
        The admin's email, or its login name when the account has no email.

    Where the deployment requires a second factor of its administrators
    (``ADMIN_TWO_FACTOR_REQUIRED``), the session must also have given a code
    from the account's authenticator, from the kind of client using it now.

    Raises:
        HTTPException: 401 for a token that names no account or an ended
            session, 403 for an account that may not act as admin, 503 when
            the database cannot be read.
        TwoFactorRequiredError: 403 when the session owes a code, or the
            account an authenticator.
    """
    user_id = payload.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token payload.")
    if not op_store:
        # DB unavailable — fail closed.  Admin endpoints require
        # authoritative role verification from the database.
        logger.warning("admin auth: DB unavailable, refusing admin access (fail-closed)")
        raise HTTPException(
            status_code=503,
            detail="Database unavailable; cannot verify admin role. Try again later.",
        )
    await require_live_session(op_store, payload)
    user_row = await op_store.get_user_by_id(user_id)
    if not user_row or user_row["status"] != "active":
        raise HTTPException(status_code=403, detail="Admin account is no longer active.")
    if identity_unverified(user_row, require_verification=await email_verification_required()):
        raise HTTPException(
            status_code=403,
            detail="Email not verified. Please verify your email to continue.",
        )
    if (user_row["role"] or "free") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required.")
    if admin_two_factor_required():
        # The role and a live session are what a copied token also has. The
        # deployment asks for what it does not: a code from the account's
        # authenticator, given in this session, from the kind of client that
        # is using it now. An administrator without an authenticator has no
        # administrator access until it adds one, which it does through its
        # own account's routes (/auth/two-factor), not through these.
        await require_session_two_factor(request, op_store, user_id, payload.get("sid"))
    request.state.admin_user_id = user_id
    request.state.admin_session_id = payload.get("sid")
    request.state.audit_actor = AuditActor.admin(user_id, get_client_ip(request))
    return user_row["email"] or user_row.get("login_name") or user_id


async def verify_admin_access(
    request: Request,
    authorization: str | None = Header(None),
    op_store=Depends(get_operational_store),
) -> str:
    """Unified admin auth: accept either JWT (admin user) or ADMIN_TOKEN.

    This dependency allows admin endpoints to be called from both the
    frontend dashboard (JWT) and scripts/legacy admin UI (ADMIN_TOKEN).
    For a JWT admin it also records the account's user id on the request,
    readable through :func:`get_admin_user_id`. Either way it records who
    was admitted as an immutable :class:`~serving.audit.AuditActor` on this
    request's state, readable through :func:`get_admin_audit_actor`: an
    ``admin`` actor with the account's stable user id, or an ``admin_token``
    actor, which has none. Request state is per request, so concurrent
    requests never see each other's actor.

    Returns:
        Admin identifier string: for JWT auth the admin's email, or its login
        name when the account has no email (the first-run setup
        administrator); for token auth the client IP. For display; audit rows
        take the actor instead.
    """
    from serving.utils.jwt import verify_access_token

    token = bearer_token(authorization)
    if token is None:
        raise HTTPException(
            status_code=401,
            detail="Missing authentication. Provide a JWT or admin token via Authorization header.",
        )

    try:
        payload = verify_access_token(token)
    except jwt.ExpiredSignatureError:
        # Signed by this gateway (PyJWT checks the signature before the
        # expiry): a console session that ran out, not a guess at the token.
        raise HTTPException(
            status_code=401,
            detail="Invalid authentication token.",
        ) from None
    except jwt.InvalidTokenError:
        pass
    else:
        return await admit_admin_session(request, op_store, payload)

    # Fall back to ADMIN_TOKEN
    admin_token = get_settings().admin_token.strip()
    if not admin_token:
        raise HTTPException(
            status_code=401,
            detail="Invalid authentication token.",
        )

    # The token is one string with no account to lock, so wrong guesses count
    # against their source as wrong API keys do, and a blocked source is
    # refused before the comparison: a right guess teaches it nothing either.
    blocked = await shared_secrets.blocked_source(request)
    if blocked is not None:
        raise HTTPException(
            status_code=429,
            detail=blocked.message,
            headers={"Retry-After": str(blocked.retry_after)},
        )

    import hmac as _hmac

    # As bytes: compare_digest refuses two str with non-ASCII characters, and
    # the header can carry any byte -- a TypeError there was a 500, not a 401.
    if not _hmac.compare_digest(token.encode(), admin_token.encode()):
        await shared_secrets.record_wrong_secret(request, "ADMIN_TOKEN")
        raise HTTPException(
            status_code=401,
            detail="Invalid authentication token.",
        )

    if admin_two_factor_required() and request.method not in _READ_METHODS:
        # The token is one fixed string with no account behind it, so nothing
        # can ask it for a second factor. Where the deployment requires one of
        # every administrator, the token reads and nothing else.
        raise HTTPException(
            status_code=403,
            detail="The admin token is read-only while ADMIN_TWO_FACTOR_REQUIRED is on. "
            "Sign in to the console as an administrator to make this change.",
        )

    client_ip = get_client_ip(request)
    request.state.audit_actor = AuditActor.admin_token(client_ip)
    return client_ip if client_ip != "unknown" else "admin-token"


def get_admin_session_id(request: Request) -> str | None:
    """Return the session of the admin account ``verify_admin_access`` admitted.

    None for an ``ADMIN_TOKEN`` caller, which signs in with no session.
    """
    return getattr(request.state, "admin_session_id", None)


def get_admin_user_id(request: Request) -> str | None:
    """Return the user id of the admin account ``verify_admin_access`` admitted.

    The identity string that dependency returns is for display; use this to
    compare against a user id (it is None for an ``ADMIN_TOKEN`` caller,
    which has no account).
    """
    return getattr(request.state, "admin_user_id", None)


def get_admin_audit_actor(
    request: Request,
    _admin: str = Depends(verify_admin_access),
) -> AuditActor:
    """Return who ``verify_admin_access`` admitted on this request, for an audit row.

    Depending on ``verify_admin_access`` makes FastAPI run it first (once per
    request, shared with the route's own dependency on it). Raises 500 rather
    than inventing an actor if that dependency did not record one, which
    only an override that bypasses it can cause.
    """
    actor = getattr(request.state, "audit_actor", None)
    if not isinstance(actor, AuditActor):
        logger.error("get_admin_audit_actor: no audit actor recorded for this admin request")
        raise HTTPException(status_code=500, detail="Admin identity was not recorded.")
    return actor


def user_audit_actor(request: Request, current_user: dict[str, Any]) -> AuditActor:
    """The ``user`` actor for an account acting on itself through its session."""
    return AuditActor.user(current_user["user_id"], get_client_ip(request))


@dataclass(frozen=True, slots=True)
class OrganizationAdmin:
    """Who a route of the organization console admitted, and the organization it acts in.

    An organization administrator, in the organization of its own membership
    (:func:`require_organization_admin`). Or, with ``for_platform``, a platform
    administrator in the organization that the path names: each route of the
    console is also served below ``/admin/organizations/{organization_id}``
    (:mod:`serving.servers.routers.admin.organization_pages`).

    Attributes:
        organization_id: The organization the caller acts in.
        organization_name: Its name, for the messages an action writes.
        user_id: The caller's account. None for the admin token, which has none.
        actor: The caller, as its audit rows record it.
        for_platform: The caller is a platform administrator, and no
            administrator of the organization.
    """

    organization_id: str
    organization_name: str
    user_id: str | None
    actor: AuditActor
    for_platform: bool = False


async def require_organization_admin(
    request: Request,
    current_user: dict[str, Any] = Depends(get_current_user),
    op_store=Depends(get_operational_store),
) -> OrganizationAdmin:
    """Admit an organization administrator, and say which organization it acts in.

    The organization is read from the caller's own membership and never from
    the request: an administrator works in one organization, its own. The role
    of platform administrator admits nobody here.

    Raises:
        HTTPException: 404 while the deployment has organizations off, 403 for
            an account that is not an organization administrator.
    """
    from serving import organizations

    organizations.require_enabled()
    membership = (
        await organizations.membership_of(op_store, current_user["user_id"]) if op_store else None
    )
    if membership is None or membership["role"] != "admin":
        raise HTTPException(status_code=403, detail="Organization administrator access required.")
    return OrganizationAdmin(
        organization_id=membership["organization_id"],
        organization_name=membership["organization_name"],
        user_id=current_user["user_id"],
        actor=user_audit_actor(request, current_user),
    )
