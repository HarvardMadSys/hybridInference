"""Who may use a model, and the one access check every model surface applies."""

from __future__ import annotations

import enum
from collections.abc import Mapping
from typing import Any

from serving.config.settings import has_role
from serving.reserved_models import is_model_reserved_for, is_model_reserved_from
from serving.user_tags import TAG_ALLOWED_MODELS_KEY

DISABLED_MODELS_PREFERENCE_KEY = "disabled_models"
#: The column a lookup carries the list of the account's organization in.
ORGANIZATION_DISABLED_MODELS_KEY = "organization_disabled_models"


def _pricing_mapping_indicates_paid(pricing: Any) -> bool:
    """Whether a raw ``pricing`` mapping carries any non-zero price.

    A price that cannot be parsed as a number counts as paid: an unprovable-
    free cost defaults closed, like every other gate in this codebase.
    """
    if not isinstance(pricing, Mapping):
        return False
    for value in pricing.values():
        try:
            if float(value) != 0.0:
                return True
        except (TypeError, ValueError):
            return True
    return False


def model_pricing_indicates_paid(model: Mapping[str, Any]) -> bool:
    """Whether a raw catalog model entry can cost money to serve.

    Reads the same shapes the registry copies into adapters: model-level
    ``pricing`` / ``pricing_schedule`` / ``pricing_source`` and their
    route-level overrides. A schedule or source means runtime-resolved prices
    the loader cannot prove are zero, so it counts as paid.
    """
    if _pricing_mapping_indicates_paid(model.get("pricing")):
        return True
    if model.get("pricing_schedule") is not None or model.get("pricing_source") is not None:
        return True
    routes = model.get("route")
    if not isinstance(routes, list):
        return False
    for route in routes:
        if not isinstance(route, Mapping):
            continue
        if _pricing_mapping_indicates_paid(route.get("pricing")):
            return True
        if route.get("pricing_schedule") is not None or route.get("pricing_source") is not None:
            return True
    return False


# Hosts on which a route can be locally terminated: the gateway's own
# machine (or an owned LAN alias of it). Location alone decides nothing —
# a compatibility proxy on localhost can relay to a paid remote provider —
# so an unpriced route is exempt from the unknown-cost default only when a
# local host is combined with a kind that names a self-hosted engine API.
_LOCAL_ROUTE_HOSTS = frozenset(("localhost", "127.0.0.1", "0.0.0.0", "host.docker.internal"))

# Adapter kinds whose API dialect belongs to a self-hosted inference engine.
# Everything else — openai_compat above all — is a forwarding dialect: a
# localhost base_url for one of those can be a reverse proxy in front of an
# externally billed upstream, and "localhost" carries no cost information.
# A deployment that wants free-tier for such a route says so explicitly
# with ``required_role: free``; reported zero user pricing does not prove the
# upstream itself is free.
_PROVABLY_LOCAL_INFERENCE_KINDS = frozenset(("sglang", "vllm", "ollama"))


def _route_is_locally_served(
    route: Mapping[str, Any], provider_kind: Any, model_base_url: Any = None
) -> bool:
    """Whether a route is provably local inference: engine-API kind, local host.

    Both halves must hold. The host being local used to be the whole test,
    which made ``openai_compat`` pointed at a localhost reverse proxy look
    free-by-construction; the kind is the half that says this route is an
    engine endpoint rather than a forwarding one. A route that names no kind
    or no base_url inherits the model's ``provider`` / ``base_url`` fields,
    mirroring the registry's own route synthesis. A ``${VAR}`` template
    base_url cannot be classified from the raw config and fails closed.
    """
    kind = route.get("kind") or provider_kind
    if not isinstance(kind, str) or kind not in _PROVABLY_LOCAL_INFERENCE_KINDS:
        return False
    base_url = route.get("base_url") or model_base_url
    try:
        from urllib.parse import urlparse

        host = urlparse(str(base_url or "")).hostname or ""
    except (ValueError, TypeError):
        return False
    return host in _LOCAL_ROUTE_HOSTS


def _route_cost_is_unknown(
    route: Mapping[str, Any], provider_kind: Any = None, model_base_url: Any = None
) -> bool:
    """Whether a route may incur upstream cost and is not provably local.

    The conservative half of the #1605 gap: a model with no pricing block
    at all cannot be proven free, and unless the route is a local host
    serving a self-hosted engine API, the request can cost real money
    upstream even when user-facing pricing is zero or omitted.
    """
    return not _route_is_locally_served(route, provider_kind, model_base_url)


def model_cost_is_unknown_remote(model: Mapping[str, Any]) -> bool:
    """Whether a model has no nonzero price evidence and a route that may cost.

    Distinguishes the three states the access gate cares about: provably free
    (every route is a local host serving a self-hosted engine API), explicitly
    or provably paid
    (non-zero / unparseable / scheduled / sourced price —
    :func:`model_pricing_indicates_paid`), and unknown cost (no nonzero price
    evidence, and at least one route that is not provably local). That last
    state defaults to ``pro`` too: an externally billed upstream must not
    fall through to free just because customer-facing pricing is zero or
    absent, and neither should a localhost reverse proxy in front of one.
    """
    if model_pricing_indicates_paid(model):
        return False
    provider_kind = model.get("provider")
    model_base_url = model.get("base_url")
    routes = model.get("route")
    if not routes or not isinstance(routes, list):
        # No usable route list — omitted, null or empty: the registry
        # (``m.get("route") or [...]``) synthesizes one route from the model's
        # provider field and top-level base_url, so classify exactly that
        # route. Built-in remote providers can use their own endpoint and
        # still incur upstream cost even without a configured base_url.
        return _route_cost_is_unknown({"kind": provider_kind, "base_url": model_base_url})
    return any(
        isinstance(route, Mapping) and _route_cost_is_unknown(route, provider_kind, model_base_url)
        for route in routes
    )


def default_required_role_for_model(model: Mapping[str, Any]) -> str:
    """The tier a catalog model publishes as when it does not name one.

    Issue #1576: an omitted ``required_role`` used to publish every such model
    free-tier — including paid-upstream compatibility routes. Known paid
    models default to ``pro``; unknown remote costs do too unless the route is
    provably local. ``admin_only: true`` reads as ``admin`` when no role is
    explicit, and also when the explicit role is ``free``: that is the legacy
    precedence the router has always applied (``register_route``), so the
    contradictory pair stays admin-only rather than opening the model. Any
    other explicit value wins as written, even an invalid one (callers fail
    that closed themselves).

    The unknown-cost half of the gap: a model with no pricing metadata whose
    routes are not all provably local defaults to ``pro`` as well. Provably
    local means both a local host and a self-hosted engine API kind
    (sglang, vllm) — a localhost compatibility proxy is a forwarding
    dialect and can relay to an externally billed upstream, so local
    placement and zero user-facing pricing alone prove nothing about cost.
    Explicit ``required_role`` remains authoritative.
    """
    if "required_role" in model:
        required_role = str(model["required_role"])
        if model.get("admin_only") and required_role == "free":
            return "admin"
        return required_role
    if model.get("admin_only"):
        return "admin"
    if model_pricing_indicates_paid(model):
        return "pro"
    if model_cost_is_unknown_remote(model):
        return "pro"
    return "free"


def normalize_disabled_models(value: Any) -> list[str]:
    """Return a sorted, deduplicated list of disabled canonical model ids."""
    if not isinstance(value, list):
        return []
    normalized = {item.strip() for item in value if isinstance(item, str) and item.strip()}
    return sorted(normalized)


def get_disabled_models_from_preferences(preferences: Any) -> list[str]:
    """Extract normalized disabled models from a preferences JSON object."""
    if not isinstance(preferences, dict):
        return []
    return normalize_disabled_models(preferences.get(DISABLED_MODELS_PREFERENCE_KEY))


def disabled_models_of(row: Any, organization_models: Any = None) -> list[str]:
    """The models that are off for the account of *row*, whoever turned them off.

    Two parties can: the platform administrator, in the preferences of the
    account, and the organization of a member, in a list of its own on the
    membership. A model in either is off, so an organization can turn a model
    off for a member and cannot turn on one the platform administrator turned
    off. *row* is an account row or a key lookup, which carries both
    (``preferences`` and ``organization_disabled_models``); *organization_models*
    is the list of the membership for a caller that read it on its own.
    """
    if not isinstance(row, Mapping):
        return normalize_disabled_models(organization_models)
    return normalize_disabled_models(
        [
            *get_disabled_models_from_preferences(row.get("preferences")),
            *normalize_disabled_models(row.get(ORGANIZATION_DISABLED_MODELS_KEY)),
            *normalize_disabled_models(organization_models),
        ]
    )


def is_model_disabled_for_user(canonical_model_id: str, user_ctx: dict[str, Any] | None) -> bool:
    """Return True if the canonical model id is denied for the user context."""
    if not user_ctx:
        return False
    disabled_models = normalize_disabled_models(user_ctx.get(DISABLED_MODELS_PREFERENCE_KEY))
    return canonical_model_id in disabled_models


#: Set by the grant path on a request authenticated with an ``agr`` token; absent
#: on every other kind of caller. Absence and emptiness therefore mean opposite
#: things, and that asymmetry is the whole of the check below.
GRANT_ALLOWED_MODELS_KEY = "agent_allowed_models"


def is_model_outside_grant_scope(canonical_model_id: str, user_ctx: dict[str, Any] | None) -> bool:
    """Return True if a grant-authenticated caller may not call this model.

    **This is the only scope an inference grant carries.** It names one user,
    one attempt, a short lifetime and a model list; everything except that list
    is about *whether* the credential is live rather than *what* it may reach.
    An unenforced list leaves a leaked grant able to call anything the owner's
    role can, which is what the per-task budget used to bound before the design
    dropped it.

    Absent key means "not a grant" and denies nothing — an ordinary API key is
    governed by role and denylist as before. An **empty list** is a real grant
    that resolved to no models, and denies everything: the mint clamps a
    requested list to what the role can reach, and ``None`` there already means
    "all of them", so an empty list can only mean the intersection was empty.
    Reading it as "unrestricted" would invert the one case where the mint
    already decided the answer was nothing.
    """
    if not user_ctx:
        return False
    allowed = user_ctx.get(GRANT_ALLOWED_MODELS_KEY)
    if allowed is None:
        return False
    return canonical_model_id not in set(allowed)


#: Set by the key auth paths when the presented key has a model allowlist, and
#: only when the request is attributed to that key. Absent means the key allows
#: every model its account may use. Never empty: the console refuses an empty
#: allowlist, since revoking the key says "no models" more plainly.
KEY_ALLOWED_MODELS_KEY = "key_allowed_models"

#: Set when the caller's key belongs to a project with a model allowlist.
#: Absent (or None) means the project does not narrow access. An empty list is
#: treated as unrestricted, as it is stored: the console does not allow saving
#: an empty project allowlist.
PROJECT_ALLOWED_MODELS_KEY = "project_allowed_models"


def is_model_outside_project_scope(
    canonical_model_id: str, user_ctx: dict[str, Any] | None
) -> bool:
    """Return True if the caller's project does not list this model."""
    if not user_ctx:
        return False
    allowed = user_ctx.get(PROJECT_ALLOWED_MODELS_KEY)
    if allowed is None or not allowed:
        return False
    return canonical_model_id not in set(allowed)


def is_model_outside_key_scope(canonical_model_id: str, user_ctx: dict[str, Any] | None) -> bool:
    """Return True if the caller's API key does not allow this model.

    Unlike a grant's list, a key's allowlist also narrows the listings: the
    owner set it so that the key reaches these models and no others, and
    ``/v1/models`` read with the key should say exactly that.
    """
    if not user_ctx:
        return False
    allowed = user_ctx.get(KEY_ALLOWED_MODELS_KEY)
    if allowed is None:
        return False
    return canonical_model_id not in set(allowed)


def is_model_outside_tag_scope(canonical_model_id: str, user_ctx: dict[str, Any] | None) -> bool:
    """Return True if the caller's user tags do not allow this model.

    Set (``tag_allowed_models``, :mod:`serving.user_tags`) only when a tag the
    account carries has a model allowlist; absent means its tags restrict
    nothing. An empty list is a real answer: tags whose allowlists share no
    model allow none. Like a key's allowlist it narrows the listings too: an
    administrator set it so the account reaches these models and no others.
    """
    if not user_ctx:
        return False
    allowed = user_ctx.get(TAG_ALLOWED_MODELS_KEY)
    if allowed is None:
        return False
    return canonical_model_id not in set(allowed)


class ModelAccessDenial(enum.Enum):
    """Why a caller may not use a model.

    Every surface answers each reason the same way it answers an unknown model,
    so a caller cannot tell them apart; the reason is for the surface's own
    logging.
    """

    UNPUBLISHED = "unpublished"
    RESERVED = "reserved"
    ROLE = "role"
    DISABLED = "disabled"
    OUTSIDE_KEY = "outside_key"
    OUTSIDE_PROJECT = "outside_project"
    OUTSIDE_TAG = "outside_tag"
    OUTSIDE_GRANT = "outside_grant"


def route_canonical_model_id(route: Any, model_id: str) -> str:
    """Return the canonical id of the model ``route`` serves.

    An alias shares its model's route, so the route's first adapter names the
    model whichever spelling the caller used. ``model_id``, the name the route
    was looked up by, stands in only for a route with no adapters.
    """
    adapters = getattr(route, "adapters", None)
    return adapters[0][0].config.id if adapters else model_id


def baseline_required_role(route: Any) -> str:
    """Return the role a route requires before any runtime visibility override."""
    return route.required_role or ("admin" if route.admin_only else "free")


async def model_access_denial(
    route: Any,
    model_id: str,
    user_ctx: dict[str, Any] | None,
    *,
    visibility_resolver: Any | None = None,
    effective_required_role: str | None = None,
    grant_scope: bool = True,
) -> ModelAccessDenial | None:
    """Return why ``user_ctx`` may not use the model behind ``route``, or None.

    The check every surface applies before it serves or lists a model: the
    route is published, the model is not reserved for an application whose key
    the caller does not present, unless the caller is an administrator
    (:mod:`serving.reserved_models`), the caller's
    role meets the role the model requires (unless the request comes from an
    application the model is reserved for)
    (after the runtime visibility override), the caller has not disabled the
    model, the caller's API key and project allow it, the caller's user tags
    allow it, and, with ``grant_scope``, an inference grant names it. Overrides,
    denylists and grants are all keyed by the canonical id, so every check reads
    the canonical id: an alias is held to the same rules as its model.

    Only queries; nothing is claimed or recorded.

    Args:
        route: The route registered under ``model_id``.
        model_id: The name the route was looked up by, canonical id or alias.
        user_ctx: The caller as the auth dependency resolved it, or None for
            an anonymous caller.
        visibility_resolver: Source of runtime required-role overrides, if the
            deployment has one.
        effective_required_role: The role the model requires, when the caller
            has resolved it already; *visibility_resolver* is not asked then.
        grant_scope: Whether to apply an inference grant's model list. The
            inference surfaces do; the model listings and the agent catalog do
            not.

    Returns:
        The first reason that applies, in the order above, or None when the
        caller may use the model.
    """
    if not route.published:
        return ModelAccessDenial.UNPUBLISHED
    canonical = route_canonical_model_id(route, model_id)
    if is_model_reserved_from(canonical, user_ctx):
        return ModelAccessDenial.RESERVED
    # A request from an application the model is reserved for is not held to
    # the model's role: the deployment offers it through that application to
    # every user (serving.reserved_models). Everyone else is.
    if not is_model_reserved_for(canonical, user_ctx):
        if effective_required_role is not None:
            required = effective_required_role
        else:
            required = baseline_required_role(route)
            if visibility_resolver is not None:
                required = await visibility_resolver.get_effective_required_role(
                    canonical, required
                )
        if not has_role((user_ctx or {}).get("role") or "free", required):
            return ModelAccessDenial.ROLE
    if is_model_disabled_for_user(canonical, user_ctx):
        return ModelAccessDenial.DISABLED
    if is_model_outside_key_scope(canonical, user_ctx):
        return ModelAccessDenial.OUTSIDE_KEY
    if is_model_outside_project_scope(canonical, user_ctx):
        return ModelAccessDenial.OUTSIDE_PROJECT
    if is_model_outside_tag_scope(canonical, user_ctx):
        return ModelAccessDenial.OUTSIDE_TAG
    if grant_scope and is_model_outside_grant_scope(canonical, user_ctx):
        return ModelAccessDenial.OUTSIDE_GRANT
    return None


async def model_view_access_denial(
    view: Any,
    user_ctx: dict[str, Any] | None,
    *,
    visibility_resolver: Any | None = None,
    grant_scope: bool = True,
) -> ModelAccessDenial | None:
    """Return why ``user_ctx`` may not use the model projected by ``view``, or None.

    Applies the same access predicate as :func:`model_access_denial` and
    :meth:`serving.routing_runtime.checkout.BoundRequestExecution.check_access`
    directly against an immutable :class:`~serving.routing_runtime.view.PublishedModelView`.
    """
    if not getattr(view, "published", True):
        return ModelAccessDenial.UNPUBLISHED
    canonical = view.model_id
    if is_model_reserved_from(canonical, user_ctx):
        return ModelAccessDenial.RESERVED
    if not is_model_reserved_for(canonical, user_ctx):
        caller_role = (user_ctx or {}).get("role") or "free"
        if view.effective_required_role is not None:
            required = view.effective_required_role
        else:
            required = view.declared_required_role
            if visibility_resolver is not None:
                required = await visibility_resolver.get_effective_required_role(
                    canonical, required
                )
        gate_role = getattr(view, "security_gate_required_role", None)
        if not has_role(caller_role, required) or (
            gate_role is not None and not has_role(caller_role, gate_role)
        ):
            return ModelAccessDenial.ROLE
    if is_model_disabled_for_user(canonical, user_ctx):
        return ModelAccessDenial.DISABLED
    if is_model_outside_key_scope(canonical, user_ctx):
        return ModelAccessDenial.OUTSIDE_KEY
    if is_model_outside_project_scope(canonical, user_ctx):
        return ModelAccessDenial.OUTSIDE_PROJECT
    if is_model_outside_tag_scope(canonical, user_ctx):
        return ModelAccessDenial.OUTSIDE_TAG
    if grant_scope and is_model_outside_grant_scope(canonical, user_ctx):
        return ModelAccessDenial.OUTSIDE_GRANT
    return None


async def is_model_listed_for(
    route: Any,
    model_id: str,
    user_ctx: dict[str, Any] | None,
    *,
    visibility_resolver: Any | None = None,
) -> bool:
    """Return whether a model listing or agent catalog exposes ``route`` to ``user_ctx``.

    Applies the inference path's own access check without an inference grant's
    model list (``grant_scope=False``).
    """
    denial = await model_access_denial(
        route,
        model_id,
        user_ctx,
        visibility_resolver=visibility_resolver,
        grant_scope=False,
    )
    return denial is None


async def is_model_view_listed_for(
    view: Any,
    user_ctx: dict[str, Any] | None,
    *,
    visibility_resolver: Any | None = None,
) -> bool:
    """Return whether a model listing or agent catalog exposes immutable ``view`` to ``user_ctx``."""
    denial = await model_view_access_denial(
        view,
        user_ctx,
        visibility_resolver=visibility_resolver,
        grant_scope=False,
    )
    return denial is None
