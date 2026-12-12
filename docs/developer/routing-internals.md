# Routing Internals

This page is for contributors who change the routing code. It shows where each routing layer lives, how routers hand a request to the code that executes it, and how to add a routing strategy. To choose and configure a router for a model, see [Routing](../operator/routing.md).

## Where the code lives

Four pieces, all under `apps/backend/routing/`:

| Layer | Code | Responsibility |
|---|---|---|
| Deployment-wide weight strategy | `manager.py` + `strategies/weight.py` | Reads the routing file and rewrites each model's per-route weights from a local/remote split. Optional. |
| Per-model router selection | `model_router_registry.py` + `strategies/__init__.py` | Maps each model id to a `RouterProtocol` implementation, chosen by that model's `router:` field. |
| Routing | `routers.py` (`FixedRouter`), `routewise/`, `hybrid.py` (`HybridRouter`), `nimbus.py` (`NimbusRouter`) | Chooses the endpoint for a request, admits it against capacity, walks the fallback order, and records endpoint health. |
| Execution | `backends.py` (public re-exports), `backends_contract.py`, `backends_leaf.py`, `backends_tree.py`, `backends_domains.py`, `backends_routewise.py` + `dispatch.py` | Runs the one endpoint the router already chose, or delegates the request to a pool that chooses inside its own declared range. |

## Router types and execution boundaries

At startup, `apps/backend/serving/servers/bootstrap.py` registers the catalog
into one shared `FixedRouter`, applies the optional `RoutingManager`, and
builds a `ModelRouterRegistry` over the same route table. It builds every
model's router at boot, so a bad strategy name or `router_params:` fails at
startup. The current design is in the
[composable routing design record](https://github.com/HarvardMadSys/hybridInference/blob/dev/docs/agents/specs/2026-09-14-composable-hybrid-routing-design.zh.md).

![FixedRouter, RouteWiseRouter, HybridRouter and NimbusRouter implement RouterProtocol. Fixed and RouteWise execute a chosen endpoint through LeafBackend, which calls one Adapter. HybridRouter selects no endpoint of its own and delegates to the RoutingBackend pool contract, which TreeBackend implements by holding a scoped router. NimbusRouter delegates to the same contract. GreedyRouter is dashed because it does not exist yet.](images/routing-contracts.svg)

*Router contracts. Dashed boxes and edges are not built yet.*

`FixedRouter` and `RouteWiseRouter` are peer implementations of
`RouterProtocol`, and a future Greedy router belongs beside them. Each
owns its own selection, admission, retries and feedback. Once a router picks an
endpoint, it executes it through a `LeafBackend`, which calls that one adapter
with the adapter's own signature. `HybridRouter` selects nothing itself: it
hands each attempt to a pool, a `TreeBackend` that holds a scoped router (which
can be RouteWise). `NimbusRouter` ([Nimbus admission](../operator/routing.md#nimbus-admission))
uses the shared `FixedRouter` to reach its admission routes and delegates cloud
selection to a `RouteWiseRouter` scoped to that model's provider APIs.

### Leaves, pools, and dispatch instructions

A router binds its choice in an `EndpointBinding`: the endpoint id, model,
pool, a diagnostic `generation` and the adapter itself. Execution never looks
the target up again, so an admin route edit cannot redirect a request in
flight. Each hedge leg gets its own leaf, and RouteWise refuses a binding whose
adapter has been replaced before it reserves capacity.

The router that chose the endpoint keeps all accounting: the admission claim,
the prefill lease, retry and hedge bookkeeping, `_routing` metadata and the
feedback to `record_observation()`. A leaf keeps no second copy.

A pool takes one of two instructions (`apps/backend/routing/dispatch.py`):

| Instruction | Permission | Pool behavior |
|---|---|---|
| `ExecuteEndpoint(binding)` | Execute exactly the bound endpoint. | `TreeBackend` accepts a binding within its model and endpoint scope. The child router admits that target and executes it through a leaf, with re-selection and fallback disabled. |
| `DelegatePool(pool_id)` | Select inside the named pool. | `TreeBackend` delegates selection, admission, retries, and hedging to its scoped router. |

`check_dispatch()` refuses a wrong pool, an excluded model or an out-of-scope
binding before any upstream I/O, as a composition error: no fallback and no
provider failure. A leaf cannot carry out `DelegatePool`. `LocalBackend` and
`FixedCloudBackend` narrow `RoutingRequestOptions.endpoint_scope` before
calling the shared router, and `RouteWiseCloudBackend` binds a
`RouteScopeView` (`route_scope.py`) that keeps the child's selection, retries,
hedges and probes in range. An empty scope intersection is refused, never
treated as unrestricted. A pool with no capacity raises
`TargetUnavailableError`, and `HybridRouter` tries the next attempt; if every
attempt is refused before reaching an upstream, the request gets 503 (as an SSE
error once headers are sent).

### Hybrid composition

The hybrid composition is an opt-in, experimental `HybridRouter` for a `fixed`
model with both local and cloud candidates:

```yaml
router: fixed
router_params:
  hybrid_composition: true
```

Without both kinds of candidate the model keeps the shared `FixedRouter`, and
pinned requests (`X-Route-Pin`, the admin playground) always use it. Local
means what outbound admission means: a route's resolved `deployment_type`
(`self_hosted` vs `provider_api`). A composition root can instead pass `local_scope` or
`local_ownership` to `apps/backend/serving/servers/hybrid_composition.py`.

![HybridRouter and FixedPolicy dispatch through LocalBackend or FixedCloudBackend. Both scoped TreeBackend wrappers hold one shared FixedRouter, which executes the selected endpoint through its own LeafBackend and Adapter.](images/routing-fixed-composition.svg)

*Fixed composition: two scoped pools, one shared FixedRouter.*

`HybridRouter` plans attempts with `FixedPolicy`. The primary attempt is a
`DelegatePool`, so the pool may choose inside its scope; every planned fallback
is an `ExecuteEndpoint`, so the child router cannot reorder the plan. The
composition is not the default because its affinity updates, its re-selection
after a refused primary claim and its fallback circuit timing are not yet
proven equivalent to `FixedRouter`
([#1457](https://github.com/HarvardMadSys/hybridInference/issues/1457)).

A planned extension puts a Greedy router in front, owning local admission, with
a cloud-scoped RouteWise under a `TreeBackend` choosing among cloud endpoints.
The pool side exists (`backends_tree.py`, and the transitional
`RouteWiseCloudBackend` in `backends_routewise.py`), and
`HybridFixedRouterFactory` accepts a `cloud_backend` builder, but no
configuration reaches it: `GreedyRouter` is not registered. `NimbusRouter` is
registered, and builds its own two pools instead of using this composition.
Separate scopes do not divide physical capacity; sharing quota or concurrency
across router instances is not implemented (#1457).

## Adding a routing strategy

A strategy is a class that satisfies `RouterProtocol`, registered under a name
a model's `router:` field can select.

### 1. Understand the contract

`RouterProtocol` (`apps/backend/routing/protocols.py`) is a runtime-checkable
`Protocol` with four members:

```python
async def chat_completion(
    self,
    model_id: str,
    messages: list[dict[str, Any]],
    *,
    routing_options: RoutingRequestOptions | None = None,
    **params: Any,
) -> dict[str, Any]: ...

def stream_chat_completion(
    self,
    model_id: str,
    messages: list[dict[str, Any]],
    *,
    routing_options: RoutingRequestOptions | None = None,
    **params: Any,
) -> AsyncIterator[Any]: ...

def record_observation(self, obs: RoutingObservation) -> None: ...

def get_provider_status(self) -> dict[str, dict[str, Any]]: ...
```

`RoutingRequestOptions` carries router-owned controls that must never reach a
provider adapter: `pin_provider` (a hard pin that disables fallback),
`preferred_endpoint_id` (mandatory only with `require_target`),
`endpoint_scope`, `allow_fallback`, `bound_endpoint`, `required_modalities`
and `affinity` (whether to follow and update the caller's pin).

`RoutingObservation` (`routers.py`) reports a completed request: endpoint id,
TTFT, total latency, token counts, success, `status_code` for a failure,
`uncharged` for a failure no endpoint is charged with, and the
`strategy_metadata` the strategy filled in. A stateless strategy ignores it.
A learning one should take only what the attempt shows about its endpoint, as
RouteWise does: it measures time to first content from the attempt's own
dispatch, ignores total latency, and leaves client errors (a 4xx other than
408, 429, 401 and 407) and uncharged failures out of its latency profiles. An
uncharged failure means the gateway refused the attempt before sending it, so
RouteWise re-solves over the other candidates.

Two optional capabilities:

- `RouteTableRefreshable`: implement `refresh_route_table()` if your router
  derives state from the route table; `ModelRouterRegistry.refresh_route_tables()`
  calls it after an admin route change.
- `ManagedRouter` (`routers.py`): implement `async start()` / `async stop()`
  if your router owns background tasks. Bootstrap drives their lifecycle.

### 2. Get the routes

The registry builds your router, then calls `attach_route_table(route_table)`
on it. A router without that method sees no routes at all. The object
satisfies `RouteTableView` (`apps/backend/routing/route_table.py`):

```python
def iter_effective_routes(self) -> tuple[EffectiveRoute, ...]: ...
def canonical_id(self, model_id: str) -> str: ...
```

Each `EffectiveRoute` is a frozen `(route_key, canonical_model_id, adapters)`
triple, where `adapters` holds `(adapter, weight)` pairs with weight overrides
and provider disables applied. Snapshot it; do not hold a lock across a
dispatch.

### 3. Write the strategy module

Strategies live in `apps/backend/routing/strategies/`, one module each,
exporting a router class and a Pydantic params model. A complete round-robin
strategy, saved as `apps/backend/routing/strategies/round_robin.py`:

```python
"""Round-robin routing strategy."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from routing.backends import LeafBackend
from routing.dispatch import binding_for_adapter
from routing.endpoint_health import EndpointHealthRegistry
from routing.endpoints import endpoint_id_for_adapter
from routing.strategies import register_strategy

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from routing.protocols import RoutingRequestOptions
    from routing.route_table import RouteTableView
    from routing.routers import RoutingObservation
    from serving.adapters.base import BaseAdapter


class RoundRobinParams(BaseModel):
    """Parameters accepted under ``router_params:`` for this strategy."""

    model_config = {"extra": "forbid"}

    skip_open_circuits: bool = True


class RoundRobinRouter:
    """Cycle through a model's routes in declaration order."""

    def __init__(
        self,
        params: RoundRobinParams | None = None,
        *,
        health_registry: EndpointHealthRegistry | None = None,
    ) -> None:
        self.params = params or RoundRobinParams()
        self._health = health_registry or EndpointHealthRegistry()
        self._lock = threading.Lock()
        self._cursor: dict[str, int] = {}
        self._routes: dict[str, tuple[BaseAdapter, ...]] = {}
        self.route_table: RouteTableView | None = None

    # -- registry binding -------------------------------------------------
    def attach_route_table(self, route_table: RouteTableView) -> None:
        """Bind the shared read-only route table after construction."""
        self.route_table = route_table
        self.refresh_route_table()

    def refresh_route_table(self) -> None:
        """Rebuild route-derived state after an admin route change."""
        table = self.route_table
        if table is None:
            return
        rebuilt: dict[str, tuple[BaseAdapter, ...]] = {}
        for route in table.iter_effective_routes():
            rebuilt[route.route_key] = tuple(
                adapter for adapter, weight in route.adapters if weight > 0
            )
        with self._lock:
            self._routes = rebuilt

    # -- selection --------------------------------------------------------
    def _next_adapter(self, model_id: str) -> BaseAdapter | None:
        with self._lock:
            adapters = self._routes.get(model_id, ())
            if not adapters:
                return None
            start = self._cursor.get(model_id, 0)
            for offset in range(len(adapters)):
                index = (start + offset) % len(adapters)
                adapter = adapters[index]
                if self.params.skip_open_circuits and not self._health.allow_request(
                    endpoint_id_for_adapter(adapter)
                ):
                    continue
                self._cursor[model_id] = index + 1
                return adapter
        return None

    # -- RouterProtocol ---------------------------------------------------
    async def chat_completion(
        self,
        model_id: str,
        messages: list[dict[str, Any]],
        *,
        routing_options: RoutingRequestOptions | None = None,
        **params: Any,
    ) -> dict[str, Any]:
        """Route a non-streaming chat completion request."""
        adapter = self._next_adapter(model_id)
        if adapter is None:
            raise ValueError(f"No route available for model {model_id}")
        leaf = LeafBackend.for_binding(binding_for_adapter(adapter, model_id=model_id))
        endpoint_id = leaf.endpoint_id
        self._health.ensure(endpoint_id)
        try:
            response = await leaf.chat_completion(messages, **params)
        except Exception as exc:
            self._health.record_failure(endpoint_id, reason="chat_exception", exc=exc)
            raise
        self._health.record_success(endpoint_id)
        response.setdefault(
            "_routing",
            {
                "provider": adapter.config.provider,
                "base_url": adapter.config.base_url,
                "endpoint_id": endpoint_id,
            },
        )
        return response

    async def stream_chat_completion(
        self,
        model_id: str,
        messages: list[dict[str, Any]],
        *,
        routing_options: RoutingRequestOptions | None = None,
        **params: Any,
    ) -> AsyncIterator[str]:
        """Route a streaming chat completion request."""
        adapter = self._next_adapter(model_id)
        if adapter is None:
            raise ValueError(f"No route available for model {model_id}")
        leaf = LeafBackend.for_binding(binding_for_adapter(adapter, model_id=model_id))
        endpoint_id = leaf.endpoint_id
        self._health.ensure(endpoint_id)
        try:
            async for chunk in leaf.stream_chat_completion(messages, **params):
                yield chunk
        except Exception as exc:
            self._health.record_failure(endpoint_id, reason="stream_exception", exc=exc)
            raise
        self._health.record_success(endpoint_id)

    def record_observation(self, obs: RoutingObservation) -> None:
        """Ignore observations: this strategy keeps no online-learning state."""
        return None

    def get_provider_status(self) -> dict[str, dict[str, Any]]:
        """Return endpoint health and circuit state."""
        return self._health.snapshot()


register_strategy("round_robin")((RoundRobinRouter, RoundRobinParams))
```

Points to copy:

- **`extra="forbid"` on the params model**, so a typo in `router_params:`
  fails at boot instead of silently using a default.
- **Accept `health_registry=`** (or `**kwargs`). The registry requires it when
  it passes `RouterBuildDependencies` and raises `TypeError` otherwise; sharing
  the process registry makes one endpoint's circuit visible to every router.
- **Name the first parameter `params`.** `build_router` calls
  `router_cls(params=validated, ...)`.
- **Use `endpoint_id_for_adapter`.** Endpoint ids key health, latency
  profiling and log attribution; your own would split them.
- **Execute through a leaf.** Bind with `binding_for_adapter()`, build the leaf
  with `LeafBackend.for_binding()` and call it with the adapter's arguments,
  keeping admission, health and `_routing` metadata in your router. When
  delegating to a pool, send `ExecuteEndpoint` only for an exact target you
  resolved, else `DelegatePool`, and pass the binding and target/fallback
  controls in `RoutingRequestOptions`.

### 4. Register it at import time

Registration is an import side effect. Import the module at the *bottom* of
`apps/backend/routing/strategies/__init__.py`, beside the existing imports;
strategy modules import `routing.routers` at their top, so a top-of-file import
here would be a cycle:

```python
from routing.strategies import fixed  # noqa: F401
from routing.strategies import round_robin  # noqa: F401
```

If your strategy needs an optional package, guard the import and call
`register_missing_strategy(name, reason)` in the `except ImportError:` branch,
as `routewise` does. Selecting it then fails configuration validation with your
message instead of breaking backend import.

### 5. Select it

Per model, in the model registry:

```json
{
  "models": [
    {
      "id": "<model-id>",
      "router": "round_robin",
      "router_params": {
        "skip_open_circuits": true
      }
    }
  ]
}
```

Or deployment-wide, in the routing file:

```json
{
  "default_router": "round_robin"
}
```

`RoutingManager.apply()` rewrites weights only when the effective
`default_router` is `fixed`; otherwise each model's `route:` weights stay as
written.

### 6. Test it

Add your class to `tests/unit/routing/test_router_contract.py`, the contract
every serving router must satisfy; `test_strategies.py` covers registration,
params validation and the dependency check. `isinstance(router, RouterProtocol)`
works because the protocol is `@runtime_checkable`.

```bash
uv run pytest tests/unit/routing -q
```
