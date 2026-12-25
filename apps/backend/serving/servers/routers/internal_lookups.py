"""Gateway-owned lookups used by the standalone control plane.

Before the split, cloud agent code lived in this process and read the model
registry and the users table directly. Afterwards those imports are gone, and
each one needs an endpoint *before* the task that moves its caller — or that
task either fails to import or silently degrades, and a silent degrade here
looks like a feature that stopped working for no reason.

| Endpoint | Replaces | Blocks |
|---|---|---|
| ``GET /internal/model-catalog`` | ``visible_models``' catalog read | E4 |
| ``GET /internal/users/{id}/status`` | the gateway ``users`` row read | E7, E8 |
| ``GET /internal/users/{id}/agent-access`` | deployment-owned Agent access policy | Agent admission |

**The MCP lookup is deliberately absent.** An earlier draft served
``GET /internal/mcp-registry`` so the control plane could populate a picker
from this deployment's MCP servers. The ownership amendment moved the MCP
registry, its credentials and its proxy to the cloud agent — which already
holds the job, its requested servers and the attempt fence — so the control
plane reads its own registry and this gateway answers nothing about MCP. Adding
the endpoint back would put the same list in two places and make "which servers
exist" a question with two answers.

**The catalog endpoint is not ``GET /v1/models``**, and that is not a
preference. That route authenticates with ``optional_verify_api_key``, which
does not recognise an identity JWT — a control plane calling it would receive
the *anonymous* catalog, and every pro/internal/admin user would silently lose
the models their role can reach. Same authorization as the rest of this module:
the dispatch token, with the user named explicitly.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, Query, Request, status

from serving import organizations
from serving.agent_access import AgentAccessPolicyUnavailable, resolve_agent_access_permissions
from serving.model_access import disabled_models_of
from serving.model_catalog import agent_model_reasoning, agent_visible_models
from serving.routing_runtime.view import resolve_readonly_routing_snapshot
from serving.servers.deps import (
    get_model_visibility_resolver,
    get_operational_store,
    get_router,
)
from serving.servers.routers.internal_auth import (
    error as _error,
    require_dispatch_token,
    require_store as _require_store,
)
from serving.user_tags import TAG_ALLOWED_MODELS_KEY

if TYPE_CHECKING:
    from serving.routing_runtime.view import ReadOnlyRoutingSnapshot

#: Guarded at the router, not route by route — see the note in
#: :mod:`serving.servers.routers.agent_grants`. Every lookup needs the token;
#: declaring it once means the next route added is
#: guarded by existing rather than by somebody remembering.
router = APIRouter(
    prefix="/internal",
    tags=["internal"],
    dependencies=[Depends(require_dispatch_token)],
)


def _aliases_for(
    router_exec: Any,
    visible: list[str],
    *,
    routing_snapshot: ReadOnlyRoutingSnapshot | None = None,
) -> dict[str, str]:
    """Return ``{alias: canonical}`` for the models this user can see.

    The route table keys canonical ids *and* their aliases at the same level,
    each pointing at the same config, so an entry is an alias exactly when its
    key is not the canonical id it resolves to.

    Two entries are dropped rather than returned, because a consumer resolves
    with ``aliases.get(name, name)`` and either would make that lie:

    * an alias whose canonical this user cannot see — it would resolve to a
      model the catalog does not list, and the caller would be refused a
      moment later with nothing to explain it;
    An alias spelled the same as a model this catalog lists is not dropped but
    **refused**: see the comment at the raise. Ordinary inference is untouched
    either way — it keeps routing exactly as the route table says.

    Case is left exactly as configured. Lowercasing here would accept spellings
    the inference path does not, which is a difference nobody would find until
    a job failed at its first call.
    """
    visible_set = set(visible)
    aliases: dict[str, str] = {}
    if routing_snapshot is not None:
        for name, canonical in routing_snapshot.alias_to_canonical.items():
            if not canonical or canonical == name:
                continue
            if name in visible_set:
                raise _error(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "ambiguous_model_catalog",
                    f"Model name {name!r} is both a model and an alias for "
                    f"{canonical!r}; this catalog cannot be resolved unambiguously.",
                )
            if canonical not in visible_set:
                continue
            aliases[name] = canonical
        return aliases

    for name, route in router_exec.routes.items():
        canonical = getattr(route, "canonical_model_id", None)
        if not canonical or canonical == name:
            continue
        if name in visible_set:
            # **Not expressible, so not answered.** This name is listed as a
            # model *and* routes somewhere else — some other model declared it
            # as an alias and overwrote its entry, while the original stayed
            # reachable through an alias of its own.
            #
            # Dropping the entry (what this used to do) is the worst option:
            # the consumer sees the name in `models`, treats it as canonical,
            # mints a grant for it, and the very next request routes to the
            # other model and is refused by that grant's own scope. The job is
            # created successfully and dies at its first model call.
            #
            # There is no correct answer to give, so the endpoint says so.
            raise _error(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "ambiguous_model_catalog",
                f"Model name {name!r} is both a model and an alias for "
                f"{canonical!r}; this catalog cannot be resolved unambiguously.",
            )
        if canonical not in visible_set:
            continue
        aliases[name] = canonical
    return aliases


@router.get("/model-catalog")
async def model_catalog(
    request: Request = None,  # type: ignore[assignment]
    user_id: str = Query(max_length=128),
    store=Depends(get_operational_store),
    router_exec=Depends(get_router),
    visibility_resolver: Any = Depends(get_model_visibility_resolver),
) -> dict[str, Any]:
    """List the chat models one user's agent jobs may call.

    Deliberately not ``GET /v1/models``: that route cannot authenticate an
    identity JWT and would hand back the anonymous catalog, silently narrowing
    every non-free user to the models a stranger sees.

    Args:
        request: Incoming FastAPI request for accessing application services.
        user_id: Whose role to resolve the catalog for.
        store: Operational store, for the user's role.
        router_exec: Model registry.
        visibility_resolver: Runtime visibility overrides, so this answer and
            the inference path's agree.

    Returns:
        The canonical chat-model ids in registry order, their alias table, and
        the reasoning-effort domain of each model that has one.

    Raises:
        HTTPException: 403 if the account is unknown or not active, or its
            organization is suspended.
    """
    store = _require_store(store)
    user = await store.get_user_by_id(user_id)
    if not await organizations.account_available(store, user):
        raise _error(
            status.HTTP_403_FORBIDDEN,
            "subject_unavailable",
            "That user cannot be resolved.",
        )
    services = getattr(getattr(getattr(request, "app", None), "state", None), "services", None)
    snapshot = resolve_readonly_routing_snapshot(services, router_exec)
    snapshot_kwargs = {"routing_snapshot": snapshot} if snapshot is not None else {}
    # Capture one consistent routing view before the first async visibility
    # check so model list, aliases, and reasoning metadata stay on one version.
    catalog_router = (
        router_exec
        if snapshot is not None
        else SimpleNamespace(routes=dict(getattr(router_exec, "routes", {})))
    )
    models = await agent_visible_models(
        catalog_router,
        visibility_resolver=visibility_resolver,
        user_ctx={
            "role": user.get("role") or "free",
            "user_id": user["id"],
            # Without this the resolver's denylist check reads an absent
            # key and passes, so a model the owner disabled is offered by
            # the composer — and the grant minted from that choice carries it.
            "disabled_models": disabled_models_of(user),
            # Likewise a user tag's model allowlist (serving.user_tags).
            **(
                {TAG_ALLOWED_MODELS_KEY: user[TAG_ALLOWED_MODELS_KEY]}
                if user.get(TAG_ALLOWED_MODELS_KEY) is not None
                else {}
            ),
        },
        **snapshot_kwargs,
    )
    efforts, defaults = agent_model_reasoning(catalog_router, models, **snapshot_kwargs)
    return {
        "user_id": user["id"],
        "role": user.get("role") or "free",
        "models": models,
        # The translation table, so the control plane resolves an alias the way
        # it used to when it could read this registry in-process. It resolves
        # once and works in canonical ids from there; nothing downstream — the
        # grant, the store, the scope check — ever sees an alias.
        "aliases": _aliases_for(catalog_router, models, **snapshot_kwargs),
        # Which models can be told how hard to think, and with which words.
        # Additive: a control plane that predates this key sees no efforts
        # anywhere and offers no such control, which is the behaviour it had.
        "reasoning_efforts": efforts,
        **({"default_reasoning_efforts": defaults} if defaults else {}),
    }


@router.get("/users/{user_id}/status")
async def user_status(
    user_id: str,
    store=Depends(get_operational_store),
) -> dict[str, Any]:
    """Report whether a user exists, may sign in, and with what role.

    The control plane keeps only an external user id; everything else about an
    account stays here. This is how it answers "may this person still use the
    service" without holding a copy of the users table.

    Unlike the other two, an unknown user is a **200 with ``exists: false``**
    rather than a 403. The caller is asking a question about an account, not
    trying to act as one, and it needs to distinguish "gone" from "suspended"
    to decide whether to archive a thread or show a message.

    Args:
        user_id: The account to report on.
        store: Operational store.

    Returns:
        Existence, active flag, status, role and email. A member of a
        suspended organization is reported as a suspended account is.
    """
    store = _require_store(store)
    user = await store.get_user_by_id(user_id)
    if user is None:
        return {"user_id": user_id, "exists": False, "active": False}
    account_status = user.get("status")
    active = await organizations.account_available(store, user)
    if account_status == "active" and not active:
        # A member of a suspended organization: the answer for a suspended account.
        account_status = "suspended"
    return {
        "user_id": user["id"],
        "exists": True,
        "active": active,
        "status": account_status,
        "role": user.get("role") or "free",
        "email": user.get("email"),
    }


@router.get("/users/{user_id}/agent-access")
async def user_agent_access(
    user_id: str,
    store=Depends(get_operational_store),
) -> dict[str, Any]:
    """Resolve the deployment's Agent permissions for an active account.

    Account availability remains gateway-owned; an extension cannot grant
    access to an unknown or inactive user. The response contains permissions
    rather than the user's profile or a deployment-specific role rule.

    Raises:
        HTTPException: 403 if the account is unknown or inactive or its
            organization is suspended, or 503 if the deployment policy fails
            or returns an invalid decision.
    """
    store = _require_store(store)
    user = await store.get_user_by_id(user_id)
    if not await organizations.account_available(store, user):
        raise _error(
            status.HTTP_403_FORBIDDEN,
            "subject_unavailable",
            "That user cannot be resolved.",
        )
    try:
        permissions = resolve_agent_access_permissions(
            user_id=user["id"], role=user.get("role") or "free"
        )
    except AgentAccessPolicyUnavailable:
        raise _error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "agent_access_unavailable",
            "Agent access cannot be resolved.",
        ) from None
    return {
        "user_id": user["id"],
        "allowed": "agent.use" in permissions,
        "permissions": permissions,
    }
