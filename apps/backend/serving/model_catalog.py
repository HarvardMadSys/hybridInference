"""Which models an agent job can actually call.

The composer's model picker and the create endpoint's validation must agree
with what the inference path will do when the sandbox makes its first call,
or the product offers models that fail with 404 after the job has already
claimed, cloned, and burned an attempt. On staging this was 13 of 15 listed
models: the browsing user's role saw the full list while the job's calls ran
at a narrower role.

The predicate is the inference path's own access check
(``serving/model_access.py``) — registered, published, role-gated (with the
visibility resolver's override), not disabled for this user — evaluated
against the *owner's* context, which is the identity the sandbox's calls now
run as (see :mod:`serving.grant_auth`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from serving.model_access import (
    PROJECT_ALLOWED_MODELS_KEY,
    disabled_models_of,
    is_model_listed_for,
    is_model_view_listed_for,
)
from serving.model_effort_capabilities import model_reasoning
from serving.protocols.text_completions import is_completion_model
from serving.routing_runtime.view import resolve_readonly_routing_snapshot
from serving.user_tags import TAG_ALLOWED_MODELS_KEY

if TYPE_CHECKING:
    from collections.abc import Sequence

    from serving.routing_runtime.view import ReadOnlyRoutingSnapshot

# Agents drive chat surfaces; an embedding model would "resolve" and then be
# useless, so it is excluded from both the picker and the validation.
_AGENT_MODEL_TYPE = "chat"


def _is_agent_chat_model(configs: Sequence[Any], *, model_type: str | None = None) -> bool:
    """Return whether *configs* represent a chat model that an agent can invoke."""
    return (
        (model_type is None or model_type == _AGENT_MODEL_TYPE)
        and getattr(configs[0], "model_type", _AGENT_MODEL_TYPE) == _AGENT_MODEL_TYPE
        and not is_completion_model(configs)
    )


async def agent_owner_context(store: Any, user: dict[str, Any]) -> dict[str, Any]:
    """The user context that decides which models *user*'s agent jobs may call.

    Every model restriction of the account that
    :func:`serving.grant_auth.authenticate_grant_model_call` holds a grant's
    calls to: one missing here is a model offered, and granted, that the first
    call is refused. The Default project's allowlist comes with the quota row
    that function reads; an account without one has no project to read.
    """
    context: dict[str, Any] = {
        "role": user.get("role") or "free",
        "user_id": user["id"],
        "disabled_models": disabled_models_of(user),
    }
    if user.get(TAG_ALLOWED_MODELS_KEY) is not None:
        context[TAG_ALLOWED_MODELS_KEY] = user[TAG_ALLOWED_MODELS_KEY]
    for row in await store.get_quota_context_for_user(user["id"]):
        context[PROJECT_ALLOWED_MODELS_KEY] = row.get("project_allowed_models")
    return context


async def agent_visible_models(
    router_exec: Any,
    *,
    visibility_resolver: Any | None = None,
    user_ctx: dict[str, Any] | None = None,
    app_services: Any | None = None,
    routing_snapshot: ReadOnlyRoutingSnapshot | None = None,
) -> list[str]:
    """Canonical chat-model ids this user's agent jobs can call, in registry order.

    Chat routes only: /v1/embeddings is outside the grant surface, so a minted
    scope can never name an embedding model and a grant-authenticated caller
    is refused there as outside its scope.
    """
    snapshot = (
        routing_snapshot
        if routing_snapshot is not None
        else resolve_readonly_routing_snapshot(app_services, router_exec)
    )
    visible: list[str] = []
    seen: set[str] = set()
    if snapshot is not None:
        for _model_id, view in snapshot.chat_entries():
            configs = [ep.config for ep in view.active_endpoints]
            if not configs:
                continue
            canonical = configs[0].id
            if canonical in seen or not _is_agent_chat_model(configs, model_type=view.model_type):
                continue
            if not await is_model_view_listed_for(
                view, user_ctx, visibility_resolver=visibility_resolver
            ):
                continue
            seen.add(canonical)
            visible.append(canonical)
        return visible

    for _model_id, route in tuple(router_exec.routes.items()):
        configs = [adapter.config for adapter, _ in route.adapters]
        if not configs:
            continue
        canonical = configs[0].id
        if canonical in seen or not _is_agent_chat_model(configs):
            continue
        if not await is_model_listed_for(
            route, canonical, user_ctx, visibility_resolver=visibility_resolver
        ):
            continue
        seen.add(canonical)
        visible.append(canonical)
    return visible


def agent_model_reasoning_efforts(
    router_exec: Any,
    models: Sequence[str],
    *,
    app_services: Any | None = None,
    routing_snapshot: ReadOnlyRoutingSnapshot | None = None,
) -> dict[str, list[str]]:
    """The reasoning-effort values each of ``models`` accepts, for the ones that do.

    Models that cannot take a reasoning effort are absent from the mapping
    rather than present with an empty list: a consumer intersecting this
    against its own runtime's vocabulary should reach "no knob here" by finding
    nothing, which is also what it finds when talking to a gateway too old to
    answer this at all. One shape for both, so the picker cannot render an
    empty control in either case.

    Use the public listing's published levels. An empty or unknown domain
    leaves the model out of this mapping.

    Args:
        router_exec: Model registry.
        models: Canonical ids to describe, normally the caller's visible list.
        app_services: Optional service container for resolving the read-only snapshot.
        routing_snapshot: Optional pre-captured read-only routing snapshot.

    Returns:
        ``{model_id: [values]}`` for those models declaring a domain.
    """
    return agent_model_reasoning(
        router_exec,
        models,
        app_services=app_services,
        routing_snapshot=routing_snapshot,
    )[0]


def agent_model_reasoning(
    router_exec: Any,
    models: Sequence[str],
    *,
    app_services: Any | None = None,
    routing_snapshot: ReadOnlyRoutingSnapshot | None = None,
) -> tuple[dict[str, list[str]], dict[str, str | None]]:
    """Read levels and strict defaults together for the already authorized models."""
    snapshot = (
        routing_snapshot
        if routing_snapshot is not None
        else resolve_readonly_routing_snapshot(app_services, router_exec)
    )
    efforts: dict[str, list[str]] = {}
    defaults: dict[str, str | None] = {}
    if snapshot is not None:
        for model_id in models:
            view = snapshot.resolve_chat_or_completion(model_id)
            if view is None:
                direct = snapshot.models.get(model_id)
                if direct is not None and direct.model_type != "embedding":
                    view = direct
            if view is None:
                continue
            reasoning = model_reasoning(view)
            if reasoning.levels:
                efforts[model_id] = reasoning.levels
            if reasoning.policy is not None:
                defaults[model_id] = reasoning.policy.default_effort
        return efforts, defaults

    for model_id in models:
        route = getattr(router_exec, "routes", {}).get(model_id)
        if route is None:
            continue
        # Describe what can be described. This is additive metadata on an
        # endpoint whose actual job is the model list, so a route that cannot
        # account for its adapters costs the caller one absent effort domain —
        # not the catalog, and not the job that was about to be created.
        reasoning = model_reasoning(route)
        if reasoning.levels:
            efforts[model_id] = reasoning.levels
        if reasoning.policy is not None:
            defaults[model_id] = reasoning.policy.default_effort
    return efforts, defaults
