"""What a mirror test's target reaches, and whether copies may go there.

The Admin API checks a test's target when it is saved, and the data plane
checks it again before each copy, because routes change after a save and a
restored test was never checked against them. Both use this module, so they
judge a target alike:

- a route target must exist once, not be disabled by an administrator, and
  not be composite (hedged);
- a router target must be a model only administrators may use, with a route
  of positive weight, and no application may reserve it;
- unless the test sets ``allow_shared_capacity``, the target must neither
  serve users' requests nor share a provider key or self-hosted engine with a
  route that does.

It must never import ``serving.servers`` modules, and nothing in ``routing``
or ``serving.adapters`` may import it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from routing.endpoints import endpoint_id_for_adapter, route_id_for_adapter
from routing.routers import EXCLUSION_PROVIDER_DISABLED
from serving.adapters.upstream_limiter import engine_address, is_local_endpoint, key_fingerprint
from serving.config.settings import VALID_ROLES
from serving.model_access import baseline_required_role
from serving.pricing import PricingUnavailableError, effective_pricing
from serving.reserved_models import reserved_models

if TYPE_CHECKING:
    from collections.abc import Mapping

    from serving.config.traffic_mirrors import TrafficMirrorTest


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


@dataclass(frozen=True, slots=True)
class TargetCheck:
    """Whether a test's target is usable, what it reaches, and what to know about it."""

    problem: str | None = None
    endpoints: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    #: The routes copies may reach; empty when there is a problem.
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


def route_table(router: Any) -> dict[str, list[Route]]:
    """Every published model's routes, by canonical model id."""
    exclusion_of = getattr(router, "route_admin_exclusion", None)
    table: dict[str, list[Route]] = {}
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


def build_inventory(router: Any, role_overrides: Mapping[str, str]) -> Inventory:
    """The inventory of *router*'s routes, given the stored per-model role overrides."""
    table = route_table(router)
    route_configs = getattr(router, "routes", {})
    reserved = reserved_models()
    serves_users: set[str] = set()
    for model_id in table:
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
    for model_id, routes in table.items():
        if model_id not in serves_users:
            continue
        for route in routes:
            if route.weight > 0:
                for upstream in upstreams(route.adapter):
                    user_upstreams.setdefault(upstream, set()).add(id(route.adapter))
    return Inventory(
        routes=table,
        serves_users=frozenset(serves_users),
        user_upstreams={k: frozenset(v) for k, v in user_upstreams.items()},
    )


async def load_inventory(router: Any, op_store: Any) -> Inventory:
    """The inventory of *router*'s routes, with the role overrides read from *op_store*."""
    overrides = {
        str(row["model_id"]): row["required_role"]
        for row in await op_store.list_model_visibility_overrides()
    }
    return build_inventory(router, overrides)


def reached_routes(
    test: TrafficMirrorTest, routes: list[Route], serves_users: frozenset[str]
) -> tuple[list[Route], str | None]:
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
        live = [route for route in routes if route.weight > 0 and not is_composite(route.adapter)]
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
    if is_composite(route.adapter):
        return matches, (
            "The target route sends each request to several endpoints; copy to one of them instead"
        )
    return matches, None


def shared_capacity(reached: list[Route], inventory: Inventory) -> str | None:
    """Why copies to *reached* would compete with users' requests, or None."""
    if any(route.weight > 0 and route.model_id in inventory.serves_users for route in reached):
        return (
            "The target already serves users' requests, so copies would compete with them; "
            "give it weight 0, or set allow_shared_capacity to accept that"
        )
    own = {id(route.adapter) for route in reached}
    for route in reached:
        for upstream in upstreams(route.adapter):
            if inventory.user_upstreams.get(upstream, frozenset()) - own:
                return (
                    "The target shares a provider key or an engine with routes that serve "
                    "users' requests, so copies would compete with them; give it its own, "
                    "or set allow_shared_capacity to accept that"
                )
    return None


def target_warnings(
    router: Any,
    test: TrafficMirrorTest,
    source: list[Route],
    reached: list[Route],
    *,
    text_storage: bool,
) -> tuple[str, ...]:
    """What an administrator should know about copies to *reached*."""
    warnings: list[str] = []
    source_hosts = {_host(route.adapter) for route in source if route.weight > 0}
    if any(_host(route.adapter) not in source_hosts for route in reached):
        warnings.append("new_upstream")
    if any(getattr(route.adapter, "registered_kind", None) == "staging" for route in reached):
        warnings.append("staging_target")
    if test.store_text and not text_storage:
        warnings.append("text_not_stored")
    registry = getattr(router, "endpoint_health_registry", None)
    circuit_state = getattr(registry, "circuit_state", None)
    if callable(circuit_state) and any(
        circuit_state(route.endpoint_id) == "open" for route in reached
    ):
        warnings.append("circuit_open")
    if test.caps.daily_budget_usd is not None and any(unpriced(route.adapter) for route in reached):
        warnings.append("unpriced_target")
    return tuple(warnings)


def check_target(
    router: Any,
    test: TrafficMirrorTest,
    inventory: Inventory,
    *,
    text_storage: bool,
    with_warnings: bool = True,
) -> TargetCheck:
    """Judge *test*'s target against *inventory*, as a save and each copy do.

    Args:
        router: The shared router, for its health registry.
        test: The test.
        inventory: The route table and who it serves (:func:`build_inventory`).
        text_storage: Whether the deployment stores full content.
        with_warnings: Whether to work out the warnings, which a copy skips.

    Returns:
        The problem, if any; the endpoints and routes copies reach; the warnings.
    """
    source = inventory.routes.get(test.source_model)
    if source is None:
        return TargetCheck(problem=f"The source model {test.source_model!r} does not exist")
    routes = inventory.routes.get(test.target.model)
    if routes is None:
        return TargetCheck(problem=f"The target model {test.target.model!r} does not exist")
    reached, problem = reached_routes(test, routes, inventory.serves_users)
    if problem is None and not test.allow_shared_capacity:
        problem = shared_capacity(reached, inventory)
    return TargetCheck(
        problem=problem,
        endpoints=tuple(sorted({route.endpoint_id for route in reached})),
        warnings=(
            target_warnings(router, test, source, reached, text_storage=text_storage)
            if with_warnings
            else ()
        ),
        routes=() if problem is not None else tuple(reached),
    )


@dataclass(frozen=True, slots=True)
class RequestNeeds:
    """What a request asks of the route that serves it."""

    tools: bool = False
    structured_output: bool = False
    modalities: frozenset[str] = frozenset()
    #: The prompt's estimated tokens: no route takes a prompt beyond its window.
    context_tokens: int = 0


def capability_gap(adapter: Any, needs: RequestNeeds) -> str | None:
    """What *adapter*'s route lacks that the request needs, or None.

    Read from the route's configuration as routing reads it: tool calling,
    structured output, input modalities and the context window.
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
    return None
