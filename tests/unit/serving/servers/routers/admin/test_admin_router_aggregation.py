"""Sanity test for the admin router package split.

Verifies that __init__.py correctly aggregates all sub-routers and
that no route was dropped or duplicated during the split.
"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.routing import APIRoute

from serving.servers.routers import admin


def _admin_api_routes() -> list[APIRoute]:
    """Flatten ``admin.router`` to its leaf ``APIRoute`` objects.

    FastAPI >= 0.137 includes sub-routers lazily: ``admin.router.routes`` holds
    ``_IncludedRouter`` wrappers (with no flat ``path``) rather than the
    flattened routes earlier versions produced. Recurse through each wrapper's
    ``original_router`` to recover the real routes. A loud failure here on a
    future FastAPI change is intentional — it signals this introspection needs
    revisiting rather than silently counting zero routes.
    """

    def walk(router: APIRouter):
        for route in router.routes:
            included = getattr(route, "original_router", None)
            if included is not None:
                yield from walk(included)
            elif isinstance(route, APIRoute):
                yield route

    return list(walk(admin.router))


def test_admin_module_exports_router() -> None:
    """`from serving.servers.routers import admin` exposes a single APIRouter."""
    assert hasattr(admin, "router"), "admin.router missing"
    assert isinstance(admin.router, APIRouter), "admin.router is not an APIRouter"


def test_admin_router_has_expected_route_count() -> None:
    """Snapshot route count to catch accidental loss/dup during future edits.

    Bump this number deliberately when adding/removing admin routes.
    """
    # includes role-quota, provider-key verification/probe, key min-role (db+env),
    # service accounts (create, rotate-key), organizations (with suspend, restore and delete, and the 16
    # routes of the organization console for one organization:
    # organizations/{organization_id}/overview, /members, ...)
    expected = 245
    # (incl. disable/enable/enable-env and the by-ref disable/enable pair used
    # by the quota dashboard), visibility, concurrency,
    # global + per-model routewise settings/probes/decisions, routing-weight,
    # recent-requests/clear-errors, provider-route model creation/update/delete,
    # alert-snooze GET/POST/DELETE,
    # site-updates CRUD routes (regenerate-api-key removed in #733),
    # users/turn-averages, users/ask-question-fractions, users/providers, usage-insights/analyze,
    # usage-insights/samples, usage-insights/settings GET/PUT, and the per-user + bulk users
    # automation-score routes, plus provider-observability,
    # plus provider-definitions list/verify/create/update/delete and effort preset preview,
    # plus provider availability list + disable/enable toggle,
    # plus the geo-temporal analytics endpoint,
    # plus the daily growth-rate analytics endpoint.
    # +3: batch/jobs, batch/summary and batch/jobs/{id}/cancel, the overview of
    # every user's batches.
    # 111 -> 108 at H4: agent runner-hosts list/set-active/forget went to
    # the cloud agent's repository with the pool they administer.
    # 110 -> 111: recent-requests/performance, the per-(model, endpoint) TTFT
    # and decode-throughput summary on the Recent Requests tab.
    # 111 -> 112: recent-requests/performance/trend, the bucketed time series
    # behind that summary's expandable rows.
    # 112 -> 113: usage-insights/samples, the raw user-turn draw Analyze usage
    # feeds the LLM, returned without calling the analysis model.
    # 113 -> 115: auth-blocks list + auth-blocks/clear, so an operator can see
    # and lift an auth-failure IP block without restarting the gateway.
    # 116 -> 117: upstream-concurrency, the read-only view of the adaptive
    # outbound limiter's per-(provider, key) state.
    # 117 -> 121: offload-routes list, and per-model get/set/clear, for the
    # route a model sends requests to once they have queued too long.
    # 121 -> 124: alerts/mutes list, and per-type mute/unmute, so an operator
    # can silence one alert type without snoozing every alert.
    # 124 -> 125: recent-requests/offloads, the past day's offloaded requests
    # per model and offload route on the Recent Requests tab.
    # 125 -> 129: config list/update/reset for the database-backed settings,
    # and system/restart so a restart-required change can be applied.
    # 129 -> 130: users/usage-totals, deferred lifetime request/token metrics.
    # 130 -> 131: alerts/test, an admin-only test notification for the selected channel.
    # 131 -> 133: routing/provider-route-capabilities PUT and DELETE, to set or
    # reset one route's context window, output cap, modalities and tool support.
    # 133 -> 136: provider-route-states (disable/enable any route) and
    # provider-route-removals POST/DELETE (delete and restore a config route).
    # 136 -> 138: batch/models list and per-model update, the batch
    # concurrency caps an administrator sets per model.
    # 138 -> 140: config/backup GET and config/restore POST, portable
    # configuration backup and restore across all admin-editable domains.
    # 140 -> 145: alert-history status, events, episode, source-incident and
    # request-evidence reads (read-only; scoped reader tokens accepted).
    # 148 -> 149: config/live, how each process applied the live configuration groups.
    # 149 -> 150: batch/jobs/{id}/requests, one batch's prompts and answers (audited).
    # 150 -> 152: config/backup POST, a backup with secret values after the admin's
    # password, and config/restore/preview, what a restore would change before it does.
    # 152 -> 153: batch/model-queue, an on-demand model host's scheduler queue.
    # 153 -> 154: routing/provider-route-batch, whether batch work may use a route.
    # 156 -> 158: export/requests/link and export/requests/download, the console's
    # export through a short-lived signed link the browser downloads itself.
    # 158 -> 159: audit-log/actions, every recorded action for the audit filter.
    # 159 -> 160: users/batch-approve, approving the selected pending users at once.
    # 160 -> 161: users/{user_id}/projects, an account's projects and keys, read-only.
    # 161 -> 160: orgs/{org_id} PATCH removed with the personal organization.
    # 160 -> 161: users/{user_id}/two-factor/reset, removing a lost authenticator.
    # 161 -> 162: users/{user_id}/sso-identities/{identity_id}/unlink, an administrator
    # disconnecting a single sign-on identity from an account.
    # 162 -> 163: settings PATCH, several runtime settings behind one confirmation.
    # 163 -> 172: user-tags list/create/update/delete, members list/add/remove,
    # and the automatic rule's preview and run-now.
    # 172 -> 173: provider-keys/remove-env, removing an environment-sourced key.
    # 173 -> 174: service-accounts, creating a service account with its first key.
    # 174 -> 175: openinfra/export, the OpenInfra metrics as a JSON download.
    # 175 -> 176: email/test, the gateway's fixed test email through the saved settings.
    # 176 -> 177: users/duplicate-accounts, the on-demand scan for accounts one person holds.
    # 204 -> 205: models/{model_id}/reservation, which applications a model is reserved for.
    # 206 -> 207: openinfra/history, the OpenInfra history at any spacing for an administrator.
    # 207 -> 209: batch/health, what batch work is doing now and why it waits, and
    # batch/jobs/{id}/items, one batch's requests without their content.
    # 209 -> 215: user-portraits (settings GET/PUT, runs, a day, an account's
    # history, run), the daily model-written portraits of active accounts.
    # 215 -> 216: user-portraits/labels, the portraits' labels for the Users list.
    # 216 -> 219: user-portraits/users/{user_id}/days, every portrayed day in brief,
    # and .../month GET/POST, the past month's numbers and its written summary.
    # 219 -> 221: usage-insights/agents and usage-insights/agents/test, the agent
    # CLIs the host's agent bridge detects and a one-word test of each.
    # 221 -> 231: experiments (the list, settings GET/PATCH, an experiment's
    # GET/PUT/DELETE, stop, summary, pairs and pair).
    # 231 -> 235: batch/lab-machines GET/PATCH and batch/lab-machines/{id}
    # PUT/DELETE, the switches that let lab routes take batch work.
    # 235 -> 236: users/{user_id}/phone/remove, removing an account's mobile number.
    # 236 -> 237: provider-definitions/discover, the models a GPU server serves,
    # for Connect GPU server to list before the server is added.
    # 237 -> 238: users/{user_id}/active-hours, a user's requests by weekday and hour.
    # 238 -> 245: managed Nimbus instance CRUD, start, stop and restart.
    # 245 -> 246: Nimbus local and remote request counts per model.
    # 246 -> 245: stats, which read a table nothing writes, is gone.
    routes = [r for r in _admin_api_routes() if r.path.startswith("/admin")]
    assert len(routes) == expected, (
        f"admin route count drifted: expected {expected}, got {len(routes)}"
    )


def test_admin_routes_have_no_path_collisions() -> None:
    """Each (method, path) tuple appears at most once."""
    seen: set[tuple[str, str]] = set()
    for r in _admin_api_routes():
        for method in r.methods:
            key = (method, r.path)
            assert key not in seen, f"duplicate route: {method} {r.path}"
            seen.add(key)
