"""FastAPI application factory and configuration."""

from __future__ import annotations

import gc
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI

from ..config.settings import get_settings
from ..utils.logging import attach_quiet_access_filter
from ..utils.tokens import start_encoding_loader, stop_encoding_loader
from . import allocator, bootstrap, restart
from .handoff import HandoffMiddleware
from .idle_connection import install_idle_connection_timeout
from .middleware.body_limit import RequestBodyLimitMiddleware
from .middleware.body_unicode import RequestBodyUnicodeMiddleware
from .middleware.cors import SettingsCORSMiddleware
from .middleware.error import FallbackErrorMiddleware, install_error_handlers
from .middleware.exception_handler import install_exception_handlers
from .middleware.proxy_trust import KubernetesProxyTrustMiddleware
from .middleware.request_id import RequestIdMiddleware
from .middleware.request_log import RequestLogMiddleware
from .middleware.security_headers import NoSniffMiddleware
from .middleware.timeout import TimeoutMiddleware
from .middleware.trailing_slash import TrailingSlashRedirectMiddleware
from .routers import (
    admin,
    agent_grants,
    alert_history_ingest,
    anthropic_messages,
    application_accounts,
    auth_routes,
    batch_console,
    batch_console_create,
    batches,
    billing,
    compat,
    completions,
    embeddings,
    files,
    handoff,
    health,
    identity,
    internal,
    internal_lookups,
    key_authorization,
    models,
    openinfra,
    organization,
    playground,
    playground_mcp,
    projects,
    public_stats,
    qdrant_proxy,
    rag,
    responses,
    retired_message_batches,
    setup,
    site_config,
    site_updates,
    sso_routes,
    two_factor_routes,
    user_routes,
)

if TYPE_CHECKING:
    from .deps import AppServices


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage application lifecycle - initialize and cleanup resources."""
    # Attach after uvicorn's own logging setup, which would otherwise wipe filters
    # added at import time. LOG_LEVEL=DEBUG disables suppression.
    attach_quiet_access_filter()
    # Before the first request body: a large buffer is unmapped when freed
    # instead of growing the heap for good (serving/servers/allocator.py).
    allocator.pin_mmap_threshold()
    # Before bootstrap starts the latency probes, whose first timings would
    # otherwise include this work.
    _compile_routes(app)
    # The modules, schemas and routes loaded by now, about half a million objects, live
    # as long as the process. Every full collection would walk all of them again on the
    # event loop, and no request or stream moves meanwhile. The services come after
    # this: a router that Admin replaces needs the collector, and its probe limit
    # counts until it is freed.
    gc.collect()
    gc.freeze()
    # Before anything that estimates tokens on the event loop, RouteWise's
    # probes among them; nothing waits for it, readiness included.
    start_encoding_loader()

    # Loads dotenv and the database-backed configuration, then refuses to start
    # without the authentication secrets, before it opens stores or starts tasks.
    try:
        services: AppServices = await bootstrap.initialize()
    except BaseException:
        gc.unfreeze()
        stop_encoding_loader()
        # Alert history starts before the producers; a startup that fails
        # after that point must not leave its writer running.
        from ..observability.alert_history.runtime import stop_runtime

        await stop_runtime()
        raise
    app.state.services = services  # type: ignore[attr-defined]
    try:
        # Bootstrap loads the configured extensions. Only now is the complete
        # set of optional routes known.
        from serving.analytics.site_reports import install_report_routes

        install_report_routes(app)
        # The batch worker reads services off this app (as the routes do), so it
        # starts only once the services are reachable from the app.
        bootstrap.start_batch_scheduler(app, services)

        import logging as _logging

        _sec_logger = _logging.getLogger(__name__)
        if not get_settings().admin_token:
            _sec_logger.warning("admin_token is empty — legacy admin-token access is disabled")

        async with rag.docs_mcp_transport(app):
            # Again for any route added during startup; costs nothing without one.
            _compile_routes(app)
            yield
    finally:
        gc.unfreeze()
        try:
            await bootstrap.shutdown(services)
        finally:
            stop_encoding_loader()
            if restart.restart_requested():
                # An administrator asked for this shutdown; exit non-zero so the
                # supervisor starts the process again.
                restart.exit_for_restart()


def _compile_routes(app: FastAPI) -> None:
    """Compile every included route now, not while the first request waits.

    FastAPI compiles a router's routes when a request is first matched against
    it, on the event loop: about a second for the whole table, during which no
    other request or stream of a freshly deployed process moves.
    """
    scope: dict[str, Any] = {
        "type": "http",
        "method": "GET",
        "path": "/.no-such-route",
        "root_path": "",
        "headers": [],
    }
    for route in app.router.routes:
        route.matches(scope)


#: CORS options besides the origins. ``ETag`` is exposed because a console
#: served from another origin reads it to tell a configuration version conflict
#: (409 with the version now stored) from any other 409; a browser hides every
#: response header CORS does not expose.
CORS_OPTIONS: dict[str, Any] = {
    "allow_credentials": True,
    "allow_methods": ["*"],
    "allow_headers": ["*"],
    "expose_headers": ["ETag"],
}


def create_app() -> FastAPI:
    """Create and configure a FastAPI app instance with modular routers."""
    # Before any connection is accepted. Uvicorn's keep-alive timer stops at
    # the first byte of a request and does not resume until the response
    # completes, so a client that goes quiet mid-request would hold the socket.
    install_idle_connection_timeout()
    app = FastAPI(
        title="OpenRouter-Compatible API Server",
        description="Unified API server supporting VLLM, DeepSeek, Gemini models",
        version="2.0.0",
        lifespan=lifespan,
    )

    # A request body that holds a lone surrogate, text no UTF-8 can encode, is
    # refused with 400 before a route has all of it, except on the routes that
    # check their own bodies (the batch routes and the alert-history ingest).
    # Registered first, so it is the innermost middleware: it judges only a
    # body the limit below let through. It reads no more of a body than the
    # route does and never touches a response it did not write, so streams are
    # unaffected.
    app.add_middleware(RequestBodyUnicodeMiddleware)

    # Request body limit (REQUEST_MAX_BODY_MB): registered next, inside every
    # middleware but the one above. Its 413 then passes out through CORS, which
    # a browser needs to read it, and through the request-id and request-log
    # middlewares like any other response, as does the 400 above. It never
    # buffers a body or touches a response it did not write, so streams are
    # unaffected.
    app.add_middleware(RequestBodyLimitMiddleware)

    # A trailing slash on /v1 and /anthropic gets the console's bare-path 308
    # instead of Starlette's absolute 307: outside the body limit, as the
    # console redirects before reading a body, and inside CORS.
    app.add_middleware(TrailingSlashRedirectMiddleware)

    # CORS: use specific origins when credentials are enabled. The origins are
    # read per request (CORS_ALLOWED_ORIGINS is database-backed).
    app.add_middleware(SettingsCORSMiddleware, **CORS_OPTIONS)

    # Request ID, timeout, and request log middlewares
    app.add_middleware(TimeoutMiddleware)
    app.add_middleware(RequestLogMiddleware)
    app.add_middleware(KubernetesProxyTrustMiddleware)
    app.add_middleware(FallbackErrorMiddleware)
    app.add_middleware(RequestIdMiddleware)

    # Counts every request for a release handoff, from before anything else
    # runs for it to after its body has closed, and refuses requests once the
    # process is sealed (serving/servers/handoff.py). Pure ASGI: it touches the
    # response start only. Inside NoSniff, so its own refusal gets that header.
    app.add_middleware(HandoffMiddleware)

    # Outermost, so every response gets it, error answers included. It only
    # adds a header to the response start; bodies, streams too, pass untouched.
    app.add_middleware(NoSniffMiddleware)

    # Error handlers
    install_error_handlers(app)

    # Domain exception handlers (for business logic errors)
    install_exception_handlers(app)

    # Routers
    app.include_router(health.router)
    app.include_router(handoff.router)
    app.include_router(models.router)
    app.include_router(completions.router)
    app.include_router(embeddings.router)
    app.include_router(batches.router)
    app.include_router(retired_message_batches.router)
    app.include_router(files.router)
    app.include_router(batch_console.router)
    app.include_router(batch_console_create.router)
    app.include_router(rag.router)
    app.include_router(responses.router)
    app.include_router(anthropic_messages.router)
    app.include_router(qdrant_proxy.router)
    app.include_router(site_config.router)
    app.include_router(site_updates.router)
    app.include_router(public_stats.router)
    app.include_router(openinfra.router)
    app.include_router(compat.router)
    app.include_router(billing.router)
    app.include_router(admin.router)
    app.include_router(auth_routes.router)
    app.include_router(sso_routes.router)
    app.include_router(two_factor_routes.router)
    app.include_router(setup.router)
    app.include_router(user_routes.router)
    app.include_router(projects.router)
    app.include_router(organization.router)
    app.include_router(internal.router)
    app.include_router(playground.router)
    app.include_router(playground_mcp.router)
    app.include_router(identity.router)
    app.include_router(key_authorization.router)
    app.include_router(application_accounts.router)
    app.include_router(agent_grants.router)
    app.include_router(internal_lookups.router)
    app.include_router(alert_history_ingest.router)

    # Override HTTPException handler to emit Anthropic-format errors on
    # /v1/messages and /anthropic/... paths (must register after install_error_handlers).
    # Register on the Starlette base class, not just fastapi.HTTPException: router
    # 404/405 (unimplemented surface an Anthropic client probes -- GET /v1/messages,
    # /v1/messages/batches, ...) are raised as starlette.exceptions.HTTPException,
    # and Starlette's handler lookup walks the raised type's MRO, so a handler keyed
    # only on the fastapi subclass would never match those. The subclass registration
    # is kept for explicitness (fastapi.HTTPException is a subclass, so the base
    # registration already covers it).
    from fastapi import HTTPException as _HTTPException
    from starlette.exceptions import HTTPException as _StarletteHTTPException

    app.add_exception_handler(
        _StarletteHTTPException,
        anthropic_messages.anthropic_aware_http_exception_handler,
    )
    app.add_exception_handler(
        _HTTPException,
        anthropic_messages.anthropic_aware_http_exception_handler,
    )

    # Override FastAPI's own RequestValidationError handler, which it installs
    # in FastAPI.__init__ and which answers a schema mismatch with
    # {"detail": exc.errors()} -- a body that echoes the caller's submitted
    # ``input`` back at them (a password or an API key, on the auth and admin
    # routers). Same 422 status; the replacement publishes the ``loc`` field
    # names, which tell a client what to fix, and drops ``input``, which only
    # tells them what they already sent. Full detail to the log. Registered here
    # for the same reason as the pair above: last registration wins, and this
    # one has to be the last.
    from fastapi.exceptions import RequestValidationError as _RequestValidationError

    app.add_exception_handler(
        _RequestValidationError,
        anthropic_messages.anthropic_aware_validation_exception_handler,
    )

    return app


app = create_app()
