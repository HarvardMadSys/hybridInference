"""Admin router package.

Aggregates domain-focused sub-routers (alerts, analytics,
api_keys, auth_blocks, batch, broadcast, config, email_test, experiments, export, lab_machines,
login_events, metrics, model_concurrency, model_queue, model_visibility, nimbus, offload_routes, openinfra,
providers, settings, signup_domains, site_updates, stats, system, upstream_concurrency,
usage_insights, user_portraits, user_tags, users) into a single ``router`` exported at this level.
Callers use
``from serving.servers.routers import admin`` unchanged.
"""

from fastapi import APIRouter

from serving.servers.routers.admin import (
    alert_history,
    alerts,
    analytics,
    api_keys,
    auth_blocks,
    batch,
    broadcast,
    config,
    config_backup,
    email_test,
    experiments,
    export,
    lab_machines,
    login_events,
    metrics,
    model_concurrency,
    model_queue,
    model_visibility,
    nimbus,
    offload_routes,
    openinfra,
    organization_pages,
    organizations,
    provider_definitions,
    provider_keys,
    provider_routes,
    providers,
    quota,
    routing_weights,
    settings,
    signup_domains,
    site_updates,
    stats,
    system,
    upstream_concurrency,
    usage_insights,
    user_portraits,
    user_projects,
    user_tags,
    users,
)

try:
    from serving.servers.routers.admin import routewise
except ImportError:  # RouteWise absent from a partial install
    routewise = None

from serving.servers.routers.admin.metrics import _decode_throughput_tps

router = APIRouter()
router.include_router(alert_history.router)
router.include_router(alerts.router)
router.include_router(analytics.router)
router.include_router(api_keys.router)
router.include_router(auth_blocks.router)
router.include_router(batch.router)
router.include_router(broadcast.router)
router.include_router(config.router)
router.include_router(config_backup.router)
router.include_router(email_test.router)
router.include_router(experiments.router)
router.include_router(export.router)
router.include_router(lab_machines.router)
router.include_router(login_events.router)
router.include_router(metrics.router)
router.include_router(model_concurrency.router)
router.include_router(model_queue.router)
router.include_router(model_visibility.router)
router.include_router(nimbus.router)
router.include_router(offload_routes.router)
router.include_router(organizations.router)
router.include_router(openinfra.router)
router.include_router(organization_pages.router)
router.include_router(provider_definitions.router)
router.include_router(provider_keys.router)
router.include_router(provider_routes.router)
router.include_router(providers.router)
router.include_router(quota.router)
if routewise is not None:
    router.include_router(routewise.router)
router.include_router(routing_weights.router)
router.include_router(settings.router)
router.include_router(signup_domains.router)
router.include_router(site_updates.router)
router.include_router(stats.router)
router.include_router(system.router)
router.include_router(upstream_concurrency.router)
router.include_router(usage_insights.router)
router.include_router(user_portraits.router)
router.include_router(users.router)
router.include_router(user_projects.router)
router.include_router(user_tags.router)

__all__ = ["_decode_throughput_tps", "router"]
