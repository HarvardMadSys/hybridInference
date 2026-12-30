"""Engine targets: what an experiment's target reaches, and the router its shadows call.

An engine variant serves the shadow somewhere else: on one route
(``mode: route`` with a ``route_id``), on the target model's own routes picked
by weight (``mode: route`` without one, *model mode*), or through the target
model's own router (``mode: router``). A prompt variant has an engine target
too, judged and served alike here; the change it makes to the shadow's prompt
is :mod:`serving.experiments.prompts`'.

**Checks.** The Admin API checks a variant when an experiment is saved, and
the copy point checks it again before each sample, because routes change after
a save and a restored experiment was never checked against them. Both use
:func:`check_variant`, so they judge a target alike:

- a route target must exist once, not be disabled by an administrator, and
  not be composite (hedged);
- a router target must be a model only administrators may use, with a route
  of positive weight; no application may reserve it, and none of its routes
  may share an endpoint id with a route of a model users reach, since routing
  keeps health, claims and circuit alerts by endpoint id;
- unless the experiment sets ``allow_shared_capacity``, the target must
  neither serve users' requests nor share a provider key or self-hosted engine
  with a route that does;
- the target must not be a completion model: a shadow is a chat request.

**Dispatch.** A shadow replays the gateway's own execution of the request,
which asks the model router registry for the requested model's router; the
shadow's registry hands it an :class:`EngineDispatch` instead, for whatever
model it asks about. In route and model mode that sends to the planned route
through a :class:`~routing.backends_leaf.LeafBackend`, which keeps no routing
state, tags each reply with the route's routing block (endpoint, provider,
price), so the shadow's row names the target and is priced at the target's
price, and takes no observations: no router chose the route. In router mode it
sends to the target model's own router, which learns from the shadows as from
any request of that model, and passes it their observations as that model's.
Either way the session the shadow declares is moved into the experiment's
namespace before it reaches the target, so a prefix cache or an admission
process never takes a shadow for the user's own request.

The Messages execution calls no router: it picks one route of the model and
keeps that route's health, prefill and admission itself. A shadow of a
Messages request is handed a :class:`MessagesTarget` instead
(``MessagesServices.dispatch``), in route and model mode only: the planned
route, a health registry that records nothing (:class:`ShadowHealth`), a
prefill tracker of its own, and the target model's admission terms for the
experiment's namespaced session. Its row names the route it was sent to and its
price, as every Messages row does.

It must never import ``serving.servers`` modules, and nothing in ``routing``
or ``serving.adapters`` may import it.
"""

from __future__ import annotations

import contextlib
import dataclasses
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from routing import prefill_load
from routing.backends_leaf import LeafBackend
from routing.dispatch import binding_for_adapter
from routing.endpoint_health import DispatchClaim
from routing.endpoints import endpoint_id_for_adapter, is_lab_route, route_id_for_adapter
from routing.protocols import RoutingRequestOptions
from routing.routers import EXCLUSION_PROVIDER_DISABLED
from routing.telemetry import adapter_pricing_snapshot
from serving.adapters import attempt_context
from serving.adapters.engine_admission import admission_context
from serving.adapters.reasoning_effort import ResolvedReasoning
from serving.adapters.upstream_limiter import engine_address, is_local_endpoint, key_fingerprint
from serving.config.experiments import EngineVariant, PromptVariant
from serving.config.settings import VALID_ROLES
from serving.exceptions import UpstreamStreamIdleError
from serving.experiments.context import namespaced
from serving.experiments.sampler import weighted_pick
from serving.model_access import baseline_required_role
from serving.pricing import PricingUnavailableError, effective_pricing
from serving.protocols.reasoning import ReasoningIntent
from serving.protocols.responses_translator import (
    responses_input_to_messages,
    responses_request_to_chat_params,
)
from serving.protocols.structured_output import requested_format
from serving.protocols.text_completions import is_completion_model
from serving.reserved_models import reserved_models
from serving.routing_runtime.bundle import wrap_stream_with_bundle_lease
from serving.routing_runtime.reasoning import ReasoningRefusal
from serving.routing_runtime.view import resolve_active_live_routing_table
from serving.schemas import required_modalities
from serving.utils import context as req_ctx

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterable, Iterator

    from routing.route_scope import CanonicalEndpointIds
    from serving.config.experiments import EngineTarget, Experiment

#: The request parameters an admission process is told the request asks for.
_ASKS = ("tools", "tool_choice", "parallel_tool_calls", "response_format")
#: The failure the Messages execution records for a stream that went silent,
#: which carries no exception (``anthropic_messages``, ``messages_stream_idle``).
MESSAGES_STREAM_IDLE = "messages_stream_idle"


# -- what a target reaches ------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Route:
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
class Inventory:
    """The route table, the models that serve users, and the upstreams they use."""

    routes: Mapping[str, list[Route]]
    #: The models users' requests reach: every one but those only administrators
    #: may use, and any of those reserved for an application, which serves
    #: that application's users whatever role the model requires.
    serves_users: frozenset[str]
    #: Each upstream (engine or provider key) to the routes serving users through it.
    user_upstreams: Mapping[str, frozenset[int]]
    #: The endpoint ids of the routes of the models that serve users, whatever
    #: their weight: routing keeps health, claims and circuit alerts by these.
    user_endpoint_ids: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class VariantCheck:
    """Whether an experiment's variant is usable, what it reaches, and what to know about it."""

    problem: str | None = None
    endpoints: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    #: The routes shadows may reach; empty when there is a problem.
    routes: tuple[Route, ...] = ()


def is_composite(adapter: Any) -> bool:
    """Whether *adapter* sends each request to several endpoints (a hedged route)."""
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


def upstreams(adapter: Any) -> frozenset[str]:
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


def unpriced(adapter: Any) -> bool:
    """Whether a route's price is missing or zero, so no budget can count its shadows."""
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


def route_table(router: Any, *, live_table: Any | None = None) -> dict[str, list[Route]]:
    """Every published model's routes, by canonical model id."""
    if live_table is not None:
        table: dict[str, list[Route]] = {}
        for bundle in live_table.all_bundles().values():
            if bundle.model_type == "embedding" or live_table.is_model_retired(bundle.model_id):
                continue
            model_id = bundle.model_id
            effective_route = bundle.route_table.effective_route_for_model(model_id)
            if effective_route is None:
                continue
            exclusion_of = getattr(bundle.route_table, "route_admin_exclusion", None)
            table[model_id] = [
                Route(
                    model_id=model_id,
                    route_id=route_id_for_adapter(adapter),
                    endpoint_id=endpoint_id_for_adapter(adapter),
                    adapter=adapter,
                    weight=float(weight),
                    exclusion=exclusion_of(model_id, adapter) if callable(exclusion_of) else None,
                )
                for adapter, weight in effective_route.adapters
            ]
        return table
    exclusion_of = getattr(router, "route_admin_exclusion", None)
    table = {}
    for route in router.iter_effective_routes():
        model_id = route.canonical_model_id
        table[model_id] = [
            Route(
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


def build_inventory(
    router: Any,
    role_overrides: Mapping[str, str],
    *,
    live_table: Any | None = None,
) -> Inventory:
    """The inventory of *router*'s routes, given the stored per-model role overrides."""
    table = route_table(router, live_table=live_table)
    route_configs = {} if live_table is not None else getattr(router, "routes", {})
    reserved = reserved_models()
    serves_users: set[str] = set()
    for model_id in table:
        if live_table is not None:
            bundle = live_table.resolve(model_id)
            config = bundle.route if bundle is not None else None
        else:
            config = route_configs.get(model_id)
        role = baseline_required_role(config) if config is not None else "free"
        override = role_overrides.get(model_id)
        if override is not None:
            # An unknown stored role fails closed, as the visibility resolver reads it.
            role = override if override in VALID_ROLES else "admin"
        # A request from an application a model is reserved for is not held to
        # the model's role (serving.model_access), so such a model serves users.
        if role != "admin" or reserved.get(model_id):
            serves_users.add(model_id)
    user_upstreams: dict[str, set[int]] = {}
    user_endpoint_ids: set[str] = set()
    for model_id, routes in table.items():
        if model_id not in serves_users:
            continue
        for route in routes:
            user_endpoint_ids.add(route.endpoint_id)
            # A lab route weighs 0 here, as for every interactive reader, but
            # its engine serves users' batch work.
            if route.weight > 0 or is_lab_route(route.adapter):
                for upstream in upstreams(route.adapter):
                    user_upstreams.setdefault(upstream, set()).add(id(route.adapter))
    return Inventory(
        routes=table,
        serves_users=frozenset(serves_users),
        user_upstreams={k: frozenset(v) for k, v in user_upstreams.items()},
        user_endpoint_ids=frozenset(user_endpoint_ids),
    )


async def load_inventory(
    router: Any,
    op_store: Any,
    *,
    live_table: Any | None = None,
    app_services: Any | None = None,
) -> Inventory:
    """The inventory of *router*'s routes, with the role overrides read from *op_store*."""
    active_table = (
        live_table
        if live_table is not None
        else resolve_active_live_routing_table(app_services, router)
    )
    overrides: dict[str, str] = {}
    if op_store is not None:
        overrides = {
            str(row["model_id"]): row["required_role"]
            for row in await op_store.list_model_visibility_overrides()
        }
    return build_inventory(router, overrides, live_table=active_table)


def shared_endpoint(routes: list[Route], inventory: Inventory) -> str | None:
    """Why a router target's routes would share routing state with users' routes, or None."""
    for route in routes:
        if route.endpoint_id in inventory.user_endpoint_ids:
            return (
                f"The target model's route {route.route_id!r} has the endpoint id "
                f"{route.endpoint_id!r}, which a route of a model users reach also has; "
                "routing keeps health, claims and circuit alerts by endpoint id, so the "
                "target's router would act on that route. Give the target's route an "
                "endpoint id of its own"
            )
    return None


def reached_routes(
    target: EngineTarget, routes: list[Route], inventory: Inventory
) -> tuple[list[Route], str | None]:
    """The routes a shadow may reach, and why it cannot, if it cannot."""
    if target.mode == "router":
        if target.model in inventory.serves_users:
            return [], (
                "A router target must be a model only administrators may use, and not one "
                "reserved for an application: its router learns from the shadows, and must "
                "not route anyone's requests on that"
            )
        shared = shared_endpoint(routes, inventory)
        if shared is not None:
            return [], shared
        live = [route for route in routes if route.weight > 0]
        if not live:
            return [], "The target model has no route with a weight above 0"
        return live, None
    if target.route_id is None:
        live = [route for route in routes if route.weight > 0 and not is_composite(route.adapter)]
        if not live:
            return [], "The target model has no route with a weight above 0 to send shadows to"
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
    if is_lab_route(route.adapter):
        # Its weight is 0 for everything but batch work, which a route target
        # does not check, since it may name a route given no share.
        return matches, "The target route is a lab machine's, which serves batch work only"
    if is_composite(route.adapter):
        return matches, (
            "The target route sends each request to several endpoints; "
            "send shadows to one of them instead"
        )
    return matches, None


def shared_capacity(reached: list[Route], inventory: Inventory) -> str | None:
    """Why shadows sent to *reached* would compete with users' requests, or None."""
    if any(route.weight > 0 and route.model_id in inventory.serves_users for route in reached):
        return (
            "The target already serves users' requests, so shadows would compete with them; "
            "give it weight 0, or set allow_shared_capacity to accept that"
        )
    own = {id(route.adapter) for route in reached}
    for route in reached:
        for upstream in upstreams(route.adapter):
            if inventory.user_upstreams.get(upstream, frozenset()) - own:
                return (
                    "The target shares a provider key or an engine with routes that serve "
                    "users' requests, so shadows would compete with them; give it its own, "
                    "or set allow_shared_capacity to accept that"
                )
    return None


def variant_warnings(
    router: Any,
    experiment: Experiment,
    source: list[Route],
    reached: list[Route],
    *,
    text_storage: bool,
) -> tuple[str, ...]:
    """What an administrator should know about shadows sent to *reached*."""
    warnings: list[str] = []
    source_hosts = {_host(route.adapter) for route in source if route.weight > 0}
    if any(_host(route.adapter) not in source_hosts for route in reached):
        warnings.append("new_upstream")
    if any(getattr(route.adapter, "registered_kind", None) == "staging" for route in reached):
        warnings.append("staging_target")
    if experiment.store_text and not text_storage:
        warnings.append("text_not_stored")
    registry = getattr(router, "endpoint_health_registry", None)
    circuit_state = getattr(registry, "circuit_state", None)
    if callable(circuit_state) and any(
        circuit_state(route.endpoint_id) == "open" for route in reached
    ):
        warnings.append("circuit_open")
    if experiment.caps.daily_budget_usd is not None and any(
        unpriced(route.adapter) for route in reached
    ):
        warnings.append("unpriced_target")
    return tuple(warnings)


def check_engine(
    router: Any,
    experiment: Experiment,
    variant: EngineVariant | PromptVariant,
    source: list[Route],
    inventory: Inventory,
    *,
    text_storage: bool,
    with_warnings: bool = True,
) -> VariantCheck:
    """Judge a variant's engine target against *inventory*: an engine or a prompt variant's."""
    target = variant.target
    routes = inventory.routes.get(target.model)
    if routes is None:
        return VariantCheck(problem=f"The target model {target.model!r} does not exist")
    if is_completion_model(getattr(route.adapter, "config", None) for route in routes):
        # Every shadow is a chat request, which a model with no chat template
        # could only answer with a 400.
        return VariantCheck(
            problem=f"The target model {target.model!r} is a completion model, "
            "which takes no chat request"
        )
    reached, problem = reached_routes(target, routes, inventory)
    if problem is None and not experiment.allow_shared_capacity:
        problem = shared_capacity(reached, inventory)
    return VariantCheck(
        problem=problem,
        endpoints=tuple(sorted({route.endpoint_id for route in reached})),
        warnings=(
            variant_warnings(router, experiment, source, reached, text_storage=text_storage)
            if with_warnings
            else ()
        ),
        routes=() if problem is not None else tuple(reached),
    )


def check_variant(
    router: Any,
    experiment: Experiment,
    inventory: Inventory,
    *,
    text_storage: bool,
    with_warnings: bool = True,
) -> VariantCheck:
    """Whether *experiment* can run here now: its source exists and its variant is usable.

    Args:
        router: The shared router, for its health registry.
        experiment: The experiment.
        inventory: The route table and who it serves (:func:`build_inventory`).
        text_storage: Whether the deployment stores full content.
        with_warnings: Whether to work out the warnings, which a sample skips.

    Returns:
        The problem, if any; the endpoints and routes shadows reach; the warnings.
    """
    source = inventory.routes.get(experiment.source_model)
    if source is None:
        return VariantCheck(problem=f"The source model {experiment.source_model!r} does not exist")
    variant = experiment.variant
    if isinstance(variant, EngineVariant | PromptVariant):
        return check_engine(
            router,
            experiment,
            variant,
            source,
            inventory,
            text_storage=text_storage,
            with_warnings=with_warnings,
        )
    return VariantCheck(problem=f"Variants of kind {variant.kind!r} cannot run here")


# -- what a request needs of its route ------------------------------------------


@dataclass(frozen=True, slots=True)
class RequestNeeds:
    """What a request asks of the route that serves it."""

    tools: bool = False
    structured_output: bool = False
    modalities: frozenset[str] = frozenset()
    #: The prompt's estimated tokens: no route takes a prompt beyond its window.
    context_tokens: int = 0
    #: Whether the request goes upstream as a stream.
    streams: bool = True


def request_messages(
    surface: str, body: Mapping[str, Any]
) -> tuple[list[dict[str, Any]], Mapping[str, Any]]:
    """The chat messages and parameters a request is served with, read from its body.

    Chat and ``/completion`` read their messages, and Responses its
    translation to the chat request it is served as, without the history a
    ``previous_response_id`` names, which is read only when the request runs.
    May raise on a body the request's own execution would refuse.

    Args:
        surface: The API the request came in through.
        body: Its decoded body; not changed.
    """
    if surface == "responses":
        messages = responses_input_to_messages(body.get("input"))
        instructions = body.get("instructions")
        if isinstance(instructions, str) and instructions:
            messages = [{"role": "system", "content": instructions}, *messages]
        params, _dropped = responses_request_to_chat_params(dict(body))
        return messages, params
    raw = body.get("messages")
    return ([m for m in raw if isinstance(m, dict)] if isinstance(raw, list) else []), body


def request_needs(
    messages: list[dict[str, Any]], params: Mapping[str, Any], *, streams: bool
) -> RequestNeeds:
    """What a request asks of its route, from its messages and parameters (:func:`request_messages`).

    Args:
        messages: The chat messages it is served with.
        params: Its chat parameters, of which ``tools`` and ``response_format`` are read.
        streams: Whether it goes upstream as a stream.
    """
    tools = params.get("tools") or None
    response_format = params.get("response_format")
    if not isinstance(response_format, dict):
        response_format = None
    return RequestNeeds(
        tools=bool(tools),
        structured_output=requested_format({"response_format": response_format}) is not None,
        modalities=required_modalities(messages),
        context_tokens=prefill_load.estimate_prefill_tokens(
            messages, tools=tools, response_format=response_format
        ),
        streams=streams,
    )


def capability_gap(adapter: Any, needs: RequestNeeds) -> str | None:
    """What *adapter*'s route lacks that the request needs, or None.

    Read from the route's configuration as routing reads it: tool calling,
    structured output, input modalities and the context window. A route an
    engine's admission process answers serves streams only
    (``ModelConfig.admission``), and the shadow goes upstream as the user's
    request does, which only the source model's routes decide: one that does
    not stream cannot go there (``stream_mode``).
    """
    config = adapter.config
    if needs.tools and not getattr(config, "supports_tools", False):
        return "tools"
    if needs.structured_output and not getattr(config, "supports_structured_output", False):
        return "structured_output"
    accepted = set(getattr(config, "input_modalities", None) or ["text"])
    if needs.modalities - accepted:
        return "modalities"
    context_length = getattr(config, "context_length", None)
    if isinstance(context_length, int) and 0 < context_length < needs.context_tokens:
        return "context_window"
    if not needs.streams and getattr(config, "admission", None) is not None:
        return "stream_mode"
    return None


# -- where a shadow goes --------------------------------------------------------


def live_router(router: Any, registry: Any, model_id: str, *, live_table: Any | None = None) -> Any:
    """The live router of *model_id*, never one built for a shadow; None when it has none."""
    if live_table is not None:
        bundle = live_table.resolve(model_id)
        if (
            bundle is None
            or bundle.model_type == "embedding"
            or live_table.is_model_retired(bundle.model_id)
        ):
            return None
        return bundle.route_table if bundle.router is router else bundle.router
    if registry is None:
        return router
    try:
        found = registry.get_cached_router(model_id)
        if found is not None:
            return found
        if registry.get_router_name(model_id) == "fixed":
            return router
    except Exception:
        return None
    return None


@dataclass(frozen=True, slots=True)
class ServingPlan:
    """Where a shadow of an engine variant goes, or why it goes nowhere."""

    #: The model the target serves.
    target_model: str
    #: What the backoff and the per-target cap count the shadow against.
    target_key: str
    #: The route in route and model mode.
    route: Route | None = None
    #: The target model's router in router mode.
    router: Any = None
    #: Why no shadow runs, when none does.
    decline: str | None = None


def plan_engine(
    experiment: Experiment,
    check: VariantCheck,
    unit: str,
    needs: RequestNeeds,
    *,
    router: Any,
    registry: Any,
    live_table: Any | None = None,
) -> ServingPlan:
    """Where a shadow of *experiment*'s engine target goes.

    Args:
        experiment: The experiment, whose variant is an engine or a prompt variant.
        check: Its variant judged against the current inventory.
        unit: The sampling unit, so one conversation keeps to one route.
        needs: What the request asks of its route.
        router: The shared router.
        registry: The per-model routers, or None.

    Returns:
        The plan; one with a ``decline`` runs no shadow.
    """
    variant = experiment.variant
    assert isinstance(variant, EngineVariant | PromptVariant)
    target = variant.target
    if target.mode == "router":
        key = f"router:{target.model}"
        if check.problem is not None:
            return ServingPlan(target.model, key, decline="target_unavailable")
        found = live_router(router, registry, target.model, live_table=live_table)
        if found is None:
            return ServingPlan(target.model, key, decline="target_unavailable")
        if all(capability_gap(route.adapter, needs) for route in check.routes):
            return ServingPlan(target.model, key, decline="capability")
        return ServingPlan(target.model, key, router=found)
    if check.problem is not None or not check.routes:
        return ServingPlan(target.model, f"model:{target.model}", decline="target_unavailable")
    if target.route_id is not None:
        route = check.routes[0]
        decline = "capability" if capability_gap(route.adapter, needs) else None
        return ServingPlan(target.model, route.endpoint_id, route=route, decline=decline)
    capable = [route for route in check.routes if not capability_gap(route.adapter, needs)]
    picked = weighted_pick(experiment.salt, unit, [(route, route.weight) for route in capable])
    if picked is None:
        return ServingPlan(target.model, f"model:{target.model}", decline="capability")
    return ServingPlan(target.model, picked.endpoint_id, route=picked)


async def _aclose(stream: Any) -> None:
    aclose = getattr(stream, "aclose", None)
    if callable(aclose):
        with contextlib.suppress(Exception):
            await aclose()


def route_admission_terms(
    registry: Any,
    route: Route,
    prefill_tokens: int,
    *,
    asks: Mapping[str, Any],
    required_modalities: Iterable[str],
    session_id: str | None,
    request_id: str | None,
    has_bundle_lease: bool = False,
    leased_planner: Any | None = None,
    live_table: Any | None = None,
) -> Any:
    """The terms for the admission process at *route*, if it has one.

    Planned by the route's model's own admission router, as that model's own
    requests to the route are; a route whose model has none is sent no terms,
    which the adapter reads as no cloud time to beat.
    """
    if getattr(route.adapter.config, "admission", None) is None:
        return None
    if has_bundle_lease:
        planner = leased_planner
    else:
        if registry is None and live_table is None:
            return None
        planner = None
        if live_table is not None:
            bundle = live_table.resolve(route.model_id)
            if bundle is not None and not live_table.is_model_retired(bundle.model_id):
                planner = bundle.router
        elif registry is not None:
            try:
                planner = registry.get_cached_router(route.model_id)
            except Exception:
                return None
    plan = getattr(planner, "surface_plan", None)
    if not callable(plan):
        return None
    plan_kwargs: dict[str, Any] = {
        "asks": dict(asks),
        "required_modalities": frozenset(required_modalities),
        "session_id": session_id,
        "request_id": request_id,
    }
    caller_role = req_ctx.get().get(req_ctx.USER_ROLE) or None
    if caller_role is not None:
        plan_kwargs["caller_role"] = caller_role
    return plan(route.model_id, prefill_tokens, **plan_kwargs).terms


def _set_routing(exc: BaseException, routing: Mapping[str, Any]) -> None:
    """Name the target on *exc*, for the error row, unless something already did."""
    if getattr(exc, "_routing", None) is None:
        with contextlib.suppress(Exception):
            exc._routing = dict(routing)  # type: ignore[attr-defined]


def _target_reasoning(
    bundle: Any,
    plan: ServingPlan,
    source: ResolvedReasoning,
    modalities: frozenset[str] | None,
) -> tuple[ResolvedReasoning, CanonicalEndpointIds]:
    """Replay the public level against the target version held by this shadow."""
    policy = getattr(bundle, "reasoning_policy", None)
    if policy is None:
        raise ReasoningRefusal("The shadow target cannot guarantee this reasoning effort")
    resolved = policy.resolve(ReasoningIntent("effort", source.level))
    assert resolved is not None
    scope = policy.scope(
        resolved,
        bundle.route,
        modalities=modalities,
        existing=frozenset({plan.route.endpoint_id}) if plan.route is not None else None,
    )
    return resolved, scope


class EngineDispatch:
    """The router a shadow of an engine variant calls in place of the model's own.

    See the module docstring. One is built for each shadow, and called for
    whatever model the replay asks about: the requested model, which the
    shadow serves elsewhere.
    """

    def __init__(
        self,
        plan: ServingPlan,
        *,
        experiment_id: str,
        registry: Any = None,
        bundle_lease: Any | None = None,
        live_table: Any | None = None,
        before_dispatch: Callable[[], None] | None = None,
    ) -> None:
        """Dispatch to *plan*'s target; *registry* plans an admission process's terms."""
        if plan.decline is not None or (plan.route is None) == (plan.router is None):
            raise ValueError("an engine dispatch needs a route or a router to send to")
        self._plan = plan
        self._experiment_id = experiment_id
        self._registry = registry
        self._bundle_lease = bundle_lease
        self._leased_bundle: Any | None = getattr(bundle_lease, "bundle", None)
        self._target_router: Any = plan.router
        self._live_table = live_table
        self._before_dispatch = before_dispatch
        self._aborted = False
        self._sync_router_from_lease(bundle_lease)
        self._leaf = (
            None
            if plan.route is None
            else LeafBackend.for_binding(
                binding_for_adapter(plan.route.adapter, model_id=plan.route.model_id),
                name="experiment",
            )
        )
        #: What the target last raised, if it raised: a replay that turns it into
        #: an error row (a stream does) no longer carries it.
        self.target_error: BaseException | None = None
        #: How many calls were sent to the target.
        self.calls = 0

    @property
    def plan(self) -> ServingPlan:
        """Where the shadow goes."""
        return self._plan

    @property
    def has_bundle_lease(self) -> bool:
        """Whether this dispatch currently holds an explicit target bundle lease."""
        return self._bundle_lease is not None

    def _sync_router_from_lease(self, lease: Any | None) -> None:
        """Bind router-mode execution to the leased bundle's own router instance."""
        if lease is None:
            return
        leased_bundle = getattr(lease, "bundle", None)
        if leased_bundle is not None:
            self._leased_bundle = leased_bundle
        if self._plan.router is None:
            return
        leased_router = getattr(leased_bundle, "router", None)
        if leased_router is not None:
            self._target_router = leased_router

    def bind_bundle_lease(self, lease: Any | None) -> None:
        """Bind a target bundle lease owned by this shadow dispatch."""
        self._bundle_lease = lease
        self._sync_router_from_lease(lease)

    def bind_task(self, task: Any) -> None:
        """Transfer target bundle lease task ownership to the spawned shadow task."""
        bind = getattr(self._bundle_lease, "bind_task", None)
        if callable(bind):
            bind(task, replace=True)

    def release(self) -> None:
        """Idempotently release the target bundle lease held by this shadow dispatch."""
        lease = self._bundle_lease
        self._bundle_lease = None
        if lease is not None:
            lease.release()

    def _check_before_dispatch(self) -> None:
        """Run the optional pre-dispatch guard, marking this dispatch aborted if it raises."""
        if self._before_dispatch is None:
            return
        try:
            self._before_dispatch()
        except BaseException:
            self._aborted = True
            raise

    def _validate_attempt(self, _adapter: Any = None) -> None:
        self._check_before_dispatch()

    def _validate_send(self, _adapter: Any = None, _api_key: str | None = None) -> None:
        self._check_before_dispatch()

    @contextlib.contextmanager
    def _guard_attempts(self) -> Iterator[None]:
        """Install pre-attempt and send-time guards around router and leaf dispatches."""
        if self._before_dispatch is None:
            yield
            return
        state = attempt_context.get_attempt_state()
        outer_attempt = state.attempt_validator
        outer_send = state.send_validator

        def _attempt_validator(adapter: Any) -> None:
            self._validate_attempt(adapter)
            if callable(outer_attempt):
                outer_attempt(adapter)

        def _send_validator(adapter: Any, api_key: str | None = None) -> None:
            self._validate_send(adapter, api_key)
            if callable(outer_send):
                outer_send(adapter, api_key)

        with attempt_context.push_attempt_state(
            attempt_validator=_attempt_validator,
            send_validator=_send_validator,
        ):
            yield

    # -- the router protocol the replay calls -----------------------------------

    async def chat_completion(
        self, model_id: str, messages: list[dict[str, Any]], **params: Any
    ) -> Any:
        """Send one non-streaming call to the target."""
        target_router = self._target_router
        if target_router is not None:
            router_params = self._router_params(params)
            self._check_before_dispatch()
            self.calls += 1
            try:
                with req_ctx.push_bundle_lease(self._bundle_lease), self._guard_attempts():
                    return await target_router.chat_completion(
                        self._plan.target_model, messages, **router_params
                    )
            except Exception as exc:
                self.target_error = exc
                raise
        assert self._leaf is not None
        leaf_params = self._leaf_params(params)
        routing = self._routing()
        dispatch_ctx = self._dispatch_context(messages, params, leaf_params)
        self._check_before_dispatch()
        self.calls += 1
        try:
            with (
                req_ctx.push_bundle_lease(self._bundle_lease),
                req_ctx.push(**dispatch_ctx),
                self._guard_attempts(),
            ):
                reply = await self._leaf.chat_completion(messages, **leaf_params)
        except Exception as exc:
            self.target_error = exc
            _set_routing(exc, routing)
            raise
        if isinstance(reply, dict):
            block = reply.get("_routing")
            if not isinstance(block, dict):
                block = reply["_routing"] = {}
            for name, value in routing.items():
                block.setdefault(name, value)
        return reply

    def stream_chat_completion(
        self, model_id: str, messages: list[dict[str, Any]], **params: Any
    ) -> AsyncIterator[Any]:
        """Open one streaming call to the target, which starts when first read."""
        self._check_before_dispatch()
        if self._target_router is not None:
            return self._router_stream(messages, params)
        return self._route_stream(messages, params)

    def record_observation(self, observation: Any) -> None:
        """Pass a router-mode shadow's observation to the target model's router, as that model's.

        In route and model mode no router chose the route, so none learns from it.
        """
        target_router = self._target_router
        if self._aborted or target_router is None:
            return
        target_router.record_observation(
            dataclasses.replace(observation, model_id=self._plan.target_model)
        )

    # -- route and model mode ---------------------------------------------------------

    async def _route_stream(
        self, messages: list[dict[str, Any]], params: dict[str, Any]
    ) -> AsyncIterator[Any]:
        self._check_before_dispatch()
        assert self._leaf is not None
        leaf_params = self._leaf_params(params)
        routing = self._routing()
        with (
            req_ctx.push_bundle_lease(self._bundle_lease),
            req_ctx.push(**self._dispatch_context(messages, params, leaf_params)),
        ):
            # First, as a router's stream does, so the replay's row names the
            # target and its price whatever the stream carries.
            yield {"choices": [], "_routing": routing}
            self._check_before_dispatch()
            self.calls += 1
            with self._guard_attempts():
                raw_stream = self._leaf.stream_chat_completion(messages, **leaf_params)
            stream = aiter(wrap_stream_with_bundle_lease(raw_stream, self._bundle_lease))
            try:
                while True:
                    with self._guard_attempts():
                        try:
                            chunk = await anext(stream)
                        except StopAsyncIteration:
                            break
                    yield chunk
            except Exception as exc:
                self.target_error = exc
                _set_routing(exc, routing)
                raise
            finally:
                await _aclose(stream)

    def _routing(self) -> dict[str, Any]:
        """The routing block a reply from the planned route carries, as a router adds it."""
        route = self._plan.route
        assert route is not None
        config = route.adapter.config
        routing: dict[str, Any] = {
            "provider": getattr(config, "provider", None),
            "base_url": getattr(config, "base_url", None),
            "endpoint_id": route.endpoint_id,
        }
        with contextlib.suppress(Exception):
            routing["pricing"] = adapter_pricing_snapshot(route.adapter)
        return routing

    def _leaf_params(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """*params* as the route's adapter takes them: no router controls, a namespaced session."""
        out = {name: value for name, value in params.items() if name != "routing_options"}
        self._bind_reasoning(out, params.get("routing_options"))
        self._namespace_session(out)
        return out

    def _bind_reasoning(
        self, out: dict[str, Any], options: RoutingRequestOptions | None
    ) -> CanonicalEndpointIds | None:
        source = out.get("_resolved_reasoning")
        if not isinstance(source, ResolvedReasoning):
            return None
        try:
            out["_resolved_reasoning"], scope = _target_reasoning(
                self._leased_bundle,
                self._plan,
                source,
                options.required_modalities if options else None,
            )
        except ReasoningRefusal as exc:
            self.target_error = exc
            raise
        return scope

    def _dispatch_context(
        self,
        messages: list[dict[str, Any]],
        params: Mapping[str, Any],
        leaf_params: Mapping[str, Any],
    ) -> dict[str, Any]:
        """What the request context carries around a call to the planned route."""
        route = self._plan.route
        assert route is not None
        values: dict[str, Any] = {
            "model": route.model_id,
            "provider": getattr(route.adapter.config, "provider", None),
        }
        terms = self._admission_terms(messages, params, leaf_params)
        if terms is not None:
            values.update(admission_context(terms))
        return values

    def _admission_terms(
        self,
        messages: list[dict[str, Any]],
        params: Mapping[str, Any],
        leaf_params: Mapping[str, Any],
    ) -> Any:
        """The terms for the admission process at the planned route (:func:`route_admission_terms`)."""
        route = self._plan.route
        assert route is not None
        has_bundle_lease = self._leased_bundle is not None or self._bundle_lease is not None
        if getattr(route.adapter.config, "admission", None) is None or (
            not has_bundle_lease and self._registry is None and self._live_table is None
        ):
            return None
        options = params.get("routing_options")
        prefill = prefill_load.estimate_prefill_tokens(
            messages,
            tools=params.get("tools"),
            response_format=params.get("response_format"),
        )
        return route_admission_terms(
            self._registry,
            route,
            prefill,
            asks={name: params[name] for name in _ASKS if params.get(name) is not None},
            required_modalities=getattr(options, "required_modalities", None) or (),
            session_id=leaf_params.get("session_id"),
            request_id=leaf_params.get("request_id"),
            has_bundle_lease=has_bundle_lease,
            leased_planner=getattr(self._leased_bundle, "router", None),
            live_table=self._live_table,
        )

    # -- router mode ------------------------------------------------------------------

    def _router_params(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """*params* as the target's router takes them: a namespaced session, no batch scope.

        A batch item's scope names the batch routes of the model it asked for,
        which are not the target's: the target's router would find none of them.
        Its ``batch`` flag goes too. It would open the target's lab routes, which
        serve batch work only and are checked against their machines' switches
        through that scope alone, so a shadow must never reach one.

        The target is a model only administrators may use (:func:`reached_routes`)
        and the copied request is a user's: the administrator who started the
        experiment let it in, so the user's role is not asked for.
        """
        out = dict(params)
        ctx = req_ctx.get()
        options = out.get("routing_options") or RoutingRequestOptions()
        out["routing_options"] = dataclasses.replace(
            options,
            endpoint_scope=self._bind_reasoning(out, options),
            batch=False,
            model_role_exempt=True,
            affinity_key=options.affinity_key or ctx.get("affinity_key") or None,
            caller_id=options.caller_id or req_ctx.caller(),
            caller_label=options.caller_label or req_ctx.caller_label(),
            caller_role=options.caller_role or ctx.get(req_ctx.USER_ROLE) or None,
            bundle_lease=self._bundle_lease or options.bundle_lease or req_ctx.get_bundle_lease(),
        )
        self._namespace_session(out)
        return out

    async def _router_stream(
        self, messages: list[dict[str, Any]], params: dict[str, Any]
    ) -> AsyncIterator[Any]:
        target_router = self._target_router
        router_params = self._router_params(params)
        self._check_before_dispatch()
        self.calls += 1
        with req_ctx.push_bundle_lease(self._bundle_lease), self._guard_attempts():
            raw_stream = target_router.stream_chat_completion(
                self._plan.target_model, messages, **router_params
            )
        stream = aiter(wrap_stream_with_bundle_lease(raw_stream, self._bundle_lease))
        seen_content = False
        try:
            while True:
                with self._guard_attempts():
                    try:
                        chunk = await anext(stream)
                    except StopAsyncIteration:
                        break
                if not seen_content:
                    if isinstance(chunk, dict) and "_routing" in chunk and not chunk.get("choices"):
                        routing_meta = chunk.get("_routing")
                        if isinstance(routing_meta, Mapping) and routing_meta.get("fallback"):
                            self._check_before_dispatch()
                        yield chunk
                        self._check_before_dispatch()
                        continue
                    seen_content = True
                yield chunk
        except Exception as exc:
            self.target_error = exc
            raise
        finally:
            await _aclose(stream)

    def _namespace_session(self, params: dict[str, Any]) -> None:
        session_id = params.get("session_id")
        if isinstance(session_id, str) and session_id:
            params["session_id"] = namespaced(self._experiment_id, session_id)


# -- the Messages execution -------------------------------------------------------


class ShadowHealth:
    """The endpoint health registry of a Messages shadow: it keeps the failure and records nothing.

    The Messages execution claims, reports and alerts through the registry it
    is handed. A shadow's is this one, so its outcomes never reach the health,
    the circuits or the circuit alerts of any endpoint, and no circuit
    refuses it: the experiment's backoff answers for the target instead. What
    the target last failed with is kept for the shadow's outcome, since the
    execution turns every failure into a row or an error answer.
    """

    __slots__ = ("target_error",)

    def __init__(self) -> None:
        """Keep nothing yet."""
        self.target_error: BaseException | None = None

    def ensure(self, endpoint_id: str) -> None:
        """Register nothing."""

    def begin_dispatch(self, endpoint_id: str) -> DispatchClaim:
        """Admit the dispatch, as a closed circuit does: a claim holding no probe."""
        return DispatchClaim(endpoint_id)

    def end_dispatch(self, claim: DispatchClaim | None) -> None:
        """Hand back nothing: no claim holds a probe."""

    def record_success(self, endpoint_id: str, *, caller_id: str | None = None) -> None:
        """Record nothing."""

    def record_failure(
        self,
        endpoint_id: str,
        *,
        reason: str = "error",
        detail: str | None = None,
        exc: BaseException | None = None,
        caller_id: str | None = None,
        caller_label: str | None = None,
    ) -> None:
        """Keep what the target failed with, and record nothing.

        A stream that went silent is recorded with no exception
        (:data:`MESSAGES_STREAM_IDLE`); it is kept as the error a silent chat
        stream raises.
        """
        if exc is not None:
            self.target_error = exc
        elif reason == MESSAGES_STREAM_IDLE:
            self.target_error = UpstreamStreamIdleError(0, endpoint_id=endpoint_id)
        else:
            self.target_error = RuntimeError(detail or reason)


class _MessagesSendCheck:
    """Endable send-time guard for Messages shadows so pooled connections retain no closures."""

    __slots__ = ("_before_dispatch", "_outer")

    def __init__(self, before_dispatch: Callable[[], None]) -> None:
        self._before_dispatch: Callable[[], None] | None = before_dispatch
        self._outer = attempt_context.get_attempt_state().send_validator

    def __call__(self, adapter: Any, api_key: str | None = None) -> None:
        if self._before_dispatch is None:
            raise RuntimeError("the attempt has ended, so its sends cannot be checked")
        self._before_dispatch()
        if callable(self._outer):
            self._outer(adapter, api_key)

    def end(self) -> None:
        """Drop guard and outer validator references once the Messages attempt ends."""
        self._before_dispatch, self._outer = None, None


class _GuardedMessagesAdapter:
    """Adapter wrapper that runs ``before_dispatch`` immediately before Messages upstream calls."""

    __slots__ = ("_adapter", "_before_dispatch")

    def __init__(self, adapter: Any, before_dispatch: Callable[[], None]) -> None:
        self._adapter = adapter
        self._before_dispatch = before_dispatch

    def __getattr__(self, name: str) -> Any:
        return getattr(self._adapter, name)

    async def messages(self, *args: Any, **kwargs: Any) -> Any:
        """Invoke the pre-dispatch guard, then forward the non-streaming Messages call."""
        self._before_dispatch()
        check = _MessagesSendCheck(self._before_dispatch)
        try:
            with attempt_context.push_attempt_state(
                attempt_validator=None,
                send_validator=check,
            ):
                return await self._adapter.messages(*args, **kwargs)
        finally:
            check.end()

    def stream_messages(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        """Invoke the pre-dispatch guard, then open the streaming Messages call when iterated."""
        self._before_dispatch()
        return self._stream(*args, **kwargs)

    async def _stream(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        self._before_dispatch()
        check = _MessagesSendCheck(self._before_dispatch)
        stream: Any = None
        try:
            with attempt_context.push_attempt_state(
                attempt_validator=None,
                send_validator=check,
            ):
                stream = aiter(self._adapter.stream_messages(*args, **kwargs))
            while True:
                with attempt_context.push_attempt_state(
                    attempt_validator=None,
                    send_validator=check,
                ):
                    try:
                        chunk = await anext(stream)
                    except StopAsyncIteration:
                        break
                yield chunk
        finally:
            check.end()
            if stream is not None:
                await _aclose(stream)


class MessagesTarget:
    """Where a Messages shadow of an engine variant goes: its planned route, with records of its own.

    See the module docstring. Handed to the Messages execution as its
    ``dispatch`` (``serving.servers.routers.anthropic_messages.MessagesDispatch``),
    in route and model mode: the Messages execution calls no router, so a
    router target cannot serve it, and an experiment taking Messages requests
    has none (``EngineVariant.surfaces``).
    """

    __slots__ = (
        "_before_dispatch",
        "_bundle_lease",
        "_experiment_id",
        "_guarded_adapter",
        "_leased_bundle",
        "_live_table",
        "_plan",
        "_registry",
        "health",
        "prefill",
    )

    def __init__(
        self,
        plan: ServingPlan,
        *,
        experiment_id: str,
        registry: Any = None,
        bundle_lease: Any | None = None,
        live_table: Any | None = None,
        before_dispatch: Callable[[], None] | None = None,
    ) -> None:
        """Send to *plan*'s route; *registry* plans an admission process's terms."""
        if plan.decline is not None or plan.route is None:
            raise ValueError("a Messages shadow needs a route to send to")
        self._plan = plan
        self._experiment_id = experiment_id
        self._registry = registry
        self._bundle_lease = bundle_lease
        self._leased_bundle: Any | None = getattr(bundle_lease, "bundle", None)
        self._live_table = live_table
        self._before_dispatch = before_dispatch
        self._guarded_adapter = (
            None
            if before_dispatch is None
            else _GuardedMessagesAdapter(plan.route.adapter, before_dispatch)
        )
        #: The health registry the execution claims and reports through.
        self.health = ShadowHealth()
        #: The prefill accounting the execution charges, apart from every router's.
        self.prefill = prefill_load.PrefillLoadTracker()

    @property
    def plan(self) -> ServingPlan:
        """Where the shadow goes."""
        return self._plan

    @property
    def has_bundle_lease(self) -> bool:
        """Whether this target currently holds an explicit target bundle lease."""
        return self._bundle_lease is not None

    def bind_bundle_lease(self, lease: Any | None) -> None:
        """Bind a target bundle lease owned by this shadow target."""
        self._bundle_lease = lease
        leased_bundle = getattr(lease, "bundle", None)
        if leased_bundle is not None:
            self._leased_bundle = leased_bundle

    def bind_task(self, task: Any) -> None:
        """Transfer target bundle lease task ownership to the spawned shadow task."""
        bind = getattr(self._bundle_lease, "bind_task", None)
        if callable(bind):
            bind(task, replace=True)

    def release(self) -> None:
        """Idempotently release the target bundle lease held by this shadow target."""
        lease = self._bundle_lease
        self._bundle_lease = None
        if lease is not None:
            lease.release()

    @property
    def adapter(self) -> Any:
        """The planned route's adapter, which the execution sends the request to."""
        if self._guarded_adapter is not None:
            return self._guarded_adapter
        route = self._plan.route
        assert route is not None
        return route.adapter

    def bind_reasoning(
        self, source: ResolvedReasoning, modalities: frozenset[str] | None
    ) -> tuple[ResolvedReasoning, CanonicalEndpointIds]:
        """Bind Messages to the planned target, even when endpoint IDs coincide."""
        try:
            return _target_reasoning(self._leased_bundle, self._plan, source, modalities)
        except ReasoningRefusal as exc:
            self.health.target_error = exc
            raise

    @property
    def target_error(self) -> BaseException | None:
        """What the target last failed with, if it failed."""
        return self.health.target_error

    def admission_terms(
        self,
        prefill_tokens: int,
        *,
        asks: dict[str, Any],
        required_modalities: frozenset[str],
        session_id: str | None,
        request_id: str,
    ) -> dict[str, Any]:
        """What the request context carries to the planned route's admission process.

        The target model's terms (:func:`route_admission_terms`), for the
        shadow's session moved into the experiment's namespace; nothing when the
        route has no admission process or its model no admission router.
        """
        route = self._plan.route
        assert route is not None
        terms = route_admission_terms(
            self._registry,
            route,
            prefill_tokens,
            asks=asks,
            required_modalities=required_modalities,
            session_id=namespaced(self._experiment_id, session_id) if session_id else None,
            request_id=request_id,
            has_bundle_lease=(self._leased_bundle is not None or self._bundle_lease is not None),
            leased_planner=getattr(self._leased_bundle, "router", None),
            live_table=self._live_table,
        )
        return {} if terms is None else admission_context(terms)
